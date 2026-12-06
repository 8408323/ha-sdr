from __future__ import annotations

import asyncio

import pytest

import discovery
from device_manager import (
    DeviceManager,
    DongleBusyError,
    DongleNotFoundError,
    DuplicateDongleSerialError,
    UnsupportedReceiverDriverError,
)
from models import DiscoveryCreate, ReceiverCreate

RTL = {"driver": "rtlsdr", "serial": "00000001", "label": "RTL A"}
RTL_B = {"driver": "rtlsdr", "serial": "00000002", "label": "RTL B"}
HACKRF = {"driver": "hackrf", "serial": "00000001", "label": "HackRF"}


def _manager() -> DeviceManager:
    return DeviceManager(
        loop=asyncio.get_running_loop(),
        on_row=lambda *_: None,
        on_device=lambda *_: None,
        on_status=lambda *_: None,
    )


class _FakeDecoder:
    """Stands in for rtl_433: records what it was asked to do, never spawns anything."""

    instances: list[_FakeDecoder] = []

    def __init__(self, config, on_device, on_exit=None) -> None:
        self.config = config
        self.on_device = on_device
        self.on_exit = on_exit
        self.started = False
        self.stopped = False
        self.stderr_tail = ""
        _FakeDecoder.instances.append(self)

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True


@pytest.fixture
def fake_decoder(monkeypatch):
    _FakeDecoder.instances = []
    monkeypatch.setattr(discovery, "Rtl433Decoder", _FakeDecoder)
    return _FakeDecoder


async def test_claim_marks_dongle_in_use_and_blocks_a_second_claim(attached_dongles):
    attached_dongles(RTL)
    manager = _manager()

    manager._claim("00000001", "owner-1")

    assert manager.list_dongles()[0]["in_use_by"] == "owner-1"
    with pytest.raises(DongleBusyError):
        manager._claim("00000001", "owner-2")


async def test_claims_are_per_dongle(attached_dongles):
    attached_dongles(RTL, RTL_B)
    manager = _manager()

    manager._claim("00000001", "owner-1")
    manager._claim("00000002", "owner-2")

    assert {d["serial"]: d["in_use_by"] for d in manager.list_dongles()} == {
        "00000001": "owner-1",
        "00000002": "owner-2",
    }


async def test_claim_unknown_serial_raises_not_found(attached_dongles):
    attached_dongles(RTL)
    with pytest.raises(DongleNotFoundError):
        _manager()._claim("99999999", "owner")


async def test_shared_serial_needs_the_driver_to_disambiguate(attached_dongles):
    attached_dongles(RTL, HACKRF)
    manager = _manager()

    with pytest.raises(DuplicateDongleSerialError):
        manager._claim("00000001", "owner")
    dongle = manager._claim("00000001", "owner", driver="hackrf")

    assert dongle.driver == "hackrf"
    # The RTL-SDR sharing that serial is a different device and stays free.
    assert manager._claim("00000001", "other", driver="rtlsdr").driver == "rtlsdr"


async def test_release_by_a_stale_owner_leaves_the_current_claim(attached_dongles):
    attached_dongles(RTL)
    manager = _manager()
    manager._claim("00000001", "current")

    manager._release("rtlsdr", "00000001", "stale")

    assert manager.list_dongles()[0]["in_use_by"] == "current"
    manager._release("rtlsdr", "00000001", "current")
    assert manager.list_dongles()[0]["in_use_by"] is None


async def test_receiver_on_a_non_rtlsdr_device_is_refused_and_released(attached_dongles):
    attached_dongles(HACKRF)
    manager = _manager()

    with pytest.raises(UnsupportedReceiverDriverError):
        await manager.add_receiver(ReceiverCreate(dongle_serial="00000001", frequencies_hz=[433.92e6]))

    assert manager.list_dongles()[0]["in_use_by"] is None


async def test_discovery_holds_the_dongle_until_it_finishes(attached_dongles, fake_decoder):
    attached_dongles(RTL)
    manager = _manager()

    run = await manager.start_discovery(
        DiscoveryCreate(dongle_serial="00000001", frequencies_hz=[433.92e6], duration_s=60)
    )

    assert fake_decoder.instances[0].started
    assert manager.list_dongles()[0]["in_use_by"] == run.id
    stopped = await manager.stop_discovery(run.id)

    assert stopped is run and run.finished
    assert fake_decoder.instances[0].stopped
    assert manager.list_dongles()[0]["in_use_by"] is None
    # The result outlives the run: stopping keeps it, forgetting drops it.
    assert [r["id"] for r in manager.list_discoveries()] == [run.id]
    assert await manager.forget_discovery(run.id)
    assert manager.list_discoveries() == []


async def test_decoder_exit_finishes_the_run_and_frees_the_dongle(attached_dongles, fake_decoder):
    attached_dongles(RTL)
    manager = _manager()
    run = await manager.start_discovery(
        DiscoveryCreate(dongle_serial="00000001", frequencies_hz=[433.92e6], duration_s=60)
    )
    fake_decoder.instances[0].stderr_tail = "usb_claim_interface error -6"

    fake_decoder.instances[0].on_exit(1)
    await asyncio.sleep(0)
    await run.finish()

    assert run.error == "rtl_433 exited unexpectedly with code 1: usb_claim_interface error -6"
    assert manager.list_dongles()[0]["in_use_by"] is None


async def test_only_finished_discoveries_are_retired(attached_dongles, fake_decoder, monkeypatch):
    import device_manager

    monkeypatch.setattr(device_manager, "MAX_RETAINED_DISCOVERIES", 1)
    attached_dongles(RTL, RTL_B)
    manager = _manager()
    first = await manager.start_discovery(
        DiscoveryCreate(dongle_serial="00000001", frequencies_hz=[433.92e6], duration_s=60)
    )
    running = await manager.start_discovery(
        DiscoveryCreate(dongle_serial="00000002", frequencies_hz=[868.3e6], duration_s=60)
    )
    # Retirement is oldest-first by start time; pinned so the order is not left to clock resolution.
    first.started_at = 1.0
    await manager.stop_discovery(first.id)
    second = await manager.start_discovery(
        DiscoveryCreate(dongle_serial="00000001", frequencies_hz=[433.92e6], duration_s=60)
    )
    await manager.stop_discovery(second.id)

    ids = {r["id"] for r in manager.list_discoveries()}
    assert ids == {running.id, second.id}
