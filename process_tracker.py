"""
process_tracker.py
Per-application CPU & GPU power attribution:
- Samples psutil process CPU time deltas keyed by (pid, create_time)
- Samples Windows PDH '\\GPU Engine(*)\\Utilization Percentage' counters with 2-sample warmup
  and case-insensitive hex LUID parsing (supporting NVIDIA, AMD, and Intel GPUs)
- Separates CPU & GPU idle floors into 'System Idle / OS Overhead'
- Preserves unattributed residual energy in 'Unattributed / Background System'
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

import psutil

logger = logging.getLogger(__name__)

try:
    import win32pdh
except ImportError:
    win32pdh = None  # type: ignore

SYSTEM_IDLE_LABEL = "System Idle / OS Overhead"
UNATTRIBUTED_LABEL = "Unattributed / Background System"

# Friendly grouping map for multi-process applications
APP_DISPLAY_NAMES: Dict[str, str] = {
    "chrome.exe": "Google Chrome",
    "msedge.exe": "Microsoft Edge",
    "firefox.exe": "Mozilla Firefox",
    "brave.exe": "Brave Browser",
    "opera.exe": "Opera Browser",
    "code.exe": "Visual Studio Code",
    "devenv.exe": "Visual Studio",
    "pycharm64.exe": "PyCharm",
    "windowsterminal.exe": "Windows Terminal",
    "powershell.exe": "PowerShell",
    "pwsh.exe": "PowerShell 7",
    "cmd.exe": "Command Prompt",
    "python.exe": "Python",
    "pythonw.exe": "Python",
    "node.exe": "Node.js",
    "ollama.exe": "Ollama Local AI",
    "llama-server.exe": "llama.cpp Server",
    "lm studio.exe": "LM Studio",
    "obs64.exe": "OBS Studio",
    "vlc.exe": "VLC Media Player",
    "spotify.exe": "Spotify",
    "discord.exe": "Discord",
    "teams.exe": "Microsoft Teams",
    "ms-teams.exe": "Microsoft Teams",
    "zoom.exe": "Zoom",
    "explorer.exe": "Windows Explorer",
    "dwm.exe": "Desktop Window Manager",
}

# Matches PDH GPU Engine instance strings like:
# pid_1234_luid_0x00000000_0x00012A3F_phys_0_eng_0_engtype_3D
GPU_INSTANCE_PID_RE = re.compile(
    r"pid_(\d+)_luid_0x[0-9a-fA-F]+_0x[0-9a-fA-F]+",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class AppEnergySlice:
    app_name: str
    active_seconds: float
    cpu_watts: float
    gpu_watts: float
    cpu_kwh: float
    gpu_kwh: float
    total_kwh: float


def normalize_app_name(proc_name: Optional[str]) -> str:
    if not proc_name:
        return UNATTRIBUTED_LABEL
    cleaned = proc_name.strip()
    lower = cleaned.lower()
    if lower in ("system idle process", "idle"):
        return SYSTEM_IDLE_LABEL
    if lower in APP_DISPLAY_NAMES:
        return APP_DISPLAY_NAMES[lower]
    if lower.endswith(".exe"):
        return cleaned[:-4]
    return cleaned


class PdhGpuEngineMonitor:
    """
    Wraps Windows PDH '\\GPU Engine(*)\\Utilization Percentage' counter.
    Handles 2-sample initialization warmup and empty idle counter arrays safely.
    """

    COUNTER_PATH = r"\GPU Engine(*)\Utilization Percentage"

    def __init__(self) -> None:
        self._query = None
        self._counter = None
        self._warmed_up = False
        self._disabled = False

    def _ensure_initialized(self) -> bool:
        if self._disabled or os.name != "nt" or win32pdh is None:
            return False
        if self._query is not None and self._counter is not None:
            return True
        try:
            self._query = win32pdh.OpenQuery()
            self._counter = win32pdh.AddCounter(self._query, self.COUNTER_PATH)
            # First sample primes PDH rate calculation
            win32pdh.CollectQueryData(self._query)
            self._warmed_up = False
            return True
        except Exception as exc:
            logger.debug("PDH GPU Engine counter initialization failed: %s", exc)
            self.close()
            self._disabled = True
            return False

    def sample_pid_utilization(self) -> Dict[int, float]:
        """Return {pid: total_gpu_engine_utilization_pct} for active processes."""
        if not self._ensure_initialized():
            return {}

        try:
            win32pdh.CollectQueryData(self._query)
            if not self._warmed_up:
                self._warmed_up = True
                return {}

            items = win32pdh.GetFormattedCounterArray(
                self._counter, win32pdh.PDH_FMT_DOUBLE
            )
        except Exception:
            # Occurs routinely when GPU engines are completely idle (PDH_NO_DATA)
            return {}

        pid_util: Dict[int, float] = {}
        for instance_name, val in items:
            if val is None or val <= 0.0:
                continue
            match = GPU_INSTANCE_PID_RE.search(str(instance_name))
            if not match:
                continue
            pid = int(match.group(1))
            if pid <= 0:
                continue
            pid_util[pid] = pid_util.get(pid, 0.0) + float(val)

        return pid_util

    def close(self) -> None:
        if win32pdh is not None and self._query is not None:
            try:
                win32pdh.CloseQuery(self._query)
            except Exception:
                pass
        self._query = None
        self._counter = None
        self._warmed_up = False


class ProcessPowerTracker:
    """
    Computes interval CPU and GPU energy attribution per application while
    preserving idle floor and unattributed system residual categories.
    """

    def __init__(self) -> None:
        # Keyed by (pid, create_time) -> (exe_name, cumulative_cpu_time_sec)
        self._prev_cpu_times: Dict[Tuple[int, float], Tuple[str, float]] = {}
        self._pid_name_cache: Dict[int, str] = {}
        self._gpu_pdh = PdhGpuEngineMonitor()

    def sample_and_attribute(
        self,
        delta_seconds: float,
        cpu_watts: float,
        gpu_watts: float,
        cpu_idle_floor_w: float,
        gpu_idle_floor_w: float,
        has_active_discrete_gpu: bool,
    ) -> List[AppEnergySlice]:
        """
        Sample per-process CPU time deltas and PDH GPU utilization, returning
        AppEnergySlices whose sum reconciles exactly with cpu_watts + gpu_watts.
        """
        curr_cpu_times: Dict[Tuple[int, float], Tuple[str, float]] = {}
        pid_to_app: Dict[int, str] = {}
        app_cpu_deltas: Dict[str, float] = {}

        for proc in psutil.process_iter(["pid", "name", "create_time", "cpu_times"]):
            try:
                info = proc.info
                pid = int(info["pid"])
                if pid == 0:
                    continue
                raw_name = info.get("name") or ""
                c_time = float(info.get("create_time") or 0.0)
                c_times = info.get("cpu_times")
                if c_times is None:
                    continue

                total_proc_cpu = float(getattr(c_times, "user", 0.0)) + float(
                    getattr(c_times, "system", 0.0)
                )
                key = (pid, c_time)
                curr_cpu_times[key] = (raw_name, total_proc_cpu)

                app_label = normalize_app_name(raw_name)
                pid_to_app[pid] = app_label
                self._pid_name_cache[pid] = app_label

                prev = self._prev_cpu_times.get(key)
                if prev is not None:
                    delta_cpu = total_proc_cpu - prev[1]
                    if delta_cpu > 0.0:
                        app_cpu_deltas[app_label] = (
                            app_cpu_deltas.get(app_label, 0.0) + delta_cpu
                        )
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue

        # Prime baseline on first call or after a discarded sleep gap
        is_first_sample = len(self._prev_cpu_times) == 0
        self._prev_cpu_times = curr_cpu_times

        # Sample GPU engine utilization if a discrete GPU is active
        pid_gpu_util = (
            self._gpu_pdh.sample_pid_utilization() if has_active_discrete_gpu else {}
        )

        if delta_seconds <= 0.0 or is_first_sample:
            return []

        # 1. CPU Power Allocation (Idle Floor + Active Proportional + Unattributed Residual)
        effective_cpu_idle_w = min(max(0.0, cpu_watts), max(0.0, cpu_idle_floor_w))
        active_cpu_pool_w = max(0.0, cpu_watts - effective_cpu_idle_w)

        app_cpu_w: Dict[str, float] = {SYSTEM_IDLE_LABEL: effective_cpu_idle_w}
        total_cpu_delta = sum(
            v for k, v in app_cpu_deltas.items() if k != SYSTEM_IDLE_LABEL
        )

        if active_cpu_pool_w > 0.0 and total_cpu_delta > 0.0:
            allocated_cpu = 0.0
            for app_name, c_delta in app_cpu_deltas.items():
                if app_name == SYSTEM_IDLE_LABEL or c_delta <= 0.0:
                    continue
                share_w = active_cpu_pool_w * (c_delta / total_cpu_delta)
                app_cpu_w[app_name] = app_cpu_w.get(app_name, 0.0) + share_w
                allocated_cpu += share_w

            residual_cpu = max(0.0, active_cpu_pool_w - allocated_cpu)
            if residual_cpu > 1e-6:
                app_cpu_w[UNATTRIBUTED_LABEL] = (
                    app_cpu_w.get(UNATTRIBUTED_LABEL, 0.0) + residual_cpu
                )
        elif active_cpu_pool_w > 0.0:
            app_cpu_w[UNATTRIBUTED_LABEL] = (
                app_cpu_w.get(UNATTRIBUTED_LABEL, 0.0) + active_cpu_pool_w
            )

        # 2. GPU Power Allocation (Idle Floor + PDH Engine Share + Unattributed Residual)
        app_gpu_w: Dict[str, float] = {}
        if has_active_discrete_gpu and gpu_watts > 0.0:
            effective_gpu_idle_w = min(gpu_watts, max(0.0, gpu_idle_floor_w))
            active_gpu_pool_w = max(0.0, gpu_watts - effective_gpu_idle_w)
            app_gpu_w[SYSTEM_IDLE_LABEL] = effective_gpu_idle_w

            app_gpu_util: Dict[str, float] = {}
            for pid, util in pid_gpu_util.items():
                if util <= 0.0:
                    continue
                app_name = (
                    pid_to_app.get(pid)
                    or self._pid_name_cache.get(pid)
                    or UNATTRIBUTED_LABEL
                )
                app_gpu_util[app_name] = app_gpu_util.get(app_name, 0.0) + util

            total_gpu_util = sum(app_gpu_util.values())
            if active_gpu_pool_w > 0.0 and total_gpu_util > 0.0:
                allocated_gpu = 0.0
                for app_name, util in app_gpu_util.items():
                    share_w = active_gpu_pool_w * (util / total_gpu_util)
                    app_gpu_w[app_name] = app_gpu_w.get(app_name, 0.0) + share_w
                    allocated_gpu += share_w

                residual_gpu = max(0.0, active_gpu_pool_w - allocated_gpu)
                if residual_gpu > 1e-6:
                    app_gpu_w[UNATTRIBUTED_LABEL] = (
                        app_gpu_w.get(UNATTRIBUTED_LABEL, 0.0) + residual_gpu
                    )
            elif active_gpu_pool_w > 0.0:
                app_gpu_w[UNATTRIBUTED_LABEL] = (
                    app_gpu_w.get(UNATTRIBUTED_LABEL, 0.0) + active_gpu_pool_w
                )

        # 3. Combine into AppEnergySlice list
        all_apps = set(app_cpu_w.keys()) | set(app_gpu_w.keys())
        slices: List[AppEnergySlice] = []
        for app_name in all_apps:
            c_w = app_cpu_w.get(app_name, 0.0)
            g_w = app_gpu_w.get(app_name, 0.0)
            if (c_w + g_w) <= 1e-6:
                continue
            c_kwh = (c_w * delta_seconds) / 3_600_000.0
            g_kwh = (g_w * delta_seconds) / 3_600_000.0
            is_overhead_bucket = app_name in (SYSTEM_IDLE_LABEL, UNATTRIBUTED_LABEL)
            slices.append(
                AppEnergySlice(
                    app_name=app_name,
                    active_seconds=0.0 if is_overhead_bucket else delta_seconds,
                    cpu_watts=c_w,
                    gpu_watts=g_w,
                    cpu_kwh=c_kwh,
                    gpu_kwh=g_kwh,
                    total_kwh=c_kwh + g_kwh,
                )
            )

        slices.sort(key=lambda s: s.total_kwh, reverse=True)
        return slices

    def close(self) -> None:
        self._gpu_pdh.close()