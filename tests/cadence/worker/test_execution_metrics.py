"""Tests for decision task execution and workflow lifecycle metrics."""

import asyncio
import logging
from datetime import timedelta
from typing import cast
import pytest
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

from google.protobuf.timestamp_pb2 import Timestamp
from grpc import StatusCode

from cadence.api.v1.common_pb2 import ActivityType, WorkflowExecution
from cadence.api.v1.decision_pb2 import (
    Decision,
    CompleteWorkflowExecutionDecisionAttributes,
    FailWorkflowExecutionDecisionAttributes,
    ContinueAsNewWorkflowExecutionDecisionAttributes,
)
from cadence.api.v1.history_pb2 import (
    ActivityTaskScheduledEventAttributes,
    DecisionTaskCompletedEventAttributes,
    DecisionTaskScheduledEventAttributes,
    DecisionTaskStartedEventAttributes,
    HistoryEvent,
    History,
)
from cadence.api.v1.query_pb2 import QUERY_RESULT_TYPE_FAILED
from cadence.api.v1.service_worker_pb2 import PollForDecisionTaskResponse
from cadence import workflow
from cadence.client import Client
from cadence.data_converter import DefaultDataConverter
from cadence.error import CadenceRpcError
from cadence.metrics import MetricsEmitter
from cadence.metrics.constants import (
    DECISION_EXECUTION_FAILED_COUNTER,
    DECISION_EXECUTION_LATENCY,
    DECISION_RESPONSE_FAILED_COUNTER,
    DECISION_RESPONSE_LATENCY,
    DECISION_TASK_COMPLETED_COUNTER,
    DECISION_TASK_PANIC_COUNTER,
    DECISION_TASK_VERSION_MISMATCH_COUNTER,
    NON_DETERMINISTIC_ERROR,
    TAG_DOMAIN,
    TAG_TASK_LIST,
    TAG_VERSION_MISMATCH_TYPE,
    TAG_WORKFLOW_TYPE,
    WORKFLOW_CANCELED_COUNTER,
    WORKFLOW_COMPLETED_COUNTER,
    WORKFLOW_CONTINUE_AS_NEW_COUNTER,
    WORKFLOW_END_TO_END_LATENCY,
    WORKFLOW_FAILED_COUNTER,
    WORKFLOW_GET_HISTORY_COUNTER,
    WORKFLOW_GET_HISTORY_FAILED_COUNTER,
    WORKFLOW_GET_HISTORY_LATENCY,
    WORKFLOW_GET_HISTORY_SUCCEED_COUNTER,
)
from cadence.worker._decision_task_handler import DecisionTaskHandler
from cadence.worker._registry import Registry
from cadence._internal.workflow.deterministic_event_loop import FatalDecisionError
from cadence._internal.workflow.statemachine.nondeterminism import (
    NonDeterminismError,
)
from cadence._internal.workflow.versioning import VersionMismatchError
from cadence._internal.workflow.workflow_engine import (
    DecisionResult,
    _outcome_from_decision,
)

DOMAIN = "test-domain"
TASK_LIST = "test-tl"
WF_TYPE = "TestWorkflow"
EXPECTED_TAGS = {
    TAG_WORKFLOW_TYPE: WF_TYPE,
    TAG_DOMAIN: DOMAIN,
    TAG_TASK_LIST: TASK_LIST,
}


def _mock_emitter() -> Mock:
    emitter = Mock(spec=MetricsEmitter)
    # with_tags returns a child emitter that all per-task metrics route through.
    emitter.with_tags.return_value = Mock(spec=MetricsEmitter)
    return emitter


def _tagged(emitter: Mock) -> Mock:
    return cast(Mock, emitter.with_tags.return_value)


def _make_ts(seconds: int) -> Timestamp:
    ts = Timestamp()
    ts.seconds = seconds
    return ts


def _make_started_event(event_time_seconds: int = 0) -> HistoryEvent:
    from cadence.api.v1.history_pb2 import WorkflowExecutionStartedEventAttributes

    ev = HistoryEvent(
        workflow_execution_started_event_attributes=WorkflowExecutionStartedEventAttributes()
    )
    ev.event_time.seconds = event_time_seconds
    return ev


