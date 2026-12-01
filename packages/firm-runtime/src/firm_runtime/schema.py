"""Every table, index and view of the firm database, in creation order.

Store applies SCHEMAS in order: core tables first, views after base tables.
"""

MAX_SUMMARY_CONCURRENCY = 4

STORE = """
CREATE TABLE IF NOT EXISTS firm (
    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
    firm_id TEXT NOT NULL UNIQUE,
    config_json TEXT NOT NULL,
    initial_mandate TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'stopped'
        CHECK(state IN ('stopped','running','draining','stopping')),
    created_at REAL NOT NULL
);
-- The owner's request that the host start the stopped firm: a row while one waits.
CREATE TABLE IF NOT EXISTS start_request (
    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
    requested_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS roles (
    employee_id TEXT PRIMARY KEY,
    address TEXT NOT NULL,
    manager_id TEXT NOT NULL,
    identity TEXT NOT NULL,
    public_profile TEXT NOT NULL DEFAULT '',
    public_profile_status TEXT NOT NULL DEFAULT 'missing',
    public_profile_digest TEXT,
    employment TEXT NOT NULL DEFAULT 'active'
        CHECK(employment IN ('active','paused','retired')),
    execution_profile TEXT NOT NULL,
    effort TEXT,
    session_id TEXT,
    session_mandate_revision INTEGER NOT NULL DEFAULT 0 CHECK(session_mandate_revision >= 0),
    scope_guidance TEXT,
    functional_guidance TEXT NOT NULL DEFAULT '[]',
    session_guidance TEXT,
    birth_delivered INTEGER NOT NULL DEFAULT 0 CHECK(birth_delivered IN (0, 1)),
    last_offered_message_sequence INTEGER NOT NULL DEFAULT 0
        CHECK(last_offered_message_sequence >= 0),
    handoff_notes TEXT,
    recovery_json TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK(attempt_count >= 0),
    recovery_episode TEXT NOT NULL,
    hold_reason TEXT,
    retry_at REAL,
    created_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS current_address ON roles(address)
    WHERE employment != 'retired';
CREATE TABLE IF NOT EXISTS mandates (
    employee_id TEXT NOT NULL REFERENCES roles(employee_id),
    revision INTEGER NOT NULL,
    author_id TEXT NOT NULL,
    body TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    PRIMARY KEY(employee_id, revision)
);
CREATE TABLE IF NOT EXISTS activations (
    activation_id TEXT PRIMARY KEY,
    employee_id TEXT NOT NULL REFERENCES roles(employee_id),
    session_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('admitted','running','completed','failed','interrupted')),
    token_hash TEXT UNIQUE,
    wake_snapshot TEXT NOT NULL,
    context_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    launch_attempted_at REAL,
    started_at REAL,
    mcp_catalog_listed_at REAL,
    finished_at REAL,
    handoff_notes TEXT,
    next_intent TEXT CHECK(next_intent IN ('continue','wait')),
    drain_requested_at REAL,
    drain_presented_at REAL,
    handoff_presented_compactions INTEGER,
    mail_presented_sequence INTEGER,
    clean_up INTEGER NOT NULL DEFAULT 0 CHECK(clean_up IN (0, 1)),
    cleaned_up_at REAL,
    fresh_session INTEGER NOT NULL DEFAULT 0 CHECK(fresh_session IN (0, 1)),
    inbox_frontier_before INTEGER NOT NULL DEFAULT 0,
    failure_category TEXT,
    failure TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_execution ON activations(employee_id)
    WHERE state IN ('admitted','running');
CREATE INDEX IF NOT EXISTS activations_by_role_start ON activations(employee_id, started_at);
CREATE TABLE IF NOT EXISTS discovery_continuations (
    number INTEGER PRIMARY KEY AUTOINCREMENT,
    activation_id TEXT NOT NULL REFERENCES activations(activation_id),
    cursor TEXT NOT NULL,
    UNIQUE(activation_id,cursor)
);
CREATE TABLE IF NOT EXISTS execution_requests (
    request_id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id TEXT NOT NULL REFERENCES roles(employee_id),
    reason TEXT NOT NULL CHECK(reason != 'message'),
    priority INTEGER NOT NULL,
    ready_at REAL NOT NULL,
    created_at REAL NOT NULL,
    source_id TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS execution_request_by_employee
    ON execution_requests(employee_id, ready_at);
CREATE TABLE IF NOT EXISTS requests (
    actor_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    operation TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    result_json TEXT NOT NULL,
    activation_id TEXT REFERENCES activations(activation_id),
    created_at REAL NOT NULL,
    PRIMARY KEY(actor_id, request_id)
);
CREATE INDEX IF NOT EXISTS requests_by_activation ON requests(activation_id);
CREATE TABLE IF NOT EXISTS sandbox_runs (
    activation_id TEXT PRIMARY KEY REFERENCES activations(activation_id),
    role_id TEXT NOT NULL,
    run_id TEXT NOT NULL UNIQUE,
    vm_generation TEXT,
    execution_profile TEXT NOT NULL,
    deadline REAL NOT NULL,
    idle_timeout REAL NOT NULL CHECK(idle_timeout > 0),
    output_digest TEXT,
    stop_cause TEXT,
    memory_peak_bytes INTEGER,
    cpu_usec INTEGER,
    oom_kills INTEGER
);
CREATE TABLE IF NOT EXISTS sandbox_run_settlements (
    run_id TEXT PRIMARY KEY,
    role_id TEXT NOT NULL,
    vm_generation TEXT NOT NULL,
    recorded_at REAL NOT NULL,
    usage_json TEXT
);
CREATE TABLE IF NOT EXISTS provider_sessions (
    session_id TEXT PRIMARY KEY,
    execution_profile TEXT NOT NULL,
    native_session_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS execution_host (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    sandbox_root TEXT NOT NULL,
    sandbox_firm_id TEXT NOT NULL,
    sandbox_identity TEXT NOT NULL,
    infrastructure_state TEXT NOT NULL DEFAULT 'unknown'
);
CREATE TABLE IF NOT EXISTS runtime_secrets (
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS employee_sequence (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    next_number INTEGER NOT NULL CHECK(next_number>0)
);
INSERT OR IGNORE INTO employee_sequence VALUES(1,1);
"""

