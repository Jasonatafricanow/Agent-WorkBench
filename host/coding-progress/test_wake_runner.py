"""Unit tests for wake_runner prompt building, command construction, and standing-card exclusion."""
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


if __name__ == "__main__":
    unittest.main()
