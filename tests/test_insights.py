"""Tests for the heating curve advisor hooks of the climate and the insight sensors."""

import json
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from homeassistant.components.climate import HVACMode
from homeassistant.core import State
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_system import METRIC_SYSTEM, US_CUSTOMARY_SYSTEM
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
    mock_restore_cache,
)

from custom_components.sat.climate import SatClimate
from custom_components.sat.const import (
    CONF_ROOMS,
    CONF_WIND_SENSOR_ENTITY_ID,
    DOMAIN,
    HeatingCurveRecommendation,
)
from custom_components.sat.coordinator import DeviceState
from custom_components.sat.wind import WindHistory, WindReading, wind_hour
from tests.const import DEFAULT_USER_DATA

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from freezegun.api import FrozenDateTimeFactory
    from homeassistant.core import HomeAssistant
    from homeassistant.util.unit_system import UnitSystem

    from custom_components.sat.fake import SatFakeCoordinator

INSIDE = "sensor.test_inside_sensor"
OUTSIDE = "sensor.test_outside_sensor"
WIND = "sensor.test_wind_sensor"
BEDROOM = "climate.bedroom"
STEADY_TICK_SECONDS = 301
STEADY_TICKS = 6
TRANSLATIONS = Path(__file__).parents[1] / "custom_components/sat/translations/en.json"


type Blocker = Callable[
    [HomeAssistant, SatClimate, SatFakeCoordinator, pytest.MonkeyPatch], Awaitable[None]
]


async def setup_entry(
    hass: HomeAssistant,
    options: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None,
) -> MockConfigEntry:
    hass.states.async_set(INSIDE, "20.9")
    hass.states.async_set(OUTSIDE, "5.0")
    hass.states.async_set("sun.sun", "below_horizon", {"elevation": -10.0})

    entry = MockConfigEntry(
        domain=DOMAIN, data={**DEFAULT_USER_DATA, **(data or {})}, options=options or {}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    return entry


async def tick(
    climate: SatClimate,
    freezer: FrozenDateTimeFactory,
    seconds: float = STEADY_TICK_SECONDS,
    *,
    flame_out: SatFakeCoordinator | None = None,
) -> None:
    """Run one control loop; the loop turns the heater back on, so the flame is cut before it."""
    freezer.tick(timedelta(seconds=seconds))
    if flame_out is not None:
        await flame_out.async_set_heater_state(DeviceState.OFF)

    await climate.async_control_heating_loop()


async def heat_steadily(
    climate: SatClimate,
    coordinator: SatFakeCoordinator,
    freezer: FrozenDateTimeFactory,
    *,
    burning: bool = True,
) -> None:
    """Heat while the room holds its target, until one control loop short of the first sample."""
    flame_out = None if burning else coordinator

    if flame_out is not None:
        await flame_out.async_set_heater_state(DeviceState.OFF)
    await climate.async_set_target_temperature(21.0)

    if flame_out is not None:
        await flame_out.async_set_heater_state(DeviceState.OFF)
    await climate.async_set_hvac_mode(HVACMode.HEAT)

    if flame_out is not None:
        await flame_out.async_set_heater_state(DeviceState.OFF)
    await climate.async_control_heating_loop()

    for _ in range(STEADY_TICKS - 1):
        await tick(climate, freezer, flame_out=flame_out)

    assert climate.curve_advisor.advice.sample_count == 0


def entity_id_of(hass: HomeAssistant, entry: MockConfigEntry, suffix: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}-{suffix}"
    )
    assert entity_id is not None

    return entity_id


