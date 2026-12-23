"""Tests for the learned recovery rates, the preheat action and the blueprint."""

import shutil
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import probatio as vol
import pytest
from homeassistant.components.climate import HVACMode
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
)

from custom_components.sat.const import (
    CONF_OUTSIDE_SENSOR_ENTITY_ID,
    CONF_RADIATORS,
    CONF_ROOMS,
    CONF_SYNC_CLIMATES_WITH_PRESET,
    DOMAIN,
)
from custom_components.sat.preheat import PreheatMonitor
from custom_components.sat.room_balance import (
    MAIN_ROOM_ID,
    BoilerObservation,
    RoomObservation,
)
from tests.const import DEFAULT_USER_DATA

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from freezegun.api import FrozenDateTimeFactory
    from homeassistant.core import HomeAssistant

    from custom_components.sat.climate import SatClimate

HOUR = 60 * 60
START = 1_700_000_000.0
INSIDE = "sensor.test_inside_sensor"
OUTSIDE = "sensor.test_outside_sensor"
BEDROOM = "climate.bedroom"
RADIATOR = "climate.radiator"
BLUEPRINT = Path(__file__).parents[1] / "blueprints/automation/sat/adaptive_preheat.yaml"

SUPPLYING = BoilerObservation(
    supplying=True, heating=True, flow_temperature=45.0, outside_temperature=6.0
)


def bedroom_at(temperature: float, target: float = 20.0) -> RoomObservation:
    return RoomObservation(
        room_id=BEDROOM,
        target=target,
        temperature=temperature,
        shortfall=round(target - temperature, 2),
    )


def recover(
    monitor: PreheatMonitor, hours: float, outside: float = 6.0, start: float = START
) -> None:
    """Warm the bedroom by 2 °C in the given time."""
    boiler = replace(SUPPLYING, outside_temperature=outside)
    monitor.observe(boiler, [bedroom_at(18.0)], start)
    monitor.observe(boiler, [bedroom_at(20.0)], start + hours * HOUR)


def test_a_rate_is_learned_from_three_recoveries() -> None:
    monitor = PreheatMonitor()

    recover(monitor, 1.0)
    recover(monitor, 2.0)
    assert monitor.rate(BEDROOM, 6.0) is None

    recover(monitor, 4.0)

    rate = monitor.rate(BEDROOM, 6.0)
    assert rate is not None
    assert rate.rate_per_hour == 1.0
    assert monitor.rate(MAIN_ROOM_ID, 6.0) is None


def test_the_rate_comes_from_the_closest_outside_temperatures() -> None:
    monitor = PreheatMonitor()
    for _ in range(3):
        recover(monitor, 1.0, outside=12.0)
        recover(monitor, 4.0, outside=-3.0)

    assert [
        rate.rate_per_hour
        for outside in (13.0, 8.0, -1.0, -20.0)
        if (rate := monitor.rate(BEDROOM, outside)) is not None
    ] == [2.0, 2.0, 0.5, 0.5]


@pytest.mark.parametrize(("hours", "episodes"), [(11.0, 1), (13.0, 0)])
def test_a_recovery_that_takes_over_half_a_day_is_not_recorded(hours: float, episodes: int) -> None:
    monitor = PreheatMonitor()

    monitor.observe(SUPPLYING, [bedroom_at(18.0)], START)
    monitor.observe(SUPPLYING, [bedroom_at(19.0)], START + (hours - 0.5) * HOUR)
    monitor.observe(SUPPLYING, [bedroom_at(20.0)], START + hours * HOUR)

    assert monitor.learned(BEDROOM).episodes == episodes


def test_recoveries_are_forgotten_after_half_a_year() -> None:
    monitor = PreheatMonitor()

    recover(monitor, 1.0)
    recover(monitor, 1.0, start=START + 100 * 24 * HOUR)
    recover(monitor, 1.0, start=START + 200 * 24 * HOUR)

    assert monitor.learned(BEDROOM).episodes == 2


