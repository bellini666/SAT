"""Fit the heating curve coefficient over a whole season from long-term statistics."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from math import floor
from statistics import median
from typing import TYPE_CHECKING

from homeassistant.components import sensor
from homeassistant.components.recorder import DOMAIN as RECORDER_DOMAIN
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import StatisticsRow, statistics_during_period
from homeassistant.const import UnitOfTemperature
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .helpers import weighted_median

if TYPE_CHECKING:
    from datetime import datetime

    from homeassistant.core import HomeAssistant

HISTORY_DAYS = 180
REFRESH_INTERVAL = timedelta(hours=1)

MINIMUM_HOURS = 48
MINIMUM_DAYS = 5

BIN_WIDTH_CELSIUS = 3
BIN_MINIMUM_HOURS = 12

COMPARISON_MINIMUM_HOURS = 24
MISMATCH_MINIMUM_DIFFERENCE = 0.5

WEIGHT_REFERENCE_CELSIUS = 20.0


@dataclass(frozen=True, slots=True)
class SeasonalCurveHour:
    """Hourly mean of the implied coefficient and the outside temperature it was seen at."""

    start: float
    coefficient: float
    outside_temperature: float


@dataclass(frozen=True, slots=True)
class SeasonalCurveBin:
    """Implied coefficient within one band of outside temperatures."""

    hours: int
    coefficient: float
    minimum_temperature: int


@dataclass(frozen=True, slots=True)
class SeasonalCurveFit:
    """Coefficient fitted over the season and how it differs with the weather."""

    hours: int = 0
    days: int = 0
    coefficient: float | None = None
    cold_coefficient: float | None = None
    mild_coefficient: float | None = None
    bins: list[SeasonalCurveBin] = field(default_factory=list)

    @property
    def is_mismatch(self) -> bool:
        """Return whether one coefficient cannot suit both cold and mild weather."""
        if self.cold_coefficient is None or self.mild_coefficient is None:
            return False

        return abs(self.cold_coefficient - self.mild_coefficient) >= MISMATCH_MINIMUM_DIFFERENCE


def pair_hours(
    coefficients: list[StatisticsRow], temperatures: list[StatisticsRow]
) -> list[SeasonalCurveHour]:
    """Pair the hourly coefficient means with the outside temperature of the same hour."""
    outside = {row["start"]: mean for row in temperatures if (mean := row.get("mean")) is not None}

    return [
        SeasonalCurveHour(
            start=row["start"], coefficient=mean, outside_temperature=outside[row["start"]]
        )
        for row in coefficients
        if (mean := row.get("mean")) is not None and row["start"] in outside
    ]


def _side_coefficient(hours: list[SeasonalCurveHour]) -> float | None:
    if len(hours) < COMPARISON_MINIMUM_HOURS:
        return None

    return round(median(hour.coefficient for hour in hours), 2)


def fit_season(hours: list[SeasonalCurveHour]) -> SeasonalCurveFit:
    """Fit one coefficient over the hours, weighted by how cold it was."""
    days = len({dt_util.as_local(dt_util.utc_from_timestamp(hour.start)).date() for hour in hours})

    if len(hours) < MINIMUM_HOURS or days < MINIMUM_DAYS:
        return SeasonalCurveFit(hours=len(hours), days=days)

    coefficient = weighted_median(
        [hour.coefficient for hour in hours],
        [max(1.0, WEIGHT_REFERENCE_CELSIUS - hour.outside_temperature) for hour in hours],
    )

    split = median(hour.outside_temperature for hour in hours)
    grouped: dict[int, list[float]] = {}
    for hour in hours:
        minimum_temperature = (
            floor(hour.outside_temperature / BIN_WIDTH_CELSIUS) * BIN_WIDTH_CELSIUS
        )
        grouped.setdefault(minimum_temperature, []).append(hour.coefficient)

    return SeasonalCurveFit(
        days=days,
        hours=len(hours),
        coefficient=round(coefficient, 2) if coefficient is not None else None,
        bins=[
            SeasonalCurveBin(
                hours=len(coefficients),
                coefficient=round(median(coefficients), 2),
                minimum_temperature=minimum_temperature,
            )
            for minimum_temperature, coefficients in sorted(grouped.items())
            if len(coefficients) >= BIN_MINIMUM_HOURS
        ],
        cold_coefficient=_side_coefficient(
            [hour for hour in hours if hour.outside_temperature <= split]
        ),
        mild_coefficient=_side_coefficient(
            [hour for hour in hours if hour.outside_temperature > split]
        ),
    )


class SeasonalCurveMonitor:
    """Refresh the seasonal fit from the recorder."""

    def __init__(self, entry_id: str) -> None:
        self._entry_id = entry_id
        self.hass: HomeAssistant | None = None
        self.fit: SeasonalCurveFit = SeasonalCurveFit()

    async def async_refresh(self, _now: datetime | None = None) -> None:
        """Replace the fit with one based on the current statistics."""
        if self.hass is None or RECORDER_DOMAIN not in self.hass.config.components:
            return

        registry = er.async_get(self.hass)
        coefficient_id = registry.async_get_entity_id(
            sensor.DOMAIN, DOMAIN, f"{self._entry_id}-implied-curve-coefficient"
        )
        temperature_id = registry.async_get_entity_id(
            sensor.DOMAIN, DOMAIN, f"{self._entry_id}-outside-temperature"
        )

        if coefficient_id is None or temperature_id is None:
            return

        rows = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            dt_util.utcnow() - timedelta(days=HISTORY_DAYS),
            None,
            {coefficient_id, temperature_id},
            "hour",
            {"temperature": UnitOfTemperature.CELSIUS},
            {"mean"},
        )

        self.fit = fit_season(
            pair_hours(rows.get(coefficient_id, []), rows.get(temperature_id, []))
        )
