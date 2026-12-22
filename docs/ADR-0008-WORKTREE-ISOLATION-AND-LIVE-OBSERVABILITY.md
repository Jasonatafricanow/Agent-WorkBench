# ADR-0008: Git Worktree 物理隔离与多设备真实进程可观测性（Orca-Inspired Live Fleet）

Status: accepted (Phase A + Phase B + Phase C implemented), 2026-12-23  
Builds on: [ADR-0003](ADR-0003-PROGRESSIVE-DELEGATION.md), [ADR-0004](ADR-0004-DB-ENFORCED-CONCURRENCY-INVARIANTS.md), [ADR-0006](ADR-0006-SOLO-GOVERNANCE-AND-AUTO-REVIEWER.md), [ADR-0007](ADR-0007-SELF-LOOP-POOL-ROUTING-AND-CRED-PROXY.md), [SYSTEM_COMPONENT_BOUNDARIES](SYSTEM_COMPONENT_BOUNDARIES.md)

---

## 1. Context & Problem Statement

在完成 ADR-0007（Schema v21 至 v31：自 Loop 自动续棒、逻辑能力池 `pool:dev` / `pool:review`、跨设备动态路由与凭据代理）后，多设备并行驱动 `agy` / `claude` / `codex` 执行开发与审单任务时，暴露出两大结构性瓶颈：

### 1.1 进程运行态监控失真（Observability Truth Gaps）
1. **假忙碌 / 僵尸状态**：本地 `wake_runs`（`outbox.sqlite`）未记录 `worker_pid` / `child_pid`；每 3 分钟执行的 `bridge.py` 仅凭 `status='running'` 上报 `busy`，不校验 OS 进程与槽位锁，导致 worker 异常崩溃或设备断电后看板永久显示“忙碌”。
2. **多并发遥测单槽覆写**：`executor_heartbeats` 以 `(workspace_id, principal_id)` 为主键，仅存单一 `active_assignment_id` 与 `run_telemetry`。当 `wake_runner.py` 开启 `max_concurrent > 1` 时，并发 Run 的心跳互相覆盖，导致巡检与前端丢 Run。
3. **非 `agy` 执行器黑盒运行**：`_inspect_run_progress` 仅解析 `agy` 的 `transcript.jsonl`；`claude -p`（文本缓冲）与 `codex exec` 在执行期无法实时呈现 `step_count`、`focus`、`last_action` 与真实子进程状态。
4. **子进程探测缺失与在线窗口过粗**：`subproc_active` 仅靠日志状态字段推断而非 OS 进程树实测；`ONLINE_WINDOW_SECONDS = 600`（10 分钟）未拆分新鲜度等级，设备休眠后长时间仍显示绿色在线。
5. **多端可视化断层**：服务端虽已提供 `list_active_runs()` 与 `/v1/executor/control`（`wrap_up` / `kill`），但 `/devices` 尚未渲染实时活跃 Run 与控制按钮、`/api/mobile/hub` 缺少多设备机群与运行态载荷、`/status/v1` 未透出卡滞 Run 告警。

### 1.2 同仓库并发隔离缺失与边界偏差
1. **`0015` 索引漏网**：`dispatcher.py` 快路径已排除 `review:%`，但数据库唯一索引 `uq_wake_one_background_lease` 仅排除 `executor:%`，导致 `Auto-Reviewer` 租约仍与后台 lane 冲突。
2. **同仓库并行写冲突**：未引入 `git worktree` 物理隔离前，单机开启 `max_concurrent > 1` 会在同一工作树互相踩脏文件与索引。
3. **Host 并发安全细节**：`agy-wake-settings.json` 多并发写盘存在竞态；`wake_runner.py` 启动子进程尚未对敏感付费 API Key / WorkBench 管理 Token 做环境变量剥离；worktree 路径需落在授权 `roots` 内并通过 `merge_requested` / `prune_requested` 状态机守住 **WorkBench SQL 不碰本地 FS** 的核心边界。

---

## 2. Core Architectural Principles

1. **边界不可破（No Local FS I/O in SQL Layer）**：
   - `src/workdesk`（NAS 服务端）只管状态、契约、健康裁决与指令意图（`wrap_up`、`kill`、`merge_requested`、`prune_requested`），绝不触碰各开发机的本地文件系统或进程。
   - `host/coding-progress/`（`wake_runner.py`、`bridge.py`、Phase B 的 `worktree.py`）负责 OS 进程探活、子进程树采样、流式输出解析及物理 worktree 生命周期，并将可验证证据回写至 WorkBench SQL。
