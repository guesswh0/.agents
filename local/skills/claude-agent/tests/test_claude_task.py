import json
import importlib.util
import os
from pathlib import Path
import selectors
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
import uuid


ROOT = Path(__file__).resolve().parents[1]
ADAPTER = ROOT / "scripts" / "claude_task.py"
TESTS = Path(__file__).resolve().parent


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.project = self.root / "project with spaces"
        self.project.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        fake = self.bin / "claude"
        fake.write_text(
            "#!"
            + sys.executable
            + '\nimport os,signal,time\nfrom pathlib import Path\nsignal.signal(signal.SIGTERM,signal.SIG_IGN)\nPath("child.pid").write_text(str(os.getpid()))\ntime.sleep(60)\n'
        )
        fake.chmod(0o755)
        self.env = {
            **os.environ,
            "PATH": str(self.bin) + os.pathsep + os.environ["PATH"],
            "CLAUDE_CONFIG_DIR": str(self.root / "config"),
            "PYTHONPATH": os.pathsep.join(
                [str(TESTS / "worker_bootstrap"), str(TESTS)]
            ),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        self.brief = self.root / "brief.txt"
        self.brief.write_text("Review this project")
        self.command = [
            sys.executable,
            "-B",
            str(ADAPTER),
            "--cwd",
            str(self.project),
            "--prompt-file",
            str(self.brief),
        ]
        self.processes = []
        self.addCleanup(self.cleanup_processes)

    def cleanup_processes(self):
        for process in self.processes:
            if process.poll() is None:
                process.terminate()
            try:
                process.communicate(timeout=6)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate(timeout=6)
        for name in ["child.pid", "sdk.pid", "holder.pid"]:
            path = self.project / name
            if path.exists():
                try:
                    os.kill(int(path.read_text()), signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def start(self, *args, case="success", requests=None):
        process = subprocess.Popen(
            [*self.command, *args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={
                **self.env,
                "ADAPTER_TEST_SCENARIO": case,
                "ADAPTER_TEST_REQUESTS": json.dumps(requests),
            },
            start_new_session=True,
            bufsize=0,
        )
        self.processes.append(process)
        return process

    def next_event(self, process, desired, timeout=8):
        deadline = time.monotonic() + timeout
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while time.monotonic() < deadline:
                if not selector.select(max(0, deadline - time.monotonic())):
                    break
                line = process.stdout.readline()
                if not line:
                    break
                event = json.loads(line)
                if event["type"] == desired:
                    return event
        self.fail(f"no {desired} event")

    def decision(self, process, event, decision="approve", **overrides):
        message = {
            "type": "approval",
            "request_id": event["request_id"],
            "input_sha256": event["input_sha256"],
            "decision": decision,
            **overrides,
        }
        process.stdin.write((json.dumps(message) + "\n").encode())
        process.stdin.flush()

    def finish(self, process, timeout=8, *, input=None):
        output, errors = process.communicate(input=input, timeout=timeout)
        events = [json.loads(line) for line in output.splitlines()]
        self.assertFalse(any(event["type"].startswith("_") for event in events))
        results = [event for event in events if event["type"] == "result"]
        self.assertEqual(len(results), 1, (events, errors.decode()))
        self.assertEqual(
            sum(
                event["type"] in ("approval_required", "question_required")
                for event in events
            ),
            0,
            events,
        )
        self.assertNotIn(b"Traceback", errors)
        result = results[0]
        if result["status"] not in ("invalid_input", "history_unwritable"):
            self.assertTrue(
                {
                    "result",
                    "models",
                    "workflows",
                    "permission_denials",
                    "summary",
                    "metrics",
                    "answer_file",
                    "presentation_warnings",
                }
                <= result.keys(),
                result,
            )
            self.assertTrue(
                {
                    "title",
                    "kind",
                    "configurations",
                    "tokens",
                    "duration_ms",
                    "agent_count",
                    "workflows",
                }
                <= result["summary"].keys(),
                result,
            )
            if process.returncode >= 0:
                self.assertEqual(
                    process.returncode,
                    {
                        "completed": 0,
                        "dependency_missing": 2,
                        "denied": 3,
                        "needs_permission": 3,
                        "timed_out": 124,
                        "cancelled": 130,
                    }.get(result["status"], 1),
                )
        return result

    def wait_for_file(self, name):
        path = self.project / name
        deadline = time.monotonic() + 5
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(path.exists())
        return int(path.read_text())

    def assert_stopped(self, pid, timeout=3):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.02)
        self.fail(f"process {pid} is still running")

    def test_normal_result_and_literal_prompt(self):
        prompt = "/compact\nКедр @/tmp/reference.md $(touch injected) `touch injected`"
        self.brief.write_text(prompt)
        process = self.start("--model", "opus", "--effort", "low")
        started = self.next_event(process, "started")
        result = self.finish(process)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(str(uuid.UUID(started["run_id"])), started["run_id"])
        self.assertEqual(result["run_id"], started["run_id"])
        self.assertEqual(self.finish_wait(self.start_wait(result["run_id"])), result)
        returned = json.loads(result["result"])
        self.assertEqual(returned["prompt"], prompt)
        self.assertFalse((self.project / "injected").exists())
        options = returned["options"]
        self.assertEqual(options["cwd"], str(self.project))
        self.assertEqual(options["setting_sources"], ["user", "project", "local"])
        self.assertEqual(
            options["system_prompt"], {"type": "preset", "preset": "claude_code"}
        )
        self.assertIsNone(options["permission_mode"])
        self.assertEqual(options["model"], "opus")
        self.assertEqual(options["effort"], "low")
        self.assertTrue(options["verbatim_prompts"])

    def test_stdin_brief_supports_waiting_for_the_result(self):
        prompt = "Review the literal brief from stdin: Кедр"
        result = self.finish(self.start("--prompt-file", "-"), input=prompt.encode())
        self.assertEqual(result["status"], "completed")
        self.assertEqual(json.loads(result["result"])["prompt"], prompt)
        self.assertEqual(self.finish_wait(self.start_wait(result["run_id"])), result)

    def test_metrics_are_retained_without_waking_wait_and_reset_on_resume(self):
        process = self.start(case="controlled_metrics")
        run_id = self.next_event(process, "started")["run_id"]
        self.wait_for_file("metrics-ready")
        self.assertEqual(
            self.finish_wait(self.start_wait(run_id, 0.1))["type"], "wait_timeout"
        )
        (self.project / "release-result").touch()
        result = self.finish(process)
        expected = {
            "sdk_result": {
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 20,
                    "cache_read_input_tokens": 30,
                    "cache_creation_input_tokens": 40,
                },
                "model_usage": {
                    "claude-test": {"inputTokens": 100, "outputTokens": 20}
                },
                "num_turns": 4,
                "duration_ms": 800,
                "duration_api_ms": 500,
            },
            "compactions": [
                {
                    "uuid": "compact-1",
                    "compact_metadata": {"trigger": "auto", "pre_tokens": 300123},
                }
            ],
        }
        self.assertEqual(result["metrics"], expected)
        self.assertEqual(result["summary"]["tokens"], 190)
        self.assertEqual(self.finish_wait(self.start_wait(run_id)), result)
        saved = (
            Path(self.env["CLAUDE_CONFIG_DIR"])
            / "claude-agent"
            / "runs"
            / run_id
            / "result.json"
        )
        self.assertEqual(json.loads(saved.read_text()), result)
        resumed = self.finish(self.start("--resume", result["session_id"]))
        self.assertNotEqual(resumed["run_id"], run_id)
        self.assertEqual(resumed["metrics"]["compactions"], [])
        self.assertEqual(resumed["metrics"]["sdk_result"]["num_turns"], 1)
        self.assertEqual(resumed["summary"]["tokens"], 190)

    def test_model_and_effort_only_override_when_requested(self):
        cases = [
            ([], None, None),
            (["--model", "sonnet"], "sonnet", None),
            (["--effort", "high"], None, "high"),
        ]
        for arguments, model, effort in cases:
            with self.subTest(arguments=arguments):
                result = self.finish(self.start(*arguments))
                self.assertEqual(result["status"], "completed")
                options = json.loads(result["result"])["options"]
                self.assertEqual(options["model"], model)
                self.assertEqual(options["effort"], effort)
                self.assertEqual(result["requested_model"], model)
                self.assertEqual(result["effort"], effort)

    def test_default_context_window_is_session_scoped_on_new_and_resumed_runs(self):
        config = Path(self.env["CLAUDE_CONFIG_DIR"])
        config.mkdir()
        settings = config / "settings.json"
        original = (
            '{"autoCompactEnabled": false, "autoCompactWindow": 500000, '
            '"env": {"DISABLE_COMPACT": "1", '
            '"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "600000"}}\n'
        )
        settings.write_text(original)
        self.env.update(
            DISABLE_COMPACT="1",
            DISABLE_AUTO_COMPACT="1",
            CLAUDE_CODE_AUTO_COMPACT_WINDOW="700000",
        )
        for arguments in ([], ["--resume", str(uuid.uuid4())]):
            with self.subTest(arguments=arguments):
                result = self.finish(self.start(*arguments))
                self.assertEqual(result["status"], "completed")
                options = json.loads(result["result"])["options"]
                expected_env = {
                    "DISABLE_COMPACT": "0",
                    "DISABLE_AUTO_COMPACT": "0",
                    "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "300000",
                }
                self.assertEqual(
                    json.loads(options["settings"]),
                    {
                        "autoCompactEnabled": True,
                        "env": expected_env,
                    },
                )
                self.assertEqual(
                    options["env"], {"CLAUDE_CONFIG_DIR": str(config), **expected_env}
                )
                self.assertEqual(settings.read_text(), original)
                self.assertEqual(self.env["DISABLE_COMPACT"], "1")
                self.assertEqual(self.env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"], "700000")
                self.assertEqual(
                    options["setting_sources"], ["user", "project", "local"]
                )

    def test_answer_export_is_verbatim_and_resume_preserves_previous_answer(self):
        session = str(uuid.uuid4())
        first = self.finish(self.start("--resume", session, "--title", "Проверка API"))
        options = json.loads(first["result"])["options"]
        self.assertEqual(first["session_id"], session)
        self.assertEqual(options["resume"], session)
        self.assertIsNone(options["session_id"])
        path = Path(first["answer_file"])
        self.assertEqual(path.read_bytes(), first["result"].encode("utf-8"))
        self.assertTrue(path.is_relative_to(Path(self.env["CLAUDE_CONFIG_DIR"])))
        self.assertEqual(first["summary"]["title"], "Проверка API")
        self.assertEqual(first["summary"]["tokens"], 190)
        self.assertGreaterEqual(first["summary"]["duration_ms"], 0)
        self.brief.write_text("A different task")
        second = self.finish(self.start("--resume", session))
        self.assertNotEqual(second["answer_file"], first["answer_file"])
        self.assertEqual(path.read_bytes(), first["result"].encode("utf-8"))
        self.assertEqual(
            Path(second["answer_file"]).read_bytes(), second["result"].encode("utf-8")
        )

    def test_context_window_override_does_not_persist_on_resume(self):
        config = Path(self.env["CLAUDE_CONFIG_DIR"])
        config.mkdir()
        settings = config / "settings.json"
        original = '{"autoCompactEnabled": false, "autoCompactWindow": 500000}\n'
        settings.write_text(original)
        self.env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = "500000"
        first = self.finish(self.start("--context-window", "253123"))
        options = json.loads(first["result"])["options"]
        self.assertEqual(options["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"], "253123")
        self.assertEqual(
            json.loads(options["settings"])["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"],
            "253123",
        )
        repeated = self.finish(
            self.start("--resume", first["session_id"], "--context-window", "253123")
        )
        options = json.loads(repeated["result"])["options"]
        self.assertEqual(options["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"], "253123")
        self.assertEqual(
            json.loads(options["settings"])["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"],
            "253123",
        )
        second = self.finish(self.start("--resume", first["session_id"]))
        options = json.loads(second["result"])["options"]
        self.assertEqual(options["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"], "300000")
        self.assertEqual(
            json.loads(options["settings"])["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"],
            "300000",
        )
        self.assertEqual(settings.read_text(), original)
        self.assertEqual(self.env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"], "500000")

    def test_no_window_override_leaves_claude_configuration_in_control(self):
        config = Path(self.env["CLAUDE_CONFIG_DIR"])
        config.mkdir()
        settings = config / "settings.json"
        original = '{"autoCompactWindow": 500000}\n'
        settings.write_text(original)
        for inherited in (None, "600000"):
            if inherited is None:
                self.env.pop("CLAUDE_CODE_AUTO_COMPACT_WINDOW", None)
            else:
                self.env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = inherited
            for resume in ([], ["--resume", str(uuid.uuid4())]):
                with self.subTest(inherited=inherited, resume=resume):
                    result = self.finish(self.start("--context-window", "-1", *resume))
                    self.assertEqual(result["status"], "completed")
                    options = json.loads(result["result"])["options"]
                    self.assertNotIn("CLAUDE_CODE_AUTO_COMPACT_WINDOW", options["env"])
                    self.assertNotIn(
                        "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
                        json.loads(options["settings"])["env"],
                    )
                    self.assertTrue(
                        json.loads(options["settings"])["autoCompactEnabled"]
                    )
                    self.assertEqual(settings.read_text(), original)
                    self.assertEqual(
                        self.env.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW"), inherited
                    )

    def test_worker_crash_has_a_summary(self):
        result = self.finish(self.start(case="crash"))
        self.assertEqual(result["status"], "failed")
        self.assertIsNone(result["summary"]["tokens"])
        self.assertIsNone(result["answer_file"])
        self.assertEqual(result["metrics"], {"sdk_result": None, "compactions": None})

    def test_unset_config_directory_stays_unset_for_native_auth(self):
        spec = importlib.util.spec_from_file_location("entrypoint", ADAPTER)
        module = importlib.util.module_from_spec(spec)
        with mock.patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
            spec.loader.exec_module(module)
        environment = {
            key: value for key, value in self.env.items() if key != "CLAUDE_CONFIG_DIR"
        }
        with (
            mock.patch.dict(os.environ, environment, clear=True),
            mock.patch.object(module.Path, "home", return_value=self.root),
            mock.patch.object(sys, "argv", [str(ADAPTER), *self.command[3:]]),
        ):
            job = module.prepare(module.parse_args())
        self.assertEqual(job.claude_env, {})

    def test_tool_profiles_and_shell_rules(self):
        result = self.finish(
            self.start("--access", "edit", "--allow-command", "git diff *")
        )
        options = json.loads(result["result"])["options"]
        self.assertIn("Write", options["tools"])
        self.assertIn("Bash(git diff *)", options["allowed_tools"])
        self.assertNotIn("Bash", options["allowed_tools"])
        self.assertNotIn("Workflow", options["tools"])

    def test_none_profile_and_mode_override(self):
        result = self.finish(
            self.start("--access", "none", "--permission-mode", "auto")
        )
        options = json.loads(result["result"])["options"]
        self.assertEqual(options["tools"], ["AskUserQuestion"])
        self.assertNotIn("AskUserQuestion", options["allowed_tools"])
        self.assertEqual(options["permission_mode"], "auto")

    def test_empty_brief_does_not_start_sdk(self):
        self.brief.write_text(" \n")
        self.assertEqual(self.finish(self.start())["status"], "invalid_input")
        self.assertFalse((self.project / "sdk.pid").exists())

    def test_history_preflight_does_not_start_sdk(self):
        Path(self.env["CLAUDE_CONFIG_DIR"]).write_text("not a directory")
        self.assertEqual(self.finish(self.start())["status"], "history_unwritable")
        self.assertFalse((self.project / "sdk.pid").exists())

    def test_workflow_summary_reads_native_metrics_without_exporting_answers(self):
        result = self.finish(
            self.start(
                "--workflow",
                "--effort",
                "high",
                case="workflow_metrics",
            )
        )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["summary"]["tokens"], 123)
        self.assertEqual(result["summary"]["duration_ms"], 500)
        self.assertEqual(result["metrics"]["sdk_result"]["usage"]["input_tokens"], 100)
        self.assertEqual(result["metrics"]["sdk_result"]["duration_ms"], 0)
        phase = result["summary"]["workflows"][0]["phases"][0]
        self.assertEqual(phase["title"], "Check")
        self.assertEqual(phase["duration_ms"], 400)
        self.assertEqual(phase["configurations"], [{"model": "worker", "effort": None}])
        self.assertFalse(result["presentation_warnings"])
        self.assertIsNone(result["answer_file"])
        self.assertFalse(
            (Path(self.env["CLAUDE_CONFIG_DIR"]) / "claude-agent" / "answers").exists()
        )
        self.assertEqual(self.finish_wait(self.start_wait(result["run_id"])), result)

    def test_requested_approval_waits_for_exact_reply_and_final_synthesis(self):
        process = self.start("--workflow", "--permission-mode", "auto", case="workflow")
        event = self.next_event(process, "approval_required")
        self.assertFalse((self.project / "approved-0.json").exists())
        self.decision(process, event, request_id="wrong")
        self.next_event(process, "control_error")
        self.assertFalse((self.project / "approved-0.json").exists())
        self.decision(process, event, input_sha256="wrong")
        self.next_event(process, "control_error")
        self.decision(process, event)
        result = self.finish(process)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["result"], "finished")
        self.assertEqual(result["workflows"]["task-0"]["status"], "completed")

    def test_approval_cannot_be_reused(self):
        process = self.start("--workflow", case="workflow_twice")
        first = self.next_event(process, "approval_required")
        self.decision(process, first)
        second = self.next_event(process, "approval_required")
        self.assertNotEqual(first["request_id"], second["request_id"])
        self.decision(process, first)
        self.next_event(process, "control_error")
        self.assertFalse((self.project / "approved-1.json").exists())
        self.decision(process, second)
        self.assertEqual(self.finish(process)["status"], "completed")

    def test_script_path_is_frozen_before_approval(self):
        script = self.project / "workflow.js"
        script.write_text("return 'original'")
        process = self.start("--workflow", case="workflow_file")
        event = self.next_event(process, "approval_required")
        script.write_text("return 'changed'")
        self.decision(process, event)
        self.assertEqual(self.finish(process)["status"], "completed")
        approved = json.loads((self.project / "approved-0.json").read_text())
        self.assertEqual(approved["script"], "return 'original'")
        self.assertNotIn("scriptPath", approved)

    def test_closed_approval_channel_rejects_retries(self):
        for ending in ("deny", "eof", "timeout"):
            with self.subTest(ending=ending):
                process = self.start(
                    "--workflow", "--approval-timeout", "0.3", case="workflow_retry"
                )
                event = self.next_event(process, "approval_required")
                if ending == "deny":
                    self.decision(process, event, "deny")
                elif ending == "timeout":
                    process.wait(timeout=3)
                result = self.finish(process)
                self.assertEqual(
                    result["status"], "timed_out" if ending == "timeout" else "denied"
                )
                self.assertEqual(process.returncode, 124 if ending == "timeout" else 3)
                self.assertEqual(len(result["permission_denials"]), 2)
                self.assertEqual(
                    result["permission_denials"][0]["reason"],
                    result["permission_denials"][1]["reason"],
                )
                self.assertFalse((self.project / "approved-1.json").exists())

    def test_queued_requests_observe_closed_approval_channel(self):
        for ending in ("deny", "eof", "timeout"):
            with self.subTest(ending=ending):
                ready = self.project / "concurrent-ready"
                ready.unlink(missing_ok=True)
                process = self.start(
                    "--workflow",
                    "--approval-timeout",
                    "0.5",
                    case="workflow_concurrent",
                )
                event = self.next_event(process, "approval_required")
                deadline = time.monotonic() + 3
                while not ready.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(ready.exists())
                if ending == "deny":
                    self.decision(process, event, "deny")
                elif ending == "timeout":
                    process.wait(timeout=3)
                result = self.finish(process)
                self.assertEqual(
                    result["status"], "timed_out" if ending == "timeout" else "denied"
                )
                self.assertEqual(process.returncode, 124 if ending == "timeout" else 3)
                self.assertEqual(
                    json.loads((self.project / "decisions.json").read_text()),
                    ["deny", "deny"],
                )

    def question(self):
        return {
            "name": "AskUserQuestion",
            "input": {
                "questions": [
                    {
                        "question": "Which format?",
                        "header": "Format",
                        "options": [{"label": "Text"}, {"label": "JSON"}],
                        "multiSelect": False,
                    },
                    {
                        "question": "Which sections?",
                        "header": "Sections",
                        "options": [{"label": "Summary"}, {"label": "Details"}],
                        "multiSelect": True,
                    },
                ],
            },
        }

    def reply(self, process, event, **fields):
        message = {
            "type": "answer",
            "request_id": event["request_id"],
            "input_sha256": event["input_sha256"],
            **fields,
        }
        process.stdin.write((json.dumps(message) + "\n").encode())
        process.stdin.flush()

    def handled(self, index):
        return json.loads((self.project / f"handled-{index}.json").read_text())

    def test_native_tool_requests_are_relayed_without_workflow(self):
        requests = [
            {
                "name": "Read",
                "input": {"file_path": "data.txt", "scriptPath": "literal"},
            },
            {"name": "Write", "input": {"file_path": "result.txt", "content": "value"}},
            {"name": "Bash", "input": {"command": "git diff --stat"}},
            {"name": "mcp__example__lookup", "input": {"id": "item-1"}},
        ]
        process = self.start(
            "--access",
            "edit",
            "--allow-command",
            "git diff *",
            case="interaction",
            requests=requests,
        )
        for index, request in enumerate(requests):
            event = self.next_event(process, "approval_required")
            self.assertEqual(event["tool_name"], request["name"])
            self.assertEqual(event["tool_use_id"], f"call-{index}")
            self.assertEqual(event["tool_input"], request["input"])
            self.decision(process, event, updated_input={"injected": True})
        self.assertEqual(self.finish(process)["status"], "completed")
        for index, request in enumerate(requests):
            self.assertEqual(self.handled(index)["updated_input"], request["input"])

    def test_tool_denial_does_not_close_other_requests(self):
        request = {"name": "Read", "input": {"file_path": "data.txt"}}
        process = self.start(case="interaction", requests=[request, request])
        first = self.next_event(process, "approval_required")
        self.decision(process, first, "deny", message="Use the public copy instead")
        second = self.next_event(process, "approval_required")
        self.assertNotEqual(first["request_id"], second["request_id"])
        self.decision(process, first)
        self.next_event(process, "control_error")
        self.decision(process, second)
        self.assertEqual(self.finish(process)["status"], "needs_permission")
        self.assertEqual(self.handled(0)["behavior"], "deny")
        self.assertEqual(self.handled(0)["message"], "Use the public copy instead")
        self.assertEqual(self.handled(1)["behavior"], "allow")

    def test_questions_preserve_input_and_accept_free_text_and_multi_select(self):
        request = self.question()
        answers = {
            "Which format?": "Custom Markdown",
            "Which sections?": ["Summary", "Details"],
        }
        process = self.start("--access", "none", case="interaction", requests=[request])
        event = self.next_event(process, "question_required")
        self.assertEqual(event["tool_name"], "AskUserQuestion")
        self.assertEqual(event["tool_input"], request["input"])
        self.reply(
            process, event, answers=answers, questions=[{"question": "injected"}]
        )
        self.assertEqual(self.finish(process)["status"], "completed")
        self.assertEqual(
            self.handled(0)["updated_input"], {**request["input"], "answers": answers}
        )

    def test_skipping_question_keeps_channel_open(self):
        request = self.question()
        process = self.start(case="interaction", requests=[request, request])
        first = self.next_event(process, "question_required")
        self.reply(process, first, decision="skip")
        second = self.next_event(process, "question_required")
        self.reply(process, second, response="Use the defaults")
        self.assertEqual(self.finish(process)["status"], "needs_permission")
        self.assertEqual(self.handled(0)["behavior"], "deny")
        self.assertEqual(self.handled(1)["behavior"], "allow")

    def test_questions_and_permissions_share_one_channel(self):
        requests = [
            self.question(),
            {"name": "Read", "input": {"file_path": "data.txt"}},
        ]
        process = self.start(case="interaction", requests=requests)
        question = self.next_event(process, "question_required")
        self.reply(process, question, type="approval", decision="approve")
        self.next_event(process, "control_error")
        self.reply(process, question, response=" ")
        self.next_event(process, "control_error")
        self.assertFalse((self.project / "handled-0.json").exists())
        self.reply(process, question, response="Read the current data")
        permission = self.next_event(process, "approval_required")
        self.reply(process, question, response="Read the current data")
        self.next_event(process, "control_error")
        self.decision(process, permission)
        self.assertEqual(self.finish(process)["status"], "completed")

    def test_input_channel_closure_and_timeout_reject_later_requests(self):
        for request, event_type in (
            (self.question(), "question_required"),
            ({"name": "Read", "input": {"file_path": "data.txt"}}, "approval_required"),
        ):
            for ending in ("eof", "timeout"):
                with self.subTest(tool=request["name"], ending=ending):
                    process = self.start(
                        "--input-timeout",
                        "0.2",
                        case="interaction",
                        requests=[request, request],
                    )
                    self.next_event(process, event_type)
                    if ending == "timeout":
                        process.wait(timeout=3)
                    result = self.finish(process)
                    self.assertEqual(
                        result["status"],
                        "timed_out" if ending == "timeout" else "denied",
                    )
                    self.assertEqual(self.handled(0)["behavior"], "deny")
                    self.assertEqual(self.handled(1)["behavior"], "deny")

    def test_parent_signals_stop_sdk_and_claude(self):
        for signum in [signal.SIGTERM, signal.SIGHUP, signal.SIGKILL]:
            with self.subTest(signal=signum):
                for name in ["sdk.pid", "child.pid"]:
                    (self.project / name).unlink(missing_ok=True)
                process = self.start(case="stubborn")
                child = self.wait_for_file("child.pid")
                sdk = self.wait_for_file("sdk.pid")
                if signum == signal.SIGKILL:
                    os.killpg(process.pid, signum)
                else:
                    process.send_signal(signum)
                result = self.finish(process)
                self.assertEqual(result["status"], "cancelled", result)
                self.assert_stopped(child)
                self.assert_stopped(sdk)

    def test_signal_during_timeout_cleanup_keeps_json_and_stops_children(self):
        process = self.start("--timeout", "1", case="stubborn")
        child = self.wait_for_file("child.pid")
        time.sleep(1.2)
        process.send_signal(signal.SIGTERM)
        result = self.finish(process)
        self.assertEqual(result["status"], "timed_out")
        self.assert_stopped(child)

    @unittest.skipUnless(sys.platform == "darwin", "Darwin zombie-group semantics")
    def test_zombie_only_group_without_forced_kill_preserves_result(self):
        for ending in ("completed", "cancelled", "timed_out"):
            with self.subTest(ending=ending):
                for name in ("holder.pid", "sdk.pid"):
                    (self.project / name).unlink(missing_ok=True)
                args = ("--idle-timeout", "1") if ending == "timed_out" else ()
                process = self.start(*args, case=f"zombie_group_{ending}")
                holder = self.wait_for_file("holder.pid")
                sdk = self.wait_for_file("sdk.pid")
                try:
                    if ending == "cancelled":
                        process.send_signal(signal.SIGTERM)
                    result = self.finish(process)
                    self.assertEqual(result["status"], ending, result)
                    self.assert_stopped(sdk)
                finally:
                    os.kill(holder, signal.SIGTERM)
                    self.assert_stopped(holder)

    def test_watchdog_runs_while_host_stdout_is_blocked(self):
        process = self.start("--workflow", "--idle-timeout", "1", case="blocked_host")
        child = self.wait_for_file("child.pid")
        sdk = self.wait_for_file("sdk.pid")
        self.assert_stopped(sdk, timeout=6)
        self.assert_stopped(child)
        result = self.finish(process)
        self.assertEqual(result["status"], "timed_out")
        self.assertEqual(process.returncode, 124)

    def test_hidden_thinking_outlives_timeout(self):
        result = self.finish(self.start("--idle-timeout", "2", case="hidden_thinking"))
        self.assertEqual(result["status"], "completed")
        self.assertGreaterEqual(result["summary"]["duration_ms"], 3000)

    def test_parent_loss_stops_children_while_host_stdout_is_blocked(self):
        for signum in (signal.SIGTERM, signal.SIGKILL):
            with self.subTest(signal=signum):
                for name in ("sdk.pid", "child.pid"):
                    (self.project / name).unlink(missing_ok=True)
                process = self.start(
                    "--workflow", "--idle-timeout", "60", case="blocked_host"
                )
                child = self.wait_for_file("child.pid")
                sdk = self.wait_for_file("sdk.pid")
                process.send_signal(signum)
                self.assert_stopped(sdk, timeout=5)
                self.assert_stopped(child)
                self.assertEqual(self.finish(process)["status"], "cancelled")

    def test_timeout_starts_from_last_activity(self):
        process = self.start("--idle-timeout", "0.4", case="hidden_thinking_then_idle")
        result = self.finish(process)
        self.assertEqual(result["status"], "timed_out")
        self.assertEqual(process.returncode, 124)
        self.assertIn("No Claude activity", result["error"])
        self.assertGreaterEqual(result["summary"]["duration_ms"], 1400)

    def test_watchdog_stops_a_blocked_sdk_event_loop(self):
        process = self.start("--idle-timeout", "0.4", case="blocked_event_loop")
        pid = self.wait_for_file("sdk.pid")
        result = self.finish(process)
        self.assertEqual(result["status"], "timed_out")
        self.assertEqual(process.returncode, 124)
        self.assertEqual(result["summary"]["title"], "Review this project")
        self.assertIsNone(result["summary"]["tokens"])
        self.assertIsNone(result["summary"]["duration_ms"])
        self.assertIsNone(result["answer_file"])
        self.assert_stopped(pid)

    def test_watchdog_stops_worker_that_hangs_after_returning_answer(self):
        process = self.start("--idle-timeout", "0.4", case="blocked_exit")
        pid = self.wait_for_file("sdk.pid")
        result = self.finish(process)
        self.assertEqual(result["status"], "timed_out")
        self.assertTrue(result["result"])
        self.assertEqual(result["summary"]["tokens"], 190)
        self.assertIsNone(result["answer_file"])
        self.assert_stopped(pid)

    def test_success_survives_cleanup_of_remaining_children(self):
        process = self.start(case="orphan_child")
        child = self.wait_for_file("child.pid")
        result = self.finish(process)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(process.returncode, 0)
        self.assertIsNotNone(result["answer_file"])
        self.assert_stopped(child)

    def test_answer_resets_the_idle_budget_after_user_wait(self):
        process = self.start(
            "--idle-timeout", "0.4", case="slow_question", requests=[self.question()]
        )
        event = self.next_event(process, "question_required")
        time.sleep(0.5)
        self.assertIsNone(process.poll())
        self.reply(process, event, response="Use the defaults")
        self.assertEqual(self.finish(process)["status"], "completed")

    def start_wait(self, run_id, timeout=10):
        process = subprocess.Popen(
            [
                sys.executable,
                "-B",
                str(ADAPTER),
                "wait",
                run_id,
                "--timeout",
                str(timeout),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.env,
        )
        self.processes.append(process)
        return process

    def finish_wait(self, process, code=0, timeout=3):
        output, errors = process.communicate(timeout=timeout)
        self.assertEqual(process.returncode, code, errors.decode())
        self.assertEqual(errors, b"")
        events = [json.loads(line) for line in output.splitlines()]
        self.assertEqual(len(events), 1)
        return events[0]

    def test_wait_delivers_question_and_result_without_consuming_main_channel(self):
        process = self.start(case="controlled_interaction", requests=[self.question()])
        run_id = self.next_event(process, "started")["run_id"]
        waiter = self.start_wait(run_id)
        (self.project / "release-question").touch()
        question = self.finish_wait(waiter)
        self.assertEqual(question, self.next_event(process, "question_required"))
        self.assertEqual(self.finish_wait(self.start_wait(run_id)), question)
        self.reply(process, question, response="Text", input_sha256="wrong")
        self.next_event(process, "control_error")
        self.assertEqual(self.finish_wait(self.start_wait(run_id)), question)
        self.reply(process, question, response="Text")
        self.next_event(process, "answer_accepted")
        self.wait_for_file("interaction-complete")
        self.assertEqual(
            self.finish_wait(self.start_wait(run_id, 0.1))["type"], "wait_timeout"
        )
        waiter = self.start_wait(run_id)
        (self.project / "release-result").touch()
        result = self.finish_wait(waiter)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result, self.finish(process))
        self.assertEqual(self.finish_wait(self.start_wait(run_id)), result)

    def test_wait_timeout_and_cancellation_leave_claude_and_stdin_alive(self):
        marker = self.project / "wait-accepted"
        self.env["ADAPTER_TEST_WAIT_ACCEPT"] = str(marker)
        process = self.start(case="controlled_interaction", requests=[self.question()])
        run_id = self.next_event(process, "started")["run_id"]
        self.assertEqual(
            self.finish_wait(self.start_wait(run_id, 0.1)),
            {"type": "wait_timeout", "run_id": run_id},
        )
        self.wait_for_file(f"{marker.name}.1")
        for index, stop in enumerate((signal.SIGTERM, signal.SIGINT), start=2):
            with self.subTest(signal=stop):
                waiter = self.start_wait(run_id)
                self.wait_for_file(f"{marker.name}.{index}")
                self.assertIsNone(waiter.poll())
                waiter.send_signal(stop)
                if stop == signal.SIGINT:
                    self.assertEqual(
                        self.finish_wait(waiter, code=130),
                        {"type": "wait_cancelled", "run_id": run_id},
                    )
                else:
                    self.assertEqual(waiter.communicate(timeout=3), (b"", b""))
                    self.assertEqual(waiter.returncode, -signal.SIGTERM)
                self.assertIsNone(process.poll())
        (self.project / "release-question").touch()
        question = self.finish_wait(self.start_wait(run_id))
        self.next_event(process, "question_required")
        self.reply(process, question, response="Continue")
        (self.project / "release-result").touch()
        self.assertEqual(self.finish(process)["status"], "completed")

    def test_wait_overflow_is_structured_and_leaves_owner_alive(self):
        process = self.start(case="controlled_interaction", requests=[])
        run_id = self.next_event(process, "started")["run_id"]
        event = self.finish_wait(self.start_wait(run_id, 1e300), code=2)
        self.assertEqual(event["type"], "wait_error")
        self.assertEqual(event["run_id"], run_id)
        self.assertIsNone(process.poll())
        (self.project / "release-question").touch()
        (self.project / "release-result").touch()
        self.assertEqual(self.finish(process)["status"], "completed")

    def test_wait_retention_failure_does_not_lose_the_main_result(self):
        self.env["ADAPTER_TEST_RESULT_SAVE_ERROR"] = "1"
        result = self.finish(self.start())
        self.assertEqual(result["status"], "completed")
        self.assertEqual(json.loads(result["result"])["prompt"], self.brief.read_text())
        self.assertTrue(
            any(
                "test result retention failure" in warning
                for warning in result["presentation_warnings"]
            )
        )
        directory = (
            Path(self.env["CLAUDE_CONFIG_DIR"])
            / "claude-agent"
            / "runs"
            / result["run_id"]
        )
        self.assertFalse((directory / "result.json").exists())
        event = self.finish_wait(self.start_wait(result["run_id"]), code=2)
        self.assertEqual(event["type"], "wait_error")

    def test_unread_wait_client_does_not_block_supervisor_input_timeout(self):
        marker = self.project / "wait-accepted"
        self.env["ADAPTER_TEST_WAIT_ACCEPT"] = str(marker)
        process = self.start(
            "--input-timeout",
            "2",
            "--idle-timeout",
            "1",
            case="controlled_large_question",
            requests=[self.question()],
        )
        run_id = self.next_event(process, "started")["run_id"]
        directory = (
            Path(self.env["CLAUDE_CONFIG_DIR"]) / "claude-agent" / "runs" / run_id
        )
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024)
            client.connect((directory / "endpoint").read_text())
            self.wait_for_file(f"{marker.name}.1")
            (self.project / "release-result").touch()
            (self.project / "release-question").touch()
            question = self.next_event(process, "question_required")
            self.assertEqual(
                len(question["tool_input"]["questions"][0]["question"]), 1000000
            )
            process.wait(timeout=5)
            result = self.finish(process)
            self.assertEqual(result["status"], "timed_out")
            self.assertIn("User input wait expired", result["error"])
            self.assertEqual(self.finish_wait(self.start_wait(run_id)), result)
        self.assert_stopped(self.wait_for_file("sdk.pid"))

    def test_wait_clears_denied_permission_and_preserves_denial(self):
        request = {"name": "Read", "input": {"file_path": "private.txt"}}
        process = self.start(case="controlled_interaction", requests=[request])
        run_id = self.next_event(process, "started")["run_id"]
        (self.project / "release-question").touch()
        permission = self.finish_wait(self.start_wait(run_id))
        self.next_event(process, "approval_required")
        self.decision(process, permission, "deny", message="Not allowed")
        self.wait_for_file("interaction-complete")
        self.assertEqual(
            self.finish_wait(self.start_wait(run_id, 0.1))["type"], "wait_timeout"
        )
        (self.project / "release-result").touch()
        result = self.finish_wait(self.start_wait(run_id))
        self.assertEqual(result["status"], "needs_permission")
        self.assertEqual(self.handled(0)["behavior"], "deny")
        self.assertEqual(result, self.finish(process))

    def test_wait_replays_terminal_failure_and_resume_has_a_new_run_id(self):
        first = self.finish(self.start(case="crash"))
        self.assertEqual(first["status"], "failed")
        self.assertEqual(self.finish_wait(self.start_wait(first["run_id"])), first)
        second = self.finish(self.start("--resume", first["session_id"]))
        self.assertEqual(first["session_id"], second["session_id"])
        self.assertNotEqual(first["run_id"], second["run_id"])
        self.assertEqual(self.finish_wait(self.start_wait(second["run_id"])), second)

    def test_wait_parent_loss_still_cleans_up_sdk_and_children(self):
        process = self.start(case="stubborn")
        run_id = self.next_event(process, "started")["run_id"]
        child = self.wait_for_file("child.pid")
        sdk = self.wait_for_file("sdk.pid")
        waiter = self.start_wait(run_id)
        process.kill()
        result = self.finish_wait(waiter, timeout=6)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result, self.finish(process))
        self.assert_stopped(child)
        self.assert_stopped(sdk)

    def test_wait_unknown_run_is_not_a_task_result(self):
        event = self.finish_wait(self.start_wait(str(uuid.uuid4())), code=2)
        self.assertEqual(event["type"], "wait_error")

    def test_wait_preserves_input_and_idle_timeouts_as_terminal_results(self):
        process = self.start(
            "--input-timeout",
            "1.5",
            "--idle-timeout",
            "1",
            case="interaction",
            requests=[self.question()],
        )
        run_id = self.next_event(process, "started")["run_id"]
        self.next_event(process, "question_required")
        process.wait(timeout=4)
        result = self.finish(process)
        self.assertEqual(result["status"], "timed_out")
        self.assertIn("User input wait expired", result["error"])
        self.assertEqual(self.finish_wait(self.start_wait(run_id)), result)
        (self.project / "sdk.pid").unlink()
        process = self.start("--idle-timeout", "1", case="blocked_event_loop")
        run_id = self.next_event(process, "started")["run_id"]
        sdk = self.wait_for_file("sdk.pid")
        result = self.finish_wait(self.start_wait(run_id), timeout=6)
        self.assertEqual(result["status"], "timed_out")
        self.assertIn("No Claude activity", result["error"])
        self.assertEqual(self.finish(process), result)
        self.assert_stopped(sdk)


if __name__ == "__main__":
    unittest.main()
