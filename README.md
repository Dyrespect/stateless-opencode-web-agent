# Stateless OpenCode Web Agent

一个面向批量、独立、结构化任务的轻量 Python Agent：直接调用 OpenAI-compatible 模型 API，按需使用本地网页直抓和 Exa Hosted MCP，最终只保留 JSON 结果。默认配置使用 OpenCode Go，但 endpoint、model 和 API key 都可以替换。

它不启动 OpenCode CLI，不创建 OpenCode session，不把 ReAct 中间过程写入 `opencode.db`。适合文献初筛、官网字段核验、结构化资料补全等“同一种判断重复执行很多次”的任务。

第一次使用请直接按 [从 clone 到第一次批跑](docs/QUICKSTART.md) 操作。换任务通常只改 Prompt、输出 Schema、字段映射和数据源，不改 Python。

## 为什么做这个工具

交互式 CLI 很适合人机协作，但批量处理 1,000 条互不相关的记录时，长期会话和完整轨迹不是必需品：

- 每条任务应该彼此隔离，避免上一条记录污染下一条判断。
- 固定的任务规则和上下文包应该复用，而不是人工重复拼 Prompt。
- 已知 URL 应优先直接抓取，不必每次消耗搜索服务。
- 每条结果应该立即写回，进程中断后可以从未完成记录继续。
- 并发执行不应要求手工拆成多张表或打开很多终端。

本项目把这些需求收敛为两个入口：

- `run_agent.py`：运行一条独立任务，输出一个 JSON。
- `run_queue.py`：从 SQLite 或 Excel 逐条领取记录、运行独立 Agent、立即写回。

## 工作原理

```text
固定 System Prompt / 多文件上下文包
                    + 当前行生成的 User Prompt
                                  |
                                  v
                      OpenAI-compatible 模型 API
                                  |
                         function calling / ReAct
                         /                        \
                        v                          v
        direct_fetch_url 本地直抓          Exa Hosted MCP
          已知 URL 时优先使用          搜索或直抓不足时才连接
                                                |
                                                v
                                  最终只接受一个 JSON object
                                                |
                                                v
                              文件输出或写回当前 SQLite/Excel 行
```

Python 只负责确定性工作：读取配置、领取记录、渲染 Prompt、执行模型要求的工具、校验最终 JSON、写回指定字段。语义判断仍由模型完成。

## 核心设计

### 每条 ReAct 完全独立

每处理一行，都会重新建立：

```python
messages = [
    {"role": "system", "content": fixed_context},
    {"role": "user", "content": current_record},
]
```

上一条任务的推理、网页内容、工具结果和输出不会进入下一条任务。一个 Worker 连续处理 200 条，也等于执行 200 次互相独立的 ReAct。

### 固定前缀仍可命中服务端缓存

“任务独立”和“缓存复用”并不冲突。只要 System Prompt、上下文文件顺序和工具定义保持一致，OpenCode Go 可以对相同前缀使用服务端 Prompt cache；每条变化的 User Prompt 仍独立计算。

2026-08-13 使用 `deepseek-v4-flash` 的一次实测示例：固定前缀约 45k tokens，第一次请求缓存命中 0，第二次请求命中 45,056 tokens，仅 91 prompt tokens 未命中，约 99.8%。这是一次环境实测，不是对服务端永久缓存策略的承诺。

不要为了复用 20k 上下文而把 1,000 条记录塞进同一会话。那会让不同记录互相污染，并让会话越来越长。正确方式是：固定前缀不变，每条 User Prompt 独立。

### 网页工具按需使用

模型看到三个工具：

- `direct_fetch_url`：用 Python 直接抓公开 HTTP(S) URL，不连接 Exa；支持 HTML、text、XML、JSON。
- `web_search_exa`：没有已知 URL或确实需要发现其他来源时搜索。
- `web_fetch_exa`：直抓失败、内容不足，或需要提取 Exa 搜索结果时使用。

Exa 客户端是懒加载的。纯直抓任务不会初始化 Exa。代码没有共享 Exa 锁或固定并发上限；若 Exa 返回 HTTP `429`，当前尝试会进入有限次重试，全部失败后该记录才写为 `error`。

### SQLite 并发使用 WAL

`--workers N` 会由一个主进程启动 N 个独立 Python Worker。每个 Worker 有自己的模型上下文和 SQLite 连接，共用一张表。

