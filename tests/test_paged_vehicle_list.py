"""Fall back to the paged vehicle list when the full one times out (#133)."""

from __future__ import annotations

from typing import Any

import pytest

from pybyd import BydApiError, BydClient, BydConfig, BydSessionExpiredError
from pybyd._api import vehicle as vehicle_api
from pybyd.models.vehicle import EnergyType
from pybyd.session import Session

FULL = "/app/account/getAllListByUserId"
PAGED = "/app/vehicle/getPaginatedVehicleListByUserId"


def _car(n: int, total: int, **extra: Any) -> dict[str, Any]:
    return {"vin": f"TESTVIN{n:010d}", "modelName": "SEAL", "empowerType": 2, "totalVehicle": total, **extra}


class FakeCloud:
    """Answers ``post_token_json`` with a full list result and *total* paged cars."""

    def __init__(self, total: int, *, cap: int | None = None) -> None:
        self.total = total
        self.cap = cap
        self.full: Any = BydApiError("Service exception", code="1001", endpoint=FULL)
        self.full_seconds = 32.0
        self.paged_error: BydApiError | None = None
        self.now = 1000.0
        self.page_sizes: list[Any] = []

    async def post(self, *, endpoint: str, inner: dict[str, str], **_: Any) -> Any:
        if endpoint == FULL:
            self.now += self.full_seconds
            if isinstance(self.full, Exception):
                raise self.full
            return self.full
        assert endpoint == PAGED
        self.page_sizes.append(inner["pageSize"])
        if self.paged_error is not None:
            raise self.paged_error
        count = min(self.total, int(inner["pageSize"]), self.cap or self.total)
        return [_car(n, self.total) for n in range(count)]


def _client(cloud: FakeCloud, monkeypatch: pytest.MonkeyPatch) -> BydClient:
    client = BydClient(BydConfig(username="u", password="p", mqtt_enabled=False))
    client._session = Session(user_id="u1", sign_token="a" * 32, encry_token="b" * 32)
    client._transport = object()  # type: ignore[assignment]

    async def _ensure_session() -> Session:
        assert client._session is not None
        return client._session

    monkeypatch.setattr(client, "ensure_session", _ensure_session)
    monkeypatch.setattr(client, "invalidate_session", lambda: None)
    monkeypatch.setattr(vehicle_api, "post_token_json", cloud.post)
    monkeypatch.setattr("pybyd.client.time.monotonic", lambda: cloud.now)
    return client


async def test_timed_out_list_falls_back_to_paged(monkeypatch: pytest.MonkeyPatch) -> None:
    cloud = FakeCloud(121)
    vehicles = await _client(cloud, monkeypatch).get_vehicles()
    assert len({v.vin for v in vehicles}) == 121
    assert cloud.page_sizes == ["150"]


async def test_page_size_grows_to_the_account_total(monkeypatch: pytest.MonkeyPatch) -> None:
    cloud = FakeCloud(180)
    assert len(await _client(cloud, monkeypatch).get_vehicles()) == 180
    assert cloud.page_sizes == ["150", "180"]


async def test_quick_1001_is_not_a_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    cloud = FakeCloud(2)
    cloud.full_seconds = 1.0
    with pytest.raises(BydApiError) as exc_info:
        await _client(cloud, monkeypatch).get_vehicles()
    assert exc_info.value is cloud.full
    assert cloud.page_sizes == []


async def test_other_slow_errors_do_not_fall_back(monkeypatch: pytest.MonkeyPatch) -> None:
    cloud = FakeCloud(121)
    cloud.full = BydApiError("data error", code="1005", endpoint=FULL)
    with pytest.raises(BydApiError) as exc_info:
        await _client(cloud, monkeypatch).get_vehicles()
    assert exc_info.value is cloud.full
    assert cloud.page_sizes == []


@pytest.mark.parametrize(("total", "cap"), [(180, 100), (121, 100), (0, None)])
async def test_incomplete_paged_list_raises_the_first_error(
    total: int, cap: int | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud = FakeCloud(total, cap=cap)
    with pytest.raises(BydApiError) as exc_info:
        await _client(cloud, monkeypatch).get_vehicles()
    assert exc_info.value is cloud.full


async def test_refused_paged_list_raises_the_first_error(monkeypatch: pytest.MonkeyPatch) -> None:
    cloud = FakeCloud(121)
    cloud.paged_error = BydApiError("refused", code="1007", endpoint=PAGED)
    with pytest.raises(BydApiError) as exc_info:
        await _client(cloud, monkeypatch).get_vehicles()
    assert exc_info.value is cloud.full


async def test_dead_session_is_reported_as_such(monkeypatch: pytest.MonkeyPatch) -> None:
    cloud = FakeCloud(121)
    cloud.paged_error = BydSessionExpiredError("kicked", code="1011", endpoint=PAGED)
    with pytest.raises(BydSessionExpiredError):
        await _client(cloud, monkeypatch).get_vehicles()


async def test_fallback_keeps_details_from_an_earlier_full_list(monkeypatch: pytest.MonkeyPatch) -> None:
    cloud = FakeCloud(1)
    timeout = cloud.full
    cloud.full = [_car(0, 1, modelName="OLD", energyType="2", vehicleFunLearnInfo={"otaUpgrade": 1})]
    client = _client(cloud, monkeypatch)
    await client.get_vehicles()
    cloud.full = timeout
    # twice, so a merged entry survives the next fallback aswell
    for _ in range(2):
        (car,) = await client.get_vehicles()
        assert car.energy_type is EnergyType.HYBRID
        assert car.ota_upgrade_supported
        assert car.model_name == "SEAL"
