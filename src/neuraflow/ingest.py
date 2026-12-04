"""Ingest pipeline: schema validation, normalization, rejection + logging.

Guarantees:
  * Every source row is preserved verbatim in `raw_rows` before any parsing.
  * Invalid rows are rejected, logged to `ingest_log`, and never reach the
    clean tables.
  * `ground_truth_tag` is routed to `validation_truth` and removed from the
    metrics table entirely.
  * Normalization handles the documented quirks:
      - `data_quality_flags` is a string in CSV but an array in the schema
      - missing `assignee_role` is the literal string "null"
      - "null" / "" / "None" all become SQL NULL
      - invalid timestamps, unknown DMA ids, negative numbers are rejected
"""
from __future__ import annotations

import csv
import io
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .config import SAMPLES_DIR, SCHEMAS_DIR, get_settings
from .db import Database

logger = logging.getLogger("neuraflow.ingest")

NULL_TOKENS = {"", "null", "none", "nan", "n/a", "na"}
VALID_FLAGS = {"ok", "estimated", "stale", "interpolated", "billing_batch"}
TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:?\d{2})?$")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def is_null(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip().lower() in NULL_TOKENS
    return False


def parse_timestamp(value: Any) -> datetime | None:
    """Parse an ISO-8601 UTC timestamp. Returns None when invalid."""
    if is_null(value):
        return None
    s = str(value).strip().replace(" ", "T")
    if not TS_RE.match(s):
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_float(value: Any) -> float | None:
    if is_null(value):
        return None
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def parse_int(value: Any) -> int | None:
    f = parse_float(value)
    return None if f is None else int(f)


def split_flags(value: Any) -> list[str]:
    """`data_quality_flags` may be a single token or pipe-separated."""
    if is_null(value):
        return ["ok"]
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()] or ["ok"]
    parts = [p.strip() for p in str(value).split("|") if p.strip()]
    return parts or ["ok"]


def clean_nulls(value: Any) -> Any:
    """Literal 'null' string -> real None."""
    if isinstance(value, str):
        return None if value.strip().lower() in NULL_TOKENS else value
    return value


# ---------------------------------------------------------------------------
# Validation result
# ---------------------------------------------------------------------------
@dataclass
class ValidationResult:
    rows: list[dict] = field(default_factory=list)
    rejected: list[tuple[int, str, dict]] = field(default_factory=list)  # (index, reason, row)

    @property
    def accepted_count(self) -> int:
        return len(self.rows)

    @property
    def rejected_count(self) -> int:
        return len(self.rejected)


class SchemaValidator:
    """Validates rows against the provided JSON Schemas (when available)."""

    def __init__(self, schemas_dir: Path = SCHEMAS_DIR):
        self.schemas_dir = Path(schemas_dir)
        self._cache: dict[str, dict] = {}

    def load(self, name: str) -> dict | None:
        if name in self._cache:
            return self._cache[name]
        p = self.schemas_dir / f"{name}.schema.json"
        if not p.exists():
            return None
        schema = json.loads(p.read_text(encoding="utf-8"))
        self._cache[name] = schema
        return schema

    def validate(self, schema_name: str, row: dict) -> list[str]:
        """Return list of error messages (empty = valid)."""
        schema = self.load(schema_name)
        if schema is None:
            return []
        try:
            import jsonschema

            validator = jsonschema.Draft202012Validator(schema)
            errors = []
            for err in validator.iter_errors(row):
                errors.append(f"{'.'.join(str(p) for p in err.path) or '<root>'}: {err.message}")
            return errors
        except Exception as exc:  # pragma: no cover - schema file malformed
            logger.warning("schema validation failed for %s: %s", schema_name, exc)
            return []


# ---------------------------------------------------------------------------
# Ingest result
# ---------------------------------------------------------------------------
@dataclass
class IngestReport:
    source_file: str
    source_kind: str
    accepted: int = 0
    rejected: int = 0
    reasons: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "source_file": self.source_file,
            "source_kind": self.source_kind,
            "accepted": self.accepted,
            "rejected": self.rejected,
            "rejection_reasons": self.reasons,
        }


