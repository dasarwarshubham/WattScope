"""
tests/test_unit_core.py
Fast, deterministic unit tests for PC Power Tracker (zero hardware dependencies):
1. Desktop AC power equation (no discrete GPU vs. active discrete GPU) & DC-only PSU headroom
2. TDP load fallback estimator when MSR/RAPL sensor is unavailable
3. Tri-state discrete GPU telemetry handling (missing sensor never coerced to 0.0W)
4. Laptop 3 power states (AC Charging, AC Full, Battery Discharging without double-counting)
5. Internal laptop panel exclusion (VideoOutputTechnology == 0x80000000) & display sleep drop
6. Monotonic sleep/hibernation gap rejection (> 15s discarded)
7. Midnight (00:00 IST) & ToD solar-hour (09:00 / 17:00 IST) proportional energy splitting
8. Billing cycle reset day (1..31) clamping across February (leap & non-leap) and April
9. Per-app CPU + GPU attribution with idle floor & unattributed residual preservation
10. MERC FY 2026-27 MSEDCL LT-I(B) progressive slabs, wheeling, 3-phase ₹435 fixed charge,
    municipal supplement, 16% duty, ToD solar rebate, household baseline marginal cost,
    and printed bill reconciliation
11. SQLite WAL database persistence, Session Stopwatch, and CSV export
12. PowerModeController dirty backup snapshot & crash-recovery restoration
"""

from __future__ import annotations

import csv
import sys
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

# Ensure project root is importable when running `pytest` directly
ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from billing_engine import (
    calculate_maharashtra_bill,
    calculate_meter_bill,
    project_month_end_bill,
    reconcile_with_printed_bill,
)
from config import (
    CalibrationSettings,
    FormFactor,
    GpuTelemetryState,
    LOCAL_TZ,
    PowerSourceState,
    TariffProfile,
    TelemetryMode,
    UTC_TZ,
)
from database import PowerDatabase
from hardware_detector import (
    BatteryReading,
    HardwareReading,
    MonitorInfo,
    estimate_monitor_watts,
)
from power_modes import BACKUP_SETTINGS_KEY, PowerModeController
from process_tracker import (
    ProcessPowerTracker,
    SYSTEM_IDLE_LABEL,
    UNATTRIBUTED_LABEL,
)
from telemetry import (
    PowerComputationResult,
    TelemetrySnapshot,
    TelemetryWorker,
    compute_power_breakdown,
    get_billing_cycle_id,
    split_interval_energy,
)


# ---------------------------------------------------------------------------
# 1. Desktop & Laptop Power Formulas + PSU Headroom
# ---------------------------------------------------------------------------


def test_desktop_ac_power_no_gpu_and_unconfigured_psu():
    settings = CalibrationSettings(
        psu_efficiency_pct=90.0,
        cooling_vrm_overhead_w=18.0,
        shared_socket_w=15.0,
        rated_psu_capacity_w=None,
    )
    reading = HardwareReading(
        cpu_name="Intel Core i9-14900K",
        cpu_tdp_w=125.0,
        cpu_package_w=54.0,
        cpu_temp_c=48.0,
        has_cpu_power_sensor=True,
        gpu_state=GpuTelemetryState.NO_DISCRETE_GPU,
        gpu_name=None,
        gpu_watts=None,
        gpu_temp_c=None,
        gpu_power_limit_supported=False,
        battery=BatteryReading(False, True, None, None, None),
    )
    monitors = [
        MonitorInfo(
            monitor_id="DELL27",
            manufacturer="DEL",
            model_name="Dell S2721DGF",
            diagonal_inches=27.0,
            width_px=2560,
            height_px=1440,
            refresh_hz=165,
            is_internal=False,
            estimated_watts=35.0,
        )
    ]

    res = compute_power_breakdown(
        form_factor=FormFactor.DESKTOP,
        reading=reading,
        cpu_load_pct=15.0,
        external_monitors=monitors,
        display_asleep=False,
        settings=settings,
    )

    # Internal DC = 54 + 0 + 18 = 72W; PSU AC = 72 / 0.90 = 80W; Wall = 80 + 35 + 15 = 130W
    assert res.power_source == PowerSourceState.DESKTOP_AC
    assert res.telemetry_mode == TelemetryMode.SENSOR_DERIVED
    assert res.internal_dc_watts == pytest.approx(72.0)
    assert res.wall_watts == pytest.approx(130.0)
    assert res.psu_headroom_pct is None


