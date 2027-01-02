"""Defrost and wiper-heat commands with per-vehicle capability gating."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from pybyd.car import BydCar
from pybyd.client import BydClient
from pybyd.config import BydConfig
from pybyd.exceptions import BydEndpointNotSupportedError
from pybyd.models.command_gating import evaluate_command_gate
from pybyd.models.control import RemoteCommand, RemoteControlResult
from pybyd.models.latest_config import LatestConfigFunction, VehicleCapabilities, VehicleLatestConfig
from pybyd.models.vehicle import Vehicle

VIN = "TESTVIN0000000000"
FEATURES = (
    ("front_defrost", "1018", RemoteCommand.FRONT_DEFROST_ON, RemoteCommand.FRONT_DEFROST_OFF),
    ("electric_defrost", "1019", RemoteCommand.ELECTRIC_DEFROST_ON, RemoteCommand.ELECTRIC_DEFROST_OFF),
    ("front_wiper_heat", "1033", RemoteCommand.FRONT_WIPER_HEAT_ON, RemoteCommand.FRONT_WIPER_HEAT_OFF),
)


def _latest(function_nos: list[str]) -> VehicleLatestConfig:
    return VehicleLatestConfig(
        cf_fixed_list=[LatestConfigFunction(function_no=function_no) for function_no in function_nos]
    )


def _capabilities(function_nos: list[str]) -> VehicleCapabilities:
    return VehicleCapabilities.model_validate({"vin": VIN, "source": "test_fixture", "functionNos": function_nos})


@pytest.mark.parametrize(("feature", "function_no", "on_command", "off_command"), FEATURES)
def test_commands_require_their_function_no(
    feature: str,
    function_no: str,
    on_command: RemoteCommand,
    off_command: RemoteCommand,
) -> None:
    """A car without the feature must not receive either direction."""
    supported = VehicleCapabilities.from_latest_config(VIN, _latest([function_no]))
    assert getattr(supported, feature) is True
    assert evaluate_command_gate(on_command, supported).supported is True
    assert evaluate_command_gate(off_command, supported).supported is True

    unsupported = VehicleCapabilities.from_latest_config(VIN, _latest([]))
    assert getattr(unsupported, feature) is False
    assert evaluate_command_gate(on_command, unsupported).supported is False
    assert evaluate_command_gate(off_command, unsupported).supported is False


@pytest.mark.parametrize(
    ("method_name", "on_command", "off_command"),
    [(name, on, off) for name, _fn, on, off in FEATURES],
)
@pytest.mark.asyncio
async def test_client_selects_on_off_command(
    method_name: str,
    on_command: RemoteCommand,
    off_command: RemoteCommand,
) -> None:
    client = BydClient(BydConfig(username="u", password="p", control_pin="123456"))
    client._commands_enabled = True
    client._remote_control = AsyncMock(return_value=RemoteControlResult(control_state=1, success=True))  # type: ignore[method-assign]
    method = getattr(client, f"set_{method_name}")

    await method(VIN, enable=True)
    await method(VIN, enable=False)

    assert client._remote_control.await_args_list[0].args[:2] == (VIN, on_command)
    assert client._remote_control.await_args_list[1].args[:2] == (VIN, off_command)


@pytest.mark.parametrize(("feature", "function_no", "on_command", "off_command"), FEATURES)
@pytest.mark.asyncio
async def test_car_does_not_offer_unsupported_feature(
    feature: str,
    function_no: str,
    on_command: RemoteCommand,
    off_command: RemoteCommand,
) -> None:
    client = BydClient(BydConfig(username="u", password="p"))
    setattr(client, f"set_{feature}", AsyncMock())
    car = BydCar(client, VIN, Vehicle(vin=VIN), capabilities=_capabilities([]))
    hvac_method = getattr(car.hvac, f"set_{feature}")

    assert getattr(car.hvac, f"{feature}_available") is False
    with pytest.raises(BydEndpointNotSupportedError) as exc_info:
        await hvac_method(True)
    assert exc_info.value.code == "capability_unsupported"
    getattr(client, f"set_{feature}").assert_not_called()
