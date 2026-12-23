# Agent WorkBench — Deployment, Full-Stack Compose & Release Inventory

> Standalone single-repo vs. 7-repository Docker Compose deployment instructions, environment variable reference, MCP adapter credential scoping, and the complete v0.3.1 (Schema v33) capability inventory moved out of [README.md](../README.md) / [README.zh-CN.md](../README.zh-CN.md).

---

## 1. Deployment Modes: Standalone (Mode A) vs. Full 7-Repo Suite (Mode B)

### Mode A — Standalone Single-Repo Run (Zero Sibling Repos, Zero API Keys)

Run `Agent-WorkBench` on its own without cloning any companion repository:

- **Local Python CLI**: `python -m workdesk --db demo.sqlite bootstrap ...` then `python -m workdesk --db demo.sqlite serve` (see [README.md](../README.md)).
- **Single-Repo Docker Compose** (`deploy/compose.example.yaml` — builds only `workbench` + `workbench-outbox` from this repo):

```bash
cp deploy/workbench.env.example deploy/workbench.env
# Set random WORKBENCH_HOST_TOKEN and WORKBENCH_DASHBOARD_TOKEN in deploy/workbench.env
docker compose -f deploy/compose.example.yaml up -d --build
```

### Mode B — Full-Stack Quickstart (7-Repository Docker Compose)

To run the full 7-repository companion & workbench suite together, place all repositories side by side in a shared parent directory (`deploy/compose.stack.yaml` resolves sibling build contexts relative to `deploy/` as `../../MR-Mem`, `../../Mind-Runtime`, `../../facetide-mcp`, `../../Atlas`, `../../Nutrition-Tracker-MCP`, and `../../Statebar-mcp`):

> **Why sibling source builds instead of GHCR defaults?** Four companion repos (`MR-Mem`, `facetide-mcp`, `Statebar-mcp`, `Nutrition-Tracker-MCP`) already publish GHCR images, whereas `Agent-WorkBench`, `Mind-Runtime`, and `Atlas` currently build locally from source. `deploy/compose.stack.yaml` therefore keeps deterministic `${*_BUILD_CONTEXT:-../../<Repo>}` source builds across all 7 repos (enforced by `tests/test_deploy_packaging_hygiene.py`).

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

---

## 2. Core Containers & Environment Variables

