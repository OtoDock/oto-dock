--
-- PostgreSQL database dump
--



SET statement_timeout = 0;
SET lock_timeout = 0;
SET idle_in_transaction_session_timeout = 0;
SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;
SELECT pg_catalog.set_config('search_path', '', false);
SET check_function_bodies = false;
SET xmloption = content;
SET client_min_messages = warning;
SET row_security = off;

SET default_tablespace = '';

SET default_table_access_method = heap;

--
-- Name: agent_account_bindings; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.agent_account_bindings (
    id integer NOT NULL,
    user_sub text NOT NULL,
    mcp_name text NOT NULL,
    agent_name text NOT NULL,
    account_label text NOT NULL,
    set_at text NOT NULL,
    repositories text DEFAULT '[]'::text NOT NULL,
    read_only boolean DEFAULT false NOT NULL,
    is_default boolean DEFAULT false NOT NULL
);


--
-- Name: agent_account_bindings_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.agent_account_bindings_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: agent_account_bindings_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.agent_account_bindings_id_seq OWNED BY public.agent_account_bindings.id;


--
-- Name: agent_api_keys; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.agent_api_keys (
    id text NOT NULL,
    agent text NOT NULL,
    name text NOT NULL,
    key_hash text NOT NULL,
    prefix text NOT NULL,
    permissions jsonb DEFAULT '["triggers"]'::jsonb NOT NULL,
    created_by text NOT NULL,
    created_at text NOT NULL,
    last_used_at text,
    revoked_at text
);


--
-- Name: agent_browser_origins; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.agent_browser_origins (
    agent_name text NOT NULL,
    origin text NOT NULL
);


--
-- Name: agent_checks; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.agent_checks (
    agent text NOT NULL,
    owner text DEFAULT ''::text NOT NULL,
    name text NOT NULL,
    doc text NOT NULL,
    doc_sha256 text NOT NULL,
    script_sha256 text DEFAULT ''::text NOT NULL,
    mandatory boolean DEFAULT false NOT NULL,
    applies text DEFAULT '[]'::text NOT NULL,
    updated_by text DEFAULT ''::text NOT NULL,
    updated_at text NOT NULL
);


--
-- Name: agent_delegation_targets; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.agent_delegation_targets (
    agent_name text NOT NULL,
    target_agent text NOT NULL,
    source text DEFAULT 'manual'::text NOT NULL,
    observe boolean DEFAULT false NOT NULL,
    CONSTRAINT agent_delegation_targets_source_check CHECK ((source = ANY (ARRAY['manual'::text, 'department'::text])))
);


--
-- Name: agent_file_transfers; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.agent_file_transfers (
    id text NOT NULL,
    source_agent text NOT NULL,
    target_agent text NOT NULL,
    scope text NOT NULL,
    owner_sub text DEFAULT ''::text NOT NULL,
    dest_dir text DEFAULT ''::text NOT NULL,
    file_count integer NOT NULL,
    total_bytes bigint NOT NULL,
    note text DEFAULT ''::text NOT NULL,
    created_by text NOT NULL,
    created_at text NOT NULL,
    seen_at text
);


--
-- Name: agent_mcps; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.agent_mcps (
    agent_name text NOT NULL,
    mcp_name text NOT NULL
);


--
-- Name: agent_memory_settings; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.agent_memory_settings (
    agent text NOT NULL,
    user_memory_enabled boolean DEFAULT true NOT NULL,
    agent_memory_enabled boolean DEFAULT true NOT NULL
);


--
-- Name: agent_outside; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.agent_outside (
    agent_name text NOT NULL,
    files_access text DEFAULT 'read_only'::text NOT NULL,
    web boolean DEFAULT false NOT NULL,
    knowledge text DEFAULT '[]'::text NOT NULL,
    shared_notes boolean DEFAULT false NOT NULL,
    wrapup_model text DEFAULT ''::text NOT NULL,
    wrapup_enabled boolean DEFAULT true NOT NULL,
    CONSTRAINT agent_outside_files_access_check CHECK ((files_access = ANY (ARRAY['read_only'::text, 'read_write'::text])))
);


--
-- Name: agent_outside_apps; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.agent_outside_apps (
    agent_name text NOT NULL,
    app_id text NOT NULL,
    methods text DEFAULT '[]'::text NOT NULL,
    changed_at text DEFAULT ''::text NOT NULL
);


--
-- Name: agent_outside_tools; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.agent_outside_tools (
    agent_name text NOT NULL,
    mcp_name text NOT NULL,
    access text NOT NULL,
    functions text DEFAULT '[]'::text NOT NULL,
    granted text DEFAULT '[]'::text NOT NULL,
    changed_at text DEFAULT ''::text NOT NULL,
    governs text DEFAULT 'outside'::text NOT NULL,
    CONSTRAINT agent_outside_tools_access_check CHECK ((access = ANY (ARRAY['read_only'::text, 'read_write'::text, 'custom'::text]))),
    CONSTRAINT agent_outside_tools_governs_check CHECK ((governs = ANY (ARRAY['outside'::text, 'runs'::text, 'chats'::text])))
);


--
-- Name: agent_remote_targets; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.agent_remote_targets (
    agent_slug text NOT NULL,
    machine_id text NOT NULL,
    added_by text NOT NULL,
    is_default boolean DEFAULT false NOT NULL,
    created_at text NOT NULL
);


--
-- Name: agent_skills; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.agent_skills (
    agent_name text NOT NULL,
    skill_id text NOT NULL,
    enabled boolean DEFAULT true NOT NULL,
    exclude_from text DEFAULT '[]'::text NOT NULL
);


--
-- Name: agents; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.agents (
    slug text NOT NULL,
    display_name text NOT NULL,
    admin_only boolean DEFAULT false NOT NULL,
    execution_path text DEFAULT 'claude-code-cli'::text NOT NULL,
    default_model text DEFAULT ''::text NOT NULL,
    default_effort text DEFAULT ''::text NOT NULL,
    created_by text DEFAULT ''::text NOT NULL,
    created_at text NOT NULL,
    updated_at text NOT NULL,
    color text DEFAULT ''::text,
    description text DEFAULT ''::text,
    execution_paths text DEFAULT ''::text NOT NULL,
    execution_target text DEFAULT 'local'::text NOT NULL,
    community_template text,
    community_template_version text,
    setup_completed_at text,
    default_scope text DEFAULT 'user'::text NOT NULL,
    community_template_data jsonb DEFAULT '{}'::jsonb NOT NULL,
    default_for_new_users_role text DEFAULT ''::text NOT NULL,
    collaborative boolean DEFAULT true NOT NULL,
    default_execution_mode text DEFAULT ''::text NOT NULL,
    department_id text DEFAULT ''::text NOT NULL,
    department_level_id text DEFAULT ''::text NOT NULL,
    local_only_engines text DEFAULT ''::text NOT NULL,
    team_account boolean DEFAULT false NOT NULL,
    team_account_floor text DEFAULT 'editor'::text NOT NULL,
    history_retention_days integer DEFAULT 0 NOT NULL,
    CONSTRAINT agents_default_execution_mode_check CHECK ((default_execution_mode = ANY (ARRAY[''::text, 'interactive'::text, '-p'::text]))),
    CONSTRAINT agents_default_for_new_users_role_check CHECK ((default_for_new_users_role = ANY (ARRAY[''::text, 'viewer'::text, 'contributor'::text, 'editor'::text, 'manager'::text]))),
    CONSTRAINT agents_default_scope_check CHECK ((default_scope = ANY (ARRAY['user'::text, 'agent'::text]))),
    CONSTRAINT agents_team_account_floor_check CHECK ((team_account_floor = ANY (ARRAY['viewer'::text, 'contributor'::text, 'editor'::text, 'manager'::text])))
);


--
-- Name: app_handler_deliveries; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.app_handler_deliveries (
    id text NOT NULL,
    app_id text NOT NULL,
    handler text NOT NULL,
    event text NOT NULL,
    payload jsonb DEFAULT '{}'::jsonb NOT NULL,
    event_id text DEFAULT ''::text NOT NULL,
    trigger_id text,
    task_run_id text,
    attempts integer DEFAULT 0 NOT NULL,
    status text DEFAULT 'pending'::text NOT NULL,
    next_at text NOT NULL,
    claimed_at text,
    done_at text,
    last_error text DEFAULT ''::text NOT NULL,
    created_at text NOT NULL,
    exit_code integer,
    output text DEFAULT ''::text NOT NULL,
    ran_on text DEFAULT ''::text NOT NULL,
    started_at text
);


--
-- Name: app_secrets; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.app_secrets (
    app_id text NOT NULL,
    name text NOT NULL,
    value_enc text NOT NULL,
    set_by text DEFAULT ''::text NOT NULL,
    updated_at text NOT NULL
);


--
-- Name: app_state; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.app_state (
    app_id text NOT NULL,
    doc text DEFAULT '{}'::text NOT NULL,
    rev integer DEFAULT 0 NOT NULL,
    updated_at text NOT NULL,
    updated_by text DEFAULT ''::text NOT NULL
);


--
-- Name: audio_providers; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.audio_providers (
    id integer NOT NULL,
    provider_type text NOT NULL,
    provider_name text NOT NULL,
    label text NOT NULL,
    credential_key text,
    enabled_for_calls boolean DEFAULT true NOT NULL,
    enabled_for_chat boolean DEFAULT true NOT NULL,
    is_default_calls boolean DEFAULT false NOT NULL,
    is_default_chat boolean DEFAULT false NOT NULL,
    voices jsonb DEFAULT '{}'::jsonb NOT NULL,
    advanced jsonb DEFAULT '{}'::jsonb NOT NULL,
    last_health_check text,
    last_health_status text DEFAULT 'unknown'::text NOT NULL,
    last_health_detail text DEFAULT ''::text NOT NULL,
    created_at text NOT NULL,
    updated_at text NOT NULL,
    CONSTRAINT audio_providers_provider_type_check CHECK ((provider_type = ANY (ARRAY['stt'::text, 'tts'::text])))
);


--
-- Name: audio_providers_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.audio_providers_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: audio_providers_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.audio_providers_id_seq OWNED BY public.audio_providers.id;


--
-- Name: card_clicks; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.card_clicks (
    id text NOT NULL,
    card_id text NOT NULL,
    button text NOT NULL,
    options jsonb DEFAULT '{}'::jsonb NOT NULL,
    person_sub text NOT NULL,
    clicked_at text NOT NULL,
    status text NOT NULL,
    detail text DEFAULT ''::text NOT NULL
);


--
-- Name: chat_account_choices; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.chat_account_choices (
    chat_id text NOT NULL,
    user_sub text NOT NULL,
    agent_name text NOT NULL,
    mcp_name text NOT NULL,
    account_label text NOT NULL,
    set_at text NOT NULL
);


--
-- Name: chat_cards; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.chat_cards (
    id text NOT NULL,
    chat_id text NOT NULL,
    session_id text NOT NULL,
    agent text NOT NULL,
    person_sub text DEFAULT ''::text NOT NULL,
    title text NOT NULL,
    text text DEFAULT ''::text NOT NULL,
    note text DEFAULT ''::text NOT NULL,
    buttons jsonb DEFAULT '[]'::jsonb NOT NULL,
    options jsonb DEFAULT '[]'::jsonb NOT NULL,
    resolved_at text,
    outcome jsonb,
    created_at text NOT NULL
);


--
-- Name: chat_cut_turns; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.chat_cut_turns (
    id bigint NOT NULL,
    chat_id text NOT NULL,
    turn_token text DEFAULT ''::text NOT NULL,
    session_id text DEFAULT ''::text NOT NULL,
    person text DEFAULT ''::text NOT NULL,
    kind text DEFAULT ''::text NOT NULL,
    mode text DEFAULT ''::text NOT NULL,
    machine_id text DEFAULT ''::text NOT NULL,
    run_id text DEFAULT ''::text NOT NULL,
    plan text DEFAULT ''::text NOT NULL,
    card text DEFAULT ''::text NOT NULL,
    engine_open boolean DEFAULT true NOT NULL,
    started_at text DEFAULT ''::text NOT NULL,
    cause text NOT NULL,
    cut_at text NOT NULL,
    state text NOT NULL,
    reason text DEFAULT ''::text NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    settled_at text DEFAULT ''::text NOT NULL
);


--
-- Name: chat_cut_turns_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.chat_cut_turns_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: chat_cut_turns_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.chat_cut_turns_id_seq OWNED BY public.chat_cut_turns.id;


--
-- Name: chat_input_queue; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.chat_input_queue (
    id integer NOT NULL,
    chat_id text NOT NULL,
    queue_id text NOT NULL,
    author_sub text DEFAULT ''::text NOT NULL,
    text text DEFAULT ''::text NOT NULL,
    cli_text text DEFAULT ''::text NOT NULL,
    event_data text DEFAULT ''::text NOT NULL,
    images text DEFAULT ''::text NOT NULL,
    origin_conn text DEFAULT ''::text NOT NULL,
    created_at text NOT NULL
);


--
-- Name: chat_input_queue_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.chat_input_queue_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: chat_input_queue_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.chat_input_queue_id_seq OWNED BY public.chat_input_queue.id;


--
-- Name: chat_messages; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.chat_messages (
    id integer NOT NULL,
    chat_id text NOT NULL,
    role text NOT NULL,
    content text DEFAULT ''::text,
    event_type text DEFAULT ''::text,
    event_data text DEFAULT ''::text,
    author_sub text DEFAULT ''::text NOT NULL,
    created_at text NOT NULL
);


--
-- Name: chat_messages_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.chat_messages_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: chat_messages_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.chat_messages_id_seq OWNED BY public.chat_messages.id;


--
-- Name: chat_moves; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.chat_moves (
    id text NOT NULL,
    chat_id text NOT NULL,
    agent text DEFAULT ''::text NOT NULL,
    engine text DEFAULT ''::text NOT NULL,
    session_id text DEFAULT ''::text NOT NULL,
    resume_handle text DEFAULT ''::text NOT NULL,
    home_user text DEFAULT ''::text NOT NULL,
    source text DEFAULT 'local'::text NOT NULL,
    target text DEFAULT 'local'::text NOT NULL,
    from_label text DEFAULT ''::text NOT NULL,
    to_label text DEFAULT ''::text NOT NULL,
    memory text DEFAULT ''::text NOT NULL,
    why text DEFAULT ''::text NOT NULL,
    state text NOT NULL,
    files integer DEFAULT 0 NOT NULL,
    bytes bigint DEFAULT 0 NOT NULL,
    main_rel text DEFAULT ''::text NOT NULL,
    main_size bigint DEFAULT 0 NOT NULL,
    actor text DEFAULT ''::text NOT NULL,
    origin text DEFAULT ''::text NOT NULL,
    created_at text NOT NULL,
    settled_at text DEFAULT ''::text NOT NULL
);


--
-- Name: chat_open_turns; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.chat_open_turns (
    chat_id text NOT NULL,
    turn_token text NOT NULL,
    session_id text DEFAULT ''::text NOT NULL,
    started_at text NOT NULL,
    engine_open boolean DEFAULT true NOT NULL,
    early_ranges text DEFAULT '[]'::text NOT NULL,
    person text DEFAULT ''::text NOT NULL,
    kind text DEFAULT ''::text NOT NULL,
    mode text DEFAULT ''::text NOT NULL,
    machine_id text DEFAULT ''::text NOT NULL,
    run_id text DEFAULT ''::text NOT NULL,
    plan text DEFAULT ''::text NOT NULL,
    card text DEFAULT ''::text NOT NULL
);


--
-- Name: chat_pending_rebuilds; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.chat_pending_rebuilds (
    chat_id text NOT NULL,
    what text NOT NULL,
    person text DEFAULT ''::text NOT NULL,
    reason text DEFAULT ''::text NOT NULL,
    target text DEFAULT ''::text NOT NULL,
    choices text DEFAULT '{}'::text NOT NULL,
    deadline text NOT NULL,
    created_at text NOT NULL
);


--
-- Name: chat_plans; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.chat_plans (
    id integer NOT NULL,
    chat_id text NOT NULL,
    filename text NOT NULL,
    content text NOT NULL,
    status text DEFAULT 'pending'::text,
    created_at text NOT NULL
);


--
-- Name: chat_plans_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.chat_plans_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: chat_plans_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.chat_plans_id_seq OWNED BY public.chat_plans.id;


--
-- Name: chat_reads; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.chat_reads (
    chat_id text NOT NULL,
    user_sub text NOT NULL,
    last_read_at text NOT NULL
);


--
-- Name: chat_search; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.chat_search (
    chat_id text NOT NULL,
    user_sub text NOT NULL,
    agent text NOT NULL,
    title text DEFAULT ''::text NOT NULL,
    content text DEFAULT ''::text NOT NULL,
    search_vector tsvector GENERATED ALWAYS AS ((setweight(to_tsvector('english'::regconfig, COALESCE(title, ''::text)), 'A'::"char") || setweight(to_tsvector('english'::regconfig, COALESCE(content, ''::text)), 'B'::"char"))) STORED
);


