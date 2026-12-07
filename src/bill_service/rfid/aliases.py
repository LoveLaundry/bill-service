"""QR + RFID alias resolution: many identifiers, one canonical linen_id."""
from __future__ import annotations

from .domain import EPC, LinenAlias, ScanMethod, normalize_epc

NOT_FOUND = "Linen not found"


def method_family(method: ScanMethod | str) -> ScanMethod:
    m = ScanMethod.normalize(method)
    return ScanMethod.RFID if m.is_rfid else m


def normalize_alias_value(method: ScanMethod | str, value: str) -> str:
    m = ScanMethod.normalize(method)
    if m.is_rfid:
        return normalize_epc(value)
    v = (value or "").strip()
    if not v:
        raise ValueError("identifier is required")
    return v


def match_alias(method: ScanMethod | str, value: str, aliases: list[LinenAlias], *, tenant_id: str) -> LinenAlias | None:
    m = ScanMethod.normalize(method)
    tid = (tenant_id or "").strip().lower()
    if not tid:
        raise ValueError("tenant_id/laundry_id is required")
    normalized = normalize_alias_value(m, value)
    wanted_family = method_family(m)
    for alias in aliases:
        if alias.deleted_at is not None:
            continue
        if (alias.laundry_id or "").strip().lower() != tid:
            continue
        if method_family(alias.method) != wanted_family:
            continue
        if alias.value != normalized:
            continue
        return alias
    return None


def resolve_linen_id(method: ScanMethod | str, value: str, aliases: list[LinenAlias], *, tenant_id: str) -> str:
    alias = match_alias(method, value, aliases, tenant_id=tenant_id)
    if alias is None:
        raise ValueError(NOT_FOUND)
    return alias.linen_id


def assert_same_canonical(qr_alias: LinenAlias, rfid_alias: LinenAlias, *, tenant_id: str) -> str:
    """QR + RFID aliases for same linen resolve to one id; never create duplicate."""
    qr_linen = resolve_linen_id(ScanMethod.QR, qr_alias.value, [qr_alias], tenant_id=tenant_id)
    rfid_linen = resolve_linen_id(ScanMethod.RFID, rfid_alias.value, [rfid_alias], tenant_id=tenant_id)
    if qr_linen != rfid_linen:
        raise ValueError(NOT_FOUND)
    return qr_linen
