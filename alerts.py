"""
alerts.py
UAC-safe Windows 10/11 notification and cooldown manager:
- Uses QSystemTrayIcon.showMessage() as the primary alert backend so notifications
  work reliably even when the app runs elevated (/RL HIGHEST).
- Optionally invokes winotify only when running unelevated (IsUserAnAdmin() == 0).
- Evaluates Runaway Load, Daily Budget Exceeded, and Desktop PSU Headroom alerts
  with independent per-alert cooldown timers.
"""

from __future__ import annotations

import ctypes
import logging
import os
import time
from typing import Dict, List, Optional

from PySide6.QtWidgets import QSystemTrayIcon

from config import APP_NAME, CalibrationSettings, FormFactor
from process_tracker import AppEnergySlice, SYSTEM_IDLE_LABEL, UNATTRIBUTED_LABEL
from telemetry import TelemetrySnapshot

logger = logging.getLogger(__name__)

try:
    from winotify import Notification, audio
except ImportError:
    Notification = None  # type: ignore
    audio = None  # type: ignore


def is_process_elevated() -> bool:
    """Return True if running with Windows Administrator privileges."""
    if os.name != "nt":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


class AlertManager:
    """
    Evaluates sustained power, daily budget, and PSU headroom conditions
    against user thresholds with anti-spam cooldowns.
    """

    def __init__(self, tray_icon: QSystemTrayIcon) -> None:
        self._tray_icon = tray_icon
        self._elevated = is_process_elevated()
        self._last_fired_mono: Dict[str, float] = {}

        # Sustained condition accumulators (seconds)
        self._runaway_sustained_sec: float = 0.0
        self._psu_sustained_sec: float = 0.0

        # Track IST date so Daily Budget alert fires once per day when crossed
        self._budget_alerted_date: Optional[str] = None

    def reset_sustained_counters(self) -> None:
        self._runaway_sustained_sec = 0.0
        self._psu_sustained_sec = 0.0

    def _can_fire(self, alert_key: str, cooldown_minutes: int) -> bool:
        now = time.monotonic()
        last = self._last_fired_mono.get(alert_key)
        if last is None:
            return True
        return (now - last) >= (max(1, cooldown_minutes) * 60.0)

    def _mark_fired(self, alert_key: str) -> None:
        self._last_fired_mono[alert_key] = time.monotonic()

    def send_notification(
        self,
        title: str,
        message: str,
        icon: QSystemTrayIcon.MessageIcon = QSystemTrayIcon.MessageIcon.Warning,
    ) -> None:
        """
        Display a Windows notification safely under both standard and elevated tokens.
        """
        # Prefer winotify only when unelevated (WinRT toasts fail with E_ACCESSDENIED as Admin)
        if not self._elevated and Notification is not None and os.name == "nt":
            try:
                toast = Notification(
                    app_id=APP_NAME,
                    title=title,
                    msg=message,
                    duration="short",
                )
                if audio is not None:
                    toast.set_audio(audio.Default, loop=False)
                toast.show()
                return
            except Exception as exc:
                logger.debug("winotify fallback to tray balloon: %s", exc)

        try:
            if self._tray_icon.supportsMessages():
                self._tray_icon.showMessage(title, message, icon, 7000)
        except Exception as exc:
            logger.debug("Tray notification failed: %s", exc)

    def evaluate(
        self,
        snapshot: TelemetrySnapshot,
        today_cost_inr: float,
        settings: CalibrationSettings,
    ) -> None:
        """Check all configured alert conditions on each 2-second telemetry tick."""
        dt = max(0.0, snapshot.delta_seconds)
        if dt <= 0.0:
            return

        date_str = snapshot.timestamp_ist.strftime("%Y-%m-%d")

        # 1. Runaway Sustained Power Load Alert
        threshold_w = (
            settings.runaway_threshold_desktop_w
            if snapshot.form_factor == FormFactor.DESKTOP
            else settings.runaway_threshold_laptop_w
        )
        if snapshot.wall_watts >= threshold_w > 0.0:
            self._runaway_sustained_sec += dt
            required_sec = max(1, settings.runaway_duration_minutes) * 60.0
            if self._runaway_sustained_sec >= required_sec and self._can_fire(
                "runaway_load", settings.alert_cooldown_minutes
            ):
                top_app = self._find_top_active_app(snapshot.per_app_allocations)
                app_note = f" Top process: {top_app}." if top_app else ""
                self.send_notification(
                    title=f"High PC Power Draw ({snapshot.wall_watts:.0f}W)",
                    message=(
                        f"Wall draw has stayed above {threshold_w:.0f}W for "
                        f"{settings.runaway_duration_minutes} min.{app_note}"
                    ),
                )
                self._mark_fired("runaway_load")
                self._runaway_sustained_sec = 0.0
        else:
            self._runaway_sustained_sec = max(0.0, self._runaway_sustained_sec - dt)

        # 2. Daily Budget Exceeded Alert (fires once per IST day when threshold crossed)
        if settings.daily_budget_inr > 0.0 and today_cost_inr >= settings.daily_budget_inr:
            if self._budget_alerted_date != date_str:
                self._budget_alerted_date = date_str
                self.send_notification(
                    title="Daily Electricity Budget Reached",
                    message=(
                        f"Today's estimated PC electricity cost is ₹{today_cost_inr:.2f} "
                        f"(budget limit: ₹{settings.daily_budget_inr:.2f})."
                    ),
                )

        # 3. Desktop DC PSU Headroom Warning
        if (
            snapshot.form_factor == FormFactor.DESKTOP
            and snapshot.psu_headroom_pct is not None
            and snapshot.psu_headroom_pct >= settings.psu_headroom_warn_pct
        ):
            self._psu_sustained_sec += dt
            if self._psu_sustained_sec >= settings.psu_headroom_duration_sec and self._can_fire(
                "psu_headroom", settings.alert_cooldown_minutes
            ):
                self.send_notification(
                    title=f"PSU Load Warning ({snapshot.psu_headroom_pct:.0f}%)",
                    message=(
                        f"Estimated internal DC load ({snapshot.internal_dc_watts:.0f}W) "
                        f"exceeds {settings.psu_headroom_warn_pct:.0f}% of rated PSU capacity."
                    ),
                )
                self._mark_fired("psu_headroom")
                self._psu_sustained_sec = 0.0
        else:
            self._psu_sustained_sec = max(0.0, self._psu_sustained_sec - dt)

    @staticmethod
    def _find_top_active_app(allocations: List[AppEnergySlice]) -> Optional[str]:
        for item in allocations:
            if item.app_name not in (SYSTEM_IDLE_LABEL, UNATTRIBUTED_LABEL):
                return f"{item.app_name} ({item.cpu_watts + item.gpu_watts:.0f}W)"
        return None