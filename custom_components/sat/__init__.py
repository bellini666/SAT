from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady
from homeassistant.helpers import (
    config_validation as cv,
)
from homeassistant.helpers import (
    device_registry,
)
from homeassistant.helpers import (
    entity_registry as er,
)
from homeassistant.helpers import (
    issue_registry as ir,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .boiler_health import boiler_health_store
from .climate import SatClimate
from .config_flow import SatFlowHandler
from .const import (
    CONF_DEVICE,
    CONF_GAS_METER_ENTITY_ID,
    CONF_MAXIMUM_BOILER_PRESSURE,
    CONF_MAXIMUM_PRESSURE_DROP_RATE,
    CONF_MINIMUM_BOILER_PRESSURE,
    CONF_MODE,
    CONF_NAME,
    CONF_PRESSURE_MAX_VALUE_AGE,
    CONF_WIND_SENSOR_ENTITY_ID,
    DOMAIN,
    MODE_MQTT_EMS,
    MODE_MQTT_OPENTHERM,
    OPTIONS_DEFAULTS,
    SETUP_FAILED_ISSUE_DELAY,
)
from .coordinator_factory import SatDataUpdateCoordinatorFactory
from .curve_advisor import curve_advisor_store
from .flame import flame_store
from .minimum_setpoint import minimum_setpoint_store
from .mqtt import mqtt_store
from .mqtt.ems import SatEmsMqttCoordinator
from .mqtt.opentherm import SatOpenThermMqttCoordinator
from .preheat import preheat_store
from .room_balance import room_balance_store
from .services import async_setup_services
from .wind_sensitivity import wind_sensitivity_store

if TYPE_CHECKING:
    from homeassistant.helpers.typing import ConfigType

    from .coordinator import SatDataUpdateCoordinator

_LOGGER: logging.Logger = logging.getLogger(__name__)
PLATFORMS = [
    Platform.CLIMATE,
    Platform.SENSOR,
    Platform.NUMBER,
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.WATER_HEATER,
]


@dataclass
class SatRuntimeData:
    coordinator: SatDataUpdateCoordinator
    climate: SatClimate


type SatConfigEntry = ConfigEntry[SatRuntimeData]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, _config: ConfigType) -> bool:
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: SatConfigEntry) -> bool:
    """Set up this integration using the UI.

    This function is called by Home Assistant when the integration is set up with the UI.
    """
    # Resolve the coordinator by using the factory according to the mode
    coordinator = SatDataUpdateCoordinatorFactory().resolve(
        hass=hass,
        data=entry.data,
        options=entry.options,
        mode=entry.data[CONF_MODE],
        device=entry.data[CONF_DEVICE],
    )

    async def async_remove_coordinator() -> None:
        await coordinator.async_will_remove_from_hass()

    entry.async_on_unload(async_remove_coordinator)

    # Making sure everything is loaded
    issue_id = f"setup_failed_{entry.entry_id}"
    try:
        await coordinator.async_setup()
    except ConfigEntryNotReady as exception:
        # MQTT can take a while to connect at boot, so only a lasting failure is a repair issue
        failing_since = hass.data.setdefault(DOMAIN, {}).setdefault(issue_id, dt_util.utcnow())
        if dt_util.utcnow() - failing_since >= SETUP_FAILED_ISSUE_DELAY:
            ir.async_create_issue(
                hass,
                DOMAIN,
                issue_id,
                config_entry_id=entry.entry_id,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key="setup_failed",
                translation_placeholders={"title": entry.title, "error": str(exception)},
            )
        raise

    hass.data.get(DOMAIN, {}).pop(issue_id, None)
    ir.async_delete_issue(hass, DOMAIN, issue_id)

    climate = SatClimate(coordinator, entry, hass.config.units.temperature_unit)
    entry.runtime_data = SatRuntimeData(coordinator=coordinator, climate=climate)

    async def async_stop(_event: Event) -> None:
        await async_release_control(entry)

    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, async_stop))

    # Forward entry setup for used platforms
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: SatConfigEntry) -> bool:
    """Handle removal of an entry.

    This function is called by Home Assistant when the integration is being removed.
    """
    await async_release_control(entry)

    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_release_control(entry: SatConfigEntry) -> None:
    """Hand the boiler back once the running calibration and control loop have finished."""
    await entry.runtime_data.climate.async_cancel_calibration()
    await entry.runtime_data.climate.async_stop_control()
    await entry.runtime_data.coordinator.async_release_control()


