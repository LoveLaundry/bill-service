"""Hotel client portal: isolation, money arithmetic, and the negative contract.

The portal is the only surface an external hotel can reach. These tests assert
that it shows exactly one hotel's records, that money comes from stored values
rather than client-side addition, and that a guest of hotel A can never read a
document of hotel B — including by guessing a record id.
"""
from datetime import datetime, timedelta, timezone
from bson import ObjectId
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from bill_service.crypto_helper import encrypt_dict, get_search_token
from bill_service.database import main_db
from bill_service.routers import client_portal, linen_identity
from bill_service.routers.client_portal import (
    BILL_SENSITIVE,
    DELIVERY_SENSITIVE,
    GP_SENSITIVE,
    resolve_client_scope,
)
from bill_service.tenancy import resolve_laundry_id

LAUNDRY = "lovelaundry"
OTHER_LAUNDRY = "rivalwash"
HOTEL_A = "Cinnamon Grand"
HOTEL_B = "Galle Face Hotel"


def client_session(hotel=HOTEL_A, laundry=LAUNDRY):
    """The exact claim shape user-service issues for a hotel login."""
    return {
        "auth_id": "cinnamon",
        "user_name": "Front Desk",
        "role": "HOTEL_MANAGER",
        "platform_admin": False,
        "token_kind": "client",
        "client_scope": {"laundry_id": laundry, "client_name": hotel},
    }


def staff_session(laundry=LAUNDRY):
    return {
        "auth_id": "asha",
        "role": "ADMIN",
        "laundry_id": laundry,
        "laundries": [{"id": laundry, "name": "Love Laundry", "role": "ADMIN", "status": "ACTIVE"}],
    }


def _now():
    return datetime.now(timezone.utc)


async def seed_bill(
    mocked_db,
    *,
    hotel,
    laundry=LAUNDRY,
    grand=1000.0,
    paid=0.0,
    status="PENDING",
    created=None,
    number="B-1",
    hotel_id=None,
    quotation_id=None,
):
    doc = {
        "laundry_id": laundry,
        "client_name": hotel,
        "client_name_search": get_search_token(hotel),
        "hotel_id": hotel_id,
        "quotation_id": quotation_id,
        "manual_bill_number": number,
        "quotation_title": "Monthly linen",
        "items": [{"item_name": "Sheet", "quantity": 10, "amount": grand}],
        "total_quantity": 10,
        "total_amount": grand,
        "discounts": 0,
        "transport_fee": 0,
        "taxes": 0,
        "additional_charges": 0,
        "grand_total": grand,
        "paid_amount": paid,
        "payment_status": status,
        "created_at": created or _now(),
        "notes": "",
    }
    encrypted = encrypt_dict(doc, BILL_SENSITIVE)
    result = await main_db.bills_collection.insert_one(encrypted)
    return result.inserted_id


async def seed_gate_pass(mocked_db, *, hotel, laundry=LAUNDRY, status="RECEIVED", number="GP-1", hotel_id=None, quotation_id=None):
    doc = {
        "laundry_id": laundry,
        "gate_pass_number": number,
        "client_name": hotel,
        "client_name_search": get_search_token(hotel),
        "hotel_id": hotel_id,
        "quotation_id": quotation_id,
        "receiving_date": _now().isoformat(),
        "received_by": "Driver",
        "status": status,
        "items": [
            {
                "item_name": "Pillow",
                "specification": None,
                "category": "Bed",
                "client_qty": 4,
                "received_qty": 4,
                "difference": 0,
                "rewashed": False,
            }
        ],
        "notes": "",
        "created_at": _now(),
        "updated_at": _now(),
    }
    encrypted = encrypt_dict(doc, GP_SENSITIVE)
    await main_db.gatepasses_collection.insert_one(encrypted)


async def seed_delivery(mocked_db, *, hotel, laundry=LAUNDRY, status="DELIVERED"):
    doc = {
        "laundry_id": laundry,
        "gate_pass_id": "gp-1",
        "source_gate_pass_ids": ["gp-1"],
        "client_name": hotel,
        "client_name_search": get_search_token(hotel),
        "delivery_date": _now(),
        "delivered_by": "Driver",
        "received_by": "Housekeeping",
        "items": [],
        "status": status,
        "corrections": [],
        "created_at": _now(),
    }
    encrypted = encrypt_dict(doc, DELIVERY_SENSITIVE)
    await main_db.deliveries_collection.insert_one(encrypted)


# ── the scope dependency ─────────────────────────────────────────────────────

def test_client_scope_is_extracted():
    scope = resolve_client_scope(current_user=client_session())
    assert scope == {"laundry_id": LAUNDRY, "client_name": HOTEL_A, "client_type": "HOTEL"}


def test_scope_normalises_the_laundry_id():
    scope = resolve_client_scope(current_user=client_session(laundry="LoveLaundry"))
    assert scope["laundry_id"] == "lovelaundry"


