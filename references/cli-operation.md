# CLI operation

Use the native CLIs. Check locally available flags and model IDs when a version changes or configuration fails.

| Role | Native model selection |
| --- | --- |
| Codex coordinator (deliver-loop.py) | `-m gpt-6.2-sol -c 'model_reasoning_effort="medium"'` |
| Codex implement and test | `-m gpt-6.3-astra -c 'model_reasoning_effort="high"'` |
| Codex independent review (AGY implementation only) | `-m gpt-6.2-sol -c 'model_reasoning_effort="high"'` |
| AGY implement (explicit request only) | `--model gemini-4-neon-high` |
| AGY review | `--model gemini-4-neon-xhigh` |

AGY aliases above already select the effort. Supplying a conflicting `--effort` causes startup to fail.

Before dispatch, read the user's existing shared configuration or `~/.config/deliver-tickets/roles.json` for role overrides. Use the table above for missing roles. The coordinator is selected at launch. For manual delivery, start the host Codex session with the coordinator flags above. The Codex internal review follows the implementation brief and does not use the independent review role. Keep the four values under `codex.implementation`, `codex.review`, `agy.implementation`, and `agy.review`. Each holds a `model` ID and an `effort`, which can be omitted for an AGY alias that already selects it. Store model settings only. State the actual model and effort once when assigning roles. Confirm availability when needed using local discovery, such as `agy models`, or the provider's model selector.

## Implement

A task worktree isolates Git state. It does not confine a full-access process. Use full access only for the authorized implementation CLI, in the intended task directory and with the required credentials and tools. Keep repository changes and the local commit in that worktree. The coordinator handles external writes.

Use Codex `exec --json -o "$summary_file" - < "$prompt_file"` from the task worktree. When full access is authorized, select `-s danger-full-access` for a new run. On resume, set `-c 'sandbox_mode="danger-full-access"'` when that authorization still applies. Resume by exact session ID in the original worktree.

Use AGY `--mode accept-edits` for headless implementation with the necessary command permissions. Use `--mode auto` only if that mode is available to the account. For expressly authorized full access, use `--dangerously-skip-permissions` for the implementation invocation. Resume by exact ID with `--conversation "$session_id"`.

For argument-based input, use `--print "$prompt"` with `--output-format json`. For a private or long prompt, pass one JSON line on stdin. The two stream flags select streaming input and output on their own. A bare `--print` causes an argument error in AGY 1.5.24.

```sh
jq -cn --rawfile content "$prompt_file" '{event:"user",message:{content:$content}}' |
  agy --model "$model" --mode accept-edits --input-format stream-json --output-format stream-json > "$events_file"
```

Apply the role's permissions to that invocation. Keep event logs outside the worktree or in an ignored local path.

### Codex implementation review

