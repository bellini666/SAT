"""Tests for the seasonal heating curve fit."""

from typing import TYPE_CHECKING

from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.sat.const import DOMAIN
from custom_components.sat.seasonal_curve import (
    MINIMUM_DAYS,
    MINIMUM_HOURS,
    SeasonalCurveFit,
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


async def fit_of(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    coefficients: list[StatisticsRow],
    temperatures: list[StatisticsRow],
) -> SeasonalCurveFit:
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    coefficient = registry.async_get_or_create(
        "sensor", DOMAIN, f"{entry.entry_id}-implied-curve-coefficient"
    )
    temperature = registry.async_get_or_create(
        "sensor", DOMAIN, f"{entry.entry_id}-outside-temperature"
    )
    statistics = {coefficient.entity_id: coefficients, temperature.entity_id: temperatures}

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
    monitor.hass = hass

    await monitor.async_refresh()

    return monitor.fit


async def test_the_fit_drops_hours_missing_either_statistic(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    count = MINIMUM_DAYS * 24
    temperatures: list[StatisticsRow] = [
        {"start": START + (count + index) * HOUR, "mean": 5.0} for index in range(count)
    ]

    fit = await fit_of(hass, monkeypatch, rows([9.0] * count + [2.0] * count), temperatures)

    assert fit.hours == count
    assert fit.coefficient == 2.0


async def test_the_fit_waits_for_enough_hours_and_days(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    fit = await fit_of(hass, monkeypatch, season(MINIMUM_HOURS - 1), season(MINIMUM_HOURS - 1))

    assert fit.coefficient is None
    assert fit.hours == MINIMUM_HOURS - 1
    assert fit.days >= 1


async def test_the_fit_is_the_coefficient_weighted_by_how_cold_it_was(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    count = MINIMUM_DAYS * 24

    fit = await fit_of(hass, monkeypatch, rows([2.0] * count), rows([10.0] * count))

    assert fit.coefficient == 2.0
    assert fit.hours == count
    assert fit.days >= MINIMUM_DAYS
    assert not fit.is_mismatch


async def test_a_coefficient_that_differs_between_cold_and_mild_weather_is_a_mismatch(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    count = MINIMUM_DAYS * 24
    temperatures = [0.0] * (count // 2) + [12.0] * (count // 2)
    coefficients = [3.0] * (count // 2) + [2.0] * (count // 2)

    fit = await fit_of(hass, monkeypatch, rows(coefficients), rows(temperatures))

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
    count = MINIMUM_DAYS * 24

    fit = await fit_of(hass, monkeypatch, rows([2.0] * count), rows([5.0] * count))

    assert fit.coefficient == 2.0
    assert fit.hours == count


async def test_the_monitor_without_a_recorder_keeps_an_empty_fit(hass: HomeAssistant) -> None:
    monitor = SeasonalCurveMonitor("entry")
    monitor.hass = hass

    await monitor.async_refresh()

    assert monitor.fit.coefficient is None
    assert monitor.fit.hours == 0
