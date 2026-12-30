"""Sungrow hybrid inverters, through the Sungrow Modbus integration or its older YAML package."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
import voluptuous as vol

from ..const import (
    ADAPTER_SUNGROW,
    CONF_CAPACITY_ENTITY,
    CONF_DISCHARGE_WINDOWS,
    CONF_EMS_MODE_ENTITY,
    CONF_ENERGY_ENTITY,
    CONF_EXPORT_LIMIT_ENTITY,
    CONF_EXPORT_SWITCH_ENTITY,
    CONF_FORCED_CMD_ENTITY,
    CONF_FORCED_POWER_ENTITY,
    CONF_LEVEL_ENTITY,
    CONF_LEVEL_SCALE,
    CONF_MAX_DISCHARGE_ENTITY,
    CONF_MAX_SOC_ENTITY,
    CONF_POWER_ENTITY,
    CONF_POWER_SIGN,
    CONF_WEEKEND_SCHEDULE,
    CONF_WEEKEND_WINDOWS,
    LEVEL_SCALE_USABLE,
    POWER_SIGN_DISCHARGING,
    SUNGROW_CMD_CHARGE,
    SUNGROW_CMD_STOP,
    SUNGROW_DEFAULTS,
    SUNGROW_EMS_FORCED,
    SUNGROW_EMS_SELF,
    SUNGROW_OPTION_KEYS,
)
from .base import Adapter, Write
from .forms import domain_of, entity_field, optional
from .lookup import ENERGY_UNITS, POWER_UNITS, by_key, capacity_of, filled

SUNGROW_MODBUS = "sungrow_modbus"  # the Sungrow Modbus integration's domain
SUNGROW_INVERTER = ("select.ems_mode", "sensor.battery_level", "sensor.weekday_discharge_window_1")
SUNGROW_LOAD = "sensor.load_power"
SUNGROW_SOLAR = "sensor.total_dc_power"
SUNGROW_BATTERY = {
    CONF_LEVEL_ENTITY: ("sensor.battery_level", ("%",)),
    CONF_ENERGY_ENTITY: ("sensor.battery_charge_nominal", ENERGY_UNITS),
    CONF_POWER_ENTITY: ("sensor.battery_power", POWER_UNITS),
    CONF_CAPACITY_ENTITY: ("sensor.battery_capacity_high_precision", ENERGY_UNITS),
}
SUNGROW_CONTROLS = {
    CONF_EMS_MODE_ENTITY: "select.ems_mode",
    CONF_FORCED_CMD_ENTITY: "select.battery_forced_charge_discharge",
    CONF_FORCED_POWER_ENTITY: "number.battery_forced_charge_discharge_power",
    CONF_MAX_DISCHARGE_ENTITY: "number.battery_max_discharge_power",
    CONF_EXPORT_SWITCH_ENTITY: "switch.export_power_limit_mode",
    CONF_EXPORT_LIMIT_ENTITY: "number.export_power_limit",
}
SUNGROW_MAX_SOC = "number.battery_max_soc"


def _sungrow(hass: HomeAssistant) -> dict[str, str]:
    """The one inverter's entities. Empty without the integration, or with more inverters."""
    devices = by_key(hass, SUNGROW_MODBUS, by_device=True).values()
    inverters = [d for d in devices if any(k in d for k in SUNGROW_INVERTER)]
    return inverters[0] if len(inverters) == 1 else {}


def _sungrow_sensor(hass: HomeAssistant, key: str, units: tuple[str, ...]) -> str | None:
    """A sensor of the inverter. The YAML package has the same names as entity IDs."""
    if by_key(hass, SUNGROW_MODBUS, by_device=True):
        entity_id = _sungrow(hass).get(key)
    else:
        entity_id = key
    state = hass.states.get(entity_id) if entity_id else None
    return entity_id if state and state.attributes.get("unit_of_measurement") in units else None


def find_max_soc(hass: HomeAssistant) -> str | None:
    """The Sungrow inverter's number for the highest battery level. Not every setup has it."""
    if by_key(hass, SUNGROW_MODBUS, by_device=True):
        return _sungrow(hass).get(SUNGROW_MAX_SOC)
    known = er.async_get(hass).async_is_registered(SUNGROW_MAX_SOC) or hass.states.get(SUNGROW_MAX_SOC)
    return SUNGROW_MAX_SOC if known else None


