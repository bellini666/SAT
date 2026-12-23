from __future__ import annotations

import logging
from typing import TYPE_CHECKING, override

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import (
    EntityCategory,
    UnitOfPower,
    UnitOfPressure,
    UnitOfSpeed,
    UnitOfTemperature,
    UnitOfVolumeFlowRate,
)
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from .const import (
    CONF_MAXIMUM_CONSUMPTION,
    CONF_MINIMUM_CONSUMPTION,
    CONF_MODE,
    MODE_MQTT_OPENTHERM,
    HeatingCurveRecommendation,
    RoomBalanceStatus,
)
from .curve_advisor import (
    RECOMMENDATION_MINIMUM_DAYS,
    RECOMMENDATION_MINIMUM_SAMPLES,
    RECOMMENDATION_WINDOW_DAYS,
)
from .entity import SatClimateEntity, SatEntity
from .helpers import float_value
from .preheat import BAND_WIDTH_CELSIUS
from .room_balance import MAIN_ROOM_ID
from .seasonal_curve import MINIMUM_DAYS as SEASONAL_MINIMUM_DAYS
from .seasonal_curve import MINIMUM_HOURS as SEASONAL_MINIMUM_HOURS
from .serial import SatSerialCoordinator
from .serial import sensor as serial_sensor
from .simulator import SatSimulatorCoordinator
from .simulator import sensor as simulator_sensor

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

    from . import SatConfigEntry
    from .climate import SatClimate
    from .coordinator import SatDataUpdateCoordinator

_LOGGER: logging.Logger = logging.getLogger(__name__)

PARALLEL_UPDATES = 0


