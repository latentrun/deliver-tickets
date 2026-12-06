import importlib.util
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "codex-job.py"
SPEC = importlib.util.spec_from_file_location("codex_job", SCRIPT)
JOB = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(JOB)


def write_fake_codex(bin_dir, *, delay=0.4, session_id="sim-session"):
    fake = bin_dir / "codex"
    fake.write_text(
        f"""#!{sys.executable}
import json, sys, time
from pathlib import Path
args = sys.argv[1:]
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
        thread = {"type": "thread.started", "thread_id": "fixture-session"}
        job = self.job if job is None else job

        def fake_codex(command, *, cwd, stdin, stdout, stderr):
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
            return subprocess.CompletedProcess(command, exit_code)

        with patch.object(JOB.subprocess, "run", side_effect=fake_codex):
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

    def test_wait_returns_job_exited_when_publisher_dies_without_result(self):
        job = self.job / "dead-job"
        job.mkdir(mode=0o700)
        JOB.write_publisher(job, pid=424242)
        result = JOB.wait(job, 60, is_pid_alive_fn=lambda _pid: False)
        self.assertEqual(result, {"status": "job_exited", "pid": 424242})

    def test_wait_returns_result_on_publish_then_exit_race(self):
        job = self.job / "race-job"
        job.mkdir(mode=0o700)
        JOB.write_publisher(job, pid=515151)
        expected = {"status": "completed", "process_exit_code": 0, "session_id": "s1", "terminal_event": "turn.completed"}

        def publish_and_die(_pid):
            (job / "result.json").write_text(json.dumps(expected) + "\n", encoding="utf-8")
            return False

        self.assertEqual(JOB.wait(job, 60, is_pid_alive_fn=publish_and_die), expected)

    def test_start_rejects_missing_paths_and_reused_job_dir(self):
        with self.assertRaises(ValueError):
            JOB.start(self.job / "j1", self.job / "missing-wt", self.prompt, [])
        with self.assertRaises(ValueError):
            JOB.start(self.job / "j2", self.job, self.job / "missing-prompt.txt", [])
        used = self.job / "used"
        used.mkdir(mode=0o700)
        JOB.write_publisher(used, pid=12345)
        with self.assertRaises(FileExistsError):
            JOB.start(used, self.job, self.prompt, [])

    def test_simulation_start_survives_parent_process_group_sigkill(self):
        bin_dir = self.job / "bin"
        bin_dir.mkdir()
        write_fake_codex(bin_dir, delay=0.6, session_id="sim-start-sid")
        job_dir = self.job / "detached-start"
        env = dict(os.environ)
        env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"

        # Spawn a parent shell in its own process group, run `codex-job.py start`,
        # then stay alive briefly so we can SIGKILL the entire parent process group.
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

        # Simulate parent Codex turn cleanup killing the whole parent process group.
        os.killpg(parent.pid, signal.SIGKILL)
        parent.wait(timeout=5)

        waited = JOB.wait(job_dir, 10)
        self.assertEqual(waited["status"], "completed")
        self.assertEqual(waited["session_id"], "sim-start-sid")
        self.assertEqual((job_dir / "summary.txt").read_text(encoding="utf-8").strip(), "simulated worker summary")

    def test_simulation_nohup_run_self_detaches_and_survives_parent_process_group_sigkill(self):
        bin_dir = self.job / "bin-nohup"
        bin_dir.mkdir()
        write_fake_codex(bin_dir, delay=0.6, session_id="sim-nohup-sid")
        job_dir = self.job / "nohup-run"
        env = dict(os.environ)
        env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"

        # Reproduce the exact Ticket 14 failure pattern: `nohup python3 codex-job.py run ... &`
        # inside a non-interactive subshell whose process group gets SIGKILLed right after launch.
        parent = subprocess.Popen(
            [
                "/bin/sh",
                "-c",
                f'nohup "{sys.executable}" -B "{SCRIPT}" run "{job_dir}" "{self.job}" "{self.prompt}" -m fixture >/dev/null 2>&1 </dev/null & sleep 30',
            ],
            env=env,
            start_new_session=True,
        )
        self.addCleanup(lambda: parent.poll() is None and parent.kill())
        self.assertTrue(
            wait_until(lambda: (job_dir / "publisher.json").is_file()),
            "nohup run did not write publisher.json in time",
        )
        pub = json.loads((job_dir / "publisher.json").read_text(encoding="utf-8"))
        self.assertNotEqual(pub["pgid"], parent.pid)

        os.killpg(parent.pid, signal.SIGKILL)
        parent.wait(timeout=5)

        waited = JOB.wait(job_dir, 10)
        self.assertEqual(waited["status"], "completed")
        self.assertEqual(waited["session_id"], "sim-nohup-sid")

    def test_simulation_zombie_process_detected_as_dead(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        self.addCleanup(lambda: child.wait(timeout=5))
        # Wait until the child finishes and becomes an unreaped zombie (Z state).
        self.assertTrue(
            wait_until(lambda: not JOB.is_pid_alive(child.pid), timeout=5.0),
            "unreaped exited child was not detected as dead/zombie",
        )


if __name__ == "__main__":
    unittest.main()
