#!/usr/bin/env python3
"""Supervise an overnight Codex coordinator run across 5-hour quota windows."""

import argparse
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import time

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from job_liveness import (  # noqa: E402
    call_liveness_probe,
    inspect_worker_state,
    is_pid_alive,
    parse_pid,
    read_publisher_record,
)

DEFAULT_COORDINATOR_MODEL = "gpt-6.2-sol"
DEFAULT_COORDINATOR_EFFORT = "medium"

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
    model_flags = []
    model_overridden = False
    effort_overridden = False
    add_dirs = []
    value_flags = {
        "--sandbox": "-s",
        "-s": "-s",
        "--add-dir": "--add-dir",
        "--model": "-m",
        "-m": "-m",
        "--config": "-c",
        "-c": "-c",
    }
    tokens = iter(flags)
    for token in tokens:
        if token in ("-", "--"):
            raise ValueError(f"Do not pass {token!r}; deliver-loop manages stdin.")

        if token.startswith("--"):
            flag_name, has_value, value = token.partition("=")
        elif token.startswith("-"):
            flag_name, value = token[:2], token[2:]
            has_value = bool(value)
            if value.startswith("="):
                value = value[1:]
        else:
            flag_name, has_value, value = token, False, ""

        if flag_name in OWNED_SHORT_FLAGS or flag_name in OWNED_LONG_FLAGS:
            raise ValueError(f"Flag {flag_name} is managed by deliver-loop.")
        if flag_name in RESUME_UNSUPPORTED_SHORT_FLAGS or flag_name in RESUME_UNSUPPORTED_LONG_FLAGS:
            hint = ""
            if flag_name in ("-C", "--cd"):
                hint = " Use --repo instead."
            elif flag_name == "--ephemeral":
                hint = " Persistent sessions are required for resume."
            raise ValueError(
                f"Flag {flag_name} is not compatible with 'codex exec resume'.{hint}"
            )

        flag = value_flags.get(flag_name)
        if flag is None:
            exec_flags.append(token)
            resume_flags.append(token)
            continue

        if not has_value:
            value = next(tokens, "")
        if not value.strip() or value.startswith("-"):
            raise ValueError(f"Flag {flag_name} requires a value.")

        if flag == "-m":
            model_overridden = True
            model_flags.extend([flag, value])
            continue

        if flag == "-c":
            key, equals, _ = value.partition("=")
            key = key.strip()
            if equals and key in ("model", "model_reasoning_effort"):
                if key == "model":
                    model_overridden = True
                else:
                    effort_overridden = True
                model_flags.extend([flag, value])
                continue

        exec_flags.extend([flag, value])
        if flag == "-s":
            resume_flags.extend(["-c", f"sandbox_mode={json.dumps(value)}"])
        elif flag == "--add-dir":
            add_dirs.append(value)
        else:
            resume_flags.extend([flag, value])

    if add_dirs:
        roots = json.dumps(add_dirs)
        resume_flags.extend(["-c", f"sandbox_workspace_write.writable_roots={roots}"])
    if not model_overridden:
        model_flags.extend(["-m", DEFAULT_COORDINATOR_MODEL])
    if not effort_overridden:
        model_flags.extend(["-c", f"model_reasoning_effort={json.dumps(DEFAULT_COORDINATOR_EFFORT)}"])
    return exec_flags, resume_flags, model_flags


