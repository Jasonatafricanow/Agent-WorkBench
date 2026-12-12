# Agent WorkBench architecture (one-page map)

A short map for someone about to change the code: how the modules in `src/workdesk/` depend on each
other, the contracts the Agent Host relies on, and the mistakes already made once. Why the work is
split this way is in [docs/PROJECT_BLUEPRINT.md](docs/PROJECT_BLUEPRINT.md) (Chinese); cross-repo
ownership is in [docs/CROSS_REPO_INTERFACE_MATRIX.md](docs/CROSS_REPO_INTERFACE_MATRIX.md).

Checked against `main` on 2026-12-05. The module table in the older
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) uses planning names (identity, domain, agent-tools, …);
the table below uses the real module files.

## 1. Core module dependencies

One Python package, `workdesk`, no runtime dependencies beyond the standard library
([`pyproject.toml`](pyproject.toml)). SQLite is the only store.

```mermaid
flowchart TB
  MAIN["__main__.py<br/>CLI: bootstrap, serve, bind-identity"] --> API
  API["http_api.py<br/>Host API + dashboard server"] --> TS & DISP & APPR & OUT & ID & DASH & UC["user_context.py<br/>memory grants"]
  DASH["dashboard.py · owner_ui.py · views.py<br/>read-only pages"] --> TS
  TS["task_service.py<br/>SqliteTaskService.apply"] --> DEL["delegation.py"] & SCH["scheduler.py<br/>timers, reminders"]
  DISP["dispatcher.py<br/>wake lane, lease, settle"] --> RB["runtime_bridge.py<br/>WakeEventStore"]
  ID["identity.py"] --> DISP & SCH
  APPR["approvals.py"]
  OUT["outboxes.py<br/>delivery + memory outbox"]
  TS & DISP & APPR & OUT & ID & SCH & RB --> ST[("storage.py<br/>SQLite, BEGIN IMMEDIATE, WAL<br/>db/schema.sql + db/migrations")]
```

| Module | Owns |
|---|---|
| [`storage.py`](src/workdesk/storage.py) | Connections, `write_transaction` (`BEGIN IMMEDIATE`), WAL, migrations from [`db/`](db) |
| [`task_service.py`](src/workdesk/task_service.py) | The one write path for tasks: a batch of operations in one transaction, with idempotency key, `expected_version`, evidence rules and requester isolation |
| [`delegation.py`](src/workdesk/delegation.py), [`promotion.py`](src/workdesk/promotion.py), [`profiles.py`](src/workdesk/profiles.py) | Progressive delegation levels and their ceilings ([ADR-0003](docs/ADR-0003-PROGRESSIVE-DELEGATION.md)) |
| [`dispatcher.py`](src/workdesk/dispatcher.py), [`runtime_bridge.py`](src/workdesk/runtime_bridge.py) | Wake-event inbox, one background lane per workspace, lease → settle / `unknown` |
| [`approvals.py`](src/workdesk/approvals.py) | Approval bound to one exact tool call, consumed once |
| [`outboxes.py`](src/workdesk/outboxes.py) | `delivery_outbox` (messages the Host sends) and `memory_outbox` (SourceRef pointers for MR-Mem) |
| [`identity.py`](src/workdesk/identity.py), [`user_context.py`](src/workdesk/user_context.py) | External identity → principal via server-side membership; memory grants |
| [`http_api.py`](src/workdesk/http_api.py), [`dashboard.py`](src/workdesk/dashboard.py), [`views.py`](src/workdesk/views.py), [`owner_ui.py`](src/workdesk/owner_ui.py) | HTTP surface and read-only views |
| [`host/pi-workbot/`](host/pi-workbot) | The Agent Host side (Node): Telegram gateway, tools, approval guard hook. Not part of the Python package |

## 2. Interface contracts

**Who owns what.** WorkBench SQL owns tasks, deadlines, dependencies, reminders, approvals and the
business inbox/outbox. The Agent Host owns sessions, Runs and tool execution; Mind Runtime owns wake
intent; MR-Mem owns semantic memory ([ADR-0002](docs/ADR-0002-ALWAYS-ON-OWNERSHIP.md)). WorkBench never
calls a model and never sends a message itself.

**Host API** (`POST`, JSON, `Authorization: Bearer $WORKBENCH_HOST_TOKEN`, token ≥ 16 chars):

| Group | Routes | Contract |
|---|---|---|
| Agent tools | `/v1/tools/list_tasks`, `get_task`, `change_tasks`, `whats_new` | The actor is resolved from `identity` (`provider`, `bot_id`, `external_user_id`) plus `workspace_id` through server-side membership. Roles or user IDs inside tool arguments are never trusted. `change_tasks` takes an `idempotency_key`; a retry with the same key returns the stored result. |
| Wake lane | `/v1/wake/claim`, `/v1/wake/settle`, `/v1/wake/unknown` | The Host pulls; one leased background event per workspace; an expired lease becomes `unknown`, never a silent retry. |
| Approvals | `/v1/approvals/request`, `decide`, `consume`, `/v1/tools/record_approval` | An approval matches one tool call and is consumed once. |
| Delivery | `/v1/delivery/enqueue`, `claim`, `settle`, `report` | A claimed message is leased to exactly one worker. |
| Memory | `/v1/memory/authorize`, `enqueue`, `claim`, `settle` | Only principals with an explicit grant may read or write work memory; the outbox carries SourceRef pointers, never raw text. |
| Intake | `/v1/intake/inbound`, `edited`, `retracted`, `finish` | Deduplicated inbound messages; edits and retractions are recorded, not overwritten. |

