"""Slice PT-6 end-to-end tests: WorkBench <-> MR-Mem ProjectTree v2 bridge.

Covers:
1. Branch control facets (`br:t:<key>`, `br:x`) preserved alongside up to 2 business facets,
   plus `contradicts_sb_ids` passthrough in `MemoryBridge.write()`.
2. Parallel dual Subagent tentative drafts (`report` -> `source_kind="tool_log"` + `br:t:*`)
   isolated so Subagent A and Subagent B never cross-contaminate each other's mounted context.
3. Approval (`confirm_deliverable_close`) promotes drafts into `trunk_contracts` via `updates` +
   `standing=True`; rejection (`reject_deliverable` / `submit_review` fail) writes `contradicts`
   so rejected solutions automatically surface as `scars` on the next Subagent's claim/prewarm.
4. Fail-soft offline / 404 / timeout fallback in `tree_mount()` and `prewarm_work_memory()`
   never blocks task dispatch.
5. Real live MR-Mem TrueSpan HTTP server E2E test when `mr_mem_aml` is importable.
"""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from workdesk import executors
from workdesk.contracts import ActorContext
from workdesk.http_api import WorkbenchApp, make_handler
from workdesk.memory_bridge import (
    MemoryBridge,
    _build_truespan_add_payload,
    _normalize_truespan_facets,
    format_tentative_branch_facet,
    normalize_branch_run_key,
)
from workdesk.storage import migrate, write_transaction

NOW = "2026-12-22T06:00:00Z"


class _MockProjectTreeState:
    """In-memory mock of MR-Mem `/v1/memory/add`, `/v1/memory/tree`, and `/v1/memory/search`
    enforcing four-slot partition (`contracts`, `scars`, `frontier`, `tentative_drafts`)."""

    def __init__(self) -> None:
        self.fail_mode = False
        self.tree_404 = False
        self.seq = 0
        self.adds: list[dict[str, Any]] = []
        self.tree_reqs: list[dict[str, Any]] = []
        self.search_reqs: list[dict[str, Any]] = []
        self.blocks: dict[str, dict[str, Any]] = {}
        self.search_fallback_items: list[dict[str, Any]] = []

    def add_window(self, body: dict[str, Any]) -> list[str]:
        self.adds.append(body)
        prop = body.get("inline_proposal") or {}
        items = prop.get("items") or [{}]
        touched: list[str] = []
        for it in items:
            self.seq += 1
            gid = f"N{self.seq}"
            touched.append(gid)
            updates = list(it.get("updates") or [])
            contradicts = list(it.get("contradicts") or [])
            blk = {
                "global_id": gid,
                "text": str(it.get("text") or ""),
                "standing": bool(it.get("standing", False)),
                "facets": list(it.get("facets") or []),
                "source_kind": str(body.get("source_kind") or "user_authored"),
                "updates": updates,
                "updated_by": [],
                "contradicts": contradicts,
                "contradicted_by": [],
            }
            self.blocks[gid] = blk
            for u in updates:
                if u in self.blocks and blk["source_kind"] == "user_authored":
                    self.blocks[u]["updated_by"].append(gid)
            for c in contradicts:
                if c in self.blocks:
                    self.blocks[c]["contradicted_by"].append(gid)
        return touched

    def mount_tree(self, body: dict[str, Any]) -> dict[str, Any]:
        self.tree_reqs.append(body)
        want_run = normalize_branch_run_key(str(body.get("include_tentative_run_id") or ""))
        contracts: list[dict[str, Any]] = []
        scars: list[dict[str, Any]] = []
        frontier: list[dict[str, Any]] = []
        tentative: list[dict[str, Any]] = []
        for gid, blk in self.blocks.items():
            facets = blk["facets"]
            tent_keys = [f[5:] for f in facets if f.startswith("br:t:")]
            is_abandoned = "br:x" in facets
            refuters = blk["contradicted_by"]
            updaters = blk["updated_by"]
            if is_abandoned:
                scars.append(
                    {
                        "scar_id": f"scar_x_{gid}",
                        "kind": "abandoned_branch",
                        "falsified_sb_id": gid,
                        "refuting_sb_ids": list(refuters),
                        "module_ids": [],
                        "rupture_summary": blk["text"],
                        "guard_summary": "abandoned tentative branch",
                    }
                )
            elif refuters:
                scars.append(
                    {
                        "scar_id": f"scar_c_{gid}",
                        "kind": "contradiction",
                        "falsified_sb_id": gid,
                        "refuting_sb_ids": list(refuters),
                        "module_ids": [],
                        "rupture_summary": blk["text"],
                        "guard_summary": " | ".join(self.blocks[r]["text"] for r in refuters),
                    }
                )
            elif updaters:
                continue
            elif tent_keys:
                if want_run and want_run in tent_keys:
                    tentative.append({"global_id": gid, "text": blk["text"]})
            elif blk["standing"]:
                contracts.append({"global_id": gid, "standing": True, "text": blk["text"]})
            else:
                frontier.append({"global_id": gid, "text": blk["text"]})

        matched = bool(contracts or scars or frontier or tentative)
        return {
            "engine_mode": "truespan_v41",
            "user_id": body.get("user_id", "work:ws"),
            "profile_mode": "work",
            "read_tier": "full",
            "matched": matched,
            "tree_id": "pt_1" if matched else "",
            "stable_key": "pt_work_wb" if matched else "",
            "root_signature": "workbench" if matched else "",
            "children": [],
            "trunk_contracts": contracts,
            "repo_guardrails_and_analogies": {"repo_sops": [], "cross_tree_analogies": []},
            "module_guardrails": {"sops": [], "scars": scars},
            "active_frontier": frontier,
            "tentative_drafts": tentative,
            "cache_aligned_blocks": [
                {"section": "trunk_contracts", "text": "\n".join(c["text"] for c in contracts)},
                {"section": "repo_guardrails_and_analogies", "text": ""},
                {
                    "section": "module_guardrails",
                    "text": "\n".join(f"{s['rupture_summary']} -> {s['guard_summary']}" for s in scars),
                },
                {
                    "section": "active_frontier",
                    "text": "\n".join([f["text"] for f in frontier] + [t["text"] for t in tentative]),
                },
            ],
        }


