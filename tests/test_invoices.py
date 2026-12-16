"""Invoices group bills: bills are tagged, retries are idempotent, cancelling
releases the bills, and the hotel portal sees its own invoice only."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from bson import ObjectId
from fastapi import HTTPException

from bill_service.crypto_helper import encrypt_dict, get_search_token
from bill_service.models import InvoiceCreate
from bill_service.routers import client_portal, invoices as invoices_router

LAUNDRY = "lovelaundry"
CLIENT = "Villa 1.2.3"


def _user():
    return {
        "auth_id": "admin-1",
        "user_name": "Admin",
        "role": "ADMIN",
        "laundry_id": LAUNDRY,
        "laundries": [{"id": LAUNDRY, "role": "ADMIN", "status": "ACTIVE"}],
    }


async def _seed_bill(db, *, grand=1000.0, paid=200.0, client=CLIENT):
    oid = ObjectId()
    doc = {
        "_id": oid,
        "laundry_id": LAUNDRY,
        "client_name": client,
        "client_name_search": get_search_token(client),
        "quotation_id": str(ObjectId()),
        "items": [
            {"item_name": "Bed Sheet", "unit_price": 100.0, "quantity": 10, "line_total": 1000.0}
        ],
        "total_quantity": 10,
        "total_amount": grand,
        "grand_total": grand,
        "paid_amount": paid,
        "outstanding_amount": grand - paid,
        "payment_status": "PARTIALLY_PAID",
        "notes": "",
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
    }
    await db["bills_collection"].insert_one(encrypt_dict(doc, ["client_name", "items", "notes"]))
    return str(oid)


async def test_create_marks_bills_and_retry_is_idempotent(mocked_db):
    bill_a = await _seed_bill(mocked_db)
    bill_b = await _seed_bill(mocked_db, grand=500.0, paid=0.0)
    payload = InvoiceCreate(
        invoice_no="INV-TEST-1",
        bill_ids=[bill_a, bill_b],
        date_from="2026-12-01",
        date_to="2026-12-31",
    )

    created = await invoices_router.create_invoice(payload, SimpleNamespace(headers={}), _user())

    assert created["invoice_no"] == "INV-TEST-1"
    assert created["total_amount"] == 1500.0
    assert created["total_paid"] == 200.0
    assert created["total_outstanding"] == 1300.0
    assert await mocked_db["invoices_collection"].count_documents({}) == 1
    for raw in (bill_a, bill_b):
        bill = await mocked_db["bills_collection"].find_one({"_id": ObjectId(raw)})
        assert bill["invoice_no"] == "INV-TEST-1"
        assert bill["invoice_id"] == created["id"]

    # Save then print posts the same invoice again: no duplicate, same id.
    again = await invoices_router.create_invoice(payload, SimpleNamespace(headers={}), _user())
    assert again["id"] == created["id"]
    assert await mocked_db["invoices_collection"].count_documents({}) == 1


async def test_cancel_releases_the_bills(mocked_db):
    bill = await _seed_bill(mocked_db)
    created = await invoices_router.create_invoice(
        InvoiceCreate(invoice_no="INV-CANCEL", bill_ids=[bill]),
        SimpleNamespace(headers={}),
        _user(),
    )

    cancelled = await invoices_router.cancel_invoice(created["id"], _user())

    assert cancelled["status"] == "CANCELLED"
    stored = await mocked_db["bills_collection"].find_one({"_id": ObjectId(bill)})
    assert "invoice_no" not in stored
    assert "invoice_id" not in stored


async def test_invoice_refuses_bills_from_two_hotels(mocked_db):
    bill_a = await _seed_bill(mocked_db)
    bill_b = await _seed_bill(mocked_db, client="Another Hotel")

    with pytest.raises(HTTPException) as raised:
        await invoices_router.create_invoice(
            InvoiceCreate(invoice_no="INV-MIXED", bill_ids=[bill_a, bill_b]),
            SimpleNamespace(headers={}),
            _user(),
        )

    assert raised.value.status_code == 400
    assert "one hotel" in raised.value.detail
    assert await mocked_db["invoices_collection"].count_documents({}) == 0


async def test_hotel_portal_sees_its_invoice_and_the_bill_tag(mocked_db):
    bill = await _seed_bill(mocked_db)
    await invoices_router.create_invoice(
        InvoiceCreate(invoice_no="INV-PORTAL", bill_ids=[bill]),
        SimpleNamespace(headers={}),
        _user(),
    )
    scope = {"laundry_id": LAUNDRY, "client_name": CLIENT, "client_type": "HOTEL"}

    listed = await client_portal.portal_invoices(q=None, status_filter=None, skip=0, limit=50, scope=scope)
    assert listed["total"] == 1
    assert listed["items"][0]["invoice_no"] == "INV-PORTAL"

    detail = await client_portal.portal_invoice_detail(listed["items"][0]["id"], scope=scope)
    assert [entry["id"] for entry in detail["bills"]] == [bill]

    bill_defaults = dict(
        payment_status=None,
        skip=0,
        limit=50,
        q=None,
        date_from=None,
        date_to=None,
        invoiced=None,
        sort=None,
        order=None,
    )
    bills_page = await client_portal.portal_bills(scope=scope, **bill_defaults)
    assert bills_page["items"][0]["invoice_no"] == "INV-PORTAL"
    invoiced_only = await client_portal.portal_bills(scope=scope, **{**bill_defaults, "invoiced": True})
    assert invoiced_only["total"] == 1
    not_invoiced = await client_portal.portal_bills(scope=scope, **{**bill_defaults, "invoiced": False})
    assert not_invoiced["total"] == 0


async def test_resaving_a_fully_invoiced_set_returns_the_existing_invoice(mocked_db):
    """A reloaded page generates a new local invoice number; the bills are
    already on one invoice, so the save must resolve to it instead of 409."""
    bill = await _seed_bill(mocked_db)
    first = await invoices_router.create_invoice(
        InvoiceCreate(invoice_no="INV-FIRST", bill_ids=[bill]),
        SimpleNamespace(headers={}),
        _user(),
    )

    again = await invoices_router.create_invoice(
        InvoiceCreate(invoice_no="INV-SECOND", bill_ids=[bill]),
        SimpleNamespace(headers={}),
        _user(),
    )

    assert again["id"] == first["id"]
    assert again["invoice_no"] == "INV-FIRST"
    assert await mocked_db["invoices_collection"].count_documents({}) == 1
