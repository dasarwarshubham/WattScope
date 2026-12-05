"""
main.py
Application entrypoint for PC Power Tracker:
- Enforces single-instance lock via Windows named mutex (CreateMutex) and brings
  existing window to focus if launched twice
- Installs Win32 native event filter for:
  * WM_POWERBROADCAST (PBT_APMSUSPEND / PBT_APMRESUMEAUTOMATIC / PBT_POWERSETTINGCHANGE)
  * GUID_SESSION_DISPLAY_STATUS (interactive session screen off/on -> 0.5W monitor standby)
  * WM_DISPLAYCHANGE (hot-plug monitor rescan)
  * WM_QUERYENDSESSION (graceful SQLite flush & power-mode restoration on OS shutdown)
- Wires TelemetryWorker QThread, PowerDatabase, TrayManager, AlertManager, and
  MainDashboardWindow with clean atexit recovery guarantees.
"""

from __future__ import annotations

import atexit
import ctypes
import ctypes.wintypes as wintypes
import logging
import os
import sys
import uuid
from typing import Optional

from PySide6.QtGui import QIcon
from config import get_bundle_dir

from PySide6.QtCore import QAbstractNativeEventFilter, QByteArray, QThread
from PySide6.QtWidgets import QApplication

from alerts import AlertManager
from billing_engine import calculate_maharashtra_bill, project_month_end_bill
from config import (
    APP_NAME,
    APP_VERSION,
    CalibrationSettings,
    GUID_SESSION_DISPLAY_STATUS,
    LOCAL_TZ,
    MUTEX_NAME,
    TariffProfile,
    UTC_TZ,
    get_app_data_dir,
)
from dashboard_ui import MainDashboardWindow
from database import PowerDatabase
from power_modes import PowerModeController
from telemetry import TelemetrySnapshot, TelemetryWorker
from tray_ui import TrayManager

# Configure file + console logging in %APPDATA%\PCPowerTracker
_log_path = get_app_data_dir() / "pc_power_tracker.log"
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.FileHandler(_log_path, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger(__name__)

# Win32 Window Message & Power Broadcast Constants
WM_QUERYENDSESSION = 0x0011
WM_DISPLAYCHANGE = 0x007E
WM_POWERBROADCAST = 0x0218

PBT_APMSUSPEND = 0x0004
PBT_APMRESUMESUSPEND = 0x0007
PBT_APMRESUMEAUTOMATIC = 0x0012
PBT_POWERSETTINGCHANGE = 0x8013

ERROR_ALREADY_EXISTS = 183
SW_RESTORE = 9


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _POWERBROADCAST_SETTING(ctypes.Structure):
    _fields_ = [
        ("PowerSetting", _GUID),
        ("DataLength", wintypes.DWORD),
        ("Data", ctypes.c_ubyte * 4),
    ]


def _uuid_to_win32_guid(guid_str: str) -> _GUID:
    u = uuid.UUID(guid_str)
    g = _GUID()
    g.Data1 = u.time_low
    g.Data2 = u.time_mid
    g.Data3 = u.time_hi_version
    for i, b in enumerate(u.bytes[8:]):
        g.Data4[i] = b
    return g


def _guid_equals(g1: _GUID, g2: _GUID) -> bool:
    return (
        g1.Data1 == g2.Data1
        and g1.Data2 == g2.Data2
        and g1.Data3 == g2.Data3
        and bytes(g1.Data4) == bytes(g2.Data4)
    )


class SingleInstanceGuard:
    """Windows named mutex preventing concurrent database locks."""

    def __init__(self, mutex_name: str = MUTEX_NAME) -> None:
        self._handle = None
        self.already_running = False
        if os.name == "nt":
            try:
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel32.CreateMutexW.restype = ctypes.c_void_p
                self._handle = kernel32.CreateMutexW(None, False, mutex_name)
                if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
                    self.already_running = True
            except Exception as exc:
                logger.debug("Mutex check failed: %s", exc)

    def focus_existing_window(self, window_title: str) -> None:
        if os.name != "nt":
            return
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            hwnd = user32.FindWindowW(None, window_title)
            if hwnd:
                user32.ShowWindow(hwnd, SW_RESTORE)
                user32.SetForegroundWindow(hwnd)
        except Exception:
            pass

    def release(self) -> None:
        if os.name == "nt" and self._handle:
            try:
                ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(self._handle))
            except Exception:
                pass
            self._handle = None


