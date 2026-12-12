"""Concurrency tests for shop-bill record-payment.

record_payment used to read the whole document, append to ``payments`` in
memory and ``$set`` the merged result back — two concurrent payments each
computed from the same stale snapshot, so the second write silently erased
the first payment's balance update (the ``payments`` entry survived only if
both happened to merge). The CAS-guarded write in shop_bills.py recomputes
from the freshest document on every attempt, so concurrent payments can no
longer lose each other's balance updates.
"""
import asyncio
from datetime import datetime, timezone

import pytest
from bson import ObjectId
from fastapi import HTTPException

from bill_service.crypto_helper import decrypt_dict
from bill_service.models import ShopBillPayment
from bill_service.routers import shop_bills
from conftest import LAUNDRY_A, tenant_user

SENSITIVE = shop_bills.SENSITIVE_FIELDS


def _now():
    return datetime.now(timezone.utc)


async def _seed_bill(mocked_db, grand_total=100.0):
    now = _now()
    result = await mocked_db["shop_bills_collection"].insert_one(
        shop_bills._enc(
            {
                "laundry_id": LAUNDRY_A,
                "bill_number": "SB-TEST0001",
                "client_name": "Concurrency Client",
                "items": [],
                "total_quantity": 0,
                "total_amount": grand_total,
                "discounts": 0,
                "transport_fee": 0,
                "taxes": 0,
                "grand_total": grand_total,
                "status": "PENDING",
                "payment_status": "PENDING",
                "paid_amount": 0.0,
                "outstanding_amount": grand_total,
                "payments": [],
                "locked": False,
                "created_at": now,
                "updated_at": now,
            }
        )
    )
    return str(result.inserted_id)


def _payment(amount):
    return ShopBillPayment(
        amount=amount,
        payment_method="CASH",
        payment_date=_now(),
        reference=None,
        notes=None,
    )


async def _post_payment(bill_id, amount):
    return await shop_bills.record_payment(
        bill_id, _payment(amount), current_user=tenant_user("pay-tester", LAUNDRY_A)
    )


async def _read_bill(mocked_db, bill_id):
    raw = await mocked_db["shop_bills_collection"].find_one({"_id": ObjectId(bill_id)})
    return shop_bills._dec(raw)


async def test_concurrent_payments_accumulate_without_losing_updates(mocked_db):
    bill_id = await _seed_bill(mocked_db, grand_total=100.0)

    results = await asyncio.gather(
        _post_payment(bill_id, 30.0),
        _post_payment(bill_id, 40.0),
        return_exceptions=True,
    )

    assert all(not isinstance(r, Exception) for r in results), results
    bill = await _read_bill(mocked_db, bill_id)
    assert len(bill["payments"]) == 2
    assert bill["paid_amount"] == pytest.approx(70.0)
    assert bill["outstanding_amount"] == pytest.approx(30.0)
    assert bill["payment_status"] == "PARTIALLY_PAID"


async def test_concurrent_payments_cannot_overpay(mocked_db):
    bill_id = await _seed_bill(mocked_db, grand_total=100.0)

    results = await asyncio.gather(
        _post_payment(bill_id, 60.0),
        _post_payment(bill_id, 60.0),
        return_exceptions=True,
    )

    successful = [r for r in results if not isinstance(r, Exception)]
    rejected = [r for r in results if isinstance(r, HTTPException)]
    assert len(successful) == 1
    assert len(rejected) == 1
    assert rejected[0].status_code == 400

    bill = await _read_bill(mocked_db, bill_id)
    assert len(bill["payments"]) == 1
    assert bill["paid_amount"] == pytest.approx(60.0)
    assert bill["outstanding_amount"] == pytest.approx(40.0)


async def test_payment_on_paid_bill_is_rejected(mocked_db):
    bill_id = await _seed_bill(mocked_db, grand_total=50.0)
    await _post_payment(bill_id, 50.0)

    with pytest.raises(HTTPException) as exc:
        await _post_payment(bill_id, 10.0)
    assert exc.value.status_code == 400

    bill = await _read_bill(mocked_db, bill_id)
    assert bill["payment_status"] == "PAID"
    assert len(bill["payments"]) == 1
