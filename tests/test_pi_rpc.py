from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from codex_control_plane_mcp.catalog import project_id_for_path
from codex_control_plane_mcp.pending_interactions import PendingInteractionManager
from codex_control_plane_mcp.server import StdioMcpServer
from codex_control_plane_mcp.tools import ToolService
from codex_control_plane_mcp.worker import CentralWorker

from .helpers import FakeAppServer, _search_service_config


@contextmanager
def movable_loop_clock():
    loop = asyncio.get_running_loop()
    now = loop.time
    offset = 0

    def advance(seconds: int) -> None:
        nonlocal offset
        offset += seconds

    # A deliberate clock jump is not a slow event-loop callback.
    with patch.object(loop, "time", lambda: now() + offset), patch.object(loop, "slow_callback_duration", float("inf")):
        yield advance


class PiRpcTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project = self.root / "Project"
        self.project.mkdir()
        self.project_id = project_id_for_path(str(self.project))
        self.registry = self.root / "projects.json"
        self.register(self.project)
        environment = patch.dict(os.environ, {"PI_CODING_AGENT_DIR": str(self.root / "selected-pi-agent")})
        environment.start()
        self.addCleanup(environment.stop)
        self.binary = self.root / "pi"
        fixture = Path(__file__).with_name("fixtures") / "pi_rpc.py"
        self.binary.write_text(f"#!{sys.executable}\n" + fixture.read_text())
        self.binary.chmod(0o700)
        self.client = self.service("client")
        self.worker_service = self.service("worker")
        self.worker = CentralWorker(self.worker_service)

    def register(self, path: Path) -> None:
        self.registry.write_text(json.dumps([{"project_id": self.project_id, "root_path": str(path)}]))

    def service(self, mode: str, *, enabled: bool = True, binary: Path | None = None) -> ToolService:
        config = _search_service_config(self.root, self.root / ".codex" / "state_5.sqlite")
        config.execution_mode = mode
        config.pi_binary_path = (binary or self.binary) if enabled else None
        service = ToolService(config)
        self.addAsyncCleanup(service.close)
        return service

    async def submit(self, message: str, **args: object) -> dict:
        return await self.client.call("codex_submit_task", {
            "runner": "pi_rpc", "operation_type": "start_chat", "project_id": self.project_id,
            "message": message, **args,
        })

    async def status(self, operation_id: str) -> dict:
        return await self.client.call("codex_get_operation_status", {"operation_id": operation_id})

    async def submit_steer(self, target: dict, message: str, **args: object) -> dict:
        return await self.submit(message, **{
            "operation_type": "steer_turn", "thread_id": target["threadId"],
            "expected_turn_id": target["turnId"], **args,
        })

    async def start_steer_target(self, **args: object) -> dict:
        target = await self.submit("steer target", **args)
        await self.worker._schedule_startable_operations()
        return await self.wait_status(target["operationId"], "running", progress=True)

    async def wait_status(self, operation_id: str, status: str, *, progress: bool = False) -> dict:
        async with asyncio.timeout(4):
            while True:
                result = await self.status(operation_id)
                if result.get("status") == status and (not progress or result.get("progressEvents")):
                    return result
                if result.get("status") in {"completed", "failed", "interrupted"}:
                    self.fail(f"Expected {status}, got {result.get('status')}: {result.get('lastError')}")
                await asyncio.sleep(0.01)

    async def wait_fixture(self, name: str) -> None:
        async with asyncio.timeout(4):
            while not (self.root / name).exists():
                await asyncio.sleep(0.01)

    def commands(self) -> list[dict]:
        return [json.loads(line) for line in (self.root / "commands").read_text().splitlines()]

    def session_files(self) -> list[Path]:
        return list((self.root / "selected-pi-agent" / "sessions" / self.project.name).glob("*.jsonl"))

    def assert_processes_reaped(self) -> None:
        self.assertEqual(
            (self.root / "launches").read_text().splitlines(),
            (self.root / "exits").read_text().splitlines(),
        )

    async def test_durable_dispatch_completion_followup_and_restart(self) -> None:
        first = await self.submit("first", title="Read the manual", client_request_id="pi-first", resource_keys=["sample.py"])
        operation = first["operationId"]
        self.assertEqual("queued", first["status"])
        self.assertEqual("pi_rpc", first["runner"])
        self.assertFalse((self.root / "launches").exists())
        self.registry.unlink()
        duplicate = await self.submit("first", client_request_id="pi-first")
        self.assertEqual(operation, duplicate["operationId"])
        self.assertTrue(duplicate["idempotent"])
        wrong_runner = await self.submit("first", client_request_id="pi-first", runner="codex_app_server")
        self.assertEqual("INVALID_ARGUMENT", wrong_runner["error"]["code"])

        await self.worker._schedule_startable_operations()
        await self.wait_fixture("agent-ended")
        running = await self.wait_status(operation, "running", progress=True)
        self.assertEqual("poll_operation_status", running["nextRecommendedAction"])
        self.assertTrue(running["runnerState"]["promptAcceptedAt"])
        self.assertEqual(
            {"provider": "fixture", "modelId": "default", "thinkingLevel": "low"},
            running["runnerState"]["prePromptSelection"],
        )
        self.assertEqual("fixture progress", running["progressEvents"][0]["text"])
        self.assertFalse(running.get("finalReport"))
        self.assertNotIn("terminalEvidence", running["turnStatus"])
        self.assertEqual({f"thread:{first['chatId']}:active-turn", f"pi-project:{self.project_id}:write"}, {
            lock["lock_key"] for lock in self.worker_service.storage.list_resource_locks(operation_id=operation)
        })
        self.assertIsNone(self.worker_service._app_server)

        (self.root / "finish-first").touch()
        done = await self.wait_status(operation, "completed")
        self.assertTrue(done["turnStatus"]["terminalEvidence"]["trusted"])
        self.assertEqual("pi_rpc.agent_settled", done["turnStatus"]["terminalEvidence"]["source"])
        chat_id = done["chatId"]
        self.assertEqual(first["chatId"], chat_id)
        pid = (self.root / "launches").read_text().strip()
        self.assert_processes_reaped()
        path, = self.session_files()
        self.assertFalse((self.root / "pi-rpc").exists())
        self.assertNotIn(str(path), json.dumps(done))
        self.assertEqual(
            {"type": "set_session_name", "id": "set_session_name", "name": "Read the manual"},
            self.commands()[1],
        )
        header = json.loads(path.read_text().splitlines()[0])
        self.assertEqual("Read the manual", header["name"])
        self.assertEqual(str(self.project.resolve()), header["cwd"])
        self.assertEqual(f"{pid}:first", done["finalReport"]["text"])
        self.assertTrue(done["latestReportHash"])
        self.assertEqual([], self.worker_service.storage.list_resource_locks(operation_id=operation))

        second = await self.submit("second", operation_type="send_message", chat_id=chat_id)
        await self.worker._schedule_startable_operations()
        done = await self.wait_status(second["operationId"], "completed")
        self.assertEqual(chat_id, done["chatId"])
        self.assertNotEqual(running["turnId"], done["turnId"])
        first_pid, second_pid = (self.root / "launches").read_text().splitlines()
        self.assertNotEqual(first_pid, second_pid)
        self.assert_processes_reaped()
        self.assertEqual(f"{second_pid}:first|second", done["finalReport"]["text"])
        self.assertEqual(
            ["get_state", "set_session_name", "prompt", "get_state", "prompt"],
            [c["type"] for c in self.commands()],
        )

        # The worker service normally closes on shutdown; construct a new one using the same DB.
        await self.worker_service.close()
        restarted = self.service("worker")
        third = await self.submit("third", operation_type="send_message", chat_id=chat_id)
        await CentralWorker(restarted)._schedule_startable_operations()
        done = await self.wait_status(third["operationId"], "completed")
        _, _, new_pid = (self.root / "launches").read_text().splitlines()
        self.assertNotEqual(second_pid, new_pid)
        self.assert_processes_reaped()
        self.assertEqual(f"{new_pid}:first|second|third", done["finalReport"]["text"])
        self.assertEqual([path], self.session_files())
        self.assertEqual(
            [["--mode", "rpc"]] + [["--mode", "rpc", "--session", str(path)]] * 2,
            [json.loads(line) for line in (self.root / "launch-args").read_text().splitlines()],
        )
        path.unlink()
        fourth = await self.submit("fourth", operation_type="send_message", chat_id=chat_id)
        await CentralWorker(restarted)._schedule_startable_operations()
        failed = await self.wait_status(fourth["operationId"], "failed")
        self.assertIn("persisted Pi session is missing", failed["lastError"])
        self.assertEqual(["first", "second", "third"], [
            c["message"] for c in self.commands() if c["type"] == "prompt"
        ])

    async def test_start_chat_resolves_exact_registered_cwd_and_reuses_the_operation(self) -> None:
        self.project_id = "registered-project-key"
        self.register(self.project)
        args = {"project_id": None, "cwd": str(self.project) + os.sep + ".", "client_request_id": "pi-cwd"}
        first = await self.submit("read README.md", **args)
        self.assertEqual("queued", first["status"])
        self.assertEqual(self.project_id, first["projectId"])
        stored = self.client.storage.get_operation(first["operationId"])
        self.assertEqual(str(self.project.resolve()), stored["cwd"])
        self.assertNotEqual(stored["cwd"], first["cwd"])
        digest = hashlib.sha256(args["cwd"].encode("utf-8")).hexdigest()
        self.assertEqual(digest, first["acceptedCwdSha256"])

        self.registry.write_text("[]")
        replay = await self.submit("read README.md", **args)
        self.assertEqual(first["operationId"], replay["operationId"])
        self.assertTrue(replay["idempotent"])
        self.assertEqual(digest, replay["acceptedCwdSha256"])

        wrong_cwd = await self.submit("read README.md", **{**args, "cwd": str(self.root)})
        self.assertEqual("INVALID_ARGUMENT", wrong_cwd["error"]["code"])
        no_cwd = await self.submit("read README.md", **{**args, "cwd": None})
        self.assertEqual("INVALID_ARGUMENT", no_cwd["error"]["code"])
        self.assertFalse((self.root / "launches").exists())

    async def test_start_chat_rejects_invalid_or_outside_cwd(self) -> None:
        file = self.root / "file"
        file.touch()
        with TemporaryDirectory() as outside:
            escape = self.root / "escape"
            escape.symlink_to(outside, target_is_directory=True)
            for cwd in (None, "Project", str(self.root / "missing"), str(file), outside, str(escape)):
                with self.subTest(cwd=cwd):
                    result = await self.submit("must not dispatch", project_id=None, cwd=cwd)
                    self.assertEqual("INVALID_ARGUMENT", result["error"]["code"])
                    if cwd in (outside, str(escape)):
                        self.assertIn("outside the allowlist", result["error"]["message"])
        self.assertEqual([], self.client.storage.list_operations())

    async def test_start_chat_reuses_a_registered_id_or_an_explicit_alias(self) -> None:
        entries = json.loads(self.registry.read_text())
        self.registry.write_text(json.dumps([*entries, {
            "project_id": "second-project-key", "root_path": str(self.project),
        }]))
        automatic = await self.submit("read README.md", project_id=None, cwd=str(self.project))
        self.assertEqual(self.project_id, automatic["projectId"])

        override = await self.submit("read the source", project_id="second-project-key", cwd=str(self.project))
        self.assertEqual("second-project-key", override["projectId"])
        self.assertEqual("queued", override["status"])
        self.assertFalse((self.root / "launches").exists())

    async def test_native_selection_is_applied_before_prompt_and_inherited_on_resume(self) -> None:
        chat = {}
        offset = 0
        for overrides, expected_model, expected_thinking, expected_commands in (
            ({"provider": " fixture ", "model_id": " chosen "}, "chosen", "low",
             ["get_state", "set_model", "get_state", "prompt"]),
            ({"thinking_level": "high"}, "chosen", "high",
             ["get_state", "set_thinking_level", "get_state", "prompt"]),
            ({"provider": "fixture", "model_id": "limited", "thinking_level": "medium"}, "limited", "medium",
             ["get_state", "set_model", "set_thinking_level", "get_state", "prompt"]),
            ({}, "limited", "medium", ["get_state", "prompt"]),
        ):
            with self.subTest(overrides=overrides):
                submitted = await self.submit("selection turn", **chat, **overrides)
                await self.worker._schedule_startable_operations()
                done = await self.wait_status(submitted["operationId"], "completed")
                chat = {"operation_type": "send_message", "chat_id": done["chatId"]}
                self.assertEqual(submitted["chatId"], chat["chat_id"])
                self.assertEqual(
                    {"provider": "fixture", "modelId": expected_model, "thinkingLevel": expected_thinking},
                    done["runnerState"]["prePromptSelection"],
                )
                commands = self.commands()[offset:]
                self.assertEqual(expected_commands, [command["type"] for command in commands])
                for command in commands:
                    if command["type"] == "set_model":
                        self.assertEqual(("fixture", expected_model), (command["provider"], command["modelId"]))
                    if command["type"] == "set_thinking_level":
                        self.assertEqual(expected_thinking, command["level"])
                offset += len(commands)
        self.assertEqual(4, len((self.root / "launches").read_text().splitlines()))

        await self.worker_service.close()
        restarted = self.service("worker")
        resumed = await self.submit("resume saved selection", **chat)
        await CentralWorker(restarted)._schedule_startable_operations()
        done = await self.wait_status(resumed["operationId"], "completed")
        self.assertEqual({"provider": "fixture", "modelId": "limited", "thinkingLevel": "medium"},
                         done["runnerState"]["prePromptSelection"])
        self.assertEqual(["get_state", "prompt"], [command["type"] for command in self.commands()[offset:]])

    async def test_rejected_or_clamped_selection_never_prompts_or_retries(self) -> None:
        offset = 0
        for overrides, detail, expected_commands in (
            ({"provider": "fixture", "model_id": "missing", "thinking_level": "high"},
             "Synthetic model not found", ["get_state", "set_model"]),
            ({"provider": "fixture", "model_id": "mismatch", "thinking_level": "high"},
             "state did not confirm the requested provider/model",
             ["get_state", "set_model", "set_thinking_level", "get_state"]),
            ({"thinking_level": "max"},
             "Synthetic thinking level not supported", ["get_state", "set_thinking_level"]),
            ({"provider": "fixture", "model_id": "limited", "thinking_level": "xhigh"},
             "did not apply the requested thinking level xhigh",
             ["get_state", "set_model", "set_thinking_level", "get_state"]),
        ):
            with self.subTest(overrides=overrides):
                submitted = await self.submit("must not be sent", **overrides)
                await self.worker._schedule_startable_operations()
                failed = await self.wait_status(submitted["operationId"], "failed")
                self.assertIn(detail, failed["lastError"])
                self.assertEqual(1, failed["attemptCount"])
                self.assertIsNone(failed["runnerState"]["promptAcceptedAt"])
                self.assertNotIn("prePromptSelection", failed["runnerState"])
                self.assertNotIn("terminalEvidence", failed["turnStatus"])
                commands = self.commands()[offset:]
                self.assertEqual(expected_commands, [command["type"] for command in commands])
                offset += len(commands)
        await self.worker._schedule_startable_operations()
        self.assertEqual(offset, len(self.commands()))

    async def test_selection_validated_and_bound_to_idempotent_request(self) -> None:
        for overrides in (
            {"provider": "fixture"}, {"model_id": "chosen"},
            {"provider": "  ", "model_id": "chosen"}, {"thinking_level": "unsupported"},
            {"runner": "codex_app_server", "provider": "fixture", "model_id": "chosen"},
            {"runner": "codex_app_server", "thinking_level": "high"},
        ):
            with self.subTest(overrides=overrides):
                result = await self.submit("must not dispatch", **overrides)
                self.assertEqual("INVALID_ARGUMENT", result["error"]["code"])
        initial = await self.submit(
            "one request", client_request_id="pi-choice", thinking_level="high",
            provider=" fixture ", model_id=" chosen ",
        )
        duplicate = await self.submit(
            "one request", client_request_id="pi-choice", thinking_level="high",
            provider="fixture", model_id="chosen",
        )
        self.assertEqual(initial["operationId"], duplicate["operationId"])
        self.assertTrue(duplicate["idempotent"])
        changed = await self.submit(
            "one request", client_request_id="pi-choice", thinking_level="medium",
            provider="fixture", model_id="chosen",
        )
        self.assertEqual("INVALID_ARGUMENT", changed["error"]["code"])
        self.assertIn("different Pi selection", changed["error"]["message"])
        self.assertFalse((self.root / "launches").exists())

    async def test_unregistered_cwd_runs_and_resumes_without_duplicate_submission(self) -> None:
        alias = self.root / "alias"
        alias.symlink_to(self.project, target_is_directory=True)
        self.registry.unlink()
        target = self.project / "sample.py"
        target.write_text("VALUE = 1\n")
        (self.project / "test_sample.py").write_text(
            "import unittest\nfrom sample import VALUE\n\n"
            "class SampleTest(unittest.TestCase):\n"
            "    def test_value(self):\n        self.assertEqual(VALUE, 2)\n"
        )
        submitted = await self.submit("edit and test", project_id=None, cwd=str(alias), client_request_id="pi-native")
        self.assertEqual(self.project_id, submitted["projectId"])
        stored = self.client.storage.get_operation(submitted["operationId"])
        self.assertEqual(str(self.project.resolve()), stored["cwd"])
        retry = await self.submit("edit and test", project_id=None, cwd=str(self.project), client_request_id="pi-native")
        self.assertEqual(submitted["operationId"], retry["operationId"])
        self.assertTrue(retry["idempotent"])
        self.assertEqual(1, len(self.client.storage.list_operations()))
        await self.worker._schedule_startable_operations()
        done = await self.wait_status(submitted["operationId"], "completed")
        self.assertEqual("read VALUE = 1; changed VALUE = 2; focused test passed", done["finalReport"]["text"])
        self.assertEqual("VALUE = 2\n", target.read_text())
        await self.worker_service.close()
        following = await self.submit("verify edit", operation_type="send_message", chat_id=submitted["chatId"], project_id=None)
        await CentralWorker(self.service("worker"))._schedule_startable_operations()
        done = await self.wait_status(following["operationId"], "completed")
        self.assertEqual(submitted["chatId"], done["chatId"])
        self.assertEqual("VALUE = 2", done["finalReport"]["text"])
        self.assertEqual(2, len((self.root / "launches").read_text().splitlines()))
        self.assertEqual(["edit and test", "verify edit"], [c["message"] for c in self.commands() if c["type"] == "prompt"])
        self.assertFalse(self.registry.exists())
        self.assertFalse(any(c["type"] == "extension_ui_response" for c in self.commands()))

    async def test_disappearing_session_file_is_not_treated_as_never_saved(self) -> None:
        initial = await self.submit("save a session")
        await self.worker._schedule_startable_operations()
        await self.wait_status(initial["operationId"], "completed")

        active = await self.submit("first", operation_type="send_message", chat_id=initial["chatId"])
        await self.worker._schedule_startable_operations()
        await self.wait_fixture("agent-ended")
        path, = self.session_files()
        path.unlink()
        (self.root / "finish-first").touch()
        await self.wait_status(active["operationId"], "completed")

        following = await self.submit("must not dispatch", operation_type="send_message", chat_id=initial["chatId"])
        await self.worker._schedule_startable_operations()
        failed = await self.wait_status(following["operationId"], "failed")
        self.assertIn("persisted Pi session is missing", failed["lastError"])
        self.assertEqual(["save a session", "first"], [
            command["message"] for command in self.commands() if command["type"] == "prompt"
        ])

    async def assert_mixed_writer_serialization(self, *, first_is_pi: bool) -> None:
        config = self.worker_service.config
        config.max_active_turns_global = 5
        config.max_active_turns_per_project = 5
        config.max_active_turns_per_agent = 5
        config.max_active_write_turns_per_project = 5
        fake = FakeAppServer(self.worker_service.storage, first_message=None)
        self.worker_service._app_server = fake  # type: ignore[assignment]
        other = self.root / "Another"
        other.mkdir()
        other_project = project_id_for_path(str(other))
        self.registry.write_text(json.dumps([
            {"project_id": self.project_id, "root_path": str(self.project)},
            {"project_id": other_project, "root_path": str(other)},
        ]))
        codex_write = {"runner": "codex_app_server", "sandbox": "workspace-write", "resource_keys": ["sample.py"]}
        first = await self.submit("first", **({} if first_is_pi else codex_write))
        await self.worker._schedule_startable_operations()
        await self.wait_status(first["operationId"], "running")

        blocked = await self.submit("overlap", **(codex_write if first_is_pi else {}))
        reader = await self.submit("read only", runner="codex_app_server", sandbox="read-only")
        other_writer = await self.submit("different project", project_id=other_project, **codex_write)
        await self.worker._schedule_startable_operations()
        queued = await self.status(blocked["operationId"])
        self.assertEqual("queued", queued["status"])
        self.assertEqual("resource_lock_conflict", queued["queueState"]["queuedReason"])
        await self.wait_status(reader["operationId"], "running")
        await self.wait_status(other_writer["operationId"], "running")
        if first_is_pi:
            (self.root / "finish-first").touch()
            await self.wait_status(first["operationId"], "completed")
        else:
            self.assertFalse((self.root / "launches").exists())

    async def test_pi_writer_blocks_resource_keyed_codex_writer(self) -> None:
        await self.assert_mixed_writer_serialization(first_is_pi=True)

    async def test_resource_keyed_codex_writer_blocks_pi_writer(self) -> None:
        await self.assert_mixed_writer_serialization(first_is_pi=False)

    async def test_handled_session_remains_reusable_without_fake_settlement(self) -> None:
        first = await self.submit("handled")
        for submitted, status in ((first, "completed"), (None, "failed")):
            if submitted is None:
                submitted = await self.submit("handled error", operation_type="send_message", chat_id=first["chatId"])
            await self.worker._schedule_startable_operations()
            done = await self.wait_status(submitted["operationId"], status)
            self.assertEqual("handled", done["runnerState"]["promptDisposition"])
            self.assertTrue(done["runnerState"]["promptAcceptedAt"])
            self.assertFalse(done.get("finalReport"))
            self.assertNotIn("terminalEvidence", done["turnStatus"])
            if status == "failed":
                self.assertIn("Synthetic command failure", done["lastError"])
        self.assertEqual([], self.session_files())
        following = await self.submit("second", operation_type="send_message", chat_id=first["chatId"])
        await self.worker._schedule_startable_operations()
        done = await self.wait_status(following["operationId"], "completed")
        launches = (self.root / "launches").read_text().splitlines()
        self.assertEqual(1, len(launches))
        self.assertEqual(f"{launches[0]}:second", done["finalReport"]["text"])

    async def test_handled_rebind_is_not_reported_as_success(self) -> None:
        first = await self.submit("handled rebind")
        await self.worker._schedule_startable_operations()
        failed = await self.wait_status(first["operationId"], "failed")
        self.assertIn("not bound to the requested idle session", failed["lastError"])
        self.assertNotIn("terminalEvidence", failed["turnStatus"])
        following = await self.submit("second", operation_type="send_message", chat_id=first["chatId"])
        await self.worker._schedule_startable_operations()
        failed = await self.wait_status(following["operationId"], "failed")
        self.assertIn("persisted Pi session is missing", failed["lastError"])
        self.assertEqual(["handled rebind"], [c["message"] for c in self.commands() if c["type"] == "prompt"])

    async def test_long_result_uses_normal_report_truncation(self) -> None:
        submitted = await self.submit("long result")
        operation = submitted["operationId"]
        await self.worker._schedule_startable_operations()
        done = await self.wait_status(operation, "completed")
        report = done["finalReport"]
        self.assertTrue(report["truncated"])
        self.assertEqual(200_011, report["originalChars"])
        self.assertLess(report["returnedChars"], report["originalChars"])
        stored = json.loads(self.worker_service.storage.get_operation(operation)["final_report_json"])
        self.assertEqual("x" * 200_000 + "fixture end", stored["text"])

    async def test_cancel_waits_for_settle_after_abort_receipt(self) -> None:
        started = await self.submit("cancel")
        operation = started["operationId"]
        await self.worker._schedule_startable_operations()
        await self.wait_status(operation, "running", progress=True)
        command = await self.client.call("codex_interrupt_turn", {"operation_id": operation})
        interrupt = asyncio.create_task(self.worker._process_worker_commands())
        try:
            await self.wait_fixture("abort-received")
            self.assertEqual("running", (await self.status(operation))["status"])
            self.assertFalse(interrupt.done())
        finally:
            (self.root / "finish-abort").touch()
            await interrupt
        self.assertEqual("completed", (await self.client.call(
            "codex_get_worker_command_status", {"command_id": command["commandId"]},
        ))["status"])
        canceled = await self.wait_status(operation, "interrupted")
        self.assertTrue(canceled["turnStatus"]["terminalEvidence"]["trusted"])
        self.assertFalse(canceled.get("finalReport"))
        self.assertEqual(["get_state", "prompt", "abort"], [c["type"] for c in self.commands()])
        self.assert_processes_reaped()
        path, = self.session_files()
        self.assertEqual("cancel", path.read_text().splitlines()[-1])

    async def pending_questions(self, operation: str, **filters: object) -> list[dict]:
        result = await self.client.call("codex_list_pending_interactions", {"operation_id": operation, **filters})
        self.assertTrue(result["ok"], result)
        return result["interactions"]

    async def wait_question(self, operation: str, *, after: str | None = None) -> dict:
        async with asyncio.timeout(4):
            while True:
                for item in await self.pending_questions(operation):
                    if item["interactionId"] != after:
                        return item
                await asyncio.sleep(0.01)

    async def queue_answer(self, item: dict, answers: dict) -> str:
        result = await self.client.call("codex_answer_pending_interaction", {
            "interaction_id": item["interactionId"], "answers": answers,
        })
        self.assertTrue(result["ok"], result)
        return result["commandId"]

    async def command_status(self, command: str) -> dict:
        return await self.client.call("codex_get_worker_command_status", {"command_id": command})

    async def test_structured_questions_answer_original_pi_turn_on_owning_worker(self) -> None:
        other_worker = CentralWorker(self.service("worker"))
        started = await self.submit("questions")
        operation = started["operationId"]
        with movable_loop_clock() as advance:
            await self.worker._schedule_startable_operations()
            waiting = await self.wait_status(operation, "waiting_for_user_input")
            self.assertIsNone(waiting["runnerState"]["promptAcceptedAt"])
            self.assertEqual("waiting_for_user_input", waiting["turnStatus"]["status"])
            self.assertEqual("answer_pending_interaction", waiting["nextRecommendedAction"])
            self.assertEqual(0, PendingInteractionManager(self.client.storage).pending_count())
            advance(301)
        previous = None
        for method, expected_fields, value in (
            ("select", {"header": "Pick one", "options": ["A", "B"]}, "B"),
            ("confirm", {"question": "Proceed?", "options": ["Yes", "No"]}, ["No"]),
            ("input", {"placeholder": "Example"}, "你好"),
        ):
            item = await self.wait_question(operation, after=previous)
            previous = item["interactionId"]
            self.assertEqual("user_input", item["kind"])
            self.assertEqual("question_answers", item["answerSchema"]["type"])
            self.assertEqual(waiting["turnId"], item["turnId"])
            self.assertEqual(waiting["threadId"], item["threadId"])
            question, = item["questions"]
            self.assertEqual(method, question["type"])
            for name, expected in expected_fields.items():
                self.assertEqual(expected, question[name])
            self.assertIsNone(item["expiresAt"])
            self.assertEqual("waiting_for_user_input", (await self.status(operation))["status"])
            if method == "select":
                for wrong in ({"not-this-question": "B"}, {question["id"]: "not-an-option"}):
                    command = await self.queue_answer(item, wrong)
                    await self.worker._process_worker_commands()
                    self.assertEqual("failed", (await self.command_status(command))["status"])
                self.assertEqual(["get_state", "prompt"], [c["type"] for c in self.commands()])
            command = await self.queue_answer(item, {question["id"]: value})
            await other_worker._process_worker_commands()
            self.assertEqual("queued", (await self.command_status(command))["status"])
            await self.worker._process_worker_commands()
            self.assertEqual("completed", (await self.command_status(command))["status"])
        done = await self.wait_status(operation, "completed")
        self.assertEqual(waiting["turnId"], done["turnId"])
        self.assertEqual(waiting["threadId"], done["threadId"])
        pid, = (self.root / "launches").read_text().splitlines()
        self.assertEqual(f"{pid}:answered in original prompt", done["finalReport"]["text"])
        self.assertEqual([], await self.pending_questions(operation))
        self.assertEqual(3, len(await self.pending_questions(operation, status="answered")))
        self.assertEqual(["selection", "confirmation", "input"], [
            cmd["id"] for cmd in self.commands() if cmd["type"] == "extension_ui_response"
        ])

    async def test_cancel_pending_pi_question_rejects_late_answer_without_replay(self) -> None:
        started = await self.submit("cancel question")
        operation = started["operationId"]
        await self.worker._schedule_startable_operations()
        item = await self.wait_question(operation)
        interrupt = await self.client.call("codex_interrupt_turn", {"operation_id": operation})
        answer = await self.queue_answer(item, {item["questions"][0]["id"]: "late"})
        other_worker = CentralWorker(self.service("worker"))
        await other_worker._process_worker_commands()
        self.assertEqual("queued", (await self.command_status(interrupt["commandId"]))["status"])
        await self.worker._process_worker_commands()
        await self.wait_status(operation, "interrupted")
        self.assertEqual("completed", (await self.command_status(interrupt["commandId"]))["status"])
        self.assertEqual("failed", (await self.command_status(answer))["status"])
        self.assertEqual([], await self.pending_questions(operation))
        self.assertEqual([{"type": "extension_ui_response", "id": "input", "cancelled": True}], [
            cmd for cmd in self.commands() if cmd["type"] == "extension_ui_response"
        ])

    async def test_native_question_expiry_clears_pending_and_rejects_late_reply(self) -> None:
        started = await self.submit("expire question")
        operation = started["operationId"]
        await self.worker._schedule_startable_operations()
        item = await self.wait_question(operation)
        self.assertIsNotNone(item["expiresAt"])
        await self.wait_fixture("native-question-expired")
        await self.wait_status(operation, "running")
        self.assertEqual([], await self.pending_questions(operation))
        self.assertEqual(item["interactionId"], (await self.pending_questions(operation, status="expired"))[0]["interactionId"])
        answer = await self.queue_answer(item, {item["questions"][0]["id"]: "late"})
        await self.worker._process_worker_commands()
        self.assertEqual("failed", (await self.command_status(answer))["status"])
        (self.root / "finish-expired-question").touch()
        await self.wait_status(operation, "completed")
        self.assertEqual(["get_state", "prompt"], [cmd["type"] for cmd in self.commands()])

    async def test_explicit_turn_deadline_clears_pending_pi_question(self) -> None:
        with movable_loop_clock() as advance:
            started = await self.submit("deadline question", timeout_seconds=20)
            operation = started["operationId"]
            await self.worker._schedule_startable_operations()
            await self.wait_question(operation)
            advance(21)
            failed = await self.wait_status(operation, "failed")
        self.assertIn("timed out", failed["lastError"])
        self.assertEqual([], await self.pending_questions(operation))
        self.assertEqual(["get_state", "prompt"], [cmd["type"] for cmd in self.commands()])

    async def test_steer_runs_in_owning_worker_without_slot_and_matches_out_of_order_receipts(self) -> None:
        self.worker_service.config.max_active_turns_global = 1
        other_worker = CentralWorker(self.service("worker"))
        target = await self.start_steer_target()
        operation = target["operationId"]
        self.assertTrue(target["slotState"]["claimed"])
        first = await self.submit_steer(target, "queue first", client_request_id="pi-steer-first")
        first_id = first["operationId"]
        self.assertEqual("queued", first["status"])
        self.assertEqual("pending", first["steerState"]["outcome"])
        await other_worker._schedule_startable_operations()
        self.assertEqual("queued", (await self.status(first_id))["status"])
        self.assertNotIn(first_id, other_worker.service._operation_tasks)

        try:
            with patch.object(self.worker_service, "_validate_pi_cwd", wraps=self.worker_service._validate_pi_cwd) as validate_cwd:
                await self.worker._schedule_startable_operations()
                await self.wait_fixture("first-steer-received")
                validate_cwd.assert_not_called()
            pending = await self.status(first_id)
            self.assertEqual("pending", pending["steerState"]["outcome"])
            self.assertFalse(pending["steerState"]["accepted"])
            self.assertFalse(pending["slotState"]["claimed"])
            self.assertTrue(pending["slotState"]["controlOperation"])
            self.assertEqual(self.worker.worker_id, pending["queueState"]["workerId"])
            self.assertEqual([], self.worker_service.storage.list_resource_locks(operation_id=first_id))
            replay = await self.submit_steer(target, "queue first", client_request_id="pi-steer-first")
            self.assertEqual(first_id, replay["operationId"])
            self.assertTrue(replay["idempotent"])
            changed = await self.submit_steer(target, "different text", client_request_id="pi-steer-first")
            self.assertEqual("INVALID_ARGUMENT", changed["error"]["code"])

            second = await self.submit_steer(target, "handle second")
            await self.worker._schedule_startable_operations()
            for steer_id, disposition in ((first_id, "queued"), (second["operationId"], "handled")):
                done = await self.wait_status(steer_id, "completed")
                self.assertEqual("pi_rpc", done["runner"])
                self.assertEqual(1, done["attemptCount"])
                self.assertEqual({
                    "accepted": True, "outcome": "accepted", "disposition": disposition,
                    "targetThreadId": target["threadId"], "targetTurnId": target["turnId"],
                    "clientUserMessageId": None,
                }, done["steerState"])
                self.assertFalse(done.get("turnStatus"))
                self.assertEqual("none", done["nextRecommendedAction"])
            self.assertEqual("running", (await self.status(operation))["status"])
        finally:
            (self.root / "finish-steered").touch()
        done = await self.wait_status(operation, "completed")
        self.assertEqual(target["turnId"], done["turnId"])
        self.assertEqual(target["threadId"], done["threadId"])
        self.assertTrue(done["turnStatus"]["terminalEvidence"]["trusted"])
        pid, = (self.root / "launches").read_text().splitlines()
        self.assertEqual(f"{pid}:steer target", done["finalReport"]["text"])
        self.assert_processes_reaped()

        replay = await self.submit_steer(target, "queue first", client_request_id="pi-steer-first")
        self.assertEqual(first_id, replay["operationId"])
        self.assertEqual("queued", replay["steerState"]["disposition"])
        await self.worker._schedule_startable_operations()
        commands = self.commands()
        self.assertEqual(["get_state", "prompt", "steer", "steer"], [command["type"] for command in commands])
        self.assertEqual(["queue first", "handle second"], [command["message"] for command in commands[2:]])
        self.assertEqual(len(commands), len({command["id"] for command in commands}))

    async def test_worker_startup_does_not_treat_queued_steer_as_a_running_turn(self) -> None:
        target = await self.start_steer_target()
        pending = await self.submit_steer(target, "settle before receipt")
        steer_id = pending["operationId"]
        other_worker = CentralWorker(self.service("worker"))
        await other_worker._schedule_startable_operations()
        self.assertEqual("queued", (await self.status(steer_id))["status"])

        await self.worker._schedule_startable_operations()
        await self.wait_status(target["operationId"], "completed")
        receipt = await self.wait_status(steer_id, "failed")
        self.assertEqual("unknown", receipt["steerState"]["outcome"])
        self.assertEqual(["get_state", "prompt", "steer"], [command["type"] for command in self.commands()])

    async def test_foreign_pi_steers_do_not_fill_batch_or_write_scheduling(self) -> None:
        other_worker = CentralWorker(self.service("worker"))
        other_worker.service.config.max_active_turns_global = 1
        target = await self.start_steer_target()
        storage = other_worker.service.storage
        foreign = {}
        for index in range(50):
            steer = await self.submit_steer(target, f"foreign steer {index}")
            self.assertEqual("queued", steer["status"])
            steer_id = steer["operationId"]
            foreign[steer_id] = storage.get_operation_scheduling(steer_id)
        next_prompt = await self.submit("next prompt", dedup_policy="idempotency_only")

        await other_worker._schedule_startable_operations()

        self.assertEqual("global_slot_limit", storage.get_operation_scheduling(next_prompt["operationId"])["queued_reason"])
        for steer_id, before in foreign.items():
            self.assertEqual(before, storage.get_operation_scheduling(steer_id))
            self.assertEqual(0, storage.get_operation(steer_id)["attempt_count"])
            self.assertNotIn(steer_id, other_worker.service._operation_tasks)
        self.assertEqual(["get_state", "prompt"], [command["type"] for command in self.commands()])

    async def test_owned_pi_steer_batch_leaves_room_for_an_ordinary_prompt_in_the_same_pass(self) -> None:
        config = self.worker_service.config
        config.max_active_turns_global = 2
        config.max_active_turns_per_project = 2
        config.max_active_turns_per_agent = 2
        fake = FakeAppServer(self.worker_service.storage, first_message=None)
        self.worker_service._app_server = fake  # type: ignore[assignment]
        target = await self.start_steer_target()
        prompt = await self.submit("ordinary prompt", runner="codex_app_server", sandbox="read-only")
        self.assertEqual("queued", prompt["status"])
        # One more than the batch size also checks that the ordinary lane
        # cannot pick up the leftover Pi steer.
        steers = []
        for _ in range(51):
            steer = await self.submit_steer(target, "reject steer")
            self.assertEqual("queued", steer["status"])
            steers.append(steer["operationId"])

        await self.worker._schedule_startable_operations()

        self.assertEqual([*steers[:50], prompt["operationId"]], [
            operation_id for operation_id in self.worker_service._operation_tasks
            if operation_id != target["operationId"]
        ])
        await self.wait_status(prompt["operationId"], "running")
        self.assertEqual(1, len(fake.turn_start_calls))
        for steer_id in steers[:50]:
            receipt = await self.wait_status(steer_id, "failed")
            self.assertEqual("rejected", receipt["steerState"]["outcome"])
            self.assertEqual(1, receipt["attemptCount"])
        tail = await self.status(steers[-1])
        self.assertEqual("queued", tail["status"])
        self.assertEqual(0, tail["attemptCount"])
        self.assertEqual(50, sum(command["type"] == "steer" for command in self.commands()))

    async def test_registered_steer_route_is_not_starved_by_slot_blocked_prompts(self) -> None:
        self.worker_service.config.max_active_turns_global = 1
        target = await self.start_steer_target()
        for index in range(50):
            backlog = await self.submit(f"queued prompt {index}", dedup_policy="idempotency_only")
            self.assertEqual("queued", backlog["status"])

        with (
            patch("codex_control_plane_mcp.server.ToolService", return_value=self.client),
            patch("codex_control_plane_mcp.server.configure_logging"),
        ):
            server = StdioMcpServer()
        tools = (await server._handle_request("tools/list", {}))["tools"]
        tool = next(tool for tool in tools if tool["name"] == "codex_submit_task")
        fields = tool["inputSchema"]["properties"]
        self.assertIn("pi_rpc", fields["runner"]["enum"])
        self.assertIn("steer_turn", fields["operation_type"]["enum"])
        for field in ("thread_id", "expected_turn_id", "message", "client_request_id"):
            self.assertIn(field, fields)
        submitted = await server._handle_request("tools/call", {
            "name": "codex_submit_task",
            "arguments": {
                "runner": "pi_rpc", "operation_type": "steer_turn", "message": "reject steer",
                "thread_id": target["threadId"], "expected_turn_id": target["turnId"],
                "client_request_id": "registered-steer",
            },
        })
        self.assertFalse(submitted["isError"])
        await self.worker._schedule_startable_operations()
        receipt = await self.wait_status(submitted["structuredContent"]["operationId"], "failed")
        self.assertEqual("rejected", receipt["steerState"]["outcome"])
        self.assertEqual("running", (await self.status(target["operationId"]))["status"])
        self.assertEqual(["get_state", "prompt", "steer"], [command["type"] for command in self.commands()])

    async def test_steer_rejects_old_turn_wrong_binding_selection_and_ended_turn(self) -> None:
        other = self.root / "Another"
        other.mkdir()
        other_project = project_id_for_path(str(other))
        self.registry.write_text(json.dumps([
            {"project_id": self.project_id, "root_path": str(self.project)},
            {"project_id": other_project, "root_path": str(other)},
        ]))
        seed = await self.submit("seed")
        premature = await self.submit_steer(
            {"threadId": seed["threadId"], "turnId": f"pi:{seed['operationId']}"}, "must not send",
        )
        self.assertEqual("INVALID_ARGUMENT", premature["error"]["code"])
        await self.worker._schedule_startable_operations()
        old = await self.wait_status(seed["operationId"], "completed")
        target = await self.start_steer_target(operation_type="send_message", chat_id=old["threadId"])
        self.assertEqual(old["threadId"], target["threadId"])
        self.assertNotEqual(old["turnId"], target["turnId"])
        for invalid in (
            {"expected_turn_id": old["turnId"]}, {"thread_id": "pi:other-session"},
            {"project_id": other_project}, {"cwd": str(other)}, {"chat_id": "pi:other-session"},
            {"provider": "fixture", "model_id": "chosen"}, {"thinking_level": "high"},
        ):
            with self.subTest(invalid=invalid):
                rejected = await self.submit_steer(target, "must not send", **invalid)
                self.assertEqual("INVALID_ARGUMENT", rejected["error"]["code"])

        settling = await self.submit_steer(target, "settle before receipt")
        await self.worker._schedule_startable_operations()
        await self.wait_status(target["operationId"], "completed")
        receipt = await self.wait_status(settling["operationId"], "failed")
        self.assertEqual("unknown", receipt["steerState"]["outcome"])
        self.assertFalse(receipt["steerState"]["accepted"])
        self.assertIn("ended before a steer receipt", receipt["lastError"])
        ended = await self.submit_steer(target, "must not send")
        self.assertEqual("INVALID_ARGUMENT", ended["error"]["code"])
        await self.worker._schedule_startable_operations()
        self.assertEqual(["settle before receipt"], [c["message"] for c in self.commands() if c["type"] == "steer"])

    async def test_steer_worker_revalidates_ended_target_before_sending(self) -> None:
        started = await self.submit("first")
        await self.worker._schedule_startable_operations()
        await self.wait_fixture("agent-ended")
        target = await self.wait_status(started["operationId"], "running")
        submitted = await self.submit_steer(target, "must not send")
        self.assertEqual("queued", submitted["status"])
        (self.root / "finish-first").touch()
        await self.wait_status(target["operationId"], "completed")

        await self.worker._schedule_startable_operations()
        receipt = await self.wait_status(submitted["operationId"], "failed")
        self.assertEqual("not_sent", receipt["steerState"]["outcome"])
        self.assertFalse(receipt["steerState"]["accepted"])
        self.assertEqual(["get_state", "prompt"], [command["type"] for command in self.commands()])

    async def test_steer_errors_timeout_and_late_receipt_do_not_break_abort(self) -> None:
        target = await self.start_steer_target()
        operation = target["operationId"]
        for message, outcome, detail in (
            ("reject steer", "rejected", "Synthetic steer rejection"),
            ("malformed steer", "unknown", "unrecognized steer receipt"),
        ):
            with self.subTest(message=message):
                steer = await self.submit_steer(target, message)
                await self.worker._schedule_startable_operations()
                failed = await self.wait_status(steer["operationId"], "failed")
                self.assertEqual(outcome, failed["steerState"]["outcome"])
                self.assertFalse(failed["steerState"]["accepted"])
                self.assertIn(detail, failed["lastError"])
                self.assertEqual("running", (await self.status(operation))["status"])

        args = {"timeout_seconds": 2, "client_request_id": "pi-steer-timeout"}
        pending = await self.submit_steer(target, "hold for abort", **args)
        pending_id = pending["operationId"]
        await self.worker._schedule_startable_operations()
        await self.wait_fixture("first-steer-received")
        abort = await self.client.call("codex_interrupt_turn", {"operation_id": operation})
        interrupt = asyncio.create_task(self.worker._process_worker_commands())
        try:
            await self.wait_fixture("abort-received")
            self.assertEqual("starting_turn", (await self.status(pending_id))["status"])
            failed = await self.wait_status(pending_id, "failed")
            self.assertEqual("unknown", failed["steerState"]["outcome"])
            self.assertFalse(failed["steerState"]["accepted"])
            self.assertIn("before the timeout", failed["lastError"])
            (self.root / "release-late-steer").touch()
            await self.wait_fixture("abort-acknowledged")
            self.assertEqual("running", (await self.status(operation))["status"])
            self.assertFalse(interrupt.done())

            late = await self.submit_steer(target, "must not send during abort")
            await self.worker._schedule_startable_operations()
            receipt = await self.wait_status(late["operationId"], "failed")
            self.assertEqual("not_sent", receipt["steerState"]["outcome"])
        finally:
            (self.root / "release-late-steer").touch()
            (self.root / "finish-abort").touch()
            await interrupt
        canceled = await self.wait_status(operation, "interrupted")
        self.assertTrue(canceled["turnStatus"]["terminalEvidence"]["trusted"])
        self.assertEqual("completed", (await self.client.call(
            "codex_get_worker_command_status", {"command_id": abort["commandId"]},
        ))["status"])
        replay = await self.submit_steer(target, "hold for abort", **args)
        self.assertTrue(replay["idempotent"])
        self.assertEqual(pending_id, replay["operationId"])
        self.assertEqual("unknown", replay["steerState"]["outcome"])
        self.assertEqual(1, replay["attemptCount"])
        await self.worker._schedule_startable_operations()
        self.assertEqual(
            ["get_state", "prompt", "steer", "steer", "steer", "abort"],
            [command["type"] for command in self.commands()],
        )
        self.assert_processes_reaped()

    async def test_omitted_deadline_allows_start_and_persisted_resume_past_300_seconds(self) -> None:
        first = await self.submit("first")
        self.assertTrue(first["ok"], first)
        with movable_loop_clock() as advance:
            async def complete_past_default(submitted: dict, message: str) -> None:
                self.assertTrue(submitted["ok"], submitted)
                operation = submitted["operationId"]
                row = self.worker_service.storage.get_operation(operation)
                self.assertNotIn("timeout_seconds", json.loads(row["request_json"]))
                await self.worker._schedule_startable_operations()
                await self.wait_fixture("agent-ended")
                await self.wait_status(operation, "running")
                advance(301)
                # Let any expired deadline run before the fake sends agent_settled.
                await asyncio.sleep(0.01)
                self.assertEqual("running", (await self.status(operation))["status"])
                (self.root / "finish-first").touch()
                done = await self.wait_status(operation, "completed")
                self.assertEqual(first["chatId"], done["chatId"])
                self.assertTrue(done["finalReport"]["text"].endswith(message))
                (self.root / "finish-first").unlink()
                (self.root / "agent-ended").unlink()

            await complete_past_default(first, "first")
            resumed = await self.submit("deadline resume", operation_type="send_message", chat_id=first["chatId"])
            await complete_past_default(resumed, "deadline resume")
        self.assert_processes_reaped()
        self.assertEqual(["first", "deadline resume"], self.session_files()[0].read_text().splitlines()[1:])

    async def test_omitted_turn_deadline_still_bounds_subprocess_start(self) -> None:
        entered = asyncio.Event()

        async def hung_start(*args: object) -> None:
            entered.set()
            await asyncio.Future()

        with movable_loop_clock() as advance, patch.object(self.worker_service._pi_runner, "_start", hung_start):
            submitted = await self.submit("stalled subprocess start")
            await self.worker._schedule_startable_operations()
            await asyncio.wait_for(entered.wait(), timeout=4)
            advance(301)
            failed = await self.wait_status(submitted["operationId"], "failed")
        self.assertIn("timed out", failed["lastError"])
        self.assertFalse((self.root / "launches").exists())

    async def test_omitted_turn_deadline_still_bounds_missing_startup_rpc_replies(self) -> None:
        for rpc in ("get_state", "set_session_name", "prompt"):
            with self.subTest(rpc=rpc), movable_loop_clock() as advance:
                marker = self.root / f"drop-{rpc}"
                marker.touch()
                submitted = await self.submit(f"missing {rpc} reply", title="Name the session", dedup_policy="idempotency_only")
                await self.worker._schedule_startable_operations()
                await self.wait_fixture(marker.with_suffix(".received").name)
                advance(301)
                failed = await self.wait_status(submitted["operationId"], "failed")
                self.assertIn("timed out", failed["lastError"])
                self.assertFalse(failed["runnerState"]["promptAcceptedAt"])
                self.assert_processes_reaped()
                marker.unlink()

    async def test_omitted_turn_deadline_still_bounds_missing_steer_and_abort_receipts(self) -> None:
        with movable_loop_clock() as advance:
            target = await self.start_steer_target()
            operation = target["operationId"]
            advance(301)
            (self.root / "drop-steer").touch()
            steer = await self.submit_steer(target, "steer with no receipt")
            await self.worker._schedule_startable_operations()
            await self.wait_fixture("drop-steer.received")
            advance(301)
            receipt = await self.wait_status(steer["operationId"], "failed")
            self.assertEqual("unknown", receipt["steerState"]["outcome"])
            self.assertIn("before the timeout", receipt["lastError"])
            self.assertEqual("running", (await self.status(operation))["status"])
            (self.root / "drop-abort").touch()
            command = await self.client.call("codex_interrupt_turn", {"operation_id": operation})
            self.assertTrue(command["ok"], command)
            interrupt = asyncio.create_task(self.worker._process_worker_commands())
            try:
                await self.wait_fixture("drop-abort.received")
                advance(301)
                failed = await self.wait_status(operation, "failed")
                self.assertIn("timed out", failed["lastError"])
            finally:
                await interrupt
        self.assert_processes_reaped()
        self.assertEqual(["get_state", "prompt", "steer", "abort"], [command["type"] for command in self.commands()])

    async def test_explicit_timeout_outlasts_default_then_fails_once_without_replay(self) -> None:
        with movable_loop_clock() as advance:
            started = await self.submit("timeout", timeout_seconds=600, client_request_id="pi-timeout")
            operation = started["operationId"]
            await self.worker._schedule_startable_operations()
            await self.wait_status(operation, "running", progress=True)
            advance(301)
            await asyncio.sleep(0.01)
            self.assertEqual("running", (await self.status(operation))["status"])
            advance(300)
            failed = await self.wait_status(operation, "failed")
        self.assertEqual("Pi RPC timed out; the prompt was not retried.", failed["lastError"])
        self.assertEqual(1, failed["attemptCount"])
        self.assertFalse(failed.get("finalReport"))
        self.assert_processes_reaped()
        path, = self.session_files()
        self.assertEqual("timeout", path.read_text().splitlines()[-1])
        duplicate = await self.submit("timeout", timeout_seconds=600, client_request_id="pi-timeout")
        self.assertEqual(operation, duplicate["operationId"])
        self.assertEqual("failed", duplicate["status"])
        await self.worker._schedule_startable_operations()
        self.assertEqual(["get_state", "prompt"], [c["type"] for c in self.commands()])

        following = await self.submit("manual continuation", operation_type="send_message", chat_id=started["chatId"])
        await self.worker._schedule_startable_operations()
        await self.wait_status(following["operationId"], "completed")
        self.assertEqual([path], self.session_files())
        self.assertEqual(["timeout", "manual continuation"], path.read_text().splitlines()[1:])

    async def test_legacy_plane_session_is_reopened_in_place(self) -> None:
        first = await self.submit("previously saved")
        await self.worker._schedule_startable_operations()
        await self.wait_status(first["operationId"], "completed")
        await self.worker_service.close()

        # Recreate the old operation metadata and state-directory layout.
        operation = first["operationId"]
        path, = self.session_files()
        legacy = self.root / "pi-rpc" / "sessions" / f"{operation}.jsonl"
        legacy.parent.mkdir(parents=True)
        path.rename(legacy)
        row = self.client.storage.get_operation(operation)
        state = json.loads(row["result_json"])
        state.pop("_piSessionFile")
        self.client.storage.update_operation(operation, result_json=json.dumps(state))

        following = await self.submit("legacy continuation", operation_type="send_message", chat_id=first["chatId"])
        await CentralWorker(self.service("worker"))._schedule_startable_operations()
        done = await self.wait_status(following["operationId"], "completed")
        self.assertTrue(done["finalReport"]["text"].endswith(":previously saved|legacy continuation"))
        self.assertEqual([], self.session_files())
        self.assertEqual("legacy continuation", legacy.read_text().splitlines()[-1])

    async def test_no_replay_on_startup_protocol_or_provider_failure(self) -> None:
        missing = self.service("worker", binary=self.root / "nonexistent-pi")
        start_failure = await self.submit("no executable")
        operation = start_failure["operationId"]
        await CentralWorker(missing)._schedule_startable_operations()
        failed = await self.wait_status(operation, "failed")
        self.assertEqual(1, failed["attemptCount"])
        self.assertIsNone(failed["runnerState"]["promptAcceptedAt"])
        self.assertFalse((self.root / "launches").exists())

        for message, detail, settled in (
            ("invalid", "invalid or oversized JSONL", False),
            ("approval", "invalid confirm request", False),
            ("unknown interaction", "interaction blocked (unsupported request)", False),
            ("provider error", "Synthetic provider failure", True),
        ):
            with self.subTest(message=message):
                submitted = await self.submit(message)
                operation = submitted["operationId"]
                await self.worker._schedule_startable_operations()
                failed = await self.wait_status(operation, "failed")
                self.assertEqual(1, failed["attemptCount"])
                self.assertIn(detail, failed["lastError"])
                self.assertTrue(failed["runnerState"]["promptAcceptedAt"])
                self.assertEqual(settled, "terminalEvidence" in failed["turnStatus"])
                self.assertEqual([], failed["pendingInteractions"])
                self.assertFalse(failed.get("finalReport"))
        await self.worker._schedule_startable_operations()
        self.assertEqual(["invalid", "approval", "unknown interaction", "provider error"], [
            c["message"] for c in self.commands() if c["type"] == "prompt"
        ])
        self.assertFalse(any(c["type"] == "extension_ui_response" for c in self.commands()))

    async def test_startup_interaction_blocks_before_prompt_without_a_reply(self) -> None:
        (self.root / "startup-approval").touch()
        submitted = await self.submit("must not be sent")
        await self.worker._schedule_startable_operations()
        failed = await self.wait_status(submitted["operationId"], "failed")
        self.assertIn("Pi interaction blocked (select)", failed["lastError"])
        self.assertIn("no response was sent", failed["lastError"])
        self.assertIsNone(failed["runnerState"]["promptAcceptedAt"])
        self.assertNotIn("terminalEvidence", failed["turnStatus"])
        self.assertEqual(["get_state"], [c["type"] for c in self.commands()])

    async def test_bound_cwd_revalidated_before_launch_and_followup(self) -> None:
        self.registry.unlink()
        result = await self.submit("unregistered")
        self.assertEqual("CODEX_PROJECT_NOT_FOUND", result["error"]["code"])
        queued = await self.submit("original binding", project_id=None, cwd=str(self.project))
        another = self.root / "Another"
        another.mkdir()
        self.project.rmdir()
        self.project.symlink_to(another, target_is_directory=True)
        await self.worker._schedule_startable_operations()
        failed = await self.wait_status(queued["operationId"], "failed")
        self.assertIn("cwd no longer matches the session binding", failed["lastError"])
        self.assertFalse((self.root / "launches").exists())

        self.project.unlink()
        self.project.mkdir()
        first = await self.submit("first turn", project_id=None, cwd=str(self.project))
        await self.worker._schedule_startable_operations()
        await self.wait_status(first["operationId"], "completed")
        followup = {"operation_type": "send_message", "chat_id": first["chatId"], "client_request_id": "pi-followup"}
        wrong_target = await self.submit("wrong workdir", cwd=str(another), **followup)
        self.assertEqual("INVALID_ARGUMENT", wrong_target["error"]["code"])
        accepted = await self.submit("follow-up", **followup)
        self.project.rmdir()
        self.project.symlink_to(another, target_is_directory=True)
        for args in (followup, {**followup, "client_request_id": "new-request"}):
            result = await self.submit("follow-up", **args)
            self.assertEqual("INVALID_ARGUMENT", result["error"]["code"])
            self.assertIn("cwd no longer matches the session binding", result["error"]["message"])
        await self.worker._schedule_startable_operations()
        failed = await self.wait_status(accepted["operationId"], "failed")
        self.assertIn("cwd no longer matches the session binding", failed["lastError"])
        self.assertEqual(["first turn"], [c["message"] for c in self.commands() if c["type"] == "prompt"])

    async def test_unbound_or_malformed_session_header_rejected_before_relaunch(self) -> None:
        first = await self.submit("save a session")
        await self.worker._schedule_startable_operations()
        await self.wait_status(first["operationId"], "completed")
        await self.worker_service.close()
        path, = self.session_files()
        header, *entries = path.read_bytes().splitlines(keepends=True)
        foreign = json.dumps({**json.loads(header), "cwd": str(self.root)}).encode() + b"\n"
        for label, content, error in (
            ("foreign cwd", foreign + b"".join(entries), "not bound to the task cwd"),
            ("truncated header", header.rstrip()[:-1], "could not validate"),
        ):
            with self.subTest(label=label):
                path.write_bytes(content)
                following = await self.submit(f"do not send {label}", operation_type="send_message", chat_id=first["chatId"])
                await CentralWorker(self.service("worker"))._schedule_startable_operations()
                failed = await self.wait_status(following["operationId"], "failed")
                self.assertIn(error, failed["lastError"])
                self.assertEqual(1, len((self.root / "launches").read_text().splitlines()))

    async def test_opt_in_and_codex_only_controls_are_rejected_before_dispatch(self) -> None:
        disabled = self.service("client", enabled=False)
        result = await disabled.call("codex_submit_task", {
            "runner": "pi_rpc", "operation_type": "start_chat", "project_id": self.project_id, "message": "disabled",
        })
        self.assertEqual("INVALID_ARGUMENT", result["error"]["code"])
        for opts, code in (
            ({"sandbox": "workspace-write"}, "INVALID_ARGUMENT"),
            ({"approval_policy": "never"}, "INVALID_ARGUMENT"),
            ({"model": "codex-model"}, "INVALID_ARGUMENT"),
            ({"reasoning_effort": "high"}, "INVALID_ARGUMENT"),
            ({"operation_type": "send_message", "chat_id": "/untrusted/session.jsonl"}, "CODEX_THREAD_NOT_FOUND"),
        ):
            self.assertEqual(code, (await self.submit("must not dispatch", **opts))["error"]["code"])
        await self.worker._schedule_startable_operations()
        self.assertFalse((self.root / "launches").exists())

    async def test_queued_cancel_and_expired_attempt_do_not_send_prompts(self) -> None:
        queued = await self.submit("cancel me before dispatch")
        operation = queued["operationId"]
        await self.client.call("codex_interrupt_turn", {"operation_id": operation})
        await self.worker._process_worker_commands()
        canceled = await self.wait_status(operation, "interrupted")
        self.assertEqual(0, canceled["attemptCount"])

        previously_attempted = await self.submit("the worker disappeared mid-turn")
        operation = previously_attempted["operationId"]
        self.worker_service.storage.update_operation(
            operation, status="running", phase="running", attempt_count=1,
            turn_id=f"pi:{operation}", lease_owner="crashed-worker", lease_expires_at="2000-01-01T00:00:00+00:00",
        )
        await self.worker._schedule_startable_operations()
        failed = await self.wait_status(operation, "failed")
        self.assertEqual(1, failed["attemptCount"])
        self.assertIn("prompt was not retried", failed["lastError"])
        self.assertFalse((self.root / "launches").exists())

    async def test_inline_status_recovers_expired_pi_lease_once(self) -> None:
        inline = self.service("inline")
        for public_dispatch in (True, False):
            started = await self.submit("expired inline turn")
            operation = started["operationId"]
            inline.storage.update_operation(
                operation, status="running", phase="running", attempt_count=1,
                turn_id=f"pi:{operation}", lease_owner="crashed-worker", lease_expires_at="2000-01-01T00:00:00+00:00",
            )
            args = {"operation_id": operation}
            with patch.object(inline.storage, "fail_expired_pi_operations", wraps=inline.storage.fail_expired_pi_operations) as recover:
                status = (
                    await inline.call("codex_get_operation_status", args)
                    if public_dispatch else inline.codex_get_operation_status(args)
                )
            self.assertEqual("failed", status["status"])
            recover.assert_called_once()
        self.assertFalse((self.root / "launches").exists())

    async def test_empty_recovery_ticks_do_not_write_and_null_lease_is_not_replayed(self) -> None:
        submitted = await self.submit("partial lease then crash")
        operation = submitted["operationId"]
        storage = self.worker_service.storage
        trace: list[str] = []
        storage.update_operation(
            operation, status="running", phase="running", attempt_count=1,
            lease_owner="crashed-worker", lease_expires_at=None,
        )
        await self.worker._schedule_startable_operations()
        failed = await self.wait_status(operation, "failed")
        self.assertEqual(1, failed["attemptCount"])
        self.assertIn("prompt was not retried", failed["lastError"])
        storage.connection.set_trace_callback(trace.append)
        try:
            for _ in range(3):
                await self.worker._schedule_startable_operations()
        finally:
            storage.connection.set_trace_callback(None)
        self.assertEqual(3, sum("attempt_count > 0" in sql for sql in trace))
        self.assertFalse(any(sql.lstrip().split()[0] in {"BEGIN", "UPDATE", "COMMIT"} for sql in trace), trace)
        self.assertFalse((self.root / "launches").exists())
