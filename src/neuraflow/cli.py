"""Command line entry point for NeuraFlow.

Subcommands:
  ingest        Load baseline Data_Pack into SQLite (idempotent).
  ingest-invalid  Run invalid_ingest.csv and report rejections.
  extend-history  Generate the labelled synthetic history extension.
  scenario      Replay scenario A-E on a fresh isolated database.
  rank          Print the ranked investigation queue.
  health        Print platform health summary.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

# Allow `python -m neuraflow.cli` from the repo root without installation.
_SRC = Path(__file__).resolve().parents[1]
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from neuraflow.config import (  # noqa: E402
    APP_VERSION, MODEL_VERSION, POLICY_VERSION, get_settings,
)
from neuraflow.db import Database  # noqa: E402
from neuraflow.history import HistoryExtender  # noqa: E402
from neuraflow.ingest import Ingestor  # noqa: E402

SCENARIOS = ("A", "B", "C", "D", "E")


def _setup_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
    )


def cmd_ingest(args: argparse.Namespace) -> int:
    db = Database(args.db)
    ing = Ingestor(db)
    reports = ing.load_baseline()
    out = {k: v.as_dict() for k, v in reports.items()}
    print(json.dumps(out, indent=2))
    total_rejected = sum(v.rejected for v in reports.values())
    db.log_event("INFO", "ingest", "baseline_loaded",
                 {"accepted": sum(v.accepted for v in reports.values()),
                  "rejected": total_rejected})
    return 0


def cmd_ingest_invalid(args: argparse.Namespace) -> int:
    db = Database(args.db)
    ing = Ingestor(db)
    ing.load_baseline()  # ensure dma_master known for FK checks
    rep = ing.load_invalid_ingest()
    rows = db.query(
        "SELECT row_index, dma_id, reason FROM ingest_log"
        " WHERE source_kind='invalid_ingest' ORDER BY row_index")
    print(json.dumps({
        "report": rep.as_dict(),
        "rejected_rows": rows,
    }, indent=2))
    return 0 if rep.accepted == 0 else 1


def cmd_extend_history(args: argparse.Namespace) -> int:
    db = Database(args.db)
    ing = Ingestor(db)
    ing.load_baseline()
    ext = HistoryExtender(db)
    out = ext.extend(days=args.days)
    print(json.dumps(out, indent=2))
    return 0


def cmd_scenario(args: argparse.Namespace) -> int:
    from neuraflow.scenarios import run_scenario

    result = run_scenario(args.scenario, db_path=args.db, persist=not args.no_persist)
    print(json.dumps(result, indent=2, default=str))
    return 0


def cmd_rank(args: argparse.Namespace) -> int:
    from neuraflow.pipeline import build_assessments

    db = Database(args.db)
    rows = build_assessments(db, run_id=args.run_id or "manual")
    for r in rows:
        print(f"#{r['rank']:<2} {r['dma_id']:<14} {r['priority']:<8} "
              f"score={r['priority_score']:.3f} conf={r['confidence']:.3f} "
              f"review={r['review_required']}")
    return 0


def cmd_health(args: argparse.Namespace) -> int:
    db = Database(args.db)
    info = {
        "app_version": APP_VERSION,
        "model_version": MODEL_VERSION,
        "policy_version": POLICY_VERSION,
        "db_path": str(db.path),
        "counts": {
            t: db.query_one(f"SELECT COUNT(*) AS c FROM {t}")["c"]
            for t in ["dma_master", "dma_metrics", "citizen_reports", "work_orders",
                      "pressure_events", "critical_sites", "crews", "landmark_gazetteer",
                      "ingest_log", "role_evidence", "dma_assessments", "cases"]
        },
    }
    print(json.dumps(info, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="neuraflow", description="NeuraFlow command platform")
    p.add_argument("--db", default=None, help="path to SQLite database")
    p.add_argument("--log-level", default="INFO")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("ingest", help="load baseline samples").set_defaults(func=cmd_ingest)

    sub.add_parser("ingest-invalid", help="run invalid ingest rejection test").set_defaults(
        func=cmd_ingest_invalid)

    eh = sub.add_parser("extend-history", help="generate labelled synthetic history")
    eh.add_argument("--days", type=int, default=28)
    eh.set_defaults(func=cmd_extend_history)

    sc = sub.add_parser("scenario", help="replay scenario A-E")
    sc.add_argument("scenario", choices=SCENARIOS)
    sc.add_argument("--no-persist", action="store_true")
    sc.set_defaults(func=cmd_scenario)

    rk = sub.add_parser("rank", help="print ranked queue")
    rk.add_argument("--run-id", default=None)
    rk.set_defaults(func=cmd_rank)

    sub.add_parser("health", help="print health summary").set_defaults(func=cmd_health)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _setup_logging(args.log_level)
    if args.db is None:
        args.db = get_settings().db_path
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
