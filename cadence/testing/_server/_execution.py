"""A single workflow run: history, decisions, activities, timers.

Every mutation happens synchronously on the event loop, so no locking is needed.
Events that arrive while a decision task is in flight are buffered and appended
after the decision completes, as the Cadence history service does. That keeps a
``DecisionTaskStarted`` event always followed by its completion in the history.
"""

from __future__ import annotations

import asyncio
import enum
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from google.protobuf.message import Message

from cadence.api.v1 import decision_pb2, history_pb2, workflow_pb2
from cadence.api.v1.common_pb2 import Failure, Payload, WorkflowExecution, WorkflowType
from cadence.api.v1.query_pb2 import WorkflowQuery
from cadence.api.v1.service_worker_pb2 import (
    PollForActivityTaskResponse,
    PollForDecisionTaskResponse,
)
from cadence.api.v1.service_workflow_pb2 import DescribeWorkflowExecutionResponse
from cadence.api.v1.tasklist_pb2 import TaskList
from cadence.testing._server import _errors
from cadence.testing._server._clock import VirtualTimer
from cadence.testing._server._util import (
    copy_set_fields,
    duration,
    encode_token,
    next_retry_backoff,
    optional,
)

if TYPE_CHECKING:
    from cadence.testing._server._backend import Backend

# Prefix of the failure reason when the server fails a workflow because its
# decision task failed or timed out.
DECISION_TASK_FAILURE_REASON = "cadenceInternal:DecisionTaskFailed"
_TIMEOUT_REASON_PREFIX = "cadenceInternal:Timeout "

# The close status each workflow close event stands for.
_CLOSE_STATUS = {
    "workflow_execution_completed_event_attributes": workflow_pb2.WORKFLOW_EXECUTION_CLOSE_STATUS_COMPLETED,
    "workflow_execution_failed_event_attributes": workflow_pb2.WORKFLOW_EXECUTION_CLOSE_STATUS_FAILED,
    "workflow_execution_canceled_event_attributes": workflow_pb2.WORKFLOW_EXECUTION_CLOSE_STATUS_CANCELED,
    "workflow_execution_terminated_event_attributes": workflow_pb2.WORKFLOW_EXECUTION_CLOSE_STATUS_TERMINATED,
    "workflow_execution_continued_as_new_event_attributes": workflow_pb2.WORKFLOW_EXECUTION_CLOSE_STATUS_CONTINUED_AS_NEW,
    "workflow_execution_timed_out_event_attributes": workflow_pb2.WORKFLOW_EXECUTION_CLOSE_STATUS_TIMED_OUT,
}

# The field a child's close event passes on to the parent's matching
# ChildWorkflowExecution*EventAttributes. Terminated passes on nothing.
_CHILD_CLOSE_FIELD = {
    "workflow_execution_completed_event_attributes": "result",
    "workflow_execution_failed_event_attributes": "failure",
    "workflow_execution_canceled_event_attributes": "details",
    "workflow_execution_timed_out_event_attributes": "timeout_type",
}


class ActivityState(enum.Enum):
    SCHEDULED = 0
    STARTED = 1
    BACKOFF = 2
    CLOSED = 3


@dataclass
class PendingActivity:
    """An activity from scheduling until it completes, fails, times out or is canceled.

    ``scheduled`` is its ActivityTaskScheduled event, with defaulted timeouts,
    task list and retry expiration. ``info`` holds the per-attempt state that
    DescribeWorkflowExecution reports.
    """

    scheduled: history_pb2.HistoryEvent
    info: workflow_pb2.PendingActivityInfo
    state: ActivityState = ActivityState.SCHEDULED
    cancel_requested_event_id: int = 0
    schedule_to_close_timer: VirtualTimer | None = None
    # Schedule-to-start, start-to-close or retry backoff, whichever phase the
    # attempt is in.
    attempt_timer: VirtualTimer | None = None
    heartbeat_timer: VirtualTimer | None = None

    @property
    def attrs(self) -> history_pb2.ActivityTaskScheduledEventAttributes:
        return self.scheduled.activity_task_scheduled_event_attributes

    def cancel_timers(self) -> None:
        for timer in (
            self.schedule_to_close_timer,
            self.attempt_timer,
            self.heartbeat_timer,
        ):
            if timer is not None:
                timer.cancel()


@dataclass
class PendingChild:
    info: workflow_pb2.PendingChildExecutionInfo
    started_event_id: int


@dataclass
class UserTimer:
    started_event_id: int
    timer: VirtualTimer


_CLOSE_DECISIONS = {
    "complete_workflow_execution_decision_attributes",
    "fail_workflow_execution_decision_attributes",
    "cancel_workflow_execution_decision_attributes",
    "continue_as_new_workflow_execution_decision_attributes",
}


