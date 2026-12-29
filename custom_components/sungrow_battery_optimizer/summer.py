"""The summer limit: a lower maximum battery level in the sunny months, to spare the battery.

A battery ages faster while it sits full, and in summer it would be full most of the day. The
highest level goes down evenly from 100% on 1 March to 80% on 1 June, stays there until
1 September, and is back at 100% on 1 December. Six months later south of the equator.

The battery's own electronics balance the cells near 100%. So once it's 12 days since the battery
was full, the limit is lifted until it has been full for an hour, and for the rest of that day.

Pure Python, no Home Assistant imports.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any

FULL = 100
SUMMER_LEVEL = 80
BALANCE_DAYS = 12  # two to three times a month
BALANCE_MINUTES = 60  # at the top before the cells count as balanced


def season_level(day: date, *, southern: bool = False) -> int:
    """The highest battery level (%) for a day, without the days for balancing."""
    month = (day.month + 5) % 12 + 1 if southern else day.month
    # Any year without a leap day will do; day 28 is close enough in the shifted months.
    d = date(2001, month, min(day.day, 28) if month == 2 or southern else day.day)
    down, low, up, end = date(2001, 3, 1), date(2001, 6, 1), date(2001, 9, 1), date(2001, 12, 1)
    if d < down or d >= end:
        return FULL
    if d < low:
        part = (d - down) / (low - down)
    elif d < up:
        part = 1.0
    else:
        part = (end - d) / (end - up)
    return round(FULL - (FULL - SUMMER_LEVEL) * part)


def _date(value: Any) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


@dataclass
class SummerLimit:
    """The switch, and when the battery was last full."""

    on: bool = False
    southern: bool = False
    last_full: date | None = None
    since: date | None = None  # turned on: the days to the first balancing count from here
    _day: date | None = field(default=None, repr=False)
    _minutes: int = field(default=0, repr=False)

    def load(self, data: Mapping[str, Any] | None) -> None:
        """From storage."""
        data = data or {}
        self.on = bool(data.get("on", False))
        self.last_full = _date(data.get("last_full"))
        self.since = _date(data.get("since"))

    def as_dict(self) -> dict[str, Any]:
        """For storage."""
        return {
            "on": self.on,
            "last_full": self.last_full.isoformat() if self.last_full else None,
            "since": self.since.isoformat() if self.since else None,
        }

    def turn(self, on: bool, today: date) -> None:
        """The switch."""
        if on and not self.on:
            self.since = today
        self.on = on

    def balancing(self, day: date, today: date) -> bool:
        """The limit is lifted on ``day`` (today or later) to balance the cells, as known today."""
        if not self.on or season_level(day, southern=self.southern) >= FULL:
            return False
        last = max((d for d in (self.last_full, self.since) if d), default=today)
        if day == today:
            done_today = self.last_full == today and (self.since is None or self.since < today)
            return done_today or (today - last).days >= BALANCE_DAYS
        if (today - last).days >= BALANCE_DAYS:
            last = today  # plan on it getting full today
        return (day - last).days >= BALANCE_DAYS

    def level(self, day: date, today: date) -> int:
        """The highest battery level (%) for ``day``."""
        if not self.on or self.balancing(day, today):
            return FULL
        return season_level(day, southern=self.southern)

    def sample(self, today: date, full: bool) -> bool:
        """Every minute, also while off. True when the battery has now been full long enough today."""
        if self._day != today:
            self._day, self._minutes = today, 0
        if not full or self.last_full == today:
            return False
        self._minutes += 1
        if self._minutes < BALANCE_MINUTES:
            return False
        self.last_full = today
        return True
