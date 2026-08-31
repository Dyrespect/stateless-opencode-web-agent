# Agent 调用说明

调用本项目之前，先向用户确认任务目标、输入字段、输出 Schema、API Token、OpenAI-compatible Endpoint、Model、联网权限和运行规模。Token 只能放运行时环境变量，不能写入仓库文件、Prompt、数据库、日志或结果 JSON。

联网默认开启，但必须向用户询问。交互调用未指定开关时，直接回车代表开启；明确传 `--network` 或 `--offline` 可跳过询问。批量队列中省略 `agent.network` 时由主进程询问一次，并将选择传给所有 Worker。

每条记录必须独立形成 `system + user` 消息。固定上下文、任务 Schema 和 few-shot 放 System Prompt；当前记录字段放 User Prompt。模型只负责业务判断，不能执行任意 SQL 或直接修改主库。

SQLite 批量处理使用稳定 `key_columns`、WAL 和 `BEGIN IMMEDIATE` 原子领取：同一事务内将一条 `pending` 记录改为 `running` 并写入 `run_id`，模型调用在事务外执行，完成/失败写回时再次校验 key、状态和 run_id。先 dry-run 和小批试跑，再扩大 Worker；结果经 Schema 和业务 QA 后才能回写主库或投影到 Excel。

