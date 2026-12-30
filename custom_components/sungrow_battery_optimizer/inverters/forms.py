"""Fields of the setup pages, and what their checks look up."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import selector as sel
import voluptuous as vol

from ..const import DEFAULTS


def entity_field(
    domain: str | list[str] = "sensor", multiple: bool = False, device_class: str | None = None
) -> sel.EntitySelector:
    cfg = sel.EntitySelectorConfig(domain=domain, multiple=multiple)
    if device_class:
        cfg = sel.EntitySelectorConfig(domain=domain, multiple=multiple, device_class=device_class)
    return sel.EntitySelector(cfg)


def required(key: str, cur: Mapping[str, Any]) -> vol.Required:
    default = cur.get(key, DEFAULTS.get(key))
    return vol.Required(key, default=default) if default is not None else vol.Required(key)


def optional(key: str, cur: Mapping[str, Any]) -> vol.Optional:
    value = cur.get(key)
    return (
        vol.Optional(key, description={"suggested_value": value}) if value not in (None, "", []) else vol.Optional(key)
    )


def domain_of(entity_id: str) -> str:
    return entity_id.split(".", 1)[0]


def options_of(hass: HomeAssistant, entity_id: str) -> list[str] | None:
    state = hass.states.get(entity_id)
    options = state.attributes.get("options") if state else None
    return [str(o) for o in options] if isinstance(options, list) else None


def unit_of(hass: HomeAssistant, entity_id: str | None) -> str | None:
    state = hass.states.get(entity_id) if entity_id else None
    return state.attributes.get("unit_of_measurement") if state else None
