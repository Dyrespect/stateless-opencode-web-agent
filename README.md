# Stateless Web Agent

一个轻量、无状态的 Python 任务执行器：接收一条任务提示词，按需调用网页工具，把最终业务 JSON 写入指定文件。它适合逐条官网核验、字段抽取和其他可并行的独立任务。

## 给调用 Agent 的协议

Coding Agent、编排 Agent 或其他上层 Agent 在调用前，先向用户确认：

1. 任务目标、判断边界和最终输出字段。
2. API Token、OpenAI-compatible Chat Completions Endpoint 和 Model 名称。
3. 本次任务是否允许联网检索/抓取。默认建议开启，但必须询问；用户拒绝时传 `--offline`。
4. 试跑条数、工具往返上限、超时和结果文件位置。

Token 只放运行时环境变量，不写入提示词、代码、README、输出 JSON 或 Git。Endpoint 和 Model 通过参数或 `AI_API_ENDPOINT`、`AI_MODEL` 提供。执行器不会猜测这些配置。

## 工作流

```text
上层 Agent 询问用户并形成任务提示词
        -> run_agent.py 读取 Token/Endpoint/Model
        -> 询问联网权限（默认是）
        -> 模型按需调用 Exa 搜索/抓取
        -> 只返回任务要求的最终 JSON
```

联网开启时，执行器向模型注册 `web_search_exa` 和 `web_fetch_exa`；关闭时不注册网页工具。Exa Token 可通过 `EXA_API_KEY` 提供，不提供时使用服务端允许的默认访问方式。

## 文件

| 文件 | 用途 |
|---|---|
| `run_agent.py` | 单条无状态执行器，仅依赖 Python 标准库 |
| `example_task.md` | 通用任务和 JSON 输出契约示例 |
| `.gitignore` | 忽略输出、凭据和 Python 缓存 |

## 快速运行

```bash
export MY_AI_TOKEN='your-api-token'
python3 run_agent.py \
  --prompt-file example_task.md \
  --output outputs/result.json \
  --api-key-env MY_AI_TOKEN \
  --endpoint 'https://provider.example/v1/chat/completions' \
  --model 'provider-model'
```

启动时输入 `y` 或直接回车允许联网，输入 `n` 关闭联网。自动化环境可以显式传 `--network` 或 `--offline`，跳过询问。

```bash
python3 run_agent.py \
  --prompt-file my_task.md \
  --output outputs/record_0001.json \
  --api-key-env MY_AI_TOKEN \
  --endpoint "$AI_API_ENDPOINT" \
  --model "$AI_MODEL" \
  --network \
  --max-tool-rounds 4
```

输出文件已存在时执行器拒绝覆盖。模型必须只返回一个 JSON object；任务专属的 Schema、证据要求和字段定义应写进任务提示词。

## 边界

- 每次调用只使用当前任务提示词，不保留上一条任务的消息和结论。
- Python 只负责 API 请求、工具转发、轮次限制和最终 JSON 落盘，不替模型做语义判断。
- 网页证据仍需由上层 Agent 做 Schema、业务边界和抽样质量检查。
- 大批量任务应使用上层队列为每条记录分配稳定 ID、状态和结果，不要让多个进程直接争抢同一个输出文件。

