from contextlib import redirect_stderr, redirect_stdout
import importlib.util
import io
import json
import shlex
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "deliver-loop.py"
CODEX_JOB_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "codex-job.py"
SPEC = importlib.util.spec_from_file_location("deliver_loop", SCRIPT)
LOOP = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(LOOP)


class FakeClock:
    def __init__(self, start=1000.0):
        self.current = float(start)
        self.sleeps = []

    def now(self):
        return self.current

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.current += seconds


class DeliverLoopTest(unittest.TestCase):
    def test_decision_rule_is_shared_by_launch_and_both_resume_paths(self):
        stop = Path("stop.json")
        prompts = [
            LOOP.build_initial_prompt("Deliver TICKET-1", stop),
            LOOP.build_resume_prompt(stop),
            LOOP.build_resume_prompt(stop, result_path=Path("result.json")),
        ]
        for prompt in prompts:
            self.assertEqual(prompt.count(LOOP.DECISION_RULE), 1)


    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.prompt = self.root / "prompt.md"
        self.prompt.write_text("Run $deliver-tickets for TICKET-1.\n", encoding="utf-8")
        self._run_seq = 0

    def next_run_dir(self):
        self._run_seq += 1
        return self.root / f"run-dir-{self._run_seq}"

    def write_handoff(self, name, *, result_path=None, job_status="running", status="blocked", pid=None):
        handoff_dir = self.root / name
        handoff_dir.mkdir(parents=True, exist_ok=True)
        handoff_path = handoff_dir / "handoff.json"
        record = {
            "task": {"id": name, "requirements": ["TICKET.md"]},
            "worktree": str(self.repo),
            "phase": "review",
            "status": status,
        }
        if result_path is not None:
            record["pending_job"] = {
                "status": job_status,
                "result_path": str(result_path),
            }
            if pid is not None:
                record["pending_job"]["pid"] = pid
        handoff_path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        return handoff_path

    def run_with_script(
        self,
        steps,
        *,
        run_dir=None,
        wait=1200.0,
        max_wait=21600.0,
        max_run=86400.0,
        job_timeout=7200.0,
        clock=None,
        flags=(),
        is_pid_alive_fn=None,
    ):
        clock = clock or FakeClock()
        run_dir = run_dir or self.next_run_dir()
        calls = []
        stop_path = run_dir / "stop.json"

        def runner(command, cwd, prompt_text, events_path, stderr_path):
            idx = len(calls)
            self.assertLess(idx, len(steps), f"Unexpected extra attempt {idx + 1}")
            calls.append(
                {
                    "command": command,
                    "cwd": cwd,
                    "prompt": prompt_text,
                    "started_at": clock.now(),
                }
            )
            step = steps[idx]
            events = step.get("events", [])
            with events_path.open("wb") as out:
                for ev in events:
                    line = ev if isinstance(ev, str) else json.dumps(ev)
                    out.write((line + "\n").encode("utf-8"))
            stderr_path.write_text(step.get("stderr", ""), encoding="utf-8")
            if "summary" in step:
                out_idx = command.index("-o") + 1
                Path(command[out_idx]).write_text(step["summary"], encoding="utf-8")
            if "stop" in step:
                raw_stop = step["stop"]
                content = raw_stop if isinstance(raw_stop, str) else json.dumps(raw_stop)
                stop_path.write_text(content, encoding="utf-8")
            if "hook" in step:
                step["hook"](clock)
            return step.get("exit_code", 0)

        result = LOOP.run_loop(
            repo=self.repo,
            prompt_file=self.prompt,
            run_dir=run_dir,
            wait_seconds=wait,
            max_wait_seconds=max_wait,
            max_run_seconds=max_run,
            job_wait_timeout=job_timeout,
            raw_codex_flags=flags,
            runner=runner,
            now_fn=clock.now,
            sleep_fn=clock.sleep,
            poll_step=30.0,
            job_poll_step=5.0,
            is_pid_alive_fn=is_pid_alive_fn or LOOP.is_pid_alive,
            log_fn=lambda _msg: None,
        )
        return result, calls, clock, run_dir

    def test_prepare_flags_translates_compact_and_long_and_rejects_incompatible(self):
        exec_flags, resume_flags, model_flags = LOOP.prepare_codex_flags(
            [
                "--",
                "-m",
                "gpt-6.2-sol",
                "-sdanger-full-access",
                "--add-dir",
                "/tmp/a",
                "--add-dir=/tmp/b",
                "-c",
                'approval_policy="never"',
            ]
        )
        self.assertEqual(
            exec_flags,
            [
                "-s",
                "danger-full-access",
                "--add-dir",
                "/tmp/a",
                "--add-dir",
                "/tmp/b",
                "-c",
                'approval_policy="never"',
            ],
        )
        self.assertEqual(
            resume_flags,
            [
                "-c",
                'sandbox_mode="danger-full-access"',
                "-c",
                'approval_policy="never"',
                "-c",
                'sandbox_workspace_write.writable_roots=["/tmp/a", "/tmp/b"]',
            ],
        )

        self.assertEqual(model_flags, ["-m", "gpt-6.2-sol", "-c", 'model_reasoning_effort="medium"'])

        e2, r2, _ = LOOP.prepare_codex_flags(["-s=workspace-write"])
        self.assertEqual(e2, ["-s", "workspace-write"])
        self.assertEqual(r2, ["-c", 'sandbox_mode="workspace-write"'])

        for bad in (
            ["-C", "/tmp"],
            ["-C/tmp"],
            ["--cd=/tmp"],
            ["-p", "work"],
            ["-pwork"],
            ["--profile=work"],
            ["--approve-for-me"],
            ["--color", "never"],
            ["--color=never"],
            ["--ephemeral"],
            ["--oss"],
            ["--local-provider", "ollama"],
            ["--last"],
            ["--all"],
            ["--json"],
            ["-o", "out.txt"],
            ["-oout.txt"],
            ["--output-last-message=out.txt"],
            ["-h"],
            ["-V"],
            ["resume", "abc"],
            ["-"],
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    LOOP.prepare_codex_flags(bad)

    def test_coordinator_model_is_shared_by_initial_auto_and_interactive_resume(self):
        for name, overrides, expected in (
            ("default", [], ["-m", "gpt-6.2-sol", "-c", 'model_reasoning_effort="medium"']),
            ("effort only", ['-cmodel_reasoning_effort="high"'], [
                "-c", 'model_reasoning_effort="high"', "-m", "gpt-6.2-sol",
            ]),
            ("model only", ["--model=gpt-6.2-astra"], [
                "-m", "gpt-6.2-astra", "-c", 'model_reasoning_effort="medium"',
            ]),
            ("model and effort", ["-mgpt-6.2-astra", '--config=model_reasoning_effort="high"'], [
                "-m", "gpt-6.2-astra", "-c", 'model_reasoning_effort="high"',
            ]),
            ("model via config", ["--config", 'model="gpt-6.2-astra"'], [
                "-c", 'model="gpt-6.2-astra"', "-c", 'model_reasoning_effort="medium"',
            ]),
        ):
            with self.subTest(case=name):
                result, calls, _, run_dir = self.run_with_script(
                    [
                        {
                            "events": [
                                {"type": "thread.started", "thread_id": "sid-model"},
                                {"type": "turn.completed"},
                            ],
                            "stop": {"outcome": "quota_wait", "summary": "Wait once"},
                        },
                        {
                            "events": [{"type": "turn.completed"}],
                            "stop": {"outcome": "done", "summary": "Resumed"},
                        },
                    ],
                    flags=["--", *overrides, "-s", "danger-full-access"],
                )
                self.assertEqual(result["exit_code"], 0)
                for call, trailing in zip(calls, (
                    ["-s", "danger-full-access", "-"],
                    ["-c", 'sandbox_mode="danger-full-access"', "sid-model", "-"],
                )):
                    command = call["command"]
                    self.assertEqual(command[command.index("-o") + 2:], expected + trailing)
                _, resume = result["resume_command"].split(" && ", 1)
                self.assertEqual(shlex.split(resume), ["codex", "resume", *expected, "sid-model"])
                state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
                self.assertEqual(state["resume_command"], result["resume_command"])

    def test_reusing_existing_run_dir_fails_without_modifying_files_or_mode(self):
        existing = self.root / "existing-run"
        os.mkdir(existing, 0o750)
        os.chmod(existing, 0o750)
        state_file = existing / "state.json"
        stop_file = existing / "stop.json"
        prompt_file = existing / "prompt.txt"
        orig_state = '{"status": "human_decision"}\n'
        orig_stop = '{"outcome": "human_decision", "summary": "Keep me"}\n'
        orig_prompt = "Original prompt\n"
        state_file.write_text(orig_state, encoding="utf-8")
        stop_file.write_text(orig_stop, encoding="utf-8")
        prompt_file.write_text(orig_prompt, encoding="utf-8")

        with self.assertRaises(ValueError):
            self.run_with_script([], run_dir=existing)

        self.assertEqual(existing.stat().st_mode & 0o777, 0o750)
        self.assertEqual(state_file.read_text(encoding="utf-8"), orig_state)
        self.assertEqual(stop_file.read_text(encoding="utf-8"), orig_stop)
        self.assertEqual(prompt_file.read_text(encoding="utf-8"), orig_prompt)

    def test_run_dir_inside_repo_is_rejected_before_creating_files(self):
        nested = self.repo / "sub" / "run-inside"
        for bad_dir in (self.repo, self.repo / "run-inside", nested):
            with self.subTest(bad_dir=bad_dir):
                with self.assertRaises(ValueError):
                    self.run_with_script([], run_dir=bad_dir)
        self.assertFalse((self.repo / "run-inside").exists())
        self.assertFalse((self.repo / "sub").exists())

    def test_wait_job_enforces_strict_job_timeout_even_if_file_appears_after_deadline(self):
        late_result = self.root / "job-late" / "result.json"
        late_result.parent.mkdir()
        handoff = self.write_handoff("TICKET-LATE", result_path=late_result)
        clock = FakeClock(start=1000.0)
        orig_sleep = clock.sleep

        def wake_late_with_file(seconds):
            # Timeout is 10s (deadline=1010); simulate waking at t=1011 with file now present.
            orig_sleep(seconds + 6.0)
            late_result.write_text(json.dumps({"status": "completed"}), encoding="utf-8")

        clock.sleep = wake_late_with_file

        result, calls, _, _ = self.run_with_script(
            [
                {
                    "exit_code": 0,
                    "events": [
                        {"type": "thread.started", "thread_id": "sid-late"},
                        {"type": "turn.completed"},
                    ],
                    "stop": {
                        "outcome": "wait_job",
                        "handoff": str(handoff),
                        "result_path": str(late_result),
                        "summary": "Worker running",
                    },
                }
            ],
            job_timeout=10.0,
            clock=clock,
        )
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(result["status"], "job_wait_timeout")
        self.assertEqual(len(calls), 1)

    def test_counterexample_done_with_nonzero_exit_or_missing_terminal_fails(self):
        for name, step in (
            (
                "nonzero_exit",
                {
                    "exit_code": 137,
                    "events": [{"type": "thread.started", "thread_id": "sid-1"}],
                    "stop": {"outcome": "done", "summary": "Finished before kill"},
                },
            ),
            (
                "missing_terminal_event",
                {
                    "exit_code": 0,
                    "events": [{"type": "thread.started", "thread_id": "sid-1"}],
                    "stop": {"outcome": "done", "summary": "No turn.completed"},
                },
            ),
        ):
            with self.subTest(case=name):
                result, calls, _, _ = self.run_with_script([step])
                self.assertEqual(result["exit_code"], 1)
                self.assertEqual(len(calls), 1)

    def test_counterexample_429_in_summary_or_assistant_text_never_retries(self):
        result_a, calls_a, clock_a, _ = self.run_with_script(
            [
                {
                    "exit_code": 0,
                    "events": [
                        {"type": "thread.started", "thread_id": "sid-1"},
                        {
                            "type": "item.completed",
                            "item": {"type": "agent_message", "text": "API returned 429 Too Many Requests"},
                        },
                        {"type": "turn.completed"},
                    ],
                    "summary": "Reviewed endpoint: 429 Too Many Requests needs human sign-off.",
                }
            ]
        )
        self.assertEqual(result_a["exit_code"], 1)
        self.assertEqual(len(calls_a), 1)
        self.assertEqual(clock_a.sleeps, [])

        result_b, calls_b, clock_b, _ = self.run_with_script(
            [
                {
                    "exit_code": 1,
                    "events": [
                        {"type": "thread.started", "thread_id": "sid-1"},
                        {
                            "type": "item.completed",
                            "item": {"type": "command_execution", "output": "HTTP 429 Too Many Requests"},
                        },
                        {"type": "turn.failed", "error": {"message": "internal syntax error"}},
                    ],
                    "summary": "429 Too Many Requests",
                }
            ]
        )
        self.assertEqual(result_b["exit_code"], 1)
        self.assertEqual(len(calls_b), 1)
        self.assertEqual(clock_b.sleeps, [])

    def test_counterexample_first_attempt_failure_without_session_id_stops_immediately(self):
        result, calls, clock, _ = self.run_with_script(
            [
                {
                    "exit_code": 1,
                    "events": [{"type": "error", "message": "You've hit your usage limit."}],
                    "stderr": "429 Too Many Requests",
                }
            ]
        )
        self.assertEqual(result["exit_code"], 1)
        self.assertIsNone(result["session_id"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(clock.sleeps, [])

    def test_counterexample_mid_turn_503_then_progress_then_empty_turn_failed_stops(self):
        result, calls, clock, _ = self.run_with_script(
            [
                {
                    "exit_code": 1,
                    "events": [
                        {"type": "thread.started", "thread_id": "sid-order"},
                        {"type": "error", "message": "503 Service Unavailable"},
                        {"type": "item.completed", "item": {"type": "agent_message", "text": "continued"}},
                        {"type": "turn.failed"},
                    ],
                    "stderr": "503 Service Unavailable\nError: unknown internal fault\n",
                }
            ]
        )
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(clock.sleeps, [])

    def test_stderr_fallback_uses_only_final_error_block_not_earlier_503(self):
        result, calls, clock, _ = self.run_with_script(
            [
                {
                    "exit_code": 1,
                    "events": [{"type": "thread.started", "thread_id": "sid-stderr"}],
                    "stderr": (
                        "2026-12-05T06:00:00Z WARN transient 503 Service Unavailable\n"
                        "Error: unexpected internal failure\n"
                    ),
                }
            ]
        )
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(clock.sleeps, [])

    def test_counterexample_mid_turn_503_followed_by_session_invalid_stops_immediately(self):
        result, calls, clock, _ = self.run_with_script(
            [
                {
                    "exit_code": 0,
                    "events": [
                        {"type": "thread.started", "thread_id": "sid-1"},
                        {"type": "turn.completed"},
                    ],
                    "stop": {"outcome": "quota_wait", "summary": "AGY hit quota"},
                },
                {
                    "exit_code": 1,
                    "events": [
                        {"type": "error", "message": "503 Service Unavailable"},
                        {
                            "type": "turn.failed",
                            "error": {
                                "message": "thread/resume failed: no rollout found for thread id sid-1 (code -32600)"
                            },
                        },
                    ],
                },
            ],
            wait=60.0,
            max_wait=600.0,
        )
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(len(calls), 2)
        self.assertEqual(sum(clock.sleeps), 60.0)

    def test_real_stderr_no_rollout_found_stops_without_retrying(self):
        result, calls, _, _ = self.run_with_script(
            [
                {
                    "exit_code": 0,
                    "events": [
                        {"type": "thread.started", "thread_id": "sid-real"},
                        {"type": "turn.completed"},
                    ],
                    "stop": {"outcome": "quota_wait", "summary": "Paused on quota"},
                },
                {
                    "exit_code": 1,
                    "events": [],
                    "stderr": "Error: thread/resume: thread/resume failed: no rollout found for thread id sid-real (code -32600)\n",
                },
            ],
            wait=60.0,
            max_wait=600.0,
        )
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(len(calls), 2)

    def test_resume_mismatched_session_id_stops_immediately(self):
        result, calls, _, _ = self.run_with_script(
            [
                {
                    "exit_code": 0,
                    "events": [
                        {"type": "thread.started", "thread_id": "sid-A"},
                        {"type": "turn.completed"},
                    ],
                    "stop": {"outcome": "quota_wait", "summary": "Paused on quota"},
                },
                {
                    "exit_code": 0,
                    "events": [
                        {"type": "thread.started", "thread_id": "sid-B"},
                        {"type": "turn.completed"},
                    ],
                    "stop": {"outcome": "done", "summary": "Wrong thread"},
                },
            ],
            wait=60.0,
            max_wait=600.0,
        )
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(len(calls), 2)
        self.assertEqual(result["session_id"], "sid-A")

    def test_wait_job_verifies_handoff_pending_job_and_rejects_stale_result(self):
        old_result = self.root / "old-job" / "result.json"
        old_result.parent.mkdir()
        old_result.write_text(json.dumps({"status": "completed"}), encoding="utf-8")

        new_result = self.root / "new-job" / "result.json"
        handoff = self.write_handoff("TICKET-2", result_path=new_result)

        # Case 1: stop.json points to stale old_result while handoff points to new_result -> stop!
        result_mismatch, calls_mismatch, _, _ = self.run_with_script(
            [
                {
                    "exit_code": 0,
                    "events": [
                        {"type": "thread.started", "thread_id": "sid-stale"},
                        {"type": "turn.completed"},
                    ],
                    "stop": {
                        "outcome": "wait_job",
                        "handoff": str(handoff),
                        "result_path": str(old_result),
                        "summary": "Pointing at stale result",
                    },
                }
            ]
        )
        self.assertEqual(result_mismatch["exit_code"], 1)
        self.assertEqual(len(calls_mismatch), 1)
        self.assertIn("does not match", result_mismatch["reason"])

        # Case 2: stop.json omits handoff -> stop!
        result_no_handoff, calls_no_handoff, _, _ = self.run_with_script(
            [
                {
                    "exit_code": 0,
                    "events": [
                        {"type": "thread.started", "thread_id": "sid-no-h"},
                        {"type": "turn.completed"},
                    ],
                    "stop": {
                        "outcome": "wait_job",
                        "result_path": str(new_result),
                        "summary": "Missing handoff",
                    },
                }
            ]
        )
        self.assertEqual(result_no_handoff["exit_code"], 1)
        self.assertEqual(len(calls_no_handoff), 1)

        # Case 3: matching pending_job waits for new_result (ignoring old_result) and resumes!
        clock = FakeClock()
        orig_sleep = clock.sleep

        def publish_new(seconds):
            orig_sleep(seconds)
            if not new_result.exists() and len(clock.sleeps) >= 2:
                new_result.parent.mkdir(parents=True, exist_ok=True)
                new_result.write_text(json.dumps({"status": "completed"}), encoding="utf-8")

        clock.sleep = publish_new

        result_ok, calls_ok, _, _ = self.run_with_script(
            [
                {
                    "exit_code": 0,
                    "events": [
                        {"type": "thread.started", "thread_id": "sid-job"},
                        {"type": "turn.completed"},
                    ],
                    "stop": {
                        "outcome": "wait_job",
                        "handoff": str(handoff),
                        "result_path": str(new_result),
                        "summary": "Worker still running",
                    },
                },
                {
                    "exit_code": 0,
                    "events": [{"type": "turn.completed"}],
                    "stop": {"outcome": "done", "summary": "Read new job result"},
                },
            ],
            clock=clock,
            job_timeout=60.0,
        )
        self.assertEqual(result_ok["exit_code"], 0)
        self.assertEqual(len(calls_ok), 2)
        self.assertIn(str(new_result), calls_ok[1]["prompt"])

    def test_wait_job_retains_result_path_prompt_across_503_retry(self):
        job_result = self.root / "job-retry" / "result.json"
        job_result.parent.mkdir()
        job_result.write_text(json.dumps({"status": "completed"}), encoding="utf-8")
        handoff = self.write_handoff("TICKET-RETRY", result_path=job_result)

        result, calls, _, _ = self.run_with_script(
            [
                {
                    "exit_code": 0,
                    "events": [
                        {"type": "thread.started", "thread_id": "sid-jr"},
                        {"type": "turn.completed"},
                    ],
                    "stop": {
                        "outcome": "wait_job",
                        "handoff": str(handoff),
                        "result_path": str(job_result),
                        "summary": "Waiting for job",
                    },
                },
                {
                    "exit_code": 1,
                    "events": [
                        {"type": "turn.failed", "error": {"message": "503 Service Unavailable"}},
                    ],
                },
                {
                    "exit_code": 0,
                    "events": [{"type": "turn.completed"}],
                    "stop": {"outcome": "done", "summary": "Read job result after 503 retry"},
                },
            ]
        )
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(len(calls), 3)
        self.assertIn(str(job_result), calls[1]["prompt"])
        self.assertIn(str(job_result), calls[2]["prompt"])

    def quota_steps(self, summary="quota"):
        events = [{"type": "thread.started", "thread_id": "sid"}, {"type": "turn.completed"}]
        return (
            {"events": events, "stop": {"outcome": "quota_wait", "summary": summary}},
            {"events": events, "stop": {"outcome": "done", "summary": "done"}},
        )

    def test_workspace_credits_retry_preserves_failed_job_and_session(self):
        path = self.root / "implementation-job" / "result.json"
        path.parent.mkdir()
        path.write_text(json.dumps({"status": "failed", "process_exit_code": 1,
                                    "terminal_event": "turn.failed", "session_id": "worker"}))
        handoff = self.write_handoff("ticket06", result_path=path)
        _, done = self.quota_steps()
        job = {"events": done["events"], "stop": {
            "outcome": "wait_job", "summary": "implementation", "handoff": str(handoff),
            "result_path": str(path),
        }}
        message = "Your workspace is out of credits. Add credits to continue."
        failure = {"exit_code": 1, "stderr": "WARN codex_mcp_startup: authentication required",
                   "events": [done["events"][0], {"type": "turn.started"},
                              {"type": "error", "message": message},
                              {"type": "turn.failed", "error": {"message": message}}]}
        result, calls, clock, folder = self.run_with_script([job, failure, done])
        self.assertEqual(result["status"], "done")
        self.assertEqual(sum(clock.sleeps), 1200)
        self.assertEqual(len(calls), 3)
        self.assertIn("sid", calls[2]["command"])
        self.assertIn(str(path), calls[2]["prompt"])
        self.assertEqual(json.loads((folder / "state.json").read_text())["quota_windows"], 1)

    def test_workspace_credits_share_budget_with_worker_quota(self):
        message = "Your workspace is out of credits. Add credits to continue."
        quota, _ = self.quota_steps(message)
        failure = {"exit_code": 1, "events": [{"type": "turn.failed", "error": {
            "code": "insufficient_quota", "message": message,
        }}]}
        result, calls, clock, folder = self.run_with_script([quota, failure], wait=10, max_wait=20)
        self.assertEqual(result["status"], "budget_exhausted")
        self.assertIn("credits", result["reason"])
        self.assertEqual(len(calls), 2)
        self.assertEqual(sum(clock.sleeps), 10)
        state = json.loads((folder / "state.json").read_text())
        self.assertEqual(state["quota_windows"], 1)
        self.assertEqual(state["quota_kind"], "workspace_credits")

    def test_workspace_credits_without_session_and_unrelated_credits_do_not_retry(self):
        for message, expected in [
            ("Your workspace is out of credits. Add credits to continue.", "credits"),
            ("Balance of credits unavailable", "unknown"),
            ("authentication_failed: Your workspace is out of credits.", "hard"),
        ]:
            with self.subTest(message=message):
                events = [{"type": "turn.failed", "error": {"message": message}}]
                if expected != "credits":
                    events.insert(0, {"type": "thread.started", "thread_id": "sid"})
                result, _, clock, _ = self.run_with_script([{"exit_code": 1, "events": events}])
                self.assertEqual(result["exit_code"], 1)
                self.assertEqual(clock.sleeps, [])
                self.assertIn(expected, result["reason"])
                self.assertIn("001-events.jsonl", result["reason"])

    def test_quota_reset_times(self):
        for hint, expected in [
            ("8:18 PM", 3 * 3600 + 35 * 60),
            ("Dec 29th, 2026 1:25 AM", 8 * 3600 + 42 * 60),
            ("Feb 30th, 2027 1:25 AM", 1200),
            ("Dec 27th, 2026 1:25 AM", 1200),
            ("invalid", 1200),
        ]:
            with self.subTest(hint=hint):
                start = LOOP.datetime(2026, 12, 28, 16, 44).timestamp()
                quota, done = self.quota_steps("Try again at " + hint + ".")
                result, calls, _, _ = self.run_with_script(
                    [quota, done], clock=FakeClock(start), max_wait=36000,
                )
                self.assertEqual(result["status"], "done")
                self.assertEqual(calls[1]["started_at"] - start, expected)

    def test_completed_job_allows_second_quota_window_but_not_past_run_limit(self):
        path = self.root / "result.json"
        handoff = self.write_handoff("ticket", result_path=path)
        quota, done = self.quota_steps()
        job = {"events": done["events"], "stop": {
            "outcome": "wait_job", "summary": "job", "handoff": str(handoff),
            "result_path": str(path),
        }}
        path.write_text(json.dumps({"status": "completed", "process_exit_code": 0,
                                    "terminal_event": "turn.completed", "session_id": "worker"}))
        for cap, expected in [(40, "done"), (20, "budget_exhausted")]:
            result, calls, _, folder = self.run_with_script(
                [quota, job, quota, done], wait=10, max_wait=15, max_run=cap,
            )
            self.assertEqual(result["status"], expected)
            self.assertTrue(all(c["started_at"] < 1000 + cap for c in calls))
            state = json.loads((folder / "state.json").read_text())
            self.assertEqual(state["quota_windows"], 2)
        result, calls, _, _ = self.run_with_script(
            [quota, job, quota, job, quota], wait=10, max_wait=15,
        )
        self.assertEqual(result["status"], "budget_exhausted")
        self.assertEqual(len(calls), 5)

    def test_december_overnight_recovery_after_worker_progress(self):
        start = LOOP.datetime(2026, 12, 28, 16, 44, 37).timestamp()
        first, done = self.quota_steps("Try again at 8:18 PM.")
        second, _ = self.quota_steps("Try again at Dec 29th, 2026 1:25 AM.")
        path = self.root / "job.json"
        handoff = self.write_handoff("ticket02", result_path=path)

        def publish(clock):
            path.write_text(json.dumps({"status": "completed", "process_exit_code": 0,
                                        "terminal_event": "turn.completed"}))

        def next_quota(clock):
            clock.current = LOOP.datetime(2026, 12, 28, 22, 29, 45).timestamp()

        job = {"events": done["events"], "hook": publish, "stop": {
            "outcome": "wait_job", "summary": "job", "handoff": str(handoff),
            "result_path": str(path),
        }}
        second["hook"] = next_quota
        result, calls, _, _ = self.run_with_script(
            [first, job, second, done], clock=FakeClock(start),
        )
        self.assertEqual(result["status"], "done")
        self.assertEqual(calls[1]["started_at"], LOOP.datetime(2026, 12, 28, 20, 19).timestamp())
        self.assertEqual(calls[3]["started_at"], LOOP.datetime(2026, 12, 29, 1, 26).timestamp())

    def test_total_limit_applies_before_first_quota(self):
        quota, done = self.quota_steps()
        quota["hook"] = lambda clock: clock.sleep(12)
        result, calls, _, _ = self.run_with_script([quota, done], wait=10, max_run=20)
        self.assertEqual(len(calls), 1)
        self.assertEqual(result["status"], "budget_exhausted")
        self.assertIn("总运行", result["reason"])

    def test_coordinator_reset_hint_crosses_midnight(self):
        start = LOOP.datetime(2026, 12, 28, 23, 45).timestamp()
        _, done = self.quota_steps()
        failure = {"exit_code": 1, "events": [done["events"][0], {
            "type": "turn.failed", "error": {"message": "You’ve hit your usage limit. Try again at 1:25 AM."},
        }]}
        result, calls, _, _ = self.run_with_script([failure, done], clock=FakeClock(start))
        self.assertEqual(result["status"], "done")
        self.assertEqual(calls[1]["started_at"] - start, 101 * 60)

    def test_wait_job_preserves_quota_budget_and_never_launches_after_deadline(self):
        # Reproduce exact P1 sequence: quota_wait -> wait_job -> quota_wait.
        # Start t=1000, max_wait=25 -> original budget_deadline = 1025.
        # Attempt 1 (t=1000): quota_wait -> sleep 10 -> t=1010
        # Attempt 2 (t=1010): wait_job -> result appears at t=1016 -> resume at t=1016
        # Attempt 3 (t=1016): quota_wait -> next sleep 10 would land at 1026 >= 1025 -> exit 3!
        job_result = self.root / "job-budget" / "result.json"
        job_result.parent.mkdir()
        handoff = self.write_handoff("TICKET-BUDGET", result_path=job_result)

        clock = FakeClock(start=1000.0)
        orig_sleep = clock.sleep

        def sleep_and_publish(seconds):
            orig_sleep(seconds)
            if clock.now() >= 1015.0 and not job_result.exists():
                job_result.write_text(json.dumps({"status": "completed"}), encoding="utf-8")

        clock.sleep = sleep_and_publish

        result, calls, _, _ = self.run_with_script(
            [
                {
                    "exit_code": 0,
                    "events": [
                        {"type": "thread.started", "thread_id": "sid-budget"},
                        {"type": "turn.completed"},
                    ],
                    "stop": {"outcome": "quota_wait", "summary": "First quota hit"},
                },
                {
                    "exit_code": 0,
                    "events": [{"type": "turn.completed"}],
                    "stop": {
                        "outcome": "wait_job",
                        "handoff": str(handoff),
                        "result_path": str(job_result),
                        "summary": "Waiting for worker",
                    },
                },
                {
                    "exit_code": 0,
                    "events": [{"type": "turn.completed"}],
                    "stop": {"outcome": "quota_wait", "summary": "Second quota hit"},
                },
            ],
            wait=10.0,
            max_wait=25.0,
            job_timeout=60.0,
            clock=clock,
        )
        self.assertEqual(result["exit_code"], 3)
        self.assertEqual(len(calls), 3)
        launches_after_deadline = [c for c in calls if c["started_at"] >= 1025.0]
        self.assertEqual(launches_after_deadline, [])

    def test_wait_job_timeout_stops_without_spawning_duplicate_worker(self):
        missing = self.root / "job-timeout" / "result.json"
        handoff = self.write_handoff("TICKET-TIMEOUT", result_path=missing)
        result, calls, clock, _ = self.run_with_script(
            [
                {
                    "exit_code": 0,
                    "events": [
                        {"type": "thread.started", "thread_id": "sid-job"},
                        {"type": "turn.completed"},
                    ],
                    "stop": {
                        "outcome": "wait_job",
                        "handoff": str(handoff),
                        "result_path": str(missing),
                        "summary": "Worker running",
                    },
                }
            ],
            job_timeout=15.0,
        )
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(result["status"], "job_wait_timeout")
        self.assertEqual(len(calls), 1)
        self.assertEqual(sum(clock.sleeps), 15.0)

    def test_human_decision_stops_unconditionally_with_exit_2(self):
        result, calls, _, _ = self.run_with_script(
            [
                {
                    "exit_code": 1,
                    "events": [{"type": "thread.started", "thread_id": "sid-h"}],
                    "stop": {"outcome": "human_decision", "summary": "Blocker survived two rounds"},
                }
            ]
        )
        self.assertEqual(result["exit_code"], 2)
        self.assertEqual(len(calls), 1)

    def test_four_consecutive_503s_backoff_30_60_120_and_stop_on_fourth(self):
        steps = [
            {
                "exit_code": 1,
                "events": [
                    {"type": "thread.started", "thread_id": "sid-503"},
                    {"type": "turn.failed", "error": {"message": "503 Service Unavailable"}},
                ],
            }
        ] + [
            {
                "exit_code": 1,
                "events": [
                    {"type": "turn.failed", "error": {"message": "503 Service Unavailable"}},
                ],
            }
            for _ in range(3)
        ]
        result, calls, clock, _ = self.run_with_script(steps)
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(len(calls), 4)
        # 30s + 60s + 120s = 210s (in 30s wall-clock poll steps)
        self.assertEqual(sum(clock.sleeps), 210.0)

    def test_budget_blocks_503_overshoot_and_resets_transient_streak_on_quota(self):
        result, calls, clock, _ = self.run_with_script(
            [
                {
                    "exit_code": 1,
                    "events": [
                        {"type": "thread.started", "thread_id": "sid-b"},
                        {"type": "turn.failed", "error": {"message": "usage_limit_exceeded"}},
                    ],
                },
                {
                    "exit_code": 1,
                    "events": [
                        {"type": "turn.failed", "error": {"message": "503 Service Unavailable"}},
                    ],
                },
                {
                    "exit_code": 1,
                    "events": [
                        {"type": "turn.failed", "error": {"message": "You've hit your usage limit."}},
                    ],
                },
                {
                    "exit_code": 1,
                    "events": [
                        {"type": "turn.failed", "error": {"message": "503 Service Unavailable"}},
                    ],
                },
            ],
            wait=40.0,
            max_wait=130.0,
        )
        self.assertEqual(result["exit_code"], 3)
        self.assertEqual(len(calls), 4)
        self.assertLess(clock.now(), 1130.0)

    def test_quota_clears_transient_streak_so_four_separated_503s_do_not_hard_fail(self):
        steps = [
            {
                "exit_code": 1,
                "events": [
                    {"type": "thread.started", "thread_id": "sid-sep"},
                    {"type": "turn.failed", "error": {"message": "usage_limit_exceeded"}},
                ],
            }
        ]
        for _ in range(4):
            steps.append(
                {
                    "exit_code": 1,
                    "events": [{"type": "turn.failed", "error": {"message": "503 Service Unavailable"}}],
                }
            )
            steps.append(
                {
                    "exit_code": 1,
                    "events": [{"type": "turn.failed", "error": {"message": "usage_limit_exceeded"}}],
                }
            )
        steps.append(
            {
                "exit_code": 0,
                "events": [{"type": "turn.completed"}],
                "stop": {"outcome": "done", "summary": "Recovered and finished"},
            }
        )
        result, calls, _, _ = self.run_with_script(steps, wait=60.0, max_wait=3600.0)
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(len(calls), len(steps))

    def test_quota_expiry_opening_resume_logs_keeps_previous_attempt(self):
        run_dir = self.next_run_dir()
        clock = FakeClock(start=1000)
        original_open = Path.open
        original_run = subprocess.run
        calls = []

        def slow_open(path, *args, **kwargs):
            stream = original_open(path, *args, **kwargs)
            if path.name == "002-stderr.log":
                clock.current = 1020
            return stream

        def fake_exec(command, **kwargs):
            if command[0] != "fixture-codex":
                return original_run(command, **kwargs)
            calls.append(command[1])
            for event in (
                {"type": "thread.started", "thread_id": "sid-quick"},
                {"type": "turn.completed"},
            ):
                kwargs["stdout"].write((json.dumps(event) + "\n").encode())
            outcome = "quota_wait" if len(calls) == 1 else "done"
            (run_dir / "stop.json").write_text(json.dumps({"outcome": outcome, "summary": outcome}))
            return subprocess.CompletedProcess(command, 0)

        with (
            unittest.mock.patch.object(Path, "open", slow_open),
            unittest.mock.patch.object(subprocess, "run", side_effect=fake_exec),
        ):
            result = LOOP.run_loop(
                repo=self.repo, run_dir=run_dir, prompt_file=self.prompt,
                wait_seconds=1, max_wait_seconds=10, job_wait_timeout=1, codex_bin="fixture-codex",
                now_fn=clock.now, sleep_fn=clock.sleep, log_fn=lambda _message: None,
            )
        state = json.loads((run_dir / "state.json").read_text())
        self.assertEqual(result["status"], "budget_exhausted")
        self.assertEqual(calls, ["exec"])
        self.assertEqual(state["attempt"], 1)
        self.assertTrue(state["last_events_file"].endswith("001-events.jsonl"))
        self.assertFalse((run_dir / "attempts" / "002-events.jsonl").exists())
        self.assertFalse((run_dir / "attempts" / "002-stderr.log").exists())

    def test_wakeup_past_budget_deadline_stops_before_launch(self):
        clock = FakeClock(start=1000.0)
        orig_sleep = clock.sleep

        def sleep_with_lid_close_jump(seconds):
            orig_sleep(seconds + 500.0)

        clock.sleep = sleep_with_lid_close_jump

        result, calls, _, _ = self.run_with_script(
            [
                {
                    "exit_code": 1,
                    "events": [
                        {"type": "thread.started", "thread_id": "sid-lid"},
                        {"type": "turn.failed", "error": {"message": "usage_limit_exceeded"}},
                    ],
                }
            ],
            wait=60.0,
            max_wait=300.0,
            clock=clock,
        )
        self.assertEqual(result["exit_code"], 3)
        self.assertEqual(len(calls), 1)

    def test_quota_recovery_preserves_session_and_archives_stale_stop_json(self):
        result, calls, clock, run_dir = self.run_with_script(
            [
                {
                    "exit_code": 0,
                    "events": [
                        {"type": "thread.started", "thread_id": "sid-ok"},
                        {"type": "turn.completed"},
                    ],
                    "stop": {"outcome": "quota_wait", "provider": "agy", "summary": "AGY hit 5h cap"},
                },
                {
                    "exit_code": 0,
                    "events": [{"type": "turn.completed"}],
                    "stop": {"outcome": "done", "summary": "All tickets delivered"},
                },
            ],
            wait=120.0,
            max_wait=600.0,
            flags=["--", "-m", "gpt-6.2-sol", "-s", "danger-full-access"],
        )
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["cwd"], self.repo)
        self.assertEqual(calls[1]["cwd"], self.repo)
        self.assertIn("-s", calls[0]["command"])
        self.assertIn('sandbox_mode="danger-full-access"', calls[1]["command"])
        self.assertEqual(sum(clock.sleeps), 120.0)
        self.assertTrue((run_dir / "attempts" / "001-stop.json").is_file())
        self.assertTrue((run_dir / "attempts" / "002-stop.json").is_file())
        self.assertFalse((run_dir / "stop.json").exists())
        self.assertEqual(run_dir.stat().st_mode & 0o077, 0)

    def test_inline_prompt_text_runs_without_prompt_file(self):
        run_dir = self.next_run_dir()
        logs = []
        stop_path = run_dir / "stop.json"

        def runner(command, cwd, prompt_text, events_path, stderr_path):
            self.assertEqual(cwd, self.repo)
            self.assertIn("Deliver TICKET-07 inline.", prompt_text)
            self.assertIn(str(stop_path), prompt_text)
            events_path.write_text(
                json.dumps({"type": "thread.started", "thread_id": "sid-inline"})
                + "\n"
                + json.dumps({"type": "turn.completed"})
                + "\n",
                encoding="utf-8",
            )
            stderr_path.write_text("", encoding="utf-8")
            stop_path.write_text(json.dumps({"outcome": "done", "summary": "Inline ok"}), encoding="utf-8")
            return 0

        result = LOOP.run_loop(
            repo=self.repo,
            prompt_text="Deliver TICKET-07 inline.",
            run_dir=run_dir,
            wait_seconds=60.0,
            max_wait_seconds=600.0,
            job_wait_timeout=60.0,
            runner=runner,
            log_fn=logs.append,
        )
        self.assertEqual(result["exit_code"], 0)
        self.assertIn(str(run_dir), logs[0])
        self.assertIn(str(run_dir / "state.json"), logs[0])
        self.assertIn(str(run_dir / "attempts"), logs[0])
        expected_resume = (f"cd {self.repo} && codex resume -m gpt-6.2-sol "
                           "-c 'model_reasoning_effort=\"medium\"' sid-inline")
        self.assertEqual(result["resume_command"], expected_resume)
        self.assertIn("Resume interactively:", logs[-1])
        self.assertIn(f"  {expected_resume}", logs[-1])
        self.assertIn(str(run_dir / "attempts" / "001-events.jsonl"), logs[-1])
        state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
        self.assertIsNone(state["prompt_file"])
        self.assertEqual(state["resume_command"], expected_resume)
        self.assertIn("Deliver TICKET-07 inline.", (run_dir / "prompt.txt").read_text(encoding="utf-8"))

    def test_finish_summary_quotes_paths_with_spaces_and_handles_interrupt(self):
        spaced_repo = self.root / "my repo"
        spaced_repo.mkdir()
        run_dir = self.next_run_dir()
        logs = []

        # First capture session_id via attempt 1 quota_wait, then interrupt during sleep
        clock = FakeClock()

        def interrupt_on_sleep(_seconds):
            raise KeyboardInterrupt()

        clock.sleep = interrupt_on_sleep
        stop_path = run_dir / "stop.json"

        def quota_then_sleep_runner(command, cwd, prompt_text, events_path, stderr_path):
            events_path.write_text(
                json.dumps({"type": "thread.started", "thread_id": "sid-int"})
                + "\n"
                + json.dumps({"type": "turn.completed"})
                + "\n",
                encoding="utf-8",
            )
            stderr_path.write_text("", encoding="utf-8")
            stop_path.write_text(
                json.dumps(
                    {
                        "outcome": "quota_wait",
                        "handoff": str(spaced_repo / ".deliver-tickets" / "07" / "handoff.json"),
                        "summary": "Waiting on quota",
                    }
                ),
                encoding="utf-8",
            )
            return 0

        result = LOOP.run_loop(
            repo=spaced_repo,
            prompt_text="Deliver 07",
            run_dir=run_dir,
            wait_seconds=60.0,
            max_wait_seconds=600.0,
            job_wait_timeout=60.0,
            runner=quota_then_sleep_runner,
            now_fn=clock.now,
            sleep_fn=clock.sleep,
            log_fn=logs.append,
        )
        self.assertEqual(result["exit_code"], 130)
        self.assertEqual(result["status"], "interrupted")
        expected_cmd = (f"cd '{spaced_repo}' && codex resume -m gpt-6.2-sol "
                        "-c 'model_reasoning_effort=\"medium\"' sid-int")
        self.assertEqual(result["resume_command"], expected_cmd)
        self.assertIn(f"  {expected_cmd}", logs[-1])
        self.assertIn(str(spaced_repo / ".deliver-tickets" / "07" / "handoff.json"), logs[-1])
        state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["status"], "interrupted")
        self.assertEqual(state["resume_command"], expected_cmd)

    def test_prompt_validation_rejects_empty_both_or_neither(self):
        empty_file = self.root / "empty.md"
        empty_file.write_text("   \n\t ", encoding="utf-8")
        for name, kwargs in (
            ("neither", {}),
            ("both", {"prompt_file": self.prompt, "prompt_text": "inline"}),
            ("blank_inline", {"prompt_text": "   \n"}),
            ("blank_file", {"prompt_file": empty_file}),
        ):
            with self.subTest(case=name):
                run_dir = self.next_run_dir()
                with self.assertRaises(ValueError):
                    LOOP.run_loop(
                        repo=self.repo,
                        run_dir=run_dir,
                        wait_seconds=60.0,
                        max_wait_seconds=600.0,
                        job_wait_timeout=60.0,
                        **kwargs,
                    )
                self.assertFalse(run_dir.exists())

    def test_main_defaults_repo_to_cwd_and_accepts_inline_prompt(self):
        orig_cwd = Path.cwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, orig_cwd)

        captured = {}
        run_dir = self.next_run_dir()

        def fake_run_loop(**kwargs):
            captured.update(kwargs)
            return {
                "exit_code": 0,
                "status": "done",
                "reason": "ok",
                "session_id": "sid-main",
                "attempts": 1,
                "run_dir": str(kwargs["run_dir"]),
            }

        orig_run_loop = LOOP.run_loop
        LOOP.run_loop = fake_run_loop
        self.addCleanup(setattr, LOOP, "run_loop", orig_run_loop)

        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            rc = LOOP.main(["--prompt", "Deliver 07", "--run-dir", str(run_dir)])
        self.assertEqual(rc, 0)
        self.assertEqual(captured["repo"], self.repo.resolve())
        self.assertEqual(captured["prompt_text"], "Deliver 07")
        self.assertIsNone(captured["prompt_file"])
        self.assertEqual(captured["raw_codex_flags"], [])

    def test_main_rejects_both_prompt_and_prompt_file(self):
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                LOOP.main(["--prompt", "inline", "--prompt-file", str(self.prompt)])
        self.assertEqual(ctx.exception.code, 2)

    def test_wait_job_detects_dead_pid_immediately_without_waiting_for_timeout(self):
        missing = self.root / "dead-pid-job" / "result.json"
        handoff = self.write_handoff("TICKET-DEAD", result_path=missing, pid=88888)
        result, calls, clock, run_dir = self.run_with_script(
            [
                {
                    "exit_code": 0,
                    "events": [
                        {"type": "thread.started", "thread_id": "sid-dead"},
                        {"type": "turn.completed"},
                    ],
                    "stop": {
                        "outcome": "wait_job",
                        "handoff": str(handoff),
                        "result_path": str(missing),
                        "pid": 88888,
                        "summary": "Worker running",
                    },
                }
            ],
            job_timeout=7200.0,
            is_pid_alive_fn=lambda pid: False,
        )
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(result["status"], "job_exited")
        self.assertIn("88888", result["reason"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(clock.sleeps, [])
        state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["status"], "job_exited")
        self.assertEqual(state["last_job_pid"], 88888)

    def test_wait_job_discovers_dead_pid_from_matching_publisher_json(self):
        job_dir = self.root / "pub-job"
        job_dir.mkdir()
        missing = job_dir / "result.json"
        (job_dir / "publisher.json").write_text(
            json.dumps({"pid": 77777, "result_path": str(missing)}) + "\n",
            encoding="utf-8",
        )
        handoff = self.write_handoff("TICKET-PUB", result_path=missing)
        result, calls, clock, run_dir = self.run_with_script(
            [
                {
                    "exit_code": 0,
                    "events": [
                        {"type": "thread.started", "thread_id": "sid-pub"},
                        {"type": "turn.completed"},
                    ],
                    "stop": {
                        "outcome": "wait_job",
                        "handoff": str(handoff),
                        "result_path": str(missing),
                        "summary": "Worker running without explicit pid",
                    },
                }
            ],
            job_timeout=7200.0,
            is_pid_alive_fn=lambda pid: pid != 77777,
        )
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(result["status"], "job_exited")
        self.assertIn("77777", result["reason"])
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(len(calls), 1)
        state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["last_job_pid"], 77777)

        # Mismatched result_path in publisher.json is ignored so unrelated PIDs cannot abort wait.
        other_dir = self.root / "mismatch-pub"
        other_dir.mkdir()
        other_result = other_dir / "result.json"
        (other_dir / "publisher.json").write_text(
            json.dumps({"pid": 77777, "result_path": str(missing)}) + "\n",
            encoding="utf-8",
        )
        self.assertIsNone(LOOP.read_publisher_pid(other_result))

    def test_wait_job_publish_then_exit_race_still_resumes_cleanly(self):
        job_dir = self.root / "race-job"
        job_dir.mkdir()
        job_result = job_dir / "result.json"
        handoff = self.write_handoff("TICKET-RACE", result_path=job_result, pid=66666)

        def publish_and_exit(_pid):
            job_result.write_text(json.dumps({"status": "completed"}) + "\n", encoding="utf-8")
            return False

        result, calls, _, run_dir = self.run_with_script(
            [
                {
                    "exit_code": 0,
                    "events": [
                        {"type": "thread.started", "thread_id": "sid-race"},
                        {"type": "turn.completed"},
                    ],
                    "stop": {
                        "outcome": "wait_job",
                        "handoff": str(handoff),
                        "result_path": str(job_result),
                        "pid": 66666,
                        "summary": "Worker about to finish",
                    },
                },
                {
                    "exit_code": 0,
                    "events": [{"type": "turn.completed"}],
                    "stop": {"outcome": "done", "summary": "Finished after race"},
                },
            ],
            is_pid_alive_fn=publish_and_exit,
        )
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(len(calls), 2)
        state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
        self.assertIsNone(state["last_job_pid"])

    def test_wait_job_rejects_invalid_or_mismatched_pid(self):
        missing = self.root / "bad-pid" / "result.json"
        handoff_ok = self.write_handoff("TICKET-PID-OK", result_path=missing, pid=11111)
        handoff_bad = self.write_handoff("TICKET-PID-BAD", result_path=missing, pid=True)

        # Invalid stop.json pid (bool / 0 / negative / string / > MAX_PID overflow)
        for bad_pid in (True, 0, -5, "123", 4294967296):
            with self.subTest(bad_stop_pid=bad_pid):
                result, calls, _, run_dir = self.run_with_script(
                    [
                        {
                            "exit_code": 0,
                            "events": [
                                {"type": "thread.started", "thread_id": "sid-bad"},
                                {"type": "turn.completed"},
                            ],
                            "stop": {
                                "outcome": "wait_job",
                                "handoff": str(handoff_ok),
                                "result_path": str(missing),
                                "pid": bad_pid,
                                "summary": "Bad pid",
                            },
                        }
                    ]
                )
                self.assertEqual(result["exit_code"], 1)
                self.assertEqual(result["status"], "missing_stop")
                self.assertEqual(len(calls), 1)
                self.assertIn("sid-bad", result["resume_command"])

        # Mismatched stop.json pid vs handoff.json pending_job.pid
        result, _, _, _ = self.run_with_script(
            [
                {
                    "exit_code": 0,
                    "events": [
                        {"type": "thread.started", "thread_id": "sid-mm"},
                        {"type": "turn.completed"},
                    ],
                    "stop": {
                        "outcome": "wait_job",
                        "handoff": str(handoff_ok),
                        "result_path": str(missing),
                        "pid": 22222,
                        "summary": "Mismatch pid",
                    },
                }
            ]
        )
        self.assertEqual(result["exit_code"], 1)
        self.assertIn("does not match", result["reason"])

        # Invalid handoff.json pending_job.pid (bool and > MAX_PID overflow)
        handoff_overflow = self.write_handoff("TICKET-PID-OVF", result_path=missing, pid=4294967296)
        for bad_handoff in (handoff_bad, handoff_overflow):
            result2, _, _, _ = self.run_with_script(
                [
                    {
                        "exit_code": 0,
                        "events": [
                            {"type": "thread.started", "thread_id": "sid-hb"},
                            {"type": "turn.completed"},
                        ],
                        "stop": {
                            "outcome": "wait_job",
                            "handoff": str(bad_handoff),
                            "result_path": str(missing),
                            "summary": "Bad handoff pid",
                        },
                    }
                ]
            )
            self.assertEqual(result2["exit_code"], 1)
            self.assertIn("between 1 and", result2["reason"])

        # Explicit pid conflicting with trusted publisher.json for the same result_path
        conflict_dir = self.root / "conflict-pub"
        conflict_dir.mkdir()
        conflict_result = conflict_dir / "result.json"
        (conflict_dir / "publisher.json").write_text(
            json.dumps({"pid": 33333, "result_path": str(conflict_result)}) + "\n",
            encoding="utf-8",
        )
        conflict_handoff = self.write_handoff("TICKET-CONFLICT", result_path=conflict_result, pid=44444)
        result3, _, _, _ = self.run_with_script(
            [
                {
                    "exit_code": 0,
                    "events": [
                        {"type": "thread.started", "thread_id": "sid-conf"},
                        {"type": "turn.completed"},
                    ],
                    "stop": {
                        "outcome": "wait_job",
                        "handoff": str(conflict_handoff),
                        "result_path": str(conflict_result),
                        "pid": 44444,
                        "summary": "Conflicting explicit pid",
                    },
                }
            ]
        )
        self.assertEqual(result3["exit_code"], 1)
        self.assertIn("conflicts with trusted publisher.json", result3["reason"])

    def test_wait_job_ignores_unverified_publisher_json_without_result_path(self):
        job_dir = self.root / "no-result-path-pub"
        job_dir.mkdir()
        missing = job_dir / "result.json"
        (job_dir / "publisher.json").write_text(
            json.dumps({"pid": 77777}) + "\n",
            encoding="utf-8",
        )
        handoff = self.write_handoff("TICKET-NORES", result_path=missing)
        result, calls, clock, _ = self.run_with_script(
            [
                {
                    "exit_code": 0,
                    "events": [
                        {"type": "thread.started", "thread_id": "sid-nores"},
                        {"type": "turn.completed"},
                    ],
                    "stop": {
                        "outcome": "wait_job",
                        "handoff": str(handoff),
                        "result_path": str(missing),
                        "summary": "Unverified publisher.json should be ignored",
                    },
                }
            ],
            job_timeout=10.0,
            is_pid_alive_fn=lambda _pid: False,
        )
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(result["status"], "job_wait_timeout")
        self.assertEqual(sum(clock.sleeps), 10.0)
        self.assertEqual(len(calls), 1)

    def test_wait_job_rejects_late_result_when_probe_crosses_deadline(self):
        job_dir = self.root / "probe-overshoot"
        job_dir.mkdir()
        late_result = job_dir / "result.json"
        handoff = self.write_handoff("TICKET-LATE", result_path=late_result, pid=55555)
        clock = FakeClock(start=1000.0)
        seen_timeouts = []

        def slow_probe(_pid, expected_lstart=None, timeout=None):
            seen_timeouts.append(timeout)
            clock.current += 2.0
            late_result.write_text(json.dumps({"status": "completed"}) + "\n", encoding="utf-8")
            return False

        result, calls, _, _ = self.run_with_script(
            [
                {
                    "exit_code": 0,
                    "events": [
                        {"type": "thread.started", "thread_id": "sid-late"},
                        {"type": "turn.completed"},
                    ],
                    "stop": {
                        "outcome": "wait_job",
                        "handoff": str(handoff),
                        "result_path": str(late_result),
                        "pid": 55555,
                        "summary": "Probe exceeds 1s timeout",
                    },
                }
            ],
            job_timeout=1.0,
            clock=clock,
            is_pid_alive_fn=slow_probe,
        )
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(result["status"], "job_wait_timeout")
        self.assertEqual(len(calls), 1)
        self.assertEqual(seen_timeouts, [1.0])

    def test_wait_job_probe_crossing_budget_deadline_returns_budget_exhausted(self):
        job_dir = self.root / "probe-budget"
        job_dir.mkdir()
        late_result = job_dir / "result.json"
        handoff = self.write_handoff("TICKET-BUD", result_path=late_result, pid=55556)
        clock = FakeClock(start=1000.0)

        def slow_probe(_pid, expected_lstart=None, timeout=None):
            clock.current += 20.0
            late_result.write_text(json.dumps({"status": "completed"}) + "\n", encoding="utf-8")
            return False

        result, calls, _, _ = self.run_with_script(
            [
                {
                    "exit_code": 0,
                    "events": [
                        {"type": "thread.started", "thread_id": "sid-pb"},
                        {"type": "turn.completed"},
                    ],
                    "stop": {"outcome": "quota_wait", "summary": "Start budget"},
                },
                {
                    "exit_code": 0,
                    "events": [{"type": "turn.completed"}],
                    "stop": {
                        "outcome": "wait_job",
                        "handoff": str(handoff),
                        "result_path": str(late_result),
                        "pid": 55556,
                        "summary": "Probe crosses budget",
                    },
                },
            ],
            wait=10.0,
            max_wait=15.0,
            job_timeout=60.0,
            clock=clock,
            is_pid_alive_fn=slow_probe,
        )
        self.assertEqual(result["exit_code"], 3)
        self.assertEqual(result["status"], "budget_exhausted")
        self.assertEqual(len(calls), 2)

    def test_wait_job_rejects_result_when_is_file_crosses_deadline(self):
        job_dir = self.root / "stat-overshoot"
        job_dir.mkdir()
        late_result = job_dir / "result.json"
        late_result.write_text(json.dumps({"status": "completed"}) + "\n", encoding="utf-8")
        handoff = self.write_handoff("TICKET-STAT-LATE", result_path=late_result)
        clock = FakeClock(start=1000.0)
        orig_is_file = Path.is_file

        def slow_is_file(path_self):
            res = orig_is_file(path_self)
            if path_self == late_result:
                clock.current += 2.0
            return res

        with unittest.mock.patch.object(Path, "is_file", slow_is_file):
            result, calls, _, _ = self.run_with_script(
                [
                    {
                        "exit_code": 0,
                        "events": [
                            {"type": "thread.started", "thread_id": "sid-stat-late"},
                            {"type": "turn.completed"},
                        ],
                        "stop": {
                            "outcome": "wait_job",
                            "handoff": str(handoff),
                            "result_path": str(late_result),
                            "summary": "File check crosses 1s timeout",
                        },
                    }
                ],
                job_timeout=1.0,
                clock=clock,
            )
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(result["status"], "job_wait_timeout")
        self.assertEqual(len(calls), 1)

    def test_wait_job_worker_probe_shares_remaining_wait_budget(self):
        job_dir = self.root / "shared-budget"
        job_dir.mkdir()
        missing = job_dir / "result.json"
        (job_dir / "publisher.json").write_text(
            json.dumps({"pid": 11111, "worker_pid": 22222, "result_path": str(missing)}) + "\n",
            encoding="utf-8",
        )
        handoff = self.write_handoff("TICKET-SHARED-BUDGET", result_path=missing, pid=11111)
        clock = FakeClock(start=1000.0)
        probe_calls = []

        def probe(pid, expected_lstart=None, timeout=None):
            probe_calls.append((pid, timeout))
            if pid == 11111:
                clock.current += 0.6
                return False
            return True

        result, _, _, run_dir = self.run_with_script(
            [
                {
                    "exit_code": 0,
                    "events": [
                        {"type": "thread.started", "thread_id": "sid-sb"},
                        {"type": "turn.completed"},
                    ],
                    "stop": {
                        "outcome": "wait_job",
                        "handoff": str(handoff),
                        "result_path": str(missing),
                        "pid": 11111,
                        "summary": "Worker probe must use remaining budget",
                    },
                }
            ],
            job_timeout=1.0,
            clock=clock,
            is_pid_alive_fn=probe,
        )
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(result["status"], "job_exited")
        self.assertEqual(len(probe_calls), 2)
        self.assertAlmostEqual(probe_calls[0][1], 1.0, places=3)
        self.assertAlmostEqual(probe_calls[1][1], 0.4, places=3)
        state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["last_worker_state"], "running")

    def test_wait_job_rejects_conflict_when_result_appears_during_poll(self):
        job = self.root / "ready-conflict"
        job.mkdir()
        target = job / "result.json"
        clock = FakeClock()

        def publish_during_sleep(seconds):
            clock.sleep(seconds)
            (job / "publisher.json").write_text(json.dumps({
                "pid": 22222, "result_path": str(target),
            }))
            target.write_text("{}")

        self.assertEqual(LOOP.wait_for_result_file(
            target, 10, budget_deadline=None, now_fn=clock.now,
            sleep_fn=publish_during_sleep, poll_step=1, job_pid=11111,
            is_pid_alive_fn=lambda _pid: True,
        ), "pid_conflict")

    def test_wait_job_stops_when_explicit_pid_is_reused_during_probe(self):
        for publish_result in (False, True):
            with self.subTest(publish_result=publish_result):
                job = self.root / f"reused-pid-{publish_result}"
                job.mkdir()
                target = job / "result.json"
                publisher = job / "publisher.json"
                clock = FakeClock()
                diag = {}
                probes = []

                def write_publisher(start_token):
                    publisher.write_text(json.dumps({
                        "pid": 11111, "pid_lstart": start_token, "result_path": str(target),
                    }))

                def replace_publisher(pid, *, expected_lstart, timeout):
                    probes.append((pid, expected_lstart))
                    write_publisher("T2")
                    if publish_result:
                        target.write_text("{}")
                    return False

                write_publisher("T1")
                self.assertEqual(LOOP.wait_for_result_file(
                    target, 10, budget_deadline=None, now_fn=clock.now,
                    sleep_fn=clock.sleep, poll_step=1, job_pid=11111, job_pid_lstart="T1",
                    is_pid_alive_fn=replace_publisher, diag_out=diag,
                ), "pid_conflict")
                self.assertEqual(probes, [(11111, "T1")])
                self.assertEqual(diag["conflict_pid"], 11111)
                self.assertEqual(diag["conflict_lstart"], "T2")

    def test_wait_job_worker_probe_cannot_return_after_quota_deadline(self):
        job = self.root / "worker-probe-over-budget"
        job.mkdir()
        target = job / "result.json"
        (job / "publisher.json").write_text(json.dumps({
            "pid": 11111, "worker_pid": 22222, "result_path": str(target),
        }))
        clock = FakeClock()

        def probe(pid, **_kwargs):
            if pid == 11111:
                return False
            clock.sleep(2)
            return True

        self.assertEqual(LOOP.wait_for_result_file(
            target, 10, budget_deadline=clock.now() + 1, now_fn=clock.now,
            sleep_fn=clock.sleep, poll_step=1, is_pid_alive_fn=probe,
        ), "budget_exhausted")

    def test_wait_job_corrupt_publisher_falls_back_and_mid_poll_conflict_fails(self):
        # Corrupt UTF-8 and NUL result_path fall back to result-file polling cleanly.
        for name, raw in (
            ("utf8", b"\xff\xfe\xfd"),
            ("nul", json.dumps({"pid": 11111, "result_path": "/tmp/a\x00b"}).encode("utf-8")),
        ):
            with self.subTest(corrupt=name):
                job_dir = self.root / f"corrupt-{name}"
                job_dir.mkdir()
                result_file = job_dir / "result.json"
                (job_dir / "publisher.json").write_bytes(raw)
                handoff = self.write_handoff(f"TICKET-CORRUPT-{name}", result_path=result_file)
                clock = FakeClock(start=1000.0)
                orig_sleep = clock.sleep

                def publish_on_sleep(seconds, target=result_file):
                    orig_sleep(seconds)
                    target.write_text(json.dumps({"status": "completed"}) + "\n", encoding="utf-8")

                clock.sleep = publish_on_sleep
                result, calls, _, _ = self.run_with_script(
                    [
                        {
                            "exit_code": 0,
                            "events": [
                                {"type": "thread.started", "thread_id": f"sid-c-{name}"},
                                {"type": "turn.completed"},
                            ],
                            "stop": {
                                "outcome": "wait_job",
                                "handoff": str(handoff),
                                "result_path": str(result_file),
                                "summary": "Fallback to polling",
                            },
                        },
                        {
                            "exit_code": 0,
                            "events": [{"type": "turn.completed"}],
                            "stop": {"outcome": "done", "summary": "Done after fallback"},
                        },
                    ],
                    clock=clock,
                    is_pid_alive_fn=lambda _pid: False,
                )
                self.assertEqual(result["exit_code"], 0)
                self.assertEqual(len(calls), 2)

        # Mid-poll publisher.json appearing with a different PID than explicit wait_job pid
        # must fail with a protocol conflict instead of reporting that conflicting worker.
        conflict_dir = self.root / "mid-poll-conflict"
        conflict_dir.mkdir()
        conflict_result = conflict_dir / "result.json"
        handoff = self.write_handoff("TICKET-MID-CONFLICT", result_path=conflict_result, pid=11111)
        clock = FakeClock(start=1000.0)
        orig_sleep = clock.sleep

        def inject_conflicting_publisher(seconds):
            orig_sleep(seconds)
            (conflict_dir / "publisher.json").write_text(
                json.dumps({"pid": 99999, "worker_pid": 88888, "result_path": str(conflict_result)}) + "\n",
                encoding="utf-8",
            )

        clock.sleep = inject_conflicting_publisher
        result, calls, _, _ = self.run_with_script(
            [
                {
                    "exit_code": 0,
                    "events": [
                        {"type": "thread.started", "thread_id": "sid-mid-conf"},
                        {"type": "turn.completed"},
                    ],
                    "stop": {
                        "outcome": "wait_job",
                        "handoff": str(handoff),
                        "result_path": str(conflict_result),
                        "pid": 11111,
                        "summary": "Waiting with explicit pid",
                    },
                }
            ],
            clock=clock,
            is_pid_alive_fn=lambda _pid: True,
        )
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(result["status"], "failed")
        self.assertIn("conflicts with trusted publisher.json pid 99999", result["reason"])
        self.assertEqual(len(calls), 1)

    def test_initial_prompt_requires_detached_start_and_forbids_nohup(self):
        prompt = LOOP.build_initial_prompt("Deliver TICKET-14", self.root / "stop.json")
        self.assertIn("codex-job.py start", prompt)
        self.assertIn("start_new_session=True", prompt)
        self.assertIn("nohup", prompt)

    def test_simulation_end_to_end_detached_codex_job_completes(self):
        bin_dir = self.root / "sim-bin"
        bin_dir.mkdir()
        job_dir = self.root / "sim-worker-job"
        handoff_dir = self.root / "sim-handoff"
        handoff_dir.mkdir()
        worker_prompt = handoff_dir / "worker-prompt.txt"
        worker_prompt.write_text("worker task\n", encoding="utf-8")
        handoff_path = handoff_dir / "handoff.json"
        run_dir = self.next_run_dir()
        stop_path = run_dir / "stop.json"

        # Fake `codex` binary that acts as BOTH coordinator (attempts 1 & 2) and worker.
        fake_codex = bin_dir / "codex"
        fake_codex.write_text(
            f"""#!{sys.executable}
import json, os, subprocess, sys, time
from pathlib import Path

args = sys.argv[1:]
summary_path = Path(args[args.index("-o") + 1])
prompt_text = sys.stdin.read()

# Worker invocation (spawned by codex-job.py start)
if "worker task" in prompt_text:
    print(json.dumps({{"type": "thread.started", "thread_id": "worker-sid"}}), flush=True)
    time.sleep(0.5)
    summary_path.write_text("worker finished\\n", encoding="utf-8")
    print(json.dumps({{"type": "turn.completed"}}), flush=True)
    sys.exit(0)

# Coordinator attempt 2 (resume after job result is ready)
if "resume" in args:
    result_data = json.loads(Path({str(job_dir / "result.json")!r}).read_text(encoding="utf-8"))
    assert result_data["status"] == "completed", result_data
    print(json.dumps({{"type": "thread.started", "thread_id": "coord-sid"}}), flush=True)
    summary_path.write_text("coordinator finished\\n", encoding="utf-8")
    Path({str(stop_path)!r}).write_text(
        json.dumps({{"outcome": "done", "handoff": {str(handoff_path)!r}, "summary": "All done"}}),
        encoding="utf-8",
    )
    print(json.dumps({{"type": "turn.completed"}}), flush=True)
    sys.exit(0)

# Coordinator attempt 1: start detached worker via codex-job.py start, record pid, and yield.
print(json.dumps({{"type": "thread.started", "thread_id": "coord-sid"}}), flush=True)
started_raw = subprocess.check_output(
    [
        sys.executable, "-B", {str(CODEX_JOB_SCRIPT)!r}, "start",
        {str(job_dir)!r}, {str(self.repo)!r}, {str(worker_prompt)!r}, "-m", "fixture",
    ],
    text=True,
)
started = json.loads(started_raw)
Path({str(handoff_path)!r}).write_text(
    json.dumps({{
        "task": {{"id": "SIM-14", "requirements": ["TICKET.md"]}},
        "worktree": {str(self.repo)!r},
        "phase": "implementation",
        "status": "running",
        "pending_job": {{"status": "running", "result_path": started["result_path"], "pid": started["pid"]}},
    }}),
    encoding="utf-8",
)
Path({str(stop_path)!r}).write_text(
    json.dumps({{
        "outcome": "wait_job",
        "provider": "codex",
        "handoff": {str(handoff_path)!r},
        "result_path": started["result_path"],
        "pid": started["pid"],
        "summary": "Waiting for detached worker",
    }}),
    encoding="utf-8",
)
summary_path.write_text("yielded to wait_job\\n", encoding="utf-8")
print(json.dumps({{"type": "turn.completed"}}), flush=True)
""",
            encoding="utf-8",
        )
        fake_codex.chmod(fake_codex.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        orig_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{bin_dir}:{orig_path}"
        self.addCleanup(os.environ.__setitem__, "PATH", orig_path)

        result = LOOP.run_loop(
            repo=self.repo,
            prompt_text="Deliver SIM-14",
            run_dir=run_dir,
            wait_seconds=60.0,
            max_wait_seconds=600.0,
            job_wait_timeout=15.0,
            codex_bin=str(fake_codex),
            job_poll_step=0.1,
            log_fn=lambda _msg: None,
        )
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["attempts"], 2)
        self.assertEqual(result["session_id"], "coord-sid")
        self.assertTrue((job_dir / "result.json").is_file())
        self.assertTrue((job_dir / "publisher.json").is_file())

    def test_simulation_end_to_end_killed_background_job_fails_fast(self):
        job_dir = self.root / "sim-killed-job"
        job_dir.mkdir(mode=0o700)
        missing_result = job_dir / "result.json"
        handoff_path = self.write_handoff("SIM-KILLED", result_path=missing_result)
        run_dir = self.next_run_dir()
        stop_path = run_dir / "stop.json"

        # Spawn a real detached background sleeper that will never write result.json,
        # record its PID in publisher.json, and SIGKILL it shortly after deliver-loop starts waiting.
        sleeper = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            start_new_session=True,
        )
        self.addCleanup(lambda: sleeper.poll() is None and sleeper.kill())
        (job_dir / "publisher.json").write_text(
            json.dumps({"pid": sleeper.pid, "result_path": str(missing_result)}) + "\n",
            encoding="utf-8",
        )

        def kill_after_short_delay():
            time.sleep(0.25)
            try:
                os.kill(sleeper.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            sleeper.wait(timeout=5)

        killer = threading.Thread(target=kill_after_short_delay, daemon=True)

        def coordinator_runner(command, cwd, prompt_text, events_path, stderr_path):
            events_path.write_text(
                json.dumps({"type": "thread.started", "thread_id": "sid-killed"})
                + "\n"
                + json.dumps({"type": "turn.completed"})
                + "\n",
                encoding="utf-8",
            )
            stderr_path.write_text("", encoding="utf-8")
            stop_path.write_text(
                json.dumps(
                    {
                        "outcome": "wait_job",
                        "provider": "codex",
                        "handoff": str(handoff_path),
                        "result_path": str(missing_result),
                        "summary": "Waiting on job that will be SIGKILLed",
                    }
                ),
                encoding="utf-8",
            )
            killer.start()
            return 0

        started_at = time.monotonic()
        result = LOOP.run_loop(
            repo=self.repo,
            prompt_text="Deliver SIM-KILLED",
            run_dir=run_dir,
            wait_seconds=60.0,
            max_wait_seconds=600.0,
            job_wait_timeout=3600.0,
            runner=coordinator_runner,
            job_poll_step=0.1,
            log_fn=lambda _msg: None,
        )
        elapsed = time.monotonic() - started_at
        killer.join(timeout=5)

        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(result["status"], "job_exited")
        self.assertIn(str(sleeper.pid), result["reason"])
        self.assertLess(elapsed, 5.0, f"Expected fast failure, took {elapsed:.2f}s")
        self.assertIn("sid-killed", result["resume_command"])

    def test_simulation_real_zombie_process_detected_as_dead(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        self.addCleanup(lambda: child.wait(timeout=5))
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and LOOP.is_pid_alive(child.pid):
            time.sleep(0.05)
        self.assertFalse(LOOP.is_pid_alive(child.pid))

    def test_simulation_killed_publisher_reports_still_running_worker_in_state(self):
        bin_dir = self.root / "sim-pub-only-bin"
        bin_dir.mkdir()
        fake_codex = bin_dir / "codex"
        fake_codex.write_text(
            f"""#!{sys.executable}
import json, sys, time
print(json.dumps({{"type": "thread.started", "thread_id": "worker-alive-sid"}}), flush=True)
time.sleep(60)
""",
            encoding="utf-8",
        )
        fake_codex.chmod(fake_codex.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        job_dir = self.root / "sim-pub-only-job"
        worker_prompt = self.root / "worker-alive.txt"
        worker_prompt.write_text("alive worker\n", encoding="utf-8")
        orig_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{bin_dir}:{orig_path}"
        self.addCleanup(os.environ.__setitem__, "PATH", orig_path)

        started_raw = subprocess.check_output(
            [
                sys.executable,
                "-B",
                str(CODEX_JOB_SCRIPT),
                "start",
                str(job_dir),
                str(self.repo),
                str(worker_prompt),
                "-m",
                "fixture",
            ],
            text=True,
        )
        started = json.loads(started_raw)
        pub_pid = started["pid"]
        result_path = Path(started["result_path"])

        deadline = time.monotonic() + 5.0
        worker_pid = None
        while time.monotonic() < deadline:
            rec = LOOP.read_publisher_record(result_path)
            if rec is not None and rec.get("worker_pid") is not None:
                worker_pid = rec["worker_pid"]
                break
            time.sleep(0.05)
        self.assertIsNotNone(worker_pid, "worker_pid was not written to publisher.json")

        def cleanup_processes():
            for pid in (worker_pid, pub_pid):
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass

        self.addCleanup(cleanup_processes)

        handoff_path = self.write_handoff("SIM-PUB-ONLY", result_path=result_path, pid=pub_pid)
        run_dir = self.next_run_dir()
        stop_path = run_dir / "stop.json"

        def kill_publisher_only():
            time.sleep(0.2)
            try:
                os.kill(pub_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

        killer = threading.Thread(target=kill_publisher_only, daemon=True)

        def coordinator_runner(command, cwd, prompt_text, events_path, stderr_path):
            events_path.write_text(
                json.dumps({"type": "thread.started", "thread_id": "sid-pub-only"})
                + "\n"
                + json.dumps({"type": "turn.completed"})
                + "\n",
                encoding="utf-8",
            )
            stderr_path.write_text("", encoding="utf-8")
            stop_path.write_text(
                json.dumps(
                    {
                        "outcome": "wait_job",
                        "provider": "codex",
                        "handoff": str(handoff_path),
                        "result_path": str(result_path),
                        "pid": pub_pid,
                        "summary": "Waiting on job whose publisher will be killed",
                    }
                ),
                encoding="utf-8",
            )
            killer.start()
            return 0

        started_at = time.monotonic()
        result = LOOP.run_loop(
            repo=self.repo,
            prompt_text="Deliver SIM-PUB-ONLY",
            run_dir=run_dir,
            wait_seconds=60.0,
            max_wait_seconds=600.0,
            job_wait_timeout=3600.0,
            runner=coordinator_runner,
            job_poll_step=0.1,
            log_fn=lambda _msg: None,
        )
        elapsed = time.monotonic() - started_at
        killer.join(timeout=5)

        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(result["status"], "job_exited")
        self.assertLess(elapsed, 5.0)
        self.assertIn("publisher", result["reason"])
        self.assertIn(f"worker (pid={worker_pid}) is still running", result["reason"])
        state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["last_job_pid"], pub_pid)
        self.assertEqual(state["last_worker_pid"], worker_pid)
        self.assertEqual(state["last_worker_state"], "running")


if __name__ == "__main__":
    unittest.main()
