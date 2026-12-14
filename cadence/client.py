import os
import socket
import uuid
from collections.abc import AsyncGenerator
from datetime import datetime, timedelta
from collections.abc import Callable
from typing import Sequence, TypedDict, Unpack, Any, cast, Union

from grpc import ChannelCredentials, Compression

from cadence._internal.rpc.error import CadenceErrorInterceptor
from cadence._internal.rpc.metrics import MetricsInterceptor
from cadence._internal.rpc.retry import RetryInterceptor
from cadence._internal.rpc.yarpc import YarpcMetadataInterceptor
from cadence._internal.workflow.active_cluster_selection_policy import (
    active_cluster_selection_policy_to_proto,
)
from cadence._internal.workflow.memo import memo_to_proto
from cadence._internal.workflow.retry_policy import retry_policy_to_proto
from cadence._internal.context import set_header, validate_propagators
from cadence.api.v1 import schedule_pb2
from cadence.api.v1.common_pb2 import (
    Memo,
    SearchAttributes,
    WorkflowType,
    WorkflowExecution,
)
from cadence.api.v1.service_domain_pb2_grpc import DomainAPIStub
from cadence.api.v1.service_schedule_pb2 import (
    BackfillScheduleRequest,
    CreateScheduleRequest,
    CreateScheduleResponse,
    DeleteScheduleRequest,
    DescribeScheduleRequest,
    DescribeScheduleResponse,
    ListSchedulesRequest,
    ListSchedulesResponse,
    PauseScheduleRequest,
    UnpauseScheduleRequest,
    UpdateScheduleRequest,
)
from cadence.api.v1.service_schedule_pb2_grpc import ScheduleAPIStub
from cadence.api.v1.service_visibility_pb2_grpc import VisibilityAPIStub
from cadence.api.v1.service_worker_pb2_grpc import WorkerAPIStub
import grpc.aio
from grpc.aio import Channel, ClientInterceptor
from cadence.api.v1.service_workflow_pb2_grpc import WorkflowAPIStub
from cadence.api.v1.query_pb2 import (
    QueryRejectCondition,
    QueryConsistencyLevel,
    WorkflowQuery,
)
from cadence.api.v1.service_workflow_pb2 import (
    FeatureFlags as FeatureFlagsProto,
    RequestCancelWorkflowExecutionRequest,
    QueryWorkflowRequest,
    QueryWorkflowResponse,
    SignalWorkflowExecutionRequest,
    StartWorkflowExecutionRequest,
    StartWorkflowExecutionResponse,
    SignalWithStartWorkflowExecutionRequest,
    SignalWithStartWorkflowExecutionResponse,
)
from cadence.error import QueryFailedError
from cadence.api.v1 import workflow_pb2
from cadence.api.v1.tasklist_pb2 import TaskList
from cadence.data_converter import DataConverter, DefaultDataConverter
from cadence.context import ContextPropagator
from cadence.metrics import MetricsEmitter, NoOpMetricsEmitter
from cadence.metrics.constants import (
    TAG_DOMAIN,
    TAG_TASK_LIST,
    TAG_WORKFLOW_TYPE,
    WORKFLOW_SIGNAL_WITH_START_COUNTER,
    WORKFLOW_START_COUNTER,
)
from cadence.workflow import (
    ActiveClusterSelectionPolicy,
    RetryPolicy,
    WorkflowContext,
    WorkflowDefinition,
    WorkflowInterceptorFactory,
)


_DEFAULT_DECISION_TASK_TIMEOUT_SECONDS = 10


class StartWorkflowOptions(TypedDict, total=False):
    """Options for starting a workflow execution."""

    task_list: str
    execution_start_to_close_timeout: timedelta
    workflow_id: str
    task_start_to_close_timeout: timedelta
    cron_schedule: str
    delay_start: timedelta
    jitter_start: timedelta
    cron_overlap_policy: workflow_pb2.CronOverlapPolicy
    first_run_at: datetime
    workflow_id_reuse_policy: workflow_pb2.WorkflowIdReusePolicy
    retry_policy: RetryPolicy
    active_cluster_selection_policy: ActiveClusterSelectionPolicy
    memo: dict[str, Any]