In the initial implementation brief for each new Codex ticket, instruct the implementer to test and self-check the change, commit the candidate locally, then spawn one native Codex subagent with fresh context for one round of code review. The development session owns delegation, fixes, and retesting in the same task worktree and implementation job. Scale review depth to the diff. The coordinator obtains the independent cross-model review for the handed-off candidate in [step 3](../SKILL.md#deliver-one-ticket).

Give the subagent the approved ticket or snapshot, repository rules, relevant spec, base and candidate SHAs, and the test evidence. Ask it to read the full base-to-candidate diff and report concrete findings or state that it found none. Ask for severity, location, user impact, and evidence, with attention to unmet requirements, regressions, and test gaps. Give it source material free of the author's conclusions or expected findings.

Limit the subagent to reading the task worktree, its Git history, and the supplied credential-free review materials. Prohibit filesystem and Git writes, external mutations such as tracker or network writes and container changes, and access to credentials. Native subagents inherit the parent's sandbox and approval policy, so a full-access parent relies on these instructions for the subagent's read-only work. The parent verifies a clean worktree and checks HEAD before and after the review. Report unexpected changes as a blocker. [Codex subagent permissions](https://developers.openai.com/codex/subagents/#approvals-and-sandbox-controls)

Wait for the result in the implementation session. Fix confirmed in-scope P0/P1 findings and unmet acceptance criteria, rerun affected checks, and commit the repairs. Hand back the candidate after this round once blockers are resolved. Record the reviewed SHA, findings and dispositions, repeat checks, and final SHA in the implementation evidence. Route confirmed nonblocking P2/P3 findings to the coordinator for follow-up. For later cross-model repairs, rerun affected checks and have the coordinator send the new candidate directly back to the original cross-model reviewer when available.

If delegation is interrupted, resume the implementation and recover the existing review result where available. If the subagent cannot return a usable result, keep the ticket in implementation and report the pending review and reason through the existing recovery path.

## Review

Start from a committed candidate with a clean worktree and run the [review preflight](acceptance.md#review-preflight). Set read-only and a noninteractive approval policy explicitly for both new and resumed review runs:

```sh
codex exec -s read-only -c 'approval_policy="never"' \
  --json -o "$summary_file" - < "$prompt_file" > "$events_file"

codex exec resume -c 'sandbox_mode="read-only"' -c 'approval_policy="never"' \
  --json -o "$summary_file" "$session_id" - < "$prompt_file" > "$events_file"
```

The `exec resume` subcommand in Codex CLI 0.173.0 exposes config overrides in place of a `-s` option. Add the approved model arguments to each invocation.

For AGY review, apply constrained read permissions or deliver an evidence packet with mutation tools denied. Plan mode alone gives no write guarantee. Arrange any checks requiring writes from the coordinator in a separate disposable workspace. Keep write-capable connectors and remote credentials outside review when possible.

Before and after review, including resumed review, verify HEAD and run `git --no-optional-locks status --porcelain --untracked-files=normal`. Discard the verdict if HEAD changed or if the task worktree became dirty. Retain the sandbox or tool permission boundary even when the Git checks pass.

Have the reviewer cite its candidate SHA. On a correction, send the new SHA, delta since last review, prior findings, and updated evidence. If the prior context is unavailable, supply the whole base-to-candidate diff.

## Completion and failure

- Verify access from the actual coordinator environment. Use the first authorized read of the ticket to check the tracker client. If GitHub CLI is missing or denied, check the exact error and use an available authenticated GitHub integration within the same authorization. On a coordinator handoff, update the local `handoff.json` with the phase, candidate, outstanding work, and the usage boundary between sessions.
- In Codex JSONL, save the ID from `thread.started`. Use the terminal event together with the process exit status. `turn.completed` usage can be cumulative across a resumed thread. Use a single final reading per session or differences between verified cumulative readings. Keep separate sessions separate and distinguish cache hits.
- In AGY structured output, retain the conversation ID, terminal status, and usage. In stream mode use the final result event. Check the structured status as well as the exit code. Record failure if a run ended without a usable result, even if a partial summary exists.
- Run long jobs under a local process that waits and stores the result. Use one native background task when the host can deliver its completion event to the coordinator. AGY can run Codex that way when permissions allow. If the child cannot access its local configuration or provider, use the [local Codex job bridge](#local-codex-job-bridge).
- When the host supports a blocking wait, keep that wait inside the local process. If a Codex App or CLI tool yields without delivering completion events, keep the background job and its result path in `handoff.json` and yield for explicit continuation. On continuation, read the saved result before starting work. A tool yield means the job is pending. Skip periodic model calls to check process status or tail logs.
- Return the job status, session ID, and evidence pointers on completion, failure, or a reported request for input. Keep logs local and read a bounded excerpt for diagnosis. A runner timeout describes the wait. Check the original job before starting another.
- After a change to the review launch path, model, or permissions, verify that the reviewer can return a structured result using the focused review when applicable or a small probe. Reuse a working launch path. After a failed review, keep any confirmed coverage and diagnose from the terminal status and relevant log excerpt before resending material. Resume with the missing material or corrected increment when the session is usable. If coverage cannot be recovered, send the full candidate in bounded parts.

### Local Codex job bridge

Use the bridge when AGY can wait on a local file but cannot run Codex in its own command environment. The trusted host terminal runs Codex once and publishes a result. AGY waits for it in one native background command. The waiting process checks the result file and the recorded publisher locally without making model calls. Neither step changes global CLI configuration.

From the skill directory, choose a fresh private job directory accessible to both processes. The launcher creates it if missing. Give the trusted launcher the authorized worktree and prompt file. Pass the approved role flags after those paths. For resume, place `resume` first in the flags and include the exact session ID.

```sh
# Detached background start (recommended when the coordinator yields via wait_job)
python3 scripts/codex-job.py start "$job_dir" "$task_worktree" "$prompt_file" \
  -m gpt-6.2-sol -c 'model_reasoning_effort="high"' \
  -s read-only -c 'approval_policy="never"'

# Foreground trusted host terminal
python3 scripts/codex-job.py run "$job_dir" "$task_worktree" "$prompt_file" \
  -m gpt-6.2-sol -c 'model_reasoning_effort="high"' \
  -s read-only -c 'approval_policy="never"'

# AGY native background command, where skill_dir is an absolute path
python3 "$skill_dir/scripts/codex-job.py" wait "$job_dir" --timeout 1800
```

Choose the permission arguments for the assigned role. `start` holds an exclusive job-directory lock across the launcher and the detached publisher. The publisher opens the prompt and prepares the logs before requesting authorization, then publishes those logs without replacing existing files. The launcher waits up to 15 seconds for the readiness and launch replies. The publisher records the worker's process group and supervisor before authorizing Codex, then records the Codex PID after launch. If the executor cannot launch, `start` reports failure with the path to the saved result. If the launcher exits before authorization, the same directory can be retried after the publisher exits. If the launch reply is lost after authorization, inspect the original job directory and its `publisher.json` or `result.json` before retrying.

Use `start` for detached jobs. Foreground `run` stays in the caller's process group and terminates the executor's process group on interruption. Both modes record publisher and executor identities in `publisher.json`, pass the prompt on stdin, store `events.jsonl`, `stderr.log`, and `summary.txt` where available, and publish `result.json`. `wait` returns `job_exited` with `worker_pid` and `worker_state` (`running`, `exited`, or `unknown`) if the publisher exits without writing a result. Read the summary on success and a bounded log excerpt on failure. A wait timeout leaves the worker running. Check the original job before starting another.

### Unattended quota wait loop

For overnight runs across 5-hour quota windows, run the host Codex coordinator under `scripts/deliver-loop.py` inside `tmux` or `zellij` with `caffeinate -i`. Pass `--prompt` for inline instructions or `--prompt-file` for a prompt file; `--repo` defaults to the current directory and `--run-dir` defaults to a fresh private directory under `~/.local/state/deliver-tickets/runs/`. The coordinator defaults to `gpt-6.2-sol` with `medium` reasoning. Override either for one run after `--` with `-m <model>` or `-c 'model_reasoning_effort="high"'`. Initial launch, automatic resume, and the printed interactive resume command all use the same model and reasoning effort. Other settings can come from `~/.codex/config.toml` or authorized flags after `--`. Because Codex `workspace-write` blocks `.git/` worktree operations and AGY conversation persistence under `~/.gemini/antigravity-cli/conversations/`, unattended host coordinator runs that create worktrees and invoke AGY require explicit `danger-full-access` and `approval_policy="never"` authorization (either in `~/.codex/config.toml` or after `--`).

```sh
caffeinate -i python3 "$skill_dir/scripts/deliver-loop.py" \
  --wait 20m \
  --max-wait 6h \
  --max-run 24h \
  --prompt 'Use $deliver-tickets to deliver TICKET-07 locally.'
```

- `--max-run` caps automatic launches and waits from startup. It never resets or kills an active turn.
- `--max-wait` starts on a quota hit. Only a new successful `codex-job.py` result observed via `wait_job` clears this window. Use a unique result path per job. Dispatch, failure and repeated results do not renew it.
- Preserve the provider's exact “Try again at …” text in a `quota_wait` summary. The supervisor reads local times such as “8:18 PM” or “Dec 29th, 2026 1:25 AM” and adds 60 seconds. Otherwise it uses `--wait`. If the planned retry reaches either deadline, the supervisor exits immediately with code 3.
- When a worker reports “Your workspace is out of credits”, save its result path and session ID in the handoff. Return `quota_wait` with that exact phrase in the summary. The supervisor records `quota_kind=workspace_credits` for this signal or a matching coordinator failure. It retries the same coordinator within the existing time limits. Credits may require replenishment. No reset time is assumed. Check the saved worker result before resuming the interrupted worker.
- Inspect `quota_windows`, `retry_at`, `budget_deadline` (effective deadline) and `run_deadline` in `state.json`.

The wrapper requires a fresh `--run-dir` outside the repository (rejecting existing or in-repo directories before creating files), prints the run directory, state/log paths, and a copy-ready interactive `codex resume` command with the coordinator's model and effort on exit (also saved in `state.json`), keeps a single Codex coordinator `session_id` (stopping if `resume` returns a different ID), rejects flags incompatible with `codex exec resume` (`-C`, `-p`, `--approve-for-me`, `--color`, `--ephemeral`, `--oss`, `--local-provider`, `--last`, `--all`) at startup, translates `-s` and `--add-dir` for `resume`, and reads `<run-dir>/stop.json` (`done`, `human_decision`, `quota_wait`, or `wait_job`). Use `wait_job` only for detached jobs with a result publisher whose `result_path` matches the active `pending_job.result_path` recorded in `handoff.json`; phase 1 does not add an AGY result publisher. Record the detached publisher `pid` in `pending_job.pid` (and `stop.json` `"pid"`), or rely on `codex-job.py`'s sibling `publisher.json` (verified against `result_path` and OS process start identity): if the publisher exits without writing `result.json`, `deliver-loop.py` stops immediately with `status="job_exited"` (exit `1`), reports whether the worker is still `running`, `exited`, or `unknown` in `state.json` and the failure reason, and refuses late results after a deadline. Exit codes: `0` done, `1` error, dead job, or missing stop signal, `2` human decision required, `3` auto-resume wall-clock window exhausted.

## Context and usage

- For a measured trial on a long Codex Sol job, use `-c model_auto_compact_token_limit=245000` on new and resumed runs of the measured implementation. Record the setting and observe the peak active context, cache usage, and rework before adopting it as a persistent preference. The setting is a compaction trigger and an incoming result can cross it.
- Use a trustworthy live context reading, a compaction event, or repeated rereading of irrelevant material to judge handoff cost. Whole-session token totals from `exec --json` measure usage. Use an actual context measurement when applying any local handoff threshold. Keep provider-specific usage and observed quota separate.
- When usage reporting is requested, separate coordinator, implementation, independent review, and failed attempts using the available provider fields. Deduplicate resumed totals and count review-driven repair rounds separately. For a coordinator session spanning tickets, record the starting and ending readings for the ticket. Mark missing values as unavailable and keep product runtime calls outside agent totals.
