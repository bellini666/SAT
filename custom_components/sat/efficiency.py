"""Measure the weather-corrected heat demand of the house from a gas meter's statistics."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from statistics import median
from typing import TYPE_CHECKING

from homeassistant.components import sensor
from homeassistant.components.recorder import DOMAIN as RECORDER_DOMAIN
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import (
    StatisticsRow,
    get_metadata,
    statistics_during_period,
)
from homeassistant.const import UnitOfTemperature
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .helpers import float_value

if TYPE_CHECKING:
    from datetime import datetime

    from homeassistant.core import HomeAssistant

HISTORY_DAYS = 800
REFRESH_INTERVAL = timedelta(hours=24)

DEGREE_DAY_BASE_CELSIUS = 18.0

WINDOW_DAYS = 365
MINIMUM_DAYS = 30
MINIMUM_DEGREE_DAYS = 300.0
COMPARISON_MINIMUM_DAYS = 329

BASELOAD_MINIMUM_DAYS = 14
BASELOAD_MAXIMUM_DEGREE_DAYS = 1.0


@dataclass(frozen=True, slots=True)
class EfficiencyDay:
    """Gas use and heating need of a single day."""

    date: date
    gas: float
    degree_days: float


@dataclass(frozen=True, slots=True)
class EfficiencyPeriod:
    """Gas needed for heating over a period, corrected for the weather."""

    days: int
    baseload: float
    degree_days: float
    gas_per_degree_day: float


@dataclass(frozen=True, slots=True)
class EfficiencyReport:
    """Current heat demand compared with the same period a year earlier."""

    unit: str | None = None
    current: EfficiencyPeriod | None = None
    previous: EfficiencyPeriod | None = None

    @property
    def change_percentage(self) -> float | None:
        if self.current is None or self.previous is None or self.previous.gas_per_degree_day <= 0:
            return None

        if (
            self.current.days < COMPARISON_MINIMUM_DAYS
            or self.previous.days < COMPARISON_MINIMUM_DAYS
        ):
            return None

        return round(
            (self.current.gas_per_degree_day - self.previous.gas_per_degree_day)
            / self.previous.gas_per_degree_day
            * 100,
            1,
        )


def _date(row: StatisticsRow) -> date:
    return dt_util.as_local(dt_util.utc_from_timestamp(row["start"])).date()


def merge_temperatures(sources: list[list[StatisticsRow]]) -> dict[date, float]:
    """Combine temperature statistics, where earlier sources take precedence."""
    merged: dict[date, float] = {}

    for rows in sources:
        for row in rows:
            if (mean := float_value(row.get("mean"))) is not None:
                merged.setdefault(_date(row), mean)

    return merged


def pair_days(
    gas_rows: list[StatisticsRow], temperatures: dict[date, float]
) -> list[EfficiencyDay]:
    """Pair the gas use of each day with its heating need."""
    daily: dict[date, float] = {}

    for row in gas_rows:
        if (change := float_value(row.get("change"))) is not None and change >= 0:
            daily[_date(row)] = change

    return [
        EfficiencyDay(
            date=day, gas=gas, degree_days=max(0.0, DEGREE_DAY_BASE_CELSIUS - temperature)
        )
        for day, gas in daily.items()
        if (temperature := temperatures.get(day)) is not None
    ]


def _period(days: list[EfficiencyDay]) -> EfficiencyPeriod | None:
    degree_days = sum(day.degree_days for day in days)

    if len(days) < MINIMUM_DAYS or degree_days < MINIMUM_DEGREE_DAYS:
        return None

    warm_days = [day.gas for day in days if day.degree_days < BASELOAD_MAXIMUM_DEGREE_DAYS]
    baseload = median(warm_days) if len(warm_days) >= BASELOAD_MINIMUM_DAYS else 0.0
    heating_gas = max(0.0, sum(day.gas - baseload for day in days))

    return EfficiencyPeriod(
        days=len(days),
        baseload=round(baseload, 3),
        degree_days=round(degree_days, 1),
        gas_per_degree_day=round(heating_gas / degree_days, 3),
    )


def _window(days: list[EfficiencyDay], end: date) -> list[EfficiencyDay]:
    return [day for day in days if end - timedelta(days=WINDOW_DAYS) <= day.date < end]


def build_report(
    gas_rows: list[StatisticsRow], unit: str | None, temperatures: dict[date, float], today: date
) -> EfficiencyReport:
    """Derive the efficiency report of the last year and the year before from daily statistics."""
    days = pair_days(gas_rows, temperatures)

    return EfficiencyReport(
        unit=unit,
        current=_period(_window(days, today)),
        previous=_period(_window(days, today - timedelta(days=WINDOW_DAYS))),
    )


class EfficiencyMonitor:
    """Refresh the efficiency report from the recorder."""

    def __init__(
        self, entry_id: str, gas_meter_entity_id: str | None, outside_entity_ids: list[str]
    ) -> None:
        self._entry_id = entry_id
        self._gas_meter_entity_id = gas_meter_entity_id
        self._outside_entity_ids = [
            entity_id
            for entity_id in outside_entity_ids
            if entity_id.startswith(f"{sensor.DOMAIN}.")
        ]

        self.hass: HomeAssistant | None = None
        self.report: EfficiencyReport = EfficiencyReport()

    async def async_refresh(self, _now: datetime | None = None) -> None:
        """Replace the report with one based on the current statistics."""
        hass, gas_id = self.hass, self._gas_meter_entity_id

        if hass is None or gas_id is None or RECORDER_DOMAIN not in hass.config.components:
            return

        mirror_id = er.async_get(hass).async_get_entity_id(
            sensor.DOMAIN, DOMAIN, f"{self._entry_id}-outside-temperature"
        )
        statistic_ids = {gas_id, *self._outside_entity_ids}
        if mirror_id is not None:
            statistic_ids.add(mirror_id)

        instance = get_instance(hass)
        rows = await instance.async_add_executor_job(
            statistics_during_period,
            hass,
            dt_util.utcnow() - timedelta(days=HISTORY_DAYS),
            dt_util.start_of_local_day(),
            statistic_ids,
            "day",
            {"temperature": UnitOfTemperature.CELSIUS},
            {"change", "mean"},
        )
        metadata = await instance.async_add_executor_job(
            lambda: get_metadata(hass, statistic_ids={gas_id})
        )

        sensors = sorted(
            (rows[entity_id] for entity_id in self._outside_entity_ids if rows.get(entity_id, [])),
            key=lambda items: items[0]["start"],
        )
        mirror_rows = rows.get(mirror_id, []) if mirror_id is not None else []

        self.report = build_report(
            rows.get(gas_id, []),
            metadata[gas_id][1]["unit_of_measurement"] if gas_id in metadata else None,
            merge_temperatures([*sensors, mirror_rows]),
            dt_util.now().date(),
        )
