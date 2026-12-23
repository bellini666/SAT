"""Learn how fast each room recovers, to know when heating has to start."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import timedelta
from math import ceil, floor
from statistics import fmean, median
from typing import TYPE_CHECKING, TypedDict

from homeassistant.components import weather
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN

if TYPE_CHECKING:
    from datetime import datetime

    from homeassistant.core import HomeAssistant

    from .room_balance import BoilerObservation, RoomObservation

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
HISTORY_RETENTION_DAYS = 180

RECOVERY_MINIMUM_SHORTFALL_CELSIUS = 1.0
RECOVERY_FINISHED_SHORTFALL_CELSIUS = 0.1
RECOVERY_MAXIMUM_DROP_CELSIUS = 0.5
RECOVERY_MAXIMUM_SECONDS = 12 * 60 * 60

BAND_WIDTH_CELSIUS = 5
MINIMUM_EPISODES = 3
# Starting a little early costs less than being late
LEAD_TIME_MARGIN = 1.1
FORECAST_MAXIMUM_GAP_SECONDS = 3 * 60 * 60


class RecoveryEpisode(TypedDict):
    """A completed recovery of a room back to its target."""

    date: str
    room_id: str
    rate_per_hour: float
    outside_temperature: float | None


class PreheatData(TypedDict):
    episodes: list[RecoveryEpisode]


def preheat_store(hass: HomeAssistant, entry_id: str) -> Store[PreheatData]:
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.preheat")


@dataclass(frozen=True, slots=True)
class PreheatRate:
    """Recovery rate learned for a room and the number of episodes behind it."""

    episodes: int
    rate_per_hour: float

    def lead_minutes(self, deficit: float) -> int:
        """Return the minutes needed to close the deficit, leaning towards being early."""
        return ceil(max(deficit, 0.0) / self.rate_per_hour * 60 * LEAD_TIME_MARGIN)


@dataclass(frozen=True, slots=True)
class LearnedRates:
    """Rates of a room, overall and per band of outside temperatures."""

    episodes: int
    overall: PreheatRate | None
    bands: dict[int, PreheatRate]


@dataclass(slots=True)
class Recovery:
    """A room on its way back to its target."""

    started_at: float
    target: float
    temperature: float
    outside_temperatures: list[float] = field(default_factory=list)


def _band(outside_temperature: float) -> int:
    return floor(outside_temperature / BAND_WIDTH_CELSIUS) * BAND_WIDTH_CELSIUS


def _rate(rates: list[float]) -> PreheatRate | None:
    if len(rates) < MINIMUM_EPISODES:
        return None

    return PreheatRate(episodes=len(rates), rate_per_hour=float(median(rates)))


class PreheatMonitor:
    """Learn the recovery rate of every room per band of outside temperatures."""

    def __init__(self) -> None:
        self._store: Store[PreheatData] | None = None
        self._episodes: list[RecoveryEpisode] = []
        self._recoveries: dict[str, Recovery] = {}
        self._learned: dict[str, LearnedRates] = {}
        self._failed_forecasts: set[str] = set()

    async def async_added_to_hass(self, hass: HomeAssistant, entry_id: str) -> None:
        """Restore the episodes from storage when the integration loads."""
        self._store = preheat_store(hass, entry_id)

        if data := await self._store.async_load():
            self._episodes = data["episodes"]
            self._learned.clear()

        _LOGGER.debug("Restored %d recovery episodes.", len(self._episodes))

    def learned(self, room_id: str) -> LearnedRates:
        """Return what the recoveries of a room taught, kept until one of any room completes."""
        if (learned := self._learned.get(room_id)) is not None:
            return learned

        rates: list[float] = []
        grouped: dict[int, list[float]] = {}
        for episode in self._episodes:
            if episode["room_id"] != room_id:
                continue

            rates.append(episode["rate_per_hour"])
            if episode["outside_temperature"] is not None:
                grouped.setdefault(_band(episode["outside_temperature"]), []).append(rates[-1])

        learned = LearnedRates(
            episodes=len(rates),
            overall=_rate(rates),
            bands={
                band: rate
                for band, band_rates in sorted(grouped.items())
                if (rate := _rate(band_rates)) is not None
            },
        )
        self._learned[room_id] = learned

        return learned

    def rate(self, room_id: str, outside_temperature: float | None) -> PreheatRate | None:
        """Return the rate of the closest band, or over every episode without one."""
        learned = self.learned(room_id)
        if outside_temperature is None or not learned.bands:
            return learned.overall

        wanted = _band(outside_temperature)
        return learned.bands[min(learned.bands, key=lambda band: abs(band - wanted))]

    async def async_forecast_temperature(
        self, hass: HomeAssistant, entity_ids: list[str], moment: datetime
    ) -> float | None:
        """Return the temperature the first weather entity with a nearby forecast expects."""
        for entity_id in entity_ids:
            if not entity_id.startswith(f"{weather.DOMAIN}."):
                continue

            try:
                response = await hass.services.async_call(
                    weather.DOMAIN,
                    weather.SERVICE_GET_FORECASTS,
                    {"entity_id": entity_id, "type": "hourly"},
                    blocking=True,
                    return_response=True,
                )
            except HomeAssistantError as exception:
                # The blueprint asks every 5 minutes
                if entity_id not in self._failed_forecasts:
                    self._failed_forecasts.add(entity_id)
                    _LOGGER.warning(
                        "Unable to read the hourly forecast of %s: %s", entity_id, exception
                    )
                continue

            self._failed_forecasts.discard(entity_id)
            forecasts = response.get(entity_id) if response is not None else None
            entries = forecasts.get("forecast") if isinstance(forecasts, dict) else None
            if not isinstance(entries, list):
                continue

            nearby = [
                (gap, float(temperature))
                for entry in entries
                if isinstance(entry, dict)
                and isinstance(temperature := entry.get("temperature"), (int, float))
                and (forecast_at := dt_util.parse_datetime(str(entry.get("datetime")))) is not None
                and (gap := abs((dt_util.as_utc(forecast_at) - moment).total_seconds()))
                <= FORECAST_MAXIMUM_GAP_SECONDS
            ]
            if nearby:
                return min(nearby)[1]

        return None

    def observe(self, boiler: BoilerObservation, rooms: list[RoomObservation], now: float) -> None:
        """Follow every room from falling behind its target until it is back."""
        for room in rooms:
            recovery = self._recoveries.pop(room.room_id, None)

            if (
                room.target is None
                or room.temperature is None
                or room.shortfall is None
                or room.window_open
                or room.valve_alarm is True
            ):
                continue

            # Reaching a lowered target says nothing about how fast the room warms
            if recovery is not None and recovery.target != room.target:
                recovery = None

            # The valve closes as the room arrives, so the arrival counts without a supply
            if recovery is not None and room.shortfall <= RECOVERY_FINISHED_SHORTFALL_CELSIUS:
                self._record(room.room_id, recovery, room.temperature, now)
                continue

            if not boiler.supplying or (
                recovery is not None
                and (
                    now - recovery.started_at > RECOVERY_MAXIMUM_SECONDS
                    or room.temperature < recovery.temperature - RECOVERY_MAXIMUM_DROP_CELSIUS
                )
            ):
                continue

            if recovery is None:
                if room.shortfall < RECOVERY_MINIMUM_SHORTFALL_CELSIUS:
                    continue

                recovery = Recovery(now, room.target, room.temperature)

            if boiler.outside_temperature is not None:
                recovery.outside_temperatures.append(boiler.outside_temperature)

            self._recoveries[room.room_id] = recovery

    def _record(self, room_id: str, recovery: Recovery, temperature: float, now: float) -> None:
        hours = (now - recovery.started_at) / 3600
        rate = (temperature - recovery.temperature) / hours if hours > 0 else 0.0
        if rate <= 0:
            return

        today = dt_util.as_local(dt_util.utc_from_timestamp(now)).date()
        cutoff = (today - timedelta(days=HISTORY_RETENTION_DAYS)).isoformat()
        self._episodes = [
            *(episode for episode in self._episodes if episode["date"] >= cutoff),
            {
                "date": today.isoformat(),
                "room_id": room_id,
                "rate_per_hour": round(rate, 3),
                "outside_temperature": (
                    round(fmean(recovery.outside_temperatures), 1)
                    if recovery.outside_temperatures
                    else None
                ),
            },
        ]

        self._learned.clear()

        if self._store is not None:
            self._store.async_delay_save(lambda: {"episodes": self._episodes})
