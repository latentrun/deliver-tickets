import importlib.util
import json
from pathlib import Path
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "deliver-loop.py"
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
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.run_dir = self.root / "run-dir"
        self.prompt = self.root / "prompt.md"
        self.prompt.write_text("Run $deliver-tickets for TICKET-1.\n", encoding="utf-8")

    def run_with_script(self, steps, *, wait=1200.0, max_wait=21600.0, job_timeout=7200.0, clock=None, flags=()):
        clock = clock or FakeClock()
        calls = []
        stop_path = self.run_dir / "stop.json"

        def runner(command, cwd, prompt_text, events_path, stderr_path):
            idx = len(calls)
            self.assertLess(idx, len(steps), f"Unexpected extra attempt {idx + 1}")
            calls.append({"command": command, "cwd": cwd, "prompt": prompt_text})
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
            run_dir=self.run_dir,
            wait_seconds=wait,
            max_wait_seconds=max_wait,
            job_wait_timeout=job_timeout,
            raw_codex_flags=flags,
            runner=runner,
            now_fn=clock.now,
            sleep_fn=clock.sleep,
            poll_step=30.0,
            job_poll_step=5.0,
            log_fn=lambda _msg: None,
        )
        return result, calls, clock

    def test_prepare_flags_translates_sandbox_and_add_dir_and_rejects_unsupported(self):
        exec_flags, resume_flags = LOOP.prepare_codex_flags(
            [
                "--",
                "-m",
                "gpt-6.2-sol",
                "-s",
                "danger-full-access",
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
                "-m",
                "gpt-6.2-sol",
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
                "-m",
                "gpt-6.2-sol",
                "-c",
                'sandbox_mode="danger-full-access"',
                "-c",
                'approval_policy="never"',
                "-c",
                'sandbox_workspace_write.writable_roots=["/tmp/a", "/tmp/b"]',
            ],
        )

        for bad in (
            ["-C", "/tmp"],
            ["--cd=/tmp"],
            ["-p", "work"],
            ["--approve-for-me"],
            ["--last"],
            ["--all"],
            ["--json"],
            ["-o", "out.txt"],
            ["resume", "abc"],
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    LOOP.prepare_codex_flags(bad)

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
                result, calls, _ = self.run_with_script([step])
                self.assertEqual(result["exit_code"], 1)
                self.assertEqual(len(calls), 1)

    def test_counterexample_429_in_summary_or_assistant_text_never_retries(self):
        # Case A: cli_ok without stop.json, summary mentions 429 Too Many Requests
        result_a, calls_a, clock_a = self.run_with_script(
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

        # Case B: !cli_ok, item output mentions 429, but CLI failure event has no quota error
        result_b, calls_b, clock_b = self.run_with_script(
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
        result, calls, clock = self.run_with_script(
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

    def test_counterexample_mid_turn_503_followed_by_session_invalid_stops_immediately(self):
        result, calls, clock = self.run_with_script(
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
        result, calls, _ = self.run_with_script(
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

    def test_counterexample_wait_job_preserves_session_and_resumes_when_result_appears(self):
        job_result = self.root / "job-1" / "result.json"
        job_result.parent.mkdir()
        clock = FakeClock()

        orig_sleep = clock.sleep

        def sleep_and_publish(seconds):
            orig_sleep(seconds)
            if not job_result.exists() and len(clock.sleeps) >= 2:
                job_result.write_text(json.dumps({"status": "completed"}), encoding="utf-8")

        clock.sleep = sleep_and_publish

        result, calls, _ = self.run_with_script(
            [
                {
                    "exit_code": 0,
                    "events": [
                        {"type": "thread.started", "thread_id": "sid-job"},
                        {"type": "turn.completed"},
                    ],
                    "stop": {
                        "outcome": "wait_job",
                        "result_path": str(job_result),
                        "summary": "Worker still running",
                    },
                },
                {
                    "exit_code": 0,
                    "events": [{"type": "turn.completed"}],
                    "stop": {"outcome": "done", "summary": "Read job result and accepted"},
                },
            ],
            clock=clock,
            job_timeout=60.0,
        )
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]["command"][:3], ["codex", "exec", "resume"])
        self.assertIn("sid-job", calls[1]["command"])
        self.assertIn(str(job_result), calls[1]["prompt"])

    def test_wait_job_timeout_stops_without_spawning_duplicate_worker(self):
        missing = self.root / "job-timeout" / "result.json"
        result, calls, clock = self.run_with_script(
            [
                {
                    "exit_code": 0,
                    "events": [
                        {"type": "thread.started", "thread_id": "sid-job"},
                        {"type": "turn.completed"},
                    ],
                    "stop": {
                        "outcome": "wait_job",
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
        result, calls, _ = self.run_with_script(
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

    def test_budget_blocks_503_overshoot_and_resets_transient_streak_on_quota(self):
        # max_wait = 130s, wait = 40s.
        # t=1000: quota (deadline=1130) -> sleep 40 -> t=1040
        # t=1040: 503 #1 (streak=1, delay=30, 1070 < 1130) -> sleep 30 -> t=1070
        # t=1070: quota (clears streak to 0, keeps deadline=1130, 1110 < 1130) -> sleep 40 -> t=1110
        # t=1110: 503 #2 (streak=1, delay=30, 1140 >= 1130) -> blocked BEFORE sleep -> exit 3!
        result, calls, clock = self.run_with_script(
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
        # 4 non-consecutive 503s separated by explicit quota hits should NOT trip the 3-consecutive limit.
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
        result, calls, _ = self.run_with_script(steps, wait=60.0, max_wait=3600.0)
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(len(calls), len(steps))

    def test_wakeup_past_budget_deadline_stops_before_launch(self):
        clock = FakeClock(start=1000.0)
        orig_sleep = clock.sleep

        def sleep_with_lid_close_jump(seconds):
            # Simulate macOS sleeping an extra 500s during the wait so wake time >= deadline
            orig_sleep(seconds + 500.0)

        clock.sleep = sleep_with_lid_close_jump

        result, calls, _ = self.run_with_script(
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
        result, calls, clock = self.run_with_script(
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
        self.assertTrue((self.run_dir / "attempts" / "001-stop.json").is_file())
        self.assertTrue((self.run_dir / "attempts" / "002-stop.json").is_file())
        self.assertFalse((self.run_dir / "stop.json").exists())
        self.assertEqual(self.run_dir.stat().st_mode & 0o077, 0)


if __name__ == "__main__":
    unittest.main()
