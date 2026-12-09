from datetime import timedelta
from typing import Any, Callable, Mapping, Type, TypeAlias, Unpack

from cadence.workflow._types import (
    ActivityOptions,
    ChildWorkflowFuture,
    ChildWorkflowOptions,
    ResultType,
    SearchAttributeType,
)


class WorkflowInterceptor:
    """Intercepts the operations a workflow performs.

    Every method forwards to the next interceptor unchanged. Subclasses override
    the methods they care about and call ``super()`` (optionally with rewritten
    arguments) to continue down the chain. Use ``WorkflowContext.get()`` to read
    workflow state such as ``info()`` or ``now()``.
    """

    def __init__(self, next: "WorkflowInterceptor") -> None:
        self._next = next

    async def execute_activity(
        self,
        activity: str,
        result_type: Type[ResultType],
        *args: Any,
        **kwargs: Unpack[ActivityOptions],
    ) -> ResultType:
        return await self._next.execute_activity(activity, result_type, *args, **kwargs)

    async def start_child_workflow(
        self,
        workflow_type: str,
        result_type: Type[ResultType],
        *args: Any,
        **kwargs: Unpack[ChildWorkflowOptions],
    ) -> "ChildWorkflowFuture[ResultType]":
        return await self._next.start_child_workflow(
            workflow_type, result_type, *args, **kwargs
        )

    async def signal_child_workflow(
        self,
        child_workflow_id: str,
        signal_name: str,
        *args: Any,
    ) -> None:
        await self._next.signal_child_workflow(child_workflow_id, signal_name, *args)

    async def signal_external_workflow(
        self,
        workflow_id: str,
        signal_name: str,
        *args: Any,
        run_id: str = "",
        domain: str = "",
    ) -> None:
        await self._next.signal_external_workflow(
            workflow_id, signal_name, *args, run_id=run_id, domain=domain
        )

    async def start_timer(self, duration: timedelta) -> None:
        await self._next.start_timer(duration)

    async def wait_condition(self, predicate: Callable[[], bool]) -> None:
        await self._next.wait_condition(predicate)

    def side_effect(
        self,
        fn: Callable[[], ResultType],
        result_type: Type[ResultType],
    ) -> ResultType:
        return self._next.side_effect(fn, result_type)

    def mutable_side_effect(
        self,
        id: str,
        fn: Callable[[], ResultType],
        result_type: Type[ResultType],
        updated: Callable[[ResultType, ResultType], bool],
    ) -> ResultType:
        return self._next.mutable_side_effect(id, fn, result_type, updated)

    def get_version(
        self,
        change_id: str,
        min_supported: int,
        max_supported: int,
    ) -> int:
        return self._next.get_version(change_id, min_supported, max_supported)

    def upsert_search_attributes(
        self, attributes: Mapping[str, SearchAttributeType | list[SearchAttributeType]]
    ) -> None:
        self._next.upsert_search_attributes(attributes)

    def inject_propagated_headers(self) -> dict[str, bytes]:
        """Return headers to attach to outbound workflow decisions."""
        return self._next.inject_propagated_headers()


WorkflowInterceptorFactory: TypeAlias = Callable[
    [WorkflowInterceptor], WorkflowInterceptor
]
"""Wraps the operations of each workflow execution, typically in one or more
WorkflowInterceptor instances, e.g. ``lambda next: Tracing(Logging(next))``.
"""
