"""In-memory repository implementations for conformance tests / dev only."""
from __future__ import annotations

import copy
from typing import Any, Optional

from .domain import EPC, LinenAlias, ScanEvent, ScanMethod, ScanSession
from .ports import FindQuery, LinenAliasRepository, Page, ScanEventRepository, ScanSessionRepository


class MemoryScanSessionRepository(ScanSessionRepository):
    def __init__(self):
        self.rows: dict[tuple[str, str], ScanSession] = {}

    async def create(self, entity: ScanSession, *, tenant_id: str) -> ScanSession:
        if entity.laundry_id != tenant_id:
            raise ValueError("cross-tenant")
        key = (tenant_id, entity.id)
        if key in self.rows:
            raise ValueError("duplicate")
        self.rows[key] = copy.deepcopy(entity)
        return copy.deepcopy(entity)

    async def find_by_id(self, entity_id: str, *, tenant_id: str) -> Optional[ScanSession]:
        row = self.rows.get((tenant_id, entity_id))
        return copy.deepcopy(row) if row and row.deleted_at is None else None

    async def find_many(self, query: FindQuery) -> Page[ScanSession]:
        items = [copy.deepcopy(r) for (tid, _), r in self.rows.items() if tid == query.tenant_id and r.deleted_at is None]
        return Page(items[: query.limit], next_cursor=None, total=len(items))

    async def update(self, entity_id: str, patch: dict[str, Any], *, tenant_id: str, expected_version: Optional[int] = None) -> Optional[ScanSession]:
        key = (tenant_id, entity_id)
        row = self.rows.get(key)
        if row is None:
            return None
        if expected_version is not None and row.version != expected_version:
            return None
        for k, v in patch.items():
            if hasattr(row, k):
                setattr(row, k, v)
        return copy.deepcopy(row)

    async def soft_delete(self, entity_id: str, *, tenant_id: str, expected_version: Optional[int] = None) -> bool:
        row = await self.find_by_id(entity_id, tenant_id=tenant_id)
        if row is None:
            return False
        from .domain import utcnow
        key = (tenant_id, entity_id)
        stored = self.rows.get(key)
        if stored is None:
            return False
        if expected_version is not None and stored.version != expected_version:
            return False
        stored.deleted_at = utcnow()
        return True

    async def count(self, filters: Optional[dict[str, Any]] = None, *, tenant_id: str) -> int:
        return sum(1 for (tid, _), r in self.rows.items() if tid == tenant_id and r.deleted_at is None)

    async def find_by_session_id(self, session_id: str, *, tenant_id: str) -> Optional[ScanSession]:
        for (tid, _), row in self.rows.items():
            if tid == tenant_id and row.session_id == session_id and row.deleted_at is None:
                return copy.deepcopy(row)
        return None

    async def find_active_by_device(self, device_id: str, *, tenant_id: str) -> list[ScanSession]:
        return [copy.deepcopy(r) for (tid, _), r in self.rows.items() if tid == tenant_id and r.device_id == device_id and r.status.value == "active"]


