"""Internal MQTT bootstrap, parsing, and runtime helpers."""

from __future__ import annotations

import asyncio
import contextlib
import enum
import json
import logging
import ssl
import time
from collections.abc import Callable, Mapping
from typing import Any, cast

import paho.mqtt.client as mqtt
from pydantic import BaseModel, ConfigDict

from pybyd._api._common import build_inner_base, post_token_json
from pybyd._crypto.aes import aes_decrypt_utf8
from pybyd._crypto.hashing import md5_hex
from pybyd._redact import redact_for_log
from pybyd._transport import SecureTransport
from pybyd.config import BydConfig
from pybyd.exceptions import BydCryptoError, BydError
from pybyd.session import Session

# BYD never renewed the certificate on the Turkish broker: it expired
# 2025-10-20, and its chain ends in a root that newer CA bundles have dropped,
# so push could not connect at all (#132). Only for this host we ignore the
# expiry and trust that root ourselves. Chain and hostname are still checked,
# otherwise anyone in between could collect the MQTT login. Remove this once
# BYD replaces the certificate (we log a warning when that happens), the
# other regions are fine.
_EXPIRED_CERT_BROKERS = frozenset({"nxmqoversea-tr.byd.auto"})

# X509_V_FLAG_NO_CHECK_TIME from OpenSSL, the ssl module has no name for it
_X509_V_FLAG_NO_CHECK_TIME = 0x200000

# DigiCert Global Root CA, valid until 2031-11-10
_DIGICERT_GLOBAL_ROOT_CA = """\
-----BEGIN CERTIFICATE-----
MIIDrzCCApegAwIBAgIQCDvgVpBCRrGhdWrJWZHHSjANBgkqhkiG9w0BAQUFADBh
MQswCQYDVQQGEwJVUzEVMBMGA1UEChMMRGlnaUNlcnQgSW5jMRkwFwYDVQQLExB3
d3cuZGlnaWNlcnQuY29tMSAwHgYDVQQDExdEaWdpQ2VydCBHbG9iYWwgUm9vdCBD
QTAeFw0wNjExMTAwMDAwMDBaFw0zMTExMTAwMDAwMDBaMGExCzAJBgNVBAYTAlVT
MRUwEwYDVQQKEwxEaWdpQ2VydCBJbmMxGTAXBgNVBAsTEHd3dy5kaWdpY2VydC5j
b20xIDAeBgNVBAMTF0RpZ2lDZXJ0IEdsb2JhbCBSb290IENBMIIBIjANBgkqhkiG
9w0BAQEFAAOCAQ8AMIIBCgKCAQEA4jvhEXLeqKTTo1eqUKKPC3eQyaKl7hLOllsB
CSDMAZOnTjC3U/dDxGkAV53ijSLdhwZAAIEJzs4bg7/fzTtxRuLWZscFs3YnFo97
nh6Vfe63SKMI2tavegw5BmV/Sl0fvBf4q77uKNd0f3p4mVmFaG5cIzJLv07A6Fpt
43C/dxC//AH2hdmoRBBYMql1GNXRor5H4idq9Joz+EkIYIvUX7Q6hL+hqkpMfT7P
T19sdl6gSzeRntwi5m3OFBqOasv+zbMUZBfHWymeMr/y7vrTC0LUq7dBMtoM1O/4
gdW7jVg/tRvoSSiicNoxBN33shbyTApOB6jtSj1etX+jkMOvJwIDAQABo2MwYTAO
BgNVHQ8BAf8EBAMCAYYwDwYDVR0TAQH/BAUwAwEB/zAdBgNVHQ4EFgQUA95QNVbR
TLtm8KPiGxvDl7I90VUwHwYDVR0jBBgwFoAUA95QNVbRTLtm8KPiGxvDl7I90VUw
DQYJKoZIhvcNAQEFBQADggEBAMucN6pIExIK+t1EnE9SsPTfrgT1eXkIoyQY/Esr
hMAtudXH/vTBH1jLuG2cenTnmCmrEbXjcKChzUyImZOMkXDiqw8cvpOp/2PV5Adg
06O/nVsJ8dWO41P0jmP6P6fbtGbfYmbW0W5BjfIttep3Sp+dWOIrWcBAI+0tKIJF
PnlUkiaY4IBIqDfv8NZ5YBberOgOzW6sRBc4L0na4UU+Krk2U886UAb3LujEV0ls
YSEY1QSteDwsOoBrp+uvFRTp2InBuThs4pFsiv9kuXclVzDAGySj4dzp30d8tbQk
CAUw7C29C79Fv1C5qfPrmAESrciIxpg0X40KPMbp1ZWVbd4=
-----END CERTIFICATE-----
"""