MESSAGING = """
CREATE TABLE IF NOT EXISTS message_sequence (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    sequence INTEGER NOT NULL DEFAULT 0 CHECK(sequence>=0)
);
INSERT OR IGNORE INTO message_sequence VALUES(1,0);
CREATE TABLE IF NOT EXISTS conversations (
    conversation_id TEXT PRIMARY KEY,
    sequence INTEGER NOT NULL UNIQUE,
    audience_key TEXT NOT NULL,
    subject TEXT,
    audience_json TEXT NOT NULL,
    continues TEXT REFERENCES conversations(conversation_id),
    created_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS no_subject_audience
    ON conversations(audience_key) WHERE subject IS NULL;
CREATE TABLE IF NOT EXISTS messages (
    message_id TEXT PRIMARY KEY,
    sequence INTEGER NOT NULL UNIQUE,
    conversation_id TEXT NOT NULL REFERENCES conversations(conversation_id),
    author_id TEXT NOT NULL,
    author_address TEXT NOT NULL,
    author_identity TEXT NOT NULL,
    recipients_json TEXT NOT NULL,
    participants_json TEXT NOT NULL,
    subject TEXT,
    body TEXT NOT NULL,
    attachments_json TEXT NOT NULL DEFAULT '[]',
    summary TEXT,
    created_at REAL NOT NULL,
    reply_to TEXT REFERENCES messages(message_id),
    regarding_kind TEXT CHECK(regarding_kind IN ('incident','request')),
    regarding_id TEXT,
    CHECK((regarding_kind IS NULL) = (regarding_id IS NULL))
);
CREATE INDEX IF NOT EXISTS messages_by_conversation ON messages(conversation_id, sequence);
CREATE TABLE IF NOT EXISTS message_deliveries (
    message_id TEXT NOT NULL REFERENCES messages(message_id),
    employee_id TEXT NOT NULL,
    disposition TEXT NOT NULL DEFAULT 'pending'
        CHECK(disposition IN ('pending','read','dismissed','undeliverable')),
    disposition_at REAL,
    read_sequence INTEGER,
    read_activation_id TEXT REFERENCES activations(activation_id),
    failure_reason TEXT,
    action_required INTEGER NOT NULL DEFAULT 1 CHECK(action_required IN (0, 1)),
    scheduling_priority INTEGER NOT NULL DEFAULT 0,
    scheduling_ready_at REAL,
    PRIMARY KEY(message_id, employee_id)
);
CREATE TABLE IF NOT EXISTS message_read_sequence (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    sequence INTEGER NOT NULL DEFAULT 0 CHECK(sequence>=0)
);
INSERT OR IGNORE INTO message_read_sequence VALUES(1,0);
CREATE INDEX IF NOT EXISTS pending_mail
    ON message_deliveries(employee_id, disposition, message_id);
CREATE INDEX IF NOT EXISTS delivery_scheduling
    ON message_deliveries(employee_id, scheduling_ready_at)
    WHERE disposition='pending' AND scheduling_ready_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS reads_by_activation
    ON message_deliveries(read_activation_id, disposition_at);
CREATE TABLE IF NOT EXISTS delivery_bounces (
    original_message_id TEXT NOT NULL REFERENCES messages(message_id),
    recipient_id TEXT NOT NULL,
    bounce_message_id TEXT NOT NULL REFERENCES messages(message_id),
    PRIMARY KEY(original_message_id, recipient_id)
);
"""

