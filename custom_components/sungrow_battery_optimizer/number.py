"""Number: how busy a day the planner expects, as a slider."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import PlannerConfigEntry
from .const import CONF_LOAD_PERCENTILE
from .entity import PlannerEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: PlannerConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the slider."""
    async_add_entities([LoadPercentileNumber(entry.runtime_data, CONF_LOAD_PERCENTILE)])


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