def _validate_and_apply_defaults(
    options: StartWorkflowOptions,
    default_workflow_id_reuse_policy: workflow_pb2.WorkflowIdReusePolicy = workflow_pb2.WORKFLOW_ID_REUSE_POLICY_ALLOW_DUPLICATE_FAILED_ONLY,
) -> StartWorkflowOptions:
    """Validate required fields and apply defaults to StartWorkflowOptions.

    ``default_workflow_id_reuse_policy`` defaults to the value used by
    ``start_workflow``. ``signal_with_start_workflow`` passes
    ``ALLOW_DUPLICATE`` for Go parity.
    """
    if not options.get("task_list"):
        raise ValueError("task_list is required")

    execution_timeout = options.get("execution_start_to_close_timeout")
    if not execution_timeout:
        raise ValueError("execution_start_to_close_timeout is required")
    if execution_timeout <= timedelta(0):
        raise ValueError("execution_start_to_close_timeout must be greater than 0")

    # Apply default for task_start_to_close_timeout if not provided (matching Go/Java clients)
    task_timeout = options.get("task_start_to_close_timeout")
    if task_timeout is None:
        options["task_start_to_close_timeout"] = timedelta(
            seconds=_DEFAULT_DECISION_TASK_TIMEOUT_SECONDS
        )
    elif task_timeout <= timedelta(0):
        raise ValueError("task_start_to_close_timeout must be greater than 0")

    # Validate delay_start (must be non-negative)
    delay_start = options.get("delay_start")
    if delay_start is not None and delay_start < timedelta(0):
        raise ValueError("delay_start cannot be negative")

    # Validate jitter_start (must be non-negative)
    jitter_start = options.get("jitter_start")
    if jitter_start is not None and jitter_start < timedelta(0):
        raise ValueError("jitter_start cannot be negative")

    if options.get("workflow_id_reuse_policy") is None:
        options["workflow_id_reuse_policy"] = default_workflow_id_reuse_policy
    elif (
        options["workflow_id_reuse_policy"]
        == workflow_pb2.WORKFLOW_ID_REUSE_POLICY_INVALID
    ):
        raise ValueError(
            "workflow_id_reuse_policy cannot be WORKFLOW_ID_REUSE_POLICY_INVALID"
        )

    # Validate first_run_at (must be timezone-aware and not before Unix epoch)
    first_run_at = options.get("first_run_at")
    if first_run_at is not None:
        # Require timezone-aware datetime to prevent ambiguity
        if first_run_at.tzinfo is None:
            raise ValueError(
                "first_run_at must be timezone-aware. "
                "Use datetime.now(timezone.utc) or datetime(..., tzinfo=timezone.utc)"
            )
        # Validate timestamp is not before Unix epoch
        if first_run_at.timestamp() < 0:
            raise ValueError(
                "first_run_at cannot be before Unix epoch (January 1, 1970 UTC)"
            )

    return options


class FeatureFlags(TypedDict, total=False):
    """Server behaviors the client opts in to. Every flag is off unless set.

    With autoforwarding_enabled, a frontend in a passive cluster forwards the
    request to the domain's active cluster instead of returning
    DomainNotActiveError. Task polling is not forwarded, so active-active
    domains still need workers in every active cluster.
    """

    workflow_execution_already_completed_error_enabled: bool
    autoforwarding_enabled: bool


class ClientOptions(TypedDict, total=False):
    domain: str
    target: str
    data_converter: DataConverter
    identity: str
    service_name: str
    caller_name: str
    channel_arguments: dict[str, Any]
    credentials: ChannelCredentials | None
    compression: Compression
    metrics_emitter: MetricsEmitter
    interceptors: list[ClientInterceptor]
    context_propagators: Sequence[ContextPropagator]
    workflow_interceptor_factory: WorkflowInterceptorFactory
    feature_flags: FeatureFlags


def _identity(ctx: WorkflowContext) -> WorkflowContext:
    return ctx


_DEFAULT_OPTIONS: ClientOptions = {
    "data_converter": DefaultDataConverter(),
    "identity": f"{os.getpid()}@{socket.gethostname()}",
    "service_name": "cadence-frontend",
    "caller_name": "cadence-client",
    "channel_arguments": {},
    "credentials": None,
    "compression": Compression.NoCompression,
    "metrics_emitter": NoOpMetricsEmitter(),
    "interceptors": [],
    "context_propagators": (),
    "workflow_interceptor_factory": _identity,
    "feature_flags": {},
}


