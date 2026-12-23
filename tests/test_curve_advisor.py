"""Tests for the heating curve advisor."""

from typing import TYPE_CHECKING, Any

import pytest

from custom_components.sat.const import HeatingCurveConfidence, HeatingCurveRecommendation
from custom_components.sat.curve_advisor import (
    RECOMMENDATION_COEFFICIENT_SETTLE_SECONDS,
    RECOMMENDATION_MINIMUM_DAILY_SAMPLES,
    RECOMMENDATION_STEADY_WINDOW_SECONDS,
    ErrorHistory,
    HeatingCurveAdviceSample,
    HeatingCurveAdvisor,
    curve_advisor_store,
)
from custom_components.sat.wind import WindReading, wind_hour

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

DAY = 24 * 60 * 60
START = 1_700_000_000.0
SHAPE = 12.0


def record_days(
    advisor: HeatingCurveAdvisor, corrections: list[float], *, wind: WindReading | None = None
) -> None:
    for day, correction in enumerate(corrections):
        for index in range(RECOMMENDATION_MINIMUM_DAILY_SAMPLES):
            advisor.record(
                HeatingCurveAdviceSample(
                    shape=SHAPE,
                    timestamp=START + day * DAY + index * 60.0,
                    correction=correction,
                    wind=wind,
                )
            )


def test_sample_implies_a_coefficient_delta_from_its_correction() -> None:
    sample = HeatingCurveAdviceSample(shape=SHAPE, timestamp=START, correction=3.0)

    assert sample.coefficient_delta == 1.0
    assert HeatingCurveAdvisor(2.0).implied_coefficient(sample) == 3.0


def test_implied_coefficient_is_unknown_without_a_usable_sample() -> None:
    advisor = HeatingCurveAdvisor(2.0)

    assert advisor.implied_coefficient(None) is None
    assert (
        advisor.implied_coefficient(
            HeatingCurveAdviceSample(shape=1.0, timestamp=START, correction=1.0)
        )
        is None
    )


def test_too_little_data_is_insufficient() -> None:
    advisor = HeatingCurveAdvisor(2.0)
    record_days(advisor, [3.0])

    assert advisor.advice.recommendation is HeatingCurveRecommendation.INSUFFICIENT_SAMPLES
    assert advisor.advice.confidence is None
    assert advisor.advice.suggested_coefficient is None
    assert advisor.advice.sample_days == 1
    assert advisor.advice.estimated_coefficient == 3.0


def test_samples_closer_than_a_minute_are_ignored() -> None:
    advisor = HeatingCurveAdvisor(2.0)

    for offset in (0.0, 10.0, 59.0):
        advisor.record(
            HeatingCurveAdviceSample(shape=SHAPE, timestamp=START + offset, correction=1.0)
        )

    assert advisor.advice.sample_count == 1


def test_samples_in_mild_weather_are_ignored() -> None:
    advisor = HeatingCurveAdvisor(2.0)
    advisor.record(HeatingCurveAdviceSample(shape=3.9, timestamp=START, correction=1.0))

    assert advisor.advice.sample_count == 0


def test_days_that_agree_recommend_an_increase_with_high_confidence() -> None:
    advisor = HeatingCurveAdvisor(2.0)
    record_days(advisor, [3.0] * 8 + [0.0] * 2)

    advice = advisor.advice

    assert advice.recommendation is HeatingCurveRecommendation.INCREASE
    assert advice.confidence is HeatingCurveConfidence.HIGH
    assert advice.estimated_coefficient == 3.0
    assert advice.suggested_coefficient == 3.0
    assert advice.sample_days == 10
    assert advice.median_correction == 3.0
    assert len(advice.daily_coefficients) == 10


def test_a_single_unusual_day_does_not_decide_the_recommendation() -> None:
    advisor = HeatingCurveAdvisor(2.0)
    record_days(advisor, [0.0, 0.0, 9.0, 0.0, 0.0])

    assert advisor.advice.recommendation is HeatingCurveRecommendation.HOLD
    assert advisor.advice.confidence is HeatingCurveConfidence.MEDIUM


def test_four_days_are_not_enough_for_a_recommendation() -> None:
    advisor = HeatingCurveAdvisor(2.0)
    record_days(advisor, [3.0] * 4)

    assert advisor.advice.recommendation is HeatingCurveRecommendation.INSUFFICIENT_SAMPLES
    assert advisor.advice.estimated_coefficient == 3.0


def test_days_that_disagree_hold_the_coefficient() -> None:
    advisor = HeatingCurveAdvisor(2.0)
    record_days(advisor, [3.0, 3.0, 3.0, 0.0, 0.0])

    assert advisor.advice.estimated_coefficient == 3.0
    assert advisor.advice.recommendation is HeatingCurveRecommendation.HOLD
    assert advisor.advice.confidence is HeatingCurveConfidence.LOW
    assert advisor.advice.suggested_coefficient == 2.0


def test_a_day_counts_for_four_weeks() -> None:
    advisor = HeatingCurveAdvisor(2.0)
    record_days(advisor, [3.0] * 30)

    assert advisor.advice.sample_days == 28
    assert set(advisor.advice.daily_coefficients.values()) == {3.0}


def test_decrease_is_limited_to_a_step() -> None:
    advisor = HeatingCurveAdvisor(2.0)
    record_days(advisor, [-9.0] * 5)

    assert advisor.advice.recommendation is HeatingCurveRecommendation.DECREASE
    assert advisor.advice.estimated_coefficient == 0.1
    assert advisor.advice.suggested_coefficient == 1.0


