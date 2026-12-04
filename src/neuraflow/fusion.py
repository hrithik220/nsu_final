"""Fusion policy layer — combines the four intelligence roles into one
prioritised, explainable outcome.

This is a *policy* layer, not an opaque weighted score. It:
  1. computes an evidence strength from the four role outputs,
  2. detects AGREEMENT and CONFLICT between independent roles,
  3. applies explicit, named conflict rules (see CONFLICT_RULES),
  4. computes a confidence that is an honest EVIDENCE-STRENGTH indicator
     (not a calibrated probability) and that is reduced when any feed is
     stale, offline, missing or contradictory,
  5. emits `review_required` whenever a human should look before action,
  6. records the rationale and the alternatives that were considered.

NEVER uses `ground_truth_tag` / `validation_truth`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Sequence

from .config import (
    ALL_ROLES, FUSION_WEIGHTS, ROLE_CITIZEN, ROLE_HYDRAULIC, ROLE_IMPACT,
    ROLE_TEMPORAL,
)
from .intelligence.temporal import RoleResult

# ---------------------------------------------------------------------------
# Named conflict rules - each is inspectable and testable.
# ---------------------------------------------------------------------------
CONFLICT_RULES = {
    "R1_AGREEMENT": (
        "Two or more independent roles (temporal, hydraulic) both indicate an "
        "abnormality -> corroboration raises evidence strength and confidence."
    ),
    "R2_REPORT_ONLY": (
        "Citizen report clusters increased while hydraulic/temporal evidence "
        "stayed flat -> report-driven suspicion. Do NOT claim a leak. "
        "Prioritise VERIFICATION, lower hydraulic confidence."
    ),
    "R3_FEED_DEGRADED": (
        "A pressure or metric feed is stale/offline -> the affected DMA's "
        "confidence is reduced and review is required. Never emit high "
        "certainty from stale data."
    ),
    "R4_BILLING_ARTIFACT": (
        "Consumption jump with flat inflow and negative apparent loss -> "
        "billing artifact. Suppress the leak claim and reduce confidence."
    ),
    "R5_MULTI_CAUSE": (
        "A real anomaly co-occurs with a demand surge (heat) -> multi-cause "
        "narrative: cite both causes rather than one."
    ),
}

# Roles that constitute independent physical evidence (as opposed to
# human-reported evidence).
PHYSICAL_ROLES = (ROLE_TEMPORAL, ROLE_HYDRAULIC)
HUMAN_ROLES = (ROLE_CITIZEN,)


@dataclass
class FusedAssessment:
    dma_id: str
    priority_score: float
    confidence: float
    review_required: bool
    recommended_action: str
    rationale: str
    alternatives: list[str]
    agreement: list[str]
    disagreement: list[str]
    freshness_status: str
    evidence: dict = field(default_factory=dict)
    role_results: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "dma_id": self.dma_id,
            "priority_score": round(self.priority_score, 4),
            "confidence": round(self.confidence, 4),
            "review_required": self.review_required,
            "recommended_action": self.recommended_action,
            "rationale": self.rationale,
            "alternatives": self.alternatives,
            "signal_agreement": self.agreement,
            "signal_disagreement": self.disagreement,
            "freshness_status": self.freshness_status,
            "evidence": self.evidence,
            "role_results": {k: v.as_dict() for k, v in self.role_results.items()},
        }


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


class FusionEngine:
    """Applies the documented fusion policy."""

    def __init__(self, weights=FUSION_WEIGHTS):
        self.w = weights

    # -- helpers -------------------------------------------------------------
    def _freshness_status(self, roles: dict[str, RoleResult]) -> str:
        hyd = roles.get(ROLE_HYDRAULIC)
        if hyd is None:
            return "unknown"
        st = hyd.evidence.get("feed_status", "unknown")
        if st in ("stale", "offline"):
            return st
        tem = roles.get(ROLE_TEMPORAL)
        if tem and tem.evidence.get("billing_artifact_detected"):
            return "live"
        return st if st != "unknown" else "live"

    def _freshness_factor(self, roles: dict[str, RoleResult]) -> float:
        hyd = roles.get(ROLE_HYDRAULIC)
        if hyd is None:
            return self.w.freshness_unknown
        st = hyd.evidence.get("feed_status", "unknown")
        return {
            "live": self.w.freshness_live,
            "stale": self.w.freshness_stale,
            "offline": self.w.freshness_offline,
        }.get(st, self.w.freshness_unknown)

    # -- main ----------------------------------------------------------------
    def fuse(self, dma_id: str, roles: dict[str, RoleResult],
             run_id: str | None = None) -> FusedAssessment:
        w = self.w
        temporal = roles.get(ROLE_TEMPORAL)
        hydraulic = roles.get(ROLE_HYDRAULIC)
        citizen = roles.get(ROLE_CITIZEN)
        impact = roles.get(ROLE_IMPACT)

        agreement: list[str] = []
        disagreement: list[str] = []
        applied_rules: list[str] = []
        alternatives: list[str] = []
        review_required = False

        # --- 1. evidence strength from role outputs -------------------------
        role_strength = {
            ROLE_TEMPORAL: temporal.strength if temporal else 0.0,
            ROLE_HYDRAULIC: hydraulic.strength if hydraulic else 0.0,
            ROLE_CITIZEN: citizen.strength if citizen else 0.0,
            ROLE_IMPACT: impact.strength if impact else 0.0,
        }
        role_conf = {
            ROLE_TEMPORAL: temporal.confidence if temporal else 0.0,
            ROLE_HYDRAULIC: hydraulic.confidence if hydraulic else 0.0,
            ROLE_CITIZEN: citizen.confidence if citizen else 0.0,
            ROLE_IMPACT: impact.confidence if impact else 0.0,
        }
        evidence_strength = (
            w.temporal_weight * role_strength[ROLE_TEMPORAL]
            + w.hydraulic_weight * role_strength[ROLE_HYDRAULIC]
            + w.citizen_weight * role_strength[ROLE_CITIZEN]
            + w.impact_weight * role_strength[ROLE_IMPACT]
        )
        evidence_strength = _clamp(evidence_strength)

        # --- 2. agreement / conflict detection ------------------------------
        physical_signals = [role_strength[r] for r in PHYSICAL_ROLES
                            if r in role_strength and r in roles]
        physical_hot = sum(1 for s in physical_signals if s >= 0.25)
        human_hot = role_strength[ROLE_CITIZEN] >= 0.25
        # "Physical evidence flat" means neither the temporal/NRW detector nor
        # the hydraulic detector found an abnormality. A single low-strength
        # or aged pressure event does not make the physical case.
        physical_flat = physical_hot == 0
        physical_strong = physical_hot >= 2
        physical_weak = physical_hot == 1

        # Hydraulic evidence can only CORROBORATE when the pressure feed was
        # actually assessed. A stale/offline feed, or a verdict that says the
        # hydraulic state is unknown / cannot be assessed, is an ABSENCE of
        # evidence - it must never be read as independent corroboration.
        hydraulic_assessed = True
        if hydraulic is not None:
            if hydraulic.evidence.get("feed_status") in ("stale", "offline"):
                hydraulic_assessed = False
            elif "unknown" in hydraulic.verdict.lower():
                hydraulic_assessed = False
        # A hot count of 2 that relies on unassessable hydraulic evidence is
        # really a count of 1: only the temporal signal is actually live.
        corroborating_signals = physical_hot
        if not hydraulic_assessed and role_strength[ROLE_HYDRAULIC] >= 0.25:
            corroborating_signals -= 1

        if corroborating_signals >= 2:
            agreement.append(
                "Temporal and hydraulic signals independently indicate an abnormality")
            applied_rules.append("R1_AGREEMENT")
            evidence_strength = _clamp(evidence_strength + w.agreement_bonus)
        elif human_hot and physical_flat:
            # Scenario B shape: reports up, physical signals flat.
            disagreement.append(
                "Citizen reports indicate a problem while temporal and hydraulic "
                "evidence remain within baseline - signals disagree")
            applied_rules.append("R2_REPORT_ONLY")
            evidence_strength = _clamp(evidence_strength - w.conflict_report_only_penalty)
            alternatives.append("Schedule acoustic survey to verify reported low pressure")
        elif human_hot and physical_weak:
            agreement.append(
                "Citizen reports corroborate the physical anomaly signal")
        elif not human_hot and physical_weak:
            disagreement.append(
                "Physical anomaly present with no citizen reports - silent leak "
                "or sensor-side pattern")
        elif not human_hot and physical_strong:
            if corroborating_signals >= 2:
                agreement.append(
                    "Temporal and hydraulic signals independently indicate an abnormality")
            else:
                # The second physical signal is unassessable (stale/offline
                # feed): it cannot be claimed as independent corroboration.
                disagreement.append(
                    "Only one physical signal is corroborated - the other physical "
                    "feed is degraded and cannot be assessed")

        # --- 3. billing artifact --------------------------------------------
        artifact = bool(temporal and temporal.evidence.get("billing_artifact_detected"))
        if artifact:
            applied_rules.append("R4_BILLING_ARTIFACT")
            disagreement.append(
                "Billing artifact detected: metered consumption rose while inflow "
                "stayed flat and apparent loss went negative - this is a billing "
                "data pattern, not physical loss")
            evidence_strength = _clamp(evidence_strength * self.w.artifact_confidence_factor)
            alternatives.append("Reconcile the billing batch before any field dispatch")

        # --- 4. degraded feeds ----------------------------------------------
        freshness = self._freshness_status(roles)
        feed_degraded = freshness in ("stale", "offline")
        if feed_degraded:
            applied_rules.append("R3_FEED_DEGRADED")
            disagreement.append(
                f"Pressure feed is '{freshness}' - hydraulic state for this DMA is "
                f"unknown, not confirmed clear")
            review_required = True

        # --- 5. demand surge / multi-cause -----------------------------------
        demand_surge = False
        if hydraulic:
            demand_surge = bool(hydraulic.evidence.get("demand_surge"))
        if temporal and temporal.evidence.get("billing_artifact_detected"):
            demand_surge = False
        if demand_surge and role_strength[ROLE_TEMPORAL] >= 0.25:
            applied_rules.append("R5_MULTI_CAUSE")
            agreement.append(
                "A demand surge (heat) and a physical anomaly co-occur - "
                "multi-cause pattern")
            alternatives.append(
                "Treat as multi-cause: verify physical loss AND review heat demand")

        # --- 6. confidence ----------------------------------------------------
        # confidence = evidence_strength * role_coverage * freshness * agreement
        # It is an evidence-strength indicator, explicitly not a probability.
        active_roles = sum(1 for r in ALL_ROLES if r in roles)
        role_coverage = active_roles / len(ALL_ROLES)
        coverage_term = (self.w.base_confidence_floor
                         + self.w.role_coverage_weight * role_coverage)
        freshness_term = self._freshness_factor(roles)
        agreement_term = (1.0 + self.w.agreement_confidence_weight
                          * min(1, len(agreement) / 2.0))
        confidence = _clamp(evidence_strength * coverage_term * freshness_term
                            * agreement_term)
        if feed_degraded:
            confidence = _clamp(confidence * 0.8)
            review_required = True
        if artifact:
            confidence = _clamp(confidence * 0.9)
            review_required = True
        if citizen and citizen.review_required:
            review_required = True
        if impact and impact.review_required:
            review_required = True
        if confidence < self.w.review_confidence_threshold:
            review_required = True

        # --- 7. priority score (interpretable operational factors) -----------
        freshness_score = freshness_term
        population = 0
        wo_age_days = None
        sla_component = 0.0
        if impact:
            population = impact.evidence.get("population_est") or 0
            wo_age_days = impact.evidence.get("oldest_open_wo_age_days")
            sla_component = impact.evidence.get("components", {}).get("sla_urgency") or 0.0
        population_component = min(1.0, population / 60000.0) if population else 0.0
        wo_age_component = min(1.0, (wo_age_days or 0.0) / 14.0)
        priority_score = _clamp(
            w.severity_weight * evidence_strength
            + w.evidence_agreement_weight * min(1.0, len(agreement) / 2.0)
            + w.critical_site_weight * role_strength[ROLE_IMPACT]
            + w.population_weight * population_component
            + w.open_wo_age_weight * wo_age_component
            + w.sla_urgency_weight * sla_component
            + w.data_freshness_weight * freshness_score
        )

        # --- 8. recommended action -------------------------------------------
        recommended_action, action_alts = self._recommend(
            dma_id, roles, artifact, feed_degraded, demand_surge, physical_hot, human_hot,
            corroborating_signals)
        alternatives.extend(action_alts)
        # Deduplicate alternatives while preserving order.
        seen = set()
        alternatives = [a for a in alternatives
                        if a and not (a in seen or seen.add(a))]

        # --- 9. rationale ------------------------------------------------------
        rationale = self._rationale(dma_id, roles, agreement, disagreement,
                                     applied_rules, evidence_strength, confidence)

        return FusedAssessment(
            dma_id=dma_id,
            priority_score=priority_score,
            confidence=confidence,
            review_required=review_required,
            recommended_action=recommended_action,
            rationale=rationale,
            alternatives=alternatives,
            agreement=agreement,
            disagreement=disagreement,
            freshness_status=freshness,
            evidence={
                "evidence_strength": round(evidence_strength, 4),
                "role_strength": {k: round(v, 4) for k, v in role_strength.items()},
                "role_confidence": {k: round(v, 4) for k, v in role_conf.items()},
                "role_coverage": round(role_coverage, 4),
                "freshness_factor": round(freshness_term, 4),
                "agreement_term": round(agreement_term, 4),
                "applied_rules": applied_rules,
                "rule_descriptions": {r: CONFLICT_RULES[r] for r in applied_rules},
                "confidence_formula": (
                    "confidence = evidence_strength * (floor + coverage_weight*role_coverage)"
                    " * freshness_factor * agreement_term; evidence-strength indicator, "
                    "not a calibrated probability"),
                "billing_artifact_detected": artifact,
                "demand_surge_detected": demand_surge,
                "feed_degraded": feed_degraded,
                "conflict": bool(disagreement),
            },
            role_results=roles,
        )

    # -- action selection ----------------------------------------------------
    def _recommend(self, dma_id: str, roles: dict[str, RoleResult], artifact: bool,
                   feed_degraded: bool, demand_surge: bool,
                   physical_hot: int, human_hot: bool,
                   corroborating_signals: int = 0) -> tuple[str, list[str]]:
        """Pick a safe next step. NEVER an autonomous physical action."""
        alternatives: list[str] = []
        if artifact:
            return ("Reconcile the billing batch for this DMA and re-run the analysis "
                    "(data verification before any field activity)", alternatives)

        if feed_degraded:
            alternatives.append("Restore the pressure feed and re-assess")
            alternatives.append("Manual pressure survey by a day crew when available")

        # Verification-first: reports are up, physical evidence is flat.
        # This is the Scenario B behaviour and must NOT read as a confirmed leak.
        if human_hot and physical_hot == 0:
            alternatives.append("Defer field dispatch until hydraulic evidence moves")
            alternatives.append("Community call-centre follow-up for report details")
            alternatives.append("Check whether the reports are a single viral post "
                                "rather than independent complaints")
            return ("Verify first - citizen reports indicate a problem but meter and "
                    "hydraulic evidence remain within baseline; not a confirmed leak",
                    alternatives)

        if physical_hot >= 2:
            alternatives.append("Night acoustic survey to localise the loss")
            alternatives.append("Section off the suspect DMA for a controlled test")
            if corroborating_signals >= 2:
                return ("Night acoustic survey - physical signals agree; verify before "
                        "any excavation", alternatives)
            # Only one physical signal is actually corroborated: the other is
            # unassessable (stale/offline feed), so do not claim agreement.
            return ("Night acoustic survey - one physical signal only; the other "
                    "physical feed is degraded, verify before any excavation",
                    alternatives)

        if physical_hot == 1 and human_hot:
            alternatives.append("Targeted acoustic survey of the reported cluster area")
            return ("Targeted acoustic survey - one physical signal plus citizen "
                    "reports; verify before excavation", alternatives)

        if demand_surge and physical_hot >= 1:
            return ("Split-cause verification: separate heat-demand consumption from "
                    "physical loss", alternatives)

        if feed_degraded:
            return ("Hold - feed degraded, await restored telemetry before ranking "
                    "this DMA", alternatives)

        return ("Monitor - no pattern above baseline", alternatives)

    def _rationale(self, dma_id: str, roles: dict[str, RoleResult],
                   agreement: list[str], disagreement: list[str],
                   applied_rules: list[str], strength: float, confidence: float) -> str:
        parts: list[str] = []
        tem = roles.get(ROLE_TEMPORAL)
        hyd = roles.get(ROLE_HYDRAULIC)
        cit = roles.get(ROLE_CITIZEN)
        imp = roles.get(ROLE_IMPACT)

        if tem:
            parts.append(f"Temporal: {tem.verdict}")
        if hyd:
            parts.append(f"Hydraulic: {hyd.verdict}")
        if cit:
            ev = cit.evidence
            parts.append(
                f"Citizen: {ev.get('reports_received', 0)} reports -> "
                f"{ev.get('independent_clusters', 0)} independent cluster(s) "
                f"({ev.get('duplicate_reports_suppressed', 0)} duplicates suppressed)")
        if imp:
            parts.append(
                f"Impact: {imp.evidence.get('critical_site_count', 0)} critical site(s), "
                f"population {imp.evidence.get('population_est', 0):,}")
        if applied_rules:
            parts.append("Rules applied: " + ", ".join(applied_rules))
        if agreement:
            parts.append("Agreement: " + "; ".join(agreement))
        if disagreement:
            parts.append("Disagreement: " + "; ".join(disagreement))
        parts.append(f"evidence strength {strength:.2f}, confidence {confidence:.2f}")
        return " | ".join(parts)


def priority_label(score: float, confidence: float, review_required: bool,
                   weights=FUSION_WEIGHTS) -> str:
    """Map a score to a priority band (documented thresholds)."""
    if review_required or confidence < weights.review_confidence_threshold:
        # Review-required items are still ranked, but the band reflects that
        # a human must confirm before dispatch.
        if score >= weights.high_priority_score:
            return "high_review"
        if score >= weights.medium_priority_score:
            return "medium_review"
        return "low_review"
    if score >= weights.high_priority_score:
        return "high"
    if score >= weights.medium_priority_score:
        return "medium"
    return "low"
