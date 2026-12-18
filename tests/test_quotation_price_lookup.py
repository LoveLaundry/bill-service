"""Quotation price lookup shared by the billing legs."""
from types import SimpleNamespace

from bson import ObjectId

from bill_service.crypto_helper import encrypt_dict
from bill_service.models import BillCreate, BillItemIn
from bill_service.routers import bills as bills_router
from bill_service.routers import bills_common
from bill_service.services import quotation_links
from bill_service.routers.bills_common import lookup_quotation_price, normalize_price_name

PRICES = {
    "bath towel": {"price": 120.0, "category": "Linen", "item_name": "Bath Towel"},
    "hand towel": {"price": 60.0, "category": "Linen", "item_name": "Hand Towel"},
}


def test_normalize_price_name_ignores_case_and_whitespace():
    assert normalize_price_name("  Bath   Towel ") == "bath towel"
    assert normalize_price_name("") == ""


def test_lookup_matches_case_and_whitespace_variants():
    assert lookup_quotation_price(PRICES, "BATH  towel")["price"] == 120.0


def test_lookup_keeps_raw_key_compatibility():
    assert lookup_quotation_price({"Bath Towel": {"price": 99.0}}, "Bath Towel")["price"] == 99.0


def test_lookup_uses_a_unique_prefix():
    prices = {"bath towel (white)": {"price": 130.0, "item_name": "Bath Towel (White)"}}
    assert lookup_quotation_price(prices, "Bath Towel")["price"] == 130.0


def test_lookup_refuses_an_ambiguous_prefix():
    prices = {
        "bath towel (white)": {"price": 130.0},
        "bath towel (blue)": {"price": 140.0},
    }
    assert lookup_quotation_price(prices, "Bath Towel") is None


def test_lookup_returns_none_for_an_unknown_item():
    assert lookup_quotation_price(PRICES, "Pillow Case") is None


async def test_billing_reads_the_quotation_service_line_item_contract(monkeypatch):
    quotation_id = ObjectId()
    quotation_doc = encrypt_dict(
        {
            "_id": quotation_id,
            "laundry_id": "acme",
            "client_name": "Hotel One",
            "quotation_title": "Hotel Linen",
            "line_items": [
                {
                    "item_name": "Bed sheet",
                    "category": "Linen",
                    "unit_price": 175.0,
                }
            ],
        },
        bills_common.QUOTATION_SENSITIVE_FIELDS,
    )

    async def find_quotation(asked_id, laundry_id):
        assert asked_id == str(quotation_id)
        assert laundry_id == "acme"
        return quotation_doc

    monkeypatch.setattr(bills_common, "find_quotation_document", find_quotation)
    prices, client_name = await bills_common.get_quotation_prices(
        str(quotation_id), "acme"
    )

    assert client_name == "Hotel One"
    assert prices == {
        "bed sheet": {
            "price": 175.0,
            "category": "Linen",
            "item_name": "Bed sheet",
        }
    }


async def test_bill_uses_the_quotation_service_price_and_persists_it(
    mocked_db, monkeypatch
):
    quotation_id = ObjectId()
    quotation_doc = encrypt_dict(
        {
            "_id": quotation_id,
            "laundry_id": "acme",
            "client_name": "Hotel One",
            "quotation_title": "Hotel Linen",
            "line_items": [
                {
                    "item_name": "Bed sheet",
                    "category": "Linen",
                    "unit_price": 175.0,
                }
            ],
        },
        bills_common.QUOTATION_SENSITIVE_FIELDS,
    )

    async def find_quotation(asked_id, laundry_id):
        assert asked_id == str(quotation_id)
        assert laundry_id == "acme"
        return quotation_doc

    async def no_hotel_link(*_args):
        return None

    monkeypatch.setattr(bills_common, "find_quotation_document", find_quotation)
    monkeypatch.setattr(
        quotation_links,
        "active_hotel_id_for_quotation",
        no_hotel_link,
    )
    user = {
        "auth_id": "billing-admin",
        "role": "ADMIN",
        "laundry_id": "acme",
        "laundries": [{"id": "acme", "role": "ADMIN", "status": "ACTIVE"}],
    }

    created = await bills_router.create_bill(
        BillCreate(
            quotation_id=str(quotation_id),
            client_name="Hotel One",
            items=[
                BillItemIn(
                    item_name="Bed sheet",
                    unit_price=1.0,
                    quantity=2,
                )
            ],
        ),
        user,
        request=SimpleNamespace(headers={}),
    )

    assert created["quotation_id"] == str(quotation_id)
    assert created["items"][0]["unit_price"] == 175.0
    assert created["items"][0]["line_total"] == 350.0
    assert created["grand_total"] == 350.0
