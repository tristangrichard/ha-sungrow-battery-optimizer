"""Shared test fixtures."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from custom_components.sungrow_battery_optimizer.optimizer import QUARTER_MS, Battery, Quarter

TZ = ZoneInfo("Europe/Copenhagen")
Q = QUARTER_MS
START = int(datetime(2026, 11, 27, tzinfo=TZ).timestamp() * 1000)


def battery(soc: float, **extra) -> Battery:
    """A 9.6 kWh battery."""
    args = {
        "capacity_kwh": 9.6,
        "soc_kwh": soc,
        "min_soc_kwh": 0.96,
        "max_charge_kw": 4.5,
        "max_discharge_kw": 4.5,
        "charge_efficiency": 0.94,
        "discharge_efficiency": 0.95,
    }
    args.update(extra)
    return Battery(**args)


def day(*, buy, hours=24, start_hour=0, sell=lambda h: 0.5, pv=lambda h: 0, load=lambda h: 0.2) -> list[Quarter]:
    """One quarter per hours x 4, price/solar/load per hour of the day."""
    out = []
    for i in range(hours * 4):
        h = start_hour + i / 4
        out.append(
            Quarter(start=START + (start_hour * 4 + i) * Q, buy=buy(h), sell=sell(h), pv_kwh=pv(h), load_kwh=load(h))
        )
    return out


def at(steps, hour):
    """The step starting at an hour of the test day."""
    return next(s for s in steps if s.start == START + int(hour * 4) * Q)


def local_ms(*args) -> int:
    """Epoch ms of a local Copenhagen time."""
    return int(datetime(*args, tzinfo=TZ).timestamp() * 1000)
