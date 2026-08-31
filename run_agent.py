#!/usr/bin/env python3
"""Run one stateless task with any OpenAI-compatible chat API.

The process is deliberately small:
  1. Read an API key from the environment variable selected by the caller.
  2. Ask whether this task may use network tools; interactive use defaults to yes.
  3. Fetch Exa MCP tool schemas only when network access is enabled.
  4. Persist only the final JSON object requested by the task prompt.

It only writes the final JSON requested by the task prompt.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


DEFAULT_MCP_BASE_URL = "https://mcp.exa.ai/mcp"
DEFAULT_PROTOCOL_VERSION = "2025-03-26"
DEFAULT_USER_AGENT = "stateless-api-agent/1.0"


class AgentError(RuntimeError):
    """Raised when the model or its web tools cannot complete a task."""


def load_api_key(env_name: str) -> str:
    """Read the caller-selected API key without logging it."""

    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", env_name):
        raise AgentError(f"API key 环境变量名不合法：{env_name!r}")
    key = os.environ.get(env_name, "").strip()
    if not key:
        raise AgentError(f"未找到 API key，请先设置环境变量 {env_name}。")
    return key


def confirm_network_access(default: bool = True) -> bool:
    """Ask once in an interactive terminal; unattended runs use the default."""

    if not sys.stdin.isatty():
        return default
    answer = input("本次任务是否允许联网检索和抓取？[Y/n] ").strip().lower()
    if not answer or answer in {"y", "yes", "是", "联网"}:
        return True
    if answer in {"n", "no", "否", "离线"}:
        return False
    raise AgentError("联网选项请输入 y/yes 或 n/no。")


def _parse_sse_jsonrpc(body: str) -> dict[str, Any]:
    """Read the first JSON-RPC result event returned by the hosted MCP API."""

    for line in body.splitlines():
        if not line.startswith("data: "):
            continue
        value = json.loads(line.removeprefix("data: "))
        if not isinstance(value, dict):
            continue
        if "error" in value:
            raise AgentError(f"Exa MCP 返回错误：{value['error']}")
        if isinstance(value.get("result"), dict):
            return value["result"]
    raise AgentError("Exa MCP 未返回有效的 JSON-RPC 结果。")


@dataclass
class ExaMcpClient:
    """Short-lived direct client for Exa's hosted MCP service."""

    enabled_tools: tuple[str, ...] = ("web_search_exa", "web_fetch_exa")
    timeout_seconds: int = 90
    base_url: str = DEFAULT_MCP_BASE_URL
    _session_id: str | None = None
    _request_id: int = 0

    @property
    def url(self) -> str:
        return f"{self.base_url}?{urlencode({'tools': ','.join(self.enabled_tools)})}"

    def _headers(self, *, include_session: bool = True) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": DEFAULT_PROTOCOL_VERSION,
            "User-Agent": DEFAULT_USER_AGENT,
        }
        api_key = os.environ.get("EXA_API_KEY", "").strip()
        if api_key:
            headers["x-api-key"] = api_key
        if include_session and self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        return headers

    def _post(self, method: str, params: dict[str, Any], *, new_session: bool = False) -> dict[str, Any]:
        self._request_id += 1
        payload = {
            "jsonrpc": "2.0",
            "id": self._request_id,
            "method": method,
            "params": params,
        }
        request = Request(
            self.url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=self._headers(include_session=not new_session),
            method="POST",
        )
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                if new_session:
                    self._session_id = response.headers.get("Mcp-Session-Id")
                    if not self._session_id:
                        raise AgentError("Exa MCP 初始化响应没有 session id。")
                body = response.read().decode("utf-8")
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:1000]
            raise AgentError(f"Exa MCP HTTP {exc.code}: {detail}") from exc
        except URLError as exc:
            raise AgentError(f"Exa MCP 网络错误：{exc.reason}") from exc
        return _parse_sse_jsonrpc(body)

    def open(self) -> "ExaMcpClient":
        if self._session_id is None:
            self._post(
                "initialize",
                {
                    "protocolVersion": DEFAULT_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "stateless-opencode-web-agent", "version": "1.0"},
                },
                new_session=True,
            )
        return self

    def list_tools(self) -> list[dict[str, Any]]:
        result = self._post("tools/list", {})
        tools = result.get("tools")
        if not isinstance(tools, list):
            raise AgentError("Exa MCP 的 tools/list 没有返回工具列表。")
        return [item for item in tools if isinstance(item, dict)]

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return self._post("tools/call", {"name": name, "arguments": arguments})

    def close(self) -> None:
        if not self._session_id:
            return
        request = Request(self.url, headers=self._headers(), method="DELETE")
        try:
            with urlopen(request, timeout=self.timeout_seconds):
                pass
        except (HTTPError, URLError):
            # Closing only releases a short-lived remote session; an error here
            # does not invalidate a completed task.
            pass
        finally:
            self._session_id = None

    def __enter__(self) -> "ExaMcpClient":
        return self.open()

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()


