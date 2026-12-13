# ADR-0007: Always-On 自 Loop 接力引擎、逻辑池跨设备派单与凭据注入代理

Status: accepted, 2026-12-13  
Builds on: [ADR-0004](ADR-0004-DB-ENFORCED-CONCURRENCY-INVARIANTS.md), [ADR-0005](ADR-0005-ACCEPTANCE-AND-PROVENANCE.md), [ADR-0006](ADR-0006-SOLO-GOVERNANCE-AND-AUTO-REVIEWER.md)

## Context

在完成 ADR-0006（Schema v20：`solo`/`team`/`org` 治理模式、本机 `--full-access` 松绑、策略化 `Auto-Reviewer` 静默返工与老板一键终审、三段式超时、真实上下文 token 遥测及 `/v1/executor/route`）后，`Agent-WorkBench` 已覆盖 Always-On Agent 架构五大原语（Event Inbox、Timers、Memory、Permissions、Outbox）的绝大部分核心能力。

但距离**“老板下达目标 → 系统自主多轮接力推进 → 跨设备容错执行 → 合规审单返工 → 最终呈报老板一键签收”**的完整自 Loop，还存在四个结构性断层：

1. **`wrap_up` 后缺少自动续棒机制**：当执行器因 `time_budget` 或 `context_near_limit (>=95%)` 优雅收尾并写入 `latest_checkpoint` 后，任务即停滞，仍需人工推动下一棒。
2. **长程任务缺少依赖自动解锁流转**：大需求拆成带先后依赖的多个子任务后，前置子任务通过 `Auto-Reviewer` 合规审查时，不会自动解锁并唤醒下游子任务。
3. **多设备路由尚未接入派单认领主链路**：Phase 3 已提供心跳 `repo_bindings` 与 `select_best_executor`，但 `wake_events` 仍静态绑定单一 `current_executor_id`，主力机休眠时自 Loop 会中断。
4. **缺少凭据外置注入代理（Credential-Injecting Proxy）**：在 `solo` 模式开启 `--full-access` 跑无人值守自 Loop 时，需避免把高敏感外部 API Key / PAT 暴露给本机 CLI 子进程环境，同时复用既有的 `credential_uses`（Schema v0008）审计表。

核心红线保持不变：**自 Loop 仅自动化中间推进与合规返工，最终对外/里程碑交付物绝不跳过老板知情签收**。

---

## Decision

### 1. 自动续棒引擎（`wrap_up → workbench.continue`）与双熔断刹车片

在 `src/workdesk/policy.py` 新增只读 `LoopPolicy`（随 `workspaces.loop_policy_json` 持久化，支持按 `governance_mode` 给默认值与单字段覆写）：

| 配置项 | `solo` 默认值 | `team` / `org` 默认值 | 含义 |
| :--- | :--- | :--- | :--- |
| `auto_continue_enabled` | `true` | `false`（可显式开启） | 是否允许 `wrap_up` 后自动发下一棒 |
| `max_auto_continues` | `5` | `3` | 单任务连续自动续棒硬上限 |
| `continue_cooldown_seconds` | `15` | `30` | 两棒之间的冷却间隔，防瞬时打爆锁与配额 |
| `max_stuck_repeats` | `2` | `2` | 连续零进展/同类报错次数熔断阈值 |
| `max_task_elapsed_seconds` | `5400`（90 分钟） | `3600`（60 分钟） | 单任务自动 Loop 累计耗时硬天花板 |
| `fallback_executor_on_stuck` | `true` | `false` | 首次卡死时是否允许切换备选执行器/模型试跑 1 棒 |

**精确续棒判定规则**（在 `task_service.py` 处理非终态 `report_progress(final=False)` 或 `patrol.py` 确认优雅 `wrap_up` 结束时触发）：

1. 仅当 `stop_reason in ("time_budget", "context_near_limit")` 且 `latest_checkpoint.next_action` 非空、且 `blockers` 为空时才进入续棒评估。
2. 计算本棒**进度指纹** `progress_fingerprint = sha256(git_head + changed_files_digest + error_signature)`：
   - 若与 `tasks.last_progress_fingerprint` 不同：清零 `tasks.stuck_repeat_count = 0`，更新指纹；
   - 若完全一致：递增 `tasks.stuck_repeat_count += 1`。
3. **双熔断检查**：
   - 若 `auto_continue_count >= max_auto_continues` 或累计运行耗时超 `max_task_elapsed_seconds` → **预算熔断**；
   - 若 `stuck_repeat_count >= max_stuck_repeats` → **零进展熔断**（若 `fallback_executor_on_stuck=true` 且尚未切换过备选执行器，允许切一次备选执行器并再给 1 棒机会，仍卡死则立刻熔断）。
   - 触发熔断时停止自动续棒，写入 `loop_halted` 事件并通过 `outbox_dispatcher` 向老板发送升级汇报（附累计棒数、最后进度摘要、卡点与建议操作）。
