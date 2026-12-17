"""Staff linen handoffs: linens scanned against a gate pass or delivery.

The hotel portal reads the same journal through
``/client-portal/linen-handoffs``; both endpoints share the helpers in
``linens_common`` so the item shape and the tenant bound cannot drift.
"""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from bill_service.routers import linens

from conftest import LAUNDRY_A, LAUNDRY_B, tenant_user


def _user(laundry_id=LAUNDRY_A):
    return tenant_user("handoff-user", laundry_id, "ADMIN")


def _event(
    linen_id,
    *,
    laundry_id=LAUNDRY_A,
    gate_pass_id=None,
    delivery_id=None,
    action="linen_out",
    timestamp=None,
    user="Front Desk",
):
    event = {
        "laundry_id": laundry_id,
        "linen_id": linen_id,
        "action": action,
        "from_status": "IN_STOCK",
        "to_status": "COLLECTED",
        "user": user,
        "actor_side": "HOTEL",
        "timestamp": timestamp or datetime.now(timezone.utc),
    }
    if gate_pass_id is not None:
        event["gate_pass_id"] = gate_pass_id
        event["gate_pass_number"] = f"GP-{gate_pass_id}"
    if delivery_id is not None:
        event["delivery_id"] = delivery_id
    return event


async def _seed(mocked_db, *events):
    if events:
        await mocked_db["linen_events_collection"].insert_many(list(events))


async def _list(**overrides):
    kwargs = dict(
        gate_pass_id=None,
        delivery_id=None,
        skip=0,
        limit=50,
        current_user=_user(),
    )
    kwargs.update(overrides)
    return await linens.list_linen_handoffs(**kwargs)


async def test_owning_laundry_sees_its_gate_pass_events_newest_first(mocked_db):
    now = datetime.now(timezone.utc)
    await _seed(
        mocked_db,
        _event("BSG-A0001XL", gate_pass_id="gp-1", timestamp=now - timedelta(minutes=5)),
        _event("BSG-A0002XT", gate_pass_id="gp-1", action="confirm_receipt", timestamp=now),
        _event("BSG-A0003XT", gate_pass_id="gp-2"),
        _event("BSG-B0001XL", laundry_id=LAUNDRY_B, gate_pass_id="gp-1"),
    )

    page = await _list(gate_pass_id="gp-1")

    assert page["total"] == 2
    assert [item["linen_id"] for item in page["items"]] == [
        "BSG-A0002XT",
        "BSG-A0001XL",
    ]
    newest = page["items"][0]
    assert newest["id"]
    assert newest["action"] == "confirm_receipt"
    assert newest["from_status"] == "IN_STOCK"
    assert newest["to_status"] == "COLLECTED"
    assert newest["user"] == "Front Desk"
    assert newest["gate_pass_id"] == "gp-1"
    assert newest["gate_pass_number"] == "GP-gp-1"
    assert newest["timestamp"]


async def test_other_laundry_does_not_see_the_events(mocked_db):
    await _seed(mocked_db, _event("BSG-A0001XL", gate_pass_id="gp-1"))

    page = await _list(gate_pass_id="gp-1", current_user=_user(LAUNDRY_B))

    assert page["total"] == 0
    assert page["items"] == []


async def test_filters_by_delivery_and_combines_references(mocked_db):
    await _seed(
        mocked_db,
        _event("BSG-A0001XL", gate_pass_id="gp-1"),
        _event("BSG-A0002XT", delivery_id="dl-1"),
        _event("BSG-A0003XT", delivery_id="dl-2"),
    )

    by_delivery = await _list(delivery_id="dl-1")
    assert [item["linen_id"] for item in by_delivery["items"]] == ["BSG-A0002XT"]
    assert by_delivery["items"][0]["delivery_id"] == "dl-1"

    both = await _list(gate_pass_id="gp-1", delivery_id="dl-1")
    assert both["total"] == 2
    assert {item["linen_id"] for item in both["items"]} == {
        "BSG-A0001XL",
        "BSG-A0002XT",
    }


async def test_pages_with_skip_and_limit(mocked_db):
    now = datetime.now(timezone.utc)
    await _seed(
        mocked_db,
        *[
            _event(
                f"BSG-A000{index}XL",
                gate_pass_id="gp-1",
                timestamp=now + timedelta(minutes=index),
            )
            for index in range(3)
        ],
    )

    page = await _list(gate_pass_id="gp-1", skip=1, limit=1)

    assert page["total"] == 3
    assert page["skip"] == 1
    assert page["limit"] == 1
    assert [item["linen_id"] for item in page["items"]] == ["BSG-A0001XL"]


async def test_missing_reference_is_a_400(mocked_db):
    with pytest.raises(HTTPException) as err:
        await _list()

    assert err.value.status_code == 400
    assert "gate_pass_id or delivery_id" in err.value.detail


def test_http_route_is_not_shadowed_by_the_linen_id_route(mocked_db):
    """`/linens/handoffs` must hit the handoff handler, not `/{doc_id}`."""
    from fastapi.testclient import TestClient

    from bill_service.auth_helper import get_current_user
    from bill_service.main import app

    app.dependency_overrides[get_current_user] = lambda: _user()
    try:
        response = TestClient(app).get("/linens/handoffs")
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 400
    assert response.json()["detail"] == "gate_pass_id or delivery_id is required"
