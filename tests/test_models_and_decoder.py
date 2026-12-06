from __future__ import annotations

import asyncio

import pytest
from pydantic import ValidationError

from decode import ReceiverConfig, Rtl433Decoder, _is_stderr_noise
from models import DiscoveryCreate, ReceiverCreate, SweepCreate


@pytest.mark.parametrize("freq", [float("nan"), float("inf"), 0.0, -433.92e6])
def test_receiver_rejects_unusable_frequencies(freq):
    with pytest.raises(ValidationError):
        ReceiverCreate(dongle_serial="1", frequencies_hz=[freq])


def test_discovery_must_last_one_full_hop_cycle():
    with pytest.raises(ValidationError, match="at least 30s"):
        DiscoveryCreate(dongle_serial="1", frequencies_hz=[433.92e6, 868.3e6, 868.95e6], duration_s=20)

    DiscoveryCreate(dongle_serial="1", frequencies_hz=[433.92e6, 868.3e6, 868.95e6], duration_s=30)


def test_discovery_rejects_protocols_combined_with_exclusions():
    with pytest.raises(ValidationError, match="cannot be combined"):
        DiscoveryCreate(dongle_serial="1", frequencies_hz=[433.92e6], protocols=[12], exclude_protocols=[155])


def test_sweep_rejects_a_range_too_wide_to_allocate():
    with pytest.raises(ValidationError, match="range too wide"):
        SweepCreate(dongle_serial="1", start_hz=24e6, stop_hz=1764e6, sample_rate=200_000)


def test_stderr_filter_keeps_the_diagnosis_and_drops_the_protocol_list():
    assert _is_stderr_noise("[213]  Fine Offset Electronics WS80 weather station")
    assert _is_stderr_noise("rtl_433 version 23.11")
    assert not _is_stderr_noise("Protocol number specified (9) is invalid")


async def test_decoder_command_line(monkeypatch):
    captured: list[tuple] = []

    class _Proc:
        stdout = None
        stderr = None
        returncode = 0

    async def fake_exec(*args, **kwargs):
        captured.append(args)
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(Rtl433Decoder, "_read_loop", lambda self: asyncio.sleep(0))
    decoder = Rtl433Decoder(
        ReceiverConfig(
            dongle_serial="00000001",
            frequencies_hz=[433.92e6, 868.3e6],
            hop_interval_s=15,
            exclude_protocols=[155],
            ppm_error=-3,
            report_signal_level=True,
        ),
        on_device=lambda _d: None,
    )

    await decoder.start()

    assert captured == [
        (
            "rtl_433",
            "-d",
            ":00000001",
            "-F",
            "json",
            "-f",
            "433920000",
            "-f",
            "868300000",
            "-H",
            "15",
            "-R",
            "-155",
            "-p",
            "-3",
            "-M",
            "time:iso",
            "-M",
            "level",
        )
    ]
