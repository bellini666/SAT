from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from statistics import linear_regression
from time import monotonic
from typing import TYPE_CHECKING, override

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.components.climate import HVACAction, HVACMode
from homeassistant.const import (
    ATTR_ENTITY_ID,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    EntityCategory,
)
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.start import async_at_start
from homeassistant.util import dt as dt_util

from .boiler_health import BoilerHealthMonitor
from .const import (
    CONF_MAXIMUM_BOILER_PRESSURE,
    CONF_MAXIMUM_PRESSURE_DROP_RATE,
    CONF_MINIMUM_BOILER_PRESSURE,
    CONF_PRESSURE_MAX_VALUE_AGE,
    CONF_WINDOW_SENSORS,
    DOMAIN,
    OPTIONS_DEFAULTS,
    BoilerStatus,
    FlameStatus,
)
from .entity import SatClimateEntity, SatEntity
from .helpers import convert_time_str_to_seconds, float_value, seconds_since
from .mqtt.opentherm import SatOpenThermMqttCoordinator
from .serial import SatSerialCoordinator
from .serial import binary_sensor as serial_binary_sensor

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

    from . import SatConfigEntry
    from .climate import SatClimate
    from .coordinator import SatDataUpdateCoordinator

_LOGGER: logging.Logger = logging.getLogger(__name__)

PARALLEL_UPDATES = 0

PRESSURE_EMA_ALPHA = 0.05
PRESSURE_RESOLUTION_BAR = 0.1
PRESSURE_THERMAL_DRIFT_CELSIUS = 5.0
PRESSURE_DROP_RATE_SETTLE_SECONDS = 1800
PRESSURE_PROBLEM_CONFIRMATION_SECONDS = 120
PRESSURE_DROP_RATE_MIN_WINDOW_SECONDS = 1800
PRESSURE_DROP_RATE_MINIMUM_SAMPLES = 3
PRESSURE_FLOOR_WINDOW_SECONDS = 86400
PRESSURE_REFILL_RISE_BAR = 0.2


