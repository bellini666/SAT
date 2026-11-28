"""Tests for the heating curve advisor hooks of the climate and the insight sensors."""

import json
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic, time
from typing import TYPE_CHECKING, Any

import pytest
from homeassistant.components.climate import HVACMode
from homeassistant.core import State
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry, mock_restore_cache

from custom_components.sat.const import (
    CONF_WIND_SENSOR_ENTITY_ID,
    DOMAIN,
    HeatingCurveRecommendation,
)
from custom_components.sat.coordinator import DeviceState
from custom_components.sat.curve_advisor import (
    HEATING_CURVE_SETTLE_SECONDS,
    RECOMMENDATION_STEADY_WINDOW_SECONDS,
    ErrorHistory,
)
from custom_components.sat.errors import Error
from custom_components.sat.wind import WindHistory, WindReading
from tests.const import DEFAULT_USER_DATA

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from custom_components.sat.climate import SatClimate
    from custom_components.sat.fake import SatFakeCoordinator

INSIDE = "sensor.test_inside_sensor"
OUTSIDE = "sensor.test_outside_sensor"
WIND = "sensor.test_wind_sensor"
TRANSLATIONS = Path(__file__).parents[1] / "custom_components/sat/translations/en.json"


async def setup_entry(
    hass: HomeAssistant, options: dict[str, Any] | None = None
) -> MockConfigEntry:
    hass.states.async_set(INSIDE, "20.9")
    hass.states.async_set(OUTSIDE, "5.0")
    hass.states.async_set("sun.sun", "below_horizon", {"elevation": -10.0})

    entry = MockConfigEntry(domain=DOMAIN, data=DEFAULT_USER_DATA, options=options or {})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    return entry


async def heat_steadily(climate: SatClimate, coordinator: SatFakeCoordinator) -> float:
    """Heat on the request of the climate while the room holds its target; return the time."""
    await climate.async_set_target_temperature(21.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    await coordinator.async_set_heater_state(DeviceState.ON)
    climate.heating_curve.update(21.0, 5.0)

    now = time()
    climate._target_temperature_changed_at = now - 2 * HEATING_CURVE_SETTLE_SECONDS
    climate._error_history = ErrorHistory()
    for index in range(7):
        climate._error_history.record(
            0.1, now - RECOMMENDATION_STEADY_WINDOW_SECONDS + index * 300.0
        )

    return now


def entity_id_of(hass: HomeAssistant, entry: MockConfigEntry, suffix: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}-{suffix}"
    )
    assert entity_id is not None

    return entity_id


async def test_steady_heating_records_a_sample_and_implies_a_coefficient(
    hass: HomeAssistant,
) -> None:
    entry = await setup_entry(hass)
    climate = entry.runtime_data.climate
    now = await heat_steadily(climate, entry.runtime_data.coordinator)

    climate._record_curve_advice_sample(now)

    shape = climate.heating_curve.shape
    assert shape is not None
    assert climate.curve_advisor.advice.sample_count == 1
    assert climate.implied_curve_coefficient == pytest.approx(
        climate.heating_curve.coefficient + 4 * climate.pid.output / shape, abs=0.01
    )
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_no_sample_while_the_room_has_not_held_its_target(hass: HomeAssistant) -> None:
    entry = await setup_entry(hass)
    climate = entry.runtime_data.climate
    now = await heat_steadily(climate, entry.runtime_data.coordinator)
    climate._error_history = ErrorHistory()

    climate._record_curve_advice_sample(now)

    assert climate.curve_advisor.advice.sample_count == 0
    assert climate.implied_curve_coefficient is None


async def test_no_sample_while_the_house_settles_after_a_target_change(
    hass: HomeAssistant,
) -> None:
    entry = await setup_entry(hass)
    climate = entry.runtime_data.climate
    now = await heat_steadily(climate, entry.runtime_data.coordinator)
    climate._target_temperature_changed_at = now

    climate._record_curve_advice_sample(now)

    assert climate.curve_advisor.advice.sample_count == 0


async def test_no_sample_while_the_sun_is_up(hass: HomeAssistant) -> None:
    entry = await setup_entry(hass)
    climate = entry.runtime_data.climate
    now = await heat_steadily(climate, entry.runtime_data.coordinator)
    hass.states.async_set("sun.sun", "above_horizon", {"elevation": 5.0})

    climate._record_curve_advice_sample(now)

    assert climate.curve_advisor.advice.sample_count == 0


