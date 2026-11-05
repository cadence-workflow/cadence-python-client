"""Store, task dispatch and virtual time for the in-memory test server.

Time model (see ``cadence.testing.TestServer`` for the user-facing summary):

* Time skipping is locked by default, and virtual time then advances at
  wall-clock rate. It unlocks while a client waits for a workflow to close
  (a close-event history long poll).
* While unlocked, time jumps to the next timer whenever the server is idle: no
  decision or query outstanding and no activity scheduled or running. Work on a
  task list nobody polls doesn't count, so it can't freeze time forever.
* While unlocked, virtual time advances at wall-clock rate only when an activity
  is running. It is frozen while decisions run, which keeps event timestamps
  reproducible.

Decision and query tasks are dispatched one at a time across the whole server,
in the order they were scheduled. Activity tasks are dispatched in parallel.

Each task list queues its scheduled tasks as (run, scheduled event id), and a
decision list also queues queries, in arrival order. An entry is checked when it
reaches the head, so tasks that stopped waiting are dropped there.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import itertools
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import TypeVar

from cadence.api.v1 import domain_pb2, workflow_pb2
from cadence.api.v1.query_pb2 import WorkflowQuery, WorkflowQueryResult
from cadence.api.v1.tasklist_pb2 import (
    TASK_LIST_TYPE_ACTIVITY,
    TASK_LIST_TYPE_DECISION,
    TaskListType,
)
from cadence.api.v1.service_worker_pb2 import (
    PollForActivityTaskResponse,
    PollForDecisionTaskResponse,
)
from cadence.api.v1.history_pb2 import (
    HistoryEvent,
    WorkflowExecutionSignaledEventAttributes,
    WorkflowExecutionStartedEventAttributes,
)
from cadence.testing._server import _errors
from cadence.testing._server._clock import Clock
from cadence.testing._server._execution import (
    Execution,
    PendingActivity,
    PendingChild,
)
from cadence.testing._server._task_list import PendingQuery, TaskList
from cadence.testing._server._util import encode_token

_QUERY_TASK_TIMEOUT_SECONDS = 10.0
# How long (wall clock) queued work keeps the server busy after its task list
# last saw a poller, so time doesn't skip past work a worker is about to pick
# up. A new task list counts as having just seen one.
POLLER_GRACE_SECONDS = 2.0

_T = TypeVar("_T")

logger = logging.getLogger(__name__)


class Backend:
    def __init__(self, start_time: datetime) -> None:
        # Replaced on every wake, so each waiter sees the next change.
        self._changed = asyncio.Event()
        # Time only skips while something has unlocked it, such as long
        # polling for a workflow result or TestServer.sleep
        self._unlockers = 0
        self.clock = Clock(start_time, on_new_timer=self._wake)
        # Task, query, run, domain and request ids all come from one counter.
        self._ids = itertools.count(1)

        self._domains: dict[str, domain_pb2.Domain] = {}
        # Every run of each workflow, oldest first, so the current run is last.
        self._workflows: dict[tuple[str, str], list[Execution]] = {}

        # Keyed by (domain, task list name, type).
        self._task_lists: dict[tuple[str, str, TaskListType], TaskList] = {}
        # The one decision or query task handed out server-wide.
        self._decision_in_flight: Execution | PendingQuery | None = None
        # We never skip time while activities are running.
        self._running_activities = 0
        # Async callbacks from call_at that haven't finished. Time doesn't skip
        # while any are running.
        self._callback_tasks: set[asyncio.Future[None]] = set()

        self._task: asyncio.Task[None] | None = None
        self.clock.set_running(True)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._run())

    async def stop(self) -> None:
        self.clock.cancel_wall_timers()
        # Stop the scheduler first, so it can't start new callbacks meanwhile.
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        callbacks = list(self._callback_tasks)
        for task in callbacks:
            task.cancel()
        if callbacks:
            await asyncio.wait(callbacks)

    # ------------------------------------------------------------------
    # Helpers used by Execution
    # ------------------------------------------------------------------

    def now(self) -> datetime:
        return self.clock.now()

    def next_task_id(self) -> int:
        return next(self._ids)

    def new_run_id(self) -> str:
        return str(uuid.UUID(int=next(self._ids), version=4))

    def _wake(self) -> None:
        """Make pollers and the scheduler re-check pending work and idleness."""
        self._changed.set()
        self._changed = asyncio.Event()

    # ------------------------------------------------------------------
    # Store
    # ------------------------------------------------------------------

    def domain(self, name: str) -> domain_pb2.Domain:
        if not name:
            raise _errors.bad_request("domain is not set")
        if name not in self._domains:
            self._domains[name] = domain_pb2.Domain(
                id=self.new_run_id(),
                name=name,
                status=domain_pb2.DOMAIN_STATUS_REGISTERED,
            )
        return self._domains[name]

    def describe_domain(self, name: str) -> domain_pb2.Domain:
        """Domains are created on first use, but describing doesn't create one."""
        domain = self._domains.get(name)
        if domain is None:
            raise _errors.entity_not_exists(f"domain not found: {name}")
        return domain

    def register_domain(self, name: str, description: str, owner_email: str) -> None:
        if name in self._domains:
            raise _errors.domain_already_exists(name)
        d = self.domain(name)
        d.description = description
        d.owner_email = owner_email

    def find_run(
        self, domain: str, workflow_id: str, run_id: str = ""
    ) -> Execution | None:
        """The given run, or the current one when ``run_id`` is empty."""
        runs = self._workflows.get((domain, workflow_id))
        if not runs:
            return None
        if not run_id:
            return runs[-1]
        return next((ex for ex in reversed(runs) if ex.run_id == run_id), None)

    def get_run(self, domain: str, workflow_id: str, run_id: str = "") -> Execution:
        ex = self.find_run(domain, workflow_id, run_id)
        if ex is None:
            raise _errors.entity_not_exists(
                f"workflow execution not found: {workflow_id}/{run_id}"
            )
        return ex

    def start_workflow(
        self,
        domain: str,
        workflow_id: str,
        attrs: WorkflowExecutionStartedEventAttributes,
        reuse_policy: int,
        signal: WorkflowExecutionSignaledEventAttributes | None = None,
    ) -> Execution:
        """Start a run, or return the existing one for a repeated request id."""
        self.domain(domain)
        current = self.find_run(domain, workflow_id)
        if current is not None:
            request_id = attrs.request_id
            if request_id and current.attrs.request_id == request_id:
                return current
            if not current.closed:
                if (
                    reuse_policy
                    != workflow_pb2.WORKFLOW_ID_REUSE_POLICY_TERMINATE_IF_RUNNING
                ):
                    raise _errors.already_started(
                        current.attrs.request_id, current.run_id
                    )
                current.terminate(
                    "terminated by a new start (TERMINATE_IF_RUNNING)",
                    None,
                    attrs.identity,
                )
            elif reuse_policy == workflow_pb2.WORKFLOW_ID_REUSE_POLICY_REJECT_DUPLICATE:
                raise _errors.already_started(current.attrs.request_id, current.run_id)
            elif reuse_policy in (
                workflow_pb2.WORKFLOW_ID_REUSE_POLICY_INVALID,
                workflow_pb2.WORKFLOW_ID_REUSE_POLICY_ALLOW_DUPLICATE_FAILED_ONLY,
            ) and current.info.close_status in (
                workflow_pb2.WORKFLOW_EXECUTION_CLOSE_STATUS_COMPLETED,
                workflow_pb2.WORKFLOW_EXECUTION_CLOSE_STATUS_CONTINUED_AS_NEW,
            ):
                raise _errors.already_started(current.attrs.request_id, current.run_id)
        run_id = self.new_run_id()
        return self.start_run(domain, workflow_id, run_id, attrs, signal)

    def start_run(
        self,
        domain: str,
        workflow_id: str,
        run_id: str,
        attrs: WorkflowExecutionStartedEventAttributes,
        signal: WorkflowExecutionSignaledEventAttributes | None = None,
    ) -> Execution:
        expiration_interval = attrs.retry_policy.expiration_interval.ToTimedelta()
        if (
            attrs.HasField("retry_policy")
            and not attrs.HasField("expiration_time")
            and expiration_interval > timedelta(0)
        ):
            attrs.expiration_time.FromDatetime(self.now() + expiration_interval)
        ex = Execution(self, domain, workflow_id, run_id, attrs)
        self._workflows.setdefault((domain, workflow_id), []).append(ex)
        ex.start(signal)
        return ex

    def apply_parent_close_policy(self, child: PendingChild) -> None:
        info = child.info
        target = self.find_run(info.domain, info.workflow_execution.workflow_id)
        if target is None or target.closed:
            return
        if info.parent_close_policy == workflow_pb2.PARENT_CLOSE_POLICY_TERMINATE:
            target.terminate("by parent close policy", None, "")
        elif (
            info.parent_close_policy == workflow_pb2.PARENT_CLOSE_POLICY_REQUEST_CANCEL
        ):
            target.request_cancel("", "")

    def notify_parent(
        self, parent: workflow_pb2.ParentExecutionInfo, close_event: HistoryEvent
    ) -> None:
        ex = self.find_run(
            parent.domain_name,
            parent.workflow_execution.workflow_id,
            parent.workflow_execution.run_id,
        )
        if ex is not None:
            ex.child_closed(parent.initiated_id, close_event)

    async def wait_for_close(self, ex: Execution) -> None:
        """Wait for ``ex`` to close. Time skipping is unlocked meanwhile."""
        self._unlockers += 1
        self._wake()
        try:
            while not ex.closed:
                await ex.wait_for_history_change()
        finally:
            self._unlockers -= 1
            self._wake()

    def call_at(
        self, when: datetime, callback: Callable[[], Awaitable[None] | None]
    ) -> None:
        """Run ``callback`` at ``when``, staying busy until an awaitable it
        returns completes."""

        def fire() -> None:
            result = callback()
            if inspect.isawaitable(result):
                # Added before the scheduler's busy check that follows this
                # timer, so time can't skip ahead of the callback.
                task = asyncio.ensure_future(result)
                self._callback_tasks.add(task)
                task.add_done_callback(self._callback_done)

        self.clock.call_at(when, fire)

    def _callback_done(self, task: asyncio.Future[None]) -> None:
        self._callback_tasks.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("Test server callback failed", exc_info=error)
        self._wake()

    async def sleep(self, duration: timedelta) -> None:
        """Wait until virtual time advances by ``duration``, unlocking time skipping."""
        woken = asyncio.Event()

        def wake_up() -> None:
            # Lock again before the scheduler's next pass, which runs before
            # this coroutine resumes and could otherwise skip past the deadline.
            self._unlockers -= 1
            woken.set()

        timer = self.clock.call_at(self.now() + duration, wake_up)
        self._unlockers += 1
        self._wake()
        try:
            await woken.wait()
        finally:
            if not woken.is_set():
                timer.cancel()
                self._unlockers -= 1
                self._wake()

    # ------------------------------------------------------------------
    # Task dispatching
    # ------------------------------------------------------------------

    def _get_task_list(self, domain: str, name: str, type: TaskListType) -> TaskList:
        key = (domain, name, type)
        tl = self._task_lists.get(key)
        if tl is None:
            tl = self._task_lists[key] = TaskList(type)
        return tl

    def on_decision_scheduled(self, ex: Execution, scheduled_event_id: int) -> None:
        tl = self._get_task_list(ex.domain, ex.task_list, TASK_LIST_TYPE_DECISION)
        tl.add_task((ex, scheduled_event_id))
        self._wake()

    def on_decision_finished(self, ex: Execution) -> None:
        if self._decision_in_flight is ex:
            self._decision_in_flight = None
        self._wake()

    def on_activity_scheduled(self, ex: Execution, activity: PendingActivity) -> None:
        tl = self._get_task_list(
            ex.domain, activity.attrs.task_list.name, TASK_LIST_TYPE_ACTIVITY
        )
        tl.add_task((ex, activity.scheduled.event_id))
        self._wake()

    def on_activity_started(self) -> None:
        self._running_activities += 1
        self._wake()

    def on_activity_stopped(self) -> None:
        self._running_activities -= 1
        self._wake()

    def on_run_closed(self) -> None:
        # scheduled tasks in the TaskList may now be invalid
        self._wake()

    # ------------------------------------------------------------------
    # Polling
    # ------------------------------------------------------------------

    async def _long_poll(
        self, tl: TaskList, timeout: float, take: Callable[[], _T | None]
    ) -> _T | None:
        """Wait until ``take`` starts a task or the long poll expires."""
        with tl.polling():
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(timeout):
                    while (task := take()) is None:
                        await self._changed.wait()
                    return task
        return None

    async def poll_decision(
        self, domain: str, task_list: str, identity: str, timeout: float
    ) -> PollForDecisionTaskResponse:
        self.domain(domain)
        tl = self._get_task_list(domain, task_list, TASK_LIST_TYPE_DECISION)

        def take() -> PollForDecisionTaskResponse | None:
            # Only one decision or query task is out server-wide.
            if self._decision_in_flight is not None or (task := tl.pop()) is None:
                return None
            if isinstance(task, PendingQuery):
                task.started.set()
                self._decision_in_flight = task
                token = encode_token(kind="query", query_id=task.id)
                return task.execution.query_task(token, task.query)
            ex = task[0]
            self._decision_in_flight = ex
            return ex.start_decision(identity, request_id=self.new_run_id())

        return await self._long_poll(tl, timeout, take) or PollForDecisionTaskResponse()

    async def poll_activity(
        self, domain: str, task_list: str, identity: str, timeout: float
    ) -> PollForActivityTaskResponse:
        self.domain(domain)
        tl = self._get_task_list(domain, task_list, TASK_LIST_TYPE_ACTIVITY)

        def take() -> PollForActivityTaskResponse | None:
            if (task := tl.pop()) is None:
                return None
            # Only decision TaskLists hold queries.
            assert not isinstance(task, PendingQuery)
            ex, scheduled_event_id = task
            activity = ex.scheduled_activity(scheduled_event_id)
            assert activity is not None
            return ex.start_activity(activity, identity)

        return await self._long_poll(tl, timeout, take) or PollForActivityTaskResponse()

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------

    async def query(self, ex: Execution, query: WorkflowQuery) -> WorkflowQueryResult:
        while not ex.has_completed_decision and not ex.closed:
            await ex.wait_for_history_change()
        if not ex.has_completed_decision:
            raise _errors.query_failed(
                "workflow closed before its first decision task completed"
            )
        loop = asyncio.get_running_loop()
        pending = PendingQuery(next(self._ids), ex, query, loop.create_future())
        tl = self._get_task_list(ex.domain, ex.task_list, TASK_LIST_TYPE_DECISION)
        tl.add_task(pending)
        self._wake()
        try:
            await pending.started.wait()
            async with asyncio.timeout(_QUERY_TASK_TIMEOUT_SECONDS):
                return await pending.future
        except TimeoutError:
            raise _errors.query_failed(
                "query task timed out waiting for a worker"
            ) from None
        finally:
            # Makes an unstarted query stale, so its task list drops it.
            pending.future.cancel()
            # Frees the dispatch slot however a started query ends.
            if self._decision_in_flight is pending:
                self._decision_in_flight = None
                self._wake()

    def complete_query(self, query_id: int, result: WorkflowQueryResult) -> None:
        # A started query holds the dispatch slot until it ends.
        pending = self._decision_in_flight
        if not isinstance(pending, PendingQuery) or pending.id != query_id:
            raise _errors.entity_not_exists("query task not found")
        if not pending.future.done():
            pending.future.set_result(result)

    # ------------------------------------------------------------------
    # Time skipping
    # ------------------------------------------------------------------

    def _poller_progress_deadline(self) -> float:
        """Monotonic time until which work queued for a poller keeps the server busy.

        When we have tasks queued we need to wait for pollers to pick them up. If
        we start time skipping then we'd skip to their timeout.

        If we haven't seen a poller then we allow time skipping so that the tasks
        quickly time out.
        """
        until = float("-inf")
        for tl in self._task_lists.values():
            if not tl.empty():
                until = max(until, tl.last_poller_seen())
        return until + POLLER_GRACE_SECONDS

    def _next_wake_delay(self, poller_deadline: float) -> float | None:
        delay: float | None = None
        fire_at = self.clock.next_timer_at()
        if fire_at is not None and self.clock.running:
            delay = max(0.0, (fire_at - self.now()).total_seconds())
        # Re-check when queued work stops keeping the server busy.
        busy = poller_deadline - time.monotonic()
        if busy > 0 and (delay is None or busy < delay):
            delay = busy
        return delay

    async def _run(self) -> None:
        while True:
            changed = self._changed
            self.clock.fire_due_timers()
            self.clock.set_running(self._unlockers == 0 or self._running_activities > 0)
            poller_deadline = self._poller_progress_deadline()
            # Can't skip time during these as something is actually running
            busy = (
                self._running_activities > 0
                or self._decision_in_flight is not None
                or bool(self._callback_tasks)
                or poller_deadline > time.monotonic()
            )
            if self._unlockers > 0 and not busy:
                fire_at = self.clock.next_timer_at()
                if fire_at is not None:
                    self.clock.advance_to(fire_at)
                    continue
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(self._next_wake_delay(poller_deadline)):
                    await changed.wait()
