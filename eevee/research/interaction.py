"""Durable research conversations. Only the Interface changes how a study collaborates."""

import math
from time import time
from typing import Literal
from uuid import uuid4

from ..language import LANGUAGES, study_language
from .tree import ACTIVE_ATTEMPTS


Mode = Literal["plan", "interactive", "auto"]
Kind = Literal["plan", "strategy", "progress", "question"]


def settings(mode, every_attempts=None, every_minutes=None, wait_for_review=False):
    if mode not in ("plan", "interactive", "auto"):
        raise ValueError("Choose plan, interactive or auto.")
    if every_attempts is not None and (type(every_attempts) is not int or every_attempts < 1):
        raise ValueError("Specify a positive number of completed assignments per review.")
    if every_minutes is not None and (type(every_minutes) not in (int, float)
                                      or not math.isfinite(every_minutes) or every_minutes <= 0):
        raise ValueError("Specify a positive review interval in minutes.")
    if type(wait_for_review) is not bool or mode == "auto" and (every_attempts or every_minutes or wait_for_review):
        raise ValueError("Use interactive mode for periodic or blocking reviews.")
    return dict(mode=mode, every_attempts=every_attempts, every_minutes=every_minutes,
                wait_for_review=wait_for_review)


def requested(body, prior=None):
    """Legacy start requests omit mode. A plan can specify the schedule to use once approved."""
    mode = body.get("mode", "auto")
    attempts, minutes = body.get("every_attempts"), body.get("every_minutes")
    hold = body.get("wait_for_review")
    if prior and prior["mode"] == "plan" and mode == "interactive":
        if attempts is None and minutes is None:
            attempts, minutes = prior.get("every_attempts"), prior.get("every_minutes")
        if hold is None:
            hold = prior.get("wait_for_review")
    return settings(mode, attempts, minutes, False if hold is None else hold)


def completed(attempts):
    return sum(row["status"] not in ACTIVE_ATTEMPTS for row in attempts)


def state(run):
    # Studies created before interactive research used autonomous dispatch.
    cfg = run.get("interaction") or {"mode": "auto", "revision": 0}
    reply = cfg.get("last_response") or {}
    review = run.get("direction_review", {})
    revision = reply.get("user_revision")
    if revision and revision <= review.get("through", 0) and revision not in review["active"]:
        cfg = {k: v for k, v in cfg.items() if k != "last_response"}
    return cfg


def begin(config, attempts=(), prior=None):
    prior = prior or {}
    return config | {"revision": prior.get("revision", 0) + 1, "since": time(),
                     "completed_at_review": completed(attempts), "questions": prior.get("questions", [])}


def waiting(run):
    latest = state(run).get("latest")
    return latest if latest and latest["status"] == "waiting" else None


def seconds_until_review(run, attempts):
    """None means no timer. A count threshold wakes on the ordinary result path."""
    cfg = state(run)
    if cfg["mode"] != "interactive" or waiting(run):
        return None
    if (count := cfg.get("every_attempts")) and completed(attempts) - cfg["completed_at_review"] >= count:
        return 0
    if minutes := cfg.get("every_minutes"):
        return max(0, cfg["since"] + 60 * minutes - time())
    return None


def check_dispatch(run, tree, deliverable, hypothesis_id, verification):
    cfg = state(run)
    if waiting(run):
        raise ValueError("The user requested a review before any new dispatch. Yield the turn.")
    if cfg["mode"] == "plan" and (deliverable != "report" or verification or hypothesis_id):
        raise ValueError("Plan mode. Use delegate(deliverable='report') for research or submit consult_user(kind='plan').")
    if cfg.get("wait_for_review") and seconds_until_review(run, tree.attempts) == 0:
        raise ValueError("A requested review is due. Submit consult_user(kind='strategy') before dispatch.")
    if hypothesis_id and cfg.get("questions"):
        ancestry = {node["id"] for node in tree.ancestors(hypothesis_id)}
        if any(q.get("hypothesis_id") in ancestry for q in cfg["questions"]):
            raise ValueError("This branch needs a user decision. Continue independent work.")


