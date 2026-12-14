"""交单纪律与防污染护栏单元测试：验证 agent_mcp、wake_runner 与 sources 的硬拦截和人话翻译。"""
import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import sources
import wake_runner


class TestHandinDiscipline(unittest.TestCase):
    def test_humanize_wake_failure_translates_common_errors_to_plain_chinese(self):
        # 1. 登录过期超时
        msg_auth = wake_runner.humanize_wake_failure(
            "agy", 1, "Waiting for authentication (timeout 60s)... Error: authentication timed out"
        )
        self.assertIn("登录过期", msg_auth)
        self.assertIn("重新登录", msg_auth)

        # 2. 无头 read_file 权限被拦截
        msg_perm = wake_runner.humanize_wake_failure(
            "agy", 0, 'jetski: no output produced — a tool required the "read_file" permission ... auto-denied'
        )
        self.assertIn("无头权限拦截", msg_perm)
        self.assertIn("settings.json", msg_perm)

        # 3. Codex 模型不兼容
        msg_model = wake_runner.humanize_wake_failure(
            "codex", 1, "ERROR: The 'gpt-6.2-astra' model is not supported when using Codex with a ChatGPT account"
        )
        self.assertIn("模型不兼容", msg_model)

        # 4. CLI 参数不兼容
        msg_arg = wake_runner.humanize_wake_failure(
            "codex", 2, "error: unexpected argument '--full-auto' found"
        )
        self.assertIn("参数不兼容", msg_arg)

        # 5. 超时收尾
        msg_to = wake_runner.humanize_wake_failure("agy", 124, "timed out after 3600s", stop_reason="hard_timeout")
        self.assertIn("超时", msg_to)

        # 6. 异常崩溃
        msg_crash = wake_runner.humanize_wake_failure("agy", 4294967295, "exit=4294967295")
        self.assertIn("异常退出", msg_crash)
        self.assertNotIn("技术参考：exit=4294967295", msg_crash)

    def test_sources_resolve_excludes_scratch_and_bogus_non_repo_dirs(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for bad in ("_scratch", "_archive", "local", "w", "仓库与分支"):
                p = root / bad / "note.md"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("demo", encoding="utf-8")
                self.assertIsNone(sources.project_file(str(p), None, [root]), f"{bad} 不应被识别为正式项目仓库")

            good_repo = root / "Chinese Stock Dog"
            (good_repo / ".git").mkdir(parents=True, exist_ok=True)
            good_file = good_repo / "src" / "main.js"
            good_file.parent.mkdir(parents=True, exist_ok=True)
            good_file.write_text("console.log(1);", encoding="utf-8")
            resolved = sources.project_file(str(good_file), None, [root])
            self.assertEqual(resolved, ("Chinese Stock Dog", "src/main.js"))

    def test_agent_mcp_blocks_standing_card_handin_and_raw_error_dumps(self):
        try:
            import agent_mcp
        except Exception as exc:
            self.skipTest(f"mcp runtime unavailable in this Python env: {exc}")

        with tempfile.TemporaryDirectory() as td:
            state = Path(td)
            fake_cfg = {
                "assignments": {"agy": "standing-aid-001"},
                "url": "http://127.0.0.1:9",
            }
            orig_state_dir = agent_mcp.state_dir
            orig_settings = agent_mcp.settings
            agent_mcp.state_dir = lambda: state
            agent_mcp.settings = lambda: fake_cfg
            try:
                srv = agent_mcp.server("agy")
                tools = {t.name: t for t in srv._tool_manager.list_tools()}
                rp = tools["report_progress"].fn

                # 1. 禁止把【交单】发到设备聚合卡
                with self.assertRaises(ValueError) as ctx1:
                    rp(checkpoint_id="c1", summary="【交单】完成了独立站发布", assignment_id="standing-aid-001", final=False)
                self.assertIn("设备聚合卡", str(ctx1.exception))

                # 2. 禁止在业务单 final=True 时直接粘贴机器报错堆栈
                with self.assertRaises(ValueError) as ctx2:
                    rp(
                        checkpoint_id="c2",
                        summary="Traceback (most recent call last): exit=4294967295",
                        done="本轮自动执行已结束但遇到异常报错",
                        assignment_id="biz-aid-999",
                        final=True,
                    )
                self.assertIn("严禁直接粘贴原始机器报错", str(ctx2.exception))

                # 3. 禁止在 final=True 时提交过短敷衍摘要
                with self.assertRaises(ValueError) as ctx3:
                    rp(checkpoint_id="c3", summary="改完了", done="ok", assignment_id="biz-aid-999", final=True)
                self.assertIn("太简略", str(ctx3.exception))

                # 4. 规范中文人话交单应放行入队
                ok = rp(
                    checkpoint_id="c4",
                    summary="1) 定位登录态失效根因；2) 修复重试与人话提示；3) 全量单测通过。",
                    done="已完成差事专员登录容错修复并验证上线，功能恢复正常。",
                    assignment_id="biz-aid-999",
                    final=True,
                )
                self.assertEqual(ok["state"], "queued")
            finally:
                agent_mcp.state_dir = orig_state_dir
                agent_mcp.settings = orig_settings


if __name__ == "__main__":
    unittest.main()
