#!/usr/bin/env python3
"""Sequential, checkpointed SQLite/Excel queue runner for run_agent.py.

The model never receives arbitrary SQL or workbook write access.  This runner
claims one configured record, renders one user prompt from that record, runs
the stateless web agent once, and writes the final JSON back to configured
columns before claiming the next record.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from run_agent import AgentError, load_opencode_go_key, read_system_prompt_files, run_task


class QueueError(RuntimeError):
    """Raised for invalid queue configuration or an unsafe queue operation."""


# Column names can be Chinese, contain spaces, or follow a source system's
# original naming. Only braces are reserved by the template language.
PLACEHOLDER_RE = re.compile(r"{{\s*(?:(json)\s*:\s*)?([^{}]+?)\s*}}")


def now_utc() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def load_json_object(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise QueueError(f"找不到配置文件：{path}") from exc
    except json.JSONDecodeError as exc:
        raise QueueError(f"配置文件不是合法 JSON：{path}: {exc}") from exc
    if not isinstance(value, dict):
        raise QueueError("队列配置顶层必须是 JSON object。")
    return value


def required_object(parent: dict[str, Any], name: str) -> dict[str, Any]:
    value = parent.get(name)
    if not isinstance(value, dict):
        raise QueueError(f"配置缺少 object：{name}")
    return value


def required_string(parent: dict[str, Any], name: str) -> str:
    value = parent.get(name)
    if not isinstance(value, str) or not value.strip():
        raise QueueError(f"配置缺少非空字符串：{name}")
    return value.strip()


def optional_string(parent: dict[str, Any], name: str) -> str | None:
    value = parent.get(name)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise QueueError(f"配置 {name} 必须是非空字符串或 null。")
    return value.strip()


def resolve_config_path(config_path: Path, configured_path: str) -> Path:
    path = Path(configured_path).expanduser()
    if path.is_absolute():
        return path
    return (config_path.parent / path).resolve()


def quote_identifier(name: str) -> str:
    """Quote a configured SQLite identifier without accepting NUL bytes."""

    if not isinstance(name, str) or not name or "\x00" in name:
        raise QueueError(f"无效的列名或表名：{name!r}")
    return '"' + name.replace('"', '""') + '"'


def require_string_list(value: Any, name: str) -> list[str]:
    if not isinstance(value, list) or not value or any(not isinstance(item, str) or not item for item in value):
        raise QueueError(f"配置 {name} 必须是非空字符串数组。")
    result = list(dict.fromkeys(value))
    if len(result) != len(value):
        raise QueueError(f"配置 {name} 不能有重复列名。")
    return result


def json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def persist_value(value: Any) -> Any:
    """Store structured JSON as text while retaining ordinary scalar values."""

    if isinstance(value, (dict, list)):
        return json_text(value)
    if isinstance(value, bool):
        return int(value)
    if value is None or isinstance(value, (str, int, float)):
        return value
    return str(value)


def get_json_path(value: dict[str, Any], path: str) -> Any:
    current: Any = value
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            raise QueueError(f"模型最终 JSON 缺少映射字段：{path}")
        current = current[part]
    return current


def parse_order_by(source: dict[str, Any], default_column: str) -> list[tuple[str, str]]:
    raw = source.get("order_by", [{"column": default_column, "direction": "ASC"}])
    if not isinstance(raw, list) or not raw:
        raise QueueError("source.order_by 必须是非空数组。")
    parsed: list[tuple[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise QueueError("source.order_by 的每项必须是 object。")
        column = required_string(item, "column")
        direction = str(item.get("direction", "ASC")).upper()
        if direction not in {"ASC", "DESC"}:
            raise QueueError("source.order_by.direction 只能是 ASC 或 DESC。")
        parsed.append((column, direction))
    return parsed


def parse_key_columns(source: dict[str, Any]) -> list[str]:
    raw = source.get("key_columns")
    if raw is None:
        legacy = source.get("id_column")
        if not isinstance(legacy, str) or not legacy:
            raise QueueError("source 需要 key_columns，或兼容字段 id_column。")
        raw = [legacy]
    return require_string_list(raw, "source.key_columns")


@dataclass(frozen=True)
class QueueSettings:
    status_column: str
    pending_values: tuple[Any, ...]
    running_value: Any
    done_value: Any
    error_value: Any
    error_column: str | None
    run_id_column: str | None
    completed_at_column: str | None


@dataclass(frozen=True)
class ResultSettings:
    json_column: str | None
    field_mapping: dict[str, str]


@dataclass(frozen=True)
class QueueRecord:
    key: dict[str, Any]
    values: dict[str, Any]
    locator: int | None = None


def parse_queue_settings(config: dict[str, Any]) -> QueueSettings:
    queue = required_object(config, "queue")
    pending_values = queue.get("pending_values", [None, "pending"])
    if not isinstance(pending_values, list) or not pending_values:
        raise QueueError("queue.pending_values 必须是非空数组。")
    return QueueSettings(
        status_column=required_string(queue, "status_column"),
        pending_values=tuple(pending_values),
        running_value=queue.get("running_value", "running"),
        done_value=queue.get("done_value", "done"),
        error_value=queue.get("error_value", "error"),
        error_column=optional_string(queue, "error_column"),
        run_id_column=optional_string(queue, "run_id_column"),
        completed_at_column=optional_string(queue, "completed_at_column"),
    )


def parse_result_settings(config: dict[str, Any]) -> ResultSettings:
    result = required_object(config, "result")
    json_column = optional_string(result, "json_column")
    mapping = result.get("field_mapping", {})
    if not isinstance(mapping, dict) or any(
        not isinstance(path, str) or not path or not isinstance(column, str) or not column
        for path, column in mapping.items()
    ):
        raise QueueError("result.field_mapping 必须是 {JSON字段路径: 目标列名} object。")
    if not json_column and not mapping:
        raise QueueError("result 至少需要 json_column 或 field_mapping。")
    return ResultSettings(json_column=json_column, field_mapping=dict(mapping))


def output_columns(queue: QueueSettings, result: ResultSettings) -> set[str]:
    columns = {queue.status_column}
    if queue.error_column:
        columns.add(queue.error_column)
    if queue.run_id_column:
        columns.add(queue.run_id_column)
    if queue.completed_at_column:
        columns.add(queue.completed_at_column)
    if result.json_column:
        columns.add(result.json_column)
    columns.update(result.field_mapping.values())
    return columns


def validate_column_roles(
    source: dict[str, Any], queue: QueueSettings, result: ResultSettings
) -> None:
    """Reject mappings that could silently destroy queue control or record keys."""

    queue_columns = [
        queue.status_column,
        queue.error_column,
        queue.run_id_column,
        queue.completed_at_column,
    ]
    present_queue_columns = [column for column in queue_columns if column]
    if len(set(present_queue_columns)) != len(present_queue_columns):
        raise QueueError("queue 的 status/error/run_id/completed_at 列名不能重复。")

    result_columns: list[str] = []
    if result.json_column:
        result_columns.append(result.json_column)
    result_columns.extend(result.field_mapping.values())
    if len(set(result_columns)) != len(result_columns):
        raise QueueError("result.json_column 和 result.field_mapping 目标列不能重复。")
    protected = set(present_queue_columns) | set(parse_key_columns(source))
    collision = protected & set(result_columns)
    if collision:
        raise QueueError(
            "结果 JSON 不能写入队列控制列或 key 列：" + ", ".join(sorted(collision))
        )


def format_template_value(value: Any, as_json: bool) -> str:
    if as_json:
        return json_text(value)
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json_text(value)
    return str(value)


def validate_template(template: str, allowed_columns: set[str]) -> None:
    for _, raw_name in PLACEHOLDER_RE.findall(template):
        name = raw_name.strip()
        if name != "row_json" and name not in allowed_columns:
            raise QueueError(f"user prompt 模板引用了未读取字段：{{{{{name}}}}}")


def render_user_prompt(template: str, values: dict[str, Any]) -> str:
    """Render {{column}}, {{json:column}}, and {{row_json}} placeholders."""

    def replace(match: re.Match[str]) -> str:
        is_json = bool(match.group(1))
        name = match.group(2).strip()
        if name == "row_json":
            return json_text(values)
        if name not in values:
            raise QueueError(f"当前记录没有模板字段：{name}")
        return format_template_value(values[name], is_json)

    return PLACEHOLDER_RE.sub(replace, template)


class SqliteQueueStore:
    """Claim and persist exactly one SQLite row at a time."""

    def __init__(
        self,
        source: dict[str, Any],
        queue: QueueSettings,
        result: ResultSettings,
        *,
        retry_running: bool,
        run_id: str,
        dry_run: bool,
    ) -> None:
        path = Path(required_string(source, "path")).expanduser()
        if not path.exists():
            raise QueueError(f"SQLite 数据库不存在：{path}")
        self.path = path
        self.table = required_string(source, "table")
        self.key_columns = parse_key_columns(source)
        self.input_columns = require_string_list(source.get("input_columns"), "source.input_columns")
        self.where_sql = str(source.get("where_sql", "1=1")).strip()
        if not self.where_sql or ";" in self.where_sql:
            raise QueueError("source.where_sql 必须是一段不含分号的 WHERE 条件。")
        self.where_params = source.get("where_params", [])
        if not isinstance(self.where_params, list):
            raise QueueError("source.where_params 必须是数组。")
        self.order_by = parse_order_by(source, self.key_columns[0])
        self.queue = queue
        self.result = result
        self.retry_running = retry_running
        self.run_id = run_id
        self.dry_run = dry_run
        self.create_missing_columns = bool(source.get("create_missing_columns", False))
        try:
            self.busy_timeout_ms = int(source.get("busy_timeout_ms", 30_000))
        except (TypeError, ValueError) as exc:
            raise QueueError("source.busy_timeout_ms 必须是整数。") from exc
        if not 1_000 <= self.busy_timeout_ms <= 300_000:
            raise QueueError("source.busy_timeout_ms 必须在 1000 到 300000 之间。")
        self.conn = sqlite3.connect(
            path,
            timeout=self.busy_timeout_ms / 1000,
            isolation_level=None,
        )
        self.conn.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
        current_mode = str(self.conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        if not self.dry_run and current_mode != "wal":
            current_mode = str(self.conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]).lower()
        if not self.dry_run and current_mode != "wal":
            self.conn.close()
            raise QueueError(f"SQLite 无法启用 WAL，当前 journal_mode={current_mode!r}。")
        if not self.dry_run:
            self.conn.execute("PRAGMA synchronous = NORMAL")
        self.conn.row_factory = sqlite3.Row
        self._initialize_schema()

    def _columns(self) -> set[str]:
        rows = self.conn.execute(f"PRAGMA table_info({quote_identifier(self.table)})").fetchall()
        if not rows:
            raise QueueError(f"SQLite 表不存在：{self.table}")
        return {str(row["name"]) for row in rows}

    def _initialize_schema(self) -> None:
        existing = self._columns()
        input_required = set(self.key_columns) | set(self.input_columns)
        missing_input = input_required - existing
        if missing_input:
            raise QueueError(f"SQLite 表缺少输入/键列：{sorted(missing_input)}")
        missing_output = output_columns(self.queue, self.result) - existing
        if missing_output and not self.create_missing_columns:
            raise QueueError(
                "SQLite 表缺少输出列："
                f"{sorted(missing_output)}。先建列，或在 source 设置 create_missing_columns: true。"
            )
        if missing_output and self.dry_run:
            raise QueueError(
                "--dry-run 不会自动创建输出列："
                f"{sorted(missing_output)}。请先手动建列，或去掉 --dry-run 后运行一次。"
            )
        if missing_output:
            # Manual launches may start several Python processes at once. Take
            # the write lock, then recheck so only one process adds each column.
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                missing_after_lock = output_columns(self.queue, self.result) - self._columns()
                for column in sorted(missing_after_lock):
                    self.conn.execute(
                        f"ALTER TABLE {quote_identifier(self.table)} "
                        f"ADD COLUMN {quote_identifier(column)} TEXT"
                    )
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    def _status_clause(self) -> tuple[str, list[Any]]:
        values = list(self.queue.pending_values)
        if self.retry_running and self.queue.running_value not in values:
            values.append(self.queue.running_value)
        null_allowed = any(value is None for value in values)
        non_null = [value for value in values if value is not None]
        pieces: list[str] = []
        params: list[Any] = []
        status = quote_identifier(self.queue.status_column)
        if null_allowed:
            pieces.append(f"{status} IS NULL")
        if non_null:
            placeholders = ", ".join("?" for _ in non_null)
            pieces.append(f"{status} IN ({placeholders})")
            params.extend(non_null)
        return "(" + " OR ".join(pieces) + ")", params

    def _key_clause(self, key: dict[str, Any]) -> tuple[str, list[Any]]:
        pieces: list[str] = []
        params: list[Any] = []
        for column in self.key_columns:
            value = key[column]
            if value is None:
                pieces.append(f"{quote_identifier(column)} IS NULL")
            else:
                pieces.append(f"{quote_identifier(column)} = ?")
                params.append(value)
        return " AND ".join(pieces), params

    def _selection_columns(self) -> list[str]:
        return list(dict.fromkeys(self.key_columns + self.input_columns))

    def _ownership_clause(self, key: dict[str, Any]) -> tuple[str, list[Any]]:
        key_clause, params = self._key_clause(key)
        pieces = [key_clause, f"{quote_identifier(self.queue.status_column)} = ?"]
        params.append(self.queue.running_value)
        if self.queue.run_id_column:
            pieces.append(f"{quote_identifier(self.queue.run_id_column)} = ?")
            params.append(self.run_id)
        return " AND ".join(pieces), params

    def _update_owned(self, key: dict[str, Any], updates: dict[str, Any]) -> None:
        if not updates:
            return
        assignments = ", ".join(f"{quote_identifier(column)} = ?" for column in updates)
        ownership, ownership_params = self._ownership_clause(key)
        params = [persist_value(value) for value in updates.values()] + ownership_params
        cursor = self.conn.execute(
            f"UPDATE {quote_identifier(self.table)} SET {assignments} WHERE {ownership}", params
        )
        if cursor.rowcount != 1:
            raise QueueError(
                "写回 SQLite 时没有唯一命中当前已领取记录。检查 source.key_columns 是否唯一，"
                "或是否被另一进程重新领取。"
            )

    def claim_next(self) -> QueueRecord | None:
        status_clause, status_params = self._status_clause()
        columns = self._selection_columns()
        select_columns = ", ".join(quote_identifier(column) for column in columns)
        order_by = ", ".join(
            f"{quote_identifier(column)} {direction}" for column, direction in self.order_by
        )
        query = (
            f"SELECT {select_columns} FROM {quote_identifier(self.table)} "
            f"WHERE ({self.where_sql}) AND {status_clause} ORDER BY {order_by} LIMIT 1"
        )
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(query, list(self.where_params) + status_params).fetchone()
            if row is None:
                self.conn.execute("COMMIT")
                return None
            values = {column: row[column] for column in columns}
            key = {column: values[column] for column in self.key_columns}
            if any(value is None for value in key.values()):
                raise QueueError("source.key_columns 不能为 NULL。")
            updates: dict[str, Any] = {self.queue.status_column: self.queue.running_value}
            if self.queue.run_id_column:
                updates[self.queue.run_id_column] = self.run_id
            assignments = ", ".join(f"{quote_identifier(column)} = ?" for column in updates)
            key_clause, key_params = self._key_clause(key)
            cursor = self.conn.execute(
                f"UPDATE {quote_identifier(self.table)} SET {assignments} WHERE {key_clause}",
                [persist_value(value) for value in updates.values()] + key_params,
            )
            if cursor.rowcount != 1:
                raise QueueError("领取 SQLite 记录失败：key_columns 没有唯一命中一行。")
            self.conn.execute("COMMIT")
            return QueueRecord(key=key, values=values)
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def complete(self, record: QueueRecord, final_json: dict[str, Any]) -> None:
        updates: dict[str, Any] = {self.queue.status_column: self.queue.done_value}
        if self.queue.error_column:
            updates[self.queue.error_column] = None
        if self.queue.completed_at_column:
            updates[self.queue.completed_at_column] = now_utc()
        if self.result.json_column:
            updates[self.result.json_column] = json_text(final_json)
        for json_path, column in self.result.field_mapping.items():
            updates[column] = get_json_path(final_json, json_path)
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self._update_owned(record.key, updates)
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def fail(self, record: QueueRecord, error: str) -> None:
        updates: dict[str, Any] = {self.queue.status_column: self.queue.error_value}
        if self.queue.error_column:
            updates[self.queue.error_column] = error[:5000]
        if self.queue.completed_at_column:
            updates[self.queue.completed_at_column] = now_utc()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self._update_owned(record.key, updates)
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def pending_count(self) -> int:
        status_clause, status_params = self._status_clause()
        value = self.conn.execute(
            f"SELECT COUNT(*) AS n FROM {quote_identifier(self.table)} "
            f"WHERE ({self.where_sql}) AND {status_clause}",
            list(self.where_params) + status_params,
        ).fetchone()
        return int(value["n"])

    def close(self) -> None:
        self.conn.close()


class ExcelQueueStore:
    """Claim and persist exactly one .xlsx/.xlsm worksheet row at a time."""

    def __init__(
        self,
        source: dict[str, Any],
        queue: QueueSettings,
        result: ResultSettings,
        *,
        retry_running: bool,
        run_id: str,
        dry_run: bool,
    ) -> None:
        try:
            import openpyxl
        except ImportError as exc:
            raise QueueError("Excel 模式需要 openpyxl。运行：python3 -m pip install openpyxl") from exc
        path = Path(required_string(source, "path")).expanduser()
        if path.suffix.lower() not in {".xlsx", ".xlsm"}:
            raise QueueError("Excel 仅支持 .xlsx 或 .xlsm；.xls 请先转换。")
        if not path.exists():
            raise QueueError(f"Excel 文件不存在：{path}")
        self.path = path
        self.header_row = int(source.get("header_row", 1))
        if self.header_row < 1:
            raise QueueError("source.header_row 必须大于等于 1。")
        self.key_columns = parse_key_columns(source)
        self.input_columns = require_string_list(source.get("input_columns"), "source.input_columns")
        self.where_equals = source.get("where_equals", {})
        if not isinstance(self.where_equals, dict):
            raise QueueError("Excel source.where_equals 必须是 object。")
        self.queue = queue
        self.result = result
        self.retry_running = retry_running
        self.run_id = run_id
        self.dry_run = dry_run
        self.create_missing_columns = bool(source.get("create_missing_columns", False))
        self.workbook = openpyxl.load_workbook(path, keep_vba=path.suffix.lower() == ".xlsm")
        sheet_name = source.get("sheet")
        if sheet_name is None:
            self.sheet = self.workbook.active
        elif isinstance(sheet_name, str) and sheet_name in self.workbook.sheetnames:
            self.sheet = self.workbook[sheet_name]
        else:
            raise QueueError(f"Excel 工作表不存在：{sheet_name!r}")
        self.headers = self._read_headers()
        self._initialize_headers()

    def _read_headers(self) -> dict[str, int]:
        headers: dict[str, int] = {}
        for column_index in range(1, self.sheet.max_column + 1):
            value = self.sheet.cell(self.header_row, column_index).value
            if value is None:
                continue
            name = str(value)
            if name in headers:
                raise QueueError(f"Excel 表头重复：{name}")
            headers[name] = column_index
        if not headers:
            raise QueueError("Excel 表头行为空。")
        return headers

    def _initialize_headers(self) -> None:
        input_required = set(self.key_columns) | set(self.input_columns) | set(self.where_equals)
        missing_input = input_required - set(self.headers)
        if missing_input:
            raise QueueError(f"Excel 缺少输入/键/筛选列：{sorted(missing_input)}")
        missing_output = output_columns(self.queue, self.result) - set(self.headers)
        if missing_output and not self.create_missing_columns:
            raise QueueError(
                "Excel 缺少输出列："
                f"{sorted(missing_output)}。先加表头，或在 source 设置 create_missing_columns: true。"
            )
        if missing_output and self.dry_run:
            raise QueueError(
                "--dry-run 不会自动创建 Excel 输出列："
                f"{sorted(missing_output)}。请先手动加表头，或去掉 --dry-run 后运行一次。"
            )
        for name in sorted(missing_output):
            new_column = self.sheet.max_column + 1
            self.sheet.cell(self.header_row, new_column).value = name
            self.headers[name] = new_column
        if missing_output:
            self._save()

    def _save(self) -> None:
        """Write a complete workbook beside the original, then atomically replace it."""

        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                prefix=f".{self.path.stem}.",
                suffix=self.path.suffix,
                dir=self.path.parent,
                delete=False,
            ) as temporary_file:
                temporary_path = Path(temporary_file.name)
            self.workbook.save(temporary_path)
            os.replace(temporary_path, self.path)
            temporary_path = None
        finally:
            if temporary_path and temporary_path.exists():
                temporary_path.unlink()

    def _read_row_values(self, row_number: int) -> dict[str, Any]:
        columns = list(dict.fromkeys(self.key_columns + self.input_columns + list(self.where_equals)))
        values = {name: self.sheet.cell(row_number, self.headers[name]).value for name in columns}
        values["_excel_row"] = row_number
        return values

    def _eligible_status(self, status: Any) -> bool:
        values = list(self.queue.pending_values)
        if self.retry_running and self.queue.running_value not in values:
            values.append(self.queue.running_value)
        return status in values

    def _matches_filter(self, values: dict[str, Any]) -> bool:
        return all(values.get(column) == expected for column, expected in self.where_equals.items())

    def claim_next(self) -> QueueRecord | None:
        for row_number in range(self.header_row + 1, self.sheet.max_row + 1):
            status = self.sheet.cell(row_number, self.headers[self.queue.status_column]).value
            if not self._eligible_status(status):
                continue
            values = self._read_row_values(row_number)
            if not self._matches_filter(values):
                continue
            key = {column: values[column] for column in self.key_columns}
            if any(value is None for value in key.values()):
                raise QueueError(f"Excel 第 {row_number} 行 key_columns 不能为 NULL。")
            self.sheet.cell(row_number, self.headers[self.queue.status_column]).value = self.queue.running_value
            if self.queue.run_id_column:
                self.sheet.cell(row_number, self.headers[self.queue.run_id_column]).value = self.run_id
            self._save()
            return QueueRecord(key=key, values=values, locator=row_number)
        return None

    def _assert_owned(self, record: QueueRecord) -> int:
        if record.locator is None:
            raise QueueError("Excel 记录缺少行号。")
        row_number = record.locator
        status = self.sheet.cell(row_number, self.headers[self.queue.status_column]).value
        if status != self.queue.running_value:
            raise QueueError(f"Excel 第 {row_number} 行不再属于当前运行：status={status!r}")
        if self.queue.run_id_column:
            run_id = self.sheet.cell(row_number, self.headers[self.queue.run_id_column]).value
            if run_id != self.run_id:
                raise QueueError(f"Excel 第 {row_number} 行不再属于当前运行。")
        return row_number

    def _write_owned(self, record: QueueRecord, updates: dict[str, Any]) -> None:
        row_number = self._assert_owned(record)
        for column, value in updates.items():
            self.sheet.cell(row_number, self.headers[column]).value = persist_value(value)
        self._save()

    def complete(self, record: QueueRecord, final_json: dict[str, Any]) -> None:
        updates: dict[str, Any] = {self.queue.status_column: self.queue.done_value}
        if self.queue.error_column:
            updates[self.queue.error_column] = None
        if self.queue.completed_at_column:
            updates[self.queue.completed_at_column] = now_utc()
        if self.result.json_column:
            updates[self.result.json_column] = json_text(final_json)
        for json_path, column in self.result.field_mapping.items():
            updates[column] = get_json_path(final_json, json_path)
        self._write_owned(record, updates)

    def fail(self, record: QueueRecord, error: str) -> None:
        updates: dict[str, Any] = {self.queue.status_column: self.queue.error_value}
        if self.queue.error_column:
            updates[self.queue.error_column] = error[:5000]
        if self.queue.completed_at_column:
            updates[self.queue.completed_at_column] = now_utc()
        self._write_owned(record, updates)

    def pending_count(self) -> int:
        count = 0
        for row_number in range(self.header_row + 1, self.sheet.max_row + 1):
            status = self.sheet.cell(row_number, self.headers[self.queue.status_column]).value
            if not self._eligible_status(status):
                continue
            if self._matches_filter(self._read_row_values(row_number)):
                count += 1
        return count

    def close(self) -> None:
        self.workbook.close()


def build_store(
    config: dict[str, Any],
    config_path: Path,
    queue: QueueSettings,
    result: ResultSettings,
    *,
    retry_running: bool,
    run_id: str,
    dry_run: bool,
) -> SqliteQueueStore | ExcelQueueStore:
    source = required_object(config, "source")
    source = dict(source)
    source["path"] = str(resolve_config_path(config_path, required_string(source, "path")))
    source_type = required_string(source, "type").lower()
    if source_type == "sqlite":
        return SqliteQueueStore(
            source,
            queue,
            result,
            retry_running=retry_running,
            run_id=run_id,
            dry_run=dry_run,
        )
    if source_type == "excel":
        return ExcelQueueStore(
            source,
            queue,
            result,
            retry_running=retry_running,
            run_id=run_id,
            dry_run=dry_run,
        )
    raise QueueError("source.type 目前只支持 sqlite 或 excel。")


def prompt_paths(config: dict[str, Any], config_path: Path) -> tuple[list[Path], Path]:
    prompts = required_object(config, "prompts")
    legacy_system_file = prompts.get("system_file")
    system_files = prompts.get("system_files")
    if legacy_system_file is not None and system_files is not None:
        raise QueueError("prompts.system_file 和 prompts.system_files 只能使用一个。")
    if system_files is not None:
        if not isinstance(system_files, list) or not system_files or any(
            not isinstance(item, str) or not item.strip() for item in system_files
        ):
            raise QueueError("prompts.system_files 必须是按顺序排列的非空字符串数组。")
        configured_system_files = [item.strip() for item in system_files]
    else:
        configured_system_files = [required_string(prompts, "system_file")]
    system_paths = [resolve_config_path(config_path, item) for item in configured_system_files]
    user_path = resolve_config_path(config_path, required_string(prompts, "user_template_file"))
    for system_path in system_paths:
        if not system_path.exists():
            raise QueueError(f"找不到 system prompt/context 文件：{system_path}")
    if not user_path.exists():
        raise QueueError(f"找不到 user prompt 模板：{user_path}")
    return system_paths, user_path


def agent_options(config: dict[str, Any]) -> tuple[str, str, int, int, int, str]:
    agent = config.get("agent", {})
    if not isinstance(agent, dict):
        raise QueueError("agent 必须是 object。")
    model = str(agent.get("model", "deepseek-v4-flash"))
    endpoint = str(agent.get("endpoint", "https://opencode.ai/zen/go/v1/chat/completions"))
    max_tool_rounds = int(agent.get("max_tool_rounds", 8))
    timeout_seconds = int(agent.get("timeout_seconds", 90))
    max_output_tokens = int(agent.get("max_output_tokens", 8_000))
    reasoning_effort = str(agent.get("reasoning_effort", "max"))
    if max_tool_rounds < 0 or timeout_seconds < 1 or max_output_tokens < 1:
        raise QueueError(
            "agent.max_tool_rounds、agent.timeout_seconds 和 agent.max_output_tokens 必须有效。"
        )
    if reasoning_effort not in {"low", "high", "max"}:
        raise QueueError("agent.reasoning_effort 只能是 low、high 或 max。")
    return model, endpoint, max_tool_rounds, timeout_seconds, max_output_tokens, reasoning_effort


def config_max_records(config: dict[str, Any]) -> int:
    execution = config.get("execution", {})
    if not isinstance(execution, dict):
        raise QueueError("execution 必须是 object。")
    value = int(execution.get("max_records", 0))
    if value < 0:
        raise QueueError("execution.max_records 必须大于等于 0。")
    return value


def short_key(record: QueueRecord) -> str:
    return json.dumps(record.key, ensure_ascii=False, default=str)


def split_worker_quotas(maximum: int, workers: int) -> list[int]:
    """Split a global record limit without multiplying it by worker count."""

    if maximum == 0:
        return [0] * workers
    active_workers = min(maximum, workers)
    base, extra = divmod(maximum, active_workers)
    return [base + (1 if index < extra else 0) for index in range(active_workers)]


def run_worker_processes(
    *,
    config_path: Path,
    workers: int,
    maximum: int,
) -> int:
    """Launch isolated queue processes against the same WAL database."""

    quotas = split_worker_quotas(maximum, workers)
    processes: list[subprocess.Popen[bytes]] = []
    script_path = Path(__file__).resolve()
    print(
        f"starting workers={len(quotas)} global_max_records={maximum or 'unlimited'}",
        flush=True,
    )
    for quota in quotas:
        command = [
            sys.executable,
            str(script_path),
            "--config",
            str(config_path),
            "--workers",
            "1",
            "--max-records",
            str(quota),
        ]
        processes.append(subprocess.Popen(command))
    try:
        exit_codes = [process.wait() for process in processes]
    except KeyboardInterrupt:
        print("interrupt received; terminating worker processes", file=sys.stderr, flush=True)
        for process in processes:
            if process.poll() is None:
                process.terminate()
        for process in processes:
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
        return 130
    failures = sum(code != 0 for code in exit_codes)
    print(
        f"workers finished total={len(exit_codes)} failed={failures} exit_codes={exit_codes}",
        flush=True,
    )
    return 0 if failures == 0 else 2


def main() -> int:
    parser = argparse.ArgumentParser(description="按行读取、执行、写回的无状态 OpenCode 队列 Agent")
    parser.add_argument("--config", type=Path, required=True, help="JSON 队列配置文件")
    parser.add_argument("--max-records", type=int, help="覆盖 execution.max_records；0 表示直到队列为空")
    parser.add_argument("--workers", type=int, default=1, help="SQLite 并行 Worker 进程数，默认 1")
    parser.add_argument(
        "--retry-running",
        action="store_true",
        help="把上次中断留下的 running 记录也当作待处理记录重新领取",
    )
    parser.add_argument("--dry-run", action="store_true", help="只校验配置并显示待处理数，不调用模型、不写记录")
    parser.add_argument("--stop-on-error", action="store_true", help="某一行失败后标为 error 并停止")
    args = parser.parse_args()
    if args.max_records is not None and args.max_records < 0:
        raise SystemExit("--max-records 必须大于等于 0。")
    if args.workers < 1:
        raise SystemExit("--workers 必须大于等于 1。")

    try:
        config_path = args.config.expanduser().resolve()
        config = load_json_object(config_path)
        queue = parse_queue_settings(config)
        result = parse_result_settings(config)
        source = required_object(config, "source")
        validate_column_roles(source, queue, result)
        system_paths, user_template_path = prompt_paths(config, config_path)
        system_prompt = read_system_prompt_files(system_paths)
        user_template = user_template_path.read_text(encoding="utf-8")
        allowed_columns = set(parse_key_columns(source)) | set(
            require_string_list(source.get("input_columns"), "source.input_columns")
        ) | {"_excel_row"}
        validate_template(user_template, allowed_columns)
        (
            model,
            endpoint,
            max_tool_rounds,
            timeout_seconds,
            max_output_tokens,
            reasoning_effort,
        ) = agent_options(config)
        maximum = args.max_records if args.max_records is not None else config_max_records(config)
        run_id = f"queue_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:8]}"
        store = build_store(
            config,
            config_path,
            queue,
            result,
            retry_running=args.retry_running,
            run_id=run_id,
            dry_run=args.dry_run,
        )
    except (AgentError, QueueError) as exc:
        raise SystemExit(str(exc)) from exc

    try:
        pending = store.pending_count()
        print(f"run_id={run_id} pending={pending} source={type(store).__name__}")
        if args.dry_run:
            return 0
        if args.workers > 1:
            if not isinstance(store, SqliteQueueStore):
                raise QueueError("--workers > 1 只支持 SQLite；Excel 文件不能由多个进程同时写入。")
            if args.retry_running:
                raise QueueError(
                    "--retry-running 不能与 --workers > 1 同时使用。请确认没有其他 Worker 运行后，"
                    "先用单 Worker 恢复中断行，再正常并行。"
                )
            if args.stop_on_error:
                raise QueueError("--stop-on-error 不能与 --workers > 1 同时使用。")
            store.close()
            store = None
            return run_worker_processes(
                config_path=config_path,
                workers=args.workers,
                maximum=maximum,
            )
        api_key = load_opencode_go_key()
        completed = 0
        failed = 0
        processed = 0
        while maximum == 0 or processed < maximum:
            record = store.claim_next()
            if record is None:
                break
            processed += 1
            print(f"[{processed}] running key={short_key(record)}", flush=True)
            try:
                user_prompt = render_user_prompt(user_template, record.values)
                final_json = run_task(
                    system_prompt,
                    user_prompt,
                    api_key=api_key,
                    endpoint=endpoint,
                    model=model,
                    max_tool_rounds=max_tool_rounds,
                    timeout_seconds=timeout_seconds,
                    max_output_tokens=max_output_tokens,
                    reasoning_effort=reasoning_effort,
                )
                store.complete(record, final_json)
                completed += 1
                print(f"[{processed}] done key={short_key(record)}", flush=True)
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
                try:
                    store.fail(record, error)
                except Exception as persistence_exc:
                    raise QueueError(
                        f"记录 {short_key(record)} 执行失败，且无法写回 error：{persistence_exc}"
                    ) from persistence_exc
                failed += 1
                print(f"[{processed}] error key={short_key(record)}: {error}", file=sys.stderr, flush=True)
                if args.stop_on_error:
                    break
        print(
            f"finished run_id={run_id} processed={processed} done={completed} error={failed} "
            f"remaining={store.pending_count()}",
            flush=True,
        )
        return 0 if failed == 0 else 2
    except (AgentError, QueueError) as exc:
        raise SystemExit(str(exc)) from exc
    finally:
        if store is not None:
            store.close()


if __name__ == "__main__":
    sys.exit(main())
