"""Phase 2 tests: the four intelligence roles."""
from __future__ import annotations

import pytest

from neuraflow.db import Database
from neuraflow.intelligence.citizen import (
    CitizenRole, Gazetteer, detect_script, normalise_text, tfidf_cosine,
)
from neuraflow.intelligence.impact import Crew, ImpactRole, haversine_km
from neuraflow.intelligence.temporal import (
    DetectorContext, TemporalRole, detect_billing_artifact,
)


# --- R1: temporal / NRW ---------------------------------------------------
def _ctx(dma_id="D", real=None, base=None):
    return DetectorContext(dma_id=dma_id, real_rows=real or [], baseline_rows=base or [])


def test_billing_artifact_detected_by_explicit_flag():
    row = {"data_quality_flags": "billing_batch", "metered_consumption_kl": 520.8,
           "inflow_kl": 391.5, "night_flow_kl_h": 12.5}
    is_art, detail = detect_billing_artifact(row, 381.0, 391.0)
    assert is_art
    assert detail["apparent_loss_kl"] < 0
    assert detail["artifact_reason"] == "explicit_billing_batch_flag"


def test_billing_artifact_detected_by_signature_without_flag():
    """Consumption jumps, inflow flat, apparent loss negative -> artifact."""
    row = {"data_quality_flags": "ok", "metered_consumption_kl": 520.8,
           "inflow_kl": 391.5, "night_flow_kl_h": 12.5}
    is_art, detail = detect_billing_artifact(row, 381.0, 391.0)
    assert is_art
    assert "consumption_jumped" in detail["artifact_reason"]


def test_real_leak_is_not_an_artifact():
    """GUL-014 on 2025-12-01: inflow and consumption BOTH rise. Not a leak artifact."""
    row = {"data_quality_flags": "ok", "metered_consumption_kl": 706.0,
           "inflow_kl": 778.0, "night_flow_kl_h": 21.5}
    is_art, _ = detect_billing_artifact(row, 704.0, 752.0)
    assert not is_art


def test_heat_demand_surge_is_not_an_artifact():
    """MDP-007 2025-11-29: consumption and inflow rise together -> not artifact."""
    row = {"data_quality_flags": "ok", "metered_consumption_kl": 548.0,
           "inflow_kl": 558.0, "night_flow_kl_h": 15.2}
    is_art, _ = detect_billing_artifact(row, 510.0, 520.0)
    assert not is_art


def test_temporal_detects_leak_and_flags_artifact(full_db: Database):
    from neuraflow.pipeline import build_contexts
    ctxs = build_contexts(full_db)
    role = TemporalRole()
    gul = role.analyse(ctxs["DMA-GUL-014"])
    dhn = role.analyse(ctxs["DMA-DHN-003"])
    assert gul.strength > 0.3
    assert "physical loss" in gul.verdict
    # DHN-003's billing_batch row is on 2025-11-30, but its latest real
    # observation is 2025-12-01 (flags=ok, apparent loss 9.5). A historical
    # artifact must stop flagging the DMA once a later clean observation has
    # arrived, so the CURRENT state of DHN-003 is NOT an artifact.
    assert dhn.evidence["latest_ts"] == "2025-12-01T00:00:00Z"
    assert dhn.evidence["billing_artifact_detected"] is False
    # ... and the leak claim must stay suppressed for the clean rows.
    assert dhn.strength < 0.25


def test_temporal_flags_artifact_when_it_is_the_current_observation():
    """The artifact must be flagged when the billing_batch row IS the latest."""
    from neuraflow.intelligence.temporal import DetectorContext
    ctx = DetectorContext(dma_id="D", real_rows=[
        {"ts": "2025-11-29T00:00:00Z", "metered_consumption_kl": 381.0,
         "night_flow_kl_h": 12.3, "inflow_kl": 391.2, "data_quality_flags": "ok"},
        {"ts": "2025-11-30T00:00:00Z", "metered_consumption_kl": 520.8,
         "night_flow_kl_h": 12.5, "inflow_kl": 391.5, "data_quality_flags": "billing_batch"},
    ], baseline_rows=[])
    res = TemporalRole().analyse(ctx)
    assert res.evidence["billing_artifact_detected"] is True
    assert res.strength < 0.25
    assert "artifact" in res.verdict


