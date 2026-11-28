"""Recommend a heating curve coefficient from the correction the PID keeps applying."""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass, replace
from statistics import median
from typing import TYPE_CHECKING, Any

from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN, HeatingCurveConfidence, HeatingCurveRecommendation
from .helpers import clamp, weighted_median
from .wind import WindHistory, WindReading
from .wind_sensitivity import WindDay

if TYPE_CHECKING:
    from collections.abc import Mapping

    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

RECOMMENDATION_WINDOW_SECONDS = 7 * 24 * 60 * 60
RECOMMENDATION_SAMPLE_INTERVAL_SECONDS = 60.0
RECOMMENDATION_COEFFICIENT_SETTLE_SECONDS = 3 * 60 * 60
RECOMMENDATION_MINIMUM_DAYS = 2
RECOMMENDATION_HIGH_CONFIDENCE_DAYS = 3
RECOMMENDATION_MINIMUM_SAMPLES = 180
RECOMMENDATION_MINIMUM_DAILY_SAMPLES = 60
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

HEATING_CURVE_SETTLE_SECONDS = 1800.0

MINIMUM_COEFFICIENT = 0.1
MAXIMUM_COEFFICIENT = 12.0

STORAGE_VERSION = 1
STORAGE_SAVE_INTERVAL_SECONDS = 900.0


def curve_advisor_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.curve_advisor")


@dataclass(frozen=True, slots=True)
class HeatingCurveAdviceSample:
    """Single observation of the sustained correction the PID applies on top of the curve."""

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
    """Coefficient delta implied by the samples recorded on a single day."""

    sample_count: int
    coefficient_delta: float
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
    """Recent temperature errors of the main room, to tell whether it holds its target."""

    def __init__(self) -> None:
        self._samples: deque[tuple[float, float]] = deque()

    def record(self, error: float, timestamp: float) -> None:
        self._samples.append((timestamp, error))

        while (
            self._samples and self._samples[0][0] < timestamp - RECOMMENDATION_STEADY_WINDOW_SECONDS
        ):
            self._samples.popleft()

    def holds_target(self) -> bool:
        """Whether the error covered the whole window, stayed in a narrow range and near zero."""
        minimum_samples = 3
        if (
            len(self._samples) < minimum_samples
            or self._samples[-1][0] - self._samples[0][0]
            < 0.8 * RECOMMENDATION_STEADY_WINDOW_SECONDS
        ):
            return False

        errors = [error for _, error in self._samples]

        return (
            max(errors) - min(errors) <= RECOMMENDATION_STEADY_RANGE_CELSIUS
            and abs(median(errors)) <= RECOMMENDATION_MAXIMUM_ERROR_CELSIUS
        )


