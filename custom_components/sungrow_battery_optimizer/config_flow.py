"""Config and options flow: every input is set in the UI."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er, selector as sel
import voluptuous as vol

from .const import (
    ADAPTER_GENERIC,
    ADAPTER_SUNGROW,
    CONF_ADAPTER,
    CONF_BUY_PRICE_ENTITIES,
    CONF_CAPACITY_ENTITY,
    CONF_CAPACITY_KWH,
    CONF_CHARGE_EFFICIENCY,
    CONF_CHARGE_ENTITY,
    CONF_CHARGE_OPTION,
    CONF_CHARGE_POWER_ENTITY,
    CONF_CONTROL_ENTITY,
    CONF_CONTROL_OFF_OPTION,
    CONF_CONTROL_ON_OPTION,
    CONF_DISCHARGE_EFFICIENCY,
    CONF_DISCHARGE_WINDOWS,
    CONF_ENERGY_ENTITY,
    CONF_EV_POWER_ENTITY,
    CONF_EV_THRESHOLD_W,
    CONF_EXPORT_LIMIT_BELOW,
    CONF_EXPORT_LIMIT_ENTITY,
    CONF_EXPORT_NORMAL_W,
    CONF_EXPORT_SWITCH_ENTITY,
    CONF_FALLBACK_LOAD_KW,
    CONF_GRID_CHARGING_ENTITY,
    CONF_HELPER_END,
    CONF_HELPER_START,
    CONF_HELPER_TARGET,
    CONF_HOUSE_LOAD_ENTITY,
    CONF_IDLE_OPTION,
    CONF_LEVEL_ENTITY,
    CONF_LEVEL_SCALE,
    CONF_LOAD_PERCENTILE,
    CONF_MAIN_FUSE_KW,
    CONF_MAX_CHARGE_KW,
    CONF_MAX_DISCHARGE_ENTITY,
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
    DEFAULTS,
    DOMAIN,
    LEVEL_SCALE_ABSOLUTE,
    LEVEL_SCALE_USABLE,
    NAME,
    POWER_SIGN_CHARGING,
    POWER_SIGN_DISCHARGING,
    SUNGROW_DEFAULTS,
)
from .planner import parse_window
from .sources import merge_prices

SUNGROW_MODBUS = "sungrow_modbus"  # the Sungrow Modbus integration's domain
PRICE_DOMAINS = ["sensor", "binary_sensor"]


def _entity(
    domain: str | list[str] = "sensor", multiple: bool = False, device_class: str | None = None
) -> sel.EntitySelector:
    cfg = sel.EntitySelectorConfig(domain=domain, multiple=multiple)
    if device_class:
        cfg = sel.EntitySelectorConfig(domain=domain, multiple=multiple, device_class=device_class)
    return sel.EntitySelector(cfg)


def _number(lo: float, hi: float, step: float, unit: str | None = None) -> sel.NumberSelector:
    cfg = sel.NumberSelectorConfig(min=lo, max=hi, step=step, mode=sel.NumberSelectorMode.BOX)
    if unit:
        cfg = sel.NumberSelectorConfig(
            min=lo, max=hi, step=step, unit_of_measurement=unit, mode=sel.NumberSelectorMode.BOX
        )
    return sel.NumberSelector(cfg)


def _req(key: str, cur: Mapping[str, Any]) -> vol.Required:
    default = cur.get(key, DEFAULTS.get(key))
    return vol.Required(key, default=default) if default is not None else vol.Required(key)


def _opt(key: str, cur: Mapping[str, Any]) -> vol.Optional:
    value = cur.get(key)
    return (
        vol.Optional(key, description={"suggested_value": value}) if value not in (None, "", []) else vol.Optional(key)
    )


def sources_schema(cur: Mapping[str, Any]) -> vol.Schema:
    """Prices, solar and house load."""
    return vol.Schema(
        {
            _req(CONF_BUY_PRICE_ENTITIES, cur): _entity(PRICE_DOMAINS, multiple=True),
            _opt(CONF_SELL_PRICE_ENTITIES, cur): _entity(PRICE_DOMAINS, multiple=True),
            _opt(CONF_SOLAR_FORECAST_ENTITIES, cur): _entity("sensor", multiple=True),
            _req(CONF_HOUSE_LOAD_ENTITY, cur): _entity("sensor", device_class="power"),
            _opt(CONF_EV_POWER_ENTITY, cur): _entity("sensor", device_class="power"),
            _opt(CONF_SOLAR_POWER_ENTITY, cur): _entity("sensor", device_class="power"),
        }
    )


def battery_schema(cur: Mapping[str, Any]) -> vol.Schema:
    """The battery."""
    return vol.Schema(
        {
            _req(CONF_LEVEL_ENTITY, cur): _entity("sensor"),
            _req(CONF_LEVEL_SCALE, cur): sel.SelectSelector(
                sel.SelectSelectorConfig(
                    options=[LEVEL_SCALE_ABSOLUTE, LEVEL_SCALE_USABLE], translation_key="level_scale"
                )
            ),
            _opt(CONF_ENERGY_ENTITY, cur): _entity("sensor"),
            _opt(CONF_POWER_ENTITY, cur): _entity("sensor", device_class="power"),
            _req(CONF_POWER_SIGN, cur): sel.SelectSelector(
                sel.SelectSelectorConfig(
                    options=[POWER_SIGN_DISCHARGING, POWER_SIGN_CHARGING], translation_key="power_sign"
                )
            ),
            _req(CONF_CAPACITY_KWH, cur): _number(0.5, 1000, 0.1, "kWh"),
            _opt(CONF_CAPACITY_ENTITY, cur): _entity("sensor"),
            _req(CONF_RESERVE_PCT, cur): _number(0, 90, 1, "%"),
            _req(CONF_MAX_CHARGE_KW, cur): _number(0.1, 100, 0.1, "kW"),
            _req(CONF_MAX_DISCHARGE_KW, cur): _number(0.1, 100, 0.1, "kW"),
            _req(CONF_MIN_CHARGE_W, cur): _number(0, 100000, 10, "W"),
            _req(CONF_CHARGE_EFFICIENCY, cur): _number(0.5, 1, 0.01),
            _req(CONF_DISCHARGE_EFFICIENCY, cur): _number(0.5, 1, 0.01),
        }
    )


def planning_schema(cur: Mapping[str, Any], *, typed_hours: bool = True) -> vol.Schema:
    """How to plan."""
    return vol.Schema(
        {
            _req(CONF_WEAR_COST, cur): _number(0, 10, 0.01),
            **(
                {
                    _opt(CONF_NO_DISCHARGE_FROM, cur): sel.TimeSelector(),
                    _opt(CONF_NO_DISCHARGE_TO, cur): sel.TimeSelector(),
                }
                if typed_hours
                else {}
            ),
            _opt(CONF_DISCHARGE_WINDOWS, cur): _entity("sensor", multiple=True),
            _opt(CONF_WEEKEND_WINDOWS, cur): _entity("sensor", multiple=True),
            _opt(CONF_WEEKEND_SCHEDULE, cur): _entity(["binary_sensor", "switch", "input_boolean"]),
            _opt(CONF_MAIN_FUSE_KW, cur): _number(0, 1000, 0.01, "kW"),
            _req(CONF_PEAK_RATIO, cur): _number(0, 20, 0.1),
            _req(CONF_NIGHT_END_HOUR, cur): _number(0, 23, 1),
            _req(CONF_SOLAR_SAFETY_FACTOR, cur): _number(0, 1.5, 0.05),
            _req(CONF_LOAD_PERCENTILE, cur): _number(0, 100, 1, "%"),
            _req(CONF_FALLBACK_LOAD_KW, cur): _number(0, 50, 0.1, "kW"),
            _req(CONF_EV_THRESHOLD_W, cur): _number(0, 10000, 1, "W"),
            _req(CONF_EXPORT_LIMIT_BELOW, cur): _number(-100, 100, 0.001),
        }
    )


def inverter_schema(cur: Mapping[str, Any]) -> vol.Schema:
    """The inverter's entities."""
    if cur.get(CONF_ADAPTER, ADAPTER_SUNGROW) == ADAPTER_SUNGROW:
        return vol.Schema(
            {
                **{
                    vol.Required(k, default=cur.get(k, SUNGROW_DEFAULTS[k])): _entity(_domain_of(SUNGROW_DEFAULTS[k]))
                    for k in SUNGROW_DEFAULTS
                },
                _req(CONF_EXPORT_NORMAL_W, cur): _number(0, 1000000, 10, "W"),
            }
        )
    return vol.Schema(
        {
            _req(CONF_CHARGE_ENTITY, cur): _entity(["switch", "input_boolean", "select", "input_select"]),
            _opt(CONF_CHARGE_OPTION, cur): sel.TextSelector(),
            _opt(CONF_IDLE_OPTION, cur): sel.TextSelector(),
            _opt(CONF_CHARGE_POWER_ENTITY, cur): _entity(["number", "input_number"]),
            _req(CONF_MAX_DISCHARGE_ENTITY, cur): _entity(["number", "input_number"]),
            _opt(CONF_EXPORT_LIMIT_ENTITY, cur): _entity(["number", "input_number"]),
            _opt(CONF_EXPORT_NORMAL_W, cur): _number(0, 1000000, 10, "W"),
            _opt(CONF_EXPORT_SWITCH_ENTITY, cur): _entity(["switch", "input_boolean"]),
        }
    )


