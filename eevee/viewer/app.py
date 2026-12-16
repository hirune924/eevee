"""Read the research ledger for the local browser without opening a writer."""

import json
import re
from contextlib import closing, contextmanager
from hashlib import sha256
from html import escape
from importlib.resources import files
from pathlib import Path

from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from ..evaluation.artifacts import Snapshots
from ..language import DEFAULT_LANGUAGE, validate_language
from ..research.overlap import exploration_counts
from ..research.stagnation import candidates
from ..research.store import RunStore
from ..research.usage import study_usage
from ..research.routing import STRATEGY_REVIEW
from ..research.strategy import Strategy, proposals
from ..research.wiki import wiki
from ..research import evidence
from ..research.tree import HypothesisTree, measured_change, observed_result, recovery_status


ASSETS = {"/": ("index.html", "text/html"), "/viewer.css": ("viewer.css", "text/css"),
          "/i18n.js": ("i18n.js", "text/javascript"), "/ja.json": ("ja.json", "application/json"),
          "/wiki.js": ("wiki.js", "text/javascript"),
          "/viewer.js": ("viewer.js", "text/javascript")}
HEADERS = {
    "Cache-Control": "no-cache",
    "Content-Security-Policy": ("default-src 'none'; script-src 'self'; style-src 'self'; "
                                "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"),
    "X-Content-Type-Options": "nosniff",
}
EVENTS_PER_PAGE = 40


@contextmanager
def ledger(path):
    if not path.is_file():
        yield None
        return
    store = RunStore(path, read_only=True)
    with closing(store.db) as db:
        # Every view of the tree uses one SQLite snapshot even while the service writes.
        db.execute("BEGIN")
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='records'").fetchone()
        yield store if exists else None


def fields(record, *names):
    return {name: record[name] for name in names if name in record}


def before_cursor(request):
    raw = request.query_params.get("before")
    if raw is None:
        return None
    try:
        cursor = int(raw)
        if 0 < cursor < 2**63:
            return cursor
    except ValueError:
        pass
    raise HTTPException(400, "Invalid history cursor.")


def attempt_view(attempt, decisions=None):
    view = fields(attempt, "id", "hypothesis_id", "title", "goal", "status", "reason", "based_on", "compared_with", "parent",
                  "observation", "report", "report_sections", "error", "failure", "artifact", "verification", "evaluation_duplicate",
                  "session_id", "observation_revision", "candidate_changed", "review", "screening_plan",
                  "decision_id", "decision_version", "direction_id", "strategy_version", "assignment_note", "plan", "delivered", "git_base", "git_commit",
                  "retained_workspace", "provider", "model", "requested_model", "routing_reason")
    if "candidate_changed" not in view and attempt.get("artifact") and attempt.get("base"):
        view["candidate_changed"] = attempt["artifact"] != attempt["base"]
    if attempt.get("routing_reason") == STRATEGY_REVIEW and decisions is not None:
        view["advice"] = [{"proposal": row["proposal"], "decision": decisions.get(row["id"])}
                          for row in proposals(attempt)]
    validated = measured_change(attempt) or observed_result(attempt)
    return view | {"recovery": recovery_status(attempt), "validated": validated}


