"""Steering wheel heat mapping, debug-log redaction and login identifierType."""

from __future__ import annotations

import json
import logging

import pytest

from pybyd._api._common import decode_respond_data
from pybyd._api.login import build_login_request
from pybyd._crypto.aes import aes_decrypt_utf8, aes_encrypt_hex
from pybyd._crypto.hashing import compute_checkcode, md5_hex, pwd_login_key, sha1_mixed
from pybyd._crypto.signing import build_sign_string
from pybyd._redact import redact_for_log
from pybyd.config import BydConfig
from pybyd.models.hvac import HvacStatus
from pybyd.models.realtime import StearingWheelHeat, VehicleRealtimeData


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (-1, StearingWheelHeat.ON),
        (1, StearingWheelHeat.OFF),
        (0, StearingWheelHeat.NO_DATA),
        (2, StearingWheelHeat.ON),
        (3, StearingWheelHeat.NO_DATA),
    ],
)
def test_steering_wheel_heat_enum(raw: int, expected: StearingWheelHeat) -> None:
    assert StearingWheelHeat(raw) is expected


@pytest.mark.parametrize(("raw", "expected"), [(-1, True), (1, False), (0, None)])
def test_is_steering_wheel_heating(raw: int, expected: bool | None) -> None:
    assert VehicleRealtimeData.model_validate({"steeringWheelHeatState": raw}).is_steering_wheel_heating is expected
    assert HvacStatus.model_validate({"steeringWheelHeatState": raw}).is_steering_wheel_heating is expected


def test_redact_masks_login_tokens() -> None:
    inner = {"token": {"userId": "1", "signToken": "s", "encryToken": "e"}, "other": 1}
    assert redact_for_log(inner) == {"token": "<redacted>", "other": 1}


def test_redact_masks_encrypted_blob_but_walks_decrypted_payload() -> None:
    assert redact_for_log({"respondData": "ABCDEF"}) == {"respondData": "<redacted>"}
    payload = {"data": {"respondData": {"elecPercent": 80, "signToken": "x"}}}
    assert redact_for_log(payload) == {"data": {"respondData": {"elecPercent": 80, "signToken": "<redacted>"}}}


def test_decoded_http_debug_log_is_redacted(caplog: pytest.LogCaptureFixture) -> None:
    key = "00" * 16
    body = json.dumps({"encryToken": "secret-value", "elecPercent": 80})
    response = {"respondData": aes_encrypt_hex(body, key)}
    with caplog.at_level(logging.DEBUG, logger="pybyd._api._common"):
        decoded = decode_respond_data(endpoint="/test", response=response, content_key=key)
    assert decoded["encryToken"] == "secret-value"
    assert "secret-value" not in caplog.text
    assert "elecPercent" in caplog.text


@pytest.mark.parametrize(("kwargs", "expected"), [({}, "0"), ({"identifier_type": "1"}, "1")])
def test_login_identifier_type(kwargs: dict[str, str], expected: str) -> None:
    config = BydConfig(username="user@example.com", password="pw", **kwargs)
    assert build_login_request(config, 0)["identifierType"] == expected


def test_identifier_type_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BYD_USERNAME", "u")
    monkeypatch.setenv("BYD_PASSWORD", "p")
    monkeypatch.setenv("BYD_IDENTIFIER_TYPE", "1")
    config = BydConfig.from_env()
    assert config.identifier_type == "1"


def test_login_omits_app_name() -> None:
    """BYD answers 1033 when the login carries pyBYD's ``appName``."""
    config = BydConfig(username="user@example.com", password="pw")
    request = build_login_request(config, 0)
    assert "appName" not in request

    # the signature has to cover exactly the fields that are sent
    inner = json.loads(aes_decrypt_utf8(request["encryData"], pwd_login_key("pw")))
    outer_keys = ("countryCode", "functionType", "identifier", "identifierType", "language", "reqTimestamp")
    signed = {**inner, **{key: request[key] for key in outer_keys}}
    assert request["sign"] == sha1_mixed(build_sign_string(signed, md5_hex("pw")))
    unchecked = {key: value for key, value in request.items() if key != "checkcode"}
    assert request["checkcode"] == compute_checkcode(unchecked)
