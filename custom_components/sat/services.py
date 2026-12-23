import probatio as vol
from homeassistant.components.climate import (
    DOMAIN as CLIMATE_DOMAIN,
)
from homeassistant.components.climate import (
    PRESET_ACTIVITY,
    PRESET_AWAY,
    PRESET_COMFORT,
    PRESET_HOME,
    PRESET_SLEEP,
)
from homeassistant.core import HomeAssistant, SupportsResponse, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import service

from .const import (
    DOMAIN,
    SERVICE_CLEAR_CURVE_ADVISOR,
    SERVICE_ESTIMATE_PREHEAT,
    SERVICE_PULSE_WIDTH_MODULATION,
    SERVICE_RESET_INTEGRAL,
)


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_RESET_INTEGRAL,
        entity_domain=CLIMATE_DOMAIN,
        schema=None,
        func="async_reset_integral",
    )

    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_CLEAR_CURVE_ADVISOR,
        entity_domain=CLIMATE_DOMAIN,
        schema=None,
        func="async_clear_curve_advisor",
    )

    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_PULSE_WIDTH_MODULATION,
        entity_domain=CLIMATE_DOMAIN,
        schema={vol.Required("enabled"): cv.boolean},
        func="async_set_pulse_width_modulation",
    )

    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_ESTIMATE_PREHEAT,
        entity_domain=CLIMATE_DOMAIN,
        # Empty strings are blueprint inputs left empty
        schema={
            vol.Optional("target_temperature"): vol.Coerce(float),
            vol.Optional("ready_time"): cv.datetime,
            vol.Optional("room"): vol.Any("", cv.entity_id),
            vol.Optional("preset"): vol.In(
                ["", PRESET_HOME, PRESET_AWAY, PRESET_SLEEP, PRESET_COMFORT, PRESET_ACTIVITY]
            ),
        },
        func="async_estimate_preheat",
        supports_response=SupportsResponse.ONLY,
    )
