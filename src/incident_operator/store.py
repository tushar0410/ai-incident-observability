from __future__ import annotations

import sqlite3
import threading

from .models import Diagnosis, Signal, Status, Workload

SCHEMA = """
CREATE TABLE IF NOT EXISTS incidents (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  namespace TEXT NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL,
  failure TEXT NOT NULL, source TEXT NOT NULL, policy TEXT NOT NULL, status TEXT NOT NULL,
  summary TEXT, root_cause TEXT, confidence REAL, recommended_action TEXT, diagnosed_by TEXT,
  opened_at REAL NOT NULL, healthy_since REAL, resolved_at REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_incident_per_workload
  ON incidents (namespace, kind, name) WHERE status != 'resolved';
CREATE TABLE IF NOT EXISTS timeline (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  incident_id INTEGER NOT NULL REFERENCES incidents(id),
  at REAL NOT NULL, type TEXT NOT NULL, message TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS actions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  incident_id INTEGER NOT NULL REFERENCES incidents(id),
  policy TEXT NOT NULL, workload TEXT NOT NULL, action TEXT NOT NULL, at REAL NOT NULL
);
"""


class Store:
    def __init__(self, path: str):
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        self._db.executescript(SCHEMA)

    def _run(self, sql: str, params: tuple = ()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, params).fetchall()]

    def open(self, w: Workload, signal: Signal, policy: str, now: float) -> int:
        rows = self._run(
            "INSERT INTO incidents (namespace, kind, name, failure, source, policy, status,"
            " opened_at) VALUES (?,?,?,?,?,?,?,?) RETURNING id",
            (w.namespace, w.kind, w.name, signal.failure, signal.source, policy, Status.OPEN, now),
        )
        incident_id = rows[0]["id"]
        self.note(incident_id, "detected", f"{signal.failure}: {signal.message}", now)
        return incident_id

    def set_diagnosis(self, incident_id: int, d: Diagnosis, now: float) -> None:
        values = (d.summary, d.root_cause, d.confidence, d.recommended_action, d.diagnosed_by)
        self._run(
            "UPDATE incidents SET summary=?, root_cause=?, confidence=?, recommended_action=?,"
            " diagnosed_by=? WHERE id=?",
            (*values, incident_id),
        )
        message = f"{d.root_cause} (confidence {d.confidence:.2f}, by {d.diagnosed_by})"
        self.note(incident_id, "diagnosed", message, now)

    def set_status(self, incident_id: int, status: Status, now: float) -> None:
        resolved = now if status == Status.RESOLVED else None
        self._run(
            "UPDATE incidents SET status=?, resolved_at=? WHERE id=?",
            (status, resolved, incident_id),
        )

    def set_healthy_since(self, incident_id: int, at: float | None) -> None:
        self._run("UPDATE incidents SET healthy_since=? WHERE id=?", (at, incident_id))

    def note(self, incident_id: int, kind: str, message: str, now: float) -> None:
        self._run(
            "INSERT INTO timeline (incident_id, at, type, message) VALUES (?,?,?,?)",
            (incident_id, now, kind, message),
        )

    def record_action(self, incident: dict, w: Workload, action: str, now: float) -> None:
        self._run(
            "INSERT INTO actions (incident_id, policy, workload, action, at) VALUES (?,?,?,?,?)",
            (incident["id"], incident["policy"], str(w), action, now),
        )

    def actions_for(self, incident_id: int) -> list[str]:
        sql = "SELECT action FROM actions WHERE incident_id=? ORDER BY id"
        return [r["action"] for r in self._run(sql, (incident_id,))]

    def last_action_at(self, w: Workload) -> float | None:
        return self._run("SELECT MAX(at) AS at FROM actions WHERE workload=?", (str(w),))[0]["at"]

    def actions_since(self, policy: str, since: float) -> int:
        sql = "SELECT COUNT(*) AS n FROM actions WHERE policy=? AND at>?"
        return self._run(sql, (policy, since))[0]["n"]

    def active_for(self, w: Workload) -> dict | None:
        rows = self._run(
            "SELECT * FROM incidents WHERE namespace=? AND kind=? AND name=? AND status!=?",
            (w.namespace, w.kind, w.name, Status.RESOLVED),
        )
        return rows[0] if rows else None

    def active(self) -> list[dict]:
        return self._run("SELECT * FROM incidents WHERE status!=?", (Status.RESOLVED,))

    def search(self, status: str | None, namespace: str | None, limit: int) -> list[dict]:
        return self._run(
            "SELECT * FROM incidents WHERE (? IS NULL OR status=?)"
            " AND (? IS NULL OR namespace=?) ORDER BY id DESC LIMIT ?",
            (status, status, namespace, namespace, limit),
        )

    def get(self, incident_id: int) -> dict | None:
        rows = self._run("SELECT * FROM incidents WHERE id=?", (incident_id,))
        if not rows:
            return None
        sql = "SELECT at, type, message FROM timeline WHERE incident_id=? ORDER BY id"
        return {**rows[0], "timeline": self._run(sql, (incident_id,))}
