from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import date, timedelta
from statistics import linear_regression, median
from typing import TYPE_CHECKING, Any

from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

STORAGE_SAVE_DELAY_SECONDS = 300

HISTORY_RETENTION_DAYS = 400
PRESSURE_SAMPLE_INTERVAL_SECONDS = 600.0
COLD_BOILER_MAXIMUM_CELSIUS = 35.0

PRESSURE_TREND_WINDOW_DAYS = 90
PRESSURE_TREND_MINIMUM_DAYS = 14
PRESSURE_TREND_MINIMUM_LOSS_BAR = 0.3
PRESSURE_TREND_MINIMUM_SLOPE_BAR_PER_DAY = 0.01
PRESSURE_TOP_UP_MINIMUM_RISE_BAR = 0.2
PRESSURE_TOP_UP_PROBLEM_COUNT = 2


def boiler_health_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    return Store(hass, 1, f"{DOMAIN}.{entry_id}.boiler_health")


@dataclass(frozen=True, slots=True)
class PressureDay:
    """Median cold boiler pressure of a completed day."""

    date: str
    pressure: float

    @property
    def ordinal(self) -> int:
        return date.fromisoformat(self.date).toordinal()


@dataclass(slots=True)
class PressureAccumulator:
    """Cold pressure readings collected during the current day."""

    date: str
    pressures: list[float] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class PressureTrend:
    """Cold pressure development since the last top-up."""

    days: int = 0
    top_ups: int = 0
    loss_bar: float | None = None
    slope_bar_per_day: float | None = None

    @property
    def is_slow_loss(self) -> bool:
        if self.loss_bar is None or self.slope_bar_per_day is None:
            return False

        return (
            self.loss_bar >= PRESSURE_TREND_MINIMUM_LOSS_BAR
            and self.slope_bar_per_day >= PRESSURE_TREND_MINIMUM_SLOPE_BAR_PER_DAY
        )

    @property
    def is_problem(self) -> bool:
        return self.is_slow_loss or self.top_ups >= PRESSURE_TOP_UP_PROBLEM_COUNT


def evaluate_pressure_trend(days: list[PressureDay], today: int) -> PressureTrend:
    """Derive the pressure trend from the completed days inside the trend window."""
    measured = [day for day in days if day.ordinal >= today - PRESSURE_TREND_WINDOW_DAYS]

    top_up_indexes = [
        index
        for index in range(1, len(measured))
        if measured[index].pressure - measured[index - 1].pressure
        >= PRESSURE_TOP_UP_MINIMUM_RISE_BAR
    ]

    segment = measured[top_up_indexes[-1] :] if top_up_indexes else measured
    if len(segment) < PRESSURE_TREND_MINIMUM_DAYS:
        return PressureTrend(days=len(segment), top_ups=len(top_up_indexes))

    slope = linear_regression(
        [day.ordinal for day in segment], [day.pressure for day in segment]
    ).slope
    span = segment[-1].ordinal - segment[0].ordinal

    return PressureTrend(
        days=len(segment),
        top_ups=len(top_up_indexes),
        loss_bar=round(-slope * span, 3),
        slope_bar_per_day=round(-slope, 4),
    )


class BoilerHealthMonitor:
    """Keep a daily history of the cold boiler pressure that survives restarts."""

    def __init__(self) -> None:
        self._store: Store[dict[str, Any]] | None = None
        self._pressure_sampled_at: float | None = None
        self._current: PressureAccumulator | None = None
        self._days: deque[PressureDay] = deque()
        self._trend = PressureTrend()

    @property
    def trend(self) -> PressureTrend:
        return self._trend

    async def async_load(self, hass: HomeAssistant, entry_id: str) -> None:
        self._store = boiler_health_store(hass, entry_id)

        if (data := await self._store.async_load()) is None:
            return

        self._days = deque(PressureDay(**day) for day in data["days"])

        if (current := data["current"]) is not None:
            self._current = PressureAccumulator(**current)

        self._evaluate()

    def update(
        self,
        *,
        flame_active: bool,
        flow_temperature: float | None,
        pressure: float | None,
        now: float,
    ) -> None:
        """Roll the day over and sample the pressure while the boiler is cold."""
        today = dt_util.now().date()
        accumulator = self._accumulator(today)

        if pressure is None or flame_active or flow_temperature is None:
            return

        if flow_temperature > COLD_BOILER_MAXIMUM_CELSIUS:
            return

        if (
            self._pressure_sampled_at is not None
            and (now - self._pressure_sampled_at) < PRESSURE_SAMPLE_INTERVAL_SECONDS
        ):
            return

        self._pressure_sampled_at = now
        accumulator.pressures.append(pressure)

        self._schedule_save()

    def _accumulator(self, today: date) -> PressureAccumulator:
        if self._current is None:
            self._current = PressureAccumulator(date=today.isoformat())

        elif self._current.date != today.isoformat():
            if self._current.pressures:
                self._days.append(
                    PressureDay(date=self._current.date, pressure=median(self._current.pressures))
                )

            self._current = PressureAccumulator(date=today.isoformat())

            cutoff = (today - timedelta(days=HISTORY_RETENTION_DAYS)).isoformat()
            while self._days and self._days[0].date < cutoff:
                self._days.popleft()

            self._evaluate()
            self._schedule_save()

        return self._current

    def _evaluate(self) -> None:
        today = date.fromisoformat(self._current.date) if self._current else dt_util.now().date()
        self._trend = evaluate_pressure_trend(list(self._days), today.toordinal())

    def _schedule_save(self) -> None:
        if self._store is not None:
            self._store.async_delay_save(self._data_to_save, STORAGE_SAVE_DELAY_SECONDS)

    def _data_to_save(self) -> dict[str, Any]:
        return {
            "days": [{"date": day.date, "pressure": day.pressure} for day in self._days],
            "current": (
                None
                if self._current is None
                else {"date": self._current.date, "pressures": list(self._current.pressures)}
            ),
        }
