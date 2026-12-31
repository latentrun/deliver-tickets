# Acceptance and continuation

## Ticket handoff

Keep one current `handoff.json` per ticket inside its task worktree. Prefer a project-approved ignored directory. Otherwise use `.deliver-tickets/<task-key>/` and an authorized local Git exclude rule. Locate the exclude file with `git -C "$task_worktree" rev-parse --path-format=absolute --git-path info/exclude`. The same exclude file applies to all linked worktrees in the repository. Use `git check-ignore` to verify the actual path and `git ls-files` to confirm that handoff artifacts are untracked. Use Markdown or native artifacts for longer evidence and link to existing files. Resolve relative evidence paths from the handoff directory and repository requirements from the task worktree.

The coordinator is the sole writer of the record. Persist a finished phase's result before advancing the phase. Use `implementation`, `verification`, `review`, or `delivery` for `phase` and `pending`, `running`, `blocked`, or `done` for `status`. On resume, read the recorded phase and pending job before launching work. Add session IDs, result paths, or a blocker and next action when needed for recovery. Set unavailable candidate, verification, or review records to `null`.

Resume already dispatched work from its saved brief and recorded phase, including later repairs for that ticket. Apply the Codex implementation review to newly dispatched tickets. Keep its result in the implementation evidence and reserve `review` for the cross-model verdict. Existing handoffs and job results can be read as recorded.

When the reviewer lacks access to the external ticket, save its source URL, approved ticket text, and relevant approved comments in `ticket.md` in the ignored handoff directory. Link this snapshot as `task.ticket_snapshot`, relative to the handoff directory, and refresh it when the approved scope or acceptance criteria change.

```json
{
  "task": {
    "id": "TICKET-42",
    "requirements": ["docs/spec.md#inventory"],
    "ticket_snapshot": "ticket.md"
  },
  "worktree": "/absolute/path/to/task-worktree",
  "base_sha": "FULL_BASE_SHA",
  "candidate_sha": "FULL_CANDIDATE_SHA",
  "phase": "review",
  "status": "pending",
  "verification": {
    "sha": "FULL_CANDIDATE_SHA",
    "passed": true,
    "evidence": "verification.md"
  },
  "review": null
}
```

### Across tickets

Check that the next ticket's actual baseline contains each dependency's accepted commit or verified integrated equivalent. For a squash or rebase, use the integrated commit after verifying that it carries the accepted change. Keep the accepted and integrated SHAs, check results, gaps, and follow-ups in the authorized tracker or a local delivery record outside the task worktree. Start the next ticket with its own handoff and read the integrated code and contracts from Git. If the next ticket needs a specific local artifact, retain it and record its SHA and accessible path before removing the old worktree. Pause the dependent check if that artifact is missing.

## Repair history

For each blocking cause, keep its failure mechanism, reproducer, targeted repair SHAs, verification results and consecutive failure count in `handoff.json` or linked evidence. On resume, restore this history from the available evidence. Count a repair once when a targeted change is verified to leave that cause unresolved. Initial discovery, repeated checks of the same candidate, and repairs aimed elsewhere neither increment nor reset its count.

Compare the failing paths and rerun the original reproducer on the current candidate. A shared feature or acceptance criterion alone does not establish a common cause. A different symptom or finding title alone does not establish a new cause. If unclear, request a focused check before classifying. At two consecutive failed repairs for one cause, pause and report both attempts even if another defect also surfaced.

For example, if draft recovery now passes but a lookup missing the ledger key restores another ledger's draft, close the verified recovery issue and start the independent isolation defect at zero within the approved scope. Keep both regression checks for acceptance.

## Review preflight

Use the task worktree recorded at setup as the expected path. Compare it with the worktree containing the handoff file and the worktree declared in the record. Compare the expected candidate SHA with `candidate_sha` and the task worktree's actual HEAD. Resolve these values with the existing Git commands before launching review. Stop on a mismatch. A separately authorized review worktree can read the original handoff by absolute path after its own HEAD is checked against the candidate.

Give the reviewer the handoff path and expected SHA. The reviewer reads the approved ticket or its linked snapshot, the linked repository requirements, and repository rules. The reviewer compares the full base-to-candidate Git diff and follows evidence pointers as needed. Use bounded reads that preserve full diff coverage. If the reviewer cannot access local materials, prepare the required fixed-SHA inputs locally for review. Keep each check or verdict tied to the SHA it evaluated when the candidate changes.

## Product acceptance

- The implementation CLI runs the required tests and real product scenarios against the clean, committed candidate. A separate authorized CLI can run checks that need a different environment or an independent execution. Reuse existing evidence when the changed behavior and environment leave it valid.
- The executor writes the evidence summary, raw logs, and browser captures to a verified ignored handoff directory or outside the task worktree. Return one compact summary with the full candidate SHA, the observed HEAD and worktree status after verification, and the command or entry point, observed result, and evidence path for every required check. List skipped or blocked checks. Include rendered views and affected interactions for UI changes and independent reference results for critical calculations.
- The independent reviewer checks evidence coverage and quality. If a check needs writes, a container, or a browser, the coordinator assigns that targeted check to the authorized executor. The reviewer keeps read-only access.
- The coordinator checks that the evidence covers the approved criteria and matches the candidate. Missing, stale, or contradictory evidence goes back to the executor as a specific request. The local acceptance check can confirm the SHA and review verdict.

## Before acceptance

The coordinator confirms the applicable requirements and classifies review findings. A rejected finding needs a short reason. A validated P2/P3 needs a tracker follow-up when authorized. Missing evidence, known coverage gaps, or disagreement about the approved requirements needs an explicit disposition. A passing review should cover the full candidate even when incremental re-review builds on earlier review context.

From the skill directory, run this optional local check with Python 3:

```sh
python3 scripts/check-acceptance.py "$handoff_file" --repo "$task_worktree"
```

Set the shell variables to absolute paths. Use the full commit hash in both records. Set `verification.passed` after the coordinator verifies the required checks. After independent review, update the `review` field in `handoff.json` as shown below, preserving `verification` and all other fields. Populate `review.findings` with the validated findings that remain open. Retain resolved and rejected findings and their dispositions in the human-readable record.

```json
{
  "review": {
    "sha": "FULL_CANDIDATE_SHA",
    "verdict": "pass",
    "findings": [{"priority": "P2", "summary": "A low-impact follow-up"}]
  }
}
```

The check matches the handoff worktree to the worktree selected by `--repo`. It compares HEAD to `candidate_sha` and to both evidence records. It blocks on pending evidence, tracked changes, untracked files that Git does not ignore, and validated P0/P1 findings. It reports P2/P3 as follow-ups and reads the repository without writing to it or the tracker. The coordinator still applies repository requirements and ensures the evidence came from the required checks and independent reviewer.

## Stop and resume examples

- A worker reports quota exhaustion after changing files. Preserve the same branch and worktree, record the uncommitted changes and session ID, and stop. Continue the same phase after capacity returns.
- A reviewer passed commit A, and the task branch now points to B. Repeat the affected checks and obtain independent review for B before accepting.
- A reviewer reports a P2 with concrete impact. Reuse an existing follow-up or create one if authorized, then finish the current ticket.
- The user authorized tickets 04 through 06. Complete 06 and stop before creating 07's worktree, even if 07 is ready.
- The user authorized local implementation only. Return the commit and evidence. Remote writes require their own authorization.
