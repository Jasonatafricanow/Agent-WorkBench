"""Tests for WorkBench <-> MR-Mem task_memory_links provenance, causal chaining,
slot-level updates, merge bridge sync, offline replay, and dual-stream timeline export."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

from workdesk import executors
from workdesk.contracts import ActorContext
from workdesk.http_api import WorkbenchApp, make_handler
from workdesk.memory_bridge import MemoryBridge
from workdesk.pipeline_query import pipeline_export_timeline
from workdesk.storage import migrate, write_transaction


class _MockTrueSpanState:
    def __init__(self) -> None:
        self.fail_mode = False
        self.seq = 0
        self.adds: list[dict[str, Any]] = []
        self.exports: list[dict[str, Any]] = []
        self.searches: list[dict[str, Any]] = []
        self.blocks_by_id: dict[str, dict[str, Any]] = {}
        self.spans_by_id: dict[str, dict[str, Any]] = {}
        self.stretches: list[dict[str, Any]] = []
        self.stretch_links: list[dict[str, Any]] = []
        self.project_trees: list[dict[str, Any]] = []
        self.cross_tree_analogies: list[dict[str, Any]] = []
        self.fuzzy_search_items: list[dict[str, Any]] = []


def _make_truespan_handler(state: _MockTrueSpanState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _reply(self, code: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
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
                state.adds.append(body)
                prop = body.get("inline_proposal") or {}
                items = prop.get("items") or [{}]
                msgs = body.get("messages") or []
                touched: list[str] = []
                for idx, it in enumerate(items):
                    state.seq += 1
                    gid = f"N{state.seq}"
                    touched.append(gid)
                    sp_id = f"M{state.seq}.1"
                    msg = msgs[idx] if idx < len(msgs) else (msgs[0] if msgs else {})
                    ts = str(msg.get("timestamp") or "2026-12-19T00:00:00Z")
                    state.spans_by_id[sp_id] = {
                        "span_id": sp_id,
                        "msg_id": f"M{state.seq}",
                        "session_id": body.get("session_id", ""),
                        "role": msg.get("role", "user"),
                        "speaker": msg.get("speaker", "WorkBot"),
                        "timestamp": ts,
                        "source_kind": msg.get("source_kind", "user_authored"),
                        "full_text": str(msg.get("content") or ""),
                    }
                    state.blocks_by_id[gid] = {
                        "global_id": gid,
                        "session_id": body.get("session_id", ""),
                        "text": str(it.get("text") or ""),
                        "timestamp": ts,
                        "occurred_at_hint": it.get("occurred_at_hint"),
                        "standing": bool(it.get("standing", False)),
                        "facets": list(it.get("facets") or []),
                        "spans": [sp_id],
                        "after": list(it.get("after") or []),
                        "updates": list(it.get("updates") or []),
                        "updated_by": [],
                        "contradicts": [],
                        "contradicted_by": [],
                    }
                return self._reply(
                    200,
                    {
                        "status": "committed",
                        "window_sha256": body.get("window_sha256", "w"),
                        "compile_profile": "work",
                        "touched_ids": touched,
                        "admission_path": "body_inline_zero_llm",
                        "compiler_llm_calls": 0,
                    },
                )
            if self.path == "/v1/memory/export_timeline":
                state.exports.append(body)
                req_ids = [str(g).upper() for g in (body.get("sb_ids") or [])]
                sel_blocks = [
                    {**state.blocks_by_id[g], "is_seed": True}
                    for g in req_ids
                    if g in state.blocks_by_id
                ]
                sel_spans = []
                if body.get("include_spans", True):
                    for blk in sel_blocks:
                        for sid in blk.get("spans") or []:
                            if sid in state.spans_by_id:
                                sel_spans.append(state.spans_by_id[sid])
                return self._reply(
                    200,
                    {
                        "engine_mode": "truespan_v41",
                        "user_id": body.get("user_id", "work:ws"),
                        "requested_sb_ids": req_ids,
                        "matched_seed_count": len(sel_blocks),
                        "blocks": sel_blocks,
                        "spans": sel_spans,
                        "stretches": list(state.stretches),
                        "stretch_links": list(state.stretch_links),
                        "project_trees": list(state.project_trees),
                        "cross_tree_analogies": list(state.cross_tree_analogies),
                        "read_tier": "full",
                    },
                )
            if self.path == "/v1/memory/search":
                state.searches.append(body)
                return self._reply(
                    200,
                    {
                        "mode": "v4.1_interactive",
                        "summaries": list(state.fuzzy_search_items),
                        "spans": [],
                        "conflict_pairs": [],
                    },
                )
            return self._reply(404, {"error": "not_found"})

    return Handler


class DualStreamTimelineAndMemoryLinksTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "wb_dual.sqlite")
        migrate(self.db)
        self.clock_box = {"now": "2026-12-18T08:00:00Z"}
        with write_transaction(self.db) as c:
            c.execute("INSERT INTO principals VALUES('owner','老板','human',1,?)", (self.clock_box["now"],))
            c.execute(
                "INSERT INTO workspaces(id,title,owner_id,timezone,created_at) VALUES('ws','研发空间','owner','Asia/Shanghai',?)",
                (self.clock_box["now"],),
            )
            c.execute("INSERT INTO memberships VALUES('ws','owner','owner',1)")
            c.execute(
                """INSERT OR IGNORE INTO memory_context_grants(
                     workspace_id, actor_principal_id, memory_user_id, capability,
                     granted_by_principal_id, grant_source_ref, created_at
                   ) VALUES('ws','owner','workbench:ws','memory.read','owner','test:setup',?)""",
                (self.clock_box["now"],),
            )
            c.execute(
                "INSERT INTO projects(id,workspace_id,title,goal,state,created_at,updated_at) "
                "VALUES('proj-wb','ws','WorkBench 反碎片化','合流时间线','active',?,?)",
                (self.clock_box["now"], self.clock_box["now"]),
            )
            c.execute(
                """INSERT INTO delegation_profiles(
                     id,workspace_id,work_class,status,version,max_autonomy_level,
                     created_by_principal_id,approved_by_principal_id,
                     allowed_actions_json,reversible_actions_json,
                     review_actions_json,mandatory_approval_conditions_json,created_at,updated_at)
                   VALUES('prof-1','ws','agent-reports','active',1,'agent_supervised','owner','owner','[]','[]','[]','[]',?,?)""",
                (self.clock_box["now"], self.clock_box["now"]),
            )
        self.agy_token = "T" * 40
        executors.register(self.db, "ws", "agy", "Antigravity (agy)", self.agy_token)
        self.owner_actor = ActorContext("ws", "owner", "owner", "owner")
        self.agy_actor = ActorContext("ws", "agy", "editor", "executor")

        self.ts_state = _MockTrueSpanState()
        self.mrmem_srv = HTTPServer(("127.0.0.1", 0), _make_truespan_handler(self.ts_state))
        self.mrmem_port = self.mrmem_srv.server_address[1]
        threading.Thread(target=self.mrmem_srv.serve_forever, daemon=True).start()

        self.app = WorkbenchApp(self.db, host_token="H" * 32, clock=lambda: self.clock_box["now"])
        self.app.memory_bridge = MemoryBridge(
            self.db,
            mrmem_url=f"http://127.0.0.1:{self.mrmem_port}",
            mrmem_token="mrmem-tok",
            api_mode="truespan_v41",
            clock=lambda: self.clock_box["now"],
        )
        self.wb_srv = HTTPServer(("127.0.0.1", 0), make_handler(self.app))
        self.wb_port = self.wb_srv.server_address[1]
        threading.Thread(target=self.wb_srv.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.wb_srv.shutdown()
        self.wb_srv.server_close()
        self.mrmem_srv.shutdown()
        self.mrmem_srv.server_close()
        self.tmp.cleanup()

    def _exec_post(self, path: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.wb_port}{path}",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.agy_token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            return exc.code, json.loads(raw) if raw else {"error": exc.code}

    def test_task_memory_links_auto_chain_slot_updates_merge_bridge_and_offline_replay(self) -> None:
        # 1. Create target task T_tgt and write two consecutive agent_notes -> auto-chained via `after`
        st, p_tgt = self._exec_post("/v1/executor/promote_session_task", {
            "idempotency_key": "p-tgt",
            "title": "主任务：双轨记忆桥接",
            "project_id": "proj-wb",
            "session_id": "s-tgt",
        })
        self.assertEqual(st, 200, p_tgt)
        tgt_id = p_tgt["result"]["task_id"]
        tgt_asg = p_tgt["result"]["assignment_id"]

        self.clock_box["now"] = "2026-12-18T09:00:00Z"
        st, rep1 = self._exec_post("/v1/executor/report", {
            "idempotency_key": "r-tgt-1",
            "assignment_id": tgt_asg,
            "text": "排查第一轮问题，定位零 LLM 写入格式。",
            "agent_notes": "踩坑 1：memory_bridge.py L130 需要先正则洗净 7 位 SHA 再送进 inline_proposal。",
        })
        self.assertEqual(st, 200, rep1)
        n1 = rep1["result"]["agent_notes_memory"]["touched_ids"][0]
        self.assertEqual(n1, "N1")
        self.assertEqual(self.ts_state.adds[-1]["inline_proposal"]["items"][0]["action"], "new")
        self.assertNotIn("after", self.ts_state.adds[-1]["inline_proposal"]["items"][0])

        self.clock_box["now"] = "2026-12-18T10:00:00Z"
        st, rep2 = self._exec_post("/v1/executor/report", {
            "idempotency_key": "r-tgt-2",
            "assignment_id": tgt_asg,
            "text": "完成第二轮验证，补齐切片保护。",
            "agent_notes": "踩坑 2：长文本超过 16 spans 会被拒，必须按 <=12 spans 切 chunk。",
        })
        self.assertEqual(st, 200, rep2)
        n2 = rep2["result"]["agent_notes_memory"]["touched_ids"][0]
        self.assertEqual(n2, "N2")
        prop2 = self.ts_state.adds[-1]["inline_proposal"]["items"][0]
        self.assertEqual(prop2["action"], "new")
        self.assertEqual(prop2["after"], [n1])

        # 2. Submit deliverable v1 and v2 on same artifact_slot -> v2 sends `action="updates"` on v1 slot SB!
        self.clock_box["now"] = "2026-12-18T11:00:00Z"
        st, d1 = self._exec_post("/v1/executor/submit_deliverable", {
            "idempotency_key": "d-slot-1",
            "assignment_id": tgt_asg,
            "title": "记忆桥接模块",
            "artifact_ref": "commit:111aaaa",
            "artifact_slot": "memory-bridge",
            "summary": "第一版实现零 LLM 内联提案。",
        })
        self.assertEqual(st, 200, d1)
        n_slot_v1 = d1["result"]["deliverable_slot_memory"]["touched_ids"][0]
        self.assertEqual(d1["result"]["deliverable_slot_memory"]["action"], "new")

        self.clock_box["now"] = "2026-12-18T12:00:00Z"
        st, d2 = self._exec_post("/v1/executor/submit_deliverable", {
            "idempotency_key": "d-slot-2",
            "assignment_id": tgt_asg,
            "title": "记忆桥接模块",
            "artifact_ref": "commit:222bbbb",
            "artifact_slot": "memory-bridge",
            "summary": "第二版补齐 task_memory_links 落盘。",
        })
        self.assertEqual(st, 200, d2)
        self.assertEqual(d2["result"]["revision"], 2)
        self.assertEqual(d2["result"]["deliverable_slot_memory"]["action"], "updates")
        self.assertEqual(d2["result"]["deliverable_slot_memory"]["superseded_sb_id"], n_slot_v1)
        n_slot_v2 = d2["result"]["deliverable_slot_memory"]["touched_ids"][0]
        slot_v2_item = self.ts_state.adds[-1]["inline_proposal"]["items"][0]
        self.assertEqual(slot_v2_item["action"], "updates")
        self.assertEqual(slot_v2_item["target_id"], n_slot_v1)
        self.assertEqual(slot_v2_item["updates"], [n_slot_v1])

        # 3. Create draft task T_src with its own agent_notes + overlapping slot, then merge T_src -> T_tgt
        self.clock_box["now"] = "2026-12-18T13:00:00Z"
        st, p_src = self._exec_post("/v1/executor/promote_session_task", {
            "idempotency_key": "p-src",
            "title": "草稿单：重试队列漂移排查",
            "project_id": "proj-wb",
            "session_id": "s-src",
        })
        self.assertEqual(st, 200, p_src)
        src_id = p_src["result"]["task_id"]
        src_asg = p_src["result"]["assignment_id"]

        st, rep_src = self._exec_post("/v1/executor/report", {
            "idempotency_key": "r-src-1",
            "assignment_id": src_asg,
            "text": "排查离线重试队列补发。",
            "agent_notes": "草稿单避坑：replay_pending 补发成功也必须回写 task_memory_links，否则断网写丢映射。",
        })
        self.assertEqual(st, 200, rep_src)
        n_src = rep_src["result"]["agent_notes_memory"]["touched_ids"][0]

        self.clock_box["now"] = "2026-12-18T13:30:00Z"
        st, d_src = self._exec_post("/v1/executor/submit_deliverable", {
            "idempotency_key": "d-src-slot-1",
            "assignment_id": src_asg,
            "title": "记忆桥接模块",
            "artifact_ref": "commit:333cccc",
            "artifact_slot": "memory-bridge",
            "summary": "草稿单同槽位交付：补齐离线补发映射回填。",
        })
        self.assertEqual(st, 200, d_src)
        n_src_slot = d_src["result"]["deliverable_slot_memory"]["touched_ids"][0]

        self.clock_box["now"] = "2026-12-18T14:00:00Z"
        adds_before_merge = len(self.ts_state.adds)
        st, merged = self._exec_post("/v1/executor/merge_tasks", {
            "idempotency_key": "merge-1",
            "source_task_id": src_id,
            "target_task_id": tgt_id,
            "reason": "合并重试队列避坑到主任务时间线",
        })
        self.assertEqual(st, 200, merged)
        self.assertTrue(merged["result"]["merged"])
        self.assertEqual(merged["result"]["moved"]["memory_links"], 2)
        self.assertTrue(merged["result"]["merge_memory"]["bridged"])

        # Verify MR-Mem received a causal `after` merge_bridge (NOT destructive `updates` hiding n_src!)
        merge_add = self.ts_state.adds[adds_before_merge]
        merge_item = merge_add["inline_proposal"]["items"][0]
        self.assertEqual(merge_item["action"], "new")
        self.assertIn(n_src_slot, merge_item["after"])
        self.assertEqual(len(merge_item["after"]), 2)

        # Verify coalesced same-slot deliverable supersedes ALL prior slot SBs (both target's AND source's!)
        slot_upd = merged["result"]["merge_memory"]["coalesced_slot_updates"]
        self.assertEqual(len(slot_upd), 1)
        sup_ids = slot_upd[0]["superseded_sb_ids"]
        self.assertIn(n_slot_v2, sup_ids)
        self.assertIn(n_src_slot, sup_ids)
        slot_merge_item = self.ts_state.adds[adds_before_merge + 1]["inline_proposal"]["items"][0]
        self.assertEqual(slot_merge_item["action"], "updates")
        self.assertIn(n_slot_v2, slot_merge_item["updates"])
        self.assertIn(n_src_slot, slot_merge_item["updates"])

        # Verify SQL task_memory_links moved n_src to tgt_id while preserving origin_task_id=src_id
        with closing(sqlite3.connect(self.db)) as c:
            c.row_factory = sqlite3.Row
            row = c.execute(
                "SELECT task_id, origin_task_id FROM task_memory_links WHERE sb_global_id=?",
                (n_src,),
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row["task_id"], tgt_id)
            self.assertEqual(row["origin_task_id"], src_id)

        # 4. Offline queue -> merge before replay -> replay_pending populates task_memory_links on target!
        self.clock_box["now"] = "2026-12-18T15:00:00Z"
        st, p_off = self._exec_post("/v1/executor/promote_session_task", {
            "idempotency_key": "p-off",
            "title": "离线期间草稿单",
            "project_id": "proj-wb",
            "session_id": "s-off",
        })
        off_id = p_off["result"]["task_id"]
        off_asg = p_off["result"]["assignment_id"]

        self.ts_state.fail_mode = True
        st, rep_off = self._exec_post("/v1/executor/report", {
            "idempotency_key": "r-off-1",
            "assignment_id": off_asg,
            "text": "离线状态下写入避坑笔记。",
            "agent_notes": "断网期间排队的避坑经验，恢复后自动回填映射表。",
        })
        self.assertEqual(st, 200, rep_off)
        self.assertTrue(rep_off["result"]["agent_notes_memory"]["queued"])

        st, m_off = self._exec_post("/v1/executor/merge_tasks", {
            "idempotency_key": "merge-off",
            "source_task_id": off_id,
            "target_task_id": tgt_id,
            "reason": "离线草稿单先行合入主单",
        })
        self.assertEqual(st, 200, m_off)
        self.assertEqual(m_off["result"]["moved"]["pending_memory_writes"], 1)

        self.ts_state.fail_mode = False
        replayed = self.app.memory_bridge.replay_pending()
        self.assertGreaterEqual(len(replayed["sent"]), 1)

        with closing(sqlite3.connect(self.db)) as c:
            c.row_factory = sqlite3.Row
            off_link = c.execute(
                "SELECT task_id, origin_task_id, sb_global_id FROM task_memory_links WHERE origin_task_id=?",
                (off_id,),
            ).fetchone()
            self.assertIsNotNone(off_link)
            self.assertEqual(off_link["task_id"], tgt_id)
            self.assertEqual(off_link["origin_task_id"], off_id)

    def test_dual_stream_pipeline_export_timeline_recursive_lineage_redaction_and_markdown(self) -> None:
        # Build a 2-level merge chain: T0 -> T1 -> T2 (main), with notes, slot coalesce, checkpoint & redacted event
        _, r0 = self._exec_post("/v1/executor/promote_session_task", {
            "idempotency_key": "exp-p0",
            "title": "草稿 0：早期验证",
            "project_id": "proj-wb",
            "session_id": "exp-s0",
        })
        t0, a0 = r0["result"]["task_id"], r0["result"]["assignment_id"]
        self.clock_box["now"] = "2026-12-18T09:10:00Z"
        r0_rep = self._exec_post("/v1/executor/report", {
            "idempotency_key": "exp-r0",
            "assignment_id": a0,
            "text": "草稿 0 完成初探。",
            "agent_notes": "初探发现 commit a4f6f14 在 memory_bridge.py L130 需要清洗 SHA。",
        })[1]
        sb_t0 = r0_rep["result"]["agent_notes_memory"]["touched_ids"][0]

        self.clock_box["now"] = "2026-12-18T10:00:00Z"
        _, r1 = self._exec_post("/v1/executor/promote_session_task", {
            "idempotency_key": "exp-p1",
            "title": "草稿 1：中期整合",
            "project_id": "proj-wb",
            "session_id": "exp-s1",
        })
        t1 = r1["result"]["task_id"]
        self.clock_box["now"] = "2026-12-18T10:20:00Z"
        self._exec_post("/v1/executor/merge_tasks", {
            "idempotency_key": "exp-m01",
            "source_task_id": t0,
            "target_task_id": t1,
            "reason": "将早期初探并入中期整合单",
        })
        # Redact one synthetic event on t1 to ensure redacted events NEVER leak into exported timeline
        with write_transaction(self.db) as c:
            c.execute(
                """INSERT INTO task_events(id,workspace_id,task_id,actor_id,kind,evidence_type,source_ref,channel,reason,occurred_at,recorded_at,redacted_at)
                   VALUES('ev-secret','ws',?,'agy','progress','verified_tool','ref','executor','不应导出的已脱敏事件','2026-12-18T10:25:00Z','2026-12-18T10:25:00Z','2026-12-18T10:26:00Z')""",
                (t1,),
            )

        self.clock_box["now"] = "2026-12-18T11:00:00Z"
        _, r2 = self._exec_post("/v1/executor/promote_session_task", {
            "idempotency_key": "exp-p2",
            "title": "主单：全周期合流导出",
            "project_id": "proj-wb",
            "session_id": "exp-s2",
        })
        t2, a2 = r2["result"]["task_id"], r2["result"]["assignment_id"]
        self.clock_box["now"] = "2026-12-18T11:30:00Z"
        cp_res = self._exec_post("/v1/executor/checkpoint", {
            "idempotency_key": "exp-cp2",
            "assignment_id": a2,
            "next_action": "合入草稿 1 并运行双流导出",
            "completed_steps": ["完成 task_memory_links 迁移"],
            "blockers": [],
            "agent_notes": "2026-12-18 交接避坑：必须递归展开 merged_from* 才能找回二级合流源单事件。",
        })[1]
        sb_cp2 = cp_res["result"]["agent_notes_memory"]["touched_ids"][0]
        self.clock_box["now"] = "2026-12-18T12:00:00Z"
        self._exec_post("/v1/executor/merge_tasks", {
            "idempotency_key": "exp-m12",
            "source_task_id": t1,
            "target_task_id": t2,
            "reason": "合并二级草稿链至主单",
        })

        # Seed rich MR-Mem Stretch + ProjectTree + Cross-Tree Analogy for export response
        self.ts_state.stretches = [
            {
                "stretch_id": "S21",
                "member_sb_ids": [sb_t0],
                "stretch_summary": "从零 LLM 清洗到跨单合流桥接",
                "arc_type": "SILENT_BLINDSPOT",
                "operator_tags": ["INDEPENDENT_RECEIPT_AUDIT"],
                "slot_expectation": "SQL 合单自动串联全部记忆",
                "slot_rupture": "缺少 SB ID 映射导致记忆块孤立",
                "slot_diagnosis": "写入后未持久化 touched_ids",
                "slot_operator": "落盘 task_memory_links 并补发 after 桥接",
                "occurred_start": "2026-12-18T09:10:00Z",
                "occurred_end": "2026-12-18T12:00:00Z",
                "known_at": "2026-12-18T12:05:00Z",
            }
        ]
        self.ts_state.project_trees = [
            {
                "tree_id": "PT01",
                "root_signature": "WorkBench 反碎片化合流",
                "active_sb_count": 3,
                "stretch_ids": ["S21"],
                "bridge_link_ids": ["L_BR_21"],
            }
        ]
        self.ts_state.cross_tree_analogies = [
            {
                "link_id": "L_AN_99",
                "stretch_a_id": "S21",
                "stretch_b_id": "S99",
                "confidence": 0.91,
                "rationale": "与 MR-Mem 睡眠协议均通过显式回执映射表消除静默脱节",
            }
        ]

        # 1. Ordinary executor requesting scope='full' MUST be rejected with 403
        st_forb, _ = self._exec_post("/v1/executor/pipeline_export_timeline", {
            "task_id": t2,
            "scope": "full",
        })
        self.assertEqual(st_forb, 403)

        # 2. Querying even the oldest merged draft ID `t0` follows merged_into forward to `t2`
        #    and recursively collects {t2, t1, t0}, exact sb_ids, SQL skeleton, stretches, and Markdown!
        st_exp, exp_resp = self._exec_post("/v1/executor/pipeline_export_timeline", {
            "task_id": t0,
            "format": "both",
        })
        self.assertEqual(st_exp, 200, exp_resp)
        res = exp_resp["result"]
        self.assertEqual(res["memory_scope"], "work")
        self.assertEqual(res["subject"]["id"], t2)
        self.assertEqual(set(res["lineage"]["family_task_ids"]), {t0, t1, t2})
        self.assertEqual(len(res["lineage"]["merge_edges"]), 2)
        self.assertEqual(res["memory_flesh"]["source_mode"], "exact_export_timeline")
        self.assertIn(sb_t0, res["memory_flesh"]["exact_sb_ids"])

        # Redacted event MUST NOT appear in SQL skeleton or Markdown
        md = res["markdown"]
        self.assertNotIn("不应导出的已脱敏事件", md)
        self.assertIn("草稿 0：早期验证", md)
        self.assertIn("a4f6f14", md)
        self.assertIn("S21", md)
        self.assertIn("Rupture", md)
        self.assertIn("PT01", md)
        self.assertIn("L_AN_99", md)

        # Verify date-only occurred_at_hint ('2026-12-18') on 11:30 note does NOT jump before 08:00 task creation!
        tl = res["merged_timeline"]
        first_created_idx = next(i for i, e in enumerate(tl) if e["entry_type"] == "sql_event" and e["kind"] == "created")
        cp_note_idx = next(i for i, e in enumerate(tl) if e["entry_type"] == "memory_block" and e["global_id"] == sb_cp2)
        self.assertGreater(cp_note_idx, first_created_idx)
        self.assertEqual(tl[cp_note_idx]["occurred_at"], "2026-12-18T11:30:00Z")

        # 3. Historical `as_of` symmetrically filters checkpoints (11:30 checkpoint hidden at 10:30 as_of)
        st_past, past_resp = self._exec_post("/v1/executor/pipeline_export_timeline", {
            "task_id": t2,
            "as_of": "2026-12-18T10:30:00Z",
            "format": "json",
        })
        self.assertEqual(st_past, 200, past_resp)
        self.assertEqual(past_resp["result"]["sql_skeleton"]["checkpoints"], [])

        # 4. Project-level export resolves merged drafts out of canonical_root_ids & reports merged_source_count=2
        proj_exact = pipeline_export_timeline(
            self.db,
            self.app.memory_bridge,
            self.owner_actor,
            {"project_id": "proj-wb", "format": "json"},
            now=self.clock_box["now"],
        )
        self.assertEqual(proj_exact["lineage"]["canonical_root_ids"], [t2])
        self.assertEqual(proj_exact["stats"]["merged_source_count"], 2)

        # 5. Revoked memory.read grant MUST raise Forbidden (never silently swallowed into unavailable/fuzzy!)
        from workdesk.errors import Forbidden
        with write_transaction(self.db) as c:
            c.execute(
                "UPDATE memory_context_grants SET revoked_at=? WHERE workspace_id='ws' AND actor_principal_id='owner'",
                (self.clock_box["now"],),
            )
        with self.assertRaises(Forbidden):
            pipeline_export_timeline(
                self.db,
                self.app.memory_bridge,
                self.owner_actor,
                {"task_id": t2, "format": "json"},
                now=self.clock_box["now"],
            )
        with write_transaction(self.db) as c:
            c.execute(
                "UPDATE memory_context_grants SET revoked_at=NULL WHERE workspace_id='ws' AND actor_principal_id='owner'"
            )

        # 6. Historical fuzzy fallback works cleanly when no task_memory_links exist
        self.ts_state.fuzzy_search_items = [
            {"global_id": "N888", "z_score": 3.5, "text": "历史遗留任务的语义回溯记忆"}
        ]
        with write_transaction(self.db) as c:
            c.execute("DELETE FROM task_memory_links")
        proj_exp = pipeline_export_timeline(
            self.db,
            self.app.memory_bridge,
            self.owner_actor,
            {"project_id": "proj-wb", "format": "both"},
            now=self.clock_box["now"],
        )
        self.assertEqual(proj_exp["kind"], "project")
        self.assertEqual(proj_exp["memory_flesh"]["source_mode"], "fuzzy_search_fallback")
        self.assertIn("历史遗留任务的语义回溯记忆", proj_exp["markdown"])

        # 7. Historical as_of MUST suppress untimestamped fuzzy fallback so future blocks cannot leak
        proj_past = pipeline_export_timeline(
            self.db,
            self.app.memory_bridge,
            self.owner_actor,
            {"project_id": "proj-wb", "as_of": "2020-01-01T00:00:00Z", "format": "json"},
            now=self.clock_box["now"],
        )
        self.assertEqual(proj_past["memory_flesh"]["blocks"], [])
        self.assertEqual(proj_past["memory_flesh"]["source_mode"], "empty")


if __name__ == "__main__":
    unittest.main()