def _mock_client() -> Mock:
    client = Mock(spec=Client)
    type(client).domain = PropertyMock(return_value=DOMAIN)
    type(client).identity = PropertyMock(return_value="test-id")
    client.data_converter = DefaultDataConverter()
    stub = Mock()
    stub.RespondDecisionTaskCompleted = AsyncMock()
    stub.RespondDecisionTaskFailed = AsyncMock()
    stub.RespondQueryTaskCompleted = AsyncMock()
    client.worker_stub = stub
    client.workflow_stub = Mock()
    return client


def _make_task(with_query: bool = False) -> Mock:
    task = Mock(spec=PollForDecisionTaskResponse)
    task.task_token = b"token"
    task.workflow_execution = Mock()
    task.workflow_execution.workflow_id = "wf-id"
    task.workflow_execution.run_id = "run-id"
    task.workflow_type = Mock()
    task.workflow_type.name = WF_TYPE
    task.started_event_id = 1
    task.attempt = 0
    task.next_page_token = b""
    task.HasField = Mock(side_effect=lambda f: f == "query" if with_query else False)
    if with_query:
        task.query = Mock()
        task.query.query_type = "MyQuery"
        task.query.query_args = None
    started = _make_started_event()
    task.history = History(events=[started])
    return task


def _make_handler(emitter=None, registry=None) -> DecisionTaskHandler:
    client = _mock_client()
    if registry is None:
        registry = Registry()
    return DecisionTaskHandler(
        client=client,
        task_list=TASK_LIST,
        registry=registry,
        identity="test-id",
        metrics_emitter=emitter or _mock_emitter(),
    )


def _mock_registry() -> Mock:
    reg = Mock(spec=Registry)
    reg.get_workflow = Mock(return_value=Mock())
    return reg


# ---------------------------------------------------------------------------
# _outcome_from_decision helper
# ---------------------------------------------------------------------------


class TestOutcomeFromDecision:
    def test_completed(self):
        d = Decision(
            complete_workflow_execution_decision_attributes=CompleteWorkflowExecutionDecisionAttributes()
        )
        assert _outcome_from_decision(d) == "completed"

    def test_failed(self):
        from cadence.api.v1.common_pb2 import Failure

        d = Decision(
            fail_workflow_execution_decision_attributes=FailWorkflowExecutionDecisionAttributes(
                failure=Failure(reason="oops")
            )
        )
        assert _outcome_from_decision(d) == "failed"

    def test_continue_as_new(self):
        from cadence.api.v1.common_pb2 import WorkflowType

        d = Decision(
            continue_as_new_workflow_execution_decision_attributes=ContinueAsNewWorkflowExecutionDecisionAttributes(
                workflow_type=WorkflowType(name="MyWf")
            )
        )
        assert _outcome_from_decision(d) == "continue_as_new"

    def test_unknown_returns_none(self):
        d = Decision()
        assert _outcome_from_decision(d) is None


# ---------------------------------------------------------------------------
# DecisionTaskHandler: execution metrics
# ---------------------------------------------------------------------------


class TestDecisionExecutionMetrics:
    @pytest.mark.asyncio
    async def test_emits_execution_latency_on_success(self):
        emitter = _mock_emitter()
        handler = _make_handler(emitter, _mock_registry())
        task = _make_task()
        dr = DecisionResult(decisions=[])

        with (
            patch(
                "cadence.worker._decision_task_handler.iterate_history_events",
                return_value=_async_iter([_make_started_event()]),
            ),
            patch("cadence.worker._decision_task_handler.WorkflowEngine"),
            patch.object(handler, "_respond_decision_task_completed", new=AsyncMock()),
        ):
            loop = asyncio.get_event_loop()
            with patch.object(loop, "run_in_executor", new=AsyncMock(return_value=dr)):
                await handler._handle_task_implementation(task)

        emitter.with_tags.assert_called_once_with(EXPECTED_TAGS)
        histogram_names = [c.args[0] for c in _tagged(emitter).histogram.call_args_list]
        assert DECISION_EXECUTION_LATENCY in histogram_names

    @pytest.mark.asyncio
    async def test_emits_execution_failed_counter_on_engine_error(self):
        emitter = _mock_emitter()
        handler = _make_handler(emitter, _mock_registry())
        task = _make_task()

        with (
            patch(
                "cadence.worker._decision_task_handler.iterate_history_events",
                return_value=_async_iter([_make_started_event()]),
            ),
            patch("cadence.worker._decision_task_handler.WorkflowEngine"),
        ):
            loop = asyncio.get_event_loop()
            with patch.object(
                loop,
                "run_in_executor",
                new=AsyncMock(side_effect=RuntimeError("engine boom")),
            ):
                with pytest.raises(RuntimeError):
                    await handler._handle_task_implementation(task)

        _tagged(emitter).counter.assert_any_call(DECISION_EXECUTION_FAILED_COUNTER)
        histogram_names = [c.args[0] for c in _tagged(emitter).histogram.call_args_list]
        assert DECISION_EXECUTION_LATENCY in histogram_names


