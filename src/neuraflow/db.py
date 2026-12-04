"""SQLite persistence layer.

Design rules enforced here:
  * Raw ingested rows are preserved verbatim in `raw_*` tables (JSON blob per
    row) so nothing is ever lost.
  * Cleaned/typed rows land in typed tables.
  * `ground_truth_tag` is written ONLY to the `validation_truth` table, which
    no ranking feature builder ever queries.
  * Generated rows carry `is_generated = 1` plus a `generation_basis` string.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator

from .config import get_settings

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

-- =====================================================================
-- RAW PRESERVATION (verbatim source rows, never modified)
-- =====================================================================
CREATE TABLE IF NOT EXISTS raw_rows (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    source_file       TEXT NOT NULL,
    source_kind       TEXT NOT NULL,
    row_index         INTEGER NOT NULL,
    payload_json      TEXT NOT NULL,
    ingested_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_raw_source ON raw_rows(source_file);

-- =====================================================================
-- CLEAN TABLES
-- =====================================================================
CREATE TABLE IF NOT EXISTS dma_master (
    dma_id TEXT PRIMARY KEY, name TEXT, zone_code TEXT,
    centroid_lat REAL, centroid_lon REAL,
    population_est INTEGER, pipe_km_est REAL, parent_dma_id TEXT
);

CREATE TABLE IF NOT EXISTS dma_metrics (
    row_uid             TEXT PRIMARY KEY,
    dma_id              TEXT NOT NULL,
    ts                  TEXT NOT NULL,
    metered_consumption_kl REAL,
    night_flow_kl_h     REAL,
    inflow_kl           REAL,
    data_quality_flags  TEXT NOT NULL DEFAULT 'ok',   -- pipe-separated
    is_generated        INTEGER NOT NULL DEFAULT 0,
    generation_basis    TEXT,
    source_file         TEXT,
    ingested_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_metrics_dma_ts ON dma_metrics(dma_id, ts);

-- Ground truth is physically separated. No ranking code reads this table.
CREATE TABLE IF NOT EXISTS validation_truth (
    row_uid TEXT PRIMARY KEY,
    dma_id TEXT NOT NULL,
    ts TEXT NOT NULL,
    ground_truth_tag TEXT,
    source_file TEXT,
    ingested_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS citizen_reports (
    report_id TEXT PRIMARY KEY,
    ts TEXT NOT NULL, channel TEXT NOT NULL, text TEXT, language TEXT,
    language_detected TEXT, landmark TEXT, dma_id_hint TEXT,
    resolved_dma_id TEXT, resolution_method TEXT, resolution_confidence REAL,
    lat REAL, lon REAL, duplicate_of TEXT,
    is_generated INTEGER NOT NULL DEFAULT 0,
    source_file TEXT, ingested_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reports_dma ON citizen_reports(resolved_dma_id);

CREATE TABLE IF NOT EXISTS work_orders (
    wo_id TEXT PRIMARY KEY,
    dma_id TEXT NOT NULL, opened_at TEXT NOT NULL, type TEXT, status TEXT,
    priority_hint TEXT, sla_hours_remaining REAL, assignee_role TEXT,
    closed_at TEXT, resolution_code TEXT, notes TEXT,
    source_file TEXT, ingested_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pressure_events (
    event_id TEXT PRIMARY KEY,
    dma_id TEXT NOT NULL, ts_start TEXT NOT NULL, ts_end TEXT,
    severity TEXT, pressure_kpa REAL, sensor_id TEXT, feed_status TEXT,
    source_file TEXT, ingested_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS critical_sites (
    site_id TEXT PRIMARY KEY, name TEXT, site_type TEXT,
    dma_id TEXT NOT NULL, lat REAL, lon REAL
);

CREATE TABLE IF NOT EXISTS crews (
    crew_id TEXT PRIMARY KEY, crew_name TEXT, crew_type TEXT, assignee_role TEXT,
    shift TEXT, shift_start TEXT, shift_end TEXT, status TEXT,
    base_zone_code TEXT, max_jobs_per_shift INTEGER
);

CREATE TABLE IF NOT EXISTS landmark_gazetteer (
    landmark_id TEXT PRIMARY KEY, landmark TEXT, aliases TEXT,
    dma_id TEXT NOT NULL, lat REAL, lon REAL
);

CREATE TABLE IF NOT EXISTS dma_boundaries (
    dma_id TEXT PRIMARY KEY, name TEXT, geometry_json TEXT
);

-- =====================================================================
-- OPERATIONAL TABLES
-- =====================================================================
CREATE TABLE IF NOT EXISTS ingest_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL, source_file TEXT, source_kind TEXT,
    row_index INTEGER, dma_id TEXT, status TEXT NOT NULL,
    reason TEXT, payload_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_ingest_status ON ingest_log(status);

CREATE TABLE IF NOT EXISTS sensor_feed_status (
    sensor_id TEXT PRIMARY KEY, dma_id TEXT, feed_status TEXT,
    last_live_at TEXT, updated_at TEXT
);

CREATE TABLE IF NOT EXISTS metric_overlay_flags (
    dma_id TEXT NOT NULL, ts TEXT NOT NULL, data_quality_flags TEXT NOT NULL,
    PRIMARY KEY (dma_id, ts)
);

CREATE TABLE IF NOT EXISTS role_evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL, scenario TEXT, dma_id TEXT NOT NULL,
    role TEXT NOT NULL, strength REAL NOT NULL,
    confidence REAL NOT NULL, verdict TEXT, review_required INTEGER NOT NULL DEFAULT 0,
    evidence_json TEXT NOT NULL, computed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_role_ev ON role_evidence(run_id, dma_id);

CREATE TABLE IF NOT EXISTS dma_assessments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL, scenario TEXT, dma_id TEXT NOT NULL,
    priority TEXT NOT NULL, priority_score REAL NOT NULL, rank INTEGER,
    confidence REAL NOT NULL, review_required INTEGER NOT NULL DEFAULT 0,
    recommended_action TEXT, rationale TEXT, alternatives_json TEXT,
    signal_agreement TEXT, signal_disagreement TEXT,
    freshness_status TEXT, evidence_json TEXT NOT NULL,
    computed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_assess ON dma_assessments(run_id, rank);

CREATE TABLE IF NOT EXISTS cases (
    case_id TEXT PRIMARY KEY,
    dma_id TEXT NOT NULL, run_id TEXT, priority TEXT, confidence REAL,
    status TEXT NOT NULL, owner_role TEXT, owner_name TEXT,
    recommended_action TEXT, evidence_json TEXT, sla_due_at TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, closed_at TEXT
);

CREATE TABLE IF NOT EXISTS case_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL, ts TEXT NOT NULL, event TEXT NOT NULL,
    actor TEXT, from_status TEXT, to_status TEXT, details_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_case ON case_audit(case_id);

CREATE TABLE IF NOT EXISTS scenario_runs (
    run_id TEXT PRIMARY KEY, scenario TEXT NOT NULL, status TEXT NOT NULL,
    started_at TEXT NOT NULL, finished_at TEXT, summary_json TEXT
);

CREATE TABLE IF NOT EXISTS system_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL, level TEXT, component TEXT, event TEXT, details_json TEXT
);
"""