DECISION_RULE = (
    "- Use 'human_decision' for missing authorization, required spec or acceptance criteria changes, "
    "or two consecutive failed repairs targeting the same root cause. "
    "Track attempts and verification evidence per cause in handoff.json. "
    "Once the original fix is verified, continue with newly discovered independent in-scope blockers "
    "starting at zero failed repairs each.\n"
)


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
        '   "pid": 12345 (optional detached publisher PID for wait_job liveness monitoring),\n'
        '   "summary": "one short sentence"}\n'
        "- Use 'done' only when all authorized tickets are complete and verified.\n"
        f"{DECISION_RULE}"
        "- Use 'quota_wait' when a worker or provider hits a quota limit after saving handoff.json. Include the exact provider 'Try again at ...' time in summary when available."
        " For 'Your workspace is out of credits', use quota_wait and preserve that phrase in summary.\n"
        "- Use 'wait_job' ONLY when a detached job with a result publisher is still running AND its "
        "exclusive result_path is recorded under handoff.json's pending_job "
        '({"status": "running", "result_path": "...", "pid": 12345}).\n'
        "- Launch detached Codex jobs with scripts/codex-job.py start (or Python "
        "subprocess.Popen(..., start_new_session=True) for non-Codex publishers); never launch "
        "background jobs with shell 'nohup ... &'.\n"
    )
    return base_prompt.rstrip() + contract


