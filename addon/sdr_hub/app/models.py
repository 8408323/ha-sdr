from __future__ import annotations

import math
from enum import Enum

from pydantic import BaseModel, Field, model_validator

from band_scan import (
    BAND_PRESETS,
    BAND_SCAN_DEFAULT_SAMPLE_RATE_HZ,
    MAX_BAND_TUNE_POINTS,
    MIN_BAND_STEP_HZ,
    default_step_hz,
    plan_tune_points,
)
from constants import (
    DEFAULT_DISCOVERY_DURATION_S,
    DEFAULT_GAIN_DB,
    DEFAULT_HOP_INTERVAL_S,
    DEFAULT_SAMPLE_RATE_HZ,
    FFT_SIZE,
    MAX_DISCOVERY_DURATION_S,
    MAX_DISCOVERY_GAIN_DB,
    MAX_DISCOVERY_SAMPLE_RATE_HZ,
    MAX_NATIVE_BINS,
    MAX_PPM_ERROR,
    MIN_DISCOVERY_DURATION_S,
    MIN_DISCOVERY_GAIN_DB,
    MIN_DISCOVERY_SAMPLE_RATE_HZ,
)


class EntityStatus(str, Enum):
    """Lifecycle status of a receiver or sweep."""

    RUNNING = "running"
    ERROR = "error"
    # Used only in a transient status *broadcast* (never persisted on a Receiver/Sweep model -
    # the entity is already removed from bookkeeping by the time this fires) when a sweep's
    # capture thread finally exits after its stop() call had already timed out and returned an
    # error to the original caller - see DeviceManager._on_sweep_late_stop.
    STOPPED = "stopped"


class EntityKind(str, Enum):
    """Which kind of pooled entity a status/event refers to."""

    RECEIVER = "receiver"
    SWEEP = "sweep"


class DongleInfo(BaseModel):
    serial: str
    label: str
    driver: str  # SoapySDR driver module (e.g. "rtlsdr", "hackrf") - only "rtlsdr" supports receivers
    in_use_by: str | None = None


def _validate_rtl433_params(frequencies_hz: list[float], hop_interval_s: int) -> None:
    """Checks the arguments that reach rtl_433's command line, shared by every model that builds one.

    A non-positive frequency or hop interval is not caught anywhere below this point: it becomes
    `-f -1000` or `-H 0`, rtl_433 rejects the arguments and exits immediately, and the caller has
    already been told its receiver started successfully - so the failure surfaces as an entity
    that mysteriously goes to ERROR rather than as a rejected request. Shared as a function rather
    than a base class so both models keep their own field order and neither gains a field it does
    not use; the point is only that two entry points to the same subprocess cannot disagree about
    what is valid.
    """
    for freq in frequencies_hz:
        # isfinite first: Pydantic accepts NaN and infinity as floats, and both slip past a bare
        # positivity test (NaN <= 0 and inf <= 0 are each false). Rtl433Decoder.start() then calls
        # int(freq), which raises for either - after the dongle has already been claimed, so an
        # invalid request surfaces as a 500 rather than a validation error.
        if not math.isfinite(freq) or freq <= 0:
            raise ValueError("frequencies_hz entries must be positive finite numbers")
    if hop_interval_s <= 0:
        raise ValueError("hop_interval_s must be positive")


class ReceiverCreate(BaseModel):
    dongle_serial: str
    # Optional disambiguator: only needed when dongle_serial alone matches more than one
    # attached device (e.g. two different SoapySDR drivers, or devices that omit a serial
    # and all report an empty one) - the panel always sends the driver of whichever specific
    # device it displayed, so a plain serial match is normally unambiguous and this is unset.
    dongle_driver: str | None = None
    # User-given friendly name shown in the panel/coverage view instead of/alongside raw
    # frequencies - purely cosmetic, never interpreted by the add-on itself.
    label: str | None = None
    frequencies_hz: list[float] = Field(..., min_length=1)
    protocols: list[int] = Field(default_factory=list)
    hop_interval_s: int = DEFAULT_HOP_INTERVAL_S

    @model_validator(mode="after")
    def _validate(self) -> ReceiverCreate:
        _validate_rtl433_params(self.frequencies_hz, self.hop_interval_s)
        return self


class Receiver(ReceiverCreate):
    id: str
    status: EntityStatus = EntityStatus.RUNNING


