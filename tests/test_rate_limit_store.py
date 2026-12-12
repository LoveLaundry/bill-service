"""RateLimitStore: shared Mongo counters + bounded memory fallback (3.15)."""
import pytest
from mongomock_motor import AsyncMongoMockClient

from bill_service.rate_limit_store import RateLimitStore


@pytest.fixture
def mongo_store():
    return RateLimitStore(
        collection=AsyncMongoMockClient()["db"]["rate_limit_counters"]
    )


async def test_memory_path_limits_then_blocks(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_STORE", "memory")
    store = RateLimitStore(collection=None)
    for _ in range(3):
        allowed, _ = await store.hit("k", 3, 60)
        assert allowed
    allowed, retry = await store.hit("k", 3, 60)
    assert not allowed
    assert retry > 0


async def test_mongo_counters_are_shared_across_instances(mongo_store, monkeypatch):
    """Two store objects on one collection see the same counts — the point
    of the shared store is cross-instance limiting."""
    monkeypatch.setenv("RATE_LIMIT_STORE", "mongo")
    other = RateLimitStore(collection=mongo_store._collection)
    for _ in range(2):
        assert (await mongo_store.hit("shared", 2, 60))[0]
    assert not (await other.hit("shared", 2, 60))[0]


async def test_mongo_path_writes_ttl_expiry(mongo_store, monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_STORE", "mongo")
    await mongo_store.hit("ttl", 5, 60)
    doc = await mongo_store._collection.find_one({"_id": {"$regex": "^ttl:"}})
    assert doc is not None
    assert doc["expire_at"] is not None


async def test_store_failure_falls_back_to_memory(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_STORE", "mongo")

    class Boom:
        async def find_one_and_update(self, *a, **k):
            raise RuntimeError("db down")

    store = RateLimitStore(collection=Boom())
    allowed, _ = await store.hit("fb", 5, 60)
    assert allowed  # fail-open via bounded memory fallback


async def test_env_memory_forces_local_path_even_with_collection(mongo_store, monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_STORE", "memory")
    allowed, _ = await mongo_store.hit("forced", 1, 60)
    assert allowed
    # Second hit in the same window must hit the in-memory counter, not mongo.
    allowed, _ = await mongo_store.hit("forced", 1, 60)
    assert not allowed
