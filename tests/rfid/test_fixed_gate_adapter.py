from __future__ import annotations

import pytest

from bill_service.rfid.domain import EPC
from bill_service.rfid.fixed_gate_adapter import FixedGateRfidAdapter
from bill_service.rfid.ports import RfidRead

EPC1 = "303975FD591BA93D00000001"


async def test_four_and_eight_port_gate_direction_location_and_auto():
    async def source(timeout: float):
        return [
            {"epc": EPC1, "antenna_id": "1", "rssi": -45, "occurred_at": "2026-12-08T12:00:00Z"},
            {"epc": "303975FD591BA93D00000002", "antenna_id": "8", "rssi": -52},
        ]

    gate4 = FixedGateRfidAdapter(source, reader_id="gate4", location="hotel-front", direction="inbound", antenna_count=4)
    assert gate4.antenna_count == 4
    await gate4.connect()
    assert gate4._active is True  # automatic scanning
    reads = await gate4.read_tags()
    assert reads[0].antenna_id == "1"
    assert reads[1].antenna_id == "8"
    assert reads[0].location == "hotel-front"
    assert reads[0].timestamp is not None

    gate8 = FixedGateRfidAdapter(source, reader_id="gate8", antenna_count=8, direction="outbound", automatic_scanning=False)
    assert gate8.antenna_count == 8
    await gate8.connect()
    assert gate8._active is False
    await gate8.start()


@pytest.mark.parametrize("n", [0, 9, -1])
def test_antenna_count_validation(n):
    async def source(timeout: float): return []
    with pytest.raises(ValueError):
        FixedGateRfidAdapter(source, reader_id="x", antenna_count=n)


async def test_configure_antenna_power_scanning_params_direction_location_no_secrets():
    async def source(timeout: float): return []
    gate = FixedGateRfidAdapter(source, reader_id="gate", antenna_count=4, connection_type="poe", poe_required=True)
    await gate.configure({
        "antenna_count": 8,
        "antenna_power_dbm": {"1": 20, "2": 20},
        "scanning_params": {"read_time_ms": 100},
        "direction": "bidirectional",
        "gate_direction": "inbound",
        "location": "laundry-receiving",
        "automatic_scanning": True,
    })
    assert gate.antenna_count == 8
    assert gate.antenna_power_dbm == {"1": 20, "2": 20}
    assert gate.direction.value == "inbound"
    assert gate.location == "laundry-receiving"
    assert gate.scanning_params["read_time_ms"] == 100
    with pytest.raises(ValueError):
        await gate.configure({"reader_key": "secret"})


async def test_no_fabricated_reads_and_pause_resume():
    async def source(timeout: float): return []
    gate = FixedGateRfidAdapter(source, reader_id="gate")
    await gate.connect()
    await gate.pause()
    with pytest.raises(RuntimeError):
        await gate.read_tags()
    await gate.resume()
    assert await gate.read_tags() == []


async def test_normalized_read_can_be_returned_directly():
    async def source(timeout: float):
        return [RfidRead(epc=EPC(EPC1), reader_id="gate", antenna_id="1")]
    gate = FixedGateRfidAdapter(source, reader_id="gate")
    await gate.connect()
    reads = await gate.read_tags()
    assert reads[0].epc.value == EPC1
