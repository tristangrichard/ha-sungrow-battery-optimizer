"""Battery optimiser: finds the cheapest way to run a home battery over the coming hours.

Pure Python with no Home Assistant imports, so it can be tested and replayed on its own.
Units: kWh, kW, price per kWh, epoch milliseconds.

Method: dynamic programming over the battery's stored energy in ``step_kwh`` steps. For every
quarter it tries every reachable battery level at the end of the quarter and keeps the cheapest
path. One quarter's cost is grid import x buy price - grid export x sell price + wear on
discharge.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, tzinfo
import math
from typing import Any

QUARTER_MS = 15 * 60 * 1000
INF = math.inf


def js_round(x: float, digits: int = 2) -> float:
    """Round to ``digits`` decimals, half up (``floor(x * 10**digits + 0.5) / 10**digits``)."""
    f = 10.0**digits
    return math.floor(x * f + 0.5) / f


@dataclass
class Quarter:
    """One quarter of the plan."""

    start: int  # epoch ms
    buy: float
    sell: float = 0.0
    pv_kwh: float = 0.0
    load_kwh: float = 0.0
    max_import_kwh: float | None = None  # grid import cap (main fuse less loads not in load_kwh)
    no_discharge: bool = False  # the inverter won't discharge the battery in this quarter


@dataclass
class Battery:
    """The battery as the optimiser sees it."""

    capacity_kwh: float
    soc_kwh: float
    min_soc_kwh: float
    max_charge_kw: float
    max_discharge_kw: float
    charge_efficiency: float
    discharge_efficiency: float


@dataclass
class MinSoc:
    """From ``time`` (until ``until``, if given) the battery must hold at least ``soc_kwh``."""

    time: int
    soc_kwh: float
    until: int | None = None
    peak: float | None = None
    night_price: float | None = None


@dataclass
class Options:
    """Optimiser options."""

    step_kwh: float = 0.1
    quarter_hours: float = 0.25
    wear_cost_per_kwh: float = 0.1
    allow_grid_charge: bool = True
    allow_battery_export: bool = False  # the battery only covers the house, it never sells
    terminal_value_per_kwh: float | None = None  # None = estimate it
    min_soc_at: list[MinSoc] = field(default_factory=list)


@dataclass
class Step:
    """One planned quarter."""

    start: int
    buy: float
    sell: float
    pv_kwh: float
    load_kwh: float
    soc_start_kwh: float
    soc_end_kwh: float
    cost: float
    import_kwh: float
    export_kwh: float
    grid_charge_kwh: float
    discharge_kwh: float
    action: str = "self"
    power_kw: float | None = None

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly dict."""
        return {
            "start": self.start,
            "action": self.action,
            "power_kw": self.power_kw,
            "buy": self.buy,
            "sell": self.sell,
            "pv_kwh": self.pv_kwh,
            "load_kwh": self.load_kwh,
            "soc_start_kwh": self.soc_start_kwh,
            "soc_end_kwh": self.soc_end_kwh,
            "grid_charge_kwh": self.grid_charge_kwh,
            "discharge_kwh": self.discharge_kwh,
            "import_kwh": self.import_kwh,
            "export_kwh": self.export_kwh,
            "cost": self.cost,
        }


@dataclass
class Result:
    """What ``optimise_battery`` returns."""

    feasible: bool
    steps: list[Step]
    total_cost: float | None
    net_cost: float | None
    terminal_value_per_kwh: float
    end_soc_kwh: float | None = None


def estimate_terminal_value(quarters: Sequence[Quarter], charge_efficiency: float) -> float:
    """Value of a kWh still stored when the plan ends.

    What it would cost to buy it back at the plan's cheapest price, after charging losses.
    The single cheapest quarter, not an average: anything higher would make buying in a
    cheaper quarter just to keep the energy look profitable.
    """
    prices = [q.buy for q in quarters if math.isfinite(q.buy)]
    if not prices:
        return 0.0
    return min(prices) / charge_efficiency


