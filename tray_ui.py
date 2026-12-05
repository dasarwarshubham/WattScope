"""
tray_ui.py
Windows Taskbar live wattage readout & System Tray quick flyout:
- Dynamic high-DPI QSystemTrayIcon renderer displaying color-coded numeric wattage (with frame caching)
- Toggleable Floating Taskbar Mini-Pill (always-on-top draggable pill for Win 11)
- Single-click System Tray Quick Flyout card with:
  - Power source & provenance badge (Sensor-Derived vs. TDP-Estimated)
  - Live Watts breakdown (CPU, GPU or N/A, Battery Rate, Ext. Monitors, Overhead/Loss)
  - PSU Headroom % bar (Desktop) or Battery Charge & Health % bar (Laptop)
  - Today's kWh & ₹, plus Current Billing Cycle kWh & Projected Month-End Bill ₹
  - Embedded Eco / Balanced / Turbo CPU switcher
  - Auto-revealing NVIDIA GPU Power Cap slider (hidden when no discrete GPU is active)
  - Persistent Session Cost Stopwatch ("Run Meter")
- Right-click Tray Context Menu with one-click Windows Power Plan switcher (powercfg)
"""

from __future__ import annotations

import logging
import re
import subprocess
import sys
from typing import Dict, Optional, Tuple

from PySide6.QtCore import QPoint, QRect, Qt, Signal
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QColor,
    QCursor,
    QFont,
    QGuiApplication,
    QIcon,
    QMouseEvent,
    QPainter,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMenu,
    QProgressBar,
    QPushButton,
    QSlider,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from billing_engine import BillCalculationResult, ProjectedBillResult
from config import (
    APP_NAME,
    CalibrationSettings,
    FormFactor,
    GpuTelemetryState,
    PowerSourceState,
    TelemetryMode,
)
from database import PowerDatabase, SessionStopwatchState
from power_modes import CpuPowerMode, GpuPowerLimitCapabilities, PowerModeController
from telemetry import TelemetrySnapshot

logger = logging.getLogger(__name__)

# Frame cache for dynamic tray icon rendering: key=(label, bg_hex) -> QIcon
_TRAY_ICON_CACHE: Dict[Tuple[str, str], QIcon] = {}


def _tier_color_hex(
    wall_watts: float, form_factor: FormFactor, settings: CalibrationSettings
) -> str:
    if form_factor == FormFactor.LAPTOP:
        green_max = settings.laptop_green_max_w
        amber_max = settings.laptop_amber_max_w
    else:
        green_max = settings.desktop_green_max_w
        amber_max = settings.desktop_amber_max_w

    if wall_watts <= green_max:
        return "#16A34A"  # Emerald Green
    if wall_watts <= amber_max:
        return "#D97706"  # Warm Amber
    return "#DC2626"      # Crimson Red


def render_wattage_tray_icon(
    wall_watts: float, form_factor: FormFactor, settings: CalibrationSettings
) -> QIcon:
    """
    Render a crisp 64x64 high-DPI dynamic tray icon displaying live numeric wattage.
    Caches rendered QIcons by (label, bg_hex) to avoid redundant QPainter redraws on steady load.
    """
    bg_hex = _tier_color_hex(wall_watts, form_factor, settings)
    rounded_w = int(round(max(0.0, wall_watts)))

    if rounded_w >= 1000:
        label = f"{rounded_w / 1000.0:.1f}k"
        font_pt = 19
        show_unit_subtext = False
    elif rounded_w >= 100:
        label = f"{rounded_w}"
        font_pt = 25
        show_unit_subtext = True
    else:
        label = f"{rounded_w}W"
        font_pt = 21
        show_unit_subtext = False

    cache_key = (label, bg_hex)
    cached = _TRAY_ICON_CACHE.get(cache_key)
    if cached is not None:
        return cached

    size = 64
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)

    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

    painter.setBrush(QColor(bg_hex))
    painter.setPen(QPen(QColor("#FFFFFF"), 2))
    painter.drawRoundedRect(QRect(2, 4, size - 4, size - 8), 14, 14)

    font = QFont("Segoe UI", font_pt, QFont.Weight.Bold)
    font.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
    painter.setFont(font)
    painter.setPen(QColor("#FFFFFF"))

    if show_unit_subtext:
        # 3-digit wattages (e.g., 145): shift digits slightly up and render subtle "W" footer
        painter.drawText(QRect(0, 1, size, size - 15), Qt.AlignmentFlag.AlignCenter, label)
        unit_font = QFont("Segoe UI", 10, QFont.Weight.DemiBold)
        painter.setFont(unit_font)
        painter.drawText(QRect(0, size - 19, size, 15), Qt.AlignmentFlag.AlignCenter, "W")
    else:
        painter.drawText(QRect(0, 0, size, size), Qt.AlignmentFlag.AlignCenter, label)

    painter.end()

    icon = QIcon(pixmap)
    # Cap cache size conservatively to prevent unbounded memory growth
    if len(_TRAY_ICON_CACHE) >= 256:
        _TRAY_ICON_CACHE.clear()
    _TRAY_ICON_CACHE[cache_key] = icon
    return icon


