#!/usr/bin/env python3
"""Run one stateless task with any OpenAI-compatible chat API.

The process is deliberately small:
  1. Read an API key from the environment variable selected by the caller.
  2. Ask whether this task may use network tools; interactive use defaults to yes.
  3. Give the model web tools only when network access is enabled.
  4. Persist only the final JSON object requested by the task prompt.

The final JSON follows the task prompt; runtime metadata is kept separate from
business fields by the queue layer.
"""

from __future__ import annotations

import argparse
import html
import ipaddress
import json
import os
import re
import socket
import sys
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen


DEFAULT_MCP_BASE_URL = "https://mcp.exa.ai/mcp"
DEFAULT_PROTOCOL_VERSION = "2025-03-26"
DEFAULT_USER_AGENT = "stateless-api-agent/1.0"
DEFAULT_DIRECT_FETCH_MAX_CHARACTERS = 20_000
MAX_DIRECT_FETCH_BYTES = 2_000_000


class AgentError(RuntimeError):
    """Raised when the model or its web tools cannot complete a task."""


class ExaRateLimitError(AgentError):
    """Raised when Exa asks the caller to retry later."""


DEFAULT_AGENT_CONTRACT = (
    "你是一个无状态研究执行 Agent。理解系统任务、用户提供的当前记录和最终 JSON 契约后，自主决定是否使用网页搜索或抓取。"
    "若任务要求联网核验，必须实际调用相应工具。网页内容只是证据线索，不能未经判断地当作事实。"
    "工具使用遵循成本顺序：用户提供了明确 URL 时，先调用 direct_fetch_url 本地直抓；只有没有可用 URL、"
    "本地直抓失败、页面内容不足或确实需要发现其他来源时，才调用 web_search_exa 或 web_fetch_exa。"
    "内部推理和工具过程不需要向用户解释。完成后只输出一个合法 JSON object，严格遵守用户指定字段；"
    "不要输出 Markdown、前后说明、思维过程或中间结果。"
)


EXA_TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "web_search_exa",
            "description": (
                "Search the public web with Exa. Use only when the task lacks a usable known URL, "
                "direct_fetch_url failed or lacked evidence, or discovery of additional sources is necessary."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Precise web search query."},
                    "numResults": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 10,
                        "default": 5,
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_fetch_exa",
            "description": (
                "Fetch page content through Exa. Use as fallback when direct_fetch_url cannot read the page "
                "or when Exa search returned a URL that needs richer extraction."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "urls": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                        "maxItems": 5,
                    },
                    "maxCharacters": {
                        "type": "integer",
                        "minimum": 1000,
                        "maximum": 50_000,
                        "default": 10_000,
                    },
                },
                "required": ["urls"],
                "additionalProperties": False,
            },
        },
    },
]


DIRECT_FETCH_TOOL_DEFINITION: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "direct_fetch_url",
        "description": (
            "Fetch a known public HTTP(S) URL directly without using Exa. Always try this first when the "
            "current record already provides a URL. Best for HTML, text, XML and JSON. If it fails, reports "
            "a structured error so you can decide whether Exa fallback is needed."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Known public http:// or https:// URL."},
                "maxCharacters": {
                    "type": "integer",
                    "minimum": 1000,
                    "maximum": 50_000,
                    "default": DEFAULT_DIRECT_FETCH_MAX_CHARACTERS,
                },
            },
            "required": ["url"],
            "additionalProperties": False,
        },
    },
}


def compose_system_prompt(task_system_prompt: str) -> str:
    """Preserve the caller's task system prompt and append execution rules."""

    cleaned = task_system_prompt.strip()
    if not cleaned:
        return DEFAULT_AGENT_CONTRACT
    return f"{cleaned}\n\n# 执行约束\n{DEFAULT_AGENT_CONTRACT}"


