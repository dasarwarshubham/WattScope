"""
tests/test_hardware_smoke.py
Live Windows 10/11 x64 hardware integration smoke tests.
Skipped automatically unless RUN_HARDWARE_SMOKE=1 is set on a Windows host.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

pytestmark = pytest.mark.skipif(
    os.name != "nt" or os.environ.get("RUN_HARDWARE_SMOKE") != "1",
    reason="Hardware smoke tests run only on Windows 10/11 with RUN_HARDWARE_SMOKE=1",
)

from config import CalibrationSettings, FormFactor, GpuTelemetryState
from database import PowerDatabase
from hardware_detector import HardwareDetector, detect_connected_monitors
from power_modes import PowerModeController
from process_tracker import ProcessPowerTracker
from telemetry import compute_power_breakdown


def test_live_hardware_detector_and_power_computation():
    detector = HardwareDetector()
    detector.initialize()
    try:
        reading = detector.read_sensors()
        assert reading.cpu_name
        assert reading.cpu_tdp_w > 0.0
        assert reading.gpu_state in tuple(GpuTelemetryState)

        if reading.gpu_state == GpuTelemetryState.NO_DISCRETE_GPU:
            assert reading.gpu_watts is None

        monitors = detect_connected_monitors(detector.form_factor)
        res = compute_power_breakdown(
            form_factor=detector.form_factor,
            reading=reading,
            cpu_load_pct=15.0,
            external_monitors=monitors,
            display_asleep=False,
            settings=CalibrationSettings(),
        )
        assert res.wall_watts >= 0.0
        assert res.cpu_watts > 0.0
    finally:
        detector.close()


def test_live_process_tracker_and_pdh_gpu_warmup():
    tracker = ProcessPowerTracker()
    try:
        # Call 1 primes psutil & PDH counters
        first = tracker.sample_and_attribute(
            delta_seconds=0.0,
            cpu_watts=30.0,
            gpu_watts=0.0,
            cpu_idle_floor_w=10.0,
            gpu_idle_floor_w=0.0,
            has_active_discrete_gpu=False,
        )
        assert first == []

        # Call 2 produces valid proportional slices
        second = tracker.sample_and_attribute(
            delta_seconds=2.0,
            cpu_watts=30.0,
            gpu_watts=0.0,
            cpu_idle_floor_w=10.0,
            gpu_idle_floor_w=0.0,
            has_active_discrete_gpu=False,
        )
        assert len(second) >= 1
        total_kwh = sum(s.total_kwh for s in second)
        assert total_kwh == pytest.approx((30.0 * 2.0) / 3_600_000.0)
    finally:
        tracker.close()


def test_live_power_mode_controller_non_destructive_snapshot(tmp_path: Path):
    db = PowerDatabase(tmp_path / "smoke_modes.db")
    ctrl = PowerModeController(db)
    ctrl.initialize_and_recover()
    caps = ctrl.get_gpu_power_limit_capabilities()
    assert isinstance(caps.supported, bool)
    ctrl.restore_original_settings()
    db.close()