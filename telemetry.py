"""
telemetry.py
Background telemetry worker, exact Desktop & Laptop power math,
UTC-to-IST proportional energy splitting across midnight, ToD solar windows
(09:00-17:00 IST), and monthly billing cycle reset days (1-31 clamped).
"""

from __future__ import annotations

import calendar
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

import psutil
from PySide6.QtCore import QObject, QThread, Signal

from config import (
    CalibrationSettings,
    FormFactor,
    GpuTelemetryState,
    LOCAL_TZ,
    MAX_VALID_DELTA_SECONDS,
    MONITOR_STANDBY_WATTS,
    PowerSourceState,
    SAMPLING_INTERVAL_SECONDS,
    SOLAR_END_HOUR,
    SOLAR_START_HOUR,
    TelemetryMode,
    UTC_TZ,
)
from hardware_detector import (
    HardwareDetector,
    HardwareReading,
    MonitorInfo,
    detect_connected_monitors,
)
from process_tracker import AppEnergySlice, ProcessPowerTracker

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EnergyBucket:
    """Proportional energy slice for a contiguous sub-interval within a single IST day/solar state."""

    date_str: str          # YYYY-MM-DD in Asia/Kolkata
    billing_cycle_id: str  # YYYY-MM identifying the billing cycle start month in IST
    is_solar_hour: bool    # True when inside [09:00, 17:00) IST
    duration_seconds: float
    ac_kwh: float
    ac_kwh_solar: float
    battery_dc_kwh: float
    cpu_kwh: float
    gpu_kwh: float
    monitor_kwh: float
    overhead_kwh: float


@dataclass(frozen=True)
class PowerComputationResult:
    power_source: PowerSourceState
    telemetry_mode: TelemetryMode
    cpu_watts: float
    gpu_watts_effective: float
    monitor_watts: float
    overhead_watts: float
    internal_dc_watts: float
    psu_headroom_pct: Optional[float]
    wall_watts: float
    battery_dc_watts: float


@dataclass(frozen=True)
class TelemetrySnapshot:
    timestamp_utc: datetime
    timestamp_ist: datetime
    delta_seconds: float
    form_factor: FormFactor
    power_source: PowerSourceState
    telemetry_mode: TelemetryMode
    pawnio_missing: bool
    cpu_name: str
    cpu_watts: float
    cpu_temp_c: Optional[float]
    cpu_load_pct: float
    gpu_state: GpuTelemetryState
    gpu_name: Optional[str]
    gpu_watts: Optional[float]
    gpu_temp_c: Optional[float]
    gpu_power_limit_supported: bool
    battery_present: bool
    battery_pct: Optional[float]
    battery_health_pct: Optional[float]
    battery_rate_w: Optional[float]
    external_monitors: List[MonitorInfo]
    display_asleep: bool
    monitor_watts: float
    overhead_watts: float
    internal_dc_watts: float
    psu_headroom_pct: Optional[float]
    wall_watts: float
    battery_dc_watts: float
    ac_kwh_delta: float
    ac_kwh_solar_delta: float
    battery_dc_kwh_delta: float
    energy_buckets: List[EnergyBucket] = field(default_factory=list)
    per_app_allocations: List[AppEnergySlice] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Pure Deterministic Power & Calendar Splitting Functions
# ---------------------------------------------------------------------------


