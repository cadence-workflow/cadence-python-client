import asyncio
import threading
import time
from datetime import timedelta, datetime
from unittest.mock import Mock, AsyncMock, PropertyMock

import pytest
from google.protobuf.timestamp_pb2 import Timestamp
from google.protobuf.duration import from_timedelta

from cadence import activity, Client
from cadence._internal.activity import ActivityExecutor
from cadence.activity import ActivityInfo, ActivityDefinition
from cadence.api.v1.common_pb2 import (
    Header,
    WorkflowExecution,
    ActivityType,
    Payload,
    Failure,
    WorkflowType,
)
from cadence.context import ContextVarPropagator
from cadence.api.v1.service_worker_pb2 import (
    RespondActivityTaskCompletedResponse,
    PollForActivityTaskResponse,
    RespondActivityTaskCompletedRequest,
    RespondActivityTaskCanceledResponse,
    RespondActivityTaskCanceledRequest,
    RespondActivityTaskFailedResponse,
    RespondActivityTaskFailedRequest,
    RecordActivityTaskHeartbeatResponse,
    RecordActivityTaskHeartbeatRequest,
)
from cadence.data_converter import DefaultDataConverter
from cadence.error import ActivityCancelledError
from cadence.worker import Registry


@pytest.fixture
def client() -> Client:
    client = Mock(spec=Client)
    client.worker_stub = AsyncMock()
    type(client).data_converter = PropertyMock(return_value=DefaultDataConverter())
    return client


async def test_activity_async_success(client):
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskCompleted = AsyncMock(
        return_value=RespondActivityTaskCompletedResponse()
    )

    reg = Registry()

    @reg.activity(name="activity_type")
    async def activity_fn():
        return "success"

    executor = ActivityExecutor(client, "task_list", "identity", 1, reg.get_activity)

    await executor.execute(fake_task("activity_type", ""))

    worker_stub.RespondActivityTaskCompleted.assert_called_once_with(
        RespondActivityTaskCompletedRequest(
            task_token=b"task_token",
            result=Payload(data='"success"'.encode()),
            identity="identity",
        )
    )


async def test_activity_async_failure(client):
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskFailed = AsyncMock(
        return_value=RespondActivityTaskFailedResponse()
    )

    reg = Registry()

    @reg.activity(name="activity_type")
    async def activity_fn():
        raise KeyError("failure")

    executor = ActivityExecutor(client, "task_list", "identity", 1, reg.get_activity)

    await executor.execute(fake_task("activity_type", ""))

    worker_stub.RespondActivityTaskFailed.assert_called_once()

    call = worker_stub.RespondActivityTaskFailed.call_args[0][0]

    # Confirm it's a stacktrace, then clear it since it is different on every machine
    assert 'raise KeyError("failure")' in call.failure.details.decode()
    call.failure.details = bytes()
    assert call == RespondActivityTaskFailedRequest(
        task_token=b"task_token",
        failure=Failure(
            reason="KeyError",
        ),
        identity="identity",
    )


async def test_activity_args(client):
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskCompleted = AsyncMock(
        return_value=RespondActivityTaskCompletedResponse()
    )

    reg = Registry()

    @reg.activity(name="activity_type")
    async def activity_fn(first: str, second: str):
        return " ".join([first, second])

    executor = ActivityExecutor(client, "task_list", "identity", 1, reg.get_activity)

    await executor.execute(fake_task("activity_type", '"hello" "world"'))

    worker_stub.RespondActivityTaskCompleted.assert_called_once_with(
        RespondActivityTaskCompletedRequest(
            task_token=b"task_token",
            result=Payload(data='"hello world"'.encode()),
            identity="identity",
        )
    )


async def test_activity_sync_success(client):
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskCompleted = AsyncMock(
        return_value=RespondActivityTaskCompletedResponse()
    )

    reg = Registry()

    @reg.activity(name="activity_type")
    def activity_fn():
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return "success"
        raise RuntimeError("expected to be running outside of the event loop")

    executor = ActivityExecutor(client, "task_list", "identity", 1, reg.get_activity)

    await executor.execute(fake_task("activity_type", ""))

    worker_stub.RespondActivityTaskCompleted.assert_called_once_with(
        RespondActivityTaskCompletedRequest(
            task_token=b"task_token",
            result=Payload(data='"success"'.encode()),
            identity="identity",
        )
    )


@pytest.mark.parametrize("is_async", [True, False])
async def test_activity_without_header_does_not_inherit_worker_context(
    client, is_async
):
    from contextvars import ContextVar

    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskFailed = AsyncMock(
        return_value=RespondActivityTaskFailedResponse()
    )
    value: ContextVar[str] = ContextVar("activity-ambient-context")
    propagator = ContextVarPropagator(
        value, "context", lambda item: item.encode(), bytes.decode
    )
    reg = Registry()

    if is_async:

        @reg.activity(name="activity_type")
        async def activity_fn():
            value.get()

    else:

        @reg.activity(name="activity_type")
        def activity_fn():
            value.get()

    executor = ActivityExecutor(
        client,
        "task_list",
        "identity",
        1,
        reg.get_activity,
        context_propagators=(propagator,),
    )
    value.set("worker-boot-value")
    task = fake_task("activity_type", "")

    await executor.execute(task)

    worker_stub.RespondActivityTaskFailed.assert_called_once()
    assert value.get() == "worker-boot-value"


