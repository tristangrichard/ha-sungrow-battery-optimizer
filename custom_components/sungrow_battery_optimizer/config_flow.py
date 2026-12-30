"""Config and options flow: every input is set in the UI."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import selector as sel
import voluptuous as vol

from .const import (
    ADAPTER_SUNGROW,
    CONF_ADAPTER,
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
    DEFAULT_TITLE,
    DOMAIN,
    LEVEL_SCALE_ABSOLUTE,
    LEVEL_SCALE_USABLE,
    POWER_SIGN_CHARGING,
    POWER_SIGN_DISCHARGING,
)
from .discovery import find_battery, find_controls, find_sources, find_windows
from .inverters import INVERTERS, adapter_class
from .inverters.forms import entity_field, optional, required, unit_of
from .planner import parse_window
from .sources import merge_prices

PRICE_DOMAINS = ["sensor", "binary_sensor"]


def _number(lo: float, hi: float, step: float, unit: str | None = None) -> sel.NumberSelector:
    cfg = sel.NumberSelectorConfig(min=lo, max=hi, step=step, mode=sel.NumberSelectorMode.BOX)
    if unit:
        cfg = sel.NumberSelectorConfig(
            min=lo, max=hi, step=step, unit_of_measurement=unit, mode=sel.NumberSelectorMode.BOX
        )
    return sel.NumberSelector(cfg)


def sources_schema(cur: Mapping[str, Any]) -> vol.Schema:
    """Prices, solar and house load."""
    return vol.Schema(
        {
            required(CONF_BUY_PRICE_ENTITIES, cur): entity_field(PRICE_DOMAINS, multiple=True),
            optional(CONF_SELL_PRICE_ENTITIES, cur): entity_field(PRICE_DOMAINS, multiple=True),
            optional(CONF_SOLAR_FORECAST_ENTITIES, cur): entity_field("sensor", multiple=True),
            required(CONF_HOUSE_LOAD_ENTITY, cur): entity_field("sensor", device_class="power"),
            optional(CONF_EV_POWER_ENTITY, cur): entity_field("sensor", device_class="power"),
            required(CONF_LOAD_INCLUDES_EV, cur): sel.BooleanSelector(),
            optional(CONF_SOLAR_POWER_ENTITY, cur): entity_field("sensor", device_class="power"),
        }
    )


def battery_schema(cur: Mapping[str, Any]) -> vol.Schema:
    """The battery."""
    return vol.Schema(
        {
            required(CONF_LEVEL_ENTITY, cur): entity_field("sensor"),
            required(CONF_LEVEL_SCALE, cur): sel.SelectSelector(
                sel.SelectSelectorConfig(
                    options=[LEVEL_SCALE_ABSOLUTE, LEVEL_SCALE_USABLE], translation_key="level_scale"
                )
            ),
            optional(CONF_ENERGY_ENTITY, cur): entity_field("sensor"),
            optional(CONF_POWER_ENTITY, cur): entity_field("sensor", device_class="power"),
            required(CONF_POWER_SIGN, cur): sel.SelectSelector(
                sel.SelectSelectorConfig(
                    options=[POWER_SIGN_DISCHARGING, POWER_SIGN_CHARGING], translation_key="power_sign"
                )
            ),
            required(CONF_CAPACITY_KWH, cur): _number(0.5, 1000, 0.1, "kWh"),
            optional(CONF_CAPACITY_ENTITY, cur): entity_field("sensor"),
            required(CONF_RESERVE_PCT, cur): _number(0, 90, 1, "%"),
            required(CONF_MAX_CHARGE_KW, cur): _number(0.1, 100, 0.1, "kW"),
            required(CONF_MAX_DISCHARGE_KW, cur): _number(0.1, 100, 0.1, "kW"),
            required(CONF_MIN_CHARGE_W, cur): _number(0, 100000, 10, "W"),
            required(CONF_CHARGE_EFFICIENCY, cur): _number(0.5, 1, 0.01),
            required(CONF_DISCHARGE_EFFICIENCY, cur): _number(0.5, 1, 0.01),
        }
    )


def planning_schema(cur: Mapping[str, Any], *, typed_hours: bool = True) -> vol.Schema:
    """How to plan."""
    return vol.Schema(
        {
            optional(CONF_WEAR_COST, cur): _number(0, 100, 0.001),
            **(
                {
                    optional(CONF_NO_DISCHARGE_FROM, cur): sel.TimeSelector(),
                    optional(CONF_NO_DISCHARGE_TO, cur): sel.TimeSelector(),
                }
                if typed_hours
                else {}
            ),
            optional(CONF_DISCHARGE_WINDOWS, cur): entity_field("sensor", multiple=True),
            optional(CONF_WEEKEND_WINDOWS, cur): entity_field("sensor", multiple=True),
            optional(CONF_WEEKEND_SCHEDULE, cur): entity_field(["binary_sensor", "switch", "input_boolean"]),
            optional(CONF_MAIN_FUSE_KW, cur): _number(0, 1000, 0.01, "kW"),
            required(CONF_SOLAR_SAFETY_FACTOR, cur): _number(0, 1.5, 0.05),
            required(CONF_LOAD_PERCENTILE, cur): _number(0, 100, 1, "%"),
            required(CONF_FALLBACK_LOAD_KW, cur): _number(0, 50, 0.1, "kW"),
            required(CONF_EV_THRESHOLD_W, cur): _number(0, 10000, 1, "W"),
            required(CONF_EXPORT_LIMIT_BELOW, cur): _number(-100, 100, 0.001),
        }
    )


def inverter_schema(cur: Mapping[str, Any]) -> vol.Schema:
    """The inverter's entities."""
    return vol.Schema(adapter_class(cur.get(CONF_ADAPTER)).fields(cur))


