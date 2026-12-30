"""Carries out a plan: when to start and stop grid charges, and the discharge limit.

- Grid charge: start a planned window's charge at its power, stop at the window's end or once
  the battery level reaches the window's target, and carry a charge straight into a window that
  starts as it ends without a stop in between.
- Discharge limit: the plan's limit for the current quarter, 10 W (hold) while a car charges,
  full power without a plan for the quarter.
- Export limit: limit export to 0 W while the export price is at or below a threshold (default
  0.02), so surplus solar isn't paid away.
- Main fuse: a charge never gets more power than the fuse leaves, whatever the plan says.
- Writes: send a changed value, re-send it at most once a minute until the inverter reads it
  back, give up after 15 minutes, never re-send a confirmed value.

Pure Python, no Home Assistant imports.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any

from .optimizer import QUARTER_MS
from .planner import HOLD_W, ChargeWindow, Plan

PLAN_MAX_AGE_MS = 30 * 60 * 1000
RESEND_MS = 50 * 1000
GIVE_UP_MS = 15 * 60 * 1000
RAISE_AFTER_MS = 5 * 60 * 1000
FUSE_STEP_W = 100
ALMOST_DONE_MS = 5 * 60 * 1000


@dataclass
class ChargeState:
    """A grid charge this integration started."""

    start: int
    end: int
    target_level: int
    power_w: int
    max_price: float

    @classmethod
    def from_window(cls, w: ChargeWindow) -> ChargeState:
        """From a planned window."""
        return cls(w.start, w.end, w.target_level, w.power_w, w.max_price)

    def as_dict(self) -> dict[str, Any]:
        """For storage."""
        return asdict(self)


@dataclass
class Decision:
    """What the inverter should do now."""

    charge: ChargeState | None  # the charge that should run from now on
    command: str | None  # "start", "switch" (new window, no stop), "stop" or None
    max_discharge_w: int
    reason: str
    next_window: ChargeWindow | None


def plan_is_fresh(plan: Plan | None, now: int) -> bool:
    """A plan from the last 30 minutes."""
    return plan is not None and now - plan.t <= PLAN_MAX_AGE_MS


def window_now(plan: Plan | None, now: int) -> ChargeWindow | None:
    """The fresh plan's charge window that covers now."""
    if not plan_is_fresh(plan, now):
        return None
    return next((w for w in plan.charges if w.start <= now < w.end), None)


def next_window(plan: Plan | None, now: int) -> ChargeWindow | None:
    """The fresh plan's current or next charge window."""
    if not plan_is_fresh(plan, now):
        return None
    return next((w for w in plan.charges if now < w.end), None)


def discharge_limit(plan: Plan | None, now: int, *, ev_charging: bool, full_w: int) -> tuple[int, str]:
    """The discharge limit for now and why."""
    if ev_charging:
        return HOLD_W, "car charging: battery held"
    quarter = now // QUARTER_MS * QUARTER_MS
    step = next((d for d in plan.discharge if d.start == quarter), None) if plan else None
    if step is None:
        return full_w, "no plan for this quarter: full discharge allowed"
    return step.max_discharge_w, "plan"


def decide(
    plan: Plan | None,
    now: int,
    state: ChargeState | None,
    *,
    level: float | None,
    ev_charging: bool,
    grid_charging_allowed: bool,
    full_w: int,
) -> Decision:
    """One step of the execution rules.

    ``level`` is the battery level on the reserve-relative scale the targets use (0% = reserve).
    """
    max_w, limit_reason = discharge_limit(plan, now, ev_charging=ev_charging, full_w=full_w)
    upcoming = next_window(plan, now)
    was_running = state is not None
    running = state
    reason = ""

    def result(charge: ChargeState | None, why: str) -> Decision:
        if charge is None and was_running:
            command = "stop"
        elif charge is not None and not was_running:
            command = "start"
        elif charge is not None and state is not None and charge != state:
            command = "switch"
        else:
            command = None
        return Decision(charge, command, max_w, why or limit_reason, upcoming)

    following = window_now(plan, now)
    carry_on = (
        following is not None and grid_charging_allowed and not (level is not None and following.target_level <= level)
    )
    # One charge in two windows: at its target just before the next window starts, it runs on into it.
    runs_on = (
        running is not None
        and level is not None
        and grid_charging_allowed
        and plan_is_fresh(plan, now)
        and 0 < running.end - now <= ALMOST_DONE_MS
        and any(w.start == running.end and w.target_level > level for w in plan.charges)  # type: ignore[union-attr]
    )
    if running is not None and level is not None and level >= running.target_level and not runs_on:
        # "Wait till target reached".
        running = None
        reason = f"target {state.target_level}% reached"  # type: ignore[union-attr]
    elif running is not None and now >= running.end:
        if carry_on:
            # Back-to-back windows: switch to the next one (target, power, end) without a stop.
            # A stop raced the next window's start and switched the charge off (17 Dec 2026).
            return result(ChargeState.from_window(following), "next charge window starts as this one ends: carrying on")  # type: ignore[arg-type]
        running = None
        reason = "charge window ended"
    if not grid_charging_allowed:
        return result(None, "grid charging turned off")
    if running is not None:
        return result(running, f"charging to {running.target_level}%")
    if not plan_is_fresh(plan, now):
        return result(None, reason or "no plan from the last 30 minutes: no grid charge")
    if upcoming is None:
        return result(None, reason)
    if now < upcoming.start:
        return result(None, reason)
    if level is not None and upcoming.target_level <= level:
        return result(None, reason or f"charge target {upcoming.target_level}% already reached")
    return result(ChargeState.from_window(upcoming), f"charging to {upcoming.target_level}% at {upcoming.power_w} W")


