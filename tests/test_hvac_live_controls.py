"""Air source, vents and compressor on a running climate session (hass-byd-vehicle #267, #268)."""

from __future__ import annotations

from typing import Any

import pytest

from pybyd._capabilities.hvac import HvacCapability
from pybyd._state_engine import VehicleStateEngine
from pybyd.models.control import ClimateStartParams
from pybyd.models.hvac import HvacStatus
from pybyd.models.realtime import AirCirculationMode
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


def _running(**fields: Any) -> HvacStatus:
    base = {"status": 1, "cycleChoice": 2, "windPosition": 3, "airConditioningMode": 2, "windMode": 2, "pm": 5}
    return HvacStatus.model_validate({**base, **fields})


@pytest.mark.parametrize("mode", [AirCirculationMode.EXTERNAL, AirCirculationMode.INTERNAL])
async def test_cycle_choice_follows_the_command(mode: AirCirculationMode) -> None:
    engine, cap, sent = _setup()
    await engine.update_hvac(_running(cycleChoice=3 - int(mode)))
    await cap.start(temperature=21, duration=10, cycle_mode=int(mode))
    assert sent[-1]["cycleMode"] == int(mode)
    assert sent[-1]["airSet"] is None
    assert engine.snapshot.hvac is not None
    assert engine.snapshot.hvac.cycle_choice == mode


async def test_vents_are_sent_in_manual_mode() -> None:
    engine, cap, sent = _setup()
    await cap.start(temperature=21, duration=10, wind_mode=5)
    assert sent[-1]["airConditioningMode"] == 2
    assert sent[-1]["windMode"] == 5
    assert sent[-1]["windLevel"] == 3
    assert "acSwitch" not in sent[-1]
    with pytest.raises(ValueError, match="wind_mode"):
        await cap.start(temperature=21, duration=10, wind_mode=6)


async def test_changing_vents_keeps_the_running_fan_level() -> None:
    engine, cap, sent = _setup()
    await engine.update_hvac(_running(windPosition=6))
    await cap.start(temperature=21, duration=10, wind_mode=3)
    assert sent[-1]["windMode"] == 3
    assert sent[-1]["windLevel"] == 6
    assert sent[-1]["airSet"] is None
    assert engine.snapshot.hvac is not None
    assert engine.snapshot.hvac.wind_mode == 3


async def test_compressor_off_and_on_again() -> None:
    engine, cap, sent = _setup()
    await engine.update_hvac(_running(acSwitch=2))
    await cap.start(temperature=21, duration=10, compressor=False)
    assert sent[-1]["airConditioningMode"] == 2
    assert sent[-1]["acSwitch"] == 1
    assert sent[-1]["airSet"] is None
    assert engine.snapshot.hvac is not None
    assert engine.snapshot.hvac.is_compressor_on is False

    # a setpoint change must not turn it back on
    await cap.start(temperature=23, duration=10)
    assert sent[-1]["acSwitch"] == 1
    assert sent[-1]["airSet"] == "14"

    await cap.start(temperature=23, duration=10, compressor=True)
    assert sent[-1]["airConditioningMode"] == 2
    assert sent[-1]["acSwitch"] == 2
    assert sent[-1]["airSet"] is None
    assert engine.snapshot.hvac.is_compressor_on is True


async def test_auto_session_ignores_the_reported_compressor() -> None:
    engine, cap, sent = _setup()
    await engine.update_hvac(_running(airConditioningMode=1, acSwitch=1))
    await cap.start(temperature=21, duration=10)
    assert "acSwitch" not in sent[-1]
    assert sent[-1]["airConditioningMode"] == 1
