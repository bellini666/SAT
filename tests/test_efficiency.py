"""Tests for the weather-corrected heating efficiency."""

from datetime import date, timedelta
from typing import TYPE_CHECKING

from homeassistant.util import dt as dt_util

from custom_components.sat.efficiency import (
    COMPARISON_MINIMUM_DAYS,
    MINIMUM_DAYS,
    WINDOW_DAYS,
    EfficiencyEvaluator,
    EfficiencyMonitor,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    import pytest
    from homeassistant.components.recorder.statistics import StatisticsRow
    from homeassistant.core import HomeAssistant

TODAY = date(2026, 6, 1)
METER = "sensor.energy_meter_gas_consumed"


def timestamp(day: date) -> float:
    return dt_util.start_of_local_day(day).timestamp()


def gas_rows(first: date, usage: list[float]) -> list[StatisticsRow]:
    return [
        {"start": timestamp(first + timedelta(days=index)), "change": value}
        for index, value in enumerate(usage)
    ]


def temperature_rows(first: date, temperatures: list[float]) -> list[StatisticsRow]:
    return [
        {"start": timestamp(first + timedelta(days=index)), "mean": value}
        for index, value in enumerate(temperatures)
    ]


def test_heat_demand_is_the_gas_above_the_baseload_per_degree_day() -> None:
    first = TODAY - timedelta(days=60)
    usage = [1.0] * 30 + [11.0] * 30
    temperatures = [18.0] * 30 + [8.0] * 30

    report = EfficiencyEvaluator.report(
        gas_rows(first, usage),
        "m³",
        EfficiencyEvaluator.temperatures([temperature_rows(first, temperatures)]),
        TODAY,
    )

    assert report.unit == "m³"
    assert report.current is not None
    assert report.current.days == 60
    assert report.current.baseload == 1.0
    assert report.current.degree_days == 300.0
    assert report.current.gas_per_degree_day == 1.0
    assert report.previous is None
    assert report.change_percentage is None


def test_a_period_needs_enough_days_and_degree_days() -> None:
    first = TODAY - timedelta(days=MINIMUM_DAYS - 1)
    days = EfficiencyEvaluator.days(
        gas_rows(first, [5.0] * (MINIMUM_DAYS - 1)),
        EfficiencyEvaluator.temperatures([temperature_rows(first, [5.0] * (MINIMUM_DAYS - 1))]),
    )

    assert EfficiencyEvaluator.period(days) is None


def test_days_without_a_temperature_or_with_a_meter_reset_are_dropped() -> None:
    first = TODAY - timedelta(days=3)
    gas = gas_rows(first, [4.0, -50.0, 4.0])
    temperatures = EfficiencyEvaluator.temperatures([temperature_rows(first, [5.0, 5.0])])

    assert [day.date for day in EfficiencyEvaluator.days(gas, temperatures)] == [first]


def test_earlier_temperature_sources_take_precedence() -> None:
    first = TODAY - timedelta(days=1)

    merged = EfficiencyEvaluator.temperatures(
        [temperature_rows(first, [5.0]), temperature_rows(first, [9.0, 7.0])]
    )

    assert merged == {first: 5.0, TODAY: 7.0}


def test_change_compares_with_the_same_period_a_year_earlier() -> None:
    first = TODAY - timedelta(days=2 * WINDOW_DAYS)
    count = 2 * WINDOW_DAYS
    usage = [10.0] * WINDOW_DAYS + [12.0] * WINDOW_DAYS
    temperatures = [8.0] * count

    report = EfficiencyEvaluator.report(
        gas_rows(first, usage),
        None,
        EfficiencyEvaluator.temperatures([temperature_rows(first, temperatures)]),
        TODAY,
    )

    assert report.current is not None
    assert report.previous is not None
    assert report.current.days >= COMPARISON_MINIMUM_DAYS
    assert report.change_percentage == 20.0


async def test_the_monitor_without_a_gas_meter_keeps_an_empty_report(hass: HomeAssistant) -> None:
    monitor = EfficiencyMonitor("entry", None, ["sensor.outside"])
    cancel = monitor.async_start(hass)

    await monitor.async_refresh()
    cancel()

    assert monitor.report.current is None
    assert monitor.report.unit is None


async def test_the_monitor_reads_the_statistics_of_the_gas_meter(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = dt_util.now().date() - timedelta(days=61)
    statistics = {
        METER: gas_rows(first, [1.0] * 30 + [11.0] * 30),
        "sensor.outside": temperature_rows(first, [18.0] * 30 + [8.0] * 30),
    }
    metadata = {METER: (1, {"unit_of_measurement": "m³"})}

    class Instance:
        async def async_add_executor_job(
            self, _target: Callable[..., object], *args: object
        ) -> object:
            return statistics if args else metadata

    monkeypatch.setattr("custom_components.sat.efficiency.get_instance", lambda _hass: Instance())
    hass.config.components.add("recorder")
    monitor = EfficiencyMonitor("entry", METER, ["sensor.outside", "weather.home"])
    cancel = monitor.async_start(hass)

    await monitor.async_refresh()
    cancel()

    assert monitor.report.unit == "m³"
    assert monitor.report.current is not None
    assert monitor.report.current.gas_per_degree_day == 1.0
