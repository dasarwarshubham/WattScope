"""
config.py
Application constants, path resolution, hardware calibration defaults,
and MERC FY 2026-27 MSEDCL LT-I(B) residential tariff defaults.
"""

from __future__ import annotations

import os
import sys
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo
from datetime import timezone

APP_NAME = "PC Power Tracker"
APP_DIR_NAME = "PCPowerTracker"
APP_VERSION = "1.0.0"
MUTEX_NAME = "Global\\PCPowerTracker_SingleInstance_Mutex_v1"
TASK_SCHEDULER_NAME = "PCPowerTracker_ElevatedStartup"

# Timezones
LOCAL_TZ_NAME = "Asia/Kolkata"
LOCAL_TZ = ZoneInfo(LOCAL_TZ_NAME)
UTC_TZ = timezone.utc

# Sampling & Retention Constants
SAMPLING_INTERVAL_SECONDS = 2.0
MAX_VALID_DELTA_SECONDS = 15.0  # Discard gaps > 15s (sleep / hibernation / fast-startup)
HARDWARE_RESCAN_INTERVAL_SECONDS = 30.0
DB_FLUSH_INTERVAL_SECONDS = 10.0
RAW_MINUTE_RETENTION_DAYS = 90

# Maharashtra Time-of-Day (ToD) Solar Window (09:00 to 17:00 IST)
SOLAR_START_HOUR = 9
SOLAR_END_HOUR = 17

# Win32 Display & Power Notification Constants
GUID_SESSION_DISPLAY_STATUS = "{2B84C20E-AD23-4ddf-93DB-05FFBD7EFCA5}"
D3DKMDT_VOT_INTERNAL_UNSIGNED = 0x80000000
D3DKMDT_VOT_INTERNAL_SIGNED = -2147483648
MONITOR_STANDBY_WATTS = 0.5


class FormFactor(str, Enum):
    DESKTOP = "DESKTOP"
    LAPTOP = "LAPTOP"


class TelemetryMode(str, Enum):
    SENSOR_DERIVED = "SENSOR_DERIVED"
    TDP_ESTIMATED = "TDP_ESTIMATED"


class GpuTelemetryState(str, Enum):
    NO_DISCRETE_GPU = "NO_DISCRETE_GPU"
    GPU_DETECTED_NO_TELEMETRY = "GPU_DETECTED_NO_TELEMETRY"
    GPU_DETECTED_ACTIVE = "GPU_DETECTED_ACTIVE"


class PowerSourceState(str, Enum):
    DESKTOP_AC = "DESKTOP_AC"
    LAPTOP_AC_CHARGING = "LAPTOP_AC_CHARGING"
    LAPTOP_AC_FULL = "LAPTOP_AC_FULL"
    LAPTOP_BATTERY = "LAPTOP_BATTERY"


def get_bundle_dir() -> Path:
    """Resolve runtime directory for both source execution and PyInstaller bundles."""
    if hasattr(sys, "_MEIPASS"):
        return Path(getattr(sys, "_MEIPASS"))
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def get_app_data_dir() -> Path:
    """Return %APPDATA%\\PCPowerTracker, creating it if needed."""
    base = os.environ.get("APPDATA")
    if base:
        root = Path(base) / APP_DIR_NAME
    else:
        root = Path.home() / f".{APP_DIR_NAME.lower()}"
    root.mkdir(parents=True, exist_ok=True)
    return root


def get_db_path() -> Path:
    return get_app_data_dir() / "power_usage.db"


def get_backup_dir() -> Path:
    backup_dir = get_app_data_dir() / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    return backup_dir


@dataclass
class TariffSlab:
    min_kwh: float
    max_kwh: Optional[float]  # None indicates open-ended top slab
    energy_rate_inr: float    # Pure energy charge (excludes wheeling)
    fac_rate_inr: float = 0.0 # Fuel Adjustment Charge per slab


