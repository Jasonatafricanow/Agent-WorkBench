"""Offline real-git-repo unit & integration tests for ADR-0008 Phase B (`worktree.py` + hooks)."""

import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import bridge
import sources
import wake_runner
import worktree


def _load_agent_mcp():
    try:
        import agent_mcp as mod

        return mod
    except ModuleNotFoundError as exc:
        if exc.name and not exc.name.startswith("mcp"):
            raise

        class _StubTool:
            def __init__(self, fn):
                self.fn = fn

        class _StubFastMCP:
            def __init__(self, name, instructions=""):
                self.name = name
                self.instructions = instructions
                self._tool_manager = types.SimpleNamespace(_tools={})

            def tool(self):
                def _reg(fn):
                    self._tool_manager._tools[fn.__name__] = _StubTool(fn)
                    return fn

                return _reg

        mcp_pkg = types.ModuleType("mcp")
        srv_pkg = types.ModuleType("mcp.server")
        fast_mod = types.ModuleType("mcp.server.fastmcp")
        fast_mod.FastMCP = _StubFastMCP
        with mock.patch.dict(
            sys.modules,
            {"mcp": mcp_pkg, "mcp.server": srv_pkg, "mcp.server.fastmcp": fast_mod},
        ):
            import importlib

            return importlib.import_module("agent_mcp")


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return (res.stdout or "").strip()


def _init_repo(repo_dir: Path, *, branch: str = "main") -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-b", branch)
    _git(repo_dir, "config", "user.email", "dev@example.com")
    _git(repo_dir, "config", "user.name", "Test Dev")
    (repo_dir / "README.md").write_text("# Demo Repo\n", encoding="utf-8")
    (repo_dir / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "-m", "initial commit")
    return _git(repo_dir, "rev-parse", "HEAD")