--
-- Name: chat_service_account_choices; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.chat_service_account_choices (
    chat_id text NOT NULL,
    agent_name text NOT NULL,
    mcp_name text NOT NULL,
    account_label text NOT NULL,
    set_by text DEFAULT ''::text NOT NULL,
    set_at text NOT NULL
);


--
-- Name: chats; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.chats (
    id text NOT NULL,
    user_sub text NOT NULL,
    agent text NOT NULL,
    title text DEFAULT ''::text,
    session_id text,
    permission_mode text DEFAULT 'ask'::text,
    model text DEFAULT ''::text,
    created_at text NOT NULL,
    updated_at text NOT NULL,
    total_cost real DEFAULT 0,
    context_used integer DEFAULT 0,
    context_max integer DEFAULT 0,
    cache_read integer DEFAULT 0,
    cache_write integer DEFAULT 0,
    output_tokens integer DEFAULT 0,
    last_turn_aborted boolean DEFAULT false,
    last_abort_graceful boolean DEFAULT false NOT NULL,
    source_type text DEFAULT 'chat'::text NOT NULL,
    codex_thread_id text,
    thread_goal text,
    execution_path text DEFAULT ''::text NOT NULL,
    execution_target text DEFAULT 'local'::text NOT NULL,
    pending_history_seed text DEFAULT ''::text NOT NULL,
    pending_delegate_wake text DEFAULT ''::text NOT NULL,
    execution_mode text DEFAULT ''::text NOT NULL,
    tui_theme text DEFAULT ''::text NOT NULL,
    title_generated boolean DEFAULT false NOT NULL,
    origin text DEFAULT 'dashboard'::text NOT NULL,
    work_cwd text DEFAULT ''::text NOT NULL,
    last_response_at text,
    parent_chat_id text DEFAULT ''::text NOT NULL,
    project_id text DEFAULT ''::text NOT NULL,
    delegate_role text DEFAULT ''::text NOT NULL,
    checks text DEFAULT ''::text NOT NULL,
    external_identity_id text DEFAULT ''::text NOT NULL,
    compute_machine text DEFAULT ''::text NOT NULL,
    engine_cost_total double precision DEFAULT 0 NOT NULL,
    engine_cost_session_id text DEFAULT ''::text NOT NULL
);


--
-- Name: check_settings; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.check_settings (
    agent text NOT NULL,
    daily_cap_usd real,
    updated_by text DEFAULT ''::text NOT NULL,
    updated_at text NOT NULL
);


--
-- Name: check_verdicts; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.check_verdicts (
    id text NOT NULL,
    agent text NOT NULL,
    owner text DEFAULT ''::text NOT NULL,
    check_name text NOT NULL,
    section text DEFAULT ''::text NOT NULL,
    status text NOT NULL,
    pass boolean DEFAULT false NOT NULL,
    score real,
    findings text DEFAULT '[]'::text NOT NULL,
    summary text DEFAULT ''::text NOT NULL,
    reason text DEFAULT ''::text NOT NULL,
    session_id text DEFAULT ''::text NOT NULL,
    chat_id text DEFAULT ''::text NOT NULL,
    run_id text DEFAULT ''::text NOT NULL,
    judge_run_id text DEFAULT ''::text NOT NULL,
    user_sub text DEFAULT ''::text NOT NULL,
    round integer DEFAULT 0 NOT NULL,
    ran_on text DEFAULT ''::text NOT NULL,
    engine text DEFAULT ''::text NOT NULL,
    model text DEFAULT ''::text NOT NULL,
    cost_usd real DEFAULT 0 NOT NULL,
    duration_ms integer DEFAULT 0 NOT NULL,
    script_sha256 text DEFAULT ''::text NOT NULL,
    created_at text NOT NULL
);


--
-- Name: conversation_records; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.conversation_records (
    chat_id text NOT NULL,
    agent text NOT NULL,
    line text NOT NULL,
    direction text DEFAULT 'inbound'::text NOT NULL,
    identity_id text DEFAULT ''::text NOT NULL,
    outcome text DEFAULT ''::text NOT NULL,
    follow_ups text DEFAULT '[]'::text NOT NULL,
    wrapup text DEFAULT ''::text NOT NULL,
    wrapup_run_id text DEFAULT ''::text NOT NULL,
    wrapup_attempts integer DEFAULT 0 NOT NULL,
    wrote text DEFAULT '[]'::text NOT NULL,
    started_at text NOT NULL,
    ended_at text DEFAULT ''::text NOT NULL
);


--
-- Name: delegate_result_files; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.delegate_result_files (
    id bigint NOT NULL,
    run_id text NOT NULL,
    target_agent text NOT NULL,
    path text NOT NULL,
    landed_path text DEFAULT ''::text NOT NULL,
    ws_path text DEFAULT ''::text NOT NULL,
    bytes bigint DEFAULT 0 NOT NULL,
    status text NOT NULL,
    reason text DEFAULT ''::text NOT NULL,
    created_at text NOT NULL,
    CONSTRAINT delegate_result_files_status_check CHECK ((status = ANY (ARRAY['landed'::text, 'named'::text, 'skipped'::text])))
);


--
-- Name: delegate_result_files_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.delegate_result_files ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.delegate_result_files_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: department_levels; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.department_levels (
    id text NOT NULL,
    department_id text NOT NULL,
    rank integer NOT NULL,
    name text NOT NULL
);


--
-- Name: department_set_members; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.department_set_members (
    department_id text NOT NULL,
    template text NOT NULL,
    agent text DEFAULT ''::text NOT NULL,
    updated_at text NOT NULL
);


--
-- Name: departments; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.departments (
    id text NOT NULL,
    name text NOT NULL,
    created_by_sub text DEFAULT ''::text NOT NULL,
    reach text DEFAULT 'adjacent'::text NOT NULL,
    mode text DEFAULT 'both'::text NOT NULL,
    position_hint text DEFAULT ''::text NOT NULL,
    community_set text DEFAULT ''::text NOT NULL,
    community_set_version text DEFAULT ''::text NOT NULL,
    created_at text NOT NULL,
    updated_at text NOT NULL,
    CONSTRAINT departments_mode_check CHECK ((mode = ANY (ARRAY['off'::text, 'down'::text, 'down_across'::text, 'both'::text]))),
    CONSTRAINT departments_reach_check CHECK ((reach = ANY (ARRAY['adjacent'::text, 'subtree'::text])))
);


--
-- Name: dynamic_tasks; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.dynamic_tasks (
    id text NOT NULL,
    agent text NOT NULL,
    name text NOT NULL,
    prompt text NOT NULL,
    llm_mode text DEFAULT 'cli'::text,
    task_type text NOT NULL,
    schedule text,
    run_at text,
    delay_seconds integer,
    interval_seconds integer,
    timeout_seconds integer DEFAULT 600,
    enabled boolean DEFAULT true,
    created_at text NOT NULL,
    created_by text,
    fired boolean DEFAULT false,
    on_complete_agent text,
    on_complete_prompt text,
    on_complete_session_id text,
    on_complete_chat_id text,
    continue_session text,
    use_persistent boolean DEFAULT false,
    notification_mode text DEFAULT 'manual'::text NOT NULL,
    notify_severity text DEFAULT 'info'::text,
    scope text DEFAULT 'user'::text,
    user_tz text,
    community_template text,
    community_template_item_slug text,
    target_chat_id text,
    max_runs integer,
    run_count integer DEFAULT 0 NOT NULL,
    until_at text,
    override_model text DEFAULT ''::text,
    override_execution_path text DEFAULT ''::text,
    target_machine text DEFAULT ''::text,
    permission_mode text DEFAULT ''::text,
    app_id text,
    app_handler text,
    transferred_from text DEFAULT ''::text NOT NULL,
    transferred_at text DEFAULT ''::text NOT NULL,
    notify_audience text DEFAULT 'editor'::text NOT NULL,
    spender_sub text,
    checks text DEFAULT ''::text NOT NULL,
    CONSTRAINT dynamic_tasks_notification_mode_check CHECK ((notification_mode = ANY (ARRAY['auto'::text, 'manual'::text, 'none'::text]))),
    CONSTRAINT dynamic_tasks_notify_audience_check CHECK ((notify_audience = ANY (ARRAY['manager'::text, 'editor'::text, 'contributor'::text, 'viewer'::text])))
);


--
-- Name: engine_switch_leftovers; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.engine_switch_leftovers (
    id text NOT NULL,
    chat_id text NOT NULL,
    agent text DEFAULT ''::text NOT NULL,
    engine text DEFAULT ''::text NOT NULL,
    session_id text DEFAULT ''::text NOT NULL,
    resume_handle text DEFAULT ''::text NOT NULL,
    home_user text DEFAULT ''::text NOT NULL,
    place text DEFAULT 'local'::text NOT NULL,
    created_at text NOT NULL
);


--
-- Name: execution_layer_models; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.execution_layer_models (
    id integer NOT NULL,
    layer text NOT NULL,
    provider text DEFAULT ''::text NOT NULL,
    model_id text NOT NULL,
    display_name text NOT NULL,
    is_builtin boolean DEFAULT true NOT NULL,
    enabled boolean DEFAULT true NOT NULL,
    context_window integer DEFAULT 0 NOT NULL,
    pricing_input real DEFAULT 0 NOT NULL,
    pricing_output real DEFAULT 0 NOT NULL,
    pricing_cache_write real DEFAULT 0 NOT NULL,
    pricing_cache_read real DEFAULT 0 NOT NULL,
    supports_reasoning boolean DEFAULT false NOT NULL,
    supports_xhigh boolean DEFAULT false NOT NULL,
    created_at text NOT NULL,
    updated_at text NOT NULL,
    tier integer,
    good_at text DEFAULT ''::text NOT NULL
);


--
-- Name: execution_layer_models_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.execution_layer_models_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: execution_layer_models_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.execution_layer_models_id_seq OWNED BY public.execution_layer_models.id;


--
-- Name: execution_layer_subscriptions; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.execution_layer_subscriptions (
    id text NOT NULL,
    layer text NOT NULL,
    provider text NOT NULL,
    auth_type text NOT NULL,
    owner_sub text DEFAULT ''::text NOT NULL,
    use_personal boolean DEFAULT true NOT NULL,
    contribute_platform boolean DEFAULT false NOT NULL,
    label text DEFAULT ''::text NOT NULL,
    is_primary boolean DEFAULT false NOT NULL,
    credential_data_enc text DEFAULT ''::text NOT NULL,
    oauth_email text DEFAULT ''::text NOT NULL,
    active_sessions integer DEFAULT 0 NOT NULL,
    status text DEFAULT 'active'::text NOT NULL,
    created_at text NOT NULL,
    updated_at text NOT NULL
);


--
-- Name: external_identities; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.external_identities (
    id text NOT NULL,
    agent text NOT NULL,
    channel text NOT NULL,
    external_id text NOT NULL,
    slug text NOT NULL,
    first_seen text NOT NULL,
    last_seen text NOT NULL,
    verified_at text DEFAULT ''::text NOT NULL,
    conversations integer DEFAULT 0 NOT NULL
);


--
-- Name: file_author; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.file_author (
    agent_slug text NOT NULL,
    rel_path text NOT NULL,
    last_writer text NOT NULL,
    updated_at text NOT NULL
);


--
-- Name: file_tombstones; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.file_tombstones (
    agent_slug text NOT NULL,
    rel_path text NOT NULL,
    deleted_at_mtime double precision NOT NULL,
    deleted_at text NOT NULL,
    origin text DEFAULT ''::text NOT NULL,
    expires_at text NOT NULL
);


--
-- Name: infra_credentials; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.infra_credentials (
    id integer NOT NULL,
    mcp_name text NOT NULL,
    credential_key text NOT NULL,
    credential_value_enc text NOT NULL,
    created_at text NOT NULL,
    updated_at text NOT NULL
);


--
-- Name: infra_credentials_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.infra_credentials_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: infra_credentials_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.infra_credentials_id_seq OWNED BY public.infra_credentials.id;


--
-- Name: knowledge_libraries; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.knowledge_libraries (
    source_agent text NOT NULL,
    subdir text DEFAULT ''::text NOT NULL,
    created_by text NOT NULL,
    created_at text NOT NULL,
    name text DEFAULT ''::text NOT NULL
);


--
-- Name: knowledge_library_attachments; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.knowledge_library_attachments (
    source_agent text NOT NULL,
    subdir text DEFAULT ''::text NOT NULL,
    consumer_agent text NOT NULL,
    writable boolean DEFAULT false NOT NULL,
    created_by text NOT NULL,
    created_at text NOT NULL
);


--
-- Name: library_mirror_state; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.library_mirror_state (
    consumer_agent text NOT NULL,
    source_agent text NOT NULL,
    sub_rel text NOT NULL,
    base_hash text NOT NULL,
    base_size bigint DEFAULT 0 NOT NULL,
    base_mtime double precision DEFAULT 0 NOT NULL,
    updated_at text NOT NULL
);


--
-- Name: mcp_assignment_requests; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.mcp_assignment_requests (
    id integer NOT NULL,
    mcp_name text NOT NULL,
    agent_slug text NOT NULL,
    requested_by text NOT NULL,
    reason text DEFAULT ''::text NOT NULL,
    status text DEFAULT 'pending'::text NOT NULL,
    admin_note text DEFAULT ''::text NOT NULL,
    install_log text DEFAULT ''::text NOT NULL,
    batch_id text,
    kind text DEFAULT 'mcp'::text NOT NULL,
    created_at text NOT NULL,
    updated_at text NOT NULL,
    resolved_at text,
    resolved_by text
);


--
-- Name: mcp_assignment_requests_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.mcp_assignment_requests_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: mcp_assignment_requests_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.mcp_assignment_requests_id_seq OWNED BY public.mcp_assignment_requests.id;


--
-- Name: mcp_auto_update_log; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.mcp_auto_update_log (
    id text NOT NULL,
    run_id text NOT NULL,
    mcp_name text NOT NULL,
    runtime text DEFAULT ''::text NOT NULL,
    old_version text DEFAULT ''::text NOT NULL,
    new_version text DEFAULT ''::text NOT NULL,
    status text NOT NULL,
    error text DEFAULT ''::text NOT NULL,
    trigger text DEFAULT 'auto'::text NOT NULL,
    ts text NOT NULL
);


--
-- Name: mcp_config_values; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.mcp_config_values (
    mcp_name text NOT NULL,
    config_key text NOT NULL,
    config_value text NOT NULL
);


--
-- Name: mcp_instances; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.mcp_instances (
    id integer NOT NULL,
    mcp_name text NOT NULL,
    instance_name text NOT NULL,
    field_values_enc text DEFAULT '{}'::text NOT NULL,
    agents text DEFAULT '[]'::text NOT NULL,
    assigned_to_all boolean DEFAULT false NOT NULL,
    hosted_mode text DEFAULT 'self_managed'::text NOT NULL,
    managed_by text DEFAULT 'admin'::text NOT NULL,
    created_at text NOT NULL,
    updated_at text NOT NULL
);


--
-- Name: mcp_instances_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.mcp_instances_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: mcp_instances_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.mcp_instances_id_seq OWNED BY public.mcp_instances.id;


--
-- Name: mcp_source_changes; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.mcp_source_changes (
    mcp_name text NOT NULL,
    status text NOT NULL,
    from_kind text NOT NULL,
    from_identity text NOT NULL,
    from_url text NOT NULL,
    from_runtime text DEFAULT ''::text NOT NULL,
    to_kind text NOT NULL,
    to_identity text NOT NULL,
    to_url text NOT NULL,
    to_runtime text DEFAULT ''::text NOT NULL,
    to_version text DEFAULT ''::text NOT NULL,
    to_manifest_hash text DEFAULT ''::text NOT NULL,
    declared boolean DEFAULT false NOT NULL,
    plan text DEFAULT '{}'::text NOT NULL,
    detected_at text NOT NULL,
    notified_at text,
    accepted_at text,
    accepted_by text DEFAULT ''::text NOT NULL,
    result text DEFAULT '{}'::text NOT NULL,
    updated_at text NOT NULL
);


--
-- Name: mcp_state; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.mcp_state (
    name text NOT NULL,
    enabled boolean DEFAULT false NOT NULL,
    updated_at text NOT NULL,
    tool_filter_regex text DEFAULT ''::text NOT NULL,
    keep_running boolean DEFAULT false NOT NULL
);


--
-- Name: mcp_tool_labels; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.mcp_tool_labels (
    server_name text NOT NULL,
    tool_name text NOT NULL,
    labels text DEFAULT '{}'::text NOT NULL,
    listed_at text NOT NULL
);


