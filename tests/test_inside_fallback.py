"""Tests for the backup inside temperature and the missing input repair issues."""

from datetime import timedelta
from typing import TYPE_CHECKING

from homeassistant.components.climate import HVACMode
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant.common import MockConfigEntry

from custom_components.sat.const import (
    CONF_RADIATORS,
    CONF_SENSOR_MAX_VALUE_AGE,
    CONF_THERMOSTAT,
    DOMAIN,
)
from tests.const import DEFAULT_USER_DATA

if TYPE_CHECKING:
    from freezegun.api import FrozenDateTimeFactory
    from homeassistant.core import HomeAssistant

INSIDE = "sensor.test_inside_sensor"
OUTSIDE = "sensor.test_outside_sensor"
THERMOSTAT = "climate.wall"
TRV_A = "climate.trv_a"
TRV_B = "climate.trv_b"


async def setup_heating(
    hass: HomeAssistant, data: dict[str, object], options: dict[str, object] | None = None
) -> MockConfigEntry:
    hass.states.async_set(INSIDE, "19.5")
    hass.states.async_set(OUTSIDE, "5.0")
    hass.states.async_set(THERMOSTAT, "heat", {"current_temperature": 18.0})
    hass.states.async_set(TRV_A, "heat", {"current_temperature": 17.0})
    hass.states.async_set(TRV_B, "heat", {"current_temperature": 18.0})

    entry = MockConfigEntry(
        domain=DOMAIN, data={**DEFAULT_USER_DATA, **data}, options=options or {}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    climate = entry.runtime_data.climate
    await entry.runtime_data.coordinator.async_set_boiler_temperature(40)
    await climate.async_set_target_temperature(21.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    await climate.async_control_heating_loop()

    return entry


async def tick(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, entry: MockConfigEntry, seconds: int
) -> None:
    freezer.tick(timedelta(seconds=seconds))
    await entry.runtime_data.climate.async_control_heating_loop()
    await hass.async_block_till_done()


async def warm_up(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, entry: MockConfigEntry
) -> None:
    """Climb to the target so the PID holds an integral and a decaying derivative."""
    for temperature in [*range(195, 208), *[209] * 6]:
        hass.states.async_set(INSIDE, str(temperature / 10))
        hass.states.async_set(OUTSIDE, "5.0")
        hass.states.async_set(THERMOSTAT, "heat", {"current_temperature": 20.9})
        await tick(hass, freezer, entry, 60)

    pid = entry.runtime_data.climate.pid
    assert pid.integral > 0
    assert pid.raw_derivative != 0


async def test_wall_thermostat_backs_up_a_lost_inside_sensor(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_heating(hass, {CONF_THERMOSTAT: THERMOSTAT, CONF_RADIATORS: [TRV_A]})
    climate = entry.runtime_data.climate
    assert climate.native_current_temperature == 19.5

    hass.states.async_set(INSIDE, "unavailable")
    await tick(hass, freezer, entry, 60)
    assert climate.native_current_temperature is None

    await tick(hass, freezer, entry, 61)
    assert climate.native_current_temperature == 18.0
    assert climate.compute_extra_state_attributes()["inside_temperature_source"] == "thermostat"

    hass.states.async_set(INSIDE, "19.6")
    await hass.async_block_till_done()
    assert climate.native_current_temperature == 19.6
    assert climate.compute_extra_state_attributes()["inside_temperature_source"] == "sensor"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_radiator_mean_backs_up_without_a_thermostat(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_heating(hass, {CONF_RADIATORS: [TRV_A, TRV_B]})
    climate = entry.runtime_data.climate

    hass.states.async_set(INSIDE, "unavailable")
    await tick(hass, freezer, entry, 1)
    await tick(hass, freezer, entry, 121)

    assert climate.native_current_temperature == 17.5
    assert climate.compute_extra_state_attributes()["inside_temperature_source"] == "radiators"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_switching_source_keeps_the_integral_and_drops_the_derivative(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_heating(hass, {CONF_THERMOSTAT: THERMOSTAT})
    climate = entry.runtime_data.climate
    await warm_up(hass, freezer, entry)
    integral = climate.pid.integral

    hass.states.async_set(INSIDE, "unavailable")
    await tick(hass, freezer, entry, 1)
    await tick(hass, freezer, entry, 121)

    assert climate.compute_extra_state_attributes()["inside_temperature_source"] == "thermostat"
    assert climate.pid.integral >= integral
    assert climate.pid.raw_derivative == 0
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_no_backup_keeps_the_inside_temperature_missing(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_heating(hass, {CONF_THERMOSTAT: THERMOSTAT})
    climate = entry.runtime_data.climate

    hass.states.async_set(THERMOSTAT, "unavailable")
    hass.states.async_set(INSIDE, "unavailable")
    await tick(hass, freezer, entry, 1)
    await tick(hass, freezer, entry, 121)

    assert climate.native_current_temperature is None
    assert climate.compute_extra_state_attributes()["inside_temperature_source"] is None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_released_boiler_raises_one_issue_per_missing_input(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_heating(hass, {})
    issues = ir.async_get(hass)
    inside_issue = f"missing_inside_temperature_{entry.entry_id}"
    outside_issue = f"missing_outside_temperature_{entry.entry_id}"

    hass.states.async_set(INSIDE, "unavailable")
    hass.states.async_set(OUTSIDE, "unavailable")
    await tick(hass, freezer, entry, 1)
    await tick(hass, freezer, entry, 540)
    assert issues.async_get_issue(DOMAIN, inside_issue) is None

    await tick(hass, freezer, entry, 61)
    assert issues.async_get_issue(DOMAIN, inside_issue) is not None
    assert issues.async_get_issue(DOMAIN, outside_issue) is not None

    hass.states.async_set(INSIDE, "19.5")
    await tick(hass, freezer, entry, 1)
    assert issues.async_get_issue(DOMAIN, inside_issue) is None
    assert issues.async_get_issue(DOMAIN, outside_issue) is not None

    hass.states.async_set(OUTSIDE, "5.0")
    await tick(hass, freezer, entry, 1)
    assert issues.async_get_issue(DOMAIN, outside_issue) is None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_unload_clears_the_missing_input_issues(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_heating(hass, {})
    hass.states.async_set(OUTSIDE, "unavailable")
    await tick(hass, freezer, entry, 1)
    await tick(hass, freezer, entry, 601)
    issue_id = f"missing_outside_temperature_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

    assert await hass.config_entries.async_unload(entry.entry_id)

    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_turning_heating_off_clears_the_missing_input_issues(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_heating(hass, {})
    hass.states.async_set(OUTSIDE, "unavailable")
    await tick(hass, freezer, entry, 1)
    await tick(hass, freezer, entry, 601)
    issue_id = f"missing_outside_temperature_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

    await entry.runtime_data.climate.async_set_hvac_mode(HVACMode.OFF)
    await tick(hass, freezer, entry, 1)

    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_stale_inside_sensor_keeps_the_integral_while_a_backup_takes_over(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_heating(
        hass, {CONF_THERMOSTAT: THERMOSTAT}, {CONF_SENSOR_MAX_VALUE_AGE: "00:05:00"}
    )
    climate = entry.runtime_data.climate
    await warm_up(hass, freezer, entry)
    integral = climate.pid.integral

    await tick(hass, freezer, entry, 301)
    hass.states.async_set(OUTSIDE, "5.0")
    hass.states.async_set(THERMOSTAT, "heat", {"current_temperature": 20.9})
    assert climate.pid.integral >= integral

    await tick(hass, freezer, entry, 121)
    assert climate.compute_extra_state_attributes()["inside_temperature_source"] == "thermostat"
    assert climate.pid.integral >= integral
    assert await hass.config_entries.async_unload(entry.entry_id)
