"""Wind speed from a wind sensor or a weather entity."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from statistics import mean
from typing import TYPE_CHECKING

from homeassistant.components import sensor, weather
from homeassistant.components.recorder import DOMAIN as RECORDER_DOMAIN
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import StatisticsRow, statistics_during_period
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfSpeed,
)
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import SpeedConverter

from .const import DOMAIN
from .helpers import float_value, is_state_stale

if TYPE_CHECKING:
    from collections.abc import Mapping

    from homeassistant.core import HomeAssistant, State

WIND_SMOOTHING_WINDOW_SECONDS = 3600.0
WIND_HISTORY_INTERVAL_SECONDS = 3600.0
WIND_HISTORY_STARTUP_DELAY_SECONDS = 60
WIND_SPEED_UNITS = frozenset(unit.value for unit in UnitOfSpeed)


@dataclass(frozen=True, slots=True)
class WindReading:
    """Wind speed in km/h and the entity that reported it."""

    speed: float
    entity_id: str


class WindMonitor:
    """Read the wind speed from the first usable source and smooth it over the last hour."""

    def __init__(
        self, wind_sensor: str | None, outside_entity_ids: list[str], max_age_seconds: float
    ) -> None:
        self._entity_ids = self.sources(wind_sensor, outside_entity_ids)
        self._max_age_seconds = max_age_seconds
        self._observations: deque[tuple[float, WindReading]] = deque()

    @property
    def entity_ids(self) -> list[str]:
        """Return the wind sources in order of preference."""
        return self._entity_ids

    @staticmethod
    def sources(wind_sensor: str | None, outside_entity_ids: list[str]) -> list[str]:
        """Return the wind sources in order of preference."""
        entity_ids = (
            [wind_sensor]
            if wind_sensor is not None
            else [
                entity_id
                for entity_id in outside_entity_ids
                if entity_id.startswith(f"{weather.DOMAIN}.")
            ]
        )

        return sorted(
            entity_ids, key=lambda entity_id: not entity_id.startswith(f"{sensor.DOMAIN}.")
        )

    @property
    def reading(self) -> WindReading | None:
        """Return the mean wind speed of the current source over the smoothing window."""
        if not self._observations:
            return None

        entity_id = self._observations[-1][1].entity_id
        speeds = [
            reading.speed for _, reading in self._observations if reading.entity_id == entity_id
        ]

        return WindReading(speed=round(mean(speeds), 1), entity_id=entity_id)

    def observe(self, hass: HomeAssistant, now: float) -> None:
        """Record the current wind speed of the first usable source."""
        if (reading := self._read(hass)) is not None:
            self._observations.append((now, reading))

        while self._observations and self._observations[0][0] < now - WIND_SMOOTHING_WINDOW_SECONDS:
            self._observations.popleft()

    def _read(self, hass: HomeAssistant) -> WindReading | None:
        for entity_id in self._entity_ids:
            state = hass.states.get(entity_id)
            if (
                state is None
                or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE)
                or is_state_stale(state, self._max_age_seconds)
            ):
                continue

            if (speed := self._speed(state)) is not None:
                return WindReading(speed=speed, entity_id=entity_id)

        return None

    @staticmethod
    def _speed(state: State) -> float | None:
        if state.domain == weather.DOMAIN:
            value = state.attributes.get(weather.ATTR_WEATHER_WIND_SPEED)
            unit = state.attributes.get(weather.ATTR_WEATHER_WIND_SPEED_UNIT)
        else:
            value, unit = state.state, state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)

        if unit not in WIND_SPEED_UNITS:
            return None

        if (speed := float_value(value)) is None:
            return None

        return SpeedConverter.convert(speed, unit, UnitOfSpeed.KILOMETERS_PER_HOUR)


class WindHistory:
    """Hourly mean wind speeds from the long-term statistics of the recorder."""

    def __init__(self, entry_id: str, sources: list[str]) -> None:
        self._entry_id = entry_id
        self._sensor_ids = [
            entity_id for entity_id in sources if entity_id.startswith(f"{sensor.DOMAIN}.")
        ]

    @staticmethod
    def hour(timestamp: float) -> float:
        """Return the start of the hour that holds the timestamp."""
        return float(
            int(timestamp // WIND_HISTORY_INTERVAL_SECONDS) * WIND_HISTORY_INTERVAL_SECONDS
        )

    @staticmethod
    def hourly(
        rows: Mapping[str, list[StatisticsRow]], statistic_ids: list[str]
    ) -> dict[float, WindReading]:
        """Merge the hourly means, where an earlier statistic takes precedence over a later one."""
        readings: dict[float, WindReading] = {}

        for statistic_id in statistic_ids:
            for row in rows.get(statistic_id, []):
                if (mean := row.get("mean")) is not None:
                    readings.setdefault(
                        WindHistory.hour(row["start"]),
                        WindReading(speed=round(mean, 1), entity_id=statistic_id),
                    )

        return readings

    async def async_hourly(self, hass: HomeAssistant, start: float) -> dict[float, WindReading]:
        """Return the hourly mean wind speeds since the start, or nothing without a recorder."""
        if RECORDER_DOMAIN not in hass.config.components:
            return {}

        mirror_id = er.async_get(hass).async_get_entity_id(
            sensor.DOMAIN, DOMAIN, f"{self._entry_id}-wind-speed"
        )
        statistic_ids = [*self._sensor_ids, *([mirror_id] if mirror_id is not None else [])]

        if not statistic_ids:
            return {}

        rows = await get_instance(hass).async_add_executor_job(
            statistics_during_period,
            hass,
            dt_util.utc_from_timestamp(self.hour(start)),
            None,
            set(statistic_ids),
            "hour",
            {SpeedConverter.UNIT_CLASS: UnitOfSpeed.KILOMETERS_PER_HOUR},
            {"mean"},
        )

        return self.hourly(rows, statistic_ids)
