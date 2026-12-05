"""
dashboard_ui.py
Full Multi-Tab Analytics Dashboard Window (PySide6 + pyqtgraph):
- Tab 1 (Live Overview): 60-second real-time wattage sparkline, live ₹/hr burn rate,
  PSU Headroom / Battery Health gauge, Today & Billing Cycle cards, and Top Power Hogs
  (Per-App CPU + GPU Allocated Cost Breakdown with idle floor & unattributed categories).
- Tab 2 (History & Upgrade Comparison): 30-day Daily & 12-month Monthly interactive bar
  charts, stacked CPU vs. GPU energy split (for before-and-after discrete GPU upgrade
  comparison), sortable daily log table, and one-click Export to CSV.
- Tab 3 (Hardware, Calibration & Maharashtra Tariff): Auto-detected hardware inspector
  (Sensor-Derived vs. TDP-Estimated provenance badges), per-monitor overrides, Desktop &
  Laptop calibration sliders, effective-dated MERC FY 2026-27 MSEDCL LT-I(B) slab & FAC
  editor, ToD solar rebate toggle, Printed Bill Reconciliation helper, and Elevated
  Windows Task Scheduler startup toggle.
"""

from __future__ import annotations

import logging
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Deque, Dict, List, Optional

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QCloseEvent, QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from billing_engine import (
    BillCalculationResult,
    ProjectedBillResult,
    calculate_maharashtra_bill,
    reconcile_with_printed_bill,
)
from config import (
    APP_NAME,
    APP_VERSION,
    CalibrationSettings,
    FormFactor,
    GpuTelemetryState,
    LOCAL_TZ,
    TariffProfile,
    TariffSlab,
    TelemetryMode,
    UTC_TZ,
)
from database import PowerDatabase
from hardware_detector import MonitorInfo
from power_modes import (
    CpuPowerMode,
    PowerModeController,
    is_startup_task_enabled,
    set_startup_task_enabled,
)
from process_tracker import SYSTEM_IDLE_LABEL, UNATTRIBUTED_LABEL
from telemetry import TelemetrySnapshot

logger = logging.getLogger(__name__)


class NumericTableWidgetItem(QTableWidgetItem):
    """QTableWidgetItem that sorts by underlying numeric float value rather than string."""

    def __init__(self, text: str, sort_value: float) -> None:
        super().__init__(text)
        self._sort_value = float(sort_value)

    def __lt__(self, other: QTableWidgetItem) -> bool:
        if isinstance(other, NumericTableWidgetItem):
            return self._sort_value < other._sort_value
        return super().__lt__(other)


