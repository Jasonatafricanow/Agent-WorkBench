# 开发 Agent 进度同步

## 手动接入另一台设备

1. 以主人身份打开工作台「设备与 Agent」，下载设备接入工具，在目标设备上解压。需要 Python 3.11+。Windows 使用 `pywin32`，需要原生 MCP 工具时安装 `mcp`。
2. 在目标设备执行 `python device.py prepare --name 办公笔记本 --agents codex agy --out request.json`。将生成的 JSON 粘贴到工作台，选择客户端，点击「注册所选客户端」。可以为另一台设备选择相同的客户端。每台安装有独立的 UUID，每个客户端单独生成凭据。
3. 从该设备对应的行下载配置，将文件交给生成申请的设备。执行激活命令，为这台机器选择项目目录和连接方式。

```sh
python device.py activate --manifest workbench-device.json --root /path/to/projects --ssh-target my-workbench-nas
python install_clients.py --codex /path/to/codex --agy /path/to/agy
python bridge.py
python check_clients.py
```

Windows 可使用 `--root C:\projects` 和对应的可执行文件路径。每台机器使用自己的 SSH 配置与密钥，`--identity` 可选。NAS 用户需能通过 SSH 运行 Python 并访问本机工作台的 8790 端口。上述接单和回报使用各自的执行人凭据。也可用 `--url https://你的工作台执行端入口` 代替 SSH，手动部署的 TLS 反向代理需将 `/v1/executor/` 前缀（含接单、回报、交付、文件传输与查询）转发到工作台回环端口并保留 Bearer 认证。8791 是看板入口。

4. Windows 上执行 `.\install_schedule.ps1 -Python (Get-Command python).Source` 开启定时同步。在 macOS 或 Linux 上可用本机已有的定时器每三分钟运行一次 `python bridge.py`。例如使用用户 crontab 时写入 `*/3 * * * * /绝对路径/python /解压目录/bridge.py`。需要从这台设备访问 NAS 时，使用定时器也能访问的本机密钥和项目路径。

已注册设备再运行 `prepare` 可添加客户端。工作台显示“客户端 · 设备名 [设备短 ID]”，派单时直接选择对应执行人。相同的原生会话 ID 和检查点在不同机器上各自署名。网络恢复后，待发进度仍归原设备和原任务。设备管理页可分别停用一个客户端或整台设备，停用的记录保留用于查阅历史。

申请和下载的配置只包含标识、凭据指纹以及任务引用。Windows 使用 DPAPI 保存凭据，macOS/Linux 使用当前用户独占的 0600 文件。新设备应自行执行 `prepare`。主机名或 IP 变化不会改变已经生成的设备 ID。

原有的单机安装可以照常运行。需要加上设备名时，在原设备生成申请，在工作台勾选「迁移已有单机配置」，导入下载的配置并重新运行客户端安装命令。已有卡片、接单和回报沿用。自定义客户端可用自己的简短英文标识注册，并把 `python agent_mcp.py <客户端标识>` 配为 stdio MCP。内置文件进度采集覆盖 Codex、Claude Code 和 agy，自定义客户端通过 `report_progress` 主动回报。

**手动配置接口。** 设备申请采用 `workbench-device-v1`，包含 `device_id`（UUID）、`label` 和 `clients`（客户端标识到凭据 SHA-256 指纹的映射）。主人在 `/devices` 审阅申请并提交现有的主人表单。通过 `GET /devices/config?device=<UUID>` 可重新下载已批准的配置，响应列出每个已启用客户端的执行人 ID、卡片 ID 和派单 ID。运行时通过 `POST /v1/executor/…` 系列接口接单、回报与交互，工作台从该客户端的 Bearer 凭据确定署名。

在工作台的「项目 → 开发进度」打开 Codex、Claude Code 或 Antigravity (agy) 的卡片。每条自动进展带项目名、会话短 ID、相对文件名或检查结果，以及客户端记录的 UTC 时间。首次安装从最近 72 小时取每个客户端一条开发事件，之后增量同步。Windows 当前用户登录期间每三分钟运行一次，断线后从本机队列补交。

