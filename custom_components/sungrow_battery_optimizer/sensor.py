"""Sensors: current action, target level, next charge window, plan, savings, discharge limit."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, UnitOfPower
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from . import PlannerConfigEntry
from .const import CONF_NO_DISCHARGE_FROM
from .coordinator import PlannerCoordinator, Snapshot
from .entity import PlannerEntity
from .executor import next_window, plan_is_fresh
from .optimizer import QUARTER_MS, js_round, summarise_steps

ACTIONS = ["self", "charge", "hold", "limit", "export", "sell"]


def _iso(ms: int | None) -> str | None:
    return dt_util.utc_from_timestamp(ms / 1000).isoformat() if ms is not None else None


def _dt(ms: int | None) -> datetime | None:
    return dt_util.utc_from_timestamp(ms / 1000) if ms is not None else None


def _now_ms() -> int:
    return int(dt_util.utcnow().timestamp() * 1000)


def _action(c: PlannerCoordinator, s: Snapshot) -> str | None:
    return c.current_label(_now_ms())


def _action_attrs(c: PlannerCoordinator, s: Snapshot) -> dict[str, Any]:
    d = s.decision
    plan = s.plan
    return {
        "power_kw": plan.first.power_kw if plan else None,
        "max_discharge_w": d.max_discharge_w if d else None,
        "charging": bool(d and d.charge),
        "reason": d.reason if d else None,
        "enabled": s.enabled,
        "control_enabled": s.control_enabled,
        "export_limited": s.export_limited,
        "export_reason": s.export_reason,
        "battery_level": round(s.level, 1) if s.level is not None else None,
        "last_error": s.last_error,
        "warnings": s.warnings or None,
    }


def _target(c: PlannerCoordinator, s: Snapshot) -> int | None:
    d = s.decision
    if d and d.charge:
        return d.charge.target_level
    w = next_window(s.plan, _now_ms())
    return w.target_level if w else None


def _target_attrs(c: PlannerCoordinator, s: Snapshot) -> dict[str, Any]:
    plan = s.plan
    if not plan:
        return {}
    return {"planned_level_end_of_quarter": js_round(plan.level_pct(plan.first.soc_end_kwh), 1)}


def _next_start(c: PlannerCoordinator, s: Snapshot) -> datetime | None:
    w = next_window(s.plan, _now_ms())
    return _dt(w.start) if w else None


def _next_attrs(c: PlannerCoordinator, s: Snapshot) -> dict[str, Any]:
    now = _now_ms()
    w = next_window(s.plan, now)
    windows = [x for x in (s.plan.charges if s.plan and plan_is_fresh(s.plan, now) else []) if now < x.end]
    return {
        "end": _iso(w.end) if w else None,
        "target_level": w.target_level if w else None,
        "power_w": w.power_w if w else None,
        "max_price": w.max_price if w else None,
        "windows": [
            {"start": _iso(x.start), "end": _iso(x.end), "target_level": x.target_level, "power_w": x.power_w}
            for x in windows
        ],
    }


def _planned_at(c: PlannerCoordinator, s: Snapshot) -> datetime | None:
    return _dt(s.plan.planned_at) if s.plan else None


def _plan_attrs(c: PlannerCoordinator, s: Snapshot) -> dict[str, Any]:
    plan = s.plan
    if not plan:
        return {"last_error": s.last_error}
    return {
        "plan_start": _iso(plan.t),
        "plan_end": _iso(plan.quarters[-1].start + QUARTER_MS),
        "capacity_kwh": plan.battery.capacity_kwh,
        "reserve_kwh": round(plan.battery.min_soc_kwh, 2),
        "terminal_value_per_kwh": plan.result.terminal_value_per_kwh,
        "solar_source": s.solar_source,
        "learned_quarters": s.learned_quarters,
        "inverter_draw_w": round(c.inverter_draw.known_w),
        "no_discharge_source": (
            "inverter" if c.discharge_schedule else "options" if c.conf.get(CONF_NO_DISCHARGE_FROM) else None
        ),
        "guardrails": [{"time": _iso(g.time), "soc_kwh": g.soc_kwh} for g in plan.guardrails],
        "segments": [
            {
                "start": _iso(g.start),
                "end": _iso(g.end),
                "action": g.action,
                "level_end": js_round(plan.level_pct(g.steps[-1].soc_end_kwh), 1),
                "grid_charge_kwh": js_round(sum(x.grid_charge_kwh for x in g.steps), 2),
            }
            for g in summarise_steps(plan.result.steps)
        ],
        "steps": [
            {
                "start": _iso(x.start),
                "action": x.action,
                "power_kw": x.power_kw,
                "buy": x.buy,
                "sell": x.sell,
                "soc_end_kwh": x.soc_end_kwh,
                "pv_kwh": round(x.pv_kwh, 3),
                "load_kwh": round(x.load_kwh, 3),
            }
            for x in plan.result.steps
        ],
        "last_error": s.last_error,
    }


def _savings(c: PlannerCoordinator, s: Snapshot) -> float | None:
    return s.plan.savings if s.plan else None


def _savings_attrs(c: PlannerCoordinator, s: Snapshot) -> dict[str, Any]:
    plan = s.plan
    if not plan:
        return {}
    return {
        "plan_cost": plan.result.total_cost,
        "plan_net_cost": plan.result.net_cost,
        "self_consumption_cost": plan.self_consumption_cost,
        "self_consumption_net_cost": plan.self_consumption_net_cost,
        "hours": len(plan.quarters) / 4,
    }


def _total_saved_attrs(c: PlannerCoordinator, s: Snapshot) -> dict[str, Any]:
    x = c.savings
    known = x.delivered_kwh > 0
    return {
        "delivered_kwh": round(x.delivered_kwh, 2),
        "average_price_avoided": round(x.avoided / x.delivered_kwh, 3) if known else None,
        "average_cost": round(x.cost / x.delivered_kwh, 3) if known else None,
        "stored_cost_per_kwh": round(x.cost_per_kwh, 3) if x.cost_per_kwh is not None else None,
        "uncounted_stored_kwh": round(x.unknown_kwh, 2),
        "wear_cost": round(x.wear, 2),
        "since": _iso(x.since),
    }


def _period_start(c: PlannerCoordinator, **first: int) -> datetime | None:
    """Local midnight of the ledger's day, or of the first day of its month or year."""
    if not c.savings.day:
        return None
    return dt_util.start_of_local_day(date.fromisoformat(c.savings.day).replace(**first))