--
-- Name: mcp_tool_listings; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.mcp_tool_listings (
    agent_name text NOT NULL,
    person text DEFAULT ''::text NOT NULL,
    server_name text NOT NULL,
    fingerprint text NOT NULL,
    listing text NOT NULL,
    listed_at text NOT NULL,
    used_at text NOT NULL
);


--
-- Name: mcp_update_checks; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.mcp_update_checks (
    mcp_name text NOT NULL,
    info text NOT NULL,
    checked_at text NOT NULL
);


--
-- Name: media_tokens; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.media_tokens (
    token text NOT NULL,
    abs_path text NOT NULL,
    mime text DEFAULT ''::text NOT NULL,
    media_kind text DEFAULT ''::text NOT NULL,
    chat_id text,
    session_id text DEFAULT ''::text NOT NULL,
    machine_id text,
    origin_path text DEFAULT ''::text NOT NULL,
    cache_owned integer DEFAULT 0 NOT NULL,
    created_at text NOT NULL,
    expires_at text DEFAULT ''::text NOT NULL,
    owner_sub text DEFAULT ''::text NOT NULL,
    agent text DEFAULT ''::text NOT NULL
);


--
-- Name: meeting_turns; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.meeting_turns (
    id integer NOT NULL,
    meeting_id text NOT NULL,
    round_number integer NOT NULL,
    turn_order integer NOT NULL,
    agent text NOT NULL,
    role text DEFAULT 'assistant'::text NOT NULL,
    content text DEFAULT ''::text,
    thinking text DEFAULT ''::text,
    tool_summary text DEFAULT '[]'::text,
    session_id text,
    cost_usd real DEFAULT 0,
    created_at text NOT NULL
);


--
-- Name: meeting_turns_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.meeting_turns_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: meeting_turns_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.meeting_turns_id_seq OWNED BY public.meeting_turns.id;


--
-- Name: meetings; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.meetings (
    id text NOT NULL,
    topic text NOT NULL,
    participants text DEFAULT '[]'::text NOT NULL,
    active_participants text DEFAULT '[]'::text NOT NULL,
    moderator text NOT NULL,
    strategy text DEFAULT 'round_robin'::text NOT NULL,
    max_turns integer DEFAULT 30 NOT NULL,
    current_round integer DEFAULT 0 NOT NULL,
    status text DEFAULT 'pending'::text NOT NULL,
    parent_chat_id text NOT NULL,
    parent_session_id text,
    parent_run_id text,
    scope text DEFAULT 'user'::text NOT NULL,
    created_by text,
    summary text DEFAULT ''::text,
    cost_usd real DEFAULT 0,
    created_at text NOT NULL,
    concluded_at text
);


--
-- Name: memory_settings; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.memory_settings (
    id integer DEFAULT 1 NOT NULL,
    user_memory_enabled boolean DEFAULT true NOT NULL,
    agent_memory_enabled boolean DEFAULT true NOT NULL,
    inline_budget_bytes integer DEFAULT 8192 NOT NULL,
    nudge_turns integer DEFAULT 10 NOT NULL,
    topic_grow_cap_bytes integer DEFAULT 32768 NOT NULL,
    entry_cap_bytes integer DEFAULT 2048 NOT NULL,
    CONSTRAINT memory_settings_id_check CHECK ((id = 1))
);


--
-- Name: notebook_entries; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.notebook_entries (
    id text NOT NULL,
    agent text NOT NULL,
    author_sub text,
    surface text DEFAULT ''::text NOT NULL,
    text text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    deleted_at timestamp with time zone,
    deleted_by text,
    CONSTRAINT notebook_entries_text_len CHECK (((char_length(text) <= 1200) AND ((char_length(text) >= 1) OR (deleted_at IS NOT NULL))))
);


--
-- Name: notification_deliveries; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.notification_deliveries (
    id text NOT NULL,
    notification_id text,
    user_sub text NOT NULL,
    title text NOT NULL,
    body text NOT NULL,
    severity text NOT NULL,
    scope text NOT NULL,
    source text NOT NULL,
    delivered_at text NOT NULL,
    read boolean DEFAULT false,
    dismissed boolean DEFAULT false,
    read_at text,
    dismissed_at text,
    agent_slug text,
    chat_id text,
    href text DEFAULT ''::text NOT NULL
);


--
-- Name: notifications; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.notifications (
    id text NOT NULL,
    title text NOT NULL,
    body text NOT NULL,
    severity text DEFAULT 'info'::text NOT NULL,
    scope text DEFAULT 'user'::text NOT NULL,
    target text,
    source text NOT NULL,
    source_id text,
    notification_type text NOT NULL,
    schedule text,
    run_at text,
    interval_seconds integer,
    created_by text,
    created_at text NOT NULL,
    enabled boolean DEFAULT true,
    fired_count integer DEFAULT 0,
    last_fired_at text,
    agent_slug text,
    chat_id text,
    user_tz text,
    community_template text,
    community_template_item_slug text,
    transferred_from text DEFAULT ''::text NOT NULL,
    transferred_at text DEFAULT ''::text NOT NULL,
    audience text DEFAULT 'viewer'::text NOT NULL,
    CONSTRAINT notifications_audience_check CHECK ((audience = ANY (ARRAY['manager'::text, 'editor'::text, 'contributor'::text, 'viewer'::text])))
);


--
-- Name: oauth_bearer_allowlist; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.oauth_bearer_allowlist (
    id integer NOT NULL,
    provider_id text NOT NULL,
    host_pattern text NOT NULL,
    added_by text DEFAULT 'system'::text NOT NULL,
    added_at text NOT NULL,
    source text DEFAULT 'admin'::text NOT NULL
);


--
-- Name: oauth_bearer_allowlist_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.oauth_bearer_allowlist_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: oauth_bearer_allowlist_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.oauth_bearer_allowlist_id_seq OWNED BY public.oauth_bearer_allowlist.id;


--
-- Name: oauth_bearer_allowlist_mcp_approved; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.oauth_bearer_allowlist_mcp_approved (
    mcp_name text NOT NULL,
    provider_id text NOT NULL,
    host_pattern text NOT NULL,
    via text NOT NULL,
    approved_by text DEFAULT ''::text NOT NULL,
    approved_at text NOT NULL
);


--
-- Name: oauth_bearer_allowlist_mcp_origin; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.oauth_bearer_allowlist_mcp_origin (
    mcp_name text NOT NULL,
    via text NOT NULL,
    recorded_at text NOT NULL
);


--
-- Name: oauth_bearer_allowlist_seeded; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.oauth_bearer_allowlist_seeded (
    provider_id text NOT NULL,
    host_pattern text NOT NULL,
    seeded_at text NOT NULL
);


--
-- Name: oauth_client_registrations; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.oauth_client_registrations (
    id integer NOT NULL,
    issuer text NOT NULL,
    redirect_uri text NOT NULL,
    registration_endpoint text NOT NULL,
    client_id text NOT NULL,
    client_secret_enc text DEFAULT ''::text NOT NULL,
    client_secret_expires_at text DEFAULT ''::text NOT NULL,
    token_endpoint_auth_method text DEFAULT 'none'::text NOT NULL,
    registration_client_uri text DEFAULT ''::text NOT NULL,
    registration_access_token_enc text DEFAULT ''::text NOT NULL,
    client_name text DEFAULT ''::text NOT NULL,
    scope text DEFAULT ''::text NOT NULL,
    created_at text NOT NULL,
    last_used_at text DEFAULT ''::text NOT NULL,
    revoked_at text DEFAULT ''::text NOT NULL,
    revoked_reason text DEFAULT ''::text NOT NULL,
    requested_auth_method text DEFAULT ''::text NOT NULL,
    resources text DEFAULT ''::text NOT NULL
);


--
-- Name: oauth_client_registrations_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.oauth_client_registrations_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: oauth_client_registrations_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.oauth_client_registrations_id_seq OWNED BY public.oauth_client_registrations.id;


--
-- Name: outside_notes; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.outside_notes (
    id integer NOT NULL,
    agent text NOT NULL,
    identity_id text DEFAULT ''::text NOT NULL,
    chat_id text NOT NULL,
    day text NOT NULL,
    text text NOT NULL
);


--
-- Name: outside_notes_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.outside_notes_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: outside_notes_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.outside_notes_id_seq OWNED BY public.outside_notes.id;


--
-- Name: phone_call_log; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.phone_call_log (
    id integer NOT NULL,
    route_id text,
    route_name text DEFAULT ''::text NOT NULL,
    phone_server_id integer,
    agent text DEFAULT ''::text NOT NULL,
    direction text NOT NULL,
    from_number text DEFAULT ''::text NOT NULL,
    to_number text DEFAULT ''::text NOT NULL,
    transport text DEFAULT ''::text NOT NULL,
    call_uuid text DEFAULT ''::text NOT NULL,
    outcome text NOT NULL,
    pin_attempts integer DEFAULT 0 NOT NULL,
    started_at text NOT NULL,
    ended_at text,
    duration_s integer,
    session_id text DEFAULT ''::text NOT NULL,
    identity text DEFAULT ''::text NOT NULL,
    tools_run jsonb DEFAULT '[]'::jsonb NOT NULL,
    created_at text NOT NULL,
    CONSTRAINT phone_call_log_direction_check CHECK ((direction = ANY (ARRAY['inbound'::text, 'outbound'::text])))
);


--
-- Name: phone_call_log_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.phone_call_log_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: phone_call_log_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.phone_call_log_id_seq OWNED BY public.phone_call_log.id;


--
-- Name: phone_routes; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.phone_routes (
    id text NOT NULL,
    direction text NOT NULL,
    name text DEFAULT ''::text NOT NULL,
    agent text NOT NULL,
    language text DEFAULT 'en'::text NOT NULL,
    llm_mode text DEFAULT 'proxy'::text NOT NULL,
    phone_server_id integer NOT NULL,
    stt_provider_id integer,
    tts_provider_id integer,
    greeting text DEFAULT ''::text NOT NULL,
    phone_context_override text DEFAULT ''::text NOT NULL,
    backchannel_mode text DEFAULT 'on'::text NOT NULL,
    thinking_filler_mode text DEFAULT 'on'::text NOT NULL,
    background_sound text DEFAULT 'off'::text NOT NULL,
    enabled boolean DEFAULT true NOT NULL,
    audiosocket_uuid text,
    did text,
    ami_caller_id text DEFAULT ''::text NOT NULL,
    ami_outbound_context text DEFAULT ''::text NOT NULL,
    dial_prefix text DEFAULT ''::text NOT NULL,
    adapter_data jsonb DEFAULT '{}'::jsonb NOT NULL,
    trigger_slug text,
    identity_mode text DEFAULT 'caller'::text NOT NULL,
    identity_user_sub text,
    role text DEFAULT 'viewer'::text NOT NULL,
    remember_callers boolean DEFAULT true NOT NULL,
    line_tools jsonb DEFAULT '[]'::jsonb NOT NULL,
    transfer_targets jsonb DEFAULT '[]'::jsonb NOT NULL,
    language_detect boolean DEFAULT false NOT NULL,
    voice_id text DEFAULT ''::text NOT NULL,
    created_at text NOT NULL,
    updated_at text NOT NULL,
    CONSTRAINT phone_routes_backchannel_mode_check CHECK ((backchannel_mode = ANY (ARRAY['on'::text, 'off'::text]))),
    CONSTRAINT phone_routes_direction_check CHECK ((direction = ANY (ARRAY['inbound'::text, 'outbound'::text]))),
    CONSTRAINT phone_routes_identity_mode_check CHECK ((identity_mode = ANY (ARRAY['caller'::text, 'shared'::text, 'user'::text, 'agent'::text]))),
    CONSTRAINT phone_routes_role_check CHECK ((role = ANY (ARRAY['viewer'::text, 'editor'::text, 'manager'::text]))),
    CONSTRAINT phone_routes_thinking_filler_mode_check CHECK ((thinking_filler_mode = ANY (ARRAY['on'::text, 'off'::text])))
);


--
-- Name: phone_servers; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.phone_servers (
    id integer NOT NULL,
    name text NOT NULL,
    adapter_type text NOT NULL,
    host text DEFAULT ''::text NOT NULL,
    credentials jsonb DEFAULT '{}'::jsonb NOT NULL,
    config jsonb DEFAULT '{}'::jsonb NOT NULL,
    bootstrap_status text DEFAULT 'pending'::text NOT NULL,
    bootstrap_log text DEFAULT ''::text NOT NULL,
    last_health_check text,
    last_health_status text DEFAULT 'unknown'::text NOT NULL,
    last_health_detail text DEFAULT ''::text NOT NULL,
    is_default boolean DEFAULT false NOT NULL,
    created_at text NOT NULL,
    updated_at text NOT NULL,
    CONSTRAINT phone_servers_adapter_type_check CHECK ((adapter_type = ANY (ARRAY['asterisk_manual'::text, 'asterisk_freepbx'::text, 'twilio'::text, 'three_cx'::text]))),
    CONSTRAINT phone_servers_bootstrap_status_check CHECK ((bootstrap_status = ANY (ARRAY['pending'::text, 'snippet_provided'::text, 'verified'::text, 'failed'::text, 'drift'::text])))
);


--
-- Name: phone_servers_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.phone_servers_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: phone_servers_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.phone_servers_id_seq OWNED BY public.phone_servers.id;


--
-- Name: pinned_app_user_hides; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.pinned_app_user_hides (
    app_id text NOT NULL,
    user_sub text NOT NULL,
    created_at text NOT NULL
);


--
-- Name: pinned_apps; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.pinned_apps (
    id text NOT NULL,
    agent text NOT NULL,
    owner_sub text,
    username text DEFAULT ''::text NOT NULL,
    slug text NOT NULL,
    title text DEFAULT ''::text NOT NULL,
    rel_path text NOT NULL,
    actions text DEFAULT '[]'::text NOT NULL,
    actions_approved_sig text DEFAULT ''::text NOT NULL,
    approved_by text DEFAULT ''::text NOT NULL,
    "position" integer DEFAULT 0 NOT NULL,
    hidden boolean DEFAULT false NOT NULL,
    scope_chat_id text,
    scope_project_id text,
    release_path text DEFAULT ''::text NOT NULL,
    release_sha256 text DEFAULT ''::text NOT NULL,
    kind text DEFAULT 'file'::text NOT NULL,
    deploy_state text DEFAULT 'idle'::text NOT NULL,
    deploy_requires_approval boolean DEFAULT false NOT NULL,
    pending_release integer DEFAULT 0 NOT NULL,
    files text DEFAULT ''::text NOT NULL,
    egress text DEFAULT ''::text NOT NULL,
    handlers text DEFAULT ''::text NOT NULL,
    exports text DEFAULT ''::text NOT NULL,
    bindings text DEFAULT ''::text NOT NULL,
    requires text DEFAULT ''::text NOT NULL,
    steps text DEFAULT ''::text NOT NULL,
    secrets text DEFAULT ''::text NOT NULL,
    inbound text DEFAULT ''::text NOT NULL,
    external text DEFAULT ''::text NOT NULL,
    template_ref text DEFAULT ''::text NOT NULL,
    template_state text DEFAULT ''::text NOT NULL,
    from_template text DEFAULT ''::text NOT NULL,
    from_version text DEFAULT ''::text NOT NULL,
    follows text DEFAULT ''::text NOT NULL,
    created_at text NOT NULL,
    updated_at text NOT NULL,
    CONSTRAINT pinned_apps_check CHECK (((scope_chat_id IS NULL) OR (scope_project_id IS NULL)))
);


--
-- Name: pinned_chats; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.pinned_chats (
    user_sub text NOT NULL,
    chat_id text NOT NULL,
    pinned_at text NOT NULL
);


--
-- Name: pinned_files; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.pinned_files (
    id text NOT NULL,
    agent text NOT NULL,
    rel_path text NOT NULL,
    title text DEFAULT ''::text NOT NULL,
    scope_chat_id text,
    scope_project_id text,
    created_at text NOT NULL,
    updated_at text NOT NULL,
    CONSTRAINT pinned_files_check CHECK (((scope_chat_id IS NULL) <> (scope_project_id IS NULL)))
);


--
-- Name: platform_settings; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.platform_settings (
    key text NOT NULL,
    value text DEFAULT ''::text NOT NULL
);


--
-- Name: push_subscriptions; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.push_subscriptions (
    id text NOT NULL,
    user_sub text NOT NULL,
    platform text NOT NULL,
    subscription_data text NOT NULL,
    created_at text NOT NULL,
    updated_at text NOT NULL
);


--
-- Name: recover_bin; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.recover_bin (
    entry_id text NOT NULL,
    agent_slug text NOT NULL,
    rel_path text NOT NULL,
    original_name text NOT NULL,
    reason text NOT NULL,
    scope text NOT NULL,
    owner_sub text DEFAULT ''::text NOT NULL,
    binned_at text NOT NULL,
    file_hash text NOT NULL,
    size bigint NOT NULL,
    expires_at text NOT NULL,
    CONSTRAINT recover_bin_reason_check CHECK ((reason = ANY (ARRAY['deleted'::text, 'conflict'::text]))),
    CONSTRAINT recover_bin_scope_check CHECK ((scope = ANY (ARRAY['user'::text, 'shared'::text])))
);


