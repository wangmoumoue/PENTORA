-- PENTORA MVP baseline, derived in part from ARTEX (see LICENSE and UPSTREAM).

CREATE FUNCTION public.repair_legacy_fact_captures(target_exploration bigint) RETURNS void
    LANGUAGE sql
    AS $_$
    WITH repaired AS (
        UPDATE exploration_nodes
        SET payload = (payload - 'provenance_traffic_id') ||
                jsonb_build_object('source', 'inference', 'provenance', 'unverified',
                    'provenance_note', 'The original capture association did not establish task ownership.') ||
                CASE WHEN (payload->>'confidence') ~* '^[[:space:]]*observed[[:space:]]*$'
                     THEN '{"confidence":"inferred"}'::jsonb ELSE '{}'::jsonb END,
            content_version = content_version + 1
        WHERE (target_exploration IS NULL OR exploration_id = target_exploration)
          AND kind = 'fact' AND jsonb_typeof(payload) = 'object'
          AND (payload->>'provenance' = 'captured_traffic' OR payload ? 'provenance_traffic_id')
        RETURNING exploration_id, id
    ), retired AS (
        -- Cached digest bodies can repeat the old source or confidence. Retire
        -- only affected active digests and release their members for compaction.
        UPDATE exploration_nodes d SET state = 'superseded'
        FROM exploration_edges e JOIN repaired r
          ON r.exploration_id = e.exploration_id AND r.id = e.dst_id
        WHERE e.rel = 'covers' AND e.src_id = d.id AND e.exploration_id = d.exploration_id
          AND d.kind = 'digest' AND d.state = 'active'
        RETURNING d.exploration_id, d.id
    )
    DELETE FROM exploration_edges e USING retired d
    WHERE e.exploration_id = d.exploration_id AND e.src_id = d.id AND e.rel = 'covers';
$_$;

CREATE FUNCTION public.set_updated_at() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN NEW.updated_at = now(); RETURN NEW; END;
$$;

CREATE FUNCTION public.sync_task_asset_links() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    INSERT INTO task_asset_links(task_id, asset_id, source, source_summary)
    SELECT task.id, NEW.id, 'system', 'auto-associated during task execution'
    FROM unnest(NEW.task_ids) AS requested(task_id)
    JOIN tasks task ON task.id=requested.task_id AND task.deleted_at IS NULL
    ON CONFLICT (task_id, asset_id) DO NOTHING;

    DELETE FROM task_asset_links link
    WHERE link.asset_id=NEW.id
      AND NOT (link.task_id=ANY(NEW.task_ids));
    RETURN NEW;
END;
$$;

CREATE FUNCTION public.try_inet(value text) RETURNS inet
    LANGUAGE plpgsql IMMUTABLE STRICT
    AS $$
BEGIN
    RETURN value::inet;
EXCEPTION WHEN others THEN
    RETURN NULL;
END;
$$;

CREATE TABLE public.activity (
    id bigint NOT NULL,
    exploration_id bigint NOT NULL,
    node_id bigint,
    worker text,
    kind text,
    tool text,
    tool_use_id text,
    is_error boolean DEFAULT false NOT NULL,
    summary text,
    detail text,
    metadata jsonb DEFAULT '{}'::jsonb NOT NULL,
    input_tokens integer,
    output_tokens integer,
    cache_read_tokens integer,
    cache_write_tokens integer,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    main_seg integer
);

CREATE SEQUENCE public.activity_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.activity_id_seq OWNED BY public.activity.id;