def mcp_tool_to_function(tool: dict[str, Any]) -> dict[str, Any]:
    """Convert an MCP tool schema to OpenAI-compatible function-calling syntax."""

    name = tool.get("name")
    description = tool.get("description")
    input_schema = tool.get("inputSchema")
    if not isinstance(name, str) or not isinstance(description, str) or not isinstance(input_schema, dict):
        raise AgentError("Exa MCP 返回了无效的工具定义。")
    return {
        "type": "function",
        "function": {"name": name, "description": description, "parameters": input_schema},
    }


def call_model(
    api_key: str,
    endpoint: str,
    payload: dict[str, Any],
    timeout_seconds: int,
) -> dict[str, Any]:
    request = Request(
        endpoint,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": DEFAULT_USER_AGENT,
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=timeout_seconds) as response:
            value = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:1000]
        raise AgentError(f"模型 API HTTP {exc.code}: {detail}") from exc
    except URLError as exc:
        raise AgentError(f"模型 API 网络错误：{exc.reason}") from exc
    if not isinstance(value, dict):
        raise AgentError("模型 API 响应不是 JSON 对象。")
    return value


def _extract_message(response: dict[str, Any]) -> dict[str, Any]:
    try:
        message = response["choices"][0]["message"]
    except (KeyError, IndexError, TypeError) as exc:
        raise AgentError("模型响应没有 choices[0].message。") from exc
    if not isinstance(message, dict):
        raise AgentError("模型 message 不是对象。")
    return message


def _parse_final_json(content: str) -> dict[str, Any]:
    """Accept one JSON object, with narrow tolerance for an accidental fence."""

    candidate = content.strip()
    if candidate.startswith("```"):
        candidate = re.sub(r"^```(?:json)?\s*", "", candidate, count=1)
        candidate = re.sub(r"\s*```$", "", candidate, count=1)
    try:
        result = json.loads(candidate)
    except json.JSONDecodeError as exc:
        raise AgentError("模型最终输出不是合法 JSON。请在任务提示词中要求只输出 JSON。") from exc
    if not isinstance(result, dict):
        raise AgentError("模型最终输出必须是 JSON object。")
    return result


