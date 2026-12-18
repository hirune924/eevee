import asyncio
import json
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch

import httpx

import test_experiment_plans as fixtures
from eevee.agents.codex import CodexSession
from eevee.agents.session import NativeResult, Usage
from eevee.research.context import DecisionFeed
from eevee.research.prompts import coordinator_prompt, executor_prompt
from eevee.research.tree import HypothesisTree
from eevee.research.usage import study_usage
from eevee.viewer.app import create_app


class ResearchDelivery(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.SharedExperiments.setUp
    trial = fixtures.SharedExperiments.trial
    post = fixtures.SharedExperiments.post
    tools = fixtures.SharedExperiments.tools
    tool = fixtures.SharedExperiments.tool

    def tree(self):
        return HypothesisTree(self.engine.store, self.engine.lookup("run", "r"))

    async def test_paged_reads_preserve_every_choice_and_rank_across_pages(self):
        e = self.engine
        e.strategy_update("r", fixtures.MAP)
        tools = self.tools("coordinator", False)
        keys = [e.propose_hypothesis("r", f"idea {i}", f"rationale {i}", f"test {i}",
                                     direction_id="pool" if i == 30 else "priority")["id"] for i in range(31)]
        for i in range(17):
            self.trial(f"result-{i}", status="completed", delivered="report",
                       report_sections={"proposals": [f"next-{i}"]})
        full = await self.tool(tools, "tree_read", detail=True)
        cursor = 0
        collected = {"hypotheses": [], "attempts": [], "index": []}
        while cursor is not None:
            page = await self.tool(tools, "tree_read", offset=cursor)
            self.assertEqual(page["strategy"]["proposal_count"], 17)
            self.assertIn("情報検索", str(page["strategy"]["fields"]))
            for name in ("hypotheses", "attempts"):
                collected[name].extend(item["id"] for item in page[name])
            collected["index"].extend(item["id"] for item in page["wiki"]["index"])
            cursor = page["next_offset"]
        for name, ids in collected.items():
            source = full["wiki"] if name == "index" else full
            self.assertEqual(ids, [row["id"] for row in source[name]])
        with self.assertRaises(ValueError):
            e.agent_view("r", offset=-1)
        cursor, candidates, proposals = 0, [], []
        while cursor is not None:
            page = await self.tool(tools, "hypothesis_compare", offset=cursor)
            candidates.extend(row["id"] for row in page["hypotheses"])
            proposals.extend(row["proposal"] for row in page["options"]["items"] if row["kind"] == "proposal")
            cursor = page["options"]["next_offset"]
        self.assertCountEqual(candidates, keys)
        self.assertCountEqual(proposals, [f"next-{i}" for i in range(17)])
        estimates = [dict(hypothesis_id=key, impact=impact, confidence="high", basis="test")
                     for key, impact in ((keys[0], "medium"), (keys[-1], "high"))]
        ranked = await self.tool(tools, "hypothesis_compare", estimates=estimates)
        self.assertEqual(ranked["priority"]["preferred"], [keys[-1]])
        self.assertEqual(ranked["priority"]["stronger_alternatives"], {keys[0]: [keys[-1]]})
        self.assertIn(keys[-1], [n["id"] for n in ranked["hypotheses"]])
        focus = await self.tool(tools, "hypothesis_compare", hypothesis_ids=[keys[-1]])
        self.assertEqual(focus["hypotheses"][0]["rationale"], "rationale 30")
        self.assertEqual(focus["hypotheses"][0]["test"], "test 30")

    async def test_shared_evidence_once_with_original_results_and_failure_retrieval(self):
        e = self.engine
        tools = self.tools("coordinator", False)
        self.trial("retry", status="failed", error="memory exhausted", context={"details": "full assignment"})
        self.trial("trial", status="completed", report="long original report",
                   observation={"outcome": "observed", "metrics": {"p99": 42},
                                "checks": {"correctness": {"status": "passed", "evidence": "original trace"}}})
        e.review_attempt("r", "trial", "improved after splitting", "only measured at night", "test peak hours")
        keys = [e.propose_hypothesis("r", title, "why", "method", based_on=["trial"],
                                     conflicts_with=["retry"])["id"] for title in ("first", "second")]
        lean = await self.tool(tools, "hypothesis_compare")
        self.assertEqual(str(lean["related_attempts"]).count("only measured at night"), 1)
        self.assertIn("retry", lean["related_attempts"])
        for key in keys:
            rows = lean["related_attempts"][key]
            self.assertCountEqual([a["attempt_id"] for a in rows], ["trial", "retry"])
        self.assertIn("memory exhausted", str(lean["related_attempts"]))
        index = await self.tool(tools, "hypothesis_evidence", limit=1)
        self.assertEqual(index["observations"][0]["metrics"], {"p99": 42})
        self.assertEqual(index["observations"][0]["checks"], {"correctness": "passed"})
        self.assertNotIn("original trace", str(index))
        self.assertIn("original trace", str(await self.tool(tools, "hypothesis_evidence", detail=True)))
        older = await self.tool(tools, "hypothesis_evidence", before=index["before"])
        self.assertEqual(older["observations"][0]["attempt_id"], "retry")
        self.assertIn("full assignment", str(await self.tool(tools, "hypothesis_evidence", attempt_id="retry")))
        self.assertEqual((await self.tool(tools, "tree_read", view="live"))["unreviewed"], ["retry"])

    async def test_live_and_overview_do_not_replay_a_long_archive(self):
        e = self.engine
        tools = self.tools("coordinator", False)
        e.strategy_update("r", fixtures.MAP)
        self.trial("active", title="検証中")
        e.publish_plan("r", "active", fixtures.PLAN)
        self.trial("remaining", status="failed", error="broken")
        e.put("approval", {"id": "pending", "subject": "active", "run_id": "r", "status": "pending",
                           "detail": {"command": "not for readers"}})
        sizes = []
        for i in range(120):
            trial = self.trial(f"done-{i}", status="completed", report="archive detail" * 100)
            e.review_attempt("r", trial["id"], "found", "test again")
            if i in (19, 119):
                sizes.append(len(json.dumps(e.agent_view("r"), ensure_ascii=False)))
        self.assertLess(sizes[1], sizes[0] * 1.1)
        current = await self.tool(tools, "tree_read", view="live")
        self.assertEqual(current["active"][0]["plan_revision"], 1)
        self.assertEqual(current["unreviewed"], ["remaining"])
        self.assertEqual(current["awaiting_approval"], ["active"])
        self.assertEqual(current["last_observation"]["id"], "done-119")
        self.assertNotIn("archive detail", str(current))
        self.assertNotIn("not for readers", str(current))
        self.assertNotIn("archive detail", str(e.agent_view("r")))
        self.assertIn("archive detail", str(e.agent_view("r", detail=True)))

    def test_directions_checkpoint_and_review_survive_refresh_without_replaying_plans(self):
        e = self.engine
        run = self.tree().run | {"notes": ["最初の制約"], "checkpoint": {"report": "interim findings"}}
        e.put("run", run)
        e.strategy_update("r", fixtures.MAP)
        self.trial("checked", status="completed", screening_plan="verbose setup" * 500)
        e.review_attempt("r", "checked", "improved", "uncertain setup", "try jointly")
        feed = DecisionFeed()

        def render(cursor):
            tree = self.tree()
            return coordinator_prompt(tree.run, tree.attempts, tree=tree, deciding=True, feed=cursor)

        first = render(feed)
        self.assertIn("最初の制約", first)
        self.assertIn("interim findings", first)
        self.assertNotIn("verbose setup", first)
        self.assertIn("uncertain setup", first)
        e.put("run", run | {"notes": ["最初の制約", "追加の条件"]})
        delta = render(feed)
        self.assertIn("追加の条件", delta)
        self.assertNotIn("最初の制約", delta)
        self.assertNotIn("interim findings", delta)
        restored = render(DecisionFeed())
        for term in ("最初の制約", "追加の条件", "interim findings", "uncertain setup", "try jointly"):
            self.assertIn(term, restored)
        self.assertIn("verbose setup", e.attempt_detail("r", "checked")["screening_plan"])

    def test_changes_do_not_lose_a_branch_or_an_outstanding_question(self):
        e = self.engine
        e.strategy_update("r", fixtures.MAP)
        feed = DecisionFeed()

        def prompt(observations=()):
            tree = self.tree()
            return coordinator_prompt(tree.run, observations, tree=tree, deciding=True, feed=feed)

        self.trial("working", title="重い処理だけ別に送る")
        first = prompt()
        self.assertIn("処理時間を概算できる", first)
        steady = prompt()
        self.assertLess(len(steady), len(first))
        self.assertNotIn("処理時間を概算できる", steady)
        for field in fixtures.MAP["fields"]:
            self.assertIn(field["name"], steady)
        for direction in fixtures.MAP["directions"]:
            self.assertIn(direction["approach"]["name"], steady)
        self.assertIn("情報検索", steady)
        e.publish_plan("r", "working", fixtures.PLAN)
        self.assertIn(fixtures.PLAN["mechanism"], prompt())
        failed = self.trial("working", status="failed", error="service failed",
                            report_sections={"proposals": ["再現条件を調べる"]})
        e.put("run", self.tree().run | {"notes": ["夜間の遅延を重視する"]})
        fresh = prompt([failed])
        for term in ("再現条件を調べる", "service failed", "夜間の遅延を重視する", '"current_ids": []'):
            self.assertIn(term, fresh)
        self.assertIn("再現条件を調べる", prompt())
        self.assertIn("処理時間を概算できる", coordinator_prompt(
            self.tree().run, [], tree=self.tree(), deciding=True, feed=DecisionFeed()))
        self.assertIn("処理時間を概算できる", str(e.agent_view("r", view="decision")))

    def test_changes_beyond_the_first_page_reach_the_next_prompt(self):
        e = self.engine
        extras = [dict(id=f"d-{i}", assumption="初期仮定", question=f"問い{i}",
                       approach=dict(field_id="queue", name=f"別の解法{i}", principle=f"原理{i}"))
                  for i in range(10)]
        e.strategy_update("r", fixtures.MAP | {"directions": fixtures.MAP["directions"] + extras})
        for i in range(14):
            e.propose_hypothesis("r", f"initial-{i}", "why", "how", direction_id="priority")
        feed = DecisionFeed()

        def render():
            tree = self.tree()
            return coordinator_prompt(tree.run, [], tree=tree, deciding=True, feed=feed)

        self.assertIn('["d-9", "別の解法9", 0]', render())
        e.strategy_update("r", dict(change_id="updated", previous="map", evidence_through=0,
                                     directions=[extras[-1] | {"assumption": "修正した仮定"}]))
        h = e.propose_hypothesis("r", "後から出た仮説", "why", "how", direction_id="d-9")
        delta = render()
        for term in ("修正した仮定", "後から出た仮説", h["id"]):
            self.assertIn(term, delta)
        self.assertNotIn("initial-0", delta)
        self.trial("tail", direction_id="d-9", hypothesis_id=h["id"])
        started = render()
        self.assertIn('["d-9", "別の解法9", 1]', started)
        self.assertIn(f'"{h["id"]}": null', started)
        self.assertNotIn("後から出た仮説", render())
        feed.after_compaction()
        e.strategy_update("r", dict(change_id="later", previous="updated", evidence_through=0,
                                     directions=[extras[-1] | {"assumption": "圧縮中に変更した仮定"}]))
        e.propose_hypothesis("r", "圧縮中に加わった仮説", "why", "how", direction_id="d-9")
        restored = render()
        for term in ("圧縮中に変更した仮定", "圧縮中に加わった仮説"):
            self.assertIn(term, restored)
        self.assertNotIn("圧縮中に", render())

    async def test_late_failed_checks_and_original_metrics_are_retrievable(self):
        checks = {f"check{i}": {"status": "passed", "evidence": "normal"} for i in range(22)}
        checks["outlier"] = {"status": "failed", "evidence": "failure on large batch"}
        metrics = {f"size{i}": i for i in range(30)}
        item = self.trial("mixed", status="completed",
                          observation={"outcome": "observed", "metrics": metrics, "checks": checks})
        tree = self.tree()
        prompt = coordinator_prompt(tree.run, [item], tree=tree, deciding=True, feed=DecisionFeed())
        self.assertIn("failure on large batch", prompt)
        self.assertIn('"metric_count": 30', prompt)
        self.assertIn('"abbreviated_check_evidence": true', prompt)
        tools = self.tools("coordinator", False)
        raw = (await self.tool(tools, "hypothesis_evidence", attempt_id="mixed"))["attempt"]["observation"]
        self.assertEqual(raw["checks"], checks)
        self.assertEqual(raw["metrics"], metrics)

    async def test_compaction_refreshes_the_entire_next_decision(self):
        e = self.engine
        e.strategy_update("r", fixtures.MAP)
        prompts = []

        @asynccontextmanager
        async def opener(options, events):
            async def run(prompt):
                prompts.append(prompt)
                if len(prompts) == 1:
                    e.propose_hypothesis("r", "新しい問い", "背景", "確認方法")
                    return NativeResult(context_compacted=True)
                return NativeResult(stop_reason="interrupted")
            yield SimpleNamespace(id="abc", run=run)

        e.opener = opener
        with patch("eevee.research.engine.cli", return_value="fake"):
            await e.coordinate("r")
        self.assertEqual(len(prompts), 2)
        self.assertIn("処理時間を概算できる", prompts[-1])
        self.assertIn("新しい問い", prompts[-1])
        self.assertNotIn("Strategy changes:", prompts[-1])

    async def test_map_brief_reaches_both_roles_and_preserves_evidence(self):
        e = self.engine
        e.strategy_update("r", fixtures.MAP)
        tools = self.tools("coordinator", False)
        key = "r:approach:priority"
        first = "短い仕事を先に処理すると混雑時に限り待ち時間が減った。"
        body = "負荷の低い時間帯では差がなく、長い処理は遅れた。"
        self.trial("a", status="completed", context={"full": "original instructions"},
                   direction_id="priority", report="full report")
        version = self.tree().attempts[0]["observation_revision"]
        e.strategy_update("r", dict(change_id="edit", previous="map", evidence_through=version,
                                     pages=[dict(node_id=key, takeaway=first, markdown=body, evidence=["a"])]))
        index = (await self.tool(tools, "tree_read", view="wiki"))["wiki"]
        self.assertEqual(next(p for p in index["index"] if p["id"] == key)["description"], first)
        view = await self.tool(tools, "tree_read", view="wiki", hypothesis_id=key)
        self.assertNotIn("index", view["wiki"])
        self.assertEqual(view["wiki"]["page"]["markdown"], body)
        choice = await self.tool(tools, "tree_read", view="decision")
        self.assertEqual(choice["strategy"]["page_findings"][key], first)
        h = e.propose_hypothesis("r", "短い処理をまとめる", "背景", "待ち時間を比較", direction_id="priority")
        context = e.executor_context(self.tree().run, self.tree(), dict(
            hypothesis_id=h["id"], parent=None, based_on=[], base="x", direction_id="priority"), None)
        self.assertIn(first, [i["summary"] for i in context["interpretations"]])
        brief = await self.tool(tools, "attempt_wait", attempt_id="a")
        self.assertNotIn("context", brief)
        self.assertEqual(brief["report"], "full report")
        full = await self.tool(tools, "hypothesis_evidence", attempt_id="a")
        self.assertEqual(full["attempt"]["context"]["full"], "original instructions")
        lean = await self.tool(tools, "hypothesis_compare")
        rich = await self.tool(tools, "hypothesis_compare", detail=True)
        for field in ("options", "hypotheses", "related_attempts", "priority", "investment", "overlap_hints"):
            self.assertEqual(lean[field], rich[field])
        self.assertEqual(rich["strategy"]["page_findings"][key], first)
        e.strategy_update("r", dict(change_id="rewrite", previous="edit", evidence_through=version,
                                     pages=[dict(node_id=key, markdown="再検証で差が消えた。")]))
        current = e.agent_view("r", key, view="wiki", detail=True)["wiki"]["page"]
        self.assertIsNone(current["takeaway"])
        self.assertEqual(current["history"][-2]["page"]["takeaway"], first)
        self.assertEqual(e.agent_view("r", view="decision")["strategy"]["page_findings"][key], "再検証で差が消えた。")
        e.strategy_update("r", dict(change_id="legacy", previous="rewrite", evidence_through=version,
                                     pages=[dict(node_id=key, markdown="再検証で差が消えた。\n\n夜間だけ改善した。")]))
        old = e.agent_view("r", key, view="wiki")["wiki"]["page"]
        self.assertEqual(old["latest_addition"], "夜間だけ改善した。")
        self.assertTrue(old["markdown"].startswith("再検証で差が消えた。"))
        self.assertEqual(e.agent_view("r", view="decision")["strategy"]["page_findings"][key], "夜間だけ改善した。")

    async def test_repeated_alerts_and_full_list_remain_available(self):
        e = self.engine
        e.strategy_update("r", fixtures.MAP)
        self.trial("x")
        e.strategy_update("r", dict(change_id="pending", previous="map", evidence_through=0, decisions=[
            dict(id=f"watch-{i}", direction="priority", choose="compare", reason="why", depends_on=["x"])
            for i in range(9)]))
        self.trial("x", status="completed", report_sections={"proposals": [f"new-{i}" for i in range(20)]})
        tools = self.tools("coordinator", False)
        feed = DecisionFeed()
        for _ in range(2):
            prompt = coordinator_prompt(self.tree().run, [], tree=self.tree(), deciding=True, feed=feed)
            for i in range(9):
                self.assertIn(f"watch-{i}", prompt)
        live = await self.tool(tools, "tree_read", view="decision")
        self.assertEqual(len(live["strategy"]["unconsidered"]), 20)
        self.assertEqual(len((await self.tool(tools, "hypothesis_compare"))["strategy"]["decisions"]), 9)

    def test_executor_shared_prefix_preserves_every_assignment_field(self):
        common = dict(objective="改善", user_directions=["夜間"], evaluation={"command": "test"}, baseline={"score": 0})
        def prompt(name):
            ctx = {"starting_artifact": name, **common, "evidence": [{"id": name}]}
            text = executor_prompt(dict(goal=name, context=ctx))
            shared, goal = text.split("\n\n## Eevee assignment\n", 1)
            self.assertEqual(goal, name)
            self.assertEqual(json.loads(shared.split("\n", 1)[1]), ctx)
            return shared.split('"starting_artifact"')[0]
        self.assertEqual(prompt("a"), prompt("b"))

    async def test_token_reports_survive_resume_interrupt_and_viewer_refresh(self):
        e, run = self.engine, self.tree().run
        queue = asyncio.Queue()

        async def rpc(method, params):
            return {"turn": {"id": "turn"}}

        @asynccontextmanager
        async def opener(options, events):
            if "hypothesis_run" in options.allowed_tools:
                yield CodexSession(SimpleNamespace(call=rpc, notifications=queue), "private-thread", None, events)
            else:
                async def run_task(prompt):
                    return NativeResult(usage=Usage(12, 5, 6, 7))
                yield SimpleNamespace(id="worker", run=run_task)

        e.opener = opener
        self.trial("one")
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(self.project)),
                                   base_url="http://127.0.0.1")
        with patch("eevee.research.engine.cli", return_value="fake"):
            async with client:
                for total in [100, 150]:
                    async with e.session(run, self.project, "coordinator", resume_id="private-thread") as session:
                        initial = await client.get("/api/studies/r")
                        if total == 100:
                            self.assertIsNone(initial.json()["usage"])
                        event = dict(threadId="private-thread", turnId="turn")
                        for _ in range(2):
                            queue.put_nowait(("thread/tokenUsage/updated", event | {"tokenUsage": {"total": {
                                "inputTokens": total, "cachedInputTokens": 50, "outputTokens": 10}}}))
                        queue.put_nowait(("thread/compacted", event))
                        queue.put_nowait(("turn/completed", event | {"turn": {"id": "turn", "status": "interrupted"}}))
                        result = await session.run("go")
                        self.assertTrue(result.context_compacted)
                        latest = await client.get("/api/studies/r", headers={"If-None-Match": initial.headers["etag"]})
                        self.assertEqual(latest.status_code, 200)
                        self.assertNotIn("private-thread", str(latest.json()["usage"]))
                        self.assertEqual(latest.json()["usage"]["coordinator"]["input_tokens"], total - 50)
            async with e.session(run, self.project, "executor", "one") as session:
                await session.run("first")
                await session.run("second")
        totals = study_usage(e.store, "r")
        self.assertEqual(totals["total"], dict(input_tokens=124, cache_read_tokens=62,
                                               output_tokens=20, cache_creation_tokens=14))
        self.assertEqual(totals["executor"], totals["attempts"]["one"])
        self.assertEqual(len(e.store.list("agent_usage", "r")), 2)