def helpers_schema(cur: Mapping[str, Any]) -> vol.Schema:
    """Existing helpers to keep in step or follow."""
    return vol.Schema(
        {
            _opt(CONF_HELPER_START, cur): _entity("input_datetime"),
            _opt(CONF_HELPER_END, cur): _entity("input_datetime"),
            _opt(CONF_HELPER_TARGET, cur): _entity("input_number"),
            _opt(CONF_GRID_CHARGING_ENTITY, cur): _entity("input_boolean"),
            _opt(CONF_CONTROL_ENTITY, cur): _entity("input_select"),
            _opt(CONF_CONTROL_ON_OPTION, cur): sel.TextSelector(),
            _opt(CONF_CONTROL_OFF_OPTION, cur): sel.TextSelector(),
        }
    )


def _found_windows(hass: HomeAssistant, cur: Mapping[str, Any]) -> dict[str, Any]:
    """The Sungrow Modbus integration's discharge schedule, to fill in the form.

    Only until the page has been saved once with them, so fields that were emptied stay empty, and
    only when there is a single inverter to pick from.
    """
    if CONF_DISCHARGE_WINDOWS in cur or cur.get(CONF_ADAPTER, ADAPTER_SUNGROW) != ADAPTER_SUNGROW:
        return {}
    found: dict[str, dict[str, str]] = {}
    for e in er.async_get(hass).entities.values():
        if e.platform == SUNGROW_MODBUS and e.disabled_by is None and e.device_id and e.translation_key:
            found.setdefault(e.device_id, {})[f"{e.domain}.{e.translation_key}"] = e.entity_id
    inverters = [d for d in found.values() if "sensor.weekday_discharge_window_1" in d]
    if len(inverters) != 1:
        return {}

    def windows(day: str) -> list[str]:
        return [e for n in (1, 2) if (e := inverters[0].get(f"sensor.{day}_discharge_window_{n}"))]

    return _clean(
        {
            CONF_DISCHARGE_WINDOWS: windows("weekday"),
            CONF_WEEKEND_WINDOWS: windows("weekend"),
            CONF_WEEKEND_SCHEDULE: inverters[0].get("binary_sensor.weekend_discharge"),
        }
    )


