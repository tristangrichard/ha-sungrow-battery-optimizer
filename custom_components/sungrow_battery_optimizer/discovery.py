"""Finds entities to fill in the setup form with.

Everything found is only a suggestion the user sees before saving. Where several entities fit and
nothing tells them apart, the field stays empty: a wrong guess is worse than none.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import timedelta
import re
from typing import Any

from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .const import (
    CONF_BUY_PRICE_ENTITIES,
    CONF_HOUSE_LOAD_ENTITY,
    CONF_SELL_PRICE_ENTITIES,
    CONF_SOLAR_FORECAST_ENTITIES,
    CONF_SOLAR_POWER_ENTITY,
    DOMAIN,
)
from .inverters import adapter_class
from .inverters.lookup import POWER_UNITS, by_key, filled
from .sources import parse_prices, parse_solar

HOUR_MS = 3600 * 1000

# Power sensors of other integrations, by the end of their name.
_PLACE = "(house|home|household|building)"
HOUSE_LOAD_NAME = re.compile(
    rf"(^|_)(load_power|{_PLACE}_(load|consumption|power|usage)(_power)?|(load|consumption)_{_PLACE})$"
)
SOLAR_POWER_NAME = re.compile(r"(^|_)((pv|solar)_(power|production)|total_dc_power)$")

# Strømligning's price for the house with everything in it. Tomorrow's prices come in an entity of
# their own, which is empty until the afternoon, so its prices can't be what it's found by.
STROMLIGNING = "stromligning"
STROMLIGNING_BUY = ("sensor.current_price_vat", "binary_sensor.tomorrow_available_vat")
STROMLIGNING_SELL = ("sensor.production_price_vat",)

SELL_NAME = re.compile(r"production|produktion|sell|(^|_)sale|export|feed_?in|injection|surplus")
# Prices without tax, tariffs or VAT: only used when there's nothing else.
PARTIAL_PRICE_NAME = re.compile(r"ex_vat|excl|spot")
# Parts of a price, or prices that aren't known yet.
NOT_A_PRICE_NAME = re.compile(r"tariff|tax|distribution|surcharge|(^|_)fee(_|$)|forecast")

# "Price with tariffs" is a whole price.
WHOLE_PRICE_NAME = re.compile(r"(^|_)(with|inc|incl|including|plus|and|total|all_in)(_|$)")


@dataclass(frozen=True)
class _Found:
    """A state and what the registry knows about it."""

    state: State
    entry: er.RegistryEntry | None

    @property
    def entity_id(self) -> str:
        return self.state.entity_id

    @property
    def platform(self) -> str | None:
        return self.entry.platform if self.entry else None

    @property
    def source(self) -> str:
        """What it belongs to: the config entry, else the entity itself."""
        return (self.entry.config_entry_id if self.entry else None) or self.entity_id

    @property
    def names(self) -> tuple[str, ...]:
        """The entity's name, and the integration's own word for it, which a rename leaves alone."""
        own = self.entry.translation_key if self.entry else None
        return tuple(n for n in (own, self.entity_id.split(".", 1)[1]) if n)

    def named(self, pattern: re.Pattern[str]) -> bool:
        return any(pattern.search(n) for n in self.names)


def _all(hass: HomeAssistant, domains: Iterable[str]) -> list[_Found]:
    registry = er.async_get(hass)
    found = [_Found(s, registry.async_get(s.entity_id)) for s in hass.states.async_all(list(domains))]
    return [f for f in found if f.platform != DOMAIN]


def _power_sensor(hass: HomeAssistant, name: re.Pattern[str]) -> str | None:
    """The only power sensor with such a name."""
    found = [
        f.entity_id
        for f in _all(hass, ["sensor"])
        if f.state.attributes.get("device_class") == "power"
        and f.state.attributes.get("unit_of_measurement") in POWER_UNITS
        and f.named(name)
    ]
    return found[0] if len(found) == 1 else None


def _solar_forecast(hass: HomeAssistant, now: int, until: int) -> list[str]:
    """One forecast's entities for today and tomorrow, a forecast with p10 before one without."""
    sources: dict[str, list[tuple[_Found, set[int], bool]]] = {}
    for f in _all(hass, ["sensor"]):
        attrs = f.state.attributes
        # Weather in the same shape (Helios has cloud cover, temperature ...) isn't solar power.
        if isinstance(items := attrs.get("forecast"), list) and not (
            items and isinstance(items[0], Mapping) and "watts" in items[0]
        ):
            continue
        quarters, kind = parse_solar(attrs)
        ahead = {t for t in quarters if now - HOUR_MS < t < until}
        if ahead:
            sources.setdefault(f.source, []).append((f, ahead, kind == "p10"))
    if with_p10 := {k: v for k, v in sources.items() if any(p10 for *_, p10 in v)}:
        sources = with_p10
    if len(sources) != 1:
        return []  # several roofs or forecasts: they aren't added up, so the user picks
    covered: set[int] = set()
    out = []
    for f, ahead, _ in sorted(next(iter(sources.values())), key=lambda x: (min(x[1]), -len(x[1]), x[0].entity_id)):
        if ahead - covered:
            covered |= ahead
            out.append(f.entity_id)
    return out