@pytest.mark.parametrize("is_async", [True, False])
async def test_activity_context_propagation_does_not_leak(client, is_async):
    from contextvars import ContextVar

    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskCompleted = AsyncMock(
        return_value=RespondActivityTaskCompletedResponse()
    )
    value: ContextVar[str] = ContextVar("activity-context")
    propagator = ContextVarPropagator(
        value, "context", lambda item: item.encode(), bytes.decode
    )
    reg = Registry()

    if is_async:

        @reg.activity(name="activity_type")
        async def activity_fn():
            return value.get()

    else:

        @reg.activity(name="activity_type")
        def activity_fn():
            return value.get()

    executor = ActivityExecutor(
        client,
        "task_list",
        "identity",
        1,
        reg.get_activity,
        context_propagators=(propagator,),
    )
    task = fake_task("activity_type", "")
    task.header.CopyFrom(Header(fields={"context": Payload(data=b"propagated")}))

    await executor.execute(task)

    assert (
        worker_stub.RespondActivityTaskCompleted.call_args.args[0].result.data
        == b'"propagated"'
    )
    with pytest.raises(LookupError):
        value.get()


@pytest.mark.parametrize("is_async", [True, False])
async def test_activity_context_propagation_restores_after_exception(client, is_async):
    from contextvars import ContextVar

    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskFailed = AsyncMock(
        return_value=RespondActivityTaskFailedResponse()
    )
    value: ContextVar[str] = ContextVar("activity-exception-context")
    propagator = ContextVarPropagator(
        value, "context", lambda item: item.encode(), bytes.decode
    )
    reg = Registry()

    if is_async:

        @reg.activity(name="activity_type")
        async def activity_fn():
            assert value.get() == "propagated"
            raise RuntimeError("activity failed")

    else:

        @reg.activity(name="activity_type")
        def activity_fn():
            assert value.get() == "propagated"
            raise RuntimeError("activity failed")

    executor = ActivityExecutor(
        client,
        "task_list",
        "identity",
        1,
        reg.get_activity,
        context_propagators=(propagator,),
    )
    task = fake_task("activity_type", "")
    task.header.CopyFrom(Header(fields={"context": Payload(data=b"propagated")}))

    await executor.execute(task)

    worker_stub.RespondActivityTaskFailed.assert_called_once()
    with pytest.raises(LookupError):
        value.get()


async def test_activity_sync_failure(client):
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskFailed = AsyncMock(
        return_value=RespondActivityTaskFailedResponse()
    )
    reg = Registry()

    @reg.activity(name="activity_type")
    def activity_fn():
        raise KeyError("failure")

    executor = ActivityExecutor(client, "task_list", "identity", 1, reg.get_activity)

    await executor.execute(fake_task("activity_type", ""))

    worker_stub.RespondActivityTaskFailed.assert_called_once()

    call = worker_stub.RespondActivityTaskFailed.call_args[0][0]

    # Confirm it's a stacktrace, then clear it since it is different on every machine
    assert 'raise KeyError("failure")' in call.failure.details.decode()
    call.failure.details = bytes()
    assert call == RespondActivityTaskFailedRequest(
        task_token=b"task_token",
        failure=Failure(
            reason="KeyError",
        ),
        identity="identity",
    )


async def test_activity_unknown(client):
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskFailed = AsyncMock(
        return_value=RespondActivityTaskFailedResponse()
    )

    def registry(name: str) -> ActivityDefinition:
        raise KeyError(f"unknown activity: {name}")

    executor = ActivityExecutor(client, "task_list", "identity", 1, registry)

    await executor.execute(fake_task("activity_type", ""))

    worker_stub.RespondActivityTaskFailed.assert_called_once()

    call = worker_stub.RespondActivityTaskFailed.call_args[0][0]

    assert "Activity type not found: activity_type" in call.failure.details.decode()
    call.failure.details = bytes()
    assert call == RespondActivityTaskFailedRequest(
        task_token=b"task_token",
        failure=Failure(
            reason="KeyError",
        ),
        identity="identity",
    )


async def test_activity_context(client):
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskCompleted = AsyncMock(
        return_value=RespondActivityTaskCompletedResponse()
    )
    reg = Registry()

    @reg.activity(name="activity_type")
    async def activity_fn():
        assert fake_info("activity_type") == activity.info()
        assert activity.in_activity()
        assert activity.client() is not None
        return "success"

    executor = ActivityExecutor(client, "task_list", "identity", 1, reg.get_activity)

    await executor.execute(fake_task("activity_type", ""))

    worker_stub.RespondActivityTaskCompleted.assert_called_once_with(
        RespondActivityTaskCompletedRequest(
            task_token=b"task_token",
            result=Payload(data='"success"'.encode()),
            identity="identity",
        )
    )


async def test_activity_context_sync(client):
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskCompleted = AsyncMock(
        return_value=RespondActivityTaskCompletedResponse()
    )

    reg = Registry()

    @reg.activity(name="activity_type")
    def activity_fn():
        assert fake_info("activity_type") == activity.info()
        assert activity.in_activity()
        with pytest.raises(RuntimeError):
            activity.client()
        return "success"

    executor = ActivityExecutor(client, "task_list", "identity", 1, reg.get_activity)

    await executor.execute(fake_task("activity_type", ""))

    worker_stub.RespondActivityTaskCompleted.assert_called_once_with(
        RespondActivityTaskCompletedRequest(
            task_token=b"task_token",
            result=Payload(data='"success"'.encode()),
            identity="identity",
        )
    )