# ---------------------------------------------------------------------------
# DecisionTaskHandler: response metrics
# ---------------------------------------------------------------------------


class TestDecisionResponseMetrics:
    @pytest.mark.asyncio
    async def test_emits_response_latency_and_completed_counter_on_success(self):
        emitter = _mock_emitter()
        handler = _make_handler(emitter)
        task = _make_task()
        dr = DecisionResult(decisions=[])

        await handler._respond_decision_task_completed(task, dr, emitter)

        counter_names = [c.args[0] for c in emitter.counter.call_args_list]
        histogram_names = [c.args[0] for c in emitter.histogram.call_args_list]
        assert DECISION_TASK_COMPLETED_COUNTER in counter_names
        assert DECISION_RESPONSE_LATENCY in histogram_names

    @pytest.mark.asyncio
    async def test_emits_response_failed_counter_on_rpc_error(self):
        emitter = _mock_emitter()
        handler = _make_handler(emitter)
        handler._client.worker_stub.RespondDecisionTaskCompleted = AsyncMock(
            side_effect=RuntimeError("rpc failed")
        )
        task = _make_task()
        dr = DecisionResult(decisions=[])

        with pytest.raises(RuntimeError):
            await handler._respond_decision_task_completed(task, dr, emitter)

        counter_names = [c.args[0] for c in emitter.counter.call_args_list]
        histogram_names = [c.args[0] for c in emitter.histogram.call_args_list]
        assert DECISION_RESPONSE_FAILED_COUNTER in counter_names
        # Response latency is still recorded on failure (finally block).
        assert DECISION_RESPONSE_LATENCY in histogram_names

    @pytest.mark.asyncio
    async def test_falls_back_to_default_emitter_when_none_passed(self):
        emitter = _mock_emitter()
        handler = _make_handler(emitter)
        task = _make_task()
        dr = DecisionResult(decisions=[])

        await handler._respond_decision_task_completed(task, dr)

        counter_names = [c.args[0] for c in emitter.counter.call_args_list]
        assert DECISION_TASK_COMPLETED_COUNTER in counter_names

    @pytest.mark.asyncio
    async def test_query_completion_emits_no_counter(self):
        # Go/Java don't track query completions; DECISION_TASK_FORCE_COMPLETED
        # means something unrelated there (decision-heartbeat force-complete).
        from cadence.api.v1.query_pb2 import (
            WorkflowQueryResult,
            QUERY_RESULT_TYPE_ANSWERED,
        )

        emitter = _mock_emitter()
        handler = _make_handler(emitter)
        task = _make_task(with_query=True)
        result = WorkflowQueryResult(result_type=QUERY_RESULT_TYPE_ANSWERED)

        await handler._respond_query_task_completed(task, result)

        emitter.counter.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_workflow_outcome_metrics_emitted_when_respond_fails(self):
        # Regression: outcome metrics must not fire if the RPC to persist the decision fails.
        emitter = _mock_emitter()
        handler = _make_handler(emitter, _mock_registry())
        task = _make_task()
        dr = DecisionResult(
            decisions=[
                Decision(
                    complete_workflow_execution_decision_attributes=CompleteWorkflowExecutionDecisionAttributes()
                )
            ]
        )

        with (
            patch(
                "cadence.worker._decision_task_handler.iterate_history_events",
                return_value=_async_iter([_make_started_event()]),
            ),
            patch("cadence.worker._decision_task_handler.WorkflowEngine"),
        ):
            loop = asyncio.get_event_loop()
            with patch.object(loop, "run_in_executor", new=AsyncMock(return_value=dr)):
                # Make the respond RPC fail
                handler._client.worker_stub.RespondDecisionTaskCompleted = AsyncMock(
                    side_effect=RuntimeError("rpc failed")
                )
                with pytest.raises(RuntimeError):
                    await handler._handle_task_implementation(task)

        counter_names = [c.args[0] for c in _tagged(emitter).counter.call_args_list]
        assert WORKFLOW_COMPLETED_COUNTER not in counter_names
        assert WORKFLOW_END_TO_END_LATENCY not in [
            c.args[0] for c in _tagged(emitter).histogram.call_args_list
        ]


