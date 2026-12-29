"""Inverter adapters: turn "charge at N W", "stop charging" and "discharge at most N W" into
service calls on the inverter integration's entities.

Every write goes through an ``EnsureWriter``: a changed value is sent, re-sent until the entity
reads it back, and never re-sent once confirmed.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import logging
import math
from typing import Any

from homeassistant.core import HomeAssistant

from .const import (
    ADAPTER_SUNGROW,
    CONF_ADAPTER,
    CONF_CHARGE_ENTITY,
    CONF_CHARGE_OPTION,
    CONF_CHARGE_POWER_ENTITY,
    CONF_EMS_MODE_ENTITY,
    CONF_EXPORT_LIMIT_ENTITY,
    CONF_EXPORT_SWITCH_ENTITY,
    CONF_FORCED_CMD_ENTITY,
    CONF_FORCED_POWER_ENTITY,
    CONF_IDLE_OPTION,
    CONF_MAX_DISCHARGE_ENTITY,
    CONF_MAX_SOC_ENTITY,
    SUNGROW_CMD_CHARGE,
    SUNGROW_CMD_STOP,
    SUNGROW_DEFAULTS,
    SUNGROW_EMS_FORCED,
    SUNGROW_EMS_SELF,
    SUNGROW_OPTION_KEYS,
)
from .executor import EnsureWriter

_LOGGER = logging.getLogger(__name__)


@dataclass
class Write:
    """One wanted entity value."""

    entity_id: str
    value: Any


def _same(have: Any, want: Any) -> bool:
    if isinstance(want, (int, float)) and not isinstance(want, bool):
        try:
            # Registers often hold steps of 10 W, rounded down.
            return abs(float(have) - want) < 10
        except (TypeError, ValueError):
            return False
    return str(have) == str(want)


def _same_percent(have: Any, want: Any) -> bool:
    try:
        return abs(float(have) - want) < 0.5
    except (TypeError, ValueError):
        return False


class Adapter:
    """Base adapter."""

    def __init__(self, hass: HomeAssistant, conf: Mapping[str, Any]) -> None:
        """Set up from the config entry's options."""
        self.hass = hass
        self.conf = conf
        self.writer = EnsureWriter()
        self.wanted: list[Write] = []

    def resolve(self, w: Write) -> Write:
        """The write as the entity takes it (the Sungrow adapter has two sets of options)."""
        return w

    def charge_writes(self, power_w: int) -> list[Write]:
        """Writes that start (or retarget) a forced grid charge."""
        raise NotImplementedError

    def stop_writes(self) -> list[Write]:
        """Writes that end a forced grid charge and go back to self-consumption."""
        raise NotImplementedError

    def discharge_writes(self, max_w: int) -> list[Write]:
        """Writes that limit discharge."""
        ent = self.conf.get(CONF_MAX_DISCHARGE_ENTITY)
        return [Write(ent, max_w)] if ent else []

    def export_writes(self) -> list[Write]:
        """Writes that limit export to 0 W."""
        out = []
        if ent := self.conf.get(CONF_EXPORT_LIMIT_ENTITY):
            out.append(Write(ent, 0))
        if ent := self.conf.get(CONF_EXPORT_SWITCH_ENTITY):
            out.append(Write(ent, "on"))
        return out

    def max_soc_writes(self, percent: int) -> list[Write]:
        """Writes that set the highest battery level."""
        ent = self.conf.get(CONF_MAX_SOC_ENTITY)
        return [Write(ent, percent)] if ent else []

    def same(self, entity_id: str) -> Callable[[Any, Any], bool]:
        """How to tell whether an entity shows a value."""
        return _same_percent if entity_id == self.conf.get(CONF_MAX_SOC_ENTITY) else _same

    def read(self, entity_id: str) -> float | str | None:
        """What a limit entity holds now, as it is written back. None when it can't be read."""
        state = self.hass.states.get(entity_id)
        if state is None:
            return None
        if entity_id.split(".", 1)[0] in ("switch", "input_boolean"):
            return state.state if state.state in ("on", "off") else None
        try:
            value = float(state.state)
        except ValueError:
            return None
        if not math.isfinite(value):
            return None
        return int(value) if value.is_integer() else value

    def settled(self, entity_id: str) -> bool:
        """Nothing more will be sent to this entity."""
        return self.writer.settled(entity_id)

    def arrived(self, entity_id: str, value: Any) -> bool:
        """The entity was sent ``value`` and shows it."""
        have = self.read(entity_id)
        return (
            self.writer.wanted(entity_id) == value
            and self.writer.settled(entity_id)
            and have is not None
            and self.same(entity_id)(have, value)
        )

    @property
    def entities(self) -> list[str]:
        """Entities this adapter writes."""
        raise NotImplementedError

    def want(self, writes: list[Write]) -> None:
        """Replace what's wanted for these entities (others keep their wish)."""
        ids = {w.entity_id for w in writes}
        self.wanted = [w for w in self.wanted if w.entity_id not in ids] + writes

    def drop(self, entity_ids: list[str]) -> None:
        """Stop asserting values on these entities, and forget what was sent."""
        self.wanted = [w for w in self.wanted if w.entity_id not in entity_ids]
        for entity_id in entity_ids:
            self.writer.forget(entity_id)

    async def async_apply(self, now: int) -> list[str]:
        """Send what is wanted and not yet confirmed. Returns warnings."""
        warnings = []
        for wanted in list(self.wanted):
            w = self.resolve(wanted)
            state = self.hass.states.get(w.entity_id)
            have = state.state if state else None
            send, warning = self.writer.check(w.entity_id, w.value, have, now, self.same(w.entity_id))
            if warning:
                warnings.append(warning)
                _LOGGER.warning(warning)
            if send:
                await self._async_send(w)
        return warnings

    async def _async_send(self, w: Write) -> None:
        domain = w.entity_id.split(".", 1)[0]
        try:
            if domain in ("select", "input_select"):
                await self.hass.services.async_call(
                    domain, "select_option", {"entity_id": w.entity_id, "option": w.value}, blocking=True
                )
            elif domain in ("number", "input_number"):
                await self.hass.services.async_call(
                    domain, "set_value", {"entity_id": w.entity_id, "value": w.value}, blocking=True
                )
            elif domain in ("switch", "input_boolean"):
                service = "turn_on" if w.value == "on" else "turn_off"
                await self.hass.services.async_call(domain, service, {"entity_id": w.entity_id}, blocking=True)
            else:
                _LOGGER.error("Don't know how to write %s", w.entity_id)
        except Exception as err:
            _LOGGER.warning("Writing %s to %s failed: %s", w.value, w.entity_id, err)


