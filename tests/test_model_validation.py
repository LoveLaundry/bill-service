"""Request-model validation: money fields must be non-negative and a bill
discount can never exceed the subtotal it is applied to."""
import pytest
from pydantic import ValidationError

from bill_service.models import (
    BillAdjustment,
    BillCreate,
    BillItemIn,
    BillTemplateCreate,
    ShopBillCreate,
    ShopBillItem,
    ShopBillPayment,
    ShopBillUpdate,
)


def _bill_item(**kw):
    base = {"item_name": "Sheet", "unit_price": 100.0, "quantity": 2}
    base.update(kw)
    return BillItemIn(**base)


def _shop_item(**kw):
    base = {"item_name": "Shirt", "unit_price": 50.0, "quantity": 2}
    base.update(kw)
    return ShopBillItem(**base)


# ── ge=0 on money fields ──────────────────────────────────────────────

@pytest.mark.parametrize("field", ["discounts", "transport_fee", "taxes", "additional_charges"])
def test_bill_create_rejects_negative_adjustments(field):
    with pytest.raises(ValidationError):
        BillCreate(client_name="C", items=[_bill_item()], **{field: -1.0})


@pytest.mark.parametrize("field", ["discounts", "transport_fee", "taxes"])
def test_shop_bill_create_rejects_negative_adjustments(field):
    with pytest.raises(ValidationError):
        ShopBillCreate(client_name="C", items=[_shop_item()], **{field: -0.5})


@pytest.mark.parametrize("field", ["discounts", "transport_fee", "taxes"])
def test_shop_bill_update_rejects_negative_adjustments(field):
    with pytest.raises(ValidationError):
        ShopBillUpdate(**{field: -10.0})


def test_bill_template_rejects_negative_adjustments():
    with pytest.raises(ValidationError):
        BillTemplateCreate(name="T", items=[_shop_item()], discounts=-5.0)


def test_bill_adjustment_amount_must_be_non_negative():
    with pytest.raises(ValidationError):
        BillAdjustment(amount=-1.0)
    assert BillAdjustment(amount=0.0).amount == 0.0


# ── discount <= subtotal ──────────────────────────────────────────────

def test_bill_create_rejects_discount_above_subtotal():
    # subtotal = 100 * 2 = 200
    with pytest.raises(ValidationError, match="subtotal"):
        BillCreate(client_name="C", items=[_bill_item()], discounts=250.0)


def test_bill_create_allows_discount_equal_to_subtotal():
    bill = BillCreate(client_name="C", items=[_bill_item()], discounts=200.0)
    assert bill.discounts == 200.0


def test_shop_bill_create_rejects_discount_above_subtotal():
    # subtotal = 50 * 2 = 100
    with pytest.raises(ValidationError, match="subtotal"):
        ShopBillCreate(client_name="C", items=[_shop_item()], discounts=150.0)


def test_bill_template_rejects_discount_above_subtotal():
    with pytest.raises(ValidationError, match="subtotal"):
        BillTemplateCreate(name="T", items=[_shop_item()], discounts=500.0)


def test_shop_bill_item_rejects_fixed_discount_above_line():
    with pytest.raises(ValidationError, match="line subtotal"):
        _shop_item(discount=150.0, discount_type="FIXED")


def test_shop_bill_item_rejects_percent_discount_over_100():
    with pytest.raises(ValidationError, match="100"):
        _shop_item(discount=150.0, discount_type="PERCENT")


def test_shop_bill_item_allows_valid_discounts():
    assert _shop_item(discount=20.0).discount == 20.0
    assert _shop_item(discount=10.0, discount_type="PERCENT").discount == 10.0


# ── amounts ───────────────────────────────────────────────────────────

def test_payment_models_still_reject_non_positive_amounts():
    from datetime import datetime, timezone

    with pytest.raises(ValidationError):
        ShopBillPayment(amount=0, payment_method="CASH", payment_date=datetime.now(timezone.utc))
    with pytest.raises(ValidationError):
        ShopBillPayment(amount=-5, payment_method="CASH", payment_date=datetime.now(timezone.utc))
