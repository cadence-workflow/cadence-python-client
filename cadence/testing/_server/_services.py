"""gRPC servicers backed by the in-memory store.

RPCs not overridden here keep the generated behavior: ``UNIMPLEMENTED``. Methods
report failures by raising ``ServiceError``; ``InMemoryServer`` turns that into
the gRPC status.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from cadence.api.v1 import (
    service_domain_pb2 as domain_api,
    service_domain_pb2_grpc,
    service_worker_pb2 as worker_api,
    service_worker_pb2_grpc,
    service_workflow_pb2 as workflow_api,
    service_workflow_pb2_grpc,
)
from cadence.api.v1.common_pb2 import WorkflowExecution
from cadence.api.v1.history_pb2 import (
    EVENT_FILTER_TYPE_CLOSE_EVENT,
    History,
    WorkflowExecutionStartedEventAttributes,
)
from cadence.api.v1.query_pb2 import (
    QUERY_REJECT_CONDITION_NOT_COMPLETED_CLEANLY,
    QUERY_REJECT_CONDITION_NOT_OPEN,
    QUERY_RESULT_TYPE_ANSWERED,
    QueryRejected,
)
from cadence.api.v1.workflow_pb2 import WORKFLOW_EXECUTION_CLOSE_STATUS_COMPLETED
from cadence.testing._server import _errors
from cadence.testing._server._backend import Backend
from cadence.testing._server._execution import (
    Execution,
    PendingActivity,
    signal_attrs,
)
from cadence.testing._server._util import copy_set_fields, decode_token, optional

_DEFAULT_LONG_POLL_SECONDS = 60.0
# Long polls return this long before the caller's deadline, like the frontend.
_LONG_POLL_MARGIN_SECONDS = 1.0
_DEFAULT_PAGE_SIZE = 1000


def _long_poll_timeout(context: Any) -> float:
    remaining: float | None = context.time_remaining()
    if remaining is None:
        remaining = _DEFAULT_LONG_POLL_SECONDS
    return max(0.0, remaining - _LONG_POLL_MARGIN_SECONDS)


def _started_attrs(
    request: workflow_api.StartWorkflowExecutionRequest, now: datetime
) -> WorkflowExecutionStartedEventAttributes:
    if not request.workflow_id:
        raise _errors.bad_request("workflow_id is not set")
    if not request.workflow_type.name:
        raise _errors.bad_request("workflow_type is not set")
    if not request.task_list.name:
        raise _errors.bad_request("task_list is not set")
    execution_timeout = request.execution_start_to_close_timeout.ToTimedelta()
    if execution_timeout <= timedelta(0):
        raise _errors.bad_request("execution_start_to_close_timeout must be positive")
    task_timeout = request.task_start_to_close_timeout.ToTimedelta()
    if task_timeout <= timedelta(0):
        raise _errors.bad_request("task_start_to_close_timeout must be positive")
    if request.cron_schedule:
        raise _errors.unimplemented("cron schedules are not supported by TestServer")
    # Jitter is ignored so runs stay deterministic.
    backoff = request.delay_start.ToTimedelta()
    if request.HasField("first_run_at"):
        first_run_at = request.first_run_at.ToDatetime(tzinfo=timezone.utc)
        backoff = max(backoff, first_run_at - now)
    attrs = WorkflowExecutionStartedEventAttributes(
        workflow_type=request.workflow_type,
        task_list=request.task_list,
        execution_start_to_close_timeout=request.execution_start_to_close_timeout,
        task_start_to_close_timeout=request.task_start_to_close_timeout,
        identity=request.identity,
        request_id=request.request_id,
    )
    copy_set_fields(
        attrs, request, "input", "retry_policy", "memo", "search_attributes", "header"
    )
    if backoff > timedelta(0):
        attrs.first_decision_task_backoff.FromTimedelta(backoff)
    return attrs


def _get_run(backend: Backend, domain: str, execution: WorkflowExecution) -> Execution:
    return backend.get_run(domain, execution.workflow_id, execution.run_id)


def _token(task_token: bytes, kind: str) -> dict[str, Any]:
    token = decode_token(task_token)
    if token.get("kind") != kind:
        raise _errors.bad_request(f"not a {kind} task token")
    return token


class WorkflowService(service_workflow_pb2_grpc.WorkflowAPIServicer):
    def __init__(self, backend: Backend) -> None:
        self._backend = backend

    def _open_run(self, domain: str, execution: WorkflowExecution) -> Execution:
        ex = _get_run(self._backend, domain, execution)
        if ex.closed:
            raise _errors.already_completed()
        return ex

    async def StartWorkflowExecution(
        self, request: workflow_api.StartWorkflowExecutionRequest, context: Any
    ) -> workflow_api.StartWorkflowExecutionResponse:
        ex = self._backend.start_workflow(
            request.domain,
            request.workflow_id,
            _started_attrs(request, self._backend.now()),
            request.workflow_id_reuse_policy,
        )
        return workflow_api.StartWorkflowExecutionResponse(run_id=ex.run_id)

    async def SignalWithStartWorkflowExecution(
        self,
        request: workflow_api.SignalWithStartWorkflowExecutionRequest,
        context: Any,
    ) -> workflow_api.SignalWithStartWorkflowExecutionResponse:
        start = request.start_request
        attrs = _started_attrs(start, self._backend.now())
        signal_input = optional(request, "signal_input")
        current = self._backend.find_run(start.domain, start.workflow_id)
        if current is not None and not current.closed:
            current.signal(
                request.signal_name, signal_input, start.identity, start.request_id
            )
            return workflow_api.SignalWithStartWorkflowExecutionResponse(
                run_id=current.run_id
            )
        ex = self._backend.start_workflow(
            start.domain,
            start.workflow_id,
            attrs,
            start.workflow_id_reuse_policy,
            signal=signal_attrs(
                request.signal_name, signal_input, start.identity, start.request_id
            ),
        )
        return workflow_api.SignalWithStartWorkflowExecutionResponse(run_id=ex.run_id)

    async def SignalWorkflowExecution(
        self, request: workflow_api.SignalWorkflowExecutionRequest, context: Any
    ) -> workflow_api.SignalWorkflowExecutionResponse:
        ex = self._open_run(request.domain, request.workflow_execution)
        ex.signal(
            request.signal_name,
            optional(request, "signal_input"),
            request.identity,
            request.request_id,
        )
        return workflow_api.SignalWorkflowExecutionResponse()

    async def RequestCancelWorkflowExecution(
        self, request: workflow_api.RequestCancelWorkflowExecutionRequest, context: Any
    ) -> workflow_api.RequestCancelWorkflowExecutionResponse:
        ex = self._open_run(request.domain, request.workflow_execution)
        ex.request_cancel_by_client(request.identity, request.request_id)
        return workflow_api.RequestCancelWorkflowExecutionResponse()

    async def TerminateWorkflowExecution(
        self, request: workflow_api.TerminateWorkflowExecutionRequest, context: Any
    ) -> workflow_api.TerminateWorkflowExecutionResponse:
        ex = self._open_run(request.domain, request.workflow_execution)
        ex.terminate(request.reason, optional(request, "details"), request.identity)
        return workflow_api.TerminateWorkflowExecutionResponse()

    async def DescribeWorkflowExecution(
        self, request: workflow_api.DescribeWorkflowExecutionRequest, context: Any
    ) -> workflow_api.DescribeWorkflowExecutionResponse:
        ex = _get_run(self._backend, request.domain, request.workflow_execution)
        return ex.describe()

    async def QueryWorkflow(
        self, request: workflow_api.QueryWorkflowRequest, context: Any
    ) -> workflow_api.QueryWorkflowResponse:
        ex = _get_run(self._backend, request.domain, request.workflow_execution)
        if ex.closed and (
            request.query_reject_condition == QUERY_REJECT_CONDITION_NOT_OPEN
            or (
                request.query_reject_condition
                == QUERY_REJECT_CONDITION_NOT_COMPLETED_CLEANLY
                and ex.info.close_status != WORKFLOW_EXECUTION_CLOSE_STATUS_COMPLETED
            )
        ):
            return workflow_api.QueryWorkflowResponse(
                query_rejected=QueryRejected(close_status=ex.info.close_status)
            )
        result = await self._backend.query(ex, request.query)
        if result.result_type != QUERY_RESULT_TYPE_ANSWERED:
            raise _errors.query_failed(result.error_message)
        return workflow_api.QueryWorkflowResponse(query_result=result.answer)

    async def GetWorkflowExecutionHistory(
        self, request: workflow_api.GetWorkflowExecutionHistoryRequest, context: Any
    ) -> workflow_api.GetWorkflowExecutionHistoryResponse:
        ex = _get_run(self._backend, request.domain, request.workflow_execution)
        if request.history_event_filter_type == EVENT_FILTER_TYPE_CLOSE_EVENT:
            if request.wait_for_new_event:
                await self._backend.wait_for_close(ex)
            # The close event is always the last one.
            events = ex.history[-1:] if ex.closed else []
            return workflow_api.GetWorkflowExecutionHistoryResponse(
                history=History(events=events)
            )

        first_event_id = 1
        if request.next_page_token:
            try:
                first_event_id = int(request.next_page_token)
            except ValueError:
                first_event_id = 0
            if first_event_id < 1:
                raise _errors.bad_request("invalid next_page_token")
        if request.wait_for_new_event:
            while len(ex.history) < first_event_id and not ex.closed:
                await ex.wait_for_history_change()
        page_size = request.page_size or _DEFAULT_PAGE_SIZE
        events = ex.history[first_event_id - 1 : first_event_id - 1 + page_size]
        next_event_id = first_event_id + len(events)
        has_more = next_event_id <= len(ex.history) or (
            request.wait_for_new_event and not ex.closed
        )
        return workflow_api.GetWorkflowExecutionHistoryResponse(
            history=History(events=events),
            next_page_token=str(next_event_id).encode() if has_more else b"",
        )


class WorkerService(service_worker_pb2_grpc.WorkerAPIServicer):
    def __init__(self, backend: Backend) -> None:
        self._backend = backend

    def _token_run(self, token: dict[str, Any]) -> Execution:
        return self._backend.get_run(
            token.get("domain", ""),
            token.get("workflow_id", ""),
            token.get("run_id", ""),
        )

    def _activity(self, task_token: bytes) -> tuple[Execution, PendingActivity]:
        token = _token(task_token, "activity")
        ex = self._token_run(token)
        activity = ex.find_started_activity(
            token.get("scheduled_event_id", -1), token.get("attempt", -1)
        )
        return ex, activity

    def _activity_by_id(
        self, domain: str, execution: WorkflowExecution, activity_id: str
    ) -> tuple[Execution, PendingActivity]:
        ex = _get_run(self._backend, domain, execution)
        return ex, ex.find_started_activity_by_id(activity_id)

    async def PollForDecisionTask(
        self, request: worker_api.PollForDecisionTaskRequest, context: Any
    ) -> worker_api.PollForDecisionTaskResponse:
        return await self._backend.poll_decision(
            request.domain,
            request.task_list.name,
            request.identity,
            _long_poll_timeout(context),
        )

    async def RespondDecisionTaskCompleted(
        self, request: worker_api.RespondDecisionTaskCompletedRequest, context: Any
    ) -> worker_api.RespondDecisionTaskCompletedResponse:
        token = _token(request.task_token, "decision")
        self._token_run(token).complete_decision(
            token,
            list(request.decisions),
            request.identity,
            request.binary_checksum,
            request.execution_context,
            request.force_create_new_decision_task,
        )
        return worker_api.RespondDecisionTaskCompletedResponse()

    async def RespondDecisionTaskFailed(
        self, request: worker_api.RespondDecisionTaskFailedRequest, context: Any
    ) -> worker_api.RespondDecisionTaskFailedResponse:
        token = _token(request.task_token, "decision")
        self._token_run(token).fail_decision(
            token, request.cause, request.details.data, request.identity
        )
        return worker_api.RespondDecisionTaskFailedResponse()

    async def RespondQueryTaskCompleted(
        self, request: worker_api.RespondQueryTaskCompletedRequest, context: Any
    ) -> worker_api.RespondQueryTaskCompletedResponse:
        token = _token(request.task_token, "query")
        self._backend.complete_query(token.get("query_id", -1), request.result)
        return worker_api.RespondQueryTaskCompletedResponse()

    async def ResetStickyTaskList(
        self, request: worker_api.ResetStickyTaskListRequest, context: Any
    ) -> worker_api.ResetStickyTaskListResponse:
        return worker_api.ResetStickyTaskListResponse()

    async def PollForActivityTask(
        self, request: worker_api.PollForActivityTaskRequest, context: Any
    ) -> worker_api.PollForActivityTaskResponse:
        return await self._backend.poll_activity(
            request.domain,
            request.task_list.name,
            request.identity,
            _long_poll_timeout(context),
        )

    async def RespondActivityTaskCompleted(
        self, request: worker_api.RespondActivityTaskCompletedRequest, context: Any
    ) -> worker_api.RespondActivityTaskCompletedResponse:
        ex, activity = self._activity(request.task_token)
        ex.complete_activity(activity, optional(request, "result"), request.identity)
        return worker_api.RespondActivityTaskCompletedResponse()

    async def RespondActivityTaskCompletedByID(
        self, request: worker_api.RespondActivityTaskCompletedByIDRequest, context: Any
    ) -> worker_api.RespondActivityTaskCompletedByIDResponse:
        ex, activity = self._activity_by_id(
            request.domain, request.workflow_execution, request.activity_id
        )
        ex.complete_activity(activity, optional(request, "result"), request.identity)
        return worker_api.RespondActivityTaskCompletedByIDResponse()

    async def RespondActivityTaskFailed(
        self, request: worker_api.RespondActivityTaskFailedRequest, context: Any
    ) -> worker_api.RespondActivityTaskFailedResponse:
        ex, activity = self._activity(request.task_token)
        ex.fail_activity(
            activity,
            request.failure,
            optional(request, "heartbeat_details"),
            request.identity,
        )
        return worker_api.RespondActivityTaskFailedResponse()

    async def RespondActivityTaskFailedByID(
        self, request: worker_api.RespondActivityTaskFailedByIDRequest, context: Any
    ) -> worker_api.RespondActivityTaskFailedByIDResponse:
        ex, activity = self._activity_by_id(
            request.domain, request.workflow_execution, request.activity_id
        )
        ex.fail_activity(
            activity,
            request.failure,
            optional(request, "heartbeat_details"),
            request.identity,
        )
        return worker_api.RespondActivityTaskFailedByIDResponse()

    async def RespondActivityTaskCanceled(
        self, request: worker_api.RespondActivityTaskCanceledRequest, context: Any
    ) -> worker_api.RespondActivityTaskCanceledResponse:
        ex, activity = self._activity(request.task_token)
        ex.cancel_activity(activity, optional(request, "details"), request.identity)
        return worker_api.RespondActivityTaskCanceledResponse()

    async def RespondActivityTaskCanceledByID(
        self, request: worker_api.RespondActivityTaskCanceledByIDRequest, context: Any
    ) -> worker_api.RespondActivityTaskCanceledByIDResponse:
        ex, activity = self._activity_by_id(
            request.domain, request.workflow_execution, request.activity_id
        )
        ex.cancel_activity(activity, optional(request, "details"), request.identity)
        return worker_api.RespondActivityTaskCanceledByIDResponse()

    async def RecordActivityTaskHeartbeat(
        self, request: worker_api.RecordActivityTaskHeartbeatRequest, context: Any
    ) -> worker_api.RecordActivityTaskHeartbeatResponse:
        ex, activity = self._activity(request.task_token)
        cancel_requested = ex.heartbeat_activity(activity, optional(request, "details"))
        return worker_api.RecordActivityTaskHeartbeatResponse(
            cancel_requested=cancel_requested
        )

    async def RecordActivityTaskHeartbeatByID(
        self, request: worker_api.RecordActivityTaskHeartbeatByIDRequest, context: Any
    ) -> worker_api.RecordActivityTaskHeartbeatByIDResponse:
        ex, activity = self._activity_by_id(
            request.domain, request.workflow_execution, request.activity_id
        )
        cancel_requested = ex.heartbeat_activity(activity, optional(request, "details"))
        return worker_api.RecordActivityTaskHeartbeatByIDResponse(
            cancel_requested=cancel_requested
        )


class DomainService(service_domain_pb2_grpc.DomainAPIServicer):
    def __init__(self, backend: Backend) -> None:
        self._backend = backend

    async def RegisterDomain(
        self, request: domain_api.RegisterDomainRequest, context: Any
    ) -> domain_api.RegisterDomainResponse:
        self._backend.register_domain(
            request.name, request.description, request.owner_email
        )
        return domain_api.RegisterDomainResponse()

    async def DescribeDomain(
        self, request: domain_api.DescribeDomainRequest, context: Any
    ) -> domain_api.DescribeDomainResponse:
        if not request.name:
            raise _errors.unimplemented("DescribeDomain requires a name")
        return domain_api.DescribeDomainResponse(
            domain=self._backend.describe_domain(request.name)
        )
