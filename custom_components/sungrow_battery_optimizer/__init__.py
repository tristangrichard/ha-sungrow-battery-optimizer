"""Sungrow Battery Optimizer: plans home-battery grid charging and discharge limits from prices."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.typing import ConfigType
import voluptuous as vol

from .const import (
    ATTR_CONFIG_ENTRY_ID,
    DOMAIN,
    SERVICE_DISABLE_CONTROL,
    SERVICE_ENABLE_CONTROL,
    SERVICE_PLAN_NOW,
)
from .coordinator import PlannerCoordinator

PLATFORMS = [Platform.SENSOR, Platform.SWITCH]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
SERVICE_SCHEMA = vol.Schema({vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string})

type PlannerConfigEntry = ConfigEntry[PlannerCoordinator]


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


async def async_setup_entry(hass: HomeAssistant, entry: PlannerConfigEntry) -> bool:
    """Set up from a config entry."""
    coordinator = PlannerCoordinator(hass, entry)
    await coordinator.async_setup()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def _async_reload(hass: HomeAssistant, entry: PlannerConfigEntry) -> None:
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
    from .const import CONF_MAX_DISCHARGE_KW, DEFAULTS, STORAGE_VERSION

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