def _build_tls_context(host: str) -> ssl.SSLContext:
    """TLS context for the broker, verifying certificate and hostname."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    if host.lower() in _EXPIRED_CERT_BROKERS:
        context.load_verify_locations(cadata=_DIGICERT_GLOBAL_ROOT_CA)
        context.verify_flags = ssl.VerifyFlags(context.verify_flags | _X509_V_FLAG_NO_CHECK_TIME)
    return context


def _workaround_is_outdated(host: str, cert: Mapping[str, Any] | None) -> bool:
    """Whether BYD has renewed a certificate we ignore the expiry of."""
    if host.lower() not in _EXPIRED_CERT_BROKERS or not cert or "notAfter" not in cert:
        return False
    return ssl.cert_time_to_seconds(cert["notAfter"]) > time.time()


class MqttBootstrap(BaseModel):
    """Broker/session data required to connect to BYD MQTT."""

    model_config = ConfigDict(frozen=True)

    user_id: str
    broker_host: str
    broker_port: int
    topic: str
    client_id: str
    username: str
    password: str


class MqttEvent(BaseModel):
    """Normalized decrypted MQTT event envelope."""

    model_config = ConfigDict(frozen=True)

    event: str
    vin: str | None
    topic: str
    payload: dict[str, Any]


def _parse_broker(raw_broker: str) -> tuple[str, int]:
    value = raw_broker.strip()
    if not value:
        raise ValueError("Broker value is empty")

    if "://" in value:
        value = value.split("://", 1)[1]
    if "/" in value:
        value = value.split("/", 1)[0]

    host, _, maybe_port = value.rpartition(":")
    if host and maybe_port.isdigit():
        return host, int(maybe_port)
    return value, 8883


def _build_client_id(config: BydConfig) -> str:
    imei_md5 = (config.device.imei_md5 or "").strip().upper()
    if imei_md5 and set(imei_md5) != {"0"}:
        return f"oversea_{imei_md5}"
    return f"oversea_{md5_hex(config.device.imei)}"


def _build_mqtt_password(session: Session, client_id: str, ts_seconds: int) -> str:
    ts_text = str(ts_seconds)
    base = f"{session.sign_token}{client_id}{session.user_id}{ts_text}"
    return f"{ts_text}{md5_hex(base)}"


async def _fetch_emq_broker(
    config: BydConfig,
    session: Session,
    transport: SecureTransport,
) -> str:
    endpoint = "/app/emqAuth/getEmqBrokerIp"
    inner = build_inner_base(config)
    decoded = await post_token_json(
        endpoint=endpoint,
        config=config,
        session=session,
        transport=transport,
        inner=inner,
    )
    if not isinstance(decoded, dict):
        raise BydError("Broker lookup response inner payload is not an object")

    broker = decoded.get("emqBorker") or decoded.get("emqBroker")
    if not isinstance(broker, str) or not broker.strip():
        raise BydError("Broker lookup response missing emqBorker/emqBroker")
    return broker.strip()


async def fetch_mqtt_bootstrap(
    config: BydConfig,
    session: Session,
    transport: SecureTransport,
) -> MqttBootstrap:
    """Build MQTT connection details from current authenticated session."""
    broker = await _fetch_emq_broker(config, session, transport)
    broker_host, broker_port = _parse_broker(broker)
    client_id = _build_client_id(config)
    now_seconds = int(time.time())
    return MqttBootstrap(
        user_id=session.user_id,
        broker_host=broker_host,
        broker_port=broker_port,
        topic=f"oversea/res/{session.user_id}",
        client_id=client_id,
        username=session.user_id,
        password=_build_mqtt_password(session, client_id, now_seconds),
    )


def decode_mqtt_payload(payload: bytes | bytearray, decrypt_key_hex: str) -> tuple[dict[str, Any], str]:
    """Decrypt and parse MQTT payload bytes into a JSON object.

    Returns
    -------
    tuple[dict, str]
        The parsed dict **and** the decrypted plaintext string.
    """
    raw_text = payload.decode("ascii", errors="replace")
    raw_text = "".join(raw_text.split())
    plain = aes_decrypt_utf8(raw_text, decrypt_key_hex)
    parsed = json.loads(plain)
    if not isinstance(parsed, dict):
        raise BydError("MQTT payload decrypted to non-object JSON")
    return parsed, plain


class MqttEventType(enum.StrEnum):
    """MQTT ``event`` envelope names emitted by the BYD broker."""

    FUNCTION_PROTOBUF = "FunctionProtoBuf"
    REMOTE_CONTROL = "remoteControl"
    REMOTE_CONTROL_ACK = "remoteControlAck"
    VEHICLE_EMPOWER = "vehicleEmpower"
    BLUETOOTH_INFO = "bluetoothInfo"
    REMOTE_CAMERA_IMAGE = "remoteCameraImage"
    GPS_INFO = "gpsInfo"
    INFO_CHANGE = "infoChange"
    VEHICLE_INFO = "vehicleInfo"
    PILE_STATUS_CHANGE = "pile_status_change"
    VEHICLE_STATUS_PUSH = "vehicleStatusPush"


class VehicleStatusPushDto(enum.StrEnum):
    """Nested domain section keys inside ``vehicleStatusPush`` payloads."""

    AIR_STATUS = "airStatusDto"
    CAN_21511 = "can21511Dto"
    CAN_22D02 = "can22D02Dto"
    CAN_26B = "can26BDto"
    CAN_2C0 = "can2C0Dto"
    CAN_33806 = "can33806Dto"
    CAN_347 = "can347Dto"
    CAN_3D903 = "can3D903Dto"
    CAN_3D907 = "can3D907Dto"
    CAN_429 = "can429Dto"
    CAN_48C = "can48CDto"
    CAN_4A502 = "can4A502Dto"
    CAN_4A505 = "can4A505Dto"
    CAN_4A507 = "can4A507Dto"
    CAN_4EB06 = "can4EB06Dto"
    CHARGE_STATUS = "chargeStatusDto"
    COMMON = "commonDto"
    DOOR_STATUS = "doorStatusDto"
    DRIVING_STATUS = "drivingStatusDto"
    SMART_CHARGE = "smartChargeDto"
    SMART_JOURNEY = "smartJourneyDto"
    TIRE_STATUS = "tireStatusDto"
    WINDOW_STATUS = "windowStatusDto"


#: Subset of ``VehicleStatusPushDto`` keys whose fields map onto
#: :class:`~pybyd.models.realtime.VehicleRealtimeData`.
REALTIME_STATUS_PUSH_DTOS: tuple[VehicleStatusPushDto, ...] = tuple(
    dto
    for dto in VehicleStatusPushDto
    if dto not in (VehicleStatusPushDto.SMART_CHARGE, VehicleStatusPushDto.SMART_JOURNEY)
)


def flatten_vehicle_status_push(
    payload: dict[str, Any],
    dtos: tuple[VehicleStatusPushDto, ...] = REALTIME_STATUS_PUSH_DTOS,
) -> dict[str, Any]:
    """Flatten nested ``vehicleStatusPush`` DTOs into a partial dict.

    Only the *dtos* sections are read, so a caller can build one model
    from just the DTOs that feed it. Returns an empty dict if none of
    them are present.
    """
    merged: dict[str, Any] = {}
    for dto_key in dtos:
        dto = payload.get(dto_key.value)
        if isinstance(dto, dict):
            for field_key, field_val in dto.items():
                if field_val is not None:
                    merged[field_key] = field_val
    if merged:
        for meta_key in ("time", "timestamp"):
            if meta_key in payload and payload[meta_key] is not None and meta_key not in merged:
                merged[meta_key] = payload[meta_key]
    return merged


class BydMqttRuntime:
    """Threaded paho-mqtt runtime that emits parsed events onto an asyncio loop."""

    def __init__(
        self,
        *,
        loop: asyncio.AbstractEventLoop,
        decrypt_key_hex: str,
        on_event: Callable[[MqttEvent], None],
        on_decrypt_error: Callable[[], None] | None = None,
        on_connack_refused: Callable[[int], None] | None = None,
        on_connected: Callable[[], None] | None = None,
        keepalive: int = 120,
        logger: logging.Logger | None = None,
    ) -> None:
        self._loop = loop
        self._decrypt_key_hex = decrypt_key_hex
        self._on_event = on_event
        self._on_decrypt_error = on_decrypt_error
        self._on_connack_refused = on_connack_refused
        self._on_connected = on_connected
        self._keepalive = keepalive
        self._logger = logger or logging.getLogger(__name__)
        self._client: mqtt.Client | None = None
        self._running = False
        self._topic: str | None = None
        # Count of consecutive refused CONNACKs (paho auto-reconnects reuse
        # the same stale credentials forever; this drives client recovery).
        self._consecutive_connack_refusals = 0
        # Set once a payload decrypts with the current key. After that a
        # decrypt failure is a payload for another session on the account
        # (eg another login polling), not a stale key (hass-byd-vehicle#195).
        self._key_confirmed = False
        self._cert_renewal_logged = False

    @property
    def is_running(self) -> bool:
        """Whether the MQTT runtime is actively running."""
        return self._running

    def update_decrypt_key(self, key_hex: str) -> None:
        """Update the AES decryption key (thread-safe string assignment)."""
        self._decrypt_key_hex = key_hex
        self._key_confirmed = False

    def _warn_if_cert_renewed(self, client: mqtt.Client, host: str) -> None:
        if self._cert_renewal_logged:
            return
        sock = client.socket()
        cert = sock.getpeercert() if isinstance(sock, ssl.SSLSocket) else None
        if _workaround_is_outdated(host, cert):
            self._cert_renewal_logged = True
            self._logger.warning(
                "BYD has renewed the certificate on %s, so pyBYD no longer needs to ignore its expiry. "
                "Please let us know at https://github.com/jkaberg/pyBYD/issues so we can update the code",
                host,
            )

    def start(self, bootstrap: MqttBootstrap) -> None:
        """Connect and subscribe with provided broker details."""
        self.stop()
        self._logger.debug(
            "MQTT runtime start requested host=%s port=%s topic=%s client_id=%s",
            bootstrap.broker_host,
            bootstrap.broker_port,
            bootstrap.topic,
            bootstrap.client_id,
        )

        client = mqtt.Client(
            callback_api_version=cast(Any, mqtt).CallbackAPIVersion.VERSION2,
            client_id=bootstrap.client_id,
            protocol=mqtt.MQTTv5,
        )
        client.enable_logger(self._logger)
        client.username_pw_set(bootstrap.username, bootstrap.password)
        client.tls_set_context(_build_tls_context(bootstrap.broker_host))

        self._topic = bootstrap.topic
        self._key_confirmed = False

        def on_connect(
            c: mqtt.Client,
            _userdata: Any,
            _flags: Any,
            reason_code: Any,
            _properties: Any,
        ) -> None:
            self._warn_if_cert_renewed(c, bootstrap.broker_host)
            if reason_code.value != 0:
                self._consecutive_connack_refusals += 1
                n = self._consecutive_connack_refusals
                self._logger.warning(
                    "MQTT connect failed reason=%s (consecutive refusals=%d)",
                    reason_code,
                    n,
                )
                if self._on_connack_refused is not None:
                    with contextlib.suppress(RuntimeError):
                        self._loop.call_soon_threadsafe(self._on_connack_refused, n)
                return
            self._consecutive_connack_refusals = 0
            self._logger.debug("MQTT connected reason=%s", reason_code)
            if self._topic:
                self._logger.debug("MQTT subscribe topic=%s", self._topic)
                c.subscribe(self._topic, qos=0)
            # Notify (on the asyncio loop) that the push channel is up —
            # fires on first connect and on every paho auto-reconnect.
            if self._on_connected is not None:
                self._loop.call_soon_threadsafe(self._on_connected)

        def on_message(_c: mqtt.Client, _userdata: Any, msg: mqtt.MQTTMessage) -> None:
            try:
                parsed, _plaintext = decode_mqtt_payload(msg.payload, self._decrypt_key_hex)
                self._key_confirmed = True

                event_name = str(parsed.get("event") or "")
                vin_value = parsed.get("vin")
                vin = vin_value if isinstance(vin_value, str) and vin_value else None
                self._logger.debug(
                    "MQTT decoded topic=%s event=%s vin=%s payload=%s",
                    msg.topic,
                    event_name,
                    vin,
                    redact_for_log(parsed),
                )
                event = MqttEvent(
                    event=event_name,
                    vin=vin,
                    topic=msg.topic,
                    payload=parsed,
                )
                self._loop.call_soon_threadsafe(self._on_event, event)
            except BydCryptoError:
                snippet = msg.payload[:64].hex() if msg.payload else "<empty>"
                if self._key_confirmed:
                    self._logger.debug(
                        "MQTT payload not for this session (%d bytes, head=%s), ignoring",
                        len(msg.payload),
                        snippet,
                    )
                    return
                self._logger.debug(
                    "MQTT decrypt failed (%d bytes, head=%s) — likely stale key, requesting re-auth",
                    len(msg.payload),
                    snippet,
                )
                if self._on_decrypt_error is not None:
                    with contextlib.suppress(RuntimeError):
                        self._loop.call_soon_threadsafe(self._on_decrypt_error)
            except Exception:
                snippet = msg.payload[:64].hex() if msg.payload else "<empty>"
                self._logger.warning(
                    "MQTT payload parse failed (%d bytes, head=%s)",
                    len(msg.payload),
                    snippet,
                    exc_info=True,
                )

        def on_disconnect(
            _client: mqtt.Client,
            _userdata: Any,
            _disconnect_flags: Any,
            reason_code: Any,
            _properties: Any,
        ) -> None:
            if self._running:
                self._logger.debug("MQTT disconnected reason=%s", reason_code)

        client.on_connect = on_connect
        client.on_message = on_message
        client.on_disconnect = on_disconnect

        client.connect(bootstrap.broker_host, bootstrap.broker_port, keepalive=self._keepalive)
        client.loop_start()

        self._client = client
        self._running = True
        self._logger.debug("MQTT network loop started")

    def stop(self) -> None:
        """Stop and disconnect current MQTT client if running."""
        client = self._client
        self._client = None
        self._running = False
        self._topic = None

        if client is None:
            return
        try:
            # Request a graceful DISCONNECT unconditionally — even a refused /
            # never-acked connection can hold a half-open socket.
            self._logger.debug("MQTT disconnect requested")
            client.disconnect()
        except Exception:  # noqa: BLE001
            pass
        finally:
            client.loop_stop()
            # paho's disconnect()/loop_stop() do NOT deterministically close
            # the TLS socket — it is otherwise only reclaimed at GC (__del__).
            # Under frequent restarts (re-auth on session expiry / token
            # invalidation, key-refresh) the leaked file descriptors accumulate
            # and can eventually exhaust the host's FD limit ([Errno 24]),
            # taking the process down. Force the TLS socket + the loop_start
            # self-pipe closed right now.
            with contextlib.suppress(Exception):
                client._reset_sockets()  # closes _sock (TLS) + socketpair
            with contextlib.suppress(Exception):
                sock = client.socket()
                if sock is not None:
                    sock.close()
            self._logger.debug("MQTT network loop stopped (sockets released)")
