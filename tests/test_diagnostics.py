"""Tests for the SAT diagnostics."""

from typing import TYPE_CHECKING, Any

import pytest
from homeassistant.components.climate import HVACMode
from homeassistant.components.diagnostics import REDACTED
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry, async_fire_mqtt_message
from pytest_homeassistant.components.diagnostics import (
    get_diagnostics_for_config_entry,
)

from custom_components.sat.const import (
    CONF_DEVICE,
    CONF_MINIMUM_SETPOINT,
    CONF_MODE,
    CONF_MQTT_TOPIC,
    CONF_ROOMS,
    DOMAIN,
    MODE_MQTT_OPENTHERM,
)
from tests.const import DEFAULT_USER_DATA

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.typing import ClientSessionGenerator

pytestmark = pytest.mark.usefixtures("instant_mqtt_command_delay")


@pytest.mark.usefixtures("mqtt_mock")
async def test_config_entry_diagnostics(
    hass: HomeAssistant, hass_client: ClientSessionGenerator
) -> None:
    assert await async_setup_component(hass, "diagnostics", {})
    hass.states.async_set("sensor.test_inside_sensor", "19.5")
    hass.states.async_set("sensor.test_outside_sensor", "5.0")

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="otgw",
        data={
            **DEFAULT_USER_DATA,
            CONF_MODE: MODE_MQTT_OPENTHERM,
            CONF_DEVICE: "otgw",
            CONF_MQTT_TOPIC: "otgw_home",
            CONF_MINIMUM_SETPOINT: 45,
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    async_fire_mqtt_message(hass, "otgw_home/value/otgw/flame", "ON")
    async_fire_mqtt_message(hass, "otgw_home/value/otgw/Tboiler", "40.0")
    await hass.async_block_till_done()
    await entry.runtime_data.climate.async_set_hvac_mode(HVACMode.HEAT)

    diagnostics: dict[str, Any] = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert diagnostics["entry"]["data"][CONF_DEVICE] == REDACTED
    assert diagnostics["entry"]["data"][CONF_MINIMUM_SETPOINT] == 45
    assert diagnostics["climate"]["hvac_mode"] == HVACMode.HEAT
    assert diagnostics["climate"]["control_problems"] == []
    assert "integral" in diagnostics["climate"]["attributes"]
    assert "pulse_width_modulation_state" in diagnostics["climate"]["attributes"]
    assert diagnostics["climate"]["errors"] == [
        {"entity_id": "climate.mock_title", "value": -1.5, "current": 19.5}
    ]
    assert diagnostics["climate"]["raw_room_errors"] == []
    assert diagnostics["coordinator"]["data"]["flame"] == "ON"
    assert diagnostics["coordinator"]["boiler"]["flow_temperature"] == 40.0
    assert (
        diagnostics["coordinator"]["messages"][-1]["topic"] == f"otgw_home/value/{REDACTED}/Tboiler"
    )
    assert diagnostics["coordinator"]["messages"][-1]["payload"] == "40.0"

    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("mqtt_mock")
async def test_diagnostics_report_live_climate_attributes(
    hass: HomeAssistant, hass_client: ClientSessionGenerator
) -> None:
    assert await async_setup_component(hass, "diagnostics", {})
    hass.states.async_set("sensor.test_inside_sensor", "19.5")
    hass.states.async_set("sensor.test_outside_sensor", "5.0")

    entry = MockConfigEntry(domain=DOMAIN, data=DEFAULT_USER_DATA)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    climate = entry.runtime_data.climate
    climate.heating_curve.update(target_temperature=22.0, outside_temperature=-10.0)

    diagnostics: dict[str, Any] = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert diagnostics["climate"]["attributes"]["heating_curve"] == climate.heating_curve.value
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("rooms", [[], ["climate.bedroom"]])
@pytest.mark.usefixtures("mqtt_mock")
async def test_diagnostics_report_the_insights(
    hass: HomeAssistant, hass_client: ClientSessionGenerator, rooms: list[str]
) -> None:
    assert await async_setup_component(hass, "diagnostics", {})
    hass.states.async_set("sensor.test_inside_sensor", "19.5")
    hass.states.async_set("sensor.test_outside_sensor", "5.0")

    entry = MockConfigEntry(domain=DOMAIN, data={**DEFAULT_USER_DATA, CONF_ROOMS: rooms})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    diagnostics: dict[str, Any] = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert diagnostics["curve_advisor"]["recommendation"] == "insufficient_samples"
    assert diagnostics["curve_advisor"]["implied_coefficient"] is None
    assert diagnostics["wind_sensitivity"]["day_count"] == 0
    assert diagnostics["seasonal_curve"]["curve_mismatch"] is False
    assert diagnostics["efficiency"]["change_percentage"] is None
    assert diagnostics["climate"]["wind"] is None
    # Without rooms there is nothing to compare the main one with
    assert set(diagnostics["room_balance"]) == ({"main", *rooms} if rooms else set())
    assert set(diagnostics["preheat"]) == {"main", *rooms}
    assert diagnostics["preheat"]["main"] == {"episodes": 0, "bands": {}}
    balance_sensors = [
        entity_id for entity_id in hass.states.async_entity_ids("sensor") if "balance" in entity_id
    ]
    assert len(balance_sensors) == (2 if rooms else 0)
    assert await hass.config_entries.async_unload(entry.entry_id)
