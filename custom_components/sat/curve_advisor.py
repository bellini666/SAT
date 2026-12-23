"""Recommend a heating curve coefficient from the bias the PID integral holds."""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass, replace
from datetime import timedelta
from statistics import median
from typing import TYPE_CHECKING, NotRequired, TypedDict, override

from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN, HeatingCurveConfidence, HeatingCurveRecommendation
from .helpers import clamp, weighted_median
from .wind import WindReading, wind_hour
from .wind_sensitivity import WindDay

if TYPE_CHECKING:
    from collections.abc import Mapping

    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

RECOMMENDATION_WINDOW_DAYS = 28
RECOMMENDATION_SAMPLE_WINDOW_SECONDS = 7 * 24 * 60 * 60
RECOMMENDATION_SAMPLE_INTERVAL_SECONDS = 60.0
RECOMMENDATION_COEFFICIENT_SETTLE_SECONDS = 3 * 60 * 60
RECOMMENDATION_MINIMUM_DAYS = 5
RECOMMENDATION_HIGH_CONFIDENCE_DAYS = 10
RECOMMENDATION_MINIMUM_DAILY_SAMPLES = 60
RECOMMENDATION_MINIMUM_SAMPLES = RECOMMENDATION_MINIMUM_DAYS * RECOMMENDATION_MINIMUM_DAILY_SAMPLES
RECOMMENDATION_MINIMUM_SHAPE = 4.0
RECOMMENDATION_MAXIMUM_ERROR_CELSIUS = 0.2
RECOMMENDATION_STEADY_WINDOW_SECONDS = 1800
RECOMMENDATION_STEADY_RANGE_CELSIUS = 0.4
RECOMMENDATION_MAXIMUM_SUN_ELEVATION = 0.0
RECOMMENDATION_RELIABLE_SHAPE = 8.0
RECOMMENDATION_HOLD_TOLERANCE = 0.2
RECOMMENDATION_MINIMUM_STEP_LIMIT = 0.5
RECOMMENDATION_RELATIVE_STEP_LIMIT = 0.5
RECOMMENDATION_AGREEMENT_THRESHOLD = 2 / 3
RECOMMENDATION_HIGH_CONFIDENCE_AGREEMENT = 0.8

HEATING_CURVE_SETTLE_SECONDS = 1800.0

MINIMUM_COEFFICIENT = 0.1
MAXIMUM_COEFFICIENT = 12.0

STORAGE_VERSION = 1
STORAGE_MINOR_VERSION = 2
STORAGE_SAVE_INTERVAL_SECONDS = 900.0


class HeatingCurveAdviceSampleData(TypedDict):
    shape: float
    timestamp: float
    correction: float
    wind_speed: NotRequired[float]
    wind_entity_id: NotRequired[str]


class HeatingCurveDailyEstimateData(TypedDict):
    sample_count: int
    coefficient: float
    shape: float
    wind_speed: float | None


class HeatingCurveAdvisorData(TypedDict):
    coefficient: float
    coefficient_changed_at: float | None
    samples: list[HeatingCurveAdviceSampleData]
    days: NotRequired[dict[str, HeatingCurveDailyEstimateData]]


class HeatingCurveAdvisorStore(Store[HeatingCurveAdvisorData]):
    @override
    async def _async_migrate_func(
        self,
        old_major_version: int,
        old_minor_version: int,
        old_data: HeatingCurveAdvisorData,
    ) -> HeatingCurveAdvisorData:
        """Drop samples from before 1.2, which hold the whole PID output."""
        if (old_major_version, old_minor_version) < (1, 2):
            return {**old_data, "samples": []}

        return old_data


def curve_advisor_store(hass: HomeAssistant, entry_id: str) -> HeatingCurveAdvisorStore:
    return HeatingCurveAdvisorStore(
        hass,
        STORAGE_VERSION,
        f"{DOMAIN}.{entry_id}.curve_advisor",
        minor_version=STORAGE_MINOR_VERSION,
    )


@dataclass(frozen=True, slots=True)
class HeatingCurveAdviceSample:
    """Single observation of the PID integral, the sustained correction on top of the curve."""

    shape: float
    timestamp: float
    correction: float
    wind: WindReading | None = None

    @property
    def coefficient_delta(self) -> float:
        """Return the coefficient change that would absorb this correction into the curve."""
        return 4 * self.correction / self.shape


@dataclass(frozen=True, slots=True)
class HeatingCurveDailyEstimate:
    """Coefficient implied by the samples recorded on a single day."""

    sample_count: int
    coefficient: float
    shape: float
    wind_speed: float | None