def _found_windows(hass: HomeAssistant, cur: Mapping[str, Any]) -> dict[str, Any]:
    """The inverter's discharge schedule, to fill in the form.

    Only until the page has been saved once with it, so fields that were emptied stay empty.
    """
    return {} if CONF_DISCHARGE_WINDOWS in cur else find_windows(hass, cur.get(CONF_ADAPTER, ADAPTER_SUNGROW))


def _planning_form(hass: HomeAssistant, cur: Mapping[str, Any], user_input: dict[str, Any] | None) -> vol.Schema:
    """The planning page. The no-discharge hours are only typed in without sensors for the windows."""
    filled = {**cur, **_found_windows(hass, cur)}
    return planning_schema(user_input or filled, typed_hours=not filled.get(CONF_DISCHARGE_WINDOWS))


def _drop_typed_hours(data: dict[str, Any]) -> None:
    """The inverter's own windows replace the typed no-discharge hours."""
    if data.get(CONF_DISCHARGE_WINDOWS):
        data.pop(CONF_NO_DISCHARGE_FROM, None)
        data.pop(CONF_NO_DISCHARGE_TO, None)


def _check_sources(hass: HomeAssistant, data: Mapping[str, Any]) -> dict[str, str]:
    attrs = [s.attributes if (s := hass.states.get(e)) else None for e in data.get(CONF_BUY_PRICE_ENTITIES, [])]
    if not merge_prices(attrs):
        return {CONF_BUY_PRICE_ENTITIES: "no_prices"}
    for key in (CONF_HOUSE_LOAD_ENTITY, CONF_EV_POWER_ENTITY, CONF_SOLAR_POWER_ENTITY):
        if data.get(key) and hass.states.get(data[key]) is None:
            return {key: "entity_not_found"}
    if not data.get(CONF_LOAD_INCLUDES_EV, True) and not data.get(CONF_EV_POWER_ENTITY):
        return {CONF_EV_POWER_ENTITY: "charger_needed"}
    return {}


def _state_number(hass: HomeAssistant, entity_id: str | None) -> float | None:
    state = hass.states.get(entity_id) if entity_id else None
    try:
        return float(state.state) if state else None
    except ValueError:
        return None  # unavailable or unknown for now: nothing to check


