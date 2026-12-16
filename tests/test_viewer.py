import json
import re
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import httpx

from eevee.evaluation.artifacts import Snapshots
from eevee.research.store import RunStore
from eevee.viewer.app import create_app


class ViewerTests(unittest.IsolatedAsyncioTestCase):
    def project(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        return Path(folder.name)

    def client(self, project, **options):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(project, **options)),
                                 base_url="http://127.0.0.1")

    async def test_empty_view_does_not_create_research_state_and_rejects_nonlocal_host(self):
        project = self.project()
        async with self.client(project) as client:
            home = await client.get("/")
            self.assertIn("Eevee Research Viewer", home.text)
            self.assertIn('lang="en"', home.text)
            self.assertNotIn("{{", home.text)
            self.assertNotRegex(home.text, "[ぁ-んァ-ン一-龯]")
            self.assertIn("frame-ancestors 'none'", home.headers["content-security-policy"])
            self.assertEqual((await client.get("/viewer.js")).status_code, 200)
            self.assertEqual((await client.get("/api/studies")).json()["studies"], [])
            self.assertEqual((await client.get("/api/studies/absent")).status_code, 404)
            self.assertEqual((await client.get("/api/studies", headers={"Host": "example.test"})).status_code, 400)
        self.assertFalse((project / ".eevee").exists())

    async def test_japanese_viewer_translates_static_labels_and_errors(self):
        async with self.client(self.project(), language="ja") as client:
            home = (await client.get("/")).text
            self.assertIn('lang="ja"', home)
            self.assertIn("Eevee 研究ビューアー", home)
            self.assertIn("仮説木", home)
            self.assertNotIn("{{", home)
            self.assertIn("見つかりません", (await client.get("/api/studies/absent")).json()["error"])
            catalog = (await client.get("/ja.json")).json()
            for path in ("/viewer.js", "/wiki.js"):
                source = (await client.get(path)).text
                keys = re.findall(r'\bt\(("(?:[^"\\]|\\.)*")', source)
                self.assertTrue(keys)
                self.assertFalse({json.loads(k) for k in keys} - catalog.keys())
            for key, message in catalog.items():
                self.assertCountEqual(re.findall(r"\{\d+\}", key), re.findall(r"\{\d+\}", message))

    async def test_view_updates_while_writer_is_open_and_reads_saved_diff(self):
        project = self.project()
        service = project / ".eevee/service"
        service.mkdir(parents=True)
        baseline_file = project / "candidate.txt"
        baseline_file.write_text("original\n")
        snapshots = Snapshots(service / "artifacts")
        baseline = snapshots.save(project)
        baseline_file.write_text("starting point\n")
        parent = snapshots.save(project)
        baseline_file.write_text("new result\n")
        artifact = snapshots.save(project)
        store = RunStore(service / "runs.sqlite3")
        self.addCleanup(store.db.close)
        run = {"id": "current", "run_id": "current", "goal": "Lower error", "status": "running", "provider": "codex",
               "baseline": baseline, "evaluation": {"direction": "minimize", "metric": "MAE"},
               "baseline_observation": {"score": 10}}
        store.create(run, "codex", "interface-session", "start")
        store.put("run", run | {"id": "other", "run_id": "other", "status": "completed", "goal": "Previous study"})
        node = {"id": "branch", "run_id": "current", "parent_id": "current", "hypothesis": "Improve calibration"}
        store.put("hypothesis", node, "hypothesis.proposed")
        pending = {"id": "request", "run_id": "current", "subject": "candidate", "role": "executor", "status": "pending",
                   "operation": "Edit", "detail": {"command": "provider-specific detail"}}
        store.put("approval", pending, "approval.requested")
        attempt = {"id": "candidate", "run_id": "current", "hypothesis_id": "branch", "goal": "Fit calibration",
                   "status": "running", "base": parent, "reason": "Development metrics"}
        store.put("attempt", attempt, "attempt.running")
        async with self.client(project) as client:
            studies = (await client.get("/api/studies")).json()["studies"]
            self.assertEqual([(row["id"], row["status"]) for row in studies],
                             [("other", "completed"), ("current", "running")])
            preview = await client.get("/api/studies/current")
            self.assertEqual(preview.json()["attempts"][0]["status"], "running")
            self.assertEqual(preview.json()["approvals"], [{"role": "executor", "operation": "Edit", "subject": "candidate"}])
            self.assertEqual(store.get("run", "current")["status"], "running")
            self.assertEqual(store.get("approval", "request")["status"], "pending")
            tag = {"If-None-Match": preview.headers["etag"]}
            self.assertEqual((await client.get("/api/studies/current", headers=tag)).status_code, 304)
            self.assertEqual((await client.get("/api/studies/current/attempts/candidate/diff")).status_code, 404)
            store.put("attempt", attempt | {"status": "completed", "artifact": artifact,
                                            "observation": {"score": 7, "outcome": "measured"}}, "attempt.completed")
            store.put("approval", pending | {"status": "approve"}, "approval.answered")
            live = await client.get("/api/studies/current", headers=tag)
            self.assertEqual(live.status_code, 200)
            self.assertTrue(live.json()["attempts"][0]["candidate_changed"])
            self.assertEqual(live.json()["hypotheses"][0]["knowledge"]["best"]["score"], 7)
            self.assertEqual(live.json()["approvals"], [])
            revision = store.get("attempt", "candidate")["observation_revision"]
            store.put("attempt_review", {"id": "candidate", "run_id": "current", "observation_revision": revision,
                                         "finding": "誤差が小さくなった。", "doubt": "時期の偏りを疑う。",
                                         "next_action": "別期間で再計測する。"}, "attempt.reviewed")
            reviewed = await client.get("/api/studies/current", headers={"If-None-Match": live.headers["etag"]})
            self.assertEqual(reviewed.status_code, 200)
            self.assertEqual(reviewed.json()["attempts"][0]["review"]["next_action"], "別期間で再計測する。")
            self.assertEqual(reviewed.json()["hypotheses"][0]["knowledge"]["best"]["review"]["doubt"], "時期の偏りを疑う。")
            patch = (await client.get("/api/studies/current/attempts/candidate/diff")).json()["diff"]
            self.assertIn("-starting point", patch)
            self.assertIn("+new result", patch)
            baseline_patch = (await client.get("/api/studies/current/attempts/candidate/diff?against=baseline")).json()["diff"]
            self.assertIn("-original", baseline_patch)
            self.assertEqual((await client.get("/api/studies/other/attempts/candidate/diff")).status_code, 404)
            self.assertEqual((await client.post("/api/studies/current")).status_code, 405)
        with closing(RunStore(service / "runs.sqlite3", read_only=True).db) as db:
            with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                db.execute("DELETE FROM records")

    async def test_event_history_is_ordered_and_can_include_tool_events(self):
        project = self.project()
        service = project / ".eevee/service"
        service.mkdir(parents=True)
        store = RunStore(service / "runs.sqlite3")
        self.addCleanup(store.db.close)
        store.create({"id": "run", "run_id": "run", "status": "completed"}, "codex", "session", "start")
        with store.db:
            for _ in range(45):
                store.event("run", "hypothesis.proposed", {"id": "hypothesis"})
            store.event("run", "session.progress", {"item": "command_execution", "role": "executor", "attempt_id": "candidate"})
        async with self.client(project) as client:
            first = (await client.get("/api/studies/run/events")).json()
            self.assertEqual(len(first["events"]), 40)
            self.assertEqual(first["events"][0]["type"], "hypothesis.proposed")
            second = (await client.get("/api/studies/run/events", params={"before": first["before"]})).json()
            self.assertEqual(len(second["events"]), 6)
            self.assertLess(second["events"][0]["seq"], first["events"][-1]["seq"])
            self.assertIsNone(second["before"])
            tools = (await client.get("/api/studies/run/events?tools=1")).json()
            self.assertEqual(tools["events"][0]["data"]["attempt_id"], "candidate")
            self.assertEqual((await client.get("/api/studies/run/events?before=nan")).status_code, 400)

    async def test_tree_exposes_each_branch_and_its_own_validated_attempts(self):
        project = self.project()
        service = project / ".eevee/service"
        service.mkdir(parents=True)
        store = RunStore(service / "runs.sqlite3")
        self.addCleanup(store.db.close)
        run = {"id": "study", "run_id": "study", "goal": "Compare hypotheses", "status": "running",
               "evaluation": {"metric": "Accuracy", "direction": "maximize"}}
        store.create(run, "codex", "session", "start")
        for node, parent in [("features", "study"), ("model", "study"), ("tuning", "features")]:
            record = {"id": node, "run_id": "study", "parent_id": parent, "hypothesis": node}
            if node == "features":
                record["branch_history"] = [{"action": "prune", "reason": "Historical disposition", "evidence": []}]
            store.put("hypothesis", record, "hypothesis.proposed")
        measured = {"id": "measured", "run_id": "study", "hypothesis_id": "features", "base": "original",
                    "artifact": "candidate", "status": "completed", "observation": {"score": 0.82}}
        store.put("attempt", measured, "attempt.completed")
        store.put("attempt", measured | {"id": "unchanged", "hypothesis_id": "model", "artifact": "original"},
                  "attempt.completed")
        for node in ("model", "tuning"):
            store.put("attempt", {"id": f"{node}-trial", "run_id": "study", "hypothesis_id": node, "status": "running"},
                      "attempt.running")
        async with self.client(project) as client:
            view = (await client.get("/api/studies/study")).json()
        nodes = {node["id"]: node for node in view["hypotheses"]}
        self.assertEqual(nodes["study"]["children"], ["features", "model"])
        self.assertEqual(nodes["features"]["children"], ["tuning"])
        self.assertEqual(nodes["features"]["deferred"]["reason"], "Historical disposition")
        self.assertEqual(nodes["features"]["status"], "tested")
        self.assertEqual(nodes["tuning"]["status"], "running")
        self.assertEqual(nodes["study"]["knowledge"]["best"]["hypothesis_id"], "features")
        self.assertEqual({trial["id"]: trial["validated"] for trial in view["attempts"]},
                         {"measured": True, "unchanged": False, "model-trial": False, "tuning-trial": False})

    async def test_attempt_activity_is_scoped_and_supports_legacy_tool_history(self):
        project = self.project()
        service = project / ".eevee/service"
        service.mkdir(parents=True)
        store = RunStore(service / "runs.sqlite3")
        self.addCleanup(store.db.close)
        for key in ("current", "other"):
            store.create({"id": key, "run_id": key, "status": "running"}, "codex", key, "start")
        for key in ("legacy", "work"):
            store.put("attempt", {"id": key, "run_id": "current", "status": "running"})
        with store.db:
            store.event("current", "session.progress", {"role": "executor", "attempt_id": "legacy", "item": "Bash"})
            store.event("current", "session.progress", {"role": "coordinator", "attempt_id": "legacy", "item": "hidden"})
        for index in range(41):
            store.record_activity("work", {"kind": "message", "text": str(index)})
        store.record_activity("work", {"kind": "tool_result", "text": "x" * 17000, "exit_code": 0})
        async with self.client(project) as client:
            legacy = (await client.get("/api/studies/current/attempts/legacy/activity")).json()
            self.assertEqual(legacy["source"], "progress")
            self.assertEqual([entry["name"] for entry in legacy["entries"]], ["Bash"])
            url = "/api/studies/current/attempts/work/activity"
            data = (await client.get(url)).json()
            self.assertEqual(data["source"], "output")
            self.assertEqual(len(data["entries"]), 40)
            self.assertTrue(data["entries"][0]["truncated"])
            self.assertEqual(data["entries"][0]["exit_code"], 0)
            older = (await client.get(url, params={"before": data["before"]})).json()
            self.assertEqual([entry["text"] for entry in older["entries"]], ["1", "0"])
            self.assertEqual((await client.get("/api/studies/other/attempts/work/activity")).status_code, 404)