2. **三层实证监控（Three-Layer Process Truth）**：
   - **OS 实证层**：记录真实 `(worker_pid, child_pid)`，每次轮询与 `bridge.py` 启动时通过纯标准库 OS API 校验进程存活与子进程树（识别 `pytest` / `cargo` / `node` / `npm` / `git` / `docker` 等真实子命令）；发现已死进程立刻回收僵尸状态为 `dead_unexpected` 并上报。
   - **结构化流层**：统一解析 `agy`（`transcript.jsonl`）、`claude`（`.claude/projects/*/<sid>.jsonl` 与 `stream-json`）、`codex`（`.codex/sessions/.../rollout-*.jsonl` 与 JSONL 输出），提取 `step_count`、`focus`、`last_action`、`recent_steps`、`context_tokens/percent` 与最近 15 行脱敏 `live_tail`。
   - **Git 工作树实证层**：心跳周期性采集当前 `branch_name`、`head_sha`、`dirty_count` 与 `diff_summary`（如 `+142/-18 · 4 files`），用代码真实变动校验 Agent 自述进展。
3. **Orca-Inspired 五态可视化语义（去 Electron、四端统一）**：
   - 借鉴 `stablyai/orca` 的左侧 Worktree 实时状态机与伴侣端同步体验，但以 **WorkBench NAS SQL 为单一真相源**，避免远程客户端状态不同步，并以纯 Web + Mobile Hub JSON + Telegram + LiteMonitor 覆盖全端：

| `live_state` | 中文语义 | 判定依据（实证信号） | UI 呈现与动作 |
| :--- | :--- | :--- | :--- |
| `working` | 执行中 | 心跳新鲜 + OS PID 存活 + 有新 step/token/git 变化 | 脉动蓝/绿灯 + 实时 `focus`/`last_action` |
| `subproc` | 子命令运行中 | OS 进程树检测到活跃子进程（如 `pytest` / `build`） | 命令胶囊 `subproc: pytest`，放宽空闲判定防误杀 |
| `waiting_human` | 等待主人 | 关联任务存在未决 `approval_requests` 或 `human_action_requests` | 琥珀问号徽章 + 直达拍板/回复入口 |
| `wrap_up` | 优雅收尾中 | `phase='wrap_up'`（软超时或巡检触发的只读断点保存回合） | 琥珀收尾徽章 + 倒计时提示 |
| `stalled` | 异常卡滞 / 失联 | `pid_alive=0`、`health_signal in ('stalled','looping')`、或活跃期心跳超期延迟 | 红灯高亮 + 一键 `收尾 (wrap_up)` / `强杀 (kill)` |

4. **三级设备心跳新鲜度（Freshness Tiers）**：
   - 保持 `ONLINE_WINDOW_SECONDS = 600` 兼容既有离线路由逻辑，同时在展示与健康评估上拆分三档：
     - `fresh`：忙碌执行期 `<= 45s`（`wake_runner` 轮询心跳）或空闲期 `<= 210s`（3 分钟定时任务窗口）；
     - `delayed`：超出 `fresh` 但仍在 `600s` 窗口内（提示疑似卡顿/休眠/网络抖动）；
     - `offline`：超过 `600s` 或显式上报 `status='offline'`。
5. **绑定粒度（Phase B Worktree 契约）**：
   - 严格采用 **`1 Task = 1 Branch (wb/t-<task_id>) = 1 Worktree`**，复用自 Loop 续跑与 `claude --resume` 上下文连续性；
   - 跨设备接力与跨设备 `pool:review` 通过推送 `wb/t-<task_id>` + `remote_pushed_sha` 对齐；未推送分支优先亲和持有该 worktree 的 `host_id`；
   - 严禁拷贝 `.env` 进 worktree，依赖采用 `uv` / `pnpm` 共享缓存或项目级只读 link hook；
   - 租约过期变 `unknown` 时严禁自动删目录，标 `orphan_unknown` 推卡片由主人裁决。

---

## 3. Data Model Evolution

### 3.1 Schema v32（Phase A — 本次实施）
迁移文件：`src/workdesk/_resources/db/migrations/0032_executor_active_runs_and_review_lane.sql`

1. **修复 `uq_wake_one_background_lease`**：
   - 新增 `AND COALESCE(host_run_ref,'') NOT LIKE 'review:%'`，与 `dispatcher.py` 快路径完全一致，彻底消除 `Auto-Reviewer` 与后台 lane 冲突。
2. **新增 `executor_active_runs` 表**（主键 `(workspace_id, assignment_id)`）：
   - 承载并发 Run 粒度的实时遥测：`task_id`, `executor_id`, `host_id`, `worker_pid`, `child_pid`, `child_cmdline`, `phase`, `live_state`, `health_signal`, `signals_json`, `pid_alive`, `subproc_active`, `has_real_activity`, `elapsed_seconds`, `idle_seconds`, `step_count`, `repeat_count`, `context_tokens`, `context_window`, `context_percent`, `focus`, `last_action`, `recent_steps`, `live_tail`, `branch_name`, `head_sha`, `dirty_count`, `diff_summary`, `telemetry_json`, `started_at`, `last_heartbeat_at`, `last_activity_at`, `updated_at`。
   - Run 结单（`final=True` / `failed=True` / `submit_review` / `submit_triage`）或无对应 `leased` 租约时自动清理，保持表体极轻。

### 3.2 Schema v33（Phase B — 规划锁定）
迁移文件：`src/workdesk/_resources/db/migrations/0033_task_worktrees.sql`