def natural_soc(soc_kwh: float, q: Quarter, battery: Battery, h: float) -> float:
    """Where the battery would end the quarter in plain self-consumption."""
    surplus = q.pv_kwh - q.load_kwh
    if surplus < 0 and q.no_discharge:
        return soc_kwh
    if surplus >= 0:
        into = min(surplus, battery.max_charge_kw * h) * battery.charge_efficiency
        return min(battery.capacity_kwh, soc_kwh + into)
    out = min(-surplus, battery.max_discharge_kw * h) / battery.discharge_efficiency
    return max(battery.min_soc_kwh, soc_kwh - out)


def _step_cost(
    soc_start: float, soc_end: float, q: Quarter, battery: Battery, opts: Options
) -> tuple[float, float, float, float, float] | None:
    """Grid flows and cost of moving the battery from soc_start to soc_end in quarter q.

    Returns (cost, import, export, grid charge, discharge), or None when the move isn't allowed.
    """
    delta = soc_end - soc_start
    ac_in = delta / battery.charge_efficiency if delta > 0 else 0
    ac_out = -delta * battery.discharge_efficiency if delta < 0 else 0
    h = opts.quarter_hours
    eps = 1e-9
    if ac_in > battery.max_charge_kw * h + eps or ac_out > battery.max_discharge_kw * h + eps:
        return None
    if q.no_discharge and ac_out > eps:
        return None
    surplus = q.pv_kwh - q.load_kwh
    if not opts.allow_battery_export and ac_out > max(0, -surplus) + eps:
        return None
    if not opts.allow_grid_charge and ac_in > max(0, surplus) + eps:
        return None
    net = q.load_kwh - q.pv_kwh + ac_in - ac_out  # > 0 import, < 0 export
    import_kwh = max(0, net)
    # Main fuse: the battery may not add grid import beyond max_import_kwh.
    if (
        q.max_import_kwh is not None
        and math.isfinite(q.max_import_kwh)
        and import_kwh > max(q.max_import_kwh, q.load_kwh - q.pv_kwh) + eps
    ):
        return None
    export_kwh = max(0, -net)
    cost = import_kwh * q.buy - export_kwh * q.sell + (-delta if delta < 0 else 0) * opts.wear_cost_per_kwh
    return cost, import_kwh, export_kwh, max(0, ac_in - max(0, surplus)), ac_out


def _classify(step: Step, natural: float, opts: Options) -> tuple[str, float | None]:
    """What the inverter should do for a planned step, compared with self-consumption.

    self, charge (from the grid at power_kw), hold (don't discharge), limit (discharge at most
    power_kw), export (send solar surplus to the grid), sell (discharge to the grid).
    """
    h = opts.quarter_hours
    if step.grid_charge_kwh > opts.step_kwh / 2:
        return "charge", js_round(step.grid_charge_kwh / h)
    # Battery levels move in whole steps: within one step of self-consumption is self-consumption.
    if abs(step.soc_end_kwh - natural) <= opts.step_kwh + 1e-9:
        return "self", None
    if step.grid_charge_kwh > 1e-6:
        return "charge", js_round(step.grid_charge_kwh / h)
    if step.soc_end_kwh > natural:
        if step.discharge_kwh <= 1e-6:
            return "hold", None
        return "limit", js_round(step.discharge_kwh / h)
    if step.discharge_kwh > max(0, step.load_kwh - step.pv_kwh) + 1e-6:
        return "sell", js_round(step.discharge_kwh / h)
    return "export", None


