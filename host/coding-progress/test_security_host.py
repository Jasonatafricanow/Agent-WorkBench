"""Host-side security regression tests for P1-01, P1-02, and P1-03."""
import hashlib
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bridge
import wake_runner


class HostSecurityRegressionTests(unittest.TestCase):
    def test_p1_01_upload_path_sandbox_blocks_escape_state_dir_and_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "repos"
            state = base / "state"
            outside = base / "outside"
            root.mkdir()
            state.mkdir()
            outside.mkdir()

            ok_file = root / "app" / "build.zip"
            ok_file.parent.mkdir(parents=True)
            ok_file.write_bytes(b"zip-bytes")

            outside_file = outside / "secret.txt"
            outside_file.write_bytes(b"outside")

            state_file = state / "settings.json"
            state_file.write_bytes(b"{}")

            cfg = {"roots": [str(root)]}
            with mock.patch.object(bridge, "state_dir", return_value=state):
                # Legitimate file strictly inside roots passes
                name, data = bridge._read_upload_file(str(ok_file), config=cfg)
                self.assertEqual(name, "build.zip")
                self.assertEqual(data, b"zip-bytes")

                # Outside roots rejected
                with self.assertRaises(ValueError):
                    bridge._read_upload_file(str(outside_file), config=cfg)

                # state_dir() rejected even if configured inside roots
                with self.assertRaises(ValueError):
                    bridge._read_upload_file(str(state_file), config={"roots": [str(base)]})

                # Missing roots fails closed
                with self.assertRaises(ValueError):
                    bridge._read_upload_file(str(ok_file), config={"roots": []})

                # Sensitive files inside authorized root are strictly rejected
                sensitive_cases = [
                    root / "agent.dpapi",
                    root / "tls.key",
                    root / "cert.pem",
                    root / ".ssh" / "config",
                    root / ".env",
                    root / ".env.production",
                    root / "keys" / "id_rsa",
                    root / "keys" / "id_ed25519",
                ]
                for sf in sensitive_cases:
                    sf.parent.mkdir(parents=True, exist_ok=True)
                    sf.write_bytes(b"sensitive")
                    with self.assertRaises(ValueError, msg=f"should reject {sf}"):
                        bridge._read_upload_file(str(sf), config=cfg)

                # Symlink escape resolved & blocked (verified via real symlink or mocked resolve)
                link_path = root / "app" / "escape.txt"
                try:
                    os.symlink(outside_file, link_path)
                    with self.assertRaises(ValueError):
                        bridge._read_upload_file(str(link_path), config=cfg)
                except OSError:
                    # Windows without Developer Mode / SeCreateSymbolicLinkPrivilege
                    with mock.patch.object(Path, "resolve", return_value=outside_file):
                        with self.assertRaises(ValueError):
                            bridge._read_upload_file(str(link_path), config=cfg)

    def test_p1_01_download_dir_sandbox_and_fail_closed_sha256(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "repos"
            state = base / "state"
            outside = base / "outside"
            root.mkdir()
            state.mkdir()
            outside.mkdir()

            cfg = {
                "url": "http://127.0.0.1:8790",
                "principals": {"agy": "agy"},
                "roots": [str(root)],
            }
            payload = b"hello-verified-file"
            good_sha = hashlib.sha256(payload).hexdigest()

            with mock.patch.object(bridge, "state_dir", return_value=state), \
                 mock.patch.object(bridge, "credential", return_value="tok"):
                # Default dest_dir -> state_dir()/inbox allowed
                self.assertEqual(bridge.validate_download_dir(None, cfg), (state / "inbox").resolve())
                # Subdir inside roots allowed
                self.assertEqual(bridge.validate_download_dir(str(root / "dl"), cfg), (root / "dl").resolve())

                # state_dir() root and non-inbox subdirs rejected
                with self.assertRaises(ValueError):
                    bridge.validate_download_dir(str(state), {"roots": [str(base)]})
                with self.assertRaises(ValueError):
                    bridge.validate_download_dir(str(state / "logs"), {"roots": [str(base)]})

                # Sensitive targets (.ssh, Startup) and outside roots rejected
                for bad_dest in (
                    outside,
                    root / ".ssh",
                    root / "Startup",
                    root / "Start Menu" / "Programs" / "Startup",
                ):
                    with self.assertRaises(ValueError, msg=f"should reject {bad_dest}"):
                        bridge.validate_download_dir(str(bad_dest), cfg)

                # Missing/empty X-File-Sha256 MUST fail closed (never return verified=True!)
                class _FakeResp:
                    def __init__(self, headers, raw):
                        self.headers = headers
                        self._raw = raw

                    def read(self):
                        return self._raw

                    def __enter__(self):
                        return self

                    def __exit__(self, *args):
                        return False

                class _FakeOpener:
                    def __init__(self, resp):
                        self._resp = resp

                    def open(self, req, timeout=150):
                        return self._resp

                for bad_sha in ("", "   ", "not-a-sha"):
                    resp = _FakeResp(
                        {"X-File-Name": "pkg.bin", "X-File-Sha256": bad_sha, "X-Executor-Id": "agy"},
                        payload,
                    )
                    with mock.patch.object(bridge, "build_opener", return_value=_FakeOpener(resp)):
                        with self.assertRaises(bridge.TransportError) as ctx:
                            bridge.download_agent_file(cfg, "agy", "af-0123456789abcdef")
                    self.assertEqual(ctx.exception.status, "missing_checksum")
                self.assertFalse((state / "inbox" / "pkg.bin").exists())

                # Valid SHA-256 succeeds and saves inside inbox
                ok_resp = _FakeResp(
                    {"X-File-Name": "pkg.bin", "X-File-Sha256": good_sha, "X-Executor-Id": "agy"},
                    payload,
                )
                with mock.patch.object(bridge, "build_opener", return_value=_FakeOpener(ok_resp)):
                    res = bridge.download_agent_file(cfg, "agy", "af-0123456789abcdef")
                self.assertTrue(res["verified"])
                self.assertEqual(Path(res["saved_path"]).read_bytes(), payload)

    def test_p1_01_wake_runner_denies_file_transfer_mcp_in_review_and_wrapup(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            repo = Path(tmp) / "repo"
            state.mkdir()
            repo.mkdir()
            cfg = {"roots": [str(repo)], "wake_runner": {"enabled": True, "full_access": True}}
            rev_job = {"assignment_id": "w-r1", "task_id": "t-1", "origin": "workbench.review", "review_context": {}}
            dev_job = {"assignment_id": "w-d1", "task_id": "t-1"}
            expected_agy_deny = {
                "mcp(workbench-dev/send_file_to_agent)",
                "mcp(workbench-dev/send_file_to_owner)",
                "mcp(workbench-dev/download_inbox_file)",
            }
            expected_claude_disallow = {
                "mcp__workbench-dev__send_file_to_agent",
                "mcp__workbench-dev__send_file_to_owner",
                "mcp__workbench-dev__download_inbox_file",
            }
            with mock.patch.object(wake_runner, "state_dir", return_value=state):
                # 1. Non-reviewer agy running a review turn -> denies file-transfer MCP tools
                wake_runner.build_command("agy", "agy.exe", "review", cfg, rev_job, {"deny": ["custom_rule"]})
                rev_settings = json.loads((state / "agy-review-agy-settings.json").read_text(encoding="utf-8"))
                self.assertTrue(expected_agy_deny.issubset(set(rev_settings["permissions"]["deny"])))

                # 2. Wrap-up turn (dev & review) -> denies file-transfer MCP tools
                wake_runner.build_wrapup_command("agy", "agy.exe", "wrap", cfg, dev_job, {}, str(repo), 120)
                wrap_settings = json.loads((state / "agy-wrapup-settings.json").read_text(encoding="utf-8"))
                self.assertTrue(expected_agy_deny.issubset(set(wrap_settings["permissions"]["deny"])))

                # 3. Claude review & wrap-up -> --disallowedTools includes file-transfer MCP tools
                cl_rev, _, _ = wake_runner.build_command("claude", "/usr/bin/claude", "review", cfg, rev_job, {})
                self.assertIn("--disallowedTools", cl_rev)
                self.assertTrue(expected_claude_disallow.issubset(set(cl_rev)))

                cl_wrap, _ = wake_runner.build_wrapup_command("claude", "/usr/bin/claude", "wrap", cfg, dev_job, {}, str(repo), 120)
                self.assertIn("--disallowedTools", cl_wrap)
                self.assertTrue(expected_claude_disallow.issubset(set(cl_wrap)))

        # 4. agent_mcp tools also refuse during WORKBENCH_READONLY / WORKBENCH_WRAPUP
        if importlib.util.find_spec("mcp") is not None:
            import agent_mcp
            with mock.patch.object(agent_mcp, "settings", return_value={"principals": {"agy": "agy"}, "roots": []}):
                srv = agent_mcp.server("agy")
                with mock.patch.dict(os.environ, {"WORKBENCH_READONLY": "1"}):
                    for tool_name, kwargs in (
                        ("send_file_to_owner", {"file_path": "a.txt"}),
                        ("send_file_to_agent", {"to_executor_id": "codex", "file_path": "a.txt"}),
                        ("download_inbox_file", {"file_id": "af-0123456789abcdef"}),
                    ):
                        with self.assertRaises(PermissionError):
                            srv._tool_manager._tools[tool_name].fn(**kwargs)

    def test_p1_02_notify_desktop_uses_static_ps_and_env_vars_without_interpolation(self):
        evil_title = "Task\u2019; Start-Process calc; \u2019"
        evil_body = "$(calc.exe)\r\n'hello' & whoami"
        with mock.patch.object(bridge.os, "name", "nt"), \
             mock.patch.object(bridge.subprocess, "Popen") as popen:
            bridge._notify_desktop(evil_title, evil_body)
        popen.assert_called_once()
        cmd = popen.call_args.args[0]
        kwargs = popen.call_args.kwargs
        ps_script = cmd[-1]
        # Static script reads env vars and NEVER interpolates untrusted title/body
        self.assertIn("$env:WB_NOTIFY_TITLE", ps_script)
        self.assertIn("$env:WB_NOTIFY_BODY", ps_script)
        self.assertNotIn("Start-Process", ps_script)
        self.assertNotIn("calc", ps_script)
        self.assertNotIn("whoami", ps_script)
        self.assertIn("WB_NOTIFY_TITLE", kwargs["env"])
        self.assertIn("WB_NOTIFY_BODY", kwargs["env"])
        self.assertNotIn("\r", kwargs["env"]["WB_NOTIFY_BODY"])
        self.assertNotIn("\n", kwargs["env"]["WB_NOTIFY_BODY"])

    def test_p1_03_wrap_windows_cmd_parses_shims_and_refuses_unsafe_cmd_exe_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            # 1. Python shim resolved directly without cmd.exe
            py_script = d / "tool.py"
            py_script.write_text("print('hi')", encoding="utf-8")
            py_exe = d / "python.exe"
            py_exe.write_text("", encoding="utf-8")
            py_shim = d / "tool.cmd"
            py_shim.write_text('@echo off\r\n"%~dp0\\tool.py" %*\r\n', encoding="utf-8")

            # 2. Native .exe shim resolved directly without cmd.exe
            native_bin = d / "bin" / "cli.exe"
            native_bin.parent.mkdir()
            native_bin.write_text("", encoding="utf-8")
            native_shim = d / "cli.cmd"
            native_shim.write_text('@echo off\r\n"%dp0%\\bin\\cli.exe" %*\r\n', encoding="utf-8")

            # 3. Unparseable shim
            opaque_shim = d / "opaque.cmd"
            opaque_shim.write_text("@echo off\r\necho unknown\r\n", encoding="utf-8")

            with mock.patch.object(wake_runner.os, "name", "nt"):
                py_cmd = wake_runner._wrap_windows_cmd([str(py_shim), "line1\n& calc"])
                self.assertEqual(py_cmd[0], str(py_exe))
                self.assertEqual(py_cmd[1], str(py_script))
                self.assertEqual(py_cmd[2], "line1\n& calc")

                nat_cmd = wake_runner._wrap_windows_cmd([str(native_shim), "prompt | & < >"])
                self.assertEqual(nat_cmd[0], str(native_bin))
                self.assertEqual(nat_cmd[1], "prompt | & < >")

                # Unparseable shim MUST fail closed on newlines or cmd metacharacters
                for bad_arg in (
                    "hello\nworld",
                    "hello\rworld",
                    "a & calc",
                    "a | whoami",
                    "a < in",
                    "a > out",
                    "%TEMP%",
                    "a^b",
                    'a"b',
                ):
                    with self.assertRaises(ValueError, msg=f"should refuse cmd.exe fallback for {bad_arg!r}"):
                        wake_runner._wrap_windows_cmd([str(opaque_shim), "-p", bad_arg])


if __name__ == "__main__":
    unittest.main()
