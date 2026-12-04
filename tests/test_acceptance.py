import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check-acceptance.py"


class AcceptanceTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = Path(directory.name)
        self.git("init", "--quiet")
        self.git("config", "user.name", "Delivery Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.tracked = self.repo / "tracked.txt"
        self.tracked.write_text("candidate\n", encoding="utf-8")
        self.git("add", "tracked.txt")
        self.git("commit", "--quiet", "-m", "Synthetic candidate")
        head = self.git("rev-parse", "HEAD")
        self.evidence = {
            "verification": {"sha": head, "passed": True},
            "review": {"sha": head, "verdict": "pass", "findings": []},
        }

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], text=True).strip()

    def run_check(self):
        evidence_file = self.repo / "evidence.json"
        evidence_file.write_text(json.dumps(self.evidence), encoding="utf-8")
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), str(evidence_file), "--repo", str(self.repo)],
            text=True,
            capture_output=True,
        )

    def test_accepts_current_commit_and_reports_non_blocking_findings(self):
        findings = [{"priority": priority, "summary": "Follow up"} for priority in ("P2", "P3")]
        self.evidence["review"]["findings"] = findings
        result = self.run_check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["follow_ups"], findings)

    def test_blocks_old_evidence_after_a_new_commit(self):
        self.git("commit", "--quiet", "--allow-empty", "-m", "Changed candidate")
        result = self.run_check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("current HEAD", result.stderr)

    def test_blocks_tracked_working_tree_changes(self):
        self.tracked.write_text("uncommitted change\n", encoding="utf-8")
        result = self.run_check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("uncommitted", result.stderr)

    def test_blocks_both_blocking_priorities(self):
        for priority in ("P0", "P1"):
            with self.subTest(priority=priority):
                self.evidence["review"]["findings"] = [{"priority": priority, "summary": "Behavior fails"}]
                result = self.run_check()
                self.assertEqual(result.returncode, 1)
                self.assertIn(f"Unresolved {priority}", result.stderr)

    def test_blocks_incomplete_verification_or_review(self):
        self.evidence["verification"]["passed"] = False
        self.assertEqual(self.run_check().returncode, 1)
        self.evidence["verification"]["passed"] = True
        self.evidence["review"]["verdict"] = "blocked"
        self.assertEqual(self.run_check().returncode, 1)

    def test_blocks_malformed_findings(self):
        self.evidence["review"]["findings"] = {}
        result = self.run_check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("findings must be a list", result.stderr)


if __name__ == "__main__":
    unittest.main()
