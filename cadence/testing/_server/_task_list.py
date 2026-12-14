"""Scheduled tasks on a task list, and who is long-polling it."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from cadence.api.v1.query_pb2 import WorkflowQuery, WorkflowQueryResult
from cadence.api.v1.tasklist_pb2 import TASK_LIST_TYPE_DECISION, TaskListType

if TYPE_CHECKING:
    from cadence.testing._server._execution import Execution


@dataclass
class PendingQuery:
    """A query from QueryWorkflow"""

    id: int
    execution: Execution
    query: WorkflowQuery
    # Done once answered, or once the caller gives up, which makes it stale.
    future: asyncio.Future[WorkflowQueryResult]
    # Set once a poller receives the query task.
    started: asyncio.Event = field(default_factory=asyncio.Event)


# A scheduled decision or activity as (run, id of its scheduled event), or a query.
Task = tuple["Execution", int] | PendingQuery


class TaskList:
    def __init__(self, type: TaskListType) -> None:
        self.type = type
        # Tasks in the order they were added. Entries go stale when the task
        # stops waiting, and pop() and empty() drop them.
        self._tasks: deque[Task] = deque()
        self._pollers = 0
        # Task lists are created lazily on first use, which counts as seeing a
        # poller: the worker may still be starting up.
        self._last_poll_end = time.monotonic()

    def add_task(self, task: Task) -> None:
        self._tasks.append(task)

    def pop(self) -> Task | None:
        """Remove and return the first task still waiting, if any."""
        self._drop_stale()
        return self._tasks.popleft() if self._tasks else None

    def empty(self) -> bool:
        """Whether no task is still waiting."""
        self._drop_stale()
        return not self._tasks

    def _drop_stale(self) -> None:
        while self._tasks and not self._live(self._tasks[0]):
            self._tasks.popleft()

    def _live(self, task: Task) -> bool:
        if isinstance(task, PendingQuery):
            return not task.future.done()
        ex, scheduled_event_id = task
        if self.type == TASK_LIST_TYPE_DECISION:
            return ex.is_decision_scheduled(scheduled_event_id)
        return ex.scheduled_activity(scheduled_event_id) is not None

    def last_poller_seen(self) -> float:
        return time.monotonic() if self._pollers else self._last_poll_end

    @contextlib.contextmanager
    def polling(self) -> Iterator[None]:
        """Count a poller for the duration of the block."""
        self._pollers += 1
        try:
            yield
        finally:
            self._pollers -= 1
            self._last_poll_end = time.monotonic()
