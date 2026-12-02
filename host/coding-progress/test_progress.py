import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from bridge import TransportError, database, flush, scan
from sources import check_name, parse


class CodingProgress(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name).resolve()
        self.root = self.home / "projects"
        self.repo = self.root / "example"
        (self.repo / ".git").mkdir(parents=True)
        self.stamp = datetime.now(timezone.utc).isoformat()
        self.file = str(self.repo / "edit.py")

    def test_codex_completed_and_check(self):
        def item(**kwargs):
            return {"type": "event_msg", "timestamp": self.stamp, "payload": {"type": "item_completed", "item": dict(id="1", **kwargs)}}
        row = item(type="FileChange", status="completed", changes={self.file: {"diff": "PRIVATE"}})
        self.assertEqual(parse("codex", row, {}, (self.root,))[0][2:], ("example", "已修改", "edit.py"))
        row = item(type="CommandExecution", command=["pwsh", "-Command", "python -m pytest tests/foo.py"],
                   cwd=str(self.repo), exit_code=1, aggregated_output="PRIVATE")
        self.assertEqual(parse("codex", row, {}, (self.root,))[0][3:], ("检查失败", "python -m pytest"))
        self.assertIsNone(check_name("rg pytest test.py"))
        self.assertIsNone(check_name("pytest ; echo done"))
        self.assertIsNone(check_name("python -m pytest --collect-only"))

    def test_claude_pairs_result_and_isolates_sensitive_paths(self):
        ctx = {}
        def use(path, key):
            return {"type": "assistant", "cwd": str(self.repo), "message": {"content": [
                {"type": "tool_use", "name": "Edit", "id": key, "input": {"file_path": path, "new_string": "PRIVATE"}}]}}
        def result(key, error):
            return {"type": "user", "timestamp": self.stamp, "message": {"content": [
                {"type": "tool_result", "tool_use_id": key, "is_error": error, "content": "PRIVATE"}]}}
        for key, path, error, expected in [
            ("a", self.file, True, 0), ("b", self.file, False, 1), ("c", str(self.repo / "credentials.json"), False, 0),
            ("d", str(self.home / "private.py"), False, 0)]:
            self.assertFalse(parse("claude", use(path, key), ctx, (self.root,)))
            events = parse("claude", result(key, error), ctx, (self.root,))
            self.assertEqual(len(events), expected)
            self.assertNotIn("PRIVATE", str(events) + str(ctx))

    def test_agy_quoted_path_and_idle(self):
        row = {"created_at": self.stamp, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "step_index": 3,
               "tool_calls": [{"name": "edit_file", "args": {"Path": json.dumps(self.file), "Replacement": "PRIVATE"}}]}
        self.assertEqual(parse("agy", row, {}, (self.root,))[0][2:], ("example", "发起文件编辑", "edit.py"))
        self.assertFalse(parse("agy", {"status": "CASCADE_RUN_STATUS_IDLE"}, {}, (self.root,)))

    def test_incremental_and_retry_after_lost_ack(self):
        session = str(uuid4())
        path = self.home / ".codex" / "sessions" / "2026" / "12" / "01" / ("rollout-" + session + ".jsonl")
        path.parent.mkdir(parents=True)
        def line(key):
            return json.dumps({"type": "event_msg", "timestamp": self.stamp, "payload": {"type": "item_completed",
                              "item": {"id": key, "type": "FileChange", "changes": {self.file: {}}, "status": "completed"}}}).encode()
        path.write_bytes(line("one") + b"\n" + line("two"))
        with database(self.home / "queue.sqlite") as db:
            self.assertEqual(scan(db, self.home, (self.root,))["batches"], 1)
            self.assertEqual(scan(db, self.home, (self.root,))["batches"], 0)
            db.execute("INSERT INTO links VALUES('codex',?,'business')", (session,))
            db.commit()
            with path.open("ab") as out:
                out.write(b"\n")
            self.assertEqual(scan(db, self.home, (self.root,))["batches"], 1)
            received = {}
            def endpoint(config, agent, action, data):
                if action == "inbox":
                    return {"assignments": [{"assignment_id": "feed", "status": "leased"},
                                            {"assignment_id": "business", "status": "leased"}]}
                key = data["idempotency_key"]
                if key not in received:
                    received[key] = dict(data)
                    if len(received) == 1:
                        raise TransportError("lost acknowledgment")
                self.assertEqual(received[key], data)
                return {"event_id": key, "assignment_id": data["assignment_id"]}
            config = {"assignments": {"codex": "feed"}}
            self.assertTrue(flush(db, config, endpoint)["errors"])
            self.assertEqual(flush(db, config, endpoint)["sent"], 2)
            self.assertEqual({q["assignment_id"] for q in received.values()}, {"feed", "business"})
            self.assertFalse(any(q["final"] for q in received.values()))
            self.assertEqual(flush(db, config, endpoint)["sent"], 0)

    def test_revoked_assignment_never_falls_back_to_feed(self):
        config = {"assignments": {"codex": "feed"}}
        calls = []
        def endpoint(config, agent, action, data):
            if action == "inbox":
                return {"assignments": [{"assignment_id": "feed", "status": "leased"}]}
            calls.append(data["assignment_id"])
            if data["assignment_id"] == "revoked":
                raise TransportError(404)
            return {"assignment_id": "feed", "event_id": "delivered"}
        with database(self.home / "queue.sqlite") as db:
            for target in ("revoked", "feed"):
                db.execute("INSERT INTO outbox(id,agent,assignment,body) VALUES(?,'codex',?,'progress')", (target, target))
            db.commit()
            self.assertEqual(flush(db, config, endpoint)["sent"], 1)
            self.assertEqual(flush(db, config, endpoint)["sent"], 0)
            self.assertEqual(calls, ["revoked", "feed"])
            self.assertEqual(db.execute("SELECT error FROM outbox WHERE id='revoked'").fetchone()[0], "404")


if __name__ == "__main__":
    unittest.main()
