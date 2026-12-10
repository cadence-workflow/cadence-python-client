#!/usr/bin/env python3
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, List, Mapping

import pytest
from cadence.api.v1.common_pb2 import ActivityType, Header, Payload, WorkflowType
from google.protobuf.duration_pb2 import Duration
from cadence.api.v1.decision_pb2 import (
    CancelTimerDecisionAttributes,
    CancelWorkflowExecutionDecisionAttributes,
    Decision,
    StartTimerDecisionAttributes,
)
from cadence.api.v1.history_pb2 import (
    ActivityTaskScheduledEventAttributes,
    DecisionTaskCompletedEventAttributes,
    DecisionTaskScheduledEventAttributes,
    DecisionTaskStartedEventAttributes,
    HistoryEvent,
    MarkerRecordedEventAttributes,
    StartChildWorkflowExecutionInitiatedEventAttributes,
    TimerFiredEventAttributes,
    TimerStartedEventAttributes,
    UpsertWorkflowSearchAttributesEventAttributes,
    WorkflowExecutionCancelRequestedEventAttributes,
    WorkflowExecutionCompletedEventAttributes,
    WorkflowExecutionStartedEventAttributes,
)
from cadence._internal.workflow.deterministic_event_loop import (
    DecisionAbortedError,
    FatalDecisionError,
    fail_decision,
)
from cadence._internal.workflow.statemachine.marker_state_machine import (
    MARKER_HEADER_KEY,
    VERSION_MARKER_NAME,
    encode_marker_header,
)
from cadence._internal.workflow.versioning import (
    VersionMismatchError,
    VersionMismatchType,
    encode_version_marker_details,
)
from cadence._internal.workflow.workflow_engine import WorkflowEngine
from cadence import workflow
from cadence.data_converter import DefaultDataConverter
from cadence.workflow import (
    SearchAttributeType,
    WorkflowDefinition,
    WorkflowDefinitionOptions,
    WorkflowInfo,
    WorkflowInterceptor,
    WorkflowInterceptorFactory,
)


class TestWorkflow:
    @workflow.run
    async def echo(self, input_data):
        return f"echo: {input_data}"


class UncaughtCancellationWorkflow:
    @workflow.run
    async def run(self):
        await workflow.wait_condition(lambda: False)
        return "unreachable"


class CaughtCancellationWorkflow:
    @workflow.run
    async def run(self):
        try:
            await workflow.wait_condition(lambda: False)
        except asyncio.CancelledError as e:
            return f"caught:{e.args[0]}"
        return "unreachable"


class CleanupCancellationWorkflow:
    @workflow.run
    async def run(self):
        try:
            await workflow.wait_condition(lambda: False)
        except asyncio.CancelledError as e:
            cause = e.args[0] if e.args else ""
            return f"cleanup:{cause}:{workflow.is_cancel_requested()}"
        return "unreachable"


class SelfCancelWorkflow:
    @workflow.run
    async def run(self):
        raise asyncio.CancelledError("self-cancelled")


class ShieldedCleanupCancellationWorkflow:
    @workflow.run
    async def run(self):
        try:
            await asyncio.shield(
                workflow.execute_activity(
                    "act", str, schedule_to_close_timeout=timedelta(minutes=5)
                )
            )
        except asyncio.CancelledError:
            await workflow.execute_activity(
                "cleanup", str, schedule_to_close_timeout=timedelta(minutes=5)
            )
            return "cleanup-done"
        return "unreachable"


class PendingActivityCancellationWorkflow:
    @workflow.run
    async def run(self):
        try:
            await workflow.execute_activity(
                "act", str, schedule_to_close_timeout=timedelta(minutes=5)
            )
        except asyncio.CancelledError as e:
            arg = e.args[0] if e.args else ""
            return f"activity-cancelled:{arg}"
        return "unreachable"


class PendingTimerCancellationWorkflow:
    @workflow.run
    async def run(self):
        try:
            await workflow.sleep(timedelta(minutes=5))
        except asyncio.CancelledError as e:
            arg = e.args[0] if e.args else ""
            return f"timer-cancelled:{arg}"
        return "unreachable"


