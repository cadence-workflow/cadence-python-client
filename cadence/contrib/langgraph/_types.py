"""Wire types and exceptions for the LangGraph integration."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class UnsupportedInterruptError(Exception):
    """Raised when a graph exceeds the single-approval interrupt limit."""


@dataclass
class RunGraphRequest:
    """Input payload for ``LangGraphActivities.run_graph``."""

    graph: str
    thread_id: str
    input: Any = None
    snapshot: str | None = None
    resume: Any = None


@dataclass
class RunGraphResult:
    """Result returned by ``LangGraphActivities.run_graph``.

    When ``snapshot`` is ``None``, the graph finished and ``output`` holds the
    final state values. When ``snapshot`` is set, the graph paused at a single
    interrupt whose prompt is in ``interrupt``.
    """

    output: Any = None
    interrupt: Any = None
    snapshot: str | None = None


@dataclass
class HeartbeatProgress:
    """Human-readable progress sent alongside the snapshot on each heartbeat."""

    step: int | None
    checkpoint_id: str
