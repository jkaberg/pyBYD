"""A rejected login logs the server code and message at debug."""

from __future__ import annotations

import logging

import pytest

from pybyd._api.login import parse_login_response
from pybyd.exceptions import BydAuthenticationError


def test_rejected_login_logs_code_and_message(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="pybyd._api.login")
    with pytest.raises(BydAuthenticationError) as exc_info:
        parse_login_response({"code": "1001", "message": "Account or password error"}, "s3cret-pw")
    assert exc_info.value.code == "1001"
    assert "Login rejected: code=1001 message=Account or password error" in caplog.text
    assert "s3cret-pw" not in caplog.text
