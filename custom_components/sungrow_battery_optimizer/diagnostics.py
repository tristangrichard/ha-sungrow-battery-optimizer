"""The file to download from the integration's page and attach to an issue."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, is_dataclass
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .coordinator import PlannerCoordinator

# What tells how an entity can be used. Names and everything else are left out.
SHOWN_ATTRIBUTES = ("unit_of_measurement", "device_class", "min", "max", "step", "options")


def _plain(value: Any) -> Any:
    return asdict(value) if is_dataclass(value) and not isinstance(value, type) else value


def _entities(hass: HomeAssistant, conf: Iterable[Any]) -> dict[str, Any]:
    """The chosen entities as they are now. None for one that doesn't exist."""
    out: dict[str, Any] = {}
    for value in conf:
        for entity_id in value if isinstance(value, list) else [value]:
            if not isinstance(entity_id, str) or "." not in entity_id:
                continue
            state = hass.states.get(entity_id)
            out[entity_id] = state and {
                "state": state.state,
                "last_updated": state.last_updated.isoformat(),
                **{k: state.attributes[k] for k in SHOWN_ATTRIBUTES if k in state.attributes},
            }
    return out


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    """Settings, the entities as they are now, the plan, and what was sent to the inverter."""
    out: dict[str, Any] = {
        "entry_version": f"{entry.version}.{entry.minor_version}",
        "options": {**entry.data, **entry.options},
    }
    coordinator: PlannerCoordinator | None = getattr(entry, "runtime_data", None)
    if coordinator is None:
        return out
    s = coordinator.snapshot
    return {
        **out,
        "adapter": type(coordinator.adapter).__name__,
        "entities": _entities(hass, coordinator.conf.values()),
        "switches": {
            "enabled": s.enabled,
            "control": s.control_enabled,
            "grid_charging": s.grid_charging_allowed,
            "gentle_charging": s.gentle_charging,
            "export_limiting": s.export_limit_allowed,
        },
        "level": s.level,
        "last_error": s.last_error,
        "warnings": s.warnings,
        "solar_source": s.solar_source,
        "learned_quarters": s.learned_quarters,
        "charge": _plain(coordinator.charge),
        "charge_w": coordinator.charge_w,
        "decision": _plain(s.decision),
        "export_limited": s.export_reason if s.export_limited else False,
        "before_charge": dict(coordinator.adapter.before),
        "limits_to_put_back": dict(coordinator.originals),
        "wanted": [{"entity_id": w.entity_id, "value": str(w.value)} for w in coordinator.adapter.wanted],
        "sent": list(coordinator.adapter.events),
        "decisions_today": s.decisions,
        "plan": _plain(s.plan),
    }
