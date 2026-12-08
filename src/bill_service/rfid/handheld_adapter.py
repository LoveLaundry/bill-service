"""Vendor-neutral handheld reader adapter (Phase 3).

Concrete vendor SDKs plug in a callable source. No fabricated reads; no SDK
protocol assumptions; no secrets in logs. Android native bridges can call the
same normalized FastAPI ingestion; Flutter provides MethodChannel scaffolding.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from .domain import DeviceType
from .ports import ReaderStatus, RfidRead, RfidReaderAdapter

ReadSource = Callable[[float], Awaitable[list[RfidRead | dict[str, Any]]]]


class VendorNeutralHandheldAdapter(RfidReaderAdapter):
    device_type = DeviceType.HANDHELD
    vendor = "generic"

    def __init__(self, read_source: ReadSource, *, reader_id: str = "", connection_type: str = "other"):
        self._read_source = read_source
        self.reader_id = reader_id
        self.connection_type = connection_type
        self._connected = False
        self._active = False
        self._paused = False

    async def connect(self) -> None:
        self._connected = True

    async def disconnect(self) -> None:
        self._connected = False
        self._active = False
        self._paused = False

    async def status(self) -> ReaderStatus:
        return ReaderStatus(connected=self._connected, status="connected" if self._connected else "disconnected", details={"adapter": "vendor_neutral", "connection_type": self.connection_type})

    async def start(self) -> None:
        if not self._connected:
            raise RuntimeError("RFID reader is disconnected")
        self._active = True
        self._paused = False

    async def pause(self) -> None:
        self._paused = True

    async def resume(self) -> None:
        if not self._connected:
            raise RuntimeError("RFID reader is disconnected")
        self._paused = False
        self._active = True

    async def stop(self) -> None:
        self._active = False
        self._paused = False

    async def read_tags(self, timeout: float = 2.0) -> list[RfidRead]:
        if not self._connected or not self._active or self._paused:
            raise RuntimeError("RFID scanning is not active")
        raw = await self._read_source(timeout)
        out: list[RfidRead] = []
        for item in raw:
            if isinstance(item, RfidRead):
                out.append(item)
                continue
            payload = dict(item)
            out.append(RfidRead(
                epc=payload.get("epc") or payload.get("identifier") or payload.get("tag_id") or payload.get("id") or payload.get("value") or payload.get("raw") or "",
                reader_id=str(payload.get("reader_id") or self.reader_id),
                antenna_id=payload.get("antenna_id"),
                antenna=payload.get("antenna"),
                rssi=payload.get("rssi"),
                signal_strength=payload.get("signal_strength"),
                timestamp=_parse_datetime(payload.get("timestamp") or payload.get("occurred_at")),
                location=payload.get("location"),
            ))
        return out

    async def configure(self, settings: dict[str, Any]) -> None:
        # Validate only; vendor-specific settings are handled by concrete adapters.
        forbidden = {"password", "secret", "token", "key"}
        if any(k.lower() in forbidden or k.lower().endswith("_key") for k in settings):
            raise ValueError("Secrets must not be passed through generic configuration")


def _parse_datetime(value: Any):
    if value is None:
        return None
    if isinstance(value, __import__("datetime").datetime):
        return value
    try:
        return __import__("datetime").datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except Exception:
        return None