class PendingChildWorkflowCancellationWorkflow:
    @workflow.run
    async def run(self):
        try:
            await workflow.execute_child_workflow(
                "Child",
                str,
                workflow_id="child",
                execution_start_to_close_timeout=timedelta(minutes=5),
            )
        except asyncio.CancelledError:
            return "child-cancelled"
        return "unreachable"


class UpsertThenWaitWorkflow:
    @workflow.run
    async def run(self):
        workflow.upsert_search_attributes({"CustomIntField": 1})
        await workflow.wait_condition(lambda: False)
        return "unreachable"


class TaskGroupFatalWorkflow:
    @workflow.run
    async def run(self):
        async def fail():
            fail_decision(FatalDecisionError("fatal"))

        async with asyncio.TaskGroup() as tg:
            tg.create_task(fail())
        return "unreachable"


class GetVersionWorkflow:
    @workflow.run
    async def run(self):
        return workflow.get_version("change", 1, 1)


class ScheduleAfterFatalWorkflow:
    attempts: list[object] = []

    @workflow.run
    async def run(self):
        try:
            fail_decision(FatalDecisionError("fatal"))
        except BaseException:
            pass
        try:
            workflow.upsert_search_attributes({"CustomIntField": 1})
        except BaseException as e:
            self.attempts.append(type(e))
        await workflow.wait_condition(lambda: False)


class RecordTimeWorkflow:
    times: list[tuple[datetime, float]] = []

    @workflow.run
    async def run(self):
        self.times.append((workflow.now(), asyncio.get_running_loop().time()))
        await workflow.sleep(timedelta(seconds=5))
        self.times.append((workflow.now(), asyncio.get_running_loop().time()))
        await workflow.wait_condition(lambda: False)


class AsyncioSleepWorkflow:
    times: list[float] = []

    @workflow.run
    async def run(self):
        self.times.append(asyncio.get_running_loop().time())
        await asyncio.sleep(5)
        self.times.append(asyncio.get_running_loop().time())
        await workflow.wait_condition(lambda: False)


class SubSecondSleepWorkflow:
    @workflow.run
    async def run(self):
        await workflow.sleep(timedelta(milliseconds=500))


class AsyncioTimeoutWorkflow:
    @workflow.run
    async def run(self):
        async with asyncio.timeout(10):
            await workflow.sleep(timedelta(seconds=5))
        await workflow.wait_condition(lambda: False)


class FailingTimerInterceptor(WorkflowInterceptor):
    async def start_timer(self, duration: timedelta) -> None:
        raise ValueError("no timers")


class RewritingUpsertInterceptor(WorkflowInterceptor):
    def __init__(self, next: WorkflowInterceptor) -> None:
        super().__init__(next)
        self.calls: list[Mapping[str, Any]] = []

    def upsert_search_attributes(
        self, attributes: Mapping[str, SearchAttributeType | list[SearchAttributeType]]
    ) -> None:
        self.calls.append(attributes)
        super().upsert_search_attributes({"CustomIntField": 2})


