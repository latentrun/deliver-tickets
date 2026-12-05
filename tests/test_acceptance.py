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
        self.fixture = Path(directory.name)
        self.repo = self.fixture / "repo"
        self.repo.mkdir()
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
        evidence_file = self.fixture / "evidence.json"
        evidence_file.write_text(json.dumps(self.evidence), encoding="utf-8")
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), str(evidence_file), "--repo", str(self.repo)],
            text=True,
            capture_output=True,
        )

    def use_handoff(self):
        candidate = self.evidence["verification"]["sha"]
        self.evidence.update(
            task={"id": "TICKET-42", "requirements": ["tracked.txt"]},
            worktree=str(self.repo),
            base_sha=candidate,
            candidate_sha=candidate,
            phase="delivery",
            status="pending",
        )

    def test_accepts_current_commit_and_reports_non_blocking_findings(self):
        findings = [{"priority": priority, "summary": "Follow up"} for priority in ("P2", "P3")]
        self.evidence["review"]["findings"] = findings
        result = self.run_check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["follow_ups"], findings)

    def test_accepts_complete_handoff_for_current_worktree(self):
        self.use_handoff()
        result = self.run_check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["sha"], self.evidence["candidate_sha"])

    def test_blocks_stale_handoff_candidate_even_when_evidence_matches_head(self):
        self.use_handoff()
        self.git("commit", "--quiet", "--allow-empty", "-m", "Changed candidate")
        head = self.git("rev-parse", "HEAD")
        self.evidence["verification"]["sha"] = head
        self.evidence["review"]["sha"] = head
        result = self.run_check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("candidate_sha must match the current HEAD", result.stderr)

    def test_blocks_different_linked_worktree_at_same_commit(self):
        self.use_handoff()
        other_worktree = self.fixture / "other"
        self.git("worktree", "add", "--quiet", "--detach", str(other_worktree), "HEAD")
        self.evidence["worktree"] = str(other_worktree)
        result = self.run_check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("worktree must match the worktree selected by --repo", result.stderr)

    def test_reports_which_handoff_evidence_is_pending(self):
        self.use_handoff()
        for field in ("verification", "review"):
            with self.subTest(field=field):
                record = self.evidence[field]
                self.evidence[field] = None
                result = self.run_check()
                self.evidence[field] = record
                self.assertEqual(result.returncode, 1)
                self.assertIn(f"{field.capitalize()} evidence is pending", result.stderr)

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

    def test_blocks_untracked_source_even_if_git_status_hides_it_by_default(self):
        self.git("config", "status.showUntrackedFiles", "no")
        (self.repo / "missing.py").write_text("value = 1\n", encoding="utf-8")
        result = self.run_check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("untracked files", result.stderr)

    def test_allows_ignored_local_artifacts(self):
        (self.repo / ".git" / "info" / "exclude").write_text("local.log\n", encoding="utf-8")
        (self.repo / "local.log").write_text("test output\n", encoding="utf-8")
        result = self.run_check()
        self.assertEqual(result.returncode, 0, result.stderr)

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
