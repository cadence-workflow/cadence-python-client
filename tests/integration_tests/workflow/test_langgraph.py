"""Real-server integration tests for the LangGraph integration."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any, TypedDict

import pytest

pytest.importorskip("langgraph")

from langgraph.graph import END, START, StateGraph  # noqa: E402
from langgraph.types import interrupt  # noqa: E402

from cadence import Registry, activity  # noqa: E402
from cadence.api.v1.history_pb2 import EventFilterType  # noqa: E402
from cadence.api.v1.service_workflow_pb2 import (  # noqa: E402
    DescribeWorkflowExecutionRequest,
    GetWorkflowExecutionHistoryRequest,
    GetWorkflowExecutionHistoryResponse,
)
from cadence.contrib.langgraph import (  # noqa: E402
    HeartbeatProgress,
    LangGraphActivities,
    LangGraphWorkflow,
)
from cadence.workflow import ActivityOptions  # noqa: E402
from tests.integration_tests.helper import DOMAIN_NAME, CadenceHelper  # noqa: E402


class _CrashState(TypedDict):
    text: str


class _ApprovalState(TypedDict):
    text: str
    approved: Any


class _ShortHeartbeatLangGraphWorkflow(LangGraphWorkflow):
    activity_options: ActivityOptions = {
        "schedule_to_close_timeout": timedelta(seconds=60),
        "start_to_close_timeout": timedelta(seconds=30),
        "heartbeat_timeout": timedelta(seconds=2),
        "retry_policy": {
            "initial_interval": timedelta(seconds=1),
            "backoff_coefficient": 1.0,
            "maximum_interval": timedelta(seconds=1),
            "maximum_attempts": 5,
            "non_retryable_error_reasons": [
                "UnsupportedInterruptError",
                "GraphRecursionError",
                "InvalidUpdateError",
                "KeyError",
            ],
        },
    }


async def _wait_for_close_result(
    helper: CadenceHelper, execution: Any
) -> dict[str, Any]:
    async with helper.client() as client:
        response: GetWorkflowExecutionHistoryResponse = await client.workflow_stub.GetWorkflowExecutionHistory(
            GetWorkflowExecutionHistoryRequest(
                domain=DOMAIN_NAME,
                workflow_execution=execution,
                wait_for_new_event=True,
                history_event_filter_type=EventFilterType.EVENT_FILTER_TYPE_CLOSE_EVENT,
                skip_archival=True,
            )
        )
        close_event = response.history.events[-1]
        assert close_event.HasField("workflow_execution_completed_event_attributes"), (
            f"Expected workflow completion, got event: {close_event}"
        )
        payload = close_event.workflow_execution_completed_event_attributes.result
        decoded = client.data_converter.from_data(payload, [dict])
        return decoded[0]  # type: ignore[no-any-return]


async def test_langgraph_crash_recovery_from_heartbeat(helper: CadenceHelper) -> None:
    """Confirm Cadence receives the checkpoint after node 1, stall node 2 so the
    heartbeat times out like a dead worker, and verify retry skips node 1 and
    resumes from the exact checkpoint ID observed by the server."""
    counts = {"first": 0, "second": 0}
    release_stalled = asyncio.Event()
    retry_checkpoint_id: str | None = None

    def first(state: _CrashState) -> dict[str, str]:
        counts["first"] += 1
        return {"text": state["text"] + "->first"}

    async def second(state: _CrashState) -> dict[str, str]:
        nonlocal retry_checkpoint_id
        counts["second"] += 1
        if counts["second"] == 1:
            # Stall silently so heartbeats stop, mimicking a worker crash.
            await release_stalled.wait()
            return {"text": "stale"}
        _, progress = activity.heartbeat_details(str, HeartbeatProgress)
        if isinstance(progress, HeartbeatProgress):
            retry_checkpoint_id = progress.checkpoint_id
        return {"text": state["text"] + "->second"}

    builder = StateGraph(_CrashState)
    builder.add_node("first", first)
    builder.add_node("second", second)
    builder.add_edge(START, "first")
    builder.add_edge("first", "second")
    builder.add_edge("second", END)

    registry = Registry()
    registry.register_activities(LangGraphActivities(graphs={"crash_graph": builder}))
    registry.workflow(_ShortHeartbeatLangGraphWorkflow)

    try:
        async with helper.worker(registry) as worker:
            execution = await worker.client.start_workflow(
                "_ShortHeartbeatLangGraphWorkflow",
                "crash_graph",
                {"text": "start"},
                task_list=worker.task_list,
                execution_start_to_close_timeout=timedelta(seconds=60),
            )

            # Verify Cadence persisted the checkpoint after `first` (step 1).
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 15.0
            observed_checkpoint_id: str | None = None
            while loop.time() < deadline:
                desc = await worker.client.workflow_stub.DescribeWorkflowExecution(
                    DescribeWorkflowExecutionRequest(
                        domain=DOMAIN_NAME,
                        workflow_execution=execution,
                    )
                )
                for pending in desc.pending_activities:
                    if pending.heartbeat_details.data:
                        _, progress = worker.client.data_converter.from_data(
                            pending.heartbeat_details, [str, HeartbeatProgress]
                        )
                        if (
                            isinstance(progress, HeartbeatProgress)
                            and progress.step == 1
                        ):
                            observed_checkpoint_id = progress.checkpoint_id
                            break
                if observed_checkpoint_id is not None:
                    break
                await asyncio.sleep(0.1)

            assert observed_checkpoint_id is not None, (
                "Cadence never observed step-1 heartbeat checkpoint"
            )

            result = await _wait_for_close_result(helper, execution)
            assert result == {"text": "start->first->second"}
            assert counts == {"first": 1, "second": 2}
            assert retry_checkpoint_id == observed_checkpoint_id
    finally:
        release_stalled.set()


async def test_langgraph_approval_flow(helper: CadenceHelper) -> None:
    """Pause at a single interrupt, query the prompt, approve via signal, complete."""
    counts = {"prepare": 0, "finalize": 0}

    def prepare(state: _ApprovalState) -> dict[str, str]:
        counts["prepare"] += 1
        return {"text": state["text"] + ":prepared"}

    def approve(state: _ApprovalState) -> dict[str, Any]:
        decision = interrupt({"prompt": f"Approve {state['text']}?"})
        return {"approved": decision}

    def finalize(state: _ApprovalState) -> dict[str, str]:
        counts["finalize"] += 1
        return {"text": f"{state['text']}:done({state['approved']})"}

    builder = StateGraph(_ApprovalState)
    builder.add_node("prepare", prepare)
    builder.add_node("approve", approve)
    builder.add_node("finalize", finalize)
    builder.add_edge(START, "prepare")
    builder.add_edge("prepare", "approve")
    builder.add_edge("approve", "finalize")
    builder.add_edge("finalize", END)

    registry = Registry()
    registry.register_activities(LangGraphActivities(graphs={"approval": builder}))
    registry.workflow(LangGraphWorkflow)

    async with helper.worker(registry) as worker:
        execution = await worker.client.start_workflow(
            "LangGraphWorkflow",
            "approval",
            {"text": "order-42", "approved": None},
            task_list=worker.task_list,
            execution_start_to_close_timeout=timedelta(seconds=60),
        )

        # Wait until the workflow exposes the pending interrupt via query.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 15.0
        prompt: Any = None
        while loop.time() < deadline:
            try:
                prompt = await worker.client.query_workflow(
                    execution.workflow_id,
                    execution.run_id,
                    "langgraph_pending_interrupt",
                    result_type=dict,
                )
                if prompt is not None:
                    break
            except Exception:
                pass
            await asyncio.sleep(0.2)

        assert prompt == {"value": {"prompt": "Approve order-42:prepared?"}}

        await worker.client.signal_workflow(
            execution.workflow_id,
            execution.run_id,
            "langgraph_resume",
            "approved-by-alice",
        )

        result = await _wait_for_close_result(helper, execution)
        assert result == {
            "text": "order-42:prepared:done(approved-by-alice)",
            "approved": "approved-by-alice",
        }
        assert counts == {"prepare": 1, "finalize": 1}
