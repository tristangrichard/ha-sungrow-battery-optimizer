"""What every inverter has to be able to do. Knows nothing of any maker."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import logging
import math
from typing import Any, ClassVar

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from ..const import CONF_EXPORT_LIMIT_ENTITY, CONF_EXPORT_SWITCH_ENTITY, CONF_MAX_DISCHARGE_ENTITY, CONF_MAX_SOC_ENTITY
from ..executor import EnsureWriter

_LOGGER = logging.getLogger(__name__)

EVENTS_KEPT = 300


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


def same_within(tolerance: float) -> Callable[[Any, Any], bool]:
    def same(have: Any, want: Any) -> bool:
        try:
            return abs(float(have) - want) < tolerance
        except (TypeError, ValueError):
            return False

    return same


class Adapter:
    """One maker's inverters. A maker is one subclass, in a file of its own.

    The planner and the coordinator only say what the battery should do, in W and %: charge from
    the grid at a power, stop, discharge at most a power, limit export, hold a highest level.
    The methods below turn that into what this maker's integration takes. The class methods are
    what setup needs to know: which entities to ask for, how to check them and where to find them.
    """

    key: ClassVar[str]  # what the config entry holds. Never change it: saved setups have it.
    entity_keys: ClassVar[tuple[str, ...]] = ()  # the settings that hold an entity, which must exist

    # ---- setup

    @classmethod
    def fields(cls, cur: Mapping[str, Any]) -> dict[Any, Any]:
        """The setup page with the inverter's entities."""
        raise NotImplementedError

    @classmethod
    def check(cls, hass: HomeAssistant, data: Mapping[str, Any]) -> dict[str, str]:
        """What is wrong with that page, once its entities exist: {field: error}."""
        return {}

    @classmethod
    def find_controls(cls, hass: HomeAssistant) -> dict[str, Any]:
        """The entities to fill that page in with."""
        return {}

    @classmethod
    def find_battery(cls, hass: HomeAssistant) -> dict[str, Any]:
        """The battery's sensors, and how to read them."""
        return {}

    @classmethod
    def find_power(cls, hass: HomeAssistant) -> tuple[str | None, str | None]:
        """The inverter's house load and solar power sensors."""
        return None, None

    @classmethod
    def find_windows(cls, hass: HomeAssistant) -> dict[str, Any]:
        """The inverter's discharge schedule."""
        return {}

    # ---- control

    def __init__(self, hass: HomeAssistant, conf: Mapping[str, Any]) -> None:
        """Set up from the config entry's options."""
        self.hass = hass
        self.conf = conf
        self.writer = EnsureWriter()
        self.events: deque[dict[str, Any]] = deque(maxlen=EVENTS_KEPT)  # what was sent, for the diagnostics
        self.wanted: list[Write] = []
        self.before: dict[str, Any] = {}  # what the charge's entities held before it
        self.charge_end: int | None = None  # when the running charge should end, for inverters that take a time

    def remember(self) -> bool:
        """Before a charge: keep in ``before`` what ``stop_writes`` puts back. True when that is new."""
        return False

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
            waiting = not self.writer.settled(w.entity_id)
            send, warning = self.writer.check(w.entity_id, w.value, have, now, self.same(w.entity_id))
            if warning:
                warnings.append(warning)
                _LOGGER.warning(warning)
                self._note(entity_id=w.entity_id, gave_up_on=str(w.value), reads=have)
            elif waiting and not send and self.writer.settled(w.entity_id):
                _LOGGER.debug("%s took %s (reads %s)", w.entity_id, w.value, have)
                self._note(entity_id=w.entity_id, took=str(w.value), reads=have)
            if send:
                _LOGGER.debug("%s reads %s, should be %s", w.entity_id, have, w.value)
                await self._async_send(w)
        return warnings

    async def _async_send(self, w: Write) -> None:
        domain = w.entity_id.split(".", 1)[0]
        data: dict[str, Any] = {"entity_id": w.entity_id}
        if domain in ("select", "input_select"):
            service = "select_option"
            data["option"] = w.value
        elif domain in ("number", "input_number"):
            service = "set_value"
            data["value"] = w.value
        elif domain in ("switch", "input_boolean"):
            service = "turn_on" if w.value == "on" else "turn_off"
        else:
            _LOGGER.error("Don't know how to write %s", w.entity_id)
            return
        await self._async_call(domain, service, data, f"Writing {w.value} to {w.entity_id}")

    async def _async_call(self, domain: str, service: str, data: dict[str, Any], what: str) -> None:
        """Call an action, and keep what was sent and how it went."""
        _LOGGER.debug("Calling %s.%s %s", domain, service, data)
        error = None
        # The action gets a copy, so what is kept is what was sent.
        try:
            await self.hass.services.async_call(domain, service, dict(data), blocking=True)
        except Exception as err:
            error = f"{type(err).__name__}: {err}"
            _LOGGER.warning("%s failed: %s", what, err)
        self._note(action=f"{domain}.{service}", data=data, error=error)

    def _note(self, **event: Any) -> None:
        """Keep an event for the diagnostics."""
        self.events.append({"time": dt_util.utcnow().isoformat(), **event})
