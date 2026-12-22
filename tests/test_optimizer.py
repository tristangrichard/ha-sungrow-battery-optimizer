"""The battery optimiser."""

from __future__ import annotations

from datetime import UTC, datetime

from custom_components.sungrow_battery_optimizer.optimizer import (
    MinSoc,
    Options,
    build_load_profile,
    estimate_terminal_value,
    full_charge_constraints,
    optimise_battery,
    self_consumption_cost,
    summarise_steps,
)

from .helpers import START, TZ, Q, at, battery, day, local_ms


def segments(result):
    return [s.action for s in summarise_steps(result.steps)]


def iso(ms):
    return datetime.fromtimestamp(ms / 1000, UTC).isoformat()


def test_charges_in_cheap_night_and_covers_expensive_evening():
    qs = day(buy=lambda h: 2.2 if h < 5 else 4.5 if 17 <= h < 21 else 3.5)
    result = optimise_battery(qs, battery(1.0))
    assert result.feasible
    night = [s for s in result.steps if s.start < START + 5 * 4 * Q]
    assert any(s.action == "charge" for s in night)
    assert sum(s.grid_charge_kwh for s in night) > 5
    peak_import = sum(s.import_kwh for s in result.steps if s.buy == 4.5)
    assert peak_import < 0.2
    assert result.net_cost < self_consumption_cost(qs, battery(1.0))[1]


def test_holds_full_battery_while_grid_is_cheaper_than_refilling():
    qs = day(start_hour=4, hours=13, buy=lambda h: 2.2 + (h - 4) * 0.3 if h < 8 else 4.5 if h < 11 else 3.56)
    result = optimise_battery(qs, battery(9.6), Options(terminal_value_per_kwh=3.56 / 0.94))
    assert at(result.steps, 4).action == "hold"
    assert at(result.steps, 7).action == "hold"
    assert at(result.steps, 9).action == "self"


def test_leaves_room_for_afternoon_solar():
    qs = day(
        start_hour=11,
        hours=13,
        buy=lambda h: 3.5 if h < 17 else 4.5,
        sell=lambda h: 0.8,
        pv=lambda h: 0.6 if 12 <= h < 15 else 0,
        load=lambda h: 0.2,
    )
    result = optimise_battery(qs, battery(8.6), Options(terminal_value_per_kwh=2.5))
    assert sum(s.grid_charge_kwh for s in result.steps) == 0
    assert next(s for s in result.steps if s.start == START + 15 * 4 * Q).soc_start_kwh >= 9.5


def test_never_below_floor_past_limits_or_sells():
    qs = day(buy=lambda h: 1 if h % 2 < 1 else 6, sell=lambda h: 5)
    b = battery(5)
    result = optimise_battery(qs, b)
    for s in result.steps:
        assert b.min_soc_kwh - 1e-9 <= s.soc_end_kwh <= b.capacity_kwh + 1e-9
        assert s.grid_charge_kwh <= 4.5 * 0.25 + 1e-9
        assert s.discharge_kwh <= s.load_kwh - s.pv_kwh + 1e-9
        assert s.action != "sell"


def test_can_sell_when_allowed():
    qs = day(hours=2, buy=lambda h: 2, sell=lambda h: 6 if h >= 1 else 0)
    result = optimise_battery(qs, battery(5), Options(allow_battery_export=True, terminal_value_per_kwh=2))
    assert at(result.steps, 1).action == "sell"


def test_keeps_required_level_from_a_time():
    qs = day(buy=lambda h: 3)
    result = optimise_battery(
        qs, battery(2), Options(min_soc_at=[MinSoc(time=START + 17 * 4 * Q, soc_kwh=9.6)], terminal_value_per_kwh=0)
    )
    assert at(result.steps, 17).soc_start_kwh == 9.6


def test_wear_cost_stops_cycling_for_tiny_spread():
    qs = day(hours=4, buy=lambda h: 3.0 if h < 2 else 3.1)
    result = optimise_battery(qs, battery(1), Options(wear_cost_per_kwh=0.3, terminal_value_per_kwh=0))
    assert segments(result) == ["self"]


def test_reports_infeasible():
    qs = day(hours=1, buy=lambda h: 3)
    result = optimise_battery(qs, battery(1), Options(min_soc_at=[MinSoc(time=START, soc_kwh=9.6)]))
    assert result.feasible is False


def test_terminal_value():
    qs = day(buy=lambda h: 2.0 if h < 4 else 4.0)
    assert round(estimate_terminal_value(qs, 0.8), 2) == 2.5


