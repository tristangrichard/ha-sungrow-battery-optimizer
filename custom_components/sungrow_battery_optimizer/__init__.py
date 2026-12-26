"""Sungrow Battery Optimizer: plans home-battery grid charging and discharge limits from prices."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import slugify
import voluptuous as vol

from .const import (
    ATTR_CONFIG_ENTRY_ID,
    CONF_LOAD_PERCENTILE,
    DEFAULTS,
    DOMAIN,
    OLD_FULL_BY_MORNING_OPTIONS,
    OLD_HELPER_OPTIONS,
    OLD_LOAD_PERCENTILE,
    SERVICE_DISABLE_CONTROL,
    SERVICE_ENABLE_CONTROL,
    SERVICE_PLAN_NOW,
)
from .coordinator import PlannerCoordinator

PLATFORMS = [Platform.NUMBER, Platform.SENSOR, Platform.SWITCH]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
SERVICE_SCHEMA = vol.Schema({vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string})

type PlannerConfigEntry = ConfigEntry[PlannerCoordinator]

# Before 0.3.0 these two sensors had fixed entity IDs; Home Assistant added _2, _3 ... on a clash.
OLD_PLAN_SENSOR_IDS = {"grid_charge_plan": "battery_grid_charge_plan", "plan_summary": "battery_plan_summary"}


def _coordinators(hass: HomeAssistant, call: ServiceCall) -> list[PlannerCoordinator]:
    entry_id = call.data.get(ATTR_CONFIG_ENTRY_ID)
    entries = [
        e for e in hass.config_entries.async_loaded_entries(DOMAIN) if entry_id is None or e.entry_id == entry_id
    ]
    if not entries:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="no_entry", translation_placeholders={"entry_id": str(entry_id)}
        )
    return [e.runtime_data for e in entries]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the services."""

    async def plan_now(call: ServiceCall) -> None:
        for c in _coordinators(hass, call):
            await c.async_plan("service")

    async def enable_control(call: ServiceCall) -> None:
        for c in _coordinators(hass, call):
            await c.async_set_control(True)

    async def disable_control(call: ServiceCall) -> None:
        for c in _coordinators(hass, call):
            await c.async_set_control(False)

    hass.services.async_register(DOMAIN, SERVICE_PLAN_NOW, plan_now, SERVICE_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_ENABLE_CONTROL, enable_control, SERVICE_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_DISABLE_CONTROL, disable_control, SERVICE_SCHEMA)
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Bring older settings up to date.

    1.2 moves the house load percentile off its old default. That made up for a planned battery drain
    that was too low, and with the drain right it would hold back far too much energy.
    1.3 drops the links to the user's own helpers: the planner has its own entities for all of them.
    1.4 drops the full-by-morning rule's settings: prices and expected use decide when to charge.
    """
    if entry.version > 1:
        return False
    if entry.minor_version < 2:

        def moved(conf: Mapping[str, Any]) -> dict[str, Any]:
            if conf.get(CONF_LOAD_PERCENTILE) != OLD_LOAD_PERCENTILE:
                return dict(conf)
            return {**conf, CONF_LOAD_PERCENTILE: DEFAULTS[CONF_LOAD_PERCENTILE]}

        hass.config_entries.async_update_entry(
            entry, data=moved(entry.data), options=moved(entry.options), minor_version=2
        )
    for version, dropped in ((3, OLD_HELPER_OPTIONS), (4, OLD_FULL_BY_MORNING_OPTIONS)):
        if entry.minor_version < version:
            hass.config_entries.async_update_entry(
                entry,
                data={k: v for k, v in entry.data.items() if k not in dropped},
                options={k: v for k, v in entry.options.items() if k not in dropped},
                minor_version=version,
            )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: PlannerConfigEntry) -> bool:
    """Set up from a config entry."""
    _rename_old_plan_sensors(hass, entry)
    coordinator = PlannerCoordinator(hass, entry)
    await coordinator.async_setup()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


def _rename_old_plan_sensors(hass: HomeAssistant, entry: PlannerConfigEntry) -> None:
    """Give the plan sensors IDs that start with the entry's name, like the other entities."""
    registry = er.async_get(hass)
    for key, old in OLD_PLAN_SENSOR_IDS.items():
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_{key}")
        if not entity_id:
            continue
        object_id = entity_id.split(".", 1)[1]
        suffix = object_id.removeprefix(old)
        if object_id != old and not (suffix.startswith("_") and suffix[1:].isdigit()):
            continue  # not an old fixed ID: already new, or renamed by the user
        new = f"sensor.{slugify(entry.title)}_{key}"
        if new != entity_id and not registry.async_is_registered(new) and hass.states.get(new) is None:
            registry.async_update_entity(entity_id, new_entity_id=new)


async def _async_reload(hass: HomeAssistant, entry: PlannerConfigEntry) -> None:
    if entry.runtime_data.is_current(entry):
        return  # the planner made this change itself and already uses it
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: PlannerConfigEntry) -> bool:
    """Unload. A running charge carries on: its state is stored, and a reload picks it up."""
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if ok:
        await entry.runtime_data.async_shutdown()
    return ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Removed while in control: end a charge it started and lift the discharge limit."""
    from homeassistant.helpers.storage import Store
    from homeassistant.util import dt as dt_util

    from .adapters import make_adapter
    from .const import CONF_MAX_DISCHARGE_KW, STORAGE_VERSION

    state_store: Store = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.state")
    history_store: Store = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.history")
    state = await state_store.async_load() or {}
    if state.get("control_enabled"):
        conf = {**DEFAULTS, **entry.data, **entry.options}
        adapter = make_adapter(hass, conf)
        if state.get("charge"):
            adapter.want(adapter.stop_writes())
        adapter.want(adapter.discharge_writes(round(float(conf[CONF_MAX_DISCHARGE_KW]) * 1000)))
        await adapter.async_apply(int(dt_util.utcnow().timestamp() * 1000))
    await state_store.async_remove()
    await history_store.async_remove()
