"""Acceptance tests for TODO checklist `prompt-gatepass-monthly-billnumber`."""

from datetime import datetime, timezone

from bill_service.crypto_helper import get_search_token
from bill_service.services import monthly_sync
from bill_service.services.hotel_code import (
    derive_hotel_code,
    format_bill_number,
    prefix_bill_number,
    strip_prefix,
)

CLIENT = "Ramada Hotel"
Y, MO, DAY = 2026, 9, 1


# ---------------------------------------------------------------------------
# Hotel code + prefix helpers
# ---------------------------------------------------------------------------
def test_derive_hotel_code_stable_and_prefix_idempotent():
    assert derive_hotel_code("Ramada Hotel") == "RH"
    assert derive_hotel_code("Cinnamon Grand") == "CG"
    assert derive_hotel_code("") == "UNK"

    stored = prefix_bill_number("Ramada Hotel", "1001")
    assert stored == "RH-1001"
    assert prefix_bill_number("Ramada Hotel", "RH-1001") == "RH-1001"
    assert prefix_bill_number("Ramada Hotel", stored) == stored
    assert prefix_bill_number("Ramada Hotel", "1001") == prefix_bill_number(
        "Ramada Hotel", prefix_bill_number("Ramada Hotel", "1001")
    )
    # empty value untouched
    assert prefix_bill_number("Ramada Hotel", "") == ""


def test_format_bill_number_include_prefix_strip_keep():
    assert format_bill_number("RH-1001", include_prefix=True) == "RH-1001"
    assert format_bill_number("RH-1001", include_prefix=False) == "1001"
    assert strip_prefix("RH-1001") == "1001"
    assert format_bill_number("RH-1001", include_prefix=True) != strip_prefix("RH-1001")
    # Legacy un-prefixed values are untouched in both modes.
    assert format_bill_number("1001", include_prefix=True) == "1001"
    assert format_bill_number("1001", include_prefix=False) == "1001"
    assert format_bill_number(None, include_prefix=True) is None
    assert format_bill_number(None, include_prefix=False) is None


def _collect_api_routes(routes):
    """FastAPI here registers included routers lazily (_IncludedRouter)."""
    collected = []
    for route in routes:
        path = getattr(route, "path", "")
        if path:
            collected.append(route)
        original = getattr(route, "original_router", None)
        if original is not None:
            collected.extend(_collect_api_routes(original.routes))
    return collected


def test_every_print_data_endpoint_accepts_include_prefix():
    from bill_service.main import app

    print_data_routes = [
        route
        for route in _collect_api_routes(app.routes)
        if route.path.endswith("print-data") or route.path.endswith("bulk-print-data")
    ]
    assert print_data_routes, "no print-data endpoints discovered"

    missing = [
        route.path
        for route in print_data_routes
        if "include_prefix" not in {param.name for param in route.dependant.query_params}
    ]
    assert not missing, f"print-data endpoints missing include_prefix: {missing}"


# ---------------------------------------------------------------------------
# Manual gate pass -> monthly back-sync
# ---------------------------------------------------------------------------
def _gp(gp_id: str, **overrides) -> dict:
    base = {
        "id": gp_id,
        "client_name": CLIENT,
        "receiving_date": datetime(Y, MO, DAY, 12, tzinfo=timezone.utc),
        "manual_bill_number": "RH-1001",
        "manual_gate_pass_number": "GP-1",
        "gate_pass_number": "GP-1",
        "alrs_number": "ALRS-1",
        "origin": {"kind": "manual"},
        "items": [
            {
                "item_name": "Towel",
                "specification": None,
                "received_qty": 2,
                "piece_count": 2,
            }
        ],
    }
    base.update(overrides)
    return base