def prompt(run, attempts, feed=None):
    cfg = state(run)
    language = LANGUAGES[study_language(run)]
    lines = [f"Eevee research mode: {cfg['mode']} (revision {cfg['revision']}). "
             f"Default language for research records and consultations: {language}."]
    if cfg["mode"] == "plan":
        lines.append(
            "Plan with the user. Investigate the task and sources, publish or revise the solution map via "
            "strategy_update, then discuss priorities, competing approaches, evidence and evaluation. "
            "You may delegate background research with deliverable='report'. Respect any user budget. "
            "Do not start candidate experiments or conclude the study yet. Present the plan via "
            "consult_user(kind='plan', revision=..., summary=..., options=..., recommendation=..., question=...). "
            "End the turn after presenting it. Feedback revises the plan until the Interface changes mode.")
    elif cfg["mode"] == "interactive":
        lines.append(
            "Use consult_user(kind='strategy') at important forks: a premise fails, a new field opens, "
            "local work dominates, or competing approaches need a value judgment. Give evidence, meaningful "
            "alternatives, your recommendation and a concrete question. Use kind='progress' for news.")
        if count := cfg.get("every_attempts"):
            done = completed(attempts) - cfg["completed_at_review"]
            lines.append(f"Review every {count} resolved assignments ({done} since the last review). "
                         "This is a consultation interval, not a dispatch limit.")
        if minutes := cfg.get("every_minutes"):
            lines.append(f"Review every {minutes:g} minutes. Eevee wakes the session when due.")
        if seconds_until_review(run, attempts) == 0:
            lines.append("A scheduled strategy review is due now. Review new results, then call "
                         "consult_user(kind='strategy') before choosing the next work, even if nothing improved.")
        lines.append("Yield after a strategy review until the user replies." if cfg.get("wait_for_review") else
                     "Continue with your recommendation without waiting. Apply later feedback on arrival.")
    else:
        lines.append("Choose and continue research autonomously. No routine strategy confirmations.")
    if cfg.get("questions"):
        lines.append(f"Unanswered user decisions. Keep working on independent tasks: {cfg['questions']}")
    if (reply := cfg.get("last_response")) and (not feed or feed.changed("last_response", reply)):
        lines.append(f"Context for the user's response (the numbered user directions take precedence): {reply}")
    return "\n".join(lines)