async def test_steady_heating_records_a_sample_and_implies_a_coefficient(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_entry(hass)
    climate = entry.runtime_data.climate
    await heat_steadily(climate, entry.runtime_data.coordinator, freezer)

    await tick(climate, freezer)

    shape = climate.heating_curve.shape
    assert shape is not None
    assert climate.curve_advisor.advice.sample_count == 1
    assert climate.implied_curve_coefficient == pytest.approx(
        climate.heating_curve.coefficient + 4 * climate.pid.integral / shape, abs=0.01
    )
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_unloading_saves_every_recorded_sample(
    hass: HomeAssistant, hass_storage: dict[str, Any], freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_entry(hass)
    climate = entry.runtime_data.climate
    await heat_steadily(climate, entry.runtime_data.coordinator, freezer)

    await tick(climate, freezer)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    await tick(climate, freezer)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert len(hass_storage[f"{DOMAIN}.{entry.entry_id}.curve_advisor"]["data"]["samples"]) == 2


async def test_clearing_the_advisor_drops_the_saved_samples(
    hass: HomeAssistant, hass_storage: dict[str, Any], freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_entry(hass)
    climate = entry.runtime_data.climate
    await heat_steadily(climate, entry.runtime_data.coordinator, freezer)
    await tick(climate, freezer)
    assert climate.curve_advisor.advice.sample_count == 1

    await hass.services.async_call(
        DOMAIN, "clear_curve_advisor", {"entity_id": climate.entity_id}, blocking=True
    )
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert climate.curve_advisor.advice.sample_count == 0
    assert hass_storage[f"{DOMAIN}.{entry.entry_id}.curve_advisor"]["data"]["samples"] == []
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_steady_sampling_saves_while_running(
    hass: HomeAssistant, hass_storage: dict[str, Any], freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_entry(hass)
    climate = entry.runtime_data.climate
    await heat_steadily(climate, entry.runtime_data.coordinator, freezer)

    for _ in range(20):
        await tick(climate, freezer)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()

    assert hass_storage[f"{DOMAIN}.{entry.entry_id}.curve_advisor"]["data"]["samples"]
    assert await hass.config_entries.async_unload(entry.entry_id)


async def room_has_not_held_its_target(
    hass: HomeAssistant,
    _climate: SatClimate,
    _coordinator: SatFakeCoordinator,
    _monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass.states.async_set(INSIDE, "20.4")


async def target_just_changed(
    hass: HomeAssistant,
    climate: SatClimate,
    _coordinator: SatFakeCoordinator,
    _monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass.states.async_set(INSIDE, "21.4")
    await climate.async_set_target_temperature(21.5)


async def sun_is_up(
    hass: HomeAssistant,
    _climate: SatClimate,
    _coordinator: SatFakeCoordinator,
    _monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass.states.async_set("sun.sun", "above_horizon", {"elevation": 5.0})


async def hot_water_runs(
    _hass: HomeAssistant,
    _climate: SatClimate,
    coordinator: SatFakeCoordinator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(type(coordinator), "hot_water_active", property(lambda _self: True))


async def integral_is_clamped(
    _hass: HomeAssistant,
    climate: SatClimate,
    _coordinator: SatFakeCoordinator,
    _monkeypatch: pytest.MonkeyPatch,
) -> None:
    curve = climate.heating_curve.value
    assert curve is not None
    climate.pid._integral = curve


async def heating_is_off(
    _hass: HomeAssistant,
    climate: SatClimate,
    _coordinator: SatFakeCoordinator,
    _monkeypatch: pytest.MonkeyPatch,
) -> None:
    await climate.async_set_hvac_mode(HVACMode.OFF)


@pytest.mark.parametrize(
    "block",
    [
        room_has_not_held_its_target,
        target_just_changed,
        sun_is_up,
        hot_water_runs,
        integral_is_clamped,
        heating_is_off,
    ],
    ids=lambda block: block.__name__,
)
async def test_no_sample_while_the_curve_cannot_be_judged(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    monkeypatch: pytest.MonkeyPatch,
    block: Blocker,
) -> None:
    entry = await setup_entry(hass)
    climate = entry.runtime_data.climate
    coordinator = entry.runtime_data.coordinator
    await heat_steadily(climate, coordinator, freezer)
    await block(hass, climate, coordinator, monkeypatch)

    await tick(climate, freezer)

    assert climate.curve_advisor.advice.sample_count == 0


async def test_no_sample_while_the_boiler_never_burned(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_entry(hass)
    climate = entry.runtime_data.climate
    coordinator = entry.runtime_data.coordinator
    await heat_steadily(climate, coordinator, freezer, burning=False)

    await tick(climate, freezer, flame_out=coordinator)

    assert climate.curve_advisor.advice.sample_count == 0


async def test_a_sample_is_recorded_without_a_sun_entity(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_entry(hass)
    climate = entry.runtime_data.climate
    await heat_steadily(climate, entry.runtime_data.coordinator, freezer)
    hass.states.async_remove("sun.sun")

    await tick(climate, freezer)

    assert climate.curve_advisor.advice.sample_count == 1


async def test_no_sample_once_the_boiler_has_stopped_burning_for_a_whole_cycle(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_entry(hass)
    climate = entry.runtime_data.climate
    coordinator = entry.runtime_data.coordinator
    await heat_steadily(climate, coordinator, freezer)

    await tick(climate, freezer)
    await tick(climate, freezer, 120, flame_out=coordinator)

    assert climate.curve_advisor.advice.sample_count == 2

    for _ in range(int(climate.pwm.maximum_cycle_seconds // 120) + 1):
        await tick(climate, freezer, 120, flame_out=coordinator)

    sample_count = climate.curve_advisor.advice.sample_count
    assert sample_count > 2

    await tick(climate, freezer, 120, flame_out=coordinator)
    await tick(climate, freezer, 120, flame_out=coordinator)

    assert climate.curve_advisor.advice.sample_count == sample_count


async def heat_for_a_bedroom(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> SatClimate:
    """Heat while the bedroom, not the main room, has the largest error."""
    hass.states.async_set(
        BEDROOM, HVACMode.HEAT, {"temperature": 20.0, "current_temperature": 19.8}
    )
    entry = await setup_entry(hass, data={CONF_ROOMS: [BEDROOM]})
    climate = entry.runtime_data.climate
    assert isinstance(climate, SatClimate)
    await heat_steadily(climate, entry.runtime_data.coordinator, freezer)

    assert climate.max_error.entity_id == BEDROOM

    return climate


async def test_a_sample_is_recorded_while_a_secondary_room_that_held_its_target_drives(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    climate = await heat_for_a_bedroom(hass, freezer)

    await tick(climate, freezer)

    assert climate.curve_advisor.advice.sample_count == 1


async def test_a_sample_records_the_integral_not_the_proportional_term(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    climate = await heat_for_a_bedroom(hass, freezer)
    climate.pid.restore(State(climate.entity_id, HVACMode.HEAT, {"integral": 4.0}))

    await tick(climate, freezer)

    assert climate.max_error.value == pytest.approx(0.2)
    assert climate.pid.output > climate.pid.integral + 1
    assert climate.curve_advisor.advice.median_correction == pytest.approx(4.0)


async def test_no_sample_while_the_driving_room_has_no_reading(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    climate = await heat_for_a_bedroom(hass, freezer)
    hass.states.async_set(
        BEDROOM, HVACMode.HEAT, {"temperature": 20.0, "current_temperature": None}
    )
    hass.states.async_set(INSIDE, "21.3")

    await tick(climate, freezer)

    assert climate.max_error.entity_id == BEDROOM
    assert climate.max_error.current is None
    assert climate.curve_advisor.advice.sample_count == 0


@pytest.mark.parametrize("unsteady", ["history", "target", "main target"])
async def test_no_sample_while_the_driving_room_has_not_held_its_target(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, unsteady: str
) -> None:
    climate = await heat_for_a_bedroom(hass, freezer)
    if unsteady == "history":
        hass.states.async_set(
            BEDROOM, HVACMode.HEAT, {"temperature": 20.0, "current_temperature": 19.2}
        )
    elif unsteady == "target":
        hass.states.async_set(
            BEDROOM, HVACMode.HEAT, {"temperature": 20.5, "current_temperature": 20.3}
        )
    else:
        hass.states.async_set(INSIDE, "21.4")
        await climate.async_set_target_temperature(21.5)

    await tick(climate, freezer)

    assert climate.max_error.entity_id == BEDROOM
    assert climate.curve_advisor.advice.sample_count == 0


async def test_the_implied_coefficient_is_unknown_once_the_control_loop_stops_measuring(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_entry(hass)
    climate = entry.runtime_data.climate
    await heat_steadily(climate, entry.runtime_data.coordinator, freezer)
    await tick(climate, freezer)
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


@pytest.mark.parametrize(
    ("unit_system", "state", "unit"),
    [(METRIC_SYSTEM, "5.0", "\N{DEGREE SIGN}C"), (US_CUSTOMARY_SYSTEM, "41.0", "\N{DEGREE SIGN}F")],
)
async def test_outside_temperature_keeps_the_unit_of_its_source(
    hass: HomeAssistant, unit_system: UnitSystem, state: str, unit: str
) -> None:
    hass.config.units = unit_system
    hass.states.async_set(INSIDE, "69.0")
    hass.states.async_set(OUTSIDE, state)
    entry = MockConfigEntry(domain=DOMAIN, data=DEFAULT_USER_DATA)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    outside = hass.states.get(entity_id_of(hass, entry, "outside-temperature"))

    assert outside is not None
    assert outside.state == state
    assert outside.attributes["unit_of_measurement"] == unit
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


async def test_removing_the_entry_deletes_what_the_insights_stored(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    names = ("curve_advisor", "wind_sensitivity", "room_balance", "preheat")
    for name in names:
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

    assert [name for name in names if f"{DOMAIN}.sat.{name}" in hass_storage] == []


async def test_the_wind_of_samples_recorded_without_it_is_filled_in_from_statistics(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await setup_entry(hass)
    climate = entry.runtime_data.climate
    await heat_steadily(climate, entry.runtime_data.coordinator, freezer)
    await tick(climate, freezer)
    recorded_at = climate.curve_advisor.first_timestamp_without_wind
    assert recorded_at is not None
    reading = WindReading(speed=18.0, entity_id=WIND)

    async def hourly(
        _self: WindHistory, _hass: HomeAssistant, _start: float
    ) -> dict[float, WindReading]:
        return {wind_hour(recorded_at): reading}

    monkeypatch.setattr(WindHistory, "async_hourly", hourly)

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=1))
    await hass.async_block_till_done()

    assert climate.curve_advisor.first_timestamp_without_wind is None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_the_control_loop_tracks_the_target_of_each_room(hass: HomeAssistant) -> None:
    hass.states.async_set(
        BEDROOM, HVACMode.HEAT, {"temperature": 20.0, "current_temperature": 19.8}
    )
    entry = await setup_entry(hass, data={CONF_ROOMS: [BEDROOM]})
    climate = entry.runtime_data.climate
    await climate.async_set_target_temperature(21.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    area = climate.areas.get(BEDROOM)
    assert area is not None

    await climate.async_control_heating_loop()
    first_changed_at = area.target_changed_at
    await climate.async_control_heating_loop()

    assert first_changed_at is not None
    assert area.target_changed_at == first_changed_at
    assert area.error_history.holds_target() is False

    area.target_changed_at = 0.0
    hass.states.async_set(
        BEDROOM, HVACMode.HEAT, {"temperature": 22.0, "current_temperature": 19.8}
    )
    await climate.async_control_heating_loop()

    assert area.target_changed_at is not None
    assert area.target_changed_at > 0.0
