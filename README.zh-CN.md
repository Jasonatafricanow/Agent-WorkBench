# Agent WorkBench

[![quality](https://github.com/Jasonatafricanow/Agent-WorkBench/actions/workflows/quality.yml/badge.svg?branch=main)](https://github.com/Jasonatafricanow/Agent-WorkBench/actions/workflows/quality.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-%E2%89%A53.12-3776AB?logo=python&logoColor=white)
![Storage](https://img.shields.io/badge/storage-SQLite-003B57?logo=sqlite&logoColor=white)
![Tests](https://img.shields.io/badge/tests-463%20offline-2e7d4f)

[English](README.md) | [简体中文](README.zh-CN.md)

**基于 SQL 的工作系统：你离线时 Agent 继续推进任务，只把需要人来判断的事交回给你。**

- **责任分级转移。** 每类工作有一个 owner 批准的上限，共五级，从“Agent 只给建议”到“Agent 处理常规工作，人只处理例外”。只有人类 owner 能调高，暂停或撤权立即生效（[ADR-0003](docs/ADR-0003-PROGRESSIVE-DELEGATION.md)）。
- **每次改动都是一个事务。** 一批任务更新、事件、提醒、委托记录和回执要么全部提交，要么全部回滚，带幂等键和乐观版本号。
- **结论要有证据。** 标记完成或取消、改官方截止日，需要用户明确表态或经过验证的工具结果，并附来源；提需求的人只能看到自己提的任务。

<p align="center"><img src="docs/images/dashboard-demo.png" width="760" alt="Agent-WorkBench read-only dashboard with demo data"></p>
<p align="center"><sub>只读看板（工作台视图），在本地新建的数据库上运行，任务都是虚构的演示数据。</sub></p>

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
python -m unittest discover -s tests -v                                                      # 413 个核心 Python 离线单测
python -m unittest discover -s host/coding-progress -p "test_*.py" -v                        # 35 个本地唤醒执行器单测
node --test tests/host_workbot.test.mjs tests/host_mind_runtime.test.mjs tests/host_companion_daemon.test.mjs  # 15 个 Node Host 单测
python -m workdesk --db demo.sqlite bootstrap --workspace demo --title "Demo" \
  --owner owner --owner-name "Owner" --agent agent --agent-name "Work Agent"
WORKBENCH_HOST_TOKEN=change-me-0123456789 WORKBENCH_DASHBOARD_TOKEN=view \
WORKBENCH_DASHBOARD_WORKSPACE=demo WORKBENCH_DASHBOARD_PRINCIPAL=owner \
  python -m workdesk --db demo.sqlite serve     # 看板在 http://127.0.0.1:8790（用户名任意，密码 view）
```

## 七仓整栈快速启动（Docker Compose）

如需一键拉起完整的 7 仓个人 Agent 套件，请将七个仓库按同级目录并排检出（`deploy/compose.stack.yaml` 默认相对于 `deploy/` 引用 `../../MR-Mem`、`../../Mind-Runtime`、`../../facetide-mcp`、`../../Atlas`、`../../Nutrition-Tracker-MCP`、`../../Statebar-mcp`）：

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

在 `Agent-WorkBench/` 目录下执行三步启动核心栈（`mr-mem`、`mind-runtime`、`workbench`、`workbench-outbox`、`wb-mr-companion`）：

```bash
cp deploy/stack.env.example deploy/stack.env
# 在 deploy/stack.env 中填入各服务独立的随机令牌与模型 API Key
docker compose --env-file deploy/stack.env -f deploy/compose.stack.yaml up -d --build
```

可选 Profile：

- `--profile insights`：拉起 [facetide-mcp](https://github.com/Jasonatafricanow/facetide-mcp)（`:8766`）+ [Atlas](https://github.com/Jasonatafricanow/Atlas)（`:8767`）只读记忆视图。
- `--profile health`：拉起 [Nutrition-Tracker-MCP](https://github.com/Jasonatafricanow/Nutrition-Tracker-MCP)（`:3456` / `:3457`）+ [Statebar-mcp](https://github.com/Jasonatafricanow/Statebar-mcp)（`:8765`）。

### 核心容器与关键环境变量速查

| 分类 | 容器 / 入口 | 关键环境变量与默认值 |
|---|---|---|
| **默认端口** | `mr-mem`、`mind-runtime`、`workbench` | `STACK_BIND_HOST`（默认 `127.0.0.1`）、`WORKBENCH_PORT`（`8790`）、`WORKBENCH_LAN_PORT`（`8791`）、`MRMEM_PORT`（`8880`）、`MIND_RUNTIME_PORT`（`8881`） |
| **导航与品牌** | `workbench`（`deploy/Dockerfile`） | `WORKBENCH_HUB_TITLE`、`WORKBENCH_NAV_LINKS_JSON`、`WORKBENCH_ASSISTANT_NAME` |
| **MR-Mem 兼容模式** | `workbench` | `MRMEM_URL`、`MRMEM_TOKEN`、`WORKBENCH_MRMEM_API_MODE`（默认 `v2` 走 MR-Mem v0.2 `/add` + `/search`，`truespan_v41` 走 TrueSpan v4.1，对接旧版 `mrmem-vector` 时设为 `legacy`） |
| **Telegram 投递** | `workbench-outbox`（`workdesk dispatch-outbox --interval-seconds 15`） | `WORKBENCH_BOT_TOKENS_JSON`、`TG_BOT_TOKEN`、`TELEGRAM_BOT_TOKEN`、`TELEGRAM_PROXY`、`WORKBENCH_TG_DEFAULT_COLLAPSE`（默认 `1`，多行通知默认折叠并支持按需展开；未配置 Bot Token 时仍会常驻冲刷 Mind-Runtime 回调） |
| **Statebar 桥接** | `workbench` / `workbench-outbox` | `WORKBENCH_STATEBAR_URL`、`WORKBENCH_STATEBAR_TOKEN`、`WORKBENCH_STATEBAR_SUBJECT`（默认 `default-user`）、`WORKBENCH_BUS_URL`、`WORKBENCH_BUS_TOKEN`（可选；仅人类交互上报 + 入站免打扰节流） |
| **Companion 守护进程** | `wb-mr-companion`（`Dockerfile.companion`） | `MR_AGENT_ID`（`assistant`）、`MR_PULSE_INTERVAL_MS`（`60000`）、`MR_COMPANION_LLM_BASE_URL`、`MR_COMPANION_LLM_API_KEY`、`MR_COMPANION_LLM_MODEL`、`MR_COMPANION_TEMPLATE_FALLBACK`（`0`）；支持 `node host/mind-runtime-companion/daemon.mjs --once` 单次自检 |

## 管什么，不管什么

WorkBench 的 SQL 是任务、截止日、依赖、提醒、承诺、交付物、责任人和 Agent 自主级别的唯一事实来源。它**不**运行 Agent：会话和工具调用归 Agent Host，唤醒意图归 [Mind Runtime](https://github.com/Jasonatafricanow/Mind-Runtime)，语义记忆归 [MR-Mem](https://github.com/Jasonatafricanow/MR-Mem)。Agent 只能通过固定的工具门面、带着已认证的身份访问 WorkBench，参数里自带的用户 ID、角色和来源一律不信。详见[组件边界](docs/SYSTEM_COMPONENT_BOUNDARIES.md)。

## 当前状态

**v0.3.0+** 已完成打包与端到端验证（**Schema v31**，覆盖 Python 核心、本地唤醒执行器与 Node Host 套件，并在 CI 中通过 Clean Wheel 冷启动门禁）：

- **SQLite WAL 工作台与 HTTP API（Schema v31）**：任务状态机、渐进式责任委托、定时器与周期任务、派发与结果对账、绑定到单次工具调用的审批、身份与入站、执行器遥测/远程控制（`wrap_up` / `kill`）与周期轮检，以及五视图看板（工作台、日历、时间线、项目池、生活）。
- **Mobile Hub 与 50 MB 文件直传**：`/api/mobile/hub` 结构化四句老板简报（`boss_why`/`boss_what`/`boss_blocker`/`boss_verify`）、批量体检、批量签收、合并/作废与 `/api/mobile/architecture`；基于磁盘落盘的 50 MB 原始二进制流式投递（`send_file_to_owner` 发 Telegram，`send_file_to_agent` / `list_inbox_files` / `download_inbox_file` 跨设备 SHA-256 校验互传）。
- **防碎片化交单与 MR-Mem 人机分工**：`find_active_tasks`、`promote_session_task(attach_task_id=...)`、`merge_my_tasks`（同槽位交付物版本号递增合并）、仅限交互态的 `record_interactive_completion`（现场确认直记时间线，老板可一键撤销重开），以及人机记忆分流（`agent_notes` 经零 LLM `inline_proposal` 自动写入 MR-Mem `work:*` 并落盘 `task_memory_links`，支持同任务 `after` 自动串联、同 `artifact_slot` 叠版 `updates`、合单 `after` 桥接、离线 `replay_pending` 映射回填，及认领/接续/升单时自动预热 `memory_hints`）。
- **自动审核、Telegram 默认折叠与逻辑管线查询**：风险分级审核（`light`/`deep`）、证据门禁、仅阻断项打回返工、`p0_pinned` / `batch_bucket` 双桶验收、Telegram 通知默认折叠（`wb:u:<delivery_id>` 按需展开，重启不失效）、两层角色隔离的 `pipeline_trace`/`pipeline_explain`/`pipeline_export_timeline`（`engineering` vs `full`；支持递归 `merged_from*` SQL 骨架 + MR-Mem `work:*` 血肉双流合流导出 JSON 与 Markdown 复盘稿），以及秘书/差事专员全域 AI 体检（`personal_triage_read`）。
- **Statebar 双向桥接与伴随守护闭环**：仅真实人类交互动作上报 `probe_kind="workbench_human"`（后台无人值守硬拦截），`workdesk dispatch-outbox` 在 `sleeping`/`meeting`/`driving` 时顺延常规通知并放行 P0 穿透，以及 `Dockerfile.companion` 主动伴随脉冲守护进程。
- **七仓 Docker Compose 整栈编排**：`deploy/compose.stack.yaml` + `deploy/stack.env.example` 已在真 Docker Compose 环境完成全栈验证。

逐项历史状态见 [FRAMEWORK_STATUS.md](docs/FRAMEWORK_STATUS.md)。

## 设计取舍与已知限制

- **事务里不跑模型。** WorkBench 不调用模型、不发消息，这些归 Agent Host。Webhook、定时器、子 Agent 回写都只是往 `wake_events` 收件箱插一行（按 `(origin, origin_event_id)` 去重），并发唤醒只占毫秒级的写锁，不会让模型调用挡在锁里。
- **每个 workspace 只有一条后台 lane。** 并发唤醒在派发前排队，而不是在写锁上互相等。代价是吞吐上限就是一个 Run 的时长，一个慢 Run（租约默认 600 秒）会压住后面的定时器和 Webhook。聊天回复走 Host 自己的按会话 lane；聊天和后台 Run 同时改同一任务时，靠 `expected_version` 让后到者重读，代价是浪费一次模型调用。
- **租约过期变成 `unknown`，从不自动重跑。** WorkBench 无法知道副作用是否已经发生，所以交给人或 Host 账本对账，而不是执行两次。
- **先 SQLite，后 PostgreSQL。** 单机 SQLite + WAL 适合一个人在 NAS 上用。曾有四条规则只因 SQLite 全库写锁才成立，已在 PostgreSQL 上复现并改成数据库约束（[ADR-0004](docs/ADR-0004-DB-ENFORCED-CONCURRENCY-INVARIANTS.md)）。没有测过的：高负载下的写吞吐，目前没有压测。

## 延伸阅读

- [ARCHITECTURE.md](ARCHITECTURE.md)：一页版架构地图（模块依赖、接口约定、已踩坑点，英文为主）
- [ADR-0003：责任转移与人类参与](docs/ADR-0003-PROGRESSIVE-DELEGATION.md)：核心设计
- [ADR-0004：并发不变量交给数据库约束](docs/ADR-0004-DB-ENFORCED-CONCURRENCY-INVARIANTS.md)：四条只靠 SQLite 全库写锁才成立的规则，在 PostgreSQL 上复现后改成约束（英文）
- [总体蓝图](docs/PROJECT_BLUEPRINT.md)：为什么这样分工、数据流、状态机、故障处理
- [跨仓协作协议矩阵](docs/CROSS_REPO_INTERFACE_MATRIX.md)
- [开发日志](docs/DEV_LOG.md)，以及按日期记录进度的[旧版 README](docs/README_HISTORY.zh-CN.md)

## Companion Suite (Full-Stack Deployment)

This repository is part of a modular 7-repository personal agent suite. Each component runs standalone, or together via the public Docker Compose stack in **[Agent-WorkBench](https://github.com/Jasonatafricanow/Agent-WorkBench)** (`deploy/compose.stack.yaml`):

- **Core stack**: **[Agent-WorkBench](https://github.com/Jasonatafricanow/Agent-WorkBench)** (task SQL authority, dashboard, outbox dispatcher, companion daemon) · [Mind-Runtime](https://github.com/Jasonatafricanow/Mind-Runtime) (wake intent & proactive ledger) · [MR-Mem](https://github.com/Jasonatafricanow/MR-Mem) (semantic memory & MCP)
- **Insights profile (`--profile insights`)**: [facetide-mcp](https://github.com/Jasonatafricanow/facetide-mcp) · [Atlas](https://github.com/Jasonatafricanow/Atlas)
- **Health profile (`--profile health`)**: [Statebar-mcp](https://github.com/Jasonatafricanow/Statebar-mcp) · [Nutrition-Tracker-MCP](https://github.com/Jasonatafricanow/Nutrition-Tracker-MCP)

## 许可

MIT，见 [LICENSE](LICENSE)。
