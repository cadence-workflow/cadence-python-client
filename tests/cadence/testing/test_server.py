import asyncio
import contextlib
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from google.protobuf.duration_pb2 import Duration

from cadence import Registry, workflow
from cadence.api.v1.common_pb2 import (
    ActivityType,
    Failure,
    RetryPolicy,
    WorkflowExecution,
)
from cadence.api.v1.decision_pb2 import (
    Decision,
    RequestCancelActivityTaskDecisionAttributes,
    ScheduleActivityTaskDecisionAttributes,
)
from cadence.api.v1.history_pb2 import EVENT_FILTER_TYPE_CLOSE_EVENT, HistoryEvent
from cadence.api.v1.query_pb2 import WorkflowQuery
from cadence.api.v1.service_worker_pb2 import (
    PollForActivityTaskRequest,
    PollForActivityTaskResponse,
    PollForDecisionTaskRequest,
    PollForDecisionTaskResponse,
    RespondActivityTaskCompletedRequest,
    RespondActivityTaskFailedRequest,
    RespondDecisionTaskCompletedRequest,
)
from cadence.api.v1.service_workflow_pb2 import (
    GetWorkflowExecutionHistoryRequest,
    QueryWorkflowRequest,
    TerminateWorkflowExecutionRequest,
)
from cadence.api.v1.tasklist_pb2 import TaskList
from cadence.api.v1.workflow_pb2 import (
    DECISION_TASK_FAILED_CAUSE_WORKFLOW_WORKER_UNHANDLED_FAILURE,
    TIMEOUT_TYPE_START_TO_CLOSE,
)
from cadence.client import Client
from cadence.error import EntityNotExistsError, WorkflowExecutionAlreadyStartedError
from cadence.testing import TestServer
from cadence.testing._server import _backend
from cadence.testing._server._execution import DECISION_TASK_FAILURE_REASON
from cadence.testing._server._util import next_retry_backoff

TASK_LIST = "test-server"
START = datetime(2025, 1, 1, tzinfo=timezone.utc)

registry = Registry()


@registry.activity()
async def wait(seconds: float) -> float:
    await asyncio.sleep(seconds)
    return seconds


@registry.activity()
async def hang() -> None:
    await asyncio.Event().wait()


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


wait_10s = wait.with_options(start_to_close_timeout=timedelta(seconds=10))


@registry.workflow()
class ParallelActivitiesWorkflow:
    @workflow.run
    async def run(self) -> list[float]:
        return list(await asyncio.gather(wait_10s.execute(0.3), wait_10s.execute(0.6)))


@registry.workflow()
class ActivityTimeoutWorkflow:
    @workflow.run
    async def run(self) -> None:
        await hang.with_options(start_to_close_timeout=timedelta(seconds=1)).execute()


@registry.activity()
async def always_fail() -> None:
    raise RuntimeError("boom")


@registry.workflow()
class ManyRetriesWorkflow:
    @workflow.run
    async def run(self) -> None:
        await always_fail.with_options(
            start_to_close_timeout=timedelta(seconds=10),
            retry_policy={
                "initial_interval": timedelta(seconds=1),
                "maximum_interval": timedelta(seconds=1),
                "maximum_attempts": 60,
            },
        ).execute()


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


MANUAL = TaskList(name="manual")


async def _start_manual(client: Client) -> WorkflowExecution:
    """Start a workflow on MANUAL, whose decisions the test makes by hand."""
    return await client.start_workflow(
        "Manual",
        task_list=MANUAL.name,
        execution_start_to_close_timeout=timedelta(days=7),
    )


async def _poll_decision(client: Client) -> PollForDecisionTaskResponse:
    task: PollForDecisionTaskResponse = await client.worker_stub.PollForDecisionTask(
        PollForDecisionTaskRequest(domain=client.domain, task_list=MANUAL)
    )
    return task


async def _decide(client: Client, *decisions: Decision) -> None:
    """Poll the next decision task on MANUAL and complete it with ``decisions``."""
    task = await _poll_decision(client)
    await client.worker_stub.RespondDecisionTaskCompleted(
        RespondDecisionTaskCompletedRequest(
            task_token=task.task_token, decisions=decisions
        )
    )


async def _poll_activity(client: Client) -> PollForActivityTaskResponse:
    task: PollForActivityTaskResponse = await client.worker_stub.PollForActivityTask(
        PollForActivityTaskRequest(domain=client.domain, task_list=MANUAL)
    )
    return task


