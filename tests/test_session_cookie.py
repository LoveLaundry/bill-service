"""httpOnly session cookie auth (Phase 4.24).

bill-service verifies the same JWTs user-service mints. The staff and client
dependencies must accept the ``ll_session`` cookie as a Bearer alternative so
the hotel/shop apps can drop the token from ``localStorage``.
"""
import pytest
from fastapi import HTTPException
from starlette.requests import Request

from bill_service.auth_helper import (
    create_access_token,
    get_current_client,
    get_current_user,
    token_from_request,
)
from bill_service.ll_common.auth import SESSION_COOKIE_NAME


def _request(headers=None, cookies=None, scheme="http"):
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    for key, value in (cookies or {}).items():
        raw.append((b"cookie", f"{key}={value}".encode()))
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/x",
            "headers": raw,
            "scheme": scheme,
            "server": ("testserver", 80),
            "client": ("127.0.0.1", 5000),
        }
    )


def _staff_token():
    return create_access_token(
        {"user_id": "u1", "auth_id": "staff1", "role": "ADMIN", "user_name": "Staff"}
    )


def _client_token():
    return create_access_token(
        {
            "user_id": "c1",
            "auth_id": "cinnamon",
            "user_name": "Front Desk",
            "role": "HOTEL_MANAGER",
            "platform_admin": False,
            "token_kind": "client",
            "client_scope": {
                "laundry_id": "lovelaundry",
                "client_name": "Cinnamon Grand",
                "client_type": "HOTEL",
                "hotel_id": None,
                "shop_id": None,
            },
        }
    )


# ── staff dependency ─────────────────────────────────────────────────────


def test_staff_user_accepts_the_cookie():
    payload = get_current_user(_request(cookies={SESSION_COOKIE_NAME: _staff_token()}))
    assert payload["auth_id"] == "staff1"


def test_staff_user_still_accepts_bearer():
    payload = get_current_user(
        _request(headers={"Authorization": f"Bearer {_staff_token()}"})
    )
    assert payload["auth_id"] == "staff1"


def test_staff_user_rejects_missing_credentials():
    with pytest.raises(HTTPException) as exc:
        get_current_user(_request())
    assert exc.value.status_code == 401


def test_staff_user_rejects_a_client_token_in_the_cookie():
    with pytest.raises(HTTPException) as exc:
        get_current_user(_request(cookies={SESSION_COOKIE_NAME: _client_token()}))
    assert exc.value.status_code == 403


# ── client dependency ────────────────────────────────────────────────────


async def test_client_session_accepts_the_cookie(mocked_db):
    await mocked_db["client_accounts_collection"].insert_one(
        {
            "laundry_id": "lovelaundry",
            "auth_id": "cinnamon",
            "client_name": "Cinnamon Grand",
            "client_type": "HOTEL",
            "hotel_id": None,
            "shop_id": None,
            "user_name": "Front Desk",
            "role_id": "HOTEL_MANAGER",
            "status": "active",
        }
    )
    payload = await get_current_client(
        _request(cookies={SESSION_COOKIE_NAME: _client_token()})
    )
    assert payload["client_scope"]["client_name"] == "Cinnamon Grand"
    assert payload["client_scope"]["laundry_id"] == "lovelaundry"


async def test_client_session_still_accepts_bearer(mocked_db):
    await mocked_db["client_accounts_collection"].insert_one(
        {
            "laundry_id": "lovelaundry",
            "auth_id": "cinnamon",
            "client_name": "Cinnamon Grand",
            "client_type": "HOTEL",
            "hotel_id": None,
            "shop_id": None,
            "user_name": "Front Desk",
            "role_id": "HOTEL_MANAGER",
            "status": "active",
        }
    )
    payload = await get_current_client(
        _request(headers={"Authorization": f"Bearer {_client_token()}"})
    )
    assert payload["auth_id"] == "cinnamon"


async def test_client_session_rejects_missing_credentials():
    with pytest.raises(HTTPException) as exc:
        await get_current_client(_request())
    assert exc.value.status_code == 401
