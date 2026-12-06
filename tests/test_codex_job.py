import importlib.util
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "codex-job.py"
SPEC = importlib.util.spec_from_file_location("codex_job", SCRIPT)
JOB = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(JOB)


def write_fake_codex(bin_dir, *, delay=0.4, session_id="sim-session", marker_file=None):
    fake = bin_dir / "codex"
    marker_code = ""
    if marker_file is not None:
        marker_code = (
            f"with open({str(marker_file)!r}, 'a', encoding='utf-8') as _mf:\n"
            f"    _mf.write(f'{{os.getpid()}}\\n')\n"
        )
    fake.write_text(
        f"""#!{sys.executable}
import json, os, sys, time
from pathlib import Path
{marker_code}args = sys.argv[1:]
summary_path = Path(args[args.index("-o") + 1])
_ = sys.stdin.read()
print(json.dumps({{"type": "thread.started", "thread_id": {session_id!r}}}), flush=True)
time.sleep({delay!r})
summary_path.write_text("simulated worker summary\\n", encoding="utf-8")
print(json.dumps({{"type": "turn.completed"}}), flush=True)
""",
        encoding="utf-8",
    )
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return fake


def wait_until(predicate, *, timeout=5.0, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


class FakeWorkerProc:
    def __init__(self, exit_code, pid=99111):
        self.pid = pid
        self._exit_code = exit_code

    def wait(self):
        return self._exit_code


class CodexJobTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.job = Path(directory.name)
        self.prompt = self.job / "prompt.txt"
        self.prompt.write_text("Synthetic prompt", encoding="utf-8")

    def publish(self, exit_code, terminal=None, options=None, *, noise=False, job=None):
        thread = {"type": "thread.started", "thread_id": "fixture-session"}
        job = self.job if job is None else job

        def fake_popen(command, *, cwd, stdin, stdout, stderr):
            self.command = command
            self.assertEqual(cwd, self.job)
            self.assertEqual(stdin.read(), b"Synthetic prompt")
            if noise:
                stdout.write(b"Wrapper warning before startup\n")
            stdout.write((json.dumps(thread) + "\n").encode())
            if noise:
                stdout.write(b"\nnull\n")
            if terminal:
                stdout.write((json.dumps({"type": terminal}) + "\n").encode())
            if noise:
                stdout.write(b"Wrapper warning after exit\n")
            stdout.flush()
            return FakeWorkerProc(exit_code)

        with (
            patch.object(JOB, "process_start_token", return_value="Sun Dec  6 19:50:00 2026"),
            patch.object(JOB.subprocess, "Popen", side_effect=fake_popen),
        ):
            result = JOB.publish(job, self.job, self.prompt, options or [])
        self.assertEqual(JOB.wait(job, 0), result)
        return result

    def test_publishes_completed_result(self):
        result = self.publish(0, "turn.completed", ["-m", "fixture"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["session_id"], "fixture-session")
        self.assertEqual(self.command[:3], ["codex", "exec", "--json"])
        self.assertEqual(self.command[-3:], ["-m", "fixture", "-"])
        self.assertFalse((self.job / "result.tmp").exists())
        publisher = json.loads((self.job / "publisher.json").read_text(encoding="utf-8"))
        self.assertEqual(publisher["pid"], os.getpid())
        self.assertEqual(publisher["worker_pid"], 99111)
        self.assertEqual(Path(publisher["result_path"]).resolve(), (self.job / "result.json").resolve())

    def test_retains_session_on_process_failure(self):
        result = self.publish(1, "turn.failed")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["process_exit_code"], 1)
        self.assertEqual(result["session_id"], "fixture-session")

    def test_missing_terminal_event_blocks_completion(self):
        result = self.publish(0, noise=True)
        self.assertEqual(result["status"], "failed")
        self.assertIsNone(result["terminal_event"])
        self.assertEqual(result["session_id"], "fixture-session")

    def test_completed_result_survives_non_event_lines(self):
        result = self.publish(0, "turn.completed", noise=True)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["session_id"], "fixture-session")

    def test_creates_private_job_directory_when_missing(self):
        job = self.job / "job"
        result = self.publish(0, "turn.completed", job=job)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(job.stat().st_mode & 0o077, 0)

    def test_resume_places_options_after_subcommand(self):
        self.publish(0, "turn.completed", ["resume", "fixture-session"])
        self.assertEqual(self.command[:4], ["codex", "exec", "resume", "--json"])
        self.assertEqual(self.command[-2:], ["fixture-session", "-"])

    def test_wait_times_out_without_published_result(self):
        self.assertEqual(JOB.wait(self.job, 0), {"status": "timeout"})

    def test_wait_returns_job_exited_with_worker_state_when_publisher_dies(self):
        job = self.job / "dead-job"
        job.mkdir(mode=0o700)
        JOB.write_publisher_record(job, pid=424242, worker_pid=525252)
        result = JOB.wait(
            job,
            60,
            is_pid_alive_fn=lambda pid: pid == 525252,
        )
        self.assertEqual(
            result,
            {"status": "job_exited", "pid": 424242, "worker_pid": 525252, "worker_state": "running"},
        )

    def test_wait_returns_result_on_publish_then_exit_race(self):
        job = self.job / "race-job"
        job.mkdir(mode=0o700)
        JOB.write_publisher_record(job, pid=515151)
        expected = {
            "status": "completed",
            "process_exit_code": 0,
            "session_id": "s1",
            "terminal_event": "turn.completed",
        }

        def publish_and_die(_pid):
            (job / "result.json").write_text(json.dumps(expected) + "\n", encoding="utf-8")
            return False

        self.assertEqual(JOB.wait(job, 60, is_pid_alive_fn=publish_and_die), expected)

    def test_wait_rejects_late_result_when_probe_crosses_deadline(self):
        job = self.job / "late-job"
        job.mkdir(mode=0o700)
        JOB.write_publisher_record(job, pid=515151)
        now = [100.0]
        seen_timeouts = []

        def slow_probe(_pid, expected_lstart=None, timeout=None):
            seen_timeouts.append(timeout)
            now[0] += 2.0
            (job / "result.json").write_text(json.dumps({"status": "completed"}) + "\n", encoding="utf-8")
            return False

        result = JOB.wait(
            job,
            1.0,
            is_pid_alive_fn=slow_probe,
            now_fn=lambda: now[0],
            sleep_fn=lambda s: now.__setitem__(0, now[0] + s),
        )
        self.assertEqual(result, {"status": "timeout"})
        self.assertEqual(seen_timeouts, [1.0])

    def test_wait_ignores_publisher_json_missing_result_path_or_overflow_pid(self):
        job = self.job / "bad-pub"
        job.mkdir(mode=0o700)
        for payload in (
            {"pid": 12345},
            {"pid": 12345, "result_path": ""},
            {"pid": 4294967296, "result_path": str(job / "result.json")},
        ):
            with self.subTest(payload=payload):
                (job / "publisher.json").write_text(json.dumps(payload) + "\n", encoding="utf-8")
                self.assertIsNone(JOB.read_publisher_record(job / "result.json"))

    def test_start_rejects_missing_paths_and_reused_job_dir(self):
        with self.assertRaises(ValueError):
            JOB.start(self.job / "j1", self.job / "missing-wt", self.prompt, [])
        with self.assertRaises(ValueError):
            JOB.start(self.job / "j2", self.job, self.job / "missing-prompt.txt", [])
        used = self.job / "used"
        used.mkdir(mode=0o700)
        JOB.write_publisher_record(used, pid=12345)
        with self.assertRaises(FileExistsError):
            JOB.start(used, self.job, self.prompt, [])

    def test_simulation_start_survives_parent_process_group_sigkill(self):
        bin_dir = self.job / "bin"
        bin_dir.mkdir()
        write_fake_codex(bin_dir, delay=0.6, session_id="sim-start-sid")
        job_dir = self.job / "detached-start"
        env = dict(os.environ)
        env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"

        parent = subprocess.Popen(
            [
                "/bin/sh",
                "-c",
                f'"{sys.executable}" -B "{SCRIPT}" start "{job_dir}" "{self.job}" "{self.prompt}" -m fixture > "{self.job}/start.out" && sleep 30',
            ],
            env=env,
            start_new_session=True,
        )
        self.addCleanup(lambda: parent.poll() is None and parent.kill())
        self.assertTrue(
            wait_until(lambda: (job_dir / "publisher.json").is_file() and (self.job / "start.out").stat().st_size > 0),
            "start did not publish metadata in time",
        )
        started = json.loads((self.job / "start.out").read_text(encoding="utf-8"))
        self.assertEqual(started["status"], "started")
        self.assertNotEqual(started["pid"], parent.pid)
        self.assertEqual(job_dir.stat().st_mode & 0o077, 0)

        os.killpg(parent.pid, signal.SIGKILL)
        parent.wait(timeout=5)

        waited = JOB.wait(job_dir, 10)
        self.assertEqual(waited["status"], "completed")
        self.assertEqual(waited["session_id"], "sim-start-sid")
        self.assertEqual((job_dir / "summary.txt").read_text(encoding="utf-8").strip(), "simulated worker summary")

    def test_simulation_concurrent_starts_and_duplicate_run_preserve_single_worker(self):
        bin_dir = self.job / "bin-concurrent"
        bin_dir.mkdir()
        marker = self.job / "worker-starts.log"
        write_fake_codex(bin_dir, delay=0.8, session_id="sim-once-sid", marker_file=marker)
        job_dir = self.job / "shared-empty-job"
        job_dir.mkdir(mode=0o700)
        env = dict(os.environ)
        env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"

        outcomes = []
        barrier = threading.Barrier(4)

        def invoke_start():
            barrier.wait()
            proc = subprocess.run(
                [sys.executable, "-B", str(SCRIPT), "start", str(job_dir), str(self.job), str(self.prompt), "-m", "fixture"],
                env=env,
                capture_output=True,
                text=True,
            )
            outcomes.append(proc)

        threads = [threading.Thread(target=invoke_start) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        winners = [p for p in outcomes if p.returncode == 0]
        losers = [p for p in outcomes if p.returncode != 0]
        self.assertEqual(len(winners), 1, f"Expected exactly 1 winner, got {len(winners)}")
        self.assertEqual(len(losers), 3)
        winner_pid = json.loads(winners[0].stdout)["pid"]

        # While the winner is still running, a duplicate `run` on the same job directory
        # must fail WITHOUT overwriting publisher.json.
        dup_run = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "run", str(job_dir), str(self.job), str(self.prompt), "-m", "fixture"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(dup_run.returncode, 0)
        pub = json.loads((job_dir / "publisher.json").read_text(encoding="utf-8"))
        self.assertEqual(pub["pid"], winner_pid)

        waited = JOB.wait(job_dir, 10)
        self.assertEqual(waited["status"], "completed")
        self.assertEqual(waited["session_id"], "sim-once-sid")
        self.assertEqual(len(marker.read_text(encoding="utf-8").splitlines()), 1)

    def test_simulation_start_failure_before_confirmation_prevents_worker_and_allows_retry(self):
        bin_dir = self.job / "bin-fail-confirm"
        bin_dir.mkdir()
        marker = self.job / "should-not-start.log"
        write_fake_codex(bin_dir, delay=0.2, session_id="sim-retry-sid", marker_file=marker)
        job_dir = self.job / "confirm-fail-job"
        orig_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{bin_dir}:{orig_path}"
        self.addCleanup(os.environ.__setitem__, "PATH", orig_path)

        with patch.object(JOB, "write_publisher_record", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                JOB.start(job_dir, self.job, self.prompt, ["-m", "fixture"])

        # Give any hypothetical escaped child time to execute; confirm Codex never started
        # and the claim was released cleanly for safe retry.
        time.sleep(0.3)
        self.assertFalse(marker.exists())
        self.assertFalse((job_dir / ".claim").exists())
        self.assertFalse((job_dir / "publisher.json").exists())

        retry_out = subprocess.check_output(
            [sys.executable, "-B", str(SCRIPT), "start", str(job_dir), str(self.job), str(self.prompt), "-m", "fixture"],
            text=True,
        )
        started = json.loads(retry_out)
        self.assertEqual(started["status"], "started")
        waited = JOB.wait(job_dir, 10)
        self.assertEqual(waited["status"], "completed")
        self.assertEqual(waited["session_id"], "sim-retry-sid")
        self.assertEqual(len(marker.read_text(encoding="utf-8").splitlines()), 1)

    def test_simulation_foreground_run_propagates_process_group_cancellation(self):
        bin_dir = self.job / "bin-fg"
        bin_dir.mkdir()
        write_fake_codex(bin_dir, delay=30.0, session_id="sim-fg-sid")
        job_dir = self.job / "fg-cancel"
        env = dict(os.environ)
        env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"

        shell_proc = subprocess.Popen(
            [
                "/bin/sh",
                "-c",
                f'"{sys.executable}" -B "{SCRIPT}" run "{job_dir}" "{self.job}" "{self.prompt}" -m fixture',
            ],
            env=env,
            start_new_session=True,
        )

        def cleanup_pg():
            try:
                os.killpg(shell_proc.pid, signal.SIGKILL)
            except OSError:
                pass
            if shell_proc.poll() is None:
                shell_proc.wait(timeout=5)

        self.addCleanup(cleanup_pg)

        def has_worker():
            rec = JOB.read_publisher_record(job_dir / "result.json")
            return rec is not None and rec.get("worker_pid") is not None

        self.assertTrue(wait_until(has_worker, timeout=5.0), "foreground run did not record worker_pid")
        rec = JOB.read_publisher_record(job_dir / "result.json")
        self.assertEqual(rec["pgid"], shell_proc.pid)

        os.killpg(shell_proc.pid, signal.SIGTERM)
        shell_proc.wait(timeout=5)
        self.assertTrue(
            wait_until(lambda: not JOB.is_pid_alive(rec["pid"]) and not JOB.is_pid_alive(rec["worker_pid"]), timeout=5.0),
            "foreground cancellation did not stop both publisher and worker",
        )

    def test_simulation_killed_publisher_detects_still_running_worker(self):
        bin_dir = self.job / "bin-kill-pub"
        bin_dir.mkdir()
        write_fake_codex(bin_dir, delay=30.0, session_id="sim-orphan-worker")
        job_dir = self.job / "kill-pub-only"
        orig_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{bin_dir}:{orig_path}"
        self.addCleanup(os.environ.__setitem__, "PATH", orig_path)

        started_out = subprocess.check_output(
            [sys.executable, "-B", str(SCRIPT), "start", str(job_dir), str(self.job), str(self.prompt), "-m", "fixture"],
            text=True,
        )
        started = json.loads(started_out)
        pub_pid = started["pid"]

        def has_worker():
            rec = JOB.read_publisher_record(job_dir / "result.json")
            return rec is not None and rec.get("worker_pid") is not None

        self.assertTrue(wait_until(has_worker, timeout=5.0), "worker_pid not recorded in time")
        rec = JOB.read_publisher_record(job_dir / "result.json")
        worker_pid = rec["worker_pid"]

        def cleanup_worker():
            for pid in (worker_pid, pub_pid):
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass

        self.addCleanup(cleanup_worker)

        # SIGKILL ONLY the publisher process (not the process group), leaving the worker alive.
        os.kill(pub_pid, signal.SIGKILL)
        self.assertTrue(wait_until(lambda: not JOB.is_pid_alive(pub_pid), timeout=5.0))

        waited = JOB.wait(job_dir, 10)
        self.assertEqual(waited["status"], "job_exited")
        self.assertEqual(waited["pid"], pub_pid)
        self.assertEqual(waited["worker_pid"], worker_pid)
        self.assertEqual(waited["worker_state"], "running")

    def test_simulation_zombie_process_detected_as_dead(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        self.addCleanup(lambda: child.wait(timeout=5))
        self.assertTrue(
            wait_until(lambda: not JOB.is_pid_alive(child.pid), timeout=5.0),
            "unreaped exited child was not detected as dead/zombie",
        )

    def test_simulation_pid_start_token_mismatch_detects_recycled_pid(self):
        self.assertTrue(JOB.is_pid_alive(os.getpid()))
        self.assertFalse(
            JOB.is_pid_alive(os.getpid(), expected_lstart="Mon Jan  1 00:00:00 1990")
        )

    def test_simulation_worker_identity_write_failure_terminates_and_reaps_worker(self):
        bin_dir = self.job / "bin-worker-meta-fail"
        bin_dir.mkdir()
        pid_file = self.job / "spawned-worker.pid"
        fake = bin_dir / "codex"
        fake.write_text(
            f"""#!{sys.executable}
import os, time
from pathlib import Path
Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding="utf-8")
time.sleep(60)
""",
            encoding="utf-8",
        )
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        job_dir = self.job / "worker-meta-fail"
        orig_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{bin_dir}:{orig_path}"
        self.addCleanup(os.environ.__setitem__, "PATH", orig_path)

        orig_write = JOB.write_publisher_record
        call_count = [0]

        def fail_on_worker_record(*args, **kwargs):
            call_count[0] += 1
            if kwargs.get("worker_pid") is not None:
                raise OSError("simulated disk error writing worker_pid")
            return orig_write(*args, **kwargs)

        with patch.object(JOB, "write_publisher_record", side_effect=fail_on_worker_record):
            with self.assertRaises(OSError):
                JOB.publish(job_dir, self.job, self.prompt, ["-m", "fixture"])

        self.assertGreaterEqual(call_count[0], 2)
        if pid_file.is_file():
            worker_pid = int(pid_file.read_text(encoding="utf-8").strip())
            self.assertTrue(
                wait_until(lambda: not JOB.is_pid_alive(worker_pid), timeout=5.0),
                f"worker {worker_pid} leaked after worker metadata write failure",
            )

    def test_simulation_pipe_failure_and_killed_unconfirmed_start_allow_retry(self):
        bin_dir = self.job / "bin-pipe-retry"
        bin_dir.mkdir()
        marker = self.job / "pipe-retry-worker.log"
        write_fake_codex(bin_dir, delay=0.2, session_id="sim-pipe-retry-sid", marker_file=marker)
        job_dir = self.job / "pipe-fail-job"
        orig_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{bin_dir}:{orig_path}"
        self.addCleanup(os.environ.__setitem__, "PATH", orig_path)

        # Case 1: os.pipe() failure cleans up .claim immediately.
        with patch.object(JOB.os, "pipe", side_effect=OSError("EMFILE")):
            with self.assertRaises(OSError):
                JOB.start(job_dir, self.job, self.prompt, ["-m", "fixture"])
        self.assertFalse((job_dir / ".claim").exists())

        # Case 2: Simulate starter killed before confirmation (abandoned state="starting" claim
        # with dead starter_pid and dead publisher, no events.jsonl/result.json).
        dead_child = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_child.wait(timeout=5)
        job_dir.mkdir(mode=0o700, exist_ok=True)
        (job_dir / ".claim").write_text(
            json.dumps({"state": "starting", "starter_pid": dead_child.pid, "claimed_at": time.time()}) + "\n",
            encoding="utf-8",
        )
        JOB.write_publisher_record(job_dir, pid=dead_child.pid)

        out = subprocess.check_output(
            [sys.executable, "-B", str(SCRIPT), "start", str(job_dir), str(self.job), str(self.prompt), "-m", "fixture"],
            text=True,
        )
        started = json.loads(out)
        self.assertEqual(started["status"], "started")
        waited = JOB.wait(job_dir, 10)
        self.assertEqual(waited["status"], "completed")
        self.assertEqual(waited["session_id"], "sim-pipe-retry-sid")
        self.assertEqual(len(marker.read_text(encoding="utf-8").splitlines()), 1)

    def test_simulation_start_fails_when_child_cannot_open_log_files(self):
        bin_dir = self.job / "bin-init-fail"
        bin_dir.mkdir()
        marker = self.job / "init-fail-worker.log"
        write_fake_codex(bin_dir, delay=0.2, session_id="should-not-run", marker_file=marker)
        job_dir = self.job / "init-fail-job"
        job_dir.mkdir(mode=0o700)
        # Pre-create stderr.log as a directory so child opening stderr.log ("xb") fails!
        (job_dir / "stderr.log").mkdir()
        env = dict(os.environ)
        env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"

        proc = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "start", str(job_dir), str(self.job), str(self.prompt), "-m", "fixture"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(marker.exists())
        self.assertFalse((job_dir / ".claim").exists())
        self.assertFalse((job_dir / "publisher.json").exists())

    def test_simulation_foreground_sigint_cleans_up_worker_ignoring_sigint(self):
        bin_dir = self.job / "bin-sigint"
        bin_dir.mkdir()
        fake = bin_dir / "codex"
        fake.write_text(
            f"""#!{sys.executable}
import json, signal, sys, time
signal.signal(signal.SIGINT, signal.SIG_IGN)
print(json.dumps({{"type": "thread.started", "thread_id": "sigint-ign"}}), flush=True)
time.sleep(60)
""",
            encoding="utf-8",
        )
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        job_dir = self.job / "fg-sigint"
        env = dict(os.environ)
        env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"

        pub = subprocess.Popen(
            [sys.executable, "-B", str(SCRIPT), "run", str(job_dir), str(self.job), str(self.prompt), "-m", "fixture"],
            env=env,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(lambda: pub.poll() is None and pub.kill())

        def has_worker():
            rec = JOB.read_publisher_record(job_dir / "result.json")
            return rec is not None and rec.get("worker_pid") is not None

        self.assertTrue(wait_until(has_worker, timeout=5.0))
        rec = JOB.read_publisher_record(job_dir / "result.json")
        worker_pid = rec["worker_pid"]
        self.addCleanup(lambda: JOB.is_pid_alive(worker_pid) and os.kill(worker_pid, signal.SIGKILL))

        # Send SIGINT to publisher; worker ignores SIGINT, so publisher must SIGKILL + reap it.
        pub.send_signal(signal.SIGINT)
        pub.wait(timeout=5)
        self.assertTrue(
            wait_until(lambda: not JOB.is_pid_alive(worker_pid), timeout=5.0),
            f"worker {worker_pid} ignoring SIGINT survived foreground Ctrl-C",
        )

    def test_simulation_process_identity_is_invariant_across_timezone_changes(self):
        orig_tz = os.environ.get("TZ")
        self.addCleanup(
            lambda: os.environ.__setitem__("TZ", orig_tz) if orig_tz is not None else os.environ.pop("TZ", None)
        )
        os.environ["TZ"] = "UTC"
        token_utc = JOB.process_start_token(os.getpid())
        self.assertIsNotNone(token_utc)
        os.environ["TZ"] = "Asia/Shanghai"
        self.assertTrue(JOB.is_pid_alive(os.getpid(), expected_lstart=token_utc))

    def test_corrupt_utf8_and_nul_result_path_in_publisher_json_return_none(self):
        job = self.job / "corrupt-pub"
        job.mkdir(mode=0o700)
        (job / "publisher.json").write_bytes(b"\xff\xfe\xfd")
        self.assertIsNone(JOB.read_publisher_record(job / "result.json"))

        (job / "publisher.json").write_text(
            json.dumps({"pid": 12345, "result_path": f"{job}/result.json\x00evil"}) + "\n",
            encoding="utf-8",
        )
        self.assertIsNone(JOB.read_publisher_record(job / "result.json"))


if __name__ == "__main__":
    unittest.main()