def format_duration_hms(seconds: float) -> str:
    total_sec = max(0, int(seconds))
    hrs = total_sec // 3600
    mins = (total_sec % 3600) // 60
    secs = total_sec % 60
    return f"{hrs:02d}:{mins:02d}:{secs:02d}"


# ---------------------------------------------------------------------------
# Windows Power Plan Switcher (powercfg wrapper)
# ---------------------------------------------------------------------------


class WindowsPowerPlanManager:
    """Queries and switches active Windows power schemes via powercfg without console flicker."""

    _PLAN_PATTERN = re.compile(
        r"Power Scheme GUID:\s*([0-9a-fA-F-]+)\s*\(([^)]+)\)(\s*\*)?"
    )

    @classmethod
    def list_plans(cls) -> Tuple[Dict[str, str], Optional[str]]:
        """
        Returns (plans_dict, active_guid) where plans_dict maps {guid: friendly_name}.
        Returns ({}, None) on non-Windows platforms or command failure.
        """
        if sys.platform != "win32":
            return {}, None

        try:
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            output = subprocess.check_output(
                ["powercfg", "/list"],
                text=True,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
                timeout=3,
            )
        except (subprocess.SubprocessError, OSError) as exc:
            logger.debug("Failed to query Windows power schemes: %s", exc)
            return {}, None

        plans: Dict[str, str] = {}
        active_guid: Optional[str] = None

        for line in output.splitlines():
            match = cls._PLAN_PATTERN.search(line)
            if match:
                guid, name, is_active = match.groups()
                norm_guid = guid.lower()
                plans[norm_guid] = name.strip()
                if is_active:
                    active_guid = norm_guid

        return plans, active_guid

    @staticmethod
    def set_active_plan(guid: str) -> bool:
        """Activates the given Windows power scheme GUID."""
        if sys.platform != "win32" or not guid:
            return False

        try:
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            subprocess.run(
                ["powercfg", "/setactive", guid],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
                timeout=3,
            )
            return True
        except (subprocess.SubprocessError, OSError) as exc:
            logger.warning("Failed to set Windows power scheme %s: %s", guid, exc)
            return False


# ---------------------------------------------------------------------------
# Floating Taskbar Mini-Pill (Optional Always-On-Top Badge for Windows 11)
# ---------------------------------------------------------------------------


class FloatingMiniPill(QWidget):
    """
    Compact, draggable always-on-top pill showing live wattage and ₹/hr burn rate.
    Single-click toggles the System Tray flyout; double-click opens the Dashboard.
    """

    clicked = Signal()
    double_clicked = Signal()

    def __init__(self) -> None:
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._drag_offset: Optional[QPoint] = None
        self._moved_during_press = False
        self._positioned_initially = False

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        self._container = QFrame()
        self._container.setObjectName("MiniPillFrame")
        self._container.setStyleSheet(
            """
            QFrame#MiniPillFrame {
                background-color: #0F172A;
                border: 1.5px solid #334155;
                border-radius: 14px;
            }
            """
        )
        inner = QHBoxLayout(self._container)
        inner.setContentsMargins(10, 4, 10, 4)
        inner.setSpacing(6)

        self._dot = QLabel("●")
        self._dot.setStyleSheet("color: #16A34A; font-size: 11px; background: transparent;")
        self._text = QLabel("0W • ₹0.00/hr")
        self._text.setStyleSheet(
            "color: #F8FAFC; font-family: 'Segoe UI'; font-size: 11px; "
            "font-weight: 600; background: transparent;"
        )
        inner.addWidget(self._dot)
        inner.addWidget(self._text)
        layout.addWidget(self._container)

    def position_near_tray(self) -> None:
        screen = QGuiApplication.primaryScreen()
        if not screen:
            return
        avail = screen.availableGeometry()
        self.adjustSize()
        x = avail.right() - self.width() - 16
        y = avail.bottom() - self.height() - 10
        self.move(max(avail.left(), x), max(avail.top(), y))
        self._positioned_initially = True

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._positioned_initially:
            self.position_near_tray()

    def update_reading(
        self,
        snapshot: TelemetrySnapshot,
        burn_rate_hr: float,
        settings: CalibrationSettings,
    ) -> None:
        color = _tier_color_hex(snapshot.wall_watts, snapshot.form_factor, settings)
        self._dot.setStyleSheet(f"color: {color}; font-size: 11px; background: transparent;")
        if snapshot.power_source == PowerSourceState.LAPTOP_BATTERY:
            bat_str = (
                f"{snapshot.battery_pct:.0f}%" if snapshot.battery_pct is not None else "Bat"
            )
            self._text.setText(f"{snapshot.battery_dc_watts:.0f}W DC • {bat_str}")
        else:
            self._text.setText(f"{snapshot.wall_watts:.0f}W • ₹{burn_rate_hr:.2f}/hr")
        self.adjustSize()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            self._moved_during_press = False
            event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            self._moved_during_press = True
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            was_drag = self._moved_during_press
            self._drag_offset = None
            if not was_drag:
                self.clicked.emit()
            event.accept()

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.double_clicked.emit()
            event.accept()


