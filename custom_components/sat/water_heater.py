from __future__ import annotations

from typing import TYPE_CHECKING, Any, override

from homeassistant.components.water_heater import (
    STATE_GAS,
    WaterHeaterEntity,
    WaterHeaterEntityFeature,
)
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature

from .entity import SatEntity

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

    from . import SatConfigEntry
    from .coordinator import SatDataUpdateCoordinator

PARALLEL_UPDATES = 0


async def async_setup_entry(
    _hass: HomeAssistant,
    config_entry: SatConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = config_entry.runtime_data.coordinator

    if coordinator.supports_hot_water_setpoint_management:
        async_add_entities([SatWaterHeater(coordinator, config_entry)])


class SatWaterHeater(SatEntity, WaterHeaterEntity):
    _attr_translation_key = "hot_water"
    _attr_current_operation = STATE_GAS
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_supported_features = WaterHeaterEntityFeature.TARGET_TEMPERATURE

    def __init__(self, coordinator: SatDataUpdateCoordinator, config_entry: ConfigEntry) -> None:
        super().__init__(coordinator, config_entry)

        self._attr_unique_id = f"{config_entry.entry_id}-water-heater"

    @override
    @property
    def available(self) -> bool:
        return self._coordinator.online and self._coordinator.hot_water_setpoint is not None

    @override
    def _update_attrs(self) -> None:
        self._attr_min_temp = self._coordinator.minimum_hot_water_setpoint
        self._attr_max_temp = self._coordinator.maximum_hot_water_setpoint
        self._attr_native_target_temperature = self._coordinator.hot_water_setpoint
        self._attr_native_current_temperature = self._coordinator.hot_water_temperature

    @override
    async def async_set_temperature(self, **kwargs: Any) -> None:
        await self._coordinator.async_set_control_hot_water_setpoint(kwargs[ATTR_TEMPERATURE])
