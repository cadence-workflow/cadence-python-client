import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any, Type, Unpack

import pytest

from cadence import workflow
from cadence._internal.workflow.deterministic_event_loop import (
    FatalDecisionError,
    fail_decision,
)
from cadence.api.v1.common_pb2 import WorkflowExecution
from cadence.error import WorkflowFailure
from cadence.testing import TestWorkflowEnvironment
from cadence.worker import Registry
from cadence.workflow import (
    ActivityOptions,
    ChildWorkflowOptions,
    ResultType,
    WorkflowContext,
    WorkflowInterceptor,
)


# --- Sample workflows and activities -------------------------------------

registry = Registry()


@registry.activity(name="greet")
async def greet_activity(name: str) -> str:
    return f"hello {name}"


@registry.workflow
class EchoWorkflow:
    @workflow.run
    async def run(self, value: str) -> str:
        return f"echo: {value}"


@registry.workflow
class ActivityWorkflow:
    @workflow.run
    async def run(self, value: str) -> str:
        result = await workflow.execute_activity(
            "greet",
            str,
            value,
            schedule_to_close_timeout=timedelta(seconds=10),
        )
        return f"workflow:{result}"


@registry.workflow
class MutableSideEffectWorkflow:
    @workflow.run
    async def run(self) -> tuple[int, int, int]:
        values = iter((1, 1, 2))
        return (
            workflow.mutable_side_effect(
                "config", lambda: next(values), int, lambda old, new: old != new
            ),
            workflow.mutable_side_effect(
                "config", lambda: next(values), int, lambda old, new: old != new
            ),
            workflow.mutable_side_effect(
                "config", lambda: next(values), int, lambda old, new: old != new
            ),
        )


@registry.workflow
class SignalWorkflow:
    def __init__(self) -> None:
        self._approved = False
        self._value = ""

    @workflow.run
    async def run(self) -> str:
        await workflow.wait_condition(lambda: self._approved)
        return f"approved:{self._value}"

    @workflow.signal(name="approve")
    def approve(self, value: str) -> None:
        self._value = value
        self._approved = True

    @workflow.query(name="status")
    def status(self) -> str:
        return "approved" if self._approved else "pending"


@registry.workflow
class TimerWorkflow:
    @workflow.run
    async def run(self) -> str:
        await workflow.sleep(timedelta(hours=1))
        return "done"


@registry.workflow
class SequentialTimerWorkflow:
    @workflow.run
    async def run(self) -> str:
        await workflow.sleep(timedelta(hours=1))
        await workflow.sleep(timedelta(hours=2))
        return "done"


@registry.workflow
class ConcurrentTimerWorkflow:
    @workflow.run
    async def run(self) -> str:
        await asyncio.gather(
            workflow.sleep(timedelta(hours=1)),
            workflow.sleep(timedelta(hours=2)),
        )
        return "done"


@registry.workflow
class ChildWorkflow:
    @workflow.run
    async def run(self, value: str) -> str:
        return f"child:{value}"


@registry.workflow
class ParentWorkflow:
    @workflow.run
    async def run(self, value: str) -> str:
        result = await workflow.execute_child_workflow(
            "ChildWorkflow",
            str,
            value,
            execution_start_to_close_timeout=timedelta(seconds=30),
        )
        return f"parent:{result}"


@registry.workflow
class FailingWorkflow:
    @workflow.run
    async def run(self) -> str:
        raise ValueError("boom")


@registry.workflow
class SwallowedFatalWorkflow:
    @workflow.run
    async def run(self) -> str:
        try:
            fail_decision(FatalDecisionError("fatal"))
        except BaseException:
            pass
        return "unreachable"


@registry.workflow
class UpsertSearchAttributesWorkflow:
    @workflow.run
    async def run(self) -> dict[str, object]:
        workflow.upsert_search_attributes(
            {"CustomIntField": 1, "CustomBoolField": True}
        )
        workflow.upsert_search_attributes(
            {"CustomIntField": 2, "CustomKeywordField": "seattle"}
        )
        info = WorkflowContext.get().info()
        return dict(info.search_attributes or {})


@registry.workflow
class ExternalSignalerWorkflow:
    @workflow.run
    async def run(self, target_id: str, value: str) -> str:
        await workflow.signal_external_workflow(target_id, "approve", value)
        return "signaled"


