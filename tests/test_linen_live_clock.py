"""QR scans and linen field changes must advance a per-laundry live clock.

Other sessions poll this clock and refetch; a missed bump leaves every other
user looking at stale status after a scan.
"""
from bill_service.models import LinenCreate, LinenScanAction, LinenUpdate
from bill_service.routers import linens
from conftest import LAUNDRY_A, LAUNDRY_B, platform_user, tenant_user


def ua():
    return platform_user("clock-a", LAUNDRY_A)


def ub():
    return tenant_user("clock-b", LAUNDRY_B, "ADMIN")


async def _unrestricted():
    """These tests pin clock behaviour, not admin-defined legality."""
    from bill_service.database.main_db import company_settings_collection

    await company_settings_collection.insert_one(
        {"key": "main", "laundry_id": LAUNDRY_A, "linen_transition_rules": {"violation_mode": "block", "rules": []}}
    )


async def test_scan_advances_live_clock_for_that_laundry_only(mocked_db):
    await _unrestricted()
    made = await linens.create_linen(
        LinenCreate(category="Bed", item_type="Sheet", client_name="Hotel X", hotel_id="clock-hotel", hotel_code="G"), ua()
    )
    before_a = await linens.get_live_clock(ua())
    before_b = await linens.get_live_clock(ub())

    await linens.scan_linen(made["id"], LinenScanAction(action="collect"), ua())

    after_a = await linens.get_live_clock(ua())
    after_b = await linens.get_live_clock(ub())
    assert after_a["clock"] > before_a["clock"]
    assert after_b["clock"] == before_b["clock"]


async def test_parameter_patch_advances_live_clock(mocked_db):
    made = await linens.create_linen(
        LinenCreate(category="Bed", item_type="Sheet", client_name="Hotel X", hotel_id="clock-hotel", hotel_code="G"), ua()
    )
    before = await linens.get_live_clock(ua())
    await linens.update_linen(
        made["id"], LinenUpdate(location="Press table", notes="rewash"), ua()
    )
    after = await linens.get_live_clock(ua())
    assert after["clock"] > before["clock"]


async def test_bulk_scan_advances_live_clock_once(mocked_db):
    await _unrestricted()
    first = await linens.create_linen(
        LinenCreate(category="Bed", item_type="Sheet", client_name="Hotel X", hotel_id="clock-hotel", hotel_code="G"), ua()
    )
    second = await linens.create_linen(
        LinenCreate(category="Bed", item_type="Duvet", client_name="Hotel X", hotel_id="clock-hotel", hotel_code="G"), ua()
    )
    before = await linens.get_live_clock(ua())
    await linens.bulk_scan_linens(
        [first["linen_id"], second["linen_id"]],
        "receive",
        location="Intake",
        user=None,
        current_user=ua(),
    )
    after = await linens.get_live_clock(ua())
    assert after["clock"] == before["clock"] + 1
