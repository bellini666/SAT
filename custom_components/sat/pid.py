from __future__ import annotations

import logging
from collections import deque
from statistics import linear_regression
from time import monotonic
from typing import TYPE_CHECKING

from .const import (
    DEADBAND,
    HEATING_SYSTEM_UNDERFLOOR,
)
from .helpers import clamp, float_value, seconds_since

if TYPE_CHECKING:
    from homeassistant.core import State

    from .errors import Error

_LOGGER = logging.getLogger(__name__)

AUTOMATIC_GAINS_VERSION_1 = 1
AUTOMATIC_GAINS_VERSION_2 = 2
AUTOMATIC_GAINS_VERSION_3 = 3

DERIVATIVE_CAP = 10.0 / 3600.0
DERIVATIVE_MINIMUM_SAMPLES = 3
DERIVATIVE_MINIMUM_SPAN_RATIO = 0.5
DERIVATIVE_DEFAULT_SENSOR_STEP = 0.1
DERIVATIVE_WINDOW_MINIMUM_SECONDS = 900
DERIVATIVE_WINDOW_MAXIMUM_SECONDS = 1800
DERIVATIVE_WINDOW_SECONDS_PER_DEGREE = 12000

# A warm-up drops at least one sensor step in this time; a slower error is a steady offset
INTEGRAL_STALL_SECONDS = 2700


