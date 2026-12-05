"""Shared helpers for BYD API endpoint modules.

This module centralizes the most repeated patterns:
- building the common token-auth inner fields
- posting a token-enveloped request
- mapping common API error codes
- decrypting + JSON-decoding respondData
- declaring a guest account on the endpoints that reach the car

It is internal to pyBYD and may change at any time.
"""

from __future__ import annotations

import json
import logging
import secrets
import time
from typing import Any

from pybyd._api._envelope import build_token_outer_envelope
from pybyd._constants import SERVER_TIME_DIFF_CODES, SESSION_EXPIRED_CODES, TOKEN_REFRESH_CODES
from pybyd._crypto.aes import aes_decrypt_utf8
from pybyd._redact import redact_for_log
from pybyd._transport import Transport
from pybyd.config import BydConfig
from pybyd.exceptions import (
    BydApiError,
    BydDataUnavailableError,
    BydEndpointNotSupportedError,
    BydServerTimeError,
    BydServiceBusyError,
    BydSessionExpiredError,
    BydTokenRefreshError,
)
from pybyd.session import Session

_logger = logging.getLogger(__name__)

#: API error codes indicating the endpoint is not supported for this vehicle.
ENDPOINT_NOT_SUPPORTED_CODES: frozenset[str] = frozenset({"1001"})

#: Backend busy / soft rate-limit — recoverable, callers should back off.
SERVICE_BUSY_CODES: frozenset[str] = frozenset({"1008"})

#: Vehicle temporarily unreachable (deep sleep / offline) — retain last value.
VEHICLE_UNREACHABLE_CODES: frozenset[str] = frozenset({"6002"})

#: Outer ``userType`` sent by an account the car was shared with ("Family
#: and friends"). Owners send ``"0"`` to match the official app.
USER_TYPE_OWNER = "0"
USER_TYPE_GUEST = "1"

#: What the cloud answers to a vehicle request sent with the wrong
#: ``userType`` (BR cluster, 2026-11-12): a guest that does not declare
#: itself gets the catch-all 1001, an owner that claims to be a guest gets
#: 8003 ("Vehicle authorization invalid").
GUEST_NOT_DECLARED_CODE = "1001"
NOT_A_GUEST_CODE = "8003"


def build_inner_base(
    config: BydConfig,
    *,
    now_ms: int | None = None,
    vin: str | None = None,
    request_serial: str | None = None,
) -> dict[str, str]:
    """Build common inner payload fields used by most BYD endpoints."""
    if now_ms is None:
        now_ms = int(time.time() * 1000)

    inner: dict[str, str] = {
        "deviceType": config.device.device_type,
        "imeiMD5": config.device.imei_md5,
        "networkType": config.device.network_type,
        "random": secrets.token_hex(16).upper(),
        "timeStamp": str(now_ms),
        "version": config.app_inner_version,
    }
    if vin:
        inner["vin"] = str(vin)
    if request_serial:
        inner["requestSerial"] = str(request_serial)
    return inner


def _raise_for_code(
    *,
    endpoint: str,
    code: str,
    message: str,
    vin: str | None = None,
    not_supported_codes: frozenset[str] | None = None,
    extra_code_map: dict[frozenset[str], type[BydApiError]] | None = None,
) -> None:
    """Raise the appropriate exception for a non-zero API response code.

    Parameters
    ----------
    extra_code_map
        Optional mapping of ``frozenset[str]`` code sets to exception
        types.  Checked *before* the generic ``BydApiError`` fallback,
        but *after* session-expired and not-supported checks.
    """
    if code in TOKEN_REFRESH_CODES:
        raise BydTokenRefreshError(
            f"{endpoint} failed: code={code} message={message}",
            code=code,
            endpoint=endpoint,
        )
    if code in SERVER_TIME_DIFF_CODES:
        raise BydServerTimeError(
            f"{endpoint} failed: code={code} message={message}",
            code=code,
            endpoint=endpoint,
        )
    if code in SESSION_EXPIRED_CODES:
        raise BydSessionExpiredError(
            f"{endpoint} failed: code={code} message={message}",
            code=code,
            endpoint=endpoint,
        )
    if not_supported_codes is not None and code in not_supported_codes:
        suffix = f" for VIN {vin}" if vin else ""
        raise BydEndpointNotSupportedError(
            f"{endpoint} not supported{suffix} (code={code})",
            code=code,
            endpoint=endpoint,
        )
    if extra_code_map is not None:
        for codes, exc_type in extra_code_map.items():
            if code in codes:
                raise exc_type(
                    f"{endpoint} failed: code={code} message={message}",
                    code=code,
                    endpoint=endpoint,
                )
    # Default mappings applied to EVERY endpoint (after per-call overrides).
    if code in SERVICE_BUSY_CODES:
        raise BydServiceBusyError(
            f"{endpoint} failed: code={code} message={message}",
            code=code,
            endpoint=endpoint,
        )
    if code in VEHICLE_UNREACHABLE_CODES:
        raise BydDataUnavailableError(
            f"{endpoint} failed: code={code} message={message}",
            code=code,
            endpoint=endpoint,
        )
    raise BydApiError(
        f"{endpoint} failed: code={code} message={message}",
        code=code,
        endpoint=endpoint,
    )


