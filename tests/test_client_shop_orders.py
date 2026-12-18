"""Shop-raised orders and the laundry's confirmation of receipt.

A shop order is an ordinary gate pass in DRAFT: the shop states what it is
sending (client_qty), the laundry counts what arrived (received_qty), and the
existing DRAFT -> RECEIVED transition is what closes the gap. These tests pin
that sequence and the isolation around it.
"""
from datetime import datetime, timezone

import pytest
from bson import ObjectId
from mongomock_motor import AsyncMongoMockClient
from starlette.requests import Request

from bill_service.crypto_helper import encrypt_dict, get_search_token
from bill_service.database import connection_manager, main_db
from bill_service.models import GatePassCreate, GatePassItem
from bill_service.routers import client_shop_orders, gatepasses
from bill_service.routers.client_shop_orders import (
    resolve_shop_scope,
    ShopOrderCreate,
    ShopOrderLine,
    create_shop_order,
    get_shop_quotation_catalog,
    get_shop_bill,
    get_shop_order,
    list_shop_orders,
)
from bill_service.services import quotation_links

LAUNDRY = "lovelaundry"
OTHER_LAUNDRY = "rivalwash"
SHOP_A = "Raman Stores"
SHOP_B = "Perera Traders"


def shop_session(shop=SHOP_A, laundry=LAUNDRY, shop_id=None):
    client_scope = {
        "laundry_id": laundry,
        "client_name": shop,
        "client_type": "SHOP",
    }
    if shop_id:
        client_scope["shop_id"] = shop_id
    return {
        "auth_id": "raman",
        "user_name": shop,
        "role": "SHOP_ADMIN",
        "platform_admin": False,
        "token_kind": "client",
        "client_scope": client_scope,
    }


def hotel_session():
    session = shop_session()
    session["client_scope"]["client_type"] = "HOTEL"
    return session


def staff_session(laundry=LAUNDRY):
    return {
        "auth_id": "asha",
        "role": "ADMIN",
        "laundry_id": laundry,
        "laundries": [
            {"id": laundry, "name": "Love Laundry", "role": "ADMIN", "status": "ACTIVE"}
        ],
    }


def order_payload():
    return ShopOrderCreate(
        items=[
            ShopOrderLine(item_name="Bed sheet", quantity=40, unit="pcs"),
            ShopOrderLine(item_name="Bath towel", quantity=25, unit="pcs"),
        ],
        notes="Weekly collection",
    )


def order_request(idempotency_key):
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/client-portal/shop/orders",
            "headers": [(b"x-idempotency-key", idempotency_key.encode())],
        }
    )


async def test_shop_can_raise_an_order_that_starts_as_a_draft(mocked_db):
    created = await create_shop_order(order_payload(), session=shop_session())

    assert created["status"] == "DRAFT"
    assert created["pieces"] == 65
    assert created["line_count"] == 2
    # The shop's figure is what it sent; the laundry has counted nothing yet.
    assert all(line["received_qty"] == 0 for line in created["items"])

    doc = await main_db.gatepasses_collection.find_one({})
    assert doc["laundry_id"] == LAUNDRY
    assert doc["origin"]["kind"] == "shop_order"


async def test_retry_with_same_idempotency_key_replays_the_existing_order(mocked_db):
    first = await create_shop_order(
        order_payload(),
        session=shop_session(),
        request=order_request("shop-order-retry-1"),
    )
    retry = await create_shop_order(
        order_payload(),
        session=shop_session(),
        request=order_request("shop-order-retry-1"),
    )

    assert retry["id"] == first["id"]
    assert await main_db.gatepasses_collection.count_documents(
        {"origin.kind": "shop_order"}
    ) == 1


async def test_a_hotel_cannot_raise_a_shop_order(mocked_db):
    from fastapi import HTTPException

    # The side check lives in the route's dependency; calling the handler
    # directly would skip it, so the dependency itself is asserted here.
    with pytest.raises(HTTPException) as caught:
        resolve_shop_scope(hotel_session())
    assert caught.value.status_code == 403


async def test_laundry_confirms_receipt_and_the_shop_sees_it(mocked_db):
    created = await create_shop_order(order_payload(), session=shop_session())

    # The laundry side activates the draft, which is the existing guarded
    # transition — no bespoke "confirm" endpoint was invented for shops.
    await gatepasses.update_gate_pass_status(
        created["id"], status_update="RECEIVED", current_user=staff_session()
    )

    listing = await list_shop_orders(session=shop_session(), skip=0, limit=50)
    assert listing["total"] == 1
    assert listing["items"][0]["status"] == "RECEIVED"


