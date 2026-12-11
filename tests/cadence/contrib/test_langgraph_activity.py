"""Unit tests for LangGraphActivities recovery rules and LangGraphWorkflow."""

from __future__ import annotations

from typing import Annotated, Any, TypedDict

import pytest

pytest.importorskip("langgraph")

from langgraph.graph import END, START, StateGraph  # noqa: E402
from langgraph.types import interrupt  # noqa: E402

from cadence import Registry  # noqa: E402
from cadence.contrib.langgraph import (  # noqa: E402
    HeartbeatProgress,
    LangGraphActivities,
    LangGraphWorkflow,
    RunGraphRequest,
    RunGraphResult,
    UnsupportedInterruptError,
)
from cadence.testing import TestActivityEnvironment, TestWorkflowEnvironment  # noqa: E402


class _TwoStepState(TypedDict):
    text: str


class _ApprovalState(TypedDict):
    text: str
    approved: Any


def _build_two_step_graph(
    counts: dict[str, int],
    *,
    fail_second_once: bool = False,
) -> StateGraph[Any, Any, Any, Any]:
    def first(state: _TwoStepState) -> dict[str, str]:
        counts["first"] += 1
        return {"text": state["text"] + "->first"}

    def second(state: _TwoStepState) -> dict[str, str]:
        counts["second"] += 1
        if fail_second_once and counts["second"] == 1:
            raise RuntimeError("simulated crash during second")
        return {"text": state["text"] + "->second"}

    builder = StateGraph(_TwoStepState)
    builder.add_node("first", first)
    builder.add_node("second", second)
    builder.add_edge(START, "first")
    builder.add_edge("first", "second")
    builder.add_edge("second", END)
    return builder


def _build_approval_graph(
    counts: dict[str, int],
    *,
    fail_finalize_once: bool = False,
) -> StateGraph[Any, Any, Any, Any]:
    def prepare(state: _ApprovalState) -> dict[str, str]:
        counts["prepare"] += 1
        return {"text": state["text"] + ":prepared"}

    def approve(state: _ApprovalState) -> dict[str, Any]:
        counts["approve"] += 1
        decision = interrupt({"prompt": f"Approve {state['text']}?"})
        return {"approved": decision}

    def finalize(state: _ApprovalState) -> dict[str, str]:
        counts["finalize"] += 1
        if fail_finalize_once and counts["finalize"] == 1:
            raise RuntimeError("simulated crash during finalize")
        return {"text": f"{state['text']}:done({state['approved']})"}

    builder = StateGraph(_ApprovalState)
    builder.add_node("prepare", prepare)
    builder.add_node("approve", approve)
    builder.add_node("finalize", finalize)
    builder.add_edge(START, "prepare")
    builder.add_edge("prepare", "approve")
    builder.add_edge("approve", "finalize")
    builder.add_edge("finalize", END)
    return builder


async def test_activity_recovers_from_heartbeat_without_rerunning_first_node() -> None:
    counts = {"first": 0, "second": 0}
    activities = LangGraphActivities(
        graphs={"two_step": _build_two_step_graph(counts, fail_second_once=True)}
    )
    registry = Registry()
    registry.register_activities(activities)

    request = RunGraphRequest(
        graph="two_step",
        thread_id="wf-recover-1",
        input={"text": "start"},
    )

    env1 = TestActivityEnvironment(registry=registry)
    with pytest.raises(RuntimeError, match="simulated crash during second"):
        await env1.execute_activity(activities.run_graph, request)

    assert counts == {"first": 1, "second": 1}
    assert env1.heartbeat_count >= 2
    hb_snapshot, hb_progress = env1.get_heartbeat_details(str, HeartbeatProgress)
    assert isinstance(hb_snapshot, str) and hb_snapshot
    assert isinstance(hb_progress, HeartbeatProgress)
    assert hb_progress.step == 1

    # Simulate Cadence retrying the activity with the last heartbeat details.
    env2 = TestActivityEnvironment(registry=registry)
    env2.set_heartbeat_details(hb_snapshot, hb_progress)
    result: RunGraphResult = await env2.execute_activity(activities.run_graph, request)

    assert result.snapshot is None
    assert result.output == {"text": "start->first->second"}
    assert counts == {"first": 1, "second": 2}


