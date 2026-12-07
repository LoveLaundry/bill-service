from __future__ import annotations

import pytest

from bill_service.rfid.aliases import assert_same_canonical, match_alias, resolve_linen_id
from bill_service.rfid.domain import (
    ConnectionType,
    DeviceType,
    EPC,
    LinenAlias,
    OrganizationType,
    ScanMethod,
    ScanSession,
    normalize_epc,
)
from bill_service.rfid.ids import new_ulid
from bill_service.rfid.ports import FindQuery, RfidReaderAdapter, UnitOfWork


def test_epc_normalization_and_rejection():
    assert normalize_epc("3039:75fd-591b a93d 0000 0001") == "303975FD591BA93D00000001"
    assert EPC("303975fd591ba93d00000001").value == "303975FD591BA93D00000001"
    for bad in ["", "XYZ", "303", "303975FD591BA93D0000000"]:
        with pytest.raises(ValueError):
            EPC(bad)


def test_scan_method_normalization_and_dual():
    assert ScanMethod.normalize("QR") == ScanMethod.QR
    assert ScanMethod.normalize("UHF") == ScanMethod.RFID
    assert ScanMethod.normalize("epc") == ScanMethod.EPC
    assert ScanMethod.normalize("epc").is_rfid
    assert ScanMethod.normalize("rfid").is_rfid
    with pytest.raises(ValueError):
        ScanMethod.normalize("barcode_only_nope")


def test_enum_normalization():
    assert DeviceType.normalize("fixed") == DeviceType.FIXED_GATE
    assert ConnectionType.normalize("poe+") == ConnectionType.POE
    assert OrganizationType.normalize("hotel") == OrganizationType.HOTEL


def test_app_generated_ulid_ids():
    a = new_ulid()
    b = new_ulid()
    assert isinstance(a, str) and len(a) == 26
    assert a != b


def test_qr_and_rfid_alias_resolve_one_canonical_linen_id():
    tid = "laundry-a"
    linen_id = "L001"
    qr = LinenAlias(id=new_ulid(), laundry_id=tid, linen_id=linen_id, method=ScanMethod.QR, value="L001ABC12")
    rfid = LinenAlias(id=new_ulid(), laundry_id=tid, linen_id=linen_id, method=ScanMethod.RFID, value="303975FD591BA93D00000001")
    assert resolve_linen_id(ScanMethod.QR, "L001ABC12", [qr, rfid], tenant_id=tid) == linen_id
    assert resolve_linen_id(ScanMethod.RFID, "3039 75FD-591B A93D 0000 0001", [qr, rfid], tenant_id=tid) == linen_id
    assert resolve_linen_id(ScanMethod.EPC, "303975fd591ba93d00000001", [qr, rfid], tenant_id=tid) == linen_id
    assert assert_same_canonical(qr, rfid, tenant_id=tid) == linen_id
    assert match_alias(ScanMethod.QR, "L001ABC12", [qr, rfid], tenant_id=tid) == qr


def test_alias_fails_closed_unknown_cross_tenant_and_spoofed():
    tid = "laundry-a"
    alias = LinenAlias(id=new_ulid(), laundry_id=tid, linen_id="L1", method=ScanMethod.RFID, value="303975FD591BA93D00000001")
    for method, value, tenant in [
        (ScanMethod.RFID, "303975FD591BA93D00000002", tid),
        (ScanMethod.RFID, "303975FD591BA93D00000001", "laundry-b"),
        (ScanMethod.QR, "303975FD591BA93D00000001", tid),
    ]:
        with pytest.raises(ValueError):
            resolve_linen_id(method, value, [alias], tenant_id=tenant)
    with pytest.raises(ValueError):
        match_alias(ScanMethod.QR, "x", [alias], tenant_id="")


def test_scan_session_domain_shape():
    s = ScanSession(
        id=new_ulid(),
        laundry_id="laundry-a",
        organization_id="hotel-1",
        organization_type=OrganizationType.HOTEL,
        hotel_id="hotel-1",
        user_id="user-1",
        session_id=new_ulid(),
        operation_type="hotel_dispatch",
        scan_mode=DeviceType.HANDHELD,
        identification_method=ScanMethod.RFID,
        expected_count=1000,
        offline_queued=True,
    )
    assert s.total_unique_epc_count == 0
    assert s.duplicate_read_count == 0
    assert s.expected_count == 1000


def test_find_query_requires_tenant_and_caps_limit():
    with pytest.raises(ValueError):
        FindQuery(filters={}, sort=[], tenant_id="")
    q = FindQuery(filters={}, sort=[("created_at", "desc")], tenant_id="laundry-a", limit=999)
    assert q.limit == 100


def test_ports_have_no_driver_or_secret_types():
    assert RfidReaderAdapter.__abstractmethods__
    assert UnitOfWork.__abstractmethods__
    # Construction schemas forbid obvious secrets in public fields
    fields = ScanSession.__dataclass_fields__.keys()
    assert "password" not in fields and "token" not in fields and "key" not in fields
