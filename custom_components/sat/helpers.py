import math
from re import sub
from time import monotonic
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt

from .const import CONF_MAXIMUM_SETPOINT, HEATING_SYSTEM_UNDERFLOOR

if TYPE_CHECKING:
    from collections.abc import Mapping

    from homeassistant.core import State


def seconds_since(start_time: float | None) -> float:
    """Calculate the elapsed seconds since a given start time, or zero if it is not valid."""
    if start_time is None:
        return 0.0

    return monotonic() - start_time


def state_age_seconds(state: State) -> float:
    """Return the age of a HA state in seconds."""
    return (dt.utcnow() - state.last_reported).total_seconds()


def is_state_stale(state: State | None, max_age_seconds: float) -> bool:
    """Return True when the state is older than max_age_seconds."""
    if state is None or max_age_seconds <= 0:
        return False

    return state_age_seconds(state) > max_age_seconds


def convert_time_str_to_seconds(time_str: str) -> int:
    """Convert a time string in the format 'HH:MM:SS' to seconds."""
    if (date_time := dt.parse_time(time_str)) is None:
        msg = f"Invalid time format. Expected 'HH:MM:SS', got '{time_str}'"
        raise ValueError(msg)

    return round((date_time.hour * 3600) + (date_time.minute * 60) + date_time.second, 0)


def configured_maximum_setpoint(options: Mapping[str, Any], heating_system: str) -> float:
    """Return the configured maximum setpoint, or the default for the heating system."""
    default = 50 if heating_system == HEATING_SYSTEM_UNDERFLOOR else 55
    return float(options.get(CONF_MAXIMUM_SETPOINT, default))


def snake_case(value: str) -> str:
    """Transform a string from CamelCase or kebab-case to snake_case."""
    return "_".join(
        sub("([A-Z][a-z]+)", r" \1", sub("([A-Z]+)", r" \1", value.replace("-", " "))).split()
    ).lower()


def float_value(value: float | str | None) -> float | None:
    """Safely convert a value to a finite float, returning None if the conversion fails."""
    if value is None:
        return None

    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except TypeError, ValueError:
        return None


def int_value(value: float | str | None) -> int | None:
    """Safely convert a value to an int, returning None if the conversion fails."""
    result = float_value(value)
    return int(result) if result is not None else None


def to_int(value: float | str | None, default: int = 0) -> int:
    """Convert to int, returning default if the conversion fails or the result is None."""
    result = int_value(value)
    return int(result) if result is not None else int(default)


def clamp(value: float, low: float, high: float | None = None) -> float:
    """Clamp to [low, high] if high is given, else to [low, +inf]."""
    if high is None:
        return max(low, value)

    return max(low, min(value, high))


def weighted_median(values: list[float], weights: list[float]) -> float | None:
    """Return the weighted median of values, or None if no value carries a positive weight."""
    order = sorted(
        (index for index, weight in enumerate(weights) if weight > 0),
        key=lambda index: values[index],
    )
    if not order:
        return None

    half_weight = sum(weights[index] for index in order) / 2
    cumulative_weight = 0.0

    for index in order:
        cumulative_weight += weights[index]
        if cumulative_weight >= half_weight:
            return float(values[index])

    return float(values[order[-1]])