def test_desktop_ac_with_discrete_gpu_and_dc_only_psu_headroom():
    settings = CalibrationSettings(
        psu_efficiency_pct=90.0,
        cooling_vrm_overhead_w=18.0,
        shared_socket_w=15.0,
        rated_psu_capacity_w=1000.0,
    )
    reading = HardwareReading(
        cpu_name="Intel Core i9-14900K",
        cpu_tdp_w=125.0,
        cpu_package_w=54.0,
        cpu_temp_c=62.0,
        has_cpu_power_sensor=True,
        gpu_state=GpuTelemetryState.GPU_DETECTED_ACTIVE,
        gpu_name="NVIDIA GeForce RTX 4070",
        gpu_watts=198.0,
        gpu_temp_c=65.0,
        gpu_power_limit_supported=True,
        battery=BatteryReading(False, True, None, None, None),
    )
    monitors = [
        MonitorInfo("DELL27", "DEL", "S2721DGF", 27.0, 2560, 1440, 165, False, 35.0)
    ]

    res = compute_power_breakdown(
        form_factor=FormFactor.DESKTOP,
        reading=reading,
        cpu_load_pct=40.0,
        external_monitors=monitors,
        display_asleep=False,
        settings=settings,
    )

    # Internal DC = 54 + 198 + 18 = 270W -> PSU headroom = 270 / 1000 = 27.0%
    # Wall AC = (270 / 0.90) + 35 + 15 = 350W
    assert res.internal_dc_watts == pytest.approx(270.0)
    assert res.wall_watts == pytest.approx(350.0)
    assert res.psu_headroom_pct == pytest.approx(27.0)


def test_tdp_fallback_and_gpu_missing_telemetry_tri_state():
    settings = CalibrationSettings(psu_efficiency_pct=100.0, cooling_vrm_overhead_w=0.0, shared_socket_w=0.0)
    reading = HardwareReading(
        cpu_name="Intel Core i9-14900K",
        cpu_tdp_w=100.0,
        cpu_package_w=None,  # PawnIO missing
        cpu_temp_c=None,
        has_cpu_power_sensor=False,
        gpu_state=GpuTelemetryState.GPU_DETECTED_NO_TELEMETRY,
        gpu_name="Discrete GPU",
        gpu_watts=None,
        gpu_temp_c=None,
        gpu_power_limit_supported=False,
        battery=BatteryReading(False, True, None, None, None),
    )

    res = compute_power_breakdown(
        form_factor=FormFactor.DESKTOP,
        reading=reading,
        cpu_load_pct=50.0,
        external_monitors=[],
        display_asleep=False,
        settings=settings,
    )

    # 100W * (0.12 + 0.88 * 0.50) = 56.0W
    assert res.telemetry_mode == TelemetryMode.TDP_ESTIMATED
    assert res.cpu_watts == pytest.approx(56.0)
    assert res.gpu_watts_effective == pytest.approx(0.0)


