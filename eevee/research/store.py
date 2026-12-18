"""Durable research state owned by the Eevee service."""

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


class RunStore:
    def __init__(self, path: Path, *, read_only: bool = False):
        if read_only:
            self.db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
            return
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
            CREATE TABLE IF NOT EXISTS attempt_activity (
                seq INTEGER PRIMARY KEY, attempt_id TEXT NOT NULL, body TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS activity_by_attempt ON attempt_activity(attempt_id, seq);
        """)

    def get(self, kind, record_id):
        row = self.db.execute("SELECT body FROM records WHERE kind = ? AND id = ?", (kind, record_id)).fetchone()
        return json.loads(row[0]) if row else None

    def latest_change(self, run_id):
        row = self.db.execute("SELECT json_extract(body, '$.change_id') FROM records "
                              "WHERE kind='strategy_change' AND run_id=? ORDER BY rowid DESC LIMIT 1", (run_id,)).fetchone()
        return row[0] if row else None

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
                    old = self.get(kind, body["id"])
                    if old and old.get("observation_revision"):
                        self.archive("observation", old, old["observation_revision"])
                    body = body | {"observation_revision": revision}
            self._put(kind, body)

    def archive(self, kind, record, revision):
        """Retain the superseded source, once, in the same transaction as the correction."""
        self._put(kind + "_history", {
            "id": f"{record['id']}:{revision}", "attempt_id": record["id"],
            "run_id": record["run_id"], "revision": revision, "value": record})

    def save_review(self, body):
        with self.writing():
            old = self.get("attempt_review", body["id"])
            if old and {k: v for k, v in old.items() if k != "revision"} == body:
                return old
            if old:
                self.archive("review", old, old.get("revision", 0))
            new = body | {"revision": (old or {}).get("revision", 0) + 1}
            self._put("attempt_review", new)
            self.event(body["run_id"], "attempt.reviewed", {"id": body["id"], "revision": new["revision"]})
            return new

    def dispatch(self, run, attempt):
        """Caller holds writing(); a queued attempt has not started its native session."""
        if (limit := run.get("max_attempts")) is not None:
            count, = self.db.execute("SELECT count(*) FROM records WHERE kind='attempt' AND run_id=?",
                                     (run["id"],)).fetchone()
            if count >= limit:
                raise ValueError(f"The user's {limit} dispatches are allocated. Wait for outstanding work, "
                                 "review every result, then call finish_research with scope_complete.")
        if run.get("conclusion_proposal"):
            self._put("run", run | {"conclusion_proposal": None})
            self.event(run["id"], "research.continued", {"id": run["id"], "status": run["status"]})
        self._put("attempt", attempt)
        self.event(run["id"], "attempt.queued", {"id": attempt["id"], "status": "queued"})

    @contextmanager
    def writing(self):
        """Serialize read/compare/append. Callers do not yield or run agents here."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            yield

    def append(self, kind, body, event):
        """Append a version and publish its ID in the caller's transaction."""
        self.db.execute("INSERT INTO records VALUES (?, ?, ?, ?)",
                        (kind, body["id"], body["run_id"], encode(body)))
        self.event(body["run_id"], event, {key: body[key] for key in ("id", "attempt_id", "revision") if key in body})

    def save_directions(self, run, review):
        """Caller holds writing(). Keep the reviewed indices and the rationale separate from user input."""
        self._put("run", run | {"direction_review": review})
        self.append("direction_review", review | {"id": f"{run['id']}:{review['through']}", "run_id": run["id"]},
                    "user.directions_reviewed")

    def save_dialogue(self, run, event, review, delivery=None):
        with self.writing():
            self._put("run", run)
            if review:
                self._put("consultation", review)
            if delivery:
                self._put("executor_delivery", delivery)
            self.event(run["id"], event, {"mode": run["interaction"]["mode"],
                                         "review_id": review["id"] if review else None})

    def save_delivery(self, row, attempt_id, status):
        with self.writing():
            row["targets"][attempt_id] = status
            self._put("executor_delivery", row)
            self.event(row["run_id"], "executor.direction_" + status,
                       {"attempt_id": attempt_id, "revision": row["revision"], "status": status})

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

    def record_activity(self, attempt_id, activity):
        entry = {key: value for key, value in activity.items() if isinstance(value, (str, int))}
        limit = 16000
        if any(isinstance(value, str) and len(value) > limit for value in entry.values()):
            entry = {key: value[:limit] if isinstance(value, str) else value for key, value in entry.items()}
            entry["truncated"] = True
        with self.db:
            self.db.execute("INSERT INTO attempt_activity(attempt_id, body) VALUES (?, ?)",
                            (attempt_id, encode(entry)))

    def events(self, run_id, after):
        rows = self.db.execute("SELECT seq, type, body FROM events WHERE run_id=? AND seq>? ORDER BY seq LIMIT 100",
                               (run_id, after))
        return [{"seq": seq, "type": kind, "data": json.loads(body)} for seq, kind, body in rows]

    def recover(self):
        for row in self.list("executor_delivery"):
            for attempt_id, status in row["targets"].items():
                if status == "pending":
                    self.save_delivery(row, attempt_id, "unknown")
        for run in self.list("run"):
            if run["status"] in {"queued", "running", "pausing", "cancelling"}:
                self.put("run", run | {"status": "interrupted"}, "run.interrupted")
        for attempt in self.list("attempt"):
            if attempt["status"] == "queued" and attempt.get("dispatch_pending"):
                # The engine records running before it opens an Executor. Only an explicit resume may send it.
                continue
            if attempt["status"] in {"queued", "running"}:
                self.put("attempt", attempt | {"status": "unknown"}, "attempt.unknown")
        for request in self.list("approval"):
            if request["status"] == "pending":
                self.put("approval", request | {"status": "expired"}, "approval.expired")
