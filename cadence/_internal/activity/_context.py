import asyncio
import contextlib
import contextvars
import threading
from collections.abc import AsyncIterator
from concurrent.futures import Future as ConcurrentFuture
from concurrent.futures.thread import ThreadPoolExecutor
from datetime import timedelta
from typing import Any, Mapping, Sequence, Type

from cadence import Client
from cadence._internal.activity._definition import BaseDefinition
from cadence._internal.activity._heartbeat import _HeartbeatSender
from cadence._internal.context import extract_headers
from cadence.activity import ActivityInfo, ActivityContext
from cadence.api.v1.common_pb2 import Payload
from cadence.context import ContextPropagator


class _Context(ActivityContext):
    def __init__(
        self,
        client: Client,
        info: ActivityInfo,
        activity_def: BaseDefinition[[Any], Any],
        heartbeat_sender: _HeartbeatSender,
        context_propagators: Sequence[ContextPropagator] = (),
        headers: Mapping[str, bytes] | None = None,
    ):
        self._client = client
        self._info = info
        self._activity_def = activity_def
        self._heartbeat_sender = heartbeat_sender
        self._activity_task: asyncio.Task[Any] | None = None
        self._heartbeat_tasks: set[asyncio.Future[Any]] = set()
        self._heartbeat_tasks_lock = threading.Lock()
        self._cancel_event = asyncio.Event()
        self._context_propagators = tuple(context_propagators)
        self._headers = dict(headers) if headers is not None else {}

    async def execute(self, payload: Payload) -> Any:
        params = self._to_params(payload)
        # Fresh context: activity vars come from task headers, not worker ambient state.
        self._activity_task = asyncio.create_task(
            self._run_activity(params), context=contextvars.Context()
        )
        try:
            async with self._auto_heartbeat():
                return await self._activity_task
        except asyncio.CancelledError as e:
            if self.is_cancelled():
                raise
            raise RuntimeError(
                "Activity raised asyncio.CancelledError without cancellation being "
                "requested"
            ) from e
        finally:
            await self._wait_pending_heartbeats()

    async def _run_activity(self, params: list[Any]) -> Any:
        with self._activate():
            with extract_headers(self._context_propagators, self._headers):
                return await self._activity_def.impl_fn(*params)

    @contextlib.asynccontextmanager
    async def _auto_heartbeat(self) -> AsyncIterator[None]:
        """Heartbeat in the background while the activity runs, if enabled."""
        interval = self._info.heartbeat_timeout / 2
        if not self._activity_def.enable_auto_heartbeat or interval <= timedelta(0):
            yield
            return

        task = asyncio.create_task(self._heartbeat_periodically(interval))
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _heartbeat_periodically(self, interval: timedelta) -> None:
        while True:
            await asyncio.sleep(interval.total_seconds())
            # Keep heartbeating once cancellation is requested, so that the
            # activity isn't timed out while it cleans up.
            if await self._heartbeat_sender.resend_heartbeat():
                self._deliver_cancellation()

    async def _wait_pending_heartbeats(self) -> None:
        tasks = self._pending_heartbeat_tasks()
        if not tasks:
            return
        await asyncio.gather(*tasks, return_exceptions=True)

    def _track_heartbeat_task(self, task: asyncio.Future[Any]) -> None:
        with self._heartbeat_tasks_lock:
            self._heartbeat_tasks.add(task)
        task.add_done_callback(self._discard_heartbeat_task)

    def _discard_heartbeat_task(self, task: asyncio.Future[Any]) -> None:
        with self._heartbeat_tasks_lock:
            self._heartbeat_tasks.discard(task)

    def _pending_heartbeat_tasks(self) -> list[asyncio.Future[Any]]:
        with self._heartbeat_tasks_lock:
            return list(self._heartbeat_tasks)

    def _to_params(self, payload: Payload) -> list[Any]:
        return self._activity_def.signature.params_from_payload(
            self._client.data_converter, payload
        )

    def client(self) -> Client:
        return self._client

    def info(self) -> ActivityInfo:
        return self._info

    def heartbeat(self, *details: Any) -> None:
        heartbeat_task = asyncio.create_task(
            self._heartbeat_sender.send_heartbeat(*details)
        )
        heartbeat_task.add_done_callback(self._cancel_if_requested)
        self._track_heartbeat_task(heartbeat_task)

    def _cancel_if_requested(self, future: asyncio.Future[bool]) -> None:
        try:
            if future.result():
                self._deliver_cancellation()
        except Exception:
            # Heartbeat failure is already logged in _HeartbeatSender.send_heartbeat.
            pass

    def _deliver_cancellation(self) -> None:
        # Only deliver the request once, so that an activity cleaning up after
        # cancellation isn't cancelled again by later heartbeats.
        if self._activity_task is not None and not self.is_cancelled():
            self._cancel_event.set()
            self._activity_task.cancel()

    def heartbeat_details(self, *types: Type) -> list[Any]:
        return self._heartbeat_sender.get_details(*types)

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def wait_for_cancelled(self, timeout: timedelta | None = None) -> bool:
        raise RuntimeError(
            "wait_for_cancelled is only supported in sync activities; "
            "handle asyncio.CancelledError in async activities instead"
        )


class _SyncContext(_Context):
    def __init__(
        self,
        client: Client,
        info: ActivityInfo,
        activity_def: BaseDefinition[[Any], Any],
        executor: ThreadPoolExecutor,
        heartbeat_sender: _HeartbeatSender,
        context_propagators: Sequence[ContextPropagator] = (),
        headers: Mapping[str, bytes] | None = None,
    ):
        super().__init__(
            client,
            info,
            activity_def,
            heartbeat_sender,
            context_propagators,
            headers,
        )
        self._executor = executor
        self._sync_cancel_event = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None

    def is_cancelled(self) -> bool:
        return self._sync_cancel_event.is_set()

    async def execute(self, payload: Payload) -> Any:
        params = self._to_params(payload)
        self._loop = asyncio.get_running_loop()
        try:
            async with self._auto_heartbeat():
                return await self._loop.run_in_executor(
                    self._executor, self._run, params
                )
        finally:
            await self._wait_pending_heartbeats()

    def _run(self, args: list[Any]) -> Any:
        with self._activate():
            with extract_headers(self._context_propagators, self._headers):
                return self._activity_def.impl_fn(*args)

    def client(self) -> Client:
        raise RuntimeError("client is only supported in async activities")

    def heartbeat(self, *details: Any) -> None:
        if self._loop is None:
            raise RuntimeError("heartbeat() called before activity execution started")
        future: ConcurrentFuture[bool] = asyncio.run_coroutine_threadsafe(
            self._heartbeat_sender.send_heartbeat(*details), self._loop
        )
        future.add_done_callback(self._sync_cancel_if_requested)
        wrapped = asyncio.wrap_future(future, loop=self._loop)
        self._track_heartbeat_task(wrapped)

    def _sync_cancel_if_requested(self, future: ConcurrentFuture[bool]) -> None:
        try:
            if future.result():
                self._deliver_cancellation()
        except Exception:
            pass

    def _deliver_cancellation(self) -> None:
        self._sync_cancel_event.set()

    def wait_for_cancelled(self, timeout: timedelta | None = None) -> bool:
        if timeout is None:
            sec: float | None = None
        else:
            sec = timeout.total_seconds()
        return self._sync_cancel_event.wait(sec)
