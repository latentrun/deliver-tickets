#!/usr/bin/env python3
"""Shared publisher metadata validation and POSIX process liveness helpers."""

import inspect
import json
import os
from pathlib import Path
import subprocess
import time

PUBLISHER_FILENAME = "publisher.json"
MAX_PID = 2_147_483_647


def parse_pid(value, label):
    if value is None:
        return None, None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0 or value > MAX_PID:
        return None, f"{label} must be an integer between 1 and {MAX_PID}: {value!r}"
    return value, None


def _ps_env():
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    env["TZ"] = "UTC"
    return env


def query_process_identity(pid, *, timeout=None):
    """Return (stat, lstart) for a POSIX PID, or (None, None) if exited."""
    _, err = parse_pid(pid, "pid")
    if err is not None:
        return None, None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None, None
    except PermissionError:
        return "EPERM", None
    except (OverflowError, OSError):
        return None, None

    if timeout is not None and timeout <= 0:
        return "UNKNOWN", None
    try:
        out = subprocess.check_output(
            ["ps", "-o", "stat=", "-o", "lstart=", "-p", str(pid)],
            text=True,
            stderr=subprocess.DEVNULL,
            env=_ps_env(),
            timeout=timeout,
        ).strip()
    except subprocess.CalledProcessError:
        return None, None
    except (subprocess.TimeoutExpired, OSError):
        return "UNKNOWN", None

    if not out:
        return None, None
    parts = out.split(None, 1)
    stat = parts[0]
    lstart = parts[1].strip() if len(parts) > 1 and parts[1].strip() else None
    return stat, lstart


def process_start_token(pid, *, timeout=2.0):
    stat, lstart = query_process_identity(pid, timeout=timeout)
    if stat is None or stat.startswith("Z"):
        return None
    return lstart


def _process_liveness(pid, *, expected_lstart=None, timeout=None):
    stat, lstart = query_process_identity(pid, timeout=timeout)
    if stat is None:
        return False
    if stat in ("UNKNOWN", "EPERM"):
        return None
    if stat.startswith("Z"):
        return False
    if expected_lstart:
        if not lstart:
            return None
        if lstart != expected_lstart:
            return False
    return True


def is_pid_alive(pid, *, expected_lstart=None, timeout=None):
    return _process_liveness(pid, expected_lstart=expected_lstart, timeout=timeout) is not False


def call_liveness_probe(probe_fn, pid, *, expected_lstart=None, timeout=None):
    """Invoke a liveness probe, passing optional kwargs only when accepted."""
    try:
        sig = inspect.signature(probe_fn)
    except (TypeError, ValueError):
        return probe_fn(pid)
    params = sig.parameters
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    kwargs = {}
    if has_var_kw or "expected_lstart" in params:
        kwargs["expected_lstart"] = expected_lstart
    if has_var_kw or "timeout" in params:
        kwargs["timeout"] = timeout
    return probe_fn(pid, **kwargs)


def write_publisher_record(
    job,
    *,
    pid,
    pgid=None,
    pid_lstart=None,
    worker_pid=None,
    worker_pgid=None,
    worker_lstart=None,
    started_at=None,
    destination=None,
):
    job = Path(job).resolve()
    payload = {
        "pid": pid,
        "pgid": pid if pgid is None else pgid,
        "started_at": time.time() if started_at is None else started_at,
        "result_path": str((job / "result.json").resolve()),
    }
    if pid_lstart:
        payload["pid_lstart"] = pid_lstart
    if worker_pid is not None:
        payload["worker_pid"] = worker_pid
    if worker_pgid is not None:
        payload["worker_pgid"] = worker_pgid
    if worker_lstart:
        payload["worker_lstart"] = worker_lstart
    tmp = job / f"publisher.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    path = job / PUBLISHER_FILENAME if destination is None else destination
    tmp.replace(path)
    return path


def read_publisher_record(result_path):
    """Read and strictly validate publisher.json adjacent to result_path."""
    result_resolved = Path(result_path).resolve()
    publisher_path = result_resolved.parent / PUBLISHER_FILENAME
    if not publisher_path.is_file():
        return None
    try:
        data = json.loads(publisher_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    pid, pid_err = parse_pid(data.get("pid"), "publisher.json pid")
    if pid_err is not None or pid is None:
        return None
    recorded = data.get("result_path")
    if not isinstance(recorded, str) or not recorded.strip() or "\x00" in recorded:
        return None
    try:
        if Path(recorded).resolve() != result_resolved:
            return None
    except (OSError, ValueError):
        return None

    record = {
        "pid": pid,
        "result_path": str(result_resolved),
    }
    for key in ("pgid", "worker_pid", "worker_pgid"):
        val, err = parse_pid(data.get(key), f"publisher.json {key}")
        if err is None and val is not None:
            record[key] = val
    for key in ("pid_lstart", "worker_lstart"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            record[key] = val.strip()
    started_at = data.get("started_at")
    if isinstance(started_at, (int, float)) and not isinstance(started_at, bool):
        record["started_at"] = started_at
    return record


def inspect_worker_state(record, *, is_pid_alive_fn=is_pid_alive, timeout=None):
    """Return (worker_pid, 'running' | 'exited' | 'unknown') for a publisher record."""
    if not isinstance(record, dict):
        return None, "unknown"
    worker_pid = record.get("worker_pid")
    if worker_pid is None:
        return None, "unknown"
    alive = call_liveness_probe(
        _process_liveness if is_pid_alive_fn is is_pid_alive else is_pid_alive_fn,
        worker_pid,
        expected_lstart=record.get("worker_lstart"),
        timeout=timeout,
    )
    if alive is None:
        return worker_pid, "unknown"
    return worker_pid, ("running" if alive else "exited")