def compute_power_breakdown(
    form_factor: FormFactor,
    reading: HardwareReading,
    cpu_load_pct: float,
    external_monitors: List[MonitorInfo],
    display_asleep: bool,
    settings: CalibrationSettings,
) -> PowerComputationResult:
    """
    Compute exact AC wall watts, internal DC load, PSU headroom %, and battery DC draw.
    Strictly avoids double-counting CPU/GPU power during battery discharge and never
    includes wall inefficiency or external monitors in DC PSU headroom.
    """
    # 1. CPU Watts (Sensor-derived RAPL Package vs. TDP Load Estimate)
    if reading.has_cpu_power_sensor and reading.cpu_package_w is not None:
        cpu_w = max(0.0, reading.cpu_package_w)
        telemetry_mode = TelemetryMode.SENSOR_DERIVED
    else:
        clamped_load = max(0.0, min(100.0, cpu_load_pct)) / 100.0
        # Idle floor ~12% TDP scaling up to full TDP at 100% load
        cpu_w = round(reading.cpu_tdp_w * (0.12 + 0.88 * clamped_load), 2)
        telemetry_mode = TelemetryMode.TDP_ESTIMATED

    # 2. Effective Discrete GPU DC Watts (0.0 when absent or telemetry unavailable)
    gpu_dc_w = (
        max(0.0, reading.gpu_watts)
        if (
            reading.gpu_state == GpuTelemetryState.GPU_DETECTED_ACTIVE
            and reading.gpu_watts is not None
        )
        else 0.0
    )

    # 3. External Monitors Watts (internal laptop screens have estimated_watts == 0.0)
    ext_only = [m for m in external_monitors if not m.is_internal]
    if not ext_only:
        monitor_w = 0.0
    elif display_asleep:
        monitor_w = round(len(ext_only) * MONITOR_STANDBY_WATTS, 2)
    else:
        monitor_w = round(sum(max(0.0, m.estimated_watts) for m in ext_only), 2)

    # 4. Form-Factor Specific Power Equations
    if form_factor == FormFactor.DESKTOP or not reading.battery.present:
        eff = settings.psu_efficiency_pct / 100.0
        internal_dc_w = cpu_w + gpu_dc_w + settings.cooling_vrm_overhead_w
        psu_ac_input_w = internal_dc_w / eff
        conversion_loss_w = psu_ac_input_w - internal_dc_w
        overhead_w = (
            settings.cooling_vrm_overhead_w + conversion_loss_w + settings.shared_socket_w
        )
        wall_w = psu_ac_input_w + monitor_w + settings.shared_socket_w

        psu_headroom_pct: Optional[float] = None
        if settings.rated_psu_capacity_w and settings.rated_psu_capacity_w > 0:
            psu_headroom_pct = round(
                (internal_dc_w / settings.rated_psu_capacity_w) * 100.0, 1
            )

        return PowerComputationResult(
            power_source=PowerSourceState.DESKTOP_AC,
            telemetry_mode=telemetry_mode,
            cpu_watts=round(cpu_w, 2),
            gpu_watts_effective=round(gpu_dc_w, 2),
            monitor_watts=round(monitor_w, 2),
            overhead_watts=round(overhead_w, 2),
            internal_dc_watts=round(internal_dc_w, 2),
            psu_headroom_pct=psu_headroom_pct,
            wall_watts=round(wall_w, 2),
            battery_dc_watts=0.0,
        )

    # Laptop Mode
    bat = reading.battery
    adapter_eff = settings.adapter_efficiency_pct / 100.0
    internal_dc_w = cpu_w + gpu_dc_w + settings.laptop_system_display_baseline_w

    if bat.ac_online:
        charge_w = (
            bat.signed_rate_w
            if (bat.signed_rate_w is not None and bat.signed_rate_w > 0.0)
            else 0.0
        )
        p_source = (
            PowerSourceState.LAPTOP_AC_CHARGING
            if charge_w > 0.0
            else PowerSourceState.LAPTOP_AC_FULL
        )
        total_dc_from_adapter_w = internal_dc_w + charge_w
        adapter_ac_w = total_dc_from_adapter_w / adapter_eff
        conversion_loss_w = adapter_ac_w - total_dc_from_adapter_w
        overhead_w = (
            settings.laptop_system_display_baseline_w + charge_w + conversion_loss_w
        )
        wall_w = adapter_ac_w + monitor_w

        return PowerComputationResult(
            power_source=p_source,
            telemetry_mode=telemetry_mode,
            cpu_watts=round(cpu_w, 2),
            gpu_watts_effective=round(gpu_dc_w, 2),
            monitor_watts=round(monitor_w, 2),
            overhead_watts=round(overhead_w, 2),
            internal_dc_watts=round(internal_dc_w, 2),
            psu_headroom_pct=None,
            wall_watts=round(wall_w, 2),
            battery_dc_watts=0.0,
        )

    # Laptop Discharging on Battery
    if bat.signed_rate_w is not None and bat.signed_rate_w < 0.0:
        # Signed negative rate already represents total laptop DC consumption
        bat_dc_w = abs(bat.signed_rate_w)
    else:
        # Fallback if battery discharge rate sensor is temporarily unavailable
        bat_dc_w = internal_dc_w

    if settings.bill_unplugged_battery:
        recharge_equiv_ac_w = bat_dc_w / adapter_eff
        wall_w = recharge_equiv_ac_w + monitor_w
        overhead_w = max(0.0, recharge_equiv_ac_w - bat_dc_w)
    else:
        # Default: bill only external monitors plugged into AC wall power
        wall_w = monitor_w
        overhead_w = 0.0

    return PowerComputationResult(
        power_source=PowerSourceState.LAPTOP_BATTERY,
        telemetry_mode=telemetry_mode,
        cpu_watts=round(cpu_w, 2),
        gpu_watts_effective=round(gpu_dc_w, 2),
        monitor_watts=round(monitor_w, 2),
        overhead_watts=round(overhead_w, 2),
        internal_dc_watts=round(bat_dc_w, 2),
        psu_headroom_pct=None,
        wall_watts=round(wall_w, 2),
        battery_dc_watts=round(bat_dc_w, 2),
    )


