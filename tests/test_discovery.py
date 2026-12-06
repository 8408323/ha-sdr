from __future__ import annotations

import math

import pytest

from discovery import DiscoveryConfig, DiscoveryRun, _frequency_hz, _sample_fields, discovered_device_key


def _run(frequencies_hz: list[float]) -> DiscoveryRun:
    return DiscoveryRun("run", DiscoveryConfig(dongle_serial="1", frequencies_hz=frequencies_hz, duration_s=60))


def test_device_key_keeps_a_dial_selected_channel_distinct():
    a = {"model": "Nexus-TH", "id": None, "channel": 1}
    b = {"model": "Nexus-TH", "id": None, "channel": 2}

    assert discovered_device_key(a) == "Nexus-TH||1"
    assert discovered_device_key(a) != discovered_device_key(b)


def test_fsk_decode_is_placed_at_its_measured_tones_not_the_tune_point():
    # Somfy io-homecontrol heard while tuned to 868.70 MHz, tones at 868.878 and 868.98.
    device = {"model": "Somfy-IOHC", "freq1": 868.878, "freq2": 868.98}

    hz = _frequency_hz(device, [868.3e6, 868.7e6], current_center_hz=868.7e6)

    assert hz == pytest.approx(868.929e6)


def test_hopping_decode_without_freq_falls_back_to_the_last_retune():
    assert _frequency_hz({"model": "X"}, [433.92e6, 868.3e6], current_center_hz=868.3e6) == 868.3e6
    assert _frequency_hz({"model": "X"}, [433.92e6, 868.3e6]) is None
    assert _frequency_hz({"model": "X"}, [433.92e6]) == 433.92e6


def test_unrepresentable_frequency_fields_are_ignored():
    assert _frequency_hz({"model": "X", "freq": 1e308}, [433.92e6]) == 433.92e6
    assert _frequency_hz({"model": "X", "freq": True}, [433.92e6]) == 433.92e6


def test_sample_keeps_readings_and_drops_identity_level_and_non_finite_values():
    sample = _sample_fields(
        {
            "model": "TFA-TwinPlus",
            "id": 7,
            "time": "2026-07-31 03:00:00",
            "rssi": -12.1,
            "snr": 8.0,
            "temperature_C": 11.7,
            "humidity": 48,
            "bad": math.nan,
            "nested": {"a": 1},
        }
    )

    assert sample == {"temperature_C": 11.7, "humidity": 48}


def test_retune_notice_is_not_recorded_as_a_device_but_sets_the_frequency():
    run = _run([433.92e6, 868.3e6])

    run._on_device({"center_frequency": 868300000})
    run._on_device({"model": "Interlogix-Security", "id": "800001"})
    run._on_device({"model": "Interlogix-Security", "id": "800001"})

    devices = run.snapshot()["devices"]
    assert [(d["model"], d["count"], d["frequency_hz"]) for d in devices] == [("Interlogix-Security", 2, 868.3e6)]


def test_snapshot_lists_most_heard_first_and_revision_increases():
    run = _run([433.92e6])
    run._on_device({"model": "Rare", "id": 1})
    first_revision = run.snapshot()["revision"]
    for _ in range(3):
        run._on_device({"model": "Common", "id": 2})

    snapshot = run.snapshot()

    assert [d["model"] for d in snapshot["devices"]] == ["Common", "Rare"]
    assert snapshot["revision"] > first_revision


def test_device_cap_truncates_instead_of_growing(monkeypatch):
    import discovery

    monkeypatch.setattr(discovery, "DISCOVERY_MAX_DEVICES", 2)
    run = _run([433.92e6])
    for ident in range(4):
        run._on_device({"model": "Noise", "id": ident})

    snapshot = run.snapshot()

    assert len(snapshot["devices"]) == 2
    assert snapshot["truncated"] is True
