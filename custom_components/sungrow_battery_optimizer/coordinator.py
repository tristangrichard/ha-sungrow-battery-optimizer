"""Coordinator: reads Home Assistant, plans every quarter, and carries out the plan."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime, time, timedelta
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

from .adapters import Adapter, make_adapter
from .const import (
    CONF_BUY_PRICE_ENTITIES,
    CONF_CAPACITY_ENTITY,
    CONF_CAPACITY_KWH,
    CONF_CHARGE_EFFICIENCY,
    CONF_CONTROL_ENTITY,
    CONF_CONTROL_OFF_OPTION,
    CONF_CONTROL_ON_OPTION,
    CONF_DISCHARGE_EFFICIENCY,
    CONF_DISCHARGE_WINDOWS,
    CONF_ENERGY_ENTITY,
    CONF_EV_POWER_ENTITY,
    CONF_EV_THRESHOLD_W,
    CONF_EXPORT_LIMIT_BELOW,
    CONF_FALLBACK_LOAD_KW,
    CONF_GRID_CHARGING_ENTITY,
    CONF_HELPER_END,
    CONF_HELPER_START,
    CONF_HELPER_TARGET,
    CONF_HOUSE_LOAD_ENTITY,
    CONF_LEVEL_ENTITY,
    CONF_LEVEL_SCALE,
    CONF_LOAD_PERCENTILE,
    CONF_MAIN_FUSE_KW,
    CONF_MAX_CHARGE_KW,
    CONF_MAX_DISCHARGE_KW,
    CONF_MIN_CHARGE_W,
    CONF_NIGHT_END_HOUR,
    CONF_NO_DISCHARGE_FROM,
    CONF_NO_DISCHARGE_TO,
    CONF_PEAK_RATIO,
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
from .executor import ChargeState, Decision, decide, export_limited, next_window, plan_is_fresh
from .optimizer import QUARTER_MS, build_load_profile
from .planner import DischargeSchedule, Plan, PlannerInputs, PlannerSettings, Window, lookup, make_plan, parse_window
from .savings import Flow, InverterDraw, SavingsLedger
from .sources import merge_prices, merge_solar
from .summary import (
    CONTROLLER_OPTIMIZER,
    CONTROLLER_SHADOW,
    Describer,
    grid_charge_plan,
    helper_values,
    plan_dict,
)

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
        self.snapshot = Snapshot()
        self._replan_tried: int | None = None
        self._ev_charging: bool | None = None
        self.discharge_schedule: DischargeSchedule | None = None  # as last read from the inverter
        self._unsubs: list[Any] = []
        self._unsub_started: Callable[[], None] | None = None
        self._restored_log: list | None = None
        currency = hass.config.currency
        self.describer = Describer(
            self.tz,
            currency="kr" if currency in ("DKK", "SEK", "NOK") else currency,
            blocked_by="iSolarCloud" if self.conf.get("adapter", "sungrow") == "sungrow" else "the inverter",
        )
        self._helpers_sent: dict[str, Any] = {}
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
        ratio = c.get(CONF_PEAK_RATIO)
        return PlannerSettings(
            capacity_kwh=float(c[CONF_CAPACITY_KWH]),
            reserve_pct=float(c[CONF_RESERVE_PCT]),
            max_charge_kw=float(c[CONF_MAX_CHARGE_KW]),
            max_discharge_kw=float(c[CONF_MAX_DISCHARGE_KW]),
            min_charge_w=float(c[CONF_MIN_CHARGE_W]),
            charge_efficiency=float(c[CONF_CHARGE_EFFICIENCY]),
            discharge_efficiency=float(c[CONF_DISCHARGE_EFFICIENCY]),
            wear_cost_per_kwh=float(c[CONF_WEAR_COST]),
            full_charge_peak_ratio=float(ratio) if ratio else None,
            night_end_hour=int(c[CONF_NIGHT_END_HOUR]),
            no_discharge_from=_time(c.get(CONF_NO_DISCHARGE_FROM)),
            no_discharge_to=_time(c.get(CONF_NO_DISCHARGE_TO)),
            discharge_schedule=self.discharge_schedule,
            main_fuse_kw=float(fuse) if fuse else None,
            ev_threshold_w=float(c[CONF_EV_THRESHOLD_W]),
        )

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

    def usable_level(self) -> float | None:
        """Battery level on the scale charge targets use: 0% = reserve, 100% = full."""
        level = _num(self.hass, self.conf.get(CONF_LEVEL_ENTITY))
        if level is None:
            return None
        if self.conf.get(CONF_LEVEL_SCALE) == LEVEL_SCALE_USABLE:
            return level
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
            return reserve + level / 100 * (cap - reserve)
        return level / 100 * cap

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
        return max(0.0, load - self.ev_w())

    def pv_w(self) -> float:
        """Solar power now (W)."""
        return max(0.0, _num(self.hass, self.conf.get(CONF_SOLAR_POWER_ENTITY)) or 0.0)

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
        if charge := state.get("charge"):
            self.charge = ChargeState(**charge)
        if isinstance(state.get("plan_log"), list):
            self.describer.log = state["plan_log"]
        if self.window_entities and (saved := state.get("discharge_schedule")):
            weekend = saved.get("weekend")
            self.discharge_schedule = DischargeSchedule(
                tuple((a, b) for a, b in saved["weekday"]),
                None if weekend is None else tuple((a, b) for a, b in weekend),
            )
        self.update_schedule()
        if (followed := self._followed_control()) is not None:
            self.snapshot.control_enabled = followed
        if (allowed := self._followed_grid_charging()) is not None:
            self.snapshot.grid_charging_allowed = allowed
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
                self.conf.get(CONF_CONTROL_ENTITY),
                self.conf.get(CONF_GRID_CHARGING_ENTITY),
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
                "charge": self.charge.as_dict() if self.charge else None,
                "discharge_schedule": asdict(self.discharge_schedule) if self.discharge_schedule else None,
            }
        )

    # ---- history (house load per quarter) --------------------------------------------------

    async def _async_bootstrap_history(self) -> None:
        """Seed the load history from the recorder's 5-minute statistics, if there are any."""
        house = self.conf.get(CONF_HOUSE_LOAD_ENTITY)
        if not house or "recorder" not in self.hass.config.components:
            return
        try:
            from homeassistant.components.recorder import get_instance
            from homeassistant.components.recorder.statistics import statistics_during_period

            ev = self.conf.get(CONF_EV_POWER_ENTITY)
            ids = {house} | ({ev} if ev else set())
            end = dt_util.utcnow()
            stats = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period,
                self.hass,
                end - timedelta(days=HISTORY_DAYS),
                end,
                ids,
                "5minute",
                None,
                {"mean"},
            )
        except Exception as err:
            _LOGGER.debug("No load history from the recorder: %s", err)
            return
        unit = self.hass.states.get(house).attributes.get("unit_of_measurement") if self.hass.states.get(house) else "W"
        scale = 1000 if unit == "kW" else 1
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
            w = max(0.0, mean * scale - ev_by_t.get(t, 0) * scale)
            quarters.setdefault(t // QUARTER_MS * QUARTER_MS, []).append(w)
        self.history = [
            {"t": q, "house_kwh": round(sum(v) / len(v) / 1000 * 0.25, 3)}
            for q, v in sorted(quarters.items())
            if len(v) == 3
        ]
        if self.history:
            _LOGGER.info("Seeded the house load history with %d quarters from the recorder", len(self.history))
            await self._history_store.async_save({"quarters": self.history})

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
                self._history_store.async_delay_save(lambda: {"quarters": self.history}, 60)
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
            house_w=_num(self.hass, self.conf.get(CONF_HOUSE_LOAD_ENTITY)),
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
            wear_cost_per_kwh=float(self.conf[CONF_WEAR_COST]),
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
        if self.snapshot.control_enabled:
            if decision.command in ("start", "switch") and decision.charge:
                self.adapter.want(self.adapter.charge_writes(decision.charge.power_w))
            elif decision.command == "stop":
                self.adapter.want(self.adapter.stop_writes())
            self.adapter.want(self.adapter.discharge_writes(decision.max_discharge_w))
            if threshold is not None or export_changed:
                # Asked for on every run; the writer only sends what the
                # inverter doesn't already show, and never re-sends a confirmed value.
                self.adapter.want(self.adapter.export_writes(limited))
            else:
                self.adapter.drop([w.entity_id for w in self.adapter.export_writes(False)])
            await self._async_mirror_helpers(now_ms)
            self.snapshot.warnings = await self.adapter.async_apply(now_ms)
        if changed:
            await self._async_save_state()
        self.async_set_updated_data(self.snapshot)

    async def async_set_control(self, enabled: bool) -> None:
        """Turn inverter control on or off (shadow mode)."""
        ent = self.conf.get(CONF_CONTROL_ENTITY)
        if ent and self._followed_control() != enabled:
            option = self.conf.get(CONF_CONTROL_ON_OPTION) if enabled else self.conf.get(CONF_CONTROL_OFF_OPTION)
            if option:
                await self.hass.services.async_call(
                    ent.split(".", 1)[0], "select_option", {"entity_id": ent, "option": option}, blocking=True
                )
        if enabled == self.snapshot.control_enabled:
            return
        now_ms = int(dt_util.utcnow().timestamp() * 1000)
        self.snapshot.control_enabled = enabled
        self.adapter.writer.forget()
        self.adapter.wanted = []
        if enabled:
            # A charge the shadow plan is in the middle of goes out now.
            if self.charge:
                self.adapter.want(self.adapter.charge_writes(self.charge.power_w))
            await self._async_save_state()
            await self.async_execute()
            return
        await self._async_hand_back(now_ms)
        await self._async_save_state()
        self.async_set_updated_data(self.snapshot)

    async def _async_hand_back(self, now_ms: int) -> None:
        """End a charge this integration runs, lift the discharge and export limits."""
        self.adapter.wanted = []
        if self.charge:
            self.adapter.want(self.adapter.stop_writes())
        self.adapter.want(self.adapter.discharge_writes(self.full_discharge_w))
        if self.snapshot.export_limited:
            self.adapter.want(self.adapter.export_writes(False))
        await self.adapter.async_apply(now_ms)
        self.adapter.wanted = []

    async def async_set_enabled(self, enabled: bool) -> None:
        """Turn the whole planner on or off. Off: no planning, no writes; the inverter is handed back."""
        if enabled == self.snapshot.enabled:
            return
        now_ms = int(dt_util.utcnow().timestamp() * 1000)
        if not enabled:
            if self.snapshot.control_enabled:
                await self._async_hand_back(now_ms)
            self.adapter.writer.forget()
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
        ent = self.conf.get(CONF_GRID_CHARGING_ENTITY)
        if ent and self._followed_grid_charging() != allowed:
            # The helper is the source of truth; its state change comes back through _state_changed.
            domain = ent.split(".", 1)[0]
            await self.hass.services.async_call(
                domain, "turn_on" if allowed else "turn_off", {"entity_id": ent}, blocking=True
            )
        self.snapshot.grid_charging_allowed = allowed
        await self._async_save_state()
        await self.async_execute()

    # ---- triggers -------------------------------------------------------------------------

    async def _quarter_tick(self, _now: datetime) -> None:
        await self.async_plan("quarter")

    async def _minute_tick(self, now: datetime) -> None:
        now_ms = int(now.timestamp() * 1000)
        self._sample(now_ms)
        self._track_savings(now_ms)
        await self.async_execute()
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

    def _followed_control(self) -> bool | None:
        """Control as the followed helper says (e.g. input_select.battery_mode = Optimizer)."""
        ent = self.conf.get(CONF_CONTROL_ENTITY)
        if not ent or (state := self.hass.states.get(ent)) is None or state.state in ("unknown", "unavailable"):
            return None
        return state.state == self.conf.get(CONF_CONTROL_ON_OPTION)

    def _followed_grid_charging(self) -> bool | None:
        """Grid charging as the followed helper says (e.g. input_boolean.battery_grid_charging)."""
        ent = self.conf.get(CONF_GRID_CHARGING_ENTITY)
        if not ent or (state := self.hass.states.get(ent)) is None or state.state not in ("on", "off"):
            return None
        return state.state == "on"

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
            plan_dict(s.plan) if s.plan else None, now_ms, controller=controller, kept_log=kept
        )

    async def _async_mirror_helpers(self, now_ms: int) -> None:
        """Keep the next-charge helpers (input_datetime / input_number) up to date."""
        values = helper_values(
            next_window(self.snapshot.plan, now_ms), self.charge, self.tz, level=self.snapshot.level, now=now_ms
        )
        if not self.snapshot.grid_charging_allowed and self.charge is None:
            values = helper_values(None, None, self.tz)
        for key, conf_key in (("start", CONF_HELPER_START), ("end", CONF_HELPER_END), ("target", CONF_HELPER_TARGET)):
            ent = self.conf.get(conf_key)
            if not ent or self._helpers_sent.get(ent) == values[key]:
                continue
            self._helpers_sent[ent] = values[key]
            domain = ent.split(".", 1)[0]
            try:
                if domain == "input_datetime":
                    await self.hass.services.async_call(
                        domain, "set_datetime", {"entity_id": ent, "datetime": values[key]}, blocking=True
                    )
                else:
                    await self.hass.services.async_call(
                        domain, "set_value", {"entity_id": ent, "value": values[key]}, blocking=True
                    )
            except Exception as err:
                _LOGGER.warning("Updating %s failed: %s", ent, err)

    async def _async_new_schedule(self) -> None:
        """The inverter's discharge schedule changed: keep it, and plan with it."""
        await self._async_save_state()
        await self.async_plan("discharge schedule")

    @callback
    def _state_changed(self, event: Event[EventStateChangedData]) -> None:
        entity_id = event.data["entity_id"]
        if entity_id == self.conf.get(CONF_CONTROL_ENTITY):
            if (followed := self._followed_control()) is not None and followed != self.snapshot.control_enabled:
                self.hass.async_create_task(self.async_set_control(followed))
            return
        if entity_id == self.conf.get(CONF_GRID_CHARGING_ENTITY):
            if (
                allowed := self._followed_grid_charging()
            ) is not None and allowed != self.snapshot.grid_charging_allowed:
                self.hass.async_create_task(self.async_set_grid_charging(allowed))
            return
        if entity_id in self.window_entities:
            if self.update_schedule():
                self.hass.async_create_task(self._async_new_schedule())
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