class Dialogue:
    def __init__(self, store, wake):
        self.store, self.wake = store, wake

    def save(self, run, event, review=None):
        self.store.save_dialogue(run, event, review)
        self.wake()

    def fallback(self, run, attempts, text, kind):
        """A model may return its review as plain text instead of calling the MCP tool."""
        planning = kind == "plan"
        count = completed(attempts)
        if study_language(run) == "en":
            return self.publish(
                run, kind, state(run)["revision"], (text or "").strip() or f"Assignments completed: {count}.",
                recommendation="Review the solution map and evaluation criteria before running experiments."
                if planning else "Continue the current strategy and reassess it as new results arrive.",
                question="Should we start the experiments or revise the plan?" if planning
                else "Which direction should we prioritize or which assumption should we revisit?")
        return self.publish(
            run, kind, state(run)["revision"], (text or "").strip() or f"完了した依頼は{count}件です。",
            recommendation="解法の地図と評価条件を確認してから実験に進みます。" if planning
            else "現在の探索方針を維持し、新しい結果を次の判断に反映します。",
            question="実験に進みますか？ 計画を修正する点はありますか？" if planning
            else "次に優先したい方向や見直したい前提はありますか？")

    def publish(self, run, kind, revision, summary, *, recommendation=None, question=None,
                options=None, evidence=None, hypothesis_id=None):
        cfg = state(run)
        if type(revision) is not int or revision != cfg["revision"]:
            raise ValueError("Research mode changed. Read tree_read(view='live') before consulting.")
        if waiting(run):
            raise ValueError("A review is already waiting. End the turn.")
        if kind not in ("plan", "strategy", "progress", "question") or not isinstance(summary, str) or not summary.strip():
            raise ValueError("Choose a consultation kind and provide a summary.")
        if kind in ("plan", "strategy"):
            expected = "plan" if kind == "plan" else "interactive"
            if cfg["mode"] != expected or not (recommendation or "").strip() or not (question or "").strip():
                raise ValueError(f"Use {expected} mode with a recommendation and a question.")
        if kind == "question":
            if not (question or "").strip():
                raise ValueError("Specify the user decision that is essential.")
            if any(q["question"] == question and q.get("hypothesis_id") == hypothesis_id
                   for q in cfg.get("questions", [])):
                raise ValueError("This question is already awaiting an answer. Continue independent work.")
        attempts = self.store.list("attempt", run["id"])
        hold = kind == "plan" or kind == "strategy" and cfg["wait_for_review"]
        status = "waiting" if hold else "open" if kind == "question" else "advisory"
        review = dict(id=uuid4().hex, run_id=run["id"], kind=kind, summary=summary.strip(), status=status,
                      question=question, options=options or [], recommendation=recommendation,
                      evidence=evidence or [], hypothesis_id=hypothesis_id, created=time(), revision=revision)
        cfg = cfg | {"latest": review}
        if kind == "question":
            ref = {"id": review["id"], "question": question, "hypothesis_id": hypothesis_id}
            cfg["questions"] = [*cfg.get("questions", []), ref]
        if kind == "strategy":
            cfg.update(since=time(), completed_at_review=completed(attempts))
        self.save(run | {"interaction": cfg}, "research.consultation", review)
        return review

    def respond(self, run, message, *, config=None, reply_to=None):
        """User feedback and mode changes are not experiment dispatches or native approvals."""
        if run["status"] in ("cancelled", "cancelling") or self.store.get("final", run["id"]):
            raise ValueError("This study has ended.")
        cfg = state(run)
        held = waiting(run)
        if held and reply_to and held["id"] != reply_to and config:
            raise ValueError("The active review changed. Check research_status.")
        target = reply_to
        if not target and held and (config or held["kind"] == "plan"):
            target = held["id"]
        review = None
        if target:
            review = self.store.get("consultation", target)
            if not review or review["run_id"] != run["id"] or review["status"] not in ("waiting", "open", "advisory"):
                raise ValueError("This consultation is no longer open in this study.")
            if review["kind"] == "question" and not message:
                raise ValueError("Answer the question explicitly.")
            if review["kind"] == "plan":
                status = "approved" if config and config["mode"] != "plan" else "revision_requested"
            else:
                status = "answered" if message else "released"
            review = review | {"status": status, "reply": message, "resolved": time()}
        if config:
            cfg = begin(config, self.store.list("attempt", run["id"]), prior=cfg)
        else:
            cfg = cfg | {"revision": cfg["revision"] + 1}
        if review:
            if config or cfg.get("latest", {}).get("id") == target:
                cfg["latest"] = {key: review[key] for key in ("id", "kind", "status", "resolved")}
            cfg["questions"] = [q for q in cfg.get("questions", []) if q["id"] != target]
            if status != "released":
                cfg["last_response"] = {key: review.get(key) for key in ("id", "kind", "status", "question",
                                                                       "options", "recommendation")}
                if message:
                    cfg["last_response"]["user_revision"] = len(run["notes"]) + 1
            if held and held["id"] == target:
                cfg["since"] = time()
        updated = run | {"interaction": cfg, "conclusion_proposal": None}
        if message:
            updated["notes"] = [*run["notes"], message]
        self.save(updated, "research.mode_changed" if config else "user.direction_recorded", review)
        return updated
