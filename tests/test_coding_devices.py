import hashlib
import io
import json
import secrets
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4
from zipfile import ZipFile

import test_owner_console
from workdesk import DelegationProfileAdmin
from workdesk.devices import enroll, manifest
from workdesk.errors import InvalidOperation
from workdesk.executors import REPORT_WORK_CLASS, register, resolve


def request(label, tokens):
    return dict(format="workbench-device-v1", device_id=str(uuid4()), label=label,
                clients={k: hashlib.sha256(v.encode()).hexdigest() for k, v in tokens.items()})


class DeviceTests(unittest.TestCase):
    def setUp(self):
        self.f = test_owner_console.OwnerConsoleTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)

    def submit(self, **fields):
        status, location = self.f.post_form(self.f.form(back="/devices", **fields))
        self.assertEqual(status, 303)
        self.assertIn("ok=", location)

    def test_manual_form_selection_download_and_revocation(self):
        tokens = {k: secrets.token_urlsafe(40) for k in ("codex", "agy")}
        req = request("办公笔记本", tokens)
        form = dict(action="device_register", request=json.dumps(req), choose="yes", **{"enable.codex": "on"})
        self.assertEqual(self.f.post_form(self.f.form(**form), auth=self.f.viewer_auth)[0], 403)
        self.assertEqual(self.f.post_form(dict(self.f.form(**form), csrf="wrong"))[0], 403)
        self.assertIn("设备与 Agent", self.f.get("/devices", self.f.owner_auth))
        with self.assertRaises(HTTPError):
            self.f.get("/devices", self.f.viewer_auth)
        self.submit(**form)
        self.submit(**form)
        doc = json.loads(self.f.get("/devices/config?device=" + req["device_id"], self.f.owner_auth))
        self.assertEqual(set(doc["clients"]), {"codex"})
        self.assertNotIn(tokens["codex"], json.dumps(doc))
        self.assertEqual(resolve(self.f.db, "Bearer " + tokens["codex"]).principal_id, doc["clients"]["codex"]["principal"])
        self.assertIsNone(resolve(self.f.db, "Bearer " + tokens["agy"]))
        self.submit(action="device_register", request=json.dumps(req))
        self.submit(action="device_revoke", device=req["device_id"], client="agy")
        self.assertIsNone(resolve(self.f.db, "Bearer " + tokens["agy"]))
        self.assertIsNotNone(resolve(self.f.db, "Bearer " + tokens["codex"]))
        self.submit(action="device_revoke", device=req["device_id"])
        self.assertIsNone(resolve(self.f.db, "Bearer " + tokens["codex"]))
        with self.assertRaises(InvalidOperation):
            enroll(self.f.db, self.f.app.owner_actor, req)
        with urlopen(Request(self.f.base + "/devices/client.zip", headers={"Authorization": self.f.owner_auth})) as resp:
            names = ZipFile(io.BytesIO(resp.read())).namelist()
        self.assertIn("device.py", names)
        self.assertNotIn("settings.json", names)

    def test_twin_labels_and_collision_roll_back_whole_request(self):
        token = secrets.token_urlsafe(40)
        first = request("Laptop", {"codex": token})
        owner = self.f.app.owner_actor
        enroll(self.f.db, owner, first)
        second = request("Laptop", {"agy": secrets.token_urlsafe(40), "codex": token})
        with self.assertRaises(InvalidOperation):
            enroll(self.f.db, owner, second)
        self.assertEqual(self.f.q("SELECT count(*) FROM coding_devices"), [(1,)])
        self.assertEqual(self.f.q("SELECT count(*) FROM coding_device_clients"), [(1,)])
        second["clients"]["codex"] = hashlib.sha256(secrets.token_bytes(40)).hexdigest()
        enroll(self.f.db, owner, second)
        a, b = (manifest(self.f.db,owner,req["device_id"]) for req in (first,second))
        self.assertEqual(a["project"], b["project"])
        self.assertNotEqual(a["clients"]["codex"]["principal"], b["clients"]["codex"]["principal"])

    def test_explicit_legacy_adoption_preserves_receipt_and_card(self):
        token = secrets.token_urlsafe(40)
        req = request("原工作站", {"codex": token})
        owner = self.f.app.owner_actor
        register(self.f.db, "ws", "codex", "Codex", token)
        DelegationProfileAdmin(self.f.db).publish(owner=owner, work_class=REPORT_WORK_CLASS,
                                                  max_autonomy_level="agent_supervised", allowed_actions=[])
        ops = [dict(op="create_task", ref="card", title="Codex 开发进度", evidence_type="explicit_user"),
               dict(op="assign_responsibility", task_id="$card", executor_id="codex", work_class=REPORT_WORK_CLASS,
                    autonomy_level="agent_supervised", reason="fixture", source_ref="owner:test", evidence_type="explicit_user")]
        card, wake = self.f.app.tasks.apply(actor=owner, idempotency_key="coding-progress:card:v1:codex", operations=ops)
        with self.assertRaises(InvalidOperation):
            enroll(self.f.db, owner, req)
        enroll(self.f.db, owner, req, adopt_legacy=True)
        cfg = manifest(self.f.db, owner, req["device_id"])["clients"]["codex"]
        self.assertEqual((cfg["principal"], cfg["card"], cfg["assignment"]), ("codex", card["task_id"], wake["wake_event_id"]))