def get_billing_cycle_id(dt_ist: datetime, reset_day: int) -> str:
    """
    Determine billing cycle identifier (YYYY-MM of cycle start) for an IST timestamp,
    clamping reset_day (1..31) to the actual number of calendar days in each month.
    """
    clamped_reset = max(1, min(31, int(reset_day)))
    days_in_curr = calendar.monthrange(dt_ist.year, dt_ist.month)[1]
    effective_curr_reset = min(clamped_reset, days_in_curr)

    if dt_ist.day >= effective_curr_reset:
        return f"{dt_ist.year:04d}-{dt_ist.month:02d}"

    # Belongs to previous month's billing cycle
    if dt_ist.month == 1:
        return f"{dt_ist.year - 1:04d}-12"
    return f"{dt_ist.year:04d}-{dt_ist.month - 1:02d}"


def split_interval_energy(
    start_utc: datetime,
    end_utc: datetime,
    power: PowerComputationResult,
    reset_day: int = 1,
) -> List[EnergyBucket]:
    """
    Split an interval [start_utc, end_utc] into exact proportional EnergyBuckets
    whenever it crosses midnight (00:00 IST) or ToD solar boundaries (09:00 / 17:00 IST).
    """
    if end_utc <= start_utc:
        return []

    total_seconds = (end_utc - start_utc).total_seconds()
    start_ist = start_utc.astimezone(LOCAL_TZ)
    end_ist = end_utc.astimezone(LOCAL_TZ)

    # Collect all boundary timestamps in IST strictly inside (start_ist, end_ist)
    boundaries: List[datetime] = [start_ist]
    cursor_day = start_ist.replace(hour=0, minute=0, second=0, microsecond=0)
    end_day = end_ist.replace(hour=0, minute=0, second=0, microsecond=0)

    while cursor_day <= end_day + timedelta(days=1):
        for hour in (0, SOLAR_START_HOUR, SOLAR_END_HOUR):
            candidate = cursor_day.replace(hour=hour, minute=0, second=0, microsecond=0)
            if start_ist < candidate < end_ist:
                boundaries.append(candidate)
        cursor_day += timedelta(days=1)

    boundaries = sorted(set(boundaries))
    boundaries.append(end_ist)

    buckets: List[EnergyBucket] = []
    for i in range(len(boundaries) - 1):
        seg_start = boundaries[i]
        seg_end = boundaries[i + 1]
        seg_sec = (seg_end - seg_start).total_seconds()
        if seg_sec <= 0.0:
            continue

        is_solar = SOLAR_START_HOUR <= seg_start.hour < SOLAR_END_HOUR
        ac_kwh = (power.wall_watts * seg_sec) / 3_600_000.0
        bat_dc_kwh = (power.battery_dc_watts * seg_sec) / 3_600_000.0
        cpu_kwh = (power.cpu_watts * seg_sec) / 3_600_000.0
        gpu_kwh = (power.gpu_watts_effective * seg_sec) / 3_600_000.0
        mon_kwh = (power.monitor_watts * seg_sec) / 3_600_000.0
        ovh_kwh = (power.overhead_watts * seg_sec) / 3_600_000.0

        buckets.append(
            EnergyBucket(
                date_str=seg_start.strftime("%Y-%m-%d"),
                billing_cycle_id=get_billing_cycle_id(seg_start, reset_day),
                is_solar_hour=is_solar,
                duration_seconds=seg_sec,
                ac_kwh=ac_kwh,
                ac_kwh_solar=ac_kwh if is_solar else 0.0,
                battery_dc_kwh=bat_dc_kwh,
                cpu_kwh=cpu_kwh,
                gpu_kwh=gpu_kwh,
                monitor_kwh=mon_kwh,
                overhead_kwh=ovh_kwh,
            )
        )

    return buckets