class TestWorkflowEngine:
    """Unit tests for WorkflowEngine."""

    @pytest.fixture
    def echo_workflow_definition(self) -> WorkflowDefinition:
        """Create a mock workflow definition."""
        workflow_opts = WorkflowDefinitionOptions(name="test_workflow")
        return WorkflowDefinition.wrap(TestWorkflow, workflow_opts)

    @pytest.fixture
    def simple_workflow_events(self) -> List[HistoryEvent]:
        return [
            HistoryEvent(
                event_id=1,
                workflow_execution_started_event_attributes=WorkflowExecutionStartedEventAttributes(
                    input=Payload(data=b'"test-input"')
                ),
            ),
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
                    scheduled_event_id=2,
                ),
            ),
            HistoryEvent(
                event_id=5,
                workflow_execution_completed_event_attributes=WorkflowExecutionCompletedEventAttributes(
                    result=Payload(data=b'"echo: test-input"')
                ),
            ),
        ]

    def test_process_simple_workflow(
        self,
        echo_workflow_definition: WorkflowDefinition,
        simple_workflow_events: List[HistoryEvent],
    ):
        workflow_engine = create_workflow_engine(echo_workflow_definition)
        decision_result = workflow_engine.process_decision(simple_workflow_events[:3])
        assert len(decision_result.decisions) == 1
        assert decision_result.decisions[
            0
        ].complete_workflow_execution_decision_attributes.result == Payload(
            data=b'"echo: test-input"'
        )

    def test_uncaught_workflow_cancellation_closes_as_canceled(self):
        workflow_engine = create_workflow_engine(
            WorkflowDefinition.wrap(
                UncaughtCancellationWorkflow,
                WorkflowDefinitionOptions(name="uncaught_cancel_workflow"),
            )
        )
        _start_waiting_workflow(workflow_engine)

        decision_result = workflow_engine.process_decision(
            _history_with_cancel_request("user requested")
        )

        assert len(decision_result.decisions) == 1
        assert decision_result.decisions[
            0
        ].cancel_workflow_execution_decision_attributes == (
            CancelWorkflowExecutionDecisionAttributes(
                details=DefaultDataConverter().to_data(["user requested"])
            )
        )

    def test_caught_workflow_cancellation_can_complete(self):
        workflow_engine = create_workflow_engine(
            WorkflowDefinition.wrap(
                CaughtCancellationWorkflow,
                WorkflowDefinitionOptions(name="caught_cancel_workflow"),
            )
        )
        _start_waiting_workflow(workflow_engine)

        decision_result = workflow_engine.process_decision(
            _history_with_cancel_request("user requested")
        )

        assert len(decision_result.decisions) == 1
        assert (
            decision_result.decisions[
                0
            ].complete_workflow_execution_decision_attributes.result
            == DefaultDataConverter().to_data(["caught:user requested"])
        )

    def test_caught_workflow_cancellation_can_run_cleanup(self):
        workflow_engine = create_workflow_engine(
            WorkflowDefinition.wrap(
                CleanupCancellationWorkflow,
                WorkflowDefinitionOptions(name="cleanup_cancel_workflow"),
            )
        )
        _start_waiting_workflow(workflow_engine)

        decision_result = workflow_engine.process_decision(
            _history_with_cancel_request("cleanup requested")
        )

        assert len(decision_result.decisions) == 1
        assert (
            decision_result.decisions[
                0
            ].complete_workflow_execution_decision_attributes.result
            == DefaultDataConverter().to_data(["cleanup:cleanup requested:True"])
        )

    def test_root_cancel_interrupts_awaited_activity_and_requests_cancel(
        self,
    ):
        workflow_engine = create_workflow_engine(
            WorkflowDefinition.wrap(
                PendingActivityCancellationWorkflow,
                WorkflowDefinitionOptions(name="pending_activity_cancel_workflow"),
            )
        )
        decision_result = workflow_engine.process_decision(
            _history_with_cancel_request(
                "activity cancel",
                output_events=[
                    _event(
                        5,
                        activity_task_scheduled_event_attributes=ActivityTaskScheduledEventAttributes(
                            activity_id="0",
                            activity_type=ActivityType(name="act"),
                        ),
                    )
                ],
            )
        )

        assert len(decision_result.decisions) == 2
        assert (
            decision_result.decisions[0].WhichOneof("attributes")
            == "request_cancel_activity_task_decision_attributes"
        )
        assert (
            decision_result.decisions[
                0
            ].request_cancel_activity_task_decision_attributes.activity_id
            == "0"
        )
        assert (
            decision_result.decisions[
                1
            ].complete_workflow_execution_decision_attributes.result
            == DefaultDataConverter().to_data(["activity-cancelled:activity cancel"])
        )

    def test_root_cancel_interrupts_awaited_timer_and_requests_cancel(self):
        workflow_engine = create_workflow_engine(
            WorkflowDefinition.wrap(
                PendingTimerCancellationWorkflow,
                WorkflowDefinitionOptions(name="pending_timer_cancel_workflow"),
            )
        )
        decision_result = workflow_engine.process_decision(
            _history_with_cancel_request(
                "timer cancel",
                output_events=[
                    _event(
                        5,
                        timer_started_event_attributes=TimerStartedEventAttributes(
                            timer_id="0"
                        ),
                    )
                ],
            )
        )

        assert len(decision_result.decisions) == 2
        assert (
            decision_result.decisions[0].WhichOneof("attributes")
            == "cancel_timer_decision_attributes"
        )
        assert (
            decision_result.decisions[0].cancel_timer_decision_attributes.timer_id
            == "0"
        )
        assert (
            decision_result.decisions[
                1
            ].complete_workflow_execution_decision_attributes.result
            == DefaultDataConverter().to_data(["timer-cancelled:timer cancel"])
        )

    def test_root_cancel_interrupts_awaited_child_and_requests_cancel(self):
        workflow_engine = create_workflow_engine(
            WorkflowDefinition.wrap(
                PendingChildWorkflowCancellationWorkflow,
                WorkflowDefinitionOptions(name="pending_child_cancel_workflow"),
            )
        )
        decision_result = workflow_engine.process_decision(
            _history_with_cancel_request(
                "child cancel",
                output_events=[
                    _event(
                        5,
                        start_child_workflow_execution_initiated_event_attributes=StartChildWorkflowExecutionInitiatedEventAttributes(
                            workflow_id="child",
                            workflow_type=WorkflowType(name="Child"),
                        ),
                    )
                ],
            )
        )

        assert len(decision_result.decisions) == 2
        assert (
            decision_result.decisions[0].WhichOneof("attributes")
            == "request_cancel_external_workflow_execution_decision_attributes"
        )
        cancel_attrs = decision_result.decisions[
            0
        ].request_cancel_external_workflow_execution_decision_attributes
        assert cancel_attrs.workflow_execution.workflow_id == "child"
        assert (
            decision_result.decisions[
                1
            ].complete_workflow_execution_decision_attributes.result
            == DefaultDataConverter().to_data(["child-cancelled"])
        )

    def test_shielded_activity_survives_root_cancel_and_cleanup_can_schedule_activity(
        self,
    ):
        workflow_engine = create_workflow_engine(
            WorkflowDefinition.wrap(
                ShieldedCleanupCancellationWorkflow,
                WorkflowDefinitionOptions(name="shielded_cleanup_cancel_workflow"),
            )
        )
        decision_result = workflow_engine.process_decision(
            _history_with_cancel_request(
                "cleanup requested",
                output_events=[
                    _event(
                        5,
                        activity_task_scheduled_event_attributes=ActivityTaskScheduledEventAttributes(
                            activity_id="0",
                            activity_type=ActivityType(name="act"),
                        ),
                    )
                ],
            )
        )

        assert len(decision_result.decisions) == 1
        assert (
            decision_result.decisions[0].WhichOneof("attributes")
            == "schedule_activity_task_decision_attributes"
        )
        attrs = decision_result.decisions[0].schedule_activity_task_decision_attributes
        assert attrs.activity_id == "1"
        assert attrs.activity_type == ActivityType(name="cleanup")

    def test_self_cancel_via_cancelled_error_closes_as_canceled(self):
        workflow_engine = create_workflow_engine(
            WorkflowDefinition.wrap(
                SelfCancelWorkflow,
                WorkflowDefinitionOptions(name="self_cancel_workflow"),
            )
        )

        decision_result = workflow_engine.process_decision(
            [
                _event(
                    1,
                    workflow_execution_started_event_attributes=WorkflowExecutionStartedEventAttributes(),
                ),
                _event(
                    2,
                    decision_task_scheduled_event_attributes=DecisionTaskScheduledEventAttributes(),
                ),
                _event(
                    3,
                    decision_task_started_event_attributes=DecisionTaskStartedEventAttributes(
                        scheduled_event_id=2
                    ),
                ),
            ]
        )

        assert len(decision_result.decisions) == 1
        assert decision_result.decisions[
            0
        ].cancel_workflow_execution_decision_attributes == (
            CancelWorkflowExecutionDecisionAttributes(
                details=DefaultDataConverter().to_data(["self-cancelled"])
            )
        )

    def test_upsert_search_attributes_emits_decision(self):
        workflow_engine = create_workflow_engine(
            WorkflowDefinition.wrap(
                UpsertThenWaitWorkflow,
                WorkflowDefinitionOptions(name="upsert_then_wait"),
            )
        )
        decision_result = workflow_engine.process_decision(
            [
                _event(
                    1,
                    workflow_execution_started_event_attributes=WorkflowExecutionStartedEventAttributes(),
                ),
                _event(
                    2,
                    decision_task_scheduled_event_attributes=DecisionTaskScheduledEventAttributes(),
                ),
                _event(
                    3,
                    decision_task_started_event_attributes=DecisionTaskStartedEventAttributes(
                        scheduled_event_id=2
                    ),
                ),
            ]
        )

        assert len(decision_result.decisions) == 1
        indexed = decision_result.decisions[
            0
        ].upsert_workflow_search_attributes_decision_attributes.search_attributes.indexed_fields
        assert indexed["CustomIntField"].data == b"1"
        assert workflow_engine.info().search_attributes == {"CustomIntField": 1}

    def test_interceptor_wraps_workflow_calls(self):
        interceptors: list[RewritingUpsertInterceptor] = []

        def factory(next: WorkflowInterceptor) -> WorkflowInterceptor:
            interceptors.append(RewritingUpsertInterceptor(next))
            return interceptors[-1]

        workflow_engine = create_workflow_engine(
            WorkflowDefinition.wrap(
                UpsertThenWaitWorkflow,
                WorkflowDefinitionOptions(name="upsert_then_wait"),
            ),
            factory,
        )
        decision_result = workflow_engine.process_decision(_start_events())

        assert interceptors[0].calls == [{"CustomIntField": 1}]
        assert len(decision_result.decisions) == 1
        indexed = decision_result.decisions[
            0
        ].upsert_workflow_search_attributes_decision_attributes.search_attributes.indexed_fields
        assert indexed["CustomIntField"].data == b"2"

    def test_now_is_decision_task_started_time(self):
        RecordTimeWorkflow.times = []
        workflow_engine = create_workflow_engine(
            WorkflowDefinition.wrap(
                RecordTimeWorkflow,
                WorkflowDefinitionOptions(name="record_time_workflow"),
            )
        )

        workflow_engine.process_decision(_timer_fired_history())

        # The replayed decision uses its started time (3), not its completed time (4).
        assert RecordTimeWorkflow.times == [
            (datetime.fromtimestamp(3, tz=timezone.utc), 3.0),
            (datetime.fromtimestamp(8, tz=timezone.utc), 8.0),
        ]

    def test_now_does_not_move_backwards(self):
        RecordTimeWorkflow.times = []
        workflow_engine = create_workflow_engine(
            WorkflowDefinition.wrap(
                RecordTimeWorkflow,
                WorkflowDefinitionOptions(name="record_time_workflow"),
            )
        )
        history = _timer_fired_history()
        history[-1].event_time.FromDatetime(datetime.fromtimestamp(1, tz=timezone.utc))

        workflow_engine.process_decision(history)

        assert RecordTimeWorkflow.times == [
            (datetime.fromtimestamp(3, tz=timezone.utc), 3.0),
            (datetime.fromtimestamp(3, tz=timezone.utc), 3.0),
        ]

    def test_asyncio_sleep_starts_workflow_timer(self):
        workflow_engine = create_workflow_engine(
            WorkflowDefinition.wrap(
                AsyncioSleepWorkflow,
                WorkflowDefinitionOptions(name="asyncio_sleep_workflow"),
            )
        )

        decision_result = workflow_engine.process_decision(_start_events())

        assert decision_result.decisions == [
            Decision(
                start_timer_decision_attributes=StartTimerDecisionAttributes(
                    timer_id="0", start_to_fire_timeout=Duration(seconds=5)
                )
            )
        ]

    def test_asyncio_sleep_resumes_when_timer_fires(self):
        AsyncioSleepWorkflow.times = []
        workflow_engine = create_workflow_engine(
            WorkflowDefinition.wrap(
                AsyncioSleepWorkflow,
                WorkflowDefinitionOptions(name="asyncio_sleep_workflow"),
            )
        )

        workflow_engine.process_decision(_timer_fired_history())

        assert AsyncioSleepWorkflow.times == [3.0, 8.0]

    def test_asyncio_timer_failure_fails_decision(self):
        workflow_engine = create_workflow_engine(
            WorkflowDefinition.wrap(
                AsyncioSleepWorkflow,
                WorkflowDefinitionOptions(name="asyncio_sleep_workflow"),
            ),
            FailingTimerInterceptor,
        )

        with pytest.raises(FatalDecisionError, match="workflow timer failed") as exc:
            workflow_engine.process_decision(_start_events())

        assert isinstance(exc.value.__cause__, ValueError)

    def test_timer_rounds_up_to_whole_seconds(self):
        workflow_engine = create_workflow_engine(
            WorkflowDefinition.wrap(
                SubSecondSleepWorkflow,
                WorkflowDefinitionOptions(name="sub_second_sleep_workflow"),
            )
        )

        decision_result = workflow_engine.process_decision(_start_events())

        assert decision_result.decisions == [
            Decision(
                start_timer_decision_attributes=StartTimerDecisionAttributes(
                    timer_id="0", start_to_fire_timeout=Duration(seconds=1)
                )
            )
        ]

    def test_asyncio_timeout_cancels_workflow_timer(self):
        workflow_engine = create_workflow_engine(
            WorkflowDefinition.wrap(
                AsyncioTimeoutWorkflow,
                WorkflowDefinitionOptions(name="asyncio_timeout_workflow"),
            )
        )
        # workflow.sleep starts timer "0", then the timeout starts timer "1".
        # Timer "0" fires first, so the timeout's timer is cancelled.
        history = [
            *_start_events(),
            _event(
                4,
                decision_task_completed_event_attributes=DecisionTaskCompletedEventAttributes(
                    scheduled_event_id=2, started_event_id=3
                ),
            ),
            _event(
                5,
                timer_started_event_attributes=TimerStartedEventAttributes(
                    timer_id="0", decision_task_completed_event_id=4
                ),
            ),
            _event(
                6,
                timer_started_event_attributes=TimerStartedEventAttributes(
                    timer_id="1", decision_task_completed_event_id=4
                ),
            ),
            _event(
                7,
                timer_fired_event_attributes=TimerFiredEventAttributes(
                    timer_id="0", started_event_id=5
                ),
            ),
            _event(
                8,
                decision_task_scheduled_event_attributes=DecisionTaskScheduledEventAttributes(),
            ),
            _event(
                9,
                decision_task_started_event_attributes=DecisionTaskStartedEventAttributes(
                    scheduled_event_id=8
                ),
            ),
        ]

        decision_result = workflow_engine.process_decision(history)

        assert decision_result.decisions == [
            Decision(
                cancel_timer_decision_attributes=CancelTimerDecisionAttributes(
                    timer_id="1"
                )
            )
        ]

    def test_fatal_decision_error_in_task_group_fails_decision(self):
        workflow_engine = create_workflow_engine(
            WorkflowDefinition.wrap(
                TaskGroupFatalWorkflow,
                WorkflowDefinitionOptions(name="task_group_fatal_workflow"),
            )
        )

        with pytest.raises(FatalDecisionError, match="fatal"):
            workflow_engine.process_decision(_start_events())

    @pytest.mark.parametrize(
        "recorded_version, expected_type",
        [(2, VersionMismatchType.TOO_NEW), (0, VersionMismatchType.TOO_OLD)],
    )
    def test_get_version_mismatch_keeps_its_type_through_replay(
        self, caplog, recorded_version: int, expected_type: VersionMismatchType
    ):
        # The history has a Version marker recorded by another worker. This
        # code only supports version 1, so the real get_version call fails.
        workflow_engine = create_workflow_engine(
            WorkflowDefinition.wrap(
                GetVersionWorkflow,
                WorkflowDefinitionOptions(name="get_version_workflow"),
            )
        )

        with caplog.at_level(logging.DEBUG):
            with pytest.raises(VersionMismatchError) as exc_info:
                workflow_engine.process_decision(
                    _history_with_version_marker(recorded_version)
                )

        error = exc_info.value
        assert error.mismatch_type is expected_type
        assert (error.change_id, error.version) == ("change", recorded_version)
        assert (error.min_supported, error.max_supported) == (1, 1)
        # The decision task handler logs it, not the engine.
        assert not [
            r
            for r in caplog.records
            if r.name == "cadence._internal.workflow.workflow_engine"
            and r.levelno >= logging.WARNING
        ]

    def test_caught_fatal_decision_error_blocks_new_decisions(self):
        ScheduleAfterFatalWorkflow.attempts = []
        workflow_engine = create_workflow_engine(
            WorkflowDefinition.wrap(
                ScheduleAfterFatalWorkflow,
                WorkflowDefinitionOptions(name="schedule_after_fatal_workflow"),
            )
        )

        with pytest.raises(FatalDecisionError, match="fatal"):
            workflow_engine.process_decision(_start_events())
        assert ScheduleAfterFatalWorkflow.attempts == [DecisionAbortedError]

    def test_upsert_search_attributes_replay_does_not_reemit(self):
        workflow_engine = create_workflow_engine(
            WorkflowDefinition.wrap(
                UpsertThenWaitWorkflow,
                WorkflowDefinitionOptions(name="upsert_then_wait"),
            )
        )
        upsert_attrs = UpsertWorkflowSearchAttributesEventAttributes()
        upsert_attrs.search_attributes.indexed_fields["CustomIntField"].CopyFrom(
            Payload(data=b"1")
        )
        decision_result = workflow_engine.process_decision(
            [
                _event(
                    1,
                    workflow_execution_started_event_attributes=WorkflowExecutionStartedEventAttributes(),
                ),
                _event(
                    2,
                    decision_task_scheduled_event_attributes=DecisionTaskScheduledEventAttributes(),
                ),
                _event(
                    3,
                    decision_task_started_event_attributes=DecisionTaskStartedEventAttributes(
                        scheduled_event_id=2
                    ),
                ),
                _event(
                    4,
                    decision_task_completed_event_attributes=DecisionTaskCompletedEventAttributes(
                        scheduled_event_id=2
                    ),
                ),
                _event(
                    5,
                    upsert_workflow_search_attributes_event_attributes=upsert_attrs,
                ),
                _event(
                    6,
                    decision_task_scheduled_event_attributes=DecisionTaskScheduledEventAttributes(),
                ),
                _event(
                    7,
                    decision_task_started_event_attributes=DecisionTaskStartedEventAttributes(
                        scheduled_event_id=6
                    ),
                ),
            ]
        )

        assert decision_result.decisions == []


