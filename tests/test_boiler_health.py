"""Tests for the boiler pressure sensor, pressure health and the pressure trend repairs."""

from datetime import timedelta
from typing import TYPE_CHECKING, Any

import pytest
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import State
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
    mock_restore_cache,
)

from custom_components.sat.boiler_health import (
    BoilerHealthMonitor,
    PressureDay,
)
from custom_components.sat.const import DOMAIN
from custom_components.sat.coordinator import DeviceState
from custom_components.sat.fake import SatFakeCoordinator
from tests.const import DEFAULT_USER_DATA

if TYPE_CHECKING:
    from freezegun.api import FrozenDateTimeFactory
    from homeassistant.core import HomeAssistant

PRESSURE = "sensor.mock_title_boiler_pressure"
PRESSURE_HEALTH = "binary_sensor.mock_title_pressure_health"
BOILER_TRENDS = "binary_sensor.mock_title_boiler_trends"
ENTRY_ID = "boiler-health"


def get_state(hass: HomeAssistant, entity_id: str) -> State:
    state = hass.states.get(entity_id)
    assert state is not None

    return state


async def setup_entry(hass: HomeAssistant) -> tuple[MockConfigEntry, SatFakeCoordinator]:
    entry = MockConfigEntry(
        domain=DOMAIN, entry_id=ENTRY_ID, data={**DEFAULT_USER_DATA, "minimum_setpoint": 45}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = entry.runtime_data.coordinator
    assert isinstance(coordinator, SatFakeCoordinator)

    return entry, coordinator


async def feed(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    coordinator: SatFakeCoordinator,
    readings: list[tuple[float | None, float]],
    seconds: int,
) -> None:
    """Report a (pressure, boiler temperature) reading every `seconds`."""
    for pressure, temperature in readings:
        freezer.tick(timedelta(seconds=seconds))
        await coordinator.async_set_boiler_temperature(temperature)
        await coordinator.async_set_boiler_pressure(pressure)
        coordinator.async_update_listeners()
        await hass.async_block_till_done()


def days(pressures: list[float]) -> list[PressureDay]:
    start = dt_util.now().date() - timedelta(days=len(pressures))

    return [
        PressureDay(date=(start + timedelta(days=index)).isoformat(), pressure=pressure)
        for index, pressure in enumerate(pressures)
    ]


async def test_pressure_sensor_reports_the_boiler_pressure(hass: HomeAssistant) -> None:
    entry, coordinator = await setup_entry(hass)
    assert get_state(hass, PRESSURE).state == STATE_UNAVAILABLE

    await coordinator.async_set_boiler_pressure(1.8)
    coordinator.async_update_listeners()
    await hass.async_block_till_done()

    state = get_state(hass, PRESSURE)
    assert state.state == "1.8"
    assert state.attributes["device_class"] == "pressure"
    assert state.attributes["unit_of_measurement"] == "bar"
    assert state.attributes["state_class"] == "measurement"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_pressure_health_flags_a_low_pressure_and_raises_a_repair(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry, coordinator = await setup_entry(hass)
    issue_id = f"boiler_pressure_{entry.entry_id}"

    await feed(hass, freezer, coordinator, [(1.8, 40.0)] * 3, 30)
    assert get_state(hass, PRESSURE_HEALTH).state == STATE_OFF

    await feed(hass, freezer, coordinator, [(0.5, 40.0)] * 3, 30)
    assert get_state(hass, PRESSURE_HEALTH).state == STATE_OFF

    await feed(hass, freezer, coordinator, [(0.5, 40.0)] * 400, 30)
    assert get_state(hass, PRESSURE_HEALTH).state == STATE_ON
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

    await feed(hass, freezer, coordinator, [(1.8, 40.0)] * 400, 30)
    assert get_state(hass, PRESSURE_HEALTH).state == STATE_OFF
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_pressure_health_flags_a_leak(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry, coordinator = await setup_entry(hass)

    await feed(hass, freezer, coordinator, [(1.8 - i * 0.01, 40.0) for i in range(60)], 60)

    state = get_state(hass, PRESSURE_HEALTH)
    assert state.attributes["pressure_drop_rate_bar_per_hour"] > 0
    assert state.state == STATE_ON
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_pressure_health_clears_once_the_pressure_settles(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry, coordinator = await setup_entry(hass)

    await feed(hass, freezer, coordinator, [(1.8 - i * 0.01, 40.0) for i in range(60)], 60)
    assert get_state(hass, PRESSURE_HEALTH).attributes["pressure_drop_rate_bar_per_hour"] > 0

    await feed(hass, freezer, coordinator, [(1.2, 40.0)] * 240, 60)

    state = get_state(hass, PRESSURE_HEALTH)
    assert state.attributes["pressure_drop_rate_bar_per_hour"] is None
    assert state.state == STATE_OFF
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_pressure_health_ignores_thermal_contraction(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry, coordinator = await setup_entry(hass)

    await feed(
        hass, freezer, coordinator, [(2.0 - i * 0.01, 60.0 - i * 0.5) for i in range(60)], 60
    )

    state = get_state(hass, PRESSURE_HEALTH)
    assert state.state == STATE_OFF
    assert state.attributes["pressure_drop_rate_bar_per_hour"] is None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_pressure_health_ignores_quantized_chatter(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry, coordinator = await setup_entry(hass)
    readings = (2.0, 1.89, 1.8, 1.89, 1.8, 1.7, 1.8, 1.89)

    for index in range(240):
        await feed(hass, freezer, coordinator, [(readings[index % len(readings)], 40.0)], 15)
        assert get_state(hass, PRESSURE_HEALTH).state == STATE_OFF, index

    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_pressure_health_flags_a_reading_that_stops(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry, coordinator = await setup_entry(hass)

    await feed(hass, freezer, coordinator, [(1.8, 40.0)], 30)
    await coordinator.async_set_boiler_pressure(None)
    freezer.tick(timedelta(minutes=31))
    coordinator.async_update_listeners()
    await hass.async_block_till_done()

    assert get_state(hass, PRESSURE_HEALTH).state == STATE_ON
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    ("pressures", "problem", "top_ups"),
    [
        ([1.8 - 0.02 * index for index in range(20)], True, 0),
        ([1.8 - 0.002 * index for index in range(20)], False, 0),
        ([1.8 - 0.02 * index for index in range(5)], False, 0),
        ([1.0, 1.0, 1.5, 1.5, 1.0, 1.0, 1.5, 1.5], True, 2),
        ([1.5, 1.7, 1.5, 1.7], True, 2),
        ([1.8] * 10 + [1.0] * 5 + [1.8 - 0.02 * index for index in range(20)], True, 1),
    ],
)
async def test_pressure_trend(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    pressures: list[float],
    problem: bool,
    top_ups: int,
) -> None:
    key = f"{DOMAIN}.{ENTRY_ID}.boiler_health"
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {
            "days": [{"date": day.date, "pressure": day.pressure} for day in days(pressures)],
            "current": None,
        },
    }
    monitor = BoilerHealthMonitor()
    await monitor.async_load(hass, ENTRY_ID)

    assert monitor.trend.is_problem is problem
    assert monitor.trend.top_ups == top_ups


@pytest.mark.usefixtures("hass_storage")
async def test_history_survives_a_restart(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    monitor = BoilerHealthMonitor()
    await monitor.async_load(hass, ENTRY_ID)

    for index in range(21):
        monitor.update(
            flame_active=False,
            flow_temperature=30.0,
            pressure=1.8 - 0.02 * index,
            now=freezer().timestamp(),
        )
        freezer.tick(timedelta(days=1))

    assert monitor.trend.is_problem

    freezer.tick(timedelta(seconds=301))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    restored = BoilerHealthMonitor()
    await restored.async_load(hass, ENTRY_ID)

    assert restored.trend == monitor.trend


@pytest.mark.usefixtures("hass_storage")
async def test_hot_boiler_and_flame_readings_are_not_sampled(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    monitor = BoilerHealthMonitor()
    await monitor.async_load(hass, ENTRY_ID)

    for flame_active, flow_temperature in ((True, 30.0), (False, 50.0), (False, None)):
        monitor.update(
            flame_active=flame_active,
            flow_temperature=flow_temperature,
            pressure=1.0,
            now=freezer().timestamp(),
        )

    freezer.tick(timedelta(days=1))
    monitor.update(flame_active=False, flow_temperature=30.0, pressure=None, now=1.0)
    freezer.tick(timedelta(days=1))
    monitor.update(flame_active=False, flow_temperature=30.0, pressure=None, now=2.0)

    assert monitor.trend.days == 0


async def test_a_declining_history_raises_a_repair(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    key = f"{DOMAIN}.{ENTRY_ID}.boiler_health"
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {
            "days": [
                {"date": day.date, "pressure": day.pressure}
                for day in days([1.8 - 0.02 * index for index in range(20)])
            ],
            "current": None,
        },
    }
    entry, coordinator = await setup_entry(hass)
    coordinator.async_update_listeners()
    await hass.async_block_till_done()

    state = get_state(hass, BOILER_TRENDS)
    assert state.state == STATE_ON
    assert state.attributes["pressure_loss_bar"] >= 0.3
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"boiler_pressure_trend_{ENTRY_ID}")
    assert issue is not None
    assert issue.translation_key == "boiler_pressure_trend"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_restored_unavailable_state_does_not_count_as_a_reading(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    mock_restore_cache(hass, [State(PRESSURE_HEALTH, STATE_UNAVAILABLE)])
    entry, coordinator = await setup_entry(hass)

    await feed(hass, freezer, coordinator, [(None, 40.0)] * 70, 30)

    assert get_state(hass, PRESSURE_HEALTH).state != STATE_ON
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"boiler_pressure_{ENTRY_ID}") is None
    assert await hass.config_entries.async_unload(entry.entry_id)


def cool_down(start: float, end: float, minutes: int) -> list[tuple[float | None, float]]:
    return [(round(start - (start - end) * i / minutes, 3), 40.0) for i in range(minutes)]


async def test_pressure_health_ignores_a_cool_down_sawtooth(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry, coordinator = await setup_entry(hass)
    await feed(hass, freezer, coordinator, [(1.8, 40.0)] * 120, 60)

    for _ in range(4):
        await coordinator.async_set_heater_state(DeviceState.ON)
        await feed(hass, freezer, coordinator, [(2.2, 40.0)] * 90, 60)
        await coordinator.async_set_heater_state(DeviceState.OFF)
        for reading in cool_down(2.2, 1.8, 60) + [(1.8, 40.0)] * 60:
            await feed(hass, freezer, coordinator, [reading], 60)
            assert get_state(hass, PRESSURE_HEALTH).state == STATE_OFF

    assert ir.async_get(hass).async_get_issue(DOMAIN, f"boiler_pressure_{ENTRY_ID}") is None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_pressure_health_flags_a_drop_below_the_cooled_pressure(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry, coordinator = await setup_entry(hass)
    await feed(hass, freezer, coordinator, [(1.8, 40.0)] * 120, 60)

    await feed(hass, freezer, coordinator, cool_down(1.8, 1.2, 60) + [(1.2, 40.0)] * 10, 60)

    assert get_state(hass, PRESSURE_HEALTH).state == STATE_ON
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_pressure_health_flags_a_leak_after_a_refill(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry, coordinator = await setup_entry(hass)
    await feed(hass, freezer, coordinator, [(1.0, 40.0)] * 120, 60)
    await feed(hass, freezer, coordinator, [(1.8, 40.0)] * 180, 60)

    await feed(hass, freezer, coordinator, cool_down(1.8, 1.2, 90) + [(1.2, 40.0)] * 10, 60)

    assert get_state(hass, PRESSURE_HEALTH).state == STATE_ON
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_restored_cooled_pressure_still_hides_a_cool_down(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    now = dt_util.utcnow().timestamp()
    mock_restore_cache(
        hass,
        [
            State(
                PRESSURE_HEALTH,
                STATE_OFF,
                {
                    "last_seen_pressure_timestamp": now,
                    "smoothed_pressure": 2.2,
                    "hourly_minima": [[now - now % 3600 - 7200, 1.8], [1.0, None], "x", [2.0]],
                },
            )
        ],
    )
    entry, coordinator = await setup_entry(hass)

    for reading in cool_down(2.2, 1.8, 60) + [(1.8, 40.0)] * 60:
        await feed(hass, freezer, coordinator, [reading], 60)
        assert get_state(hass, PRESSURE_HEALTH).state == STATE_OFF

    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_restored_pressure_problem_stays_on(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    mock_restore_cache(
        hass,
        [
            State(
                PRESSURE_HEALTH,
                STATE_ON,
                {"last_seen_pressure_timestamp": 0.0, "smoothed_pressure": 0.5},
            )
        ],
    )
    entry, coordinator = await setup_entry(hass)
    assert get_state(hass, PRESSURE_HEALTH).state == STATE_ON

    await feed(hass, freezer, coordinator, [(0.5, 40.0)], 30)
    assert get_state(hass, PRESSURE_HEALTH).state == STATE_ON

    await feed(hass, freezer, coordinator, [(1.8, 40.0)] * 400, 30)
    assert get_state(hass, PRESSURE_HEALTH).state == STATE_OFF
    assert await hass.config_entries.async_unload(entry.entry_id)
