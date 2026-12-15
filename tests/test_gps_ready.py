from __future__ import annotations

import pytest

from pybyd._api.gps import is_gps_info_ready

PLACEHOLDER = {"gpsTimeStamp": 0, "latitude": 0.0, "longitude": 0.0, "direction": 0.0}
FIX = {"gpsTimeStamp": 1765813250, "latitude": 59.9, "longitude": 10.7, "direction": 90.0}


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"requestSerial": "ABC"},
        {"res": 1, "data": PLACEHOLDER},
        {"res": "1", "data": PLACEHOLDER, "requestSerial": "ABC"},
    ],
)
def test_pending_gps_result_is_not_ready(payload: dict) -> None:
    assert not is_gps_info_ready(payload)


@pytest.mark.parametrize(
    "payload",
    [
        {"res": 2, "data": FIX},
        {"res": "2", "data": FIX, "requestSerial": "ABC"},
        {"data": FIX},
    ],
)
def test_answered_gps_result_is_ready(payload: dict) -> None:
    assert is_gps_info_ready(payload)