# ---------------------------------------------------------------------------
# DecisionTaskHandler: panic and workflow lifecycle metrics
# ---------------------------------------------------------------------------


class TestDecisionPanicAndLifecycleMetrics:
    @pytest.mark.asyncio
    async def test_handle_task_failure_does_not_emit_panic_counter(self):
        # DECISION_TASK_PANIC_COUNTER is scoped to workflow-engine execution
        # failures (matches Go's "decider panic"), not every decision-task
        # failure reason (e.g. unregistered workflow type, RPC errors).
        emitter = _mock_emitter()
        handler = _make_handler(emitter)
        task = _make_task()

        await handler.handle_task_failure(task, RuntimeError("boom"))

        counter_names = [c.args[0] for c in emitter.counter.call_args_list]
        assert DECISION_TASK_PANIC_COUNTER not in counter_names

    @pytest.mark.asyncio
    async def test_emits_panic_counter_on_workflow_engine_execution_failure(self):
        emitter = _mock_emitter()
        handler = _make_handler(emitter, _mock_registry())
        task = _make_task()

        with (
            patch(
                "cadence.worker._decision_task_handler.iterate_history_events",
                return_value=_async_iter([_make_started_event()]),
            ),
            patch("cadence.worker._decision_task_handler.WorkflowEngine"),
        ):
            loop = asyncio.get_event_loop()
            with patch.object(
                loop,
                "run_in_executor",
                new=AsyncMock(side_effect=RuntimeError("engine boom")),
            ):
                with pytest.raises(RuntimeError):
                    await handler._handle_task_implementation(task)

        counter_names = [c.args[0] for c in _tagged(emitter).counter.call_args_list]
        assert DECISION_TASK_PANIC_COUNTER in counter_names

    def test_emits_completed_counter_for_completed_outcome(self):
        emitter = _mock_emitter()
        handler = _make_handler(emitter)
        handler._emit_workflow_outcome_metrics(
            [
                Decision(
                    complete_workflow_execution_decision_attributes=CompleteWorkflowExecutionDecisionAttributes()
                )
            ],
            None,
            emitter,
        )

        counter_names = [c.args[0] for c in emitter.counter.call_args_list]
        assert WORKFLOW_COMPLETED_COUNTER in counter_names

    def test_emits_failed_counter_for_failed_outcome(self):
        emitter = _mock_emitter()
        handler = _make_handler(emitter)
        handler._emit_workflow_outcome_metrics(
            [
                Decision(
                    fail_workflow_execution_decision_attributes=FailWorkflowExecutionDecisionAttributes()
                )
            ],
            None,
            emitter,
        )
        counter_names = [c.args[0] for c in emitter.counter.call_args_list]
        assert WORKFLOW_FAILED_COUNTER in counter_names

    def test_emits_canceled_counter_for_canceled_outcome(self):
        emitter = _mock_emitter()
        handler = _make_handler(emitter)
        handler._emit_workflow_outcome_metrics(
            [Decision(cancel_workflow_execution_decision_attributes={})],
            None,
            emitter,
        )
        counter_names = [c.args[0] for c in emitter.counter.call_args_list]
        assert WORKFLOW_CANCELED_COUNTER in counter_names

    def test_emits_continue_as_new_counter(self):
        emitter = _mock_emitter()
        handler = _make_handler(emitter)
        handler._emit_workflow_outcome_metrics(
            [
                Decision(
                    continue_as_new_workflow_execution_decision_attributes=ContinueAsNewWorkflowExecutionDecisionAttributes()
                )
            ],
            None,
            emitter,
        )
        counter_names = [c.args[0] for c in emitter.counter.call_args_list]
        assert WORKFLOW_CONTINUE_AS_NEW_COUNTER in counter_names

    def test_emits_end_to_end_latency_when_event_time_set(self):
        emitter = _mock_emitter()
        handler = _make_handler(emitter)
        handler._emit_workflow_outcome_metrics(
            [
                Decision(
                    complete_workflow_execution_decision_attributes=CompleteWorkflowExecutionDecisionAttributes()
                )
            ],
            timedelta(seconds=10),
            emitter,
        )

        histogram_names = [c.args[0] for c in emitter.histogram.call_args_list]
        assert WORKFLOW_END_TO_END_LATENCY in histogram_names
        latency_call = next(
            c
            for c in emitter.histogram.call_args_list
            if c.args[0] == WORKFLOW_END_TO_END_LATENCY
        )
        assert timedelta(seconds=5) < latency_call.args[1] < timedelta(seconds=20)

    def test_no_end_to_end_latency_when_event_time_zero(self):
        emitter = _mock_emitter()
        handler = _make_handler(emitter)
        handler._emit_workflow_outcome_metrics(
            [
                Decision(
                    complete_workflow_execution_decision_attributes=CompleteWorkflowExecutionDecisionAttributes()
                )
            ],
            None,
            emitter,
        )

        histogram_names = [c.args[0] for c in emitter.histogram.call_args_list]
        assert WORKFLOW_END_TO_END_LATENCY not in histogram_names


