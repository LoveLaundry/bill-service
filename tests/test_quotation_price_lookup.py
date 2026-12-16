"""Quotation price lookup shared by the billing legs."""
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
