"""Exercise all three native stdio clients against a disposable WorkBench and real executor HTTP routes."""
import asyncio
import json
import os
import secrets
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from bridge import AGENTS, database, flush


@unittest.skipUnless(sys.platform == "win32" and find_spec("workdesk") and find_spec("mcp") and find_spec("win32crypt"),
                     "requires the Windows bridge, MCP SDK and WorkBench package on PYTHONPATH")
class NativeTaskRouting(unittest.TestCase):
    def test_clients_accept_and_report_to_business_tasks(self):
        import win32crypt
        from mcp.client.session import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client
        from workdesk import ActorContext, DelegationProfileAdmin, SqliteTaskService, init_database
        from workdesk.executors import REPORT_WORK_CLASS, register
        from workdesk.http_api import WorkbenchApp, make_handler
        from workdesk.storage import read_snapshot, utc_now, write_transaction

        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, WORKBENCH_PROGRESS_DIR=folder):
            base = Path(folder)
            db_file = base / "server.sqlite"
            init_database(db_file)
            now = utc_now()
            with write_transaction(db_file) as c:
                c.execute("INSERT INTO principals(id,display_name,kind,created_at) VALUES('owner','Owner','human',?)", (now,))
                c.execute("INSERT INTO workspaces(id,title,owner_id,timezone,created_at) VALUES('test','Test','owner','UTC',?)", (now,))
                c.execute("INSERT INTO memberships(workspace_id,principal_id,role) VALUES('test','owner','owner')")
            owner = ActorContext("test", "owner", "owner", "cli")
            tasks = SqliteTaskService(db_file)
            DelegationProfileAdmin(db_file).publish(owner=owner, work_class=REPORT_WORK_CLASS,
                                                    max_autonomy_level="agent_supervised", allowed_actions=[])
            host = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(WorkbenchApp(db_file, host_token="test-only-" * 5)))
            threading.Thread(target=host.serve_forever, daemon=True).start()
            self.addCleanup(host.server_close)
            self.addCleanup(host.shutdown)
            cfg = {"url": "http://127.0.0.1:" + str(host.server_port), "assignments": {}}
            business = {}
            for agent in AGENTS:
                token = secrets.token_urlsafe(40)
                (base / (agent + ".dpapi")).write_bytes(win32crypt.CryptProtectData(token.encode(), "fixture", None, None, None, 0))
                register(db_file, "test", agent, agent, token)
                for kind in ("feed", "business"):
                    _, job = tasks.apply(actor=owner, idempotency_key=agent + kind, operations=[
                        dict(op="create_task", ref="t", title=agent + kind, evidence_type="explicit_user"),
                        dict(op="assign_responsibility", task_id="$t", executor_id=agent, work_class=REPORT_WORK_CLASS,
                             autonomy_level="agent_supervised", reason="test", source_ref="test:owner", evidence_type="explicit_user")])
                    if kind == "feed":
                        cfg["assignments"][agent] = job["wake_event_id"]
                    else:
                        business[agent] = (job["wake_event_id"], job["task_id"])
            (base / "settings.json").write_text(json.dumps(cfg), encoding="utf-8")
            async def exercise(agent):
                session = str(uuid4())
                params = StdioServerParameters(command=sys.executable, args=[str(Path(__file__).with_name("agent_mcp.py")), agent],
                                              env={"WORKBENCH_PROGRESS_DIR": folder})
                async with stdio_client(params) as (rx, tx), ClientSession(rx, tx) as client:
                    await client.initialize()
                    receipt = await client.call_tool("accept_assignment", {"session_id": session, "assignment_id": business[agent][0]})
                    self.assertFalse(getattr(receipt, "is_error", getattr(receipt, "isError", False)))
                    args = {"checkpoint_id": "one", "session_id": session, "summary": "milestone " + agent, "next_step": "review"}
                    for _ in range(2):
                        receipt = await client.call_tool("report_progress", args)
                        self.assertFalse(getattr(receipt, "is_error", getattr(receipt, "isError", False)))
                    # Standing progress card must reject submit_deliverable with explicit anti-bypass guidance
                    blocked = await client.call_tool("submit_deliverable", {
                        "assignment_id": cfg["assignments"][agent],
                        "title": "blocked",
                        "artifact_ref": "git:repo@abc1234",
                        "kind": "code",
                    })
                    self.assertTrue(getattr(blocked, "is_error", getattr(blocked, "isError", False)))
                    err_text = " ".join(getattr(item, "text", "") for item in (getattr(blocked, "content", None) or []))
                    self.assertIn("standing progress card", err_text)
                    self.assertIn("禁止改用 delegate_task 绕过审单", err_text)

            for agent in AGENTS:
                asyncio.run(asyncio.wait_for(exercise(agent), 30))
            with database(base / "outbox.sqlite") as outbox:
                self.assertEqual(flush(outbox, cfg), {"sent": 3, "errors": {}})
            with read_snapshot(db_file) as c:
                rows = {tuple(r) for r in c.execute("SELECT actor_id,task_id,kind FROM task_events WHERE kind IN ('progress','executor_accepted')")}
                self.assertEqual(rows, {(a, tid, kind) for a, (_, tid) in business.items() for kind in ("progress", "executor_accepted")})
