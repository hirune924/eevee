import asyncio
import json
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from eevee.agents.session import NativeResult
from eevee.research.engine import COORDINATOR, EXECUTOR_TOOLS, RunEngine
from eevee.research.prompts import coordinator_prompt
from eevee.research.strategy import independent_gap
from eevee.research.tree import HypothesisTree
from eevee.run_bridge import coordinator_server
from eevee.run_service import Service
from eevee.viewer.app import create_app


PLAN = {"question": "同行者による誤りを減らす", "mechanism": "同行者情報を除外する",
        "test": "効果を対照と比較", "conditions": "予測時のみ", "learning": "予測時の寄与を分離"}
DIRECTION = {"id": "peers", "question": "Can peers help?", "assumption": "Peer observations are reliable"}
DECISION = {"id": "contrast", "direction": "peers", "choose": "Compare stages", "alternative": "Retune threshold",
            "reason": "Errors survive threshold changes", "reconsider_when": "When both stages disagree"}
FIRST = {"change_id": "v1", "evidence_through": 0, "directions": [DIRECTION], "decisions": [DECISION]}
MAP = {
    "change_id": "map", "evidence_through": 0,
    "problem": "変動する負荷のもとで応答遅延の上位分位点を下げるオンライン最適化",
    "fields": [
        {"id": "queue", "name": "待ち行列理論", "relevance": "長い処理が後続を待たせる",
         "sources": ["実測した到着間隔と処理時間"]},
        {"id": "control", "name": "制御理論", "relevance": "負荷の変動に追従する",
         "open_question": "制御の遅れは許容できるか"},
        {"id": "cache", "name": "情報検索", "relevance": "類似要求の処理を再利用できるか"},
    ],
    "directions": [
        {"id": "priority", "question": "長い要求を分離できるか", "assumption": "処理時間を概算できる",
         "approach": {"field_id": "queue", "name": "優先度制御", "principle": "処理時間で順序を変える",
                      "practices": ["待ち時間に応じて優先度を上げる", "処理時間を予測する"]}},
        {"id": "pool", "question": "独立した系で混雑を防げるか", "assumption": "負荷には偏りがある",
         "approach": {"field_id": "queue", "name": "資源の分割", "principle": "負荷を分離する",
                      "practices": ["専有枠と共用枠を併用する"]}},
        {"id": "feedback", "question": "過負荷を避けられるか", "assumption": "流量を調節できる",
         "approach": {"field_id": "control", "name": "フィードバック制御", "principle": "観測から流量を決める",
                      "practices": ["急な変化を平滑化する"]}},
    ],
}