def test_client_scope_preserves_the_registry_hotel_id():
    session = client_session()
    session["client_scope"]["hotel_id"] = "Grand-Hotel"
    assert resolve_client_scope(current_user=session)["hotel_id"] == "grand-hotel"


def test_legacy_scope_without_hotel_id_still_resolves_by_name():
    assert resolve_client_scope(current_user=client_session()) == {
        "laundry_id": LAUNDRY,
        "client_name": HOTEL_A,
        "client_type": "HOTEL",
    }


def test_staff_token_cannot_use_the_portal():
    with pytest.raises(HTTPException) as excinfo:
        resolve_client_scope(current_user=staff_session())
    assert excinfo.value.status_code == 403


def test_incomplete_scope_is_refused():
    broken = client_session()
    broken["client_scope"] = {"laundry_id": LAUNDRY, "client_name": "   "}
    with pytest.raises(HTTPException) as excinfo:
        resolve_client_scope(current_user=broken)
    assert excinfo.value.status_code == 403


def test_client_token_cannot_reach_staff_endpoints():
    """The tenant resolver every staff endpoint uses must reject a hotel token."""
    with pytest.raises(HTTPException) as excinfo:
        resolve_laundry_id(client_session())
    assert excinfo.value.status_code in (400, 403)


# ── isolation ────────────────────────────────────────────────────────────────

async def test_summary_counts_only_this_hotel(mocked_db):
    await seed_bill(mocked_db, hotel=HOTEL_A, grand=800, paid=300, status="PARTIALLY_PAID")
    await seed_bill(mocked_db, hotel=HOTEL_B, grand=9999, paid=0, status="PENDING")
    # Same hotel name, different laundry: must not leak in.
    await seed_bill(mocked_db, hotel=HOTEL_A, laundry=OTHER_LAUNDRY, grand=5555, status="PENDING")
    # "Invoiced this month" counts invoice documents, not the bills above.
    for hotel_name, amount in ((HOTEL_A, 1200.0), (HOTEL_B, 4444.0)):
        await mocked_db["invoices_collection"].insert_one(
            {
                "laundry_id": LAUNDRY,
                "client_name_search": get_search_token(hotel_name),
                "status": "ISSUED",
                "payment_status": "ISSUED",
                "total_amount": amount,
                "created_at": datetime.now(timezone.utc),
            }
        )

    await mocked_db["invoices_collection"].insert_one(
        {
            "laundry_id": LAUNDRY,
            "client_name_search": get_search_token(HOTEL_A),
            "status": "ISSUED",
            "payment_status": "ISSUED",
            "total_amount": 900.0,
            "created_at": datetime.now(timezone.utc) - timedelta(days=40),
        }
    )

    for entry in (
        {"hotel": HOTEL_A, "amount": 150.0},
        {"hotel": HOTEL_B, "amount": 999.0},
        {"hotel": HOTEL_A, "amount": 700.0, "reversed_at": datetime.now(timezone.utc)},
    ):
        receipt = {
            "laundry_id": LAUNDRY,
            "client_name_search": get_search_token(entry["hotel"]),
            "amount": entry["amount"],
            "payment_date": datetime.now(timezone.utc),
        }
        if "reversed_at" in entry:
            receipt["reversed_at"] = entry["reversed_at"]
        await mocked_db["payments_collection"].insert_one(receipt)

    summary = await client_portal.portal_summary(scope=resolve_client_scope(client_session()))

    assert summary["hotel"] == HOTEL_A
    assert summary["outstanding_amount"] == 500.0
    assert summary["invoiced_this_month"] == 1200.0
    assert summary["payments_this_month"] == 150.0
    assert summary["overdue_invoices"] == 1
    assert summary["totals_truncated"] is False


async def test_open_gate_passes_excludes_completed_work(mocked_db):
    await seed_gate_pass(mocked_db, hotel=HOTEL_A, status="RECEIVED", number="GP-1")
    await seed_gate_pass(mocked_db, hotel=HOTEL_A, status="PROCESSING", number="GP-2")
    await seed_gate_pass(mocked_db, hotel=HOTEL_A, status="DELIVERED", number="GP-3")
    await seed_gate_pass(mocked_db, hotel=HOTEL_B, status="RECEIVED", number="GP-4")

    summary = await client_portal.portal_summary(scope=resolve_client_scope(client_session()))
    assert summary["open_gate_passes"] == 2


async def test_gate_pass_list_is_scoped_and_decrypted(mocked_db):
    await seed_gate_pass(mocked_db, hotel=HOTEL_A, number="GP-A")
    await seed_gate_pass(mocked_db, hotel=HOTEL_B, number="GP-B")

    result = await client_portal.portal_gate_passes(status=None, skip=0, limit=50, scope=resolve_client_scope(client_session()))

    assert result["total"] == 1
    assert [item["gate_pass_number"] for item in result["items"]] == ["GP-A"]
    # Decrypted for the hotel, not returned as ciphertext.
    assert result["items"][0]["client_name"] == HOTEL_A


