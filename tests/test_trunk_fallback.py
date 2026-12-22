"""Trunk commands on cars that declare the trunk but not 1020/1021 (hass-byd-vehicle#271)."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from pybyd.client import BydClient
from pybyd.config import BydConfig
from pybyd.models.command_gating import evaluate_command_gate
from pybyd.models.control import RemoteCommand
from pybyd.models.latest_config import LatestConfigFunction, VehicleCapabilities, VehicleLatestConfig
from pybyd.models.vehicle import Vehicle

_VIN = "TESTV1N0000000000"
_TRUNK = (RemoteCommand.OPEN_TRUNK, RemoteCommand.CLOSE_TRUNK)

# getLatestConfig from a Song Plus DM-i (BR), whose trunk opens and closes remotely
_SONG_PLUS = [
    "1007",
    "1008",
    "1012",
    "1013",
    "10130001",
    "10130002",
    "10130003",
    "1014",
    "1016",
    "1001",
    "1002",
    "10020001",
    "10020002",
    "10020003",
    "10020004",
    "10020005",
    "1003",
    "10030001",
    "10030002",
    "10030004",
    "10030005",
    "1004",
    "10040001",
    "1005",
    "1006",
]


def _latest(function_nos: list[str]) -> VehicleLatestConfig:
    return VehicleLatestConfig(cf_fixed_list=[LatestConfigFunction(function_no=fn) for fn in function_nos])


def _trunk_support(function_nos: list[str], learn_info: dict[str, int] | None) -> tuple[bool, bool]:
    """Return (open, close), checking that capabilities and command gates agree."""
    caps = VehicleCapabilities.from_latest_config(_VIN, _latest(function_nos), learn_info=learn_info)
    gates = tuple(evaluate_command_gate(cmd, caps, learn_info=learn_info).supported for cmd in _TRUNK)
    assert gates == (caps.open_trunk, caps.close_trunk)
    return gates  # type: ignore[return-value]


def test_song_plus_gets_trunk_but_not_windows() -> None:
    learn_info = {"trunkLearnInfo": 1, "openWindowLearnInfo": 0, "openWindow499LearnInfo": 1}
    assert _trunk_support(_SONG_PLUS, learn_info) == (True, True)

    caps = VehicleCapabilities.from_latest_config(_VIN, _latest(_SONG_PLUS), learn_info=learn_info)
    assert caps.open_windows is False
    # diagnostics keep showing what the car really declares
    assert caps.function_nos == sorted(_SONG_PLUS)


@pytest.mark.parametrize("learn_info", [None, {}, {"trunkLearnInfo": 0}, {"trunkLearnInfo": -1}])
def test_trunk_node_alone_is_not_enough(learn_info: dict[str, int] | None) -> None:
    assert _trunk_support(_SONG_PLUS, learn_info) == (False, False)


def test_learn_info_alone_is_not_enough() -> None:
    assert _trunk_support(["1005"], {"trunkLearnInfo": 1}) == (False, False)


def test_declared_command_is_taken_at_its_word() -> None:
    """A car listing only open must not get close from the fallback."""
    assert _trunk_support([*_SONG_PLUS, "1020"], {"trunkLearnInfo": 1}) == (True, False)


def test_guest_allow_list_still_applies() -> None:
    learn_info = {"trunkLearnInfo": 1}
    caps = VehicleCapabilities.from_latest_config(_VIN, _latest(_SONG_PLUS), learn_info=learn_info)

    def supported(granted: set[str]) -> bool:
        return evaluate_command_gate(
            RemoteCommand.OPEN_TRUNK,
            caps,
            learn_info=learn_info,
            is_shared=True,
            guest_permissions=frozenset(granted),
        ).supported

    assert supported({"2", "21"}) is True
    assert supported({"2", "21", "1005"}) is False
    assert supported({"2", "21", "1005", "1020"}) is True


@pytest.mark.asyncio
async def test_client_passes_learn_info_to_capabilities() -> None:
    client = BydClient(BydConfig(username="u", password="p"))
    client._vehicle_metadata_by_vin[_VIN] = Vehicle(vin=_VIN, vehicle_fun_learn_info={"trunkLearnInfo": 1})
    client.get_latest_config = AsyncMock(return_value=_latest(_SONG_PLUS))  # type: ignore[method-assign]

    caps = await client.get_vehicle_capabilities(_VIN)

    assert caps.open_trunk is True
    assert caps.close_trunk is True
