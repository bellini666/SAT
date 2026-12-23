from __future__ import annotations

from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from homeassistant.components.diagnostics import REDACTED, async_redact_data

from .const import CONF_DEVICE
from .room_balance import MAIN_ROOM_ID

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from . import SatConfigEntry

TO_REDACT = {CONF_DEVICE}


async def async_get_config_entry_diagnostics(
    _hass: HomeAssistant, entry: SatConfigEntry
) -> dict[str, Any]:
    climate = entry.runtime_data.climate
    coordinator = entry.runtime_data.coordinator

    return {
        "entry": {
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": dict(entry.options),
        },
        "climate": {
            "hvac_mode": climate.hvac_mode,
            "preset_mode": climate.preset_mode,
            "target_temperature": climate.native_target_temperature,
            "setpoint": climate.setpoint,
            "control_problems": climate.control_problems,
            "errors": [asdict(error) for error in climate.errors],
            "raw_room_errors": [asdict(error) for error in climate.areas.raw_errors],
            "attributes": climate.compute_extra_state_attributes(),
            "wind": asdict(wind) if (wind := climate.current_wind) is not None else None,
        },
        "curve_advisor": {
            **asdict(climate.curve_advisor.advice),
            "implied_coefficient": climate.implied_curve_coefficient,
        },
        "wind_sensitivity": {
            **asdict(climate.wind_sensitivity.sensitivity),
            "percent_per_10_kmh": climate.wind_sensitivity.sensitivity.percent_per_10_kmh,
            "days": [asdict(day) for day in climate.wind_sensitivity.days],
        },
        "seasonal_curve": {
            **asdict(climate.seasonal_curve.fit),
            "curve_mismatch": climate.seasonal_curve.fit.is_mismatch,
        },
        "efficiency": {
            **asdict(climate.efficiency.report),
            "change_percentage": climate.efficiency.report.change_percentage,
        },
        "room_balance": {
            room: asdict(balance) for room, balance in climate.room_balance.balances.items()
        },
        "preheat": {
            room: {
                "episodes": climate.preheat.learned(room).episodes,
                "bands": {
                    str(band): asdict(rate)
                    for band, rate in climate.preheat.learned(room).bands.items()
                },
            }
            for room in (MAIN_ROOM_ID, *climate.areas.items())
        },
        "coordinator": {
            "device_type": coordinator.device_type,
            "device_status": coordinator.device_status,
            "boiler": asdict(coordinator.boiler),
            "flame": asdict(coordinator.flame),
            "data": dict(coordinator.data),
            "messages": [
                {
                    **message,
                    "topic": "/".join(
                        REDACTED if part == entry.data[CONF_DEVICE] else part
                        for part in message["topic"].split("/")
                    ),
                }
                for message in coordinator.messages
            ],
        },
    }