async def _insert_month(mocked_db, *, status="EMPTY", day_state=None, client=CLIENT):
    day_key = str(DAY)
    days = {}
    if day_state is not None or status != "EMPTY":
        base_day = {
            "day": DAY,
            "date": f"{Y:04d}-{MO:02d}-{DAY:02d}",
            "status": status,
            "total_qty": 0,
            "quantities": {},
            "piece_quantities": {},
            "gate_pass_ids": [],
            "delivery_ids": [],
            "rewash_ids": [],
            "bill_number": None,
            "gate_pass_number": None,
            "alrs_number": None,
        }
        if day_state:
            base_day.update(day_state)
        days[day_key] = base_day
    doc = {
        "client_name": client,
        "client_name_search": get_search_token(client),
        "kind": "receiving",
        "year": Y,
        "month": MO,
        "quotation_id": None,
        "days": days,
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
    }
    await mocked_db["monthly_entries_collection"].insert_one(doc)


async def _day(mocked_db, client=CLIENT):
    month_doc = await mocked_db["monthly_entries_collection"].find_one(
        {
            "client_name_search": get_search_token(client),
            "kind": "receiving",
            "year": Y,
            "month": MO,
        }
    )
    assert month_doc is not None
    return (month_doc.get("days") or {}).get(str(DAY))


async def test_sync_manual_gate_pass_empty_day(mocked_db):
    await _insert_month(mocked_db, status="EMPTY")
    changed = await monthly_sync.sync_gate_pass_to_monthly(_gp("gp-empty"))
    assert changed is True
    day = await _day(mocked_db)
    assert day["status"] == "CONFIRMED"
    assert day["gate_pass_ids"] == ["gp-empty"]
    assert day["quantities"] == {"Towel||": 2}
    assert day["piece_quantities"] == {"Towel||": 2}
    assert day["bill_number"] == "RH-1001"
    assert day["gate_pass_number"] == "GP-1"
    assert day["alrs_number"] == "ALRS-1"


async def test_sync_manual_gate_pass_draft_day_merges_and_promotes(mocked_db):
    await _insert_month(
        mocked_db,
        status="DRAFT",
        day_state={
            "quantities": {"Other||": 1},
            "piece_quantities": {"Other||": 1},
            "bill_number": None,
        },
    )
    changed = await monthly_sync.sync_gate_pass_to_monthly(_gp("gp-draft"))
    assert changed is True
    day = await _day(mocked_db)
    assert day["status"] == "CONFIRMED"
    assert day["gate_pass_ids"] == ["gp-draft"]
    assert day["quantities"]["Other||"] == 1
    assert day["quantities"]["Towel||"] == 2
    assert day["bill_number"] == "RH-1001"


async def test_sync_manual_gate_pass_confirmed_already_linked_noop(mocked_db):
    await _insert_month(
        mocked_db,
        status="CONFIRMED",
        day_state={"gate_pass_ids": ["gp-linked"], "quantities": {"Towel||": 2}},
    )
    changed = await monthly_sync.sync_gate_pass_to_monthly(_gp("gp-linked"))
    assert changed is False
    day = await _day(mocked_db)
    assert day["gate_pass_ids"] == ["gp-linked"]


async def test_sync_manual_gate_pass_confirmed_with_other_passes_appends(mocked_db):
    await _insert_month(
        mocked_db,
        status="CONFIRMED",
        day_state={"gate_pass_ids": ["gp-other"], "quantities": {"Towel||": 1}},
    )
    changed = await monthly_sync.sync_gate_pass_to_monthly(_gp("gp-new"))
    assert changed is True
    day = await _day(mocked_db)
    assert day["status"] == "CONFIRMED"
    assert sorted(day["gate_pass_ids"]) == ["gp-new", "gp-other"]


async def test_sync_manual_gate_pass_cancelled_day_skipped(mocked_db):
    await _insert_month(mocked_db, status="CANCELLED", day_state={"gate_pass_ids": []})
    before = await _day(mocked_db)
    changed = await monthly_sync.sync_gate_pass_to_monthly(_gp("gp-cancelled"))
    assert changed is False
    day = await _day(mocked_db)
    assert day == before


async def test_monthly_generated_gate_pass_not_resynced(mocked_db):
    await _insert_month(mocked_db, status="EMPTY")
    changed = await monthly_sync.sync_gate_pass_to_monthly(
        _gp("gp-monthly", origin={"kind": "monthly"})
    )
    assert changed is False
    day = await _day(mocked_db)
    assert not (day or {}).get("gate_pass_ids")


