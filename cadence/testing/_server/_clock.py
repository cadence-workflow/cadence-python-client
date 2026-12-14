from __future__ import annotations

import asyncio
import heapq
import itertools
import logging
import time
import weakref
from collections.abc import Callable
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)


class VirtualTimer:
    def __init__(self, fire_at: datetime, callback: Callable[[], None]) -> None:
        self.fire_at = fire_at
        self.callback: Callable[[], None] | None = callback

    @property
    def cancelled(self) -> bool:
        return self.callback is None

    def cancel(self) -> None:
        self.callback = None


class Clock:
    """Virtual time that is either frozen or advancing at wall-clock rate.

    Holds timers on virtual time, ordered by ``(fire_at, creation order)``, and
    timers on wall time. Timer callbacks don't wake the scheduler: whatever
    state they change does. ``on_new_timer`` runs whenever an added virtual
    timer becomes the earliest one, so the scheduler can shorten its sleep.
    """

    def __init__(self, start: datetime, on_new_timer: Callable[[], None]) -> None:
        self._base = start
        self._mono_base: float | None = None
        self._on_new_timer = on_new_timer
        self._timers: list[tuple[datetime, int, VirtualTimer]] = []
        self._seq = itertools.count()
        # Weak, so handles drop out once they fire or are cancelled.
        self._wall_timers: weakref.WeakSet[asyncio.TimerHandle] = weakref.WeakSet()

    @property
    def running(self) -> bool:
        return self._mono_base is not None

    def now(self) -> datetime:
        if self._mono_base is None:
            return self._base
        return self._base + timedelta(seconds=time.monotonic() - self._mono_base)

    def set_running(self, running: bool) -> None:
        if running == self.running:
            return
        self._base = self.now()
        self._mono_base = time.monotonic() if running else None

    def advance_to(self, when: datetime) -> None:
        """Move time forward to ``when``. Time never moves backward."""
        if when <= self.now():
            return
        self._base = when
        if self._mono_base is not None:
            self._mono_base = time.monotonic()

    def call_at(self, fire_at: datetime, callback: Callable[[], None]) -> VirtualTimer:
        """Run ``callback`` once virtual time reaches ``fire_at``."""
        timer = VirtualTimer(fire_at, callback)
        heapq.heappush(self._timers, (fire_at, next(self._seq), timer))
        if self._peek() is timer:
            self._on_new_timer()
        return timer

    def call_later_wall(
        self, seconds: float, callback: Callable[[], None]
    ) -> asyncio.TimerHandle:
        """Run ``callback`` after ``seconds`` of wall-clock time."""
        handle = asyncio.get_running_loop().call_later(seconds, callback)
        self._wall_timers.add(handle)
        return handle

    def cancel_wall_timers(self) -> None:
        for handle in list(self._wall_timers):
            handle.cancel()

    def next_timer_at(self) -> datetime | None:
        timer = self._peek()
        return None if timer is None else timer.fire_at

    def fire_due_timers(self) -> None:
        while (timer := self._peek()) is not None and timer.fire_at <= self.now():
            heapq.heappop(self._timers)
            callback, timer.callback = timer.callback, None
            assert callback is not None
            try:
                callback()
            except Exception:
                logger.exception("Test server timer callback failed")

    def _peek(self) -> VirtualTimer | None:
        while self._timers and self._timers[0][2].cancelled:
            heapq.heappop(self._timers)
        return self._timers[0][2] if self._timers else None