@dataclass
class TariffProfile:
    effective_date: str = "2026-04-01"
    provider_name: str = "MSEDCL (Mahavitaran)"
    category_name: str = "LT-I(B) Residential (< 20 kW)"
    # MERC Case No. 75 of 2025 (Order dated March 25, 2026, effective April 1, 2026)
    slabs: List[TariffSlab] = field(
        default_factory=lambda: [
            TariffSlab(0.0, 100.0, 3.96, 0.0),
            TariffSlab(100.0, 300.0, 10.80, 0.0),
            TariffSlab(300.0, 500.0, 15.03, 0.0),
            TariffSlab(500.0, None, 17.53, 0.0),
        ]
    )
    wheeling_charge_per_kwh: float = 1.60
    phase_type: str = "SINGLE_PHASE"  # "SINGLE_PHASE" or "THREE_PHASE"
    fixed_charge_single_phase_inr: float = 130.0
    fixed_charge_three_phase_inr: float = 435.0
    include_fixed_charge: bool = True
    municipal_corp_supplement_inr: float = 10.0
    include_municipal_supplement: bool = False
    electricity_duty_pct: float = 16.0
    tod_solar_rebate_enabled: bool = False  # OFF by default for standard non-ToD meters
    tod_solar_rebate_per_kwh: float = 0.85  # ₹0.85/kWh rebate (09:00–17:00 IST)
    household_baseline_kwh: float = 0.0
    billing_reset_day: int = 1  # 1..31 (clamped to month length for shorter months)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TariffProfile":
        raw_slabs = data.get("slabs", [])
        slabs = [
            TariffSlab(
                min_kwh=float(s["min_kwh"]),
                max_kwh=float(s["max_kwh"]) if s.get("max_kwh") is not None else None,
                energy_rate_inr=float(s["energy_rate_inr"]),
                fac_rate_inr=float(s.get("fac_rate_inr", 0.0)),
            )
            for s in raw_slabs
        ]
        default = cls()
        return cls(
            effective_date=str(data.get("effective_date", default.effective_date)),
            provider_name=str(data.get("provider_name", default.provider_name)),
            category_name=str(data.get("category_name", default.category_name)),
            slabs=slabs if slabs else default.slabs,
            wheeling_charge_per_kwh=float(
                data.get("wheeling_charge_per_kwh", default.wheeling_charge_per_kwh)
            ),
            phase_type=str(data.get("phase_type", default.phase_type)),
            fixed_charge_single_phase_inr=float(
                data.get(
                    "fixed_charge_single_phase_inr",
                    default.fixed_charge_single_phase_inr,
                )
            ),
            fixed_charge_three_phase_inr=float(
                data.get(
                    "fixed_charge_three_phase_inr",
                    default.fixed_charge_three_phase_inr,
                )
            ),
            include_fixed_charge=bool(
                data.get("include_fixed_charge", default.include_fixed_charge)
            ),
            municipal_corp_supplement_inr=float(
                data.get(
                    "municipal_corp_supplement_inr",
                    default.municipal_corp_supplement_inr,
                )
            ),
            include_municipal_supplement=bool(
                data.get(
                    "include_municipal_supplement",
                    default.include_municipal_supplement,
                )
            ),
            electricity_duty_pct=float(
                data.get("electricity_duty_pct", default.electricity_duty_pct)
            ),
            tod_solar_rebate_enabled=bool(
                data.get("tod_solar_rebate_enabled", default.tod_solar_rebate_enabled)
            ),
            tod_solar_rebate_per_kwh=float(
                data.get("tod_solar_rebate_per_kwh", default.tod_solar_rebate_per_kwh)
            ),
            household_baseline_kwh=float(
                data.get("household_baseline_kwh", default.household_baseline_kwh)
            ),
            billing_reset_day=max(
                1, min(31, int(data.get("billing_reset_day", default.billing_reset_day)))
            ),
        )


