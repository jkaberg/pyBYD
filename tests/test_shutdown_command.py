"""Public one-click shutdown command and its vehicle capability gate."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from pybyd.car import BydCar
from pybyd.client import BydClient
from pybyd.config import BydConfig
from pybyd.models.command_gating import evaluate_command_gate
from pybyd.models.control import RemoteCommand, RemoteControlResult
from pybyd.models.latest_config import VehicleCapabilities
from pybyd.models.vehicle import Vehicle

VIN = "TESTVIN0000000000"


def _capabilities(function_nos: list[str]) -> VehicleCapabilities:
    return VehicleCapabilities.model_validate({"vin": VIN, "source": "test_fixture", "functionNos": function_nos})


def test_shutdown_requires_one_click_shutdown_capability() -> None:
    """Cars without functionNo 1031 must not receive TURNOFFENGINE."""
    assert evaluate_command_gate(RemoteCommand.SHUTDOWN, _capabilities(["1031"])).supported is True
    verdict = evaluate_command_gate(RemoteCommand.SHUTDOWN, _capabilities([]))
    assert verdict.supported is False
    assert verdict.reason == "function_no_missing"


@pytest.mark.asyncio
async def test_client_shutdown_uses_turnoffengine() -> None:
    client = BydClient(BydConfig(username="u", password="p", control_pin="123456"))
    client._commands_enabled = True
    expected = RemoteControlResult(control_state=1, success=True)
    client._remote_control = AsyncMock(return_value=expected)  # type: ignore[method-assign]

    result = await client.shutdown_vehicle(VIN)

    assert result is expected
    client._remote_control.assert_awaited_once_with(
        VIN, RemoteCommand.SHUTDOWN, command_pwd=client._require_command_pwd(None)
    )


@pytest.mark.asyncio
async def test_car_shutdown_delegates_to_client() -> None:
    client = BydClient(BydConfig(username="u", password="p"))
    client.shutdown_vehicle = AsyncMock(return_value=RemoteControlResult(control_state=1, success=True))  # type: ignore[method-assign]
    car = BydCar(client, VIN, Vehicle(vin=VIN))

    await car.shutdown()

    client.shutdown_vehicle.assert_awaited_once_with(VIN)
