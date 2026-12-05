#!/usr/bin/env python3
"""Supervise an overnight Codex coordinator run across 5-hour quota windows."""

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import time

VALID_OUTCOMES = ("done", "human_decision", "quota_wait", "wait_job")
TRANSIENT_BACKOFFS = (30.0, 60.0, 120.0)
STDERR_TAIL_BYTES = 8192

HARD_ERROR_PATTERNS = (
    "no rollout found for thread id",
    "thread/resume failed",
    "session not found",
    "thread not found",
    "invalid_api_key",
    "authentication_failed",
    "unexpected argument",
    "unknown option",
)

QUOTA_PATTERNS = (
    "usage_limit_exceeded",
    "you've hit your usage limit",
    "you\u2019ve hit your usage limit",
    "rate limit reached",
    "rate limit exceeded",
    "429 too many requests",
    "insufficient_quota",
    "quota exceeded",
)

TRANSIENT_PATTERNS = (
    "api error: 529",
    "502 bad gateway",
    "503 service unavailable",
    "504 gateway timeout",
    "model_capacity_exhausted",
    "selected model is at capacity",
    "overloaded_error",
    "econnreset",
    "stream disconnected",
)

OWNED_LONG_FLAGS = {"--json", "--output-last-message", "--help", "--version"}
OWNED_SHORT_FLAGS = {"-o", "-h", "-V"}
RESUME_UNSUPPORTED_LONG_FLAGS = {
    "--cd",
    "--profile",
    "--approve-for-me",
    "--color",
    "--ephemeral",
    "--oss",
    "--local-provider",
    "--last",
    "--all",
}
RESUME_UNSUPPORTED_SHORT_FLAGS = {"-C", "-p"}

PROGRESS_EVENT_TYPES = {
    "turn.started",
    "turn.completed",
    "item.started",
    "item.updated",
    "item.completed",
}

STDERR_NOISE_SUBSTRINGS = (
    "codex_mcp_startup:",
    "rmcp::transport::worker:",
    "codex_api::endpoint::responses_websocket:",
)

COMPLETED_JOB_STATUSES = {"done", "completed", "failed", "cancelled", "canceled"}


def parse_duration(spec):
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smh])\s*", spec)
    if not match:
        raise ValueError(f"Invalid duration {spec!r}; use e.g. 30s, 20m, or 6h.")
    value = float(match.group(1))
    if value <= 0:
        raise ValueError(f"Duration must be positive: {spec!r}")
    unit = {"s": 1.0, "m": 60.0, "h": 3600.0}[match.group(2)]
    return value * unit


