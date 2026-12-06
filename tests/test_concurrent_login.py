"""Concurrent logins must not leak an untracked MQTT runtime (#116).

Two reads that find the session expired at the same time used to log in
twice. Both passed the ``_mqtt_runtime is None`` check before either
assigned it, so the first runtime kept running with stale credentials,
was refused by the broker forever and drove a re-login every 2 minutes.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

import pybyd.client as client_mod
from pybyd.client import BydClient
from pybyd.config import BydConfig


class _FakeRuntime:
    instances: list[_FakeRuntime] = []

    def __init__(self, **kwargs: Any) -> None:
        self.callbacks = kwargs
        self.running = False
        self.stopped = False
        _FakeRuntime.instances.append(self)

    @property
    def is_running(self) -> bool:
        return self.running

    def start(self, _bootstrap: Any) -> None:
        self.running = True

    def stop(self) -> None:
        self.running = False
        self.stopped = True

    def update_decrypt_key(self, _key: str) -> None:
        pass


class _Transport:
    server_time_offset_ms = 0

    def __init__(self) -> None:
        self.logins = 0

    async def post_secure(self, _endpoint: str, _outer: Any) -> dict[str, Any]:
        self.logins += 1
        await asyncio.sleep(0)  # let the other caller in, as real I/O would
        return {}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> tuple[BydClient, _Transport]:
    _FakeRuntime.instances = []
    token = SimpleNamespace(user_id="u", sign_token="s", encry_token="e", refresh_token="r")

    async def _bootstrap(*_args: Any) -> object:
        await asyncio.sleep(0)
        return object()

    monkeypatch.setattr(client_mod, "build_login_request", lambda *_a: {})
    monkeypatch.setattr(client_mod, "parse_login_response", lambda *_a: token)
    monkeypatch.setattr(client_mod, "fetch_mqtt_bootstrap", _bootstrap)
    monkeypatch.setattr(client_mod, "BydMqttRuntime", _FakeRuntime)
    c = BydClient(BydConfig(username="user@example.invalid", password="unused"))
    transport = _Transport()
    c._transport = transport  # type: ignore[assignment]
    return c, transport


def _running() -> list[_FakeRuntime]:
    return [r for r in _FakeRuntime.instances if r.running]


@pytest.mark.asyncio
async def test_concurrent_ensure_session_logs_in_once(client: tuple[BydClient, _Transport]) -> None:
    c, transport = client
    await asyncio.gather(c.ensure_session(), c.ensure_session(), c.ensure_session())
    assert transport.logins == 1
    assert _running() == [c._mqtt_runtime]


@pytest.mark.asyncio
async def test_concurrent_logins_leave_one_runtime(client: tuple[BydClient, _Transport]) -> None:
    c, transport = client
    await asyncio.gather(c.ensure_session(), c.login())
    assert transport.logins == 2
    assert _running() == [c._mqtt_runtime]


@pytest.mark.asyncio
async def test_untracked_runtime_callbacks_are_dropped(client: tuple[BydClient, _Transport]) -> None:
    c, _ = client
    await c.login()
    old = c._mqtt_runtime
    await c.login()
    assert isinstance(old, _FakeRuntime)
    old.running = True  # pretend it survived, as the orphan in #116 did
    refused: list[int] = []
    c._on_mqtt_connack_refused = refused.append  # type: ignore[method-assign]

    old.callbacks["on_connack_refused"](720)
    await asyncio.sleep(0.05)  # stop() runs in the executor

    assert refused == []
    assert old.stopped
    c._mqtt_runtime.callbacks["on_connack_refused"](3)  # type: ignore[union-attr]
    assert refused == [3]
