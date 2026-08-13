-- This is an example only. Design separate input, filter, queue and result
-- columns for every real task.
CREATE TABLE records (
    record_id TEXT PRIMARY KEY,
    known_url TEXT,
    title TEXT,
    claim TEXT,
    source_text TEXT,
    task_bucket TEXT NOT NULL,

    agent_status TEXT,
    agent_error TEXT,
    agent_run_id TEXT,
    agent_completed_at TEXT,

    agent_result_json TEXT,
    agent_decision TEXT,
    agent_confidence TEXT,
    agent_reason TEXT,
    agent_evidence_json TEXT,
    agent_retrieval_route TEXT,
    agent_direct_fetch_calls INTEGER,
    agent_exa_search_calls INTEGER,
    agent_exa_fetch_calls INTEGER,
    agent_cache_hit_tokens INTEGER,
    agent_cache_miss_tokens INTEGER
);

CREATE INDEX idx_records_task_queue
ON records(task_bucket, agent_status, record_id);
