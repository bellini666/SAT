from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, override

from homeassistant.exceptions import ConfigEntryNotReady
from pyotgw import OpenThermGateway
from pyotgw import vars as gw_vars
from pyotgw.vars import (
    BOILER,
    DATA_CH_WATER_TEMP,
    DATA_CONTROL_SETPOINT,
    DATA_DHW_SETPOINT,
    DATA_MASTER_CH_ENABLED,
    DATA_REL_MOD_LEVEL,
    DATA_RETURN_WATER_TEMP,
    DATA_SLAVE_DHW_ACTIVE,
    DATA_SLAVE_DHW_MAX_SETP,
    DATA_SLAVE_DHW_MIN_SETP,
    DATA_SLAVE_FLAME_ON,
    DATA_SLAVE_MAX_CAPACITY,
    DATA_SLAVE_MAX_RELATIVE_MOD,
    DATA_SLAVE_MEMBERID,
    DATA_SLAVE_MIN_MOD_LEVEL,
    DEFAULT_STATUS,
)
from serial import SerialException

from ..const import DOMAIN
from ..coordinator import DeviceState, SatDataUpdateCoordinator

if TYPE_CHECKING:
    from collections.abc import Mapping

    from homeassistant.core import HomeAssistant

_LOGGER: logging.Logger = logging.getLogger(__name__)

# Sensors
TRANSLATE_SOURCE = {
    gw_vars.OTGW: None,
    gw_vars.BOILER: "Boiler",
    gw_vars.THERMOSTAT: "Thermostat",
}


