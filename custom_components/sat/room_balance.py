"""Compare how well each room is supplied with heat, from a daily history per room."""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import date, timedelta
from statistics import fmean, median
from typing import TYPE_CHECKING, TypedDict

from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN, RoomBalanceStatus

if TYPE_CHECKING:
    from collections.abc import Iterable

    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
STORAGE_SAVE_INTERVAL_SECONDS = 900.0

MAIN_ROOM_ID = "main"

HISTORY_RETENTION_DAYS = 14
SAMPLE_INTERVAL_SECONDS = 300.0
MINIMUM_DAILY_SAMPLES = 12
MINIMUM_QUALIFYING_DAYS = 5
MINIMUM_COMPARABLE_ROOMS = 2

WARM_UP_MINIMUM_SPAN_SECONDS = 1800.0
WARM_UP_MINIMUM_SHORTFALL_CELSIUS = 0.3
WARM_UP_MINIMUM_EPISODES = 3

FALLING_SHORT_CELSIUS = 0.5
HIGH_DEMAND_MINIMUM_DIFFERENCE = 0.5
UNDERSUPPLIED_MINIMUM_SIGNALS = 2
SENSOR_MISMATCH_MAXIMUM_CALLING = 0.3
SLOW_RESPONSE_RATIO = 0.67
FAST_RESPONSE_RATIO = 1.5
VALVE_SATURATED_PERCENT = 90.0
VALVE_THROTTLED_PERCENT = 30.0


@dataclass(frozen=True, slots=True)
class BoilerObservation:
    """State of the heating system at the moment the rooms were observed."""

    # The rooms can take heat, and the boiler is not busy with hot water
    supplying: bool
    heating: bool
    flow_temperature: float | None
    outside_temperature: float | None


@dataclass(frozen=True, slots=True)
class RoomObservation:
    """State of a single room at a moment in time."""

    room_id: str
    target: float | None = None
    temperature: float | None = None
    shortfall: float | None = None
    steady: bool = False
    calling: bool = False
    shape: float | None = None
    valve_position: float | None = None
    implied_coefficient: float | None = None
    window_open: bool = False
    valve_alarm: bool | None = False


class RoomSamples(TypedDict):
    """Values collected for a room during the current day."""

    calling: int
    shapes: list[float]
    shortfalls: list[float]
    valve_positions: list[float]
    warm_up_responses: list[float]
    implied_coefficients: list[float]


class RoomBalanceDay(TypedDict):
    """Summary of one room over a completed day."""

    date: str
    room_id: str
    sample_count: int
    calling_fraction: float | None
    shape: float | None
    shortfall: float | None
    valve_position: float | None
    warm_up_response: float | None
    warm_up_episodes: int
    implied_coefficient: float | None


class RoomBalanceData(TypedDict):
    current_date: str | None
    current: dict[str, RoomSamples]
    days: list[RoomBalanceDay]


def room_balance_store(hass: HomeAssistant, entry_id: str) -> Store[RoomBalanceData]:
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.room_balance")


def read_device_alarms(hass: HomeAssistant, entity_id: str) -> tuple[bool, bool | None]:
    """Return whether the device behind a climate reports an open window and a valve alarm.

    The alarm is None while its sensor is unavailable.
    """
    registry = er.async_get(hass)
    if (climate := registry.async_get(entity_id)) is None or climate.device_id is None:
        return False, False

    window_open = False
    alarms: set[str | None] = set()
    for entry in er.async_entries_for_device(registry, climate.device_id):
        if entry.domain != "binary_sensor":
            continue

        state = hass.states.get(entry.entity_id)
        value = state.state if state is not None else None
        # Some integrations register a number as the unique ID
        unique_id = str(entry.unique_id)
        if "valve_alarm" in unique_id:
            alarms.add(value)
        elif value == STATE_ON and (
            (entry.device_class or entry.original_device_class) == BinarySensorDeviceClass.WINDOW
            or "window_open" in unique_id
        ):
            window_open = True

    if STATE_ON in alarms:
        return window_open, True

    return window_open, None if alarms - {STATE_OFF} else False


