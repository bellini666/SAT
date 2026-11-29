"""Tests for the wind speed monitor and its learned sensitivity."""

from datetime import date
from typing import TYPE_CHECKING

import pytest
from homeassistant.helpers.storage import Store

from custom_components.sat.const import DOMAIN
from custom_components.sat.wind import WindHistory, WindMonitor, WindReading
from custom_components.sat.wind_sensitivity import (
    WindDay,
    WindSensitivityMonitor,
    fit_wind_sensitivity,
    wind_sensitivity_store,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.components.recorder.statistics import StatisticsRow
    from homeassistant.core import HomeAssistant

WIND = "sensor.wind"
WEATHER = "weather.home"


@pytest.mark.parametrize(
    ("wind_sensor", "outside", "sources"),
    [
        (WIND, ["sensor.outside", WEATHER], [WIND]),
        (None, ["sensor.outside", WEATHER], [WEATHER]),
        (None, ["sensor.outside"], []),
    ],
)
def test_the_wind_sensor_is_preferred_over_the_outside_weather_entity(
    wind_sensor: str | None, outside: list[str], sources: list[str]
) -> None:
    assert WindMonitor(wind_sensor, outside, 0).entity_ids == sources


async def test_sensor_speed_is_converted_to_kilometers_per_hour(hass: HomeAssistant) -> None:
    hass.states.async_set(WIND, "10", {"unit_of_measurement": "m/s"})
    monitor = WindMonitor(WIND, [], 0)

    monitor.observe(hass, 0.0)

    assert monitor.reading == WindReading(speed=36.0, entity_id=WIND)


async def test_weather_entity_wind_speed_attribute_is_used(hass: HomeAssistant) -> None:
    hass.states.async_set(WEATHER, "cloudy", {"wind_speed": 15.0, "wind_speed_unit": "km/h"})
    monitor = WindMonitor(None, ["sensor.outside", WEATHER], 0)

    monitor.observe(hass, 0.0)

    assert monitor.reading == WindReading(speed=15.0, entity_id=WEATHER)


async def test_readings_are_smoothed_over_the_last_hour(hass: HomeAssistant) -> None:
    monitor = WindMonitor(WIND, [], 0)

    for now, speed in ((0.0, "10"), (1800.0, "20"), (7200.0, "30")):
        hass.states.async_set(WIND, speed, {"unit_of_measurement": "km/h"})
        monitor.observe(hass, now)

    assert monitor.reading == WindReading(speed=30.0, entity_id=WIND)

    hass.states.async_set(WIND, "10", {"unit_of_measurement": "km/h"})
    monitor.observe(hass, 7300.0)

    assert monitor.reading == WindReading(speed=20.0, entity_id=WIND)


@pytest.mark.parametrize(
    ("state", "attributes"),
    [
        ("unavailable", {"unit_of_measurement": "km/h"}),
        ("not a number", {"unit_of_measurement": "km/h"}),
        ("10", {}),
        ("10", {"unit_of_measurement": "°C"}),
    ],
)
async def test_unusable_wind_states_are_skipped(
    hass: HomeAssistant, state: str, attributes: dict[str, str]
) -> None:
    hass.states.async_set(WIND, state, attributes)
    monitor = WindMonitor(WIND, [], 0)

    monitor.observe(hass, 0.0)

    assert monitor.reading is None


async def test_earlier_statistics_take_precedence_in_the_hourly_history(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows: dict[str, list[StatisticsRow]] = {
        "sensor.first": [{"start": 3600.0, "mean": 10.04}],
        "sensor.second": [{"start": 3600.0, "mean": 99.0}, {"start": 7200.0, "mean": 8.0}],
    }

    class Instance:
        async def async_add_executor_job(
            self, _target: Callable[..., object], *_args: object
        ) -> object:
            return rows

    monkeypatch.setattr("custom_components.sat.wind.get_instance", lambda _hass: Instance())
    hass.config.components.add("recorder")
    history = WindHistory("entry", ["sensor.first", "sensor.second"])

    assert await history.async_hourly(hass, 0.0) == {
        3600.0: WindReading(speed=10.0, entity_id="sensor.first"),
        7200.0: WindReading(speed=8.0, entity_id="sensor.second"),
    }


def day(index: int, wind_speed: float, coefficient: float) -> WindDay:
    return WindDay(
        date=f"2026-01-{index:02d}",
        wind_speed=wind_speed,
        coefficient=coefficient,
        sample_count=100,
    )


def test_sensitivity_needs_days_with_varying_wind() -> None:
    calm = [day(index, 10.0, 2.0) for index in range(1, 9)]

    fit = fit_wind_sensitivity(calm)

    assert fit.sensitivity is None
    assert fit.day_count == 8
    assert fit.wind_spread == 0.0


def test_sensitivity_is_the_extra_heat_per_kilometer_per_hour_of_wind() -> None:
    days = [
        day(index, speed, 2.0 * (1 + 0.01 * speed))
        for index, speed in enumerate(range(5, 45, 5), 1)
    ]

    fit = fit_wind_sensitivity(days)

    assert fit.calm_coefficient == pytest.approx(2.0, abs=0.01)
    assert fit.sensitivity == pytest.approx(0.01, abs=0.0005)
    assert fit.percent_per_10_kmh == pytest.approx(10.0, abs=0.5)


async def test_monitor_keeps_the_most_complete_estimate_of_each_day(
    hass: HomeAssistant,
) -> None:
    monitor = WindSensitivityMonitor()
    await monitor.async_added_to_hass(hass, "entry")
    today = date(2026, 1, 10)

    monitor.update([day(1, 10.0, 2.0)], today)
    monitor.update(
        [WindDay(date="2026-01-01", wind_speed=30.0, coefficient=3.0, sample_count=50)], today
    )

    assert [kept.wind_speed for kept in monitor.days] == [10.0]

    monitor.update(
        [WindDay(date="2026-01-01", wind_speed=30.0, coefficient=3.0, sample_count=200)], today
    )

    assert [kept.wind_speed for kept in monitor.days] == [30.0]


async def test_monitor_drops_days_past_retention_and_restores_from_storage(
    hass: HomeAssistant,
) -> None:
    await wind_sensitivity_store(hass, "entry").async_save(
        {
            "days": [
                {"date": "2025-01-01", "wind_speed": 5.0, "coefficient": 2.0, "sample_count": 99}
            ]
        }
    )
    monitor = WindSensitivityMonitor()
    await monitor.async_added_to_hass(hass, "entry")

    assert len(monitor.days) == 1

    monitor.update([], date(2026, 1, 10))

    assert monitor.days == []


async def test_monitor_drops_days_implied_with_the_proportional_term(
    hass: HomeAssistant,
) -> None:
    await Store(hass, 1, f"{DOMAIN}.entry.wind_sensitivity").async_save(
        {
            "days": [
                {"date": "2026-01-01", "wind_speed": 5.0, "coefficient": 2.0, "sample_count": 99}
            ]
        }
    )
    monitor = WindSensitivityMonitor()
    await monitor.async_added_to_hass(hass, "entry")

    assert monitor.days == []
