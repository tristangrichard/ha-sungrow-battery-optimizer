"""Planner: ports of the optimiser node tests on what it stores for the executor."""

from __future__ import annotations

from dataclasses import replace
from datetime import time
import math

from custom_components.sungrow_battery_optimizer.optimizer import QUARTER_MS
from custom_components.sungrow_battery_optimizer.planner import (
    DischargeSchedule,
    PlannerInputs,
    PlannerSettings,
    build_quarters,
    in_window,
    make_plan,
    parse_window,
)

from .helpers import TZ, local_ms

SETTINGS = PlannerSettings(
    capacity_kwh=9.6,
    reserve_pct=10,
    max_charge_kw=4.5,
    max_discharge_kw=4.5,
    main_fuse_kw=24.15,
    no_discharge_from=time(10),
    no_discharge_to=time(16),
)


def prices(now, fn, hours=30):
    return {now + i * QUARTER_MS: fn(i / 4) for i in range(hours * 4)}


def inputs(now, buy, **kw):
    base = {"now": now, "soc_kwh": 2.0, "buy": buy, "load_profile": [0.25] * 96, "house_w": 1000}
    base.update(kw)
    return PlannerInputs(**base)


def test_stores_charge_windows_and_discharge_limits():
    now = local_ms(2026, 11, 28, 1, 0)
    buy = prices(now, lambda h: 1.0 if h < 4 else 4.0 if h < 20 else 1.5)
    plan = make_plan(inputs(now, buy), SETTINGS, TZ)
    assert plan is not None and plan.t == now
    assert plan.charges, "an expensive day needs a night charge"
    w = plan.charges[0]
    assert now <= w.start < w.end <= local_ms(2026, 11, 28, 6, 0)
    assert w.target_level == 100
    assert 1000 <= w.power_w <= 4500
    assert len(plan.discharge) == 8
    assert plan.discharge[0].start == now
    assert plan.savings > 0


def test_partial_charge_target_is_on_reserve_relative_scale():
    now = local_ms(2026, 11, 28, 1, 0)
    buy = prices(now, lambda h: 1.5 if h < 1 else 2.6 if h < 12 else 1.5)
    plan = make_plan(inputs(now, buy), SETTINGS, TZ)
    w = plan.charges[0]
    end_kwh = next(s for s in plan.result.steps if s.start == w.end - QUARTER_MS).soc_end_kwh
    assert 2 < end_kwh < 9.6
    assert w.target_level == math.ceil((end_kwh - 0.96) / 8.64 * 100 - 1e-9)


def test_ev_cap_is_reported_but_not_stored():
    now = local_ms(2026, 11, 28, 18, 0)
    buy = prices(now, lambda h: 4.0 if h < 3 else 1.0)
    plan = make_plan(inputs(now, buy, soc_kwh=9.6, ev_w=11000, house_w=1260), SETTINGS, TZ)
    assert plan.ev_capped and plan.max_discharge_w < 4500
    assert plan.discharge[0].max_discharge_w == plan.idle_max_discharge_w == 4500


def test_main_fuse_caps_the_current_quarter():
    now = local_ms(2026, 11, 28, 1, 0)
    qs = build_quarters(inputs(now, prices(now, lambda h: 1.0), ev_w=22000), SETTINGS, TZ)
    assert math.isclose(qs[0].max_import_kwh, (24.15 - 22) * 0.25)
    assert qs[1].max_import_kwh is None
    assert qs[0].load_kwh == 0.25


def test_no_discharge_window_and_wraparound():
    assert in_window(local_ms(2026, 12, 10, 10, 0), TZ, time(10), time(16))
    assert not in_window(local_ms(2026, 12, 10, 16, 0), TZ, time(10), time(16))
    assert in_window(local_ms(2026, 12, 10, 23, 0), TZ, time(22), time(6))
    assert in_window(local_ms(2026, 12, 10, 5, 45), TZ, time(22), time(6))
    assert not in_window(local_ms(2026, 12, 10, 12, 0), TZ, None, None)
    now = local_ms(2026, 12, 10, 9, 0)
    qs = build_quarters(inputs(now, prices(now, lambda h: 2.0, hours=8)), SETTINGS, TZ)
    assert [q.no_discharge for q in qs[3:5]] == [False, True]


