"""Issue #123: a requested fan level needs manual mode and a wind mode."""

from __future__ import annotations

from typing import Any

import pytest

from pybyd._capabilities.hvac import HvacCapability
from pybyd._state_engine import VehicleStateEngine
from pybyd.models.control import ClimateScheduleParams, ClimateStartParams
from pybyd.models.hvac import HvacStatus
from pybyd.models.standby import StandbyPlanCommand
from pybyd.models.vehicle import Vehicle


def _setup() -> tuple[VehicleStateEngine, HvacCapability, list[dict[str, Any]]]:
    engine = VehicleStateEngine("VIN", Vehicle(vin="VIN"))
    sent: list[dict[str, Any]] = []

    async def start_fn(vin: str, *, params: ClimateStartParams) -> None:
        sent.append(params.to_control_params_map())

    async def execute(cmd, specs):  # type: ignore[no-untyped-def]
        engine.register_projections(specs)
        await cmd()

    cap = HvacCapability(
        start_fn=start_fn,
        stop_fn=start_fn,
        schedule_fn=start_fn,
        vin="VIN",
        execute_command=execute,
        get_state=lambda: engine.snapshot,
    )
    return engine, cap, sent


def _running(mode: int, wind_mode: int) -> HvacStatus:
    return HvacStatus.model_validate(
        {
            "status": 1,
            "cycleChoice": 2,
            "windPosition": 3,
            "airConditioningMode": mode,
            "windMode": wind_mode,
            "pm": 5,
        }
    )


async def test_fan_level_sends_manual_mode() -> None:
    _, cap, sent = _setup()
    await cap.start(temperature=21, duration=10, fan_level=6)
    assert sent[-1]["airConditioningMode"] == 2
    assert sent[-1]["windMode"] == 2
    assert sent[-1]["windLevel"] == 6
    assert "acSwitch" not in sent[-1]


async def test_start_without_fan_level_is_unchanged() -> None:
    _, cap, sent = _setup()
    await cap.start(temperature=21, duration=10)
    assert sent[-1]["airConditioningMode"] == 1
    assert "windMode" not in sent[-1]


async def test_running_auto_session_stays_auto() -> None:
    engine, cap, sent = _setup()
    await engine.update_hvac(_running(mode=1, wind_mode=4))
    await cap.start(temperature=21, duration=10, cycle_mode=1)
    assert sent[-1]["airConditioningMode"] == 1
    assert "windMode" not in sent[-1]
    # Switching to a fan level does not inherit the vents AUTO picked.
    await cap.start(temperature=21, duration=10, fan_level=6)
    assert sent[-1]["windMode"] == 2


@pytest.mark.parametrize("fan_level", [None, 5])
async def test_running_manual_session_keeps_mode_and_vents(fan_level: int | None) -> None:
    engine, cap, sent = _setup()
    await engine.update_hvac(_running(mode=2, wind_mode=3))
    await cap.start(temperature=21, duration=10, cycle_mode=1, fan_level=fan_level)
    assert sent[-1]["airConditioningMode"] == 2
    assert sent[-1]["windMode"] == 3
    assert sent[-1]["windLevel"] == (fan_level or 3)


async def test_restart_before_status_refresh_keeps_manual() -> None:
    engine, cap, sent = _setup()
    await engine.update_hvac(HvacStatus.model_validate({"status": 2, "pm": 5}))
    await cap.start(temperature=21, duration=10, fan_level=6)
    await cap.start(temperature=21, duration=10, cycle_mode=1)
    assert sent[-1]["airConditioningMode"] == 2
    assert sent[-1]["windMode"] == 2
    assert sent[-1]["windLevel"] == 6


def test_schedules_and_standby_plans_are_unchanged() -> None:
    for data in (
        ClimateScheduleParams(temperature=21, booking_time=1).to_control_params_map(),
        StandbyPlanCommand.climate(21).control_params_map,
    ):
        assert data["airConditioningMode"] == 1
        assert "windMode" not in data
