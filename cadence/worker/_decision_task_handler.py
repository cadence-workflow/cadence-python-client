import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import logging
from typing import Optional, Sequence

from cadence._internal.workflow.deterministic_event_loop import FatalDecisionError
from cadence._internal.workflow.history_event_iterator import iterate_history_events
from cadence._internal.workflow.statemachine.nondeterminism import NonDeterminismError
from cadence._internal.workflow.versioning import (
    VersionMismatchError,
    VersionMismatchType,
)
from cadence._internal.context import header_to_dict
from cadence._internal.workflow.memo import memo_from_proto
from cadence._internal.workflow.search_attributes import search_attributes_from_proto
from cadence.api.v1.common_pb2 import Payload
from cadence.api.v1.decision_pb2 import Decision
from cadence.api.v1.service_worker_pb2 import (
    PollForDecisionTaskResponse,
    RespondDecisionTaskCompletedRequest,
    RespondDecisionTaskFailedRequest,
    RespondQueryTaskCompletedRequest,
)
from cadence.api.v1.query_pb2 import (
    WorkflowQueryResult,
    QUERY_RESULT_TYPE_FAILED,
)
from cadence.api.v1.workflow_pb2 import DecisionTaskFailedCause
from cadence.client import Client
from cadence.metrics import (
    duration_between,
    duration_from_nanoseconds,
    MetricsEmitter,
)
from cadence.metrics.constants import (
    DECISION_EXECUTION_FAILED_COUNTER,
    DECISION_EXECUTION_LATENCY,
    DECISION_RESPONSE_FAILED_COUNTER,
    DECISION_RESPONSE_LATENCY,
    DECISION_TASK_COMPLETED_COUNTER,
    DECISION_TASK_PANIC_COUNTER,
    DECISION_TASK_VERSION_MISMATCH_COUNTER,
    NON_DETERMINISTIC_ERROR,
    TAG_DOMAIN,
    TAG_TASK_LIST,
    TAG_VERSION_MISMATCH_TYPE,
    TAG_WORKFLOW_TYPE,
    WORKFLOW_CANCELED_COUNTER,
    WORKFLOW_COMPLETED_COUNTER,
    WORKFLOW_CONTINUE_AS_NEW_COUNTER,
    WORKFLOW_END_TO_END_LATENCY,
    WORKFLOW_FAILED_COUNTER,
)
from cadence.worker._base_task_handler import BaseTaskHandler
from cadence._internal.workflow.workflow_engine import (
    WorkflowEngine,
    DecisionResult,
    _outcome_from_decision,
)
from cadence.workflow import WorkflowInfo
from cadence.worker._registry import Registry

logger = logging.getLogger(__name__)

_WORKFLOW_OUTCOME_COUNTERS = {
    "completed": WORKFLOW_COMPLETED_COUNTER,
    "failed": WORKFLOW_FAILED_COUNTER,
    "canceled": WORKFLOW_CANCELED_COUNTER,
    "continue_as_new": WORKFLOW_CONTINUE_AS_NEW_COUNTER,
}