class Client:
    def __init__(self, **kwargs: Unpack[ClientOptions]) -> None:
        options = _validate_and_copy_defaults(ClientOptions(**kwargs))
        self._init(options, _create_channel(options))

    def _init(self, options: ClientOptions, channel: Channel) -> None:
        self._options = options
        self._channel = channel
        self._worker_stub = WorkerAPIStub(self._channel)
        self._domain_stub = DomainAPIStub(self._channel)
        self._workflow_stub = WorkflowAPIStub(self._channel)
        self._schedule_stub = ScheduleAPIStub(self._channel)
        self._visibility_stub = VisibilityAPIStub(self._channel)

    @property
    def data_converter(self) -> DataConverter:
        return self._options["data_converter"]

    @property
    def domain(self) -> str:
        return self._options["domain"]

    @property
    def identity(self) -> str:
        return self._options["identity"]

    @property
    def domain_stub(self) -> DomainAPIStub:
        return self._domain_stub

    @property
    def worker_stub(self) -> WorkerAPIStub:
        return self._worker_stub

    @property
    def workflow_stub(self) -> WorkflowAPIStub:
        return self._workflow_stub

    @property
    def schedule_stub(self) -> ScheduleAPIStub:
        return self._schedule_stub

    @property
    def visibility_stub(self) -> VisibilityAPIStub:
        return self._visibility_stub

    @property
    def metrics_emitter(self) -> MetricsEmitter:
        return self._options["metrics_emitter"]

    @property
    def context_propagators(self) -> tuple[ContextPropagator, ...]:
        return tuple(self._options["context_propagators"])

    @property
    def workflow_interceptor_factory(self) -> WorkflowInterceptorFactory:
        return self._options["workflow_interceptor_factory"]

    async def ready(self) -> None:
        await self._channel.channel_ready()

    async def close(self) -> None:
        await self._channel.close(None)

    async def __aenter__(self) -> "Client":
        await self.ready()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        await self.close()

    def _build_start_workflow_request(
        self,
        workflow: Union[str, WorkflowDefinition],
        args: tuple[Any, ...],
        options: StartWorkflowOptions,
    ) -> StartWorkflowExecutionRequest:
        """Build a StartWorkflowExecutionRequest from parameters."""
        # Generate workflow ID if not provided
        workflow_id = options.get("workflow_id") or str(uuid.uuid4())

        # Determine workflow type name
        if isinstance(workflow, str):
            workflow_type_name = workflow
        else:
            # For WorkflowDefinition, use the name property
            workflow_type_name = workflow.name

        # Encode input arguments
        input_payload = None
        if args:
            try:
                input_payload = self.data_converter.to_data(list(args))
            except Exception as e:
                raise ValueError(f"Failed to encode workflow arguments: {e}")

        # Build the request
        request = StartWorkflowExecutionRequest(
            domain=self.domain,
            workflow_id=workflow_id,
            workflow_type=WorkflowType(name=workflow_type_name),
            task_list=TaskList(name=options["task_list"]),
            identity=self.identity,
            request_id=str(uuid.uuid4()),
        )

        # Set required timeout fields
        request.execution_start_to_close_timeout.FromTimedelta(
            options["execution_start_to_close_timeout"]
        )
        request.task_start_to_close_timeout.FromTimedelta(
            options["task_start_to_close_timeout"]
        )

        # Set optional fields
        if input_payload:
            request.input.CopyFrom(input_payload)
        if options.get("cron_schedule"):
            request.cron_schedule = options["cron_schedule"]
        if options.get("cron_overlap_policy") is not None:
            request.cron_overlap_policy = options["cron_overlap_policy"]
        if options.get("workflow_id_reuse_policy") is not None:
            request.workflow_id_reuse_policy = options["workflow_id_reuse_policy"]

        # Set delay_start if provided
        delay_start = options.get("delay_start")
        if delay_start is not None:
            request.delay_start.FromTimedelta(delay_start)

        # Set jitter_start if provided
        jitter_start = options.get("jitter_start")
        if jitter_start is not None:
            request.jitter_start.FromTimedelta(jitter_start)

        # Set first_run_at if provided
        first_run_at = options.get("first_run_at")
        if first_run_at is not None:
            request.first_run_at.FromDatetime(first_run_at)

        # Set retry_policy if provided
        retry_proto = retry_policy_to_proto(options.get("retry_policy"))
        if retry_proto is not None:
            request.retry_policy.CopyFrom(retry_proto)

        acsp_proto = active_cluster_selection_policy_to_proto(
            options.get("active_cluster_selection_policy")
        )
        if acsp_proto is not None:
            request.active_cluster_selection_policy.CopyFrom(acsp_proto)

        memo_proto = memo_to_proto(self.data_converter, options.get("memo"))
        if memo_proto is not None:
            request.memo.CopyFrom(memo_proto)

        set_header(request, self.context_propagators)

        return request

    def _emit_metric_with_tags(
        self, key: str, request: StartWorkflowExecutionRequest
    ) -> None:
        if self.metrics_emitter:
            self.metrics_emitter.counter(
                key,
                tags={
                    TAG_DOMAIN: self.domain,
                    TAG_TASK_LIST: request.task_list.name,
                    TAG_WORKFLOW_TYPE: request.workflow_type.name,
                },
            )

    async def start_workflow(
        self,
        workflow: Union[str, WorkflowDefinition],
        *args,
        **options_kwargs: Unpack[StartWorkflowOptions],
    ) -> WorkflowExecution:
        """
        Start a workflow execution asynchronously.

        Args:
            workflow: WorkflowDefinition or workflow type name string
            *args: Arguments to pass to the workflow
            **options_kwargs: StartWorkflowOptions as keyword arguments

        Returns:
            WorkflowExecution with workflow_id and run_id

        Raises:
            ValueError: If required parameters are missing or invalid
            Exception: If the gRPC call fails
        """
        # Convert kwargs to StartWorkflowOptions and validate
        options = _validate_and_apply_defaults(StartWorkflowOptions(**options_kwargs))

        # Build the gRPC request
        request = self._build_start_workflow_request(workflow, args, options)

        # Execute the gRPC call
        try:
            response: StartWorkflowExecutionResponse = (
                await self.workflow_stub.StartWorkflowExecution(request)
            )

            self._emit_metric_with_tags(WORKFLOW_START_COUNTER, request)

            execution = WorkflowExecution()
            execution.workflow_id = request.workflow_id
            execution.run_id = response.run_id
            return execution
        except Exception:
            raise

    async def signal_workflow(
        self,
        workflow_id: str,
        run_id: str,
        signal_name: str,
        *signal_args: Any,
    ) -> None:
        """
        Send a signal to a running workflow execution.

        Args:
            workflow_id: The workflow ID
            run_id: The run ID (can be empty string to signal current run)
            signal_name: Name of the signal
            *signal_args: Arguments to pass to the signal handler

        Raises:
            ValueError: If signal encoding fails
            Exception: If the gRPC call fails
        """
        signal_payload = None
        if signal_args:
            try:
                signal_payload = self.data_converter.to_data(list[Any](signal_args))
            except Exception as e:
                raise ValueError(f"Failed to encode signal input: {e}")

        workflow_execution = WorkflowExecution()
        workflow_execution.workflow_id = workflow_id
        if run_id:
            workflow_execution.run_id = run_id

        signal_request = SignalWorkflowExecutionRequest(
            domain=self.domain,
            workflow_execution=workflow_execution,
            identity=self.identity,
            request_id=str(uuid.uuid4()),
            signal_name=signal_name,
        )

        if signal_payload:
            signal_request.signal_input.CopyFrom(signal_payload)

        await self.workflow_stub.SignalWorkflowExecution(signal_request)

    async def cancel_workflow(
        self,
        workflow_id: str,
        run_id: str,
    ) -> None:
        """
        Cancel a workflow execution.

        Args:
            workflow_id: The workflow ID
            run_id: The run ID (can be empty string to cancel current run)

        Raises:
            Exception: If the gRPC call fails
        """
        workflow_execution = WorkflowExecution()
        workflow_execution.workflow_id = workflow_id
        if run_id:
            workflow_execution.run_id = run_id
        cancel_request = RequestCancelWorkflowExecutionRequest(
            domain=self.domain,
            workflow_execution=workflow_execution,
            identity=self.identity,
            request_id=str(uuid.uuid4()),
        )

        await self.workflow_stub.RequestCancelWorkflowExecution(cancel_request)

    async def query_workflow(
        self,
        workflow_id: str,
        run_id: str,
        query_type: str,
        *query_args: Any,
        result_type: type = object,
        query_reject_condition: QueryRejectCondition | None = None,
    ) -> Any:
        """
        Query a running workflow execution's state.

        Queries do not affect workflow execution. They invoke a registered
        query handler on the workflow and return the result.

        Args:
            workflow_id: The workflow ID to query.
            run_id: The run ID (can be empty string to query the current run).
            query_type: Name of the query type (must match a @workflow.query handler).
            *query_args: Arguments to pass to the query handler.
            result_type: The expected return type for deserialization.
            query_reject_condition: Optional condition to reject the query.

        Returns:
            The deserialized query result.

        Raises:
            ValueError: If query encoding fails.
            QueryFailedError: If the query was rejected or failed.
            Exception: If the gRPC call fails.
        """
        query_payload = None
        if query_args:
            try:
                query_payload = self.data_converter.to_data(list(query_args))
            except Exception as e:
                raise ValueError(f"Failed to encode query arguments: {e}")

        wf_query = WorkflowQuery(query_type=query_type)
        if query_payload:
            wf_query.query_args.CopyFrom(query_payload)

        workflow_execution = WorkflowExecution()
        workflow_execution.workflow_id = workflow_id
        if run_id:
            workflow_execution.run_id = run_id

        request = QueryWorkflowRequest(
            domain=self.domain,
            workflow_execution=workflow_execution,
            query=wf_query,
            query_consistency_level=QueryConsistencyLevel.QUERY_CONSISTENCY_LEVEL_EVENTUAL,
        )

        if query_reject_condition is not None:
            request.query_reject_condition = query_reject_condition

        response: QueryWorkflowResponse = await self.workflow_stub.QueryWorkflow(
            request
        )

        if response.HasField("query_rejected"):
            raise QueryFailedError(
                f"Query rejected: close_status={response.query_rejected.close_status}",
                grpc.StatusCode.INVALID_ARGUMENT,
            )

        results = self.data_converter.from_data(response.query_result, [result_type])
        return results[0] if results else None

    async def signal_with_start_workflow(
        self,
        workflow: Union[str, WorkflowDefinition],
        signal_name: str,
        signal_args: list[Any],
        *workflow_args: Any,
        **options_kwargs: Unpack[StartWorkflowOptions],
    ) -> WorkflowExecution:
        """
        Signal a workflow execution, starting it if it is not already running.

        Args:
            workflow: WorkflowDefinition or workflow type name string
            signal_name: Name of the signal
            signal_args: List of arguments to pass to the signal handler
            *workflow_args: Arguments to pass to the workflow if it needs to be started
            **options_kwargs: StartWorkflowOptions as keyword arguments

        Returns:
            WorkflowExecution with workflow_id and run_id

        Raises:
            ValueError: If required parameters are missing or invalid
            Exception: If the gRPC call fails
        """
        # Convert kwargs to StartWorkflowOptions and validate
        options = _validate_and_apply_defaults(
            StartWorkflowOptions(**options_kwargs),
            workflow_pb2.WORKFLOW_ID_REUSE_POLICY_ALLOW_DUPLICATE,
        )

        # Build the start workflow request
        start_request = self._build_start_workflow_request(
            workflow, workflow_args, options
        )

        # Encode signal input
        signal_payload = None
        if signal_args:
            try:
                signal_payload = self.data_converter.to_data(signal_args)
            except Exception as e:
                raise ValueError(f"Failed to encode signal input: {e}")

        # Build the SignalWithStartWorkflowExecution request
        request = SignalWithStartWorkflowExecutionRequest(
            start_request=start_request,
            signal_name=signal_name,
        )

        if signal_payload:
            request.signal_input.CopyFrom(signal_payload)

        # Execute the gRPC call
        try:
            response: SignalWithStartWorkflowExecutionResponse = (
                await self.workflow_stub.SignalWithStartWorkflowExecution(request)
            )

            self._emit_metric_with_tags(
                WORKFLOW_SIGNAL_WITH_START_COUNTER, start_request
            )

            execution = WorkflowExecution()
            execution.workflow_id = start_request.workflow_id
            execution.run_id = response.run_id
            return execution
        except Exception:
            raise

    # ------------------------------------------------------------------
    # Schedule API
    # ------------------------------------------------------------------

    async def create_schedule(
        self,
        schedule_id: str,
        *,
        spec: schedule_pb2.ScheduleSpec | None = None,
        action: schedule_pb2.ScheduleAction | None = None,
        policies: schedule_pb2.SchedulePolicies | None = None,
        memo: Memo | None = None,
        search_attributes: SearchAttributes | None = None,
        state: schedule_pb2.ScheduleState | None = None,
    ) -> CreateScheduleResponse:
        """Create a new schedule and return the server response.

        Args:
            schedule_id: Unique identifier for the schedule within the domain.
            spec: Required. Defines when the schedule fires; must set a cron expression.
            action: Required. The workflow to start on each fire.
            policies: Overlap, catch-up, and pause-on-failure policies.
            memo: Arbitrary key-value metadata attached to the schedule.
            search_attributes: Indexed attributes for schedule visibility queries.
            state: Optional initial state. Set ``state.paused = True`` to create
                the schedule in a paused state without a subsequent PauseSchedule
                call. ``state.pause_info.reason`` may carry a human-readable reason.

        Raises:
            ValueError: If required fields are missing or invalid. An unset decision
                timeout on the action is defaulted to 10s instead of being sent as 0.
        """
        if not schedule_id:
            raise ValueError("schedule_id is required")
        if spec is None or not spec.cron_expression:
            raise ValueError("schedule spec with a cron_expression is required")
        if action is None:
            raise ValueError("schedule action is required")

        req = CreateScheduleRequest(
            domain=self.domain,
            schedule_id=schedule_id,
        )
        req.spec.CopyFrom(spec)
        req.action.CopyFrom(action)
        _validate_and_default_start_workflow_action(req.action)
        if policies is not None:
            req.policies.CopyFrom(policies)
        if memo is not None:
            req.memo.CopyFrom(memo)
        if search_attributes is not None:
            req.search_attributes.CopyFrom(search_attributes)
        if state is not None:
            req.state.CopyFrom(state)
        return cast(
            CreateScheduleResponse,
            await self._schedule_stub.CreateSchedule(req),
        )

    async def describe_schedule(self, schedule_id: str) -> DescribeScheduleResponse:
        """Return the current configuration and state of the schedule."""
        return cast(
            DescribeScheduleResponse,
            await self._schedule_stub.DescribeSchedule(
                DescribeScheduleRequest(
                    domain=self.domain,
                    schedule_id=schedule_id,
                )
            ),
        )

    async def pause_schedule(
        self,
        schedule_id: str,
        *,
        reason: str = "",
        identity: str | None = None,
    ) -> None:
        """Pause the schedule, stopping new workflow starts."""
        await self._schedule_stub.PauseSchedule(
            PauseScheduleRequest(
                domain=self.domain,
                schedule_id=schedule_id,
                reason=reason,
                identity=identity or self.identity,
            )
        )

    async def unpause_schedule(
        self,
        schedule_id: str,
        *,
        reason: str = "",
        catch_up_policy: schedule_pb2.ScheduleCatchUpPolicy = schedule_pb2.SCHEDULE_CATCH_UP_POLICY_INVALID,
    ) -> None:
        """Resume a paused schedule."""
        await self._schedule_stub.UnpauseSchedule(
            UnpauseScheduleRequest(
                domain=self.domain,
                schedule_id=schedule_id,
                reason=reason,
                catch_up_policy=catch_up_policy,
            )
        )

    async def delete_schedule(self, schedule_id: str) -> None:
        """Delete the schedule. Running workflows are not affected."""
        await self._schedule_stub.DeleteSchedule(
            DeleteScheduleRequest(
                domain=self.domain,
                schedule_id=schedule_id,
            )
        )

    async def update_schedule(
        self,
        schedule_id: str,
        updater: Callable[[DescribeScheduleResponse], None],
    ) -> None:
        """Update a schedule using a read-modify-write pattern.

        Fetches the current schedule state, calls ``updater`` to mutate it in place,
        then diffs the result against the original and sends only what changed.
        The diff covers ``spec``, ``action``, ``policies``, and ``search_attributes``.
        Other fields (``state``, ``memo``, ``info``) are not part of the update request;
        use ``pause_schedule`` or ``unpause_schedule`` to change paused state.

        The diffing logic treats the fields as follows:

        * **Untouched field**: not sent. The server keeps its current value.
        * **Modified field**: sent when the new value differs from what describe returned.
        * ``current.ClearField("field")``: treated the same as untouched. HasField
          returns False, so the field is skipped and the server keeps its value. Use
          this when you want to leave a field alone regardless of what describe returned.
        * ``current.field.Clear()`` or ``current.field.CopyFrom(<empty message>)``:
          HasField stays True. If the field previously had a value, the empty message
          is detected as a change and sent to the server, which clears the field. This
          is the way to intentionally wipe a field's value on the server.

        If the updater makes no net change, no RPC is issued.

        Args:
            schedule_id: The schedule to update.
            updater: Callback that mutates the described schedule in place.

        Raises:
            ValueError: If the updated spec has an empty cron expression, or the
                updated action fails start-workflow validation (see
                ``create_schedule``).
        """
        current = await self.describe_schedule(schedule_id)
        # Snapshot the baseline before the updater mutates ``current`` so we can
        # detect which top-level fields actually changed.
        baseline = DescribeScheduleResponse()
        baseline.CopyFrom(current)
        updater(current)

        req = UpdateScheduleRequest(
            domain=self.domain,
            schedule_id=schedule_id,
        )
        changed = False
        if current.HasField("spec") and current.spec != baseline.spec:
            if not current.spec.cron_expression:
                raise ValueError("schedule spec requires a cron_expression")
            req.spec.CopyFrom(current.spec)
            changed = True
        if current.HasField("action") and current.action != baseline.action:
            req.action.CopyFrom(current.action)
            _validate_and_default_start_workflow_action(req.action)
            changed = True
        if current.HasField("policies") and current.policies != baseline.policies:
            req.policies.CopyFrom(current.policies)
            changed = True
        # Search attributes are skipped when empty regardless of HasField.
        if (
            current.HasField("search_attributes")
            and current.search_attributes != baseline.search_attributes
            and current.search_attributes.indexed_fields
        ):
            req.search_attributes.CopyFrom(current.search_attributes)
            changed = True

        if not changed:
            # Nothing changed — don't issue a no-op UpdateSchedule RPC.
            return
        await self._schedule_stub.UpdateSchedule(req)

    async def backfill_schedule(
        self,
        schedule_id: str,
        start_time: datetime,
        end_time: datetime,
        *,
        overlap_policy: schedule_pb2.ScheduleOverlapPolicy = schedule_pb2.SCHEDULE_OVERLAP_POLICY_INVALID,
        backfill_id: str | None = None,
    ) -> None:
        """Trigger runs for a historical time range.

        ``backfill_id`` defaults to a UUID; the server deduplicates on this
        value so retrying with the same ID is safe.

        Raises:
            ValueError: If datetimes are naive or ``end_time <= start_time``.
        """
        if start_time.tzinfo is None:
            raise ValueError(
                "backfill start_time must be timezone-aware. "
                "Use datetime.now(timezone.utc) or datetime(..., tzinfo=timezone.utc)"
            )
        if end_time.tzinfo is None:
            raise ValueError(
                "backfill end_time must be timezone-aware. "
                "Use datetime.now(timezone.utc) or datetime(..., tzinfo=timezone.utc)"
            )
        if end_time <= start_time:
            raise ValueError("backfill end_time must be strictly after start_time")

        req = BackfillScheduleRequest(
            domain=self.domain,
            schedule_id=schedule_id,
            overlap_policy=overlap_policy,
            backfill_id=backfill_id or str(uuid.uuid4()),
        )
        req.start_time.FromDatetime(start_time)
        req.end_time.FromDatetime(end_time)
        await self._schedule_stub.BackfillSchedule(req)

    async def list_schedules(
        self, *, page_size: int = 100
    ) -> AsyncGenerator[schedule_pb2.ScheduleListEntry, None]:
        """Async-iterate over all schedules in the domain, handling pagination."""
        next_page_token = b""
        while True:
            resp = cast(
                ListSchedulesResponse,
                await self._schedule_stub.ListSchedules(
                    ListSchedulesRequest(
                        domain=self.domain,
                        page_size=page_size,
                        next_page_token=next_page_token,
                    )
                ),
            )
            for entry in resp.schedules:
                yield entry
            if not resp.next_page_token:
                break
            next_page_token = resp.next_page_token