async def test_activity_retry_during_approval_run_preserves_and_does_not_reuse_answer() -> (
    None
):
    counts = {"prepare": 0, "approve": 0, "finalize": 0}
    activities = LangGraphActivities(
        graphs={"approval": _build_approval_graph(counts, fail_finalize_once=True)}
    )
    registry = Registry()
    registry.register_activities(activities)

    # First activity run: pauses at approve.
    env_pause = TestActivityEnvironment(registry=registry)
    paused: RunGraphResult = await env_pause.execute_activity(
        activities.run_graph,
        RunGraphRequest(
            graph="approval",
            thread_id="wf-approval-retry",
            input={"text": "order-1", "approved": None},
        ),
    )
    assert paused.snapshot is not None
    assert paused.interrupt == {"prompt": "Approve order-1:prepared?"}
    assert counts == {"prepare": 1, "approve": 1, "finalize": 0}

    resume_request = RunGraphRequest(
        graph="approval",
        thread_id="wf-approval-retry",
        snapshot=paused.snapshot,
        resume=False,
    )

    # Approval node completes and heartbeats, then finalize crashes.
    # On retry, approve must NOT re-run and the answer must NOT be reused.
    env_crash = TestActivityEnvironment(registry=registry)
    with pytest.raises(RuntimeError, match="simulated crash during finalize"):
        await env_crash.execute_activity(activities.run_graph, resume_request)

    assert counts == {"prepare": 1, "approve": 2, "finalize": 1}
    hb_snapshot, hb_progress = env_crash.get_heartbeat_details(str, HeartbeatProgress)
    assert isinstance(hb_snapshot, str) and hb_snapshot

    env_retry = TestActivityEnvironment(registry=registry)
    env_retry.set_heartbeat_details(hb_snapshot, hb_progress)
    res_retry: RunGraphResult = await env_retry.execute_activity(
        activities.run_graph, resume_request
    )
    assert res_retry.snapshot is None
    assert res_retry.output == {
        "text": "order-1:prepared:done(False)",
        "approved": False,
    }
    # prepare never re-ran, approve did not re-run on retry, only finalize re-ran.
    assert counts == {"prepare": 1, "approve": 2, "finalize": 2}


async def test_activity_rejects_parallel_and_second_interrupts() -> None:
    class _ParallelState(TypedDict):
        a: str
        b: str

    def branch_a(state: _ParallelState) -> dict[str, str]:
        return {"a": str(interrupt("ask-a"))}

    def branch_b(state: _ParallelState) -> dict[str, str]:
        return {"b": str(interrupt("ask-b"))}

    parallel = StateGraph(_ParallelState)
    parallel.add_node("branch_a", branch_a)
    parallel.add_node("branch_b", branch_b)
    parallel.add_edge(START, "branch_a")
    parallel.add_edge(START, "branch_b")
    parallel.add_edge("branch_a", END)
    parallel.add_edge("branch_b", END)

    def second_ask(state: _TwoStepState) -> dict[str, str]:
        first = interrupt("first-q")
        second = interrupt(f"second-q-{first}")
        return {"text": f"{first}:{second}"}

    sequential = StateGraph(_TwoStepState)
    sequential.add_node("second_ask", second_ask)
    sequential.add_edge(START, "second_ask")
    sequential.add_edge("second_ask", END)

    activities = LangGraphActivities(
        graphs={"parallel": parallel, "sequential": sequential}
    )
    registry = Registry()
    registry.register_activities(activities)
    env = TestActivityEnvironment(registry=registry)

    with pytest.raises(UnsupportedInterruptError, match="at most one pending"):
        await env.execute_activity(
            activities.run_graph,
            RunGraphRequest(
                graph="parallel", thread_id="wf-par", input={"a": "", "b": ""}
            ),
        )

    paused: RunGraphResult = await env.execute_activity(
        activities.run_graph,
        RunGraphRequest(graph="sequential", thread_id="wf-seq", input={"text": ""}),
    )
    assert paused.interrupt == "first-q"
    assert paused.snapshot is not None

    with pytest.raises(UnsupportedInterruptError, match="Only one approval"):
        await env.execute_activity(
            activities.run_graph,
            RunGraphRequest(
                graph="sequential",
                thread_id="wf-seq",
                snapshot=paused.snapshot,
                resume="ans-1",
            ),
        )

    with pytest.raises(KeyError, match="Unknown LangGraph graph"):
        await env.execute_activity(
            activities.run_graph,
            RunGraphRequest(graph="missing", thread_id="wf-missing", input={}),
        )


async def test_workflow_in_memory_approval_and_falsy_resume() -> None:
    # TestWorkflowEnvironment runs inline activities on DeterministicEventLoop,
    # which forbids run_in_executor; async nodes avoid executor dispatch here.
    async def prepare(state: _ApprovalState) -> dict[str, str]:
        return {"text": state["text"] + ":prepared"}

    async def approve(state: _ApprovalState) -> dict[str, Any]:
        decision = interrupt({"prompt": f"Approve {state['text']}?"})
        return {"approved": decision}

    async def finalize(state: _ApprovalState) -> dict[str, str]:
        return {"text": f"{state['text']}:done({state['approved']})"}

    builder = StateGraph(_ApprovalState)
    builder.add_node("prepare", prepare)
    builder.add_node("approve", approve)
    builder.add_node("finalize", finalize)
    builder.add_edge(START, "prepare")
    builder.add_edge("prepare", "approve")
    builder.add_edge("approve", "finalize")
    builder.add_edge("finalize", END)

    registry = Registry()
    registry.register_activities(LangGraphActivities(graphs={"approval": builder}))
    registry.workflow(LangGraphWorkflow)

    env = TestWorkflowEnvironment(registry)
    execution = await env.client.start_workflow(
        "LangGraphWorkflow",
        "approval",
        {"text": "order-2", "approved": None},
        task_list="tl",
    )
    assert not env.is_workflow_completed(execution.workflow_id)
    pending = await env.client.query_workflow(
        execution.workflow_id,
        "",
        "langgraph_pending_interrupt",
        result_type=dict,
    )
    assert pending == {"value": {"prompt": "Approve order-2:prepared?"}}

    await env.client.signal_workflow(
        execution.workflow_id, "", "langgraph_resume", False
    )
    assert env.is_workflow_completed(execution.workflow_id)
    result = env.get_workflow_result(dict, execution.workflow_id)
    assert result == {
        "text": "order-2:prepared:done(False)",
        "approved": False,
    }