def fake_info(activity_type: str) -> ActivityInfo:
    return ActivityInfo(
        task_token=b"task_token",
        workflow_domain="workflow_domain",
        workflow_id="workflow_id",
        workflow_run_id="run_id",
        activity_id="activity_id",
        activity_type=activity_type,
        attempt=1,
        workflow_type="workflow_type",
        task_list="task_list",
        heartbeat_timeout=timedelta(seconds=1),
        scheduled_timestamp=datetime(2020, 1, 2, 3),
        started_timestamp=datetime(2020, 1, 2, 4),
        start_to_close_timeout=timedelta(seconds=2),
    )


def fake_task(
    activity_type: str,
    input_json: str,
    heartbeat_details: str = "",
    heartbeat_timeout: timedelta = timedelta(seconds=1),
) -> PollForActivityTaskResponse:
    return PollForActivityTaskResponse(
        task_token=b"task_token",
        workflow_domain="workflow_domain",
        workflow_type=WorkflowType(name="workflow_type"),
        workflow_execution=WorkflowExecution(
            workflow_id="workflow_id",
            run_id="run_id",
        ),
        activity_id="activity_id",
        activity_type=ActivityType(name=activity_type),
        input=Payload(data=input_json.encode()),
        attempt=1,
        heartbeat_timeout=from_timedelta(heartbeat_timeout),
        scheduled_time=from_datetime(datetime(2020, 1, 2, 3)),
        started_time=from_datetime(datetime(2020, 1, 2, 4)),
        start_to_close_timeout=from_timedelta(timedelta(seconds=2)),
        heartbeat_details=Payload(data=heartbeat_details.encode())
        if heartbeat_details
        else Payload(),
    )


def from_datetime(time: datetime) -> Timestamp:
    t = Timestamp()
    t.FromDatetime(time)
    return t


async def test_activity_heartbeat_async(client):
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskCompleted = AsyncMock(
        return_value=RespondActivityTaskCompletedResponse()
    )
    worker_stub.RecordActivityTaskHeartbeat = AsyncMock(
        return_value=RecordActivityTaskHeartbeatResponse()
    )

    reg = Registry()

    @reg.activity(name="activity_type")
    async def activity_fn():
        activity.heartbeat("progress", 50)
        return "success"

    executor = ActivityExecutor(client, "task_list", "identity", 1, reg.get_activity)

    await executor.execute(fake_task("activity_type", ""))

    worker_stub.RespondActivityTaskCompleted.assert_called_once()
    worker_stub.RecordActivityTaskHeartbeat.assert_called_once_with(
        RecordActivityTaskHeartbeatRequest(
            task_token=b"task_token",
            details=Payload(data=b'"progress" 50'),
            identity="identity",
        )
    )


async def test_activity_heartbeat_sync(client):
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskCompleted = AsyncMock(
        return_value=RespondActivityTaskCompletedResponse()
    )
    worker_stub.RecordActivityTaskHeartbeat = AsyncMock(
        return_value=RecordActivityTaskHeartbeatResponse()
    )

    reg = Registry()

    @reg.activity(name="activity_type")
    def activity_fn():
        activity.heartbeat("sync-progress")
        return "success"

    executor = ActivityExecutor(client, "task_list", "identity", 1, reg.get_activity)

    await executor.execute(fake_task("activity_type", ""))

    worker_stub.RespondActivityTaskCompleted.assert_called_once()
    worker_stub.RecordActivityTaskHeartbeat.assert_called_once_with(
        RecordActivityTaskHeartbeatRequest(
            task_token=b"task_token",
            details=Payload(data=b'"sync-progress"'),
            identity="identity",
        )
    )


async def test_activity_async_cancellation(client):
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskCanceled = AsyncMock(
        return_value=RespondActivityTaskCanceledResponse()
    )
    worker_stub.RecordActivityTaskHeartbeat = AsyncMock(
        return_value=RecordActivityTaskHeartbeatResponse(cancel_requested=True)
    )

    reg = Registry()

    @reg.activity(name="activity_type")
    async def activity_fn():
        try:
            activity.heartbeat("progress")
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            assert activity.is_cancelled()
            raise

    executor = ActivityExecutor(client, "task_list", "identity", 1, reg.get_activity)

    await executor.execute(fake_task("activity_type", ""))

    worker_stub.RespondActivityTaskCanceled.assert_called_once_with(
        RespondActivityTaskCanceledRequest(
            task_token=b"task_token",
            details=Payload(),
            identity="identity",
        )
    )
    worker_stub.RespondActivityTaskCompleted.assert_not_called()
    worker_stub.RespondActivityTaskFailed.assert_not_called()


