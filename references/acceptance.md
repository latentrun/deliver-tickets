# Acceptance and continuation

Keep this information with the ticket or in a private local record when tracker writes are unavailable. Include the worktree and branch, approved ticket and stop point, baseline and candidate SHA, chosen roles and session IDs, completed checks and their results, current blocker, and next action. Use one current record rather than a separate state tracker.

## Before acceptance

The coordinator confirms the applicable requirements and classifies review findings. A rejected finding needs a short reason. A validated P2/P3 needs a tracker follow-up when authorized. Missing evidence, known coverage gaps, or disagreement about the approved requirements needs an explicit disposition. A passing review should cover the full candidate even when incremental re-review builds on earlier review context.

Run this optional local check with Python 3 to prevent accepting results for a different commit:

```sh
python3 /path/to/deliver-tickets/scripts/check-acceptance.py /path/to/evidence.json --repo /path/to/task-worktree
```

Use the full commit hash in both records. Set `verification.passed` after the coordinator verifies the required checks and `review.verdict` after independent review. Populate `review.findings` with the validated findings that remain open. Retain resolved and rejected findings and their dispositions in the human-readable record.

```json
{
  "verification": {"sha": "FULL_CANDIDATE_SHA", "passed": true},
  "review": {
    "sha": "FULL_CANDIDATE_SHA",
    "verdict": "pass",
    "findings": [{"priority": "P2", "summary": "A low-impact follow-up"}]
  }
}
```

The check compares the actual HEAD to both records, checks tracked worktree changes, and blocks on validated P0/P1. It reports P2/P3 without blocking. It performs no repository or tracker writes. The coordinator still applies repository requirements and ensures the evidence came from the required checks and independent reviewer.

## Stop and resume examples

- A worker reports quota exhaustion after changing files. Preserve the same branch and worktree, record the uncommitted changes and session ID, and stop. Continue the same phase after capacity returns.
- A reviewer passed commit A, and the task branch now points to B. Repeat the affected checks and obtain independent review for B before accepting.
- A reviewer reports a P2 with concrete impact. Reuse an existing follow-up or create one if authorized, then finish the current ticket.
- The user authorized tickets 04 through 06. Complete 06 and stop before creating 07's worktree, even if 07 is ready.
- The user authorized local implementation only. Return the commit and evidence. Remote writes require their own authorization.