def _stromligning(hass: HomeAssistant) -> tuple[list[str], list[str]]:
    """Strømligning's buy and sell price entities."""
    entries = [e for e in by_key(hass, STROMLIGNING, by_device=False).values() if STROMLIGNING_BUY[0] in e]
    if len(entries) != 1:
        return [], []
    buy, sell = ([entries[0][k] for k in keys if k in entries[0]] for keys in (STROMLIGNING_BUY, STROMLIGNING_SELL))
    return buy, sell


def _pick_price(candidates: list[tuple[_Found, dict[int, float]]]) -> list[str]:
    """The entity to use, if they all say the same. Then the one that knows most prices."""
    if not candidates:
        return []
    candidates = sorted(candidates, key=lambda c: (-len(c[1]), c[0].platform in (None, "template"), c[0].entity_id))
    best, prices = candidates[0]
    for _, other in candidates[1:]:
        if any(abs(prices[t] - v) > 1e-6 for t, v in other.items() if t in prices) or not prices.keys() & other.keys():
            return []
    return [best.entity_id]


def _prices(hass: HomeAssistant, now: int) -> tuple[list[str], list[str]]:
    """Buy and sell price entities."""
    buy, sell = _stromligning(hass)
    if buy:
        return buy, sell
    groups: dict[str, list[tuple[_Found, dict[int, float]]]] = {"buy": [], "partial": [], "sell": []}
    for f in _all(hass, ["sensor", "binary_sensor"]):
        if "/kwh" not in str(f.state.attributes.get("unit_of_measurement")).lower():
            continue
        if f.named(NOT_A_PRICE_NAME) and not f.named(WHOLE_PRICE_NAME):
            continue
        prices = parse_prices(f.state.attributes)
        if not any(t <= now < t + HOUR_MS for t in prices):
            continue
        kind = "sell" if f.named(SELL_NAME) else "partial" if f.named(PARTIAL_PRICE_NAME) else "buy"
        groups[kind].append((f, prices))
    return _pick_price(groups["buy"] or groups["partial"]), _pick_price(groups["sell"])


def find_sources(hass: HomeAssistant, adapter: str) -> dict[str, Any]:
    """Prices, solar forecast, house load and solar power. The car's charger is left to the user."""
    now = int(dt_util.utcnow().timestamp() * 1000)
    day_after_tomorrow = int(dt_util.start_of_local_day(dt_util.now() + timedelta(days=2)).timestamp() * 1000)
    buy, sell = _prices(hass, now)
    load, solar = adapter_class(adapter).find_power(hass)
    return filled(
        {
            CONF_BUY_PRICE_ENTITIES: buy,
            CONF_SELL_PRICE_ENTITIES: sell,
            CONF_SOLAR_FORECAST_ENTITIES: _solar_forecast(hass, now, day_after_tomorrow),
            CONF_HOUSE_LOAD_ENTITY: load or _power_sensor(hass, HOUSE_LOAD_NAME),
            CONF_SOLAR_POWER_ENTITY: solar or _power_sensor(hass, SOLAR_POWER_NAME),
        }
    )


def find_battery(hass: HomeAssistant, adapter: str) -> dict[str, Any]:
    """The inverter's battery sensors, and how to read them."""
    return adapter_class(adapter).find_battery(hass)


def find_windows(hass: HomeAssistant, adapter: str) -> dict[str, Any]:
    """The inverter's discharge schedule."""
    return adapter_class(adapter).find_windows(hass)


def find_controls(hass: HomeAssistant, adapter: str) -> dict[str, Any]:
    """The entities that are written."""
    return adapter_class(adapter).find_controls(hass)
