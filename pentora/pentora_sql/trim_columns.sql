-- Remove retired ARTEX columns from existing installations.
ALTER TABLE public.findings
    DROP COLUMN IF EXISTS confidence_rationale,
    DROP COLUMN IF EXISTS counterevidence,
    DROP COLUMN IF EXISTS evidence_version,
    DROP COLUMN IF EXISTS poe_level,
    DROP COLUMN IF EXISTS report_evidence_version,
    DROP COLUMN IF EXISTS report_state;

ALTER TABLE public.llm_profiles
    DROP COLUMN IF EXISTS api_key_hint,
    DROP COLUMN IF EXISTS context_window_k,
    DROP COLUMN IF EXISTS custom_headers,
    DROP COLUMN IF EXISTS is_default,
    DROP COLUMN IF EXISTS max_tokens,
    DROP COLUMN IF EXISTS max_tokens_field,
    DROP COLUMN IF EXISTS pool_exclude,
    DROP COLUMN IF EXISTS price_cache_read_per_m,
    DROP COLUMN IF EXISTS price_cache_write_per_m,
    DROP COLUMN IF EXISTS price_input_per_m,
    DROP COLUMN IF EXISTS price_output_per_m,
    DROP COLUMN IF EXISTS priority,
    DROP COLUMN IF EXISTS prompt_cache_key_mode,
    DROP COLUMN IF EXISTS proxy,
    DROP COLUMN IF EXISTS rate_per_minute,
    DROP COLUMN IF EXISTS rate_per_second,
    DROP COLUMN IF EXISTS reasoning_effort,
    DROP COLUMN IF EXISTS retry_connect_attempts,
    DROP COLUMN IF EXISTS retry_connect_interval_ms,
    DROP COLUMN IF EXISTS retry_empty_attempts,
    DROP COLUMN IF EXISTS retry_empty_interval_ms,
    DROP COLUMN IF EXISTS retry_stream_attempts,
    DROP COLUMN IF EXISTS retry_stream_interval_ms,
    DROP COLUMN IF EXISTS session_header_key,
    DROP COLUMN IF EXISTS session_header_mode,
    DROP COLUMN IF EXISTS session_recovery_mode,
    DROP COLUMN IF EXISTS streaming,
    DROP COLUMN IF EXISTS thinking_type,
    DROP COLUMN IF EXISTS user_agent;

ALTER TABLE public.tasks
    DROP COLUMN IF EXISTS archived_at,
    DROP COLUMN IF EXISTS llm_chain_revision,
    DROP COLUMN IF EXISTS target_gate_opt_out;

ALTER TABLE public.tool_usage
    DROP COLUMN IF EXISTS session_id;

ALTER TABLE public.tools
    DROP COLUMN IF EXISTS agents,
    DROP COLUMN IF EXISTS deferred,
    DROP COLUMN IF EXISTS exec,
    DROP COLUMN IF EXISTS kind,
    DROP COLUMN IF EXISTS system;

ALTER TABLE public.traffic_evidence_snapshots
    DROP COLUMN IF EXISTS rewrite_rule_ids,
    DROP COLUMN IF EXISTS rewritten,
    DROP COLUMN IF EXISTS unreferenced_at;

ALTER TABLE public.company_scope
    DROP COLUMN IF EXISTS url;
