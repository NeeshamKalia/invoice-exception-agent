create extension if not exists vector;

create table if not exists users (
  id bigserial primary key, email text unique not null, name text not null,
  role text not null check (role in ('clerk','approver')), password_hash text not null
);
create table if not exists login_failures (
  key text not null, at timestamptz not null default now()
);
create index if not exists login_failures_key on login_failures (key, at);

create table if not exists vendors (
  id text primary key, name text not null, gstin text unique not null,
  bank_account text not null, ifsc text not null
);
create table if not exists po_lines (
  po_number text not null, line_no int not null, vendor_id text not null references vendors(id),
  sku text not null, description text not null, hsn text not null,
  qty numeric not null, unit_price numeric not null, gst_rate numeric not null,
  received numeric not null default 0, billed numeric not null default 0,
  primary key (po_number, line_no)
);
create table if not exists invoices (
  id bigserial primary key, sha256 text unique, filename text, file_key text,
  status text not null check (status in
    ('queued','processing','needs_review','cleared','approved','rejected','posted')),
  vendor_id text references vendors(id), invoice_number text, invoice_date date, po_number text,
  total numeric, data jsonb, match jsonb, report jsonb, engine text,
  uploaded_by bigint references users(id), created_at timestamptz not null default now(),
  decided_by bigint references users(id), decided_at timestamptz, decision_note text
);
create index if not exists invoices_status on invoices (status, id desc);
create index if not exists invoices_vendor on invoices (vendor_id, invoice_number);

create table if not exists jobs (
  id bigserial primary key, invoice_id bigint unique not null references invoices(id),
  attempts int not null default 0, run_after timestamptz not null default now(),
  locked_until timestamptz, done boolean not null default false, last_error text
);
create table if not exists chunks (
  id text primary key, doc text not null, title text not null, heading text not null,
  body text not null, vendor_id text, embedding vector(384) not null,
  tsv tsvector generated always as
    (setweight(to_tsvector('english', heading), 'A') || to_tsvector('english', body)) stored
);
create index if not exists chunks_tsv on chunks using gin (tsv);
create index if not exists chunks_vec on chunks using hnsw (embedding vector_cosine_ops);

create table if not exists llm_calls (
  id bigserial primary key, invoice_id bigint, purpose text not null, provider text not null,
  model text not null, prompt_version text, ok boolean not null, error text,
  input_tokens int, output_tokens int, cache_read_tokens int, cost_usd numeric,
  latency_ms int, at timestamptz not null default now()
);
create table if not exists audit_log (
  id bigserial primary key, invoice_id bigint, actor text not null, action text not null,
  detail jsonb not null default '{}', at timestamptz not null default now()
);
create index if not exists audit_invoice on audit_log (invoice_id, id);

create or replace function audit_is_append_only() returns trigger language plpgsql as
$$ begin raise exception 'audit_log is append-only'; end $$;
drop trigger if exists audit_no_change on audit_log;
create trigger audit_no_change before update or delete or truncate on audit_log
  for each statement execute function audit_is_append_only();
