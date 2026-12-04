"""ROLE 4 — Impact and crew priority ranking.

Impact dimensions:
  * Critical sites (hospital / clinic / school) in the DMA, with proximity.
  * Population exposed.
  * Pipe network extent (operational cost of a survey).
  * Open work orders and their age / SLA urgency.
  * Existing crew assignments for the DMA.

CREW FEASIBILITY (hard constraint, never advisory):
  A crew may be *proposed* only if ALL hold:
    * status == 'available'
    * the shift window contains the action time
    * the crew type can service the recommended work order type
    * the assignee_role matches the work order's assignee_role (or the work
      order has no owner yet, in which case a role-compatible crew can be
      proposed)
    * the crew has capacity left (max_jobs_per_shift)
  If no crew is feasible the system says so and asks for human review.
  NOTHING is dispatched automatically.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from ..config import ROLE_IMPACT, WO_TYPE_TO_CREW_TYPE
from .temporal import RoleResult

SITE_IMPACT_WEIGHT = {"hospital": 1.0, "clinic": 0.8, "school": 0.6, "other": 0.3}
# Nearest critical site distance (km) -> proximity factor. 0.4 km is a
# short walk in a dense Dhaka ward; 2 km is materially further.
PROXIMITY_FULL_SCALE_KM = 0.4
PROXIMITY_ZERO_SCALE_KM = 2.0


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    from math import asin, cos, radians, sin, sqrt

    r = 6371.0088
    dlat = radians(lat2 - lat1)
    dlon = radians(lon2 - lon1)
    a = sin(dlat / 2) ** 2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(dlon / 2) ** 2
    return 2 * r * asin(sqrt(a))


@dataclass
class Crew:
    crew_id: str
    crew_name: str
    crew_type: str
    assignee_role: str | None
    shift: str
    shift_start: str | None
    shift_end: str | None
    status: str
    base_zone_code: str | None
    max_jobs_per_shift: int | None

    @classmethod
    def from_row(cls, r: dict) -> "Crew":
        return cls(
            crew_id=r.get("crew_id"), crew_name=r.get("crew_name"),
            crew_type=r.get("crew_type"), assignee_role=r.get("assignee_role"),
            shift=r.get("shift"), shift_start=r.get("shift_start"),
            shift_end=r.get("shift_end"), status=r.get("status"),
            base_zone_code=r.get("base_zone_code"),
            max_jobs_per_shift=r.get("max_jobs_per_shift"),
        )


@dataclass
class CrewAssignment:
    crew_id: str
    crew_name: str
    role: str
    reason: str
    feasible: bool
    blockers: list[str]


class ImpactRole:
    """ROLE 4 implementation."""

    role = ROLE_IMPACT

    def feasible_crews(self, crews: list[Crew], action_time: datetime,
                      required_crew_type: str | None = None,
                      required_role: str | None = None,
                      used: dict[str, int] | None = None) -> list[CrewAssignment]:
        used = used or {}
        out: list[CrewAssignment] = []
        for c in crews:
            blockers: list[str] = []
            if (c.status or "").lower() != "available":
                blockers.append(f"crew status is '{c.status}'")
            if c.shift_start and c.shift_end:
                try:
                    s = datetime.fromisoformat(c.shift_start.replace("Z", "+00:00"))
                    e = datetime.fromisoformat(c.shift_end.replace("Z", "+00:00"))
                    if not (s <= action_time <= e):
                        blockers.append(
                            f"outside shift window {c.shift_start}..{c.shift_end}")
                except Exception:
                    blockers.append("unparseable shift window")
            if required_crew_type and c.crew_type != required_crew_type:
                blockers.append(f"crew type '{c.crew_type}' cannot service this action")
            if required_role and c.assignee_role and c.assignee_role != required_role:
                blockers.append(
                    f"role '{c.assignee_role}' does not match required '{required_role}'")
            cap = c.max_jobs_per_shift if c.max_jobs_per_shift is not None else 1
            if used.get(c.crew_id, 0) >= cap:
                blockers.append(
                    f"at capacity ({used.get(c.crew_id, 0)}/{cap} jobs this shift)")
            out.append(CrewAssignment(
                crew_id=c.crew_id, crew_name=c.crew_name, role=c.assignee_role or "",
                reason=("available, on shift, type and role compatible"
                        if not blockers else "; ".join(blockers)),
                feasible=not blockers, blockers=blockers,
            ))
        return out

    def analyse(self, dma_id: str, *, dma: dict, sites: list[dict],
                work_orders: list[dict], crews: list[Crew],
                action_time: datetime, existing_assignments: dict[str, int] | None = None,
                required_crew_type: str | None = None,
                required_role: str | None = None) -> RoleResult:
        dma_sites = [s for s in sites if s.get("dma_id") == dma_id]
        dma_wos = [w for w in work_orders if w.get("dma_id") == dma_id]
        open_wos = [w for w in dma_wos if (w.get("status") or "").lower() != "closed"]

        # ---- critical site impact ----------------------------------------
        site_component = 0.0
        site_detail = []
        centroid_lat = dma.get("centroid_lat")
        centroid_lon = dma.get("centroid_lon")
        for s in dma_sites:
            dist = None
            if None not in (centroid_lat, centroid_lon, s.get("lat"), s.get("lon")):
                dist = haversine_km(centroid_lat, centroid_lon, s["lat"], s["lon"])
            if dist is None:
                prox = 1.0
            elif dist <= PROXIMITY_FULL_SCALE_KM:
                prox = 1.0
            elif dist >= PROXIMITY_ZERO_SCALE_KM:
                prox = 0.0
            else:
                prox = 1.0 - (dist - PROXIMITY_FULL_SCALE_KM) / (
                    PROXIMITY_ZERO_SCALE_KM - PROXIMITY_FULL_SCALE_KM)
            w = SITE_IMPACT_WEIGHT.get((s.get("site_type") or "other").lower(), 0.3)
            contrib = w * (0.6 + 0.4 * prox)
            site_component = max(site_component, contrib)
            site_detail.append({
                "site_id": s.get("site_id"), "name": s.get("name"),
                "site_type": s.get("site_type"), "distance_km": round(dist, 3) if dist else None,
                "proximity_factor": round(prox, 3), "impact_contribution": round(contrib, 4),
            })

        # ---- population ----------------------------------------------------
        population = dma.get("population_est") or 0
        pop_component = min(1.0, population / 60000.0) if population else 0.0

        # ---- work order age / SLA ------------------------------------------
        oldest_age = None
        min_sla = None
        for w in open_wos:
            try:
                opened = datetime.fromisoformat(w["opened_at"].replace("Z", "+00:00"))
                age = (action_time - opened).total_seconds() / 86400.0
                oldest_age = age if oldest_age is None else max(oldest_age, age)
            except Exception:
                pass
            sla = w.get("sla_hours_remaining")
            if sla is not None:
                min_sla = sla if min_sla is None else min(min_sla, sla)
        age_component = min(1.0, (oldest_age or 0) / 14.0)
        sla_component = 0.0
        if min_sla is not None:
            sla_component = min(1.0, max(0.0, (72.0 - min_sla) / 72.0))
        sla_component = max(sla_component, age_component)

        # ---- strength -------------------------------------------------------
        strength = max(site_component, pop_component, sla_component)
        if population == 0 and not dma_sites:
            strength = 0.0

        # ---- crew feasibility ----------------------------------------------
        assignments = self.feasible_crews(
            crews, action_time, required_crew_type=required_crew_type,
            required_role=required_role, used=existing_assignments)
        feasible = [a for a in assignments if a.feasible]
        blocked = [a for a in assignments if not a.feasible]

        # ---- confidence -----------------------------------------------------
        confidence = 0.0
        if dma_sites:
            confidence += 0.35
        if population:
            confidence += 0.25
        if open_wos:
            confidence += 0.20
        if crews:
            confidence += 0.20 if feasible else 0.10
        confidence = min(1.0, confidence)

        review_required = not feasible and bool(open_wos or dma_sites)

        if not dma_sites and not open_wos:
            verdict = "no critical sites and no open work orders in this DMA"
        elif feasible:
            verdict = (f"{len(dma_sites)} critical site(s), population {population:,}; "
                       f"{len(feasible)} crew(s) feasible to deploy")
        else:
            verdict = (f"{len(dma_sites)} critical site(s), population {population:,}; "
                       f"no crew currently feasible - needs human scheduling")

        evidence = {
            "critical_sites": site_detail,
            "critical_site_count": len(dma_sites),
            "population_est": population,
            "pipe_km_est": dma.get("pipe_km_est"),
            "open_work_orders": [
                {"wo_id": w.get("wo_id"), "type": w.get("type"), "status": w.get("status"),
                 "opened_at": w.get("opened_at"), "sla_hours_remaining": w.get("sla_hours_remaining"),
                 "assignee_role": w.get("assignee_role")}
                for w in open_wos
            ],
            "oldest_open_wo_age_days": round(oldest_age, 2) if oldest_age is not None else None,
            "min_sla_hours_remaining": min_sla,
            "crew_feasibility": {
                "required_crew_type": required_crew_type,
                "required_role": required_role,
                "action_time": action_time.isoformat().replace("+00:00", "Z"),
                "feasible": [a.__dict__ for a in feasible],
                "blocked": [a.__dict__ for a in blocked],
                "feasible_count": len(feasible),
                "blocked_count": len(blocked),
            },
            "components": {
                "critical_site": round(site_component, 4),
                "population": round(pop_component, 4),
                "wo_age": round(age_component, 4),
                "sla_urgency": round(sla_component, 4),
            },
            "note": ("crews are proposed for human approval only; "
                     "no automatic dispatch is performed"),
        }
        return RoleResult(self.role, dma_id, round(strength, 4), round(confidence, 4),
                          verdict, review_required, evidence)


def recommended_crew_type_for(wos: list[dict]) -> str | None:
    """Pick the crew type that best services a DMA's open work orders."""
    types = [WO_TYPE_TO_CREW_TYPE.get((w.get("type") or "").lower()) for w in wos
             if (w.get("status") or "").lower() != "closed"]
    types = [t for t in types if t]
    if not types:
        return None
    for preferred in ("acoustic_survey", "pressure_survey", "meter_audit", "excavation_repair"):
        if preferred in types:
            return preferred
    return types[0]
