#!/usr/bin/env python3
"""Check that the current committed candidate matches its delivery evidence."""

import argparse
import json
from pathlib import Path
import subprocess
import sys


def git(repo, *args):
    return subprocess.check_output(
        ["git", "-C", str(repo), *args], text=True, stderr=subprocess.PIPE
    ).strip()


def check(repo, evidence):
    head = git(repo, "rev-parse", "--verify", "HEAD")
    if "candidate_sha" in evidence and evidence["candidate_sha"] != head:
        raise ValueError("Handoff candidate_sha must match the current HEAD.")
    if "worktree" in evidence:
        worktree = Path(evidence["worktree"])
        repo_root = Path(git(repo, "rev-parse", "--show-toplevel")).resolve()
        if not worktree.is_absolute() or worktree.resolve() != repo_root:
            raise ValueError("Handoff worktree must match the worktree selected by --repo.")
    if git(repo, "--no-optional-locks", "status", "--porcelain", "--untracked-files=normal"):
        raise ValueError("The worktree or index has uncommitted changes or untracked files.")

    verification = evidence["verification"]
    review = evidence["review"]
    if verification is None:
        raise ValueError("Verification evidence is pending.")
    if review is None:
        raise ValueError("Review evidence is pending.")
    if verification["sha"] != head or review["sha"] != head:
        raise ValueError("Verification and review must both match the current HEAD.")
    if verification["passed"] is not True:
        raise ValueError("Required verification has not passed.")
    if review["verdict"] != "pass":
        raise ValueError("Independent review has not passed.")

    findings = review["findings"]
    if not isinstance(findings, list):
        raise ValueError("Review findings must be a list.")
    for finding in findings:
        priority = finding["priority"]
        summary = finding["summary"]
        if priority not in ("P0", "P1", "P2", "P3"):
            raise ValueError(f"Unknown finding priority: {priority}")
        if not isinstance(summary, str) or not summary.strip():
            raise ValueError("Each finding needs a short summary.")
        if priority in ("P0", "P1"):
            raise ValueError(f"Unresolved {priority}: {summary}")

    return {"sha": head, "follow_ups": findings}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    args = parser.parse_args()
    try:
        evidence = json.loads(args.evidence.read_text(encoding="utf-8"))
        result = check(args.repo, evidence)
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        print(f"Acceptance blocked: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