def test_the_valve_closing_on_arrival_still_completes_the_recovery() -> None:
    monitor = PreheatMonitor()

    monitor.observe(SUPPLYING, [bedroom_at(18.0)], START)
    monitor.observe(replace(SUPPLYING, supplying=False), [bedroom_at(20.0)], START + HOUR)

    assert monitor.learned(BEDROOM).episodes == 1


@pytest.mark.parametrize(
    ("boiler", "room"),
    [
        (replace(SUPPLYING, supplying=False), bedroom_at(19.0)),
        (SUPPLYING, replace(bedroom_at(19.0), window_open=True)),
        (SUPPLYING, RoomObservation(room_id=BEDROOM)),
        (SUPPLYING, bedroom_at(17.4)),
        (SUPPLYING, bedroom_at(18.2, target=18.0)),
    ],
    ids=["hot water", "open window", "no reading", "cooled down", "target lowered"],
)
def test_an_interrupted_recovery_is_not_recorded(
    boiler: BoilerObservation, room: RoomObservation
) -> None:
    monitor = PreheatMonitor()

    monitor.observe(SUPPLYING, [bedroom_at(18.0)], START)
    monitor.observe(boiler, [room], START + HOUR / 2)
    monitor.observe(SUPPLYING, [replace(bedroom_at(20.0), target=room.target)], START + HOUR)

    assert monitor.learned(BEDROOM).episodes == 0


async def setup_entry(
    hass: HomeAssistant,
    options: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None,
    *,
    bedroom_target: float = 20.0,
) -> MockConfigEntry:
    hass.states.async_set(INSIDE, "18.0")
    hass.states.async_set(OUTSIDE, "6.0")
    set_bedroom(hass, 18.0, bedroom_target)

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Home",
        data={**DEFAULT_USER_DATA, CONF_ROOMS: [BEDROOM], **(data or {})},
        options=options or {},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    return entry


def set_bedroom(hass: HomeAssistant, temperature: float, target: float = 20.0) -> None:
    hass.states.async_set(
        BEDROOM, HVACMode.HEAT, {"temperature": target, "current_temperature": temperature}
    )


async def estimate(hass: HomeAssistant, **fields: str | float) -> dict[str, Any]:
    response = await hass.services.async_call(
        DOMAIN,
        "estimate_preheat",
        {"entity_id": "climate.home", **fields},
        blocking=True,
        return_response=True,
    )
    assert response is not None
    result = response["climate.home"]
    assert isinstance(result, dict)

    return result


async def test_the_control_loop_learns_a_rate_that_survives_a_reload(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_entry(hass)
    climate = entry.runtime_data.climate
    await climate.async_set_target_temperature(18.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)

    for _ in range(3):
        set_bedroom(hass, 18.0)
        await climate.async_control_heating_loop()
        freezer.tick(timedelta(hours=2))
        set_bedroom(hass, 20.0)
        await climate.async_control_heating_loop()
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}-{BEDROOM}-preheat-rate"
    )
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == "1.0"
    assert state.attributes["unit_of_measurement"] == "°C/h"
    assert state.attributes["bands"] == [
        {
            "minimum_temperature": 5,
            "maximum_temperature": 10,
            "episodes": 3,
            "rate_per_hour": 1.0,
        }
    ]
    assert await hass.config_entries.async_unload(entry.entry_id)