class BandSpec(BaseModel):
    """A band to scan instead of exact frequencies: a named preset, or a custom start/stop.

    `label`, `ranges` and `step_hz` are filled in by validation, so a run's snapshot always says
    exactly what was tiled - including when the caller only named a preset.
    """

    preset: str | None = None
    start_hz: float | None = None
    stop_hz: float | None = None
    step_hz: float | None = Field(default=None, ge=MIN_BAND_STEP_HZ)
    label: str | None = None
    ranges: list[tuple[float, float]] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate(self) -> BandSpec:
        if self.preset is not None:
            if self.start_hz is not None or self.stop_hz is not None:
                raise ValueError("band: give either a preset or start_hz/stop_hz, not both")
            preset = BAND_PRESETS.get(self.preset)
            if preset is None:
                raise ValueError(f"band: unknown preset {self.preset!r} (known: {', '.join(BAND_PRESETS)})")
            self.label = preset["label"]
            self.ranges = list(preset["ranges"])
            return self
        if self.start_hz is None or self.stop_hz is None:
            raise ValueError("band: needs a preset or both start_hz and stop_hz")
        for value in (self.start_hz, self.stop_hz):
            if not math.isfinite(value) or value <= 0:
                raise ValueError("band: start_hz and stop_hz must be positive finite numbers")
        if self.stop_hz <= self.start_hz:
            raise ValueError("band: stop_hz must be greater than start_hz")
        self.label = self.label or f"{self.start_hz / 1e6:.3f}-{self.stop_hz / 1e6:.3f} MHz"
        self.ranges = [(self.start_hz, self.stop_hz)]
        return self


class DiscoveryCreate(BaseModel):
    """A time-boxed listen that reports what is transmitting without creating any entity.

    Shares ReceiverCreate's shape deliberately - same dongle selection, same frequency list, same
    protocol filter - because the natural next step after a discovery is starting a receiver on
    one of its results, and a user should not have to re-express the same thing differently.

    Either `frequencies_hz` or `band` is given. A band is turned into tune points here, so every
    later stage - the duration check below, the rtl_433 command line - sees an ordinary frequency
    list and needs no band-specific path.
    """

    dongle_serial: str
    # See ReceiverCreate.dongle_driver - same optional disambiguator, same reasoning.
    dongle_driver: str | None = None
    frequencies_hz: list[float] = Field(default_factory=list)
    band: BandSpec | None = None
    protocols: list[int] = Field(default_factory=list)
    hop_interval_s: int = DEFAULT_HOP_INTERVAL_S
    # Bounded on both ends rather than merely defaulted. Below the minimum the answer is
    # meaningless - ISM sensors report every 30-60 s, so a 2-second listen reports an empty band
    # whatever is actually there - and above the maximum this stops being a discovery and becomes
    # a receiver that holds the dongle claim, blocking every sweep and receiver on that device
    # for as long as it runs.
    duration_s: int = Field(
        default=DEFAULT_DISCOVERY_DURATION_S,
        ge=MIN_DISCOVERY_DURATION_S,
        le=MAX_DISCOVERY_DURATION_S,
    )
    # Optional overrides. None is not a sentinel for a default here - it means "do not pass the
    # flag at all", which is genuinely different from passing any value, since rtl_433's own
    # behaviour is automatic gain and a decoder-dependent sample rate.
    gain_db: float | None = Field(default=None, ge=MIN_DISCOVERY_GAIN_DB, le=MAX_DISCOVERY_GAIN_DB)
    sample_rate_hz: float | None = Field(default=None, ge=MIN_DISCOVERY_SAMPLE_RATE_HZ, le=MAX_DISCOVERY_SAMPLE_RATE_HZ)
    # Decoders to switch off, leaving the rest enabled - the opposite question to `protocols`.
    exclude_protocols: list[int] = Field(default_factory=list)
    ppm_error: int | None = Field(default=None, ge=-MAX_PPM_ERROR, le=MAX_PPM_ERROR)

    @model_validator(mode="after")
    def _validate(self) -> DiscoveryCreate:
        if self.band is not None:
            if self.frequencies_hz:
                raise ValueError("give either frequencies_hz or band, not both")
            # Passed to rtl_433 explicitly: the tune-point spacing is derived from the capture
            # width, and leaving the rate to rtl_433 could open gaps between tune points.
            if self.sample_rate_hz is None:
                self.sample_rate_hz = BAND_SCAN_DEFAULT_SAMPLE_RATE_HZ
            if self.band.step_hz is None:
                self.band.step_hz = default_step_hz(self.sample_rate_hz)
            self.frequencies_hz = plan_tune_points(self.band.ranges, self.band.step_hz)
            if len(self.frequencies_hz) > MAX_BAND_TUNE_POINTS:
                raise ValueError(
                    f"band needs {len(self.frequencies_hz)} tune points at a {self.band.step_hz / 1e3:.0f} kHz "
                    f"step; the limit is {MAX_BAND_TUNE_POINTS} - use a narrower band or a larger step"
                )
        elif not self.frequencies_hz:
            raise ValueError("frequencies_hz must list at least one frequency (or give a band)")
        _validate_rtl433_params(self.frequencies_hz, self.hop_interval_s)
        # rtl_433 visits the frequencies in turn, dwelling hop_interval_s on each, so a run has to
        # last at least one full cycle or some frequencies are never listened to at all. That
        # failure is silent and actively misleading: the finished card reports "nothing was heard"
        # for a frequency the receiver was never tuned to. Rejected rather than silently shortened,
        # since the caller asked for a specific dwell and quietly changing it would make the
        # result mean something other than what was requested.
        # Both lists together is a contradiction rather than a refinement: naming any protocol
        # already disables every other decoder, so an exclusion alongside it can only name
        # something that is off anyway. Rejected rather than ignored, because a user who wrote
        # both plainly meant one of them and should be told which is being honoured.
        if self.protocols and self.exclude_protocols:
            raise ValueError(
                "protocols and exclude_protocols cannot be combined: naming protocols already "
                "disables every other decoder"
            )
        for protocol in self.exclude_protocols:
            if protocol <= 0:
                raise ValueError("exclude_protocols entries must be positive protocol numbers")
        needed = len(self.frequencies_hz) * self.hop_interval_s
        if len(self.frequencies_hz) > 1 and self.duration_s < needed:
            raise ValueError(
                f"duration_s must be at least {needed}s to visit all {len(self.frequencies_hz)} "
                f"frequencies at a {self.hop_interval_s}s hop interval"
            )
        return self


