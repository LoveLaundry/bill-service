"""Role/side enforcement for the authoritative linen scan endpoints."""

import pytest
from fastapi import HTTPException

from bill_service.scan_policy import (
    assert_scan_action_allowed,
    allowed_scan_actions,
    normalise_scan_action,
    require_linen_scan_access,
    scan_side,
)
from conftest import LAUNDRY_A, platform_user, tenant_user


def hotel_user():
    return {
        "auth_id": "hotel-scan",
        "user_name": "hotel-scan",
        "role": "HOTEL_MANAGER",
        "client_type": "HOTEL",
        "hotel_id": "hotel-1",
        "laundry_id": LAUNDRY_A,
        "token_kind": "client",
    }


@pytest.mark.parametrize(
    ("principal", "side"),
    [
        (hotel_user(), "hotel"),
        (tenant_user("staff", LAUNDRY_A, "STAFF"), "laundry"),
        (platform_user("admin", LAUNDRY_A), "platform"),
        ({"role": "LAUNDRY_AUDITOR", "laundry_id": LAUNDRY_A}, "unknown"),
        ({"user_name": "nobody"}, "unknown"),
    ],
)
def test_scan_side_is_conservative(principal, side):
    assert scan_side(principal) == side


def test_linen_out_is_an_explicit_hotel_action_alias():
    assert normalise_scan_action("linen-out") == "collect"
    assert normalise_scan_action("Linen-Out") == "collect"
    assert normalise_scan_action("linenout") == "collect"

    assert assert_scan_action_allowed(hotel_user(), "linen_out") == "collect"
    assert assert_scan_action_allowed(hotel_user(), "mark_damaged") == "mark_damaged"


def test_hotel_cannot_drive_laundry_actions():
    with pytest.raises(HTTPException) as err:
        assert_scan_action_allowed(hotel_user(), "start_wash")
    assert err.value.status_code == 403


def test_client_scope_takes_precedence_over_platform_claims():
    principal = hotel_user()
    principal.update(
        role="PLATFORM_ADMIN",
        platform_admin=True,
        support_entry=True,
        client_scope={"client_type": "HOTEL", "laundry_id": LAUNDRY_A},
    )

    assert scan_side(principal) == "hotel"
    with pytest.raises(HTTPException) as err:
        assert_scan_action_allowed(principal, "start_wash")
    assert err.value.status_code == 403


def test_laundry_cannot_drive_hotel_actions():
    laundry = tenant_user("staff", LAUNDRY_A, "STAFF")
    with pytest.raises(HTTPException) as err:
        assert_scan_action_allowed(laundry, "linen_out")
    assert err.value.status_code == 403
    assert "start_wash" in allowed_scan_actions(laundry)
    assert "mark_missing" in allowed_scan_actions(laundry)


def test_unrecognized_tenant_role_cannot_scan():
    principal = {"role": "LAUNDRY_AUDITOR", "laundry_id": LAUNDRY_A}

    with pytest.raises(HTTPException) as err:
        assert_scan_action_allowed(principal, "start_wash")

    assert err.value.status_code == 403


def test_platform_override_and_unknown_action():
    admin = platform_user("admin", LAUNDRY_A)
    assert assert_scan_action_allowed(admin, "linen_out") == "collect"
    assert assert_scan_action_allowed(admin, "start_wash") == "start_wash"
    with pytest.raises(HTTPException) as err:
        assert_scan_action_allowed(admin, "not_an_action")
    assert err.value.status_code == 400


def test_unknown_principals_are_rejected_by_the_coarse_gate():
    with pytest.raises(HTTPException) as err:
        require_linen_scan_access({"user_name": "nobody"})
    assert err.value.status_code == 403
    assert require_linen_scan_access(hotel_user()) == hotel_user()
