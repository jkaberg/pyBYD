"""Parking-lights-off command gated by vehicle learn info."""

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
LEARN_KEY = "lightStopVehConfigLearnInfo"


def _capabilities(learn_info: dict[str, int] | None) -> VehicleCapabilities:
    latest = VehicleLatestConfig(cf_fixed_list=[LatestConfigFunction(function_no="1008")])
    return VehicleCapabilities.from_latest_config(VIN, latest, learn_info=learn_info)


@pytest.mark.parametrize(
    ("learn_info", "expected"),
    [
        ({LEARN_KEY: 1}, True),
        ({LEARN_KEY: 0}, False),
        ({LEARN_KEY: -1}, False),
        ({}, False),
        (None, False),
    ],
)
def test_capability_and_command_gate_agree(learn_info: dict[str, int] | None, expected: bool) -> None:
    """No functionNo is known, so only positive learn info enables the command."""
    capabilities = _capabilities(learn_info)
    assert capabilities.parking_lights_off is expected
    verdict = evaluate_command_gate(RemoteCommand.CLOSE_PARKING_LIGHTS, capabilities, learn_info=learn_info)
    assert verdict.supported is expected
    if not expected:
        assert verdict.reason == "learn_info_missing"


def test_basic_control_permission_is_required_for_guests() -> None:
    capabilities = _capabilities({LEARN_KEY: 1})
    verdict = evaluate_command_gate(
        RemoteCommand.CLOSE_PARKING_LIGHTS,
        capabilities,
        learn_info={LEARN_KEY: 1},
        is_shared=True,
        guest_permissions=frozenset({"2"}),
    )
    assert verdict.supported is False
    assert verdict.reason == "guest_permission_denied"


@pytest.mark.asyncio
async def test_client_uses_closelightstop() -> None:
    client = BydClient(BydConfig(username="u", password="p", control_pin="123456"))
    client._commands_enabled = True
    client._remote_control = AsyncMock(return_value=RemoteControlResult(control_state=1, success=True))  # type: ignore[method-assign]

    await client.turn_off_parking_lights(VIN)

    client._remote_control.assert_awaited_once_with(
        VIN, RemoteCommand.CLOSE_PARKING_LIGHTS, command_pwd=client._require_command_pwd(None)
    )


@pytest.mark.asyncio
async def test_car_does_not_offer_parking_lights_off_without_capability() -> None:
    client = BydClient(BydConfig(username="u", password="p"))
    client.turn_off_parking_lights = AsyncMock()  # type: ignore[method-assign]
    car = BydCar(client, VIN, Vehicle(vin=VIN), capabilities=_capabilities(None))

    assert car.finder.parking_lights_off_available is False
    with pytest.raises(BydEndpointNotSupportedError) as exc_info:
        await car.finder.turn_off_parking_lights()
    assert exc_info.value.code == "capability_unsupported"
    client.turn_off_parking_lights.assert_not_called()
