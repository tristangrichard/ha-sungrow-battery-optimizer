"""Switches: inverter control (off = shadow mode) and grid charging."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from . import PlannerConfigEntry
from .entity import PlannerEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: PlannerConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the switches."""
    c = entry.runtime_data
    switches: list[PlannerEntity] = [
        EnabledSwitch(c, "enabled"),
        ControlSwitch(c, "control"),
        GridChargingSwitch(c, "grid_charging"),
        GentleChargingSwitch(c, "gentle_charging"),
        ExportLimitSwitch(c, "export_limiting"),
    ]
    if c.can_limit_level:
        switches.append(SummerLimitSwitch(c, "summer_limit"))
    async_add_entities(switches)


class ExportLimitSwitch(PlannerEntity, SwitchEntity):
    """On: with the battery full and a negative (below threshold) export price, export is limited to 0 W."""

    _attr_entity_category = EntityCategory.CONFIG

    @property
    def is_on(self) -> bool:
        """Export limiting is allowed."""
        return self.coordinator.snapshot.export_limit_allowed

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Allow."""
        await self.coordinator.async_set_export_limiting(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Forbid."""
        await self.coordinator.async_set_export_limiting(False)


class EnabledSwitch(PlannerEntity, SwitchEntity):
    """Off: the planner does nothing at all, and hands the inverter back if it had it."""

    @property
    def is_on(self) -> bool:
        """The planner runs."""
        return self.coordinator.snapshot.enabled

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Run."""
        await self.coordinator.async_set_enabled(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Stop."""
        await self.coordinator.async_set_enabled(False)


class ControlSwitch(PlannerEntity, SwitchEntity):
    """On: the planner drives the inverter. Off (default): shadow mode, plan only."""

    _attr_entity_category = EntityCategory.CONFIG

    @property
    def is_on(self) -> bool:
        """Control is on."""
        return self.coordinator.snapshot.control_enabled

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Take control."""
        await self.coordinator.async_set_control(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Back to shadow mode."""
        await self.coordinator.async_set_control(False)


class GridChargingSwitch(PlannerEntity, SwitchEntity):
    """Off: no grid charges start, and a running one stops."""

    _attr_entity_category = EntityCategory.CONFIG

    @property
    def is_on(self) -> bool:
        """Grid charging is allowed."""
        return self.coordinator.snapshot.grid_charging_allowed

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Allow."""
        await self.coordinator.async_set_grid_charging(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Forbid."""
        await self.coordinator.async_set_grid_charging(False)


class GentleChargingSwitch(PlannerEntity, SwitchEntity):
    """On: grid charges run at lower power where that costs little. Off (default): the cheapest plan."""

    _attr_entity_category = EntityCategory.CONFIG

    @property
    def is_on(self) -> bool:
        """Gentle charging is on."""
        return self.coordinator.snapshot.gentle_charging

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Charge gently."""
        await self.coordinator.async_set_gentle_charging(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Only look at the price."""
        await self.coordinator.async_set_gentle_charging(False)


class SummerLimitSwitch(PlannerEntity, SwitchEntity):
    """On: in the sunny months the battery isn't charged to 100%, except to balance its cells."""

    _attr_entity_category = EntityCategory.CONFIG

    @property
    def is_on(self) -> bool:
        """The summer limit is on."""
        return self.coordinator.summer.on

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The highest level for today (0% = empty), and when the battery was last full."""
        c = self.coordinator
        today = dt_util.now().date()
        return {
            "max_level": c.max_soc_plan()[today],
            "balancing": c.summer.balancing(today, today),
            "last_full": c.summer.last_full.isoformat() if c.summer.last_full else None,
        }

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Limit."""
        await self.coordinator.async_set_summer_limit(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Charge to 100% all year."""
        await self.coordinator.async_set_summer_limit(False)
