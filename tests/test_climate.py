"""The tests for the climate component."""

from datetime import timedelta
from typing import TYPE_CHECKING, Any

import pytest
from homeassistant.components.climate import PRESET_AWAY, HVACMode
from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN
from homeassistant.components.template import DOMAIN as TEMPLATE_DOMAIN
from homeassistant.core import State
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
    mock_restore_cache,
)

from custom_components.sat.config_flow import SatFlowHandler
from custom_components.sat.const import (
    CONF_AUTOMATIC_GAINS,
    CONF_DERIVATIVE,
    CONF_FORCE_PULSE_WIDTH_MODULATION,
    CONF_HEATING_CURVE_COEFFICIENT,
    CONF_HEATING_SYSTEM,
    CONF_INTEGRAL,
    CONF_MAXIMUM_SETPOINT,
    CONF_MINIMUM_SETPOINT,
    CONF_MODE,
    CONF_OUTSIDE_SENSOR_ENTITY_ID,
    CONF_PROPORTIONAL,
    CONF_RADIATORS,
    CONF_ROOM_TOLERANCE,
    CONF_ROOMS,
    CONF_THERMOSTAT,
    DOMAIN,
    HEATING_SYSTEM_RADIATORS,
    HEATING_SYSTEM_UNDERFLOOR,
    MODE_FAKE,
    PWMStatus,
)
from custom_components.sat.errors import Error
from tests.const import DEFAULT_USER_DATA

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from freezegun.api import FrozenDateTimeFactory
    from homeassistant.core import HomeAssistant

    from custom_components.sat.climate import SatClimate
    from custom_components.sat.fake import SatFakeCoordinator


