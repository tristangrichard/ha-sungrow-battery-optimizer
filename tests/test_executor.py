"""Execution rules: grid charge start and stop, discharge limit, export limit and writes."""

from __future__ import annotations

from custom_components.sungrow_battery_optimizer.executor import (
    ChargeState,
    ChargeThrottle,
    EnsureWriter,
    decide,
    discharge_limit,
    export_limited,
)
from custom_components.sungrow_battery_optimizer.optimizer import Result
from custom_components.sungrow_battery_optimizer.planner import ChargeWindow, DischargeLimit, Plan

from .helpers import local_ms

FULL = 4500


def at(h, m=0):
    return local_ms(2026, 12, 10, h, m)


def control(t=None, charges=None, discharge=None):
    """Like the JS tests' optimiser_control: a 03:30-04:45 window to 100% and a held 03:00 quarter."""
    t = at(3) if t is None else t
    if charges is None:
        charges = [ChargeWindow(at(3, 30), at(4, 45), 100, 4500, 1.7)]
    if discharge is None:
        discharge = [DischargeLimit(at(3), 10), DischargeLimit(at(3, 15), 4500)]
    return Plan(
        t=t,
        planned_at=t,
        result=Result(True, [], 0, 0, 0),
        quarters=[],
        battery=None,
        charges=charges,
        discharge=discharge,
        max_discharge_w=10,
        idle_max_discharge_w=10,
        ev_capped=False,
        self_consumption_cost=0,
        self_consumption_net_cost=0,
    )


def run(plan, now, state=None, level=50.0, ev=False, allowed=True):
    return decide(plan, now, state, level=level, ev_charging=ev, grid_charging_allowed=allowed, full_w=FULL)


def test_shows_next_window_before_it_starts():
    d = run(control(), at(3))
    assert d.charge is None and d.command is None
    assert d.next_window.start == at(3, 30) and d.next_window.end == at(4, 45) and d.next_window.target_level == 100


def test_starts_charge_inside_window():
    d = run(control(), at(3, 30))
    assert d.command == "start"
    assert d.charge == ChargeState(at(3, 30), at(4, 45), 100, 4500, 1.7)


def test_keeps_running_charge_then_stops_at_window_end():
    state = ChargeState(at(3, 30), at(4, 45), 100, 4500, 1.7)
    mid = run(control(at(4)), at(4), state)
    assert mid.command is None and mid.charge == state
    end = run(control(at(4, 30)), at(4, 45), state)
    assert end.command == "stop" and end.charge is None


def test_back_to_back_window_carries_on_without_stop():
    plan = control(
        at(4), charges=[ChargeWindow(at(3, 30), at(4), 60, 4500, 1.5), ChargeWindow(at(4), at(4, 45), 100, 4255, 1.7)]
    )
    state = ChargeState(at(3, 30), at(4), 60, 4500, 1.5)
    d = run(plan, at(4), state, level=55)
    assert d.command == "switch"
    assert d.charge == ChargeState(at(4), at(4, 45), 100, 4255, 1.7)
    full = run(plan, at(4), state, level=100)
    assert full.command == "stop" and full.charge is None


def test_stops_when_target_reached():
    state = ChargeState(at(3, 30), at(4, 45), 80, 4500, 1.7)
    plan = control(charges=[ChargeWindow(at(3, 30), at(4, 45), 80, 4500, 1.7)])
    d = run(plan, at(4), state, level=80)
    assert d.command == "stop"
    assert "reached" in d.reason


def test_grid_charging_off_cancels():
    assert run(control(), at(3, 30), allowed=False).charge is None
    state = ChargeState(at(3, 30), at(4, 45), 100, 4500, 1.7)
    assert run(control(), at(4), state, allowed=False).command == "stop"


def test_stale_or_empty_plan_charges_nothing():
    assert run(control(at(2, 45)), at(3, 30)).charge is None
    assert run(control(charges=[]), at(3, 30)).charge is None


def test_target_at_or_below_level_charges_nothing():
    assert run(control(), at(3, 30), level=100).charge is None


