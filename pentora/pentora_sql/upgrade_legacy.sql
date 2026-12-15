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

CREATE TABLE public.task_scope_egress (
    task_id bigint NOT NULL,
    kind text NOT NULL,
    value text NOT NULL,
    company_id bigint,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT task_scope_egress_kind_check CHECK ((kind = ANY (ARRAY['domain'::text, 'cidr'::text])))
);

ALTER TABLE ONLY public.activity_outbox ALTER COLUMN id SET DEFAULT nextval('public.activity_outbox_id_seq'::regclass);

ALTER TABLE ONLY public.coverage_ledger ALTER COLUMN id SET DEFAULT nextval('public.coverage_ledger_id_seq'::regclass);

ALTER TABLE ONLY public.llm_profiles ALTER COLUMN id SET DEFAULT nextval('public.llm_profiles_id_seq'::regclass);

ALTER TABLE ONLY public.activity_outbox
    ADD CONSTRAINT activity_outbox_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.coverage_ledger
    ADD CONSTRAINT coverage_ledger_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.coverage_ledger
    ADD CONSTRAINT coverage_ledger_task_id_surface_risk_area_key UNIQUE (task_id, surface, risk_area);

ALTER TABLE ONLY public.llm_profiles
    ADD CONSTRAINT llm_profiles_name_key UNIQUE (name);

ALTER TABLE ONLY public.llm_profiles
    ADD CONSTRAINT llm_profiles_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.planner_progress
    ADD CONSTRAINT planner_progress_pkey PRIMARY KEY (exploration_id);

ALTER TABLE ONLY public.task_llm_profiles
    ADD CONSTRAINT task_llm_profiles_pkey PRIMARY KEY (task_id, profile_id);

ALTER TABLE ONLY public.task_llm_profiles
    ADD CONSTRAINT task_llm_profiles_task_id_position_key UNIQUE (task_id, "position");

ALTER TABLE ONLY public.task_scope_egress
    ADD CONSTRAINT task_scope_egress_pkey PRIMARY KEY (task_id, kind, value);

CREATE INDEX activity_outbox_exploration_idx ON public.activity_outbox USING btree (exploration_id, id);

CREATE INDEX idx_task_llm_profiles_order ON public.task_llm_profiles USING btree (task_id, "position");

CREATE INDEX idx_task_llm_profiles_profile ON public.task_llm_profiles USING btree (profile_id, task_id);

CREATE INDEX idx_task_scope_egress_company ON public.task_scope_egress USING btree (company_id);

CREATE TRIGGER trg_llm_upd BEFORE UPDATE ON public.llm_profiles FOR EACH ROW EXECUTE FUNCTION public.catalog_set_updated_at();

CREATE TRIGGER trg_task_llm_profiles_upd BEFORE UPDATE ON public.task_llm_profiles FOR EACH ROW EXECUTE FUNCTION public.catalog_set_updated_at();

ALTER TABLE ONLY public.coverage_ledger
    ADD CONSTRAINT coverage_ledger_task_id_fkey FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.planner_progress
    ADD CONSTRAINT planner_progress_exploration_id_fkey FOREIGN KEY (exploration_id) REFERENCES public.explorations(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.task_llm_profiles
    ADD CONSTRAINT task_llm_profiles_profile_id_fkey FOREIGN KEY (profile_id) REFERENCES public.llm_profiles(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.task_llm_profiles
    ADD CONSTRAINT task_llm_profiles_task_id_fkey FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.task_scope_egress
    ADD CONSTRAINT task_scope_egress_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.companies(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.task_scope_egress
    ADD CONSTRAINT task_scope_egress_task_id_fkey FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

ALTER TABLE public.task_scope ADD COLUMN IF NOT EXISTS approved_by_operator boolean NOT NULL DEFAULT false;
ALTER TABLE public.company_scope ADD COLUMN IF NOT EXISTS approved_by_operator boolean NOT NULL DEFAULT false;
