"""Any other inverter: the user picks the entities."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import selector as sel

from ..const import (
    ADAPTER_GENERIC,
    CONF_CHARGE_ENTITY,
    CONF_CHARGE_OPTION,
    CONF_CHARGE_POWER_ENTITY,
    CONF_EXPORT_LIMIT_ENTITY,
    CONF_EXPORT_SWITCH_ENTITY,
    CONF_IDLE_OPTION,
    CONF_MAX_DISCHARGE_ENTITY,
    CONF_MAX_SOC_ENTITY,
)
from .base import Adapter, Write
from .forms import domain_of, entity_field, optional, options_of, required


def check_option_pair(
    hass: HomeAssistant, entity_id: str | None, on: str | None, off: str | None, on_key: str, needed: str
) -> dict[str, str]:
    """A select's two options: both given, different, and offered by the select."""
    if not entity_id or domain_of(entity_id) not in ("select", "input_select"):
        return {}
    if not (on and off):
        return {on_key: needed}
    if on == off:
        return {on_key: "options_same"}
    if (offered := options_of(hass, entity_id)) is not None and (on not in offered or off not in offered):
        return {on_key: "option_unknown"}
    return {}


class GenericAdapter(Adapter):
    """Any inverter with a "forced charge" switch or select, a charge power number and a max
    discharge power number."""

    key = ADAPTER_GENERIC
    entity_keys = (
        CONF_CHARGE_ENTITY,
        CONF_CHARGE_POWER_ENTITY,
        CONF_MAX_DISCHARGE_ENTITY,
        CONF_EXPORT_LIMIT_ENTITY,
        CONF_EXPORT_SWITCH_ENTITY,
        CONF_MAX_SOC_ENTITY,
    )

    @classmethod
    def fields(cls, cur: Mapping[str, Any]) -> dict[Any, Any]:
        """The entities to write, all picked by the user."""
        return {
            required(CONF_CHARGE_ENTITY, cur): entity_field(["switch", "input_boolean", "select", "input_select"]),
            optional(CONF_CHARGE_OPTION, cur): sel.TextSelector(),
            optional(CONF_IDLE_OPTION, cur): sel.TextSelector(),
            optional(CONF_CHARGE_POWER_ENTITY, cur): entity_field(["number", "input_number"]),
            required(CONF_MAX_DISCHARGE_ENTITY, cur): entity_field(["number", "input_number"]),
            optional(CONF_EXPORT_LIMIT_ENTITY, cur): entity_field(["number", "input_number"]),
            optional(CONF_EXPORT_SWITCH_ENTITY, cur): entity_field(["switch", "input_boolean"]),
            optional(CONF_MAX_SOC_ENTITY, cur): entity_field(["number", "input_number"]),
        }

    @classmethod
    def check(cls, hass: HomeAssistant, data: Mapping[str, Any]) -> dict[str, str]:
        """A select needs its two options."""
        return check_option_pair(
            hass,
            data.get(CONF_CHARGE_ENTITY),
            data.get(CONF_CHARGE_OPTION),
            data.get(CONF_IDLE_OPTION),
            CONF_CHARGE_OPTION,
            "options_needed",
        )

    def _charge(self, on: bool) -> Write | None:
        ent = self.conf.get(CONF_CHARGE_ENTITY)
        if not ent:
            return None
        if ent.split(".", 1)[0] in ("select", "input_select"):
            return Write(ent, self.conf.get(CONF_CHARGE_OPTION) if on else self.conf.get(CONF_IDLE_OPTION))
        return Write(ent, "on" if on else "off")

    def charge_writes(self, power_w: int) -> list[Write]:
        """Charge power, then the forced charge switch."""
        out = []
        if ent := self.conf.get(CONF_CHARGE_POWER_ENTITY):
            out.append(Write(ent, power_w))
        if w := self._charge(True):
            out.append(w)
        return out

    def stop_writes(self) -> list[Write]:
        """Forced charge off."""
        w = self._charge(False)
        return [w] if w else []

    @property
    def entities(self) -> list[str]:
        """Entities written."""
        return [
            e
            for e in (
                self.conf.get(k)
                for k in (
                    CONF_CHARGE_ENTITY,
                    CONF_CHARGE_POWER_ENTITY,
                    CONF_MAX_DISCHARGE_ENTITY,
                    CONF_EXPORT_LIMIT_ENTITY,
                    CONF_EXPORT_SWITCH_ENTITY,
                    CONF_MAX_SOC_ENTITY,
                )
            )
            if e
        ]