def test_temporal_baseline_uses_generated_history(full_db: Database):
    from neuraflow.pipeline import build_contexts
    ctxs = build_contexts(full_db)
    ev = TemporalRole().analyse(ctxs["DMA-GUL-014"]).evidence
    assert ev["generated_rows_in_baseline"] > 0
    assert ev["baseline_points_used"] > 10


def test_temporal_excludes_generated_rows_from_anomaly_strength(full_db: Database):
    """Anomaly strength must come from real observations only."""
    from neuraflow.pipeline import build_contexts
    ctxs = build_contexts(full_db)
    ev = TemporalRole().analyse(ctxs["DMA-GUL-014"]).evidence
    assert ev["data_points_used"] <= 4   # only the 4 real GUL rows


def test_temporal_reports_no_real_observations():
    res = TemporalRole().analyse(_ctx())
    assert res.strength == 0.0
    assert res.review_required


# --- R3: citizen NLP -------------------------------------------------------
def test_detect_script_ignores_mislabelled_language():
    """RPT-B-0003 is labelled 'en' but is Banglish -> script detection wins."""
    assert detect_script("ধানমন্ডি ২৭-এ পানি নেই") == "bn"
    assert detect_script("Dhanmondi 27 no water") == "latin"


def test_normalise_text_strips_punctuation_and_case():
    assert normalise_text("  Low   PRESSURE, near Beribadh! ") == "low pressure near beribadh"


def test_tfidf_cosine_identical_text_is_high():
    a = "ধানমন্ডি ২৭-এ পানি নেই"
    assert tfidf_cosine(a, a) > 0.99


def test_tfidf_cosine_distinct_text_is_low():
    assert tfidf_cosine("no water in dhanmondi 27",
                         "low pressure in beribadh mohammadpur") < 0.5


def test_gazetteer_resolves_longest_alias():
    """Bare 'Mirpur' is ambiguous; 'Mirpur-10' must win."""
    gaz = Gazetteer.from_rows([
        {"landmark_id": "L3", "landmark": "Mirpur-10", "aliases": "মিরপুর ১০|Mirpur 10|Mirpur-10",
         "dma_id": "DMA-MDP-007", "lat": 23.8, "lon": 90.3},
        {"landmark_id": "L8", "landmark": "Mirpur-12", "aliases": "মিরপুর ১২|Mirpur 12|Pallabi",
         "dma_id": "DMA-MDP-019", "lat": 23.8, "lon": 90.3},
    ])
    res = gaz.resolve("Mirpur 10 e pani kom", "Mirpur-10")
    assert res["dma_id"] == "DMA-MDP-007"
    assert not res["review_required"]


def test_gazetteer_flags_bare_mirpur_for_review():
    """README: 'Mirpur' alone must be flagged, not guessed."""
    gaz = Gazetteer.from_rows([
        {"landmark_id": "L3", "landmark": "Mirpur-10", "aliases": "Mirpur 10|Mirpur-10",
         "dma_id": "DMA-MDP-007", "lat": 23.8, "lon": 90.3},
        {"landmark_id": "L8", "landmark": "Mirpur-12", "aliases": "Mirpur 12|Pallabi",
         "dma_id": "DMA-MDP-019", "lat": 23.8, "lon": 90.3},
    ])
    res = gaz.resolve("Mirpur e pani nai", "Mirpur")
    assert res["review_required"] is True


def test_gazetteer_unmatched_text_is_flagged():
    gaz = Gazetteer.from_rows([])
    res = gaz.resolve("completely unknown location xyz", None)
    assert res["dma_id"] is None
    assert res["review_required"] is True


def test_citizen_dedup_collapses_scenario_b_burst(full_db: Database):
    """10 burst reports must collapse to far fewer independent clusters."""
    from neuraflow.scenarios import load_scenario_b_files
    reports = full_db.query("SELECT * FROM citizen_reports")
    burst = load_scenario_b_files()["reports"]
    all_reports = reports + burst
    gaz = Gazetteer.from_rows(full_db.query("SELECT * FROM landmark_gazetteer"))
    role = CitizenRole(gaz)
    resolved = role.resolve_locations(all_reports)
    dhn = [r for r in resolved if r.get("resolved_dma_id") == "DMA-DHN-003"]
    clusters, _ = role.cluster_reports(dhn)
    assert len(dhn) >= 10                 # the flood arrived
    assert len(clusters) <= 4             # ... but collapsed into few clusters
    assert len(clusters) < len(dhn)       # duplicates were suppressed