def create_workflow_engine(
    workflow_definition: WorkflowDefinition,
    workflow_interceptor_factory: WorkflowInterceptorFactory | None = None,
) -> WorkflowEngine:
    """Create workflow engine."""
    return WorkflowEngine(
        info=WorkflowInfo(
            workflow_type="test_workflow",
            workflow_domain="test-domain",
            workflow_id="test-workflow-id",
            workflow_run_id="test-run-id",
            workflow_task_list="test-task-list",
            data_converter=DefaultDataConverter(),
        ),
        workflow_definition=workflow_definition,
        workflow_interceptor_factory=workflow_interceptor_factory,
    )


def _start_events() -> list[HistoryEvent]:
    return [
        _event(
            1,
            workflow_execution_started_event_attributes=WorkflowExecutionStartedEventAttributes(),
        ),
        _event(
            2,
            decision_task_scheduled_event_attributes=DecisionTaskScheduledEventAttributes(),
        ),
        _event(
            3,
            decision_task_started_event_attributes=DecisionTaskStartedEventAttributes(
                scheduled_event_id=2
            ),
        ),
    ]


def _history_with_version_marker(version: int) -> list[HistoryEvent]:
    return [
        *_start_events(),
        _event(
            4,
            decision_task_completed_event_attributes=DecisionTaskCompletedEventAttributes(
                scheduled_event_id=2, started_event_id=3
            ),
        ),
        _event(
            5,
            marker_recorded_event_attributes=MarkerRecordedEventAttributes(
                marker_name=VERSION_MARKER_NAME,
                details=encode_version_marker_details(version),
                header=Header(
                    fields={MARKER_HEADER_KEY: encode_marker_header("change")}
                ),
                decision_task_completed_event_id=4,
            ),
        ),
        _event(
            6,
            decision_task_scheduled_event_attributes=DecisionTaskScheduledEventAttributes(),
        ),
        _event(
            7,
            decision_task_started_event_attributes=DecisionTaskStartedEventAttributes(
                scheduled_event_id=6
            ),
        ),
    ]


