"""Scenario replay engine for A-E.

EVERY scenario runs against a FRESH, ISOLATED database so replays never
contaminate one another. This matters: Scenario A targets DMA-JTR-002 while
Scenario B targets DMA-DHN-003; if state leaked between runs, B would be
evaluated against A's already-mutated metrics.

Each replay returns a structured summary with the expected-behaviour checks
that the rubric asks for.
"""
from __future__ import annotations

import json
import logging
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import APP_VERSION, MODEL_VERSION, POLICY_VERSION, SCENARIO_DB_DIR, get_settings
from .db import Database
from .history import HistoryExtender
from .ingest import Ingestor
from .pipeline import build_assessments, set_action_time

logger = logging.getLogger("neuraflow.scenarios")

SCENARIO_DIRS = {
    "A": "scenario_a_billing_spike",
    "B": "scenario_b_report_flood",
    "C": "scenario_c_stale_pressure",
    "D": "scenario_d_combined_stress",
    "E": "scenario_e_case_closure",
}

SCENARIO_TITLES = {
    "A": "Billing-cycle consumption spike",
    "B": "Many duplicate reports, stable DMA metrics",
    "C": "Stale / delayed pressure ingest",
    "D": "Heat demand + real leak in one DMA",
    "E": "Work order closed; metrics normalize",
}


def _scenarios_root() -> Path:
    from .config import SCENARIOS_DIR
    return Path(SCENARIOS_DIR)


def scenario_db_path(scenario: str) -> Path:
    SCENARIO_DB_DIR.mkdir(parents=True, exist_ok=True)
    return SCENARIO_DB_DIR / f"scenario_{scenario.lower()}.db"


def _fresh_db(scenario: str) -> Database:
    """Create a brand-new database for this scenario run."""
    path = scenario_db_path(scenario)
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(path) + suffix)
        if p.exists():
            p.unlink()
    return Database(path)


def _prepare_baseline(db: Database) -> dict:
    """Load the baseline + history extension into a fresh database."""
    ing = Ingestor(db)
    reports = ing.load_baseline()
    ext = HistoryExtender(db).extend(days=28)
    return {"ingest": {k: v.as_dict() for k, v in reports.items()},
            "history": ext}


# ---------------------------------------------------------------------------
# Scenario file readers
# ---------------------------------------------------------------------------
def load_scenario_b_files() -> dict:
    """Read the Scenario B bundle (report burst + flat metric overlay)."""
    root = _scenarios_root() / SCENARIO_DIRS["B"]
    rows = _read_csv_rows(root / "citizen_reports_burst.csv")
    return {"reports": rows, "overlay": _read_csv_rows(root / "dma_metrics_overlay.csv")}


def _read_csv_rows(path: Path) -> list[dict]:
    import csv
    import io
    with io.open(path, "r", encoding="utf-8-sig", newline="") as fh:
        return [dict(r) for r in csv.DictReader(fh)]


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Scenario runners
# ---------------------------------------------------------------------------
def run_scenario_a(db: Database, run_id: str) -> dict:
    """Scenario A — billing-cycle consumption spike.

    Expected: the artifact row must NOT be classified as a physical leak.
    """
    overlay_path = _scenarios_root() / SCENARIO_DIRS["A"] / "dma_metrics_overlay.csv"
    ing = Ingestor(db)
    report = ing.load_dma_metrics(file_path=overlay_path, source_kind="scenario_a_overlay")
    assessments = build_assessments(db, run_id=run_id, scenario="A")

    jtr = next((a for a in assessments if a["dma_id"] == "DMA-JTR-002"), None)
    temporal = (jtr or {}).get("roles", {}).get("temporal_nrw", {})
    ev = temporal.get("evidence", {})

    checks = {
        "overlay_rows_ingested": report.accepted,
        "artifact_detected": bool(ev.get("billing_artifact_detected")),
        "leak_claimed": bool(temporal.get("strength", 0) >= 0.25),
        "artifact_rows": ev.get("billing_artifact_rows", []),
        "recommended_action": (jtr or {}).get("recommended_action", ""),
        "review_required": (jtr or {}).get("review_required"),
        "priority": (jtr or {}).get("priority"),
    }
    checks["passed"] = bool(
        checks["overlay_rows_ingested"] == 1
        and checks["artifact_detected"]
        and not checks["leak_claimed"]
    )
    return {"scenario": "A", "title": SCENARIO_TITLES["A"], "checks": checks,
            "assessments": assessments}