@pytest.mark.parametrize(
    *[
        "domains, data, options, config",
        [
            (
                [(TEMPLATE_DOMAIN, 1)],
                {
                    CONF_MODE: MODE_FAKE,
                    CONF_HEATING_SYSTEM: HEATING_SYSTEM_RADIATORS,
                    CONF_MINIMUM_SETPOINT: 57,
                },
                {
                    CONF_HEATING_CURVE_COEFFICIENT: 1.8,
                    CONF_FORCE_PULSE_WIDTH_MODULATION: True,
                    CONF_MAXIMUM_SETPOINT: 75,
                },
                {
                    TEMPLATE_DOMAIN: [
                        {
                            SENSOR_DOMAIN: [
                                {
                                    "name": "test_inside_sensor",
                                    "state": "{{ 20.9 | float }}",
                                },
                                {
                                    "name": "test_outside_sensor",
                                    "state": "{{ 9.9 | float }}",
                                },
                            ]
                        },
                    ],
                },
            )
        ],
    ]
)
async def test_scenario_1(
    climate: SatClimate,
    coordinator: SatFakeCoordinator,
) -> None:
    await coordinator.async_set_boiler_temperature(57)
    await climate.async_set_target_temperature(21.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    climate.schedule_control_heating_loop(force=True)

    assert climate.setpoint == 57
    assert climate.heating_curve.value == 32.2

    assert climate.pulse_width_modulation_enabled
    assert climate.pwm is not None
    assert climate.pwm.last_duty_cycle_percentage == 23.83
    assert climate.pwm.duty_cycle == (285, 914)


@pytest.mark.parametrize(
    *[
        "domains, data, options, config",
        [
            (
                [(TEMPLATE_DOMAIN, 1)],
                {
                    CONF_MODE: MODE_FAKE,
                    CONF_HEATING_SYSTEM: HEATING_SYSTEM_RADIATORS,
                    CONF_MINIMUM_SETPOINT: 58,
                    CONF_MAXIMUM_SETPOINT: 75,
                },
                {
                    CONF_HEATING_CURVE_COEFFICIENT: 1.3,
                    CONF_FORCE_PULSE_WIDTH_MODULATION: True,
                },
                {
                    TEMPLATE_DOMAIN: [
                        {
                            SENSOR_DOMAIN: [
                                {
                                    "name": "test_inside_sensor",
                                    "state": "{{ 18.99 | float }}",
                                },
                                {
                                    "name": "test_outside_sensor",
                                    "state": "{{ 11.1 | float }}",
                                },
                            ]
                        },
                    ],
                },
            )
        ],
    ]
)
async def test_scenario_2(
    climate: SatClimate,
    coordinator: SatFakeCoordinator,
) -> None:
    await coordinator.async_set_boiler_temperature(58)
    await climate.async_set_target_temperature(19.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    climate.schedule_control_heating_loop(force=True)

    assert climate.setpoint == 10
    assert climate.heating_curve.value == 27.8
    assert climate.requested_setpoint == 28.0

    assert climate.pulse_width_modulation_enabled
    assert climate.pwm is not None
    assert climate.pwm.last_duty_cycle_percentage == 2.6
    assert climate.pwm.duty_cycle == (0, 2400)


@pytest.mark.parametrize(
    *[
        "domains, data, options, config",
        [
            (
                [(TEMPLATE_DOMAIN, 1)],
                {
                    CONF_MODE: MODE_FAKE,
                    CONF_HEATING_SYSTEM: HEATING_SYSTEM_RADIATORS,
                    CONF_MINIMUM_SETPOINT: 41,
                    CONF_MAXIMUM_SETPOINT: 75,
                },
                {
                    CONF_HEATING_CURVE_COEFFICIENT: 0.9,
                    CONF_FORCE_PULSE_WIDTH_MODULATION: True,
                },
                {
                    TEMPLATE_DOMAIN: [
                        {
                            SENSOR_DOMAIN: [
                                {
                                    "name": "test_inside_sensor",
                                    "state": "{{ 19.9 | float }}",
                                },
                                {
                                    "name": "test_outside_sensor",
                                    "state": "{{ -2.2 | float }}",
                                },
                            ]
                        },
                    ],
                },
            )
        ],
    ]
)
async def test_scenario_3(
    climate: SatClimate,
    coordinator: SatFakeCoordinator,
) -> None:
    await coordinator.async_set_boiler_temperature(41)
    await climate.async_set_target_temperature(20.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    climate.schedule_control_heating_loop(force=True)

    assert climate.setpoint == 41.0
    assert climate.heating_curve.value == 32.5
    assert climate.requested_setpoint == 34.6

    assert climate.pulse_width_modulation_enabled
    assert climate.pwm is not None
    assert climate.pwm.last_duty_cycle_percentage == 53.62
    assert climate.pwm.duty_cycle == (643, 556)


@pytest.mark.parametrize(
    ("heating_system", "kp"), [(HEATING_SYSTEM_UNDERFLOOR, 15.0), (HEATING_SYSTEM_RADIATORS, 20.0)]
)
async def test_automatic_gains_follow_the_curve_and_not_its_coefficient(
    hass: HomeAssistant, heating_system: str, kp: float
) -> None:
    hass.states.async_set("sensor.test_inside_sensor", "20.9")
    hass.states.async_set("sensor.test_outside_sensor", "9.9")

    entry = MockConfigEntry(
        domain=DOMAIN,
        version=SatFlowHandler.VERSION,
        data={
            **DEFAULT_USER_DATA,
            CONF_HEATING_SYSTEM: heating_system,
            CONF_MINIMUM_SETPOINT: 10,
            CONF_MAXIMUM_SETPOINT: 55,
        },
        options={CONF_HEATING_CURVE_COEFFICIENT: 1.8},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    climate = entry.runtime_data.climate
    climate.pid.update_reset(
        error=Error("sensor.test_inside_sensor", 0.0), heating_curve_value=30.0
    )

    assert climate.pid.kp == kp


ROOM = "climate.room"
HEATING_ROOM = {"hvac_action": "heating", "temperature": 23.0, "current_temperature": 19.0}
IDLE_RADIATOR = {"hvac_action": "idle", "temperature": 21.0, "current_temperature": 21.0}


async def setup_rooms(
    hass: HomeAssistant,
    data: dict[str, Any] | None = None,
    options: dict[str, Any] | None = None,
    version: int = 1,
) -> MockConfigEntry:
    hass.states.async_set("sensor.test_inside_sensor", "20.9")
    hass.states.async_set("sensor.test_outside_sensor", "9.9")

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**DEFAULT_USER_DATA, CONF_ROOMS: [ROOM], **(data or {})},
        options=options or {},
        version=version,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    return entry


async def test_room_turned_off_adds_no_error(hass: HomeAssistant) -> None:
    hass.states.async_set(ROOM, HVACMode.OFF, {"temperature": 23.0, "current_temperature": 19.0})
    entry = await setup_rooms(hass)
    climate = entry.runtime_data.climate

    await climate.async_set_target_temperature(21.0)

    assert len(climate.areas.errors) == 0
    assert climate.max_error.entity_id == climate.entity_id
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_blocked_room_adds_no_error_and_no_open_valve(hass: HomeAssistant) -> None:
    hass.states.async_set("climate.radiator", HVACMode.HEAT, IDLE_RADIATOR)
    hass.states.async_set(
        ROOM, HVACMode.HEAT, {**HEATING_ROOM, "heating_blocked_by": "valve_maintenance"}
    )
    entry = await setup_rooms(hass, {CONF_RADIATORS: ["climate.radiator"]})
    climate = entry.runtime_data.climate

    await climate.async_set_target_temperature(21.0)

    assert len(climate.areas.errors) == 0
    assert climate.max_error.entity_id == climate.entity_id
    assert climate.valves_open is False
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    "blocked_by",
    [
        {},
        {"heating_blocked_by": None},
        {"heating_blocked_by": ""},
        {"heating_blocked_by": "[]"},
        {"heating_blocked_by": []},
    ],
    ids=["missing", "none", "empty", "json-empty", "empty-list"],
)
async def test_unblocked_room_keeps_its_error_and_open_valve(
    hass: HomeAssistant, blocked_by: dict[str, Any]
) -> None:
    hass.states.async_set("climate.radiator", HVACMode.HEAT, IDLE_RADIATOR)
    hass.states.async_set(ROOM, HVACMode.HEAT, {**HEATING_ROOM, **blocked_by})
    entry = await setup_rooms(hass, {CONF_RADIATORS: ["climate.radiator"]})
    climate = entry.runtime_data.climate

    assert len(climate.areas.errors) == 1
    assert climate.valves_open is True
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_unblocking_a_room_restores_its_error(hass: HomeAssistant) -> None:
    hass.states.async_set(ROOM, HVACMode.HEAT, {**HEATING_ROOM, "heating_blocked_by": "startup"})
    entry = await setup_rooms(hass)
    climate = entry.runtime_data.climate
    await climate.async_set_target_temperature(21.0)
    assert climate.max_error.entity_id == climate.entity_id

    hass.states.async_set(ROOM, HVACMode.HEAT, {**HEATING_ROOM, "heating_blocked_by": None})
    await hass.async_block_till_done()

    assert climate.max_error.entity_id == ROOM
    assert climate.pid.last_error == 4.0
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_unblocking_a_room_applies_its_demand_without_the_setpoint_filter(
    hass: HomeAssistant,
) -> None:
    hass.states.async_set(ROOM, HVACMode.HEAT, {**HEATING_ROOM, "heating_blocked_by": "startup"})
    entry = await setup_rooms(hass)
    climate = entry.runtime_data.climate
    await entry.runtime_data.coordinator.async_set_boiler_temperature(40)
    await climate.async_set_target_temperature(21.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    await climate.async_control_heating_loop()

    hass.states.async_set(ROOM, HVACMode.HEAT, {**HEATING_ROOM, "heating_blocked_by": None})
    await hass.async_block_till_done()
    await climate.async_control_heating_loop()

    assert climate._calculated_setpoint == climate.requested_setpoint
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_room_without_a_reading_gives_the_pid_no_measurement(hass: HomeAssistant) -> None:
    hass.states.async_set(ROOM, HVACMode.HEAT, {"hvac_action": "heating", "temperature": 23.0})
    entry = await setup_rooms(hass)
    climate = entry.runtime_data.climate

    error = climate.areas.errors[0]

    assert error.value == 0.0
    assert error.current is None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_missing_temperature_attributes_do_not_break_the_loop(hass: HomeAssistant) -> None:
    hass.states.async_set("climate.radiator", HVACMode.HEAT, {"current_temperature": 19.0})
    entry = await setup_rooms(
        hass,
        {CONF_RADIATORS: ["climate.radiator"], CONF_OUTSIDE_SENSOR_ENTITY_ID: ["weather.home"]},
    )
    hass.states.async_set("weather.home", "sunny", {})
    climate = entry.runtime_data.climate

    assert climate.valves_open is False
    assert climate.current_outside_temperature is None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_thermostat_without_a_setpoint_keeps_the_target(hass: HomeAssistant) -> None:
    hass.states.async_set("climate.thermostat", HVACMode.HEAT, {"temperature": 20.0})
    entry = await setup_rooms(hass, {CONF_THERMOSTAT: "climate.thermostat"})
    climate = entry.runtime_data.climate
    await climate.async_set_target_temperature(21.0)

    hass.states.async_set("climate.thermostat", HVACMode.OFF, {"temperature": None})
    await hass.async_block_till_done()

    assert climate.native_target_temperature == 21.0
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_reconnecting_thermostat_does_not_override_the_target(
    hass: HomeAssistant,
) -> None:
    hass.states.async_set("climate.thermostat", HVACMode.HEAT, {"temperature": None})
    entry = await setup_rooms(hass, {CONF_THERMOSTAT: "climate.thermostat"})
    climate = entry.runtime_data.climate
    await climate.async_set_target_temperature(22.0)

    hass.states.async_set("climate.thermostat", HVACMode.HEAT, {"temperature": 23.0})
    await hass.async_block_till_done()

    assert climate.native_target_temperature == 22.0
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_thermostat_switched_to_heat_applies_its_setpoint(hass: HomeAssistant) -> None:
    hass.states.async_set("climate.thermostat", HVACMode.AUTO, {"temperature": None})
    entry = await setup_rooms(hass, {CONF_THERMOSTAT: "climate.thermostat"})
    climate = entry.runtime_data.climate
    await climate.async_set_target_temperature(22.0)

    hass.states.async_set("climate.thermostat", HVACMode.HEAT, {"temperature": 23.0})
    await hass.async_block_till_done()

    assert climate.native_target_temperature == 23.0
    assert await hass.config_entries.async_unload(entry.entry_id)


def refresh_sensors(hass: HomeAssistant) -> None:
    hass.states.async_set("sensor.test_inside_sensor", "20.9", force_update=True)
    hass.states.async_set("sensor.test_outside_sensor", "9.9", force_update=True)


async def run_at_the_deadband_edge(
    climate: SatClimate,
    coordinator: SatFakeCoordinator,
    freezer: FrozenDateTimeFactory,
    hours: int,
) -> None:
    await coordinator.async_set_boiler_temperature(40)
    await climate.async_set_target_temperature(21.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)

    for _ in range(hours * 6):
        freezer.tick(timedelta(minutes=10))
        refresh_sensors(climate.hass)
        await climate.async_control_heating_loop()


async def test_integral_is_held_while_no_valves_are_open(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    hass.states.async_set("climate.radiator", HVACMode.HEAT, IDLE_RADIATOR)
    entry = await setup_rooms(hass, {CONF_RADIATORS: ["climate.radiator"], CONF_ROOMS: []})
    climate = entry.runtime_data.climate
    await run_at_the_deadband_edge(climate, entry.runtime_data.coordinator, freezer, hours=6)

    assert climate.max_error.value == 0.1
    assert climate.valves_open is False
    assert climate.pid.integral == 0.0

    hass.states.async_set(
        "climate.radiator", HVACMode.HEAT, {**IDLE_RADIATOR, "hvac_action": "heating"}
    )
    await hass.async_block_till_done()
    await climate.async_control_heating_loop()
    freezer.tick(timedelta(seconds=301))
    refresh_sensors(hass)
    await climate.async_control_heating_loop()

    assert climate.pid.integral == pytest.approx(climate.pid.ki * 0.1 * 301, abs=1e-3)
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("reporting", [True, False], ids=["thermostats on", "thermostats off"])
async def test_integral_falls_while_the_valves_close_over_target(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, reporting: bool
) -> None:
    mode = HVACMode.HEAT if reporting else HVACMode.OFF
    hass.states.async_set("climate.radiator", mode, IDLE_RADIATOR)
    hass.states.async_set(ROOM, mode, {"temperature": 21.0, "current_temperature": 21.15})
    entry = await setup_rooms(hass, {CONF_RADIATORS: ["climate.radiator"]})
    climate = entry.runtime_data.climate
    area = climate.areas.get(ROOM)
    assert area is not None
    await entry.runtime_data.coordinator.async_set_boiler_temperature(40)
    await climate.async_set_target_temperature(21.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    climate.pid.restore(State(climate.entity_id, HVACMode.HEAT, {"integral": 3.0}))

    ticks = 12
    for _ in range(ticks):
        freezer.tick(timedelta(minutes=10))
        hass.states.async_set("sensor.test_inside_sensor", "21.15", force_update=True)
        await climate.async_control_heating_loop()

    assert climate.valves_open is False
    assert climate.max_error.value == pytest.approx(-0.15)
    if reporting:
        fall = climate.pid.ki * 0.1 * ticks * 600
        assert climate.pid.integral == pytest.approx(3.0 - fall, abs=0.05)
        assert area.pid.integral < 0
    else:
        assert climate.pid.integral == 3.0
    assert await hass.config_entries.async_unload(entry.entry_id)


ROOMS = [f"climate.room_{index}" for index in range(4)]


def set_house(
    hass: HomeAssistant,
    living_room: float,
    rooms: list[float | None],
    *,
    heating: bool | tuple[bool, ...],
    targets: tuple[float, ...] = (21.0,) * len(ROOMS),
    tolerance: float | None = None,
    outside: float = 9.9,
) -> None:
    """Set the errors of the valveless main climate and of each room, None for no reading."""
    valves = heating if isinstance(heating, tuple) else (heating,) * len(ROOMS)
    for room, error, target, valve in zip(ROOMS, rooms, targets, valves, strict=True):
        hass.states.async_set(
            room,
            HVACMode.HEAT,
            {
                "hvac_action": "heating" if valve else "idle",
                "temperature": target,
                "current_temperature": None if error is None else round(target - error, 2),
                **({} if tolerance is None else {"tolerance": tolerance}),
            },
            force_update=True,
        )

    hass.states.async_set("sensor.test_inside_sensor", str(21.0 - living_room), force_update=True)
    hass.states.async_set("sensor.test_outside_sensor", str(outside), force_update=True)


async def setup_house(
    hass: HomeAssistant,
    options: dict[str, Any] | None = None,
    tolerance: float | None = None,
    version: int = 1,
    data: dict[str, Any] | None = None,
) -> MockConfigEntry:
    set_house(hass, -2.5, [0.0] * len(ROOMS), heating=False, tolerance=tolerance)
    hass.states.async_set("climate.radiator", HVACMode.HEAT, IDLE_RADIATOR)
    entry = await setup_rooms(
        hass,
        {CONF_RADIATORS: ["climate.radiator"], CONF_ROOMS: ROOMS, **(data or {})},
        options,
        version,
    )
    await entry.runtime_data.coordinator.async_set_boiler_temperature(40)
    await entry.runtime_data.climate.async_set_target_temperature(21.0)
    await entry.runtime_data.climate.async_set_hvac_mode(HVACMode.HEAT)

    return entry


@pytest.mark.parametrize(
    ("living_room", "rooms", "fall"),
    [
        (-2.5, [0.0, -0.1, -0.3, -0.2], 0.1),
        (-2.5, [0.0, 0.0, -0.1, -0.1], 0.05),
        (-3.0, [0.1, 0.0, 0.0, -0.1], 0.0),
        (-2.5, [0.0, -0.1, -0.1, None], 0.1),
        (0.5, [0.0, -0.1, -0.1, -0.2], 0.0),
    ],
    ids=[
        "rooms over target",
        "rooms just over target",
        "rooms on target",
        "room without a reading",
        "living room below target",
    ],
)
async def test_integral_falls_while_the_rooms_coast_over_target(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    living_room: float,
    rooms: list[float | None],
    fall: float,
) -> None:
    entry = await setup_house(hass)
    climate = entry.runtime_data.climate
    climate.pid.restore(
        State(
            climate.entity_id,
            HVACMode.HEAT,
            {"integral": 3.0, "heating_curve": climate.heating_curve.value},
        )
    )

    ticks = 12
    for _ in range(ticks):
        freezer.tick(timedelta(minutes=10))
        set_house(hass, living_room, rooms, heating=False)
        await climate.async_control_heating_loop()

    assert climate.valves_open is False
    assert climate.max_error.value == max(
        living_room, *(error for error in rooms if error is not None)
    )
    assert climate.pid.integral == pytest.approx(
        3.0 - climate.pid.ki * fall * ticks * 600, abs=0.01
    )
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_rooms_cooling_to_a_lowered_target_do_not_pull_the_integral(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_house(hass)
    climate = entry.runtime_data.climate
    climate.pid.restore(
        State(
            climate.entity_id,
            HVACMode.HEAT,
            {"integral": 3.0, "heating_curve": climate.heating_curve.value},
        )
    )
    lowered = (20.5, 20.5, 20.5, 21.0)

    async def coast(ticks: int, rooms: list[float | None]) -> None:
        for _ in range(ticks):
            freezer.tick(timedelta(minutes=10))
            set_house(hass, -2.5, rooms, heating=False, targets=lowered)
            await climate.async_control_heating_loop()

    await coast(12, [-0.1, -0.1, -0.1, 0.0])
    assert climate.pid.integral == 3.0

    await coast(1, [0.0, 0.0, 0.0, 0.0])
    reached = climate.pid.integral
    await coast(12, [-0.1, -0.1, -0.1, 0.0])

    assert climate.pid.integral == pytest.approx(
        reached - climate.pid.ki * 0.1 * 12 * 600, abs=0.01
    )
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_integral_settles_over_days_of_heating_and_coasting(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_house(hass)
    climate = entry.runtime_data.climate
    bias = 1.5

    async def hold(minutes: int, rooms: list[float | None], *, heating: bool) -> int:
        for _ in range(minutes // 10):
            freezer.tick(timedelta(minutes=10))
            set_house(hass, -2.5, rooms, heating=heating)
            await climate.async_control_heating_loop()

        return minutes

    # Each cycle a cooled room opens its valve and heats at the deadband edge, then the rooms
    # coast: over target while the integral supplies more than the house needs (bias), on
    # target and stalled a step above the band while it supplies less
    daily_peaks = []
    for _ in range(5):
        peak = climate.pid.integral
        minutes = 0

        while minutes < 24 * 60:
            if climate.pid.integral > bias:
                minutes += await hold(60, [0.1, 0.0, -0.1, -0.1], heating=True)
                minutes += await hold(120, [0.0, -0.1, -0.2, -0.3], heating=False)
            else:
                minutes += await hold(60, [0.2, 0.1, 0.0, 0.0], heating=True)
                minutes += await hold(60, [0.1, 0.0, 0.0, -0.1], heating=True)
                minutes += await hold(120, [0.1, 0.0, 0.0, -0.1], heating=False)
            peak = max(peak, climate.pid.integral)

        daily_peaks.append(peak)

    # One two-hour coast at the deadband edge rate
    swing = climate.pid.ki * 0.1 * 7200
    assert daily_peaks[1] > bias
    assert daily_peaks[-1] <= daily_peaks[2] + 0.01
    assert climate.pid.integral == pytest.approx(bias, abs=swing)
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    ("tolerance", "option", "error", "effective"),
    [
        (0.1, None, 0.1, 0.0),
        (0.1, None, 0.05, 0.0),
        (0.1, None, 0.2, 0.1),
        (0.1, None, -0.1, -0.1),
        (None, None, 0.1, 0.1),
        (0.1, 0.0, 0.1, 0.1),
        (None, 0.2, 0.3, 0.1),
    ],
    ids=[
        "at the band edge",
        "inside the band",
        "below the band",
        "over target",
        "no tolerance attribute",
        "option overrides the attribute",
        "option without an attribute",
    ],
)
async def test_room_error_ignores_the_thermostat_tolerance_band(
    hass: HomeAssistant,
    tolerance: float | None,
    option: float | None,
    error: float,
    effective: float,
) -> None:
    entry = await setup_house(hass, {CONF_ROOM_TOLERANCE: option}, tolerance=tolerance)
    climate = entry.runtime_data.climate
    set_house(hass, -2.5, [error, -0.5, -0.5, -0.5], heating=False, tolerance=tolerance)
    await hass.async_block_till_done()

    area = climate.areas.get(ROOMS[0])
    assert area is not None
    assert area.raw_error == Error(ROOMS[0], error, round(21.0 - error, 2))
    assert area.error == Error(ROOMS[0], effective, round(21.0 - error, 2))
    attributes = climate.compute_extra_state_attributes()
    assert attributes["error"] == error
    assert attributes["error_effective"] == effective
    assert attributes["error_source"] == ROOMS[0]
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_rooms_resting_in_the_tolerance_band_do_not_ratchet_the_integral(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_house(hass, tolerance=0.1)
    climate = entry.runtime_data.climate
    start = 3.0
    climate.pid.restore(
        State(
            climate.entity_id,
            HVACMode.HEAT,
            {"integral": start, "heating_curve": climate.heating_curve.value},
        )
    )

    async def hold(minutes: int, rooms: list[float | None], *, heating: bool) -> None:
        for _ in range(minutes // 10):
            freezer.tick(timedelta(minutes=10))
            set_house(hass, -2.5, rooms, heating=heating, tolerance=0.1)
            await climate.async_control_heating_loop()

    # Every three hours one room drops below the band and calls for heat until it is back on
    # target. With more supply than the house needs the heated room overshoots, otherwise it
    # settles back inside the band; the other rooms rest in the band throughout.
    daily_peaks = []
    for _ in range(4):
        peak = climate.pid.integral
        for _ in range(8):
            overshoot = climate.pid.integral > start
            await hold(10, [0.2, 0.1, 0.0, -0.1], heating=True)
            await hold(20, [0.1, 0.1, 0.0, -0.1], heating=True)
            await hold(60, [-0.1 if overshoot else 0.0, 0.1, 0.1, -0.1], heating=False)
            await hold(90, [0.0, 0.1, 0.1, -0.1], heating=False)
            peak = max(peak, climate.pid.integral)

        daily_peaks.append(peak)

    swing = climate.pid.ki * 0.1 * 3600
    assert max(daily_peaks) <= start + swing
    assert daily_peaks[-1] <= daily_peaks[0] + 0.01
    assert climate.pid.integral == pytest.approx(start, abs=swing)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_room_stuck_below_the_tolerance_band_is_learned(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_house(hass, tolerance=0.1)
    climate = entry.runtime_data.climate

    for _ in range(12):
        freezer.tick(timedelta(minutes=10))
        set_house(hass, -2.5, [0.3, 0.1, 0.0, 0.0], heating=True, tolerance=0.1)
        await climate.async_control_heating_loop()

    assert climate.valves_open is True
    assert climate.max_error.value == pytest.approx(0.2)
    assert climate.pid.integral == pytest.approx(climate.pid.ki * 0.1 * 50 * 60, abs=1e-3)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_integral_does_not_wind_up_at_the_maximum_setpoint(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await setup_house(hass)
    climate = entry.runtime_data.climate
    assert climate.heating_curve.value is not None
    climate.pid.restore(
        State(
            climate.entity_id,
            HVACMode.HEAT,
            {"integral": 3.0, "heating_curve": climate.heating_curve.value},
        )
    )
    maximum = climate.heating_curve.value + 2.0
    monkeypatch.setattr(
        type(entry.runtime_data.coordinator), "maximum_setpoint", property(lambda _self: maximum)
    )

    for _ in range(12):
        freezer.tick(timedelta(minutes=10))
        set_house(hass, -2.5, [0.1, 0.0, 0.0, 0.0], heating=True)
        await climate.async_control_heating_loop()

    assert climate.requested_setpoint >= maximum
    assert climate.pid.integral == pytest.approx(3.0, abs=1e-3)

    for _ in range(6):
        freezer.tick(timedelta(minutes=10))
        set_house(hass, -2.5, [-0.1, -0.1, -0.2, -0.2], heating=False)
        await climate.async_control_heating_loop()

    # The first coasting tick only moves the anchor off the heating period
    assert climate.pid.integral == pytest.approx(3.0 - climate.pid.ki * 0.1 * 3000, abs=1e-3)
    assert await hass.config_entries.async_unload(entry.entry_id)


IN_BAND = 0.05

# Integral only, fast enough that the flow rises by 5 °C within hours at the deadband edge
FAST_INTEGRAL = {
    CONF_AUTOMATIC_GAINS: False,
    CONF_PROPORTIONAL: "0",
    CONF_INTEGRAL: "0.005",
    CONF_DERIVATIVE: "0",
    CONF_MAXIMUM_SETPOINT: 75,
}


async def start_house(
    hass: HomeAssistant,
    integral: float = 0.0,
    options: dict[str, Any] | None = None,
) -> MockConfigEntry:
    entry = await setup_house(hass, options, tolerance=0.1)
    climate = entry.runtime_data.climate
    climate.pid.restore(
        State(
            climate.entity_id,
            HVACMode.HEAT,
            {"integral": integral, "heating_curve": climate.heating_curve.value},
        )
    )

    return entry


def house_holder(
    hass: HomeAssistant, climate: SatClimate, freezer: FrozenDateTimeFactory
) -> Callable[..., Awaitable[None]]:
    async def hold(
        minutes: int,
        rooms: list[float | None],
        heating: bool | tuple[bool, ...] = False,
        targets: tuple[float, ...] = (21.0,) * len(ROOMS),
        outside: float = 9.9,
    ) -> None:
        for _ in range(minutes // 5):
            freezer.tick(timedelta(minutes=5))
            set_house(
                hass,
                -2.5,
                rooms,
                heating=heating,
                targets=targets,
                tolerance=0.1,
                outside=outside,
            )
            await climate.async_control_heating_loop()

    return hold


ROOM_0_HEATING = (True, False, False, False)


async def test_a_dip_below_the_band_shorter_than_a_heat_up_keeps_the_integral(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await start_house(hass, integral=3.0)
    climate = entry.runtime_data.climate
    hold = house_holder(hass, climate, freezer)

    await hold(20, [0.2, IN_BAND, IN_BAND, IN_BAND], ROOM_0_HEATING)
    assert climate.valves_open is True
    assert climate.max_error.value == pytest.approx(0.1)
    await hold(60, [0.0, IN_BAND, IN_BAND, IN_BAND])

    assert climate.pid.integral == 3.0
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_dip_below_the_band_raises_the_integral_once_it_outlasts_a_heat_up(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await start_house(hass)
    climate = entry.runtime_data.climate
    hold = house_holder(hass, climate, freezer)

    await hold(45, [0.2, IN_BAND, IN_BAND, IN_BAND], ROOM_0_HEATING)
    assert climate.pid.integral == 0.0

    await hold(15, [0.2, IN_BAND, IN_BAND, IN_BAND], ROOM_0_HEATING)
    assert climate.pid.integral == pytest.approx(climate.pid.ki * 0.1 * 15 * 60, abs=1e-3)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_rooms_taking_turns_with_short_dips_keep_the_integral(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await start_house(hass, integral=3.0)
    climate = entry.runtime_data.climate
    hold = house_holder(hass, climate, freezer)

    for cycle in range(12):
        dips = [IN_BAND] * len(ROOMS)
        dips[cycle % 2] = 0.3 if cycle % 4 < 2 else 0.2
        valves = tuple(index == cycle % 2 for index in range(len(ROOMS)))
        await hold(35, dips, valves)
        await hold(85, [0.0, 0.0, IN_BAND, IN_BAND])

    assert climate.pid.integral == 3.0
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_room_that_more_flow_does_not_warm_stops_raising_the_integral(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await start_house(hass, options=FAST_INTEGRAL)
    climate = entry.runtime_data.climate
    hold = house_holder(hass, climate, freezer)
    issues = ir.async_get(hass)
    issue_id = f"unresponsive_room_{entry.entry_id}_{ROOMS[0]}"

    while not climate.compute_extra_state_attributes()["unresponsive_rooms"]:
        await hold(5, [0.2, IN_BAND, IN_BAND, IN_BAND], ROOM_0_HEATING)
        assert climate.pid.integral < 6.0

    flagged = climate.pid.integral
    assert flagged >= 5.0
    assert climate.compute_extra_state_attributes()["unresponsive_rooms"] == [ROOMS[0]]
    assert climate.max_error.value == 0.0
    assert issues.async_get_issue(DOMAIN, issue_id) is not None

    await hold(120, [0.2, IN_BAND, IN_BAND, IN_BAND], ROOM_0_HEATING)
    assert climate.pid.integral == flagged

    await hold(5, [0.1, IN_BAND, IN_BAND, IN_BAND], ROOM_0_HEATING)
    assert climate.compute_extra_state_attributes()["unresponsive_rooms"] == []
    assert issues.async_get_issue(DOMAIN, issue_id) is None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_an_unresponsive_room_is_driven_again_after_a_target_change(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await start_house(hass, options=FAST_INTEGRAL)
    climate = entry.runtime_data.climate
    hold = house_holder(hass, climate, freezer)

    while not climate.compute_extra_state_attributes()["unresponsive_rooms"]:
        await hold(5, [0.2, IN_BAND, IN_BAND, IN_BAND], ROOM_0_HEATING)
        assert climate.pid.integral < 6.0

    await hold(5, [0.2, IN_BAND, IN_BAND, IN_BAND], ROOM_0_HEATING, targets=(21.5, *(21.0,) * 3))

    assert climate.compute_extra_state_attributes()["unresponsive_rooms"] == []
    assert climate.max_error.value == pytest.approx(0.1)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_shortfall_the_rooms_slowly_recover_from_is_learned(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await start_house(hass, options=FAST_INTEGRAL)
    climate = entry.runtime_data.climate
    hold = house_holder(hass, climate, freezer)

    for error in (0.6, 0.5, 0.4, 0.3):
        await hold(150, [error] * len(ROOMS), heating=True)

    assert climate.compute_extra_state_attributes()["unresponsive_rooms"] == []
    assert climate.pid.integral > 10.0
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    ("quiet_minutes", "pulls"), [(0, True), (120, False)], ids=["just heated", "heated 2 h ago"]
)
async def test_an_overshoot_right_after_heating_pulls_the_integral(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, quiet_minutes: int, pulls: bool
) -> None:
    entry = await start_house(hass, integral=3.0)
    climate = entry.runtime_data.climate
    hold = house_holder(hass, climate, freezer)

    await hold(20, [0.1, IN_BAND, IN_BAND, IN_BAND], ROOM_0_HEATING)
    await hold(quiet_minutes, [0.0, IN_BAND, IN_BAND, IN_BAND])
    start = climate.pid.integral
    await hold(120, [-1.0, IN_BAND, IN_BAND, IN_BAND])

    assert climate.valves_open is False
    cap = climate.pid.ki * 0.1 * 120 * 60
    if pulls:
        assert start - cap - 1e-3 <= climate.pid.integral < start - cap * 0.9
    else:
        assert climate.pid.integral == start
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_room_cold_by_day_and_overshooting_by_night_does_not_ratchet_the_integral(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    # A current entry skips the migration that puts old ones on the classic gains, and that fills
    # in the minimum setpoint
    entry = await setup_house(
        hass,
        {CONF_HEATING_CURVE_COEFFICIENT: 2.2, CONF_MAXIMUM_SETPOINT: 56},
        tolerance=0.1,
        version=SatFlowHandler.VERSION,
        data={CONF_MINIMUM_SETPOINT: 10},
    )
    climate = entry.runtime_data.climate
    hold = house_holder(hass, climate, freezer)
    targets = (22.0, 22.0, 21.0, 21.0)
    others = [IN_BAND, IN_BAND, IN_BAND]

    # The office sits at 21.7 with its valve open by day and coasts up to 23.5 overnight, the
    # other rooms rest in their band
    integrals, setpoints, flagged = [], [], False
    for _ in range(4):
        for _ in range(16 * 4):
            await hold(15, [0.3, *others], ROOM_0_HEATING, targets=targets, outside=7.5)
            integrals.append(climate.pid.integral)
            setpoints.append(climate.requested_setpoint)
            flagged |= climate.compute_extra_state_attributes()["unresponsive_rooms"] == [ROOMS[0]]

        await hold(8 * 60, [-1.5, *others], targets=targets, outside=6.5)
        integrals.append(climate.pid.integral)

    assert flagged
    assert max(integrals) <= 6.0
    assert integrals[-1] <= integrals[len(integrals) // 4] + 0.01
    assert max(setpoints) < 50.0
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    ("ticks", "learned_minutes"), [(7, 0), (19, 115)], ids=["settling", "settled"]
)
async def test_a_steady_offset_after_a_target_change_is_learned_once_settled(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, ticks: int, learned_minutes: int
) -> None:
    hass.states.async_set(
        "climate.radiator", HVACMode.HEAT, {**IDLE_RADIATOR, "hvac_action": "heating"}
    )
    room = {"hvac_action": "heating", "temperature": 20.0, "current_temperature": 20.8}
    hass.states.async_set(ROOM, HVACMode.HEAT, room)
    # The proportional push on a 1.1 °C error alone would saturate the default 55 °C maximum
    entry = await setup_rooms(
        hass, {CONF_RADIATORS: ["climate.radiator"]}, {CONF_MAXIMUM_SETPOINT: 75}
    )
    climate = entry.runtime_data.climate
    area = climate.areas.get(ROOM)
    assert area is not None
    await entry.runtime_data.coordinator.async_set_boiler_temperature(40)
    await climate.async_set_target_temperature(20.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    await climate.async_set_target_temperature(22.0)
    hass.states.async_set(ROOM, HVACMode.HEAT, {**room, "temperature": 21.0})
    await hass.async_block_till_done()

    for _ in range(ticks):
        freezer.tick(timedelta(minutes=10))
        refresh_sensors(hass)
        await climate.async_control_heating_loop()

    assert climate.valves_open is True
    assert climate.max_error.value == pytest.approx(1.1)
    assert climate.pid.integral == pytest.approx(
        climate.pid.ki * 0.1 * learned_minutes * 60, abs=0.05
    )
    assert (area.pid.integral > 0) is (learned_minutes > 0)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_steady_offset_after_a_restart_is_learned_without_a_settle(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    hass.states.async_set(
        "climate.radiator", HVACMode.HEAT, {**IDLE_RADIATOR, "hvac_action": "heating"}
    )
    hass.states.async_set(
        ROOM,
        HVACMode.HEAT,
        {"hvac_action": "heating", "temperature": 21.0, "current_temperature": 20.8},
    )
    entry = await setup_rooms(hass, {CONF_RADIATORS: ["climate.radiator"]})
    climate = entry.runtime_data.climate
    area = climate.areas.get(ROOM)
    assert area is not None
    assert climate.target_temperature is not None
    inside = str(climate.target_temperature - 0.3)
    await entry.runtime_data.coordinator.async_set_boiler_temperature(40)
    await climate.async_set_hvac_mode(HVACMode.HEAT)

    for _ in range(6):
        freezer.tick(timedelta(minutes=10))
        hass.states.async_set("sensor.test_inside_sensor", inside, force_update=True)
        await climate.async_control_heating_loop()

    assert climate.pid.integral > 0
    assert area.pid.integral > 0
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_integral_is_held_while_hot_water_runs(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await setup_rooms(hass, {CONF_ROOMS: []})
    climate = entry.runtime_data.climate
    coordinator = entry.runtime_data.coordinator
    monkeypatch.setattr(type(coordinator), "hot_water_active", property(lambda _self: True))

    await run_at_the_deadband_edge(climate, coordinator, freezer, hours=2)

    assert climate.valves_open is True
    assert climate.pid.integral == 0.0
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_integral_builds_at_the_deadband_edge_with_demand(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_rooms(hass, {CONF_ROOMS: []})
    climate = entry.runtime_data.climate

    await run_at_the_deadband_edge(climate, entry.runtime_data.coordinator, freezer, hours=2)

    assert climate.pid.integral > 0
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_rooms_attribute_follows_the_room_targets(hass: HomeAssistant) -> None:
    hass.states.async_set(ROOM, HVACMode.HEAT, {"temperature": 21.0, "current_temperature": 20.0})
    entry = await setup_rooms(hass)
    await entry.runtime_data.climate.async_set_preset_mode(PRESET_AWAY)

    hass.states.async_set(ROOM, HVACMode.HEAT, {"temperature": 22.0, "current_temperature": 20.0})
    await hass.async_block_till_done()

    assert entry.runtime_data.climate.extra_state_attributes["rooms"] == {ROOM: 22.0}
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_restored_room_targets_follow_the_configured_rooms(hass: HomeAssistant) -> None:
    hass.states.async_set(ROOM, HVACMode.HEAT, {"temperature": 22.0, "current_temperature": 20.0})
    hass.states.async_set(
        "climate.new_room", HVACMode.HEAT, {"temperature": 20.0, "current_temperature": 20.0}
    )
    mock_restore_cache(
        hass,
        [
            State(
                "climate.mock_title",
                HVACMode.HEAT,
                {"temperature": 21.0, "rooms": {ROOM: 19.0, "climate.removed_room": 21.0}},
            )
        ],
    )
    entry = await setup_rooms(hass, {CONF_ROOMS: [ROOM, "climate.new_room"]})

    assert entry.runtime_data.climate.extra_state_attributes["rooms"] == {
        ROOM: 19.0,
        "climate.new_room": 20.0,
    }
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_control_loop_applies_an_error_change_from_inside_the_sample_time(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_rooms(hass, {CONF_ROOMS: []})
    climate = entry.runtime_data.climate
    await entry.runtime_data.coordinator.async_set_boiler_temperature(40)
    await climate.async_set_target_temperature(21.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)

    freezer.tick(timedelta(seconds=61))
    hass.states.async_set("sensor.test_inside_sensor", "20.5")
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=10))
    hass.states.async_set("sensor.test_inside_sensor", "20.3")
    await hass.async_block_till_done()
    assert climate.pid.last_error == 0.5

    freezer.tick(timedelta(seconds=61))
    await climate.async_control_heating_loop()

    assert climate.pid.last_error == 0.7
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_climate_uses_no_deprecated_members(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    entry = await setup_rooms(hass)
    climate = entry.runtime_data.climate
    await entry.runtime_data.coordinator.async_set_boiler_temperature(40)
    await climate.async_set_target_temperature(21.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    await climate.async_control_heating_loop()

    assert "deprecated SatClimate." not in caplog.text
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_steady_error_keeps_the_integral(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_rooms(hass, {CONF_ROOMS: []})
    climate = entry.runtime_data.climate
    await entry.runtime_data.coordinator.async_set_boiler_temperature(40)
    await climate.async_set_target_temperature(21.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)

    for _ in range(7):
        freezer.tick(timedelta(hours=1))
        hass.states.async_set("sensor.test_inside_sensor", "20.9", force_update=True)
        await hass.async_block_till_done()
        await climate.async_control_heating_loop()

    assert climate.pid.integral != 0
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    "room_attributes",
    [
        {"temperature": 21.0, "current_temperature": 20.9, "heating_blocked_by": "maintenance"},
        {"temperature": 21.1, "current_temperature": 20.9},
    ],
)
async def test_room_events_keep_the_integral(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, room_attributes: dict[str, Any]
) -> None:
    hass.states.async_set(ROOM, HVACMode.HEAT, {"temperature": 21.0, "current_temperature": 20.9})
    entry = await setup_rooms(hass)
    climate = entry.runtime_data.climate
    await entry.runtime_data.coordinator.async_set_boiler_temperature(40)
    await climate.async_set_target_temperature(21.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)

    for _ in range(7):
        freezer.tick(timedelta(hours=1))
        hass.states.async_set("sensor.test_inside_sensor", "21.0", force_update=True)
        hass.states.async_set("sensor.test_outside_sensor", "9.9", force_update=True)
        await hass.async_block_till_done()
        await climate.async_control_heating_loop()
    assert climate.max_error.entity_id == ROOM
    integral = climate.pid.integral
    assert integral != 0

    hass.states.async_set(ROOM, HVACMode.HEAT, room_attributes)
    await hass.async_block_till_done()

    assert climate.pid.integral == integral
    assert climate.pid.last_error == climate.max_error.value
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_inside_sensor_reporting_the_same_value_is_not_stale(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_rooms(hass, {CONF_ROOMS: []})
    climate = entry.runtime_data.climate
    await entry.runtime_data.coordinator.async_set_boiler_temperature(40)
    await climate.async_set_target_temperature(21.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)

    for _ in range(7):
        freezer.tick(timedelta(hours=1))
        hass.states.async_set("sensor.test_inside_sensor", "20.9")
        await hass.async_block_till_done()
        await climate.async_control_heating_loop()

    assert climate.native_current_temperature == 20.9
    assert climate.pid.integral != 0
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_inside_sensor_outage_resets_the_integral(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_rooms(hass, {CONF_ROOMS: []})
    climate = entry.runtime_data.climate
    await entry.runtime_data.coordinator.async_set_boiler_temperature(40)
    await climate.async_set_target_temperature(21.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)

    for _ in range(3):
        freezer.tick(timedelta(hours=1))
        hass.states.async_set("sensor.test_inside_sensor", "20.9", force_update=True)
        await hass.async_block_till_done()
        await climate.async_control_heating_loop()
    assert climate.pid.integral != 0

    freezer.tick(timedelta(hours=7))
    await climate.async_control_heating_loop()
    hass.states.async_set("sensor.test_inside_sensor", "20.9", force_update=True)
    await hass.async_block_till_done()

    assert climate.pid.integral == 0
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_non_numeric_outside_sensor_falls_back_to_the_next_entity(
    hass: HomeAssistant,
) -> None:
    hass.states.async_set("sensor.outdoor", "-")
    hass.states.async_set("weather.home", "sunny", {"temperature": 4.0})
    entry = await setup_rooms(
        hass, {CONF_OUTSIDE_SENSOR_ENTITY_ID: ["sensor.outdoor", "weather.home"]}
    )

    assert entry.runtime_data.climate.current_outside_temperature == 4.0
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_stale_outside_sensor_falls_back_to_the_next_entity(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    hass.states.async_set("sensor.outdoor", "9.9")
    hass.states.async_set("weather.home", "sunny", {"temperature": 4.0})
    entry = await setup_rooms(
        hass, {CONF_OUTSIDE_SENSOR_ENTITY_ID: ["sensor.outdoor", "weather.home"]}
    )
    climate = entry.runtime_data.climate
    assert climate.current_outside_temperature == 9.9

    freezer.tick(timedelta(hours=7))
    hass.states.async_set("weather.home", "sunny", {"temperature": 4.0}, force_update=True)

    assert climate.current_outside_temperature == 4.0
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_control_loop_moves_the_curve_to_the_next_outside_source_when_one_goes_stale(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    hass.states.async_set("sensor.outdoor", "9.9")
    hass.states.async_set("weather.home", "sunny", {"temperature": -4.0})
    entry = await setup_rooms(
        hass, {CONF_ROOMS: [], CONF_OUTSIDE_SENSOR_ENTITY_ID: ["sensor.outdoor", "weather.home"]}
    )
    climate = entry.runtime_data.climate
    await entry.runtime_data.coordinator.async_set_boiler_temperature(40)
    await climate.async_set_target_temperature(21.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    await climate.async_control_heating_loop()
    curve_from_the_sensor = climate.heating_curve.value

    freezer.tick(timedelta(hours=7))
    hass.states.async_set("sensor.test_inside_sensor", "20.9")
    hass.states.async_set("weather.home", "sunny", {"temperature": -4.0})
    await hass.async_block_till_done()
    await climate.async_control_heating_loop()

    assert climate.heating_curve.value > curve_from_the_sensor
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_weather_entity_without_a_temperature_falls_back_to_the_next_entity(
    hass: HomeAssistant,
) -> None:
    hass.states.async_set("weather.broken", "sunny", {})
    hass.states.async_set("weather.home", "sunny", {"temperature": 4.0})
    entry = await setup_rooms(
        hass, {CONF_OUTSIDE_SENSOR_ENTITY_ID: ["weather.broken", "weather.home"]}
    )

    assert entry.runtime_data.climate.current_outside_temperature == 4.0
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_an_expired_outside_sensor_is_published_without_a_state_change(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_rooms(hass, {CONF_ROOMS: []})
    climate = entry.runtime_data.climate
    await climate.async_set_hvac_mode(HVACMode.HEAT)

    freezer.tick(timedelta(hours=3))
    hass.states.async_set("sensor.test_inside_sensor", "20.8")
    await hass.async_block_till_done()
    assert climate.extra_state_attributes["outside_temperature"] == 9.9

    freezer.tick(timedelta(hours=3, seconds=2))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert climate.extra_state_attributes["outside_temperature"] is None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_handing_back_publishes_the_cleared_setpoint_and_recovery_resets_the_pid(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_rooms(hass, {CONF_ROOMS: []})
    climate = entry.runtime_data.climate
    await entry.runtime_data.coordinator.async_set_boiler_temperature(40)
    await climate.async_set_target_temperature(21.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    await climate.async_control_heating_loop()
    assert climate.extra_state_attributes["setpoint"] is not None

    for delta in (timedelta(hours=7), timedelta(minutes=11)):
        freezer.tick(delta)
        hass.states.async_set("sensor.test_inside_sensor", "20.9")
        await hass.async_block_till_done()
        await climate.async_control_heating_loop()

    assert climate.extra_state_attributes["setpoint"] is None

    freezer.tick(timedelta(hours=1))
    hass.states.async_set("sensor.test_inside_sensor", "20.92")
    hass.states.async_set("sensor.test_outside_sensor", "5.0")
    await hass.async_block_till_done()
    await climate.async_control_heating_loop()

    assert climate.pid.integral == 0
    assert climate.pid.last_error == 0.08
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_outside_temperature_is_missing_until_a_stale_sensor_reports_again(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_rooms(hass)
    climate = entry.runtime_data.climate

    freezer.tick(timedelta(hours=7))
    assert climate.current_outside_temperature is None

    hass.states.async_set("sensor.test_outside_sensor", "9.9")
    assert climate.current_outside_temperature == 9.9
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_room_target_change_keeps_the_pwm_phase(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    hass.states.async_set(ROOM, HVACMode.HEAT, {"temperature": 21.0, "current_temperature": 20.7})
    entry = await setup_rooms(
        hass,
        {CONF_HEATING_SYSTEM: HEATING_SYSTEM_RADIATORS, CONF_MINIMUM_SETPOINT: 57},
        {
            CONF_HEATING_CURVE_COEFFICIENT: 1.8,
            CONF_FORCE_PULSE_WIDTH_MODULATION: True,
            CONF_MAXIMUM_SETPOINT: 75,
        },
    )
    climate = entry.runtime_data.climate
    await entry.runtime_data.coordinator.async_set_boiler_temperature(57)
    await climate.async_set_target_temperature(21.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    await climate.async_control_heating_loop()
    assert climate.pwm.status == PWMStatus.ON
    assert climate.pwm.duty_cycle is not None

    freezer.tick(timedelta(seconds=climate.pwm.duty_cycle[0] + 1))
    await climate.async_control_heating_loop()
    assert climate.pwm.status == PWMStatus.OFF

    hass.states.async_set(ROOM, HVACMode.HEAT, {"temperature": 21.2, "current_temperature": 20.7})
    await hass.async_block_till_done()
    await climate.async_control_heating_loop()

    assert climate.max_error.entity_id == ROOM
    assert climate.pwm.status == PWMStatus.OFF
    assert await hass.config_entries.async_unload(entry.entry_id)