class SungrowAdapter(Adapter):
    """Sungrow hybrid inverters through the Sungrow Modbus integration or its older YAML package.

    Charge: EMS mode "Forced mode", battery command "Forced charge", forced power in W.
    Stop: battery command "Stop (default)", EMS mode "Self-consumption mode (default)",
    forced power 0. Discharge limit: the battery max discharge power number.

    Those are the YAML package's options. The integration has "forced", "charge", "stop" and
    "self_consumption" instead; ``resolve`` sends whichever the dropdown offers.
    """

    def __init__(self, hass: HomeAssistant, conf: Mapping[str, Any]) -> None:
        """Set up from the config entry's options."""
        super().__init__(hass, conf)
        self._uses_keys: dict[str, bool] = {}

    def resolve(self, w: Write) -> Write:
        """The write with the option the dropdown offers.

        What it offered last is remembered, so a dropdown that is briefly gone doesn't look
        like a changed value, which would be sent over a manual change.
        """
        key = SUNGROW_OPTION_KEYS.get(w.value) if isinstance(w.value, str) else None
        if key is None:
            return w
        state = self.hass.states.get(w.entity_id)
        if state and (options := state.attributes.get("options")):
            self._uses_keys[w.entity_id] = w.value not in options and key in options
        return Write(w.entity_id, key) if self._uses_keys.get(w.entity_id) else w

    def _e(self, key: str) -> str:
        return self.conf.get(key) or SUNGROW_DEFAULTS[key]

    def charge_writes(self, power_w: int) -> list[Write]:
        """Forced charge at power_w."""
        return [
            Write(self._e(CONF_EMS_MODE_ENTITY), SUNGROW_EMS_FORCED),
            Write(self._e(CONF_FORCED_CMD_ENTITY), SUNGROW_CMD_CHARGE),
            Write(self._e(CONF_FORCED_POWER_ENTITY), power_w),
        ]

    def stop_writes(self) -> list[Write]:
        """Back to self-consumption."""
        return [
            Write(self._e(CONF_FORCED_CMD_ENTITY), SUNGROW_CMD_STOP),
            Write(self._e(CONF_EMS_MODE_ENTITY), SUNGROW_EMS_SELF),
            Write(self._e(CONF_FORCED_POWER_ENTITY), 0),
        ]

    def discharge_writes(self, max_w: int) -> list[Write]:
        """Battery max discharge power."""
        return [Write(self._e(CONF_MAX_DISCHARGE_ENTITY), max_w)]

    def export_writes(self) -> list[Write]:
        """Export power limit 0 W and its switch on."""
        return [
            Write(self._e(CONF_EXPORT_LIMIT_ENTITY), 0),
            Write(self._e(CONF_EXPORT_SWITCH_ENTITY), "on"),
        ]

    @property
    def entities(self) -> list[str]:
        """Entities written."""
        max_soc = self.conf.get(CONF_MAX_SOC_ENTITY)
        return [*(self._e(k) for k in SUNGROW_DEFAULTS), *([max_soc] if max_soc else [])]


class GenericAdapter(Adapter):
    """Any inverter with a "forced charge" switch or select, a charge power number and a max
    discharge power number."""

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


def make_adapter(hass: HomeAssistant, conf: Mapping[str, Any]) -> Adapter:
    """The adapter the options ask for."""
    if conf.get(CONF_ADAPTER, ADAPTER_SUNGROW) == ADAPTER_SUNGROW:
        return SungrowAdapter(hass, conf)
    return GenericAdapter(hass, conf)
