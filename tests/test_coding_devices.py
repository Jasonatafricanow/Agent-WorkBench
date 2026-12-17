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

    def test_pool_dev_offline_fallback_cross_device_handoff_and_pool_review(self):
        from workdesk import executors
        from workdesk.contracts import ActorContext
        from workdesk.policy import set_workspace_policy

        owner = self.f.app.owner_actor
        now_t = ["2026-12-13T12:00:00Z"]
        self.f.app.clock = lambda: now_t[0]
        self.f.app.tasks._clock = lambda: now_t[0]

        tok_laptop = secrets.token_urlsafe(40)
        tok_standby = secrets.token_urlsafe(40)
        tok_nas_rev = secrets.token_urlsafe(40)
        register(self.f.db, "ws", "laptop-agy", "Laptop AGY", tok_laptop)
        register(self.f.db, "ws", "standby-agy", "Standby AGY", tok_standby)
        register(self.f.db, "ws", "nas-reviewer", "NAS Reviewer", tok_nas_rev)
        DelegationProfileAdmin(self.f.db, clock=lambda: now_t[0]).publish(
            owner=owner, work_class=REPORT_WORK_CLASS,
            max_autonomy_level="agent_bounded", allowed_actions=[],
        )
        set_workspace_policy(
            self.f.db, "ws", governance_mode="solo",
            review_policy={
                "project_device_priorities": {
                    "Agent-WorkBench": ["laptop-agy", "standby-agy"],
                    "pool:dev": ["laptop-agy", "standby-agy"],
                    "pool:review": ["nas-reviewer", "standby-agy"],
                }
            },
        )

        laptop = ActorContext("ws", "laptop-agy", "editor", "executor")
        standby = ActorContext("ws", "standby-agy", "editor", "executor")
        nas_rev = ActorContext("ws", "nas-reviewer", "editor", "executor")

        # 1. Primary (laptop-agy) is offline (stale heartbeat), standby-agy is online with repo path_ok=True
        executors.record_heartbeat(
            self.f.db, laptop,
            {"status": "idle", "wake_enabled": True,
             "repo_bindings": [{"name": "Agent-WorkBench", "path_ok": True, "git_branch": "main"}]},
            now="2026-12-13T11:00:00Z",  # > 600s stale -> offline
        )
        executors.record_heartbeat(
            self.f.db, standby,
            {"status": "idle", "wake_enabled": True,
             "repo_bindings": [{"name": "Agent-WorkBench", "path_ok": True, "git_branch": "main"}]},
            now="2026-12-13T11:59:30Z",
        )
        executors.record_heartbeat(
            self.f.db, nas_rev,
            {"status": "idle", "wake_enabled": True, "capabilities": {"review_only": True, "roles": ["review"]}},
            now="2026-12-13T11:59:30Z",
        )

        # Assign a concrete-primary task to laptop-agy -> offline fallback routes it to standby-agy with cross_device_handoff=True!
        created = self.f.app.tasks.apply(
            actor=owner, idempotency_key="fallback-task-1",
            operations=[
                {"op": "create_project", "ref": "p", "title": "Agent-WorkBench",
                 "evidence_type": "explicit_user", "source_ref": "owner:test", "reason": "p"},
                {"op": "create_task", "ref": "t", "title": "Fix bug while laptop sleeps", "state": "READY",
                 "project_id": "$p", "evidence_type": "explicit_user", "source_ref": "owner:test", "reason": "t"},
                {"op": "assign_responsibility", "task_id": "$t", "executor_id": "laptop-agy",
                 "work_class": REPORT_WORK_CLASS, "autonomy_level": "agent_bounded", "allowed_actions": [],
                 "evidence_type": "explicit_user", "source_ref": "owner:test", "reason": "assign"},
            ],
        )
        tid1 = created[1]["task_id"]
        standby_inbox = executors.inbox(self.f.db, standby, now=now_t[0])["assignments"]
        self.assertEqual(len(standby_inbox), 1)
        self.assertEqual(standby_inbox[0]["task_id"], tid1)
        self.assertTrue(standby_inbox[0]["cross_device_handoff"])
        self.assertEqual(standby_inbox[0]["fallback_from"], "laptop-agy")

        aid1 = standby_inbox[0]["assignment_id"]
        claim1 = self.f.app.tasks.apply(
            actor=standby, idempotency_key="claim-fb-1",
            operations=[{"op": "executor_receipt", "assignment_id": aid1, "action": "claim", "evidence_type": "system"}],
        )[0]
        self.assertTrue(claim1["cross_device_handoff"])

        # Standby submits code deliverable -> routes to pool:review -> online nas-reviewer claims & verifies!
        sub1 = self.f.app.tasks.apply(
            actor=standby, idempotency_key="sub-fb-1",
            operations=[{
                "op": "executor_submit_deliverable", "assignment_id": aid1, "title": "Hotfix commit",
                "artifact_ref": "git:Agent-WorkBench@f00ba7", "kind": "code",
                "executor_model": "claude-opus-5-5-high", "evidence_type": "reported_third_party",
            }],
        )[0]
        self.assertEqual(sub1["reviewer_id"], "pool:review")
        self.assertEqual(sub1["target_pool"], "pool:review")
        self.assertEqual(sub1["recommended_model"], "gemini-4-carbon-medium")

        # Producer (standby) NEVER sees the review assignment; online nas-reviewer DOES see & claim it!
        self.assertEqual([a for a in executors.inbox(self.f.db, standby, now=now_t[0])["assignments"] if a["origin"] == "workbench.review"], [])
        rev_jobs = executors.inbox(self.f.db, nas_rev, now=now_t[0])["assignments"]
        self.assertEqual(len(rev_jobs), 1)
        self.assertEqual(rev_jobs[0]["origin"], "workbench.review")
        self.assertEqual(rev_jobs[0]["review_context"]["recommended_model"], "gemini-4-carbon-medium")
        rev_aid = rev_jobs[0]["assignment_id"]
        rev_res = self.f.app.tasks.apply(
            actor=nas_rev, idempotency_key="rev-pool-1",
            operations=[
                {"op": "executor_receipt", "assignment_id": rev_aid, "action": "claim", "evidence_type": "system"},
                {"op": "executor_submit_review", "assignment_id": rev_aid, "verdict": "passed",
                 "summary": "Reviewed on NAS node cleanly",
                 "checks": [{"item": "tests", "result": "pass", "evidence": "unittest ok"}],
                 "issues": [], "reviewer_model": "gemini-4-carbon-medium", "evidence_type": "reported_third_party"},
            ],
        )[1]
        self.assertEqual(rev_res["verdict"], "passed")
        self.assertEqual(rev_res["executor_id"], "nas-reviewer")

        # 2. Logical pool:dev assignment + cross-device continuation when primary laptop goes offline mid-loop
        # Bring laptop back online -> laptop wins baton 1 of a pool:dev task!
        executors.record_heartbeat(
            self.f.db, laptop,
            {"status": "idle", "wake_enabled": True,
             "repo_bindings": [{"name": "Agent-WorkBench", "path_ok": True, "git_branch": "main"}]},
            now=now_t[0],
        )
        pool_created = self.f.app.tasks.apply(
            actor=owner, idempotency_key="pool-dev-task-1",
            operations=[
                {"op": "create_task", "ref": "tp", "title": "Pool-routed self-loop task", "state": "READY",
                 "project_id": created[0]["project_id"],
                 "evidence_type": "explicit_user", "source_ref": "owner:test", "reason": "tp"},
                {"op": "assign_responsibility", "task_id": "$tp", "executor_id": "pool:dev",
                 "work_class": REPORT_WORK_CLASS, "autonomy_level": "agent_bounded", "allowed_actions": [],
                 "evidence_type": "explicit_user", "source_ref": "owner:test", "reason": "pool assign"},
            ],
        )
        tid_pool = pool_created[0]["task_id"]
        laptop_jobs = [j for j in executors.inbox(self.f.db, laptop, now=now_t[0])["assignments"] if j["task_id"] == tid_pool]
        standby_jobs = [j for j in executors.inbox(self.f.db, standby, now=now_t[0])["assignments"] if j["task_id"] == tid_pool]
        self.assertEqual(len(laptop_jobs), 1)
        self.assertEqual(standby_jobs, [])
        self.assertFalse(laptop_jobs[0]["cross_device_handoff"])

        # Laptop claims baton 1, saves checkpoint, wraps up on time_budget -> schedules workbench.continue
        aid_p1 = laptop_jobs[0]["assignment_id"]
        self.f.app.tasks.apply(actor=laptop, idempotency_key="p1-claim", operations=[
            {"op": "executor_receipt", "assignment_id": aid_p1, "action": "claim", "evidence_type": "system"},
            {"op": "executor_checkpoint", "assignment_id": aid_p1, "next_action": "finish baton 2",
             "completed_steps": ["baton 1"], "evidence_type": "reported_third_party"},
            {"op": "executor_receipt", "assignment_id": aid_p1, "action": "report",
             "text": "wrapped up on laptop", "final": False, "failed": False, "stop_reason": "time_budget",
             "git_head": "aaa111", "evidence_type": "reported_third_party"},
        ])

        # Laptop closes lid (offline) while standby stays online; advance past 15s cooldown -> standby gets baton 2 with cross_device_handoff=True!
        executors.record_heartbeat(self.f.db, laptop, {"status": "offline"}, now="2026-12-13T12:00:10Z")
        now_t[0] = "2026-12-13T12:00:30Z"
        executors.record_heartbeat(
            self.f.db, standby,
            {"status": "idle", "wake_enabled": True,
             "repo_bindings": [{"name": "Agent-WorkBench", "path_ok": True, "git_branch": "main"}]},
            now=now_t[0],
        )
        standby_baton2 = [j for j in executors.inbox(self.f.db, standby, now=now_t[0])["assignments"] if j["task_id"] == tid_pool]
        self.assertEqual(len(standby_baton2), 1)
        self.assertEqual(standby_baton2[0]["origin"], "workbench.continue")
        self.assertTrue(standby_baton2[0]["cross_device_handoff"])
        self.assertEqual(standby_baton2[0]["previous_executor_id"], "laptop-agy")
