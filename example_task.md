# 任务

检索并核验指定 AI 服务官方文档中某个网页搜索能力的可用条件，以及它使用的搜索服务。

如果当前运行未开启联网，请依据已有上下文返回保守结论，并在 `confidence` 中体现证据不足。

# 输出契约

只输出一个 JSON object，字段必须为：

```json
{
  "available_when": "string",
  "search_provider": "string",
  "evidence": [
    {
      "claim": "string",
      "url": "string",
      "quote": "string"
    }
  ],
  "confidence": "high | medium | low"
}
```

联网开启时，如任务需要外部核验，必须实际使用网页工具；`quote` 必须是网页中能支持结论的短引句。