def _decision_count(c: PlannerCoordinator, s: Snapshot) -> int:
    return len(s.decisions)


def _decision_attrs(c: PlannerCoordinator, s: Snapshot) -> dict[str, Any]:
    now = _now_ms()
    planned = []
    if s.enabled and s.plan and plan_is_fresh(s.plan, now):
        for g in summarise_steps(s.plan.result.steps):
            if g.end <= now:
                continue
            planned.append(
                {
                    "start": _iso(g.start),
                    "end": _iso(g.end),
                    "action": g.action,
                    "level_to": js_round(s.plan.level_pct(g.steps[-1].soc_end_kwh), 1),
                }
            )
    return {
        "past": [
            {**e, "start": _iso(e["start"]), "end": _iso(e["end"]) if e.get("end") else None} for e in s.decisions
        ],
        "planned": planned[:24],
    }


def _limit(c: PlannerCoordinator, s: Snapshot) -> int | None:
    return s.decision.max_discharge_w if s.decision else None


@dataclass(frozen=True, kw_only=True)
class PlannerSensorDescription(SensorEntityDescription):
    """A sensor and how to read it."""

    value: Callable[[PlannerCoordinator, Snapshot], Any]
    attrs: Callable[[PlannerCoordinator, Snapshot], dict[str, Any]] | None = None
    last_reset: Callable[[PlannerCoordinator], datetime | None] | None = None


