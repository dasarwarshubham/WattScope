"""
hardware_detector.py
Zero-config Windows hardware discovery and sensor polling:
- Automatic Desktop vs. Laptop form-factor detection
- Non-overlapping Intel/AMD CPU Package RAPL telemetry + PawnIO MSR check
- Tri-state discrete GPU discovery (LibreHardwareMonitor + NVML)
- Multi-monitor WMI/EDID + EnumDisplaySettingsW detection with internal eDP exclusion
- Laptop Smart Battery signed rate & health telemetry (HardwareMonitor + Win32 IOCTL fallback)
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import logging
import math
import os
import platform
import re
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import psutil

from config import (
    D3DKMDT_VOT_INTERNAL_SIGNED,
    D3DKMDT_VOT_INTERNAL_UNSIGNED,
    FormFactor,
    GpuTelemetryState,
)

logger = logging.getLogger(__name__)

# Optional Windows libraries imported defensively so unit tests run anywhere
try:
    import winreg
except ImportError:
    winreg = None  # type: ignore

try:
    import pythoncom
    import wmi
except ImportError:
    pythoncom = None  # type: ignore
    wmi = None  # type: ignore

try:
    import pynvml
except ImportError:
    pynvml = None  # type: ignore

try:
    from HardwareMonitor.Hardware import HardwareType, SensorType
    from HardwareMonitor.Util import OpenComputer
except Exception:
    HardwareType = None  # type: ignore
    SensorType = None  # type: ignore
    OpenComputer = None  # type: ignore


# ---------------------------------------------------------------------------
# Data Models
# ---------------------------------------------------------------------------


@dataclass
class MonitorInfo:
    monitor_id: str
    manufacturer: str
    model_name: str
    diagonal_inches: Optional[float]
    width_px: int
    height_px: int
    refresh_hz: int
    is_internal: bool
    estimated_watts: float
    is_estimated: bool = True

    @property
    def display_label(self) -> str:
        size_str = f'{self.diagonal_inches:.1f}" ' if self.diagonal_inches else ""
        res_str = f"{self.width_px}x{self.height_px}@{self.refresh_hz}Hz"
        name = f"{self.manufacturer} {self.model_name}".strip() or "Display"
        kind = "Internal" if self.is_internal else "External"
        return f"{name} ({size_str}{res_str}, {kind})"


@dataclass
class BatteryReading:
    present: bool
    ac_online: bool
    charge_pct: Optional[float]
    # Signed watts: > 0 charging, < 0 discharging, 0.0 idle/full on AC, None unavailable
    signed_rate_w: Optional[float]
    health_pct: Optional[float]
    source: str = "NONE"


@dataclass
class HardwareReading:
    cpu_name: str
    cpu_tdp_w: float
    cpu_package_w: Optional[float]  # None if MSR/RAPL sensor unavailable
    cpu_temp_c: Optional[float]
    has_cpu_power_sensor: bool
    gpu_state: GpuTelemetryState
    gpu_name: Optional[str]
    gpu_watts: Optional[float]
    gpu_temp_c: Optional[float]
    gpu_power_limit_supported: bool
    battery: BatteryReading


# ---------------------------------------------------------------------------
# CPU Model & TDP Detection
# ---------------------------------------------------------------------------


def detect_cpu_name() -> str:
    """Read exact CPU brand string from Windows Registry with platform fallback."""
    if winreg is not None:
        try:
            key = winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
            )
            name, _ = winreg.QueryValueEx(key, "ProcessorNameString")
            winreg.CloseKey(key)
            cleaned = " ".join(str(name).split())
            if cleaned:
                return cleaned
        except OSError:
            pass
    fallback = platform.processor().strip()
    return fallback if fallback else "Unknown Processor"


def estimate_cpu_tdp_watts(cpu_name: str, form_factor: FormFactor) -> float:
    """Estimate nominal processor TDP (Watts) used strictly as fallback when RAPL is absent."""
    upper = cpu_name.upper()
    # Intel Core Ultra / 12th-14th Gen / Core i-series
    if any(tag in upper for tag in ("14900K", "13900K", "12900K", "14700K", "13700K")):
        return 125.0
    if any(tag in upper for tag in ("14600K", "13600K", "12600K")):
        return 125.0
    if "HX" in upper:
        return 55.0
    if re.search(r"\b\d{4,5}H\b", upper) or "ULTRA 7 155H" in upper or "ULTRA 9 185H" in upper:
        return 45.0
    if re.search(r"\b\d{4,5}P\b", upper):
        return 28.0
    if re.search(r"\b\d{4,5}U\b", upper):
        return 15.0
    if "I9-" in upper:
        return 125.0 if form_factor == FormFactor.DESKTOP else 45.0
    if "I7-" in upper:
        return 65.0 if form_factor == FormFactor.DESKTOP else 28.0
    if "I5-" in upper or "I3-" in upper:
        return 65.0 if form_factor == FormFactor.DESKTOP else 15.0

    # AMD Ryzen
    if "RYZEN 9" in upper:
        return 120.0 if form_factor == FormFactor.DESKTOP else 45.0
    if "RYZEN 7" in upper:
        return 65.0 if form_factor == FormFactor.DESKTOP else 35.0
    if "RYZEN 5" in upper:
        return 65.0 if form_factor == FormFactor.DESKTOP else 28.0

    return 65.0 if form_factor == FormFactor.DESKTOP else 28.0


# ---------------------------------------------------------------------------
# Win32 Native Smart Battery IOCTL Fallback
# ---------------------------------------------------------------------------

GUID_DEVCLASS_BATTERY_BYTES = bytes.fromhex("541e6372a478d011bcf700aa00b7b32a")
DIGCF_PRESENT = 0x00000002
DIGCF_DEVICEINTERFACE = 0x00000010
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

IOCTL_BATTERY_QUERY_TAG = 0x00294040
IOCTL_BATTERY_QUERY_INFORMATION = 0x00294044
IOCTL_BATTERY_QUERY_STATUS = 0x0029404C
BATTERY_INFORMATION_LEVEL = 0
BATTERY_UNKNOWN_RATE = -2147483648  # 0x80000000 signed int32
BATTERY_UNKNOWN_CAPACITY = 0xFFFFFFFF


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("InterfaceClassGuid", _GUID),
        ("Flags", wintypes.DWORD),
        ("Reserved", ctypes.POINTER(ctypes.c_ulong)),
    ]


class _BATTERY_QUERY_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BatteryTag", wintypes.ULONG),
        ("InformationLevel", wintypes.ULONG),
        ("AtRate", wintypes.LONG),
    ]


class _BATTERY_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("Capabilities", wintypes.ULONG),
        ("Technology", ctypes.c_ubyte),
        ("Reserved", ctypes.c_ubyte * 3),
        ("Chemistry", ctypes.c_ubyte * 4),
        ("DesignedCapacity", wintypes.ULONG),
        ("FullChargedCapacity", wintypes.ULONG),
        ("DefaultAlert1", wintypes.ULONG),
        ("DefaultAlert2", wintypes.ULONG),
        ("CriticalBias", wintypes.ULONG),
        ("CycleCount", wintypes.ULONG),
    ]


class _BATTERY_WAIT_STATUS(ctypes.Structure):
    _fields_ = [
        ("BatteryTag", wintypes.ULONG),
        ("Timeout", wintypes.ULONG),
        ("PowerState", wintypes.ULONG),
        ("LowCapacity", wintypes.ULONG),
        ("HighCapacity", wintypes.ULONG),
    ]


class _BATTERY_STATUS(ctypes.Structure):
    _fields_ = [
        ("PowerState", wintypes.ULONG),
        ("Capacity", wintypes.ULONG),
        ("Voltage", wintypes.ULONG),
        ("Rate", wintypes.LONG),  # Signed mW: >0 charging, <0 discharging, 0x80000000 unknown
    ]


def query_win32_battery_ioctl() -> Tuple[Optional[float], Optional[float]]:
    """
    Query Windows battery driver directly via SetupAPI + DeviceIoControl.
    Returns (signed_rate_watts, health_pct). Both may be None if unavailable.
    """
    if os.name != "nt":
        return None, None

    try:
        setupapi = ctypes.WinDLL("setupapi", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        dev_guid = _GUID.from_buffer_copy(bytearray(GUID_DEVCLASS_BATTERY_BYTES))
        setupapi.SetupDiGetClassDevsW.restype = ctypes.c_void_p
        hdev = setupapi.SetupDiGetClassDevsW(
            ctypes.byref(dev_guid),
            None,
            None,
            DIGCF_PRESENT | DIGCF_DEVICEINTERFACE,
        )
        if not hdev or hdev == INVALID_HANDLE_VALUE:
            return None, None

        total_rate_w = 0.0
        any_valid_rate = False
        total_designed = 0
        total_full = 0

        try:
            idx = 0
            while True:
                if_data = _SP_DEVICE_INTERFACE_DATA()
                if_data.cbSize = ctypes.sizeof(_SP_DEVICE_INTERFACE_DATA)
                ok = setupapi.SetupDiEnumDeviceInterfaces(
                    ctypes.c_void_p(hdev),
                    None,
                    ctypes.byref(dev_guid),
                    idx,
                    ctypes.byref(if_data),
                )
                if not ok:
                    break
                idx += 1

                req_size = wintypes.DWORD(0)
                setupapi.SetupDiGetDeviceInterfaceDetailW(
                    ctypes.c_void_p(hdev),
                    ctypes.byref(if_data),
                    None,
                    0,
                    ctypes.byref(req_size),
                    None,
                )
                if req_size.value == 0:
                    continue

                buf = ctypes.create_string_buffer(req_size.value)
                # SP_DEVICE_INTERFACE_DETAIL_DATA_W.cbSize is 8 on 64-bit Windows, 6 on 32-bit
                cb_size = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
                ctypes.memmove(buf, ctypes.byref(wintypes.DWORD(cb_size)), 4)

                ok_detail = setupapi.SetupDiGetDeviceInterfaceDetailW(
                    ctypes.c_void_p(hdev),
                    ctypes.byref(if_data),
                    buf,
                    req_size,
                    None,
                    None,
                )
                if not ok_detail:
                    continue

                device_path = ctypes.wstring_at(ctypes.addressof(buf) + 4)
                kernel32.CreateFileW.restype = ctypes.c_void_p
                hbat = kernel32.CreateFileW(
                    device_path,
                    GENERIC_READ | GENERIC_WRITE,
                    FILE_SHARE_READ | FILE_SHARE_WRITE,
                    None,
                    OPEN_EXISTING,
                    0,
                    None,
                )
                if not hbat or hbat == INVALID_HANDLE_VALUE:
                    continue

                try:
                    wait_ms = wintypes.ULONG(0)
                    tag = wintypes.ULONG(0)
                    bytes_ret = wintypes.DWORD(0)
                    if not kernel32.DeviceIoControl(
                        ctypes.c_void_p(hbat),
                        IOCTL_BATTERY_QUERY_TAG,
                        ctypes.byref(wait_ms),
                        ctypes.sizeof(wait_ms),
                        ctypes.byref(tag),
                        ctypes.sizeof(tag),
                        ctypes.byref(bytes_ret),
                        None,
                    ):
                        continue
                    if tag.value == 0:
                        continue

                    # Query BatteryInformation for health %
                    q_info = _BATTERY_QUERY_INFORMATION(
                        BatteryTag=tag.value,
                        InformationLevel=BATTERY_INFORMATION_LEVEL,
                        AtRate=0,
                    )
                    b_info = _BATTERY_INFORMATION()
                    if kernel32.DeviceIoControl(
                        ctypes.c_void_p(hbat),
                        IOCTL_BATTERY_QUERY_INFORMATION,
                        ctypes.byref(q_info),
                        ctypes.sizeof(q_info),
                        ctypes.byref(b_info),
                        ctypes.sizeof(b_info),
                        ctypes.byref(bytes_ret),
                        None,
                    ):
                        if (
                            0 < b_info.DesignedCapacity < BATTERY_UNKNOWN_CAPACITY
                            and 0 < b_info.FullChargedCapacity < BATTERY_UNKNOWN_CAPACITY
                        ):
                            total_designed += b_info.DesignedCapacity
                            total_full += b_info.FullChargedCapacity

                    # Query BatteryStatus for signed mW rate
                    w_stat = _BATTERY_WAIT_STATUS(BatteryTag=tag.value)
                    b_stat = _BATTERY_STATUS()
                    if kernel32.DeviceIoControl(
                        ctypes.c_void_p(hbat),
                        IOCTL_BATTERY_QUERY_STATUS,
                        ctypes.byref(w_stat),
                        ctypes.sizeof(w_stat),
                        ctypes.byref(b_stat),
                        ctypes.sizeof(b_stat),
                        ctypes.byref(bytes_ret),
                        None,
                    ):
                        if b_stat.Rate != BATTERY_UNKNOWN_RATE:
                            total_rate_w += float(b_stat.Rate) / 1000.0
                            any_valid_rate = True
                finally:
                    kernel32.CloseHandle(ctypes.c_void_p(hbat))
        finally:
            setupapi.SetupDiDestroyDeviceInfoList(ctypes.c_void_p(hdev))

        rate_out = round(total_rate_w, 2) if any_valid_rate else None
        health_out = (
            round(min(100.0, (total_full / total_designed) * 100.0), 1)
            if total_designed > 0 and total_full > 0
            else None
        )
        return rate_out, health_out
    except Exception as exc:
        logger.debug("Win32 battery IOCTL fallback failed: %s", exc)
        return None, None


# ---------------------------------------------------------------------------
# Multi-Monitor WMI + EnumDisplaySettingsW Detector
# ---------------------------------------------------------------------------


class _DEVMODEW(ctypes.Structure):
    _fields_ = [
        ("dmDeviceName", wintypes.WCHAR * 32),
        ("dmSpecVersion", wintypes.WORD),
        ("dmDriverVersion", wintypes.WORD),
        ("dmSize", wintypes.WORD),
        ("dmDriverExtra", wintypes.WORD),
        ("dmFields", wintypes.DWORD),
        ("dmPositionX", wintypes.LONG),
        ("dmPositionY", wintypes.LONG),
        ("dmDisplayOrientation", wintypes.DWORD),
        ("dmDisplayFixedOutput", wintypes.DWORD),
        ("dmColor", ctypes.c_short),
        ("dmDuplex", ctypes.c_short),
        ("dmYResolution", ctypes.c_short),
        ("dmTTOption", ctypes.c_short),
        ("dmCollate", ctypes.c_short),
        ("dmFormName", wintypes.WCHAR * 32),
        ("dmLogPixels", wintypes.WORD),
        ("dmBitsPerPel", wintypes.DWORD),
        ("dmPelsWidth", wintypes.DWORD),
        ("dmPelsHeight", wintypes.DWORD),
        ("dmDisplayFlags", wintypes.DWORD),
        ("dmDisplayFrequency", wintypes.DWORD),
        ("dmICMMethod", wintypes.DWORD),
        ("dmICMIntent", wintypes.DWORD),
        ("dmMediaType", wintypes.DWORD),
        ("dmDitherType", wintypes.DWORD),
        ("dmReserved1", wintypes.DWORD),
        ("dmReserved2", wintypes.DWORD),
        ("dmPanningWidth", wintypes.DWORD),
        ("dmPanningHeight", wintypes.DWORD),
    ]


class _DISPLAY_DEVICEW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("DeviceName", wintypes.WCHAR * 32),
        ("DeviceString", wintypes.WCHAR * 128),
        ("StateFlags", wintypes.DWORD),
        ("DeviceID", wintypes.WCHAR * 128),
        ("DeviceKey", wintypes.WCHAR * 128),
    ]


DISPLAY_DEVICE_ACTIVE = 0x00000001
ENUM_CURRENT_SETTINGS = -1


def _decode_wmi_uint16_array(arr: Optional[List[int]]) -> str:
    if not arr:
        return ""
    chars = [chr(c) for c in arr if isinstance(c, int) and 32 <= c <= 126]
    return "".join(chars).strip()


def estimate_monitor_watts(
    diagonal_inches: Optional[float], width_px: int, height_px: int, refresh_hz: int
) -> float:
    """
    Estimate typical active LED/IPS monitor power draw from panel size, resolution,
    and refresh rate. Clearly marked as an estimate and user-overridable.
    """
    diag = diagonal_inches if (diagonal_inches and diagonal_inches > 5.0) else 24.0
    pixels = max(1, width_px * height_px)

    if diag >= 31.0:
        base_w = 46.0 if pixels >= 3840 * 2160 else 38.0
    elif diag >= 26.5:
        # 27-inch class (e.g. 27" 2560x1440 2K panel -> ~35W)
        if pixels >= 3840 * 2160:
            base_w = 40.0
        elif pixels >= 2560 * 1440:
            base_w = 35.0
        else:
            base_w = 28.0
    elif diag >= 23.0:
        base_w = 24.0 if pixels >= 2560 * 1440 else 21.0
    else:
        base_w = 16.0

    if refresh_hz >= 144:
        base_w += 2.0
    return round(base_w, 1)


def _get_active_display_modes() -> List[Tuple[str, int, int, int]]:
    """Return [(device_name, width_px, height_px, refresh_hz), ...] for active monitors."""
    results: List[Tuple[str, int, int, int]] = []
    if os.name != "nt":
        return results
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        idx = 0
        while True:
            dd = _DISPLAY_DEVICEW()
            dd.cb = ctypes.sizeof(_DISPLAY_DEVICEW)
            if not user32.EnumDisplayDevicesW(None, idx, ctypes.byref(dd), 0):
                break
            idx += 1
            if not (dd.StateFlags & DISPLAY_DEVICE_ACTIVE):
                continue
            dm = _DEVMODEW()
            dm.dmSize = ctypes.sizeof(_DEVMODEW)
            if user32.EnumDisplaySettingsW(dd.DeviceName, ENUM_CURRENT_SETTINGS, ctypes.byref(dm)):
                results.append(
                    (
                        dd.DeviceName,
                        int(dm.dmPelsWidth),
                        int(dm.dmPelsHeight),
                        int(dm.dmDisplayFrequency),
                    )
                )
    except Exception as exc:
        logger.debug("EnumDisplaySettingsW failed: %s", exc)
    return results


def detect_connected_monitors(
    form_factor: FormFactor,
    overrides: Optional[Dict[str, float]] = None,
) -> List[MonitorInfo]:
    """
    Enumerate connected displays via WMI (root\\wmi) and Win32 EnumDisplaySettingsW.
    Excludes internal laptop panels (VideoOutputTechnology == 0x80000000) from
    external monitor wattage calculations.
    """
    overrides = overrides or {}
    active_modes = _get_active_display_modes()
    monitors: List[MonitorInfo] = []

    if wmi is not None and pythoncom is not None:
        com_initialized = False
        try:
            pythoncom.CoInitialize()
            com_initialized = True
            c_wmi = wmi.WMI(namespace="root\\wmi")

            id_map: Dict[str, Tuple[str, str, str]] = {}
            for item in c_wmi.WmiMonitorID():
                inst = str(getattr(item, "InstanceName", ""))
                mfg = _decode_wmi_uint16_array(getattr(item, "ManufacturerName", None))
                name = _decode_wmi_uint16_array(getattr(item, "UserFriendlyName", None))
                serial = _decode_wmi_uint16_array(getattr(item, "SerialNumberID", None))
                id_map[inst] = (mfg, name, serial)

            size_map: Dict[str, Optional[float]] = {}
            for item in c_wmi.WmiMonitorBasicDisplayParams():
                inst = str(getattr(item, "InstanceName", ""))
                w_cm = getattr(item, "MaxHorizontalImageSize", 0) or 0
                h_cm = getattr(item, "MaxVerticalImageSize", 0) or 0
                if w_cm > 0 and h_cm > 0:
                    size_map[inst] = round(math.hypot(float(w_cm), float(h_cm)) / 2.54, 1)
                else:
                    size_map[inst] = None

            conn_map: Dict[str, bool] = {}
            for item in c_wmi.WmiMonitorConnectionParams():
                inst = str(getattr(item, "InstanceName", ""))
                vot = getattr(item, "VideoOutputTechnology", 0)
                is_internal = (
                    vot == D3DKMDT_VOT_INTERNAL_UNSIGNED
                    or vot == D3DKMDT_VOT_INTERNAL_SIGNED
                )
                conn_map[inst] = is_internal

            all_instances = list(id_map.keys()) or list(size_map.keys())
            for idx, inst in enumerate(all_instances):
                mfg, model, serial = id_map.get(inst, ("", "Generic Monitor", ""))
                diag = size_map.get(inst)
                is_internal = conn_map.get(inst, False)
                if form_factor == FormFactor.LAPTOP and idx == 0 and inst not in conn_map:
                    # Primary display on a laptop without connection params defaults to internal
                    is_internal = True

                _, w_px, h_px, hz = (
                    active_modes[idx]
                    if idx < len(active_modes)
                    else ("DISPLAY", 1920, 1080, 60)
                )
                mon_id = serial or inst or f"MONITOR_{idx}"
                if is_internal:
                    est_w = 0.0
                    is_est = True
                elif mon_id in overrides:
                    est_w = float(overrides[mon_id])
                    is_est = False
                else:
                    est_w = estimate_monitor_watts(diag, w_px, h_px, hz)
                    is_est = True

                monitors.append(
                    MonitorInfo(
                        monitor_id=mon_id,
                        manufacturer=mfg,
                        model_name=model or "Monitor",
                        diagonal_inches=diag,
                        width_px=w_px,
                        height_px=h_px,
                        refresh_hz=hz,
                        is_internal=is_internal,
                        estimated_watts=est_w,
                        is_estimated=is_est,
                    )
                )
        except Exception as exc:
            logger.debug("WMI monitor query failed, using EnumDisplaySettings fallback: %s", exc)
        finally:
            if com_initialized:
                pythoncom.CoUninitialize()

    if not monitors and active_modes:
        for idx, (dev_name, w_px, h_px, hz) in enumerate(active_modes):
            is_internal = form_factor == FormFactor.LAPTOP and idx == 0
            mon_id = dev_name.replace("\\", "_").strip("_") or f"DISPLAY_{idx}"
            if is_internal:
                est_w = 0.0
                is_est = True
            elif mon_id in overrides:
                est_w = float(overrides[mon_id])
                is_est = False
            else:
                est_w = estimate_monitor_watts(27.0 if w_px >= 2560 else 24.0, w_px, h_px, hz)
                is_est = True

            monitors.append(
                MonitorInfo(
                    monitor_id=mon_id,
                    manufacturer="",
                    model_name=f"Display {idx + 1}",
                    diagonal_inches=27.0 if w_px >= 2560 else 24.0,
                    width_px=w_px,
                    height_px=h_px,
                    refresh_hz=hz,
                    is_internal=is_internal,
                    estimated_watts=est_w,
                    is_estimated=is_est,
                )
            )

    return monitors


# ---------------------------------------------------------------------------
# Unified Hardware Telemetry Manager
# ---------------------------------------------------------------------------


class HardwareDetector:
    """
    Manages LibreHardwareMonitorLib (via pythonnet), pynvml, and Win32 battery APIs.
    Designed to run inside the background TelemetryWorker QThread.
    """

    def __init__(self) -> None:
        self._computer = None
        self._nvml_initialized = False
        self._nvml_handle = None
        self._nvml_gpu_name: Optional[str] = None
        self._nvml_limit_supported = False
        self._cpu_name = detect_cpu_name()
        self._form_factor = self._initial_form_factor()
        self._cpu_tdp_w = estimate_cpu_tdp_watts(self._cpu_name, self._form_factor)

    @property
    def form_factor(self) -> FormFactor:
        return self._form_factor

    @property
    def cpu_name(self) -> str:
        return self._cpu_name

    @property
    def cpu_tdp_w(self) -> float:
        return self._cpu_tdp_w

    def _initial_form_factor(self) -> FormFactor:
        try:
            if psutil.sensors_battery() is not None:
                return FormFactor.LAPTOP
        except Exception:
            pass
        return FormFactor.DESKTOP

    def initialize(self) -> None:
        """Open LibreHardwareMonitor computer instance and probe NVML safely."""
        if OpenComputer is not None and self._computer is None:
            try:
                self._computer = OpenComputer(all=True)
                # Prime Intel/AMD RAPL energy delta counters so first read is non-zero
                self.read_sensors()
                time.sleep(0.25)
            except Exception as exc:
                logger.warning("OpenComputer(all=True) failed: %s", exc)
                self._computer = None

        self.rescan_gpu_and_form_factor()

    def rescan_gpu_and_form_factor(self) -> None:
        """Re-probe NVML and battery presence (supports hot-plug / future GPU upgrades)."""
        if pynvml is not None and not self._nvml_initialized:
            try:
                pynvml.nvmlInit()
                count = pynvml.nvmlDeviceGetCount()
                if count > 0:
                    handle = pynvml.nvmlDeviceGetHandleByIndex(0)
                    raw_name = pynvml.nvmlDeviceGetName(handle)
                    self._nvml_gpu_name = (
                        raw_name.decode("utf-8", errors="ignore")
                        if isinstance(raw_name, bytes)
                        else str(raw_name)
                    )
                    self._nvml_handle = handle
                    self._nvml_initialized = True
                    try:
                        min_mw, max_mw = pynvml.nvmlDeviceGetPowerManagementLimitConstraints(
                            handle
                        )
                        self._nvml_limit_supported = bool(max_mw > min_mw > 0)
                    except Exception:
                        self._nvml_limit_supported = False
                else:
                    pynvml.nvmlShutdown()
            except Exception:
                self._nvml_initialized = False
                self._nvml_handle = None
                self._nvml_gpu_name = None
                self._nvml_limit_supported = False

        try:
            if psutil.sensors_battery() is not None:
                self._form_factor = FormFactor.LAPTOP
        except Exception:
            pass

    def close(self) -> None:
        if self._computer is not None:
            try:
                self._computer.Close()
            except Exception as exc:
                logger.debug("Error closing LibreHardwareMonitor computer: %s", exc)
            self._computer = None

        if self._nvml_initialized and pynvml is not None:
            try:
                pynvml.nvmlShutdown()
            except Exception:
                pass
            self._nvml_initialized = False
            self._nvml_handle = None

    def read_sensors(self) -> HardwareReading:
        """Poll hardware registers and return a non-overlapping HardwareReading."""
        cpu_pkg_w: Optional[float] = None
        cpu_temp_c: Optional[float] = None
        has_cpu_power = False

        lhm_gpu_name: Optional[str] = None
        lhm_gpu_w: Optional[float] = None
        lhm_gpu_temp: Optional[float] = None
        lhm_discrete_gpu_found = False

        lhm_bat_charge_w: Optional[float] = None
        lhm_bat_discharge_w: Optional[float] = None
        lhm_bat_level: Optional[float] = None
        lhm_bat_designed: Optional[float] = None
        lhm_bat_full: Optional[float] = None
        lhm_battery_found = False

        if self._computer is not None and HardwareType is not None and SensorType is not None:
            try:
                self._computer.Update()
                for hw in self._computer.Hardware:
                    hw.Update()
                    for sub in hw.SubHardware:
                        sub.Update()

                    hw_type = hw.HardwareType
                    hw_name = str(hw.Name or "")

                    # 1. CPU Package Power ONLY (never add Cores or iGPU to avoid double counting)
                    if hw_type == HardwareType.Cpu:
                        if hw_name:
                            self._cpu_name = hw_name
                        fallback_pkg_w: Optional[float] = None
                        for sensor in hw.Sensors:
                            s_type = sensor.SensorType
                            s_name = str(sensor.Name or "")
                            val = sensor.Value
                            if val is None:
                                continue
                            fval = float(val)
                            if s_type == SensorType.Power:
                                has_cpu_power = True
                                if s_name.lower() in ("cpu package", "package"):
                                    cpu_pkg_w = fval
                                elif "package" in s_name.lower() and fallback_pkg_w is None:
                                    fallback_pkg_w = fval
                            elif s_type == SensorType.Temperature:
                                if "package" in s_name.lower() or "tctl" in s_name.lower():
                                    cpu_temp_c = fval
                                elif cpu_temp_c is None:
                                    cpu_temp_c = fval
                        if cpu_pkg_w is None and fallback_pkg_w is not None:
                            cpu_pkg_w = fallback_pkg_w

                    # 2. Discrete GPU (skip integrated Intel UHD / Iris since CPU Package includes it)
                    elif hw_type in (
                        HardwareType.GpuNvidia,
                        HardwareType.GpuAmd,
                        HardwareType.GpuIntel,
                    ):
                        lower_gpu = hw_name.lower()
                        is_integrated = (
                            hw_type == HardwareType.GpuIntel
                            and any(
                                tag in lower_gpu
                                for tag in ("uhd graphics", "iris", "hd graphics")
                            )
                        )
                        if not is_integrated:
                            lhm_discrete_gpu_found = True
                            lhm_gpu_name = hw_name
                            for sensor in hw.Sensors:
                                val = sensor.Value
                                if val is None:
                                    continue
                                fval = float(val)
                                s_name = str(sensor.Name or "").lower()
                                if sensor.SensorType == SensorType.Power:
                                    if any(
                                        k in s_name
                                        for k in ("gpu package", "gpu power", "total", "core")
                                    ):
                                        if lhm_gpu_w is None or "package" in s_name or "total" in s_name:
                                            lhm_gpu_w = fval
                                elif sensor.SensorType == SensorType.Temperature:
                                    if "core" in s_name or lhm_gpu_temp is None:
                                        lhm_gpu_temp = fval

                    # 3. Smart Battery (Laptop)
                    elif hw_type == HardwareType.Battery:
                        lhm_battery_found = True
                        self._form_factor = FormFactor.LAPTOP
                        for sensor in hw.Sensors:
                            val = sensor.Value
                            if val is None:
                                continue
                            fval = float(val)
                            s_name = str(sensor.Name or "").lower()
                            if sensor.SensorType == SensorType.Power:
                                if "discharge" in s_name:
                                    lhm_bat_discharge_w = abs(fval)
                                elif "charge" in s_name:
                                    lhm_bat_charge_w = abs(fval)
                            elif sensor.SensorType == SensorType.Level:
                                if "charge" in s_name:
                                    lhm_bat_level = fval
                            elif sensor.SensorType in (SensorType.Energy, SensorType.Data):
                                if "designed" in s_name:
                                    lhm_bat_designed = fval
                                elif "full" in s_name:
                                    lhm_bat_full = fval
            except Exception as exc:
                logger.debug("LibreHardwareMonitor update cycle error: %s", exc)

        # Combine NVML + LibreHardwareMonitor for tri-state GPU telemetry
        nvml_w: Optional[float] = None
        nvml_temp: Optional[float] = None
        if self._nvml_initialized and self._nvml_handle is not None and pynvml is not None:
            try:
                mw = pynvml.nvmlDeviceGetPowerUsage(self._nvml_handle)
                nvml_w = round(float(mw) / 1000.0, 2)
            except Exception:
                nvml_w = None
            try:
                nvml_temp = float(
                    pynvml.nvmlDeviceGetTemperature(
                        self._nvml_handle, pynvml.NVML_TEMPERATURE_GPU
                    )
                )
            except Exception:
                nvml_temp = None

        final_gpu_name = self._nvml_gpu_name or lhm_gpu_name
        final_gpu_w = nvml_w if nvml_w is not None else lhm_gpu_w
        final_gpu_temp = nvml_temp if nvml_temp is not None else lhm_gpu_temp

        if self._nvml_initialized or lhm_discrete_gpu_found:
            if final_gpu_w is not None:
                gpu_state = GpuTelemetryState.GPU_DETECTED_ACTIVE
            else:
                gpu_state = GpuTelemetryState.GPU_DETECTED_NO_TELEMETRY
        else:
            gpu_state = GpuTelemetryState.NO_DISCRETE_GPU

        # Resolve Battery Reading (preferring Win32 IOCTL signed mW / LHM sensors)
        battery = self._build_battery_reading(
            lhm_battery_found=lhm_battery_found,
            lhm_charge_w=lhm_bat_charge_w,
            lhm_discharge_w=lhm_bat_discharge_w,
            lhm_level=lhm_bat_level,
            lhm_designed=lhm_bat_designed,
            lhm_full=lhm_bat_full,
        )

        valid_cpu_pkg = (
            round(cpu_pkg_w, 2)
            if (cpu_pkg_w is not None and cpu_pkg_w > 0.1)
            else None
        )

        return HardwareReading(
            cpu_name=self._cpu_name,
            cpu_tdp_w=self._cpu_tdp_w,
            cpu_package_w=valid_cpu_pkg,
            cpu_temp_c=round(cpu_temp_c, 1) if cpu_temp_c is not None else None,
            has_cpu_power_sensor=has_cpu_power and (valid_cpu_pkg is not None),
            gpu_state=gpu_state,
            gpu_name=final_gpu_name,
            gpu_watts=round(final_gpu_w, 2) if final_gpu_w is not None else None,
            gpu_temp_c=round(final_gpu_temp, 1) if final_gpu_temp is not None else None,
            gpu_power_limit_supported=self._nvml_limit_supported,
            battery=battery,
        )

    def _build_battery_reading(
        self,
        lhm_battery_found: bool,
        lhm_charge_w: Optional[float],
        lhm_discharge_w: Optional[float],
        lhm_level: Optional[float],
        lhm_designed: Optional[float],
        lhm_full: Optional[float],
    ) -> BatteryReading:
        ps_bat = None
        try:
            ps_bat = psutil.sensors_battery()
        except Exception:
            ps_bat = None

        if ps_bat is None and not lhm_battery_found:
            return BatteryReading(
                present=False,
                ac_online=True,
                charge_pct=None,
                signed_rate_w=None,
                health_pct=None,
                source="NONE",
            )

        self._form_factor = FormFactor.LAPTOP
        ac_online = bool(ps_bat.power_plugged) if ps_bat is not None else True
        charge_pct = (
            round(float(ps_bat.percent), 1)
            if ps_bat is not None
            else (round(lhm_level, 1) if lhm_level is not None else None)
        )

        ioctl_rate_w, ioctl_health_pct = query_win32_battery_ioctl()

        # Normalize signed rate: > 0 charging, < 0 discharging, 0.0 full/idle on AC, None unknown
        signed_rate_w: Optional[float] = None
        source = "UNAVAILABLE"

        if ioctl_rate_w is not None:
            signed_rate_w = ioctl_rate_w
            source = "WIN32_IOCTL"
        elif ac_online and lhm_charge_w is not None:
            signed_rate_w = round(abs(lhm_charge_w), 2)
            source = "LHM_BATTERY"
        elif not ac_online and lhm_discharge_w is not None:
            signed_rate_w = round(-abs(lhm_discharge_w), 2)
            source = "LHM_BATTERY"
        elif ac_online and charge_pct is not None and charge_pct >= 99.0:
            signed_rate_w = 0.0
            source = "AC_FULL_INFERRED"

        health_pct = ioctl_health_pct
        if health_pct is None and lhm_designed and lhm_full and lhm_designed > 0:
            health_pct = round(min(100.0, (lhm_full / lhm_designed) * 100.0), 1)

        return BatteryReading(
            present=True,
            ac_online=ac_online,
            charge_pct=charge_pct,
            signed_rate_w=signed_rate_w,
            health_pct=health_pct,
            source=source,
        )