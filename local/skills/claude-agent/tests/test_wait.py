import json
from pathlib import Path
import socket
import stat
import sys
import tempfile
import threading
import unittest
from unittest import mock
import uuid

with mock.patch.object(
    sys, "path", [str(Path(__file__).resolve().parents[1] / "scripts"), *sys.path]
):
    import _wait
    from _wait import RunEvents, wait_for_event


class WaitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.run_id = str(uuid.uuid4())
        self.events = RunEvents(self.temp.name, self.run_id)
        self.addCleanup(self.events.close)
        self.question = {
            "type": "question_required",
            "run_id": self.run_id,
            "request_id": "question-1",
            "input_sha256": "snapshot-hash",
            "tool_input": {"questions": [{"question": "Which format?"}]},
        }
        self.result = {
            "type": "result",
            "run_id": self.run_id,
            "status": "completed",
            "result": "Кедр",
        }

    def wait(self, timeout=2):
        return wait_for_event(self.temp.name, self.run_id, timeout)

    def test_request_survives_repeated_waits_until_resolved(self):
        self.events.publish(self.question)
        self.assertEqual(self.wait(), self.question)
        self.events.publish({"type": "progress", "text": "still waiting"})
        self.assertEqual(self.wait(), self.question)
        self.assertFalse((self.events.directory / "result.json").exists())
        self.events.clear_request()
        with self.assertRaises(TimeoutError):
            self.wait(0.05)
        self.events.publish(self.result)
        self.assertEqual(self.wait(), self.result)

    def test_saved_result_survives_owner_exit_with_private_permissions(self):
        endpoint = Path((self.events.directory / "endpoint").read_text())
        self.events.publish(self.result)
        self.events.close()
        self.assertFalse(endpoint.parent.exists())
        self.assertEqual(self.wait(), self.result)
        self.assertEqual(self.wait(), self.result)
        self.assertEqual(stat.S_IMODE(self.events.directory.stat().st_mode), 0o700)
        self.assertEqual(
            stat.S_IMODE((self.events.directory / "result.json").stat().st_mode), 0o600
        )

    def test_retention_failure_preserves_live_result_with_a_warning(self):
        result = {**self.result, "presentation_warnings": ["earlier warning"]}
        with mock.patch.object(_wait, "save", side_effect=OSError("disk full")):
            published = self.events.publish(result)
        self.assertEqual(published["status"], "completed")
        self.assertEqual(published["result"], result["result"])
        self.assertEqual(published["presentation_warnings"][0], "earlier warning")
        self.assertIn("disk full", published["presentation_warnings"][1])
        self.assertEqual(self.wait(), published)
        self.assertFalse((self.events.directory / "result.json").exists())
        self.events.close()
        with self.assertRaises(OSError):
            self.wait()

    def test_coalesced_wakeups_use_the_latest_request_state(self):
        for first, second in ((None, self.question), (self.question, None)):
            with self.subTest(first=first):
                accepted = threading.Event()
                before_drain = threading.Event()
                release = threading.Event()
                accept = socket.socket.accept
                recv = socket.socket.recv
                intercepted = False

                def accept_client(connection, *args):
                    client = accept(connection, *args)
                    if connection is self.events.listener:
                        accepted.set()
                    return client

                def pause_before_drain(connection, *args):
                    nonlocal intercepted
                    if connection is self.events.reader and not intercepted:
                        intercepted = True
                        before_drain.set()
                        if not release.wait(3):
                            raise TimeoutError("test did not release the listener")
                    return recv(connection, *args)

                def update(event):
                    if event is None:
                        self.events.clear_request()
                    else:
                        self.events.publish(event)

                self.events.clear_request()
                with self.assertRaises(TimeoutError):
                    self.wait(0.05)
                endpoint = (self.events.directory / "endpoint").read_text()
                with (
                    mock.patch.object(socket.socket, "accept", accept_client),
                    mock.patch.object(socket.socket, "recv", pause_before_drain),
                    socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client,
                ):
                    client.settimeout(2)
                    client.connect(endpoint)
                    try:
                        self.assertTrue(accepted.wait(2))
                        update(first)
                        self.assertTrue(before_drain.wait(2))
                        update(second)
                    finally:
                        release.set()
                    if second is None:
                        client.settimeout(0.1)
                        with self.assertRaises(TimeoutError):
                            client.recv(65536)
                        self.events.publish(self.question)
                    client.settimeout(2)
                    with client.makefile("rb") as stream:
                        self.assertEqual(json.loads(stream.readline()), self.question)
                self.events.check()

    def test_result_published_between_lookup_and_connect_is_not_lost(self):
        connect = socket.socket.connect

        def finish_before_connect(connection, address):
            self.events.publish(self.result)
            self.events.close()
            return connect(connection, address)

        with mock.patch.object(socket.socket, "connect", finish_before_connect):
            self.assertEqual(self.wait(), self.result)

    def test_unread_or_disconnected_waiter_cannot_block_other_waiters(self):
        endpoint = (self.events.directory / "endpoint").read_text()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as slow:
            slow.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024)
            slow.connect(endpoint)
            large = {**self.question, "tool_input": {"script": "Кедр" * 500000}}
            self.events.publish(large)
            self.assertEqual(self.wait(timeout=5), large)
        self.events.clear_request()
        self.events.publish(self.result)
        self.assertEqual(self.wait(), self.result)
        self.events.check()

    def test_closed_channel_does_not_return_a_stale_question_or_success(self):
        self.events.publish(self.question)
        self.events.close()
        with self.assertRaises(OSError):
            self.wait()

    def test_invalid_saved_result_is_an_error(self):
        self.events.close()
        path = self.events.directory / "result.json"
        for data in (
            "{",
            "null",
            json.dumps(self.question),
            json.dumps({**self.result, "run_id": str(uuid.uuid4())}),
        ):
            with self.subTest(data=data):
                path.write_text(data)
                with self.assertRaises(ValueError):
                    self.wait()

    def test_listener_startup_failure_is_reported_to_the_supervisor(self):
        with mock.patch.object(
            _wait.selectors, "DefaultSelector", side_effect=OSError("no descriptors")
        ):
            failed = RunEvents(self.temp.name, str(uuid.uuid4()))
            self.addCleanup(failed.close)
            failed.thread.join(timeout=2)
        self.assertFalse(failed.thread.is_alive())
        with self.assertRaisesRegex(OSError, "no descriptors"):
            failed.check()
