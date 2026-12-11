"""Durable research state owned by the Eevee service."""

import json
import sqlite3
from pathlib import Path


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


class RunStore:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS conversations (
                provider TEXT NOT NULL, session_id TEXT NOT NULL, run_id TEXT NOT NULL,
                PRIMARY KEY (provider, session_id)
            );
            CREATE TABLE IF NOT EXISTS start_requests (
                provider TEXT NOT NULL, session_id TEXT NOT NULL, command_id TEXT NOT NULL, run_id TEXT NOT NULL,
                PRIMARY KEY (provider, session_id, command_id)
            );
            CREATE TABLE IF NOT EXISTS records (
                kind TEXT NOT NULL, id TEXT NOT NULL, run_id TEXT NOT NULL, body TEXT NOT NULL,
                PRIMARY KEY (kind, id)
            );
            CREATE INDEX IF NOT EXISTS run_records ON records(run_id, kind);
            CREATE INDEX IF NOT EXISTS run_evaluations ON records(
                run_id, json_extract(body, '$.artifact'), json_extract(body, '$.observation.contract_id'))
                WHERE kind = 'attempt';
            CREATE TABLE IF NOT EXISTS events (
                seq INTEGER PRIMARY KEY, run_id TEXT NOT NULL, type TEXT NOT NULL, body TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS run_events ON events(run_id, seq);
        """)

    def get(self, kind, record_id):
        row = self.db.execute("SELECT body FROM records WHERE kind = ? AND id = ?", (kind, record_id)).fetchone()
        return json.loads(row[0]) if row else None

    def list(self, kind, run_id=None):
        if run_id is None:
            rows = self.db.execute("SELECT body FROM records WHERE kind = ? ORDER BY rowid", (kind,))
        else:
            rows = self.db.execute("SELECT body FROM records WHERE kind = ? AND run_id = ? ORDER BY rowid", (kind, run_id))
        return [json.loads(row[0]) for row in rows]

    def put(self, kind, body, event=None):
        with self.db:
            if event:
                revision = self.event(body["run_id"], event, {"id": body["id"], "status": body.get("status")})
                if kind == "attempt" and body.get("status") in {"completed", "failed", "interrupted", "unknown"}:
                    body = body | {"observation_revision": revision}
            self._put(kind, body)

    def attempts_with_artifact(self, run_id, artifact, contract_id):
        rows = self.db.execute("""
            SELECT body FROM records WHERE kind = 'attempt' AND run_id = ?
                AND json_extract(body, '$.artifact') = ?
                AND json_extract(body, '$.observation.contract_id') = ?
            ORDER BY rowid
        """, (run_id, artifact, contract_id))
        return (json.loads(row[0]) for row in rows)

    def publish_once(self, kind, body, event):
        with self.db:
            cursor = self.db.execute("INSERT INTO records VALUES (?, ?, ?, ?) ON CONFLICT(kind, id) DO NOTHING",
                                     (kind, body["id"], body["run_id"], encode(body)))
            if cursor.rowcount:
                self.event(body["run_id"], event, body)
                return True
        return False

    def _put(self, kind, body):
        self.db.execute("INSERT INTO records VALUES (?, ?, ?, ?) ON CONFLICT(kind, id) DO UPDATE SET body=excluded.body",
                        (kind, body["id"], body["run_id"], encode(body)))

    def create(self, body, provider, session_id, command_id):
        with self.db:
            self._put("run", body)
            self.db.execute("INSERT INTO conversations VALUES (?, ?, ?) ON CONFLICT(provider, session_id) "
                            "DO UPDATE SET run_id=excluded.run_id", (provider, session_id, body["id"]))
            self.db.execute("INSERT INTO start_requests VALUES (?, ?, ?, ?)", (provider, session_id, command_id, body["id"]))
            self.event(body["id"], "run.created", {"status": body["status"]})

    def started(self, provider, session_id, command_id):
        row = self.db.execute("SELECT run_id FROM start_requests WHERE provider=? AND session_id=? AND command_id=?",
                              (provider, session_id, command_id)).fetchone()
        return self.get("run", row[0]) if row else None

    def current(self, provider, session_id):
        row = self.db.execute("SELECT run_id FROM conversations WHERE provider=? AND session_id=?",
                              (provider, session_id)).fetchone()
        return row[0] if row else None

    def event(self, run_id, kind, data):
        # Call from inside a transaction, or through the service's publish method.
        return self.db.execute("INSERT INTO events(run_id, type, body) VALUES (?, ?, ?)",
                               (run_id, kind, encode(data))).lastrowid

    def events(self, run_id, after):
        rows = self.db.execute("SELECT seq, type, body FROM events WHERE run_id=? AND seq>? ORDER BY seq LIMIT 100",
                               (run_id, after))
        return [{"seq": seq, "type": kind, "data": json.loads(body)} for seq, kind, body in rows]

    def recover(self):
        for run in self.list("run"):
            if run["status"] in {"queued", "running", "pausing", "cancelling"}:
                self.put("run", run | {"status": "interrupted"}, "run.interrupted")
        for attempt in self.list("attempt"):
            if attempt["status"] in {"queued", "running"}:
                self.put("attempt", attempt | {"status": "unknown"}, "attempt.unknown")
        for request in self.list("approval"):
            if request["status"] == "pending":
                self.put("approval", request | {"status": "expired"}, "approval.expired")
