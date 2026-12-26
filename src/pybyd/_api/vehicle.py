"""Vehicle list endpoints.

Endpoints:
  - /app/account/getAllListByUserId
  - /app/vehicle/getPaginatedVehicleListByUserId
"""

from __future__ import annotations

from typing import Any

from pybyd._api._common import ENDPOINT_NOT_SUPPORTED_CODES, build_inner_base, post_token_json
from pybyd._transport import Transport
from pybyd.config import BydConfig
from pybyd.exceptions import BydApiError
from pybyd.models.vehicle import EmpowerDetail, Vehicle
from pybyd.session import Session

_ENDPOINT = "/app/account/getAllListByUserId"
_PAGED_ENDPOINT = "/app/vehicle/getPaginatedVehicleListByUserId"
# Largest size seen working. The page number field is unknown, so one request
# has to cover the whole list (#133).
_PAGE_SIZE = 150
_EMPOWER_DETAIL_ENDPOINT = "/vehicle/empower/query/empowerDetailByVin"


async def fetch_vehicle_list(
    config: BydConfig,
    session: Session,
    transport: Transport,
) -> list[Vehicle]:
    """Fetch all vehicles associated with the authenticated user."""
    inner = build_inner_base(config)
    decoded = await post_token_json(
        endpoint=_ENDPOINT,
        config=config,
        session=session,
        transport=transport,
        inner=inner,
    )
    items = decoded if isinstance(decoded, list) else []
    return [Vehicle.model_validate(item) for item in items]


async def fetch_paged_vehicle_list(
    config: BydConfig,
    session: Session,
    transport: Transport,
) -> list[Vehicle]:
    """Fetch the vehicle list from the faster paged endpoint.

    The entries carry fewer fields than :func:`fetch_vehicle_list`, eg no
    ``energyType``, ``empowerId`` or ``vehicleFunLearnInfo``. Raises
    :class:`BydApiError` rather than return an incomplete list.
    """
    page_size = _PAGE_SIZE
    while True:
        inner = build_inner_base(config)
        inner["pageSize"] = str(page_size)
        decoded = await post_token_json(
            endpoint=_PAGED_ENDPOINT,
            config=config,
            session=session,
            transport=transport,
            inner=inner,
        )
        items = decoded if isinstance(decoded, list) else []
        # the account total is repeated on every car
        total = int(items[0].get("totalVehicle") or 0) if items else 0
        if items and len(items) >= total:
            return [Vehicle.model_validate(item) for item in items]
        if total <= page_size:
            raise BydApiError(
                f"{_PAGED_ENDPOINT} returned {len(items)} of {total} vehicles",
                code="incomplete_list",
                endpoint=_PAGED_ENDPOINT,
            )
        page_size = total


async def fetch_empower_detail_by_vin(
    config: BydConfig,
    session: Session,
    transport: Transport,
    vin: str,
    *,
    empower_id: int,
) -> EmpowerDetail:
    """Fetch granular guest authorization details for a shared vehicle."""
    inner = build_inner_base(config, vin=vin)
    inner["empowerId"] = str(empower_id)
    decoded = await post_token_json(
        endpoint=_EMPOWER_DETAIL_ENDPOINT,
        config=config,
        session=session,
        transport=transport,
        inner=inner,
        vin=vin,
        not_supported_codes=ENDPOINT_NOT_SUPPORTED_CODES,
    )
    payload: dict[str, Any] = decoded if isinstance(decoded, dict) else {}
    raw_data = payload.get("data")
    data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
    merged = {
        "vin": vin,
        **data,
        "empowerControlPwdStatus": bool(payload.get("empowerControlPwdStatus", False)),
        "raw": payload,
    }
    return EmpowerDetail.model_validate(merged)
