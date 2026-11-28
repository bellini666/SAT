"""Tests for config entry migrations."""

from typing import TYPE_CHECKING

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.sat.config_flow import SatFlowHandler
from custom_components.sat.const import (
    CONF_AUTOMATIC_GAINS,
    CONF_DERIVATIVE,
    CONF_GAS_METER_ENTITY_ID,
    CONF_INTEGRAL,
    CONF_NAME,
    CONF_PROPORTIONAL,
    CONF_WIND_SENSOR_ENTITY_ID,
    DOMAIN,
)
from tests.const import DEFAULT_USER_DATA

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


async def test_v10_copies_sync_with_thermostat(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=10,
        data={**DEFAULT_USER_DATA, "minimum_setpoint": 45, "sync_with_thermostat": True},
    )
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.version == SatFlowHandler.VERSION
    assert entry.options["push_setpoint_to_thermostat"] is True


async def test_v9_mqtt_without_device_fails_migration(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=9,
        data={**DEFAULT_USER_DATA, "mode": "mqtt", "device": "missing"},
    )
    entry.add_to_hass(hass)

    assert not await hass.config_entries.async_setup(entry.entry_id)

    assert entry.state is ConfigEntryState.MIGRATION_ERROR
    assert entry.reason == "Cannot migrate: MQTT device missing no longer exists"
    assert entry.version == 9


async def test_v11_moves_unique_ids_to_entry_id(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=11,
        data={**DEFAULT_USER_DATA, "name": "Living Room", "minimum_setpoint": 45},
    )
    entry.add_to_hass(hass)

    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "Living Room")}
    )
    entities = er.async_get(hass)
    old = {
        ("climate", "living room"): "climate.living_room_thermostat",
        ("sensor", "living room-heating-curve"): "sensor.living_room_heating_curve",
        (
            "binary_sensor",
            "living room-central-heating-synchro",
        ): "binary_sensor.living_room_central_heating_synchro",
        ("sensor", "Living Room-otgw-key"): "sensor.living_room_otgw_key",
    }
    for (domain, unique_id), entity_id in old.items():
        entities.async_get_or_create(
            domain,
            DOMAIN,
            unique_id,
            config_entry=entry,
            device_id=device.id,
            suggested_object_id=entity_id.split(".")[1],
        )

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    registry_entry = entities.async_get("climate.living_room_thermostat")
    assert registry_entry is not None
    assert registry_entry.unique_id == entry.entry_id
    registry_entry = entities.async_get("sensor.living_room_heating_curve")
    assert registry_entry is not None
    assert registry_entry.unique_id == f"{entry.entry_id}-heating-curve"
    registry_entry = entities.async_get("binary_sensor.living_room_central_heating_synchro")
    assert registry_entry is not None
    assert registry_entry.unique_id == f"{entry.entry_id}-central-heating-synchro"
    registry_entry = entities.async_get("sensor.living_room_otgw_key")
    assert registry_entry is not None
    assert registry_entry.unique_id == f"{entry.entry_id}-otgw-key"
    assert len(hass.states.async_entity_ids("climate")) == 1
    assert hass.states.get("climate.living_room_thermostat") is not None
    migrated_device = dr.async_get(hass).async_get(device.id)
    assert migrated_device is not None
    assert migrated_device.identifiers == {(DOMAIN, entry.entry_id)}


