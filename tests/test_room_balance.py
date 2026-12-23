"""Tests for the comparison of how well each room is supplied with heat."""

from dataclasses import replace
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.climate import HVACMode
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry

from custom_components.sat.const import CONF_ROOMS, DOMAIN, RoomBalanceStatus
from custom_components.sat.coordinator import DeviceState
from custom_components.sat.room_balance import (
    MAIN_ROOM_ID,
    BoilerObservation,
    RoomBalanceMonitor,
    RoomObservation,
)
from tests.const import DEFAULT_USER_DATA

if TYPE_CHECKING:
    from freezegun.api import FrozenDateTimeFactory
    from homeassistant.core import HomeAssistant

DAY = 24 * 60 * 60
START = 1_700_000_000.0
BEDROOM = "climate.bedroom"
OFFICE = "climate.office"

HEATING = BoilerObservation(
    supplying=True, heating=True, flow_temperature=45.0, outside_temperature=5.0
)
SATISFIED = RoomObservation(
    room_id=OFFICE,
    target=20.0,
    temperature=20.0,
    shortfall=0.0,
    steady=True,
    calling=True,
    shape=12.0,
    implied_coefficient=2.0,
)
SHORT = replace(
    SATISFIED, room_id=BEDROOM, temperature=19.2, shortfall=0.8, implied_coefficient=4.0
)


def observe_days(
    monitor: RoomBalanceMonitor,
    rooms: list[RoomObservation],
    days: int = 5,
    *,
    boiler: BoilerObservation = HEATING,
) -> None:
    """Observe an hour of heating a day, and the start of the day after the last."""
    for day in range(days):
        for index in range(12):
            monitor.observe(boiler, rooms, START + day * DAY + index * 300)

    monitor.observe(replace(boiler, supplying=False), rooms, START + days * DAY)


def status_of(monitor: RoomBalanceMonitor, room_id: str) -> RoomBalanceStatus:
    return monitor.balances[room_id].status


def test_a_room_that_stays_short_while_it_calls_for_heat_is_undersupplied() -> None:
    monitor = RoomBalanceMonitor([BEDROOM, OFFICE])

    observe_days(monitor, [SHORT, SATISFIED])

    assert status_of(monitor, BEDROOM) is RoomBalanceStatus.UNDERSUPPLIED
    assert status_of(monitor, OFFICE) is RoomBalanceStatus.BALANCED
    # The reference is the median of both rooms, 3.0
    assert monitor.balances[BEDROOM].flow_premium == 3.0


def test_a_room_that_stays_short_without_calling_has_a_sensor_mismatch() -> None:
    monitor = RoomBalanceMonitor([BEDROOM, OFFICE])

    observe_days(monitor, [replace(SHORT, calling=False), SATISFIED])

    assert status_of(monitor, BEDROOM) is RoomBalanceStatus.SENSOR_MISMATCH


@pytest.mark.parametrize(
    ("bedroom", "status"),
    [
        (SHORT, RoomBalanceStatus.OVERSUPPLIED),
        (replace(SATISFIED, room_id=BEDROOM), RoomBalanceStatus.BALANCED),
    ],
    ids=["another room is short", "every room is satisfied"],
)
def test_a_throttled_room_is_oversupplied_only_at_the_expense_of_another(
    bedroom: RoomObservation, status: RoomBalanceStatus
) -> None:
    monitor = RoomBalanceMonitor([BEDROOM, OFFICE])

    observe_days(monitor, [bedroom, replace(SATISFIED, valve_position=20.0)])

    assert status_of(monitor, OFFICE) is status


@pytest.mark.parametrize(
    ("valve_position", "status"),
    [(None, RoomBalanceStatus.BALANCED), (100.0, RoomBalanceStatus.UNDERSUPPLIED)],
)
def test_high_demand_alone_is_enough_only_when_the_valve_is_fully_open(
    valve_position: float | None, status: RoomBalanceStatus
) -> None:
    monitor = RoomBalanceMonitor([BEDROOM, OFFICE])
    demanding = replace(
        SATISFIED, room_id=BEDROOM, implied_coefficient=4.0, valve_position=valve_position
    )

    observe_days(monitor, [demanding, SATISFIED])

    assert status_of(monitor, BEDROOM) is status


