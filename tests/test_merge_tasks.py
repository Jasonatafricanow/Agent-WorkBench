"""Tests for atomic task merging (`op: "merge_tasks"`) and its Owner Console form."""
import base64
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

from test_framework import Base

from workdesk.errors import EvidenceRequired, InvalidOperation, VersionConflict
from workdesk.http_api import WorkbenchApp, make_handler
from workdesk.owner_ui import csrf_value
from workdesk.storage import connect

OWNER_TOKEN = "o" * 24


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class MergeTasksTests(Base):
    def setUp(self):
        super().setUp()
        self.app = WorkbenchApp(
            self.db,
            host_token="t" * 32,
            dashboard_token="d" * 20,
            dashboard_workspace="ws",
            dashboard_principal="owner",
            clock=self.clock,
            owner_token=OWNER_TOKEN,
        )
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_port}"
        self.owner_auth = "Basic " + base64.b64encode(b"me:" + OWNER_TOKEN.encode()).decode()
        self.opener = urllib.request.build_opener(NoRedirect)

    def _create(self, title: str, **extra) -> tuple[str, int]:
        res = self.app.tasks.apply(
            actor=self.owner,
            idempotency_key=f"mk-{title}-{extra.get('key', '')}",
            operations=[{
                "op": "create_task",
                "title": title,
                "state": extra.pop("state", "READY"),
                "goal": extra.pop("goal", ""),
                "next_action": extra.pop("next_action", ""),
                "evidence_type": "explicit_user",
                "source_ref": "cli://test",
                "reason": "test setup",
            }],
        )[0]
        return res["task_id"], res["version"]

    def test_merge_tasks_relocates_records_and_cancels_source(self):
        src_id, src_v = self._create("重复的旧任务", goal="旧目标", next_action="旧下一步")
        tgt_id, tgt_v = self._create("主保留任务", goal="主目标", next_action="主下一步")
        other_id, _ = self._create("外部依赖任务")

        # Add progress, focus, deliverable, commitment, scheduled reminder, and two dependencies (one direct link, one external)
        self.app.tasks.apply(
            actor=self.owner,
            idempotency_key="setup-children",
            operations=[
                {"op": "append_progress", "task_id": src_id, "expected_version": src_v,
                 "text": "旧任务已做完第一步", "evidence_type": "explicit_user", "source_ref": "cli://test"},
                {"op": "set_focus", "slot": "NOW", "task_id": src_id,
                 "evidence_type": "explicit_user", "source_ref": "cli://test"},
                {"op": "register_deliverable", "task_id": src_id, "title": "旧方案文档",
                 "artifact_ref": "docs/old.md", "evidence_type": "explicit_user", "source_ref": "cli://test"},
                {"op": "record_commitment", "task_id": src_id, "promisor_id": "owner",
                 "promise_text": "周五前交付", "evidence_type": "explicit_user", "source_ref": "cli://test"},
                {"op": "set_reminder", "task_id": src_id, "local_at": "2026-12-20T17:00",
                 "timezone": "Asia/Shanghai", "kind": "followup", "evidence_type": "explicit_user", "source_ref": "cli://test"},
            ],
        )
        with connect(self.db) as conn:
            conn.execute(
                """INSERT INTO dependencies(id,workspace_id,task_id,kind,awaited_outcome,related_task_id,status,created_at)
                   VALUES('dep-direct','ws',?,'prerequisite_task','direct link',?,'open','2026-12-10T00:00:00Z'),
                         ('dep-ext','ws',?,'prerequisite_task','ext link',?,'open','2026-12-10T00:00:00Z')""",
                (src_id, tgt_id, src_id, other_id),
            )
            conn.commit()

        (cur_src_v,), = self.q("SELECT version FROM tasks WHERE id=?", src_id)
        out = self.app.tasks.apply(
            actor=self.owner,
            idempotency_key="merge-1",
            operations=[{
                "op": "merge_tasks",
                "task_id": src_id,
                "expected_version": cur_src_v,
                "target_task_id": tgt_id,
                "evidence_type": "explicit_user",
                "source_ref": "cli://merge",
                "reason": "两张卡说的是同一件事",
            }],
        )[0]

        self.assertEqual(out["source_task_id"], src_id)
        self.assertEqual(out["target_task_id"], tgt_id)
        self.assertEqual(out["source_state"], "CANCELLED")
        self.assertEqual(out["moved"]["deliverables"], 1)
        self.assertEqual(out["moved"]["commitments"], 1)
        self.assertEqual(out["moved"]["reminders"], 1)
        self.assertEqual(out["moved"]["dependencies"], 1)

        # Source is cancelled, cleared from focus, and points to target
        (s_state, s_summary, s_ver), = self.q("SELECT state, done_summary, version FROM tasks WHERE id=?", src_id)
        self.assertEqual(s_state, "CANCELLED")
        self.assertIn(tgt_id, s_summary)
        self.assertEqual(s_ver, cur_src_v + 1)
        self.assertEqual(self.q("SELECT slot FROM task_focus WHERE task_id=?", src_id), [])

        # Target received summary, bumped version, and all moved child records
        (t_state, t_summary, t_ver), = self.q("SELECT state, done_summary, version FROM tasks WHERE id=?", tgt_id)
        self.assertEqual(t_state, "READY")
        self.assertEqual(t_ver, tgt_v + 1)
        self.assertIn("重复的旧任务", t_summary)
        self.assertIn("旧任务已做完第一步", t_summary)
        self.assertIn("两张卡说的是同一件事", t_summary)
        self.assertEqual(self.q("SELECT task_id FROM deliverables WHERE title='旧方案文档'"), [(tgt_id,)])
        self.assertEqual(self.q("SELECT task_id FROM commitments WHERE promise_text='周五前交付'"), [(tgt_id,)])
        self.assertEqual(self.q("SELECT task_id FROM reminders WHERE kind='followup'"), [(tgt_id,)])
        self.assertEqual(self.q("SELECT status FROM dependencies WHERE id='dep-direct'"), [("cancelled",)])
        self.assertEqual(self.q("SELECT task_id, related_task_id, status FROM dependencies WHERE id='dep-ext'"),
                         [(tgt_id, other_id, "open")])

    def test_merge_tasks_validation_guards(self):
        a_id, a_v = self._create("任务A")
        b_id, b_v = self._create("任务B")

        # Self merge rejected
        with self.assertRaises(InvalidOperation):
            self.app.tasks.apply(
                actor=self.owner,
                idempotency_key="merge-self",
                operations=[{
                    "op": "merge_tasks", "task_id": a_id, "expected_version": a_v,
                    "target_task_id": a_id, "evidence_type": "explicit_user",
                    "source_ref": "cli://m", "reason": "self",
                }],
            )

        # Weak evidence rejected
        with self.assertRaises(EvidenceRequired):
            self.app.tasks.apply(
                actor=self.owner,
                idempotency_key="merge-weak",
                operations=[{
                    "op": "merge_tasks", "task_id": a_id, "expected_version": a_v,
                    "target_task_id": b_id, "evidence_type": "inferred",
                    "source_ref": "cli://m", "reason": "inferred",
                }],
            )

        # Wrong version rejected
        with self.assertRaises(VersionConflict):
            self.app.tasks.apply(
                actor=self.owner,
                idempotency_key="merge-stale",
                operations=[{
                    "op": "merge_tasks", "task_id": a_id, "expected_version": a_v + 99,
                    "target_task_id": b_id, "evidence_type": "explicit_user",
                    "source_ref": "cli://m", "reason": "stale",
                }],
            )

        # Merging into a cancelled target rejected
        self.app.tasks.apply(
            actor=self.owner,
            idempotency_key="cancel-b",
            operations=[{
                "op": "transition", "task_id": b_id, "expected_version": b_v,
                "to": "CANCELLED", "evidence_type": "explicit_user",
                "source_ref": "cli://c", "reason": "cancel b",
            }],
        )
        with self.assertRaises(InvalidOperation):
            self.app.tasks.apply(
                actor=self.owner,
                idempotency_key="merge-into-cancelled",
                operations=[{
                    "op": "merge_tasks", "task_id": a_id, "expected_version": a_v,
                    "target_task_id": b_id, "evidence_type": "explicit_user",
                    "source_ref": "cli://m", "reason": "into cancelled",
                }],
            )

    def test_owner_console_merge_form_renders_and_redirects_to_target(self):
        src_id, src_v = self._create("待被合并的卡")
        tgt_id, _ = self._create("合并目标卡")

        with urllib.request.urlopen(
            urllib.request.Request(f"{self.base}/task/{src_id}", headers={"Authorization": self.owner_auth}),
            timeout=10,
        ) as r:
            html = r.read().decode("utf-8")
        self.assertIn("将本任务合并到另一任务", html)
        self.assertIn(tgt_id, html)

        data = urllib.parse.urlencode({
            "csrf": csrf_value(OWNER_TOKEN),
            "nonce": "merge-ui-1",
            "back": f"/task/{src_id}",
            "action": "merge_task",
            "task_id": src_id,
            "version": str(src_v),
            "target_task_id": tgt_id,
            "reason": "网页一键合并",
        }).encode()
        req = urllib.request.Request(
            f"{self.base}/owner/ops",
            data=data,
            headers={
                "Authorization": self.owner_auth,
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        try:
            r = self.opener.open(req, timeout=10)
            status, location = r.status, r.headers.get("Location")
        except urllib.error.HTTPError as exc:
            status, location = exc.code, exc.headers.get("Location")

        self.assertEqual(status, 303)
        self.assertIsNotNone(location)
        self.assertTrue(location.startswith(f"/task/{tgt_id}?"), location)
        self.assertIn("ok=", location)

        # Source cancelled, target page shows merged info
        self.assertEqual(self.q("SELECT state FROM tasks WHERE id=?", src_id), [("CANCELLED",)])
        with urllib.request.urlopen(
            urllib.request.Request(f"{self.base}/task/{tgt_id}", headers={"Authorization": self.owner_auth}),
            timeout=10,
        ) as r:
            tgt_html = r.read().decode("utf-8")
        self.assertIn("待被合并的卡", tgt_html)
        self.assertIn("网页一键合并", tgt_html)