async def hot_water_runs(
    _hass: HomeAssistant, climate: SatClimate, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(type(climate.coordinator), "hot_water_active", property(lambda _self: True))


async def heating_is_off(
    _hass: HomeAssistant, climate: SatClimate, _monkeypatch: pytest.MonkeyPatch
) -> None:
    await climate.async_set_hvac_mode(HVACMode.OFF)


async def inputs_are_missing(
    hass: HomeAssistant, _climate: SatClimate, _monkeypatch: pytest.MonkeyPatch
) -> None:
    hass.states.async_set(OUTSIDE, "unavailable")


async def valves_are_closed(
    hass: HomeAssistant, _climate: SatClimate, _monkeypatch: pytest.MonkeyPatch
) -> None:
    hass.states.async_set(RADIATOR, HVACMode.HEAT, {"hvac_action": "idle"})
    hass.states.async_set(
        BEDROOM,
        HVACMode.HEAT,
        {"hvac_action": "idle", "temperature": 20.0, "current_temperature": 18.0},
    )


async def nothing_happens(
    _hass: HomeAssistant, _climate: SatClimate, _monkeypatch: pytest.MonkeyPatch
) -> None:
    pass


@pytest.mark.parametrize(
    ("interrupt", "episodes"),
    [
        (nothing_happens, 1),
        (hot_water_runs, 0),
        (heating_is_off, 0),
        (inputs_are_missing, 0),
        (valves_are_closed, 0),
    ],
    ids=lambda value: value.__name__ if callable(value) else None,
)
async def test_the_control_loop_drops_a_recovery_the_boiler_did_not_supply(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    monkeypatch: pytest.MonkeyPatch,
    interrupt: Callable[[HomeAssistant, SatClimate, pytest.MonkeyPatch], Awaitable[None]],
    episodes: int,
) -> None:
    hass.states.async_set(RADIATOR, HVACMode.HEAT, {"hvac_action": "heating"})
    entry = await setup_entry(hass, data={CONF_RADIATORS: [RADIATOR]})
    climate = entry.runtime_data.climate
    await climate.async_set_hvac_mode(HVACMode.HEAT, cascade=False)
    await climate.async_control_heating_loop()

    freezer.tick(timedelta(hours=1))
    with monkeypatch.context() as patch:
        await interrupt(hass, climate, patch)
        await climate.async_control_heating_loop()

    freezer.tick(timedelta(hours=1))
    hass.states.async_set(OUTSIDE, "6.0")
    hass.states.async_set(RADIATOR, HVACMode.HEAT, {"hvac_action": "heating"})
    set_bedroom(hass, 20.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT, cascade=False)
    await climate.async_control_heating_loop()

    assert climate.preheat.learned(BEDROOM).episodes == episodes
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_the_main_room_learns_nothing_from_a_backup_reading(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    radiator = {"hvac_action": "heating", "current_temperature": 18.0}
    hass.states.async_set(RADIATOR, HVACMode.HEAT, radiator)
    entry = await setup_entry(hass, data={CONF_RADIATORS: [RADIATOR]})
    climate = entry.runtime_data.climate
    hass.states.async_set(INSIDE, "unavailable")
    await climate.async_set_target_temperature(21.0, cascade=False)
    await climate.async_set_hvac_mode(HVACMode.HEAT, cascade=False)
    await climate.async_control_heating_loop()
    freezer.tick(timedelta(minutes=3))
    await climate.async_control_heating_loop()

    freezer.tick(timedelta(hours=1))
    hass.states.async_set(RADIATOR, HVACMode.HEAT, {**radiator, "current_temperature": 21.0})
    await climate.async_control_heating_loop()

    assert climate.native_current_temperature == 21.0
    assert climate.preheat.learned(MAIN_ROOM_ID).episodes == 0
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_an_estimate_gives_the_start_time_for_a_room(hass: HomeAssistant) -> None:
    entry = await setup_entry(hass)
    for _ in range(3):
        recover(entry.runtime_data.climate.preheat, 2.0)
    ready = dt_util.now().replace(microsecond=0) + timedelta(hours=8)

    result = await estimate(
        hass, room=BEDROOM, target_temperature=20.0, ready_time=ready.isoformat()
    )

    # 2 °C at 1 °C/h, with a 10% margin
    assert result["lead_minutes"] == 132
    assert datetime.fromisoformat(result["start_time"]) == ready - timedelta(minutes=132)
    assert result["forecast_used"] is False
    assert result["outside_temperature"] == 6.0


async def test_the_start_time_is_right_across_a_clock_change(hass: HomeAssistant) -> None:
    await hass.config.async_set_time_zone("Europe/Amsterdam")
    entry = await setup_entry(hass)
    for _ in range(3):
        recover(entry.runtime_data.climate.preheat, 5.0)

    result = await estimate(
        hass, room=BEDROOM, target_temperature=20.0, ready_time="2027-03-28 07:00:00"
    )

    # The clock skips from 02:00 to 03:00 within the 5.5 hours
    assert result["lead_minutes"] == 330
    assert result["start_time"] == "2027-03-28T00:30:00+01:00"


async def test_an_estimate_is_open_until_a_rate_is_learned(hass: HomeAssistant) -> None:
    await setup_entry(hass)

    result = await estimate(hass, target_temperature=21.0)

    assert result["episodes"] == 0
    assert result["lead_minutes"] is None
    assert result["start_time"] is None


async def test_an_estimate_uses_the_forecast_closest_to_the_ready_time(
    hass: HomeAssistant,
) -> None:
    ready = dt_util.now().replace(microsecond=0) + timedelta(hours=8)
    async_mock_service(
        hass,
        "weather",
        "get_forecasts",
        response={
            "weather.home": {
                "forecast": [
                    {"datetime": (ready - timedelta(hours=2)).isoformat(), "temperature": 9.0},
                    {"datetime": ready.isoformat(), "temperature": -3.0},
                ]
            }
        },
        supports_response=SupportsResponse.ONLY,
    )
    entry = await setup_entry(hass, data={CONF_OUTSIDE_SENSOR_ENTITY_ID: [OUTSIDE, "weather.home"]})
    for _ in range(3):
        recover(entry.runtime_data.climate.preheat, 1.0, outside=6.0)
        recover(entry.runtime_data.climate.preheat, 4.0, outside=-3.0)

    result = await estimate(
        hass, room=BEDROOM, target_temperature=20.0, ready_time=ready.isoformat()
    )

    assert result["forecast_used"] is True
    assert result["outside_temperature"] == -3.0
    assert result["rate_per_hour"] == 0.5


async def test_an_estimate_falls_back_to_the_current_temperature_without_a_forecast(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    async_mock_service(
        hass,
        "weather",
        "get_forecasts",
        supports_response=SupportsResponse.ONLY,
        raise_exception=HomeAssistantError("no hourly forecast"),
    )
    await setup_entry(hass, data={CONF_OUTSIDE_SENSOR_ENTITY_ID: [OUTSIDE, "weather.home"]})
    ready = (dt_util.now() + timedelta(hours=8)).isoformat()

    for _ in range(2):
        result = await estimate(hass, target_temperature=21.0, ready_time=ready)

    assert result["forecast_used"] is False
    assert result["outside_temperature"] == 6.0
    assert caplog.text.count("Unable to read the hourly forecast of weather.home") == 1


@pytest.mark.parametrize(("synced", "target"), [(True, 21.5), (False, 18.0)])
async def test_the_home_preset_means_the_rooms_own_target_only_when_synced(
    hass: HomeAssistant, synced: bool, target: float
) -> None:
    await setup_entry(hass, {CONF_SYNC_CLIMATES_WITH_PRESET: synced}, bedroom_target=21.5)

    result = await estimate(hass, room=BEDROOM, preset="home")

    assert result["target_temperature"] == target


@pytest.mark.parametrize(
    ("fields", "error"),
    [
        ({}, ServiceValidationError),
        ({"target_temperature": 20.0, "room": "climate.other"}, ServiceValidationError),
        ({"preset": "boost"}, vol.Invalid),
    ],
    ids=["no target", "unknown room", "unknown preset"],
)
async def test_an_estimate_rejects_a_request_it_cannot_answer(
    hass: HomeAssistant, fields: dict[str, Any], error: type[Exception]
) -> None:
    await setup_entry(hass)

    with pytest.raises(error):
        await estimate(hass, **fields)


async def add_blueprint_automation(
    hass: HomeAssistant, hass_config_dir: str, inputs: dict[str, Any]
) -> None:
    folder = Path(hass_config_dir) / "blueprints/automation/sat"
    folder.mkdir(parents=True, exist_ok=True)
    shutil.copy(BLUEPRINT, folder)
    assert await async_setup_component(
        hass,
        "automation",
        {
            "automation": {
                "use_blueprint": {
                    "path": "sat/adaptive_preheat.yaml",
                    "input": {"climate_entity": "climate.home", **inputs},
                }
            }
        },
    )
    await hass.async_block_till_done()


async def run_at(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, hour: int, minute: int
) -> None:
    freezer.move_to(dt_util.now().replace(hour=hour, minute=minute, second=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def stop_automation(hass: HomeAssistant) -> None:
    await hass.services.async_call(
        "automation", "turn_off", {"entity_id": "automation.automation_0"}, blocking=True
    )


@pytest.mark.parametrize(
    ("inputs", "current_target", "target", "preset"),
    [
        ({"target_temperature": 19.0, "fallback_rate": 0.5}, 16.0, 19.0, "none"),
        ({"preset": "comfort", "fallback_rate": 1.0}, 16.0, 20.0, "comfort"),
        ({"preset": "comfort", "fallback_rate": 1.0}, 20.0, 20.0, "comfort"),
        (
            {"calendar_entity": "calendar.work", "target_temperature": 19.0, "fallback_rate": 0.5},
            16.0,
            19.0,
            "none",
        ),
    ],
    ids=["target", "preset", "preset at the same target", "calendar"],
)
async def test_the_blueprint_starts_heating_once_the_lead_time_is_reached(
    hass: HomeAssistant,
    hass_config_dir: str,
    freezer: FrozenDateTimeFactory,
    inputs: dict[str, Any],
    current_target: float,
    target: float,
    preset: str,
) -> None:
    # A Monday
    freezer.move_to(datetime(2026, 12, 21, 3, 0, 1, tzinfo=dt_util.get_default_time_zone()))
    ready_time = "12:00:00" if "calendar_entity" in inputs else "07:00:00"
    hass.states.async_set("calendar.work", "off", {"start_time": "2026-12-21 07:00:00"})
    entry = await setup_entry(hass)
    climate = entry.runtime_data.climate
    await climate.async_set_target_temperature(current_target)
    await add_blueprint_automation(hass, hass_config_dir, {"ready_time": ready_time, **inputs})

    # Each takes two hours from 18 °C at its fallback rate
    await run_at(hass, freezer, 4, 55)
    assert climate.native_target_temperature == current_target
    assert climate.preset_mode == "none"

    await run_at(hass, freezer, 5, 0)
    assert climate.native_target_temperature == target
    assert climate.preset_mode == preset
    await stop_automation(hass)


@pytest.mark.parametrize(
    ("inputs", "bedroom_target", "started_at"),
    [
        ({}, 17.0, (4, 50)),
        ({"target_temperature": 18.0}, 17.0, (6, 55)),
        ({}, 22.0, None),
        ({"weekdays": ["tue"]}, 17.0, None),
        ({"calendar_entity": "calendar.work"}, 17.0, None),
    ],
    ids=["learned rate", "still warm", "higher target", "other weekday", "no calendar event"],
)
async def test_the_blueprint_heats_a_room_in_time_and_only_when_asked(
    hass: HomeAssistant,
    hass_config_dir: str,
    freezer: FrozenDateTimeFactory,
    inputs: dict[str, Any],
    bedroom_target: float,
    started_at: tuple[int, int] | None,
) -> None:
    # A Monday
    freezer.move_to(datetime(2026, 12, 21, 3, 0, 1, tzinfo=dt_util.get_default_time_zone()))
    hass.states.async_set("calendar.work", "off")
    entry = await setup_entry(hass, bedroom_target=bedroom_target)
    # 2 °C at 1 °C/h with a 10% margin is 132 minutes
    for _ in range(3):
        recover(entry.runtime_data.climate.preheat, 2.0)
    await add_blueprint_automation(
        hass,
        hass_config_dir,
        {
            "room_entity": BEDROOM,
            "ready_time": "07:00:00",
            "target_temperature": 20.0,
            "fallback_rate": 0.1,
            **inputs,
        },
    )
    calls = async_mock_service(hass, "climate", "set_temperature")

    first_call = None
    for hour, minute in ((4, 45), (4, 50), (5, 30), (6, 50), (6, 55), (7, 0)):
        await run_at(hass, freezer, hour, minute)
        if calls and first_call is None:
            first_call = (hour, minute)

    assert first_call == started_at
    assert {(call.data["entity_id"][0], call.data["temperature"]) for call in calls} == (
        {(BEDROOM, inputs.get("target_temperature", 20.0))} if started_at is not None else set()
    )
    await stop_automation(hass)
