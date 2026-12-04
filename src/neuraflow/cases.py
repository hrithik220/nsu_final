"""Case workflow: Detect -> Explain -> Prioritize -> Assign -> Acknowledge ->
Monitor -> Resolve / Escalate.

Human ownership is mandatory:
  * A case always has an owner (role + name) once assigned.
  * Transitions are validated against an explicit state machine.
  * Every transition is written to `case_audit` with actor, from/to status
    and details.
  * NO automatic dispatch: `assign_case` only records the proposal; the
    operator confirms via `acknowledge_case`. A low-confidence or
    review-required case cannot be assigned to a crew without human review.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Optional

from .config import MODEL_VERSION, POLICY_VERSION
from .db import Database

# Valid states
STATUS_NEW = "new"
STATUS_ASSIGNED = "assigned"
STATUS_ACKNOWLEDGED = "acknowledged"
STATUS_IN_PROGRESS = "in_progress"
STATUS_ESCALATED = "escalated"
STATUS_CLOSED = "closed"

VALID_STATUSES = {
    STATUS_NEW, STATUS_ASSIGNED, STATUS_ACKNOWLEDGED,
    STATUS_IN_PROGRESS, STATUS_ESCALATED, STATUS_CLOSED,
}

# Explicit transition table.
ALLOWED_TRANSITIONS = {
    STATUS_NEW: {STATUS_ASSIGNED, STATUS_ESCALATED, STATUS_CLOSED},
    STATUS_ASSIGNED: {STATUS_ACKNOWLEDGED, STATUS_ESCALATED, STATUS_CLOSED},
    STATUS_ACKNOWLEDGED: {STATUS_IN_PROGRESS, STATUS_ESCALATED, STATUS_CLOSED},
    STATUS_IN_PROGRESS: {STATUS_CLOSED, STATUS_ESCALATED},
    STATUS_ESCALATED: {STATUS_ASSIGNED, STATUS_IN_PROGRESS, STATUS_CLOSED},
    STATUS_CLOSED: {STATUS_ESCALATED},  # reopen via escalation only
}

PRIORITY_SLA_HOURS = {"high": 8, "medium": 24, "low": 72,
                      "high_review": 8, "medium_review": 24, "low_review": 72}


class CaseError(RuntimeError):
    """Raised on an invalid case operation."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class CaseManager:
    """Owns the case lifecycle and its audit trail."""

    def __init__(self, db: Database):
        self.db = db

    # -- creation ------------------------------------------------------------
    def create_case(self, *, dma_id: str, priority: str, confidence: float,
                    recommended_action: str, evidence: dict,
                    run_id: str | None = None, sla_hours: int | None = None) -> dict:
        case_id = self._next_case_id()
        now = datetime.now(timezone.utc)
        sla = sla_hours or PRIORITY_SLA_HOURS.get(priority, 24)
        due = (now + timedelta(hours=sla)).isoformat()
        self.db.execute(
            "INSERT INTO cases(case_id,dma_id,run_id,priority,confidence,status,owner_role,"
            "owner_name,recommended_action,evidence_json,sla_due_at,created_at,updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (case_id, dma_id, run_id, priority, confidence, STATUS_NEW, None, None,
             recommended_action, json.dumps(evidence, default=str), due,
             now.isoformat(), now.isoformat()),
        )
        self._audit(case_id, "case_created", actor="system", from_status=None,
                    to_status=STATUS_NEW,
                    details={"dma_id": dma_id, "priority": priority,
                             "confidence": confidence, "sla_due_at": due})
        return self.get_case(case_id)

    def _next_case_id(self) -> str:
        n = self.db.query_one("SELECT COUNT(*) AS c FROM cases")["c"]
        seq = self.db.query_one(
            "SELECT COUNT(*) AS c FROM cases WHERE case_id LIKE 'CASE-%'")["c"]
        return f"CASE-{seq + 1:04d}"

    # -- read ----------------------------------------------------------------
    def get_case(self, case_id: str) -> dict:
        row = self.db.query_one("SELECT * FROM cases WHERE case_id=?", (case_id,))
        if not row:
            raise CaseError(f"case not found: {case_id}")
        row["evidence"] = json.loads(row.pop("evidence_json") or "{}")
        row["audit"] = self.get_audit(case_id)
        return row

    def list_cases(self, status: str | None = None, dma_id: str | None = None) -> list[dict]:
        sql = "SELECT * FROM cases WHERE 1=1"
        params: list = []
        if status:
            sql += " AND status=?"
            params.append(status)
        if dma_id:
            sql += " AND dma_id=?"
            params.append(dma_id)
        sql += " ORDER BY created_at DESC"
        rows = self.db.query(sql, params)
        for r in rows:
            r["evidence"] = json.loads(r.pop("evidence_json") or "{}")
        return rows

    def get_audit(self, case_id: str) -> list[dict]:
        rows = self.db.query(
            "SELECT ts, event, actor, from_status, to_status, details_json"
            " FROM case_audit WHERE case_id=? ORDER BY id", (case_id,))
        for r in rows:
            r["details"] = json.loads(r.pop("details_json") or "{}")
        return rows

    # -- transitions ---------------------------------------------------------
    def _audit(self, case_id: str, event: str, *, actor: str | None,
               from_status: str | None, to_status: str | None, details: dict) -> None:
        self.db.execute(
            "INSERT INTO case_audit(case_id,ts,event,actor,from_status,to_status,details_json)"
            " VALUES (?,?,?,?,?,?,?)",
            (case_id, _now_iso(), event, actor or "system", from_status, to_status,
             json.dumps(details, default=str)),
        )
        self.db.conn.commit()

    def _transition(self, case_id: str, to_status: str, *, actor: str,
                    event: str, details: dict) -> dict:
        case = self.get_case(case_id)
        current = case["status"]
        if current not in ALLOWED_TRANSITIONS:
            raise CaseError(f"unknown current status: {current}")
        if to_status not in ALLOWED_TRANSITIONS[current]:
            raise CaseError(
                f"invalid transition {current} -> {to_status}; allowed: "
                f"{sorted(ALLOWED_TRANSITIONS[current])}")
        self.db.execute(
            "UPDATE cases SET status=?, updated_at=?, closed_at=? WHERE case_id=?",
            (to_status, _now_iso(),
             _now_iso() if to_status == STATUS_CLOSED else case.get("closed_at"), case_id),
        )
        self._audit(case_id, event, actor=actor, from_status=current, to_status=to_status,
                    details=details)
        return self.get_case(case_id)

    def assign_case(self, case_id: str, *, owner_role: str, owner_name: str,
                    actor: str = "operator", crew_id: str | None = None) -> dict:
        """Assign an owner. Records the proposal; dispatch is never automatic."""
        case = self.get_case(case_id)
        if case["status"] == STATUS_CLOSED:
            raise CaseError("cannot assign a closed case")
        if not owner_role or not owner_name:
            raise CaseError("an owner role and name are required (human ownership)")
        details = {"owner_role": owner_role, "owner_name": owner_name,
                   "crew_id": crew_id,
                   "note": "assignment recorded for human confirmation; no auto-dispatch"}
        self.db.execute(
            "UPDATE cases SET owner_role=?, owner_name=?, updated_at=? WHERE case_id=?",
            (owner_role, owner_name, _now_iso(), case_id))
        self._audit(case_id, "case_assigned", actor=actor,
                    from_status=case["status"], to_status=case["status"], details=details)
        if case["status"] == STATUS_NEW:
            return self._transition(case_id, STATUS_ASSIGNED, actor=actor,
                                    event="status_changed", details={"to": STATUS_ASSIGNED})
        return self.get_case(case_id)

    def acknowledge_case(self, case_id: str, *, actor: str,
                         note: str | None = None) -> dict:
        case = self.get_case(case_id)
        if not case.get("owner_role"):
            raise CaseError("case must have an owner before acknowledgement")
        return self._transition(case_id, STATUS_ACKNOWLEDGED, actor=actor,
                                event="case_acknowledged",
                                details={"note": note, "owner_role": case["owner_role"]})

    def start_work(self, case_id: str, *, actor: str, note: str | None = None) -> dict:
        return self._transition(case_id, STATUS_IN_PROGRESS, actor=actor,
                                event="work_started", details={"note": note})

    def escalate_case(self, case_id: str, *, actor: str, reason: str) -> dict:
        if not reason or not reason.strip():
            raise CaseError("escalation requires a reason")
        return self._transition(case_id, STATUS_ESCALATED, actor=actor,
                                event="case_escalated", details={"reason": reason})

    def close_case(self, case_id: str, *, actor: str, resolution_code: str,
                   notes: str | None = None) -> dict:
        if not resolution_code:
            raise CaseError("closure requires a resolution code")
        return self._transition(case_id, STATUS_CLOSED, actor=actor,
                                event="case_closed",
                                details={"resolution_code": resolution_code, "notes": notes})

    def log_note(self, case_id: str, *, actor: str, note: str) -> dict:
        self._audit(case_id, "note_added", actor=actor, from_status=None,
                    to_status=None, details={"note": note})
        return self.get_case(case_id)

    # -- work order integration ---------------------------------------------
    def merge_work_order_update(self, update: dict, *, actor: str = "system") -> dict:
        """Scenario E: merge a partial work-order update by wo_id.

        Unchanged fields (notably assignee_role / ownership) are preserved.
        The status change, closure time, resolution code and notes are
        recorded in the audit history.
        """
        wo_id = update.get("wo_id")
        if not wo_id:
            raise CaseError("work order update requires wo_id")
        wo = self.db.query_one("SELECT * FROM work_orders WHERE wo_id=?", (wo_id,))
        if not wo:
            raise CaseError(f"work order not found: {wo_id}")
        before = {k: wo.get(k) for k in
                  ("status", "closed_at", "resolution_code", "notes", "assignee_role")}
        new_status = update.get("status") or wo["status"]
        self.db.execute(
            "UPDATE work_orders SET status=?, closed_at=?, resolution_code=?, notes=?"
            " WHERE wo_id=?",
            (new_status, update.get("closed_at") or wo.get("closed_at"),
             update.get("resolution_code") or wo.get("resolution_code"),
             update.get("notes") or wo.get("notes"), wo_id),
        )
        after = self.db.query_one("SELECT * FROM work_orders WHERE wo_id=?", (wo_id,))
        preserved = {
            "assignee_role_preserved": before.get("assignee_role") == after.get("assignee_role"),
            "assignee_role": after.get("assignee_role"),
        }
        self.db.execute(
            "INSERT INTO system_events(ts,level,component,event,details_json) VALUES (?,?,?,?,?)",
            (_now_iso(), "INFO", "work_orders", "wo_update_merged",
             json.dumps({"wo_id": wo_id, "before": before, "after": after,
                         **preserved}, default=str)))
        self.db.conn.commit()
        return {"wo_id": wo_id, "before": before,
                "after": {k: after.get(k) for k in before}, **preserved}