async def test_activity_async_cancellation_is_delivered_once(client):
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskCompleted = AsyncMock(
        return_value=RespondActivityTaskCompletedResponse()
    )
    cleaning_up = asyncio.Event()

    async def record_heartbeat(request):
        if request.details == Payload(data=b'"second"'):
            await asyncio.wait_for(cleaning_up.wait(), timeout=5)
        return RecordActivityTaskHeartbeatResponse(cancel_requested=True)

    worker_stub.RecordActivityTaskHeartbeat = AsyncMock(side_effect=record_heartbeat)

    reg = Registry()

    @reg.activity(name="activity_type")
    async def activity_fn():
        activity.heartbeat("first")
        activity.heartbeat("second")
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cleaning_up.set()
        # The heartbeat still in flight doesn't interrupt the cleanup
        await asyncio.sleep(0.1)
        return "cleaned up"

    executor = ActivityExecutor(client, "task_list", "identity", 1, reg.get_activity)

    await executor.execute(fake_task("activity_type", ""))

    assert worker_stub.RecordActivityTaskHeartbeat.call_count == 2
    worker_stub.RespondActivityTaskCompleted.assert_called_once_with(
        RespondActivityTaskCompletedRequest(
            task_token=b"task_token",
            result=Payload(data=b'"cleaned up"'),
            identity="identity",
        )
    )
    worker_stub.RespondActivityTaskCanceled.assert_not_called()
    worker_stub.RespondActivityTaskFailed.assert_not_called()


async def test_activity_async_cancellation_reports_cancelled_error_args(client):
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskCanceled = AsyncMock(
        return_value=RespondActivityTaskCanceledResponse()
    )
    worker_stub.RecordActivityTaskHeartbeat = AsyncMock(
        return_value=RecordActivityTaskHeartbeatResponse(cancel_requested=True)
    )

    reg = Registry()

    @reg.activity(name="activity_type")
    async def activity_fn():
        try:
            activity.heartbeat("progress")
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            raise asyncio.CancelledError("cleanup")

    executor = ActivityExecutor(client, "task_list", "identity", 1, reg.get_activity)

    await executor.execute(fake_task("activity_type", ""))

    worker_stub.RespondActivityTaskCanceled.assert_called_once_with(
        RespondActivityTaskCanceledRequest(
            task_token=b"task_token",
            details=Payload(data=b'"cleanup"'),
            identity="identity",
        )
    )
    worker_stub.RespondActivityTaskCompleted.assert_not_called()
    worker_stub.RespondActivityTaskFailed.assert_not_called()


async def test_activity_sync_cancellation(client):
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskCanceled = AsyncMock(
        return_value=RespondActivityTaskCanceledResponse()
    )
    worker_stub.RecordActivityTaskHeartbeat = AsyncMock(
        return_value=RecordActivityTaskHeartbeatResponse(cancel_requested=True)
    )

    reg = Registry()

    @reg.activity(name="activity_type")
    def activity_fn():
        for _ in range(100):
            if activity.is_cancelled():
                raise ActivityCancelledError("cleanup")
            activity.heartbeat("progress")
            time.sleep(0.01)
        raise AssertionError("expected activity cancellation")

    executor = ActivityExecutor(client, "task_list", "identity", 1, reg.get_activity)

    await executor.execute(fake_task("activity_type", ""))

    worker_stub.RespondActivityTaskCanceled.assert_called_once_with(
        RespondActivityTaskCanceledRequest(
            task_token=b"task_token",
            details=Payload(data=b'"cleanup"'),
            identity="identity",
        )
    )
    worker_stub.RespondActivityTaskCompleted.assert_not_called()
    worker_stub.RespondActivityTaskFailed.assert_not_called()


async def test_activity_sync_wait_for_cancelled(client):
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskCanceled = AsyncMock(
        return_value=RespondActivityTaskCanceledResponse()
    )
    worker_stub.RecordActivityTaskHeartbeat = AsyncMock(
        return_value=RecordActivityTaskHeartbeatResponse(cancel_requested=True)
    )

    reg = Registry()

    @reg.activity(name="activity_type")
    def activity_fn():
        activity.heartbeat("progress")
        if activity.wait_for_cancelled(timeout=timedelta(seconds=5)):
            raise ActivityCancelledError("cleanup")
        raise AssertionError("expected activity cancellation")

    executor = ActivityExecutor(client, "task_list", "identity", 1, reg.get_activity)

    await executor.execute(fake_task("activity_type", ""))

    worker_stub.RespondActivityTaskCanceled.assert_called_once_with(
        RespondActivityTaskCanceledRequest(
            task_token=b"task_token",
            details=Payload(data=b'"cleanup"'),
            identity="identity",
        )
    )
    worker_stub.RespondActivityTaskCompleted.assert_not_called()
    worker_stub.RespondActivityTaskFailed.assert_not_called()


async def test_activity_sync_raise_if_cancelled(client):
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskCanceled = AsyncMock(
        return_value=RespondActivityTaskCanceledResponse()
    )
    worker_stub.RecordActivityTaskHeartbeat = AsyncMock(
        return_value=RecordActivityTaskHeartbeatResponse(cancel_requested=True)
    )

    reg = Registry()

    @reg.activity(name="activity_type")
    def activity_fn():
        activity.heartbeat("progress")
        activity.wait_for_cancelled(
            timeout=timedelta(seconds=5)
        )  # block until cancel event is set
        activity.raise_if_cancelled()
        raise AssertionError("expected cancellation")

    executor = ActivityExecutor(client, "task_list", "identity", 1, reg.get_activity)

    await executor.execute(fake_task("activity_type", ""))

    worker_stub.RespondActivityTaskCanceled.assert_called_once_with(
        RespondActivityTaskCanceledRequest(
            task_token=b"task_token",
            details=Payload(),
            identity="identity",
        )
    )
    worker_stub.RespondActivityTaskCompleted.assert_not_called()
    worker_stub.RespondActivityTaskFailed.assert_not_called()