def decode_respond_data(
    *,
    endpoint: str,
    response: dict[str, Any],
    content_key: str,
) -> Any:
    """Decrypt and JSON-decode the inner respondData payload."""
    respond_data = response.get("respondData")
    if not isinstance(respond_data, str) or not respond_data:
        return {}
    plaintext = aes_decrypt_utf8(respond_data, content_key)
    if not plaintext or not plaintext.strip():
        return {}
    try:
        decoded = json.loads(plaintext)
    except json.JSONDecodeError as exc:
        raise BydApiError(
            f"{endpoint} respondData is not JSON: {plaintext[:128]}",
            code="invalid_json",
            endpoint=endpoint,
        ) from exc

    _logger.debug("HTTP decoded endpoint=%s payload=%s", endpoint, redact_for_log(decoded))
    return decoded


async def post_token_json(
    *,
    endpoint: str,
    config: BydConfig,
    session: Session,
    transport: Transport,
    inner: dict[str, str],
    now_ms: int | None = None,
    vin: str | None = None,
    not_supported_codes: frozenset[str] | None = None,
    extra_code_map: dict[frozenset[str], type[BydApiError]] | None = None,
    user_type: str | None = None,
) -> Any:
    """Post a token-enveloped request and return decrypted JSON.

    This is a thin helper for endpoint modules; it intentionally returns `Any`
    since BYD endpoints may return objects or lists.
    """
    offset_ms = int(getattr(transport, "server_time_offset_ms", 0) or 0)
    if now_ms is None:
        now_ms = int(time.time() * 1000) + offset_ms
    if offset_ms and "timeStamp" in inner:
        inner = {**inner, "timeStamp": str(now_ms)}

    outer, content_key = build_token_outer_envelope(config, session, inner, now_ms, user_type=user_type)

    response = await transport.post_secure(endpoint, outer)
    code = str(response.get("code", ""))
    if code != "0":
        _raise_for_code(
            endpoint=endpoint,
            code=code,
            message=str(response.get("message", "")),
            vin=vin,
            not_supported_codes=not_supported_codes,
            extra_code_map=extra_code_map,
        )

    return decode_respond_data(endpoint=endpoint, response=response, content_key=content_key)


async def post_vehicle_json(
    *,
    endpoint: str,
    config: BydConfig,
    session: Session,
    transport: Transport,
    inner: dict[str, str],
    vin: str,
    now_ms: int | None = None,
    not_supported_codes: frozenset[str] | None = None,
    extra_code_map: dict[frozenset[str], type[BydApiError]] | None = None,
    owner_user_type: str | None = USER_TYPE_OWNER,
) -> Any:
    """Post a vehicle request with this account's signed outer ``userType``.

    Since 2026-11-12 the cloud refuses realtime, HVAC status, GPS and remote
    control to a guest account (a car shared through "Family and friends")
    that does not send a signed outer ``userType: "1"`` — with ``code=1001``,
    while login, the vehicle list and the charging endpoints keep working.
    Owners send ``"0"`` and get 8003 if they send ``"1"``. A guest gets
    8002 for sending ``"1"`` to ``/control/smartCharge/homePage``, so the
    role is declared per endpoint.

    ``session.guest_vins`` holds the first guess (from the vehicle list). The
    answer corrects it: on the one code that means "wrong userType" the
    request is sent once more the other way, and what worked is remembered.
    If the cloud refuses it both ways the first error is raised, so a
    genuinely unsupported endpoint still reads as ``1001`` — and is asked
    only once per poll for the rest of the session.

    ``owner_user_type`` is what an owner sends: ``"0"`` like the official app,
    or ``None`` to leave the field out where only the guest side is verified.
    """
    guest = session.guest_vins.get(vin, False)
    try:
        return await post_token_json(
            endpoint=endpoint,
            config=config,
            session=session,
            transport=transport,
            inner=inner,
            now_ms=now_ms,
            vin=vin,
            not_supported_codes=not_supported_codes,
            extra_code_map=extra_code_map,
            user_type=USER_TYPE_GUEST if guest else owner_user_type,
        )
    except BydSessionExpiredError:
        raise
    except BydApiError as first:
        wrong_user_type = NOT_A_GUEST_CODE if guest else GUEST_NOT_DECLARED_CODE
        if first.code != wrong_user_type or (vin, endpoint) in session.user_type_settled:
            raise
        # A request's random and timeStamp are single-use, and like the first
        # attempt the retry is signed on the server's clock.
        offset_ms = int(getattr(transport, "server_time_offset_ms", 0) or 0)
        retry_ms = int(time.time() * 1000) + offset_ms
        retry_inner = {**inner, "random": secrets.token_hex(16).upper(), "timeStamp": str(retry_ms)}
        try:
            decoded = await post_token_json(
                endpoint=endpoint,
                config=config,
                session=session,
                transport=transport,
                inner=retry_inner,
                now_ms=retry_ms,
                vin=vin,
                not_supported_codes=not_supported_codes,
                extra_code_map=extra_code_map,
                user_type=owner_user_type if guest else USER_TYPE_GUEST,
            )
        except BydSessionExpiredError:
            raise
        except BydApiError as second:
            refused_both_ways = NOT_A_GUEST_CODE if not guest else GUEST_NOT_DECLARED_CODE
            if second.code == refused_both_ways:
                # Not a userType problem after all: report what the cloud said
                # first, and do not ask twice again during this session.
                session.user_type_settled.add((vin, endpoint))
                raise first from None
            # Any other answer got past the userType check (car asleep, no
            # GPS fix, wrong PIN...): the guess is corrected and this is the
            # real answer.
            session.guest_vins[vin] = not guest
            raise
        session.guest_vins[vin] = not guest
        _logger.debug("userType corrected from response: endpoint=%s guest=%s", endpoint, not guest)
        return decoded