def hold_small_loads(
    steps: list[Step], quarters: Sequence[Quarter], battery: Battery, opts: Options, terminal: float
) -> None:
    """Turn a small-load "self" step into a hold when the energy would only be bought back.

    A house load under one level step can't move the planned level, so the plan calls the
    quarter self-consumption and the inverter lets the battery cover it after all. Such a step
    becomes a hold when the grid now costs no more than that energy is worth later. When a grid
    charge comes next, that is the refill price after losses and wear. When a discharge comes
    first and the battery runs down to the reserve before the next grid charge, it is the lowest
    price the battery still covers before then: a little more energy stretches the cover at that
    end, not at the peak. Otherwise the energy is left over and only worth its refill (or, with
    no grid charge ahead, what energy left at the end of the plan is worth).
    """
    eps = 1e-6

    def refill(price_per_kwh_stored: float) -> float:
        return price_per_kwh_stored / battery.discharge_efficiency + opts.wear_cost_per_kwh

    for t, s in enumerate(steps):
        if s.action != "self" or quarters[t].no_discharge or s.load_kwh <= s.pv_kwh + eps:
            continue
        if s.soc_end_kwh < s.soc_start_kwh - eps or s.discharge_kwh > eps or s.grid_charge_kwh > eps:
            continue
        nxt = next((x for x in steps[t + 1 :] if x.grid_charge_kwh > eps or x.discharge_kwh > eps), None)
        if nxt is None:
            continue
        if nxt.grid_charge_kwh > eps:
            worth = refill(nxt.buy / battery.charge_efficiency)
        else:
            k = next((k for k in range(t + 1, len(steps)) if steps[k].grid_charge_kwh > eps), len(steps))
            runs_empty = any(x.soc_end_kwh <= battery.min_soc_kwh + opts.step_kwh + eps for x in steps[t + 1 : k])
            if runs_empty:
                worth = min(x.buy for x in steps[t + 1 : k] if x.discharge_kwh > eps)
            elif k < len(steps):
                worth = refill(steps[k].buy / battery.charge_efficiency)
            else:
                worth = refill(terminal)
        if s.buy <= worth + eps:
            s.action = "hold"
            s.power_kw = None


def optimise_battery(quarters: Sequence[Quarter], battery: Battery, opts: Options | None = None) -> Result:
    """Plan the cheapest battery use over consecutive quarters from now."""
    opts = opts or Options()
    step = opts.step_kwh
    h = opts.quarter_hours
    levels = math.floor(battery.capacity_kwh / step + 0.5)
    min_level = math.ceil(battery.min_soc_kwh / step - 1e-9)
    n = len(quarters)
    start_level = max(min_level, min(levels, math.floor(battery.soc_kwh / step + 0.5)))
    terminal = (
        opts.terminal_value_per_kwh
        if opts.terminal_value_per_kwh is not None
        else estimate_terminal_value(quarters, battery.charge_efficiency)
    )
    level_kwh = [i * step for i in range(levels + 1)]

    # Lowest battery level allowed at the end of each quarter.
    floor_after = []
    for q in quarters:
        end = q.start + QUARTER_MS
        level = min_level
        for c in opts.min_soc_at:
            if end >= c.time and (c.until is None or end <= c.until):
                level = max(level, min(levels, math.ceil(c.soc_kwh / step - 1e-9)))
        floor_after.append(level)

    max_up = math.ceil(battery.max_charge_kw * h * battery.charge_efficiency / step)
    max_down = math.ceil(battery.max_discharge_kw * h / battery.discharge_efficiency / step)

    nxt = [-(level_kwh[i] - battery.min_soc_kwh) * terminal for i in range(levels + 1)]
    choice: list[list[int]] = [[]] * n
    for t in range(n - 1, -1, -1):
        q = quarters[t]
        current = [INF] * (levels + 1)
        best = [-1] * (levels + 1)
        for i in range(min_level, levels + 1):
            li = level_kwh[i]
            natural = natural_soc(li, q, battery, h)
            for j in range(max(floor_after[t], i - max_down), min(levels, i + max_up) + 1):
                if not math.isfinite(nxt[j]):
                    continue
                c = _step_cost(li, level_kwh[j], q, battery, opts)
                if c is None:
                    continue
                # A tiny nudge towards self-consumption so ties don't trigger needless actions.
                total = c[0] + nxt[j] + abs(level_kwh[j] - natural) * 1e-6
                if total < current[i]:
                    current[i] = total
                    best[i] = j
        choice[t] = best
        nxt = current

    if not math.isfinite(nxt[start_level]):
        return Result(False, [], None, None, terminal)

    steps: list[Step] = []
    level = start_level
    total_cost = 0.0
    for t in range(n):
        q = quarters[t]
        j = choice[t][level]
        cost, imp, exp, grid, dis = _step_cost(level_kwh[level], level_kwh[j], q, battery, opts)  # type: ignore[misc]
        natural = natural_soc(level_kwh[level], q, battery, h)
        s = Step(
            start=q.start,
            buy=q.buy,
            sell=q.sell,
            pv_kwh=q.pv_kwh,
            load_kwh=q.load_kwh,
            soc_start_kwh=js_round(level_kwh[level]),
            soc_end_kwh=js_round(level_kwh[j]),
            cost=js_round(cost, 4),
            import_kwh=imp,
            export_kwh=exp,
            grid_charge_kwh=grid,
            discharge_kwh=dis,
        )
        s.action, s.power_kw = _classify(s, natural, opts)
        steps.append(s)
        total_cost += cost
        level = j
    hold_small_loads(steps, quarters, battery, opts, terminal)
    return Result(
        feasible=True,
        steps=steps,
        total_cost=js_round(total_cost, 2),
        # Net of the energy left above the floor, so plans ending at different levels compare fairly.
        net_cost=js_round(total_cost - (level_kwh[level] - battery.min_soc_kwh) * terminal, 2),
        terminal_value_per_kwh=js_round(terminal, 3),
        end_soc_kwh=js_round(level_kwh[level]),
    )