def test_average_load_profile_and_fallback():
    now = local_ms(2026, 11, 28, 12, 0)
    records = []
    for d in range(1, 4):
        day_start = local_ms(2026, 11, 28 - d)
        records.append({"t": iso(day_start + 18 * 4 * Q), "houseKwh": 0.3 + d * 0.1})
        if d == 1:
            records.append({"t": iso(day_start + 3 * 4 * Q), "houseKwh": 0.1})
    profile, learned = build_load_profile(records, now=now, tz=TZ)
    assert round(profile[72], 3) == 0.5
    assert profile[12] == 0.2
    assert learned == 1


def test_main_fuse_caps_charging():
    qs = day(hours=1, buy=lambda h: 1)
    for q in qs:
        q.max_import_kwh = (24.15 - 22) * 0.25
    result = optimise_battery(qs, battery(2), Options(terminal_value_per_kwh=3))
    for s in result.steps:
        assert s.import_kwh <= 2.15 * 0.25 + 1e-9
    assert any(s.action == "charge" for s in result.steps)


def test_no_discharge_quarters():
    qs = day(buy=lambda h: 2.4 if h < 5 else 8 if h < 21 else 3)
    for q in qs:
        h = datetime.fromtimestamp(q.start / 1000, TZ).hour
        q.no_discharge = 9 <= h < 17
    result = optimise_battery(qs, battery(9.6))
    window = [s for s in result.steps if START + 9 * 4 * Q <= s.start < START + 17 * 4 * Q]
    assert all(s.discharge_kwh == 0 and s.action == "self" for s in window)
    assert at(result.steps, 7).discharge_kwh > 0
    assert at(result.steps, 18).discharge_kwh > 0
    assert self_consumption_cost(qs[36:68], battery(5))[1] > 0


def evenings(*days: list[float]) -> list[dict]:
    """Recorded house load from 18:00 on for the days before 28 November, latest first."""
    return [
        {"t": iso(local_ms(2026, 11, 27 - d, 18, 0) + i * Q), "house_kwh": kwh}
        for d, loads in enumerate(days)
        for i, kwh in enumerate(loads)
    ]


def test_percentile_is_of_the_total_not_of_every_quarter():
    """One heavy quarter an evening, at a different time each day: every evening uses the same."""
    now = local_ms(2026, 11, 28, 12, 0)
    records = evenings(*[[2.0 if i == d * 2 else 0.1 for i in range(24)] for d in range(10)])
    for percentile in (None, 50, 60, 90):
        profile, _ = build_load_profile(records, now=now, tz=TZ, percentile=percentile, window_quarters=2)
        assert abs(sum(profile[72:]) - 4.3) < 0.15, percentile


def test_high_percentile_plans_for_a_busy_evening():
    now = local_ms(2026, 11, 28, 12, 0)
    records = evenings(*[[0.1 * size] * 24 for size in (0.8, 0.9, 0.9, 1, 1, 1, 1, 1.1, 1.1, 1.2)])
    totals = {p: sum(build_load_profile(records, now=now, tz=TZ, percentile=p)[0][72:]) for p in (10, 50, 90)}
    assert round(totals[50], 2) == 2.4
    assert round(totals[90], 2) == round(2.4 * 1.11, 2)
    assert totals[10] < 2.4


def test_busy_factor_is_capped_and_needs_enough_days():
    now = local_ms(2026, 11, 28, 12, 0)
    odd = evenings([1.0] * 24, *[[0.1] * 24] * 5)
    assert round(build_load_profile(odd, now=now, tz=TZ, percentile=100)[0][72], 3) == 0.375, "1.5 x the average"
    few = evenings([0.4] * 24, *[[0.1] * 24] * 3)
    assert round(build_load_profile(few, now=now, tz=TZ, percentile=100)[0][72], 3) == 0.175, "the average"


def test_pools_neighbouring_quarters():
    now = local_ms(2026, 11, 28, 12, 0)
    records = evenings(*[[0.1, 0.6]] * 3)
    profile, _ = build_load_profile(records, now=now, tz=TZ, window_quarters=1)
    assert round(profile[72], 2) == 0.35


def test_fills_overnight_before_expensive_day():
    qs = day(hours=24, buy=lambda h: 2.4 if h < 6 else 10 if 17 <= h < 21 else 6, load=lambda h: 0.1)
    b = battery(4)
    constraints = full_charge_constraints(qs, b, TZ)
    assert len(constraints) == 1
    assert constraints[0].time == START + 6 * 4 * Q
    assert constraints[0].soc_kwh == 9.6
    result = optimise_battery(qs, b, Options(min_soc_at=constraints, terminal_value_per_kwh=2.4 / 0.94))
    assert at(result.steps, 6).soc_start_kwh == 9.6
    assert any(s.start > START + 6 * 4 * Q and s.discharge_kwh > 0 for s in result.steps)
    unguarded = optimise_battery(qs, b, Options(terminal_value_per_kwh=2.2 / 0.94))
    assert at(unguarded.steps, 6).soc_start_kwh < 9.6


