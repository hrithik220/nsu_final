"""Phase 6 tests: the operator API (FastAPI) and the scenario engine.

These use the real ASGI app with an isolated database, so they exercise the
same code path the operator console uses.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from neuraflow.db import Database
from neuraflow.history import HistoryExtender
from neuraflow.ingest import Ingestor


@pytest.fixture()
def client(tmp_path: Path, monkeypatch):
    """A TestClient bound to an isolated database with the baseline loaded."""
    db_path = tmp_path / "api_test.db"
    monkeypatch.setenv("NEURAFLOW_DB", str(db_path))
    db = Database(db_path)
    Ingestor(db).load_baseline()
    HistoryExtender(db).extend(days=28)
    db.close()

    from neuraflow import api

    # Reset any cached handles from previous tests.
    api.reset_to_baseline()
    api._db = None
    api._scenario_db = None
    api._state["last_replay"] = {}
    with TestClient(api.app) as c:
        yield c
    api.reset_to_baseline()


# --- health ----------------------------------------------------------------
def test_health_returns_ok_and_versions(client):
    r = client.get("/health")
    assert r.status_code == 200
    d = r.json()
    assert d["status"] == "ok"
    assert d["app_version"]
    assert d["model_version"]
    assert d["policy_version"]
    assert d["counts"]["dma_master"] == 8
    assert d["counts"]["dma_metrics"] == 241  # 17 real + 224 generated


def test_index_page_renders_operator_console(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    for marker in ("Ranked investigation queue", "Signal agreement",
                   "Signal disagreement", "Alternatives considered",
                   "What humans must decide", "Audit history"):
        assert marker in r.text


# --- queue -----------------------------------------------------------------
def test_queue_is_ranked_with_visible_factors(client):
    r = client.get("/api/queue")
    assert r.status_code == 200
    d = r.json()
    assert len(d["queue"]) == 8
    ranks = [x["rank"] for x in d["queue"]]
    assert ranks == sorted(ranks)
    scores = [x["priority_score"] for x in d["queue"]]
    assert scores == sorted(scores, reverse=True)
    first = d["queue"][0]
    assert first["dma_id"] == "DMA-GUL-014"
    for key in ("priority", "confidence", "review_required", "freshness_status",
                "recommended_action", "factors", "signal_agreement",
                "signal_disagreement"):
        assert key in first
    assert len(first["factors"]) >= 6


def test_queue_explains_why_rank_one_leads(client):
    d = client.get("/api/queue").json()
    assert "leads" in d["explanation"]
    assert "DMA-GUL-014" in d["explanation"]


def test_queue_exposes_confidence_and_review_flags(client):
    d = client.get("/api/queue").json()
    for x in d["queue"]:
        assert 0.0 <= x["confidence"] <= 1.0
        assert isinstance(x["review_required"], bool)


# --- dma detail ------------------------------------------------------------
def test_dma_detail_has_evidence_conflicts_and_human_decisions(client):
    r = client.get("/api/dma/DMA-GUL-014")
    assert r.status_code == 200
    d = r.json()
    assert d["dma_id"] == "DMA-GUL-014"
    assert d["factors"]
    assert d["roles"]
    assert "alternatives" in d
    assert d["human_decision_required"]
    assert d["recommended_action"]


def test_unknown_dma_returns_404(client):
    assert client.get("/api/dma/DMA-NOPE-000").status_code == 404


# --- case workflow ---------------------------------------------------------
def test_case_full_lifecycle_with_audit(client):
    r = client.post("/api/cases", json={"dma_id": "DMA-GUL-014"})
    assert r.status_code == 201
    cid = r.json()["case_id"]
    assert r.json()["status"] == "new"

    r = client.post(f"/api/cases/{cid}/assign",
                    json={"owner_role": "crew_lead_night", "owner_name": "Night Acoustic Crew 1"})
    assert r.status_code == 200
    assert r.json()["status"] == "assigned"
    assert r.json()["owner_role"] == "crew_lead_night"

    r = client.post(f"/api/cases/{cid}/acknowledge", json={"actor": "operator"})
    assert r.status_code == 200
    assert r.json()["status"] == "acknowledged"

    r = client.post(f"/api/cases/{cid}/escalate",
                    json={"actor": "operator", "reason": "needs supervisor review"})
    assert r.status_code == 200
    assert r.json()["status"] == "escalated"

    r = client.post(f"/api/cases/{cid}/close",
                    json={"actor": "operator", "resolution_code": "verified_no_leak"})
    assert r.status_code == 200
    assert r.json()["status"] == "closed"

    audit = client.get(f"/api/cases/{cid}").json()["audit"]
    events = [a["event"] for a in audit]
    for ev in ("case_created", "case_assigned", "case_acknowledged",
               "case_escalated", "case_closed"):
        assert ev in events
    assert all(a["ts"] for a in audit)


def test_invalid_transition_is_rejected(client):
    cid = client.post("/api/cases", json={"dma_id": "DMA-GUL-014"}).json()["case_id"]
    client.post(f"/api/cases/{cid}/close",
                json={"actor": "operator", "resolution_code": "verified_no_leak"})
    # acknowledging a closed case is not a legal transition
    r = client.post(f"/api/cases/{cid}/acknowledge", json={"actor": "operator"})
    assert r.status_code == 409


def test_assignment_requires_an_owner(client):
    cid = client.post("/api/cases", json={"dma_id": "DMA-GUL-014"}).json()["case_id"]
    r = client.post(f"/api/cases/{cid}/assign", json={"owner_role": "", "owner_name": ""})
    assert r.status_code == 422  # pydantic validation


def test_escalation_requires_a_reason(client):
    cid = client.post("/api/cases", json={"dma_id": "DMA-GUL-014"}).json()["case_id"]
    r = client.post(f"/api/cases/{cid}/escalate", json={"actor": "operator", "reason": ""})
    assert r.status_code == 422


def test_case_creation_for_unknown_dma_404s(client):
    assert client.post("/api/cases", json={"dma_id": "DMA-NOPE-000"}).status_code == 404


# --- scenarios -------------------------------------------------------------
def test_replay_b_dedups_and_prioritises_verification(client):
    r = client.post("/api/scenarios/B/replay")
    assert r.status_code == 200
    d = r.json()
    assert d["passed"] is True
    assert d["fresh_state"] is True
    ck = d["checks"]
    assert ck["reports_received"] == 11
    assert ck["independent_clusters"] == 3
    assert ck["duplicates_suppressed"] == 8
    assert abs(ck["hydraulic_flat_night_flow_uplift_pct"]) < 12.0
    assert "verify" in ck["recommended_action"].lower()
    assert "not a confirmed leak" in ck["recommended_action"].lower()
    assert ck["signal_disagreement"]


def test_replay_c_degrades_per_dma_and_preserves_readings(client):
    r = client.post("/api/scenarios/C/replay")
    assert r.status_code == 200
    d = r.json()
    assert d["passed"] is True
    ck = d["checks"]
    assert ck["sensor_status"]["DMA-GUL-014"] == "stale"
    assert ck["sensor_status"]["DMA-MDP-007"] == "offline"
    assert ck["sensor_status"]["DMA-DHN-003"] == "live"
    assert ck["dma_freshness"]["DMA-GUL-014"] == "stale"
    assert ck["dma_freshness"]["DMA-MDP-007"] == "offline"
    assert ck["dma_review_required"]["DMA-GUL-014"] is True
    assert ck["dma_review_required"]["DMA-MDP-007"] is True
    # last-known readings and their original timestamps are preserved
    for dma, v in ck["preserved_readings"].items():
        assert v["values_preserved"] is True
        assert v["last_known_ts"] == "2025-12-01T00:00:00Z"
        assert v["night_flow_kl_h"] is not None
    # confidence is reduced versus the same DMA on a live feed
    assert ck["confidence_reduced_vs_live_feed"]["DMA-GUL-014"] is True
    assert ck["confidence_reduced_vs_live_feed"]["DMA-MDP-007"] is True


def test_replay_b_shows_degraded_badge_in_the_served_queue(client):
    """The console must serve the REPLAYED state, not the untouched baseline."""
    client.post("/api/scenarios/C/replay")
    q = client.get("/api/queue").json()
    assert q["scenario"] == "C"
    by_dma = {x["dma_id"]: x for x in q["queue"]}
    assert by_dma["DMA-GUL-014"]["freshness_status"] == "stale"
    assert by_dma["DMA-MDP-007"]["freshness_status"] == "offline"
    assert by_dma["DMA-DHN-003"]["freshness_status"] == "live"
    assert by_dma["DMA-GUL-014"]["review_required"] is True
    assert by_dma["DMA-MDP-007"]["review_required"] is True
    # stale/offline DMAs must not carry high confidence
    assert by_dma["DMA-GUL-014"]["confidence"] < 0.75
    assert by_dma["DMA-MDP-007"]["confidence"] < 0.75


def test_reset_returns_console_to_baseline(client):
    client.post("/api/scenarios/C/replay")
    assert client.get("/api/queue").json()["scenario"] == "C"
    r = client.post("/api/scenarios/reset")
    assert r.status_code == 200
    q = client.get("/api/queue").json()
    assert q["scenario"] is None
    assert all(x["freshness_status"] == "live" for x in q["queue"])


def test_unknown_scenario_is_rejected(client):
    assert client.post("/api/scenarios/Z/replay").status_code == 404


def test_stale_or_offline_hydraulic_never_counts_as_agreement(client):
    """Regression: R1_AGREEMENT must not treat unassessable hydraulic evidence
    as corroboration.

    A stale or offline pressure feed means the hydraulic state is UNKNOWN.
    That is an absence of evidence, so it must never be read as a second
    independent signal agreeing with the temporal detector.
    """
    assert client.post("/api/scenarios/C/replay").json()["passed"] is True
    by_dma = {x["dma_id"]: x for x in client.get("/api/queue").json()["queue"]}

    # GUL-014 feed is stale, MDP-007 feed is offline.
    for dma in ("DMA-GUL-014", "DMA-MDP-007"):
        row = by_dma[dma]
        assert row["freshness_status"] in ("stale", "offline")

        detail = client.get(f"/api/dma/{dma}").json()
        applied = detail["evidence"]["applied_rules"]
        assert "R1_AGREEMENT" not in applied, (
            f"{dma}: R1_AGREEMENT applied from an unassessable hydraulic feed "
            f"(feed={row['freshness_status']}, rules={applied})")

        # It must not claim that the physical signals agree.
        assert not any("independently indicate" in a for a in row["signal_agreement"]), (
            f"{dma}: claimed hydraulic corroboration on a degraded feed")
        assert row["signal_disagreement"], f"{dma}: degraded feed must be flagged"
        assert row["review_required"] is True

    # The live-feed DMA is unaffected: this fix must not disable agreement
    # where the hydraulic evidence really was assessed.
    live = by_dma["DMA-DHN-003"]
    assert live["freshness_status"] == "live"
    live_detail = client.get("/api/dma/DMA-DHN-003").json()
    assert "R1_AGREEMENT" not in live_detail["evidence"]["applied_rules"]


def test_r1_agreement_still_applies_when_hydraulic_feed_is_live(client):
    """The fix must not disable genuine corroboration.

    With a live, assessed hydraulic feed the temporal and hydraulic detectors
    can still corroborate each other and R1_AGREEMENT still applies.
    """
    from neuraflow.fusion import FusionEngine
    from neuraflow.intelligence.temporal import RoleResult

    temporal = RoleResult(
        role="temporal_nrw", dma_id="DMA-TEST-001", strength=0.9, confidence=0.9,
        verdict="suspected physical loss", review_required=False, evidence={})
    live_hyd = RoleResult(
        role="hydraulic_stress", dma_id="DMA-TEST-001", strength=0.8, confidence=0.8,
        verdict="pressure event recorded", review_required=False,
        evidence={"feed_status": "live"})
    stale_hyd = RoleResult(
        role="hydraulic_stress", dma_id="DMA-TEST-001", strength=0.8, confidence=0.8,
        verdict="pressure feed stale - hydraulic state unknown, cannot be assessed",
        review_required=True, evidence={"feed_status": "stale"})

    a = FusionEngine().fuse("DMA-TEST-001",
                            {"temporal_nrw": temporal, "hydraulic_stress": live_hyd})
    assert "R1_AGREEMENT" in a.evidence["applied_rules"]
    assert any("independently indicate" in s for s in a.agreement)

    # Same roles, but the hydraulic feed is stale -> no corroboration.
    b = FusionEngine().fuse("DMA-TEST-001",
                            {"temporal_nrw": temporal, "hydraulic_stress": stale_hyd})
    assert "R1_AGREEMENT" not in b.evidence["applied_rules"]
    assert not any("independently indicate" in s for s in b.agreement)


# --- auxiliary endpoints ---------------------------------------------------
def test_map_returns_dmas_sites_and_polygons(client):
    d = client.get("/api/map").json()
    assert len(d["dmas"]) == 8
    assert len(d["critical_sites"]) == 5
    with_poly = [x for x in d["dmas"] if x["polygon"]]
    assert len(with_poly) == 2


def test_alerts_are_bilingual_and_use_safe_wording(client):
    d = client.get("/api/alerts").json()
    assert d["alerts"]
    for a in d["alerts"]:
        assert a["alert_bn"]
        assert a["alert_en"]
        low = (a["alert_en"] + a["alert_bn"]).lower()
        # Safe wording: no punitive or conclusive claims.
        for banned in ("theft", "fraud", "illegal", "confirmed leak", "shut off valve"):
            assert banned not in low
        assert "suspected" in low or "needs verification" in low


def test_metrics_endpoint_exposes_counts(client):
    txt = client.get("/api/metrics").text
    assert "neuraflow_dma_master_total 8" in txt
    assert "neuraflow_generated_observations_total" in txt
    assert "neuraflow_model_info" in txt


def test_no_auto_dispatch_endpoints_exist(client):
    """There must be no endpoint that dispatches a crew without a human."""
    paths = {r.path for r in client.app.routes}
    forbidden = [p for p in paths if "dispatch" in p.lower()]
    assert forbidden == []