def prepare_codex_flags(raw_flags):
    flags = list(raw_flags)
    if flags[:1] == ["--"]:
        flags = flags[1:]
    if flags[:1] == ["resume"]:
        raise ValueError("Do not pass 'resume'; deliver-loop manages exec/resume.")

    exec_flags = []
    resume_flags = []
    add_dirs = []
    idx = 0
    while idx < len(flags):
        token = flags[idx]
        if token == "-":
            raise ValueError("Do not pass '-' stdin sentinel; deliver-loop manages stdin.")

        if token.startswith("--"):
            flag_name, has_eq, eq_val = token.partition("=")
            if flag_name in OWNED_LONG_FLAGS:
                raise ValueError(f"Flag {flag_name} is managed by deliver-loop.")
            if flag_name in RESUME_UNSUPPORTED_LONG_FLAGS:
                hint = " Use --repo instead." if flag_name == "--cd" else ""
                if flag_name == "--ephemeral":
                    hint = " Persistent sessions are required for resume."
                raise ValueError(
                    f"Flag {flag_name} is not compatible with 'codex exec resume'.{hint}"
                )
            if flag_name == "--sandbox":
                if has_eq:
                    mode = eq_val
                    idx += 1
                else:
                    if idx + 1 >= len(flags):
                        raise ValueError("Flag --sandbox requires a value.")
                    mode = flags[idx + 1]
                    idx += 2
                if not mode.strip():
                    raise ValueError("Flag --sandbox requires a non-empty value.")
                exec_flags.extend(["-s", mode])
                resume_flags.extend(["-c", f"sandbox_mode={json.dumps(mode)}"])
                continue
            if flag_name == "--add-dir":
                if has_eq:
                    directory = eq_val
                    idx += 1
                else:
                    if idx + 1 >= len(flags):
                        raise ValueError("Flag --add-dir requires a directory path.")
                    directory = flags[idx + 1]
                    idx += 2
                if not directory.strip():
                    raise ValueError("Flag --add-dir requires a non-empty directory path.")
                exec_flags.extend(["--add-dir", directory])
                add_dirs.append(directory)
                continue
            exec_flags.append(token)
            resume_flags.append(token)
            idx += 1
            continue

        if token.startswith("-") and len(token) >= 2:
            short = token[:2]
            if short in OWNED_SHORT_FLAGS:
                raise ValueError(f"Flag {short} is managed by deliver-loop.")
            if short in RESUME_UNSUPPORTED_SHORT_FLAGS:
                hint = " Use --repo instead." if short == "-C" else ""
                raise ValueError(
                    f"Flag {short} is not compatible with 'codex exec resume'.{hint}"
                )
            if short == "-s":
                if len(token) > 2:
                    mode = token[3:] if token[2] == "=" else token[2:]
                    idx += 1
                else:
                    if idx + 1 >= len(flags):
                        raise ValueError("Flag -s requires a value.")
                    mode = flags[idx + 1]
                    idx += 2
                if not mode.strip():
                    raise ValueError("Flag -s requires a non-empty value.")
                exec_flags.extend(["-s", mode])
                resume_flags.extend(["-c", f"sandbox_mode={json.dumps(mode)}"])
                continue

        exec_flags.append(token)
        resume_flags.append(token)
        idx += 1

    if add_dirs:
        roots = json.dumps(add_dirs)
        resume_flags.extend(["-c", f"sandbox_workspace_write.writable_roots={roots}"])
    return exec_flags, resume_flags


def build_initial_prompt(base_prompt, stop_path):
    contract = (
        "\n\n---\n"
        "Outer supervisor contract (deliver-loop):\n"
        f"Before stopping intentionally, atomically write a JSON object to {stop_path} "
        "(write a sibling .tmp file and rename it) with keys:\n"
        '  {"outcome": "done" | "human_decision" | "quota_wait" | "wait_job",\n'
        '   "provider": "codex" | "agy" | null,\n'
        '   "handoff": "/abs/path/to/handoff.json (required for wait_job)",\n'
        '   "result_path": "/abs/path/to/exclusive/result.json (required only for wait_job)",\n'
        '   "summary": "one short sentence"}\n'
        "- Use 'done' only when all authorized tickets are complete and verified.\n"
        "- Use 'human_decision' for 2-round unresolved blockers, spec changes, or missing authorization.\n"
        "- Use 'quota_wait' when a worker or provider hits a quota limit after saving handoff.json.\n"
        "- Use 'wait_job' ONLY when a detached job with a result publisher is still running AND its "
        "exclusive result_path is recorded under handoff.json's pending_job "
        '({"status": "running", "result_path": "..."}).\n'
    )
    return base_prompt.rstrip() + contract


def build_resume_prompt(stop_path, *, result_path=None):
    if result_path:
        return (
            f"The background job result is now ready at {result_path}. "
            "Read that saved result first and check handoff.json; do not launch a duplicate job. "
            f"Before stopping intentionally, atomically write the updated status to {stop_path}.\n"
        )
    return (
        "The quota/retry wait window has elapsed. Check the current worktree and handoff.json, "
        "continue from where you stopped without redoing completed work, and atomically write "
        f"the updated status to {stop_path} before stopping intentionally.\n"
    )


