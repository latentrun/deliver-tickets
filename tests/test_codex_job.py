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


class CodexJobTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.job = Path(directory.name)
        self.prompt = self.job / "prompt.txt"
        self.prompt.write_text("Synthetic prompt", encoding="utf-8")

    def publish(self, exit_code, terminal=None, options=None, *, noise=False, job=None):
        job = self.job if job is None else job
        executable_dir = self.job / "fixture-bin"
        executable_dir.mkdir()
        args_path = self.job / "worker-args.json"
        fake = executable_dir / "codex"
        lines = [{"type": "thread.started", "thread_id": "fixture-session"}]
        if noise:
            lines = ["Wrapper warning before startup", *lines, None, ""]
        if terminal:
            lines.append({"type": terminal})
        if noise:
            lines.append("Wrapper warning after exit")
        fake.write_text(
            f"""#!{sys.executable}
import json, sys
from pathlib import Path
assert sys.stdin.read() == "Synthetic prompt"
Path({str(args_path)!r}).write_text(json.dumps(["codex", *sys.argv[1:]]))
for value in {lines!r}:
    print(value if isinstance(value, str) else json.dumps(value))
sys.exit({exit_code})
"""
        )
        fake.chmod(0o700)
        with patch.dict(os.environ, {"PATH": f"{executable_dir}:{os.environ['PATH']}"}):
            result = JOB.publish(job, self.job, self.prompt, options or [])
        self.command = json.loads(args_path.read_text())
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
        self.assertGreater(publisher["worker_pid"], 0)
        self.assertGreater(publisher["worker_pgid"], 0)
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

    def test_wait_checks_deadline_after_worker_probe(self):
        job = self.job / "late-worker-probe"
        job.mkdir()
        JOB.write_publisher_record(job, pid=11111, worker_pid=22222)
        now = [0.0]

        def probe(pid, **_kwargs):
            if pid == 11111:
                return False
            now[0] = 2.0
            return True

        self.assertEqual(JOB.wait(job, 1, now_fn=lambda: now[0], is_pid_alive_fn=probe),
                         {"status": "timeout"})

    def test_worker_probe_failure_preserves_unknown_state(self):
        with patch("job_liveness.query_process_identity", return_value=("UNKNOWN", None)):
            self.assertEqual(JOB.inspect_worker_state({"worker_pid": 11111}), (11111, "unknown"))

    def test_wait_rechecks_deadline_after_reading_result(self):
        for late_publication in (False, True):
            with self.subTest(late_publication=late_publication):
                job = (self.job / str(late_publication)).resolve()
                job.mkdir()
                target = job / "result.json"
                JOB.write_publisher_record(job, pid=11111)
                now = [0.0]
                original_read = Path.read_text

                def publish_and_exit(_pid):
                    target.write_text('{"status": "completed"}')
                    return False

                def slow_read(path, *args, **kwargs):
                    if path == target:
                        now[0] = 2.0
                    return original_read(path, *args, **kwargs)

                if not late_publication:
                    target.write_text('{"status": "completed"}')
                with patch.object(Path, "read_text", slow_read):
                    result = JOB.wait(job, 1, now_fn=lambda: now[0], is_pid_alive_fn=publish_and_exit)
                self.assertEqual(result, {"status": "timeout"})

    def test_wait_tracks_replacement_publisher_after_exit_probe(self):
        job = self.job / "replacement-publisher"
        job.mkdir()
        JOB.write_publisher_record(job, pid=11111)
        now = [0.0]

        def probe(pid):
            if pid == 11111:
                JOB.write_publisher_record(job, pid=22222)
                return False
            (job / "result.json").write_text('{"status": "completed"}')
            return True

        def sleep(seconds):
            now[0] += seconds

        self.assertEqual(JOB.wait(job, 5, now_fn=lambda: now[0], sleep_fn=sleep, is_pid_alive_fn=probe),
                         {"status": "completed"})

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
        self.assert_one_worker_under_contention(abandoned=False)

    def test_simulation_concurrent_recovery_of_abandoned_claim_runs_one_worker(self):
        self.assert_one_worker_under_contention(abandoned=True)

    def assert_one_worker_under_contention(self, *, abandoned):
        bin_dir = self.job / "bin-concurrent"
        bin_dir.mkdir()
        marker = self.job / "worker-starts.log"
        write_fake_codex(bin_dir, delay=0.8, session_id="sim-once-sid", marker_file=marker)
        job_dir = self.job / "shared-empty-job"
        job_dir.mkdir(mode=0o700)
        if abandoned:
            dead = subprocess.Popen([sys.executable, "-c", "pass"])
            dead.wait(timeout=5)
            (job_dir / ".claim").write_text(json.dumps({"state": "starting", "starter_pid": dead.pid}))
            JOB.write_publisher_record(job_dir, pid=dead.pid)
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

        with patch.object(JOB, "_expect_startup_message", side_effect=OSError("before authorization")):
            with self.assertRaisesRegex(OSError, "before authorization"):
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

        self.assertEqual(call_count[0], 1)
        self.assertFalse(pid_file.exists(), "Codex executed before its identity was recorded")

    def test_simulation_socket_failure_and_abandoned_claim_allow_retry(self):
        bin_dir = self.job / "bin-pipe-retry"
        bin_dir.mkdir()
        marker = self.job / "pipe-retry-worker.log"
        write_fake_codex(bin_dir, delay=0.2, session_id="sim-pipe-retry-sid", marker_file=marker)
        job_dir = self.job / "pipe-fail-job"
        orig_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{bin_dir}:{orig_path}"
        self.addCleanup(os.environ.__setitem__, "PATH", orig_path)

        # Case 1: startup socket failure cleans up .claim immediately.
        with patch.object(JOB.socket, "socketpair", side_effect=OSError("EMFILE")):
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

    def test_publisher_setup_error_leaves_directory_reusable(self):
        job = self.job / "failed-before-ready"
        original_popen = subprocess.Popen
        original_write = JOB.write_publisher_record

        def remove_prompt_before_spawn(*args, **kwargs):
            self.prompt.unlink()
            return original_popen(*args, **kwargs)

        def write_after_child_rolled_back(*args, **kwargs):
            self.assertTrue(wait_until(lambda: not (job / ".claim").exists()))
            return original_write(*args, **kwargs)

        with (
            patch.object(JOB.subprocess, "Popen", side_effect=remove_prompt_before_spawn),
            patch.object(JOB, "write_publisher_record", side_effect=write_after_child_rolled_back),
        ):
            with self.assertRaisesRegex(OSError, "publisher readiness"):
                JOB.start(job, self.job, self.prompt, [])

        self.assertFalse((job / ".claim").exists())
        self.assertFalse((job / "publisher.json").exists())
        self.assertFalse((job / "events.jsonl").exists())

    def test_simulation_publisher_killed_during_log_commit_allows_same_dir_retry(self):
        job = self.job / "killed-during-log-commit"
        bin_dir = self.job / "bin-log-commit"
        bin_dir.mkdir()
        marker = self.job / "worker-starts"
        write_fake_codex(bin_dir, marker_file=marker)
        original_popen = subprocess.Popen
        interception = """
import importlib.util
import os
from pathlib import Path
import signal
import sys
script = sys.argv[1]
spec = importlib.util.spec_from_file_location('bridge', script)
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)
link = os.link
def die_after_first_link(source, destination, *args, **kwargs):
    link(source, destination, *args, **kwargs)
    if Path(destination).name == 'events.jsonl':
        os.kill(os.getpid(), signal.SIGKILL)
os.link = die_after_first_link
sys.argv = sys.argv[1:]
sys.exit(bridge.main())
"""

        def inject_publisher_death(command, **kwargs):
            return original_popen([sys.executable, "-B", "-c", interception, *command[2:]], **kwargs)

        with patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
            with patch.object(JOB.subprocess, "Popen", side_effect=inject_publisher_death):
                with self.assertRaisesRegex(OSError, "worker launch"):
                    JOB.start(job, self.job, self.prompt, [])
            self.assertFalse(marker.exists())
            deadline = time.monotonic() + 5
            while True:
                try:
                    restarted = JOB.start(job, self.job, self.prompt, [])
                    break
                except FileExistsError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.02)

        self.assertEqual(restarted["status"], "started")
        self.assertEqual(JOB.wait(job, 5)["status"], "completed")
        self.assertEqual(len(marker.read_text().splitlines()), 1)

    def test_second_log_link_collision_rolls_back_only_owned_link(self):
        job = self.job / "log-link-collision"
        original_link = os.link
        stderr = job / "stderr.log"

        def create_external_log(source, destination, *args, **kwargs):
            if destination == stderr.resolve():
                stderr.write_text("external diagnostics")
            return original_link(source, destination, *args, **kwargs)

        with patch.object(JOB.os, "link", side_effect=create_external_log):
            with self.assertRaises(FileExistsError):
                JOB.publish(job, self.job, self.prompt, [])
        self.assertFalse((job / ".claim").exists())
        self.assertFalse((job / "events.jsonl").exists())
        self.assertEqual(stderr.read_text(), "external diagnostics")

    def test_setup_failure_preserves_diagnostics_created_after_claim(self):
        for as_directory in (False, True):
            with self.subTest(as_directory=as_directory):
                job = self.job / f"appeared-during-setup-{as_directory}"
                external = job / "stderr.log"
                original_popen = subprocess.Popen

                def create_external_log(*args, **kwargs):
                    if as_directory:
                        external.mkdir()
                    else:
                        external.write_text("external diagnostics")
                    return original_popen(*args, **kwargs)

                with patch.object(JOB.subprocess, "Popen", side_effect=create_external_log):
                    with self.assertRaisesRegex(OSError, "publisher readiness"):
                        JOB.start(job, self.job, self.prompt, [])
                self.assertFalse((job / ".claim").exists())
                self.assertFalse((job / "events.jsonl").exists())
                if as_directory:
                    self.assertTrue(external.is_dir())
                else:
                    self.assertEqual(external.read_text(), "external diagnostics")

    def test_start_does_not_block_on_launcher_log_fifo(self):
        job = self.job / "launcher-fifo"
        job.mkdir()
        fifo = job / "launcher.log"
        os.mkfifo(fifo)
        proc = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "start", str(job), str(self.job), str(self.prompt)],
            capture_output=True, text=True, timeout=2,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertTrue(stat.S_ISFIFO(fifo.stat().st_mode))
        self.assertFalse((job / ".claim").exists())

    def test_worker_exec_restores_sigpipe(self):
        job = self.job / "sigpipe"
        bin_dir = self.job / "bin-sigpipe"
        bin_dir.mkdir()
        fake = bin_dir / "codex"
        fake.write_text(
            """#!/bin/sh
kill -PIPE $$
printf '%s\\n' '{"type":"turn.completed"}'
"""
        )
        fake.chmod(0o700)
        with patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
            result = JOB.publish(job, self.job, self.prompt, [])
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["process_exit_code"], -signal.SIGPIPE)

    def test_start_preserves_existing_diagnostics_on_rejection(self):
        job = self.job / "existing-diagnostics"
        job.mkdir()
        stderr = job / "stderr.log"
        stderr.write_text("original diagnostics")
        proc = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "start", str(job), str(self.job), str(self.prompt)],
            capture_output=True, text=True, timeout=5,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(stderr.read_text(), "original diagnostics")
        self.assertFalse((job / "publisher.json").exists())

    def test_simulation_start_timeout_before_ready_does_not_authorize_worker(self):
        job = self.job / "paused-before-ready"
        bin_dir = self.job / "bin-paused"
        bin_dir.mkdir()
        marker = self.job / "should-not-launch"
        write_fake_codex(bin_dir, marker_file=marker)
        original_popen = subprocess.Popen

        def spawn_paused(command, **kwargs):
            return original_popen(
                ["/bin/sh", "-c", 'kill -STOP $$; exec "$@"', "paused-publisher", *command],
                **kwargs,
            )

        with (
            patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}),
            patch.object(JOB.subprocess, "Popen", side_effect=spawn_paused),
        ):
            with self.assertRaisesRegex(TimeoutError, "publisher readiness"):
                JOB.start(job, self.job, self.prompt, [], startup_timeout=0.25)

        self.assertFalse(marker.exists())
        self.assertFalse((job / ".claim").exists())
        self.assertFalse((job / "publisher.json").exists())
        self.assertFalse((job / "events.jsonl").exists())

    def test_simulation_lost_launch_reply_preserves_committed_task(self):
        job = self.job / "lost-launch-reply"
        bin_dir = self.job / "bin-lost-reply"
        bin_dir.mkdir()
        marker = self.job / "launched"
        write_fake_codex(bin_dir, marker_file=marker)
        original_expect = JOB._expect_startup_message

        def lose_launch_reply(channel, expected, deadline, description):
            if description == "worker launch":
                raise TimeoutError("simulated lost launch reply")
            original_expect(channel, expected, deadline, description)

        with (
            patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}),
            patch.object(JOB, "_expect_startup_message", side_effect=lose_launch_reply),
        ):
            with self.assertRaisesRegex(TimeoutError, "lost launch reply"):
                JOB.start(job, self.job, self.prompt, [])
            with self.assertRaises(FileExistsError):
                JOB.start(job, self.job, self.prompt, [])

        self.assertEqual(JOB.wait(job, 5)["status"], "completed")
        self.assertEqual(len(marker.read_text().splitlines()), 1)

    def test_start_reports_exec_failure_and_preserves_failed_result(self):
        job = self.job / "codex-missing"
        bin_dir = self.job / "empty-bin"
        bin_dir.mkdir()
        with patch.dict(os.environ, {"PATH": str(bin_dir)}):
            started = JOB.start(job, self.job, self.prompt, [])
        self.assertEqual(started["status"], "failed")
        self.assertEqual(Path(started["result_path"]), (job / "result.json").resolve())
        self.assertEqual(JOB.wait(job, 5)["status"], "failed")
        self.assertIn("codex", (job / "stderr.log").read_text())

    def test_worker_wrapper_exit_before_exec_does_not_report_started(self):
        for sent_ready in (False, True):
            with self.subTest(sent_ready=sent_ready):
                self.assert_worker_wrapper_failure_reported(sent_ready=sent_ready)

    def assert_worker_wrapper_failure_reported(self, *, sent_ready):
        job = self.job / f"wrapper-exit-{sent_ready}"
        original_popen = subprocess.Popen
        interception = f"""
import importlib.util
import subprocess
import sys
script = sys.argv[1]
spec = importlib.util.spec_from_file_location('bridge', script)
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)
launch = subprocess.Popen
expect = bridge._expect_startup_message
stub = None
def exit_before_exec(command, **kwargs):
    global stub
    if '--exec-worker' not in command:
        return launch(command, **kwargs)
    fd = command[command.index('--exec-worker') + 1]
    code = "raise SystemExit(1)"
    if {sent_ready!r}:
        code = f"import socket; socket.socket(fileno={{fd}}).sendall(b'R'); raise SystemExit(1)"
    stub = launch([sys.executable, '-c', code], **kwargs)
    return stub
def force_exit_before_authorization(channel, expected, deadline, description):
    answer = expect(channel, expected, deadline, description)
    if {sent_ready!r} and description == "worker readiness":
        stub.wait(timeout=5)
    return answer
subprocess.Popen = exit_before_exec
bridge._expect_startup_message = force_exit_before_authorization
sys.argv = sys.argv[1:]
sys.exit(bridge.main())
"""

        def inject_worker_exit(command, **kwargs):
            return original_popen([sys.executable, "-B", "-c", interception, *command[2:]], **kwargs)

        with patch.object(JOB.subprocess, "Popen", side_effect=inject_worker_exit):
            response = JOB.start(job, self.job, self.prompt, [])
        self.assertEqual(response["status"], "failed")
        self.assertEqual(JOB.wait(job, 5)["status"], "failed")

    def test_simulation_foreground_sigint_cleans_up_worker_ignoring_sigint(self):
        self.assert_foreground_sigint_reaps_worker(exits_during_interrupt=False)

    def test_simulation_foreground_sigint_reaps_group_if_executor_exits_during_interrupt(self):
        self.assert_foreground_sigint_reaps_worker(exits_during_interrupt=True)

    def assert_foreground_sigint_reaps_worker(self, *, exits_during_interrupt):
        bin_dir = self.job / "bin-sigint"
        bin_dir.mkdir()
        child_pid_path = self.job / "worker-child.pid"
        release = self.job / "allow-worker-exit"
        fake = bin_dir / "codex"
        fake.write_text(
            f"""#!{sys.executable}
import json, signal, subprocess, sys, time
from pathlib import Path
signal.signal(signal.SIGINT, signal.SIG_IGN)
child = subprocess.Popen([
    sys.executable, "-c",
    "import signal, time; signal.signal(signal.SIGINT, signal.SIG_IGN); time.sleep(60)",
])
Path({str(child_pid_path)!r}).write_text(str(child.pid))
print(json.dumps({{"type": "thread.started", "thread_id": "sigint-ign"}}), flush=True)
if {exits_during_interrupt!r}:
    while not Path({str(release)!r}).is_file():
        time.sleep(0.005)
else:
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

        self.assertTrue(wait_until(lambda: child_pid_path.is_file() and child_pid_path.stat().st_size))
        child_pid = int(child_pid_path.read_text())
        self.addCleanup(lambda: JOB.is_pid_alive(child_pid) and os.kill(child_pid, signal.SIGKILL))

        # Send SIGINT to publisher; worker ignores SIGINT, so publisher must SIGKILL + reap it.
        pub.send_signal(signal.SIGINT)
        release.touch()
        pub.wait(timeout=5)
        self.assertTrue(
            wait_until(lambda: not JOB.is_pid_alive(worker_pid), timeout=5.0),
            f"worker {worker_pid} ignoring SIGINT survived foreground Ctrl-C",
        )

        self.assertTrue(
            wait_until(lambda: not JOB.is_pid_alive(child_pid), timeout=5.0),
            f"child command {child_pid} survived foreground Ctrl-C",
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