@dataclass(frozen=True, slots=True)
class RoomBalance:
    """Evaluation of one room against the rest of the house."""

    status: RoomBalanceStatus = RoomBalanceStatus.INSUFFICIENT_DATA
    days: int = 0
    shape: float | None = None
    shortfall: float | None = None
    flow_premium: float | None = None
    valve_position: float | None = None
    calling_fraction: float | None = None
    warm_up_episodes: int = 0
    warm_up_response: float | None = None
    reference_warm_up_response: float | None = None
    implied_coefficient: float | None = None
    reference_coefficient: float | None = None


def _median(values: Iterable[float | None]) -> float | None:
    present = [value for value in values if value is not None]
    return float(median(present)) if present else None


def _summarize(days: list[RoomBalanceDay]) -> RoomBalance:
    qualifying = [day for day in days if day["sample_count"] >= MINIMUM_DAILY_SAMPLES]
    coefficients = [
        day["implied_coefficient"] for day in qualifying if day["implied_coefficient"] is not None
    ]
    warm_up_episodes = sum(day["warm_up_episodes"] for day in days)

    return RoomBalance(
        days=len(qualifying),
        shape=_median(day["shape"] for day in qualifying),
        shortfall=_median(day["shortfall"] for day in qualifying),
        valve_position=_median(day["valve_position"] for day in qualifying),
        calling_fraction=_median(day["calling_fraction"] for day in qualifying),
        warm_up_episodes=warm_up_episodes,
        warm_up_response=(
            _median(day["warm_up_response"] for day in days)
            if warm_up_episodes >= WARM_UP_MINIMUM_EPISODES
            else None
        ),
        implied_coefficient=(
            _median(coefficients) if len(coefficients) >= MINIMUM_QUALIFYING_DAYS else None
        ),
    )


def _evaluate_supply(room: RoomBalance) -> RoomBalance:
    """Judge a room with enough days against the reference of the comparable rooms."""
    excess_demand = (
        room.implied_coefficient - room.reference_coefficient
        if room.implied_coefficient is not None and room.reference_coefficient is not None
        else None
    )
    if excess_demand is not None and room.shape is not None:
        room = replace(room, flow_premium=round(max(0.0, excess_demand) / 4 * room.shape, 1))

    falling_short = room.shortfall is not None and room.shortfall >= FALLING_SHORT_CELSIUS
    if (
        falling_short
        and room.calling_fraction is not None
        and room.calling_fraction < SENSOR_MISMATCH_MAXIMUM_CALLING
    ):
        return replace(room, status=RoomBalanceStatus.SENSOR_MISMATCH)

    signals = sum(
        (
            falling_short,
            excess_demand is not None and excess_demand >= HIGH_DEMAND_MINIMUM_DIFFERENCE,
            room.warm_up_response is not None
            and room.reference_warm_up_response is not None
            and room.warm_up_response <= room.reference_warm_up_response * SLOW_RESPONSE_RATIO,
        )
    )
    valve_saturated = (
        room.valve_position is not None and room.valve_position >= VALVE_SATURATED_PERCENT
    )
    if signals >= UNDERSUPPLIED_MINIMUM_SIGNALS or (signals and valve_saturated):
        return replace(room, status=RoomBalanceStatus.UNDERSUPPLIED)

    return replace(room, status=RoomBalanceStatus.BALANCED)


def _takes_more_than_its_share(room: RoomBalance) -> bool:
    if room.status is not RoomBalanceStatus.BALANCED or (room.flow_premium or 0.0) > 0:
        return False

    if room.valve_position is not None and room.valve_position <= VALVE_THROTTLED_PERCENT:
        return True

    return (
        room.warm_up_response is not None
        and room.reference_warm_up_response is not None
        and room.warm_up_response >= room.reference_warm_up_response * FAST_RESPONSE_RATIO
    )


