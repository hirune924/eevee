import asyncio
import errno
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from eevee.agents.session import NativeResult
from eevee.evaluation.development import ProjectObservation
from eevee.research.engine import RunEngine
from eevee.research.history import MAX_GIT_TEXT


def git(directory, *args):
    return subprocess.check_output(["git", "-c", f"core.hooksPath={os.devnull}", *args],
                                   cwd=directory, env={k: v for k, v in os.environ.items()
                                                       if not k.startswith("GIT_")}).strip()


class WorkspaceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.project = self.base / "project"
        self.service = self.project / ".eevee/service"
        self.service.mkdir(parents=True)
        self.code = self.project / "model.py"
        self.code.write_text("original")
        self.engine = RunEngine(self.project, self.service, self.base / "test.sock")
        self.addAsyncCleanup(self.engine.close)
        self.paths = []
        self.enterContext(patch("eevee.research.engine.cli", return_value="fake"))

    def study(self):
        run = {"id": "run", "run_id": "run", "status": "running", "provider": "codex", "goal": "test",
               "notes": [], "model": None, "baseline": self.engine.artifacts.save(self.project),
               "evaluation": {"mode": "number", "direction": "maximize", "command": "score"},
               "evaluation_contract_id": "same"}
        self.engine.store.create(run, "codex", "chat", "start")
        return run

    async def trial(self, item):
        await self.engine.workers[item["id"]]
        return self.engine.lookup("attempt", item["id"])

    @asynccontextmanager
    async def edit(self, options, _events):
        path = Path(options.cwd)
        self.paths.append(path)

        async def execute(prompt):
            (path / "model.py").write_text(prompt.split("\n\n## Eevee assignment\n", 1)[1])
            return NativeResult(text="changed")
        yield SimpleNamespace(id=path.name, run=execute)

    @unittest.skipUnless(shutil.which("git"), "requires Git")
    async def test_parallel_git_lineage_snapshot_restore_and_reproduction(self):
        engine = self.engine
        git(self.project, "init", "--quiet", "--template=")
        git(self.project, "add", "model.py")
        self.code.write_text("dirty start")
        data = self.project / "input.csv"
        data.write_bytes(b"x" * (MAX_GIT_TEXT + 1))
        (self.project / "small.bin").write_bytes(b"\x00abc")
        (self.project / "a link").symlink_to("model.py")
        run = self.study()
        sources = {}
        gate = asyncio.Barrier(2)

        @asynccontextmanager
        async def opener(options, events):
            path = Path(options.cwd)
            async with self.edit(options, events) as session:
                async def execute(prompt):
                    name = prompt.split("\n\n## Eevee assignment\n", 1)[1]
                    sources[name] = (path / "model.py").read_text()
                    self.assertEqual(git(path, "show", "HEAD:model.py").decode(), sources[name])
                    self.assertEqual(git(path, "remote"), b"")
                    if name in {"left", "right"}:
                        if name == "left":
                            (path / "input.csv").write_text("modified")
                        await asyncio.wait_for(gate.wait(), 5)
                        if name == "right":
                            self.assertEqual((path / "input.csv").read_bytes(), data.read_bytes())
                    return await session.run(prompt)
                yield SimpleNamespace(id=session.id, run=execute)

        async def evaluate(_codex, workspace, _evaluation, _obs, key, _timeout):
            self.paths.append(workspace)
            self.assertFalse((workspace / ".git").exists())
            self.assertFalse((workspace.parent / key).exists())
            (workspace / "model.py").write_text("only the evaluator")
            return ProjectObservation("obs-" + key, key, "measured", score=5)

        engine.opener = opener
        with patch("eevee.research.engine.evaluate_project", new=evaluate):
            left, right = await asyncio.gather(*(self.trial(engine.delegate("run", name, None, "why"))
                                                for name in ("left", "right")))
            for row in (left, right):
                self.assertEqual(row["status"], "completed", row.get("error"))
            child = await self.trial(engine.delegate("run", "child", right["id"], "extend right"))
            repeat = await self.trial(engine.reproduce("run", child["id"], "repeat"))
        self.assertEqual(repeat["status"], "completed", repeat.get("error"))
        self.assertEqual(repeat["git_commit"], child["git_commit"])
        self.assertEqual(sources, {"left": "dirty start", "right": "dirty start", "child": "right"})
        self.assertEqual(left["git_base"], right["git_base"])
        self.assertEqual(len(self.paths), 7)  # Three Executors, four evaluations.
        self.assertFalse(any(path.exists() for path in self.paths))
        self.assertEqual(git(self.project, "show", ":model.py"), b"original")
        self.assertEqual(self.code.read_text(), "dirty start")
        self.assertGreater(data.stat().st_size, MAX_GIT_TEXT)
        history = engine.history.repo
        self.assertEqual(git(history, "rev-parse", child["git_commit"] + "^").decode(), right["git_commit"])
        self.assertEqual(git(history, "show", child["git_commit"] + ":model.py"), b"child")
        self.assertEqual(set(git(history, "ls-tree", "--name-only", right["git_commit"]).splitlines()),
                         {b"model.py", b"a link"})
        restored = self.base / "recovered"
        engine.artifacts.restore(child["artifact"], restored)
        self.assertEqual((restored / "input.csv").read_bytes(), data.read_bytes())
        self.assertEqual((restored / "a link").read_text(), "child")
        self.assertEqual((restored / "small.bin").read_bytes(), b"\x00abc")
        self.assertNotEqual(run["baseline"], child["artifact"])

    async def test_failed_save_retains_the_only_working_copy(self):
        self.study()
        self.engine.opener = self.edit
        with patch.object(self.engine.artifacts, "save", side_effect=OSError("full disk")):
            item = await self.trial(self.engine.delegate("run", "work in progress", None, "test failure"))
        self.assertEqual(item["status"], "failed")
        self.assertEqual(item["retained_workspace"], str(self.paths[0]))
        self.assertEqual((self.paths[0] / "model.py").read_text(), "work in progress")
        self.assertNotIn("artifact", item)
        self.assertTrue(any(row["type"] == "workspace.retained" for row in self.engine.store.events("run", 0)))

    async def test_cancelled_executor_edits_can_be_restored_after_cleanup(self):
        self.study()
        engine = self.engine
        entered = asyncio.Event()

        @asynccontextmanager
        async def opener(options, events):
            async with self.edit(options, events) as session:
                async def execute(prompt):
                    await session.run(prompt)
                    entered.set()
                    await asyncio.Future()
                yield SimpleNamespace(id=session.id, run=execute)

        engine.opener = opener
        item = engine.delegate("run", "partial", None, "interrupt")
        task = engine.workers[item["id"]]
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        record = engine.lookup("attempt", item["id"])
        self.assertEqual(record["status"], "interrupted")
        self.assertFalse(self.paths[0].exists())
        engine.artifacts.restore(record["artifact"], self.base / "restored")
        self.assertEqual((self.base / "restored/model.py").read_text(), "partial")

    async def test_missing_git_does_not_prevent_snapshot_or_cleanup(self):
        run = self.study()
        engine = self.engine
        engine.history.available = False
        engine.opener = self.edit
        trial = await self.trial(engine.delegate("run", "test", None, "investigate", deliverable="report"))
        self.assertEqual(trial["status"], "completed")
        self.assertNotEqual(trial["artifact"], run["baseline"])
        self.assertIsNone(trial["git_commit"])
        self.assertFalse(self.paths[0].exists())

    async def test_replaced_directory_is_never_cleaned(self):
        run = self.study()
        work = self.engine.workspaces
        path = await work.prepare("run", "x", run["baseline"])
        path.rename(path.with_name("moved"))
        path.mkdir()
        (path / "other").write_text("keep me")
        await work.release(path)
        self.assertEqual((path / "other").read_text(), "keep me")
        self.assertTrue(any(row["type"] == "workspace.retained" for row in self.engine.store.events("run", 0)))

    async def test_interrupted_evaluation_releases_copy_and_does_not_reuse_old_data(self):
        run = self.study()
        entered = asyncio.Event()
        old = self.engine.workspaces.root / "run/evaluate-test"
        old.mkdir(parents=True)
        (old / "unsaved").write_text("keep")

        async def evaluate(_codex, workspace, *_args):
            self.paths.append(workspace)
            entered.set()
            await asyncio.Future()

        with patch("eevee.research.engine.evaluate_project", new=evaluate):
            task = asyncio.create_task(self.engine.measure(run, run["baseline"], "test"))
            await asyncio.wait_for(entered.wait(), 3)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual((old / "unsaved").read_text(), "keep")
        self.assertFalse(self.paths[0].exists())

    async def test_copy_fallback_reuse_and_corruption_detection(self):
        engine = self.engine
        with patch("eevee.evaluation.copies._clone", side_effect=OSError(errno.EXDEV, "different volume")):
            run = self.study()
            with patch("eevee.evaluation.artifacts.copy_private", side_effect=AssertionError("duplicated")):
                self.assertEqual(engine.artifacts.save(self.project), run["baseline"])
            path = await engine.workspaces.prepare("run", "x", run["baseline"])
            (path / "model.py").write_text("isolated")
            await engine.workspaces.release(path)
        self.assertEqual(self.code.read_text(), "original")
        entry = engine.artifacts.manifest(run["baseline"])["model.py"]
        self.assertEqual(engine.artifacts.text(entry), ["original"])
        (engine.artifacts.root / "objects" / entry["blob"]).write_text("broken")
        with self.assertRaises(ValueError):
            await engine.workspaces.prepare("run", "broken", run["baseline"])
        self.assertFalse((path.parent / "broken").exists())
        with self.assertRaises(ValueError):
            engine.artifacts.save(self.project)