def _format_error_field(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        parts = []
        for key in ("code", "type", "message"):
            val = value.get(key)
            if isinstance(val, str) and val.strip():
                parts.append(val.strip())
        if parts:
            return " | ".join(parts)
    return json.dumps(value, ensure_ascii=False)


def parse_events(events_path):
    thread_id = None
    terminal_event = None
    pending_error_text = ""
    final_failure_diag = ""
    if not events_path.is_file():
        return {
            "thread_id": None,
            "terminal_event": None,
            "failure_diag": "",
        }
    with events_path.open("rb") as handle:
        for raw in handle:
            try:
                event = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if not isinstance(event, dict):
                continue
            etype = event.get("type")
            if etype == "thread.started":
                tid = event.get("thread_id")
                if isinstance(tid, str) and tid.strip():
                    thread_id = tid.strip()
            elif etype in PROGRESS_EVENT_TYPES:
                pending_error_text = ""
                if etype == "turn.completed":
                    terminal_event = "turn.completed"
                    final_failure_diag = ""
            elif etype == "error":
                text = _format_error_field(event.get("error") or event.get("message"))
                if text:
                    pending_error_text = text
            elif etype == "turn.failed":
                terminal_event = "turn.failed"
                text = _format_error_field(event.get("error") or event.get("message"))
                final_failure_diag = text if text else pending_error_text
                pending_error_text = ""

    failure_diag = final_failure_diag if terminal_event == "turn.failed" else pending_error_text
    return {
        "thread_id": thread_id,
        "terminal_event": terminal_event,
        "failure_diag": failure_diag,
    }


def read_final_stderr_diagnostic(stderr_path):
    if not stderr_path.is_file():
        return ""
    data = stderr_path.read_bytes()
    if len(data) > STDERR_TAIL_BYTES:
        data = data[-STDERR_TAIL_BYTES:]
    lines = [
        line.strip()
        for line in data.decode("utf-8", errors="replace").splitlines()
        if line.strip() and not any(noise in line for noise in STDERR_NOISE_SUBSTRINGS)
    ]
    if not lines:
        return ""
    for idx in range(len(lines) - 1, -1, -1):
        if lines[idx].lower().startswith("error:"):
            return "\n".join(lines[idx:])
    return lines[-1]


def select_failure_diagnostics(parsed, stderr_path):
    if parsed["failure_diag"]:
        return parsed["failure_diag"]
    if parsed["terminal_event"] == "turn.failed":
        return ""
    return read_final_stderr_diagnostic(stderr_path)


def classify_failure(diag_text):
    lowered = diag_text.lower()
    if not lowered.strip():
        return "unknown"
    for pattern in HARD_ERROR_PATTERNS:
        if pattern in lowered:
            return "hard"
    for pattern in QUOTA_PATTERNS:
        if pattern in lowered:
            return "quota"
    for pattern in TRANSIENT_PATTERNS:
        if pattern in lowered:
            return "transient"
    return "unknown"


def read_stop_signal(stop_path):
    if not stop_path.is_file():
        return None, None
    try:
        data = json.loads(stop_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        return None, f"malformed stop.json: {error}"
    if not isinstance(data, dict):
        return None, "stop.json must contain a JSON object"
    outcome = data.get("outcome")
    if outcome not in VALID_OUTCOMES:
        return None, f"unknown stop.json outcome: {outcome!r}"
    summary = data.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        return None, "stop.json requires a non-empty summary"
    if outcome == "wait_job":
        handoff = data.get("handoff")
        if not isinstance(handoff, str) or not handoff.strip():
            return None, "wait_job requires handoff path"
        if not Path(handoff).is_absolute():
            return None, f"wait_job handoff must be absolute: {handoff!r}"
        result_path = data.get("result_path")
        if not isinstance(result_path, str) or not result_path.strip():
            return None, "wait_job requires result_path"
        if not Path(result_path).is_absolute():
            return None, f"wait_job result_path must be absolute: {result_path!r}"
    return data, None


def verify_pending_job_in_handoff(handoff_path, result_path):
    if not handoff_path.is_file():
        return f"wait_job handoff file not found: {handoff_path}"
    try:
        record = json.loads(handoff_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        return f"cannot read handoff.json for wait_job: {error}"
    if not isinstance(record, dict):
        return "handoff.json must be a JSON object"
    if record.get("status") == "done":
        return "handoff.json status is already done; refusing wait_job"
    pending_job = record.get("pending_job")
    if not isinstance(pending_job, dict):
        return "handoff.json is missing a pending_job object for wait_job"
    job_status = pending_job.get("status")
    if isinstance(job_status, str) and job_status.strip().lower() in COMPLETED_JOB_STATUSES:
        return f"handoff.json pending_job is no longer pending (status={job_status!r})"
    recorded_raw = pending_job.get("result_path")
    if not isinstance(recorded_raw, str) or not recorded_raw.strip():
        return "handoff.json pending_job is missing result_path"
    recorded = Path(recorded_raw)
    if not recorded.is_absolute():
        recorded = handoff_path.parent / recorded
    if recorded.resolve() != result_path.resolve():
        return (
            f"wait_job result_path {result_path} does not match "
            f"handoff.json pending_job.result_path {recorded}"
        )
    return None


def build_resume_command(repo, session_id):
    if not session_id:
        return None
    return f"cd {shlex.quote(str(repo))} && codex resume {shlex.quote(session_id)}"


def format_start_banner(repo, run_dir, state_path, prompt_path, attempts_dir):
    return "\n".join(
        [
            "started",
            f"  repo:      {repo}",
            f"  run_dir:   {run_dir}",
            f"  state:     {state_path}",
            f"  prompt:    {prompt_path}",
            f"  attempts:  {attempts_dir}",
        ]
    )


def format_finish_summary(
    *,
    status,
    exit_code,
    reason,
    repo,
    run_dir,
    state_path,
    handoff,
    session_id,
    resume_command,
    last_files,
):
    bar = "-" * 72
    lines = [
        bar,
        f"[deliver-loop] finished: {status} (exit={exit_code})",
        f"  reason:    {reason}",
        f"  repo:      {repo}",
        f"  run_dir:   {run_dir}",
        f"  state:     {state_path}",
    ]
    if handoff:
        lines.append(f"  handoff:   {handoff}")
    for label, path in last_files:
        if path is not None and path.is_file():
            lines.append(f"  {label + ':':10} {path}")
    if session_id:
        lines.append(f"  session:   {session_id}")
    if resume_command:
        lines.append("")
        lines.append("Resume interactively:")
        lines.append(f"  {resume_command}")
    lines.append(bar)
    return "\n".join(lines)


def write_json_atomic(path, payload):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.rename(path)


def sleep_within_budget(seconds, *, budget_deadline, now_fn, sleep_fn, poll_step):
    now = now_fn()
    if budget_deadline is not None and now + seconds >= budget_deadline:
        return False
    wake_at = now + seconds
    while True:
        current = now_fn()
        if budget_deadline is not None and current >= budget_deadline:
            return False
        remaining = wake_at - current
        if remaining <= 0:
            break
        sleep_fn(min(poll_step, remaining))
    if budget_deadline is not None and now_fn() >= budget_deadline:
        return False
    return True


def wait_for_result_file(
    result_path, timeout, *, budget_deadline, now_fn, sleep_fn, poll_step
):
    job_deadline = now_fn() + timeout
    while True:
        current = now_fn()
        if budget_deadline is not None and current >= budget_deadline:
            return "budget_exhausted"
        if current >= job_deadline:
            return "timeout"
        if result_path.is_file():
            return "ready"
        wait_end = (
            min(job_deadline, budget_deadline)
            if budget_deadline is not None
            else job_deadline
        )
        remaining = wait_end - current
        if remaining <= 0:
            if budget_deadline is not None and current >= budget_deadline:
                return "budget_exhausted"
            return "timeout"
        sleep_fn(min(poll_step, remaining))


def validate_run_dir_outside_repo(run_dir, repo):
    run_resolved = run_dir.resolve()
    boundaries = [repo.resolve()]
    try:
        top = subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", "--show-toplevel"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        top = ""
    if top:
        top_path = Path(top).resolve()
        if top_path not in boundaries:
            boundaries.append(top_path)
    for boundary in boundaries:
        if run_resolved == boundary or run_resolved.is_relative_to(boundary):
            raise ValueError(
                f"Run directory must be outside repository {boundary}: {run_dir}"
            )


def default_runner(command, cwd, prompt_text, events_path, stderr_path):
    with events_path.open("xb") as events, stderr_path.open("xb") as stderr:
        try:
            proc = subprocess.run(
                command,
                cwd=cwd,
                input=prompt_text.encode("utf-8"),
                stdout=events,
                stderr=stderr,
            )
            return proc.returncode
        except OSError as error:
            stderr.write(f"{error}\n".encode("utf-8"))
            return 1


def run_loop(
    *,
    repo,
    run_dir,
    wait_seconds,
    max_wait_seconds,
    job_wait_timeout,
    prompt_file=None,
    prompt_text=None,
    codex_bin="codex",
    raw_codex_flags=(),
    runner=default_runner,
    now_fn=time.time,
    sleep_fn=time.sleep,
    poll_step=30.0,
    job_poll_step=5.0,
    log_fn=None,
):
    if not repo.is_dir():
        raise ValueError(f"Repository path is not a directory: {repo}")
    if (prompt_file is None) == (prompt_text is None):
        raise ValueError("Provide exactly one of --prompt or --prompt-file.")
    if prompt_file is not None:
        if not prompt_file.is_file():
            raise ValueError(f"Prompt file not found: {prompt_file}")
        base_prompt = prompt_file.read_text(encoding="utf-8")
    else:
        base_prompt = prompt_text
    if not isinstance(base_prompt, str) or not base_prompt.strip():
        raise ValueError("Prompt must be non-empty.")

    exec_flags, resume_flags = prepare_codex_flags(raw_codex_flags)
    validate_run_dir_outside_repo(run_dir, repo)

    # Exclusively create a fresh run_dir before any chmod, write, or unlink.
    run_dir.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.mkdir(run_dir, 0o700)
    except FileExistsError:
        raise ValueError(
            f"Run directory already exists: {run_dir}. Pass a fresh --run-dir."
        )
    os.chmod(run_dir, 0o700)
    attempts_dir = run_dir / "attempts"
    os.mkdir(attempts_dir, 0o700)

    stop_path = run_dir / "stop.json"
    state_path = run_dir / "state.json"
    prompt_path = run_dir / "prompt.txt"
    initial_prompt = build_initial_prompt(base_prompt, stop_path)
    prompt_path.write_text(initial_prompt, encoding="utf-8")

    def log(message):
        if log_fn is not None:
            log_fn(message)
        else:
            print(f"[deliver-loop] {message}", file=sys.stderr, flush=True)

    def log_raw(block):
        if log_fn is not None:
            log_fn(block)
        else:
            print(block, file=sys.stderr, flush=True)

    log(format_start_banner(repo, run_dir, state_path, prompt_path, attempts_dir))

    session_id = None
    attempt = 0
    first_quota_at = None
    budget_deadline = None
    consecutive_transient = 0
    pending_result_path = None
    next_prompt = initial_prompt
    last_outcome = None
    last_handoff = None
    last_result_path = None
    last_events_path = None
    last_stderr_path = None
    last_summary_path = None
    last_stop_archive = None

    def persist(status, exit_code=None, reason=None):
        write_json_atomic(
            state_path,
            {
                "status": status,
                "repo": str(repo),
                "prompt_file": str(prompt_file) if prompt_file is not None else None,
                "run_dir": str(run_dir),
                "state_file": str(state_path),
                "session_id": session_id,
                "resume_command": build_resume_command(repo, session_id),
                "attempt": attempt,
                "first_quota_at": first_quota_at,
                "budget_deadline": budget_deadline,
                "consecutive_transient": consecutive_transient,
                "last_outcome": last_outcome,
                "last_handoff": last_handoff,
                "last_result_path": last_result_path,
                "last_events_file": str(last_events_path) if last_events_path is not None else None,
                "last_stderr_file": str(last_stderr_path) if last_stderr_path is not None else None,
                "last_summary_file": str(last_summary_path) if last_summary_path is not None else None,
                "exit_code": exit_code,
                "reason": reason,
                "updated_at": now_fn(),
            },
        )

    def finish(exit_code, status, reason):
        resume_cmd = build_resume_command(repo, session_id)
        persist(status, exit_code=exit_code, reason=reason)
        log_raw(
            format_finish_summary(
                status=status,
                exit_code=exit_code,
                reason=reason,
                repo=repo,
                run_dir=run_dir,
                state_path=state_path,
                handoff=last_handoff,
                session_id=session_id,
                resume_command=resume_cmd,
                last_files=(
                    ("summary", last_summary_path),
                    ("events", last_events_path),
                    ("stderr", last_stderr_path),
                    ("stop", last_stop_archive),
                ),
            )
        )
        return {
            "exit_code": exit_code,
            "status": status,
            "reason": reason,
            "session_id": session_id,
            "resume_command": resume_cmd,
            "handoff": last_handoff,
            "attempts": attempt,
            "run_dir": str(run_dir),
            "state_file": str(state_path),
        }

    try:
      while True:
        if budget_deadline is not None and now_fn() >= budget_deadline:
            return finish(3, "budget_exhausted", "限额等待预算已耗尽，停止续跑。")

        if stop_path.exists():
            stop_path.unlink()

        attempt += 1
        prefix = f"{attempt:03d}"
        events_path = attempts_dir / f"{prefix}-events.jsonl"
        stderr_path = attempts_dir / f"{prefix}-stderr.log"
        summary_path = attempts_dir / f"{prefix}-summary.txt"
        last_events_path = events_path
        last_stderr_path = stderr_path
        last_summary_path = summary_path
        last_stop_archive = None

        if session_id is None:
            command = [
                codex_bin,
                "exec",
                "--json",
                "-o",
                str(summary_path),
                *exec_flags,
                "-",
            ]
        else:
            command = [
                codex_bin,
                "exec",
                "resume",
                "--json",
                "-o",
                str(summary_path),
                *resume_flags,
                session_id,
                "-",
            ]

        persist("running")
        log(
            f"attempt {attempt}: {'exec' if session_id is None else f'resume {session_id}'} "
            f"(events: {events_path})"
        )
        proc_rc = runner(command, repo, next_prompt, events_path, stderr_path)
        parsed = parse_events(events_path)

        stop, stop_err = read_stop_signal(stop_path)
        if stop_path.is_file():
            archived_stop = attempts_dir / f"{prefix}-stop.json"
            stop_path.rename(archived_stop)
            last_stop_archive = archived_stop

        if parsed["thread_id"]:
            if session_id is None:
                session_id = parsed["thread_id"]
            elif parsed["thread_id"] != session_id:
                return finish(
                    1,
                    "failed",
                    f"Resume returned mismatched session_id {parsed['thread_id']!r} "
                    f"(expected {session_id!r}). See {events_path}",
                )

        cli_ok = proc_rc == 0 and parsed["terminal_event"] == "turn.completed"
        if cli_ok:
            pending_result_path = None

        if stop is not None:
            last_outcome = stop["outcome"]
            last_handoff = stop.get("handoff")
            last_result_path = stop.get("result_path")

        # Rule 1: human_decision takes highest unconditional priority.
        if stop is not None and stop["outcome"] == "human_decision":
            return finish(2, "human_decision", stop["summary"])

        # Rule 2: done requires both valid stop.json AND cli_ok.
        if stop is not None and stop["outcome"] == "done":
            if cli_ok:
                return finish(0, "done", stop["summary"])
            return finish(
                1,
                "failed",
                f"stop.json reported done, but CLI did not complete cleanly "
                f"(exit={proc_rc}, terminal={parsed['terminal_event']}). See {stderr_path}",
            )

        # Rule 3: explicit handoff (quota_wait / wait_job) requires cli_ok and session_id.
        if stop is not None and cli_ok:
            if not session_id:
                return finish(
                    1,
                    "failed",
                    f"Cannot continue '{stop['outcome']}' without a captured session_id.",
                )
            if stop["outcome"] == "wait_job":
                handoff_path = Path(stop["handoff"])
                target_file = Path(stop["result_path"])
                verify_err = verify_pending_job_in_handoff(handoff_path, target_file)
                if verify_err is not None:
                    return finish(1, "failed", verify_err)
                # Preserve active budget_deadline; only clear consecutive transient streak.
                consecutive_transient = 0
                persist("waiting_job", reason=stop["summary"])
                log(f"waiting locally for job result: {target_file}")
                wait_status = wait_for_result_file(
                    target_file,
                    job_wait_timeout,
                    budget_deadline=budget_deadline,
                    now_fn=now_fn,
                    sleep_fn=sleep_fn,
                    poll_step=job_poll_step,
                )
                if wait_status == "budget_exhausted":
                    return finish(3, "budget_exhausted", "限额等待预算已耗尽，停止续跑。")
                if wait_status != "ready":
                    return finish(
                        1,
                        "job_wait_timeout",
                        f"Timed out waiting for background job result: {target_file}",
                    )
                pending_result_path = target_file
                next_prompt = build_resume_prompt(stop_path, result_path=pending_result_path)
                continue

            if stop["outcome"] == "quota_wait":
                consecutive_transient = 0
                if budget_deadline is None:
                    first_quota_at = now_fn()
                    budget_deadline = first_quota_at + max_wait_seconds
                persist("waiting_quota", reason=stop["summary"])
                log(f"quota_wait reported ({stop.get('provider') or 'worker'}); sleeping {wait_seconds:.0f}s")
                if not sleep_within_budget(
                    wait_seconds,
                    budget_deadline=budget_deadline,
                    now_fn=now_fn,
                    sleep_fn=sleep_fn,
                    poll_step=poll_step,
                ):
                    return finish(3, "budget_exhausted", "限额等待预算已耗尽，停止续跑。")
                next_prompt = build_resume_prompt(stop_path, result_path=pending_result_path)
                continue

        # Rule 4: cli_ok without valid stop.json stops safely without scanning summaries.
        if cli_ok:
            detail = stop_err or "coordinator exited cleanly without writing stop.json"
            return finish(1, "missing_stop", f"{detail}. See {summary_path}")

        # Rule 5: abnormal CLI exit (!cli_ok).
        if not session_id:
            return finish(
                1,
                "failed",
                f"Coordinator failed before establishing a session_id "
                f"(exit={proc_rc}, terminal={parsed['terminal_event']}). See {stderr_path}",
            )

        diag_text = select_failure_diagnostics(parsed, stderr_path)
        category = classify_failure(diag_text)

        if category == "quota":
            consecutive_transient = 0
            if budget_deadline is None:
                first_quota_at = now_fn()
                budget_deadline = first_quota_at + max_wait_seconds
            persist("waiting_quota", reason=diag_text[:240])
            log(f"coordinator hit quota; sleeping {wait_seconds:.0f}s before resume")
            if not sleep_within_budget(
                wait_seconds,
                budget_deadline=budget_deadline,
                now_fn=now_fn,
                sleep_fn=sleep_fn,
                poll_step=poll_step,
            ):
                return finish(3, "budget_exhausted", "限额等待预算已耗尽，停止续跑。")
            next_prompt = build_resume_prompt(stop_path, result_path=pending_result_path)
            continue

        if category == "transient":
            consecutive_transient += 1
            if consecutive_transient > len(TRANSIENT_BACKOFFS):
                return finish(
                    1,
                    "failed",
                    f"Transient error persisted for {consecutive_transient} consecutive attempts. "
                    f"See {stderr_path}",
                )
            delay = TRANSIENT_BACKOFFS[consecutive_transient - 1]
            persist("waiting_transient", reason=diag_text[:240])
            log(f"transient CLI error ({consecutive_transient}/{len(TRANSIENT_BACKOFFS)}); backing off {delay:.0f}s")
            if not sleep_within_budget(
                delay,
                budget_deadline=budget_deadline,
                now_fn=now_fn,
                sleep_fn=sleep_fn,
                poll_step=poll_step,
            ):
                return finish(3, "budget_exhausted", "限额等待预算已耗尽，停止续跑。")
            next_prompt = build_resume_prompt(stop_path, result_path=pending_result_path)
            continue

        return finish(
            1,
            "failed",
            f"Unrecoverable coordinator failure ({category}, exit={proc_rc}, "
            f"terminal={parsed['terminal_event']}). See {stderr_path}",
        )
    except KeyboardInterrupt:
        return finish(130, "interrupted", "Interrupted by signal.")


def default_run_dir():
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return Path.home() / ".local" / "state" / "deliver-tickets" / "runs" / f"{stamp}-{os.getpid()}"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo",
        type=Path,
        default=Path.cwd(),
        help="Target repository directory (default: current directory)",
    )
    prompt_group = parser.add_mutually_exclusive_group(required=True)
    prompt_group.add_argument("--prompt", dest="prompt_text", default=None, help="Initial delivery prompt text")
    prompt_group.add_argument("--prompt-file", type=Path, default=None, help="Initial delivery prompt file")
    parser.add_argument("--run-dir", type=Path, default=None, help="Fresh private state directory outside repo")
    parser.add_argument("--wait", default="20m", help="Quota wait interval (default: 20m)")
    parser.add_argument(
        "--max-wait",
        default="6h",
        help="Wall-clock window from first quota hit during which auto-resume is allowed (default: 6h)",
    )
    parser.add_argument("--job-wait-timeout", default="2h", help="Max local wait for wait_job (default: 2h)")
    parser.add_argument("--codex-bin", default="codex", help="Codex executable path")
    parser.add_argument("codex_flags", nargs=argparse.REMAINDER, help="Flags after '--' for Codex")
    args = parser.parse_args(argv)

    def handle_sigterm(_signum, _frame):
        raise KeyboardInterrupt()

    signal.signal(signal.SIGTERM, handle_sigterm)

    try:
        wait_seconds = parse_duration(args.wait)
        max_wait_seconds = parse_duration(args.max_wait)
        job_wait_timeout = parse_duration(args.job_wait_timeout)
        run_dir = (args.run_dir or default_run_dir()).resolve()
        outcome = run_loop(
            repo=args.repo.resolve(),
            prompt_file=args.prompt_file.resolve() if args.prompt_file is not None else None,
            prompt_text=args.prompt_text,
            run_dir=run_dir,
            wait_seconds=wait_seconds,
            max_wait_seconds=max_wait_seconds,
            job_wait_timeout=job_wait_timeout,
            codex_bin=args.codex_bin,
            raw_codex_flags=args.codex_flags,
        )
    except KeyboardInterrupt:
        print("[deliver-loop] interrupted", file=sys.stderr)
        return 130
    except (OSError, ValueError) as error:
        print(f"deliver-loop error: {error}", file=sys.stderr)
        return 1

    print(json.dumps(outcome, ensure_ascii=False))
    return outcome["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