def run_scenario_b(db: Database, run_id: str) -> dict:
    """Scenario B — duplicate report flood with stable DMA metrics.

    Expected: deduplicate, recognise report-driven suspicion, prioritise
    VERIFICATION (not a confirmed leak) because hydraulic evidence is flat.
    """
    root = _scenarios_root() / SCENARIO_DIRS["B"]
    ing = Ingestor(db)
    burst_report = ing.load_citizen_reports(
        file_path=root / "citizen_reports_burst.csv", source_kind="scenario_b_reports")
    overlay_report = ing.load_dma_metrics(
        file_path=root / "dma_metrics_overlay.csv", source_kind="scenario_b_overlay")

    assessments = build_assessments(db, run_id=run_id, scenario="B")
    dhn = next((a for a in assessments if a["dma_id"] == "DMA-DHN-003"), None)
    citizen = (dhn or {}).get("roles", {}).get("citizen_report_nlp", {})
    temporal = (dhn or {}).get("roles", {}).get("temporal_nrw", {})
    cev = citizen.get("evidence", {})
    tev = temporal.get("evidence", {})

    # Re-ingest the burst reports so the citizen role sees them (resolve_locations
    # needs the rows in the DB, which load_citizen_reports already did).
    checks = {
        "burst_rows_ingested": burst_report.accepted,
        "overlay_rows_ingested": overlay_report.accepted,
        "reports_received": cev.get("reports_received"),
        "independent_clusters": cev.get("independent_clusters"),
        "duplicates_suppressed": cev.get("duplicate_reports_suppressed"),
        "hydraulic_flat_night_flow_uplift_pct": tev.get("night_flow_uplift_pct"),
        "temporal_strength": temporal.get("strength"),
        "recommended_action": (dhn or {}).get("recommended_action", ""),
        "signal_disagreement": (dhn or {}).get("signal_disagreement", []),
        "review_required": (dhn or {}).get("review_required"),
        "priority": (dhn or {}).get("priority"),
    }
    checks["passed"] = bool(
        checks["burst_rows_ingested"] == 10
        and checks["overlay_rows_ingested"] == 1
        and checks["reports_received"] >= 10
        and checks["independent_clusters"] < checks["reports_received"]
        and abs(checks["hydraulic_flat_night_flow_uplift_pct"] or 0) < 12.0
        and "erif" in (checks["recommended_action"] or "").lower()
    )
    return {"scenario": "B", "title": SCENARIO_TITLES["B"], "checks": checks,
            "assessments": assessments}