async def test_bill_list_reports_balance_from_stored_values(mocked_db):
    await seed_bill(mocked_db, hotel=HOTEL_A, grand=1250.5, paid=250.5, status="PARTIALLY_PAID")
    await seed_bill(mocked_db, hotel=HOTEL_B, grand=100, status="PENDING")

    result = await client_portal.portal_bills(payment_status=None, skip=0, limit=50, scope=resolve_client_scope(client_session()))

    assert result["total"] == 1
    bill = result["items"][0]
    assert bill["grand_total"] == 1250.5
    assert bill["balance"] == 1000.0


async def test_another_hotels_invoice_cannot_be_opened_by_id(mocked_db):
    foreign_id = await seed_bill(mocked_db, hotel=HOTEL_B, number="B-SECRET")

    with pytest.raises(HTTPException) as excinfo:
        await client_portal.portal_bill_detail(
            bill_id=str(foreign_id), scope=resolve_client_scope(client_session())
        )
    # 404, not 403: an id must not be confirmable from outside the account.
    assert excinfo.value.status_code == 404


async def test_own_invoice_opens_with_full_breakdown(mocked_db):
    own_id = await seed_bill(mocked_db, hotel=HOTEL_A, grand=750, paid=0, status="ISSUED")

    detail = await client_portal.portal_bill_detail(
        bill_id=str(own_id), scope=resolve_client_scope(client_session())
    )

    assert detail["grand_total"] == 750.0
    assert detail["balance"] == 750.0
    assert detail["payment_status"] == "ISSUED"


async def test_cancelled_bills_do_not_count_as_outstanding(mocked_db):
    await seed_bill(mocked_db, hotel=HOTEL_A, grand=900, status="CANCELLED")
    summary = await client_portal.portal_summary(scope=resolve_client_scope(client_session()))
    assert summary["outstanding_amount"] == 0.0


async def test_deliveries_are_scoped_to_the_hotel(mocked_db):
    await seed_delivery(mocked_db, hotel=HOTEL_A)
    await seed_delivery(mocked_db, hotel=HOTEL_B)

    result = await client_portal.portal_deliveries(status=None, skip=0, limit=50, scope=resolve_client_scope(client_session()))
    assert result["total"] == 1
    assert result["items"][0]["client_name"] == HOTEL_A


def linked_session(hotel_id="grand-hotel"):
    session = client_session()
    session["client_scope"]["hotel_id"] = hotel_id
    return session


async def test_hotel_id_scope_beats_a_shared_client_name(mocked_db):
    await seed_gate_pass(mocked_db, hotel=HOTEL_A, hotel_id="rival-hotel", number="GP-RIVAL")
    await seed_gate_pass(mocked_db, hotel="Renamed Hotel", hotel_id="grand-hotel", number="GP-LINK")
    # Legacy documents without hotel_id still resolve by name.
    await seed_gate_pass(mocked_db, hotel=HOTEL_A, number="GP-LEGACY")

    result = await client_portal.portal_gate_passes(
        status=None, skip=0, limit=50, scope=resolve_client_scope(linked_session())
    )

    assert sorted(item["gate_pass_number"] for item in result["items"]) == [
        "GP-LEGACY",
        "GP-LINK",
    ]


async def test_portal_exposes_linked_contract_identity(mocked_db):
    await seed_bill(
        mocked_db,
        hotel="Renamed Hotel",
        hotel_id="grand-hotel",
        quotation_id="quote-42",
        number="B-LINKED",
    )

    result = await client_portal.portal_bills(
        payment_status=None, skip=0, limit=50, scope=resolve_client_scope(linked_session())
    )

    assert result["total"] == 1
    bill = result["items"][0]
    assert bill["hotel_id"] == "grand-hotel"
    assert bill["quotation_id"] == "quote-42"


async def test_linked_quotation_reveals_legacy_records_without_hotel_id(mocked_db, monkeypatch):
    monkeypatch.setattr(
        client_portal.quotation_links,
        "linked_quotation_ids_for_hotels",
        AsyncMock(return_value=["quote-42"]),
    )
    await seed_gate_pass(mocked_db, hotel="Old Walk In", quotation_id="quote-42", number="GP-QUOTED")
    await seed_bill(mocked_db, hotel="Old Walk In", quotation_id="quote-42", number="B-QUOTED")
    # A stamped rival hotel must not be borrowed just because its quotation is
    # linked elsewhere.
    await seed_gate_pass(
        mocked_db,
        hotel="Old Walk In",
        hotel_id="rival-hotel",
        quotation_id="quote-42",
        number="GP-RIVAL-QUOTED",
    )

    scope = resolve_client_scope(linked_session())
    gate_passes = await client_portal.portal_gate_passes(
        status=None, skip=0, limit=50, scope=scope
    )
    bills = await client_portal.portal_bills(
        payment_status=None, skip=0, limit=50, scope=scope
    )

    assert [item["gate_pass_number"] for item in gate_passes["items"]] == ["GP-QUOTED"]
    assert [item["manual_bill_number"] for item in bills["items"]] == ["B-QUOTED"]


# ── payments inside bill detail ──────────────────────────────────────────────