class SatSerialCoordinator(SatDataUpdateCoordinator):
    """Class to manage to fetch data from the OTGW Gateway using pyotgw."""

    def __init__(
        self,
        hass: HomeAssistant,
        port: str,
        config_data: Mapping[str, Any],
        options: Mapping[str, Any] | None = None,
    ) -> None:
        """Initialize."""
        super().__init__(hass, config_data, options)
        self.async_set_updated_data(DEFAULT_STATUS)

        self._port: str = port
        self._hass_loop = hass.loop
        self._api: OpenThermGateway = OpenThermGateway()

        async def _publish(data: dict[str, Any]) -> None:
            self._hass_loop.call_soon_threadsafe(self.async_set_updated_data, data)

        self._publish_callback = _publish
        self._api.subscribe(self._publish_callback)

    @override
    @property
    def device_id(self) -> str:
        return self._port

    @override
    @property
    def device_type(self) -> str:
        return "OpenThermGateway (via serial)"

    @override
    @property
    def device_active(self) -> bool:
        return bool(self.get(DATA_MASTER_CH_ENABLED) or False)

    @override
    @property
    def hot_water_active(self) -> bool:
        return bool(self.get(DATA_SLAVE_DHW_ACTIVE) or False)

    @override
    @property
    def supports_setpoint_management(self) -> bool:
        return True

    @override
    @property
    def supports_hot_water_setpoint_management(self) -> bool:
        return True

    @override
    @property
    def supports_maximum_setpoint_management(self) -> bool:
        return True

    @override
    @property
    def supports_relative_modulation(self) -> bool:
        return True

    @override
    @property
    def setpoint(self) -> float | None:
        if (setpoint := self.get(DATA_CONTROL_SETPOINT)) is not None:
            return float(setpoint)

        return None

    @override
    @property
    def hot_water_setpoint(self) -> float | None:
        if (setpoint := self.get(DATA_DHW_SETPOINT)) is not None:
            return float(setpoint)

        return super().hot_water_setpoint

    @override
    @property
    def boiler_temperature(self) -> float | None:
        if (value := self.get(DATA_CH_WATER_TEMP)) is not None:
            return float(value)

        return super().boiler_temperature

    @override
    @property
    def return_temperature(self) -> float | None:
        if (value := self.get(DATA_RETURN_WATER_TEMP)) is not None and value > 0:
            return float(value)

        return super().return_temperature

    @override
    @property
    def minimum_hot_water_setpoint(self) -> float:
        if (setpoint := self.get(DATA_SLAVE_DHW_MIN_SETP)) is not None:
            return float(setpoint)

        return super().minimum_hot_water_setpoint

    @override
    @property
    def maximum_hot_water_setpoint(self) -> float:
        if (setpoint := self.get(DATA_SLAVE_DHW_MAX_SETP)) is not None:
            return float(setpoint)

        return super().maximum_hot_water_setpoint

    @override
    @property
    def relative_modulation_value(self) -> float | None:
        if (value := self.get(DATA_REL_MOD_LEVEL)) is not None:
            return float(value)

        return super().relative_modulation_value

    @override
    @property
    def boiler_capacity(self) -> float | None:
        if (value := self.get(DATA_SLAVE_MAX_CAPACITY)) is not None:
            return float(value)

        return super().boiler_capacity

    @override
    @property
    def minimum_relative_modulation_value(self) -> float | None:
        if (value := self.get(DATA_SLAVE_MIN_MOD_LEVEL)) is not None:
            return float(value)

        return super().minimum_relative_modulation_value

    @override
    @property
    def maximum_relative_modulation_value(self) -> float | None:
        if (value := self.get(DATA_SLAVE_MAX_RELATIVE_MOD)) is not None:
            return float(value)

        return super().maximum_relative_modulation_value

    @override
    @property
    def member_id(self) -> int | None:
        if (value := self.get(DATA_SLAVE_MEMBERID)) is not None:
            return int(value)

        return None

    @override
    @property
    def flame_active(self) -> bool:
        return bool(self.get(DATA_SLAVE_FLAME_ON))

    def get(self, key: str) -> float | None:
        """Get the value for the given `key` from the boiler data."""
        value = self.data[BOILER].get(key)
        return value if isinstance(value, float | int) else None

    async def async_connect(self) -> SatSerialCoordinator:
        try:
            await self._api.connect(port=self._port, timeout=5)
        except (TimeoutError, ConnectionError, SerialException) as exception:
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN,
                translation_key="serial_connect_failed",
                translation_placeholders={"port": self._port, "error": str(exception)},
            ) from exception

        return self

    @override
    async def async_setup(self) -> None:
        await self.async_connect()

    @override
    async def async_will_remove_from_hass(self) -> None:
        if self._publish_callback is not None:
            try:
                self._api.unsubscribe(self._publish_callback)
            except Exception:  # pragma: no cover - best effort cleanup
                _LOGGER.debug("Failed to unsubscribe serial listener", exc_info=True)
            finally:
                self._publish_callback = None

        await self._graceful_disconnect()

        await super().async_will_remove_from_hass()

    @override
    async def async_set_control_setpoint(self, value: float) -> None:
        if not self._simulation:
            await self._api.set_control_setpoint(value)

        await super().async_set_control_setpoint(value)

    @override
    async def async_set_control_hot_water_setpoint(self, value: float) -> None:
        if not self._simulation:
            await self._api.set_dhw_setpoint(value)

        await super().async_set_control_hot_water_setpoint(value)

    @override
    async def async_set_control_thermostat_setpoint(self, value: float) -> None:
        if not self._simulation:
            await self._api.set_target_temp(value)

        await super().async_set_control_thermostat_setpoint(value)

    @override
    async def async_set_heater_state(self, state: DeviceState) -> None:
        if not self._simulation:
            await self._api.set_ch_enable_bit(1 if state == DeviceState.ON else 0)

        await super().async_set_heater_state(state)

    @override
    async def async_release_control(self) -> None:
        if not self._simulation:
            await self._api.set_control_setpoint(0)
            await self._api.set_max_relative_mod("-")

        await super().async_release_control()

    @override
    async def async_set_control_max_relative_modulation(self, value: int) -> None:
        if not self._simulation:
            await self._api.set_max_relative_mod(value)

        await super().async_set_control_max_relative_modulation(value)

    @override
    async def async_set_control_max_setpoint(self, value: float) -> None:
        if not self._simulation:
            await self._api.set_max_ch_setpoint(value)

        await super().async_set_control_max_setpoint(value)

    async def _graceful_disconnect(self) -> None:
        if not self._simulation:
            try:
                await self._api.set_control_setpoint(0)
                await self._api.set_max_relative_mod("-")
            except Exception:  # pragma: no cover - best effort cleanup
                _LOGGER.debug(
                    "Failed to reset serial gateway state before disconnect", exc_info=True
                )

        try:
            await self._api.disconnect()
        except Exception:  # pragma: no cover - best effort cleanup
            _LOGGER.debug("Error while disconnecting serial gateway", exc_info=True)