def _timer_fired_history() -> list[HistoryEvent]:
    """A replayed decision that started a timer, then a new decision after it fired."""
    return [
        *_start_events(),
        _event(
            4,
            decision_task_completed_event_attributes=DecisionTaskCompletedEventAttributes(
                scheduled_event_id=2, started_event_id=3
            ),
        ),
        _event(
            5,
            timer_started_event_attributes=TimerStartedEventAttributes(
                timer_id="0", decision_task_completed_event_id=4
            ),
        ),
        _event(
            6,
            timer_fired_event_attributes=TimerFiredEventAttributes(
                timer_id="0", started_event_id=5
            ),
        ),
        _event(
            7,
            decision_task_scheduled_event_attributes=DecisionTaskScheduledEventAttributes(),
        ),
        _event(
            8,
            decision_task_started_event_attributes=DecisionTaskStartedEventAttributes(
                scheduled_event_id=7
            ),
        ),
    ]


def _event(event_id: int, **attributes) -> HistoryEvent:
    event = HistoryEvent(event_id=event_id)
    event.event_time.FromDatetime(datetime.fromtimestamp(event_id, tz=timezone.utc))
    for name, value in attributes.items():
        getattr(event, name).CopyFrom(value)
    return event


def _start_waiting_workflow(workflow_engine: WorkflowEngine) -> None:
    workflow_engine.process_decision(
        [
            _event(
                1,
                workflow_execution_started_event_attributes=WorkflowExecutionStartedEventAttributes(),
            ),
            _event(
                2,
                decision_task_scheduled_event_attributes=DecisionTaskScheduledEventAttributes(),
            ),
            _event(
                3,
                decision_task_started_event_attributes=DecisionTaskStartedEventAttributes(
                    scheduled_event_id=2
                ),
            ),
        ]
    )


