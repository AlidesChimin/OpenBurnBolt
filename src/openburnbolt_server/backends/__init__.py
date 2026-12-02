# SPDX-License-Identifier: GPL-3.0-or-later
"""Optical drive backends (SimulatedDriveBackend and XorrisoBackend)."""

from openburnbolt_server.backends.base import (
    BackendError,
    MediaSnapshot,
    OpticalDriveBackend,
    ProgressCallback,
)
from openburnbolt_server.backends.simulated import SimulatedDriveBackend
from openburnbolt_server.backends.xorriso import XorrisoBackend

__all__ = [
    "BackendError",
    "MediaSnapshot",
    "OpticalDriveBackend",
    "ProgressCallback",
    "SimulatedDriveBackend",
    "XorrisoBackend",
]
