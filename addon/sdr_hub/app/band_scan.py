"""Band scan: find which frequencies have a device without being told them first (issue #28).

A discovery run needs exact frequencies, which is backwards for the question it answers - a user
who wants to know what is out there does not know that their thermometer sits at 433.83 rather
than 433.92, or that a Somfy motor transmits every twenty minutes at 868.93. A band scan takes a
band instead, tiles it with tune points that rtl_433 hops between, and at the end ranks what was
heard by how likely it is to be a real device.

The ranking rules are not guesses. They come from an overnight survey of one real home, vetted
entry by entry, and each rule below names the failure it prevents:

- Confidence comes from separate *transmissions*, not decodes. Frame-repeating protocols
  (io-homecontrol repeats each frame ~4x within 100 ms) otherwise look confirmed off a single
  burst, so identical decodes within REPEAT_WINDOW_S collapse into one.
- Never rank by signal strength or trust a passing CRC. The weakest signal in the survey was a
  genuine thermometer heard 210 times; spurious rows passed their CRC. Neither is used here.
- Physically impossible readings (-40 C, 110 % moisture) mark a decoder matching noise.
- A missing or all-F id cannot be told apart from noise, so it is never "confirmed".
- Raw count is necessary but not sufficient: noise smeared over a long run can reach 3. Density
  (transmissions per active hour) separates it - a real sensor ran ~17/h, noise ~0.3/h.
- Secured io-homecontrol frames carry no stable device id (consecutive counters appeared under
  different ids), so they are grouped per network (`dst_id`) and the device count is estimated
  from distinct counter sequences, never from distinct ids.
- OOK decodes report the tune point, not a measured frequency; only FSK `freq1`/`freq2` are real
  measurements. Every row says which it is, with the uncertainty of a tune point.
- Temporal shape (always there vs started part-way) cannot be judged mid-run - a device that just
  switched on looks like a burst - so the ranking is only computed once the run has finished.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

# Named bands a user can scan without knowing any frequency. Edges follow the licence-exempt
# allocations the targeted sensors use.
BAND_PRESETS: dict[str, dict[str, Any]] = {
    "eu_433": {"label": "433 MHz ISM, EU", "ranges": [(433.05e6, 434.79e6)]},
    "eu_868": {"label": "868 MHz SRD, EU", "ranges": [(863.0e6, 870.0e6)]},
    "eu_ism": {"label": "All EU ISM/SRD (433 + 868 MHz)", "ranges": [(433.05e6, 434.79e6), (863.0e6, 870.0e6)]},
    "us_315": {"label": "315 MHz, US (car remotes, TPMS)", "ranges": [(314.0e6, 316.0e6)]},
    "us_915": {"label": "915 MHz ISM, US", "ranges": [(902.0e6, 928.0e6)]},
}

# rtl_433 is run at this rate for a band scan unless the caller chooses one. It is what rtl_433
# itself picks once an FSK decoder is enabled, and the tune-point spacing is derived from it, so it
# is passed explicitly rather than left to rtl_433 - a planned step that assumed one capture width
# while rtl_433 used another would leave gaps between tune points.
BAND_SCAN_DEFAULT_SAMPLE_RATE_HZ: float = 1_024_000.0
# Fraction of the capture width used as the step between tune points. Overlapping slightly means a
# device sitting between two tune points is still inside at least one capture window.
BAND_SCAN_STEP_FRACTION: float = 0.8
MIN_BAND_STEP_HZ: float = 25_000.0
# A band scan dwells on every tune point in turn, so the point count multiplies the time needed for
# one pass. 64 points covers the whole US 915 band and keeps a pass under 11 minutes at 10 s dwell.
MAX_BAND_TUNE_POINTS: int = 64

# Identical decodes of one group closer together than this are frame repeats of one transmission.
REPEAT_WINDOW_S: float = 1.0
# Fewer separate transmissions than this is not evidence a device exists (survey: real 12-396,
# noise 1-2).
CONFIRM_TRANSMISSIONS: int = 3
# Below this many transmissions per active hour, over at least DENSITY_MIN_SPAN_H, the pattern is
# scattered noise (survey: real ~15-17/h, noise ~0.3/h).
DENSITY_FLOOR_PER_H: float = 1.0
DENSITY_MIN_SPAN_H: float = 1.0
# A group heard for at least this share of the run is a persistent device; otherwise it started or
# stopped part-way (or is event-driven).
PERSISTENT_SPAN_FRACTION: float = 0.75
# Frequencies of separate rows closer than this are one place on the dial: tuner crystal error
# alone moves a measured frequency by ~90 kHz.
FREQ_CLUSTER_TOLERANCE_HZ: float = 300_000.0
# A counter jump larger than this starts a new sequence, i.e. another transmitter. A device sends
# at most a few hundred frames in a 12-hour run, while separate devices on one network sat 3k-9k
# apart in the survey.
COUNTER_SEQUENCE_GAP: int = 1000

# Protocols whose id is not a stable device identity, mapped to the field that identifies the
# network instead.
SECURED_PROTOCOL_NETWORK_FIELD: dict[str, str] = {"Somfy-IOHC": "dst_id"}

# Physically plausible ranges for readings rtl_433 reports by name. A value outside is a decoder
# matching noise. -40 is excluded on purpose: it is the floor value spurious decodes report.
_PLAUSIBLE_RANGES: dict[str, tuple[float, float]] = {
    "temperature_C": (-39.9, 60.0),
    "temperature_F": (-39.8, 140.0),
    "humidity": (0.0, 100.0),
    "moisture": (0.0, 100.0),
    "battery_ok": (0.0, 1.0),
    "pressure_hPa": (850.0, 1100.0),
}

# Fields that vary between frames of one transmission, or describe reception rather than content.
_SIGNATURE_EXCLUDED = frozenset({"time", "freq", "freq1", "freq2", "rssi", "snr", "noise", "mod"})
# Bounds on what one group retains, so a 12-hour run cannot grow without limit.
_MAX_MEASURED_SAMPLES = 256
_MAX_COUNTERS = 2048
_MAX_IDS = 64


def plan_tune_points(ranges: list[tuple[float, float]], step_hz: float) -> list[float]:
    """Tune points (Hz) tiling each range evenly, centred so no edge is left uncovered."""
    points: list[float] = []
    for start, stop in ranges:
        span = stop - start
        count = max(1, math.ceil(span / step_hz))
        actual_step = span / count
        points.extend(round((start + actual_step * (i + 0.5)) / 1000.0) * 1000.0 for i in range(count))
    return points


def default_step_hz(sample_rate_hz: float) -> float:
    return max(MIN_BAND_STEP_HZ, sample_rate_hz * BAND_SCAN_STEP_FRACTION)


def _is_degenerate_id(ident: Any) -> bool:
    if ident is None:
        return True
    if isinstance(ident, bool):
        return False
    if isinstance(ident, int):
        text = format(ident, "x") if ident >= 0 else ""
    elif isinstance(ident, str):
        text = ident.strip().lower().removeprefix("0x")
    else:
        return False
    return len(text) >= 2 and set(text) == {"f"}


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _numbered_pattern(name: str) -> re.Pattern[str]:
    stem, _, unit = name.partition("_")
    return re.compile(rf"^{re.escape(stem)}_\d+" + (rf"_{re.escape(unit)}$" if unit else "$"))


# Multi-sensor devices number their readings: temperature_1_C, humidity_2.
_NUMBERED_RANGES = [(_numbered_pattern(name), bounds) for name, bounds in _PLAUSIBLE_RANGES.items()]


def _bounds_for(key: str) -> tuple[float, float] | None:
    bounds = _PLAUSIBLE_RANGES.get(key)
    if bounds is not None:
        return bounds
    return next((b for pattern, b in _NUMBERED_RANGES if pattern.match(key)), None)


def _implausible_fields(device: dict[str, Any]) -> list[str]:
    bad = []
    for key, value in device.items():
        bounds = _bounds_for(key)
        number = _number(value)
        if bounds is not None and number is not None and not bounds[0] <= number <= bounds[1]:
            bad.append(key)
    return bad


def _json_safe_scalar(value: Any) -> Any:
    """An identity field as something the API's strict JSON encoder accepts."""
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, int):
        return value if -(2**63) <= value <= 2**64 - 1 else str(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return str(value)


def _signature(device: dict[str, Any]) -> tuple:
    return tuple(sorted((k, repr(v)) for k, v in device.items() if k not in _SIGNATURE_EXCLUDED))


def _mhz_to_hz(value: Any) -> float | None:
    number = _number(value)
    if number is None:
        return None
    hz = number * 1e6
    return hz if math.isfinite(hz) else None


def _count_sequences(counters: list[int]) -> int:
    if not counters:
        return 0
    ordered = sorted(counters)
    return 1 + sum(1 for a, b in zip(ordered, ordered[1:], strict=False) if b - a > COUNTER_SEQUENCE_GAP)


@dataclass
class _Group:
    key: str
    model: str
    ident: Any
    channel: Any
    network: Any = None
    secured: bool = False
    unkeyable: bool = False
    decodes: int = 0
    transmissions: int = 0
    first_seen: float = 0.0
    last_seen: float = 0.0
    implausible_decodes: int = 0
    implausible_fields: set[str] = field(default_factory=set)
    measured_hz: list[float] = field(default_factory=list)
    tune_hits: dict[float, int] = field(default_factory=dict)
    counters: set[int] = field(default_factory=set)
    ids: set[str] = field(default_factory=set)
    sample: dict[str, Any] = field(default_factory=dict)
    last_signature: tuple | None = None
    last_signature_at: float = -math.inf


class BandScanAggregator:
    """Accumulates decodes of one band scan and ranks them once the run is over."""

    def __init__(self, sample_rate_hz: float, max_groups: int) -> None:
        self._sample_rate_hz = sample_rate_hz
        self._max_groups = max_groups
        self._groups: dict[str, _Group] = {}
        self.truncated = False

    def add(
        self,
        device: dict[str, Any],
        now: float,
        tune_hz: float | None,
        sample: dict[str, Any] | None = None,
    ) -> None:
        model = device.get("model")
        if not isinstance(model, str) or not model:
            return
        network_field = SECURED_PROTOCOL_NETWORK_FIELD.get(model)
        ident = device.get("id")
        channel = device.get("channel")
        if network_field is not None:
            network = device.get(network_field)
            key = f"{model}|network|{'' if network is None else network}"
            unkeyable = network is None
        else:
            network = None
            key = f"{model}|{'' if ident is None else ident}|{'' if channel is None else channel}"
            unkeyable = _is_degenerate_id(ident)
        group = self._groups.get(key)
        if group is None:
            if len(self._groups) >= self._max_groups:
                self.truncated = True
                return
            group = self._groups[key] = _Group(
                key=key,
                model=model,
                ident=None if network_field else _json_safe_scalar(ident),
                channel=None if network_field else _json_safe_scalar(channel),
                network=_json_safe_scalar(network),
                secured=network_field is not None,
                unkeyable=unkeyable,
                first_seen=now,
            )
        group.decodes += 1
        group.last_seen = now
        if sample is not None:
            group.sample = sample
        bad = _implausible_fields(device)
        if bad:
            group.implausible_decodes += 1
            group.implausible_fields.update(bad)
        if group.secured:
            counter = device.get("counter")
            if isinstance(counter, int) and not isinstance(counter, bool) and len(group.counters) < _MAX_COUNTERS:
                group.counters.add(counter)
            if ident is not None and len(group.ids) < _MAX_IDS:
                group.ids.add(str(ident))

        signature = _signature(device)
        if signature == group.last_signature and now - group.last_signature_at <= REPEAT_WINDOW_S:
            group.last_signature_at = now
            return
        group.last_signature = signature
        group.last_signature_at = now
        group.transmissions += 1

        tones = [t for t in (_mhz_to_hz(device.get("freq1")), _mhz_to_hz(device.get("freq2"))) if t is not None]
        if tones and len(group.measured_hz) < _MAX_MEASURED_SAMPLES:
            group.measured_hz.append(sum(tones) / len(tones))
        if tune_hz is not None:
            group.tune_hits[tune_hz] = group.tune_hits.get(tune_hz, 0) + 1

    def rank(self, run_elapsed_s: float) -> dict[str, Any]:
        """The ranked result. Only meaningful once the run is over - see the module docstring."""
        rows = [self._row(group, run_elapsed_s) for group in self._groups.values()]
        order = {"confirmed": 0, "possible": 1, "noise": 2}
        rows.sort(key=lambda r: (order[r["confidence"]], -r["transmissions"], r["label"]))
        return {
            "elapsed_s": round(run_elapsed_s, 1),
            "devices": rows,
            "frequencies": _cluster_frequencies([r for r in rows if r["confidence"] != "noise"]),
            "truncated": self.truncated,
        }

    def _row(self, group: _Group, run_elapsed_s: float) -> dict[str, Any]:
        span_s = max(0.0, group.last_seen - group.first_seen)
        span_h = span_s / 3600.0
        density = group.transmissions / span_h if span_h > 0 else None
        reasons: list[str] = []
        confidence = "confirmed"
        if group.implausible_decodes * 2 > group.decodes:
            confidence = "noise"
            reasons.append(f"readings outside physical range ({', '.join(sorted(group.implausible_fields))})")
        if span_h >= DENSITY_MIN_SPAN_H and density is not None and density < DENSITY_FLOOR_PER_H:
            confidence = "noise"
            reasons.append(f"only {group.transmissions} transmissions scattered over {span_h:.1f} h")
        if group.unkeyable:
            if confidence != "noise":
                confidence = "possible"
            reasons.append("no stable device id" if not group.secured else "no network address")
        if group.transmissions < CONFIRM_TRANSMISSIONS:
            if confidence != "noise":
                confidence = "possible"
            reasons.append(f"fewer than {CONFIRM_TRANSMISSIONS} separate transmissions")

        if group.measured_hz:
            ordered = sorted(group.measured_hz)
            frequency_hz = ordered[len(ordered) // 2]
            frequency_kind = "measured"
            uncertainty_hz = max(5_000.0, (ordered[-1] - ordered[0]) / 2)
        elif group.tune_hits:
            frequency_hz = max(group.tune_hits.items(), key=lambda item: (item[1], -item[0]))[0]
            frequency_kind = "tune_point"
            # OOK decodes are heard anywhere inside the capture window around the tune point.
            uncertainty_hz = self._sample_rate_hz / 2
        else:
            frequency_hz = None
            frequency_kind = None
            uncertainty_hz = None

        if group.secured:
            label = f"{group.model} network {group.network if group.network is not None else '?'}"
        else:
            parts = [group.model]
            if group.ident is not None:
                parts.append(f"id {group.ident}")
            if group.channel is not None:
                parts.append(f"ch {group.channel}")
            label = " ".join(parts)

        row: dict[str, Any] = {
            "key": group.key,
            "label": label,
            "model": group.model,
            "id": group.ident,
            "channel": group.channel,
            "secured": group.secured,
            "confidence": confidence,
            "reasons": reasons,
            "transmissions": group.transmissions,
            "decodes": group.decodes,
            "first_seen": group.first_seen,
            "last_seen": group.last_seen,
            "span_s": round(span_s, 1),
            "per_hour": round(density, 2) if density is not None else None,
            "activity": _activity(span_s, run_elapsed_s) if confidence != "noise" else None,
            "frequency_hz": frequency_hz,
            "frequency_kind": frequency_kind,
            "frequency_uncertainty_hz": uncertainty_hz,
            "tune_points_hz": sorted(group.tune_hits),
            "sample": group.sample,
        }
        if group.secured:
            row["network"] = group.network
            row["ids_seen"] = len(group.ids)
            # Distinct counter sequences, not distinct ids: one transmitter's consecutive frames
            # decoded under different ids in the survey.
            row["estimated_devices"] = _count_sequences(list(group.counters)) or None
        return row


def _activity(span_s: float, run_elapsed_s: float) -> str:
    if run_elapsed_s > 0 and span_s >= PERSISTENT_SPAN_FRACTION * run_elapsed_s:
        return "persistent"
    return "part_of_run"


def _cluster_frequencies(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Groups rows by where they sit on the dial - the list a user turns into receivers."""
    placed = sorted((r for r in rows if r["frequency_hz"] is not None), key=lambda r: r["frequency_hz"])
    clusters: list[dict[str, Any]] = []
    for row in placed:
        current = clusters[-1] if clusters else None
        if current is not None and row["frequency_hz"] - current["_last_hz"] <= FREQ_CLUSTER_TOLERANCE_HZ:
            current["_rows"].append(row)
            current["_last_hz"] = row["frequency_hz"]
        else:
            clusters.append({"_rows": [row], "_last_hz": row["frequency_hz"]})
    order = {"confirmed": 0, "possible": 1}
    result = []
    for cluster in clusters:
        members = cluster["_rows"]
        total = sum(r["transmissions"] for r in members)
        weighted = sum(r["frequency_hz"] * r["transmissions"] for r in members) / total if total else None
        measured = all(r["frequency_kind"] == "measured" for r in members)
        result.append(
            {
                "frequency_hz": round(weighted / 1000.0) * 1000.0 if weighted is not None else None,
                "frequency_kind": "measured" if measured else "tune_point",
                "frequency_uncertainty_hz": max(r["frequency_uncertainty_hz"] or 0.0 for r in members),
                "confidence": min((r["confidence"] for r in members), key=order.__getitem__),
                "transmissions": total,
                "devices": [r["label"] for r in members],
            }
        )
    result.sort(key=lambda c: (order[c["confidence"]], -c["transmissions"]))
    return result