def _planning_form(hass: HomeAssistant, cur: Mapping[str, Any], user_input: dict[str, Any] | None) -> vol.Schema:
    """The planning page. The no-discharge hours are only typed in without sensors for the windows."""
    filled = {**cur, **_found_windows(hass, cur)}
    return planning_schema(user_input or filled, typed_hours=not filled.get(CONF_DISCHARGE_WINDOWS))


def _drop_typed_hours(data: dict[str, Any]) -> None:
    """The inverter's own windows replace the typed no-discharge hours."""
    if data.get(CONF_DISCHARGE_WINDOWS):
        data.pop(CONF_NO_DISCHARGE_FROM, None)
        data.pop(CONF_NO_DISCHARGE_TO, None)


INVERTER_ENTITY_KEYS = (
    CONF_CHARGE_ENTITY,
    CONF_CHARGE_POWER_ENTITY,
    CONF_MAX_DISCHARGE_ENTITY,
    CONF_EXPORT_LIMIT_ENTITY,
    CONF_EXPORT_SWITCH_ENTITY,
)


def _options_of(hass: HomeAssistant, entity_id: str) -> list[str] | None:
    state = hass.states.get(entity_id)
    options = state.attributes.get("options") if state else None
    return [str(o) for o in options] if isinstance(options, list) else None


