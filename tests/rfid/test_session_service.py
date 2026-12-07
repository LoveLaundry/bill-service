from __future__ import annotations

import pytest

from bill_service.rfid.domain import LinenAlias, ScanMethod
from bill_service.rfid.ids import new_ulid
from bill_service.rfid.memory_repository import MemoryLinenAliasRepository, MemoryScanEventRepository, MemoryScanSessionRepository
from bill_service.rfid.ports import RfidRead
from bill_service.rfid.session_service import ScanSessionService, reconcile

EPC1 = "303975FD591BA93D00000001"
EPC2 = "303975FD591BA93D00000002"
TID = "laundry-a"


def principal(user="user1"):
    return {"user_id": user, "laundry_id": TID, "laundries": [{"id": TID, "status": "ACTIVE"}]}


def make_service(aliases=None):
    s = MemoryScanSessionRepository()
    e = MemoryScanEventRepository()
    a = MemoryLinenAliasRepository(aliases or [])
    return ScanSessionService(s, e, a), s, e, a


async def test_start_pause_resume_stop_complete():
    svc, *_ = make_service()
    session = await svc.start({"session_id": "s1", "operation_type": "inventory", "organization_type": "laundry"}, principal())
    assert session.status.value == "active"
    paused = await svc.pause(session.session_id, tenant_id=TID)
    assert paused.status.value == "paused"
    resumed = await svc.resume(session.session_id, tenant_id=TID)
    assert resumed.status.value == "active"
    stopped = await svc.stop(session.session_id, tenant_id=TID)
    assert stopped.ended_at is not None
    saved, rec = await svc.complete(session.session_id, tenant_id=TID)
    assert saved.status.value == "completed"
    assert rec.progress_percent == 100.0


async def test_submit_reads_counts_detected_missing_unexpected_unknown_duplicate():
    alias1 = LinenAlias(id=new_ulid(), laundry_id=TID, linen_id="L1", method=ScanMethod.RFID, value=EPC1)
    svc, *_ = make_service([alias1])
    session = await svc.start({
        "session_id": "s-scan",
        "organization_type": "hotel",
        "operation_type": "hotel_dispatch",
        "hotel_id": "hotel1",
        "destination_id": TID,
        "destination_type": "laundry",
        "expected_linen_ids": ["L1", "L2"],
        "expected_count": 2,
    }, principal())
    reads = [
        RfidRead(epc=EPC1, reader_id="reader1", antenna_id="1", rssi=-42),
        RfidRead(epc=EPC1, reader_id="reader1"),  # in-batch duplicate
        {"epc": EPC2, "reader_id": "reader1"},   # unknown EPC, not wrong hotel
        {"epc": "not hex", "reader_id": "reader1"},  # invalid event, no batch failure
    ]
    out = await svc.submit_reads(session.session_id, reads, tenant_id=TID, principal=principal(), batch_id="batch1")
    results = out["results"]
    assert any(r["result"] == "detected" and r["linen_id"] == "L1" for r in results)
    assert any(r["result"] == "duplicate" for r in results)
    assert any(r["result"] == "unknown" and r["epc"] == EPC2 for r in results)
    summary = out["summary"]
    assert summary["detected_count"] == 1
    assert summary["missing_linen_ids"] == ["L2"]
    assert summary["missing_count"] == 1
    assert summary["duplicate_read_count"] == 1
    assert summary["unknown_count"] >= 1
    saved, rec = await svc.complete(session.session_id, tenant_id=TID)
    assert saved.status.value == "completed"
    assert rec.missing_linen_ids == ["L2"]