async def test_update_monthly_day_references_propagates(mocked_db):
    await _insert_month(
        mocked_db,
        status="CONFIRMED",
        day_state={
            "gate_pass_ids": ["gp-ref"],
            "bill_number": "OLD",
            "gate_pass_number": "OLD-GP",
            "alrs_number": "OLD-ALRS",
        },
    )
    changed = await monthly_sync.update_monthly_day_references(
        _gp(
            "gp-ref",
            manual_bill_number="RH-2002",
            manual_gate_pass_number="GP-2",
            gate_pass_number="GP-2",
            alrs_number="ALRS-2",
        )
    )
    assert changed is True
    day = await _day(mocked_db)
    assert day["bill_number"] == "RH-2002"
    assert day["gate_pass_number"] == "GP-2"
    assert day["alrs_number"] == "ALRS-2"


async def test_update_monthly_day_references_monthly_generated_noop(mocked_db):
    await _insert_month(
        mocked_db, status="CONFIRMED", day_state={"gate_pass_ids": ["gp-m"]}
    )
    changed = await monthly_sync.update_monthly_day_references(
        _gp("gp-m", origin={"kind": "monthly"}, manual_bill_number="X")
    )
    assert changed is False


# ---------------------------------------------------------------------------
# include_prefix strip/keep on EVERY print-data endpoint (actual output)
# ---------------------------------------------------------------------------
from conftest import LAUNDRY_A, tenant_user  # noqa: E402

from bill_service.models import (  # noqa: E402
    BillCreate,
    BillItemIn,
    GatePassCreate,
    GatePassItem,
)
from bill_service.routers import bills as bills_router  # noqa: E402
from bill_service.routers import gatepasses as gatepasses_router  # noqa: E402
from bill_service.routers import monthly as monthly_router  # noqa: E402
from bill_service.routers import shop_bills as shop_bills_router  # noqa: E402
from bill_service.services.gate_pass_records import create_gate_pass_record  # noqa: E402
from bson import ObjectId  # noqa: E402
from starlette.requests import Request  # noqa: E402

USER = tenant_user(laundry_id=LAUNDRY_A)


def _req():
    return Request(
        {"type": "http", "method": "POST", "path": "/x", "headers": [],
         "query_string": b"", "server": ("test", 80), "client": ("test", 123)}
    )


async def test_bills_print_data_include_prefix(mocked_db):
    created = await bills_router.create_bill(
        BillCreate(client_name=CLIENT, items=[BillItemIn(item_name="Towel", unit_price=5, quantity=4)]),
        USER, request=_req(),
    )
    bid = created["id"]
    await mocked_db["bills_collection"].update_one(
        {"_id": ObjectId(bid)},
        {"$set": {"manual_bill_number": "RH-1001", "manual_gate_pass_number": "RH-GP1", "alrs_number": "RH-A1"}},
    )
    stripped = await bills_router.print_bill_data(bid, include_prefix=False, current_user=USER)
    kept = await bills_router.print_bill_data(bid, include_prefix=True, current_user=USER)
    for field, keep_value in (("manual_bill_number","RH-1001"),("manual_gate_pass_number","RH-GP1"),("alrs_number","RH-A1")):
        stripped_value = {"RH-1001":"1001","RH-GP1":"GP1","RH-A1":"A1"}[keep_value]
        assert stripped[field] == stripped_value, field
        assert kept[field] == keep_value, field


async def test_gatepass_print_data_include_prefix(mocked_db):
    payload = GatePassCreate(
        gate_pass_number="GP-ACCEPT-1",
        manual_gate_pass_number="RH-GP1",
        manual_bill_number="RH-1001",
        alrs_number="RH-A1",
        client_name=CLIENT,
        receiving_date=datetime(Y, MO, DAY, 12, tzinfo=timezone.utc),
        received_by="tester",
        items=[GatePassItem(item_name="Towel", client_qty=2, received_qty=2)],
    )
    created = await create_gate_pass_record(payload, USER, laundry_id=LAUNDRY_A)
    gid = created["id"]
    stripped = await gatepasses_router.print_gate_pass_data(gid, include_prefix=False, current_user=USER)
    kept = await gatepasses_router.print_gate_pass_data(gid, include_prefix=True, current_user=USER)
    for field in ("manual_bill_number", "manual_gate_pass_number", "alrs_number"):
        assert kept[field] == created[field], field
        assert stripped[field] != kept[field], field
        assert "-" in kept[field], field


