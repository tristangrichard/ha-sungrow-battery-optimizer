"""Huawei SUN2000 inverters with a battery, through the Huawei Solar integration."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import logging
import math
import re
from typing import Any, NamedTuple

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from ..const import (
    ADAPTER_HUAWEI,
    CONF_CAPACITY_ENTITY,
    CONF_CHARGE_STATUS_ENTITY,
    CONF_LEVEL_ENTITY,
    CONF_LEVEL_SCALE,
    CONF_MAX_DISCHARGE_ENTITY,
    CONF_POWER_ENTITY,
    CONF_POWER_SIGN,
    CONF_RESERVE_PCT,
    HUAWEI_CHARGE,
    HUAWEI_SOLAR,
    HUAWEI_STOP,
    LEVEL_SCALE_ABSOLUTE,
    POWER_SIGN_CHARGING,
)
from ..planner import HOLD_W
from .base import Adapter, Write
from .forms import entity_field, required
from .lookup import by_key, capacity_of, filled, number_of

_LOGGER = logging.getLogger(__name__)

# The integration's entities as "domain.translation_key". Those of the battery:
HUAWEI_CONTROLS = {
    CONF_CHARGE_STATUS_ENTITY: "sensor.forcible_charge_summary",
    CONF_MAX_DISCHARGE_ENTITY: "number.storage_maximum_discharging_power",
}
HUAWEI_LEVEL = "sensor.storage_state_of_capacity"
HUAWEI_POWER = "sensor.storage_charge_discharge_power"
HUAWEI_CAPACITY = "sensor.storage_rated_capacity"
HUAWEI_RESERVE = "number.storage_discharging_cutoff_capacity"
# Those of the inverter, the EMMA or the SDongle:
HUAWEI_LOAD = ("sensor.load_power", "sensor.sdongle_load_power")
HUAWEI_SOLAR_POWER = "sensor.input_power"

HUAWEI_CHARGING = re.compile(r"Charging at (\d+)")
HUAWEI_STOPPED = "Stopped"
HUAWEI_SPARE_MIN = 5  # the planner stops a charge itself: the inverter's own end is only a safety net
HUAWEI_MAX_MIN = 1440


def _huawei(hass: HomeAssistant) -> dict[str, str]:
    """The one Huawei battery's entities. Empty without one, or with more."""
    devices = by_key(hass, HUAWEI_SOLAR, by_device=True).values()
    batteries = [d for d in devices if HUAWEI_LEVEL in d]
    return batteries[0] if len(batteries) == 1 else {}


def _huawei_only(hass: HomeAssistant, key: str) -> str | None:
    """The only Huawei entity with this key, whatever device it is on."""
    found = [d[key] for d in by_key(hass, HUAWEI_SOLAR, by_device=True).values() if key in d]
    return found[0] if len(found) == 1 else None


def _huawei_battery(hass: HomeAssistant) -> dict[str, Any]:
    """The Huawei battery's sensors, and how to read them."""
    battery = _huawei(hass)
    if not battery:
        return {}
    found: dict[str, Any] = {CONF_LEVEL_ENTITY: battery[HUAWEI_LEVEL], CONF_LEVEL_SCALE: LEVEL_SCALE_ABSOLUTE}
    if power := battery.get(HUAWEI_POWER):
        found |= {CONF_POWER_ENTITY: power, CONF_POWER_SIGN: POWER_SIGN_CHARGING}
    if capacity := battery.get(HUAWEI_CAPACITY):
        found |= {CONF_CAPACITY_ENTITY: capacity, **capacity_of(hass, capacity)}
    reserve = number_of(hass, battery.get(HUAWEI_RESERVE))
    if reserve is not None and 0 <= reserve <= 90:
        found[CONF_RESERVE_PCT] = reserve
    return found


class _HuaweiCharge(NamedTuple):
    """A forcible charge: a new power or end is a new command."""

    power_w: int
    end: int | None

    def __str__(self) -> str:
        return f"a charge at {self.power_w} W"


def _same_huawei_charge(have: Any, want: Any) -> bool:
    """The status sensor reads "Stopped" or "Charging at 3000W for 65 minutes"."""
    if isinstance(want, _HuaweiCharge):
        found = HUAWEI_CHARGING.match(str(have))
        return found is not None and int(found[1]) == want.power_w
    return have == want


