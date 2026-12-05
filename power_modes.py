"""
power_modes.py
Safe Windows CPU & NVIDIA GPU power controls and elevated Task Scheduler startup:
- Modern-Standby-safe (S0ix) Eco / Balanced / Turbo CPU power switcher using
  SCHEME_CURRENT + PROCTHROTTLEMAX (P-cores), PROCTHROTTLEMAX1 (E-cores), and PERFBOOSTMODE
- Snapshots original Windows processor settings into SQLite before modification and
  restores the exact original settings on Balanced mode, normal exit, or crash recovery
- NVIDIA GPU power-limit control via pynvml with hardware min/max constraints,
  permission/unsupported error handling, and exit restoration
- Elevated Windows Task Scheduler registration (schtasks /RL HIGHEST /SC ONLOGON)
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from enum import Enum
from typing import Dict, Optional, Tuple

from config import TASK_SCHEDULER_NAME
from database import PowerDatabase

logger = logging.getLogger(__name__)

try:
    import pynvml
except ImportError:
    pynvml = None  # type: ignore

# Windows Processor Power Management GUIDs
SUB_PROCESSOR_GUID = "54533251-82be-4824-96c1-47b60b740d00"
PROCTHROTTLEMAX_GUID = "bc5038f7-23e0-4960-96da-33abaf5935ec"   # P-cores / Class 0 max %
PROCTHROTTLEMAX1_GUID = "bc5038f7-23e0-4960-96da-33abaf5935ed"  # E-cores / Class 1 max %
PERFBOOSTMODE_GUID = "be337238-0d82-4146-a960-4f3749d470c7"     # Processor boost mode

BACKUP_SETTINGS_KEY = "power_plan_dirty_backup"
GPU_LIMIT_BACKUP_KEY = "gpu_power_limit_backup"

AC_INDEX_RE = re.compile(r"Current AC Power Setting Index:\s*0x([0-9a-fA-F]+)")
DC_INDEX_RE = re.compile(r"Current DC Power Setting Index:\s*0x([0-9a-fA-F]+)")


class CpuPowerMode(str, Enum):
    ECO = "ECO"
    BALANCED = "BALANCED"
    TURBO = "TURBO"


@dataclass
class GpuPowerLimitCapabilities:
    supported: bool
    min_watts: float = 0.0
    max_watts: float = 0.0
    default_watts: float = 0.0
    current_watts: float = 0.0
    error_reason: Optional[str] = None


def _run_hidden_cmd(args: list[str]) -> Tuple[int, str, str]:
    """Execute a Windows CLI utility without flashing a console window."""
    if os.name != "nt":
        return 1, "", "Non-Windows OS"
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = 0  # SW_HIDE
    proc = subprocess.run(
        args,
        capture_output=True,
        text=True,
        startupinfo=startupinfo,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        timeout=10,
    )
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def query_processor_setting_indices(setting_guid: str) -> Optional[Tuple[int, int]]:
    """
    Query (ac_value, dc_value) integer indices for a SUB_PROCESSOR setting on SCHEME_CURRENT.
    Returns None if the setting is not supported on this CPU/OS.
    """
    rc, out, _ = _run_hidden_cmd(
        ["powercfg", "/query", "SCHEME_CURRENT", SUB_PROCESSOR_GUID, setting_guid]
    )
    if rc != 0 or not out:
        return None
    ac_match = AC_INDEX_RE.search(out)
    dc_match = DC_INDEX_RE.search(out)
    if not ac_match or not dc_match:
        return None
    return int(ac_match.group(1), 16), int(dc_match.group(1), 16)


def set_processor_setting_indices(
    setting_guid: str, ac_val: int, dc_val: int
) -> bool:
    """Apply AC and DC values to SCHEME_CURRENT for a SUB_PROCESSOR setting."""
    rc_ac, _, _ = _run_hidden_cmd(
        [
            "powercfg",
            "/setacvalueindex",
            "SCHEME_CURRENT",
            SUB_PROCESSOR_GUID,
            setting_guid,
            str(int(ac_val)),
        ]
    )
    rc_dc, _, _ = _run_hidden_cmd(
        [
            "powercfg",
            "/setdcvalueindex",
            "SCHEME_CURRENT",
            SUB_PROCESSOR_GUID,
            setting_guid,
            str(int(dc_val)),
        ]
    )
    return rc_ac == 0 and rc_dc == 0


class PowerModeController:
    """
    Manages safe CPU power mode transitions (Eco / Balanced / Turbo),
    NVIDIA GPU power limit control, and elevated Windows startup task registration.
    """

    def __init__(self, db: PowerDatabase) -> None:
        self._db = db
        self._active_mode = CpuPowerMode.BALANCED
        self._original_cpu_snapshot: Optional[Dict[str, Tuple[int, int]]] = None
        self._original_gpu_limit_mw: Optional[int] = None

    @property
    def active_mode(self) -> CpuPowerMode:
        return self._active_mode

    def initialize_and_recover(self) -> None:
        """
        On startup, restore any dirty power-plan or GPU-limit backup left behind
        by an unexpected power cut or crash, then capture a fresh baseline snapshot.
        """
        dirty_cpu = self._db.get_setting(BACKUP_SETTINGS_KEY)
        if isinstance(dirty_cpu, dict) and dirty_cpu:
            logger.info("Restoring previous CPU power settings after unclean shutdown.")
            self._apply_snapshot_dict(dirty_cpu)
            self._db.delete_setting(BACKUP_SETTINGS_KEY)

        dirty_gpu_mw = self._db.get_setting(GPU_LIMIT_BACKUP_KEY)
        if isinstance(dirty_gpu_mw, int) and dirty_gpu_mw > 0:
            logger.info("Restoring previous GPU power limit after unclean shutdown.")
            self._set_nvml_limit_mw(dirty_gpu_mw)
            self._db.delete_setting(GPU_LIMIT_BACKUP_KEY)

        self._original_cpu_snapshot = self._capture_current_cpu_snapshot()
        self._active_mode = CpuPowerMode.BALANCED

    def _capture_current_cpu_snapshot(self) -> Dict[str, Tuple[int, int]]:
        snapshot: Dict[str, Tuple[int, int]] = {}
        for guid in (PROCTHROTTLEMAX_GUID, PROCTHROTTLEMAX1_GUID, PERFBOOSTMODE_GUID):
            vals = query_processor_setting_indices(guid)
            if vals is not None:
                snapshot[guid] = vals
        return snapshot

    def _apply_snapshot_dict(self, snapshot: Dict[str, Any]) -> bool:
        all_ok = True
        for guid, pair in snapshot.items():
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                continue
            ok = set_processor_setting_indices(guid, int(pair[0]), int(pair[1]))
            all_ok = all_ok and ok
        _run_hidden_cmd(["powercfg", "/setactive", "SCHEME_CURRENT"])
        return all_ok

    def apply_cpu_mode(self, mode: CpuPowerMode) -> Tuple[bool, str]:
        """
        Switch CPU power behavior on SCHEME_CURRENT without breaking Modern Standby:
        - BALANCED: Restores exact pre-app Windows processor snapshot.
        - ECO: Caps P-cores & E-cores at 70% AC / 50% DC and disables boost (PERFBOOSTMODE=0).
        - TURBO: Sets 100% max processor state and Aggressive boost (PERFBOOSTMODE=2).
        """
        if os.name != "nt":
            self._active_mode = mode
            return True, f"Simulated {mode.value} on non-Windows host"

        if self._original_cpu_snapshot is None:
            self._original_cpu_snapshot = self._capture_current_cpu_snapshot()

        if mode == CpuPowerMode.BALANCED:
            if self._original_cpu_snapshot:
                ok = self._apply_snapshot_dict(self._original_cpu_snapshot)
            else:
                ok = set_processor_setting_indices(PROCTHROTTLEMAX_GUID, 100, 100)
                _run_hidden_cmd(["powercfg", "/setactive", "SCHEME_CURRENT"])
            self._db.delete_setting(BACKUP_SETTINGS_KEY)
            self._active_mode = CpuPowerMode.BALANCED
            return (
                ok,
                "Balanced mode active (original Windows processor settings restored)."
                if ok
                else "Failed to restore some processor settings.",
            )

        # Persist original snapshot in SQLite before modifying indices
        if self._original_cpu_snapshot:
            serializable = {
                k: [v[0], v[1]] for k, v in self._original_cpu_snapshot.items()
            }
            self._db.set_setting(BACKUP_SETTINGS_KEY, serializable)

        if mode == CpuPowerMode.ECO:
            ok1 = set_processor_setting_indices(PROCTHROTTLEMAX_GUID, 70, 50)
            # PROCTHROTTLEMAX1 exists on hybrid CPUs (e.g., i9-14900K P+E cores); ignore if absent
            if PROCTHROTTLEMAX1_GUID in (self._original_cpu_snapshot or {}):
                set_processor_setting_indices(PROCTHROTTLEMAX1_GUID, 70, 50)
            if PERFBOOSTMODE_GUID in (self._original_cpu_snapshot or {}):
                set_processor_setting_indices(PERFBOOSTMODE_GUID, 0, 0)
            rc, _, _ = _run_hidden_cmd(["powercfg", "/setactive", "SCHEME_CURRENT"])
            success = ok1 and (rc == 0)
            if success:
                self._active_mode = CpuPowerMode.ECO
                return True, "Eco mode active (70% AC / 50% DC cap, boost disabled)."
            return False, "Could not apply Eco mode (Administrator privileges required)."

        if mode == CpuPowerMode.TURBO:
            ok1 = set_processor_setting_indices(PROCTHROTTLEMAX_GUID, 100, 100)
            if PROCTHROTTLEMAX1_GUID in (self._original_cpu_snapshot or {}):
                set_processor_setting_indices(PROCTHROTTLEMAX1_GUID, 100, 100)
            if PERFBOOSTMODE_GUID in (self._original_cpu_snapshot or {}):
                orig_dc_boost = self._original_cpu_snapshot[PERFBOOSTMODE_GUID][1]
                set_processor_setting_indices(PERFBOOSTMODE_GUID, 2, orig_dc_boost)
            rc, _, _ = _run_hidden_cmd(["powercfg", "/setactive", "SCHEME_CURRENT"])
            success = ok1 and (rc == 0)
            if success:
                self._active_mode = CpuPowerMode.TURBO
                return True, "Turbo mode active (100% processor state, aggressive boost)."
            return False, "Could not apply Turbo mode (Administrator privileges required)."

        return False, "Unknown CPU power mode."

    # -----------------------------------------------------------------------
    # NVIDIA GPU Power-Limit Control (pynvml)
    # -----------------------------------------------------------------------

    def get_gpu_power_limit_capabilities(self) -> GpuPowerLimitCapabilities:
        """Query NVML power-limit range and current setting safely."""
        if pynvml is None:
            return GpuPowerLimitCapabilities(
                supported=False, error_reason="pynvml not installed"
            )
        try:
            pynvml.nvmlInit()
            try:
                if pynvml.nvmlDeviceGetCount() < 1:
                    return GpuPowerLimitCapabilities(
                        supported=False, error_reason="No NVIDIA GPU detected"
                    )
                handle = pynvml.nvmlDeviceGetHandleByIndex(0)
                min_mw, max_mw = pynvml.nvmlDeviceGetPowerManagementLimitConstraints(
                    handle
                )
                default_mw = pynvml.nvmlDeviceGetPowerManagementDefaultLimit(handle)
                current_mw = pynvml.nvmlDeviceGetPowerManagementLimit(handle)
                return GpuPowerLimitCapabilities(
                    supported=bool(max_mw > min_mw > 0),
                    min_watts=round(min_mw / 1000.0, 1),
                    max_watts=round(max_mw / 1000.0, 1),
                    default_watts=round(default_mw / 1000.0, 1),
                    current_watts=round(current_mw / 1000.0, 1),
                )
            finally:
                pynvml.nvmlShutdown()
        except Exception as exc:
            return GpuPowerLimitCapabilities(supported=False, error_reason=str(exc))

    def _set_nvml_limit_mw(self, target_mw: int) -> Tuple[bool, str]:
        if pynvml is None:
            return False, "pynvml unavailable"
        try:
            pynvml.nvmlInit()
            try:
                handle = pynvml.nvmlDeviceGetHandleByIndex(0)
                min_mw, max_mw = pynvml.nvmlDeviceGetPowerManagementLimitConstraints(
                    handle
                )
                clamped_mw = max(int(min_mw), min(int(max_mw), int(target_mw)))
                if self._original_gpu_limit_mw is None:
                    curr_mw = int(pynvml.nvmlDeviceGetPowerManagementLimit(handle))
                    self._original_gpu_limit_mw = curr_mw
                    self._db.set_setting(GPU_LIMIT_BACKUP_KEY, curr_mw)
                pynvml.nvmlDeviceSetPowerManagementLimit(handle, clamped_mw)
                return True, f"GPU power limit set to {clamped_mw / 1000.0:.0f} W."
            finally:
                pynvml.nvmlShutdown()
        except Exception as exc:
            err_name = type(exc).__name__
            if "NoPermission" in err_name:
                return False, "GPU power limit requires Administrator privileges."
            if "NotSupported" in err_name:
                return False, "This GPU does not support software power limiting."
            return False, f"Failed to set GPU power limit: {exc}"

    def set_gpu_power_limit_watts(self, watts: float) -> Tuple[bool, str]:
        return self._set_nvml_limit_mw(int(round(watts * 1000.0)))

    def restore_original_settings(self) -> None:
        """Restore both CPU power settings and GPU power limit on exit."""
        try:
            if self._active_mode != CpuPowerMode.BALANCED or self._db.get_setting(
                BACKUP_SETTINGS_KEY
            ):
                self.apply_cpu_mode(CpuPowerMode.BALANCED)
        except Exception as exc:
            logger.debug("Error restoring CPU power settings on exit: %s", exc)

        try:
            if self._original_gpu_limit_mw is not None:
                self._set_nvml_limit_mw(self._original_gpu_limit_mw)
                self._original_gpu_limit_mw = None
                self._db.delete_setting(GPU_LIMIT_BACKUP_KEY)
        except Exception as exc:
            logger.debug("Error restoring GPU power limit on exit: %s", exc)


# ---------------------------------------------------------------------------
# Elevated Windows Task Scheduler Startup Helper
# ---------------------------------------------------------------------------


def is_startup_task_enabled() -> bool:
    """Return True if the elevated logon task exists in Windows Task Scheduler."""
    if os.name != "nt":
        return False
    rc, _, _ = _run_hidden_cmd(["schtasks", "/Query", "/TN", TASK_SCHEDULER_NAME])
    return rc == 0


def set_startup_task_enabled(
    enabled: bool, target_executable: Optional[str] = None
) -> Tuple[bool, str]:
    """
    Create or delete an elevated Windows Task Scheduler task (/RL HIGHEST /SC ONLOGON)
    so the interactive GUI launches at user logon without UAC prompts.
    """
    if os.name != "nt":
        return False, "Task Scheduler is only available on Windows."

    if not enabled:
        if not is_startup_task_enabled():
            return True, "Startup task already disabled."
        rc, _, err = _run_hidden_cmd(
            ["schtasks", "/Delete", "/F", "/TN", TASK_SCHEDULER_NAME]
        )
        if rc == 0:
            return True, "Removed Windows startup task."
        return False, f"Failed to remove startup task: {err.strip()}"

    if target_executable:
        tr_cmd = f'"{target_executable}"'
    elif getattr(sys, "frozen", False):
        tr_cmd = f'"{sys.executable}"'
    else:
        main_script = os.path.abspath(sys.argv[0])
        tr_cmd = f'"{sys.executable}" "{main_script}"'

    rc, _, err = _run_hidden_cmd(
        [
            "schtasks",
            "/Create",
            "/F",
            "/RL",
            "HIGHEST",
            "/SC",
            "ONLOGON",
            "/TN",
            TASK_SCHEDULER_NAME,
            "/TR",
            tr_cmd,
        ]
    )
    if rc == 0:
        return True, "Enabled silent elevated startup at Windows logon."
    return False, f"Failed to register startup task (run as Admin): {err.strip()}"