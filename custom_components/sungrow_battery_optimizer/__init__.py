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
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util, slugify
import voluptuous as vol

from .adapters import Write, make_adapter
from .const import (
    ATTR_CONFIG_ENTRY_ID,
    CONF_ADAPTER,
    CONF_LOAD_PERCENTILE,
    CONF_MAX_DISCHARGE_KW,
    CONF_MAX_SOC_ENTITY,
    CONF_WEAR_COST,
    DEFAULTS,
    DOMAIN,
    OLD_EXPORT_NORMAL_W,
    OLD_FULL_BY_MORNING_OPTIONS,
    OLD_HELPER_OPTIONS,
    OLD_LOAD_PERCENTILE,
    OLD_WEAR_COST,
    SERVICE_DISABLE_CONTROL,
    SERVICE_ENABLE_CONTROL,
    SERVICE_PLAN_NOW,
    STORAGE_VERSION,
)
from .coordinator import PlannerCoordinator
from .inverters import adapter_class

PLATFORMS = [Platform.NUMBER, Platform.SENSOR, Platform.SWITCH]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
SERVICE_SCHEMA = vol.Schema({vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string})

type PlannerConfigEntry = ConfigEntry[PlannerCoordinator]

# Before 0.3.0 these two sensors had fixed entity IDs; Home Assistant added _2, _3 ... on a clash.
OLD_PLAN_SENSOR_IDS = {"grid_charge_plan": "battery_grid_charge_plan", "plan_summary": "battery_plan_summary"}
# Sensors that are gone. 0.19.0: the target level, which the grid charge plan has for every window.
DROPPED_SENSORS = ("target_level",)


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
    1.5 drops the export limit to go back to: the inverter's own limits are read and restored.
    1.6 drops a wear cost still on its old default, one amount for every currency: it now follows
    the prices unless an amount is set.
    1.7 fills in the inverter's number for the highest battery level, for the summer limit.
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
    if entry.minor_version < 5:
        await _async_keep_old_limits(hass, entry)
        hass.config_entries.async_update_entry(
            entry,
            data={k: v for k, v in entry.data.items() if k != OLD_EXPORT_NORMAL_W},
            options={k: v for k, v in entry.options.items() if k != OLD_EXPORT_NORMAL_W},
            minor_version=5,
        )
    if entry.minor_version < 6:

        def automatic(conf: Mapping[str, Any]) -> dict[str, Any]:
            return {k: v for k, v in conf.items() if k != CONF_WEAR_COST or v != OLD_WEAR_COST}

        hass.config_entries.async_update_entry(
            entry, data=automatic(entry.data), options=automatic(entry.options), minor_version=6
        )
    if entry.minor_version < 7:
        options = dict(entry.options)
        conf = {**DEFAULTS, **entry.data, **options}
        found = adapter_class(conf[CONF_ADAPTER]).find_controls(hass)
        if max_soc := found.get(CONF_MAX_SOC_ENTITY):
            options.setdefault(CONF_MAX_SOC_ENTITY, max_soc)
        hass.config_entries.async_update_entry(entry, options=options, minor_version=7)
    return True


async def _async_keep_old_limits(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """In control during the upgrade: the inverter may hold a limit the old version set.

    What it held before that was never saved, so it goes back to what the old version would set.
    """
    store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.state")
    state = await store.async_load() or {}
    if not state.get("control_enabled") or not state.get("enabled", True) or "originals" in state:
        return
    conf = {**DEFAULTS, **entry.data, **entry.options}
    adapter = make_adapter(hass, conf)
    originals: dict[str, float | str] = {
        w.entity_id: round(float(conf[CONF_MAX_DISCHARGE_KW]) * 1000) for w in adapter.discharge_writes(0)
    }
    if state.get("export_limited"):
        normal = conf.get(OLD_EXPORT_NORMAL_W)
        for w in adapter.export_writes():
            originals[w.entity_id] = "off" if w.value == "on" else int(8000 if normal is None else normal)
    await store.async_save({**state, "originals": originals})


async def async_setup_entry(hass: HomeAssistant, entry: PlannerConfigEntry) -> bool:
    """Set up from a config entry."""
    _rename_old_plan_sensors(hass, entry)
    _remove_dropped_sensors(hass, entry)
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


def _remove_dropped_sensors(hass: HomeAssistant, entry: PlannerConfigEntry) -> None:
    """Remove sensors older versions had, so they don't stay behind as unavailable."""
    registry = er.async_get(hass)
    for key in DROPPED_SENSORS:
        if entity_id := registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_{key}"):
            registry.async_remove(entity_id)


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
    """Removed: end a charge it started, put the inverter's own limits back, and delete its files."""
    stores: dict[str, Store[dict[str, Any]]] = {
        name: Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.{name}")
        for name in ("state", "history", "savings")
    }
    state = await stores["state"].async_load() or {}
    adapter = make_adapter(hass, {**DEFAULTS, **entry.data, **entry.options})
    if state.get("control_enabled") and state.get("charge"):
        adapter.before = dict(state.get("before_charge") or {})
        adapter.want(adapter.stop_writes())
    adapter.want([Write(entity_id, value) for entity_id, value in (state.get("originals") or {}).items()])
    await adapter.async_apply(int(dt_util.utcnow().timestamp() * 1000))
    for store in stores.values():
        await store.async_remove()