def test_mild_weather_never_earns_more_than_low_confidence() -> None:
    advisor = HeatingCurveAdvisor(2.0)

    for day in range(5):
        for index in range(RECOMMENDATION_MINIMUM_DAILY_SAMPLES):
            advisor.record(
                HeatingCurveAdviceSample(
                    shape=6.0, timestamp=START + day * DAY + index * 60.0, correction=2.0
                )
            )

    assert advisor.advice.recommendation is HeatingCurveRecommendation.INCREASE
    assert advisor.advice.confidence is HeatingCurveConfidence.LOW


def test_wind_days_carry_the_median_wind_of_each_day() -> None:
    advisor = HeatingCurveAdvisor(2.0)
    record_days(advisor, [1.0, 1.0], wind=WindReading(speed=20.0, entity_id="sensor.wind"))

    daily_coefficients = advisor.advice.daily_coefficients

    assert advisor.advice.daily_wind_speeds == dict.fromkeys(daily_coefficients, 20.0)
    assert [day.wind_speed for day in advisor.advice.wind_days] == [20.0, 20.0]


def test_backfill_gives_samples_the_wind_of_their_hour() -> None:
    advisor = HeatingCurveAdvisor(2.0)
    record_days(advisor, [1.0])

    assert advisor.first_timestamp_without_wind == START

    reading = WindReading(speed=12.0, entity_id="sensor.wind")
    filled = advisor.backfill_wind({wind_hour(START): reading})

    assert filled > 0
    assert advisor.advice.daily_wind_speeds != {}


async def test_samples_are_restored_for_the_same_coefficient(hass: HomeAssistant) -> None:
    store = curve_advisor_store(hass, "entry")
    await store.async_save(
        {
            "coefficient": 2.0,
            "coefficient_changed_at": None,
            "samples": [
                {
                    "shape": SHAPE,
                    "timestamp": START,
                    "correction": 3.0,
                    "wind_speed": 9.0,
                    "wind_entity_id": "sensor.wind",
                }
            ],
        }
    )

    advisor = HeatingCurveAdvisor(2.0)
    await advisor.async_added_to_hass(hass, "entry", START)

    assert advisor.advice.sample_count == 1
    assert advisor.advice.median_correction == 3.0


async def test_samples_holding_the_whole_pid_output_are_dropped(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    hass_storage["sat.entry.curve_advisor"] = {
        "version": 1,
        "minor_version": 1,
        "key": "sat.entry.curve_advisor",
        "data": {
            "coefficient": 2.0,
            "coefficient_changed_at": None,
            "samples": [{"shape": SHAPE, "timestamp": START, "correction": 3.0}],
        },
    }

    advisor = HeatingCurveAdvisor(2.0)
    await advisor.async_added_to_hass(hass, "entry", START)

    assert advisor.advice.sample_count == 0


async def test_a_coefficient_change_keeps_the_advice_and_lets_the_house_settle(
    hass: HomeAssistant,
) -> None:
    before = HeatingCurveAdvisor(2.0)
    await before.async_added_to_hass(hass, "entry", START)
    record_days(before, [3.0] * 9)
    await before.async_will_remove_from_hass()
    now = START + 9 * DAY

    advisor = HeatingCurveAdvisor(2.5)
    await advisor.async_added_to_hass(hass, "entry", now)

    assert advisor.advice.sample_days == 9
    assert advisor.advice.estimated_coefficient == 3.0
    assert advisor.advice.suggested_coefficient == 3.0
    assert advisor.advice.median_correction == 1.5

    sample = HeatingCurveAdviceSample(shape=SHAPE, timestamp=now + 60, correction=1.5)
    assert advisor.implied_coefficient(sample) is None

    sample_count = advisor.advice.sample_count
    advisor.record(sample)
    assert advisor.advice.sample_count == sample_count

    settled = HeatingCurveAdviceSample(
        shape=SHAPE,
        timestamp=now + RECOMMENDATION_COEFFICIENT_SETTLE_SECONDS,
        correction=1.5,
    )
    assert advisor.implied_coefficient(settled) == 3.0

    advisor.record(settled)
    assert advisor.advice.sample_count == sample_count + 1


async def test_clearing_also_drops_the_days_that_outlived_their_samples(
    hass: HomeAssistant,
) -> None:
    advisor = HeatingCurveAdvisor(2.0)
    await advisor.async_added_to_hass(hass, "entry", START)
    record_days(advisor, [3.0] * 10)

    advisor.clear()
    await advisor.async_will_remove_from_hass()

    restored = HeatingCurveAdvisor(2.0)
    await restored.async_added_to_hass(hass, "entry", START + 10 * DAY)
    assert restored.advice.daily_coefficients == {}


def test_error_history_needs_the_whole_window() -> None:
    history = ErrorHistory()

    for index in range(4):
        history.record(0.1, START + index * 60.0)

    assert not history.holds_target()


@pytest.mark.parametrize(
    ("errors", "holds"),
    [
        ([0.1, 0.1, 0.0, 0.1, -0.1, 0.1, 0.1], True),
        ([0.5, 0.5, 0.5, 0.5, 0.5, 0.5, 0.5], False),
        ([0.0, 0.0, 0.0, 0.6, 0.0, 0.0, 0.0], False),
    ],
)
def test_error_history_holds_target_when_steady_and_near_zero(
    errors: list[float], *, holds: bool
) -> None:
    history = ErrorHistory()
    step = RECOMMENDATION_STEADY_WINDOW_SECONDS / (len(errors) - 1)

    for index, error in enumerate(errors):
        history.record(error, START + index * step)

    assert history.holds_target() is holds