# ---------------------------------------------------------------------------
# System Tray Quick Flyout Popup (Single-Click Card)
# ---------------------------------------------------------------------------


class TrayQuickFlyout(QWidget):
    """
    Compact popup card displayed above the Windows system tray on single-click.
    """

    open_dashboard_requested = Signal()
    quit_requested = Signal()

    def __init__(
        self,
        db: PowerDatabase,
        power_controller: PowerModeController,
    ) -> None:
        super().__init__(
            None,
            Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint,
        )
        self._db = db
        self._power_ctrl = power_controller
        self._gpu_caps: Optional[GpuPowerLimitCapabilities] = None
        self._last_effective_rate_inr: float = 0.0

        self.setFixedWidth(370)
        self.setStyleSheet(
            """
            QWidget#FlyoutRoot {
                background-color: #0F172A;
                border: 1px solid #334155;
                border-radius: 12px;
                color: #F8FAFC;
                font-family: 'Segoe UI';
            }
            QFrame.CardBox {
                background-color: #1E293B;
                border: 1px solid #334155;
                border-radius: 8px;
            }
            QLabel.Muted {
                color: #94A3B8;
                font-size: 11px;
            }
            QLabel.ValText {
                color: #F8FAFC;
                font-size: 12px;
                font-weight: 600;
            }
            QPushButton.ModeBtn {
                background-color: #0F172A;
                color: #CBD5E1;
                border: 1px solid #334155;
                border-radius: 6px;
                padding: 5px 8px;
                font-size: 11px;
                font-weight: 600;
            }
            QPushButton.ModeBtn:checked {
                background-color: #2563EB;
                color: #FFFFFF;
                border-color: #3B82F6;
            }
            QPushButton.ActionBtn {
                background-color: #2563EB;
                color: #FFFFFF;
                border: none;
                border-radius: 6px;
                padding: 7px 12px;
                font-size: 12px;
                font-weight: 600;
            }
            QPushButton.ActionBtn:hover {
                background-color: #1D4ED8;
            }
            QPushButton.SecondaryBtn {
                background-color: #334155;
                color: #F8FAFC;
                border: none;
                border-radius: 6px;
                padding: 5px 10px;
                font-size: 11px;
                font-weight: 600;
            }
            QPushButton.SecondaryBtn:hover {
                background-color: #475569;
            }
            """
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)

        container = QWidget()
        container.setObjectName("FlyoutRoot")
        layout = QVBoxLayout(container)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)
        root.addWidget(container)

        # Header Row
        hdr = QHBoxLayout()
        title_lbl = QLabel(APP_NAME)
        title_lbl.setStyleSheet("font-size: 14px; font-weight: 700; color: #F8FAFC;")
        self._source_badge = QLabel("Desktop AC")
        self._source_badge.setStyleSheet(
            "background-color: #1E3A8A; color: #93C5FD; border-radius: 5px; "
            "padding: 2px 7px; font-size: 10px; font-weight: 600;"
        )
        hdr.addWidget(title_lbl)
        hdr.addStretch()
        hdr.addWidget(self._source_badge)
        layout.addLayout(hdr)

        # Hero Power Card
        hero_box = QFrame()
        hero_box.setProperty("class", "CardBox")
        hero_v = QVBoxLayout(hero_box)
        hero_v.setContentsMargins(12, 10, 12, 10)
        hero_v.setSpacing(6)

        hero_top = QHBoxLayout()
        self._hero_watts_lbl = QLabel("0.0 W")
        self._hero_watts_lbl.setStyleSheet(
            "font-size: 26px; font-weight: 700; color: #22C55E;"
        )
        hero_right = QVBoxLayout()
        hero_right.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._burn_rate_lbl = QLabel("₹0.00 / hr")
        self._burn_rate_lbl.setStyleSheet(
            "font-size: 13px; font-weight: 600; color: #E2E8F0;"
        )
        self._provenance_lbl = QLabel("Sensor-Derived")
        self._provenance_lbl.setProperty("class", "Muted")
        hero_right.addWidget(self._burn_rate_lbl)
        hero_right.addWidget(self._provenance_lbl)

        hero_top.addWidget(self._hero_watts_lbl)
        hero_top.addStretch()
        hero_top.addLayout(hero_right)
        hero_v.addLayout(hero_top)

        # Component Breakdown Grid
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(3)

        self._cpu_val = QLabel("0.0 W")
        self._cpu_val.setProperty("class", "ValText")
        self._gpu_val = QLabel("None")
        self._gpu_val.setProperty("class", "ValText")
        self._mon_val = QLabel("0.0 W (Est.)")
        self._mon_val.setProperty("class", "ValText")
        self._ovh_val = QLabel("0.0 W")
        self._ovh_val.setProperty("class", "ValText")

        l_cpu = QLabel("CPU Pkg:")
        l_cpu.setProperty("class", "Muted")
        l_gpu = QLabel("Discrete GPU:")
        l_gpu.setProperty("class", "Muted")
        l_mon = QLabel("Ext. Monitors:")
        l_mon.setProperty("class", "Muted")
        l_ovh = QLabel("Overhead/Loss:")
        l_ovh.setProperty("class", "Muted")

        grid.addWidget(l_cpu, 0, 0)
        grid.addWidget(self._cpu_val, 0, 1)
        grid.addWidget(l_gpu, 0, 2)
        grid.addWidget(self._gpu_val, 0, 3)
        grid.addWidget(l_mon, 1, 0)
        grid.addWidget(self._mon_val, 1, 1)
        grid.addWidget(l_ovh, 1, 2)
        grid.addWidget(self._ovh_val, 1, 3)
        hero_v.addLayout(grid)

        # PSU Headroom / Battery Bar (hidden if unconfigured on desktop)
        self._capacity_row = QWidget()
        cap_v = QVBoxLayout(self._capacity_row)
        cap_v.setContentsMargins(0, 4, 0, 0)
        cap_v.setSpacing(3)
        self._capacity_lbl = QLabel("PSU DC Load: 0%")
        self._capacity_lbl.setProperty("class", "Muted")
        self._capacity_bar = QProgressBar()
        self._capacity_bar.setRange(0, 100)
        self._capacity_bar.setTextVisible(False)
        self._capacity_bar.setFixedHeight(6)
        self._capacity_bar.setStyleSheet(
            """
            QProgressBar { background-color: #0F172A; border-radius: 3px; }
            QProgressBar::chunk { background-color: #3B82F6; border-radius: 3px; }
            """
        )
        cap_v.addWidget(self._capacity_lbl)
        cap_v.addWidget(self._capacity_bar)
        self._capacity_row.setVisible(False)
        hero_v.addWidget(self._capacity_row)

        layout.addWidget(hero_box)

        # Today & Billing Cycle Summary Cards
        stats_row = QHBoxLayout()
        stats_row.setSpacing(8)

        today_box = QFrame()
        today_box.setProperty("class", "CardBox")
        t_v = QVBoxLayout(today_box)
        t_v.setContentsMargins(10, 8, 10, 8)
        t_v.setSpacing(2)
        t_hdr = QLabel("TODAY (IST)")
        t_hdr.setProperty("class", "Muted")
        self._today_kwh_lbl = QLabel("0.000 kWh")
        self._today_kwh_lbl.setStyleSheet("font-size: 13px; font-weight: 700;")
        self._today_cost_lbl = QLabel("Est. ₹0.00")
        self._today_cost_lbl.setStyleSheet("font-size: 12px; color: #38BDF8; font-weight: 600;")
        t_v.addWidget(t_hdr)
        t_v.addWidget(self._today_kwh_lbl)
        t_v.addWidget(self._today_cost_lbl)

        month_box = QFrame()
        month_box.setProperty("class", "CardBox")
        m_v = QVBoxLayout(month_box)
        m_v.setContentsMargins(10, 8, 10, 8)
        m_v.setSpacing(2)
        m_hdr = QLabel("BILLING CYCLE")
        m_hdr.setProperty("class", "Muted")
        self._month_kwh_lbl = QLabel("0.00 kWh")
        self._month_kwh_lbl.setStyleSheet("font-size: 13px; font-weight: 700;")
        self._month_proj_lbl = QLabel("Proj. ₹0.00/mo")
        self._month_proj_lbl.setStyleSheet("font-size: 12px; color: #34D399; font-weight: 600;")
        m_v.addWidget(m_hdr)
        m_v.addWidget(self._month_kwh_lbl)
        m_v.addWidget(self._month_proj_lbl)

        stats_row.addWidget(today_box)
        stats_row.addWidget(month_box)
        layout.addLayout(stats_row)

        # CPU Eco / Balanced / Turbo Switcher + Auto-Revealing GPU Slider
        mode_box = QFrame()
        mode_box.setProperty("class", "CardBox")
        mode_v = QVBoxLayout(mode_box)
        mode_v.setContentsMargins(10, 8, 10, 8)
        mode_v.setSpacing(6)

        mode_hdr_row = QHBoxLayout()
        mode_title = QLabel("CPU Power Mode")
        mode_title.setProperty("class", "Muted")
        self._mode_status_lbl = QLabel("Balanced")
        self._mode_status_lbl.setProperty("class", "Muted")
        mode_hdr_row.addWidget(mode_title)
        mode_hdr_row.addStretch()
        mode_hdr_row.addWidget(self._mode_status_lbl)
        mode_v.addLayout(mode_hdr_row)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(6)
        self._mode_group = QButtonGroup(self)
        self._btn_eco = QPushButton("Eco")
        self._btn_bal = QPushButton("Balanced")
        self._btn_turbo = QPushButton("Turbo")
        for btn, mode in (
            (self._btn_eco, CpuPowerMode.ECO),
            (self._btn_bal, CpuPowerMode.BALANCED),
            (self._btn_turbo, CpuPowerMode.TURBO),
        ):
            btn.setCheckable(True)
            btn.setProperty("class", "ModeBtn")
            btn.clicked.connect(lambda _checked, m=mode: self._on_cpu_mode_clicked(m))
            self._mode_group.addButton(btn)
            btn_row.addWidget(btn)
        self._btn_bal.setChecked(True)
        mode_v.addLayout(btn_row)

        # Auto-Revealing NVIDIA GPU Power Cap Slider
        self._gpu_cap_widget = QWidget()
        gpu_v = QVBoxLayout(self._gpu_cap_widget)
        gpu_v.setContentsMargins(0, 4, 0, 0)
        gpu_v.setSpacing(3)
        gpu_hdr = QHBoxLayout()
        g_lbl = QLabel("GPU Power Limit")
        g_lbl.setProperty("class", "Muted")
        self._gpu_cap_val_lbl = QLabel("Default")
        self._gpu_cap_val_lbl.setProperty("class", "ValText")
        gpu_hdr.addWidget(g_lbl)
        gpu_hdr.addStretch()
        gpu_hdr.addWidget(self._gpu_cap_val_lbl)
        self._gpu_slider = QSlider(Qt.Orientation.Horizontal)
        self._gpu_slider.valueChanged.connect(
            lambda val: self._gpu_cap_val_lbl.setText(f"{val} W")
        )
        self._gpu_slider.sliderReleased.connect(self._on_gpu_slider_released)
        gpu_v.addLayout(gpu_hdr)
        gpu_v.addWidget(self._gpu_slider)
        self._gpu_cap_widget.setVisible(False)
        mode_v.addWidget(self._gpu_cap_widget)

        layout.addWidget(mode_box)

        # Session Cost Stopwatch ("Run Meter")
        sw_box = QFrame()
        sw_box.setProperty("class", "CardBox")
        sw_v = QVBoxLayout(sw_box)
        sw_v.setContentsMargins(10, 8, 10, 8)
        sw_v.setSpacing(6)

        sw_top = QHBoxLayout()
        sw_title = QLabel("Session Run Meter")
        sw_title.setProperty("class", "Muted")
        self._sw_time_lbl = QLabel("00:00:00")
        self._sw_time_lbl.setStyleSheet("font-size: 12px; font-weight: 700; color: #F8FAFC;")
        sw_top.addWidget(sw_title)
        sw_top.addStretch()
        sw_top.addWidget(self._sw_time_lbl)
        sw_v.addLayout(sw_top)

        sw_bottom = QHBoxLayout()
        self._sw_stats_lbl = QLabel("0.000 kWh • ₹0.00 • Peak 0W")
        self._sw_stats_lbl.setProperty("class", "Muted")
        self._sw_toggle_btn = QPushButton("Start")
        self._sw_toggle_btn.setProperty("class", "SecondaryBtn")
        self._sw_toggle_btn.clicked.connect(self._on_stopwatch_toggle)
        self._sw_reset_btn = QPushButton("Reset")
        self._sw_reset_btn.setProperty("class", "SecondaryBtn")
        self._sw_reset_btn.clicked.connect(self._on_stopwatch_reset)
        sw_bottom.addWidget(self._sw_stats_lbl)
        sw_bottom.addStretch()
        sw_bottom.addWidget(self._sw_toggle_btn)
        sw_bottom.addWidget(self._sw_reset_btn)
        sw_v.addLayout(sw_bottom)

        layout.addWidget(sw_box)

        # Footer Buttons
        footer = QHBoxLayout()
        dash_btn = QPushButton("Open Full Dashboard")
        dash_btn.setProperty("class", "ActionBtn")
        dash_btn.clicked.connect(self._on_open_dashboard)
        quit_btn = QPushButton("Quit")
        quit_btn.setProperty("class", "SecondaryBtn")
        quit_btn.clicked.connect(self.quit_requested.emit)
        footer.addWidget(dash_btn, 1)
        footer.addWidget(quit_btn)
        layout.addLayout(footer)

    def show_above_tray(self, icon_rect: QRect) -> None:
        self.adjustSize()
        screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        avail = screen.availableGeometry() if screen else QRect(0, 0, 1920, 1080)

        if icon_rect.isValid() and icon_rect.width() > 0:
            target_x = icon_rect.center().x() - (self.width() // 2)
        else:
            target_x = avail.right() - self.width() - 12

        x = max(avail.left() + 8, min(avail.right() - self.width() - 8, target_x))
        y = avail.bottom() - self.height() - 8
        self.move(x, max(avail.top() + 8, y))
        self._refresh_stopwatch_ui(self._db.get_stopwatch_state())
        self.show()
        self.raise_()
        self.activateWindow()

    def update_state(
        self,
        snapshot: TelemetrySnapshot,
        today_bill: BillCalculationResult,
        cycle_usage: dict,
        projected_bill: ProjectedBillResult,
        settings: CalibrationSettings,
    ) -> None:
        self._last_effective_rate_inr = today_bill.effective_rate_per_kwh_inr

        # Power source badge
        if snapshot.power_source == PowerSourceState.DESKTOP_AC:
            self._source_badge.setText("Desktop AC")
        elif snapshot.power_source == PowerSourceState.LAPTOP_AC_CHARGING:
            chg = snapshot.battery_rate_w or 0.0
            self._source_badge.setText(f"Laptop AC • +{chg:.0f}W")
        elif snapshot.power_source == PowerSourceState.LAPTOP_AC_FULL:
            self._source_badge.setText("Laptop AC • Full")
        else:
            pct = f"{snapshot.battery_pct:.0f}%" if snapshot.battery_pct is not None else "DC"
            self._source_badge.setText(f"Battery ({pct})")

        tier_hex = _tier_color_hex(snapshot.wall_watts, snapshot.form_factor, settings)
        self._hero_watts_lbl.setText(f"{snapshot.wall_watts:.1f} W")
        self._hero_watts_lbl.setStyleSheet(
            f"font-size: 26px; font-weight: 700; color: {tier_hex};"
        )
        self._burn_rate_lbl.setText(f"₹{today_bill.live_burn_rate_per_hour_inr:.2f} / hr")
        self._provenance_lbl.setText(
            "Sensor-Derived (Est. Wall)"
            if snapshot.telemetry_mode == TelemetryMode.SENSOR_DERIVED
            else "TDP Load-Estimated"
        )

        self._cpu_val.setText(f"{snapshot.cpu_watts:.1f} W")
        if snapshot.gpu_state == GpuTelemetryState.NO_DISCRETE_GPU:
            self._gpu_val.setText("None")
        elif snapshot.gpu_state == GpuTelemetryState.GPU_DETECTED_NO_TELEMETRY:
            self._gpu_val.setText("N/A")
        else:
            self._gpu_val.setText(f"{(snapshot.gpu_watts or 0.0):.1f} W")

        self._mon_val.setText(
            "Standby (0.5W)"
            if (snapshot.display_asleep and snapshot.monitor_watts > 0.0)
            else f"{snapshot.monitor_watts:.1f} W (Est.)"
        )
        self._ovh_val.setText(f"{snapshot.overhead_watts:.1f} W")

        # PSU Headroom % (Desktop) or Battery Charge/Health % (Laptop)
        if snapshot.form_factor == FormFactor.DESKTOP:
            if snapshot.psu_headroom_pct is not None:
                self._capacity_row.setVisible(True)
                pct = max(0, min(100, int(round(snapshot.psu_headroom_pct))))
                self._capacity_lbl.setText(
                    f"PSU DC Output Load: {snapshot.psu_headroom_pct:.1f}% "
                    f"({snapshot.internal_dc_watts:.0f}W DC)"
                )
                self._capacity_bar.setValue(pct)
            else:
                self._capacity_row.setVisible(False)
        elif snapshot.battery_present and snapshot.battery_pct is not None:
            self._capacity_row.setVisible(True)
            health_str = (
                f" • Health {snapshot.battery_health_pct:.0f}%"
                if snapshot.battery_health_pct is not None
                else ""
            )
            self._capacity_lbl.setText(
                f"Battery Charge: {snapshot.battery_pct:.0f}%{health_str}"
            )
            self._capacity_bar.setValue(max(0, min(100, int(round(snapshot.battery_pct)))))
        else:
            self._capacity_row.setVisible(False)

        # Today & Billing Cycle summaries
        today_cost = (
            today_bill.marginal_total_inr
            if today_bill.household_baseline_kwh > 0.0
            else today_bill.standalone_total_inr
        )
        self._today_kwh_lbl.setText(f"{today_bill.pc_kwh:.3f} kWh")
        self._today_cost_lbl.setText(f"Est. ₹{today_cost:.2f}")

        cycle_kwh = float(cycle_usage.get("ac_kwh_total", 0.0))
        proj_cost = (
            projected_bill.projected_marginal_inr
            if today_bill.household_baseline_kwh > 0.0
            else projected_bill.projected_standalone_inr
        )
        self._month_kwh_lbl.setText(f"{cycle_kwh:.2f} kWh")
        self._month_proj_lbl.setText(f"Proj. ₹{proj_cost:.2f}/cycle")

        # Sync CPU mode button checked state
        active_m = self._power_ctrl.active_mode
        if active_m == CpuPowerMode.ECO and not self._btn_eco.isChecked():
            self._btn_eco.setChecked(True)
        elif active_m == CpuPowerMode.BALANCED and not self._btn_bal.isChecked():
            self._btn_bal.setChecked(True)
        elif active_m == CpuPowerMode.TURBO and not self._btn_turbo.isChecked():
            self._btn_turbo.setChecked(True)

        # Auto-reveal GPU Power Cap slider when supported discrete GPU is active
        should_show_gpu_cap = (
            snapshot.gpu_state == GpuTelemetryState.GPU_DETECTED_ACTIVE
            and snapshot.gpu_power_limit_supported
        )
        if should_show_gpu_cap and not self._gpu_cap_widget.isVisible():
            caps = self._power_ctrl.get_gpu_power_limit_capabilities()
            if caps.supported and caps.max_watts > caps.min_watts:
                self._gpu_caps = caps
                self._gpu_slider.blockSignals(True)
                self._gpu_slider.setMinimum(int(round(caps.min_watts)))
                self._gpu_slider.setMaximum(int(round(caps.max_watts)))
                self._gpu_slider.setValue(int(round(caps.current_watts)))
                self._gpu_slider.blockSignals(False)
                self._gpu_cap_val_lbl.setText(f"{caps.current_watts:.0f} W")
                self._gpu_cap_widget.setVisible(True)
        elif not should_show_gpu_cap and self._gpu_cap_widget.isVisible():
            self._gpu_cap_widget.setVisible(False)

        if self.isVisible():
            self._refresh_stopwatch_ui(self._db.get_stopwatch_state())

    def _on_cpu_mode_clicked(self, mode: CpuPowerMode) -> None:
        ok, msg = self._power_ctrl.apply_cpu_mode(mode)
        self._mode_status_lbl.setText(mode.value.title() if ok else "Admin Needed")
        self._mode_status_lbl.setToolTip(msg)

    def _on_gpu_slider_released(self) -> None:
        target_w = float(self._gpu_slider.value())
        ok, msg = self._power_ctrl.set_gpu_power_limit_watts(target_w)
        self._gpu_cap_val_lbl.setToolTip(msg)
        if not ok and self._gpu_caps is not None:
            self._gpu_cap_val_lbl.setText("Admin Needed")

    def _refresh_stopwatch_ui(self, state: SessionStopwatchState) -> None:
        self._sw_time_lbl.setText(format_duration_hms(state.elapsed_seconds))
        est_cost = state.ac_kwh * self._last_effective_rate_inr
        self._sw_stats_lbl.setText(
            f"{state.ac_kwh:.3f} kWh • ₹{est_cost:.2f} • Peak {state.peak_w:.0f}W"
        )
        self._sw_toggle_btn.setText("Pause" if state.is_running else "Start")

    def _on_stopwatch_toggle(self) -> None:
        curr = self._db.get_stopwatch_state()
        updated = (
            self._db.pause_stopwatch() if curr.is_running else self._db.start_stopwatch()
        )
        self._refresh_stopwatch_ui(updated)

    def _on_stopwatch_reset(self) -> None:
        updated = self._db.reset_stopwatch()
        self._refresh_stopwatch_ui(updated)

    def _on_open_dashboard(self) -> None:
        self.hide()
        self.open_dashboard_requested.emit()


# ---------------------------------------------------------------------------
# Tray Manager Coordinator
# ---------------------------------------------------------------------------


class TrayManager:
    """Owns QSystemTrayIcon, context menu (with Windows Power Plan switcher), FloatingMiniPill, and TrayQuickFlyout."""

    def __init__(
        self,
        db: PowerDatabase,
        power_controller: PowerModeController,
        initial_settings: CalibrationSettings,
        on_open_dashboard,
        on_quit,
    ) -> None:
        self._db = db
        self._on_open_dashboard = on_open_dashboard
        self._on_quit = on_quit

        self.tray_icon = QSystemTrayIcon()
        self.tray_icon.setIcon(
            render_wattage_tray_icon(0.0, FormFactor.DESKTOP, initial_settings)
        )
        self.tray_icon.setToolTip(f"{APP_NAME} — Initializing sensors...")

        self.flyout = TrayQuickFlyout(db=db, power_controller=power_controller)
        self.flyout.open_dashboard_requested.connect(on_open_dashboard)
        self.flyout.quit_requested.connect(on_quit)

        self.mini_pill = FloatingMiniPill()
        self.mini_pill.clicked.connect(self.toggle_flyout)
        self.mini_pill.double_clicked.connect(on_open_dashboard)
        self.mini_pill.setVisible(initial_settings.show_floating_pill)

        # Right-click context menu
        self._context_menu = QMenu()
        act_open = QAction("Open Full Dashboard", self._context_menu)
        act_open.triggered.connect(on_open_dashboard)
        act_quick = QAction("Quick Power Summary", self._context_menu)
        act_quick.triggered.connect(self.toggle_flyout)

        # Windows Power Plan submenu (populated dynamically on open)
        self._power_plan_menu = QMenu("Windows Power Plan", self._context_menu)
        self._power_plan_group = QActionGroup(self._power_plan_menu)
        self._power_plan_group.setExclusive(True)
        self._power_plan_menu.aboutToShow.connect(self._populate_power_plans)

        act_quit = QAction("Quit PC Power Tracker", self._context_menu)
        act_quit.triggered.connect(on_quit)

        self._context_menu.addAction(act_open)
        self._context_menu.addAction(act_quick)
        self._context_menu.addSeparator()
        self._context_menu.addMenu(self._power_plan_menu)
        self._context_menu.addSeparator()
        self._context_menu.addAction(act_quit)

        self.tray_icon.setContextMenu(self._context_menu)
        self.tray_icon.activated.connect(self._on_tray_activated)
        self.tray_icon.show()

    def _populate_power_plans(self) -> None:
        self._power_plan_menu.clear()
        for action in self._power_plan_group.actions():
            self._power_plan_group.removeAction(action)

        plans, active_guid = WindowsPowerPlanManager.list_plans()
        if not plans:
            unavailable = QAction("Power Plans Unavailable", self._power_plan_menu)
            unavailable.setEnabled(False)
            self._power_plan_menu.addAction(unavailable)
            return

        for guid, name in plans.items():
            action = QAction(name, self._power_plan_menu)
            action.setCheckable(True)
            action.setChecked(guid == active_guid)
            action.triggered.connect(
                lambda checked, g=guid, n=name: self._on_select_power_plan(g, n)
            )
            self._power_plan_group.addAction(action)
            self._power_plan_menu.addAction(action)

    def _on_select_power_plan(self, guid: str, plan_name: str) -> None:
        if WindowsPowerPlanManager.set_active_plan(guid):
            self.tray_icon.setToolTip(f"{APP_NAME} — Power Plan: {plan_name}"[:119])

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.toggle_flyout()
        elif reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self.flyout.hide()
            self._on_open_dashboard()

    def toggle_flyout(self) -> None:
        if self.flyout.isVisible():
            self.flyout.hide()
        else:
            self.flyout.show_above_tray(self.tray_icon.geometry())

    def apply_settings(self, settings: CalibrationSettings) -> None:
        self.mini_pill.setVisible(settings.show_floating_pill)

    def update_from_snapshot(
        self,
        snapshot: TelemetrySnapshot,
        today_bill: BillCalculationResult,
        cycle_usage: dict,
        projected_bill: ProjectedBillResult,
        settings: CalibrationSettings,
    ) -> None:
        self.tray_icon.setIcon(
            render_wattage_tray_icon(
                snapshot.wall_watts, snapshot.form_factor, settings
            )
        )

        today_cost = (
            today_bill.marginal_total_inr
            if today_bill.household_baseline_kwh > 0.0
            else today_bill.standalone_total_inr
        )
        temp_part = (
            f" | CPU {snapshot.cpu_temp_c:.0f}°C"
            if snapshot.cpu_temp_c is not None
            else ""
        )
        # Keep strictly under 120 characters (Windows NOTIFYICONDATA 127-char limit)
        tooltip = (
            f"{snapshot.wall_watts:.0f}W{temp_part} | "
            f"Today: {today_bill.pc_kwh:.2f} kWh (₹{today_cost:.2f})"
        )[:119]
        self.tray_icon.setToolTip(tooltip)

        if self.mini_pill.isVisible():
            self.mini_pill.update_reading(
                snapshot, today_bill.live_burn_rate_per_hour_inr, settings
            )

        self.flyout.update_state(
            snapshot=snapshot,
            today_bill=today_bill,
            cycle_usage=cycle_usage,
            projected_bill=projected_bill,
            settings=settings,
        )

    def hide_all(self) -> None:
        self.flyout.hide()
        self.mini_pill.hide()
        self.tray_icon.hide()