---
name: deliver-tickets
description: Deliver approved development tickets with Codex and Antigravity CLI, isolated Git worktrees, targeted verification, and independent cross-model review. Invoke explicitly for one ticket or an approved batch.
disable-model-invocation: true
---

# Deliver tickets

Start delivery only after the user explicitly invokes this skill. The tool they choose is the coordinator. Deliver one ticket by default. Process an explicitly authorized sequence in dependency order and stop at its agreed boundary. Read the repo instructions, approved ticket, and relevant spec.

## Assign roles

Load [CLI operation](references/cli-operation.md) for role defaults, local configuration, and launch instructions. Reuse approved model choices. Ask when no choice has been approved or the model or effort is unavailable. Allow user-requested one-run overrides. Compare acceptance and usage before proposing a permanent upgrade.

Assign one implementer per ticket. Honor an explicit assignment. Suggest AGY for presentation work that preserves business behavior. Use Codex by default for data, authorization, calculation, persistence, concurrency, and mixed or unclear tickets. The other model family independently reviews the implementation in a separate session from both the implementer and the coordinator.

## Deliver one ticket

1. **Establish the baseline.** Verify that direct dependencies are delivered and their commits are present on the intended integration branch. Create a clean task worktree from that baseline. Reuse the same worktree when continuing. Send the implementer the ticket, baseline, relevant rules and spec, test entry points, and scope.
2. **Implement and self-check.** Use the installed TDD method where applicable. In the noninteractive brief, explicitly authorize the implementer to choose and use public test seams that are clear from approved acceptance criteria without a separate confirmation. Bring unresolved contract choices to the coordinator. Give the implementer local commit authority in the task worktree. Use full access for either implementation CLI when authorized. The author checks changed behavior, reachable entry points, and test validity in the implementation session. Use TDD directly. This workflow uses the cross-model review in step 3 as its only independent review.
3. **Verify and independently review.** For data corrections, migrations, concurrency, authorization, or critical calculations, give the independent reviewer the smallest candidate that shows the risky behavior before expensive validation. For new write authority, trace who can obtain and use it. Escalate unresolved design choices before investing in final validation. Reuse that session to review the final commit. Verify the clean, committed candidate and reuse evidence that still applies. For UI changes, capture actual rendered views and check the affected interactions where relevant. Provide the fixed base and candidate SHA, relevant contract and rules, complete diff, and evidence. Use read-only review capabilities and reject the result if review changes the candidate or worktree. Separate large diffs into complete parts and verify all parts were seen. Ask for Standards and Spec coverage in one review, with severity, location, impact, and evidence.
4. **Resolve blockers.** Confirm the severity, impact, and scope of each finding. Fix confirmed in-scope P0/P1 issues and send the new commit to the same reviewer when practical. Track P2/P3 in existing or new tracker issues, with no implementation loop for those findings. Use GitHub when it is the project's tracker and writes are authorized. An unmet acceptance criterion blocks delivery regardless of the initial severity label. Stop for a user decision if the same blocker survives two repair rounds or if resolving it requires changing the agreed spec or acceptance criteria.
5. **Accept and close out.** Match passing checks and the independent review to the current candidate SHA. Re-review a changed candidate. The [acceptance check](references/acceptance.md) gives a small local preflight and evidence shape. Record the base, accepted SHA, actual checks, gaps, and follow-ups. Push, open a pull request, merge, or close only as authorized. Before closing a merged ticket, verify that the target branch contains the accepted commit or the verified equivalent change under the repository's merge strategy. Check the authorized stop point before assigning another ticket.

## Keep runs small and recoverable

- Use [completion and failure](references/cli-operation.md#completion-and-failure) for long jobs. Give the coordinator one compact result per milestone with the candidate, outcome, and evidence pointers. Read raw logs and browser captures only to investigate gaps or failures.
- Resume the existing session for short interruptions. If the context has ballooned and the remaining work has a narrow scope, use a fresh session with the base, candidate and local changes, confirmed blockers, invariants, evidence, and remaining checks. This also applies to the coordinator at ticket boundaries. See [CLI operation](references/cli-operation.md#context-and-usage) for context signals. Preserve the existing review context when it remains useful.
- On quota exhaustion, stop and retain the worktree, candidate SHA, phase, session ID, and restart point. Continue when capacity returns. Model substitution requires the user's choice. Avoid periodic model-driven log checks and blanket reruns.