def self_consumption_cost(
    quarters: Sequence[Quarter], battery: Battery, opts: Options | None = None
) -> tuple[float, float]:
    """Cost of plain self-consumption, for comparison: (cost, net cost)."""
    opts = opts or Options()
    free = Options(**{**opts.__dict__, "allow_battery_export": True, "allow_grid_charge": True})
    soc = battery.soc_kwh
    total = 0.0
    for q in quarters:
        end = natural_soc(soc, q, battery, opts.quarter_hours)
        c = _step_cost(soc, end, q, battery, free)
        total += c[0] if c else 0.0
        soc = end
    terminal = (
        opts.terminal_value_per_kwh
        if opts.terminal_value_per_kwh is not None
        else estimate_terminal_value(quarters, battery.charge_efficiency)
    )
    return js_round(total, 2), js_round(total - (soc - battery.min_soc_kwh) * terminal, 2)


@dataclass
class Segment:
    """Consecutive steps with the same action."""

    action: str
    start: int
    end: int
    steps: list[Step]


def summarise_steps(steps: Iterable[Step]) -> list[Segment]:
    """Group consecutive steps with the same action into segments."""
    segments: list[Segment] = []
    for s in steps:
        if segments and segments[-1].action == s.action and segments[-1].end == s.start:
            segments[-1].end = s.start + QUARTER_MS
            segments[-1].steps.append(s)
        else:
            segments.append(Segment(s.action, s.start, s.start + QUARTER_MS, [s]))
    return segments


def _local(ms: int, tz: tzinfo) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz)


def quarter_of_day(ms: int, tz: tzinfo) -> int:
    """Index 0-95 of the local quarter of the day."""
    d = _local(ms, tz)
    return d.hour * 4 + d.minute // 15