def create_app(project: Path, *, language=DEFAULT_LANGUAGE):
    directory = project / ".eevee/service"
    database = directory / "runs.sqlite3"
    artifacts = Snapshots(directory / "artifacts")
    static = files(__package__) / "static"
    validate_language(language)
    messages = json.loads((static / "ja.json").read_text(encoding="utf-8")) if language == "ja" else {}

    def label(match):
        key = match[1]
        return language if key == "language" else escape(messages.get(key, key))

    # Only localize the bundled UI. Study data and logs are displayed verbatim.
    home = re.sub(r"{{([^{}]+)}}", label, (static / "index.html").read_text(encoding="utf-8"))

    def asset(request):
        name, media_type = ASSETS[request.url.path]
        content = home if name == "index.html" else (static / name).read_bytes()
        return Response(content, media_type=media_type, headers=HEADERS)

    def studies(_request):
        with ledger(database) as store:
            rows = [] if store is None else store.db.execute("""
                SELECT id, json_extract(body, '$.goal') AS goal,
                    json_extract(body, '$.status') AS status, json_extract(body, '$.provider') AS provider,
                    json_extract(body, '$.secondary.provider') AS secondary
                FROM records WHERE kind='run' ORDER BY rowid DESC
            """).fetchall()
        keys = ("id", "goal", "status", "provider")
        studies = [dict(zip(keys, row)) | ({"secondary": row[-1]} if row[-1] else {}) for row in rows]
        return JSONResponse({"project": project.name, "studies": studies}, headers=HEADERS)

    def study(request):
        run_id = request.path_params["run_id"]
        with read_study(database, run_id) as (store, run):
            revision, = store.db.execute("SELECT max(seq) FROM events WHERE run_id=?", (run_id,)).fetchone()
            # Include the run record since a report and its event can be written separately.
            usage = study_usage(store, run_id)
            version = sha256(json.dumps([revision, run, usage], sort_keys=True).encode()).hexdigest()
            headers = HEADERS | {"ETag": f'"{version}"'}
            if request.headers.get("if-none-match") == headers["ETag"]:
                return Response(status_code=304, headers=headers)
            tree = HypothesisTree(store, run)
            pending = [fields(item, "role", "subject", "client", "operation")
                       for item in store.list("approval", run_id) if item["status"] == "pending"]
            final = store.get("final", run_id) or {}
            strategy = Strategy(tree).view()
            decisions = {key: fields(d, "choose", "disposition", "reason")
                         for d in tree.solution_map.decisions.values() for key in d.get("proposals", [])}
            view = {
                "run": fields(run, "id", "language", "goal", "user_request", "status", "provider", "model", "evaluation",
                              "secondary", "resolved_models",
                              "baseline_observation", "conclusion", "conclusion_proposal", "checkpoint", "report", "error"),
                "hypotheses": tree.view(), "attempts": [attempt_view(item, decisions) for item in tree.attempts],
                "approvals": pending, "usage": usage,
                "strategy": strategy, "wiki": wiki(tree, strategy),
                "stagnation": candidates(tree), "exploration": exploration_counts(tree),
                "final": fields(final, "status", "attempt_id", "baseline_result", "candidate_result", "improvement"),
            }
        return JSONResponse(view, headers=headers)

    def page(request):
        run_id = request.path_params["run_id"]
        target = request.query_params.get("id")
        with read_study(database, run_id) as (store, run):
            tree = HypothesisTree(store, run)
            data = wiki(tree, Strategy(tree).view(all_related=True), target, history=True)
            if "page" not in data:
                raise HTTPException(404, "Page not found.")
            return JSONResponse(data["page"], headers=HEADERS)

    def revisions(request):
        run_id, key = request.path_params["run_id"], request.path_params["attempt_id"]
        with read_study(database, run_id) as (store, run):
            tree = HypothesisTree(store, run)
            if key not in tree.by_attempt:
                raise HTTPException(404, "Trial not found.")
            item = tree.by_attempt[key]
            old = evidence.history(store, item)
            reviews = old["review_history"]
            if latest := store.get("attempt_review", key):
                reviews.append(latest)
            return JSONResponse({"plan": tree.plans[key], "review": reviews,
                                 "observation": [attempt_view(a) for a in [*old["observation_history"], item]]},
                                headers=HEADERS)

    def history(request):
        run_id = request.path_params["run_id"]
        before = before_cursor(request)
        tools = request.query_params.get("tools") == "1"
        with read_study(database, run_id) as (store, _):
            rows = store.db.execute("""
                SELECT seq, type, body FROM events
                WHERE run_id=? AND (? IS NULL OR seq < ?) AND (? OR type != 'session.progress')
                ORDER BY seq DESC LIMIT ?
            """, (run_id, before, before, tools, EVENTS_PER_PAGE + 1)).fetchall()
        selected = rows[:EVENTS_PER_PAGE]
        events = [{"seq": seq, "type": kind,
                   "data": fields(json.loads(body), "id", "status", "item", "role", "attempt_id", "attempt_ids")}
                  for seq, kind, body in selected]
        return JSONResponse({"events": events, "before": events[-1]["seq"] if len(rows) > EVENTS_PER_PAGE else None},
                            headers=HEADERS)

    def activity(request):
        run_id, attempt_id = (request.path_params[name] for name in ("run_id", "attempt_id"))
        before = before_cursor(request)
        with read_study(database, run_id) as (store, _):
            attempt = store.get("attempt", attempt_id)
            if attempt is None or attempt["run_id"] != run_id:
                raise HTTPException(404, "Trial not found.")
            db = store.db
            has_table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='attempt_activity'").fetchone()
            native = has_table and db.execute("SELECT 1 FROM attempt_activity WHERE attempt_id=? LIMIT 1",
                                              (attempt_id,)).fetchone()
            if native:
                rows = db.execute("""
                    SELECT seq, body FROM attempt_activity WHERE attempt_id=? AND (? IS NULL OR seq < ?)
                    ORDER BY seq DESC LIMIT ?
                """, (attempt_id, before, before, EVENTS_PER_PAGE + 1)).fetchall()
                entries = [json.loads(body) | {"seq": seq} for seq, body in rows[:EVENTS_PER_PAGE]]
            else:
                rows = db.execute("""
                    SELECT seq, json_extract(body, '$.item') FROM events
                    WHERE run_id=? AND type='session.progress' AND json_extract(body, '$.attempt_id')=?
                          AND json_extract(body, '$.role')='executor' AND (? IS NULL OR seq < ?)
                    ORDER BY seq DESC LIMIT ?
                """, (run_id, attempt_id, before, before, EVENTS_PER_PAGE + 1)).fetchall()
                entries = [{"seq": seq, "kind": "progress", "name": name} for seq, name in rows[:EVENTS_PER_PAGE]]
        return JSONResponse({"entries": entries, "source": "output" if native else "progress",
                             "before": entries[-1]["seq"] if len(rows) > EVENTS_PER_PAGE else None}, headers=HEADERS)

    def diff(request):
        run_id, attempt_id = (request.path_params[name] for name in ("run_id", "attempt_id"))
        against = request.query_params.get("against", "parent")
        if against not in ("parent", "baseline"):
            raise HTTPException(400, "Invalid comparison base.")
        with read_study(database, run_id) as (store, run):
            attempt = store.get("attempt", attempt_id)
            if attempt is None or attempt["run_id"] != run_id:
                raise HTTPException(404, "Trial not found.")
            source = attempt.get("base") if against == "parent" else run.get("baseline")
            candidate = attempt.get("artifact")
        if not source or not candidate:
            raise HTTPException(404, "No artifacts to compare yet.")
        try:
            patch = artifacts.diff(source, candidate)
        except (OSError, ValueError, KeyError):
            raise HTTPException(404, "Could not read the saved artifact.") from None
        return JSONResponse({"diff": patch}, headers=HEADERS)

    async def error(_request, exc):
        return JSONResponse({"error": messages.get(exc.detail, exc.detail)}, status_code=exc.status_code,
                            headers=HEADERS | (exc.headers or {}))

    return Starlette(
        routes=[*(Route(path, asset) for path in ASSETS),
                Route("/api/studies", studies), Route("/api/studies/{run_id}", study),
                Route("/api/studies/{run_id}/events", history),
                Route("/api/studies/{run_id}/wiki", page),
                Route("/api/studies/{run_id}/attempts/{attempt_id}/revisions", revisions),
                Route("/api/studies/{run_id}/attempts/{attempt_id}/activity", activity),
                Route("/api/studies/{run_id}/attempts/{attempt_id}/diff", diff)],
        middleware=[Middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])],
        exception_handlers={HTTPException: error},
    )


@contextmanager
def read_study(database, run_id):
    with ledger(database) as store:
        run = store.get("run", run_id) if store else None
        if run is None:
            raise HTTPException(404, "Study not found.")
        yield store, run
