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
