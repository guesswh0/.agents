---
name: claude-agent
description: "Use Claude Code with models such as Fable, Opus, Sonnet, and Haiku as a second agent: delegate tasks, get an independent opinion, continue an existing session, or run a dynamic multi-agent workflow."
---

# Claude Agent

Run [scripts/claude_task.py](scripts/claude_task.py).

## Run a task

Use the current project's directory unless the task names another directory or worktree. Give Claude the current request, relevant context from this chat, allowed changes, and expected result. Include agreed decisions, constraints, and acceptance criteria where relevant. Preserve requests for advice or discussion as such. Claude loads its native project and global `CLAUDE.md` files, including symlink targets; leave those files for Claude to discover.

Briefs are passed verbatim: `@path` and slash commands stay literal. Claude may receive per-turn context such as nested rules and skill listings after its first tool call.

Write a UTF-8 brief in the task's work directory, then invoke the adapter:

```sh
python3 /absolute/path/to/claude-agent/scripts/claude_task.py \
  --cwd /absolute/path/to/project \
  --title "Review error handling" \
  --access read \
  --prompt-file /absolute/path/to/work/claude-task.txt
```

`--model` and `--effort` are independent optional overrides. Omitted values use Claude Code's native defaults.

Auto-compaction is enabled for this invocation without changing saved settings. The default window is 300000 tokens. Set `--context-window TOKENS` only for a requested override; `-1` leaves the window to Claude's settings and inherited environment. Repeat a custom window on resume.

Keep stdin open (`exec_command` with `tty: true` in Codex). On `approval_required` or `question_required`, follow [User input](references/input.md) to relay the request and return the user's response.

Every run supports event waiting. Retain the `run_id` from `started` and use the separate `wait` command as described in [Event waiting](references/waiting.md). Keep the main process handle for replies and cancellation.

`--access none`, `read`, and `edit` select file tools; all profiles include `AskUserQuestion`. Shell access uses repeatable `--allow-command` rules such as `--allow-command 'git diff *'`. These profiles are not a filesystem sandbox: native hooks, connectors, and permission rules remain active. Claude's configured permission mode is used unless `--permission-mode` is supplied.

For a dynamic workflow, read [references/workflows.md](references/workflows.md) before starting.

## Read the result or continue

Output is newline-delimited JSON. Read until the single final `type: result` event; earlier events are not the answer. Only `status: completed` means success. Verify the returned work against the task, relevant diff, or tests.

Present the compact execution summary using [Results](references/results.md): one line for a single agent, one row per separate agent run, and phase totals only for native Claude workflows. Use plain Markdown without HTML wrappers. Set `--title` to a short task name in the user's language.

Keep `session_id`, `cwd`, any explicit model/effort overrides, and a brief task summary in this chat and any context handoff. Continue with the same directory and `--resume SESSION_ID`; calls to one session must be sequential. On resume, send the follow-up request and any relevant context not yet shared with that session, including new facts, feedback, or changed decisions. Avoid repeating context already provided. Separate sessions can handle independent tasks. The final `models` field reports the actual models used.

`needs_permission` reports denied tool requests; `denied` reports a declined workflow or closed input channel. For cancellation, timeout, or an ambiguous failure, inspect project changes before resuming. A returned ID on a failed call does not prove the history was saved.

## Runtime

The adapter requires Python 3.11+ and the installed Claude CLI. It automatically uses this skill's `.venv`. If the runtime is missing, run [scripts/install_runtime.py](scripts/install_runtime.py) once. Dependencies are pinned in `scripts/requirements.txt`; invocation itself never installs packages.

Claude needs write access to its own history directory. The preflight checks this before contacting the model. If the host sandbox blocks that write, use the host's normal permission mechanism for the invocation. Claude's selected tool access stays unchanged.

There is no total execution limit. `--idle-timeout` (alias `--timeout`) defaults to 900 seconds without observable Claude activity. Streamed response blocks, tool results, and changing task progress reset it; empty heartbeats and elapsed-time updates do not. User-input waits suspend it, and a reply starts a fresh idle window. A long silent operation can still expire: absence of events is not proof of a deadlock.

The separate process supervisor enforces the idle timeout even if the SDK event loop hangs. It stops the SDK worker and its process group on timeout, cancellation, or loss of the calling process, allowing three seconds for cleanup before forced termination. It runs only for the duration of this invocation.