4. 未熔断时：递增 `tasks.auto_continue_count += 1`，写入一条 `origin='workbench.continue'`、`available_at = now + continue_cooldown_seconds` 的 `wake_events` 行（保持 ADR-0004 幂等去重与单工作区后台 lane 约束）。下一棒使用全新上下文窗口启动，读取 `latest_checkpoint` + `git log` 接力推进。

### 2. 依赖自动解锁（Dependency-Driven Self-Loop）

为避免大任务在单次 Run 内出现“过早宣布完成”或上下文溢出，强化 WorkBench 既有 `dependencies` 编排能力：

- 在 `tasks` 表新增 `step_kind TEXT NOT NULL DEFAULT 'deliverable'`（取值 `'deliverable'` | `'internal_step'`）：
  - `'deliverable'`（默认）：任何正式任务/父任务，合规总监 `passed` 后**必须呈报老板一键最终签收**才可进入 `DONE`（严格守住 ADR-0005 / ADR-0006 红线）。
  - `'internal_step'`（由老板或助理 Agent 拆解的内部中间子步骤，且必须归属于某个父任务/项目里程碑）：在 `solo` 模式下，当独立 `Auto-Reviewer`（`carbon-medium`）给出 `verdict == "passed"` 且无 `high` 级问题时，允许自动将子步骤标记为 `step_verified` 并触发**依赖解锁器**；
- **依赖解锁器（`task_service._unlock_dependent_tasks`）**：每当一个任务进入 `DONE` 或 `internal_step` 获得 `passed` 合规印章时，扫描所有依赖该任务的下游任务；若某下游任务的所有前置依赖均已满足且当前状态为 `BLOCKED` / `INBOX` / `WAITING`，自动将其流转为 `READY` 并写入 `workbench.assignment` 唤醒事件（同时对父任务汇总进度；全部子步骤完成后由父任务统一交单、审单并呈报老板做最终签收）。

### 3. 逻辑能力池与跨设备动态认领（Pool Routing）

将 Phase 3 的 `select_best_executor` 与心跳 `repo_bindings` 真正接入派单与续棒主链路：

- **逻辑执行池**：支持在任务 `current_executor_id` 或派单目标中指定逻辑池（如 `pool:dev`、`pool:review`），同时保留显式指定具体设备的既有行为。
- **动态路由认领**：
  - 当 `wake_events` 目标为逻辑池（或首选绑定设备离线超过心跳窗口）时，`executors.py` 调用 `select_best_executor` 按项目优先级筛选当前在线、`path_ok=true`、支持目标 runtime 且活跃 Run 未超并发上限的设备；
  - 若任务跨设备接棒（`new_executor_id != prev_executor_id`），在 `wake_events` 载荷中显式标记 `cross_device_handoff=true`，`wake_runner.py` 强制忽略本地旧 `claude-sessions.json` / 原生 `resume_id`，改用全新的上下文窗口读取 `latest_checkpoint` + 仓库 `git status/log` 无感续跑。
- **审单池跨设备解耦**：`Auto-Reviewer` 支持路由到 `pool:review`（`__reviewer__`），即使主力开发机交单后合盖休眠，在线的备用机或 NAS 节点仍能自动接单用 `gemini-4-carbon-medium` 完成只读审单。

### 4. NAS 侧轻量凭据注入代理（Credential-Injecting Proxy）

补齐 Always-On Permissions 原语的最后一块拼图，保持全栈 Python 标准库零外部依赖：

- 新增 `src/workdesk/cred_proxy.py` 与 CLI 命令 `workdesk cred-proxy --db <db> --config <0600-json> --bind 127.0.0.1:8795`：
  - **配置格式**（仅存于 NAS 侧 `0600` 权限文件，永不入库、永不下发给本机执行器）：定义命名路由 `routes.<name>`，包含 `upstream_base_url`、`allowed_methods`、`allowed_path_prefixes`、`inject_headers`（如 `Authorization: Bearer ...`）与 `rate_limit_per_min`；
  - **调用鉴权**：本机执行器只持有已注册的 `executor` Bearer Token，请求 `POST/GET /proxy/<route_name>/<upstream_path>`；
  - **严格边界与审计**：代理校验路由存在性、方法与路径前缀白名单、防 SSRF / 防跳转泄露鉴权头（禁用自动跨主机重定向）、执行响应体密钥脱敏，并将每次外呼元数据（`principal_id`, `route_name`, `method`, `path`, `status_code`, `task_id`）写入 WorkBench 既有的 `credential_uses` 表。

---

## Schema v21 迁移规范

同步双写至 `db/migrations/0021_self_loop_and_pool_routing.sql` 与 `src/workdesk/_resources/db/migrations/0021_self_loop_and_pool_routing.sql`：

- `workspaces` 新增：`loop_policy_json TEXT NOT NULL DEFAULT '{}'`
- `tasks` 新增：`step_kind`, `auto_continue_count`, `stuck_repeat_count`, `last_progress_fingerprint`, `loop_started_at`
- `wake_events` 新增：`available_at`, `target_pool`, `cross_device_handoff`