class Database:
    """Thin, thread-safe SQLite wrapper."""

    def __init__(self, path: Path | str | None = None):
        settings = get_settings()
        self.path = Path(path) if path is not None else settings.db_path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self.init_schema()

    # -- connection handling -------------------------------------------------
    @property
    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30.0)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA foreign_keys=ON")
            self._local.conn = c
        return c

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        c = self.conn
        try:
            yield c
            c.commit()
        except Exception:
            c.rollback()
            raise

    def init_schema(self) -> None:
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        c = getattr(self._local, "conn", None)
        if c is not None:
            c.close()
            self._local.conn = None

    # -- helpers -------------------------------------------------------------
    def execute(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        return self.conn.execute(sql, tuple(params))

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[dict]:
        return [dict(r) for r in self.conn.execute(sql, tuple(params)).fetchall()]

    def query_one(self, sql: str, params: Iterable[Any] = ()) -> dict | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def log_event(self, level: str, component: str, event: str, details: dict | None = None) -> None:
        from datetime import datetime, timezone

        self.execute(
            "INSERT INTO system_events(ts, level, component, event, details_json) VALUES (?,?,?,?,?)",
            (
                datetime.now(timezone.utc).isoformat(),
                level,
                component,
                event,
                json.dumps(details or {}, default=str),
            ),
        )
        self.conn.commit()

    def reset_operational_state(self) -> None:
        """Clear derived/operational tables (used for fresh-state scenario replay)."""
        tables = [
            "role_evidence", "dma_assessments", "cases", "case_audit",
            "scenario_runs", "sensor_feed_status", "metric_overlay_flags",
        ]
        with self.transaction() as c:
            for t in tables:
                c.execute(f"DELETE FROM {t}")


def get_db(path: Path | str | None = None) -> Database:
    return Database(path)
