# Agent WorkBench

[![quality](https://github.com/Jasonatafricanow/Agent-WorkBench/actions/workflows/quality.yml/badge.svg?branch=main)](https://github.com/Jasonatafricanow/Agent-WorkBench/actions/workflows/quality.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-%E2%89%A53.12-3776AB?logo=python&logoColor=white)
![Storage](https://img.shields.io/badge/storage-SQLite-003B57?logo=sqlite&logoColor=white)
![Tests](https://img.shields.io/badge/tests-183%20offline-2e7d4f)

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
python -m unittest discover -s tests -v        # offline: no model calls, no network, no credentials
python -m workdesk --db demo.sqlite bootstrap --workspace demo --title "Demo" \
  --owner owner --owner-name "Owner" --agent agent --agent-name "Work Agent"
WORKBENCH_HOST_TOKEN=change-me-0123456789 WORKBENCH_DASHBOARD_TOKEN=view \
WORKBENCH_DASHBOARD_WORKSPACE=demo WORKBENCH_DASHBOARD_PRINCIPAL=owner \
  python -m workdesk --db demo.sqlite serve     # dashboard at http://127.0.0.1:8790 (any user, password "view")
```

## What it owns, and what it does not

WorkBench SQL is the single source of truth for tasks, deadlines, dependencies, reminders, commitments, deliverables, who is responsible and how much autonomy the agent has. It does **not** run the agent: the Agent Host keeps sessions and tool calls, [Mind Runtime](https://github.com/Jasonatafricanow/Mind-Runtime) keeps wake intent, and [MR-Mem](https://github.com/Jasonatafricanow/MR-Mem) keeps semantic memory. Agents reach WorkBench through a fixed tool facade with an authenticated actor context; user IDs, roles or sources inside agent arguments are never trusted. See [system component boundaries](docs/SYSTEM_COMPONENT_BOUNDARIES.md) (Chinese).

## Status

Built and tested on a real SQLite file: the task state machine, delegation, timers and recurring schedules, dispatch with outcome reconciliation, approvals bound to one exact tool call, delivery outbox, identity and inbound intake, HTTP API and the five-view read-only dashboard (work, calendar, timeline, project pool, life). Item-by-item status is in [FRAMEWORK_STATUS.md](docs/FRAMEWORK_STATUS.md).

Not finished: live Telegram bot wiring, MR-Mem consuming the memory outbox, and a production deployment. Until those are connected this is not a complete production system.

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

## License

MIT — see [LICENSE](LICENSE).
