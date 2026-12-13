# ADR-0006: 单人多设备治理模式、四角色闭环与 Auto-Reviewer 架构固化

Status: accepted, 2026-12-13  
Supersedes / Extends: [ADR-0003](./ADR-0003-PROGRESSIVE-DELEGATION.md), [ADR-0005](./ADR-0005-ACCEPTANCE-AND-PROVENANCE.md)

## Context

`Agent-WorkBench` 已经完成 Schema v19、ADR-0003 渐进式授权、ADR-0004 数据库级并发不变量、ADR-0005 验收门禁与写来源审计，并在 `reviews.py` 中引入了独立 `reviewer` 雏形（默认 `gemini-4-carbon-medium`）。但在真实「**家庭 NAS 中心 + 单人多设备**」日常运行中暴露出三个结构性摩擦：

1. **单人多设备被套用了多租户强限制**：`host/coding-progress/wake_runner.py` 默认对 Claude Code 启用 `acceptEdits` + 8 项工具白名单 + `--strict-mcp-config`（屏蔽本机 `MR-Mem` 等全部 MCP），对 Codex 写死 `--full-auto`（受 `workspace-write` 与联网限制），对 AGY 按字面路径前缀限死读写。无头执行时频繁静默拒绝，导致“执行部门连自己工位工具都打不开”。
2. **Auto-Reviewer 尚未固化为架构闭环**：`reviews.py` 的模型路由与只读约束散落在常量与 `wake_runner.py` 分支中；当 `reviewer` 审出 `failed` 时，系统缺乏返工上限保护且每次打回都推送通知打扰主人；审出 `passed` 后也缺少轻量化的一键最终签收闭环。
3. **跨设备派单与执行观测偏轮询**：`host/coding-progress` 依赖 3 分钟定时轮询与 SSH/反代；缺乏三段式超时、真实上下文占用遥测及多机优先级降级能力，秘书（`patrol.py` / 助理 Agent）难以及时掌握并行任务的真实卡点。

与此同时，核心产品原则不可动摇：**任何事项即使 100% 完成且通过机审，也绝不静默自动结案**——必须存档并呈报给老板，由老板完成最终知情签收。

## Decision

### 1. 四角色 + 档案室核心闭环模型

将整个系统职责固化为五个清晰角色，单人与团队模式共享同一套流转骨架：

| 角色 | 对应系统组件 | 核心职责 | 权限与成本边界 |
| :--- | :--- | :--- | :--- |
| **老板 (Owner)** | Telegram 交互 / WorkBench 主人看板 | 下达目标、审批不可逆高危动作、**最终知情签收结案** | 唯一拥有最终 `ACCEPTED` / 结案签收权 |
| **秘书 (Assistant)** | 助理 Agent + `patrol.py` + `outbox_dispatcher` | 立项派单、后台并发巡检多个任务、异常/审批升级、**汇总合规结论向老板汇报** | 不直接改业务代码，只调度与汇报 |
| **执行部门 (Executors)** | 多台个人设备上的 `codex` / `claude` / `agy`（`wake_runner.py`） | 跨设备认领任务、独立完成开发/运维/调研并交单 | 单人多设备下放开本机开发权；团队模式按角色收紧 |
| **合规总监 (Auto-Reviewer)** | 独立 `reviewer` 执行器 + `reviews.py` | 仅针对交单产物做独立只读审查，出具 `passed` / `conditional` / `failed` 意见 | **永久只读 + 控本模型（`gemini-4-carbon-medium`）**，严禁自审 |
| **档案室 (Archive)** | 家庭 NAS 上的 `Agent-WorkBench` SQLite WAL | 唯一权威账本：任务、交单、合规意见、返工历史、终审签收永久存档 | 强制保留 ADR-0004 并发约束与写来源审计 |

```mermaid
flowchart TB
  OWNER["老板 (下达事项)"] --> SEC["秘书 (立项派单 + 后台巡检)"]
  SEC --> EXEC["执行部门 (多设备 Codex / Claude / AGY)"]
  EXEC -->|"交单 (submit_deliverable)"| REV["合规总监 (Auto-Reviewer: carbon-medium 只读)"]
  REV -->|"failed 且未超返工上限"| EXEC
  REV -->|"passed (合规可交付)"| ARCH["档案室存档 (WorkBench: 待老板最终确认)"]
  REV -->|"conditional 或返工超限"| ESC["秘书携风险清单升级汇报"]
  ARCH --> REP["秘书推送汇报 (Telegram + 看板待签收)"]
  ESC --> FINAL["老板最终拍板 / 一键签收闭环"]
  REP --> FINAL
```

### 2. 工作区治理模式：`solo`（单人多设备）vs `team` / `org`（团队分权）

在 `workspaces` 表新增 `governance_mode TEXT NOT NULL DEFAULT 'org'` 与 `review_policy_json TEXT NOT NULL DEFAULT '{}'`（Schema v20），并新增 `src/workdesk/policy.py` 收敛模式策略。默认值为 `'org'`，保证现有全部离线测试与既有强治理行为零破坏；家庭 NAS 个人实例切换为 `'solo'`。

