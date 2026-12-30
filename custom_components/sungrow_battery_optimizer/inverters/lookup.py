"""Finds an integration's entities, whatever the user calls them."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from ..const import CONF_CAPACITY_KWH

POWER_UNITS = ("W", "kW")
ENERGY_UNITS = ("kWh", "Wh")


def by_key(hass: HomeAssistant, platform: str, *, by_device: bool) -> dict[str, dict[str, str]]:
    """{device or config entry: {"domain.translation_key": entity ID}} for one integration."""
    out: dict[str, dict[str, str]] = {}
    for e in er.async_get(hass).entities.values():
        owner = e.device_id if by_device else e.config_entry_id
        if e.platform == platform and e.disabled_by is None and owner and e.translation_key:
            out.setdefault(owner, {})[f"{e.domain}.{e.translation_key}"] = e.entity_id
    return out


def number_of(hass: HomeAssistant, entity_id: str | None) -> float | None:
    """The number an entity shows now."""
    state = hass.states.get(entity_id) if entity_id else None
    try:
        return float(state.state) if state else None
    except ValueError:
        return None


def capacity_of(hass: HomeAssistant, entity_id: str) -> dict[str, float]:
    """The capacity a sensor shows now. Empty while it is unavailable, or not believable."""
    state = hass.states.get(entity_id)
    if state is None or (value := number_of(hass, entity_id)) is None:
        return {}
    kwh = value / (1000 if state.attributes.get("unit_of_measurement") == "Wh" else 1)
    return {CONF_CAPACITY_KWH: round(kwh, 1)} if 0.5 <= kwh <= 1000 else {}


def filled(found: Mapping[str, Any]) -> dict[str, Any]:
    """What was found, without the gaps."""
    return {k: v for k, v in found.items() if v}