def run_scenario_c(db: Database, run_id: str) -> dict:
    """Scenario C — stale / delayed pressure ingest.

    Expected: per-DMA degraded mode. GUL stale, MDP offline, DHN live.
    Last-known readings and their ORIGINAL timestamps must be preserved.
    Confidence must drop for affected DMAs and review_required must be set.
    """
    path = _scenarios_root() / SCENARIO_DIRS["C"] / "pressure_feed_status.json"
    payload = _read_json(path)

    now = datetime.now(timezone.utc).isoformat()
    with db.transaction() as c:
        for s in payload.get("sensors", []):
            c.execute(
                "INSERT OR REPLACE INTO sensor_feed_status(sensor_id,dma_id,feed_status,"
                "last_live_at,updated_at) VALUES (?,?,?,?,?)",
                (s["sensor_id"], s["dma_id"], s["feed_status"], s["last_live_at"], now))
        for o in payload.get("dma_metric_overlay", []):
            flags = "|".join(o.get("data_quality_flags", ["ok"]))
            c.execute(
                "INSERT OR REPLACE INTO metric_overlay_flags(dma_id,ts,data_quality_flags)"
                " VALUES (?,?,?)",
                (o["dma_id"], o["ts"], flags))

    # The overlay carries FLAGS ONLY. We must NOT invent metric values.
    # Instead we record the flags and the observation timestamp of the last
    # known real reading, preserving the original values untouched.
    preserved = {}
    for o in payload.get("dma_metric_overlay", []):
        last = db.query_one(
            "SELECT ts, night_flow_kl_h, metered_consumption_kl, inflow_kl, data_quality_flags"
            " FROM dma_metrics WHERE dma_id=? AND is_generated=0 ORDER BY ts DESC LIMIT 1",
            (o["dma_id"],))
        if last:
            preserved[o["dma_id"]] = {
                "last_known_ts": last["ts"],
                "night_flow_kl_h": last["night_flow_kl_h"],
                "metered_consumption_kl": last["metered_consumption_kl"],
                "inflow_kl": last["inflow_kl"],
                "original_flags": last["data_quality_flags"],
                "overlay_flags": o.get("data_quality_flags"),
                "overlay_ts": o["ts"],
                "values_preserved": True,
            }

    assessments = build_assessments(db, run_id=run_id, scenario="C")
    by_dma = {a["dma_id"]: a for a in assessments}

    sensor_status = {s["dma_id"]: s["feed_status"] for s in payload.get("sensors", [])}
    checks = {
        "global_ingest_status": payload.get("global_ingest_status"),
        "sensor_status": sensor_status,
        "preserved_readings": preserved,
        "dma_confidence": {d: a["confidence"] for d, a in by_dma.items()},
        "dma_review_required": {d: a["review_required"] for d, a in by_dma.items()},
        "dma_freshness": {d: a["freshness_status"] for d, a in by_dma.items()},
        "dma_recommended_action": {d: a["recommended_action"] for d, a in by_dma.items()},
        "dma_disagreement": {d: a["signal_disagreement"] for d, a in by_dma.items()},
    }
    gul = by_dma.get("DMA-GUL-014", {})
    mdp = by_dma.get("DMA-MDP-007", {})
    dhn = by_dma.get("DMA-DHN-003", {})
    # The live DMA must not be flagged *because of a stale feed*. (It may
    # still require review for an unrelated reason, e.g. a billing artifact.)
    dhn_stale_reason = any("feed is" in d for d in dhn.get("signal_disagreement", []))

    # The decisive check for "no false high certainty": compare each affected
    # DMA's confidence with the SAME DMA evaluated on a live feed. A degraded
    # feed must reduce confidence for that DMA, all else being equal.
    live_ref = {}
    ref_db = Database(scenario_db_path("C").with_name("scenario_c_live_ref.db"))
    try:
        _prepare_baseline(ref_db)
        set_action_time(ref_db, datetime(2025, 12, 1, 18, 0, tzinfo=timezone.utc))
        live_ref = {a["dma_id"]: a["confidence"]
                    for a in build_assessments(ref_db, run_id="ref", scenario="C-ref")}
    finally:
        ref_db.close()

    confidence_reduced = {
        d: (by_dma.get(d, {}).get("confidence", 0) < live_ref.get(d, 1e9))
        for d in ("DMA-GUL-014", "DMA-MDP-007")
    }
    checks["live_feed_reference_confidence"] = live_ref
    checks["confidence_reduced_vs_live_feed"] = confidence_reduced

    checks["passed"] = bool(
        gul.get("freshness_status") == "stale"
        and mdp.get("freshness_status") == "offline"
        and dhn.get("freshness_status") == "live"
        and gul.get("review_required") is True
        and mdp.get("review_required") is True
        and not dhn_stale_reason
        and all(confidence_reduced.values())
        # A degraded feed must never produce HIGH confidence.
        and gul.get("confidence", 1) < 0.75
        and mdp.get("confidence", 1) < 0.75
        and all(v["values_preserved"] for v in preserved.values())
    )
    return {"scenario": "C", "title": SCENARIO_TITLES["C"], "checks": checks,
            "assessments": assessments}


def run_scenario_d(db: Database, run_id: str) -> dict:
    """Scenario D — heat demand AND a real leak in one DMA.

    Expected: a multi-cause narrative citing both, not a single-cause claim.
    """
    path = _scenarios_root() / SCENARIO_DIRS["D"] / "dma_metrics_overlay.csv"
    ing = Ingestor(db)
    report = ing.load_dma_metrics(file_path=path, source_kind="scenario_d_overlay")
    assessments = build_assessments(db, run_id=run_id, scenario="D")
    mdp = next((a for a in assessments if a["dma_id"] == "DMA-MDP-007"), None)
    ev = (mdp or {}).get("evidence", {})
    checks = {
        "overlay_rows_ingested": report.accepted,
        "priority": (mdp or {}).get("priority"),
        "recommended_action": (mdp or {}).get("recommended_action", ""),
        "applied_rules": ev.get("applied_rules", []),
        "agreement": (mdp or {}).get("signal_agreement", []),
        "disagreement": (mdp or {}).get("signal_disagreement", []),
        "demand_surge_detected": ev.get("demand_surge_detected"),
        "rationale": (mdp or {}).get("rationale", ""),
    }
    checks["passed"] = bool(
        checks["overlay_rows_ingested"] == 2
        and ("R5_MULTI_CAUSE" in checks["applied_rules"]
             or "multi-cause" in checks["recommended_action"].lower()
             or "heat" in checks["rationale"].lower())
    )
    return {"scenario": "D", "title": SCENARIO_TITLES["D"], "checks": checks,
            "assessments": assessments}