这里使用进程而不是线程：实现和手工启动 N 个 Python 等价，但只需要一条命令；每个 Worker 的 HTTP 请求、ReAct 内存和 SQLite 连接相互隔离，单个 Worker 退出不会共享一个损坏的连接状态。无需按 Worker 拆表，SQLite 的原子领取负责避免重复处理。

SQLite 连接会启用：

```sql
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA busy_timeout = 30000;
```

领取记录的事务非常短：

```text
BEGIN IMMEDIATE
→ 找一条 pending
→ 标记 running 并写入 run_id
→ COMMIT
→ 在数据库事务之外执行模型和网页调用
→ 用单行短事务写回 done/error
```

因此几十秒的模型调用不会占着 SQLite 写锁。WAL 允许读写并行，但 SQLite 本质上仍只有一个 Writer；这个方案适合“短暂领取 + 单行写回”的队列，不适合每个 Worker 持续进行大型写事务。

## 文件结构

| 文件 | 用途 |
|---|---|
| `run_agent.py` | 单条无状态 ReAct 运行器，仅依赖 Python 标准库 |
| `run_queue.py` | SQLite / Excel 队列、断点续跑及多 Worker 入口 |
| `examples/` | 通用 Prompt、输出 Schema、SQL 和队列配置示例 |
| `tests/test_queue.py` | 不消耗模型或 Exa 额度的本地测试 |
| `requirements-excel.txt` | Excel 模式的可选依赖 |

## 前提

1. Python 3.10+。
2. 有可用的 OpenAI-compatible 模型 API 凭据。
3. 网络能访问所配置的模型 endpoint；需要 Exa 时还要能访问 `https://mcp.exa.ai`。

SQLite 和单条模式只使用 Python 标准库。Excel 模式额外安装：

```bash
python3 -m pip install -r requirements-excel.txt
```

## 凭据

通用方式使用：

```bash
export MODEL_API_KEY='your-model-api-key'
```

默认 OpenCode Go 配置也兼容：

```bash
export OPENCODE_GO_API_KEY='your-opencode-go-key'
```

两者都没有设置时，脚本会只读现有 OpenCode 登录文件：

```text
~/.local/share/opencode/auth.json
```

这只是读取凭据，不启动 OpenCode CLI，也不写 OpenCode 数据库。不要把 key 写进 Prompt、配置、README、Git 或结果 JSON。

Exa Hosted MCP 默认可不提供 key。若有自己的 Exa key，可设置：

```bash
export EXA_API_KEY='your-exa-key'
```

## 快速开始：单条模式

一次运行一个任务并输出一个 JSON：

```bash
python3 run_agent.py \
  --system-prompt-file examples/system_prompt.md \
  --user-prompt-file example_task.md \
  --output outputs/result.json
```

文件已存在时脚本拒绝覆盖。

### 接入多文件上下文包

如果任务已经有 20k 左右的上下文包，不需要手工合并。按稳定顺序重复传参：

```bash
python3 run_agent.py \
  --system-prompt-file task/system_prompt.md \
  --system-prompt-file task/context/01_domain_background.md \
  --system-prompt-file task/context/02_decision_rules.md \
  --system-prompt-file task/context/03_output_contract.md \
  --user-prompt-file task/one_record.md \
  --output outputs/record_0001.json
```

脚本按命令行顺序拼成一个固定 System Prompt。为了提高缓存命中率：

- 文件内容和排列顺序在同一批任务中保持不变。
- 固定规则放 System/context 文件，当前记录放 User Prompt。
- 不要把时间戳、随机 ID 或当前行内容写入固定上下文包。
- 更新上下文包会产生新的固定前缀，后续请求会重新建立缓存。

## 快速开始：SQLite 队列

每一种业务任务都应该拥有自己的配置、Prompt 和 SQL 选择条件。推荐目录：

```text
my_task/
├── queue.json
├── system_prompt.md
├── user_template.md
└── context/
    ├── 01_domain_background.md
    ├── 02_decision_rules.md
    └── 03_output_contract.md
```

复制示例：

```bash
cp examples/sqlite_queue.example.json my_task/queue.json
cp examples/system_prompt.md my_task/system_prompt.md
cp examples/user_template.md my_task/user_template.md
cp examples/output_schema.json my_task/output_schema.json
mkdir -p my_task/context
cp examples/context/*.md my_task/context/
```