def _check_option_pair(
    hass: HomeAssistant, entity_id: str | None, on: str | None, off: str | None, on_key: str, needed: str
) -> dict[str, str]:
    """A select's two options: both given, different, and offered by the select."""
    if not entity_id or _domain_of(entity_id) not in ("select", "input_select"):
        return {}
    if not (on and off):
        return {on_key: needed}
    if on == off:
        return {on_key: "options_same"}
    if (offered := _options_of(hass, entity_id)) is not None and (on not in offered or off not in offered):
        return {on_key: "option_unknown"}
    return {}


def _check_helpers(hass: HomeAssistant, data: Mapping[str, Any]) -> dict[str, str]:
    keys = (CONF_HELPER_START, CONF_HELPER_END, CONF_HELPER_TARGET, CONF_GRID_CHARGING_ENTITY, CONF_CONTROL_ENTITY)
    for key in keys:
        if data.get(key) and hass.states.get(data[key]) is None:
            return {key: "entity_not_found"}
    if data.get(CONF_HELPER_START) and data.get(CONF_HELPER_START) == data.get(CONF_HELPER_END):
        return {CONF_HELPER_END: "same_entity"}
    return _check_option_pair(
        hass,
        data.get(CONF_CONTROL_ENTITY),
        data.get(CONF_CONTROL_ON_OPTION),
        data.get(CONF_CONTROL_OFF_OPTION),
        CONF_CONTROL_ON_OPTION,
        "control_options_needed",
    )


def _domain_of(entity_id: str) -> str:
    return entity_id.split(".", 1)[0]


def _check_sources(hass: HomeAssistant, data: Mapping[str, Any]) -> dict[str, str]:
    attrs = [s.attributes if (s := hass.states.get(e)) else None for e in data.get(CONF_BUY_PRICE_ENTITIES, [])]
    if not merge_prices(attrs):
        return {CONF_BUY_PRICE_ENTITIES: "no_prices"}
    for key in (CONF_HOUSE_LOAD_ENTITY, CONF_EV_POWER_ENTITY, CONF_SOLAR_POWER_ENTITY):
        if data.get(key) and hass.states.get(data[key]) is None:
            return {key: "entity_not_found"}
    return {}


def _state_number(hass: HomeAssistant, entity_id: str | None) -> float | None:
    state = hass.states.get(entity_id) if entity_id else None
    try:
        return float(state.state) if state else None
    except ValueError:
        return None  # unavailable or unknown for now: nothing to check


def _unit(hass: HomeAssistant, entity_id: str | None) -> str | None:
    state = hass.states.get(entity_id) if entity_id else None
    return state.attributes.get("unit_of_measurement") if state else None


