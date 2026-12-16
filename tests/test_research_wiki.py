"""End-to-end study paths using an isolated ledger, MCP tools and read-only viewer."""

import asyncio
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch

import httpx

import test_experiment_plans as fixtures
from eevee.agents.session import NativeResult
from eevee.research.prompts import coordinator_prompt
from eevee.research.tree import HypothesisTree
from eevee.viewer.app import create_app


APPROACH = "r:approach:priority"
OTHER = "r:approach:feedback"


class ResearchWikiTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.SharedExperiments.setUp
    trial = fixtures.SharedExperiments.trial
    post = fixtures.SharedExperiments.post
    tools = fixtures.SharedExperiments.tools
    tool = fixtures.SharedExperiments.tool

    def tree(self):
        return HypothesisTree(self.engine.store, self.engine.lookup("run", "r"))

    async def test_explicit_budget_counts_queued_work_and_preserves_retries(self):
        e = self.engine
        e.put("run", self.tree().run | {"max_attempts": 2}, "run.running")
        self.trial("failed", status="failed")
        task = e.delegate("r", "investigate", reason="why", request_id="one", purpose="explore")
        self.assertEqual(e.delegate("r", "investigate", reason="why", request_id="one",
                                    purpose="explore")["id"], task["id"])
        with self.assertRaisesRegex(ValueError, "allocated"):
            e.delegate("r", "another", reason="alternative")
        self.assertEqual(len(e.store.list("strategy_change", "r")), 1)
        self.assertEqual(len(self.tree().attempts), 2)
        self.assertIn("2/2 allocated", coordinator_prompt(self.tree().run, [], tree=self.tree(), deciding=True))
        await e.cancel_workers("r")
        for item in self.tree().attempts:
            e.review_attempt("r", item["id"], "unresolved", "no measurement")
        result = e.propose_conclusion("r", "No usable evidence", True, "scope_complete", ["failed"])
        self.assertEqual(result["status"], "proposed")
        self.assertIsNone(self.tree().run.get("conclusion"))

    def change(self, version, **updates):
        view = self.engine.state("r")["strategy"]
        return self.engine.strategy_update("r", dict(previous=view["version"], change_id=version,
                                                    evidence_through=view["evidence_through"], **updates))

    async def test_investment_options_without_hypotheses_and_with_many_proposals(self):
        e = self.engine
        e.strategy_update("r", fixtures.MAP | {"directions": [d | {"assumption": "shared"}
                                                              for d in fixtures.MAP["directions"]]})
        tools = self.tools("coordinator", False)
        empty = await self.tool(tools, "hypothesis_compare")
        self.assertFalse(empty["hypotheses"])
        self.assertIn("r:field:cache", [x.get("node_id") for x in empty["options"]["items"]])
        proposals = [f"new {i}" for i in range(30)]
        self.trial("x", status="completed", direction_id="priority", report_sections={"proposals": proposals})
        self.trial("y", status="completed", direction_id="feedback")
        items, offset = [], 0
        while offset is not None:
            result = (await self.tool(tools, "hypothesis_compare", offset=offset))["options"]
            items.extend(result["items"])
            offset = result["next_offset"]
        self.assertIn("independent", [x["kind"] for x in items])
        self.assertCountEqual([x["proposal"] for x in items if x["kind"] == "proposal"], proposals)
        self.assertEqual(len(items), result["total"])
        self.assertEqual(len(e.state("r")["attempts"]), 2)

    async def test_two_decisions_waiting_for_one_source_do_not_clear_each_other(self):
        e = self.engine
        for key in "abc":
            self.trial(key)
        a = dict(id="A", choose="test first", reason="why", depends_on=["a", "b"])
        b = dict(id="B", choose="test second", reason="why", depends_on=["a", "c"])
        self.change("wait", decisions=[a, b])
        for key in "cab":
            self.trial(key, status="completed", report="v1")
        self.change("read", decisions=[a | {"depends_on": [], "considered": [{"kind": "observation", "id": "a"}]}])
        self.assertEqual(len(self.tree().unreviewed()), 3)
        e.review_attempt("r", "c", "finding", "doubt")
        e.store.recover()
        state = e.state("r")
        self.assertEqual({d["id"]: d["new_results"] for d in state["strategy"]["decisions"]},
                         {"A": ["b"], "B": ["a", "c"]})
        self.trial("a", status="completed", report="v2")
        decisions = {d["id"]: d for d in e.state("r")["strategy"]["decisions"]}
        self.assertEqual(decisions["A"]["changed_sources"][0]["id"], "a")
        self.assertEqual(e.attempt_detail("r", "a")["observation_history"][0]["report"], "v1")

    async def test_mcp_viewer_and_resume_share_the_pinned_sources(self):
        e = self.engine
        e.strategy_update("r", fixtures.MAP)
        tools = self.tools("coordinator", False)
        self.trial("a", status="completed", direction_id="priority", report_sections={"limitations": "負荷が偏る"})
        await self.tool(tools, "review_attempt", attempt_id="a", finding="改善")
        self.change("note", pages=[dict(node_id=APPROACH, markdown="短い処理を優先\n本文です", evidence=["a"],
                                         related=[OTHER])])
        self.change("plan", decisions=[dict(id="use", choose="continue", reason="why",
                                            citations=[dict(kind="page", id=APPROACH)])])
        await self.tool(tools, "review_attempt", attempt_id="a", finding="効果は不明", doubt="対照群に誤り")
        state = await self.tool(tools, "tree_read")
        self.assertEqual(state["wiki"]["changed"], [APPROACH])
        self.assertEqual(state["strategy"]["decisions"][0]["stale_pages"], [APPROACH])
        self.assertNotIn("本文です", str(state))
        page = (await self.tool(tools, "tree_read", hypothesis_id=APPROACH))["wiki"]["page"]
        self.assertEqual(page["changes"], [{"kind": "review", "id": "a", "revision": 1, "current": 2}])
        self.assertIn("本文です", page["markdown"])
        self.assertEqual(e.state("r", OTHER)["wiki"]["page"]["backlinks"], [APPROACH])
        self.assertIn(APPROACH, coordinator_prompt(state["run"], [], tree=self.tree(), deciding=True))
        before = e.store.db.total_changes
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(self.project)),
                                     base_url="http://127.0.0.1") as viewer:
            overview = (await viewer.get("/api/studies/r")).json()
            self.assertEqual(overview["wiki"], state["wiki"])
            view = (await viewer.get("/api/studies/r/wiki", params={"id": APPROACH})).json()
            self.assertEqual(view["citations"], page["citations"])
            old = (await viewer.get("/api/studies/r/attempts/a/revisions")).json()
            self.assertEqual([r["finding"] for r in old["review"]], ["改善", "効果は不明"])
            self.assertNotIn("context", old["observation"][0])
            self.assertEqual((await viewer.get("/api/studies/r/wiki?id=foreign")).status_code, 404)
        self.assertEqual(e.store.db.total_changes, before)
        self.change("keep", pages=[dict(node_id=APPROACH, confirmation="原理の説明には影響しない")])
        state = e.state("r", APPROACH)
        self.assertFalse(state["wiki"]["changed"])
        self.assertEqual(state["wiki"]["page"]["citations"][-1]["revision"], 2)
        self.assertEqual(state["strategy"]["decisions"][0]["changed_sources"][0]["current"], "keep")
        self.change("rewrite", pages=[dict(node_id=APPROACH, markdown="対照を修正して再検証")])
        item = next(i for i in e.state("r")["wiki"]["index"] if i["id"] == APPROACH)
        self.assertEqual(item["description"], "対照を修正して再検証")
        e.edit_branch("r", APPROACH, "defer", "対照の修正を待つ")
        annotation = e.store.get("hypothesis", APPROACH)
        self.assertNotIn("synthesis", annotation)
        self.assertNotIn("synthesis_history", annotation)
        self.assertEqual(e.state("r", APPROACH)["wiki"]["page"]["markdown"], "対照を修正して再検証")
        with self.assertRaises(ValueError):
            self.change("bad", pages=[dict(node_id=APPROACH, markdown="x", citations=[dict(kind="review", id="a", revision=90)])])

    async def test_independent_draft_and_interrupted_plan_versions(self):
        e = self.engine
        e.strategy_update("r", fixtures.MAP)
        self.trial("peer")
        self.trial("researcher", context={"independent": True})
        first = e.publish_plan("r", "researcher", {"framing": "another field", "search_terms": ["queuing"]})
        self.assertEqual(first["strategy"]["problem"], fixtures.MAP["problem"])
        self.assertEqual(first["in_flight"][0]["attempt_id"], "peer")
        e.publish_plan("r", "researcher", {"mechanism": "second"}, 1)
        ref = dict(kind="plan", id="researcher", revision=2)
        self.change("draft", pages=[dict(node_id=OTHER, markdown="interim", citations=[ref])])
        e.publish_plan("r", "researcher", {"test": "third"}, 2)
        e.store.recover()
        state = e.state("r", OTHER)
        self.assertEqual(state["wiki"]["page"]["changes"], [ref | {"current": 3}])
        self.assertEqual(e.attempt_detail("r", "researcher")["plan_history"][1]["intent"]["mechanism"], "second")

    async def test_single_transaction_and_recovery_never_resubmit_unknown(self):
        e = self.engine
        with patch.object(e.store, "dispatch", side_effect=ValueError("abort")), self.assertRaises(ValueError):
            e.delegate("r", "question", reason="why")
        self.assertFalse(e.store.list("strategy_change"))
        self.assertFalse(e.store.list("attempt"))
        self.assertFalse(e.workers)
        # Simulate the service disappearing after commit, before a native client could start.
        trial = e.delegate("r", "question", reason="why", request_id="abc", alternative="other")
        key = trial["id"]
        worker = e.workers.pop(key)
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        self.assertNotIn("reason", e.store.get("attempt", key))
        self.assertEqual(e.delegate("r", "question", reason="why", request_id="abc", alternative="other")["id"], key)
        with self.assertRaises(ValueError):
            e.delegate("r", "question", reason="why", request_id="abc", alternative="changed")
        self.trial("uncertain")
        e.store.recover()
        self.assertEqual(e.lookup("attempt", "uncertain")["status"], "unknown")
        self.assertEqual(e.lookup("attempt", key)["status"], "queued")
        run = self.tree().run | {"status": "running"}
        e.put("run", run, "run.running")
        sent = []

        async def execute(item):
            self.assertNotIn("reason", item)
            sent.append(item["id"])

        with patch.object(e, "execute", execute):
            e.resume_unsent(run, self.tree())
            e.resume_unsent(run, self.tree())
            await asyncio.gather(*e.workers.values())
        self.assertEqual(sent, [key])
        e.workers.clear()
        e.resume_unsent(run | {"notes": ["new instruction"]}, self.tree())
        self.assertEqual(e.lookup("attempt", key)["status"], "interrupted")

    async def test_cross_field_assignment_reclassification_and_pinned_decision(self):
        e = self.engine
        e.strategy_update("r", fixtures.MAP)
        h = e.propose_hypothesis("r", "question", "why", "test", direction_id="priority")["id"]
        d = dict(id="move", direction="feedback", choose="compare", reason="compare across fields")
        self.change("v1", decisions=[d])
        tools = self.tools("coordinator", False)

        @asynccontextmanager
        async def opener(options, _events):
            async def run(prompt):
                self.assertIn("compare across fields", prompt)
                return NativeResult(text='{"submitted":"report","outcome":"done"}')
            yield SimpleNamespace(id="session", run=run)

        e.opener = opener
        with patch("eevee.research.engine.cli", return_value="fake"):
            trial = await self.tool(tools, "hypothesis_run", hypothesis_id=h, decision_id="move",
                                    decision_version="v1", deliverable="report")
            await e.workers[trial["id"]]
        self.assertEqual(e.lookup("attempt", trial["id"])["status"], "completed")
        self.assertEqual(e.state("r")["strategy"]["fields"][1]["effort"]["attempts"], 1)
        self.change("v2", decisions=[d | {"reason": "revised"}], placements=[dict(id=h, direction="pool"),
                    dict(id=trial["id"], direction="pool")])
        self.assertEqual(e.lookup("attempt", trial["id"])["reason"], d["reason"])
        with self.assertRaises(ValueError):
            e.run_hypothesis("r", h, decision_id="move", decision_version="v1")
        tree = self.tree()
        self.assertEqual(tree.node(h)["origin_id"], APPROACH)
        self.assertEqual(tree.node(h)["parent_id"], "r:approach:pool")
        self.assertIsNone(tree.attempts[0]["parent"])
        state = e.state("r")
        self.assertEqual(sum(f["effort"].get("attempts", 0) for f in state["strategy"]["fields"]), 1)
        self.assertEqual(state["exploration"]["overview"]["families"]["待ち行列理論"]["attempts"], 1)

    async def test_map_then_decision_then_dispatch_and_repeated_edits_without_work(self):
        e = self.engine
        run = self.tree().run | {"evaluation": None}
        e.put("run", run, "run.running")
        self.trial("old", status="completed", delivered="report")
        e.review_attempt("r", "old", "inconclusive", "limited scope")
        turns = []

        @asynccontextmanager
        async def opener(options, _events):
            async def respond(prompt):
                if "hypothesis_run" not in options.allowed_tools:
                    return NativeResult(text='{"submitted":"report","outcome":"checked"}')
                turns.append(prompt)
                if len(turns) == 1:
                    self.change("fields", fields=fixtures.MAP["fields"])
                elif len(turns) == 2:
                    self.change("choose", directions=fixtures.MAP["directions"],
                                decisions=[dict(id="plan", choose="inspect", direction="priority", reason="high load",
                                                citations=[dict(kind="page", id=APPROACH)])])
                elif len(turns) == 3:
                    e.delegate("r", "inspect", decision_id="plan", decision_version="choose", deliverable="report")
                else:
                    self.change("edit" + str(len(turns)), pages=[dict(node_id=OTHER, markdown=str(len(turns)))])
                return NativeResult()

            yield SimpleNamespace(id="session", run=respond)

        e.opener = opener
        with patch("eevee.research.engine.cli", return_value="fake"):
            await asyncio.wait_for(e.coordinate("r"), 5)
        state = e.state("r")
        self.assertEqual(state["run"]["status"], "incomplete", state["run"].get("error"))
        self.assertEqual(len(state["attempts"]), 2)
        trial = state["attempts"][-1]
        self.assertEqual(trial["status"], "completed")
        self.assertEqual(e.attempt_detail("r", trial["id"])["decision"]["references"],
                         [{"id": APPROACH, "kind": "page", "revision": "choose"}])
        self.assertFalse(state["strategy"]["decisions"][0]["changed_sources"])
        self.assertIn("previous turn left", turns[-1])

    async def test_legacy_page_uses_unknown_version_and_revised_review_remains_readable(self):
        e = self.engine
        self.trial("x", status="completed", report="first")
        e.put("hypothesis", dict(id="r", run_id="r", parent_id=None, hypothesis="Improve",
                                 synthesis=dict(summary="legacy", evidence=["x"], observed_count=1)),
              "hypothesis.summarized")
        old = e.state("r", "r")["wiki"]["page"]
        self.assertIsNone(old["citations"][0]["revision"])
        e.review_attempt("r", "x", "first", "limited")
        self.change("now", pages=[dict(node_id="r", markdown="current", evidence=["x"])])
        self.trial("x", status="completed", report="corrected")
        self.assertEqual(e.state("r")["wiki"]["changed"], ["r"])
        self.assertEqual(e.attempt_detail("r", "x")["review_history"][0]["finding"], "first")
        e.review_attempt("r", "x", "corrected", "limited")
        self.change("again", pages=[dict(node_id="r", markdown="new reading")])
        state = e.state("r", "r")
        self.assertFalse(state["wiki"]["changed"])
        self.assertEqual(state["wiki"]["page"]["legacy_summaries"][0]["summary"], "legacy")