PAYMENT_FIELDS = ["client_name", "notes"]


async def seed_payment(
    mocked_db,
    *,
    bill_id,
    hotel,
    laundry=LAUNDRY,
    amount=100.0,
    number=None,
):
    doc = {
        "laundry_id": laundry,
        "bill_id": str(bill_id),
        "client_name": hotel,
        "client_name_search": get_search_token(hotel),
        "amount": amount,
        "payment_method": "CARD",
        "payment_date": _now(),
        "reference": number or "REF-1",
        "notes": "",
        "created_at": _now(),
    }
    encrypted = encrypt_dict(doc, PAYMENT_FIELDS)
    result = await main_db.payments_collection.insert_one(encrypted)
    return result.inserted_id


async def test_bill_detail_includes_payment_history(mocked_db):
    bill_id = await seed_bill(mocked_db, hotel=HOTEL_A, grand=500, paid=200, status="PARTIALLY_PAID")
    await seed_payment(mocked_db, bill_id=bill_id, hotel=HOTEL_A, amount=200)
    # A payment on another hotel's bill must never appear here.
    other_bill = await seed_bill(mocked_db, hotel=HOTEL_B, grand=50, status="PENDING")
    await seed_payment(mocked_db, bill_id=other_bill, hotel=HOTEL_B, amount=50)

    detail = await client_portal.portal_bill_detail(
        bill_id=str(bill_id), scope=resolve_client_scope(client_session())
    )

    assert len(detail["payments"]) == 1
    assert detail["payments"][0]["amount"] == 200.0
    assert detail["payments"][0]["payment_method"] == "CARD"


async def test_bill_detail_without_payments_returns_empty_list(mocked_db):
    bill_id = await seed_bill(mocked_db, hotel=HOTEL_A, number="B-NOPAY")
    detail = await client_portal.portal_bill_detail(
        bill_id=str(bill_id), scope=resolve_client_scope(client_session())
    )
    assert detail["payments"] == []


# ── server-side search / date range / sort ───────────────────────────────────

async def test_bills_list_search_and_sort(mocked_db):
    old = await seed_bill(
        mocked_db, hotel=HOTEL_A, grand=100, number="B-ALPHA",
        created=datetime(2026, 1, 10, tzinfo=timezone.utc),
    )
    new = await seed_bill(
        mocked_db, hotel=HOTEL_A, grand=300, number="B-BETA",
        created=datetime(2026, 3, 10, tzinfo=timezone.utc),
    )
    await seed_bill(mocked_db, hotel=HOTEL_B, grand=999, number="B-ALPHA-FOREIGN")

    scope = resolve_client_scope(client_session())

    by_number = await client_portal.portal_bills(
        payment_status=None, q="B-BETA", date_from=None, date_to=None,
        sort=None, order=None, skip=0, limit=50, scope=scope,
    )
    assert [i["manual_bill_number"] for i in by_number["items"]] == ["B-BETA"]

    by_date = await client_portal.portal_bills(
        payment_status=None, q=None, date_from="2026-02-01", date_to="2026-12-31",
        sort=None, order=None, skip=0, limit=50, scope=scope,
    )
    assert [i["manual_bill_number"] for i in by_date["items"]] == ["B-BETA"]

    ascending = await client_portal.portal_bills(
        payment_status=None, q=None, date_from=None, date_to=None,
        sort="grand_total", order="asc", skip=0, limit=50, scope=scope,
    )
    assert [i["grand_total"] for i in ascending["items"]] == [100.0, 300.0]
    assert old and new  # silence unused


async def test_gate_passes_date_range_and_sort(mocked_db):
    await seed_gate_pass(
        mocked_db, hotel=HOTEL_A, number="GP-OLD",
        status="RECEIVED",
    )
    doc = {
        "laundry_id": LAUNDRY,
        "gate_pass_number": "GP-NEW",
        "client_name": HOTEL_A,
        "client_name_search": get_search_token(HOTEL_A),
        "receiving_date": datetime(2026, 6, 1, tzinfo=timezone.utc),
        "received_by": "Driver",
        "status": "PROCESSING",
        "items": [],
        "notes": "",
        "created_at": _now(),
        "updated_at": _now(),
    }
    await main_db.gatepasses_collection.insert_one(encrypt_dict(doc, GP_SENSITIVE))

    scope = resolve_client_scope(client_session())
    result = await client_portal.portal_gate_passes(
        status=None, q=None, date_from="2026-05-01", date_to="2026-12-31",
        sort="receiving_date", order="desc", skip=0, limit=50, scope=scope,
    )
    assert [i["gate_pass_number"] for i in result["items"]] == ["GP-NEW"]


async def test_deliveries_search_and_sort(mocked_db):
    await seed_delivery(mocked_db, hotel=HOTEL_A, status="DELIVERED")
    await seed_delivery(mocked_db, hotel=HOTEL_B, status="OUT_FOR_DELIVERY")

    scope = resolve_client_scope(client_session())
    result = await client_portal.portal_deliveries(
        status="DELIVERED", q=None, date_from=None, date_to=None,
        sort="delivery_date", order="desc", skip=0, limit=50, scope=scope,
    )
    assert result["total"] == 1
    assert result["items"][0]["status"] == "DELIVERED"


