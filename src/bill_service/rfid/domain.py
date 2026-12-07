"""RFID domain model (plain Python; no Mongo/ORM/driver types)."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Optional


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class ScanMethod(str, Enum):
    QR = "qr"
    EPC = "epc"
    RFID = "rfid"

    @classmethod
    def normalize(cls, value: str) -> "ScanMethod":
        if isinstance(value, cls):
            return value
        v = (value or "").strip().lower().replace("-", "_")
        if v in {"qr_code", "qrcode"}:
            v = "qr"
        if v in {"uhf", "uhf_rfid", "rfid_epc"}:
            v = "rfid"
        if v == "epc":
            return cls.EPC
        if v == "rfid":
            return cls.RFID
        if v == "qr":
            return cls.QR
        raise ValueError(f"Unsupported scan method: {value}")

    @property
    def is_rfid(self) -> bool:
        return self in {ScanMethod.EPC, ScanMethod.RFID}


class OrganizationType(str, Enum):
    HOTEL = "hotel"
    SHOP = "shop"
    LAUNDRY = "laundry"

    @classmethod
    def normalize(cls, value: str) -> "OrganizationType":
        if isinstance(value, cls):
            return value
        v = (value or "").strip().lower()
        try:
            return cls(v)
        except ValueError as e:
            raise ValueError(f"Unsupported organization type: {value}") from e


class DeviceType(str, Enum):
    HANDHELD = "handheld"
    FIXED_GATE = "fixed_gate"

    @classmethod
    def normalize(cls, value: str) -> "DeviceType":
        if isinstance(value, cls):
            return value
        v = (value or "").strip().lower()
        if v in {"fixed", "gate", "fixed-reader", "fixed_reader"}:
            v = "fixed_gate"
        try:
            return cls(v)
        except ValueError as e:
            raise ValueError(f"Unsupported device type: {value}") from e


class ConnectionType(str, Enum):
    BLUETOOTH = "bluetooth"
    USB = "usb"
    WIFI = "wifi"
    ETHERNET = "ethernet"
    POE = "poe"
    OTHER = "other"

    @classmethod
    def normalize(cls, value: str) -> "ConnectionType":
        if isinstance(value, cls):
            return value
        v = (value or "").strip().lower().replace("-", "_")
        if v in {"wi_fi", "wireless"}:
            v = "wifi"
        if v in {"poe_plus", "poe+"}:
            v = "poe"
        try:
            return cls(v)
        except ValueError as e:
            raise ValueError(f"Unsupported connection type: {value}") from e


class ScanDirection(str, Enum):
    INBOUND = "inbound"
    OUTBOUND = "outbound"
    BIDIRECTIONAL = "bidirectional"

    @classmethod
    def normalize(cls, value: str) -> "ScanDirection":
        if isinstance(value, cls):
            return value
        v = (value or "").strip().lower()
        try:
            return cls(v)
        except ValueError as e:
            raise ValueError(f"Unsupported direction: {value}") from e


class SessionStatus(str, Enum):
    CREATED = "created"
    ACTIVE = "active"
    PAUSED = "paused"
    COMPLETED = "completed"
    CANCELLED = "cancelled"

    @classmethod
    def normalize(cls, value: str) -> "SessionStatus":
        if isinstance(value, cls):
            return value
        try:
            return cls((value or "").strip().lower())
        except ValueError as e:
            raise ValueError(f"Unsupported session status: {value}") from e


class DiscrepancyType(str, Enum):
    MISSING = "missing"
    UNEXPECTED = "unexpected"
    UNKNOWN = "unknown"
    WRONG_HOTEL = "wrong_hotel"
    WRONG_SHOP = "wrong_shop"
    WRONG_LAUNDRY = "wrong_laundry"
    WRONG_TENANT = "wrong_tenant"
    DUPLICATE = "duplicate"
    DAMAGED = "damaged"
    LOST = "lost"
    UNREGISTERED = "unregistered"
    CONFLICT = "conflict"


@dataclass(frozen=True, slots=True)
class EPC:
    """Normalized UHF EPC identifier (hex string; no hardware object)."""
    value: str

    def __post_init__(self) -> None:
        normalized = normalize_epc(self.value)
        object.__setattr__(self, "value", normalized)

    def __str__(self) -> str:  # pragma: no cover
        return self.value


def normalize_epc(value: str, *, expected_hex_length: int | None = None) -> str:
    raw = (value or "").strip().replace(" ", "").replace(":", "").replace("-", "").upper()
    if not raw:
        raise ValueError("EPC is required")
    if len(raw) % 2:
        raise ValueError("EPC hex length must be even")
    if any(ch not in "0123456789ABCDEF" for ch in raw):
        raise ValueError("EPC must be hexadecimal")
    if expected_hex_length is not None and len(raw) != expected_hex_length:
        raise ValueError(f"EPC hex length must be {expected_hex_length}")
    return raw


@dataclass(slots=True)
class LinenAlias:
    id: str
    laundry_id: str
    linen_id: str
    method: ScanMethod
    value: str
    created_at: datetime = field(default_factory=utcnow)
    created_by: Optional[str] = None
    verified: bool = False
    deleted_at: Optional[datetime] = None

    def __post_init__(self) -> None:
        if not self.id or not self.laundry_id or not self.linen_id:
            raise ValueError("id, laundry_id, linen_id are required")
        self.method = ScanMethod.normalize(self.method)
        if self.method.is_rfid:
            self.value = normalize_epc(self.value)
        else:
            self.value = self.value.strip()
            if not self.value:
                raise ValueError("alias value is required")


@dataclass(slots=True)
class RfidDevice:
    id: str
    laundry_id: str
    organization_id: str
    organization_type: OrganizationType
    name: str
    device_type: DeviceType
    connection_type: ConnectionType
    reader_id: str
    location: Optional[str] = None
    hotel_id: Optional[str] = None
    shop_id: Optional[str] = None
    vendor: Optional[str] = None
    model: Optional[str] = None
    antenna_count: int = 1
    antennas: list[dict] = field(default_factory=list)
    direction: ScanDirection = ScanDirection.BIDIRECTIONAL
    scanning_params: dict = field(default_factory=dict)  # vendor config reserved; no secrets
    enabled: bool = True
    status: str = "offline"
    last_seen_at: Optional[datetime] = None
    created_at: datetime = field(default_factory=utcnow)
    updated_at: datetime = field(default_factory=utcnow)
    version: int = 1
    deleted_at: Optional[datetime] = None

    def __post_init__(self) -> None:
        self.organization_type = OrganizationType.normalize(self.organization_type)
        self.device_type = DeviceType.normalize(self.device_type)
        self.connection_type = ConnectionType.normalize(self.connection_type)
        self.direction = ScanDirection.normalize(self.direction)
        if not self.id or not self.laundry_id or not self.organization_id or not self.name:
            raise ValueError("id, laundry_id, organization_id, name are required")
        if not self.reader_id.strip():
            raise ValueError("reader_id is required")
        if self.antenna_count < 1 or self.antenna_count > 8:
            raise ValueError("antenna_count must be between 1 and 8")


@dataclass(slots=True)
class ScanSession:
    id: str
    laundry_id: str
    organization_id: str
    organization_type: OrganizationType
    user_id: str
    session_id: str
    operation_type: str
    scan_mode: DeviceType
    identification_method: ScanMethod = ScanMethod.RFID
    device_type: DeviceType = DeviceType.HANDHELD
    device_id: Optional[str] = None
    scanner_id: Optional[str] = None
    reader_id: Optional[str] = None
    location: Optional[str] = None
    hotel_id: Optional[str] = None
    shop_id: Optional[str] = None
    destination_id: Optional[str] = None
    destination_type: Optional[str] = None
    source_id: Optional[str] = None
    source_type: Optional[str] = None
    expected_count: int = 0
    expected_linen_ids: list[str] = field(default_factory=list)
    detected_linen_ids: list[str] = field(default_factory=list)
    missing_linen_ids: list[str] = field(default_factory=list)
    unexpected_linen_ids: list[str] = field(default_factory=list)
    unknown_epcs: list[str] = field(default_factory=list)
    discrepancies: list[dict] = field(default_factory=list)
    total_unique_epc_count: int = 0
    duplicate_read_count: int = 0
    started_at: datetime = field(default_factory=utcnow)
    ended_at: Optional[datetime] = None
    paused_at: Optional[datetime] = None
    status: SessionStatus = SessionStatus.CREATED
    offline_queued: bool = False
    version: int = 1
    deleted_at: Optional[datetime] = None

    def __post_init__(self) -> None:
        self.organization_type = OrganizationType.normalize(self.organization_type)
        self.device_type = DeviceType.normalize(self.device_type)
        self.scan_mode = DeviceType.normalize(self.scan_mode)
        self.identification_method = ScanMethod.normalize(self.identification_method)
        self.status = SessionStatus.normalize(self.status)
        if not self.laundry_id or not self.organization_id or not self.user_id:
            raise ValueError("laundry_id, organization_id, user_id are required")
        if not self.session_id:
            raise ValueError("session_id is required")
        if self.expected_count < 0:
            raise ValueError("expected_count cannot be negative")


@dataclass(slots=True)
class ScanEvent:
    id: str
    laundry_id: str
    session_id: str
    epc: EPC
    user_id: str
    device_id: Optional[str]
    scan_method: ScanMethod = ScanMethod.RFID
    organization_id: Optional[str] = None
    organization_type: Optional[OrganizationType] = None
    linen_id: Optional[str] = None
    antenna_id: Optional[str] = None
    antenna: Optional[str] = None
    rssi: Optional[float] = None
    signal_strength: Optional[float] = None
    timestamp: datetime = field(default_factory=utcnow)
    received_at: datetime = field(default_factory=utcnow)
    location: Optional[str] = None
    duplicate: bool = False
    sync_id: Optional[str] = None
    version: int = 1
    deleted_at: Optional[datetime] = None

    def __post_init__(self) -> None:
        self.scan_method = ScanMethod.normalize(self.scan_method)
        if isinstance(self.epc, str):
            self.epc = EPC(self.epc)
        if self.organization_type is not None:
            self.organization_type = OrganizationType.normalize(self.organization_type)
        if not self.laundry_id or not self.session_id or not self.user_id:
            raise ValueError("laundry_id, session_id, user_id are required")


@dataclass(slots=True)
class ScanDiscrepancy:
    id: str
    laundry_id: str
    session_id: str
    type: DiscrepancyType
    linen_id: Optional[str] = None
    epc: Optional[EPC] = None
    organization_id: Optional[str] = None
    hotel_id: Optional[str] = None
    shop_id: Optional[str] = None
    details: dict = field(default_factory=dict)  # secrets forbidden
    created_at: datetime = field(default_factory=utcnow)
    resolved_at: Optional[datetime] = None
    resolved_by: Optional[str] = None

    def __post_init__(self) -> None:
        if isinstance(self.epc, str):
            self.epc = EPC(self.epc)


@dataclass(slots=True)
class ScanResult:
    scan_id: str
    result: str
    linen_id: Optional[str] = None
    session_id: Optional[str] = None
    stage: Optional[str] = None
    duplicate: bool = False
    discrepancy: Optional[DiscrepancyType] = None
    message: Optional[str] = None
