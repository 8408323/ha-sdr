"""The decoded-event sequence must never be reissued across a restart, even after a clock step back."""

from __future__ import annotations

import logging
import time

import pytest

import main


class _RecordingLoop:
    """Captures executor submissions instead of running them, so scheduling is observable."""

    def __init__(self) -> None:
        self.submitted: list[tuple] = []

    def run_in_executor(self, executor, func, *args) -> None:
        self.submitted.append((func, args))


@pytest.fixture
def seq_state(tmp_path, monkeypatch):
    path = tmp_path / "event_seq"
    monkeypatch.setattr(main, "SEQ_HIGH_WATER_PATH", path)
    monkeypatch.setattr(main, "_seq_high_water_written", 0)
    monkeypatch.setattr(main, "_seq_scheduled_high_water", 0)
    monkeypatch.setattr(main, "_seq_guard_last_attempt", 0)
    monkeypatch.setattr(main, "_seq_reservation_warned", False)
    return path


def test_seed_starts_above_a_stored_reservation_from_the_future(seq_state):
    stored = int(time.time() * 1000) + 10_000_000
    seq_state.write_text(str(stored))

    seed = main.resolve_seq_seed()

    assert seed == stored
    # Reserved before the first value is handed out, ahead by the full reservation window.
    assert int(seq_state.read_text()) == stored + main.SEQ_RESERVE_AHEAD


def test_corrupt_checkpoint_falls_back_to_the_clock(seq_state):
    seq_state.write_text("not a number")
    before = int(time.time() * 1000)

    seed = main.resolve_seq_seed()

    assert seed >= before
    assert int(seq_state.read_text()) == seed + main.SEQ_RESERVE_AHEAD


def test_no_write_while_ample_headroom_remains(seq_state):
    seed = main.resolve_seq_seed()
    loop = _RecordingLoop()

    main.record_seq_high_water(loop, seed + 1)

    assert loop.submitted == []


def test_renewal_is_scheduled_off_the_loop_once_headroom_shrinks(seq_state):
    seed = main.resolve_seq_seed()
    loop = _RecordingLoop()
    renew_at = seed + main.SEQ_RESERVE_AHEAD - main.SEQ_CHECKPOINT_INTERVAL

    main.record_seq_high_water(loop, renew_at)
    main.record_seq_high_water(loop, renew_at + 1)

    # One job, not one per decode: the second call is inside the scheduling throttle.
    assert loop.submitted == [(main._write_seq_checkpoint, (renew_at,))]


def test_exhausted_reservation_is_renewed_synchronously(seq_state):
    seed = main.resolve_seq_seed()
    loop = _RecordingLoop()
    exhausted = seed + main.SEQ_RESERVE_AHEAD

    main.record_seq_high_water(loop, exhausted)

    assert loop.submitted == []
    assert int(seq_state.read_text()) == exhausted + main.SEQ_RESERVE_AHEAD


def test_unwritable_data_keeps_decoding_and_warns_once(tmp_path, monkeypatch, seq_state, caplog):
    blocker = tmp_path / "not_a_directory"
    blocker.write_text("")
    monkeypatch.setattr(main, "SEQ_HIGH_WATER_PATH", blocker / "event_seq")
    loop = _RecordingLoop()
    caplog.set_level(logging.WARNING, logger="sdr_hub")

    main.record_seq_high_water(loop, 1_000)
    main.record_seq_high_water(loop, 1_001)
    main.record_seq_high_water(loop, 1_000 + main.SEQ_CHECKPOINT_INTERVAL)

    warnings = [r for r in caplog.records if "reservation exhausted" in r.getMessage()]
    assert len(warnings) == 1
    assert main._seq_guard_last_attempt == 1_000 + main.SEQ_CHECKPOINT_INTERVAL
    assert loop.submitted == []