def test_laptop_three_power_states_and_no_double_counting():
    settings = CalibrationSettings(
        adapter_efficiency_pct=90.0,
        laptop_system_display_baseline_w=12.0,
        bill_unplugged_battery=False,
    )
    monitors = [
        MonitorInfo("INTERNAL", "BOE", "eDP Panel", 15.6, 1920, 1080, 144, True, 0.0),
        MonitorInfo("EXT27", "DEL", "External 27", 27.0, 2560, 1440, 60, False, 30.0),
    ]

    # 1. Plugged in & Charging (+36W)
    charging_reading = HardwareReading(
        cpu_name="Intel Core i7-13700H",
        cpu_tdp_w=45.0,
        cpu_package_w=15.0,
        cpu_temp_c=50.0,
        has_cpu_power_sensor=True,
        gpu_state=GpuTelemetryState.NO_DISCRETE_GPU,
        gpu_name=None,
        gpu_watts=None,
        gpu_temp_c=None,
        gpu_power_limit_supported=False,
        battery=BatteryReading(True, True, 55.0, 36.0, 92.0, "WIN32_IOCTL"),
    )
    r_chg = compute_power_breakdown(
        FormFactor.LAPTOP, charging_reading, 20.0, monitors, False, settings
    )
    # ((15 + 12 + 36) / 0.90) + 30 = 70 + 30 = 100W
    assert r_chg.power_source == PowerSourceState.LAPTOP_AC_CHARGING
    assert r_chg.wall_watts == pytest.approx(100.0)

    # 2. Plugged in & Full (0W charge rate)
    full_reading = HardwareReading(
        cpu_name="Intel Core i7-13700H",
        cpu_tdp_w=45.0,
        cpu_package_w=15.0,
        cpu_temp_c=45.0,
        has_cpu_power_sensor=True,
        gpu_state=GpuTelemetryState.NO_DISCRETE_GPU,
        gpu_name=None,
        gpu_watts=None,
        gpu_temp_c=None,
        gpu_power_limit_supported=False,
        battery=BatteryReading(True, True, 100.0, 0.0, 92.0, "WIN32_IOCTL"),
    )
    r_full = compute_power_breakdown(
        FormFactor.LAPTOP, full_reading, 10.0, monitors, False, settings
    )
    # ((15 + 12) / 0.90) + 30 = 30 + 30 = 60W
    assert r_full.power_source == PowerSourceState.LAPTOP_AC_FULL
    assert r_full.wall_watts == pytest.approx(60.0)

    # 3. Discharging on Battery (-22.5W signed rate)
    bat_reading = HardwareReading(
        cpu_name="Intel Core i7-13700H",
        cpu_tdp_w=45.0,
        cpu_package_w=15.0,
        cpu_temp_c=44.0,
        has_cpu_power_sensor=True,
        gpu_state=GpuTelemetryState.NO_DISCRETE_GPU,
        gpu_name=None,
        gpu_watts=None,
        gpu_temp_c=None,
        gpu_power_limit_supported=False,
        battery=BatteryReading(True, False, 80.0, -22.5, 92.0, "WIN32_IOCTL"),
    )
    r_bat_default = compute_power_breakdown(
        FormFactor.LAPTOP, bat_reading, 15.0, monitors, False, settings
    )
    # Default bills only external monitor on AC (30W), battery DC tracked separately (22.5W)
    assert r_bat_default.power_source == PowerSourceState.LAPTOP_BATTERY
    assert r_bat_default.battery_dc_watts == pytest.approx(22.5)
    assert r_bat_default.wall_watts == pytest.approx(30.0)

    # Optional recharge-adjusted estimate enabled
    settings.bill_unplugged_battery = True
    r_bat_est = compute_power_breakdown(
        FormFactor.LAPTOP, bat_reading, 15.0, monitors, False, settings
    )
    # (22.5 / 0.90) + 30 = 25 + 30 = 55W
    assert r_bat_est.wall_watts == pytest.approx(55.0)


def test_display_sleep_drops_external_monitors_to_standby():
    settings = CalibrationSettings(psu_efficiency_pct=100.0, cooling_vrm_overhead_w=0.0, shared_socket_w=0.0)
    reading = HardwareReading(
        cpu_name="CPU",
        cpu_tdp_w=65.0,
        cpu_package_w=20.0,
        cpu_temp_c=40.0,
        has_cpu_power_sensor=True,
        gpu_state=GpuTelemetryState.NO_DISCRETE_GPU,
        gpu_name=None,
        gpu_watts=None,
        gpu_temp_c=None,
        gpu_power_limit_supported=False,
        battery=BatteryReading(False, True, None, None, None),
    )
    monitors = [
        MonitorInfo("M1", "DEL", "27 2K", 27.0, 2560, 1440, 165, False, 35.0),
        MonitorInfo("M2", "DEL", "24 FHD", 24.0, 1920, 1080, 60, False, 21.0),
    ]
    res = compute_power_breakdown(
        FormFactor.DESKTOP, reading, 10.0, monitors, display_asleep=True, settings=settings
    )
    # 2 external monitors * 0.5W standby = 1.0W + 20W CPU = 21.0W
    assert res.monitor_watts == pytest.approx(1.0)
    assert res.wall_watts == pytest.approx(21.0)