先用 [SQLite schema 示例](examples/sqlite_schema.example.sql) 理解需要哪些列。该 SQL 只是示范，不是所有任务共用的数据表；真实任务必须根据自己的输入字段、筛选字段和结果字段设计表结构。

先校验配置和待处理数量，不调用模型：

```bash
python3 run_queue.py --config my_task/queue.json --dry-run
```

再跑一条验收 Prompt 和 JSON 映射：

```bash
python3 run_queue.py --config my_task/queue.json --max-records 1 --stop-on-error
```

最后并行处理：

```bash
python3 run_queue.py --config my_task/queue.json --workers 10
```

不需要拆成 10 张表，也不需要打开 10 个终端。

## 换一个任务时要改什么

底层 Python 通常不需要改。每个新任务单独设计四部分。

### 1. 固定 System Prompt / 上下文包

它决定“Agent 要完成什么”：

- 角色与目标
- 术语定义和领域背景
- 纳入/排除或抽取规则
- 允许使用的证据来源
- 必须返回的 JSON 契约

队列配置既兼容单文件：

```json
"prompts": {
  "system_file": "system_prompt.md",
  "user_template_file": "user_template.md"
}
```

也支持多文件上下文包：

```json
"prompts": {
  "system_files": [
    "system_prompt.md",
    "context/01_domain_background.md",
    "context/02_decision_rules.md",
    "context/03_output_contract.md"
  ],
  "user_template_file": "user_template.md"
}
```

数组顺序就是发送顺序，应在整个批次中保持稳定。

### 2. 当前行 User Prompt 模板

它只描述“这一次处理哪条记录”。字段由 SQLite 当前行注入：

```md
记录 ID：{{record_id}}
已知 URL：{{known_url}}
标题：{{title}}
原始内容：{{source_text}}
完整当前行：{{row_json}}
```

支持：

- `{{字段名}}`：普通文本注入，空值变为空字符串。
- `{{json:字段名}}`：数组或 object 按 JSON 注入。
- `{{row_json}}`：注入本次允许读取的完整行 JSON。

模板中的字段必须列在 `source.input_columns` 或 `key_columns` 中。模型只看到当前行，不会得到任意 SQL 权限。

### 3. 最终输出 Schema

Schema 是判断输出好坏的机器边界。示例使用不依赖第三方包的常用子集：

- `type`：`object`、`array`、`string`、`number`、`integer`、`boolean`、`null`
- `required`、`properties`、`additionalProperties`
- `enum`、`items`、`minItems`、`maxItems`、`minLength`、`maxLength`

在队列配置中引用：

```json
"result": {
  "schema_file": "output_schema.json",
  "json_column": "agent_result_json",
  "field_mapping": {"decision": "agent_decision"}
}
```

Schema 只校验任务业务字段；运行器追加的 `_agent_meta` 不要求写进业务 Schema。若不配置 `schema_file`，仍会要求模型最终输出为 JSON object，但不会继续校验业务字段。

### 4. 该任务自己的 SQLite 配置

它决定“从哪里读、筛选哪些行、写回哪里”：

```json
"source": {
  "type": "sqlite",
  "path": "/absolute/path/to/task.sqlite",
  "table": "records",
  "key_columns": ["record_id"],
  "input_columns": ["record_id", "known_url", "title", "source_text"],
  "where_sql": "task_bucket = ?",
  "where_params": ["official_web_review"],
  "order_by": [{"column": "record_id", "direction": "ASC"}]
}
```

- `key_columns` 必须唯一定位一行，也支持联合键。
- `where_sql` / `where_params` 是当前任务的受限选择条件；不能含分号。
- `input_columns` 决定哪些字段能注入模型。
- `queue` 定义 `pending → running → done/error` 的控制列。
- `result.json_column` 保存完整最终 JSON。
- `result.field_mapping` 把 JSON 路径映射到具体业务列。

例如：

```json
"result": {
  "json_column": "agent_result_json",
  "field_mapping": {
    "decision": "agent_decision",
    "confidence": "agent_confidence",
    "evidence": "agent_evidence_json",
    "_agent_meta.retrieval_route": "agent_retrieval_route"
  }
}
```