def _check_battery(hass: HomeAssistant, data: Mapping[str, Any]) -> dict[str, str]:
    for key in (CONF_LEVEL_ENTITY, CONF_ENERGY_ENTITY, CONF_POWER_ENTITY, CONF_CAPACITY_ENTITY):
        if data.get(key) and hass.states.get(data[key]) is None:
            return {key: "entity_not_found"}
    level = _state_number(hass, data[CONF_LEVEL_ENTITY])
    if _unit(hass, data[CONF_LEVEL_ENTITY]) not in (None, "%") or (level is not None and not 0 <= level <= 100):
        return {CONF_LEVEL_ENTITY: "level_not_percent"}
    for key in (CONF_ENERGY_ENTITY, CONF_CAPACITY_ENTITY):
        if data.get(key) and _unit(hass, data[key]) not in (None, "kWh", "Wh"):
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
    if float(data[CONF_NIGHT_END_HOUR]) != int(float(data[CONF_NIGHT_END_HOUR])):
        return {CONF_NIGHT_END_HOUR: "whole_hour"}
    return _check_windows(hass, data)


def _check_inverter(hass: HomeAssistant, data: Mapping[str, Any]) -> dict[str, str]:
    keys = [k for k in (*SUNGROW_DEFAULTS, *INVERTER_ENTITY_KEYS) if data.get(k)]
    for key in keys:
        if hass.states.get(data[key]) is None:
            return {key: "entity_not_found"}
    return _check_option_pair(
        hass,
        data.get(CONF_CHARGE_ENTITY),
        data.get(CONF_CHARGE_OPTION),
        data.get(CONF_IDLE_OPTION),
        CONF_CHARGE_OPTION,
        "options_needed",
    )


def _clean(data: Mapping[str, Any]) -> dict[str, Any]:
    """Drop empty optional values; numbers that are whole stay floats only where needed."""
    return {k: v for k, v in data.items() if v not in (None, "", [])}


class PlannerConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up a planner."""

    VERSION = 1
    MINOR_VERSION = 2

    def __init__(self) -> None:
        """Start empty."""
        self.data: dict[str, Any] = {}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Name and inverter type."""
        if user_input is not None:
            self.data.update(user_input)
            return await self.async_step_sources()
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_NAME, default=NAME): sel.TextSelector(),
                    vol.Required(CONF_ADAPTER, default=ADAPTER_SUNGROW): sel.SelectSelector(
                        sel.SelectSelectorConfig(options=[ADAPTER_SUNGROW, ADAPTER_GENERIC], translation_key="adapter")
                    ),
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
            step_id="sources", data_schema=sources_schema(user_input or self.data), errors=errors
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
            step_id="battery", data_schema=battery_schema(user_input or self.data), errors=errors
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
        if user_input is not None:
            errors = _check_inverter(self.hass, user_input)
            if not errors:
                self.data.update(_clean(user_input))
                return await self.async_step_helpers()
        return self.async_show_form(
            step_id="inverter", data_schema=inverter_schema({**self.data, **(user_input or {})}), errors=errors
        )

    async def async_step_helpers(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Existing helpers to keep in step (optional)."""
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _check_helpers(self.hass, user_input)
            if not errors:
                self.data.update(_clean(user_input))
                name = self.data.pop(CONF_NAME)
                return self.async_create_entry(title=name, data={}, options=self.data)
        return self.async_show_form(step_id="helpers", data_schema=helpers_schema(user_input or {}), errors=errors)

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
            errors = _check_inverter(self.hass, user_input)
            if not errors:
                self._merge(user_input, inverter_schema(cur))
                return await self.async_step_helpers()
        return self.async_show_form(
            step_id="inverter", data_schema=inverter_schema({**cur, **(user_input or {})}), errors=errors
        )

    async def async_step_helpers(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Existing helpers to keep in step (optional)."""
        cur = self._current()
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _check_helpers(self.hass, user_input)
            if not errors:
                self._merge(user_input, helpers_schema(cur))
                return self.async_create_entry(data=self.data)
        return self.async_show_form(step_id="helpers", data_schema=helpers_schema(user_input or cur), errors=errors)
