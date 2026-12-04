---
name: deliver-tickets
description: Deliver approved development tickets with Codex and Antigravity CLI, isolated Git worktrees, targeted verification, and independent cross-model review. Use when asked to implement and close out an existing ticket or an explicitly bounded sequence of tickets.
---

# Deliver tickets

The tool invoking this skill is the coordinator. Keep ticket scope, model choice, and remote write authority with the user. Deliver one ticket by default. Process an explicitly authorized sequence in dependency order and stop at its agreed boundary. Read the repo instructions, approved ticket, and relevant spec. Ticket creation or redesign is a separate task.

## Assign roles

| Role | Codex | Antigravity CLI (AGY) |
| --- | --- | --- |
| Implementation | GPT-6.2 Sol, high | Gemini 4 Neon, high |
| Independent review | GPT-6.2 Sol, high | Gemini 4 Neon, xhigh |

Use the user's local role settings when available. Ask on first use if no defaults have been approved, or when the selected model or effort is unavailable. Reuse an approved choice on later tickets. Offer a one-run override when the user requests it. Make persistent model upgrades only with the user's approval, preferably after a comparable acceptance and usage check.

Assign one implementer per ticket. Honor an explicit assignment. Suggest AGY for presentation work that preserves business behavior. Use Codex by default for data, authorization, calculation, persistence, concurrency, and mixed or unclear tickets. The other model family independently reviews the implementation in a separate session from both the implementer and the coordinator.

## Deliver one ticket

1. **Establish the baseline.** Verify that direct dependencies are delivered and their commits are present on the intended integration branch. Create a clean task worktree from that baseline. Reuse the same worktree when continuing. Send the implementer the ticket, baseline, relevant rules and spec, test entry points, and scope. Load [CLI operation](references/cli-operation.md) when running either CLI.
2. **Implement and self-check.** Use the approved public seams and the installed TDD method where applicable. When acceptance and the seam are clear, let the implementer choose targeted tests. Give the implementer local commit authority in the task worktree. Full access is available to either implementation CLI when authorized for the project. Have the author check changed behavior, reachable entry points, and test validity in the implementation session. This workflow owns the review step. Use the TDD guidance directly to avoid triggering the default dual review in Matt Pocock's implement skill.
3. **Verify and independently review.** For data corrections, migrations, concurrency, authorization, or critical calculations, use a focused independent check before expensive final validation. Reuse that review session for the final review. Run the required checks against the final change and reuse evidence that still applies. Provide the independent reviewer the fixed base and candidate SHA, relevant contract and rules, complete diff, and evidence. Use read-only review capabilities. Separate large diffs into complete parts and verify all parts were seen. Ask for Standards and Spec coverage in one review, with severity, location, impact, and evidence.
4. **Resolve blockers.** Confirm the severity, impact, and scope of each finding. Fix confirmed in-scope P0/P1 issues and send the new commit to the same reviewer when practical. Track P2/P3 in existing or new tracker issues, with no implementation loop for those findings. Use GitHub when it is the project's tracker and writes are authorized. An unmet acceptance criterion blocks delivery regardless of the initial severity label. Stop for a user decision if the same blocker survives two repair rounds or if resolving it requires changing the agreed spec or acceptance criteria.
5. **Accept and close out.** Match passing checks and the independent review to the current candidate SHA. Re-review a changed candidate. The [acceptance check](references/acceptance.md) gives a small local preflight and evidence shape. Record the base, accepted SHA, actual checks, gaps, and follow-ups. Push, open a pull request, merge, or close only as authorized. Before closing a merged ticket, verify that the target branch contains the accepted commit or the verified equivalent change under the repository's merge strategy. Check the authorized stop point before assigning another ticket.

## Keep runs small and recoverable

- Prefer native completion events or a bounded wait. Have the runner return a concise outcome and keep full logs available for focused reads. A process exit is evidence of execution, while acceptance requires the review and verification for the candidate.
- Resume the existing session for short interruptions. Open a fresh implementation session when context has grown substantially and a small handoff can recover the task. Include the base, candidate and local changes, confirmed blockers, invariants, evidence, and remaining checks. Preserve the existing review context when it remains useful.
- On quota exhaustion, stop and retain the worktree, candidate SHA, phase, session ID, and restart point. Continue when capacity returns. Model substitution requires the user's choice. Avoid periodic model-driven log checks and blanket reruns.
