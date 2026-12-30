"""FoxESS hybrid inverters, through the FoxESS - Modbus integration."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import math
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from ..const import (
    ADAPTER_FOXESS,
    CONF_CHARGE_POWER_ENTITY,
    CONF_DISCHARGE_CURRENT_ENTITY,
    CONF_EXPORT_LIMIT_ENTITY,
    CONF_LEVEL_ENTITY,
    CONF_LEVEL_SCALE,
    CONF_MAX_SOC_ENTITY,
    CONF_POWER_ENTITY,
    CONF_POWER_SIGN,
    CONF_RESERVE_PCT,
    CONF_VOLTAGE_ENTITY,
    CONF_WORK_MODE_ENTITY,
    FOXESS_CHARGE,
    FOXESS_SELF_USE,
    LEVEL_SCALE_ABSOLUTE,
    POWER_SIGN_DISCHARGING,
)
from ..planner import HOLD_W
from .base import Adapter, Write, same_within
from .forms import entity_field, optional, options_of, required, unit_of
from .lookup import filled, number_of

FOXESS_MODBUS = "foxess_modbus"  # the FoxESS - Modbus integration's domain
# Its entities as "domain.key". The key ends their unique ID, after the inverter's own prefix.
FOXESS_WORK_MODE = "select.work_mode"
FOXESS_LOAD = "sensor.load_power"
FOXESS_SOLAR = "sensor.pv_power_now"
# The H3 Pro and H3 Smart number their batteries.
FOXESS_LEVEL = ("sensor.battery_soc", "sensor.battery_soc_1")
FOXESS_SECOND_LEVEL = "sensor.battery_soc_2"
FOXESS_POWER = "sensor.invbatpower"
FOXESS_VOLTAGE = ("sensor.invbatvolt", "sensor.batvolt", "sensor.invbatvolt_1", "sensor.batvolt_1")
FOXESS_RESERVE = ("number.min_soc_on_grid", "number.min_soc")
FOXESS_CONTROLS = {
    CONF_WORK_MODE_ENTITY: FOXESS_WORK_MODE,
    CONF_CHARGE_POWER_ENTITY: "number.force_charge_power",
    CONF_DISCHARGE_CURRENT_ENTITY: "number.max_discharge_current",
    CONF_EXPORT_LIMIT_ENTITY: "number.export_power_limit",
    CONF_MAX_SOC_ENTITY: "number.max_soc",
}


def _foxess(hass: HomeAssistant) -> dict[str, str]:
    """The one FoxESS inverter that can be controlled. Empty without one, or with more.

    The integration sets no translation keys. Its unique IDs are "foxess_modbus_", a prefix the
    user may have given the inverter, and the key; the work mode's shows what the prefix is.
    """
    devices: dict[str, list[er.RegistryEntry]] = {}
    for e in er.async_get(hass).entities.values():
        if e.platform == FOXESS_MODBUS and e.disabled_by is None and e.device_id:
            devices.setdefault(e.device_id, []).append(e)
    inverters = []
    domain, key = FOXESS_WORK_MODE.split(".")
    for entries in devices.values():
        for mode in entries:
            if mode.domain == domain and mode.unique_id.endswith(f"_{key}"):
                prefix = mode.unique_id.removesuffix(key)
                inverters.append(
                    {
                        f"{e.domain}.{e.unique_id.removeprefix(prefix)}": e.entity_id
                        for e in entries
                        if e.unique_id.startswith(prefix)
                    }
                )
                break
    return inverters[0] if len(inverters) == 1 else {}


def _foxess_battery(hass: HomeAssistant) -> dict[str, Any]:
    """The FoxESS inverter's battery sensors. With two batteries, the level is left to the user."""
    inverter = _foxess(hass)
    if not inverter:
        return {}
    found: dict[str, Any] = {CONF_LEVEL_SCALE: LEVEL_SCALE_ABSOLUTE}
    if not number_of(hass, inverter.get(FOXESS_SECOND_LEVEL)):
        found[CONF_LEVEL_ENTITY] = next((inverter[k] for k in FOXESS_LEVEL if k in inverter), None)
    if power := inverter.get(FOXESS_POWER):
        found |= {CONF_POWER_ENTITY: power, CONF_POWER_SIGN: POWER_SIGN_DISCHARGING}
    reserve = next((v for k in FOXESS_RESERVE if (v := number_of(hass, inverter.get(k))) is not None), None)
    if reserve is not None and 0 <= reserve <= 90:
        found[CONF_RESERVE_PCT] = reserve
    return {k: v for k, v in found.items() if v is not None}