class PID:
    """A proportional-integral-derivative (PID) controller."""

    def __init__(
        self,
        heating_system: str,
        automatic_gain_value: float,
        heating_curve_coefficient: float,
        derivative_time_weight: float,
        kp: float,
        ki: float,
        kd: float,
        *,
        deadband: float = DEADBAND,
        automatic_gains: bool = False,
        integral_time_limit: float = 300,
        sample_time_limit: float | None = 10,
        version: int = 3,
    ) -> None:
        """Initialize the PID controller.

        :param heating_system: The type of heating system, either "underfloor" or "radiator"
        :param automatic_gain_value: The value to fine-tune the aggression value.
        :param heating_curve_coefficient: The heating curve coefficient.
        :param derivative_time_weight: The weight to fine-tune the derivative.
        :param kp: The proportional gain of the PID controller.
        :param ki: The integral gain of the PID controller.
        :param kd: The derivative gain of the PID controller.
        :param deadband: The deadband of the PID controller.
        :param integral_time_limit: Minimum time between integral updates in seconds.
        :param sample_time_limit: Minimum time between PID updates, in seconds.
        :param version: The version of the automatic gain calculation.
        """
        self._kp: float = kp
        self._ki: float = ki
        self._kd: float = kd
        self._version: int = version
        self._deadband: float = deadband
        self._heating_system: str = heating_system
        self._automatic_gains: bool = automatic_gains
        self._automatic_gains_value: float = automatic_gain_value
        self._derivative_time_weight: float = derivative_time_weight
        self._heating_curve_coefficient: float = heating_curve_coefficient

        self._last_interval_updated: float = monotonic()
        self._integral_time_limit: float = max(integral_time_limit, 1)
        self._sample_time_limit: float | None = (
            max(sample_time_limit, 1) if sample_time_limit is not None else None
        )

        self.integral_held: bool = False
        self.coasting: bool = False
        self.coasting_error: float | None = None
        self.integral_error: float | None = None
        self.settling: bool = False
        self.integral_paused: bool = False
        self.maximum_setpoint: float | None = None

        self.reset()

    def reset(self) -> None:
        """Reset the PID controller."""
        now = monotonic()

        self._time_elapsed: float = 0.0
        self._last_updated: float = now
        self._last_interval_updated: float = now

        self._samples: dict[str, deque[tuple[float, float]]] = {}
        self._sensor_steps: dict[str, float] = {}

        self._last_error: float = 0.0
        self._previous_error: float = 0.0
        self._last_heating_curve_value: float = 0.0
        self._stall: tuple[float, float] | None = None

        # Reset integral and derivative
        self._integral: float = 0.0
        self._raw_derivative: float = 0.0

    def update(self, error: Error, heating_curve_value: float, *, force: bool = False) -> None:
        """Update the PID controller with the current error and heating curve value.

        :param error: The max error between all the target and current temperatures.
        :param heating_curve_value: The current heating curve value.
        """
        time_elapsed = seconds_since(self._last_updated)

        if error.value == self._last_error:
            self.update_derivative(error)
            return

        # Enforce minimum sample time if configured
        if (
            not force
            and self._sample_time_limit is not None
            and time_elapsed < self._sample_time_limit
        ):
            return

        # Update integral and derivative based on the previously stored error
        self.update_integral(error, heating_curve_value, force=True)
        self.update_derivative(error)

        self._time_elapsed = time_elapsed
        self._last_updated = monotonic()

        self._previous_error = self._last_error
        self._last_error = error.value

        self._last_heating_curve_value = heating_curve_value

    def update_reset(self, error: Error, heating_curve_value: float | None) -> None:
        """Update the PID controller with resetting.

        :param error: The error value for the PID controller to use in the update.
        :param heating_curve_value: The current value of the heating curve.
        """
        now = monotonic()

        self._last_updated = now
        self._last_interval_updated = now

        self._integral = 0.0
        self._time_elapsed = 0.0
        self._raw_derivative = 0.0
        self._stall = None

        self._last_error = error.value
        self._previous_error = error.value
        self._last_heating_curve_value = (
            heating_curve_value if heating_curve_value is not None else 0.0
        )

    def reset_derivative(self, error: Error, entity_id: str) -> None:
        """Drop the derivative samples of `entity_id` without touching the integral."""
        self._samples.pop(entity_id, None)
        self._sensor_steps.pop(entity_id, None)
        self._raw_derivative = 0.0

        self._last_error = error.value
        self._previous_error = error.value

    def update_integral(
        self, error: Error, heating_curve_value: float, *, force: bool = False
    ) -> None:
        """Update the integral value in the PID controller.

        :param error: The error value for the current iteration.
        :param heating_curve_value: The current value of the heating curve.
        :param force: Force an update even if the integral time limit has not been reached.
        """
        # The stall clock runs while the error sits above the deadband with demand, and restarts
        # each time the error moves by a sensor step (at least the deadband): down while it
        # recovers, and up by more than one step for a new excursion. A one-step dither does not.
        step = max(
            self._sensor_steps.get(error.entity_id, DERIVATIVE_DEFAULT_SENSOR_STEP), self._deadband
        )
        if (
            self.coasting
            or self.settling
            or error.value <= self._deadband
            or (self.integral_held and not self.integral_paused)
        ):
            self._stall = None
        elif self.integral_paused:
            # Hot water borrows the boiler for minutes, so the clock pauses instead of restarting
            if self._stall is not None:
                self._stall = (
                    self._stall[0] + monotonic() - self._last_interval_updated,
                    self._stall[1],
                )
        elif (
            self._stall is None
            or round(self._stall[1] - error.value, 3) >= step
            or round(error.value - self._stall[1], 3) > step
        ):
            self._stall = (monotonic(), error.value)

        # The integral learns from demand that persisted, which may sit below the error the
        # proportional term reacts to
        if self.coasting and self.coasting_error is not None:
            signal = self.coasting_error
        elif self.integral_error is not None:
            signal = self.integral_error
        else:
            signal = error.value

        # Without demand the error carries no information, and a held period must not
        # turn into one large delta_time once the integral moves again. Past two deadbands
        # over target something besides the boiler heats the room (sun, cooking).
        if self.integral_held or (self.coasting and not -2 * self._deadband <= signal < 0):
            self._last_interval_updated = monotonic()
            return

        if not self.coasting:
            # Reset the time if we just entered deadband
            if abs(self.last_error) > self._deadband >= abs(error.value):
                self._last_interval_updated = monotonic()

            # Hold the integral outside the deadband so a warm-up or a short excursion keeps the
            # learned bias, unless the error stopped falling: a steady offset only the integral
            # can remove
            if abs(error.value) > self._deadband and (
                self._stall is None or monotonic() - self._stall[0] < INTEGRAL_STALL_SECONDS
            ):
                self._last_interval_updated = monotonic()
                return

        # Coasting above target means the supply was more than enough, the only signal that
        # pulls the integral down; both directions are capped at the deadband edge rate
        value = clamp(signal, -self._deadband, self._deadband)

        # Past the maximum setpoint the boiler delivers no more, so raising the integral only winds
        # it up; the anchor still moves so the time spent saturated is not integrated later
        if (
            value > 0
            and self.maximum_setpoint is not None
            and heating_curve_value
            + round(self.kp * error.value, 3)
            + self.integral
            + self.derivative
            >= self.maximum_setpoint
        ):
            self._last_interval_updated = monotonic()
            return

        # Check the time limit for updating the integral term
        if not force and monotonic() - self._last_interval_updated < self._integral_time_limit:
            return

        # Update the integral value
        delta_time = seconds_since(self._last_interval_updated)
        self._integral += self.ki * value * delta_time

        # Clamp the integral value within the limit
        self._integral = min(self._integral, float(+heating_curve_value))
        self._integral = max(self._integral, float(-heating_curve_value))

        # Record the time of the latest update
        self._last_interval_updated = monotonic()

    def update_derivative(self, error: Error, alpha1: float = 0.8, alpha2: float = 0.6) -> None:
        """Update the derivative term from the slope of the measured temperature.

        The slope is a least-squares fit over a window sized to the sensor resolution, so
        target changes do not move it. It is capped, then filtered twice using low-pass
        filters with parameters `alpha1` and `alpha2`.

        :param error:  The error of the current iteration, carrying the measured temperature.
        :param alpha1: First low-pass filter parameter (0..1).
        :param alpha2: Second low-pass filter parameter (0..1).
        """
        now = monotonic()

        if error.current is not None:
            entity_samples = self._samples.setdefault(error.entity_id, deque())

            if entity_samples:
                if now - entity_samples[-1][0] < (self._sample_time_limit or 1):
                    return

                if step := round(abs(error.current - entity_samples[-1][1]), 3):
                    self._sensor_steps[error.entity_id] = min(
                        step, self._sensor_steps.get(error.entity_id, step)
                    )

            entity_samples.append((now, error.current))

        for entity_id, other_samples in list(self._samples.items()):
            while other_samples and now - other_samples[0][0] > DERIVATIVE_WINDOW_MAXIMUM_SECONDS:
                other_samples.popleft()

            if not other_samples:
                del self._samples[entity_id]
                self._sensor_steps.pop(entity_id, None)

        # Inside the deadband, or without enough history for this entity, the target is zero,
        # so the filters decay the derivative toward zero without a step
        target = 0.0
        if self.derivative_enabled:
            window = clamp(
                self._sensor_steps.get(error.entity_id, DERIVATIVE_DEFAULT_SENSOR_STEP)
                * DERIVATIVE_WINDOW_SECONDS_PER_DEGREE,
                DERIVATIVE_WINDOW_MINIMUM_SECONDS,
                DERIVATIVE_WINDOW_MAXIMUM_SECONDS,
            )
            samples = [
                sample
                for sample in self._samples.get(error.entity_id, ())
                if now - sample[0] <= window
            ]
            if (
                len(samples) >= DERIVATIVE_MINIMUM_SAMPLES
                and now - samples[0][0] >= DERIVATIVE_MINIMUM_SPAN_RATIO * window
            ):
                times, temperatures = zip(*samples, strict=True)
                target = clamp(
                    -linear_regression(times, temperatures).slope,
                    -DERIVATIVE_CAP,
                    DERIVATIVE_CAP,
                )

        filtered_derivative = alpha1 * target + (1 - alpha1) * self._raw_derivative
        self._raw_derivative = alpha2 * filtered_derivative + (1 - alpha2) * self._raw_derivative

    def restore(self, state: State) -> None:
        """Restore the PID controller from a saved state."""
        if (
            last_error := float_value(
                state.attributes.get("error_effective", state.attributes.get("error"))
            )
        ) is not None:
            self._last_error = last_error
            self._previous_error = last_error

        if (last_integral := float_value(state.attributes.get("integral"))) is not None:
            self._integral = last_integral

        if (last_heating_curve := float_value(state.attributes.get("heating_curve"))) is not None:
            self._last_heating_curve_value = last_heating_curve

        # After restore, reset timing anchors "now"
        now = monotonic()
        self._last_updated = now
        self._last_interval_updated = now

    def _get_aggression_value(self) -> float:
        if self._version == AUTOMATIC_GAINS_VERSION_1:
            return 73 if self._heating_system == HEATING_SYSTEM_UNDERFLOOR else 99

        if self._version == AUTOMATIC_GAINS_VERSION_2:
            return 73 if self._heating_system == HEATING_SYSTEM_UNDERFLOOR else 81.5

        if self._version == AUTOMATIC_GAINS_VERSION_3:
            return 8400

        msg = "Invalid version"
        raise ValueError(msg)

    @property
    def last_error(self) -> float:
        """Return the last error value used by the PID controller."""
        return self._last_error

    @property
    def previous_error(self) -> float:
        """Return the previous error value used by the PID controller."""
        return self._previous_error

    @property
    def last_updated(self) -> float:
        """Return the timestamp of the last update to the PID controller."""
        return self._last_updated

    @property
    def kp(self) -> float:
        """Return the value of kp based on the current configuration."""
        if self._automatic_gains:
            if self._version == AUTOMATIC_GAINS_VERSION_3:
                automatic_gain_value = 4 if self._heating_system == HEATING_SYSTEM_UNDERFLOOR else 3
                return round(
                    (self._heating_curve_coefficient * self._last_heating_curve_value)
                    / automatic_gain_value,
                    6,
                )

            automatic_gain_value = (
                0.243 if self._heating_system == HEATING_SYSTEM_UNDERFLOOR else 0.33
            )
            return round(
                self._automatic_gains_value * automatic_gain_value * self._last_heating_curve_value,
                6,
            )

        return float(self._kp)

    @property
    def ki(self) -> float:
        """Return the value of ki based on the current configuration."""
        if self._automatic_gains:
            if self._version == AUTOMATIC_GAINS_VERSION_1:
                return round(self._last_heating_curve_value / 73900, 6)

            if self._version == AUTOMATIC_GAINS_VERSION_2:
                return round(
                    self._automatic_gains_value * (self._last_heating_curve_value / 7200), 6
                )

            if self._version == AUTOMATIC_GAINS_VERSION_3:
                return round(self.kp / self._get_aggression_value(), 6)

            msg = "Invalid version"
            raise ValueError(msg)

        return float(self._ki)

    @property
    def kd(self) -> float:
        """Return the value of kd based on the current configuration."""
        if self._automatic_gains:
            if self._version == AUTOMATIC_GAINS_VERSION_3:
                return round(0.07 * self._get_aggression_value() * self.kp, 6)

            return round(
                self._automatic_gains_value
                * self._get_aggression_value()
                * self._derivative_time_weight
                * self._last_heating_curve_value,
                6,
            )

        return float(self._kd)

    @property
    def proportional(self) -> float:
        """Return the proportional value."""
        return round(self.kp * self._last_error, 3)

    @property
    def integral(self) -> float:
        """Return the integral value."""
        return round(self._integral, 3)

    @property
    def derivative(self) -> float:
        """Return the derivative value."""
        return round(self.kd * self._raw_derivative, 3)

    @property
    def raw_derivative(self) -> float:
        """Return the raw derivative value."""
        return round(self._raw_derivative, 6)

    @property
    def output(self) -> float:
        """Return the control output value."""
        return self.proportional + self.integral + self.derivative

    @property
    def integral_enabled(self) -> bool:
        """Return whether the updates of the integral are enabled."""
        return abs(self._last_error) <= self._deadband or (
            self._stall is not None and monotonic() - self._stall[0] >= INTEGRAL_STALL_SECONDS
        )

    @property
    def derivative_enabled(self) -> bool:
        """Return whether the updates of the derivative are enabled."""
        return abs(self._last_error) > self._deadband