async def async_remove_entry(hass: HomeAssistant, entry: SatConfigEntry) -> None:
    hass.data.get(DOMAIN, {}).pop(f"setup_failed_{entry.entry_id}", None)
    await minimum_setpoint_store(hass, entry.entry_id).async_remove()
    await flame_store(hass, entry.entry_id).async_remove()
    await boiler_health_store(hass, entry.entry_id).async_remove()
    for issue in ("boiler_pressure", "boiler_pressure_trend"):
        ir.async_delete_issue(hass, DOMAIN, f"{issue}_{entry.entry_id}")
    await curve_advisor_store(hass, entry.entry_id).async_remove()
    await wind_sensitivity_store(hass, entry.entry_id).async_remove()
    await room_balance_store(hass, entry.entry_id).async_remove()
    await preheat_store(hass, entry.entry_id).async_remove()

    mqtt_coordinators = {
        MODE_MQTT_EMS: SatEmsMqttCoordinator,
        MODE_MQTT_OPENTHERM: SatOpenThermMqttCoordinator,
    }
    if (coordinator_class := mqtt_coordinators.get(entry.data.get(CONF_MODE))) is not None:
        await mqtt_store(hass, coordinator_class, entry.data[CONF_DEVICE]).async_remove()


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate old entry."""
    _LOGGER.debug("Migrating from version %s", entry.version)

    if entry.version < SatFlowHandler.VERSION:
        new_data = {**entry.data}
        new_options = {**entry.options}

        if entry.version < 2:
            if not entry.data.get("minimum_setpoint"):
                # Legacy Store
                store = Store(hass, 1, DOMAIN)
                new_data["minimum_setpoint"] = 10

                if (data := await store.async_load()) and (
                    overshoot_protection_value := data.get("overshoot_protection_value")
                ):
                    new_data["minimum_setpoint"] = overshoot_protection_value

            if entry.options.get("heating_system") == "underfloor":
                new_data["heating_system"] = "underfloor"
            else:
                new_data["heating_system"] = "radiators"

            if not entry.data.get("maximum_setpoint") and "maximum_setpoint" not in new_options:
                new_options["maximum_setpoint"] = 55

                if entry.options.get("heating_system") == "underfloor":
                    new_options["maximum_setpoint"] = 50

                if entry.options.get("heating_system") == "radiator_low_temperatures":
                    new_options["maximum_setpoint"] = 55

                if entry.options.get("heating_system") == "radiator_medium_temperatures":
                    new_options["maximum_setpoint"] = 65

                if entry.options.get("heating_system") == "radiator_high_temperatures":
                    new_options["maximum_setpoint"] = 75

        if entry.version < 3:
            if main_climates := entry.options.get("main_climates"):
                new_data["main_climates"] = main_climates
                new_options.pop("main_climates")

            if secondary_climates := entry.options.get("climates"):
                new_data["secondary_climates"] = secondary_climates
                new_options.pop("climates")

            if sync_with_thermostat := entry.options.get("sync_with_thermostat"):
                new_data["sync_with_thermostat"] = sync_with_thermostat
                new_options.pop("sync_with_thermostat")

        if entry.version < 4 and (window_sensor := new_options.pop("window_sensor", None)):
            new_options["window_sensors"] = [window_sensor]

        if entry.version < 5 and entry.options.get("overshoot_protection") is not None:
            new_data["overshoot_protection"] = entry.options.get("overshoot_protection")
            del new_options["overshoot_protection"]

        if entry.version < 7:
            new_options["pid_controller_version"] = 1

        if (
            entry.version < 8
            and (heating_curve_version := entry.options.get("heating_curve_version")) is not None
            and int(heating_curve_version) < 2
        ):
            new_options["heating_curve_version"] = 3

        if entry.version < 9:
            if new_data.get("heating_system") == "heat_pump":
                new_options["cycles_per_hour"] = 2

            if new_data.get("heating_system") == "radiators":
                new_options["cycles_per_hour"] = 3

        if entry.version < 10 and entry.data.get("mode") == "mqtt":
            device = device_registry.async_get(hass).async_get(entry.data["device"])
            if device is None:
                raise ConfigEntryError(
                    translation_domain=DOMAIN,
                    translation_key="migration_mqtt_device_missing",
                    translation_placeholders={"device": entry.data["device"]},
                )

            new_data["mode"] = "mqtt_opentherm"
            new_data["device"] = next(iter(device.identifiers))[1]

        if entry.version < 11 and new_data.get("sync_with_thermostat") is not None:
            new_data["push_setpoint_to_thermostat"] = new_data.get("sync_with_thermostat")

        if entry.version < 12:
            if "push_setpoint_to_thermostat" in new_data:
                new_options["push_setpoint_to_thermostat"] = new_data.pop(
                    "push_setpoint_to_thermostat"
                )

            # Matches the str() the v11 climate unique id used
            name = str(entry.data.get(CONF_NAME))
            prefixes = (f"{name.lower()}-", f"{name}-")

            @callback
            def migrate_unique_id(entity_entry: er.RegistryEntry) -> dict[str, str] | None:
                if entity_entry.unique_id == name.lower():
                    return {"new_unique_id": entry.entry_id}

                for prefix in prefixes:
                    if entity_entry.unique_id.startswith(prefix):
                        suffix = entity_entry.unique_id.removeprefix(prefix)
                        return {"new_unique_id": f"{entry.entry_id}-{suffix}"}

                return None

            await er.async_migrate_entries(hass, entry.entry_id, migrate_unique_id)

            devices = device_registry.async_get(hass)
            if device := devices.async_get_device_by_identifier((DOMAIN, name), entry.entry_id):
                devices.async_update_device(device.id, new_identifiers={(DOMAIN, entry.entry_id)})

        if entry.version < 13:
            for key in ("automatic_gains", "proportional", "integral", "derivative"):
                if key in new_data and key not in new_options:
                    new_options[key] = new_data[key]

        if entry.version < 14 and new_data.get(CONF_MODE) == MODE_MQTT_OPENTHERM:
            for key in (
                CONF_MINIMUM_BOILER_PRESSURE,
                CONF_MAXIMUM_BOILER_PRESSURE,
                CONF_MAXIMUM_PRESSURE_DROP_RATE,
                CONF_PRESSURE_MAX_VALUE_AGE,
            ):
                new_options.setdefault(key, OPTIONS_DEFAULTS[key])

        if entry.version < 15:
            new_options.setdefault(CONF_WIND_SENSOR_ENTITY_ID, None)
            new_options.setdefault(CONF_GAS_METER_ENTITY_ID, None)

        hass.config_entries.async_update_entry(
            entry, version=SatFlowHandler.VERSION, data=new_data, options=new_options
        )

    _LOGGER.info("Migration to version %s successful", entry.version)

    return True
