from __future__ import annotations

from time import time
from typing import TYPE_CHECKING, Any

from homeassistant.components.climate import HVACMode
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN

from .const import CONF_ROOM_TOLERANCE, CONF_ROOMS
from .curve_advisor import HEATING_CURVE_SETTLE_SECONDS, ErrorHistory
from .errors import Error, Errors
from .helpers import float_value
from .util import (
    create_heating_curve_controller,
    create_pid_controller,
)

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import datetime

    from homeassistant.core import HomeAssistant, State

    from .heating_curve import HeatingCurve
    from .pid import PID

SENSOR_TEMPERATURE_ID = "sensor_temperature_id"


def is_heating_blocked(state: State) -> bool:
    """Return True if the climate reports a reason its heating is blocked.

    Better Thermostat sets `heating_blocked_by`; some of its list attributes arrive as JSON strings.
    """
    return state.attributes.get("heating_blocked_by") not in (None, "", "[]", [], ())


class Area:
    def __init__(
        self,
        config_data: Mapping[str, Any],
        config_options: Mapping[str, Any],
        entity_id: str,
    ) -> None:
        self._entity_id: str = entity_id
        self._hass: HomeAssistant | None = None
        self._tolerance: float | None = float_value(config_options.get(CONF_ROOM_TOLERANCE))

        # Create controllers with the given configuration options
        self.pid: PID = create_pid_controller(config_data, config_options)
        self.heating_curve: HeatingCurve = create_heating_curve_controller(
            config_data, config_options
        )
        self.error_history = ErrorHistory()
        self.target_changed_at: float | None = None
        self._observed_target: float | None = None
        self.cooling_to_target: bool = False

    @property
    def id(self) -> str:
        return self._entity_id

    @property
    def state(self) -> State | None:
        """Retrieve the current state of the climate entity."""
        if (self._hass is None) or (state := self._hass.states.get(self._entity_id)) is None:
            return None

        if state.state in [STATE_UNKNOWN, STATE_UNAVAILABLE, HVACMode.OFF]:
            return None

        return None if is_heating_blocked(state) else state

    @property
    def target_temperature(self) -> float | None:
        """Retrieve the target temperature from the climate entity."""
        if (self._hass is None) or (state := self.state) is None:
            return None

        return float_value(state.attributes.get("temperature"))

    @property
    def current_temperature(self) -> float | None:
        """Retrieve the current temperature, overridden by a sensor if set."""
        if (self._hass is None) or (state := self.state) is None:
            return None

        # Check if there is an overridden sensor temperature
        if sensor_temperature_id := state.attributes.get(SENSOR_TEMPERATURE_ID):
            sensor_state = self._hass.states.get(sensor_temperature_id)
            if sensor_state and sensor_state.state not in [
                STATE_UNKNOWN,
                STATE_UNAVAILABLE,
                HVACMode.OFF,
            ]:
                return float_value(sensor_state.state)

        return float_value(state.attributes.get("current_temperature"))

    @property
    def tolerance(self) -> float:
        """Return how far below target the room's thermostat still counts as satisfied.

        Better Thermostat heats below `target - tolerance` and stops at target, so it rests
        anywhere in that band and exposes the width as the `tolerance` attribute.
        """
        if self._tolerance is not None:
            return self._tolerance

        if (state := self.state) is None:
            return 0.0

        return max(float_value(state.attributes.get("tolerance")) or 0.0, 0.0)

    @property
    def raw_error(self) -> Error | None:
        """Calculate the temperature error."""
        target_temperature = self.target_temperature
        if target_temperature is None or self.state is None:
            return None

        current_temperature = self.current_temperature
        if current_temperature is None:
            return Error(self._entity_id, 0.0, None)

        return Error(
            self._entity_id, round(target_temperature - current_temperature, 2), current_temperature
        )

    @property
    def error(self) -> Error | None:
        """Return the error beyond the thermostat's satisfied band, which is zero inside it."""
        if (error := self.raw_error) is None or error.value < 0:
            return error

        return Error(
            error.entity_id, round(max(error.value - self.tolerance, 0.0), 2), error.current
        )

    async def async_added_to_hass(self, hass: HomeAssistant) -> None:
        self._hass = hass

    def track_target(self, now: float) -> bool:
        """Record a target change and return whether the room is still settling after one.

        A lowered target also marks the room as cooling until it first reaches the new target.
        """
        if (target := self.target_temperature) is not None and target != self._observed_target:
            # The first target seen is the restored one, not a change
            self.target_changed_at = now if self._observed_target is not None else 0.0
            self.cooling_to_target = (
                self._observed_target is not None and target < self._observed_target
            )
            self._observed_target = target

        if (
            self.cooling_to_target
            and (error := self.error) is not None
            and error.current is not None
            and error.value >= 0
        ):
            self.cooling_to_target = False

        return (
            self.target_changed_at is not None
            and now - self.target_changed_at < HEATING_CURVE_SETTLE_SECONDS
        )

    async def async_control_heating_loop(self, _time: datetime | None = None) -> None:
        """Asynchronously control the heating loop."""
        if (error := self.error) is None or self.heating_curve.value is None:
            return

        if error.current is not None:
            self.error_history.record(error.value, time())

        # Control the integral (if exceeded the time limit)
        self.pid.update_integral(error, self.heating_curve.value)


class Areas:
    def __init__(self, config_data: Mapping[str, Any], config_options: Mapping[str, Any]) -> None:
        """Initialize Areas with multiple Area instances using shared config data and options."""
        self._entity_ids: list[str] = config_data.get(CONF_ROOMS) or []
        self._areas: list[Area] = [
            Area(config_data, config_options, entity_id) for entity_id in self._entity_ids
        ]

    @property
    def errors(self) -> Errors:
        """Return a list of all the error values for all areas."""
        return Errors([area.error for area in self._areas if area.error is not None])

    @property
    def raw_errors(self) -> Errors:
        """Return the errors of all areas before their tolerance band is applied."""
        return Errors([area.raw_error for area in self._areas if area.raw_error is not None])

    @property
    def heating_curves(self) -> Areas._HeatingCurves:
        """Return an interface to update heating curves for all areas."""
        return Areas._HeatingCurves(self._areas)

    @property
    def pids(self) -> Areas._PIDs:
        """Return an interface to reset PID controllers for all areas."""
        return Areas._PIDs(self._areas)

    def items(self) -> list[str]:
        return self._entity_ids

    def get(self, entity_id: str) -> Area | None:
        return next((area for area in self._areas if area.id == entity_id), None)

    async def async_added_to_hass(self, hass: HomeAssistant) -> None:
        for area in self._areas:
            await area.async_added_to_hass(hass)

    async def async_control_heating_loops(self, _time: datetime | None = None) -> None:
        """Asynchronously control heating loop for all areas."""
        for area in self._areas:
            await area.async_control_heating_loop(_time)

    class _HeatingCurves:
        def __init__(self, areas: list[Area]) -> None:
            self.areas = areas

        def update(self, current_outside_temperature: float) -> None:
            """Update the heating curve for all areas based on the current outside temperature."""
            for area in self.areas:
                if area.target_temperature is None:
                    continue

                area.heating_curve.update(area.target_temperature, current_outside_temperature)

    class _PIDs:
        def __init__(self, areas: list[Area]) -> None:
            self.areas = areas

        def update(self) -> None:
            for area in self.areas:
                if area.error is not None and area.heating_curve.value is not None:
                    area.pid.update(area.error, area.heating_curve.value)

        def reset(self) -> None:
            """Reset PID controllers for all areas."""
            for area in self.areas:
                area.pid.reset()
