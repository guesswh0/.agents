import base64
import json
from pathlib import Path
import sys
import unittest
from unittest import mock

import claude_agent_sdk as sdk
from claude_agent_sdk._internal.message_parser import parse_message
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

from sdk_messages import SESSION, result_message


ROOT = Path(__file__).resolve().parents[1]
with mock.patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
    from _contracts import Job
    from _sdk import run


def image_read_event(image_size):
    data = base64.b64encode(b"x" * image_size).decode("ascii")
    return {
        "type": "user",
        "session_id": SESSION,
        "message": {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "read-image",
                    "content": [
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": "image/png",
                                "data": data,
                            },
                        }
                    ],
                }
            ],
        },
        "toolUseResult": {
            "type": "image",
            "file": {"base64": data, "type": "image/png", "originalSize": image_size},
        },
    }


async def read_events(events, options):
    wire = "".join(json.dumps(event) + "\n" for event in events)

    async def chunks():
        for offset in range(0, len(wire), 64 * 1024):
            yield wire[offset : offset + 64 * 1024]

    transport = SubprocessCLITransport(prompt="Read image", options=options)
    transport._process = mock.Mock(wait=mock.AsyncMock(return_value=0))
    transport._stdout_stream = chunks()
    return [event async for event in transport.read_messages()]


class SDKBufferTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_buffer_rejects_chunked_image_event(self):
        event = image_read_event(475_000)
        self.assertGreater(len(json.dumps(event)), 1024 * 1024)
        with self.assertRaises(sdk.CLIJSONDecodeError) as error:
            await read_events([event], sdk.ClaudeAgentOptions())
        self.assertIn(
            "JSON message exceeded maximum buffer size of 1048576 bytes",
            error.exception.line,
        )

    async def test_adapter_parses_chunked_image_and_following_event(self):
        job = Job(
            session_id=SESSION,
            cwd=str(ROOT),
            config_dir=str(ROOT),
            prompt="Read image",
            cli_path="claude",
            python=sys.executable,
        )
        for image_size in (475_000, 5 * 1024 * 1024):
            with self.subTest(image_size=image_size):
                events = [
                    image_read_event(image_size),
                    {"type": "system", "subtype": "status", "status": None},
                ]
                parsed = []

                async def query(prompt, options):
                    parsed.extend(await read_events(events, options))
                    for event in parsed:
                        yield parse_message(event)
                    yield result_message(result="image read")

                with mock.patch.object(sdk, "query", query), mock.patch("_sdk.emit"):
                    outcome = await run(job, sdk)

                self.assertIsNone(outcome.error)
                self.assertEqual(parsed, events)
                self.assertEqual(outcome.latest.result, "image read")