async def test_invalid_date_filter_is_a_400_not_a_500(mocked_db):
    scope = resolve_client_scope(client_session())
    with pytest.raises(HTTPException) as excinfo:
        await client_portal.portal_bills(
            payment_status=None, q=None, date_from="not-a-date", date_to=None,
            sort=None, order=None, skip=0, limit=50, scope=scope,
        )
    assert excinfo.value.status_code == 400


# ── notifications ────────────────────────────────────────────────────────────

async def _seed_invoice(mocked_db, hotel, number, outstanding):
    await mocked_db["invoices_collection"].insert_one(
        {
            "laundry_id": LAUNDRY,
            "client_name_search": get_search_token(hotel),
            "invoice_no": number,
            "status": "ISSUED",
            "payment_status": "ISSUED" if outstanding else "PAID",
            "total_amount": outstanding,
            "total_paid": 0.0,
            "total_outstanding": outstanding,
            "created_at": datetime.now(timezone.utc),
        }
    )


async def test_notifications_cover_outstanding_ready_and_transit(mocked_db):
    await _seed_invoice(mocked_db, HOTEL_A, "INV-OUT", 400.0)
    await seed_gate_pass(mocked_db, hotel=HOTEL_A, status="READY_FOR_DELIVERY", number="GP-RDY")
    await seed_delivery(mocked_db, hotel=HOTEL_A, status="OUT_FOR_DELIVERY")
    # Foreign hotel activity must not leak into the feed.
    await _seed_invoice(mocked_db, HOTEL_B, "INV-FOREIGN", 900.0)
    await seed_delivery(mocked_db, hotel=HOTEL_B, status="OUT_FOR_DELIVERY")

    result = await client_portal.portal_notifications(
        limit=50, scope=resolve_client_scope(client_session())
    )

    types = {n["type"] for n in result["items"]}
    assert types == {"invoice_outstanding", "ready_for_delivery", "out_for_delivery"}
    assert all("FOREIGN" not in (n.get("title") or "") for n in result["items"])


async def test_notifications_empty_when_nothing_is_pending(mocked_db):
    await _seed_invoice(mocked_db, HOTEL_A, "INV-PAID", 0.0)
    result = await client_portal.portal_notifications(
        limit=50, scope=resolve_client_scope(client_session())
    )
    assert result["items"] == []


# ── invoice disputes ─────────────────────────────────────────────────────────

def _dispute(reason="Amount looks wrong", amount=None):
    return client_portal.InvoiceDisputeCreate(reason=reason, details=None, amount=amount)


async def test_dispute_can_be_created_on_own_invoice(mocked_db):
    bill_id = await seed_bill(mocked_db, hotel=HOTEL_A, number="B-DISP")
    scope = resolve_client_scope(client_session())

    created = await client_portal.create_invoice_dispute(
        bill_id=str(bill_id), payload=_dispute(amount=50.0), scope=scope
    )

    assert created["status"] == "OPEN"
    assert created["bill_id"] == str(bill_id)
    assert created["manual_bill_number"] == "B-DISP"
    assert created["amount"] == 50.0


async def test_dispute_on_foreign_invoice_is_404(mocked_db):
    foreign_id = await seed_bill(mocked_db, hotel=HOTEL_B, number="B-SECRET")
    with pytest.raises(HTTPException) as excinfo:
        await client_portal.create_invoice_dispute(
            bill_id=str(foreign_id), payload=_dispute(), scope=resolve_client_scope(client_session())
        )
    assert excinfo.value.status_code == 404


async def test_second_open_dispute_on_same_invoice_is_409(mocked_db):
    bill_id = await seed_bill(mocked_db, hotel=HOTEL_A, number="B-DUP")
    scope = resolve_client_scope(client_session())
    await client_portal.create_invoice_dispute(
        bill_id=str(bill_id), payload=_dispute(), scope=scope
    )
    with pytest.raises(HTTPException) as excinfo:
        await client_portal.create_invoice_dispute(
            bill_id=str(bill_id), payload=_dispute("Different reason"), scope=scope
        )
    assert excinfo.value.status_code == 409


async def test_dispute_list_is_scoped_to_the_hotel(mocked_db):
    own = await seed_bill(mocked_db, hotel=HOTEL_A, number="B-OWN")
    foreign = await seed_bill(mocked_db, hotel=HOTEL_B, number="B-FGN")
    scope = resolve_client_scope(client_session())
    await client_portal.create_invoice_dispute(bill_id=str(own), payload=_dispute(), scope=scope)
    await client_portal.create_invoice_dispute(
        bill_id=str(foreign), payload=_dispute(), scope=resolve_client_scope(client_session(hotel=HOTEL_B))
    )

    result = await client_portal.list_invoice_disputes(
        status=None, invoice_id=None, bill_id=None, skip=0, limit=50, scope=scope
    )
    assert result["total"] == 1
    assert result["items"][0]["manual_bill_number"] == "B-OWN"