# ---------------------------------------------------------------------------
# iterate_history_events: paginated fetch metrics
# ---------------------------------------------------------------------------


class TestHistoryFetchMetrics:
    @pytest.mark.asyncio
    async def test_emits_get_history_metrics_per_page(self):
        from cadence._internal.workflow.history_event_iterator import (
            iterate_history_events,
        )
        from cadence.api.v1.service_workflow_pb2 import (
            GetWorkflowExecutionHistoryResponse,
        )
        from cadence.api.v1.history_pb2 import History

        emitter = _mock_emitter()

        client = _mock_client()
        second_page_response = GetWorkflowExecutionHistoryResponse(
            history=History(events=[_make_started_event()]),
            next_page_token=b"",
        )
        client.workflow_stub.GetWorkflowExecutionHistory = AsyncMock(
            return_value=second_page_response
        )

        # Build a Mock task but with a real WorkflowExecution so protobuf construction works
        task = _make_task()
        task.workflow_execution = WorkflowExecution(workflow_id="wf-1", run_id="run-1")
        task.next_page_token = b"page-token"

        events = [e async for e in iterate_history_events(task, client, emitter)]

        assert len(events) == 2
        counter_names = [c.args[0] for c in emitter.counter.call_args_list]
        assert counter_names == [
            WORKFLOW_GET_HISTORY_COUNTER,
            WORKFLOW_GET_HISTORY_SUCCEED_COUNTER,
        ]
        histogram_names = [c.args[0] for c in emitter.histogram.call_args_list]
        assert WORKFLOW_GET_HISTORY_LATENCY in histogram_names

    @pytest.mark.asyncio
    async def test_emits_get_history_failed_counter_on_error(self):
        from cadence._internal.workflow.history_event_iterator import (
            iterate_history_events,
        )

        emitter = _mock_emitter()

        client = _mock_client()
        client.workflow_stub.GetWorkflowExecutionHistory = AsyncMock(
            side_effect=CadenceRpcError("unavailable", StatusCode.UNAVAILABLE)
        )

        task = _make_task()
        task.workflow_execution = WorkflowExecution(workflow_id="wf-1", run_id="run-1")
        task.next_page_token = b"page-token"

        events = []
        with pytest.raises(CadenceRpcError):
            async for event in iterate_history_events(task, client, emitter):
                events.append(event)

        # The events of the first page are still returned before the fetch fails
        assert len(events) == 1
        counter_names = [c.args[0] for c in emitter.counter.call_args_list]
        assert counter_names == [
            WORKFLOW_GET_HISTORY_COUNTER,
            WORKFLOW_GET_HISTORY_FAILED_COUNTER,
        ]
        emitter.histogram.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_metrics_emitted_for_single_page(self):
        from cadence._internal.workflow.history_event_iterator import (
            iterate_history_events,
        )

        emitter = _mock_emitter()
        client = _mock_client()
        task = _make_task()  # next_page_token = b"" → no RPC

        events = [e async for e in iterate_history_events(task, client, emitter)]

        assert len(events) == 1
        emitter.counter.assert_not_called()
        emitter.histogram.assert_not_called()