@registry.workflow
class ChildSignalerWorkflow:
    @workflow.run
    async def run(self, target_id: str, value: str) -> str:
        await WorkflowContext.get().signal_child_workflow(target_id, "approve", value)
        return "signaled"


@registry.workflow
class ParentOfActivityWorkflow:
    @workflow.run
    async def run(self, value: str) -> str:
        return await workflow.execute_child_workflow(
            "ActivityWorkflow",
            str,
            value,
            execution_start_to_close_timeout=timedelta(seconds=30),
        )


def _prefix(args: tuple[Any, ...]) -> tuple[Any, ...]:
    return tuple(f"intercepted-{a}" if isinstance(a, str) else a for a in args)


class PrefixingInterceptor(WorkflowInterceptor):
    async def execute_activity(
        self,
        activity: str,
        result_type: Type[ResultType],
        *args: Any,
        **kwargs: Unpack[ActivityOptions],
    ) -> ResultType:
        return await super().execute_activity(
            activity, result_type, *_prefix(args), **kwargs
        )

    async def execute_child_workflow(
        self,
        workflow_type: str,
        result_type: Type[ResultType],
        *args: Any,
        **kwargs: Unpack[ChildWorkflowOptions],
    ) -> ResultType:
        return await super().execute_child_workflow(
            workflow_type, result_type, *_prefix(args), **kwargs
        )


@registry.workflow
class SignalOrTimerWorkflow:
    def __init__(self) -> None:
        self.events: list[str] = []

    @workflow.signal(name="poke")
    def poke(self) -> None:
        self.events.append("signal")

    @workflow.run
    async def run(self) -> list[str]:
        await workflow.sleep(timedelta(hours=1))
        self.events.append("timer")
        await workflow.wait_condition(lambda: "signal" in self.events)
        return self.events


# --- Fixtures -------------------------------------------------------------


@pytest.fixture
async def env() -> AsyncIterator[TestWorkflowEnvironment]:
    async with TestWorkflowEnvironment(registry) as environment:
        yield environment


async def _start(
    env: TestWorkflowEnvironment, workflow_type: str, *args: Any, **options: Any
) -> WorkflowExecution:
    return await env.client.start_workflow(
        workflow_type,
        *args,
        task_list=env.task_list,
        execution_start_to_close_timeout=timedelta(days=1),
        **options,
    )


# --- Tests ----------------------------------------------------------------


async def test_start_simple_workflow(env: TestWorkflowEnvironment):
    execution = await _start(env, "EchoWorkflow", "world")
    assert await env.get_workflow_result(execution, str) == "echo: world"


async def test_upsert_search_attributes_merges(env: TestWorkflowEnvironment):
    execution = await _start(env, "UpsertSearchAttributesWorkflow")
    assert await env.get_workflow_result(execution, dict) == {
        "CustomIntField": 2,
        "CustomBoolField": True,
        "CustomKeywordField": "seattle",
    }


async def test_mutable_side_effect_reuses_unchanged_value(env: TestWorkflowEnvironment):
    execution = await _start(env, "MutableSideEffectWorkflow")
    assert await env.get_workflow_result(execution, tuple[int, int, int]) == (1, 1, 2)


async def test_real_activity_execution(env: TestWorkflowEnvironment):
    execution = await _start(env, "ActivityWorkflow", "bob")
    assert await env.get_workflow_result(execution, str) == "workflow:hello bob"


async def test_mock_activity_with_value():
    env = TestWorkflowEnvironment(registry).on_activity("greet", result="mocked!")
    async with env:
        execution = await _start(env, "ActivityWorkflow", "bob")
        assert await env.get_workflow_result(execution, str) == "workflow:mocked!"


async def test_mock_activity_with_function():
    env = TestWorkflowEnvironment(registry)
    env.on_activity("greet", fn=lambda name: f"fn:{name}")
    async with env:
        execution = await _start(env, "ActivityWorkflow", "carol")
        assert await env.get_workflow_result(execution, str) == "workflow:fn:carol"


async def test_mock_unregistered_activity():
    bare_registry = Registry()
    bare_registry.workflow(ActivityWorkflow)
    env = TestWorkflowEnvironment(bare_registry)
    env.on_activity("greet", fn=lambda name: f"fn:{name}")
    async with env:
        execution = await _start(env, "ActivityWorkflow", "dave")
        assert await env.get_workflow_result(execution, str) == "workflow:fn:dave"