async def test_dispute_status_filter_and_detail(mocked_db):
    bill_id = await seed_bill(mocked_db, hotel=HOTEL_A, number="B-STAT")
    scope = resolve_client_scope(client_session())
    created = await client_portal.create_invoice_dispute(
        bill_id=str(bill_id), payload=_dispute(), scope=scope
    )

    open_only = await client_portal.list_invoice_disputes(
        status="OPEN", invoice_id=None, bill_id=None, skip=0, limit=50, scope=scope
    )
    assert open_only["total"] == 1

    resolved_only = await client_portal.list_invoice_disputes(
        status="RESOLVED", invoice_id=None, bill_id=None, skip=0, limit=50, scope=scope
    )
    assert resolved_only["total"] == 0

    detail = await client_portal.get_invoice_dispute(
        dispute_id=created["id"], scope=scope
    )
    assert detail["id"] == created["id"]
    assert detail["reason"] == "Amount looks wrong"

    with pytest.raises(HTTPException) as excinfo:
        await client_portal.get_invoice_dispute(
            dispute_id="000000000000000000000000", scope=scope
        )
    assert excinfo.value.status_code == 404

    # The bill is flagged while the dispute is open and cleared on resolution.
    stored = await mocked_db["bills_collection"].find_one({"_id": ObjectId(bill_id)})
    assert stored["has_open_dispute"] is True

    from bill_service.routers import disputes as disputes_router

    await disputes_router.resolve_dispute(
        created["id"],
        disputes_router.DisputeResolve(status="RESOLVED", resolution_note="Checked with the hotel"),
        staff_session(),
    )
    stored = await mocked_db["bills_collection"].find_one({"_id": ObjectId(bill_id)})
    assert stored["has_open_dispute"] is False


# ── public linen identity + QR ────────────────────────────────────────────────

async def _seed_linen(mocked_db, linen_id="LL-0001", hotel=HOTEL_A):
    doc = {
        "linen_id": linen_id,
        "item_type": "Sheet",
        "category": "Bed",
        "hotel_id": "grand-hotel",
        "status": "IN_STOCK",
        "laundry_id": LAUNDRY,
    }
    await main_db.linens_collection.insert_one(doc)


async def test_linen_identity_returns_minimal_public_payload(mocked_db):
    await _seed_linen(mocked_db)
    payload = await linen_identity.linen_identity("ll-0001")
    assert payload["linen_id"] == "LL-0001"
    assert payload["item_type"] == "Sheet"
    assert payload["status"] == "IN_STOCK"
    # Public endpoint: no client names or operational internals.
    assert "client_name" not in payload
    assert "notes" not in payload


async def test_linen_identity_unknown_tag_is_404(mocked_db):
    with pytest.raises(HTTPException) as excinfo:
        await linen_identity.linen_identity("NOPE-404")
    assert excinfo.value.status_code == 404


async def test_linen_identity_qr_svg(mocked_db):
    await _seed_linen(mocked_db)

    class _Req:
        base_url = "https://api.lovelaundry.lk/"

    response = await linen_identity.linen_identity_qr("LL-0001", _Req())
    assert response.media_type == "image/svg+xml"
    assert b"<svg" in response.body


def test_identity_url_uses_configured_base_url(monkeypatch):
    monkeypatch.setenv("PUBLIC_IDENTITY_BASE_URL", "https://identity.lovelaundry.lk")

    class _Req:
        base_url = "https://api.lovelaundry.lk/"

    assert linen_identity._identity_url(_Req(), "LL-0001") == (
        "https://identity.lovelaundry.lk/api/i/LL-0001"
    )


def test_identity_url_falls_back_to_request_base(monkeypatch):
    monkeypatch.delenv("PUBLIC_IDENTITY_BASE_URL", raising=False)

    class _Req:
        base_url = "https://api.lovelaundry.lk/"

    assert linen_identity._identity_url(_Req(), "LL-0001") == (
        "https://api.lovelaundry.lk/api/i/LL-0001"
    )


# ── shop bill payments ───────────────────────────────────────────────────────

SHOP_A = "Raman Stores"
SHOP_B = "Perera Traders"


def shop_session(shop=SHOP_A, laundry=LAUNDRY):
    return {
        "auth_id": "raman",
        "user_name": shop,
        "role": "SHOP_ADMIN",
        "platform_admin": False,
        "token_kind": "client",
        "client_scope": {
            "laundry_id": laundry,
            "client_name": shop,
            "client_type": "SHOP",
        },
    }


