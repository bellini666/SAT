"""Tests for the seasonal heating curve fit."""

from typing import TYPE_CHECKING

from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.sat.const import DOMAIN
from custom_components.sat.seasonal_curve import (
    MINIMUM_DAYS,
    MINIMUM_HOURS,
    SeasonalCurveEvaluator,
    SeasonalCurveMonitor,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    import pytest
    from homeassistant.components.recorder.statistics import StatisticsRow
    from homeassistant.core import HomeAssistant

HOUR = 3600.0
START = 1_700_000_000.0 // HOUR * HOUR


def rows(values: list[float]) -> list[StatisticsRow]:
    return [{"start": START + index * HOUR, "mean": value} for index, value in enumerate(values)]


def season(hours: int, coefficient: float = 2.0) -> list[StatisticsRow]:
    return rows([coefficient] * hours)


def test_pairing_drops_hours_missing_either_statistic() -> None:
    temperatures: list[StatisticsRow] = [
        {"start": START, "mean": 5.0},
        {"start": START + 2 * HOUR, "mean": 0.0},
    ]

    paired = SeasonalCurveEvaluator.pair(rows([2.0, 2.5, 3.0]), temperatures)

    assert [(hour.coefficient, hour.outside_temperature) for hour in paired] == [
        (2.0, 5.0),
        (3.0, 0.0),
    ]


def test_the_fit_waits_for_enough_hours_and_days() -> None:
    hours = SeasonalCurveEvaluator.pair(season(MINIMUM_HOURS - 1), season(MINIMUM_HOURS - 1))

    fit = SeasonalCurveEvaluator.fit(hours)

    assert fit.coefficient is None
    assert fit.hours == MINIMUM_HOURS - 1
    assert fit.days >= 1


def test_the_fit_is_the_coefficient_weighted_by_how_cold_it_was() -> None:
    count = MINIMUM_DAYS * 24
    coefficients = [2.0] * count
    temperatures = [10.0] * count

    fit = SeasonalCurveEvaluator.fit(
        SeasonalCurveEvaluator.pair(rows(coefficients), rows(temperatures))
    )

    assert fit.coefficient == 2.0
    assert fit.days >= MINIMUM_DAYS
    assert not fit.is_mismatch


def test_a_coefficient_that_differs_between_cold_and_mild_weather_is_a_mismatch() -> None:
    count = MINIMUM_DAYS * 24
    temperatures = [0.0] * (count // 2) + [12.0] * (count // 2)
    coefficients = [3.0] * (count // 2) + [2.0] * (count // 2)

    fit = SeasonalCurveEvaluator.fit(
        SeasonalCurveEvaluator.pair(rows(coefficients), rows(temperatures))
    )

    assert fit.cold_coefficient == 3.0
    assert fit.mild_coefficient == 2.0
    assert fit.is_mismatch
    assert [(item.minimum_temperature, item.coefficient) for item in fit.bins] == [
        (0, 3.0),
        (12, 2.0),
    ]


async def test_the_monitor_fits_the_statistics_of_the_sensors(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    coefficient = registry.async_get_or_create(
        "sensor", DOMAIN, f"{entry.entry_id}-implied-curve-coefficient"
    )
    temperature = registry.async_get_or_create(
        "sensor", DOMAIN, f"{entry.entry_id}-outside-temperature"
    )
    count = MINIMUM_DAYS * 24
    statistics = {
        coefficient.entity_id: rows([2.0] * count),
        temperature.entity_id: rows([5.0] * count),
    }

    class Instance:
        async def async_add_executor_job(
            self, _target: Callable[..., object], *_args: object
        ) -> object:
            return statistics

    monkeypatch.setattr(
        "custom_components.sat.seasonal_curve.get_instance", lambda _hass: Instance()
    )
    hass.config.components.add("recorder")
    monitor = SeasonalCurveMonitor(entry.entry_id)
    cancel = monitor.async_start(hass)

    await monitor.async_refresh()
    cancel()

    assert monitor.fit.coefficient == 2.0
    assert monitor.fit.hours == count


async def test_the_monitor_without_a_recorder_keeps_an_empty_fit(hass: HomeAssistant) -> None:
    monitor = SeasonalCurveMonitor("entry")
    cancel = monitor.async_start(hass)

    await monitor.async_refresh()
    cancel()

    assert monitor.fit.coefficient is None
    assert monitor.fit.hours == 0
