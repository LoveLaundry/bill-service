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
    assert cancelled["payment_status"] == "CANCELLED"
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
    await mocked_db["payments_collection"].insert_one(
        encrypt_dict(
            {
                "laundry_id": LAUNDRY,
                "client_name_search": get_search_token(CLIENT),
                "bill_id": bill,
                "amount": 250.0,
                "payment_date": datetime.now(timezone.utc),
                "payment_method": "CASH",
                "reference": "R-1",
            },
            ["client_name", "notes"],
        )
    )
    scope = {"laundry_id": LAUNDRY, "client_name": CLIENT, "client_type": "HOTEL"}

    listed = await client_portal.portal_invoices(q=None, status_filter=None, payment_status=None, sort=None, order=None, skip=0, limit=50, scope=scope)
    assert listed["total"] == 1
    assert listed["items"][0]["invoice_no"] == "INV-PORTAL"

    detail = await client_portal.portal_invoice_detail(listed["items"][0]["id"], scope=scope)
    assert [entry["id"] for entry in detail["bills"]] == [bill]
    assert [payment["amount"] for payment in detail["payments"]] == [250.0]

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


async def test_bill_payment_updates_the_invoice_automatically(mocked_db):
    """Bills are the ledger: paying them must move the invoice's paid state."""
    from bill_service.models import PaymentCreate
    from bill_service.routers import bills_payments

    bill = await _seed_bill(mocked_db, grand=1000.0, paid=0.0)
    created = await invoices_router.create_invoice(
        InvoiceCreate(invoice_no="INV-AUTO", bill_ids=[bill]),
        SimpleNamespace(headers={}),
        _user(),
    )
    pay = lambda amount: bills_payments.create_payment(
        bill,
        PaymentCreate(amount=amount, payment_method="CASH", payment_date=datetime.now(timezone.utc)),
        _user(),
        request=SimpleNamespace(headers={}),
    )

    await pay(400.0)
    invoice = await invoices_router.refresh_invoice_totals(created["id"])
    assert invoice["total_paid"] == 400.0
    assert invoice["total_outstanding"] == 600.0
    assert invoice["payment_status"] == "PARTIALLY_PAID"
    stored = await mocked_db["bills_collection"].find_one({"_id": ObjectId(bill)})
    assert stored["invoice_payment_status"] == "PARTIALLY_PAID"

    await pay(600.0)
    invoice = await invoices_router.refresh_invoice_totals(created["id"])
    assert invoice["total_paid"] == 1000.0
    assert invoice["total_outstanding"] == 0.0
    assert invoice["payment_status"] == "PAID"
    stored = await mocked_db["bills_collection"].find_one({"_id": ObjectId(bill)})
    assert stored["invoice_payment_status"] == "PAID"


async def test_invoice_payment_marks_its_bills(mocked_db):
    """The other direction: paying an invoice pays the bills it groups."""
    from bill_service.models import InvoicePaymentCreate

    bill = await _seed_bill(mocked_db, grand=1000.0, paid=0.0)
    created = await invoices_router.create_invoice(
        InvoiceCreate(invoice_no="INV-PAY", bill_ids=[bill]),
        SimpleNamespace(headers={}),
        _user(),
    )

    partial = await invoices_router.pay_invoice(
        created["id"],
        InvoicePaymentCreate(amount=250.0, payment_method="CASH", payment_date=datetime.now(timezone.utc)),
        SimpleNamespace(headers={}),
        _user(),
    )
    assert partial["total_paid"] == 250.0
    assert partial["payment_status"] == "PARTIALLY_PAID"
    stored = await mocked_db["bills_collection"].find_one({"_id": ObjectId(bill)})
    assert stored["paid_amount"] == 250.0
    assert stored["payment_status"] == "PARTIALLY_PAID"

    settled = await invoices_router.pay_invoice(
        created["id"],
        InvoicePaymentCreate(amount=750.0, payment_method="CASH", payment_date=datetime.now(timezone.utc)),
        SimpleNamespace(headers={}),
        _user(),
    )
    assert settled["total_paid"] == 1000.0
    assert settled["payment_status"] == "PAID"
    stored = await mocked_db["bills_collection"].find_one({"_id": ObjectId(bill)})
    assert stored["payment_status"] == "PAID"

    receipts = await invoices_router.list_invoice_payments(created["id"], _user())
    assert len(receipts["items"]) == 2
    assert sum(receipt["amount"] for receipt in receipts["items"]) == 1000.0

    with pytest.raises(HTTPException):
        await invoices_router.pay_invoice(
            created["id"],
            InvoicePaymentCreate(amount=10.0, payment_method="CASH", payment_date=datetime.now(timezone.utc)),
            SimpleNamespace(headers={}),
            _user(),
        )


