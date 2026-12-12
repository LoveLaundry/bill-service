"""/health must verify DB reachability and report sync-queue depth; /live is cheap."""
import json

import bill_service.database.connection_manager as connection_manager
from bill_service.main import health, live


async def _fake_ping_ok(role):
    return True


async def _fake_ping_fail(role):
    return False


async def test_live_is_cheap_and_never_fails():
    assert await live() == {"status": "ok"}


async def test_health_ok_reports_queue_depth(monkeypatch, mocked_db):
    monkeypatch.setattr(connection_manager, "ping", _fake_ping_ok)
    await mocked_db["sync_queue_collection"].insert_many(
        [
            {"status": "PENDING", "entity": "bills", "record_id": "1"},
            {"status": "DONE", "entity": "bills", "record_id": "2"},
        ]
    )

    response = await health()
    assert response.status_code == 200
    body = json.loads(response.body)
    assert body["status"] == "ok"
    assert body["database"] == "main"
    assert body["sync_queue_pending"] == 1
    assert body["security"]["rate_limiting"] is True


async def test_health_degraded_returns_503(monkeypatch):
    monkeypatch.setattr(connection_manager, "ping", _fake_ping_fail)

    response = await health()
    assert response.status_code == 503
    body = json.loads(response.body)
    assert body["status"] == "degraded"
    assert body["database"] == "unreachable"
    assert body["sync_queue_pending"] is None
