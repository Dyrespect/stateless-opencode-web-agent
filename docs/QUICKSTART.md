# 从 clone 到第一次批跑

这份指南把仓库配置成一个新的重复任务。示例任务是“逐条核验一项主张”，但方法同样适用于摘要初筛、字段抽取、材料分类、简历筛选等独立任务。

## 0. 先定义目标，不要先开并发

先写清一条记录的输入和最终输出。例如：

```text
输入：record_id、title、known_url、source_text
输出：decision、reason、evidence、confidence、needs_manual_check
```

准备 20–50 条覆盖正常、边界、缺失信息和冲突信息的人工金标准。先让小批结果稳定达到你的验收标准，再扩大并发。Schema 只能保证结构正确，不能替代金标准判断内容是否正确。

## 1. clone 并检查环境

```bash
git clone https://github.com/Dyrespect/stateless-opencode-web-agent.git
cd stateless-opencode-web-agent
python3 --version
python3 -m unittest discover -s tests -v
```

需要 Python 3.10+。SQLite 队列只依赖标准库；Excel 模式另装：

```bash
python3 -m pip install -r requirements-excel.txt
```

## 2. 建立本任务目录

每个任务复制一套配置和上下文，不修改仓库里的示例：

```bash
mkdir -p tasks/my_task/context
cp examples/sqlite_queue.example.json tasks/my_task/queue.json
cp examples/sqlite_schema.example.sql tasks/my_task/schema.sql
cp examples/system_prompt.md tasks/my_task/system_prompt.md
cp examples/user_template.md tasks/my_task/user_template.md
cp examples/output_schema.json tasks/my_task/output_schema.json
cp examples/context/*.md tasks/my_task/context/
```

最终结构应为：

```text
tasks/my_task/
├── queue.json
├── schema.sql
├── system_prompt.md
├── user_template.md
├── output_schema.json
└── context/
```

## 3. 配置模型

先向用户确认 API Token、Endpoint 和 Model。使用任意支持 Chat Completions 和 function calling 的 OpenAI-compatible 服务：

```bash
export MY_AI_TOKEN='your-api-token'
```

然后改 `tasks/my_task/queue.json`：

```json
"agent": {
  "api_key_env": "MY_AI_TOKEN",
  "endpoint": "https://provider.example/v1/chat/completions",
  "model": "provider-model-name",
  "reasoning_effort": null,
  "max_output_tokens": 8000,
  "max_tool_rounds": 8,
  "timeout_seconds": 90
}
```

若服务支持 `reasoning_effort`，可填 `low`、`high` 或 `max`；不支持就保持 `null`。

`agent.network` 可填 `true` 或 `false`。省略时启动队列会询问是否允许联网，默认开启；也可以用命令行的 `--network` 或 `--offline` 覆盖。

批量使用 Exa 搜索/抓取时建议设置自己的 key：

```bash
export EXA_API_KEY='your-exa-key'
```

任何 key 都只放环境变量，不写入 Prompt、JSON、数据库或 Git。

## 4. 设计业务输出 Schema

编辑 `tasks/my_task/output_schema.json`。先定义真正需要写回的数据，不要把解释过程全部塞进输出。

最小判断任务可以是：

```json
{
  "type": "object",
  "required": ["decision", "reason"],
  "properties": {
    "decision": {
      "type": "string",
      "enum": ["keep", "drop", "uncertain"]
    },
    "reason": {"type": "string", "minLength": 1}
  },
  "additionalProperties": false
}
```

Schema 与 `system_prompt.md` 中的最终 JSON 契约必须一致。运行器追加的 `_agent_meta` 不写进业务 Schema。

## 5. 写固定 Prompt 和当前行模板

`system_prompt.md` 和 `context/*.md` 放整批不变的内容：

- 任务目标、术语和边界
- 判断或抽取规则
- 证据来源与降级规则
- 最终 JSON 契约
- 少量经过人工确认的正例、反例和边界例

`user_template.md` 只放当前记录，并用数据库字段占位：

```md
记录 ID：{{record_id}}
标题：{{title}}
已知 URL：{{known_url}}
原始内容：{{source_text}}

请按固定规则处理当前记录，只返回约定 JSON。
```