class MainDashboardWindow(QMainWindow):
    """
    Full analytics, hardware inspection, and Maharashtra tariff configuration window.
    Closing the window hides it to the system tray instead of terminating tracking.
    """

    settings_updated = Signal(object, object)  # (CalibrationSettings, TariffProfile)
    rescan_hardware_requested = Signal()

    def __init__(
        self,
        db: PowerDatabase,
        power_controller: PowerModeController,
        initial_settings: CalibrationSettings,
        initial_tariff: TariffProfile,
    ) -> None:
        super().__init__()
        self._db = db
        self._power_ctrl = power_controller
        self._settings = initial_settings
        self._tariff = initial_tariff

        self._spark_x: Deque[float] = deque(maxlen=30)  # 30 samples * 2s = 60s window
        self._spark_y: Deque[float] = deque(maxlen=30)
        self._tick_counter: int = 0
        self._last_snapshot: Optional[TelemetrySnapshot] = None
        self._last_effective_rate: float = 0.0
        self._monitor_spinboxes: Dict[str, QDoubleSpinBox] = {}
        self._last_reconciled_baseline: float = 0.0

        self.setWindowTitle(f"{APP_NAME} v{APP_VERSION} — Maharashtra Energy & Hardware Monitor")
        self.resize(1120, 760)
        self.setMinimumSize(940, 640)
        self._apply_stylesheet()

        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(14, 12, 14, 12)
        main_layout.setSpacing(10)

        # Top Status / PawnIO Driver Banner
        self._pawnio_banner = QFrame()
        self._pawnio_banner.setStyleSheet(
            "background-color: #78350F; border: 1px solid #F59E0B; "
            "border-radius: 6px; padding: 6px;"
        )
        banner_l = QHBoxLayout(self._pawnio_banner)
        banner_l.setContentsMargins(10, 4, 10, 4)
        banner_lbl = QLabel(
            "MSR Power Driver Missing — Using TDP Load Estimate. "
            "For exact Intel RAPL sensor readings on Windows 11, run in Admin terminal: "
            "winget install PawnIO"
        )
        banner_lbl.setStyleSheet("color: #FEF3C7; font-weight: 600; font-size: 12px;")
        banner_l.addWidget(banner_lbl)
        self._pawnio_banner.setVisible(False)
        main_layout.addWidget(self._pawnio_banner)

        # Tabs
        self._tabs = QTabWidget()
        self._tabs.currentChanged.connect(self._on_tab_changed)
        main_layout.addWidget(self._tabs)

        self._build_live_overview_tab()
        self._build_history_tab()
        self._build_settings_tab()

    def _apply_stylesheet(self) -> None:
        self.setStyleSheet(
            """
            QMainWindow, QWidget {
                background-color: #0B1120;
                color: #F8FAFC;
                font-family: 'Segoe UI';
                font-size: 12px;
            }
            QTabWidget::pane {
                border: 1px solid #1E293B;
                border-radius: 8px;
                background-color: #0F172A;
            }
            QTabBar::tab {
                background-color: #1E293B;
                color: #94A3B8;
                padding: 9px 18px;
                margin-right: 4px;
                border-top-left-radius: 6px;
                border-top-right-radius: 6px;
                font-weight: 600;
            }
            QTabBar::tab:selected {
                background-color: #2563EB;
                color: #FFFFFF;
            }
            QFrame.KpiCard {
                background-color: #1E293B;
                border: 1px solid #334155;
                border-radius: 10px;
            }
            QGroupBox {
                border: 1px solid #334155;
                border-radius: 8px;
                margin-top: 12px;
                padding-top: 12px;
                padding-bottom: 12px;
                font-weight: 700;
                color: #93C5FD;
            }
            QGroupBox::title {
                subcontrol-origin: margin;
                left: 12px;
                padding: 0 6px;
            }
            QTableWidget {
                background-color: #1E293B;
                alternate-background-color: #162032;
                gridline-color: #334155;
                border: 1px solid #334155;
                border-radius: 6px;
                selection-background-color: #1D4ED8;
            }
            QHeaderView::section {
                background-color: #0F172A;
                color: #CBD5E1;
                padding: 6px;
                border: none;
                border-bottom: 1px solid #334155;
                font-weight: 600;
            }
            QPushButton {
                background-color: #2563EB;
                color: #FFFFFF;
                border: none;
                border-radius: 6px;
                padding: 7px 14px;
                font-weight: 600;
            }
            QPushButton:hover {
                background-color: #1D4ED8;
            }
            QPushButton.Secondary {
                background-color: #334155;
                color: #F8FAFC;
            }
            QPushButton.Secondary:hover {
                background-color: #475569;
            }
            QSpinBox, QDoubleSpinBox, QLineEdit, QComboBox {
                background-color: #0F172A;
                color: #F8FAFC;
                border: 1px solid #475569;
                border-radius: 6px;
                min-height: 30px;
                padding: 8px;
                font-size: 13px;
            }
            QSpinBox:focus, QDoubleSpinBox:focus, QLineEdit:focus, QComboBox:focus {
                border: 1.5px solid #38BDF8;
            }
            QSpinBox::up-button, QDoubleSpinBox::up-button,
            QSpinBox::down-button, QDoubleSpinBox::down-button {
                width: 22px;
                background-color: #1E293B;
                border-left: 1px solid #334155;
            }
            QSpinBox::up-button:hover, QDoubleSpinBox::up-button:hover,
            QSpinBox::down-button:hover, QDoubleSpinBox::down-button:hover {
                background-color: #334155;
            }
            QComboBox::drop-down {
                width: 26px;
                border-left: 1px solid #334155;
            }
            """
        )

    def closeEvent(self, event: QCloseEvent) -> None:
        """Minimize/hide to System Tray on close so continuous tracking persists."""
        event.ignore()
        self.hide()

    # -----------------------------------------------------------------------
    # Tab 1: Live Overview & Top Power Hogs
    # -----------------------------------------------------------------------

    def _build_live_overview_tab(self) -> None:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(12)

        # Row 1: 4 KPI Cards
        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(10)

        # Card 1: Live Wall Watts
        c1 = QFrame()
        c1.setProperty("class", "KpiCard")
        c1_l = QVBoxLayout(c1)
        c1_t = QLabel("LIVE WALL DRAW (EST.)")
        c1_t.setStyleSheet("color: #94A3B8; font-size: 11px; font-weight: 600; padding: 3px 6px;")
        self._ov_wall_w_lbl = QLabel("0.0 W")
        self._ov_wall_w_lbl.setStyleSheet("font-size: 26px; font-weight: 700; color: #22C55E; padding: 3px 6px;")
        self._ov_burn_lbl = QLabel("₹0.00 / hr • Sensor-Derived")
        self._ov_burn_lbl.setStyleSheet("color: #CBD5E1; font-size: 11px; padding: 3px 6px;")
        c1_l.addWidget(c1_t)
        c1_l.addWidget(self._ov_wall_w_lbl)
        c1_l.addWidget(self._ov_burn_lbl)

        # Card 2: Today (IST)
        c2 = QFrame()
        c2.setProperty("class", "KpiCard")
        c2_l = QVBoxLayout(c2)
        c2_t = QLabel("TODAY (ASIA/KOLKATA)")
        c2_t.setStyleSheet("color: #94A3B8; font-size: 11px; font-weight: 600; padding: 3px 6px;")
        self._ov_today_kwh_lbl = QLabel("0.000 kWh")
        self._ov_today_kwh_lbl.setStyleSheet("font-size: 24px; font-weight: 700; color: #38BDF8; padding: 3px 6px;")
        self._ov_today_cost_lbl = QLabel("Standalone: ₹0.00 | Marginal: ₹0.00")
        self._ov_today_cost_lbl.setStyleSheet("color: #CBD5E1; font-size: 11px; padding: 3px 6px;")
        c2_l.addWidget(c2_t)
        c2_l.addWidget(self._ov_today_kwh_lbl)
        c2_l.addWidget(self._ov_today_cost_lbl)

        # Card 3: Current Billing Cycle
        c3 = QFrame()
        c3.setProperty("class", "KpiCard")
        c3_l = QVBoxLayout(c3)
        c3_t = QLabel("BILLING CYCLE & PROJECTION")
        c3_t.setStyleSheet("color: #94A3B8; font-size: 11px; font-weight: 600; padding: 3px 6px;")
        self._ov_cycle_kwh_lbl = QLabel("0.00 kWh")
        self._ov_cycle_kwh_lbl.setStyleSheet("font-size: 24px; font-weight: 700; color: #34D399; padding: 3px 6px;")
        self._ov_cycle_proj_lbl = QLabel("Proj. End-of-Cycle: ₹0.00")
        self._ov_cycle_proj_lbl.setStyleSheet("color: #CBD5E1; font-size: 11px; padding: 3px 6px;")
        c3_l.addWidget(c3_t)
        c3_l.addWidget(self._ov_cycle_kwh_lbl)
        c3_l.addWidget(self._ov_cycle_proj_lbl)

        # Card 4: Hardware & PSU/Battery Gauge
        c4 = QFrame()
        c4.setProperty("class", "KpiCard")
        c4_l = QVBoxLayout(c4)
        self._ov_hw_title = QLabel("HARDWARE TELEMETRY")
        self._ov_hw_title.setStyleSheet("color: #94A3B8; font-size: 11px; font-weight: 600; padding: 3px 6px;")
        self._ov_hw_main = QLabel("Detecting...")
        self._ov_hw_main.setStyleSheet("font-size: 14px; font-weight: 700; color: #F8FAFC; padding: 3px 6px;")
        self._ov_hw_sub = QLabel("CPU: 0W | GPU: None | Mon: 0W")
        self._ov_hw_sub.setStyleSheet("color: #CBD5E1; font-size: 11px; padding: 3px 6px;")
        self._ov_gauge_bar = QProgressBar()
        self._ov_gauge_bar.setRange(0, 100)
        self._ov_gauge_bar.setTextVisible(False)
        self._ov_gauge_bar.setFixedHeight(6)
        self._ov_gauge_bar.setStyleSheet(
            "QProgressBar { background: #0F172A; border-radius: 3px; }"
            "QProgressBar::chunk { background: #3B82F6; border-radius: 3px; }"
        )
        c4_l.addWidget(self._ov_hw_title)
        c4_l.addWidget(self._ov_hw_main)
        c4_l.addWidget(self._ov_hw_sub)
        c4_l.addWidget(self._ov_gauge_bar)

        for card in (c1, c2, c3, c4):
            kpi_row.addWidget(card, 1)
        layout.addLayout(kpi_row)

        # Row 2: 60-Second Live Wattage Sparkline
        chart_frame = QFrame()
        chart_frame.setProperty("class", "KpiCard")
        chart_l = QVBoxLayout(chart_frame)
        chart_l.setContentsMargins(10, 8, 10, 8)
        chart_hdr = QLabel("Real-Time Wall Power Draw (Last 60 Seconds)")
        chart_hdr.setStyleSheet("font-weight: 700; color: #CBD5E1; padding: 3px 6px;")
        chart_l.addWidget(chart_hdr)

        pg.setConfigOptions(antialias=True)
        self._spark_plot = pg.PlotWidget()
        self._spark_plot.setBackground("#1E293B")
        self._spark_plot.setFixedHeight(175)
        self._spark_plot.showGrid(x=True, y=True, alpha=0.2)
        self._spark_plot.setLabel("left", "Watts (W)")
        self._spark_plot.setLabel("bottom", "Samples (2s)")
        self._spark_curve = self._spark_plot.plot(
            pen=pg.mkPen(color="#38BDF8", width=2.5),
            fillLevel=0,
            brush=pg.mkBrush(56, 189, 248, 45),
        )
        chart_l.addWidget(self._spark_plot)
        layout.addWidget(chart_frame)

        # Row 3: Top Power Hogs (Per-App Allocated Energy & Cost)
        app_hdr_row = QHBoxLayout()
        app_title = QLabel("Top Power Hogs (Per-App Allocated CPU & GPU Cost)")
        app_title.setStyleSheet("font-size: 14px; font-weight: 700;")
        self._app_scope_combo = QComboBox()
        self._app_scope_combo.addItems(["Today (IST)", "Current Billing Cycle"])
        self._app_scope_combo.currentIndexChanged.connect(self._refresh_top_apps_table)

        refresh_apps_btn = QPushButton("Refresh Table")
        refresh_apps_btn.setProperty("class", "Secondary")
        refresh_apps_btn.clicked.connect(self._refresh_top_apps_table)

        app_hdr_row.addWidget(app_title)
        app_hdr_row.addStretch()
        app_hdr_row.addWidget(self._app_scope_combo)
        app_hdr_row.addWidget(refresh_apps_btn)
        layout.addLayout(app_hdr_row)

        self._apps_table = QTableWidget(0, 6)
        self._apps_table.setHorizontalHeaderLabels(
            [
                "Application / Category",
                "Active Time",
                "CPU Energy (kWh)",
                "GPU Energy (kWh)",
                "Allocated Cost (₹)",
                "Share (%)",
            ]
        )
        self._apps_table.setAlternatingRowColors(True)
        self._apps_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._apps_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._apps_table.setSortingEnabled(True)
        self._apps_table.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.ResizeMode.Stretch
        )
        layout.addWidget(self._apps_table, 1)

        self._tabs.addTab(tab, "Live Overview")

    # -----------------------------------------------------------------------
    # Tab 2: History, CPU vs. GPU Upgrade Comparison & CSV Export
    # -----------------------------------------------------------------------

    def _build_history_tab(self) -> None:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        top_bar = QHBoxLayout()
        self._hist_view_combo = QComboBox()
        self._hist_view_combo.addItems(
            [
                "Daily Usage — Last 30 Days (kWh)",
                "Monthly Usage — Last 12 Months (kWh)",
                "CPU vs. GPU Energy Split — Last 30 Days (kWh)",
            ]
        )
        self._hist_view_combo.currentIndexChanged.connect(self._refresh_history_tab)

        refresh_btn = QPushButton("Reload History")
        refresh_btn.setProperty("class", "Secondary")
        refresh_btn.clicked.connect(self._refresh_history_tab)

        export_btn = QPushButton("Export Daily Log to CSV")
        export_btn.clicked.connect(self._on_export_csv)

        top_bar.addWidget(QLabel("Chart View:"))
        top_bar.addWidget(self._hist_view_combo)
        top_bar.addStretch()
        top_bar.addWidget(refresh_btn)
        top_bar.addWidget(export_btn)
        layout.addLayout(top_bar)

        self._hist_plot = pg.PlotWidget()
        self._hist_plot.setBackground("#1E293B")
        self._hist_plot.setFixedHeight(230)
        self._hist_plot.showGrid(x=False, y=True, alpha=0.25)
        self._hist_plot.setLabel("left", "Energy (kWh)")
        layout.addWidget(self._hist_plot)

        self._hist_table = QTableWidget(0, 9)
        self._hist_table.setHorizontalHeaderLabels(
            [
                "Date (IST)",
                "AC Total (kWh)",
                "Solar 09–17h (kWh)",
                "CPU (kWh)",
                "GPU (kWh)",
                "Monitor Est. (kWh)",
                "Peak Wall (W)",
                "Standalone Cost (₹)",
                "Marginal Cost (₹)",
            ]
        )
        self._hist_table.setAlternatingRowColors(True)
        self._hist_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._hist_table.setSortingEnabled(True)
        self._hist_table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Stretch
        )
        layout.addWidget(self._hist_table, 1)

        self._tabs.addTab(tab, "History & GPU Upgrade Comparison")

    # -----------------------------------------------------------------------
    # Tab 3: Hardware Inspector, Calibration & Maharashtra Tariff Settings
    # -----------------------------------------------------------------------

    def _build_settings_tab(self) -> None:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)

        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(12)

        # 1. Hardware Inspector & Per-Monitor Estimates
        hw_group = QGroupBox("Auto-Detected Hardware & Monitor Estimates")
        hw_l = QVBoxLayout(hw_group)
        hw_top = QHBoxLayout()
        self._hw_summary_lbl = QLabel("Scanning hardware...")
        self._hw_summary_lbl.setWordWrap(True)
        rescan_btn = QPushButton("Re-Scan Hardware & Monitors")
        rescan_btn.setProperty("class", "Secondary")
        rescan_btn.clicked.connect(self.rescan_hardware_requested.emit)
        hw_top.addWidget(self._hw_summary_lbl, 1)
        hw_top.addWidget(rescan_btn)
        hw_l.addLayout(hw_top)

        self._monitors_container = QVBoxLayout()
        hw_l.addLayout(self._monitors_container)
        layout.addWidget(hw_group)

        # 2. Power Calibration & Alerts
        cal_group = QGroupBox("Desktop / Laptop Calibration & Alert Thresholds")
        cal_form = QFormLayout(cal_group)
        cal_form.setVerticalSpacing(12)
        cal_form.setHorizontalSpacing(16)

        self._psu_eff_spin = QDoubleSpinBox()
        self._psu_eff_spin.setRange(50.0, 99.0)
        self._psu_eff_spin.setSuffix(" %")
        self._psu_eff_spin.setValue(self._settings.psu_efficiency_pct)

        self._cooling_ovh_spin = QDoubleSpinBox()
        self._cooling_ovh_spin.setRange(0.0, 200.0)
        self._cooling_ovh_spin.setSuffix(" W")
        self._cooling_ovh_spin.setValue(self._settings.cooling_vrm_overhead_w)

        self._shared_socket_spin = QDoubleSpinBox()
        self._shared_socket_spin.setRange(0.0, 300.0)
        self._shared_socket_spin.setSuffix(" W")
        self._shared_socket_spin.setValue(self._settings.shared_socket_w)

        self._rated_psu_spin = QDoubleSpinBox()
        self._rated_psu_spin.setRange(0.0, 3000.0)
        self._rated_psu_spin.setSpecialValueText("Unconfigured (Hidden)")
        self._rated_psu_spin.setSuffix(" W")
        self._rated_psu_spin.setValue(self._settings.rated_psu_capacity_w or 0.0)

        self._adapter_eff_spin = QDoubleSpinBox()
        self._adapter_eff_spin.setRange(50.0, 99.0)
        self._adapter_eff_spin.setSuffix(" %")
        self._adapter_eff_spin.setValue(self._settings.adapter_efficiency_pct)

        self._laptop_base_spin = QDoubleSpinBox()
        self._laptop_base_spin.setRange(0.0, 100.0)
        self._laptop_base_spin.setSuffix(" W")
        self._laptop_base_spin.setValue(self._settings.laptop_system_display_baseline_w)

        self._bill_unplugged_chk = QCheckBox(
            "Estimate recharge-adjusted electricity cost while unplugged on battery"
        )
        self._bill_unplugged_chk.setChecked(self._settings.bill_unplugged_battery)

        self._floating_pill_chk = QCheckBox(
            "Show always-on-top Floating Taskbar Mini-Pill (recommended for Windows 11)"
        )
        self._floating_pill_chk.setChecked(self._settings.show_floating_pill)

        self._runaway_w_spin = QDoubleSpinBox()
        self._runaway_w_spin.setRange(10.0, 2000.0)
        self._runaway_w_spin.setSuffix(" W")
        self._runaway_w_spin.setValue(self._settings.runaway_threshold_desktop_w)

        self._runaway_min_spin = QSpinBox()
        self._runaway_min_spin.setRange(1, 240)
        self._runaway_min_spin.setSuffix(" min")
        self._runaway_min_spin.setValue(self._settings.runaway_duration_minutes)

        self._daily_budget_spin = QDoubleSpinBox()
        self._daily_budget_spin.setRange(0.0, 5000.0)
        self._daily_budget_spin.setPrefix("₹ ")
        self._daily_budget_spin.setValue(self._settings.daily_budget_inr)

        cal_form.addRow("Desktop PSU Efficiency:", self._psu_eff_spin)
        cal_form.addRow("Desktop Cooling & VRM Overhead:", self._cooling_ovh_spin)
        cal_form.addRow("Desktop Shared Socket (UPS/Router/Speakers):", self._shared_socket_spin)
        cal_form.addRow("Desktop Rated PSU Capacity (DC Headroom):", self._rated_psu_spin)
        cal_form.addRow("Laptop Charger Efficiency:", self._adapter_eff_spin)
        cal_form.addRow("Laptop Built-in Screen & Board Baseline:", self._laptop_base_spin)
        cal_form.addRow("", self._bill_unplugged_chk)
        cal_form.addRow("", self._floating_pill_chk)
        cal_form.addRow("Runaway Load Alert Threshold (Desktop):", self._runaway_w_spin)
        cal_form.addRow("Runaway Sustained Duration:", self._runaway_min_spin)
        cal_form.addRow("Daily Electricity Budget Alert:", self._daily_budget_spin)
        layout.addWidget(cal_group)

        # 3. Maharashtra MSEDCL LT-I(B) Tariff Configuration
        tariff_group = QGroupBox(
            "Maharashtra MSEDCL LT-I(B) Residential Tariff (MERC FY 2026–27)"
        )
        t_v = QVBoxLayout(tariff_group)
        t_form = QFormLayout()
        t_form = QFormLayout()
        t_form.setVerticalSpacing(12)
        t_form.setHorizontalSpacing(16)

        self._eff_date_edit = QLineEdit(self._tariff.effective_date)
        self._phase_combo = QComboBox()
        self._phase_combo.addItems(["SINGLE_PHASE (₹130/mo)", "THREE_PHASE (₹435/mo)"])
        if self._tariff.phase_type == "THREE_PHASE":
            self._phase_combo.setCurrentIndex(1)

        self._inc_fixed_chk = QCheckBox("Include Monthly Fixed Charge in Standalone PC Bill")
        self._inc_fixed_chk.setChecked(self._tariff.include_fixed_charge)

        self._inc_muni_chk = QCheckBox(
            "Include Municipal Corporation Area Supplement (₹10/month)"
        )
        self._inc_muni_chk.setChecked(self._tariff.include_municipal_supplement)

        self._wheeling_spin = QDoubleSpinBox()
        self._wheeling_spin.setRange(0.0, 20.0)
        self._wheeling_spin.setDecimals(2)
        self._wheeling_spin.setPrefix("₹ ")
        self._wheeling_spin.setSuffix(" / kWh")
        self._wheeling_spin.setValue(self._tariff.wheeling_charge_per_kwh)

        self._duty_spin = QDoubleSpinBox()
        self._duty_spin.setRange(0.0, 50.0)
        self._duty_spin.setDecimals(2)
        self._duty_spin.setSuffix(" %")
        self._duty_spin.setValue(self._tariff.electricity_duty_pct)

        self._tod_chk = QCheckBox(
            "Enable Time-of-Day (ToD) Solar-Hour Rebate (09:00–17:00 IST — Smart Meters Only)"
        )
        self._tod_chk.setChecked(self._tariff.tod_solar_rebate_enabled)

        self._tod_rebate_spin = QDoubleSpinBox()
        self._tod_rebate_spin.setRange(0.0, 10.0)
        self._tod_rebate_spin.setDecimals(2)
        self._tod_rebate_spin.setPrefix("-₹ ")
        self._tod_rebate_spin.setSuffix(" / kWh")
        self._tod_rebate_spin.setValue(self._tariff.tod_solar_rebate_per_kwh)

        self._baseline_spin = QDoubleSpinBox()
        self._baseline_spin.setRange(0.0, 5000.0)
        self._baseline_spin.setSuffix(" kWh / month")
        self._baseline_spin.setValue(self._tariff.household_baseline_kwh)

        self._reset_day_spin = QSpinBox()
        self._reset_day_spin.setRange(1, 31)
        self._reset_day_spin.setValue(self._tariff.billing_reset_day)

        t_form.addRow("Tariff Effective Date (YYYY-MM-DD):", self._eff_date_edit)
        t_form.addRow("Connection Phase:", self._phase_combo)
        t_form.addRow("", self._inc_fixed_chk)
        t_form.addRow("", self._inc_muni_chk)
        t_form.addRow("Wheeling Charge:", self._wheeling_spin)
        t_form.addRow("Maharashtra Electricity Duty:", self._duty_spin)
        t_form.addRow("", self._tod_chk)
        t_form.addRow("ToD Solar-Hour Rebate Rate:", self._tod_rebate_spin)
        t_form.addRow("Household Monthly Baseline Units:", self._baseline_spin)
        t_form.addRow("Billing Cycle Reset Day (1–31):", self._reset_day_spin)
        t_v.addLayout(t_form)

        # Editable 4-Slab Energy & FAC Table
        self._slab_table = QTableWidget(len(self._tariff.slabs), 4)
        self._slab_table.setHorizontalHeaderLabels(
            [
                "From (kWh)",
                "To (kWh, blank = ∞)",
                "Energy Rate (₹/kWh)",
                "FAC Rate (₹/kWh)",
            ]
        )
        self._slab_table.setFixedHeight(200)
        self._slab_table.verticalHeader().setDefaultSectionSize(38)
        self._slab_table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Stretch
        )
        for row_idx, slab in enumerate(self._tariff.slabs):
            self._slab_table.setItem(row_idx, 0, QTableWidgetItem(f"{slab.min_kwh:.0f}"))
            self._slab_table.setItem(
                row_idx,
                1,
                QTableWidgetItem(f"{slab.max_kwh:.0f}" if slab.max_kwh is not None else ""),
            )
            self._slab_table.setItem(
                row_idx, 2, QTableWidgetItem(f"{slab.energy_rate_inr:.2f}")
            )
            self._slab_table.setItem(
                row_idx, 3, QTableWidgetItem(f"{slab.fac_rate_inr:.2f}")
            )
        t_v.addWidget(self._slab_table)
        layout.addWidget(tariff_group)

        # 4. Printed Bill Reconciliation Helper
        rec_group = QGroupBox("MSEDCL Printed Bill Reconciliation Helper")
        rec_l = QVBoxLayout(rec_group)
        rec_inputs = QHBoxLayout()

        self._rec_units_spin = QDoubleSpinBox()
        self._rec_units_spin.setRange(0.0, 20000.0)
        self._rec_units_spin.setPrefix("Billed Units: ")
        self._rec_units_spin.setSuffix(" kWh")

        self._rec_amount_spin = QDoubleSpinBox()
        self._rec_amount_spin.setRange(0.0, 200000.0)
        self._rec_amount_spin.setPrefix("Total Bill: ₹ ")

        self._rec_fac_spin = QDoubleSpinBox()
        self._rec_fac_spin.setRange(0.0, 50000.0)
        self._rec_fac_spin.setSpecialValueText("Printed FAC: Optional")
        self._rec_fac_spin.setPrefix("Printed FAC: ₹ ")

        rec_run_btn = QPushButton("Calculate Baseline")
        rec_run_btn.setProperty("class", "Secondary")
        rec_run_btn.clicked.connect(self._on_run_reconciliation)

        rec_apply_btn = QPushButton("Apply Implied Baseline")
        rec_apply_btn.clicked.connect(self._on_apply_reconciled_baseline)

        rec_inputs.addWidget(self._rec_units_spin)
        rec_inputs.addWidget(self._rec_amount_spin)
        rec_inputs.addWidget(self._rec_fac_spin)
        rec_inputs.addWidget(rec_run_btn)
        rec_inputs.addWidget(rec_apply_btn)
        rec_l.addLayout(rec_inputs)

        self._rec_output_lbl = QLabel(
            "Enter your last MSEDCL bill's total units and ₹ amount to estimate your non-PC household baseline."
        )
        self._rec_output_lbl.setWordWrap(True)
        self._rec_output_lbl.setStyleSheet("color: #CBD5E1; font-size: 11px;")
        rec_l.addWidget(self._rec_output_lbl)
        layout.addWidget(rec_group)

        # 5. Startup & Save Actions
        bottom_bar = QHBoxLayout()
        self._startup_chk = QCheckBox(
            "Run silently at Windows Logon with Elevated Sensor Access (Task Scheduler)"
        )
        self._startup_chk.setChecked(is_startup_task_enabled())
        self._startup_chk.toggled.connect(self._on_startup_toggled)

        save_btn = QPushButton("Save All Settings & Tariff")
        save_btn.clicked.connect(self._on_save_all_settings)

        bottom_bar.addWidget(self._startup_chk)
        bottom_bar.addStretch()
        bottom_bar.addWidget(save_btn)
        layout.addLayout(bottom_bar)

        scroll.setWidget(content)
        self._tabs.addTab(scroll, "Hardware, Calibration & Tariff")

    # -----------------------------------------------------------------------
    # Live Data Updates & Refresh Helpers
    # -----------------------------------------------------------------------

    def update_from_snapshot(
        self,
        snapshot: TelemetrySnapshot,
        today_bill: BillCalculationResult,
        cycle_usage: dict,
        projected_bill: ProjectedBillResult,
        settings: CalibrationSettings,
    ) -> None:
        first_snapshot = self._last_snapshot is None
        self._last_snapshot = snapshot
        self._settings = settings
        self._last_effective_rate = today_bill.effective_rate_per_kwh_inr

        self._pawnio_banner.setVisible(snapshot.pawnio_missing)

        # Sparkline append
        self._tick_counter += 1
        self._spark_x.append(float(self._tick_counter))
        self._spark_y.append(snapshot.wall_watts)
        self._spark_curve.setData(list(self._spark_x), list(self._spark_y))

        # KPI Card 1: Live Wall Draw
        self._ov_wall_w_lbl.setText(f"{snapshot.wall_watts:.1f} W")
        mode_tag = (
            "Sensor-Derived"
            if snapshot.telemetry_mode == TelemetryMode.SENSOR_DERIVED
            else "TDP-Estimated"
        )
        self._ov_burn_lbl.setText(
            f"₹{today_bill.live_burn_rate_per_hour_inr:.2f} / hr • {mode_tag}"
        )

        # KPI Card 2: Today
        self._ov_today_kwh_lbl.setText(f"{today_bill.pc_kwh:.3f} kWh")
        self._ov_today_cost_lbl.setText(
            f"Standalone: ₹{today_bill.standalone_total_inr:.2f} | "
            f"Marginal: ₹{today_bill.marginal_total_inr:.2f}"
        )

        # KPI Card 3: Billing Cycle
        cycle_kwh = float(cycle_usage.get("ac_kwh_total", 0.0))
        proj_inr = (
            projected_bill.projected_marginal_inr
            if today_bill.household_baseline_kwh > 0.0
            else projected_bill.projected_standalone_inr
        )
        self._ov_cycle_kwh_lbl.setText(f"{cycle_kwh:.2f} kWh")
        self._ov_cycle_proj_lbl.setText(
            f"Proj. End-of-Cycle: ₹{proj_inr:.2f} ({projected_bill.projected_kwh:.1f} kWh)"
        )

        # KPI Card 4: Hardware & Gauge
        self._ov_hw_main.setText(snapshot.cpu_name)
        if snapshot.gpu_state == GpuTelemetryState.NO_DISCRETE_GPU:
            gpu_txt = "No Discrete GPU"
        elif snapshot.gpu_state == GpuTelemetryState.GPU_DETECTED_NO_TELEMETRY:
            gpu_txt = f"{snapshot.gpu_name or 'GPU'} (N/A)"
        else:
            gpu_txt = f"{snapshot.gpu_name or 'GPU'} ({snapshot.gpu_watts or 0.0:.0f}W)"

        self._ov_hw_sub.setText(
            f"CPU: {snapshot.cpu_watts:.1f}W | {gpu_txt} | Mon: {snapshot.monitor_watts:.1f}W"
        )

        if snapshot.form_factor == FormFactor.DESKTOP and snapshot.psu_headroom_pct is not None:
            self._ov_hw_title.setText(f"DESKTOP PSU DC LOAD ({snapshot.psu_headroom_pct:.0f}%)")
            self._ov_gauge_bar.setValue(max(0, min(100, int(round(snapshot.psu_headroom_pct)))))
        elif snapshot.battery_present and snapshot.battery_pct is not None:
            h_txt = (
                f" • Health {snapshot.battery_health_pct:.0f}%"
                if snapshot.battery_health_pct is not None
                else ""
            )
            self._ov_hw_title.setText(f"LAPTOP BATTERY ({snapshot.battery_pct:.0f}%{h_txt})")
            self._ov_gauge_bar.setValue(max(0, min(100, int(round(snapshot.battery_pct)))))
        else:
            self._ov_hw_title.setText(f"HARDWARE ({snapshot.form_factor.value})")
            self._ov_gauge_bar.setValue(0)

        if first_snapshot:
            self._populate_hardware_inspector(snapshot)
            self._refresh_top_apps_table()
        elif self.isVisible() and self._tabs.currentIndex() == 0 and (self._tick_counter % 3 == 0):
            self._refresh_top_apps_table()

    def _on_tab_changed(self, index: int) -> None:
        if index == 0:
            self._refresh_top_apps_table()
        elif index == 1:
            self._refresh_history_tab()
        elif index == 2 and self._last_snapshot is not None:
            self._populate_hardware_inspector(self._last_snapshot)

    def _refresh_top_apps_table(self) -> None:
        now_ist = datetime.now(UTC_TZ).astimezone(LOCAL_TZ)
        today_str = now_ist.strftime("%Y-%m-%d")

        if self._app_scope_combo.currentIndex() == 0:
            rows = self._db.get_top_apps(start_date_str=today_str, end_date_str=today_str)
        else:
            cycle = self._db.get_billing_cycle_usage(
                reference_ist=now_ist, reset_day=self._tariff.billing_reset_day
            )
            rows = self._db.get_top_apps(
                start_date_str=cycle["cycle_start_date"],
                end_date_str=cycle["cycle_end_date"],
            )

        total_all_kwh = sum(float(r.get("total_kwh", 0.0)) for r in rows)
        rate = self._last_effective_rate

        self._apps_table.setSortingEnabled(False)
        self._apps_table.setRowCount(len(rows))
        for idx, r in enumerate(rows):
            name = str(r["app_name"])
            act_sec = float(r.get("active_seconds", 0.0))
            cpu_kwh = float(r.get("cpu_kwh", 0.0))
            gpu_kwh = float(r.get("gpu_kwh", 0.0))
            tot_kwh = float(r.get("total_kwh", 0.0))
            cost_inr = tot_kwh * rate
            share_pct = (tot_kwh / total_all_kwh * 100.0) if total_all_kwh > 0.0 else 0.0

            is_meta = name in (SYSTEM_IDLE_LABEL, UNATTRIBUTED_LABEL)
            time_str = "—" if is_meta else f"{act_sec / 60.0:.1f} min"

            item_name = QTableWidgetItem(name)
            if is_meta:
                item_name.setForeground(QColor("#94A3B8"))

            self._apps_table.setItem(idx, 0, item_name)
            self._apps_table.setItem(idx, 1, NumericTableWidgetItem(time_str, act_sec))
            self._apps_table.setItem(
                idx, 2, NumericTableWidgetItem(f"{cpu_kwh:.4f}", cpu_kwh)
            )
            self._apps_table.setItem(
                idx, 3, NumericTableWidgetItem(f"{gpu_kwh:.4f}", gpu_kwh)
            )
            self._apps_table.setItem(
                idx, 4, NumericTableWidgetItem(f"₹{cost_inr:.2f}", cost_inr)
            )
            self._apps_table.setItem(
                idx, 5, NumericTableWidgetItem(f"{share_pct:.1f}%", share_pct)
            )

        self._apps_table.setSortingEnabled(True)

    def _refresh_history_tab(self) -> None:
        daily_rows = self._db.get_daily_history(days=30)
        monthly_rows = self._db.get_monthly_history(months=12)

        self._hist_plot.clear()
        view_idx = self._hist_view_combo.currentIndex()

        if view_idx == 0 and daily_rows:
            x = np.arange(len(daily_rows), dtype=float)
            y = np.array([float(r["ac_kwh_total"]) for r in daily_rows], dtype=float)
            bar = pg.BarGraphItem(x=x, height=y, width=0.6, brush="#38BDF8")
            self._hist_plot.addItem(bar)
            ticks = [(i, r["date_str"][5:]) for i, r in enumerate(daily_rows)]
            self._hist_plot.getAxis("bottom").setTicks([ticks])
        elif view_idx == 1 and monthly_rows:
            x = np.arange(len(monthly_rows), dtype=float)
            y = np.array([float(r["ac_kwh_total"]) for r in monthly_rows], dtype=float)
            bar = pg.BarGraphItem(x=x, height=y, width=0.55, brush="#34D399")
            self._hist_plot.addItem(bar)
            ticks = [(i, r["month_str"]) for i, r in enumerate(monthly_rows)]
            self._hist_plot.getAxis("bottom").setTicks([ticks])
        elif view_idx == 2 and daily_rows:
            x = np.arange(len(daily_rows), dtype=float)
            cpu_y = np.array([float(r["cpu_kwh"]) for r in daily_rows], dtype=float)
            gpu_y = np.array([float(r["gpu_kwh"]) for r in daily_rows], dtype=float)
            cpu_bars = pg.BarGraphItem(x=x - 0.18, height=cpu_y, width=0.35, brush="#3B82F6")
            gpu_bars = pg.BarGraphItem(x=x + 0.18, height=gpu_y, width=0.35, brush="#F59E0B")
            self._hist_plot.addItem(cpu_bars)
            self._hist_plot.addItem(gpu_bars)
            ticks = [(i, r["date_str"][5:]) for i, r in enumerate(daily_rows)]
            self._hist_plot.getAxis("bottom").setTicks([ticks])

        # Populate Daily Log Table (most recent first)
        rev_rows = list(reversed(daily_rows))
        self._hist_table.setSortingEnabled(False)
        self._hist_table.setRowCount(len(rev_rows))
        for idx, r in enumerate(rev_rows):
            ac_kwh = float(r["ac_kwh_total"])
            sol_kwh = float(r["ac_kwh_solar"])
            cpu_kwh = float(r["cpu_kwh"])
            gpu_kwh = float(r["gpu_kwh"])
            mon_kwh = float(r["monitor_kwh"])
            peak_w = float(r["peak_wall_w"])
            bill = calculate_maharashtra_bill(
                pc_kwh=ac_kwh,
                pc_solar_kwh=sol_kwh,
                profile=self._tariff,
                prorate_fixed_days=1.0 / 30.0,
            )
            self._hist_table.setItem(idx, 0, QTableWidgetItem(r["date_str"]))
            self._hist_table.setItem(idx, 1, NumericTableWidgetItem(f"{ac_kwh:.3f}", ac_kwh))
            self._hist_table.setItem(idx, 2, NumericTableWidgetItem(f"{sol_kwh:.3f}", sol_kwh))
            self._hist_table.setItem(idx, 3, NumericTableWidgetItem(f"{cpu_kwh:.3f}", cpu_kwh))
            self._hist_table.setItem(idx, 4, NumericTableWidgetItem(f"{gpu_kwh:.3f}", gpu_kwh))
            self._hist_table.setItem(idx, 5, NumericTableWidgetItem(f"{mon_kwh:.3f}", mon_kwh))
            self._hist_table.setItem(idx, 6, NumericTableWidgetItem(f"{peak_w:.0f}W", peak_w))
            self._hist_table.setItem(
                idx,
                7,
                NumericTableWidgetItem(
                    f"₹{bill.standalone_total_inr:.2f}", bill.standalone_total_inr
                ),
            )
            self._hist_table.setItem(
                idx,
                8,
                NumericTableWidgetItem(
                    f"₹{bill.marginal_total_inr:.2f}", bill.marginal_total_inr
                ),
            )
        self._hist_table.setSortingEnabled(True)

    def _populate_hardware_inspector(self, snapshot: TelemetrySnapshot) -> None:
        gpu_desc = {
            GpuTelemetryState.NO_DISCRETE_GPU: "None Installed (Integrated Graphics Only)",
            GpuTelemetryState.GPU_DETECTED_NO_TELEMETRY: f"{snapshot.gpu_name or 'Discrete GPU'} (Detected — Power Sensor Unavailable)",
            GpuTelemetryState.GPU_DETECTED_ACTIVE: f"{snapshot.gpu_name or 'Discrete GPU'} (Active Telemetry)",
        }[snapshot.gpu_state]

        bat_desc = "Not Present (Desktop)"
        if snapshot.battery_present:
            h_str = (
                f"{snapshot.battery_health_pct:.1f}%"
                if snapshot.battery_health_pct is not None
                else "Unavailable"
            )
            bat_desc = f"Present (Health: {h_str})"

        self._hw_summary_lbl.setText(
            f"Form Factor: {snapshot.form_factor.value}   |   "
            f"CPU: {snapshot.cpu_name} ({snapshot.telemetry_mode.value})\n"
            f"Discrete GPU: {gpu_desc}   |   Battery: {bat_desc}"
        )

        # Clear existing monitor override rows
        while self._monitors_container.count():
            child = self._monitors_container.takeAt(0)
            if child.widget():
                child.widget().deleteLater()
        self._monitor_spinboxes.clear()

        if not snapshot.external_monitors:
            lbl = QLabel("No monitors detected via WMI / Display APIs.")
            lbl.setStyleSheet("color: #94A3B8;")
            self._monitors_container.addWidget(lbl)
            return

        for mon in snapshot.external_monitors:
            row_w = QWidget()
            row_l = QHBoxLayout(row_w)
            row_l.setContentsMargins(0, 2, 0, 2)
            lbl = QLabel(mon.display_label)
            spin = QDoubleSpinBox()
            spin.setRange(0.0, 300.0)
            spin.setSuffix(" W (Est.)")
            spin.setValue(mon.estimated_watts)
            if mon.is_internal:
                spin.setEnabled(False)
                spin.setToolTip("Internal laptop screen is already included in battery/system draw.")
            else:
                self._monitor_spinboxes[mon.monitor_id] = spin
            row_l.addWidget(lbl, 1)
            row_l.addWidget(spin)
            self._monitors_container.addWidget(row_w)

    # -----------------------------------------------------------------------
    # Settings Actions
    # -----------------------------------------------------------------------

    def _on_export_csv(self) -> None:
        default_name = f"pc_power_usage_{datetime.now(LOCAL_TZ).strftime('%Y%m%d')}.csv"
        file_path, _ = QFileDialog.getSaveFileName(
            self,
            "Export Daily Power Usage CSV",
            str(Path.home() / "Desktop" / default_name),
            "CSV Files (*.csv)",
        )
        if not file_path:
            return
        count = self._db.export_daily_csv(Path(file_path), self._tariff)
        QMessageBox.information(
            self,
            "CSV Export Complete",
            f"Exported {count} daily records to:\n{file_path}",
        )

    def _on_run_reconciliation(self) -> None:
        cycle = self._db.get_billing_cycle_usage(reset_day=self._tariff.billing_reset_day)
        pc_kwh = float(cycle.get("ac_kwh_total", 0.0))
        printed_fac = (
            self._rec_fac_spin.value() if self._rec_fac_spin.value() > 0.0 else None
        )
        res = reconcile_with_printed_bill(
            total_billed_units_kwh=self._rec_units_spin.value(),
            total_bill_amount_inr=self._rec_amount_spin.value(),
            profile=self._tariff,
            pc_measured_kwh=pc_kwh,
            printed_fac_inr=printed_fac,
        )
        self._last_reconciled_baseline = res.implied_household_baseline_kwh
        self._rec_output_lbl.setText(res.explanation)

    def _on_apply_reconciled_baseline(self) -> None:
        self._baseline_spin.setValue(self._last_reconciled_baseline)
        QMessageBox.information(
            self,
            "Baseline Updated",
            f"Set Household Monthly Baseline to {self._last_reconciled_baseline:.1f} kWh.\n"
            "Click 'Save All Settings & Tariff' to persist.",
        )

    def _on_startup_toggled(self, checked: bool) -> None:
        ok, msg = set_startup_task_enabled(checked)
        if not ok:
            self._startup_chk.blockSignals(True)
            self._startup_chk.setChecked(not checked)
            self._startup_chk.blockSignals(False)
            QMessageBox.warning(self, "Startup Task Error", msg)

    def _on_save_all_settings(self) -> None:
        # Collect monitor overrides
        overrides = dict(self._settings.monitor_watt_overrides)
        for mon_id, spin in self._monitor_spinboxes.items():
            overrides[mon_id] = float(spin.value())

        rated_psu = self._rated_psu_spin.value()
        new_settings = CalibrationSettings(
            psu_efficiency_pct=self._psu_eff_spin.value(),
            cooling_vrm_overhead_w=self._cooling_ovh_spin.value(),
            shared_socket_w=self._shared_socket_spin.value(),
            rated_psu_capacity_w=rated_psu if rated_psu > 0.0 else None,
            desktop_cpu_idle_floor_w=self._settings.desktop_cpu_idle_floor_w,
            discrete_gpu_idle_floor_w=self._settings.discrete_gpu_idle_floor_w,
            adapter_efficiency_pct=self._adapter_eff_spin.value(),
            laptop_system_display_baseline_w=self._laptop_base_spin.value(),
            bill_unplugged_battery=self._bill_unplugged_chk.isChecked(),
            laptop_cpu_idle_floor_w=self._settings.laptop_cpu_idle_floor_w,
            monitor_watt_overrides=overrides,
            desktop_green_max_w=self._settings.desktop_green_max_w,
            desktop_amber_max_w=self._settings.desktop_amber_max_w,
            laptop_green_max_w=self._settings.laptop_green_max_w,
            laptop_amber_max_w=self._settings.laptop_amber_max_w,
            show_floating_pill=self._floating_pill_chk.isChecked(),
            runaway_threshold_desktop_w=self._runaway_w_spin.value(),
            runaway_threshold_laptop_w=self._settings.runaway_threshold_laptop_w,
            runaway_duration_minutes=self._runaway_min_spin.value(),
            daily_budget_inr=self._daily_budget_spin.value(),
            psu_headroom_warn_pct=self._settings.psu_headroom_warn_pct,
            psu_headroom_duration_sec=self._settings.psu_headroom_duration_sec,
            alert_cooldown_minutes=self._settings.alert_cooldown_minutes,
        )

        # Parse slabs from table
        parsed_slabs: List[TariffSlab] = []
        for row_idx in range(self._slab_table.rowCount()):
            try:
                min_u = float(self._slab_table.item(row_idx, 0).text().strip() or "0")
                max_txt = self._slab_table.item(row_idx, 1).text().strip()
                max_u = float(max_txt) if max_txt else None
                rate_u = float(self._slab_table.item(row_idx, 2).text().strip() or "0")
                fac_u = float(self._slab_table.item(row_idx, 3).text().strip() or "0")
                parsed_slabs.append(TariffSlab(min_u, max_u, rate_u, fac_u))
            except Exception as exc:
                QMessageBox.warning(
                    self,
                    "Invalid Tariff Slab",
                    f"Please check numeric values in slab row {row_idx + 1}: {exc}",
                )
                return

        phase_str = (
            "THREE_PHASE"
            if self._phase_combo.currentIndex() == 1
            else "SINGLE_PHASE"
        )
        new_tariff = TariffProfile(
            effective_date=self._eff_date_edit.text().strip() or "2026-04-01",
            provider_name=self._tariff.provider_name,
            category_name=self._tariff.category_name,
            slabs=parsed_slabs if parsed_slabs else self._tariff.slabs,
            wheeling_charge_per_kwh=self._wheeling_spin.value(),
            phase_type=phase_str,
            fixed_charge_single_phase_inr=self._tariff.fixed_charge_single_phase_inr,
            fixed_charge_three_phase_inr=self._tariff.fixed_charge_three_phase_inr,
            include_fixed_charge=self._inc_fixed_chk.isChecked(),
            municipal_corp_supplement_inr=self._tariff.municipal_corp_supplement_inr,
            include_municipal_supplement=self._inc_muni_chk.isChecked(),
            electricity_duty_pct=self._duty_spin.value(),
            tod_solar_rebate_enabled=self._tod_chk.isChecked(),
            tod_solar_rebate_per_kwh=self._tod_rebate_spin.value(),
            household_baseline_kwh=self._baseline_spin.value(),
            billing_reset_day=self._reset_day_spin.value(),
        )

        self._settings = new_settings
        self._tariff = new_tariff
        self._db.save_calibration_settings(new_settings)
        self._db.save_tariff_profile(new_tariff)
        self.settings_updated.emit(new_settings, new_tariff)

        QMessageBox.information(
            self,
            "Settings Saved",
            "Calibration and Maharashtra MSEDCL tariff settings have been saved and applied.",
        )