async def test_activity_sync_api_raises_cancelled_after_cancel_request(client):
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskCanceled = AsyncMock(
        return_value=RespondActivityTaskCanceledResponse()
    )
    worker_stub.RecordActivityTaskHeartbeat = AsyncMock(
        return_value=RecordActivityTaskHeartbeatResponse(cancel_requested=True)
    )

    reg = Registry()

    @reg.activity(name="activity_type")
    def activity_fn():
        activity.heartbeat("progress")
        assert activity.wait_for_cancelled(timeout=timedelta(seconds=5))
        activity.info()
        raise AssertionError("expected activity API to raise cancellation")

    executor = ActivityExecutor(client, "task_list", "identity", 1, reg.get_activity)

    await executor.execute(fake_task("activity_type", ""))

    worker_stub.RespondActivityTaskCanceled.assert_called_once_with(
        RespondActivityTaskCanceledRequest(
            task_token=b"task_token",
            details=Payload(),
            identity="identity",
        )
    )
    worker_stub.RespondActivityTaskCompleted.assert_not_called()
    worker_stub.RespondActivityTaskFailed.assert_not_called()


async def test_activity_async_wait_for_cancelled_raises(client):
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskFailed = AsyncMock(
        return_value=RespondActivityTaskFailedResponse()
    )

    reg = Registry()

    @reg.activity(name="activity_type")
    async def activity_fn():
        activity.wait_for_cancelled()

    executor = ActivityExecutor(client, "task_list", "identity", 1, reg.get_activity)

    await executor.execute(fake_task("activity_type", ""))

    worker_stub.RespondActivityTaskFailed.assert_called_once()
    call = worker_stub.RespondActivityTaskFailed.call_args[0][0]
    assert "only supported in sync activities" in call.failure.details.decode()
    assert call.failure.reason == "RuntimeError"


async def test_activity_cancelled_error_without_request_reports_runtime_failure(client):
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskFailed = AsyncMock(
        return_value=RespondActivityTaskFailedResponse()
    )
    worker_stub.RespondActivityTaskCanceled = AsyncMock(
        return_value=RespondActivityTaskCanceledResponse()
    )

    reg = Registry()

    @reg.activity(name="activity_type")
    async def activity_fn():
        raise asyncio.CancelledError()

    executor = ActivityExecutor(client, "task_list", "identity", 1, reg.get_activity)

    await executor.execute(fake_task("activity_type", ""))

    worker_stub.RespondActivityTaskFailed.assert_called_once()
    call = worker_stub.RespondActivityTaskFailed.call_args[0][0]
    assert (
        "Activity raised asyncio.CancelledError without cancellation being requested"
        in call.failure.details.decode()
    )
    assert call.failure.reason == "RuntimeError"
    worker_stub.RespondActivityTaskCanceled.assert_not_called()
    worker_stub.RespondActivityTaskCompleted.assert_not_called()


async def test_activity_cancelled_exception_without_request_reports_failure(client):
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskFailed = AsyncMock(
        return_value=RespondActivityTaskFailedResponse()
    )
    worker_stub.RespondActivityTaskCanceled = AsyncMock(
        return_value=RespondActivityTaskCanceledResponse()
    )

    reg = Registry()

    @reg.activity(name="activity_type")
    def activity_fn():
        raise ActivityCancelledError("cleanup")

    executor = ActivityExecutor(client, "task_list", "identity", 1, reg.get_activity)

    await executor.execute(fake_task("activity_type", ""))

    worker_stub.RespondActivityTaskFailed.assert_called_once()
    call = worker_stub.RespondActivityTaskFailed.call_args[0][0]
    assert "raise ActivityCancelledError" in call.failure.details.decode()
    call.failure.details = bytes()
    assert call == RespondActivityTaskFailedRequest(
        task_token=b"task_token",
        failure=Failure(
            reason="ActivityCancelledError",
        ),
        identity="identity",
    )
    worker_stub.RespondActivityTaskCanceled.assert_not_called()
    worker_stub.RespondActivityTaskCompleted.assert_not_called()


async def test_activity_async_returns_despite_cancellation_reports_success(client):
    """Activity that ignores CancelledError and returns a value should be reported
    as completed, not cancelled — the activity's own decision takes precedence."""
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskCompleted = AsyncMock(
        return_value=RespondActivityTaskCompletedResponse()
    )
    worker_stub.RespondActivityTaskCanceled = AsyncMock(
        return_value=RespondActivityTaskCanceledResponse()
    )
    worker_stub.RecordActivityTaskHeartbeat = AsyncMock(
        return_value=RecordActivityTaskHeartbeatResponse(cancel_requested=True)
    )

    reg = Registry()

    @reg.activity(name="activity_type")
    async def ignore_cancel_fn():
        activity.heartbeat("progress")
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            # Intentionally swallow — activity decides to complete anyway
            pass
        return "finished despite cancel"

    executor = ActivityExecutor(client, "task_list", "identity", 1, reg.get_activity)

    await executor.execute(fake_task("activity_type", ""))

    worker_stub.RespondActivityTaskCompleted.assert_called_once_with(
        RespondActivityTaskCompletedRequest(
            task_token=b"task_token",
            result=Payload(data=b'"finished despite cancel"'),
            identity="identity",
        )
    )
    worker_stub.RespondActivityTaskCanceled.assert_not_called()


