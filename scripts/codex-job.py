#!/usr/bin/env python3
"""Publish a local Codex result for a coordinator waiting in another host."""

import argparse
from contextlib import contextmanager, nullcontext
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from job_liveness import (  # noqa: E402
    PUBLISHER_FILENAME,
    call_liveness_probe,
    inspect_worker_state,
    is_pid_alive,
    parse_pid,
    process_start_token,
    read_publisher_record,
    write_publisher_record,
)

CLAIM_FILENAME = ".claim"
CLAIM_LOCK_FILENAME = ".claim.lock"
STARTING_CLAIM = {"version": 2, "state": "starting"}
START_TIMEOUT = 15.0
READY, GO, STARTED, START_FAILED = b"R", b"G", b"S", b"F"
JOB_OUTPUTS = ("events.jsonl", "stderr.log", "summary.txt", "result.tmp", "result.json")


def _read_claim_record(job):
    try:
        return json.loads((job / CLAIM_FILENAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_claim_state(job, payload):
    tmp = job / f"{CLAIM_FILENAME}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    tmp.replace(job / CLAIM_FILENAME)


def _remove_files(job, *names):
    for name in names:
        (job / name).unlink(missing_ok=True)


def _is_starting_claim(claim):
    return isinstance(claim, dict) and all(claim.get(key) == value for key, value in STARTING_CLAIM.items())


def _rollback_starting_claim(job):
    claim = _read_claim_record(job)
    if not _is_starting_claim(claim):
        return
    stage_name = claim.get("staging")
    if (
        isinstance(stage_name, str) and stage_name.startswith(".prepare-")
        and Path(stage_name).name == stage_name
    ):
        staging = job / stage_name
        if not staging.is_symlink() and staging.is_dir():
            for name in ("events.jsonl", "stderr.log", PUBLISHER_FILENAME):
                public = job / name
                try:
                    owned = os.path.samestat((staging / name).lstat(), public.lstat())
                except FileNotFoundError:
                    continue
                if owned:
                    public.unlink()
            shutil.rmtree(staging)
    _remove_files(job, CLAIM_FILENAME)


def _legacy_claim_was_abandoned(job, claim):
    if not isinstance(claim, dict) or claim.get("version") is not None or claim.get("state") != "starting":
        return False
    if any(os.path.lexists(job / name) for name in JOB_OUTPUTS):
        return False
    pid, _ = parse_pid(claim.get("starter_pid"), "claim starter_pid")
    # Older claims may contain a start time generated in the launcher's local
    # timezone. A live numeric PID is enough to prevent reclaiming such claims.
    if pid is None or is_pid_alive(pid, timeout=2.0):
        return False
    if not os.path.lexists(job / PUBLISHER_FILENAME):
        return True
    record = read_publisher_record(job / "result.json")
    return (
        record is not None
        and not is_pid_alive(record["pid"], timeout=2.0)
        and (record.get("worker_pid") is None or not is_pid_alive(record["worker_pid"], timeout=2.0))
    )


@contextmanager
def _job_claim(job, *, rollback_on_exit=True):
    job.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Never unlink this inode. The launcher and detached publisher share the
    # same open file description, so the lock survives launcher exit.
    fd = os.open(job / CLAIM_LOCK_FILENAME, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise FileExistsError(f"Job directory already claimed: {job}") from None
        os.chmod(job, 0o700)
        claim = _read_claim_record(job)
        if _is_starting_claim(claim):
            _rollback_starting_claim(job)
        elif _legacy_claim_was_abandoned(job, claim):
            _remove_files(job, PUBLISHER_FILENAME, CLAIM_FILENAME)
        if os.path.lexists(job / CLAIM_FILENAME):
            raise FileExistsError(f"Job directory already claimed: {job}")
        _verify_no_published_output(job)
        _write_claim_state(job, STARTING_CLAIM)
        try:
            yield fd
        finally:
            if rollback_on_exit:
                _rollback_starting_claim(job)
    finally:
        os.close(fd)


def _verify_no_published_output(job):
    if any(os.path.lexists(job / name) for name in (*JOB_OUTPUTS, PUBLISHER_FILENAME)):
        raise FileExistsError(f"Job directory already contains run artifacts: {job}")


@contextmanager
def _launcher_log(job):
    path = job / "launcher.log"
    fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "ab") as log:
        if not stat.S_ISREG(os.fstat(log.fileno()).st_mode):
            raise ValueError(f"Launcher log is not a regular file: {path}")
        yield log


def _expect_startup_message(channel, expected, deadline, description):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(f"Timed out waiting for {description}")
    channel.settimeout(remaining)
    try:
        message = channel.recv(1)
    except TimeoutError:
        raise TimeoutError(f"Timed out waiting for {description}") from None
    allowed = expected if isinstance(expected, tuple) else (expected,)
    if message not in allowed:
        raise OSError(f"Detached job failed during {description}; see launcher.log and stderr.log")
    return message


def _reap_unconfirmed_publisher(proc):
    try:
        proc.wait(timeout=1)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def _terminate_and_reap_worker(worker):
    if worker.returncode is not None:
        return worker.returncode
    # Signal the owned group before reaping the leader, even if it has
    # already exited and left children in its group.
    try:
        try:
            os.killpg(worker.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            # Darwin can reject a group signal when the leader is exiting.
            worker.kill()
    finally:
        worker.wait()
    return worker.returncode


def start(job, worktree, prompt, options, *, startup_timeout=START_TIMEOUT):
    job = Path(job).resolve()
    worktree = Path(worktree).resolve()
    prompt = Path(prompt).resolve()
    if not worktree.is_dir():
        raise ValueError(f"Worktree directory not found: {worktree}")
    if not prompt.is_file():
        raise ValueError(f"Prompt file not found: {prompt}")

    with _job_claim(job, rollback_on_exit=False) as lock_fd:
        proc = None
        go_attempted = False
        try:
            parent, child = socket.socketpair()
            with parent, child:
                deadline = time.monotonic() + startup_timeout
                command = [
                    sys.executable, "-B", str(Path(__file__).resolve()), "run",
                    "--startup-fd", str(child.fileno()), "--claim-fd", str(lock_fd),
                    str(job), str(worktree), str(prompt), *options,
                ]
                with _launcher_log(job) as log_handle:
                    proc = subprocess.Popen(
                        command, cwd=worktree, stdin=subprocess.DEVNULL, stdout=log_handle,
                        stderr=subprocess.STDOUT, start_new_session=True,
                        pass_fds=(child.fileno(), lock_fd),
                    )
                child.close()
                _expect_startup_message(parent, READY, deadline, "publisher readiness")
                # Once GO may have been delivered, only the publisher can
                # distinguish a failed setup from a task that has committed.
                go_attempted = True
                parent.sendall(GO)
                launch = _expect_startup_message(parent, (STARTED, START_FAILED), deadline, "worker launch")
        except BaseException:
            if not go_attempted:
                if proc is not None:
                    _reap_unconfirmed_publisher(proc)
                _rollback_starting_claim(job)
            raise
        finally:
            if go_attempted:
                # The CLI can exit immediately. An in-process caller should
                # still reap its detached publisher when that process exits.
                threading.Thread(target=proc.wait, daemon=True).start()

        record = read_publisher_record(job / "result.json") or {}
        response = {
            "status": "started" if launch == STARTED else "failed",
            "pid": proc.pid,
            "job": str(job),
            "result_path": str(job / "result.json"),
            "publisher_path": str(job / PUBLISHER_FILENAME),
        }
        if record.get("worker_pid") is not None:
            response["worker_pid"] = record["worker_pid"]
        return response


def publish(job, worktree, prompt, options, *, startup=None):
    job = Path(job).resolve()
    ownership = _job_claim(job) if startup is None else nullcontext()
    with ownership:
        try:
            return _publish_claimed(job, worktree, prompt, options, startup)
        finally:
            if startup is not None:
                _rollback_starting_claim(job)


def _publish_claimed(job, worktree, prompt, options, startup):
    stdout = job / "events.jsonl"
    summary = job / "summary.txt"
    resume = options[:1] == ["resume"]
    mode, flags = (options[:1], options[1:]) if resume else ([], options)
    command = ["codex", "exec", *mode, "--json", "-o", str(summary), *flags, "-"]

    preparation = tempfile.TemporaryDirectory(prefix=".prepare-", dir=job)
    with preparation as directory:
        prepared = Path(directory)
        _write_claim_state(job, {**STARTING_CLAIM, "staging": prepared.name})
        try:
            with (
                prompt.open("rb") as request,
                (prepared / stdout.name).open("xb") as events,
                (prepared / "stderr.log").open("xb") as diagnostics,
            ):
                _verify_no_published_output(job)
                if startup is not None:
                    startup.settimeout(START_TIMEOUT)
                    startup.sendall(READY)
                    _expect_startup_message(startup, GO, time.monotonic() + START_TIMEOUT, "authorization")
                    _verify_no_published_output(job)

                publisher = {
                    "pid": os.getpid(),
                    "pgid": os.getpgrp(),
                    "pid_lstart": process_start_token(os.getpid()),
                    "started_at": time.time(),
                }
                # Keep the staging links until commit. Rollback can then
                # distinguish these files from another producer's files.
                os.link(prepared / stdout.name, stdout)
                os.link(prepared / "stderr.log", job / "stderr.log")
                status, worker_started = _run_worker(
                    job, command, publisher, startup, prepared,
                    cwd=worktree, stdin=request, stdout=events, stderr=diagnostics,
                )
        finally:
            _rollback_starting_claim(job)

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
    if startup is not None and not worker_started:
        _send_startup_status(startup, START_FAILED)
    return result


def _commit_worker_launch(job, staging, publisher, **worker):
    record = write_publisher_record(job, **publisher, **worker, destination=staging / PUBLISHER_FILENAME)
    os.link(record, job / PUBLISHER_FILENAME)
    _write_claim_state(job, {"version": 2, "state": "running", "pid": publisher["pid"]})
    shutil.rmtree(staging)


def _run_worker(job, command, publisher, startup, staging, *, cwd, stdin, stdout, stderr):
    # The supervisor waits for GO. A crash before commit closes the channel
    # without invoking Codex, so the staged claim can safely be recovered.
    parent, child = socket.socketpair()
    with parent, child:
        try:
            worker = subprocess.Popen(
                [sys.executable, "-B", str(Path(__file__).resolve()), "--exec-worker",
                 str(child.fileno()), *command],
                cwd=cwd, stdin=stdin, stdout=stdout, stderr=stderr,
                start_new_session=True, pass_fds=(child.fileno(),),
            )
        except OSError as error:
            stderr.write(f"{error}\n".encode())
            _commit_worker_launch(job, staging, publisher)
            return 1, False
        try:
            child.close()
            try:
                _expect_startup_message(parent, READY, time.monotonic() + START_TIMEOUT, "worker readiness")
            except OSError as error:
                stderr.write(f"{error}\n".encode())
                status = _terminate_and_reap_worker(worker)
                _commit_worker_launch(job, staging, publisher)
                return status, False

            _commit_worker_launch(
                job, staging, publisher, worker_pid=worker.pid, worker_pgid=worker.pid,
                worker_lstart=process_start_token(worker.pid),
            )
            parent.settimeout(START_TIMEOUT)
            try:
                parent.sendall(GO)
            except BrokenPipeError as error:
                stderr.write(f"{error}\n".encode())
                return _terminate_and_reap_worker(worker), False
            with parent.makefile("rb") as reply:
                raw_pid = reply.readline(32).strip()
            if raw_pid == b"failed":
                return worker.wait(), False
            codex_pid, _ = parse_pid(int(raw_pid) if raw_pid.isdigit() else None, "Codex pid")
            if codex_pid is None:
                stderr.write(b"Worker supervisor closed before confirming launch.\n")
                return _terminate_and_reap_worker(worker), False
            write_publisher_record(
                job, **publisher, worker_pid=codex_pid, worker_pgid=worker.pid,
                worker_lstart=process_start_token(codex_pid),
            )
            if startup is not None:
                _send_startup_status(startup, STARTED)
            return worker.wait(), True
        except BaseException:
            _terminate_and_reap_worker(worker)
            raise


def _send_startup_status(startup, status):
    try:
        startup.sendall(status)
    except OSError:
        # Losing the launcher after GO does not cancel a committed task.
        pass


def _exec_worker(fd, command):
    with socket.socket(fileno=fd) as gate:
        gate.sendall(READY)
        if gate.recv(1) != GO:
            return 1
        try:
            worker = subprocess.Popen(command)
        except OSError as error:
            print(f"{command[0]}: {error}", file=sys.stderr)
            _send_startup_status(gate, b"failed\n")
            return 1
        # Acknowledge only after the native spawn has returned. A supervisor
        # killed before this point closes the socket without a success reply.
        _send_startup_status(gate, f"{worker.pid}\n".encode("ascii"))

    status = worker.wait()
    if status < 0:
        # Keep the native subprocess return code visible to the publisher.
        signum = -status
        if signum != signal.SIGKILL:
            signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)
    return status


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
    if timeout <= 0:
        if result.is_file():
            return json.loads(result.read_text(encoding="utf-8"))
        return {"status": "timeout"}

    def read_result():
        payload = json.loads(result.read_text(encoding="utf-8"))
        return {"status": "timeout"} if now_fn() >= deadline else payload

    while True:
        current = now_fn()
        if current >= deadline:
            return {"status": "timeout"}
        if result.is_file():
            if now_fn() >= deadline:
                return {"status": "timeout"}
            return read_result()
        record = read_publisher_record(result)
        remaining = deadline - now_fn()
        if remaining <= 0:
            return {"status": "timeout"}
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
                    if now_fn() >= deadline:
                        return {"status": "timeout"}
                    return read_result()
                latest = read_publisher_record(result)
                if latest is not None and (
                    latest["pid"] != record["pid"]
                    or (latest.get("pid_lstart") and record.get("pid_lstart")
                        and latest["pid_lstart"] != record["pid_lstart"])
                ):
                    sleep_fn(min(1, max(0, deadline - now_fn())))
                    continue
                worker_remaining = deadline - now_fn()
                if worker_remaining <= 0:
                    return {"status": "timeout"}
                worker_pid, worker_state = inspect_worker_state(
                    latest if latest is not None else record,
                    is_pid_alive_fn=is_pid_alive_fn,
                    timeout=worker_remaining,
                )
                if now_fn() >= deadline:
                    return {"status": "timeout"}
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


def _exit_on_signal(signum, _frame):
    raise SystemExit(128 + signum)


def main():
    if len(sys.argv) >= 4 and sys.argv[1] == "--exec-worker":
        return _exec_worker(int(sys.argv[2]), sys.argv[3:])

    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    start_parser = actions.add_parser(
        "start", help="Start a detached Codex job in a new session and publish its PID"
    )
    run_parser = actions.add_parser("run", help="Run Codex from a trusted host terminal")
    run_parser.add_argument("--startup-fd", type=int, help=argparse.SUPPRESS)
    run_parser.add_argument("--claim-fd", type=int, help=argparse.SUPPRESS)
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
            # Bypass Popen.wait's KeyboardInterrupt grace wait, which can
            # reap the group leader before the interruption handler signals
            # remaining processes in that group.
            signal.signal(signal.SIGINT, _exit_on_signal)
            signal.signal(signal.SIGTERM, _exit_on_signal)
            if args.startup_fd is None and args.claim_fd is None:
                result = publish(args.job, args.worktree, args.prompt, args.codex_options)
            elif args.startup_fd is not None and args.claim_fd is not None:
                with (
                    os.fdopen(args.claim_fd, "rb"),
                    socket.socket(fileno=args.startup_fd) as startup,
                ):
                    result = publish(
                        args.job, args.worktree, args.prompt, args.codex_options, startup=startup
                    )
            else:
                raise ValueError("Both internal startup descriptors are required")
        else:
            result = wait(args.job, args.timeout)
    except (OSError, ValueError) as error:
        print(f"Codex job error: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return {"started": 0, "completed": 0, "timeout": 124}.get(result["status"], 1)


if __name__ == "__main__":
    sys.exit(main())
