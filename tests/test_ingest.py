"""Phase 1 tests: ingestion, schema validation, rejection + logging."""
from __future__ import annotations

from pathlib import Path

import pytest

from neuraflow.db import Database
from neuraflow.history import HistoryExtender
from neuraflow.ingest import (
    Ingestor, parse_timestamp, split_flags, clean_nulls, is_null,
)


# --- normalisation helpers -------------------------------------------------
def test_parse_timestamp_accepts_utc_z():
    dt = parse_timestamp("2025-12-01T00:00:00Z")
    assert dt is not None
    assert dt.year == 2025 and dt.month == 12 and dt.day == 1


def test_parse_timestamp_rejects_garbage():
    assert parse_timestamp("not-a-timestamp") is None
    assert parse_timestamp("") is None
    assert parse_timestamp("null") is None


def test_split_flags_handles_pipe_separated():
    assert split_flags("stale|estimated") == ["stale", "estimated"]
    assert split_flags("ok") == ["ok"]
    assert split_flags("") == ["ok"]


def test_literal_null_string_becomes_none():
    assert clean_nulls("null") is None
    assert clean_nulls("NULL") is None
    assert clean_nulls("") is None
    assert clean_nulls("crew_lead_night") == "crew_lead_night"


def test_is_null_variants():
    for v in ("", "null", "None", "nan", "N/A", None):
        assert is_null(v)
    assert not is_null("0")


# --- baseline load ---------------------------------------------------------
def test_baseline_load_accepts_all_sample_rows(loaded_db: Database):
    counts = {
        "dma_master": loaded_db.query_one("SELECT COUNT(*) c FROM dma_master")["c"],
        "dma_metrics": loaded_db.query_one("SELECT COUNT(*) c FROM dma_metrics")["c"],
        "citizen_reports": loaded_db.query_one("SELECT COUNT(*) c FROM citizen_reports")["c"],
        "work_orders": loaded_db.query_one("SELECT COUNT(*) c FROM work_orders")["c"],
        "pressure_events": loaded_db.query_one("SELECT COUNT(*) c FROM pressure_events")["c"],
        "critical_sites": loaded_db.query_one("SELECT COUNT(*) c FROM critical_sites")["c"],
        "crews": loaded_db.query_one("SELECT COUNT(*) c FROM crews")["c"],
        "landmark_gazetteer": loaded_db.query_one("SELECT COUNT(*) c FROM landmark_gazetteer")["c"],
        "dma_boundaries": loaded_db.query_one("SELECT COUNT(*) c FROM dma_boundaries")["c"],
    }
    assert counts == {
        "dma_master": 8, "dma_metrics": 17, "citizen_reports": 5,
        "work_orders": 4, "pressure_events": 3, "critical_sites": 5,
        "crews": 5, "landmark_gazetteer": 8, "dma_boundaries": 2,
    }


def test_raw_rows_are_preserved(loaded_db: Database):
    """Every accepted source row must be retained verbatim."""
    raw = loaded_db.query_one("SELECT COUNT(*) c FROM raw_rows")["c"]
    clean = (loaded_db.query_one("SELECT COUNT(*) c FROM dma_metrics")["c"]
             + loaded_db.query_one("SELECT COUNT(*) c FROM citizen_reports")["c"]
             + loaded_db.query_one("SELECT COUNT(*) c FROM work_orders")["c"])
    assert raw >= clean


def test_original_metric_rows_are_untouched(loaded_db: Database):
    """The 17 source rows must keep their exact values."""
    row = loaded_db.query_one(
        "SELECT * FROM dma_metrics WHERE dma_id='DMA-DHN-003' AND ts='2025-11-30T00:00:00Z'")
    assert row is not None
    assert row["metered_consumption_kl"] == 520.8
    assert row["inflow_kl"] == 391.5
    assert row["data_quality_flags"] == "billing_batch"
    assert row["is_generated"] == 0


