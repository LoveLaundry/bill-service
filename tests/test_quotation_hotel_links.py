"""Hotel links from quotation-service are consumed by gate passes and bills."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bson import ObjectId
from mongomock_motor import AsyncMongoMockClient

from bill_service.crypto_helper import encrypt_dict, get_search_token
from bill_service.models import (
    BillCreate,
    BillItemIn,
    GatePassCreate,
    GatePassItem,
)
from bill_service.routers import bills as bills_router
from bill_service.routers import gatepasses as gatepasses_router
from bill_service.services import gate_pass_records
from bill_service.services import quotation_links

LAUNDRY = "lovelaundry"


def _user():
    return {
        "auth_id": "admin-1",
        "user_name": "Admin",
        "role": "ADMIN",
        "laundry_id": LAUNDRY,
        "laundries": [{"id": LAUNDRY, "role": "ADMIN", "status": "ACTIVE"}],
    }


def _mock_quotation_db(monkeypatch):
    client = AsyncMongoMockClient()
    monkeypatch.setattr(quotation_links, "get_client", lambda _role: client)
    return client["quotations_db"]


async def test_active_link_overrides_legacy_hotel_id_and_unlink_hides_it(monkeypatch):
    db = _mock_quotation_db(monkeypatch)
    qid = ObjectId()
    await db["quotations"].insert_one(
        {"_id": qid, "laundry_id": LAUNDRY, "hotel_id": "legacy-hotel"}
    )
    link = {
        "quotation_id": str(qid),
        "laundry_id": LAUNDRY,
        "hotel_id": "grand-hotel",
        "status": "ACTIVE",
    }
    await db["quotation_hotel_links"].insert_one(link)

    assert await quotation_links.active_hotel_id_for_quotation(str(qid), LAUNDRY) == "grand-hotel"

    await db["quotation_hotel_links"].update_one(
        {"quotation_id": str(qid)}, {"$set": {"status": "INACTIVE"}}
    )
    assert await quotation_links.active_hotel_id_for_quotation(str(qid), LAUNDRY) is None


async def test_linked_quotation_ids_ignore_explicitly_unlinked_legacy_rows(monkeypatch):
    db = _mock_quotation_db(monkeypatch)
    legacy, unlinked, linked = ObjectId(), ObjectId(), ObjectId()
    await db["quotations"].insert_many(
        [
            {"_id": legacy, "laundry_id": LAUNDRY, "hotel_id": "grand-hotel"},
            {"_id": unlinked, "laundry_id": LAUNDRY, "hotel_id": "grand-hotel"},
            {"_id": linked, "laundry_id": LAUNDRY, "hotel_id": "old-hotel"},
        ]
    )
    await db["quotation_hotel_links"].insert_many(
        [
            {
                "quotation_id": str(unlinked),
                "laundry_id": LAUNDRY,
                "hotel_id": "grand-hotel",
                "status": "INACTIVE",
            },
            {
                "quotation_id": str(linked),
                "laundry_id": LAUNDRY,
                "hotel_id": "grand-hotel",
                "status": "ACTIVE",
            },
        ]
    )

    assert await quotation_links.linked_quotation_ids_for_hotels(
        ["grand-hotel"], LAUNDRY
    ) == sorted([str(legacy), str(linked)])


async def test_gate_pass_stamps_the_resolved_hotel_link(mocked_db, monkeypatch):
    monkeypatch.setattr(
        gate_pass_records,
        "_quotation_price_snapshot",
        AsyncMock(return_value={"sheet||": 100.0}),
    )
    monkeypatch.setattr(
        quotation_links,
        "active_hotel_id_for_quotation",
        AsyncMock(return_value="grand-hotel"),
    )

    created = await gate_pass_records.create_gate_pass_record(
        GatePassCreate(
            gate_pass_number="GP-LINK-1",
            client_name="Original Walk In",
            receiving_date=datetime(2026, 11, 1, 8, tzinfo=timezone.utc),
            received_by="Tester",
            quotation_id=str(ObjectId()),
            items=[
                GatePassItem(
                    item_name="Sheet",
                    client_qty=2,
                    received_qty=2,
                )
            ],
        ),
        _user(),
        laundry_id=LAUNDRY,
    )

    assert created["hotel_id"] == "grand-hotel"
    stored = await mocked_db["gatepasses_collection"].find_one(
        {"_id": ObjectId(created["id"])}
    )
    assert stored["hotel_id"] == "grand-hotel"
    assert stored["client_name"]["ciphertext"], "legacy client_name must stay encrypted"


async def test_gate_pass_creation_writes_canonical_audit_entry(mocked_db, monkeypatch):
    """0007 audit log: gate-pass creation must go through the canonical
    log_audit writer — canonical + legacy keys, trimmed/non-blank actor,
    laundry stamp, details and created_at — not a legacy-only direct insert."""
    monkeypatch.setattr(
        gate_pass_records,
        "_quotation_price_snapshot",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        quotation_links,
        "active_hotel_id_for_quotation",
        AsyncMock(return_value="grand-hotel"),
    )

    # A present-but-blank auth_id claim must never be written as a blank actor.
    user = {**_user(), "auth_id": "   "}
    created = await gate_pass_records.create_gate_pass_record(
        GatePassCreate(
            gate_pass_number="GP-AUDIT-1",
            client_name="Audit Walk In",
            receiving_date=datetime(2026, 11, 1, 8, tzinfo=timezone.utc),
            received_by="Tester",
            items=[
                GatePassItem(
                    item_name="Sheet",
                    client_qty=1,
                    received_qty=1,
                )
            ],
        ),
        user,
        laundry_id=LAUNDRY,
    )

    audit = await mocked_db["audit_collection"].find_one(
        {"entity_id": created["id"], "action": "RECEIVING_CREATE"}
    )
    assert audit is not None
    assert audit["auth_id"] == "system"
    assert audit["user_id"] == "system"
    assert audit["entity_type"] == "gatepass"
    assert audit["entity"] == "gatepass"
    assert audit["laundry_id"] == LAUNDRY
    assert audit["details"] == {"gate_pass_number": "GP-AUDIT-1", "status": "RECEIVED"}
    assert audit.get("timestamp") is not None
    assert audit.get("created_at") is not None


async def test_bill_persists_effective_quotation_and_hotel_link(mocked_db, monkeypatch):
    quotation_id = str(ObjectId())
    monkeypatch.setattr(
        bills_router,
        "get_quotation_prices",
        AsyncMock(return_value=({"Sheet": {"price": 250.0, "category": None}}, None)),
    )
    monkeypatch.setattr(
        quotation_links,
        "active_hotel_id_for_quotation",
        AsyncMock(return_value="grand-hotel"),
    )

    created = await bills_router.create_bill(
        BillCreate(
            quotation_id=quotation_id,
            client_name="Original Walk In",
            items=[
                BillItemIn(
                    item_name="Sheet",
                    unit_price=999.0,
                    quantity=2,
                )
            ],
        ),
        _user(),
        request=SimpleNamespace(headers={}),
    )

    assert created["quotation_id"] == quotation_id
    assert created["hotel_id"] == "grand-hotel"
    assert created["items"][0]["unit_price"] == 250.0, "linked quotation still owns prices"


async def _seed_gate_pass(mocked_db, number, *, quotation_id, hotel_id=None, client="Old Walk In"):
    doc = {
        "laundry_id": LAUNDRY,
        "gate_pass_number": number,
        "client_name": client,
        "client_name_search": get_search_token(client),
        "receiving_date": datetime(2026, 11, 1, 8, tzinfo=timezone.utc),
        "received_by": "Driver",
        "status": "RECEIVED",
        "quotation_id": quotation_id,
        "hotel_id": hotel_id,
        "items": [],
        "notes": "",
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
    }
    await mocked_db["gatepasses_collection"].insert_one(
        encrypt_dict(doc, ["client_name", "items", "notes"])
    )


async def test_gate_pass_list_filters_by_linked_hotel(mocked_db, monkeypatch):
    monkeypatch.setattr(
        quotation_links,
        "linked_quotation_ids_for_hotels",
        AsyncMock(return_value=["quote-42"]),
    )
    await _seed_gate_pass(mocked_db, "GP-LINKED", quotation_id="quote-42")
    await _seed_gate_pass(mocked_db, "GP-OTHER", quotation_id="quote-other")
    await _seed_gate_pass(
        mocked_db, "GP-STAMPED", quotation_id="quote-42", hotel_id="grand-hotel"
    )

    results = await gatepasses_router.list_gate_passes(
        client_name=None,
        status_filter=None,
        date_from=None,
        date_to=None,
        skip=0,
        limit=100,
        current_user=_user(),
        hotel_id="grand-hotel",
    )

    assert sorted(item["gate_pass_number"] for item in results) == [
        "GP-LINKED",
        "GP-STAMPED",
    ]


async def test_gate_pass_hotel_filter_keeps_a_legacy_name_match(mocked_db, monkeypatch):
    monkeypatch.setattr(
        quotation_links,
        "linked_quotation_ids_for_hotels",
        AsyncMock(return_value=[]),
    )
    await _seed_gate_pass(
        mocked_db, "GP-LEGACY", quotation_id=None, client="Renamed Hotel"
    )
    await _seed_gate_pass(
        mocked_db, "GP-OTHER", quotation_id=None, client="Some Other Hotel"
    )

    results = await gatepasses_router.list_gate_passes(
        client_name="Renamed Hotel",
        status_filter=None,
        date_from=None,
        date_to=None,
        skip=0,
        limit=100,
        current_user=_user(),
        hotel_id="grand-hotel",
    )

    assert [item["gate_pass_number"] for item in results] == ["GP-LEGACY"]


async def test_bill_accepts_hotel_name_mismatch_when_registry_id_matches(mocked_db, monkeypatch):
    quotation_id = str(ObjectId())
    monkeypatch.setattr(
        bills_router,
        "get_quotation_prices",
        AsyncMock(return_value=({"Sheet": {"price": 250.0, "category": None}}, "1.2.3 Vila")),
    )
    monkeypatch.setattr(
        quotation_links,
        "active_hotel_id_for_quotation",
        AsyncMock(return_value="hotel-1"),
    )

    created = await bills_router.create_bill(
        BillCreate(
            quotation_id=quotation_id,
            client_name="Villa 1.2.3",
            hotel_id="hotel-1",
            items=[BillItemIn(item_name="Sheet", unit_price=999.0, quantity=2)],
        ),
        _user(),
        request=SimpleNamespace(headers={}),
    )

    assert created["items"][0]["unit_price"] == 250.0


async def test_bill_rejects_hotel_name_when_registry_ids_differ(mocked_db, monkeypatch):
    import pytest
    from fastapi import HTTPException

    quotation_id = str(ObjectId())
    monkeypatch.setattr(
        bills_router,
        "get_quotation_prices",
        AsyncMock(return_value=({"Sheet": {"price": 250.0, "category": None}}, "1.2.3 Vila")),
    )
    monkeypatch.setattr(
        quotation_links,
        "active_hotel_id_for_quotation",
        AsyncMock(return_value="hotel-2"),
    )

    with pytest.raises(HTTPException) as raised:
        await bills_router.create_bill(
            BillCreate(
                quotation_id=quotation_id,
                client_name="Villa 1.2.3",
                hotel_id="hotel-1",
                items=[BillItemIn(item_name="Sheet", unit_price=999.0, quantity=2)],
            ),
            _user(),
            request=SimpleNamespace(headers={}),
        )

    assert raised.value.status_code == 400
    assert "Hotel mismatch" in raised.value.detail


async def test_bill_trusts_quotation_link_when_it_has_no_other_hotel_id(mocked_db, monkeypatch):
    quotation_id = str(ObjectId())
    monkeypatch.setattr(
        bills_router,
        "get_quotation_prices",
        AsyncMock(return_value=({"Sheet": {"price": 250.0, "category": None}}, "1.2.3 Vila")),
    )
    monkeypatch.setattr(
        quotation_links,
        "active_hotel_id_for_quotation",
        AsyncMock(return_value="hotel-1"),
    )

    created = await bills_router.create_bill(
        BillCreate(
            quotation_id=quotation_id,
            client_name="Villa 1.2.3",
            items=[BillItemIn(item_name="Sheet", unit_price=999.0, quantity=2)],
        ),
        _user(),
        request=SimpleNamespace(headers={}),
    )

    assert created["items"][0]["unit_price"] == 250.0