| 策略项 | `solo`（单人多设备） | `team`（小团队） | `org`（多人/强治理，现状） |
| :--- | :--- | :--- | :--- |
| **拓扑假设** | 家庭 NAS 中心 + 本人多台入网设备 | NAS 中心 + 内部多成员 | 多角色 + 外部 requester 隔离 |
| **本机开发 CLI 权限** | 允许 `full_access`（放开沙箱与本机 MCP） | 半放开（按设备显式勾选 `full_access`） | 严格工具白名单 + `strict_mcp=true` |
| **默认授权层级 (ADR-0003)** | 内部开发任务默认高自由度，仅不可逆高危动作（prod 部署/删库/外发/资金）走审批 | 默认 L3 (`agent_bounded`)，跨模块与发布走审批 | 默认 L2 (`agent_supervised`) 逐级提权 |
| **合规总监 (`Auto-Reviewer`)** | **默认开启**：交单自动由 `carbon-medium` 审单；`failed` 自动打回返工（上限 2 次） | 默认开启；`failed` 自动打回返工 | 强制开启；返工与流转受成员权限约束 |
| **最终验收闭环** | **绝不跳过老板签收**：`passed` 后推 Telegram 一键签收卡，点确认即 `ACCEPTED` 并结案 | `passed` 后由 owner/指定验收人确认 | 强制人工逐项验收或填写 `waive_acceptance` 理由 |
| **永不降级底线** | `expected_version` 乐观锁、幂等键、ADR-0004 并发约束、过期租约转 `unknown`、凭据与 `*.dpapi` 拦截 | 同左 | 同左 |

### 3. Auto-Reviewer 架构固化（控本、防自审、自动返工、呈报签收）

1. **策略配置化（不再散落硬编码）**：
   - 将审核策略固化为 `review_policy`（存储在 `workspaces.review_policy_json`，带默认值）：
     - `default_model`: `gemini-4-carbon-medium`（专用于交单审核，严控 token 成本）
     - `fallback_when_same_family`: `claude-opus-5-5-high`（产出者同为 carbon 时自动回避防自审）
     - `fallback_when_unknown`: `gemini-4-neon-medium`
     - `auto_review_kinds`: `["code", "deploy"]`（可按 workspace 覆写）
     - `max_rework_rounds`: `2`（连续打回上限，防止无限返工烧 token）
     - `review_budget`: 审单独立硬时限（`idle_timeout_s=120`, `total_timeout_s=300`）与只读输入裁剪。
2. **合规打回自动返工闭环**：
   - 当 `op_executor_submit_review` 收到 `verdict == "failed"` 且该交付物累计 `rework_count < max_rework_rounds` 时：
     - 档案室记录合规意见，递增 `rework_count`，自动生成一条 `workbench.rework` 唤醒事件派回原产出执行器（附带 `issues` 整改清单）；
     - 返工阶段仅记录审计日志，不向老板发送打断式通知；
     - 若返工后仍 `failed`（达到上限）或审出 `conditional`，则停止自动派单，由秘书汇总历次合规意见向老板升级汇报。
3. **合规通过 → 轻量化老板最终签收**：
   - 当 `verdict == "passed"` 时，交付物 `review_status` 置为 `passed`，任务在看板进入“**合规已过 · 待最终确认**”置顶队列；
   - 秘书通过 `outbox_dispatcher` 推送精简 Telegram 汇报卡片（事项、执行部门、合规总监结论、产物/diff 引用），附带一键签收指令（`/accept <deliverable_id>` 或回调按钮）；
   - 老板在 Telegram 确认或在看板一键点击「确认收货并结案」，单事务内将交付物置为 `ACCEPTED`（记录 `channel=owner/telegram/cli`）并在无其他未验收交付物时直接将任务流转至 `DONE`。

### 4. 执行层松绑与多设备增强

保持 `workdesk` 服务端 Python 标准库零外部依赖：

1. **单人多设备执行松绑（`host/coding-progress/wake_runner.py`）**：
   - 引入本机显式开关 `full_access`（默认 `false`，主力机执行 `wake_runner.py enable --full-access` 开启；`is_review=True` 与 `build_wrapup_command()` **硬编码忽略此开关**，确保合规审单与收尾回合永远只读）：
     - **Claude Code**：`--permission-mode bypassPermissions`，未显式指定 `allow` 时不传 `--allowedTools`，`strict_mcp` 默认 `False`（保留本机 `MR-Mem` 等 MCP）。
     - **Codex**：由 `--full-auto` 切为 `--dangerously-bypass-approvals-and-sandbox`。
     - **AGY**：支持 `--dangerously-skip-permissions`，仍保留 `deny` 中的 `mcp(workbench-review:*)` 与 `*.dpapi`。
2. **三段式超时与真实上下文占用遥测**：
   - 将运行监控拆为 `queue_timeout`、`idle_timeout`（仅真实输出/工具事件续命，心跳不续命）与 `total_timeout`；
   - 提取 Codex `last_token_usage.total_tokens` 与 Claude 主调用输入 token 写入 `run_telemetry`，直接喂给 `src/workdesk/patrol.py` Tier 1 看门狗与合规审单成本监控。
3. **多设备优先级路由与能力上报（Phase 3）**：
   - 在 `/v1/executor/heartbeat` 扩展上报本机 `models_catalog` 与 `repo_bindings (path_ok, git_branch, dirty)`；
   - 按项目配置设备优先级（主力机 → 笔记本 → 备用机/NAS），首选设备离线时自动顺延派单（含审单节点跨设备路由），并用 `latest_checkpoint` 无感续跑。

## Consequences

- **单人体验显著减负**：主力机干活不再频繁撞无头权限墙；小问题由合规总监直接打回执行部门返工，老板只看合规通过后的最终呈报与真正需要拍板的异常/高危审批。
- **核心底线零妥协**：ADR-0004 并发不变量、ADR-0005 写来源审计与老板最终签收门禁完整保留，且审单模型成本被架构级锁定在 `gemini-4-carbon-medium` 只读预算内。
- **平滑扩展至团队**：未来接入小团队或多成员时，只需切换 `governance_mode` 为 `team`/`org`，即可无缝激活多级分权与受限执行沙箱，无需重构工作流。
