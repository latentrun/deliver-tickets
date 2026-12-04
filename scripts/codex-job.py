#!/usr/bin/env python3
"""Publish a local Codex result for a coordinator waiting in another host."""

import argparse
import json
from pathlib import Path
import subprocess
import sys
import time


def publish(job, worktree, prompt, options):
    stdout = job / "events.jsonl"
    summary = job / "summary.txt"
    resume = options[:1] == ["resume"]
    mode, flags = (options[:1], options[1:]) if resume else ([], options)
    command = ["codex", "exec", *mode, "--json", "-o", str(summary), *flags, "-"]

    job.mkdir(mode=0o700, parents=True, exist_ok=True)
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


def wait(job, timeout):
    deadline = time.monotonic() + timeout
    result = job / "result.json"
    while True:
        if result.is_file():
            return json.loads(result.read_text(encoding="utf-8"))
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"status": "timeout"}
        time.sleep(min(1, remaining))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    run = actions.add_parser("run", help="Run Codex from a trusted host terminal")
    run.add_argument("job", type=Path, help="Fresh private job directory, created if missing")
    run.add_argument("worktree", type=Path)
    run.add_argument("prompt", type=Path, help="Local prompt file")
    run.add_argument("codex_options", nargs=argparse.REMAINDER)
    watch = actions.add_parser("wait", help="Wait for the host to publish the result")
    watch.add_argument("job", type=Path)
    watch.add_argument("--timeout", type=int, required=True, help="Maximum wait in seconds")
    args = parser.parse_args()
    try:
        if args.action == "run":
            flags = args.codex_options
            result = publish(args.job.resolve(), args.worktree, args.prompt, flags)
        else:
            result = wait(args.job, args.timeout)
    except (OSError, ValueError) as error:
        print(f"Codex job error: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return {"completed": 0, "timeout": 124}.get(result["status"], 1)


if __name__ == "__main__":
    sys.exit(main())