@dataclass
class CalibrationSettings:
    # Desktop calibration
    psu_efficiency_pct: float = 90.0
    cooling_vrm_overhead_w: float = 18.0
    shared_socket_w: float = 15.0  # UPS idle draw, Wi-Fi router, speakers
    rated_psu_capacity_w: Optional[float] = None  # Unconfigured by default
    desktop_cpu_idle_floor_w: float = 12.0
    discrete_gpu_idle_floor_w: float = 10.0

    # Laptop calibration
    adapter_efficiency_pct: float = 90.0
    laptop_system_display_baseline_w: float = 12.0
    bill_unplugged_battery: bool = False
    laptop_cpu_idle_floor_w: float = 3.0

    # Monitor user wattage overrides keyed by monitor_id
    monitor_watt_overrides: Dict[str, float] = field(default_factory=dict)

    # UI & Taskbar Tier Thresholds
    desktop_green_max_w: float = 90.0
    desktop_amber_max_w: float = 180.0
    laptop_green_max_w: float = 35.0
    laptop_amber_max_w: float = 75.0
    show_floating_pill: bool = False

    # Alerts
    runaway_threshold_desktop_w: float = 150.0
    runaway_threshold_laptop_w: float = 65.0
    runaway_duration_minutes: int = 15
    daily_budget_inr: float = 35.0
    psu_headroom_warn_pct: float = 80.0
    psu_headroom_duration_sec: float = 30.0
    alert_cooldown_minutes: int = 30

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CalibrationSettings":
        default = cls()
        raw_psu = data.get("rated_psu_capacity_w", default.rated_psu_capacity_w)
        rated_psu = float(raw_psu) if raw_psu not in (None, "", 0, 0.0) else None
        overrides = {
            str(k): float(v)
            for k, v in (data.get("monitor_watt_overrides") or {}).items()
        }
        return cls(
            psu_efficiency_pct=max(
                50.0, min(99.0, float(data.get("psu_efficiency_pct", default.psu_efficiency_pct)))
            ),
            cooling_vrm_overhead_w=max(
                0.0, float(data.get("cooling_vrm_overhead_w", default.cooling_vrm_overhead_w))
            ),
            shared_socket_w=max(
                0.0, float(data.get("shared_socket_w", default.shared_socket_w))
            ),
            rated_psu_capacity_w=rated_psu,
            desktop_cpu_idle_floor_w=max(
                0.0,
                float(data.get("desktop_cpu_idle_floor_w", default.desktop_cpu_idle_floor_w)),
            ),
            discrete_gpu_idle_floor_w=max(
                0.0,
                float(data.get("discrete_gpu_idle_floor_w", default.discrete_gpu_idle_floor_w)),
            ),
            adapter_efficiency_pct=max(
                50.0,
                min(99.0, float(data.get("adapter_efficiency_pct", default.adapter_efficiency_pct))),
            ),
            laptop_system_display_baseline_w=max(
                0.0,
                float(
                    data.get(
                        "laptop_system_display_baseline_w",
                        default.laptop_system_display_baseline_w,
                    )
                ),
            ),
            bill_unplugged_battery=bool(
                data.get("bill_unplugged_battery", default.bill_unplugged_battery)
            ),
            laptop_cpu_idle_floor_w=max(
                0.0,
                float(data.get("laptop_cpu_idle_floor_w", default.laptop_cpu_idle_floor_w)),
            ),
            monitor_watt_overrides=overrides,
            desktop_green_max_w=float(
                data.get("desktop_green_max_w", default.desktop_green_max_w)
            ),
            desktop_amber_max_w=float(
                data.get("desktop_amber_max_w", default.desktop_amber_max_w)
            ),
            laptop_green_max_w=float(
                data.get("laptop_green_max_w", default.laptop_green_max_w)
            ),
            laptop_amber_max_w=float(
                data.get("laptop_amber_max_w", default.laptop_amber_max_w)
            ),
            show_floating_pill=bool(
                data.get("show_floating_pill", default.show_floating_pill)
            ),
            runaway_threshold_desktop_w=float(
                data.get("runaway_threshold_desktop_w", default.runaway_threshold_desktop_w)
            ),
            runaway_threshold_laptop_w=float(
                data.get("runaway_threshold_laptop_w", default.runaway_threshold_laptop_w)
            ),
            runaway_duration_minutes=max(
                1, int(data.get("runaway_duration_minutes", default.runaway_duration_minutes))
            ),
            daily_budget_inr=max(
                0.0, float(data.get("daily_budget_inr", default.daily_budget_inr))
            ),
            psu_headroom_warn_pct=max(
                10.0,
                min(100.0, float(data.get("psu_headroom_warn_pct", default.psu_headroom_warn_pct))),
            ),
            psu_headroom_duration_sec=max(
                5.0,
                float(data.get("psu_headroom_duration_sec", default.psu_headroom_duration_sec)),
            ),
            alert_cooldown_minutes=max(
                1, int(data.get("alert_cooldown_minutes", default.alert_cooldown_minutes))
            ),
        )