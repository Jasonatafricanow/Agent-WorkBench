# Agent 执行端

每个原生 Pi 身份各自领取主人指派的任务。NAS 个人对话中的“代表主人管理工作台”和这里的执行人使用不同的身份。

1. 对现有数据库执行 `python -m workdesk --db DB migrate --backup BACKUP_FILE`。使用 `publish-profile` 以工作空间主人的身份建立 `{"work_class":"agent-reports","max_autonomy_level":"agent_supervised","allowed_actions":[]}`。
2. 为每个运行时生成独立的随机令牌，使用 `python -m workdesk --db DB register-executor --workspace WORKSPACE --principal PRINCIPAL --name NAME --token-file FILE` 登记。服务端只保存令牌摘要。重复使用原令牌可核对既有配置。停用该成员即可停用入口。
3. 把 `index.ts` 和 `client.mjs` 放入该身份 Pi agent 目录的 `extensions/workbench-executor/`。在同一 agent 目录下创建只有该运行用户可读的 `workbench-executor.json`，字段为 `baseUrl` 和 `token`。同机默认使用 `http://127.0.0.1:8790`。Pi 加载扩展后，当前身份可以使用 `workbench_my_inbox`、`workbench_accept` 和 `workbench_report`。
4. 主人在工作台的新建栏或任务详情选择执行 Agent。Agent 从自己的收件箱领取，再写进度或最终回报。主人可以改派、暂停、收回或结项。最终回报会结束这次派单，主人在任务时间线里验收。

其他运行时可以使用相同的三个 JSON POST 接口 `/v1/executor/inbox`、`/v1/executor/claim`、`/v1/executor/report`。身份取自独立的 Bearer 令牌。后两个接口接受 `assignment_id` 和稳定的 `idempotency_key`。回报另传 `text` 和可选的 `final`。网络重试复用原请求的幂等键。
