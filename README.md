# Agent WorkBench

[![quality](https://github.com/Jasonatafricanow/Agent-WorkBench/actions/workflows/quality.yml/badge.svg?branch=main)](https://github.com/Jasonatafricanow/Agent-WorkBench/actions/workflows/quality.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-%E2%89%A53.12-3776AB?logo=python&logoColor=white)
![Storage](https://img.shields.io/badge/storage-SQLite-003B57?logo=sqlite&logoColor=white)
![Tests](https://img.shields.io/badge/tests-532%20offline-2e7d4f)

[English](README.md) | [简体中文](README.zh-CN.md) | [llms.txt](llms.txt)

**A transactional SQL control plane where AI agents keep tasks moving while you are offline, and escalate only the exact decisions that need a human.**

<p align="center">
  <img src="docs/images/workbench-demo.gif" width="880" alt="Agent WorkBench live demo: Work dashboard, task detail, Calendar, Timeline, and Projects on seeded demo data">
</p>
<p align="center"><sub>Live capture of the 5-view read-only dashboard (<code>workdesk serve</code>) running on freshly seeded fictional demo tasks — NOW focus, pending human approval, deliverable sign-off, calendar, timeline, and project pool.</sub></p>

Most multi-agent setups break the moment you close the chat window: tasks live in fragile Markdown/chat logs, agents claim work is "done" without receipts, concurrent wake-ups race on files, and delegation is all-or-nothing. **Agent WorkBench** (`v0.3.1`, Schema `v33`, including [ADR-0008](docs/ADR-0008-WORKTREE-ISOLATION-AND-LIVE-OBSERVABILITY.md) `git worktree` isolation & live observability) puts tasks, deadlines, deliverables, approvals, and delegation ceilings under one SQL authority.

---

## Why Agent WorkBench

<p align="center">
  <img src="docs/images/workbench-vs-chat.svg" width="880" alt="Chat-only agent loop vs Agent WorkBench SQL control plane with progressive delegation">
</p>

| Pain Point in Chat-Only Agents | What Agent WorkBench Enforces | Reference |
| :--- | :--- | :--- |
| **Delegation is all-or-nothing** | **5-level progressive delegation** per work class — only the human owner can raise autonomy; pause/revoke takes effect immediately. | [ADR-0003](docs/ADR-0003-PROGRESSIVE-DELEGATION.md) |
| **Agents hallucinate "done" or move deadlines** | **Evidence-gated state transitions.** Closing, cancelling, or shifting an official due requires an explicit user message or verified tool receipt + `source_ref`. | `src/workdesk/task_service.py` |
| **Retries & concurrent runs corrupt state** | **Single-transaction batches** with `idempotency_key`, optimistic `expected_version`, and DB-enforced concurrency invariants reproduced on PostgreSQL. | [ADR-0004](docs/ADR-0004-DB-ENFORCED-CONCURRENCY-INVARIANTS.md) |
| **Multi-device / multi-agent sprawl** | **Cross-device dispatch, Auto-Reviewer, & 50 MB SHA-256 file transfer**, plus Mobile Hub 4-sentence boss briefs and default-collapsed Telegram alerts. | [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) |
| **Fragmented postmortems** | **Dual-stream Logic Pipeline Query** (`pipeline_trace` / `pipeline_export_timeline`) merges SQL task skeletons with `MR-Mem` work memory into auditable timelines. | [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md#4-production-packaging-inventory-v031--schema-v33) |

---

## Quickstart: Standalone (Mode A) vs. 7-Repo Suite (Mode B)

### Mode A — Standalone Single-Repo Run (Zero Sibling Repos, Zero API Keys, ~30s)

Run `Agent-WorkBench` completely on its own via Python CLI **or** single-repo Docker Compose — no `MR-Mem`, no `Mind-Runtime`, no cloud accounts required:

```bash
# Option A1: Local Python CLI + 5-view dashboard
python -m pip install -e .
python -m workdesk --db demo.sqlite bootstrap --workspace demo --title "Demo" \
  --owner owner --owner-name "Owner" --agent agent --agent-name "Work Agent"

WORKBENCH_HOST_TOKEN=change-me-0123456789 WORKBENCH_DASHBOARD_TOKEN=view \
WORKBENCH_DASHBOARD_WORKSPACE=demo WORKBENCH_DASHBOARD_PRINCIPAL=owner \
  python -m workdesk --db demo.sqlite serve     # http://127.0.0.1:8790 (any user, password "view")

# Option A2: Single-repo Docker Compose (workbench + workbench-outbox only)
cp deploy/workbench.env.example deploy/workbench.env
docker compose -f deploy/compose.example.yaml up -d --build
```

### Mode B — Optional Full 7-Repo NAS Host Suite (`deploy/compose.stack.yaml`)

When deploying the full local-first personal AI host, `deploy/compose.stack.yaml` composes 6 optional sibling checkouts alongside `Agent-WorkBench`: core `MR-Mem` + `Mind-Runtime`, optional `--profile insights` (`facetide-mcp`, `Atlas`), and optional `--profile health` (`Statebar-mcp`, `Nutrition-Tracker-MCP`). Full layout, env-var matrix, and container inventory: see [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

### Offline Test Suite (`532` Tests)

```bash
python -m unittest discover -s tests -v                                                      # 463 core Python tests
python -m unittest discover -s host/coding-progress -p "test_*.py" -v                        # 53 wake-runner tests
node --test tests/host_workbot.test.mjs tests/host_mind_runtime.test.mjs tests/host_companion_daemon.test.mjs  # 16 Node host tests
```

---

## Core Highlights

- **Strict Authority Separation**: WorkBench SQL owns tasks, deadlines, dependencies, deliverables, and autonomy caps. It never calls an LLM or sends messages directly — the Agent Host owns runs/sessions, [Mind Runtime](https://github.com/Jasonatafricanow/Mind-Runtime) owns wake intent, and [MR-Mem](https://github.com/Jasonatafricanow/MR-Mem) owns semantic memory. Caller identity comes strictly from authenticated actor context, never untrusted tool arguments.
- **Human-in-the-Loop Suspend & Auto-Resume**: Agents pause cleanly on `ask_human` or `request_approval` (bound to one exact operation batch) and wake automatically once you reply or approve from the dashboard or Telegram.
- **Anti-Fragmentation & Risk-Tiered Auto-Review**: `find_active_tasks`, `promote_session_task`, and `merge_my_tasks` coalesce duplicate work with revisioned deliverable slots, while independent review (`light`/`deep`) filters noise before your `p0_pinned` / `batch_bucket` inbox.
- **Bidirectional Statebar DND Awareness**: Outbound Telegram notifications defer politely during `sleeping`/`meeting`/`driving` while letting `P0` alerts break through.

---

## MCP Adapter Surface & Credential Scoping

- **Role-Scoped Tools (`35` total across 2 host adapters · `5` gated by role/mode)**: `host/coding-progress/agent_mcp.py` exposes `32` stdio MCP tools (`10` shared base tools + `2` read-only reviewer-only tools when `agent == "reviewer"` + `20` executor tools, of which `3` interactive-only tools are hidden when `WORKBENCH_HEADLESS` or `WORKBENCH_ASSIGNMENT_ID` is set). `host/pi-executor/index.ts` adds `3` lightweight Pi coding-agent tools (`workbench_my_inbox`, `workbench_accept`, `workbench_report`).
- **Fail-Closed Without a Paired Server**: `Agent-WorkBench` is a standalone SQLite HTTP control plane (`workdesk serve`); its stdio MCP adapter (`python host/coding-progress/agent_mcp.py <agent>`) is an **authenticated per-executor client** requiring optional `pip install ".[mcp]"` plus a registered `settings.json` and local device credential (`Windows DPAPI` `.dpapi` or POSIX `0600` `.key`). Unauthenticated zero-config MCP sandboxes therefore cannot auto-boot it — by design.
- **Per-Component Credential Isolation**: Repo-wide static scans (such as M8ven) aggregate optional env vars across every separate component in this repo (HTTP server tokens, optional `MR-Mem`/`Mind-Runtime`/`Statebar`/`Facetide` bridge tokens, optional Telegram outbox tokens, and optional companion LLM keys). The stdio MCP adapter itself reads **only its single local executor token** — zero cloud LLM keys, zero Telegram tokens, and zero direct SQLite access — with server-enforced principal identity and sensitive-path file-transfer blocklists (`host/coding-progress/bridge.py`). See [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md#5-mcp-adapter-surface--credential-scoping).

---

## Honest Trade-Offs & Known Limits

- **No model call inside a SQL transaction**: Webhooks, timers, and subagent write-backs only insert deduplicated `wake_events` rows (milliseconds of lock time).
- **One background lane per workspace**: Concurrent wake-ups queue cleanly rather than fighting over write locks; one slow Run (default 600s lease) delays subsequent timers.
- **Expired leases become `unknown`, never blind retries**: WorkBench never guesses whether an external side effect happened; a human or host ledger reconciles it.
- **SQLite-first, PostgreSQL-hardened**: Single-node SQLite WAL is ideal for a personal NAS; four concurrency invariants were reproduced on PostgreSQL and pushed into DB constraints ([ADR-0004](docs/ADR-0004-DB-ENFORCED-CONCURRENCY-INVARIANTS.md)). High-concurrency load throughput is not benchmarked.

---

## Documentation

Start with **[ADR-0003: Progressive Delegation](docs/ADR-0003-PROGRESSIVE-DELEGATION.md)**, then explore:

- [ARCHITECTURE.md](ARCHITECTURE.md) — One-page map of module dependencies, interface contracts, and known pitfalls
- [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) — 7-repository Docker Compose setup, env-var matrix, and full `v0.3.1` / Schema `v33` capability inventory
- [docs/ADR-0008-WORKTREE-ISOLATION-AND-LIVE-OBSERVABILITY.md](docs/ADR-0008-WORKTREE-ISOLATION-AND-LIVE-OBSERVABILITY.md) — `git worktree` physical isolation & three-layer live process observability (Phase A–C)
- [docs/ADR-0004-DB-ENFORCED-CONCURRENCY-INVARIANTS.md](docs/ADR-0004-DB-ENFORCED-CONCURRENCY-INVARIANTS.md) — Database-enforced concurrency guarantees
- [docs/PROJECT_BLUEPRINT.md](docs/PROJECT_BLUEPRINT.md) (Chinese) — Full blueprint, state machine, and failure handling
- [docs/CROSS_REPO_INTERFACE_MATRIX.md](docs/CROSS_REPO_INTERFACE_MATRIX.md) & [docs/SYSTEM_COMPONENT_BOUNDARIES.md](docs/SYSTEM_COMPONENT_BOUNDARIES.md) (Chinese) — Multi-repo protocol & ownership boundaries
- [docs/FRAMEWORK_STATUS.md](docs/FRAMEWORK_STATUS.md) & [docs/DEV_LOG.md](docs/DEV_LOG.md) — Itemized implementation ledger & development log

## Companion Suite

- **Core stack**: **[Agent-WorkBench](https://github.com/Jasonatafricanow/Agent-WorkBench)** · [Mind-Runtime](https://github.com/Jasonatafricanow/Mind-Runtime) · [MR-Mem](https://github.com/Jasonatafricanow/MR-Mem)
- **Insights (`--profile insights`)**: [facetide-mcp](https://github.com/Jasonatafricanow/facetide-mcp) · [Atlas](https://github.com/Jasonatafricanow/Atlas)
- **Health (`--profile health`)**: [Statebar-mcp](https://github.com/Jasonatafricanow/Statebar-mcp) · [Nutrition-Tracker-MCP](https://github.com/Jasonatafricanow/Nutrition-Tracker-MCP)

MIT License — see [LICENSE](LICENSE).