@pytest.mark.parametrize("measured_days", [1, 4])
def test_a_coefficient_needs_as_many_days_as_the_room(measured_days: int) -> None:
    monitor = RoomBalanceMonitor([BEDROOM, OFFICE])
    demanding = replace(SATISFIED, room_id=BEDROOM, implied_coefficient=4.0, valve_position=100.0)

    for day in range(5):
        bedroom = demanding if day < measured_days else replace(demanding, implied_coefficient=None)
        for index in range(12):
            monitor.observe(HEATING, [bedroom, SATISFIED], START + day * DAY + index * 300)
    monitor.observe(HEATING, [], START + 5 * DAY)

    assert monitor.balances[BEDROOM].days == 5
    assert status_of(monitor, BEDROOM) is RoomBalanceStatus.BALANCED


def test_rooms_that_warm_up_slower_and_faster_than_the_others_are_told_apart() -> None:
    monitor = RoomBalanceMonitor([BEDROOM, OFFICE])
    gains = {BEDROOM: 0.25, OFFICE: 1.0, MAIN_ROOM_ID: 0.5}

    for day in range(5):
        for step in range(3):
            rooms = [
                replace(
                    SATISFIED,
                    room_id=room_id,
                    temperature=18.0 + gain * step,
                    shortfall=0.8 if room_id == BEDROOM else 0.4,
                    implied_coefficient=None,
                )
                for room_id, gain in gains.items()
            ]
            for index in range(6):
                monitor.observe(HEATING, rooms, START + day * DAY + step * 1800 + index * 300)
    monitor.observe(HEATING, [], START + 5 * DAY)

    assert status_of(monitor, BEDROOM) is RoomBalanceStatus.UNDERSUPPLIED
    assert status_of(monitor, OFFICE) is RoomBalanceStatus.OVERSUPPLIED
    assert status_of(monitor, MAIN_ROOM_ID) is RoomBalanceStatus.BALANCED


@pytest.mark.parametrize(
    ("bedroom", "boiler", "days"),
    [
        (SHORT, HEATING, 4),
        (SHORT, replace(HEATING, heating=False), 5),
        (SHORT, replace(HEATING, supplying=False), 5),
        (replace(SHORT, steady=False), HEATING, 5),
        (replace(SHORT, window_open=True), HEATING, 5),
    ],
    ids=["too few days", "boiler idle", "no supply", "unsteady room", "open window"],
)
def test_a_room_is_not_judged_without_enough_steady_heating(
    bedroom: RoomObservation, boiler: BoilerObservation, days: int
) -> None:
    monitor = RoomBalanceMonitor([BEDROOM, OFFICE])

    observe_days(monitor, [bedroom, SATISFIED], days, boiler=boiler)

    assert status_of(monitor, BEDROOM) is RoomBalanceStatus.INSUFFICIENT_DATA


def test_a_day_stops_counting_after_two_weeks() -> None:
    monitor = RoomBalanceMonitor([BEDROOM, OFFICE])
    observe_days(monitor, [SHORT, SATISFIED])

    monitor.observe(HEATING, [], START + 20 * DAY)

    assert monitor.balances[BEDROOM].days == 0


async def test_the_history_survives_a_restart_in_the_middle_of_a_day(hass: HomeAssistant) -> None:
    before = RoomBalanceMonitor([BEDROOM, OFFICE])
    await before.async_added_to_hass(hass, "entry")
    observe_days(before, [SHORT, SATISFIED], 4)
    for index in range(1, 7):
        before.observe(HEATING, [SHORT, SATISFIED], START + 4 * DAY + index * 300)
    await before.async_will_remove_from_hass()

    after = RoomBalanceMonitor([BEDROOM, OFFICE])
    await after.async_added_to_hass(hass, "entry")
    for index in range(7, 13):
        after.observe(HEATING, [SHORT, SATISFIED], START + 4 * DAY + index * 300)
    after.observe(HEATING, [], START + 5 * DAY)

    assert after.balances[BEDROOM].days == 5
    assert status_of(after, BEDROOM) is RoomBalanceStatus.UNDERSUPPLIED


async def test_a_removed_room_no_longer_counts_towards_the_others(hass: HomeAssistant) -> None:
    before = RoomBalanceMonitor([BEDROOM, OFFICE])
    await before.async_added_to_hass(hass, "entry")
    observe_days(before, [SHORT, SATISFIED])
    await before.async_will_remove_from_hass()

    after = RoomBalanceMonitor([OFFICE])
    await after.async_added_to_hass(hass, "entry")

    assert set(after.balances) == {MAIN_ROOM_ID, OFFICE}
    assert after.balances[OFFICE].days == 5
    assert after.balances[OFFICE].reference_coefficient is None