class FoxessAdapter(Adapter):
    """FoxESS hybrid inverters through the FoxESS - Modbus integration.

    Charge: force charge power (kW), then work mode "Force Charge".
    Stop: the work mode and charge power from before the charge, or "Self Use" if not known.
    Discharge limit: the max discharge current (A), worked out from the battery's voltage.
    """

    key = ADAPTER_FOXESS
    entity_keys = (
        CONF_WORK_MODE_ENTITY,
        CONF_CHARGE_POWER_ENTITY,
        CONF_DISCHARGE_CURRENT_ENTITY,
        CONF_VOLTAGE_ENTITY,
        CONF_EXPORT_LIMIT_ENTITY,
        CONF_MAX_SOC_ENTITY,
    )

    @classmethod
    def fields(cls, cur: Mapping[str, Any]) -> dict[Any, Any]:
        """The entities written, and the voltage to work the current out with."""
        return {
            required(CONF_WORK_MODE_ENTITY, cur): entity_field("select"),
            required(CONF_CHARGE_POWER_ENTITY, cur): entity_field("number"),
            required(CONF_DISCHARGE_CURRENT_ENTITY, cur): entity_field("number"),
            required(CONF_VOLTAGE_ENTITY, cur): entity_field("sensor", device_class="voltage"),
            optional(CONF_EXPORT_LIMIT_ENTITY, cur): entity_field("number"),
            optional(CONF_MAX_SOC_ENTITY, cur): entity_field("number"),
        }

    @classmethod
    def check(cls, hass: HomeAssistant, data: Mapping[str, Any]) -> dict[str, str]:
        """Force Charge must be offered, and the units must be A and V."""
        offered = options_of(hass, data[CONF_WORK_MODE_ENTITY])
        if offered is not None and not {FOXESS_CHARGE, FOXESS_SELF_USE} <= set(offered):
            return {CONF_WORK_MODE_ENTITY: "no_force_charge"}
        if unit_of(hass, data[CONF_DISCHARGE_CURRENT_ENTITY]) not in (None, "A"):
            return {CONF_DISCHARGE_CURRENT_ENTITY: "not_amps"}
        if unit_of(hass, data[CONF_VOLTAGE_ENTITY]) not in (None, "V"):
            return {CONF_VOLTAGE_ENTITY: "not_volts"}
        return {}

    @classmethod
    def find_controls(cls, hass: HomeAssistant) -> dict[str, Any]:
        """The inverter's own entities."""
        inverter = _foxess(hass)
        voltage = next((inverter[k] for k in FOXESS_VOLTAGE if k in inverter), None)
        return filled({**{k: inverter.get(key) for k, key in FOXESS_CONTROLS.items()}, CONF_VOLTAGE_ENTITY: voltage})

    @classmethod
    def find_battery(cls, hass: HomeAssistant) -> dict[str, Any]:
        """The inverter's battery sensors, and how to read them."""
        return _foxess_battery(hass)

    @classmethod
    def find_power(cls, hass: HomeAssistant) -> tuple[str | None, str | None]:
        """House load and solar power."""
        inverter = _foxess(hass)
        return inverter.get(FOXESS_LOAD), inverter.get(FOXESS_SOLAR)

    def __init__(self, hass: HomeAssistant, conf: Mapping[str, Any]) -> None:
        """Set up from the config entry's options."""
        super().__init__(hass, conf)
        self._volts: float | None = None
        self._limit: tuple[int, float] | None = None  # the last limit in W, and the A it became

    def _attr(self, key: str, attr: str) -> Any:
        state = self.hass.states.get(self.conf[key])
        return state.attributes.get(attr) if state else None

    def _power(self, power_w: int) -> float:
        """Charge power in the number's own unit, and no more than it takes."""
        power = power_w if self._attr(CONF_CHARGE_POWER_ENTITY, "unit_of_measurement") == "W" else power_w / 1000
        highest = self._attr(CONF_CHARGE_POWER_ENTITY, "max")
        return min(power, highest) if isinstance(highest, (int, float)) and highest > 0 else power

    def _amps(self, max_w: int) -> float | None:
        """The current for a power, rounded down. None while the voltage was never read.

        Worked out once per limit: the voltage always moves a little, and following it would
        write to the inverter all the time.
        """
        if max_w <= HOLD_W:
            return 0.0
        if self._limit and self._limit[0] == max_w:
            return self._limit[1]
        volts = self.read(self.conf[CONF_VOLTAGE_ENTITY])
        if isinstance(volts, (int, float)) and volts > 0:
            self._volts = volts
        if self._volts is None:
            return None
        self._limit = (max_w, math.floor(max_w / self._volts * 10) / 10)
        return self._limit[1]

    def charge_writes(self, power_w: int) -> list[Write]:
        """The power first, so the charge doesn't start at the last one's."""
        return [
            Write(self.conf[CONF_CHARGE_POWER_ENTITY], self._power(power_w)),
            Write(self.conf[CONF_WORK_MODE_ENTITY], FOXESS_CHARGE),
        ]

    def stop_writes(self) -> list[Write]:
        """Back to the work mode and charge power from before the charge."""
        mode, power = self.conf[CONF_WORK_MODE_ENTITY], self.conf[CONF_CHARGE_POWER_ENTITY]
        out = [Write(mode, self.before.get(mode, FOXESS_SELF_USE))]
        if power in self.before:
            out.append(Write(power, self.before[power]))
        return out

    def remember(self) -> bool:
        """The work mode and charge power, unless the inverter is in a charge already.

        After a restart in the middle of a charge, what was saved counts: the inverter may have
        changed mode by itself while nobody drove it.
        """
        mode, power = self.conf[CONF_WORK_MODE_ENTITY], self.conf[CONF_CHARGE_POWER_ENTITY]
        wanted = self.writer.wanted(mode)
        if wanted == FOXESS_CHARGE or (wanted is None and self.before):
            return False
        state = self.hass.states.get(mode)
        if state is None or state.state in (FOXESS_CHARGE, "unknown", "unavailable"):
            return False
        now = {mode: state.state}
        if (value := self.read(power)) is not None:
            now[power] = value
        changed = now != self.before
        self.before = now
        return changed

    def discharge_writes(self, max_w: int) -> list[Write]:
        """Battery max discharge current. 0 A holds the battery."""
        amps = self._amps(max_w)
        return [] if amps is None else [Write(self.conf[CONF_DISCHARGE_CURRENT_ENTITY], amps)]

    def same(self, entity_id: str) -> Callable[[Any, Any], bool]:
        """Amps and kW are small numbers, so they are compared more closely than W."""
        if entity_id == self.conf[CONF_DISCHARGE_CURRENT_ENTITY]:
            return same_within(0.05)
        if (
            entity_id == self.conf[CONF_CHARGE_POWER_ENTITY]
            and self._attr(CONF_CHARGE_POWER_ENTITY, "unit_of_measurement") != "W"
        ):
            return same_within(0.01)
        return super().same(entity_id)

    @property
    def entities(self) -> list[str]:
        """Entities written."""
        keys = (
            CONF_WORK_MODE_ENTITY,
            CONF_CHARGE_POWER_ENTITY,
            CONF_DISCHARGE_CURRENT_ENTITY,
            CONF_EXPORT_LIMIT_ENTITY,
            CONF_MAX_SOC_ENTITY,
        )
        return [e for e in (self.conf.get(k) for k in keys) if e]
