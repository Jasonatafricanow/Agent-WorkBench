# Agent WorkBench

[![quality](https://github.com/Jasonatafricanow/Agent-WorkBench/actions/workflows/quality.yml/badge.svg?branch=main)](https://github.com/Jasonatafricanow/Agent-WorkBench/actions/workflows/quality.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-%E2%89%A53.12-3776AB?logo=python&logoColor=white)
![Storage](https://img.shields.io/badge/storage-SQLite-003B57?logo=sqlite&logoColor=white)
![Tests](https://img.shields.io/badge/tests-183%20offline-2e7d4f)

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
python -m unittest discover -s tests -v        # 离线运行：不调模型、不联网、不需要凭据
python -m workdesk --db demo.sqlite bootstrap --workspace demo --title "Demo" \
  --owner owner --owner-name "Owner" --agent agent --agent-name "Work Agent"
WORKBENCH_HOST_TOKEN=change-me-0123456789 WORKBENCH_DASHBOARD_TOKEN=view \
WORKBENCH_DASHBOARD_WORKSPACE=demo WORKBENCH_DASHBOARD_PRINCIPAL=owner \
  python -m workdesk --db demo.sqlite serve     # 看板在 http://127.0.0.1:8790（用户名任意，密码 view）
```

## 管什么，不管什么

WorkBench 的 SQL 是任务、截止日、依赖、提醒、承诺、交付物、责任人和 Agent 自主级别的唯一事实来源。它**不**运行 Agent：会话和工具调用归 Agent Host，唤醒意图归 [Mind Runtime](https://github.com/Jasonatafricanow/Mind-Runtime)，语义记忆归 [MR-Mem](https://github.com/Jasonatafricanow/MR-Mem)。Agent 只能通过固定的工具门面、带着已认证的身份访问 WorkBench，参数里自带的用户 ID、角色和来源一律不信。详见[组件边界](docs/SYSTEM_COMPONENT_BOUNDARIES.md)。

## 当前状态

已在真实 SQLite 文件上实现并测试：任务状态机、责任委托、定时器和周期任务、派发与结果对账、绑定到单次工具调用的审批、消息发件箱、身份与入站、HTTP 接口，以及五视图只读看板（工作台、日历、时间线、项目池、生活）。逐项状态见 [FRAMEWORK_STATUS.md](docs/FRAMEWORK_STATUS.md)。

尚未完成：真实 Telegram 机器人接线、MR-Mem 消费记忆发件箱、生产部署。这些接通之前，不能算完整的生产系统。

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

## 许可

MIT，见 [LICENSE](LICENSE)。
