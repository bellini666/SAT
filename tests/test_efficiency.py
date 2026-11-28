"""Tests for the weather-corrected heating efficiency."""

from datetime import date, timedelta
from typing import TYPE_CHECKING

from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.sat.const import DOMAIN
from custom_components.sat.efficiency import (
    COMPARISON_MINIMUM_DAYS,
    MINIMUM_DAYS,
    WINDOW_DAYS,
    EfficiencyMonitor,
    build_report,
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


def temperatures_by_day(first: date, temperatures: list[float]) -> dict[date, float]:
    return {first + timedelta(days=index): value for index, value in enumerate(temperatures)}


def test_heat_demand_is_the_gas_above_the_baseload_per_degree_day() -> None:
    first = TODAY - timedelta(days=60)
    usage = [1.0] * 30 + [11.0] * 30
    temperatures = [18.0] * 30 + [8.0] * 30

    report = build_report(
        gas_rows(first, usage),
        "m³",
        temperatures_by_day(first, temperatures),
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
    report = build_report(
        gas_rows(first, [5.0] * (MINIMUM_DAYS - 1)),
        None,
        temperatures_by_day(first, [5.0] * (MINIMUM_DAYS - 1)),
        TODAY,
    )

    assert report.current is None


def test_days_without_a_temperature_or_with_a_meter_reset_are_dropped() -> None:
    days = MINIMUM_DAYS + 2
    first = TODAY - timedelta(days=days)
    usage = [4.0] * days
    usage[1] = -50.0
    temperatures = temperatures_by_day(first, [5.0] * days)
    del temperatures[first + timedelta(days=2)]

    report = build_report(gas_rows(first, usage), None, temperatures, TODAY)

    assert report.current is not None
    assert report.current.days == MINIMUM_DAYS


def test_change_compares_with_the_same_period_a_year_earlier() -> None:
    first = TODAY - timedelta(days=2 * WINDOW_DAYS)
    count = 2 * WINDOW_DAYS
    usage = [10.0] * WINDOW_DAYS + [12.0] * WINDOW_DAYS
    temperatures = [8.0] * count

    report = build_report(
        gas_rows(first, usage),
        None,
        temperatures_by_day(first, temperatures),
        TODAY,
    )

    assert report.current is not None
    assert report.previous is not None
    assert report.current.days >= COMPARISON_MINIMUM_DAYS
    assert report.change_percentage == 20.0


async def test_the_monitor_without_a_gas_meter_keeps_an_empty_report(hass: HomeAssistant) -> None:
    monitor = EfficiencyMonitor("entry", None, ["sensor.outside"])
    monitor.hass = hass

    await monitor.async_refresh()

    assert monitor.report.current is None
    assert monitor.report.unit is None


async def refreshed(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    statistics: dict[str, list[StatisticsRow]],
    outside_entity_ids: list[str],
) -> EfficiencyMonitor:
    metadata = {METER: (1, {"unit_of_measurement": "m³"})}

    class Instance:
        async def async_add_executor_job(
            self, _target: Callable[..., object], *args: object
        ) -> object:
            return statistics if args else metadata

    monkeypatch.setattr("custom_components.sat.efficiency.get_instance", lambda _hass: Instance())
    hass.config.components.add("recorder")
    monitor = EfficiencyMonitor("entry", METER, outside_entity_ids)
    monitor.hass = hass

    await monitor.async_refresh()

    return monitor


async def test_the_monitor_reads_the_statistics_of_the_gas_meter(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = dt_util.now().date() - timedelta(days=61)
    statistics = {
        METER: gas_rows(first, [1.0] * 30 + [11.0] * 30),
        "sensor.outside": temperature_rows(first, [18.0] * 30 + [8.0] * 30),
    }

    monitor = await refreshed(hass, monkeypatch, statistics, ["sensor.outside", "weather.home"])

    assert monitor.report.unit == "m³"
    assert monitor.report.current is not None
    assert monitor.report.current.gas_per_degree_day == 1.0


async def test_earlier_temperature_sources_take_precedence_and_later_ones_fill_the_gaps(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = dt_util.now().date() - timedelta(days=61)
    mirror = er.async_get(hass).async_get_or_create("sensor", DOMAIN, "entry-outside-temperature")
    statistics = {
        METER: gas_rows(first, [1.0] * 30 + [11.0] * 30),
        "sensor.outside": temperature_rows(first, [18.0] * 30),
        mirror.entity_id: temperature_rows(first, [8.0] * 60),
    }

    monitor = await refreshed(hass, monkeypatch, statistics, ["sensor.outside"])

    assert monitor.report.current is not None
    assert monitor.report.current.degree_days == 300.0
