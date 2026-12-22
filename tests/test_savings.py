"""The savings ledger."""

from __future__ import annotations

import pytest

from custom_components.sungrow_battery_optimizer.savings import Flow, InverterDraw, SavingsLedger

MIN = 60_000


class Sim:
    """A ledger fed every minute, with a battery that follows the power."""

    def __init__(self, stored: float = 0.0) -> None:
        self.ledger = SavingsLedger()
        self.now = 1_000_000_000
        self.stored = stored
        self.tick(Flow(0, 0, 0, 1, 0))

    def tick(self, flow: Flow, day: str = "d1") -> None:
        self.ledger.tick(
            self.now, day, flow, self.stored, charge_efficiency=0.9, discharge_efficiency=0.9, wear_cost_per_kwh=0.1
        )

    def run(self, hours: float, day: str = "d1", **kw) -> SavingsLedger:
        flow = Flow(**{"house_w": 5000, "solar_w": 0, "buy": 1.0, "sell": 0.5, **kw})
        for _ in range(round(hours * 60)):
            self.now += MIN
            self.stored -= flow.battery_w / 60_000
            self.tick(flow, day)
        return self.ledger


def test_grid_charge_then_expensive_hours():
    s = Sim()
    x = s.run(1, battery_w=-1800, buy=1.0)
    assert x.total == 0, "nothing is saved until the energy is used"
    assert x.stored_cost == pytest.approx(2.0), "1.8 kWh stored took 2 kWh from the grid"
    x = s.run(1, battery_w=1800, buy=3.0)
    assert x.delivered_kwh == pytest.approx(1.62)
    assert x.total == pytest.approx(1.62 * 3 - 2.0)
    assert x.wear == pytest.approx(0.18)
    assert x.stored_cost == pytest.approx(0, abs=1e-6)


def test_solar_costs_the_export_price_it_would_have_earned():
    s = Sim()
    x = s.run(1, battery_w=-900, house_w=500, solar_w=1500, buy=2.0, sell=0.5)
    assert x.stored_cost == pytest.approx(0.5)
    s = Sim()
    x = s.run(1, battery_w=-900, house_w=500, solar_w=1000, buy=2.0, sell=0.5)
    assert x.stored_cost == pytest.approx(0.5 * 0.5 + 0.5 * 2.0), "half from the grid"
    s = Sim()
    assert s.run(1, battery_w=-900, house_w=0, solar_w=5000, sell=-1).stored_cost == 0


def test_energy_from_before_is_used_first_and_not_counted():
    s = Sim(stored=1.0)
    s.run(1, battery_w=-900, buy=1.0)
    x = s.run(1, battery_w=1000, buy=3.0)
    assert x.total == pytest.approx(0, abs=0.06)
    x = s.run(0.9, battery_w=1000, buy=3.0)
    assert x.total == pytest.approx(0.81 * 3 - 1.0, abs=0.01)


def test_counts_the_inverters_own_draw():
    s = Sim()
    s.run(1, battery_w=-1000, buy=1.0)
    x = s.run(1, battery_w=1000, house_w=800, buy=3.0)
    assert x.delivered_kwh == pytest.approx(0.9), "the grid would have supplied the inverter's 100 W too"
    assert x.avoided == pytest.approx(0.9 * 3)


def test_counts_no_inverter_draw_while_solar_covers_the_house():
    s = Sim()
    s.run(1, battery_w=-1000, buy=1.0)
    x = s.run(1, battery_w=100, house_w=400, solar_w=600, buy=3.0)
    assert x.avoided == 0


def test_sold_energy_counts_at_the_sell_price():
    s = Sim()
    s.run(1, battery_w=-1000, buy=1.0)
    x = s.run(1, battery_w=1000, house_w=400, buy=3.0, sell=2.0)
    assert x.avoided == pytest.approx(0.4 * 3 + 0.5 * 2)


def test_can_fall():
    s = Sim()
    s.run(1, battery_w=-1000, buy=3.0)
    assert s.run(1, battery_w=1000, buy=1.0).total < 0


def test_losses_in_the_battery_make_the_rest_dearer():
    s = Sim()
    s.run(1, battery_w=-1000, buy=1.0)
    s.stored -= 0.2
    x = s.run(0.8, battery_w=1000, buy=3.0)
    assert x.total == pytest.approx(0.72 * 3 - 1 / 0.9, abs=0.01), "the whole charge is paid for"


def test_gap_is_not_counted():
    s = Sim()
    s.run(1, battery_w=-1000, buy=1.0)
    s.now += 60 * MIN
    s.stored = 0.5
    s.tick(Flow(1000, 5000, 0, 3.0, 0.5))
    assert s.ledger.total == 0
    assert s.ledger.stored_cost == pytest.approx(0.5 / 0.9)
    s.now += 60 * MIN
    s.stored = 2.5
    s.tick(Flow(0, 5000, 0, 3.0, 0.5))
    assert s.ledger.unknown_kwh == pytest.approx(2.0)


def test_waits_for_the_battery_level():
    x = SavingsLedger()
    kw = {"charge_efficiency": 0.9, "discharge_efficiency": 0.9}
    x.tick(1000, "d1", Flow(500, 500, 0, 1, 0), None, **kw)
    assert x.last is None


def test_day_resets_today_only_and_survives_storage():
    s = Sim()
    s.run(2, battery_w=-1000, buy=1.0)
    s.run(1, battery_w=1000, buy=3.0)
    first = s.ledger.total
    assert s.ledger.today == pytest.approx(first)
    s.ledger = SavingsLedger.load({**s.ledger.as_dict(), "from_a_newer_version": 1})
    x = s.run(0.5, day="d2", battery_w=1000, buy=3.0)
    assert x.today == pytest.approx(x.total - first)
    assert x.total > first


def test_month_and_year_start_again_on_their_first_day():
    x = SavingsLedger(total=9, today=1, month=3, year=7, day="2026-11-29")
    x.roll("2026-11-30")
    assert (x.total, x.today, x.month, x.year) == (9, 0, 3, 7)
    x.today = 1
    x.roll("2026-12-01")
    assert (x.total, x.today, x.month, x.year) == (9, 0, 0, 7)
    x.month = 2
    x.roll("2027-01-01")
    assert (x.total, x.today, x.month, x.year) == (9, 0, 0, 0)


def test_measures_the_inverters_own_draw():
    x = InverterDraw()
    for _ in range(29):
        x.sample(Flow(520, 400, 0, 1, 0))
    assert x.known_w == 0, "not enough samples yet"
    x.sample(Flow(520, 400, 0, 1, 0))
    assert x.known_w == pytest.approx(120)
    for flow in (
        Flow(10, 400, 0, 1, 0),  # held
        Flow(-2000, 400, 0, 1, 0),  # charging
        Flow(4500, 6000, 0, 1, 0),  # the grid helps
        Flow(2000, 400, 0, 1, 0),  # exporting
        Flow(520, 700, 300, 1, 0),  # solar
        Flow(520, None, 0, 1, 0),  # no house meter
    ):
        x.sample(flow)
    assert (x.samples, x.known_w) == (30, pytest.approx(120))
    assert InverterDraw.load({"watts": x.watts, "samples": x.samples}) == x
    assert InverterDraw.load(None).known_w == 0
