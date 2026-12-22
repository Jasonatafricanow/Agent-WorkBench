"""Timeline readability: coding-progress folds per session-hour, shows what changed, translates run ends."""
import unittest

from workdesk.views import parse_progress, task_lines


def _progress(at, hour, text, actor="agy", task="task-card"):
    return {"type": "task_event", "at": at, "local_date": at[:10], "local_hour": hour, "task_id": task,
            "title": "agy 开发进度", "kind": "progress", "actor_id": actor, "reason": "",
            "task_state": "READY", "task_created_at": "2026-12-01T00:00:00Z", "source_ref": "wake-standing",
            "progress": parse_progress(text), "summary": text.splitlines()[0]}


REPORT = "【MR-Mem-pathA】分支 dev · 会话 fcaa873b\n主题：看看 MR-MEM 现在的进展\n{body}\n来源时间 x"


class TimelineReadabilityTests(unittest.TestCase):
    def test_session_reports_in_one_hour_fold_into_one_step_with_merged_facts(self):
        items = [
            _progress("2026-12-05T03:01:00Z", "2026-12-05T11", REPORT.format(body="已修改（1）：a.py\n当前焦点：旧焦点")),
            _progress("2026-12-05T03:40:00Z", "2026-12-05T11", REPORT.format(body="已修改（2）：a.py、b.py\n检查通过（1）：unittest\n当前焦点：新焦点")),
            _progress("2026-12-05T04:05:00Z", "2026-12-05T12", REPORT.format(body="已修改（1）：c.py")),
        ]
        line = task_lines(items, "2026-12-05T00:00:00Z")[0]
        steps = line["days"][0]["steps"]
        self.assertEqual(len(steps), 2)  # 11 点两次汇报合成一步，12 点另起一步
        first = steps[0]["reports"][0]
        self.assertEqual(dict((a, v) for a, v in first["facts"]),
                         {"已修改": ["a.py", "b.py"], "当前焦点": ["新焦点"], "检查通过": ["unittest"]})
        self.assertEqual(steps[0]["until"], "2026-12-05T03:40:00Z")
        # 主题只出现一次，挂在该会话最新的一步上
        self.assertEqual(first["topic"], "")
        self.assertEqual(steps[1]["reports"][0]["topic"], "看看 MR-MEM 现在的进展")

    def test_wake_run_end_becomes_a_plain_conclusion_with_raw_detail(self):
        pr = parse_progress("【自动唤醒 Run 结束】agy · exit=0\n输出摘要：[stderr] jetski: a tool required the "
                            "\"command\" permission that headless mode cannot prompt for\n状态：任务尚未结单，请检查或继续处理")
        self.assertIn("没有结单", pr["text"])
        self.assertIn("没有执行命令的权限", pr["text"])
        self.assertIn("jetski", pr["detail"])

    def test_template_openers_are_hidden_by_frequency(self):
        items = [_progress(f"2026-12-05T0{i}:00:00Z", f"2026-12-05T1{i}",
                           f"【x】会话 s{i}\n主题：This session is being continued from a previous conversation\n已修改（1）：f{i}.py",
                           task=f"t{i}") for i in range(3)]
        for line in task_lines(items, "2026-12-05T00:00:00Z"):
            self.assertEqual(line["days"][0]["steps"][0]["reports"][0]["topic"], "")


if __name__ == "__main__":
    unittest.main()


class HandInReportTests(unittest.TestCase):
    def test_agent_hand_in_becomes_the_day_summary(self):
        from workdesk.views import parse_handin
        body = "来源时间 x\n做了什么：升级客户端\n并跑了测试\n为什么：让 Workstation 能被自动唤醒\n完成了什么：7 个用例通过\n卡在：等主人确认"
        self.assertEqual(parse_handin(body), {"did": "升级客户端 并跑了测试", "why": "让 Workstation 能被自动唤醒", "done": "7 个用例通过", "stuck": "等主人确认"})
        self.assertEqual(parse_handin("普通进展一句话"), {})
        item = dict(_progress("2026-12-05T03:01:00Z", "2026-12-05T11", body, task="task-x"),
                    handin=parse_handin(body))
        day = task_lines([item], "2026-12-05T00:00:00Z")[0]["days"][0]
        self.assertEqual(day["handin"]["done"], "7 个用例通过")

    def test_handin_supports_ui_label_aliases_and_client_names_strip_fingerprints(self):
        from workdesk.dashboard import _clean_display_name, _story_names
        from workdesk.views import parse_handin

        body = "做了什么：修复前端\n遇到问题：窄屏表格挤压\n结果：全部测试通过\n下一步：提交代码"
        self.assertEqual(parse_handin(body), {
            "did": "修复前端", "trouble": "窄屏表格挤压", "done": "全部测试通过", "next": "提交代码",
        })
        names = {
            "p1": "Claude Code · 杭州主力台式机 [b9a11526]",
            "p2": "Antigravity (agy) · Workstation [18ea8f13]",
            "p3": "Claude Code · Mac Studio Home [deadbeef]",
            "owner": "主人",
        }
        short = _story_names(names, "owner")
        self.assertEqual(short["p1"], "杭州主力台式机 的 Claude Code")
        self.assertEqual(short["p2"], "Workstation 的 agy")
        self.assertEqual(short["p3"], "Mac Studio Home 的 Claude Code")
        self.assertEqual(short["owner"], "你")
        self.assertEqual(_clean_display_name("Claude Code · 杭州主力台式机 [b9a11526]"), "杭州主力台式机 的 Claude Code")
        self.assertNotIn("b9a11526", _clean_display_name("Claude Code · 杭州主力台式机 [b9a11526]"))