def test_citizen_role_counts_clusters_not_raw_reports(full_db: Database):
    from neuraflow.pipeline import run_roles
    roles = run_roles(full_db)
    ev = roles["DMA-GUL-014"][
        "citizen_report_nlp"].evidence
    assert ev["reports_received"] == 3
    assert ev["independent_clusters"] <= ev["reports_received"]
    assert ev["duplicate_reports_suppressed"] == (
        ev["reports_received"] - ev["independent_clusters"])


def test_citizen_role_marks_language_disagreement(full_db: Database):
    from neuraflow.pipeline import run_roles
    roles = run_roles(full_db)
    ev = roles["DMA-GUL-014"]["citizen_report_nlp"].evidence
    assert ev["script_disagreement"] is True   # bn + en in the same cluster set


# --- R4: impact / crew -----------------------------------------------------
def test_haversine_is_sane():
    d = haversine_km(23.7563, 90.3689, 23.7563, 90.3689)
    assert d < 0.001
    d2 = haversine_km(23.7563, 90.3689, 23.7568, 90.3685)
    assert 0 < d2 < 0.2


def test_crew_feasibility_blocks_busy_and_offshift():
    crews = [
        Crew("C1", "Night", "acoustic_survey", "crew_lead_night", "night",
             "2025-12-01T16:00:00Z", "2025-12-02T02:00:00Z", "available", "GUL", 2),
        Crew("C2", "Night2", "acoustic_survey", "crew_lead_night", "night",
             "2025-12-01T16:00:00Z", "2025-12-02T02:00:00Z", "busy", "GUL", 1),
        Crew("C3", "Day", "acoustic_survey", "crew_lead_day", "day",
             "2025-12-01T02:00:00Z", "2025-12-01T12:00:00Z", "off_shift", "DHN", 2),
    ]
    from datetime import datetime, timezone
    role = ImpactRole()
    res = role.feasible_crews(
        crews, datetime(2025, 12, 1, 18, 0, tzinfo=timezone.utc),
        required_crew_type="acoustic_survey", required_role="crew_lead_night")
    feasible = [a.crew_id for a in res if a.feasible]
    assert feasible == ["C1"]
    blocked = {a.crew_id: a.blockers for a in res if not a.feasible}
    assert any("busy" in b for b in blocked["C2"])
    assert any("off_shift" in b for b in blocked["C3"])


def test_crew_capacity_is_enforced():
    from datetime import datetime, timezone
    crews = [Crew("C1", "Night", "acoustic_survey", "crew_lead_night", "night",
                  "2025-12-01T16:00:00Z", "2025-12-02T02:00:00Z", "available", "GUL", 1)]
    role = ImpactRole()
    res = role.feasible_crews(
        crews, datetime(2025, 12, 1, 18, 0, tzinfo=timezone.utc),
        required_crew_type="acoustic_survey", used={"C1": 1})
    assert not any(a.feasible for a in res)


def test_critical_site_type_weights_differ():
    from datetime import datetime, timezone
    role = ImpactRole()
    base = dict(dma={"centroid_lat": 23.75, "centroid_lon": 90.37, "population_est": 1000},
                work_orders=[], crews=[], existing_assignments={},
                action_time=datetime(2025, 12, 1, 18, 0, tzinfo=timezone.utc))
    hosp = role.analyse("D1", sites=[{"site_id": "S", "site_type": "hospital",
                                      "dma_id": "D1", "lat": 23.7501, "lon": 90.3701,
                                      "name": "H"}], **base)
    other = role.analyse("D2", sites=[{"site_id": "S", "site_type": "other",
                                       "dma_id": "D2", "lat": 23.7501, "lon": 90.3701,
                                       "name": "O"}], **base)
    assert hosp.strength > other.strength
