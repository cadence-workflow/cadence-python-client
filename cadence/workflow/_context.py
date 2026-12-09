from abc import ABC, abstractmethod
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from typing import (
    Any,
    Type,
    Unpack,
)

from cadence.data_converter import DataConverter
from cadence.workflow._interceptor import WorkflowInterceptor
from cadence.workflow._types import (
    ChildWorkflowOptions,
    ResultType,
    SearchAttributeType,
)


@dataclass(frozen=True)
class WorkflowCancellationInfo:
    cause: str
    identity: str
    request_id: str


@dataclass(frozen=True)
class WorkflowInfo:
    workflow_type: str
    workflow_domain: str
    workflow_id: str
    workflow_run_id: str
    workflow_task_list: str
    data_converter: DataConverter
    memo: dict[str, Any] | None = None
    search_attributes: (
        dict[str, SearchAttributeType | list[SearchAttributeType]] | None
    ) = None


class WorkflowContext(WorkflowInterceptor, ABC):
    """State and operations of the running workflow.

    Workflows should prefer using the standalone functions rather than operating on the WorkflowContext.
    """

    _var: ContextVar["WorkflowContext"] = ContextVar("workflow")

    @abstractmethod
    def info(self) -> WorkflowInfo: ...

    @abstractmethod
    def data_converter(self) -> DataConverter: ...

    @abstractmethod
    def now(self) -> datetime:
        """Return the current workflow time in UTC. See :func:`cadence.workflow.now`."""
        ...

    @abstractmethod
    def is_cancel_requested(self) -> bool: ...

    async def execute_child_workflow(
        self,
        workflow_type: str,
        result_type: Type[ResultType],
        *args: Any,
        **kwargs: Unpack[ChildWorkflowOptions],
    ) -> ResultType:
        future = await self.start_child_workflow(
            workflow_type, result_type, *args, **kwargs
        )
        return await future

    @staticmethod
    def is_set() -> bool:
        return WorkflowContext._var.get(None) is not None

    @staticmethod
    def get() -> "WorkflowContext":
        res = WorkflowContext._var.get(None)
        if res is None:
            raise RuntimeError("Workflow function used outside of workflow context")
        return res