async def setup_entry(hass: HomeAssistant) -> MockConfigEntry:
    hass.states.async_set("sensor.test_inside_sensor", "20.9")
    hass.states.async_set("sensor.test_outside_sensor", "5.0")

    entry = MockConfigEntry(domain=DOMAIN, data={**DEFAULT_USER_DATA, CONF_ROOMS: [BEDROOM]})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    return entry


def balance_state(hass: HomeAssistant, entry: MockConfigEntry, room_id: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}-{room_id}-room-balance"
    )
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None

    return state.state


async def heat_for_five_days(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    bedroom: dict[str, str | float],
    inside: str = "20.9",
) -> MockConfigEntry:
    """Heat for over an hour a day, up to the first control loop of the sixth day."""
    freezer.move_to(dt_util.now().replace(hour=12))
    hass.states.async_set(BEDROOM, HVACMode.HEAT, {"friendly_name": "Bedroom", **bedroom})
    entry = await setup_entry(hass)
    climate = entry.runtime_data.climate
    await entry.runtime_data.coordinator.async_set_boiler_temperature(45)
    await climate.async_set_target_temperature(21.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)

    for _ in range(5):
        hass.states.async_set("sensor.test_inside_sensor", inside, force_update=True)
        hass.states.async_set("sensor.test_outside_sensor", "5.0", force_update=True)
        for _ in range(20):
            freezer.tick(timedelta(seconds=301))
            await climate.async_control_heating_loop()

        assert balance_state(hass, entry, BEDROOM) == RoomBalanceStatus.INSUFFICIENT_DATA
        freezer.tick(timedelta(days=1) - timedelta(seconds=20 * 301))

    hass.states.async_set("sensor.test_inside_sensor", inside, force_update=True)
    hass.states.async_set("sensor.test_outside_sensor", "5.0", force_update=True)
    await climate.async_control_heating_loop()

    return entry


COLD = {"hvac_action": "heating", "temperature": 20.0, "current_temperature": 19.0}


@pytest.mark.parametrize(
    ("bedroom", "inside", "status", "issue"),
    [
        (COLD, "20.9", RoomBalanceStatus.UNDERSUPPLIED, "room_undersupplied"),
        (
            {**COLD, "hvac_action": "idle"},
            "20.9",
            RoomBalanceStatus.SENSOR_MISMATCH,
            "room_sensor_mismatch",
        ),
        (
            {**COLD, "current_temperature": 20.0, "current_valve_position": 20},
            "20.0",
            RoomBalanceStatus.OVERSUPPLIED,
            None,
        ),
    ],
    ids=["cold", "cold without calling", "throttled"],
)
async def test_a_room_is_reported_after_five_days_of_heating(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    bedroom: dict[str, str | float],
    inside: str,
    status: RoomBalanceStatus,
    issue: str | None,
) -> None:
    entry = await heat_for_five_days(hass, freezer, bedroom, inside)

    assert balance_state(hass, entry, BEDROOM) == status
    assert {
        issue_id: item.translation_placeholders["room"]
        for (domain, issue_id), item in ir.async_get(hass).issues.items()
        if domain == DOMAIN and BEDROOM in issue_id and item.translation_placeholders is not None
    } == ({f"{issue}_{entry.entry_id}_{BEDROOM}": "Bedroom"} if issue is not None else {})
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("temperature", [19.0, 20.5], ids=["on target", "warmed by the sun"])
async def test_a_room_that_is_warm_enough_needs_no_other_curve(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, temperature: float
) -> None:
    entry = await heat_for_five_days(
        hass,
        freezer,
        {
            "hvac_action": "heating",
            "temperature": 19.0,
            "current_temperature": temperature,
            "current_valve_position": 95,
        },
    )
    climate = entry.runtime_data.climate

    assert (
        climate.room_balance.balances[BEDROOM].implied_coefficient
        == climate.heating_curve.coefficient
    )
    assert balance_state(hass, entry, BEDROOM) == RoomBalanceStatus.BALANCED
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_an_ignored_repair_stays_ignored_until_its_room_is_removed(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await heat_for_five_days(hass, freezer, COLD)
    issue_id = f"room_undersupplied_{entry.entry_id}_{BEDROOM}"
    ir.async_ignore_issue(hass, DOMAIN, issue_id, ignore=True)

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await entry.runtime_data.climate.async_control_heating_loop()

    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.dismissed_version is not None

    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_ROOMS: [OFFICE]})
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await entry.runtime_data.climate.async_control_heating_loop()

    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    assert await hass.config_entries.async_unload(entry.entry_id)