# ---------------------------------------------------------------------------
# DecisionTaskHandler: nondeterminism metrics
# ---------------------------------------------------------------------------


async def _handle_task_with_engine_error(
    handler: DecisionTaskHandler, error: BaseException
) -> None:
    with (
        patch(
            "cadence.worker._decision_task_handler.iterate_history_events",
            return_value=_async_iter([_make_started_event()]),
        ),
        patch("cadence.worker._decision_task_handler.WorkflowEngine"),
    ):
        loop = asyncio.get_event_loop()
        with patch.object(loop, "run_in_executor", new=AsyncMock(side_effect=error)):
            with pytest.raises(type(error)):
                await handler._handle_task_implementation(_make_task())


def _non_deterministic_error_calls(emitter: Mock) -> list:
    return [
        c
        for c in _tagged(emitter).counter.call_args_list
        if c.args[0] == NON_DETERMINISTIC_ERROR
    ]


class TestNonDeterminismMetrics:
    @pytest.mark.asyncio
    async def test_emits_non_deterministic_error_counter(self):
        emitter = _mock_emitter()
        handler = _make_handler(emitter, _mock_registry())

        await _handle_task_with_engine_error(handler, NonDeterminismError(None, None))

        emitter.with_tags.assert_called_once_with(EXPECTED_TAGS)
        _tagged(emitter).counter.assert_any_call(NON_DETERMINISTIC_ERROR)
        assert len(_non_deterministic_error_calls(emitter)) == 1
        # The generic decision failure metrics are still emitted.
        _tagged(emitter).counter.assert_any_call(DECISION_EXECUTION_FAILED_COUNTER)
        _tagged(emitter).counter.assert_any_call(DECISION_TASK_PANIC_COUNTER)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(RuntimeError("engine boom"), id="exception"),
            pytest.param(FatalDecisionError("fatal"), id="fatal decision error"),
        ],
    )
    async def test_no_non_deterministic_error_counter_for_other_failures(
        self, error: BaseException
    ):
        emitter = _mock_emitter()
        handler = _make_handler(emitter, _mock_registry())

        await _handle_task_with_engine_error(handler, error)

        assert _non_deterministic_error_calls(emitter) == []
        _tagged(emitter).counter.assert_any_call(DECISION_EXECUTION_FAILED_COUNTER)

    @pytest.mark.asyncio
    async def test_emits_non_deterministic_error_counter_on_replay_mismatch(self):
        registry = Registry()

        @registry.workflow(name=WF_TYPE)
        class NoActivityWorkflow:
            @workflow.run
            async def run(self) -> str:
                return "done"

        # History recorded by a previous version of the workflow that scheduled an
        # activity before completing. Replaying it with the new code completes the
        # workflow instead, which is nondeterministic.
        task = _make_task()
        task.history = History(
            events=[
                _make_started_event(),
                HistoryEvent(
                    event_id=2,
                    decision_task_scheduled_event_attributes=DecisionTaskScheduledEventAttributes(),
                ),
                HistoryEvent(
                    event_id=3,
                    decision_task_started_event_attributes=DecisionTaskStartedEventAttributes(
                        scheduled_event_id=2
                    ),
                ),
                HistoryEvent(
                    event_id=4,
                    decision_task_completed_event_attributes=DecisionTaskCompletedEventAttributes(
                        scheduled_event_id=2, started_event_id=3
                    ),
                ),
                HistoryEvent(
                    event_id=5,
                    activity_task_scheduled_event_attributes=ActivityTaskScheduledEventAttributes(
                        activity_id="0",
                        activity_type=ActivityType(name="removed_activity"),
                        decision_task_completed_event_id=4,
                    ),
                ),
                HistoryEvent(
                    event_id=6,
                    decision_task_scheduled_event_attributes=DecisionTaskScheduledEventAttributes(),
                ),
                HistoryEvent(
                    event_id=7,
                    decision_task_started_event_attributes=DecisionTaskStartedEventAttributes(
                        scheduled_event_id=6
                    ),
                ),
            ]
        )
        emitter = _mock_emitter()
        handler = _make_handler(emitter, registry)

        with pytest.raises(NonDeterminismError):
            await handler._handle_task_implementation(task)

        _tagged(emitter).counter.assert_any_call(NON_DETERMINISTIC_ERROR)
        assert len(_non_deterministic_error_calls(emitter)) == 1


