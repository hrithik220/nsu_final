"""ROLE 1 — Temporal / NRW anomaly detection.

Techniques (all CPU-friendly, all interpretable):
  * Per-DMA baseline of night flow and apparent loss, estimated from the
    *labelled synthetic history* plus the DMA's own real (pre-onset) rows.
  * CUSUM (Tabular CUSUM) change detector on night flow, in baseline-sigma
    units. Detects sustained shifts, not single spikes.
  * Night-flow uplift percentage versus baseline (NRW physical-loss proxy).
  * Apparent-loss widening versus baseline.
  * Billing-artifact classifier: a row where metered consumption jumps while
    inflow stays flat, driving apparent loss negative, is an ARTIFACT and
    must never be reported as a physical leak.

SAFEGUARD: generated rows may establish the baseline but can never themselves
be the anomaly. Only `is_generated = 0` rows contribute to anomaly strength.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Sequence

from ..config import (
    APPARENT_LOSS_UPLIFT_PCT, CUSUM_DRIFT_K, CUSUM_MIN_HISTORY, CUSUM_THRESHOLD_K,
    NIGHT_FLOW_UPLIFT_PCT, ROLE_TEMPORAL,
)

# A consumption rise of this factor or more with flat inflow is an artifact.
ARTIFACT_CONSUMPTION_JUMP = 1.15
ARTIFACT_INFLOW_TOLERANCE = 0.02  # |inflow change| <= 2% of baseline


@dataclass
class DetectorContext:
    """Rows for one DMA, split into REAL (production evidence) and BASELINE.

    `real_rows` are the only rows that can drive anomaly strength.
    `baseline_rows` (generated, labelled) only calibrate the baseline.
    """

    dma_id: str
    real_rows: list[dict] = field(default_factory=list)
    baseline_rows: list[dict] = field(default_factory=list)

    @property
    def all_rows(self) -> list[dict]:
        return self.real_rows + self.baseline_rows

    @property
    def n_real(self) -> int:
        return len(self.real_rows)

    @property
    def n_baseline(self) -> int:
        return len(self.baseline_rows)


@dataclass
class RoleResult:
    """Uniform evidence record returned by every intelligence role."""

    role: str
    dma_id: str
    strength: float          # 0..1 evidence strength
    confidence: float        # 0..1 evidence quality
    verdict: str             # short human-readable verdict
    review_required: bool
    evidence: dict

    def as_dict(self) -> dict:
        return {
            "role": self.role,
            "dma_id": self.dma_id,
            "strength": round(self.strength, 4),
            "confidence": round(self.confidence, 4),
            "verdict": self.verdict,
            "review_required": self.review_required,
            "evidence": self.evidence,
        }


def _parse_ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _mean(xs: Sequence[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def _stdev(xs: Sequence[float]) -> float:
    if len(xs) < 2:
        return 0.0
    m = _mean(xs)
    var = sum((x - m) ** 2 for x in xs) / (len(xs) - 1)
    return math.sqrt(var)


def _median(xs: Sequence[float]) -> float:
    v = sorted(xs)
    if not v:
        return 0.0
    n = len(v)
    return v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2.0


def _quantile(xs: Sequence[float], q: float) -> float:
    """Linear-interpolation quantile (q in 0..1) of a numeric sequence."""
    v = sorted(x for x in xs if x is not None)
    if not v:
        return 0.0
    if len(v) == 1:
        return float(v[0])
    pos = q * (len(v) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(v) - 1)
    frac = pos - lo
    return float(v[lo] * (1 - frac) + v[hi] * frac)


def detect_billing_artifact(row: dict, baseline_cons: float | None,
                            baseline_inflow: float | None) -> tuple[bool, dict]:
    """Classify a single metric row as a billing artifact.

    Signature (from the Data Pack README and problem statement §12):
      metered consumption rises sharply, inflow does NOT move, and the
      apparent loss (inflow - consumption) goes negative.
    """
    flags = (row.get("data_quality_flags") or "")
    flag_list = [f for f in str(flags).split("|") if f]
    cons = row.get("metered_consumption_kl")
    inflow = row.get("inflow_kl")
    nf = row.get("night_flow_kl_h")

    apparent_loss = None if (cons is None or inflow is None) else inflow - cons
    detail = {
        "metered_consumption_kl": cons,
        "inflow_kl": inflow,
        "night_flow_kl_h": nf,
        "apparent_loss_kl": apparent_loss,
        "baseline_metered_consumption_kl": baseline_cons,
        "baseline_inflow_kl": baseline_inflow,
        "flags": flag_list,
    }

    if "billing_batch" in flag_list:
        detail["artifact_reason"] = "explicit_billing_batch_flag"
        return True, detail

    if apparent_loss is None or baseline_cons in (None, 0) or baseline_inflow in (None, 0):
        return False, detail

    cons_jump = cons / baseline_cons
    inflow_flat = abs(inflow - baseline_inflow) / baseline_inflow <= ARTIFACT_INFLOW_TOLERANCE
    detail["consumption_jump_factor"] = round(cons_jump, 4)
    detail["inflow_change_pct"] = round((inflow - baseline_inflow) / baseline_inflow * 100, 4)

    if cons_jump >= ARTIFACT_CONSUMPTION_JUMP and inflow_flat and apparent_loss < 0:
        detail["artifact_reason"] = (
            "consumption_jumped_while_inflow_flat_and_apparent_loss_negative"
        )
        return True, detail
    return False, detail


class TemporalRole:
    """ROLE 1 implementation."""

    role = ROLE_TEMPORAL

    def analyse(self, ctx: DetectorContext) -> RoleResult:
        real = [r for r in ctx.real_rows if r.get("metered_consumption_kl") is not None]
        real.sort(key=lambda r: r["ts"])
        if not real:
            return RoleResult(self.role, ctx.dma_id, 0.0, 0.0,
                              "no real observations", True,
                              {"reason": "no_real_observations"})

        # ---- baseline estimation -------------------------------------------
        # The baseline must represent the DMA's PRE-ONSET regime, otherwise a
        # rising leak lifts the baseline and hides the signal it should reveal.
        # We therefore use a robust LOW quantile (the quiet regime) of the
        # labelled generated history, which is the standard way to estimate a
        # "normal night flow" in NRW analysis, and add real rows that are
        # clearly in the pre-onset regime.
        clean_real = [r for r in real
                      if "billing_batch" not in (r.get("data_quality_flags") or "")]
        gen_nf = [r["night_flow_kl_h"] for r in ctx.baseline_rows
                  if r.get("night_flow_kl_h") is not None]
        if gen_nf:
            # 25th percentile approximates the pre-onset (quiet) regime even
            # when the generated series carries a leak-onset ramp.
            mu_nf = _quantile(gen_nf, 0.25)
            sd_nf = _stdev(gen_nf) or (abs(mu_nf) * 0.05) or 1.0
        else:
            baseline_nf = [r["night_flow_kl_h"] for r in clean_real[:-1]
                            if r.get("night_flow_kl_h") is not None]
            if not baseline_nf:
                baseline_nf = [r["night_flow_kl_h"] for r in real
                               if r.get("night_flow_kl_h") is not None]
            mu_nf = _median(baseline_nf)
            sd_nf = _stdev(baseline_nf) or (abs(mu_nf) * 0.05) or 1.0
        baseline_nf = gen_nf or [r["night_flow_kl_h"] for r in clean_real
                                 if r.get("night_flow_kl_h") is not None]

        gen_cons = [r["metered_consumption_kl"] for r in ctx.baseline_rows
                    if r.get("metered_consumption_kl") is not None]
        gen_inflow = [r["inflow_kl"] for r in ctx.baseline_rows
                      if r.get("inflow_kl") is not None]
        # Consumption baseline is a median (demand level, not a loss proxy).
        baseline_cons = _median(gen_cons) if gen_cons else 0.0
        baseline_inflow = _median(gen_inflow) if gen_inflow else 0.0
        if not baseline_cons:
            baseline_cons = _median([r["metered_consumption_kl"] for r in clean_real]) or 1.0
        if not baseline_inflow:
            baseline_inflow = _median([r["inflow_kl"] for r in clean_real]) or baseline_cons
        # Apparent-loss baseline must reflect the PRE-ONSET regime: use the
        # low quantile of the generated apparent-loss series.
        gen_loss = [r["inflow_kl"] - r["metered_consumption_kl"] for r in ctx.baseline_rows
                    if r.get("inflow_kl") is not None
                    and r.get("metered_consumption_kl") is not None]
        if gen_loss:
            baseline_loss = _quantile(gen_loss, 0.25)
        else:
            real_loss = [r["inflow_kl"] - r["metered_consumption_kl"] for r in clean_real[:-1]
                         if r.get("inflow_kl") is not None
                         and r.get("metered_consumption_kl") is not None]
            baseline_loss = _quantile(real_loss, 0.25) if real_loss else 0.0
        # Keep the implied baseline inflow consistent with the loss baseline.
        baseline_inflow = baseline_cons + baseline_loss

        # ---- per-row artifact classification (real rows only) --------------
        # Only the CURRENT (most recent) observation determines whether an
        # artifact is affecting the DMA right now. A historical artifact row
        # (e.g. the 2025-11-30 billing batch) must not keep flagging the DMA
        # once later clean observations have arrived.
        artifact_rows, clean_series = [], []
        for r in real:
            is_art, detail = detect_billing_artifact(r, baseline_cons, baseline_inflow)
            detail["ts"] = r["ts"]
            if is_art:
                artifact_rows.append(detail)
            else:
                clean_series.append(r)

        # The artifact applies only if it is the latest real observation.
        latest_real = real[-1]
        current_artifact = bool(
            artifact_rows
            and artifact_rows[-1]["ts"] == latest_real["ts"]
        )
        if not current_artifact:
            artifact_rows = []

        # ---- CUSUM on night flow (clean real series only) -------------------
        cusum_pos = 0.0
        cusum_neg = 0.0
        cusum_alarm = False
        cusum_series = []
        if len(clean_series) >= CUSUM_MIN_HISTORY:
            for r in clean_series:
                x = r.get("night_flow_kl_h")
                if x is None:
                    continue
                z = (x - mu_nf) / sd_nf
                cusum_pos = max(0.0, cusum_pos + z - CUSUM_DRIFT_K)
                cusum_neg = max(0.0, cusum_neg - z - CUSUM_DRIFT_K)
                cusum_series.append({"ts": r["ts"], "night_flow_kl_h": x, "z": round(z, 4),
                                     "cusum_pos": round(cusum_pos, 4)})
                if cusum_pos > CUSUM_THRESHOLD_K:
                    cusum_alarm = True
        else:
            cusum_series = [
                {"ts": r["ts"], "night_flow_kl_h": r.get("night_flow_kl_h"),
                 "z": None, "cusum_pos": None}
                for r in clean_series
            ]

        # ---- current state (latest clean real row) -------------------------
        latest = clean_series[-1] if clean_series else real[-1]
        cur_nf = latest.get("night_flow_kl_h")
        nf_uplift_pct = ((cur_nf - mu_nf) / mu_nf * 100.0) if (cur_nf is not None and mu_nf) else 0.0

        cur_cons = latest.get("metered_consumption_kl")
        cur_inflow = latest.get("inflow_kl")
        cur_loss = (cur_inflow - cur_cons) if (cur_inflow is not None and cur_cons is not None) else None
        base_loss = baseline_inflow - baseline_cons
        loss_uplift_pct = ((cur_loss - base_loss) / abs(base_loss) * 100.0) \
            if (cur_loss is not None and base_loss) else 0.0

        # ---- strength ------------------------------------------------------
        # Components are individually inspectable and each is bounded 0..1.
        nf_component = min(1.0, max(0.0, nf_uplift_pct / (NIGHT_FLOW_UPLIFT_PCT * 2.0)))
        loss_component = min(1.0, max(0.0, loss_uplift_pct / (APPARENT_LOSS_UPLIFT_PCT * 2.0)))
        cusum_component = min(1.0, cusum_pos / (CUSUM_THRESHOLD_K * 3.0)) if cusum_alarm else 0.0

        # The artifact rows are *excluded* from the leak signal entirely.
        artifact_present = bool(artifact_rows)
        artifact_component = 0.0
        if artifact_present:
            # A detected artifact is evidence of an artifact, not of a leak.
            # It reduces the strength attributed to physical loss.
            artifact_component = 1.0

        strength = max(nf_component, loss_component, cusum_component)
        # Billing artifact suppresses the leak claim.
        if artifact_present:
            strength = strength * 0.25

        # ---- confidence (evidence quality, not probability) -----------------
        n_points = len(clean_series)
        data_conf = min(1.0, n_points / 5.0) if n_points else 0.0
        baseline_conf = min(1.0, len(baseline_nf) / 14.0)
        confidence = 0.6 * data_conf + 0.4 * baseline_conf
        if n_points < 3:
            confidence *= 0.5

        review_required = bool(artifact_present) or n_points < 3 or cusum_alarm

        if artifact_present and strength < 0.25:
            verdict = ("billing artifact detected - consumption jump with flat inflow; "
                       "apparent loss artifact, not a physical leak")
        elif strength >= 0.5:
            verdict = (f"night flow +{nf_uplift_pct:.1f}% and apparent loss "
                       f"+{loss_uplift_pct:.1f}% vs baseline - suspected physical loss")
        elif strength > 0.15:
            verdict = (f"night flow {nf_uplift_pct:+.1f}% vs baseline - "
                       f"unusual pattern, needs verification")
        else:
            verdict = "night flow and apparent loss consistent with baseline"

        evidence = {
            "baseline_night_flow_kl_h": round(mu_nf, 3),
            "baseline_sigma_kl_h": round(sd_nf, 3),
            "current_night_flow_kl_h": cur_nf,
            "night_flow_uplift_pct": round(nf_uplift_pct, 2),
            "baseline_apparent_loss_kl": round(base_loss, 3),
            "current_apparent_loss_kl": round(cur_loss, 3) if cur_loss is not None else None,
            "apparent_loss_uplift_pct": round(loss_uplift_pct, 2),
            "cusum": {
                "threshold_k": CUSUM_THRESHOLD_K,
                "drift_k": CUSUM_DRIFT_K,
                "alarm": cusum_alarm,
                "cusum_positive_max": round(max([s["cusum_pos"] or 0 for s in cusum_series] or [0]), 3),
                "series": cusum_series,
            },
            "billing_artifact_rows": artifact_rows,
            "billing_artifact_detected": artifact_present,
            "components": {
                "night_flow_uplift": round(nf_component, 4),
                "apparent_loss_uplift": round(loss_component, 4),
                "cusum": round(cusum_component, 4),
            },
            "data_points_used": n_points,
            "baseline_points_used": len(baseline_nf),
            "generated_rows_in_baseline": len(ctx.baseline_rows),
            "latest_ts": latest.get("ts"),
            "safeguard": ("baseline may include labelled generated history; "
                          "anomaly strength uses real observations only"),
        }
        return RoleResult(self.role, ctx.dma_id, round(strength, 4), round(confidence, 4),
                          verdict, review_required, evidence)