# ---------------------------------------------------------------------------
# 2. Monotonic Sleep-Gap Rejection & IST Boundary Splitting
# ---------------------------------------------------------------------------


def test_telemetry_worker_discards_sleep_gap():
    worker = TelemetryWorker(CalibrationSettings(), reset_day=1)
    emitted: list[TelemetrySnapshot] = []
    worker.snapshot_ready.connect(emitted.append)

    mock_reading = HardwareReading(
        cpu_name="i9-14900K",
        cpu_tdp_w=125.0,
        cpu_package_w=100.0,
        cpu_temp_c=55.0,
        has_cpu_power_sensor=True,
        gpu_state=GpuTelemetryState.NO_DISCRETE_GPU,
        gpu_name=None,
        gpu_watts=None,
        gpu_temp_c=None,
        gpu_power_limit_supported=False,
        battery=BatteryReading(False, True, None, None, None),
    )

    with patch.object(worker._detector, "read_sensors", return_value=mock_reading), patch.object(
        worker._detector, "rescan_gpu_and_form_factor"
    ), patch("telemetry.detect_connected_monitors", return_value=[]):
        # First tick at t = 100.0
        worker._last_mono = 100.0
        worker._last_rescan_mono = 100.0
        worker._tick(102.0)
        assert len(emitted) == 1
        assert emitted[-1].delta_seconds == pytest.approx(2.0)
        assert emitted[-1].ac_kwh_delta > 0.0

        # Simulate 4-hour sleep gap (14400 seconds > MAX_VALID_DELTA_SECONDS)
        worker._tick(14502.0)
        assert len(emitted) == 2
        assert emitted[-1].delta_seconds == 0.0
        assert emitted[-1].ac_kwh_delta == 0.0
        assert emitted[-1].energy_buckets == []


def test_midnight_and_solar_boundary_proportional_splitting():
    power = PowerComputationResult(
        power_source=PowerSourceState.DESKTOP_AC,
        telemetry_mode=TelemetryMode.SENSOR_DERIVED,
        cpu_watts=100.0,
        gpu_watts_effective=0.0,
        monitor_watts=40.0,
        overhead_watts=40.0,
        internal_dc_watts=140.0,
        psu_headroom_pct=None,
        wall_watts=180.0,  # 180W = 0.05 Wh per second
        battery_dc_watts=0.0,
    )

    # Case A: Crosses midnight IST (23:59:56 IST to 00:00:04 IST = 8s total)
    start_ist = datetime(2026, 5, 10, 23, 59, 56, tzinfo=LOCAL_TZ)
    end_ist = datetime(2026, 5, 11, 0, 0, 4, tzinfo=LOCAL_TZ)
    buckets_mid = split_interval_energy(
        start_ist.astimezone(UTC_TZ), end_ist.astimezone(UTC_TZ), power, reset_day=1
    )
    assert len(buckets_mid) == 2
    assert buckets_mid[0].date_str == "2026-05-10"
    assert buckets_mid[0].duration_seconds == pytest.approx(4.0)
    assert buckets_mid[0].is_solar_hour is False
    assert buckets_mid[1].date_str == "2026-05-11"
    assert buckets_mid[1].duration_seconds == pytest.approx(4.0)
    assert buckets_mid[1].is_solar_hour is False
    assert (buckets_mid[0].ac_kwh + buckets_mid[1].ac_kwh) == pytest.approx(
        (180.0 * 8.0) / 3_600_000.0
    )

    # Case B: Crosses 09:00 IST ToD solar boundary (08:59:57 to 09:00:03 IST = 6s total)
    s_tod = datetime(2026, 5, 10, 8, 59, 57, tzinfo=LOCAL_TZ)
    e_tod = datetime(2026, 5, 10, 9, 0, 3, tzinfo=LOCAL_TZ)
    buckets_tod = split_interval_energy(
        s_tod.astimezone(UTC_TZ), e_tod.astimezone(UTC_TZ), power, reset_day=1
    )
    assert len(buckets_tod) == 2
    assert buckets_tod[0].is_solar_hour is False
    assert buckets_tod[0].ac_kwh_solar == 0.0
    assert buckets_tod[1].is_solar_hour is True
    assert buckets_tod[1].ac_kwh_solar == pytest.approx(buckets_tod[1].ac_kwh)


