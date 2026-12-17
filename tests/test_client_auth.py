from datetime import datetime, timedelta, timezone

import httpx
from fastapi import FastAPI
from fastapi.security import HTTPAuthorizationCredentials

from bill_service.auth_helper import create_access_token, get_current_client
from bill_service.crypto_helper import encrypt_dict, get_search_token
from bill_service.database import main_db
from bill_service.routers import client_portal, client_shop_orders, linens
from bill_service.services.tag_identity import structured_linen_id


app = FastAPI()
app.include_router(client_portal.router)
app.include_router(client_shop_orders.router)
app.include_router(linens.router)
app.include_router(linens.client_router)


def client_token(*, client_type="HOTEL", client_name="Cinnamon Grand"):
    return create_access_token(
        {
            "user_id": "client-1",
            "auth_id": "front-desk",
            "user_name": "Front Desk",
            "role": "HOTEL_MANAGER" if client_type == "HOTEL" else "SHOP_ADMIN",
            "token_kind": "client",
            "client_scope": {
                "laundry_id": "lovelaundry",
                "client_type": client_type,
                "client_name": client_name,
            },
        }
    )


async def seed_client(
    *, client_type="HOTEL", status="active", hotel_id=None, role_id=None
):
    client_name = "Cinnamon Grand" if client_type == "HOTEL" else "Raman Stores"
    account = {
        "laundry_id": "lovelaundry",
        "client_type": client_type,
        "client_name": client_name,
        "auth_id": "front-desk",
        "user_name": "Front Desk",
        "role_id": role_id
        or ("HOTEL_MANAGER" if client_type == "HOTEL" else "SHOP_ADMIN"),
        "status": status,
    }
    if hotel_id:
        account["hotel_id"] = hotel_id
    await main_db.client_accounts_collection.insert_one(account)
    return client_name


async def seed_linen(*, hotel_id, hotel_code, client_name, sequence=1, status="IN_STOCK"):
    linen_id = structured_linen_id("BEDSHEET", "Single bedsheet", hotel_code, sequence)
    await main_db.linens_collection.insert_one(
        {
            "laundry_id": "lovelaundry",
            "hotel_id": hotel_id,
            "hotel_code": hotel_code,
            "client_name": client_name,
            "client_name_search": get_search_token(client_name),
            "linen_id": linen_id,
            "category": "BEDSHEET",
            "item_type": "Single bedsheet",
            "status": status,
            "condition": "GOOD",
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
        }
    )
    return linen_id


async def seed_gate_pass(*, hotel, status="RECEIVED", number="GP-1"):
    doc = {
        "laundry_id": "lovelaundry",
        "gate_pass_number": number,
        "client_name": hotel,
        "client_name_search": get_search_token(hotel),
        "receiving_date": "2026-01-01T00:00:00+00:00",
        "received_by": "Driver",
        "status": status,
        "items": [],
        "notes": "",
    }
    result = await main_db.gatepasses_collection.insert_one(
        encrypt_dict(doc, client_portal.GP_SENSITIVE)
    )
    return str(result.inserted_id)


async def seed_delivery(*, hotel, status="DELIVERED"):
    doc = {
        "laundry_id": "lovelaundry",
        "gate_pass_id": "gp-1",
        "source_gate_pass_ids": ["gp-1"],
        "client_name": hotel,
        "client_name_search": get_search_token(hotel),
        "delivery_date": "2026-01-02T00:00:00+00:00",
        "delivered_by": "Driver",
        "received_by": "Housekeeping",
        "items": [],
        "status": status,
        "corrections": [],
    }
    result = await main_db.deliveries_collection.insert_one(
        encrypt_dict(doc, client_portal.DELIVERY_SENSITIVE)
    )
    return str(result.inserted_id)


