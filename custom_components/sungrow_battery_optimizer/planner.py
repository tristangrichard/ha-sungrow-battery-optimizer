"""Turns readings into a plan and the plan into commands.

Around the optimiser: it builds the quarters
from prices, solar and house load, adds the main-fuse cap, runs the
optimiser, and derives what the executor needs: the grid-charge windows for the next 24 hours
and the discharge limit per quarter. Pure Python, no Home Assistant imports.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, tzinfo
import math
import re
from typing import Any

from .optimizer import (
    GENTLE_FLOOR,
    QUARTER_MS,
    Battery,
    Options,
    Quarter,
    Result,
    Step,
    automatic_wear_cost,
    charge_start_cost,
    js_round,
    optimise_battery,
    quarter_of_day,
    self_consumption_cost,
    summarise_steps,
)

HOLD_W = 10  # discharge limit that holds the battery (an adapter may send its inverter another value for it)
DAY_MS = 24 * 3600 * 1000


Window = tuple[int, int]  # minutes of the day, [start, end)


def parse_window(text: str | None) -> Window | None:
    """``16:00-24:00`` as minutes of the day; None when it isn't a window."""
    m = re.fullmatch(r"(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})", (text or "").strip())
    if not m:
        return None
    h1, m1, h2, m2 = map(int, m.groups())
    start, end = h1 * 60 + m1, h2 * 60 + m2
    if m1 > 59 or m2 > 59 or start > 1440 or end > 1440:
        return None
    return start, end


@dataclass(frozen=True)
class DischargeSchedule:
    """The hours the inverter may discharge the battery, from its own schedule."""

    weekday: tuple[Window, ...]
    weekend: tuple[Window, ...] | None = None  # None: Saturday and Sunday follow the weekday windows

    def blocks(self, ms: int, tz: tzinfo) -> bool:
        """The inverter won't discharge at this time."""
        d = datetime.fromtimestamp(ms / 1000, tz)
        windows = self.weekend if self.weekend is not None and d.weekday() >= 5 else self.weekday
        # An unused window starts and ends at the same time. An inverter whose schedule was never
        # set has only those, and discharges at any time.
        used = [(a, b) for a, b in windows if a != b]
        t = d.hour * 60 + d.minute
        return bool(used) and not any(a <= t < b if a < b else (t >= a or t < b) for a, b in used)


@dataclass
class PlannerSettings:
    """Everything about the battery and the house that doesn't change every quarter."""

    capacity_kwh: float = 10.0
    reserve_pct: float = 10.0
    max_charge_kw: float = 4.5
    max_discharge_kw: float = 4.5
    min_charge_w: float = 1000.0
    charge_efficiency: float = 0.94
    discharge_efficiency: float = 0.95
    wear_cost_per_kwh: float | None = None  # None = a share of the average buy price
    no_discharge_from: time | None = None
    no_discharge_to: time | None = None
    discharge_schedule: DischargeSchedule | None = None  # replaces the no-discharge window
    main_fuse_kw: float | None = None
    ev_threshold_w: float = 10.0
    gentle_charging: bool = False
    gentle_min_w: float | None = None  # None = a third of the maximum charge power

    @property
    def gentle_power_w(self) -> float:
        """Gentle charging goes no slower than this, always within the charge power limits."""
        full = self.max_charge_kw * 1000
        wanted = round(full * GENTLE_FLOOR, -2) if self.gentle_min_w is None else self.gentle_min_w
        return min(full, max(self.min_charge_w, wanted))

    @property
    def reserve_kwh(self) -> float:
        """Reserve in kWh."""
        return self.capacity_kwh * self.reserve_pct / 100