Errors carry a stable `code`: `NOT_FOUND`, `FORBIDDEN`, `INVALID`, `EVIDENCE_REQUIRED`,
`VERSION_CONFLICT`, `IDEMPOTENCY_CONFLICT` ([`errors.py`](src/workdesk/errors.py)). A companion bot
token (≥ 24 chars) reaches only the task tools and inbound recording, under its own bot id. The
dashboard uses HTTP Basic (viewer password read-only, owner token adds write forms).

## 3. Pitfalls already hit

| What went wrong | Fix / record | Guard now |
|---|---|---|
| Four "check, then act" rules (one background Run per workspace, idempotency receipt, outbox lease, wake dedupe) were only correct because SQLite serializes every writer. Reproduced on PostgreSQL 16: two live leases (write skew), a retry getting an error instead of its stored result, one message leased to two workers. | [#12](https://github.com/Jasonatafricanow/Agent-WorkBench/pull/12), [ADR-0004](docs/ADR-0004-DB-ENFORCED-CONCURRENCY-INVARIANTS.md): partial unique index `uq_wake_one_background_lease`, receipt claimed first with `ON CONFLICT DO NOTHING`, `AND status='pending'` on outbox updates, migration `0008`. | [`tests/test_concurrency_invariants.py`](tests/test_concurrency_invariants.py), [`scripts/pg_write_skew_repro.py`](scripts/pg_write_skew_repro.py) |
| The obvious PostgreSQL fix had its own trap: a unique violation aborts the whole transaction, losing the earlier "expired lease → unknown" update. | Lease attempt runs inside `SAVEPOINT lease`; only a conflict on that index means "lane busy", any other integrity error is re-raised. | Same test file (case 1c/1d in the repro script) |
| Catching a foreign-key error after the insert does not port to PostgreSQL (the transaction is already aborted). | Unknown workspace is checked **before** the receipt insert and raises `Forbidden`. | `test_concurrency_invariants.py` |
| Three audit rounds on 11-17 found, among others: forged sources accepted as evidence, an unrelated receipt accepted as proof of done, an approval approving the wrong call, crash-recovery gaps, CLI-simulated receipts. | Commits [`aed9715`](https://github.com/Jasonatafricanow/Agent-WorkBench/commit/aed9715) (13 findings), [`728b527`](https://github.com/Jasonatafricanow/Agent-WorkBench/commit/728b527) (18), [`b47adea`](https://github.com/Jasonatafricanow/Agent-WorkBench/commit/b47adea) (Codex round); log in [docs/DEV_LOG.md](docs/DEV_LOG.md). | Second audit: [`tests/test_round4.py`](tests/test_round4.py); third (Codex): [`tests/test_round5.py`](tests/test_round5.py), every reproduced counterexample must now be refused |

## 4. Rules a change must keep

- Every agent or user task change goes through `SqliteTaskService.apply`: one transaction,
  idempotency key, `expected_version`. Internal writers (`scheduler.py` for recurring tasks,
  `imports.py`, `identity.py`, `promotion.py`) write `tasks` directly; each of their updates bumps `version`,
  so a concurrent `expected_version` write still conflicts. Keep it that way in any new writer.
- No model call and no outbound send inside a transaction; a webhook, timer or sub-agent write-back
  only inserts one `wake_events` row.
- An expired lease is `unknown` and is settled by a person or the Host ledger, never re-run.
- Done/cancelled and official-deadline changes need an explicit user statement or a verified tool
  result plus a source reference.
- A concurrency rule must be enforced by the database (constraint, conditional update), not by
  SQLite's write lock ([ADR-0004](docs/ADR-0004-DB-ENFORCED-CONCURRENCY-INVARIANTS.md)).
- Not measured: write throughput under load. Not wired yet: live Telegram bot, MR-Mem consuming the
  memory outbox, production deployment.

## 中文说明

本文是 Agent WorkBench 的一页架构地图：第 1 节是 `src/workdesk/` 各模块的真实依赖（`storage.py` 是唯一的
SQLite 入口，`task_service.py` 是任务唯一写入口），第 2 节是给 Agent Host 的 HTTP 接口约定和错误码，第 3 节
是已经踩过的坑（ADR-0004 的 PostgreSQL 写偏斜、三轮审计）和对应的 PR、提交与测试。设计推导见
[docs/PROJECT_BLUEPRINT.md](docs/PROJECT_BLUEPRINT.md)。