def _history_with_cancel_request(
    cause: str, output_events: list[HistoryEvent] | None = None
) -> list[HistoryEvent]:
    output_events = output_events or []
    cancel_event_id = 5 + len(output_events)
    return [
        _event(
            1,
            workflow_execution_started_event_attributes=WorkflowExecutionStartedEventAttributes(),
        ),
        _event(
            2,
            decision_task_scheduled_event_attributes=DecisionTaskScheduledEventAttributes(),
        ),
        _event(
            3,
            decision_task_started_event_attributes=DecisionTaskStartedEventAttributes(
                scheduled_event_id=2
            ),
        ),
        _event(
            4,
            decision_task_completed_event_attributes=DecisionTaskCompletedEventAttributes(
                scheduled_event_id=2,
                started_event_id=3,
            ),
        ),
        *output_events,
        _event(
            cancel_event_id,
            workflow_execution_cancel_requested_event_attributes=WorkflowExecutionCancelRequestedEventAttributes(
                cause=cause,
                identity="test-worker",
                request_id="request-1",
            ),
        ),
        _event(
            cancel_event_id + 1,
            decision_task_scheduled_event_attributes=DecisionTaskScheduledEventAttributes(),
        ),
        _event(
            cancel_event_id + 2,
            decision_task_started_event_attributes=DecisionTaskStartedEventAttributes(
                scheduled_event_id=cancel_event_id + 1
            ),
        ),
    ]
