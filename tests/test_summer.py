"""The summer limit: the season's curve and the days for balancing."""

from __future__ import annotations

from datetime import date, timedelta
import itertools

import pytest

from custom_components.sungrow_battery_optimizer.optimizer import Options, optimise_battery
from custom_components.sungrow_battery_optimizer.planner import PlannerInputs, PlannerSettings, make_plan
from custom_components.sungrow_battery_optimizer.summer import SummerLimit, season_level

from .helpers import TZ, at, battery, day, local_ms


@pytest.mark.parametrize(
    ("month", "dom", "level"),
    [
        (1, 15, 100),
        (2, 28, 100),
        (3, 1, 100),
        (4, 16, 90),
        (6, 1, 80),
        (7, 15, 80),
        (8, 31, 80),
        (10, 16, 90),
        (11, 30, 100),
        (12, 1, 100),
        (12, 31, 100),
    ],
)
def test_season_level(month, dom, level):
    assert season_level(date(2027, month, dom)) == level


def test_season_moves_gradually_and_flips_south_of_the_equator():
    days = [date(2028, 1, 1) + timedelta(days=i) for i in range(366)]  # a leap year
    levels = [season_level(d) for d in days]
    assert all(abs(a - b) <= 1 for a, b in itertools.pairwise(levels))
    assert min(levels) == 80
    assert season_level(date(2027, 1, 15), southern=True) == 80
    assert season_level(date(2027, 7, 15), southern=True) == 100
    assert all(80 <= season_level(d, southern=True) <= 100 for d in days)


def test_lifts_the_limit_two_to_three_times_a_month():
    limit = SummerLimit()
    d = date(2027, 6, 1)
    limit.turn(True, d)
    assert limit.level(d, d) == 80, "limits from the start"
    lifted = []
    for i in range(90):
        today = d + timedelta(days=i)
        if limit.level(today, today) == 100:
            lifted.append(today)
            for _ in range(60):
                limit.sample(today, True)
            assert limit.level(today, today) == 100, "for the rest of the day"
    assert 6 <= len(lifted) <= 9


def test_stays_lifted_until_the_battery_has_been_full_for_an_hour():
    limit = SummerLimit(on=True, since=date(2027, 6, 1))
    d = date(2027, 6, 13)
    for _ in range(3):  # cloudy days
        for _ in range(59):
            assert not limit.sample(d, True)
        assert limit.balancing(d, d)
        d += timedelta(days=1)
    assert [limit.sample(d, True) for _ in range(61)] == [False] * 59 + [True, False]
    tomorrow = d + timedelta(days=1)
    assert limit.level(d, d) == 100
    assert limit.level(tomorrow, d) == limit.level(tomorrow, tomorrow) == 80
    again = SummerLimit()
    again.load(limit.as_dict())
    assert (again.on, again.last_full, again.since) == (True, d, date(2027, 6, 1))


def test_plans_on_a_lift_that_is_due_tomorrow():
    limit = SummerLimit(on=True, since=date(2027, 6, 1))
    today = date(2027, 6, 12)
    assert limit.level(today, today) == 80
    assert limit.level(today + timedelta(days=1), today) == 100


def test_solar_and_grid_stop_at_the_highest_level():
    qs = day(buy=lambda h: 0.5 if h < 6 else 3.0, pv=lambda h: 1.0 if 9 <= h < 17 else 0, load=lambda h: 0.1)
    for q in qs:
        q.max_soc_kwh = 7.68
    steps = optimise_battery(qs, battery(2), Options()).steps
    assert 7 < max(s.soc_end_kwh for s in steps) <= 7.68
    assert at(steps, 16).export_kwh > 0.5, "the rest of the solar is exported"


def test_a_battery_above_the_limit_is_used_and_not_charged():
    qs = day(buy=lambda h: 2.0, pv=lambda h: 1.0 if 10 <= h < 14 else 0)
    for q in qs:
        q.max_soc_kwh = 7.68
    result = optimise_battery(qs, battery(9.6), Options())
    assert result.feasible
    assert at(result.steps, 0).soc_start_kwh == 9.6
    assert all(s.soc_end_kwh <= max(s.soc_start_kwh, 7.68) + 1e-6 for s in result.steps)


def test_charge_target_can_be_reached_and_follows_the_day():
    now = local_ms(2027, 6, 9, 0, 0)
    buy = {now + i * 900000: 0.5 if (i // 4) % 24 < 6 else 4.0 for i in range(48 * 4)}
    settings = PlannerSettings(capacity_kwh=9.6, reserve_pct=10)
    levels = {date(2027, 6, 9): 80, date(2027, 6, 10): 100}
    inputs = PlannerInputs(now=now, soc_kwh=1.0, buy=buy, load_profile=[0.3] * 96, max_soc_pct=levels)
    plan = make_plan(inputs, settings, TZ)
    top = (80 - 10) / 90 * 100
    assert top - 2 < plan.charges[0].target_level <= top
    tomorrow = local_ms(2027, 6, 10, 0, 0)
    assert max(s.soc_end_kwh for s in plan.result.steps if s.start < tomorrow) <= 7.68
    assert max(s.soc_end_kwh for s in plan.result.steps if s.start >= tomorrow) > 9
