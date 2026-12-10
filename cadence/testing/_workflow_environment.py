"""A test environment that runs workflows on a :class:`TestServer`.

Workflows run on a real :class:`cadence.worker.Worker` against an in-memory
Cadence server with virtual time, so they behave as they do in production.
Activities run for real unless replaced with :meth:`TestWorkflowEnvironment.on_activity`.
"""

from __future__ import annotations

import inspect
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any, Callable, Optional, Union

from cadence._internal.activity._definition import AsyncImpl, BaseDefinition
from cadence._internal.fn_signature import FnSignature
from cadence.api.v1.common_pb2 import WorkflowExecution
from cadence.api.v1.history_pb2 import EventFilterType, HistoryEvent
from cadence.api.v1.service_workflow_pb2 import GetWorkflowExecutionHistoryRequest
from cadence.client import Client
from cadence.context import ContextPropagator
from cadence.data_converter import DataConverter, DefaultDataConverter
from cadence.error import WorkflowFailure
from cadence.testing._test_server import TestServer
from cadence.worker import Registry
from cadence.workflow import WorkflowInterceptorFactory


class _Unset:
    """Sentinel for an unset keyword argument."""


_UNSET: Any = _Unset()


class TestWorkflowEnvironment:
    """Runs workflows on an in-memory :class:`TestServer` for unit tests.

    A worker polls :attr:`task_list` with the registry's workflows and
    activities. Start workflows on that task list with :attr:`client`, then
    wait for them with :meth:`get_workflow_result`, which lets virtual time
    skip ahead::

        env = TestWorkflowEnvironment(registry)
        env.on_activity("greet", result="hello world")
        async with env:
            execution = await env.client.start_workflow(
                "GreetingWorkflow",
                "world",
                task_list=env.task_list,
                execution_start_to_close_timeout=timedelta(days=1),
            )
            assert await env.get_workflow_result(execution, str) == "hello world"
    """

    # Prevent pytest from collecting this as a test case.
    __test__ = False

    def __init__(
        self,
        registry: Registry,
        *,
        domain: str = "test-domain",
        task_list: str = "test-task-list",
        data_converter: Optional[DataConverter] = None,
        start_time: Optional[datetime] = None,
        context_propagators: Sequence[ContextPropagator] = (),
        workflow_interceptor_factory: Optional[WorkflowInterceptorFactory] = None,
    ) -> None:
        self._registry = registry
        self._task_list = task_list
        self._activity_mocks: dict[str, BaseDefinition] = {}
        self._started = False
        self._server = TestServer(start_time=start_time, domains=(domain,))
        overrides: dict[str, Any] = {}
        if workflow_interceptor_factory is not None:
            overrides["workflow_interceptor_factory"] = workflow_interceptor_factory
        self._client = self._server.new_client(
            domain=domain,
            data_converter=data_converter or DefaultDataConverter(),
            context_propagators=tuple(context_propagators),
            **overrides,
        )

    @property
    def client(self) -> Client:
        return self._client

    @property
    def server(self) -> TestServer:
        return self._server

    @property
    def task_list(self) -> str:
        """The task list the environment's worker polls."""
        return self._task_list

    def on_activity(
        self,
        activity: Union[str, BaseDefinition],
        *,
        result: Any = _UNSET,
        fn: Optional[Callable[..., Any]] = None,
    ) -> "TestWorkflowEnvironment":
        """Replace an activity, by name or definition, before the environment starts.

        Provide exactly one of ``result``, a fixed return value, or ``fn``, a
        sync or async callable invoked with the decoded activity arguments.
        """
        if self._started:
            raise RuntimeError(
                "on_activity must be called before the environment starts"
            )
        if (fn is None) == (result is _UNSET):
            raise ValueError("on_activity requires exactly one of result= or fn=")
        name = activity if isinstance(activity, str) else activity.name
        try:
            signature = self._registry.get_activity(name).signature  # type: ignore[attr-defined]
        except KeyError:
            signature = FnSignature.of(fn) if fn is not None else FnSignature([], Any)

        async def mock(*args: Any) -> Any:
            if fn is None:
                return result
            value = fn(*args)
            return await value if inspect.isawaitable(value) else value

        self._activity_mocks[name] = AsyncImpl(mock, name, signature)
        return self

    def now(self) -> datetime:
        """The current virtual time."""
        return self._server.now()

    async def sleep(self, duration: timedelta) -> None:
        """Advance virtual time by ``duration``. See :meth:`TestServer.sleep`."""
        await self._server.sleep(duration)

    async def get_workflow_result(
        self, execution: WorkflowExecution, result_type: type = object
    ) -> Any:
        """Wait for the workflow to close and return its decoded result.

        Time skipping is unlocked while waiting. A run that continues as new is
        followed to its last run. Raises :class:`WorkflowFailure` if the
        workflow didn't complete.
        """
        while True:
            event = await self._close_event(execution)
            kind = event.WhichOneof("attributes")
            if kind == "workflow_execution_completed_event_attributes":
                payload = event.workflow_execution_completed_event_attributes.result
                return self._client.data_converter.from_data(payload, [result_type])[0]
            if kind == "workflow_execution_continued_as_new_event_attributes":
                attrs = event.workflow_execution_continued_as_new_event_attributes
                execution = WorkflowExecution(
                    workflow_id=execution.workflow_id,
                    run_id=attrs.new_execution_run_id,
                )
                continue
            if kind == "workflow_execution_failed_event_attributes":
                failure = event.workflow_execution_failed_event_attributes.failure
                raise WorkflowFailure(
                    f"{failure.reason}: {failure.details.decode(errors='replace')}"
                )
            closed = kind.removeprefix("workflow_execution_").removesuffix(
                "_event_attributes"
            )
            raise WorkflowFailure(f"workflow {closed}")

    async def _close_event(self, execution: WorkflowExecution) -> HistoryEvent:
        response = await self._client.workflow_stub.GetWorkflowExecutionHistory(
            GetWorkflowExecutionHistoryRequest(
                domain=self._client.domain,
                workflow_execution=execution,
                wait_for_new_event=True,
                history_event_filter_type=EventFilterType.EVENT_FILTER_TYPE_CLOSE_EVENT,
            )
        )
        event: HistoryEvent = response.history.events[-1]
        return event

    async def start(self) -> None:
        self._started = True
        registry = Registry()
        for workflow in self._registry._workflows.values():
            registry._register_workflow(workflow)
        activities = {**self._registry._activities, **self._activity_mocks}
        for definition in activities.values():
            registry._register_activity(definition)
        await self._server.start()
        await self._server.new_worker(self._task_list, registry, client=self._client)

    async def close(self) -> None:
        await self._server.close()
        await self._client.close()

    async def __aenter__(self) -> "TestWorkflowEnvironment":
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        await self.close()