def test_discharge_limit_follows_plan_for_the_quarter():
    plan = control()
    assert discharge_limit(plan, at(3, 5), ev_charging=False, full_w=FULL)[0] == 10
    assert discharge_limit(plan, at(3, 20), ev_charging=False, full_w=FULL)[0] == 4500
    w, why = discharge_limit(plan, at(5), ev_charging=False, full_w=FULL)
    assert w == FULL and "no plan" in why
    assert discharge_limit(None, at(3, 5), ev_charging=False, full_w=FULL)[0] == FULL


def test_charging_car_holds_the_battery():
    assert discharge_limit(control(), at(3, 20), ev_charging=True, full_w=FULL)[0] == 10
    assert run(control(), at(3, 20), ev=True).max_discharge_w == 10


def test_export_limited_at_or_below_the_threshold():
    assert export_limited(-0.05, threshold=0.02)[0] is True
    assert export_limited(0.02, threshold=0.02)[0] is True, "a price at the threshold counts"
    assert export_limited(0.021, threshold=0.02)[0] is False
    assert export_limited(-0.05, threshold=None)[0] is False
    assert export_limited(None, threshold=0.02)[0] is False


def same(have, want):
    try:
        return abs(float(have) - want) < 10
    except (TypeError, ValueError):
        return False


def test_dropped_limit_is_resent_until_it_shows():
    w = EnsureWriter()
    t = 0
    assert w.check("n", 4500, "280", t, same) == (True, None)
    assert w.check("n", 4500, "280", t + 10_000, same)[0] is False, "not again within 50 s"
    assert w.check("n", 4500, "280", t + 60_000, same)[0] is True
    assert w.check("n", 4500, "4500", t + 120_000, same)[0] is False


def test_confirmed_value_is_not_resent():
    w = EnsureWriter()
    w.check("n", 10, "4500", 0, same)
    w.check("n", 10, "10", 60_000, same)
    assert w.check("n", 10, "4500", 200_000, same)[0] is False, "a manual change stays"


def test_gives_up_after_15_minutes_and_counts_rounding_as_arrived():
    w = EnsureWriter()
    w.check("n", 4500, "0", 0, same)
    send, warning = w.check("n", 4500, "0", 15 * 60_000, same)
    assert send is False and "giving up" in warning
    w2 = EnsureWriter()
    w2.check("n", 4505, "0", 0, same)
    assert w2.check("n", 4505, "4500", 60_000, same)[0] is False


def test_throttle_lowers_at_once_and_raises_after_five_minutes():
    minute = 60_000
    t = ChargeThrottle()
    assert t.update(4500, None, 1000, 0) == 4500, "no fuse limit"
    assert t.update(4500, 3250, 1000, minute) == 3200
    assert t.update(4500, 900, 1000, 2 * minute) == 0, "paused, not raised to the lowest charge power"
    assert t.update(4500, 9000, 1000, 3 * minute) == 0
    assert t.update(4500, 2050, 1000, 5 * minute) == 0
    assert t.update(4500, 9000, 1000, 8 * minute) == 2000, "the least there was"
    assert t.update(4500, 1500, 1000, 9 * minute) == 1500
    assert t.update(2000, 9000, 1000, 10 * minute) == 2000, "a new window starts at its own power"
    assert t.update(2000, -500, 0, 11 * minute) == 0


def test_reaching_the_target_just_before_the_next_window_does_not_stop():
    first = ChargeWindow(at(3, 30), at(4), 60, 4500, 1.0)
    split = control(at(3, 45), charges=[first, ChargeWindow(at(4), at(4, 45), 100, 2500, 1.7)])
    state = ChargeState.from_window(first)
    d = run(split, at(3, 57), state, level=60.0)
    assert d.command is None and d.charge == state
    assert run(split, at(4), state, level=61.0).command == "switch"
    assert run(split, at(3, 50), state, level=60.0).command == "stop", "long before the next window"
    assert run(split, at(3, 57), state, level=60.0, allowed=False).command == "stop"
    assert run(control(at(3, 45), charges=[first]), at(3, 57), state, level=60.0).command == "stop"