`{{field}}` 注入普通文本，`{{json:field}}` 注入 JSON，`{{row_json}}` 注入本次允许读取的完整行。当前记录不要写进 System Prompt，否则会破坏固定前缀缓存。

## 6. 准备 SQLite 数据

先按真实输入/输出修改 `schema.sql`，再创建数据库：

```bash
sqlite3 tasks/my_task/task.sqlite < tasks/my_task/schema.sql
```

插入一条 smoke test 数据：

```bash
sqlite3 tasks/my_task/task.sqlite <<'SQL'
INSERT INTO records (
  record_id, known_url, title, claim, source_text, task_bucket, agent_status
) VALUES (
  'demo-001', 'https://example.com', 'Example record',
  'The page supports this claim', 'Existing material', 'official_web_review', 'pending'
);
SQL
```

已有数据库时不必重建，只要确认存在唯一键、输入字段、队列状态字段和结果字段即可。

## 7. 对齐 `queue.json`

至少逐项核对：

```json
"source": {
  "type": "sqlite",
  "path": "task.sqlite",
  "table": "records",
  "key_columns": ["record_id"],
  "input_columns": ["record_id", "known_url", "title", "claim", "source_text"],
  "where_sql": "task_bucket = ?",
  "where_params": ["official_web_review"]
}
```

- `path` 相对 `queue.json` 所在目录解析。
- `key_columns` 必须唯一定位一行。
- `input_columns` 必须包含模板引用的全部字段。
- `where_sql` 和 `where_params` 决定本任务能领取哪些行。
- `result.schema_file` 指向 `output_schema.json`。
- `result.field_mapping` 左边是 JSON 字段路径，右边是数据库目标列。
- `execution.max_attempts_per_record` 默认建议为 `2`；填 `1` 关闭自动重试。

字段映射必须与 Schema 和数据库同时一致。例如：

```json
"result": {
  "schema_file": "output_schema.json",
  "json_column": "agent_result_json",
  "field_mapping": {
    "decision": "agent_decision",
    "reason": "agent_reason"
  }
}
```

## 8. 先校验，再跑一条

只检查配置、字段和待处理数，不调用模型：

```bash
python3 run_queue.py --config tasks/my_task/queue.json --dry-run
```

再跑一条：

```bash
python3 run_queue.py \
  --config tasks/my_task/queue.json \
  --max-records 1 \
  --stop-on-error
```

检查结果：

```bash
sqlite3 -header -column tasks/my_task/task.sqlite \
  "SELECT record_id, agent_status, agent_decision, agent_reason, agent_error FROM records;"
```

## 9. 用金标准稳定 Prompt

在放量前循环：

```text
跑 20–50 条金标准
→ 比较关键字段和证据
→ 记录误判类型
→ 只修改规则、few-shot 或 Schema 中真正导致误差的部分
→ 重置这批测试记录为 pending
→ 再跑
```

不要只看“JSON 能入库”。至少检查误纳入、误排除、未知信息乱补、证据与结论不一致，以及边界样本是否稳定。达到任务自己的验收标准后，冻结该批 System/context 和 Schema，再批跑。

## 10. 并行批跑与恢复

SQLite 并行：

```bash
python3 run_queue.py --config tasks/my_task/queue.json --workers 10
```

先从较小并发开始，根据模型 API、Exa 和目标网站限流调整。每条记录完成后立即写回；`done` 不会重复处理。

若进程被中断，确认旧 Worker 已全部退出后恢复停在 `running` 的记录：

```bash
python3 run_queue.py \
  --config tasks/my_task/queue.json \
  --retry-running \
  --workers 1
```

## 配置速查

| 想改变什么 | 改哪里 |
|---|---|
| 判断目标和业务规则 | `system_prompt.md`、`context/*.md` |
| 当前条传给模型的字段 | `user_template.md`、`source.input_columns` |
| JSON 字段和值域 | `output_schema.json` |
| JSON 写到哪些列 | `result.field_mapping` |
| 从哪张表取哪些行 | `source` |
| 模型、接口和超时 | `agent` + 环境变量 |
| 单条失败重试次数 | `execution.max_attempts_per_record` |
| 并发数 | 命令行 `--workers` |

换任务时通常只改这些配置。只有要增加新的工具、数据源类型或调度机制时，才需要修改 Python。