Codex 从活动 rollout 的已完成文件操作和命令退出码提取进度。Claude Code 将 Edit、Write 和检查命令与同一工具调用的结果配对。agy 的桌面端与 CLI 提供编辑请求记录，这些记录在卡片上显示为「发起文件编辑」。自动采集按配置的项目目录过滤，仅提取源文件名与可识别的检查项。

## 接正式任务

在工作台上选择一位开发 Agent 作为执行人。在该客户端提出「接工作台这张任务，把本次会话的进展记到任务上」。`v0.3.0` 起客户端按角色暴露对应原生 MCP 工具（无头运行与只读 `reviewer` 会自动裁剪写工具）：

| 工具 | 用途 |
| --- | --- |
| `my_assignments` / `accept_assignment` | 查看本人任务/派单并接单（绑定原生会话 UUID 后自动回报写入正式任务，同时预热 `memory_hints`）。 |
| `find_active_tasks` / `promote_session_task` / `resume_my_task` | 查找已有活跃任务、将交互会话升格或挂接（`attach_task_id`）到正式单、或接续已有任务。 |
| `merge_my_tasks` / `record_interactive_completion` | 合流本人未验收的重复草稿单（同槽位交付物版本号递增）；仅交互态支持现场确认直记时间线结单（老板可一键撤销）。 |
| `save_checkpoint` / `report_progress` / `handoff_task` / `delegate_task` | 保存检查点、回报进展、跨设备交接或派发子任务（支持 `agent_notes` 自动写入 MR-Mem `work:*`）。 |
| `submit_deliverable` / `ask_human` / `request_approval` | 提交交付物（含四句老板简报）、发起人工答复或高危工具审批。 |
| `send_file_to_owner` / `send_file_to_agent` / `list_inbox_files` / `download_inbox_file` | 最高 50 MB 磁盘流式投递至主人 Telegram，或跨设备 SHA-256 校验互传文件（不碰系统剪贴板）。 |
| `work_memory_search` / `work_memory_write` / `task_query` | 检索/写入工作区语义记忆（`work:*`）及只读审计查询（需 `audit_read` 授权）。 |
| `pipeline_trace` / `pipeline_explain` / `pipeline_export_timeline` | 因果管线追踪、策略解释与双流演进时间线导出（融合递归 `merged_from*` SQL 骨架与 MR-Mem `work:*` 认知弧及原文证据；普通开发 Agent 严格隔离在 `engineering` 域）。 |
| `submit_review` / `submit_triage` / `full_triage_packet` / `submit_full_triage` | 只读审核员提交审单/批量体检；全域 AI 体检需 `personal_triage_read` 授权。 |

没有绑定正式任务的会话写入该客户端的开发进度卡。工作台改派或收回任务后，旧派单的待发进度保留在本机，可按卡片历史核对。完成正式任务的交付回报须由客户端显式提交。

## 原单机部署

本节中的 `setup_workbench.py` 位于源代码仓库。新增设备使用上述手动注册流程。

当前用户需要可用的 Python 3.11+、pywin32、MCP Python SDK 和三个客户端。NAS 使用已有的 WorkBench 执行人接口。Windows 路径通过各客户端自己的 MCP 注册命令写入配置。

```powershell
python setup_workbench.py --ssh-target <user@nas> --identity <ssh-key-path> --workspace <workspace> --root <projects-directory>
python install_clients.py --codex <codex.exe> --claude <claude.exe> --agy <agy.exe>
.\install_schedule.ps1 -Python (Get-Command python).Source
python check_clients.py
Get-ScheduledTaskInfo -TaskName AgentWorkBench-CodingProgress
```

配置和本机队列默认位于 `%LOCALAPPDATA%\AgentWorkBench\coding-progress`，macOS/Linux 默认使用 `~/.local/share/AgentWorkBench/coding-progress`。修改 `settings.json` 中的 `roots` 可以调整自动同步的项目范围。运行 `python bridge.py` 会立即同步并显示已发、待发和需复核数量。可用 `Disable-ScheduledTask -TaskName AgentWorkBench-CodingProgress` 暂停 Windows 自动同步。