async def test_workflow_pending_interrupt_distinguishes_none_payload() -> None:
    async def wait_step(state: _ApprovalState) -> dict[str, Any]:
        return {"approved": interrupt(None)}

    builder = StateGraph(_ApprovalState)
    builder.add_node("wait_step", wait_step)
    builder.add_edge(START, "wait_step")
    builder.add_edge("wait_step", END)

    registry = Registry()
    registry.register_activities(LangGraphActivities(graphs={"none_prompt": builder}))
    registry.workflow(LangGraphWorkflow)

    env = TestWorkflowEnvironment(registry)
    execution = await env.client.start_workflow(
        "LangGraphWorkflow",
        "none_prompt",
        {"text": "order-3", "approved": None},
        task_list="tl",
    )
    assert not env.is_workflow_completed(execution.workflow_id)
    pending = await env.client.query_workflow(
        execution.workflow_id,
        "",
        "langgraph_pending_interrupt",
        result_type=dict,
    )
    assert pending == {"value": None}

    await env.client.signal_workflow(
        execution.workflow_id, "", "langgraph_resume", "go"
    )
    assert env.is_workflow_completed(execution.workflow_id)
    assert env.get_workflow_result(dict, execution.workflow_id) == {
        "text": "order-3",
        "approved": "go",
    }


async def test_activity_preserves_restricted_output_schema() -> None:
    class _FullState(TypedDict):
        answer: str
        secret: str

    class _PublicOutput(TypedDict):
        answer: str

    builder = StateGraph(_FullState, output_schema=_PublicOutput)
    builder.add_node(
        "compute",
        lambda state: {"answer": f"ok:{state['answer']}", "secret": "internal-token"},
    )
    builder.add_edge(START, "compute")
    builder.add_edge("compute", END)

    activities = LangGraphActivities(graphs={"restricted": builder})
    registry = Registry()
    registry.register_activities(activities)
    request = RunGraphRequest(
        graph="restricted",
        thread_id="wf-restricted-out",
        input={"answer": "42", "secret": "seed"},
    )

    env = TestActivityEnvironment(registry=registry)
    res: RunGraphResult = await env.execute_activity(activities.run_graph, request)
    assert res.snapshot is None
    assert res.output == {"answer": "ok:42"}


async def test_activity_rejects_delta_channel() -> None:
    delta_channel_cls = pytest.importorskip("langgraph.channels").DeltaChannel

    def _reducer(acc: Any, updates: Any) -> list[int]:
        out = list(acc) if acc else []
        for u in updates:
            out.extend(u)
        return out

    _DeltaState = TypedDict(
        "_DeltaState",
        {"items": Annotated[list[int], delta_channel_cls(_reducer, list[int])]},
    )

    builder: StateGraph[Any, Any, Any, Any] = StateGraph(_DeltaState)
    builder.add_node("n1", lambda s: {"items": [1, 2]})
    builder.add_node("n2", lambda s: {"items": [3]})
    builder.add_edge(START, "n1")
    builder.add_edge("n1", "n2")
    builder.add_edge("n2", END)

    activities = LangGraphActivities(graphs={"delta": builder})
    registry = Registry()
    registry.register_activities(activities)
    env = TestActivityEnvironment(registry=registry)

    with pytest.raises(NotImplementedError, match="DeltaChannel"):
        await env.execute_activity(
            activities.run_graph,
            RunGraphRequest(graph="delta", thread_id="wf-delta", input={"items": []}),
        )


@pytest.mark.parametrize("payload", [None, {}])
async def test_activity_approval_handles_all_json_payloads(payload: Any) -> None:
    class _SingleInterruptState(TypedDict):
        received: Any

    builder = StateGraph(_SingleInterruptState)
    builder.add_node("ask", lambda s: {"received": interrupt("confirm?")})
    builder.add_edge(START, "ask")
    builder.add_edge("ask", END)

    activities = LangGraphActivities(graphs={"ask": builder})
    registry = Registry()
    registry.register_activities(activities)
    env = TestActivityEnvironment(registry=registry)

    paused: RunGraphResult = await env.execute_activity(
        activities.run_graph,
        RunGraphRequest(
            graph="ask", thread_id="wf-payload", input={"received": "init"}
        ),
    )
    assert paused.snapshot is not None

    resumed: RunGraphResult = await env.execute_activity(
        activities.run_graph,
        RunGraphRequest(
            graph="ask",
            thread_id="wf-payload",
            snapshot=paused.snapshot,
            resume=payload,
        ),
    )
    assert resumed.snapshot is None
    assert resumed.output == {"received": payload}
