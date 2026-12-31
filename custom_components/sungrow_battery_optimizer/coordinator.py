"""Coordinator: reads Home Assistant, plans every quarter, and carries out the plan."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta
from functools import partial
import logging
import math
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .adapters import Adapter, Write, make_adapter
from .const import (
    CONF_BUY_PRICE_ENTITIES,
    CONF_CAPACITY_ENTITY,
    CONF_CAPACITY_KWH,
    CONF_CHARGE_EFFICIENCY,
    CONF_DISCHARGE_EFFICIENCY,
    CONF_DISCHARGE_WINDOWS,
    CONF_ENERGY_ENTITY,
    CONF_EV_POWER_ENTITY,
    CONF_EV_THRESHOLD_W,
    CONF_EXPORT_LIMIT_BELOW,
    CONF_FALLBACK_LOAD_KW,
    CONF_HOUSE_LOAD_ENTITY,
    CONF_LEVEL_ENTITY,
    CONF_LEVEL_SCALE,
    CONF_LOAD_INCLUDES_EV,
    CONF_LOAD_PERCENTILE,
    CONF_MAIN_FUSE_KW,
    CONF_MAX_CHARGE_KW,
    CONF_MAX_DISCHARGE_KW,
    CONF_MAX_SOC_ENTITY,
    CONF_MIN_CHARGE_W,
    CONF_NO_DISCHARGE_FROM,
    CONF_NO_DISCHARGE_TO,
    CONF_POWER_ENTITY,
    CONF_POWER_SIGN,
    CONF_RESERVE_PCT,
    CONF_SELL_PRICE_ENTITIES,
    CONF_SOLAR_FORECAST_ENTITIES,
    CONF_SOLAR_POWER_ENTITY,
    CONF_SOLAR_SAFETY_FACTOR,
    CONF_WEAR_COST,
    CONF_WEEKEND_SCHEDULE,
    CONF_WEEKEND_WINDOWS,
    DECISION_LOG_MAX,
    DEFAULTS,
    DOMAIN,
    HISTORY_DAYS,
    LEVEL_SCALE_USABLE,
    LOAD_WINDOW_QUARTERS,
    POWER_SIGN_CHARGING,
    STORAGE_VERSION,
)
from .executor import ChargeState, ChargeThrottle, Decision, decide, export_limited, plan_is_fresh, window_now
from .optimizer import QUARTER_MS, automatic_wear_cost, build_load_profile
from .planner import DischargeSchedule, Plan, PlannerInputs, PlannerSettings, Window, lookup, make_plan, parse_window
from .savings import Flow, InverterDraw, SavingsLedger
from .sources import merge_prices, merge_solar
from .summary import (
    CONTROLLER_OPTIMIZER,
    CONTROLLER_SHADOW,
    Describer,
    grid_charge_plan,
    plan_dict,
)
from .summer import FULL, SummerLimit

_LOGGER = logging.getLogger(__name__)

RESTART_CHECK = timedelta(seconds=20)
SAMPLE_INTERVAL = timedelta(minutes=1)
SAVINGS_SAVE_MS = 5 * 60 * 1000  # how often the savings are written to disk
MIN_SAMPLES = 10  # of 15: a quarter with fewer (a restart mid-quarter) isn't recorded


def _num(hass: HomeAssistant, entity_id: str | None) -> float | None:
    if not entity_id:
        return None
    state = hass.states.get(entity_id)
    if state is None:
        return None
    try:
        v = float(state.state)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(v):
        return None
    unit = state.attributes.get("unit_of_measurement")
    if unit in ("kW", "kWh"):
        return v * 1000 if unit == "kW" else v
    if unit == "Wh":
        return v / 1000
    return v


def _time(value: Any) -> time | None:
    if not value:
        return None
    if isinstance(value, time):
        return value
    try:
        return time.fromisoformat(str(value))
    except ValueError:
        return None


@dataclass
class Snapshot:
    """What the entities show."""

    plan: Plan | None = None
    decision: Decision | None = None
    enabled: bool = True
    control_enabled: bool = False
    export_limit_allowed: bool = True
    export_limited: bool = False
    export_reason: str | None = None
    decisions: list[dict[str, Any]] = field(default_factory=list)
    grid_plan: tuple[str, dict[str, Any]] | None = None
    summary: tuple[str, dict[str, Any]] | None = None
    grid_charging_allowed: bool = True
    gentle_charging: bool = False
    gentle_min_w: float | None = None  # None = the default
    level: float | None = None
    last_error: str | None = None
    solar_source: str | None = None
    learned_quarters: int = 0
    warnings: list[str] = field(default_factory=list)


class PlannerCoordinator(DataUpdateCoordinator[Snapshot]):
    """Plans each quarter and runs the execution rules."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Set up from the config entry."""
        super().__init__(hass, _LOGGER, config_entry=entry, name=DOMAIN, update_interval=None)
        self.conf: dict[str, Any] = {**DEFAULTS, **entry.data, **entry.options}
        self._title = entry.title
        self.tz = dt_util.get_default_time_zone()
        self.adapter: Adapter = make_adapter(hass, self.conf)
        self._history_store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.history")
        self._state_store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.state")
        self._savings_store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.savings")
        self.savings = SavingsLedger()
        self.inverter_draw = InverterDraw()
        self._savings_saved = 0
        self.history: list[dict[str, Any]] = []
        self._acc: dict[str, Any] | None = None
        self.charge: ChargeState | None = None
        self.throttle = ChargeThrottle()
        self.charge_w = 0  # what the charge gets within the main fuse, 0 while it's paused
        # What the inverter held before its limits were changed. Kept until it holds that again.
        self.originals: dict[str, float | str] = {}
        self._last_read: dict[str, float] = {}
        self.snapshot = Snapshot()
        self.summer = SummerLimit(southern=hass.config.latitude < 0)
        self._max_soc_read: float = FULL
        self._replan_tried: int | None = None
        self._ev_charging: bool | None = None
        self.discharge_schedule: DischargeSchedule | None = None  # as last read from the inverter
        self._unsubs: list[Any] = []
        self._unsub_started: Callable[[], None] | None = None
        self._restored_log: list | None = None
        currency = hass.config.currency
        self.describer = Describer(self.tz, currency="kr" if currency in ("DKK", "SEK", "NOK") else currency)
        self.data = self.snapshot

    # ---- settings -------------------------------------------------------------------------

    def is_current(self, entry: ConfigEntry) -> bool:
        """The planner runs with these settings and this name already."""
        return self.conf == {**DEFAULTS, **entry.data, **entry.options} and self._title == entry.title

    async def async_set_load_percentile(self, value: float) -> None:
        """Change the option in place, without a reload, and plan with it."""
        if value == self.conf[CONF_LOAD_PERCENTILE]:
            return
        self.conf[CONF_LOAD_PERCENTILE] = value
        entry = self.config_entry
        self.hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_LOAD_PERCENTILE: value})
        self.async_update_listeners()
        await self.async_plan("load percentile")

    @property
    def settings(self) -> PlannerSettings:
        """Planner settings from the options."""
        c = self.conf
        fuse = c.get(CONF_MAIN_FUSE_KW)
        return PlannerSettings(
            capacity_kwh=float(c[CONF_CAPACITY_KWH]),
            reserve_pct=float(c[CONF_RESERVE_PCT]),
            max_charge_kw=float(c[CONF_MAX_CHARGE_KW]),
            max_discharge_kw=float(c[CONF_MAX_DISCHARGE_KW]),
            min_charge_w=float(c[CONF_MIN_CHARGE_W]),
            charge_efficiency=float(c[CONF_CHARGE_EFFICIENCY]),
            discharge_efficiency=float(c[CONF_DISCHARGE_EFFICIENCY]),
            wear_cost_per_kwh=None if (wear := c.get(CONF_WEAR_COST)) is None else float(wear),
            no_discharge_from=_time(c.get(CONF_NO_DISCHARGE_FROM)),
            no_discharge_to=_time(c.get(CONF_NO_DISCHARGE_TO)),
            discharge_schedule=self.discharge_schedule,
            main_fuse_kw=float(fuse) if fuse else None,
            ev_threshold_w=float(c[CONF_EV_THRESHOLD_W]),
            gentle_charging=self.snapshot.gentle_charging,
            gentle_min_w=self.snapshot.gentle_min_w,
        )

    def wear_cost_per_kwh(self) -> float:
        """The wear cost that is set, else the automatic one from the known prices."""
        wear = self.conf.get(CONF_WEAR_COST)
        return automatic_wear_cost(self.buy_prices().values()) if wear is None else float(wear)

    @property
    def window_entities(self) -> list[str]:
        """Entities that hold the inverter's discharge schedule."""
        c = self.conf
        if not c.get(CONF_DISCHARGE_WINDOWS):
            return []
        flag = c.get(CONF_WEEKEND_SCHEDULE)
        return [*c[CONF_DISCHARGE_WINDOWS], *(c.get(CONF_WEEKEND_WINDOWS) or []), *([flag] if flag else [])]

    def _read_windows(self, ids: list[str]) -> tuple[Window, ...] | None:
        """The windows of these sensors, None unless every one can be read."""
        windows = [parse_window(s.state if (s := self.hass.states.get(e)) else None) for e in ids]
        return None if None in windows else tuple(w for w in windows if w is not None)

    def _read_schedule(self) -> DischargeSchedule | None:
        """The inverter's discharge schedule, None when it can't be read now."""
        c = self.conf
        if not c.get(CONF_DISCHARGE_WINDOWS) or (weekday := self._read_windows(c[CONF_DISCHARGE_WINDOWS])) is None:
            return None
        if not c.get(CONF_WEEKEND_WINDOWS):
            return DischargeSchedule(weekday)
        if flag := c.get(CONF_WEEKEND_SCHEDULE):
            state = self.hass.states.get(flag)
            if state is None or state.state not in ("on", "off"):
                return None
            if state.state == "off":
                return DischargeSchedule(weekday)
        weekend = self._read_windows(c[CONF_WEEKEND_WINDOWS])
        return None if weekend is None else DischargeSchedule(weekday, weekend)

    def update_schedule(self) -> bool:
        """Take over the inverter's schedule. While it can't be read, the last one stays. True if it changed."""
        schedule = self._read_schedule()
        if schedule is None or schedule == self.discharge_schedule:
            return False
        self.discharge_schedule = schedule
        return True

    @property
    def full_discharge_w(self) -> int:
        """Discharge limit with no restriction."""
        return round(float(self.conf[CONF_MAX_DISCHARGE_KW]) * 1000)

    def capacity_kwh(self) -> float:
        """Measured capacity if there's a sensor, else the configured one."""
        return _num(self.hass, self.conf.get(CONF_CAPACITY_ENTITY)) or float(self.conf[CONF_CAPACITY_KWH])

    @property
    def can_limit_level(self) -> bool:
        """There's an entity for the inverter's highest battery level."""
        return bool(self.conf.get(CONF_MAX_SOC_ENTITY))

    def max_soc(self) -> float:
        """The highest battery level (%) the inverter holds now. The last one read while it's unavailable."""
        if self.can_limit_level:
            value = self.adapter.read(self.conf[CONF_MAX_SOC_ENTITY])
            if isinstance(value, (int, float)) and 0 < value <= FULL:
                self._max_soc_read = value
        return self._max_soc_read

    def own_max_soc(self) -> float:
        """The highest battery level without the summer limit: what the inverter held before it."""
        original = self.originals.get(self.conf.get(CONF_MAX_SOC_ENTITY, ""))
        return original if isinstance(original, (int, float)) else self.max_soc()

    def max_soc_plan(self) -> dict[date, float]:
        """The highest battery level (%) today and on the days prices can be known for."""
        today = dt_util.now().date()
        own = self.own_max_soc()
        days = [today + timedelta(days=i) for i in range(3)]
        return {d: min(own, self.summer.level(d, today)) for d in days}

    def _counted_from_reserve(self, level: float) -> float:
        """The share (%) of all energy above the reserve, from a level that is 100% at the inverter's maximum."""
        if (top := self.max_soc()) >= FULL:
            return level
        reserve = float(self.conf[CONF_RESERVE_PCT])
        return level * max(0.0, top - reserve) / (100 - reserve)

    def usable_level(self) -> float | None:
        """Battery level on the scale charge targets use: 0% = reserve, 100% = full."""
        level = _num(self.hass, self.conf.get(CONF_LEVEL_ENTITY))
        if level is None:
            return None
        if self.conf.get(CONF_LEVEL_SCALE) == LEVEL_SCALE_USABLE:
            return self._counted_from_reserve(level)
        cap = self.capacity_kwh()
        reserve = cap * float(self.conf[CONF_RESERVE_PCT]) / 100
        return (level / 100 * cap - reserve) / (cap - reserve) * 100

    def stored_kwh(self) -> float | None:
        """Energy in the battery: the energy sensor, else worked out from the level."""
        kwh = _num(self.hass, self.conf.get(CONF_ENERGY_ENTITY))
        if kwh is not None:
            return kwh
        level = _num(self.hass, self.conf.get(CONF_LEVEL_ENTITY))
        if level is None:
            return None
        cap = self.capacity_kwh()
        if self.conf.get(CONF_LEVEL_SCALE) == LEVEL_SCALE_USABLE:
            reserve = cap * float(self.conf[CONF_RESERVE_PCT]) / 100
            return reserve + self._counted_from_reserve(level) / 100 * (cap - reserve)
        return level / 100 * cap

    @property
    def load_includes_ev(self) -> bool:
        """The house load sensor counts the EV charger too."""
        return bool(self.conf[CONF_LOAD_INCLUDES_EV])

    def ev_w(self) -> float:
        """EV charger power (W), 0 without a sensor."""
        return max(0.0, _num(self.hass, self.conf.get(CONF_EV_POWER_ENTITY)) or 0.0)

    def ev_charging(self) -> bool:
        """The car draws power."""
        return self.ev_w() > float(self.conf[CONF_EV_THRESHOLD_W])

    def house_w(self) -> float | None:
        """House load without the EV (W)."""
        load = _num(self.hass, self.conf.get(CONF_HOUSE_LOAD_ENTITY))
        if load is None:
            return None
        return max(0.0, load - self.ev_w()) if self.load_includes_ev else max(0.0, load)

    def total_w(self) -> float | None:
        """Everything that uses power, the EV included (W)."""
        load = _num(self.hass, self.conf.get(CONF_HOUSE_LOAD_ENTITY))
        return load if load is None or self.load_includes_ev else load + self.ev_w()

    def pv_w(self) -> float:
        """Solar power now (W)."""
        return max(0.0, _num(self.hass, self.conf.get(CONF_SOLAR_POWER_ENTITY)) or 0.0)

    def _last_known(self, key: str) -> float | None:
        """A power sensor's value (W), the last one read while it can't be read now."""
        entity_id = self.conf.get(key)
        value = _num(self.hass, entity_id)
        if value is not None:
            self._last_read[key] = value
        return self._last_read.get(key)

    def fuse_room_w(self) -> float | None:
        """What the main fuse leaves for charging the battery now, None without a fuse limit.

        Without any reading of the house, or of a car the house load leaves out, nothing is known
        to be free.
        """
        fuse = self.conf.get(CONF_MAIN_FUSE_KW)
        ev = self._last_known(CONF_EV_POWER_ENTITY)
        house = self._last_known(CONF_HOUSE_LOAD_ENTITY)
        if not fuse:
            return None
        if house is None or (ev is None and not self.load_includes_ev):
            return 0.0
        ev = max(0.0, ev or 0.0)
        # A total that includes the car can lag behind the charger's own reading.
        used = max(house, ev) if self.load_includes_ev else max(0.0, house) + ev
        return float(fuse) * 1000 - used - self.inverter_draw.known_w + self.pv_w()

    def _attrs(self, ids: list[str] | None) -> list[Mapping[str, Any] | None]:
        out = []
        for eid in ids or []:
            state = self.hass.states.get(eid)
            out.append(state.attributes if state else None)
        return out

    def sell_prices(self) -> dict[int, float]:
        """Sell prices from the configured entities."""
        return merge_prices(self._attrs(self.conf.get(CONF_SELL_PRICE_ENTITIES)))

    def sell_now(self, now_ms: int) -> float | None:
        """The export price now: this quarter's (or hour's) price, else the first entity's state."""
        price = lookup(self.sell_prices(), now_ms // QUARTER_MS * QUARTER_MS)
        if price is not None:
            return price
        for ent in self.conf.get(CONF_SELL_PRICE_ENTITIES) or []:
            if (state := self.hass.states.get(ent)) is not None:
                try:
                    return float(state.state)
                except ValueError:
                    continue
        return None

    def buy_prices(self) -> dict[int, float]:
        """Buy prices from the configured entities."""
        return merge_prices(self._attrs(self.conf.get(CONF_BUY_PRICE_ENTITIES)))

    # ---- lifecycle ------------------------------------------------------------------------

    async def async_setup(self) -> None:
        """Load stored state and start the timers."""
        stored = await self._history_store.async_load() or {}
        # Learned with the car counted the other way, the history is wrong: read it again.
        if stored.get(CONF_LOAD_INCLUDES_EV, True) == self.load_includes_ev:
            self.history = stored.get("quarters", [])
        stored = await self._savings_store.async_load()
        self.savings = SavingsLedger.load(stored)
        self.inverter_draw = InverterDraw.load((stored or {}).get("inverter_draw"))
        self.savings.roll(dt_util.now().date().isoformat())
        state = await self._state_store.async_load() or {}
        self.snapshot.enabled = bool(state.get("enabled", True))
        self.snapshot.control_enabled = bool(state.get("control_enabled", False))
        self.snapshot.export_limited = bool(state.get("export_limited", False))
        self.snapshot.export_limit_allowed = bool(state.get("export_limit_allowed", True))
        self.snapshot.decisions = list(state.get("decisions", []))
        self.snapshot.grid_charging_allowed = bool(state.get("grid_charging_allowed", True))
        self.snapshot.gentle_charging = bool(state.get("gentle_charging", False))
        self.snapshot.gentle_min_w = state.get("gentle_min_w")
        self.summer.load(state.get("summer_limit"))
        if not self.can_limit_level:
            self.summer.on = False
        self.originals = dict(state.get("originals") or {})
        if charge := state.get("charge"):
            self.charge = ChargeState(**charge)
            self.adapter.before = dict(state.get("before_charge") or {})
        if isinstance(state.get("plan_log"), list):
            self.describer.log = state["plan_log"]
        if self.window_entities and (saved := state.get("discharge_schedule")):
            weekend = saved.get("weekend")
            self.discharge_schedule = DischargeSchedule(
                tuple((a, b) for a, b in saved["weekday"]),
                None if weekend is None else tuple((a, b) for a, b in weekend),
            )
        if self.update_schedule():
            await self._async_save_state()  # so a restart has them before the sensors are back
        if not self.history:
            await self._async_bootstrap_history()

        self._unsubs.append(async_track_time_change(self.hass, self._quarter_tick, minute=[0, 15, 30, 45], second=5))
        self._unsubs.append(async_track_time_interval(self.hass, self._minute_tick, SAMPLE_INTERVAL))
        self._unsubs.append(async_track_time_interval(self.hass, self._restart_check, RESTART_CHECK))
        watched = [
            e
            for e in (
                self.conf.get(CONF_LEVEL_ENTITY),
                self.conf.get(CONF_EV_POWER_ENTITY),
                self.conf.get(CONF_HOUSE_LOAD_ENTITY) if self.conf.get(CONF_MAIN_FUSE_KW) else None,
                *self.window_entities,
            )
            if e
        ]
        if watched:
            self._unsubs.append(async_track_state_change_event(self.hass, watched, self._state_changed))
        if self.hass.state is CoreState.running:
            self.hass.async_create_task(self._restart_check(dt_util.utcnow()))
        else:
            self._unsub_started = self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, self._started)

    async def async_shutdown(self) -> None:
        """Stop timers and save."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._unsub_started:
            self._unsub_started()
            self._unsub_started = None
        await self._async_save_state()
        # Now, not later: a delayed save would bring the file back after a removal.
        await self._history_store.async_save(self._history_data())
        if self.tracks_savings:
            await self._savings_store.async_save(self._savings_data())
        await super().async_shutdown()

    async def _async_update_data(self) -> Snapshot:
        return self.snapshot

    async def _started(self, _event: Event) -> None:
        self._unsub_started = None  # a one-time listener is gone once it has fired
        await self._restart_check(dt_util.utcnow())

    async def _async_save_state(self) -> None:
        await self._state_store.async_save(
            {
                "enabled": self.snapshot.enabled,
                "control_enabled": self.snapshot.control_enabled,
                "export_limited": self.snapshot.export_limited,
                "export_limit_allowed": self.snapshot.export_limit_allowed,
                "decisions": self.snapshot.decisions,
                "plan_log": self.describer.log,
                "grid_charging_allowed": self.snapshot.grid_charging_allowed,
                "gentle_charging": self.snapshot.gentle_charging,
                "gentle_min_w": self.snapshot.gentle_min_w,
                "summer_limit": self.summer.as_dict(),
                "charge": self.charge.as_dict() if self.charge else None,
                "originals": self.originals,
                "discharge_schedule": asdict(self.discharge_schedule) if self.discharge_schedule else None,
                **({"before_charge": self.adapter.before} if self.charge and self.adapter.before else {}),
            }
        )

    # ---- history (house load per quarter) --------------------------------------------------

    def _history_data(self) -> dict[str, Any]:
        """The history for storage, and whether the car had to be taken out of it."""
        return {"quarters": self.history, CONF_LOAD_INCLUDES_EV: self.load_includes_ev}

    async def _async_bootstrap_history(self) -> None:
        """Seed the load history from the recorder's 5-minute statistics, if there are any."""
        house = self.conf.get(CONF_HOUSE_LOAD_ENTITY)
        if not house or "recorder" not in self.hass.config.components:
            return
        try:
            from homeassistant.components.recorder import get_instance
            from homeassistant.components.recorder.statistics import statistics_during_period

            ev = self.conf.get(CONF_EV_POWER_ENTITY)
            if not self.load_includes_ev:
                ev = None  # nothing to take out
            ids = {house} | ({ev} if ev else set())
            end = dt_util.utcnow()
            stats = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period,
                self.hass,
                end - timedelta(days=HISTORY_DAYS),
                end,
                ids,
                "5minute",
                {"power": "W"},
                {"mean"},
            )
        except Exception as err:
            _LOGGER.debug("No load history from the recorder: %s", err)
            return
        ev_by_t = {}
        for row in stats.get(ev, []) if ev else []:
            ev_by_t[
                int(row["start"] * 1000)
                if isinstance(row["start"], (int, float))
                else int(row["start"].timestamp() * 1000)
            ] = row.get("mean") or 0
        quarters: dict[int, list[float]] = {}
        for row in stats.get(house, []):
            start = row["start"]
            t = int(start * 1000) if isinstance(start, (int, float)) else int(start.timestamp() * 1000)
            mean = row.get("mean")
            if mean is None:
                continue
            w = max(0.0, mean - ev_by_t.get(t, 0))
            quarters.setdefault(t // QUARTER_MS * QUARTER_MS, []).append(w)
        self.history = [
            {"t": q, "house_kwh": round(sum(v) / len(v) / 1000 * 0.25, 3)}
            for q, v in sorted(quarters.items())
            if len(v) == 3
        ]
        if self.history:
            _LOGGER.info("Seeded the house load history with %d quarters from the recorder", len(self.history))
            await self._history_store.async_save(self._history_data())

    def _sample(self, now_ms: int) -> None:
        """Every minute: add to the current quarter; record the finished one."""
        quarter = now_ms // QUARTER_MS * QUARTER_MS
        acc = self._acc
        if acc and acc["start"] != quarter:
            if acc["samples"] >= MIN_SAMPLES:
                h = 0.25
                record = {
                    "t": acc["start"],
                    "house_kwh": round(acc["house_w"] / acc["samples"] * h) / 1000,
                    "ev_kwh": round(acc["ev_w"] / acc["samples"] * h) / 1000,
                    "pv_kwh": round(acc["pv_w"] / acc["samples"] * h) / 1000,
                    "buy": acc["buy"],
                }
                cutoff = now_ms - HISTORY_DAYS * 24 * 3600 * 1000
                self.history = [r for r in self.history if r["t"] > cutoff] + [record]
                self._history_store.async_delay_save(self._history_data, 60)
            acc = None
        if acc is None:
            # The quarter's own price from the price list. A price sensor's state can still show the
            # previous quarter's price in the first minute of a quarter.
            acc = {
                "start": quarter,
                "samples": 0,
                "house_w": 0.0,
                "ev_w": 0.0,
                "pv_w": 0.0,
                "buy": lookup(self.buy_prices(), quarter),
            }
        house = self.house_w()
        if house is not None:
            acc["samples"] += 1
            acc["house_w"] += house
            acc["ev_w"] += self.ev_w()
            acc["pv_w"] += self.pv_w()
        self._acc = acc

    # ---- savings --------------------------------------------------------------------------

    @property
    def tracks_savings(self) -> bool:
        """There's a battery power sensor to measure with."""
        return bool(self.conf.get(CONF_POWER_ENTITY))

    def _savings_data(self) -> dict[str, Any]:
        """The savings and the measured inverter draw, for storage."""
        return {**self.savings.as_dict(), "inverter_draw": asdict(self.inverter_draw)}

    def _track_savings(self, now_ms: int) -> None:
        """Every minute, whoever controls the battery: what it moved, and what that was worth."""
        if not self.tracks_savings:
            return
        self.savings.roll(dt_util.as_local(dt_util.utc_from_timestamp(now_ms / 1000)).date().isoformat())
        power = _num(self.hass, self.conf[CONF_POWER_ENTITY])
        quarter = now_ms // QUARTER_MS * QUARTER_MS
        buy = lookup(self.buy_prices(), quarter)
        if power is None or buy is None:
            return  # not measured; the ledger treats a longer gap as one
        if self.conf.get(CONF_POWER_SIGN) == POWER_SIGN_CHARGING:
            power = -power
        stored = self.stored_kwh()
        reserve = self.capacity_kwh() * float(self.conf[CONF_RESERVE_PCT]) / 100
        flow = Flow(
            battery_w=power,
            house_w=self.total_w(),
            solar_w=self.pv_w(),
            buy=buy,
            sell=lookup(self.sell_prices(), quarter) or 0.0,
        )
        self.inverter_draw.sample(flow)
        self.savings.tick(
            now_ms,
            self.savings.day or "",
            flow,
            None if stored is None else stored - reserve,
            charge_efficiency=float(self.conf[CONF_CHARGE_EFFICIENCY]),
            discharge_efficiency=float(self.conf[CONF_DISCHARGE_EFFICIENCY]),
            wear_cost_per_kwh=self.wear_cost_per_kwh(),
        )
        if now_ms - self._savings_saved >= SAVINGS_SAVE_MS:
            self._savings_saved = now_ms
            # Shorter than the interval, so a save is never pushed ahead of itself.
            self._savings_store.async_delay_save(self._savings_data, 240)

    # ---- planning -------------------------------------------------------------------------

    def ready(self, now_ms: int) -> bool:
        """Everything the planner reads is back (after a restart)."""
        prices = self.buy_prices()
        priced_now = any(t <= now_ms < t + 3600000 for t in prices)
        if not priced_now or self.stored_kwh() is None:
            return False
        for key in (CONF_HOUSE_LOAD_ENTITY, CONF_EV_POWER_ENTITY, CONF_SOLAR_POWER_ENTITY):
            if self.conf.get(key) and _num(self.hass, self.conf[key]) is None:
                return False
        if self.conf.get(CONF_SOLAR_FORECAST_ENTITIES):
            pv, _ = merge_solar(self._attrs(self.conf[CONF_SOLAR_FORECAST_ENTITIES]))
            if not pv:
                return False
        return True

    def _inputs(self, now_ms: int) -> tuple[PlannerInputs | None, str | None]:
        soc = self.stored_kwh()
        if soc is None:
            return None, "battery level unavailable"
        safety = float(self.conf[CONF_SOLAR_SAFETY_FACTOR])
        pv, source = merge_solar(self._attrs(self.conf.get(CONF_SOLAR_FORECAST_ENTITIES)), safety)
        self.snapshot.solar_source = source
        profile, learned = build_load_profile(
            self.history,
            now=now_ms,
            tz=self.tz,
            fallback_kw=float(self.conf[CONF_FALLBACK_LOAD_KW]),
            percentile=float(self.conf[CONF_LOAD_PERCENTILE]),
            window_quarters=LOAD_WINDOW_QUARTERS,
        )
        self.snapshot.learned_quarters = learned
        return (
            PlannerInputs(
                now=now_ms,
                soc_kwh=soc,
                buy=self.buy_prices(),
                sell=self.sell_prices(),
                pv_kwh=pv,
                load_profile=profile,
                house_w=self.house_w(),
                ev_w=self.ev_w(),
                inverter_draw_w=self.inverter_draw.known_w,
                capacity_kwh=self.capacity_kwh(),
                max_soc_pct=self.max_soc_plan(),
                charging=self.charge is not None,
            ),
            None,
        )

    async def async_plan(self, reason: str = "quarter") -> Plan | None:
        """Plan now and carry the plan out."""
        if not self.snapshot.enabled:
            return None
        now_ms = int(dt_util.utcnow().timestamp() * 1000)
        inputs, error = self._inputs(now_ms)
        plan = None
        if inputs is not None:
            settings = self.settings
            plan = await self.hass.async_add_executor_job(
                partial(make_plan, inputs, settings, self.tz, pv_w=self.pv_w())
            )
            if plan is None:
                error = "under an hour of prices, or no feasible plan"
        if plan is not None:
            self.snapshot.plan = plan
            self.snapshot.last_error = None
            _LOGGER.debug(
                "Planned [%s]: %s, %s kr vs %s kr self-consumption",
                reason,
                plan.first.action,
                plan.result.net_cost,
                plan.self_consumption_net_cost,
            )
        else:
            self.snapshot.last_error = error
            _LOGGER.warning("No plan [%s]: %s", reason, error)
        await self.async_execute()
        return plan

    # ---- execution ------------------------------------------------------------------------

    async def async_execute(self) -> None:
        """Run the execution rules and, with control on, write to the inverter."""
        if not self.snapshot.enabled:
            return
        now_ms = int(dt_util.utcnow().timestamp() * 1000)
        level = self.usable_level()
        decision = decide(
            self.snapshot.plan,
            now_ms,
            self.charge,
            level=level,
            ev_charging=self.ev_charging(),
            grid_charging_allowed=self.snapshot.grid_charging_allowed,
            full_w=self.full_discharge_w,
        )
        changed = decision.charge != self.charge
        self.charge = decision.charge
        room_w = self.fuse_room_w()
        if self.charge is None:
            self.throttle.reset()
            self.charge_w = 0
        else:
            self.charge_w = self.throttle.update(
                self.charge.power_w, room_w, float(self.conf[CONF_MIN_CHARGE_W]), now_ms
            )
            if self.charge_w == 0:
                decision.reason += ", paused: the main fuse leaves too little"
            elif self.charge_w < self.charge.power_w:
                decision.reason += f", at {self.charge_w} W to stay within the main fuse"
        self.snapshot.decision = decision
        self.snapshot.level = level
        threshold = float(self.conf[CONF_EXPORT_LIMIT_BELOW]) if self.snapshot.export_limit_allowed else None
        sell_now = self.sell_now(now_ms) if threshold is not None else None
        limited, why = export_limited(sell_now, threshold=threshold)
        export_changed = limited != self.snapshot.export_limited
        self.snapshot.export_limited = limited
        self.snapshot.export_reason = why or None
        changed |= export_changed
        changed |= self._log_decision(now_ms, level)
        self._publish_plan_sensors(now_ms, level)
        if decision.command:
            _LOGGER.info("Grid charge %s: %s", decision.command, decision.reason)
        _LOGGER.debug(
            "Battery at %s%%: grid charge %s W, discharge at most %s W, export limited: %s, control: %s (%s)",
            level,
            self.charge_w,
            decision.max_discharge_w,
            limited,
            self.snapshot.control_enabled,
            decision.reason,
        )
        if self.snapshot.control_enabled:
            # Asked for on every run; the writer never re-sends a confirmed value.
            if self.charge and self.charge_w:
                if self.adapter.remember():
                    await self._async_save_state()  # before the first write, so a restart can't lose it
                self.adapter.charge_end = self.charge.end
                self.adapter.want(self.adapter.charge_writes(self.charge_w))
            elif self.charge or decision.command == "stop":
                self.adapter.want(self.adapter.stop_writes())
            limits = []
            if decision.max_discharge_w < self.full_discharge_w:
                limits += self.adapter.discharge_writes(decision.max_discharge_w)
            if limited:
                limits += self.adapter.export_writes()
            today = dt_util.now().date()
            if (max_soc := self.summer.level(today, today)) < FULL:
                limits += self.adapter.max_soc_writes(max_soc)
            await self._async_apply(now_ms, limits)
        if changed:
            await self._async_save_state()
        self.async_set_updated_data(self.snapshot)

    async def _async_apply(self, now_ms: int, limits: list[Write]) -> None:
        """Write what is wanted and these limits, and put back every limit that isn't among them.

        Before an entity is limited, what it holds is read and saved, and that is what it goes
        back to. An entity that can't be read is left alone, and so is one that is lower already.
        """
        known = dict(self.originals)
        limiting = set()
        for w in limits:
            original = self.originals.get(w.entity_id, self.adapter.read(w.entity_id))
            if original is None or (not isinstance(original, str) and w.value >= original):
                continue
            self.originals[w.entity_id] = original
            limiting.add(w.entity_id)
            self.adapter.want([w])
        self.adapter.want([Write(e, value) for e, value in self.originals.items() if e not in limiting])
        if self.originals != known:
            await self._async_save_state()  # before the first write, so a restart can't lose them
        self.snapshot.warnings = await self.adapter.async_apply(now_ms)
        in_control = self.snapshot.enabled and self.snapshot.control_enabled
        back = [
            e
            for e, value in self.originals.items()
            if e not in limiting and (self.adapter.arrived(e, value) or (not in_control and self.adapter.settled(e)))
        ]
        if back:
            for e in back:
                del self.originals[e]
            self.adapter.drop(back)
            await self._async_save_state()

    async def _async_finish_hand_back(self, now_ms: int) -> None:
        """Out of control: send what the inverter hasn't taken over yet, then leave it alone."""
        if not self.adapter.wanted and not self.originals:
            return
        await self._async_apply(now_ms, [])
        if all(self.adapter.settled(w.entity_id) for w in self.adapter.wanted):
            self.adapter.wanted = []
            self.adapter.writer.forget()

    async def async_set_control(self, enabled: bool) -> None:
        """Turn inverter control on or off (shadow mode)."""
        if enabled == self.snapshot.control_enabled:
            return
        now_ms = int(dt_util.utcnow().timestamp() * 1000)
        self.snapshot.control_enabled = enabled
        self.adapter.writer.forget()
        self.adapter.wanted = []
        if enabled:
            self.adapter.before = {}
            await self._async_save_state()
            await self.async_execute()
            return
        await self._async_hand_back(now_ms)
        await self._async_save_state()
        self.async_set_updated_data(self.snapshot)

    async def _async_hand_back(self, now_ms: int) -> None:
        """End a charge this integration runs, put the inverter's own limits back."""
        self.adapter.wanted = []
        if self.charge:
            self.adapter.want(self.adapter.stop_writes())
        await self._async_apply(now_ms, [])

    async def async_set_enabled(self, enabled: bool) -> None:
        """Turn the whole planner on or off. Off: no planning, no writes; the inverter is handed back."""
        if enabled == self.snapshot.enabled:
            return
        now_ms = int(dt_util.utcnow().timestamp() * 1000)
        if not enabled:
            if self.snapshot.control_enabled:
                self.adapter.writer.forget()
                await self._async_hand_back(now_ms)
            self.charge = None
            self.snapshot.enabled = False
            self.snapshot.plan = None
            self.snapshot.decision = None
            self.snapshot.export_limited = False
            self._log_decision(now_ms, None, closing=True)
            await self._async_save_state()
            self.async_set_updated_data(self.snapshot)
            return
        self.snapshot.enabled = True
        await self._async_save_state()
        await self.async_plan("enabled")

    def current_label(self, now_ms: int) -> str | None:
        """The action shown for now."""
        s = self.snapshot
        if not s.enabled or not plan_is_fresh(s.plan, now_ms):
            return None
        if s.decision and s.decision.charge:
            return "charge"
        return s.plan.first.action  # type: ignore[union-attr]

    def _log_decision(self, now_ms: int, level: float | None, closing: bool = False) -> bool:
        """Keep today's decisions: a new entry each time the action (or export limit) changes."""
        log = self.snapshot.decisions
        today = dt_util.as_local(dt_util.utc_from_timestamp(now_ms / 1000)).date()
        kept = [
            e
            for e in log
            if e.get("end") is None or dt_util.as_local(dt_util.utc_from_timestamp(e["start"] / 1000)).date() == today
        ]
        changed = len(kept) != len(log)
        log[:] = kept
        rounded = round(level, 1) if level is not None else None
        last = log[-1] if log and log[-1].get("end") is None else None
        if closing:
            if last:
                last["end"] = now_ms
                last["level_to"] = rounded
            return last is not None
        action = self.current_label(now_ms)
        if action is None:
            return changed
        if self.snapshot.export_limited:
            action += "+export_limited"
        if last and last["action"] == action:
            last["level_to"] = rounded
            return changed
        if last:
            last["end"] = now_ms
            last["level_to"] = rounded
        d = self.snapshot.decision
        log.append(
            {
                "start": now_ms,
                "end": None,
                "action": action,
                "reason": self.snapshot.export_reason or (d.reason if d else None),
                "level_from": rounded,
                "level_to": rounded,
            }
        )
        del log[:-DECISION_LOG_MAX]
        return True

    async def async_set_export_limiting(self, allowed: bool) -> None:
        """Allow or forbid limiting export at low prices."""
        self.snapshot.export_limit_allowed = allowed
        await self._async_save_state()
        await self.async_execute()

    async def async_set_grid_charging(self, allowed: bool) -> None:
        """Allow or forbid grid charging."""
        self.snapshot.grid_charging_allowed = allowed
        await self._async_save_state()
        await self.async_execute()

    async def async_set_gentle_charging(self, gentle: bool) -> None:
        """Charge from the grid at lower power where that costs little, or always at full power."""
        self.snapshot.gentle_charging = gentle
        await self._async_save_state()
        await self._async_replan_charge()

    async def async_set_gentle_min(self, power_w: float) -> None:
        """Change how slow gentle charging may go. Without gentle charging it only keeps the value."""
        self.snapshot.gentle_min_w = power_w
        await self._async_save_state()
        if self.snapshot.gentle_charging:
            await self._async_replan_charge()
        else:
            self.async_update_listeners()

    async def _async_replan_charge(self) -> None:
        """Plan again after a change to gentle charging, and give a running charge its new power."""
        plan = await self.async_plan("gentle charging")
        window = window_now(plan, int(dt_util.utcnow().timestamp() * 1000))
        if self.charge and window:
            # A running charge keeps its power until its window ends: take the new plan's at once.
            self.charge = ChargeState.from_window(window)
            self.throttle.reset()
            await self.async_execute()
        self.async_set_updated_data(self.snapshot)

    async def async_set_summer_limit(self, on: bool) -> None:
        """Lower the highest battery level in the sunny months, or not."""
        self.summer.turn(on, dt_util.now().date())
        await self._async_save_state()
        await self.async_plan("summer limit")
        self.async_set_updated_data(self.snapshot)

    async def _async_track_full(self) -> None:
        """Every minute: note when the battery has been full long enough to balance its cells."""
        if not self.can_limit_level:
            return
        own = self.own_max_soc()
        stored = self.stored_kwh()
        full = stored is not None and self.max_soc() > own - 0.5 and stored / self.capacity_kwh() * 100 >= own - 1
        if self.summer.sample(dt_util.now().date(), full):
            await self._async_save_state()

    # ---- triggers -------------------------------------------------------------------------

    async def _quarter_tick(self, _now: datetime) -> None:
        await self.async_plan("quarter")

    async def _minute_tick(self, now: datetime) -> None:
        now_ms = int(now.timestamp() * 1000)
        self._sample(now_ms)
        self._track_savings(now_ms)
        await self._async_track_full()
        await self.async_execute()
        if not (self.snapshot.enabled and self.snapshot.control_enabled):
            await self._async_finish_hand_back(now_ms)
        if self.tracks_savings and not self.snapshot.enabled:
            self.async_set_updated_data(self.snapshot)  # async_execute does nothing while disabled

    async def _restart_check(self, now: datetime) -> None:
        """Plan as soon as the inputs are back instead of waiting for the next quarter."""
        now_ms = int(now.timestamp() * 1000)
        plan = self.snapshot.plan
        if plan and now_ms - plan.t <= QUARTER_MS + 60 * 1000:
            return
        if not self.ready(now_ms):
            return
        quarter = now_ms // QUARTER_MS * QUARTER_MS
        if self._replan_tried == quarter:
            return
        self._replan_tried = quarter
        await self.async_plan("restart")

    def restore_summary_log(self, log: Any) -> None:
        """Take back the plan summary's log of today, saved when Home Assistant stopped."""
        if not isinstance(log, list):
            return
        current = self.describer.log
        if current is None:
            self._restored_log = log
            return
        # Already described once: keep the saved entries from before the first current one.
        first = current[0]["start"] if current else None
        older = [
            e
            for e in log
            if isinstance(e, dict)
            and first is not None
            and isinstance(e.get("start"), (int, float))
            and e["start"] < first
        ]
        if older:
            self.describer.log = [*older, *current]

    def _publish_plan_sensors(self, now_ms: int, level: float | None) -> None:
        """The data for the grid charge plan and plan summary sensors."""
        s = self.snapshot
        controller = CONTROLLER_OPTIMIZER if s.control_enabled else CONTROLLER_SHADOW
        s.grid_plan = grid_charge_plan(
            s.plan,
            now_ms,
            level=level,
            running=self.charge is not None,
            enabled=s.grid_charging_allowed,
            controller=controller,
        )
        kept = self._restored_log if self.describer.log is None else None
        self._restored_log = None
        s.summary = self.describer.describe(
            plan_dict(s.plan) if s.plan else None,
            now_ms,
            controller=controller,
            kept_log=kept,
            charge_w=(self.charge_w or self.charge.power_w) if self.charge else None,
        )

    async def _async_new_schedule(self) -> None:
        """The inverter's discharge schedule changed: keep it, and plan with it."""
        await self._async_save_state()
        await self.async_plan("discharge schedule")

    @callback
    def _state_changed(self, event: Event[EventStateChangedData]) -> None:
        entity_id = event.data["entity_id"]
        if entity_id in self.window_entities:
            if self.update_schedule():
                self.hass.async_create_task(self._async_new_schedule())
            return
        if entity_id == self.conf.get(CONF_HOUSE_LOAD_ENTITY):
            # It changes all the time: only act when a running charge no longer fits the main fuse.
            room_w = self.fuse_room_w()
            if self.charge_w and room_w is not None and room_w < self.charge_w:
                self.hass.async_create_task(self.async_execute())
            return
        if entity_id == self.conf.get(CONF_EV_POWER_ENTITY):
            charging = self.ev_charging()
            if self._ev_charging is not None and charging != self._ev_charging:
                self._ev_charging = charging
                self.hass.async_create_task(self.async_plan("EV start" if charging else "EV stop"))
                return
            self._ev_charging = charging
        # Level changes: stop a charge as soon as it reaches its target.
        if self.charge is not None or entity_id == self.conf.get(CONF_EV_POWER_ENTITY):
            self.hass.async_create_task(self.async_execute())
