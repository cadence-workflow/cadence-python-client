from datetime import datetime, timezone

_EPOCH = datetime.fromtimestamp(0, tz=timezone.utc)


class WorkflowClock:
    """Deterministic workflow time."""

    def __init__(self, start: datetime | None = None) -> None:
        self._now = start or _EPOCH

    def now(self) -> datetime:
        return self._now

    def advance_to(self, when: datetime) -> None:
        if when > self._now:
            self._now = when
