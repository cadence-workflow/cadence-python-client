"""Cadence activity executing a LangGraph StateGraph with heartbeat checkpoints."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.graph import StateGraph
from langgraph.types import Command

from cadence import activity
from cadence.contrib.langgraph._saver import HeartbeatSaver
from cadence.contrib.langgraph._types import (
    HeartbeatProgress,
    RunGraphRequest,
    RunGraphResult,
    UnsupportedInterruptError,
)


class LangGraphActivities:
    """Activity bundle that executes registered LangGraph ``StateGraph`` builders."""

    def __init__(
        self,
        graphs: Mapping[str, StateGraph[Any, Any, Any, Any]],
    ) -> None:
        self._graphs = dict(graphs)

    @activity.method
    async def run_graph(self, request: RunGraphRequest) -> RunGraphResult:
        """Run a registered graph until completion or a single approval interrupt.

        On retry after a worker crash or heartbeat timeout, restores the latest
        checkpoint received by Cadence in heartbeat details. For an approval
        resume request, re-supplies ``request.resume`` only while the restored
        checkpoint still has the approval pending.
        """
        builder = self._graphs.get(request.graph)
        if builder is None:
            raise KeyError(f"Unknown LangGraph graph: {request.graph!r}")

        details = activity.heartbeat_details(str, HeartbeatProgress)
        hb_snapshot: str | None = details[0] if details and details[0] else None

        is_resume = request.snapshot is not None
        initial_snapshot = hb_snapshot if hb_snapshot is not None else request.snapshot
        saver = HeartbeatSaver.from_snapshot(initial_snapshot, heartbeat=True)
        graph = builder.compile(checkpointer=saver)
        config: RunnableConfig = {"configurable": {"thread_id": request.thread_id}}

        graph_input: Any
        if not is_resume:
            graph_input = None if hb_snapshot is not None else request.input
        else:
            restored_state = await graph.aget_state(config)
            if restored_state.interrupts:
                if len(restored_state.interrupts) > 1:
                    raise UnsupportedInterruptError(
                        "Expected at most one pending interrupt, "
                        f"got {len(restored_state.interrupts)}"
                    )
                graph_input = Command(
                    resume={restored_state.interrupts[0].id: request.resume}
                )
            else:
                graph_input = None

        output = await graph.ainvoke(graph_input, config, durability="sync")
        state = await graph.aget_state(config)
        interrupts = state.interrupts

        if len(interrupts) > 1:
            raise UnsupportedInterruptError(
                f"Expected at most one pending interrupt, got {len(interrupts)}"
            )
        if len(interrupts) == 1:
            if is_resume:
                raise UnsupportedInterruptError(
                    "Only one approval interrupt per graph execution is supported"
                )
            return RunGraphResult(
                interrupt=interrupts[0].value,
                snapshot=saver.export(),
            )

        return RunGraphResult(output=output)
