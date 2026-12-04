"""Pipeline: build DetectorContexts, run the four roles, fuse, rank.

This module is the single orchestration point used by the CLI, the API and
the scenario engine, so all three always agree.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Sequence

from .config import (
    ALL_ROLES, ROLE_CITIZEN, ROLE_HYDRAULIC, ROLE_IMPACT, ROLE_TEMPORAL,
)
from .db import Database
from .fusion import FusionEngine, priority_label
from .intelligence.citizen import CitizenRole, Gazetteer
from .intelligence.hydraulic import HydraulicInputs, HydraulicRole
from .intelligence.impact import Crew, ImpactRole, recommended_crew_type_for
from .intelligence.temporal import DetectorContext, RoleResult, TemporalRole

logger = logging.getLogger("neuraflow.pipeline")


def _parse_ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def build_contexts(db: Database) -> dict[str, DetectorContext]:
    """Split metric rows per DMA into REAL evidence and GENERATED baseline."""
    rows = db.query(
        "SELECT dma_id, ts, metered_consumption_kl, night_flow_kl_h, inflow_kl,"
        " data_quality_flags, is_generated FROM dma_metrics ORDER BY dma_id, ts")
    ctxs: dict[str, DetectorContext] = {}
    for r in rows:
        ctx = ctxs.setdefault(r["dma_id"], DetectorContext(dma_id=r["dma_id"]))
        if r["is_generated"]:
            ctx.baseline_rows.append(r)
        else:
            ctx.real_rows.append(r)
    return ctxs


def _action_time(db: Database) -> datetime:
    """The operational 'now' for the platform.

    The README states "On the evening of 2025-12-01 only one night acoustic
    crew is available", so the operational reference time is the evening of
    the latest real metric day. We derive it from the data (latest real
    metric date at 18:00Z) so replay stays deterministic, but we also honour
    an explicit scenario override when the scenario engine sets one.
    """
    override = db.query_one(
        "SELECT details_json FROM system_events WHERE event='action_time_override'"
        " ORDER BY id DESC LIMIT 1")
    if override and override["details_json"]:
        import json as _json
        try:
            return _parse_ts(_json.loads(override["details_json"])["action_time"])
        except Exception:
            pass
    row = db.query_one("SELECT MAX(ts) AS m FROM dma_metrics WHERE is_generated=0")
    if row and row["m"]:
        latest = _parse_ts(row["m"])
        # The evening of that day (UTC+6 local morning maps to 18:00Z).
        return latest.replace(hour=18, minute=0, second=0, microsecond=0)
    row = db.query_one("SELECT MAX(ts) AS m FROM citizen_reports")
    if row and row["m"]:
        return _parse_ts(row["m"]).replace(hour=18, minute=0, second=0, microsecond=0)
    return datetime(2025, 12, 1, 18, 0, tzinfo=timezone.utc)


def set_action_time(db: Database, action_time: datetime) -> None:
    """Pin the operational reference time (used by scenario replays)."""
    import json as _json
    db.execute(
        "INSERT INTO system_events(ts,level,component,event,details_json) VALUES (?,?,?,?,?)",
        (datetime.now(timezone.utc).isoformat(), "INFO", "pipeline", "action_time_override",
         _json.dumps({"action_time": action_time.isoformat().replace("+00:00", "Z")})),
    )
    db.conn.commit()


def _demand_changes(ctxs: dict[str, DetectorContext]) -> dict:
    """Consumption change (%) per DMA vs its own PRE-ONSET baseline.

    The baseline is the 25th percentile of the generated history (the quiet
    regime), matching the temporal role's baseline definition so that the
    two roles agree on what "normal" means.

    We also compute the heat-demand signature used by Scenario D:
      consumption rises AND night flow stays essentially flat AND inflow
      tracks consumption. A leak, by contrast, raises night flow as well.
    """
    out = {}
    for dma_id, ctx in ctxs.items():
        real = [r for r in ctx.real_rows if r.get("metered_consumption_kl") is not None]
        if not real:
            continue
        base_vals = sorted(r["metered_consumption_kl"] for r in ctx.baseline_rows
                           if r.get("metered_consumption_kl") is not None)
        if base_vals:
            base = base_vals[len(base_vals) // 4]  # pre-onset regime
        else:
            fallback = [r["metered_consumption_kl"] for r in real[:-1]]
            if not fallback:
                continue
            base = sorted(fallback)[0]
        if not base:
            continue
        latest = real[-1]["metered_consumption_kl"]

        # Night-flow flatness: compare the latest night flow with the
        # pre-onset night-flow baseline.
        nf_base_vals = sorted(r["night_flow_kl_h"] for r in ctx.baseline_rows
                              if r.get("night_flow_kl_h") is not None)
        nf_base = nf_base_vals[len(nf_base_vals) // 4] if nf_base_vals else None
        cur_nf = real[-1].get("night_flow_kl_h")
        nf_change_pct = None
        if nf_base and cur_nf is not None:
            nf_change_pct = (cur_nf - nf_base) / nf_base * 100.0

        # Night flow change across the LAST TWO real observations. A heat
        # demand surge raises consumption but leaves the overnight minimum
        # essentially unchanged between consecutive days, even when a leak
        # has already lifted the overall level.
        nf_step_pct = None
        if len(real) >= 2:
            prev_nf = real[-2].get("night_flow_kl_h")
            if prev_nf and cur_nf:
                nf_step_pct = (cur_nf - prev_nf) / prev_nf * 100.0

        # Consumption trend across the real series (last vs first real row).
        first_cons = real[0]["metered_consumption_kl"]
        consumption_trend_pct = ((latest - first_cons) / first_cons * 100.0) if first_cons else 0.0

        out[dma_id] = {
            "consumption": latest,
            "inflow": real[-1].get("inflow_kl"),
            "consumption_change_pct": ((latest - base) / base * 100.0) if base else 0.0,
            "consumption_trend_pct": consumption_trend_pct,
            "night_flow_change_pct": nf_change_pct,
            "night_flow_step_pct": nf_step_pct,
            "baseline_consumption_kl": base,
        }
    return out


def run_roles(db: Database) -> dict[str, dict[str, RoleResult]]:
    """Run all four roles for every DMA. Returns {dma_id: {role: RoleResult}}."""
    ctxs = build_contexts(db)
    now = _action_time(db)

    dma_rows = {r["dma_id"]: r for r in db.query("SELECT * FROM dma_master")}
    sites = db.query("SELECT * FROM critical_sites")
    work_orders = db.query("SELECT * FROM work_orders")
    pressure_events = db.query("SELECT * FROM pressure_events")
    reports = db.query("SELECT * FROM citizen_reports")
    sensor_status = {r["dma_id"]: r for r in db.query("SELECT * FROM sensor_feed_status")}
    crews = [Crew.from_row(r) for r in db.query("SELECT * FROM crews")]

    gaz = Gazetteer.from_rows(db.query("SELECT * FROM landmark_gazetteer"))
    citizen_role = CitizenRole(gaz)
    temporal_role = TemporalRole()
    hydraulic_role = HydraulicRole()
    impact_role = ImpactRole()

    demand = _demand_changes(ctxs)
    out: dict[str, dict[str, RoleResult]] = {}

    for dma_id in sorted(set(ctxs) | set(dma_rows)):
        ctx = ctxs.get(dma_id) or DetectorContext(dma_id=dma_id)
        dma = dma_rows.get(dma_id, {})

        temporal = temporal_role.analyse(ctx)

        dma_wos = [w for w in work_orders if w.get("dma_id") == dma_id]
        hydraulic = hydraulic_role.analyse(dma_id, HydraulicInputs(
            pressure_events=pressure_events,
            sensor_status=sensor_status,
            work_orders=work_orders,
            demand=demand,
            now=now,
        ))

        citizen = citizen_role.analyse(dma_id, reports)

        required_crew_type = recommended_crew_type_for(dma_wos)
        required_role = None
        for w in dma_wos:
            if (w.get("status") or "").lower() != "closed" and w.get("assignee_role"):
                required_role = w["assignee_role"]
                break
        impact = impact_role.analyse(
            dma_id, dma=dma, sites=sites, work_orders=work_orders, crews=crews,
            action_time=now, existing_assignments={},
            required_crew_type=required_crew_type, required_role=required_role)

        out[dma_id] = {
            ROLE_TEMPORAL: temporal,
            ROLE_HYDRAULIC: hydraulic,
            ROLE_CITIZEN: citizen,
            ROLE_IMPACT: impact,
        }
    return out


def build_assessments(db: Database, run_id: str = "manual",
                      scenario: str | None = None,
                      persist: bool = True) -> list[dict]:
    """Run roles + fusion + ranking and return the ranked queue."""
    roles = run_roles(db)
    engine = FusionEngine()
    now = datetime.now(timezone.utc).isoformat()

    assessments = []
    for dma_id, role_map in roles.items():
        fused = engine.fuse(dma_id, role_map, run_id=run_id)
        label = priority_label(fused.priority_score, fused.confidence, fused.review_required)
        assessments.append({
            "dma_id": dma_id,
            "priority": label,
            "priority_score": fused.priority_score,
            "confidence": fused.confidence,
            "review_required": fused.review_required,
            "recommended_action": fused.recommended_action,
            "rationale": fused.rationale,
            "alternatives": fused.alternatives,
            "signal_agreement": fused.agreement,
            "signal_disagreement": fused.disagreement,
            "freshness_status": fused.freshness_status,
            "evidence": fused.evidence,
            "roles": {k: v.as_dict() for k, v in fused.role_results.items()},
        })

    # Rank by priority score, then by confidence, then by dma_id for stability.
    assessments.sort(key=lambda a: (-a["priority_score"], -a["confidence"], a["dma_id"]))
    for i, a in enumerate(assessments, 1):
        a["rank"] = i

    if persist:
        persist_assessments(db, run_id, scenario, assessments, now)
    return assessments


def persist_assessments(db: Database, run_id: str, scenario: str | None,
                        assessments: list[dict], now: str) -> None:
    import json

    with db.transaction() as c:
        for a in assessments:
            c.execute(
                "INSERT INTO dma_assessments(run_id,scenario,dma_id,priority,priority_score,"
                "rank,confidence,review_required,recommended_action,rationale,alternatives_json,"
                "signal_agreement,signal_disagreement,freshness_status,evidence_json,computed_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (run_id, scenario, a["dma_id"], a["priority"], a["priority_score"], a["rank"],
                 a["confidence"], 1 if a["review_required"] else 0, a["recommended_action"],
                 a["rationale"], json.dumps(a["alternatives"]),
                 json.dumps(a["signal_agreement"]), json.dumps(a["signal_disagreement"]),
                 a["freshness_status"], json.dumps(a["evidence"]), now),
            )
            for role_name, role_data in a["roles"].items():
                c.execute(
                    "INSERT INTO role_evidence(run_id,scenario,dma_id,role,strength,confidence,"
                    "verdict,review_required,evidence_json,computed_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (run_id, scenario, a["dma_id"], role_name, role_data["strength"],
                     role_data["confidence"], role_data["verdict"],
                     1 if role_data["review_required"] else 0,
                     json.dumps(role_data["evidence"], default=str), now),
                )


def rank_explanation(assessments: list[dict], top_n: int = 2) -> str:
    """Explain why rank #1 is ahead of rank #2 (operator-facing)."""
    if len(assessments) < 2:
        return "Only one DMA requires explanation."
    a, b = assessments[0], assessments[1]
    factors = []
    for key, label in (("priority_score", "priority score"),
                       ("confidence", "confidence")):
        diff = a[key] - b[key]
        if abs(diff) > 1e-9:
            # "+.3f" already emits the sign, so a negative gap reads "-0.076"
            # rather than "+-0.076".
            factors.append(f"{label} {diff:+.3f}")
    a_roles = a["roles"]
    b_roles = b["roles"]
    for role in ALL_ROLES:
        ar = a_roles.get(role, {})
        br = b_roles.get(role, {})
        if ar.get("strength", 0) != br.get("strength", 0):
            factors.append(
                f"{role} strength {ar.get('strength', 0):.2f} vs {br.get('strength', 0):.2f}")
    return (f"#{a['dma_id']} leads #{b['dma_id']} on " + ", ".join(factors) + ".")