def test_hourly_prices_cover_four_quarters_and_skip_without_prices():
    now = local_ms(2026, 11, 28, 1, 0)
    hourly = {now + i * 3600000: 2.0 for i in range(5)}
    assert len(build_quarters(inputs(now, hourly), SETTINGS, TZ)) == 20
    assert make_plan(inputs(now, {now + 2 * QUARTER_MS: 2.0}), SETTINGS, TZ) is None, "no price for now"


def test_inverter_draw_is_planned_on_top_of_the_house_load():
    now = local_ms(2026, 11, 28, 1, 0)
    qs = build_quarters(inputs(now, prices(now, lambda h: 1.0), inverter_draw_w=120), SETTINGS, TZ)
    assert math.isclose(qs[0].load_kwh, 0.25 + 0.03), "the measured quarter"
    assert math.isclose(qs[1].load_kwh, 0.25 + 0.03), "the learned quarters"


def test_parses_the_inverters_windows():
    assert parse_window("16:00-24:00") == (960, 1440)
    assert parse_window("00:00-10:30") == (0, 630)
    for bad in (None, "", "unknown", "unavailable", "16:00", "25:00-26:00", "10:61-12:00", "24:01-24:30"):
        assert parse_window(bad) is None


def blocked(schedule: DischargeSchedule, day: int) -> list[int]:
    """The blocked hours of a day in December 2026 (the 10th is a Thursday)."""
    return [h for h in range(24) if schedule.blocks(local_ms(2026, 12, day, h, 0), TZ)]


def test_inverter_discharge_schedule():
    day, night = (960, 1440), (0, 600)
    unused = (0, 0)
    assert blocked(DischargeSchedule((day, night)), 10) == list(range(10, 16))
    assert blocked(DischargeSchedule(((0, 1440), unused)), 10) == []
    assert blocked(DischargeSchedule((day, unused)), 10) == list(range(16)), "an unused window adds nothing"
    assert blocked(DischargeSchedule((unused, unused)), 10) == [], "a schedule that was never set"
    assert blocked(DischargeSchedule(((1320, 360),)), 10) == list(range(6, 22)), "past midnight"


def test_weekend_windows_only_count_on_saturday_and_sunday():
    s = DischargeSchedule(((960, 1440), (0, 600)), ((0, 1440),))
    assert [bool(blocked(s, d)) for d in (11, 12, 13, 14)] == [True, False, False, True]
    follows = DischargeSchedule(((960, 1440), (0, 600)))
    assert blocked(follows, 12) == list(range(10, 16))


def test_the_schedule_replaces_the_typed_window():
    now = local_ms(2026, 12, 10, 1, 0)
    buy = prices(now, lambda h: 1.0, hours=23)
    typed = [q.start for q in make_plan(inputs(now, buy), SETTINGS, TZ).quarters if q.no_discharge]
    assert len(typed) == 24, "10:00-16:00"
    same = PlannerSettings(**{**SETTINGS.__dict__, "discharge_schedule": DischargeSchedule(((960, 1440), (0, 600)))})
    assert [q.start for q in make_plan(inputs(now, buy), same, TZ).quarters if q.no_discharge] == typed
    free = PlannerSettings(**{**SETTINGS.__dict__, "discharge_schedule": DischargeSchedule(((0, 1440),))})
    assert not any(q.no_discharge for q in make_plan(inputs(now, buy), free, TZ).quarters)


GENTLE = replace(SETTINGS, gentle_charging=True)


