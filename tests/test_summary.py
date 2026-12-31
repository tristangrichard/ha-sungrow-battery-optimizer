"""The plan in plain English: what the battery does, and why."""

from zoneinfo import ZoneInfo

from custom_components.sungrow_battery_optimizer.summary import Describer

TZ = ZoneInfo("Europe/Copenhagen")
QUARTER = 15 * 60 * 1000
MIDNIGHT = 1796770800000  # Wed 2026-12-09 00:00 local


def plan(start_hour: float, *parts: tuple[float, str, float, float], level: float = 100) -> dict:
    """Parts: (hours, action, buy price, level at the end). 10 kWh battery without a reserve."""
    t = MIDNIGHT + int(start_hour * 4) * QUARTER
    first, soc, steps = t, level / 10, []
    for hours, action, buy, end in parts:
        n = int(hours * 4)
        change = (end / 10 - soc) / n
        for _ in range(n):
            steps.append(
                {
                    "start": t,
                    "action": action,
                    "powerKw": None,
                    "buy": buy,
                    "sell": 0.5,
                    "socStartKwh": soc,
                    "socEndKwh": soc + change,
                    "gridChargeKwh": change if action == "charge" else 0,
                    "dischargeKwh": max(0, -change),
                    "noDischarge": 10 <= (t - MIDNIGHT) / 3600000 % 24 < 16,
                }
            )
            soc += change
            t += QUARTER
    return {"t": first, "capacityKwh": 10, "reserveKwh": 0, "steps": steps}


def lines(p: dict) -> list[str]:
    return Describer(TZ).describe(p, p["t"], controller="optimizer")[1]["lines"]


def test_holds_for_a_dearer_evening():
    p = plan(8, (2, "hold", 1.08, 100), (6, "self", 1.2, 100), (6, "self", 2.4, 0))
    assert lines(p) == [
        "Now–10:00: Holding the battery at 100%: the grid price is ~1.08 kr, much lower than this evening (~2.40 kr)",
        "10:00–16:00: Battery paused at 100%: the inverter doesn't discharge at these hours (grid price ~1.20 kr)",
        "16:00–22:00: Battery covers the house (10.0 kWh), down to 0%: the grid price is ~2.40 kr",
    ]


def test_holds_with_energy_to_spare_because_refilling_costs_more():
    p = plan(8, (2, "hold", 1.4, 100), (6, "self", 1.5, 100), (8, "self", 2.4, 40), (2, "charge", 1.35, 100))
    now, _, evening, charge = lines(p)
    assert now == (
        "Now–10:00: Holding the battery at 100%: the grid at ~1.40 kr is cheaper than refilling the battery"
        " from Thu 00:00 (~1.35 kr plus losses)"
    )
    assert evening.endswith("the grid price is ~2.40 kr, much more than refilling from Thu 00:00 (~1.35 kr)")
    assert charge.startswith("Thu 00:00–02:00: Charging to 100% (6.0 kWh, 3.0 kW): the grid price is ~1.35 kr")


def test_charges_for_the_morning_and_evening():
    p = plan(
        2,
        (2, "charge", 0.5, 100),
        (2, "hold", 0.7, 100),
        (4, "self", 2, 60),
        (6, "self", 1, 60),
        (6, "self", 2, 0),
        level=0,
    )
    assert lines(p)[0] == (
        "Now–04:00: Charging to 100% (10.0 kWh, 5.0 kW): the grid price is ~0.50 kr,"
        " much cheaper than this morning and this evening (~2.00 kr)"
    )


def test_empty_battery_and_solar_in_the_paused_hours():
    p = plan(8, (2, "hold", 1.5, 0), (4, "self", 1, 30), (2, "self", 1, 30), (6, "self", 2, 0), level=0)
    assert lines(p)[:2] == [
        "Now–10:00: Battery is empty (0%): the house uses the grid at ~1.50 kr",
        "10:00–16:00: Solar charges the battery to 30%",
    ]


def test_plans_that_charge_in_the_paused_hours_say_so():
    p = plan(10, (1, "self", 1, 50), (1, "charge", 0.5, 100), (4, "self", 1, 100), (6, "self", 2, 0), level=50)
    assert [x.split(": ")[1].split(" ")[0:2] for x in lines(p)] == [
        ["Battery", "paused"],
        ["Charging", "to"],
        ["Battery", "paused"],
        ["Battery", "covers"],
    ]


def test_prices_at_or_below_zero():
    p = plan(8, (2, "hold", -0.1, 100), (6, "self", 0, 100), (6, "self", 2, 0))
    assert "is ~-0.10 kr, much lower than this evening (~2.00 kr)" in lines(p)[0]


def test_log_joins_what_an_older_version_wrote_today():
    p = plan(8, (2, "hold", 1, 100), (6, "self", 1, 100), (6, "self", 2, 0))
    old = {
        "start": MIDNIGHT,
        "end": None,
        "key": "Hold the battery at",
        "text": "Hold the battery at 100%",
        "fromPct": 100,
    }
    d = Describer(TZ)
    log = d.describe(p, p["t"], controller="optimizer", kept_log=[old])[1]["log"]
    assert [e["key"] for e in log] == ["Hold the battery at"]
    at_ten = {**p, "t": MIDNIGHT + 10 * 4 * QUARTER}
    d.describe(at_ten, at_ten["t"], controller="optimizer")
    at_four = {**p, "t": MIDNIGHT + 16 * 4 * QUARTER}
    past = d.describe(at_four, at_four["t"], controller="optimizer")[1]["past"]
    assert past == [
        "00:00–10:00: Held the battery at 100%",
        "10:00–16:00: Battery paused by the inverter's schedule at 100%",
    ]


def test_shows_the_power_that_is_sent():
    """The plan's quarters differ in power, but a charge runs at its window's."""
    p = plan(2, (1, "charge", 0.5, 20), (1, "charge", 0.5, 60), (18, "self", 2, 0), level=0)
    end = p["t"] + 8 * QUARTER
    p["charges"] = [{"start": p["t"], "end": end, "powerW": 3000}]

    def power(charge_w: int | None = None, now: int = p["t"]) -> str:
        return Describer(TZ).describe(p, now, controller="optimizer", charge_w=charge_w)[1]["lines"][0]

    assert "(6.0 kWh, 3.0 kW)" in power(), "not the 4 kW of the busiest quarter"
    assert "(6.0 kWh, 2.5 kW)" in power(2500), "the running charge keeps its own"
    middle = p["t"] + 4 * QUARTER
    p["charges"] = [{"start": p["t"], "end": middle, "powerW": 2000}, {"start": middle, "end": end, "powerW": 4000}]
    assert "(6.0 kWh, 2.0–4.0 kW)" in power(), "two windows in one line"
    assert "(6.0 kWh, 2.5–4.0 kW)" in power(2500)
    p["t"] = middle
    assert "(4.0 kWh, 4.0 kW)" in power(4000, middle)
