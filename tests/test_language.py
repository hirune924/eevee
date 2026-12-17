import io
import json
import unittest
from contextlib import asynccontextmanager, redirect_stdout
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

import test_experiment_plans as fixtures
from eevee.research import interaction
from eevee.run_bridge import bind_hook, operator_server


class LanguageTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.SharedExperiments.setUp

    async def asyncSetUp(self):
        self.engine.project = self.project.resolve()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://eevee")
        self.addAsyncCleanup(self.client.aclose)

    async def bind(self, provider, session, **options):
        result = await self.client.post("/v1/channels", json={"provider": provider, **options})
        result.raise_for_status()
        self.client.headers["Authorization"] = "Bearer " + result.json()["channel"]
        binding = await self.client.post("/v1/bind", json={"session_id": session, "cwd": str(self.project)})
        binding.raise_for_status()
        return binding.json()

    async def test_channels_and_resumed_studies_keep_their_own_language(self):
        for provider, other, code, name in (("claude", "codex", "en", "English"), ("codex", "claude", "ja", "Japanese")):
            with self.subTest(provider=provider):
                options = {"language": code} if code == "ja" else {}
                binding = await self.bind(provider, "new", secondary={"provider": other}, **options)
                self.assertEqual(binding["language"], code)
                with patch.object(self.engine, "coordinate", new_callable=AsyncMock):
                    response = await self.client.post("/v1/interface", json={
                        "operation": "start", "context_ref": binding["context_ref"], "mode": "plan",
                        "goal": "Investigate", "command_id": "start",
                    })
                    response.raise_for_status()
                    rid = response.json()["id"]
                    await self.engine.tasks[rid]
                run = self.engine.lookup("run", rid)
                self.assertEqual(run["language"], code)
                self.assertIn(name, interaction.prompt(run, []))
                review = self.engine.dialogue.fallback(run, [], "", "plan")
                self.assertIn("実験" if code == "ja" else "experiments", review["question"])
                reopened = await self.bind(provider, "new", language="en" if code == "ja" else "ja")
                self.assertEqual((reopened["run_id"], reopened["language"]), (rid, code))
                self.assertTrue(reopened["review_pending"])

                prompts = []

                @asynccontextmanager
                async def opener(options, events):
                    prompts.append(options.system)
                    yield SimpleNamespace(id="session")

                self.engine.opener = opener
                self.engine.put("attempt", {"id": rid + "-trial", "run_id": rid, "provider": other})
                with patch("eevee.research.engine.cli", side_effect=lambda p: p):
                    async with self.engine.session(run, self.project, "coordinator", resume_id="session"):
                        async with self.engine.session(run, self.project, "executor", rid + "-trial"):
                            self.assertEqual(len(prompts), 2)
                            for prompt in prompts:
                                self.assertIn("natural " + name, prompt)
                                self.assertNotIn("Japanese" if code == "en" else "English", prompt)

    async def test_legacy_study_and_invalid_settings(self):
        binding = await self.bind("codex", "chat")
        self.assertEqual(binding["language"], "ja")
        self.assertNotIn("language", self.engine.lookup("run", "r"))
        bad = await self.client.post("/v1/channels", json={"provider": "codex", "language": "unsupported"})
        self.assertEqual(bad.status_code, 400)

    async def test_approval_language_does_not_change_the_request_or_grant_permissions(self):
        request = {"id": "req", "client": "codex", "role": "executor", "operation": "read",
                   "detail": {"command": "cat example.txt"}, "questions": [], "reusable": True}
        for language, title, confirm in (("en", "requests", "approve"), ("ja", "確認依頼", "許可")):
            call = AsyncMock(return_value={"approvals": [request], "run": {"language": language}})
            review = operator_server(SimpleNamespace(call=call))._tool_manager.get_tool("research_review").fn
            ctx = SimpleNamespace(elicit=AsyncMock(return_value=SimpleNamespace(action="cancel")))
            self.assertEqual((await review("ref", "req", ctx))["status"], "pending")
            message, schema = ctx.elicit.call_args.args
            self.assertIn(title, message)
            self.assertIn(request["detail"]["command"], message)
            self.assertIn(confirm, schema.model_fields["confirm"].description)
            form = schema.model_json_schema()
            self.assertEqual(set(form), {"type", "properties", "required"})
            self.assertEqual(form["required"], ["confirm"])
            self.assertIn("title", form["properties"]["confirm"])
            self.assertFalse(schema(confirm=True).remember)
            self.assertTrue(all(c.kwargs["operation"] == "status" for c in call.await_args_list))

    async def test_question_and_one_time_confirmation_fit_codex_form_schema(self):
        for questions, required in [([], ["confirm"]), (["Which?", "Why?"], ["answer_1", "answer_2"])]:
            request = {"id": "q", "client": "Claude Code", "role": "executor", "operation": "AskUserQuestion",
                       "detail": {}, "questions": questions}
            call = AsyncMock(return_value={"approvals": [request], "run": {"language": "ja"}})
            review = operator_server(SimpleNamespace(call=call))._tool_manager.get_tool("research_review").fn
            ctx = SimpleNamespace(elicit=AsyncMock(side_effect=ValueError("unsupported form")))
            pending = await review("ref", "q", ctx)
            self.assertEqual(pending["status"], "pending")
            self.assertIn("ValueError", pending["message"])
            form = ctx.elicit.call_args.args[1].model_json_schema()
            self.assertEqual(set(form), {"type", "properties", "required"})
            self.assertEqual(form["required"], required)
            self.assertTrue(all(c.kwargs["operation"] == "status" for c in call.await_args_list))

    def test_native_hook_follows_study_language(self):
        for provider, lang, expected in (("codex", "ja", "Japanese"), ("claude", "en", "English")):
            data = {"cwd": str(self.project), "session_id": "abc", "hook_event_name": "SessionStart"}
            output = io.StringIO()
            with (patch("eevee.run_bridge.transport") as transport, patch("eevee.run_bridge.local_paths", return_value=("s", "d")),
                  patch("sys.stdin", io.StringIO(json.dumps(data))), redirect_stdout(output)):
                client = transport.return_value.__enter__.return_value
                client.post.return_value.json.return_value = {"context_ref": "ref", "run_id": "r", "language": lang}
                bind_hook(provider, "en" if lang == "ja" else "ja")
            context = json.loads(output.getvalue())["hookSpecificOutput"]["additionalContext"]
            self.assertIn(f"Use {expected} for replies", context)