def percentile_of(values: Sequence[float], p: float) -> float:
    """p-th percentile (0-100), interpolating between neighbours."""
    s = sorted(values)
    pos = (len(s) - 1) * p / 100
    lo = math.floor(pos)
    hi = math.ceil(pos)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def build_load_profile(
    records: Iterable[dict[str, Any]],
    *,
    now: int,
    tz: tzinfo,
    days: int = 14,
    min_samples: int = 3,
    fallback_kw: float = 0.8,
    quarter_hours: float = 0.25,
    percentile: float | None = None,
    window_quarters: int = 0,
) -> tuple[list[float], int]:
    """House load per local quarter of the day (96 values, kWh) from recorded quarters.

    ``records``: [{"t": epoch ms or ISO string, "house_kwh": float}]. By default the average;
    with ``percentile`` a high estimate instead. Each quarter pools the recordings within
    ``window_quarters`` either side. Quarters with fewer than ``min_samples`` use the fallback.
    Returns (profile, learned quarters).
    """
    by_quarter: list[list[float]] = [[] for _ in range(96)]
    since = now - days * 24 * 3600 * 1000
    for r in records:
        t = _to_ms(r.get("t"))
        kwh = r.get("house_kwh", r.get("houseKwh"))
        if t is None or not (since <= t < now) or not isinstance(kwh, (int, float)) or not math.isfinite(kwh):
            continue
        by_quarter[quarter_of_day(t, tz)].append(float(kwh))
    profile = []
    for i, own in enumerate(by_quarter):
        if len(own) < min_samples:
            profile.append(fallback_kw * quarter_hours)
            continue
        pool: list[float] = []
        for k in range(-window_quarters, window_quarters + 1):
            pool.extend(by_quarter[(i + k + 96) % 96])
        profile.append(sum(pool) / len(pool) if percentile is None else percentile_of(pool, percentile))
    learned = sum(1 for q in by_quarter if len(q) >= min_samples)
    return profile, learned


def _to_ms(t: Any) -> int | None:
    if isinstance(t, (int, float)):
        return int(t)
    if isinstance(t, str):
        try:
            return int(datetime.fromisoformat(t.replace("Z", "+00:00")).timestamp() * 1000)
        except ValueError:
            return None
    if isinstance(t, datetime):
        return int(t.timestamp() * 1000)
    return None


def full_charge_constraints(
    quarters: Sequence[Quarter],
    battery: Battery,
    tz: tzinfo,
    *,
    peak_ratio: float = 2,
    night_end_hour: int = 6,
    quarter_hours: float = 0.25,
    step_kwh: float = 0.1,
) -> list[MinSoc]:
    """Guardrail for expensive days: be full at ``night_end_hour``.

    For each local day in the plan whose most expensive quarter after ``night_end_hour`` costs
    at least ``peak_ratio`` times the cheapest quarter before it, the battery must be full then,
    or as full as full-power charging can still get it.
    """
    if not quarters:
        return []
    constraints: list[MinSoc] = []
    first = quarters[0].start
    days: list[Any] = []
    for q in quarters:
        d = _local(q.start, tz).date()
        if d not in days:
            days.append(d)
    for day in days:
        night_end = datetime(day.year, day.month, day.day, night_end_hour, tzinfo=tz)
        end = int(night_end.timestamp() * 1000)
        if end <= first:
            continue  # this morning has passed
        before = [q for q in quarters if q.start < end]
        after = [q for q in quarters if q.start >= end and _local(q.start, tz).date() == day]
        if not before or not after:
            continue
        night_price = min(q.buy for q in before)
        peak = max(q.buy for q in after)
        if not night_price > 0 or peak < peak_ratio * night_price:
            continue
        quarters_left = math.floor((end - first) / QUARTER_MS + 0.5)
        per_quarter = (
            math.floor(battery.max_charge_kw * quarter_hours * battery.charge_efficiency / step_kwh + 1e-9) * step_kwh
        )
        reachable = math.floor(battery.soc_kwh / step_kwh + 0.5) * step_kwh + quarters_left * per_quarter
        soc = js_round(min(battery.capacity_kwh, reachable), 2)
        constraints.append(MinSoc(time=end, until=end, soc_kwh=soc, peak=peak, night_price=night_price))
    return constraints


def next_midnight(ms: int, tz: tzinfo) -> int:
    """Epoch ms of the local midnight after ``ms``."""
    d = _local(ms, tz).date() + timedelta(days=1)
    return int(datetime(d.year, d.month, d.day, tzinfo=tz).timestamp() * 1000)
