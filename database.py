"""
database.py
Thread-safe raw SQLite persistence layer (WAL mode, zero ORM):
- UTC ISO-8601 timestamps for raw minute telemetry (auto-pruned after 90 days)
- Asia/Kolkata (IST) daily summaries & per-app CPU/GPU energy rollups (retained indefinitely)
- Persistent Session Cost Stopwatch ("Run Meter") across restarts
- Effective-dated Maharashtra tariff schedules & settings storage
- Crash-recovery power-plan backup persistence and CSV export
"""

from __future__ import annotations

import csv
import json
import logging
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from config import (
    CalibrationSettings,
    DB_FLUSH_INTERVAL_SECONDS,
    LOCAL_TZ,
    RAW_MINUTE_RETENTION_DAYS,
    TariffProfile,
    UTC_TZ,
    get_db_path,
)
from process_tracker import AppEnergySlice
from telemetry import EnergyBucket, TelemetrySnapshot, get_billing_cycle_id

logger = logging.getLogger(__name__)


@dataclass
class SessionStopwatchState:
    is_running: bool
    elapsed_seconds: float
    ac_kwh: float
    ac_kwh_solar: float
    battery_dc_kwh: float
    peak_w: float
    started_at_utc: Optional[str]


@dataclass
class _MinuteAccumulator:
    power_source: str
    telemetry_mode: str
    cpu_w_weighted_sum: float = 0.0
    gpu_w_weighted_sum: float = 0.0
    gpu_w_weight: float = 0.0
    bat_rate_weighted_sum: float = 0.0
    bat_rate_weight: float = 0.0
    monitor_w_weighted_sum: float = 0.0
    overhead_w_weighted_sum: float = 0.0
    wall_w_weighted_sum: float = 0.0
    total_weight_sec: float = 0.0
    sample_count: int = 0
    ac_kwh_total: float = 0.0
    ac_kwh_solar: float = 0.0
    battery_dc_kwh: float = 0.0


@dataclass
class _DailyAccumulator:
    ac_kwh_total: float = 0.0
    ac_kwh_solar: float = 0.0
    battery_dc_kwh: float = 0.0
    cpu_kwh: float = 0.0
    gpu_kwh: float = 0.0
    monitor_kwh: float = 0.0
    overhead_kwh: float = 0.0
    peak_wall_w: float = 0.0
    active_seconds: float = 0.0


@dataclass
class _AppDailyAccumulator:
    active_seconds: float = 0.0
    cpu_kwh: float = 0.0
    gpu_kwh: float = 0.0


