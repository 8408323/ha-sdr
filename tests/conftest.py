"""Test setup for the add-on's modules.

The add-on imports its modules as top-level names (app/ is the working directory inside the
container), which pyproject's pytest `pythonpath` reproduces. SoapySDR only exists as a Debian
package in the add-on image, so a minimal stand-in is installed before anything imports it: the
tests exercise the pool, discovery and sequencing logic, never real hardware.
"""

from __future__ import annotations

import sys
import types

import pytest


class _FakeSoapyDevice:
    enumerated: list[dict[str, str]] = []

    @staticmethod
    def enumerate() -> list[dict[str, str]]:
        return [dict(d) for d in _FakeSoapyDevice.enumerated]


_soapy = types.ModuleType("SoapySDR")
_soapy.Device = _FakeSoapyDevice
_soapy.SOAPY_SDR_CF32 = "CF32"
_soapy.SOAPY_SDR_OVERFLOW = -4
_soapy.SOAPY_SDR_RX = 0
sys.modules.setdefault("SoapySDR", _soapy)


@pytest.fixture
def attached_dongles():
    """Sets what SoapySDR reports as attached, restoring an empty bus afterwards."""

    def _attach(*devices: dict[str, str]) -> None:
        _FakeSoapyDevice.enumerated = list(devices)

    yield _attach
    _FakeSoapyDevice.enumerated = []
