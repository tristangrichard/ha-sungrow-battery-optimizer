"""The plan in plain English, and the grid charge windows, as the dashboards read them.

The states and attributes of the plan summary and grid charge plan sensors.
Pure Python, no Home Assistant imports.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, tzinfo
from decimal import ROUND_HALF_UP, Decimal
import math
from typing import Any

from .optimizer import QUARTER_MS
from .planner import Plan

# The `controller` attribute: who acts on the plan.
CONTROLLER_OPTIMIZER = "optimizer"  # Control is on: the planner drives the inverter.
CONTROLLER_SHADOW = "shadow"  # Control is off: the plan is only shown.

HOUR_MS = 60 * 60 * 1000
DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
# What each kind of line starts with in the log of the day. Not shown, but kept across upgrades.
KEY_CHARGE = "Charge from the grid to"
KEY_COVER = "Battery covers the house ("
KEY_EXPORT = "Send solar to the grid at"
KEY_HOLD = "Hold the battery at"
KEY_LIMIT = "Let the battery give at most"
KEY_NORMAL = "Normal self-consumption, battery at"
KEY_PAUSED = "Battery paused"
KEY_SELL = "Sell from the battery ("
KEY_SOLAR = "Solar charges the battery to"
PAST = [
    ("Battery paused", "Battery paused by the inverter's schedule"),
    ("Battery covers the house", "Battery covered the house"),
    ("Charge from the grid", "Charged from the grid"),
    ("Hold the battery", "Held the battery"),
    ("Let the battery give at most", "Limited what the battery gave"),
    ("Sell from the battery", "Sold from the battery"),
    ("Send solar to the grid", "Sent solar to the grid"),
    ("Solar charges the battery", "Solar charged the battery"),
    ("Normal self-consumption", "Normal self-consumption"),
]


def to_fixed(x: float, digits: int) -> str:
    """Fixed decimals, rounding half up on the exact binary value."""
    return str(Decimal(x).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP))


def js_round_int(x: float) -> int:
    """Round half up (towards +infinity at .5)."""
    return math.floor(x + 0.5)


def plan_dict(plan: Plan) -> dict[str, Any]:
    """The plan as a plain dict, the shape the describer reads."""
    return {
        "t": plan.t,
        "capacityKwh": plan.battery.capacity_kwh,
        "reserveKwh": plan.battery.min_soc_kwh,
        "steps": [
            {
                "start": s.start,
                "action": s.action,
                "powerKw": s.power_kw,
                "buy": s.buy,
                "sell": s.sell,
                "socStartKwh": s.soc_start_kwh,
                "socEndKwh": s.soc_end_kwh,
                "gridChargeKwh": s.grid_charge_kwh,
                "dischargeKwh": s.discharge_kwh,
                "noDischarge": bool(q.no_discharge),
            }
            for s, q in zip(plan.result.steps, plan.quarters, strict=True)
        ],
        "charges": [{"start": w.start, "end": w.end, "powerW": w.power_w} for w in plan.charges],
    }


def iso_utc(ms: int) -> str:
    """UTC ISO time with milliseconds and a Z."""
    d = datetime.fromtimestamp(ms // 1000, tz=UTC)
    return d.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ms % 1000:03d}Z"


def grid_charge_plan(
    plan: Plan | None,
    now: int,
    *,
    level: float | None,
    running: bool,
    enabled: bool,
    controller: str,
) -> tuple[str, dict[str, Any]]:
    """State and attributes of the grid charge plan sensor."""
    windows: list[dict[str, Any]] = []
    if enabled and plan is not None and now - plan.t <= 30 * 60 * 1000:
        for w in plan.charges:
            if w.end <= now:
                continue
            if w.start <= now and not running and level is not None and w.target_level <= level:
                continue
            windows.append(
                {"start": iso_utc(w.start), "end": iso_utc(w.end), "target_soc": w.target_level, "power_w": w.power_w}
            )
    return str(len(windows)), {"windows": windows, "controller": controller}


class Describer:
    """Describes the plan in plain English; keeps today's decision log between calls."""

    def __init__(self, tz: tzinfo, *, currency: str = "kr") -> None:
        """Set up."""
        self.tz = tz
        self.currency = currency
        self.log: list[dict[str, Any]] | None = None

    # -- formatting ------------------------------------------------------------------------
    def _d(self, t: int) -> datetime:
        return datetime.fromtimestamp(t / 1000, self.tz)

    def _hhmm(self, t: int) -> str:
        return self._d(t).strftime("%H:%M")

    def _day(self, t: int):
        return self._d(t).date()

    def _when(self, t: int, now: int) -> str:
        d = self._d(t)
        prefix = "" if d.date() == self._day(now) else DAYS[(d.weekday() + 1) % 7] + " "
        return prefix + self._hhmm(t)

    def _span(self, a: int, b: int, now: int) -> str:
        return self._when(a, now) + "–" + (self._hhmm(b) if self._day(a) == self._day(b - 1) else self._when(b, now))

    def _kr(self, x: float) -> str:
        """An average price."""
        return f"~{to_fixed(x, 2)} {self.currency}"

    def _part(self, t: int, now: int) -> str:
        """The part of the day in words: "this evening", "Fri morning"."""
        d = self._d(t)
        part = ("night", "morning", "afternoon", "evening")[(d.hour >= 6) + (d.hour >= 12) + (d.hour >= 16)]
        if d.date() != self._day(now):
            return f"{DAYS[(d.weekday() + 1) % 7]} {part}"
        return "tonight" if part == "night" else f"this {part}"

    @staticmethod
    def _much(low: float, high: float) -> str:
        """How far apart two prices are, to put before "lower" or "more"."""
        if low <= 0 or high >= 1.5 * low:
            return "much "
        return "" if high >= 1.1 * low else "a bit "

    @staticmethod
    def _kwh(x: float) -> str:
        return to_fixed(x, 1) + " kWh"

    @staticmethod
    def _sum(steps: Sequence[dict], k: str) -> float:
        total = 0
        for s in steps:
            total += s.get(k) or 0
        return total

    def _avg(self, steps: Sequence[dict], k: str, w: str | None = None) -> float:
        ws = self._sum(steps, w) if w else len(steps)
        if not ws > 0:
            return 0
        total = 0
        for s in steps:
            total += s[k] * ((s.get(w) or 0) if w else 1)
        return total / ws

    # -- main ------------------------------------------------------------------------------
    def describe(
        self,
        plan: dict[str, Any] | None,
        now: int,
        *,
        controller: str,
        kept_log: list | None = None,
        charge_w: int | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """State and attributes of the plan summary sensor. ``charge_w``: the power of the running charge."""
        headline: str | None = None
        now_text: str | None = None
        now_key: str | None = None
        now_pct: int | None = None
        lines: list[str] = []
        if not plan or now - plan["t"] > 30 * 60 * 1000:
            headline = "No current plan"
        else:
            now_key, now_text, now_pct, lines = self._describe_plan(plan, now, charge_w)
            headline = now_text
            if controller != CONTROLLER_OPTIMIZER:
                headline += " (plan only: Control is off)"

        log = self.log
        if not isinstance(log, list):
            kept = kept_log
            log = (
                [
                    e
                    for e in kept
                    if isinstance(e, dict)
                    and isinstance(e.get("start"), (int, float))
                    and isinstance(e.get("text"), str)
                ]
                if isinstance(kept, list)
                else []
            )
        midnight = int(self._d(now).replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
        log = [{**e, "start": max(e["start"], midnight)} for e in log if e.get("end") is None or e["end"] > midnight]
        joined: list[dict] = []
        for e in log:
            prev = joined[-1] if joined else None
            if (
                prev
                and prev.get("end") is not None
                and prev["key"] == e["key"]
                and e["start"] - prev["end"] <= 30 * 60 * 1000
            ):
                joined[-1] = {**prev, "end": e.get("end"), "toPct": e.get("toPct")}
            else:
                joined.append(e)
        log = joined
        at = now // QUARTER_MS * QUARTER_MS
        if now_key:
            open_ = log[-1] if log and log[-1].get("end") is None else None
            if open_ and open_["key"] != now_key:
                open_["end"] = max(at, open_["start"])
                open_["toPct"] = now_pct
                if open_["end"] == open_["start"]:
                    log.pop()
            if not open_ or open_["key"] != now_key:
                prev = log[-1] if log else None
                start = max(at, prev["end"] if prev and prev.get("end") is not None else midnight)
                log.append({"start": start, "end": None, "key": now_key, "text": now_text, "fromPct": now_pct})
        log = log[-24:]
        self.log = log

        def past_text(e: dict) -> str:
            verb = next((v for k, v in PAST if e["key"].startswith(k)), None)
            if verb is None:
                return e["text"]
            f, t = e.get("fromPct"), e.get("toPct")
            levels = (f" at {f}%" if f == t else f", {f}% → {t}%") if f is not None and t is not None else ""
            return verb + levels

        past = [self._span(e["start"], e["end"], now) + ": " + past_text(e) for e in log if e.get("end") is not None]
        state = headline if len(headline) <= 255 else headline[:254] + "…"
        return state, {
            "lines": lines,
            "past": past,
            "log": [dict(e) for e in log],
            "controller": controller,
            "planned_at": iso_utc(plan["t"]) if plan else None,
        }

    def _describe_plan(self, plan: dict[str, Any], now: int, charge_w: int | None = None):
        reserve = plan.get("reserveKwh") or 0
        cap = plan["capacityKwh"]

        def level(k: float) -> int:
            return js_round_int(max(0, min(100, (k - reserve) / (cap - reserve) * 100)))

        def pct(k: float) -> str:
            return f"{level(k)}%"

        steps = [s for s in plan["steps"] if s["start"] + QUARTER_MS > now]
        segs: list[dict] = []
        for s in steps:
            # While the inverter won't discharge, it makes no difference what the plan asks for.
            a = "paused" if s.get("noDischarge") and s["action"] in ("hold", "limit", "self") else s["action"]
            if segs and segs[-1]["action"] == a:
                segs[-1]["steps"].append(s)
            else:
                segs.append({"action": a, "steps": [s]})
        merged = []
        i = 0
        while i < len(segs):
            seg = {"action": segs[i]["action"], "steps": list(segs[i]["steps"])}
            if seg["action"] == "charge":
                while True:
                    j = i + 1
                    gap: list[dict] = []
                    while j < len(segs) and segs[j]["action"] != "charge":
                        gap.extend(segs[j]["steps"])
                        j += 1
                    if j >= len(segs) or len(gap) * QUARTER_MS > HOUR_MS or self._sum(gap, "dischargeKwh") > 0.2:
                        break
                    seg["steps"].extend(gap + segs[j]["steps"])
                    seg["bursts"] = seg.get("bursts", 1) + 1
                    i = j
            merged.append(seg)
            i += 1
        segs = merged
        for g in segs:
            g["start"] = g["steps"][0]["start"]
            g["end"] = g["steps"][-1]["start"] + QUARTER_MS

        def uses_after(frm: int, chain: int = 0):
            nxt = next((g for g in segs if g["action"] == "charge" and g["start"] >= frm), None)
            later = [
                s
                for s in steps
                if s["start"] >= frm and (nxt is None or s["start"] < nxt["start"]) and s["dischargeKwh"] > 0.05
            ]
            runs: list[dict] = []
            for s in later:
                r = runs[-1] if runs else None
                if r and s["start"] - r["end"] <= 30 * 60 * 1000:
                    r["end"] = s["start"] + QUARTER_MS
                    r["steps"].append(s)
                else:
                    runs.append({"start": s["start"], "end": s["start"] + QUARTER_MS, "steps": [s]})
            big = [r for r in runs if self._sum(r["steps"], "dischargeKwh") >= 0.3]
            if not big:
                if not chain or nxt is None:
                    return None
                u = uses_after(nxt["end"], chain - 1)
                return u and {**u, "via": u.get("via") or nxt}
            used = [s for r in big for s in r["steps"]]
            shown = sorted(big, key=lambda r: -self._sum(r["steps"], "dischargeKwh"))[:2]
            shown.sort(key=lambda r: r["start"])
            parts: list[str] = []
            for r in shown:
                middle = self._avg(r["steps"], "start", "dischargeKwh")
                if (part := self._part(int(middle), now)) not in parts:
                    parts.append(part)
            return {
                "text": " and ".join(parts),
                "kwh": self._sum(used, "dischargeKwh"),
                "price": self._avg(used, "buy", "dischargeKwh"),
            }

        def next_charge(g: dict) -> dict | None:
            """The next charge after this, with its price."""
            nxt = next((x for x in segs if x["action"] == "charge" and x["start"] >= g["end"]), None)
            return nxt and {
                "price": self._avg(nxt["steps"], "buy", "gridChargeKwh"),
                "when": self._when(nxt["start"], now),
                "left": nxt["steps"][0]["socStartKwh"] - reserve,
            }

        def refill_costs(nxt: dict) -> float:
            """What a kWh from the battery costs to put back, about."""
            return nxt["price"] / 0.9 + 0.1

        def charge_power(g: dict) -> str:
            """The power that is sent. The plan's quarters differ, but each window runs at one power."""
            powers = [w["powerW"] for w in plan.get("charges", []) if w["start"] < g["end"] and w["end"] > g["start"]]
            if charge_w and g["start"] <= now:
                # The running charge keeps its own power, whatever a newer plan says.
                later = [w["powerW"] for w in plan.get("charges", []) if now < w["start"] < g["end"]]
                powers = [charge_w, *later]
            if not powers:
                powers = [max((s.get("gridChargeKwh") or 0) for s in g["steps"]) / 0.25 * 1000]
            low, high = (to_fixed(w / 1000, 1) for w in (min(powers), max(powers)))
            return f"{high} kW" if low == high else f"{low}–{high} kW"

        def describe(g: dict) -> tuple[str, str] | None:
            """The log key and the text: what happens, and why."""
            first = g["steps"][0]
            last = g["steps"][-1]
            a = g["action"]
            solar_in = max(0, last["socEndKwh"] - first["socStartKwh"])
            if a == "charge":
                grid = self._sum(g["steps"], "gridChargeKwh")
                price = self._avg(g["steps"], "buy", "gridChargeKwh")
                u = uses_after(g["end"], 3)
                via = self._avg(u["via"]["steps"], "buy", "gridChargeKwh") if u and u.get("via") else None
                if u and via is not None and u["price"] > price and via > price:
                    why = (
                        f", {self._much(price, via)}cheaper than the next charge"
                        f" {self._when(u['via']['start'], now)} ({self._kr(via)})"
                    )
                elif u and u["price"] > price:
                    why = f", {self._much(price, u['price'])}cheaper than {u['text']} ({self._kr(u['price'])})"
                elif u:
                    why = f", for {u['text']}"
                else:
                    why = ""
                bursts = (
                    f" in the {sum(1 for s in g['steps'] if s['action'] == 'charge')} cheapest quarters"
                    if g.get("bursts")
                    else ""
                )
                return KEY_CHARGE, (
                    f"Charging to {pct(last['socEndKwh'])}{bursts} ({self._kwh(grid)}, {charge_power(g)}):"
                    f" the grid price is {self._kr(price)}{why}"
                )
            if a == "paused":
                if solar_in >= 0.3:
                    return KEY_SOLAR, f"Solar charges the battery to {pct(last['socEndKwh'])}"
                return KEY_PAUSED, (
                    f"Battery paused at {pct(first['socStartKwh'])}: the inverter doesn't discharge at these hours"
                    f" (grid price {self._kr(self._avg(g['steps'], 'buy'))})"
                )
            if a == "hold":
                u = uses_after(g["end"])
                nxt = next_charge(g)
                price = self._avg(g["steps"], "buy")
                level_now = pct(first["socStartKwh"])
                if first["socStartKwh"] <= reserve + 0.3:
                    return KEY_HOLD, f"Battery is empty ({level_now}): the house uses the grid at {self._kr(price)}"
                why = f"the grid price is {self._kr(price)}"
                # With energy to spare until the next charge, what counts is the price of putting it back.
                spare = nxt is not None and nxt["left"] > 0.1 * (cap - reserve)
                if nxt and refill_costs(nxt) >= price and (spare or not u):
                    why = (
                        f"the grid at {self._kr(price)} is cheaper than refilling the battery from"
                        f" {nxt['when']} ({self._kr(nxt['price'])} plus losses)"
                    )
                elif u and u["price"] > price:
                    why += f", {self._much(price, u['price'])}lower than {u['text']} ({self._kr(u['price'])})"
                elif u:
                    why += f", and the battery is saved for {u['text']}"
                return KEY_HOLD, f"Holding the battery at {level_now}: {why}"
            if a == "limit":
                u = uses_after(g["end"])
                kw = max((s.get("powerKw") or 0) for s in g["steps"])
                return KEY_LIMIT, (
                    f"Battery gives at most {to_fixed(kw, 1)} kW: the grid price is"
                    f" {self._kr(self._avg(g['steps'], 'buy'))}"
                    + (f", and the rest is saved for {u['text']} ({self._kr(u['price'])})" if u else "")
                )
            if a == "sell":
                return KEY_SELL, (
                    f"Selling from the battery ({self._kwh(self._sum(g['steps'], 'dischargeKwh'))}), down to"
                    f" {pct(last['socEndKwh'])}: the sell price is {self._kr(self._avg(g['steps'], 'sell'))}"
                )
            if a == "export":
                nxt = next_charge(g)
                if last["socEndKwh"] >= cap * 0.98:
                    why = ", and the battery is full"
                elif nxt:
                    why = f", and refilling from the grid {nxt['when']} is cheaper ({self._kr(nxt['price'])})"
                else:
                    why = ""
                return KEY_EXPORT, (
                    f"Sending solar to the grid: the sell price is {self._kr(self._avg(g['steps'], 'sell'))}{why}"
                )
            out = self._sum(g["steps"], "dischargeKwh")
            if out >= 0.3:
                nxt = next_charge(g)
                price = self._avg(g["steps"], "buy", "dischargeKwh")
                why = f"the grid price is {self._kr(price)}"
                if nxt and price > refill_costs(nxt):
                    why += f", {self._much(nxt['price'], price)}more than refilling from {nxt['when']} ({self._kr(nxt['price'])})"
                return KEY_COVER, (
                    f"Battery covers the house ({self._kwh(out)}), down to {pct(last['socEndKwh'])}: {why}"
                )
            if solar_in >= 0.3:
                return KEY_SOLAR, f"Solar charges the battery to {pct(last['socEndKwh'])}"
            return None

        now_key: str | None = None
        headline: str | None = None
        lines: list[str] = []
        for g in [x for x in segs if x["start"] < now + 24 * HOUR_MS]:
            described = describe(g)
            is_now = g["start"] <= now
            if is_now:
                now_key, headline = described or (
                    KEY_NORMAL,
                    f"Normal self-consumption, battery at {pct(g['steps'][0]['socStartKwh'])}",
                )
            if not described and not is_now:
                continue
            text = described[1] if described else headline
            lines.append(
                ("Now–" + self._hhmm(g["end"]) if is_now else self._span(g["start"], g["end"], now)) + ": " + text
            )
        lines = lines[:10]
        if not headline:
            now_key, headline = KEY_NORMAL, lines[0] if lines else "Normal self-consumption"
        now_pct = level(steps[0]["socStartKwh"]) if steps else None
        return now_key, headline, now_pct, lines