def evaluate_rooms(days: list[RoomBalanceDay]) -> dict[str, RoomBalance]:
    """Compare the rooms with each other over their completed days."""
    grouped: dict[str, list[RoomBalanceDay]] = {}
    for day in days:
        grouped.setdefault(day["room_id"], []).append(day)

    summaries = {room_id: _summarize(room_days) for room_id, room_days in grouped.items()}
    comparable = {
        room_id: room for room_id, room in summaries.items() if room.days >= MINIMUM_QUALIFYING_DAYS
    }
    if len(comparable) < MINIMUM_COMPARABLE_ROOMS:
        return summaries

    responses = [
        room.warm_up_response for room in comparable.values() if room.warm_up_response is not None
    ]
    coefficients = [
        room.implied_coefficient
        for room in comparable.values()
        if room.implied_coefficient is not None
    ]
    rooms = {
        room_id: _evaluate_supply(
            replace(
                room,
                reference_warm_up_response=(
                    _median(responses) if len(responses) >= MINIMUM_COMPARABLE_ROOMS else None
                ),
                reference_coefficient=(
                    _median(coefficients) if len(coefficients) >= MINIMUM_COMPARABLE_ROOMS else None
                ),
            )
        )
        for room_id, room in comparable.items()
    }

    # A room that heats easily is only a problem when it does so at the expense of another
    if any(room.status is RoomBalanceStatus.UNDERSUPPLIED for room in rooms.values()):
        rooms = {
            room_id: replace(room, status=RoomBalanceStatus.OVERSUPPLIED)
            if _takes_more_than_its_share(room)
            else room
            for room_id, room in rooms.items()
        }

    return summaries | rooms


@dataclass(frozen=True, slots=True)
class WarmUpPoint:
    """Temperatures seen while a room warms up."""

    timestamp: float
    temperature: float
    flow_temperature: float


