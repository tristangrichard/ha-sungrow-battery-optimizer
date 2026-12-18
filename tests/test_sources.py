"""Price and solar forecast parsing."""

from __future__ import annotations

from custom_components.sungrow_battery_optimizer.sources import merge_prices, merge_solar, parse_prices, to_ms


def test_stromligning_prices():
    attrs = {"prices": [{"start": "2026-12-10T00:00:00+01:00", "end": "2026-12-10T00:15:00+01:00", "price": 2.1}]}
    assert parse_prices(attrs) == {to_ms("2026-12-10T00:00:00+01:00"): 2.1}


def test_nordpool_and_energidataservice():
    nordpool = {"raw_today": [{"start": "2026-12-10T00:00:00+01:00", "end": "x", "value": 0.5}], "raw_tomorrow": []}
    eds = {"raw_today": [{"hour": "2026-12-10T01:00:00+01:00", "price": 0.7}]}
    merged = merge_prices([nordpool, eds, None])
    assert merged[to_ms("2026-12-10T00:00:00+01:00")] == 0.5
    assert merged[to_ms("2026-12-10T01:00:00+01:00")] == 0.7


def test_helios_p10_spreads_buckets_over_quarters():
    f = [
        {"datetime": "2026-12-10T12:00:00+00:00", "watts": 2000, "p10": 1000},
        {"datetime": "2026-12-10T12:30:00+00:00", "watts": 2000, "p10": 1000},
    ]
    pv, src = merge_solar([{"forecast": f}])
    assert src == "p10"
    assert pv[to_ms("2026-12-10T12:15:00+00:00")] == 0.25


def test_solcast_without_p10_uses_safety_factor():
    hourly = [
        {"period_start": "2026-12-10T12:00:00+00:00", "pv_estimate": 2.0},
        {"period_start": "2026-12-10T13:00:00+00:00", "pv_estimate": 2.0},
    ]
    pv, src = merge_solar([{"detailedHourly": hourly}], 0.75)
    assert src == "forecast x 0.75"
    assert pv[to_ms("2026-12-10T12:45:00+00:00")] == 0.375


def test_forecast_solar_watts():
    watts = {"2026-12-10T12:00:00+00:00": 4000, "2026-12-10T13:00:00+00:00": 4000}
    pv, _ = merge_solar([{"watts": watts}], 1.0)
    assert pv[to_ms("2026-12-10T12:00:00+00:00")] == 1.0