def _schedule(
    activity_id: str = "a", task_list: TaskList = MANUAL, **attrs: Any
) -> Decision:
    return Decision(
        schedule_activity_task_decision_attributes=ScheduleActivityTaskDecisionAttributes(
            activity_id=activity_id,
            activity_type=ActivityType(name="act"),
            task_list=task_list,
            # Outlasts the tests' day-long sleepers, so it never times out first.
            schedule_to_close_timeout=Duration(seconds=2 * 24 * 3600),
            **attrs,
        )
    )


async def _poke(client: Client, execution: WorkflowExecution) -> None:
    """Signal the workflow, which schedules a new decision task."""
    await client.signal_workflow(execution.workflow_id, execution.run_id, "poke")


async def _cancel(task: asyncio.Future[Any]) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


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


async def test_sleep_advances_virtual_time(server: TestServer, client: Client):
    execution = await _start(client, "SleepWorkflow", timedelta(days=1))

    await server.sleep(timedelta(hours=23))
    assert not _events(await _history(client, execution), "timer_fired")

    await server.sleep(timedelta(hours=2))
    assert _events(await _history(client, execution), "workflow_execution_completed")


async def test_async_callback_signals_before_later_timers(
    server: TestServer, client: Client
):
    execution = await _start(client, "SignalOrTimerWorkflow")

    server.call_at(
        server.now() + timedelta(minutes=30),
        lambda: _poke(client, execution),
    )

    assert await _result(client, execution, list) == ["signal", "timer"]


async def test_callback_runs_at_its_virtual_time(server: TestServer):
    seen: list[datetime] = []
    server.call_at(START + timedelta(hours=2), lambda: seen.append(server.now()))

    await server.sleep(timedelta(hours=3))

    assert seen == [START + timedelta(hours=2)]
    # Time skipping is locked again, so the clock runs at wall-clock rate.
    assert server.now() - (START + timedelta(hours=3)) < timedelta(seconds=1)


async def test_callback_time_must_be_timezone_aware(server: TestServer):
    with pytest.raises(ValueError, match="timezone-aware"):
        server.call_at(datetime(2025, 1, 1, 2), lambda: None)


async def test_parallel_activities_advance_time_by_the_longest(client: Client):
    execution = await _start(client, "ParallelActivitiesWorkflow")

    assert await _result(client, execution, list) == [0.3, 0.6]

    history = await _history(client, execution)
    first_scheduled = _time(_events(history, "activity_task_scheduled")[0])
    last_completed = _time(_events(history, "activity_task_completed")[-1])
    assert (
        timedelta(seconds=0.6)
        <= last_completed - first_scheduled
        < timedelta(seconds=0.9)
    )


async def test_activity_longer_than_its_timeout_times_out(client: Client):
    execution = await _start(client, "ActivityTimeoutWorkflow")

    close = await _close_event(client, execution)

    assert close.workflow_execution_failed_event_attributes.failure.reason == (
        "ActivityFailure"
    )
    (timed_out,) = _events(await _history(client, execution), "activity_task_timed_out")
    assert timed_out.activity_task_timed_out_event_attributes.timeout_type == (
        TIMEOUT_TYPE_START_TO_CLOSE
    )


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


async def test_clock_stops_when_an_activity_finishes_during_a_decision(
    server: TestServer,
):
    # Drive the worker protocol by hand so the activity completes while a
    # decision task is in flight. Its completion is buffered until the decision
    # completes, so only the decision is outstanding meanwhile.
    client = server.client
    execution = await _start_manual(client)
    await _decide(client, _schedule())
    activity_task = await _poll_activity(client)
    await _poke(client, execution)
    second = await _poll_decision(client)

    # Waiting for the workflow to close unlocks time skipping.
    waiter = asyncio.create_task(_close_event(client, execution))
    await client.worker_stub.RespondActivityTaskCompleted(
        RespondActivityTaskCompletedRequest(task_token=activity_task.task_token)
    )
    # Only a decision is outstanding now, so time stands still.
    await asyncio.sleep(0.5)
    await client.worker_stub.RespondDecisionTaskCompleted(
        RespondDecisionTaskCompletedRequest(task_token=second.task_token)
    )
    await _cancel(waiter)

    history = await _history(client, execution)
    kinds = [e.WhichOneof("attributes") for e in history]
    # The buffered completion lands after the decision and schedules another.
    assert kinds[-4:] == [
        "decision_task_completed_event_attributes",
        "activity_task_started_event_attributes",
        "activity_task_completed_event_attributes",
        "decision_task_scheduled_event_attributes",
    ]
    decision_started = _events(history, "decision_task_started")
    (completed,) = _events(history, "activity_task_completed")
    assert _time(completed) - _time(decision_started[-1]) < timedelta(seconds=0.3)


