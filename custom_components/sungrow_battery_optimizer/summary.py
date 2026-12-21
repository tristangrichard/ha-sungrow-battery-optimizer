"""The plan in plain English, and the grid charge windows, as the dashboards read them.

The states and attributes of the plan summary and grid charge plan sensors.
Pure Python, no Home Assistant imports.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, tzinfo
from decimal import ROUND_HALF_UP, Decimal
import math
import re
from typing import Any

from .executor import ChargeState
from .optimizer import QUARTER_MS
from .planner import Plan

# The `controller` attribute: who acts on the plan.
CONTROLLER_OPTIMIZER = "optimizer"  # Control is on: the planner drives the inverter.
CONTROLLER_SHADOW = "shadow"  # Control is off: the plan is only shown.

HOUR_MS = 60 * 60 * 1000
DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
PAST = [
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
        "guardrails": [{"time": g.time, "socKwh": g.soc_kwh} for g in plan.guardrails],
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


def helper_values(
    next_window: Any, charge: ChargeState | None, tz: tzinfo, *, level: float | None = None, now: int | None = None
) -> dict[str, Any]:
    """What goes in the linked start, end and target helpers: the running charge, else the next
    window, else 1970 and 0. A window that has started with its target already reached counts as
    nothing planned."""

    def local(ms: int) -> str:
        return datetime.fromtimestamp(ms / 1000, tz).strftime("%Y-%m-%d %H:%M:%S")

    if charge is not None:
        return {"start": local(charge.start), "end": local(charge.end), "target": charge.target_level}
    reached = (
        next_window is not None
        and now is not None
        and next_window.start <= now
        and level is not None
        and next_window.target_level <= level
    )
    if next_window is not None and not reached:
        return {"start": local(next_window.start), "end": local(next_window.end), "target": next_window.target_level}
    return {"start": "1970-01-01 00:00:00", "end": "1970-01-01 00:00:00", "target": 0}


class Describer:
    """Describes the plan in plain English; keeps today's decision log between calls."""

    def __init__(self, tz: tzinfo, *, currency: str = "kr", blocked_by: str = "iSolarCloud") -> None:
        """Set up."""
        self.tz = tz
        self.currency = currency
        self.blocked_by = blocked_by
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
        return to_fixed(x, 2) + " " + self.currency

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
        self, plan: dict[str, Any] | None, now: int, *, controller: str, kept_log: list | None = None
    ) -> tuple[str, dict[str, Any]]:
        """State and attributes of the plan summary sensor."""
        headline: str | None = None
        now_text: str | None = None
        now_pct: int | None = None
        lines: list[str] = []
        if not plan or now - plan["t"] > 30 * 60 * 1000:
            headline = "No current plan"
        else:
            headline, now_text, now_pct, lines = self._describe_plan(plan, now)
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
        now_key = re.split(r"\d", now_text)[0].strip() if now_text else None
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

    def _describe_plan(self, plan: dict[str, Any], now: int):
        reserve = plan.get("reserveKwh") or 0
        cap = plan["capacityKwh"]

        def level(k: float) -> int:
            return js_round_int(max(0, min(100, (k - reserve) / (cap - reserve) * 100)))

        def pct(k: float) -> str:
            return f"{level(k)}%"

        steps = [s for s in plan["steps"] if s["start"] + QUARTER_MS > now]
        segs: list[dict] = []
        for s in steps:
            if segs and segs[-1]["action"] == s["action"]:
                segs[-1]["steps"].append(s)
            else:
                segs.append({"action": s["action"], "steps": [s]})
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
            return {
                "text": " and ".join(self._span(r["start"], r["end"], now) for r in shown)
                + (" and later" if len(big) > 2 else ""),
                "kwh": self._sum(used, "dischargeKwh"),
                "price": self._avg(used, "buy", "dischargeKwh"),
            }

        def use_text(u: dict) -> str:
            return f"{u['text']} ({self._kwh(u['kwh'])} at {self._kr(u['price'])})"

        def describe(g: dict) -> str | None:
            first = g["steps"][0]
            last = g["steps"][-1]
            blocked = all(s.get("noDischarge") for s in g["steps"])
            a = g["action"]
            if a == "charge":
                grid = self._sum(g["steps"], "gridChargeKwh")
                price = self._avg(g["steps"], "buy", "gridChargeKwh")
                kw = max((s.get("gridChargeKwh") or 0) for s in g["steps"]) / 0.25
                u = uses_after(g["end"], 3)
                guard = next(
                    (x for x in plan.get("guardrails") or [] if g["start"] <= x["time"] <= g["end"] + 8 * HOUR_MS), None
                )
                if guard and (not u or u["kwh"] < grid / 2):
                    why = f", to be full by {self._hhmm(guard['time'])} before an expensive day"
                elif (
                    u
                    and u.get("via")
                    and u["price"] > price
                    and self._avg(u["via"]["steps"], "buy", "gridChargeKwh") > price
                ):
                    via = u["via"]
                    why = (
                        f": cheaper than the {self._span(via['start'], via['end'], now)} charge at "
                        f"{self._kr(self._avg(via['steps'], 'buy', 'gridChargeKwh'))}, and kept to cover {use_text(u)}"
                    )
                elif u and u["price"] > price:
                    why = f", to cover {use_text(u)}"
                elif u:
                    why = f", used {use_text(u)}"
                else:
                    why = ""
                bursts = (
                    f", in the {sum(1 for s in g['steps'] if s['action'] == 'charge')} cheapest quarters"
                    if g.get("bursts")
                    else ""
                )
                return (
                    f"Charge from the grid to {pct(last['socEndKwh'])} at {self._kr(price)}"
                    f" ({self._kwh(grid)}, {to_fixed(kw, 1)} kW{bursts}){why}"
                )
            if a == "hold":
                u = uses_after(g["end"])
                price = self._avg(g["steps"], "buy")
                nxt = next((x for x in segs if x["action"] == "charge" and x["start"] >= g["end"]), None)
                refill = self._avg(nxt["steps"], "buy", "gridChargeKwh") if nxt else None
                if blocked:
                    why = f" ({self.blocked_by} blocks discharge now anyway)"
                elif first["socStartKwh"] <= reserve + 0.3:
                    why = " (the battery is at its reserve)"
                elif u:
                    why = f", saving it for {use_text(u)}"
                elif nxt and refill / 0.9 + 0.1 >= price:
                    why = (
                        f"; using it now and refilling at {self._kr(refill)} {self._span(nxt['start'], nxt['end'], now)}"
                        " would cost more with the losses"
                    )
                else:
                    why = ""
                return f"Hold the battery at {pct(first['socStartKwh'])}: the house runs on the grid at {self._kr(price)}{why}"
            if a == "limit":
                u = uses_after(g["end"])
                kw = max((s.get("powerKw") or 0) for s in g["steps"])
                return (
                    f"Let the battery give at most {to_fixed(kw, 1)} kW at {self._kr(self._avg(g['steps'], 'buy'))}"
                    + (f", saving the rest for {use_text(u)}" if u else "")
                )
            if a == "sell":
                return (
                    f"Sell from the battery ({self._kwh(self._sum(g['steps'], 'dischargeKwh'))}) at "
                    f"{self._kr(self._avg(g['steps'], 'sell'))}, down to {pct(last['socEndKwh'])}"
                )
            if a == "export":
                nxt = next((x for x in segs if x["action"] == "charge" and x["start"] >= g["end"]), None)
                if last["socEndKwh"] >= cap * 0.98:
                    why = ", the battery is full"
                elif nxt:
                    why = f"; refilling from the grid {self._span(nxt['start'], nxt['end'], now)} is cheaper"
                else:
                    why = ""
                return f"Send solar to the grid at {self._kr(self._avg(g['steps'], 'sell'))} instead of storing it{why}"
            out = self._sum(g["steps"], "dischargeKwh")
            solar_in = max(0, last["socEndKwh"] - first["socStartKwh"])
            if out >= 0.3:
                return (
                    f"Battery covers the house ({self._kwh(out)} at {self._kr(self._avg(g['steps'], 'buy', 'dischargeKwh'))}),"
                    f" down to {pct(last['socEndKwh'])}"
                )
            if solar_in >= 0.3:
                return f"Solar charges the battery to {pct(last['socEndKwh'])}"
            return None

        headline: str | None = None
        lines: list[str] = []
        for g in [x for x in segs if x["start"] < now + 24 * HOUR_MS]:
            text = describe(g)
            is_now = g["start"] <= now
            if is_now:
                headline = text or f"Normal self-consumption, battery at {pct(g['steps'][0]['socStartKwh'])}"
            if not text and not is_now:
                continue
            lines.append(
                ("Now–" + self._hhmm(g["end"]) if is_now else self._span(g["start"], g["end"], now))
                + ": "
                + (text or headline)
            )
        lines = lines[:8]
        if not headline:
            headline = lines[0] if lines else "Normal self-consumption"
        now_pct = level(steps[0]["socStartKwh"]) if steps else None
        return headline, headline, now_pct, lines
