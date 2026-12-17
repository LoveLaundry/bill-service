"""Custody filtering for both linen lists.

`CUSTODY_STATUSES` is the one grouping the hotel portal and the staff
inventory share. The staff list composes it with an explicit status; the hotel
list predates it and must keep answering exactly as before.
"""
from bson import ObjectId
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException

from bill_service.routers import linens, linens_client, linens_common

from conftest import LAUNDRY_A, LAUNDRY_B, tenant_user


EXPECTED_GROUPS = {
    "hotel": ["IN_STOCK", "AT_CLIENT"],
    "laundry": ["COLLECTED", "AT_LAUNDRY", "WASHING", "DRYING", "PRESSING", "READY", "DELIVERED"],
    "exception": ["MISSING", "DAMAGED"],
    "retired": ["RETIRED"],
}


def _user():
    return tenant_user("custody-user", LAUNDRY_A, "ADMIN")


def _linen(linen_id, status, *, laundry_id=LAUNDRY_A, client_name="Cinnamon Grand", hotel_id="hotel-1"):
    now = datetime.now(timezone.utc)
    return {
        "_id": ObjectId(),
        "laundry_id": laundry_id,
        "linen_id": linen_id,
        "category": "BEDSHEET",
        "item_type": "Sheet",
        "client_name": client_name,
        "hotel_id": hotel_id,
        "status": status,
        "condition": "NEW",
        "wash_count": 0,
        "created_at": now,
        "updated_at": now,
    }


async def _seed_all_statuses(mocked_db):
    statuses = [s for group in EXPECTED_GROUPS.values() for s in group]
    docs = [_linen(f"BSG-A{index:04d}AA", status) for index, status in enumerate(statuses)]
    await mocked_db["linens_collection"].insert_many(docs)
    return statuses


async def _list(**overrides):
    kwargs = dict(
        search=None,
        category=None,
        status_filter=None,
        custody_filter=None,
        client_name=None,
        condition=None,
        sort_by="created_at",
        sort_order="asc",
        skip=0,
        limit=500,
        current_user=_user(),
    )
    kwargs.update(overrides)
    return await linens.list_linens(**kwargs)


# ── the grouping has exactly one definition ──────────────────────────────────


def test_custody_groups_keep_the_portal_mapping():
    assert linens_common.CUSTODY_STATUSES == EXPECTED_GROUPS
    assert linens_client.CUSTODY_STATUSES is linens_common.CUSTODY_STATUSES
    assert linens.CUSTODY_STATUSES is linens_common.CUSTODY_STATUSES


# ── staff inventory ──────────────────────────────────────────────────────────


async def test_staff_list_filters_each_custody_group(mocked_db):
    statuses = await _seed_all_statuses(mocked_db)

    everything = await _list()
    assert everything.total == len(statuses)

    for custody, expected in EXPECTED_GROUPS.items():
        listed = await _list(custody_filter=custody)
        assert {item.status for item in listed.items} == set(expected), custody
        assert listed.total == len(expected)


async def test_custody_is_case_and_whitespace_insensitive(mocked_db):
    await _seed_all_statuses(mocked_db)

    listed = await _list(custody_filter="  Laundry ")

    assert {item.status for item in listed.items} == set(EXPECTED_GROUPS["laundry"])


async def test_custody_and_status_intersect(mocked_db):
    await _seed_all_statuses(mocked_db)

    narrowed = await _list(custody_filter="laundry", status_filter="WASHING")
    assert [item.status for item in narrowed.items] == ["WASHING"]
    assert narrowed.total == 1

    # A status outside the chosen custody group matches nothing, not everything.
    empty = await _list(custody_filter="hotel", status_filter="WASHING")
    assert empty.items == []
    assert empty.total == 0


async def test_unknown_custody_is_a_400(mocked_db):
    with pytest.raises(HTTPException) as err:
        await _list(custody_filter="moon")

    assert err.value.status_code == 400
    assert "moon" in err.value.detail


# ── stats breakdown ─────────────────────────────────────────────────────────


async def test_stats_break_down_custody(mocked_db):
    statuses = await _seed_all_statuses(mocked_db)
    await mocked_db["linens_collection"].insert_many([
        # A status outside the grouping is still counted, as `unknown`.
        _linen("BSG-A9999AA", "SOMETHING_ELSE"),
        # Another tenant's linens never reach this laundry's breakdown.
        _linen("BSG-B0001AA", "WASHING", laundry_id=LAUNDRY_B),
        _linen("BSG-B0002AA", "AT_CLIENT", laundry_id=LAUNDRY_B),
    ])

    stats = await linens.get_linen_stats(_user())

    assert stats.custody.hotel == 2
    assert stats.custody.laundry == 7
    assert stats.custody.exception == 2
    assert stats.custody.retired == 1
    assert stats.custody.unknown == 1
    # The breakdown agrees with the tenant-scoped total the endpoint already reported.
    assert stats.total == len(statuses) + 1
    assert sum(stats.custody.model_dump().values()) == stats.total
    # The existing per-status fields are untouched.
    assert stats.in_stock == 1
    assert stats.washing == 1
    assert stats.retired == 1


# ── hotel portal stays exactly as it was ─────────────────────────────────────


def _hotel_scope():
    return {"laundry_id": LAUNDRY_A, "client_name": "Cinnamon Grand", "hotel_id": "hotel-1"}


async def _list_hotel(**overrides):
    kwargs = dict(
        search=None,
        status_filter=None,
        custody_filter=None,
        skip=0,
        limit=50,
        scope=_hotel_scope(),
    )
    kwargs.update(overrides)
    return await linens_client.list_hotel_linens(**kwargs)


async def test_hotel_list_filters_by_custody(mocked_db):
    await _seed_all_statuses(mocked_db)

    hotel = await _list_hotel(custody_filter="hotel")
    assert {item["status"] for item in hotel["items"]} == {"IN_STOCK", "AT_CLIENT"}
    assert hotel["total"] == 2

    narrowed = await _list_hotel(custody_filter="hotel", status_filter="at_client")
    assert [item["status"] for item in narrowed["items"]] == ["AT_CLIENT"]

    with pytest.raises(HTTPException) as err:
        await _list_hotel(custody_filter="moon")
    assert err.value.status_code == 400
