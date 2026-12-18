-- schemas for the agent, the domain service keeps its own schema
create extension if not exists vector;
create schema if not exists agent;
create schema if not exists domain;

-- agent side

create table if not exists agent.meta (
    key text primary key,
    value text not null
);

create table if not exists agent.documents (
    document_id text not null,
    version integer not null,
    title text not null,
    text text not null,
    scope text not null,
    tenant_id text,
    status text not null,
    source_kind text not null,
    chunk_count integer not null default 0,
    indexed_at timestamptz not null default now(),
    primary key (document_id, version)
);

create table if not exists agent.knowledge_chunks (
    chunk_id text primary key,
    document_id text not null,
    version integer not null,
    ord integer not null,
    text text not null,
    is_active boolean not null default false,
    embedding vector(__EMB_DIM__) not null,
    created_at timestamptz not null default now(),
    foreign key (document_id, version) references agent.documents (document_id, version)
);

create index if not exists knowledge_chunks_doc_idx
    on agent.knowledge_chunks (document_id, version, is_active);

create table if not exists agent.dialogs (
    dialog_id text primary key,
    user_id text not null,
    session text not null,
    created_at timestamptz not null default now(),
    unique (user_id, session)
);

create table if not exists agent.messages (
    id bigserial primary key,
    dialog_id text not null references agent.dialogs (dialog_id),
    role text not null,
    text text not null,
    request_id text,
    created_at timestamptz not null default now()
);

create index if not exists messages_dialog_idx on agent.messages (dialog_id, id);

create table if not exists agent.agent_requests (
    request_id text primary key,
    dialog_id text not null references agent.dialogs (dialog_id),
    user_id text not null,
    request_key text not null,
    text text not null,
    state text not null,
    error text,
    model text,
    config_version text,
    prompt_version text,
    tool_schema_version text,
    corpus_version text,
    ttft_ms double precision,
    duration_ms double precision,
    events jsonb not null default '[]'::jsonb,
    usage jsonb not null default '{}'::jsonb,
    created_at timestamptz not null default now(),
    finished_at timestamptz,
    unique (user_id, dialog_id, request_key)
);

create unique index if not exists one_running_per_dialog
    on agent.agent_requests (dialog_id) where state = 'running';

create table if not exists agent.request_stages (
    id bigserial primary key,
    request_id text not null references agent.agent_requests (request_id) on delete cascade,
    seq integer not null,
    kind text not null,
    name text not null,
    ok boolean not null default true,
    duration_ms double precision,
    payload jsonb not null default '{}'::jsonb,
    created_at timestamptz not null default now()
);

create index if not exists stages_request_idx on agent.request_stages (request_id, seq);

create table if not exists agent.memory_facts (
    id bigserial primary key,
    user_id text not null,
    key text not null,
    value text not null,
    version integer not null,
    is_current boolean not null default true,
    created_at timestamptz not null default now(),
    deleted_at timestamptz,
    unique (user_id, key, version)
);

create index if not exists memory_facts_owner_idx on agent.memory_facts (user_id, key, is_current);

create table if not exists agent.memory_index (
    fact_id bigint primary key references agent.memory_facts (id) on delete cascade,
    version integer not null,
    embedding vector(__EMB_DIM__) not null,
    created_at timestamptz not null default now()
);

create table if not exists agent.proposals (
    proposal_id text primary key,
    dialog_id text not null references agent.dialogs (dialog_id),
    user_id text not null,
    service_id text not null,
    subject text not null,
    description text not null,
    priority text not null,
    content_hash text not null,
    status text not null default 'pending',
    ticket_id text,
    created_at timestamptz not null default now(),
    decided_at timestamptz
);

create index if not exists proposals_dialog_idx on agent.proposals (dialog_id, created_at);

create table if not exists agent.confirmations (
    id bigserial primary key,
    user_id text not null,
    proposal_id text not null references agent.proposals (proposal_id),
    content_hash text not null,
    idempotency_key text not null,
    state text not null,
    ticket_id text,
    detail text,
    created_at timestamptz not null default now(),
    unique (user_id, idempotency_key)
);

-- domain side, the small training http service

create table if not exists domain.identities (
    user_id text primary key,
    tenant_id text not null,
    role text not null
);

create table if not exists domain.accounts (
    tenant_id text primary key,
    name text not null,
    plan text not null,
    region text not null,
    storage_used_gib double precision not null,
    storage_limit_gib double precision not null
);

create table if not exists domain.service_statuses (
    service_id text not null,
    region text not null,
    status text not null,
    incident_id text,
    description text not null,
    primary key (service_id, region)
);

create table if not exists domain.tickets (
    ticket_id text primary key,
    user_id text not null,
    tenant_id text not null,
    service_id text not null,
    subject text not null,
    description text not null,
    priority text not null,
    status text not null,
    created_at timestamptz not null default now()
);

create sequence if not exists domain.ticket_seq start with 201;

create table if not exists domain.write_keys (
    key text primary key,
    user_id text not null,
    request_hash text not null,
    ticket_id text not null references domain.tickets (ticket_id),
    created_at timestamptz not null default now()
);

create table if not exists agent.faults (
    name text primary key,
    armed boolean not null default false,
    hits integer not null default 0
);

create table if not exists domain.faults (
    name text primary key,
    armed boolean not null default false,
    hits integer not null default 0
);
