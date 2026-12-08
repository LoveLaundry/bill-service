"""Optional fixed-gate UHF reader adapter (Phase 4), vendor-neutral."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from .domain import DeviceType, ScanDirection
from .ports import ReaderStatus, RfidRead, RfidReaderAdapter

ReadSource = Callable[[float], Awaitable[list[RfidRead | dict[str, Any]]]]

_FORBIDDEN_CONFIG_KEYS = {"password", "secret", "token", "key", "api_key", "reader_key", "private_key"}


class FixedGateRfidAdapter(RfidReaderAdapter):
    device_type = DeviceType.FIXED_GATE
    vendor = "generic"

    def __init__(
        self,
        read_source: ReadSource,
        *,
        reader_id: str,
        location: str = "",
        direction: str = ScanDirection.BIDIRECTIONAL.value,
        antenna_count: int = 4,
        automatic_scanning: bool = True,
        connection_type: str = "ethernet",  # ethernet | poe; PoE+ is hardware/deployment config
        poe_required: bool = False,
        antenna_power_dbm: float | dict[int | str, float] | None = None,
        scanning_params: dict[str, Any] | None = None,
    ):
        if antenna_count < 1 or antenna_count > 8:
            raise ValueError("antenna_count must be between 1 and 8; common readers are 4 or 8")
        self._read_source = read_source
        self.reader_id = reader_id.strip()
        if not self.reader_id:
            raise ValueError("reader_id is required")
        self.location = location
        self.direction = ScanDirection.normalize(direction)
        self.antenna_count = antenna_count
        self.automatic_scanning = automatic_scanning
        self.connection_type = connection_type
        self.poe_required = poe_required
        self.antenna_power_dbm = antenna_power_dbm
        self.scanning_params = dict(scanning_params or {})
        self._connected = False
        self._active = False
        self._paused = False

    async def connect(self) -> None:
        self._connected = True
        if self.automatic_scanning:
            self._active = True
            self._paused = False

    async def disconnect(self) -> None:
        self._connected = False
        self._active = False
        self._paused = False

    async def status(self) -> ReaderStatus:
        return ReaderStatus(
            connected=self._connected,
            status="connected" if self._connected else "disconnected",
            details={
                "adapter": "fixed_gate",
                "device_type": DeviceType.FIXED_GATE.value,
                "reader_id": self.reader_id,
                "location": self.location,
                "direction": self.direction.value,
                "antenna_count": self.antenna_count,
                "automatic_scanning": self.automatic_scanning,
                "connection_type": self.connection_type,
                "poe_required": self.poe_required,
            },
        )

    async def ping(self) -> bool:
        return (await self.status()).connected

    async def start(self) -> None:
        if not self._connected:
            raise RuntimeError("Fixed RFID reader is disconnected")
        self._active = True
        self._paused = False

    async def pause(self) -> None:
        self._paused = True

    async def resume(self) -> None:
        if not self._connected:
            raise RuntimeError("Fixed RFID reader is disconnected")
        self._active = True
        self._paused = False

    async def stop(self) -> None:
        self._active = False
        self._paused = False

    async def read_tags(self, timeout: float = 2.0) -> list[RfidRead]:
        if not self._connected or not self._active or self._paused:
            raise RuntimeError("Fixed RFID scanning is not active")
        raw = await self._read_source(timeout)
        return [_normalize(item, self) for item in raw]

    async def configure(self, settings: dict[str, Any]) -> None:
        lowered = {k.lower(): k for k in settings}
        forbidden = sorted(orig for key, orig in lowered.items() if key in _FORBIDDEN_CONFIG_KEYS or key.endswith("_key"))
        if forbidden:
            raise ValueError("Secrets must not be passed through reader configuration")
        if "antenna_count" in settings:
            n = int(settings["antenna_count"])
            if n < 1 or n > 8:
                raise ValueError("antenna_count must be between 1 and 8")
            self.antenna_count = n
        if "direction" in settings:
            self.direction = ScanDirection.normalize(settings["direction"])
        if "gate_direction" in settings:
            self.direction = ScanDirection.normalize(settings["gate_direction"])
        if "location" in settings:
            self.location = str(settings["location"] or "")
        if "automatic_scanning" in settings:
            self.automatic_scanning = bool(settings["automatic_scanning"])
        if "antenna_power_dbm" in settings:
            self.antenna_power_dbm = settings["antenna_power_dbm"]
        # Vendor-specific scanning parameters are stored, not interpreted here.
        for key, value in settings.items():
            if key in {"antenna_power_dbm", "scanning_params", "power_dbm", "scan_duration", "scan_interval", "read_time_ms", "tag_filter", "epc_filter"}:
                self.scanning_params[key] = value
        if isinstance(settings.get("scanning_params"), dict):
            self.scanning_params.update(settings["scanning_params"])


def _normalize(item: RfidRead | dict[str, Any], reader: FixedGateRfidAdapter) -> RfidRead:
    if isinstance(item, RfidRead):
        return item
    payload = dict(item)
    return RfidRead(
        epc=payload.get("epc") or payload.get("identifier") or payload.get("tag_id") or payload.get("id") or payload.get("value") or payload.get("raw") or "",
        reader_id=str(payload.get("reader_id") or reader.reader_id),
        antenna_id=payload.get("antenna_id") or payload.get("antenna") or payload.get("port"),
        antenna=payload.get("antenna") or payload.get("antenna_id") or payload.get("port"),
        rssi=payload.get("rssi"),
        signal_strength=payload.get("signal_strength"),
        timestamp=_parse_datetime(payload.get("timestamp") or payload.get("occurred_at")),
        location=payload.get("location") or reader.location,
    )


def _parse_datetime(value: Any):
    if value is None:
        return None
    import datetime as _dt
    if isinstance(value, _dt.datetime):
        return value
    try:
        return _dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except Exception:
        return None