def build_resume_prompt(stop_path, *, result_path=None):
    if result_path:
        return (
            f"The background job result is now ready at {result_path}. "
            "Read that saved result first and check handoff.json; do not launch a duplicate job. "
            f"Before stopping intentionally, atomically write the updated status to {stop_path}.\n"
            f"{DECISION_RULE}"
        )
    return (
        "The quota/retry wait window has elapsed. Check the current worktree and handoff.json, "
        "continue from where you stopped without redoing completed work, and atomically write "
        f"the updated status to {stop_path} before stopping intentionally.\n"
        f"{DECISION_RULE}"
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
    if "workspace is out of credits" in lowered:
        return "workspace_credits"
    for pattern in QUOTA_PATTERNS:
        if pattern in lowered:
            return "quota"
    for pattern in TRANSIENT_PATTERNS:
        if pattern in lowered:
            return "transient"
    return "unknown"


def read_publisher_pid(result_path):
    record = read_publisher_record(result_path)
    return record["pid"] if record is not None else None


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
        _, pid_err = parse_pid(data.get("pid"), "wait_job pid")
        if pid_err is not None:
            return None, pid_err
    return data, None


def verify_pending_job_in_handoff(handoff_path, result_path, stop_pid=None):
    if not handoff_path.is_file():
        return f"wait_job handoff file not found: {handoff_path}", None
    try:
        record = json.loads(handoff_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        return f"cannot read handoff.json for wait_job: {error}", None
    if not isinstance(record, dict):
        return "handoff.json must be a JSON object", None
    if record.get("status") == "done":
        return "handoff.json status is already done; refusing wait_job", None
    pending_job = record.get("pending_job")
    if not isinstance(pending_job, dict):
        return "handoff.json is missing a pending_job object for wait_job", None
    job_status = pending_job.get("status")
    if isinstance(job_status, str) and job_status.strip().lower() in COMPLETED_JOB_STATUSES:
        return f"handoff.json pending_job is no longer pending (status={job_status!r})", None
    recorded_raw = pending_job.get("result_path")
    if not isinstance(recorded_raw, str) or not recorded_raw.strip():
        return "handoff.json pending_job is missing result_path", None
    recorded = Path(recorded_raw)
    if not recorded.is_absolute():
        recorded = handoff_path.parent / recorded
    if recorded.resolve() != result_path.resolve():
        return (
            f"wait_job result_path {result_path} does not match "
            f"handoff.json pending_job.result_path {recorded}"
        ), None
    handoff_pid, pid_err = parse_pid(pending_job.get("pid"), "handoff.json pending_job.pid")
    if pid_err is not None:
        return pid_err, None
    if stop_pid is not None and handoff_pid is not None and stop_pid != handoff_pid:
        return (
            f"wait_job pid {stop_pid} does not match "
            f"handoff.json pending_job.pid {handoff_pid}"
        ), None
    explicit_pid = stop_pid if stop_pid is not None else handoff_pid
    trusted_record = read_publisher_record(result_path)
    if (
        explicit_pid is not None
        and trusted_record is not None
        and trusted_record["pid"] != explicit_pid
    ):
        return (
            f"wait_job pid {explicit_pid} conflicts with trusted publisher.json pid "
            f"{trusted_record['pid']} for {result_path}"
        ), None
    return None, explicit_pid


def build_resume_command(repo, session_id, model_flags):
    if not session_id:
        return None
    command = shlex.join(["codex", "resume", *model_flags, session_id])
    return f"cd {shlex.quote(str(repo))} && {command}"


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


RESET_HINT = re.compile(
    r"try again at\s+(?:([a-z]{3})\s+(\d{1,2})(?:st|nd|rd|th)?,\s+(\d{4})\s+)?"
    r"(0?[1-9]|1[0-2]):([0-5]\d)\s*([ap]m)\b", re.IGNORECASE,
)
MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()


def quota_delay(message, now, fallback):
    """Parse local Codex reset hints with a minute of grace."""
    match = RESET_HINT.search(message)
    if not match:
        return fallback
    month, day, year, hour, minute, period = match.groups()
    try:
        local = datetime.fromtimestamp(now)
        reset = local.replace(hour=int(hour) % 12 + (12 if period.lower() == "pm" else 0),
                              minute=int(minute), second=0, microsecond=0)
        if month:
            reset = reset.replace(year=int(year), month=MONTHS.index(month.lower()) + 1, day=int(day))
        elif reset <= local:
            reset += timedelta(days=1)
            if reset - local > timedelta(hours=12):
                return fallback
        delay = reset.timestamp() - now
    except (ValueError, OverflowError, OSError):
        return fallback
    return delay + 60 if delay > 0 else fallback


def completed_job(path):
    """Require the successful terminal record emitted by codex-job.py."""
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return (
        isinstance(result, dict)
        and result.get("status") == "completed"
        and result.get("terminal_event") == "turn.completed"
        and result.get("process_exit_code") == 0
    )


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


def _check_wait_deadlines(now_fn, *, job_deadline, budget_deadline):
    now = now_fn()
    if budget_deadline is not None and now >= budget_deadline:
        return "budget_exhausted", now
    if now >= job_deadline:
        return "timeout", now
    return None, now


def wait_for_result_file(
    result_path,
    timeout,
    *,
    budget_deadline,
    now_fn,
    sleep_fn,
    poll_step,
    job_pid=None,
    job_pid_lstart=None,
    is_pid_alive_fn=is_pid_alive,
    diag_out=None,
):
    job_deadline = now_fn() + timeout
    wait_end = job_deadline if budget_deadline is None else min(job_deadline, budget_deadline)

    def deadline():
        return _check_wait_deadlines(now_fn, job_deadline=job_deadline, budget_deadline=budget_deadline)

    def observe():
        # A publisher writes its identity before publishing the result.
        ready = result_path.is_file()
        record = read_publisher_record(result_path)
        expired, now = deadline()
        if expired is not None:
            return expired, None, now
        if job_pid is not None and record is not None:
            recorded_lstart = record.get("pid_lstart")
            pid_reused = (
                job_pid_lstart is not None
                and recorded_lstart is not None
                and recorded_lstart != job_pid_lstart
            )
            if record["pid"] != job_pid or pid_reused:
                if diag_out is not None:
                    diag_out.update(conflict_pid=record["pid"], conflict_lstart=recorded_lstart)
                return "pid_conflict", None, now
        return ("ready" if ready else None), record, now

    while True:
        expired, _ = deadline()
        if expired is not None:
            return expired
        status, record, now = observe()
        if status is not None:
            return status
        pid = job_pid if job_pid is not None else (record["pid"] if record is not None else None)
        if pid is not None:
            expected_lstart = record.get("pid_lstart") if record is not None else None
            if job_pid is not None and job_pid_lstart is not None:
                expected_lstart = job_pid_lstart
            alive = call_liveness_probe(
                is_pid_alive_fn, pid, expected_lstart=expected_lstart, timeout=wait_end - now
            )
            expired, now = deadline()
            if expired is not None:
                return expired
            if alive is False:
                status, latest, now = observe()
                if status is not None:
                    return status
                if latest is not None and (
                    latest["pid"] != pid
                    or (expected_lstart and latest.get("pid_lstart")
                        and latest["pid_lstart"] != expected_lstart)
                ):
                    # The directory may have been reclaimed during the probe.
                    # Observe the new publisher on the next poll.
                    sleep_fn(min(poll_step, wait_end - now))
                    continue
                worker_pid, worker_state = inspect_worker_state(
                    latest if latest is not None else record,
                    is_pid_alive_fn=is_pid_alive_fn,
                    timeout=wait_end - now,
                )
                expired, _ = deadline()
                if expired is not None:
                    return expired
                if diag_out is not None:
                    diag_out.update(pid=pid, worker_pid=worker_pid, worker_state=worker_state)
                return "job_exited"

        sleep_fn(min(poll_step, wait_end - now))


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


class _ResumeDeadlineReached(Exception):
    pass


def default_runner(command, cwd, prompt_text, events_path, stderr_path, *, before_spawn=None):
    request = prompt_text.encode("utf-8")
    try:
        with events_path.open("xb") as events, stderr_path.open("xb") as stderr:
            if before_spawn is not None:
                before_spawn()
            try:
                proc = subprocess.run(
                    command,
                    cwd=cwd,
                    input=request,
                    stdout=events,
                    stderr=stderr,
                )
                return proc.returncode
            except OSError as error:
                stderr.write(f"{error}\n".encode("utf-8"))
                return 1
    except _ResumeDeadlineReached:
        events_path.unlink(missing_ok=True)
        stderr_path.unlink(missing_ok=True)
        raise


def run_loop(
    *,
    repo,
    run_dir,
    wait_seconds,
    max_wait_seconds,
    job_wait_timeout,
    max_run_seconds=86400.0,
    prompt_file=None,
    prompt_text=None,
    codex_bin="codex",
    raw_codex_flags=(),
    runner=default_runner,
    now_fn=time.time,
    sleep_fn=time.sleep,
    poll_step=30.0,
    job_poll_step=5.0,
    is_pid_alive_fn=is_pid_alive,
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

    exec_flags, resume_flags, model_flags = prepare_codex_flags(raw_codex_flags)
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
    run_deadline = now_fn() + max_run_seconds
    budget_deadline = run_deadline
    quota_windows = 0
    quota_kind = None
    completed_paths = set()
    retry_at = None
    consecutive_transient = 0
    pending_result_path = None
    next_prompt = initial_prompt
    last_outcome = None
    last_handoff = None
    last_result_path = None
    last_job_pid = None
    last_worker_pid = None
    last_worker_state = None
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
                "resume_command": build_resume_command(repo, session_id, model_flags),
                "attempt": attempt,
                "first_quota_at": first_quota_at,
                "run_deadline": run_deadline,
                "quota_windows": quota_windows,
                "quota_kind": quota_kind,
                "retry_at": retry_at,
                "budget_deadline": budget_deadline,
                "consecutive_transient": consecutive_transient,
                "last_outcome": last_outcome,
                "last_handoff": last_handoff,
                "last_result_path": last_result_path,
                "last_job_pid": last_job_pid,
                "last_worker_pid": last_worker_pid,
                "last_worker_state": last_worker_state,
                "last_events_file": str(last_events_path) if last_events_path is not None else None,
                "last_stderr_file": str(last_stderr_path) if last_stderr_path is not None else None,
                "last_summary_file": str(last_summary_path) if last_summary_path is not None else None,
                "exit_code": exit_code,
                "reason": reason,
                "updated_at": now_fn(),
            },
        )

    def finish(exit_code, status, reason):
        resume_cmd = build_resume_command(repo, session_id, model_flags)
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

    def exhausted():
        reason = ("已达到或下一次重试将超过总运行时限。" if budget_deadline == run_deadline
                  else "已达到或下一次重试将超过连续限额等待时限。")
        if quota_kind == "workspace_credits":
            reason += " 工作区余额不足（workspace is out of credits），请确认额度已恢复后再续跑。"
        return finish(3, "budget_exhausted", reason)

    def wait_for_quota(message, provider, kind):
        nonlocal first_quota_at, budget_deadline, quota_windows, retry_at, consecutive_transient
        nonlocal quota_kind
        quota_kind = kind
        if quota_kind == "workspace_credits":
            log(f"{provider}: workspace is out of credits. Credits may need to be added before retry succeeds.")
        consecutive_transient = 0
        now = now_fn()
        if first_quota_at is None:
            first_quota_at = now
            quota_windows += 1
            budget_deadline = min(run_deadline, now + max_wait_seconds)
        delay = quota_delay(message, now, wait_seconds)
        retry_at = now + delay
        persist("waiting_quota", reason=message[:240])
        log(f"{provider} quota window {quota_windows}; requested delay {delay:.0f}s")
        if not sleep_within_budget(
            delay, budget_deadline=budget_deadline, now_fn=now_fn, sleep_fn=sleep_fn, poll_step=poll_step,
        ):
            return False
        retry_at = None
        return True

    def check_resume_deadline():
        if budget_deadline is not None and now_fn() >= budget_deadline:
            raise _ResumeDeadlineReached

    try:
      while True:
        if budget_deadline is not None and now_fn() >= budget_deadline:
            return exhausted()

        if stop_path.exists():
            stop_path.unlink()

        previous_attempt = (
            attempt, last_events_path, last_stderr_path, last_summary_path, last_stop_archive
        )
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
                *model_flags,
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
                *model_flags,
                *resume_flags,
                session_id,
                "-",
            ]

        persist("running")
        log(
            f"attempt {attempt}: {'exec' if session_id is None else f'resume {session_id}'} "
            f"(events: {events_path})"
        )
        try:
            check_resume_deadline()
            runner_args = (command, repo, next_prompt, events_path, stderr_path)
            if runner is default_runner:
                proc_rc = runner(*runner_args, before_spawn=check_resume_deadline)
            else:
                proc_rc = runner(*runner_args)
        except _ResumeDeadlineReached:
            attempt, last_events_path, last_stderr_path, last_summary_path, last_stop_archive = previous_attempt
            return exhausted()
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
            if stop["outcome"] != "wait_job":
                last_job_pid = None
                last_worker_pid = None
                last_worker_state = None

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
                verify_err, explicit_pid = verify_pending_job_in_handoff(
                    handoff_path, target_file, stop_pid=stop.get("pid")
                )
                if verify_err is not None:
                    return finish(1, "failed", verify_err)
                initial_record = read_publisher_record(target_file)
                effective_pid = (
                    explicit_pid
                    if explicit_pid is not None
                    else (initial_record["pid"] if initial_record is not None else None)
                )
                initial_lstart = (
                    initial_record.get("pid_lstart")
                    if initial_record is not None
                    and (explicit_pid is None or initial_record["pid"] == explicit_pid)
                    else None
                )
                last_job_pid = effective_pid
                last_worker_pid = None
                last_worker_state = None
                # Preserve active budget_deadline; only clear consecutive transient streak.
                consecutive_transient = 0
                persist("waiting_job", reason=stop["summary"])
                pid_note = f" (pid={effective_pid})" if effective_pid is not None else ""
                log(f"waiting locally for job result: {target_file}{pid_note}")
                wait_diag = {}
                wait_status = wait_for_result_file(
                    target_file,
                    job_wait_timeout,
                    budget_deadline=budget_deadline,
                    now_fn=now_fn,
                    sleep_fn=sleep_fn,
                    poll_step=job_poll_step,
                    job_pid=explicit_pid,
                    job_pid_lstart=initial_lstart,
                    is_pid_alive_fn=is_pid_alive_fn,
                    diag_out=wait_diag,
                )
                if wait_status == "budget_exhausted":
                    return exhausted()
                if wait_status == "pid_conflict":
                    recorded_pid = wait_diag["conflict_pid"]
                    if recorded_pid == explicit_pid:
                        reason = (
                            f"wait_job pid {explicit_pid} was reused. Expected process start "
                            f"{initial_lstart!r}, but publisher.json recorded "
                            f"{wait_diag['conflict_lstart']!r} for {target_file}"
                        )
                    else:
                        reason = (
                            f"wait_job pid {explicit_pid} conflicts with trusted publisher.json pid "
                            f"{recorded_pid} for {target_file}"
                        )
                    return finish(1, "failed", reason)
                if wait_status == "job_exited":
                    dead_pid = wait_diag.get("pid", effective_pid)
                    worker_pid = wait_diag.get("worker_pid")
                    worker_state = wait_diag.get("worker_state", "unknown")
                    last_job_pid = dead_pid
                    last_worker_pid = worker_pid
                    last_worker_state = worker_state
                    pid_detail = f" (pid={dead_pid})" if dead_pid is not None else ""
                    if worker_state == "running":
                        worker_detail = (
                            f"worker (pid={worker_pid}) is still running — "
                            "inspect or stop it before retrying"
                        )
                    elif worker_state == "exited":
                        worker_detail = f"worker (pid={worker_pid}) has exited"
                    else:
                        worker_detail = (
                            "worker state is unknown — check running processes before retrying"
                        )
                    return finish(
                        1,
                        "job_exited",
                        f"Background job publisher{pid_detail} exited without publishing "
                        f"result: {target_file}; {worker_detail}.",
                    )
                if wait_status != "ready":
                    return finish(
                        1,
                        "job_wait_timeout",
                        f"Timed out waiting for background job result: {target_file}",
                    )
                # A dispatch, failed job or replayed result is not progress.
                job_key = target_file.resolve()
                if job_key not in completed_paths and completed_job(target_file):
                    if now_fn() >= budget_deadline:
                        return exhausted()
                    completed_paths.add(job_key)
                    first_quota_at = None
                    quota_kind = None
                    budget_deadline = run_deadline
                pending_result_path = target_file
                next_prompt = build_resume_prompt(stop_path, result_path=pending_result_path)
                continue

            if stop["outcome"] == "quota_wait":
                kind = classify_failure(stop["summary"])
                if not wait_for_quota(stop["summary"], stop.get("provider") or "worker",
                                      "workspace_credits" if kind == "workspace_credits" else "quota"):
                    return exhausted()
                next_prompt = build_resume_prompt(stop_path, result_path=pending_result_path)
                continue

        # Rule 4: cli_ok without valid stop.json stops safely without scanning summaries.
        if cli_ok:
            detail = stop_err or "coordinator exited cleanly without writing stop.json"
            return finish(1, "missing_stop", f"{detail}. See {summary_path}")

        # Rule 5: abnormal CLI exit (!cli_ok).
        diag_text = select_failure_diagnostics(parsed, stderr_path)
        category = classify_failure(diag_text)
        diagnostic_path = events_path if parsed["failure_diag"] else stderr_path
        if not session_id:
            return finish(
                1,
                "failed",
                f"Coordinator failed before establishing a session_id "
                f"({category}, exit={proc_rc}, terminal={parsed['terminal_event']}). See {diagnostic_path}",
            )

        if category in ("quota", "workspace_credits"):
            if not wait_for_quota(diag_text, "coordinator", category):
                return exhausted()
            next_prompt = build_resume_prompt(stop_path, result_path=pending_result_path)
            continue

        if category == "transient":
            consecutive_transient += 1
            if consecutive_transient > len(TRANSIENT_BACKOFFS):
                return finish(
                    1,
                    "failed",
                    f"Transient error persisted for {consecutive_transient} consecutive attempts. "
                    f"See {diagnostic_path}",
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
                return exhausted()
            next_prompt = build_resume_prompt(stop_path, result_path=pending_result_path)
            continue

        return finish(
            1,
            "failed",
            f"Unrecoverable coordinator failure ({category}, exit={proc_rc}, "
            f"terminal={parsed['terminal_event']}). See {diagnostic_path}",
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
        help="Continuous quota window until verified job progress (default: 6h)",
    )
    parser.add_argument("--max-run", default="24h", help="Overall auto-resume window (default: 24h)")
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
            max_run_seconds=parse_duration(args.max_run),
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