async def test_same_local_number_for_other_bills_is_renumbered(mocked_db):
    """Two devices can mint the same local INV number; they must never fold
    into one invoice and leave the second bill uninvoiced."""
    bill_a = await _seed_bill(mocked_db)
    bill_b = await _seed_bill(mocked_db, grand=700.0, paid=0.0)

    first = await invoices_router.create_invoice(
        InvoiceCreate(invoice_no="INV-COLLIDE", bill_ids=[bill_a]),
        SimpleNamespace(headers={}),
        _user(),
    )
    second = await invoices_router.create_invoice(
        InvoiceCreate(invoice_no="INV-COLLIDE", bill_ids=[bill_b]),
        SimpleNamespace(headers={}),
        _user(),
    )

    assert second["id"] != first["id"]
    assert second["invoice_no"] != "INV-COLLIDE"
    assert await mocked_db["invoices_collection"].count_documents({}) == 2
    stored = await mocked_db["bills_collection"].find_one({"_id": ObjectId(bill_b)})
    assert stored["invoice_no"] == second["invoice_no"]


async def test_invoice_payment_retry_with_the_same_key_pays_once(mocked_db):
    """A timed-out request retried with the same idempotency key must not
    record the payment twice."""
    from bill_service.models import InvoicePaymentCreate

    bill = await _seed_bill(mocked_db, grand=1000.0, paid=0.0)
    created = await invoices_router.create_invoice(
        InvoiceCreate(invoice_no="INV-IDEM", bill_ids=[bill]),
        SimpleNamespace(headers={}),
        _user(),
    )
    request = SimpleNamespace(
        headers={"X-Idempotency-Key": "pay-once"},
        url=SimpleNamespace(path=f"/invoices/{created['id']}/payments"),
    )
    payload = InvoicePaymentCreate(amount=200.0, payment_method="CASH", payment_date=datetime.now(timezone.utc))

    first = await invoices_router.pay_invoice(created["id"], payload, request, _user())
    second = await invoices_router.pay_invoice(created["id"], payload, request, _user())

    assert first["total_paid"] == 200.0
    assert second["total_paid"] == 200.0
    stored = await mocked_db["bills_collection"].find_one({"_id": ObjectId(bill)})
    assert stored["paid_amount"] == 200.0


async def test_hotel_portal_lists_receipts_with_bill_and_invoice(mocked_db):
    bill = await _seed_bill(mocked_db)
    await invoices_router.create_invoice(
        InvoiceCreate(invoice_no="INV-RCPT", bill_ids=[bill]),
        SimpleNamespace(headers={}),
        _user(),
    )
    await mocked_db["payments_collection"].insert_one(
        encrypt_dict(
            {
                "laundry_id": LAUNDRY,
                "client_name_search": get_search_token(CLIENT),
                "bill_id": bill,
                "amount": 300.0,
                "payment_date": datetime.now(timezone.utc),
                "payment_method": "CASH",
                "reference": "R-9",
                "status": "CONFIRMED",
            },
            ["client_name", "notes"],
        )
    )
    scope = {"laundry_id": LAUNDRY, "client_name": CLIENT, "client_type": "HOTEL"}

    listed = await client_portal.portal_payments(
        date_from=None, date_to=None, skip=0, limit=50, scope=scope
    )

    assert listed["total"] == 1
    receipt = listed["items"][0]
    assert receipt["amount"] == 300.0
    assert receipt["payment_method"] == "CASH"
    assert receipt["reference"] == "R-9"
    assert receipt["invoice_no"] == "INV-RCPT"