class WorktreePhaseBTests(unittest.TestCase):
    def test_ensure_worktree_idempotent_reuse_env_redline_and_head_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "demo-app"
            base_sha = _init_repo(repo)
            # Place a sensitive .env file in the main checkout: it MUST never leak into worktrees
            (repo / ".env").write_text("SECRET_KEY=super-secret\n", encoding="utf-8")

            first = worktree.ensure_worktree(repo, "task-101", roots=[str(root)])
            wt_path = Path(first["worktree_path"])
            self.assertTrue(first["created"])
            self.assertFalse(first["reused"])
            self.assertEqual(first["branch_name"], "wb/t-task-101")
            self.assertEqual(first["base_sha"], base_sha)
            self.assertEqual(first["head_sha"], base_sha)
            self.assertTrue(wt_path.is_dir())
            self.assertEqual(wt_path.parent.parent.name, worktree.WORKTREE_DIR_NAME)
            self.assertFalse((wt_path / ".env").exists())

            # Idempotent reuse with matching expected_head_sha
            second = worktree.ensure_worktree(
                repo, "task-101", expected_head_sha=base_sha, roots=[str(root)]
            )
            self.assertFalse(second["created"])
            self.assertTrue(second["reused"])
            self.assertEqual(second["worktree_path"], first["worktree_path"])

            # Make a real commit in the worktree -> expected_head_sha mismatch MUST fail closed
            (wt_path / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
            _git(wt_path, "add", "app.py")
            _git(wt_path, "commit", "-m", "bump value")
            new_head = _git(wt_path, "rev-parse", "HEAD")
            self.assertNotEqual(new_head, base_sha)

            with self.assertRaises(worktree.WorktreeConflictError) as ctx:
                worktree.ensure_worktree(
                    repo, "task-101", expected_head_sha=base_sha, roots=[str(root)]
                )
            self.assertEqual(ctx.exception.actual_head_sha, new_head)
            self.assertEqual(ctx.exception.expected_head_sha, base_sha)

            # Non-worktree polluted directory at target path MUST also fail closed
            polluted = worktree.default_worktree_path(repo, "task-polluted", roots=[str(root)])
            polluted.mkdir(parents=True)
            (polluted / "random.txt").write_text("do not overwrite", encoding="utf-8")
            with self.assertRaises(worktree.WorktreeConflictError):
                worktree.ensure_worktree(repo, "task-polluted", roots=[str(root)])

    def test_parallel_worktrees_on_same_repo_and_sources_unwrapping(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "service-core"
            _init_repo(repo)

            wt_a = worktree.ensure_worktree(repo, "task-A", roots=[str(root)])
            wt_b = worktree.ensure_worktree(repo, "task-B", roots=[str(root)])
            pa, pb = Path(wt_a["worktree_path"]), Path(wt_b["worktree_path"])
            self.assertNotEqual(pa, pb)
            self.assertEqual(wt_a["branch_name"], "wb/t-task-A")
            self.assertEqual(wt_b["branch_name"], "wb/t-task-B")

            (pa / "app.py").write_text("VALUE = 'A'\n", encoding="utf-8")
            (pb / "app.py").write_text("VALUE = 'B'\n", encoding="utf-8")
            self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "VALUE = 1\n")
            self.assertEqual((pa / "app.py").read_text(encoding="utf-8"), "VALUE = 'A'\n")
            self.assertEqual((pb / "app.py").read_text(encoding="utf-8"), "VALUE = 'B'\n")

            # Repo discovery must NOT double-count .wb-worktrees
            discovered = sources.discover_repos([str(root)])
            self.assertEqual([r["name"] for r in discovered], ["service-core"])

            # Transcript project_file() unwraps worktree path back to repo while blocking .env
            self.assertEqual(
                sources.project_file(str(pa / "app.py"), str(pa), [root]),
                ("service-core", "app.py"),
            )
            (pa / ".env").write_text("TOKEN=x\n", encoding="utf-8")
            self.assertIsNone(sources.project_file(str(pa / ".env"), str(pa), [root]))

            # Single-repo root config (`roots=[str(repo)]`) keeps `.wb-worktrees/<repo>/t-<slug>`
            wt_self = worktree.ensure_worktree(repo, "task-self-root", roots=[str(repo)])
            p_self = Path(wt_self["worktree_path"])
            self.assertEqual(p_self.parent.name, "service-core")
            self.assertEqual(p_self.parent.parent.name, worktree.WORKTREE_DIR_NAME)
            (p_self / "root_note.py").write_text("OK = 1\n", encoding="utf-8")
            self.assertEqual(
                sources.project_file(str(p_self / "root_note.py"), str(p_self), [repo]),
                ("service-core", "root_note.py"),
            )
            # directory=True at worktree root must unwrap cleanly (used for Bash/TodoWrite checks)
            self.assertEqual(
                sources.project_file(str(pa), str(pa), [root], directory=True),
                ("service-core", "."),
            )
            self.assertEqual(
                sources.project_file(str(p_self), str(p_self), [repo], directory=True),
                ("service-core", "."),
            )

    def test_snapshot_evidence_dirty_gate_and_cross_device_remote_handoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            origin = base / "origin.git"
            origin.mkdir()
            _git(origin, "init", "--bare", "-b", "main")

            host_a_root = base / "host_a"
            host_b_root = base / "host_b"
            repo_a = host_a_root / "workbench"
            base_sha = _init_repo(repo_a)
            _git(repo_a, "remote", "add", "origin", str(origin))
            _git(repo_a, "push", "-u", "origin", "main")

            host_b_root.mkdir(parents=True)
            _git(host_b_root, "clone", str(origin), "workbench")
            repo_b = host_b_root / "workbench"
            _git(repo_b, "config", "user.email", "dev@example.com")
            _git(repo_b, "config", "user.name", "Test Dev")

            wt_a = worktree.ensure_worktree(repo_a, "task-202", roots=[str(host_a_root)])
            pa = Path(wt_a["worktree_path"])

            # Dirty uncommitted edit -> anti-fake-done gate catches it
            (pa / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
            (pa / "untracked.py").write_text("X = 1\n", encoding="utf-8")
            clean, dirty_snap = worktree.check_clean_for_handin(pa, base_sha=base_sha)
            self.assertFalse(clean)
            self.assertEqual(dirty_snap["dirty_count"], 2)
            self.assertIn("app.py", dirty_snap["dirty_files"])

            # Commit cleanly -> snapshot captures diff stats and pushes branch to origin
            _git(pa, "add", ".")
            _git(pa, "commit", "-m", "implement feature 202")
            snap = worktree.snapshot_evidence(
                pa, base_sha=base_sha, test_exit_code=0, push_remote=True
            )
            self.assertTrue(snap["clean"])
            self.assertEqual(snap["dirty_count"], 0)
            self.assertEqual(snap["commits_ahead"], 1)
            self.assertEqual(snap["remote_pushed_sha"], snap["head_sha"])
            self.assertEqual(snap["test_exit_code"], 0)
            self.assertIn("2 files", snap["diff_summary"])

            # Cross-device handoff on Host B: fetches wb/t-task-202 at pushed SHA
            wt_b = worktree.ensure_worktree(
                repo_b,
                "task-202",
                expected_head_sha=snap["remote_pushed_sha"],
                remote_pushed_sha=snap["remote_pushed_sha"],
                roots=[str(host_b_root)],
            )
            self.assertTrue(wt_b["created"])
            self.assertEqual(wt_b["head_sha"], snap["head_sha"])
            self.assertEqual(
                (Path(wt_b["worktree_path"]) / "app.py").read_text(encoding="utf-8"),
                "VALUE = 42\n",
            )

    def test_safe_link_hooks_blocks_secrets_and_links_cache_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "web-ui"
            _init_repo(repo)
            (repo / ".env").write_text("API_KEY=secret\n", encoding="utf-8")
            (repo / ".env.local").write_text("TOKEN=secret\n", encoding="utf-8")
            (repo / "tls.key").write_text("PRIVATE\n", encoding="utf-8")
            (repo / "vendor_cache").mkdir()
            (repo / "vendor_cache" / "marker.txt").write_text("shared-cache", encoding="utf-8")

            wt = worktree.ensure_worktree(
                repo,
                "task-link",
                roots=[str(root)],
                link_hooks=[".env", ".env.local", "tls.key", "../escape", "vendor_cache"],
            )
            wt_path = Path(wt["worktree_path"])
            self.assertFalse((wt_path / ".env").exists())
            self.assertFalse((wt_path / ".env.local").exists())
            self.assertFalse((wt_path / "tls.key").exists())
            self.assertIn("vendor_cache", wt["linked"])
            self.assertEqual(
                (wt_path / "vendor_cache" / "marker.txt").read_text(encoding="utf-8"),
                "shared-cache",
            )

    def test_merge_ff_squash_conflict_and_prune_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "merge-demo"
            _init_repo(repo)

            # 1. Fast-forward merge + clean prune
            wt1 = worktree.ensure_worktree(repo, "task-ff", roots=[str(root)])
            p1 = Path(wt1["worktree_path"])
            (p1 / "ff.py").write_text("FF = True\n", encoding="utf-8")
            _git(p1, "add", "ff.py")
            _git(p1, "commit", "-m", "add ff.py")

            # Dirty main checkout MUST block merge
            (repo / "dirty_main.txt").write_text("unsaved", encoding="utf-8")
            blocked = worktree.merge_worktree(
                repo, wt1["branch_name"], mode="merge_ff", worktree_path=p1
            )
            self.assertFalse(blocked["ok"])
            self.assertEqual(blocked["state"], "conflict")
            (repo / "dirty_main.txt").unlink()

            # Refuses to switch developer checkout away from another active branch
            _git(repo, "checkout", "-b", "dev-wip")
            wrong_br = worktree.merge_worktree(
                repo, wt1["branch_name"], target_branch="main", mode="merge_ff", worktree_path=p1
            )
            self.assertFalse(wrong_br["ok"])
            self.assertEqual(wrong_br["state"], "conflict")
            self.assertEqual(_git(repo, "rev-parse", "--abbrev-ref", "HEAD"), "dev-wip")
            _git(repo, "checkout", "main")
            _git(repo, "branch", "-d", "dev-wip")

            # Refuses to merge onto detached HEAD
            head_sha = _git(repo, "rev-parse", "HEAD")
            _git(repo, "checkout", "--detach", head_sha)
            detached_res = worktree.merge_worktree(
                repo, wt1["branch_name"], mode="merge_ff", worktree_path=p1
            )
            self.assertFalse(detached_res["ok"])
            self.assertEqual(detached_res["state"], "conflict")
            _git(repo, "checkout", "main")

            merged = worktree.merge_worktree(
                repo, wt1["branch_name"], mode="merge_ff", worktree_path=p1
            )
            self.assertTrue(merged["ok"])
            self.assertEqual(merged["state"], "merged")
            self.assertTrue((repo / "ff.py").is_file())

            # Non-forced prune refuses if dirty, succeeds once clean
            (p1 / "temp.txt").write_text("uncommitted", encoding="utf-8")
            deny_prune = worktree.prune_worktree(repo, p1, wt1["branch_name"], force=False)
            self.assertFalse(deny_prune["ok"])
            (p1 / "temp.txt").unlink()

            ok_prune = worktree.prune_worktree(repo, p1, wt1["branch_name"], force=False)
            self.assertTrue(ok_prune["ok"])
            self.assertEqual(ok_prune["state"], "pruned")
            self.assertTrue(ok_prune["branch_deleted"])
            self.assertFalse(p1.exists())

            # Refuses to prune the main repository itself
            deny_main = worktree.prune_worktree(repo, repo, "main", force=True)
            self.assertFalse(deny_main["ok"])

            # 2. Squash merge across diverged main + force_branch_delete prune
            wt2 = worktree.ensure_worktree(repo, "task-sq", roots=[str(root)])
            p2 = Path(wt2["worktree_path"])
            (p2 / "sq.py").write_text("SQ = 1\n", encoding="utf-8")
            _git(p2, "add", "sq.py")
            _git(p2, "commit", "-m", "sq commit 1")
            (p2 / "sq.py").write_text("SQ = 2\n", encoding="utf-8")
            _git(p2, "add", "sq.py")
            _git(p2, "commit", "-m", "sq commit 2")

            # Advance main on a disjoint file so --ff-only would fail, --squash succeeds
            (repo / "other.py").write_text("OTHER = 1\n", encoding="utf-8")
            _git(repo, "add", "other.py")
            _git(repo, "commit", "-m", "advance main")

            ff_fail = worktree.merge_worktree(
                repo, wt2["branch_name"], mode="merge_ff", worktree_path=p2
            )
            self.assertFalse(ff_fail["ok"])

            sq_ok = worktree.merge_worktree(
                repo,
                wt2["branch_name"],
                mode="merge_squash",
                worktree_path=p2,
                commit_message="Squash task-sq",
            )
            self.assertTrue(sq_ok["ok"])
            self.assertEqual((repo / "sq.py").read_text(encoding="utf-8"), "SQ = 2\n")
            pr2 = worktree.prune_worktree(
                repo, p2, wt2["branch_name"], force=False, force_branch_delete=True
            )
            self.assertTrue(pr2["ok"])
            self.assertTrue(pr2["branch_deleted"])

            # 3. Real merge conflict aborts cleanly without leaving main dirty
            wt3 = worktree.ensure_worktree(repo, "task-conf", roots=[str(root)])
            p3 = Path(wt3["worktree_path"])
            (p3 / "app.py").write_text("VALUE = 'branch'\n", encoding="utf-8")
            _git(p3, "add", "app.py")
            _git(p3, "commit", "-m", "branch edit")
            (repo / "app.py").write_text("VALUE = 'main'\n", encoding="utf-8")
            _git(repo, "add", "app.py")
            _git(repo, "commit", "-m", "main edit")

            conf = worktree.merge_worktree(
                repo, wt3["branch_name"], mode="merge_squash", worktree_path=p3
            )
            self.assertFalse(conf["ok"])
            self.assertEqual(conf["state"], "conflict")
            self.assertEqual(_git(repo, "status", "--porcelain"), "")

            # Owner discard removes dirty worktree and branch cleanly
            (p3 / "scratch.tmp").write_text("discard me", encoding="utf-8")
            disc = worktree.prune_worktree(repo, p3, wt3["branch_name"], force=True)
            self.assertTrue(disc["ok"])
            self.assertTrue(disc["branch_deleted"])
            self.assertFalse(p3.exists())

    def test_wake_runner_hooks_agent_mcp_dirty_gate_and_execute_ops(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "repos"
            state = base / "state"
            state.mkdir()
            repo = root / "alpha-proj"
            base_sha = _init_repo(repo)

            # Mini fake agent script executed by real subprocess.Popen inside the locked worktree
            worker_script = base / "fake_agent.py"
            worker_script.write_text(
                "import json, os, pathlib, subprocess, sys\n"
                "cwd = pathlib.Path.cwd()\n"
                "(cwd / 'feature.py').write_text('DONE = True\\n', encoding='utf-8')\n"
                "subprocess.run(['git', 'add', 'feature.py'], cwd=str(cwd), check=True)\n"
                "subprocess.run(['git', 'commit', '-m', 'agent work'], cwd=str(cwd), check=True)\n"
                "meta = {\n"
                "  'cwd': str(cwd),\n"
                "  'wt_path': os.environ.get('WORKBENCH_WORKTREE_PATH', ''),\n"
                "  'wt_branch': os.environ.get('WORKBENCH_WORKTREE_BRANCH', ''),\n"
                "  'wt_base': os.environ.get('WORKBENCH_WORKTREE_BASE_SHA', ''),\n"
                "  'has_paid_key': 'OPENAI_API_KEY' in os.environ,\n"
                "}\n"
                "(pathlib.Path(os.environ['CAPTURE_FILE'])).write_text("
                "json.dumps(meta), encoding='utf-8')\n",
                encoding="utf-8",
            )
            capture_file = base / "capture.json"

            cfg = {
                "label": "DevHost",
                "principals": {"agy": "dev-agy", "reviewer": "dev-reviewer"},
                "assignments": {"agy": "standing-agy", "reviewer": "standing-rev"},
                "roots": [str(root)],
                "wake_runner": {
                    "enabled": True,
                    "worktree_enabled": True,
                    "timeout_seconds": 60,
                    "poll_interval_seconds": 0.1,
                    "agents": {
                        "agy": {"enabled": True, "exe": sys.executable},
                        "reviewer": {"enabled": True, "exe": sys.executable},
                    },
                },
            }
            (state / "settings.json").write_text(json.dumps(cfg), encoding="utf-8")

            job = {
                "assignment_id": "wake-wt-1",
                "task_id": "task-wt-1",
                "title": "Add feature to alpha-proj",
                "project_title": "alpha-proj",
                "status": "pending",
            }
            calls = []
            inbox_open = [True]

            def fake_call(c, a, action, data):
                calls.append((a, action, data))
                if action == "inbox":
                    return {"assignments": [job] if inbox_open[0] else []}
                if action == "claim":
                    return {"assignment_id": data["assignment_id"]}
                if action == "report":
                    return {"event_id": "ev-1", "assignment_id": data["assignment_id"]}
                if action == "heartbeat":
                    return {"control": {"action": "continue"}}
                if action == "worktree_sync":
                    return {"executor_id": "dev-agy", "worktree": data}
                if action == "submit_deliverable":
                    return {
                        "deliverable_id": "dlv-1",
                        "worktree_evidence": data.get("worktree_evidence"),
                    }
                return {}

            def fake_build_cmd(
                agent,
                exe,
                prompt,
                config,
                j,
                agent_cfg,
                *,
                timeout_override=None,
                cwd_override=None,
            ):
                inbox_open[0] = False  # simulate agent finalizing cleanly during run
                return [sys.executable, str(worker_script)], (cwd_override or str(repo)), 60

            with (
                mock.patch.object(wake_runner, "state_dir", return_value=state),
                mock.patch.object(bridge, "state_dir", return_value=state),
                mock.patch.object(wake_runner, "settings", return_value=cfg),
                mock.patch.object(wake_runner, "build_command", side_effect=fake_build_cmd),
                mock.patch.dict(
                    os.environ,
                    {"CAPTURE_FILE": str(capture_file), "OPENAI_API_KEY": "sk-secret-123456"},
                ),
            ):
                res = wake_runner.execute_assignment("agy", "wake-wt-1", call=fake_call)

            self.assertEqual(res["status"], "completed")
            captured = json.loads(capture_file.read_text(encoding="utf-8"))
            self.assertEqual(captured["wt_branch"], "wb/t-task-wt-1")
            self.assertEqual(captured["wt_base"], base_sha)
            self.assertFalse(captured["has_paid_key"])
            self.assertEqual(Path(captured["cwd"]).resolve(), Path(captured["wt_path"]).resolve())

            wt_syncs = [d for _, act, d in calls if act == "worktree_sync"]
            self.assertGreaterEqual(len(wt_syncs), 2)
            self.assertEqual(wt_syncs[0]["state"], "active")
            self.assertEqual(wt_syncs[-1]["state"], "awaiting_review")
            self.assertEqual(wt_syncs[-1]["dirty_count"], 0)
            self.assertIn("1 files", wt_syncs[-1]["diff_summary"])

            # Verify agent_mcp anti-fake-done gate on the real worktree
            agent_mcp_mod = _load_agent_mcp()
            wt_dir = Path(captured["wt_path"])
            (wt_dir / "dirty_leftover.py").write_text("DIRTY = 1\n", encoding="utf-8")
            with (
                mock.patch.object(agent_mcp_mod, "settings", return_value=cfg),
                mock.patch.object(agent_mcp_mod, "state_dir", return_value=state),
                mock.patch.object(agent_mcp_mod, "http_call", side_effect=fake_call),
                mock.patch.dict(
                    os.environ,
                    {
                        "WORKBENCH_WORKTREE_PATH": str(wt_dir),
                        "WORKBENCH_WORKTREE_BASE_SHA": base_sha,
                        "WORKBENCH_REPO_KEY": "alpha-proj",
                    },
                ),
            ):
                mcp_srv = agent_mcp_mod.server("agy")
                # Locate registered tools via FastMCP / MCPServer tool manager
                tool_fn_dlv = mcp_srv._tool_manager._tools["submit_deliverable"].fn
                tool_fn_rp = mcp_srv._tool_manager._tools["report_progress"].fn
                with self.assertRaises(ValueError) as dlv_err:
                    tool_fn_dlv(
                        assignment_id="wake-wt-1", title="Demo", artifact_ref="wb/t-task-wt-1"
                    )
                self.assertIn("dirty_leftover.py", str(dlv_err.exception))

                with self.assertRaises(ValueError) as rp_err:
                    tool_fn_rp(
                        checkpoint_id="chk-1",
                        summary="已完成全部功能开发并通过单元测试验证",
                        done="已经完成功能开发并且通过全部单元测试验证",
                        assignment_id="wake-wt-1",
                        final=True,
                    )
                self.assertIn("dirty_leftover.py", str(rp_err.exception))

                # Clean dirty file -> submit_deliverable passes with verified worktree_evidence
                (wt_dir / "dirty_leftover.py").unlink()
                dlv_res = tool_fn_dlv(
                    assignment_id="wake-wt-1", title="Demo", artifact_ref="wb/t-task-wt-1"
                )
                self.assertEqual(dlv_res["worktree_evidence"]["branch_name"], "wb/t-task-wt-1")
                self.assertEqual(dlv_res["worktree_evidence"]["dirty_count"], 0)
                self.assertEqual(dlv_res["worktree_evidence"]["base_sha"], base_sha)

            # Verify read-only review run binds cwd directly to the local worktree path
            rev_job = {
                "assignment_id": "wake-rev-1",
                "task_id": "task-wt-1",
                "origin": "workbench.review",
                "review_context": {"deliverable_id": "dlv-1", "deliverable_title": "Demo"},
                "worktree": {
                    "host_id": "DevHost",
                    "repo_key": "alpha-proj",
                    "branch_name": "wb/t-task-wt-1",
                    "worktree_path": str(wt_dir),
                    "base_sha": base_sha,
                },
            }
            rev_wt = wake_runner._prepare_task_worktree(
                cfg, "reviewer", rev_job, {}, fake_call, is_review_run=True
            )
            self.assertIsNotNone(rev_wt)
            self.assertTrue(rev_wt["is_review_wt"])
            self.assertEqual(Path(rev_wt["worktree_path"]).resolve(), wt_dir.resolve())

            # Verify execute_worktree_ops runs merge_requested + prune_requested and syncs back
            op_syncs = []

            def ops_call(c, a, action, data):
                if action == "worktree_ops":
                    return {
                        "ops": [
                            {
                                "task_id": "task-wt-1",
                                "task_title": "Add feature",
                                "repo_key": "alpha-proj",
                                "branch_name": "wb/t-task-wt-1",
                                "worktree_path": str(wt_dir),
                                "base_ref": "main",
                                "state": "merge_requested",
                                "requested_action": "merge_ff",
                            }
                        ]
                    }
                if action == "worktree_sync":
                    op_syncs.append(data)
                    return {"executor_id": "dev-agy", "worktree": data}
                return {}

            merged_ops = worktree.execute_worktree_ops(cfg, "agy", call=ops_call)
            self.assertEqual(len(merged_ops), 1)
            self.assertEqual(merged_ops[0]["state"], "merged")
            self.assertTrue((repo / "feature.py").is_file())
            self.assertEqual(op_syncs[-1]["state"], "merged")
            self.assertTrue(op_syncs[-1]["clear_request"])

            def prune_call(c, a, action, data):
                if action == "worktree_ops":
                    return {
                        "ops": [
                            {
                                "task_id": "task-wt-1",
                                "repo_key": "alpha-proj",
                                "branch_name": "wb/t-task-wt-1",
                                "worktree_path": str(wt_dir),
                                "state": "prune_requested",
                                "requested_action": "prune",
                            }
                        ]
                    }
                if action == "worktree_sync":
                    op_syncs.append(data)
                    return {"executor_id": "dev-agy", "worktree": data}
                return {}

            pruned_ops = worktree.execute_worktree_ops(cfg, "agy", call=prune_call)
            self.assertEqual(len(pruned_ops), 1)
            self.assertEqual(pruned_ops[0]["state"], "pruned")
            self.assertFalse(wt_dir.exists())
            self.assertEqual(op_syncs[-1]["state"], "pruned")


if __name__ == "__main__":
    unittest.main()