@dataclass
class PlannerInputs:
    """One quarter's readings."""

    now: int  # epoch ms
    soc_kwh: float
    buy: Mapping[int, float]  # quarter or hour start (epoch ms) -> price
    sell: Mapping[int, float] = field(default_factory=dict)
    pv_kwh: Mapping[int, float] = field(default_factory=dict)  # quarter start -> kWh
    load_profile: Sequence[float] | None = None  # 96 local quarters, kWh
    fallback_load_kwh: float = 0.25
    house_w: float | None = None  # measured house load now, without the EV
    ev_w: float = 0.0
    inverter_draw_w: float = 0.0  # the inverter's own draw, on top of the house load
    capacity_kwh: float | None = None  # measured capacity, overrides the setting
    max_soc_pct: Mapping[date, float] = field(default_factory=dict)  # highest level per local day, else 100
    charging: bool = False  # a grid charge is running


@dataclass
class ChargeWindow:
    """A planned grid charge."""

    start: int
    end: int
    target_level: int  # % on the reserve-relative scale (0% = reserve)
    power_w: int
    max_price: float

    def as_dict(self) -> dict[str, Any]:
        """JSON-friendly dict."""
        return {
            "start": self.start,
            "end": self.end,
            "target_level": self.target_level,
            "power_w": self.power_w,
            "max_price": self.max_price,
        }


@dataclass
class DischargeLimit:
    """The discharge limit for one quarter, for an idle car."""

    start: int
    max_discharge_w: int


@dataclass
class Plan:
    """A plan and what carrying it out takes."""

    t: int  # quarter start it was planned for
    planned_at: int
    result: Result
    quarters: list[Quarter]
    battery: Battery
    charges: list[ChargeWindow]
    discharge: list[DischargeLimit]
    max_discharge_w: int  # for now, with the EV cap
    idle_max_discharge_w: int  # for now, for an idle car
    ev_capped: bool
    self_consumption_cost: float
    self_consumption_net_cost: float
    wear_cost_per_kwh: float = 0.0  # as used, set or automatic

    @property
    def first(self):
        """The current quarter's step."""
        return self.result.steps[0]

    def level_pct(self, kwh: float) -> float:
        """kWh on the reserve-relative level scale."""
        b = self.battery
        return (kwh - b.min_soc_kwh) / (b.capacity_kwh - b.min_soc_kwh) * 100

    @property
    def savings(self) -> float:
        """Plan net cost less self-consumption net cost (negative saves money)."""
        return js_round(self.self_consumption_net_cost - (self.result.net_cost or 0), 2)


def in_window(ms: int, tz: tzinfo, start: time | None, end: time | None) -> bool:
    """True when the local time of ``ms`` is in [start, end); wraps past midnight."""
    if start is None or end is None or start == end:
        return False
    d = datetime.fromtimestamp(ms / 1000, tz)
    t = d.hour * 60 + d.minute
    a = start.hour * 60 + start.minute
    b = end.hour * 60 + end.minute
    return a <= t < b if a < b else (t >= a or t < b)