数组和 object 自动序列化成 JSON 文本。映射字段不存在时，该记录进入 `error`，不会默默写空值。结果列默认必须提前存在；只有明确设置 `create_missing_columns: true` 时才自动增加缺失列。

## 队列状态与恢复

```text
pending → running → done
                  ↘ error
```

- 每条完成后立即写回，不等整个批次结束。
- `done` 不会再次处理。
- 普通失败写入 `error` 和错误信息。
- 每条默认最多尝试 2 次；非法 JSON、Schema 不合格、缺少映射字段或调用异常都会直接重试，最后一次仍失败才写入 `error`。
- 进程被强制终止时，正在处理的行可能停在 `running`。

可按任务调整或关闭自动重试：

```json
"execution": {
  "max_records": 0,
  "max_attempts_per_record": 2
}
```

`max_attempts_per_record: 1` 表示不自动重试。

确认没有旧 Worker 仍在运行后，可用单 Worker 恢复 `running`：

```bash
python3 run_queue.py --config my_task/queue.json --retry-running --workers 1
```

`--retry-running` 不允许与多 Worker 同时使用，因为多个进程重新领取尚在执行的 `running` 行会造成重复任务。

### 全局 `--max-records`

```bash
python3 run_queue.py --config my_task/queue.json --workers 4 --max-records 10
```

这里的 10 是所有 Worker 合计最多处理 10 条，不是每个 Worker 各处理 10 条。主进程会分配为 `[3, 3, 2, 2]`。

## Excel 模式

Excel 适合小规模顺序任务：

```bash
python3 run_queue.py --config examples/excel_queue.example.json --workers 1
```

支持 `.xlsx` / `.xlsm`，不支持旧 `.xls`。Excel 文件不能由多个进程同时写，因此 `--workers > 1` 会直接拒绝。需要并发时应先转入 SQLite。

## 最终 JSON 的运行元数据

工具会在模型返回的 JSON 中增加 `_agent_meta`：

```json
{
  "retrieval_route": "no_web_tool | direct_only | exa_only | direct_then_exa",
  "model_turns": 2,
  "direct_fetch_calls": 1,
  "exa_search_calls": 0,
  "exa_fetch_calls": 0,
  "tool_errors": 0,
  "prompt_tokens": 21000,
  "completion_tokens": 120,
  "prompt_cache_hit_tokens": 20000,
  "prompt_cache_miss_tokens": 1000
}
```

这些字段用于审计网页路线和核对固定上下文缓存，不替代业务判断。数值会汇总该条 ReAct 的所有模型轮次；若上游未返回某类 usage 字段，对应值为 0。可以只保存在完整 JSON 中，也可以通过 `field_mapping` 写入独立列。

## 安全边界

- 模型没有任意 SQL 或 Excel 写入工具；数据库操作由配置约束的 Python 控制器完成。
- `direct_fetch_url` 拒绝 localhost、局域网、非公网 IP、内嵌密码的 URL，并重新校验重定向目标，以降低 SSRF 风险。
- 直抓最多读取 2 MB，最多向模型返回 50,000 字符；二进制和 PDF 不直接发送给模型。
- 单条模型最终输出当前限制为 8,000 tokens，必须是一个 JSON object。
- “无状态”指本地不持久化中间 ReAct；OpenCode 和 Exa 服务端仍可能按各自政策记录请求。
- 本项目依赖当前 OpenCode Go 的 OpenAI-compatible endpoint 和本地登录文件结构；它们若由服务方调整，可能需要同步更新 `DEFAULT_ENDPOINT` 或凭据读取逻辑。
- Exa、OpenCode 或目标网站都可能有远端限流；本工具不声称这些服务无限并发。
- 最终 JSON 的事实正确性仍取决于 Prompt、模型和证据，需要对新任务先跑小样本并抽查。

## 测试

测试不调用 OpenCode 或 Exa：

```bash
python3 -m py_compile run_agent.py run_queue.py tests/test_queue.py
python3 -m unittest discover -s tests -v
```

当前测试覆盖：SQLite 领取/完成/失败/恢复、WAL 多连接领取、全局 Worker 配额、Excel 单行写回、Prompt 字段注入、多文件上下文包、Schema 校验与重试、直抓/Exa 懒加载、Exa `429` 上抛及结果字段保护。

## License

[MIT](LICENSE)
