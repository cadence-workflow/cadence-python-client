import asyncio
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from typing import Any, Type, Unpack

import pytest

from cadence import workflow
from cadence._internal.workflow.deterministic_event_loop import (
    FatalDecisionError,
    fail_decision,
)
from cadence.testing import TestWorkflowEnvironment
from cadence.worker import Registry
from cadence.workflow import (
    ActivityOptions,
    ChildWorkflowFuture,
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
class NowWorkflow:
    @workflow.run
    async def run(self) -> list[float]:
        times = [workflow.now().timestamp(), asyncio.get_running_loop().time()]
        await workflow.sleep(timedelta(hours=1))
        return times + [workflow.now().timestamp()]


@registry.workflow
class AsyncioSleepWorkflow:
    @workflow.run
    async def run(self) -> str:
        await asyncio.sleep(3600)
        return "done"


@registry.workflow
class AsyncioTimeoutWorkflow:
    @workflow.run
    async def run(self) -> str:
        try:
            await asyncio.wait_for(workflow.wait_condition(lambda: False), 3600)
            return "completed"
        except TimeoutError:
            return "timed out"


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


@registry.workflow
class ParentOfTimerWorkflow:
    @workflow.run
    async def run(self) -> str:
        return await workflow.execute_child_workflow(
            "TimerWorkflow",
            str,
            execution_start_to_close_timeout=timedelta(hours=2),
        )


def _prefix(args: tuple[Any, ...]) -> tuple[Any, ...]:
    return tuple(f"intercepted-{a}" if isinstance(a, str) else a for a in args)


class HalvingTimerInterceptor(WorkflowInterceptor):
    async def start_timer(self, duration: timedelta) -> None:
        await super().start_timer(duration / 2)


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

    async def start_child_workflow(
        self,
        workflow_type: str,
        result_type: Type[ResultType],
        *args: Any,
        **kwargs: Unpack[ChildWorkflowOptions],
    ) -> ChildWorkflowFuture[ResultType]:
        return await super().start_child_workflow(
            workflow_type, result_type, *_prefix(args), **kwargs
        )


# --- Fixtures -------------------------------------------------------------


@pytest.fixture
def env() -> Iterator[TestWorkflowEnvironment]:
    environment = TestWorkflowEnvironment(registry)
    yield environment
    environment.close()


# --- Tests ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_client_is_client_interface(env: TestWorkflowEnvironment):
    from cadence.client import Client

    assert isinstance(env.client, Client)


@pytest.mark.asyncio
async def test_start_simple_workflow(env: TestWorkflowEnvironment):
    execution = await env.client.start_workflow("EchoWorkflow", "world", task_list="tl")
    assert execution.workflow_id
    assert execution.run_id
    assert env.is_workflow_completed(execution.workflow_id)
    assert env.get_workflow_result(str, execution.workflow_id) == "echo: world"


@pytest.mark.asyncio
async def test_upsert_search_attributes_merges(env: TestWorkflowEnvironment):
    execution = await env.client.start_workflow(
        "UpsertSearchAttributesWorkflow", task_list="tl"
    )
    assert env.get_workflow_result(dict, execution.workflow_id) == {
        "CustomIntField": 2,
        "CustomBoolField": True,
        "CustomKeywordField": "seattle",
    }


@pytest.mark.asyncio
async def test_mutable_side_effect_reuses_unchanged_value(env: TestWorkflowEnvironment):
    execution = await env.client.start_workflow(
        "MutableSideEffectWorkflow", task_list="tl"
    )

    assert env.get_workflow_result(tuple[int, int, int], execution.workflow_id) == (
        1,
        1,
        2,
    )


@pytest.mark.asyncio
async def test_real_activity_execution(env: TestWorkflowEnvironment):
    await env.client.start_workflow("ActivityWorkflow", "bob", task_list="tl")
    assert env.get_workflow_result(str) == "workflow:hello bob"


@pytest.mark.asyncio
async def test_mock_activity_with_value(env: TestWorkflowEnvironment):
    env.on_activity("greet", result="mocked!")
    await env.client.start_workflow("ActivityWorkflow", "bob", task_list="tl")
    assert env.get_workflow_result(str) == "workflow:mocked!"


@pytest.mark.asyncio
async def test_mock_activity_with_function(env: TestWorkflowEnvironment):
    env.on_activity("greet", fn=lambda name: f"fn:{name}")
    await env.client.start_workflow("ActivityWorkflow", "carol", task_list="tl")
    assert env.get_workflow_result(str) == "workflow:fn:carol"


@pytest.mark.asyncio
async def test_unmocked_activity_raises():
    # A registry without the "greet" activity registered.
    bare_registry = Registry()
    bare_registry.workflow(ActivityWorkflow)
    with TestWorkflowEnvironment(bare_registry) as env:
        await env.client.start_workflow("ActivityWorkflow", "bob", task_list="tl")
        error = env.get_workflow_error()
        assert isinstance(error, KeyError)


@pytest.mark.asyncio
async def test_signal_and_query(env: TestWorkflowEnvironment):
    execution = await env.client.start_workflow("SignalWorkflow", task_list="tl")
    # Workflow is blocked waiting for the signal.
    assert not env.is_workflow_completed(execution.workflow_id)
    assert (
        await env.client.query_workflow(
            execution.workflow_id, "", "status", result_type=str
        )
        == "pending"
    )

    await env.client.signal_workflow(execution.workflow_id, "", "approve", "yes")
    assert env.is_workflow_completed(execution.workflow_id)
    assert env.get_workflow_result(str, execution.workflow_id) == "approved:yes"


@pytest.mark.asyncio
async def test_signal_external_workflow(env: TestWorkflowEnvironment):
    await env.client.start_workflow(
        "SignalWorkflow", task_list="tl", workflow_id="target-1"
    )
    assert not env.is_workflow_completed("target-1")

    await env.client.start_workflow(
        "ExternalSignalerWorkflow", "target-1", "ext", task_list="tl"
    )

    assert env.is_workflow_completed("target-1")
    assert env.get_workflow_result(str, "target-1") == "approved:ext"


@pytest.mark.asyncio
async def test_signal_child_workflow_routes_by_id(env: TestWorkflowEnvironment):
    await env.client.start_workflow(
        "SignalWorkflow", task_list="tl", workflow_id="target-2"
    )
    assert not env.is_workflow_completed("target-2")

    await env.client.start_workflow(
        "ChildSignalerWorkflow", "target-2", "kid", task_list="tl"
    )

    assert env.is_workflow_completed("target-2")
    assert env.get_workflow_result(str, "target-2") == "approved:kid"


@pytest.mark.asyncio
async def test_child_timer_advances_shared_clock(env: TestWorkflowEnvironment):
    before = env.now()
    await env.client.start_workflow("ParentOfTimerWorkflow", task_list="tl")

    assert env.get_workflow_result(str) == "done"
    assert env.now() - before == timedelta(hours=1)


@pytest.mark.asyncio
async def test_signal_external_unknown_workflow_is_dropped(
    env: TestWorkflowEnvironment,
):
    # Signaling a non-existent workflow id should not raise.
    execution = await env.client.start_workflow(
        "ExternalSignalerWorkflow", "does-not-exist", "x", task_list="tl"
    )
    assert env.is_workflow_completed(execution.workflow_id)
    assert env.get_workflow_result(str, execution.workflow_id) == "signaled"


@pytest.mark.asyncio
async def test_signal_with_start(env: TestWorkflowEnvironment):
    execution = await env.client.signal_with_start_workflow(
        "SignalWorkflow",
        "approve",
        ["instant"],
        task_list="tl",
    )
    assert env.is_workflow_completed(execution.workflow_id)
    assert env.get_workflow_result(str, execution.workflow_id) == "approved:instant"


@pytest.mark.asyncio
async def test_timer_advances_virtual_clock(env: TestWorkflowEnvironment):
    before = env.now()
    await env.client.start_workflow("TimerWorkflow", task_list="tl")
    assert env.get_workflow_result(str) == "done"
    assert env.now() - before == timedelta(hours=1)


@pytest.mark.asyncio
async def test_now_follows_virtual_clock():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    with TestWorkflowEnvironment(registry, start_time=start) as env:
        await env.client.start_workflow("NowWorkflow", task_list="tl")
        assert env.get_workflow_result(list[float]) == [
            start.timestamp(),
            start.timestamp(),
            (start + timedelta(hours=1)).timestamp(),
        ]


@pytest.mark.asyncio
async def test_asyncio_sleep_advances_virtual_clock(env: TestWorkflowEnvironment):
    before = env.now()
    await env.client.start_workflow("AsyncioSleepWorkflow", task_list="tl")
    assert env.get_workflow_result(str) == "done"
    assert env.now() - before == timedelta(hours=1)


@pytest.mark.asyncio
async def test_asyncio_timeout_fires(env: TestWorkflowEnvironment):
    before = env.now()
    await env.client.start_workflow("AsyncioTimeoutWorkflow", task_list="tl")
    assert env.get_workflow_result(str) == "timed out"
    assert env.now() - before == timedelta(hours=1)


@pytest.mark.asyncio
async def test_sequential_timers_sum(env: TestWorkflowEnvironment):
    before = env.now()
    await env.client.start_workflow("SequentialTimerWorkflow", task_list="tl")
    assert env.get_workflow_result(str) == "done"
    assert env.now() - before == timedelta(hours=3)


@pytest.mark.asyncio
async def test_concurrent_timers_advance_to_max(env: TestWorkflowEnvironment):
    # Two sleeps fired concurrently should advance the clock to the later
    # deadline (2h), not the additive sum (3h).
    before = env.now()
    await env.client.start_workflow("ConcurrentTimerWorkflow", task_list="tl")
    assert env.get_workflow_result(str) == "done"
    assert env.now() - before == timedelta(hours=2)


@pytest.mark.asyncio
async def test_child_workflow(env: TestWorkflowEnvironment):
    await env.client.start_workflow("ParentWorkflow", "x", task_list="tl")
    assert env.get_workflow_result(str) == "parent:child:x"


@pytest.mark.asyncio
async def test_failing_workflow(env: TestWorkflowEnvironment):
    await env.client.start_workflow("FailingWorkflow", task_list="tl")
    assert env.is_workflow_completed()
    error = env.get_workflow_error()
    assert isinstance(error, ValueError)
    with pytest.raises(ValueError):
        env.get_workflow_result()


@pytest.mark.asyncio
async def test_swallowed_fatal_decision_error_still_fails(
    env: TestWorkflowEnvironment,
):
    await env.client.start_workflow("SwallowedFatalWorkflow", task_list="tl")
    assert env.is_workflow_completed()
    assert isinstance(env.get_workflow_error(), FatalDecisionError)


@pytest.mark.asyncio
async def test_context_manager_closes():
    with TestWorkflowEnvironment(registry) as env:
        await env.client.start_workflow("EchoWorkflow", "ctx", task_list="tl")
        assert env.get_workflow_result(str) == "echo: ctx"


@pytest.mark.asyncio
async def test_workflow_interceptor_wraps_root_and_child_workflows():
    with TestWorkflowEnvironment(
        registry, workflow_interceptor_factory=PrefixingInterceptor
    ) as env:
        assert env.client.workflow_interceptor_factory is PrefixingInterceptor

        await env.client.start_workflow("ParentOfActivityWorkflow", "x", task_list="tl")

        # The parent rewrites the child's argument, then the child rewrites
        # the activity's argument.
        assert (
            env.get_workflow_result(str) == "workflow:hello intercepted-intercepted-x"
        )


@pytest.mark.asyncio
async def test_workflow_interceptor_intercepts_timers():
    with TestWorkflowEnvironment(
        registry, workflow_interceptor_factory=HalvingTimerInterceptor
    ) as env:
        before = env.now()
        await env.client.start_workflow("TimerWorkflow", task_list="tl")
        assert env.get_workflow_result(str) == "done"
        assert env.now() - before == timedelta(minutes=30)

        await env.client.start_workflow("AsyncioSleepWorkflow", task_list="tl")
        assert env.get_workflow_result(str) == "done"
        assert env.now() - before == timedelta(minutes=60)
