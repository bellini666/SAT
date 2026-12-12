"""Tests for the PID controller."""

from datetime import timedelta
from typing import TYPE_CHECKING

import pytest
from homeassistant.core import State

from custom_components.sat.const import HEATING_SYSTEM_RADIATORS
from custom_components.sat.errors import Error
from custom_components.sat.pid import PID

if TYPE_CHECKING:
    from freezegun.api import FrozenDateTimeFactory

SENSOR = "sensor.test_inside_sensor"
TARGET = 21.0
CAP = 10.0 / 3600.0


def create_pid(kp: float = 0.0, ki: float = 0.0, kd: float = 0.0) -> PID:
    return PID(
        heating_system=HEATING_SYSTEM_RADIATORS,
        automatic_gain_value=1.0,
        heating_curve_coefficient=1.0,
        derivative_time_weight=1.0,
        kp=kp,
        ki=ki,
        kd=kd,
    )


def step(
    pid: PID,
    freezer: FrozenDateTimeFactory,
    error: float,
    seconds: float = 60.0,
    target: float = TARGET,
) -> None:
    freezer.tick(timedelta(seconds=seconds))
    pid.update(Error(SENSOR, error, target - error), heating_curve_value=40.0)


def ramp(
    pid: PID, freezer: FrozenDateTimeFactory, start: float, per_hour: float, seconds: int
) -> None:
    for index in range(seconds // 60):
        current = start + per_hour * (index + 1) / 60
        step(pid, freezer, round(TARGET - current, 3))


def test_derivative_is_the_slope_of_the_measurement(freezer: FrozenDateTimeFactory) -> None:
    pid = create_pid(kd=1.0)

    ramp(pid, freezer, 19.0, 1.2, 1800)

    assert pid.raw_derivative == pytest.approx(-1.2 / 3600, abs=2e-5)


def test_changing_the_target_does_not_change_the_derivative(
    freezer: FrozenDateTimeFactory,
) -> None:
    pid = create_pid(kd=1.0)
    ramp(pid, freezer, 19.0, 1.2, 1800)
    before = pid.raw_derivative

    step(pid, freezer, round(24.0 - 19.62, 3), target=24.0)

    assert pid.raw_derivative == pytest.approx(before, abs=1e-5)


def test_the_derivative_is_capped_at_ten_degrees_per_hour(freezer: FrozenDateTimeFactory) -> None:
    pid = create_pid(kd=1.0)

    ramp(pid, freezer, 5.0, 30.0, 1800)

    assert pid.raw_derivative == pytest.approx(-CAP, abs=1e-6)


def test_a_coarse_sensor_is_averaged_over_a_long_window(freezer: FrozenDateTimeFactory) -> None:
    pid = create_pid(kd=1.0)

    for index in range(60):
        step(pid, freezer, round(TARGET - (19.0 + 0.2 * (index // 10)), 3))

    assert pid.raw_derivative == pytest.approx(-1.2 / 3600, abs=5e-5)


def test_derivative_decays_inside_the_deadband(freezer: FrozenDateTimeFactory) -> None:
    pid = create_pid(kd=10_000.0)
    ramp(pid, freezer, 19.0, 1.2, 1800)
    entry_derivative = pid.derivative
    assert entry_derivative < -1.0

    for _ in range(8):
        step(pid, freezer, 0.05)

    assert entry_derivative < pid.derivative <= 0.0
    assert abs(pid.derivative) < 0.05 * abs(entry_derivative)


def test_integral_is_held_outside_the_deadband(freezer: FrozenDateTimeFactory) -> None:
    pid = create_pid(ki=0.001)

    for error in (0.3, 0.05, 0.08):
        step(pid, freezer, error, seconds=30.0)

    held = pid.integral
    assert held == 0.002

    step(pid, freezer, 0.5, seconds=30.0)
    step(pid, freezer, 0.6, seconds=30.0)

    assert pid.integral == held


def test_a_held_integral_does_not_change(freezer: FrozenDateTimeFactory) -> None:
    pid = create_pid(ki=0.001)
    step(pid, freezer, 0.05, seconds=30.0)
    before = pid.integral
    pid.integral_held = True

    for error in (0.1, 0.08, 0.1):
        step(pid, freezer, error, seconds=3600.0)

    assert pid.integral == before


def test_a_released_integral_does_not_catch_up_on_the_held_time(
    freezer: FrozenDateTimeFactory,
) -> None:
    pid = create_pid(ki=0.001)
    pid.integral_held = True
    step(pid, freezer, 0.1, seconds=30.0)
    freezer.tick(timedelta(hours=6))
    pid.update_integral(Error(SENSOR, 0.1, TARGET - 0.1), heating_curve_value=40.0)

    pid.integral_held = False
    freezer.tick(timedelta(seconds=301))
    pid.update_integral(Error(SENSOR, 0.1, TARGET - 0.1), heating_curve_value=40.0)

    assert pid.integral == pytest.approx(0.001 * 0.1 * 301, abs=1e-3)


def run(
    pid: PID, freezer: FrozenDateTimeFactory, error: float, seconds: int, *, coasting: bool
) -> None:
    pid.coasting = coasting
    for _ in range(seconds // 60):
        freezer.tick(timedelta(seconds=60))
        pid.update_integral(Error(SENSOR, error, TARGET - error), heating_curve_value=40.0)


def test_coasting_over_target_undoes_the_heating_at_the_deadband_edge(
    freezer: FrozenDateTimeFactory,
) -> None:
    pid = create_pid(ki=0.001)
    run(pid, freezer, 0.1, 300, coasting=False)
    start = pid.integral

    for _ in range(5):
        run(pid, freezer, 0.1, 7200, coasting=False)
        assert pid.integral == pytest.approx(start + 0.001 * 0.1 * 7200, abs=0.05)

        run(pid, freezer, -0.2, 7200, coasting=True)
        assert pid.integral == pytest.approx(start, abs=0.05)


@pytest.mark.parametrize(
    ("held", "error"),
    [(False, 0.1), (False, -0.5), (True, -0.15)],
    ids=["in the band below target", "far over target", "held"],
)
def test_coasting_without_a_supply_signal_keeps_the_integral(
    freezer: FrozenDateTimeFactory, held: bool, error: float
) -> None:
    pid = create_pid(ki=0.001)
    run(pid, freezer, 0.05, 600, coasting=False)
    before = pid.integral
    pid.integral_held = held

    run(pid, freezer, error, 6 * 3600, coasting=True)

    assert pid.integral == before


def test_coasting_after_a_reheat_does_not_count_the_reheat(
    freezer: FrozenDateTimeFactory,
) -> None:
    pid = create_pid(ki=0.001)
    run(pid, freezer, -0.15, 3600, coasting=True)
    before = pid.integral

    for tenths in range(20, 4, -1):
        run(pid, freezer, tenths / 10, 900, coasting=False)
    run(pid, freezer, -0.15, 60, coasting=True)

    assert pid.integral == pytest.approx(before, abs=1e-3)


def test_coasting_does_not_catch_up_on_the_held_time(freezer: FrozenDateTimeFactory) -> None:
    pid = create_pid(ki=0.001)
    run(pid, freezer, 0.1, 6 * 3600, coasting=True)
    assert pid.integral == 0.0

    freezer.tick(timedelta(seconds=301))
    pid.update_integral(Error(SENSOR, -0.15, TARGET + 0.15), heating_curve_value=40.0)

    assert pid.integral == pytest.approx(-0.001 * 0.1 * 301, abs=1e-3)


@pytest.mark.parametrize(
    ("coasting_error", "error", "fall"),
    [(-0.15, 0.0, 0.1), (-0.05, 0.1, 0.05), (0.0, -0.15, 0.0), (-0.3, -0.1, 0.0)],
    ids=["over target", "just over target", "at target", "far over target"],
)
def test_coasting_follows_the_coasting_error_instead_of_the_driving_error(
    freezer: FrozenDateTimeFactory, coasting_error: float, error: float, fall: float
) -> None:
    pid = create_pid(ki=0.001)
    pid.coasting_error = coasting_error

    run(pid, freezer, error, 3600, coasting=True)

    assert pid.integral == pytest.approx(-0.001 * fall * 3600, abs=1e-3)


def test_the_coasting_error_does_not_apply_with_demand(freezer: FrozenDateTimeFactory) -> None:
    pid = create_pid(ki=0.001)
    pid.coasting_error = -0.15

    run(pid, freezer, 0.1, 3600, coasting=False)

    assert pid.integral == pytest.approx(0.001 * 0.1 * 3600, abs=0.01)


@pytest.mark.parametrize("error", [0.1, 0.3], ids=["deadband edge", "stalled"])
def test_the_integral_does_not_rise_past_the_maximum_setpoint(
    freezer: FrozenDateTimeFactory, error: float
) -> None:
    pid = create_pid(ki=0.001)
    pid.maximum_setpoint = 40.3

    run(pid, freezer, error, 7200, coasting=False)

    assert pid.integral == pytest.approx(0.3, abs=0.03)
    saturated = pid.integral

    pid.coasting_error = -0.2
    run(pid, freezer, -0.2, 3600, coasting=True)

    assert pid.integral == pytest.approx(saturated - 0.001 * 0.1 * 3600, abs=1e-3)


def test_an_error_that_saturates_the_output_is_not_integrated(
    freezer: FrozenDateTimeFactory,
) -> None:
    pid = create_pid(kp=60.0, ki=0.001)
    pid.maximum_setpoint = 45.0

    step(pid, freezer, 0.1, seconds=600)

    assert pid.proportional == 6.0
    assert pid.integral == 0.0


def test_leaving_saturation_does_not_integrate_the_saturated_time(
    freezer: FrozenDateTimeFactory,
) -> None:
    pid = create_pid(ki=0.001)
    pid.maximum_setpoint = 40.0
    run(pid, freezer, 0.1, 7200, coasting=False)
    assert pid.integral == 0.0

    pid.maximum_setpoint = None
    run(pid, freezer, 0.1, 300, coasting=False)

    assert pid.integral == pytest.approx(0.001 * 0.1 * 300, abs=1e-3)


def test_a_restored_pid_does_not_spread_the_downtime_change_over_one_sample(
    freezer: FrozenDateTimeFactory,
) -> None:
    pid = create_pid(kd=10_000.0)
    pid.restore(State("climate.test", "heat", {"error": 0.3, "derivative_raw": 0.002}))

    freezer.tick(timedelta(seconds=300))
    pid.update(Error(SENSOR, 0.0, TARGET), heating_curve_value=40.0)

    assert pid.derivative == 0.0


def test_a_restored_pid_resumes_from_the_effective_error() -> None:
    pid = create_pid()

    pid.restore(State("climate.test", "heat", {"error": 0.1, "error_effective": 0.0}))

    assert pid.last_error == 0.0


def test_a_restored_pid_ignores_invalid_values() -> None:
    pid = create_pid(kp=1.0)
    state = State(
        "climate.test", "heat", {"error": "invalid", "integral": None, "heating_curve": "nan"}
    )

    pid.restore(state)

    assert pid.last_error == 0.0
    assert pid.integral == 0.0


def test_a_held_derivative_fades_as_the_error_stays_put(freezer: FrozenDateTimeFactory) -> None:
    pid = create_pid(kd=10_000.0)
    ramp(pid, freezer, 19.0, 1.2, 1800)

    for _ in range(40):
        step(pid, freezer, 0.8, seconds=60.0)

    assert abs(pid.derivative) < 0.01


def test_a_reset_keeps_the_measurement_history(freezer: FrozenDateTimeFactory) -> None:
    pid = create_pid(kd=1.0)
    ramp(pid, freezer, 19.0, 1.2, 1800)

    pid.update_reset(Error(SENSOR, 3.0, 19.62), heating_curve_value=40.0)
    step(pid, freezer, round(24.0 - 19.64, 3), target=24.0)
    step(pid, freezer, round(24.0 - 19.66, 3), target=24.0)

    assert pid.raw_derivative == pytest.approx(-1.2 / 3600, abs=1e-4)


def test_alternating_error_entities_keep_their_own_slope(freezer: FrozenDateTimeFactory) -> None:
    pid = create_pid(kd=1.0)

    for index in range(30):
        freezer.tick(timedelta(seconds=60))
        rising = 19.0 + 1.2 * (index + 1) / 60
        if index % 2:
            pid.update(Error("sensor.flat", 6.0, 15.0), heating_curve_value=40.0)
        else:
            pid.update(
                Error("sensor.rising", round(TARGET - rising, 3), rising), heating_curve_value=40.0
            )

    for index in range(30, 33):
        freezer.tick(timedelta(seconds=60))
        rising = 19.0 + 1.2 * (index + 1) / 60
        pid.update(
            Error("sensor.rising", round(TARGET - rising, 3), rising), heating_curve_value=40.0
        )

    assert pid.raw_derivative == pytest.approx(-1.2 / 3600, abs=1e-4)


def test_an_entity_without_history_decays_the_derivative(freezer: FrozenDateTimeFactory) -> None:
    pid = create_pid(kd=1.0)
    ramp(pid, freezer, 19.0, 1.2, 1800)
    before = pid.raw_derivative

    for _ in range(3):
        freezer.tick(timedelta(seconds=60))
        pid.update(Error("sensor.other", 1.0, 20.0), heating_curve_value=40.0)

    assert 0 < abs(pid.raw_derivative) < abs(before)


def test_an_error_without_a_reading_decays_the_derivative(freezer: FrozenDateTimeFactory) -> None:
    pid = create_pid(kd=1.0)
    ramp(pid, freezer, 19.0, 1.2, 1800)
    before = pid.raw_derivative

    for _ in range(3):
        freezer.tick(timedelta(seconds=60))
        pid.update(Error("climate.room", 0.0, None), heating_curve_value=40.0)

    assert 0 < abs(pid.raw_derivative) < abs(before)


def test_a_source_switch_drops_that_entity_history(freezer: FrozenDateTimeFactory) -> None:
    pid = create_pid(kd=1.0)
    for _ in range(20):
        step(pid, freezer, 1.0)

    pid.reset_derivative(Error(SENSOR, 0.4, TARGET - 0.4), SENSOR)
    for _ in range(10):
        step(pid, freezer, 0.4)

    assert pid.raw_derivative == 0


def stall_for_two_hours(pid: PID, freezer: FrozenDateTimeFactory) -> None:
    for _ in range(6):
        run(pid, freezer, 0.2, 600, coasting=False)
        run(pid, freezer, 0.3, 600, coasting=False)


def test_a_steady_offset_above_the_deadband_is_learned_at_the_edge_rate(
    freezer: FrozenDateTimeFactory,
) -> None:
    pid = create_pid(ki=0.001)

    stall_for_two_hours(pid, freezer)

    assert pid.integral == pytest.approx(0.001 * 0.1 * (7200 - 2700), abs=0.05)


def test_a_learned_offset_keeps_integrating_inside_the_deadband(
    freezer: FrozenDateTimeFactory,
) -> None:
    pid = create_pid(ki=0.001)
    stall_for_two_hours(pid, freezer)
    learned = pid.integral

    run(pid, freezer, 0.05, 3600, coasting=False)

    assert pid.integral == pytest.approx(learned + 0.001 * 0.05 * 3600, abs=0.05)


def test_a_warm_up_keeps_the_integral_held(freezer: FrozenDateTimeFactory) -> None:
    pid = create_pid(ki=0.001)

    for tenths in range(20, 1, -1):
        run(pid, freezer, tenths / 10, 1800, coasting=False)

    assert pid.integral == 0.0


def test_a_steady_offset_waits_for_the_settle_after_a_target_change(
    freezer: FrozenDateTimeFactory,
) -> None:
    pid = create_pid(ki=0.001)
    pid.settling = True
    run(pid, freezer, 2.0, 1800, coasting=False)
    pid.settling = False
    run(pid, freezer, 2.0, 2640, coasting=False)

    assert pid.integral == 0.0

    run(pid, freezer, 2.0, 3600, coasting=False)

    assert pid.integral == pytest.approx(0.001 * 0.1 * 3600, abs=0.05)


@pytest.mark.parametrize(
    ("held", "paused", "coasting", "learned_seconds"),
    [(True, True, False, 600), (True, False, False, 0), (False, False, True, 0)],
    ids=["hot water", "heating off", "no valves open"],
)
def test_a_hold_during_a_stall_pauses_or_restarts_the_clock(
    freezer: FrozenDateTimeFactory,
    held: bool,
    paused: bool,
    coasting: bool,
    learned_seconds: int,
) -> None:
    pid = create_pid(ki=0.001)
    run(pid, freezer, 0.2, 1800, coasting=False)

    pid.integral_held, pid.integral_paused = held, paused
    run(pid, freezer, 0.2, 900, coasting=coasting)

    pid.integral_held = pid.integral_paused = False
    run(pid, freezer, 0.2, 1500, coasting=False)

    assert pid.integral == pytest.approx(0.001 * 0.1 * learned_seconds, abs=0.01)


def test_a_warm_up_after_the_error_rose_keeps_the_integral_held(
    freezer: FrozenDateTimeFactory,
) -> None:
    pid = create_pid(ki=0.001)
    run(pid, freezer, 0.3, 1800, coasting=False)
    run(pid, freezer, 1.5, 1200, coasting=False)

    for tenths in range(15, 3, -1):
        run(pid, freezer, tenths / 10, 600, coasting=False)

    assert pid.integral == 0.0