@dataclass(frozen=True, slots=True)
class HeatingCurveAdvice:
    """Heating curve evaluation output."""

    recommendation: HeatingCurveRecommendation
    confidence: HeatingCurveConfidence | None
    sample_count: int
    sample_days: int
    median_correction: float | None
    estimated_coefficient: float | None
    suggested_coefficient: float | None
    daily_coefficients: Mapping[str, float]
    daily_wind_speeds: Mapping[str, float]
    wind_days: list[WindDay]


class ErrorHistory:
    """Recent temperature errors of a room, to tell whether it holds its target."""

    def __init__(self) -> None:
        self._samples: deque[tuple[float, float]] = deque()

    def record(self, error: float, timestamp: float) -> None:
        self._samples.append((timestamp, error))

        while (
            self._samples and self._samples[0][0] < timestamp - RECOMMENDATION_STEADY_WINDOW_SECONDS
        ):
            self._samples.popleft()

    def is_steady(self) -> bool:
        """Whether the error covered the whole window and stayed in a narrow range."""
        minimum_samples = 3
        if (
            len(self._samples) < minimum_samples
            or self._samples[-1][0] - self._samples[0][0]
            < 0.8 * RECOMMENDATION_STEADY_WINDOW_SECONDS
        ):
            return False

        errors = [error for _, error in self._samples]

        return max(errors) - min(errors) <= RECOMMENDATION_STEADY_RANGE_CELSIUS

    def holds_target(self) -> bool:
        """Whether the error held steady near zero."""
        return (
            self.is_steady()
            and abs(median(error for _, error in self._samples))
            <= RECOMMENDATION_MAXIMUM_ERROR_CELSIUS
        )