SENSORS = (
    PlannerSensorDescription(
        key="current_action",
        device_class=SensorDeviceClass.ENUM,
        options=ACTIONS,
        value=_action,
        attrs=_action_attrs,
    ),
    PlannerSensorDescription(
        key="target_level",
        native_unit_of_measurement=PERCENTAGE,
        value=_target,
        attrs=_target_attrs,
    ),
    PlannerSensorDescription(
        key="next_charge_window",
        device_class=SensorDeviceClass.TIMESTAMP,
        value=_next_start,
        attrs=_next_attrs,
    ),
    PlannerSensorDescription(
        key="plan",
        device_class=SensorDeviceClass.TIMESTAMP,
        value=_planned_at,
        attrs=_plan_attrs,
    ),
    PlannerSensorDescription(
        key="estimated_savings",
        device_class=SensorDeviceClass.MONETARY,
        value=_savings,
        attrs=_savings_attrs,
        suggested_display_precision=2,
    ),
    PlannerSensorDescription(
        key="decisions",
        value=_decision_count,
        attrs=_decision_attrs,
    ),
    PlannerSensorDescription(
        key="discharge_limit",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        value=_limit,
    ),
)


# Only with a battery power sensor. They can fall: energy used for less than it cost is a loss.
SAVINGS_SENSORS = (
    PlannerSensorDescription(
        key="total_saved",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        value=lambda c, s: round(c.savings.total, 2),
        attrs=_total_saved_attrs,
        suggested_display_precision=2,
    ),
    PlannerSensorDescription(
        key="saved_today",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        value=lambda c, s: round(c.savings.today, 2),
        last_reset=_period_start,
        suggested_display_precision=2,
    ),
    PlannerSensorDescription(
        key="saved_this_month",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        value=lambda c, s: round(c.savings.month, 2),
        last_reset=lambda c: _period_start(c, day=1),
        suggested_display_precision=2,
    ),
    PlannerSensorDescription(
        key="saved_this_year",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        value=lambda c, s: round(c.savings.year, 2),
        last_reset=lambda c: _period_start(c, month=1, day=1),
        suggested_display_precision=2,
    ),
)


class PlanSensor(PlannerEntity, RestoreEntity, SensorEntity):
    """The plan in a shape that is easy to use in dashboard cards."""

    _unrecorded_attributes = frozenset({"windows", "lines", "past", "log"})

    def __init__(self, coordinator: PlannerCoordinator, key: str, icon: str) -> None:
        """Set up."""
        super().__init__(coordinator, key)
        self._attr_icon = icon
        self._key = key

    async def async_added_to_hass(self) -> None:
        """Hand the summary's saved log of today back to the coordinator."""
        await super().async_added_to_hass()
        if self._key == "plan_summary" and (last := await self.async_get_last_state()):
            self.coordinator.restore_summary_log(last.attributes.get("log"))

    def _data(self) -> tuple[str, dict[str, Any]] | None:
        s = self.coordinator.snapshot
        return s.grid_plan if self._key == "grid_charge_plan" else s.summary

    @property
    def native_value(self) -> str | None:
        """State."""
        data = self._data()
        return data[0] if data else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Attributes."""
        data = self._data()
        return data[1] if data else None


async def async_setup_entry(
    hass: HomeAssistant, entry: PlannerConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the sensors."""
    c = entry.runtime_data
    async_add_entities(
        [
            *(PlannerSensor(c, d) for d in (*SENSORS, *(SAVINGS_SENSORS if c.tracks_savings else ()))),
            PlanSensor(c, "grid_charge_plan", "mdi:battery-clock"),
            PlanSensor(c, "plan_summary", "mdi:message-text-clock"),
        ]
    )


class PlannerSensor(PlannerEntity, SensorEntity):
    """A planner sensor."""

    entity_description: PlannerSensorDescription
    # Kept out of the recorder: the plan's steps run to about 15 KB.
    _unrecorded_attributes = frozenset(
        {"steps", "segments", "guardrails", "windows", "warnings", "last_error", "past", "planned"}
    )

    def __init__(self, coordinator: PlannerCoordinator, description: PlannerSensorDescription) -> None:
        """Set up."""
        super().__init__(coordinator, description.key)
        self.entity_description = description
        if description.device_class == SensorDeviceClass.MONETARY:
            self._attr_native_unit_of_measurement = coordinator.hass.config.currency

    @property
    def native_value(self) -> Any:
        """State."""
        return self.entity_description.value(self.coordinator, self.coordinator.snapshot)

    @property
    def last_reset(self) -> datetime | None:
        """Start of the day, for a daily total."""
        fn = self.entity_description.last_reset
        return fn(self.coordinator) if fn else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Attributes."""
        if self.entity_description.attrs is None:
            return None
        return self.entity_description.attrs(self.coordinator, self.coordinator.snapshot)