--
-- Name: remote_machines; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.remote_machines (
    id text NOT NULL,
    name text NOT NULL,
    status text DEFAULT 'offline'::text NOT NULL,
    last_seen text,
    registered_by text,
    pairing_scope text DEFAULT 'admin'::text NOT NULL,
    pairing_token_hash text,
    pairing_token_created_at text,
    machine_secret_hash text,
    capabilities text DEFAULT '{}'::text NOT NULL,
    created_at text NOT NULL,
    auto_update_enabled boolean DEFAULT true NOT NULL,
    satellite_version text,
    last_update_at text,
    last_update_error text,
    pending_update boolean DEFAULT false NOT NULL,
    update_rollback_count integer DEFAULT 0 NOT NULL,
    update_rollback_target text,
    allow_full_fs boolean DEFAULT false NOT NULL,
    device_grants text DEFAULT '[]'::text NOT NULL,
    browser_mode text DEFAULT 'dedicated'::text NOT NULL,
    browser_extension_token_enc text,
    browser_unattended boolean DEFAULT false NOT NULL,
    offline_alerted boolean DEFAULT false NOT NULL,
    paused boolean DEFAULT false NOT NULL,
    max_sessions integer,
    browser_profile text DEFAULT ''::text NOT NULL,
    compute_address text DEFAULT ''::text NOT NULL,
    compute_address_locked boolean DEFAULT false NOT NULL,
    all_roles_run_here boolean DEFAULT false NOT NULL,
    CONSTRAINT remote_machines_owner_check CHECK (((registered_by IS NOT NULL) OR (pairing_scope = 'compute'::text)))
);


--
-- Name: removed_compute_machines; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.removed_compute_machines (
    id text NOT NULL,
    secret_hash text NOT NULL,
    removed_at text NOT NULL
);


--
-- Name: reply_reports; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.reply_reports (
    id integer NOT NULL,
    reporter_sub text NOT NULL,
    chat_id text,
    message_id integer NOT NULL,
    agent text DEFAULT ''::text NOT NULL,
    reason text NOT NULL,
    note text DEFAULT ''::text NOT NULL,
    reply_text text DEFAULT ''::text NOT NULL,
    chat_title text DEFAULT ''::text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    notified_at timestamp with time zone,
    dismissed_at timestamp with time zone,
    dismissed_by text DEFAULT ''::text NOT NULL,
    handled_at timestamp with time zone,
    handled_by text DEFAULT ''::text NOT NULL
);


--
-- Name: reply_reports_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.reply_reports_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: reply_reports_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.reply_reports_id_seq OWNED BY public.reply_reports.id;


--
-- Name: retired_usernames; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.retired_usernames (
    username text NOT NULL,
    sub text NOT NULL,
    retired_at text NOT NULL,
    archived_at text DEFAULT ''::text NOT NULL
);


--
-- Name: revoked_session_ids; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.revoked_session_ids (
    id text NOT NULL,
    user_sub text NOT NULL,
    expires_at double precision NOT NULL,
    revoked_at text NOT NULL
);


--
-- Name: schema_meta; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.schema_meta (
    id smallint NOT NULL,
    created_by text DEFAULT ''::text NOT NULL,
    last_migrated_by text NOT NULL,
    last_migrated_at timestamp with time zone NOT NULL,
    upgraded_from text DEFAULT ''::text NOT NULL,
    CONSTRAINT schema_meta_id_check CHECK ((id = 1))
);


--
-- Name: service_agent_bindings; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.service_agent_bindings (
    id integer NOT NULL,
    mcp_name text NOT NULL,
    agent_name text NOT NULL,
    account_label text NOT NULL,
    account_owner_sub text DEFAULT ''::text NOT NULL,
    set_by text DEFAULT ''::text NOT NULL,
    set_at text NOT NULL,
    installation_id text DEFAULT ''::text NOT NULL,
    repositories text DEFAULT '[]'::text NOT NULL,
    read_only boolean DEFAULT false NOT NULL,
    is_default boolean DEFAULT false NOT NULL
);


--
-- Name: service_agent_bindings_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.service_agent_bindings_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: service_agent_bindings_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.service_agent_bindings_id_seq OWNED BY public.service_agent_bindings.id;


--
-- Name: set_installs; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.set_installs (
    id text NOT NULL,
    set_slug text NOT NULL,
    set_version text DEFAULT ''::text NOT NULL,
    department_name text NOT NULL,
    department_id text DEFAULT ''::text NOT NULL,
    started_by text NOT NULL,
    status text NOT NULL,
    members jsonb DEFAULT '[]'::jsonb NOT NULL,
    lines jsonb DEFAULT '[]'::jsonb NOT NULL,
    started_at text NOT NULL,
    ended_at text,
    not_done jsonb DEFAULT '[]'::jsonb NOT NULL,
    CONSTRAINT set_installs_status_check CHECK ((status = ANY (ARRAY['running'::text, 'done'::text, 'failed'::text, 'interrupted'::text])))
);


--
-- Name: share_placement_hides; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.share_placement_hides (
    app_id text NOT NULL,
    agent text NOT NULL,
    user_sub text NOT NULL,
    created_at text NOT NULL
);


--
-- Name: shares; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.shares (
    id text NOT NULL,
    target_kind text NOT NULL,
    app_id text,
    chat_id text,
    scope text NOT NULL,
    grantee_kind text DEFAULT 'person'::text NOT NULL,
    grantee_sub text,
    grantee_agent text,
    grantee_department text,
    role_cap text DEFAULT 'viewer'::text NOT NULL,
    decision text DEFAULT 'pending'::text NOT NULL,
    decided_by text,
    decided_at text,
    placed_agent text,
    hidden_by_grantee boolean DEFAULT false NOT NULL,
    token_hash text,
    password_hash text DEFAULT ''::text NOT NULL,
    public boolean DEFAULT false NOT NULL,
    allow_actions boolean DEFAULT false NOT NULL,
    include_tools boolean DEFAULT false NOT NULL,
    state text DEFAULT 'active'::text NOT NULL,
    expires_at text,
    revoked_at text,
    created_by text NOT NULL,
    created_at text NOT NULL,
    last_access_at text,
    access_count integer DEFAULT 0 NOT NULL,
    actions_today integer DEFAULT 0 NOT NULL,
    actions_day text DEFAULT ''::text NOT NULL,
    snapshot_ref text DEFAULT ''::text NOT NULL,
    CONSTRAINT shares_check CHECK ((((target_kind = 'app'::text) AND (app_id IS NOT NULL) AND (chat_id IS NULL)) OR ((target_kind = 'chat'::text) AND (chat_id IS NOT NULL) AND (app_id IS NULL)))),
    CONSTRAINT shares_decision_check CHECK ((decision = ANY (ARRAY[''::text, 'pending'::text, 'accepted'::text, 'declined'::text]))),
    CONSTRAINT shares_grantee_check CHECK ((((scope = 'external'::text) AND (grantee_sub IS NULL) AND (grantee_agent IS NULL) AND (grantee_department IS NULL)) OR ((scope = 'internal'::text) AND (grantee_kind = 'person'::text) AND (grantee_sub IS NOT NULL) AND (grantee_agent IS NULL) AND (grantee_department IS NULL)) OR ((scope = 'internal'::text) AND (grantee_kind = 'agent'::text) AND (target_kind = 'app'::text) AND (grantee_agent IS NOT NULL) AND (grantee_agent <> ''::text) AND (grantee_sub IS NULL) AND (grantee_department IS NULL)) OR ((scope = 'internal'::text) AND (grantee_kind = 'department'::text) AND (target_kind = 'app'::text) AND (grantee_department IS NOT NULL) AND (grantee_department <> ''::text) AND (grantee_sub IS NULL) AND (grantee_agent IS NULL)))),
    CONSTRAINT shares_grantee_kind_check CHECK ((grantee_kind = ANY (ARRAY[''::text, 'person'::text, 'agent'::text, 'department'::text]))),
    CONSTRAINT shares_role_cap_check CHECK ((role_cap = ANY (ARRAY['manager'::text, 'editor'::text, 'contributor'::text, 'viewer'::text]))),
    CONSTRAINT shares_scope_check CHECK ((scope = ANY (ARRAY['internal'::text, 'external'::text]))),
    CONSTRAINT shares_state_check CHECK ((state = ANY (ARRAY['active'::text, 'suspended'::text]))),
    CONSTRAINT shares_target_kind_check CHECK ((target_kind = ANY (ARRAY['app'::text, 'chat'::text])))
);


--
-- Name: ssh_hosts; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.ssh_hosts (
    id integer NOT NULL,
    name text NOT NULL,
    host text NOT NULL,
    port integer DEFAULT 22 NOT NULL,
    username text NOT NULL,
    key_name text DEFAULT ''::text NOT NULL,
    agents text DEFAULT '[]'::text NOT NULL,
    created_at text NOT NULL,
    updated_at text NOT NULL
);


--
-- Name: ssh_hosts_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.ssh_hosts_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: ssh_hosts_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.ssh_hosts_id_seq OWNED BY public.ssh_hosts.id;