async def test_a_sample_is_recorded_without_a_sun_entity(hass: HomeAssistant) -> None:
    entry = await setup_entry(hass)
    climate = entry.runtime_data.climate
    now = await heat_steadily(climate, entry.runtime_data.coordinator)
    hass.states.async_remove("sun.sun")

    climate._record_curve_advice_sample(now)

    assert climate.curve_advisor.advice.sample_count == 1


async def test_no_sample_once_the_boiler_has_stopped_burning_for_a_whole_cycle(
    hass: HomeAssistant,
) -> None:
    entry = await setup_entry(hass)
    climate = entry.runtime_data.climate
    coordinator = entry.runtime_data.coordinator
    now = await heat_steadily(climate, coordinator)

    climate._record_curve_advice_sample(now)
    await coordinator.async_set_heater_state(DeviceState.OFF)
    climate._record_curve_advice_sample(now + 120)

    assert climate.curve_advisor.advice.sample_count == 2

    climate._flame_last_active = monotonic() - climate.pwm.maximum_cycle_seconds - 1
    climate._record_curve_advice_sample(now + 240)

    assert climate.curve_advisor.advice.sample_count == 2


async def test_no_sample_when_the_boiler_never_burned(hass: HomeAssistant) -> None:
    entry = await setup_entry(hass)
    climate = entry.runtime_data.climate
    coordinator = entry.runtime_data.coordinator
    now = await heat_steadily(climate, coordinator)
    await coordinator.async_set_heater_state(DeviceState.OFF)
    climate._flame_last_active = None

    climate._record_curve_advice_sample(now)

    assert climate.curve_advisor.advice.sample_count == 0


