from dataclasses import asdict
import itertools
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import unittest
from unittest import mock

with mock.patch.object(
    sys, "path", [str(Path(__file__).resolve().parents[1] / "scripts"), *sys.path]
):
    from _contracts import Job, LatestResult, Outcome
    import _supervisor


class SupervisorTests(unittest.TestCase):
    def test_forced_cleanup_does_not_revisit_a_zombie_only_group(self):
        for ending in ("cancelled", "timed_out", "completed"):
            with self.subTest(ending=ending), tempfile.TemporaryDirectory() as root:
                job = Job(
                    session_id="test-session",
                    cwd=root,
                    config_dir=root,
                    prompt="Review this project",
                    cli_path="claude",
                    python=sys.executable,
                    idle_timeout=0.5 if ending == "timed_out" else 900,
                )
                lease_read, lease_write = os.pipe()
                job_read, job_write = os.pipe()
                stdout_read, stdout_write = os.pipe()
                stdout = os.fdopen(stdout_read, "rb")
                worker_output = os.fdopen(stdout_write, "wb", buffering=0)
                self.addCleanup(stdout.close)
                self.addCleanup(worker_output.close)
                with os.fdopen(job_write, "w") as request:
                    json.dump(asdict(job), request)
                if ending == "cancelled":
                    os.close(lease_write)
                else:
                    self.addCleanup(os.close, lease_write)
                if ending == "completed":
                    outcome = Outcome(
                        latest=LatestResult(
                            result="answer", is_error=False, subtype="success"
                        )
                    )
                    worker_output.write(
                        (json.dumps(outcome.to_event()) + "\n").encode()
                    )
                process = mock.Mock(
                    pid=12345,
                    stdout=stdout,
                    returncode=0 if ending == "completed" else None,
                )
                process.poll.side_effect = lambda: process.returncode
                killed = False
                signals = []
                late_signals = []

                def launch(*args, pass_fds, **kwargs):
                    self.addCleanup(os.close, os.dup(pass_fds[0]))
                    return process

                def killpg(pid, signum):
                    nonlocal killed
                    self.assertEqual(pid, process.pid)
                    if killed:
                        # macos rejects signals while only unreaped descendants remain
                        late_signals.append(signum)
                        raise PermissionError(1, "Operation not permitted")
                    signals.append(signum)
                    if signum == signal.SIGKILL:
                        killed = True
                        if process.returncode is None:
                            process.returncode = -signal.SIGKILL
                        worker_output.close()

                output = mock.Mock()
                with (
                    mock.patch.object(
                        sys, "argv", ["_supervisor.py", str(lease_read), str(job_read)]
                    ),
                    mock.patch.object(_supervisor.subprocess, "Popen", launch),
                    mock.patch.object(_supervisor.os, "killpg", killpg),
                    mock.patch.object(
                        _supervisor.time, "monotonic", side_effect=itertools.count()
                    ),
                    mock.patch.object(_supervisor, "EventOutput", return_value=output),
                ):
                    code = _supervisor.main()
                event = output.send.call_args.args[0]
                self.assertEqual(event["status"], ending, event)
                self.assertEqual(
                    code, {"cancelled": 130, "timed_out": 124, "completed": 0}[ending]
                )
                self.assertEqual(signals.count(signal.SIGKILL), 1)
                self.assertEqual(late_signals, [])
                process.wait.assert_called_once()

    def test_group_permission_errors_are_not_suppressed(self):
        error = PermissionError(1, "Operation not permitted")
        with (
            mock.patch.object(_supervisor.os, "killpg", side_effect=error),
            mock.patch.object(_supervisor, "group_is_finished", return_value=False),
        ):
            for operation in (
                lambda: _supervisor.signal_group(12345, signal.SIGKILL),
                lambda: _supervisor.group_exists(12345),
            ):
                with self.assertRaises(PermissionError):
                    operation()