async def seed_linen_event(
    *,
    linen_id,
    hotel_id="hotel-a",
    gate_pass_id=None,
    gate_pass_number=None,
    delivery_id=None,
    action="linen_out",
    timestamp=None,
):
    event = {
        "laundry_id": "lovelaundry",
        "hotel_id": hotel_id,
        "actor_side": "HOTEL",
        "actor_id": "client-1",
        "linen_id": linen_id,
        "action": action,
        "from_status": "IN_STOCK",
        "to_status": "COLLECTED",
        "location": None,
        "user": "Front Desk",
        "related_order": None,
        "notes": None,
        "timestamp": timestamp or datetime.now(timezone.utc),
    }
    if gate_pass_id is not None:
        event["gate_pass_id"] = gate_pass_id
    if gate_pass_number is not None:
        event["gate_pass_number"] = gate_pass_number
    if delivery_id is not None:
        event["delivery_id"] = delivery_id
    await main_db.linen_events_collection.insert_one(event)


async def request(method, path, token, payload=None):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        return await client.request(
            method,
            path,
            headers={"Authorization": f"Bearer {token}"},
            json=payload,
        )


async def test_hotel_client_token_reaches_client_portal_routes(mocked_db):
    await seed_client()

    response = await request("GET", "/client-portal/summary", client_token())

    assert response.status_code == 200


async def test_client_scope_is_reloaded_from_the_live_account(mocked_db):
    await seed_client()
    token = create_access_token(
        {
            "auth_id": "front-desk",
            "token_kind": "client",
            "client_scope": {
                "laundry_id": "lovelaundry",
                "client_type": "HOTEL",
                "client_name": "Stale hotel name",
            },
        }
    )

    session = await get_current_client(
        HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
    )

    assert session["client_scope"]["client_name"] == "Cinnamon Grand"


async def test_disabled_client_is_rejected_at_the_portal_boundary(mocked_db):
    await seed_client(status="suspended")

    response = await request("GET", "/client-portal/summary", client_token())

    assert response.status_code == 403


async def test_client_account_with_platform_role_cannot_scan_as_platform(mocked_db):
    await seed_client(hotel_id="hotel-a", role_id="PLATFORM_ADMIN")
    linen_code = await seed_linen(
        hotel_id="hotel-a",
        hotel_code="CG",
        client_name="Cinnamon Grand",
        status="AT_LAUNDRY",
    )

    response = await request(
        "POST",
        f"/client-portal/linens/{linen_code}/scan",
        client_token(),
        {"action": "start_wash"},
    )

    assert response.status_code == 403
    linen = await main_db.linens_collection.find_one({"linen_id": linen_code})
    assert linen["status"] == "AT_LAUNDRY"
    assert await main_db.linen_events_collection.count_documents(
        {"linen_id": linen_code}
    ) == 0


async def test_shop_portal_dependency_preserves_scope_for_order_reads(mocked_db):
    await seed_client(client_type="SHOP")

    response = await request(
        "GET",
        "/client-portal/shop/orders",
        client_token(client_type="SHOP", client_name="Raman Stores"),
    )

    assert response.status_code == 200
    assert response.json() == {"total": 0, "items": []}


