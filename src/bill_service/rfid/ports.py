"""RFID ports. Services depend only on these; adapters provide implementations."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Generic, Optional, TypeVar

from .domain import EPC, DeviceType, LinenAlias, RfidDevice, ScanEvent, ScanMethod, ScanSession

T = TypeVar("T")
SortDirection = str


@dataclass(slots=True)
class FindQuery:
    filters: dict[str, Any]
    sort: list[tuple[str, SortDirection]]
    limit: int = 50
    cursor: Optional[str] = None
    tenant_id: str = ""  # laundry_id; required

    def __post_init__(self) -> None:
        if not self.tenant_id.strip():
            raise ValueError("tenant_id/laundry_id is required")
        self.limit = max(1, min(int(self.limit), 100))


@dataclass(slots=True)
class Page(Generic[T]):
    items: list[T]
    next_cursor: Optional[str] = None
    total: Optional[int] = None


class RepositoryPort(ABC, Generic[T]):
    @abstractmethod
    async def create(self, entity: T, *, tenant_id: str) -> T: ...

    @abstractmethod
    async def find_by_id(self, entity_id: str, *, tenant_id: str) -> Optional[T]: ...

    @abstractmethod
    async def find_many(self, query: FindQuery) -> Page[T]: ...

    @abstractmethod
    async def update(self, entity_id: str, patch: dict[str, Any], *, tenant_id: str, expected_version: Optional[int] = None) -> Optional[T]: ...

    @abstractmethod
    async def soft_delete(self, entity_id: str, *, tenant_id: str, expected_version: Optional[int] = None) -> bool: ...

    @abstractmethod
    async def count(self, filters: Optional[dict[str, Any]] = None, *, tenant_id: str) -> int: ...


class RfidDeviceRepository(RepositoryPort[RfidDevice]):
    @abstractmethod
    async def find_by_reader_id(self, reader_id: str, *, tenant_id: str) -> Optional[RfidDevice]: ...

    @abstractmethod
    async def find_by_organization(self, organization_id: str, *, tenant_id: str, limit: int = 100) -> list[RfidDevice]: ...


class ScanSessionRepository(RepositoryPort[ScanSession]):
    @abstractmethod
    async def find_by_session_id(self, session_id: str, *, tenant_id: str) -> Optional[ScanSession]: ...

    @abstractmethod
    async def find_active_by_device(self, device_id: str, *, tenant_id: str) -> list[ScanSession]: ...


class ScanEventRepository(RepositoryPort[ScanEvent]):
    @abstractmethod
    async def append_unique(self, event: ScanEvent, *, tenant_id: str) -> bool: ...

    @abstractmethod
    async def find_by_session(self, session_id: str, *, tenant_id: str, limit: int = 1000) -> list[ScanEvent]: ...

    @abstractmethod
    async def find_by_epc(self, epc: EPC, *, tenant_id: str, limit: int = 100) -> list[ScanEvent]: ...


class LinenAliasRepository(RepositoryPort[LinenAlias]):
    @abstractmethod
    async def find_by_value(self, value: str, *, tenant_id: str, method: ScanMethod) -> Optional[LinenAlias]: ...

    @abstractmethod
    async def find_by_linen_id(self, linen_id: str, *, tenant_id: str, method: Optional[ScanMethod] = None) -> list[LinenAlias]: ...


class UnitOfWork(ABC):
    @abstractmethod
    async def run(self, fn: Callable[["UnitOfWork"], Any]) -> Any:
        """Atomic transaction. No driver/session/query types exposed."""
        ...


@dataclass(slots=True)
class RfidRead:
    epc: EPC
    reader_id: str
    antenna_id: Optional[str] = None
    antenna: Optional[str] = None
    rssi: Optional[float] = None
    signal_strength: Optional[float] = None
    timestamp: Optional[datetime] = None
    location: Optional[str] = None

    def __post_init__(self) -> None:
        if isinstance(self.epc, str):
            self.epc = EPC(self.epc)


@dataclass(slots=True)
class ReaderStatus:
    connected: bool
    status: str
    latency_ms: Optional[float] = None
    details: dict[str, Any] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.details is None:
            self.details = {}


class RfidReaderAdapter(ABC):
    device_type: DeviceType
    vendor: str = "generic"

    @abstractmethod
    async def connect(self) -> None: ...

    @abstractmethod
    async def disconnect(self) -> None: ...

    @abstractmethod
    async def status(self) -> ReaderStatus: ...

    @abstractmethod
    async def start(self) -> None: ...

    @abstractmethod
    async def pause(self) -> None: ...

    @abstractmethod
    async def resume(self) -> None: ...

    @abstractmethod
    async def stop(self) -> None: ...

    @abstractmethod
    async def read_tags(self, timeout: float = 2.0) -> list[RfidRead]: ...

    @abstractmethod
    async def configure(self, settings: dict[str, Any]) -> None:
        """Vendor config reserved; adapter validates; secrets never logged."""
        ...
