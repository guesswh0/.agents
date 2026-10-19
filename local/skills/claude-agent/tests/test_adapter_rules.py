import argparse
from dataclasses import asdict, replace
import json
from contextlib import redirect_stderr
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

import claude_agent_sdk as sdk

from sdk_messages import (
    SESSION,
    compact_boundary,
    result_message,
    stream_event,
    workflow_started,
    workflow_finished,
)

with mock.patch.object(
    sys, "path", [str(Path(__file__).resolve().parents[1] / "scripts"), *sys.path]
):
    from _contracts import Job, Outcome
    from _activity import Activity
    from _result import finalize
    from _sdk import Approvals, Clock, PendingRequest, Results
    import claude_task


class ActivityTests(unittest.TestCase):
    def test_only_meaningful_messages_count_as_activity(self):
        activity = Activity(sdk)
        for message, active in (
            (stream_event({"type": "ping"}), False),
            (
                stream_event(
                    {
                        "type": "content_block_delta",
                        "delta": {"type": "text_delta", "text": ""},
                    }
                ),
                False,
            ),
            (
                stream_event(
                    {
                        "type": "content_block_delta",
                        "delta": {"type": "text_delta", "text": "hello"},
                    }
                ),
                True,
            ),
            (
                stream_event(
                    {
                        "type": "content_block_delta",
                        "delta": {"type": "thinking_delta", "thinking": ""},
                    }
                ),
                True,
            ),
            (sdk.SystemMessage(subtype="init", data={}), True),
            (sdk.SystemMessage(subtype="compact_boundary", data={}), True),
            (sdk.SystemMessage(subtype="status", data={}), False),
            (sdk.AssistantMessage(content=[], model="main"), True),
            (sdk.UserMessage(content="tool result"), True),
            (workflow_started(), True),
            (workflow_finished(), True),
            (result_message(), True),
        ):
            with self.subTest(message=message):
                self.assertEqual(activity.observe(message), active)

    def test_task_progress_ignores_elapsed_time_and_repeated_state(self):
        activity = Activity(sdk)
        for tokens, uses, duration, active in (
            (1, 0, 10, True),
            (1, 0, 20, False),
            (2, 0, 30, True),
            (2, 1, 40, True),
        ):
            message = sdk.TaskProgressMessage(
                subtype="task_progress",
                data={},
                task_id="task",
                description="working",
                uuid="progress",
                session_id=SESSION,
                usage={
                    "total_tokens": tokens,
                    "tool_uses": uses,
                    "duration_ms": duration,
                },
            )
            with self.subTest(usage=message.usage):
                self.assertEqual(activity.observe(message), active)
        for patch, active in (
            ({"status": "running"}, True),
            ({"status": "running"}, False),
            ({"end_time": 10}, False),
            ({"status": "completed", "result": "done"}, True),
        ):
            with self.subTest(patch=patch):
                self.assertEqual(
                    activity.observe(
                        sdk.TaskUpdatedMessage(
                            subtype="task_updated",
                            data={},
                            task_id="task",
                            patch=patch,
                        )
                    ),
                    active,
                )


class AdapterRulesTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.job = Job(
            session_id=SESSION,
            cwd=str(self.root),
            config_dir=str(self.root),
            prompt="Review this project",
            cli_path="claude",
            python=sys.executable,
            title="Review",
            effort="high",
        )

    def observed(self, messages):
        results = Results(self.job, sdk)
        with mock.patch("_sdk.emit"):
            for message in messages:
                results.accept(message)
        return results.outcome(Approvals(self.job, Clock(), sdk))

    def test_pipe_roundtrip_preserves_job_and_partial_outcomes(self):
        job = replace(
            self.job, prompt="Кедр", context_window=253123, allow_command=["git diff *"]
        )
        decoded = Job(**json.loads(json.dumps(asdict(job))))
        self.assertEqual(decoded, job)
        self.assertEqual(decoded.base["requested_model"], job.model)
        self.assertNotIn("base", asdict(job))
        self.assertNotIn("prompt_file", asdict(job))
        complete = self.observed(
            [workflow_started(), compact_boundary(), result_message(result="Кедр")]
        )
        for outcome in (complete, Outcome(reason="dependency_missing"), Outcome()):
            with self.subTest(outcome=outcome):
                restored = Outcome.from_event(
                    json.loads(json.dumps(outcome.to_event()))
                )
                self.assertEqual(restored, outcome)
        event = complete.to_event()
        event["assistant_modelz"] = []
        with self.assertRaises(TypeError):
            Outcome.from_event(event)

    def test_sdk_metrics_keep_the_latest_snapshot_without_summing_messages(self):
        usage = {
            "input_tokens": 12,
            "output_tokens": 7,
            "cache_creation_input_tokens": 20,
            "cache_read_input_tokens": 300,
            "cache_creation": {"ephemeral_5m_input_tokens": 20},
        }
        model_usage = {
            "main": {"inputTokens": 10, "outputTokens": 5},
            "auxiliary": {"inputTokens": 2, "outputTokens": 2},
        }
        latest = result_message(
            usage=usage,
            model_usage=model_usage,
            num_turns=4,
            duration_ms=800,
            duration_api_ms=500,
        )
        outcome = self.observed(
            [
                result_message(usage={"input_tokens": 10000, "output_tokens": 1000}),
                sdk.AssistantMessage(
                    content=[], model="main", message_id="same", usage=usage
                ),
                sdk.AssistantMessage(
                    content=[], model="main", message_id="same", usage=usage
                ),
                latest,
                latest,
            ]
        )
        outcome = Outcome.from_event(json.loads(json.dumps(outcome.to_event())))
        event, _ = finalize(self.job, outcome)
        self.assertEqual(
            event["metrics"]["sdk_result"],
            {
                "usage": usage,
                "model_usage": model_usage,
                "num_turns": 4,
                "duration_ms": 800,
                "duration_api_ms": 500,
            },
        )
        self.assertEqual(event["summary"]["tokens"], 339)

    def test_missing_metrics_remain_unknown_and_sdk_zeroes_are_preserved(self):
        for outcome, expected_compactions in (
            (None, None),
            (Outcome(reason="dependency_missing"), None),
            (self.observed([]), []),
        ):
            with self.subTest(outcome=outcome):
                event, _ = finalize(self.job, outcome)
                self.assertEqual(
                    event["metrics"],
                    {"sdk_result": None, "compactions": expected_compactions},
                )
        event, _ = finalize(
            self.job,
            self.observed(
                [
                    result_message(
                        usage=None,
                        model_usage=None,
                        num_turns=0,
                        duration_ms=0,
                        duration_api_ms=0,
                        is_error=True,
                        subtype="error_during_execution",
                    )
                ]
            ),
        )
        self.assertEqual(event["status"], "failed")
        self.assertEqual(
            event["metrics"]["sdk_result"],
            {
                "usage": None,
                "model_usage": None,
                "num_turns": 0,
                "duration_ms": 0,
                "duration_api_ms": 0,
            },
        )

    def test_compactions_require_native_confirmation_and_deduplicate_only_ids(self):
        confirmed = compact_boundary()
        anonymous = compact_boundary(uuid=None, compact_metadata=None)
        results = Results(self.job, sdk)
        with mock.patch("_sdk.emit") as emit:
            for message in (
                sdk.SystemMessage(subtype="init", data={"context_window": 300000}),
                sdk.AssistantMessage(
                    content=[sdk.TextBlock(text="Compaction completed")], model="main"
                ),
                confirmed,
                confirmed,
                compact_boundary(uuid="compact-2"),
                compact_boundary(session_id="other", uuid="foreign"),
                anonymous,
                anonymous,
            ):
                results.accept(message)
            emit.assert_not_called()
        outcome = results.outcome(Approvals(self.job, Clock(), sdk), reason="cancelled")
        event, _ = finalize(self.job, outcome)
        self.assertEqual(event["status"], "cancelled")
        self.assertIsNone(event["metrics"]["sdk_result"])
        self.assertEqual(
            event["metrics"]["compactions"],
            [
                {
                    "uuid": "compact-1",
                    "compact_metadata": confirmed.data["compact_metadata"],
                },
                {
                    "uuid": "compact-2",
                    "compact_metadata": confirmed.data["compact_metadata"],
                },
                {"uuid": None, "compact_metadata": None},
                {"uuid": None, "compact_metadata": None},
            ],
        )

    def test_result_status_and_export_follow_adapter_rules(self):
        success = result_message(result="answer")
        for outcome, overrides, status, code in (
            (self.observed([success]), {}, "completed", 0),
            (self.observed([]), {}, "failed", 1),
            (
                self.observed([result_message(is_error=True, result="error")]),
                {},
                "failed",
                1,
            ),
            (
                self.observed(
                    [result_message(permission_denials=[{"tool_name": "Bash"}])]
                ),
                {},
                "needs_permission",
                3,
            ),
            (None, {"reason": "dependency_missing"}, "dependency_missing", 2),
            (Outcome(approval_ending=("denied", "closed")), {}, "denied", 3),
            (Outcome(approval_ending=("timed_out", "expired")), {}, "timed_out", 124),
            (self.observed([success]), {"reason": "cancelled"}, "cancelled", 130),
            (self.observed([success]), {"reason": "timed_out"}, "timed_out", 124),
        ):
            with self.subTest(status=status, outcome=outcome):
                event, exit_code = finalize(self.job, outcome, **overrides)
                self.assertEqual((event["status"], exit_code), (status, code))
                if status != "completed":
                    self.assertIsNone(event["answer_file"])
                if outcome is None:
                    self.assertIsNone(event["summary"]["tokens"])

    def test_workflow_requires_completion_and_a_later_synthesis(self):
        self.job = replace(self.job, workflow=True)
        start, finish, answer = (
            workflow_started(),
            workflow_finished(),
            result_message(result="synthesis"),
        )
        for messages, status in (
            ([answer], "workflow_not_started"),
            ([start, answer], "incomplete"),
            ([start, answer, finish], "incomplete"),
            ([start, workflow_finished(status="failed"), answer], "incomplete"),
            ([start, finish, answer], "completed"),
        ):
            with self.subTest(messages=messages):
                event, _ = finalize(self.job, self.observed(messages))
                self.assertEqual(event["status"], status)
                self.assertIsNone(event["answer_file"])

    def test_result_metadata_uses_main_agent_and_checks_session(self):
        observation = self.observed(
            [
                sdk.AssistantMessage(content=[], model="main"),
                sdk.AssistantMessage(
                    content=[], model="child", parent_tool_use_id="tool"
                ),
                sdk.AssistantMessage(content=[], model="<synthetic>"),
                result_message(model_usage={"main": {}, "auxiliary": {}}),
            ]
        )
        event, _ = finalize(self.job, observation)
        self.assertEqual(
            event["summary"]["configurations"], [{"model": "main", "effort": "high"}]
        )
        with self.assertRaisesRegex(ValueError, "different session"):
            self.observed([result_message(session_id="other")])

    def test_presentation_failures_do_not_lose_success_or_raw_answer(self):
        answer = "# Ответ\r\n\n`x < y`\n"
        for workflow, summary_fails, export_fails in (
            (False, True, False),
            (False, False, True),
            (False, True, True),
            (True, True, False),
        ):
            with self.subTest(
                workflow=workflow, summary=summary_fails, export=export_fails
            ):
                import _result
                import _presentation

                self.job = replace(self.job, workflow=workflow)
                messages = [workflow_started(), workflow_finished()] if workflow else []
                outcome = self.observed([*messages, result_message(result=answer)])
                metrics = "workflow_summaries" if workflow else "tokens"
                with (
                    mock.patch.object(
                        _presentation,
                        metrics,
                        wraps=getattr(_presentation, metrics),
                        **(
                            {"side_effect": RuntimeError("summary unavailable")}
                            if summary_fails
                            else {}
                        ),
                    ),
                    mock.patch.object(
                        _result,
                        "save_answer",
                        wraps=_result.save_answer,
                        **(
                            {"side_effect": OSError("export unavailable")}
                            if export_fails
                            else {}
                        ),
                    ),
                ):
                    event, exit_code = finalize(self.job, outcome)
                self.assertEqual((event["status"], exit_code), ("completed", 0))
                self.assertEqual(event["result"], answer)
                self.assertTrue(event["presentation_warnings"])
                if export_fails or workflow:
                    self.assertIsNone(event["answer_file"])
                else:
                    self.assertEqual(
                        Path(event["answer_file"]).read_bytes(), answer.encode()
                    )
                if summary_fails:
                    self.assertIsNone(event["summary"]["tokens"])

    def test_reply_validation_checks_identity_and_preserves_question(self):
        approvals = Approvals(self.job, Clock(), sdk)
        question = {
            "questions": [
                {"question": "Format?"},
                {"question": "Sections?", "multiSelect": True},
            ]
        }
        request = PendingRequest("AskUserQuestion", question, "digest")

        def parse(reply):
            line = json.dumps({"type": "answer", **request.reference, **reply})
            return approvals.parse_reply(request, line)

        valid = {"Format?": "Custom text", "Sections?": ["Summary", "Details"]}
        self.assertEqual(
            parse({"answers": valid, "questions": []}).updated_input,
            {**question, "answers": valid},
        )
        self.assertEqual(
            parse({"response": "Use defaults"}).updated_input,
            {**question, "response": "Use defaults"},
        )
        for reply in (
            {"answers": valid, "request_id": "stale"},
            {"answers": valid, "input_sha256": "changed"},
            {"type": "approval", "decision": "approve"},
            {"decision": "skip", "message": {"reason": "invalid"}},
            {},
            {"answers": {"Format?": "JSON"}},
            {"answers": {**valid, "extra": "x"}},
            {"answers": {**valid, "Format?": ["JSON"]}},
            {"answers": {**valid, "Sections?": []}},
            {"answers": {**valid, "Sections?": [True]}},
            {"response": " "},
            {"response": "general", "answers": valid},
        ):
            with self.subTest(reply=reply), self.assertRaises(ValueError):
                parse(reply)
        for line in (b"{", b"\xff", b"[]", b"null"):
            with self.subTest(line=line), self.assertRaises(ValueError):
                approvals.parse_reply(request, line)
        self.assertEqual(parse({"decision": "skip"}).behavior, "deny")
        self.assertIsNone(approvals.ending)
        self.assertEqual(approvals.denials, [])

    def test_cli_context_bounds_and_timeout_alias(self):
        self.assertIsNone(claude_task.context_window_tokens("-1"))
        for value in ("100000", "1000000"):
            self.assertEqual(claude_task.context_window_tokens(value), int(value))
        for value in ("99999", "1000001", "0", "-2", "native", "text"):
            with (
                self.subTest(value=value),
                self.assertRaises((argparse.ArgumentTypeError, ValueError)),
            ):
                claude_task.context_window_tokens(value)
        with mock.patch.object(
            sys, "argv", ["claude_task.py", "--cwd", ".", "--timeout", "12"]
        ):
            args = claude_task.parse_args()
            self.assertEqual(args.idle_timeout, 12)
            self.assertEqual(args.context_window, 300000)
        with (
            mock.patch.object(
                sys, "argv", ["claude_task.py", "--cwd", ".", "--context-window", "0"]
            ),
            redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as error,
        ):
            claude_task.parse_args()
        self.assertEqual(error.exception.code, 2)
