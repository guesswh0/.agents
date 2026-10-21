# Event waiting

Every run creates an event channel automatically.
Use `--prompt-file` and keep stdin open to answer questions and permission requests.
Reading a brief from stdin still supports waiting for the result, but consumes the reply channel.
Retain the main process handle and the `run_id` from `started`.
Each invocation has its own run ID, even when resuming the same session.

Run a separate command with the same `CLAUDE_CONFIG_DIR`:

```sh
python3 /absolute/path/to/claude-agent/scripts/claude_task.py wait RUN_UUID --timeout 300
```

This command waits through a local socket and exits when it receives an input request, a terminal result, or its own timeout.
The wait process has no SDK worker and does not read Claude's conversation history.
Keep each host wait within its allowed interval; the wait command can span several host waits.
When the host returns a process handle before the wait command exits, continue waiting on that handle.
If the host requires a periodic comment while waiting, report only that no new event has arrived and waiting continues; do not read history for the update.

In Codex, launch `wait` with `exec_command` using `yield_time_ms: 1000`.
Poll its process handle with `write_stdin`, empty `chars`, and `yield_time_ms: 55000`.
When wrapping this poll in `functions.exec`, put `// @exec: {"yield_time_ms": 60000}` on the first line so the outer wrapper outlasts the inner wait.
If the wrapper returns a cell ID, continue that cell with `functions.wait` using `yield_time_ms: 55000`.
On an empty return with a live handle, continue the same wait; reserve history reads for acceptance or diagnosis of a failure.
New user messages may wait until the current host wait returns, up to about 55 seconds plus model response time.
Claude input requests and terminal results end the wait as soon as they arrive.

| Event | Action |
| --- | --- |
| `approval_required` / `question_required` | Follow [User input](input.md). Send the reply to the original main process, not the wait process. |
| `result` | Inspect the task status and result. Only `status: completed` reports successful execution. |
| `wait_timeout` | The wait interval expired. The main run is unaffected; start a new wait for the same `run_id`. |
| `wait_error` | Delivery failed or the run is unknown. Inspect the main process; this is not a task result. |
| `wait_cancelled` | The wait command received an interrupt. The main run is unaffected. |

Exit code 0 means the wait command delivered an event or timed out, not that the task succeeded.
A wait error exits with 2; an interrupted wait exits with 130.
The main run's idle and input timeouts remain separate.
The supervisor already monitors Claude activity; if the main run's internal idle timeout expires, it stops the run and emits a terminal result.

An unresolved input request is returned again on subsequent waits, with the same request ID and hash.
Handle each request once.
Acceptance, denial, skipping, or expiry clears the pending request when the worker resumes.
Invalid replies leave it pending; `control_error` is reported on the main output channel.
Progress and reply acknowledgments remain on that channel and do not wake `wait`.
The main JSONL stream is preserved, so an event may be observed there and through `wait`.

Pending questions are held in memory.
The terminal result is saved atomically under `~/.claude/claude-agent/runs/<run-id>/result.json`, or under `CLAUDE_CONFIG_DIR`.
This lets a later wait retrieve the result after the main process exits.
If retention fails, the main stream still receives the task result with a `presentation_warnings` entry.
Connected waiters may receive that result while the owner is alive; later waits report `wait_error` if no saved result is available.
The run directory is private and result files are owner-readable only.
The local socket is removed when its owner exits normally; no persistent service or event journal is created.
Completed run directories can be removed when their results are no longer needed.

Closing or cancelling a wait never closes the main stdin or cancels Claude.
Cancel the original main process to stop the run and trigger its existing child-process cleanup.
A lost connection without a saved result reports `wait_error`, never success.
