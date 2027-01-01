"""Tests for Pulse Width Modulation state handling in the climate."""

import logging
import math
from dataclasses import replace
from datetime import timedelta
from itertools import pairwise
from time import time
from typing import TYPE_CHECKING, Any, Literal, TypeIs
from unittest.mock import PropertyMock, patch

import pytest
from homeassistant.components.climate import HVACMode
from homeassistant.core import State
from pytest_homeassistant.common import MockConfigEntry, mock_restore_cache

from custom_components.sat.climate import TARGET_CHANGE_SATURATION_WINDOW, SatClimate
from custom_components.sat.const import (
    CONF_DYNAMIC_MINIMUM_SETPOINT,
    CONF_DYNAMIC_MINIMUM_SETPOINT_VERSION,
    CONF_FORCE_PULSE_WIDTH_MODULATION,
    CONF_HEATING_CURVE_COEFFICIENT,
    CONF_HEATING_SYSTEM,
    CONF_MAXIMUM_SETPOINT,
    CONF_MINIMUM_SETPOINT,
    CONF_OVERSHOOT_PROTECTION,
    CONF_RADIATORS,
    DOMAIN,
    DYNAMIC_MINIMUM_SETPOINT_VERSION_2,
    HEATER_STARTUP_TIMEFRAME,
    HEATING_SYSTEM_RADIATORS,
    MINIMUM_SETPOINT,
    PWM_IGNITION_TIMEOUT_SECONDS,
    BoilerStatus,
    FlameStatus,
    PWMStatus,
)
from custom_components.sat.coordinator import DeviceState
from custom_components.sat.fake import SatFakeCoordinator
from custom_components.sat.pwm import PWM, CycleConfig
from tests.const import DEFAULT_USER_DATA

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from freezegun.api import FrozenDateTimeFactory
    from homeassistant.core import HomeAssistant


def is_off(status: PWMStatus) -> TypeIs[Literal[PWMStatus.OFF]]:
    return status == PWMStatus.OFF


async def setup_climate(
    hass: HomeAssistant, options: dict[str, Any], data: dict[str, Any] | None = None
) -> tuple[MockConfigEntry, SatClimate, SatFakeCoordinator]:
    hass.states.async_set("sensor.test_inside_sensor", "20.9")
    hass.states.async_set("sensor.test_outside_sensor", "9.9")

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            **DEFAULT_USER_DATA,
            CONF_HEATING_SYSTEM: HEATING_SYSTEM_RADIATORS,
            CONF_MINIMUM_SETPOINT: 57,
            **(data or {}),
        },
        options={CONF_HEATING_CURVE_COEFFICIENT: 1.8, CONF_MAXIMUM_SETPOINT: 75, **options},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    climate = entry.runtime_data.climate
    coordinator = entry.runtime_data.coordinator
    assert isinstance(climate, SatClimate)
    assert isinstance(coordinator, SatFakeCoordinator)
    return entry, climate, coordinator


