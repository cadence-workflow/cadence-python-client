"""A single workflow run: history, decisions, timers.

Every mutation happens synchronously on the event loop, so no locking is needed.
Events that arrive while a decision task is in flight are buffered and appended
after the decision completes, as the Cadence history service does. That keeps a
``DecisionTaskStarted`` event always followed by its completion in the history.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from google.protobuf.message import Message

from cadence.api.v1 import decision_pb2, history_pb2, workflow_pb2
from cadence.api.v1.common_pb2 import Failure, Payload, WorkflowExecution
from cadence.api.v1.service_worker_pb2 import PollForDecisionTaskResponse
from cadence.api.v1.service_workflow_pb2 import DescribeWorkflowExecutionResponse
from cadence.api.v1.tasklist_pb2 import TaskList
from cadence.testing._server import _errors
from cadence.testing._server._clock import VirtualTimer
from cadence.testing._server._util import (
    copy_set_fields,
    duration,
    encode_token,
)

if TYPE_CHECKING:
    from cadence.testing._server._backend import Backend

# Prefix of the failure reason when the server fails a workflow because its
# decision task failed or timed out.
DECISION_TASK_FAILURE_REASON = "cadenceInternal:DecisionTaskFailed"

# The close status each workflow close event stands for.
_CLOSE_STATUS = {
    "workflow_execution_completed_event_attributes": workflow_pb2.WORKFLOW_EXECUTION_CLOSE_STATUS_COMPLETED,
    "workflow_execution_failed_event_attributes": workflow_pb2.WORKFLOW_EXECUTION_CLOSE_STATUS_FAILED,
    "workflow_execution_canceled_event_attributes": workflow_pb2.WORKFLOW_EXECUTION_CLOSE_STATUS_CANCELED,
    "workflow_execution_terminated_event_attributes": workflow_pb2.WORKFLOW_EXECUTION_CLOSE_STATUS_TERMINATED,
    "workflow_execution_continued_as_new_event_attributes": workflow_pb2.WORKFLOW_EXECUTION_CLOSE_STATUS_CONTINUED_AS_NEW,
    "workflow_execution_timed_out_event_attributes": workflow_pb2.WORKFLOW_EXECUTION_CLOSE_STATUS_TIMED_OUT,
}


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

        self.user_timers: dict[str, UserTimer] = {}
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

    def request_cancel(self, identity: str, request_id: str) -> None:
        if self.cancel_requested:
            return
        self.cancel_requested = True
        self._cancel_request_id = request_id
        attrs = history_pb2.WorkflowExecutionCancelRequestedEventAttributes(
            identity=identity, request_id=request_id
        )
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
        self._close(
            "workflow_execution_timed_out_event_attributes",
            history_pb2.WorkflowExecutionTimedOutEventAttributes(
                timeout_type=workflow_pb2.TIMEOUT_TYPE_START_TO_CLOSE
            ),
        )

    # ------------------------------------------------------------------
    # Close
    # ------------------------------------------------------------------

    def _close(self, attr: str, attrs: Message) -> None:
        event = self._add_event(attr, attrs)
        self.info.close_status = _CLOSE_STATUS[attr]
        self.info.close_time.CopyFrom(event.event_time)
        for run_timer in (self._execution_timer, self._start_timer):
            if run_timer is not None:
                run_timer.cancel()
        for user_timer in self.user_timers.values():
            user_timer.timer.cancel()
        self.user_timers.clear()
        self._buffered.clear()
        # Callers end a decision that isn't in flight before closing the run.
        assert self.decision is None or self.decision_started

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
        )
        response.workflow_execution_info.history_length = len(self.history)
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