def test_billing_cycle_reset_day_clamping():
    # Reset day 31 in non-leap February 2026 (28 days)
    feb_27 = datetime(2026, 2, 27, 12, 0, tzinfo=LOCAL_TZ)
    feb_28 = datetime(2026, 2, 28, 12, 0, tzinfo=LOCAL_TZ)
    assert get_billing_cycle_id(feb_27, reset_day=31) == "2026-01"
    assert get_billing_cycle_id(feb_28, reset_day=31) == "2026-02"

    # Reset day 31 in leap February 2028 (29 days)
    feb_28_leap = datetime(2028, 2, 28, 12, 0, tzinfo=LOCAL_TZ)
    feb_29_leap = datetime(2028, 2, 29, 12, 0, tzinfo=LOCAL_TZ)
    assert get_billing_cycle_id(feb_28_leap, reset_day=31) == "2028-01"
    assert get_billing_cycle_id(feb_29_leap, reset_day=31) == "2028-02"

    # Reset day 31 in April 2026 (30 days)
    apr_29 = datetime(2026, 4, 29, 12, 0, tzinfo=LOCAL_TZ)
    apr_30 = datetime(2026, 4, 30, 12, 0, tzinfo=LOCAL_TZ)
    assert get_billing_cycle_id(apr_29, reset_day=31) == "2026-03"
    assert get_billing_cycle_id(apr_30, reset_day=31) == "2026-04"


# ---------------------------------------------------------------------------
# 3. Per-App Attribution with Idle Floor & Unattributed Residual
# ---------------------------------------------------------------------------


def test_per_app_attribution_reconciles_total_energy():
    tracker = ProcessPowerTracker()
    # Seed initial CPU times for two processes
    tracker._prev_cpu_times = {
        (101, 1.0): ("chrome.exe", 10.0),
        (202, 2.0): ("python.exe", 20.0),
    }

    class FakeCpuTimes:
        def __init__(self, u: float, s: float) -> None:
            self.user = u
            self.system = s

    class FakeProc:
        def __init__(self, pid: int, name: str, ctime: float, u: float, s: float) -> None:
            self.info = {
                "pid": pid,
                "name": name,
                "create_time": ctime,
                "cpu_times": FakeCpuTimes(u, s),
            }

    fake_procs = [
        FakeProc(101, "chrome.exe", 1.0, 11.0, 0.0),  # +1.0s CPU delta (25%)
        FakeProc(202, "python.exe", 2.0, 23.0, 0.0),  # +3.0s CPU delta (75%)
    ]

    with patch("psutil.process_iter", return_value=fake_procs), patch.object(
        tracker._gpu_pdh, "sample_pid_utilization", return_value={202: 80.0}
    ):
        # 10s interval, 52W CPU (12W idle floor -> 40W active), 50W GPU (10W idle floor -> 40W active)
        slices = tracker.sample_and_attribute(
            delta_seconds=10.0,
            cpu_watts=52.0,
            gpu_watts=50.0,
            cpu_idle_floor_w=12.0,
            gpu_idle_floor_w=10.0,
            has_active_discrete_gpu=True,
        )

    by_name = {s.app_name: s for s in slices}
    assert SYSTEM_IDLE_LABEL in by_name
    assert by_name[SYSTEM_IDLE_LABEL].cpu_watts == pytest.approx(12.0)
    assert by_name[SYSTEM_IDLE_LABEL].gpu_watts == pytest.approx(10.0)
    assert by_name["Google Chrome"].cpu_watts == pytest.approx(10.0)  # 25% of 40W
    assert by_name["Python"].cpu_watts == pytest.approx(30.0)         # 75% of 40W
    assert by_name["Python"].gpu_watts == pytest.approx(40.0)         # 100% of active 40W

    # Total allocated kWh must equal exact interval (CPU + GPU) kWh
    total_allocated_kwh = sum(s.total_kwh for s in slices)
    expected_kwh = ((52.0 + 50.0) * 10.0) / 3_600_000.0
    assert total_allocated_kwh == pytest.approx(expected_kwh)