async def test_hotel_can_dispute_the_invoice_document(mocked_db):
    bill = await _seed_bill(mocked_db)
    created = await invoices_router.create_invoice(
        InvoiceCreate(invoice_no="INV-DISP", bill_ids=[bill]),
        SimpleNamespace(headers={}),
        _user(),
    )
    scope = {"laundry_id": LAUNDRY, "client_name": CLIENT, "client_type": "HOTEL"}

    dispute = await client_portal.create_invoice_document_dispute(
        created["id"],
        client_portal.InvoiceDisputeCreate(reason="Amount looks wrong"),
        scope=scope,
    )
    assert dispute["invoice_id"] == created["id"]
    assert dispute["invoice_no"] == "INV-DISP"

    listed = await client_portal.list_invoice_disputes(
        status=None, invoice_id=created["id"], bill_id=None, skip=0, limit=50, scope=scope
    )
    assert listed["total"] == 1

    with pytest.raises(HTTPException) as raised:
        await client_portal.create_invoice_document_dispute(
            created["id"],
            client_portal.InvoiceDisputeCreate(reason="Again"),
            scope=scope,
        )
    assert raised.value.status_code == 409

    stored = await mocked_db["invoices_collection"].find_one({"_id": ObjectId(created["id"])})
    assert stored["has_open_dispute"] is True

    from bill_service.routers import disputes as disputes_router

    await disputes_router.resolve_dispute(
        dispute["id"],
        disputes_router.DisputeResolve(status="RESOLVED", resolution_note="Checked"),
        _user(),
    )
    stored = await mocked_db["invoices_collection"].find_one({"_id": ObjectId(created["id"])})
    assert stored["has_open_dispute"] is False


async def test_staff_dispute_queue_lists_and_resolves(mocked_db):
    from bill_service.routers import disputes as disputes_router

    await mocked_db["invoice_disputes_collection"].insert_one(
        {
            "laundry_id": LAUNDRY,
            "client_name": CLIENT,
            "client_name_search": get_search_token(CLIENT),
            "invoice_id": str(ObjectId()),
            "invoice_no": "INV-QUEUE",
            "reason": "Amount looks wrong",
            "amount": 250.0,
            "status": "OPEN",
            "created_at": datetime.now(timezone.utc),
            "updated_at": datetime.now(timezone.utc),
        }
    )
    user = {**_user(), "laundries": [{"id": LAUNDRY, "role": "ADMIN", "status": "ACTIVE"}]}

    queue = await disputes_router.list_disputes(
        status="OPEN", client_name=None, q=None, skip=0, limit=50, current_user=user
    )
    assert queue["total"] == 1
    assert queue["items"][0]["invoice_no"] == "INV-QUEUE"

    resolved = await disputes_router.resolve_dispute(
        queue["items"][0]["id"],
        disputes_router.DisputeResolve(status="RESOLVED", resolution_note="Re-issued the invoice"),
        user,
    )
    assert resolved["status"] == "RESOLVED"
    assert resolved["resolution_note"] == "Re-issued the invoice"

    open_only = await disputes_router.list_disputes(
        status="OPEN", client_name=None, q=None, skip=0, limit=50, current_user=user
    )
    assert open_only["total"] == 0


async def test_hotel_statement_balances_invoices_and_receipts(mocked_db):
    bill = await _seed_bill(mocked_db, grand=1000.0, paid=200.0)
    await invoices_router.create_invoice(
        InvoiceCreate(invoice_no="INV-STMT", bill_ids=[bill]),
        SimpleNamespace(headers={}),
        _user(),
    )
    await mocked_db["payments_collection"].insert_one(
        encrypt_dict(
            {
                "laundry_id": LAUNDRY,
                "client_name_search": get_search_token(CLIENT),
                "bill_id": bill,
                "amount": 150.0,
                "payment_date": datetime.now(timezone.utc),
                "payment_method": "CASH",
                "reference": "R-STMT",
            },
            ["client_name", "notes"],
        )
    )
    scope = {"laundry_id": LAUNDRY, "client_name": CLIENT, "client_type": "HOTEL"}

    statement = await client_portal.portal_statement(date_from=None, date_to=None, scope=scope)

    assert statement["date_from"].endswith("-01")
    assert statement["invoiced_total"] == 1000.0
    assert statement["paid_total"] == 150.0
    assert statement["closing_balance"] == 800.0
    # opening + invoiced - paid = closing
    assert statement["opening_balance"] == -50.0
    assert [entry["invoice_no"] for entry in statement["invoices"]] == ["INV-STMT"]
    assert [entry["amount"] for entry in statement["payments"]] == [150.0]
    assert statement["disputes"] == []

    await client_portal.create_invoice_document_dispute(
        statement["invoices"][0]["id"],
        client_portal.InvoiceDisputeCreate(reason="Period looks wrong"),
        scope=scope,
    )
    statement = await client_portal.portal_statement(date_from=None, date_to=None, scope=scope)
    assert [entry["reason"] for entry in statement["disputes"]] == ["Period looks wrong"]
