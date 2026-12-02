import asyncio
import os
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from bridge import TransportError, database, flush, http_call
from device import activate, prepare


@unittest.skipUnless(find_spec("workdesk") and find_spec("mcp"), "requires WorkBench on PYTHONPATH and the MCP SDK")
class TwoMachines(unittest.TestCase):
    def test_same_clients_and_session_on_two_independent_installations(self):
        from mcp.client.session import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client
        from workdesk import ActorContext, init_database
        from workdesk.devices import enroll, manifest, revoke
        from workdesk.http_api import WorkbenchApp, make_handler
        from workdesk.storage import read_snapshot, utc_now, write_transaction

        session = str(uuid4())
        async def milestone(path, agent):
            params = StdioServerParameters(command=sys.executable, args=[str(Path(__file__).with_name("agent_mcp.py")), agent],
                                          env={"WORKBENCH_PROGRESS_DIR": str(path)})
            async with stdio_client(params) as (rx, tx), ClientSession(rx, tx) as client:
                await client.initialize()
                for _ in range(2):
                    result = await client.call_tool("report_progress", {"session_id": session, "checkpoint_id": "same",
                                                                        "summary": "shared milestone"})
                    self.assertFalse(getattr(result, "is_error", getattr(result, "isError", False)))

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            server_db = root / "server.sqlite"
            init_database(server_db)
            now = utc_now()
            with write_transaction(server_db) as c:
                c.execute("INSERT INTO principals(id,display_name,kind,created_at) VALUES('owner','Owner','human',?)", (now,))
                c.execute("INSERT INTO workspaces(id,title,owner_id,created_at) VALUES('ws','Work','owner',?)", (now,))
                c.execute("INSERT INTO memberships(workspace_id,principal_id,role) VALUES('ws','owner','owner')")
            owner = ActorContext("ws", "owner", "owner", "owner")
            host = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(WorkbenchApp(server_db, host_token="fixture-only-" * 3)))
            threading.Thread(target=host.serve_forever, daemon=True).start()
            self.addCleanup(host.server_close)
            self.addCleanup(host.shutdown)
            url = f"http://127.0.0.1:{host.server_port}"
            configs = {}
            for machine in ("desktop", "laptop"):
                path = root / machine
                with patch.dict(os.environ, WORKBENCH_PROGRESS_DIR=str(path)):
                    req = prepare(machine, ["codex", "agy"])
                    self.assertEqual(prepare(machine, ["codex", "agy"]), req)
                    enroll(server_db, owner, req)
                    doc = manifest(server_db, owner, req["device_id"])
                    if configs:
                        with self.assertRaises(ValueError):
                            activate(configs["desktop"][0], [root], url=url)
                    config = activate(doc, [root], url=url)
                    configs[machine] = doc, config
                    for client in ("codex", "agy"):
                        asyncio.run(asyncio.wait_for(milestone(path, client), 30))
                    def offline(*_args):
                        raise TransportError("offline")
                    with database(path / "outbox.sqlite") as queue:
                        self.assertEqual(flush(queue, config, offline)["sent"], 0)
                        self.assertEqual(flush(queue, config)["sent"], 2)
                        self.assertEqual(flush(queue, config)["sent"], 0)
            with read_snapshot(server_db) as c:
                events = [tuple(row) for row in c.execute("SELECT actor_id,task_id FROM task_events WHERE kind='progress'")]
            expected = {(cfg["principals"][a], cfg["cards"][a]) for _, cfg in configs.values() for a in ("agy", "codex")}
            self.assertEqual(set(events), expected)
            self.assertEqual(len(events), 4)
            desk, laptop = configs["desktop"][1], configs["laptop"][1]
            with patch.dict(os.environ, WORKBENCH_PROGRESS_DIR=str(root / "laptop")):
                inbox = http_call(laptop, "codex", "inbox", {})
                self.assertEqual([x["task_id"] for x in inbox["assignments"]], [laptop["cards"]["codex"]])
                with self.assertRaises(TransportError) as err:
                    http_call(laptop, "codex", "claim", {"assignment_id": desk["assignments"]["codex"], "idempotency_key": "wrong-device"})
                self.assertEqual(err.exception.status, 404)
                revoke(server_db, owner, laptop["device_id"])
                with self.assertRaises(TransportError) as err:
                    http_call(laptop, "agy", "inbox", {})
                self.assertEqual(err.exception.status, 401)
            with patch.dict(os.environ, WORKBENCH_PROGRESS_DIR=str(root / "desktop")):
                self.assertEqual(http_call(desk, "agy", "inbox", {})["executor_id"], desk["principals"]["agy"])
