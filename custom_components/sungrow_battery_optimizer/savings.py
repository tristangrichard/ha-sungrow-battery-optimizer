"""What the battery really saves: a running account of the energy in it and what that cost.

Pure Python. Charging puts energy and its cost in the account: grid energy at the buy price,
solar at the export price it would have earned. Discharging takes energy out at its average
cost, and saves the buy price of what it delivers to the house (the sell price of what is
exported) less that cost. The battery's power also feeds the inverter itself. The grid supplies
that draw when the battery rests, so covering it saves the buy price too.

The energy in the account is the measured energy above the reserve, so losses inside the
battery don't leave energy behind that never existed: their cost falls on what is left.
Energy already in the battery at the start, or that arrived while nobody was measuring, has
no known cost. It is used first and not counted.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
from typing import Any

MAX_STEP_MS = 5 * 60 * 1000  # longer between two samples (a restart) isn't measured
EXPORT_MIN_W = 200  # less than this beyond the house's use is the inverter's own draw, not export
DRAW_MIN_SAMPLES = 30  # minutes of discharging before the measured draw is used
DRAW_WINDOW = 240  # minutes the average looks back over
DRAW_MIN_BATTERY_W = 100  # less than this isn't running the house
DRAW_MAX_SOLAR_W = 20
DRAW_MAX_W = 300


@dataclass
class Flow:
    """Power now, in W. ``battery_w`` is at the battery: positive discharges, negative charges."""

    battery_w: float
    house_w: float | None  # everything that uses power, the car included
    solar_w: float
    buy: float
    sell: float


@dataclass
class InverterDraw:
    """What the battery gives beyond the house's use while it runs the house: the inverter's own draw.

    A running average over the last hours of discharging. The house-load forecast doesn't
    include it, so the planner adds it.
    """

    watts: float = 0.0
    samples: int = 0

    @classmethod
    def load(cls, data: Mapping[str, Any] | None) -> InverterDraw:
        """From storage."""
        data = data or {}
        return cls(float(data.get("watts", 0.0)), int(data.get("samples", 0)))

    @property
    def known_w(self) -> float:
        """The draw in W, 0 until there are enough samples."""
        return self.watts if self.samples >= DRAW_MIN_SAMPLES else 0.0

    def sample(self, flow: Flow) -> None:
        """Every minute. Only counts while the battery alone runs the house."""
        if flow.house_w is None or flow.battery_w < DRAW_MIN_BATTERY_W or flow.solar_w > DRAW_MAX_SOLAR_W:
            return
        extra = flow.battery_w + flow.solar_w - flow.house_w
        if not 0 <= extra <= DRAW_MAX_W:
            return  # the grid helps, the battery exports, or the readings are from different moments
        self.samples = min(self.samples + 1, DRAW_WINDOW)
        self.watts += (extra - self.watts) / self.samples


@dataclass
class SavingsLedger:
    """The account. Money in the currency of the prices, energy in kWh."""

    total: float = 0.0
    today: float = 0.0
    month: float = 0.0
    year: float = 0.0
    day: str | None = None  # local date (YYYY-MM-DD) of the last sample
    since: int | None = None  # ms
    last: int | None = None  # ms of the last sample
    energy_kwh: float = 0.0  # above the reserve, ``unknown_kwh`` included
    unknown_kwh: float = 0.0  # of which the cost isn't known
    stored_cost: float = 0.0  # cost of the rest
    delivered_kwh: float = 0.0
    avoided: float = 0.0  # what the delivered energy would have cost
    cost: float = 0.0  # what it did cost
    wear: float = 0.0  # wear, at the planner's rate; not part of the savings

    @classmethod
    def load(cls, data: Mapping[str, Any] | None) -> SavingsLedger:
        """From storage; unknown keys are ignored."""
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in (data or {}).items() if k in known})

    def as_dict(self) -> dict[str, Any]:
        """For storage."""
        return asdict(self)

    @property
    def cost_per_kwh(self) -> float | None:
        """Average cost of the energy in the battery."""
        known = self.energy_kwh - self.unknown_kwh
        return self.stored_cost / known if known > 0.05 else None

    def roll(self, day: str) -> None:
        """Start a new day, and a new month and year when the date is in one."""
        if self.day == day:
            return
        old = self.day or ""
        self.day = day
        self.today = 0.0
        if old[:7] != day[:7]:
            self.month = 0.0
        if old[:4] != day[:4]:
            self.year = 0.0

    def tick(
        self,
        now: int,
        day: str,
        flow: Flow,
        measured_kwh: float | None,
        *,
        charge_efficiency: float,
        discharge_efficiency: float,
        wear_cost_per_kwh: float = 0.0,
    ) -> None:
        """Account for the time since the last sample. ``measured_kwh`` is the energy above the reserve."""
        self.roll(day)
        if self.last is None:
            if measured_kwh is None:
                return  # wait until it's known what was in the battery already
            self.since = self.since or now
            self.last = now
            self.energy_kwh = self.unknown_kwh = max(0.0, measured_kwh)
            return
        step = now - self.last
        if step <= 0:
            return
        if step > MAX_STEP_MS:
            if measured_kwh is None:
                return
            self.last = now
            self._resync(max(0.0, measured_kwh))
            return
        self.last = now
        kwh = flow.battery_w * step / 3.6e9
        if kwh < 0:
            self._charge(-kwh, step, flow, charge_efficiency)
        elif kwh > 0:
            self._discharge(kwh, step, flow, discharge_efficiency, wear_cost_per_kwh)
        if measured_kwh is not None:
            self.energy_kwh = max(0.0, measured_kwh)
        self.unknown_kwh = min(self.unknown_kwh, self.energy_kwh)

    def _resync(self, measured: float) -> None:
        """After a gap: what left takes its cost along uncounted, what arrived has no known cost."""
        if measured > self.energy_kwh:
            self.unknown_kwh += measured - self.energy_kwh
        elif self.energy_kwh > 0:
            kept = measured / self.energy_kwh
            self.unknown_kwh *= kept
            self.stored_cost *= kept
        self.energy_kwh = measured

    def _charge(self, kwh: float, step: int, flow: Flow, efficiency: float) -> None:
        drawn = kwh / efficiency
        surplus = max(0.0, flow.solar_w - (flow.house_w or 0.0)) * step / 3.6e9
        solar = min(drawn, surplus)
        self.stored_cost += solar * max(0.0, flow.sell) + (drawn - solar) * flow.buy
        self.energy_kwh += kwh

    def _discharge(self, kwh: float, step: int, flow: Flow, efficiency: float, wear_rate: float) -> None:
        unknown = min(self.unknown_kwh, kwh)
        known = self.energy_kwh - self.unknown_kwh
        self.unknown_kwh -= unknown
        self.energy_kwh = max(0.0, self.energy_kwh - kwh)
        counted = kwh - unknown
        if counted <= 0:
            return
        cost = self.stored_cost * min(1.0, counted / known) if known > 0 else self.stored_cost
        self.stored_cost -= cost

        delivered_w = flow.battery_w * efficiency
        exported_w = 0.0
        if flow.house_w is not None:
            need_w = max(0.0, flow.house_w - flow.solar_w)
            extra_w = delivered_w - need_w
            if extra_w > EXPORT_MIN_W:
                exported_w = extra_w
                delivered_w = need_w
            elif need_w <= 0:
                delivered_w = 0.0  # solar runs the house and the inverter: no grid power avoided
        hours = step / 3.6e6 * counted / kwh
        avoided = (delivered_w * flow.buy + exported_w * flow.sell) / 1000 * hours
        self.delivered_kwh += (delivered_w + exported_w) / 1000 * hours
        self.avoided += avoided
        self.cost += cost
        self.wear += counted * wear_rate
        saved = avoided - cost
        self.total += saved
        self.today += saved
        self.month += saved
        self.year += saved