async def test_unregistered_activity_fails_the_workflow():
    bare_registry = Registry()
    bare_registry.workflow(ActivityWorkflow)
    async with TestWorkflowEnvironment(bare_registry) as env:
        execution = await _start(env, "ActivityWorkflow", "bob")
        with pytest.raises(WorkflowFailure, match="Activity type not found: greet"):
            await env.get_workflow_result(execution, str)


async def test_on_activity_after_start_raises(env: TestWorkflowEnvironment):
    with pytest.raises(RuntimeError):
        env.on_activity("greet", result="late")


async def test_signal_and_query(env: TestWorkflowEnvironment):
    execution = await _start(env, "SignalWorkflow")
    assert (
        await env.client.query_workflow(
            execution.workflow_id, "", "status", result_type=str
        )
        == "pending"
    )

    await env.client.signal_workflow(execution.workflow_id, "", "approve", "yes")
    assert await env.get_workflow_result(execution, str) == "approved:yes"


async def test_signal_external_workflow(env: TestWorkflowEnvironment):
    target = await _start(env, "SignalWorkflow", workflow_id="target-1")
    await _start(env, "ExternalSignalerWorkflow", "target-1", "ext")

    assert await env.get_workflow_result(target, str) == "approved:ext"


async def test_signal_child_workflow_routes_by_id(env: TestWorkflowEnvironment):
    target = await _start(env, "SignalWorkflow", workflow_id="target-2")
    await _start(env, "ChildSignalerWorkflow", "target-2", "kid")

    assert await env.get_workflow_result(target, str) == "approved:kid"


async def test_signal_with_start(env: TestWorkflowEnvironment):
    execution = await env.client.signal_with_start_workflow(
        "SignalWorkflow",
        "approve",
        ["instant"],
        task_list=env.task_list,
        execution_start_to_close_timeout=timedelta(days=1),
    )
    assert await env.get_workflow_result(execution, str) == "approved:instant"


@pytest.mark.parametrize(
    "workflow_type, elapsed",
    [
        ("TimerWorkflow", timedelta(hours=1)),
        ("SequentialTimerWorkflow", timedelta(hours=3)),
        # Concurrent timers advance the clock to the later deadline, not the sum.
        ("ConcurrentTimerWorkflow", timedelta(hours=2)),
    ],
)
async def test_timers_advance_virtual_time(
    env: TestWorkflowEnvironment, workflow_type: str, elapsed: timedelta
):
    before = env.now()
    execution = await _start(env, workflow_type)
    assert await env.get_workflow_result(execution, str) == "done"
    # Until the test waits, virtual time also advances at wall-clock rate.
    assert elapsed <= env.now() - before < elapsed + timedelta(seconds=1)


async def test_signal_arrives_before_timer(env: TestWorkflowEnvironment):
    execution = await _start(env, "SignalOrTimerWorkflow")
    await env.client.signal_workflow(execution.workflow_id, "", "poke")

    assert await env.get_workflow_result(execution, list) == ["signal", "timer"]


async def test_sleep_fires_timers(env: TestWorkflowEnvironment):
    execution = await _start(env, "SignalOrTimerWorkflow")
    await env.sleep(timedelta(hours=2))
    await env.client.signal_workflow(execution.workflow_id, "", "poke")

    assert await env.get_workflow_result(execution, list) == ["timer", "signal"]


async def test_child_workflow(env: TestWorkflowEnvironment):
    execution = await _start(env, "ParentWorkflow", "x")
    assert await env.get_workflow_result(execution, str) == "parent:child:x"


async def test_failing_workflow(env: TestWorkflowEnvironment):
    execution = await _start(env, "FailingWorkflow")
    with pytest.raises(WorkflowFailure, match="ValueError"):
        await env.get_workflow_result(execution, str)


async def test_swallowed_fatal_decision_error_still_fails(
    env: TestWorkflowEnvironment,
):
    execution = await _start(env, "SwallowedFatalWorkflow")
    with pytest.raises(WorkflowFailure):
        await env.get_workflow_result(execution, str)


async def test_workflow_interceptor_wraps_root_and_child_workflows():
    async with TestWorkflowEnvironment(
        registry, workflow_interceptor_factory=PrefixingInterceptor
    ) as env:
        execution = await _start(env, "ParentOfActivityWorkflow", "x")

        # The parent rewrites the child's argument, then the child rewrites
        # the activity's argument.
        assert (
            await env.get_workflow_result(execution, str)
            == "workflow:hello intercepted-intercepted-x"
        )
