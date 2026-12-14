import asyncio
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest


from cadence import Registry, workflow
from cadence.api.v1.common_pb2 import (
    WorkflowExecution,
)
from cadence.api.v1.history_pb2 import EVENT_FILTER_TYPE_CLOSE_EVENT, HistoryEvent
from cadence.api.v1.service_workflow_pb2 import (
    GetWorkflowExecutionHistoryRequest,
)
from cadence.api.v1.workflow_pb2 import (
    DECISION_TASK_FAILED_CAUSE_WORKFLOW_WORKER_UNHANDLED_FAILURE,
)
from cadence.client import Client
from cadence.error import EntityNotExistsError, WorkflowExecutionAlreadyStartedError
from cadence.testing import TestServer
from cadence.testing._server._execution import DECISION_TASK_FAILURE_REASON

TASK_LIST = "test-server"
START = datetime(2025, 1, 1, tzinfo=timezone.utc)

registry = Registry()


@registry.workflow()
class SleepWorkflow:
    @workflow.run
    async def run(self, duration: timedelta) -> str:
        await workflow.sleep(duration)
        return "awake"


@registry.workflow()
class SignalOrTimerWorkflow:
    def __init__(self) -> None:
        self.events: list[str] = []

    @workflow.signal(name="poke")
    async def poke(self) -> None:
        self.events.append("signal")

    @workflow.run
    async def run(self) -> list[str]:
        await workflow.sleep(timedelta(hours=1))
        self.events.append("timer")
        await workflow.wait_condition(lambda: "signal" in self.events)
        return self.events


@pytest.fixture
async def server() -> AsyncIterator[TestServer]:
    async with TestServer(start_time=START) as s:
        yield s


@pytest.fixture
async def client(server: TestServer) -> Client:
    await server.new_worker(TASK_LIST, registry)
    return server.client


async def _start(client: Client, workflow_type: str, *args, **kwargs):
    kwargs.setdefault("execution_start_to_close_timeout", timedelta(days=7))
    return await client.start_workflow(
        workflow_type, *args, task_list=TASK_LIST, **kwargs
    )


async def _close_event(client: Client, execution: WorkflowExecution) -> HistoryEvent:
    """Wait for the workflow to close. Time skipping is unlocked meanwhile."""
    response = await client.workflow_stub.GetWorkflowExecutionHistory(
        GetWorkflowExecutionHistoryRequest(
            domain=client.domain,
            workflow_execution=execution,
            wait_for_new_event=True,
            history_event_filter_type=EVENT_FILTER_TYPE_CLOSE_EVENT,
        )
    )
    event: HistoryEvent = response.history.events[0]
    return event


async def _result(
    client: Client, execution: WorkflowExecution, result_type: type = object
) -> Any:
    event = await _close_event(client, execution)
    assert event.HasField("workflow_execution_completed_event_attributes"), event
    payload = event.workflow_execution_completed_event_attributes.result
    return client.data_converter.from_data(payload, [result_type])[0]


async def _history(client: Client, execution: WorkflowExecution) -> list[HistoryEvent]:
    response = await client.workflow_stub.GetWorkflowExecutionHistory(
        GetWorkflowExecutionHistoryRequest(
            domain=client.domain, workflow_execution=execution
        )
    )
    return list(response.history.events)


def _events(history: list[HistoryEvent], kind: str) -> list[HistoryEvent]:
    """Events of ``kind``, such as ``"timer_fired"``."""
    attributes = f"{kind}_event_attributes"
    return [e for e in history if e.WhichOneof("attributes") == attributes]


def _time(event: HistoryEvent) -> datetime:
    result: datetime = event.event_time.ToDatetime(tzinfo=timezone.utc)
    return result


async def _poke(client: Client, execution: WorkflowExecution) -> None:
    """Signal the workflow, which schedules a new decision task."""
    await client.signal_workflow(execution.workflow_id, execution.run_id, "poke")


async def test_long_timer_skips_virtual_time(client: Client):
    execution = await _start(client, "SleepWorkflow", timedelta(days=1))

    assert await _result(client, execution, str) == "awake"

    history = await _history(client, execution)
    (timer_started,) = _events(history, "timer_started")
    (timer_fired,) = _events(history, "timer_fired")
    assert _time(timer_fired) - _time(timer_started) == timedelta(days=1)


async def test_time_is_locked_until_the_test_waits(client: Client):
    execution = await _start(client, "SignalOrTimerWorkflow")
    # Were time skipping unlocked, the hour-long timer would fire meanwhile.
    await asyncio.sleep(0.2)

    await _poke(client, execution)

    assert await _result(client, execution, list) == ["signal", "timer"]


async def test_unregistered_workflow_type_fails_the_workflow(client: Client):
    execution = await _start(client, "NotRegistered")

    close = await _close_event(client, execution)

    failure = close.workflow_execution_failed_event_attributes.failure
    assert failure.reason.startswith(DECISION_TASK_FAILURE_REASON)
    (failed,) = _events(await _history(client, execution), "decision_task_failed")
    assert failed.decision_task_failed_event_attributes.cause == (
        DECISION_TASK_FAILED_CAUSE_WORKFLOW_WORKER_UNHANDLED_FAILURE
    )


async def _run_concurrent_workflows() -> tuple[
    list[str], dict[str, list[tuple[str | None, int]]]
]:
    async with TestServer(start_time=START) as server:
        await server.new_worker(TASK_LIST, registry)
        client = server.client
        executions = [
            await _start(
                client,
                "SleepWorkflow",
                timedelta(minutes=m),
                workflow_id=f"wf-{m}",
            )
            for m in (30, 10, 20, 15, 5)
        ]
        for execution in executions:
            await _close_event(client, execution)
        histories = {e.workflow_id: await _history(client, e) for e in executions}
        # Task ids come from one server-wide counter, so they record the order
        # events happened in across all workflows.
        started = sorted(
            (event.task_id, workflow_id)
            for workflow_id, history in histories.items()
            for event in _events(history, "decision_task_started")
        )
        order = [workflow_id for _, workflow_id in started]
        events = {
            workflow_id: [(e.WhichOneof("attributes"), e.task_id) for e in history]
            for workflow_id, history in histories.items()
        }
        return order, events


async def test_decisions_are_dispatched_in_a_deterministic_order():
    first = await _run_concurrent_workflows()
    second = await _run_concurrent_workflows()

    assert first == second
    order, _ = first
    # After the first decisions, workflows wake in timer order.
    assert order[5:] == ["wf-5", "wf-10", "wf-15", "wf-20", "wf-30"]


async def test_errors_surface_as_typed_cadence_errors(client: Client):
    await _start(client, "SleepWorkflow", timedelta(days=1), workflow_id="dup")

    with pytest.raises(WorkflowExecutionAlreadyStartedError):
        await _start(client, "SleepWorkflow", timedelta(days=1), workflow_id="dup")
    with pytest.raises(EntityNotExistsError):
        await client.signal_workflow("missing", "", "poke")