async def test_one_shop_never_sees_another_shops_orders(mocked_db):
    await create_shop_order(order_payload(), session=shop_session(SHOP_A))
    await create_shop_order(order_payload(), session=shop_session(SHOP_B))

    mine = await list_shop_orders(session=shop_session(SHOP_A), skip=0, limit=50)
    assert mine["total"] == 1
    assert mine["items"][0]["status"] == "DRAFT"

    others = await list_shop_orders(session=shop_session(SHOP_B), skip=0, limit=50)
    assert others["total"] == 1
    assert others["items"][0]["id"] != mine["items"][0]["id"]


async def test_registry_identity_separates_same_named_shops(mocked_db):
    session_a = shop_session(SHOP_A, shop_id="shop-a")
    session_b = shop_session(SHOP_A, shop_id="shop-b")
    order_a = await create_shop_order(order_payload(), session=session_a)
    await create_shop_order(order_payload(), session=session_b)
    stored = await main_db.gatepasses_collection.find_one(
        {"_id": ObjectId(order_a["id"])}
    )
    assert stored["shop_id"] == "shop-a"

    mine = await list_shop_orders(
        session={"client_scope": resolve_shop_scope(session_a)["client_scope"]},
        skip=0,
        limit=50,
    )
    assert mine["total"] == 1
    assert mine["items"][0]["id"] == order_a["id"]

    from fastapi import HTTPException

    with pytest.raises(HTTPException) as caught:
        await get_shop_order(
            order_a["id"],
            session={"client_scope": resolve_shop_scope(session_b)["client_scope"]},
        )
    assert caught.value.status_code == 404


async def test_counter_gate_pass_cannot_assign_a_shop_registry_identity(mocked_db):
    payload = GatePassCreate(
        gate_pass_number="GP-UNTRUSTED-SHOP",
        client_name=SHOP_A,
        receiving_date=datetime.now(timezone.utc),
        received_by="staff",
        items=[GatePassItem(item_name="Bed sheet", client_qty=1, received_qty=0)],
        shop_id="shop-b",
    )

    from fastapi import HTTPException

    with pytest.raises(HTTPException) as caught:
        await gatepasses.create_gate_pass(payload, current_user=staff_session())

    assert caught.value.status_code == 400
    assert "assigned by the shop order workflow" in caught.value.detail


async def test_the_same_shop_name_at_another_laundry_is_separate(mocked_db):
    await create_shop_order(order_payload(), session=shop_session(SHOP_A, LAUNDRY))
    await create_shop_order(order_payload(), session=shop_session(SHOP_A, OTHER_LAUNDRY))

    here = await list_shop_orders(session=shop_session(SHOP_A, LAUNDRY), skip=0, limit=50)
    assert here["total"] == 1


async def test_another_shops_order_reads_as_not_found(mocked_db):
    from fastapi import HTTPException

    created = await create_shop_order(order_payload(), session=shop_session(SHOP_A))
    with pytest.raises(HTTPException) as caught:
        await get_shop_order(created["id"], session=shop_session(SHOP_B))
    assert caught.value.status_code == 404


async def test_shop_can_open_its_own_bill_only(mocked_db):
    from fastapi import HTTPException

    async def seed(shop, total):
        doc = {
            "laundry_id": LAUNDRY,
            "bill_number": f"SB-{shop[:3]}",
            "created_at": datetime.now(timezone.utc),
            "grand_total": total,
            "paid_amount": 0.0,
            "outstanding_amount": total,
            "payment_status": "PENDING",
            "status": "ISSUED",
            "items": [{"item_name": "Bed sheet", "quantity": 10}],
            "client_name": shop,
        }
        result = await main_db.shop_bills_collection.insert_one(
            encrypt_dict(doc, client_shop_orders.BILL_SENSITIVE)
        )
        return result.inserted_id

    mine = await seed(SHOP_A, 1200.0)
    await seed(SHOP_B, 9000.0)

    bill = await get_shop_bill(str(mine), session=shop_session(SHOP_A))
    assert bill["grand_total"] == 1200.0
    assert bill["balance"] == 1200.0

    with pytest.raises(HTTPException) as caught:
        await get_shop_bill(str(mine), session=shop_session(SHOP_B))
    assert caught.value.status_code == 404

async def test_owner_can_open_own_order(mocked_db):
    created = await create_shop_order(order_payload(), session=shop_session(SHOP_A))

    opened = await get_shop_order(created["id"], session=shop_session(SHOP_A))
    assert opened["id"] == created["id"]
    assert opened["status"] == "DRAFT"
    assert opened["pieces"] == 65