async def test_heartbeat_details_recovery_async(client):
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskCompleted = AsyncMock(
        return_value=RespondActivityTaskCompletedResponse()
    )

    reg = Registry()

    @reg.activity(name="activity_type")
    async def activity_fn():
        return activity.heartbeat_details(str, int)

    executor = ActivityExecutor(client, "task_list", "identity", 1, reg.get_activity)

    await executor.execute(
        fake_task("activity_type", "", heartbeat_details='"progress" 42')
    )

    worker_stub.RespondActivityTaskCompleted.assert_called_once_with(
        RespondActivityTaskCompletedRequest(
            task_token=b"task_token",
            result=Payload(data=b'["progress",42]'),
            identity="identity",
        )
    )


async def test_heartbeat_details_recovery_sync(client):
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskCompleted = AsyncMock(
        return_value=RespondActivityTaskCompletedResponse()
    )

    reg = Registry()

    @reg.activity(name="activity_type")
    def activity_fn():
        return activity.heartbeat_details(str, int)

    executor = ActivityExecutor(client, "task_list", "identity", 1, reg.get_activity)

    await executor.execute(
        fake_task("activity_type", "", heartbeat_details='"progress" 42')
    )

    worker_stub.RespondActivityTaskCompleted.assert_called_once_with(
        RespondActivityTaskCompletedRequest(
            task_token=b"task_token",
            result=Payload(data=b'["progress",42]'),
            identity="identity",
        )
    )


async def test_heartbeat_details_empty_when_no_previous_heartbeat(client):
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskCompleted = AsyncMock(
        return_value=RespondActivityTaskCompletedResponse()
    )

    reg = Registry()

    @reg.activity(name="activity_type")
    async def activity_fn():
        return activity.heartbeat_details()

    executor = ActivityExecutor(client, "task_list", "identity", 1, reg.get_activity)

    await executor.execute(fake_task("activity_type", ""))

    worker_stub.RespondActivityTaskCompleted.assert_called_once_with(
        RespondActivityTaskCompletedRequest(
            task_token=b"task_token",
            result=Payload(data=b"[]"),
            identity="identity",
        )
    )


async def test_heartbeat_details_recovery_across_attempts(client):
    """Simulate retry: first attempt has no heartbeat details and fails,
    second attempt receives heartbeat details from the server and succeeds."""
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskFailed = AsyncMock(
        return_value=RespondActivityTaskFailedResponse()
    )
    worker_stub.RespondActivityTaskCompleted = AsyncMock(
        return_value=RespondActivityTaskCompletedResponse()
    )
    worker_stub.RecordActivityTaskHeartbeat = AsyncMock(
        return_value=RecordActivityTaskHeartbeatResponse()
    )

    attempt_count = 0

    reg = Registry()

    @reg.activity(name="activity_type")
    async def activity_fn():
        nonlocal attempt_count
        attempt_count += 1

        details = activity.heartbeat_details()
        if not details:
            activity.heartbeat("step1", 50)
            raise RuntimeError("simulated failure on first attempt")

        return activity.heartbeat_details(str, int)

    executor = ActivityExecutor(client, "task_list", "identity", 1, reg.get_activity)

    # First attempt: no heartbeat details, activity heartbeats progress then fails
    await executor.execute(fake_task("activity_type", ""))
    worker_stub.RespondActivityTaskFailed.assert_called_once()
    worker_stub.RecordActivityTaskHeartbeat.assert_called_once_with(
        RecordActivityTaskHeartbeatRequest(
            task_token=b"task_token",
            details=Payload(data=b'"step1" 50'),
            identity="identity",
        )
    )

    # Second attempt: server provides heartbeat details from previous attempt
    await executor.execute(
        fake_task("activity_type", "", heartbeat_details='"step1" 50')
    )
    worker_stub.RespondActivityTaskCompleted.assert_called_once_with(
        RespondActivityTaskCompletedRequest(
            task_token=b"task_token",
            result=Payload(data=b'["step1",50]'),
            identity="identity",
        )
    )

    assert attempt_count == 2


# Heartbeat timeout of the auto heartbeat tests, so that the activity is
# heartbeated every 50ms
_AUTO_HEARTBEAT_TIMEOUT = timedelta(milliseconds=100)


async def test_activity_auto_heartbeat_async(client):
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskCompleted = AsyncMock(
        return_value=RespondActivityTaskCompletedResponse()
    )
    heartbeat_received = asyncio.Event()

    async def record_heartbeat(request):
        heartbeat_received.set()
        return RecordActivityTaskHeartbeatResponse()

    worker_stub.RecordActivityTaskHeartbeat = AsyncMock(side_effect=record_heartbeat)

    reg = Registry()

    @reg.activity(name="activity_type", enable_auto_heartbeat=True)
    async def activity_fn():
        await asyncio.wait_for(heartbeat_received.wait(), timeout=5)
        return "success"

    executor = ActivityExecutor(client, "task_list", "identity", 1, reg.get_activity)

    await executor.execute(
        fake_task("activity_type", "", heartbeat_timeout=_AUTO_HEARTBEAT_TIMEOUT)
    )

    worker_stub.RecordActivityTaskHeartbeat.assert_called_with(
        RecordActivityTaskHeartbeatRequest(
            task_token=b"task_token",
            details=Payload(),
            identity="identity",
        )
    )
    worker_stub.RespondActivityTaskCompleted.assert_called_once()