def add_bedroom_device(hass: HomeAssistant) -> str:
    """Register the bedroom's climate on a device and return the device's ID."""
    valves = MockConfigEntry(domain="test", title="Valves")
    valves.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=valves.entry_id, identifiers={("test", "bedroom")}, name="Bedroom"
    )
    er.async_get(hass).async_get_or_create(
        "climate",
        "test",
        "trv",
        suggested_object_id="bedroom",
        config_entry=valves,
        device_id=device.id,
        has_entity_name=True,
    )

    return device.id


async def test_a_valve_alarm_is_reported_until_it_clears(hass: HomeAssistant) -> None:
    alarm = (
        er.async_get(hass)
        .async_get_or_create(
            "binary_sensor", "test", "trv_valve_alarm", device_id=add_bedroom_device(hass)
        )
        .entity_id
    )
    hass.states.async_set(
        BEDROOM, HVACMode.HEAT, {"temperature": 20.0, "current_temperature": 20.0}
    )
    hass.states.async_set(alarm, "on")
    entry = await setup_entry(hass)
    climate = entry.runtime_data.climate

    await climate.async_control_heating_loop()
    climate.async_write_ha_state()

    assert balance_state(hass, entry, BEDROOM) == RoomBalanceStatus.ROOM_FAULT
    issue_id = f"room_fault_{entry.entry_id}_{BEDROOM}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

    # An alarm sensor that drops out, here across a reload, doesn't bring back an ignored repair
    ir.async_ignore_issue(hass, DOMAIN, issue_id, ignore=True)
    hass.states.async_set(alarm, "unavailable")
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    climate = entry.runtime_data.climate
    await climate.async_control_heating_loop()
    hass.states.async_set(alarm, "on")
    await climate.async_control_heating_loop()

    hass.states.async_set(
        BEDROOM,
        HVACMode.HEAT,
        {"friendly_name": "Bedroom valve", "temperature": 20.0, "current_temperature": 20.0},
    )
    await climate.async_control_heating_loop()

    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.dismissed_version is not None
    assert issue.translation_placeholders is not None
    assert issue.translation_placeholders["room"] == "Bedroom valve"

    hass.states.async_set(alarm, "unavailable")
    await climate.async_control_heating_loop()
    hass.states.async_set(alarm, "off")
    await climate.async_control_heating_loop()

    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_room_with_its_window_open_is_not_judged(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    window = er.async_get(hass).async_get_or_create(
        "binary_sensor",
        "test",
        "contact",
        device_id=add_bedroom_device(hass),
        original_device_class=BinarySensorDeviceClass.WINDOW,
    )
    hass.states.async_set(window.entity_id, "on")

    entry = await heat_for_five_days(hass, freezer, COLD)

    assert balance_state(hass, entry, BEDROOM) == RoomBalanceStatus.INSUFFICIENT_DATA
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_failing_room_report_leaves_the_heater_under_control(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    hass.states.async_set(BEDROOM, HVACMode.HEAT, COLD)
    entry = await setup_entry(hass)
    climate, coordinator = entry.runtime_data.climate, entry.runtime_data.coordinator
    await climate.async_set_target_temperature(21.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    await hass.async_block_till_done()
    await coordinator.async_set_heater_state(DeviceState.OFF)

    def fail(_hass: HomeAssistant, _entity_id: str) -> tuple[bool, bool]:
        raise RuntimeError

    monkeypatch.setattr("custom_components.sat.climate.read_device_alarms", fail)
    with pytest.raises(RuntimeError):
        await climate.async_control_heating_loop()

    assert coordinator.device_active
    monkeypatch.undo()
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_room_that_loads_after_sat_is_named_after_its_device(hass: HomeAssistant) -> None:
    add_bedroom_device(hass)

    entry = await setup_entry(hass)

    assert hass.states.get("sensor.mock_title_room_balance_bedroom") is not None
    assert hass.states.get("sensor.mock_title_preheat_rate_bedroom") is not None
    assert await hass.config_entries.async_unload(entry.entry_id)