SCHEDULING = """
CREATE VIEW IF NOT EXISTS scheduling_opportunities AS
    SELECT employee_id,reason,priority,ready_at,created_at,source_id,
           request_id AS execution_request_id
    FROM execution_requests
    UNION ALL
    SELECT d.employee_id,'message',d.scheduling_priority,d.scheduling_ready_at,
           m.created_at,d.message_id,NULL
    FROM message_deliveries d JOIN messages m USING(message_id)
    WHERE d.disposition='pending' AND d.scheduling_ready_at IS NOT NULL;
"""

ACCOUNTS = """
CREATE TABLE IF NOT EXISTS execution_bindings (
    session_id TEXT PRIMARY KEY,
    employee_id TEXT NOT NULL REFERENCES roles(employee_id),
    profile TEXT NOT NULL,
    account_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    settings_json TEXT NOT NULL,
    account_json TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS execution_incidents (
    incident_id TEXT PRIMARY KEY,
    scope TEXT NOT NULL CHECK(scope IN ('account','profile')),
    dependency TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('auth','config','quota','outage')),
    until_at REAL,
    created_at REAL NOT NULL,
    resolved_at REAL,
    resolved_by TEXT CHECK(resolved_by IN ('owner','expired','superseded')),
    -- The recognized provider or credential code that opened the hold, when one was reported.
    code TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_dependency_incident
    ON execution_incidents(scope,dependency) WHERE resolved_at IS NULL;
CREATE TABLE IF NOT EXISTS incident_roles (
    incident_id TEXT NOT NULL REFERENCES execution_incidents(incident_id),
    employee_id TEXT NOT NULL REFERENCES roles(employee_id),
    manager_id TEXT NOT NULL,
    PRIMARY KEY(incident_id,employee_id,manager_id)
);
CREATE TABLE IF NOT EXISTS account_observations (
    account_id TEXT PRIMARY KEY,
    remaining_fraction REAL,
    observed_at REAL NOT NULL,
    valid_for REAL NOT NULL,
    source TEXT NOT NULL
);
-- Latest allowance windows copied from provider streams; admission uses only fresh windows.
CREATE TABLE IF NOT EXISTS subscription_readings (
    account_id TEXT PRIMARY KEY,
    windows_json TEXT NOT NULL,
    observed_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS role_dependencies (
    employee_id TEXT PRIMARY KEY REFERENCES roles(employee_id),
    incident_id TEXT NOT NULL REFERENCES execution_incidents(incident_id)
);
"""

TELEMETRY = """
CREATE TABLE IF NOT EXISTS context_sessions (
    session_id TEXT PRIMARY KEY,
    employee_id TEXT NOT NULL REFERENCES roles(employee_id),
    execution_profile TEXT NOT NULL,
    provider TEXT,
    soft_context_window INTEGER,
    advisory_fraction REAL NOT NULL,
    handoff_reserve INTEGER NOT NULL,
    current_context_tokens INTEGER,
    high_water_context_tokens INTEGER,
    provider_context_window INTEGER,
    cumulative_input_tokens INTEGER,
    cumulative_cached_input_tokens INTEGER,
    cumulative_output_tokens INTEGER,
    cumulative_reasoning_output_tokens INTEGER,
    native_compactions INTEGER,
    observed_at REAL,
    source TEXT
);
CREATE INDEX IF NOT EXISTS context_sessions_by_employee
    ON context_sessions(employee_id, observed_at);
CREATE TABLE IF NOT EXISTS activation_usage (
    activation_id TEXT PRIMARY KEY REFERENCES activations(activation_id),
    session_id TEXT NOT NULL,
    employee_id TEXT NOT NULL,
    current_context_tokens INTEGER,
    high_water_context_tokens INTEGER,
    provider_context_window INTEGER,
    input_tokens INTEGER,
    cached_input_tokens INTEGER,
    output_tokens INTEGER,
    reasoning_output_tokens INTEGER,
    native_compactions INTEGER,
    observed_at REAL NOT NULL,
    source TEXT NOT NULL,
    resolved_model TEXT,
    last_presented_context_tokens INTEGER,
    last_presented_at REAL
);
CREATE TABLE IF NOT EXISTS activation_tool_calls (
    activation_id TEXT NOT NULL REFERENCES activations(activation_id),
    tool TEXT NOT NULL,
    calls INTEGER NOT NULL,
    PRIMARY KEY(activation_id, tool)
);
"""