def _validate_and_default_start_workflow_action(
    action: schedule_pb2.ScheduleAction,
) -> None:
    """Validate a schedule action and apply client-side defaults.

    Mutates action in place; callers should pass the request's copy, not the
    caller-supplied object.

    Raises:
        ValueError: If start_workflow is unset or a required field is missing/invalid.
    """
    if not action.HasField("start_workflow"):
        raise ValueError("schedule action must set start_workflow")
    start = action.start_workflow
    if not start.workflow_type.name:
        raise ValueError("schedule action requires start_workflow.workflow_type.name")
    if not start.task_list.name:
        raise ValueError("schedule action requires start_workflow.task_list.name")
    if start.execution_start_to_close_timeout.ToTimedelta() <= timedelta(0):
        raise ValueError(
            "schedule action requires a positive "
            "start_workflow.execution_start_to_close_timeout"
        )
    decision_timeout = start.task_start_to_close_timeout.ToTimedelta()
    if decision_timeout < timedelta(0):
        raise ValueError(
            "schedule action start_workflow.task_start_to_close_timeout "
            "must not be negative"
        )
    if decision_timeout == timedelta(0):
        start.task_start_to_close_timeout.seconds = (
            _DEFAULT_DECISION_TASK_TIMEOUT_SECONDS
        )
        start.task_start_to_close_timeout.nanos = 0


