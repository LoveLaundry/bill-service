"""RFID scan session + reconciliation service (Phase 2)."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Optional

from ..tenancy import resolve_laundry_id
from .domain import (
    DiscrepancyType,
    OrganizationType,
    ScanEvent,
    ScanMethod,
    ScanSession,
    SessionStatus,
    normalize_epc,
    utcnow,
)
from .ids import new_ulid
from .ports import LinenAliasRepository, RfidRead, ScanEventRepository, ScanSessionRepository

NOT_FOUND = "Scan session not found"
CONFLICT = "Scan session changed; refresh and retry"


@dataclass(slots=True)
class ScanReconciliation:
    expected_count: int
    detected_count: int
    unique_detected_count: int
    missing_count: int
    unexpected_count: int
    unknown_count: int
    duplicate_read_count: int
    progress_percent: float
    missing_linen_ids: list[str]
    unexpected_linen_ids: list[str]
    unknown_epcs: list[str]


@dataclass(slots=True)
class ScanReadResult:
    epc: str
    result: str
    linen_id: Optional[str] = None
    discrepancy: Optional[DiscrepancyType] = None
    scan_id: Optional[str] = None


def reconcile(session: ScanSession) -> ScanReconciliation:
    expected = sorted({x for x in session.expected_linen_ids if x})
    detected = sorted({x for x in session.detected_linen_ids if x})
    missing = sorted(set(expected) - set(detected)) if expected else []
    unexpected = sorted(set(detected) - set(expected)) if expected else []
    target = len(expected) if expected else session.expected_count
    progress = 100.0 if target == 0 else round(min(100.0, (len(detected) / target) * 100), 2)
    return ScanReconciliation(
        expected_count=session.expected_count,
        detected_count=len(detected),
        unique_detected_count=session.total_unique_epc_count,
        missing_count=len(missing) if expected else max(0, session.expected_count - len(detected)),
        unexpected_count=len(unexpected),
        unknown_count=len(session.unknown_epcs),
        duplicate_read_count=session.duplicate_read_count,
        progress_percent=progress,
        missing_linen_ids=missing,
        unexpected_linen_ids=unexpected,
        unknown_epcs=sorted(set(session.unknown_epcs)),
    )


def _trusted_tenant(principal: dict, payload: Optional[dict] = None) -> str:
    tenant_id = resolve_laundry_id(principal)
    payload = payload or {}
    for key in ("laundry_id", "tenant_id", "organization_id", "organization"):
        # organization_id is organization inside tenant; don't confuse it with laundry scope.
        if key in ("organization_id", "organization"):
            continue
        if key in payload and payload.get(key):
            requested = str(payload[key]).strip().lower()
            if requested != tenant_id:
                raise ValueError(NOT_FOUND)
    if payload.get("laundry_id") or payload.get("tenant_id"):
        requested = str(payload.get("laundry_id") or payload.get("tenant_id")).strip().lower()
        if requested != tenant_id:
            raise ValueError(NOT_FOUND)
    return tenant_id


def _user_id(principal: dict) -> str:
    uid = str(principal.get("user_id") or principal.get("auth_id") or "").strip()
    if not uid:
        raise ValueError("Authenticated user is required")
    return uid


class ScanSessionService:
    def __init__(self, sessions: ScanSessionRepository, events: ScanEventRepository, aliases: LinenAliasRepository):
        self.sessions = sessions
        self.events = events
        self.aliases = aliases

    async def start(self, payload: dict, principal: dict) -> ScanSession:
        tenant_id = _trusted_tenant(principal, payload)
        organization_id = str(payload.get("organization_id") or principal.get("organization_id") or payload.get("hotel_id") or payload.get("shop_id") or "").strip()
        if not organization_id:
            organization_id = tenant_id  # laundry operation default; hotels/shops set explicit org
        organization_type = OrganizationType.normalize(payload.get("organization_type") or payload.get("organization") or "laundry")
        device_type = payload.get("device_type") or payload.get("scan_mode") or "handheld"
        identification_method = ScanMethod.normalize(payload.get("identification_method") or payload.get("method") or "rfid")
        expected_linen_ids = sorted({str(x).strip() for x in (payload.get("expected_linen_ids") or []) if str(x).strip()})
        expected_count = payload.get("expected_count")
        expected_count = len(expected_linen_ids) if expected_count is None else max(0, int(expected_count))
        session = ScanSession(
            id=new_ulid(),
            laundry_id=tenant_id,
            organization_id=organization_id,
            organization_type=organization_type,
            hotel_id=payload.get("hotel_id"),
            shop_id=payload.get("shop_id"),
            destination_id=payload.get("destination_id") or payload.get("to_organization_id"),
            destination_type=payload.get("destination_type"),
            source_id=payload.get("source_id"),
            source_type=payload.get("source_type"),
            user_id=_user_id(principal),
            session_id=str(payload.get("session_id") or new_ulid()).strip(),
            operation_type=str(payload.get("operation_type") or payload.get("action") or "inventory").strip().lower(),
            scan_mode=device_type,
            identification_method=identification_method,
            device_type=device_type,
            device_id=payload.get("device_id"),
            scanner_id=payload.get("scanner_id"),
            reader_id=payload.get("reader_id"),
            location=payload.get("location"),
            expected_count=expected_count,
            expected_linen_ids=expected_linen_ids,
            status=SessionStatus.ACTIVE,
            offline_queued=bool(payload.get("offline_queued")),
        )
        return await self.sessions.create(session, tenant_id=tenant_id)

    async def _get_active(self, session_id: str, tenant_id: str, *, allow_paused: bool = False) -> ScanSession:
        session = await self.sessions.find_by_session_id(session_id, tenant_id=tenant_id)
        if session is None:
            raise ValueError(NOT_FOUND)
        ok = session.status == SessionStatus.ACTIVE or (allow_paused and session.status == SessionStatus.PAUSED)
        if not ok:
            raise ValueError("Scan session is not active")
        return session

    async def _save_transition(self, session: ScanSession, status: SessionStatus, *, stop: bool = False, complete: bool = False) -> ScanSession:
        old_version = session.version
        session.status = status
        session.version += 1
        if status == SessionStatus.PAUSED and not complete:
            session.paused_at = utcnow()
        if status == SessionStatus.ACTIVE:
            session.paused_at = None
        if stop or complete:
            session.ended_at = utcnow()
        updated = await self.sessions.update(
            session.id,
            {"status": session.status.value, "paused_at": session.paused_at, "ended_at": session.ended_at, "version": session.version},
            tenant_id=session.laundry_id,
            expected_version=old_version,
        )
        if updated is None:
            raise ValueError(CONFLICT)
        updated.status = SessionStatus.normalize(updated.status)
        return updated

    async def pause(self, session_id: str, *, tenant_id: str, principal: dict | None = None) -> ScanSession:
        s = await self._get_active(session_id, tenant_id)
        return await self._save_transition(s, SessionStatus.PAUSED)

    async def resume(self, session_id: str, *, tenant_id: str, principal: dict | None = None) -> ScanSession:
        s = await self.sessions.find_by_session_id(session_id, tenant_id=tenant_id)
        if s is None:
            raise ValueError(NOT_FOUND)
        if s.status != SessionStatus.PAUSED:
            raise ValueError("Only paused scan sessions can resume")
        return await self._save_transition(s, SessionStatus.ACTIVE)

    async def stop(self, session_id: str, *, tenant_id: str, principal: dict | None = None) -> ScanSession:
        s = await self.sessions.find_by_session_id(session_id, tenant_id=tenant_id)
        if s is None:
            raise ValueError(NOT_FOUND)
        if s.status not in {SessionStatus.ACTIVE, SessionStatus.PAUSED}:
            raise ValueError("Scan session cannot stop in current state")
        return await self._save_transition(s, SessionStatus.PAUSED, stop=True)

    async def complete(self, session_id: str, *, tenant_id: str, principal: dict | None = None) -> tuple[ScanSession, ScanReconciliation]:
        s = await self.sessions.find_by_session_id(session_id, tenant_id=tenant_id)
        if s is None:
            raise ValueError(NOT_FOUND)
        if s.status == SessionStatus.COMPLETED:
            return s, reconcile(s)
        if s.status not in {SessionStatus.ACTIVE, SessionStatus.PAUSED}:
            raise ValueError("Scan session cannot complete in current state")
        rec = reconcile(s)
        s.missing_linen_ids = rec.missing_linen_ids
        s.unexpected_linen_ids = rec.unexpected_linen_ids
        s.unknown_epcs = rec.unknown_epcs
        # find session id field used repository
        saved = await self._save_transition(s, SessionStatus.COMPLETED, complete=True)
        return saved, reconcile(saved)

    async def submit_reads(self, session_id: str, reads: list[RfidRead | dict], *, tenant_id: str, principal: dict | None = None, batch_id: str | None = None) -> dict:
        if len(reads) > 5000:
            raise ValueError("A session submission may contain at most 5000 reads")
        tenant_id = (tenant_id or "").strip().lower()
        if principal is not None:
            trusted_tenant = _trusted_tenant(principal)
            if tenant_id and tenant_id != trusted_tenant:
                raise ValueError(NOT_FOUND)
            tenant_id = trusted_tenant
        s = await self._get_active(session_id, tenant_id)
        old_version = s.version
        detected = {x for x in s.detected_linen_ids if x}
        unknown_epcs = {x for x in s.unknown_epcs if x}
        duplicate_reads = s.duplicate_read_count
        results: list[ScanReadResult] = []

        seen_in_batch: set[str] = set()
        for raw in reads:
            read = raw if isinstance(raw, RfidRead) else None
            raw_payload = raw if isinstance(raw, dict) else {}
            raw_epc = read.epc.value if read is not None else str(raw_payload.get("epc") or raw_payload.get("identifier") or "")
            try:
                epc = normalize_epc(raw_epc)
            except ValueError:
                unknown_key = raw_epc.strip()[:64] or "invalid_epc"
                if unknown_key in unknown_epcs:
                    results.append(ScanReadResult(epc=unknown_key, result="duplicate"))
                    continue
                unknown_epcs.add(unknown_key)
                results.append(ScanReadResult(epc=unknown_key, result="unknown", discrepancy=DiscrepancyType.UNREGISTERED))
                continue

            if epc in seen_in_batch:
                results.append(ScanReadResult(epc=epc, result="duplicate", discrepancy=DiscrepancyType.DUPLICATE))
                continue
            seen_in_batch.add(epc)

            event_id = new_ulid()
            event = ScanEvent(
                id=event_id,
                laundry_id=tenant_id,
                session_id=s.session_id,
                epc=epc,
                user_id=_user_id(principal or {"user_id": s.user_id}),
                device_id=s.device_id,
                scan_method=ScanMethod.RFID,
                organization_id=s.organization_id,
                organization_type=s.organization_type,
                antenna_id=(read.antenna_id if read is not None else raw_payload.get("antenna_id")),
                antenna=(read.antenna if read is not None else raw_payload.get("antenna")),
                rssi=(read.rssi if read is not None else raw_payload.get("rssi")) if (read.rssi if read is not None else raw_payload.get("rssi")) is not None else (read.signal_strength if read is not None else raw_payload.get("signal_strength")),
                signal_strength=(read.signal_strength if read is not None else raw_payload.get("signal_strength")),
                timestamp=(read.timestamp if read is not None else _parse_dt(raw_payload.get("timestamp") or raw_payload.get("occurred_at"))) or utcnow(),
                received_at=utcnow(),
                location=(read.location if read is not None else raw_payload.get("location")) or s.location,
                sync_id=str(batch_id or s.session_id) + ":" + epc,
            )

            inserted = await self.events.append_unique(event, tenant_id=tenant_id)
            if not inserted:
                results.append(ScanReadResult(epc=epc, result="duplicate", discrepancy=DiscrepancyType.DUPLICATE, scan_id=event_id))
                continue

            alias = await self.aliases.find_by_value(epc, tenant_id=tenant_id, method=ScanMethod.RFID)
            if alias is None:
                unknown_epcs.add(epc)
                results.append(ScanReadResult(epc=epc, result="unknown", discrepancy=DiscrepancyType.UNREGISTERED, scan_id=event_id))
                continue
            if (alias.laundry_id or "").strip().lower() != tenant_id:
                raise ValueError(NOT_FOUND)  # defensive; repo must never return cross-tenant
            linen_id = alias.linen_id
            result_name = "detected"
            discrepancy = None
            if s.expected_linen_ids and linen_id not in s.expected_linen_ids:
                result_name = "unexpected"
                discrepancy = DiscrepancyType.UNEXPECTED
            detected.add(linen_id)
            results.append(ScanReadResult(epc=epc, result=result_name, linen_id=linen_id, discrepancy=discrepancy, scan_id=event_id))

        # Duplicates in replay aren't newly processed; count in-session duplicate observations.
        duplicate_reads += sum(1 for r in results if r.result == "duplicate")
        all_events = await self.events.find_by_session(s.session_id, tenant_id=tenant_id, limit=5000)
        s.total_unique_epc_count = len({(e.epc.value if hasattr(e.epc, "value") else str(e.epc)).upper() for e in all_events})
        s.detected_linen_ids = sorted(detected)
        s.unknown_epcs = sorted(unknown_epcs)
        s.duplicate_read_count = duplicate_reads
        rec = reconcile(s)
        s.missing_linen_ids = rec.missing_linen_ids
        s.unexpected_linen_ids = rec.unexpected_linen_ids
        s.version += 1
        updated = await self.sessions.update(
            s.id,
            {
                "detected_linen_ids": s.detected_linen_ids,
                "unknown_epcs": s.unknown_epcs,
                "missing_linen_ids": s.missing_linen_ids,
                "unexpected_linen_ids": s.unexpected_linen_ids,
                "duplicate_read_count": s.duplicate_read_count,
                "total_unique_epc_count": s.total_unique_epc_count,
                "version": s.version,
            },
            tenant_id=tenant_id,
            expected_version=old_version,
        )
        if updated is None:
            raise ValueError(CONFLICT)
        return {"session_id": s.session_id, "summary": asdict(rec), "results": [asdict(r) | {"discrepancy": r.discrepancy.value if r.discrepancy else None} for r in results]}


def _parse_dt(value: Any) -> Optional[datetime]:
    if value is None or isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except Exception:
        return None