# ---------------------------------------------------------------------------
# 4. MERC FY 2026-27 MSEDCL LT-I(B) Tariff Engine & Reconciliation
# ---------------------------------------------------------------------------


def test_msedcl_fy2026_27_three_phase_municipal_tod_and_duty():
    profile = TariffProfile(
        phase_type="THREE_PHASE",
        include_fixed_charge=True,
        include_municipal_supplement=True,
        tod_solar_rebate_enabled=True,
        tod_solar_rebate_per_kwh=0.85,
    )

    # 150 kWh total, 50 kWh in 09:00-17:00 solar window:
    # Energy: 100 * 3.96 + 50 * 10.80 = 396 + 540 = 936.00
    # Wheeling: 150 * 1.60 = 240.00
    # Fixed (3-phase): 435.00 + Municipal: 10.00
    # ToD Rebate: 50 * 0.85 = 42.50
    # Duty Base: 435 + 10 + (936 + 240 - 42.50) = 1578.50
    # Duty (16%): 252.56 -> Total = 1831.06
    breakdown = calculate_meter_bill(
        total_kwh=150.0,
        solar_kwh=50.0,
        profile=profile,
        include_fixed=True,
        prorate_fixed_days=1.0,
    )

    assert breakdown.energy_charge_inr == pytest.approx(936.00)
    assert breakdown.wheeling_charge_inr == pytest.approx(240.00)
    assert breakdown.fixed_charge_inr == pytest.approx(435.00)
    assert breakdown.municipal_charge_inr == pytest.approx(10.00)
    assert breakdown.tod_rebate_inr == pytest.approx(42.50)
    assert breakdown.duty_base_inr == pytest.approx(1578.50)
    assert breakdown.electricity_duty_inr == pytest.approx(252.56)
    assert breakdown.total_bill_inr == pytest.approx(1831.06)


def test_household_baseline_marginal_cost_and_reconciliation():
    # Household already uses 280 kWh/mo; PC adds 40 kWh/mo (pushing 20 kWh into 301-500 slab)
    profile = TariffProfile(
        phase_type="SINGLE_PHASE",
        include_fixed_charge=True,
        household_baseline_kwh=280.0,
    )
    res = calculate_maharashtra_bill(
        pc_kwh=40.0,
        pc_solar_kwh=0.0,
        profile=profile,
        current_wall_watts=100.0,
    )
    assert res.marginal_total_inr > res.standalone_total_inr - 150.80  # Higher slab rate
    assert res.live_burn_rate_per_hour_inr > 0.0

    rec = reconcile_with_printed_bill(
        total_billed_units_kwh=320.0,
        total_bill_amount_inr=3650.0,
        profile=profile,
        pc_measured_kwh=40.0,
    )
    assert rec.implied_household_baseline_kwh == pytest.approx(280.0)
    assert "Implied non-PC household baseline is 280.0 kWh" in rec.explanation


# ---------------------------------------------------------------------------
# 5. SQLite WAL Database, Session Stopwatch, CSV Export & PowerMode Backup
# ---------------------------------------------------------------------------