def night(now, fn):
    """The plan's charges with gentle charging off and on, from an almost empty battery."""
    buy = prices(now, fn, hours=22)
    return [make_plan(inputs(now, buy, soc_kwh=1.0), s, TZ) for s in (SETTINGS, GENTLE)]


def test_gentle_charging_spreads_a_charge_over_a_flat_night():
    now = local_ms(2026, 11, 28, 0, 0)
    # Slightly dearer every hour: the cheapest plan is in a hurry, the gentle one isn't.
    fast, gentle = night(now, lambda h: 1.0 + 0.005 * h if h < 6 else 4.0)
    assert max(w.power_w for w in fast.charges) > 4000
    assert max(w.power_w for w in gentle.charges) < 2500
    for plan in (fast, gentle):
        assert plan.charges[-1].target_level == 100
        assert plan.charges[-1].end <= local_ms(2026, 11, 28, 6, 0)
    assert fast.result.total_cost <= gentle.result.total_cost < fast.result.total_cost + 0.25


def test_gentle_charging_still_hurries_in_a_short_cheap_spell():
    now = local_ms(2026, 11, 28, 0, 0)
    _, gentle = night(now, lambda h: 1.0 if h < 2 else 2.0 if h < 6 else 4.0)
    first = gentle.charges[0]
    assert first.end == local_ms(2026, 11, 28, 2, 0)
    assert first.power_w > 4000
    assert first.target_level > 90, "nearly all of it while it is cheap"
    assert all(w.power_w < 2000 for w in gentle.charges[1:]), "the rest doesn't run at the cheap hours' power"


def test_a_gentle_window_reaches_its_target_at_its_one_power():
    now = local_ms(2026, 11, 28, 0, 0)
    _, plan = night(now, lambda h: 1.0 + 0.02 * h if h < 6 else 4.0)
    level = plan.level_pct(1.0)
    for w in plan.charges:
        hours = (w.end - w.start) / QUARTER_MS / 4
        level += w.power_w / 1000 * hours * 0.94 / 8.64 * 100
        assert abs(level - w.target_level) < 1.5


def test_gentle_charging_stays_at_or_above_its_minimum_power():
    now = local_ms(2026, 11, 28, 0, 0)
    buy = prices(now, lambda h: 1.0 + 0.005 * h if h < 6 else 4.0, hours=22)

    def plan(**kw):
        return make_plan(inputs(now, buy, soc_kwh=1.0), replace(GENTLE, **kw), TZ)

    for low in (1000, 1500, 3000, 4500):
        p = plan(gentle_min_w=low)
        assert p.charges[-1].target_level == 100, low
        assert all(low <= w.power_w <= 4500 for w in p.charges), low
    assert plan(gentle_min_w=1500).charges == plan().charges, "a third of full power by default"
    off = [make_plan(inputs(now, buy, soc_kwh=1.0), replace(SETTINGS, gentle_min_w=w), TZ) for w in (None, 4500)]
    assert off[0].charges == off[1].charges, "it does nothing with gentle charging off"


def test_gentle_minimum_stays_within_the_charge_power_limits():
    assert GENTLE.gentle_power_w == 1500
    assert replace(GENTLE, max_charge_kw=5.0).gentle_power_w == 1700, "to the slider's step"
    assert replace(GENTLE, min_charge_w=2000).gentle_power_w == 2000
    assert replace(GENTLE, gentle_min_w=4000, max_charge_kw=3.0).gentle_power_w == 3000


def test_gentle_charging_works_in_any_currency():
    now = local_ms(2026, 11, 28, 0, 0)
    settings = replace(GENTLE, wear_cost_per_kwh=0)

    def powers(scale):
        buy = prices(now, lambda h: scale * (1.0 + 0.01 * h if h < 6 else 4.0), hours=22)
        return [w.power_w for w in make_plan(inputs(now, buy, soc_kwh=1.0), settings, TZ).charges]

    assert powers(0.1) == powers(1)