class PowerDatabase:
    """
    SQLite WAL database manager with in-memory write batching, automatic read-consistency
    flushing, 90-day raw minute pruning, and CSV export.
    """

    def __init__(self, db_path: Optional[Path | str] = None) -> None:
        if db_path is None:
            self._db_path_str = str(get_db_path())
        elif str(db_path) == ":memory:":
            self._db_path_str = ":memory:"
        else:
            p = Path(db_path)
            p.parent.mkdir(parents=True, exist_ok=True)
            self._db_path_str = str(p)

        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            self._db_path_str,
            check_same_thread=False,
            isolation_level=None,  # Explicit transaction control
        )
        self._conn.row_factory = sqlite3.Row
        self._configure_pragmas()
        self._create_schema()

        # In-memory write batch buffers
        self._minute_buf: Dict[str, _MinuteAccumulator] = {}
        self._daily_buf: Dict[str, _DailyAccumulator] = {}
        self._app_buf: Dict[Tuple[str, str], _AppDailyAccumulator] = {}
        self._last_flush_mono = time.monotonic()

    def _configure_pragmas(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA synchronous=NORMAL;")
            cur.execute("PRAGMA busy_timeout=5000;")
            cur.execute("PRAGMA foreign_keys=ON;")
            cur.close()

    def _create_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            try:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS telemetry_minute (
                        ts_minute TEXT PRIMARY KEY,
                        power_source TEXT NOT NULL,
                        telemetry_mode TEXT NOT NULL,
                        cpu_w REAL NOT NULL,
                        gpu_w REAL,
                        battery_rate_w REAL,
                        monitor_w REAL NOT NULL,
                        overhead_w REAL NOT NULL,
                        wall_w REAL NOT NULL,
                        ac_kwh_total REAL NOT NULL,
                        ac_kwh_solar REAL NOT NULL,
                        battery_dc_kwh REAL NOT NULL,
                        sample_count INTEGER NOT NULL DEFAULT 1
                    );
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS daily_summary (
                        date_str TEXT PRIMARY KEY,
                        ac_kwh_total REAL NOT NULL DEFAULT 0.0,
                        ac_kwh_solar REAL NOT NULL DEFAULT 0.0,
                        battery_dc_kwh REAL NOT NULL DEFAULT 0.0,
                        cpu_kwh REAL NOT NULL DEFAULT 0.0,
                        gpu_kwh REAL NOT NULL DEFAULT 0.0,
                        monitor_kwh REAL NOT NULL DEFAULT 0.0,
                        overhead_kwh REAL NOT NULL DEFAULT 0.0,
                        peak_wall_w REAL NOT NULL DEFAULT 0.0,
                        active_seconds REAL NOT NULL DEFAULT 0.0
                    );
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS app_usage_daily (
                        date_str TEXT NOT NULL,
                        app_name TEXT NOT NULL,
                        active_seconds REAL NOT NULL DEFAULT 0.0,
                        cpu_kwh REAL NOT NULL DEFAULT 0.0,
                        gpu_kwh REAL NOT NULL DEFAULT 0.0,
                        PRIMARY KEY (date_str, app_name)
                    );
                    """
                )
                cur.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_app_usage_date
                    ON app_usage_daily(date_str);
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS session_stopwatch (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        is_running INTEGER NOT NULL DEFAULT 0,
                        elapsed_seconds REAL NOT NULL DEFAULT 0.0,
                        ac_kwh REAL NOT NULL DEFAULT 0.0,
                        ac_kwh_solar REAL NOT NULL DEFAULT 0.0,
                        battery_dc_kwh REAL NOT NULL DEFAULT 0.0,
                        peak_w REAL NOT NULL DEFAULT 0.0,
                        started_at TEXT
                    );
                    """
                )
                cur.execute(
                    """
                    INSERT OR IGNORE INTO session_stopwatch
                        (id, is_running, elapsed_seconds, ac_kwh, ac_kwh_solar, battery_dc_kwh, peak_w, started_at)
                    VALUES (1, 0, 0.0, 0.0, 0.0, 0.0, 0.0, NULL);
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS app_settings (
                        key TEXT PRIMARY KEY,
                        value_json TEXT NOT NULL
                    );
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS tariff_schedules (
                        effective_date TEXT PRIMARY KEY,
                        profile_json TEXT NOT NULL
                    );
                    """
                )
                cur.execute("COMMIT;")
            except Exception:
                cur.execute("ROLLBACK;")
                raise
            finally:
                cur.close()

    # -----------------------------------------------------------------------
    # Snapshot Ingestion & Batch Flushing
    # -----------------------------------------------------------------------

    def record_snapshot(self, snapshot: TelemetrySnapshot) -> None:
        """
        Accumulate a TelemetrySnapshot into minute, daily, per-app, and active
        stopwatch buffers, flushing to SQLite automatically every DB_FLUSH_INTERVAL_SECONDS.
        """
        with self._lock:
            ts_utc = snapshot.timestamp_utc.astimezone(UTC_TZ)
            ts_minute = ts_utc.strftime("%Y-%m-%dT%H:%M:00Z")
            weight = max(0.1, snapshot.delta_seconds)

            m_acc = self._minute_buf.get(ts_minute)
            if m_acc is None:
                m_acc = _MinuteAccumulator(
                    power_source=snapshot.power_source.value,
                    telemetry_mode=snapshot.telemetry_mode.value,
                )
                self._minute_buf[ts_minute] = m_acc
            else:
                m_acc.power_source = snapshot.power_source.value
                m_acc.telemetry_mode = snapshot.telemetry_mode.value

            m_acc.cpu_w_weighted_sum += snapshot.cpu_watts * weight
            if snapshot.gpu_watts is not None:
                m_acc.gpu_w_weighted_sum += snapshot.gpu_watts * weight
                m_acc.gpu_w_weight += weight
            if snapshot.battery_rate_w is not None:
                m_acc.bat_rate_weighted_sum += snapshot.battery_rate_w * weight
                m_acc.bat_rate_weight += weight
            m_acc.monitor_w_weighted_sum += snapshot.monitor_watts * weight
            m_acc.overhead_w_weighted_sum += snapshot.overhead_watts * weight
            m_acc.wall_w_weighted_sum += snapshot.wall_watts * weight
            m_acc.total_weight_sec += weight
            m_acc.sample_count += 1
            m_acc.ac_kwh_total += snapshot.ac_kwh_delta
            m_acc.ac_kwh_solar += snapshot.ac_kwh_solar_delta
            m_acc.battery_dc_kwh += snapshot.battery_dc_kwh_delta

            # Daily IST rollups from proportional EnergyBuckets
            for bucket in snapshot.energy_buckets:
                d_acc = self._daily_buf.get(bucket.date_str)
                if d_acc is None:
                    d_acc = _DailyAccumulator()
                    self._daily_buf[bucket.date_str] = d_acc
                d_acc.ac_kwh_total += bucket.ac_kwh
                d_acc.ac_kwh_solar += bucket.ac_kwh_solar
                d_acc.battery_dc_kwh += bucket.battery_dc_kwh
                d_acc.cpu_kwh += bucket.cpu_kwh
                d_acc.gpu_kwh += bucket.gpu_kwh
                d_acc.monitor_kwh += bucket.monitor_kwh
                d_acc.overhead_kwh += bucket.overhead_kwh
                d_acc.active_seconds += bucket.duration_seconds
                if snapshot.wall_watts > d_acc.peak_wall_w:
                    d_acc.peak_wall_w = snapshot.wall_watts

            # Per-app daily rollups attributed across IST buckets proportionally
            if snapshot.delta_seconds > 0.0 and snapshot.per_app_allocations:
                self._accumulate_app_slices(snapshot.energy_buckets, snapshot.per_app_allocations)

            # Update persistent Session Stopwatch if currently running
            if snapshot.delta_seconds > 0.0:
                self._update_running_stopwatch_locked(snapshot)

            now_mono = time.monotonic()
            if (now_mono - self._last_flush_mono) >= DB_FLUSH_INTERVAL_SECONDS:
                self.flush()

    def _accumulate_app_slices(
        self, buckets: List[EnergyBucket], app_slices: List[AppEnergySlice]
    ) -> None:
        total_dur = sum(b.duration_seconds for b in buckets)
        if total_dur <= 0.0:
            return
        for bucket in buckets:
            ratio = bucket.duration_seconds / total_dur
            if ratio <= 0.0:
                continue
            for sl in app_slices:
                key = (bucket.date_str, sl.app_name)
                acc = self._app_buf.get(key)
                if acc is None:
                    acc = _AppDailyAccumulator()
                    self._app_buf[key] = acc
                acc.active_seconds += sl.active_seconds * ratio
                acc.cpu_kwh += sl.cpu_kwh * ratio
                acc.gpu_kwh += sl.gpu_kwh * ratio

    def flush(self) -> None:
        """Atomically persist all buffered minute, daily, and per-app deltas to SQLite."""
        with self._lock:
            if not self._minute_buf and not self._daily_buf and not self._app_buf:
                self._last_flush_mono = time.monotonic()
                return

            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            try:
                for ts_minute, m in self._minute_buf.items():
                    w = max(0.1, m.total_weight_sec)
                    avg_cpu_w = m.cpu_w_weighted_sum / w
                    avg_gpu_w = (
                        (m.gpu_w_weighted_sum / m.gpu_w_weight)
                        if m.gpu_w_weight > 0.0
                        else None
                    )
                    avg_bat_w = (
                        (m.bat_rate_weighted_sum / m.bat_rate_weight)
                        if m.bat_rate_weight > 0.0
                        else None
                    )
                    avg_mon_w = m.monitor_w_weighted_sum / w
                    avg_ovh_w = m.overhead_w_weighted_sum / w
                    avg_wall_w = m.wall_w_weighted_sum / w

                    cur.execute(
                        """
                        INSERT INTO telemetry_minute (
                            ts_minute, power_source, telemetry_mode,
                            cpu_w, gpu_w, battery_rate_w, monitor_w, overhead_w, wall_w,
                            ac_kwh_total, ac_kwh_solar, battery_dc_kwh, sample_count
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(ts_minute) DO UPDATE SET
                            power_source = excluded.power_source,
                            telemetry_mode = excluded.telemetry_mode,
                            cpu_w = ((telemetry_minute.cpu_w * telemetry_minute.sample_count) + (excluded.cpu_w * excluded.sample_count))
                                    / (telemetry_minute.sample_count + excluded.sample_count),
                            gpu_w = CASE
                                WHEN excluded.gpu_w IS NULL THEN telemetry_minute.gpu_w
                                WHEN telemetry_minute.gpu_w IS NULL THEN excluded.gpu_w
                                ELSE ((telemetry_minute.gpu_w * telemetry_minute.sample_count) + (excluded.gpu_w * excluded.sample_count))
                                     / (telemetry_minute.sample_count + excluded.sample_count)
                            END,
                            battery_rate_w = CASE
                                WHEN excluded.battery_rate_w IS NULL THEN telemetry_minute.battery_rate_w
                                WHEN telemetry_minute.battery_rate_w IS NULL THEN excluded.battery_rate_w
                                ELSE ((telemetry_minute.battery_rate_w * telemetry_minute.sample_count) + (excluded.battery_rate_w * excluded.sample_count))
                                     / (telemetry_minute.sample_count + excluded.sample_count)
                            END,
                            monitor_w = ((telemetry_minute.monitor_w * telemetry_minute.sample_count) + (excluded.monitor_w * excluded.sample_count))
                                        / (telemetry_minute.sample_count + excluded.sample_count),
                            overhead_w = ((telemetry_minute.overhead_w * telemetry_minute.sample_count) + (excluded.overhead_w * excluded.sample_count))
                                         / (telemetry_minute.sample_count + excluded.sample_count),
                            wall_w = ((telemetry_minute.wall_w * telemetry_minute.sample_count) + (excluded.wall_w * excluded.sample_count))
                                     / (telemetry_minute.sample_count + excluded.sample_count),
                            ac_kwh_total = telemetry_minute.ac_kwh_total + excluded.ac_kwh_total,
                            ac_kwh_solar = telemetry_minute.ac_kwh_solar + excluded.ac_kwh_solar,
                            battery_dc_kwh = telemetry_minute.battery_dc_kwh + excluded.battery_dc_kwh,
                            sample_count = telemetry_minute.sample_count + excluded.sample_count;
                        """,
                        (
                            ts_minute,
                            m.power_source,
                            m.telemetry_mode,
                            round(avg_cpu_w, 3),
                            round(avg_gpu_w, 3) if avg_gpu_w is not None else None,
                            round(avg_bat_w, 3) if avg_bat_w is not None else None,
                            round(avg_mon_w, 3),
                            round(avg_ovh_w, 3),
                            round(avg_wall_w, 3),
                            m.ac_kwh_total,
                            m.ac_kwh_solar,
                            m.battery_dc_kwh,
                            m.sample_count,
                        ),
                    )

                for date_str, d in self._daily_buf.items():
                    cur.execute(
                        """
                        INSERT INTO daily_summary (
                            date_str, ac_kwh_total, ac_kwh_solar, battery_dc_kwh,
                            cpu_kwh, gpu_kwh, monitor_kwh, overhead_kwh,
                            peak_wall_w, active_seconds
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(date_str) DO UPDATE SET
                            ac_kwh_total = daily_summary.ac_kwh_total + excluded.ac_kwh_total,
                            ac_kwh_solar = daily_summary.ac_kwh_solar + excluded.ac_kwh_solar,
                            battery_dc_kwh = daily_summary.battery_dc_kwh + excluded.battery_dc_kwh,
                            cpu_kwh = daily_summary.cpu_kwh + excluded.cpu_kwh,
                            gpu_kwh = daily_summary.gpu_kwh + excluded.gpu_kwh,
                            monitor_kwh = daily_summary.monitor_kwh + excluded.monitor_kwh,
                            overhead_kwh = daily_summary.overhead_kwh + excluded.overhead_kwh,
                            peak_wall_w = MAX(daily_summary.peak_wall_w, excluded.peak_wall_w),
                            active_seconds = daily_summary.active_seconds + excluded.active_seconds;
                        """,
                        (
                            date_str,
                            d.ac_kwh_total,
                            d.ac_kwh_solar,
                            d.battery_dc_kwh,
                            d.cpu_kwh,
                            d.gpu_kwh,
                            d.monitor_kwh,
                            d.overhead_kwh,
                            round(d.peak_wall_w, 2),
                            d.active_seconds,
                        ),
                    )

                for (date_str, app_name), a in self._app_buf.items():
                    cur.execute(
                        """
                        INSERT INTO app_usage_daily (
                            date_str, app_name, active_seconds, cpu_kwh, gpu_kwh
                        )
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(date_str, app_name) DO UPDATE SET
                            active_seconds = app_usage_daily.active_seconds + excluded.active_seconds,
                            cpu_kwh = app_usage_daily.cpu_kwh + excluded.cpu_kwh,
                            gpu_kwh = app_usage_daily.gpu_kwh + excluded.gpu_kwh;
                        """,
                        (date_str, app_name, a.active_seconds, a.cpu_kwh, a.gpu_kwh),
                    )

                cur.execute("COMMIT;")
                self._minute_buf.clear()
                self._daily_buf.clear()
                self._app_buf.clear()
                self._last_flush_mono = time.monotonic()
            except Exception:
                cur.execute("ROLLBACK;")
                raise
            finally:
                cur.close()

    def prune_old_minute_data(self, retention_days: int = RAW_MINUTE_RETENTION_DAYS) -> int:
        """Delete raw minute rows older than retention_days while keeping daily summaries forever."""
        cutoff_utc = datetime.now(UTC_TZ) - timedelta(days=max(1, retention_days))
        cutoff_str = cutoff_utc.strftime("%Y-%m-%dT%H:%M:00Z")
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            try:
                cur.execute(
                    "DELETE FROM telemetry_minute WHERE ts_minute < ?;",
                    (cutoff_str,),
                )
                deleted = cur.rowcount
                cur.execute("COMMIT;")
                return max(0, deleted)
            except Exception:
                cur.execute("ROLLBACK;")
                raise
            finally:
                cur.close()

    # -----------------------------------------------------------------------
    # Session Cost Stopwatch ("Run Meter")
    # -----------------------------------------------------------------------

    def _update_running_stopwatch_locked(self, snapshot: TelemetrySnapshot) -> None:
        cur = self._conn.cursor()
        row = cur.execute(
            "SELECT is_running FROM session_stopwatch WHERE id = 1;"
        ).fetchone()
        if row and int(row["is_running"]) == 1:
            cur.execute(
                """
                UPDATE session_stopwatch SET
                    elapsed_seconds = elapsed_seconds + ?,
                    ac_kwh = ac_kwh + ?,
                    ac_kwh_solar = ac_kwh_solar + ?,
                    battery_dc_kwh = battery_dc_kwh + ?,
                    peak_w = MAX(peak_w, ?)
                WHERE id = 1;
                """,
                (
                    snapshot.delta_seconds,
                    snapshot.ac_kwh_delta,
                    snapshot.ac_kwh_solar_delta,
                    snapshot.battery_dc_kwh_delta,
                    round(snapshot.wall_watts, 2),
                ),
            )
        cur.close()

    def get_stopwatch_state(self) -> SessionStopwatchState:
        with self._lock:
            cur = self._conn.cursor()
            row = cur.execute("SELECT * FROM session_stopwatch WHERE id = 1;").fetchone()
            cur.close()
            if not row:
                return SessionStopwatchState(False, 0.0, 0.0, 0.0, 0.0, 0.0, None)
            return SessionStopwatchState(
                is_running=bool(row["is_running"]),
                elapsed_seconds=float(row["elapsed_seconds"]),
                ac_kwh=float(row["ac_kwh"]),
                ac_kwh_solar=float(row["ac_kwh_solar"]),
                battery_dc_kwh=float(row["battery_dc_kwh"]),
                peak_w=float(row["peak_w"]),
                started_at_utc=row["started_at"],
            )

    def start_stopwatch(self) -> SessionStopwatchState:
        now_iso = datetime.now(UTC_TZ).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                """
                UPDATE session_stopwatch SET
                    is_running = 1,
                    started_at = COALESCE(started_at, ?)
                WHERE id = 1;
                """,
                (now_iso,),
            )
            cur.close()
            return self.get_stopwatch_state()

    def pause_stopwatch(self) -> SessionStopwatchState:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("UPDATE session_stopwatch SET is_running = 0 WHERE id = 1;")
            cur.close()
            return self.get_stopwatch_state()

    def reset_stopwatch(self) -> SessionStopwatchState:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                """
                UPDATE session_stopwatch SET
                    is_running = 0,
                    elapsed_seconds = 0.0,
                    ac_kwh = 0.0,
                    ac_kwh_solar = 0.0,
                    battery_dc_kwh = 0.0,
                    peak_w = 0.0,
                    started_at = NULL
                WHERE id = 1;
                """
            )
            cur.close()
            return self.get_stopwatch_state()

    # -----------------------------------------------------------------------
    # Queries & Aggregations (IST Daily, Monthly, Billing Cycle, Top Apps)
    # -----------------------------------------------------------------------

    def get_daily_summary(self, date_str: Optional[str] = None) -> Dict[str, Any]:
        """Return aggregated metrics for a single IST date (defaults to today IST)."""
        if date_str is None:
            date_str = datetime.now(UTC_TZ).astimezone(LOCAL_TZ).strftime("%Y-%m-%d")

        with self._lock:
            self.flush()
            cur = self._conn.cursor()
            row = cur.execute(
                "SELECT * FROM daily_summary WHERE date_str = ?;",
                (date_str,),
            ).fetchone()
            cur.close()
            if not row:
                return {
                    "date_str": date_str,
                    "ac_kwh_total": 0.0,
                    "ac_kwh_solar": 0.0,
                    "battery_dc_kwh": 0.0,
                    "cpu_kwh": 0.0,
                    "gpu_kwh": 0.0,
                    "monitor_kwh": 0.0,
                    "overhead_kwh": 0.0,
                    "peak_wall_w": 0.0,
                    "active_seconds": 0.0,
                }
            return dict(row)

    def get_daily_history(self, days: int = 30) -> List[Dict[str, Any]]:
        """Return up to `days` most recent IST daily summaries ordered chronologically."""
        with self._lock:
            self.flush()
            cur = self._conn.cursor()
            rows = cur.execute(
                """
                SELECT * FROM (
                    SELECT * FROM daily_summary
                    ORDER BY date_str DESC
                    LIMIT ?
                ) ORDER BY date_str ASC;
                """,
                (max(1, days),),
            ).fetchall()
            cur.close()
            return [dict(r) for r in rows]

    def get_monthly_history(self, months: int = 12) -> List[Dict[str, Any]]:
        """Aggregate daily IST rows by calendar month (YYYY-MM) for the last `months` months."""
        with self._lock:
            self.flush()
            cur = self._conn.cursor()
            rows = cur.execute(
                """
                SELECT * FROM (
                    SELECT
                        SUBSTR(date_str, 1, 7) AS month_str,
                        SUM(ac_kwh_total) AS ac_kwh_total,
                        SUM(ac_kwh_solar) AS ac_kwh_solar,
                        SUM(battery_dc_kwh) AS battery_dc_kwh,
                        SUM(cpu_kwh) AS cpu_kwh,
                        SUM(gpu_kwh) AS gpu_kwh,
                        SUM(monitor_kwh) AS monitor_kwh,
                        SUM(overhead_kwh) AS overhead_kwh,
                        MAX(peak_wall_w) AS peak_wall_w,
                        SUM(active_seconds) AS active_seconds
                    FROM daily_summary
                    GROUP BY SUBSTR(date_str, 1, 7)
                    ORDER BY month_str DESC
                    LIMIT ?
                ) ORDER BY month_str ASC;
                """,
                (max(1, months),),
            ).fetchall()
            cur.close()
            return [dict(r) for r in rows]

    def get_billing_cycle_usage(
        self,
        reference_ist: Optional[datetime] = None,
        reset_day: int = 1,
    ) -> Dict[str, Any]:
        """
        Compute exact AC kWh, Solar kWh, Battery DC kWh, and elapsed/total cycle days
        for the active billing cycle containing `reference_ist` (clamping reset_day 1..31).
        """
        import calendar

        now_ist = (
            reference_ist.astimezone(LOCAL_TZ)
            if reference_ist is not None
            else datetime.now(UTC_TZ).astimezone(LOCAL_TZ)
        )
        cycle_id = get_billing_cycle_id(now_ist, reset_day)
        c_year, c_month = map(int, cycle_id.split("-"))
        clamped_reset = max(1, min(31, int(reset_day)))

        start_days_in_month = calendar.monthrange(c_year, c_month)[1]
        start_day = min(clamped_reset, start_days_in_month)
        cycle_start = datetime(c_year, c_month, start_day, 0, 0, 0, tzinfo=LOCAL_TZ)

        next_year = c_year + 1 if c_month == 12 else c_year
        next_month = 1 if c_month == 12 else c_month + 1
        next_days_in_month = calendar.monthrange(next_year, next_month)[1]
        next_day = min(clamped_reset, next_days_in_month)
        next_cycle_start = datetime(next_year, next_month, next_day, 0, 0, 0, tzinfo=LOCAL_TZ)
        cycle_end_inclusive = next_cycle_start - timedelta(days=1)

        total_cycle_days = max(1, (next_cycle_start.date() - cycle_start.date()).days)
        elapsed_seconds = max(0.0, (now_ist - cycle_start).total_seconds())
        elapsed_days = max(1.0 / 24.0, min(float(total_cycle_days), elapsed_seconds / 86400.0))

        start_str = cycle_start.strftime("%Y-%m-%d")
        end_str = cycle_end_inclusive.strftime("%Y-%m-%d")

        with self._lock:
            self.flush()
            cur = self._conn.cursor()
            row = cur.execute(
                """
                SELECT
                    COALESCE(SUM(ac_kwh_total), 0.0) AS ac_kwh_total,
                    COALESCE(SUM(ac_kwh_solar), 0.0) AS ac_kwh_solar,
                    COALESCE(SUM(battery_dc_kwh), 0.0) AS battery_dc_kwh,
                    COALESCE(SUM(cpu_kwh), 0.0) AS cpu_kwh,
                    COALESCE(SUM(gpu_kwh), 0.0) AS gpu_kwh,
                    COALESCE(SUM(monitor_kwh), 0.0) AS monitor_kwh,
                    COALESCE(SUM(overhead_kwh), 0.0) AS overhead_kwh,
                    COALESCE(MAX(peak_wall_w), 0.0) AS peak_wall_w,
                    COALESCE(SUM(active_seconds), 0.0) AS active_seconds
                FROM daily_summary
                WHERE date_str >= ? AND date_str <= ?;
                """,
                (start_str, end_str),
            ).fetchone()
            cur.close()

        data = dict(row) if row else {}
        data.update(
            {
                "billing_cycle_id": cycle_id,
                "cycle_start_date": start_str,
                "cycle_end_date": end_str,
                "elapsed_days": round(elapsed_days, 3),
                "total_cycle_days": total_cycle_days,
            }
        )
        return data

    def get_top_apps(
        self,
        start_date_str: Optional[str] = None,
        end_date_str: Optional[str] = None,
        limit: int = 25,
    ) -> List[Dict[str, Any]]:
        """Return ranked per-app energy usage across [start_date_str, end_date_str] IST."""
        today_str = datetime.now(UTC_TZ).astimezone(LOCAL_TZ).strftime("%Y-%m-%d")
        s_date = start_date_str or today_str
        e_date = end_date_str or s_date

        with self._lock:
            self.flush()
            cur = self._conn.cursor()
            rows = cur.execute(
                """
                SELECT
                    app_name,
                    SUM(active_seconds) AS active_seconds,
                    SUM(cpu_kwh) AS cpu_kwh,
                    SUM(gpu_kwh) AS gpu_kwh,
                    SUM(cpu_kwh + gpu_kwh) AS total_kwh
                FROM app_usage_daily
                WHERE date_str >= ? AND date_str <= ?
                GROUP BY app_name
                ORDER BY total_kwh DESC
                LIMIT ?;
                """,
                (s_date, e_date, max(1, limit)),
            ).fetchall()
            cur.close()
            return [dict(r) for r in rows]

    # -----------------------------------------------------------------------
    # Settings & Effective-Dated Tariff Persistence
    # -----------------------------------------------------------------------

    def set_setting(self, key: str, value: Any) -> None:
        payload = json.dumps(value)
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                """
                INSERT INTO app_settings (key, value_json)
                VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json;
                """,
                (key, payload),
            )
            cur.close()

    def get_setting(self, key: str, default: Any = None) -> Any:
        with self._lock:
            cur = self._conn.cursor()
            row = cur.execute(
                "SELECT value_json FROM app_settings WHERE key = ?;",
                (key,),
            ).fetchone()
            cur.close()
            if not row:
                return default
            try:
                return json.loads(row["value_json"])
            except Exception:
                return default

    def delete_setting(self, key: str) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("DELETE FROM app_settings WHERE key = ?;", (key,))
            cur.close()

    def load_calibration_settings(self) -> CalibrationSettings:
        raw = self.get_setting("calibration_settings")
        if isinstance(raw, dict):
            return CalibrationSettings.from_dict(raw)
        return CalibrationSettings()

    def save_calibration_settings(self, settings: CalibrationSettings) -> None:
        self.set_setting("calibration_settings", settings.to_dict())

    def save_tariff_profile(self, profile: TariffProfile) -> None:
        payload = profile.to_dict()
        with self._lock:
            self.set_setting("active_tariff_profile", payload)
            cur = self._conn.cursor()
            cur.execute(
                """
                INSERT INTO tariff_schedules (effective_date, profile_json)
                VALUES (?, ?)
                ON CONFLICT(effective_date) DO UPDATE SET profile_json = excluded.profile_json;
                """,
                (profile.effective_date, json.dumps(payload)),
            )
            cur.close()

    def load_tariff_profile(self, target_date_str: Optional[str] = None) -> TariffProfile:
        """
        Load the active TariffProfile, or if `target_date_str` (YYYY-MM-DD) is given,
        select the latest schedule whose effective_date <= target_date_str.
        """
        if target_date_str:
            with self._lock:
                cur = self._conn.cursor()
                row = cur.execute(
                    """
                    SELECT profile_json FROM tariff_schedules
                    WHERE effective_date <= ?
                    ORDER BY effective_date DESC
                    LIMIT 1;
                    """,
                    (target_date_str,),
                ).fetchone()
                cur.close()
                if row:
                    try:
                        return TariffProfile.from_dict(json.loads(row["profile_json"]))
                    except Exception:
                        pass

        raw = self.get_setting("active_tariff_profile")
        if isinstance(raw, dict):
            return TariffProfile.from_dict(raw)
        return TariffProfile()

    # -----------------------------------------------------------------------
    # CSV Export & Cleanup
    # -----------------------------------------------------------------------

    def export_daily_csv(self, output_path: Path, profile: TariffProfile) -> int:
        """Export all daily IST records with calculated estimated INR costs to CSV."""
        from billing_engine import calculate_maharashtra_bill

        with self._lock:
            self.flush()
            cur = self._conn.cursor()
            rows = cur.execute(
                "SELECT * FROM daily_summary ORDER BY date_str ASC;"
            ).fetchall()
            cur.close()

        output_path.parent.mkdir(parents=True, exist_ok=True)
        with output_path.open("w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(
                [
                    "Date (IST)",
                    "AC Total (kWh)",
                    "AC Solar 09-17h (kWh)",
                    "Battery DC (kWh)",
                    "CPU (kWh)",
                    "GPU (kWh)",
                    "Monitor Est. (kWh)",
                    "Overhead & Loss (kWh)",
                    "Peak Wall Draw (W)",
                    "Active Hours",
                    "Est. Standalone Cost (INR)",
                    "Est. Marginal Household Cost (INR)",
                ]
            )
            for r in rows:
                ac_kwh = float(r["ac_kwh_total"])
                solar_kwh = float(r["ac_kwh_solar"])
                bill = calculate_maharashtra_bill(
                    pc_kwh=ac_kwh,
                    pc_solar_kwh=solar_kwh,
                    profile=profile,
                    prorate_fixed_days=1.0 / 30.0,
                )
                writer.writerow(
                    [
                        r["date_str"],
                        f"{ac_kwh:.4f}",
                        f"{solar_kwh:.4f}",
                        f"{float(r['battery_dc_kwh']):.4f}",
                        f"{float(r['cpu_kwh']):.4f}",
                        f"{float(r['gpu_kwh']):.4f}",
                        f"{float(r['monitor_kwh']):.4f}",
                        f"{float(r['overhead_kwh']):.4f}",
                        f"{float(r['peak_wall_w']):.1f}",
                        f"{float(r['active_seconds']) / 3600.0:.2f}",
                        f"{bill.standalone_total_inr:.2f}",
                        f"{bill.marginal_total_inr:.2f}",
                    ]
                )
        return len(rows)

    def close(self) -> None:
        with self._lock:
            try:
                self.flush()
            except Exception as exc:
                logger.error("Failed to flush database on close: %s", exc)
            try:
                self._conn.close()
            except Exception:
                pass