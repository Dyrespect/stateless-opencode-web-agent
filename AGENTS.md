# Agent 调用说明

调用 `run_agent.py` 前，先向用户确认任务目标、输出 Schema、API Token、Endpoint、Model、联网权限和运行规模。Token 只放调用进程环境变量；不要写入仓库文件。

联网默认开启，但必须询问用户。交互调用未指定开关时，直接回车代表开启；明确传 `--network` 或 `--offline` 可跳过询问。每条任务必须独立提供完整提示词，最终结果只能按任务 Schema 返回一个 JSON object。