async def test_closing_a_run_with_queued_work_lets_time_skip(client: Client):
    sleeper = await _start(client, "SleepWorkflow", timedelta(days=1))
    # A workflow driven by hand queues an activity nobody polls for. Its task
    # list was just created, which keeps the server busy for a grace period.
    queued = await _start_manual(client)
    await _decide(client, _schedule())

    # Wait for the sleeper first, so time skipping is already unlocked and held
    # back only by the queued activity when the run closes.
    result = asyncio.create_task(_result(client, sleeper, str))
    await asyncio.sleep(0.1)
    assert not result.done()

    await client.workflow_stub.TerminateWorkflowExecution(
        TerminateWorkflowExecutionRequest(
            domain=client.domain, workflow_execution=queued
        )
    )
    # Closing the run makes its queued activity stale, so the sleeper's day
    # skips at once instead of after the grace period.
    async with asyncio.timeout(1):
        assert await result == "awake"


async def test_tasks_on_an_unpolled_task_list_do_not_each_hold_time(
    client: Client, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(_backend, "POLLER_GRACE_SECONDS", 0.5)
    sleeper = await _start(client, "SleepWorkflow", timedelta(days=1))
    # A workflow driven by hand schedules activities on a list nobody polls.
    manual = await _start_manual(client)
    unpolled = TaskList(name="unpolled")

    await _decide(client, _schedule("first", unpolled))
    # Let the unpolled list's grace period, which starts when it is created,
    # run out before queueing more work on it.
    await asyncio.sleep(0.7)
    await _poke(client, manual)
    await _decide(client, _schedule("second", unpolled))

    # The second activity doesn't hold time back for another grace period.
    async with asyncio.timeout(0.25):
        assert await _result(client, sleeper, str) == "awake"


def test_retry_backoff_is_capped_for_a_huge_attempt():
    policy = RetryPolicy(
        initial_interval=Duration(seconds=1),
        maximum_interval=Duration(seconds=1),
        maximum_attempts=10_000,
    )
    # 2.0 ** 5000 overflows a float, so the cap must apply without computing it.
    backoff = next_retry_backoff(policy, 5000, "boom", START, None)
    assert backoff == timedelta(seconds=1)


async def test_many_retries_with_a_capped_backoff(client: Client):
    execution = await _start(client, "ManyRetriesWorkflow")

    async with asyncio.timeout(5):
        close = await _close_event(client, execution)

    assert close.workflow_execution_failed_event_attributes.failure.reason == (
        "ActivityFailure"
    )
    history = await _history(client, execution)
    (started,) = _events(history, "activity_task_started")
    assert started.activity_task_started_event_attributes.attempt == 59
    # 59 backoffs, each capped at one second.
    elapsed = _time(close) - _time(history[0])
    assert timedelta(seconds=59) <= elapsed < timedelta(seconds=60)


async def test_cancel_requested_activity_is_not_retried(server: TestServer):
    client = server.client
    execution = await _start_manual(client)
    retry = RetryPolicy(initial_interval=Duration(seconds=1), maximum_attempts=5)
    await _decide(client, _schedule(retry_policy=retry))
    activity_task = await _poll_activity(client)
    await _poke(client, execution)
    cancel = RequestCancelActivityTaskDecisionAttributes(activity_id="a")
    await _decide(
        client, Decision(request_cancel_activity_task_decision_attributes=cancel)
    )

    await client.worker_stub.RespondActivityTaskFailed(
        RespondActivityTaskFailedRequest(
            task_token=activity_task.task_token, failure=Failure(reason="boom")
        )
    )

    (failed,) = _events(await _history(client, execution), "activity_task_failed")
    assert failed.activity_task_failed_event_attributes.failure.reason == "boom"


async def test_cancelled_query_frees_the_decision_slot(server: TestServer):
    client = server.client
    execution = await _start_manual(client)
    await _decide(client)
    # The stub returns an awaitable call rather than a coroutine.
    query = asyncio.ensure_future(
        client.workflow_stub.QueryWorkflow(
            QueryWorkflowRequest(
                domain=client.domain,
                workflow_execution=execution,
                query=WorkflowQuery(query_type="state"),
            )
        )
    )
    assert (await _poll_decision(client)).HasField("query")

    # The caller gives up after a worker has taken the query task.
    await _cancel(query)

    await _poke(client, execution)
    async with asyncio.timeout(5):
        second = await _poll_decision(client)
    assert not second.HasField("query")