class SungrowAdapter(Adapter):
    """Sungrow hybrid inverters through the Sungrow Modbus integration or its older YAML package.

    Charge: EMS mode "Forced mode", battery command "Forced charge", forced power in W.
    Stop: battery command "Stop (default)", EMS mode "Self-consumption mode (default)",
    forced power 0. Discharge limit: the battery max discharge power number.

    Those are the YAML package's options. The integration has "forced", "charge", "stop" and
    "self_consumption" instead; ``resolve`` sends whichever the dropdown offers.
    """

    key = ADAPTER_SUNGROW
    entity_keys = (*SUNGROW_DEFAULTS, CONF_MAX_SOC_ENTITY)

    @classmethod
    def fields(cls, cur: Mapping[str, Any]) -> dict[Any, Any]:
        """The entities written, with the YAML package's IDs until others are found."""
        return {
            **{
                vol.Required(k, default=cur.get(k, SUNGROW_DEFAULTS[k])): entity_field(domain_of(SUNGROW_DEFAULTS[k]))
                for k in SUNGROW_DEFAULTS
            },
            optional(CONF_MAX_SOC_ENTITY, cur): entity_field("number"),
        }

    @classmethod
    def find_controls(cls, hass: HomeAssistant) -> dict[str, Any]:
        """The inverter's own entities, else the YAML package's IDs."""
        inverter = _sungrow(hass)
        found = {k: inverter.get(key, SUNGROW_DEFAULTS[k]) for k, key in SUNGROW_CONTROLS.items()}
        return {**found, **filled({CONF_MAX_SOC_ENTITY: find_max_soc(hass)})}

    @classmethod
    def find_battery(cls, hass: HomeAssistant) -> dict[str, Any]:
        """The inverter's battery sensors, and how to read them."""
        found: dict[str, Any] = filled({k: _sungrow_sensor(hass, *v) for k, v in SUNGROW_BATTERY.items()})
        if CONF_LEVEL_ENTITY in found:
            found[CONF_LEVEL_SCALE] = LEVEL_SCALE_USABLE
        if CONF_POWER_ENTITY in found:
            found[CONF_POWER_SIGN] = POWER_SIGN_DISCHARGING
        return {**found, **capacity_of(hass, found.get(CONF_CAPACITY_ENTITY, ""))}

    @classmethod
    def find_power(cls, hass: HomeAssistant) -> tuple[str | None, str | None]:
        """House load and solar power."""
        return _sungrow_sensor(hass, SUNGROW_LOAD, POWER_UNITS), _sungrow_sensor(hass, SUNGROW_SOLAR, POWER_UNITS)

    @classmethod
    def find_windows(cls, hass: HomeAssistant) -> dict[str, Any]:
        """The inverter's discharge schedule."""
        inverter = _sungrow(hass)
        if "sensor.weekday_discharge_window_1" not in inverter:
            return {}

        def windows(day: str) -> list[str]:
            return [e for n in (1, 2) if (e := inverter.get(f"sensor.{day}_discharge_window_{n}"))]

        return filled(
            {
                CONF_DISCHARGE_WINDOWS: windows("weekday"),
                CONF_WEEKEND_WINDOWS: windows("weekend"),
                CONF_WEEKEND_SCHEDULE: inverter.get("binary_sensor.weekend_discharge"),
            }
        )

    def __init__(self, hass: HomeAssistant, conf: Mapping[str, Any]) -> None:
        """Set up from the config entry's options."""
        super().__init__(hass, conf)
        self._uses_keys: dict[str, bool] = {}

    def resolve(self, w: Write) -> Write:
        """The write with the option the dropdown offers.

        What it offered last is remembered, so a dropdown that is briefly gone doesn't look
        like a changed value, which would be sent over a manual change.
        """
        key = SUNGROW_OPTION_KEYS.get(w.value) if isinstance(w.value, str) else None
        if key is None:
            return w
        state = self.hass.states.get(w.entity_id)
        if state and (options := state.attributes.get("options")):
            self._uses_keys[w.entity_id] = w.value not in options and key in options
        return Write(w.entity_id, key) if self._uses_keys.get(w.entity_id) else w

    def _e(self, key: str) -> str:
        return self.conf.get(key) or SUNGROW_DEFAULTS[key]

    def charge_writes(self, power_w: int) -> list[Write]:
        """Forced charge at power_w."""
        return [
            Write(self._e(CONF_EMS_MODE_ENTITY), SUNGROW_EMS_FORCED),
            Write(self._e(CONF_FORCED_CMD_ENTITY), SUNGROW_CMD_CHARGE),
            Write(self._e(CONF_FORCED_POWER_ENTITY), power_w),
        ]

    def stop_writes(self) -> list[Write]:
        """Back to self-consumption."""
        return [
            Write(self._e(CONF_FORCED_CMD_ENTITY), SUNGROW_CMD_STOP),
            Write(self._e(CONF_EMS_MODE_ENTITY), SUNGROW_EMS_SELF),
            Write(self._e(CONF_FORCED_POWER_ENTITY), 0),
        ]

    def discharge_writes(self, max_w: int) -> list[Write]:
        """Battery max discharge power."""
        return [Write(self._e(CONF_MAX_DISCHARGE_ENTITY), max_w)]

    def export_writes(self) -> list[Write]:
        """Export power limit 0 W and its switch on."""
        return [
            Write(self._e(CONF_EXPORT_LIMIT_ENTITY), 0),
            Write(self._e(CONF_EXPORT_SWITCH_ENTITY), "on"),
        ]

    @property
    def entities(self) -> list[str]:
        """Entities written."""
        max_soc = self.conf.get(CONF_MAX_SOC_ENTITY)
        return [*(self._e(k) for k in SUNGROW_DEFAULTS), *([max_soc] if max_soc else [])]
