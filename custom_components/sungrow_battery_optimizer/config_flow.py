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
    DEFAULTS,
    DOMAIN,
    LEVEL_SCALE_ABSOLUTE,
    LEVEL_SCALE_USABLE,
    NAME,
    POWER_SIGN_CHARGING,
    POWER_SIGN_DISCHARGING,
    SUNGROW_DEFAULTS,
)
from .sources import merge_prices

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


def planning_schema(cur: Mapping[str, Any]) -> vol.Schema:
    """How to plan."""
    return vol.Schema(
        {
            _req(CONF_WEAR_COST, cur): _number(0, 10, 0.01),
            _opt(CONF_NO_DISCHARGE_FROM, cur): sel.TimeSelector(),
            _opt(CONF_NO_DISCHARGE_TO, cur): sel.TimeSelector(),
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


def _check_helpers(data: Mapping[str, Any]) -> dict[str, str]:
    if data.get(CONF_CONTROL_ENTITY) and not (data.get(CONF_CONTROL_ON_OPTION) and data.get(CONF_CONTROL_OFF_OPTION)):
        return {CONF_CONTROL_ON_OPTION: "options_needed"}
    return {}


def _domain_of(entity_id: str) -> str:
    return entity_id.split(".", 1)[0]


def _check_sources(hass: HomeAssistant, data: Mapping[str, Any]) -> dict[str, str]:
    attrs = [s.attributes if (s := hass.states.get(e)) else None for e in data.get(CONF_BUY_PRICE_ENTITIES, [])]
    return {} if merge_prices(attrs) else {CONF_BUY_PRICE_ENTITIES: "no_prices"}


def _check_battery(data: Mapping[str, Any]) -> dict[str, str]:
    return {CONF_RESERVE_PCT: "reserve_too_high"} if float(data[CONF_RESERVE_PCT]) >= 100 else {}


def _check_inverter(data: Mapping[str, Any]) -> dict[str, str]:
    ent = data.get(CONF_CHARGE_ENTITY)
    if (
        ent
        and _domain_of(ent) in ("select", "input_select")
        and not (data.get(CONF_CHARGE_OPTION) and data.get(CONF_IDLE_OPTION))
    ):
        return {CONF_CHARGE_OPTION: "options_needed"}
    return {}


def _clean(data: Mapping[str, Any]) -> dict[str, Any]:
    """Drop empty optional values; numbers that are whole stay floats only where needed."""
    return {k: v for k, v in data.items() if v not in (None, "", [])}


class PlannerConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up a planner."""

    VERSION = 1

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
            errors = _check_battery(user_input)
            if not errors:
                self.data.update(_clean(user_input))
                return await self.async_step_planning()
        return self.async_show_form(
            step_id="battery", data_schema=battery_schema(user_input or self.data), errors=errors
        )

    async def async_step_planning(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Planning settings."""
        if user_input is not None:
            self.data.update(_clean(user_input))
            return await self.async_step_inverter()
        return self.async_show_form(step_id="planning", data_schema=planning_schema(self.data))

    async def async_step_inverter(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The inverter's entities."""
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _check_inverter(user_input)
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
            errors = _check_helpers(user_input)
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
            errors = _check_battery(user_input)
            if not errors:
                self._merge(user_input, battery_schema(cur))
                return await self.async_step_planning()
        return self.async_show_form(step_id="battery", data_schema=battery_schema(user_input or cur), errors=errors)

    async def async_step_planning(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Planning settings."""
        cur = self._current()
        if user_input is not None:
            self._merge(user_input, planning_schema(cur))
            return await self.async_step_inverter()
        return self.async_show_form(step_id="planning", data_schema=planning_schema(cur))

    async def async_step_inverter(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The inverter's entities."""
        cur = self._current()
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _check_inverter(user_input)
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
            errors = _check_helpers(user_input)
            if not errors:
                self._merge(user_input, helpers_schema(cur))
                return self.async_create_entry(data=self.data)
        return self.async_show_form(step_id="helpers", data_schema=helpers_schema(user_input or cur), errors=errors)