# ---------------------------------------------------------------------------
# Background Telemetry QThread Worker
# ---------------------------------------------------------------------------


class TelemetryWorker(QObject):
    """
    Runs inside a dedicated QThread. Polls sensors every 2.0s using monotonic time,
    rejects sleep/hibernation gaps > 15s, attributes per-app CPU/GPU energy, and
    emits immutable TelemetrySnapshots to the UI and SQLite persistence layer.
    """

    snapshot_ready = Signal(object)  # Emits TelemetrySnapshot

    def __init__(self, initial_settings: CalibrationSettings, reset_day: int = 1) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._settings = initial_settings
        self._reset_day = reset_day
        self._running = False
        self._display_asleep = False
        self._rescan_monitors_flag = False
        self._last_mono: Optional[float] = None
        self._last_rescan_mono: float = 0.0

        self._detector = HardwareDetector()
        self._process_tracker = ProcessPowerTracker()
        self._monitors: List[MonitorInfo] = []

    @property
    def hardware_detector(self) -> HardwareDetector:
        return self._detector

    def update_settings(self, settings: CalibrationSettings, reset_day: int) -> None:
        with self._lock:
            self._settings = settings
            self._reset_day = reset_day
            self._rescan_monitors_flag = True

    def set_display_asleep(self, asleep: bool) -> None:
        with self._lock:
            self._display_asleep = bool(asleep)

    def request_monitor_rescan(self) -> None:
        with self._lock:
            self._rescan_monitors_flag = True

    def handle_system_suspend(self) -> None:
        """Reset monotonic anchor immediately when OS signals suspend/hibernation."""
        with self._lock:
            self._last_mono = None

    def handle_system_resume(self) -> None:
        """Re-anchor clock on resume so sleep duration is never billed."""
        with self._lock:
            self._last_mono = time.monotonic()
            self._rescan_monitors_flag = True

    def start_loop(self) -> None:
        """Entry point connected to QThread.started."""
        self._running = True
        self._detector.initialize()
        psutil.cpu_percent(interval=None)  # Prime psutil CPU delta counter

        with self._lock:
            current_settings = self._settings

        self._monitors = detect_connected_monitors(
            self._detector.form_factor, current_settings.monitor_watt_overrides
        )
        self._last_mono = time.monotonic()
        self._last_rescan_mono = self._last_mono

        while self._running:
            loop_start = time.monotonic()
            try:
                self._tick(loop_start)
            except Exception as exc:
                logger.exception("TelemetryWorker tick failed: %s", exc)

            elapsed_work = time.monotonic() - loop_start
            sleep_for = max(0.05, SAMPLING_INTERVAL_SECONDS - elapsed_work)
            # Sleep in short increments so stop() returns promptly
            deadline = time.monotonic() + sleep_for
            while self._running and time.monotonic() < deadline:
                time.sleep(min(0.1, max(0.01, deadline - time.monotonic())))

        self._detector.close()

    def stop(self) -> None:
        self._running = False

    def _tick(self, now_mono: float) -> None:
        with self._lock:
            settings = self._settings
            reset_day = self._reset_day
            display_asleep = self._display_asleep
            last_mono = self._last_mono
            force_rescan = self._rescan_monitors_flag
            self._rescan_monitors_flag = False
            self._last_mono = now_mono

        # Periodic 30s or hot-plug monitor & GPU re-detection
        if force_rescan or (now_mono - self._last_rescan_mono) >= 30.0:
            self._detector.rescan_gpu_and_form_factor()
            self._monitors = detect_connected_monitors(
                self._detector.form_factor, settings.monitor_watt_overrides
            )
            self._last_rescan_mono = now_mono

        # Monotonic gap check (discards sleep / hibernation / fast-startup gaps > 15s)
        if last_mono is None:
            delta_seconds = 0.0
        else:
            raw_delta = now_mono - last_mono
            if raw_delta <= 0.0 or raw_delta > MAX_VALID_DELTA_SECONDS:
                logger.info(
                    "Discarded non-contiguous sampling gap of %.2fs (sleep/freeze protection)",
                    raw_delta,
                )
                delta_seconds = 0.0
            else:
                delta_seconds = raw_delta

        now_utc = datetime.now(UTC_TZ)
        now_ist = now_utc.astimezone(LOCAL_TZ)
        start_utc = now_utc - timedelta(seconds=delta_seconds)

        cpu_load_pct = float(psutil.cpu_percent(interval=None))
        hw_reading = self._detector.read_sensors()

        power = compute_power_breakdown(
            form_factor=self._detector.form_factor,
            reading=hw_reading,
            cpu_load_pct=cpu_load_pct,
            external_monitors=self._monitors,
            display_asleep=display_asleep,
            settings=settings,
        )

        buckets = split_interval_energy(
            start_utc=start_utc,
            end_utc=now_utc,
            power=power,
            reset_day=reset_day,
        )

        ac_kwh_delta = sum(b.ac_kwh for b in buckets)
        ac_kwh_solar_delta = sum(b.ac_kwh_solar for b in buckets)
        battery_dc_kwh_delta = sum(b.battery_dc_kwh for b in buckets)

        # Honest Per-App CPU + GPU Attribution with Idle Floor Separation
        cpu_idle_floor = (
            settings.desktop_cpu_idle_floor_w
            if self._detector.form_factor == FormFactor.DESKTOP
            else settings.laptop_cpu_idle_floor_w
        )
        gpu_active = hw_reading.gpu_state == GpuTelemetryState.GPU_DETECTED_ACTIVE
        gpu_idle_floor = settings.discrete_gpu_idle_floor_w if gpu_active else 0.0

        app_slices = self._process_tracker.sample_and_attribute(
            delta_seconds=delta_seconds,
            cpu_watts=power.cpu_watts,
            gpu_watts=power.gpu_watts_effective,
            cpu_idle_floor_w=cpu_idle_floor,
            gpu_idle_floor_w=gpu_idle_floor,
            has_active_discrete_gpu=gpu_active,
        )

        snapshot = TelemetrySnapshot(
            timestamp_utc=now_utc,
            timestamp_ist=now_ist,
            delta_seconds=delta_seconds,
            form_factor=self._detector.form_factor,
            power_source=power.power_source,
            telemetry_mode=power.telemetry_mode,
            pawnio_missing=(not hw_reading.has_cpu_power_sensor),
            cpu_name=hw_reading.cpu_name,
            cpu_watts=power.cpu_watts,
            cpu_temp_c=hw_reading.cpu_temp_c,
            cpu_load_pct=round(cpu_load_pct, 1),
            gpu_state=hw_reading.gpu_state,
            gpu_name=hw_reading.gpu_name,
            gpu_watts=hw_reading.gpu_watts,
            gpu_temp_c=hw_reading.gpu_temp_c,
            gpu_power_limit_supported=hw_reading.gpu_power_limit_supported,
            battery_present=hw_reading.battery.present,
            battery_pct=hw_reading.battery.charge_pct,
            battery_health_pct=hw_reading.battery.health_pct,
            battery_rate_w=hw_reading.battery.signed_rate_w,
            external_monitors=list(self._monitors),
            display_asleep=display_asleep,
            monitor_watts=power.monitor_watts,
            overhead_watts=power.overhead_watts,
            internal_dc_watts=power.internal_dc_watts,
            psu_headroom_pct=power.psu_headroom_pct,
            wall_watts=power.wall_watts,
            battery_dc_watts=power.battery_dc_watts,
            ac_kwh_delta=ac_kwh_delta,
            ac_kwh_solar_delta=ac_kwh_solar_delta,
            battery_dc_kwh_delta=battery_dc_kwh_delta,
            energy_buckets=buckets,
            per_app_allocations=app_slices,
        )

        self.snapshot_ready.emit(snapshot)