CREATE TABLE public.activity_outbox (
    id bigint NOT NULL,
    exploration_id bigint NOT NULL,
    payload jsonb NOT NULL,
    last_error text,
    attempts integer DEFAULT 0 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE SEQUENCE public.activity_outbox_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.activity_outbox_id_seq OWNED BY public.activity_outbox.id;

CREATE TABLE public.agent_events (
    id bigint NOT NULL,
    task_id bigint NOT NULL,
    exploration_id bigint,
    run_id bigint,
    kind text NOT NULL,
    payload jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT agent_events_payload_check CHECK ((jsonb_typeof(payload) = 'object'::text))
);

ALTER TABLE public.agent_events ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.agent_events_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.agent_runs (
    id bigint NOT NULL,
    task_id bigint NOT NULL,
    state text NOT NULL,
    max_workers integer DEFAULT 2 NOT NULL,
    max_rounds integer DEFAULT 100 NOT NULL,
    round_no bigint DEFAULT 0 NOT NULL,
    error text DEFAULT ''::text NOT NULL,
    started_at timestamp with time zone DEFAULT now() NOT NULL,
    finished_at timestamp with time zone,
    lease_owner text,
    heartbeat_at timestamp with time zone,
    checkpoint jsonb DEFAULT '{}'::jsonb NOT NULL,
    cancel_reason text,
    CONSTRAINT agent_runs_max_rounds_check CHECK (((max_rounds >= 1) AND (max_rounds <= 1000))),
    CONSTRAINT agent_runs_max_workers_check CHECK (((max_workers >= 1) AND (max_workers <= 8))),
    CONSTRAINT agent_runs_state_check CHECK ((state = ANY (ARRAY['queued'::text, 'running'::text, 'paused'::text, 'stopped'::text, 'done'::text, 'failed'::text, 'interrupted'::text])))
);

ALTER TABLE public.agent_runs ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.agent_runs_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.assets (
    id bigint NOT NULL,
    type text NOT NULL,
    company_id bigint,
    company_source text DEFAULT 'explicit'::text NOT NULL,
    task_ids bigint[] DEFAULT '{}'::bigint[] NOT NULL,
    domain text,
    root_domain text,
    ip text,
    c_segment cidr,
    port integer,
    icp text,
    bound_domains text[] DEFAULT '{}'::text[] NOT NULL,
    open_ports jsonb[] DEFAULT '{}'::jsonb[] NOT NULL,
    record_type text,
    record_value text[],
    bundle_id text,
    app_name text,
    category text,
    app_description text,
    app_icp text,
    url text,
    service_type text,
    service_name text,
    favicon_mmh3 text,
    status_code integer,
    content_length bigint,
    page_title text,
    technologies text[] DEFAULT '{}'::text[] NOT NULL,
    auth jsonb[] DEFAULT '{}'::jsonb[] NOT NULL,
    method text,
    params jsonb[] DEFAULT '{}'::jsonb[] NOT NULL,
    extra jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    last_seen timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT assets_company_source_check CHECK ((company_source = ANY (ARRAY['explicit'::text, 'scope'::text]))),
    CONSTRAINT assets_port_check CHECK (((port >= 1) AND (port <= 65535))),
    CONSTRAINT assets_service_type_check CHECK ((service_type = ANY (ARRAY['http'::text, 'other'::text]))),
    CONSTRAINT assets_type_check CHECK ((type = ANY (ARRAY['root_domain'::text, 'ip'::text, 'subdomain'::text, 'app'::text, 'service'::text, 'endpoint'::text])))
);

CREATE SEQUENCE public.assets_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.assets_id_seq OWNED BY public.assets.id;

CREATE TABLE public.companies (
    id bigint NOT NULL,
    name text NOT NULL,
    nkey text NOT NULL,
    logo text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE SEQUENCE public.companies_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.companies_id_seq OWNED BY public.companies.id;

CREATE TABLE public.company_scope (
    id bigint NOT NULL,
    company_id bigint NOT NULL,
    kind text NOT NULL,
    domain text,
    net cidr,
    value text,
    raw text NOT NULL,
    reason text,
    approved_by_operator boolean DEFAULT false NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_company_scope_payload CHECK ((((kind = 'domain'::text) AND (domain IS NOT NULL) AND (net IS NULL) AND (value IS NULL)) OR ((kind = ANY (ARRAY['ip'::text, 'cidr'::text])) AND (domain IS NULL) AND (net IS NOT NULL) AND (value IS NULL)) OR ((kind = ANY (ARRAY['icp'::text, 'keyword'::text])) AND (domain IS NULL) AND (net IS NULL) AND (value IS NOT NULL)))),
    CONSTRAINT company_scope_kind_check CHECK ((kind = ANY (ARRAY['domain'::text, 'ip'::text, 'cidr'::text, 'icp'::text, 'keyword'::text])))
);

CREATE SEQUENCE public.company_scope_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.company_scope_id_seq OWNED BY public.company_scope.id;

CREATE TABLE public.coverage_ledger (
    id bigint NOT NULL,
    task_id bigint NOT NULL,
    surface text NOT NULL,
    risk_area text NOT NULL,
    outcome text NOT NULL,
    evidence text DEFAULT ''::text NOT NULL,
    reason text DEFAULT ''::text NOT NULL,
    worker text DEFAULT ''::text NOT NULL,
    intent_id bigint,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT coverage_ledger_outcome_check CHECK ((outcome = ANY (ARRAY['reported'::text, 'no_issue_found'::text, 'ruled_out'::text, 'not_applicable'::text, 'needs_follow_up'::text])))
);

CREATE SEQUENCE public.coverage_ledger_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.coverage_ledger_id_seq OWNED BY public.coverage_ledger.id;

CREATE TABLE public.evidence_reviews (
    id bigint NOT NULL,
    task_id bigint NOT NULL,
    snapshot_id text NOT NULL,
    decision text NOT NULL,
    reason text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT evidence_reviews_decision_check CHECK ((decision = ANY (ARRAY['accepted'::text, 'needs_changes'::text]))),
    CONSTRAINT evidence_reviews_reason_check CHECK ((length(btrim(reason)) > 0))
);

ALTER TABLE public.evidence_reviews ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.evidence_reviews_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.exploration_anchors (
    node_id bigint NOT NULL,
    asset_id bigint NOT NULL
);

CREATE TABLE public.exploration_edges (
    exploration_id bigint NOT NULL,
    src_id bigint NOT NULL,
    dst_id bigint NOT NULL,
    rel text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_edge_noself CHECK ((src_id <> dst_id)),
    CONSTRAINT ck_edge_rel CHECK ((rel = ANY (ARRAY['spawns'::text, 'derived_from'::text, 'yields'::text, 'proves'::text, 'covers'::text])))
);

CREATE TABLE public.exploration_nodes (
    id bigint NOT NULL,
    exploration_id bigint NOT NULL,
    kind text NOT NULL,
    payload jsonb DEFAULT '{}'::jsonb NOT NULL,
    priority integer DEFAULT 0 NOT NULL,
    state text DEFAULT 'open'::text NOT NULL,
    origin text,
    owner text,
    blocked_reason text,
    delete_reason text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    completed_at timestamp with time zone,
    content_version integer DEFAULT 0 NOT NULL,
    cold_since_round bigint,
    last_heartbeat_at timestamp with time zone,
    unclaim_token text,
    CONSTRAINT ck_node_kind CHECK ((kind = ANY (ARRAY['begin'::text, 'goal'::text, 'intent'::text, 'fact'::text, 'finding'::text, 'hint'::text, 'digest'::text]))),
    CONSTRAINT ck_node_state CHECK ((((kind = 'begin'::text) AND (state = 'open'::text)) OR ((kind = 'intent'::text) AND (state = ANY (ARRAY['open'::text, 'running'::text, 'paused'::text, 'done'::text, 'blocked'::text, 'exhausted'::text, 'stopped'::text, 'deleted'::text]))) OR ((kind = 'goal'::text) AND (state = ANY (ARRAY['open'::text, 'met'::text, 'abandoned'::text]))) OR ((kind = 'fact'::text) AND (state = ANY (ARRAY['confirmed'::text, 'dismissed'::text, 'origin'::text]))) OR ((kind = 'finding'::text) AND (state = ANY (ARRAY['candidate'::text, 'confirmed'::text, 'dismissed'::text]))) OR ((kind = 'hint'::text) AND (state = ANY (ARRAY['active'::text, 'consumed'::text]))) OR ((kind = 'digest'::text) AND (state = ANY (ARRAY['active'::text, 'superseded'::text])))))
);

CREATE SEQUENCE public.exploration_nodes_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.exploration_nodes_id_seq OWNED BY public.exploration_nodes.id;

CREATE TABLE public.explorations (
    id bigint NOT NULL,
    description text,
    goal text NOT NULL,
    status text DEFAULT 'open'::text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    round_no bigint DEFAULT 0 NOT NULL,
    CONSTRAINT explorations_status_check CHECK ((status = ANY (ARRAY['open'::text, 'achieved'::text, 'failed'::text])))
);

CREATE SEQUENCE public.explorations_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.explorations_id_seq OWNED BY public.explorations.id;

CREATE TABLE public.finding_retests (
    id bigint NOT NULL,
    finding_id bigint NOT NULL,
    status text DEFAULT 'pending'::text NOT NULL,
    verdict text DEFAULT ''::text NOT NULL,
    notes text DEFAULT ''::text NOT NULL,
    snapshot jsonb NOT NULL,
    summary text DEFAULT ''::text NOT NULL,
    evidence text DEFAULT ''::text NOT NULL,
    error text DEFAULT ''::text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    started_at timestamp with time zone,
    finished_at timestamp with time zone,
    CONSTRAINT finding_retests_status_check CHECK ((status = ANY (ARRAY['pending'::text, 'running'::text, 'completed'::text, 'failed'::text, 'stopped'::text]))),
    CONSTRAINT finding_retests_verdict_check CHECK ((verdict = ANY (ARRAY[''::text, 'reproduced'::text, 'fixed'::text, 'inconclusive'::text])))
);

CREATE SEQUENCE public.finding_retests_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.finding_retests_id_seq OWNED BY public.finding_retests.id;

CREATE TABLE public.finding_traffic_bindings (
    id bigint NOT NULL,
    finding_id bigint NOT NULL,
    snapshot_id text NOT NULL,
    role text DEFAULT 'supporting'::text NOT NULL,
    note text DEFAULT ''::text NOT NULL,
    "position" integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE SEQUENCE public.finding_traffic_bindings_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.finding_traffic_bindings_id_seq OWNED BY public.finding_traffic_bindings.id;

CREATE TABLE public.findings (
    id bigint NOT NULL,
    task_id bigint,
    node_id bigint,
    vulnclass text DEFAULT ''::text NOT NULL,
    name text DEFAULT ''::text NOT NULL,
    severity text DEFAULT ''::text NOT NULL,
    summary text DEFAULT ''::text NOT NULL,
    evidence text DEFAULT ''::text NOT NULL,
    worker text DEFAULT ''::text NOT NULL,
    asset_ids jsonb DEFAULT '[]'::jsonb NOT NULL,
    status text DEFAULT 'pending'::text NOT NULL,
    report text DEFAULT ''::text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    verification_status text DEFAULT 'unverified'::text NOT NULL,
    verification_note text DEFAULT ''::text NOT NULL,
    confidence double precision DEFAULT 0 NOT NULL,
    trigger text DEFAULT ''::text NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE SEQUENCE public.findings_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.findings_id_seq OWNED BY public.findings.id;

CREATE TABLE public.llm_profiles (
    id bigint NOT NULL,
    name text NOT NULL,
    format text NOT NULL,
    base_url text,
    model text NOT NULL,
    api_key text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT llm_profiles_format_check CHECK ((format = ANY (ARRAY['openai'::text, 'anthropic'::text, 'openai-responses'::text, 'ollama'::text, 'bedrock-gateway'::text])))
);

CREATE SEQUENCE public.llm_profiles_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.llm_profiles_id_seq OWNED BY public.llm_profiles.id;

CREATE TABLE public.main_sessions (
    exploration_id bigint NOT NULL,
    seq integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.planner_progress (
    exploration_id bigint NOT NULL,
    state text NOT NULL,
    reason text NOT NULL,
    fingerprint text NOT NULL,
    failures integer DEFAULT 0 NOT NULL,
    next_check_at timestamp with time zone,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT planner_progress_state_check CHECK ((state = ANY (ARRAY['active'::text, 'waiting'::text, 'stalled'::text, 'needs_attention'::text, 'retrying'::text])))
);

CREATE TABLE public.settings (
    key text NOT NULL,
    value text NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.task_asset_links (
    task_id bigint NOT NULL,
    asset_id bigint NOT NULL,
    source text DEFAULT 'system'::text NOT NULL,
    source_summary text DEFAULT ''::text NOT NULL,
    source_node_id bigint,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.task_categories (
    id bigint NOT NULL,
    name text NOT NULL,
    nkey text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE SEQUENCE public.task_categories_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.task_categories_id_seq OWNED BY public.task_categories.id;

CREATE TABLE public.task_constraints (
    id bigint NOT NULL,
    exploration_id bigint NOT NULL,
    kind text NOT NULL,
    text text NOT NULL,
    origin text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT task_constraints_kind_check CHECK ((kind = ANY (ARRAY['allow'::text, 'deny'::text])))
);

CREATE SEQUENCE public.task_constraints_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.task_constraints_id_seq OWNED BY public.task_constraints.id;

CREATE TABLE public.task_environments (
    task_id bigint NOT NULL,
    environment text NOT NULL,
    config jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT task_environments_config_check CHECK ((jsonb_typeof(config) = 'object'::text)),
    CONSTRAINT task_environments_environment_check CHECK ((length(btrim(environment)) > 0))
);

CREATE TABLE public.task_evidence_snapshots (
    task_id bigint NOT NULL,
    snapshot_id text NOT NULL
);

CREATE TABLE public.task_llm_profiles (
    task_id bigint NOT NULL,
    profile_id bigint NOT NULL,
    "position" integer NOT NULL,
    status text DEFAULT 'ready'::text NOT NULL,
    last_error text,
    exhausted_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT task_llm_profiles_position_check CHECK (("position" >= 0)),
    CONSTRAINT task_llm_profiles_status_check CHECK ((status = ANY (ARRAY['ready'::text, 'quota_exhausted'::text])))
);

CREATE TABLE public.task_relations (
    task_id bigint NOT NULL,
    source_task_id bigint NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_task_relation_not_self CHECK ((task_id <> source_task_id))
);

CREATE TABLE public.task_reports (
    id bigint NOT NULL,
    task_id bigint NOT NULL,
    format text DEFAULT 'markdown'::text NOT NULL,
    content text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT task_reports_format_check CHECK ((format = 'markdown'::text))
);

ALTER TABLE public.task_reports ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.task_reports_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.task_scope (
    id bigint NOT NULL,
    task_id bigint NOT NULL,
    kind text NOT NULL,
    company_id bigint,
    domain text,
    net cidr,
    value text,
    source text DEFAULT 'auto'::text NOT NULL,
    reason text,
    expanded boolean DEFAULT false NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    approved_by_operator boolean DEFAULT false NOT NULL,
    CONSTRAINT task_scope_kind_check CHECK ((kind = ANY (ARRAY['company'::text, 'root_domain'::text, 'subdomain'::text, 'ip'::text, 'cidr'::text, 'icp'::text, 'keyword'::text]))),
    CONSTRAINT task_scope_source_check CHECK ((source = ANY (ARRAY['auto'::text, 'agent'::text, 'manual'::text])))
);

CREATE TABLE public.task_scope_egress (
    task_id bigint NOT NULL,
    kind text NOT NULL,
    value text NOT NULL,
    company_id bigint,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT task_scope_egress_kind_check CHECK ((kind = ANY (ARRAY['domain'::text, 'cidr'::text])))
);

CREATE SEQUENCE public.task_scope_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.task_scope_id_seq OWNED BY public.task_scope.id;

CREATE TABLE public.task_target_approvals (
    id bigint NOT NULL,
    task_id bigint NOT NULL,
    asset_id bigint NOT NULL,
    decision text NOT NULL,
    reason text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT task_target_approvals_decision_check CHECK ((decision = ANY (ARRAY['approved'::text, 'rejected'::text]))),
    CONSTRAINT task_target_approvals_reason_check CHECK ((length(btrim(reason)) > 0))
);

ALTER TABLE public.task_target_approvals ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.task_target_approvals_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.tasks (
    id bigint NOT NULL,
    name text DEFAULT ''::text NOT NULL,
    category_id bigint,
    description text NOT NULL,
    goal text NOT NULL,
    exploration_id bigint NOT NULL,
    status text DEFAULT 'created'::text NOT NULL,
    paused boolean DEFAULT false NOT NULL,
    queued boolean DEFAULT false NOT NULL,
    queued_at timestamp with time zone,
    queue_mode text DEFAULT ''::text NOT NULL,
    llm_profile_id bigint,
    active_llm_profile_id bigint,
    llm_rotate boolean DEFAULT false NOT NULL,
    company_id bigint,
    parent_ref text,
    timeout_seconds integer DEFAULT 0 NOT NULL,
    plan_heartbeat_seconds integer DEFAULT 300 NOT NULL,
    plan_quiet_mode boolean DEFAULT true NOT NULL,
    coverage_enabled boolean DEFAULT true NOT NULL,
    pinned_at timestamp with time zone,
    first_run_at timestamp with time zone,
    deadline_at timestamp with time zone,
    deleted_at timestamp with time zone,
    completed_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    target_gate boolean DEFAULT false NOT NULL,
    paused_at timestamp with time zone,
    end_reason text DEFAULT ''::text NOT NULL,
    CONSTRAINT tasks_status_check CHECK ((status = ANY (ARRAY['created'::text, 'running'::text, 'paused'::text, 'done'::text, 'failed'::text, 'timeout'::text])))
);

CREATE SEQUENCE public.tasks_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.tasks_id_seq OWNED BY public.tasks.id;

CREATE TABLE public.tool_usage (
    id bigint NOT NULL,
    ts timestamp with time zone DEFAULT now() NOT NULL,
    tool_key text NOT NULL,
    agent_key text,
    task_id bigint,
    exploration_id bigint,
    intent_id bigint,
    duration_ms integer,
    error text,
    finished_at timestamp with time zone,
    node_id bigint,
    result jsonb,
    started_at timestamp with time zone DEFAULT now() NOT NULL,
    status text DEFAULT 'ok'::text NOT NULL
);

CREATE SEQUENCE public.tool_usage_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.tool_usage_id_seq OWNED BY public.tool_usage.id;

CREATE TABLE public.tools (
    key text NOT NULL,
    description text DEFAULT ''::text NOT NULL,
    schema jsonb DEFAULT '{}'::jsonb NOT NULL,
    enabled boolean DEFAULT true NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    category text DEFAULT ''::text NOT NULL,
    output_schema jsonb DEFAULT '{}'::jsonb NOT NULL
);

CREATE TABLE public.traffic_evidence_snapshots (
    id text NOT NULL,
    source_traffic_id text NOT NULL,
    captured_at bigint NOT NULL,
    url text NOT NULL,
    method text NOT NULL,
    status integer NOT NULL,
    content_type text DEFAULT ''::text NOT NULL,
    req_head text NOT NULL,
    resp_head text NOT NULL,
    req_hash text NOT NULL,
    resp_hash text NOT NULL,
    req_len bigint NOT NULL,
    resp_len bigint NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

ALTER TABLE ONLY public.activity ALTER COLUMN id SET DEFAULT nextval('public.activity_id_seq'::regclass);

ALTER TABLE ONLY public.activity_outbox ALTER COLUMN id SET DEFAULT nextval('public.activity_outbox_id_seq'::regclass);

ALTER TABLE ONLY public.assets ALTER COLUMN id SET DEFAULT nextval('public.assets_id_seq'::regclass);

ALTER TABLE ONLY public.companies ALTER COLUMN id SET DEFAULT nextval('public.companies_id_seq'::regclass);

ALTER TABLE ONLY public.company_scope ALTER COLUMN id SET DEFAULT nextval('public.company_scope_id_seq'::regclass);

ALTER TABLE ONLY public.coverage_ledger ALTER COLUMN id SET DEFAULT nextval('public.coverage_ledger_id_seq'::regclass);

ALTER TABLE ONLY public.exploration_nodes ALTER COLUMN id SET DEFAULT nextval('public.exploration_nodes_id_seq'::regclass);

ALTER TABLE ONLY public.explorations ALTER COLUMN id SET DEFAULT nextval('public.explorations_id_seq'::regclass);

ALTER TABLE ONLY public.finding_retests ALTER COLUMN id SET DEFAULT nextval('public.finding_retests_id_seq'::regclass);

ALTER TABLE ONLY public.finding_traffic_bindings ALTER COLUMN id SET DEFAULT nextval('public.finding_traffic_bindings_id_seq'::regclass);

ALTER TABLE ONLY public.findings ALTER COLUMN id SET DEFAULT nextval('public.findings_id_seq'::regclass);

ALTER TABLE ONLY public.llm_profiles ALTER COLUMN id SET DEFAULT nextval('public.llm_profiles_id_seq'::regclass);

ALTER TABLE ONLY public.task_categories ALTER COLUMN id SET DEFAULT nextval('public.task_categories_id_seq'::regclass);

ALTER TABLE ONLY public.task_constraints ALTER COLUMN id SET DEFAULT nextval('public.task_constraints_id_seq'::regclass);

ALTER TABLE ONLY public.task_scope ALTER COLUMN id SET DEFAULT nextval('public.task_scope_id_seq'::regclass);

ALTER TABLE ONLY public.tasks ALTER COLUMN id SET DEFAULT nextval('public.tasks_id_seq'::regclass);

ALTER TABLE ONLY public.tool_usage ALTER COLUMN id SET DEFAULT nextval('public.tool_usage_id_seq'::regclass);

ALTER TABLE ONLY public.activity_outbox
    ADD CONSTRAINT activity_outbox_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.activity
    ADD CONSTRAINT activity_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.agent_events
    ADD CONSTRAINT agent_events_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.agent_runs
    ADD CONSTRAINT agent_runs_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.assets
    ADD CONSTRAINT assets_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.companies
    ADD CONSTRAINT companies_nkey_key UNIQUE (nkey);

ALTER TABLE ONLY public.companies
    ADD CONSTRAINT companies_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.company_scope
    ADD CONSTRAINT company_scope_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.coverage_ledger
    ADD CONSTRAINT coverage_ledger_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.coverage_ledger
    ADD CONSTRAINT coverage_ledger_task_id_surface_risk_area_key UNIQUE (task_id, surface, risk_area);

ALTER TABLE ONLY public.evidence_reviews
    ADD CONSTRAINT evidence_reviews_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.exploration_anchors
    ADD CONSTRAINT exploration_anchors_pkey PRIMARY KEY (node_id, asset_id);

ALTER TABLE ONLY public.exploration_edges
    ADD CONSTRAINT exploration_edges_pkey PRIMARY KEY (exploration_id, src_id, rel, dst_id);

ALTER TABLE ONLY public.exploration_nodes
    ADD CONSTRAINT exploration_nodes_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.explorations
    ADD CONSTRAINT explorations_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.finding_retests
    ADD CONSTRAINT finding_retests_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.finding_traffic_bindings
    ADD CONSTRAINT finding_traffic_bindings_finding_id_snapshot_id_key UNIQUE (finding_id, snapshot_id);

ALTER TABLE ONLY public.finding_traffic_bindings
    ADD CONSTRAINT finding_traffic_bindings_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.findings
    ADD CONSTRAINT findings_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.llm_profiles
    ADD CONSTRAINT llm_profiles_name_key UNIQUE (name);

ALTER TABLE ONLY public.llm_profiles
    ADD CONSTRAINT llm_profiles_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.main_sessions
    ADD CONSTRAINT main_sessions_pkey PRIMARY KEY (exploration_id, seq);

ALTER TABLE ONLY public.planner_progress
    ADD CONSTRAINT planner_progress_pkey PRIMARY KEY (exploration_id);

ALTER TABLE ONLY public.settings
    ADD CONSTRAINT settings_pkey PRIMARY KEY (key);

ALTER TABLE ONLY public.task_asset_links
    ADD CONSTRAINT task_asset_links_pkey PRIMARY KEY (task_id, asset_id);

ALTER TABLE ONLY public.task_categories
    ADD CONSTRAINT task_categories_nkey_key UNIQUE (nkey);

ALTER TABLE ONLY public.task_categories
    ADD CONSTRAINT task_categories_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.task_constraints
    ADD CONSTRAINT task_constraints_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.task_environments
    ADD CONSTRAINT task_environments_pkey PRIMARY KEY (task_id);

ALTER TABLE ONLY public.task_evidence_snapshots
    ADD CONSTRAINT task_evidence_snapshots_pkey PRIMARY KEY (task_id, snapshot_id);

ALTER TABLE ONLY public.task_llm_profiles
    ADD CONSTRAINT task_llm_profiles_pkey PRIMARY KEY (task_id, profile_id);

ALTER TABLE ONLY public.task_llm_profiles
    ADD CONSTRAINT task_llm_profiles_task_id_position_key UNIQUE (task_id, "position");

ALTER TABLE ONLY public.task_relations
    ADD CONSTRAINT task_relations_pkey PRIMARY KEY (task_id, source_task_id);

ALTER TABLE ONLY public.task_reports
    ADD CONSTRAINT task_reports_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.task_scope_egress
    ADD CONSTRAINT task_scope_egress_pkey PRIMARY KEY (task_id, kind, value);

ALTER TABLE ONLY public.task_scope
    ADD CONSTRAINT task_scope_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.task_target_approvals
    ADD CONSTRAINT task_target_approvals_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.tasks
    ADD CONSTRAINT tasks_exploration_id_key UNIQUE (exploration_id);

ALTER TABLE ONLY public.tasks
    ADD CONSTRAINT tasks_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.tool_usage
    ADD CONSTRAINT tool_usage_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.tools
    ADD CONSTRAINT tools_pkey PRIMARY KEY (key);

ALTER TABLE ONLY public.traffic_evidence_snapshots
    ADD CONSTRAINT traffic_evidence_snapshots_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.company_scope
    ADD CONSTRAINT uq_sv2_domain UNIQUE (company_id, domain);

ALTER TABLE ONLY public.company_scope
    ADD CONSTRAINT uq_sv2_net UNIQUE (company_id, net);

CREATE INDEX activity_outbox_exploration_idx ON public.activity_outbox USING btree (exploration_id, id);

CREATE INDEX agent_events_kind ON public.agent_events USING btree (task_id, kind, id DESC);

CREATE INDEX agent_events_task ON public.agent_events USING btree (task_id, id DESC);

CREATE INDEX agent_runs_live ON public.agent_runs USING btree (task_id) WHERE (state = ANY (ARRAY['queued'::text, 'running'::text]));

CREATE INDEX agent_runs_task ON public.agent_runs USING btree (task_id, id DESC);

CREATE INDEX evidence_reviews_snapshot_history ON public.evidence_reviews USING btree (task_id, snapshot_id, id);

CREATE INDEX idx_act_latest ON public.activity USING btree (exploration_id, created_at DESC);

CREATE INDEX idx_act_main_seg ON public.activity USING btree (exploration_id, main_seg, id) WHERE (worker = 'mainagent'::text);

CREATE INDEX idx_act_node ON public.activity USING btree (exploration_id, node_id, id);

CREATE INDEX idx_act_result_created ON public.activity USING btree (created_at) INCLUDE (input_tokens, output_tokens, cache_read_tokens) WHERE (kind = 'result'::text);

CREATE INDEX idx_act_result_usage ON public.activity USING btree (exploration_id) INCLUDE (input_tokens, output_tokens, cache_read_tokens, cache_write_tokens) WHERE (kind = 'result'::text);

CREATE INDEX idx_act_since ON public.activity USING btree (exploration_id, id);

CREATE INDEX idx_act_tool_call ON public.activity USING btree (exploration_id, tool_use_id, id) WHERE (kind = ANY (ARRAY['tool_use'::text, 'tool_result'::text]));

CREATE INDEX idx_act_worker ON public.activity USING btree (exploration_id, worker, id);

CREATE INDEX idx_anchor_asset ON public.exploration_anchors USING btree (asset_id);

CREATE INDEX idx_av2_bound_domains ON public.assets USING gin (bound_domains) WHERE (type = 'ip'::text);

CREATE INDEX idx_av2_c_segment ON public.assets USING gist (c_segment inet_ops) WHERE (c_segment IS NOT NULL);

CREATE INDEX idx_av2_company ON public.assets USING btree (company_id) WHERE (company_id IS NOT NULL);

CREATE INDEX idx_av2_company_type ON public.assets USING btree (company_id, type) WHERE (company_id IS NOT NULL);

CREATE INDEX idx_av2_domain ON public.assets USING btree (domain) WHERE (domain IS NOT NULL);

CREATE INDEX idx_av2_ip ON public.assets USING btree (ip) WHERE (ip IS NOT NULL);

CREATE INDEX idx_av2_last_seen ON public.assets USING btree (last_seen DESC);

CREATE INDEX idx_av2_open_ports ON public.assets USING gin (open_ports) WHERE (type = 'ip'::text);

CREATE INDEX idx_av2_root_domain ON public.assets USING btree (root_domain) WHERE (root_domain IS NOT NULL);

CREATE INDEX idx_av2_task_ids ON public.assets USING gin (task_ids);

CREATE INDEX idx_av2_technologies ON public.assets USING gin (technologies) WHERE (type = 'service'::text);

CREATE INDEX idx_av2_type_seen ON public.assets USING btree (type, last_seen DESC);

CREATE INDEX idx_companies_nkey ON public.companies USING btree (nkey);

CREATE INDEX idx_expedges_dst ON public.exploration_edges USING btree (dst_id, rel);

CREATE INDEX idx_expedges_src ON public.exploration_edges USING btree (src_id, rel);

CREATE INDEX idx_expnodes_frontier ON public.exploration_nodes USING btree (exploration_id, priority DESC) WHERE ((kind = 'intent'::text) AND (state = 'open'::text));

CREATE INDEX idx_expnodes_part ON public.exploration_nodes USING btree (exploration_id, kind);

CREATE UNIQUE INDEX idx_finding_retests_active ON public.finding_retests USING btree (finding_id) WHERE (status = ANY (ARRAY['pending'::text, 'running'::text]));

CREATE INDEX idx_finding_retests_history ON public.finding_retests USING btree (finding_id, id DESC);

CREATE INDEX idx_finding_traffic_order ON public.finding_traffic_bindings USING btree (finding_id, "position", id);

CREATE INDEX idx_finding_traffic_snapshot ON public.finding_traffic_bindings USING btree (snapshot_id);

CREATE INDEX idx_findings_asset_ids ON public.findings USING gin (asset_ids jsonb_path_ops);

CREATE INDEX idx_findings_status ON public.findings USING btree (status, created_at DESC);

CREATE INDEX idx_findings_task ON public.findings USING btree (task_id, created_at DESC);

CREATE INDEX idx_findings_time ON public.findings USING btree (created_at DESC);

CREATE INDEX idx_sv2_company ON public.company_scope USING btree (company_id);

CREATE INDEX idx_sv2_domain ON public.company_scope USING btree (domain) WHERE (kind = 'domain'::text);

CREATE INDEX idx_sv2_icp ON public.company_scope USING btree (value) WHERE (kind = 'icp'::text);

CREATE INDEX idx_sv2_net ON public.company_scope USING gist (net inet_ops) WHERE (kind = ANY (ARRAY['ip'::text, 'cidr'::text]));

CREATE INDEX idx_task_asset_links_asset ON public.task_asset_links USING btree (asset_id, task_id);

CREATE INDEX idx_task_asset_links_node ON public.task_asset_links USING btree (source_node_id) WHERE (source_node_id IS NOT NULL);

CREATE INDEX idx_task_categories_name ON public.task_categories USING btree (name, id);

CREATE INDEX idx_task_constraints_exp ON public.task_constraints USING btree (exploration_id);

CREATE INDEX idx_task_llm_profiles_order ON public.task_llm_profiles USING btree (task_id, "position");

CREATE INDEX idx_task_llm_profiles_profile ON public.task_llm_profiles USING btree (profile_id, task_id);

CREATE INDEX idx_task_relations_source ON public.task_relations USING btree (source_task_id);

CREATE INDEX idx_task_scope_egress_company ON public.task_scope_egress USING btree (company_id);

CREATE INDEX idx_tasks_active_llm_profile ON public.tasks USING btree (active_llm_profile_id) WHERE (active_llm_profile_id IS NOT NULL);

CREATE INDEX idx_tasks_alive ON public.tasks USING btree (created_at DESC) WHERE (deleted_at IS NULL);

CREATE INDEX idx_tasks_category ON public.tasks USING btree (category_id, created_at DESC) WHERE ((deleted_at IS NULL) AND (category_id IS NOT NULL));

CREATE INDEX idx_tasks_llm_profile ON public.tasks USING btree (llm_profile_id) WHERE (llm_profile_id IS NOT NULL);

CREATE INDEX idx_tasks_pinned ON public.tasks USING btree (pinned_at DESC) WHERE ((deleted_at IS NULL) AND (pinned_at IS NOT NULL));

CREATE INDEX idx_tasks_status ON public.tasks USING btree (status) WHERE (deleted_at IS NULL);

CREATE INDEX idx_tool_usage_task ON public.tool_usage USING btree (task_id);

CREATE INDEX idx_tool_usage_tool ON public.tool_usage USING btree (tool_key, ts DESC);

CREATE INDEX idx_ts_company ON public.task_scope USING btree (company_id) WHERE (kind = 'company'::text);

CREATE INDEX idx_ts_domain ON public.task_scope USING btree (domain) WHERE (kind = ANY (ARRAY['root_domain'::text, 'subdomain'::text]));

CREATE INDEX idx_ts_icp ON public.task_scope USING btree (value) WHERE (kind = 'icp'::text);

CREATE INDEX idx_ts_net ON public.task_scope USING gist (net inet_ops) WHERE (kind = ANY (ARRAY['ip'::text, 'cidr'::text]));

CREATE UNIQUE INDEX task_evidence_snapshot_owner ON public.task_evidence_snapshots USING btree (snapshot_id);

CREATE INDEX task_reports_task ON public.task_reports USING btree (task_id, id DESC);

CREATE INDEX task_target_approvals_asset ON public.task_target_approvals USING btree (asset_id);

CREATE INDEX task_target_approvals_history ON public.task_target_approvals USING btree (task_id, asset_id, id);

CREATE UNIQUE INDEX uq_av2_app_bundle ON public.assets USING btree (bundle_id) WHERE ((type = 'app'::text) AND (bundle_id IS NOT NULL));

CREATE UNIQUE INDEX uq_av2_app_name ON public.assets USING btree (app_name) WHERE ((type = 'app'::text) AND (bundle_id IS NULL));

CREATE UNIQUE INDEX uq_av2_endpoint ON public.assets USING btree (url, method) WHERE (type = 'endpoint'::text);

CREATE UNIQUE INDEX uq_av2_ip ON public.assets USING btree (ip) WHERE (type = 'ip'::text);

CREATE UNIQUE INDEX uq_av2_root_domain ON public.assets USING btree (domain) WHERE (type = 'root_domain'::text);

CREATE UNIQUE INDEX uq_av2_service_http ON public.assets USING btree (url) WHERE ((type = 'service'::text) AND (service_type = 'http'::text));

CREATE UNIQUE INDEX uq_av2_service_other ON public.assets USING btree (COALESCE(domain, ''::text), COALESCE(ip, ''::text), port, service_name) WHERE ((type = 'service'::text) AND (service_type = 'other'::text));

CREATE UNIQUE INDEX uq_av2_subdomain ON public.assets USING btree (domain, COALESCE(record_type, ''::text)) WHERE (type = 'subdomain'::text);

CREATE UNIQUE INDEX uq_sv2_value ON public.company_scope USING btree (company_id, kind, value) WHERE (kind = ANY (ARRAY['icp'::text, 'keyword'::text]));

CREATE UNIQUE INDEX uq_task_scope_v2 ON public.task_scope USING btree (task_id, kind, COALESCE(domain, ''::text), COALESCE((net)::text, ''::text), COALESCE(company_id, (0)::bigint), COALESCE(value, ''::text));

CREATE TRIGGER task_environments_updated_at BEFORE UPDATE ON public.task_environments FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

CREATE TRIGGER trg_assets_task_links AFTER INSERT OR UPDATE OF task_ids ON public.assets FOR EACH ROW EXECUTE FUNCTION public.sync_task_asset_links();

CREATE TRIGGER trg_av2_upd BEFORE UPDATE ON public.assets FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

CREATE TRIGGER trg_companies_upd BEFORE UPDATE ON public.companies FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

CREATE TRIGGER trg_exp_upd BEFORE UPDATE ON public.explorations FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

CREATE TRIGGER trg_expnodes_upd BEFORE UPDATE ON public.exploration_nodes FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

CREATE TRIGGER trg_llm_upd BEFORE UPDATE ON public.llm_profiles FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

CREATE TRIGGER trg_task_asset_links_upd BEFORE UPDATE ON public.task_asset_links FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

CREATE TRIGGER trg_task_categories_upd BEFORE UPDATE ON public.task_categories FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

CREATE TRIGGER trg_task_llm_profiles_upd BEFORE UPDATE ON public.task_llm_profiles FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

CREATE TRIGGER trg_tasks_upd BEFORE UPDATE ON public.tasks FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

CREATE TRIGGER trg_tools_upd BEFORE UPDATE ON public.tools FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

ALTER TABLE ONLY public.activity
    ADD CONSTRAINT activity_exploration_id_fkey FOREIGN KEY (exploration_id) REFERENCES public.explorations(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.activity
    ADD CONSTRAINT activity_node_id_fkey FOREIGN KEY (node_id) REFERENCES public.exploration_nodes(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.agent_events
    ADD CONSTRAINT agent_events_exploration_id_fkey FOREIGN KEY (exploration_id) REFERENCES public.explorations(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.agent_events
    ADD CONSTRAINT agent_events_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.agent_runs(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.agent_events
    ADD CONSTRAINT agent_events_task_id_fkey FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.agent_runs
    ADD CONSTRAINT agent_runs_task_id_fkey FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.assets
    ADD CONSTRAINT assets_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.companies(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.company_scope
    ADD CONSTRAINT company_scope_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.companies(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.coverage_ledger
    ADD CONSTRAINT coverage_ledger_task_id_fkey FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.evidence_reviews
    ADD CONSTRAINT evidence_reviews_task_id_snapshot_id_fkey FOREIGN KEY (task_id, snapshot_id) REFERENCES public.task_evidence_snapshots(task_id, snapshot_id) ON DELETE CASCADE;

ALTER TABLE ONLY public.exploration_anchors
    ADD CONSTRAINT exploration_anchors_asset_id_fkey FOREIGN KEY (asset_id) REFERENCES public.assets(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.exploration_anchors
    ADD CONSTRAINT exploration_anchors_node_id_fkey FOREIGN KEY (node_id) REFERENCES public.exploration_nodes(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.exploration_edges
    ADD CONSTRAINT exploration_edges_dst_id_fkey FOREIGN KEY (dst_id) REFERENCES public.exploration_nodes(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.exploration_edges
    ADD CONSTRAINT exploration_edges_exploration_id_fkey FOREIGN KEY (exploration_id) REFERENCES public.explorations(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.exploration_edges
    ADD CONSTRAINT exploration_edges_src_id_fkey FOREIGN KEY (src_id) REFERENCES public.exploration_nodes(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.exploration_nodes
    ADD CONSTRAINT exploration_nodes_exploration_id_fkey FOREIGN KEY (exploration_id) REFERENCES public.explorations(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.finding_retests
    ADD CONSTRAINT finding_retests_finding_id_fkey FOREIGN KEY (finding_id) REFERENCES public.findings(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.finding_traffic_bindings
    ADD CONSTRAINT finding_traffic_bindings_finding_id_fkey FOREIGN KEY (finding_id) REFERENCES public.findings(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.finding_traffic_bindings
    ADD CONSTRAINT finding_traffic_bindings_snapshot_id_fkey FOREIGN KEY (snapshot_id) REFERENCES public.traffic_evidence_snapshots(id);

ALTER TABLE ONLY public.findings
    ADD CONSTRAINT findings_node_id_fkey FOREIGN KEY (node_id) REFERENCES public.exploration_nodes(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.findings
    ADD CONSTRAINT findings_task_id_fkey FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.main_sessions
    ADD CONSTRAINT main_sessions_exploration_id_fkey FOREIGN KEY (exploration_id) REFERENCES public.explorations(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.planner_progress
    ADD CONSTRAINT planner_progress_exploration_id_fkey FOREIGN KEY (exploration_id) REFERENCES public.explorations(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.task_asset_links
    ADD CONSTRAINT task_asset_links_asset_id_fkey FOREIGN KEY (asset_id) REFERENCES public.assets(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.task_asset_links
    ADD CONSTRAINT task_asset_links_source_node_id_fkey FOREIGN KEY (source_node_id) REFERENCES public.exploration_nodes(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.task_asset_links
    ADD CONSTRAINT task_asset_links_task_id_fkey FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.task_constraints
    ADD CONSTRAINT task_constraints_exploration_id_fkey FOREIGN KEY (exploration_id) REFERENCES public.explorations(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.task_environments
    ADD CONSTRAINT task_environments_task_id_fkey FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.task_evidence_snapshots
    ADD CONSTRAINT task_evidence_snapshots_snapshot_id_fkey FOREIGN KEY (snapshot_id) REFERENCES public.traffic_evidence_snapshots(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.task_evidence_snapshots
    ADD CONSTRAINT task_evidence_snapshots_task_id_fkey FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.task_llm_profiles
    ADD CONSTRAINT task_llm_profiles_profile_id_fkey FOREIGN KEY (profile_id) REFERENCES public.llm_profiles(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.task_llm_profiles
    ADD CONSTRAINT task_llm_profiles_task_id_fkey FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.task_relations
    ADD CONSTRAINT task_relations_source_task_id_fkey FOREIGN KEY (source_task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.task_relations
    ADD CONSTRAINT task_relations_task_id_fkey FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.task_reports
    ADD CONSTRAINT task_reports_task_id_fkey FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.task_scope
    ADD CONSTRAINT task_scope_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.companies(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.task_scope_egress
    ADD CONSTRAINT task_scope_egress_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.companies(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.task_scope_egress
    ADD CONSTRAINT task_scope_egress_task_id_fkey FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.task_scope
    ADD CONSTRAINT task_scope_task_id_fkey FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.task_target_approvals
    ADD CONSTRAINT task_target_approvals_asset_id_fkey FOREIGN KEY (asset_id) REFERENCES public.assets(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.task_target_approvals
    ADD CONSTRAINT task_target_approvals_task_id_fkey FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.tasks
    ADD CONSTRAINT tasks_active_llm_profile_id_fkey FOREIGN KEY (active_llm_profile_id) REFERENCES public.llm_profiles(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.tasks
    ADD CONSTRAINT tasks_category_id_fkey FOREIGN KEY (category_id) REFERENCES public.task_categories(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.tasks
    ADD CONSTRAINT tasks_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.companies(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.tasks
    ADD CONSTRAINT tasks_exploration_id_fkey FOREIGN KEY (exploration_id) REFERENCES public.explorations(id) ON DELETE RESTRICT;

ALTER TABLE ONLY public.tasks
    ADD CONSTRAINT tasks_llm_profile_id_fkey FOREIGN KEY (llm_profile_id) REFERENCES public.llm_profiles(id) ON DELETE SET NULL;