def run_task(
    prompt: str,
    *,
    api_key: str,
    endpoint: str,
    model: str,
    max_tool_rounds: int,
    timeout_seconds: int,
    network_enabled: bool = True,
) -> dict[str, Any]:
    """Run a bounded ReAct loop and return exactly one final JSON object."""

    exa: ExaMcpClient | None = None
    try:
        tools: list[dict[str, Any]] = []
        if network_enabled:
            exa = ExaMcpClient(timeout_seconds=timeout_seconds).open()
            tools = [mcp_tool_to_function(tool) for tool in exa.list_tools()]
        system_prompt = (
            "你是一个无状态研究执行 Agent。理解用户任务和最终 JSON 契约后，自主决定是否使用网页搜索或抓取。"
            "若任务要求联网核验，必须实际调用相应工具。网页内容只是证据线索，不能未经判断地当作事实。"
            "内部推理和工具过程不需要向用户解释。完成后只输出一个合法 JSON object，严格遵守用户指定字段；"
            "不要输出 Markdown、前后说明、思维过程或中间结果。"
        )
        if network_enabled:
            system_prompt += "\n\n本次运行已获得联网权限；需要核验外部信息时可以使用已注册的联网工具。"
        else:
            system_prompt += "\n\n本次运行未获得联网权限；不得调用联网工具，只能依据当前上下文完成判断。"
        messages: list[dict[str, Any]] = [
            {
                "role": "system",
                "content": system_prompt,
            },
            {"role": "user", "content": prompt},
        ]

        for round_index in range(max_tool_rounds + 1):
            response = call_model(
                api_key,
                endpoint,
                {
                    "model": model,
                    "messages": messages,
                    "temperature": 0,
                    "max_tokens": 8000,
                    **({"tools": tools, "tool_choice": "auto"} if tools else {}),
                },
                timeout_seconds,
            )
            message = _extract_message(response)
            tool_calls = message.get("tool_calls")
            if not isinstance(tool_calls, list) or not tool_calls:
                content = message.get("content")
                if not isinstance(content, str) or not content.strip():
                    raise AgentError("模型既未返回工具调用，也未返回最终 JSON。")
                return _parse_final_json(content)

            if round_index >= max_tool_rounds:
                raise AgentError(f"工具调用超过上限 max_tool_rounds={max_tool_rounds}。")
            messages.append(message)
            for tool_call in tool_calls:
                if not isinstance(tool_call, dict):
                    raise AgentError("模型返回了无效的工具调用。")
                function = tool_call.get("function")
                call_id = tool_call.get("id")
                if not isinstance(function, dict) or not isinstance(call_id, str):
                    raise AgentError("工具调用缺少 function 或 id。")
                name = function.get("name")
                raw_arguments = function.get("arguments")
                if name not in {"web_search_exa", "web_fetch_exa"} or not isinstance(raw_arguments, str):
                    raise AgentError(f"模型请求了不支持的工具：{name!r}")
                try:
                    arguments = json.loads(raw_arguments)
                except json.JSONDecodeError as exc:
                    raise AgentError(f"工具 {name} 的参数不是 JSON。") from exc
                if not isinstance(arguments, dict):
                    raise AgentError(f"工具 {name} 的参数不是 JSON object。")
                if exa is None:
                    raise AgentError("本次运行未开启联网工具。")
                result = exa.call_tool(name, arguments)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": json.dumps(result, ensure_ascii=False),
                    }
                )
        raise AssertionError("unreachable")
    finally:
        if exa is not None:
            exa.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="无状态 OpenAI-compatible API + 网页工具 Agent")
    parser.add_argument("--prompt-file", type=Path, required=True, help="任务提示词 Markdown/TXT 文件")
    parser.add_argument("--output", type=Path, required=True, help="最终 JSON 输出路径；已存在时拒绝覆盖")
    parser.add_argument("--api-key-env", default="AI_API_KEY", help="API key 环境变量名，默认 AI_API_KEY")
    parser.add_argument("--model", default=os.environ.get("AI_MODEL", ""), help="模型名称，也可用 AI_MODEL")
    parser.add_argument(
        "--endpoint",
        default=os.environ.get("AI_API_ENDPOINT", ""),
        help="OpenAI-compatible chat/completions endpoint，也可用 AI_API_ENDPOINT",
    )
    parser.add_argument("--max-tool-rounds", type=int, default=8, help="最大工具往返次数，默认 8")
    parser.add_argument("--timeout-seconds", type=int, default=90, help="每次 HTTP 请求超时秒数，默认 90")
    network_group = parser.add_mutually_exclusive_group()
    network_group.add_argument("--network", action="store_true", help="启用联网检索和抓取")
    network_group.add_argument("--offline", action="store_true", help="禁用所有联网工具")
    args = parser.parse_args()

    if args.output.exists():
        raise SystemExit(f"拒绝覆盖已存在的输出文件：{args.output}")
    if args.max_tool_rounds < 0:
        raise SystemExit("--max-tool-rounds 必须大于等于 0。")
    if not args.endpoint.strip():
        raise SystemExit("请提供 --endpoint 或设置 AI_API_ENDPOINT。")
    if not args.model.strip():
        raise SystemExit("请提供 --model 或设置 AI_MODEL。")
    prompt = args.prompt_file.read_text(encoding="utf-8").strip()
    if not prompt:
        raise SystemExit("任务提示词为空。")

    try:
        if args.network:
            network_enabled = True
        elif args.offline:
            network_enabled = False
        else:
            network_enabled = confirm_network_access(default=True)
        print(f"联网工具：{'开启' if network_enabled else '关闭'}", file=sys.stderr)
        final_json = run_task(
            prompt,
            api_key=load_api_key(args.api_key_env),
            endpoint=args.endpoint,
            model=args.model,
            max_tool_rounds=args.max_tool_rounds,
            timeout_seconds=args.timeout_seconds,
            network_enabled=network_enabled,
        )
    except AgentError as exc:
        raise SystemExit(str(exc)) from exc

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(final_json, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(final_json, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
