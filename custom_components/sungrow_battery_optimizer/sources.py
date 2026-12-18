"""Reads price lists and solar forecasts out of other integrations' state attributes.

Pure Python: each function takes the attributes dict of a state and returns a
{quarter or hour start in epoch ms: value} map, so any price or forecast integration that
publishes a list of periods works. Formats understood:

Prices (buy and sell):
- ``prices``: [{start, end?, price}] (Strømligning)
- ``raw_today`` / ``raw_tomorrow``: [{start, end, value}] (Nord Pool) or [{hour, price}]
  (Energi Data Service)
- ``today`` / ``tomorrow`` with ``*_start``-less lists are not supported: they carry no times.
- ``data`` / ``forecast``: [{start_time|start, price|value|price_per_kwh}]

Solar forecast:
- ``forecast``: [{datetime, watts, p10?}] (Helios)
- ``detailedForecast`` / ``detailedHourly``: [{period_start, pv_estimate, pv_estimate10?}] in kW
  (Solcast)
- ``watts``: {iso time: W} (Forecast.Solar style, Open-Meteo Solar Forecast)
- ``wh_period``: {iso time: Wh in the period starting there}
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime
import math
from typing import Any

from .optimizer import QUARTER_MS

PRICE_LIST_KEYS = ("prices", "raw_today", "raw_tomorrow", "data", "forecast")
PRICE_START_KEYS = ("start", "hour", "start_time", "startsAt", "time")
PRICE_VALUE_KEYS = ("price", "value", "total", "price_per_kwh")


def to_ms(value: Any) -> int | None:
    """Epoch ms from an ISO string, a datetime or a number (seconds or ms)."""
    if isinstance(value, datetime):
        return int(value.timestamp() * 1000)
    if isinstance(value, (int, float)) and math.isfinite(value):
        return int(value if value > 1e11 else value * 1000)
    if isinstance(value, str):
        try:
            return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000)
        except ValueError:
            return None
    return None


def _num(value: Any) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def parse_prices(attributes: Mapping[str, Any] | None) -> dict[int, float]:
    """{period start (ms): price} from one entity's attributes."""
    out: dict[int, float] = {}
    if not attributes:
        return out
    for key in PRICE_LIST_KEYS:
        items = attributes.get(key)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, Mapping):
                continue
            start = next((to_ms(item[k]) for k in PRICE_START_KEYS if k in item), None)
            price = next((_num(item[k]) for k in PRICE_VALUE_KEYS if k in item), None)
            if start is not None and price is not None:
                out[start] = price
    return out


def merge_prices(attribute_sets: Iterable[Mapping[str, Any] | None]) -> dict[int, float]:
    """Price maps of several entities (today's and tomorrow's, say) in one."""
    out: dict[int, float] = {}
    for attrs in attribute_sets:
        out.update(parse_prices(attrs))
    return out


def _spread(out: dict[int, float], start: int, step_ms: int, kwh: float) -> None:
    """Spread a forecast bucket's energy evenly over the quarters it covers."""
    if step_ms <= 0:
        return
    if step_ms < QUARTER_MS:
        q = start // QUARTER_MS * QUARTER_MS
        out[q] = out.get(q, 0.0) + kwh
        return
    t = start
    while t < start + step_ms:
        out[t] = kwh * QUARTER_MS / step_ms
        t += QUARTER_MS


def parse_solar(
    attributes: Mapping[str, Any] | None, safety_factor: float = 0.75
) -> tuple[dict[int, float], str | None]:
    """{quarter start (ms): kWh} from one forecast entity, and which values it used.

    A p10 (pessimistic) forecast is used as it is; a plain forecast is scaled by
    ``safety_factor``, since a plan that counts on sun that doesn't come costs more than one
    that buys a little too much.
    """
    out: dict[int, float] = {}
    if not attributes:
        return out, None

    helios = attributes.get("forecast")
    if isinstance(helios, list) and len(helios) > 1 and isinstance(helios[0], Mapping) and "datetime" in helios[0]:
        t0, t1 = to_ms(helios[0]["datetime"]), to_ms(helios[1]["datetime"])
        if t0 is not None and t1 is not None:
            step = t1 - t0
            used_p10 = False
            for p in helios:
                s = to_ms(p.get("datetime"))
                if s is None:
                    continue
                p10 = _num(p.get("p10"))
                if p10 is not None:
                    used_p10 = True
                    watts = p10
                else:
                    watts = (_num(p.get("watts")) or 0) * safety_factor
                _spread(out, s, step, watts * step / 3600000 / 1000)
            return out, "p10" if used_p10 else f"forecast x {safety_factor}"

    for key in ("detailedForecast", "detailedHourly"):
        items = attributes.get(key)
        if not isinstance(items, list) or not items:
            continue
        starts = [to_ms(p.get("period_start")) for p in items if isinstance(p, Mapping)]
        step = (starts[1] - starts[0]) if len(starts) > 1 and None not in starts[:2] else 3600000
        used_p10 = False
        for p in items:
            s = to_ms(p.get("period_start"))
            if s is None:
                continue
            p10 = _num(p.get("pv_estimate10"))
            if p10 is not None:
                used_p10 = True
                kw = p10
            else:
                kw = (_num(p.get("pv_estimate")) or 0) * safety_factor
            _spread(out, s, step, kw * step / 3600000)
        return out, "p10" if used_p10 else f"forecast x {safety_factor}"

    for key, is_energy in (("wh_period", True), ("watts", False)):
        series = attributes.get(key)
        if not isinstance(series, Mapping) or len(series) < 2:
            continue
        points = sorted((t, _num(v) or 0) for k, v in series.items() if (t := to_ms(k)) is not None)
        for i, (s, v) in enumerate(points):
            step = (points[i + 1][0] - s) if i + 1 < len(points) else (points[1][0] - points[0][0])
            if step > 3 * 3600000:  # overnight gap: the last value isn't a whole night's power
                step = points[1][0] - points[0][0]
            kwh = v / 1000 if is_energy else v * step / 3600000 / 1000
            _spread(out, s, step, kwh * safety_factor)
        return out, f"forecast x {safety_factor}"
    return out, None


def merge_solar(
    attribute_sets: Iterable[Mapping[str, Any] | None], safety_factor: float = 0.75
) -> tuple[dict[int, float], str | None]:
    """Forecasts of several entities (today and tomorrow) in one; the first entity wins."""
    out: dict[int, float] = {}
    source = None
    for attrs in attribute_sets:
        part, kind = parse_solar(attrs, safety_factor)
        for k, v in part.items():
            out.setdefault(k, v)
        source = source or kind
    return out, source
