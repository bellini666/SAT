"""Tests for the domestic hot water heater entity."""

from typing import TYPE_CHECKING

from homeassistant.const import STATE_UNAVAILABLE
from pytest_homeassistant.common import MockConfigEntry

from custom_components.sat.const import DOMAIN
from tests.const import DEFAULT_USER_DATA

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant, State

WATER_HEATER = "water_heater.mock_title_hot_water"


def get_state(hass: HomeAssistant, entity_id: str) -> State:
    state = hass.states.get(entity_id)
    assert state is not None

    return state


async def test_water_heater_follows_the_hot_water_setpoint(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={**DEFAULT_USER_DATA, "minimum_setpoint": 45})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data.coordinator

    assert get_state(hass, WATER_HEATER).state == STATE_UNAVAILABLE

    await coordinator.async_set_control_hot_water_setpoint(50)
    await coordinator.async_set_hot_water_temperature(44.5)
    coordinator.async_update_listeners()
    await hass.async_block_till_done()

    state = get_state(hass, WATER_HEATER)
    assert state.state == "gas"
    assert state.attributes["temperature"] == 50
    assert state.attributes["current_temperature"] == 44.5
    assert state.attributes["min_temp"] == coordinator.minimum_hot_water_setpoint
    assert state.attributes["max_temp"] == coordinator.maximum_hot_water_setpoint
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_setting_the_temperature_sets_the_hot_water_setpoint(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={**DEFAULT_USER_DATA, "minimum_setpoint": 45})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data.coordinator
    await coordinator.async_set_control_hot_water_setpoint(50)
    coordinator.async_update_listeners()
    await hass.async_block_till_done()

    await hass.services.async_call(
        "water_heater",
        "set_temperature",
        {"entity_id": WATER_HEATER, "temperature": 55},
        blocking=True,
    )

    assert coordinator.hot_water_setpoint == 55
    assert await hass.config_entries.async_unload(entry.entry_id)