REMINDERS = """
CREATE TABLE IF NOT EXISTS reminders (
    number INTEGER PRIMARY KEY AUTOINCREMENT,
    reminder_id TEXT NOT NULL UNIQUE,
    employee_id TEXT NOT NULL REFERENCES roles(employee_id),
    due_at REAL NOT NULL,
    note TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending','released','cancelled')),
    created_at REAL NOT NULL,
    resolved_at REAL
);
CREATE INDEX IF NOT EXISTS due_reminders ON reminders(state,due_at);
"""

APPOINTMENTS = """
CREATE TABLE IF NOT EXISTS appointments (
    employee_id TEXT PRIMARY KEY REFERENCES roles(employee_id),
    kind TEXT NOT NULL CHECK(kind IN ('temporary','durable')),
    remaining_periods INTEGER NOT NULL CHECK(remaining_periods>=0),
    used_periods INTEGER NOT NULL DEFAULT 0
);
"""

ANALYSIS_HISTORY = """
CREATE TABLE IF NOT EXISTS analysis_events (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    observed_at REAL NOT NULL,
    kind TEXT NOT NULL,
    employee_id TEXT,
    activation_id TEXT,
    summary_run_id TEXT,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS analysis_events_by_time ON analysis_events(observed_at,sequence);
CREATE INDEX IF NOT EXISTS analysis_events_by_role_kind
    ON analysis_events(employee_id,kind,sequence);
CREATE INDEX IF NOT EXISTS analysis_events_by_summary_run
    ON analysis_events(kind,summary_run_id,sequence)
    WHERE summary_run_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS resource_samples (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    observed_at REAL NOT NULL,
    machine TEXT NOT NULL,
    boot TEXT,
    cpus INTEGER,
    memory_total_bytes INTEGER,
    memory_available_bytes INTEGER,
    memory_stall_usec INTEGER,
    memory_full_stall_usec INTEGER,
    cpu_stall_usec INTEGER,
    cpu_usec INTEGER,
    oom_kills INTEGER,
    swapouts INTEGER,
    compressed_bytes INTEGER,
    pressure_level INTEGER,
    disk_used_bytes INTEGER,
    disk_total_bytes INTEGER,
    host_footprint_bytes INTEGER,
    host_cpu_usec INTEGER
);
CREATE INDEX IF NOT EXISTS resource_samples_by_machine
    ON resource_samples(machine,observed_at);
"""

SUMMARIES = f"""
CREATE TABLE IF NOT EXISTS summary_runs (
    run_id TEXT PRIMARY KEY,
    started_at REAL NOT NULL,
    finished_at REAL,
    state TEXT NOT NULL CHECK(state IN ('running','summarized','unavailable')),
    input_bytes INTEGER NOT NULL,
    output_tokens INTEGER,
    latency_ms INTEGER,
    reason TEXT,
    account_id TEXT,
    profile TEXT,
    provider TEXT,
    model TEXT,
    deadline REAL,
    input_tokens INTEGER,
    cached_input_tokens INTEGER,
    output_token_usage INTEGER,
    reasoning_output_tokens INTEGER,
    provider_context_window INTEGER,
    native_compactions INTEGER,
    resolved_model TEXT,
    token_hash TEXT UNIQUE,
    provider_started_at REAL,
    lease_until REAL,
    kind TEXT NOT NULL DEFAULT 'summary',
    caller_activation_id TEXT REFERENCES activations(activation_id),
    stateless_slot INTEGER CHECK(stateless_slot >= 0 AND stateless_slot < {MAX_SUMMARY_CONCURRENCY})
);
CREATE INDEX IF NOT EXISTS summary_runs_by_account
    ON summary_runs(account_id, state);
CREATE INDEX IF NOT EXISTS llm_runs_by_caller
    ON summary_runs(caller_activation_id, state) WHERE kind='llm';
CREATE UNIQUE INDEX IF NOT EXISTS active_stateless_slots
    ON summary_runs(stateless_slot) WHERE state='running' AND stateless_slot IS NOT NULL;
"""

