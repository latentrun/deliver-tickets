import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "codex-job.py"
SPEC = importlib.util.spec_from_file_location("codex_job", SCRIPT)
JOB = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(JOB)


class CodexJobTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.job = Path(directory.name)
        self.prompt = self.job / "prompt.txt"
        self.prompt.write_text("Synthetic prompt", encoding="utf-8")

    def publish(self, exit_code, terminal=None, options=None):
        thread = {"type": "thread.started", "thread_id": "fixture-session"}

        def fake_codex(command, *, cwd, stdin, stdout, stderr):
            self.command = command
            self.assertEqual(cwd, self.job)
            self.assertEqual(stdin.read(), b"Synthetic prompt")
            stdout.write((json.dumps(thread) + "\n").encode())
            if terminal:
                stdout.write((json.dumps({"type": terminal}) + "\n").encode())
            return subprocess.CompletedProcess(command, exit_code)

        with patch.object(JOB.subprocess, "run", side_effect=fake_codex):
            result = JOB.publish(self.job, self.job, self.prompt, options or [])
        self.assertEqual(JOB.wait(self.job, 0), result)
        return result

    def test_publishes_completed_result(self):
        result = self.publish(0, "turn.completed", ["-m", "fixture"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["session_id"], "fixture-session")
        self.assertEqual(self.command[:3], ["codex", "exec", "--json"])
        self.assertEqual(self.command[-3:], ["-m", "fixture", "-"])
        self.assertFalse((self.job / "result.tmp").exists())

    def test_retains_session_on_process_failure(self):
        result = self.publish(1, "turn.failed")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["process_exit_code"], 1)
        self.assertEqual(result["session_id"], "fixture-session")

    def test_missing_terminal_event_blocks_completion(self):
        result = self.publish(0)
        self.assertEqual(result["status"], "failed")
        self.assertIsNone(result["terminal_event"])

    def test_resume_places_options_after_subcommand(self):
        self.publish(0, "turn.completed", ["resume", "fixture-session"])
        self.assertEqual(self.command[:4], ["codex", "exec", "resume", "--json"])
        self.assertEqual(self.command[-2:], ["fixture-session", "-"])

    def test_wait_times_out_without_published_result(self):
        self.assertEqual(JOB.wait(self.job, 0), {"status": "timeout"})


if __name__ == "__main__":
    unittest.main()
