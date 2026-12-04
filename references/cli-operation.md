# CLI operation

Use the native CLIs. Check locally available flags and model IDs when a version changes or configuration fails. The following defaults were validated with Codex CLI 0.173.0 and AGY 1.5.23. Keep model IDs and effort in the user's local role configuration instead of editing the skill for upgrades.

| Role | Native model selection |
| --- | --- |
| Codex implement or review | `-m gpt-6.2-sol -c 'model_reasoning_effort="high"'` |
| AGY implement | `--model gemini-4-neon-high` |
| AGY review | `--model gemini-4-neon-xhigh` |

AGY aliases above already select the effort. Supplying a conflicting `--effort` causes startup to fail.

Keep one private user-level model record, outside any project, when the user wants persistent choices. Store the provider, exact model ID, and effort for each implementation and review role. Use the user's existing configuration location when they have one. On startup, state the chosen implementation and review roles once. Reuse an approved record without prompting. Confirm availability when needed using local CLI discovery, such as `agy models`, or the provider's model selector. A quota error is a pause signal rather than evidence that the configured model is obsolete.

## Implement

A task worktree isolates Git state. It does not confine a full-access process. Use full access only for the authorized implementation CLI, in the intended task directory and with the required credentials and tools. Keep repository changes and the local commit in that worktree. The coordinator handles external writes.

Use Codex `exec --json -o <summary-file>` and the task prompt on stdin. When full access is authorized, use `-s danger-full-access` and the applicable approval policy. Resume by exact ID with `codex exec resume <id>`. Set the working directory to the original task worktree.

Use AGY `--print --output-format json` or `stream-json` with the approved model alias. For expressly authorized full access, use the local CLI's `--dangerously-skip-permissions` with the implementation invocation. For restricted runs, apply a session permission policy that permits the required tests and local Git commit. Resume by exact conversation ID with `--conversation <id>`. Prefer stdin for prompts containing private material when the selected CLI mode supports it.

## Review

Send only the fixed candidate and review evidence. Codex supports `-s read-only`. For AGY use constrained read permissions or a supplied evidence packet with tools disabled or denied. Plan mode can guide behavior and does not by itself enforce a read-only boundary. Keep write-capable connectors and remote credentials outside the review when possible. A Git status check is a useful diagnostic in addition to the permission boundary.

Have the reviewer cite its candidate SHA. On a correction, send the new SHA, delta since last review, prior findings, and updated evidence. If the prior context is unavailable, supply the whole base-to-candidate diff.

## Completion, failure, and usage

- In Codex JSONL, save the ID from `thread.started`. Use the terminal event together with the process exit status. `turn.completed` usage can be cumulative across a resumed thread. Use a single final reading per session or differences between verified cumulative readings. Keep separate sessions separate and distinguish cache hits.
- In AGY structured output, retain the conversation ID, terminal status, and usage. In stream mode use the final result event. Check the structured status as well as the exit code. Record failure if a run ended without a usable result, even if a partial summary exists.
- Use the calling host's event or blocking wait when it supports external jobs. AGY can resume its turn from a native background-task completion. A sandboxed AGY command may be unable to start Codex with the local user's configuration. In that case, use an authorized host-side process to supervise Codex and hand its verified terminal result back to the AGY background command. If the host cannot observe completion reliably, retain the recovery record and report the current state at the user's next invocation. An orchestrator or additional service is optional.
- Keep provider-specific usage and actual quota observations separate. A single benchmark result does not set a promised savings rate.