LEVELS = """
CREATE TABLE IF NOT EXISTS hire_levels (
    employee_id TEXT PRIMARY KEY REFERENCES roles(employee_id),
    state TEXT NOT NULL CHECK(state IN ('pending','chosen','defaulted','routed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    retry_at REAL,
    model_class TEXT,
    effort TEXT,
    reason TEXT,
    updated_at REAL NOT NULL
);
"""

GUIDANCE = """
CREATE TABLE IF NOT EXISTS role_guidance (
    employee_id TEXT PRIMARY KEY REFERENCES roles(employee_id),
    state TEXT NOT NULL CHECK(state IN ('pending','chosen','defaulted','owner')),
    revision INTEGER,
    attempts INTEGER NOT NULL DEFAULT 0,
    retry_at REAL,
    reason TEXT
);
"""

MAC_LEASE = """
CREATE TABLE IF NOT EXISTS mac_leases (
    lease_id TEXT PRIMARY KEY,
    station INTEGER NOT NULL,
    activation_id TEXT NOT NULL REFERENCES activations(activation_id),
    employee_id TEXT NOT NULL REFERENCES roles(employee_id),
    acquired_at REAL NOT NULL,
    released_at REAL,
    outcome TEXT CHECK(outcome IN ('released','release_failed','recovered')),
    checks_json TEXT
);
CREATE TABLE IF NOT EXISTS mac_lease_events (
    at REAL NOT NULL,
    employee_id TEXT NOT NULL REFERENCES roles(employee_id),
    activation_id TEXT NOT NULL REFERENCES activations(activation_id),
    event TEXT NOT NULL
        CHECK(event IN ('granted','busy','released','release_failed','recovered')),
    lease_id TEXT REFERENCES mac_leases(lease_id),
    -- A 'busy' event is about every station at once, so it names no lease or station.
    station INTEGER
);
-- What each brokered desktop call cost. Never its arguments or its result: typed text
-- and captured images stay out of the database.
CREATE TABLE IF NOT EXISTS mac_operations (
    at REAL NOT NULL,
    lease_id TEXT NOT NULL REFERENCES mac_leases(lease_id),
    station INTEGER NOT NULL,
    employee_id TEXT NOT NULL REFERENCES roles(employee_id),
    activation_id TEXT NOT NULL REFERENCES activations(activation_id),
    op TEXT NOT NULL,
    duration_ms REAL NOT NULL,
    outcome TEXT NOT NULL  -- 'ok', or the reason the request was refused
);
"""

GITHUB = """
CREATE TABLE IF NOT EXISTS github_app (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    app_id INTEGER NOT NULL,
    organization TEXT NOT NULL,
    installation_id INTEGER NOT NULL,
    bot_login TEXT NOT NULL,
    bot_user_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS github_repositories (
    repository TEXT PRIMARY KEY,
    employee_id TEXT NOT NULL REFERENCES roles(employee_id),
    purpose TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS github_grants (
    repository TEXT NOT NULL,
    address TEXT NOT NULL,
    access TEXT NOT NULL CHECK(access IN ('read','write')),
    source TEXT NOT NULL CHECK(source IN ('created','requested','owner')),
    created_at REAL NOT NULL,
    PRIMARY KEY(repository,address)
);
-- An owner's standing refusal. The address covers its subtree; '' is every role.
CREATE TABLE IF NOT EXISTS github_revocations (
    repository TEXT NOT NULL,
    address TEXT NOT NULL,
    revoked_at REAL NOT NULL,
    PRIMARY KEY(repository,address)
);
"""

REQUESTS = """
CREATE TABLE IF NOT EXISTS owner_requests (
    request_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    employee_id TEXT NOT NULL REFERENCES roles(employee_id),
    activation_id TEXT REFERENCES activations(activation_id),
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','granted','denied','withdrawn')),
    created_at REAL NOT NULL,
    decided_at REAL,
    decided_by TEXT CHECK(decided_by IN ('owner','runtime')),
    decision_note TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_request_per_role_kind_and_resource
    ON owner_requests(employee_id,kind,json_extract(payload_json,'$.resource'))
    WHERE status='pending';
"""

HOSTS = """
CREATE TABLE IF NOT EXISTS network_hosts (
    host TEXT PRIMARY KEY,
    source TEXT NOT NULL CHECK(source IN ('request','owner')),
    granted_at REAL NOT NULL
);
"""

SCHEMAS = (
    STORE,
    MESSAGING,
    SCHEDULING,
    ACCOUNTS,
    TELEMETRY,
    REMINDERS,
    APPOINTMENTS,
    ANALYSIS_HISTORY,
    SUMMARIES,
    LEVELS,
    GUIDANCE,
    MAC_LEASE,
    GITHUB,
    REQUESTS,
    HOSTS,
)