# ---------------------------------------------------------------------------
# DecisionTaskHandler: get_version mismatches
# ---------------------------------------------------------------------------


class TestVersionMismatchReporting:
    async def _run_engine_failure(self, emitter: Mock, error: BaseException) -> None:
        handler = _make_handler(emitter, _mock_registry())
        task = _make_task()
        with (
            patch(
                "cadence.worker._decision_task_handler.iterate_history_events",
                return_value=_async_iter([_make_started_event()]),
            ),
            patch("cadence.worker._decision_task_handler.WorkflowEngine"),
        ):
            loop = asyncio.get_event_loop()
            with patch.object(
                loop, "run_in_executor", new=AsyncMock(side_effect=error)
            ):
                with pytest.raises(type(error)):
                    await handler._handle_task_implementation(task)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "version, expected_type",
        [(2, "toonew"), (0, "tooold")],
    )
    async def test_counts_a_version_mismatch_instead_of_a_panic(
        self, version: int, expected_type: str
    ):
        emitter = _mock_emitter()

        await self._run_engine_failure(
            emitter, VersionMismatchError("change", version, 1, 1)
        )

        _tagged(emitter).counter.assert_any_call(
            DECISION_TASK_VERSION_MISMATCH_COUNTER,
            tags={TAG_VERSION_MISMATCH_TYPE: expected_type},
        )
        counter_names = [c.args[0] for c in _tagged(emitter).counter.call_args_list]
        assert DECISION_TASK_PANIC_COUNTER not in counter_names
        # The decision execution still failed, as in the Go client.
        assert counter_names.count(DECISION_EXECUTION_FAILED_COUNTER) == 1

    @pytest.mark.asyncio
    async def test_other_fatal_errors_still_count_as_panics(self):
        emitter = _mock_emitter()

        await self._run_engine_failure(emitter, FatalDecisionError("fatal"))

        counter_names = [c.args[0] for c in _tagged(emitter).counter.call_args_list]
        assert DECISION_TASK_PANIC_COUNTER in counter_names
        assert DECISION_EXECUTION_FAILED_COUNTER in counter_names
        assert DECISION_TASK_VERSION_MISMATCH_COUNTER not in counter_names

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "version, expected_level",
        [(2, logging.WARNING), (0, logging.ERROR)],
    )
    async def test_logs_once_at_the_expected_level(
        self, caplog, version: int, expected_level: int
    ):
        handler = _make_handler(_mock_emitter(), _mock_registry())
        error = VersionMismatchError("change", version, 1, 1)

        with (
            caplog.at_level(logging.DEBUG),
            patch.object(
                handler,
                "_handle_task_implementation",
                new=AsyncMock(side_effect=error),
            ),
        ):
            await handler.handle_task(_make_task())

        mismatches = [
            r for r in caplog.records if r.getMessage() == "Workflow version mismatch."
        ]
        assert len(mismatches) == 1
        record = mismatches[0]
        assert record.levelno == expected_level
        # The traceback shows which get_version call failed.
        assert record.exc_info is not None and record.exc_info[1] is error
        assert record.error_type == "VersionMismatchError"
        assert record.version_mismatch_type == error.mismatch_type.value
        assert record.is_query_task is False
        assert not [
            r
            for r in caplog.records
            if r.getMessage() == "Decision task processing failure"
        ]
        # The decision task still fails, so it is retried.
        handler._client.worker_stub.RespondDecisionTaskFailed.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "version, expected_level",
        [(2, logging.WARNING), (0, logging.ERROR)],
    )
    async def test_query_task_logs_once_and_fails_the_query(
        self, caplog, version: int, expected_level: int
    ):
        handler = _make_handler(_mock_emitter(), _mock_registry())
        error = VersionMismatchError("change", version, 1, 1)
        task = _make_task(with_query=True)

        with (
            caplog.at_level(logging.DEBUG),
            patch.object(
                handler,
                "_handle_task_implementation",
                new=AsyncMock(side_effect=error),
            ),
        ):
            await handler.handle_task(task)

        mismatches = [
            r for r in caplog.records if r.getMessage() == "Workflow version mismatch."
        ]
        assert len(mismatches) == 1
        assert mismatches[0].levelno == expected_level
        assert mismatches[0].is_query_task is True
        assert not [
            r
            for r in caplog.records
            if r.getMessage() == "Decision task processing failure"
        ]

        stub = handler._client.worker_stub
        stub.RespondQueryTaskCompleted.assert_awaited_once()
        request = stub.RespondQueryTaskCompleted.await_args.args[0]
        assert request.task_token == task.task_token
        assert request.result.result_type == QUERY_RESULT_TYPE_FAILED
        assert request.result.error_message == str(error)
        stub.RespondDecisionTaskFailed.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("with_query", [False, True])
    async def test_other_failures_are_logged_once_with_the_traceback(
        self, caplog, with_query: bool
    ):
        handler = _make_handler(_mock_emitter(), _mock_registry())
        error = FatalDecisionError("fatal")

        with (
            caplog.at_level(logging.DEBUG),
            patch.object(
                handler,
                "_handle_task_implementation",
                new=AsyncMock(side_effect=error),
            ),
        ):
            await handler.handle_task(_make_task(with_query=with_query))

        failures = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert len(failures) == 1
        record = failures[0]
        assert record.getMessage() == "Decision task processing failure"
        assert record.levelno == logging.ERROR
        assert record.exc_info is not None and record.exc_info[1] is error
        assert record.error_type == "FatalDecisionError"
        assert record.is_query_task is with_query


