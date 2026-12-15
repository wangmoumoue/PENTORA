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

ALTER TABLE ONLY public.agent_events
    ADD CONSTRAINT agent_events_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.agent_runs
    ADD CONSTRAINT agent_runs_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.evidence_reviews
    ADD CONSTRAINT evidence_reviews_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.task_environments
    ADD CONSTRAINT task_environments_pkey PRIMARY KEY (task_id);

ALTER TABLE ONLY public.task_evidence_snapshots
    ADD CONSTRAINT task_evidence_snapshots_pkey PRIMARY KEY (task_id, snapshot_id);

ALTER TABLE ONLY public.task_reports
    ADD CONSTRAINT task_reports_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.task_target_approvals
    ADD CONSTRAINT task_target_approvals_pkey PRIMARY KEY (id);

CREATE INDEX agent_events_kind ON public.agent_events USING btree (task_id, kind, id DESC);

CREATE INDEX agent_events_task ON public.agent_events USING btree (task_id, id DESC);

CREATE INDEX agent_runs_live ON public.agent_runs USING btree (task_id) WHERE (state = ANY (ARRAY['queued'::text, 'running'::text]));

CREATE INDEX agent_runs_task ON public.agent_runs USING btree (task_id, id DESC);

CREATE INDEX evidence_reviews_snapshot_history ON public.evidence_reviews USING btree (task_id, snapshot_id, id);

CREATE UNIQUE INDEX task_evidence_snapshot_owner ON public.task_evidence_snapshots USING btree (snapshot_id);

CREATE INDEX task_reports_task ON public.task_reports USING btree (task_id, id DESC);

CREATE INDEX task_target_approvals_asset ON public.task_target_approvals USING btree (asset_id);

CREATE INDEX task_target_approvals_history ON public.task_target_approvals USING btree (task_id, asset_id, id);

CREATE TRIGGER task_environments_updated_at BEFORE UPDATE ON public.task_environments FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

ALTER TABLE ONLY public.agent_events
    ADD CONSTRAINT agent_events_exploration_id_fkey FOREIGN KEY (exploration_id) REFERENCES public.explorations(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.agent_events
    ADD CONSTRAINT agent_events_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.agent_runs(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.agent_events
    ADD CONSTRAINT agent_events_task_id_fkey FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.agent_runs
    ADD CONSTRAINT agent_runs_task_id_fkey FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.evidence_reviews
    ADD CONSTRAINT evidence_reviews_task_id_snapshot_id_fkey FOREIGN KEY (task_id, snapshot_id) REFERENCES public.task_evidence_snapshots(task_id, snapshot_id) ON DELETE CASCADE;

ALTER TABLE ONLY public.task_environments
    ADD CONSTRAINT task_environments_task_id_fkey FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.task_evidence_snapshots
    ADD CONSTRAINT task_evidence_snapshots_snapshot_id_fkey FOREIGN KEY (snapshot_id) REFERENCES public.traffic_evidence_snapshots(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.task_evidence_snapshots
    ADD CONSTRAINT task_evidence_snapshots_task_id_fkey FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.task_reports
    ADD CONSTRAINT task_reports_task_id_fkey FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.task_target_approvals
    ADD CONSTRAINT task_target_approvals_asset_id_fkey FOREIGN KEY (asset_id) REFERENCES public.assets(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.task_target_approvals
    ADD CONSTRAINT task_target_approvals_task_id_fkey FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE public.tool_usage
    ADD COLUMN IF NOT EXISTS duration_ms integer,
    ADD COLUMN IF NOT EXISTS error text,
    ADD COLUMN IF NOT EXISTS finished_at timestamptz,
    ADD COLUMN IF NOT EXISTS node_id bigint,
    ADD COLUMN IF NOT EXISTS result jsonb,
    ADD COLUMN IF NOT EXISTS started_at timestamptz NOT NULL DEFAULT now(),
    ADD COLUMN IF NOT EXISTS status text NOT NULL DEFAULT 'ok';
ALTER TABLE public.findings
    ADD COLUMN IF NOT EXISTS confidence double precision NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS trigger text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS updated_at timestamptz NOT NULL DEFAULT now();
ALTER TABLE public.tools
    ADD COLUMN IF NOT EXISTS category text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS output_schema jsonb NOT NULL DEFAULT '{}';