class HuaweiAdapter(Adapter):
    """Huawei SUN2000 inverters with a battery, through the Huawei Solar integration.

    Charge: its forcible charge action, with a power and a time. Stop: its stop action. What
    became of them is read from its forcible charge sensor, which stands for them here.
    Discharge limit: the maximum discharging power number.
    """

    key = ADAPTER_HUAWEI
    entity_keys = (CONF_CHARGE_STATUS_ENTITY, CONF_MAX_DISCHARGE_ENTITY)

    @classmethod
    def fields(cls, cur: Mapping[str, Any]) -> dict[Any, Any]:
        """The sensor that shows the charge, and the discharge limit."""
        return {
            required(CONF_CHARGE_STATUS_ENTITY, cur): entity_field("sensor"),
            required(CONF_MAX_DISCHARGE_ENTITY, cur): entity_field("number"),
        }

    @classmethod
    def check(cls, hass: HomeAssistant, data: Mapping[str, Any]) -> dict[str, str]:
        """The integration must be allowed to control the battery."""
        entry = er.async_get(hass).async_get(data[CONF_CHARGE_STATUS_ENTITY])
        if entry is None or entry.platform != HUAWEI_SOLAR or entry.translation_key != "forcible_charge_summary":
            return {CONF_CHARGE_STATUS_ENTITY: "not_charge_status"}
        if not hass.services.has_service(HUAWEI_SOLAR, HUAWEI_CHARGE):
            return {CONF_CHARGE_STATUS_ENTITY: "no_forcible_charge"}
        return {}

    @classmethod
    def find_controls(cls, hass: HomeAssistant) -> dict[str, Any]:
        """The battery's own entities."""
        battery = _huawei(hass)
        return filled({k: battery.get(key) for k, key in HUAWEI_CONTROLS.items()})

    @classmethod
    def find_battery(cls, hass: HomeAssistant) -> dict[str, Any]:
        """The battery's sensors, and how to read them."""
        return _huawei_battery(hass)

    @classmethod
    def find_power(cls, hass: HomeAssistant) -> tuple[str | None, str | None]:
        """House load and solar power."""
        load = next((e for k in HUAWEI_LOAD if (e := _huawei_only(hass, k))), None)
        return load, _huawei_only(hass, HUAWEI_SOLAR_POWER)

    @property
    def _status(self) -> str:
        return self.conf[CONF_CHARGE_STATUS_ENTITY]

    def _battery(self) -> str | None:
        """The battery's device, which the actions are for."""
        entry = er.async_get(self.hass).async_get(self._status)
        return entry.device_id if entry else None

    def _highest(self) -> float | None:
        """The most the battery charges at. The action refuses more."""
        registry = er.async_get(self.hass)
        if battery := self._battery():
            for e in er.async_entries_for_device(registry, battery):
                if e.domain == "number" and e.translation_key == "storage_maximum_charging_power":
                    state = self.hass.states.get(e.entity_id)
                    highest = state.attributes.get("max") if state else None
                    return highest if isinstance(highest, (int, float)) and highest > 0 else None
        return None

    def charge_writes(self, power_w: int) -> list[Write]:
        """Forcible charge at power_w until the charge should end."""
        if highest := self._highest():
            power_w = min(power_w, int(highest))
        return [Write(self._status, _HuaweiCharge(power_w, self.charge_end))]

    def stop_writes(self) -> list[Write]:
        """No forcible charge: the working mode set in the inverter counts again."""
        return [Write(self._status, HUAWEI_STOPPED)]

    def discharge_writes(self, max_w: int) -> list[Write]:
        """Maximum discharging power. 0 W holds the battery."""
        return super().discharge_writes(0 if max_w <= HOLD_W else max_w)

    def same(self, entity_id: str) -> Callable[[Any, Any], bool]:
        """The status sensor is compared by its text."""
        return _same_huawei_charge if entity_id == self._status else super().same(entity_id)

    async def _async_send(self, w: Write) -> None:
        if w.entity_id != self._status:
            await super()._async_send(w)
            return
        action, data = HUAWEI_STOP, {"device_id": self._battery()}
        if isinstance(w.value, _HuaweiCharge):
            left_ms = (w.value.end or 0) - dt_util.utcnow().timestamp() * 1000
            minutes = max(0, math.ceil(left_ms / 60_000)) + HUAWEI_SPARE_MIN
            action = HUAWEI_CHARGE
            data |= {"power": w.value.power_w, "duration": min(minutes, HUAWEI_MAX_MIN)}
        try:
            await self.hass.services.async_call(HUAWEI_SOLAR, action, data, blocking=True)
        except Exception as err:
            _LOGGER.warning("%s.%s failed: %s", HUAWEI_SOLAR, action, err)

    @property
    def entities(self) -> list[str]:
        """Entities written, and the sensor that stands for the charge."""
        return [self._status, self.conf[CONF_MAX_DISCHARGE_ENTITY]]
