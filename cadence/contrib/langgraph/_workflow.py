"""Prebuilt Cadence workflow for running a LangGraph StateGraph."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from cadence import workflow
from cadence.contrib.langgraph._activities import LangGraphActivities
from cadence.contrib.langgraph._types import RunGraphRequest
from cadence.workflow import ActivityOptions, WorkflowContext

DEFAULT_ACTIVITY_OPTIONS: ActivityOptions = {
    "schedule_to_close_timeout": timedelta(hours=1),
    "start_to_close_timeout": timedelta(minutes=10),
    "heartbeat_timeout": timedelta(seconds=60),
    "retry_policy": {
        "initial_interval": timedelta(seconds=1),
        "backoff_coefficient": 2.0,
        "maximum_interval": timedelta(seconds=30),
        "maximum_attempts": 5,
        "non_retryable_error_reasons": [
            "UnsupportedInterruptError",
            "GraphRecursionError",
            "InvalidUpdateError",
            "KeyError",
            "NotImplementedError",
        ],
    },
}


class LangGraphWorkflow:
    """Prebuilt workflow that runs a LangGraph ``StateGraph`` inside an activity.

    When the graph pauses at an ``interrupt()``, the ``langgraph_pending_interrupt``
    query returns ``{"value": <prompt>}`` (and ``None`` when not paused), and the
    workflow waits for a ``langgraph_resume`` signal carrying the approval answer.
    Subclass and override ``activity_options`` to customize timeouts or the retry
    policy.
    """

    activity_options: ActivityOptions = DEFAULT_ACTIVITY_OPTIONS

    def __init__(self) -> None:
        self._pending: dict[str, Any] | None = None
        self._answers: list[Any] = []

    @workflow.run
    async def run(self, graph: str, input: Any) -> Any:
        thread_id = WorkflowContext.get().info().workflow_id
        request = RunGraphRequest(
            graph=graph,
            thread_id=thread_id,
            input=input,
        )
        while True:
            result = await LangGraphActivities.run_graph.with_options(
                **self.activity_options
            ).execute(request)
            if result.snapshot is None:
                return result.output

            self._pending = {"value": result.interrupt}
            await workflow.wait_condition(lambda: len(self._answers) > 0)
            answer = self._answers.pop(0)
            self._pending = None
            request = RunGraphRequest(
                graph=graph,
                thread_id=thread_id,
                snapshot=result.snapshot,
                resume=answer,
            )

    @workflow.signal(name="langgraph_resume")
    def resume(self, answer: Any) -> None:
        self._answers.append(answer)

    @workflow.query(name="langgraph_pending_interrupt")
    def pending_interrupt(self) -> dict[str, Any] | None:
        return self._pending