class HeatingCurveAdvisor:
    """Recommend heating curve adjustments based on the sustained PID correction.

    A well-tuned curve keeps the PID integral close to zero, so the bias the integral
    holds on top of the curve is the direct measure of how far the coefficient is off.
    The proportional term is left out: it reacts to the current error, not to the curve.
    Since the curve value is base + (coefficient / 4) * shape, each sample implies a
    coefficient delta of 4 * correction / shape.

    Samples are grouped per day so a single unusual day cannot dominate the outcome:
    every qualifying day yields one estimate, weighted by shape within the day, and the
    recommendation follows the median of those estimates. An estimate outlives its samples,
    and holds the implied coefficient itself, so it stays valid when the coefficient changes.
    """

    def __init__(self, coefficient: float) -> None:
        self._coefficient = coefficient
        self._store: Store[HeatingCurveAdvisorData] | None = None
        self._saved_at: float | None = None
        self._coefficient_changed_at: float | None = None
        self._advice: HeatingCurveAdvice | None = None
        self._samples: deque[HeatingCurveAdviceSample] = deque()
        self._days: dict[str, HeatingCurveDailyEstimate] = {}

    async def async_added_to_hass(self, hass: HomeAssistant, entry_id: str, now: float) -> None:
        """Restore the recorded samples and days, and settle again after a coefficient change."""
        self._store = curve_advisor_store(hass, entry_id)

        if not (data := await self._store.async_load()):
            return

        self._coefficient_changed_at = data.get("coefficient_changed_at")
        self._days = {
            day: HeatingCurveDailyEstimate(**estimate)
            for day, estimate in data.get("days", {}).items()
        }
        self._samples = deque(
            HeatingCurveAdviceSample(
                shape=sample["shape"],
                timestamp=sample["timestamp"],
                correction=sample["correction"],
                wind=(
                    WindReading(speed=sample["wind_speed"], entity_id=sample["wind_entity_id"])
                    if sample.get("wind_speed") is not None
                    else None
                ),
            )
            for sample in data.get("samples", [])
        )

        if coefficient_change := self._coefficient - data["coefficient"]:
            # Each correction as it would have been on the new curve
            self._samples = deque(
                replace(
                    sample, correction=sample.correction - coefficient_change / 4 * sample.shape
                )
                for sample in self._samples
            )
            self._coefficient_changed_at = now
            self._store.async_delay_save(self._data_to_save)

        self._update_days()
        self._prune(now)

        _LOGGER.debug("Restored %d heating curve advisor samples.", len(self._samples))

    def record(self, sample: HeatingCurveAdviceSample) -> None:
        """Record the bias the PID integral currently holds on top of the curve."""
        if sample.shape < RECOMMENDATION_MINIMUM_SHAPE or self._settling(sample.timestamp):
            return

        if (
            self._samples
            and sample.timestamp - self._samples[-1].timestamp
            < RECOMMENDATION_SAMPLE_INTERVAL_SECONDS
        ):
            return

        self._samples.append(sample)
        self._update_days()
        self._prune(sample.timestamp)
        if self._store is not None and (
            self._saved_at is None
            or sample.timestamp - self._saved_at >= STORAGE_SAVE_INTERVAL_SECONDS
        ):
            self._saved_at = sample.timestamp
            self._store.async_delay_save(self._data_to_save)

    def clear(self) -> None:
        """Drop every recorded sample and day."""
        self._samples.clear()
        self._days.clear()
        self._advice = None

        if self._store is not None:
            self._store.async_delay_save(self._data_to_save)

    def _settling(self, now: float) -> bool:
        return (
            self._coefficient_changed_at is not None
            and now - self._coefficient_changed_at < RECOMMENDATION_COEFFICIENT_SETTLE_SECONDS
        )

    @property
    def first_timestamp_without_wind(self) -> float | None:
        """Return when the oldest sample without a wind speed was recorded."""
        return next((sample.timestamp for sample in self._samples if sample.wind is None), None)

    def backfill_wind(self, hourly: Mapping[float, WindReading]) -> int:
        """Give the samples recorded without a wind speed the mean wind speed of their hour."""
        filled = 0

        for index, sample in enumerate(self._samples):
            if (
                sample.wind is None
                and (wind := hourly.get(wind_hour(sample.timestamp))) is not None
            ):
                self._samples[index] = replace(sample, wind=wind)
                filled += 1

        if filled:
            self._update_days()

            if self._store is not None:
                self._store.async_delay_save(self._data_to_save)

        return filled

    def implied_coefficient(self, sample: HeatingCurveAdviceSample | None) -> float | None:
        """Return the coefficient that would have absorbed the correction of this sample."""
        if (
            sample is None
            or sample.shape < RECOMMENDATION_MINIMUM_SHAPE
            or self._settling(sample.timestamp)
        ):
            return None

        return round(
            clamp(
                self._coefficient + sample.coefficient_delta,
                MINIMUM_COEFFICIENT,
                MAXIMUM_COEFFICIENT,
            ),
            2,
        )

    def _update_days(self) -> None:
        """Keep the most complete estimate of every day.

        The samples of the oldest day expire one by one, which must not erode its estimate.
        """
        grouped: dict[str, list[HeatingCurveAdviceSample]] = {}
        for sample in self._samples:
            day = dt_util.as_local(dt_util.utc_from_timestamp(sample.timestamp)).date().isoformat()
            grouped.setdefault(day, []).append(sample)

        for day, day_samples in grouped.items():
            if (kept := self._days.get(day)) is not None and kept.sample_count > len(day_samples):
                continue

            coefficient_delta = weighted_median(
                [sample.coefficient_delta for sample in day_samples],
                [sample.shape for sample in day_samples],
            )
            if coefficient_delta is None:
                continue

            speeds = [sample.wind.speed for sample in day_samples if sample.wind is not None]
            self._days[day] = HeatingCurveDailyEstimate(
                sample_count=len(day_samples),
                coefficient=clamp(
                    self._coefficient + coefficient_delta, MINIMUM_COEFFICIENT, MAXIMUM_COEFFICIENT
                ),
                shape=float(median(sample.shape for sample in day_samples)),
                wind_speed=round(float(median(speeds)), 1) if speeds else None,
            )

        self._advice = None

    def _prune(self, now: float) -> None:
        while (
            self._samples
            and self._samples[0].timestamp < now - RECOMMENDATION_SAMPLE_WINDOW_SECONDS
        ):
            self._samples.popleft()

        today = dt_util.as_local(dt_util.utc_from_timestamp(now)).date()
        first_day = (today - timedelta(days=RECOMMENDATION_WINDOW_DAYS - 1)).isoformat()
        self._days = {
            day: estimate for day, estimate in sorted(self._days.items()) if day >= first_day
        }

    async def async_will_remove_from_hass(self) -> None:
        """Write the samples recorded since the last save."""
        if self._store is not None:
            await self._store.async_save(self._data_to_save())

    def _data_to_save(self) -> HeatingCurveAdvisorData:
        return {
            "coefficient": self._coefficient,
            "coefficient_changed_at": self._coefficient_changed_at,
            "samples": [
                {
                    "shape": sample.shape,
                    "timestamp": sample.timestamp,
                    "correction": sample.correction,
                    **(
                        {"wind_speed": sample.wind.speed, "wind_entity_id": sample.wind.entity_id}
                        if sample.wind is not None
                        else {}
                    ),
                }
                for sample in self._samples
            ],
            "days": {
                day: {
                    "sample_count": estimate.sample_count,
                    "coefficient": estimate.coefficient,
                    "shape": estimate.shape,
                    "wind_speed": estimate.wind_speed,
                }
                for day, estimate in self._days.items()
            },
        }

    @property
    def advice(self) -> HeatingCurveAdvice:
        """Evaluate the recorded corrections into a recommendation."""
        if self._advice is None:
            self._advice = self._evaluate()

        return self._advice

    def _evaluate(self) -> HeatingCurveAdvice:
        estimates = {
            day: estimate
            for day, estimate in self._days.items()
            if estimate.sample_count >= RECOMMENDATION_MINIMUM_DAILY_SAMPLES
        }
        if not estimates:
            return self._advice_for(
                estimates, None, recommendation=HeatingCurveRecommendation.INSUFFICIENT_SAMPLES
            )

        coefficient_delta = (
            float(median(estimate.coefficient for estimate in estimates.values()))
            - self._coefficient
        )
        estimated_coefficient = self._coefficient_for(coefficient_delta)

        if len(estimates) < RECOMMENDATION_MINIMUM_DAYS:
            return self._advice_for(
                estimates,
                estimated_coefficient,
                recommendation=HeatingCurveRecommendation.INSUFFICIENT_SAMPLES,
            )

        recommendation = self._recommendation_for(coefficient_delta)
        agreement = sum(
            self._recommendation_for(estimate.coefficient - self._coefficient) is recommendation
            for estimate in estimates.values()
        ) / len(estimates)
        if agreement < RECOMMENDATION_AGREEMENT_THRESHOLD:
            recommendation = HeatingCurveRecommendation.HOLD

        reliable = (
            float(median(estimate.shape for estimate in estimates.values()))
            >= RECOMMENDATION_RELIABLE_SHAPE
        )

        return self._advice_for(
            estimates,
            estimated_coefficient,
            recommendation=recommendation,
            confidence=self._confidence_for(len(estimates), agreement, reliable=reliable),
            suggested_coefficient=self._suggested_for(recommendation, estimated_coefficient),
        )

    def _advice_for(
        self,
        estimates: Mapping[str, HeatingCurveDailyEstimate],
        estimated_coefficient: float | None,
        *,
        recommendation: HeatingCurveRecommendation,
        confidence: HeatingCurveConfidence | None = None,
        suggested_coefficient: float | None = None,
    ) -> HeatingCurveAdvice:
        return HeatingCurveAdvice(
            recommendation=recommendation,
            confidence=confidence,
            sample_count=sum(estimate.sample_count for estimate in self._days.values()),
            sample_days=len(estimates),
            median_correction=(
                round(float(median(sample.correction for sample in self._samples)), 1)
                if self._samples
                else None
            ),
            estimated_coefficient=estimated_coefficient,
            suggested_coefficient=suggested_coefficient,
            daily_coefficients={
                day: round(estimate.coefficient, 1) for day, estimate in estimates.items()
            },
            daily_wind_speeds={
                day: estimate.wind_speed
                for day, estimate in estimates.items()
                if estimate.wind_speed is not None
            },
            wind_days=[
                WindDay(
                    date=day,
                    wind_speed=estimate.wind_speed,
                    sample_count=estimate.sample_count,
                    coefficient=round(estimate.coefficient, 3),
                )
                for day, estimate in estimates.items()
                if estimate.wind_speed is not None
            ],
        )

    def _coefficient_for(self, coefficient_delta: float) -> float:
        return round(
            clamp(self._coefficient + coefficient_delta, MINIMUM_COEFFICIENT, MAXIMUM_COEFFICIENT),
            1,
        )

    @staticmethod
    def _recommendation_for(coefficient_delta: float) -> HeatingCurveRecommendation:
        if coefficient_delta >= RECOMMENDATION_HOLD_TOLERANCE:
            return HeatingCurveRecommendation.INCREASE

        if coefficient_delta <= -RECOMMENDATION_HOLD_TOLERANCE:
            return HeatingCurveRecommendation.DECREASE

        return HeatingCurveRecommendation.HOLD

    @staticmethod
    def _confidence_for(days: int, agreement: float, *, reliable: bool) -> HeatingCurveConfidence:
        """Mild weather leaves little curve to measure against, so it never earns more than low."""
        if not reliable or agreement < RECOMMENDATION_AGREEMENT_THRESHOLD:
            return HeatingCurveConfidence.LOW

        if (
            days >= RECOMMENDATION_HIGH_CONFIDENCE_DAYS
            and agreement >= RECOMMENDATION_HIGH_CONFIDENCE_AGREEMENT
        ):
            return HeatingCurveConfidence.HIGH

        return HeatingCurveConfidence.MEDIUM

    def _suggested_for(
        self, recommendation: HeatingCurveRecommendation, estimated_coefficient: float
    ) -> float:
        if recommendation is HeatingCurveRecommendation.HOLD:
            return self._coefficient

        step_limit = max(
            RECOMMENDATION_MINIMUM_STEP_LIMIT,
            RECOMMENDATION_RELATIVE_STEP_LIMIT * self._coefficient,
        )
        step = clamp(estimated_coefficient - self._coefficient, -step_limit, step_limit)

        return self._coefficient_for(step)