class MemoryScanEventRepository(ScanEventRepository):
    def __init__(self):
        self.rows: list[ScanEvent] = []

    async def create(self, entity: ScanEvent, *, tenant_id: str) -> ScanEvent:
        await self.append_unique(entity, tenant_id=tenant_id)
        return copy.deepcopy(entity)

    async def find_by_id(self, entity_id: str, *, tenant_id: str) -> Optional[ScanEvent]:
        for e in self.rows:
            if e.id == entity_id and e.laundry_id == tenant_id and e.deleted_at is None:
                return copy.deepcopy(e)
        return None

    async def find_many(self, query: FindQuery) -> Page[ScanEvent]:
        rows = [copy.deepcopy(e) for e in self.rows if e.laundry_id == query.tenant_id and e.deleted_at is None]
        return Page(rows[: query.limit], total=len(rows))

    async def update(self, entity_id: str, patch: dict[str, Any], *, tenant_id: str, expected_version: Optional[int] = None) -> Optional[ScanEvent]:
        for e in self.rows:
            if e.id == entity_id and e.laundry_id == tenant_id:
                if expected_version is not None and e.version != expected_version:
                    return None
                for k, v in patch.items():
                    if hasattr(e, k):
                        setattr(e, k, v)
                return copy.deepcopy(e)
        return None

    async def soft_delete(self, entity_id: str, *, tenant_id: str, expected_version: Optional[int] = None) -> bool:
        e = await self.find_by_id(entity_id, tenant_id=tenant_id)
        if not e:
            return False
        return (await self.update(entity_id, {"deleted_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc)}, tenant_id=tenant_id, expected_version=expected_version)) is not None

    async def count(self, filters: Optional[dict[str, Any]] = None, *, tenant_id: str) -> int:
        return sum(1 for e in self.rows if e.laundry_id == tenant_id and e.deleted_at is None)

    async def append_unique(self, event: ScanEvent, *, tenant_id: str) -> bool:
        epc = event.epc.value if isinstance(event.epc, EPC) else str(event.epc).upper()
        for existing in self.rows:
            existing_epc = existing.epc.value if isinstance(existing.epc, EPC) else str(existing.epc).upper()
            if existing.laundry_id == tenant_id and existing.session_id == event.session_id and existing_epc == epc:
                return False
        if event.laundry_id != tenant_id:
            raise ValueError("cross-tenant")
        self.rows.append(copy.deepcopy(event))
        return True

    async def find_by_session(self, session_id: str, *, tenant_id: str, limit: int = 1000) -> list[ScanEvent]:
        return [copy.deepcopy(e) for e in self.rows if e.session_id == session_id and e.laundry_id == tenant_id and e.deleted_at is None][:limit]

    async def find_by_epc(self, epc: EPC, *, tenant_id: str, limit: int = 100) -> list[ScanEvent]:
        wanted = epc.value
        return [copy.deepcopy(e) for e in self.rows if (e.epc.value if isinstance(e.epc, EPC) else e.epc) == wanted and e.laundry_id == tenant_id][:limit]


class MemoryLinenAliasRepository(LinenAliasRepository):
    def __init__(self, aliases: list[LinenAlias] | None = None):
        self.rows = aliases or []

    async def create(self, entity: LinenAlias, *, tenant_id: str) -> LinenAlias:
        if entity.laundry_id != tenant_id:
            raise ValueError("cross-tenant")
        self.rows.append(copy.deepcopy(entity))
        return copy.deepcopy(entity)

    async def find_by_id(self, entity_id: str, *, tenant_id: str) -> Optional[LinenAlias]:
        for a in self.rows:
            if a.id == entity_id and a.laundry_id == tenant_id and a.deleted_at is None:
                return copy.deepcopy(a)
        return None

    async def find_many(self, query: FindQuery) -> Page[LinenAlias]:
        rows = [copy.deepcopy(a) for a in self.rows if a.laundry_id == query.tenant_id and a.deleted_at is None]
        return Page(rows[: query.limit], total=len(rows))

    async def update(self, entity_id: str, patch: dict[str, Any], *, tenant_id: str, expected_version: Optional[int] = None) -> Optional[LinenAlias]:
        for a in self.rows:
            if a.id == entity_id and a.laundry_id == tenant_id:
                for k, v in patch.items():
                    if hasattr(a, k):
                        setattr(a, k, v)
                return copy.deepcopy(a)
        return None

    async def soft_delete(self, entity_id: str, *, tenant_id: str, expected_version: Optional[int] = None) -> bool:
        return (await self.update(entity_id, {"deleted_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc)}, tenant_id=tenant_id)) is not None

    async def count(self, filters: Optional[dict[str, Any]] = None, *, tenant_id: str) -> int:
        return sum(1 for a in self.rows if a.laundry_id == tenant_id and a.deleted_at is None)

    async def find_by_value(self, value: str, *, tenant_id: str, method: ScanMethod) -> Optional[LinenAlias]:
        family_rfid = method in {ScanMethod.RFID, ScanMethod.EPC}
        normalized = value.strip().replace(" ", "").replace(":", "").replace("-", "").upper() if family_rfid else value.strip()
        for a in self.rows:
            if a.laundry_id != tenant_id or a.deleted_at is not None:
                continue
            a_rfid = a.method in {ScanMethod.RFID, ScanMethod.EPC}
            if a_rfid != family_rfid:
                continue
            if a.value == normalized:
                return copy.deepcopy(a)
        return None

    async def find_by_linen_id(self, linen_id: str, *, tenant_id: str, method: Optional[ScanMethod] = None) -> list[LinenAlias]:
        return [copy.deepcopy(a) for a in self.rows if a.laundry_id == tenant_id and a.linen_id == linen_id and a.deleted_at is None and (method is None or a.method == method)]
