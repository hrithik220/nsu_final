"""ROLE 3 — Citizen report NLP (Bengali / English / Banglish).

Capabilities:
  * Script detection: Bengali Unicode (\\u0980-\\u09FF) vs Latin. The CSV
    `language` label is NOT trusted — the problem statement explicitly warns
    that some Banglish text is labelled `en`.
  * Normalisation: casefold, strip punctuation, collapse whitespace, and
    transliterate common Banglish tokens so "e" (এ) and "o" (ও) forms match.
  * Near-duplicate detection: TF-IDF cosine similarity over report text,
    combined with an explicit `duplicate_of` link and a time window.
    Reports in the same cluster are ONE citizen report, not N.
  * Landmark -> DMA resolution via the gazetteer using longest-alias match.
    Ambiguous references (e.g. bare "Mirpur", which maps to two DMAs) are
    flagged for human review rather than guessed.
  * Cluster formation: connected components over the duplicate relation.

This role produces suspicion from reports only. It NEVER asserts a leak.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone

from ..config import (
    DEDUP_COSINE_THRESHOLD, DEDUP_WINDOW_HOURS, MIN_ALIAS_LEN,
    MIN_REPORTS_PER_CLUSTER, ROLE_CITIZEN,
)
from .temporal import RoleResult

BENGALI_RE = re.compile(r"[\u0980-\u09FF]")
PUNCT_RE = re.compile(r"[^\w\u0980-\u09FF]+", re.UNICODE)
WHITESPACE_RE = re.compile(r"\s+")

# Banglish stop-words / pronouns that carry no location signal.
BANGLISH_STOP = {
    "e", "er", "r", "o", "oi", "a", "am", "ar", "k", "ki", "the", "a", "an",
    "pani", "paani", "water", "line", "wasa", "help", "please", "not", "no",
    "dhon", "din", "din", "raat", "night", "low", "pressure", "kam", "kom",
    "kmo", "ase", "ase", "ne", "nai", "i", "bochor", "prohor", "sob", "shokhon",
    "ekdom", "dhaka", "nil",
}


def detect_script(text: str) -> str:
    """Return 'bn' if the text contains Bengali script characters."""
    return "bn" if BENGALI_RE.search(text or "") else "latin"


def normalise_text(text: str) -> str:
    """Lowercase, strip accents/punctuation, collapse whitespace."""
    if not text:
        return ""
    t = unicodedata.normalize("NFKC", text).casefold()
    t = PUNCT_RE.sub(" ", t)
    return WHITESPACE_RE.sub(" ", t).strip()


def tokenize(text: str) -> list[str]:
    norm = normalise_text(text)
    return [t for t in norm.split() if t and t not in BANGLISH_STOP]


def tfidf_cosine(a: str, b: str, corpus: list[str] | None = None) -> float:
    """Cosine similarity between two texts using TF-IDF vectorisation.

    Implemented directly (no sklearn dependency at call time) so the result is
    deterministic and explainable.

    When a corpus is supplied, IDF is estimated over the whole corpus, which
    is far more stable than a pairwise corpus of two documents: with a
    two-document corpus every shared term gets idf = log(3/2)+1 and the
    comparison is dominated by whatever the two texts happen to share.
    """
    ta, tb = tokenize(a), tokenize(b)
    if not ta or not tb:
        return 0.0
    from collections import Counter
    import math

    ca, cb = Counter(ta), Counter(tb)
    if corpus:
        n = len(corpus)
        doc_freq: Counter = Counter()
        for doc in corpus:
            doc_freq.update(set(tokenize(doc)))
    else:
        n = 2
        doc_freq = Counter()
        for t in set(ca) | set(cb):
            doc_freq[t] = 1

    def w(counter: Counter, term: str) -> float:
        tf = counter.get(term, 0)
        if tf == 0:
            return 0.0
        idf = math.log((n + 1) / (doc_freq.get(term, 0) + 1)) + 1.0
        return (1 + math.log(tf)) * idf

    va = {t: w(ca, t) for t in ca}
    vb = {t: w(cb, t) for t in cb}
    num = sum(va[t] * vb.get(t, 0.0) for t in va)
    na = sum(v * v for v in va.values()) ** 0.5
    nb = sum(v * v for v in vb.values()) ** 0.5
    if na == 0 or nb == 0:
        return 0.0
    return num / (na * nb)


@dataclass
class Gazetteer:
    """Landmark/alias -> DMA lookup with ambiguity detection."""

    entries: list[dict] = field(default_factory=list)

    @classmethod
    def from_rows(cls, rows: list[dict]) -> "Gazetteer":
        entries = []
        for r in rows:
            aliases = [a.strip() for a in (r.get("aliases") or "").split("|") if a.strip()]
            entries.append({
                "landmark_id": r.get("landmark_id"),
                "landmark": r.get("landmark"),
                "aliases": aliases,
                "dma_id": r.get("dma_id"),
                "lat": r.get("lat"),
                "lon": r.get("lon"),
            })
        return cls(entries)

    def resolve(self, text: str, landmark: str | None = None) -> dict:
        """Resolve a report to a DMA.

        Returns dict with dma_id (may be None), method, confidence, and
        `review_required` when the reference is ambiguous or unmatched.
        """
        haystacks = [h for h in (normalise_text(text), normalise_text(landmark or "")) if h]
        if not haystacks:
            return {"dma_id": None, "method": "none", "confidence": 0.0,
                    "review_required": True, "reason": "no_text_or_landmark"}

        # Longest alias wins: "Mirpur-10" must beat bare "Mirpur".
        best: tuple[int, str, str] | None = None  # (alias_len, alias, dma_id)
        matches: dict[str, set[str]] = {}
        for entry in self.entries:
            for alias in entry["aliases"] + ([entry["landmark"]] if entry["landmark"] else []):
                if len(alias) < MIN_ALIAS_LEN:
                    continue
                na = normalise_text(alias)
                if not na:
                    continue
                for hay in haystacks:
                    if na in hay:
                        matches.setdefault(na, set()).add(entry["dma_id"])
                        if best is None or len(na) > best[0]:
                            best = (len(na), na, entry["dma_id"])

        if best is None:
            return {"dma_id": None, "method": "unmatched", "confidence": 0.0,
                    "review_required": True,
                    "reason": "no landmark alias matched the text"}

        alias_len, alias, dma_id = best
        candidates = matches.get(alias, {dma_id})
        if len(candidates) > 1:
            return {"dma_id": None, "method": "ambiguous_alias", "confidence": 0.25,
                    "review_required": True,
                    "reason": f"alias '{alias}' maps to multiple DMAs {sorted(candidates)}",
                    "candidates": sorted(candidates)}

        # A shorter alias that also matches and points elsewhere indicates the
        # text mentions a broader area (e.g. "Mirpur" -> two DMAs).
        broader = set()
        for na, dm in matches.items():
            if len(na) < alias_len:
                broader |= dm
        if broader - candidates:
            return {"dma_id": dma_id, "method": "longest_alias_with_broader_match",
                    "confidence": 0.6, "review_required": True,
                    "reason": f"longest alias '{alias}' matched, but broader area also present",
                    "candidates": sorted(candidates | broader)}

        confidence = min(0.95, 0.55 + 0.05 * alias_len)
        return {"dma_id": dma_id, "method": "gazetteer_longest_alias", "confidence": confidence,
                "review_required": False, "matched_alias": alias}


@dataclass
class ReportCluster:
    cluster_id: str
    dma_id: str | None
    report_ids: list[str]
    representative_text: str
    languages: list[str]
    channels: list[str]
    first_ts: str
    last_ts: str
    span_hours: float
    similarity_links: list[dict]
    explicit_links: list[dict]
    ambiguous: bool
    resolution_method: str = "hint"

    def as_dict(self) -> dict:
        return {
            "cluster_id": self.cluster_id,
            "dma_id": self.dma_id,
            "report_count": len(self.report_ids),
            "report_ids": self.report_ids,
            "representative_text": self.representative_text,
            "languages": self.languages,
            "channels": self.channels,
            "first_ts": self.first_ts,
            "last_ts": self.last_ts,
            "span_hours": round(self.span_hours, 2),
            "similarity_links": self.similarity_links,
            "explicit_links": self.explicit_links,
            "ambiguous_location": self.ambiguous,
            "resolution_method": self.resolution_method,
        }


class CitizenRole:
    """ROLE 3 implementation."""

    role = ROLE_CITIZEN

    def __init__(self, gazetteer: Gazetteer,
                 cosine_threshold: float = DEDUP_COSINE_THRESHOLD,
                 window_hours: float = DEDUP_WINDOW_HOURS):
        self.gazetteer = gazetteer
        self.cosine_threshold = cosine_threshold
        self.window_hours = window_hours

    # -- clustering ----------------------------------------------------------
    def cluster_reports(self, reports: list[dict]) -> tuple[list[ReportCluster], list[dict]]:
        """Group reports into near-duplicate clusters.

        Returns (clusters, similarity_links). A report is a duplicate if it
        explicitly says so, OR if its text cosine-similarity to an existing
        cluster representative exceeds the threshold inside the time window.
        """
        reports = sorted(reports, key=lambda r: r["ts"])
        by_id = {r["report_id"]: r for r in reports}
        corpus = [r.get("text") or "" for r in reports]
        parent: dict[str, str] = {r["report_id"]: r["report_id"] for r in reports}

        def find(x: str) -> str:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def union(a: str, b: str) -> None:
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra

        links: list[dict] = []
        # 1) explicit duplicate_of links
        for r in reports:
            target = r.get("duplicate_of")
            if target and target in by_id:
                union(r["report_id"], target)
                links.append({"a": r["report_id"], "b": target, "kind": "explicit_duplicate_of",
                              "similarity": 1.0})

        # 2) text similarity + time window
        for i, a in enumerate(reports):
            ta = datetime.fromisoformat(a["ts"].replace("Z", "+00:00"))
            for b in reports[i + 1:]:
                if find(a["report_id"]) == find(b["report_id"]):
                    continue
                tb = datetime.fromisoformat(b["ts"].replace("Z", "+00:00"))
                if abs((tb - ta).total_seconds()) / 3600.0 > self.window_hours:
                    continue
                sim = tfidf_cosine(a.get("text") or "", b.get("text") or "", corpus=corpus)
                if sim >= self.cosine_threshold:
                    union(a["report_id"], b["report_id"])
                    links.append({"a": a["report_id"], "b": b["report_id"],
                                  "kind": "text_similarity", "similarity": round(sim, 4)})

        groups: dict[str, list[dict]] = {}
        for r in reports:
            groups.setdefault(find(r["report_id"]), []).append(r)

        clusters: list[ReportCluster] = []
        for i, (_, members) in enumerate(sorted(groups.items(), key=lambda kv: kv[1][0]["ts"])):
            members.sort(key=lambda r: r["ts"])
            rep = members[0]
            ts_list = [datetime.fromisoformat(m["ts"].replace("Z", "+00:00")) for m in members]
            span = (max(ts_list) - min(ts_list)).total_seconds() / 3600.0
            sim_links = [l for l in links
                         if l["a"] in {m["report_id"] for m in members}
                         or l["b"] in {m["report_id"] for m in members}]
            clusters.append(ReportCluster(
                cluster_id=f"CL-{i + 1:03d}",
                dma_id=rep.get("resolved_dma_id") or rep.get("dma_id_hint"),
                report_ids=[m["report_id"] for m in members],
                representative_text=rep.get("text") or "",
                languages=sorted({m.get("language_detected") or m.get("language") or "?" for m in members}),
                channels=sorted({m.get("channel") or "?" for m in members}),
                first_ts=min(ts_list).isoformat().replace("+00:00", "Z"),
                last_ts=max(ts_list).isoformat().replace("+00:00", "Z"),
                span_hours=span,
                similarity_links=sim_links,
                explicit_links=[l for l in sim_links if l["kind"] == "explicit_duplicate_of"],
                ambiguous=False,
                resolution_method="hint" if rep.get("dma_id_hint") else "gazetteer",
            ))
        return clusters, links

    # -- resolution ----------------------------------------------------------
    def resolve_locations(self, reports: list[dict]) -> list[dict]:
        """Resolve every report to a DMA (or flag for review)."""
        out = []
        for r in reports:
            hint = (r.get("dma_id_hint") or "").strip()
            resolution = {"dma_id": None, "method": "none", "confidence": 0.0,
                          "review_required": True, "reason": "not_resolved"}
            if hint:
                resolution = {"dma_id": hint, "method": "dma_id_hint", "confidence": 0.9,
                              "review_required": False, "reason": "explicit hint"}
            else:
                resolution = self.gazetteer.resolve(r.get("text") or "", r.get("landmark"))
            out.append({**r, "resolved_dma_id": resolution["dma_id"],
                        "resolution_method": resolution["method"],
                        "resolution_confidence": resolution["confidence"],
                        "resolution_review_required": resolution["review_required"],
                        "resolution_reason": resolution.get("reason"),
                        "language_detected": detect_script(r.get("text") or "")})
        return out

    # -- main ----------------------------------------------------------------
    def analyse(self, dma_id: str, reports: list[dict]) -> RoleResult:
        """reports = ALL reports (whole network); the role self-filters by DMA."""
        resolved = self.resolve_locations(reports)
        dma_reports = [r for r in resolved if r.get("resolved_dma_id") == dma_id]
        clusters, links = self.cluster_reports(dma_reports)
        all_clusters, _ = self.cluster_reports(resolved)

        # Reports that could not be placed anywhere: potential blind spots.
        unresolved = [r for r in resolved if not r.get("resolved_dma_id")]

        multi_clusters = [c for c in clusters if len(c.report_ids) >= MIN_REPORTS_PER_CLUSTER]
        single_clusters = [c for c in clusters if len(c.report_ids) < MIN_REPORTS_PER_CLUSTER]

        total_reports = len(dma_reports)
        independent_clusters = len(clusters)
        suppressed = total_reports - independent_clusters

        # Strength: number of *independent* report clusters, not raw count.
        cluster_component = min(1.0, independent_clusters / 3.0)
        # Duplicate suppression reduces the weight of a viral flood.
        if total_reports and independent_clusters < total_reports:
            cluster_component *= (independent_clusters / total_reports) ** 0.5

        # Cross-language diversity slightly raises confidence in the cluster.
        langs = sorted({r.get("language_detected") or "?" for r in dma_reports})
        script_disagreement = len(langs) > 1

        confidence = 0.0
        if dma_reports:
            confidence = min(0.9, 0.35 + 0.12 * independent_clusters)
            if suppressed:
                confidence += 0.05
            if script_disagreement:
                confidence += 0.05
            if not any(r.get("resolved_dma_id") for r in dma_reports):
                confidence = 0.0

        review_required = any(r.get("resolution_review_required") for r in dma_reports)
        ambiguous_clusters = [c for c in clusters if c.ambiguous]

        if independent_clusters == 0:
            verdict = "no citizen reports linked to this DMA"
        elif independent_clusters == 1 and suppressed > 0:
            verdict = (f"{total_reports} reports collapsed to {independent_clusters} independent "
                       f"cluster ({suppressed} duplicates suppressed) - report-driven suspicion")
        elif independent_clusters == 1:
            verdict = "single independent citizen report cluster"
        else:
            verdict = (f"{independent_clusters} independent citizen report clusters "
                       f"from {total_reports} reports")

        evidence = {
            "reports_received": total_reports,
            "independent_clusters": independent_clusters,
            "duplicate_reports_suppressed": suppressed,
            "multi_report_clusters": len(multi_clusters),
            "single_report_clusters": len(single_clusters),
            "cluster_details": [c.as_dict() for c in clusters],
            "similarity_links": links,
            "cosine_threshold": self.cosine_threshold,
            "window_hours": self.window_hours,
            "languages_detected": langs,
            "script_disagreement": script_disagreement,
            "ambiguous_clusters": [c.cluster_id for c in ambiguous_clusters],
            "unresolved_reports_network_wide": [
                {"report_id": r["report_id"], "text": (r.get("text") or "")[:80],
                 "landmark": r.get("landmark"),
                 "reason": r.get("resolution_reason")}
                for r in unresolved
            ],
            "network_cluster_count": len(all_clusters),
            "note": ("reports indicate citizen-observed symptoms only; "
                     "a report cluster is NOT confirmation of a physical leak"),
        }
        return RoleResult(self.role, dma_id, round(cluster_component, 4),
                          round(min(1.0, confidence), 4), verdict, review_required, evidence)