async def test_no_sample_while_another_room_drives_the_boiler(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await setup_entry(hass)
    climate = entry.runtime_data.climate
    now = await heat_steadily(climate, entry.runtime_data.coordinator)
    monkeypatch.setattr(
        type(climate), "max_error", property(lambda _self: Error("climate.bedroom", 1.5))
    )

    climate._record_curve_advice_sample(now)

    assert climate.curve_advisor.advice.sample_count == 0


async def test_no_sample_while_the_boiler_heats_hot_water(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await setup_entry(hass)
    climate = entry.runtime_data.climate
    coordinator = entry.runtime_data.coordinator
    now = await heat_steadily(climate, coordinator)
    monkeypatch.setattr(type(coordinator), "hot_water_active", property(lambda _self: True))

    climate._record_curve_advice_sample(now)

    assert climate.curve_advisor.advice.sample_count == 0


async def test_no_sample_while_heating_is_off(hass: HomeAssistant) -> None:
    entry = await setup_entry(hass)
    climate = entry.runtime_data.climate
    now = await heat_steadily(climate, entry.runtime_data.coordinator)
    await climate.async_set_hvac_mode(HVACMode.OFF)

    climate._record_curve_advice_sample(now)

    assert climate.curve_advisor.advice.sample_count == 0


async def test_the_implied_coefficient_is_unknown_once_the_control_loop_stops_measuring(
    hass: HomeAssistant,
) -> None:
    entry = await setup_entry(hass)
    climate = entry.runtime_data.climate
    now = await heat_steadily(climate, entry.runtime_data.coordinator)
    climate._record_curve_advice_sample(now)
    assert climate.implied_curve_coefficient is not None

    await climate.async_set_hvac_mode(HVACMode.OFF)
    await climate.async_control_heating_loop()

    assert climate.implied_curve_coefficient is None


async def test_measurement_sensors_reach_long_term_statistics(hass: HomeAssistant) -> None:
    entry = await setup_entry(hass)
    registry = er.async_get(hass)

    for suffix in (
        "heating-curve",
        "error-value",
        "outside-temperature",
        "wind-speed",
        "implied-curve-coefficient",
    ):
        entity = registry.async_get(entity_id_of(hass, entry, suffix))
        assert entity is not None
        assert entity.capabilities == {"state_class": "measurement"}

    for suffix in ("seasonal-curve-coefficient", "heating-efficiency"):
        entity = registry.async_get(entity_id_of(hass, entry, suffix))
        assert entity is not None
        assert "state_class" not in (entity.capabilities or {})

    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_outside_temperature_and_wind_speed_follow_their_sources(
    hass: HomeAssistant,
) -> None:
    hass.states.async_set(WIND, "10", {"unit_of_measurement": "m/s"})
    entry = await setup_entry(hass, {CONF_WIND_SENSOR_ENTITY_ID: WIND})
    climate = entry.runtime_data.climate

    await climate.async_control_heating_loop()
    climate.async_write_ha_state()
    await hass.async_block_till_done()

    outside = hass.states.get(entity_id_of(hass, entry, "outside-temperature"))
    wind = hass.states.get(entity_id_of(hass, entry, "wind-speed"))
    assert outside is not None
    assert outside.state == "5.0"
    assert wind is not None
    assert wind.state == "36.0"
    assert wind.attributes["source"] == WIND
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_recommendation_sensor_is_a_translated_enum(hass: HomeAssistant) -> None:
    entry = await setup_entry(hass)

    state = hass.states.get(entity_id_of(hass, entry, "heating-curve-recommendation"))
    assert state is not None
    assert state.state == HeatingCurveRecommendation.INSUFFICIENT_SAMPLES
    assert state.attributes["options"] == [item.value for item in HeatingCurveRecommendation]
    assert state.attributes["sample_count"] == 0
    assert (
        state.attributes["current_coefficient"]
        == entry.runtime_data.climate.heating_curve.coefficient
    )

    translated = json.loads(TRANSLATIONS.read_text())["entity"]["sensor"][
        "heating_curve_recommendation"
    ]["state"]
    assert set(translated) == {item.value for item in HeatingCurveRecommendation}
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_seasonal_sensor_shows_how_much_data_it_still_needs(hass: HomeAssistant) -> None:
    entry = await setup_entry(hass)

    state = hass.states.get(entity_id_of(hass, entry, "seasonal-curve-coefficient"))

    assert state is not None
    assert state.state == "unknown"
    assert state.attributes["hours"] == 0
    assert state.attributes["minimum_hours"] == 48
    assert state.attributes["minimum_days"] == 5
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_the_implied_coefficient_sensor_keeps_the_last_measurement(
    hass: HomeAssistant,
) -> None:
    mock_restore_cache(
        hass,
        [
            State(
                "sensor.mock_title_implied_curve_coefficient",
                "unknown",
                {"last_value": 2.7, "last_measured_at": "2026-01-01T10:00:00+00:00"},
            )
        ],
    )
    entry = await setup_entry(hass)

    state = hass.states.get(entity_id_of(hass, entry, "implied-curve-coefficient"))

    assert state is not None
    assert state.state == "unknown"
    assert state.attributes["last_value"] == 2.7
    assert state.attributes["last_measured_at"] == "2026-01-01T10:00:00+00:00"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_removing_the_entry_deletes_the_advisor_storage(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    for name in ("curve_advisor", "wind_sensitivity"):
        hass_storage[f"{DOMAIN}.sat.{name}"] = {
            "version": 1,
            "key": f"{DOMAIN}.sat.{name}",
            "data": {},
        }
    entry = MockConfigEntry(domain=DOMAIN, entry_id="sat", data=DEFAULT_USER_DATA)
    entry.add_to_hass(hass)
    hass.states.async_set(INSIDE, "20.9")
    hass.states.async_set(OUTSIDE, "5.0")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    assert f"{DOMAIN}.sat.curve_advisor" not in hass_storage
    assert f"{DOMAIN}.sat.wind_sensitivity" not in hass_storage


async def test_the_wind_of_samples_recorded_without_it_is_filled_in_from_statistics(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await setup_entry(hass)
    climate = entry.runtime_data.climate
    now = await heat_steadily(climate, entry.runtime_data.coordinator)
    climate._record_curve_advice_sample(now)
    reading = WindReading(speed=18.0, entity_id=WIND)

    async def hourly(_hass: HomeAssistant, _start: float) -> dict[float, WindReading]:
        return {WindHistory.hour(now): reading}

    monkeypatch.setattr(climate._wind_history, "async_hourly", hourly)

    await climate._async_backfill_curve_advisor_wind(datetime.now(tz=UTC))

    assert climate.curve_advisor.first_timestamp_without_wind is None


async def test_the_control_loop_feeds_the_advisor(hass: HomeAssistant) -> None:
    entry = await setup_entry(hass)
    climate = entry.runtime_data.climate
    await heat_steadily(climate, entry.runtime_data.coordinator)

    await climate.async_control_heating_loop()

    assert climate.curve_advisor.advice.sample_count == 1