class DecisionTaskHandler(BaseTaskHandler[PollForDecisionTaskResponse]):
    """
    Task handler for processing decision tasks.

    This handler processes decision tasks and generates decisions using workflow engines.
    Uses a thread-safe cache to hold workflow engines for concurrent decision task handling.
    """

    def __init__(
        self,
        client: Client,
        task_list: str,
        registry: Registry,
        identity: str = "unknown",
        executor: Optional[ThreadPoolExecutor] = None,
        **options,
    ):
        """
        Initialize the decision task handler.

        Args:
            client: The Cadence client instance
            task_list: The task list name
            registry: Registry containing workflow functions
            identity: The worker identity
            **options: Additional options for the handler
        """
        super().__init__(client, task_list, identity, **options)
        self._registry = registry
        self._executor = executor
        self._context_propagators = tuple(options.get("context_propagators", ()))

    async def _handle_task_implementation(
        self, task: PollForDecisionTaskResponse
    ) -> None:
        """
        Handle a decision task implementation.

        Args:
            task: The decision task to handle
        """
        # Extract workflow execution info
        workflow_execution = task.workflow_execution
        workflow_type = task.workflow_type

        if not workflow_execution or not workflow_type:
            logger.error(
                "Decision task missing workflow execution or type. Task: %r", task
            )
            raise ValueError("Missing workflow execution or type")

        workflow_id = workflow_execution.workflow_id
        run_id = workflow_execution.run_id
        workflow_type_name = workflow_type.name

        is_query_task = task.HasField("query")

        wf_tags = {
            TAG_WORKFLOW_TYPE: workflow_type_name,
            TAG_DOMAIN: self._client.domain,
            TAG_TASK_LIST: self.task_list,
        }
        emitter = self._metrics_emitter.with_tags(wf_tags)

        logger.info(
            "Received decision task for workflow",
            extra={
                "workflow_type": workflow_type_name,
                "workflow_id": workflow_id,
                "run_id": run_id,
                "started_event_id": task.started_event_id,
                "attempt": task.attempt,
                "is_query_task": is_query_task,
                "task_token": task.task_token[:16].hex() if task.task_token else None,
            },
        )

        try:
            workflow_definition = self._registry.get_workflow(workflow_type_name)
        except KeyError:
            logger.error(
                "Workflow type not found in registry",
                extra={
                    "workflow_type": workflow_type_name,
                    "workflow_id": workflow_id,
                    "run_id": run_id,
                    "error_type": "workflow_not_registered",
                },
            )
            if is_query_task:
                await self._respond_query_task_failed(
                    task, f"Workflow type '{workflow_type_name}' not found"
                )
                return
            raise KeyError(f"Workflow type '{workflow_type_name}' not found")

        # fetch full workflow history
        # TODO sticky cache
        workflow_events = [
            event async for event in iterate_history_events(task, self._client, emitter)
        ]

        if not workflow_events:
            raise ValueError(
                "Workflow history yielded no events; cannot process decision task."
            )

        if not workflow_events[0].HasField(
            "workflow_execution_started_event_attributes"
        ):
            raise ValueError(
                "Workflow history does not contain a WorkflowExecutionStarted event."
            )
        started_attrs = workflow_events[0].workflow_execution_started_event_attributes

        memo = (
            memo_from_proto(self._client.data_converter, started_attrs.memo)
            if started_attrs.HasField("memo")
            else None
        )
        search_attributes = (
            search_attributes_from_proto(started_attrs.search_attributes)
            if started_attrs.HasField("search_attributes")
            else None
        )

        workflow_info = WorkflowInfo(
            workflow_type=workflow_type_name,
            workflow_domain=self._client.domain,
            workflow_id=workflow_id,
            workflow_run_id=run_id,
            workflow_task_list=self.task_list,
            data_converter=self._client.data_converter,
            memo=memo,
            search_attributes=search_attributes,
        )

        workflow_engine = WorkflowEngine(
            info=workflow_info,
            workflow_definition=workflow_definition,
            context_propagators=self._context_propagators,
            headers=header_to_dict(started_attrs.header),
            workflow_interceptor_factory=self._client.workflow_interceptor_factory,
        )

        exec_start_ns = time.monotonic_ns()
        try:
            decision_result = await asyncio.get_running_loop().run_in_executor(
                self._executor,
                workflow_engine.process_decision,
                workflow_events,
                task.query if is_query_task else None,
            )
        except (Exception, FatalDecisionError) as e:
            if isinstance(e, VersionMismatchError):
                # Reported apart from other failures so that rolling deployments
                # do not look like workflow crashes. The decision task still
                # fails and is retried as before.
                emitter.counter(
                    DECISION_TASK_VERSION_MISMATCH_COUNTER,
                    tags={TAG_VERSION_MISMATCH_TYPE: e.mismatch_type.value},
                )
            else:
                emitter.counter(DECISION_EXECUTION_FAILED_COUNTER)
                emitter.counter(DECISION_TASK_PANIC_COUNTER)
                if isinstance(e, NonDeterminismError):
                    emitter.counter(NON_DETERMINISTIC_ERROR)
            raise
        finally:
            emitter.histogram(
                DECISION_EXECUTION_LATENCY,
                duration_from_nanoseconds(time.monotonic_ns() - exec_start_ns),
            )
        if is_query_task:
            if not decision_result.query_result:
                raise ValueError("Query result is empty")
            await self._respond_query_task_completed(task, decision_result.query_result)
        else:
            await self._respond_decision_task_completed(task, decision_result, emitter)
            self._emit_workflow_outcome_metrics(
                decision_result.decisions,
                duration_between(
                    workflow_events[0].event_time, datetime.now(timezone.utc)
                ),
                emitter,
            )

        logger.info(
            "Successfully processed decision task",
            extra={
                "workflow_type": workflow_type_name,
                "workflow_id": workflow_id,
                "run_id": run_id,
                "started_event_id": task.started_event_id,
                "is_query_task": is_query_task,
            },
        )

    async def handle_task_failure(
        self, task: PollForDecisionTaskResponse, error: BaseException
    ) -> None:
        """
        Handle decision task processing failure.

        For query tasks, responds with RespondQueryTaskCompleted with an error.
        For normal decision tasks, responds with RespondDecisionTaskFailed.

        Args:
            task: The task that failed
            error: The exception that occurred
        """
        workflow_execution = task.workflow_execution
        workflow_id = (
            workflow_execution.workflow_id if workflow_execution else "unknown"
        )
        run_id = workflow_execution.run_id if workflow_execution else "unknown"
        workflow_type = task.workflow_type.name if task.workflow_type else "unknown"

        # Logged before the query branch so query tasks report it too. The
        # workflow engine and base task handler do not log it.
        if isinstance(error, VersionMismatchError):
            # A version that is too new is expected while a rolling deployment
            # is in progress, so it is a warning. A version that is too old
            # means the code dropped support for a version still in use.
            log_level = (
                logging.WARNING
                if error.mismatch_type is VersionMismatchType.TOO_NEW
                else logging.ERROR
            )
            logger.log(
                log_level,
                "Workflow version mismatch.",
                extra={
                    "workflow_type": workflow_type,
                    "workflow_id": workflow_id,
                    "run_id": run_id,
                    "started_event_id": task.started_event_id,
                    "attempt": task.attempt,
                    "version_mismatch_type": error.mismatch_type.value,
                    "error_message": str(error),
                    "is_query_task": task.HasField("query"),
                },
            )

        # For query tasks, respond with a query failure instead of decision failure
        if task.HasField("query"):
            await self._respond_query_task_failed(task, str(error))
            return

        if not isinstance(error, VersionMismatchError):
            logger.error(
                "Decision task processing failure",
                extra={
                    "workflow_type": workflow_type,
                    "workflow_id": workflow_id,
                    "run_id": run_id,
                    "started_event_id": task.started_event_id,
                    "attempt": task.attempt,
                    "error_type": type(error).__name__,
                    "error_message": str(error),
                    "is_query_task": task.HasField("query"),
                },
                exc_info=True,
            )

        # Determine the failure cause
        # TODO revisit failure cause logic
        cause = DecisionTaskFailedCause.DECISION_TASK_FAILED_CAUSE_UNHANDLED_DECISION
        if isinstance(error, KeyError):
            cause = DecisionTaskFailedCause.DECISION_TASK_FAILED_CAUSE_WORKFLOW_WORKER_UNHANDLED_FAILURE
        elif isinstance(error, ValueError):
            cause = DecisionTaskFailedCause.DECISION_TASK_FAILED_CAUSE_BAD_SCHEDULE_ACTIVITY_ATTRIBUTES

        # TODO: Use a data converter for error details serialization
        error_message = str(error).encode("utf-8")
        details = Payload(data=error_message)

        try:
            await self._client.worker_stub.RespondDecisionTaskFailed(
                RespondDecisionTaskFailedRequest(
                    task_token=task.task_token,
                    cause=cause,
                    identity=self._identity,
                    details=details,
                )
            )
            logger.info(
                "Decision task failure response sent",
                extra={
                    "workflow_id": workflow_id,
                    "run_id": run_id,
                    "cause": cause,
                    "task_token": task.task_token[:16].hex()
                    if task.task_token
                    else None,
                },
            )
        except Exception as e:
            logger.error(
                "Error responding to decision task failure",
                extra={
                    "workflow_id": workflow_id,
                    "run_id": run_id,
                    "original_error": type(error).__name__,
                    "response_error": type(e).__name__,
                },
                exc_info=True,
            )

    def _emit_workflow_outcome_metrics(
        self,
        decisions: Sequence[Decision],
        workflow_duration: timedelta | None,
        emitter: MetricsEmitter,
    ) -> None:
        outcome = next(
            (
                outcome
                for decision in decisions
                if (outcome := _outcome_from_decision(decision))
            ),
            None,
        )
        if outcome is None:
            return

        emitter.counter(_WORKFLOW_OUTCOME_COUNTERS[outcome])
        if workflow_duration is not None and workflow_duration >= timedelta(0):
            emitter.histogram(WORKFLOW_END_TO_END_LATENCY, workflow_duration)

    async def _respond_decision_task_completed(
        self,
        task: PollForDecisionTaskResponse,
        decision_result: DecisionResult,
        emitter: Optional[MetricsEmitter] = None,
    ) -> None:
        """
        Respond to the service that the decision task has been completed.

        Args:
            task: The original decision task
            decision_result: The result containing decisions
        """
        emitter = emitter if emitter is not None else self._metrics_emitter
        resp_start_ns = time.monotonic_ns()
        try:
            should_return_new_decision_task = False  # TODO: add optimization to handle the returned decision task if this is set to True
            request = RespondDecisionTaskCompletedRequest(
                task_token=task.task_token,
                decisions=decision_result.decisions,
                identity=self._identity,
                return_new_decision_task=should_return_new_decision_task,  # TODO: add optimization to handle the returned decision task if this is set to True
            )

            await self._client.worker_stub.RespondDecisionTaskCompleted(request)
            emitter.counter(DECISION_TASK_COMPLETED_COUNTER)

            workflow_execution = task.workflow_execution
            logger.debug(
                "Decision task completion response sent",
                extra={
                    "workflow_type": task.workflow_type.name
                    if task.workflow_type
                    else "unknown",
                    "workflow_id": workflow_execution.workflow_id
                    if workflow_execution
                    else "unknown",
                    "run_id": workflow_execution.run_id
                    if workflow_execution
                    else "unknown",
                    "started_event_id": task.started_event_id,
                    "decisions_count": len(decision_result.decisions),
                    "return_new_decision_task": should_return_new_decision_task,
                    "task_token": task.task_token[:16].hex()
                    if task.task_token
                    else None,
                },
            )

        except Exception as e:
            emitter.counter(DECISION_RESPONSE_FAILED_COUNTER)
            workflow_execution = task.workflow_execution
            logger.error(
                "Error responding to decision task completion",
                extra={
                    "workflow_type": task.workflow_type.name
                    if task.workflow_type
                    else "unknown",
                    "workflow_id": workflow_execution.workflow_id
                    if workflow_execution
                    else "unknown",
                    "run_id": workflow_execution.run_id
                    if workflow_execution
                    else "unknown",
                    "started_event_id": task.started_event_id,
                    "decisions_count": len(decision_result.decisions),
                    "error_type": type(e).__name__,
                },
                exc_info=True,
            )
            raise
        finally:
            emitter.histogram(
                DECISION_RESPONSE_LATENCY,
                duration_from_nanoseconds(time.monotonic_ns() - resp_start_ns),
            )

    async def _respond_query_task_completed(
        self,
        task: PollForDecisionTaskResponse,
        result: WorkflowQueryResult,
    ) -> None:
        try:
            request = RespondQueryTaskCompletedRequest(
                task_token=task.task_token,
                result=result,
            )
            await self._client.worker_stub.RespondQueryTaskCompleted(request)

            logger.debug(
                "Query task completion response sent",
                extra={
                    "workflow_type": task.workflow_type.name
                    if task.workflow_type
                    else "unknown",
                    "query_type": task.query.query_type
                    if task.HasField("query")
                    else "unknown",
                    "result_type": result.result_type,
                },
            )
        except Exception as e:
            logger.error(
                "Error responding to query task completion",
                extra={
                    "workflow_type": task.workflow_type.name
                    if task.workflow_type
                    else "unknown",
                    "error_type": type(e).__name__,
                },
                exc_info=True,
            )
            raise

    async def _respond_query_task_failed(
        self, task: PollForDecisionTaskResponse, error_message: str
    ) -> None:
        """Respond to a legacy query task with a failure."""
        try:
            result = WorkflowQueryResult(
                result_type=QUERY_RESULT_TYPE_FAILED,
                error_message=error_message,
            )
            request = RespondQueryTaskCompletedRequest(
                task_token=task.task_token,
                result=result,
            )
            await self._client.worker_stub.RespondQueryTaskCompleted(request)
        except Exception as e:
            logger.error(
                "Error responding to query task failure",
                extra={"error_type": type(e).__name__},
                exc_info=True,
            )
            raise
