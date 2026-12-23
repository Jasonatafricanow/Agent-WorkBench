# Agent WorkBench

[![quality](https://github.com/Jasonatafricanow/Agent-WorkBench/actions/workflows/quality.yml/badge.svg?branch=main)](https://github.com/Jasonatafricanow/Agent-WorkBench/actions/workflows/quality.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-%E2%89%A53.12-3776AB?logo=python&logoColor=white)
![Storage](https://img.shields.io/badge/storage-SQLite-003B57?logo=sqlite&logoColor=white)
![Tests](https://img.shields.io/badge/tests-463%20offline-2e7d4f)

[English](README.md) | [简体中文](README.zh-CN.md)

**基于事务 SQL 控制面的个人 Agent 工作台：你离线时 Agent 持续推进任务，只把真正需要人拍板的事交回给你。**

<p align="center">
  <img src="docs/images/workbench-demo.gif" width="880" alt="Agent WorkBench 实机演示：工作台、任务详情、日历、时间线与项目池">
</p>
<p align="center"><sub>本地五视图只读看板（<code>workdesk serve</code>）实机录屏，运行在虚构演示库上：NOW 聚焦、待审批、待验收交付物、日历、时间线与项目池（零真实个人数据）。</sub></p>

绝大多数多 Agent 方案一旦关掉聊天框就会失控：任务散落在聊天记录和 Markdown 里、Agent 没证据就声称“已完成”、并发唤醒互相覆盖状态、权限要么全放开要么步步卡死。**Agent WorkBench**（`v0.3.1`，Schema `v33`，含 [ADR-0008](docs/ADR-0008-WORKTREE-ISOLATION-AND-LIVE-OBSERVABILITY.md) `git worktree` 物理隔离与三层实时可观测性）用单一 SQL 权威层统一托管任务、截止日、交付物、审批与分级授权上限。

---

## 解决什么痛点

<p align="center">
  <img src="docs/images/workbench-vs-chat.svg" width="880" alt="纯聊天式 Agent 循环 vs Agent WorkBench SQL 控制面与渐进式责任委托">
</p>

| 纯聊天 / Markdown Agent 常见痛点 | Agent WorkBench 的工程解法 | 设计依据 |
| :--- | :--- | :--- |
| **授权非黑即白（要么不敢放手、要么越权）** | **五级渐进式责任委托**：按工作类别设置自主上限，只有人类 owner 能调高，暂停或撤权立即生效。 | [ADR-0003](docs/ADR-0003-PROGRESSIVE-DELEGATION.md) |
| **Agent 幻觉“已完成”或悄悄改期** | **强证据门禁**：标记完成/取消或改官方截止日，必须附用户明确原话或工具验证回执与 `source_ref`。 | `src/workdesk/task_service.py` |
| **重试与并发执行把状态写花** | **单事务原子批次**：全量 `idempotency_key` + 乐观版本号 `expected_version` + 经 PostgreSQL 复现加固的数据库并发约束。 | [ADR-0004](docs/ADR-0004-DB-ENFORCED-CONCURRENCY-INVARIANTS.md) |
| **跨设备派单碎片化、通知刷屏** | **跨设备派单、独立自动审核与 50 MB SHA-256 文件直传**，配合 Mobile Hub 四句老板简报与 Telegram 默认折叠通知。 | [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) |
| **事后复盘找不到全链路因果** | **双流逻辑管线查询**（`pipeline_trace` / `pipeline_export_timeline`）自动合并 SQL 任务骨架与 `MR-Mem` 工作记忆。 | [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md#4-production-packaging-inventory-v031--schema-v31) |

---

## 30 秒快速上手

无需云账号、无需 API Key，三条命令在本地拉起 SQLite 工作区与五视图只读看板：

```bash
python -m pip install -e .
python -m workdesk --db demo.sqlite bootstrap --workspace demo --title "Demo" \
  --owner owner --owner-name "Owner" --agent agent --agent-name "Work Agent"

WORKBENCH_HOST_TOKEN=change-me-0123456789 WORKBENCH_DASHBOARD_TOKEN=view \
WORKBENCH_DASHBOARD_WORKSPACE=demo WORKBENCH_DASHBOARD_PRINCIPAL=owner \
  python -m workdesk --db demo.sqlite serve     # 浏览器打开 http://127.0.0.1:8790（用户名任意，密码 view）
```

运行全量离线测试套件（覆盖 Python 核心、本地唤醒执行器与 Node Host，共 `463` 项离线测试）：

```bash
python -m unittest discover -s tests -v                                                      # 413 个核心 Python 离线单测
python -m unittest discover -s host/coding-progress -p "test_*.py" -v                        # 35 个本地唤醒执行器单测
node --test tests/host_workbot.test.mjs tests/host_mind_runtime.test.mjs tests/host_companion_daemon.test.mjs  # 15 个 Node Host 单测
```

> **七仓 Docker Compose 整栈启动**（`MR-Mem`、`Mind-Runtime`、`facetide-mcp`、`Atlas`、`Statebar-mcp`、`Nutrition-Tracker-MCP`）与完整容器环境变量速查见 [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)。

---

## 核心优势

- **严格边界划分**：WorkBench SQL 只管任务、截止日、依赖、交付物、责任人与自主级别，**从不在事务里调模型或发消息**；会话和工具调用归 Agent Host，唤醒意图归 [Mind Runtime](https://github.com/Jasonatafricanow/Mind-Runtime)，语义记忆归 [MR-Mem](https://github.com/Jasonatafricanow/MR-Mem)。调用方身份只信认证后的 Actor 上下文，绝不信工具参数里自报的角色或 ID。
- **人机协同挂起与自动续跑**：Agent 遇到需要拍板或高风险动作时，通过 `ask_human` / `request_approval`（精确绑定单批操作）挂起任务；你在看板或 Telegram 回复/批准后自动唤醒续跑。
- **防碎片化交单与分级自动审核**：`find_active_tasks`、`promote_session_task` 与 `merge_my_tasks` 自动收敛重复子任务并递增交付物版本号，配合风险分级自动审核（`light`/`deep`），只把真正要拍板的事项推入 `p0_pinned` / `batch_bucket` 收件箱。
- **Statebar 双向免打扰联动**：在 `sleeping` / `meeting` / `driving` 期间自动顺延普通通知，同时保障 P0 紧急事项穿透。

---

## 坦诚的设计取舍与边界

- **事务里不跑模型**：Webhook、定时器和子 Agent 回写只往 `wake_events` 写一行去重记录（毫秒级锁占用），绝不让模型请求挡在数据库锁里。
- **每个 workspace 单后台 lane**：并发唤醒先排队再派发，避免写锁互搏；代价是一个慢 Run（默认 600s 租约）会压住后续定时器。
- **租约过期置 `unknown`，从不盲目重试**：无法判断外部副作用是否已发生时，交给人或 Host 账本对账，绝不执行两次。
- **先 SQLite，后 PostgreSQL**：单机 SQLite WAL 面向个人 NAS；四条依赖 SQLite 全库写锁的并发规则已在 PostgreSQL 上复现并下沉为数据库约束（[ADR-0004](docs/ADR-0004-DB-ENFORCED-CONCURRENCY-INVARIANTS.md)）。尚未做高并发写吞吐压测。

---

## 延伸阅读

**首先阅读：[责任转移与人类参与核心设计 ADR-0003](docs/ADR-0003-PROGRESSIVE-DELEGATION.md)**，然后按需查阅：

- [ARCHITECTURE.md](ARCHITECTURE.md) — 一页版架构地图（模块依赖、接口约定、已踩坑点）
- [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) — 七仓 Docker Compose 编排、容器环境变量矩阵与 `v0.3.1`（Schema `v33`）完整能力清单
- [docs/ADR-0008-WORKTREE-ISOLATION-AND-LIVE-OBSERVABILITY.md](docs/ADR-0008-WORKTREE-ISOLATION-AND-LIVE-OBSERVABILITY.md) — `git worktree` 物理隔离与三层真实进程可观测性（Phase A–C）
- [docs/ADR-0004-DB-ENFORCED-CONCURRENCY-INVARIANTS.md](docs/ADR-0004-DB-ENFORCED-CONCURRENCY-INVARIANTS.md) — 数据库约束级并发不变量
- [docs/PROJECT_BLUEPRINT.md](docs/PROJECT_BLUEPRINT.md) — 总体蓝图、状态机与故障处理
- [docs/CROSS_REPO_INTERFACE_MATRIX.md](docs/CROSS_REPO_INTERFACE_MATRIX.md) & [docs/SYSTEM_COMPONENT_BOUNDARIES.md](docs/SYSTEM_COMPONENT_BOUNDARIES.md) — 跨仓协作协议矩阵与系统组件边界
- [docs/FRAMEWORK_STATUS.md](docs/FRAMEWORK_STATUS.md) & [docs/DEV_LOG.md](docs/DEV_LOG.md) — 逐项状态台账与开发日志

## 配套七仓套件

- **核心栈**：**[Agent-WorkBench](https://github.com/Jasonatafricanow/Agent-WorkBench)** · [Mind-Runtime](https://github.com/Jasonatafricanow/Mind-Runtime) · [MR-Mem](https://github.com/Jasonatafricanow/MR-Mem)
- **洞察扩展（`--profile insights`）**：[facetide-mcp](https://github.com/Jasonatafricanow/facetide-mcp) · [Atlas](https://github.com/Jasonatafricanow/Atlas)
- **健康扩展（`--profile health`）**：[Statebar-mcp](https://github.com/Jasonatafricanow/Statebar-mcp) · [Nutrition-Tracker-MCP](https://github.com/Jasonatafricanow/Nutrition-Tracker-MCP)

MIT 许可 — 见 [LICENSE](LICENSE)。