async def test_activity_auto_heartbeat_sync(client):
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskCompleted = AsyncMock(
        return_value=RespondActivityTaskCompletedResponse()
    )
    heartbeat_received = threading.Event()

    async def record_heartbeat(request):
        heartbeat_received.set()
        return RecordActivityTaskHeartbeatResponse()

    worker_stub.RecordActivityTaskHeartbeat = AsyncMock(side_effect=record_heartbeat)

    reg = Registry()

    @reg.activity(name="activity_type", enable_auto_heartbeat=True)
    def activity_fn():
        assert heartbeat_received.wait(timeout=5)
        return "success"

    executor = ActivityExecutor(client, "task_list", "identity", 1, reg.get_activity)

    await executor.execute(
        fake_task("activity_type", "", heartbeat_timeout=_AUTO_HEARTBEAT_TIMEOUT)
    )

    worker_stub.RecordActivityTaskHeartbeat.assert_called_with(
        RecordActivityTaskHeartbeatRequest(
            task_token=b"task_token",
            details=Payload(),
            identity="identity",
        )
    )
    worker_stub.RespondActivityTaskCompleted.assert_called_once()


async def test_activity_auto_heartbeat_repeats_latest_details(client):
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskCompleted = AsyncMock(
        return_value=RespondActivityTaskCompletedResponse()
    )
    heartbeats: list[RecordActivityTaskHeartbeatRequest] = []
    auto_heartbeat_received = asyncio.Event()

    async def record_heartbeat(request):
        heartbeats.append(request)
        if len(heartbeats) > 1:
            auto_heartbeat_received.set()
        return RecordActivityTaskHeartbeatResponse()

    worker_stub.RecordActivityTaskHeartbeat = AsyncMock(side_effect=record_heartbeat)

    reg = Registry()

    @reg.activity(name="activity_type", enable_auto_heartbeat=True)
    async def activity_fn():
        activity.heartbeat("progress", 50)
        await asyncio.wait_for(auto_heartbeat_received.wait(), timeout=5)
        return "success"

    executor = ActivityExecutor(client, "task_list", "identity", 1, reg.get_activity)

    await executor.execute(
        fake_task("activity_type", "", heartbeat_timeout=_AUTO_HEARTBEAT_TIMEOUT)
    )

    worker_stub.RespondActivityTaskCompleted.assert_called_once()
    assert len(heartbeats) > 1
    assert all(
        heartbeat.details == Payload(data=b'"progress" 50') for heartbeat in heartbeats
    )


async def test_activity_auto_heartbeat_keeps_previous_attempt_details(client):
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskCompleted = AsyncMock(
        return_value=RespondActivityTaskCompletedResponse()
    )
    heartbeat_received = asyncio.Event()

    async def record_heartbeat(request):
        heartbeat_received.set()
        return RecordActivityTaskHeartbeatResponse()

    worker_stub.RecordActivityTaskHeartbeat = AsyncMock(side_effect=record_heartbeat)

    reg = Registry()

    @reg.activity(name="activity_type", enable_auto_heartbeat=True)
    async def activity_fn():
        await asyncio.wait_for(heartbeat_received.wait(), timeout=5)
        return activity.heartbeat_details(str)

    executor = ActivityExecutor(client, "task_list", "identity", 1, reg.get_activity)

    await executor.execute(
        fake_task(
            "activity_type",
            "",
            heartbeat_details='"checkpoint"',
            heartbeat_timeout=_AUTO_HEARTBEAT_TIMEOUT,
        )
    )

    worker_stub.RecordActivityTaskHeartbeat.assert_called_with(
        RecordActivityTaskHeartbeatRequest(
            task_token=b"task_token",
            details=Payload(data=b'"checkpoint"'),
            identity="identity",
        )
    )
    worker_stub.RespondActivityTaskCompleted.assert_called_once_with(
        RespondActivityTaskCompletedRequest(
            task_token=b"task_token",
            result=Payload(data=b'["checkpoint"]'),
            identity="identity",
        )
    )


@pytest.mark.parametrize(
    "enable_auto_heartbeat, heartbeat_timeout",
    [
        pytest.param(False, _AUTO_HEARTBEAT_TIMEOUT, id="disabled"),
        pytest.param(True, timedelta(0), id="no heartbeat timeout"),
    ],
)
async def test_activity_without_auto_heartbeat(
    client, enable_auto_heartbeat, heartbeat_timeout
):
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskCompleted = AsyncMock(
        return_value=RespondActivityTaskCompletedResponse()
    )
    worker_stub.RecordActivityTaskHeartbeat = AsyncMock(
        return_value=RecordActivityTaskHeartbeatResponse()
    )

    reg = Registry()

    @reg.activity(name="activity_type", enable_auto_heartbeat=enable_auto_heartbeat)
    async def activity_fn():
        await asyncio.sleep(0.2)
        return "success"

    executor = ActivityExecutor(client, "task_list", "identity", 1, reg.get_activity)

    await executor.execute(
        fake_task("activity_type", "", heartbeat_timeout=heartbeat_timeout)
    )

    worker_stub.RecordActivityTaskHeartbeat.assert_not_called()
    worker_stub.RespondActivityTaskCompleted.assert_called_once()


