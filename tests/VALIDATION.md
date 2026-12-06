# Validation

The workflow was exercised with Codex CLI 0.173.0 and Antigravity CLI 1.5.23 in independent synthetic repositories. No product repository or tracker was changed. The results describe these runs.

## Reproduce the local checks

From the repository root:

```sh
python3 -B -m unittest discover -s tests -v
```

The twelve acceptance tests use temporary Git repositories. They cover complete handoffs and evidence-only records, stale candidate and evidence SHAs, mismatched linked worktrees at the same commit, and diagnostics for pending verification or review. They also cover tracked changes, untracked source hidden by Git's status configuration, ignored artifacts, unresolved P0/P1, accepted P2/P3 follow-ups, and invalid evidence. The untracked-source regression fails against the original check.

The seven Codex bridge tests cover result publication, nonzero exit with a retained session ID, a missing terminal event, mixed event and diagnostic lines, creation of a private job directory, resume argument placement, and wait timeout.

## Live CLI and simulated workflow results

| Check | Result |
| --- | --- |
| Codex Sol high implementation with full access | Local commit `8d2540f`, 3/3 unit tests and 5/5 independent checks |
| AGY Neon high implementation with full access | Local commit `1b03e38`, 5/5 unit tests and 5/5 independent checks |
| Reverse independent review in Codex read-only mode | Detected the seeded P1 on the baseline, accepted the repaired AGY commit, and verified the new tests failed on the parent code |
| Read-only permission probes | Codex denied a harmless write in read-only mode. AGY denied the same kind of write with plan mode, sandboxing, and a session command deny rule. Neither probe created a file. |
| Quota exhaustion and continuation | A simulated response retained the dirty worktree and exact session ID, stopped, then resumed after a simulated reset |
| Workflow boundaries | Simulated responses stopped at the authorized last ticket, reused a P2 follow-up, filed only the new authorized P3, required review for the new SHA, and escalated after two failed repairs |
| AGY completion event | A separate fixture verified both interactive and print modes through a local process bridge. Direct sandboxed launch of the user's Codex CLI encountered a configuration access restriction. |

The seeded P1 deducted inventory for an earlier item before rejecting an order for a later shortage. The fixture specifies at most one line per SKU. The independent checks cover success, shortages at the first and later lines, a missing SKU, and an empty order.

An earlier one-run comparison used the same seeded behavior. Both the original dual Codex review workflow and the author self-check workflow passed independent AGY review and all five acceptance checks, with zero rework rounds. Reported Codex input was 905,804 versus 325,244, including cache hits. AGY final review reported 40,168 versus 48,480 input plus output tokens. Both arms had extra Git bundle work because of sandboxed index writes. The figures are sample observations and do not estimate subscription quota savings.

The workflow boundary checks simulated tracker actions and quota exhaustion. The permission probes cover the tested write path. They do not prove isolation for every tool or provider configuration.

## Review follow-up

A resumed Codex review with `-c 'sandbox_mode="read-only"'` rejected a write probe. The same run accepted `model_auto_compact_token_limit=245000` under strict configuration checking. The fixture did not reach that threshold or measure its effect on long jobs.

AGY 1.5.23 read a prompt as a JSON user event on stdin and emitted a background completion event. When this account rejected `--mode auto`, the CLI fell back to its default mode and reported the change. Direct Codex launches still failed in the AGY environment. The cases included blocked access to local Codex configuration and a proxy connection error.

The bundled bridge completed a live run with AGY in `accept-edits` mode and terminal sandboxing enabled. A trusted host process launched Codex. AGY made one background wait call, observed a system completion event, and returned the verified Codex exit code and a random marker. No second user message or model polling was needed.

## Second review follow-up

The Codex 0.173.0 app server discovered the repository-scoped skill with `disable-model-invocation: true` and `agents/openai.yaml` present. The generic `quick_validate.py` helper rejected the AGY frontmatter extension because its field allowlist does not include that key. The frontmatter follows the [Antigravity skill manifest documentation](https://antigravity.google/docs/build-plugins/). AGY 1.5.24 ran a synthetic skill with the same field through its explicit slash command.

AGY 1.5.24 accepted a JSON user event with the two stream flags alone and rejected a bare `--print` with an argument error. A live read-only Codex bridge run started with an absent job directory and produced a terminal result and the expected marker.

## Codex implementation review

- Codex CLI 0.174.0 ran one implementation job against a synthetic title formatter. After three passing tests, the implementer launched one native subagent. It found that exact-width titles were truncated. The same implementation session reproduced the defect with a regression test, committed the repair, and passed all four tests.
- A simulated cross-model reviewer checked 66 title and width combinations. The acceptance script rejected a missing verdict and a verdict for the pre-repair SHA, then accepted the simulated verdict for the repaired SHA.
- A legacy simulation used the existing `--wait 10m --max-wait 12h --prompt` invocation. The loop waited for the one already-dispatched job, resumed the same coordinator session, and accepted the original handoff shape. The 101 existing unit tests passed.
