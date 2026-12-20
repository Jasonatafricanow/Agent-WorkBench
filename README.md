# Agent WorkBench

[![quality](https://github.com/Jasonatafricanow/Agent-WorkBench/actions/workflows/quality.yml/badge.svg?branch=main)](https://github.com/Jasonatafricanow/Agent-WorkBench/actions/workflows/quality.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-%E2%89%A53.12-3776AB?logo=python&logoColor=white)
![Storage](https://img.shields.io/badge/storage-SQLite-003B57?logo=sqlite&logoColor=white)
![Tests](https://img.shields.io/badge/tests-463%20offline-2e7d4f)

[English](README.md) | [简体中文](README.zh-CN.md)

**A SQL-backed work system where agents keep tasks moving while you are offline, and hand back only what needs a human.**

- **Responsibility moves in steps.** Each work class has an owner-approved ceiling on five delegation levels, from "agent only advises" to "agent handles routine work, human handles exceptions". Only the human owner can raise it, and a pause or revoke takes effect immediately ([ADR-0003](docs/ADR-0003-PROGRESSIVE-DELEGATION.md)).
- **Every change is one transaction.** A batch of task updates, events, reminders, delegation records and the receipt commits all-or-nothing, with idempotency keys and optimistic versioning.
- **Claims need evidence.** Marking work done or cancelled, or moving an official deadline, requires an explicit user statement or a verified tool result plus a source reference; requesters only ever see their own tasks.

<p align="center"><img src="docs/images/dashboard-demo.png" width="760" alt="Agent-WorkBench read-only dashboard with demo data"></p>
<p align="center"><sub>Read-only dashboard (工作台 view), running locally on a freshly seeded database with fictional demo tasks — no real data.</sub></p>

```mermaid
flowchart TB
  EV["Telegram messages /<br/>external events"] --> WB
  subgraph WB["Agent-WorkBench (SQL authority)"]
    direction TB
    T["tasks · events · timers ·<br/>dependencies · reminders"]
    DL["progressive delegation<br/>(ADR-0003)"]
    HI["Human Action Inbox"]
  end
  WB -->|"durable wake event"| H["Agent host<br/>sessions, runs, tool permissions"]
  H -->|"fixed tool facade"| WB
  H -.->|"authorised, read-only context"| MRM["MR-Mem<br/>semantic memory"]
  WB --> DSH["read-only dashboard<br/>work · calendar · timeline · projects · life"]
```

**首先阅读：[责任转移与人类参与核心设计 ADR-0003](docs/ADR-0003-PROGRESSIVE-DELEGATION.md)**，然后阅读 [总体蓝图、设计推导与整体框架](docs/PROJECT_BLUEPRINT.md)（为什么这样分工、数据流、状态机、模块依赖、故障与分阶段实施）。对应的跨仓边界见 [协作协议矩阵](docs/CROSS_REPO_INTERFACE_MATRIX.md)。

```bash
python -m pip install -e .
python -m unittest discover -s tests -v                                                      # 413 core Python tests (offline)
python -m unittest discover -s host/coding-progress -p "test_*.py" -v                        # 35 local wake-runner tests
node --test tests/host_workbot.test.mjs tests/host_mind_runtime.test.mjs tests/host_companion_daemon.test.mjs  # 15 Node host tests
python -m workdesk --db demo.sqlite bootstrap --workspace demo --title "Demo" \
  --owner owner --owner-name "Owner" --agent agent --agent-name "Work Agent"
WORKBENCH_HOST_TOKEN=change-me-0123456789 WORKBENCH_DASHBOARD_TOKEN=view \
WORKBENCH_DASHBOARD_WORKSPACE=demo WORKBENCH_DASHBOARD_PRINCIPAL=owner \
  python -m workdesk --db demo.sqlite serve     # dashboard at http://127.0.0.1:8790 (any user, password "view")
```

## Full-Stack Quickstart (Docker Compose)

To run the full 7-repository companion & workbench suite together, place all repositories side by side in a shared parent directory (`deploy/compose.stack.yaml` resolves sibling build contexts relative to `deploy/` as `../../MR-Mem`, `../../Mind-Runtime`, `../../facetide-mcp`, `../../Atlas`, `../../Nutrition-Tracker-MCP`, and `../../Statebar-mcp`):

```text
workspace/
├── Agent-WorkBench/
├── MR-Mem/
├── Mind-Runtime/
├── facetide-mcp/
├── Atlas/
├── Nutrition-Tracker-MCP/
└── Statebar-mcp/
```

Start the core stack (`mr-mem`, `mind-runtime`, `workbench`, `workbench-outbox`, `wb-mr-companion`) from `Agent-WorkBench/`:

```bash
cp deploy/stack.env.example deploy/stack.env
# Fill in independent random tokens and API keys in deploy/stack.env
docker compose --env-file deploy/stack.env -f deploy/compose.stack.yaml up -d --build
```

Optional Compose profiles:

- `--profile insights`: adds [facetide-mcp](https://github.com/Jasonatafricanow/facetide-mcp) (`:8766`) and [Atlas](https://github.com/Jasonatafricanow/Atlas) (`:8767`) read-only memory views.
- `--profile health`: adds [Nutrition-Tracker-MCP](https://github.com/Jasonatafricanow/Nutrition-Tracker-MCP) (`:3456` / `:3457`) and [Statebar-mcp](https://github.com/Jasonatafricanow/Statebar-mcp) (`:8765`).

### Core containers & key environment variables

| Area | Container / Entry | Key environment variables & defaults |
|---|---|---|
| **Published ports** | `mr-mem`, `mind-runtime`, `workbench` | `STACK_BIND_HOST` (`127.0.0.1`), `WORKBENCH_PORT` (`8790`), `WORKBENCH_LAN_PORT` (`8791`), `MRMEM_PORT` (`8880`), `MIND_RUNTIME_PORT` (`8881`) |
| **Navigation & branding** | `workbench` (`deploy/Dockerfile`) | `WORKBENCH_HUB_TITLE`, `WORKBENCH_NAV_LINKS_JSON`, `WORKBENCH_ASSISTANT_NAME` |
| **MR-Mem bridge** | `workbench` | `MRMEM_URL`, `MRMEM_TOKEN`, `WORKBENCH_MRMEM_API_MODE` (`v2` default for MR-Mem v0.2 `/add` + `/search`, `truespan_v41` for TrueSpan v4.1, or `legacy` for legacy `mrmem-vector`) |
| **Telegram outbox delivery** | `workbench-outbox` (`workdesk dispatch-outbox --interval-seconds 15`) | `WORKBENCH_BOT_TOKENS_JSON`, `TG_BOT_TOKEN`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_PROXY`, `WORKBENCH_TG_DEFAULT_COLLAPSE` (`1`, sends multi-line notices collapsed by default with on-demand expand; flushes Mind-Runtime callbacks even without a Telegram token) |
| **Statebar bridge** | `workbench` / `workbench-outbox` | `WORKBENCH_STATEBAR_URL`, `WORKBENCH_STATEBAR_TOKEN`, `WORKBENCH_STATEBAR_SUBJECT` (`default-user`), `WORKBENCH_BUS_URL`, `WORKBENCH_BUS_TOKEN` (optional; human-only outbound probes + inbound DND throttling) |
| **Proactive companion daemon** | `wb-mr-companion` (`Dockerfile.companion`) | `MR_AGENT_ID` (`assistant`), `MR_PULSE_INTERVAL_MS` (`60000`), `MR_COMPANION_LLM_BASE_URL`, `MR_COMPANION_LLM_API_KEY`, `MR_COMPANION_LLM_MODEL`, `MR_COMPANION_TEMPLATE_FALLBACK` (`0`); supports single-shot check `node host/mind-runtime-companion/daemon.mjs --once` |

## What it owns, and what it does not

WorkBench SQL is the single source of truth for tasks, deadlines, dependencies, reminders, commitments, deliverables, who is responsible and how much autonomy the agent has. It does **not** run the agent: the Agent Host keeps sessions and tool calls, [Mind Runtime](https://github.com/Jasonatafricanow/Mind-Runtime) keeps wake intent, and [MR-Mem](https://github.com/Jasonatafricanow/MR-Mem) keeps semantic memory. Agents reach WorkBench through a fixed tool facade with an authenticated actor context; user IDs, roles or sources inside agent arguments are never trusted. See [system component boundaries](docs/SYSTEM_COMPONENT_BOUNDARIES.md) (Chinese).

## Status

Production-packaged in **v0.3.0+** (**Schema v31**, offline tests across Python core, local wake-runner, and Node host suites, plus clean-wheel cold-start verification in CI):

- **Core SQLite WAL workbench & HTTP API (Schema v31)**: task state machine, progressive delegation, timers and recurring schedules, dispatch with outcome reconciliation, approvals bound to one exact tool call, identity and inbound intake, executor run telemetry/control (`wrap_up` / `kill`) with periodic patrol, and the five-view dashboard (`work`, `calendar`, `timeline`, `projects`, `life`).
- **Mobile Hub & 50 MB file delivery**: `/api/mobile/hub` structured boss briefs (4-sentence `boss_why`/`boss_what`/`boss_blocker`/`boss_verify`), batch triage, bulk accept, merge/supersede, and `/api/mobile/architecture`; disk-backed 50 MB binary streaming via `send_file_to_owner` (Telegram delivery) and `send_file_to_agent` / `list_inbox_files` / `download_inbox_file` (SHA-256 verified peer transfer).
- **Anti-fragmentation hand-in & MR-Mem split**: `find_active_tasks`, `promote_session_task(attach_task_id=...)`, `merge_my_tasks` with same-slot deliverable revision coalescing, interactive-only `record_interactive_completion` (direct timeline close with 1-click owner undo), and human-vs-agent memory routing (`agent_notes` → MR-Mem `work:*` via zero-LLM `inline_proposal` with `task_memory_links` provenance, intra-task `after` chaining, `artifact_slot` `updates`, merge `after` bridges, offline `replay_pending` backfill, plus `memory_hints` pre-warm on claim/resume/promote).
- **Auto-Reviewer, Telegram collapse & Logic Pipeline Query**: risk-tiered review (`light`/`deep`), evidence gate, blocking-only rework gating, `p0_pinned` vs `batch_bucket` owner queues, default-collapsed Telegram notifications (`wb:u:<delivery_id>` on-demand expand via `/v1/delivery/item`), two-tier role-isolated `pipeline_trace`/`pipeline_explain`/`pipeline_export_timeline` (`engineering` vs `full`; dual-stream SQL + MR-Mem JSON/Markdown postmortem export), and secretary full-domain AI triage (`personal_triage_read`).
- **Bidirectional Statebar bridge & companion loops**: human-only outbound activity probe (`probe_kind="workbench_human"`, hard-blocked on headless runs), inbound DND deferral (`sleeping`/`meeting`/`driving`) with P0 breakthrough in `workdesk dispatch-outbox`, plus `Dockerfile.companion` proactive pulse daemon (`daemon.mjs` with `--once` self-check).
- **Full-stack orchestration**: sibling-repo Docker Compose stack (`deploy/compose.stack.yaml` + `deploy/stack.env.example`) verified end-to-end across all 7 repositories.

Item-by-item historical status is in [FRAMEWORK_STATUS.md](docs/FRAMEWORK_STATUS.md).

## Design trade-offs and known limits

- **No model call inside a transaction.** WorkBench never runs a model or sends a message; the Agent Host does. A webhook, timer or sub-agent write-back only inserts one row into the `wake_events` inbox (deduplicated on `(origin, origin_event_id)`), so concurrent wake-ups cost milliseconds of lock time, not a model round-trip.
- **One background lane per workspace.** Concurrent wake-ups queue up before dispatch instead of fighting over the write lock. The price: throughput is one Run at a time, and one slow Run (lease 600 s by default) holds up later timers and webhooks. Chat replies run in the Host's own per-chat lane; when a chat turn and a background Run touch the same task, `expected_version` makes the later writer re-read, at the cost of one wasted model call.
- **An expired lease becomes `unknown`, never a retry.** WorkBench cannot tell whether the side effect already happened, so a person (or the Host ledger) settles it instead of running it twice.
- **SQLite first, PostgreSQL later.** Single-node SQLite + WAL suits one owner on a NAS. Four rules used to hold only because SQLite serializes every writer; they were reproduced on PostgreSQL and moved into database constraints ([ADR-0004](docs/ADR-0004-DB-ENFORCED-CONCURRENCY-INVARIANTS.md)). Not measured: write throughput under load, since there is no load test.

## Read next

- [ARCHITECTURE.md](ARCHITECTURE.md): one-page map of module dependencies, interface contracts and pitfalls already hit
- [ADR-0003: Progressive Delegation](docs/ADR-0003-PROGRESSIVE-DELEGATION.md): the core design
- [ADR-0004: concurrency invariants enforced by the database](docs/ADR-0004-DB-ENFORCED-CONCURRENCY-INVARIANTS.md): four rules that only held because SQLite serializes every writer, reproduced on PostgreSQL and moved into database constraints
- [Project blueprint](docs/PROJECT_BLUEPRINT.md) (Chinese): why the work is split this way, data flow, state machine, failure handling
- [Cross-repo interface matrix](docs/CROSS_REPO_INTERFACE_MATRIX.md) (Chinese)
- [Development log](docs/DEV_LOG.md) and the [previous README with dated progress notes](docs/README_HISTORY.zh-CN.md) (Chinese)

## Companion Suite (Full-Stack Deployment)

This repository is part of a modular 7-repository personal agent suite. Each component runs standalone, or together via the public Docker Compose stack in **[Agent-WorkBench](https://github.com/Jasonatafricanow/Agent-WorkBench)** (`deploy/compose.stack.yaml`):

- **Core stack**: **[Agent-WorkBench](https://github.com/Jasonatafricanow/Agent-WorkBench)** (task SQL authority, dashboard, outbox dispatcher, companion daemon) · [Mind-Runtime](https://github.com/Jasonatafricanow/Mind-Runtime) (wake intent & proactive ledger) · [MR-Mem](https://github.com/Jasonatafricanow/MR-Mem) (semantic memory & MCP)
- **Insights profile (`--profile insights`)**: [facetide-mcp](https://github.com/Jasonatafricanow/facetide-mcp) · [Atlas](https://github.com/Jasonatafricanow/Atlas)
- **Health profile (`--profile health`)**: [Statebar-mcp](https://github.com/Jasonatafricanow/Statebar-mcp) · [Nutrition-Tracker-MCP](https://github.com/Jasonatafricanow/Nutrition-Tracker-MCP)

## License

MIT — see [LICENSE](LICENSE).
