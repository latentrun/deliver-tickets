#!/usr/bin/env python3
"""Publish a local Codex result for a coordinator waiting in another host."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time


PUBLISHER_FILENAME = "publisher.json"


def detach_session():
    """Move this process into its own POSIX session/process group when possible."""
    if hasattr(os, "setsid"):
        try:
            os.setsid()
        except OSError:
            pass


def write_publisher(job, *, pid, pgid=None):
    payload = {
        "pid": pid,
        "pgid": pid if pgid is None else pgid,
        "started_at": time.time(),
        "result_path": str(job / "result.json"),
    }
    tmp = job / f"publisher.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    tmp.rename(job / PUBLISHER_FILENAME)
    return job / PUBLISHER_FILENAME


def read_publisher_pid(job):
    publisher = job / PUBLISHER_FILENAME
    if not publisher.is_file():
        return None
    try:
        data = json.loads(publisher.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    pid = data.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    recorded = data.get("result_path")
    if isinstance(recorded, str) and recorded.strip():
        if Path(recorded).resolve() != (job / "result.json").resolve():
            return None
    return pid


def is_pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    try:
        out = subprocess.check_output(
            ["ps", "-o", "stat=", "-p", str(pid)],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except subprocess.CalledProcessError:
        return False
    except OSError:
        return True
    if not out:
        return False
    return not out.startswith("Z")


def start(job, worktree, prompt, options):
    job = job.resolve()
    worktree = worktree.resolve()
    prompt = prompt.resolve()
    if not worktree.is_dir():
        raise ValueError(f"Worktree directory not found: {worktree}")
    if not prompt.is_file():
        raise ValueError(f"Prompt file not found: {prompt}")
    if (
        (job / "events.jsonl").exists()
        or (job / "result.json").exists()
        or (job / PUBLISHER_FILENAME).exists()
    ):
        raise FileExistsError(f"Job directory already contains run artifacts: {job}")

    job.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(job, 0o700)
    command = [
        sys.executable,
        "-B",
        str(Path(__file__).resolve()),
        "run",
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
            close_fds=True,
        )
    publisher_path = write_publisher(job, pid=proc.pid, pgid=proc.pid)
    return {
        "status": "started",
        "pid": proc.pid,
        "job": str(job),
        "result_path": str(job / "result.json"),
        "publisher_path": str(publisher_path),
    }


def publish(job, worktree, prompt, options):
    job = job.resolve()
    stdout = job / "events.jsonl"
    summary = job / "summary.txt"
    resume = options[:1] == ["resume"]
    mode, flags = (options[:1], options[1:]) if resume else ([], options)
    command = ["codex", "exec", *mode, "--json", "-o", str(summary), *flags, "-"]

    job.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(job, 0o700)
    pgid = os.getpgrp() if hasattr(os, "getpgrp") else os.getpid()
    write_publisher(job, pid=os.getpid(), pgid=pgid)
    with prompt.open("rb") as request, stdout.open("xb") as events:
        with (job / "stderr.log").open("xb") as diagnostics:
            try:
                status = subprocess.run(
                    command, cwd=worktree, stdin=request, stdout=events, stderr=diagnostics
                ).returncode
            except OSError as error:
                diagnostics.write(f"{error}\n".encode())
                status = 1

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


def wait(job, timeout, *, is_pid_alive_fn=is_pid_alive):
    job = job.resolve()
    deadline = time.monotonic() + timeout
    result = job / "result.json"
    while True:
        if result.is_file():
            return json.loads(result.read_text(encoding="utf-8"))
        pid = read_publisher_pid(job)
        if pid is not None and not is_pid_alive_fn(pid):
            if result.is_file():
                return json.loads(result.read_text(encoding="utf-8"))
            return {"status": "job_exited", "pid": pid}
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"status": "timeout"}
        time.sleep(min(1, remaining))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    for name, help_text in (
        ("start", "Start a detached Codex job in a new session and publish its PID"),
        ("run", "Run Codex from a trusted host terminal"),
    ):
        sub = actions.add_parser(name, help=help_text)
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
            detach_session()
            result = publish(args.job, args.worktree, args.prompt, args.codex_options)
        else:
            result = wait(args.job, args.timeout)
    except (OSError, ValueError) as error:
        print(f"Codex job error: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return {"started": 0, "completed": 0, "timeout": 124}.get(result["status"], 1)


if __name__ == "__main__":
    sys.exit(main())