class RoomBalanceMonitor:
    """Keep a daily history per room and evaluate the rooms on it."""

    def __init__(self, room_ids: list[str]) -> None:
        # A single room has nothing to be compared with
        self._room_ids: set[str] = {MAIN_ROOM_ID, *room_ids} if room_ids else set()
        self._store: Store[RoomBalanceData] | None = None
        self._saved_at: float | None = None
        self._sampled_at: float | None = None

        self._current_date: str | None = None
        self._current: dict[str, RoomSamples] = {}
        self._days: list[RoomBalanceDay] = []

        self._warm_ups: dict[str, list[WarmUpPoint]] = {}
        self._faults: set[str] = set()
        self._balances: dict[str, RoomBalance] | None = None

    async def async_added_to_hass(self, hass: HomeAssistant, entry_id: str) -> None:
        """Restore the history of the configured rooms from storage."""
        if not self._room_ids:
            return

        self._store = room_balance_store(hass, entry_id)

        if not (data := await self._store.async_load()):
            return

        self._current_date = data["current_date"]
        self._current = {
            room_id: samples
            for room_id, samples in data["current"].items()
            if room_id in self._room_ids
        }
        self._days = [day for day in data["days"] if day["room_id"] in self._room_ids]
        self._balances = None

        _LOGGER.debug("Restored %d room balance days.", len(self._days))

    async def async_will_remove_from_hass(self) -> None:
        """Write the samples recorded since the last save."""
        if self._store is not None:
            await self._store.async_save(self._data_to_save())

    @property
    def balances(self) -> dict[str, RoomBalance]:
        """Return the evaluation of every room, where a fault reported now takes precedence."""
        if self._balances is None:
            self._balances = evaluate_rooms(self._days)

        balances = {
            room_id: self._balances.get(room_id, RoomBalance()) for room_id in self._room_ids
        }

        return balances | {
            room_id: replace(balances[room_id], status=RoomBalanceStatus.ROOM_FAULT)
            for room_id in self._faults
        }

    def observe(self, boiler: BoilerObservation, rooms: list[RoomObservation], now: float) -> None:
        """Process the current state of all rooms."""
        if not self._room_ids:
            return

        self._roll_over(now)
        self._faults = {room.room_id for room in rooms if room.valve_alarm is True}

        for room in rooms:
            self._track_warm_up(boiler, room, now)

        if (
            not boiler.supplying
            or not boiler.heating
            or (self._sampled_at is not None and now - self._sampled_at < SAMPLE_INTERVAL_SECONDS)
        ):
            return

        self._sampled_at = now

        for room in rooms:
            if (
                not room.steady
                or room.shortfall is None
                or room.window_open
                or room.valve_alarm is True
            ):
                continue

            samples = self._samples(room.room_id)
            samples["calling"] += room.calling
            samples["shortfalls"].append(room.shortfall)
            if room.shape is not None:
                samples["shapes"].append(room.shape)
            if room.valve_position is not None:
                samples["valve_positions"].append(room.valve_position)
            if room.implied_coefficient is not None:
                samples["implied_coefficients"].append(room.implied_coefficient)

        if self._store is not None and (
            self._saved_at is None or now - self._saved_at >= STORAGE_SAVE_INTERVAL_SECONDS
        ):
            self._saved_at = now
            self._store.async_delay_save(self._data_to_save)

    def _samples(self, room_id: str) -> RoomSamples:
        return self._current.setdefault(
            room_id,
            {
                "calling": 0,
                "shapes": [],
                "shortfalls": [],
                "valve_positions": [],
                "warm_up_responses": [],
                "implied_coefficients": [],
            },
        )

    def _track_warm_up(self, boiler: BoilerObservation, room: RoomObservation, now: float) -> None:
        """Measure how fast a room heats, in °C per hour for every °C the flow is warmer.

        The flow is averaged between burns too: the rooms are only compared with each other, and
        with PWM no single burn is long enough to measure one.
        """
        if (
            not boiler.supplying
            or boiler.flow_temperature is None
            or room.temperature is None
            or room.shortfall is None
            or room.shortfall < WARM_UP_MINIMUM_SHORTFALL_CELSIUS
            or room.window_open
            or room.valve_alarm is True
        ):
            self._warm_ups.pop(room.room_id, None)
            return

        point = WarmUpPoint(now, room.temperature, boiler.flow_temperature)
        points = self._warm_ups.setdefault(room.room_id, [])
        points.append(point)

        if (elapsed := now - points[0].timestamp) < WARM_UP_MINIMUM_SPAN_SECONDS:
            return

        excess = fmean(item.flow_temperature - item.temperature for item in points)
        rate = (point.temperature - points[0].temperature) * 3600 / elapsed
        self._warm_ups[room.room_id] = [point]

        if rate > 0 and excess > 0:
            self._samples(room.room_id)["warm_up_responses"].append(rate / excess)

    def _roll_over(self, now: float) -> None:
        """Summarize the samples of the previous day once a new one starts."""
        today = dt_util.as_local(dt_util.utc_from_timestamp(now)).date()
        if self._current_date == today.isoformat():
            return

        if self._current_date is not None:
            for room_id, samples in self._current.items():
                sample_count = len(samples["shortfalls"])
                self._days.append(
                    {
                        "date": self._current_date,
                        "room_id": room_id,
                        "sample_count": sample_count,
                        "calling_fraction": (
                            samples["calling"] / sample_count if sample_count else None
                        ),
                        "shape": _median(samples["shapes"]),
                        "shortfall": _median(samples["shortfalls"]),
                        "valve_position": _median(samples["valve_positions"]),
                        "warm_up_response": _median(samples["warm_up_responses"]),
                        "warm_up_episodes": len(samples["warm_up_responses"]),
                        "implied_coefficient": (
                            _median(samples["implied_coefficients"])
                            if len(samples["implied_coefficients"]) >= MINIMUM_DAILY_SAMPLES
                            else None
                        ),
                    }
                )

        cutoff = today - timedelta(days=HISTORY_RETENTION_DAYS)
        self._days = [day for day in self._days if date.fromisoformat(day["date"]) >= cutoff]
        self._current = {}
        self._current_date = today.isoformat()
        self._balances = None

        if self._store is not None:
            self._saved_at = now
            self._store.async_delay_save(self._data_to_save)

    def _data_to_save(self) -> RoomBalanceData:
        return {"current_date": self._current_date, "current": self._current, "days": self._days}