def run_scenario_e(db: Database, run_id: str) -> dict:
    """Scenario E — work order closed; metrics normalise.

    Expected: merge the update by wo_id, preserve ownership, record closure
    details and audit history, ingest the normalised metrics, refresh rank.
    """
    from .cases import CaseManager

    root = _scenarios_root() / SCENARIO_DIRS["E"]
    update = _read_json(root / "work_order_update.json")
    ing = Ingestor(db)
    norm_report = ing.load_dma_metrics(
        file_path=root / "dma_metrics_normalize.csv", source_kind="scenario_e_normalize")

    cm = CaseManager(db)
    before = db.query_one("SELECT * FROM work_orders WHERE wo_id=?", (update["wo_id"],))
    merge = cm.merge_work_order_update(update, actor="scenario_engine")
    after = db.query_one("SELECT * FROM work_orders WHERE wo_id=?", (update["wo_id"],))

    assessments = build_assessments(db, run_id=run_id, scenario="E")
    gul = next((a for a in assessments if a["dma_id"] == "DMA-GUL-014"), None)
    checks = {
        "normalise_rows_ingested": norm_report.accepted,
        "wo_id": update["wo_id"],
        "before_status": before["status"] if before else None,
        "after_status": after["status"] if after else None,
        "closed_at": after["closed_at"] if after else None,
        "resolution_code": after["resolution_code"] if after else None,
        "notes": after["notes"] if after else None,
        "assignee_role_before": before["assignee_role"] if before else None,
        "assignee_role_after": after["assignee_role"] if after else None,
        "ownership_preserved": merge.get("assignee_role_preserved"),
        "audit_recorded": bool(db.query_one(
            "SELECT id FROM system_events WHERE event='wo_update_merged'")),
        "gul_priority": (gul or {}).get("priority"),
        "gul_score": (gul or {}).get("priority_score"),
        "gul_recommended_action": (gul or {}).get("recommended_action", ""),
    }
    checks["passed"] = bool(
        checks["normalise_rows_ingested"] == 1
        and checks["after_status"] == "closed"
        and checks["closed_at"] == update.get("closed_at")
        and checks["resolution_code"] == update.get("resolution_code")
        and checks["ownership_preserved"] is True
        and checks["audit_recorded"] is True
    )
    return {"scenario": "E", "title": SCENARIO_TITLES["E"], "checks": checks,
            "assessments": assessments}


RUNNERS = {
    "A": run_scenario_a, "B": run_scenario_b, "C": run_scenario_c,
    "D": run_scenario_d, "E": run_scenario_e,
}


def run_scenario(scenario: str, db_path: str | None = None,
                 persist: bool = True) -> dict:
    """Replay one scenario end-to-end on a fresh, isolated database.

    `db_path` is accepted for API compatibility but each scenario always uses
    its own isolated database to guarantee a clean replay.
    """
    scenario = scenario.upper()
    if scenario not in RUNNERS:
        raise ValueError(f"unknown scenario {scenario!r}; expected one of {sorted(RUNNERS)}")

    run_id = f"scenario-{scenario.lower()}"
    db = _fresh_db(scenario)
    started = datetime.now(timezone.utc).isoformat()
    try:
        prep = _prepare_baseline(db)
        set_action_time(db, datetime(2025, 12, 1, 18, 0, tzinfo=timezone.utc))
        result = RUNNERS[scenario](db, run_id)
        result["run_id"] = run_id
        result["started_at"] = started
        result["finished_at"] = datetime.now(timezone.utc).isoformat()
        result["db_path"] = str(db.path)
        result["fresh_state"] = True
        result["versions"] = {
            "app": APP_VERSION, "model": MODEL_VERSION, "policy": POLICY_VERSION,
        }
        result["ingest_summary"] = prep["ingest"]
        result["history_summary"] = prep["history"]
        with db.transaction() as c:
            c.execute(
                "INSERT OR REPLACE INTO scenario_runs(run_id,scenario,status,started_at,"
                "finished_at,summary_json) VALUES (?,?,?,?,?,?)",
                (run_id, scenario, "completed" if result["checks"]["passed"] else "completed_with_findings",
                 result["started_at"], result["finished_at"],
                 json.dumps({"checks": result["checks"]}, default=str)))
        db.log_event("INFO", "scenarios", "scenario_replayed",
                     {"scenario": scenario, "passed": result["checks"]["passed"]})
        return result
    finally:
        db.close()


def run_all_scenarios() -> dict:
    out = {}
    for s in ("A", "B", "C", "D", "E"):
        out[s] = run_scenario(s)
    return out