def _validate_and_copy_defaults(
    options: ClientOptions, require_target: bool = True
) -> ClientOptions:
    if require_target and "target" not in options:
        raise ValueError("target must be specified")

    if "domain" not in options:
        raise ValueError("domain must be specified")

    # Set default values for missing options
    for key, value in _DEFAULT_OPTIONS.items():
        if key not in options:
            cast(dict, options)[key] = value
    cast(dict, options)["context_propagators"] = tuple(
        options.get("context_propagators") or ()
    )
    validate_propagators(options["context_propagators"])

    return options


def _interceptors(options: ClientOptions) -> list[Any]:
    interceptors: list[Any] = list(options["interceptors"])
    interceptors.append(
        YarpcMetadataInterceptor(
            options["service_name"],
            options["caller_name"],
            FeatureFlagsProto(**options["feature_flags"]),
        )
    )
    interceptors.append(RetryInterceptor())
    interceptors.append(MetricsInterceptor(options["metrics_emitter"]))
    interceptors.append(CadenceErrorInterceptor())
    return interceptors


def _create_channel(options: ClientOptions) -> Channel:
    interceptors = _interceptors(options)
    channel_arguments = options.get("channel_arguments") or {}
    grpc_channel_options: Sequence[tuple[str, Any]] = tuple(channel_arguments.items())

    if options["credentials"]:
        return grpc.aio.secure_channel(
            options["target"],
            options["credentials"],
            options=grpc_channel_options,
            compression=options["compression"],
            interceptors=interceptors,
        )
    else:
        return grpc.aio.insecure_channel(
            options["target"],
            options=grpc_channel_options,
            compression=options["compression"],
            interceptors=interceptors,
        )


def _client_with_channel(
    channel_factory: Callable[[Sequence[ClientInterceptor]], Channel],
    **kwargs: Unpack[ClientOptions],
) -> Client:
    """A client on a channel from ``channel_factory`` instead of dialing ``target``.

    For in-process servers in cadence.testing; not part of the public API.
    """
    options = _validate_and_copy_defaults(ClientOptions(**kwargs), require_target=False)
    client = Client.__new__(Client)
    client._init(options, channel_factory(_interceptors(options)))
    return client
