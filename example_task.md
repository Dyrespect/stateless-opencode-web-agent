# 任务

检索并核验 OpenCode 官方文档中 `websearch` 的可用条件，以及它使用的搜索服务。

# 输出契约

只输出一个 JSON object，字段必须为：

```json
{
  "websearch_available_when": "string",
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

必须实际使用网页工具；`quote` 必须是网页中能支持该结论的短引句。
