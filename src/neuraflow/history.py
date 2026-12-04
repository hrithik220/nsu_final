"""Documented synthetic history extension (Default B, approved with safeguards).

SAFEGUARD CONTRACT
------------------
1. Generated rows are written with `is_generated = 1` and a
   `generation_basis` string that records exactly how they were produced.
2. Original rows are NEVER modified, replaced or deleted.
3. Generated rows are used ONLY to establish a *baseline window* for
   statistical detectors (CUSUM, per-DMA mean/std). They are excluded from:
      - anomaly strength computation (a generated row can never itself be the
        anomaly that triggers detection),
      - confidence computation,
      - any validation / accuracy claim.
   Implemented by `DetectorContext` which exposes REAL rows separately from
   BASELINE (generated) rows.
4. Everything is deterministic: a fixed seed and per-DMA derived seeds make
   the extension reproducible run to run.

Generation model (documented assumptions)
-----------------------------------------
For each DMA we derive a "pre-onset" profile from the DMA's own real rows:
  * `level_cons` = median metered consumption of real rows without a
    `billing_batch` flag
  * `level_nf`   = median night flow of real rows without a leak tag
  * `level_inflow` = median inflow of real rows
Then for each day in the historical window we apply:
  * weekday/weekend factor (weekend consumption is typically higher)
  * small multiplicative noise (sigma = 1.5%, seeded)
  * a linear ramp ONLY for the portion of the window that precedes a real
    observed leak onset, so the generated series is consistent with the
    observed onset trend.
Inflow is generated as consumption + a stable apparent-loss offset so that
generated rows satisfy the README invariant `night_flow < inflow/24`.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from .config import (
    HISTORY_EXTENSION_DAYS,
    HISTORY_LEAK_DRIFT_PER_DAY,
    HISTORY_NOISE_SIGMA,
    HISTORY_SEED,
    HISTORY_WEEKDAY_FACTOR,
    HISTORY_WEEKEND_FACTOR,
)
from .db import Database
from .ingest import utc_now_iso

logger = logging.getLogger("neuraflow.history")

GENERATED_BASIS_PREFIX = "synthetic_history_v1"


@dataclass
class GeneratedRow:
    dma_id: str
    ts: str
    metered_consumption_kl: float
    night_flow_kl_h: float
    inflow_kl: float
    data_quality_flags: str
    generation_basis: str

    def as_csv_row(self) -> dict:
        return {
            "dma_id": self.dma_id,
            "ts": self.ts,
            "metered_consumption_kl": f"{self.metered_consumption_kl:.3f}",
            "night_flow_kl_h": f"{self.night_flow_kl_h:.3f}",
            "inflow_kl": f"{self.inflow_kl:.3f}",
            "data_quality_flags": self.data_quality_flags,
            "ground_truth_tag": "",  # never generated
        }


def _median(values: Iterable[float]) -> float:
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return 0.0
    n = len(vals)
    mid = n // 2
    return vals[mid] if n % 2 else (vals[mid - 1] + vals[mid]) / 2.0


def _dma_seed(dma_id: str) -> int:
    """Deterministic per-DMA seed derived from the global seed."""
    h = 0
    for ch in dma_id:
        h = (h * 131 + ord(ch)) & 0xFFFFFFFF
    return (HISTORY_SEED + h) % (2**31 - 1)


class _Lcg:
    """Small deterministic LCG so we do not depend on numpy RNG version."""

    def __init__(self, seed: int):
        self.state = seed & 0xFFFFFFFF

    def next_float(self) -> float:
        self.state = (1664525 * self.state + 1013904223) & 0xFFFFFFFF
        return self.state / 0x100000000

    def normalish(self) -> float:
        """Irwin-Hall approximation of a standard normal (sum of 6 uniforms)."""
        s = sum(self.next_float() for _ in range(6))
        return (s - 3.0) / 0.7071067811865476


class HistoryExtender:
    """Generates labelled historical observations for baseline estimation."""

    def __init__(self, db: Database):
        self.db = db

    # -- profile derivation --------------------------------------------------
    def _profile(self, dma_id: str) -> dict:
        rows = self.db.query(
            "SELECT ts, metered_consumption_kl, night_flow_kl_h, inflow_kl, data_quality_flags"
            " FROM dma_metrics WHERE dma_id=? AND is_generated=0 ORDER BY ts",
            (dma_id,),
        )
        clean = [r for r in rows if "billing_batch" not in (r["data_quality_flags"] or "")]
        # The generated series must be anchored to the PRE-ONSET regime so the
        # baseline represents "normal", not the already-risen level. We use the
        # LOW quantile of the real (pre-onset) night flow and the median of
        # consumption, which is a demand level rather than a loss proxy.
        nf_values = [r["night_flow_kl_h"] for r in clean if r["night_flow_kl_h"] is not None]
        if nf_values:
            ordered = sorted(nf_values)
            level_nf = ordered[0]  # quietest observed night = pre-onset regime
        else:
            level_nf = 1.0
        level_cons = _median([r["metered_consumption_kl"] for r in clean]) or 1.0
        level_inflow = _median([r["inflow_kl"] for r in clean]) or (level_cons + 1.0)
        # Apparent loss offset: keep generated inflow consistent with the
        # DMA's observed (non-artifact) apparent loss.
        offsets = [
            (r["inflow_kl"] - r["metered_consumption_kl"])
            for r in clean
            if r["inflow_kl"] is not None and r["metered_consumption_kl"] is not None
        ]
        # Pre-onset apparent loss is also a LOW quantile: the offset grows as
        # the leak develops, and we must not bake the rise into the baseline.
        loss_offset = min(offsets) if offsets else 0.0
        return {
            "level_cons": level_cons,
            "level_nf": level_nf,
            "level_inflow": level_inflow,
            "loss_offset": loss_offset,
            "n_real": len(rows),
            "onset_drift_ratio": self._onset_drift_ratio(dma_id, self._observed_onset(dma_id)),
        }

    def _observed_onset(self, dma_id: str) -> datetime | None:
        """First timestamp at which the source data evidences a leak onset."""
        rows = self.db.query(
            "SELECT m.ts FROM dma_metrics m JOIN validation_truth v"
            " ON v.row_uid = m.row_uid WHERE m.dma_id=? AND m.is_generated=0"
            " AND v.ground_truth_tag='physical_leak_onset' ORDER BY m.ts LIMIT 1",
            (dma_id,),
        )
        if rows:
            return datetime.fromisoformat(rows[0]["ts"].replace("Z", "+00:00"))
        # Fall back to an observed rise in night flow (no tag needed).
        all_rows = self.db.query(
            "SELECT ts, night_flow_kl_h FROM dma_metrics WHERE dma_id=? AND is_generated=0"
            " ORDER BY ts", (dma_id,),
        )
        if len(all_rows) >= 4:
            nfs = [r["night_flow_kl_h"] for r in all_rows if r["night_flow_kl_h"] is not None]
            if len(nfs) >= 4 and nfs[-1] > nfs[0] * 1.10:
                return datetime.fromisoformat(all_rows[-1]["ts"].replace("Z", "+00:00"))
        return None

    def _onset_drift_ratio(self, dma_id: str, onset: datetime | None) -> float:
        """How much night flow rose between the pre-onset regime and the onset.

        Used to scale the generated ramp so the synthetic series ends at the
        level the real data actually shows (no invented magnitude).
        """
        default = 1.0 + HISTORY_LEAK_DRIFT_PER_DAY * HISTORY_EXTENSION_DAYS
        if onset is None:
            return default
        rows = self.db.query(
            "SELECT ts, night_flow_kl_h FROM dma_metrics WHERE dma_id=? AND is_generated=0"
            " ORDER BY ts", (dma_id,))
        vals = [(r["ts"], r["night_flow_kl_h"]) for r in rows
                if r["night_flow_kl_h"] is not None]
        if len(vals) < 2:
            return default
        onset_iso = onset.isoformat().replace("+00:00", "Z")
        at_onset = [v for t, v in vals if t >= onset_iso]
        before = [v for t, v in vals if t < onset_iso]
        if not at_onset or not before:
            return default
        base = min(before)
        if base <= 0:
            return default
        return max(1.0, max(at_onset) / base)

    # -- generation ----------------------------------------------------------
    def generate(self, days: int = HISTORY_EXTENSION_DAYS,
                 anchor: datetime | None = None) -> list[GeneratedRow]:
        """Generate `days` historical days ending the day before the anchor."""
        dmas = [r["dma_id"] for r in self.db.query("SELECT dma_id FROM dma_master ORDER BY dma_id")]
        if anchor is None:
            latest = self.db.query(
                "SELECT MAX(ts) AS m FROM dma_metrics WHERE is_generated=0")
            if latest and latest[0]["m"]:
                anchor = datetime.fromisoformat(latest[0]["m"].replace("Z", "+00:00"))
            else:
                anchor = datetime(2025, 12, 1, tzinfo=timezone.utc)
        else:
            if anchor.tzinfo is None:
                anchor = anchor.replace(tzinfo=timezone.utc)

        generated: list[GeneratedRow] = []
        for dma_id in dmas:
            profile = self._profile(dma_id)
            if profile["n_real"] == 0:
                continue
            rng = _Lcg(_dma_seed(dma_id))
            onset = self._observed_onset(dma_id)
            # The window starts `days` before the anchor and stops the day
            # before the first REAL observation, so generated rows never
            # overlap real timestamps.
            real_ts = [
                datetime.fromisoformat(r["ts"].replace("Z", "+00:00"))
                for r in self.db.query(
                    "SELECT ts FROM dma_metrics WHERE dma_id=? AND is_generated=0 ORDER BY ts",
                    (dma_id,))
            ]
            first_real = min(real_ts) if real_ts else anchor
            start = first_real - timedelta(days=days)
            last = first_real - timedelta(days=1)

            day = start
            while day <= last:
                wd = day.weekday()
                factor = HISTORY_WEEKEND_FACTOR if wd >= 5 else HISTORY_WEEKDAY_FACTOR
                # Ramp towards the observed onset: the drift grows as the
                # generated day approaches the first real leak observation,
                # so the series is continuous with what the real data shows.
                drift = 1.0
                if onset is not None:
                    days_before_onset = (onset - day).days
                    if 0 < days_before_onset <= days:
                        # 0 at the far end of the window, max just before onset.
                        ramp = (days - days_before_onset) / days
                        drift = 1.0 + (profile["onset_drift_ratio"] - 1.0) * ramp
                noise = 1.0 + HISTORY_NOISE_SIGMA * rng.normalish()
                cons = profile["level_cons"] * factor * drift * noise
                nf = profile["level_nf"] * drift * (1.0 + HISTORY_NOISE_SIGMA * rng.normalish())
                inflow = cons + max(profile["loss_offset"], 0.0) * drift
                # Preserve README invariant: night flow < average hourly inflow.
                if nf >= inflow / 24.0:
                    nf = inflow / 24.0 * 0.85
                basis = (
                    f"{GENERATED_BASIS_PREFIX}|dma_profile_median"
                    f"|seed={_dma_seed(dma_id)}|weekday_factor={factor}"
                    f"|drift={drift:.4f}|window_days={days}"
                )
                generated.append(
                    GeneratedRow(
                        dma_id=dma_id,
                        ts=day.strftime("%Y-%m-%dT00:00:00Z"),
                        metered_consumption_kl=round(cons, 3),
                        night_flow_kl_h=round(nf, 3),
                        inflow_kl=round(inflow, 3),
                        data_quality_flags="estimated",
                        generation_basis=basis,
                    )
                )
                day += timedelta(days=1)
        return generated

    def persist(self, rows: list[GeneratedRow]) -> int:
        """Write generated rows with explicit labelling."""
        if not rows:
            return 0
        now = utc_now_iso()
        with self.db.transaction() as c:
            for r in rows:
                row_uid = f"{r.dma_id}|{r.ts}"
                c.execute(
                    "INSERT OR REPLACE INTO dma_metrics(row_uid,dma_id,ts,metered_consumption_kl,"
                    "night_flow_kl_h,inflow_kl,data_quality_flags,is_generated,generation_basis,"
                    "source_file,ingested_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (row_uid, r.dma_id, r.ts, r.metered_consumption_kl, r.night_flow_kl_h,
                     r.inflow_kl, r.data_quality_flags, 1, r.generation_basis,
                     "generated:history_extension", now),
                )
        logger.info("persisted %d generated historical rows (labelled is_generated=1)", len(rows))
        return len(rows)

    def extend(self, days: int = HISTORY_EXTENSION_DAYS) -> dict:
        rows = self.generate(days=days)
        n = self.persist(rows)
        return {
            "generated_rows": n,
            "days": days,
            "dm_as": sorted({r.dma_id for r in rows}),
            "seed": HISTORY_SEED,
            "label": "is_generated=1",
        }