| Area | Container / Entry | Key environment variables & defaults |
|---|---|---|
| **Published ports** | `mr-mem`, `mind-runtime`, `workbench` | `STACK_BIND_HOST` (`127.0.0.1`), `WORKBENCH_PORT` (`8790`), `WORKBENCH_LAN_PORT` (`8791`), `MRMEM_PORT` (`8880`), `MIND_RUNTIME_PORT` (`8881`) |
| **Navigation & branding** | `workbench` (`Dockerfile`) | `WORKBENCH_HUB_TITLE`, `WORKBENCH_NAV_LINKS_JSON`, `WORKBENCH_ASSISTANT_NAME` |
| **MR-Mem bridge** | `workbench` | `MRMEM_URL`, `MRMEM_TOKEN`, `WORKBENCH_MRMEM_API_MODE` (`v2` default for MR-Mem v0.2 `/add` + `/search`, `truespan_v41` for TrueSpan v4.1, or `legacy` for legacy `mrmem-vector`) |
| **Telegram outbox delivery** | `workbench-outbox` (`workdesk dispatch-outbox --interval-seconds 15`) | `WORKBENCH_BOT_TOKENS_JSON`, `TG_BOT_TOKEN`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_PROXY`, `WORKBENCH_TG_DEFAULT_COLLAPSE` (`1`, sends multi-line notices collapsed by default with on-demand expand; flushes Mind-Runtime callbacks even without a Telegram token) |
| **Statebar bridge** | `workbench` / `workbench-outbox` | `WORKBENCH_STATEBAR_URL`, `WORKBENCH_STATEBAR_TOKEN`, `WORKBENCH_STATEBAR_SUBJECT` (`default-user`), `WORKBENCH_BUS_URL`, `WORKBENCH_BUS_TOKEN` (optional; human-only outbound probes + inbound DND throttling) |
| **Proactive companion daemon** | `wb-mr-companion` (`Dockerfile.companion`) | `MR_AGENT_ID` (`assistant`), `MR_PULSE_INTERVAL_MS` (`60000`), `MR_COMPANION_LLM_BASE_URL`, `MR_COMPANION_LLM_API_KEY`, `MR_COMPANION_LLM_MODEL`, `MR_COMPANION_TEMPLATE_FALLBACK` (`0`); supports single-shot check `node host/mind-runtime-companion/daemon.mjs --once` |

---

## 3. Architecture Flow & Ownership Boundaries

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

WorkBench SQL is the single source of truth for tasks, deadlines, dependencies, reminders, commitments, deliverables, who is responsible, and how much autonomy the agent has. It does **not** run the agent: the Agent Host keeps sessions and tool calls, [Mind Runtime](https://github.com/Jasonatafricanow/Mind-Runtime) keeps wake intent, and [MR-Mem](https://github.com/Jasonatafricanow/MR-Mem) keeps semantic memory. Agents reach WorkBench through a fixed tool facade with an authenticated actor context; user IDs, roles, or sources inside agent arguments are never trusted. See [SYSTEM_COMPONENT_BOUNDARIES.md](SYSTEM_COMPONENT_BOUNDARIES.md).

---

## 4. Production Packaging Inventory (`v0.3.1` / Schema `v33`)

- **Core SQLite WAL workbench & HTTP API (Schema v33)**: task state machine, progressive delegation, timers and recurring schedules, dispatch with outcome reconciliation, approvals bound to one exact tool call, identity and inbound intake, `git worktree` physical isolation & live process observability (`ADR-0008`), executor run telemetry/control (`wrap_up` / `kill`) with periodic patrol, and the five-view dashboard (`work`, `calendar`, `timeline`, `projects`, `life`).
- **Mobile Hub & 50 MB file delivery**: `/api/mobile/hub` structured boss briefs (4-sentence `boss_why`/`boss_what`/`boss_blocker`/`boss_verify`), batch triage, bulk accept, merge/supersede, and `/api/mobile/architecture`; disk-backed 50 MB binary streaming via `send_file_to_owner` (Telegram delivery) and `send_file_to_agent` / `list_inbox_files` / `download_inbox_file` (SHA-256 verified peer transfer).
- **Anti-fragmentation hand-in & MR-Mem split**: `find_active_tasks`, `promote_session_task(attach_task_id=...)`, `merge_my_tasks` with same-slot deliverable revision coalescing, interactive-only `record_interactive_completion` (direct timeline close with 1-click owner undo), and human-vs-agent memory routing (`agent_notes` → MR-Mem `work:*` via zero-LLM `inline_proposal` with `task_memory_links` provenance, intra-task `after` chaining, `artifact_slot` `updates`, merge `after` bridges, offline `replay_pending` backfill, plus `memory_hints` pre-warm on claim/resume/promote).
- **Auto-Reviewer, Telegram collapse & Logic Pipeline Query**: risk-tiered review (`light`/`deep`), evidence gate, blocking-only rework gating, `p0_pinned` vs `batch_bucket` owner queues, default-collapsed Telegram notifications (`wb:u:<delivery_id>` on-demand expand via `/v1/delivery/item`), two-tier role-isolated `pipeline_trace`/`pipeline_explain`/`pipeline_export_timeline` (`engineering` vs `full`; dual-stream SQL + MR-Mem JSON/Markdown postmortem export), and secretary full-domain AI triage (`personal_triage_read`).
- **Bidirectional Statebar bridge & companion loops**: human-only outbound activity probe (`probe_kind="workbench_human"`, hard-blocked on headless runs), inbound DND deferral (`sleeping`/`meeting`/`driving`) with P0 breakthrough in `workdesk dispatch-outbox`, plus `Dockerfile.companion` proactive pulse daemon (`daemon.mjs` with `--once` self-check).
- **Full-stack orchestration**: sibling-repo Docker Compose stack (`deploy/compose.stack.yaml` + `deploy/stack.env.example`) verified end-to-end across all 7 repositories.

---

## 5. MCP Adapter Surface & Credential Scoping

Static security/registry scanners (e.g., M8ven) inspect the entire repository across `src/` and `host/`. To interpret those findings accurately:

1. **Tool surface (`35` tools · `5` gated by role/mode)**:
   - `host/coding-progress/agent_mcp.py` (`32` stdio MCP tools): `10` shared base tools (`my_assignments`, `accept_assignment`, `find_active_tasks`, `task_query`, `work_memory_search`, `pipeline_trace`, `pipeline_explain`, `pipeline_export_timeline`, `full_triage_packet`, `submit_full_triage`), `2` read-only reviewer-only tools gated behind `agent == "reviewer"` (`submit_review`, `submit_triage`), and `20` executor tools gated behind `agent != "reviewer"` — of which `3` interactive-only tools (`resume_my_task`, `promote_session_task`, `record_interactive_completion`) are hidden when `WORKBENCH_HEADLESS` or `WORKBENCH_ASSIGNMENT_ID` is set (`2 + 3 = 5` config-gated).
   - `host/pi-executor/index.ts` (`3` Pi coding-agent extension tools): `workbench_my_inbox`, `workbench_accept`, `workbench_report`.
2. **Why zero-config MCP sandbox boot fails closed**:
   - `workdesk` is primarily a standalone SQLite HTTP control plane (`workdesk serve`). Its stdio MCP adapter (`python host/coding-progress/agent_mcp.py <agent>`) requires optional `pip install ".[mcp]"` plus a pre-provisioned `settings.json` and per-executor local credential (Windows DPAPI `.dpapi` or POSIX `0600` `.key` in `WORKBENCH_PROGRESS_DIR` / `state_dir()`) paired to a running WorkBench instance. Without a paired host server and executor identity, startup fails closed intentionally.
3. **Per-component credential isolation**:
   - Repo-wide scans count credential environment variables across **separate opt-in processes**: core HTTP server (`WORKBENCH_HOST_TOKEN`, `WORKBENCH_DASHBOARD_TOKEN`, `WORKBENCH_OWNER_TOKEN`, `WORKBENCH_COMPANION_TOKEN`, `WORKBENCH_REQUESTER_TOKENS`, `WORKBENCH_STATUS_TOKEN`), optional sibling service bridges (`MRMEM_TOKEN`, `MR_HTTP_TOKEN`, `WORKBENCH_STATEBAR_TOKEN`, `WORKBENCH_BUS_TOKEN`, `FACETIDE_SUMMARY_TOKEN`), optional Telegram outbox worker (`TG_BOT_TOKEN` / `TELEGRAM_BOT_TOKEN` / `WORKBOT_TELEGRAM_TOKEN` / `COMPANION_BOT_TOKEN`), and optional companion daemon (`MR_COMPANION_LLM_API_KEY`).
   - The **stdio MCP client process itself** never reads cloud LLM API keys, Telegram bot tokens, or the WorkBench SQLite file — it reads only its single local executor token (`device_store.credential(agent)`), enforces loopback HTTP or HTTPS/SSH transport, derives actor identity exclusively on the server, and blocks sensitive credential/SSH paths in `validate_upload_path` / `validate_download_dir` (`host/coding-progress/bridge.py`).

---

## 6. Full Offline Verification Commands (`532` Tests)

```bash
python -m pip install -e .
python -m unittest discover -s tests -v                                                      # 463 core Python tests (offline)
python -m unittest discover -s host/coding-progress -p "test_*.py" -v                        # 53 local wake-runner tests
node --test tests/host_workbot.test.mjs tests/host_mind_runtime.test.mjs tests/host_companion_daemon.test.mjs  # 16 Node host tests
```