class Win32PowerEventFilter(QAbstractNativeEventFilter):
    """
    Intercepts native Windows messages for sleep/resume, interactive session display
    power state (GUID_SESSION_DISPLAY_STATUS), monitor hot-plug, and OS shutdown.
    """

    def __init__(self, worker: TelemetryWorker, on_os_shutdown) -> None:
        super().__init__()
        self._worker = worker
        self._on_os_shutdown = on_os_shutdown
        self._session_display_guid = _uuid_to_win32_guid(GUID_SESSION_DISPLAY_STATUS)

    def nativeEventFilter(self, event_type: QByteArray | bytes, message: int):
        if os.name != "nt":
            return False, 0

        try:
            msg = wintypes.MSG.from_address(int(message))
        except Exception:
            return False, 0

        if msg.message == WM_QUERYENDSESSION:
            logger.info("Received WM_QUERYENDSESSION — flushing database and restoring power plan.")
            self._on_os_shutdown()
            return False, 0

        if msg.message == WM_DISPLAYCHANGE:
            self._worker.request_monitor_rescan()
            return False, 0

        if msg.message == WM_POWERBROADCAST:
            wparam = int(msg.wParam)
            if wparam == PBT_APMSUSPEND:
                logger.info("System suspending (PBT_APMSUSPEND).")
                self._worker.handle_system_suspend()
                self._on_os_shutdown(flush_only=True)
            elif wparam in (PBT_APMRESUMEAUTOMATIC, PBT_APMRESUMESUSPEND):
                logger.info("System resumed from sleep/hibernation.")
                self._worker.handle_system_resume()
            elif wparam == PBT_POWERSETTINGCHANGE and msg.lParam:
                try:
                    pbs = _POWERBROADCAST_SETTING.from_address(int(msg.lParam))
                    if _guid_equals(pbs.PowerSetting, self._session_display_guid):
                        # 0 = Display Off, 1 = Display On, 2 = Dimmed
                        display_state = int(pbs.Data[0])
                        self._worker.set_display_asleep(display_state == 0)
                except Exception as exc:
                    logger.debug("Failed to parse PBT_POWERSETTINGCHANGE: %s", exc)

        return False, 0


