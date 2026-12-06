#!/usr/bin/env python3
"""Publish a local Codex result for a coordinator waiting in another host."""

import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from job_liveness import (  # noqa: E402
    PUBLISHER_FILENAME,
    call_liveness_probe,
    inspect_worker_state,
    is_pid_alive,
    process_start_token,
    read_publisher_record,
    write_publisher_record,
)

CLAIM_FILENAME = ".claim"
START_GO_TOKEN = b"GO"


def claim_job_dir(job):
    """Atomically claim exclusive ownership of a fresh or empty job directory."""
    job = Path(job).resolve()
    job.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(job, 0o700)
    for existing in (CLAIM_FILENAME, "events.jsonl", "result.json", PUBLISHER_FILENAME):
        if (job / existing).exists():
            raise FileExistsError(f"Job directory already claimed: {job}")
    claim_path = job / CLAIM_FILENAME
    try:
        fd = os.open(claim_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise FileExistsError(f"Job directory already claimed: {job}") from None
    try:
        os.write(fd, f"{os.getpid()}\n".encode("utf-8"))
    finally:
        os.close(fd)
    return claim_path


def _release_claim_files(job):
    for name in (PUBLISHER_FILENAME, CLAIM_FILENAME):
        try:
            (job / name).unlink()
        except FileNotFoundError:
            pass


def _read_confirmation_fd(fd):
    chunks = []
    try:
        while True:
            chunk = os.read(fd, 16)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        os.close(fd)
    return b"".join(chunks)


def _reap_unconfirmed_child(proc):
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        proc.wait(timeout=5)


def start(job, worktree, prompt, options):
    job = Path(job).resolve()
    worktree = Path(worktree).resolve()
    prompt = Path(prompt).resolve()
    if not worktree.is_dir():
        raise ValueError(f"Worktree directory not found: {worktree}")
    if not prompt.is_file():
        raise ValueError(f"Prompt file not found: {prompt}")

    claim_job_dir(job)
    go_r, go_w = os.pipe()
    proc = None
    confirmed = False
    try:
        os.set_inheritable(go_r, True)
        os.set_inheritable(go_w, False)
        command = [
            sys.executable,
            "-B",
            str(Path(__file__).resolve()),
            "run",
            "--detached-fd",
            str(go_r),
            str(job),
            str(worktree),
            str(prompt),
            *options,
        ]
        launcher_log = job / "launcher.log"
        with launcher_log.open("ab") as log_handle:
            proc = subprocess.Popen(
                command,
                cwd=worktree,
                stdin=subprocess.DEVNULL,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                pass_fds=(go_r,),
                close_fds=True,
            )
        os.close(go_r)
        go_r = None

        pid_lstart = process_start_token(proc.pid)
        publisher_path = write_publisher_record(
            job,
            pid=proc.pid,
            pgid=proc.pid,
            pid_lstart=pid_lstart,
        )
        os.write(go_w, START_GO_TOKEN)
        os.close(go_w)
        go_w = None
        confirmed = True
    except BaseException:
        if go_r is not None:
            try:
                os.close(go_r)
            except OSError:
                pass
        if go_w is not None:
            try:
                os.close(go_w)
            except OSError:
                pass
        if proc is not None and not confirmed:
            _reap_unconfirmed_child(proc)
        if not confirmed:
            _release_claim_files(job)
        raise

    return {
        "status": "started",
        "pid": proc.pid,
        "job": str(job),
        "result_path": str((job / "result.json").resolve()),
        "publisher_path": str(publisher_path),
    }


def publish(job, worktree, prompt, options, *, already_claimed=False):
    job = Path(job).resolve()
    stdout = job / "events.jsonl"
    summary = job / "summary.txt"
    resume = options[:1] == ["resume"]
    mode, flags = (options[:1], options[1:]) if resume else ([], options)
    command = ["codex", "exec", *mode, "--json", "-o", str(summary), *flags, "-"]

    if not already_claimed:
        claim_job_dir(job)
    else:
        job.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(job, 0o700)

    existing = read_publisher_record(job / "result.json")
    started_at = existing.get("started_at") if existing else time.time()
    pid = os.getpid()
    pgid = os.getpgrp() if hasattr(os, "getpgrp") else pid
    pid_lstart = process_start_token(pid)
    write_publisher_record(
        job,
        pid=pid,
        pgid=pgid,
        pid_lstart=pid_lstart,
        started_at=started_at,
    )

    with prompt.open("rb") as request, stdout.open("xb") as events:
        with (job / "stderr.log").open("xb") as diagnostics:
            try:
                worker = subprocess.Popen(
                    command, cwd=worktree, stdin=request, stdout=events, stderr=diagnostics
                )
            except OSError as error:
                diagnostics.write(f"{error}\n".encode())
                status = 1
            else:
                try:
                    worker_pgid = os.getpgid(worker.pid)
                except OSError:
                    worker_pgid = pgid
                worker_lstart = process_start_token(worker.pid)
                write_publisher_record(
                    job,
                    pid=pid,
                    pgid=pgid,
                    pid_lstart=pid_lstart,
                    worker_pid=worker.pid,
                    worker_pgid=worker_pgid,
                    worker_lstart=worker_lstart,
                    started_at=started_at,
                )
                status = worker.wait()

    thread_id = None
    terminal = None
    with stdout.open("rb") as events:
        for line in events:
            try:
                event = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if not isinstance(event, dict):
                continue
            if event.get("type") == "thread.started":
                thread_id = event.get("thread_id")
            elif event.get("type") in ("turn.completed", "turn.failed"):
                terminal = event["type"]

    result = {
        "status": "completed" if status == 0 and terminal == "turn.completed" else "failed",
        "process_exit_code": status,
        "session_id": thread_id,
        "terminal_event": terminal,
    }
    pending = job / "result.tmp"
    pending.write_text(json.dumps(result) + "\n", encoding="utf-8")
    pending.rename(job / "result.json")
    return result


def wait(
    job,
    timeout,
    *,
    is_pid_alive_fn=is_pid_alive,
    now_fn=time.monotonic,
    sleep_fn=time.sleep,
):
    job = Path(job).resolve()
    deadline = now_fn() + timeout
    result = job / "result.json"
    if result.is_file():
        return json.loads(result.read_text(encoding="utf-8"))
    while True:
        current = now_fn()
        if current >= deadline:
            return {"status": "timeout"}
        if result.is_file():
            return json.loads(result.read_text(encoding="utf-8"))
        remaining = deadline - current
        if remaining <= 0:
            return {"status": "timeout"}

        record = read_publisher_record(result)
        if record is not None:
            alive = call_liveness_probe(
                is_pid_alive_fn,
                record["pid"],
                expected_lstart=record.get("pid_lstart"),
                timeout=remaining,
            )
            after_probe = now_fn()
            if after_probe >= deadline:
                return {"status": "timeout"}
            if not alive:
                if result.is_file():
                    return json.loads(result.read_text(encoding="utf-8"))
                worker_pid, worker_state = inspect_worker_state(
                    record,
                    is_pid_alive_fn=is_pid_alive_fn,
                    timeout=max(0.05, deadline - after_probe),
                )
                return {
                    "status": "job_exited",
                    "pid": record["pid"],
                    "worker_pid": worker_pid,
                    "worker_state": worker_state,
                }
            remaining = deadline - after_probe
            if remaining <= 0:
                return {"status": "timeout"}

        sleep_fn(min(1, remaining))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    start_parser = actions.add_parser(
        "start", help="Start a detached Codex job in a new session and publish its PID"
    )
    run_parser = actions.add_parser("run", help="Run Codex from a trusted host terminal")
    run_parser.add_argument("--detached-fd", type=int, default=None, help=argparse.SUPPRESS)
    for sub in (start_parser, run_parser):
        sub.add_argument("job", type=Path, help="Fresh private job directory, created if missing")
        sub.add_argument("worktree", type=Path)
        sub.add_argument("prompt", type=Path, help="Local prompt file")
        sub.add_argument("codex_options", nargs=argparse.REMAINDER)
    watch = actions.add_parser("wait", help="Wait for the host to publish the result")
    watch.add_argument("job", type=Path)
    watch.add_argument("--timeout", type=int, required=True, help="Maximum wait in seconds")
    args = parser.parse_args()
    try:
        if args.action == "start":
            result = start(args.job, args.worktree, args.prompt, args.codex_options)
        elif args.action == "run":
            already_claimed = False
            if args.detached_fd is not None:
                token = _read_confirmation_fd(args.detached_fd)
                if token != START_GO_TOKEN:
                    return 1
                already_claimed = True
            result = publish(
                args.job,
                args.worktree,
                args.prompt,
                args.codex_options,
                already_claimed=already_claimed,
            )
        else:
            result = wait(args.job, args.timeout)
    except (OSError, ValueError) as error:
        print(f"Codex job error: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return {"started": 0, "completed": 0, "timeout": 124}.get(result["status"], 1)


if __name__ == "__main__":
    sys.exit(main())