class SweepCreate(BaseModel):
    dongle_serial: str
    # See ReceiverCreate.dongle_driver - same optional disambiguator, same reasoning.
    dongle_driver: str | None = None
    # See ReceiverCreate.label - same purely-cosmetic friendly name.
    label: str | None = None
    start_hz: float
    stop_hz: float
    sample_rate: float = DEFAULT_SAMPLE_RATE_HZ
    gain: float = DEFAULT_GAIN_DB

    @model_validator(mode="after")
    def _validate_range(self) -> SweepCreate:
        # Checked before any arithmetic on sample_rate below: a zero or negative rate reaches
        # the scanner as a zero/negative bin_hz, which either raises ZeroDivisionError deriving
        # n_bins_total or produces a nonsensical negative bin count/half_span - either way the
        # sweep dies in the background thread well after the caller was told it started
        # successfully. This is the shared model used by both the HA service call path and the
        # panel's WS-command path, so it's the one place that actually guards every caller.
        if self.sample_rate <= 0:
            raise ValueError("sample_rate must be positive")
        if self.stop_hz <= self.start_hz:
            raise ValueError("stop_hz must be greater than start_hz")
        # A positive range narrower than one FFT bin (bin_hz = sample_rate/FFT_SIZE, e.g.
        # ~1.17kHz at the default sample rate) passed the check above but still produces
        # n_bins_total == 0 in the scanner - an empty power_db that crashes the panel's
        # getImageData/createImageData calls (zero width) instead of just failing to start.
        bin_hz = self.sample_rate / FFT_SIZE
        if (self.stop_hz - self.start_hz) < bin_hz:
            raise ValueError(f"range must be at least one bin wide ({bin_hz:.1f} Hz at this sample rate)")
        # The scanner allocates a native-resolution row of n_bins_total float32s *before* any
        # downsampling (see MAX_ROW_POINTS) - unbounded, a mistyped huge stop_hz or a tiny
        # positive sample_rate can request an allocation of tens of millions to billions of
        # bins, which either OOMs the add-on's capture thread/container or takes so long the
        # sweep looks hung, well after this request was already accepted.
        n_bins_total = int((self.stop_hz - self.start_hz) / bin_hz)
        if n_bins_total > MAX_NATIVE_BINS:
            # bin_hz = sample_rate / FFT_SIZE, so a *lower* sample rate makes bin_hz smaller and
            # n_bins_total = range/bin_hz larger - the opposite of what's needed here. The
            # actionable fixes are a narrower range or a *higher* sample rate.
            raise ValueError(
                f"range too wide at this sample rate: {n_bins_total} native bins exceeds the "
                f"{MAX_NATIVE_BINS} limit - use a narrower range or a higher sample rate"
            )
        return self


class Sweep(SweepCreate):
    id: str
    status: EntityStatus = EntityStatus.RUNNING