async def async_setup_entry(
    _hass: HomeAssistant,
    _config_entry: SatConfigEntry,
    _async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add binary sensors for the serial protocol if the integration is set to use it."""
    climate = _config_entry.runtime_data.climate
    coordinator = _config_entry.runtime_data.coordinator

    if isinstance(coordinator, SatSerialCoordinator):
        await serial_binary_sensor.async_setup_entry(
            coordinator, _config_entry, _async_add_entities
        )

    if coordinator.supports_setpoint_management:
        _async_add_entities([SatControlSetpointSynchroSensor(coordinator, _config_entry, climate)])

    if coordinator.supports_relative_modulation_management:
        _async_add_entities(
            [SatRelativeModulationSynchroSensor(coordinator, _config_entry, climate)]
        )

    if isinstance(coordinator, SatOpenThermMqttCoordinator):
        _async_add_entities([SatBoilerFaultSensor(coordinator, _config_entry)])

    if coordinator.supports_boiler_pressure:
        _async_add_entities(
            [
                SatPressureHealthSensor(coordinator, _config_entry),
                SatBoilerTrendsSensor(coordinator, _config_entry),
            ]
        )

    if len(_config_entry.options.get(CONF_WINDOW_SENSORS, [])) > 0:
        _async_add_entities([SatWindowSensor(coordinator, _config_entry, climate)])

    _async_add_entities(
        [
            SatFlameHealthSensor(coordinator, _config_entry),
            SatBoilerHealthSensor(coordinator, _config_entry),
            SatCentralHeatingSynchroSensor(coordinator, _config_entry, climate),
            SatHeatingControlSensor(coordinator, _config_entry, climate),
        ]
    )


class SatSynchroSensor:
    """Mixin to add delayed state change for binary sensors."""

    _climate: SatClimate

    def __init__(self, delay: int = 60) -> None:
        """Initialize the mixin with a delay."""
        self._delay = delay
        self._last_mismatch = None

    def state_delayed(self, *, condition: bool) -> bool:
        """Determine the delayed state based on a condition."""
        # Outside SAT control the boiler follows the room thermostat, so a mismatch is expected
        if (
            not condition
            or self._climate.hvac_mode != HVACMode.HEAT
            or self._climate.control_paused
            or self._climate.setpoint is None
        ):
            self._last_mismatch = None
            return False

        if self._last_mismatch is None:
            self._last_mismatch = monotonic()

        return seconds_since(self._last_mismatch) >= self._delay


class SatControlSetpointSynchroSensor(SatSynchroSensor, SatClimateEntity, BinarySensorEntity):
    _attr_translation_key = "control_setpoint_synchro"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(
        self,
        coordinator: SatDataUpdateCoordinator,
        _config_entry: ConfigEntry,
        climate: SatClimate,
    ) -> None:
        SatSynchroSensor.__init__(self)
        SatClimateEntity.__init__(self, coordinator, _config_entry, climate)

        self._attr_unique_id = f"{_config_entry.entry_id}-control-setpoint-synchro"

    @override
    @property
    def available(self) -> bool:
        """Return availability of the sensor."""
        return self._climate.setpoint is not None and self._coordinator.setpoint is not None

    @override
    def _update_attrs(self) -> None:
        climate_setpoint = self._climate.setpoint
        coordinator_setpoint = self._coordinator.setpoint
        if climate_setpoint is not None and coordinator_setpoint is not None:
            self._attr_is_on = self.state_delayed(
                condition=round(climate_setpoint, 1) != round(coordinator_setpoint, 1)
            )


class SatRelativeModulationSynchroSensor(SatSynchroSensor, SatClimateEntity, BinarySensorEntity):
    _attr_translation_key = "relative_modulation_synchro"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(
        self,
        coordinator: SatDataUpdateCoordinator,
        _config_entry: ConfigEntry,
        climate: SatClimate,
    ) -> None:
        SatSynchroSensor.__init__(self)
        SatClimateEntity.__init__(self, coordinator, _config_entry, climate)

        self._attr_unique_id = f"{_config_entry.entry_id}-relative-modulation-synchro"

    @override
    @property
    def available(self) -> bool:
        """Return availability of the sensor."""
        return (
            self._climate.relative_modulation_value is not None
            and self._coordinator.maximum_relative_modulation_value is not None
        )

    @override
    def _update_attrs(self) -> None:
        coordinator_value = self._coordinator.maximum_relative_modulation_value
        if coordinator_value is not None:
            self._attr_is_on = self.state_delayed(
                condition=self._climate.relative_modulation_value != int(coordinator_value)
            )


class SatCentralHeatingSynchroSensor(SatSynchroSensor, SatClimateEntity, BinarySensorEntity):
    _attr_translation_key = "central_heating_synchro"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(
        self,
        coordinator: SatDataUpdateCoordinator,
        _config_entry: ConfigEntry,
        climate: SatClimate,
    ) -> None:
        SatSynchroSensor.__init__(self)
        SatClimateEntity.__init__(self, coordinator, _config_entry, climate)

        self._attr_unique_id = f"{_config_entry.entry_id}-central-heating-synchro"

    @override
    @property
    def available(self) -> bool:
        """Return availability of the sensor."""
        return self.climate_added

    @override
    def _update_attrs(self) -> None:
        if not self.available:
            return

        device_active = self._coordinator.device_active
        climate_hvac_action = self._climate.hvac_action

        self._attr_is_on = self.state_delayed(
            condition=not (
                (climate_hvac_action == HVACAction.OFF and not device_active)
                or (climate_hvac_action == HVACAction.IDLE and not device_active)
                or (climate_hvac_action == HVACAction.HEATING and device_active)
            )
        )


class SatHeatingControlSensor(SatClimateEntity, BinarySensorEntity):
    _attr_translation_key = "heating_control"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(
        self, coordinator: SatDataUpdateCoordinator, config_entry: ConfigEntry, climate: SatClimate
    ) -> None:
        super().__init__(coordinator, config_entry, climate)

        self._attr_unique_id = f"{config_entry.entry_id}-heating-control"

    @override
    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_track_time_interval(self.hass, self._async_refresh, timedelta(seconds=30))
        )

    @callback
    def _async_refresh(self, _now: datetime) -> None:
        self._update_attrs()
        self.async_write_ha_state()

    @override
    @property
    def available(self) -> bool:
        return self.climate_added

    @override
    def _update_attrs(self) -> None:
        if not self.available:
            return

        problems = self._climate.control_problems
        self._attr_is_on = len(problems) > 0
        self._attr_extra_state_attributes = {"problems": problems}


class SatBoilerHealthSensor(SatEntity, BinarySensorEntity):
    _attr_translation_key = "boiler_health"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator: SatDataUpdateCoordinator, config_entry: ConfigEntry) -> None:
        super().__init__(coordinator, config_entry)

        self._attr_unique_id = f"{config_entry.entry_id}-boiler-health"

    @override
    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_track_time_interval(self.hass, self._async_refresh, timedelta(seconds=30))
        )

    @callback
    def _async_refresh(self, _now: datetime) -> None:
        self._update_attrs()
        self.async_write_ha_state()

    @override
    def _update_attrs(self) -> None:
        self._attr_is_on = self._coordinator.fault_active or (
            self._coordinator.boiler.status == BoilerStatus.INSUFFICIENT_DATA
            and not self._coordinator.awaiting_boiler_data
        )


class SatFlameHealthSensor(SatEntity, BinarySensorEntity):
    _attr_translation_key = "flame_health"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator: SatDataUpdateCoordinator, config_entry: ConfigEntry) -> None:
        super().__init__(coordinator, config_entry)

        self._attr_unique_id = f"{config_entry.entry_id}-flame-health"

    @override
    @property
    def available(self) -> bool:
        """Return availability of the sensor."""
        return self._coordinator.flame.health_status != FlameStatus.INSUFFICIENT_DATA

    @override
    def _update_attrs(self) -> None:
        self._attr_is_on = self._coordinator.flame.health_status not in (
            FlameStatus.HEALTHY,
            FlameStatus.IDLE_OK,
        )


class SatWindowSensor(SatClimateEntity, BinarySensorEntity):
    _attr_translation_key = "window"
    _attr_device_class = BinarySensorDeviceClass.WINDOW
    _unrecorded_attributes = frozenset({ATTR_ENTITY_ID})

    def __init__(
        self, coordinator: SatDataUpdateCoordinator, config_entry: ConfigEntry, climate: SatClimate
    ) -> None:
        super().__init__(coordinator, config_entry, climate)

        self._entity_ids: list[str] = self._config_entry.options[CONF_WINDOW_SENSORS]
        self._following_members = False
        self._attr_unique_id = f"{config_entry.entry_id}-window-sensor"
        self._attr_extra_state_attributes = {ATTR_ENTITY_ID: self._entity_ids}

    @override
    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_track_state_change_event(
                self.hass, [self.entity_id], self._climate.async_window_sensor_changed
            )
        )

        @callback
        def _async_member_changed(_event: Event[EventStateChangedData]) -> None:
            self._async_climate_updated()

        @callback
        def _async_start(_hass: HomeAssistant) -> None:
            self.async_on_remove(
                async_track_state_change_event(self.hass, self._entity_ids, _async_member_changed)
            )
            self._following_members = True
            self._async_climate_updated()

        # The climate reacts to this sensor, so the members are only followed once it is running
        self.async_on_remove(async_at_start(self.hass, _async_start))

    @override
    def _update_attrs(self) -> None:
        states = [
            state.state
            for entity_id in self._entity_ids
            if (state := self.hass.states.get(entity_id)) is not None
            and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)
        ]

        self._attr_is_on = (STATE_ON in states) if self._following_members and states else None


class SatBoilerFaultSensor(SatEntity, BinarySensorEntity):
    _attr_translation_key = "boiler_fault"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    _coordinator: SatOpenThermMqttCoordinator

    def __init__(self, coordinator: SatOpenThermMqttCoordinator, config_entry: ConfigEntry) -> None:
        super().__init__(coordinator, config_entry)

        self._attr_unique_id = f"{config_entry.entry_id}-boiler-fault"

    @override
    def _update_attrs(self) -> None:
        self._attr_is_on = self._coordinator.fault_active
        self._attr_extra_state_attributes = {"flags": self._coordinator.fault_flags}


@dataclass(frozen=True, slots=True)
class PressureSample:
    timestamp: float
    pressure: float
    boiler_temperature: float | None


class SatPressureHealthSensor(SatEntity, RestoreEntity, BinarySensorEntity):
    _attr_translation_key = "pressure_health"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _unrecorded_attributes = frozenset(
        {"last_seen_pressure_timestamp", "smoothed_pressure", "pressure", "hourly_minima"}
    )

    def __init__(self, coordinator: SatDataUpdateCoordinator, config_entry: ConfigEntry) -> None:
        super().__init__(coordinator, config_entry)

        options = {**OPTIONS_DEFAULTS, **config_entry.options}
        self._minimum_pressure = float(options[CONF_MINIMUM_BOILER_PRESSURE])
        self._maximum_pressure = float(options[CONF_MAXIMUM_BOILER_PRESSURE])
        self._maximum_drop_rate = float(options[CONF_MAXIMUM_PRESSURE_DROP_RATE])
        self._maximum_age = convert_time_str_to_seconds(options[CONF_PRESSURE_MAX_VALUE_AGE])

        self._attr_unique_id = f"{config_entry.entry_id}-pressure-health"

        self._last_active: bool | None = None
        self._drop_rate_suspended_until: float | None = None
        self._last_drop_rate: float | None = None
        self._last_seen_pressure: float | None = None
        self._smoothed_pressure: float | None = None
        self._problem_first_detected: float | None = None
        self._pressure_samples: deque[PressureSample] = deque()
        self._hourly_minima: deque[tuple[float, float]] = deque()
        self._lowest_since_flame_off: float | None = None

    @override
    async def async_will_remove_from_hass(self) -> None:
        ir.async_delete_issue(self.hass, DOMAIN, f"boiler_pressure_{self._config_entry.entry_id}")

    @override
    async def async_added_to_hass(self) -> None:
        if (
            last_state := await self.async_get_last_state()
        ) is not None and "last_seen_pressure_timestamp" in last_state.attributes:
            now = dt_util.utcnow().timestamp()
            self._last_seen_pressure = now
            self._smoothed_pressure = float_value(last_state.attributes.get("smoothed_pressure"))
            for entry in last_state.attributes.get("hourly_minima") or []:
                match entry:
                    case [raw_hour, raw_pressure] if (
                        hour := float_value(raw_hour)
                    ) is not None and (pressure := float_value(raw_pressure)) is not None:
                        self._hourly_minima.append((hour, pressure))

            if last_state.state == STATE_ON:
                self._attr_is_on = True
                self._problem_first_detected = now - PRESSURE_PROBLEM_CONFIRMATION_SECONDS

        await super().async_added_to_hass()

    @override
    @property
    def available(self) -> bool:
        return self._coordinator.boiler_pressure is not None or self._last_seen_pressure is not None

    @override
    @callback
    def _handle_coordinator_update(self) -> None:
        super()._handle_coordinator_update()

        issue_id = f"boiler_pressure_{self._config_entry.entry_id}"
        if self.available and self._attr_is_on is True:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="boiler_pressure",
                translation_placeholders={
                    "name": self._config_entry.title,
                    "pressure": "unknown"
                    if self._smoothed_pressure is None
                    else f"{self._smoothed_pressure:.1f}",
                },
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    @override
    def _update_attrs(self) -> None:
        now = dt_util.utcnow().timestamp()
        raw_pressure = self._coordinator.boiler_pressure

        active = self._coordinator.device_active
        if self._last_active is not None and self._last_active != active:
            self._drop_rate_suspended_until = now + PRESSURE_DROP_RATE_SETTLE_SECONDS
            self._pressure_samples.clear()

        self._last_active = active

        if raw_pressure is None:
            self._attr_is_on = self._attr_is_on is True or (
                self._last_seen_pressure is not None
                and self._maximum_age > 0
                and (now - self._last_seen_pressure) > self._maximum_age
            )
            self._attr_extra_state_attributes = self._attributes(raw_pressure)
            return

        self._last_seen_pressure = now

        if self._smoothed_pressure is None:
            self._smoothed_pressure = raw_pressure
        else:
            self._smoothed_pressure = (
                PRESSURE_EMA_ALPHA * raw_pressure
                + (1 - PRESSURE_EMA_ALPHA) * self._smoothed_pressure
            )

        self._pressure_samples.append(
            PressureSample(now, self._smoothed_pressure, self._coordinator.boiler_temperature)
        )
        window = max(self._maximum_age, 3600)
        while now - self._pressure_samples[0].timestamp > window:
            self._pressure_samples.popleft()

        # With the flame off, heating cannot raise the pressure, so a rise means a refill
        # and the lows from before it no longer describe the system
        if self._coordinator.flame_active:
            self._lowest_since_flame_off = None
        elif (
            self._lowest_since_flame_off is None
            or self._smoothed_pressure < self._lowest_since_flame_off
        ):
            self._lowest_since_flame_off = self._smoothed_pressure
        elif self._smoothed_pressure - self._lowest_since_flame_off >= PRESSURE_REFILL_RISE_BAR:
            self._hourly_minima.clear()
            self._lowest_since_flame_off = self._smoothed_pressure

        hour = now - now % 3600
        if self._hourly_minima and self._hourly_minima[-1][0] == hour:
            self._hourly_minima[-1] = (
                hour,
                min(self._hourly_minima[-1][1], self._smoothed_pressure),
            )
        else:
            self._hourly_minima.append((hour, self._smoothed_pressure))

        while now - self._hourly_minima[0][0] > window + PRESSURE_FLOOR_WINDOW_SECONDS:
            self._hourly_minima.popleft()

        if self._drop_rate_suspended_until is not None:
            if now < self._drop_rate_suspended_until:
                self._last_drop_rate = None
            else:
                self._drop_rate_suspended_until = None

        if self._drop_rate_suspended_until is None:
            drop_rate = self._drop_rate()
            self._last_drop_rate = None if drop_rate is None else round(drop_rate, 3)

        problem = (
            self._smoothed_pressure < self._minimum_pressure
            or self._smoothed_pressure > self._maximum_pressure
            or (
                self._drop_rate_suspended_until is None
                and self._last_drop_rate is not None
                and self._last_drop_rate > self._maximum_drop_rate
            )
        )

        if not problem:
            self._problem_first_detected = None
        elif self._problem_first_detected is None:
            self._problem_first_detected = now

        self._attr_is_on = (
            self._problem_first_detected is not None
            and (now - self._problem_first_detected) >= PRESSURE_PROBLEM_CONFIRMATION_SECONDS
        )
        self._attr_extra_state_attributes = self._attributes(raw_pressure)

    def _attributes(
        self, pressure: float | None
    ) -> dict[str, float | list[tuple[float, float]] | None]:
        return {
            "pressure": pressure,
            "smoothed_pressure": self._smoothed_pressure,
            "pressure_drop_rate_bar_per_hour": self._last_drop_rate,
            "last_seen_pressure_timestamp": self._last_seen_pressure,
            "hourly_minima": list(self._hourly_minima),
        }

    def _drop_rate(self) -> float | None:
        """Return the pressure loss in bar per hour, or None when it cannot be told from noise."""
        if len(self._pressure_samples) < PRESSURE_DROP_RATE_MINIMUM_SAMPLES:
            return None

        first, last = self._pressure_samples[0], self._pressure_samples[-1]
        if (last.timestamp - first.timestamp) < PRESSURE_DROP_RATE_MIN_WINDOW_SECONDS:
            return None

        if (first.pressure - last.pressure) < 2 * PRESSURE_RESOLUTION_BAR:
            return None

        if (
            first.boiler_temperature is not None
            and last.boiler_temperature is not None
            and (first.boiler_temperature - last.boiler_temperature)
            > PRESSURE_THERMAL_DRIFT_CELSIUS
        ):
            return None

        # Cooling after a burn only returns the pressure to where it sat before; a leak goes lower
        floor = min(
            (pressure for hour, pressure in self._hourly_minima if hour + 3600 <= first.timestamp),
            default=None,
        )
        if floor is not None and last.pressure > floor - 2 * PRESSURE_RESOLUTION_BAR:
            return None

        return (
            -linear_regression(
                [sample.timestamp for sample in self._pressure_samples],
                [sample.pressure for sample in self._pressure_samples],
            ).slope
            * 3600
        )


class SatBoilerTrendsSensor(SatEntity, BinarySensorEntity):
    _attr_translation_key = "boiler_trends"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator: SatDataUpdateCoordinator, config_entry: ConfigEntry) -> None:
        super().__init__(coordinator, config_entry)

        self._attr_unique_id = f"{config_entry.entry_id}-boiler-trends"
        self._monitor = BoilerHealthMonitor()

    @override
    async def async_will_remove_from_hass(self) -> None:
        ir.async_delete_issue(
            self.hass, DOMAIN, f"boiler_pressure_trend_{self._config_entry.entry_id}"
        )

    @override
    async def async_added_to_hass(self) -> None:
        await self._monitor.async_load(self.hass, self._config_entry.entry_id)

        await super().async_added_to_hass()

    @override
    @callback
    def _handle_coordinator_update(self) -> None:
        super()._handle_coordinator_update()

        issue_id = f"boiler_pressure_trend_{self._config_entry.entry_id}"
        trend = self._monitor.trend
        if trend.is_problem:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=(
                    "boiler_pressure_trend" if trend.is_slow_loss else "boiler_pressure_top_ups"
                ),
                translation_placeholders={
                    "name": self._config_entry.title,
                    "top_ups": str(trend.top_ups),
                    "loss": f"{trend.loss_bar or 0.0:.1f}",
                },
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    @override
    def _update_attrs(self) -> None:
        self._monitor.update(
            flame_active=self._coordinator.flame_active,
            flow_temperature=self._coordinator.boiler_temperature,
            pressure=self._coordinator.boiler_pressure,
            now=monotonic(),
        )

        trend = self._monitor.trend
        self._attr_is_on = trend.is_problem
        self._attr_extra_state_attributes = {
            "pressure_trend_days": trend.days,
            "pressure_top_ups": trend.top_ups,
            "pressure_loss_bar": trend.loss_bar,
            "pressure_slope_bar_per_day": trend.slope_bar_per_day,
        }
