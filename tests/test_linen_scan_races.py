import asyncio

import pytest
from bson import ObjectId
from fastapi import HTTPException
from pymongo.errors import PyMongoError
from starlette.requests import Request

from bill_service import router_utils
from bill_service.database import main_db
from bill_service.models import HotelLinenScanAction, LinenScanAction
from bill_service.routers import linens, linens_client, linens_common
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
    original_log_audit = router_utils.log_audit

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
    assert linen["_pending_scan_event"]["audit"]["action"] == "scan:start_wash"

    failed_recovery = await linens_common.drain_pending_scan_events()
    assert failed_recovery == {
        "attempted": 1,
        "recovered": 0,
        "failures": 1,
        "pending": 1,
    }

    monkeypatch.setattr(router_utils, "log_audit", original_log_audit)
    recovery = await linens_common.drain_pending_scan_events()
    assert recovery["recovered"] == 1
    assert recovery["pending"] == 0
    assert await main_db.audit_collection.count_documents(
        {"action": "scan:start_wash", "entity_id": str(linen_object_id)}
    ) == 1


async def test_failed_event_write_is_recovered_from_the_linen_marker(
    mocked_db, monkeypatch
):
    linen_object_id = await seed_linen()
    collection = linens_common.linen_events_collection
    original_update_one = collection.update_one

    async def fail_event_write(*args, **kwargs):
        raise PyMongoError("simulated journal outage")

    monkeypatch.setattr(collection, "update_one", fail_event_write)
    with pytest.raises(HTTPException) as error:
        await linens.scan_linen(
            str(linen_object_id),
            LinenScanAction(action="start_wash"),
            tenant_user("scanner", LAUNDRY_A, "STAFF"),
        )

    assert error.value.status_code == 503
    linen = await main_db.linens_collection.find_one({"_id": linen_object_id})
    assert linen["status"] == "WASHING"
    assert linen["_pending_scan_event"]["event"]["to_status"] == "WASHING"
    assert "_pending_scan_event" not in linens_common._serialize(dict(linen))

    monkeypatch.setattr(collection, "update_one", original_update_one)
    recovery = await linens_common.drain_pending_scan_events()

    assert recovery == {
        "attempted": 1,
        "recovered": 1,
        "failures": 0,
        "pending": 0,
    }
    assert await main_db.linen_events_collection.count_documents(
        {"linen_id": LINEN_CODE}
    ) == 1
    assert await main_db.audit_collection.count_documents(
        {"action": "scan:start_wash", "entity_id": str(linen_object_id)}
    ) == 1


def hotel_user():
    return {
        "auth_id": "hotel-scan",
        "user_id": "hotel-scan",
        "user_name": "hotel-scan",
        "role": "HOTEL_MANAGER",
        "token_kind": "client",
        "client_scope": {
            "client_type": "HOTEL",
            "hotel_id": "hotel-1",
            "client_name": "Hotel One",
            "laundry_id": LAUNDRY_A,
        },
    }


async def test_hotel_scan_retry_replays_the_same_transition(mocked_db):
    await main_db.linens_collection.insert_one(
        {
            "_id": ObjectId(),
            "laundry_id": LAUNDRY_A,
            "hotel_id": "hotel-1",
            "linen_id": LINEN_CODE,
            "status": "AT_CLIENT",
        }
    )
    request_scope = {
        "type": "http",
        "method": "POST",
        "path": f"/client-portal/linens/{LINEN_CODE}/scan",
        "headers": [(b"x-idempotency-key", b"hotel-scan-retry-1")],
    }

    first = await linens_client.scan_hotel_linen(
        LINEN_CODE,
        HotelLinenScanAction(action="linen_out"),
        current_user=hotel_user(),
        request=Request(request_scope),
    )
    retry = await linens_client.scan_hotel_linen(
        LINEN_CODE,
        HotelLinenScanAction(action="linen_out"),
        current_user=hotel_user(),
        request=Request(request_scope),
    )

    assert first["status"] == retry["status"] == "COLLECTED"
    assert await main_db.linen_events_collection.count_documents(
        {"linen_id": LINEN_CODE, "idempotency_key": "hotel-scan-retry-1"}
    ) == 1
