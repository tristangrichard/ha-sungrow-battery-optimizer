"""Battery optimiser: finds the cheapest way to run a home battery over the coming hours.

Pure Python with no Home Assistant imports, so it can be tested and replayed on its own.
Units: kWh, kW, price per kWh, epoch milliseconds.

Method: dynamic programming over the battery's stored energy. For every quarter it tries
covering the house, holding, and charging to every reachable level, and keeps the cheapest path.
The value of stored energy is worked out every ``step_kwh`` and interpolated in between, so the
planned level follows the exact house load. One quarter's cost is grid import x buy price - grid
export x sell price + wear on discharge.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, tzinfo
import math
from typing import Any

QUARTER_MS = 15 * 60 * 1000
INF = math.inf
PART_QUARTERS = 24  # the house-load percentile is taken over six-hour parts of the day
PART_MIN_DAYS = 5  # days a part needs before it is scaled
BUSY_MIN, BUSY_MAX = 0.7, 1.5  # a few odd days may not move the forecast further than this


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
    max_soc_kwh: float | None = None  # nothing charges the battery beyond this

    def ceiling(self, soc_kwh: float, capacity_kwh: float) -> float:
        """How full the battery can get in this quarter. One that is fuller already stays so."""
        if self.max_soc_kwh is None:
            return capacity_kwh
        return min(capacity_kwh, max(self.max_soc_kwh, soc_kwh))


# Gentle charging: what a kWh from the grid at full power counts extra while planning, as a share of
# the average price, so it works in any currency. In proportion to the power, and no lower than at a
# third of full power unless set: slower spares the battery little and wastes more in the inverter.
GENTLE_SHARE = 0.02
GENTLE_FLOOR = 1 / 3

# What starting a grid charge counts extra while planning, in kWh at the average price. Topping up a
# nearly full battery is slow and loses more than the efficiencies say, so using a little and buying
# it straight back costs more than it saves. It also keeps one charge from being cut in pieces.
CHARGE_START_KWH = 0.05

# Battery wear per kWh taken out, as a share of the average price, so it works in any currency.
WEAR_SHARE = 0.05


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
class Options:
    """Optimiser options."""

    step_kwh: float = 0.1
    quarter_hours: float = 0.25
    wear_cost_per_kwh: float = 0.1
    allow_grid_charge: bool = True
    allow_battery_export: bool = False  # the battery only covers the house, it never sells
    terminal_value_per_kwh: float | None = None  # None = estimate it
    gentle_charging: bool = False  # charge slower from the grid where that costs little
    gentle_floor: float = GENTLE_FLOOR  # share of full power below which slower brings nothing
    charge_start_cost: float = 0.0  # counts for every grid charge that starts; only steers the choice
    charging: bool = False  # a grid charge is running now: carrying on isn't a start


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


def average_price(prices: Iterable[float]) -> float:
    """The average size of the known prices."""
    known = [abs(p) for p in prices if math.isfinite(p)]
    return sum(known) / len(known) if known else 0.0


def automatic_wear_cost(prices: Iterable[float]) -> float:
    """Wear per kWh taken out of the battery when no amount is set: a share of the average price."""
    return WEAR_SHARE * average_price(prices)


def charge_start_cost(prices: Iterable[float]) -> float:
    """What starting a grid charge counts extra."""
    return CHARGE_START_KWH * average_price(prices)


def gentle_rate(quarters: Sequence[Quarter]) -> float:
    """What gentle charging counts extra per kWh at full power."""
    return GENTLE_SHARE * average_price(q.buy for q in quarters)


def natural_soc(soc_kwh: float, q: Quarter, battery: Battery, h: float) -> float:
    """Where the battery would end the quarter in plain self-consumption."""
    surplus = q.pv_kwh - q.load_kwh
    if surplus < 0 and q.no_discharge:
        return soc_kwh
    if surplus >= 0:
        into = min(surplus, battery.max_charge_kw * h) * battery.charge_efficiency
        return min(q.ceiling(soc_kwh, battery.capacity_kwh), soc_kwh + into)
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


def _classify(step: Step, end: float, natural: float, opts: Options) -> tuple[str, float | None]:
    """What the inverter should do for a planned step, compared with self-consumption.

    self, charge (from the grid at power_kw), hold (don't discharge), limit (discharge at most
    power_kw), export (send solar surplus to the grid), sell (discharge to the grid).
    """
    h = opts.quarter_hours
    if step.grid_charge_kwh > opts.step_kwh / 2:
        return "charge", js_round(step.grid_charge_kwh / h)
    # Solar charging moves in whole steps: within one step of self-consumption is self-consumption.
    solar = step.pv_kwh > step.load_kwh and step.grid_charge_kwh <= 1e-6
    if abs(end - natural) <= (opts.step_kwh if solar else 0) + 1e-6:
        return "self", None
    if step.grid_charge_kwh > 1e-6:
        return "charge", js_round(step.grid_charge_kwh / h)
    if end > natural:
        if step.discharge_kwh <= 1e-6:
            return "hold", None
        return "limit", js_round(step.discharge_kwh / h)
    if step.discharge_kwh > max(0, step.load_kwh - step.pv_kwh) + 1e-6:
        return "sell", js_round(step.discharge_kwh / h)
    return "export", None


def optimise_battery(quarters: Sequence[Quarter], battery: Battery, opts: Options | None = None) -> Result:
    """Plan the cheapest battery use over consecutive quarters from now."""
    opts = opts or Options()
    step = opts.step_kwh
    h = opts.quarter_hours
    levels = math.floor(battery.capacity_kwh / step + 0.5)
    min_level = math.ceil(battery.min_soc_kwh / step - 1e-9)
    n = len(quarters)
    terminal = (
        opts.terminal_value_per_kwh
        if opts.terminal_value_per_kwh is not None
        else estimate_terminal_value(quarters, battery.charge_efficiency)
    )
    level_kwh = [i * step for i in range(levels + 1)]
    gentle = gentle_rate(quarters) if opts.gentle_charging else 0.0
    full_kwh = battery.max_charge_kw * h
    start_cost = opts.charge_start_cost

    max_up = math.ceil(battery.max_charge_kw * h * battery.charge_efficiency / step)
    lowest = level_kwh[min_level]
    highest = level_kwh[levels]

    def natural_end(soc: float, q: Quarter) -> float:
        return min(highest, max(min(soc, lowest), natural_soc(soc, q, battery, h)))

    def targets(soc: float, natural: float, ceiling: float) -> Iterator[float]:
        """Levels worth considering for the end of a quarter that starts at soc.

        Self-consumption and holding are exact, so a small load isn't rounded away. Only
        charging, and selling when allowed, moves to a whole step.
        """
        yield natural
        yield soc
        first = math.floor(soc / step + 1e-6) + 1
        for j in range(max(min_level, first), min(levels, first + max_up) + 1):
            if level_kwh[j] > ceiling + 1e-6 and j > min_level:
                break
            if level_kwh[j] - soc >= step / 2 or j == min_level:
                yield level_kwh[j]
        if opts.allow_battery_export:
            for j in range(min_level, first):
                yield level_kwh[j]

    def value_at(values: list[float], soc: float) -> float:
        """The value of a level between two whole steps."""
        pos = soc / step
        i = min(levels, math.floor(pos + 1e-6))
        part = pos - i
        if part <= 1e-6 or i == levels:
            return values[i]
        return values[i] * (1 - part) + values[i + 1] * part

    def best_move(soc: float, t: int, charging: bool) -> tuple[float, float]:
        """Lowest cost from quarter t on, and the level that quarter ends at.

        charging: the quarter before charged from the grid, so doing so again isn't a new start.
        """
        q = quarters[t]
        natural = natural_end(soc, q)
        best, end = INF, soc
        for target in targets(soc, natural, q.ceiling(soc, highest)):
            c = _step_cost(soc, target, q, battery, opts)
            if c is None:
                continue
            from_grid = c[3] > 1e-6
            later = value_at(values[t + 1][from_grid], target)
            if not math.isfinite(later):
                continue
            # A tiny nudge towards self-consumption so ties don't trigger needless actions.
            total = c[0] + later + abs(target - natural) * 1e-6
            if gentle and c[3] > 0:
                # Only steers the choice: the plan's cost stays what is paid.
                total += c[3] * gentle * max(c[3] / full_kwh, opts.gentle_floor)
            if from_grid and not charging:
                total += start_cost
            if total < best:
                best, end = total, target
        return best, end

    # values[t][charging][i]: lowest cost from quarter t on, starting it at level i, with the quarter
    # before charging from the grid or not. Without a start cost that makes no difference.
    left = [-(level_kwh[i] - battery.min_soc_kwh) * terminal for i in range(levels + 1)]
    values = [[left, left] for _ in range(n + 1)]
    for t in range(n - 1, -1, -1):
        idle, busy = (
            [INF] * min_level + [best_move(level_kwh[i], t, charging)[0] for i in range(min_level, levels + 1)]
            if start_cost or not charging
            else None
            for charging in (False, True)
        )
        values[t] = [idle, busy or idle]

    steps: list[Step] = []
    soc = max(lowest, min(highest, battery.soc_kwh))
    total_cost = 0.0
    charging = opts.charging
    for t in range(n):
        q = quarters[t]
        value, end = best_move(soc, t, charging)
        if not math.isfinite(value):
            return Result(False, [], None, None, terminal)
        cost, imp, exp, grid, dis = _step_cost(soc, end, q, battery, opts)  # type: ignore[misc]
        natural = natural_end(soc, q)
        s = Step(
            start=q.start,
            buy=q.buy,
            sell=q.sell,
            pv_kwh=q.pv_kwh,
            load_kwh=q.load_kwh,
            soc_start_kwh=js_round(soc),
            soc_end_kwh=js_round(end),
            cost=js_round(cost, 4),
            import_kwh=imp,
            export_kwh=exp,
            grid_charge_kwh=grid,
            discharge_kwh=dis,
        )
        s.action, s.power_kw = _classify(s, end, natural, opts)
        steps.append(s)
        total_cost += cost
        soc = end
        charging = grid > 1e-6
    return Result(
        feasible=True,
        steps=steps,
        total_cost=js_round(total_cost, 2),
        # Net of the energy left above the floor, so plans ending at different levels compare fairly.
        net_cost=js_round(total_cost - (soc - battery.min_soc_kwh) * terminal, 2),
        terminal_value_per_kwh=js_round(terminal, 3),
        end_soc_kwh=js_round(soc),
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

    ``records``: [{"t": epoch ms or ISO string, "house_kwh": float}]. Each quarter is the average
    of the recordings within ``window_quarters`` either side. Quarters with fewer than
    ``min_samples`` use the fallback. With ``percentile`` each part of the day is then scaled to
    that percentile of its recorded totals (see ``_busy_factor``). Returns (profile, learned
    quarters).

    The percentile is of totals, not of single quarters: high quarters don't come all at once, so
    adding up a percentile per quarter is far off, and how far depends on the house.
    """
    by_quarter: list[list[float]] = [[] for _ in range(96)]
    by_day: dict[Any, dict[int, float]] = {}
    since = now - days * 24 * 3600 * 1000
    for r in records:
        t = _to_ms(r.get("t"))
        kwh = r.get("house_kwh", r.get("houseKwh"))
        if t is None or not (since <= t < now) or not isinstance(kwh, (int, float)) or not math.isfinite(kwh):
            continue
        k = quarter_of_day(t, tz)
        by_quarter[k].append(float(kwh))
        by_day.setdefault(_local(t, tz).date(), {})[k] = float(kwh)
    average = [sum(own) / len(own) if own else 0.0 for own in by_quarter]
    profile = []
    for i, own in enumerate(by_quarter):
        if len(own) < min_samples:
            profile.append(fallback_kw * quarter_hours)
            continue
        pool: list[float] = []
        for k in range(-window_quarters, window_quarters + 1):
            pool.extend(by_quarter[(i + k + 96) % 96])
        profile.append(sum(pool) / len(pool))
    if percentile is not None:
        for start in range(0, 96, PART_QUARTERS):
            part = range(start, start + PART_QUARTERS)
            factor = _busy_factor(by_day.values(), average, part, percentile)
            for k in part:
                if len(by_quarter[k]) >= min_samples:
                    profile[k] *= factor
    learned = sum(1 for q in by_quarter if len(q) >= min_samples)
    return profile, learned


def _busy_factor(
    days: Iterable[Mapping[int, float]], average: Sequence[float], part: Sequence[int], percentile: float
) -> float:
    """How much more than average a part of the day uses, at a percentile of the recorded days."""
    ratios = []
    for day in days:
        seen = [k for k in part if k in day]
        usual = sum(average[k] for k in seen)
        if len(seen) >= 0.75 * len(part) and usual > 0:
            ratios.append(sum(day[k] for k in seen) / usual)
    if len(ratios) < PART_MIN_DAYS:
        return 1.0
    return min(BUSY_MAX, max(BUSY_MIN, percentile_of(ratios, percentile)))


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
