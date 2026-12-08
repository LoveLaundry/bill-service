from __future__ import annotations

import pytest

from bill_service.rfid.domain import EPC
from bill_service.rfid.handheld_adapter import VendorNeutralHandheldAdapter
from bill_service.rfid.ports import RfidRead

EPC1 = "303975FD591BA93D00000001"


async def test_handheld_lifecycle_normalization_pause_resume_and_empty():
    async def source(timeout: float):
        return [RfidRead(epc=EPC(EPC1), reader_id="r1"), {"epc": "303975fd591ba93d00000001", "reader_id": ""}] if timeout == 2.0 else []

    a = VendorNeutralHandheldAdapter(source, reader_id="r1", connection_type="bluetooth")
    with pytest.raises(RuntimeError):
        await a.start()
    await a.connect()
    await a.start()
    reads = await a.read_tags()
    assert len(reads) == 2
    assert reads[0].epc.value == EPC1
    await a.pause()
    with pytest.raises(RuntimeError):
        await a.read_tags()
    await a.resume()
    assert await a.read_tags(timeout=3.0) == []
    await a.stop()
    await a.disconnect()


async def test_no_fabricated_reads_and_secrets_rejected():
    async def empty(timeout: float):
        return []

    a = VendorNeutralHandheldAdapter(empty)
    await a.connect()
    await a.start()
    assert await a.read_tags() == []
    with pytest.raises(ValueError):
        await a.configure({"api_key": "x"})
    await a.configure({"power_dbm": 20})


async def test_raw_occurred_at_preserved():
    async def source(timeout: float):
        return [{"epc": EPC1, "reader_id": "r", "occurred_at": "2026-12-08T12:34:56Z"}]

    a = VendorNeutralHandheldAdapter(source, reader_id="r")
    await a.connect()
    await a.start()
    reads = await a.read_tags()
    assert reads[0].timestamp is not None
    assert reads[0].timestamp.isoformat().startswith("2026-12-08T12:34:56")
