"""Unit tests for wake_runner prompt building, command construction, and standing-card exclusion."""
import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import wake_runner


class WakeRunnerTests(unittest.TestCase):
    def test_build_prompt_includes_checkpoint_and_protocol(self):
        job = {
            "assignment_id": "wake-test-1",
            "task_id": "task-test-1",
            "title": "修复代理配置",
            "project_title": "Agent-WorkBench",
            "priority": 1,
            "goal": "确保远程访问正常",
            "next_action": "检查 config.js 并验证",
            "latest_checkpoint": {
                "author_id": "codex",
                "next_action": "补充单测并结单",
                "completed_steps": ["已定位原因"],
                "unverified": ["远端测试"],
                "blockers": [],
            },
        }
        prompt = wake_runner.build_prompt("agy", job, {"roots": ["/tmp/proj"]})
        self.assertIn("wake-test-1", prompt)
        self.assertIn("补充单测并结单", prompt)
        self.assertIn("已定位原因", prompt)
        self.assertIn("final=True", prompt)

    def test_dispatch_skips_standing_progress_card_and_dispatches_real_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = {
                "principals": {"agy": "device-1-agy"},
                "assignments": {"agy": "wake-standing"},
                "wake_runner": {"enabled": True, "agents": {"agy": {"enabled": True}}},
                "roots": [tmp],
            }
            fake_inbox = {
                "assignments": [
                    {"assignment_id": "wake-standing", "task_id": "t0", "status": "pending", "title": "开发进度"},
                    {"assignment_id": "wake-real", "task_id": "t1", "status": "pending", "title": "真实业务派单"},
                ]
            }
            with mock.patch.object(wake_runner, "state_dir", return_value=tmp_path), \
                 mock.patch.object(wake_runner, "spawn_async") as sp:
                res = wake_runner.dispatch_pending(cfg, call=lambda c, a, act, d: fake_inbox, sync=False)
            self.assertEqual(len(res), 1)
            self.assertEqual(res[0]["assignment_id"], "wake-real")
            sp.assert_called_once_with("agy", "wake-real")

    def test_build_prompt_renders_resume_context_and_discover_repos(self):
        import sources
        job = {
            "assignment_id": "wake-res-1",
            "task_id": "task-res-1",
            "title": "部署升级",
            "resume_context": {
                "latest_approval": {"id": "apr-1", "status": "approved", "request_summary": "重建生产容器", "decided_at": "2026-12-03T01:00:00Z"},
                "latest_human_response": {"title": "确认口径", "status": "completed", "responder_id": "gao", "response": {"reply": "按工作日"}},
                "latest_rework": {"actor_id": "owner", "kind": "rework_requested", "reason": "补充单测"},
                "deliverables": [{"id": "dlv-1", "title": "部署包", "revision": 1, "status": "REVIEW_REQUIRED", "artifact_ref": "pkg.fpk"}],
            },
        }
        prompt = wake_runner.build_prompt("agy", job, {"roots": []})
        self.assertIn("approved", prompt)
        self.assertIn("按工作日", prompt)
        self.assertIn("补充单测", prompt)
        self.assertIn("dlv-1", prompt)
        self.assertIn("submit_deliverable", prompt)
        self.assertIn("ask_human", prompt)
        self.assertIn("request_approval", prompt)

        with tempfile.TemporaryDirectory() as tmp:
            fake_repo = Path(tmp) / "demo-repo"
            (fake_repo / ".git").mkdir(parents=True)
            repos = sources.discover_repos([tmp])
            self.assertEqual([r["name"] for r in repos], ["demo-repo"])

    def test_claude_mode_normalization_and_windows_cmd_shim(self):
        self.assertEqual(wake_runner._normalize_claude_mode("accept-edits"), "acceptEdits")
        self.assertEqual(wake_runner._normalize_claude_mode("bypass-permissions"), "bypassPermissions")
        self.assertEqual(wake_runner._normalize_claude_mode(""), "acceptEdits")

        cmd, _, _ = wake_runner.build_command(
            "claude", "/usr/bin/claude", "hello", {"roots": []}, {}, {"mode": "accept-edits"}
        )
        self.assertIn("acceptEdits", cmd)
        self.assertNotIn("accept-edits", cmd)
        # headless claude cannot ask: workbench MCP and commands are pre-allowed, never a blanket bypass
        self.assertIn("mcp__workbench-dev", cmd)
        self.assertIn("Bash", cmd)
        self.assertNotIn("bypassPermissions", cmd)
        with tempfile.TemporaryDirectory() as root:
            cmd, _, _ = wake_runner.build_command("claude", "/usr/bin/claude", "hi", {"roots": [root]}, {}, {})
            self.assertEqual([cmd[i + 1] for i, t in enumerate(cmd[:-1]) if t == "--add-dir"], [str(Path(root))])

        with tempfile.TemporaryDirectory() as tmp:
            shim_dir = Path(tmp)
            js_dir = shim_dir / "node_modules/@openai/codex/bin"
            js_dir.mkdir(parents=True)
            js_file = js_dir / "codex.js"
            js_file.write_text("console.log('ok');", encoding="utf-8")
            node_exe = shim_dir / "node.exe"
            node_exe.write_text("", encoding="utf-8")
            shim = shim_dir / "codex.cmd"
            shim.write_text('@ECHO off\r\n"%dp0%\\node_modules\\@openai\\codex\\bin\\codex.js" %*\r\n', encoding="utf-8")
            with mock.patch.object(wake_runner.os, "name", "nt"):
                wrapped = wake_runner._wrap_windows_cmd([str(shim), "exec", "--full-auto", "prompt\nline2"])
            self.assertEqual(wrapped[0], str(node_exe))
            self.assertEqual(wrapped[1], str(js_file))
            self.assertEqual(wrapped[-1], "prompt\nline2")

    def test_claude_rewake_of_same_task_resumes_its_conversation(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, state, root = Path(tmp) / "home", Path(tmp) / "state", Path(tmp) / "proj"
            state.mkdir(); root.mkdir()
            job = {"task_id": "t-1"}
            with mock.patch.object(wake_runner, "state_dir", return_value=state), \
                 mock.patch.object(wake_runner.Path, "home", return_value=home):
                first, cwd1, _ = wake_runner.build_command("claude", "/c", "p", {"roots": [str(root)]}, job, {})
                sid = first[first.index("--session-id") + 1]
                # no transcript yet (the Run died before writing one): start fresh again
                again, _, _ = wake_runner.build_command("claude", "/c", "p", {"roots": [str(root)]}, job, {})
                self.assertIn("--session-id", again)
                sid = again[again.index("--session-id") + 1]
                (home / ".claude/projects/C--proj").mkdir(parents=True)
                (home / f".claude/projects/C--proj/{sid}.jsonl").write_text("{}", encoding="utf-8")
                resumed, cwd2, _ = wake_runner.build_command("claude", "/c", "p", {"roots": [str(root)]}, job, {})
                other, _, _ = wake_runner.build_command("claude", "/c", "p", {"roots": [str(root)]}, {"task_id": "t-2"}, {})
            self.assertEqual(resumed[resumed.index("--resume") + 1], sid)
            self.assertEqual(cwd2, cwd1)
            self.assertNotIn("--resume", other)

    def test_execute_assignment_fallback_passes_failed_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_exe = tmp_path / "fake_agy.exe"
            fake_exe.write_text("", encoding="utf-8")
            cfg = {
                "principals": {"agy": "dev-agy"},
                "assignments": {"agy": "wake-stand"},
                "wake_runner": {"enabled": True, "agents": {"agy": {"enabled": True, "exe": str(fake_exe)}}},
                "roots": [tmp],
            }
            calls = []

            def fake_call(c, agent, action, payload):
                calls.append((action, payload))
                if action == "inbox":
                    return {"assignments": [{"assignment_id": "wake-job-9", "task_id": "t9", "status": "pending", "title": "测试任务"}]}
                return {"ok": True}

            fake_proc = mock.Mock(returncode=1, stdout="partial out", stderr="boom")
            with mock.patch.object(wake_runner, "state_dir", return_value=tmp_path), \
                 mock.patch.object(wake_runner, "settings", return_value=cfg), \
                 mock.patch.object(wake_runner.subprocess, "run", return_value=fake_proc):
                res = wake_runner.execute_assignment("agy", "wake-job-9", call=fake_call)
            self.assertEqual(res["status"], "reported_fallback")
            reports = [p for act, p in calls if act == "report"]
            self.assertEqual(len(reports), 1)
            self.assertIs(reports[0]["final"], False)
            self.assertIs(reports[0]["failed"], True)
            self.assertEqual(reports[0]["exit_code"], 1)
            self.assertIn("boom", reports[0]["error_summary"])
            self.assertTrue(reports[0]["idempotency_key"].startswith("wakerun-fail-"))

    @unittest.skipUnless(importlib.util.find_spec("mcp") is not None, "mcp package not installed")
    def test_agent_mcp_exposes_memory_tools(self):
        import agent_mcp
        cfg = {
            "principals": {"agy": "dev-agy"},
            "assignments": {"agy": "wake-stand"},
        }
        with mock.patch.object(agent_mcp, "settings", return_value=cfg):
            mcp_srv = agent_mcp.server("agy")
        prompt = wake_runner.build_prompt("agy", {"assignment_id": "w1", "task_id": "t1", "title": "t"}, {"roots": []})
        self.assertIn("work_memory_search", prompt)
        self.assertIn("work_memory_write", prompt)
        self.assertIsNotNone(mcp_srv)
        import bridge
        for act in ("memory_search", "memory_write"):
            self.assertIn(act, bridge.ALLOWED_ACTIONS)
            self.assertIn(act, bridge.REMOTE_EXECUTOR)

    def test_agy_headless_allows_command_and_scopes_matched_repo(self):
        import json
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_path = tmp_path / "state"
            state_path.mkdir()
            roots_dir = tmp_path / "projects"
            repo_a = roots_dir / "Agent-WorkBench"
            repo_b = roots_dir / "OtherRepo"
            (repo_a / ".git").mkdir(parents=True)
            (repo_b / ".git").mkdir(parents=True)

            job = {
                "assignment_id": "w-agy-1",
                "task_id": "t-agy-1",
                "title": "拉取 Agent-WorkBench 最新分支并运行测试",
                "goal": "",
                "next_action": "git fetch origin",
            }
            with mock.patch.object(wake_runner, "state_dir", return_value=state_path):
                cmd, cwd, _ = wake_runner.build_command(
                    "agy", "C:/agy.exe", "prompt", {"roots": [str(roots_dir)]}, job, {}
                )
            self.assertEqual(cwd, str(repo_a))
            settings_doc = json.loads((state_path / "agy-wake-settings.json").read_text(encoding="utf-8"))
            self.assertIs(settings_doc["enableTerminalSandbox"], False)
            self.assertIn("command(*)", settings_doc["permissions"]["allow"])
            self.assertIn(f"write_file({roots_dir})", settings_doc["permissions"]["allow"])
            self.assertIn(f"read_file({state_path})", settings_doc["permissions"]["allow"])
            self.assertIn("read_file(*.dpapi)", settings_doc["permissions"]["deny"])
            self.assertNotIn("write_file(*)", settings_doc["permissions"]["allow"])
            self.assertNotIn(f"write_file({state_path})", settings_doc["permissions"]["allow"])
            add_dirs = [cmd[i + 1] for i, tok in enumerate(cmd[:-1]) if tok == "--add-dir"]
            self.assertEqual(add_dirs, [str(repo_a)])

    def test_claude_isolates_mcp_config_and_locks_model(self):
        import json
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / "agent_mcp.py").write_text("# stub", encoding="utf-8")
            with mock.patch.object(wake_runner, "state_dir", return_value=state):
                cmd, _, _ = wake_runner.build_command(
                    "claude", "/usr/bin/claude", "hi", {"roots": []}, {}, {"model": "claude-opus-5-5"}
                )
            self.assertIn("--model", cmd)
            self.assertEqual(cmd[cmd.index("--model") + 1], "claude-opus-5-5")
            self.assertIn("--strict-mcp-config", cmd)
            mcp_path = Path(cmd[cmd.index("--mcp-config") + 1])
            doc = json.loads(mcp_path.read_text(encoding="utf-8"))
            self.assertEqual(list(doc["mcpServers"].keys()), ["workbench-dev"])
            self.assertFalse(doc["mcpServers"]["workbench-dev"]["command"].lower().endswith("pythonw.exe"))

    def test_wrap_windows_cmd_safe_on_linux_with_mocked_nt(self):
        with tempfile.TemporaryDirectory() as tmp:
            shim_dir = Path(tmp)
            js_dir = shim_dir / "node_modules/@openai/codex/bin"
            js_dir.mkdir(parents=True)
            js_file = js_dir / "codex.js"
            js_file.write_text("console.log('ok');", encoding="utf-8")
            node_exe = shim_dir / "node.exe"
            node_exe.write_text("", encoding="utf-8")
            shim = shim_dir / "codex.cmd"
            shim.write_text('@ECHO off\r\n"%dp0%\\node_modules\\@openai\\codex\\bin\\codex.js" %*\r\n', encoding="utf-8")
            import wake_probes

            with (
                mock.patch.object(wake_runner.os, "name", "nt"),
                mock.patch.object(wake_runner.sys, "platform", "linux"),
                mock.patch.object(
                    wake_runner, "Path", side_effect=NotImplementedError("WindowsPath on Linux")
                ),
                mock.patch.object(
                    wake_probes, "Path", side_effect=NotImplementedError("WindowsPath on Linux")
                ),
            ):
                # Existing shim on disk still resolves to sibling node.exe + script without touching Path()
                resolved = wake_runner._wrap_windows_cmd([str(shim), "exec", "hi"])
                self.assertEqual(resolved, [str(node_exe), str(js_file), "exec", "hi"])
                # Non-existent shim falls back cleanly to cmd.exe
                wrapped = wake_runner._wrap_windows_cmd([r"C:\Users\dev\AppData\Roaming\npm\claude.cmd", "-p", "hi"])
                self.assertEqual(wrapped[1:4], ["/d", "/c", r"C:\Users\dev\AppData\Roaming\npm\claude.cmd"])
                untouched = wake_runner._wrap_windows_cmd([r"C:\Program Files\claude.exe", "-p", "hi"])
                self.assertEqual(untouched, [r"C:\Program Files\claude.exe", "-p", "hi"])

    def test_compute_time_budget_and_wrapup_command_is_read_only(self):
        import json
        soft, grace, total = wake_runner.compute_time_budget({"wake_runner": {"timeout_seconds": 3600}}, {})
        self.assertEqual((soft, grace, total), (3420, 180, 3600))
        soft2, grace2, total2 = wake_runner.compute_time_budget(
            {"wake_runner": {"timeout_seconds": 3600}}, {"grace_seconds": 300}
        )
        self.assertEqual((soft2, grace2, total2), (3300, 300, 3600))

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state = tmp_path / "state"
            state.mkdir()
            root = tmp_path / "proj"
            root.mkdir()
            with mock.patch.object(wake_runner, "state_dir", return_value=state):
                cmd, cwd = wake_runner.build_wrapup_command(
                    "agy", "C:/agy.exe", "wrap up now", {"roots": [str(root)]},
                    {"assignment_id": "w1", "task_id": "t1"}, {}, str(root), 180, session_id="conv-123"
                )
            self.assertEqual(cwd, str(root))
            self.assertIn("--resume", cmd)
            self.assertEqual(cmd[cmd.index("--resume") + 1], "conv-123")
            self.assertEqual(cmd[cmd.index("--print-timeout") + 1], "210s")
            wrap_cfg = json.loads((state / "agy-wrapup-settings.json").read_text(encoding="utf-8"))
            allow = wrap_cfg["permissions"]["allow"]
            self.assertIn("mcp(workbench-dev/*)", allow)
            self.assertFalse(any(a.startswith("command(") or a.startswith("write_file(") for a in allow))

            with mock.patch.object(wake_runner, "state_dir", return_value=state):
                cl_cmd, _ = wake_runner.build_wrapup_command(
                    "claude", "/usr/bin/claude", "wrap up now", {"roots": [str(root)]},
                    {"assignment_id": "w1", "task_id": "t1"}, {}, str(root), 120
                )
            self.assertIn("mcp__workbench-dev", cl_cmd)
            self.assertNotIn("Bash", cl_cmd)
            self.assertNotIn("Edit", cl_cmd)
            self.assertNotIn("Write", cl_cmd)

    def test_monitored_process_handles_coordinator_wrap_up_kill_and_local_loop(self):
        import sys
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = {
                "principals": {"agy": "dev-agy"},
                "assignments": {"agy": "wake-stand"},
                "wake_runner": {"enabled": True, "agents": {"agy": {"enabled": True, "exe": sys.executable}}},
                "roots": [tmp],
            }
            sleep_cmd = [sys.executable, "-c", "import time; time.sleep(30)"]

            # 1. Coordinator wrap_up -> acknowledges control and requests wrap_up grace turn
            acks = []
            def call_wrap(c, a, act, payload):
                if act == "heartbeat":
                    if payload.get("ack_control_assignment_id"):
                        acks.append(payload["ack_control_assignment_id"])
                        return {"control": {"action": "continue"}}
                    return {"control": {"action": "wrap_up", "reason": "patrol_loop"}}
                return {"ok": True}

            res_wrap = wake_runner._run_monitored_process(
                sleep_cmd, tmp, wake_runner.os.environ.copy(), tmp_path / "wrap.log",
                agent="agy", assignment_id="w-wrap", task_id="t-wrap",
                config=cfg, call=call_wrap,
                soft_timeout_s=30, grace_seconds=15, poll_interval_s=0.1,
            )
            self.assertEqual(res_wrap["stop_reason"], "coordinator_wrap_up:patrol_loop")
            self.assertTrue(res_wrap["allow_wrap_up"])
            self.assertEqual(acks, ["w-wrap"])

            # 2. Coordinator kill -> acknowledges control and skips wrap_up
            kill_acks = []
            def call_kill(c, a, act, payload):
                if act == "heartbeat":
                    if payload.get("ack_control_assignment_id"):
                        kill_acks.append(payload["ack_control_assignment_id"])
                        return {"control": {"action": "continue"}}
                    return {"control": {"action": "kill", "reason": "runaway"}}
                return {"ok": True}

            res_kill = wake_runner._run_monitored_process(
                sleep_cmd, tmp, wake_runner.os.environ.copy(), tmp_path / "kill.log",
                agent="agy", assignment_id="w-kill", task_id="t-kill",
                config=cfg, call=call_kill,
                soft_timeout_s=30, grace_seconds=15, poll_interval_s=0.1,
            )
            self.assertEqual(res_kill["stop_reason"], "coordinator_kill:runaway")
            self.assertFalse(res_kill["allow_wrap_up"])
            self.assertEqual(kill_acks, ["w-kill"])

            # 3. Local loop watchdog -> repeat_count >= 5 triggers wrap_up without server intervention
            def fake_inspector(agent, log_path, started_epoch, prev_state):
                return (
                    {"elapsed_seconds": 60, "step_count": 6, "idle_seconds": 5, "repeat_count": 5, "subproc_active": False},
                    prev_state,
                    "conv-loop-1",
                )

            res_loop = wake_runner._run_monitored_process(
                sleep_cmd, tmp, wake_runner.os.environ.copy(), tmp_path / "loop.log",
                agent="agy", assignment_id="w-loop", task_id="t-loop",
                config=cfg, call=lambda c, a, act, p: {"control": {"action": "continue"}},
                soft_timeout_s=30, grace_seconds=15, poll_interval_s=0.1,
                loop_repeat_threshold=5, progress_inspector=fake_inspector,
            )
            self.assertEqual(res_loop["stop_reason"], "local_loop_detected:repeat=5")
            self.assertTrue(res_loop["allow_wrap_up"])
            self.assertEqual(res_loop["session_id"], "conv-loop-1")

    def test_discover_agy_session_matches_assignment_and_ignores_newer_unrelated_sessions(self):
        import json
        import os
        import time
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            brain = home / ".gemini" / "antigravity-cli" / "brain"
            now = time.time()

            # Target WorkBench session created first
            target_dir = brain / "3cbfa1d5-target" / ".system_generated" / "logs"
            target_dir.mkdir(parents=True)
            target_tr = target_dir / "transcript.jsonl"
            target_tr.write_text(
                json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "Assignment ID: wake-target-123"}) + "\n",
                encoding="utf-8",
            )
            os.utime(target_tr, (now + 10, now + 10))

            # Newer unrelated concurrent mrmem-eval session
            other_dir = brain / "c32346d4-other" / ".system_generated" / "logs"
            other_dir.mkdir(parents=True)
            other_tr = other_dir / "transcript.jsonl"
            other_tr.write_text(
                json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "pure text LLM endpoint mrmem-eval"}) + "\n",
                encoding="utf-8",
            )
            os.utime(other_tr, (now + 30, now + 30))

            with mock.patch.object(wake_runner.Path, "home", return_value=home):
                sid, tr = wake_runner._discover_agy_session(now, assignment_id="wake-target-123")
                self.assertEqual(sid, "3cbfa1d5-target")
                self.assertEqual(tr, target_tr)

                # Must NOT bind an unrelated session when target hasn't written transcript yet
                sid_missing, tr_missing = wake_runner._discover_agy_session(now, assignment_id="wake-not-started-yet")
                self.assertIsNone(sid_missing)
                self.assertIsNone(tr_missing)

    def test_inspect_run_progress_hashes_full_args_for_loop_detection(self):
        import json
        import time
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            tr_dir = home / ".gemini" / "antigravity-cli" / "brain" / "sess-ssh" / ".system_generated" / "logs"
            tr_dir.mkdir(parents=True)
            tr_path = tr_dir / "transcript.jsonl"
            long_prefix = 'ssh -i "$env:USERPROFILE\\.ssh\\deploy_key" -o BatchMode=yes -o ConnectTimeout=5 dev@198.51.100.10 '
            records = [
                {"step_index": 0, "type": "USER_INPUT", "content": "Assignment ID: wake-ssh-1"},
            ]
            # 6 distinct commands sharing a >120-char identical prefix -> repeat_count must stay 0
            for i in range(6):
                records.append({
                    "step_index": i + 1,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [{"name": "run_command", "args": {"BypassSandbox": "true", "CommandLine": long_prefix + f"cmd_{i}"}}],
                })
            tr_path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

            with mock.patch.object(wake_runner.Path, "home", return_value=home):
                tel, st, sid = wake_runner._inspect_run_progress(
                    "agy", Path(tmp) / "run.log", time.time() - 10, {"assignment_id": "wake-ssh-1"}
                )
            self.assertEqual(sid, "sess-ssh")
            self.assertEqual(tel["repeat_count"], 0)
            self.assertEqual(tel["step_count"], 7)

            # Now append 5 truly identical calls -> repeat_count must reach 5
            for j in range(5):
                records.append({
                    "step_index": 7 + j,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [{"name": "run_command", "args": {"BypassSandbox": "true", "CommandLine": long_prefix + "same_cmd"}}],
                })
            tr_path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
            with mock.patch.object(wake_runner.Path, "home", return_value=home):
                tel2, _, _ = wake_runner._inspect_run_progress("agy", Path(tmp) / "run.log", time.time() - 10, st)
            self.assertEqual(tel2["repeat_count"], 5)

    def test_extract_error_summary_prioritizes_errors_across_main_and_wrapup_and_redacts_secrets(self):
        main_out = (
            "step 1 ok\n"
            "error: Eligibility check failed: Post \"https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist\": EOF\n"
            "Authorization: Bearer sk-secret-token-1234567890abcdef\n"
            "closing output"
        )
        wrap_out = "--- [wake_runner] entering wrap_up grace turn ---\nsave_checkpoint ok\ndone."
        summary = wake_runner._extract_error_summary(main_out, wrap_out, stop_reason="local_loop_detected:repeat=9", exit_code=124)
        self.assertIn("loadCodeAssist", summary)
        self.assertIn("EOF", summary)
        self.assertNotIn("sk-secret-token-1234567890abcdef", summary)

    def test_missing_executable_reports_failure_once_and_dedupes(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = {
                "principals": {"agy": "dev-agy"},
                "assignments": {"agy": "wake-stand"},
                "wake_runner": {"enabled": True, "agents": {"agy": {"enabled": True, "exe": str(tmp_path / "nope.exe")}}},
                "roots": [tmp],
            }
            calls = []

            def fake_call(c, agent, action, payload):
                calls.append((action, payload))
                if action == "inbox":
                    return {"assignments": [{"assignment_id": "wake-miss-1", "task_id": "t-miss", "status": "pending", "title": "缺失执行器"}]}
                return {"ok": True}

            with mock.patch.object(wake_runner, "state_dir", return_value=tmp_path), \
                 mock.patch.object(wake_runner, "settings", return_value=cfg), \
                 mock.patch.object(wake_runner, "detect_executable", return_value=None):
                res1 = wake_runner.execute_assignment("agy", "wake-miss-1", call=fake_call)
                res2 = wake_runner.execute_assignment("agy", "wake-miss-1", call=fake_call)
            self.assertEqual(res1["status"], "missing_executable")
            self.assertEqual(res1["exit_code"], 127)
            self.assertEqual(res2["status"], "already_reported_fallback")
            reports = [p for act, p in calls if act == "report"]
            self.assertEqual(len(reports), 1)
            self.assertEqual(reports[0]["exit_code"], 127)
            self.assertEqual(reports[0]["stop_reason"], "missing_executable")
            self.assertIs(reports[0]["failed"], True)

    def test_reviewer_command_is_readonly_mcp_isolated_and_routes_model(self):
        import json
        self.assertEqual(wake_runner.select_review_model("claude-opus-5-5-high"), "gemini-4-carbon-medium")
        self.assertEqual(wake_runner.select_review_model("gemini-4-carbon-medium"), "claude-opus-5-5-high")
        self.assertEqual(wake_runner.select_review_model(""), "gemini-4-neon-medium")
        self.assertEqual(wake_runner.select_review_model(None), "gemini-4-neon-medium")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            repo.mkdir()
            cfg = {"roots": [str(repo)], "wake_runner": {"enabled": True, "timeout_seconds": 600}}
            job = {
                "assignment_id": "wake-rev-1", "task_id": "t-1", "origin": "workbench.review",
                "title": "PR1", "goal": "add gate",
                "review_context": {
                    "deliverable_id": "dlv-1", "deliverable_title": "PR1", "deliverable_revision": 1,
                    "deliverable_kind": "code", "artifact_ref": "git:repo@abc",
                    "submitter_id": "agy", "executor_model": "gemini-4-carbon-medium",
                    "recommended_model": "claude-opus-5-5-high",
                },
            }
            with mock.patch.object(wake_runner, "state_dir", return_value=tmp_path):
                prompt = wake_runner.build_prompt("reviewer", job, cfg)
                self.assertIn("submit_review", prompt)
                self.assertIn("claude-opus-5-5-high", prompt)
                cmd, cwd, _ = wake_runner.build_command("reviewer", "agy.exe", prompt, cfg, job, {"cli": "agy"})
                self.assertIn("--model", cmd)
                self.assertEqual(cmd[cmd.index("--model") + 1], "claude-opus-5-5-high")
                self.assertNotIn("accept-edits", cmd)
                sdata = json.loads((tmp_path / "agy-review-reviewer-settings.json").read_text(encoding="utf-8"))
                allow = sdata["permissions"]["allow"]
                deny = sdata["permissions"]["deny"]
                self.assertIn("mcp(workbench-review/*)", allow)
                self.assertIn("mcp(workbench-dev/*)", deny)
                self.assertIn("write_file(*)", deny)
                self.assertFalse(any(a.startswith("write_file(") for a in allow))
                # Normal agy run denies workbench-review MCP
                cmd_agy, _, _ = wake_runner.build_command("agy", "agy.exe", "do work", cfg, {"task_id": "t-1"}, {})
                sdata_agy = json.loads((tmp_path / "agy-wake-settings.json").read_text(encoding="utf-8"))
                self.assertIn("mcp(workbench-review/*)", sdata_agy["permissions"]["deny"])
                # Reviewer MCP surface exposes only read-only + submit_review; dev submit_deliverable omits empty kind
                if importlib.util.find_spec("mcp") is not None:
                    import agent_mcp
                    sent = []
                    with mock.patch.object(agent_mcp, "settings", return_value={"principals": {"agy": "agy", "reviewer": "reviewer"}}), \
                         mock.patch.object(agent_mcp, "http_call", side_effect=lambda c, a, act, p: sent.append((a, act, p)) or {"ok": True}):
                        rev_mcp = agent_mcp.server("reviewer")
                        rev_tools = set(rev_mcp._tool_manager._tools.keys())
                        self.assertEqual(rev_tools, {
                            "my_assignments", "accept_assignment", "find_active_tasks",
                            "task_query", "work_memory_search", "pipeline_trace",
                            "pipeline_explain", "pipeline_export_timeline",
                            "full_triage_packet", "submit_full_triage",
                            "submit_review", "submit_triage",
                        })
                        dev_mcp = agent_mcp.server("agy")
                        dev_tools = set(dev_mcp._tool_manager._tools.keys())
                        self.assertNotIn("submit_review", dev_tools)
                        dev_mcp._tool_manager._tools["submit_deliverable"].fn(
                            assignment_id="wake-1", title="v2", artifact_ref="git:x", deliverable_id="dlv-1")
                        self.assertNotIn("kind", sent[-1][2])

    def test_full_access_unlocks_dev_clis_but_is_hard_ignored_for_review_and_wrapup(self):
        import json
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state = tmp_path / "state"
            state.mkdir()
            repo = tmp_path / "proj"
            repo.mkdir()
            (state / "agent_mcp.py").write_text("# stub", encoding="utf-8")
            cfg_fa = {"roots": [str(repo)], "wake_runner": {"enabled": True, "full_access": True}}
            dev_job = {"assignment_id": "wake-dev-1", "task_id": "t-dev"}
            rev_job = {
                "assignment_id": "wake-rev-2", "task_id": "t-dev", "origin": "workbench.review",
                "review_context": {
                    "deliverable_id": "dlv-9", "deliverable_title": "PR9", "deliverable_revision": 1,
                    "deliverable_kind": "code", "artifact_ref": "git:repo@999",
                    "submitter_id": "claude", "executor_model": "claude-opus-5-5-high",
                    "recommended_model": "gemini-4-carbon-medium",
                },
            }

            with mock.patch.object(wake_runner, "state_dir", return_value=state):
                # 1. Claude full_access: bypassPermissions, no --allowedTools, strict_mcp defaults to False
                cl_cmd, _, _ = wake_runner.build_command("claude", "/usr/bin/claude", "hi", cfg_fa, dev_job, {})
                self.assertIn("--permission-mode", cl_cmd)
                self.assertEqual(cl_cmd[cl_cmd.index("--permission-mode") + 1], "bypassPermissions")
                self.assertNotIn("--allowedTools", cl_cmd)
                self.assertNotIn("--strict-mcp-config", cl_cmd)

                # Explicit allow + strict_mcp still honored even under full_access
                cl_explicit, _, _ = wake_runner.build_command(
                    "claude", "/usr/bin/claude", "hi", cfg_fa, dev_job, {"allow": ["Bash"], "strict_mcp": True}
                )
                self.assertIn("--allowedTools", cl_explicit)
                self.assertIn("--strict-mcp-config", cl_explicit)

                # 2. Codex full_access: dangerously-bypass-approvals-and-sandbox
                cx_cmd, _, _ = wake_runner.build_command("codex", "/usr/bin/codex", "hi", cfg_fa, dev_job, {})
                self.assertIn("--dangerously-bypass-approvals-and-sandbox", cx_cmd)
                self.assertNotIn("--full-auto", cx_cmd)

                # 3. AGY full_access: --dangerously-skip-permissions while STILL denying review MCP and *.dpapi
                agy_cmd, _, _ = wake_runner.build_command("agy", "agy.exe", "hi", cfg_fa, dev_job, {})
                self.assertIn("--dangerously-skip-permissions", agy_cmd)
                sdata = json.loads((state / "agy-wake-settings.json").read_text(encoding="utf-8"))
                self.assertIn("mcp(workbench-review/*)", sdata["permissions"]["deny"])
                self.assertIn("read_file(*.dpapi)", sdata["permissions"]["deny"])
                self.assertIn("write_file(*.dpapi)", sdata["permissions"]["deny"])

                # 4. HARD GUARD: is_review=True MUST ignore full_access for ALL CLIs (even agent_cfg full_access=True)
                fa_agent = {"full_access": True}
                r_agy, _, _ = wake_runner.build_command("reviewer", "agy.exe", "rev", cfg_fa, rev_job, {**fa_agent, "cli": "agy"})
                self.assertNotIn("--dangerously-skip-permissions", r_agy)
                r_sdata = json.loads((state / "agy-review-reviewer-settings.json").read_text(encoding="utf-8"))
                self.assertFalse(any(a.startswith("write_file(") for a in r_sdata["permissions"]["allow"]))

                r_cl, _, _ = wake_runner.build_command("claude", "/usr/bin/claude", "rev", cfg_fa, rev_job, fa_agent)
                self.assertNotIn("bypassPermissions", r_cl)
                self.assertIn("--allowedTools", r_cl)
                self.assertNotIn("Edit", r_cl)
                self.assertNotIn("Write", r_cl)
                self.assertIn("--strict-mcp-config", r_cl)

                r_cx, _, _ = wake_runner.build_command("codex", "/usr/bin/codex", "rev", cfg_fa, rev_job, fa_agent)
                self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", r_cx)
                self.assertNotIn("--full-auto", r_cx)

                # 5. HARD GUARD: build_wrapup_command MUST ignore full_access for ALL CLIs
                w_agy, _ = wake_runner.build_wrapup_command("agy", "agy.exe", "wrap", cfg_fa, dev_job, fa_agent, str(repo), 120)
                self.assertNotIn("--dangerously-skip-permissions", w_agy)
                w_sdata = json.loads((state / "agy-wrapup-settings.json").read_text(encoding="utf-8"))
                self.assertFalse(any(a.startswith("write_file(") or a.startswith("command(") for a in w_sdata["permissions"]["allow"]))

                w_cl, _ = wake_runner.build_wrapup_command("claude", "/usr/bin/claude", "wrap", cfg_fa, dev_job, fa_agent, str(repo), 120)
                self.assertNotIn("bypassPermissions", w_cl)
                self.assertIn("--allowedTools", w_cl)
                self.assertNotIn("Edit", w_cl)
                self.assertNotIn("Write", w_cl)

                w_cx, _ = wake_runner.build_wrapup_command("codex", "/usr/bin/codex", "wrap", cfg_fa, dev_job, fa_agent, str(repo), 120)
                self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", w_cx)
                self.assertNotIn("--full-auto", w_cx)

    def test_configure_and_cli_enable_full_access_keeps_reviewer_restricted(self):
        import json
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            fake_exe = state / "fake.exe"
            fake_exe.write_text("", encoding="utf-8")
            settings_path = state / "settings.json"
            settings_path.write_text(json.dumps({
                "principals": {"claude": "claude", "codex": "codex", "agy": "agy", "reviewer": "reviewer"},
                "roots": [tmp],
            }), encoding="utf-8")
            with mock.patch.object(wake_runner, "state_dir", return_value=state), \
                 mock.patch.object(wake_runner, "detect_executable", return_value=str(fake_exe)):
                rc = wake_runner.main(["enable", "--full-access"])
            self.assertEqual(rc, 0)
            saved = json.loads(settings_path.read_text(encoding="utf-8"))
            wr = saved["wake_runner"]
            self.assertTrue(wr["enabled"])
            self.assertTrue(wr["full_access"])
            self.assertTrue(wr["agents"]["claude"]["full_access"])
            self.assertTrue(wr["agents"]["codex"]["full_access"])
            self.assertTrue(wr["agents"]["agy"]["full_access"])
            self.assertFalse(wr["agents"]["reviewer"]["full_access"])
            self.assertNotIn("mode", wr["agents"]["claude"])

    def test_three_stage_timeouts_review_budget_and_queue_timeout_watchdog(self):
        import sys
        rev_job = {
            "origin": "workbench.review",
            "review_context": {"review_budget": {"queue_timeout_s": 60, "idle_timeout_s": 120, "total_timeout_s": 300}},
        }
        tb = wake_runner.compute_three_stage_timeouts({"wake_runner": {"timeout_seconds": 1800}}, {}, rev_job)
        self.assertEqual(tb["queue_timeout_s"], 60)
        self.assertEqual(tb["idle_timeout_s"], 120)
        self.assertEqual(tb["total_timeout_s"], 300)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = {
                "principals": {"agy": "dev-agy"},
                "wake_runner": {"enabled": True, "agents": {"agy": {"enabled": True, "exe": sys.executable}}},
                "roots": [tmp],
            }
            sleep_cmd = [sys.executable, "-c", "import time; time.sleep(30)"]
            # Heartbeat returns continue, no real output produced -> queue_timeout fires immediately at 0.25s
            res = wake_runner._run_monitored_process(
                sleep_cmd, tmp, wake_runner.os.environ.copy(), tmp_path / "q.log",
                agent="agy", assignment_id="w-q1", task_id="t-q1",
                config=cfg, call=lambda c, a, act, p: {"control": {"action": "continue"}},
                soft_timeout_s=30, grace_seconds=10, poll_interval_s=0.05,
                queue_timeout_s=0.25, idle_timeout_s=60, total_timeout_s=40,
            )
            self.assertTrue(str(res["stop_reason"]).startswith("local_queue_timeout:"))
            self.assertTrue(res["allow_wrap_up"])

    def test_extract_cli_context_usage_for_codex_and_claude_and_agy_acp_option(self):
        import json
        import time
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            now = time.time()

            # Codex rollout with last_token_usage
            cx_file = home / ".codex/sessions/2026/12/13/rollout-abc.jsonl"
            cx_file.parent.mkdir(parents=True)
            cx_file.write_text(
                json.dumps({
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "model_context_window": 200000,
                            "last_token_usage": {"input_tokens": 120000, "output_tokens": 4000, "total_tokens": 124000},
                        },
                    },
                }) + "\n",
                encoding="utf-8",
            )
            cx_usage = wake_runner._extract_cli_context_usage("codex", now - 10, home=home)
            self.assertEqual(cx_usage["context_tokens"], 124000)
            self.assertEqual(cx_usage["context_window"], 200000)
            self.assertEqual(cx_usage["context_percent"], 62.0)

            # Claude main turn usage (must ignore isSidechain=True)
            cl_file = home / ".claude/projects/C--proj/sess-cl-1.jsonl"
            cl_file.parent.mkdir(parents=True)
            cl_rows = [
                {"type": "assistant", "isSidechain": False, "message": {"usage": {
                    "input_tokens": 5000, "cache_creation_input_tokens": 15000, "cache_read_input_tokens": 80000, "output_tokens": 500
                }}},
                {"type": "assistant", "isSidechain": True, "message": {"usage": {
                    "input_tokens": 999999, "output_tokens": 100
                }}},
            ]
            cl_file.write_text("\n".join(json.dumps(r) for r in cl_rows) + "\n", encoding="utf-8")
            cl_usage = wake_runner._extract_cli_context_usage("claude", now - 10, session_id="sess-cl-1", home=home)
            self.assertEqual(cl_usage["context_tokens"], 100000)
            self.assertEqual(cl_usage["context_percent"], 50.0)

            # AGY ACP adapter option + heartbeat models_catalog & repo_bindings
            repo = home / "proj" / "Agent-WorkBench"
            (repo / ".git").mkdir(parents=True)
            state = home / "state"
            state.mkdir()
            with mock.patch.object(wake_runner, "state_dir", return_value=state):
                acp_cmd, _, _ = wake_runner.build_command(
                    "agy", "agy.exe", "ignored", {"roots": [str(home / "proj")], "wake_runner": {"full_access": True}},
                    {"task_id": "t1"}, {"protocol": "acp"},
                )
                self.assertEqual(acp_cmd[1], "acp")
                self.assertIn("--dangerously-skip-permissions", acp_cmd)
                # Review ACP still ignores full_access
                acp_rev, _, _ = wake_runner.build_command(
                    "reviewer", "agy.exe", "ignored", {"roots": [str(home / "proj")], "wake_runner": {"full_access": True}},
                    {"origin": "workbench.review", "task_id": "t1"}, {"protocol": "acp", "full_access": True},
                )
                self.assertEqual(acp_rev[1], "acp")
                self.assertNotIn("--dangerously-skip-permissions", acp_rev)

            import bridge
            hb_payloads = []
            cfg_hb = {
                "principals": {"agy": "agy"},
                "roots": [str(home / "proj")],
                "models_catalog": {"agy": ["gemini-4-neon-high", "gemini-4-carbon-medium"]},
                "wake_runner": {"enabled": True, "full_access": True, "agents": {"agy": {"enabled": True, "exe": "agy.exe"}}},
            }
            bridge.send_heartbeats(cfg_hb, call=lambda c, a, act, p: hb_payloads.append(p) or {"ok": True})
            self.assertEqual(hb_payloads[0]["models_catalog"], ["gemini-4-neon-high", "gemini-4-carbon-medium"])
            self.assertEqual(hb_payloads[0]["repo_bindings"][0]["name"], "Agent-WorkBench")
            self.assertTrue(hb_payloads[0]["repo_bindings"][0]["path_ok"])

    def test_workbench_continue_starts_fresh_claude_session_and_graceful_wrapup_reports_fingerprint(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, state, root = Path(tmp) / "home", Path(tmp) / "state", Path(tmp) / "proj"
            state.mkdir(); root.mkdir()
            job_norm = {"assignment_id": "w-1", "task_id": "t-loop", "origin": "workbench.assignment"}
            job_cont = {"assignment_id": "w-2", "task_id": "t-loop", "origin": "workbench.continue"}
            with mock.patch.object(wake_runner, "state_dir", return_value=state), \
                 mock.patch.object(wake_runner.Path, "home", return_value=home):
                first, _, _ = wake_runner.build_command("claude", "/c", "p", {"roots": [str(root)]}, job_norm, {})
                sid1 = first[first.index("--session-id") + 1]
                (home / ".claude/projects/C--proj").mkdir(parents=True)
                (home / f".claude/projects/C--proj/{sid1}.jsonl").write_text("{}", encoding="utf-8")
                # workbench.continue MUST ignore old session and start a brand-new context window
                cont_cmd, _, _ = wake_runner.build_command("claude", "/c", "p", {"roots": [str(root)]}, job_cont, {})
                self.assertNotIn("--resume", cont_cmd)
                self.assertIn("--session-id", cont_cmd)
                self.assertNotEqual(cont_cmd[cont_cmd.index("--session-id") + 1], sid1)
                cont_prompt = wake_runner.build_prompt("claude", job_cont, {"roots": [str(root)]})
                self.assertIn("自 Loop 接力引擎", cont_prompt)

            # Graceful wrap_up on soft_timeout reports final=False, failed=False, stop_reason='time_budget', progress_fingerprint
            fake_exe = state / "fake_agy.exe"
            fake_exe.write_text("", encoding="utf-8")
            cfg = {
                "principals": {"agy": "dev-agy"},
                "assignments": {"agy": "wake-stand"},
                "wake_runner": {"enabled": True, "timeout_seconds": 300, "grace_seconds": 60,
                                "agents": {"agy": {"enabled": True, "exe": str(fake_exe)}}},
                "roots": [str(root)],
            }
            calls = []
            def fake_call(c, a, act, payload):
                calls.append((act, payload))
                if act == "inbox":
                    return {"assignments": [{"assignment_id": "w-cont-1", "task_id": "t-loop", "status": "pending",
                                             "origin": "workbench.continue", "title": "接力测试"}]}
                return {"ok": True}

            monitored_returns = [
                {"exit_code": 124, "output_text": "working...", "stop_reason": "soft_timeout", "allow_wrap_up": True, "session_id": "s1"},
                {"exit_code": 0, "output_text": "saved checkpoint", "stop_reason": None, "allow_wrap_up": False, "session_id": "s1"},
            ]
            with mock.patch.object(wake_runner, "state_dir", return_value=state), \
                 mock.patch.object(wake_runner, "settings", return_value=cfg), \
                 mock.patch.object(wake_runner, "_run_monitored_process", side_effect=monitored_returns):
                res = wake_runner.execute_assignment("agy", "w-cont-1", call=fake_call)
            self.assertEqual(res["status"], "wrapped_up")
            reports = [p for act, p in calls if act == "report"]
            self.assertEqual(len(reports), 1)
            self.assertIs(reports[0]["final"], False)
            self.assertIs(reports[0]["failed"], False)
            self.assertEqual(reports[0]["stop_reason"], "time_budget")
            self.assertEqual(len(reports[0]["progress_fingerprint"]), 64)

    def test_cross_device_handoff_skips_local_resume_and_builds_handoff_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, state, root = Path(tmp) / "home", Path(tmp) / "state", Path(tmp) / "proj"
            state.mkdir(); root.mkdir()
            job_init = {"assignment_id": "w-d1", "task_id": "t-cross", "origin": "workbench.assignment"}
            job_handoff = {
                "assignment_id": "w-d2", "task_id": "t-cross", "origin": "workbench.assignment",
                "cross_device_handoff": True, "previous_executor_id": "laptop-claude",
                "latest_checkpoint": {"next_action": "run pytest and submit"},
            }
            with mock.patch.object(wake_runner, "state_dir", return_value=state), \
                 mock.patch.object(wake_runner.Path, "home", return_value=home):
                cmd1, _, _ = wake_runner.build_command("claude", "/c", "p", {"roots": [str(root)]}, job_init, {})
                sid1 = cmd1[cmd1.index("--session-id") + 1]
                (home / ".claude/projects/C--proj").mkdir(parents=True)
                (home / f".claude/projects/C--proj/{sid1}.jsonl").write_text("{}", encoding="utf-8")

                # Without cross_device_handoff, same task resumes sid1
                cmd_same, _, _ = wake_runner.build_command("claude", "/c", "p", {"roots": [str(root)]}, job_init, {})
                self.assertIn("--resume", cmd_same)
                self.assertEqual(cmd_same[cmd_same.index("--resume") + 1], sid1)

                # With cross_device_handoff=True, MUST skip --resume and allocate a brand-new session UUID
                cmd_cross, _, _ = wake_runner.build_command("claude", "/c", "p", {"roots": [str(root)]}, job_handoff, {})
                self.assertNotIn("--resume", cmd_cross)
                self.assertIn("--session-id", cmd_cross)
                self.assertNotEqual(cmd_cross[cmd_cross.index("--session-id") + 1], sid1)

                prompt = wake_runner.build_prompt("claude", job_handoff, {"roots": [str(root)]})
                self.assertIn("跨设备动态路由", prompt)
                self.assertIn("laptop-claude", prompt)
                self.assertIn("git log", prompt)

    def test_resume_my_task_mcp_hidden_in_headless_and_reviewer(self):
        import bridge
        self.assertIn("resume_task", bridge.ALLOWED_ACTIONS)
        self.assertIn('"resume_task"', bridge.REMOTE_EXECUTOR)
        try:
            import agent_mcp
        except ImportError:
            self.skipTest("mcp SDK not installed in this environment")
        cfg = {"principals": {"agy": "dev-agy", "reviewer": "reviewer"}, "assignments": {"agy": "w0"}}
        def _tool_names(mcp_obj):
            if hasattr(mcp_obj, "_tool_manager") and hasattr(mcp_obj._tool_manager, "_tools"):
                return set(mcp_obj._tool_manager._tools.keys())
            if hasattr(mcp_obj, "list_tools"):
                import asyncio
                return {t.name for t in asyncio.run(mcp_obj.list_tools())}
            raise AssertionError("unable to introspect MCP tools")
        with mock.patch.object(agent_mcp, "settings", return_value=cfg):
            with mock.patch.dict(agent_mcp.os.environ, {}, clear=True):
                self.assertIn("resume_my_task", _tool_names(agent_mcp.server("agy")))
                self.assertNotIn("resume_my_task", _tool_names(agent_mcp.server("reviewer")))
            with mock.patch.dict(agent_mcp.os.environ, {"WORKBENCH_HEADLESS": "1"}, clear=True):
                self.assertNotIn("resume_my_task", _tool_names(agent_mcp.server("agy")))
            with mock.patch.dict(agent_mcp.os.environ, {"WORKBENCH_ASSIGNMENT_ID": "wake-1"}, clear=True):
                self.assertNotIn("resume_my_task", _tool_names(agent_mcp.server("agy")))

    def test_dispatch_pending_respects_max_concurrent_and_skips_busy_slots(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = {
                "principals": {"agy": {"token": "t"}},
                "assignments": {"agy": "wake-standing"},
                "wake_runner": {"enabled": True, "agents": {"agy": {"enabled": True, "max_concurrent": 2}}},
                "roots": [tmp],
            }
            fake_inbox = {
                "assignments": [
                    {"assignment_id": "wake-1", "task_id": "t1", "status": "pending", "title": "任务1"},
                    {"assignment_id": "wake-2", "task_id": "t2", "status": "pending", "title": "任务2"},
                    {"assignment_id": "wake-3", "task_id": "t3", "status": "pending", "title": "任务3"},
                ]
            }
            with mock.patch.object(wake_runner, "state_dir", return_value=tmp_path):
                with mock.patch.object(wake_runner, "spawn_async") as sp:
                    res = wake_runner.dispatch_pending(cfg, call=lambda c, a, act, d: fake_inbox, sync=False)
                self.assertEqual([r["assignment_id"] for r in res], ["wake-1", "wake-2"])
                self.assertEqual(sp.call_count, 2)

                # Hold both slot locks -> zero wasted spawns
                l0 = wake_runner._acquire_lock(tmp_path / "runner-agy.lock")
                l1 = wake_runner._acquire_lock(tmp_path / "runner-agy-slot-1.lock")
                try:
                    with mock.patch.object(wake_runner, "spawn_async") as sp2:
                        res2 = wake_runner.dispatch_pending(cfg, call=lambda c, a, act, d: fake_inbox, sync=False)
                    self.assertEqual(res2, [])
                    self.assertEqual(sp2.call_count, 0)
                finally:
                    wake_runner._release_lock(l0)
                    wake_runner._release_lock(l1)


if __name__ == "__main__":
    unittest.main()
