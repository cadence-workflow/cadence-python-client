import abc
import asyncio.coroutines
import inspect
import sys

from abc import ABC
from enum import Enum
from functools import update_wrapper, partial
from typing import (
    Generic,
    Callable,
    Unpack,
    Self,
    ParamSpec,
    TypeVar,
    Awaitable,
    Type,
    cast,
    overload,
    Concatenate,
)

from cadence._internal.fn_signature import FnSignature
from cadence.workflow import ActivityOptions, WorkflowContext, execute_activity

T = TypeVar("T")
P = ParamSpec("P")
R = TypeVar("R")

_COROUTINE_MARKER = getattr(asyncio.coroutines, "_is_coroutine")


class ExecutionStrategy(Enum):
    ASYNC = "async"
    THREAD_POOL = "thread_pool"


class BaseDefinition(ABC, Generic[P, R]):
    def __init__(
        self,
        name: str,
        wrapped: Callable,
        strategy: ExecutionStrategy,
        signature: FnSignature,
        enable_auto_heartbeat: bool = False,
    ):
        self._name = name
        self._wrapped = wrapped
        self._strategy = strategy
        self._signature = signature
        self._enable_auto_heartbeat = enable_auto_heartbeat
        self._execution_options = ActivityOptions()

    @property
    def strategy(self) -> ExecutionStrategy:
        return self._strategy

    @property
    def signature(self) -> FnSignature:
        return self._signature

    @property
    def impl_fn(self) -> Callable:
        return self._wrapped

    @property
    def name(self) -> str:
        return self._name

    @property
    def enable_auto_heartbeat(self) -> bool:
        return self._enable_auto_heartbeat

    @abc.abstractmethod
    def clone(self) -> Self: ...

    def rebind(self, fn: Callable) -> Self:
        res = self.clone()
        res._wrapped = fn
        return res

    def with_options(self, **kwargs: Unpack[ActivityOptions]) -> Self:
        res = self.clone()
        new_opts = self._execution_options.copy()
        new_opts.update(kwargs)
        res._execution_options = new_opts
        return res

    async def execute(self, *args: P.args, **kwargs: P.kwargs) -> R:
        result_type = cast(type[R], self._signature.return_type)
        return await execute_activity(
            self._name,
            result_type,
            *self._signature.params_from_call(args, kwargs),
            **self._execution_options,
        )


class SyncImpl(BaseDefinition[P, R]):
    def __init__(
        self,
        wrapped: Callable[P, R],
        name: str,
        signature: FnSignature,
        enable_auto_heartbeat: bool = False,
    ):
        super().__init__(
            name,
            wrapped,
            ExecutionStrategy.THREAD_POOL,
            signature,
            enable_auto_heartbeat,
        )
        update_wrapper(self, wrapped)

    def __call__(self, *args: P.args, **kwargs: P.kwargs) -> R:
        if WorkflowContext.is_set():
            raise RuntimeError(
                "Attempting to invoke sync function in workflow. Use execute"
            )
        return self._wrapped(*args, **kwargs)  # type: ignore

    def clone(self) -> "SyncImpl[P, R]":
        return SyncImpl[P, R](
            self._wrapped, self._name, self._signature, self._enable_auto_heartbeat
        )


class SyncMethodImpl(BaseDefinition[P, R], Generic[T, P, R]):
    def __init__(
        self,
        wrapped: Callable[Concatenate[T, P], R],
        name: str,
        signature: FnSignature,
        enable_auto_heartbeat: bool = False,
    ):
        super().__init__(
            name,
            wrapped,
            ExecutionStrategy.THREAD_POOL,
            signature,
            enable_auto_heartbeat,
        )
        update_wrapper(self, wrapped)

    @overload
    def __get__(self, instance: None, owner: Type[T]) -> "SyncMethodImpl[T, P, R]": ...
    @overload
    def __get__(self, instance: T, owner: Type[T]) -> SyncImpl[P, R]: ...
    def __get__(self, instance: T | None, owner: Type[T]) -> "SyncImpl[P, R] | Self":
        if instance is None:
            return self
        return SyncImpl[P, R](
            partial(self._wrapped, instance),
            self.name,
            self._signature,
            self._enable_auto_heartbeat,
        )

    def __call__(self, original_self: T, *args: P.args, **kwargs: P.kwargs) -> R:
        if WorkflowContext.is_set():
            raise RuntimeError(
                "Attempting to invoke sync function in workflow. Use execute"
            )
        return self._wrapped(original_self, *args, **kwargs)  # type: ignore

    def clone(self) -> "SyncMethodImpl[T, P, R]":
        return SyncMethodImpl[T, P, R](
            self._wrapped, self._name, self._signature, self._enable_auto_heartbeat
        )


class AsyncImpl(BaseDefinition[P, R]):
    def __init__(
        self,
        wrapped: Callable[P, Awaitable[R]],
        name: str,
        signature: FnSignature,
        enable_auto_heartbeat: bool = False,
    ):
        super().__init__(
            name, wrapped, ExecutionStrategy.ASYNC, signature, enable_auto_heartbeat
        )
        update_wrapper(self, wrapped)
        if sys.version_info >= (3, 12):
            """
            Mark the function as a coroutine function. This is only available in python 3.12 and above
            """
            inspect.markcoroutinefunction(self)
        else:
            self._is_coroutine = _COROUTINE_MARKER

    async def __call__(self, *args: P.args, **kwargs: P.kwargs) -> R:
        if WorkflowContext.is_set():
            return await self.execute(*args, **kwargs)  # type: ignore
        return await self._wrapped(*args, **kwargs)  # type: ignore

    def clone(self) -> "AsyncImpl[P, R]":
        return AsyncImpl[P, R](
            self._wrapped, self._name, self._signature, self._enable_auto_heartbeat
        )


class AsyncMethodImpl(BaseDefinition[P, R], Generic[T, P, R]):
    def __init__(
        self,
        wrapped: Callable[Concatenate[T, P], Awaitable[R]],
        name: str,
        signature: FnSignature,
        enable_auto_heartbeat: bool = False,
    ):
        super().__init__(
            name, wrapped, ExecutionStrategy.ASYNC, signature, enable_auto_heartbeat
        )
        update_wrapper(self, wrapped)
        if sys.version_info >= (3, 12):
            """
            Mark the function as a coroutine function. This is only available in python 3.12 and above
            """
            inspect.markcoroutinefunction(self)
        else:
            self._is_coroutine = _COROUTINE_MARKER

    @overload
    def __get__(self, instance: None, owner: Type[T]) -> "AsyncMethodImpl[T, P, R]": ...
    @overload
    def __get__(self, instance: T, owner: Type[T]) -> AsyncImpl[P, R]: ...
    def __get__(self, instance: T | None, owner: Type[T]) -> "AsyncImpl[P, R] | Self":
        if instance is None:
            return self
        return AsyncImpl[P, R](
            partial(self._wrapped, instance),
            self.name,
            self._signature,
            self._enable_auto_heartbeat,
        )

    async def __call__(self, original_self: T, *args: P.args, **kwargs: P.kwargs) -> R:
        if WorkflowContext.is_set():
            return await self.execute(*args, **kwargs)  # type: ignore
        return await self._wrapped(original_self, *args, **kwargs)  # type: ignore

    def clone(self) -> "AsyncMethodImpl[T, P, R]":
        return AsyncMethodImpl[T, P, R](
            self._wrapped, self._name, self._signature, self._enable_auto_heartbeat
        )