async def test_shop_statement_route_is_reachable_for_a_shop_token(mocked_db):
    await seed_client(client_type="SHOP")

    response = await request(
        "GET",
        "/client-portal/shop/statement",
        client_token(client_type="SHOP", client_name="Raman Stores"),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["shop"] == "Raman Stores"
    assert body["bills"] == [] and body["payments"] == []
    assert body["opening_balance"] == body["closing_balance"] == 0.0


async def test_shop_statement_route_rejects_a_hotel_token(mocked_db):
    await seed_client()

    response = await request("GET", "/client-portal/shop/statement", client_token())

    assert response.status_code == 403


async def test_client_token_remains_rejected_by_staff_linen_routes(mocked_db):
    await seed_client()

    response = await request("GET", "/linens", client_token())

    assert response.status_code == 403


async def test_hotel_linen_list_is_scoped_to_its_hotel_and_laundry(mocked_db):
    await seed_client(hotel_id="hotel-a")
    own_code = await seed_linen(
        hotel_id="hotel-a",
        hotel_code="CG",
        client_name="Cinnamon Grand",
    )
    await seed_linen(
        hotel_id="hotel-b",
        hotel_code="GF",
        client_name="Galle Face Hotel",
    )

    response = await request("GET", "/client-portal/linens", client_token())

    assert response.status_code == 200
    assert [row["linen_id"] for row in response.json()["items"]] == [own_code]


async def test_hotel_can_record_linen_out_and_read_its_audit_history(mocked_db):
    await seed_client(hotel_id="hotel-a")
    linen_code = await seed_linen(
        hotel_id="hotel-a",
        hotel_code="CG",
        client_name="Cinnamon Grand",
    )

    response = await request(
        "POST",
        f"/client-portal/linens/{linen_code}/scan",
        client_token(),
        {"action": "linen_out"},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "COLLECTED"

    linen_event = await main_db.linen_events_collection.find_one(
        {"linen_id": linen_code}
    )
    assert linen_event["actor_side"] == "HOTEL"
    assert linen_event["action"] == "collect"

    audit_event = await main_db.audit_collection.find_one(
        {"action": "scan:collect", "details.linen_id": linen_code}
    )
    assert audit_event is not None

    history = await request(
        "GET",
        f"/client-portal/linens/{linen_code}/events",
        client_token(),
    )
    assert history.status_code == 200
    assert history.json()["items"][0]["action"] == "collect"


async def test_hotel_cannot_scan_another_hotel_or_run_laundry_processing(mocked_db):
    await seed_client(hotel_id="hotel-a")
    foreign_code = await seed_linen(
        hotel_id="hotel-b",
        hotel_code="GF",
        client_name="Galle Face Hotel",
    )

    foreign_response = await request(
        "POST",
        f"/client-portal/linens/{foreign_code}/scan",
        client_token(),
        {"action": "linen_out"},
    )
    assert foreign_response.status_code == 404

    own_code = await seed_linen(
        hotel_id="hotel-a",
        hotel_code="CG",
        client_name="Cinnamon Grand",
        sequence=2,
    )
    laundry_action = await request(
        "POST",
        f"/client-portal/linens/{own_code}/scan",
        client_token(),
        {"action": "receive"},
    )
    assert laundry_action.status_code == 403
    own_linen = await main_db.linens_collection.find_one({"linen_id": own_code})
    assert own_linen["status"] == "IN_STOCK"


async def test_hotel_portal_resolves_legacy_printed_tag_codes(mocked_db):
    """Labels printed before checksummed tags still scan for the owning hotel."""
    await seed_client(hotel_id="hotel-a")
    await main_db.linens_collection.insert_one(
        {
            "laundry_id": "lovelaundry",
            "hotel_id": "hotel-a",
            "client_name": "Cinnamon Grand",
            "client_name_search": get_search_token("Cinnamon Grand"),
            "linen_id": "LL-0001",
            "category": "BEDSHEET",
            "item_type": "Single bedsheet",
            "status": "IN_STOCK",
            "condition": "GOOD",
        }
    )

    lookup = await request("GET", "/client-portal/linens/LL-0001", client_token())
    assert lookup.status_code == 200
    assert lookup.json()["linen_id"] == "LL-0001"

    scan = await request(
        "POST",
        "/client-portal/linens/LL-0001/scan",
        client_token(),
        {"action": "linen_out"},
    )
    assert scan.status_code == 200
    assert scan.json()["status"] == "COLLECTED"


async def test_hotel_portal_still_rejects_unrecognised_tag_shapes(mocked_db):
    await seed_client(hotel_id="hotel-a")

    response = await request("GET", "/client-portal/linens/NOT-A-TAG", client_token())

    assert response.status_code == 400


async def test_hotel_scan_attaches_a_gate_pass_and_reads_it_back(mocked_db):
    """Outbound scan: the collection gate pass rides on the custody event."""
    await seed_client()
    gate_pass_id = await seed_gate_pass(hotel="Cinnamon Grand", number="GP-100")
    linen_code = await seed_linen(
        hotel_id="hotel-a",
        hotel_code="CG",
        client_name="Cinnamon Grand",
    )

    response = await request(
        "POST",
        f"/client-portal/linens/{linen_code}/scan",
        client_token(),
        {"action": "linen_out", "gate_pass_id": gate_pass_id},
    )

    assert response.status_code == 200
    assert response.json()["last_gate_pass_id"] == gate_pass_id

    stored = await main_db.linen_events_collection.find_one({"linen_id": linen_code})
    assert stored["gate_pass_id"] == gate_pass_id
    assert stored["gate_pass_number"] == "GP-100"

    history = await request(
        "GET",
        f"/client-portal/linens/{linen_code}/events",
        client_token(),
    )
    assert history.status_code == 200
    event = history.json()["items"][0]
    assert event["gate_pass_id"] == gate_pass_id
    assert event["gate_pass_number"] == "GP-100"


async def test_hotel_scan_refuses_another_hotels_gate_pass(mocked_db):
    await seed_client()
    foreign_gate_pass = await seed_gate_pass(hotel="Galle Face Hotel", number="GF-1")
    linen_code = await seed_linen(
        hotel_id="hotel-a",
        hotel_code="CG",
        client_name="Cinnamon Grand",
    )

    response = await request(
        "POST",
        f"/client-portal/linens/{linen_code}/scan",
        client_token(),
        {"action": "linen_out", "gate_pass_id": foreign_gate_pass},
    )

    assert response.status_code == 404
    linen = await main_db.linens_collection.find_one({"linen_id": linen_code})
    assert linen["status"] == "IN_STOCK"
    assert (
        await main_db.linen_events_collection.count_documents(
            {"linen_id": linen_code}
        )
        == 0
    )


async def test_hotel_scan_refuses_a_cancelled_gate_pass(mocked_db):
    await seed_client()
    cancelled = await seed_gate_pass(
        hotel="Cinnamon Grand", number="GP-CANCELLED", status="CANCELLED"
    )
    linen_code = await seed_linen(
        hotel_id="hotel-a",
        hotel_code="CG",
        client_name="Cinnamon Grand",
    )

    response = await request(
        "POST",
        f"/client-portal/linens/{linen_code}/scan",
        client_token(),
        {"action": "linen_out", "gate_pass_id": cancelled},
    )

    assert response.status_code == 400
    linen = await main_db.linens_collection.find_one({"linen_id": linen_code})
    assert linen["status"] == "IN_STOCK"


async def test_hotel_scan_rejects_a_malformed_reference(mocked_db):
    await seed_client()
    linen_code = await seed_linen(
        hotel_id="hotel-a",
        hotel_code="CG",
        client_name="Cinnamon Grand",
    )

    response = await request(
        "POST",
        f"/client-portal/linens/{linen_code}/scan",
        client_token(),
        {"action": "linen_out", "gate_pass_id": "not-an-object-id"},
    )

    assert response.status_code == 400


async def test_hotel_receipt_scan_attaches_the_delivery(mocked_db):
    await seed_client()
    delivery_id = await seed_delivery(hotel="Cinnamon Grand")
    linen_code = await seed_linen(
        hotel_id="hotel-a",
        hotel_code="CG",
        client_name="Cinnamon Grand",
        status="DELIVERED",
    )

    response = await request(
        "POST",
        f"/client-portal/linens/{linen_code}/scan",
        client_token(),
        {"action": "confirm_receipt", "delivery_id": delivery_id},
    )

    assert response.status_code == 200
    assert response.json()["last_delivery_id"] == delivery_id

    history = await request(
        "GET",
        f"/client-portal/linens/{linen_code}/events",
        client_token(),
    )
    assert history.status_code == 200
    assert history.json()["items"][0]["delivery_id"] == delivery_id


async def test_hotel_scan_without_references_keeps_the_plain_event(mocked_db):
    await seed_client()
    linen_code = await seed_linen(
        hotel_id="hotel-a",
        hotel_code="CG",
        client_name="Cinnamon Grand",
    )

    response = await request(
        "POST",
        f"/client-portal/linens/{linen_code}/scan",
        client_token(),
        {"action": "linen_out"},
    )

    assert response.status_code == 200
    assert "last_gate_pass_id" not in response.json()
    event = await main_db.linen_events_collection.find_one({"linen_id": linen_code})
    assert "gate_pass_id" not in event
    assert "delivery_id" not in event


async def test_linen_handoffs_list_only_the_hotels_gate_pass_events(mocked_db):
    """The reverse link: from a gate pass, see the tags scanned against it."""
    await seed_client(hotel_id="hotel-a")
    own_pass = await seed_gate_pass(hotel="Cinnamon Grand", number="GP-100")
    other_pass = await seed_gate_pass(hotel="Cinnamon Grand", number="GP-200")
    foreign_pass = await seed_gate_pass(hotel="Galle Face Hotel", number="GF-1")
    now = datetime.now(timezone.utc)
    await seed_linen_event(
        linen_id="BSG-A0001XL",
        hotel_id="hotel-a",
        gate_pass_id=own_pass,
        gate_pass_number="GP-100",
        timestamp=now - timedelta(minutes=5),
    )
    await seed_linen_event(
        linen_id="BSG-A0002XT",
        hotel_id="hotel-a",
        gate_pass_id=own_pass,
        gate_pass_number="GP-100",
        action="confirm_receipt",
        timestamp=now,
    )
    await seed_linen_event(
        linen_id="BSG-A0003XT",
        hotel_id="hotel-a",
        gate_pass_id=other_pass,
        gate_pass_number="GP-200",
    )
    await seed_linen_event(
        linen_id="BSG-B0001XL",
        hotel_id="hotel-b",
        gate_pass_id=foreign_pass,
        gate_pass_number="GF-1",
    )

    response = await request(
        "GET",
        f"/client-portal/linen-handoffs?gate_pass_id={own_pass}",
        client_token(),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 2
    assert [item["linen_id"] for item in body["items"]] == [
        "BSG-A0002XT",
        "BSG-A0001XL",
    ]
    newest = body["items"][0]
    assert newest["id"]
    assert newest["action"] == "confirm_receipt"
    assert newest["from_status"] == "IN_STOCK"
    assert newest["to_status"] == "COLLECTED"
    assert newest["gate_pass_id"] == own_pass
    assert newest["gate_pass_number"] == "GP-100"
    assert newest["user"] == "Front Desk"
    assert newest["actor_side"] == "HOTEL"

    # Another hotel's gate pass id never reaches the caller, even when asked for.
    foreign = await request(
        "GET",
        f"/client-portal/linen-handoffs?gate_pass_id={foreign_pass}",
        client_token(),
    )
    assert foreign.status_code == 200
    assert foreign.json()["items"] == []


async def test_linen_handoffs_filter_by_delivery(mocked_db):
    await seed_client(hotel_id="hotel-a")
    delivery = await seed_delivery(hotel="Cinnamon Grand")
    other_delivery = await seed_delivery(hotel="Cinnamon Grand")
    await seed_linen_event(
        linen_id="BSG-A0001XL",
        hotel_id="hotel-a",
        delivery_id=delivery,
        action="confirm_receipt",
    )
    await seed_linen_event(
        linen_id="BSG-A0002XT",
        hotel_id="hotel-a",
        delivery_id=other_delivery,
        action="confirm_receipt",
    )

    response = await request(
        "GET",
        f"/client-portal/linen-handoffs?delivery_id={delivery}",
        client_token(),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 1
    assert [item["delivery_id"] for item in body["items"]] == [delivery]
    assert body["items"][0]["linen_id"] == "BSG-A0001XL"


async def test_linen_handoffs_require_a_reference(mocked_db):
    await seed_client()

    response = await request(
        "GET", "/client-portal/linen-handoffs", client_token()
    )

    assert response.status_code == 400
