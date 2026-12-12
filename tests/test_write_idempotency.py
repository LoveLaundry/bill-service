"""Endpoint-level idempotency: retried writes replay instead of duplicating."""
from datetime import datetime, timezone

import pytest
from starlette.requests import Request

from bill_service.models import ShopBillCreate, ShopBillPayment
from bill_service.routers import shop_bills
from conftest import LAUNDRY_A, tenant_user


def _req(key=None, path="/shop-bills"):
    headers = []
    if key is not None:
        headers.append((b"x-idempotency-key", key.encode()))
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": path,
            "headers": headers,
            "query_string": b"",
            "server": ("test", 80),
            "client": ("test", 123),
        }
    )


def _user():
    return tenant_user("idem-user", LAUNDRY_A, "ADMIN")


def _payload():
    return ShopBillCreate(
        client_name="Hotel Idem",
        items=[{"item_name": "Sheet", "unit_price": 10.0, "quantity": 2}],
    )


async def test_create_bill_replays_on_retry(mocked_db):
    request = _req("create-key-1")

    first = await shop_bills.create_bill(_payload(), current_user=_user(), request=request)
    second = await shop_bills.create_bill(_payload(), current_user=_user(), request=request)

    assert first["id"] == second["id"]
    assert await mocked_db["shop_bills_collection"].count_documents({}) == 1


async def test_create_bill_without_key_still_creates_each_time(mocked_db):
    first = await shop_bills.create_bill(_payload(), current_user=_user(), request=_req())
    second = await shop_bills.create_bill(_payload(), current_user=_user(), request=_req())
    assert first["id"] != second["id"]
    assert await mocked_db["shop_bills_collection"].count_documents({}) == 2


async def test_record_payment_replays_on_retry(mocked_db):
    created = await shop_bills.create_bill(_payload(), current_user=_user())
    bill_id = created["id"]
    path = f"/shop-bills/{bill_id}/record-payment"
    request = _req("pay-key-1", path=path)
    payment = ShopBillPayment(
        amount=5.0,
        payment_method="CASH",
        payment_date=datetime.now(timezone.utc),
    )

    first = await shop_bills.record_payment(bill_id, payment, current_user=_user(), request=request)
    second = await shop_bills.record_payment(bill_id, payment, current_user=_user(), request=request)

    assert first["id"] == second["id"]
    bill = await mocked_db["shop_bills_collection"].find_one({})
    dec = shop_bills._dec(bill)
    assert len(dec["payments"]) == 1
    assert dec["paid_amount"] == pytest.approx(5.0)


async def test_record_payment_key_is_scoped_per_bill(mocked_db):
    """The same idempotency key on a different bill must not replay."""
    a = await shop_bills.create_bill(_payload(), current_user=_user())
    b = await shop_bills.create_bill(_payload(), current_user=_user())
    payment = ShopBillPayment(
        amount=5.0,
        payment_method="CASH",
        payment_date=datetime.now(timezone.utc),
    )

    await shop_bills.record_payment(
        a["id"], payment, current_user=_user(), request=_req("shared-key", f"/shop-bills/{a['id']}/record-payment")
    )
    result = await shop_bills.record_payment(
        b["id"], payment, current_user=_user(), request=_req("shared-key", f"/shop-bills/{b['id']}/record-payment")
    )
    dec = shop_bills._dec(await mocked_db["shop_bills_collection"].find_one({"bill_number": result["bill_number"]}))
    assert len(dec["payments"]) == 1