async def seed_shop_bill(
    mocked_db,
    *,
    shop,
    laundry=LAUNDRY,
    total=1000.0,
    paid=0.0,
    status="PENDING",
    payments=None,
    created=None,
    number=None,
):
    outstanding = round(total - paid, 2)
    doc = {
        "laundry_id": laundry,
        "bill_number": number or f"SB-{shop[:3]}-{total}",
        "client_name": shop,
        "created_at": created or _now(),
        "grand_total": total,
        "paid_amount": paid,
        "outstanding_amount": outstanding,
        "payment_status": (
            "PAID" if paid >= total else ("PARTIALLY_PAID" if paid else status)
        ),
        "status": "ISSUED",
        "items": [{"item_name": "Bed sheet", "quantity": 10, "amount": total}],
        "total_quantity": 10,
        "payments": payments or [],
        "notes": "",
    }
    result = await main_db.shop_bills_collection.insert_one(encrypt_dict(doc, BILL_SENSITIVE))
    return result.inserted_id


def _pay(amount):
    return client_portal.ShopBillPaymentCreate(
        amount=amount, payment_method="BANK_TRANSFER", payment_date=None,
        reference="UTR-1", notes=None,
    )


async def test_shop_bill_detail_includes_payment_history(mocked_db):
    bill_id = await seed_shop_bill(
        mocked_db, shop=SHOP_A, total=500, paid=200,
        payments=[{"amount": 200, "payment_method": "CASH", "payment_date": "2026-01-01", "recorded_at": "2026-01-01"}],
    )
    detail = await client_portal.shop_bill_detail(
        bill_id=str(bill_id), scope=resolve_client_scope(shop_session())
    )
    assert detail["balance"] == 300.0
    assert len(detail["payments"]) == 1
    assert detail["payments"][0]["amount"] == 200


async def test_shop_can_record_payment_on_own_bill(mocked_db):
    bill_id = await seed_shop_bill(mocked_db, shop=SHOP_A, total=1000)
    scope = resolve_client_scope(shop_session())

    result = await client_portal.record_shop_bill_payment(
        bill_id=str(bill_id), payload=_pay(400), request=None, scope=scope
    )

    assert result["paid_amount"] == 400.0
    assert result["balance"] == 600.0
    assert result["payment_status"] == "PARTIALLY_PAID"
    assert len(result["payments"]) == 1
    assert result["payments"][0]["recorded_by"] == SHOP_A

    # A second payment that settles the bill flips it to PAID.
    settled = await client_portal.record_shop_bill_payment(
        bill_id=str(bill_id), payload=_pay(600), request=None, scope=scope
    )
    assert settled["payment_status"] == "PAID"
    assert settled["balance"] == 0.0


async def test_shop_payment_over_outstanding_is_rejected(mocked_db):
    bill_id = await seed_shop_bill(mocked_db, shop=SHOP_A, total=100)
    with pytest.raises(HTTPException) as excinfo:
        await client_portal.record_shop_bill_payment(
            bill_id=str(bill_id), payload=_pay(150),
            request=None, scope=resolve_client_scope(shop_session()),
        )
    assert excinfo.value.status_code == 400


async def test_shop_payment_on_settled_bill_is_rejected(mocked_db):
    bill_id = await seed_shop_bill(mocked_db, shop=SHOP_A, total=100, paid=100, status="PAID")
    with pytest.raises(HTTPException) as excinfo:
        await client_portal.record_shop_bill_payment(
            bill_id=str(bill_id), payload=_pay(10),
            request=None, scope=resolve_client_scope(shop_session()),
        )
    assert excinfo.value.status_code == 400


async def test_shop_cannot_pay_another_shops_bill(mocked_db):
    foreign_id = await seed_shop_bill(mocked_db, shop=SHOP_B, total=500)
    with pytest.raises(HTTPException) as excinfo:
        await client_portal.record_shop_bill_payment(
            bill_id=str(foreign_id), payload=_pay(100),
            request=None, scope=resolve_client_scope(shop_session(SHOP_A)),
        )
    assert excinfo.value.status_code == 404


async def test_hotel_token_cannot_record_shop_payments(mocked_db):
    # The dependency refuses a hotel token before the handler runs.
    with pytest.raises(HTTPException) as excinfo:
        client_portal.resolve_shop_scope(client_session())
    assert excinfo.value.status_code == 403


async def test_shop_notifications_show_outstanding_bills(mocked_db):
    await seed_shop_bill(mocked_db, shop=SHOP_A, total=800, status="ISSUED")
    await seed_shop_bill(mocked_db, shop=SHOP_A, total=100, paid=100, status="PAID")
    await seed_shop_bill(mocked_db, shop=SHOP_B, total=700, status="ISSUED")

    result = await client_portal.portal_notifications(
        limit=50, scope=resolve_client_scope(shop_session())
    )

    assert result["total"] == 1
    notice = result["items"][0]
    assert notice["type"] == "bill_outstanding"
    assert notice["amount"] == 800.0


# ── shop statement ───────────────────────────────────────────────────────────

def _utc(year, month, day, hour=9):
    return datetime(year, month, day, hour, tzinfo=timezone.utc)


def _receipt(amount, when, method="CASH", reference=None):
    return {
        "amount": amount,
        "payment_method": method,
        "payment_date": when,
        "reference": reference,
        "recorded_at": when,
    }


