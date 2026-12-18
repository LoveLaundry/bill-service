"""Cron sync-drain endpoint: secret-gated, drains the MAIN->SECONDARY queue."""
import pytest

from bill_service.routers import cron
from bill_service.services import synchronization_service

_SECRET = "test-cron-secret"


@pytest.fixture
def cron_secret(monkeypatch):
    monkeypatch.setenv("CRON_SECRET", _SECRET)


async def test_disabled_without_cron_secret(monkeypatch):
    monkeypatch.delenv("CRON_SECRET", raising=False)
    with pytest.raises(Exception) as exc:
        await cron.sync_drain(authorization="Bearer anything")
    assert getattr(exc.value, "status_code", None) == 404


async def test_rejects_missing_and_wrong_token(cron_secret):
    with pytest.raises(Exception) as exc:
        await cron.sync_drain(authorization="")
    assert getattr(exc.value, "status_code", None) == 401

    with pytest.raises(Exception) as exc:
        await cron.sync_drain(authorization="Bearer wrong")
    assert getattr(exc.value, "status_code", None) == 401


async def test_drains_queue_and_reports_pending(cron_secret, monkeypatch, mocked_db):
    calls = []

    async def fake_drain(limit: int = 50) -> int:
        calls.append(limit)
        return 3

    monkeypatch.setattr(synchronization_service, "drain_due_jobs", fake_drain)

    await mocked_db["sync_queue_collection"].insert_many(
        [
            {"status": "PENDING", "entity": "bills", "record_id": "1"},
            {"status": "SYNCING", "entity": "bills", "record_id": "2"},
            {"status": "DONE", "entity": "bills", "record_id": "3"},
        ]
    )

    result = await cron.sync_drain(authorization=f"Bearer {_SECRET}")

    assert result == {
        "processed": 3,
        "pending": 2,
        "linen_scans": {
            "attempted": 0,
            "recovered": 0,
            "failures": 0,
            "pending": 0,
        },
    }
    assert calls == [50]


async def test_route_is_mounted_on_app():
    from bill_service.main import app

    paths = app.openapi()["paths"]
    assert "/cron/sync-drain" in paths
    assert "get" in paths["/cron/sync-drain"]