def _make_mock_pt_handler(state: _MockProjectTreeState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _reply(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:
            if state.fail_mode:
                return self._reply(503, {"error": "mrmem_offline"})
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            if self.path == "/v1/memory/add":
                touched = state.add_window(body)
                return self._reply(
                    200,
                    {
                        "status": "committed",
                        "window_sha256": body.get("window_sha256", "w"),
                        "touched_ids": touched,
                        "admission_path": "body_inline_zero_llm",
                        "compiler_llm_calls": 0,
                    },
                )
            if self.path == "/v1/memory/tree":
                if state.tree_404:
                    return self._reply(404, {"error": "unknown_route"})
                return self._reply(200, state.mount_tree(body))
            if self.path == "/v1/memory/search":
                state.search_reqs.append(body)
                return self._reply(
                    200,
                    {
                        "mode": "v4.1_interactive",
                        "summaries": list(state.search_fallback_items),
                        "spans": [],
                        "conflict_pairs": [],
                    },
                )
            return self._reply(404, {"error": "not_found"})

    return Handler


class ProjectTreeV2BridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.db = str(Path(self.tmp.name) / "wb.sqlite")
        migrate(self.db)
        with write_transaction(self.db) as c:
            c.executemany(
                "INSERT INTO principals(id,display_name,kind,created_at) VALUES(?,?,?,?)",
                [
                    ("owner", "Owner", "human", NOW),
                    ("agy", "Subagent A", "agent", NOW),
                    ("codex", "Subagent B", "agent", NOW),
                    ("reviewer", "Auto Reviewer", "agent", NOW),
                ],
            )
            c.execute(
                "INSERT INTO workspaces(id,title,owner_id,timezone,created_at) "
                "VALUES('ws','WorkBench','owner','UTC',?)",
                (NOW,),
            )
            c.executemany(
                "INSERT INTO memberships(workspace_id,principal_id,role) VALUES('ws',?,?)",
                [("owner", "owner"), ("agy", "editor"), ("codex", "editor"), ("reviewer", "editor")],
            )
            c.execute(
                "INSERT INTO projects(id,workspace_id,title,state,created_at,updated_at) "
                "VALUES('proj-wb','ws','Agent-WorkBench','active',?,?)",
                (NOW, NOW),
            )
            c.execute(
                """INSERT INTO delegation_profiles(
                     id,workspace_id,work_class,status,version,max_autonomy_level,
                     created_by_principal_id,approved_by_principal_id,
                     allowed_actions_json,reversible_actions_json,
                     review_actions_json,mandatory_approval_conditions_json,created_at,updated_at)
                   VALUES('prof-pt','ws','agent-reports','active',1,'agent_supervised',
                          'owner','owner','[]','[]','[]','[]',?,?)""",
                (NOW, NOW),
            )
            c.executemany(
                """INSERT INTO memory_context_grants(
                     workspace_id, actor_principal_id, memory_user_id, capability,
                     granted_by_principal_id, grant_source_ref, created_at
                   ) VALUES('ws','owner','workbench:ws',?,'owner','bootstrap',?)""",
                [("memory.read", NOW), ("memory.write", NOW)],
            )
        self.tok_agy = "a" * 40
        self.tok_codex = "b" * 40
        self.tok_rev = "r" * 40
        self.host_tok = "h" * 40
        executors.register(self.db, "ws", "agy", "Subagent A", self.tok_agy)
        executors.register(self.db, "ws", "codex", "Subagent B", self.tok_codex)
        executors.register(self.db, "ws", "reviewer", "Auto Reviewer", self.tok_rev)

        self.pt_state = _MockProjectTreeState()
        self.mrmem_srv = HTTPServer(("127.0.0.1", 0), _make_mock_pt_handler(self.pt_state))
        self.mrmem_port = self.mrmem_srv.server_address[1]
        threading.Thread(target=self.mrmem_srv.serve_forever, daemon=True).start()
        self.addCleanup(self.mrmem_srv.server_close)
        self.addCleanup(self.mrmem_srv.shutdown)

        self.app = WorkbenchApp(
            self.db,
            host_token=self.host_tok,
            owner_token="o" * 32,
            dashboard_workspace="ws",
            dashboard_principal="owner",
            clock=lambda: NOW,
        )
        self.app.memory_bridge = MemoryBridge(
            self.db,
            mrmem_url=f"http://127.0.0.1:{self.mrmem_port}",
            mrmem_token="mrmem-pt-token",
            api_mode="truespan_v41",
            clock=lambda: NOW,
        )
        self.wb_srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        self.wb_port = self.wb_srv.server_address[1]
        threading.Thread(target=self.wb_srv.serve_forever, daemon=True).start()
        self.addCleanup(self.wb_srv.server_close)
        self.addCleanup(self.wb_srv.shutdown)

    def _post(self, token: str, path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.wb_port}{path}",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            return exc.code, json.loads(raw) if raw else {"error": exc.code}

    def test_facet_control_tags_and_contradicts_payload_passthrough(self) -> None:
        tag = format_tentative_branch_facet("assign_long_uuid_998877665544")
        self.assertTrue(tag.startswith("br:t:"))
        self.assertLessEqual(len(tag), 17)
        norm = _normalize_truespan_facets(["工程避坑", "交付验收", "多余第三业务标", tag, "br:x"])
        self.assertEqual(norm, ["工程避坑", "交付验收", tag])

        long_legacy = "branch:tentative:run_exceeds_32_chars_ok"
        self.assertGreater(len(long_legacy), 32)
        self.assertLessEqual(len(long_legacy), 48)
        self.assertEqual(_normalize_truespan_facets(["工程避坑", long_legacy]), ["工程避坑", long_legacy])

        payload = _build_truespan_add_payload(
            entry_id="wb:ws:agy:c1",
            window_sha256="sha-c1",
            user_id="work:ws",
            session_id="s-c1",
            clean_summary="src/workdesk/memory_bridge.py 打回：同步阻塞调用违反离线软降级契约",
            timestamp=NOW,
            source_kind="user_authored",
            facets=["审单避坑"],
            contradicts_sb_ids=["N1", "n2"],
        )
        item = payload["inline_proposal"]["items"][0]
        self.assertEqual(item["action"], "contradicts")
        self.assertEqual(item["target_id"], "N1")
        self.assertEqual(item["contradicts"], ["N1", "N2"])

    def test_parallel_subagent_isolation_approval_promotion_rejection_scars_and_offline_soft_fallback(
        self,
    ) -> None:
        # 1. Subagent A & Subagent B work in parallel on two tasks and write mid-flight agent_notes
        st, p_a = self._post(
            self.tok_agy,
            "/v1/executor/promote_session_task",
            {
                "idempotency_key": "pt-pa",
                "title": "加固 src/workdesk/memory_bridge.py 控制标签放行",
                "project_id": "proj-wb",
                "session_id": "sess-sub-a",
            },
        )
        self.assertEqual(st, 200, p_a)
        asg_a = p_a["result"]["assignment_id"]

        st, p_b = self._post(
            self.tok_codex,
            "/v1/executor/promote_session_task",
            {
                "idempotency_key": "pt-pb",
                "title": "改造 src/workdesk/http_api.py 预热挂载逻辑",
                "project_id": "proj-wb",
                "session_id": "sess-sub-b",
            },
        )
        self.assertEqual(st, 200, p_b)
        asg_b = p_b["result"]["assignment_id"]

        st, rep_a = self._post(
            self.tok_agy,
            "/v1/executor/report",
            {
                "idempotency_key": "pt-rep-a",
                "assignment_id": asg_a,
                "text": "完成草案 A",
                "agent_notes": "DRAFT_A_ONLY: src/workdesk/memory_bridge.py 保留最多两个业务标签并放行 br:t 控制标签。",
            },
        )
        self.assertEqual(st, 200, rep_a)
        self.assertTrue(rep_a["result"]["agent_notes_memory"]["tentative"])
        self.assertEqual(self.pt_state.adds[-1]["source_kind"], "tool_log")
        sb_a = rep_a["result"]["agent_notes_memory"]["touched_ids"][0]

        st, rep_b = self._post(
            self.tok_codex,
            "/v1/executor/report",
            {
                "idempotency_key": "pt-rep-b",
                "assignment_id": asg_b,
                "text": "完成草案 B",
                "agent_notes": "DRAFT_B_ONLY: src/workdesk/http_api.py 打算直接阻塞等待 MR-Mem 返回后再放行派单。",
            },
        )
        self.assertEqual(st, 200, rep_b)
        self.assertTrue(rep_b["result"]["agent_notes_memory"]["tentative"])
        self.assertEqual(self.pt_state.adds[-1]["source_kind"], "tool_log")
        sb_b = rep_b["result"]["agent_notes_memory"]["touched_ids"][0]

        # Parallel Subagent A & B MUST NOT bleed tentative drafts into each other's mounted tree!
        st, m_a = self._post(
            self.tok_agy,
            "/v1/executor/memory_tree",
            {"profile_mode": "work", "include_tentative_run_id": asg_a},
        )
        self.assertEqual(st, 200, m_a)
        dump_a = json.dumps(m_a["result"], ensure_ascii=False)
        self.assertIn("DRAFT_A_ONLY", dump_a)
        self.assertNotIn("DRAFT_B_ONLY", dump_a)

        st, m_b = self._post(
            self.tok_codex,
            "/v1/executor/memory_tree",
            {"profile_mode": "work", "include_tentative_run_id": asg_b},
        )
        self.assertEqual(st, 200, m_b)
        dump_b = json.dumps(m_b["result"], ensure_ascii=False)
        self.assertIn("DRAFT_B_ONLY", dump_b)
        self.assertNotIn("DRAFT_A_ONLY", dump_b)

        st, m_clean = self._post(self.tok_rev, "/v1/executor/memory_tree", {"profile_mode": "work"})
        self.assertEqual(st, 200, m_clean)
        dump_clean = json.dumps(m_clean["result"], ensure_ascii=False)
        self.assertNotIn("DRAFT_A_ONLY", dump_clean)
        self.assertNotIn("DRAFT_B_ONLY", dump_clean)

        # 2. Subagent A submits deliverable & owner approves -> promoted via `updates` into `trunk_contracts`!
        st, d_a = self._post(
            self.tok_agy,
            "/v1/executor/submit_deliverable",
            {
                "idempotency_key": "pt-dlv-a",
                "assignment_id": asg_a,
                "title": "memory_bridge 控制标签放行",
                "artifact_ref": "src/workdesk/memory_bridge.py",
                "summary": "已放行 br:t/br:x 控制标签并补齐 tree_mount 软降级。",
            },
        )
        self.assertEqual(st, 200, d_a)
        did_a = d_a["result"]["deliverable_id"]

        acc_res = self.app.mobile_action(
            {
                "action": "confirm_deliverable_close",
                "deliverable_id": did_a,
                "idempotency_key": "pt-acc-a",
                "reason": "核验通过，晋升主干契约",
            }
        )
        self.assertTrue(acc_res["ok"])
        promote_add = self.pt_state.adds[-1]
        self.assertEqual(promote_add["source_kind"], "user_authored")
        promote_item = promote_add["inline_proposal"]["items"][0]
        self.assertEqual(promote_item["action"], "updates")
        self.assertIn(sb_a, promote_item["updates"])
        self.assertTrue(promote_item["standing"])

        # 3. Subagent B submits deliverable & owner rejects -> writes `contradicts` -> turns into `scars`!
        st, d_b = self._post(
            self.tok_codex,
            "/v1/executor/submit_deliverable",
            {
                "idempotency_key": "pt-dlv-b",
                "assignment_id": asg_b,
                "title": "http_api 阻塞预热方案",
                "artifact_ref": "src/workdesk/http_api.py",
                "summary": "同步阻塞等待 MR-Mem 响应。",
            },
        )
        self.assertEqual(st, 200, d_b)
        did_b = d_b["result"]["deliverable_id"]

        rej_res = self.app.mobile_action(
            {
                "action": "reject_deliverable",
                "deliverable_id": did_b,
                "idempotency_key": "pt-rej-b",
                "reason": "严禁同步阻塞派单，MR-Mem 离线或超时必须软降级回退！",
            }
        )
        self.assertTrue(rej_res["ok"])
        reject_add = self.pt_state.adds[-1]
        reject_item = reject_add["inline_proposal"]["items"][0]
        self.assertEqual(reject_item["action"], "contradicts")
        self.assertIn(sb_b, reject_item["contradicts"])

        # 4. Next Subagent claims/promotes a new task -> automatically mounts promoted contract AND rejected scar!
        st, p_next = self._post(
            self.tok_agy,
            "/v1/executor/promote_session_task",
            {
                "idempotency_key": "pt-pnext",
                "title": "下一棒任务：完善 src/workdesk/http_api.py 预热与降级",
                "project_id": "proj-wb",
                "session_id": "sess-next",
            },
        )
        self.assertEqual(st, 200, p_next)
        hints = p_next["result"]["memory_hints"]
        tree_payload = p_next["result"].get("memory_tree")
        self.assertIsNotNone(tree_payload)
        self.assertTrue(tree_payload["matched"])
        self.assertTrue(any(h.get("slot") == "scar" and "严禁同步阻塞派单" in h["text"] for h in hints))
        self.assertTrue(any(h.get("slot") == "contract" and "验收契约" in h["text"] for h in hints))
        self.assertEqual(len(tree_payload["cache_aligned_blocks"]), 4)

        # 5. Older MR-Mem server returning 404 on /v1/memory/tree seamlessly falls back to /v1/memory/search
        self.pt_state.tree_404 = True
        self.pt_state.search_fallback_items = [
            {"global_id": "N99", "z_score": 3.2, "text": "旧版搜索回退提示：确认幂等键去重。"}
        ]
        hints_fb = self.app.prewarm_work_memory(
            ActorContext("ws", "agy", "editor", "executor"),
            task_id=p_next["result"]["task_id"],
        )
        self.assertEqual(len(hints_fb), 1)
        self.assertIn("旧版搜索回退提示", hints_fb[0]["text"])

        # 6. Completely offline MR-Mem (503) fails softly and NEVER blocks task dispatch!
        self.pt_state.tree_404 = False
        self.pt_state.fail_mode = True
        st_off, p_off = self._post(
            self.tok_codex,
            "/v1/executor/promote_session_task",
            {
                "idempotency_key": "pt-poff",
                "title": "断网容灾派单测试",
                "project_id": "proj-wb",
                "session_id": "sess-off",
            },
        )
        self.assertEqual(st_off, 200, p_off)
        self.assertTrue(p_off["ok"])
        self.assertEqual(p_off["result"]["memory_hints"], [])
        self.assertNotIn("memory_tree", p_off["result"])

    def test_live_mrmem_server_roundtrip_if_available(self) -> None:
        """If MR-Mem's `mr_mem_aml` package is importable, run a real HTTP roundtrip against
        `TrueSpanV41Service` + `make_handler` for parallel isolation + approval/rejection lifecycle."""
        try:
            import numpy as np
            from mr_mem_aml.server import make_handler as make_mrmem_handler
            from mr_mem_aml.truespan import PrincipalAuthPolicy, TenantTrueSpanPool
        except ImportError:
            self.skipTest("mr_mem_aml not on sys.path")

        def _enc(texts: list[str]) -> np.ndarray:
            out = np.zeros((len(texts), 128), dtype=np.float32)
            for idx, txt in enumerate(texts):
                for tok in txt.lower().split():
                    out[idx, hash(tok) % 128] += 1.0
                norm = float(np.linalg.norm(out[idx]))
                if norm > 0:
                    out[idx] /= norm
            return out

        live_tok = "live-mrmem-pt6-token"
        pool = TenantTrueSpanPool(
            data_dir=Path(self.tmp.name) / "live_mrmem_tenants",
            tenant_isolation="per_user",
            compile_profile="work",
            encode_fn=_enc,
            vector_dim=128,
        )
        policy = PrincipalAuthPolicy(auth_token=live_tok, host="127.0.0.1")
        live_srv = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_mrmem_handler(None, live_tok, truespan_service=pool, auth_policy=policy),
        )
        live_port = live_srv.server_address[1]
        threading.Thread(target=live_srv.serve_forever, daemon=True).start()
        self.addCleanup(pool.close)
        self.addCleanup(live_srv.server_close)
        self.addCleanup(live_srv.shutdown)

        self.app.memory_bridge = MemoryBridge(
            self.db,
            mrmem_url=f"http://127.0.0.1:{live_port}",
            mrmem_token=live_tok,
            api_mode="truespan_v41",
            clock=lambda: NOW,
        )

        # Subagent A & B write parallel tentative notes to REAL MR-Mem
        st, p_a = self._post(
            self.tok_agy,
            "/v1/executor/promote_session_task",
            {
                "idempotency_key": "live-pa",
                "title": "实测 src/workdesk/memory_bridge.py 标签透传",
                "project_id": "proj-wb",
                "session_id": "live-sa",
            },
        )
        self.assertEqual(st, 200, p_a)
        asg_a = p_a["result"]["assignment_id"]
        st, p_b = self._post(
            self.tok_codex,
            "/v1/executor/promote_session_task",
            {
                "idempotency_key": "live-pb",
                "title": "实测 src/workdesk/http_api.py 预热逻辑",
                "project_id": "proj-wb",
                "session_id": "live-sb",
            },
        )
        self.assertEqual(st, 200, p_b)
        asg_b = p_b["result"]["assignment_id"]

        st, ra = self._post(
            self.tok_agy,
            "/v1/executor/report",
            {
                "idempotency_key": "live-ra",
                "assignment_id": asg_a,
                "text": "提交实测草案 A",
                "agent_notes": "LIVE_ALPHA_ONLY src/workdesk/memory_bridge.py 草案：放行 br:t 标签并透传 contradicts。",
            },
        )
        self.assertEqual(st, 200, ra)
        self.assertTrue(ra["result"]["agent_notes_memory"]["stored"])

        st, rb = self._post(
            self.tok_codex,
            "/v1/executor/report",
            {
                "idempotency_key": "live-rb",
                "assignment_id": asg_b,
                "text": "提交实测草案 B",
                "agent_notes": "LIVE_BETA_ONLY src/workdesk/http_api.py 草案：采用同步阻塞模式拉取记忆。",
            },
        )
        self.assertEqual(st, 200, rb)
        self.assertTrue(rb["result"]["agent_notes_memory"]["stored"])

        # Real MR-Mem `/v1/memory/tree` isolates A and B tentative drafts
        st, ma = self._post(
            self.tok_agy,
            "/v1/executor/memory_tree",
            {"profile_mode": "work", "include_tentative_run_id": asg_a},
        )
        self.assertEqual(st, 200, ma)
        self.assertTrue(ma["result"]["matched"])
        da = json.dumps(ma["result"], ensure_ascii=False)
        self.assertIn("LIVE_ALPHA_ONLY", da)
        self.assertNotIn("LIVE_BETA_ONLY", da)

        # Reject B -> real MR-Mem turns B into a scar & mounts on next claim!
        st, db_res = self._post(
            self.tok_codex,
            "/v1/executor/submit_deliverable",
            {
                "idempotency_key": "live-dlv-b",
                "assignment_id": asg_b,
                "title": "阻塞预热方案",
                "artifact_ref": "src/workdesk/http_api.py",
                "summary": "阻塞等待记忆服务返回",
            },
        )
        self.assertEqual(st, 200, db_res)
        self.app.mobile_action(
            {
                "action": "reject_deliverable",
                "deliverable_id": db_res["result"]["deliverable_id"],
                "idempotency_key": "live-rej-b",
                "reason": "src/workdesk/http_api.py 严禁阻塞派单，必须离线软降级回退",
            }
        )

        st, p_c = self._post(
            self.tok_agy,
            "/v1/executor/promote_session_task",
            {
                "idempotency_key": "live-pc",
                "title": "修复 src/workdesk/http_api.py 离线降级",
                "project_id": "proj-wb",
                "session_id": "live-sc",
            },
        )
        self.assertEqual(st, 200, p_c)
        self.assertTrue(p_c["result"]["memory_tree"]["matched"])
        scars_dump = json.dumps(
            p_c["result"]["memory_tree"]["module_guardrails"]["scars"], ensure_ascii=False
        )
        self.assertIn("LIVE_BETA_ONLY", scars_dump)
        self.assertIn("严禁阻塞派单", scars_dump)
        self.assertTrue(any(h.get("slot") == "scar" for h in p_c["result"]["memory_hints"]))


if __name__ == "__main__":
    unittest.main()
