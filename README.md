# ⚡ WattScope (PC Power Tracker)

[![CI Build](https://github.com/dasarwarshubham/WattScope/actions/workflows/ci.yml/badge.svg)](https://github.com/dasarwarshubham/WattScope/actions/workflows/ci.yml)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%20%2F%2011%20x64-0078D4?logo=windows)](https://dasarwarshubham.github.io/WattScope/)
[![Python](https://img.shields.io/badge/Python-3.11%20%7C%203.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-LGPL--3.0-22C55E)](LICENSE)

**WattScope** is a lightweight Windows 10/11 desktop utility that monitors real-time PC wattage in your System Tray, attributes energy usage to individual running applications, and calculates electricity bills using progressive slab tariffs.

👉 **[Download Latest Windows Build (`.zip`)](https://dasarwarshubham.github.io/WattScope/)** — _No Python installation required._

---

## ✨ Key Features

- **Live System Tray Wattage Badge & Quick Flyout:** Color-coded real-time numeric wattage icon (`W`) in the Windows notification area, an optional draggable **Floating Mini-Pill**, and a one-click flyout showing CPU/GPU/Monitor power breakdown, live burn rate (`₹/hr`), CPU Eco/Balanced/Turbo power profiles, and a session stopwatch.
- **Hardware Sensor Telemetry (Zero Double-Counting):** Reads Intel/AMD CPU Package power via `LibreHardwareMonitorLib` (`PawnIO` driver) and NVIDIA GPU power via `NVML` (`pynvml`), automatically excluding sub-component sensors (`CPU Cores`, `iGPU`) so watts are never counted twice. Falls back gracefully to a load-calibrated TDP model when MSR sensors are unavailable.
- **Per-Application Power Hogs:** Samples foreground window focus and per-process CPU/GPU deltas every second to attribute active energy consumption (`kWh`) and electricity cost (`₹`) to individual applications while isolating background OS overhead.
- **Progressive Slab Electricity Billing Engine:** Supports telescopic energy slabs, wheeling charges, single-phase / three-phase fixed charges, electricity duty, daytime solar rebates, and **Standalone vs. Marginal** cost modeling (defaulting to Maharashtra MSEDCL LT-I(B) FY 2026–27 tariff rules, with editable slabs for any state or utility).
- **Adjustable Live & Historical Charts:** Real-time IST (`Asia/Kolkata`) scrolling power chart with `60 sec` / `5 min` / `15 min` windows, draggable `QSplitter` resize handles, daily/monthly bar charts, CSV export, and a **GPU Upgrade Cost Simulator**.
- **Local-First SQLite Storage:** Stores second-level telemetry, hourly rollups, and per-app usage atomically in `%APPDATA%\PCPowerTracker\power_usage.db` with automatic retention cleanup.

---

## 🚀 Quick Start (Standalone Windows `.exe`)

1. Open the **[WattScope Download Page](https://dasarwarshubham.github.io/WattScope/)** and click **Download for Windows (x64 .zip)**.
2. Extract `PCPowerTracker-win64.zip` to a folder (for example, `C:\Apps\PCPowerTracker\`).
3. _(Recommended for exact Intel/AMD CPU Package wattage on Windows 11)_ Install the signed **PawnIO** kernel driver once in an Administrator terminal:
   ```bat
   winget install PawnIO
   ```
