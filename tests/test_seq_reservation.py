"""The decoded-event sequence must never be reissued across a restart, even after a clock step back."""

from __future__ import annotations

import builtins
import errno
import logging
import os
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
    monkeypatch.setattr(main, "_seq_ring_ready", False)
    return path


@pytest.fixture
def disk_full_later(monkeypatch):
    """Returns a switch that makes /data full: anything allocating a new file fails with ENOSPC.

    Opening an existing file for in-place update ("r+b") still works, exactly as on a real full
    filesystem, where overwriting already-allocated blocks needs no free space. A switch rather
    than an always-on fixture, so a test can let startup create the ring first.
    """
    real_open = builtins.open

    def full_open(file, mode="r", *args, **kwargs):
        if any(flag in mode for flag in ("w", "x", "a")):
            raise OSError(errno.ENOSPC, "No space left on device", str(file))
        return real_open(file, mode, *args, **kwargs)

    return lambda: monkeypatch.setattr(builtins, "open", full_open)


def _slots(path) -> list[int | None]:
    return main._read_seq_slots(path.read_bytes())


# -- seeding --------------------------------------------------------------------------------------


def test_seed_starts_above_a_stored_reservation_from_the_future(seq_state):
    stored = int(time.time() * 1000) + 10_000_000
    seq_state.write_text(str(stored))

    seed = main.resolve_seq_seed()

    assert seed == stored
    # Reserved before the first value is handed out, ahead by the full reservation window.
    assert main.read_seq_checkpoint(seq_state) == stored + main.SEQ_RESERVE_AHEAD


def test_corrupt_checkpoint_falls_back_to_the_clock(seq_state):
    seq_state.write_text("not a number")
    before = int(time.time() * 1000)

    seed = main.resolve_seq_seed()

    assert seed >= before
    assert main.read_seq_checkpoint(seq_state) == seed + main.SEQ_RESERVE_AHEAD


# -- the ring -------------------------------------------------------------------------------------


def test_legacy_plain_text_checkpoint_is_migrated_to_a_preallocated_ring(seq_state):
    stored = int(time.time() * 1000) + 5_000_000
    seq_state.write_text(f"{stored}\n")

    seed = main.resolve_seq_seed()

    assert seed == stored
    assert os.path.getsize(seq_state) == main.SEQ_FILE_SIZE
    assert _slots(seq_state) == [stored + main.SEQ_RESERVE_AHEAD, None]
    assert main._seq_ring_ready is True


def test_checkpoints_alternate_and_always_replace_the_older_slot(seq_state):
    seed = main.resolve_seq_seed()
    first = seed + main.SEQ_RESERVE_AHEAD

    main._write_seq_checkpoint(seed + 1_000)
    assert _slots(seq_state) == [first, seed + 1_000 + main.SEQ_RESERVE_AHEAD]

    main._write_seq_checkpoint(seed + 2_000)
    assert _slots(seq_state) == [seed + 2_000 + main.SEQ_RESERVE_AHEAD, seed + 1_000 + main.SEQ_RESERVE_AHEAD]

    main._write_seq_checkpoint(seed + 3_000)
    assert _slots(seq_state) == [seed + 2_000 + main.SEQ_RESERVE_AHEAD, seed + 3_000 + main.SEQ_RESERVE_AHEAD]
    # The file never grows: every checkpoint after creation is an in-place overwrite.
    assert os.path.getsize(seq_state) == main.SEQ_FILE_SIZE


def test_torn_write_in_one_slot_falls_back_to_the_other(seq_state):
    seed = main.resolve_seq_seed()
    main._write_seq_checkpoint(seed + 1_000)
    newer = seed + 1_000 + main.SEQ_RESERVE_AHEAD
    older = seed + main.SEQ_RESERVE_AHEAD
    # Power lost mid-write of slot 1: half the record made it to disk.
    with open(seq_state, "r+b") as fh:
        fh.seek(main.SEQ_SLOT_SIZE + 20)
        fh.write(b"\x00" * 10)

    assert main.read_seq_checkpoint(seq_state) == older
    assert _slots(seq_state)[1] is None
    # The damaged slot is treated as the oldest and is the next one overwritten.
    main._write_seq_checkpoint(seed + 2_000)
    assert _slots(seq_state) == [older, seed + 2_000 + main.SEQ_RESERVE_AHEAD]
    assert newer < seed + 2_000 + main.SEQ_RESERVE_AHEAD


def test_bit_flip_is_caught_by_the_checksum(seq_state):
    main.resolve_seq_seed()
    data = bytearray(seq_state.read_bytes())
    data[len(main._SEQ_RECORD_MAGIC) + 5] ^= 0x01  # one digit of the value in slot 0
    seq_state.write_bytes(bytes(data))

    assert _slots(seq_state) == [None, None]
    assert main.read_seq_checkpoint(seq_state) == 0


def test_full_disk_after_startup_still_records_checkpoints(seq_state, disk_full_later):
    seed = main.resolve_seq_seed()
    disk_full_later()
    loop = _RecordingLoop()
    exhausted = seed + main.SEQ_RESERVE_AHEAD

    main.record_seq_high_water(loop, exhausted)

    assert main.read_seq_checkpoint(seq_state) == exhausted + main.SEQ_RESERVE_AHEAD
    assert main._seq_high_water_written == exhausted + main.SEQ_RESERVE_AHEAD
    assert main._seq_reservation_warned is False


def test_full_disk_at_startup_keeps_decoding_degraded_and_keeps_the_legacy_value(seq_state, disk_full_later, caplog):
    stored = int(time.time() * 1000) + 5_000_000
    seq_state.write_text(str(stored))
    disk_full_later()
    caplog.set_level(logging.WARNING, logger="sdr_hub")

    seed = main.resolve_seq_seed()
    main.record_seq_high_water(_RecordingLoop(), seed)

    assert seed == stored
    # Creating the ring failed, so the previous checkpoint is untouched rather than destroyed.
    assert seq_state.read_text() == str(stored)
    assert main._seq_ring_ready is False
    assert len([r for r in caplog.records if "reservation exhausted" in r.getMessage()]) == 1


# -- scheduling -----------------------------------------------------------------------------------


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
    assert main.read_seq_checkpoint(seq_state) == exhausted + main.SEQ_RESERVE_AHEAD


def test_read_only_data_keeps_decoding_and_warns_once(seq_state, monkeypatch, caplog):
    main.resolve_seq_seed()
    real_open = builtins.open

    def read_only_open(file, mode="r", *args, **kwargs):
        if mode != "r" and mode != "rb":
            raise PermissionError(errno.EROFS, "Read-only file system", str(file))
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", read_only_open)
    loop = _RecordingLoop()
    caplog.set_level(logging.WARNING, logger="sdr_hub")
    start = main._seq_high_water_written

    main.record_seq_high_water(loop, start)
    main.record_seq_high_water(loop, start + 1)
    main.record_seq_high_water(loop, start + main.SEQ_CHECKPOINT_INTERVAL)

    warnings = [r for r in caplog.records if "reservation exhausted" in r.getMessage()]
    assert len(warnings) == 1
    assert main._seq_guard_last_attempt == start + main.SEQ_CHECKPOINT_INTERVAL
    assert loop.submitted == []


def test_unwritable_data_directory_keeps_decoding_and_warns_once(tmp_path, monkeypatch, seq_state, caplog):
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