def test_leaves_ordinary_days_alone():
    qs = day(hours=24, buy=lambda h: 2.4 if h < 6 else 3.5)
    assert full_charge_constraints(qs, battery(4), TZ) == []


def test_asks_only_for_what_can_still_be_charged():
    qs = day(start_hour=5, hours=12, buy=lambda h: 2 if h < 6 else 9)
    [c] = full_charge_constraints(qs, battery(2), TZ)
    assert c.soc_kwh == 6
    assert optimise_battery(qs, battery(2), Options(min_soc_at=[c])).feasible


def test_skips_passed_morning():
    qs = day(start_hour=7, hours=10, buy=lambda h: 9)
    assert full_charge_constraints(qs, battery(4), TZ) == []


def test_holds_between_charge_bursts():
    qs = day(
        hours=8, buy=lambda h: (1.57 if int(h * 4) % 2 else 1.5) if h < 6 else 3, load=lambda h: 0.07 if h < 6 else 0.4
    )
    result = optimise_battery(qs, battery(2.8))
    night = [s for s in result.steps if s.start < START + 6 * 4 * Q]
    charges = [s for s in night if s.action == "charge"]
    assert charges, segments(result)
    last = max(s.start for s in charges)
    gaps = [s for s in night if s.action != "charge" and s.start < last]
    assert gaps
    assert all(s.action == "hold" for s in gaps), [s.action for s in gaps]


def test_covers_small_evening_load_when_grid_costs_more_than_refill():
    qs = day(
        start_hour=21,
        hours=9,
        buy=lambda h: 2.2 if h < 24 else 1.5 if h < 27 else 3.5,
        load=lambda h: 0.08 if h < 27 else 0.5,
    )
    result = optimise_battery(qs, battery(3))
    evening = [s for s in result.steps if s.start < START + 24 * 4 * Q]
    assert all(s.action == "self" for s in evening)


def evening_from_half_past_five(soc_kwh: float, now: float = 3.47):
    """17:30 with a small load now (0.08 kWh), the evening peak, then a cheap night."""

    def buy(h):
        return now if h < 17.75 else 3.52 if h < 18 else 3.3 if h < 23 else 2.07 if h < 24 else 1.65 if h < 27 else 3.0

    qs = day(start_hour=17, hours=14, buy=buy, load=lambda h: 0.15)[2:]
    qs[0].load_kwh = 0.08
    return optimise_battery(qs, battery(soc_kwh))


def test_covers_a_small_load_when_the_battery_has_energy_to_spare():
    result = evening_from_half_past_five(5.7)
    assert result.steps[0].action == "self", "the energy would be left over, not used at 17:45"
    assert min(s.soc_end_kwh for s in result.steps) > 0.96 + 0.1


def test_holds_a_small_load_when_the_battery_runs_empty_before_the_refill():
    result = evening_from_half_past_five(2.0, now=3.2)
    assert min(s.soc_end_kwh for s in result.steps[:26]) <= 0.96 + 0.1
    assert result.steps[0].action == "hold", "every kWh saved now covers a dearer quarter later"


def test_covers_a_small_load_that_costs_more_than_the_cheapest_quarter_covered_later():
    result = evening_from_half_past_five(2.0)
    covered = [s.buy for s in result.steps[1:26] if s.discharge_kwh > 0]
    assert min(covered) == 3.3
    assert result.steps[1].buy == 3.52
    assert result.steps[0].action == "self", "3.47 now beats 3.3 later, even with 3.52 up next"


def test_planned_level_follows_the_exact_load():
    qs = day(start_hour=16, hours=8, buy=lambda h: 3.0, load=lambda h: 0.07)
    result = optimise_battery(qs, battery(5.04), Options(terminal_value_per_kwh=0))
    assert segments(result) == ["self"]
    assert abs(result.end_soc_kwh - (5.04 - 32 * 0.07 / 0.95)) < 0.01, "no rounding to whole steps"


def test_saves_energy_for_the_whole_peak():
    """Enough for the peak alone, not for the cheaper hour before it as well."""
    qs = day(start_hour=16, hours=5, buy=lambda h: 2.5 if h < 17 else 3.3, load=lambda h: 0.22)
    result = optimise_battery(qs, battery(0.96 + 17 * 0.22 / 0.95), Options(terminal_value_per_kwh=0))
    assert sum(s.import_kwh for s in result.steps if s.buy == 3.3) < 0.05  # the reserve rounds up to a whole step
    assert sum(s.discharge_kwh for s in result.steps if s.buy == 2.5) < 0.3