async def test_monthly_print_data_include_prefix(mocked_db):
    print_client = "Print-Prefix Hotel"
    await mocked_db["monthly_entries_collection"].insert_one(
        {
            "client_name": print_client,
            "client_name_search": get_search_token(print_client),
            "kind": "receiving",
            "year": Y,
            "month": MO,
            "laundry_id": LAUNDRY_A,
            "quotation_id": None,
            "days": {
                str(DAY): {
                    "day": DAY,
                    "status": "CONFIRMED",
                    "gate_pass_ids": ["x"],
                    "bill_number": "RH-1001",
                    "gate_pass_number": "RH-GP1",
                    "alrs_number": "RH-A1",
                }
            },
            "created_at": datetime.now(timezone.utc),
            "updated_at": datetime.now(timezone.utc),
        }
    )
    stripped = await monthly_router.get_monthly_print_data(
        "receiving", print_client, Y, MO, include_prefix=False, current_user=USER
    )
    kept = await monthly_router.get_monthly_print_data(
        "receiving", print_client, Y, MO, include_prefix=True, current_user=USER
    )
    day_stripped = next(d for d in stripped["days"] if d["day"] == DAY)
    day_kept = next(d for d in kept["days"] if d["day"] == DAY)
    assert day_stripped["bill_number"] == "1001"
    assert day_kept["bill_number"] == "RH-1001"
    assert day_stripped["gate_pass_number"] == "GP1"
    assert day_kept["gate_pass_number"] == "RH-GP1"
    assert day_stripped["alrs_number"] == "A1"
    assert day_kept["alrs_number"] == "RH-A1"


async def test_shop_bill_print_data_include_prefix(mocked_db):
    oid = ObjectId()
    await mocked_db["shop_bills_collection"].insert_one(
        {"_id": oid, "laundry_id": LAUNDRY_A, "bill_number": "RH-1001", "client_name": "X"}
    )
    stripped = await shop_bills_router.print_data(str(oid), include_prefix=False, current_user=USER)
    kept = await shop_bills_router.print_data(str(oid), include_prefix=True, current_user=USER)
    assert stripped["bill_number"] == "1001"
    assert kept["bill_number"] == "RH-1001"


async def test_shop_bill_bulk_print_data_include_prefix(mocked_db):
    oid = ObjectId()
    await mocked_db["shop_bills_collection"].insert_one(
        {"_id": oid, "laundry_id": LAUNDRY_A, "bill_number": "RH-1001", "client_name": "X"}
    )
    stripped = await shop_bills_router.bulk_print(
        body={"bill_ids": [str(oid)]}, include_prefix=False, current_user=USER
    )
    kept = await shop_bills_router.bulk_print(
        body={"bill_ids": [str(oid)]}, include_prefix=True, current_user=USER
    )
    assert stripped["bills"][0]["bill_number"] == "1001"
    assert kept["bills"][0]["bill_number"] == "RH-1001"


async def test_shop_legacy_invoice_print_data_include_prefix(mocked_db):
    oid = ObjectId()
    await mocked_db["legacy_invoices_collection"].insert_one(
        {"_id": oid, "laundry_id": LAUNDRY_A, "invoice_number": "INV-1",
         "entries": [{"bill_number": "RH-1001"}]}
    )
    stripped = await shop_bills_router.print_legacy_invoice_data(
        str(oid), include_prefix=False, current_user=USER
    )
    kept = await shop_bills_router.print_legacy_invoice_data(
        str(oid), include_prefix=True, current_user=USER
    )
    assert stripped["entries"][0]["bill_number"] == "1001"
    assert kept["entries"][0]["bill_number"] == "RH-1001"
