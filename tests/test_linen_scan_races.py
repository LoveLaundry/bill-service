import asyncio

import pytest
from bson import ObjectId
from fastapi import HTTPException

from bill_service import router_utils
from bill_service.database import main_db
from bill_service.models import LinenScanAction
from bill_service.routers import linens
from bill_service.services.tag_identity import structured_linen_id
from conftest import LAUNDRY_A, tenant_user

LINEN_CODE = structured_linen_id("BEDSHEET", "Single bedsheet", "CG", 1)


async def seed_linen():
    linen_id = ObjectId()
    await main_db.linens_collection.insert_one(
        {
            "_id": linen_id,
            "laundry_id": LAUNDRY_A,
            "linen_id": LINEN_CODE,
            "status": "AT_LAUNDRY",
            "updated_at": "2026-01-01T00:00:00+00:00",
        }
    )
    return linen_id


async def test_concurrent_staff_scans_only_apply_one_transition(mocked_db, monkeypatch):
    linen_object_id = await seed_linen()
    original_owned_linen = linens._owned_linen
    both_reads_complete = asyncio.Event()
    reads = 0

    async def synchronized_owned_linen(oid, current_user, label="Linen not found"):
        nonlocal reads
        result = await original_owned_linen(oid, current_user, label)
        reads += 1
        if reads == 2:
            both_reads_complete.set()
        await both_reads_complete.wait()
        return result

    monkeypatch.setattr(linens, "_owned_linen", synchronized_owned_linen)
    user = tenant_user("scanner", LAUNDRY_A, "STAFF")

    outcomes = await asyncio.gather(
        linens.scan_linen(
            str(linen_object_id), LinenScanAction(action="start_wash"), user
        ),
        linens.scan_linen(
            str(linen_object_id), LinenScanAction(action="start_wash"), user
        ),
        return_exceptions=True,
    )

    assert sum(not isinstance(outcome, BaseException) for outcome in outcomes) == 1
    conflicts = [outcome for outcome in outcomes if isinstance(outcome, HTTPException)]
    assert len(conflicts) == 1
    assert conflicts[0].status_code == 409
    assert await main_db.linen_events_collection.count_documents(
        {"linen_id": LINEN_CODE}
    ) == 1


async def test_concurrent_bulk_scans_report_one_item_conflict(mocked_db, monkeypatch):
    await seed_linen()
    original_find_one = linens.linens_collection.find_one
    both_reads_complete = asyncio.Event()
    reads = 0

    async def synchronized_find_one(*args, **kwargs):
        nonlocal reads
        result = await original_find_one(*args, **kwargs)
        reads += 1
        if reads == 2:
            both_reads_complete.set()
        await both_reads_complete.wait()
        return result

    monkeypatch.setattr(linens.linens_collection, "find_one", synchronized_find_one)
    user = tenant_user("scanner", LAUNDRY_A, "STAFF")

    outcomes = await asyncio.gather(
        linens.bulk_scan_linens([LINEN_CODE], "start_wash", current_user=user),
        linens.bulk_scan_linens([LINEN_CODE], "start_wash", current_user=user),
    )

    assert sorted(outcome["total_processed"] for outcome in outcomes) == [0, 1]
    conflict = next(outcome for outcome in outcomes if outcome["total_errors"])
    assert "changed during this scan" in conflict["errors"][0]["error"]
    assert await main_db.linen_events_collection.count_documents(
        {"linen_id": LINEN_CODE}
    ) == 1


async def test_staff_scan_reports_audit_failure_without_retrying(mocked_db, monkeypatch):
    linen_object_id = await seed_linen()

    async def fail_audit(*args, **kwargs):
        return False

    monkeypatch.setattr(router_utils, "log_audit", fail_audit)

    with pytest.raises(HTTPException) as error:
        await linens.scan_linen(
            str(linen_object_id),
            LinenScanAction(action="start_wash"),
            tenant_user("scanner", LAUNDRY_A, "STAFF"),
        )

    assert error.value.status_code == 503
    assert "Do not retry" in error.value.detail
    linen = await main_db.linens_collection.find_one({"_id": linen_object_id})
    assert linen["status"] == "WASHING"
    assert await main_db.linen_events_collection.count_documents(
        {"linen_id": LINEN_CODE}
    ) == 1