# ---------------------------------------------------------------------------
# DecisionTaskHandler: failure logging
# ---------------------------------------------------------------------------


class TestFailureLogging:
    @staticmethod
    def _errors(caplog):
        return [r for r in caplog.records if r.levelno >= logging.WARNING]

    @pytest.mark.asyncio
    async def test_unregistered_workflow_type_is_logged_once(self, caplog):
        # The default registry is empty, so the workflow type is not found.
        handler = _make_handler()

        with caplog.at_level(logging.DEBUG):
            await handler.handle_task(_make_task())

        errors = self._errors(caplog)
        assert len(errors) == 1
        assert errors[0].getMessage() == "Decision task processing failure"
        assert errors[0].error_type == "KeyError"
        handler._client.worker_stub.RespondDecisionTaskFailed.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_unregistered_workflow_type_on_a_query_task_is_logged_once(
        self, caplog
    ):
        handler = _make_handler()

        with caplog.at_level(logging.DEBUG):
            await handler.handle_task(_make_task(with_query=True))

        errors = self._errors(caplog)
        assert len(errors) == 1
        assert errors[0].getMessage() == "Workflow type not found in registry"
        handler._client.worker_stub.RespondQueryTaskCompleted.assert_awaited_once()
        handler._client.worker_stub.RespondDecisionTaskFailed.assert_not_called()

    @pytest.mark.asyncio
    async def test_missing_workflow_execution_is_logged_once(self, caplog):
        handler = _make_handler()
        task = _make_task()
        task.workflow_execution = None

        with caplog.at_level(logging.DEBUG):
            await handler.handle_task(task)

        errors = self._errors(caplog)
        assert len(errors) == 1
        assert errors[0].getMessage() == "Decision task processing failure"
        assert errors[0].error_type == "ValueError"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _async_iter(items):
    for item in items:
        yield item