class Ingestor:
    """Loads Data_Pack samples into SQLite with validation and logging."""

    def __init__(self, db: Database, samples_dir: Path = SAMPLES_DIR):
        self.db = db
        self.samples_dir = Path(samples_dir)
        self.validator = SchemaValidator()
        # Seed from the database so an Ingestor created after the master was
        # loaded still enforces the unknown-DMA rule.
        self.known_dma_ids: set[str] = {
            r["dma_id"] for r in db.query("SELECT dma_id FROM dma_master")
        }

    # -- helpers -------------------------------------------------------------
    def _preserve_raw(self, source_file: str, kind: str, index: int, row: dict) -> None:
        self.db.execute(
            "INSERT INTO raw_rows(source_file, source_kind, row_index, payload_json, ingested_at)"
            " VALUES (?,?,?,?,?)",
            (source_file, kind, index, json.dumps(row, default=str), utc_now_iso()),
        )

    def _reject(self, report: IngestReport, source_file: str, kind: str,
                index: int, reason: str, row: dict, dma_id: Any = None) -> None:
        self.db.execute(
            "INSERT INTO ingest_log(ts, source_file, source_kind, row_index, dma_id,"
            " status, reason, payload_json) VALUES (?,?,?,?,?,?,?,?)",
            (utc_now_iso(), source_file, kind, index,
             None if is_null(dma_id) else str(dma_id), "rejected", reason,
             json.dumps(row, default=str)),
        )
        report.rejected += 1
        report.reasons[reason] = report.reasons.get(reason, 0) + 1

    def _read_csv(self, path: Path) -> list[dict]:
        # utf-8-sig tolerates a BOM; newline='' is required for csv correctness.
        with io.open(path, "r", encoding="utf-8-sig", newline="") as fh:
            return [dict(r) for r in csv.DictReader(fh)]

    # -- loaders -------------------------------------------------------------
    def load_dma_master(self) -> IngestReport:
        path = self.samples_dir / "dma_master.csv"
        report = IngestReport(str(path), "dma_master")
        for i, row in enumerate(self._read_csv(path)):
            self._preserve_raw(str(path), "dma_master", i, row)
            errors = self.validator.validate("dma_master", {
                "dma_id": row.get("dma_id"), "name": row.get("name"),
                "zone_code": row.get("zone_code"),
                "centroid_lat": parse_float(row.get("centroid_lat")),
                "centroid_lon": parse_float(row.get("centroid_lon")),
                "population_est": parse_int(row.get("population_est")),
                "pipe_km_est": parse_float(row.get("pipe_km_est")),
                "parent_dma_id": clean_nulls(row.get("parent_dma_id")),
            })
            if errors:
                self._reject(report, str(path), "dma_master", i,
                             f"schema:{errors[0]}", row, row.get("dma_id"))
                continue
            self.db.execute(
                "INSERT OR REPLACE INTO dma_master(dma_id,name,zone_code,centroid_lat,"
                "centroid_lon,population_est,pipe_km_est,parent_dma_id) VALUES (?,?,?,?,?,?,?,?)",
                (row["dma_id"], row.get("name"), row.get("zone_code"),
                 parse_float(row.get("centroid_lat")), parse_float(row.get("centroid_lon")),
                 parse_int(row.get("population_est")), parse_float(row.get("pipe_km_est")),
                 clean_nulls(row.get("parent_dma_id"))),
            )
            report.accepted += 1
        self.db.conn.commit()
        self.known_dma_ids = {r["dma_id"] for r in self.db.query("SELECT dma_id FROM dma_master")}
        return report

    def load_dma_metrics(self, *, file_path: Path | None = None,
                         source_kind: str = "dma_metrics",
                         is_generated: bool = False,
                         generation_basis: str | None = None) -> IngestReport:
        path = Path(file_path) if file_path else self.samples_dir / "dma_metrics.csv"
        report = IngestReport(str(path), source_kind)
        for i, row in enumerate(self._read_csv(path)):
            self._preserve_raw(str(path), source_kind, i, row)
            dma_id = (row.get("dma_id") or "").strip()
            ts_raw = row.get("ts")
            ts = parse_timestamp(ts_raw)
            cons = parse_float(row.get("metered_consumption_kl"))
            nf = parse_float(row.get("night_flow_kl_h"))
            inflow = parse_float(row.get("inflow_kl"))
            flags = split_flags(row.get("data_quality_flags"))

            # -- validation rules (each rejection is logged with a distinct reason)
            if not dma_id:
                self._reject(report, str(path), source_kind, i, "missing_dma_id", row, None); continue
            if ts is None:
                self._reject(report, str(path), source_kind, i, "invalid_timestamp", row, dma_id); continue
            if dma_id not in self.known_dma_ids:
                self._reject(report, str(path), source_kind, i, "unknown_dma_id", row, dma_id); continue
            if cons is None:
                self._reject(report, str(path), source_kind, i, "non_numeric_metered_consumption_kl", row, dma_id); continue
            if nf is None:
                self._reject(report, str(path), source_kind, i, "non_numeric_night_flow_kl_h", row, dma_id); continue
            if inflow is None:
                self._reject(report, str(path), source_kind, i, "non_numeric_inflow_kl", row, dma_id); continue
            if cons < 0 or nf < 0 or inflow < 0:
                self._reject(report, str(path), source_kind, i, "negative_value", row, dma_id); continue
            bad_flags = [f for f in flags if f not in VALID_FLAGS]
            if bad_flags:
                self._reject(report, str(path), source_kind, i,
                             f"unknown_data_quality_flag:{bad_flags[0]}", row, dma_id); continue

            ts_iso = ts.isoformat().replace("+00:00", "Z")
            row_uid = f"{dma_id}|{ts_iso}"
            self.db.execute(
                "INSERT OR REPLACE INTO dma_metrics(row_uid,dma_id,ts,metered_consumption_kl,"
                "night_flow_kl_h,inflow_kl,data_quality_flags,is_generated,generation_basis,"
                "source_file,ingested_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (row_uid, dma_id, ts_iso, cons, nf, inflow, "|".join(flags),
                 1 if is_generated else 0, generation_basis, str(path), utc_now_iso()),
            )
            # Ground truth is quarantined, never stored on the metrics row.
            gt = clean_nulls(row.get("ground_truth_tag"))
            if gt:
                self.db.execute(
                    "INSERT OR REPLACE INTO validation_truth(row_uid,dma_id,ts,ground_truth_tag,"
                    "source_file,ingested_at) VALUES (?,?,?,?,?,?)",
                    (row_uid, dma_id, ts_iso, gt, str(path), utc_now_iso()),
                )
            report.accepted += 1
        self.db.conn.commit()
        return report

    def load_citizen_reports(self, *, file_path: Path | None = None,
                             source_kind: str = "citizen_reports") -> IngestReport:
        path = Path(file_path) if file_path else self.samples_dir / "citizen_reports.csv"
        report = IngestReport(str(path), source_kind)
        for i, row in enumerate(self._read_csv(path)):
            self._preserve_raw(str(path), source_kind, i, row)
            ts = parse_timestamp(row.get("ts"))
            if ts is None:
                self._reject(report, str(path), source_kind, i, "invalid_timestamp", row, row.get("report_id")); continue
            if is_null(row.get("report_id")):
                self._reject(report, str(path), source_kind, i, "missing_report_id", row); continue
            if is_null(row.get("text")):
                self._reject(report, str(path), source_kind, i, "missing_text", row, row.get("report_id")); continue
            channel = (row.get("channel") or "").strip()
            if channel not in {"app", "call_center", "social", "ward_booth"}:
                self._reject(report, str(path), source_kind, i, "invalid_channel", row, row.get("report_id")); continue
            lat = parse_float(row.get("lat"))
            lon = parse_float(row.get("lon"))
            self.db.execute(
                "INSERT OR REPLACE INTO citizen_reports(report_id,ts,channel,text,language,"
                "language_detected,landmark,dma_id_hint,resolved_dma_id,resolution_method,"
                "resolution_confidence,lat,lon,duplicate_of,is_generated,source_file,ingested_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (row["report_id"], ts.isoformat().replace("+00:00", "Z"), channel,
                 row.get("text"), row.get("language"), None, clean_nulls(row.get("landmark")),
                 clean_nulls(row.get("dma_id_hint")), None, None, None, lat, lon,
                 clean_nulls(row.get("duplicate_of")), 0, str(path), utc_now_iso()),
            )
            report.accepted += 1
        self.db.conn.commit()
        return report

    def load_work_orders(self, *, file_path: Path | None = None,
                         source_kind: str = "work_orders") -> IngestReport:
        path = Path(file_path) if file_path else self.samples_dir / "work_orders.csv"
        report = IngestReport(str(path), source_kind)
        for i, row in enumerate(self._read_csv(path)):
            self._preserve_raw(str(path), source_kind, i, row)
            ts = parse_timestamp(row.get("opened_at"))
            if ts is None:
                self._reject(report, str(path), source_kind, i, "invalid_timestamp", row, row.get("wo_id")); continue
            if is_null(row.get("wo_id")) or is_null(row.get("dma_id")):
                self._reject(report, str(path), source_kind, i, "missing_required_field", row); continue
            if ts.strftime("%Y-%m-%d") != (row.get("opened_at") or "")[:10]:
                pass  # date component retained; full ISO is validated above
            self.db.execute(
                "INSERT OR REPLACE INTO work_orders(wo_id,dma_id,opened_at,type,status,"
                "priority_hint,sla_hours_remaining,assignee_role,closed_at,resolution_code,"
                "notes,source_file,ingested_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (row["wo_id"], row["dma_id"], ts.isoformat().replace("+00:00", "Z"),
                 clean_nulls(row.get("type")), clean_nulls(row.get("status")),
                 clean_nulls(row.get("priority_hint")), parse_float(row.get("sla_hours_remaining")),
                 clean_nulls(row.get("assignee_role")), clean_nulls(row.get("closed_at")),
                 clean_nulls(row.get("resolution_code")), clean_nulls(row.get("notes")),
                 str(path), utc_now_iso()),
            )
            report.accepted += 1
        self.db.conn.commit()
        return report

    def load_pressure_events(self) -> IngestReport:
        path = self.samples_dir / "pressure_events.csv"
        report = IngestReport(str(path), "pressure_events")
        for i, row in enumerate(self._read_csv(path)):
            self._preserve_raw(str(path), "pressure_events", i, row)
            ts = parse_timestamp(row.get("ts_start"))
            if ts is None:
                self._reject(report, str(path), "pressure_events", i, "invalid_timestamp", row, row.get("event_id")); continue
            if is_null(row.get("event_id")) or is_null(row.get("dma_id")):
                self._reject(report, str(path), "pressure_events", i, "missing_required_field", row); continue
            ts_end = parse_timestamp(row.get("ts_end"))
            self.db.execute(
                "INSERT OR REPLACE INTO pressure_events(event_id,dma_id,ts_start,ts_end,"
                "severity,pressure_kpa,sensor_id,feed_status,source_file,ingested_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (row["event_id"], row["dma_id"], ts.isoformat().replace("+00:00", "Z"),
                 ts_end.isoformat().replace("+00:00", "Z") if ts_end else None,
                 clean_nulls(row.get("severity")), parse_float(row.get("pressure_kpa")),
                 clean_nulls(row.get("sensor_id")), clean_nulls(row.get("feed_status")),
                 str(path), utc_now_iso()),
            )
            report.accepted += 1
        self.db.conn.commit()
        return report

    def load_critical_sites(self) -> IngestReport:
        path = self.samples_dir / "critical_sites.csv"
        report = IngestReport(str(path), "critical_sites")
        for i, row in enumerate(self._read_csv(path)):
            self._preserve_raw(str(path), "critical_sites", i, row)
            if is_null(row.get("site_id")) or is_null(row.get("dma_id")):
                self._reject(report, str(path), "critical_sites", i, "missing_required_field", row); continue
            self.db.execute(
                "INSERT OR REPLACE INTO critical_sites(site_id,name,site_type,dma_id,lat,lon)"
                " VALUES (?,?,?,?,?,?)",
                (row["site_id"], clean_nulls(row.get("name")), clean_nulls(row.get("site_type")),
                 row["dma_id"], parse_float(row.get("lat")), parse_float(row.get("lon"))),
            )
            report.accepted += 1
        self.db.conn.commit()
        return report

    def load_crews(self) -> IngestReport:
        path = self.samples_dir / "crews.csv"
        report = IngestReport(str(path), "crews")
        for i, row in enumerate(self._read_csv(path)):
            self._preserve_raw(str(path), "crews", i, row)
            if is_null(row.get("crew_id")):
                self._reject(report, str(path), "crews", i, "missing_crew_id", row); continue
            self.db.execute(
                "INSERT OR REPLACE INTO crews(crew_id,crew_name,crew_type,assignee_role,"
                "shift,shift_start,shift_end,status,base_zone_code,max_jobs_per_shift)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (row["crew_id"], clean_nulls(row.get("crew_name")), clean_nulls(row.get("crew_type")),
                 clean_nulls(row.get("assignee_role")), clean_nulls(row.get("shift")),
                 clean_nulls(row.get("shift_start")), clean_nulls(row.get("shift_end")),
                 clean_nulls(row.get("status")), clean_nulls(row.get("base_zone_code")),
                 parse_int(row.get("max_jobs_per_shift"))),
            )
            report.accepted += 1
        self.db.conn.commit()
        return report

    def load_landmark_gazetteer(self) -> IngestReport:
        path = self.samples_dir / "landmark_gazetteer.csv"
        report = IngestReport(str(path), "landmark_gazetteer")
        for i, row in enumerate(self._read_csv(path)):
            self._preserve_raw(str(path), "landmark_gazetteer", i, row)
            if is_null(row.get("landmark_id")) or is_null(row.get("dma_id")):
                self._reject(report, str(path), "landmark_gazetteer", i, "missing_required_field", row); continue
            self.db.execute(
                "INSERT OR REPLACE INTO landmark_gazetteer(landmark_id,landmark,aliases,dma_id,lat,lon)"
                " VALUES (?,?,?,?,?,?)",
                (row["landmark_id"], clean_nulls(row.get("landmark")), row.get("aliases", ""),
                 row["dma_id"], parse_float(row.get("lat")), parse_float(row.get("lon"))),
            )
            report.accepted += 1
        self.db.conn.commit()
        return report

    def load_dma_boundaries(self) -> IngestReport:
        path = self.samples_dir / "dma_boundaries.geojson"
        report = IngestReport(str(path), "dma_boundaries")
        try:
            geo = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.error("failed to parse geojson %s: %s", path, exc)
            self._reject(report, str(path), "dma_boundaries", 0, f"unparseable_geojson:{exc}", {})
            self.db.conn.commit()
            return report
        for i, feat in enumerate(geo.get("features", [])):
            props = feat.get("properties", {})
            dma_id = props.get("dma_id")
            if not dma_id:
                self._reject(report, str(path), "dma_boundaries", i, "missing_dma_id", props); continue
            self.db.execute(
                "INSERT OR REPLACE INTO dma_boundaries(dma_id,name,geometry_json) VALUES (?,?,?)",
                (dma_id, props.get("name"), json.dumps(feat.get("geometry"))),
            )
            report.accepted += 1
        self.db.conn.commit()
        return report

    def load_invalid_ingest(self) -> IngestReport:
        """Deliberately run the invalid file through the metrics loader.

        Every row must be rejected and logged; acceptance count must be 0.
        """
        path = self.samples_dir / "invalid_ingest.csv"
        report = self.load_dma_metrics(file_path=path, source_kind="invalid_ingest")
        return report

    def load_holdout(self) -> IngestReport:
        """Holdout injection is a *partial* metric record (night flow only).

        Stored in a dedicated table; never merged into production metrics
        without explicit operator action, and never used as ranking input.
        """
        path = self.samples_dir / "holdout_injection.csv"
        report = IngestReport(str(path), "holdout_injection")
        for i, row in enumerate(self._read_csv(path)):
            self._preserve_raw(str(path), "holdout_injection", i, row)
            ts = parse_timestamp(row.get("ts"))
            if ts is None:
                self._reject(report, str(path), "holdout_injection", i, "invalid_timestamp", row); continue
            dma_id = (row.get("dma_id") or "").strip()
            if dma_id not in self.known_dma_ids:
                self._reject(report, str(path), "holdout_injection", i, "unknown_dma_id", row, dma_id); continue
            nf = parse_float(row.get("night_flow_kl_h"))
            if nf is None or nf < 0:
                self._reject(report, str(path), "holdout_injection", i, "invalid_night_flow", row, dma_id); continue
            self.db.execute(
                "INSERT OR REPLACE INTO validation_truth(row_uid,dma_id,ts,ground_truth_tag,"
                "source_file,ingested_at) VALUES (?,?,?,?,?,?)",
                (f"holdout|{dma_id}|{ts.isoformat()}", dma_id, ts.isoformat(), row.get("ground_truth_tag"),
                 str(path), utc_now_iso()),
            )
            report.accepted += 1
        self.db.conn.commit()
        return report

    # -- orchestration -------------------------------------------------------
    def load_baseline(self) -> dict[str, IngestReport]:
        """Load all baseline sample files in dependency order."""
        reports: dict[str, IngestReport] = {}
        reports["dma_master"] = self.load_dma_master()
        reports["dma_metrics"] = self.load_dma_metrics()
        reports["citizen_reports"] = self.load_citizen_reports()
        reports["work_orders"] = self.load_work_orders()
        reports["pressure_events"] = self.load_pressure_events()
        reports["critical_sites"] = self.load_critical_sites()
        reports["crews"] = self.load_crews()
        reports["landmark_gazetteer"] = self.load_landmark_gazetteer()
        reports["dma_boundaries"] = self.load_dma_boundaries()
        self.db.conn.commit()
        return reports
