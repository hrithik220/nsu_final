"""ROLE 2 — Hydraulic / stress analysis.

Combines:
  * Pressure events (severity, kPa, duration, sensor feed status).
  * Pressure feed freshness (per-DMA sensor status + last_live_at).
  * Pressure-vs-demand: does the pressure signal move together with
    consumption/inflow? (a leak shows up on both; a demand surge shows on
    consumption but not necessarily on pressure).
  * Work-order age and SLA pressure as operational stress signals.
  * Missing / stale measurement detection.

Every stale or offline feed lowers this role's confidence. A DMA with no
usable pressure information must never be presented as hydraulically
"clear" — it is hydraulically UNKNOWN, which is reported as such.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from ..config import ROLE_HYDRAULIC
from .temporal import RoleResult

SEVERITY_WEIGHT = {"low": 0.3, "medium": 0.6, "high": 1.0}
FEED_FACTOR = {"live": 1.0, "stale": 0.45, "offline": 0.20}


def _parse_ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


@dataclass
class HydraulicInputs:
    pressure_events: list[dict]
    sensor_status: dict[str, dict]        # dma_id -> {feed_status, last_live_at, sensor_id}
    work_orders: list[dict]
    demand: dict                          # dma_id -> {consumption, inflow, consumption_change_pct}
    now: datetime


class HydraulicRole:
    """ROLE 2 implementation."""

    role = ROLE_HYDRAULIC

    def analyse(self, dma_id: str, inp: HydraulicInputs) -> RoleResult:
        events = [e for e in inp.pressure_events if e.get("dma_id") == dma_id]
        wos = [w for w in inp.work_orders if w.get("dma_id") == dma_id]
        status = inp.sensor_status.get(dma_id)
        feed_status = (status or {}).get("feed_status", "unknown")
        last_live_at = (status or {}).get("last_live_at")

        # ---- feed freshness ----------------------------------------------
        age_hours = None
        if last_live_at:
            age_hours = (inp.now - _parse_ts(last_live_at)).total_seconds() / 3600.0
        freshness_factor = FEED_FACTOR.get(feed_status, 0.70)
        stale = feed_status in ("stale", "offline")
        missing_measurement = not events and feed_status == "unknown"

        # ---- pressure event evidence --------------------------------------
        pressure_component = 0.0
        event_detail = []
        for e in events:
            sev = (e.get("severity") or "low").lower()
            w = SEVERITY_WEIGHT.get(sev, 0.3)
            # An event on a stale/offline feed cannot be treated as current.
            w *= FEED_FACTOR.get((e.get("feed_status") or feed_status or "live"), 1.0)
            # Recency weighting: an event more than a day old is not current
            # corroboration of a complaint burst happening now. It still
            # contributes, but at a reduced weight, and the reduction is
            # recorded in the evidence so the operator can see it.
            age_days = None
            try:
                started = _parse_ts(e["ts_start"])
                age_days = (inp.now - started).total_seconds() / 86400.0
                if age_days > 1.0:
                    # Linear decay to 10% over the following 24 hours: an
                    # event more than a day old is history, not current
                    # corroboration of a complaint burst happening now.
                    w *= max(0.10, (2.0 - age_days) / 1.0)
                elif age_days < 0:
                    w *= 0.5
            except Exception:
                pass
            pressure_component = max(pressure_component, w)
            event_detail.append({
                "event_id": e.get("event_id"),
                "ts_start": e.get("ts_start"),
                "ts_end": e.get("ts_end"),
                "severity": sev,
                "pressure_kpa": e.get("pressure_kpa"),
                "sensor_id": e.get("sensor_id"),
                "feed_status": e.get("feed_status"),
                "duration_hours": (
                    round((_parse_ts(e["ts_end"]) - _parse_ts(e["ts_start"])).total_seconds() / 3600.0, 2)
                    if e.get("ts_end") else None
                ),
                "age_days": round(age_days, 2) if age_days is not None else None,
                "recency_weighted_strength": round(w, 4),
            })

        # ---- pressure vs demand ------------------------------------------
        # Heat-demand signature: consumption RISES while night flow stays
        # essentially FLAT. A physical leak raises night flow as well, so a
        # flat night flow with rising demand points at demand, not loss.
        demand = inp.demand.get(dma_id, {})
        consumption_change = demand.get("consumption_change_pct") or 0.0
        consumption_trend = demand.get("consumption_trend_pct") or 0.0
        nf_change = demand.get("night_flow_change_pct")
        nf_step = demand.get("night_flow_step_pct")
        demand_up = consumption_trend > 5.0 or consumption_change > 5.0
        # Night flow flat *between consecutive days* is the heat signature.
        # The step measure is used in preference to the cumulative one,
        # because a leak has already lifted the overall night-flow level.
        if nf_step is not None:
            night_flow_flat = abs(nf_step) < 5.0
        else:
            night_flow_flat = nf_change is None or abs(nf_change) < 8.0
        demand_only = demand_up and night_flow_flat and bool(event_detail) is False
        # A demand surge that coexists with a leak is the multi-cause case.
        demand_surge = demand_up and night_flow_flat
        pressure_and_demand = bool(event_detail) and demand_up

        # ---- work-order operational stress ---------------------------------
        open_wos = [w for w in wos if (w.get("status") or "").lower() not in ("closed",)]
        oldest_age_days = None
        sla_min = None
        for w in open_wos:
            opened = _parse_ts(w["opened_at"])
            age = (inp.now - opened).total_seconds() / 86400.0
            oldest_age_days = age if oldest_age_days is None else max(oldest_age_days, age)
            sla = w.get("sla_hours_remaining")
            if sla is not None:
                sla_min = sla if sla_min is None else min(sla_min, sla)
        wo_component = 0.0
        if oldest_age_days is not None:
            wo_component = min(1.0, oldest_age_days / 14.0)
        if sla_min is not None:
            wo_component = max(wo_component, min(1.0, max(0.0, (72 - sla_min) / 72.0)))

        # ---- strength ------------------------------------------------------
        # A stale/offline feed caps the strength: we cannot assert a current
        # hydraulic condition from data we do not have.
        strength = max(pressure_component, wo_component)
        if stale:
            strength *= 0.5
        if missing_measurement:
            strength = 0.0

        # ---- confidence ----------------------------------------------------
        # Confidence is evidence strength AND data quality. Missing or stale
        # feeds reduce it; they never increase it.
        coverage = 1.0 if event_detail else (0.35 if not missing_measurement else 0.0)
        quality = freshness_factor
        confidence = 0.5 * coverage + 0.3 * quality + 0.2 * min(1.0, len(open_wos) / 2.0)
        if stale:
            confidence *= 0.5

        review_required = stale or missing_measurement

        if stale:
            verdict = (f"pressure feed {feed_status}"
                       + (f" (last live {age_hours:.1f}h ago)" if age_hours is not None else "")
                       + " - hydraulic state unknown, cannot be assessed")
        elif missing_measurement:
            verdict = "no pressure measurement available - hydraulic state unknown"
        elif pressure_and_demand:
            verdict = ("pressure event coincides with rising demand - "
                       "hydraulic and demand signals agree")
        elif event_detail:
            verdict = (f"{event_detail[-1]['severity']} pressure event "
                       f"({event_detail[-1]['pressure_kpa']} kPa) recorded")
        elif open_wos:
            verdict = "no pressure event, but open hydraulic work orders create stress"
        else:
            verdict = "no abnormal pressure signal on a live feed"

        evidence = {
            "feed_status": feed_status,
            "last_live_at": last_live_at,
            "feed_age_hours": round(age_hours, 2) if age_hours is not None else None,
            "freshness_factor": freshness_factor,
            "pressure_events": event_detail,
            "open_work_orders": [
                {"wo_id": w.get("wo_id"), "type": w.get("type"), "status": w.get("status"),
                 "opened_at": w.get("opened_at"), "sla_hours_remaining": w.get("sla_hours_remaining"),
                 "assignee_role": w.get("assignee_role")}
                for w in open_wos
            ],
            "oldest_open_wo_age_days": round(oldest_age_days, 2) if oldest_age_days is not None else None,
            "min_sla_hours_remaining": sla_min,
            "pressure_demand_agreement": pressure_and_demand,
            "demand_only_change": demand_only,
            "demand_surge": demand_surge,
            "consumption_change_pct": round(consumption_change, 2) if consumption_change is not None else None,
            "consumption_trend_pct": round(consumption_trend, 2),
            "night_flow_change_pct": round(nf_change, 2) if nf_change is not None else None,
            "night_flow_step_pct": round(nf_step, 2) if nf_step is not None else None,
            "night_flow_flat": night_flow_flat,
            "components": {
                "pressure": round(pressure_component, 4),
                "work_order_stress": round(wo_component, 4),
            },
            "note": ("stale/offline feeds reduce confidence and cap strength; "
                     "no high certainty is emitted without a live feed"),
        }
        return RoleResult(self.role, dma_id, round(strength, 4), round(confidence, 4),
                          verdict, review_required, evidence)
