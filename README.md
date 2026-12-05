# PC Power Tracker (Windows 10/11 — Maharashtra Tariff Edition)

A Windows desktop application built in Python (`PySide6` + `LibreHardwareMonitorLib` + `SQLite`) that tracks live PC and laptop power consumption in Watts, attributes per-application CPU/GPU electricity usage, displays live wattage directly on the Windows Taskbar, and calculates daily and monthly electricity bills using **MERC's FY 2026–27 MSEDCL LT-I(B) residential tariff rules** (INR `₹`).

---

## Key Features

- **Zero-Config Desktop & Laptop Auto-Detection:** Automatically detects whether it is running on a desktop PC or a laptop at startup and adapts power equations, offsets, and capacity gauges automatically.
- **Plug-and-Play Future Discrete GPU Support:** Runs cleanly today on integrated graphics (`Intel UHD / Iris / AMD Radeon iGPU`) and automatically detects an NVIDIA, AMD, or Intel Arc discrete GPU the first time you boot with one installed—logging `gpu_watts` separately and revealing GPU power-limit controls with zero code updates.
- **Non-Overlapping Hardware Telemetry:** Reads `CPU Package` RAPL sensors (without double-counting cores or iGPU), discrete GPU board power (`NVML` / `LibreHardwareMonitorLib`), and laptop Smart Battery signed charge/discharge rates (`IOCTL_BATTERY_QUERY_STATUS`).
- **Multi-Monitor Auto-Detection & Session Display Sleep Hook:** Detects external monitors via WMI/EDID (excluding internal laptop screens from double-counting) and drops external monitor draw to `0.5W` standby automatically when Windows turns off the display (`GUID_SESSION_DISPLAY_STATUS`).
- **Live Windows Taskbar Readout + Dual UI:**
  - Color-coded numeric wattage tray icon updating every 2 seconds + optional always-on-top **Floating Taskbar Mini-Pill** for Windows 11.
  - **System Tray Quick Flyout (Single-Click):** Live component breakdown, PSU DC headroom or Battery Health bar, today/cycle cost, Eco/Balanced/Turbo CPU switcher, GPU power-limit slider, and persistent **Session Run Meter**.
  - **Full Analytics Dashboard (Double-Click):** 60-second live sparkline, **Top Power Hogs** (per-app CPU+GPU cost breakdown), 30-day & 12-month bar charts, stacked CPU vs. GPU upgrade comparison, CSV export, and tariff settings.
- **MERC FY 2026–27 MSEDCL LT-I(B) Residential Billing Engine:**
  - Progressive telescopic slabs (`1–100: ₹3.96`, `101–300: ₹10.80`, `301–500: ₹15.03`, `500+: ₹17.53/kWh`), separate Wheeling Charge (`₹1.60/kWh`), Single-Phase (`₹130/mo`) & Three-Phase (`₹435/mo`) fixed charges, optional `₹10/mo` Municipal Corporation supplement, editable slab/month FAC, and **16% Maharashtra Electricity Duty**.
  - Optional **Time-of-Day (ToD) Solar-Hour Rebate (`09:00–17:00 IST`, `-₹0.85/kWh`)** toggle (`OFF` by default for standard meters), **Household Baseline Slab Mode**, and **Printed Bill Reconciliation Helper**.

---

## Prerequisites & Installation

### 1. Windows 11 Sensor Driver (`PawnIO`)

On Windows 11, reading Intel/AMD RAPL processor wattage registers requires the signed open-source **PawnIO** driver. Install it once from an Administrator Command Prompt or PowerShell:

```bat
winget install PawnIO
```