async def test_pwm_starts_once_the_boiler_temperature_arrives(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    entry, climate, coordinator = await setup_climate(
        hass, {CONF_FORCE_PULSE_WIDTH_MODULATION: True}
    )
    assert climate.pwm is not None

    await climate.async_set_target_temperature(21.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    await climate.async_control_heating_loop()

    assert climate.pwm.status == PWMStatus.IDLE
    assert not [
        record
        for record in caplog.records
        if record.levelno >= logging.WARNING and "PWM" in record.getMessage()
    ]

    await coordinator.async_set_boiler_temperature(57)
    await climate.async_control_heating_loop()

    assert climate.pwm.status != PWMStatus.IDLE
    assert climate.pwm.duty_cycle is not None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_enabled_attribute_matches_the_effective_state(hass: HomeAssistant) -> None:
    entry, climate, coordinator = await setup_climate(hass, {})

    await coordinator.async_set_boiler_temperature(57)
    await climate.async_set_target_temperature(21.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    await climate.async_control_heating_loop()

    assert climate.pulse_width_modulation_enabled
    assert climate.extra_state_attributes is not None
    assert climate.extra_state_attributes["pulse_width_modulation_enabled"] is True
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_dynamic_minimum_setpoint_starts_from_the_options_value(hass: HomeAssistant) -> None:
    entry, climate, coordinator = await setup_climate(
        hass, {CONF_DYNAMIC_MINIMUM_SETPOINT: True, CONF_MINIMUM_SETPOINT: 40}
    )

    assert coordinator.minimum_setpoint == 40
    assert climate.minimum_setpoint.current == 40
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_full_duty_cycle_stays_on(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry, climate, coordinator = await setup_climate(
        hass, {CONF_FORCE_PULSE_WIDTH_MODULATION: True}
    )
    assert climate.pwm is not None

    await coordinator.async_set_boiler_temperature(30)
    await climate.async_set_target_temperature(25.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    await climate.async_control_heating_loop()
    assert climate.pwm.status == PWMStatus.ON
    assert climate.pwm.duty_cycle is not None
    assert climate.pwm.duty_cycle[1] == 0

    freezer.tick(timedelta(seconds=climate.pwm.duty_cycle[0] + 1))
    await climate.async_control_heating_loop()

    assert climate.pwm.status == PWMStatus.ON
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_dynamic_minimum_setpoint_below_the_overshoot_value_still_enables_pwm(
    hass: HomeAssistant,
) -> None:
    entry, climate, coordinator = await setup_climate(hass, {CONF_DYNAMIC_MINIMUM_SETPOINT: True})
    await coordinator.async_set_boiler_temperature(57)
    climate.minimum_setpoint.warming_up(replace(coordinator.boiler, return_temperature=200))
    climate.minimum_setpoint.calculate(
        replace(coordinator.boiler, return_temperature=0), PWMStatus.ON
    )
    assert climate.minimum_setpoint.current < coordinator.minimum_setpoint

    await climate.async_set_target_temperature(21.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    await climate.async_control_heating_loop()

    assert climate.pulse_width_modulation_enabled
    assert climate.setpoint == coordinator.minimum_setpoint
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    ("options", "enabled"),
    [
        ({CONF_DYNAMIC_MINIMUM_SETPOINT: True, CONF_DYNAMIC_MINIMUM_SETPOINT_VERSION: 2}, True),
        ({CONF_DYNAMIC_MINIMUM_SETPOINT: True, CONF_DYNAMIC_MINIMUM_SETPOINT_VERSION: 1}, False),
        ({}, False),
    ],
)
async def test_overshoot_handling_enables_pwm_only_for_dynamic_minimum_setpoint_v2(
    hass: HomeAssistant, options: dict[str, Any], enabled: bool
) -> None:
    entry, climate, coordinator = await setup_climate(hass, {**options, CONF_MINIMUM_SETPOINT: 30})
    await climate.async_set_target_temperature(21.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    await coordinator.async_set_control_setpoint(60)
    await coordinator.async_set_heater_state(DeviceState.ON)
    await coordinator.async_set_boiler_temperature(75)
    assert coordinator.device_status == BoilerStatus.OVERSHOOT_HANDLING

    await climate.async_control_heating_loop()

    assert climate.pulse_width_modulation_enabled is enabled
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_flow_settled_below_the_setpoint_does_not_enable_pwm(hass: HomeAssistant) -> None:
    entry, climate, coordinator = await setup_climate(
        hass,
        {
            CONF_DYNAMIC_MINIMUM_SETPOINT: True,
            CONF_DYNAMIC_MINIMUM_SETPOINT_VERSION: 2,
            CONF_MINIMUM_SETPOINT: 30,
        },
    )
    await climate.async_set_target_temperature(21.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    await coordinator.async_set_control_setpoint(60)
    await coordinator.async_set_heater_state(DeviceState.ON)
    await coordinator.async_set_boiler_temperature(50)
    assert coordinator.device_status == BoilerStatus.BELOW_SETPOINT

    await climate.async_control_heating_loop()

    assert not climate.pulse_width_modulation_enabled
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_closed_valves_hold_the_minimum_setpoint(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    hass.states.async_set(
        "climate.radiator",
        HVACMode.HEAT,
        {"hvac_action": "idle", "temperature": 21.0, "current_temperature": 20.8},
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            **DEFAULT_USER_DATA,
            CONF_HEATING_SYSTEM: HEATING_SYSTEM_RADIATORS,
            CONF_MINIMUM_SETPOINT: 57,
            CONF_MAXIMUM_SETPOINT: 75,
            CONF_RADIATORS: ["climate.radiator"],
        },
        options={CONF_HEATING_CURVE_COEFFICIENT: 1.8, CONF_FORCE_PULSE_WIDTH_MODULATION: True},
    )
    hass.states.async_set("sensor.test_inside_sensor", "20.9")
    hass.states.async_set("sensor.test_outside_sensor", "9.9")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    climate, coordinator = entry.runtime_data.climate, entry.runtime_data.coordinator

    await coordinator.async_set_boiler_temperature(57)
    await climate.async_set_target_temperature(21.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    for _ in range(3):
        await climate.async_control_heating_loop()

    assert climate.pwm.status == PWMStatus.IDLE
    assert coordinator.setpoint == MINIMUM_SETPOINT
    assert not coordinator.device_active
    assert (
        len(
            [
                record
                for record in caplog.records
                if record.levelno == logging.INFO and "No valves are open" in record.getMessage()
            ]
        )
        == 1
    )
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_closed_valves_keep_the_pwm_enabled(hass: HomeAssistant) -> None:
    hass.states.async_set(
        "climate.radiator",
        HVACMode.HEAT,
        {"hvac_action": "idle", "temperature": 21.0, "current_temperature": 20.8},
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            **DEFAULT_USER_DATA,
            CONF_HEATING_SYSTEM: HEATING_SYSTEM_RADIATORS,
            CONF_MINIMUM_SETPOINT: 57,
            CONF_MAXIMUM_SETPOINT: 75,
            CONF_RADIATORS: ["climate.radiator"],
        },
        options={CONF_HEATING_CURVE_COEFFICIENT: 1.8},
    )
    hass.states.async_set("sensor.test_inside_sensor", "20.9")
    hass.states.async_set("sensor.test_outside_sensor", "9.9")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    climate = entry.runtime_data.climate

    await climate.async_set_target_temperature(21.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    await climate.async_set_pulse_width_modulation(enabled=True)
    await climate.async_control_heating_loop()

    assert climate.pwm.enabled
    assert climate.pwm.status == PWMStatus.IDLE
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_disable_clears_the_adjusted_setpoint(hass: HomeAssistant) -> None:
    entry, climate, coordinator = await setup_climate(
        hass, {CONF_FORCE_PULSE_WIDTH_MODULATION: True}
    )
    assert climate.pwm is not None
    await coordinator.async_set_boiler_temperature(57)
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    await climate.async_set_target_temperature(21.0)
    await hass.async_block_till_done()
    assert climate.pwm.setpoint > MINIMUM_SETPOINT

    climate.pwm.disable()

    assert climate.pwm.setpoint == MINIMUM_SETPOINT
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_reset_keeps_the_adjusted_setpoint(hass: HomeAssistant) -> None:
    entry, climate, coordinator = await setup_climate(
        hass, {CONF_FORCE_PULSE_WIDTH_MODULATION: True}
    )
    assert climate.pwm is not None
    await coordinator.async_set_boiler_temperature(57)
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    await climate.async_set_target_temperature(21.0)
    await hass.async_block_till_done()
    adjusted = climate.pwm.setpoint
    assert adjusted > MINIMUM_SETPOINT

    climate.pwm.reset()
    assert climate.pwm.setpoint == adjusted

    await climate.async_control_heating_loop()
    assert climate.pwm.setpoint == adjusted
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_cycle_limit_survives_resets_and_holds_off(hass: HomeAssistant) -> None:
    entry, climate, coordinator = await setup_climate(
        hass, {CONF_FORCE_PULSE_WIDTH_MODULATION: True}
    )
    assert climate.pwm is not None
    await coordinator.async_set_boiler_temperature(57)
    await climate.async_set_hvac_mode(HVACMode.HEAT)

    for target in (21.0, 21.05, 21.1, 21.15):
        await climate.async_set_target_temperature(target)
        await climate.async_control_heating_loop()

    assert climate.pwm.status == PWMStatus.OFF
    assert climate.setpoint == MINIMUM_SETPOINT
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_burns_pwm_ends_itself_are_not_cut_short(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry, climate, coordinator = await setup_climate(
        hass, {CONF_FORCE_PULSE_WIDTH_MODULATION: True}
    )
    assert climate.pwm is not None
    await coordinator.async_set_boiler_temperature(57)
    await climate.async_set_target_temperature(21.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)

    for _ in range(3):
        await climate.async_control_heating_loop()
        assert climate.pwm.status == PWMStatus.ON

        # The burner lights about a minute after PWM switches ON
        freezer.tick(timedelta(seconds=60))
        for _ in range(120):
            freezer.tick(timedelta(seconds=30))
            await climate.async_control_heating_loop()
            coordinator.async_update_listeners()
            if is_off(climate.pwm.status):
                break

        assert climate.pwm.status == PWMStatus.OFF

        freezer.tick(timedelta(hours=1))

    await climate.async_control_heating_loop()
    freezer.tick(timedelta(seconds=30))
    await climate.async_control_heating_loop()
    assert climate.pwm.status == PWMStatus.ON

    assert coordinator.flame.health_status != FlameStatus.PWM_SHORT
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    ("burns", "status"),
    [((30,), PWMStatus.ON), ((30, 30), PWMStatus.OFF)],
    ids=["one_cut", "restarted_burn_cut_too"],
)
async def test_a_restarted_burn_the_boiler_cuts_short_ends_the_duty_cycle(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    burns: tuple[int, ...],
    status: PWMStatus,
) -> None:
    entry, climate, coordinator = await setup_climate(
        hass, {CONF_FORCE_PULSE_WIDTH_MODULATION: True}
    )
    assert climate.pwm is not None
    await coordinator.async_set_boiler_temperature(57)
    await climate.async_set_target_temperature(21.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    await climate.async_control_heating_loop()
    assert climate.pwm.status == PWMStatus.ON
    assert climate.pwm.duty_cycle is not None
    assert climate.pwm.duty_cycle[0] > sum(burns) + 90 * len(burns)

    # The fake boiler lights with the heater, before PWM switches ON
    await coordinator.async_set_heater_state(DeviceState.OFF)
    coordinator.async_update_listeners()

    for seconds in burns:
        await coordinator.async_set_heater_state(DeviceState.ON)
        coordinator.async_update_listeners()
        freezer.tick(timedelta(seconds=seconds))
        await coordinator.async_set_heater_state(DeviceState.OFF)
        coordinator.async_update_listeners()
        freezer.tick(timedelta(seconds=90))
        await climate.async_control_heating_loop()

    assert climate.pwm.status == status
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_burns_handed_over_to_hot_water_do_not_end_the_duty_cycle(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry, climate, coordinator = await setup_climate(
        hass, {CONF_FORCE_PULSE_WIDTH_MODULATION: True}
    )
    assert climate.pwm is not None
    await coordinator.async_set_boiler_temperature(57)
    await climate.async_set_target_temperature(21.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    await climate.async_control_heating_loop()
    assert climate.pwm.status == PWMStatus.ON

    # The fake boiler lights with the heater, before PWM switches ON
    await coordinator.async_set_heater_state(DeviceState.OFF)
    coordinator.async_update_listeners()

    for _ in range(2):
        await coordinator.async_set_heater_state(DeviceState.ON)
        coordinator.async_update_listeners()
        freezer.tick(timedelta(seconds=30))
        await coordinator.async_set_heater_state(DeviceState.OFF)
        coordinator.async_update_listeners()
        freezer.tick(timedelta(seconds=5))
        with patch.object(
            type(coordinator), "hot_water_active", new_callable=PropertyMock, return_value=True
        ):
            coordinator.async_update_listeners()
        freezer.tick(timedelta(seconds=90))
        await climate.async_control_heating_loop()

    assert climate.pwm.status == PWMStatus.ON
    assert coordinator.flame.cut_short_burn_ends == ()
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_an_early_off_phase_lasts_until_the_planned_cycle_ends(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry, climate, coordinator = await setup_climate(
        hass, {CONF_FORCE_PULSE_WIDTH_MODULATION: True}
    )
    assert climate.pwm is not None
    await coordinator.async_set_boiler_temperature(30)
    await climate.async_set_target_temperature(25.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    await climate.async_control_heating_loop()
    assert climate.pwm.duty_cycle is not None
    on_time, off_time = climate.pwm.duty_cycle
    assert off_time == 0

    # The fake boiler lights with the heater, before PWM switches ON
    await coordinator.async_set_heater_state(DeviceState.OFF)
    coordinator.async_update_listeners()

    for _ in range(2):
        await coordinator.async_set_heater_state(DeviceState.ON)
        coordinator.async_update_listeners()
        freezer.tick(timedelta(seconds=30))
        await coordinator.async_set_heater_state(DeviceState.OFF)
        coordinator.async_update_listeners()
        freezer.tick(timedelta(seconds=90))
        await climate.async_control_heating_loop()
    assert climate.pwm.status == PWMStatus.OFF

    freezer.tick(timedelta(seconds=30))
    await climate.async_control_heating_loop()
    assert climate.pwm.status == PWMStatus.OFF

    freezer.tick(timedelta(seconds=on_time))
    await climate.async_control_heating_loop()
    assert climate.pwm.status == PWMStatus.ON
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_pwm_stays_enabled_until_the_setpoint_clears_the_minimum_by_a_margin(
    hass: HomeAssistant,
) -> None:
    entry, climate, coordinator = await setup_climate(hass, {})
    await coordinator.async_set_boiler_temperature(57)
    await climate.async_set_target_temperature(21.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)

    async def settle_at(requested: float) -> None:
        with patch.object(
            SatClimate, "requested_setpoint", new_callable=PropertyMock, return_value=requested
        ):
            for _ in range(30):
                await climate.async_control_heating_loop()

    await settle_at(coordinator.minimum_setpoint - 1)
    assert climate.pulse_width_modulation_enabled
    assert climate.pwm.status == PWMStatus.ON

    await settle_at(coordinator.minimum_setpoint + 1)
    assert climate.pulse_width_modulation_enabled
    assert climate.pwm.status == PWMStatus.ON

    await settle_at(coordinator.minimum_setpoint + 3)
    assert not climate.pulse_width_modulation_enabled
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_hot_water_flow_does_not_shape_the_duty_cycle(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry, climate, coordinator = await setup_climate(
        hass, {CONF_FORCE_PULSE_WIDTH_MODULATION: True}
    )
    await coordinator.async_set_boiler_temperature(57)
    await climate.async_set_target_temperature(21.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    await climate.async_control_heating_loop()
    assert climate.pwm.status == PWMStatus.ON
    requested = climate.requested_setpoint

    freezer.tick(timedelta(seconds=181))
    await climate.pwm.update(
        boiler=replace(coordinator.boiler, hot_water_active=True, flow_temperature=65.0),
        flame=coordinator.flame,
        requested_setpoint=requested,
    )
    duty_cycle = climate.pwm.duty_cycle

    await climate.pwm.update(
        boiler=coordinator.boiler, flame=coordinator.flame, requested_setpoint=requested
    )

    assert climate.pwm.status == PWMStatus.ON
    assert climate.pwm.duty_cycle == duty_cycle
    assert await hass.config_entries.async_unload(entry.entry_id)


BOILER_TEMPERATURE = 57.0


async def prepare_pwm(hass: HomeAssistant) -> tuple[SatClimate, SatFakeCoordinator, PWM, float]:
    _, climate, coordinator = await setup_climate(hass, {})
    await coordinator.async_set_boiler_temperature(BOILER_TEMPERATURE)
    await climate.async_set_target_temperature(21.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    await climate.async_control_heating_loop()

    pwm = PWM(
        CycleConfig(maximum_time=780, maximum_count=4),
        climate.heating_curve,
        automatic_duty_cycle=True,
    )
    base_offset = climate.heating_curve.base_offset
    requested = base_offset + 0.5 * (BOILER_TEMPERATURE - base_offset)
    return climate, coordinator, pwm, requested


async def tick(
    pwm: PWM,
    coordinator: SatFakeCoordinator,
    requested: float,
    *,
    flame: bool = False,
    hot_water: bool = False,
    flow: float = BOILER_TEMPERATURE,
) -> None:
    await pwm.update(
        boiler=replace(
            coordinator.boiler,
            flame_active=flame,
            hot_water_active=hot_water,
            flow_temperature=flow,
        ),
        flame=replace(coordinator.flame, is_active=flame, is_inactive=not flame),
        requested_setpoint=requested,
    )


def saved(pwm: PWM) -> State:
    return State(
        "climate.test",
        "heat",
        {
            "pulse_width_modulation_enabled": True,
            "pulse_width_modulation_state": pwm.status.name,
            "pulse_width_modulation_switched_at": pwm.switched_at,
            "pulse_width_modulation_boiler_temperature": pwm.boiler_temperature,
            "pulse_width_modulation_cycle_starts": pwm.cycle_starts,
        },
    )


async def test_cycle_cap_is_a_rolling_hour(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    _, coordinator, pwm, requested = await prepare_pwm(hass)
    starts = [time() - age for age in (3200, 3000, 2900, 2800)]
    pwm.restore(State("climate.test", "heat", {"pulse_width_modulation_cycle_starts": starts}))

    await tick(pwm, coordinator, requested)
    assert pwm.status == PWMStatus.OFF
    assert pwm.cycles_this_hour == 4

    freezer.tick(timedelta(seconds=460))
    await tick(pwm, coordinator, requested)
    assert pwm.status == PWMStatus.ON
    assert pwm.cycles_this_hour == 4


async def test_restart_resumes_the_off_phase_and_the_cycle_count(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    climate, coordinator, pwm, requested = await prepare_pwm(hass)
    await tick(pwm, coordinator, requested, flame=True)
    assert pwm.status == PWMStatus.ON
    assert pwm.duty_cycle is not None
    off_time = pwm.duty_cycle[1]
    state = saved(pwm)

    freezer.tick(timedelta(seconds=60))
    restarted = PWM(
        CycleConfig(maximum_time=780, maximum_count=4),
        climate.heating_curve,
        automatic_duty_cycle=True,
    )
    restarted.restore(state)
    assert restarted.cycles_this_hour == 1

    await tick(restarted, coordinator, requested)
    assert restarted.status == PWMStatus.OFF

    freezer.tick(timedelta(seconds=off_time))
    await tick(restarted, coordinator, requested)
    assert restarted.status == PWMStatus.ON
    assert restarted.cycles_this_hour == 2


async def test_restore_keeps_the_learned_boiler_temperature(hass: HomeAssistant) -> None:
    climate, coordinator, pwm, requested = await prepare_pwm(hass)
    pwm.restore(
        State(
            "climate.test",
            "heat",
            {
                "pulse_width_modulation_state": PWMStatus.OFF.name,
                "pulse_width_modulation_switched_at": time() - 10,
                "pulse_width_modulation_boiler_temperature": 54.0,
            },
        )
    )

    await tick(pwm, coordinator, requested, flow=40.0)

    assert pwm.status == PWMStatus.OFF
    assert pwm.boiler_temperature == 54.0
    base_offset = climate.heating_curve.base_offset
    assert pwm.last_duty_cycle_percentage == round(
        (requested - base_offset) / (54.0 - base_offset) * 100, 2
    )


@pytest.mark.parametrize(
    "attributes",
    [
        {},
        {"pulse_width_modulation_cycle_starts": "later"},
        {"pulse_width_modulation_cycle_starts": [None, "x", time() + 3600, time() - 7200]},
        {"pulse_width_modulation_state": "ON", "pulse_width_modulation_switched_at": "later"},
        {"pulse_width_modulation_state": "ON", "pulse_width_modulation_switched_at": time() + 3600},
        {"pulse_width_modulation_state": "IDLE", "pulse_width_modulation_switched_at": time() - 10},
        {"pulse_width_modulation_boiler_temperature": "warm"},
        {"pulse_width_modulation_boiler_temperature": 0.0},
    ],
)
async def test_unusable_restored_data_keeps_the_current_behaviour(
    hass: HomeAssistant, attributes: dict[str, Any]
) -> None:
    _, coordinator, pwm, requested = await prepare_pwm(hass)
    pwm.restore(
        State("climate.test", "heat", {"pulse_width_modulation_enabled": True, **attributes})
    )

    await tick(pwm, coordinator, requested, flow=50.0)

    assert pwm.enabled
    assert pwm.status == PWMStatus.ON
    assert pwm.cycles_this_hour == 1
    assert pwm.boiler_temperature == 50.0


async def test_climate_restores_the_pwm_phase_from_its_attributes(hass: HomeAssistant) -> None:
    switched_at = time() - 30
    mock_restore_cache(
        hass,
        [
            State(
                "climate.mock_title",
                HVACMode.HEAT,
                {
                    "temperature": 21.0,
                    "pulse_width_modulation_enabled": True,
                    "pulse_width_modulation_state": PWMStatus.ON.name,
                    "pulse_width_modulation_switched_at": switched_at,
                    "pulse_width_modulation_boiler_temperature": 54.0,
                    "pulse_width_modulation_cycle_starts": [switched_at],
                },
            )
        ],
    )

    entry, climate, coordinator = await setup_climate(
        hass, {CONF_FORCE_PULSE_WIDTH_MODULATION: True}
    )
    await coordinator.async_set_boiler_temperature(BOILER_TEMPERATURE)
    await climate.async_control_heating_loop()

    assert climate.pwm.cycles_this_hour == 1
    assert climate.pwm.status == PWMStatus.OFF
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_the_on_phase_waits_for_the_flame_and_ends_with_its_ignition(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    _, coordinator, pwm, requested = await prepare_pwm(hass)

    await tick(pwm, coordinator, requested)
    assert pwm.status == PWMStatus.ON
    assert pwm.duty_cycle is not None
    on_time = pwm.duty_cycle[0]

    freezer.tick(timedelta(seconds=PWM_IGNITION_TIMEOUT_SECONDS - 60))
    await tick(pwm, coordinator, requested)
    assert pwm.status == PWMStatus.ON

    await tick(pwm, coordinator, requested, flame=True)
    freezer.tick(timedelta(seconds=on_time - 10))
    await tick(pwm, coordinator, requested, flame=True)
    assert pwm.status == PWMStatus.ON

    freezer.tick(timedelta(seconds=20))
    await tick(pwm, coordinator, requested, flame=True)
    assert pwm.status == PWMStatus.OFF


async def test_no_flame_within_the_timeout_ends_the_phase_and_counts_as_a_cycle(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    _, coordinator, pwm, requested = await prepare_pwm(hass)

    await tick(pwm, coordinator, requested)
    freezer.tick(timedelta(seconds=PWM_IGNITION_TIMEOUT_SECONDS + 1))
    await tick(pwm, coordinator, requested)

    assert pwm.status == PWMStatus.OFF
    assert pwm.cycles_this_hour == 1


async def test_a_hot_water_flame_never_starts_the_on_phase(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    _, coordinator, pwm, requested = await prepare_pwm(hass)

    await tick(pwm, coordinator, requested, flame=True, hot_water=True, flow=65.0)
    freezer.tick(timedelta(seconds=PWM_IGNITION_TIMEOUT_SECONDS - 60))
    await tick(pwm, coordinator, requested, flame=True, hot_water=True, flow=65.0)
    assert pwm.status == PWMStatus.ON

    freezer.tick(timedelta(seconds=61))
    await tick(pwm, coordinator, requested, flame=True, hot_water=True, flow=65.0)
    assert pwm.status == PWMStatus.OFF


async def test_a_flame_dropout_restarts_the_warm_up_window(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    _, coordinator, pwm, requested = await prepare_pwm(hass)
    await tick(pwm, coordinator, requested, flame=True)
    assert pwm.status == PWMStatus.ON

    freezer.tick(timedelta(seconds=100))
    await tick(pwm, coordinator, requested)
    freezer.tick(timedelta(seconds=100))
    await tick(pwm, coordinator, requested, flame=True, flow=60.0)

    assert pwm.boiler_temperature == pytest.approx(0.2 * 60.0 + 0.8 * BOILER_TEMPERATURE)


async def test_a_gateway_outage_never_counts_as_an_ignition(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    _, coordinator, pwm, requested = await prepare_pwm(hass)
    await tick(pwm, coordinator, requested)
    assert pwm.status == PWMStatus.ON
    switched_at = pwm.switched_at

    await coordinator.async_set_heater_state(DeviceState.OFF)
    coordinator.update_flame()
    assert coordinator.flame.is_inactive

    await coordinator.async_set_heater_state(DeviceState.ON)
    with patch.object(type(coordinator), "online", new_callable=PropertyMock, return_value=False):
        coordinator.update_flame()

    assert coordinator.flame_active
    assert coordinator.flame.is_inactive

    freezer.tick(timedelta(seconds=30))
    await pwm.update(
        boiler=coordinator.boiler, flame=coordinator.flame, requested_setpoint=requested
    )

    assert pwm.status == PWMStatus.ON
    assert pwm.switched_at == switched_at


async def test_closed_valves_keep_the_off_phase_running(hass: HomeAssistant) -> None:
    radiator = {"temperature": 21.0, "current_temperature": 20.8}
    hass.states.async_set("climate.radiator", HVACMode.HEAT, {"hvac_action": "heating", **radiator})
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            **DEFAULT_USER_DATA,
            CONF_HEATING_SYSTEM: HEATING_SYSTEM_RADIATORS,
            CONF_MINIMUM_SETPOINT: 57,
            CONF_MAXIMUM_SETPOINT: 75,
            CONF_RADIATORS: ["climate.radiator"],
        },
        options={CONF_HEATING_CURVE_COEFFICIENT: 1.8, CONF_FORCE_PULSE_WIDTH_MODULATION: True},
    )
    hass.states.async_set("sensor.test_inside_sensor", "20.9")
    hass.states.async_set("sensor.test_outside_sensor", "9.9")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    climate, coordinator = entry.runtime_data.climate, entry.runtime_data.coordinator

    await coordinator.async_set_boiler_temperature(57)
    await climate.async_set_target_temperature(21.0)
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    await climate.async_control_heating_loop()
    assert climate.pwm.status == PWMStatus.ON
    cycles = climate.pwm.cycles_this_hour

    hass.states.async_set("climate.radiator", HVACMode.HEAT, {"hvac_action": "idle", **radiator})
    await climate.async_control_heating_loop()
    assert climate.pwm.enabled
    assert climate.pwm.status == PWMStatus.OFF
    assert climate.pwm.cycles_this_hour == cycles

    hass.states.async_set("climate.radiator", HVACMode.HEAT, {"hvac_action": "heating", **radiator})
    await climate.async_control_heating_loop()
    assert climate.pwm.status == PWMStatus.OFF
    assert climate.pwm.cycles_this_hour == cycles
    assert await hass.config_entries.async_unload(entry.entry_id)


async def saturated_climate(
    hass: HomeAssistant,
) -> tuple[MockConfigEntry, SatClimate, SatFakeCoordinator]:
    entry, climate, coordinator = await setup_climate(
        hass,
        {
            CONF_DYNAMIC_MINIMUM_SETPOINT: True,
            CONF_DYNAMIC_MINIMUM_SETPOINT_VERSION: DYNAMIC_MINIMUM_SETPOINT_VERSION_2,
        },
        {CONF_OVERSHOOT_PROTECTION: True},
    )
    await coordinator.async_set_boiler_temperature(30)
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    await climate.async_set_target_temperature(25.0)
    return entry, climate, coordinator


async def test_a_saturated_duty_cycle_on_the_initial_flow_reading_keeps_pwm(
    hass: HomeAssistant,
) -> None:
    entry, climate, _ = await saturated_climate(hass)

    await climate.async_set_pulse_width_modulation(enabled=True)
    await climate.async_control_heating_loop()

    assert climate.pwm.duty_cycle is not None
    assert climate.pwm.duty_cycle[1] == 0
    assert not climate.pwm.floor_observed
    assert climate.pwm.enabled
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_saturated_duty_cycle_after_a_target_change_leaves_pwm(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry, climate, _ = await saturated_climate(hass)

    await climate.async_set_pulse_width_modulation(enabled=True)
    await climate.async_control_heating_loop()
    await climate.async_control_heating_loop()
    freezer.tick(timedelta(seconds=HEATER_STARTUP_TIMEFRAME + 1))
    await climate.async_control_heating_loop()

    assert not climate.pwm.enabled
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_saturated_duty_cycle_after_a_delayed_ignition_leaves_pwm(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry, climate, coordinator = await saturated_climate(hass)

    with patch.object(
        type(coordinator), "flame_active", new_callable=PropertyMock, return_value=False
    ):
        await climate.async_set_pulse_width_modulation(enabled=True)
        await climate.async_control_heating_loop()
        freezer.tick(timedelta(minutes=5))
        await climate.async_control_heating_loop()

    await climate.async_control_heating_loop()
    freezer.tick(timedelta(seconds=HEATER_STARTUP_TIMEFRAME + 1))
    await climate.async_control_heating_loop()

    assert not climate.pwm.enabled
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_saturated_duty_cycle_long_after_a_target_change_keeps_pwm(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry, climate, _ = await saturated_climate(hass)
    freezer.tick(TARGET_CHANGE_SATURATION_WINDOW + timedelta(minutes=1))

    await climate.async_set_pulse_width_modulation(enabled=True)
    await climate.async_control_heating_loop()
    await climate.async_control_heating_loop()
    freezer.tick(timedelta(seconds=HEATER_STARTUP_TIMEFRAME + 1))
    await climate.async_control_heating_loop()

    assert climate.pwm.floor_observed
    assert climate.pwm.duty_cycle is not None
    assert climate.pwm.duty_cycle[1] == 0
    assert climate.pwm.enabled
    assert await hass.config_entries.async_unload(entry.entry_id)


RADIATOR = {"temperature": 21.0, "current_temperature": 20.8}


class SaturatedBoiler:
    """A boiler whose flow settles at 37.5 °C at its lowest power, asked for 40 °C."""

    def __init__(self, hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
        self.hass = hass
        self.freezer = freezer
        self.request = 40.0
        self.flow = 37.5
        self.level: float | None = 0.0
        self.hot_water = False

    async def setup(self, options: dict[str, Any] | None = None) -> None:
        self.hass.states.async_set(
            "climate.radiator", HVACMode.HEAT, {"hvac_action": "heating", **RADIATOR}
        )
        self.entry, self.climate, self.coordinator = await setup_climate(
            self.hass,
            options or {},
            {CONF_MINIMUM_SETPOINT: 42, CONF_RADIATORS: ["climate.radiator"]},
        )
        self.coordinator.config.supports_relative_modulation_management = True
        await self.climate.async_set_hvac_mode(HVACMode.HEAT)

    async def run(
        self, minutes: float, before_step: Callable[[], None] = lambda: None
    ) -> list[bool]:
        """Run the control loop every 30 s and return whether each step modulated."""
        modulated = []
        for _ in range(int(minutes * 2)):
            self.freezer.tick(timedelta(seconds=30))
            before_step()
            await self.coordinator.async_set_boiler_temperature(self.flow)
            await self.climate.async_control_heating_loop()
            modulated.append(self.modulating)

        return modulated

    async def modulate(self) -> None:
        await self.setup()
        await self.run(10)
        self.assert_modulating()

    async def serve_hot_water(self) -> None:
        self.hot_water = True
        await self.run(2)
        assert not self.modulating
        self.hot_water = False

    async def end_burn(self) -> None:
        await self.coordinator.async_set_heater_state(DeviceState.OFF)
        self.coordinator.async_update_listeners()

    @property
    def modulating(self) -> bool:
        assert self.climate.extra_state_attributes is not None
        return self.climate.extra_state_attributes["saturation_modulation_active"] is True

    def assert_modulating(self) -> None:
        assert self.modulating
        assert not self.climate.pulse_width_modulation_enabled
        assert self.coordinator.setpoint == self.request
        assert self.coordinator.control_max_relative_modulation == 100

    def assert_pwm(self) -> None:
        assert not self.modulating
        assert self.climate.pulse_width_modulation_enabled
        assert self.climate.pwm.status == PWMStatus.ON
        assert self.coordinator.setpoint == 42
        assert self.coordinator.control_max_relative_modulation == 0


@pytest.fixture
def boiler(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> Generator[SaturatedBoiler]:
    boiler = SaturatedBoiler(hass, freezer)

    with (
        patch.object(
            SatClimate,
            "requested_setpoint",
            new_callable=PropertyMock,
            side_effect=lambda: boiler.request,
        ),
        patch.object(
            SatFakeCoordinator,
            "relative_modulation_value",
            new_callable=PropertyMock,
            side_effect=lambda: boiler.level,
        ),
        patch.object(
            SatFakeCoordinator,
            "hot_water_active",
            new_callable=PropertyMock,
            side_effect=lambda: boiler.hot_water,
        ),
    ):
        yield boiler


async def test_a_shortfall_at_the_lowest_power_lets_the_boiler_modulate(
    boiler: SaturatedBoiler, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    await boiler.setup()

    await boiler.run(8)
    boiler.assert_pwm()
    await boiler.run(1.5)

    boiler.assert_modulating()
    assert caplog.text.count("letting the boiler modulate") == 1


async def test_an_interrupted_shortfall_keeps_pwm(boiler: SaturatedBoiler) -> None:
    await boiler.setup()
    await boiler.run(7)

    boiler.flow = 39.0
    await boiler.run(0.5)
    boiler.flow = 37.5
    await boiler.run(4.5)

    boiler.assert_pwm()


async def test_a_saturated_duty_cycle_that_reaches_the_request_keeps_pwm(
    boiler: SaturatedBoiler,
) -> None:
    boiler.flow = 40.0
    await boiler.setup()

    await boiler.run(30)

    assert boiler.climate.pwm.duty_cycle is not None
    assert boiler.climate.pwm.duty_cycle[1] == 0
    boiler.assert_pwm()


async def test_a_cold_start_keeps_pwm(boiler: SaturatedBoiler) -> None:
    boiler.flow = 30.0
    await boiler.setup()
    await boiler.run(3)

    boiler.flow = 40.0
    await boiler.run(10)

    boiler.assert_pwm()


async def test_hot_water_restarts_the_saturation_window(boiler: SaturatedBoiler) -> None:
    await boiler.setup()
    await boiler.run(7)

    boiler.hot_water = True
    await boiler.run(2)
    assert not boiler.modulating
    assert boiler.coordinator.setpoint == 42
    boiler.hot_water = False
    await boiler.run(7.5)

    boiler.assert_pwm()


async def test_a_relight_between_two_control_loops_restarts_the_saturation_window(
    boiler: SaturatedBoiler,
) -> None:
    await boiler.setup()
    await boiler.run(7)

    await boiler.end_burn()
    await boiler.coordinator.async_set_heater_state(DeviceState.ON)
    boiler.coordinator.async_update_listeners()
    await boiler.run(4.5)

    boiler.assert_pwm()


async def test_a_boiler_without_a_modulation_cap_keeps_pwm(boiler: SaturatedBoiler) -> None:
    await boiler.setup()
    boiler.coordinator.config.supports_relative_modulation_management = False

    await boiler.run(15)

    assert not boiler.modulating
    assert boiler.coordinator.setpoint == 42


@pytest.mark.parametrize(
    "options",
    [
        {CONF_FORCE_PULSE_WIDTH_MODULATION: True},
        {CONF_DYNAMIC_MINIMUM_SETPOINT: True, CONF_DYNAMIC_MINIMUM_SETPOINT_VERSION: 1},
        {CONF_DYNAMIC_MINIMUM_SETPOINT: True, CONF_DYNAMIC_MINIMUM_SETPOINT_VERSION: 2},
    ],
    ids=["forced", "dynamic_v1", "dynamic_v2"],
)
async def test_a_shortfall_in_the_other_modes_keeps_pwm(
    boiler: SaturatedBoiler, options: dict[str, Any]
) -> None:
    await boiler.setup(options)
    await boiler.climate.async_set_pulse_width_modulation(enabled=True)

    await boiler.run(15)

    boiler.assert_pwm()


@pytest.mark.parametrize(
    ("lowest_level", "level", "flow"),
    [(0.0, 0.0, 40.0), (20.0, 20.0, 40.0), (20.0, 21.0, 42.0), (None, None, 42.0)],
    ids=["reported", "reported_above_zero", "slightly_higher_level", "not_reported"],
)
async def test_pwm_returns_once_the_lowest_power_reaches_the_request(
    boiler: SaturatedBoiler, lowest_level: float | None, level: float | None, flow: float
) -> None:
    boiler.level = lowest_level
    await boiler.setup()
    await boiler.run(10)
    boiler.level = 60.0 if lowest_level is not None else None
    boiler.flow = 40.0
    await boiler.run(20)
    boiler.assert_modulating()
    cycles = boiler.climate.pwm.cycles_this_hour

    boiler.level, boiler.flow = level, flow
    await boiler.run(5)
    boiler.assert_modulating()
    await boiler.run(0.5)

    boiler.assert_pwm()
    assert boiler.climate.pwm.cycles_this_hour == cycles


async def test_a_shortfall_just_over_the_margin_lets_the_boiler_modulate(
    boiler: SaturatedBoiler,
) -> None:
    boiler.flow = 38.4
    await boiler.setup()

    await boiler.run(10)

    boiler.assert_modulating()


async def test_a_sensor_outage_restarts_the_saturation_window(boiler: SaturatedBoiler) -> None:
    await boiler.setup()
    await boiler.run(7)

    boiler.hass.states.async_set("sensor.test_outside_sensor", "unavailable")
    await boiler.run(0.5)
    boiler.hass.states.async_set("sensor.test_outside_sensor", "9.9")
    await boiler.run(4.5)

    boiler.assert_pwm()


async def test_an_offline_gateway_ends_the_modulation(boiler: SaturatedBoiler) -> None:
    await boiler.setup()
    await boiler.run(10)
    boiler.assert_modulating()

    with patch.object(SatFakeCoordinator, "online", new_callable=PropertyMock, return_value=False):
        await boiler.run(0.5)
    assert not boiler.modulating
    await boiler.run(0.5)

    boiler.assert_pwm()


async def test_releasing_control_while_inputs_are_missing_ends_the_modulation(
    boiler: SaturatedBoiler,
) -> None:
    await boiler.setup()
    await boiler.run(10)
    boiler.hass.states.async_set("sensor.test_outside_sensor", "unavailable")
    await boiler.run(10)
    boiler.assert_modulating()

    await boiler.run(1)
    assert not boiler.modulating
    boiler.hass.states.async_set("sensor.test_outside_sensor", "9.9")
    await boiler.run(1)

    boiler.assert_pwm()


async def test_the_return_to_pwm_is_logged(
    boiler: SaturatedBoiler, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    await boiler.setup()
    await boiler.run(10)
    assert "No longer modulating" not in caplog.text

    await boiler.end_burn()
    await boiler.run(1)

    assert caplog.text.count("No longer modulating in place of a saturated duty cycle") == 1


async def test_an_interrupted_surplus_keeps_modulating(boiler: SaturatedBoiler) -> None:
    await boiler.setup()
    await boiler.run(10)
    boiler.level, boiler.flow = 60.0, 40.0
    await boiler.run(5)

    for level in (0.0, 60.0, 0.0):
        boiler.level = level
        await boiler.run(4)

    boiler.assert_modulating()


@pytest.mark.parametrize(
    ("lowest_level", "level", "flow"),
    [(0.0, 0.0, 40.0), (0.0, 2.0, 40.0), (None, None, 41.0)],
    ids=["always_zero", "just_above_the_lowest", "not_reported"],
)
async def test_a_boiler_that_holds_the_request_keeps_modulating(
    boiler: SaturatedBoiler, lowest_level: float | None, level: float | None, flow: float
) -> None:
    boiler.level = lowest_level
    await boiler.setup()
    await boiler.run(10)
    boiler.assert_modulating()

    boiler.level, boiler.flow = level, flow
    await boiler.run(60)

    boiler.assert_modulating()


async def test_the_ignition_after_a_modulated_burn_uses_the_minimum_setpoint(
    boiler: SaturatedBoiler,
) -> None:
    await boiler.setup()
    await boiler.run(10)
    boiler.assert_modulating()

    await boiler.end_burn()
    await boiler.run(0.5)
    boiler.assert_pwm()
    await boiler.run(7.5)

    boiler.assert_pwm()


async def test_hot_water_ends_the_modulation(boiler: SaturatedBoiler) -> None:
    await boiler.setup()
    await boiler.run(10)
    boiler.assert_modulating()

    boiler.hot_water = True
    await boiler.run(0.5)
    assert not boiler.modulating
    assert boiler.coordinator.setpoint == 42
    boiler.hot_water = False
    await boiler.run(4.5)
    boiler.assert_pwm()
    await boiler.run(0.5)

    boiler.assert_modulating()


async def test_hot_water_reported_after_the_flame_went_out_shortens_the_next_window(
    boiler: SaturatedBoiler,
) -> None:
    await boiler.modulate()

    await boiler.end_burn()
    boiler.freezer.tick(timedelta(seconds=5))
    await boiler.climate.async_control_heating_loop()
    assert not boiler.modulating
    assert boiler.coordinator.setpoint == 42
    await boiler.end_burn()
    boiler.freezer.tick(timedelta(seconds=5))
    boiler.hot_water = True
    boiler.coordinator.async_update_listeners()
    await boiler.serve_hot_water()
    await boiler.run(4.5)
    boiler.assert_pwm()
    await boiler.run(0.5)

    boiler.assert_modulating()


async def test_a_burn_that_ends_without_hot_water_keeps_the_full_window(
    boiler: SaturatedBoiler,
) -> None:
    await boiler.modulate()

    await boiler.end_burn()
    await boiler.run(8.5)
    boiler.assert_pwm()
    await boiler.run(1)

    boiler.assert_modulating()


@pytest.mark.parametrize("hot_water", [False, True], ids=["alone", "then_hot_water"])
@pytest.mark.parametrize("ending", ["overshoot", "demand_met"])
async def test_other_endings_keep_the_full_window(
    boiler: SaturatedBoiler, ending: str, hot_water: bool
) -> None:
    await boiler.modulate()

    if ending == "overshoot":
        with patch.object(
            SatFakeCoordinator,
            "device_status",
            new_callable=PropertyMock,
            return_value=BoilerStatus.OVERSHOOT_HANDLING,
        ):
            await boiler.run(0.5)
    else:
        boiler.flow = 42.0
        await boiler.run(5.5)
    boiler.assert_pwm()
    boiler.flow = 37.5
    if hot_water:
        await boiler.serve_hot_water()
    await boiler.run(8)
    boiler.assert_pwm()
    await boiler.run(1)

    boiler.assert_modulating()


async def test_the_short_window_after_hot_water_expires(boiler: SaturatedBoiler) -> None:
    await boiler.modulate()
    await boiler.serve_hot_water()

    boiler.flow = 40.0
    await boiler.run(15)
    boiler.flow = 37.5
    await boiler.run(5)
    boiler.assert_pwm()
    await boiler.run(0.5)

    boiler.assert_modulating()


@pytest.mark.parametrize("ending", ["burn_ends", "hot_water"])
async def test_the_short_window_covers_only_the_first_burn_after_hot_water(
    boiler: SaturatedBoiler, ending: str
) -> None:
    await boiler.modulate()
    await boiler.serve_hot_water()
    await boiler.run(2)

    if ending == "hot_water":
        await boiler.serve_hot_water()
    else:
        await boiler.end_burn()
    await boiler.run(8)
    boiler.assert_pwm()
    await boiler.run(1.5)

    boiler.assert_modulating()


async def test_every_hot_water_interruption_is_judged_on_its_own(boiler: SaturatedBoiler) -> None:
    await boiler.modulate()
    for _ in range(2):
        await boiler.serve_hot_water()
        await boiler.run(5)
        boiler.assert_modulating()

    await boiler.end_burn()
    await boiler.run(8.5)
    boiler.assert_pwm()
    await boiler.run(1)

    boiler.assert_modulating()


async def test_the_short_window_survives_repeated_hot_water(boiler: SaturatedBoiler) -> None:
    await boiler.modulate()
    await boiler.serve_hot_water()
    await boiler.run(0.5)
    await boiler.serve_hot_water()
    await boiler.run(5)

    boiler.assert_modulating()


async def test_an_overshoot_ends_the_modulation_without_a_cut_short_burn(
    boiler: SaturatedBoiler,
) -> None:
    await boiler.setup()
    # Only a burn that lights during the ON phase has a planned length to fall short of
    await boiler.run(1)
    await boiler.end_burn()
    await boiler.run(10)
    boiler.assert_modulating()

    boiler.flow = 47.0
    with patch.object(
        SatFakeCoordinator,
        "device_status",
        new_callable=PropertyMock,
        return_value=BoilerStatus.OVERSHOOT_HANDLING,
    ):
        await boiler.run(0.5)
    boiler.assert_pwm()
    await boiler.end_burn()
    await boiler.run(1.5)

    assert boiler.coordinator.flame.cut_short_burn_ends == ()


async def test_closed_valves_end_the_modulation(boiler: SaturatedBoiler) -> None:
    await boiler.setup()
    await boiler.run(10)
    boiler.assert_modulating()

    boiler.hass.states.async_set(
        "climate.radiator", HVACMode.HEAT, {"hvac_action": "idle", **RADIATOR}
    )
    await boiler.run(0.5)

    assert not boiler.modulating
    assert boiler.climate.pwm.status == PWMStatus.OFF
    assert boiler.coordinator.setpoint == MINIMUM_SETPOINT


async def test_switching_the_heating_off_ends_the_modulation(boiler: SaturatedBoiler) -> None:
    await boiler.setup()
    await boiler.run(10)
    boiler.assert_modulating()

    await boiler.climate.async_set_hvac_mode(HVACMode.OFF)
    assert not boiler.modulating
    await boiler.climate.async_set_hvac_mode(HVACMode.HEAT)
    await boiler.run(1)

    boiler.assert_pwm()


async def test_a_modulated_burn_that_ends_while_inputs_are_missing_restores_the_minimum_setpoint(
    boiler: SaturatedBoiler,
) -> None:
    await boiler.setup()
    await boiler.run(10)
    boiler.assert_modulating()

    boiler.hass.states.async_set("sensor.test_outside_sensor", "unavailable")
    await boiler.run(0.5)
    assert boiler.coordinator.setpoint == boiler.request
    await boiler.end_burn()
    await boiler.run(0.5)

    boiler.assert_pwm()


async def test_a_reload_starts_again_in_pwm(boiler: SaturatedBoiler) -> None:
    await boiler.setup()
    await boiler.run(10)
    boiler.assert_modulating()

    assert await boiler.hass.config_entries.async_reload(boiler.entry.entry_id)
    await boiler.hass.async_block_till_done()
    boiler.climate = boiler.entry.runtime_data.climate
    boiler.coordinator = boiler.entry.runtime_data.coordinator
    boiler.coordinator.config.supports_relative_modulation_management = True
    await boiler.run(1)

    boiler.assert_pwm()


async def test_a_request_above_the_pwm_range_follows_the_existing_path(
    boiler: SaturatedBoiler,
) -> None:
    await boiler.setup()
    await boiler.run(10)
    boiler.assert_modulating()

    boiler.request = 46.0
    await boiler.run(20)
    assert not boiler.modulating
    assert not boiler.climate.pulse_width_modulation_enabled
    assert boiler.coordinator.control_max_relative_modulation == 100

    boiler.request = 40.0
    await boiler.run(10)

    assert boiler.climate.pulse_width_modulation_enabled


async def test_demand_hovering_around_the_threshold_does_not_switch_rapidly(
    boiler: SaturatedBoiler,
) -> None:
    await boiler.setup()
    started = boiler.freezer.time_to_freeze

    def follow_demand() -> None:
        elapsed = (boiler.freezer.time_to_freeze - started).total_seconds()
        boiler.request = round(39.0 + 2.0 * math.sin(elapsed / 1800 * math.tau), 1)
        capped = boiler.coordinator.control_max_relative_modulation == 0
        boiler.flow = 37.5 if capped else max(37.5, boiler.coordinator.setpoint or 0.0)
        boiler.level = 0.0 if boiler.flow == 37.5 else 20.0

    modulated = await boiler.run(60, follow_demand)

    switches = [i for i in range(1, len(modulated)) if modulated[i] != modulated[i - 1]]
    assert switches
    assert all(later - earlier >= 10 for earlier, later in pairwise(switches))
    assert boiler.climate.pwm.cycles_this_hour <= 1


async def test_no_demand_while_waiting_for_the_flame_ends_the_phase(hass: HomeAssistant) -> None:
    _, coordinator, pwm, requested = await prepare_pwm(hass)

    await tick(pwm, coordinator, requested)
    assert pwm.status == PWMStatus.ON

    await tick(pwm, coordinator, 0.0)
    assert pwm.status == PWMStatus.OFF


async def test_cycle_cap_survives_disable_and_enable(hass: HomeAssistant) -> None:
    _, coordinator, pwm, requested = await prepare_pwm(hass)
    starts = [time() - 100 * i for i in range(1, 5)]
    pwm.restore(State("climate.test", "heat", {"pulse_width_modulation_cycle_starts": starts}))

    pwm.disable()
    pwm.enable()
    await tick(pwm, coordinator, requested)

    assert pwm.cycles_this_hour == 4
    assert pwm.status == PWMStatus.OFF


async def test_a_hot_water_flame_does_not_extend_the_on_phase(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    _, coordinator, pwm, requested = await prepare_pwm(hass)

    await tick(pwm, coordinator, requested, flame=True)
    assert pwm.duty_cycle is not None
    freezer.tick(timedelta(seconds=pwm.duty_cycle[0] + 1))
    await tick(pwm, coordinator, requested, flame=True, hot_water=True, flow=65.0)

    assert pwm.status == PWMStatus.OFF
    assert pwm.switched_at is not None
    assert time() - pwm.switched_at < 1


@pytest.mark.parametrize(("age", "status"), [(5000, PWMStatus.ON), (10, PWMStatus.OFF)])
async def test_a_restored_phase_is_finished_once_its_duration_has_passed(
    hass: HomeAssistant, age: int, status: PWMStatus
) -> None:
    _, coordinator, pwm, requested = await prepare_pwm(hass)
    pwm.restore(
        State(
            "climate.test",
            "heat",
            {
                "pulse_width_modulation_state": PWMStatus.ON.name,
                "pulse_width_modulation_switched_at": time() - age,
            },
        )
    )

    await tick(pwm, coordinator, requested)

    assert pwm.status == status
    assert pwm.switched_at is not None
    assert (time() - pwm.switched_at < 1) == (status == PWMStatus.ON)


async def test_the_duty_cycle_follows_the_boiler_temperature_settled_in_the_same_update(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    climate, coordinator, pwm, requested = await prepare_pwm(hass)
    await tick(pwm, coordinator, requested, flame=True, flow=30.0)

    freezer.tick(timedelta(seconds=HEATER_STARTUP_TIMEFRAME + 1))
    await tick(pwm, coordinator, requested, flame=True, flow=55.0)

    base_offset = climate.heating_curve.base_offset
    assert pwm.floor_observed
    assert pwm.last_duty_cycle_percentage == round(
        (requested - base_offset) / (55.0 - base_offset) * 100, 2
    )


@pytest.mark.parametrize(
    ("flame", "hot_water"), [(False, False), (True, True)], ids=["flame lost", "hot water"]
)
async def test_the_observed_floor_is_forgotten_when_the_heating_burn_stops(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, flame: bool, hot_water: bool
) -> None:
    _, coordinator, pwm, requested = await prepare_pwm(hass)
    await tick(pwm, coordinator, requested, flame=True)
    freezer.tick(timedelta(seconds=HEATER_STARTUP_TIMEFRAME + 1))
    await tick(pwm, coordinator, requested, flame=True)
    assert pwm.floor_observed

    await tick(pwm, coordinator, requested, flame=flame, hot_water=hot_water)

    assert pwm.status == PWMStatus.ON
    assert not pwm.floor_observed


async def test_an_on_phase_heats_cold_water_with_a_setpoint_below_the_cold_setpoint(
    hass: HomeAssistant,
) -> None:
    entry, climate, coordinator = await setup_climate(
        hass,
        {
            CONF_DYNAMIC_MINIMUM_SETPOINT: True,
            CONF_DYNAMIC_MINIMUM_SETPOINT_VERSION: DYNAMIC_MINIMUM_SETPOINT_VERSION_2,
        },
        {CONF_OVERSHOOT_PROTECTION: True, CONF_MINIMUM_SETPOINT: 10},
    )
    await coordinator.async_set_boiler_temperature(15)
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    await climate.async_set_target_temperature(22.0)

    with patch.object(
        type(coordinator), "flame_active", new_callable=PropertyMock, return_value=False
    ):
        await climate.async_set_pulse_width_modulation(enabled=True)
        await climate.async_control_heating_loop()

    assert climate.pwm.status == PWMStatus.ON
    assert climate.setpoint == 25
    assert coordinator.device_active
    assert await hass.config_entries.async_unload(entry.entry_id)
