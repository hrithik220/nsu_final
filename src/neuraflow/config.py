"""Central configuration and version metadata for NeuraFlow.

All tunables live here so the ranking policy is inspectable in one place and
can be versioned/reported through the API.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

# --- Versioning -------------------------------------------------------------
MODEL_VERSION = "neuraflow-intel-1.0.0"
POLICY_VERSION = "neuraflow-fusion-policy-1.0.0"
APP_VERSION = "1.0.0"

# --- Paths -----------------------------------------------------------------
PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_PACK_ROOT = Path(
    os.environ.get("NEURAFLOW_DATA_PACK", PROJECT_ROOT / "data_pack" / "Data_Pack")
)
SAMPLES_DIR = DATA_PACK_ROOT / "samples"
SCENARIOS_DIR = DATA_PACK_ROOT / "scenarios"
SCHEMAS_DIR = DATA_PACK_ROOT / "schemas"

VAR_DIR = Path(os.environ.get("NEURAFLOW_VAR_DIR", PROJECT_ROOT / "var"))
DB_PATH = Path(os.environ.get("NEURAFLOW_DB", VAR_DIR / "neuraflow.db"))
LOG_DIR = Path(os.environ.get("NEURAFLOW_LOG_DIR", VAR_DIR / "logs"))

# Scenario runs get their own isolated database so replays never contaminate
# one another (Scenario A must not leak state into Scenario B).
SCENARIO_DB_DIR = VAR_DIR / "scenarios"

# --- History extension (Default B, approved with safeguards) ---------------
HISTORY_EXTENSION_DAYS = 28
HISTORY_SEED = 20261201  # deterministic
HISTORY_WEEKDAY_FACTOR = 0.92
HISTORY_WEEKEND_FACTOR = 1.04
# Nightly level noise (multiplicative) applied to generated rows only.
HISTORY_NOISE_SIGMA = 0.015
# Leak-onset drift applied only where the source data itself evidences an
# onset (i.e. a real row tagged physical_leak_onset exists).
HISTORY_LEAK_DRIFT_PER_DAY = 0.012

# --- Time base -------------------------------------------------------------
UTC = "UTC"
LOCAL_UTC_OFFSET_HOURS = 6  # Bangladesh local = UTC+6 (per problem statement)

# --- Fusion policy weights -------------------------------------------------
# These are *policy coefficients*, not a single opaque score. Every role
# contributes a bounded evidence term; the fusion layer then applies explicit
# conflict rules and freshness penalties on top.
@dataclass(frozen=True)
class FusionWeights:
    """Documented, inspectable coefficients used by the fusion policy."""

    # Role evidence contributions (each role produces a 0..1 strength).
    temporal_weight: float = 0.30
    hydraulic_weight: float = 0.22
    citizen_weight: float = 0.16
    impact_weight: float = 0.32

    # Agreement bonus applied when independent roles corroborate.
    agreement_bonus: float = 0.12

    # Conflict penalties (Scenario B: reports up, hydraulics flat).
    conflict_report_only_penalty: float = 0.18
    conflict_hydraulic_only_penalty: float = 0.10

    # Confidence model.
    # confidence = evidence_strength * coverage_term * freshness * agreement
    # `coverage_term` is floored near 1.0 when all four roles ran, so a
    # well-evidenced DMA is not penalised merely for having four roles.
    base_confidence_floor: float = 0.55
    role_coverage_weight: float = 0.45
    agreement_confidence_weight: float = 0.25

    # Freshness multipliers applied multiplicatively to confidence.
    freshness_live: float = 1.00
    freshness_stale: float = 0.55
    freshness_offline: float = 0.30
    freshness_unknown: float = 0.70

    # Billing artifact suppression on confidence.
    artifact_confidence_factor: float = 0.45

    # Ranking operational factors (interpretable, additive, each documented).
    severity_weight: float = 0.34
    evidence_agreement_weight: float = 0.16
    critical_site_weight: float = 0.14
    population_weight: float = 0.08
    open_wo_age_weight: float = 0.08
    sla_urgency_weight: float = 0.12
    data_freshness_weight: float = 0.08

    # Thresholds (documented, evidence-based).
    review_confidence_threshold: float = 0.55
    high_priority_score: float = 0.62
    medium_priority_score: float = 0.38

    def as_dict(self) -> dict:
        return {f: getattr(self, f) for f in self.__dataclass_fields__}


FUSION_WEIGHTS = FusionWeights()

# --- Roles -----------------------------------------------------------------
ROLE_TEMPORAL = "temporal_nrw"
ROLE_HYDRAULIC = "hydraulic_stress"
ROLE_CITIZEN = "citizen_report_nlp"
ROLE_IMPACT = "impact_crew_priority"
ALL_ROLES = (ROLE_TEMPORAL, ROLE_HYDRAULIC, ROLE_CITIZEN, ROLE_IMPACT)

# --- NLP tuning (documented) ----------------------------------------------
# TF-IDF cosine similarity above which two reports are treated as the same
# report (near-duplicate). Calibrated against the Scenario B burst using
# corpus-level IDF:
#   identical Bangla text                       -> 1.000  (duplicate)
#   "জলাবদ্ধতা" variant of the same complaint    -> 0.562  (duplicate)
#   "WASA line dry" vs "no water"               -> 0.733  (same topic)
#   "low pressure" vs "no water"                -> 0.614  (same complaint)
#   "help dhanmondi water" vs "no water"        -> 0.450  (different)
# A threshold of 0.55 merges the near-identical Bangla reports while keeping
# the three distinct complaints (no-water / low-pressure / line-dry) apart.
DEDUP_COSINE_THRESHOLD = 0.55
# Reports within this window of each other are candidates for clustering.
DEDUP_WINDOW_HOURS = 6.0
# Landmark alias resolution: minimum alias length considered, and the
# specificity margin required for an unambiguous match.
MIN_ALIAS_LEN = 3
# A DMA with this many independent citizen report clusters is considered
# report-driven suspicion.
REPORT_CLUSTER_SUSPICION_THRESHOLD = 1
# A cluster needs this many *independent* (post-dedup) reports to count.
MIN_REPORTS_PER_CLUSTER = 2

# --- CUSUM / statistical detector -----------------------------------------
CUSUM_THRESHOLD_K = 0.5      # in units of per-DMA baseline sigma
CUSUM_DRIFT_K = 0.5          # drift allowance
CUSUM_MIN_HISTORY = 7        # points needed before CUSUM is meaningful
NIGHT_FLOW_UPLIFT_PCT = 12.0  # % over baseline that is "notable"
APPARENT_LOSS_UPLIFT_PCT = 35.0

# --- Crew constraints ------------------------------------------------------
# Work order types map to the crew types that can service them.
WO_TYPE_TO_CREW_TYPE = {
    "suspected_leak": "acoustic_survey",
    "pressure_survey": "pressure_survey",
    "meter_audit": "meter_audit",
    "illegal_connection_review": "meter_audit",
}


@dataclass
class Settings:
    """Runtime settings resolved from the environment."""

    data_pack_root: Path = DATA_PACK_ROOT
    db_path: Path = DB_PATH
    log_dir: Path = LOG_DIR
    log_level: str = field(default_factory=lambda: os.environ.get("NEURAFLOW_LOG_LEVEL", "INFO"))

    def ensure_dirs(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.log_dir.mkdir(parents=True, exist_ok=True)


def get_settings() -> Settings:
    s = Settings()
    s.ensure_dirs()
    return s