def export_limited(sell_now: float | None, *, threshold: float | None) -> tuple[bool, str]:
    """Whether to limit export now, and why: the export price is at or below ``threshold``.

    There is no battery or car condition: with a price that low, exporting earns (close to)
    nothing or costs.
    """
    if threshold is None or sell_now is None:
        return False, ""
    if sell_now <= threshold:
        return True, f"export price {sell_now} at or below {threshold}: export limited"
    return False, ""


class ChargeThrottle:
    """The power a running charge gets: the planned power, within what the main fuse leaves now.

    Lowered at once, in steps of 100 W, and paused (0 W) when less than the lowest charge power is
    left. Raised only after five minutes with more room, to the least there was in that time.
    """

    def __init__(self) -> None:
        """Nothing sent yet."""
        self._planned: int | None = None
        self._power = 0
        self._more_since: int | None = None
        self._more_w = 0

    def reset(self) -> None:
        """The charge ended."""
        self._planned = None

    def update(self, planned_w: int, room_w: float | None, min_w: float, now: int) -> int:
        """The power for now. ``room_w`` is what the fuse leaves, None without a fuse limit."""
        target = planned_w
        if room_w is not None and room_w < planned_w:
            target = max(0, int(room_w // FUSE_STEP_W * FUSE_STEP_W))
            if target < min_w:
                target = 0
        if planned_w != self._planned or target <= self._power:
            self._planned = planned_w
            self._power = target
            self._more_since = None
            return target
        if self._more_since is None:
            self._more_since = now
            self._more_w = target
        self._more_w = min(self._more_w, target)
        if now - self._more_since >= RAISE_AFTER_MS:
            self._power = self._more_w
            self._more_since = None
        return self._power


@dataclass
class _Sent:
    value: Any
    since: int
    sent_at: int
    attempt: int
    confirmed: bool


class EnsureWriter:
    """Makes sure a wanted value reaches an entity, without fighting later manual changes.

    Sends a value that differs from the last one wanted; then, until the entity reads it back,
    sends it again at most every 50 s, for up to 15 minutes. A confirmed value isn't re-sent:
    a scene or the user may have changed it on purpose.
    """

    def __init__(self) -> None:
        """Start with nothing sent."""
        self._sent: dict[str, _Sent] = {}

    def forget(self, entity_id: str | None = None) -> None:
        """Forget what was sent (to one entity, or all)."""
        if entity_id is None:
            self._sent.clear()
        else:
            self._sent.pop(entity_id, None)

    def wanted(self, entity_id: str) -> Any:
        """The last value wanted for an entity."""
        s = self._sent.get(entity_id)
        return s.value if s else None

    def settled(self, entity_id: str) -> bool:
        """Nothing more will be sent: the value arrived, or it was given up."""
        s = self._sent.get(entity_id)
        return s is None or s.confirmed

    def check(
        self,
        entity_id: str,
        want: Any,
        have: Any,
        now: int,
        same: Callable[[Any, Any], bool],
    ) -> tuple[bool, str | None]:
        """Whether to send ``want`` now, and a warning when giving up."""
        last = self._sent.get(entity_id)
        if last is None or last.value != want:
            self._sent[entity_id] = _Sent(want, now, now, 1, False)
            return True, None
        if last.confirmed:
            return False, None
        if same(have, want):
            last.confirmed = True
            return False, None
        if now - last.since >= GIVE_UP_MS:
            last.confirmed = True
            return (
                False,
                f"{entity_id} still reads {have} after 15 minutes of sending {want}; giving up until the wanted value changes",
            )
        if now - last.sent_at < RESEND_MS:
            return False, None
        last.sent_at = now
        last.attempt += 1
        return True, None
