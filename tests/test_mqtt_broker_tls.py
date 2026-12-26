"""TLS settings for the BYD MQTT brokers (#132)."""

from __future__ import annotations

import asyncio
import logging
import ssl
from unittest.mock import MagicMock

import pytest

from pybyd._mqtt import _X509_V_FLAG_NO_CHECK_TIME, BydMqttRuntime, _build_tls_context

TR_BROKER = "nxmqoversea-tr.byd.auto"
DIGICERT_GLOBAL_ROOT_CA_SERIAL = "083BE056904246B1A1756AC95991C74A"


@pytest.mark.parametrize("host", [TR_BROKER, "nxmqoversea-au.byd.auto"])
def test_chain_and_hostname_are_always_verified(host: str) -> None:
    context = _build_tls_context(host)

    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


@pytest.mark.parametrize(
    ("host", "ignored"),
    [
        (TR_BROKER, True),
        (TR_BROKER.upper(), True),
        ("nxmqoversea-au.byd.auto", False),
        (f"{TR_BROKER}.example.com", False),
    ],
)
def test_expiry_is_only_ignored_for_the_turkish_broker(host: str, ignored: bool) -> None:
    context = _build_tls_context(host)

    assert bool(context.verify_flags & _X509_V_FLAG_NO_CHECK_TIME) is ignored


def test_turkish_broker_trusts_the_dropped_root() -> None:
    serials = {cert["serialNumber"] for cert in _build_tls_context(TR_BROKER).get_ca_certs()}

    assert DIGICERT_GLOBAL_ROOT_CA_SERIAL in serials


@pytest.mark.parametrize(
    ("host", "not_after", "warns"),
    [
        (TR_BROKER, "Oct 20 23:59:59 2025 GMT", False),
        (TR_BROKER, "Oct 20 23:59:59 2099 GMT", True),
        ("nxmqoversea-au.byd.auto", "Oct 20 23:59:59 2099 GMT", False),
    ],
)
def test_warns_once_byd_has_renewed_the_certificate(
    host: str, not_after: str, warns: bool, caplog: pytest.LogCaptureFixture
) -> None:
    sock = MagicMock(spec=ssl.SSLSocket)
    sock.getpeercert.return_value = {"notAfter": not_after}
    client = MagicMock()
    client.socket.return_value = sock
    runtime = BydMqttRuntime(
        loop=MagicMock(spec=asyncio.AbstractEventLoop), decrypt_key_hex="00" * 16, on_event=lambda _event: None
    )

    with caplog.at_level(logging.WARNING):
        runtime._warn_if_cert_renewed(client, host)
        runtime._warn_if_cert_renewed(client, host)

    assert caplog.text.count("BYD has renewed the certificate") == int(warns)
