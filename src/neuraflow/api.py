"""FastAPI application — the NeuraFlow operator command backend.

Serves:
  * GET  /                    -> the operator console (single HTML page)
  * GET  /health              -> liveness/readiness + versions + degraded flags
  * GET  /api/queue           -> ranked investigation queue
  * GET  /api/dma/{dma_id}    -> full evidence for one DMA
  * GET  /api/cases           -> case list
  * GET  /api/cases/{id}      -> one case with its audit trail
  * POST /api/cases/{id}/assign|acknowledge|escalate|close|note
  * POST /api/scenarios/{A-E}/replay   -> replay a scenario (fresh state)
  * GET  /api/scenarios/{A-E}          -> last replay summary
  * GET  /api/map             -> DMA centroids, boundaries, critical sites
  * GET  /api/metrics         -> simple Prometheus-style text metrics
  * GET  /api/alerts          -> Bengali + English operational alerts

Safety invariants enforced by this layer:
  * No endpoint dispatches a crew. Assignment only records a proposal for
    a named human owner.
  * Wording is "suspected loss", "needs verification", "unusual pattern".
  * Nothing automatic mutates billing, valves or service.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from .cases import CaseError, CaseManager
from .config import APP_VERSION, MODEL_VERSION, POLICY_VERSION, get_settings
from .db import Database
from .history import HistoryExtender
from .ingest import Ingestor
from .pipeline import build_assessments, rank_explanation
from .scenarios import SCENARIO_TITLES, run_scenario

logger = logging.getLogger("neuraflow.api")

app = FastAPI(title="NeuraFlow Command Platform", version=APP_VERSION)

_lock = threading.Lock()
_db: Database | None = None
_scenario_db: Database | None = None
_state: dict[str, Any] = {"scenario": None, "run_id": None, "last_replay": {}}


def get_db() -> Database:
    """Return the database the console should currently be serving.

    When a scenario has been replayed, the console serves THAT scenario's
    isolated database, so the operator sees the replayed state (stale feeds,
    injected reports, merged work orders) rather than the untouched baseline.
    Before any replay it serves the live baseline database.
    """
    global _db, _scenario_db
    scenario = _state.get("scenario")
    if scenario:
        if _scenario_db is None:
            from .scenarios import scenario_db_path
            _scenario_db = Database(scenario_db_path(scenario))
        return _scenario_db
    if _db is None:
        _db = Database(os.environ.get("NEURAFLOW_DB"))
    return _db


def reset_to_baseline() -> None:
    """Return the console to the live baseline after a scenario replay."""
    global _scenario_db
    if _scenario_db is not None:
        try:
            _scenario_db.close()
        except Exception:
            pass
        _scenario_db = None
    _state["scenario"] = None
    _state["run_id"] = None


def bootstrap(force: bool = False) -> Database:
    """Ensure the operational database has the baseline + history loaded."""
    db = get_db()
    n = db.query_one("SELECT COUNT(*) c FROM dma_metrics")["c"]
    if force or n == 0:
        ing = Ingestor(db)
        ing.load_baseline()
        HistoryExtender(db).extend(days=28)
        logger.info("baseline + history loaded into %s", db.path)
    return db


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------
class AssignRequest(BaseModel):
    owner_role: str = Field(min_length=1)
    owner_name: str = Field(min_length=1)
    crew_id: str | None = None
    actor: str = "operator"


class AckRequest(BaseModel):
    actor: str = "operator"
    note: str | None = None


class EscalateRequest(BaseModel):
    actor: str = "operator"
    reason: str = Field(min_length=1)


class CloseRequest(BaseModel):
    actor: str = "operator"
    resolution_code: str = Field(min_length=1)
    notes: str | None = None


class NoteRequest(BaseModel):
    actor: str = "operator"
    note: str = Field(min_length=1)


class CreateCaseRequest(BaseModel):
    dma_id: str
    actor: str = "operator"


# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------
@app.on_event("startup")
def on_startup() -> None:
    logging.basicConfig(
        level=getattr(logging, os.environ.get("NEURAFLOW_LOG_LEVEL", "INFO").upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
    )
    bootstrap()


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------
@app.get("/health")
def health() -> JSONResponse:
    db = get_db()
    counts = {}
    for t in ("dma_master", "dma_metrics", "citizen_reports", "work_orders",
              "pressure_events", "critical_sites", "crews", "landmark_gazetteer",
              "dma_assessments", "cases", "ingest_log"):
        try:
            counts[t] = db.query_one(f"SELECT COUNT(*) c FROM {t}")["c"]
        except Exception:
            counts[t] = None
    degraded = counts.get("dma_metrics", 0) == 0
    status = "degraded" if degraded else "ok"
    return JSONResponse({
        "status": status,
        "app_version": APP_VERSION,
        "model_version": MODEL_VERSION,
        "policy_version": POLICY_VERSION,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "database": str(db.path),
        "active_scenario": _state.get("scenario"),
        "counts": counts,
        "rejected_rows_logged": counts.get("ingest_log"),
    })


# ---------------------------------------------------------------------------
# Queue
# ---------------------------------------------------------------------------
def _queue_rows(db: Database, scenario: str | None = None) -> list[dict]:
    assessments = build_assessments(db, run_id=_state.get("run_id") or "live",
                                    scenario=scenario, persist=False)
    return assessments


@app.get("/api/queue")
def api_queue() -> JSONResponse:
    db = get_db()
    rows = _queue_rows(db, _state.get("scenario"))
    return JSONResponse({
        "scenario": _state.get("scenario"),
        "run_id": _state.get("run_id"),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "explanation": rank_explanation(rows),
        "queue": [
            {
                "rank": r["rank"],
                "dma_id": r["dma_id"],
                "name": _dma_name(db, r["dma_id"]),
                "priority": r["priority"],
                "priority_score": round(r["priority_score"], 4),
                "confidence": round(r["confidence"], 4),
                "review_required": r["review_required"],
                "freshness_status": r["freshness_status"],
                "recommended_action": r["recommended_action"],
                "factors": _factors(r),
                "role_strengths": {k: v["strength"] for k, v in r["roles"].items()},
                "signal_agreement": r["signal_agreement"],
                "signal_disagreement": r["signal_disagreement"],
            }
            for r in rows
        ],
    })


def _dma_name(db: Database, dma_id: str) -> str:
    row = db.query_one("SELECT name FROM dma_master WHERE dma_id=?", (dma_id,))
    return row["name"] if row else dma_id


def _factors(r: dict) -> list[dict]:
    """Visible, inspectable ranking factors for one DMA."""
    ev = r["evidence"]
    roles = r["roles"]
    return [
        {"name": "Evidence strength", "value": ev.get("evidence_strength"), "detail": "weighted combination of the four role outputs"},
        {"name": "Signal agreement", "value": len(r["signal_agreement"]),
         "detail": "; ".join(r["signal_agreement"]) or "no corroborating signals"},
        {"name": "Temporal / NRW", "value": roles.get("temporal_nrw", {}).get("strength"),
         "detail": roles.get("temporal_nrw", {}).get("verdict", "")},
        {"name": "Hydraulic / stress", "value": roles.get("hydraulic_stress", {}).get("strength"),
         "detail": roles.get("hydraulic_stress", {}).get("verdict", "")},
        {"name": "Citizen reports", "value": roles.get("citizen_report_nlp", {}).get("strength"),
         "detail": roles.get("citizen_report_nlp", {}).get("verdict", "")},
        {"name": "Impact / crew", "value": roles.get("impact_crew_priority", {}).get("strength"),
         "detail": roles.get("impact_crew_priority", {}).get("verdict", "")},
        {"name": "Data freshness", "value": ev.get("freshness_factor"),
         "detail": f"pressure feed {r['freshness_status']}"},
        {"name": "Confidence", "value": round(r["confidence"], 4),
         "detail": ev.get("confidence_formula", "")},
    ]


@app.get("/api/dma/{dma_id}")
def api_dma(dma_id: str) -> JSONResponse:
    db = get_db()
    rows = _queue_rows(db, _state.get("scenario"))
    match = next((r for r in rows if r["dma_id"] == dma_id), None)
    if not match:
        raise HTTPException(status_code=404, detail=f"unknown DMA {dma_id}")
    sites = db.query("SELECT * FROM critical_sites WHERE dma_id=?", (dma_id,))
    wos = db.query("SELECT * FROM work_orders WHERE dma_id=?", (dma_id,))
    events = db.query("SELECT * FROM pressure_events WHERE dma_id=?", (dma_id,))
    sensor = db.query_one("SELECT * FROM sensor_feed_status WHERE dma_id=?", (dma_id,))
    cases = [c for c in CaseManager(db).list_cases(dma_id=dma_id)]
    return JSONResponse({
        "dma_id": dma_id,
        "name": _dma_name(db, dma_id),
        "rank": match["rank"],
        "priority": match["priority"],
        "priority_score": match["priority_score"],
        "confidence": match["confidence"],
        "review_required": match["review_required"],
        "freshness_status": match["freshness_status"],
        "recommended_action": match["recommended_action"],
        "rationale": match["rationale"],
        "alternatives": match["alternatives"],
        "signal_agreement": match["signal_agreement"],
        "signal_disagreement": match["signal_disagreement"],
        "factors": _factors(match),
        "roles": match["roles"],
        "evidence": match["evidence"],
        "critical_sites": sites,
        "work_orders": wos,
        "pressure_events": events,
        "sensor_feed_status": sensor,
        "cases": cases,
        "human_decision_required": _human_decisions(match),
    })


def _human_decisions(match: dict) -> list[str]:
    """What a human operator still has to decide (never automated)."""
    out = []
    if match["review_required"]:
        out.append("Confirm the finding before any field activity is scheduled.")
    out.append("Decide whether to send a crew, hold, or escalate for review.")
    out.append("Confirm the field crew is the right resource and is on shift.")
    if match["evidence"].get("billing_artifact_detected"):
        out.append("Decide whether to raise a billing-data reconciliation request.")
    if match["evidence"].get("feed_degraded"):
        out.append("Decide whether to wait for the restored feed or order a manual survey.")
    if match["roles"].get("citizen_report_nlp", {}).get("evidence", {}).get("ambiguous_clusters"):
        out.append("Resolve the flagged ambiguous report location.")
    out.append("Own the case and record the outcome in the audit trail.")
    return out


# ---------------------------------------------------------------------------
# Cases
# ---------------------------------------------------------------------------
@app.get("/api/cases")
def api_cases() -> JSONResponse:
    return JSONResponse({"cases": CaseManager(get_db()).list_cases()})


@app.get("/api/cases/{case_id}")
def api_case(case_id: str) -> JSONResponse:
    try:
        return JSONResponse(CaseManager(get_db()).get_case(case_id))
    except CaseError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/api/cases")
def api_create_case(req: CreateCaseRequest) -> JSONResponse:
    db = get_db()
    rows = _queue_rows(db, _state.get("scenario"))
    match = next((r for r in rows if r["dma_id"] == req.dma_id), None)
    if not match:
        raise HTTPException(status_code=404, detail=f"unknown DMA {req.dma_id}")
    cm = CaseManager(db)
    case = cm.create_case(
        dma_id=req.dma_id, priority=match["priority"], confidence=match["confidence"],
        recommended_action=match["recommended_action"],
        evidence={"rationale": match["rationale"], "factors": _factors(match),
                  "alternatives": match["alternatives"],
                  "signal_agreement": match["signal_agreement"],
                  "signal_disagreement": match["signal_disagreement"]},
        run_id=_state.get("run_id"))
    db.log_event("INFO", "cases", "case_created", {"case_id": case["case_id"], "dma_id": req.dma_id})
    return JSONResponse(case, status_code=201)


@app.post("/api/cases/{case_id}/assign")
def api_assign(case_id: str, req: AssignRequest) -> JSONResponse:
    cm = CaseManager(get_db())
    try:
        case = cm.assign_case(case_id, owner_role=req.owner_role, owner_name=req.owner_name,
                               actor=req.actor, crew_id=req.crew_id)
    except CaseError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return JSONResponse(case)


@app.post("/api/cases/{case_id}/acknowledge")
def api_acknowledge(case_id: str, req: AckRequest) -> JSONResponse:
    cm = CaseManager(get_db())
    try:
        case = cm.acknowledge_case(case_id, actor=req.actor, note=req.note)
    except CaseError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return JSONResponse(case)


@app.post("/api/cases/{case_id}/escalate")
def api_escalate(case_id: str, req: EscalateRequest) -> JSONResponse:
    cm = CaseManager(get_db())
    try:
        case = cm.escalate_case(case_id, actor=req.actor, reason=req.reason)
    except CaseError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return JSONResponse(case)


@app.post("/api/cases/{case_id}/close")
def api_close(case_id: str, req: CloseRequest) -> JSONResponse:
    cm = CaseManager(get_db())
    try:
        case = cm.close_case(case_id, actor=req.actor,
                             resolution_code=req.resolution_code, notes=req.notes)
    except CaseError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return JSONResponse(case)


@app.post("/api/cases/{case_id}/note")
def api_note(case_id: str, req: NoteRequest) -> JSONResponse:
    cm = CaseManager(get_db())
    try:
        case = cm.log_note(case_id, actor=req.actor, note=req.note)
    except CaseError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return JSONResponse(case)


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------
@app.post("/api/scenarios/{scenario}/replay")
def api_replay(scenario: str) -> JSONResponse:
    global _scenario_db
    scenario = scenario.upper()
    if scenario not in ("A", "B", "C", "D", "E"):
        raise HTTPException(status_code=404, detail="scenario must be one of A, B, C, D, E")
    with _lock:
        # Drop any cached handle so the console re-opens the freshly replayed
        # database rather than a stale handle from a previous replay.
        if _scenario_db is not None:
            try:
                _scenario_db.close()
            except Exception:
                pass
            _scenario_db = None
        result = run_scenario(scenario)
        _state["scenario"] = scenario
        _state["run_id"] = result["run_id"]
        _state["last_replay"][scenario] = {
            "title": result["title"],
            "passed": result["checks"]["passed"],
            "checks": result["checks"],
            "run_id": result["run_id"],
            "db_path": result["db_path"],
            "fresh_state": result["fresh_state"],
            "started_at": result["started_at"],
            "finished_at": result["finished_at"],
        }
    return JSONResponse(_state["last_replay"][scenario])


@app.post("/api/scenarios/reset")
def api_reset() -> JSONResponse:
    """Return the console to the live baseline (no scenario overlay)."""
    with _lock:
        reset_to_baseline()
    return JSONResponse({"status": "ok", "active_scenario": None})


@app.get("/api/scenarios/{scenario}")
def api_scenario_status(scenario: str) -> JSONResponse:
    scenario = scenario.upper()
    last = _state.get("last_replay", {}).get(scenario)
    if not last:
        return JSONResponse({"scenario": scenario, "title": SCENARIO_TITLES.get(scenario),
                             "replayed": False})
    return JSONResponse({"scenario": scenario, "replayed": True, **last})


@app.get("/api/scenarios")
def api_scenarios() -> JSONResponse:
    return JSONResponse({
        "available": [
            {"id": s, "title": SCENARIO_TITLES[s],
             "replayed": s in _state.get("last_replay", {}),
             "passed": _state.get("last_replay", {}).get(s, {}).get("passed")}
            for s in ("A", "B", "C", "D", "E")
        ],
        "active_scenario": _state.get("scenario"),
    })


# ---------------------------------------------------------------------------
# Map + alerts + metrics
# ---------------------------------------------------------------------------
@app.get("/api/map")
def api_map() -> JSONResponse:
    db = get_db()
    dmas = db.query("SELECT * FROM dma_master")
    bounds = {b["dma_id"]: json.loads(b["geometry_json"]) for b in db.query("SELECT * FROM dma_boundaries")}
    sites = db.query("SELECT * FROM critical_sites")
    rows = _queue_rows(db, _state.get("scenario"))
    prio = {r["dma_id"]: r for r in rows}
    return JSONResponse({
        "dmas": [
            {
                "dma_id": d["dma_id"], "name": d["name"], "zone_code": d["zone_code"],
                "lat": d["centroid_lat"], "lon": d["centroid_lon"],
                "population_est": d["population_est"],
                "polygon": bounds.get(d["dma_id"]),
                "priority": prio.get(d["dma_id"], {}).get("priority"),
                "priority_score": prio.get(d["dma_id"], {}).get("priority_score"),
                "confidence": prio.get(d["dma_id"], {}).get("confidence"),
                "review_required": prio.get(d["dma_id"], {}).get("review_required"),
                "freshness_status": prio.get(d["dma_id"], {}).get("freshness_status"),
            }
            for d in dmas
        ],
        "critical_sites": sites,
    })


@app.get("/api/alerts")
def api_alerts() -> JSONResponse:
    """Operational alerts in Bengali and English, built only from stored evidence."""
    db = get_db()
    rows = _queue_rows(db, _state.get("scenario"))
    alerts = []
    for r in rows[:3]:
        tem = r["roles"].get("temporal_nrw", {}).get("evidence", {})
        cit = r["roles"].get("citizen_report_nlp", {}).get("evidence", {})
        nf = tem.get("night_flow_uplift_pct", 0.0)
        reports = cit.get("reports_received", 0)
        clusters = cit.get("independent_clusters", 0)
        bn = (f"{r['dma_id']} এলাকায় রাতের পানির গড় {nf:.0f}% বেশি এবং "
              f"{reports} টি অভিযোগ ({clusters} স্বতন্ত্র ক্লাস্টার) রিপোর্ট হয়েছে। "
              f"এটি সন্দেহযোগ্য ক্ষতি, যাচাই প্রয়োজন।")
        en = (f"{r['dma_id']}: overnight flow is {nf:.0f}% above its own baseline and "
              f"{reports} citizen reports ({clusters} independent clusters) were logged. "
              f"This is a suspected loss pattern that needs verification.")
        alerts.append({
            "dma_id": r["dma_id"], "name": _dma_name(db, r["dma_id"]),
            "priority": r["priority"], "confidence": r["confidence"],
            "review_required": r["review_required"],
            "alert_bn": bn, "alert_en": en,
            "recommended_action": r["recommended_action"],
        })
    return JSONResponse({"alerts": alerts})


@app.get("/api/metrics", response_class=PlainTextResponse)
def api_metrics() -> str:
    db = get_db()
    lines = []
    for t in ("dma_master", "dma_metrics", "citizen_reports", "work_orders",
              "pressure_events", "cases", "ingest_log"):
        try:
            c = db.query_one(f"SELECT COUNT(*) c FROM {t}")["c"]
        except Exception:
            c = 0
        lines.append(f"neuraflow_{t}_total {c}")
    gen = db.query_one("SELECT COUNT(*) c FROM dma_metrics WHERE is_generated=1")["c"]
    lines.append(f"neuraflow_generated_observations_total {gen}")
    rej = db.query_one("SELECT COUNT(*) c FROM ingest_log WHERE status='rejected'")["c"]
    lines.append(f"neuraflow_ingest_rejected_total {rej}")
    lines.append(f'neuraflow_active_scenario{{scenario="{_state.get("scenario")}"}} 1')
    lines.append(f"neuraflow_model_info{{model=\"{MODEL_VERSION}\",policy=\"{POLICY_VERSION}\"}} 1")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# HTML operator console
# ---------------------------------------------------------------------------
from .web import OPERATOR_HTML  # noqa: E402


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    return HTMLResponse(OPERATOR_HTML)
