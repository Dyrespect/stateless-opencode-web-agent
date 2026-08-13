from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock, patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from run_agent import (  # noqa: E402
    ExaRateLimitError,
    compose_system_prompt,
    read_system_prompt_files,
    run_task,
)
from run_queue import (  # noqa: E402
    ExcelQueueStore,
    QueueError,
    QueueSettings,
    ResultSettings,
    SqliteQueueStore,
    render_user_prompt,
    run_with_retries,
    split_worker_quotas,
    validate_result_mapping,
    validate_task_output,
    validate_column_roles,
)


QUEUE = QueueSettings(
    status_column="review_status",
    pending_values=(None, "pending"),
    running_value="running",
    done_value="done",
    error_value="error",
    error_column="review_error",
    run_id_column="review_run_id",
    completed_at_column="review_completed_at",
)

RESULT = ResultSettings(
    json_column="review_json",
    field_mapping={
        "decision": "review_decision",
        "confidence": "review_confidence",
        "evidence": "review_evidence_json",
    },
)

SOURCE_FIELDS = ["pmid", "doi", "title", "abstract"]


def source_for(path: Path) -> dict[str, object]:
    return {
        "path": str(path),
        "table": "articles",
        "key_columns": ["pmid"],
        "input_columns": SOURCE_FIELDS,
        "where_sql": "candidate_route = ?",
        "where_params": ["core"],
        "order_by": [{"column": "pmid", "direction": "ASC"}],
        "create_missing_columns": True,
    }


class SqliteQueueStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "records.sqlite"
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                CREATE TABLE articles (
                    pmid TEXT PRIMARY KEY,
                    doi TEXT,
                    title TEXT,
                    abstract TEXT,
                    candidate_route TEXT
                )
                """
            )
            conn.executemany(
                "INSERT INTO articles VALUES (?, ?, ?, ?, ?)",
                [
                    ("100", "10.1000/a", "First", "First abstract", "core"),
                    ("200", "10.1000/b", "Second", "Second abstract", "core"),
                    ("300", "10.1000/c", "Other", "Other abstract", "other"),
                ],
            )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def make_store(self, *, retry_running: bool = False, dry_run: bool = False) -> SqliteQueueStore:
        return SqliteQueueStore(
            source_for(self.db_path),
            QUEUE,
            RESULT,
            retry_running=retry_running,
            run_id="test-run",
            dry_run=dry_run,
        )

    def test_claim_complete_then_fail_writes_one_record_at_a_time(self) -> None:
        store = self.make_store()
        try:
            first = store.claim_next()
            self.assertIsNotNone(first)
            assert first is not None
            self.assertEqual(first.key, {"pmid": "100"})
            self.assertEqual(first.values["title"], "First")

            with sqlite3.connect(self.db_path) as conn:
                status, run_id = conn.execute(
                    "SELECT review_status, review_run_id FROM articles WHERE pmid = '100'"
                ).fetchone()
            self.assertEqual((status, run_id), ("running", "test-run"))

            result = {
                "decision": "retain",
                "confidence": "high",
                "evidence": [{"url": "https://example.test", "quote": "proof"}],
            }
            store.complete(first, result)

            second = store.claim_next()
            self.assertIsNotNone(second)
            assert second is not None
            self.assertEqual(second.key, {"pmid": "200"})
            store.fail(second, "simulated failure")
            self.assertEqual(store.pending_count(), 0)
        finally:
            store.close()

        with sqlite3.connect(self.db_path) as conn:
            first_row = conn.execute(
                """
                SELECT review_status, review_decision, review_confidence,
                       review_evidence_json, review_json, review_error
                FROM articles WHERE pmid = '100'
                """
            ).fetchone()
            second_row = conn.execute(
                "SELECT review_status, review_error FROM articles WHERE pmid = '200'"
            ).fetchone()
            untouched = conn.execute(
                "SELECT review_status FROM articles WHERE pmid = '300'"
            ).fetchone()
        self.assertEqual(first_row[0:3], ("done", "retain", "high"))
        self.assertEqual(json.loads(first_row[3])[0]["quote"], "proof")
        self.assertEqual(json.loads(first_row[4])["decision"], "retain")
        self.assertIsNone(first_row[5])
        self.assertEqual(second_row, ("error", "simulated failure"))
        self.assertIsNone(untouched[0])

    def test_retry_running_can_reclaim_interrupted_record(self) -> None:
        store = self.make_store()
        try:
            record = store.claim_next()
            self.assertIsNotNone(record)
        finally:
            store.close()

        retry_store = self.make_store(retry_running=True)
        try:
            reclaimed = retry_store.claim_next()
            self.assertIsNotNone(reclaimed)
            assert reclaimed is not None
            self.assertEqual(reclaimed.key, {"pmid": "100"})
        finally:
            retry_store.close()

    def test_dry_run_refuses_to_add_missing_columns(self) -> None:
        with self.assertRaisesRegex(QueueError, "dry-run"):
            self.make_store(dry_run=True)

    def test_multiple_wal_connections_claim_different_rows(self) -> None:
        first_store = self.make_store()
        second_store = SqliteQueueStore(
            source_for(self.db_path),
            QUEUE,
            RESULT,
            retry_running=False,
            run_id="second-run",
            dry_run=False,
        )
        try:
            journal_mode = first_store.conn.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(str(journal_mode).lower(), "wal")
            first = first_store.claim_next()
            second = second_store.claim_next()
            assert first is not None and second is not None
            self.assertEqual(first.key, {"pmid": "100"})
            self.assertEqual(second.key, {"pmid": "200"})
        finally:
            first_store.close()
            second_store.close()

    def test_worker_quotas_preserve_global_limit(self) -> None:
        self.assertEqual(split_worker_quotas(0, 4), [0, 0, 0, 0])
        self.assertEqual(split_worker_quotas(10, 4), [3, 3, 2, 2])
        self.assertEqual(split_worker_quotas(2, 10), [1, 1])

    def test_concurrent_connections_claim_each_record_once(self) -> None:
        with sqlite3.connect(self.db_path) as conn:
            conn.executemany(
                "INSERT INTO articles VALUES (?, ?, ?, ?, ?)",
                [
                    (str(number), f"10.1000/{number}", f"Title {number}", "A", "core")
                    for number in range(400, 420)
                ],
            )

        def claim(run_number: int) -> str | None:
            store = SqliteQueueStore(
                source_for(self.db_path),
                QUEUE,
                RESULT,
                retry_running=False,
                run_id=f"parallel-{run_number}",
                dry_run=False,
            )
            try:
                record = store.claim_next()
                return None if record is None else str(record.key["pmid"])
            finally:
                store.close()

        with ThreadPoolExecutor(max_workers=8) as executor:
            claimed = list(executor.map(claim, range(8)))
        self.assertEqual(len(claimed), 8)
        self.assertNotIn(None, claimed)
        self.assertEqual(len(set(claimed)), 8)


class PromptTests(unittest.TestCase):
    def test_system_and_user_prompts_are_separate(self) -> None:
        system = compose_system_prompt("固定目标：核验研究。")
        self.assertIn("固定目标：核验研究。", system)
        self.assertIn("只输出一个合法 JSON", system)
        rendered = render_user_prompt(
            "PMID={{pmid}}; row={{row_json}}; evidence={{json:evidence}}",
            {"pmid": "123", "evidence": ["a", "b"]},
        )
        self.assertIn("PMID=123", rendered)
        self.assertIn('"pmid": "123"', rendered)
        self.assertIn('["a", "b"]', rendered)

    def test_template_supports_real_chinese_column_names(self) -> None:
        rendered = render_user_prompt(
            "题名={{ 文献题名 }}；作者={{json: 作者列表}}",
            {"文献题名": "示例研究", "作者列表": ["甲", "乙"]},
        )
        self.assertEqual(rendered, '题名=示例研究；作者=["甲", "乙"]')

    def test_ordered_context_package_becomes_one_stable_system_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            first = Path(directory) / "01_task.md"
            second = Path(directory) / "02_rules.md"
            first.write_text("固定任务", encoding="utf-8")
            second.write_text("固定规则", encoding="utf-8")
            combined = read_system_prompt_files([first, second])
        self.assertLess(combined.index("固定任务"), combined.index("固定规则"))
        self.assertIn("01_task.md", combined)
        self.assertIn("02_rules.md", combined)
        self.assertIn("只输出一个合法 JSON", combined)

    def test_result_fields_cannot_overwrite_control_or_key_columns(self) -> None:
        unsafe_result = ResultSettings(
            json_column="review_status",
            field_mapping={},
        )
        with self.assertRaisesRegex(QueueError, "队列控制列"):
            validate_column_roles(
                {"key_columns": ["pmid"]},
                QUEUE,
                unsafe_result,
            )

    def test_schema_failure_retries_with_error_context(self) -> None:
        schema = {
            "type": "object",
            "required": ["decision"],
            "properties": {"decision": {"type": "string", "enum": ["keep", "drop"]}},
            "additionalProperties": False,
        }
        prompts: list[str] = []

        def operation(prompt: str) -> dict[str, object]:
            prompts.append(prompt)
            output = {"decision": "maybe"} if len(prompts) == 1 else {"decision": "keep"}
            validate_task_output(output, schema)
            return output

        result = run_with_retries("record=1", 2, operation)

        self.assertEqual(result, {"decision": "keep"})
        self.assertEqual(len(prompts), 2)
        self.assertIn("previous attempt failed", prompts[1])

    def test_schema_ignores_agent_metadata(self) -> None:
        schema = {
            "type": "object",
            "required": ["decision"],
            "properties": {"decision": {"type": "string"}},
            "additionalProperties": False,
        }
        validate_task_output({"decision": "keep", "_agent_meta": {"model_turns": 1}}, schema)

    def test_missing_result_mapping_is_rejected_before_persistence(self) -> None:
        with self.assertRaisesRegex(QueueError, "confidence"):
            validate_result_mapping({"decision": "keep"}, RESULT)


class StatelessToolRoutingTests(unittest.TestCase):
    @patch("run_agent.ExaMcpClient")
    @patch("run_agent.direct_fetch_url")
    @patch("run_agent.call_model")
    def test_direct_only_route_never_initializes_exa(
        self,
        call_model: MagicMock,
        direct_fetch: MagicMock,
        exa_client: MagicMock,
    ) -> None:
        call_model.side_effect = [
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "direct-1",
                                    "type": "function",
                                    "function": {
                                        "name": "direct_fetch_url",
                                        "arguments": '{"url":"https://example.com"}',
                                    },
                                }
                            ],
                        }
                    }
                ]
            },
            {
                "choices": [{"message": {"role": "assistant", "content": '{"decision":"done"}'}}],
                "usage": {
                    "prompt_tokens": 101,
                    "completion_tokens": 9,
                    "prompt_cache_hit_tokens": 96,
                    "prompt_cache_miss_tokens": 5,
                },
            },
        ]
        direct_fetch.return_value = {
            "ok": True,
            "url": "https://example.com",
            "content": "evidence",
        }

        result = run_task(
            "system",
            "user",
            api_key="test",
            endpoint="https://model.example/v1/chat/completions",
            model="deepseek-v4-flash",
            max_tool_rounds=3,
            timeout_seconds=10,
        )

        self.assertEqual(result["decision"], "done")
        self.assertEqual(result["_agent_meta"]["retrieval_route"], "direct_only")
        self.assertEqual(result["_agent_meta"]["direct_fetch_calls"], 1)
        self.assertEqual(result["_agent_meta"]["exa_search_calls"], 0)
        self.assertEqual(result["_agent_meta"]["prompt_cache_hit_tokens"], 96)
        self.assertEqual(result["_agent_meta"]["prompt_cache_miss_tokens"], 5)
        exa_client.assert_not_called()

    @patch("run_agent.call_model")
    def test_optional_reasoning_effort_is_omitted_for_compatible_apis(
        self,
        call_model: MagicMock,
    ) -> None:
        call_model.return_value = {
            "choices": [{"message": {"role": "assistant", "content": '{"decision":"done"}'}}]
        }

        run_task(
            "system",
            "user",
            api_key="test",
            endpoint="https://model.example/v1/chat/completions",
            model="compatible-model",
            max_tool_rounds=0,
            timeout_seconds=10,
            reasoning_effort=None,
        )

        payload = call_model.call_args.args[2]
        self.assertNotIn("reasoning_effort", payload)

    @patch("run_agent.ExaMcpClient")
    @patch("run_agent.call_model")
    def test_exa_is_initialized_only_after_model_requests_it(
        self,
        call_model: MagicMock,
        exa_client: MagicMock,
    ) -> None:
        call_model.side_effect = [
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "exa-1",
                                    "type": "function",
                                    "function": {
                                        "name": "web_search_exa",
                                        "arguments": '{"query":"test query","numResults":3}',
                                    },
                                }
                            ],
                        }
                    }
                ]
            },
            {"choices": [{"message": {"role": "assistant", "content": '{"decision":"done"}'}}]},
        ]
        exa_instance = exa_client.return_value
        exa_instance.open.return_value = exa_instance
        exa_instance.call_tool.return_value = {"content": [{"type": "text", "text": "result"}]}

        result = run_task(
            "system",
            "user",
            api_key="test",
            endpoint="https://model.example/v1/chat/completions",
            model="deepseek-v4-flash",
            max_tool_rounds=3,
            timeout_seconds=10,
        )

        self.assertEqual(result["_agent_meta"]["retrieval_route"], "exa_only")
        self.assertEqual(result["_agent_meta"]["exa_search_calls"], 1)
        exa_instance.open.assert_called_once_with()
        exa_instance.call_tool.assert_called_once_with(
            "web_search_exa", {"query": "test query", "numResults": 3}
        )
        exa_instance.close.assert_called_once_with()

    @patch("run_agent.ExaMcpClient")
    @patch("run_agent.call_model")
    def test_exa_rate_limit_is_returned_to_queue_as_error(
        self,
        call_model: MagicMock,
        exa_client: MagicMock,
    ) -> None:
        call_model.return_value = {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "exa-429",
                                "type": "function",
                                "function": {
                                    "name": "web_search_exa",
                                    "arguments": '{"query":"test query"}',
                                },
                            }
                        ],
                    }
                }
            ]
        }
        exa_instance = exa_client.return_value
        exa_instance.open.return_value = exa_instance
        exa_instance.call_tool.side_effect = ExaRateLimitError("Exa MCP HTTP 429")

        with self.assertRaises(ExaRateLimitError):
            run_task(
                "system",
                "user",
                api_key="test",
                endpoint="https://model.example/v1/chat/completions",
                model="deepseek-v4-flash",
                max_tool_rounds=3,
                timeout_seconds=10,
            )

        exa_instance.close.assert_called_once_with()


@unittest.skipUnless(
    __import__("importlib").util.find_spec("openpyxl") is not None,
    "openpyxl is not installed",
)
class ExcelQueueStoreTests(unittest.TestCase):
    def test_claim_and_complete_preserve_one_row_workflow(self) -> None:
        import openpyxl

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "records.xlsx"
            workbook = openpyxl.Workbook()
            sheet = workbook.active
            sheet.title = "Records"
            sheet.append(
                [
                    "PMID",
                    "DOI",
                    "Title",
                    "Abstract",
                    "candidate_route",
                    "review_status",
                    "review_error",
                    "review_run_id",
                    "review_completed_at",
                    "review_json",
                    "review_decision",
                    "review_confidence",
                    "review_evidence_json",
                ]
            )
            sheet.append(["1", "10/a", "First", "A", "core"])
            sheet.append(["2", "10/b", "Second", "B", "other"])
            workbook.save(path)
            workbook.close()

            source = {
                "path": str(path),
                "sheet": "Records",
                "header_row": 1,
                "key_columns": ["PMID"],
                "input_columns": ["PMID", "DOI", "Title", "Abstract"],
                "where_equals": {"candidate_route": "core"},
                "create_missing_columns": False,
            }
            store = ExcelQueueStore(
                source,
                QUEUE,
                RESULT,
                retry_running=False,
                run_id="excel-run",
                dry_run=False,
            )
            try:
                record = store.claim_next()
                self.assertIsNotNone(record)
                assert record is not None
                self.assertEqual(record.key, {"PMID": "1"})
                store.complete(
                    record,
                    {"decision": "retain", "confidence": "medium", "evidence": [{"quote": "x"}]},
                )
            finally:
                store.close()

            workbook = openpyxl.load_workbook(path)
            sheet = workbook["Records"]
            self.assertEqual(sheet["F2"].value, "done")
            self.assertEqual(sheet["K2"].value, "retain")
            self.assertEqual(sheet["L2"].value, "medium")
            self.assertEqual(json.loads(sheet["M2"].value)[0]["quote"], "x")
            self.assertIsNone(sheet["F3"].value)
            workbook.close()


if __name__ == "__main__":
    unittest.main()
