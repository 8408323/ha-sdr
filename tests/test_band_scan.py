"""Band-scan planning and ranking, checked against the real survey cases recorded in issue #28."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from band_scan import (
    BAND_PRESETS,
    BAND_SCAN_DEFAULT_SAMPLE_RATE_HZ,
    BandScanAggregator,
    default_step_hz,
    plan_tune_points,
)
from discovery import DiscoveryConfig, DiscoveryRun
from models import DiscoveryCreate

HOUR = 3600.0
RUN_12H = 12 * HOUR
TUNE_433 = 433_920_000.0
TUNE_868 = 868_560_000.0


def _aggregator() -> BandScanAggregator:
    return BandScanAggregator(sample_rate_hz=BAND_SCAN_DEFAULT_SAMPLE_RATE_HZ, max_groups=200)


def _row(result: dict, label_prefix: str) -> dict:
    return next(r for r in result["devices"] if r["label"].startswith(label_prefix))


# -- planning -------------------------------------------------------------------------------------


def test_tune_points_tile_the_868_band_without_leaving_an_edge_uncovered():
    step = default_step_hz(BAND_SCAN_DEFAULT_SAMPLE_RATE_HZ)

    points = plan_tune_points(BAND_PRESETS["eu_868"]["ranges"], step)

    assert len(points) == 9
    spacing = points[1] - points[0]
    assert spacing <= step
    # Half a step from each edge, so a device at the band edge is inside the first/last window.
    assert points[0] - 863e6 == pytest.approx(spacing / 2, abs=1000)
    assert 870e6 - points[-1] == pytest.approx(spacing / 2, abs=1000)


def test_band_preset_becomes_tune_points_and_pins_the_sample_rate():
    cfg = DiscoveryCreate(dongle_serial="1", band={"preset": "eu_433"}, duration_s=60)

    assert cfg.sample_rate_hz == BAND_SCAN_DEFAULT_SAMPLE_RATE_HZ
    assert cfg.band.label == "433 MHz ISM, EU"
    assert len(cfg.frequencies_hz) == 3
    assert all(433.05e6 < f < 434.79e6 for f in cfg.frequencies_hz)


def test_custom_band_with_a_narrow_step_for_a_narrowing_pass():
    cfg = DiscoveryCreate(
        dongle_serial="1",
        band={"start_hz": 868.06e6, "stop_hz": 869.06e6},
        sample_rate_hz=250_000,
        duration_s=600,
    )

    assert cfg.band.step_hz == 200_000
    assert len(cfg.frequencies_hz) == 5


def test_band_scan_must_last_one_pass_over_its_tune_points():
    # 3 + 9 tune points at 10 s each.
    with pytest.raises(ValidationError, match="at least 120s"):
        DiscoveryCreate(dongle_serial="1", band={"preset": "eu_ism"}, duration_s=90)


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ({"frequencies_hz": [433.92e6], "band": {"preset": "eu_433"}}, "either frequencies_hz or band"),
        ({"band": {"preset": "mars"}}, "unknown preset"),
        ({"band": {"preset": "us_915", "step_hz": 25_000}}, "the limit is 64"),
        ({"band": {"start_hz": 870e6, "stop_hz": 863e6}}, "greater than start_hz"),
        ({}, "at least one frequency"),
    ],
)
def test_invalid_band_requests_are_rejected(payload, message):
    with pytest.raises(ValidationError, match=message):
        DiscoveryCreate(dongle_serial="1", duration_s=43200, **payload)


# -- ranking --------------------------------------------------------------------------------------


def test_frame_repeats_of_one_transmission_count_once():
    # Live run: one io-homecontrol transmission, four frames within 100 ms, cleared the old
    # "3 sightings" threshold on its own.
    agg = _aggregator()
    frame = {
        "model": "Somfy-IOHC",
        "id": 550203394,
        "dst_id": 1056964608,
        "mac": "a2b8779b56b1",
        "counter": 27694,
        "freq1": 868.878,
        "freq2": 868.98,
    }
    for i in range(4):
        agg.add(frame, now=1000.0 + i * 0.03, tune_hz=868_700_000.0)

    row = agg.rank(RUN_12H)["devices"][0]

    assert (row["decodes"], row["transmissions"]) == (4, 1)
    assert row["confidence"] == "possible"
    # FSK carries the real channel: 868.93, not the 868.70 tune point it was heard from.
    assert row["frequency_kind"] == "measured"
    assert row["frequency_hz"] == pytest.approx(868.929e6)


def test_identical_payloads_far_apart_are_separate_transmissions():
    agg = _aggregator()
    reading = {"model": "TFA-TwinPlus", "id": 7, "channel": 1, "temperature_C": 11.7}
    agg.add(reading, now=0.0, tune_hz=TUNE_433)
    agg.add(reading, now=0.5, tune_hz=TUNE_433)
    agg.add(reading, now=60.0, tune_hz=TUNE_433)

    assert agg.rank(120.0)["devices"][0]["transmissions"] == 2


def test_secured_protocol_is_one_network_with_devices_counted_by_counter_sequence():
    # Survey: five Somfy-IOHC ids on one dst_id; counters at ~13.8k / 18.4k / 27.7k / 30.8k imply
    # 3-4 transmitters, and id 13332482 continued id 550203394's sequence (27699 -> 27700).
    agg = _aggregator()
    frames = [
        (13801, 101),
        (13802, 101),
        (18440, 202),
        (27699, 550203394),
        (27700, 13332482),
        (30810, 404),
        (30811, 505),
    ]
    for n, (counter, ident) in enumerate(frames):
        agg.add(
            {
                "model": "Somfy-IOHC",
                "id": ident,
                "dst_id": 1056964608,
                "counter": counter,
                "freq1": 868.88,
                "freq2": 868.98,
            },
            now=n * 1200.0,
            tune_hz=868_950_000.0,
        )

    result = agg.rank(RUN_12H)
    assert len(result["devices"]) == 1
    row = result["devices"][0]
    assert row["label"] == "Somfy-IOHC network 1056964608"
    assert row["ids_seen"] == 6
    assert row["estimated_devices"] == 4
    assert row["transmissions"] == 7


def test_persistent_weak_sensor_is_confirmed_without_any_signal_level():
    # TFA-TwinPlus: 210 decodes over 12 h at the noise floor (8 dB) - the weakest real device.
    agg = _aggregator()
    for i in range(210):
        agg.add(
            {"model": "TFA-TwinPlus", "id": 7, "channel": 1, "temperature_C": 10 + (i % 5) / 10, "snr": 8.0},
            now=i * (RUN_12H / 210),
            tune_hz=TUNE_433,
        )

    row = agg.rank(RUN_12H)["devices"][0]

    assert row["confidence"] == "confirmed"
    assert row["activity"] == "persistent"
    assert row["per_hour"] == pytest.approx(17.6, abs=0.3)
    # OOK: only known to the tune point, and the row says so.
    assert row["frequency_kind"] == "tune_point"
    assert row["frequency_hz"] == TUNE_433
    assert row["frequency_uncertainty_hz"] == BAND_SCAN_DEFAULT_SAMPLE_RATE_HZ / 2


def test_device_that_started_part_way_is_confirmed_not_called_an_event():
    # Interlogix ffd4cb looked like a keyfob after 4 decodes, but finished with 50 over 3.3 h.
    agg = _aggregator()
    start = 8 * HOUR
    for i in range(50):
        agg.add(
            {"model": "Interlogix-Security", "id": "ffd4cb", "subtype": "keyfob", "seq": i},
            now=start + i * (3.3 * HOUR / 49),
            tune_hz=TUNE_868,
        )

    row = agg.rank(RUN_12H)["devices"][0]

    assert row["confidence"] == "confirmed"
    assert row["activity"] == "part_of_run"
    assert row["per_hour"] == pytest.approx(15.2, abs=0.5)


def test_sparse_unkeyed_decodes_over_hours_are_noise():
    # Regency-Remote id=None: 3 decodes over 9 h crossed the count threshold but are noise.
    agg = _aggregator()
    for i, t in enumerate((0.5 * HOUR, 4 * HOUR, 9.5 * HOUR)):
        agg.add({"model": "Regency-Remote", "id": None, "cmd": i}, now=t, tune_hz=TUNE_433)

    row = agg.rank(RUN_12H)["devices"][0]

    assert row["confidence"] == "noise"
    assert any("scattered" in r for r in row["reasons"])
    assert "no stable device id" in row["reasons"]
    assert row["activity"] is None


@pytest.mark.parametrize(
    ("decode", "field"),
    [
        ({"model": "Opus-XT300", "id": 3, "temperature_C": -40.0}, "temperature_C"),
        ({"model": "Springfield-Soil", "id": 9, "temperature_C": -8.0, "moisture": 110}, "moisture"),
    ],
)
def test_physically_impossible_readings_are_noise_even_when_frequent(decode, field):
    agg = _aggregator()
    for i in range(6):
        agg.add({**decode, "n": i}, now=i * 300.0, tune_hz=TUNE_433)

    row = agg.rank(HOUR)["devices"][0]

    assert row["confidence"] == "noise"
    assert field in row["reasons"][0]


def test_all_f_id_is_never_confirmed():
    agg = _aggregator()
    for i in range(10):
        agg.add({"model": "Generic-Remote", "id": 0xFFFF, "cmd": i}, now=i * 60.0, tune_hz=TUNE_433)

    assert agg.rank(900.0)["devices"][0]["confidence"] == "possible"


def test_numbered_readings_are_range_checked_but_unrelated_fields_are_not():
    agg = _aggregator()
    for i in range(4):
        agg.add(
            {"model": "Multi", "id": 1, "temperature_2_C": 85.0, "moisture_raw": 700, "n": i},
            now=i * 60.0,
            tune_hz=TUNE_433,
        )

    row = agg.rank(300.0)["devices"][0]

    assert row["confidence"] == "noise"
    assert "temperature_2_C" in row["reasons"][0]
    assert "moisture_raw" not in row["reasons"][0]


def test_ranked_list_orders_confidence_then_transmissions_and_clusters_frequencies():
    agg = _aggregator()
    for i in range(30):
        agg.add({"model": "TFA-TwinPlus", "id": 7, "n": i}, now=i * 60.0, tune_hz=TUNE_433)
    for i in range(10):
        agg.add({"model": "Nexus-TH", "id": 2, "n": i}, now=i * 180.0, tune_hz=TUNE_433)
    for i in range(5):
        agg.add(
            {"model": "Somfy-IOHC", "id": 1, "dst_id": 5, "counter": i, "freq1": 868.88, "freq2": 868.98},
            now=i * 300.0,
            tune_hz=868_950_000.0,
        )
    agg.add({"model": "Stray", "id": 4}, now=10.0, tune_hz=TUNE_868)

    result = agg.rank(1800.0)

    assert [r["label"] for r in result["devices"]] == [
        "TFA-TwinPlus id 7",
        "Nexus-TH id 2",
        "Somfy-IOHC network 5",
        "Stray id 4",
    ]
    assert [(c["frequency_hz"], c["frequency_kind"], c["devices"]) for c in result["frequencies"]] == [
        (TUNE_433, "tune_point", ["TFA-TwinPlus id 7", "Nexus-TH id 2"]),
        (868_930_000.0, "measured", ["Somfy-IOHC network 5"]),
        (TUNE_868, "tune_point", ["Stray id 4"]),
    ]


def test_group_cap_truncates():
    agg = BandScanAggregator(sample_rate_hz=BAND_SCAN_DEFAULT_SAMPLE_RATE_HZ, max_groups=2)
    for ident in range(3):
        agg.add({"model": "Noise", "id": ident}, now=0.0, tune_hz=TUNE_433)

    result = agg.rank(60.0)

    assert len(result["devices"]) == 2
    assert result["truncated"] is True


# -- the run ----------------------------------------------------------------------------------------


async def test_band_run_ranks_only_after_it_finishes():
    cfg = DiscoveryCreate(dongle_serial="1", band={"preset": "eu_868"}, duration_s=90)
    run = DiscoveryRun(
        "run",
        DiscoveryConfig(
            dongle_serial="1",
            frequencies_hz=cfg.frequencies_hz,
            duration_s=cfg.duration_s,
            sample_rate_hz=cfg.sample_rate_hz,
            band=cfg.band.model_dump(),
        ),
    )
    run._on_device({"center_frequency": cfg.frequencies_hz[3]})
    for i in range(3):
        run._on_device({"model": "Interlogix-Security", "id": "800001", "n": i})

    running = run.snapshot()
    assert running["ranking"] is None
    assert running["band"]["label"] == "868 MHz SRD, EU"

    await run.finish()
    ranking = run.snapshot()["ranking"]

    row = ranking["devices"][0]
    assert row["label"] == "Interlogix-Security id 800001"
    assert row["frequency_hz"] == cfg.frequencies_hz[3]
    assert row["transmissions"] == 3


def test_plain_discovery_has_no_ranking():
    run = DiscoveryRun("run", DiscoveryConfig(dongle_serial="1", frequencies_hz=[433.92e6], duration_s=60))

    snapshot = run.snapshot()

    assert snapshot["band"] is None and snapshot["ranking"] is None