def lookup(prices: Mapping[int, float], t: int) -> float | None:
    """Price for a quarter: its own entry, else the hour's (hourly lists cover four quarters)."""
    v = prices.get(t)
    if v is None:
        v = prices.get(t // 3600000 * 3600000)
    return v


def build_quarters(inputs: PlannerInputs, settings: PlannerSettings, tz: tzinfo) -> list[Quarter]:
    """Quarters from now until the last known price."""
    quarter_start = inputs.now // QUARTER_MS * QUARTER_MS
    quarters: list[Quarter] = []
    capacity = inputs.capacity_kwh or settings.capacity_kwh
    t = quarter_start
    while True:
        buy = lookup(inputs.buy, t)
        if buy is None:
            break
        sell = lookup(inputs.sell, t)
        load = (
            inputs.load_profile[quarter_of_day(t, tz)] if inputs.load_profile is not None else inputs.fallback_load_kwh
        )
        max_pct = inputs.max_soc_pct.get(datetime.fromtimestamp(t / 1000, tz).date(), 100)
        quarters.append(
            Quarter(
                start=t,
                buy=buy,
                sell=sell if sell is not None else 0.0,
                pv_kwh=inputs.pv_kwh.get(t, 0.0),
                max_soc_kwh=max(max_pct, settings.reserve_pct) / 100 * capacity if max_pct < 100 else None,
                load_kwh=load,
                no_discharge=(
                    schedule.blocks(t, tz)
                    if (schedule := settings.discharge_schedule) is not None
                    else in_window(t, tz, settings.no_discharge_from, settings.no_discharge_to)
                ),
            )
        )
        t += QUARTER_MS
    # The current quarter uses the measured house load, and the battery may only charge within
    # what the main fuse leaves after the EV (future EV charging isn't known).
    if quarters:
        if inputs.house_w is not None:
            quarters[0].load_kwh = inputs.house_w / 1000 * 0.25
        if settings.main_fuse_kw is not None:
            quarters[0].max_import_kwh = max(0.0, settings.main_fuse_kw - inputs.ev_w / 1000) * 0.25
    # The inverter runs from the battery or the grid, whichever runs the house.
    for q in quarters:
        q.load_kwh += inputs.inverter_draw_w / 1000 * 0.25
    return quarters


def make_battery(inputs: PlannerInputs, settings: PlannerSettings) -> Battery:
    """The battery for this run."""
    capacity = inputs.capacity_kwh or settings.capacity_kwh
    return Battery(
        capacity_kwh=capacity,
        soc_kwh=inputs.soc_kwh,
        min_soc_kwh=capacity * settings.reserve_pct / 100,
        max_charge_kw=settings.max_charge_kw,
        max_discharge_kw=settings.max_discharge_kw,
        charge_efficiency=settings.charge_efficiency,
        discharge_efficiency=settings.discharge_efficiency,
    )


def split_charge(steps: Sequence[Step], power_w: Callable[[Sequence[Step]], int], slack: float) -> list[list[Step]]:
    """Cut a charge into windows that each run at one power without costing much more than planned.

    Prices can jump during a charge: a little at the dear end must not run at the cheap hours' power.
    """

    def extra(part: Sequence[Step]) -> float:
        """What one power for the whole part costs on top of the plan: it runs until all is charged."""
        left = sum(s.grid_charge_kwh for s in part)
        most = power_w(part) / 1000 * 0.25
        cost = 0.0
        for s in part:
            kwh = min(left, most)
            left -= kwh
            cost += (kwh - s.grid_charge_kwh) * s.buy
        return cost

    whole = extra(steps)
    if len(steps) < 2 or whole <= slack:
        return [list(steps)]
    cut = min(range(1, len(steps)), key=lambda i: extra(steps[:i]) + extra(steps[i:]))
    if extra(steps[:cut]) + extra(steps[cut:]) > whole - slack:
        return [list(steps)]
    return split_charge(steps[:cut], power_w, slack) + split_charge(steps[cut:], power_w, slack)


def plan_from_quarters(
    quarters: list[Quarter],
    battery: Battery,
    settings: PlannerSettings,
    tz: tzinfo,
    *,
    now: int,
    wear: float,
    start_cost: float = 0.0,
    charging: bool = False,
    house_w: float | None = None,
    ev_w: float = 0.0,
    pv_w: float = 0.0,
) -> Plan | None:
    """Optimise and derive the commands. None when there's no feasible plan."""
    quarter_start = now // QUARTER_MS * QUARTER_MS
    opts = Options(
        wear_cost_per_kwh=wear,
        gentle_charging=settings.gentle_charging,
        charge_start_cost=start_cost,
        charging=charging,
    )
    lowest_w = settings.min_charge_w
    if settings.gentle_charging:
        lowest_w = settings.gentle_power_w
        opts.gentle_floor = lowest_w / (settings.max_charge_kw * 1000)
    result = optimise_battery(quarters, battery, opts)
    if not result.feasible:
        return None

    first = result.steps[0]
    full_w = round(settings.max_discharge_kw * 1000)
    if first.action in ("hold", "charge"):
        max_w = HOLD_W
    elif first.action == "limit":
        max_w = math.floor(first.power_kw * 1000 + 0.5)  # type: ignore[operator]
    else:
        max_w = full_w
    idle_w = max_w
    # The battery can't tell the car from the house: while the EV charges, cap discharge at the
    # house load less solar. Only reported; the executor holds 10 W while a car charges.
    ev_capped = False
    if ev_w > settings.ev_threshold_w and max_w > HOLD_W:
        need = max(HOLD_W, math.floor(((house_w or 0) - pv_w) / 10 + 0.5) * 10)
        if need < max_w:
            max_w = need
            ev_capped = True

    def level(kwh: float) -> float:
        return (kwh - battery.min_soc_kwh) / (battery.capacity_kwh - battery.min_soc_kwh) * 100

    ceilings = {q.start: q.ceiling(0, battery.capacity_kwh) for q in quarters}

    def window_power_w(steps: Sequence[Step]) -> int:
        """A window runs at one power. The highest one is done early; the average takes the whole window."""
        kwh = [s.grid_charge_kwh or 0 for s in steps]
        quarter_kwh = sum(kwh) / len(kwh) if settings.gentle_charging else max(kwh)
        most = round(settings.max_charge_kw * 1000)
        return max(round(lowest_w), min(most, math.floor(quarter_kwh / 0.25 * 1000 + 0.5)))

    charges = []
    for g in summarise_steps([s for s in result.steps if s.start < quarter_start + DAY_MS]):
        if g.action != "charge":
            continue
        for steps in split_charge(g.steps, window_power_w, start_cost):
            last = steps[-1]
            # Rounded up, but never to a level the battery can't reach.
            target = min(math.ceil(level(last.soc_end_kwh) - 1e-9), math.floor(level(ceilings[last.start]) + 1e-9))
            charges.append(
                ChargeWindow(
                    start=steps[0].start,
                    end=last.start + QUARTER_MS,
                    target_level=max(0, target),
                    power_w=window_power_w(steps),
                    max_price=max(s.buy for s in steps),
                )
            )
    discharge = []
    for k, s in enumerate(result.steps[:8]):
        if k == 0:
            w = idle_w
        elif s.action in ("hold", "charge"):
            w = HOLD_W
        elif s.action == "limit":
            w = math.floor(s.power_kw * 1000 + 0.5)  # type: ignore[operator]
        else:
            w = full_w
        discharge.append(DischargeLimit(s.start, w))

    base_cost, base_net = self_consumption_cost(
        quarters,
        battery,
        Options(wear_cost_per_kwh=wear, terminal_value_per_kwh=result.terminal_value_per_kwh),
    )
    return Plan(
        t=quarter_start,
        planned_at=now,
        result=result,
        quarters=quarters,
        battery=battery,
        charges=charges,
        discharge=discharge,
        max_discharge_w=max_w,
        idle_max_discharge_w=idle_w,
        ev_capped=ev_capped,
        self_consumption_cost=base_cost,
        self_consumption_net_cost=base_net,
        wear_cost_per_kwh=wear,
    )


def make_plan(inputs: PlannerInputs, settings: PlannerSettings, tz: tzinfo, *, pv_w: float = 0.0) -> Plan | None:
    """Build the quarters and plan. None with under an hour of prices or no feasible plan."""
    quarters = build_quarters(inputs, settings, tz)
    if len(quarters) < 4:
        return None
    battery = make_battery(inputs, settings)
    wear = settings.wear_cost_per_kwh
    if wear is None:
        # From all known prices, today's past ones too, so it doesn't drift as the day goes by.
        wear = automatic_wear_cost(inputs.buy.values())
    return plan_from_quarters(
        quarters,
        battery,
        settings,
        tz,
        now=inputs.now,
        wear=wear,
        start_cost=charge_start_cost(inputs.buy.values()),
        charging=inputs.charging,
        house_w=inputs.house_w,
        ev_w=inputs.ev_w,
        pv_w=pv_w,
    )