def test_automatic_wear_cost_plans_the_same_in_any_currency():
    now = local_ms(2026, 11, 28, 0, 0)

    def plan(scale, wear=None):
        buy = prices(now, lambda h: scale * (1.0 if h < 6 else 1.25 if h < 20 else 1.1), hours=24)
        return make_plan(inputs(now, buy, soc_kwh=1.0), replace(SETTINGS, wear_cost_per_kwh=wear), TZ)

    def charged(p):
        # Not quarter by quarter: which of several equally cheap ones it takes is arbitrary.
        return round(sum(s.grid_charge_kwh for s in p.result.steps), 2), p.result.steps[23].soc_end_kwh

    kroner, euro = plan(1), plan(0.13)
    assert kroner.charges
    assert charged(euro) == charged(kroner)
    assert abs(euro.wear_cost_per_kwh - 0.13 * kroner.wear_cost_per_kwh) < 1e-9
    assert not plan(0.13, wear=0.1).charges, "one amount for every currency stops worthwhile charges"
    assert plan(1, wear=0).wear_cost_per_kwh == 0, "0 is an amount, not automatic"


def bought(plan):
    """What the charge windows cost when each runs at its power until its target is reached."""
    level, cost = plan.level_pct(plan.battery.soc_kwh), 0.0
    price = {q.start: q.buy for q in plan.quarters}
    for w in plan.charges:
        for t in range(w.start, w.end, QUARTER_MS):
            kwh = min(w.power_w / 4000, max(0.0, w.target_level - level) / 100 * 8.64 / 0.94)
            level += kwh * 0.94 / 8.64 * 100
            cost += kwh * price[t]
    return cost


def test_windows_cost_about_what_the_plan_does():
    """One power per window must not move the charge into the dear quarters."""
    now = local_ms(2026, 11, 28, 0, 0)
    shapes = (
        lambda h: 1.0 if h < 2 else 2.0 if h < 6 else 4.0,
        lambda h: 2.0 if h < 2 else 1.0 if h < 3.5 else 4.0,
        lambda h: 1.0 + 0.3 * h if h < 6 else 4.0,
    )
    for shape in shapes:
        for plan in night(now, shape):
            planned = sum(s.grid_charge_kwh * s.buy for s in plan.result.steps if s.action == "charge")
            assert bought(plan) < planned + 0.25


def test_does_not_use_a_little_to_buy_it_straight_back():
    """A full battery and one dear quarter: refilling right after gains less than it loses near full."""
    now = local_ms(2026, 11, 28, 6, 45)
    buy = prices(
        now, lambda h: 1.21 if h < 0.25 else 0.98 if h < 0.5 else 1.15 if h < 1 else 1.3 if h < 10 else 2.8, 14
    )
    for settings in (SETTINGS, GENTLE):
        plan = make_plan(inputs(now, buy, soc_kwh=9.6, load_profile=[0.35] * 96), settings, TZ)
        assert plan.first.action == "hold"
        assert plan.charges == []


def test_a_charge_is_not_cut_for_a_slightly_dearer_quarter():
    now = local_ms(2026, 11, 28, 0, 0)
    buy = prices(now, lambda h: 1.02 if h in (1.0, 2.0) else 1.0 if h < 4 else 4.0, hours=22)
    for settings in (SETTINGS, GENTLE):
        assert len(make_plan(inputs(now, buy, soc_kwh=1.0), settings, TZ).charges) == 1


def test_a_running_charge_carries_on_without_a_new_start():
    """Topping up the last bit isn't worth starting for, but a charge that runs finishes it."""
    now = local_ms(2026, 11, 28, 3, 0)
    buy = prices(now, lambda h: 1.0 if h < 0.25 else 1.25, hours=20)
    base = inputs(now, buy, soc_kwh=9.1, load_profile=[0.25] * 96)
    assert not make_plan(base, SETTINGS, TZ).charges
    assert make_plan(replace(base, charging=True), SETTINGS, TZ).charges[0].start == now
