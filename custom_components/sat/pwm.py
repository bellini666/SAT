from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from time import monotonic, time
from typing import TYPE_CHECKING

from .const import (
    HEATER_STARTUP_TIMEFRAME,
    MINIMUM_SETPOINT,
    PWM_IGNITION_TIMEOUT_SECONDS,
    BoilerStatus,
    PWMStatus,
)
from .flame import Flame
from .setpoint_adjuster import SetpointAdjuster

if TYPE_CHECKING:
    from homeassistant.core import State

    from .boiler import BoilerState
    from .flame import FlameState
    from .heating_curve import HeatingCurve

_LOGGER = logging.getLogger(__name__)

SECONDS_PER_HOUR = 3600
FLAME_SETTLE_SECONDS = 6
SHORT_FLAME_CYCLE_SECONDS = 60


@dataclass(frozen=True, slots=True, kw_only=True)
class CycleConfig:
    """Encapsulates settings related to cycle time and maximum cycles."""

    maximum_time: int
    maximum_count: int


@dataclass(frozen=True, slots=True, kw_only=True)
class PWMState:
    """Encapsulates the state of the PWM control."""

    enabled: bool
    status: PWMStatus
    duty_cycle: tuple[int, int] | None


class PWM:
    """Implements Pulse Width Modulation (PWM) control for managing boiler operations."""

    def __init__(
        self,
        cycles: CycleConfig,
        heating_curve: HeatingCurve,
        *,
        automatic_duty_cycle: bool,
        force: bool = False,
    ) -> None:
        """Initialize the PWM control."""
        self._alpha: float = 0.2
        self._force: bool = force
        self._last_boiler_temperature: float | None = None

        self._cycles: CycleConfig = cycles
        self._heating_curve: HeatingCurve = heating_curve
        self._automatic_duty_cycle: bool = automatic_duty_cycle

        # Timing thresholds for duty cycle management
        self._on_time_lower_threshold: float = 180
        self._on_time_upper_threshold: float = SECONDS_PER_HOUR / max(1, self._cycles.maximum_count)
        self._on_time_max_threshold: float = self._on_time_upper_threshold * 2

        # Duty cycle percentage thresholds
        self._duty_cycle_lower_threshold: float = (
            self._on_time_lower_threshold / self._on_time_upper_threshold
        )
        self._duty_cycle_upper_threshold: float = 1 - self._duty_cycle_lower_threshold
        self._min_duty_cycle_percentage: float = self._duty_cycle_lower_threshold / 2
        self._max_duty_cycle_percentage: float = 1 - self._min_duty_cycle_percentage

        # Initialize some helpers
        self._setpoint: float | None = None
        self._setpoint_adjuster = SetpointAdjuster()

        # The cycles per hour limit spans resets, otherwise every PID reset would start a new cycle
        self._cycle_starts: list[float] = []
        self._restored_boiler_temperature: float | None = None

        _LOGGER.debug(
            "Initialized PWM control with duty cycle thresholds - Lower: %.2f%%, Upper: %.2f%%",
            self._duty_cycle_lower_threshold * 100,
            self._duty_cycle_upper_threshold * 100,
        )

        self.reset()

    def reset(self) -> None:
        """Reset the PWM control."""
        self._enabled = False
        self._status: PWMStatus = PWMStatus.IDLE
        self._last_update: float = monotonic()
        self._duty_cycle: tuple[int, int] | None = None
        self._last_duty_cycle_percentage: float | None = None
        self._waiting_for_flame_on: bool = False
        self._flame_on_at: float | None = None
        self._floor_observed: bool = False
        self._restored_switched_at: float | None = None

    def restore(self, state: State) -> None:
        """Restore the PWM controller from a saved state."""
        attributes = state.attributes

        if enabled := attributes.get("pulse_width_modulation_enabled"):
            self._enabled = bool(enabled)

        # Persisted as wall-clock times: monotonic time restarts with the process
        wall_now = time()
        offset = monotonic() - wall_now

        if isinstance(starts := attributes.get("pulse_width_modulation_cycle_starts"), list):
            self._cycle_starts = [
                start + offset
                for start in starts
                if isinstance(start, int | float) and 0 <= wall_now - start <= SECONDS_PER_HOUR
            ]

        switched_at = attributes.get("pulse_width_modulation_switched_at")
        if (
            attributes.get("pulse_width_modulation_state")
            in (PWMStatus.ON.name, PWMStatus.OFF.name)
            and isinstance(switched_at, int | float)
            and switched_at <= wall_now
        ):
            self._restored_switched_at = switched_at + offset

        temperature = attributes.get("pulse_width_modulation_boiler_temperature")
        if isinstance(temperature, int | float) and temperature > self._heating_curve.base_offset:
            self._restored_boiler_temperature = float(temperature)

    def enable(self) -> None:
        """Enable the PWM control."""
        self._enabled = True

    def disable(self) -> None:
        """Disable the PWM control."""
        self.reset()
        self._enabled = False
        self._setpoint = None
        self._setpoint_adjuster.reset()

    def suspend(self) -> None:
        """Pause the cycle while the heater is off, keeping the OFF phase timing and the cap."""
        if self._status == PWMStatus.IDLE:
            return

        if self._status == PWMStatus.ON:
            self._last_update = monotonic()
            _LOGGER.info("Suspending the ON phase, the heater is switched off.")

        self._status = PWMStatus.OFF
        self._waiting_for_flame_on = False
        self._flame_on_at = None

    def resume(self) -> None:
        """Continue the ON phase of a burn that ran outside PWM.

        The cycle was counted when that burn started, so the hourly limit can't end it here.
        """
        self.reset()
        self._status = PWMStatus.ON

    async def update(
        self, boiler: BoilerState, flame: FlameState, requested_setpoint: float | None
    ) -> None:
        """Update the PWM state based on the output of a PID controller."""
        if (
            self._heating_curve.value is None
            or requested_setpoint is None
            or boiler.flow_temperature is None
        ):
            self._status = PWMStatus.IDLE
            self._last_update = monotonic()
            self._last_boiler_temperature = boiler.flow_temperature

            _LOGGER.debug(
                "PWM idle until the heating curve, requested setpoint and boiler temperature "
                "are known."
            )

            return

        if self._restored_boiler_temperature is not None:
            self._last_boiler_temperature = self._restored_boiler_temperature
            self._restored_boiler_temperature = None

        if self._restored_switched_at is not None:
            self._status = PWMStatus.OFF
            self._last_update = self._restored_switched_at
            self._restored_switched_at = None
            _LOGGER.info(
                "Resumed PWM in the OFF phase from the switch %.0fs ago.",
                monotonic() - self._last_update,
            )

        if self._last_boiler_temperature is None:
            self._last_boiler_temperature = boiler.flow_temperature
            _LOGGER.debug("Initialized last boiler temperature to %.1f°C", boiler.flow_temperature)

        self._cycle_starts = [
            start for start in self._cycle_starts if (monotonic() - start) <= SECONDS_PER_HOUR
        ]

        elapsed = monotonic() - self._last_update

        # Hot water heats the flow far past what the radiators see
        heating_burn = flame.is_active and not boiler.hot_water_active

        if self._status == PWMStatus.ON and heating_burn:
            if self._flame_on_at is None:
                self._flame_on_at = monotonic()

            if monotonic() - self._flame_on_at <= HEATER_STARTUP_TIMEFRAME:
                self._last_boiler_temperature = (
                    self._alpha * boiler.flow_temperature
                    + (1 - self._alpha) * self._last_boiler_temperature
                )

                _LOGGER.debug(
                    "Updated last boiler temperature with weighted average during startup phase."
                )
            else:
                self._last_boiler_temperature = boiler.flow_temperature
                self._floor_observed = True
                _LOGGER.debug("Updated last boiler temperature to %.1f°C", boiler.flow_temperature)
        elif self._status == PWMStatus.ON and self._flame_on_at is not None:
            self._flame_on_at = None
            self._floor_observed = False
            _LOGGER.info("The heating burn stopped, the next one restarts the warm-up window.")

        self._duty_cycle = self._calculate_duty_cycle(
            requested_setpoint, self._last_boiler_temperature, boiler
        )

        # Control the adjusted setpoint
        if (
            flame.is_active
            and boiler.status
            not in (
                BoilerStatus.PUMP_STARTING,
                BoilerStatus.BELOW_SETPOINT,
                BoilerStatus.OVERSHOOT_HANDLING,
            )
            and flame.latest_on_time_seconds is not None
            and flame.latest_on_time_seconds > FLAME_SETTLE_SECONDS
        ):
            target = boiler.flow_temperature - 3
            self._setpoint = self._setpoint_adjuster.adjust(target_setpoint=target)
            _LOGGER.debug(
                "Adjusting setpoint for active flame - "
                "Flow temp: %.1f°C, Target: %.1f°C, New setpoint: %.1f°C",
                boiler.flow_temperature,
                target,
                self._setpoint,
            )
        elif flame.is_inactive and (
            flame.average_on_time_seconds is None
            or flame.average_on_time_seconds < SHORT_FLAME_CYCLE_SECONDS
        ):
            target = boiler.flow_temperature + 10
            self._setpoint = self._setpoint_adjuster.force(target_setpoint=target)
            _LOGGER.debug(
                "Forcing setpoint up due to short flame cycles - "
                "Flow temp: %.1f°C, Target: %.1f°C, New setpoint: %.1f°C",
                boiler.flow_temperature,
                target,
                self._setpoint,
            )
        elif self._setpoint_adjuster.current is not None:
            self._setpoint = self._setpoint_adjuster.current
            _LOGGER.debug("Maintaining current setpoint at %.1f°C", self._setpoint)

        if (
            # Check if we are above the overshoot temperature
            boiler.status == BoilerStatus.COOLING_DOWN
            and self._setpoint is not None
            and math.floor(requested_setpoint) > math.floor(self._setpoint)
        ):
            _LOGGER.info("Setpoint stabilization detected, disabling Pulse Width Modulation.")
            self.disable()
            return

        if self._status == PWMStatus.ON and self._waiting_for_flame_on:
            if heating_burn:
                self._waiting_for_flame_on = False
                self._flame_on_at = self._last_update = monotonic()
                _LOGGER.info("The ON phase is synced to the flame ignition.")
            elif (
                elapsed >= PWM_IGNITION_TIMEOUT_SECONDS
                or self._duty_cycle[0] < HEATER_STARTUP_TIMEFRAME
            ):
                self._waiting_for_flame_on = False
                self._status = PWMStatus.OFF
                self._last_update = monotonic()
                _LOGGER.warning("No ignition in time or no demand left. Switching to OFF state.")

            return

        if (
            self._status == PWMStatus.ON
            and sum(ended >= self._last_update for ended in flame.cut_short_burn_ends)
            >= Flame.PWM_SHORT_BURNS_THRESHOLD
        ):
            self._status = PWMStatus.OFF
            # The off time counts from the planned end of the on time, so the cycle keeps its length
            self._last_update += self._duty_cycle[0]
            _LOGGER.info(
                "The boiler cut short two burns in this duty cycle. Switching to OFF state."
            )
            return

        # State transitions for PWM
        if (
            self._status != PWMStatus.ON
            and self._duty_cycle[0] >= HEATER_STARTUP_TIMEFRAME
            and (elapsed >= self._duty_cycle[1] or self._status == PWMStatus.IDLE)
        ):
            if self.cycles_this_hour >= self._cycles.maximum_count:
                _LOGGER.info("Reached max cycles per hour, preventing new duty cycle.")
                self._status = PWMStatus.OFF
                return

            self._cycle_starts.append(monotonic())
            self._status = PWMStatus.ON
            self._last_update = monotonic()
            self._waiting_for_flame_on = not heating_burn
            self._flame_on_at = monotonic() if heating_burn else None
            self._floor_observed = False
            if not boiler.hot_water_active:
                self._last_boiler_temperature = boiler.flow_temperature
            _LOGGER.info(
                "Starting new duty cycle (ON state). Current CYCLES count: %d",
                self.cycles_this_hour,
            )
            return

        if self._status != PWMStatus.OFF and (
            self._duty_cycle[0] < HEATER_STARTUP_TIMEFRAME
            or (elapsed >= self._duty_cycle[0] and self._duty_cycle[1] > 0)
            or self._status == PWMStatus.IDLE
        ):
            self._status = PWMStatus.OFF
            self._last_update = monotonic()
            _LOGGER.info("Duty cycle completed. Switching to OFF state.")
            return

        _LOGGER.debug("Cycle time elapsed: %.0f seconds in state: %s", elapsed, self._status)

    def _calculate_duty_cycle(
        self, requested_setpoint: float, boiler_temperature: float, boiler: BoilerState
    ) -> tuple[int, int]:
        """Calculate the duty cycle in seconds from the PID output and heating curve value."""
        base_offset = self._heating_curve.base_offset

        # Ensure the boiler temperature is above the base offset
        boiler_temperature = max(boiler_temperature, base_offset + 1)

        # Calculate duty cycle percentage
        self._last_duty_cycle_percentage = (requested_setpoint - base_offset) / (
            boiler_temperature - base_offset
        )
        self._last_duty_cycle_percentage = min(max(self._last_duty_cycle_percentage, 0.0), 1.0)

        _LOGGER.debug(
            "Duty cycle calculation - Requested setpoint: %.1f°C, Boiler temperature: %.1f°C, "
            "Duty cycle percentage: %.2f%%",
            requested_setpoint,
            boiler_temperature,
            self._last_duty_cycle_percentage * 100,
        )

        # If automatic duty cycle control is disabled
        if not self._automatic_duty_cycle:
            on_time = self._last_duty_cycle_percentage * self._cycles.maximum_time
            off_time = (1 - self._last_duty_cycle_percentage) * self._cycles.maximum_time

            _LOGGER.debug(
                "Calculated on_time: %.0f seconds, off_time: %.0f seconds.", on_time, off_time
            )

            return int(on_time), int(off_time)

        # Handle special low-duty cycle cases
        if self._last_duty_cycle_percentage < self._min_duty_cycle_percentage:
            if boiler.flame_active and not boiler.hot_water_active:
                on_time = self._on_time_lower_threshold
                off_time = self._on_time_max_threshold - self._on_time_lower_threshold

                _LOGGER.debug(
                    "Special low-duty case with flame active. "
                    "Setting on_time: %d seconds, off_time: %d seconds.",
                    on_time,
                    off_time,
                )

                return int(on_time), int(off_time)

            _LOGGER.debug(
                "Special low-duty case without flame. "
                "Setting on_time: 0 seconds, off_time: %d seconds.",
                self._on_time_max_threshold,
            )
            return 0, int(self._on_time_max_threshold)

        # Mapping duty cycle ranges to on/off times
        if self._last_duty_cycle_percentage <= self._duty_cycle_lower_threshold:
            on_time = self._on_time_lower_threshold
            off_time = (
                self._on_time_lower_threshold / self._last_duty_cycle_percentage
            ) - self._on_time_lower_threshold

            _LOGGER.debug(
                "Low duty cycle range, cycles this hour: %d. "
                "Calculated on_time: %d seconds, off_time: %d seconds.",
                self.cycles_this_hour,
                on_time,
                off_time,
            )

            return int(on_time), int(off_time)

        if self._last_duty_cycle_percentage <= self._duty_cycle_upper_threshold:
            on_time = self._on_time_upper_threshold * self._last_duty_cycle_percentage
            off_time = self._on_time_upper_threshold * (1 - self._last_duty_cycle_percentage)

            _LOGGER.debug(
                "Mid-range duty cycle, cycles this hour: %d. "
                "Calculated on_time: %d seconds, off_time: %d seconds.",
                self.cycles_this_hour,
                on_time,
                off_time,
            )

            return int(on_time), int(off_time)

        if self._last_duty_cycle_percentage <= self._max_duty_cycle_percentage:
            on_time = (
                self._on_time_lower_threshold / (1 - self._last_duty_cycle_percentage)
                - self._on_time_lower_threshold
            )
            off_time = self._on_time_lower_threshold

            _LOGGER.debug(
                "High duty cycle range, cycles this hour: %d. "
                "Calculated on_time: %d seconds, off_time: %d seconds.",
                self.cycles_this_hour,
                on_time,
                off_time,
            )

            return int(on_time), int(off_time)

        # Handle cases where the duty cycle exceeds the maximum allowed percentage
        on_time = self._on_time_max_threshold
        off_time = 0

        _LOGGER.debug(
            "Maximum duty cycle exceeded. Setting on_time: %d seconds, off_time: %d seconds.",
            on_time,
            off_time,
        )
        return int(on_time), int(off_time)

    @property
    def cycles_this_hour(self) -> int:
        """Number of duty cycles started in the last hour."""
        return len(self._cycle_starts)

    @property
    def switched_at(self) -> float | None:
        """Wall-clock time of the last phase switch, or None while idle."""
        if self._status == PWMStatus.IDLE:
            return None

        return time() - (monotonic() - self._last_update)

    @property
    def boiler_temperature(self) -> float | None:
        """The learned boiler temperature used for the duty cycle."""
        return self._last_boiler_temperature

    @property
    def floor_observed(self) -> bool:
        """Whether a settled heating burn of the current ON phase set the boiler temperature."""
        return self._floor_observed and self._status == PWMStatus.ON

    @property
    def cycle_starts(self) -> list[float]:
        """Wall-clock start times of the duty cycles in the last hour."""
        offset = time() - monotonic()
        return [start + offset for start in self._cycle_starts]

    @property
    def maximum_cycle_seconds(self) -> float:
        """Return the longest cycle the duty cycle calculation can produce."""
        return self._on_time_max_threshold

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def status(self) -> PWMStatus:
        return self._status

    @property
    def state(self) -> PWMState:
        return PWMState(status=self._status, enabled=self._enabled, duty_cycle=self._duty_cycle)

    @property
    def duty_cycle(self) -> tuple[int, int] | None:
        """Current duty cycle as a tuple of (on_time, off_time) in seconds, or None if inactive."""
        return self._duty_cycle

    @property
    def last_duty_cycle_percentage(self) -> float | None:
        """Returns the last calculated duty cycle percentage."""
        return (
            round(self._last_duty_cycle_percentage * 100, 2)
            if self._last_duty_cycle_percentage is not None
            else None
        )

    @property
    def setpoint(self) -> float:
        """Returns the adjusted setpoint when running an ON duty cycle."""
        return self._setpoint or MINIMUM_SETPOINT
