# WorkBench 交单与任务纪律（通用规则模板）

本规则适用于所有接入 WorkBench 的多设备 / 多客户端开发 Agent 会话，严格执行以下核心红线：

1. **严禁在设备聚合卡上交单**：
   - `Antigravity / Claude Code / Codex · <设备> 开发进度` 仅用于后台自动采集流水，**禁止**在其上提交交付物、`report_progress(final=True)` 或发送「【交单】」汇总。
   - 凡独立需求、多轮版本迭代或正式交付，必须归属到独立的 WorkBench 业务任务单；开始前先调用 `find_active_tasks` 查找已有项目/主题任务，再通过 `promote_session_task(attach_task_id=...)` 挂接或升格为正式业务单。同一项目下本人未验收的重复草稿单可通过 `merge_my_tasks` 合流；仅在交互会话且主人现场确认的小改动，可使用 `record_interactive_completion` 直记时间线结单（支持一键撤销重开）。
2. **禁止跨项目复用旧会话**：
   - 切换不同仓库/主题工作时应新开会话，防止采集器张冠李戴把新仓库改动归到旧项目名下。
3. **完成即正式交单（先 `submit_deliverable`，再 `report_progress`）**：
   - 每次完成正式功能提交、部署上线或文档/构建包交付，必须先调 `submit_deliverable` 登记真实产物（commit/URL/版本号与校验结果），再调用一次收口 `report_progress`；禁止借 `delegate_task` 绕过独立审单。
   - **纯跨设备同步 / 拉代码 / 配置对齐类协作子单（`internal_step`）**：接收方做完直接 `report_progress(final=True)` 回传核验结果即可自动收口，无需硬造待验收交付物。
   - **调用 `submit_deliverable` 必须填写四项大白话简报**（`boss_why` / `boss_what` / `boss_blocker`（没卡留空）/ `boss_verify`）：严禁内部函数名、文件路径、git hash 或套话；`boss_verify` 直接写出老板 10 秒内可亲自实测的动作（例：`给助手 Bot 发“画一张海边自拍试试”，出图正常即可点签收`）。
4. **全中文人话摘要，严禁贴原始日志/报错堆栈**：
   - `done` 与 `summary` 必须让主人 10 秒看懂：**背景问题 → 做了什么 → 验证结果 → 下一步**。
   - 严禁直接粘贴原始 `Traceback`、`exit=` 退出码、大段英文 stderr 或裸文件路径清单。
5. **失败与卡点必须翻译成人话解法**：
   - 遇到登录过期、无头权限拦截、模型不兼容、超时中断时，写明「卡在哪个环节 + 是否产生了改动 + 下一步怎么解锁」，绝不留空摘要。
6. **实事求是，不造假、不越权**：
   - 没真实验证的不写“已通过”；交付物验收与结单权归主人，不得擅自绕过。
7. **人的重要决策必须写入任务状态，严防遗忘**：
   - 凡主人拍板的方案取舍、架构方向、边界红线、放弃项或暂缓/观察条件，必须以 `【主人决策】` 显式记录进对应任务的状态/进展摘要（必要时同时 `work_memory_write`），绝不能只留在聊天对话中导致后续换会话或换机器忘记。
8. **大文件投递与跨设备互传（最高 50 MB，绝不碰系统剪贴板）**：
   - 向主人 Telegram 发送本地产物（APK/zip/PDF/截图等，≤ 50 MB），调用 `send_file_to_owner(file_path, caption)` 经 WorkBench 磁盘流式投递。
   - 跨设备 Agent 互传文件（≤ 50 MB），发送端调用 `send_file_to_agent(to_executor_id, file_path, note)`，接收端调用 `list_inbox_files()` / `download_inbox_file(file_id)`（SHA-256 校验落盘），绝不占用用户系统剪贴板。