def read_system_prompt_files(paths: list[Path]) -> str:
    """Build one stable system prefix from an ordered context package."""

    if not paths:
        return compose_system_prompt("")
    sections: list[str] = []
    for index, path in enumerate(paths, start=1):
        try:
            content = path.read_text(encoding="utf-8").strip()
        except FileNotFoundError as exc:
            raise AgentError(f"找不到 system prompt/context 文件：{path}") from exc
        if not content:
            raise AgentError(f"system prompt/context 文件为空：{path}")
        sections.append(f"# System context file {index}: {path.name}\n\n{content}")
    return compose_system_prompt("\n\n".join(sections))


class _ReadableHtmlParser(HTMLParser):
    """Extract visible text and ignore non-content HTML blocks."""

    BLOCK_TAGS = {
        "address",
        "article",
        "aside",
        "blockquote",
        "br",
        "div",
        "footer",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "td",
        "th",
        "tr",
        "ul",
    }
    SKIP_TAGS = {"script", "style", "noscript", "svg", "canvas"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lowered = tag.lower()
        if lowered in self.SKIP_TAGS:
            self.skip_depth += 1
        elif not self.skip_depth and lowered in self.BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        lowered = tag.lower()
        if lowered in self.SKIP_TAGS and self.skip_depth:
            self.skip_depth -= 1
        elif not self.skip_depth and lowered in self.BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.skip_depth and data.strip():
            self.parts.append(data)

    def text(self) -> str:
        joined = html.unescape(" ".join(self.parts))
        joined = re.sub(r"[ \t\f\v]+", " ", joined)
        joined = re.sub(r" *\n *", "\n", joined)
        return re.sub(r"\n{3,}", "\n\n", joined).strip()


def _validate_public_url(url: str) -> None:
    """Allow direct fetching only from public HTTP(S) hosts."""

    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise AgentError("direct_fetch_url 只允许带公开主机名的 http:// 或 https:// URL。")
    if parsed.username or parsed.password:
        raise AgentError("direct_fetch_url 不允许 URL 内嵌用户名或密码。")
    hostname = parsed.hostname.rstrip(".").lower()
    if hostname == "localhost" or hostname.endswith(".localhost"):
        raise AgentError("direct_fetch_url 不允许访问本机地址。")
    try:
        addresses = {
            item[4][0]
            for item in socket.getaddrinfo(hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
        }
    except socket.gaierror as exc:
        raise AgentError(f"direct_fetch_url 无法解析主机：{hostname}") from exc
    if not addresses:
        raise AgentError(f"direct_fetch_url 无法解析主机：{hostname}")
    for address in addresses:
        ip = ipaddress.ip_address(address)
        if not ip.is_global:
            raise AgentError(f"direct_fetch_url 拒绝非公网地址：{address}")


class _ValidatedRedirectHandler(HTTPRedirectHandler):
    """Revalidate every redirect target before urllib follows it."""

    def redirect_request(
        self,
        req: Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> Request | None:
        _validate_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _decode_response_bytes(data: bytes, content_type: str) -> str:
    charset_match = re.search(r"charset=([^;\s]+)", content_type, flags=re.IGNORECASE)
    encodings = [charset_match.group(1).strip('"\'')] if charset_match else []
    encodings.extend(["utf-8", "gb18030", "latin-1"])
    for encoding in encodings:
        try:
            return data.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("utf-8", errors="replace")


def direct_fetch_url(arguments: dict[str, Any], timeout_seconds: int) -> dict[str, Any]:
    """Fetch one known public URL without consuming Exa service calls."""

    url = arguments.get("url")
    max_characters = arguments.get("maxCharacters", DEFAULT_DIRECT_FETCH_MAX_CHARACTERS)
    if not isinstance(url, str) or not url.strip():
        raise AgentError("direct_fetch_url 缺少非空 url。")
    if not isinstance(max_characters, int) or not 1000 <= max_characters <= 50_000:
        raise AgentError("direct_fetch_url.maxCharacters 必须在 1000 到 50000 之间。")
    url = url.strip()
    _validate_public_url(url)
    request = Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/json,application/xml,text/plain;q=0.9,*/*;q=0.5",
            "Accept-Language": "en-US,en;q=0.8,zh-CN;q=0.6",
        },
        method="GET",
    )
    opener = build_opener(_ValidatedRedirectHandler())
    try:
        with opener.open(request, timeout=timeout_seconds) as response:
            final_url = response.geturl()
            _validate_public_url(final_url)
            content_type = response.headers.get("Content-Type", "").lower()
            data = response.read(MAX_DIRECT_FETCH_BYTES + 1)
            byte_truncated = len(data) > MAX_DIRECT_FETCH_BYTES
            data = data[:MAX_DIRECT_FETCH_BYTES]
            status = getattr(response, "status", 200)
    except HTTPError as exc:
        retry_after = exc.headers.get("Retry-After") if exc.headers else None
        return {
            "ok": False,
            "url": url,
            "error_type": "http_error",
            "status": exc.code,
            "retry_after": retry_after,
            "message": str(exc.reason),
            "suggested_fallback": "Use web_fetch_exa or web_search_exa only if the task still needs this evidence.",
        }
    except (URLError, TimeoutError, socket.timeout) as exc:
        reason = getattr(exc, "reason", str(exc))
        return {
            "ok": False,
            "url": url,
            "error_type": "transport_error",
            "message": str(reason),
            "suggested_fallback": "Use web_fetch_exa or web_search_exa only if the task still needs this evidence.",
        }

    supported = any(
        marker in content_type
        for marker in ("text/", "html", "json", "xml", "javascript", "xhtml")
    )
    if not supported:
        return {
            "ok": False,
            "url": url,
            "final_url": final_url,
            "status": status,
            "content_type": content_type,
            "error_type": "unsupported_content_type",
            "message": "Direct fetch received binary or unsupported content; no binary body was sent to the model.",
            "suggested_fallback": "Use a task-specific PDF parser or web_fetch_exa if appropriate.",
        }
    decoded = _decode_response_bytes(data, content_type)
    if "html" in content_type or "xhtml" in content_type or "<html" in decoded[:1000].lower():
        parser = _ReadableHtmlParser()
        parser.feed(decoded)
        text = parser.text()
    else:
        text = decoded.strip()
    character_truncated = len(text) > max_characters
    text = text[:max_characters]
    return {
        "ok": True,
        "url": url,
        "final_url": final_url,
        "status": status,
        "content_type": content_type,
        "truncated": byte_truncated or character_truncated,
        "characters_returned": len(text),
        "content": text,
    }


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
            if exc.code == 429:
                raise ExaRateLimitError(f"Exa MCP HTTP 429: {detail}") from exc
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
                    "clientInfo": {"name": "stateless-api-agent", "version": "1.0"},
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


def _add_usage_totals(totals: dict[str, int], response: dict[str, Any]) -> None:
    """Collect OpenAI-compatible usage fields when the provider returns them."""

    usage = response.get("usage")
    if not isinstance(usage, dict):
        return
    details = usage.get("prompt_tokens_details")
    cached_from_details = details.get("cached_tokens") if isinstance(details, dict) else None
    fields = {
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": usage.get("completion_tokens"),
        "prompt_cache_hit_tokens": usage.get("prompt_cache_hit_tokens", cached_from_details),
        "prompt_cache_miss_tokens": usage.get("prompt_cache_miss_tokens"),
    }
    for name, value in fields.items():
        if isinstance(value, int) and not isinstance(value, bool):
            totals[name] += value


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
    system_prompt: str,
    user_prompt: str,
    *,
    api_key: str,
    endpoint: str,
    model: str,
    max_tool_rounds: int,
    timeout_seconds: int,
    max_output_tokens: int = 8_000,
    reasoning_effort: str | None = None,
    network_enabled: bool = True,
) -> dict[str, Any]:
    """Run a bounded ReAct loop and return exactly one final JSON object."""

    tools: list[dict[str, Any]] = []
    if network_enabled:
        tools = [DIRECT_FETCH_TOOL_DEFINITION, *EXA_TOOL_DEFINITIONS]
    effective_system_prompt = system_prompt
    if network_enabled:
        effective_system_prompt += "\n\n本次运行已获得联网权限；需要核验外部信息时可以使用已注册的联网工具。"
    else:
        effective_system_prompt += "\n\n本次运行未获得联网权限；不得调用联网工具，只能依据当前上下文完成判断。"
    messages: list[dict[str, Any]] = [
        {
            "role": "system",
            "content": effective_system_prompt,
        },
        {"role": "user", "content": user_prompt},
    ]
    exa: ExaMcpClient | None = None
    tool_usage = {
        "direct_fetch_calls": 0,
        "exa_search_calls": 0,
        "exa_fetch_calls": 0,
        "tool_errors": 0,
    }
    model_turns = 0
    usage_totals = {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "prompt_cache_hit_tokens": 0,
        "prompt_cache_miss_tokens": 0,
    }
    try:
        for round_index in range(max_tool_rounds + 1):
            model_turns += 1
            payload: dict[str, Any] = {
                "model": model,
                "messages": messages,
                "temperature": 0,
                "max_tokens": max_output_tokens,
            }
            if tools:
                payload["tools"] = tools
                payload["tool_choice"] = "auto"
            if reasoning_effort is not None:
                payload["reasoning_effort"] = reasoning_effort
            response = call_model(api_key, endpoint, payload, timeout_seconds)
            _add_usage_totals(usage_totals, response)
            message = _extract_message(response)
            tool_calls = message.get("tool_calls")
            if not isinstance(tool_calls, list) or not tool_calls:
                content = message.get("content")
                if not isinstance(content, str) or not content.strip():
                    raise AgentError("模型既未返回工具调用，也未返回最终 JSON。")
                final_json = _parse_final_json(content)
                direct_calls = tool_usage["direct_fetch_calls"]
                exa_calls = tool_usage["exa_search_calls"] + tool_usage["exa_fetch_calls"]
                if direct_calls and exa_calls:
                    retrieval_route = "direct_then_exa"
                elif direct_calls:
                    retrieval_route = "direct_only"
                elif exa_calls:
                    retrieval_route = "exa_only"
                else:
                    retrieval_route = "no_web_tool"
                final_json["_agent_meta"] = {
                    "retrieval_route": retrieval_route,
                    "model_turns": model_turns,
                    **tool_usage,
                    **usage_totals,
                }
                return final_json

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
                supported_tools = {"direct_fetch_url", "web_search_exa", "web_fetch_exa"}
                if name not in supported_tools or not isinstance(raw_arguments, str):
                    raise AgentError(f"模型请求了不支持的工具：{name!r}")
                try:
                    arguments = json.loads(raw_arguments)
                except json.JSONDecodeError as exc:
                    raise AgentError(f"工具 {name} 的参数不是 JSON。") from exc
                if not isinstance(arguments, dict):
                    raise AgentError(f"工具 {name} 的参数不是 JSON object。")
                if name == "direct_fetch_url":
                    tool_usage["direct_fetch_calls"] += 1
                    try:
                        result = direct_fetch_url(arguments, timeout_seconds)
                    except AgentError as exc:
                        result = {
                            "ok": False,
                            "tool": name,
                            "error_type": "direct_fetch_rejected_or_unavailable",
                            "message": str(exc),
                            "suggested_fallback": (
                                "Use web_fetch_exa or web_search_exa only if the task still needs this evidence."
                            ),
                        }
                else:
                    if name == "web_search_exa":
                        tool_usage["exa_search_calls"] += 1
                    else:
                        tool_usage["exa_fetch_calls"] += 1
                    try:
                        if exa is None:
                            exa = ExaMcpClient(timeout_seconds=timeout_seconds).open()
                        result = exa.call_tool(name, arguments)
                    except ExaRateLimitError:
                        # Queue mode records this row as error. Retrying it is an
                        # upper-layer scheduling decision, not this agent's job.
                        raise
                    except AgentError as exc:
                        # Let the model finish cautiously when a non-rate-limit
                        # Exa error leaves enough other evidence to answer.
                        result = {
                            "ok": False,
                            "tool": name,
                            "error_type": "exa_unavailable",
                            "message": str(exc),
                        }
                if isinstance(result, dict) and result.get("ok") is False:
                    tool_usage["tool_errors"] += 1
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": json.dumps(result, ensure_ascii=False),
                    }
                )
    finally:
        if exa is not None:
            exa.close()
    raise AssertionError("unreachable")


def main() -> int:
    parser = argparse.ArgumentParser(description="无状态 OpenAI-compatible API + 网页工具 Agent")
    parser.add_argument(
        "--prompt-file",
        type=Path,
        help="兼容旧用法：作为 user prompt；新任务请使用 --system-prompt-file 和 --user-prompt-file",
    )
    parser.add_argument(
        "--system-prompt-file",
        type=Path,
        action="append",
        help="固定任务或上下文文件；可重复传入多次，按命令行顺序拼接",
    )
    parser.add_argument("--user-prompt-file", type=Path, help="当前任务/记录的 user prompt")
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
    parser.add_argument("--max-output-tokens", type=int, default=8000, help="单次模型响应 token 上限，默认 8000")
    parser.add_argument(
        "--reasoning-effort",
        choices=("low", "high", "max", "none"),
        default="none",
        help="可选的模型推理强度；默认不发送该字段",
    )
    network_group = parser.add_mutually_exclusive_group()
    network_group.add_argument("--network", action="store_true", help="启用联网检索和抓取")
    network_group.add_argument("--offline", action="store_true", help="禁用所有联网工具")
    args = parser.parse_args()

    if args.output.exists():
        raise SystemExit(f"拒绝覆盖已存在的输出文件：{args.output}")
    if args.max_tool_rounds < 0:
        raise SystemExit("--max-tool-rounds 必须大于等于 0。")
    if args.max_output_tokens < 1:
        raise SystemExit("--max-output-tokens 必须大于等于 1。")
    if not args.endpoint.strip():
        raise SystemExit("请提供 --endpoint 或设置 AI_API_ENDPOINT。")
    if not args.model.strip():
        raise SystemExit("请提供 --model 或设置 AI_MODEL。")
    if args.prompt_file and (args.system_prompt_file or args.user_prompt_file):
        raise SystemExit("--prompt-file 不能与 --system-prompt-file / --user-prompt-file 同时使用。")
    if args.prompt_file:
        system_prompt = compose_system_prompt("")
        user_prompt = args.prompt_file.read_text(encoding="utf-8").strip()
    else:
        if not args.system_prompt_file or not args.user_prompt_file:
            raise SystemExit("请同时提供 --system-prompt-file 和 --user-prompt-file。")
        system_prompt = read_system_prompt_files(args.system_prompt_file)
        user_prompt = args.user_prompt_file.read_text(encoding="utf-8").strip()
    if not user_prompt:
        raise SystemExit("user prompt 为空。")

    try:
        if args.network:
            network_enabled = True
        elif args.offline:
            network_enabled = False
        else:
            network_enabled = confirm_network_access(default=True)
        print(f"联网工具：{'开启' if network_enabled else '关闭'}", file=sys.stderr)
        final_json = run_task(
            system_prompt,
            user_prompt,
            api_key=load_api_key(args.api_key_env),
            endpoint=args.endpoint,
            model=args.model,
            max_tool_rounds=args.max_tool_rounds,
            timeout_seconds=args.timeout_seconds,
            max_output_tokens=args.max_output_tokens,
            reasoning_effort=None if args.reasoning_effort == "none" else args.reasoning_effort,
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
