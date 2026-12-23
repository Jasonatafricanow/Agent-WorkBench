"""Phase A Host Runner observability tests (ADR-0008):
OS PID liveness, child process tree probe, zombie run reconciliation,
Claude/Codex live progress & redacted tail, Git live snapshot, env stripping,
and isolated agy settings.
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import bridge
import wake_runner


class HostLiveObservabilityTests(unittest.TestCase):
    def test_is_pid_alive_and_zombie_reconciliation_clears_phantom_busy(self):
        self.assertTrue(wake_runner._is_pid_alive(os.getpid()))
        # Spawn a tiny process and wait for exit so we have a guaranteed dead PID
        dead_proc = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_proc.wait(timeout=5)
        dead_pid = dead_proc.pid
        self.assertFalse(wake_runner._is_pid_alive(dead_pid))

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "outbox.sqlite"
            reports = []
            heartbeats = []

            def fake_call(cfg, agent, action, data):
                if action == "report":
                    reports.append((agent, data))
                    return {"executor_id": agent, "assignment_id": data["assignment_id"]}
                if action == "heartbeat":
                    heartbeats.append((agent, data))
                    return {"executor_id": agent, "control": {"action": "continue"}}
                return {}

            cfg = {
                "label": "test-host",
                "roots": [],
                "principals": {"claude": "claude", "agy": "agy"},
                "wake_runner": {
                    "enabled": True,
                    "agents": {
                        "claude": {"enabled": True, "exe": sys.executable, "max_concurrent": 2},
                        "agy": {"enabled": True, "exe": sys.executable, "max_concurrent": 1},
                    },
                },
            }
            with bridge.database(db_path) as db:
                wake_runner.ensure_tables(db)
                # Dead worker on claude, live worker (current process) on agy
                db.execute(
                    "INSERT INTO wake_runs"
                    "(assignment_id,agent,task_id,status,started_at,worker_pid) "
                    "VALUES(?,?,?,?,?,?)",
                    ("aid-dead", "claude", "t-dead", "running", "2026-12-23T00:00:00Z", dead_pid),
                )
                db.execute(
                    "INSERT INTO wake_runs"
                    "(assignment_id,agent,task_id,status,started_at,worker_pid) "
                    "VALUES(?,?,?,?,?,?)",
                    ("aid-live", "agy", "t-live", "running", "2026-12-23T00:00:00Z", os.getpid()),
                )
                db.commit()

                # bridge.send_heartbeats runs reconcile_zombie_runs BEFORE reporting busy/idle
                with mock.patch.object(bridge, "probe_deskflow_status", return_value=None):
                    bridge.send_heartbeats(cfg, db=db, call=fake_call)

                dead_row = db.execute(
                    "SELECT status, exit_code FROM wake_runs WHERE assignment_id='aid-dead'"
                ).fetchone()
                live_row = db.execute(
                    "SELECT status FROM wake_runs WHERE assignment_id='aid-live'"
                ).fetchone()
                self.assertEqual(dead_row["status"], "dead_unexpected")
                self.assertEqual(dead_row["exit_code"], -9)
                self.assertEqual(live_row["status"], "running")

            # Fallback dead_unexpected report sent for claude; claude=idle, agy=busy!
            self.assertEqual(len(reports), 1)
            self.assertEqual(reports[0][0], "claude")
            self.assertEqual(reports[0][1]["stop_reason"], "dead_unexpected")
            hb_by_agent = dict(heartbeats)
            self.assertEqual(hb_by_agent["claude"]["status"], "idle")
            self.assertEqual(hb_by_agent["claude"]["active_slots"], 0)
            self.assertEqual(hb_by_agent["claude"]["max_concurrent_runs"], 2)
            self.assertEqual(hb_by_agent["agy"]["status"], "busy")
            self.assertEqual(hb_by_agent["agy"]["active_slots"], 1)

    def test_probe_child_tree_detects_real_spawned_subcommand(self):
        # Pass a shell command string so cmd.exe (/c) and POSIX (/bin/sh -c) keep -c args intact.
        inner_cmd = f'"{sys.executable}" -c "import time; time.sleep(6)"'
        code = (
            "import subprocess, time; "
            f"p = subprocess.Popen({inner_cmd!r}, shell=True); "
            "time.sleep(6); p.terminate()"
        )
        popen_kw = {"start_new_session": True} if os.name != "nt" else {}
        parent = subprocess.Popen([sys.executable, "-c", code], **popen_kw)
        try:
            detected = False
            child_cmd = ""
            for _ in range(25):
                sub_active, cpid, cmdline = wake_runner._probe_child_tree(parent.pid)
                if sub_active and cpid:
                    detected = True
                    child_cmd = cmdline
                    break
                time.sleep(0.1)
            self.assertTrue(detected, "expected _probe_child_tree to detect real child process")
            self.assertTrue(bool(child_cmd))
        finally:
            wake_runner._terminate_process(parent)

    def test_claude_and_codex_live_progress_and_tail_redaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            started = time.time() - 2.0

            # 1. Claude transcript + stream-json log with secret
            cl_proj = root / ".claude" / "projects" / "demo"
            cl_proj.mkdir(parents=True)
            sid = "11111111-2222-3333-4444-555555555555"
            (cl_proj / f"{sid}.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "type": "assistant",
                                "message": {
                                    "usage": {
                                        "input_tokens": 12000,
                                        "cache_read_input_tokens": 3000,
                                        "output_tokens": 400,
                                        "context_window": 200000,
                                    },
                                    "content": [
                                        {
                                            "type": "tool_use",
                                            "name": "TodoWrite",
                                            "input": {
                                                "todos": [
                                                    {
                                                        "content": "Run Phase A tests",
                                                        "status": "in_progress",
                                                    }
                                                ]
                                            },
                                        },
                                        {
                                            "type": "tool_use",
                                            "name": "Bash",
                                            "input": {"command": "pytest -q"},
                                        },
                                    ],
                                },
                            }
                        ),
                        json.dumps(
                            {
                                "type": "assistant",
                                "message": {
                                    "content": [
                                        {
                                            "type": "tool_use",
                                            "name": "Bash",
                                            "input": {"command": "pytest -q"},
                                        }
                                    ]
                                },
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            cl_log = root / "claude.log"
            cl_log.write_text(
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "content": [
                                {"type": "text", "text": "Testing Bearer secret-token-99999999"}
                            ]
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            tel_cl, _, _ = wake_runner._inspect_run_progress(
                "claude",
                cl_log,
                started,
                {"cli": "claude", "session_id": sid},
                home=root,
            )
            self.assertGreaterEqual(tel_cl["step_count"], 2)
            self.assertEqual(tel_cl["focus"], "Run Phase A tests")
            self.assertEqual(tel_cl["repeat_count"], 2)
            self.assertIn("Bash", tel_cl["recent_steps"])
            self.assertEqual(tel_cl["context_tokens"], 15000)
            self.assertIn("[REDACTED]", tel_cl["live_tail"])
            self.assertNotIn("secret-token-99999999", tel_cl["live_tail"])

            # 2. Codex rollout jsonl
            cx_dir = root / ".codex" / "sessions" / "2026" / "12" / "23"
            cx_dir.mkdir(parents=True)
            (cx_dir / "rollout-demo.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "type": "event_msg",
                                "payload": {
                                    "type": "item_completed",
                                    "item": {
                                        "type": "AgentMessage",
                                        "content": [{"text": "Fixing migration 0032"}],
                                    },
                                },
                            }
                        ),
                        json.dumps(
                            {
                                "type": "event_msg",
                                "payload": {
                                    "type": "item_completed",
                                    "item": {
                                        "type": "CommandExecution",
                                        "command": "py -m unittest",
                                        "exit_code": 0,
                                    },
                                },
                            }
                        ),
                        json.dumps(
                            {
                                "type": "event_msg",
                                "payload": {
                                    "type": "item_completed",
                                    "item": {
                                        "type": "FileChange",
                                        "changes": [{"path": "src/workdesk/executors.py"}],
                                    },
                                },
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            cx_log = root / "codex.log"
            cx_log.write_text("codex step ok\n", encoding="utf-8")

            tel_cx, _, _ = wake_runner._inspect_run_progress(
                "codex",
                cx_log,
                started,
                {"cli": "codex"},
                home=root,
            )
            self.assertGreaterEqual(tel_cx["step_count"], 3)
            self.assertEqual(tel_cx["focus"], "Fixing migration 0032")
            self.assertIn("FileChange", tel_cx["recent_steps"])
            self.assertIn("executors.py", tel_cx["last_action"])

    def test_codex_concurrent_rollouts_isolated_by_cwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            started = time.time() - 2.0
            cx_dir = root / ".codex" / "sessions" / "2026" / "12" / "23"
            cx_dir.mkdir(parents=True)
            wt_a = str((root / "wt-a").resolve())
            wt_b = str((root / "wt-b").resolve())
            r_a = cx_dir / "rollout-a.jsonl"
            r_b = cx_dir / "rollout-b.jsonl"
            r_a.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "session_meta", "payload": {"cwd": wt_a}}),
                        json.dumps(
                            {
                                "payload": {
                                    "item": {"type": "CommandExecution", "command": "pytest a"}
                                }
                            }
                        ),
                        json.dumps(
                            {
                                "payload": {
                                    "info": {
                                        "last_token_usage": {"total_tokens": 1111},
                                        "model_context_window": 200000,
                                    }
                                }
                            }
                        ),
                    ]
                ),
                encoding="utf-8",
            )
            r_b.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "session_meta", "payload": {"cwd": wt_b}}),
                        json.dumps(
                            {
                                "payload": {
                                    "item": {"type": "CommandExecution", "command": "pytest b"}
                                }
                            }
                        ),
                        json.dumps(
                            {
                                "payload": {
                                    "info": {
                                        "last_token_usage": {"total_tokens": 9999},
                                        "model_context_window": 200000,
                                    }
                                }
                            }
                        ),
                    ]
                ),
                encoding="utf-8",
            )
            os.utime(r_a, (started + 1, started + 1))
            os.utime(r_b, (started + 5, started + 5))

            res_a = wake_runner._parse_codex_live_progress(started, cwd=wt_a, home=root)
            res_b = wake_runner._parse_codex_live_progress(started, cwd=wt_b, home=root)
            res_c = wake_runner._parse_codex_live_progress(
                started, cwd=str((root / "wt-other").resolve()), home=root
            )
            self.assertIn("pytest a", res_a["last_action"])
            self.assertIn("pytest b", res_b["last_action"])
            self.assertEqual(res_c, {})

            # _extract_cli_context_usage must also stay isolated per cwd/transcript_path
            ctx_a = wake_runner._extract_cli_context_usage(
                "codex", started, cwd=wt_a, home=root
            )
            ctx_b = wake_runner._extract_cli_context_usage(
                "codex", started, cwd=wt_b, home=root
            )
            self.assertEqual(ctx_a.get("context_tokens"), 1111)
            self.assertEqual(ctx_b.get("context_tokens"), 9999)

            # POSIX _signal_posix_group_if_isolated must NEVER killpg caller's own PGID
            with (
                mock.patch.object(wake_runner.os, "name", "posix"),
                mock.patch.object(wake_runner.os, "getpgid", return_value=4242, create=True),
                mock.patch.object(wake_runner.os, "getpgrp", return_value=4242, create=True),
                mock.patch.object(wake_runner.os, "killpg", create=True) as mock_killpg,
            ):
                self.assertFalse(wake_runner._signal_posix_group_if_isolated(999, 15))
                mock_killpg.assert_not_called()

    def test_git_live_snapshot_on_real_temp_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "sample"
            repo.mkdir()
            kw = dict(
                cwd=str(repo), check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            subprocess.run(["git", "init", "-b", "wb/t-demo"], **kw)
            subprocess.run(["git", "config", "user.email", "test@example.com"], **kw)
            subprocess.run(["git", "config", "user.name", "Tester"], **kw)
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], **kw)
            subprocess.run(["git", "commit", "-m", "init"], **kw)
            base_sha = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=str(repo), text=True
            ).strip()
            (repo / "app.py").write_text("x = 1\ny = 2\n", encoding="utf-8")

            snap = wake_runner._git_live_snapshot(str(repo), base_sha=base_sha)
            self.assertEqual(snap["branch_name"], "wb/t-demo")
            self.assertTrue(len(snap["head_sha"]) >= 7)
            self.assertEqual(snap["dirty_count"], 1)
            self.assertIn("+1/-0", snap["diff_summary"])

            # After git commit inside worktree, diff_summary stays non-empty against base_sha
            subprocess.run(["git", "add", "app.py"], **kw)
            subprocess.run(["git", "commit", "-m", "commit work"], **kw)
            snap_post = wake_runner._git_live_snapshot(str(repo), base_sha=base_sha)
            self.assertEqual(snap_post["dirty_count"], 0)
            self.assertIn("+1/-0", snap_post["diff_summary"])

    def test_child_env_strips_paid_api_keys_and_isolates_concurrent_agy_settings(self):
        with mock.patch.dict(
            os.environ,
            {
                "OPENAI_API_KEY": "sk-paid-1",
                "ANTHROPIC_API_KEY": "sk-ant-1",
                "GEMINI_API_KEY": "AIza-paid-1",
                "WORKBENCH_HOST_TOKEN": "host-secret",
                "CUSTOM_SAFE_VAR": "keep-me",
            },
            clear=False,
        ):
            env = wake_runner._build_child_env(
                {}, assignment_id="aid-1", task_id="t-1", is_review=True
            )
            self.assertNotIn("OPENAI_API_KEY", env)
            self.assertNotIn("ANTHROPIC_API_KEY", env)
            self.assertNotIn("GEMINI_API_KEY", env)
            self.assertNotIn("WORKBENCH_HOST_TOKEN", env)
            self.assertEqual(env["CUSTOM_SAFE_VAR"], "keep-me")
            self.assertEqual(env["WORKBENCH_READONLY"], "1")

            env_allow = wake_runner._build_child_env(
                {"passthrough_env": ["OPENAI_API_KEY"]}, assignment_id="aid-2", task_id="t-2"
            )
            self.assertEqual(env_allow["OPENAI_API_KEY"], "sk-paid-1")

        with tempfile.TemporaryDirectory() as tmp:
            st = Path(tmp)
            with mock.patch.object(wake_runner, "state_dir", return_value=st):
                cmd1, _, _ = wake_runner.build_command(
                    "agy", "agy.exe", "p1", {"roots": []}, {"assignment_id": "aid-one"}, {}
                )
                cmd2, _, _ = wake_runner.build_command(
                    "agy", "agy.exe", "p2", {"roots": []}, {"assignment_id": "aid-two"}, {}
                )
                s1 = cmd1[cmd1.index("--settings") + 1]
                s2 = cmd2[cmd2.index("--settings") + 1]
                self.assertNotEqual(s1, s2)
                self.assertTrue(Path(s1).is_file())
                self.assertTrue(Path(s2).is_file())
                # Simulated WinError 32 on shared mirror must not fail per-run build_command
                with mock.patch("os.replace", side_effect=PermissionError("WinError 32")):
                    cmd3, _, _ = wake_runner.build_command(
                        "agy", "agy.exe", "p3", {"roots": []}, {"assignment_id": "aid-three"}, {}
                    )
                s3 = cmd3[cmd3.index("--settings") + 1]
                self.assertTrue(Path(s3).is_file())
                # Wrap-up command also isolates per assignment_id and scopes cwd reads
                wt_cwd = str(st / "custom-wt")
                wcmd, _ = wake_runner.build_wrapup_command(
                    "agy", "agy.exe", "wrap", {"roots": []}, {"assignment_id": "aid-w1"},
                    {}, wt_cwd, 60,
                )
                ws = wcmd[wcmd.index("--settings") + 1]
                self.assertIn("run-settings", ws)
                wdoc = json.loads(Path(ws).read_text(encoding="utf-8"))
                self.assertIn(f"read_file({wt_cwd})", wdoc["permissions"]["allow"])


if __name__ == "__main__":
    unittest.main()