async def test_duplicate_replay_is_idempotent_and_unique_count_stable():
    alias = LinenAlias(id=new_ulid(), laundry_id=TID, linen_id="L1", method=ScanMethod.RFID, value=EPC1)
    svc, *_ = make_service([alias])
    session = await svc.start({"session_id": "replay", "expected_linen_ids": ["L1"], "expected_count": 1}, principal())
    read = RfidRead(epc=EPC1, reader_id="r")
    first = await svc.submit_reads(session.session_id, [read], tenant_id=TID, principal=principal(), batch_id="same-batch")
    second = await svc.submit_reads(session.session_id, [read], tenant_id=TID, principal=principal(), batch_id="same-batch")
    assert any(r["result"] == "detected" for r in first["results"])
    assert second["results"][0]["result"] == "duplicate"
    current = await svc.sessions.find_by_session_id(session.session_id, tenant_id=TID)
    assert current is not None
    assert current.total_unique_epc_count == 1
    assert len(await svc.events.find_by_session(session.session_id, tenant_id=TID)) == 1


async def test_unexpected_count():
    alias = LinenAlias(id=new_ulid(), laundry_id=TID, linen_id="OTHER", method=ScanMethod.RFID, value=EPC1)
    svc, *_ = make_service([alias])
    session = await svc.start({"session_id": "unexpected", "expected_linen_ids": ["L1"], "expected_count": 1}, principal())
    out = await svc.submit_reads(session.session_id, [RfidRead(epc=EPC1, reader_id="r")], tenant_id=TID, principal=principal())
    assert out["results"][0]["result"] == "unexpected"
    assert out["summary"]["unexpected_linen_ids"] == ["OTHER"]
    assert out["summary"]["missing_linen_ids"] == ["L1"]


async def test_cross_tenant_alias_and_spoofed_tenant_fail_closed():
    alias = LinenAlias(id=new_ulid(), laundry_id="laundry-b", linen_id="L1", method=ScanMethod.RFID, value=EPC1)
    svc, *_ = make_service([alias])
    session = await svc.start({"session_id": "x"}, principal())
    out = await svc.submit_reads(session.session_id, [RfidRead(epc=EPC1, reader_id="r")], tenant_id=TID, principal=principal())
    assert out["results"][0]["result"] == "unknown"  # repo must not return laundry-b alias
    with pytest.raises(ValueError):
        await svc.start({"session_id": "spoof", "laundry_id": "laundry-b"}, principal())
    with pytest.raises(ValueError):
        await svc.submit_reads(session.session_id, [], tenant_id="laundry-b", principal=principal())


async def test_optimistic_version_rejects_stale_update():
    svc, repo, *_ = make_service()
    session = await svc.start({"session_id": "version"}, principal())
    ok = await repo.update(session.id, {"location": "x", "version": session.version + 1}, tenant_id=TID, expected_version=session.version)
    assert ok is not None
    stale = await repo.update(session.id, {"location": "y"}, tenant_id=TID, expected_version=session.version)
    assert stale is None


def test_reconcile_pure():
    s = ScanSession(
        id="x", laundry_id=TID, organization_id=TID, organization_type="laundry", user_id="u",
        session_id="x", operation_type="audit", scan_mode="handheld",
        expected_count=3, expected_linen_ids=["1", "2", "3"], detected_linen_ids=["1", "4"],
        total_unique_epc_count=2, duplicate_read_count=2, unknown_epcs=["ABCD"],
    ) if False else None
    # avoid ScanSession verbose construction in pure test; use actual minimal
    from bill_service.rfid.domain import ScanSession
    s = ScanSession(
        id="x", laundry_id=TID, organization_id=TID, organization_type="laundry", user_id="u",
        session_id="x", operation_type="audit", scan_mode="handheld",
        expected_count=3, expected_linen_ids=["1", "2", "3"], detected_linen_ids=["1", "4"],
        total_unique_epc_count=2, duplicate_read_count=2, unknown_epcs=["ABCD"],
    )
    r = reconcile(s)
    assert r.missing_linen_ids == ["2", "3"]
    assert r.unexpected_linen_ids == ["4"]
    assert r.missing_count == 2 and r.unexpected_count == 1
