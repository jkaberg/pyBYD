"""High-level async client for the BYD vehicle API."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import random
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeVar

import aiohttp

from pybyd._api import booking as _booking_api
from pybyd._api import charging as _charging_api
from pybyd._api import control as _control_api
from pybyd._api import energy as _energy_api
from pybyd._api import gps as _gps_api
from pybyd._api import hvac as _hvac_api
from pybyd._api import latest_config as _latest_config_api
from pybyd._api import maintenance as _maintenance_api
from pybyd._api import message_center as _message_center_api
from pybyd._api import ota as _ota_api
from pybyd._api import push_notifications as _push_api
from pybyd._api import realtime as _realtime_api
from pybyd._api import smart_charging as _smart_api
from pybyd._api import standby as _standby_api
from pybyd._api import vehicle as _vehicle_api
from pybyd._api import vehicle_settings as _settings_api
from pybyd._api.login import build_login_request, parse_login_response, refresh_session_token
from pybyd._constants import COMMAND_POLL_DELAYS_S, resolve_poll_delays
from pybyd._crypto.bangcle import BangcleCodec
from pybyd._crypto.hashing import md5_hex
from pybyd._mqtt import (
    BydMqttRuntime,
    MqttEvent,
    MqttEventType,
    VehicleStatusPushDto,
    fetch_mqtt_bootstrap,
    flatten_vehicle_status_push,
)
from pybyd._transport import SecureTransport
from pybyd.config import BydConfig
from pybyd.exceptions import (
    BydApiError,
    BydAuthenticationError,
    BydControlPasswordError,
    BydDataUnavailableError,
    BydEndpointNotSupportedError,
    BydError,
    BydRemoteControlError,
    BydServerTimeError,
    BydServiceBusyError,
    BydSessionExpiredError,
    BydTokenRefreshError,
)
from pybyd.models._base import BydBaseModel
from pybyd.models.booking import BookingList
from pybyd.models.charging import ChargingStatus
from pybyd.models.command_gating import GUEST_PERMISSION_GPS, evaluate_command_gate
from pybyd.models.control import (
    BatteryHeatParams,
    ChargeChangeResult,
    ClimateScheduleParams,
    ClimateStartParams,
    CommandAck,
    CommandAckDiagnostics,
    CommandAckEvent,
    CommandLifecycleEvent,
    CommandLifecycleStatus,
    ControlParams,
    RemoteCommand,
    RemoteControlResult,
    SeatClimateParams,
    VerifyControlPasswordResponse,
)
from pybyd.models.energy import EnergyConsumption
from pybyd.models.gps import GpsInfo
from pybyd.models.hvac import HvacStatus
from pybyd.models.latest_config import VehicleCapabilities, VehicleLatestConfig
from pybyd.models.maintenance import MaintenanceHistory
from pybyd.models.message_center import NotificationCategory, VehicleMsgItemInfo
from pybyd.models.ota import OtaUpgradeInfo
from pybyd.models.push_notification import PushNotificationState
from pybyd.models.realtime import VehicleRealtimeData
from pybyd.models.smart_charging import AcCurrentLimit, SmartChargingSchedule
from pybyd.models.standby import (
    COMMAND_CLIMATE,
    PLAN_TYPE_USER,
    StandbyPlan,
    StandbyPlanCommand,
    StandbyPlanList,
    StandbyPlanRunResult,
    StandbySchedule,
)
from pybyd.models.vehicle import EmpowerDetail, EnergyType, Vehicle
from pybyd.session import Session

if TYPE_CHECKING:
    from pybyd.car import BydCar

_logger = logging.getLogger(__name__)


T = TypeVar("T")
_M = TypeVar("_M", bound=BydBaseModel)

#: MQTT error codes that definitively indicate the requested data is
#: unavailable (e.g. no GPS satellite fix).  When received via MQTT with a
#: matching serial the HTTP-poll fallback is skipped entirely.
_MQTT_DATA_UNAVAILABLE_CODES: frozenset[str] = frozenset({"6051"})


@dataclass(slots=True)
class _MqttWaiter:
    """A pending MQTT wait registered by a client method.

    Matching rules: every non-None field must match the incoming event.
    Correlation is strict on VIN + ``requestSerial`` only.
    """

    vin: str
    future: asyncio.Future[dict[str, Any] | None]
    event_type: str | None = None
    serial: str | None = None
    created_at: float = field(default_factory=time.monotonic)


@dataclass(slots=True)
class _PendingCommand:
    """A pending remote command awaiting deterministic ACK match."""

    command: str
    created_at: float = field(default_factory=time.monotonic)


def _now_ms() -> int:
    """Current epoch timestamp in milliseconds."""
    return int(time.time() * 1000)


class BydClient:
    """Async client for the BYD vehicle API.

    Usage::

        async with BydClient(config) as client:
            await client.login()
            vehicles = await client.get_vehicles()
    """

    def __init__(
        self,
        config: BydConfig,
        *,
        session: aiohttp.ClientSession | None = None,
        on_vehicle_info: Callable[[str, VehicleRealtimeData], None] | None = None,
        on_mqtt_event: Callable[[str, str, dict[str, Any]], None] | None = None,
        on_command_ack: Callable[[CommandAckEvent], None] | None = None,
        on_command_lifecycle: Callable[[CommandLifecycleEvent], None] | None = None,
        on_mqtt_connect: Callable[[], None] | None = None,
        command_ack_ttl_seconds: float = 300.0,
    ) -> None:
        self._config = config
        self._external_session = session is not None
        self._http_session = session
        self._codec = BangcleCodec()
        self._transport: SecureTransport | None = None
        self._session: Session | None = None
        self._guest_vins: dict[str, bool] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._mqtt_runtime: BydMqttRuntime | None = None
        # Concurrent logins each started an MQTT runtime and the first was
        # orphaned, refused by the broker forever (#116).
        self._login_lock = asyncio.Lock()
        self._session_lock = asyncio.Lock()
        self._mqtt_waiters: list[_MqttWaiter] = []
        self._mqtt_reauth_at: float = 0.0
        # Decrypt-triggered re-logins since the last decryptable payload.
        self._mqtt_decrypt_reauths: int = 0
        # CONNACK-refusal recovery state (see _on_mqtt_connack_refused).
        self._mqtt_recovery_attempts: int = 0
        self._mqtt_recovery_last_at: float = 0.0
        # Rate-limit state for MEA 1008 dead-session probe / recovery.
        self._busy_probe_last_at: float | None = None
        self._busy_reauth_last_at: float | None = None
        self._on_vehicle_info = on_vehicle_info
        self._on_mqtt_event_cb = on_mqtt_event
        self._on_command_ack_cb = on_command_ack
        self._on_command_lifecycle_cb = on_command_lifecycle
        self._on_mqtt_connect_cb = on_mqtt_connect
        self._command_ack_ttl_seconds = command_ack_ttl_seconds if command_ack_ttl_seconds > 0 else 300.0
        self._pending_commands: dict[tuple[str, str], _PendingCommand] = {}
        self._pending_matched_count = 0
        self._pending_expired_count = 0
        self._pending_uncorrelated_count = 0
        # Serials from _trigger_and_poll (data polls like GPS/realtime).
        # Used to distinguish data-poll MQTT acks from remote-control command acks.
        self._data_poll_serials: set[str] = set()
        # Per-VIN BydCar instances for domain-level state management.
        self._cars: dict[str, BydCar] = {}
        # Per-VIN normalized capability availability.
        self._vehicle_capabilities: dict[str, VehicleCapabilities] = {}
        # Per-VIN Vehicle metadata cache. Populated as a side effect of
        # get_vehicles(). Used to resolve per-vehicle attributes like
        # energyType without an extra round trip on every realtime call.
        self._vehicle_metadata_by_vin: dict[str, Vehicle] = {}
        # Whether remote commands are enabled (set by verify_command_access).
        self._commands_enabled: bool = False

    # ------------------------------------------------------------------
    # Context manager lifecycle
    # ------------------------------------------------------------------

    async def __aenter__(self) -> BydClient:
        await self.async_start()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.async_close()

    async def async_start(self) -> None:
        """Initialise the client transport and codec.

        Called automatically by ``async with BydClient(...)``, but can
        also be invoked directly when the lifecycle is managed manually.
        """
        self._loop = asyncio.get_running_loop()
        if self._http_session is None:
            self._http_session = aiohttp.ClientSession(
                cookie_jar=aiohttp.CookieJar(unsafe=True),
            )
        self._transport = SecureTransport(
            self._config,
            self._codec,
            self._http_session,
            logger=_logger,
        )
        await self._codec.async_load_tables()

    async def async_close(self) -> None:
        """Tear down the client transport and MQTT connection.

        Called automatically by ``async with BydClient(...)``, but can
        also be invoked directly when the lifecycle is managed manually.
        """
        # Close all managed BydCar instances
        for car in self._cars.values():
            car.close()
        self._cars.clear()
        self._vehicle_capabilities.clear()
        self._stop_mqtt()
        if not self._external_session and self._http_session is not None:
            await self._http_session.close()
            self._http_session = None
        self._transport = None
        self._loop = None

    # ------------------------------------------------------------------
    # Authentication
    # ------------------------------------------------------------------

    async def login(self) -> None:
        """Authenticate against the BYD API and obtain session tokens."""
        async with self._login_lock:
            await self._login_locked()

    async def _login_locked(self) -> None:
        transport = self._require_transport()
        for attempt in range(2):
            offset_ms = int(getattr(transport, "server_time_offset_ms", 0) or 0)
            outer = build_login_request(self._config, _now_ms() + offset_ms)
            response = await transport.post_secure("/app/account/login", outer)
            try:
                token = parse_login_response(response, self._config.password)
                break
            except BydServerTimeError:
                if attempt == 1:
                    raise

        ttl = self._config.session_ttl if self._config.session_ttl > 0 else float("inf")
        self._session = Session(
            user_id=token.user_id,
            sign_token=token.sign_token,
            encry_token=token.encry_token,
            refresh_token=token.refresh_token,
            ttl=ttl,
        )
        # What we know about each car's userType outlives the login.
        self._session.guest_vins.update(self._guest_vins)
        self._guest_vins = self._session.guest_vins
        # Update the running MQTT runtime's key immediately so any
        # in-flight messages benefit from the new key, then restart
        # the connection with fresh credentials.
        if self._mqtt_runtime is not None:
            self._mqtt_runtime.update_decrypt_key(self._session.content_key())
        self._stop_mqtt()
        await self._ensure_mqtt_started()

    async def ensure_session(self) -> Session:
        """Return an active session, re-authenticating if expired."""
        if self._session is not None and not self._session.is_expired:
            return self._session
        async with self._session_lock:
            # another caller may have logged in while we waited
            if self._session is None or self._session.is_expired:
                await self.login()
        assert self._session is not None  # noqa: S101
        return self._session

    def invalidate_session(self) -> None:
        """Force session invalidation (next call will re-authenticate).

        Note: ``_commands_enabled`` is intentionally preserved across
        re-authentication because the control PIN itself does not change.
        To reset command access, create a new :class:`BydClient` instance.
        """
        self._session = None

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _require_transport(self) -> SecureTransport:
        if self._transport is None:
            raise BydError("Client not initialized. Use 'async with BydClient(...) as client:'")
        return self._transport

    def _resolve_command_pwd(self, command_pwd: str | None) -> str:
        """Normalize control password (uppercase MD5 hex of PIN)."""
        if command_pwd is not None:
            stripped = command_pwd.strip()
            if len(stripped) == 32 and all(ch in "0123456789abcdefABCDEF" for ch in stripped):
                return stripped.upper()
            return md5_hex(stripped)
        if self._config.control_pin:
            return md5_hex(self._config.control_pin)
        return ""

    def _require_command_pwd(self, command_pwd: str | None) -> str:
        """Resolve and return the control PIN hash, or raise.

        Raises :class:`BydControlPasswordError` if no PIN is available
        *or* if command access has not been verified via
        :meth:`verify_command_access`.
        """
        if not self._commands_enabled:
            raise BydControlPasswordError(
                "Command access not available. "
                "Call verify_command_access() during setup, "
                "or check that the control PIN is correct.",
                code="commands_disabled",
                endpoint="",
            )
        resolved = self._resolve_command_pwd(command_pwd)
        if not resolved:
            raise BydControlPasswordError(
                "No control PIN configured. Set config.control_pin or pass command_pwd.",
                code="no_pin",
                endpoint="",
            )
        return resolved

    def _emit_command_lifecycle(
        self,
        *,
        status: CommandLifecycleStatus,
        vin: str,
        request_serial: str | None,
        command: str | None,
        ack: CommandAckEvent | None = None,
        reason: str | None = None,
    ) -> None:
        """Emit a lifecycle event to the optional callback."""
        cb = self._on_command_lifecycle_cb
        if cb is None:
            return
        try:
            event = CommandLifecycleEvent.model_validate(
                {
                    "status": status,
                    "vin": vin,
                    "requestSerial": request_serial,
                    "command": command,
                    "timestamp": _now_ms(),
                    "ack": ack,
                    "reason": reason,
                }
            )
            loop = self._loop

            def _invoke() -> None:
                try:
                    cb(event)
                except Exception:
                    _logger.debug("on_command_lifecycle callback failed", exc_info=True)

            if loop is not None and loop.is_running():
                loop.call_soon(_invoke)
            else:
                _invoke()
        except Exception:
            _logger.debug("on_command_lifecycle callback failed", exc_info=True)

    def _expire_pending_commands(self) -> int:
        """Expire stale pending command entries and emit lifecycle events."""
        now = time.monotonic()
        expired_keys = [
            key
            for key, pending in self._pending_commands.items()
            if (now - pending.created_at) >= self._command_ack_ttl_seconds
        ]

        for vin, serial in expired_keys:
            pending = self._pending_commands.pop((vin, serial), None)
            if pending is None:
                continue
            self._pending_expired_count += 1
            self._emit_command_lifecycle(
                status=CommandLifecycleStatus.EXPIRED,
                vin=vin,
                request_serial=serial,
                command=pending.command,
                reason="pending_ttl_exceeded",
            )

        return len(expired_keys)

    def _register_pending_command(self, vin: str, request_serial: str, command: str) -> None:
        """Register a pending command keyed by (vin, request_serial)."""
        self._expire_pending_commands()
        self._pending_commands[(vin, request_serial)] = _PendingCommand(command=command)
        self._emit_command_lifecycle(
            status=CommandLifecycleStatus.REGISTERED,
            vin=vin,
            request_serial=request_serial,
            command=command,
        )

    def get_command_ack_diagnostics(self) -> CommandAckDiagnostics:
        """Return a snapshot of command ACK correlation diagnostics."""
        self._expire_pending_commands()
        pending_by_vin: dict[str, int] = {}
        for vin, _serial in self._pending_commands:
            pending_by_vin[vin] = pending_by_vin.get(vin, 0) + 1

        return CommandAckDiagnostics.model_validate(
            {
                "pending": len(self._pending_commands),
                "matched": self._pending_matched_count,
                "expired": self._pending_expired_count,
                "uncorrelated": self._pending_uncorrelated_count,
                "pending_by_vin": pending_by_vin,
            }
        )

    # MEA single-session enforcement (issue #104): vehicle endpoints answer
    # code=1008 for invalidated sessions while account endpoints still report
    # session expiry. On read-only vehicle calls, probe getAllListByUserId to
    # distinguish a dead session from genuine backend busyness, rate-limited so
    # busy bursts don't spam probes and an active phone-app session doesn't
    # trigger a login ping-pong loop.
    _BUSY_PROBE_COOLDOWN_S: float = 60.0
    _BUSY_REAUTH_COOLDOWN_S: float = 600.0

    async def _refresh_or_relogin(self) -> None:
        """Refresh tokens via ``/app/token/refresh`` when available, else re-login."""
        session = self._session
        transport = self._transport
        if session is not None and transport is not None and session.refresh_token:
            try:
                refreshed = await refresh_session_token(self._config, session, transport)
                self._session = session.with_refreshed_tokens(
                    sign_token=refreshed.sign_token,
                    encry_token=refreshed.encry_token,
                    refresh_token=refreshed.refresh_token,
                )
                if self._mqtt_runtime is not None:
                    self._mqtt_runtime.update_decrypt_key(self._session.content_key())
                return
            except BydError:
                _logger.debug("Token refresh failed; falling back to full re-login", exc_info=True)
        self.invalidate_session()
        await self.ensure_session()

    async def _recover_busy_session(self, exc: BydServiceBusyError) -> bool:
        """Probe whether a ``1008`` busy error actually indicates an invalidated session.

        Returns ``True`` when the lightweight account probe confirms the
        session is expired/refreshable and recovery succeeded so the caller can
        retry once; returns ``False`` in all other cases so the original
        :class:`BydServiceBusyError` is surfaced unchanged.
        """
        if exc.code != "1008":
            return False

        session = self._session
        transport = self._transport
        if session is None or transport is None:
            return False

        now = time.monotonic()
        if self._busy_reauth_last_at is not None and now - self._busy_reauth_last_at < self._BUSY_REAUTH_COOLDOWN_S:
            _logger.debug(
                "Skipping 1008 session probe for %s (re-auth cooldown active)",
                exc.endpoint,
            )
            return False
        if self._busy_probe_last_at is not None and now - self._busy_probe_last_at < self._BUSY_PROBE_COOLDOWN_S:
            _logger.debug(
                "Skipping 1008 session probe for %s (probe cooldown active)",
                exc.endpoint,
            )
            return False

        self._busy_probe_last_at = now
        try:
            await _vehicle_api.fetch_vehicle_list(self._config, session, transport)
        except BydTokenRefreshError as probe_exc:
            if self._session is not session and self._session is not None and not self._session.is_expired:
                _logger.debug("Session refreshed concurrently during 1008 probe; retrying %s", exc.endpoint)
                return True
            self._busy_reauth_last_at = time.monotonic()
            _logger.info(
                "1008 on %s reflects refreshable session (probe code=%s); refreshing session",
                exc.endpoint,
                probe_exc.code,
            )
            try:
                await self._refresh_or_relogin()
            except Exception:
                _logger.debug("Session refresh after 1008 probe failed", exc_info=True)
                return False
            return True
        except BydSessionExpiredError as probe_exc:
            if self._session is not session and self._session is not None and not self._session.is_expired:
                _logger.debug("Session re-authenticated concurrently during 1008 probe; retrying %s", exc.endpoint)
                return True
            self._busy_reauth_last_at = time.monotonic()
            _logger.info(
                "1008 on %s reflects invalidated session (probe code=%s); re-authenticating",
                exc.endpoint,
                probe_exc.code,
            )
            try:
                self.invalidate_session()
                await self.ensure_session()
            except Exception:
                _logger.debug("Re-authentication after 1008 probe failed", exc_info=True)
                return False
            return True
        except Exception as probe_exc:
            _logger.debug(
                "1008 session probe for %s failed (%s); keeping original BydServiceBusyError",
                exc.endpoint,
                type(probe_exc).__name__,
                exc_info=True,
            )
            return False

        _logger.debug(
            "1008 session probe for %s succeeded — session is valid; keeping original BydServiceBusyError",
            exc.endpoint,
        )
        return False

    async def _call_with_reauth(
        self,
        fn: Callable[[], Awaitable[T]],
        *,
        probe_busy_session: bool = False,
        retry_if: Callable[[], bool] | None = None,
    ) -> T:
        """Run an API call, retrying once on session expiry, token refresh, or clock drift.

        ``retry_if`` lets callers veto every retry path: commands with physical
        side effects pass a predicate that returns ``False`` once their
        trigger has been dispatched, so a session expiry, token refresh or
        clock-drift error mid-poll cannot re-send the command.

        When *probe_busy_session* is ``True`` (read-only vehicle endpoints only),
        a ``BydServiceBusyError`` (code ``1008``) triggers a rate-limited probe
        against ``/app/account/getAllListByUserId`` to distinguish genuine cloud
        busyness from an invalidated session.
        """
        try:
            return await fn()
        except BydTokenRefreshError:
            if retry_if is not None and not retry_if():
                raise
            await self._refresh_or_relogin()
            return await fn()
        except BydServerTimeError:
            if retry_if is not None and not retry_if():
                raise
            # SecureTransport updates server_time_offset_ms from the HTTP Date header.
            return await fn()
        except BydSessionExpiredError:
            if retry_if is not None and not retry_if():
                raise
            self.invalidate_session()
            await self.ensure_session()
            return await fn()
        except BydServiceBusyError as exc:
            if probe_busy_session and await self._recover_busy_session(exc):
                return await fn()
            raise

    async def _authed_call(
        self,
        fn: Callable[..., Awaitable[T]],
        *args: Any,
        probe_busy_session: bool = False,
        **kwargs: Any,
    ) -> T:
        """Run *fn(config, session, transport, \\*args, \\*\\*kwargs)* with auto re-auth.

        Most simple endpoints follow an identical pattern: acquire session
        and transport, call an API function, retry on session expiry.
        This helper eliminates the per-method inner closure boilerplate.
        """

        async def _call() -> T:
            session = await self.ensure_session()
            transport = self._require_transport()
            return await fn(self._config, session, transport, *args, **kwargs)

        return await self._call_with_reauth(_call, probe_busy_session=probe_busy_session)

    # ------------------------------------------------------------------
    # MQTT
    # ------------------------------------------------------------------

    async def _ensure_mqtt_started(self) -> None:
        """Best-effort MQTT startup (failures must not break REST flow)."""
        if not self._config.mqtt_enabled:
            return
        if self._mqtt_runtime is not None and self._mqtt_runtime.is_running:
            return
        session = self._session
        transport = self._transport
        loop = self._loop or asyncio.get_running_loop()
        if session is None or transport is None:
            return
        try:
            bootstrap = await fetch_mqtt_bootstrap(self._config, session, transport)
            runtime = BydMqttRuntime(
                loop=loop,
                decrypt_key_hex=session.content_key(),
                on_event=self._on_mqtt_event,
                on_decrypt_error=lambda: self._from_tracked(runtime, self._schedule_mqtt_reauth),
                on_connack_refused=lambda n: self._from_tracked(runtime, self._on_mqtt_connack_refused, n),
                on_connected=lambda: self._from_tracked(runtime, self._on_mqtt_connected),
                keepalive=self._config.mqtt_keepalive,
                logger=_logger,
            )
            # runtime.start() performs blocking I/O (TLS handshake,
            # TCP connect) so run it in an executor to avoid blocking
            # the asyncio event loop.
            await loop.run_in_executor(None, runtime.start, bootstrap)
            if self._mqtt_runtime is not None:
                # never drop a tracked runtime without stopping it
                await loop.run_in_executor(None, runtime.stop)
                return
            self._mqtt_runtime = runtime
        except Exception:
            _logger.debug("MQTT startup failed", exc_info=True)

    def _from_tracked(self, runtime: BydMqttRuntime, callback: Callable[..., None], *args: Any) -> None:
        """Run an MQTT callback unless it comes from a runtime we no longer track.

        Before ``start()`` returns nothing is tracked yet, so its callbacks
        pass. A runtime replaced by another is stopped instead, so its
        refusals cannot drive re-logins (#116).
        """
        current = self._mqtt_runtime
        if current is not None and current is not runtime:
            _logger.info("MQTT callback from an untracked runtime, stopping it")
            (self._loop or asyncio.get_running_loop()).run_in_executor(None, runtime.stop)
            return
        callback(*args)

    def _stop_mqtt(self) -> None:
        runtime = self._mqtt_runtime
        self._mqtt_runtime = None
        if runtime is not None:
            runtime.stop()
        # End pending MQTT waits as if they timed out, so callers don't hang
        # and fall back to HTTP polling. Cancelling the futures instead would
        # raise CancelledError out of a read in progress whenever MQTT
        # restarts under it (a decrypt-failure re-login, for one).
        for w in self._mqtt_waiters:
            if not w.future.done():
                w.future.set_result(None)
        self._mqtt_waiters.clear()

    _MQTT_REAUTH_COOLDOWN_S: float = 60.0
    # A fresh login derives a fresh key, so if payloads still don't decrypt
    # after this many re-logins they're encrypted for another session on the
    # account and logging in again only churns the session (hass-byd-vehicle#195).
    _MQTT_DECRYPT_REAUTH_MAX: int = 1

    # CONNACK-refusal recovery: when the broker refuses our CONNECT (e.g. the
    # shared account's MQTT session was taken over by another login), paho
    # retries the same stale credentials forever. After this many consecutive
    # refusals, force a re-login to re-derive the session + MQTT password.
    _MQTT_CONNACK_REFUSAL_THRESHOLD: int = 3
    _MQTT_RECOVERY_BACKOFF_BASE_S: float = 30.0
    _MQTT_RECOVERY_BACKOFF_MAX_S: float = 1800.0
    _MQTT_RECOVERY_BACKOFF_FACTOR: float = 2.0
    _MQTT_RECOVERY_MAX_ATTEMPTS: int = 6

    def _schedule_mqtt_reauth(self) -> None:
        """Schedule a background re-authentication after MQTT decrypt failure.

        Runs on the asyncio event loop (dispatched via ``call_soon_threadsafe``
        from the paho thread).  Rate-limited to at most once per
        ``_MQTT_REAUTH_COOLDOWN_S`` seconds, and to ``_MQTT_DECRYPT_REAUTH_MAX``
        re-logins until a payload decrypts again, to prevent loops.
        """
        now = time.monotonic()
        if now - self._mqtt_reauth_at < self._MQTT_REAUTH_COOLDOWN_S:
            return
        if self._mqtt_decrypt_reauths >= self._MQTT_DECRYPT_REAUTH_MAX:
            if self._mqtt_decrypt_reauths == self._MQTT_DECRYPT_REAUTH_MAX:
                _logger.info(
                    "MQTT decrypt still failing after re-authentication — payloads are likely "
                    "for another session on this account, not re-authenticating again"
                )
                self._mqtt_decrypt_reauths += 1
            return
        self._mqtt_reauth_at = now
        self._mqtt_decrypt_reauths += 1
        _logger.info("MQTT decrypt failed — scheduling re-authentication")
        asyncio.ensure_future(self._mqtt_reauth())  # noqa: RUF006

    async def _mqtt_reauth(self) -> None:
        """Background re-authentication to recover from MQTT key mismatch."""
        try:
            await self.login()
            _logger.info("MQTT re-auth succeeded — MQTT restarted with new key")
        except Exception:
            _logger.debug("MQTT re-auth recovery failed", exc_info=True)

    def _on_mqtt_connected(self) -> None:
        """Handle a genuine successful CONNACK.

        Resets the CONNACK-refusal recovery counters — only a successful
        connect proves the (possibly re-derived) credentials were accepted,
        so this is the only place they reset; a re-login that is immediately
        refused again still counts toward the ceiling and won't loop fast.
        Then forwards to the caller-supplied cloud-online callback.
        """
        if self._mqtt_recovery_attempts:
            _logger.info("MQTT connected — recovery state reset")
        self._mqtt_recovery_attempts = 0
        self._mqtt_recovery_last_at = 0.0
        if self._on_mqtt_connect_cb is not None:
            self._on_mqtt_connect_cb()

    def _on_mqtt_connack_refused(self, consecutive: int) -> None:
        """Drive recovery when the broker refuses our MQTT CONNECT.

        Runs on the asyncio loop (dispatched from the paho thread). After
        ``_MQTT_CONNACK_REFUSAL_THRESHOLD`` consecutive refusals, force a
        re-login (re-derives session + getEmqBrokerIp + fresh MQTT password)
        to reclaim a session another login on the shared account may have
        taken. Exponential backoff + jitter avoid a login storm / lock-step
        ping-pong with a second client; a max-attempts ceiling stops the
        push channel entirely so paho cannot hammer the broker forever.
        """
        if consecutive < self._MQTT_CONNACK_REFUSAL_THRESHOLD:
            return
        if self._mqtt_recovery_attempts >= self._MQTT_RECOVERY_MAX_ATTEMPTS:
            _logger.warning(
                "MQTT recovery ceiling reached (%d attempts) — stopping push channel until the next login()",
                self._mqtt_recovery_attempts,
            )
            self._stop_mqtt()
            return
        now = time.monotonic()
        delay = min(
            self._MQTT_RECOVERY_BACKOFF_BASE_S * (self._MQTT_RECOVERY_BACKOFF_FACTOR**self._mqtt_recovery_attempts),
            self._MQTT_RECOVERY_BACKOFF_MAX_S,
        )
        delay *= random.uniform(0.8, 1.2)  # jitter: break lock-step ping-pong
        # 0.0 means no attempt yet; monotonic() can be below the delay
        # shortly after boot, which would read as inside the window
        if self._mqtt_recovery_last_at and now - self._mqtt_recovery_last_at < delay:
            return  # still inside the backoff window
        self._mqtt_recovery_last_at = now
        self._mqtt_recovery_attempts += 1
        _logger.info(
            "MQTT CONNACK refused x%d — scheduling re-login (attempt %d/%d)",
            consecutive,
            self._mqtt_recovery_attempts,
            self._MQTT_RECOVERY_MAX_ATTEMPTS,
        )
        asyncio.ensure_future(self._mqtt_recover_via_login())  # noqa: RUF006

    async def _mqtt_recover_via_login(self) -> None:
        """Stop the stale MQTT runtime and re-login to reclaim the session."""
        try:
            self._stop_mqtt()  # stop paho resending the stale CONNECT first
            await self.login()  # re-derives session + broker + restarts MQTT
            _logger.info("MQTT recovery: re-login done, push channel restarted")
        except Exception:
            _logger.warning("MQTT recovery re-login failed", exc_info=True)

    def _on_mqtt_event(self, event: MqttEvent) -> None:
        """Handle a decrypted MQTT event (called from the MQTT thread via call_soon_threadsafe)."""
        self._mqtt_decrypt_reauths = 0
        # BYD wraps payloads in data.respondData
        data = event.payload.get("data")
        respond_data_raw = data.get("respondData") if isinstance(data, dict) else event.payload

        if not isinstance(respond_data_raw, dict):
            # Error payloads (e.g. code 6051 "no GPS") carry no respondData.
            # Fall back to the data envelope so MQTT waiters still get resolved.
            if isinstance(data, dict) and "code" in data:
                respond_data_raw = data
            else:
                return

        # Normalise to a standalone dict (avoid mutating the original payload)
        respond_data: dict[str, Any] = dict(respond_data_raw)

        # Derive strict requestSerial used by _mqtt_wait from data.uuid.
        serial: str | None = None
        if isinstance(data, dict):
            uuid_value = data.get("uuid")
            if isinstance(uuid_value, str) and uuid_value:
                serial = uuid_value

        if serial:
            respond_data.setdefault("requestSerial", serial)

        # --- 1) Generic callback — fire for every MQTT event (debug / logging) ---
        if self._on_mqtt_event_cb is not None and event.vin:
            try:
                self._on_mqtt_event_cb(event.event, event.vin, respond_data)
            except Exception:
                _logger.debug("on_mqtt_event callback failed", exc_info=True)

        # --- 2) vehicleInfo callback for on_vehicle_info + BydCar routing ---
        if event.event in (MqttEventType.VEHICLE_INFO, MqttEventType.VEHICLE_STATUS_PUSH) and event.vin:
            cached_vehicle = self._vehicle_metadata_by_vin.get(event.vin)
            energy_type = (
                cached_vehicle.energy_type
                if cached_vehicle is not None and cached_vehicle.energy_type is not EnergyType.UNKNOWN
                else EnergyType.EV
            )
            if event.event == MqttEventType.VEHICLE_INFO:
                realtime_parsed: VehicleRealtimeData | None = None
                try:
                    realtime_parsed = VehicleRealtimeData.model_validate(
                        respond_data,
                        context={"energy_type": energy_type},
                    )
                except Exception:
                    _logger.debug("Failed to parse MQTT vehicleInfo", exc_info=True)

                if realtime_parsed is not None:
                    if self._on_vehicle_info is not None:
                        try:
                            self._on_vehicle_info(event.vin, realtime_parsed)
                        except Exception:
                            _logger.debug("on_vehicle_info callback failed", exc_info=True)

                    car = self._cars.get(event.vin)
                    if car is not None:
                        car.handle_mqtt_realtime(realtime_parsed)
            else:
                push_payload = respond_data
                flat_push = flatten_vehicle_status_push(push_payload)
                if not flat_push and isinstance(data, dict):
                    push_payload = data
                    flat_push = flatten_vehicle_status_push(push_payload)
                if flat_push:
                    # HVAC and charging only read their own DTO, so a door
                    # push does not touch them or leak keys into their raw.
                    air_push = flatten_vehicle_status_push(push_payload, (VehicleStatusPushDto.AIR_STATUS,))
                    charge_push = flatten_vehicle_status_push(push_payload, (VehicleStatusPushDto.CHARGE_STATUS,))
                    try:
                        partial_rt = VehicleRealtimeData.model_validate(
                            flat_push,
                            context={"energy_type": energy_type},
                        )
                        partial_hvac = HvacStatus.model_validate(air_push) if air_push else None
                        partial_charging = ChargingStatus.model_validate(charge_push) if charge_push else None
                    except Exception:
                        _logger.debug("Failed to parse MQTT vehicleStatusPush", exc_info=True)
                    else:
                        car = self._cars.get(event.vin)
                        if car is not None:
                            car.handle_mqtt_status_push(
                                partial_rt,
                                hvac=partial_hvac,
                                charging=partial_charging,
                            )
                else:
                    _logger.debug(
                        "MQTT vehicleStatusPush had no recognised DTOs (keys=%s)",
                        sorted(respond_data.keys()),
                    )

        # --- 2b) smartCharge callback — route to BydCar ---
        if event.event == "smartCharge" and event.vin:
            charging_parsed: ChargingStatus | None = None
            try:
                charging_parsed = ChargingStatus.model_validate(respond_data)
            except Exception:
                _logger.debug("Failed to parse MQTT smartCharge", exc_info=True)

            if charging_parsed is not None:
                car = self._cars.get(event.vin)
                if car is not None:
                    car.handle_mqtt_charging(charging_parsed)

        # --- 2c) energyConsumption callback — route to BydCar ---
        if event.event == "energyConsumption" and event.vin:
            energy_parsed: EnergyConsumption | None = None
            try:
                energy_parsed = EnergyConsumption.model_validate(respond_data)
            except Exception:
                _logger.debug("Failed to parse MQTT energyConsumption", exc_info=True)

            if energy_parsed is not None:
                car = self._cars.get(event.vin)
                if car is not None:
                    car.handle_mqtt_energy(energy_parsed)

        # --- 3) Dispatch to generic MQTT waiters ---
        serial_value = respond_data.get("requestSerial")
        serial = serial_value if isinstance(serial_value, str) and serial_value else None

        matched: list[_MqttWaiter] = []
        remaining: list[_MqttWaiter] = []
        for w in self._mqtt_waiters:
            if w.future.done():
                remaining.append(w)
                continue

            if w.vin != event.vin:
                remaining.append(w)
                continue

            if w.event_type is not None and w.event_type != event.event:
                remaining.append(w)
                continue

            if w.serial is None or w.serial == serial:
                matched.append(w)
                continue

            remaining.append(w)
        self._mqtt_waiters = remaining
        for w in matched:
            if not w.future.done():
                w.future.set_result(respond_data)

        # --- 4) Command ack callback — only for genuine remote-control acks ---
        # Fire on_command_ack when this is a remoteControl event whose serial
        # does NOT belong to an in-flight data poll (GPS, realtime).  This
        # lets the integration distinguish actual command acks from data-poll
        # MQTT responses that happen to arrive as "remoteControl" events.
        if event.vin and event.event == MqttEventType.REMOTE_CONTROL_ACK:
            _logger.debug(
                "MQTT remoteControlAck received serial=%s res=%s ackStatus=%s",
                serial,
                respond_data.get("res"),
                respond_data.get("ackStatus"),
            )

        if (
            event.vin
            and event.event == MqttEventType.REMOTE_CONTROL
            and (serial is None or serial not in self._data_poll_serials)
        ):
            try:
                raw_uuid: str | None = None
                if isinstance(data, dict):
                    uuid_candidate = data.get("uuid")
                    if isinstance(uuid_candidate, str) and uuid_candidate:
                        raw_uuid = uuid_candidate

                ack_timestamp: int | None = None
                for key in ("time", "timestamp"):
                    value = respond_data.get(key)
                    if value is not None:
                        try:
                            ack_timestamp = int(value)
                        except (TypeError, ValueError):
                            ack_timestamp = None
                        break

                ack_result: str | None = None
                for key in ("result", "message", "msg"):
                    value = respond_data.get(key)
                    if value is not None:
                        ack_result = value if isinstance(value, str) else str(value)
                        break

                ack_success = RemoteControlResult.model_validate(respond_data).success
                ack_event = CommandAckEvent.model_validate(
                    {
                        "vin": event.vin,
                        "requestSerial": serial,
                        "raw_uuid": raw_uuid,
                        "result": ack_result,
                        "success": ack_success,
                        "timestamp": ack_timestamp,
                        "raw": dict(event.payload),
                    }
                )

                self._expire_pending_commands()

                if serial is None:
                    self._pending_uncorrelated_count += 1
                    self._emit_command_lifecycle(
                        status=CommandLifecycleStatus.UNCORRELATED,
                        vin=event.vin,
                        request_serial=None,
                        command=None,
                        ack=ack_event,
                        reason="missing_request_serial",
                    )
                else:
                    pending = self._pending_commands.pop((event.vin, serial), None)
                    if pending is None:
                        self._pending_uncorrelated_count += 1
                        self._emit_command_lifecycle(
                            status=CommandLifecycleStatus.UNCORRELATED,
                            vin=event.vin,
                            request_serial=serial,
                            command=None,
                            ack=ack_event,
                            reason="pending_not_found",
                        )
                    else:
                        self._pending_matched_count += 1
                        self._emit_command_lifecycle(
                            status=CommandLifecycleStatus.MATCHED,
                            vin=event.vin,
                            request_serial=serial,
                            command=pending.command,
                            ack=ack_event,
                        )

                if self._on_command_ack_cb is not None:
                    loop = self._loop
                    cb = self._on_command_ack_cb

                    def _invoke_ack() -> None:
                        try:
                            cb(ack_event)
                        except Exception:
                            _logger.debug("on_command_ack callback failed", exc_info=True)

                    if loop is not None and loop.is_running():
                        loop.call_soon(_invoke_ack)
                    else:
                        _invoke_ack()
            except Exception:
                _logger.debug("on_command_ack callback failed", exc_info=True)

    async def _mqtt_wait(
        self,
        vin: str,
        *,
        event_type: str | None = None,
        serial: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any] | None:
        """Wait for an MQTT event matching the given criteria.

        Parameters
        ----------
        vin
            Vehicle to match.
        event_type
            MQTT event name to match (e.g. ``"vehicleInfo"``,
            ``"remoteControl"``).  ``None`` matches any event.
        serial
            ``requestSerial`` to match.  ``None`` matches any serial.
        timeout
            Seconds to wait.  Falls back to ``config.mqtt_timeout``.

        Returns
        -------
        dict or None
            The ``respondData`` dict from the MQTT payload, or ``None``
            on timeout / MQTT disabled.
        """
        runtime = self._mqtt_runtime
        effective_timeout = timeout if timeout is not None else self._config.mqtt_timeout
        if runtime is None or not runtime.is_running or effective_timeout <= 0:
            return None
        loop = self._loop or asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any] | None] = loop.create_future()
        waiter = _MqttWaiter(vin=vin, event_type=event_type, serial=serial, future=fut)
        self._mqtt_waiters.append(waiter)
        try:
            return await asyncio.wait_for(fut, effective_timeout)
        except TimeoutError:
            return None
        finally:
            with contextlib.suppress(ValueError):
                self._mqtt_waiters.remove(waiter)

    # ------------------------------------------------------------------
    # Read endpoints
    # ------------------------------------------------------------------

    async def _trigger_and_poll(
        self,
        *,
        vin: str,
        trigger_endpoint: str,
        poll_endpoint: str,
        fetch_fn: Callable[..., Awaitable[tuple[dict[str, Any], str | None]]],
        is_ready: Callable[[dict[str, Any]], bool],
        model_cls: type[_M],
        label: str,
        mqtt_event_type: str | None = None,
        mqtt_timeout: float | None = None,
        poll_attempts: int = 10,
        poll_interval: float | None = 1.5,
        poll_ladder: tuple[float, ...] = COMMAND_POLL_DELAYS_S,
        signal_retries: int = 2,
        validate_context: dict[str, Any] | None = None,
        on_trigger_dispatched: Callable[[], None] | None = None,
        require_ready: bool = False,
    ) -> _M:
        """Generic trigger → MQTT wait → HTTP poll fallback.

        Parameters
        ----------
        fetch_fn
            Async callable with signature
            ``(endpoint, config, session, transport, vin, serial?) -> (dict, serial)``.
        is_ready
            Predicate that returns ``True`` when the raw dict has useful data.
        model_cls
            Pydantic model to ``model_validate`` the final dict.
        label
            Human-readable label for debug logging (e.g. ``"Realtime"``).
        signal_retries
            Maximum consecutive ``BydDataUnavailableError`` responses before
            giving up early (vehicle likely has no signal). Defaults to 2.
        require_ready
            Raise :class:`BydDataUnavailableError` instead of parsing a
            payload that never passed *is_ready*.
        """

        def _finish(raw: dict[str, Any]) -> _M:
            if require_ready and not is_ready(raw):
                raise BydDataUnavailableError(
                    f"{label} returned no usable data for vin={vin}",
                    code="not_ready",
                    endpoint=poll_endpoint,
                )
            return model_cls.model_validate(raw, context=validate_context)

        session = await self.ensure_session()
        transport = self._require_transport()

        # Phase 1: Trigger
        trigger_info, serial = await fetch_fn(
            trigger_endpoint,
            self._config,
            session,
            transport,
            vin,
        )
        if on_trigger_dispatched is not None:
            try:
                on_trigger_dispatched()
            except Exception:
                _logger.debug("on_trigger_dispatched callback failed", exc_info=True)
        merged_latest = trigger_info if isinstance(trigger_info, dict) else {}

        if isinstance(trigger_info, dict) and is_ready(trigger_info):
            return model_cls.model_validate(merged_latest, context=validate_context)

        if not serial:
            return _finish(merged_latest)

        # Register the serial so _on_mqtt_event can distinguish data-poll
        # responses from genuine remote-control command acks.
        trigger_serial: str = serial
        self._data_poll_serials.add(trigger_serial)
        try:
            # Phase 2: MQTT wait (preferred)
            mqtt_raw = await self._mqtt_wait(
                vin,
                event_type=mqtt_event_type,
                serial=serial,
                timeout=mqtt_timeout,
            )
            if isinstance(mqtt_raw, dict) and is_ready(mqtt_raw):
                _logger.debug("%s data received via MQTT for vin=%s", label, vin)
                return model_cls.model_validate(mqtt_raw, context=validate_context)

            # Check if MQTT delivered a definitive "data unavailable" error
            # (e.g. code 6051 = no GPS signal).  Skip HTTP polling entirely.
            if isinstance(mqtt_raw, dict):
                mqtt_code = mqtt_raw.get("code")
                if isinstance(mqtt_code, str) and mqtt_code in _MQTT_DATA_UNAVAILABLE_CODES:
                    _logger.debug(
                        "%s unavailable via MQTT (code=%s) for vin=%s; "
                        "skipping HTTP poll, falling back to last known data",
                        label,
                        mqtt_code,
                        vin,
                    )
                    return _finish(merged_latest)

            # Phase 3: HTTP poll fallback
            _logger.debug("MQTT timeout; falling back to HTTP polling for %s vin=%s", label, vin)
            consecutive_unavailable = 0
            delays = resolve_poll_delays(poll_attempts, poll_interval, default_ladder=poll_ladder)
            for attempt, delay in enumerate(delays, start=1):
                if delay > 0:
                    await asyncio.sleep(delay)
                try:
                    latest, serial = await fetch_fn(
                        poll_endpoint,
                        self._config,
                        session,
                        transport,
                        vin,
                        serial,
                    )
                    consecutive_unavailable = 0  # reset on success
                    if isinstance(latest, dict):
                        merged_latest = latest
                    if isinstance(latest, dict) and is_ready(latest):
                        _logger.debug("%s ready via HTTP vin=%s attempt=%d", label, vin, attempt)
                        break
                except BydSessionExpiredError:
                    raise
                except BydDataUnavailableError:
                    consecutive_unavailable += 1
                    _logger.debug(
                        "%s data unavailable (attempt=%d/%d) — vehicle may lack signal",
                        label,
                        attempt,
                        poll_attempts,
                    )
                    if consecutive_unavailable >= signal_retries:
                        _logger.debug(
                            "%s giving up after %d consecutive signal failures for vin=%s; "
                            "falling back to last known data",
                            label,
                            consecutive_unavailable,
                            vin,
                        )
                        break
                except Exception:
                    consecutive_unavailable = 0  # reset — different error type
                    _logger.debug("%s poll attempt=%d failed", label, attempt, exc_info=True)

            return _finish(merged_latest)
        finally:
            self._data_poll_serials.discard(trigger_serial)

    # The cloud gives up on the full vehicle list after about 32 s on accounts
    # with 100+ cars and answers 1001. A quick 1001 is something else (#133).
    _VEHICLE_LIST_TIMEOUT_S: float = 20.0

    async def get_vehicles(self) -> list[Vehicle]:
        """Fetch all vehicles associated with the account.

        When the full list times out in the cloud, the paged list is used
        instead. Its entries lack eg ``energy_type`` and
        ``vehicle_fun_learn_info``, unless an earlier full list had them.
        """
        started = time.monotonic()
        try:
            vehicles = await self._authed_call(_vehicle_api.fetch_vehicle_list)
        except BydAuthenticationError:
            raise  # a rejected login is 1001 too
        except BydApiError as exc:
            if exc.code != "1001" or time.monotonic() - started < self._VEHICLE_LIST_TIMEOUT_S:
                raise
            vehicles = await self._paged_vehicles(exc)
        self._vehicle_metadata_by_vin = {v.vin: v for v in vehicles if v.vin}
        # A car shared with this account ("Family and friends") must be
        # addressed with userType=1; the list entry gives the first guess,
        # and never overrides what the cloud's answers already settled.
        for v in vehicles:
            if v.vin:
                self._guest_vins.setdefault(v.vin, bool(v.empower_id) or v.is_shared)
        return vehicles

    async def _paged_vehicles(self, full_list_error: BydApiError) -> list[Vehicle]:
        """Fetch the paged vehicle list, or raise *full_list_error* if that fails too."""
        _logger.debug("Full vehicle list timed out, using the paged list")
        try:
            vehicles = await self._authed_call(_vehicle_api.fetch_paged_vehicle_list)
        except BydAuthenticationError:
            raise
        except BydError as exc:
            _logger.debug("Paged vehicle list failed", exc_info=True)
            raise full_list_error from exc
        known = self._vehicle_metadata_by_vin
        return [Vehicle.model_validate({**known[v.vin].raw, **v.raw}) if v.vin in known else v for v in vehicles]

    async def _energy_type_for(self, vin: str) -> EnergyType:
        """Return the per-vehicle :class:`EnergyType`.

        Reads from the vehicle-metadata cache populated by
        :meth:`get_vehicles`. On a first-time miss the cache is filled
        via a single vehicle-list fetch. Falls back to
        :attr:`EnergyType.EV` (the previous hard-coded value) if the VIN
        cannot be resolved.
        """
        cached = self._vehicle_metadata_by_vin.get(vin)
        if cached is None:
            await self.get_vehicles()
            cached = self._vehicle_metadata_by_vin.get(vin)
        if cached is not None and cached.energy_type is not EnergyType.UNKNOWN:
            return cached.energy_type
        return EnergyType.EV

    async def _vehicle_fun_learn_info_for(self, vin: str) -> dict[str, int] | None:
        """Return ``vehicleFunLearnInfo`` for a VIN, or ``None`` if unavailable.

        Reads from the vehicle-metadata cache populated by
        :meth:`get_vehicles`; lazily refreshes on a first-time miss.
        Returning ``None`` lets command gate evaluation skip the fine
        learn_info check rather than block on missing data.
        """
        cached = self._vehicle_metadata_by_vin.get(vin)
        if cached is None:
            try:
                await self.get_vehicles()
            except Exception:
                _logger.debug("get_vehicles failed while resolving learn_info for vin=%s", vin, exc_info=True)
                return None
            cached = self._vehicle_metadata_by_vin.get(vin)
        if cached is None:
            return None
        return dict(cached.vehicle_fun_learn_info) or None

    def _guest_permissions_for(self, vin: str) -> tuple[bool, frozenset[str] | None]:
        """Return ``(is_shared, granted_permission_codes)`` from cached vehicle metadata."""
        cached = self._vehicle_metadata_by_vin.get(vin)
        if cached is None or not cached.is_shared:
            return False, None
        return True, cached.granted_permission_codes

    async def get_empower_detail(self, vin: str, *, empower_id: int | None = None) -> EmpowerDetail:
        """Fetch granular guest authorization details for a shared vehicle."""
        resolved_id = empower_id
        if resolved_id is None:
            cached = self._vehicle_metadata_by_vin.get(vin)
            if cached is None:
                await self.get_vehicles()
                cached = self._vehicle_metadata_by_vin.get(vin)
            if cached is not None:
                resolved_id = cached.empower_id
        if resolved_id is None:
            raise BydEndpointNotSupportedError(
                f"get_empower_detail requires empower_id (VIN {vin} is not a shared guest grant)",
                code="not_shared_vehicle",
                endpoint="/vehicle/empower/query/empowerDetailByVin",
            )
        return await self._authed_call(
            _vehicle_api.fetch_empower_detail_by_vin,
            vin,
            probe_busy_session=True,
            empower_id=resolved_id,
        )

    async def get_car(
        self,
        vin: str,
        *,
        vehicle: Vehicle | None = None,
        on_state_changed: Callable[[str, Any], None] | None = None,
        projection_ttl: float = 30.0,
    ) -> BydCar:
        """Obtain a :class:`BydCar` aggregate for the given VIN.

        Returns a cached instance if one already exists.  Otherwise
        fetches vehicle metadata (unless *vehicle* is provided) and
        creates a new :class:`BydCar` with capability namespaces and
        an internal state engine.

        Parameters
        ----------
        vin
            Vehicle identification number.
        vehicle
            Optional pre-fetched :class:`Vehicle` model.  If ``None``,
            the vehicle list is fetched to find the matching VIN.
        on_state_changed
            Optional callback ``(vin, VehicleSnapshot) -> None`` fired
            on every accepted state mutation.
        projection_ttl
            Default TTL for command projections (seconds).

        Returns
        -------
        BydCar
            Per-vehicle aggregate with typed capability namespaces.

        Raises
        ------
        BydError
            If the VIN is not found in the account's vehicle list.
        """
        from pybyd.car import BydCar  # delayed import to avoid circular dependency

        existing = self._cars.get(vin)
        if existing is not None:
            return existing

        if vehicle is None:
            vehicles = await self.get_vehicles()
            vehicle = next((v for v in vehicles if v.vin == vin), None)
            if vehicle is None:
                raise BydError(f"Vehicle {vin} not found in account")

        capabilities = await self.get_vehicle_capabilities(vin)

        car = BydCar(
            self,
            vin,
            vehicle,
            capabilities=capabilities,
            on_state_changed=on_state_changed,
            projection_ttl=projection_ttl,
        )
        self._cars[vin] = car
        return car

    async def get_latest_configs(self, vins: list[str]) -> dict[str, VehicleLatestConfig]:
        """Fetch raw latest-config payload for one or more VINs."""
        return await self._authed_call(_latest_config_api.fetch_latest_config, vins, probe_busy_session=True)

    async def get_latest_config(self, vin: str) -> VehicleLatestConfig:
        """Fetch raw latest-config payload for a single VIN."""
        configs = await self.get_latest_configs([vin])
        config = configs.get(vin)
        if config is None:
            raise BydDataUnavailableError(
                f"Latest config unavailable for VIN {vin}",
                code="latest_config_missing",
                endpoint="/vehicle/vehicleswitch/getLatestConfig",
            )
        return config

    async def get_vehicle_capabilities(
        self,
        vin: str,
        *,
        force_refresh: bool = False,
    ) -> VehicleCapabilities:
        """Return normalized vehicle capability availability for a VIN."""
        if not force_refresh:
            cached = self._vehicle_capabilities.get(vin)
            if cached is not None:
                return cached

        try:
            latest = await self.get_latest_config(vin)
            learn_info = await self._vehicle_fun_learn_info_for(vin)
            caps = VehicleCapabilities.from_latest_config(vin, latest, learn_info=learn_info)
        except Exception:
            _logger.debug("Failed to build capabilities for vin=%s", vin, exc_info=True)
            caps = VehicleCapabilities.unknown(vin, reason="fetch_error")

        self._vehicle_capabilities[vin] = caps
        return caps

    async def get_vehicle_realtime(
        self,
        vin: str,
        *,
        poll_attempts: int = 10,
        poll_interval: float = 1.5,
        mqtt_timeout: float | None = None,
        signal_retries: int = 2,
    ) -> VehicleRealtimeData:
        """Trigger + wait for realtime vehicle data.

        Sends a trigger request, then waits up to *mqtt_timeout* seconds
        for an MQTT ``vehicleInfo`` push.  Falls back to HTTP polling of
        ``vehicleRealTimeResult`` only if MQTT doesn't deliver in time.
        """

        energy_type = await self._energy_type_for(vin)
        fetch_fn = functools.partial(
            _realtime_api.fetch_realtime_endpoint,
            energy_type=energy_type,
        )

        async def _call() -> VehicleRealtimeData:
            return await self._trigger_and_poll(
                vin=vin,
                trigger_endpoint="/vehicleInfo/vehicle/vehicleRealTimeRequest",
                poll_endpoint="/vehicleInfo/vehicle/vehicleRealTimeResult",
                fetch_fn=fetch_fn,
                is_ready=VehicleRealtimeData.is_ready_raw,
                model_cls=VehicleRealtimeData,
                label="Realtime",
                mqtt_event_type="vehicleInfo",
                mqtt_timeout=mqtt_timeout,
                poll_attempts=poll_attempts,
                poll_interval=poll_interval,
                signal_retries=signal_retries,
                validate_context={"energy_type": energy_type},
                # a sleeping car answers onlineState=1 with time=0 and every
                # field zeroed; surfacing that reads as 0% SoC (pyBYD#20)
                require_ready=True,
            )

        return await self._call_with_reauth(_call, probe_busy_session=True)

    async def get_gps_info(
        self,
        vin: str,
        *,
        poll_attempts: int = 10,
        poll_interval: float = 1.5,
        mqtt_timeout: float | None = None,
        signal_retries: int = 2,
    ) -> GpsInfo:
        """Trigger + wait for GPS info.

        Sends a trigger request, then waits for an MQTT push carrying
        the ``requestSerial``.  Falls back to HTTP polling of
        ``getGpsInfoResult`` if MQTT doesn't deliver in time.
        """
        cached = self._vehicle_metadata_by_vin.get(vin)
        if cached is not None and cached.is_shared and not cached.has_permission(GUEST_PERMISSION_GPS):
            raise BydEndpointNotSupportedError(
                f"get_gps_info blocked for shared VIN {vin}: guest permission {GUEST_PERMISSION_GPS!r} not granted",
                code="guest_permission_denied",
                endpoint="/control/getGpsInfo",
            )

        async def _call() -> GpsInfo:
            return await self._trigger_and_poll(
                vin=vin,
                trigger_endpoint="/control/getGpsInfo",
                poll_endpoint="/control/getGpsInfoResult",
                fetch_fn=_gps_api.fetch_gps_endpoint,
                is_ready=_gps_api.is_gps_info_ready,
                model_cls=GpsInfo,
                label="GPS",
                mqtt_timeout=mqtt_timeout,
                poll_attempts=poll_attempts,
                poll_interval=poll_interval,
                signal_retries=signal_retries,
            )

        return await self._call_with_reauth(_call, probe_busy_session=True)

    async def get_hvac_status(self, vin: str) -> HvacStatus:
        """Fetch HVAC / climate status."""
        return await self._authed_call(_hvac_api.fetch_hvac_status, vin, probe_busy_session=True)

    async def get_charging_status(self, vin: str) -> ChargingStatus:
        """Fetch charging status."""
        return await self._authed_call(_charging_api.fetch_charging_status, vin, probe_busy_session=True)

    async def get_charging_schedule(self, vin: str) -> SmartChargingSchedule:
        """Fetch the configured smart-charging schedule.

        Reads ``/control/smartCharge/homePage`` and parses the nested
        ``smartChargeDto`` / ``smartJourneyDto`` blocks into a
        :class:`SmartChargingSchedule`.
        """
        return await self._authed_call(_smart_api.fetch_charging_schedule, vin, probe_busy_session=True)

    async def get_charging_homepage(
        self,
        vin: str,
    ) -> tuple[ChargingStatus, SmartChargingSchedule]:
        """Fetch live charging state + schedule from one homePage call.

        The cloud returns both views in a single payload, so callers
        that want a "force refresh" of every charging-related field
        (e.g. after editing the schedule, or on integration startup)
        can spend a single HTTP round-trip instead of two.

        :class:`ChargingStatus` continues to also arrive via MQTT pushes
        — this combined call exists alongside, not in place of, the
        push path.
        """
        raw = await self._authed_call(_charging_api.fetch_charging_homepage, vin, probe_busy_session=True)
        status = ChargingStatus.model_validate(raw)
        schedule = SmartChargingSchedule.model_validate({"vin": vin, **raw})
        return status, schedule

    async def get_ac_current_limit(
        self,
        vin: str,
        *,
        energy_type: EnergyType | int | str | None = None,
    ) -> AcCurrentLimit:
        """Fetch supported and active AC charging current limits."""
        resolved_energy_type = await self._energy_type_for(vin) if energy_type is None else energy_type
        return await self._authed_call(
            _smart_api.fetch_ac_current_limit,
            vin,
            probe_busy_session=True,
            energy_type=resolved_energy_type,
        )

    async def get_energy_consumption(self, vin: str) -> EnergyConsumption:
        """Fetch energy consumption data.

        Sends ``powerType=<vehicle.energy_type>`` and the vehicle's
        ``outModelType`` (or ``modelName``) as ``autoModelNameOut`` so
        the cloud returns the per-leg breakdown for hybrids and the
        ``autoModelGraph`` model-average comparison.
        """
        power_type = await self._energy_type_for(vin)
        cached = self._vehicle_metadata_by_vin.get(vin)
        auto_model_name = ((cached.out_model_type or cached.model_name) if cached is not None else None) or None
        return await self._authed_call(
            _energy_api.fetch_energy_consumption,
            vin,
            probe_busy_session=True,
            power_type=power_type,
            auto_model_name=auto_model_name,
        )

    async def get_push_state(self, vin: str) -> PushNotificationState:
        """Fetch push notification state."""
        return await self._authed_call(_push_api.fetch_push_state, vin, probe_busy_session=True)

    async def set_push_state(self, vin: str, *, enable: bool, push_type: int = 701) -> CommandAck:
        """Enable/disable a per-type push notification switch.

        Defaults to the vehicle status push (type 701). NOTE: returns
        code=1001 (not supported) on the Sealion 7 EU.
        """
        return await self._authed_call(_push_api.set_push_state, vin, enable=enable, push_type=push_type)

    async def get_notifications(
        self,
        category: NotificationCategory = NotificationCategory.VEHICLE,
    ) -> list[VehicleMsgItemInfo]:
        """Fetch the account's unread inbox messages of one category.

        The inbox is account-scoped (no VIN); vehicle messages name the car
        in their ``content``. Whether fetching marks messages as read in the
        official app is not verified, so callers that poll should keep track
        of the ``message_id`` values they have already handled.
        """
        response = await self._authed_call(_message_center_api.fetch_notifications, category)
        return response.messages

    async def get_all_notifications(self) -> dict[NotificationCategory, list[VehicleMsgItemInfo]]:
        """Fetch the account's unread inbox messages of every category."""
        result: dict[NotificationCategory, list[VehicleMsgItemInfo]] = {}
        for category in NotificationCategory:
            result[category] = await self.get_notifications(category)
        return result

    # ------------------------------------------------------------------
    # Control commands
    # ------------------------------------------------------------------

    @property
    def commands_enabled(self) -> bool:
        """Whether remote commands are available.

        Returns ``True`` only after :meth:`verify_command_access` succeeds.
        A new :class:`BydClient` instance is required to retry after failure.
        """
        return self._commands_enabled

    async def verify_command_access(
        self,
        vin: str,
        *,
        command_pwd: str | None = None,
    ) -> VerifyControlPasswordResponse:
        """Verify the control PIN and enable remote commands.

        Must be called **once** during setup before issuing any remote
        commands.  Makes a single HTTP call to ``verifyControlPassword``.

        On success, :attr:`commands_enabled` becomes ``True`` for the
        lifetime of this client (survives session re-authentication).

        On failure (wrong PIN or account locked), raises
        :class:`~pybyd.exceptions.BydControlPasswordError` and commands
        remain disabled.  Create a new :class:`BydClient` to retry.
        """
        resolved = self._resolve_command_pwd(command_pwd)
        if not resolved:
            raise BydControlPasswordError(
                "No control PIN configured. Set config.control_pin or pass command_pwd.",
                code="no_pin",
                endpoint="",
            )
        result = await self._authed_call(_control_api.verify_control_password, vin, resolved)
        self._commands_enabled = True
        _logger.info("Command access verified for VIN %s…%s", vin[:3], vin[-4:])
        return result

    async def _remote_control(
        self,
        vin: str,
        command: RemoteCommand,
        *,
        control_params: Mapping[str, Any] | ControlParams | None = None,
        command_pwd: str | None = None,
        poll_attempts: int = 10,
        poll_interval: float | None = None,
    ) -> RemoteControlResult:
        """Internal: send a remote command and poll/wait for result."""
        capabilities = await self.get_vehicle_capabilities(vin)

        params_dict: dict[str, Any] | None = None
        if control_params is not None:
            if (
                isinstance(control_params, BatteryHeatParams)
                and ("10100001" in capabilities.function_nos or "10100002" in capabilities.function_nos)
                and "10300002" not in capabilities.function_nos
            ):
                params_dict = control_params.to_dedicated_control_params_map()
            elif isinstance(control_params, ControlParams):
                params_dict = control_params.to_control_params_map()
            else:
                params_dict = dict(control_params)

        learn_info = await self._vehicle_fun_learn_info_for(vin)
        is_shared, guest_perms = self._guest_permissions_for(vin)
        gate = evaluate_command_gate(
            command,
            capabilities,
            control_params=params_dict,
            learn_info=learn_info,
            is_shared=is_shared,
            guest_permissions=guest_perms,
        )
        if not gate.supported:
            raise BydEndpointNotSupportedError(
                (f"Remote command {command.value} blocked for VIN {vin}: gate={gate.gate_id} reason={gate.reason}"),
                code="command_gate_blocked",
                endpoint="/control/remoteControl",
            )

        async def _mqtt_result_waiter(serial: str | None) -> RemoteControlResult | None:
            """Adapter: generic _mqtt_wait → RemoteControlResult."""
            if serial is None:
                return None
            raw = await self._mqtt_wait(vin, event_type="remoteControl", serial=serial)
            if raw is None:
                return None
            raw.setdefault("requestSerial", serial)
            return RemoteControlResult.model_validate(raw)

        trigger_dispatched = False

        def _on_trigger_dispatched(serial: str | None) -> None:
            nonlocal trigger_dispatched
            trigger_dispatched = True
            if serial:
                self._register_pending_command(vin, serial, command.value)

        async def _call() -> RemoteControlResult:
            session = await self.ensure_session()
            transport = self._require_transport()
            return await _control_api.poll_remote_control(
                self._config,
                session,
                transport,
                vin,
                command,
                control_params=params_dict,
                command_pwd=command_pwd,
                poll_attempts=poll_attempts,
                poll_interval=poll_interval,
                mqtt_result_waiter=_mqtt_result_waiter,
                on_trigger_dispatched=_on_trigger_dispatched,
            )

        return await self._call_with_reauth(_call, retry_if=lambda: not trigger_dispatched)

    async def lock(
        self,
        vin: str,
        *,
        command_pwd: str | None = None,
    ) -> RemoteControlResult:
        """Lock the vehicle."""
        pwd = self._require_command_pwd(command_pwd)
        return await self._remote_control(vin, RemoteCommand.LOCK, command_pwd=pwd)

    async def unlock(
        self,
        vin: str,
        *,
        command_pwd: str | None = None,
    ) -> RemoteControlResult:
        """Unlock the vehicle."""
        pwd = self._require_command_pwd(command_pwd)
        return await self._remote_control(vin, RemoteCommand.UNLOCK, command_pwd=pwd)

    async def start_climate(
        self,
        vin: str,
        *,
        params: ClimateStartParams,
        command_pwd: str | None = None,
    ) -> RemoteControlResult:
        """Start climate control with the given parameters."""
        pwd = self._require_command_pwd(command_pwd)
        return await self._remote_control(
            vin,
            RemoteCommand.START_CLIMATE,
            control_params=params,
            command_pwd=pwd,
        )

    async def stop_climate(
        self,
        vin: str,
        *,
        command_pwd: str | None = None,
    ) -> RemoteControlResult:
        """Stop climate control."""
        pwd = self._require_command_pwd(command_pwd)
        return await self._remote_control(vin, RemoteCommand.STOP_CLIMATE, command_pwd=pwd)

    async def flash_lights(
        self,
        vin: str,
        *,
        command_pwd: str | None = None,
    ) -> RemoteControlResult:
        """Flash vehicle lights."""
        pwd = self._require_command_pwd(command_pwd)
        return await self._remote_control(vin, RemoteCommand.FLASH_LIGHTS, command_pwd=pwd)

    async def close_windows(
        self,
        vin: str,
        *,
        command_pwd: str | None = None,
    ) -> RemoteControlResult:
        """Close all windows."""
        pwd = self._require_command_pwd(command_pwd)
        return await self._remote_control(vin, RemoteCommand.CLOSE_WINDOWS, command_pwd=pwd)

    async def open_windows(
        self,
        vin: str,
        *,
        command_pwd: str | None = None,
    ) -> RemoteControlResult:
        """Crack all windows to ~10 % (vent mode).

        Live-verified on Sealion 7 (EU, 2024).  ``OPENWINDOW`` does not
        fully drop the windows — it opens them to a vent crack of
        roughly 10 %, BYD's native ventilation behaviour for cooling
        a sun-baked cabin.  No remote command for a full-drop is known.
        """
        pwd = self._require_command_pwd(command_pwd)
        return await self._remote_control(vin, RemoteCommand.OPEN_WINDOWS, command_pwd=pwd)

    async def find_car(
        self,
        vin: str,
        *,
        command_pwd: str | None = None,
    ) -> RemoteControlResult:
        """Activate find-my-car (horn + lights)."""
        pwd = self._require_command_pwd(command_pwd)
        return await self._remote_control(vin, RemoteCommand.FIND_CAR, command_pwd=pwd)

    async def open_trunk(
        self,
        vin: str,
        *,
        command_pwd: str | None = None,
    ) -> RemoteControlResult:
        """Open (release) the trunk remotely.

        Maps to ``commandType=OPENTRUNK`` and gated by functionNo ``1020``
        (code ``OPENTRUNK``) in Latest Config, or by the trunk learn info on
        cars that list neither trunk command.
        """
        pwd = self._require_command_pwd(command_pwd)
        return await self._remote_control(vin, RemoteCommand.OPEN_TRUNK, command_pwd=pwd)

    async def close_trunk(
        self,
        vin: str,
        *,
        command_pwd: str | None = None,
    ) -> RemoteControlResult:
        """Close (lower) the trunk remotely.

        Maps to ``commandType=CLOSETRUNK`` and gated by functionNo ``1021``
        (code ``CLOSETRUNK``) in Latest Config, or by the trunk learn info on
        cars that list neither trunk command.
        """
        pwd = self._require_command_pwd(command_pwd)
        return await self._remote_control(vin, RemoteCommand.CLOSE_TRUNK, command_pwd=pwd)

    async def set_front_defrost(
        self,
        vin: str,
        *,
        enable: bool,
        command_pwd: str | None = None,
    ) -> RemoteControlResult:
        """Turn front defrost on or off (functionNo 1018)."""
        pwd = self._require_command_pwd(command_pwd)
        command = RemoteCommand.FRONT_DEFROST_ON if enable else RemoteCommand.FRONT_DEFROST_OFF
        return await self._remote_control(vin, command, command_pwd=pwd)

    async def set_electric_defrost(
        self,
        vin: str,
        *,
        enable: bool,
        command_pwd: str | None = None,
    ) -> RemoteControlResult:
        """Turn electric/rear defrost on or off (functionNo 1019)."""
        pwd = self._require_command_pwd(command_pwd)
        command = RemoteCommand.ELECTRIC_DEFROST_ON if enable else RemoteCommand.ELECTRIC_DEFROST_OFF
        return await self._remote_control(vin, command, command_pwd=pwd)

    async def set_front_wiper_heat(
        self,
        vin: str,
        *,
        enable: bool,
        command_pwd: str | None = None,
    ) -> RemoteControlResult:
        """Turn front wiper heating on or off (functionNo 1033)."""
        pwd = self._require_command_pwd(command_pwd)
        command = RemoteCommand.FRONT_WIPER_HEAT_ON if enable else RemoteCommand.FRONT_WIPER_HEAT_OFF
        return await self._remote_control(vin, command, command_pwd=pwd)

    async def schedule_climate(
        self,
        vin: str,
        *,
        params: ClimateScheduleParams,
        command_pwd: str | None = None,
    ) -> RemoteControlResult:
        """Schedule climate control."""
        pwd = self._require_command_pwd(command_pwd)
        return await self._remote_control(
            vin,
            RemoteCommand.SCHEDULE_CLIMATE,
            control_params=params,
            command_pwd=pwd,
        )

    async def set_seat_climate(
        self,
        vin: str,
        *,
        params: SeatClimateParams,
        command_pwd: str | None = None,
    ) -> RemoteControlResult:
        """Set seat heating/ventilation."""
        pwd = self._require_command_pwd(command_pwd)
        return await self._remote_control(
            vin,
            RemoteCommand.SEAT_CLIMATE,
            control_params=params,
            command_pwd=pwd,
        )

    async def set_battery_heat(
        self,
        vin: str,
        *,
        params: BatteryHeatParams,
        command_pwd: str | None = None,
    ) -> RemoteControlResult:
        """Enable or disable battery heating."""
        pwd = self._require_command_pwd(command_pwd)
        return await self._remote_control(
            vin,
            RemoteCommand.BATTERY_HEAT,
            control_params=params,
            command_pwd=pwd,
        )

    async def save_charging_schedule(
        self,
        vin: str,
        *,
        start_charge_time: str,
        end_charge_time: str,
        charge_way: str,
        enabled: bool = True,
        mqtt_timeout: float | None = None,
        poll_attempts: int = 10,
        poll_interval: float | None = None,
    ) -> ChargeChangeResult:
        """Save a smart-charging schedule and wait for the toggle to settle.

        Wire format mirrors the BYD-app ``saveOrUpdate`` capture.  Times
        are ``"HH:MM"`` strings; ``end_charge_time`` may also be the
        sentinel ``"full"`` (charge until full within the window).
        ``charge_way`` selects the repeat: ``"s"`` single, ``"e"`` every
        day, or comma-separated weekday indices like ``"0,1,2,3,4"``
        (``0`` = Monday).

        Gates on ``functionNo "1012"`` (BYD's ``RESERVATIONCHARGING``
        capability flag — the same gate ``start_charging`` uses, since
        cars without it can't accept any ``/control/smartCharge/*``
        call).  Routes through :meth:`_trigger_and_poll`: triggers
        ``saveOrUpdate``, then prefers an MQTT ``smartCharge`` push for
        the result and falls back to ``changeResult`` HTTP polling.
        Returns the terminal :class:`ChargeChangeResult` (``res == 2``)
        or raises :class:`BydRemoteControlError` for terminal failure /
        timeout.
        """
        capabilities = await self.get_vehicle_capabilities(vin)
        learn_info = await self._vehicle_fun_learn_info_for(vin)
        is_shared, guest_perms = self._guest_permissions_for(vin)
        gate = evaluate_command_gate(
            RemoteCommand.START_CHARGE,
            capabilities,
            learn_info=learn_info,
            is_shared=is_shared,
            guest_permissions=guest_perms,
        )
        if not gate.supported:
            raise BydEndpointNotSupportedError(
                (f"save_charging_schedule blocked for VIN {vin}: gate={gate.gate_id} reason={gate.reason}"),
                code="command_gate_blocked",
                endpoint="/control/smartCharge/saveOrUpdate",
            )

        trigger_dispatched = False

        def _mark_dispatched() -> None:
            nonlocal trigger_dispatched
            trigger_dispatched = True

        async def _call() -> ChargeChangeResult:
            result = await self._trigger_and_poll(
                vin=vin,
                trigger_endpoint="/control/smartCharge/saveOrUpdate",
                poll_endpoint="/control/smartCharge/changeResult",
                fetch_fn=_smart_api.make_save_charging_schedule_fetch_fn(
                    start_charge_time=start_charge_time,
                    end_charge_time=end_charge_time,
                    charge_way=charge_way,
                    enabled=enabled,
                ),
                is_ready=_smart_api.is_charge_change_ready,
                model_cls=ChargeChangeResult,
                label="SaveChargingSchedule",
                mqtt_event_type="smartCharge",
                mqtt_timeout=mqtt_timeout,
                poll_attempts=poll_attempts,
                poll_interval=poll_interval,
                on_trigger_dispatched=_mark_dispatched,
            )
            res = result.res
            if res == 2:
                return result
            if res is None:
                raise BydRemoteControlError(
                    ("smartCharge saveOrUpdate timed out without a terminal result"),
                    code="timeout",
                    endpoint="/control/smartCharge/changeResult",
                )
            raise BydRemoteControlError(
                (f"smartCharge saveOrUpdate rejected by cloud (res={res}, message={result.message!r})"),
                code=str(res),
                endpoint="/control/smartCharge/changeResult",
            )

        return await self._call_with_reauth(_call, retry_if=lambda: not trigger_dispatched)

    async def toggle_smart_charging(self, vin: str, *, enable: bool) -> CommandAck:
        """Enable or disable smart charging."""
        return await self._authed_call(_smart_api.toggle_smart_charging, vin, enable=enable)

    async def start_charging(
        self,
        vin: str,
        *,
        mqtt_timeout: float | None = None,
        poll_attempts: int = 10,
        poll_interval: float | None = None,
    ) -> ChargeChangeResult:
        """Start charging immediately and wait for the toggle to settle.

        Gates on ``functionNo "1012"`` (BYD's ``RESERVATIONCHARGING``
        capability flag) — raises :class:`BydEndpointNotSupportedError`
        for vehicles whose ``cfFixedList`` doesn't include it.

        Routes through :meth:`_trigger_and_poll`: triggers
        ``/control/smartCharge/changeChargeStatue`` with ``status: "1"``,
        then prefers the BYD MQTT ``smartCharge`` push for the result and
        falls back to ``/control/smartCharge/changeResult`` HTTP polling
        if the push doesn't arrive within *mqtt_timeout*.

        Returns the terminal :class:`ChargeChangeResult` (``res == 2``).
        Raises :class:`BydRemoteControlError` for terminal failures
        (``res > 2``) or if neither MQTT nor polling produced a terminal
        result within the polling window.
        """
        capabilities = await self.get_vehicle_capabilities(vin)
        learn_info = await self._vehicle_fun_learn_info_for(vin)
        is_shared, guest_perms = self._guest_permissions_for(vin)
        gate = evaluate_command_gate(
            RemoteCommand.START_CHARGE,
            capabilities,
            learn_info=learn_info,
            is_shared=is_shared,
            guest_permissions=guest_perms,
        )
        if not gate.supported:
            raise BydEndpointNotSupportedError(
                (f"start_charging blocked for VIN {vin}: gate={gate.gate_id} reason={gate.reason}"),
                code="command_gate_blocked",
                endpoint="/control/smartCharge/changeChargeStatue",
            )

        trigger_dispatched = False

        def _mark_dispatched() -> None:
            nonlocal trigger_dispatched
            trigger_dispatched = True

        async def _call() -> ChargeChangeResult:
            result = await self._trigger_and_poll(
                vin=vin,
                trigger_endpoint="/control/smartCharge/changeChargeStatue",
                poll_endpoint="/control/smartCharge/changeResult",
                fetch_fn=_smart_api.make_change_charge_fetch_fn(start=True),
                is_ready=_smart_api.is_charge_change_ready,
                model_cls=ChargeChangeResult,
                label="ChargeStart",
                mqtt_event_type="smartCharge",
                mqtt_timeout=mqtt_timeout,
                poll_attempts=poll_attempts,
                poll_interval=poll_interval,
                on_trigger_dispatched=_mark_dispatched,
            )
            res = result.res
            if res == 2:
                return result
            if res is None:
                raise BydRemoteControlError(
                    "smartCharge change_charge_status timed out without a terminal result",
                    code="timeout",
                    endpoint="/control/smartCharge/changeResult",
                )
            # res=3 has only ever been observed when the cloud appears to
            # consider the vehicle "already in target state" — e.g. duplicate
            # start request, or start_charging while already at maximum SoC.
            # Surface the likely cause so HA users see something more useful
            # than the locale-dependent "Operation failure" string.
            if res == 3:
                raise BydRemoteControlError(
                    f"smartCharge change_charge_status rejected by cloud (res=3, "
                    f"message={result.message!r}) — vehicle is likely already in "
                    "the target state (already charging, at maximum SoC, or a "
                    "duplicate start request)",
                    code="3",
                    endpoint="/control/smartCharge/changeResult",
                )
            raise BydRemoteControlError(
                f"smartCharge change_charge_status unexpected res={res} message={result.message}",
                code=str(res),
                endpoint="/control/smartCharge/changeResult",
            )

        return await self._call_with_reauth(_call, retry_if=lambda: not trigger_dispatched)

    async def stop_charging(
        self,
        vin: str,
        *,
        mqtt_timeout: float | None = None,
        poll_attempts: int = 10,
        poll_interval: float | None = None,
    ) -> ChargeChangeResult:
        """Not supported: the BYD cloud has no working stop-charge command.

        .. warning::
           ``/control/smartCharge/changeChargeStatue`` with ``status: "0"``
           is a **verified no-op** — ``changeResult`` returns
           ``res: 2 "Operation successful"`` but the vehicle keeps charging
           (live-tested; see ``references/changeChargeStatue.md``). The BYD
           app has no in-app stop-charge action either; the only way to stop
           an active charge is the key-fob / door-handle double-unlock, a
           physical/CAN path with no cloud equivalent.

        This method therefore raises immediately instead of issuing the
        request and reporting a false success. The ``mqtt_timeout`` /
        ``poll_attempts`` / ``poll_interval`` parameters are retained only
        to keep the signature symmetric with :meth:`start_charging`.

        Raises
        ------
        BydEndpointNotSupportedError
            Always — the cloud cannot stop an active charge.
        """
        raise BydEndpointNotSupportedError(
            "stop_charging is not supported: the BYD cloud "
            "changeChargeStatue status='0' is a verified no-op (returns "
            "success but does not stop an active charge). Stop an active "
            "charge with the key-fob/door-handle double-unlock instead. "
            "See references/changeChargeStatue.md.",
            code="cloud_stop_unsupported",
            endpoint="/control/smartCharge/changeChargeStatue",
        )

    async def rename_vehicle(self, vin: str, *, name: str) -> CommandAck:
        """Rename a vehicle."""
        return await self._authed_call(_settings_api.rename_vehicle, vin, name=name)

    async def get_booking_list(self, vin: str) -> BookingList:
        """Fetch the vehicle's scheduled-climate (``BOOKINGAIR``) timers.

        Note: the endpoint intermittently returns an empty payload even when a
        booking is set, so an empty ``bookings`` list means "none reported",
        not a guaranteed "none scheduled".
        """
        return await self._authed_call(_booking_api.fetch_booking_list, vin, probe_busy_session=True)

    async def get_ota_version(self, vin: str) -> OtaUpgradeInfo:
        """Fetch OTA firmware version, release notes, and night auto-upgrade settings."""
        return await self._authed_call(_ota_api.fetch_ota_version, vin, probe_busy_session=True)

    async def set_ota_auto_upgrade(
        self,
        vin: str,
        *,
        enabled: bool,
        auto_upgrade_time: str = "2:00",
        command_pwd: str | None = None,
    ) -> CommandAck:
        """Enable or disable automatic night OTA upgrade and set its scheduled time.

        Parameters
        ----------
        enabled : bool
            Whether night automatic OTA upgrade is enabled.
        auto_upgrade_time : str
            Scheduled time in ``H:mm`` format (default ``"2:00"``).
        command_pwd : str or None
            6-digit control PIN or its 32-char MD5 hex digest; defaults to
            ``config.control_pin``.
        """
        resolved_pwd = self._require_command_pwd(command_pwd)
        return await self._authed_call(
            _ota_api.sync_auto_upgrade,
            vin,
            enabled=enabled,
            auto_upgrade_time=auto_upgrade_time,
            command_pwd=resolved_pwd,
        )

    async def get_maintenance_history(self, vin: str) -> MaintenanceHistory:
        """Fetch past workshop visits (service history)."""
        return await self._authed_call(_maintenance_api.fetch_maintenance_history, vin, probe_busy_session=True)

    async def get_standby_plans(self, vin: str) -> StandbyPlanList:
        """Fetch the preconditioning plans app 3.6.0 schedules climate with."""
        return await self._authed_call(_standby_api.fetch_standby_plans, vin, probe_busy_session=True)

    async def save_standby_plan(
        self,
        vin: str,
        plan: StandbyPlan,
        *,
        schedule: StandbySchedule | None = None,
    ) -> StandbyPlanList:
        """Save a plan's name, commands and schedule, then return the fresh plans.

        ``schedule`` of ``None`` keeps the plan's current one; use
        :meth:`StandbySchedule.off` to unschedule.  Edit ``plan.commands``
        (eg the ``OPENAIR`` ``controlParamsMap``) to change what the plan
        does.  Saving with ``default_plan=1`` makes it the default, the
        cloud clears the flag on the others.

        A once run less than 20 min ahead raises
        :class:`BydStandbyScheduleError`; a daily or weekly one is saved
        but skips today, which only the returned list's ``message`` says.
        """
        saved = await self._authed_call(
            _standby_api.save_standby_plan,
            vin,
            plan,
            schedule if schedule is not None else plan.schedule,
        )
        plans = await self.get_standby_plans(vin)
        return plans.model_copy(update={"message": saved.get("message") or None})

    async def create_standby_plan(
        self,
        vin: str,
        name: str,
        commands: Sequence[StandbyPlanCommand],
        *,
        schedule: StandbySchedule | None = None,
    ) -> StandbyPlan:
        """Create a user plan and return it.

        ``commands`` are what the plan does, eg copied from the preset
        plan.  It must include the A/C (``OPENAIR``); seats and steering
        wheel only go on top of it.  ``save`` doesn't return the new id,
        so it's picked out of the next ``list``.
        """
        if not any(command.command_type == COMMAND_CLIMATE for command in commands):
            raise ValueError("a plan needs an OPENAIR command")
        before = {plan.id for plan in (await self.get_standby_plans(vin)).plans}
        plan = StandbyPlan(
            plan_name=name,
            plan_type=PLAN_TYPE_USER,
            default_plan=0,
            commands=[command.model_copy(update={"command_id": None}) for command in commands],
        )
        await self._authed_call(
            _standby_api.save_standby_plan,
            vin,
            plan,
            schedule or StandbySchedule.off(),
        )
        after = await self.get_standby_plans(vin)
        created = [p for p in after.plans if p.id not in before]
        if len(created) != 1:
            raise BydError(f"could not find the created plan {name!r} in the plan list")
        return created[0]

    async def set_default_standby_plan(self, vin: str, plan_id: str) -> StandbyPlanList:
        """Make a plan the default, then return the fresh plans."""
        await self._authed_call(_standby_api.set_default_standby_plan, vin, plan_id)
        return await self.get_standby_plans(vin)

    async def delete_standby_plan(self, vin: str, plan_id: str) -> StandbyPlanList:
        """Delete a user plan, then return the fresh plans.

        The preset plan can't be deleted in the app; unschedule it with
        :meth:`save_standby_plan` instead.
        """
        await self._authed_call(_standby_api.delete_standby_plan, vin, plan_id)
        return await self.get_standby_plans(vin)

    async def run_standby_plan(
        self,
        vin: str,
        plan_id: str,
        *,
        poll_attempts: int = 10,
        poll_interval: float = 1.5,
    ) -> StandbyPlanRunResult:
        """Run a plan now, keeping its schedule.

        ``send-result`` goes from ``res`` 1 to 2 after about six seconds.
        A result still at ``1`` when polling gives up is returned as is,
        since the app itself stops polling there; other values raise.
        """

        trigger_dispatched = False

        def _mark_dispatched() -> None:
            nonlocal trigger_dispatched
            trigger_dispatched = True

        async def _call() -> StandbyPlanRunResult:
            result = await self._trigger_and_poll(
                vin=vin,
                trigger_endpoint=_standby_api.SEND_ENDPOINT,
                poll_endpoint=_standby_api.SEND_RESULT_ENDPOINT,
                fetch_fn=_standby_api.make_send_fetch_fn(plan_id),
                is_ready=_standby_api.is_send_ready,
                model_cls=StandbyPlanRunResult,
                label="StandbyPlanRun",
                mqtt_timeout=0,
                poll_attempts=poll_attempts,
                poll_interval=poll_interval,
                on_trigger_dispatched=_mark_dispatched,
            )
            if result.res is not None and result.res not in (1, 2):
                raise BydRemoteControlError(
                    f"standby plan run rejected by cloud (res={result.res}, message={result.message!r})",
                    code=str(result.res),
                    endpoint=_standby_api.SEND_RESULT_ENDPOINT,
                )
            return result.model_copy(update={"vin": vin})

        return await self._call_with_reauth(_call, retry_if=lambda: not trigger_dispatched)