async def test_activity_auto_heartbeat_stops_when_activity_completes(client):
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskCompleted = AsyncMock(
        return_value=RespondActivityTaskCompletedResponse()
    )
    heartbeat_received = asyncio.Event()

    async def record_heartbeat(request):
        heartbeat_received.set()
        return RecordActivityTaskHeartbeatResponse()

    worker_stub.RecordActivityTaskHeartbeat = AsyncMock(side_effect=record_heartbeat)

    reg = Registry()

    @reg.activity(name="activity_type", enable_auto_heartbeat=True)
    async def activity_fn():
        await asyncio.wait_for(heartbeat_received.wait(), timeout=5)
        return "success"

    executor = ActivityExecutor(client, "task_list", "identity", 1, reg.get_activity)

    await executor.execute(
        fake_task("activity_type", "", heartbeat_timeout=_AUTO_HEARTBEAT_TIMEOUT)
    )
    heartbeat_count = worker_stub.RecordActivityTaskHeartbeat.call_count
    await asyncio.sleep(0.2)

    assert worker_stub.RecordActivityTaskHeartbeat.call_count == heartbeat_count
    worker_stub.RespondActivityTaskCompleted.assert_called_once()


async def test_activity_auto_heartbeat_cancellation_async(client):
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskCanceled = AsyncMock(
        return_value=RespondActivityTaskCanceledResponse()
    )
    worker_stub.RecordActivityTaskHeartbeat = AsyncMock(
        return_value=RecordActivityTaskHeartbeatResponse(cancel_requested=True)
    )

    reg = Registry()

    @reg.activity(name="activity_type", enable_auto_heartbeat=True)
    async def activity_fn():
        await asyncio.sleep(5)
        return "not cancelled"

    executor = ActivityExecutor(client, "task_list", "identity", 1, reg.get_activity)

    await executor.execute(
        fake_task("activity_type", "", heartbeat_timeout=_AUTO_HEARTBEAT_TIMEOUT)
    )

    worker_stub.RespondActivityTaskCanceled.assert_called_once_with(
        RespondActivityTaskCanceledRequest(
            task_token=b"task_token",
            details=Payload(),
            identity="identity",
        )
    )
    worker_stub.RespondActivityTaskCompleted.assert_not_called()
    worker_stub.RespondActivityTaskFailed.assert_not_called()


async def test_activity_auto_heartbeat_cancellation_sync(client):
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskCanceled = AsyncMock(
        return_value=RespondActivityTaskCanceledResponse()
    )
    worker_stub.RecordActivityTaskHeartbeat = AsyncMock(
        return_value=RecordActivityTaskHeartbeatResponse(cancel_requested=True)
    )

    reg = Registry()

    @reg.activity(name="activity_type", enable_auto_heartbeat=True)
    def activity_fn():
        if activity.wait_for_cancelled(timeout=timedelta(seconds=5)):
            raise ActivityCancelledError()
        return "not cancelled"

    executor = ActivityExecutor(client, "task_list", "identity", 1, reg.get_activity)

    await executor.execute(
        fake_task("activity_type", "", heartbeat_timeout=_AUTO_HEARTBEAT_TIMEOUT)
    )

    worker_stub.RespondActivityTaskCanceled.assert_called_once_with(
        RespondActivityTaskCanceledRequest(
            task_token=b"task_token",
            details=Payload(),
            identity="identity",
        )
    )
    worker_stub.RespondActivityTaskCompleted.assert_not_called()
    worker_stub.RespondActivityTaskFailed.assert_not_called()


async def test_activity_auto_heartbeat_continues_after_cancellation(client):
    worker_stub = client.worker_stub
    worker_stub.RespondActivityTaskCompleted = AsyncMock(
        return_value=RespondActivityTaskCompletedResponse()
    )
    activity_cancelled = asyncio.Event()
    heartbeats_after_cancellation = asyncio.Event()

    async def record_heartbeat(request):
        if activity_cancelled.is_set():
            heartbeats_after_cancellation.set()
        return RecordActivityTaskHeartbeatResponse(cancel_requested=True)

    worker_stub.RecordActivityTaskHeartbeat = AsyncMock(side_effect=record_heartbeat)

    reg = Registry()

    @reg.activity(name="activity_type", enable_auto_heartbeat=True)
    async def activity_fn():
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            activity_cancelled.set()
        # Handling the cancellation isn't interrupted by the heartbeats that
        # keep the activity alive in the meantime
        await asyncio.wait_for(heartbeats_after_cancellation.wait(), timeout=5)
        return "cleaned up"

    executor = ActivityExecutor(client, "task_list", "identity", 1, reg.get_activity)

    await executor.execute(
        fake_task("activity_type", "", heartbeat_timeout=_AUTO_HEARTBEAT_TIMEOUT)
    )

    worker_stub.RespondActivityTaskCompleted.assert_called_once_with(
        RespondActivityTaskCompletedRequest(
            task_token=b"task_token",
            result=Payload(data=b'"cleaned up"'),
            identity="identity",
        )
    )
    worker_stub.RespondActivityTaskCanceled.assert_not_called()