def test_database_persistence_stopwatch_and_csv_export(tmp_path: Path):
    db_file = tmp_path / "test_power.db"
    db = PowerDatabase(db_file)

    sw0 = db.get_stopwatch_state()
    assert sw0.is_running is False
    db.start_stopwatch()

    t_utc = datetime(2026, 5, 10, 5, 0, 0, tzinfo=UTC_TZ)  # 10:30 IST (solar hour)
    power = PowerComputationResult(
        power_source=PowerSourceState.DESKTOP_AC,
        telemetry_mode=TelemetryMode.SENSOR_DERIVED,
        cpu_watts=60.0,
        gpu_watts_effective=0.0,
        monitor_watts=35.0,
        overhead_watts=25.0,
        internal_dc_watts=78.0,
        psu_headroom_pct=None,
        wall_watts=120.0,
        battery_dc_watts=0.0,
    )
    buckets = split_interval_energy(t_utc, t_utc + timedelta(seconds=10), power, reset_day=1)
    snap = TelemetrySnapshot(
        timestamp_utc=t_utc + timedelta(seconds=10),
        timestamp_ist=(t_utc + timedelta(seconds=10)).astimezone(LOCAL_TZ),
        delta_seconds=10.0,
        form_factor=FormFactor.DESKTOP,
        power_source=PowerSourceState.DESKTOP_AC,
        telemetry_mode=TelemetryMode.SENSOR_DERIVED,
        pawnio_missing=False,
        cpu_name="Intel Core i9-14900K",
        cpu_watts=60.0,
        cpu_temp_c=52.0,
        cpu_load_pct=20.0,
        gpu_state=GpuTelemetryState.NO_DISCRETE_GPU,
        gpu_name=None,
        gpu_watts=None,
        gpu_temp_c=None,
        gpu_power_limit_supported=False,
        battery_present=False,
        battery_pct=None,
        battery_health_pct=None,
        battery_rate_w=None,
        external_monitors=[],
        display_asleep=False,
        monitor_watts=35.0,
        overhead_watts=25.0,
        internal_dc_watts=78.0,
        psu_headroom_pct=None,
        wall_watts=120.0,
        battery_dc_watts=0.0,
        ac_kwh_delta=buckets[0].ac_kwh,
        ac_kwh_solar_delta=buckets[0].ac_kwh_solar,
        battery_dc_kwh_delta=0.0,
        energy_buckets=buckets,
        per_app_allocations=[],
    )

    db.record_snapshot(snap)
    db.flush()

    daily = db.get_daily_summary("2026-05-10")
    expected_kwh = (120.0 * 10.0) / 3_600_000.0
    assert daily["ac_kwh_total"] == pytest.approx(expected_kwh)
    assert daily["ac_kwh_solar"] == pytest.approx(expected_kwh)

    sw1 = db.get_stopwatch_state()
    assert sw1.is_running is True
    assert sw1.elapsed_seconds == pytest.approx(10.0)
    assert sw1.ac_kwh == pytest.approx(expected_kwh)
    assert sw1.peak_w == pytest.approx(120.0)

    csv_path = tmp_path / "export.csv"
    exported_count = db.export_daily_csv(csv_path, TariffProfile())
    assert exported_count == 1
    with csv_path.open("r", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    assert len(rows) == 2
    assert rows[1][0] == "2026-05-10"

    db.close()


def test_power_mode_controller_dirty_backup_recovery(tmp_path: Path):
    db = PowerDatabase(tmp_path / "recovery.db")
    db.set_setting(
        BACKUP_SETTINGS_KEY,
        {"bc5038f7-23e0-4960-96da-33abaf5935ec": [100, 100]},
    )

    ctrl = PowerModeController(db)
    with patch.object(ctrl, "_apply_snapshot_dict", return_value=True) as mock_restore, patch.object(
        ctrl, "_capture_current_cpu_snapshot", return_value={}
    ):
        ctrl.initialize_and_recover()
        mock_restore.assert_called_once()
        assert db.get_setting(BACKUP_SETTINGS_KEY) is None

    db.close()