async def test_shop_statement_filters_the_period_and_keeps_the_identity(mocked_db):
    # January bills.
    await seed_shop_bill(
        mocked_db, shop=SHOP_A, total=1000, paid=200, number="SB-JAN-A",
        created=_utc(2026, 1, 5),
        payments=[_receipt(200, "2026-01-10T09:00:00+00:00", reference="R-JAN")],
    )
    await seed_shop_bill(
        mocked_db, shop=SHOP_A, total=300, number="SB-JAN-C", created=_utc(2026, 1, 20),
    )
    await seed_shop_bill(
        mocked_db, shop=SHOP_A, total=200, paid=200, number="SB-JAN-D",
        created=_utc(2026, 1, 25),
        payments=[_receipt(200, "2026-01-26T09:00:00+00:00", method="BANK_TRANSFER")],
    )
    # Opened before the window, still unpaid: it belongs in the opening balance.
    await seed_shop_bill(
        mocked_db, shop=SHOP_A, total=500, paid=100, number="SB-DEC-B",
        created=_utc(2025, 12, 20),
        payments=[_receipt(100, "2025-12-25T09:00:00+00:00")],
    )
    # Neither a charge nor a receipt in the window.
    await seed_shop_bill(
        mocked_db, shop=SHOP_A, total=700, status="CANCELLED", number="SB-CANCEL",
        created=_utc(2026, 1, 15),
    )
    await seed_shop_bill(
        mocked_db, shop=SHOP_A, total=400, status="DRAFT", number="SB-DRAFT",
        created=_utc(2026, 1, 18),
    )

    statement = await client_portal.shop_statement(
        date_from="2026-01-01", date_to="2026-01-31",
        scope=resolve_client_scope(shop_session()),
    )

    assert statement["shop"] == SHOP_A
    assert statement["client_name"] == SHOP_A
    assert statement["date_from"] == "2026-01-01"
    assert statement["date_to"] == "2026-01-31"
    # Created in January and not cancelled/draft: 1000 + 300 + 200.
    assert statement["billed_total"] == 1500.0
    # Receipts dated in January only (the December receipt is excluded).
    assert statement["paid_total"] == 400.0
    # Live outstanding: 800 + 300 + 0 + 400.
    assert statement["closing_balance"] == 1500.0
    # opening = closing - billed + paid.
    assert statement["opening_balance"] == 400.0
    assert (
        round(
            statement["opening_balance"]
            + statement["billed_total"]
            - statement["paid_total"],
            2,
        )
        == statement["closing_balance"]
    )

    assert [bill["bill_number"] for bill in statement["bills"]] == [
        "SB-JAN-A", "SB-JAN-C", "SB-JAN-D",
    ]
    assert [payment["amount"] for payment in statement["payments"]] == [200.0, 200.0]
    assert [payment["bill_number"] for payment in statement["payments"]] == [
        "SB-JAN-A", "SB-JAN-D",
    ]
    assert statement["payments"][0]["reference"] == "R-JAN"

    # An empty window still agrees with itself.
    empty = await client_portal.shop_statement(
        date_from="2027-03-01", date_to="2027-03-31",
        scope=resolve_client_scope(shop_session()),
    )
    assert empty["bills"] == [] and empty["payments"] == []
    assert empty["billed_total"] == 0.0 and empty["paid_total"] == 0.0
    assert empty["opening_balance"] == empty["closing_balance"] == 1500.0


async def test_shop_statement_is_isolated_by_shop_and_laundry(mocked_db):
    await seed_shop_bill(
        mocked_db, shop=SHOP_A, total=1000, paid=200, number="SB-A",
        created=_utc(2026, 1, 5),
        payments=[_receipt(200, "2026-01-10T09:00:00+00:00")],
    )
    await seed_shop_bill(
        mocked_db, shop=SHOP_B, total=2500, paid=500, number="SB-B",
        created=_utc(2026, 1, 6),
        payments=[_receipt(500, "2026-01-11T09:00:00+00:00")],
    )
    # Same shop name, different laundry: must never leak into this statement.
    await seed_shop_bill(
        mocked_db, shop=SHOP_A, laundry=OTHER_LAUNDRY, total=9000, number="SB-OTHER-TENANT",
        created=_utc(2026, 1, 7),
        payments=[_receipt(9000, "2026-01-12T09:00:00+00:00")],
    )

    statement = await client_portal.shop_statement(
        date_from="2026-01-01", date_to="2026-01-31",
        scope=resolve_client_scope(shop_session(SHOP_A)),
    )

    assert statement["billed_total"] == 1000.0
    assert statement["paid_total"] == 200.0
    assert statement["closing_balance"] == 800.0
    assert {bill["bill_number"] for bill in statement["bills"]} == {"SB-A"}
    assert {payment["bill_number"] for payment in statement["payments"]} == {"SB-A"}

    # A hotel token cannot ask for a shop statement at all.
    with pytest.raises(HTTPException) as excinfo:
        client_portal.resolve_shop_scope(client_session())
    assert excinfo.value.status_code == 403
