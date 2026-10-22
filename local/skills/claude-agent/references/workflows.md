# Dynamic workflows

Add `--workflow` and use a brief that explicitly asks Claude to use a dynamic workflow.

By default, let the Claude coordinator design the pipeline and return its proposal to the calling session for user approval before execution. If the user wants to shape or supply the pipeline here, pass those choices to the coordinator.

```sh
python3 /absolute/path/to/claude-agent/scripts/claude_task.py \
  --cwd /absolute/path/to/project \
  --access read --workflow \
  --prompt-file /absolute/path/to/work/workflow-task.txt
```

The adapter follows Claude's configured permission mode and rules. Handle permission requests and questions through the common [User input](input.md) channel.

When a Workflow call requires confirmation, inspect `tool_input.script` and the remaining input to present its actual pipeline. The call stays suspended until approved. Saved scripts are read before approval and passed inline afterward, so the executed script matches the reviewed input.

## Completion and interruption

Claude coordinates the agents inside the workflow. The calling session uses the common [Event waiting](waiting.md) protocol with the invocation's `run_id` until it receives `type: result`.

A plain answer without an observed workflow is `workflow_not_started`. A failed, unfinished, or unsynthesized workflow is `incomplete`. No automatic retry is performed by the adapter.

The final event includes a phase summary from Claude's saved workflow data. Present it using [Results](results.md); individual agent answers are not exported.

Use the host's normal process interruption to cancel. If the calling process disappears, the supervisor stops the SDK worker and its process group. To continue after interruption, inspect any changes and use Claude's saved session ID; the adapter has no task registry to recover pending approval requests.
