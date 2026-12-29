---
name: deliver-tickets
description: Deliver approved development tickets with Codex and Antigravity CLI, isolated Git worktrees, targeted verification, and independent cross-model review. Invoke explicitly for one ticket or an approved batch.
disable-model-invocation: true
---

# Deliver tickets

Start delivery only after the user explicitly invokes this skill. The tool they choose is the coordinator. Deliver one ticket by default. Process an explicitly authorized sequence in dependency order and stop at its agreed boundary. Read the repo instructions, approved ticket, and relevant spec.

## Assign roles

Load [CLI operation](references/cli-operation.md) for role defaults, local configuration, and launch instructions. Reuse approved model choices. Ask when no choice has been approved or the model or effort is unavailable. Allow user-requested one-run overrides. Compare acceptance and usage before proposing a permanent upgrade.

Assign one implementer per ticket. Honor an explicit assignment. Default to the same workflow for all tickets, including UI and business logic. Codex implements, tests, and runs its internal subagent review. AGY then independently reviews the candidate before coordinator acceptance. Use AGY for implementation only on explicit request. The other model family independently reviews the implementation in a separate session from both the implementer and the coordinator.

## Deliver one ticket

1. **Establish the baseline.** Use the [handoff rules](references/acceptance.md#ticket-handoff) to check direct dependencies against the actual starting commit. Create one clean task worktree and one local handoff for the ticket. Reuse both for continuation. Send the implementer the ticket, baseline, relevant rules and spec, test entry points, and scope.
2. **Implement, test, and review.** Use the installed TDD method where applicable. In the noninteractive brief, explicitly authorize the implementer to choose and use public test seams that are clear from approved acceptance criteria without a separate confirmation. Bring unresolved contract choices to the coordinator. Give the implementer local commit authority in the task worktree. Use full access for either implementation CLI when authorized. The author checks changed behavior, reachable entry points, and test validity in the implementation session. Include the [implementation review](references/cli-operation.md#codex-implementation-review) in every new Codex implementation brief. The Codex CLI implementer runs it after tests and self-check, within its own session, before returning the candidate for cross-model review.
3. **Verify and independently review.** For data corrections, migrations, concurrency, authorization, or critical calculations, give the independent reviewer the smallest candidate that shows the risky behavior before expensive validation. For new write authority, trace who can obtain and use it. Escalate unresolved design choices before investing in final validation. Reuse that session for final review. Assign the implementation CLI or an authorized verification CLI to run [product acceptance](references/acceptance.md#product-acceptance) on the clean, committed candidate. The coordinator checks the evidence and delegates any missing checks. After the [review preflight](references/acceptance.md#review-preflight), pass the handoff path and expected candidate SHA to the read-only reviewer. The reviewer reads the source requirements, full Git diff, and necessary evidence directly. Ask for Standards and Spec coverage in one review, with severity, location, impact, and evidence.
4. **Resolve blockers.** Confirm the severity, impact, and scope of each finding. Fix confirmed in-scope P0/P1 issues and send the new commit to the same reviewer when practical. Track P2/P3 in existing or new tracker issues, with no implementation loop for those findings. Use GitHub when it is the project's tracker and writes are authorized. An unmet acceptance criterion blocks delivery regardless of the initial severity label. Stop for a user decision if the same blocker survives two repair rounds or if resolving it requires changing the agreed spec or acceptance criteria.
5. **Accept and close out.** Match passing checks and independent review to the current candidate SHA. Use the existing [acceptance check](references/acceptance.md#before-acceptance) and re-review a changed candidate. Push, open a pull request, merge, or close only as authorized. Verify integration, retain the accepted and integrated SHAs with the delivery evidence, and check the authorized stop point before assigning another ticket.

## Keep runs small and recoverable

- Hand long waits to a local process. Use [completion and failure](references/cli-operation.md#completion-and-failure) to read one compact result per milestone or hand off for explicit continuation when the host cannot notify the coordinator.
- Resume the existing session for short interruptions. If the context has ballooned and the remaining work has a narrow scope, use a fresh session with the base, candidate and local changes, confirmed blockers, invariants, evidence, and remaining checks. This also applies to the coordinator at ticket boundaries. See [CLI operation](references/cli-operation.md#context-and-usage) for context signals. Preserve the existing review context when it remains useful.
- On quota exhaustion, stop and retain the worktree, candidate SHA, phase, session ID, and restart point. Continue when capacity returns. Model substitution requires the user's choice. Avoid periodic model-driven log checks and blanket reruns.