def _check_battery(hass: HomeAssistant, data: Mapping[str, Any]) -> dict[str, str]:
    for key in (CONF_LEVEL_ENTITY, CONF_ENERGY_ENTITY, CONF_POWER_ENTITY, CONF_CAPACITY_ENTITY):
        if data.get(key) and hass.states.get(data[key]) is None:
            return {key: "entity_not_found"}
    level = _state_number(hass, data[CONF_LEVEL_ENTITY])
    if unit_of(hass, data[CONF_LEVEL_ENTITY]) not in (None, "%") or (level is not None and not 0 <= level <= 100):
        return {CONF_LEVEL_ENTITY: "level_not_percent"}
    for key in (CONF_ENERGY_ENTITY, CONF_CAPACITY_ENTITY):
        if data.get(key) and unit_of(hass, data[key]) not in (None, "kWh", "Wh"):
            return {key: "energy_unit"}
        if data.get(key) and (v := _state_number(hass, data[key])) is not None and v < 0:
            return {key: "negative_value"}
    if float(data[CONF_RESERVE_PCT]) >= 100:
        return {CONF_RESERVE_PCT: "reserve_too_high"}
    if float(data[CONF_MIN_CHARGE_W]) > float(data[CONF_MAX_CHARGE_KW]) * 1000:
        return {CONF_MIN_CHARGE_W: "min_charge_above_max"}
    return {}


def _check_windows(hass: HomeAssistant, data: Mapping[str, Any]) -> dict[str, str]:
    """The inverter's discharge schedule: windows like 16:00-24:00."""
    for key in (CONF_DISCHARGE_WINDOWS, CONF_WEEKEND_WINDOWS):
        for entity_id in data.get(key) or []:
            if (state := hass.states.get(entity_id)) is None:
                return {key: "entity_not_found"}
            if state.state not in ("unknown", "unavailable") and parse_window(state.state) is None:
                return {key: "not_a_window"}
    if (flag := data.get(CONF_WEEKEND_SCHEDULE)) and hass.states.get(flag) is None:
        return {CONF_WEEKEND_SCHEDULE: "entity_not_found"}
    if data.get(CONF_WEEKEND_WINDOWS) and not data.get(CONF_DISCHARGE_WINDOWS):
        return {CONF_DISCHARGE_WINDOWS: "weekday_windows_needed"}
    if flag and not data.get(CONF_WEEKEND_WINDOWS):
        return {CONF_WEEKEND_WINDOWS: "weekend_windows_needed"}
    return {}


def _check_planning(hass: HomeAssistant, data: Mapping[str, Any]) -> dict[str, str]:
    start, end = data.get(CONF_NO_DISCHARGE_FROM), data.get(CONF_NO_DISCHARGE_TO)
    if bool(start) != bool(end):
        return {CONF_NO_DISCHARGE_TO if start else CONF_NO_DISCHARGE_FROM: "window_needs_both"}
    if start and start == end:
        return {CONF_NO_DISCHARGE_TO: "window_empty"}
    return _check_windows(hass, data)


def _check_inverter(hass: HomeAssistant, adapter: str | None, data: Mapping[str, Any]) -> dict[str, str]:
    inverter = adapter_class(adapter)
    for key in inverter.entity_keys:
        if data.get(key) and hass.states.get(data[key]) is None:
            return {key: "entity_not_found"}
    return inverter.check(hass, data)


def _clean(data: Mapping[str, Any]) -> dict[str, Any]:
    """Drop empty optional values; numbers that are whole stay floats only where needed."""
    return {k: v for k, v in data.items() if v not in (None, "", [])}


class PlannerConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up a planner. Fills in what it finds; under Configure, an empty field stays empty."""

    VERSION = 1
    MINOR_VERSION = 7

    def __init__(self) -> None:
        """Start empty."""
        self.data: dict[str, Any] = {}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The inverter, from the supported ones, and a name."""
        if user_input is not None:
            self.data.update(user_input)
            return await self.async_step_sources()
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ADAPTER, default=ADAPTER_SUNGROW): sel.SelectSelector(
                        sel.SelectSelectorConfig(
                            options=list(INVERTERS), translation_key="adapter", mode=sel.SelectSelectorMode.LIST
                        )
                    ),
                    vol.Required(CONF_NAME, default=DEFAULT_TITLE): sel.TextSelector(),
                }
            ),
        )

    async def async_step_sources(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Prices, solar forecast, house load."""
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _check_sources(self.hass, user_input)
            if not errors:
                self.data.update(_clean(user_input))
                return await self.async_step_battery()
        return self.async_show_form(
            step_id="sources",
            data_schema=sources_schema(user_input or {**find_sources(self.hass, self.data[CONF_ADAPTER]), **self.data}),
            errors=errors,
        )

    async def async_step_battery(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The battery."""
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _check_battery(self.hass, user_input)
            if not errors:
                self.data.update(_clean(user_input))
                return await self.async_step_planning()
        return self.async_show_form(
            step_id="battery",
            data_schema=battery_schema(user_input or {**find_battery(self.hass, self.data[CONF_ADAPTER]), **self.data}),
            errors=errors,
        )

    async def async_step_planning(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Planning settings."""
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _check_planning(self.hass, user_input)
            if not errors:
                found = _found_windows(self.hass, self.data)
                self.data.update(_clean(user_input))
                if found:
                    self.data.setdefault(CONF_DISCHARGE_WINDOWS, [])  # emptied: don't fill it in again
                _drop_typed_hours(self.data)
                return await self.async_step_inverter()
        return self.async_show_form(
            step_id="planning",
            data_schema=_planning_form(self.hass, self.data, user_input),
            errors=errors,
        )

    async def async_step_inverter(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The inverter's entities."""
        errors: dict[str, str] = {}
        found = find_controls(self.hass, self.data[CONF_ADAPTER])
        if user_input is not None:
            errors = _check_inverter(self.hass, self.data[CONF_ADAPTER], user_input)
            if not errors:
                self.data.update(_clean(user_input))
                name = self.data.pop(CONF_NAME)
                return self.async_create_entry(title=name, data={}, options=self.data)
        return self.async_show_form(
            step_id="inverter", data_schema=inverter_schema({**found, **self.data, **(user_input or {})}), errors=errors
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> PlannerOptionsFlow:
        """Options."""
        return PlannerOptionsFlow()


class PlannerOptionsFlow(OptionsFlow):
    """Change any input later."""

    def __init__(self) -> None:
        """Start from the current options."""
        self.data: dict[str, Any] = {}

    def _current(self) -> dict[str, Any]:
        if not self.data:
            self.data = {**self.config_entry.data, **self.config_entry.options}
        return self.data

    def _merge(self, user_input: dict[str, Any], schema: vol.Schema) -> None:
        # Optional fields left empty are cleared.
        for key in schema.schema:
            self.data.pop(str(key), None)
        self.data.update(_clean(user_input))

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Prices, solar forecast, house load."""
        cur = self._current()
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _check_sources(self.hass, user_input)
            if not errors:
                self._merge(user_input, sources_schema(cur))
                return await self.async_step_battery()
        return self.async_show_form(step_id="init", data_schema=sources_schema(user_input or cur), errors=errors)

    async def async_step_battery(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The battery."""
        cur = self._current()
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _check_battery(self.hass, user_input)
            if not errors:
                self._merge(user_input, battery_schema(cur))
                return await self.async_step_planning()
        return self.async_show_form(step_id="battery", data_schema=battery_schema(user_input or cur), errors=errors)

    async def async_step_planning(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Planning settings."""
        cur = self._current()
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _check_planning(self.hass, user_input)
            if not errors:
                offered = _found_windows(self.hass, cur) or CONF_DISCHARGE_WINDOWS in cur
                self._merge(user_input, planning_schema(cur))
                if offered:
                    self.data.setdefault(CONF_DISCHARGE_WINDOWS, [])  # emptied: don't fill it in again
                _drop_typed_hours(self.data)
                return await self.async_step_inverter()
        return self.async_show_form(
            step_id="planning",
            data_schema=_planning_form(self.hass, cur, user_input),
            errors=errors,
        )

    async def async_step_inverter(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The inverter's entities."""
        cur = self._current()
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _check_inverter(self.hass, cur.get(CONF_ADAPTER), user_input)
            if not errors:
                self._merge(user_input, inverter_schema(cur))
                return self.async_create_entry(data=self.data)
        return self.async_show_form(
            step_id="inverter", data_schema=inverter_schema({**cur, **(user_input or {})}), errors=errors
        )