class PowerTrackerApplication:
    """Top-level application coordinator binding worker thread, DB, UI, and alerts."""

    def __init__(self, qt_app: QApplication) -> None:
        self._app = qt_app
        self._app.setQuitOnLastWindowClosed(False)

        self._db = PowerDatabase()
        self._db.prune_old_minute_data()

        self._settings: CalibrationSettings = self._db.load_calibration_settings()
        self._tariff: TariffProfile = self._db.load_tariff_profile()

        self._power_ctrl = PowerModeController(self._db)
        self._power_ctrl.initialize_and_recover()

        # Background Telemetry QThread
        self._worker_thread = QThread()
        self._worker = TelemetryWorker(
            initial_settings=self._settings,
            reset_day=self._tariff.billing_reset_day,
        )
        self._worker.moveToThread(self._worker_thread)
        self._worker_thread.started.connect(self._worker.start_loop)
        self._worker.snapshot_ready.connect(self._on_snapshot_ready)

        # UI Components
        self._dashboard = MainDashboardWindow(
            db=self._db,
            power_controller=self._power_ctrl,
            initial_settings=self._settings,
            initial_tariff=self._tariff,
        )
        self._dashboard.settings_updated.connect(self._on_settings_updated)
        self._dashboard.rescan_hardware_requested.connect(
            self._worker.request_monitor_rescan
        )

        self._tray = TrayManager(
            db=self._db,
            power_controller=self._power_ctrl,
            initial_settings=self._settings,
            on_open_dashboard=self._show_dashboard,
            on_quit=self.shutdown,
        )
        self._alerts = AlertManager(self._tray.tray_icon)

        # Native Win32 Event Filter & Display Power Notification Registration
        self._power_notify_handle = None
        self._event_filter = Win32PowerEventFilter(
            worker=self._worker,
            on_os_shutdown=self._handle_os_shutdown,
        )
        self._app.installNativeEventFilter(self._event_filter)
        self._register_session_display_notification()

        self._shutting_down = False
        atexit.register(self._atexit_cleanup)

    def _register_session_display_notification(self) -> None:
        if os.name != "nt":
            return
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.RegisterPowerSettingNotification.restype = ctypes.c_void_p
            hwnd = int(self._dashboard.winId())
            guid = _uuid_to_win32_guid(GUID_SESSION_DISPLAY_STATUS)
            self._power_notify_handle = user32.RegisterPowerSettingNotification(
                ctypes.c_void_p(hwnd),
                ctypes.byref(guid),
                0,  # DEVICE_NOTIFY_WINDOW_HANDLE
            )
        except Exception as exc:
            logger.debug("RegisterPowerSettingNotification failed: %s", exc)

    def start(self, start_minimized: bool = False) -> None:
        self._worker_thread.start()
        if not start_minimized:
            self._dashboard.show()

    def _show_dashboard(self) -> None:
        self._dashboard.showNormal()
        self._dashboard.raise_()
        self._dashboard.activateWindow()

    def _on_settings_updated(
        self, new_settings: CalibrationSettings, new_tariff: TariffProfile
    ) -> None:
        self._settings = new_settings
        self._tariff = new_tariff
        self._worker.update_settings(new_settings, new_tariff.billing_reset_day)
        self._tray.apply_settings(new_settings)

    def _on_snapshot_ready(self, snapshot: TelemetrySnapshot) -> None:
        if self._shutting_down:
            return

        self._db.record_snapshot(snapshot)

        today_str = snapshot.timestamp_ist.strftime("%Y-%m-%d")
        today_summary = self._db.get_daily_summary(today_str)
        cycle_usage = self._db.get_billing_cycle_usage(
            reference_ist=snapshot.timestamp_ist,
            reset_day=self._tariff.billing_reset_day,
        )

        today_bill = calculate_maharashtra_bill(
            pc_kwh=float(today_summary.get("ac_kwh_total", 0.0)),
            pc_solar_kwh=float(today_summary.get("ac_kwh_solar", 0.0)),
            profile=self._tariff,
            current_wall_watts=snapshot.wall_watts,
            prorate_fixed_days=1.0 / max(1, int(cycle_usage.get("total_cycle_days", 30))),
        )

        proj_bill = project_month_end_bill(
            cycle_kwh=float(cycle_usage.get("ac_kwh_total", 0.0)),
            cycle_solar_kwh=float(cycle_usage.get("ac_kwh_solar", 0.0)),
            elapsed_days=float(cycle_usage.get("elapsed_days", 1.0)),
            total_cycle_days=int(cycle_usage.get("total_cycle_days", 30)),
            profile=self._tariff,
        )

        today_cost_for_alert = (
            today_bill.marginal_total_inr
            if today_bill.household_baseline_kwh > 0.0
            else today_bill.standalone_total_inr
        )
        self._alerts.evaluate(snapshot, today_cost_for_alert, self._settings)

        self._tray.update_from_snapshot(
            snapshot=snapshot,
            today_bill=today_bill,
            cycle_usage=cycle_usage,
            projected_bill=proj_bill,
            settings=self._settings,
        )
        self._dashboard.update_from_snapshot(
            snapshot=snapshot,
            today_bill=today_bill,
            cycle_usage=cycle_usage,
            projected_bill=proj_bill,
            settings=self._settings,
        )

    def _handle_os_shutdown(self, flush_only: bool = False) -> None:
        try:
            self._db.flush()
        except Exception:
            pass
        if not flush_only:
            self._power_ctrl.restore_original_settings()

    def _atexit_cleanup(self) -> None:
        try:
            self._power_ctrl.restore_original_settings()
        except Exception:
            pass
        try:
            self._db.close()
        except Exception:
            pass

    def shutdown(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        logger.info("Shutting down %s...", APP_NAME)

        self._worker.stop()
        self._worker_thread.quit()
        self._worker_thread.wait(3000)

        if os.name == "nt" and self._power_notify_handle:
            try:
                ctypes.WinDLL("user32").UnregisterPowerSettingNotification(
                    ctypes.c_void_p(self._power_notify_handle)
                )
            except Exception:
                pass
            self._power_notify_handle = None

        self._power_ctrl.restore_original_settings()
        self._tray.hide_all()
        self._dashboard.hide()
        self._db.close()
        self._app.quit()


def main() -> int:
    window_title = f"{APP_NAME} v{APP_VERSION} — Maharashtra Energy & Hardware Monitor"
    guard = SingleInstanceGuard()
    if guard.already_running:
        guard.focus_existing_window(window_title)
        return 0

    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(APP_VERSION)

    icon_path = get_bundle_dir() / "app.ico"
    if icon_path.exists():
        app.setWindowIcon(QIcon(str(icon_path)))

    start_minimized = "--minimized" in sys.argv
    controller = PowerTrackerApplication(app)
    controller.start(start_minimized=start_minimized)

    exit_code = app.exec()
    guard.release()
    return exit_code


if __name__ == "__main__":
    sys.exit(main())