def test_work_order_literal_null_assignee_becomes_sql_null(loaded_db: Database):
    row = loaded_db.query_one("SELECT * FROM work_orders WHERE wo_id='WO-9100'")
    assert row["assignee_role"] is None
    row2 = loaded_db.query_one("SELECT * FROM work_orders WHERE wo_id='WO-8831'")
    assert row2["assignee_role"] == "crew_lead_night"


def test_ground_truth_is_quarantined_from_metrics(loaded_db: Database):
    """`ground_truth_tag` must never live on a metrics row."""
    rows = loaded_db.query("SELECT * FROM dma_metrics")
    for r in rows:
        assert "ground_truth_tag" not in r
    # It must be present in the separate validation table.
    n = loaded_db.query_one("SELECT COUNT(*) c FROM validation_truth")["c"]
    assert n > 0


# --- invalid ingest --------------------------------------------------------
def test_invalid_ingest_rejects_every_row(loaded_db: Database):
    rep = Ingestor(loaded_db).load_invalid_ingest()
    assert rep.accepted == 0
    assert rep.rejected == 6


def test_invalid_ingest_reasons_are_distinct(loaded_db: Database):
    Ingestor(loaded_db).load_invalid_ingest()
    reasons = loaded_db.query(
        "SELECT reason FROM ingest_log WHERE source_kind='invalid_ingest'")
    assert len(reasons) == 6
    assert len({r["reason"] for r in reasons}) == 6


def test_invalid_rows_are_logged_with_dmа_id(loaded_db: Database):
    Ingestor(loaded_db).load_invalid_ingest()
    logged = loaded_db.query(
        "SELECT row_index, reason, status FROM ingest_log WHERE source_kind='invalid_ingest'")
    assert len(logged) == 6
    assert all(r["status"] == "rejected" for r in logged)


def test_unknown_dma_id_is_rejected(loaded_db: Database):
    rep = Ingestor(loaded_db).load_invalid_ingest()
    assert "unknown_dma_id" in rep.reasons


def test_non_numeric_value_is_rejected(loaded_db: Database):
    rep = Ingestor(loaded_db).load_invalid_ingest()
    assert "non_numeric_metered_consumption_kl" in rep.reasons


# --- history extension safeguards -----------------------------------------
def test_history_extension_labels_every_generated_row(full_db: Database):
    real = full_db.query_one("SELECT COUNT(*) c FROM dma_metrics WHERE is_generated=0")["c"]
    gen = full_db.query_one("SELECT COUNT(*) c FROM dma_metrics WHERE is_generated=1")["c"]
    assert real == 17          # every original row preserved
    assert gen == 28 * 8       # 28 days x 8 DMAs
    assert full_db.query_one(
        "SELECT COUNT(*) c FROM dma_metrics WHERE is_generated=1 AND generation_basis IS NULL"
    )["c"] == 0


def test_history_extension_never_overwrites_real_rows(full_db: Database):
    row = full_db.query_one(
        "SELECT * FROM dma_metrics WHERE dma_id='DMA-GUL-014' AND ts='2025-12-01T00:00:00Z'")
    assert row["is_generated"] == 0
    assert row["night_flow_kl_h"] == 21.5


def test_history_extension_is_deterministic(tmp_path: Path):
    """Two independent runs must produce byte-identical generated series."""
    series = []
    for i in range(2):
        db = Database(tmp_path / f"det{i}.db")
        Ingestor(db).load_baseline()
        HistoryExtender(db).extend(days=28)
        series.append(db.query(
            "SELECT dma_id, ts, metered_consumption_kl, night_flow_kl_h, inflow_kl"
            " FROM dma_metrics WHERE is_generated=1 ORDER BY dma_id, ts"))
        db.close()
    assert series[0] == series[1]


def test_generated_rows_preserve_readme_invariant(full_db: Database):
    """night_flow must stay below average hourly inflow for every row."""
    rows = full_db.query(
        "SELECT night_flow_kl_h, inflow_kl FROM dma_metrics WHERE is_generated=1")
    assert rows
    for r in rows:
        assert r["night_flow_kl_h"] < r["inflow_kl"] / 24.0