class SharedExperiments(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name) / "project"
        self.dir = self.project / ".eevee/service"
        self.dir.mkdir(parents=True)
        (self.project / "code").write_text("base")
        self.engine = RunEngine(self.project, self.dir, self.dir / "unused.sock")
        self.addAsyncCleanup(self.engine.close)
        engine = self.engine
        run = {"id": "r", "run_id": "r", "provider": "codex", "model": None, "goal": "Improve",
               "notes": [], "baseline": engine.artifacts.save(self.project), "status": "running",
               "evaluation": {"mode": "number", "direction": "maximize"}, "evaluation_contract_id": "main"}
        engine.store.create(run, "codex", "chat", "start")
        engine.agents["coordinator"] = "r"
        self.app = Service(engine).app()

    async def post(self, token, **body):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://eevee") as client:
            return await client.post("/v1/agent", headers={"Authorization": f"Bearer {token}"}, json=body)

    def tools(self, token, reader):
        async def send(endpoint, **params):
            self.assertEqual(endpoint, "/v1/agent")
            response = await self.post(token, **params)
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()
        return coordinator_server(SimpleNamespace(call=send), reader=reader)

    async def tool(self, tools, name, **arguments):
        content = await tools.call_tool(name, arguments)
        return json.loads(content[0].text)

    def trial(self, key, **updates):
        trial = {"id": key, "run_id": "r", "goal": key, "parent": None, "base": "hash", "status": "running",
                 "context": {"evaluation_contract_id": "main"}} | updates
        self.engine.put("attempt", trial, "attempt." + trial["status"])
        return self.engine.lookup("attempt", key)

    async def test_opening_turn_maps_problem_before_baseline_and_dispatch(self):
        engine = self.engine
        run = engine.lookup("run", "r") | {"baseline_observation": {"score": 8, "summary": "baseline details"}}
        engine.put("run", run, "run.running")
        turns = []

        @asynccontextmanager
        async def opener(options, _events):
            self.assertIn("hypothesis_propose", options.allowed_tools)

            async def respond(prompt):
                turns.append(prompt)
                if len(turns) == 1:
                    engine.strategy_update("r", MAP)
                    return NativeResult()
                return NativeResult(stop_reason="interrupted")

            yield SimpleNamespace(id="coordinator", run=respond)

        engine.opener = opener
        with patch("eevee.research.engine.cli", return_value="fake"):
            await asyncio.wait_for(engine.coordinate("r"), 5)
        state = engine.state("r")
        self.assertEqual(state["run"]["status"], "paused", state["run"].get("error"))
        self.assertFalse(state["attempts"])
        self.assertEqual(len(turns), 2)
        self.assertIn("Start from the problem", turns[0])
        self.assertNotIn("baseline details", turns[0])
        for text in ("baseline details", "待ち行列理論", "フィードバック制御", "hypothesis_propose(direction_id"):
            self.assertIn(text, turns[1])

    async def test_compare_respects_downstream_value_and_missing_estimates(self):
        tools = self.tools("coordinator", False)
        schemas = {tool.name: tool.inputSchema for tool in await tools.list_tools()}
        self.assertNotIn("expected_cost", schemas["hypothesis_propose"]["properties"])
        self.assertNotIn('"cost"', json.dumps(schemas["hypothesis_compare"]))
        keys = [self.engine.propose_hypothesis("r", name, "why", "test")["id"]
                for name in ("Tune queue", "Separate workloads", "Retune", "Unknown")]
        tune, split, retune, unknown = keys
        estimates = [dict(hypothesis_id=k, impact="medium", confidence="high",
                          basis="Compare the effect on latency") for k in keys]
        estimates[0].update(decision_value="low")
        estimates[1].update(decision_value="high", impact="low", confidence="medium",
                            basis="If contention explains stalls, isolate queues. Otherwise inspect service times.")
        estimates[2].update(decision_value="low", confidence="medium")
        result = await self.tool(tools, "hypothesis_compare", hypothesis_ids=keys, estimates=estimates)
        self.assertEqual(result["priority"]["preferred"], [tune, split, unknown])
        self.assertEqual(result["priority"]["stronger_alternatives"], {retune: [tune]})
        self.assertNotIn("dispatches_left", result["investment"])
        self.assertNotIn("decision_value", result["priority"]["estimates"][3])
        self.assertEqual(self.engine.store.list("attempt", "r"), [])

    async def test_coordinator_sees_pending_research_and_real_submissions_with_one_dispatch_left(self):
        e = self.engine
        run = e.lookup("run", "r") | {
            "completion_condition": "up to six", "max_attempts": 6, "notes": ["Prioritize reliability"],
            "evaluation": {"mode": "observations"}}
        e.put("run", run)
        e.strategy_update("r", MAP)
        self.trial("first", status="completed", base=run["baseline"], artifact="first-code", delivered="candidate",
                   direction_id="priority", report_sections={"method": "Changed scheduling, kept the same queue."},
                   observation={"outcome": "observed"})
        e.review_attempt("r", "first", "Still contended", "Only light workloads")
        tree = HypothesisTree(e.store, run)
        self.assertTrue(independent_gap(tree))
        self.trial("second", status="completed", base=run["baseline"], artifact="second-code", delivered="candidate",
                   direction_id="feedback", report_sections={"method": "Same queue, variable rate."})
        self.trial("report", status="completed", delivered="report", artifact="diagnostic-code", candidate_changed=True)
        self.trial("check", status="completed", delivered="candidate", artifact="other-code",
                   verification={"kind": "reproduction"})
        self.trial("scout", context={"purpose": "explore", "independent": True}, deliverable="auto")
        e.put("approval", {"id": "approval", "subject": "scout", "run_id": "r", "status": "pending",
                           "detail": {"command": "private-command"}})
        tools = self.tools("coordinator", False)
        result = await self.tool(tools, "hypothesis_compare")
        view = result["investment"]
        self.assertEqual(view["dispatches_left"], 1)
        self.assertEqual(view["awaiting_approval"], ["scout"])
        self.assertEqual(view["pending_research"], ["scout"])
        self.assertEqual(view["distinct_submissions"], 2)
        self.assertEqual(result["strategy"]["most_used_starts"], {"baseline": 2})
        self.assertEqual(e.state("r")["exploration"]["overview"]["changed_candidate_starts"], {"baseline": 2})
        self.assertEqual(view["from_baseline"], 2)
        self.assertEqual(view["independent_assignments_submitted"], 0)
        self.assertEqual(view["recent_submissions"][0]["finding"], "Still contended")
        self.assertIn("variable rate", view["recent_submissions"][1]["reported_method"])
        prompt = coordinator_prompt(run, [], tree=HypothesisTree(e.store, run), deciding=True)
        self.assertIn(json.dumps(view, ensure_ascii=False), prompt)
        self.assertIn("Prioritize reliability", prompt)
        self.assertNotIn("private-command", prompt)
        e.put("approval", e.lookup("approval", "approval") | {"status": "approve"})
        self.trial("scout", status="completed", context={"independent": True}, delivered="candidate",
                   artifact="independent", base=run["baseline"])
        updated = e.compare_hypotheses("r")["investment"]
        self.assertEqual(updated["independent_assignments_submitted"], 1)
        self.assertEqual(updated["awaiting_approval"], [])
        self.assertEqual(updated["pending_research"], [])
        self.assertEqual(updated["dispatches_left"], 1)

    async def test_map_is_the_tree_across_mcp_executor_viewer_and_resume(self):
        e = self.engine
        tools = self.tools("coordinator", False)
        await self.tool(tools, "strategy_update", change=MAP)
        state = await self.tool(tools, "tree_read")
        field = state["strategy"]["fields"][0]["branch_id"]
        approach = state["strategy"]["directions"][0]["branch_id"]
        self.assertEqual(state["hypotheses"][0]["problem"], MAP["problem"])
        self.assertEqual(e.compare_hypotheses("r")["hypotheses"], [])
        with self.assertRaises(ValueError):
            e.run_hypothesis("r", approach, "branch")
        node = await self.tool(tools, "hypothesis_propose", direction_id="priority", hypothesis="短い要求を先に",
                               rationale="待ち時間を抑える", test="再生ログで比較")
        child = await self.tool(tools, "hypothesis_propose", parent_id=node["id"], hypothesis="予測誤差への耐性",
                                rationale="推定値は不完全", test="誤差を加えて比較")
        self.assertEqual(node["parent_id"], approach)
        with self.assertRaises(ValueError):
            e.propose_hypothesis("r", "wrong", "reason", "test", node["id"], direction_id="feedback")
        compared = await self.tool(tools, "hypothesis_compare", parent_id=field)
        self.assertEqual([n["id"] for n in compared["hypotheses"]], [node["id"], child["id"]])
        self.assertTrue(any("情報検索" in m for m in compared["strategy"]["review_reasons"]))

        @asynccontextmanager
        async def opener(options, _events):
            async def execute(prompt):
                self.assertIn("待ち行列理論", prompt)
                self.assertIn("待ち時間に応じて優先度を上げる", prompt)
                return NativeResult(text=json.dumps({"submitted": "report", "outcome": "長い要求が滞留"}))
            yield SimpleNamespace(id="executor", run=execute)

        e.opener = opener
        with patch("eevee.research.engine.cli", return_value="fake"):
            task = await self.tool(tools, "hypothesis_run", hypothesis_id=child["id"], reason="test", deliverable="report")
            await e.workers[task["id"]]
        self.assertEqual(task["direction_id"], "priority")
        self.assertEqual(e.lookup("attempt", task["id"])["status"], "completed")
        await self.tool(tools, "hypothesis_summarize", hypothesis_id=field, summary="長い要求が滞留",
                        evidence=[task["id"]], open_question="上限を変えたらどうか")
        e.strategy_update("r", {"change_id": "revision", "previous": e.state("r")["strategy"]["version"], "evidence_through": 0,
                                "fields": [MAP["fields"][0] | {"name": "待ち行列とスケジューリング"}]})
        e.store.recover()
        tree = HypothesisTree(e.store, e.lookup("run", "r"))
        self.assertIn("長い要求が滞留", coordinator_prompt(tree.run, [], tree=tree, deciding=True))
        self.assertEqual(tree.direction(child["id"]), (approach, "priority"))
        self.assertEqual([n["id"] for n in tree.ancestors(child["id"])], [child["id"], node["id"], approach, field, "r"])
        self.assertEqual(tree.frontier(), {node["id"]: "pending"})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(self.project)),
                                     base_url="http://127.0.0.1") as viewer:
            model = (await viewer.get("/api/studies/r")).json()
        self.assertEqual(model["strategy"]["fields"][0]["effort"]["reports"], 1)
        self.assertEqual(model["strategy"]["directions"][0]["effort"]["reports"], 1)
        self.assertNotIn("attempts", model["strategy"]["fields"][1]["effort"])
        self.assertEqual(model["hypotheses"][1]["title"], "待ち行列とスケジューリング")
        self.assertEqual(model["hypotheses"][1]["knowledge"]["observed_count"], 1)

    async def test_legacy_links_direct_delegations_and_field_concentration(self):
        e = self.engine
        old = e.propose_hypothesis("r", "legacy", "evidence", "test")
        direction = MAP["directions"][0]
        with self.assertRaises(ValueError):
            e.strategy_update("r", MAP | {"fields": []})
        e.strategy_update("r", MAP | {"directions": [direction | {"hypotheses": [old["id"]]}, *MAP["directions"][1:]]})
        self.trial("a", status="completed", hypothesis_id=old["id"], executor_seconds=10)
        self.trial("b", status="completed", direction_id="pool", parent="a", executor_seconds=15)
        self.trial("common", status="completed", executor_seconds=8)
        tree = HypothesisTree(e.store, e.lookup("run", "r"))
        self.assertEqual(tree.approach("b")["direction_id"], "pool")
        self.assertEqual(tree.approach(old["id"])["direction_id"], "priority")
        self.assertEqual(list(tree.ancestors("common"))[1]["kind"], "shared")
        view = e.state("r")["strategy"]
        self.assertEqual(view["fields"][0]["effort"]["work_seconds"], 25)
        self.assertEqual(view["unassigned"]["work_seconds"], 8)
        gap = independent_gap(tree)
        self.assertTrue(gap)
        scope = {"fields": view["fields"]}
        self.trial("scout", status="completed", context={"purpose": "explore", "strategy": scope})
        self.assertIsNone(independent_gap(HypothesisTree(e.store, tree.run)))
        self.trial("scout", status="completed", request_id=gap)
        self.assertIsNone(independent_gap(HypothesisTree(e.store, tree.run)))
        self.trial("c", status="completed", direction_id="feedback", parent="a")
        self.assertEqual(e.state("r")["strategy"]["fields"][1]["effort"]["attempts"], 1)

    async def test_late_classification_preserves_synthesis_and_does_not_duplicate_evidence(self):
        e = self.engine
        e.strategy_update("r", MAP)
        node = e.propose_hypothesis("r", "診断", "偏りを調べる", "負荷別に集計")["id"]
        result = self.trial("diagnostic", status="completed", hypothesis_id=node, delivered="report")
        e.summarize_hypothesis("r", node, "短い要求の待ち時間が長い", ["diagnostic"])
        self.assertIn(node, [n["id"] for n in e.state("r")["hypotheses"]])
        self.assertEqual(e.lookup("hypothesis", node)["parent_id"], "r")
        change = {"previous": "map", "change_id": "attach", "evidence_through": result["observation_revision"],
                  "directions": [MAP["directions"][0] | {"hypotheses": [node]}]}
        e.strategy_update("r", change)
        tree = HypothesisTree(e.store, e.lookup("run", "r"))
        self.assertEqual(tree.approach(node)["direction_id"], "priority")
        self.assertEqual(tree.node(node)["synthesis"]["evidence"], ["diagnostic"])
        self.assertEqual(tree.view()[0]["knowledge"]["observed_count"], 1)
        self.assertEqual(e.state("r")["strategy"]["fields"][0]["effort"]["reports"], 1)

    async def test_parallel_mcp_proposals_and_independent_submission(self):
        engine = self.engine
        coordinator = self.tools("coordinator", False)
        self.assertEqual({tool.name for tool in await coordinator.list_tools()}, set(COORDINATOR))
        await self.tool(coordinator, "strategy_update", change=FIRST)
        gate = asyncio.Barrier(2)
        publications, clients, scores = {}, {}, []

        @asynccontextmanager
        async def opener(options, _events):
            key = Path(options.cwd).name
            token = options.mcp_stdio[-1]
            tools = self.tools(token, True)
            clients[key] = token
            self.assertEqual({tool.name for tool in await tools.list_tools()}, set(EXECUTOR_TOOLS))
            self.assertIn("experiment_plan", options.system)

            async def execute(prompt):
                self.assertNotIn("Can peers help?", prompt)
                await asyncio.wait_for(gate.wait(), 5)
                reply = await self.tool(tools, "experiment_plan", intent=PLAN)
                self.assertEqual(reply["strategy"]["directions"][0]["question"], "Can peers help?")
                publications[key] = reply
                await asyncio.wait_for(gate.wait(), 5)
                current = await self.tool(tools, "experiment_plans")
                self.assertEqual(current["matches"][0]["status"], "running")
                self.assertEqual(len(current["in_flight"]), 1)
                self.assertEqual({current["plan"]["first_publication"],
                                  current["in_flight"][0]["first_publication"]}, {1, 2})
                other = current["matches"][0]["attempt_id"]
                denied = await self.post(token, operation="experiment_plan", attempt_id=other, intent=PLAN)
                self.assertEqual(denied.status_code, 400)
                denied = await self.post(token, operation="strategy_update", change=FIRST)
                self.assertEqual(denied.status_code, 400)
                if current["plan"]["first_publication"] > current["in_flight"][0]["first_publication"]:
                    change = PLAN | {"conditions": "学習時のみ", "rationale": "予測時の変更と分けて比較"}
                    revision = await self.tool(tools, "experiment_plan", intent=change, previous_revision=1)
                    self.assertEqual(revision["plan"]["first_publication"], 2)
                    self.assertIn("conditions", revision["matches"][0]["different_fields"])
                await asyncio.wait_for(gate.wait(), 5)
                (Path(options.cwd) / "code").write_text(key)
                submission = "candidate" if reply["matches"] else "report"
                return NativeResult(text=json.dumps({"submitted": submission, "outcome": "diagnosed",
                                                     "proposals": ["Verify peer coverage"], "sources": ["local split"]}))

            yield SimpleNamespace(id=key, run=execute)

        async def measure(run, artifact, attempt_id):
            scores.append(attempt_id)
            return {"id": "obs", "outcome": "measured", "score": 7, "contract_id": "main"}

        engine.opener = opener
        engine.measure = measure
        args = dict(goal="Design your own method", reason="Contrast two views", purpose="explore",
                    decision_id="contrast", deliverable="auto")
        with patch("eevee.research.engine.cli", return_value="fake"):
            first = await self.tool(coordinator, "delegate", **args, request_id="A")
            second = await self.tool(coordinator, "delegate", **args, request_id="B")
            self.assertEqual(first["id"], (await self.tool(coordinator, "delegate", **args, request_id="A"))["id"])
            await asyncio.gather(*list(engine.workers.values()))
            self.assertEqual(first["id"], (await self.tool(coordinator, "delegate", **args, request_id="A"))["id"])
            with self.assertRaises(ValueError):
                engine.delegate("r", "different task", None, "retry", request_id="A")
            self.assertEqual(len(engine.store.list("attempt", "r")), 2)
        results = [engine.attempt_detail("r", row["id"]) for row in (first, second)]
        for item in results:
            self.assertEqual(item["status"], "completed", item.get("error"))
            self.assertEqual((await self.post(clients[item["id"]], operation="experiment_plans")).status_code, 400)
        self.assertEqual(sorted(len(p["matches"]) for p in publications.values()), [0, 1])
        self.assertEqual(sorted(len(t["plan_history"]) for t in results), [1, 2])
        self.assertEqual(scores, [t["id"] for t in results if t["delivered"] == "candidate"])
        self.assertEqual(len(scores), 1)
        state = await self.tool(coordinator, "tree_read")
        self.assertCountEqual([n["status"] for n in state["hypotheses"]], ["root", "reported", "tested"])
        effort = state["strategy"]["directions"][0]["effort"]
        self.assertEqual((effort["evaluated"], effort["reports"]), (1, 1))
        self.assertEqual(len(state["strategy"]["unconsidered"]), 2)
        self.assertFalse((await self.tool(coordinator, "experiment_plans"))["in_flight"])
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(self.project)),
                                     base_url="http://127.0.0.1") as viewer:
            model = (await viewer.get("/api/studies/r")).json()
            self.assertEqual(model["strategy"]["version"], "v1")
            self.assertCountEqual([t["plan"]["revision"] for t in model["attempts"]], [1, 2])

    async def test_overlap_is_advisory_versioned_and_scoped(self):
        engine = self.engine
        self.trial("past")
        self.trial("other", run_id="elsewhere")
        self.trial("new")
        self.trial("unrelated", goal="Use novel architecture")
        engine.publish_plan("r", "past", PLAN)
        self.trial("past", status="completed", observation={"outcome": "measured", "score": 12})
        engine.review_attempt("r", "past", "Improved", "Possible bug", "Check training stage")
        changed = PLAN | {"question": "別の仮説", "mechanism": "同行者情報を除外", "test": "条件を入れ替える",
                          "conditions": "学習時のみ", "learning": "係数の違いを確認"}
        response = engine.publish_plan("r", "new", changed)
        self.assertEqual(response["total_matches"], 1)
        match = response["matches"][0]
        self.assertIn("mechanism", match["similar_fields"])
        self.assertEqual((match["finding"], match["score"]), ("Improved", 12))
        self.assertEqual(engine.publish_plan("r", "new", changed)["plan"]["revision"], 1)
        self.assertEqual(len(engine.store.list("experiment_plan", "r")), 2)
        with self.assertRaises(ValueError):
            engine.publish_plan("r", "new", PLAN)
        with self.assertRaises(ValueError):
            engine.experiment_plans("r", "other")
        with self.assertRaises(ValueError):
            engine.publish_plan("r", "past", PLAN)
        with self.assertRaises(ValueError):
            engine.publish_plan("r", "new", PLAN | {"mechanism": " "}, 1)
        engine.publish_plan("r", "new", PLAN | {"rationale": "Intentional replication"}, 1)
        engine.store.recover()
        board = engine.experiment_plans("r", "new", include_history=True)
        self.assertFalse(board["in_flight"])
        self.assertEqual(len(board["history"]), 2)
        self.assertEqual(board["plan"]["intent"]["rationale"], "Intentional replication")
        with self.assertRaises(ValueError):
            engine.publish_plan("r", "new", PLAN, 2)

    async def test_identical_artifact_different_plans_are_measured_separately(self):
        engine = self.engine
        run = engine.lookup("run", "r")
        run["evaluation"]["reuse_identical"] = True
        engine.put("run", run, "run.running")
        scores = []
        submissions = iter([(PLAN, "candidate"), (PLAN | {"conditions": "学習時のみ"}, "candidate"),
                            (PLAN, "candidate"), (PLAN, "unknown")])

        @asynccontextmanager
        async def opener(options, _events):
            key = Path(options.cwd).name
            intent, submitted = next(submissions)

            async def execute(_prompt):
                engine.publish_plan("r", key, intent)
                (Path(options.cwd) / "code").write_text("identical")
                return NativeResult(text=json.dumps({"submitted": submitted, "outcome": "done"}))

            yield SimpleNamespace(id=key, run=execute)

        async def measure(_run, _artifact, key):
            scores.append(key)
            return {"outcome": "measured", "score": 3}

        engine.opener, engine.measure = opener, measure
        with patch("eevee.research.engine.cli", return_value="fake"):
            for _ in range(4):
                trial = engine.delegate("r", "one question", None, "contrast", deliverable="auto")
                await engine.workers[trial["id"]]
        state = engine.state("r")
        a, b, c, d = state["attempts"]
        self.assertEqual(scores, [a["id"], b["id"]])
        self.assertEqual(c["observation"]["reused_from"]["attempt_id"], a["id"])
        self.assertEqual(d["delivered"], "unconfirmed")
        self.assertNotIn("observation", d)
        self.assertEqual(state["strategy"]["unassigned"]["unresolved"], 1)

    async def test_actual_method_remains_searchable_after_a_pivot(self):
        self.trial("pivot")
        self.engine.publish_plan("r", "pivot", PLAN)
        method = "hierarchical forecasting with calendar effects"
        self.trial("pivot", status="completed", report_sections={"method": method, "outcome": "less bias"})
        self.trial("query")
        board = self.engine.publish_plan("r", "query", {"question": "trend", "mechanism": method,
                                                      "test": "weekly", "learning": "seasonality"})
        match, = board["matches"]
        self.assertEqual(match["actual_method"], method)
        self.assertEqual(match["intent"]["mechanism"], PLAN["mechanism"])

    async def test_legacy_failure_and_paging(self):
        for i in range(14):
            self.trial(str(i), goal="different procedural details", status="failed", error="bad split",
                       title="同行者情報の効果を調べる")
        self.trial("own", title="同行者情報の効果を再検証")
        engine = self.engine
        page = engine.publish_plan("r", "own", PLAN)
        self.assertEqual(page["total_matches"], 14)
        self.assertEqual(page["matches"][0]["finding"], "bad split")
        self.assertEqual(page["matches"][0]["revision"], 0)
        rest = engine.experiment_plans("r", "own", offset=page["next_offset"])
        self.assertIsNone(rest["next_offset"])
        self.assertCountEqual([m["attempt_id"] for m in page["matches"] + rest["matches"]],
                              [str(i) for i in range(14)])

    async def test_independent_investigation_after_shared_assumption(self):
        engine = self.engine
        run = engine.lookup("run", "r") | {"evaluation": None}
        engine.put("run", run, "run.running")
        engine.strategy_update("r", FIRST)
        tree = HypothesisTree(engine.store, run)
        gap = independent_gap(tree)
        self.assertTrue(gap)
        self.assertIn("independent", [row["kind"] for row in engine.compare_hypotheses("r")["options"]["items"]])
        self.assertIsNone(independent_gap(HypothesisTree(engine.store, run | {"completion_condition": "one test"})))
        self.assertIsNone(independent_gap(HypothesisTree(engine.store, run | {"status": "pausing"})))
        turns = []

        @asynccontextmanager
        async def opener(options, _events):
            key = Path(options.cwd).name

            async def execute(prompt):
                if key == "coordinator":
                    turns.append(prompt)
                    if len(turns) == 1:
                        engine.delegate("r", "Check peer context", None, "Baseline", decision_id="contrast")
                    if len(turns) == 3:
                        return NativeResult(stop_reason="interrupted")
                    return NativeResult()
                engine.publish_plan("r", key, PLAN)
                return NativeResult(text=json.dumps({"submitted": "report", "outcome": "Checked",
                                                     "proposals": ["Try removing peer links"]}))

            yield SimpleNamespace(id=key, run=execute)

        engine.opener = opener
        with patch("eevee.research.engine.cli", return_value="fake"):
            await asyncio.wait_for(engine.coordinate("r"), 5)
        state = engine.state("r")
        self.assertEqual(state["run"]["status"], "paused", state["run"].get("error"))
        self.assertEqual(len(state["attempts"]), 1)
        self.assertIn("Try removing peer links", turns[-1])
        self.assertIn("one assumption", turns[-1])
        self.assertEqual(independent_gap(HypothesisTree(engine.store, run)), gap)
        self.assertFalse(engine.workers)

    async def test_strategy_changes_are_causal_and_recoverable(self):
        e = self.engine
        first = e.strategy_update("r", FIRST)
        self.assertEqual(e.strategy_update("r", FIRST), first)
        self.trial("ongoing")
        self.trial("elsewhere", run_id="not-r", status="completed")
        next_change = {"change_id": "v2", "previous": "v1", "evidence_through": 0,
                       "decisions": [DECISION | {"depends_on": ["ongoing"]}]}
        with self.assertRaises(ValueError):
            e.strategy_update("r", next_change | {"previous": None})
        with self.assertRaises(ValueError):
            e.strategy_update("r", next_change | {"decisions": [DECISION | {"evidence": ["ongoing"]}]})
        with self.assertRaises(ValueError):
            e.strategy_update("r", next_change | {"decisions": [DECISION | {"depends_on": ["elsewhere"]}]})
        e.strategy_update("r", next_change)
        trial = self.trial("ongoing", status="completed", report_sections={"proposals": ["Consider new inputs"]})
        with self.assertRaises(ValueError):
            e.strategy_update("r", next_change | {"previous": "v2", "change_id": "v3",
                                                  "decisions": [DECISION | {"evidence": ["ongoing"]}]})
        state = e.state("r")["strategy"]
        self.assertEqual(state["decisions"][0]["new_results"], ["ongoing"])
        tree = HypothesisTree(e.store, e.lookup("run", "r"))
        prompt = coordinator_prompt(tree.run, [], tree=tree, deciding=True)
        self.assertIn("Consider new inputs", prompt)
        self.assertIn("When both stages disagree", prompt)
        pending = state["unconsidered"][0]
        change = next_change | {"previous": "v2", "change_id": "v3", "evidence_through": trial["observation_revision"],
                                "decisions": [DECISION | {"proposals": [pending["id"]], "disposition": "defer"}]}
        e.strategy_update("r", change)
        self.assertFalse(e.state("r")["strategy"]["unconsidered"])
        self.assertEqual(len(e.state("r")["strategy"]["history"]), 3)
        self.assertEqual(e.state("r")["strategy"]["decisions"][0]["disposition"], "defer")