- **新增 `task_worktrees` 表**（主键 `(workspace_id, task_id, host_id)`）：
  - `repo_key`, `branch_name`, `worktree_path`, `base_sha`, `head_sha`, `remote_pushed_sha`, `dirty_count`, `diff_stat_json`, `state`（`active | awaiting_review | merge_requested | merged | prune_requested | pruned | orphan_unknown`）, `updated_at`。
- 服务端只写意图状态（`merge_requested` / `prune_requested`），由目标 `host_id` 的本地 runner/bridge 幂等执行并回写终态。

---

## 4. Phased Implementation Plan

### Phase A: 真进程可观测性与多端实时可视（本次交付）
- **DB & 服务端**：
  - Schema v32 迁移（`0032_executor_active_runs_and_review_lane.sql`）；
  - `executors.py`：`record_heartbeat` 写入 `executor_active_runs`（支持并发不覆盖、接收 OS PID/子进程/Git/live_tail 实证与容量槽位）、`derive_live_state()` 五态推导、`heartbeats_map()` 三档新鲜度、`list_active_runs()` 并发全量返回、`fleet_snapshot()` 统一多设备机群投影；
  - `task_service.py`：结单/失败/审单完成时清理对应 `executor_active_runs` 行；
  - `http_api.py`：新增 `GET /api/owner/live-fleet`（支持主端口与只读 LAN 端口）、`owner_form` 新增 `run_control`（`wrap_up`/`kill`）、`/api/mobile/hub` 补齐 `fleet` + `active_runs`、`/api/mobile/action` 新增 `control_run`；
  - `status.py`（`/status/v1`）：透出 `active_runs`、`stalled_runs`、`online_hosts`、`total_hosts`、`busy_agents`，卡滞时拉高 `attention` 给 LiteMonitor 告警。
- **Host 执行层 (`host/coding-progress/`)**：
  - `wake_runner.py` & `bridge.py`：本地 `wake_runs` 增加 `worker_pid` / `child_pid`；新增纯 stdlib 跨平台 `_is_pid_alive` 与 `_probe_child_tree`；实现 `reconcile_zombie_runs` 在每次心跳和派单前自动清理崩溃僵尸；补齐 `claude` / `codex` 实时进度解析 + Git diff 摘要 + 15 行脱敏 `live_tail`；隔离并发 `agy` settings 文件；增加 `_build_child_env` 剥离敏感 API Key / WorkBench 管理 Token。
- **Web 指挥中心 (`device_ui.py` + `dashboard.py`)**：
  - 上线顶部多设备机群条（三档新鲜度、槽位占比、仓库标签）+ 仿 Orca 活跃 Run 五态卡片（PID 实证标、子进程胶囊、上下文水位条、Git 分支与 diff、可折叠 Live Tail、一键 `优雅收尾`/`强杀`）+ 5 秒轻量自动轮询（标签页隐藏或展开日志时暂停）。

### Phase B: `git worktree` 物理隔离与安全并发
- Schema v33 `task_worktrees` 表及 `/v1/executor/worktree_*` 接口；
- 新增 `host/coding-progress/worktree.py`（`ensure_worktree` / `snapshot_evidence` / `execute_worktree_ops`）与离线真实临时 git repo 单元测试；
- 接入 `wake_runner.py` 执行前后钩子（脏工作区禁报 done、自动推送供跨机 `pool:review`、安全放开 `max_concurrent > 1`）。

### Phase C: 多设备闭环治理与卡片联动
- `patrol.py` 标记超期 `merged/cancelled` 为 `prune_requested`，`unknown` 标 `orphan_unknown` 推裁决卡；
- Telegram 卡片与 Mobile Hub 增加 `Accept & Merge` / `Discard Worktree` / `Switch Host` 与 Diff 摘要抽屉。

---

## 5. Acceptance Gates (Phase A)

1. 数据库迁移从 v1 与 v31 均可幂等升级至 v32，`review:%` 租约不再阻塞后台 lane，并发 `executor:%` 与 `review:%` 可同时运行且互不覆盖 `executor_active_runs`。
2. 同一执行器同时跑 2 个并发 Run 时，`list_active_runs()` 与 `fleet_snapshot()` 均独立返回两条完整遥测记录。
3. 模拟 worker 进程意外退出（留下 `wake_runs.status='running'` + 死亡 PID）：`reconcile_zombie_runs()` 立即将其标为 `dead_unexpected`，`bridge.py` 不再上报假 `busy`。
4. `claude` 与 `codex` 在运行期间通过 transcript/rollout/JSONL 流能实时产出 `step_count`、`last_action`、`recent_steps` 与脱敏 `live_tail`；高敏环境变量在子进程中被剥离。
5. `/devices` 渲染实时多设备机群与五态活跃 Run 卡片并支持 `wrap_up`/`kill`；`/api/owner/live-fleet`、`/api/mobile/hub`、`/api/mobile/action(control_run)`、`/status/v1` 均有完整离线自动化测试覆盖；全量回归测试与打包卫生检查全绿。