async def test_entries_with_the_same_name_do_not_collide(hass: HomeAssistant) -> None:
    for _ in range(2):
        entry = MockConfigEntry(
            domain=DOMAIN, data={**DEFAULT_USER_DATA, "name": "Living Room", "minimum_setpoint": 45}
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert len(hass.states.async_entity_ids("climate")) == 2


async def test_v11_moves_push_setpoint_to_options(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=11,
        data={**DEFAULT_USER_DATA, "minimum_setpoint": 45, "push_setpoint_to_thermostat": True},
    )
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.options["push_setpoint_to_thermostat"] is True


async def test_v11_without_a_name_migrates(hass: HomeAssistant) -> None:
    data = {key: value for key, value in DEFAULT_USER_DATA.items() if key != CONF_NAME}
    entry = MockConfigEntry(domain=DOMAIN, version=11, data={**data, "minimum_setpoint": 45})
    entry.add_to_hass(hass)
    entities = er.async_get(hass)
    entities.async_get_or_create(
        "climate", DOMAIN, "none", config_entry=entry, suggested_object_id="sat"
    )

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.version == SatFlowHandler.VERSION
    registry_entry = entities.async_get("climate.sat")
    assert registry_entry is not None
    assert registry_entry.unique_id == entry.entry_id


async def test_v12_copies_the_pid_gains_to_options(hass: HomeAssistant) -> None:
    data = {
        **DEFAULT_USER_DATA,
        "minimum_setpoint": 45,
        CONF_AUTOMATIC_GAINS: False,
        CONF_PROPORTIONAL: "50",
        CONF_INTEGRAL: "0.01",
        CONF_DERIVATIVE: "5000",
    }
    entry = MockConfigEntry(domain=DOMAIN, version=12, data=data, options={CONF_PROPORTIONAL: "40"})
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.version == SatFlowHandler.VERSION
    assert entry.options == {
        CONF_AUTOMATIC_GAINS: False,
        CONF_PROPORTIONAL: "40",
        CONF_INTEGRAL: "0.01",
        CONF_DERIVATIVE: "5000",
        CONF_GAS_METER_ENTITY_ID: None,
        CONF_WIND_SENSOR_ENTITY_ID: None,
    }
    assert entry.runtime_data.climate.pid.kp == 40.0


async def test_v1_moves_heating_system_settings(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        data={**DEFAULT_USER_DATA, "minimum_setpoint": 45},
        options={"heating_system": "radiator_high_temperatures", "sync_with_thermostat": True},
    )
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.version == SatFlowHandler.VERSION
    assert entry.options["maximum_setpoint"] == 75
    assert entry.options["cycles_per_hour"] == 3
    assert entry.options["push_setpoint_to_thermostat"] is True


async def test_v3_moves_the_window_sensor_to_options(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={**DEFAULT_USER_DATA, "minimum_setpoint": 45},
        options={"window_sensor": "binary_sensor.window"},
    )
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.version == SatFlowHandler.VERSION
    assert entry.options["window_sensors"] == ["binary_sensor.window"]
    assert "window_sensor" not in entry.options


async def test_v1_keeps_a_maximum_setpoint_from_options(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        data={**DEFAULT_USER_DATA, "minimum_setpoint": 45},
        options={"heating_system": "radiator_high_temperatures", "maximum_setpoint": 70},
    )
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.options["maximum_setpoint"] == 70


@pytest.mark.usefixtures("mqtt_mock", "instant_mqtt_command_delay")
async def test_v13_adds_the_pressure_options(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=13,
        unique_id="otgw",
        data={
            **DEFAULT_USER_DATA,
            "mode": "mqtt_opentherm",
            "device": "otgw",
            "mqtt_topic": "OTGW",
            "minimum_setpoint": 45,
        },
        options={"maximum_pressure_drop_rate": 0.5},
    )
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.version == SatFlowHandler.VERSION
    assert entry.options == {
        "minimum_boiler_pressure": 0.8,
        "maximum_boiler_pressure": 2.5,
        "maximum_pressure_drop_rate": 0.5,
        "pressure_max_value_age": "00:30:00",
        CONF_GAS_METER_ENTITY_ID: None,
        CONF_WIND_SENSOR_ENTITY_ID: None,
    }
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_v14_adds_the_gas_meter_and_wind_sensor_options(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=14,
        data={**DEFAULT_USER_DATA, "minimum_setpoint": 45},
        options={CONF_PROPORTIONAL: "40"},
    )
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.version == SatFlowHandler.VERSION == 15
    assert entry.options == {
        CONF_PROPORTIONAL: "40",
        CONF_GAS_METER_ENTITY_ID: None,
        CONF_WIND_SENSOR_ENTITY_ID: None,
    }
    assert await hass.config_entries.async_unload(entry.entry_id)