class Execution:
    def __init__(
        self,
        backend: "Backend",
        domain: str,
        workflow_id: str,
        run_id: str,
        attrs: history_pb2.WorkflowExecutionStartedEventAttributes,
    ) -> None:
        """``attrs`` becomes the run's WorkflowExecutionStarted event, with
        ``original_execution_run_id``, and ``first_execution_run_id`` when it is
        empty, filled in."""
        self.backend = backend
        self.domain = domain
        # What DescribeWorkflowExecution reports. _close fills in the close fields.
        self.info = workflow_pb2.WorkflowExecutionInfo(
            workflow_execution=WorkflowExecution(
                workflow_id=workflow_id, run_id=run_id
            ),
            type=attrs.workflow_type,
            task_list=attrs.task_list.name,
        )
        self.info.start_time.FromDatetime(backend.now())
        copy_set_fields(
            self.info, attrs, "memo", "parent_execution_info", "search_attributes"
        )

        # The scheduled or started decision task, if any.
        self.decision: workflow_pb2.PendingDecisionInfo | None = None
        self.decision_started_event_id = 0
        self.last_completed_started_event_id = 0
        self._decision_timeout: asyncio.TimerHandle | None = None
        self._buffered: list[Callable[[], None]] = []

        self.activities: dict[int, PendingActivity] = {}
        self.user_timers: dict[str, UserTimer] = {}
        self.children: dict[int, PendingChild] = {}
        self.cancel_requested = False
        self._cancel_request_id = ""
        self.request_ids: set[str] = set()
        self._execution_timer: VirtualTimer | None = None
        # Delays the first decision by first_decision_task_backoff.
        self._start_timer: VirtualTimer | None = None
        # Shared by everyone waiting for the next history event.
        self._history_waiter: asyncio.Event | None = None

        self.history: list[history_pb2.HistoryEvent] = []
        attrs.original_execution_run_id = run_id
        if not attrs.first_execution_run_id:
            attrs.first_execution_run_id = run_id
        self._add_event("workflow_execution_started_event_attributes", attrs)

    # ------------------------------------------------------------------
    # Basics
    # ------------------------------------------------------------------

    @property
    def run_id(self) -> str:
        return self.info.workflow_execution.run_id

    @property
    def workflow_id(self) -> str:
        return self.info.workflow_execution.workflow_id

    @property
    def task_list(self) -> str:
        return self.info.task_list

    @property
    def attrs(self) -> history_pb2.WorkflowExecutionStartedEventAttributes:
        """The attributes of this run's WorkflowExecutionStarted event."""
        return self.history[0].workflow_execution_started_event_attributes

    @property
    def closed(self) -> bool:
        return (
            self.info.close_status
            != workflow_pb2.WORKFLOW_EXECUTION_CLOSE_STATUS_INVALID
        )

    @property
    def task_timeout(self) -> timedelta:
        return duration(self.attrs.task_start_to_close_timeout)

    @property
    def has_completed_decision(self) -> bool:
        return self.last_completed_started_event_id != 0

    @property
    def decision_started(self) -> bool:
        return (
            self.decision is not None
            and self.decision.state == workflow_pb2.PENDING_DECISION_STATE_STARTED
        )

    @property
    def _decision_scheduled_event_id(self) -> int:
        return self.decision.schedule_id if self.decision is not None else 0

    def _has_decision(
        self, state: workflow_pb2.PendingDecisionState, scheduled_event_id: int
    ) -> bool:
        """Whether the decision scheduled as ``scheduled_event_id`` is in ``state``."""
        return (
            self.decision is not None
            and self.decision.state == state
            and self.decision.schedule_id == scheduled_event_id
        )

    def is_decision_scheduled(self, scheduled_event_id: int) -> bool:
        """Whether the decision scheduled as ``scheduled_event_id`` still waits to start."""
        return self._has_decision(
            workflow_pb2.PENDING_DECISION_STATE_SCHEDULED, scheduled_event_id
        )

    def execution(self) -> WorkflowExecution:
        return WorkflowExecution(workflow_id=self.workflow_id, run_id=self.run_id)

    def task_token(self, kind: str, **fields: Any) -> bytes:
        """A task token that identifies this run and the task within it."""
        return encode_token(
            kind=kind,
            domain=self.domain,
            workflow_id=self.workflow_id,
            run_id=self.run_id,
            **fields,
        )

    def _add_event(self, attr: str, attrs: Message) -> history_pb2.HistoryEvent:
        # The close event is always the last one.
        assert not self.closed, f"{attr} added after the run closed"
        event = history_pb2.HistoryEvent(
            event_id=len(self.history) + 1, task_id=self.backend.next_task_id()
        )
        event.event_time.FromDatetime(self.backend.now())
        getattr(event, attr).CopyFrom(attrs)
        self.history.append(event)
        if self._history_waiter is not None:
            self._history_waiter.set()
            self._history_waiter = None
        return event

    async def wait_for_history_change(self) -> None:
        """Wait until the next event is appended to this run's history."""
        if self._history_waiter is None:
            self._history_waiter = asyncio.Event()
        await self._history_waiter.wait()

    def _maybe_buffer(self, step: Callable[[], None]) -> None:
        """Run a history-producing step now, or after the in-flight decision."""
        if self.decision_started:
            self._buffered.append(step)
        else:
            step()

    def _flush_buffered(self) -> None:
        # A step that closes the run also clears the rest.
        while self._buffered:
            self._buffered.pop(0)()

    def _maybe_buffer_event(self, attr: str, attrs: Message) -> None:
        """Append an event, now or after the in-flight decision, then decide."""

        def step() -> None:
            self._add_event(attr, attrs)
            self.schedule_decision()

        self._maybe_buffer(step)

    def _replace_timer(
        self,
        old: VirtualTimer | None,
        fire_at: datetime,
        callback: Callable[[], None],
    ) -> VirtualTimer:
        """Cancel ``old``, if any, and run ``callback`` at ``fire_at`` instead."""
        if old is not None:
            old.cancel()
        return self.backend.clock.call_at(fire_at, callback)

    # ------------------------------------------------------------------
    # Start
    # ------------------------------------------------------------------

    def start(
        self, signal: history_pb2.WorkflowExecutionSignaledEventAttributes | None = None
    ) -> None:
        attrs = self.attrs
        if attrs.request_id:
            self.request_ids.add(attrs.request_id)
        if signal is not None:
            self._add_event("workflow_execution_signaled_event_attributes", signal)

        now = self.backend.now()
        backoff = duration(attrs.first_decision_task_backoff)
        clock = self.backend.clock
        self._execution_timer = clock.call_at(
            now + backoff + duration(attrs.execution_start_to_close_timeout),
            self._execution_timed_out,
        )
        if backoff > timedelta(0):
            self._start_timer = clock.call_at(now + backoff, self.schedule_decision)
        else:
            self.schedule_decision()

    # ------------------------------------------------------------------
    # Decisions
    # ------------------------------------------------------------------

    def schedule_decision(self) -> None:
        if self.closed or self.decision is not None:
            return
        attrs = history_pb2.DecisionTaskScheduledEventAttributes(
            task_list=TaskList(name=self.task_list)
        )
        attrs.start_to_close_timeout.CopyFrom(self.attrs.task_start_to_close_timeout)
        event = self._add_event("decision_task_scheduled_event_attributes", attrs)
        self.decision = workflow_pb2.PendingDecisionInfo(
            state=workflow_pb2.PENDING_DECISION_STATE_SCHEDULED,
            schedule_id=event.event_id,
            scheduled_time=event.event_time,
        )
        self.backend.on_decision_scheduled(self, event.event_id)

    def start_decision(
        self, identity: str, request_id: str
    ) -> PollForDecisionTaskResponse:
        decision = self.decision
        assert decision is not None
        scheduled_event_id = decision.schedule_id
        started = self._add_event(
            "decision_task_started_event_attributes",
            history_pb2.DecisionTaskStartedEventAttributes(
                scheduled_event_id=scheduled_event_id,
                identity=identity,
                request_id=request_id,
            ),
        )
        decision.state = workflow_pb2.PENDING_DECISION_STATE_STARTED
        decision.started_time.CopyFrom(started.event_time)
        self.decision_started_event_id = started.event_id
        self._decision_timeout = self.backend.clock.call_later_wall(
            self.task_timeout.total_seconds(),
            lambda: self._decision_timed_out(scheduled_event_id),
        )
        response = self._decision_task_response(
            self.task_token("decision", scheduled_event_id=scheduled_event_id)
        )
        response.started_event_id = started.event_id
        response.scheduled_time.CopyFrom(decision.scheduled_time)
        response.started_time.CopyFrom(decision.started_time)
        return response

    def query_task(
        self, token: bytes, query: WorkflowQuery
    ) -> PollForDecisionTaskResponse:
        response = self._decision_task_response(token)
        response.query.CopyFrom(query)
        response.started_time.FromDatetime(self.backend.now())
        return response

    def _decision_task_response(self, token: bytes) -> PollForDecisionTaskResponse:
        response = PollForDecisionTaskResponse(
            task_token=token,
            workflow_execution=self.execution(),
            workflow_type=self.info.type,
            workflow_execution_task_list=TaskList(name=self.task_list),
            history=history_pb2.History(events=self.history),
            next_event_id=len(self.history) + 1,
        )
        if self.last_completed_started_event_id:
            response.previous_started_event_id.value = (
                self.last_completed_started_event_id
            )
        return response

    def _check_decision_token(self, token: dict[str, Any]) -> None:
        if not self._has_decision(
            workflow_pb2.PENDING_DECISION_STATE_STARTED,
            token.get("scheduled_event_id", -1),
        ):
            raise _errors.entity_not_exists("decision task not found")

    def _add_decision_failed(
        self,
        cause: workflow_pb2.DecisionTaskFailedCause,
        identity: str = "",
        failure: Failure | None = None,
    ) -> history_pb2.HistoryEvent:
        attrs = history_pb2.DecisionTaskFailedEventAttributes(
            scheduled_event_id=self._decision_scheduled_event_id,
            started_event_id=self.decision_started_event_id,
            cause=cause,
            identity=identity,
        )
        if failure is not None:
            attrs.failure.CopyFrom(failure)
        return self._add_event("decision_task_failed_event_attributes", attrs)

    def _end_decision(self) -> None:
        if self._decision_timeout is not None:
            self._decision_timeout.cancel()
            self._decision_timeout = None
        self.decision = None
        self.backend.on_decision_finished(self)

    def complete_decision(
        self,
        token: dict[str, Any],
        decisions: list[decision_pb2.Decision],
        identity: str,
        binary_checksum: str,
        execution_context: bytes,
        force_create_new_decision_task: bool,
    ) -> None:
        self._check_decision_token(token)
        has_close = any(
            d.WhichOneof("attributes") in _CLOSE_DECISIONS for d in decisions
        )
        if has_close and self._buffered:
            # Events arrived while the workflow decided to close: make it decide
            # again with them, as the real server does.
            self._add_decision_failed(
                workflow_pb2.DECISION_TASK_FAILED_CAUSE_UNHANDLED_DECISION, identity
            )
            self._end_decision()
            self._flush_buffered()
            self.schedule_decision()
            return

        bad = self._validate_decisions(decisions)
        if bad is not None:
            cause, message = bad
            self._fail_decision_and_workflow(cause, message.encode(), identity)
            return

        completed = self._add_event(
            "decision_task_completed_event_attributes",
            history_pb2.DecisionTaskCompletedEventAttributes(
                scheduled_event_id=self._decision_scheduled_event_id,
                started_event_id=self.decision_started_event_id,
                identity=identity,
                binary_checksum=binary_checksum,
                execution_context=execution_context,
            ),
        )
        self.last_completed_started_event_id = self.decision_started_event_id
        for d in decisions:
            if self.closed:
                break
            self._apply_decision(d, completed.event_id, identity)
        self._end_decision()
        self._flush_buffered()
        if force_create_new_decision_task:
            self.schedule_decision()

    def fail_decision(
        self,
        token: dict[str, Any],
        cause: workflow_pb2.DecisionTaskFailedCause,
        details: bytes,
        identity: str,
    ) -> None:
        self._check_decision_token(token)
        self._fail_decision_and_workflow(cause, details, identity)

    def _fail_decision_and_workflow(
        self, cause: workflow_pb2.DecisionTaskFailedCause, details: bytes, identity: str
    ) -> None:
        """A failed decision fails the workflow, so flaky workflow code fails the test."""
        cause_name = workflow_pb2.DecisionTaskFailedCause.Name(cause)
        failed = self._add_decision_failed(
            cause, identity, Failure(reason=cause_name, details=details)
        )
        self._fail_workflow_for_decision(failed, cause_name, details)

    def _decision_timed_out(self, scheduled_event_id: int) -> None:
        self._decision_timeout = None
        if not self._has_decision(
            workflow_pb2.PENDING_DECISION_STATE_STARTED, scheduled_event_id
        ):
            return
        timed_out = self._add_event(
            "decision_task_timed_out_event_attributes",
            history_pb2.DecisionTaskTimedOutEventAttributes(
                scheduled_event_id=scheduled_event_id,
                started_event_id=self.decision_started_event_id,
                timeout_type=workflow_pb2.TIMEOUT_TYPE_START_TO_CLOSE,
                cause=workflow_pb2.DECISION_TASK_TIMED_OUT_CAUSE_TIMEOUT,
            ),
        )
        self._fail_workflow_for_decision(
            timed_out,
            "decision task timed out",
            f"Decision task did not complete within "
            f"{self.task_timeout.total_seconds()}s".encode(),
        )

    def _fail_workflow_for_decision(
        self, event: history_pb2.HistoryEvent, reason: str, details: bytes
    ) -> None:
        self._end_decision()
        self._close(
            "workflow_execution_failed_event_attributes",
            history_pb2.WorkflowExecutionFailedEventAttributes(
                failure=Failure(
                    reason=f"{DECISION_TASK_FAILURE_REASON}: {reason}", details=details
                ),
                decision_task_completed_event_id=event.event_id,
            ),
        )

    def _force_close_decision(self) -> None:
        """Close out an in-flight decision before the server closes the workflow."""
        if self.decision_started:
            self._add_decision_failed(
                workflow_pb2.DECISION_TASK_FAILED_CAUSE_FORCE_CLOSE_DECISION
            )
        if self.decision is not None:
            self._end_decision()

    def _validate_decisions(
        self, decisions: list[decision_pb2.Decision]
    ) -> tuple[workflow_pb2.DecisionTaskFailedCause, str] | None:
        timer_ids = set(self.user_timers)
        activity_ids = {a.attrs.activity_id for a in self.activities.values()}
        for d in decisions:
            kind = d.WhichOneof("attributes")
            if kind == "start_timer_decision_attributes":
                timer_id = d.start_timer_decision_attributes.timer_id
                if timer_id in timer_ids:
                    return (
                        workflow_pb2.DECISION_TASK_FAILED_CAUSE_START_TIMER_DUPLICATE_ID,
                        f"duplicate timer id: {timer_id}",
                    )
                timer_ids.add(timer_id)
            elif kind == "cancel_timer_decision_attributes":
                timer_ids.discard(d.cancel_timer_decision_attributes.timer_id)
            elif kind == "schedule_activity_task_decision_attributes":
                attrs = d.schedule_activity_task_decision_attributes
                if not attrs.activity_id or attrs.activity_id in activity_ids:
                    return (
                        workflow_pb2.DECISION_TASK_FAILED_CAUSE_SCHEDULE_ACTIVITY_DUPLICATE_ID,
                        f"duplicate or empty activity id: {attrs.activity_id!r}",
                    )
                if _activity_timeouts(attrs) is None:
                    return (
                        workflow_pb2.DECISION_TASK_FAILED_CAUSE_BAD_SCHEDULE_ACTIVITY_ATTRIBUTES,
                        "activity requires schedule_to_close_timeout, or both "
                        "schedule_to_start_timeout and start_to_close_timeout",
                    )
                activity_ids.add(attrs.activity_id)
            elif kind is None:
                return (
                    workflow_pb2.DECISION_TASK_FAILED_CAUSE_UNHANDLED_DECISION,
                    "decision has no attributes",
                )
            elif kind in (
                "acquire_semaphore_decision_attributes",
                "release_semaphore_decision_attributes",
            ):
                return (
                    workflow_pb2.DECISION_TASK_FAILED_CAUSE_UNHANDLED_DECISION,
                    f"{kind} is not supported by the test server",
                )
        return None

    def _apply_decision(
        self, d: decision_pb2.Decision, completed_id: int, identity: str
    ) -> None:
        kind = d.WhichOneof("attributes")
        attrs = getattr(d, kind)
        handler = getattr(self, "_decide_" + kind.removesuffix("_decision_attributes"))
        handler(attrs, completed_id, identity)

    # --- Activities ----------------------------------------------------

    def _decide_schedule_activity_task(
        self,
        attrs: decision_pb2.ScheduleActivityTaskDecisionAttributes,
        completed_id: int,
        identity: str,
    ) -> None:
        timeouts = _activity_timeouts(attrs)
        assert timeouts is not None  # checked in _validate_decisions
        schedule_to_close, schedule_to_start, start_to_close = timeouts
        heartbeat = duration(attrs.heartbeat_timeout)
        event_attrs = history_pb2.ActivityTaskScheduledEventAttributes(
            activity_id=attrs.activity_id,
            activity_type=attrs.activity_type,
            domain=attrs.domain,
            task_list=attrs.task_list,
            input=attrs.input,
            decision_task_completed_event_id=completed_id,
            header=attrs.header,
        )
        if not event_attrs.task_list.name:
            event_attrs.task_list.name = self.task_list
        event_attrs.schedule_to_close_timeout.FromTimedelta(schedule_to_close)
        event_attrs.schedule_to_start_timeout.FromTimedelta(schedule_to_start)
        event_attrs.start_to_close_timeout.FromTimedelta(start_to_close)
        event_attrs.heartbeat_timeout.FromTimedelta(heartbeat)
        info = workflow_pb2.PendingActivityInfo(
            activity_id=attrs.activity_id, activity_type=attrs.activity_type
        )
        now = self.backend.now()
        if attrs.HasField("retry_policy"):
            policy = event_attrs.retry_policy
            policy.CopyFrom(attrs.retry_policy)
            if duration(policy.expiration_interval) <= timedelta(0):
                policy.expiration_interval.FromTimedelta(schedule_to_close)
            info.maximum_attempts = policy.maximum_attempts
            info.expiration_time.FromDatetime(
                now + duration(policy.expiration_interval)
            )
        scheduled = self._add_event(
            "activity_task_scheduled_event_attributes", event_attrs
        )
        info.schedule_id = scheduled.event_id
        activity = PendingActivity(scheduled, info)
        self.activities[scheduled.event_id] = activity
        activity.schedule_to_close_timer = self.backend.clock.call_at(
            now + schedule_to_close,
            lambda: self._activity_timed_out(
                activity, workflow_pb2.TIMEOUT_TYPE_SCHEDULE_TO_CLOSE
            ),
        )
        self._schedule_activity_attempt(activity)

    def _schedule_activity_attempt(self, activity: PendingActivity) -> None:
        now = self.backend.now()
        self._set_activity_state(activity, ActivityState.SCHEDULED)
        activity.info.scheduled_time.FromDatetime(now)
        activity.attempt_timer = self._replace_timer(
            activity.attempt_timer,
            now + duration(activity.attrs.schedule_to_start_timeout),
            lambda: self._activity_timed_out(
                activity, workflow_pb2.TIMEOUT_TYPE_SCHEDULE_TO_START
            ),
        )

    def start_activity(
        self, activity: PendingActivity, identity: str
    ) -> PollForActivityTaskResponse:
        now = self.backend.now()
        self._set_activity_state(activity, ActivityState.STARTED)
        activity.info.last_started_time.FromDatetime(now)
        activity.info.last_worker_identity = identity
        attempt = activity.info.attempt
        activity.attempt_timer = self._replace_timer(
            activity.attempt_timer,
            now + duration(activity.attrs.start_to_close_timeout),
            lambda: self._activity_timed_out(
                activity, workflow_pb2.TIMEOUT_TYPE_START_TO_CLOSE
            ),
        )
        self._reset_heartbeat_timer(activity)
        attrs, info = activity.attrs, activity.info
        response = PollForActivityTaskResponse(
            task_token=self.task_token(
                "activity",
                scheduled_event_id=activity.scheduled.event_id,
                attempt=attempt,
            ),
            workflow_execution=self.execution(),
            activity_id=attrs.activity_id,
            activity_type=attrs.activity_type,
            input=attrs.input,
            attempt=attempt,
            workflow_type=self.info.type,
            workflow_domain=self.domain,
            header=attrs.header,
            scheduled_time=activity.scheduled.event_time,
            scheduled_time_of_this_attempt=info.scheduled_time,
            started_time=info.last_started_time,
            schedule_to_close_timeout=attrs.schedule_to_close_timeout,
            start_to_close_timeout=attrs.start_to_close_timeout,
            heartbeat_timeout=attrs.heartbeat_timeout,
        )
        copy_set_fields(response, info, "heartbeat_details")
        return response

    def _reset_heartbeat_timer(self, activity: PendingActivity) -> None:
        heartbeat = duration(activity.attrs.heartbeat_timeout)
        start_to_close = duration(activity.attrs.start_to_close_timeout)
        if not (timedelta(0) < heartbeat < start_to_close):
            return
        activity.heartbeat_timer = self._replace_timer(
            activity.heartbeat_timer,
            self.backend.now() + heartbeat,
            lambda: self._activity_timed_out(
                activity, workflow_pb2.TIMEOUT_TYPE_HEARTBEAT
            ),
        )

    def find_started_activity(
        self, scheduled_event_id: int, attempt: int
    ) -> PendingActivity:
        activity = self.activities.get(scheduled_event_id)
        if (
            activity is None
            or activity.info.attempt != attempt
            or activity.state is not ActivityState.STARTED
        ):
            raise _errors.entity_not_exists("activity task not found")
        return activity

    def find_started_activity_by_id(self, activity_id: str) -> PendingActivity:
        activity = self._activity_by_id(activity_id)
        if activity is None or activity.state is not ActivityState.STARTED:
            raise _errors.entity_not_exists("activity task not found")
        return activity

    def _activity_by_id(self, activity_id: str) -> PendingActivity | None:
        return next(
            (a for a in self.activities.values() if a.attrs.activity_id == activity_id),
            None,
        )

    def heartbeat_activity(
        self, activity: PendingActivity, details: Payload | None
    ) -> bool:
        self._set_heartbeat_details(activity, details)
        activity.info.last_heartbeat_time.FromDatetime(self.backend.now())
        self._reset_heartbeat_timer(activity)
        return activity.cancel_requested_event_id != 0

    @staticmethod
    def _set_heartbeat_details(
        activity: PendingActivity, details: Payload | None
    ) -> None:
        if details is None:
            activity.info.ClearField("heartbeat_details")
        else:
            activity.info.heartbeat_details.CopyFrom(details)

    def _set_activity_state(
        self, activity: PendingActivity, state: ActivityState
    ) -> None:
        """Every activity state change goes through here, so the backend always
        knows which activities are queued or running."""
        was_running = activity.state is ActivityState.STARTED
        activity.state = state
        if state is ActivityState.SCHEDULED:
            self.backend.on_activity_scheduled(self, activity)
        elif state is ActivityState.STARTED:
            self.backend.on_activity_started()
        elif was_running:
            self.backend.on_activity_stopped()

    def scheduled_activity(self, scheduled_event_id: int) -> PendingActivity | None:
        """The activity scheduled as ``scheduled_event_id``, if it waits to start."""
        activity = self.activities.get(scheduled_event_id)
        if activity is None or activity.state is not ActivityState.SCHEDULED:
            return None
        return activity

    def _remove_activity(self, activity: PendingActivity) -> None:
        activity.cancel_timers()
        self._set_activity_state(activity, ActivityState.CLOSED)
        self.activities.pop(activity.scheduled.event_id, None)

    def _add_activity_started_event(self, activity: PendingActivity) -> int:
        """Cadence writes ActivityTaskStarted when the activity closes."""
        attrs = history_pb2.ActivityTaskStartedEventAttributes(
            scheduled_event_id=activity.scheduled.event_id,
            identity=activity.info.last_worker_identity,
            attempt=activity.info.attempt,
        )
        copy_set_fields(attrs, activity.info, "last_failure")
        return self._add_event("activity_task_started_event_attributes", attrs).event_id

    def _close_activity(
        self,
        activity: PendingActivity,
        attr: str,
        build: Callable[[int], Message],
    ) -> None:
        """Remove the activity and record its close event.

        ``build`` gets the ActivityTaskStarted event id, or 0 if it never started.
        """
        was_started = activity.state is ActivityState.STARTED
        self._remove_activity(activity)

        def step() -> None:
            started_id = (
                self._add_activity_started_event(activity) if was_started else 0
            )
            self._add_event(attr, build(started_id))
            self.schedule_decision()

        self._maybe_buffer(step)

    def complete_activity(
        self, activity: PendingActivity, result: Payload | None, identity: str
    ) -> None:
        def build(started_id: int) -> Message:
            attrs = history_pb2.ActivityTaskCompletedEventAttributes(
                scheduled_event_id=activity.scheduled.event_id,
                started_event_id=started_id,
                identity=identity,
            )
            if result is not None:
                attrs.result.CopyFrom(result)
            return attrs

        self._close_activity(
            activity, "activity_task_completed_event_attributes", build
        )

    def fail_activity(
        self,
        activity: PendingActivity,
        failure: Failure,
        heartbeat_details: Payload | None,
        identity: str,
    ) -> None:
        if heartbeat_details is not None:
            self._set_heartbeat_details(activity, heartbeat_details)
        if self._retry_activity(activity, failure):
            return
        self._close_activity(
            activity,
            "activity_task_failed_event_attributes",
            lambda started_id: history_pb2.ActivityTaskFailedEventAttributes(
                failure=failure,
                scheduled_event_id=activity.scheduled.event_id,
                started_event_id=started_id,
                identity=identity,
            ),
        )

    def cancel_activity(
        self, activity: PendingActivity, details: Payload | None, identity: str
    ) -> None:
        def build(started_id: int) -> Message:
            attrs = history_pb2.ActivityTaskCanceledEventAttributes(
                latest_cancel_requested_event_id=activity.cancel_requested_event_id,
                scheduled_event_id=activity.scheduled.event_id,
                started_event_id=started_id,
                identity=identity,
            )
            if details is not None:
                attrs.details.CopyFrom(details)
            return attrs

        self._close_activity(activity, "activity_task_canceled_event_attributes", build)

    def _retry_activity(self, activity: PendingActivity, failure: Failure) -> bool:
        if activity.cancel_requested_event_id != 0:
            return False
        backoff = next_retry_backoff(
            optional(activity.attrs, "retry_policy"),
            activity.info.attempt,
            failure.reason,
            self.backend.now(),
            optional(activity.info, "expiration_time"),
        )
        if backoff is None:
            return False
        if activity.heartbeat_timer is not None:
            activity.heartbeat_timer.cancel()
        self._set_activity_state(activity, ActivityState.BACKOFF)
        activity.info.last_failure.CopyFrom(failure)
        activity.info.attempt += 1
        activity.attempt_timer = self._replace_timer(
            activity.attempt_timer,
            self.backend.now() + backoff,
            lambda: self._schedule_activity_attempt(activity),
        )
        return True

    def _activity_timed_out(
        self,
        activity: PendingActivity,
        timeout_type: workflow_pb2.TimeoutType,
    ) -> None:
        if timeout_type in (
            workflow_pb2.TIMEOUT_TYPE_START_TO_CLOSE,
            workflow_pb2.TIMEOUT_TYPE_HEARTBEAT,
        ):
            reason = _TIMEOUT_REASON_PREFIX + workflow_pb2.TimeoutType.Name(
                timeout_type
            )
            if self._retry_activity(activity, Failure(reason=reason)):
                return

        def build(started_id: int) -> Message:
            attrs = history_pb2.ActivityTaskTimedOutEventAttributes(
                scheduled_event_id=activity.scheduled.event_id,
                started_event_id=started_id,
                timeout_type=timeout_type,
            )
            if activity.info.HasField("heartbeat_details"):
                attrs.details.CopyFrom(activity.info.heartbeat_details)
            copy_set_fields(attrs, activity.info, "last_failure")
            return attrs

        self._close_activity(
            activity, "activity_task_timed_out_event_attributes", build
        )

    def _decide_request_cancel_activity_task(
        self,
        attrs: decision_pb2.RequestCancelActivityTaskDecisionAttributes,
        completed_id: int,
        identity: str,
    ) -> None:
        activity = self._activity_by_id(attrs.activity_id)
        if activity is None:
            self._add_event(
                "request_cancel_activity_task_failed_event_attributes",
                history_pb2.RequestCancelActivityTaskFailedEventAttributes(
                    activity_id=attrs.activity_id,
                    cause="ACTIVITY_ID_UNKNOWN",
                    decision_task_completed_event_id=completed_id,
                ),
            )
            return
        requested = self._add_event(
            "activity_task_cancel_requested_event_attributes",
            history_pb2.ActivityTaskCancelRequestedEventAttributes(
                activity_id=attrs.activity_id,
                decision_task_completed_event_id=completed_id,
            ),
        )
        activity.cancel_requested_event_id = requested.event_id
        if activity.state is not ActivityState.STARTED:
            self.cancel_activity(activity, None, identity)

    # --- Timers --------------------------------------------------------

    def _decide_start_timer(
        self,
        attrs: decision_pb2.StartTimerDecisionAttributes,
        completed_id: int,
        identity: str,
    ) -> None:
        started = self._add_event(
            "timer_started_event_attributes",
            history_pb2.TimerStartedEventAttributes(
                timer_id=attrs.timer_id,
                start_to_fire_timeout=attrs.start_to_fire_timeout,
                decision_task_completed_event_id=completed_id,
            ),
        )
        timer_id, started_event_id = attrs.timer_id, started.event_id
        timer = self.backend.clock.call_at(
            self.backend.now() + duration(attrs.start_to_fire_timeout),
            lambda: self._timer_fired(timer_id, started_event_id),
        )
        self.user_timers[timer_id] = UserTimer(started_event_id, timer)

    def _timer_fired(self, timer_id: str, started_event_id: int) -> None:
        def step() -> None:
            # The decision in flight may have canceled the timer meanwhile.
            entry = self.user_timers.get(timer_id)
            if entry is None or entry.started_event_id != started_event_id:
                return
            del self.user_timers[timer_id]
            self._add_event(
                "timer_fired_event_attributes",
                history_pb2.TimerFiredEventAttributes(
                    timer_id=timer_id, started_event_id=started_event_id
                ),
            )
            self.schedule_decision()

        self._maybe_buffer(step)

    def _decide_cancel_timer(
        self,
        attrs: decision_pb2.CancelTimerDecisionAttributes,
        completed_id: int,
        identity: str,
    ) -> None:
        entry = self.user_timers.pop(attrs.timer_id, None)
        if entry is None:
            self._add_event(
                "cancel_timer_failed_event_attributes",
                history_pb2.CancelTimerFailedEventAttributes(
                    timer_id=attrs.timer_id,
                    cause="TIMER_ID_UNKNOWN",
                    decision_task_completed_event_id=completed_id,
                    identity=identity,
                ),
            )
            return
        entry.timer.cancel()
        self._add_event(
            "timer_canceled_event_attributes",
            history_pb2.TimerCanceledEventAttributes(
                timer_id=attrs.timer_id,
                started_event_id=entry.started_event_id,
                decision_task_completed_event_id=completed_id,
                identity=identity,
            ),
        )

    # --- Markers, search attributes -----------------------------------

    def _decide_record_marker(
        self,
        attrs: decision_pb2.RecordMarkerDecisionAttributes,
        completed_id: int,
        identity: str,
    ) -> None:
        self._add_event(
            "marker_recorded_event_attributes",
            history_pb2.MarkerRecordedEventAttributes(
                marker_name=attrs.marker_name,
                details=attrs.details,
                decision_task_completed_event_id=completed_id,
                header=attrs.header,
            ),
        )

    def _decide_upsert_workflow_search_attributes(
        self,
        attrs: decision_pb2.UpsertWorkflowSearchAttributesDecisionAttributes,
        completed_id: int,
        identity: str,
    ) -> None:
        self._add_event(
            "upsert_workflow_search_attributes_event_attributes",
            history_pb2.UpsertWorkflowSearchAttributesEventAttributes(
                decision_task_completed_event_id=completed_id,
                search_attributes=attrs.search_attributes,
            ),
        )
        for key, value in attrs.search_attributes.indexed_fields.items():
            self.info.search_attributes.indexed_fields[key].CopyFrom(value)

    # --- Close decisions ----------------------------------------------

    def _decide_complete_workflow_execution(
        self,
        attrs: decision_pb2.CompleteWorkflowExecutionDecisionAttributes,
        completed_id: int,
        identity: str,
    ) -> None:
        self._close(
            "workflow_execution_completed_event_attributes",
            history_pb2.WorkflowExecutionCompletedEventAttributes(
                result=attrs.result, decision_task_completed_event_id=completed_id
            ),
        )

    def _decide_fail_workflow_execution(
        self,
        attrs: decision_pb2.FailWorkflowExecutionDecisionAttributes,
        completed_id: int,
        identity: str,
    ) -> None:
        if self._retry_workflow(attrs.failure, completed_id):
            return
        self._close(
            "workflow_execution_failed_event_attributes",
            history_pb2.WorkflowExecutionFailedEventAttributes(
                failure=attrs.failure, decision_task_completed_event_id=completed_id
            ),
        )

    def _decide_cancel_workflow_execution(
        self,
        attrs: decision_pb2.CancelWorkflowExecutionDecisionAttributes,
        completed_id: int,
        identity: str,
    ) -> None:
        self._close(
            "workflow_execution_canceled_event_attributes",
            history_pb2.WorkflowExecutionCanceledEventAttributes(
                decision_task_completed_event_id=completed_id, details=attrs.details
            ),
        )

    def _decide_continue_as_new_workflow_execution(
        self,
        attrs: decision_pb2.ContinueAsNewWorkflowExecutionDecisionAttributes,
        completed_id: int,
        identity: str,
    ) -> None:
        new = self._next_run_attrs()
        for name in ("input", "attempt", "expiration_time"):
            new.ClearField(name)
        new.identity = identity
        new.cron_schedule = attrs.cron_schedule
        new.initiator = (
            attrs.initiator or workflow_pb2.CONTINUE_AS_NEW_INITIATOR_DECIDER
        )
        if attrs.workflow_type.name:
            new.workflow_type.CopyFrom(attrs.workflow_type)
        if attrs.task_list.name:
            new.task_list.CopyFrom(attrs.task_list)
        copy_set_fields(
            new,
            attrs,
            "execution_start_to_close_timeout",
            "task_start_to_close_timeout",
            "input",
            "retry_policy",
            "memo",
            "search_attributes",
            "header",
            "last_completion_result",
        )
        if attrs.HasField("failure"):
            new.continued_failure.CopyFrom(attrs.failure)
        if duration(attrs.backoff_start_interval) > timedelta(0):
            new.first_decision_task_backoff.CopyFrom(attrs.backoff_start_interval)
        self._continue_as_new(new, completed_id)

    def _next_run_attrs(self) -> history_pb2.WorkflowExecutionStartedEventAttributes:
        """Started attributes for the run that continues this one.

        Keeps the type, task list, timeouts, input, retry policy, memo, header,
        parent and attempt. Callers override what changes.
        """
        new = history_pb2.WorkflowExecutionStartedEventAttributes()
        new.CopyFrom(self.attrs)
        for name in (
            "request_id",
            "original_execution_run_id",
            "continued_failure",
            "last_completion_result",
            "first_decision_task_backoff",
            "initiator",
        ):
            new.ClearField(name)
        new.search_attributes.CopyFrom(self.info.search_attributes)
        new.continued_execution_run_id = self.run_id
        return new

    def _continue_as_new(
        self,
        new: history_pb2.WorkflowExecutionStartedEventAttributes,
        completed_id: int,
    ) -> None:
        new_run_id = self.backend.new_run_id()
        attrs = history_pb2.WorkflowExecutionContinuedAsNewEventAttributes(
            new_execution_run_id=new_run_id,
            workflow_type=new.workflow_type,
            task_list=new.task_list,
            decision_task_completed_event_id=completed_id,
            initiator=new.initiator,
            execution_start_to_close_timeout=new.execution_start_to_close_timeout,
            task_start_to_close_timeout=new.task_start_to_close_timeout,
            backoff_start_interval=new.first_decision_task_backoff,
        )
        copy_set_fields(
            attrs,
            new,
            "input",
            "last_completion_result",
            "header",
            "memo",
            "search_attributes",
        )
        if new.HasField("continued_failure"):
            attrs.failure.CopyFrom(new.continued_failure)
        self._close(
            "workflow_execution_continued_as_new_event_attributes",
            attrs,
            notify_parent=False,
        )
        self.backend.start_run(self.domain, self.workflow_id, new_run_id, new)

    def _retry_workflow(self, failure: Failure, completed_id: int) -> bool:
        backoff = next_retry_backoff(
            optional(self.attrs, "retry_policy"),
            self.attrs.attempt,
            failure.reason,
            self.backend.now(),
            optional(self.attrs, "expiration_time"),
        )
        if backoff is None:
            return False
        new = self._next_run_attrs()
        new.initiator = workflow_pb2.CONTINUE_AS_NEW_INITIATOR_RETRY_POLICY
        new.continued_failure.CopyFrom(failure)
        new.attempt += 1
        new.first_decision_task_backoff.FromTimedelta(backoff)
        self._continue_as_new(new, completed_id)
        return True

    # --- Children and external workflows -------------------------------

    def _decide_start_child_workflow_execution(
        self,
        attrs: decision_pb2.StartChildWorkflowExecutionDecisionAttributes,
        completed_id: int,
        identity: str,
    ) -> None:
        domain = attrs.domain or self.domain
        event_attrs = history_pb2.StartChildWorkflowExecutionInitiatedEventAttributes(
            domain=domain,
            workflow_id=attrs.workflow_id,
            workflow_type=attrs.workflow_type,
            task_list=attrs.task_list,
            input=attrs.input,
            execution_start_to_close_timeout=attrs.execution_start_to_close_timeout,
            task_start_to_close_timeout=attrs.task_start_to_close_timeout,
            parent_close_policy=attrs.parent_close_policy,
            control=attrs.control,
            decision_task_completed_event_id=completed_id,
            workflow_id_reuse_policy=attrs.workflow_id_reuse_policy,
            retry_policy=attrs.retry_policy,
            cron_schedule=attrs.cron_schedule,
            header=attrs.header,
            memo=attrs.memo,
            search_attributes=attrs.search_attributes,
        )
        if not event_attrs.task_list.name:
            event_attrs.task_list.name = self.task_list
        initiated = self._add_event(
            "start_child_workflow_execution_initiated_event_attributes", event_attrs
        )
        policy = attrs.parent_close_policy or workflow_pb2.PARENT_CLOSE_POLICY_TERMINATE
        child_attrs = history_pb2.WorkflowExecutionStartedEventAttributes(
            workflow_type=attrs.workflow_type,
            task_list=event_attrs.task_list,
            execution_start_to_close_timeout=attrs.execution_start_to_close_timeout,
            task_start_to_close_timeout=(
                attrs.task_start_to_close_timeout
                if duration(attrs.task_start_to_close_timeout)
                else self.attrs.task_start_to_close_timeout
            ),
            cron_schedule=attrs.cron_schedule,
            parent_execution_info=workflow_pb2.ParentExecutionInfo(
                domain_name=self.domain,
                workflow_execution=self.execution(),
                initiated_id=initiated.event_id,
            ),
        )
        copy_set_fields(
            child_attrs,
            attrs,
            "input",
            "retry_policy",
            "memo",
            "search_attributes",
            "header",
        )

        def step() -> None:
            try:
                child = self.backend.start_workflow(
                    domain,
                    attrs.workflow_id,
                    child_attrs,
                    attrs.workflow_id_reuse_policy,
                )
            except _errors.ServiceError:
                self._add_event(
                    "start_child_workflow_execution_failed_event_attributes",
                    history_pb2.StartChildWorkflowExecutionFailedEventAttributes(
                        domain=domain,
                        workflow_id=attrs.workflow_id,
                        workflow_type=child_attrs.workflow_type,
                        cause=workflow_pb2.CHILD_WORKFLOW_EXECUTION_FAILED_CAUSE_WORKFLOW_ALREADY_RUNNING,
                        control=attrs.control,
                        initiated_event_id=initiated.event_id,
                        decision_task_completed_event_id=completed_id,
                    ),
                )
                self.schedule_decision()
                return
            started = self._add_event(
                "child_workflow_execution_started_event_attributes",
                history_pb2.ChildWorkflowExecutionStartedEventAttributes(
                    domain=domain,
                    workflow_execution=child.execution(),
                    workflow_type=child_attrs.workflow_type,
                    initiated_event_id=initiated.event_id,
                    header=attrs.header,
                ),
            )
            self.children[initiated.event_id] = PendingChild(
                info=workflow_pb2.PendingChildExecutionInfo(
                    domain=domain,
                    workflow_execution=child.execution(),
                    workflow_type_name=attrs.workflow_type.name,
                    initiated_id=initiated.event_id,
                    parent_close_policy=policy,
                ),
                started_event_id=started.event_id,
            )
            self.schedule_decision()

        self._maybe_buffer(step)

    def child_closed(
        self, initiated_event_id: int, close_event: history_pb2.HistoryEvent
    ) -> None:
        child = self.children.pop(initiated_event_id, None)
        if child is None:
            return
        kind = close_event.WhichOneof("attributes")
        close_attrs = getattr(close_event, kind)
        copied = _CHILD_CLOSE_FIELD.get(kind)
        # Every workflow close event has a Child-prefixed counterpart.
        cls = getattr(history_pb2, "Child" + close_attrs.DESCRIPTOR.name)
        attrs = cls(
            domain=child.info.domain,
            workflow_execution=child.info.workflow_execution,
            workflow_type=WorkflowType(name=child.info.workflow_type_name),
            initiated_event_id=child.info.initiated_id,
            started_event_id=child.started_event_id,
            **({copied: getattr(close_attrs, copied)} if copied else {}),
        )
        self._maybe_buffer_event("child_" + kind, attrs)

    def _decide_signal_external_workflow_execution(
        self,
        attrs: decision_pb2.SignalExternalWorkflowExecutionDecisionAttributes,
        completed_id: int,
        identity: str,
    ) -> None:
        domain = attrs.domain or self.domain
        initiated = self._add_event(
            "signal_external_workflow_execution_initiated_event_attributes",
            history_pb2.SignalExternalWorkflowExecutionInitiatedEventAttributes(
                decision_task_completed_event_id=completed_id,
                domain=domain,
                workflow_execution=attrs.workflow_execution,
                signal_name=attrs.signal_name,
                input=attrs.input,
                control=attrs.control,
                child_workflow_only=attrs.child_workflow_only,
            ),
        )

        def step() -> None:
            target = self.backend.find_run(
                domain,
                attrs.workflow_execution.workflow_id,
                attrs.workflow_execution.run_id,
            )
            if target is None or target.closed:
                cause = (
                    workflow_pb2.SIGNAL_EXTERNAL_WORKFLOW_EXECUTION_FAILED_CAUSE_UNKNOWN_EXTERNAL_WORKFLOW_EXECUTION
                    if target is None
                    else workflow_pb2.SIGNAL_EXTERNAL_WORKFLOW_EXECUTION_FAILED_CAUSE_WORKFLOW_ALREADY_COMPLETED
                )
                self._add_event(
                    "signal_external_workflow_execution_failed_event_attributes",
                    history_pb2.SignalExternalWorkflowExecutionFailedEventAttributes(
                        cause=cause,
                        decision_task_completed_event_id=completed_id,
                        domain=domain,
                        workflow_execution=attrs.workflow_execution,
                        initiated_event_id=initiated.event_id,
                        control=attrs.control,
                    ),
                )
            else:
                target.signal(
                    attrs.signal_name,
                    attrs.input if attrs.HasField("input") else None,
                    identity="",
                    request_id="",
                )
                self._add_event(
                    "external_workflow_execution_signaled_event_attributes",
                    history_pb2.ExternalWorkflowExecutionSignaledEventAttributes(
                        initiated_event_id=initiated.event_id,
                        domain=domain,
                        workflow_execution=target.execution(),
                        control=attrs.control,
                    ),
                )
            self.schedule_decision()

        self._maybe_buffer(step)

    def _decide_request_cancel_external_workflow_execution(
        self,
        attrs: decision_pb2.RequestCancelExternalWorkflowExecutionDecisionAttributes,
        completed_id: int,
        identity: str,
    ) -> None:
        domain = attrs.domain or self.domain
        initiated = self._add_event(
            "request_cancel_external_workflow_execution_initiated_event_attributes",
            history_pb2.RequestCancelExternalWorkflowExecutionInitiatedEventAttributes(
                decision_task_completed_event_id=completed_id,
                domain=domain,
                workflow_execution=attrs.workflow_execution,
                control=attrs.control,
                child_workflow_only=attrs.child_workflow_only,
            ),
        )

        def step() -> None:
            target = self.backend.find_run(
                domain,
                attrs.workflow_execution.workflow_id,
                attrs.workflow_execution.run_id,
            )
            if target is None or target.closed:
                cause = (
                    workflow_pb2.CANCEL_EXTERNAL_WORKFLOW_EXECUTION_FAILED_CAUSE_UNKNOWN_EXTERNAL_WORKFLOW_EXECUTION
                    if target is None
                    else workflow_pb2.CANCEL_EXTERNAL_WORKFLOW_EXECUTION_FAILED_CAUSE_WORKFLOW_ALREADY_COMPLETED
                )
                self._add_event(
                    "request_cancel_external_workflow_execution_failed_event_attributes",
                    history_pb2.RequestCancelExternalWorkflowExecutionFailedEventAttributes(
                        cause=cause,
                        decision_task_completed_event_id=completed_id,
                        domain=domain,
                        workflow_execution=attrs.workflow_execution,
                        initiated_event_id=initiated.event_id,
                        control=attrs.control,
                    ),
                )
            else:
                target.request_cancel(
                    identity="",
                    request_id="",
                    external=workflow_pb2.ExternalExecutionInfo(
                        workflow_execution=self.execution(),
                        initiated_id=initiated.event_id,
                    ),
                )
                self._add_event(
                    "external_workflow_execution_cancel_requested_event_attributes",
                    history_pb2.ExternalWorkflowExecutionCancelRequestedEventAttributes(
                        initiated_event_id=initiated.event_id,
                        domain=domain,
                        workflow_execution=target.execution(),
                    ),
                )
            self.schedule_decision()

        self._maybe_buffer(step)

    # ------------------------------------------------------------------
    # External requests
    # ------------------------------------------------------------------

    def signal(
        self, name: str, payload: Payload | None, identity: str, request_id: str
    ) -> None:
        if request_id:
            if request_id in self.request_ids:
                return
            self.request_ids.add(request_id)
        self._maybe_buffer_event(
            "workflow_execution_signaled_event_attributes",
            signal_attrs(name, payload, identity, request_id),
        )

    def request_cancel(
        self,
        identity: str,
        request_id: str,
        external: workflow_pb2.ExternalExecutionInfo | None = None,
    ) -> None:
        if self.cancel_requested:
            return
        self.cancel_requested = True
        self._cancel_request_id = request_id
        attrs = history_pb2.WorkflowExecutionCancelRequestedEventAttributes(
            identity=identity, request_id=request_id
        )
        if external is not None:
            attrs.external_execution_info.CopyFrom(external)

        self._maybe_buffer_event(
            "workflow_execution_cancel_requested_event_attributes", attrs
        )

    def request_cancel_by_client(self, identity: str, request_id: str) -> None:
        """RequestCancelWorkflowExecution, where a repeated request id is a no-op."""
        if self.cancel_requested:
            if request_id and request_id == self._cancel_request_id:
                return
            raise _errors.cancellation_already_requested()
        self.request_cancel(identity, request_id)

    def terminate(self, reason: str, details: Payload | None, identity: str) -> None:
        self._force_close_decision()
        attrs = history_pb2.WorkflowExecutionTerminatedEventAttributes(
            reason=reason, identity=identity
        )
        if details is not None:
            attrs.details.CopyFrom(details)
        self._close(
            "workflow_execution_terminated_event_attributes",
            attrs,
        )

    def _execution_timed_out(self) -> None:
        self._force_close_decision()
        # Cadence retries timed out workflows under their retry policy too.
        if self._retry_workflow(
            Failure(reason=_TIMEOUT_REASON_PREFIX + "START_TO_CLOSE"), 0
        ):
            return
        self._close(
            "workflow_execution_timed_out_event_attributes",
            history_pb2.WorkflowExecutionTimedOutEventAttributes(
                timeout_type=workflow_pb2.TIMEOUT_TYPE_START_TO_CLOSE
            ),
        )

    # ------------------------------------------------------------------
    # Close
    # ------------------------------------------------------------------

    def _close(
        self,
        attr: str,
        attrs: Message,
        notify_parent: bool = True,
    ) -> None:
        event = self._add_event(attr, attrs)
        self.info.close_status = _CLOSE_STATUS[attr]
        self.info.close_time.CopyFrom(event.event_time)
        for run_timer in (self._execution_timer, self._start_timer):
            if run_timer is not None:
                run_timer.cancel()
        for activity in self.activities.values():
            activity.cancel_timers()
            self._set_activity_state(activity, ActivityState.CLOSED)
        self.activities.clear()
        for user_timer in self.user_timers.values():
            user_timer.timer.cancel()
        self.user_timers.clear()
        self._buffered.clear()
        # Callers end a decision that isn't in flight before closing the run.
        assert self.decision is None or self.decision_started

        children = list(self.children.values())
        self.children.clear()
        for child in children:
            self.backend.apply_parent_close_policy(child)
        if notify_parent and self.attrs.HasField("parent_execution_info"):
            self.backend.notify_parent(self.attrs.parent_execution_info, event)
        self.backend.on_run_closed()

    # ------------------------------------------------------------------
    # Describe
    # ------------------------------------------------------------------

    def describe(self) -> DescribeWorkflowExecutionResponse:
        response = DescribeWorkflowExecutionResponse(
            execution_configuration=workflow_pb2.WorkflowExecutionConfiguration(
                task_list=TaskList(name=self.task_list),
                execution_start_to_close_timeout=self.attrs.execution_start_to_close_timeout,
                task_start_to_close_timeout=self.attrs.task_start_to_close_timeout,
            ),
            workflow_execution_info=self.info,
            pending_children=[c.info for c in self.children.values()],
        )
        response.workflow_execution_info.history_length = len(self.history)
        for activity in self.activities.values():
            pending = response.pending_activities.add()
            pending.CopyFrom(activity.info)
            pending.state = (
                workflow_pb2.PENDING_ACTIVITY_STATE_CANCEL_REQUESTED
                if activity.cancel_requested_event_id != 0
                else workflow_pb2.PENDING_ACTIVITY_STATE_STARTED
                if activity.state is ActivityState.STARTED
                else workflow_pb2.PENDING_ACTIVITY_STATE_SCHEDULED
            )
        if self.decision is not None:
            response.pending_decision.CopyFrom(self.decision)
        return response


def signal_attrs(
    name: str, payload: Payload | None, identity: str, request_id: str
) -> history_pb2.WorkflowExecutionSignaledEventAttributes:
    attrs = history_pb2.WorkflowExecutionSignaledEventAttributes(
        signal_name=name, identity=identity, request_id=request_id
    )
    if payload is not None:
        attrs.input.CopyFrom(payload)
    return attrs


def _activity_timeouts(
    attrs: decision_pb2.ScheduleActivityTaskDecisionAttributes,
) -> tuple[timedelta, timedelta, timedelta] | None:
    """Fill in missing activity timeouts the way the Cadence frontend does."""
    schedule_to_close = duration(attrs.schedule_to_close_timeout)
    schedule_to_start = duration(attrs.schedule_to_start_timeout)
    start_to_close = duration(attrs.start_to_close_timeout)
    zero = timedelta(0)
    if schedule_to_close > zero:
        if schedule_to_start <= zero:
            schedule_to_start = schedule_to_close
        if start_to_close <= zero:
            start_to_close = schedule_to_close
    elif schedule_to_start > zero and start_to_close > zero:
        schedule_to_close = schedule_to_start + start_to_close
    else:
        return None
    return schedule_to_close, schedule_to_start, start_to_close