async def test_shop_quotation_catalog_is_scoped_to_laundry_and_registry_id(monkeypatch):
    client = AsyncMongoMockClient()
    collection = client["quotations_db"]["quotations"]
    quotation_ids = {
        "mine": ObjectId(),
        "other_shop": ObjectId(),
        "legacy": ObjectId(),
        "other_laundry": ObjectId(),
    }

    def quotation(quotation_id, shop_id, laundry_id=LAUNDRY):
        return {
            "_id": quotation_ids[quotation_id],
            "tag": "shop",
            "shop_id": shop_id,
            "laundry_id": laundry_id,
            "client_name": SHOP_A,
            "client_name_search": get_search_token(SHOP_A),
            "quotation_title": quotation_id,
            "line_items": [{"item_name": "Bed sheet", "unit_price": 125}],
        }

    await collection.insert_many(
        [
            quotation("mine", "shop-a"),
            quotation("other_shop", "shop-b"),
            quotation("other_laundry", "shop-a", OTHER_LAUNDRY),
            {
                **quotation("legacy", None),
                "shop_id": None,
            },
        ]
    )
    monkeypatch.setattr(quotation_links, "get_client", lambda _name: client)
    quotation_links._resolved_db_names.clear()

    found = await quotation_links.shop_quotation_documents(
        "shop-a", LAUNDRY, SHOP_A
    )
    assert [str(doc["_id"]) for doc in found] == [str(quotation_ids["mine"])]

    legacy = await quotation_links.shop_quotation_documents(None, LAUNDRY, SHOP_A)
    assert {str(doc["_id"]) for doc in legacy} == {
        str(quotation_ids["legacy"])
    }


async def test_shop_order_is_bound_to_its_quotation_and_catalog_items(
    monkeypatch, mocked_db
):
    client = AsyncMongoMockClient()
    quotation_id = ObjectId()
    quotation = encrypt_dict(
        {
            "_id": quotation_id,
            "tag": "shop",
            "shop_id": "shop-a",
            "laundry_id": LAUNDRY,
            "client_name": SHOP_A,
            "client_name_search": get_search_token(SHOP_A),
            "quotation_title": "Weekly laundry",
            "status": "draft",
            "line_items": [
                {
                    "item_name": "Bed sheet",
                    "unit_price": 125,
                    "specifications": [
                        {"specification": "King", "unit_price": 150}
                    ],
                }
            ],
        },
        client_shop_orders.QUOTATION_SENSITIVE_FIELDS,
    )
    await client["custom_quotes"]["quotations"].insert_one(quotation)
    monkeypatch.setattr(
        quotation_links,
        "get_client",
        lambda _name: client,
    )
    monkeypatch.setattr(
        connection_manager,
        "get_client",
        lambda _name: client,
    )
    quotation_links._resolved_db_names.clear()

    catalog = await get_shop_quotation_catalog(
        session=shop_session(shop_id="shop-a")
    )
    assert catalog["items"][0]["id"] == str(quotation_id)
    assert catalog["items"][0]["line_items"][0]["specifications"] == [
        {"specification": "King", "unit_price": 150.0}
    ]

    created = await create_shop_order(
        ShopOrderCreate(
            quotation_id=str(quotation_id),
            items=[
                ShopOrderLine(
                    item_name="Bed sheet",
                    specification="King",
                    quantity=2,
                    unit="pcs",
                )
            ],
        ),
        session=shop_session(shop_id="shop-a"),
    )
    assert created["quotation_id"] == str(quotation_id)
    assert created["items"][0]["specification"] == "King"
    stored = await main_db.gatepasses_collection.find_one(
        {"_id": ObjectId(created["id"])}
    )
    assert stored["quotation_price_snapshot"]["prices"]["bed sheet||king"] == 150

    from fastapi import HTTPException

    with pytest.raises(HTTPException) as caught:
        await create_shop_order(
            ShopOrderCreate(
                quotation_id=str(quotation_id),
                items=[ShopOrderLine(item_name="Unquoted item", quantity=1)],
            ),
            session=shop_session(shop_id="shop-a"),
        )
    assert caught.value.status_code == 400

    with pytest.raises(HTTPException) as caught:
        await create_shop_order(
            ShopOrderCreate(
                quotation_id=str(quotation_id),
                items=[
                    ShopOrderLine(
                        item_name="Bed sheet",
                        specification="Queen",
                        quantity=1,
                    )
                ],
            ),
            session=shop_session(shop_id="shop-a"),
        )
    assert caught.value.status_code == 400