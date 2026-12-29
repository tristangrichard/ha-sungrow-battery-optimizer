"""Numbers, as sliders: how busy a day the planner expects, and how slow gentle charging may go."""

from __future__ import annotations

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfPower
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import PlannerConfigEntry
from .const import CONF_LOAD_PERCENTILE
from .entity import PlannerEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: PlannerConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the sliders."""
    c = entry.runtime_data
    async_add_entities([LoadPercentileNumber(c, CONF_LOAD_PERCENTILE), GentleMinimumNumber(c, "gentle_min_power")])


class LoadPercentileNumber(PlannerEntity, NumberEntity):
    """The house load percentile: the same setting as in the options, without a reload."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.SLIDER
    _attr_native_min_value = 50
    _attr_native_max_value = 100
    _attr_native_step = 5
    _attr_native_unit_of_measurement = PERCENTAGE

    @property
    def native_value(self) -> float:
        """The percentile in use. The options also allow values the slider can't be set to."""
        return float(self.coordinator.conf[CONF_LOAD_PERCENTILE])

    async def async_set_native_value(self, value: float) -> None:
        """Plan with another percentile."""
        await self.coordinator.async_set_load_percentile(value)


class GentleMinimumNumber(PlannerEntity, NumberEntity):
    """The lowest power gentle charging uses, between the charge power limits in the options."""

    _attr_device_class = NumberDeviceClass.POWER
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.SLIDER
    _attr_native_step = 100
    _attr_native_unit_of_measurement = UnitOfPower.WATT

    @property
    def native_min_value(self) -> float:
        """The lowest grid charge power."""
        return self.coordinator.settings.min_charge_w

    @property
    def native_max_value(self) -> float:
        """The maximum charge power."""
        return self.coordinator.settings.max_charge_kw * 1000

    @property
    def native_value(self) -> float:
        """The power in use."""
        return self.coordinator.settings.gentle_power_w

    async def async_set_native_value(self, value: float) -> None:
        """Plan with another lowest power."""
        await self.coordinator.async_set_gentle_min(value)