async def async_setup_entry(
    _hass: HomeAssistant,
    _config_entry: SatConfigEntry,
    _async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add sensors for the serial protocol if the integration is set to use it."""
    climate = _config_entry.runtime_data.climate
    coordinator = _config_entry.runtime_data.coordinator

    if isinstance(coordinator, SatSerialCoordinator):
        await serial_sensor.async_setup_entry(coordinator, _config_entry, _async_add_entities)

    if isinstance(coordinator, SatSimulatorCoordinator):
        await simulator_sensor.async_setup_entry(coordinator, _config_entry, _async_add_entities)

    if _config_entry.data.get(CONF_MODE) == MODE_MQTT_OPENTHERM:
        _async_add_entities([SatBoilerFaultCodeSensor(coordinator, _config_entry)])

    _async_add_entities(
        [
            SatFlameSensor(coordinator, _config_entry),
            SatBoilerSensor(coordinator, _config_entry),
            SatManufacturerSensor(coordinator, _config_entry),
            SatErrorValueSensor(coordinator, _config_entry, climate),
            SatHeatingCurveSensor(coordinator, _config_entry, climate),
            SatOutsideTemperatureSensor(coordinator, _config_entry, climate),
            SatWindSpeedSensor(coordinator, _config_entry, climate),
            SatImpliedCurveCoefficientSensor(coordinator, _config_entry, climate),
            SatSeasonalCurveCoefficientSensor(coordinator, _config_entry, climate),
            SatHeatingEfficiencySensor(coordinator, _config_entry, climate),
            SatHeatingCurveRecommendationSensor(coordinator, _config_entry, climate),
        ]
    )

    _async_add_entities(
        SatPreheatRateSensor(coordinator, _config_entry, climate, room)
        for room in (MAIN_ROOM_ID, *climate.areas.items())
    )

    if climate.areas.items():
        _async_add_entities(
            SatRoomBalanceSensor(coordinator, _config_entry, climate, room)
            for room in (MAIN_ROOM_ID, *climate.areas.items())
        )

    if coordinator.supports_relative_modulation_management:
        _async_add_entities([SatCurrentPowerSensor(coordinator, _config_entry)])

        if (
            float(_config_entry.options.get(CONF_MINIMUM_CONSUMPTION) or 0) > 0
            and float(_config_entry.options.get(CONF_MAXIMUM_CONSUMPTION) or 0) > 0
        ):
            _async_add_entities([SatCurrentConsumptionSensor(coordinator, _config_entry)])

    if coordinator.supports_boiler_pressure:
        _async_add_entities([SatBoilerPressureSensor(coordinator, _config_entry)])


class SatCurrentPowerSensor(SatEntity, SensorEntity):
    _attr_translation_key = "boiler_power"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.KILO_WATT

    def __init__(self, coordinator: SatDataUpdateCoordinator, config_entry: ConfigEntry) -> None:
        super().__init__(coordinator, config_entry)

        self._attr_unique_id = f"{config_entry.entry_id}-boiler-current-power"

    @override
    @property
    def available(self) -> bool:
        """Return availability of the sensor."""
        return self._coordinator.boiler_power is not None

    @override
    def _update_attrs(self) -> None:
        self._attr_native_value = self._coordinator.boiler_power


class SatCurrentConsumptionSensor(SatEntity, SensorEntity):
    _attr_translation_key = "boiler_consumption"
    _attr_device_class = SensorDeviceClass.VOLUME_FLOW_RATE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfVolumeFlowRate.CUBIC_METERS_PER_HOUR

    def __init__(self, coordinator: SatDataUpdateCoordinator, config_entry: ConfigEntry) -> None:
        super().__init__(coordinator, config_entry)

        self._attr_unique_id = f"{config_entry.entry_id}-boiler-current-consumption"
        self._minimum_consumption = self._config_entry.options[CONF_MINIMUM_CONSUMPTION]
        self._maximum_consumption = self._config_entry.options[CONF_MAXIMUM_CONSUMPTION]

    @override
    @property
    def available(self) -> bool:
        """Return availability of the sensor."""
        return self._coordinator.relative_modulation_value is not None

    @override
    def _update_attrs(self) -> None:
        relative_modulation_value = self._coordinator.relative_modulation_value
        if relative_modulation_value is None:
            return

        if not self._coordinator.device_active or not self._coordinator.flame_active:
            self._attr_native_value = 0
            return

        differential_gas_consumption = self._maximum_consumption - self._minimum_consumption

        self._attr_native_value = round(
            self._minimum_consumption
            + ((relative_modulation_value / 100) * differential_gas_consumption),
            3,
        )


class SatHeatingCurveSensor(SatClimateEntity, SensorEntity):
    _attr_translation_key = "heating_curve"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS

    def __init__(
        self, coordinator: SatDataUpdateCoordinator, config_entry: ConfigEntry, climate: SatClimate
    ) -> None:
        super().__init__(coordinator, config_entry, climate)

        self._attr_unique_id = f"{config_entry.entry_id}-heating-curve"

    @override
    @property
    def available(self) -> bool:
        """Return availability of the sensor."""
        return self.climate_added and self._climate.heating_curve.value is not None

    @override
    def _update_attrs(self) -> None:
        self._attr_native_value = self._climate.heating_curve.value


class SatErrorValueSensor(SatClimateEntity, SensorEntity):
    _attr_translation_key = "error_value"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.TEMPERATURE_DELTA
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS

    def __init__(
        self, coordinator: SatDataUpdateCoordinator, config_entry: ConfigEntry, climate: SatClimate
    ) -> None:
        super().__init__(coordinator, config_entry, climate)

        self._attr_unique_id = f"{config_entry.entry_id}-error-value"

    @override
    @property
    def available(self) -> bool:
        """Return availability of the sensor."""
        return self.climate_added

    @override
    def _update_attrs(self) -> None:
        if self.available:
            self._attr_native_value = self._climate.max_error.value


class SatManufacturerSensor(SatEntity, SensorEntity):
    _attr_translation_key = "boiler_manufacturer"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: SatDataUpdateCoordinator, config_entry: ConfigEntry) -> None:
        super().__init__(coordinator, config_entry)

        self._attr_unique_id = f"{config_entry.entry_id}-manufacturer"

    @override
    def _update_attrs(self) -> None:
        manufacturer = self._coordinator.manufacturer
        self._attr_native_value = manufacturer.friendly_name if manufacturer is not None else None

    @override
    @property
    def available(self) -> bool:
        return self._coordinator.manufacturer is not None


class SatFlameSensor(SatEntity, SensorEntity):
    _attr_translation_key = "flame_status"

    def __init__(self, coordinator: SatDataUpdateCoordinator, config_entry: ConfigEntry) -> None:
        super().__init__(coordinator, config_entry)

        self._attr_unique_id = f"{config_entry.entry_id}-flame-status"

    @override
    def _update_attrs(self) -> None:
        if self.available:
            self._attr_native_value = self._coordinator.flame.health_status.name

    @override
    @property
    def available(self) -> bool:
        return self._coordinator.flame.health_status is not None


class SatBoilerSensor(SatEntity, SensorEntity):
    _attr_translation_key = "boiler_status"

    def __init__(self, coordinator: SatDataUpdateCoordinator, config_entry: ConfigEntry) -> None:
        super().__init__(coordinator, config_entry)

        self._attr_unique_id = f"{config_entry.entry_id}-boiler-status"

    @override
    def _update_attrs(self) -> None:
        if self.available:
            self._attr_native_value = self._coordinator.device_status.name

    @override
    @property
    def available(self) -> bool:
        return self._coordinator.device_status is not None


class SatBoilerFaultCodeSensor(SatEntity, SensorEntity):
    _attr_translation_key = "boiler_fault_code"

    def __init__(self, coordinator: SatDataUpdateCoordinator, config_entry: ConfigEntry) -> None:
        super().__init__(coordinator, config_entry)

        self._attr_unique_id = f"{config_entry.entry_id}-boiler-fault-code"

    @override
    def _update_attrs(self) -> None:
        self._attr_native_value = self._coordinator.fault_code

    @override
    @property
    def available(self) -> bool:
        return self._coordinator.fault_code is not None


class SatBoilerPressureSensor(SatEntity, SensorEntity):
    _attr_translation_key = "boiler_pressure"
    _attr_device_class = SensorDeviceClass.PRESSURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPressure.BAR

    def __init__(self, coordinator: SatDataUpdateCoordinator, config_entry: ConfigEntry) -> None:
        super().__init__(coordinator, config_entry)

        self._attr_unique_id = f"{config_entry.entry_id}-boiler-pressure"

    @override
    @property
    def available(self) -> bool:
        return self._coordinator.boiler_pressure is not None

    @override
    def _update_attrs(self) -> None:
        self._attr_native_value = self._coordinator.boiler_pressure


class SatOutsideTemperatureSensor(SatClimateEntity, SensorEntity):
    _attr_translation_key = "outside_temperature"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self, coordinator: SatDataUpdateCoordinator, config_entry: ConfigEntry, climate: SatClimate
    ) -> None:
        super().__init__(coordinator, config_entry, climate)

        self._attr_unique_id = f"{config_entry.entry_id}-outside-temperature"
        self._attr_native_unit_of_measurement = climate.native_temperature_unit

    @override
    @property
    def available(self) -> bool:
        return self.climate_added

    @override
    def _update_attrs(self) -> None:
        temperature = self._climate.current_outside_temperature if self.available else None

        self._attr_native_value = round(temperature, 1) if temperature is not None else None


class SatWindSpeedSensor(SatClimateEntity, SensorEntity):
    _attr_translation_key = "wind_speed"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.WIND_SPEED
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfSpeed.KILOMETERS_PER_HOUR

    def __init__(
        self, coordinator: SatDataUpdateCoordinator, config_entry: ConfigEntry, climate: SatClimate
    ) -> None:
        super().__init__(coordinator, config_entry, climate)

        self._attr_unique_id = f"{config_entry.entry_id}-wind-speed"

    @override
    @property
    def available(self) -> bool:
        return self.climate_added

    @override
    def _update_attrs(self) -> None:
        wind = self._climate.current_wind if self.available else None

        self._attr_native_value = wind.speed if wind is not None else None
        self._attr_extra_state_attributes = {"source": wind.entity_id if wind is not None else None}


class SatImpliedCurveCoefficientSensor(SatClimateEntity, SensorEntity, RestoreEntity):
    _attr_translation_key = "implied_curve_coefficient"
    _unrecorded_attributes = frozenset({"last_measured_at"})
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self, coordinator: SatDataUpdateCoordinator, config_entry: ConfigEntry, climate: SatClimate
    ) -> None:
        super().__init__(coordinator, config_entry, climate)

        self._attr_unique_id = f"{config_entry.entry_id}-implied-curve-coefficient"
        self._last_value: float | None = None
        self._last_measured_at: str | None = None

    @override
    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()

        if (
            (state := await self.async_get_last_state()) is not None
            and self._last_value is None
            and (last_value := float_value(state.attributes.get("last_value"))) is not None
        ):
            self._last_value = last_value
            self._last_measured_at = state.attributes.get("last_measured_at")
            self._update_attrs()

    @override
    @property
    def available(self) -> bool:
        return self.climate_added

    @override
    def _update_attrs(self) -> None:
        value = self._climate.implied_curve_coefficient if self.available else None

        if value is not None:
            self._last_value, self._last_measured_at = value, dt_util.utcnow().isoformat()

        self._attr_native_value = value
        self._attr_extra_state_attributes = {
            "last_value": self._last_value,
            "last_measured_at": self._last_measured_at,
        }


class SatSeasonalCurveCoefficientSensor(SatClimateEntity, SensorEntity):
    _attr_translation_key = "seasonal_curve_coefficient"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self, coordinator: SatDataUpdateCoordinator, config_entry: ConfigEntry, climate: SatClimate
    ) -> None:
        super().__init__(coordinator, config_entry, climate)

        self._attr_unique_id = f"{config_entry.entry_id}-seasonal-curve-coefficient"

    @override
    @property
    def available(self) -> bool:
        return self.climate_added

    @override
    def _update_attrs(self) -> None:
        if not self.available:
            return

        fit = self._climate.seasonal_curve.fit

        self._attr_native_value = fit.coefficient
        self._attr_extra_state_attributes = {
            "days": fit.days,
            "hours": fit.hours,
            "minimum_days": SEASONAL_MINIMUM_DAYS,
            "minimum_hours": SEASONAL_MINIMUM_HOURS,
            "cold_coefficient": fit.cold_coefficient,
            "mild_coefficient": fit.mild_coefficient,
            "curve_mismatch": fit.is_mismatch,
            "bins": [
                {
                    "minimum_temperature": item.minimum_temperature,
                    "coefficient": item.coefficient,
                    "hours": item.hours,
                }
                for item in fit.bins
            ],
        }


class SatHeatingEfficiencySensor(SatClimateEntity, SensorEntity):
    _attr_translation_key = "heating_efficiency"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self, coordinator: SatDataUpdateCoordinator, config_entry: ConfigEntry, climate: SatClimate
    ) -> None:
        super().__init__(coordinator, config_entry, climate)

        self._attr_unique_id = f"{config_entry.entry_id}-heating-efficiency"

    @override
    @property
    def available(self) -> bool:
        return self.climate_added

    @override
    def _update_attrs(self) -> None:
        if not self.available:
            return

        report = self._climate.efficiency.report
        current, previous = report.current, report.previous

        self._attr_native_value = current.gas_per_degree_day if current is not None else None
        self._attr_native_unit_of_measurement = (
            f"{report.unit}/°Cd" if report.unit is not None else None
        )
        self._attr_extra_state_attributes = {
            "days": current.days if current is not None else None,
            "degree_days": current.degree_days if current is not None else None,
            "baseload_per_day": current.baseload if current is not None else None,
            "previous_year": previous.gas_per_degree_day if previous is not None else None,
            "change_percentage": report.change_percentage,
        }


class SatHeatingCurveRecommendationSensor(SatClimateEntity, SensorEntity):
    _attr_translation_key = "heating_curve_recommendation"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.ENUM

    def __init__(
        self, coordinator: SatDataUpdateCoordinator, config_entry: ConfigEntry, climate: SatClimate
    ) -> None:
        super().__init__(coordinator, config_entry, climate)

        self._attr_unique_id = f"{config_entry.entry_id}-heating-curve-recommendation"
        self._attr_options = [recommendation.value for recommendation in HeatingCurveRecommendation]

    @override
    @property
    def available(self) -> bool:
        return self.climate_added

    @override
    def _update_attrs(self) -> None:
        if not self.available:
            return

        advice = self._climate.curve_advisor.advice
        wind_sensitivity = self._climate.wind_sensitivity.sensitivity

        self._attr_native_value = advice.recommendation.value
        self._attr_extra_state_attributes = {
            "confidence": advice.confidence.value if advice.confidence is not None else None,
            "window_days": RECOMMENDATION_WINDOW_DAYS,
            "minimum_days": RECOMMENDATION_MINIMUM_DAYS,
            "minimum_samples": RECOMMENDATION_MINIMUM_SAMPLES,
            "sample_days": advice.sample_days,
            "sample_count": advice.sample_count,
            "median_flow_correction": advice.median_correction,
            "current_coefficient": self._climate.heating_curve.coefficient,
            "estimated_coefficient": advice.estimated_coefficient,
            "suggested_coefficient": advice.suggested_coefficient,
            "daily_coefficients": dict(advice.daily_coefficients),
            "daily_wind_speeds": dict(advice.daily_wind_speeds),
            "wind_days": wind_sensitivity.day_count,
            "wind_spread": wind_sensitivity.wind_spread,
            "calm_coefficient": wind_sensitivity.calm_coefficient,
            "wind_sensitivity_percent_per_10_kmh": wind_sensitivity.percent_per_10_kmh,
        }


class SatRoomBalanceSensor(SatClimateEntity, SensorEntity):
    _attr_translation_key = "room_balance"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.ENUM

    def __init__(
        self,
        coordinator: SatDataUpdateCoordinator,
        config_entry: ConfigEntry,
        climate: SatClimate,
        room: str,
    ) -> None:
        super().__init__(coordinator, config_entry, climate)

        self._room = room
        self._attr_unique_id = f"{config_entry.entry_id}-{room}-room-balance"
        self._attr_translation_placeholders = {"room": climate.room_name(room)}
        self._attr_options = [status.value for status in RoomBalanceStatus]

    @override
    @property
    def available(self) -> bool:
        return self.climate_added

    @override
    def _update_attrs(self) -> None:
        balance = self._climate.room_balance.balances[self._room]

        self._attr_native_value = balance.status.value
        self._attr_extra_state_attributes = {
            "days": balance.days,
            "shortfall": _rounded(balance.shortfall, 2),
            "flow_premium": balance.flow_premium,
            "calling_fraction": _rounded(balance.calling_fraction, 2),
            "valve_position": _rounded(balance.valve_position, 0),
            "implied_coefficient": _rounded(balance.implied_coefficient, 1),
            "reference_coefficient": _rounded(balance.reference_coefficient, 1),
            "warm_up_episodes": balance.warm_up_episodes,
            "warm_up_response": _rounded(balance.warm_up_response, 4),
            "reference_warm_up_response": _rounded(balance.reference_warm_up_response, 4),
        }


def _rounded(value: float | None, digits: int) -> float | None:
    return round(value, digits) if value is not None else None


class SatPreheatRateSensor(SatClimateEntity, SensorEntity):
    _attr_translation_key = "preheat_rate"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        coordinator: SatDataUpdateCoordinator,
        config_entry: ConfigEntry,
        climate: SatClimate,
        room: str,
    ) -> None:
        super().__init__(coordinator, config_entry, climate)

        self._room = room
        self._attr_unique_id = f"{config_entry.entry_id}-{room}-preheat-rate"
        self._attr_translation_placeholders = {"room": climate.room_name(room)}
        self._attr_native_unit_of_measurement = f"{climate.native_temperature_unit}/h"

    @override
    @property
    def available(self) -> bool:
        return self.climate_added

    @override
    def _update_attrs(self) -> None:
        if not self.available:
            return

        rate = self._climate.preheat.rate(self._room, self._climate.current_outside_temperature)

        self._attr_native_value = round(rate.rate_per_hour, 2) if rate is not None else None
        learned = self._climate.preheat.learned(self._room)
        self._attr_extra_state_attributes = {
            "episodes": learned.episodes,
            "bands": [
                {
                    "minimum_temperature": band,
                    "maximum_temperature": band + BAND_WIDTH_CELSIUS,
                    "episodes": item.episodes,
                    "rate_per_hour": item.rate_per_hour,
                }
                for band, item in learned.bands.items()
            ],
        }