class HeatingCurveAdvisor:
    """Recommend heating curve adjustments based on the sustained PID correction.

    A well-tuned curve makes the PID output close to zero, so the correction the
    controller keeps applying on top of the curve is the direct measure of how far the
    coefficient is off. Since the curve value is base + (coefficient / 4) * shape, each
    sample implies a coefficient delta of 4 * correction / shape.

    Samples are grouped per day so a single unusual day cannot dominate the outcome:
    every qualifying day yields one estimate, weighted by shape within the day, and the
    recommendation follows the median of those estimates.
    """

    def __init__(self, coefficient: float) -> None:
        self._coefficient = coefficient
        self._store: Store[dict[str, Any]] | None = None
        self._saved_at: float | None = None
        self._coefficient_changed_at: float | None = None
        self._advice: HeatingCurveAdvice | None = None
        self._samples: deque[HeatingCurveAdviceSample] = deque()

    async def async_added_to_hass(self, hass: HomeAssistant, entry_id: str, now: float) -> None:
        """Restore the recorded samples, or start the settle period after a coefficient change."""
        self._store = curve_advisor_store(hass, entry_id)

        if (data := await self._store.async_load()) is None:
            return

        if data.get("coefficient") != self._coefficient:
            self._coefficient_changed_at = now
            self._store.async_delay_save(self._data_to_save)
            return

        self._coefficient_changed_at = data.get("coefficient_changed_at")
        self._samples = deque(self._sample_from_data(sample) for sample in data.get("samples", []))
        self._prune(now)

        _LOGGER.debug("Restored %d heating curve advisor samples.", len(self._samples))

    def record(self, sample: HeatingCurveAdviceSample) -> None:
        """Record the correction the PID currently applies on top of the curve."""
        if sample.shape < RECOMMENDATION_MINIMUM_SHAPE or self._settling(sample.timestamp):
            return

        if (
            self._samples
            and sample.timestamp - self._samples[-1].timestamp
            < RECOMMENDATION_SAMPLE_INTERVAL_SECONDS
        ):
            return

        self._samples.append(sample)
        self._prune(sample.timestamp)
        self._advice = None
        self._schedule_save(sample.timestamp)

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
                and (wind := hourly.get(WindHistory.hour(sample.timestamp))) is not None
            ):
                self._samples[index] = replace(sample, wind=wind)
                filled += 1

        if filled:
            self._advice = None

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

    def _prune(self, now: float) -> None:
        while self._samples and self._samples[0].timestamp < now - RECOMMENDATION_WINDOW_SECONDS:
            self._samples.popleft()

    def _schedule_save(self, now: float) -> None:
        if self._store is None:
            return

        if self._saved_at is not None and now - self._saved_at < STORAGE_SAVE_INTERVAL_SECONDS:
            return

        self._saved_at = now
        self._store.async_delay_save(self._data_to_save)

    def _data_to_save(self) -> dict[str, Any]:
        return {
            "coefficient": self._coefficient,
            "coefficient_changed_at": self._coefficient_changed_at,
            "samples": [self._sample_to_data(sample) for sample in self._samples],
        }

    @staticmethod
    def _sample_to_data(sample: HeatingCurveAdviceSample) -> dict[str, Any]:
        data: dict[str, Any] = {
            "shape": sample.shape,
            "timestamp": sample.timestamp,
            "correction": sample.correction,
        }

        if sample.wind is not None:
            data.update({"wind_speed": sample.wind.speed, "wind_entity_id": sample.wind.entity_id})

        return data

    @staticmethod
    def _sample_from_data(data: dict[str, Any]) -> HeatingCurveAdviceSample:
        wind = (
            WindReading(speed=data["wind_speed"], entity_id=data["wind_entity_id"])
            if data.get("wind_speed") is not None
            else None
        )

        return HeatingCurveAdviceSample(
            shape=data["shape"],
            timestamp=data["timestamp"],
            correction=data["correction"],
            wind=wind,
        )

    @property
    def advice(self) -> HeatingCurveAdvice:
        """Evaluate the recorded corrections into a recommendation."""
        if self._advice is None:
            self._advice = self._evaluate(list(self._samples))

        return self._advice

    def _evaluate(self, samples: list[HeatingCurveAdviceSample]) -> HeatingCurveAdvice:
        estimates = {
            day: estimate
            for day, estimate in self._daily_estimates(samples).items()
            if estimate.sample_count >= RECOMMENDATION_MINIMUM_DAILY_SAMPLES
        }
        qualifying_sample_count = sum(estimate.sample_count for estimate in estimates.values())

        if (
            len(estimates) < RECOMMENDATION_MINIMUM_DAYS
            or qualifying_sample_count < RECOMMENDATION_MINIMUM_SAMPLES
        ):
            return self._advice_for(
                samples,
                estimates,
                recommendation=HeatingCurveRecommendation.INSUFFICIENT_SAMPLES,
            )

        coefficient_delta = float(
            median(estimate.coefficient_delta for estimate in estimates.values())
        )
        recommendation = self._recommendation_for(coefficient_delta)
        agreeing_days = sum(
            1
            for estimate in estimates.values()
            if self._recommendation_for(estimate.coefficient_delta) is recommendation
        )
        reliable = (
            float(median(sample.shape for sample in samples)) >= RECOMMENDATION_RELIABLE_SHAPE
        )
        estimated_coefficient = self._coefficient_for(coefficient_delta)

        return self._advice_for(
            samples,
            estimates,
            recommendation=recommendation,
            confidence=self._confidence_for(
                len(estimates), agreeing_days / len(estimates), reliable=reliable
            ),
            suggested_coefficient=self._suggested_for(recommendation, estimated_coefficient),
        )

    def _advice_for(
        self,
        samples: list[HeatingCurveAdviceSample],
        estimates: Mapping[str, HeatingCurveDailyEstimate],
        *,
        recommendation: HeatingCurveRecommendation,
        confidence: HeatingCurveConfidence | None = None,
        suggested_coefficient: float | None = None,
    ) -> HeatingCurveAdvice:
        estimated_coefficient = (
            self._coefficient_for(
                float(median(estimate.coefficient_delta for estimate in estimates.values()))
            )
            if estimates
            else None
        )

        return HeatingCurveAdvice(
            recommendation=recommendation,
            confidence=confidence,
            sample_count=len(samples),
            sample_days=len(estimates),
            median_correction=(
                round(float(median(sample.correction for sample in samples)), 1)
                if samples
                else None
            ),
            estimated_coefficient=estimated_coefficient,
            suggested_coefficient=suggested_coefficient,
            daily_coefficients={
                day: self._coefficient_for(estimate.coefficient_delta)
                for day, estimate in estimates.items()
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
                    coefficient=round(
                        clamp(
                            self._coefficient + estimate.coefficient_delta,
                            MINIMUM_COEFFICIENT,
                            MAXIMUM_COEFFICIENT,
                        ),
                        3,
                    ),
                )
                for day, estimate in estimates.items()
                if estimate.wind_speed is not None
            ],
        )

    @staticmethod
    def _daily_estimates(
        samples: list[HeatingCurveAdviceSample],
    ) -> dict[str, HeatingCurveDailyEstimate]:
        grouped: dict[str, list[HeatingCurveAdviceSample]] = {}

        for sample in samples:
            day = dt_util.as_local(dt_util.utc_from_timestamp(sample.timestamp)).date().isoformat()
            grouped.setdefault(day, []).append(sample)

        estimates: dict[str, HeatingCurveDailyEstimate] = {}
        for day, day_samples in sorted(grouped.items()):
            coefficient_delta = weighted_median(
                [sample.coefficient_delta for sample in day_samples],
                [sample.shape for sample in day_samples],
            )
            speeds = [sample.wind.speed for sample in day_samples if sample.wind is not None]

            if coefficient_delta is not None:
                estimates[day] = HeatingCurveDailyEstimate(
                    sample_count=len(day_samples),
                    coefficient_delta=coefficient_delta,
                    wind_speed=round(float(median(speeds)), 1) if speeds else None,
                )

        return estimates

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

        if days >= RECOMMENDATION_HIGH_CONFIDENCE_DAYS and agreement >= 1.0:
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