--
-- Name: storage_quota_alerts; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.storage_quota_alerts (
    scope_key text NOT NULL,
    metric text NOT NULL,
    threshold integer NOT NULL,
    fired_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: storage_quota_projects; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.storage_quota_projects (
    scope_key text NOT NULL,
    agent_slug text NOT NULL,
    scope_type text NOT NULL,
    username text,
    project_id bigint NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: subscription_pool_caps; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.subscription_pool_caps (
    scope text NOT NULL,
    target text NOT NULL,
    week_pct real,
    day_pct real,
    week_usd real,
    day_usd real,
    on_reached text DEFAULT 'stop'::text NOT NULL,
    updated_at text NOT NULL,
    updated_by text DEFAULT ''::text NOT NULL
);


--
-- Name: subscription_rests; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.subscription_rests (
    account_id text NOT NULL,
    scope text DEFAULT ''::text NOT NULL,
    until_at double precision NOT NULL,
    rested_at double precision NOT NULL,
    window_key text DEFAULT ''::text NOT NULL,
    hard boolean DEFAULT false NOT NULL
);


--
-- Name: subscription_session_bindings; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.subscription_session_bindings (
    session_id text NOT NULL,
    subscription_id text NOT NULL,
    layer text DEFAULT ''::text NOT NULL,
    user_sub text,
    scope_key text DEFAULT ''::text NOT NULL,
    bound_at text NOT NULL,
    model text
);


--
-- Name: subscription_window_alerts; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.subscription_window_alerts (
    subscription_id text NOT NULL,
    window_key text NOT NULL,
    threshold integer NOT NULL,
    resets_at text NOT NULL,
    fired_at text NOT NULL
);


--
-- Name: subscription_window_samples; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.subscription_window_samples (
    id integer NOT NULL,
    subscription_id text NOT NULL,
    observed_at text NOT NULL,
    source text NOT NULL,
    five_hour_pct real,
    five_hour_resets_at text,
    seven_day_pct real,
    seven_day_resets_at text,
    data jsonb DEFAULT '{}'::jsonb NOT NULL,
    hint boolean DEFAULT false NOT NULL
);


--
-- Name: subscription_window_samples_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.subscription_window_samples_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: subscription_window_samples_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.subscription_window_samples_id_seq OWNED BY public.subscription_window_samples.id;


--
-- Name: sync_state; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.sync_state (
    machine_id text NOT NULL,
    agent_slug text NOT NULL,
    rel_path text NOT NULL,
    base_hash text NOT NULL,
    base_mtime double precision DEFAULT 0 NOT NULL,
    updated_at text NOT NULL
);


--
-- Name: task_runs; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.task_runs (
    id text NOT NULL,
    task_id text NOT NULL,
    agent text NOT NULL,
    trigger_type text NOT NULL,
    trigger_source text,
    status text NOT NULL,
    started_at text,
    completed_at text,
    duration_ms integer,
    prompt_preview text,
    output_text text,
    error_message text,
    session_id text,
    prompt_text text,
    task_type text,
    cost_usd real DEFAULT 0,
    chat_id text,
    scope text DEFAULT 'agent'::text,
    created_by text,
    execution_target text DEFAULT 'local'::text NOT NULL,
    background_pending integer DEFAULT 0 NOT NULL,
    spender_sub text
);


--
-- Name: triggers; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.triggers (
    id text NOT NULL,
    slug text NOT NULL,
    name text NOT NULL,
    scope text NOT NULL,
    agent text NOT NULL,
    created_by text NOT NULL,
    task_id text,
    notify_enabled boolean DEFAULT false,
    notify_severity text DEFAULT 'info'::text,
    notify_title text,
    notify_body text,
    notify_target_scope text,
    notify_target text,
    debounce_seconds integer DEFAULT 0,
    enabled boolean DEFAULT true,
    fired_count integer DEFAULT 0,
    last_fired_at text,
    last_error text,
    subscription_id text,
    event_filter jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at text NOT NULL,
    updated_at text NOT NULL,
    community_template text,
    community_template_item_slug text,
    app_id text,
    handler text,
    transferred_from text DEFAULT ''::text NOT NULL,
    transferred_at text DEFAULT ''::text NOT NULL,
    notify_audience text DEFAULT 'editor'::text NOT NULL,
    CONSTRAINT triggers_notify_audience_check CHECK ((notify_audience = ANY (ARRAY['manager'::text, 'editor'::text, 'contributor'::text, 'viewer'::text])))
);


--
-- Name: usage_limits; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.usage_limits (
    id integer NOT NULL,
    limit_type text NOT NULL,
    target text NOT NULL,
    period text NOT NULL,
    cost_limit_usd real,
    updated_at text NOT NULL,
    updated_by text NOT NULL
);


--
-- Name: usage_limits_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.usage_limits_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: usage_limits_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.usage_limits_id_seq OWNED BY public.usage_limits.id;


--
-- Name: usage_records; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.usage_records (
    id integer NOT NULL,
    user_sub text,
    agent text NOT NULL,
    scope text DEFAULT 'user'::text NOT NULL,
    source_type text NOT NULL,
    source_id text,
    cost_usd real DEFAULT 0 NOT NULL,
    input_tokens integer DEFAULT 0,
    output_tokens integer DEFAULT 0,
    cache_read integer DEFAULT 0,
    cache_write integer DEFAULT 0,
    message_count integer DEFAULT 0,
    provider text DEFAULT 'anthropic'::text,
    source_key text DEFAULT 'default'::text,
    model text DEFAULT ''::text,
    audio_seconds numeric(10,2),
    billing_unit text,
    created_at text NOT NULL
);


--
-- Name: usage_records_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.usage_records_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: usage_records_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.usage_records_id_seq OWNED BY public.usage_records.id;


--
-- Name: user_agents; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.user_agents (
    sub text NOT NULL,
    agent text NOT NULL,
    assigned_at text NOT NULL,
    assigned_by text NOT NULL,
    agent_role text DEFAULT 'viewer'::text,
    CONSTRAINT user_agents_agent_role_check CHECK ((agent_role = ANY (ARRAY['manager'::text, 'editor'::text, 'contributor'::text, 'viewer'::text])))
);


--
-- Name: user_api_key_created; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.user_api_key_created (
    key_id text NOT NULL,
    kind text NOT NULL,
    ref text NOT NULL,
    label text DEFAULT ''::text NOT NULL,
    agent text DEFAULT ''::text NOT NULL,
    created_at text NOT NULL
);


--
-- Name: user_api_key_requests; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.user_api_key_requests (
    key_id text NOT NULL,
    request_id text NOT NULL,
    chat_id text NOT NULL,
    message_id integer,
    created_at text NOT NULL
);


--
-- Name: user_api_keys; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.user_api_keys (
    id text NOT NULL,
    user_sub text NOT NULL,
    name text NOT NULL,
    key_hash text NOT NULL,
    prefix text NOT NULL,
    permissions jsonb NOT NULL,
    created_at text NOT NULL,
    last_used_at text,
    revoked_at text,
    agents jsonb DEFAULT '[]'::jsonb NOT NULL,
    expires_at text,
    run_without_asking boolean DEFAULT false NOT NULL
);


--
-- Name: user_audio_prefs; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.user_audio_prefs (
    user_sub text NOT NULL,
    stt_mode text DEFAULT 'auto'::text NOT NULL,
    tts_mode text DEFAULT 'auto'::text NOT NULL,
    tts_voice_map jsonb DEFAULT '{}'::jsonb NOT NULL,
    stt_language text,
    wake_word_enabled boolean DEFAULT false NOT NULL,
    updated_at text NOT NULL,
    CONSTRAINT user_audio_prefs_stt_mode_check CHECK ((stt_mode = ANY (ARRAY['native'::text, 'platform'::text, 'auto'::text]))),
    CONSTRAINT user_audio_prefs_tts_mode_check CHECK ((tts_mode = ANY (ARRAY['native'::text, 'platform'::text, 'auto'::text])))
);


--
-- Name: user_credential_accounts; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.user_credential_accounts (
    id integer NOT NULL,
    user_sub text NOT NULL,
    mcp_name text NOT NULL,
    account_label text NOT NULL,
    display_email text DEFAULT ''::text NOT NULL,
    is_default boolean DEFAULT false NOT NULL,
    created_at text NOT NULL,
    meta text DEFAULT ''::text NOT NULL
);


--
-- Name: user_credential_accounts_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.user_credential_accounts_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: user_credential_accounts_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.user_credential_accounts_id_seq OWNED BY public.user_credential_accounts.id;


--
-- Name: user_credentials; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.user_credentials (
    id integer NOT NULL,
    user_sub text NOT NULL,
    mcp_name text NOT NULL,
    account_label text DEFAULT 'default'::text NOT NULL,
    credential_key text NOT NULL,
    credential_value_enc text NOT NULL,
    created_at text NOT NULL,
    updated_at text NOT NULL
);


--
-- Name: user_credentials_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.user_credentials_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: user_credentials_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.user_credentials_id_seq OWNED BY public.user_credentials.id;


--
-- Name: user_remote_targets; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.user_remote_targets (
    user_sub text NOT NULL,
    machine_id text NOT NULL,
    agent_slug text DEFAULT ''::text NOT NULL,
    added_at text NOT NULL
);


--
-- Name: user_ui_prefs; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.user_ui_prefs (
    user_sub text NOT NULL,
    data jsonb DEFAULT '{}'::jsonb NOT NULL,
    updated_at text NOT NULL
);


--
-- Name: users; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.users (
    sub text NOT NULL,
    email text NOT NULL,
    name text NOT NULL,
    role text NOT NULL,
    created_at text NOT NULL,
    last_login text NOT NULL,
    default_agent text DEFAULT ''::text,
    username text DEFAULT ''::text,
    display_name text DEFAULT ''::text,
    allow_platform_auth boolean DEFAULT false NOT NULL,
    password_hash text,
    auth_provider text DEFAULT 'local'::text,
    totp_secret_enc text,
    totp_enabled boolean DEFAULT false,
    totp_recovery_enc text,
    failed_login_attempts integer DEFAULT 0,
    last_failed_login text,
    locked_until text,
    local_only boolean DEFAULT false,
    must_change_password boolean DEFAULT false,
    is_owner boolean DEFAULT false,
    password_changed_at text,
    default_agents_assigned boolean DEFAULT false NOT NULL,
    token_epoch_at text,
    totp_last_step bigint DEFAULT 0 NOT NULL,
    CONSTRAINT users_role_check CHECK ((role = ANY (ARRAY['admin'::text, 'creator'::text, 'member'::text])))
);


--
-- Name: webauthn_credentials; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.webauthn_credentials (
    credential_id text NOT NULL,
    user_sub text NOT NULL,
    public_key text NOT NULL,
    sign_count bigint DEFAULT 0 NOT NULL,
    name text DEFAULT ''::text NOT NULL,
    transports text DEFAULT '[]'::text NOT NULL,
    created_at text NOT NULL,
    last_used text
);


--
-- Name: webhook_subscriptions; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.webhook_subscriptions (
    id text NOT NULL,
    scope text NOT NULL,
    owner text NOT NULL,
    agent text,
    mcp_name text NOT NULL,
    provider_id text NOT NULL,
    account_label text NOT NULL,
    vendor_target text NOT NULL,
    vendor_subscription_id text,
    selected_events jsonb DEFAULT '[]'::jsonb NOT NULL,
    selected_subevents jsonb DEFAULT '{}'::jsonb NOT NULL,
    signing_secret_enc text NOT NULL,
    status text DEFAULT 'creating'::text NOT NULL,
    last_error text,
    last_event_at text,
    event_count integer DEFAULT 0 NOT NULL,
    expires_at text,
    created_by text NOT NULL,
    created_at text NOT NULL,
    updated_at text NOT NULL,
    delivery_mode text DEFAULT 'vendor'::text NOT NULL,
    target_kind text DEFAULT ''::text NOT NULL
);


--
-- Name: agent_account_bindings id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_account_bindings ALTER COLUMN id SET DEFAULT nextval('public.agent_account_bindings_id_seq'::regclass);


--
-- Name: audio_providers id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.audio_providers ALTER COLUMN id SET DEFAULT nextval('public.audio_providers_id_seq'::regclass);


--
-- Name: chat_cut_turns id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.chat_cut_turns ALTER COLUMN id SET DEFAULT nextval('public.chat_cut_turns_id_seq'::regclass);


--
-- Name: chat_input_queue id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.chat_input_queue ALTER COLUMN id SET DEFAULT nextval('public.chat_input_queue_id_seq'::regclass);


--
-- Name: chat_messages id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.chat_messages ALTER COLUMN id SET DEFAULT nextval('public.chat_messages_id_seq'::regclass);


--
-- Name: chat_plans id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.chat_plans ALTER COLUMN id SET DEFAULT nextval('public.chat_plans_id_seq'::regclass);


--
-- Name: execution_layer_models id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.execution_layer_models ALTER COLUMN id SET DEFAULT nextval('public.execution_layer_models_id_seq'::regclass);


--
-- Name: infra_credentials id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.infra_credentials ALTER COLUMN id SET DEFAULT nextval('public.infra_credentials_id_seq'::regclass);


--
-- Name: mcp_assignment_requests id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mcp_assignment_requests ALTER COLUMN id SET DEFAULT nextval('public.mcp_assignment_requests_id_seq'::regclass);


--
-- Name: mcp_instances id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mcp_instances ALTER COLUMN id SET DEFAULT nextval('public.mcp_instances_id_seq'::regclass);


--
-- Name: meeting_turns id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.meeting_turns ALTER COLUMN id SET DEFAULT nextval('public.meeting_turns_id_seq'::regclass);


--
-- Name: oauth_bearer_allowlist id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.oauth_bearer_allowlist ALTER COLUMN id SET DEFAULT nextval('public.oauth_bearer_allowlist_id_seq'::regclass);


--
-- Name: oauth_client_registrations id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.oauth_client_registrations ALTER COLUMN id SET DEFAULT nextval('public.oauth_client_registrations_id_seq'::regclass);


--
-- Name: outside_notes id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outside_notes ALTER COLUMN id SET DEFAULT nextval('public.outside_notes_id_seq'::regclass);


--
-- Name: phone_call_log id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phone_call_log ALTER COLUMN id SET DEFAULT nextval('public.phone_call_log_id_seq'::regclass);


--
-- Name: phone_servers id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phone_servers ALTER COLUMN id SET DEFAULT nextval('public.phone_servers_id_seq'::regclass);


--
-- Name: reply_reports id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.reply_reports ALTER COLUMN id SET DEFAULT nextval('public.reply_reports_id_seq'::regclass);


--
-- Name: service_agent_bindings id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.service_agent_bindings ALTER COLUMN id SET DEFAULT nextval('public.service_agent_bindings_id_seq'::regclass);


--
-- Name: ssh_hosts id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ssh_hosts ALTER COLUMN id SET DEFAULT nextval('public.ssh_hosts_id_seq'::regclass);


--
-- Name: subscription_window_samples id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.subscription_window_samples ALTER COLUMN id SET DEFAULT nextval('public.subscription_window_samples_id_seq'::regclass);


--
-- Name: usage_limits id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.usage_limits ALTER COLUMN id SET DEFAULT nextval('public.usage_limits_id_seq'::regclass);


--
-- Name: usage_records id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.usage_records ALTER COLUMN id SET DEFAULT nextval('public.usage_records_id_seq'::regclass);


--
-- Name: user_credential_accounts id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.user_credential_accounts ALTER COLUMN id SET DEFAULT nextval('public.user_credential_accounts_id_seq'::regclass);


--
-- Name: user_credentials id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.user_credentials ALTER COLUMN id SET DEFAULT nextval('public.user_credentials_id_seq'::regclass);


--
-- Name: agent_account_bindings agent_account_bindings_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_account_bindings
    ADD CONSTRAINT agent_account_bindings_pkey PRIMARY KEY (id);


--
-- Name: agent_account_bindings agent_account_bindings_set_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_account_bindings
    ADD CONSTRAINT agent_account_bindings_set_key UNIQUE (user_sub, mcp_name, agent_name, account_label);


--
-- Name: agent_api_keys agent_api_keys_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_api_keys
    ADD CONSTRAINT agent_api_keys_pkey PRIMARY KEY (id);


--
-- Name: agent_browser_origins agent_browser_origins_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_browser_origins
    ADD CONSTRAINT agent_browser_origins_pkey PRIMARY KEY (agent_name, origin);


--
-- Name: agent_checks agent_checks_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_checks
    ADD CONSTRAINT agent_checks_pkey PRIMARY KEY (agent, owner, name);


--
-- Name: agent_delegation_targets agent_delegation_targets_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_delegation_targets
    ADD CONSTRAINT agent_delegation_targets_pkey PRIMARY KEY (agent_name, target_agent);


--
-- Name: agent_file_transfers agent_file_transfers_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_file_transfers
    ADD CONSTRAINT agent_file_transfers_pkey PRIMARY KEY (id);


--
-- Name: agent_mcps agent_mcps_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_mcps
    ADD CONSTRAINT agent_mcps_pkey PRIMARY KEY (agent_name, mcp_name);


--
-- Name: agent_memory_settings agent_memory_settings_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_memory_settings
    ADD CONSTRAINT agent_memory_settings_pkey PRIMARY KEY (agent);


--
-- Name: agent_outside_apps agent_outside_apps_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_outside_apps
    ADD CONSTRAINT agent_outside_apps_pkey PRIMARY KEY (agent_name, app_id);


--
-- Name: agent_outside agent_outside_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_outside
    ADD CONSTRAINT agent_outside_pkey PRIMARY KEY (agent_name);


--
-- Name: agent_outside_tools agent_outside_tools_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_outside_tools
    ADD CONSTRAINT agent_outside_tools_pkey PRIMARY KEY (agent_name, mcp_name, governs);


--
-- Name: agent_remote_targets agent_remote_targets_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_remote_targets
    ADD CONSTRAINT agent_remote_targets_pkey PRIMARY KEY (agent_slug, machine_id);


--
-- Name: agent_skills agent_skills_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_skills
    ADD CONSTRAINT agent_skills_pkey PRIMARY KEY (agent_name, skill_id);


--
-- Name: agents agents_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agents
    ADD CONSTRAINT agents_pkey PRIMARY KEY (slug);


--
-- Name: app_handler_deliveries app_handler_deliveries_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.app_handler_deliveries
    ADD CONSTRAINT app_handler_deliveries_pkey PRIMARY KEY (id);


--
-- Name: app_secrets app_secrets_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.app_secrets
    ADD CONSTRAINT app_secrets_pkey PRIMARY KEY (app_id, name);


--
-- Name: app_state app_state_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.app_state
    ADD CONSTRAINT app_state_pkey PRIMARY KEY (app_id);


--
-- Name: audio_providers audio_providers_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.audio_providers
    ADD CONSTRAINT audio_providers_pkey PRIMARY KEY (id);


--
-- Name: audio_providers audio_providers_provider_type_provider_name_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.audio_providers
    ADD CONSTRAINT audio_providers_provider_type_provider_name_key UNIQUE (provider_type, provider_name);


--
-- Name: card_clicks card_clicks_card_id_button_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.card_clicks
    ADD CONSTRAINT card_clicks_card_id_button_key UNIQUE (card_id, button);


--
-- Name: card_clicks card_clicks_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.card_clicks
    ADD CONSTRAINT card_clicks_pkey PRIMARY KEY (id);


--
-- Name: chat_account_choices chat_account_choices_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.chat_account_choices
    ADD CONSTRAINT chat_account_choices_pkey PRIMARY KEY (chat_id, user_sub, mcp_name);


--
-- Name: chat_cards chat_cards_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.chat_cards
    ADD CONSTRAINT chat_cards_pkey PRIMARY KEY (id);


--
-- Name: chat_cut_turns chat_cut_turns_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.chat_cut_turns
    ADD CONSTRAINT chat_cut_turns_pkey PRIMARY KEY (id);


--
-- Name: chat_input_queue chat_input_queue_chat_id_queue_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.chat_input_queue
    ADD CONSTRAINT chat_input_queue_chat_id_queue_id_key UNIQUE (chat_id, queue_id);


--
-- Name: chat_input_queue chat_input_queue_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.chat_input_queue
    ADD CONSTRAINT chat_input_queue_pkey PRIMARY KEY (id);


--
-- Name: chat_messages chat_messages_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.chat_messages
    ADD CONSTRAINT chat_messages_pkey PRIMARY KEY (id);


--
-- Name: chat_moves chat_moves_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.chat_moves
    ADD CONSTRAINT chat_moves_pkey PRIMARY KEY (id);


--
-- Name: chat_open_turns chat_open_turns_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.chat_open_turns
    ADD CONSTRAINT chat_open_turns_pkey PRIMARY KEY (chat_id);


--
-- Name: chat_pending_rebuilds chat_pending_rebuilds_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.chat_pending_rebuilds
    ADD CONSTRAINT chat_pending_rebuilds_pkey PRIMARY KEY (chat_id);


--
-- Name: chat_plans chat_plans_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.chat_plans
    ADD CONSTRAINT chat_plans_pkey PRIMARY KEY (id);


--
-- Name: chat_reads chat_reads_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.chat_reads
    ADD CONSTRAINT chat_reads_pkey PRIMARY KEY (chat_id, user_sub);


--
-- Name: chat_search chat_search_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.chat_search
    ADD CONSTRAINT chat_search_pkey PRIMARY KEY (chat_id);


--
-- Name: chat_service_account_choices chat_service_account_choices_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.chat_service_account_choices
    ADD CONSTRAINT chat_service_account_choices_pkey PRIMARY KEY (chat_id, mcp_name);


--
-- Name: chats chats_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.chats
    ADD CONSTRAINT chats_pkey PRIMARY KEY (id);


--
-- Name: check_settings check_settings_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.check_settings
    ADD CONSTRAINT check_settings_pkey PRIMARY KEY (agent);


--
-- Name: check_verdicts check_verdicts_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.check_verdicts
    ADD CONSTRAINT check_verdicts_pkey PRIMARY KEY (id);


--
-- Name: conversation_records conversation_records_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.conversation_records
    ADD CONSTRAINT conversation_records_pkey PRIMARY KEY (chat_id);


--
-- Name: delegate_result_files delegate_result_files_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.delegate_result_files
    ADD CONSTRAINT delegate_result_files_pkey PRIMARY KEY (id);


--
-- Name: department_levels department_levels_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.department_levels
    ADD CONSTRAINT department_levels_pkey PRIMARY KEY (id);


--
-- Name: department_set_members department_set_members_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.department_set_members
    ADD CONSTRAINT department_set_members_pkey PRIMARY KEY (department_id, template);


--
-- Name: departments departments_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.departments
    ADD CONSTRAINT departments_pkey PRIMARY KEY (id);


--
-- Name: dynamic_tasks dynamic_tasks_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.dynamic_tasks
    ADD CONSTRAINT dynamic_tasks_pkey PRIMARY KEY (id);


--
-- Name: engine_switch_leftovers engine_switch_leftovers_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.engine_switch_leftovers
    ADD CONSTRAINT engine_switch_leftovers_pkey PRIMARY KEY (id);


--
-- Name: execution_layer_models execution_layer_models_layer_model_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.execution_layer_models
    ADD CONSTRAINT execution_layer_models_layer_model_id_key UNIQUE (layer, model_id);


--
-- Name: execution_layer_models execution_layer_models_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.execution_layer_models
    ADD CONSTRAINT execution_layer_models_pkey PRIMARY KEY (id);


--
-- Name: execution_layer_subscriptions execution_layer_subscriptions_layer_provider_auth_type_owne_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.execution_layer_subscriptions
    ADD CONSTRAINT execution_layer_subscriptions_layer_provider_auth_type_owne_key UNIQUE (layer, provider, auth_type, owner_sub, oauth_email);


--
-- Name: execution_layer_subscriptions execution_layer_subscriptions_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.execution_layer_subscriptions
    ADD CONSTRAINT execution_layer_subscriptions_pkey PRIMARY KEY (id);


--
-- Name: external_identities external_identities_agent_channel_slug_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.external_identities
    ADD CONSTRAINT external_identities_agent_channel_slug_key UNIQUE (agent, channel, slug);


--
-- Name: external_identities external_identities_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.external_identities
    ADD CONSTRAINT external_identities_pkey PRIMARY KEY (id);


--
-- Name: file_author file_author_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_author
    ADD CONSTRAINT file_author_pkey PRIMARY KEY (agent_slug, rel_path);


--
-- Name: file_tombstones file_tombstones_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.file_tombstones
    ADD CONSTRAINT file_tombstones_pkey PRIMARY KEY (agent_slug, rel_path);


--
-- Name: infra_credentials infra_credentials_mcp_name_credential_key_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.infra_credentials
    ADD CONSTRAINT infra_credentials_mcp_name_credential_key_key UNIQUE (mcp_name, credential_key);


--
-- Name: infra_credentials infra_credentials_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.infra_credentials
    ADD CONSTRAINT infra_credentials_pkey PRIMARY KEY (id);


--
-- Name: knowledge_libraries knowledge_libraries_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.knowledge_libraries
    ADD CONSTRAINT knowledge_libraries_pkey PRIMARY KEY (source_agent, subdir);


--
-- Name: knowledge_library_attachments knowledge_library_attachments_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.knowledge_library_attachments
    ADD CONSTRAINT knowledge_library_attachments_pkey PRIMARY KEY (source_agent, subdir, consumer_agent);


--
-- Name: library_mirror_state library_mirror_state_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.library_mirror_state
    ADD CONSTRAINT library_mirror_state_pkey PRIMARY KEY (consumer_agent, source_agent, sub_rel);


--
-- Name: mcp_assignment_requests mcp_assignment_requests_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mcp_assignment_requests
    ADD CONSTRAINT mcp_assignment_requests_pkey PRIMARY KEY (id);


--
-- Name: mcp_auto_update_log mcp_auto_update_log_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mcp_auto_update_log
    ADD CONSTRAINT mcp_auto_update_log_pkey PRIMARY KEY (id);


--
-- Name: mcp_config_values mcp_config_values_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mcp_config_values
    ADD CONSTRAINT mcp_config_values_pkey PRIMARY KEY (mcp_name, config_key);


--
-- Name: mcp_instances mcp_instances_mcp_name_instance_name_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mcp_instances
    ADD CONSTRAINT mcp_instances_mcp_name_instance_name_key UNIQUE (mcp_name, instance_name);


--
-- Name: mcp_instances mcp_instances_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mcp_instances
    ADD CONSTRAINT mcp_instances_pkey PRIMARY KEY (id);


--
-- Name: mcp_source_changes mcp_source_changes_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mcp_source_changes
    ADD CONSTRAINT mcp_source_changes_pkey PRIMARY KEY (mcp_name);


--
-- Name: mcp_state mcp_state_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mcp_state
    ADD CONSTRAINT mcp_state_pkey PRIMARY KEY (name);


--
-- Name: mcp_tool_labels mcp_tool_labels_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mcp_tool_labels
    ADD CONSTRAINT mcp_tool_labels_pkey PRIMARY KEY (server_name, tool_name);


--
-- Name: mcp_tool_listings mcp_tool_listings_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mcp_tool_listings
    ADD CONSTRAINT mcp_tool_listings_pkey PRIMARY KEY (agent_name, person, server_name, fingerprint);


--
-- Name: mcp_update_checks mcp_update_checks_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mcp_update_checks
    ADD CONSTRAINT mcp_update_checks_pkey PRIMARY KEY (mcp_name);


--
-- Name: media_tokens media_tokens_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.media_tokens
    ADD CONSTRAINT media_tokens_pkey PRIMARY KEY (token);


--
-- Name: meeting_turns meeting_turns_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.meeting_turns
    ADD CONSTRAINT meeting_turns_pkey PRIMARY KEY (id);


--
-- Name: meetings meetings_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.meetings
    ADD CONSTRAINT meetings_pkey PRIMARY KEY (id);


--
-- Name: memory_settings memory_settings_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.memory_settings
    ADD CONSTRAINT memory_settings_pkey PRIMARY KEY (id);


--
-- Name: notebook_entries notebook_entries_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notebook_entries
    ADD CONSTRAINT notebook_entries_pkey PRIMARY KEY (id);


--
-- Name: notification_deliveries notification_deliveries_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notification_deliveries
    ADD CONSTRAINT notification_deliveries_pkey PRIMARY KEY (id);


--
-- Name: notifications notifications_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notifications
    ADD CONSTRAINT notifications_pkey PRIMARY KEY (id);


--
-- Name: oauth_bearer_allowlist_mcp_approved oauth_bearer_allowlist_mcp_approved_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.oauth_bearer_allowlist_mcp_approved
    ADD CONSTRAINT oauth_bearer_allowlist_mcp_approved_pkey PRIMARY KEY (mcp_name, provider_id, host_pattern);


--
-- Name: oauth_bearer_allowlist_mcp_origin oauth_bearer_allowlist_mcp_origin_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.oauth_bearer_allowlist_mcp_origin
    ADD CONSTRAINT oauth_bearer_allowlist_mcp_origin_pkey PRIMARY KEY (mcp_name);


--
-- Name: oauth_bearer_allowlist oauth_bearer_allowlist_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.oauth_bearer_allowlist
    ADD CONSTRAINT oauth_bearer_allowlist_pkey PRIMARY KEY (id);


--
-- Name: oauth_bearer_allowlist_seeded oauth_bearer_allowlist_seeded_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.oauth_bearer_allowlist_seeded
    ADD CONSTRAINT oauth_bearer_allowlist_seeded_pkey PRIMARY KEY (provider_id, host_pattern);


--
-- Name: oauth_bearer_allowlist oauth_bearer_allowlist_source_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.oauth_bearer_allowlist
    ADD CONSTRAINT oauth_bearer_allowlist_source_key UNIQUE (provider_id, host_pattern, source);


--
-- Name: oauth_client_registrations oauth_client_registrations_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.oauth_client_registrations
    ADD CONSTRAINT oauth_client_registrations_pkey PRIMARY KEY (id);


--
-- Name: outside_notes outside_notes_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outside_notes
    ADD CONSTRAINT outside_notes_pkey PRIMARY KEY (id);


--
-- Name: phone_call_log phone_call_log_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phone_call_log
    ADD CONSTRAINT phone_call_log_pkey PRIMARY KEY (id);


--
-- Name: phone_routes phone_routes_audiosocket_uuid_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phone_routes
    ADD CONSTRAINT phone_routes_audiosocket_uuid_key UNIQUE (audiosocket_uuid);


--
-- Name: phone_routes phone_routes_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phone_routes
    ADD CONSTRAINT phone_routes_pkey PRIMARY KEY (id);


--
-- Name: phone_servers phone_servers_name_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phone_servers
    ADD CONSTRAINT phone_servers_name_key UNIQUE (name);


--
-- Name: phone_servers phone_servers_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phone_servers
    ADD CONSTRAINT phone_servers_pkey PRIMARY KEY (id);


--
-- Name: pinned_app_user_hides pinned_app_user_hides_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pinned_app_user_hides
    ADD CONSTRAINT pinned_app_user_hides_pkey PRIMARY KEY (app_id, user_sub);


--
-- Name: pinned_apps pinned_apps_agent_username_slug_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pinned_apps
    ADD CONSTRAINT pinned_apps_agent_username_slug_key UNIQUE (agent, username, slug);


--
-- Name: pinned_apps pinned_apps_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pinned_apps
    ADD CONSTRAINT pinned_apps_pkey PRIMARY KEY (id);


--
-- Name: pinned_chats pinned_chats_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pinned_chats
    ADD CONSTRAINT pinned_chats_pkey PRIMARY KEY (user_sub, chat_id);


--
-- Name: pinned_files pinned_files_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pinned_files
    ADD CONSTRAINT pinned_files_pkey PRIMARY KEY (id);


--
-- Name: platform_settings platform_settings_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.platform_settings
    ADD CONSTRAINT platform_settings_pkey PRIMARY KEY (key);


--
-- Name: push_subscriptions push_subscriptions_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.push_subscriptions
    ADD CONSTRAINT push_subscriptions_pkey PRIMARY KEY (id);


--
-- Name: recover_bin recover_bin_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.recover_bin
    ADD CONSTRAINT recover_bin_pkey PRIMARY KEY (entry_id);


--
-- Name: remote_machines remote_machines_name_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.remote_machines
    ADD CONSTRAINT remote_machines_name_key UNIQUE (name);


--
-- Name: remote_machines remote_machines_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.remote_machines
    ADD CONSTRAINT remote_machines_pkey PRIMARY KEY (id);


--
-- Name: removed_compute_machines removed_compute_machines_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.removed_compute_machines
    ADD CONSTRAINT removed_compute_machines_pkey PRIMARY KEY (id);


--
-- Name: reply_reports reply_reports_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.reply_reports
    ADD CONSTRAINT reply_reports_pkey PRIMARY KEY (id);


--
-- Name: reply_reports reply_reports_reporter_sub_message_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.reply_reports
    ADD CONSTRAINT reply_reports_reporter_sub_message_id_key UNIQUE (reporter_sub, message_id);


--
-- Name: retired_usernames retired_usernames_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.retired_usernames
    ADD CONSTRAINT retired_usernames_pkey PRIMARY KEY (username);


--
-- Name: revoked_session_ids revoked_session_ids_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.revoked_session_ids
    ADD CONSTRAINT revoked_session_ids_pkey PRIMARY KEY (id);


--
-- Name: schema_meta schema_meta_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.schema_meta
    ADD CONSTRAINT schema_meta_pkey PRIMARY KEY (id);


--
-- Name: service_agent_bindings service_agent_bindings_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.service_agent_bindings
    ADD CONSTRAINT service_agent_bindings_pkey PRIMARY KEY (id);


--
-- Name: service_agent_bindings service_agent_bindings_set_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.service_agent_bindings
    ADD CONSTRAINT service_agent_bindings_set_key UNIQUE (mcp_name, agent_name, account_label);


--
-- Name: set_installs set_installs_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.set_installs
    ADD CONSTRAINT set_installs_pkey PRIMARY KEY (id);


--
-- Name: share_placement_hides share_placement_hides_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.share_placement_hides
    ADD CONSTRAINT share_placement_hides_pkey PRIMARY KEY (app_id, agent, user_sub);


--
-- Name: shares shares_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.shares
    ADD CONSTRAINT shares_pkey PRIMARY KEY (id);


--
-- Name: shares shares_token_hash_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.shares
    ADD CONSTRAINT shares_token_hash_key UNIQUE (token_hash);


--
-- Name: ssh_hosts ssh_hosts_name_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ssh_hosts
    ADD CONSTRAINT ssh_hosts_name_key UNIQUE (name);


--
-- Name: ssh_hosts ssh_hosts_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ssh_hosts
    ADD CONSTRAINT ssh_hosts_pkey PRIMARY KEY (id);


--
-- Name: storage_quota_alerts storage_quota_alerts_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.storage_quota_alerts
    ADD CONSTRAINT storage_quota_alerts_pkey PRIMARY KEY (scope_key, metric, threshold);


--
-- Name: storage_quota_projects storage_quota_projects_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.storage_quota_projects
    ADD CONSTRAINT storage_quota_projects_pkey PRIMARY KEY (scope_key);


--
-- Name: storage_quota_projects storage_quota_projects_project_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.storage_quota_projects
    ADD CONSTRAINT storage_quota_projects_project_id_key UNIQUE (project_id);


--
-- Name: subscription_pool_caps subscription_pool_caps_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.subscription_pool_caps
    ADD CONSTRAINT subscription_pool_caps_pkey PRIMARY KEY (scope, target);


--
-- Name: subscription_rests subscription_rests_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.subscription_rests
    ADD CONSTRAINT subscription_rests_pkey PRIMARY KEY (account_id, scope);


--
-- Name: subscription_session_bindings subscription_session_bindings_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.subscription_session_bindings
    ADD CONSTRAINT subscription_session_bindings_pkey PRIMARY KEY (session_id);


--
-- Name: subscription_window_alerts subscription_window_alerts_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.subscription_window_alerts
    ADD CONSTRAINT subscription_window_alerts_pkey PRIMARY KEY (subscription_id, window_key, threshold);


--
-- Name: subscription_window_samples subscription_window_samples_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.subscription_window_samples
    ADD CONSTRAINT subscription_window_samples_pkey PRIMARY KEY (id);


--
-- Name: sync_state sync_state_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sync_state
    ADD CONSTRAINT sync_state_pkey PRIMARY KEY (machine_id, agent_slug, rel_path);


--
-- Name: task_runs task_runs_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.task_runs
    ADD CONSTRAINT task_runs_pkey PRIMARY KEY (id);


--
-- Name: triggers triggers_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.triggers
    ADD CONSTRAINT triggers_pkey PRIMARY KEY (id);


--
-- Name: usage_limits usage_limits_limit_type_target_period_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.usage_limits
    ADD CONSTRAINT usage_limits_limit_type_target_period_key UNIQUE (limit_type, target, period);


--
-- Name: usage_limits usage_limits_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.usage_limits
    ADD CONSTRAINT usage_limits_pkey PRIMARY KEY (id);


--
-- Name: usage_records usage_records_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.usage_records
    ADD CONSTRAINT usage_records_pkey PRIMARY KEY (id);


--
-- Name: user_agents user_agents_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.user_agents
    ADD CONSTRAINT user_agents_pkey PRIMARY KEY (sub, agent);


--
-- Name: user_api_key_created user_api_key_created_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.user_api_key_created
    ADD CONSTRAINT user_api_key_created_pkey PRIMARY KEY (key_id, kind, ref);


--
-- Name: user_api_key_requests user_api_key_requests_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.user_api_key_requests
    ADD CONSTRAINT user_api_key_requests_pkey PRIMARY KEY (key_id, request_id);


--
-- Name: user_api_keys user_api_keys_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.user_api_keys
    ADD CONSTRAINT user_api_keys_pkey PRIMARY KEY (id);


--
-- Name: user_audio_prefs user_audio_prefs_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.user_audio_prefs
    ADD CONSTRAINT user_audio_prefs_pkey PRIMARY KEY (user_sub);


--
-- Name: user_credential_accounts user_credential_accounts_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.user_credential_accounts
    ADD CONSTRAINT user_credential_accounts_pkey PRIMARY KEY (id);


--
-- Name: user_credential_accounts user_credential_accounts_user_sub_mcp_name_account_label_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.user_credential_accounts
    ADD CONSTRAINT user_credential_accounts_user_sub_mcp_name_account_label_key UNIQUE (user_sub, mcp_name, account_label);


--
-- Name: user_credentials user_credentials_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.user_credentials
    ADD CONSTRAINT user_credentials_pkey PRIMARY KEY (id);


--
-- Name: user_credentials user_credentials_user_sub_mcp_name_account_label_credential_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.user_credentials
    ADD CONSTRAINT user_credentials_user_sub_mcp_name_account_label_credential_key UNIQUE (user_sub, mcp_name, account_label, credential_key);


--
-- Name: user_remote_targets user_remote_targets_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.user_remote_targets
    ADD CONSTRAINT user_remote_targets_pkey PRIMARY KEY (user_sub, agent_slug);


--
-- Name: user_ui_prefs user_ui_prefs_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.user_ui_prefs
    ADD CONSTRAINT user_ui_prefs_pkey PRIMARY KEY (user_sub);


--
-- Name: users users_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.users
    ADD CONSTRAINT users_pkey PRIMARY KEY (sub);


--
-- Name: webauthn_credentials webauthn_credentials_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.webauthn_credentials
    ADD CONSTRAINT webauthn_credentials_pkey PRIMARY KEY (credential_id);


--
-- Name: webhook_subscriptions webhook_subscriptions_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.webhook_subscriptions
    ADD CONSTRAINT webhook_subscriptions_pkey PRIMARY KEY (id);


--
-- Name: idx_aab_default; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_aab_default ON public.agent_account_bindings USING btree (user_sub, mcp_name, agent_name) WHERE is_default;


--
-- Name: idx_agent_api_keys_agent; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_agent_api_keys_agent ON public.agent_api_keys USING btree (agent);


--
-- Name: idx_agent_api_keys_prefix; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_agent_api_keys_prefix ON public.agent_api_keys USING btree (prefix);


--
-- Name: idx_agent_remote_targets_machine; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_agent_remote_targets_machine ON public.agent_remote_targets USING btree (machine_id);


--
-- Name: idx_agents_community_template; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_agents_community_template ON public.agents USING btree (community_template) WHERE (community_template IS NOT NULL);


--
-- Name: idx_app_deliveries_app; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_app_deliveries_app ON public.app_handler_deliveries USING btree (app_id, status);


--
-- Name: idx_app_deliveries_due; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_app_deliveries_due ON public.app_handler_deliveries USING btree (status, next_at);


--
-- Name: idx_app_deliveries_event; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_app_deliveries_event ON public.app_handler_deliveries USING btree (app_id, handler, event_id) WHERE (event_id <> ''::text);


--
-- Name: idx_app_user_hides_user; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_app_user_hides_user ON public.pinned_app_user_hides USING btree (user_sub);


--
-- Name: idx_audio_default_calls; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_audio_default_calls ON public.audio_providers USING btree (provider_type) WHERE (is_default_calls = true);


--
-- Name: idx_audio_default_chat; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_audio_default_chat ON public.audio_providers USING btree (provider_type) WHERE (is_default_chat = true);


--
-- Name: idx_cac_binding; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_cac_binding ON public.chat_account_choices USING btree (user_sub, mcp_name, agent_name, account_label);


--
-- Name: idx_chat_cards_chat; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_chat_cards_chat ON public.chat_cards USING btree (chat_id);


--
-- Name: idx_chat_cut_turns_chat; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_chat_cut_turns_chat ON public.chat_cut_turns USING btree (chat_id, id);


--
-- Name: idx_chat_cut_turns_state; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_chat_cut_turns_state ON public.chat_cut_turns USING btree (state);


--
-- Name: idx_chat_input_queue_chat; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_chat_input_queue_chat ON public.chat_input_queue USING btree (chat_id, id);


--
-- Name: idx_chat_messages_chat; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_chat_messages_chat ON public.chat_messages USING btree (chat_id);


--
-- Name: idx_chat_messages_chat_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_chat_messages_chat_id ON public.chat_messages USING btree (chat_id, id);


--
-- Name: idx_chat_moves_chat; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_chat_moves_chat ON public.chat_moves USING btree (chat_id, created_at);


--
-- Name: idx_chat_moves_state; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_chat_moves_state ON public.chat_moves USING btree (state);


--
-- Name: idx_chat_plans_chat; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_chat_plans_chat ON public.chat_plans USING btree (chat_id);


--
-- Name: idx_chat_search_vector; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_chat_search_vector ON public.chat_search USING gin (search_vector);


--
-- Name: idx_chats_agent_updated; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_chats_agent_updated ON public.chats USING btree (agent, updated_at DESC);


--
-- Name: idx_chats_last_response; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_chats_last_response ON public.chats USING btree (last_response_at) WHERE (last_response_at IS NOT NULL);


--
-- Name: idx_chats_own_engine_use; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_chats_own_engine_use ON public.chats USING btree (user_sub, created_at) WHERE ((source_type = 'chat'::text) AND (origin = 'dashboard'::text) AND (execution_path <> ''::text));


--
-- Name: idx_chats_parent; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_chats_parent ON public.chats USING btree (parent_chat_id);


--
-- Name: idx_chats_pending_wake; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_chats_pending_wake ON public.chats USING btree (id) WHERE (pending_delegate_wake <> ''::text);


--
-- Name: idx_chats_project; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_chats_project ON public.chats USING btree (project_id);


--
-- Name: idx_chats_session; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_chats_session ON public.chats USING btree (session_id);


--
-- Name: idx_chats_user; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_chats_user ON public.chats USING btree (user_sub);


--
-- Name: idx_check_verdicts_agent_time; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_check_verdicts_agent_time ON public.check_verdicts USING btree (agent, created_at);


--
-- Name: idx_check_verdicts_chat; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_check_verdicts_chat ON public.check_verdicts USING btree (chat_id);


--
-- Name: idx_check_verdicts_check; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_check_verdicts_check ON public.check_verdicts USING btree (agent, check_name);


--
-- Name: idx_conversation_records_identity; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_conversation_records_identity ON public.conversation_records USING btree (agent, identity_id);


--
-- Name: idx_conversation_records_wrapup; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_conversation_records_wrapup ON public.conversation_records USING btree (wrapup) WHERE (wrapup = ANY (ARRAY['pending'::text, 'running'::text]));


--
-- Name: idx_csac_binding; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_csac_binding ON public.chat_service_account_choices USING btree (mcp_name, agent_name, account_label);


--
-- Name: idx_deliveries_delivered; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_deliveries_delivered ON public.notification_deliveries USING btree (delivered_at);


--
-- Name: idx_deliveries_unread; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_deliveries_unread ON public.notification_deliveries USING btree (user_sub, read, dismissed);


--
-- Name: idx_deliveries_user; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_deliveries_user ON public.notification_deliveries USING btree (user_sub);


--
-- Name: idx_department_levels_dept; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_department_levels_dept ON public.department_levels USING btree (department_id);


--
-- Name: idx_department_set_members_agent; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_department_set_members_agent ON public.department_set_members USING btree (agent);


--
-- Name: idx_dyn_tasks_app_handler; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_dyn_tasks_app_handler ON public.dynamic_tasks USING btree (app_id, app_handler) WHERE (app_id IS NOT NULL);


--
-- Name: idx_dyn_tasks_tpl_agent; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_dyn_tasks_tpl_agent ON public.dynamic_tasks USING btree (agent, community_template_item_slug) WHERE ((community_template_item_slug IS NOT NULL) AND (scope = 'agent'::text));


--
-- Name: idx_dyn_tasks_tpl_user; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_dyn_tasks_tpl_user ON public.dynamic_tasks USING btree (agent, community_template_item_slug, created_by) WHERE ((community_template_item_slug IS NOT NULL) AND (scope = 'user'::text));


--
-- Name: idx_els_contribute; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_els_contribute ON public.execution_layer_subscriptions USING btree (contribute_platform, owner_sub);


--
-- Name: idx_els_layer; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_els_layer ON public.execution_layer_subscriptions USING btree (layer);


--
-- Name: idx_file_tombstones_expires; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_file_tombstones_expires ON public.file_tombstones USING btree (expires_at);


--
-- Name: idx_file_transfers_creator; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_file_transfers_creator ON public.agent_file_transfers USING btree (created_by, created_at);


--
-- Name: idx_file_transfers_unseen; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_file_transfers_unseen ON public.agent_file_transfers USING btree (target_agent, seen_at);


--
-- Name: idx_kl_attach_consumer; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_kl_attach_consumer ON public.knowledge_library_attachments USING btree (consumer_agent);


--
-- Name: idx_lib_mirror_state_source; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_lib_mirror_state_source ON public.library_mirror_state USING btree (source_agent, sub_rel);


--
-- Name: idx_limits_lookup; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_limits_lookup ON public.usage_limits USING btree (limit_type, target);


--
-- Name: idx_mcp_autoupdate_run; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_mcp_autoupdate_run ON public.mcp_auto_update_log USING btree (run_id);


--
-- Name: idx_mcp_autoupdate_ts; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_mcp_autoupdate_ts ON public.mcp_auto_update_log USING btree (ts DESC);


--
-- Name: idx_mcp_instances_mcp; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_mcp_instances_mcp ON public.mcp_instances USING btree (mcp_name);


--
-- Name: idx_mcp_requests_agent; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_mcp_requests_agent ON public.mcp_assignment_requests USING btree (agent_slug);


--
-- Name: idx_mcp_requests_batch; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_mcp_requests_batch ON public.mcp_assignment_requests USING btree (batch_id) WHERE (batch_id IS NOT NULL);


--
-- Name: idx_mcp_requests_open; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_mcp_requests_open ON public.mcp_assignment_requests USING btree (mcp_name, agent_slug) WHERE (status = ANY (ARRAY['pending'::text, 'approved'::text, 'installing'::text, 'install_failed'::text]));


--
-- Name: idx_mcp_requests_status; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_mcp_requests_status ON public.mcp_assignment_requests USING btree (status, created_at);


--
-- Name: idx_media_tokens_chat; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_media_tokens_chat ON public.media_tokens USING btree (chat_id);


--
-- Name: idx_meeting_turns_meeting; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_meeting_turns_meeting ON public.meeting_turns USING btree (meeting_id);


--
-- Name: idx_meetings_parent_chat; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_meetings_parent_chat ON public.meetings USING btree (parent_chat_id);


--
-- Name: idx_meetings_status; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_meetings_status ON public.meetings USING btree (status);


--
-- Name: idx_notebook_entries_agent_time; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_notebook_entries_agent_time ON public.notebook_entries USING btree (agent, created_at DESC, id DESC);


--
-- Name: idx_notifs_tpl_agent; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_notifs_tpl_agent ON public.notifications USING btree (agent_slug, community_template_item_slug) WHERE ((community_template_item_slug IS NOT NULL) AND (scope = 'agent'::text));


--
-- Name: idx_notifs_tpl_user; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_notifs_tpl_user ON public.notifications USING btree (agent_slug, community_template_item_slug, target) WHERE ((community_template_item_slug IS NOT NULL) AND (scope = 'user'::text));


--
-- Name: idx_outside_notes_agent; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_outside_notes_agent ON public.outside_notes USING btree (agent, id);


--
-- Name: idx_phone_call_log_route; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_phone_call_log_route ON public.phone_call_log USING btree (route_id);


--
-- Name: idx_phone_call_log_started; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_phone_call_log_started ON public.phone_call_log USING btree (started_at);


--
-- Name: idx_phone_routes_agent; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_phone_routes_agent ON public.phone_routes USING btree (agent);


--
-- Name: idx_phone_routes_did; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_phone_routes_did ON public.phone_routes USING btree (phone_server_id, did) WHERE (direction = 'inbound'::text);


--
-- Name: idx_phone_routes_direction; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_phone_routes_direction ON public.phone_routes USING btree (direction);


--
-- Name: idx_phone_routes_server; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_phone_routes_server ON public.phone_routes USING btree (phone_server_id);


--
-- Name: idx_phone_servers_default; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_phone_servers_default ON public.phone_servers USING btree (is_default) WHERE (is_default = true);


--
-- Name: idx_pinned_apps_agent; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_pinned_apps_agent ON public.pinned_apps USING btree (agent);


--
-- Name: idx_pinned_apps_scope_chat; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_pinned_apps_scope_chat ON public.pinned_apps USING btree (scope_chat_id) WHERE (scope_chat_id IS NOT NULL);


--
-- Name: idx_pinned_apps_scope_project; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_pinned_apps_scope_project ON public.pinned_apps USING btree (scope_project_id) WHERE (scope_project_id IS NOT NULL);


--
-- Name: idx_pinned_chats_chat; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_pinned_chats_chat ON public.pinned_chats USING btree (chat_id);


--
-- Name: idx_pinned_files_chat; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_pinned_files_chat ON public.pinned_files USING btree (scope_chat_id, rel_path) WHERE (scope_chat_id IS NOT NULL);


--
-- Name: idx_pinned_files_project; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_pinned_files_project ON public.pinned_files USING btree (scope_project_id, rel_path) WHERE (scope_project_id IS NOT NULL);


--
-- Name: idx_push_unique; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_push_unique ON public.push_subscriptions USING btree (user_sub, subscription_data);


--
-- Name: idx_push_user; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_push_user ON public.push_subscriptions USING btree (user_sub);


--
-- Name: idx_recover_bin_agent_expires; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_recover_bin_agent_expires ON public.recover_bin USING btree (agent_slug, expires_at);


--
-- Name: idx_recover_bin_expires; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_recover_bin_expires ON public.recover_bin USING btree (expires_at);


--
-- Name: idx_recover_bin_owner; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_recover_bin_owner ON public.recover_bin USING btree (owner_sub);


--
-- Name: idx_reply_reports_chat; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_reply_reports_chat ON public.reply_reports USING btree (chat_id);


--
-- Name: idx_reply_reports_reporter; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_reply_reports_reporter ON public.reply_reports USING btree (reporter_sub, created_at);


--
-- Name: idx_result_files_run; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_result_files_run ON public.delegate_result_files USING btree (run_id, id);


--
-- Name: idx_retired_usernames_sub; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_retired_usernames_sub ON public.retired_usernames USING btree (sub);


--
-- Name: idx_revoked_session_ids_expires; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_revoked_session_ids_expires ON public.revoked_session_ids USING btree (expires_at);


--
-- Name: idx_runs_agent_started; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_runs_agent_started ON public.task_runs USING btree (agent, started_at DESC NULLS LAST);


--
-- Name: idx_runs_chat_started; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_runs_chat_started ON public.task_runs USING btree (chat_id, COALESCE(started_at, ''::text) DESC);


--
-- Name: idx_runs_scope_created; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_runs_scope_created ON public.task_runs USING btree (scope, created_by);


--
-- Name: idx_runs_session; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_runs_session ON public.task_runs USING btree (session_id);


--
-- Name: idx_runs_started_at; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_runs_started_at ON public.task_runs USING btree (started_at);


--
-- Name: idx_runs_status; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_runs_status ON public.task_runs USING btree (status);


--
-- Name: idx_runs_task_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_runs_task_id ON public.task_runs USING btree (task_id);


--
-- Name: idx_sab_default; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_sab_default ON public.service_agent_bindings USING btree (mcp_name, agent_name) WHERE is_default;


--
-- Name: idx_set_installs_one_running; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_set_installs_one_running ON public.set_installs USING btree (set_slug) WHERE (status = 'running'::text);


--
-- Name: idx_set_installs_set; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_set_installs_set ON public.set_installs USING btree (set_slug, status);


--
-- Name: idx_shares_agent_grant; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_shares_agent_grant ON public.shares USING btree (app_id, grantee_agent) WHERE ((grantee_kind = 'agent'::text) AND (revoked_at IS NULL) AND (decision <> 'declined'::text));


--
-- Name: idx_shares_app; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_shares_app ON public.shares USING btree (app_id);


--
-- Name: idx_shares_chat; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_shares_chat ON public.shares USING btree (chat_id);


--
-- Name: idx_shares_created_by; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_shares_created_by ON public.shares USING btree (created_by);


--
-- Name: idx_shares_department_grant; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_shares_department_grant ON public.shares USING btree (app_id, grantee_department) WHERE ((grantee_kind = 'department'::text) AND (revoked_at IS NULL) AND (decision <> 'declined'::text));


--
-- Name: idx_shares_grantee; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_shares_grantee ON public.shares USING btree (grantee_sub);


--
-- Name: idx_shares_grantee_agent; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_shares_grantee_agent ON public.shares USING btree (grantee_agent);


--
-- Name: idx_shares_grantee_department; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_shares_grantee_department ON public.shares USING btree (grantee_department);


--
-- Name: idx_shares_person_grant; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_shares_person_grant ON public.shares USING btree (target_kind, COALESCE(app_id, chat_id), grantee_sub) WHERE ((scope = 'internal'::text) AND (grantee_kind = 'person'::text) AND (revoked_at IS NULL) AND (decision <> 'declined'::text));


--
-- Name: idx_shares_placed_agent; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_shares_placed_agent ON public.shares USING btree (placed_agent);


--
-- Name: idx_ssb_scope; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_ssb_scope ON public.subscription_session_bindings USING btree (scope_key);


--
-- Name: idx_storage_quota_projects_agent; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_storage_quota_projects_agent ON public.storage_quota_projects USING btree (agent_slug);


--
-- Name: idx_subs_agent; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_subs_agent ON public.webhook_subscriptions USING btree (agent);


--
-- Name: idx_subs_expires; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_subs_expires ON public.webhook_subscriptions USING btree (expires_at) WHERE (expires_at IS NOT NULL);


--
-- Name: idx_subs_mcp; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_subs_mcp ON public.webhook_subscriptions USING btree (mcp_name);


--
-- Name: idx_subs_owner; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_subs_owner ON public.webhook_subscriptions USING btree (scope, owner);


--
-- Name: idx_subs_provider; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_subs_provider ON public.webhook_subscriptions USING btree (provider_id);


--
-- Name: idx_subs_status; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_subs_status ON public.webhook_subscriptions USING btree (status);


--
-- Name: idx_subs_unique_target; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_subs_unique_target ON public.webhook_subscriptions USING btree (scope, owner, agent, provider_id, account_label, vendor_target) WHERE (status = ANY (ARRAY['active'::text, 'creating'::text, 'renew_failed'::text]));


--
-- Name: idx_sws_sub_time; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_sws_sub_time ON public.subscription_window_samples USING btree (subscription_id, observed_at DESC);


--
-- Name: idx_sync_state_machine_agent; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_sync_state_machine_agent ON public.sync_state USING btree (machine_id, agent_slug);


--
-- Name: idx_triggers_agent; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_triggers_agent ON public.triggers USING btree (agent);


--
-- Name: idx_triggers_agent_slug; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_triggers_agent_slug ON public.triggers USING btree (agent, slug) WHERE (scope = 'agent'::text);


--
-- Name: idx_triggers_created_by; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_triggers_created_by ON public.triggers USING btree (created_by);


--
-- Name: idx_triggers_subscription; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_triggers_subscription ON public.triggers USING btree (subscription_id) WHERE (subscription_id IS NOT NULL);


--
-- Name: idx_triggers_tpl_agent; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_triggers_tpl_agent ON public.triggers USING btree (agent, community_template_item_slug) WHERE ((community_template_item_slug IS NOT NULL) AND (scope = 'agent'::text));


--
-- Name: idx_triggers_tpl_user; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_triggers_tpl_user ON public.triggers USING btree (agent, community_template_item_slug, created_by) WHERE ((community_template_item_slug IS NOT NULL) AND (scope = 'user'::text));


--
-- Name: idx_triggers_user_slug; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_triggers_user_slug ON public.triggers USING btree (created_by, slug) WHERE (scope = 'user'::text);


--
-- Name: idx_uca_default; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_uca_default ON public.user_credential_accounts USING btree (user_sub, mcp_name) WHERE (is_default = true);


--
-- Name: idx_ucred_mcp; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_ucred_mcp ON public.user_credentials USING btree (mcp_name);


--
-- Name: idx_ucred_user; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_ucred_user ON public.user_credentials USING btree (user_sub);


--
-- Name: idx_usage_agent_scope_date; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_usage_agent_scope_date ON public.usage_records USING btree (agent, scope, created_at);


--
-- Name: idx_usage_source; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_usage_source ON public.usage_records USING btree (source_type, source_id);


--
-- Name: idx_usage_source_key_date; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_usage_source_key_date ON public.usage_records USING btree (source_key, created_at);


--
-- Name: idx_usage_user_date; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_usage_user_date ON public.usage_records USING btree (user_sub, created_at);


--
-- Name: idx_user_api_keys_prefix; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_user_api_keys_prefix ON public.user_api_keys USING btree (prefix);


--
-- Name: idx_user_api_keys_user; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_user_api_keys_user ON public.user_api_keys USING btree (user_sub);


--
-- Name: idx_user_remote_targets_machine; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_user_remote_targets_machine ON public.user_remote_targets USING btree (machine_id);


--
-- Name: idx_users_email; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_users_email ON public.users USING btree (email);


--
-- Name: idx_webauthn_user; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_webauthn_user ON public.webauthn_credentials USING btree (user_sub);


--
-- Name: uq_oauth_client_registrations_live; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX uq_oauth_client_registrations_live ON public.oauth_client_registrations USING btree (issuer, redirect_uri) WHERE (revoked_at = ''::text);


--
-- Name: uq_users_single_owner; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX uq_users_single_owner ON public.users USING btree (is_owner) WHERE (is_owner = true);


--
-- Name: uq_users_username; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX uq_users_username ON public.users USING btree (username) WHERE (username <> ''::text);


--
-- Name: agent_account_bindings agent_account_bindings_user_sub_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_account_bindings
    ADD CONSTRAINT agent_account_bindings_user_sub_fkey FOREIGN KEY (user_sub) REFERENCES public.users(sub) ON DELETE CASCADE;


--
-- Name: agent_checks agent_checks_agent_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_checks
    ADD CONSTRAINT agent_checks_agent_fkey FOREIGN KEY (agent) REFERENCES public.agents(slug) ON DELETE CASCADE;


--
-- Name: agent_memory_settings agent_memory_settings_agent_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_memory_settings
    ADD CONSTRAINT agent_memory_settings_agent_fkey FOREIGN KEY (agent) REFERENCES public.agents(slug) ON DELETE CASCADE;


--
-- Name: agent_remote_targets agent_remote_targets_agent_slug_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_remote_targets
    ADD CONSTRAINT agent_remote_targets_agent_slug_fkey FOREIGN KEY (agent_slug) REFERENCES public.agents(slug) ON DELETE CASCADE;


--
-- Name: agent_remote_targets agent_remote_targets_machine_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.agent_remote_targets
    ADD CONSTRAINT agent_remote_targets_machine_id_fkey FOREIGN KEY (machine_id) REFERENCES public.remote_machines(id) ON DELETE CASCADE;


--
-- Name: app_handler_deliveries app_handler_deliveries_app_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.app_handler_deliveries
    ADD CONSTRAINT app_handler_deliveries_app_id_fkey FOREIGN KEY (app_id) REFERENCES public.pinned_apps(id) ON DELETE CASCADE;


--
-- Name: app_secrets app_secrets_app_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.app_secrets
    ADD CONSTRAINT app_secrets_app_id_fkey FOREIGN KEY (app_id) REFERENCES public.pinned_apps(id) ON DELETE CASCADE;


--
-- Name: app_state app_state_app_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.app_state
    ADD CONSTRAINT app_state_app_id_fkey FOREIGN KEY (app_id) REFERENCES public.pinned_apps(id) ON DELETE CASCADE;


--
-- Name: card_clicks card_clicks_card_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.card_clicks
    ADD CONSTRAINT card_clicks_card_id_fkey FOREIGN KEY (card_id) REFERENCES public.chat_cards(id) ON DELETE CASCADE;


--
-- Name: chat_account_choices chat_account_choices_chat_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.chat_account_choices
    ADD CONSTRAINT chat_account_choices_chat_id_fkey FOREIGN KEY (chat_id) REFERENCES public.chats(id) ON DELETE CASCADE;


--
-- Name: chat_account_choices chat_account_choices_user_sub_mcp_name_agent_name_account__fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.chat_account_choices
    ADD CONSTRAINT chat_account_choices_user_sub_mcp_name_agent_name_account__fkey FOREIGN KEY (user_sub, mcp_name, agent_name, account_label) REFERENCES public.agent_account_bindings(user_sub, mcp_name, agent_name, account_label) ON DELETE CASCADE;


--
-- Name: chat_cards chat_cards_chat_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.chat_cards
    ADD CONSTRAINT chat_cards_chat_id_fkey FOREIGN KEY (chat_id) REFERENCES public.chats(id) ON DELETE CASCADE;


--
-- Name: chat_cut_turns chat_cut_turns_chat_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.chat_cut_turns
    ADD CONSTRAINT chat_cut_turns_chat_id_fkey FOREIGN KEY (chat_id) REFERENCES public.chats(id) ON DELETE CASCADE;


--
-- Name: chat_input_queue chat_input_queue_chat_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.chat_input_queue
    ADD CONSTRAINT chat_input_queue_chat_id_fkey FOREIGN KEY (chat_id) REFERENCES public.chats(id) ON DELETE CASCADE;


--
-- Name: chat_messages chat_messages_chat_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.chat_messages
    ADD CONSTRAINT chat_messages_chat_id_fkey FOREIGN KEY (chat_id) REFERENCES public.chats(id) ON DELETE CASCADE;


--
-- Name: chat_open_turns chat_open_turns_chat_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.chat_open_turns
    ADD CONSTRAINT chat_open_turns_chat_id_fkey FOREIGN KEY (chat_id) REFERENCES public.chats(id) ON DELETE CASCADE;


--
-- Name: chat_pending_rebuilds chat_pending_rebuilds_chat_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.chat_pending_rebuilds
    ADD CONSTRAINT chat_pending_rebuilds_chat_id_fkey FOREIGN KEY (chat_id) REFERENCES public.chats(id) ON DELETE CASCADE;


--
-- Name: chat_plans chat_plans_chat_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.chat_plans
    ADD CONSTRAINT chat_plans_chat_id_fkey FOREIGN KEY (chat_id) REFERENCES public.chats(id) ON DELETE CASCADE;


--
-- Name: chat_service_account_choices chat_service_account_choices_chat_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.chat_service_account_choices
    ADD CONSTRAINT chat_service_account_choices_chat_id_fkey FOREIGN KEY (chat_id) REFERENCES public.chats(id) ON DELETE CASCADE;


--
-- Name: chat_service_account_choices chat_service_account_choices_mcp_name_agent_name_account_l_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.chat_service_account_choices
    ADD CONSTRAINT chat_service_account_choices_mcp_name_agent_name_account_l_fkey FOREIGN KEY (mcp_name, agent_name, account_label) REFERENCES public.service_agent_bindings(mcp_name, agent_name, account_label) ON DELETE CASCADE;


--
-- Name: check_settings check_settings_agent_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.check_settings
    ADD CONSTRAINT check_settings_agent_fkey FOREIGN KEY (agent) REFERENCES public.agents(slug) ON DELETE CASCADE;


--
-- Name: conversation_records conversation_records_chat_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.conversation_records
    ADD CONSTRAINT conversation_records_chat_id_fkey FOREIGN KEY (chat_id) REFERENCES public.chats(id) ON DELETE CASCADE;


--
-- Name: delegate_result_files delegate_result_files_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.delegate_result_files
    ADD CONSTRAINT delegate_result_files_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.task_runs(id) ON DELETE CASCADE;


--
-- Name: department_levels department_levels_department_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.department_levels
    ADD CONSTRAINT department_levels_department_id_fkey FOREIGN KEY (department_id) REFERENCES public.departments(id) ON DELETE CASCADE;


--
-- Name: department_set_members department_set_members_department_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.department_set_members
    ADD CONSTRAINT department_set_members_department_id_fkey FOREIGN KEY (department_id) REFERENCES public.departments(id) ON DELETE CASCADE;


--
-- Name: mcp_tool_listings mcp_tool_listings_agent_name_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mcp_tool_listings
    ADD CONSTRAINT mcp_tool_listings_agent_name_fkey FOREIGN KEY (agent_name) REFERENCES public.agents(slug) ON DELETE CASCADE;


--
-- Name: media_tokens media_tokens_chat_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.media_tokens
    ADD CONSTRAINT media_tokens_chat_id_fkey FOREIGN KEY (chat_id) REFERENCES public.chats(id) ON DELETE CASCADE;


--
-- Name: meeting_turns meeting_turns_meeting_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.meeting_turns
    ADD CONSTRAINT meeting_turns_meeting_id_fkey FOREIGN KEY (meeting_id) REFERENCES public.meetings(id) ON DELETE CASCADE;


--
-- Name: notebook_entries notebook_entries_agent_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notebook_entries
    ADD CONSTRAINT notebook_entries_agent_fkey FOREIGN KEY (agent) REFERENCES public.agents(slug) ON DELETE CASCADE;


--
-- Name: outside_notes outside_notes_chat_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outside_notes
    ADD CONSTRAINT outside_notes_chat_id_fkey FOREIGN KEY (chat_id) REFERENCES public.chats(id) ON DELETE CASCADE;


--
-- Name: phone_call_log phone_call_log_route_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phone_call_log
    ADD CONSTRAINT phone_call_log_route_id_fkey FOREIGN KEY (route_id) REFERENCES public.phone_routes(id) ON DELETE SET NULL;


--
-- Name: phone_routes phone_routes_identity_user_sub_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phone_routes
    ADD CONSTRAINT phone_routes_identity_user_sub_fkey FOREIGN KEY (identity_user_sub) REFERENCES public.users(sub) ON DELETE SET NULL;


--
-- Name: phone_routes phone_routes_phone_server_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phone_routes
    ADD CONSTRAINT phone_routes_phone_server_id_fkey FOREIGN KEY (phone_server_id) REFERENCES public.phone_servers(id) ON DELETE RESTRICT;


--
-- Name: phone_routes phone_routes_stt_provider_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phone_routes
    ADD CONSTRAINT phone_routes_stt_provider_id_fkey FOREIGN KEY (stt_provider_id) REFERENCES public.audio_providers(id) ON DELETE RESTRICT;


--
-- Name: phone_routes phone_routes_tts_provider_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phone_routes
    ADD CONSTRAINT phone_routes_tts_provider_id_fkey FOREIGN KEY (tts_provider_id) REFERENCES public.audio_providers(id) ON DELETE RESTRICT;


--
-- Name: pinned_app_user_hides pinned_app_user_hides_app_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pinned_app_user_hides
    ADD CONSTRAINT pinned_app_user_hides_app_id_fkey FOREIGN KEY (app_id) REFERENCES public.pinned_apps(id) ON DELETE CASCADE;


--
-- Name: pinned_app_user_hides pinned_app_user_hides_user_sub_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pinned_app_user_hides
    ADD CONSTRAINT pinned_app_user_hides_user_sub_fkey FOREIGN KEY (user_sub) REFERENCES public.users(sub) ON DELETE CASCADE;


--
-- Name: pinned_apps pinned_apps_owner_sub_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pinned_apps
    ADD CONSTRAINT pinned_apps_owner_sub_fkey FOREIGN KEY (owner_sub) REFERENCES public.users(sub) ON DELETE CASCADE;


--
-- Name: pinned_chats pinned_chats_chat_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pinned_chats
    ADD CONSTRAINT pinned_chats_chat_id_fkey FOREIGN KEY (chat_id) REFERENCES public.chats(id) ON DELETE CASCADE;


--
-- Name: pinned_chats pinned_chats_user_sub_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pinned_chats
    ADD CONSTRAINT pinned_chats_user_sub_fkey FOREIGN KEY (user_sub) REFERENCES public.users(sub) ON DELETE CASCADE;


--
-- Name: reply_reports reply_reports_chat_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.reply_reports
    ADD CONSTRAINT reply_reports_chat_id_fkey FOREIGN KEY (chat_id) REFERENCES public.chats(id) ON DELETE SET NULL;


--
-- Name: share_placement_hides share_placement_hides_app_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.share_placement_hides
    ADD CONSTRAINT share_placement_hides_app_id_fkey FOREIGN KEY (app_id) REFERENCES public.pinned_apps(id) ON DELETE CASCADE;


--
-- Name: share_placement_hides share_placement_hides_user_sub_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.share_placement_hides
    ADD CONSTRAINT share_placement_hides_user_sub_fkey FOREIGN KEY (user_sub) REFERENCES public.users(sub) ON DELETE CASCADE;


--
-- Name: shares shares_app_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.shares
    ADD CONSTRAINT shares_app_id_fkey FOREIGN KEY (app_id) REFERENCES public.pinned_apps(id) ON DELETE CASCADE;


--
-- Name: shares shares_chat_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.shares
    ADD CONSTRAINT shares_chat_id_fkey FOREIGN KEY (chat_id) REFERENCES public.chats(id) ON DELETE CASCADE;


--
-- Name: shares shares_created_by_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.shares
    ADD CONSTRAINT shares_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.users(sub) ON DELETE CASCADE;


--
-- Name: shares shares_grantee_sub_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.shares
    ADD CONSTRAINT shares_grantee_sub_fkey FOREIGN KEY (grantee_sub) REFERENCES public.users(sub) ON DELETE CASCADE;


--
-- Name: subscription_window_alerts subscription_window_alerts_subscription_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.subscription_window_alerts
    ADD CONSTRAINT subscription_window_alerts_subscription_id_fkey FOREIGN KEY (subscription_id) REFERENCES public.execution_layer_subscriptions(id) ON DELETE CASCADE;


--
-- Name: subscription_window_samples subscription_window_samples_subscription_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.subscription_window_samples
    ADD CONSTRAINT subscription_window_samples_subscription_id_fkey FOREIGN KEY (subscription_id) REFERENCES public.execution_layer_subscriptions(id) ON DELETE CASCADE;


--
-- Name: triggers triggers_subscription_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.triggers
    ADD CONSTRAINT triggers_subscription_id_fkey FOREIGN KEY (subscription_id) REFERENCES public.webhook_subscriptions(id) ON DELETE SET NULL;


--
-- Name: user_agents user_agents_sub_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.user_agents
    ADD CONSTRAINT user_agents_sub_fkey FOREIGN KEY (sub) REFERENCES public.users(sub) ON DELETE CASCADE;


--
-- Name: user_audio_prefs user_audio_prefs_user_sub_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.user_audio_prefs
    ADD CONSTRAINT user_audio_prefs_user_sub_fkey FOREIGN KEY (user_sub) REFERENCES public.users(sub) ON DELETE CASCADE;


--
-- Name: user_credential_accounts user_credential_accounts_user_sub_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.user_credential_accounts
    ADD CONSTRAINT user_credential_accounts_user_sub_fkey FOREIGN KEY (user_sub) REFERENCES public.users(sub) ON DELETE CASCADE;


--
-- Name: user_credentials user_credentials_user_sub_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.user_credentials
    ADD CONSTRAINT user_credentials_user_sub_fkey FOREIGN KEY (user_sub) REFERENCES public.users(sub) ON DELETE CASCADE;


--
-- Name: user_remote_targets user_remote_targets_machine_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.user_remote_targets
    ADD CONSTRAINT user_remote_targets_machine_id_fkey FOREIGN KEY (machine_id) REFERENCES public.remote_machines(id) ON DELETE CASCADE;


--
-- Name: user_remote_targets user_remote_targets_user_sub_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.user_remote_targets
    ADD CONSTRAINT user_remote_targets_user_sub_fkey FOREIGN KEY (user_sub) REFERENCES public.users(sub) ON DELETE CASCADE;


--
-- Name: user_ui_prefs user_ui_prefs_user_sub_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.user_ui_prefs
    ADD CONSTRAINT user_ui_prefs_user_sub_fkey FOREIGN KEY (user_sub) REFERENCES public.users(sub) ON DELETE CASCADE;


--
-- Name: webauthn_credentials webauthn_credentials_user_sub_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.webauthn_credentials
    ADD CONSTRAINT webauthn_credentials_user_sub_fkey FOREIGN KEY (user_sub) REFERENCES public.users(sub) ON DELETE CASCADE;


--
-- PostgreSQL database dump complete
--


