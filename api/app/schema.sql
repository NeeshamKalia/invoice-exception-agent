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

-- Added after the first version. Every statement can run again safely.
alter table users drop constraint if exists users_role_check;
alter table users add constraint users_role_check check (role in ('clerk','approver','admin'));
alter table users add column if not exists approval_limit numeric;  -- null: no limit
alter table users add column if not exists active boolean not null default true;
alter table users add column if not exists must_change_password boolean not null default false;
alter table users add column if not exists session_version int not null default 0;

alter table vendors add column if not exists phone text;
alter table vendors add column if not exists phone_changed_at timestamptz;
alter table po_lines add column if not exists imported_by bigint references users(id);

alter table invoices add column if not exists priority int not null default 2;
alter table invoices add column if not exists hold_reason text;
alter table invoices add column if not exists held_by bigint references users(id);
alter table invoices add column if not exists held_at timestamptz;
alter table invoices add column if not exists export_id bigint;
alter table invoices add column if not exists run int not null default 0;

create table if not exists rules (key text primary key, value numeric not null);

create table if not exists bank_changes (
  id bigserial primary key, vendor_id text not null references vendors(id), invoice_id bigint references invoices(id),
  bank_account text not null, ifsc text not null,
  requested_by bigint not null references users(id), requested_at timestamptz not null default now(),
  phone text, person text, note text, called_by bigint references users(id), called_at timestamptz,
  status text not null default 'open' check (status in ('open','confirmed','approved','rejected')),
  closed_by bigint references users(id), closed_at timestamptz
);
create unique index if not exists bank_changes_one_open on bank_changes (vendor_id) where status in ('open','confirmed');

create table if not exists imports (
  id bigserial primary key, kind text not null, filename text not null, user_id bigint not null references users(id),
  at timestamptz not null default now(), added int not null, changed int not null, same int not null,
  rejected jsonb not null default '[]'
);
create table if not exists receipts (
  grn_number text not null, po_number text not null, sku text not null, qty numeric not null, received_on date,
  imported_by bigint references users(id), primary key (grn_number, po_number, sku)
);
create table if not exists gstr2b (
  gstin text not null, number_key text not null, invoice_number text not null, invoice_date date,
  taxable numeric not null, tax numeric not null, primary key (gstin, number_key)
);
create table if not exists exports (
  id bigserial primary key, user_id bigint not null references users(id), at timestamptz not null default now()
);

-- Each entry carries a hash of itself and the one before, so a changed or missing entry breaks the chain
-- even for someone who can switch the trigger off.
create or replace function audit_hash(prev text, id bigint, invoice_id bigint, actor text, action text, detail jsonb,
  at timestamptz) returns text language sql immutable as
$$ select encode(sha256(convert_to(jsonb_build_array(prev, id, invoice_id, actor, action, detail,
     extract(epoch from at))::text, 'UTF8')), 'hex') $$;
-- The number of entries and the last hash are also kept apart, so that removing the newest entries shows. Someone who owns
-- the database could change both, so every register and the server's own log carry them outside it as well.
create table if not exists audit_head (only_row boolean primary key default true check (only_row), entries bigint not null, hash text);
create or replace function audit_chain() returns trigger language plpgsql as
$$ begin
  perform pg_advisory_xact_lock(7002);  -- one entry at a time, so ids and hashes are in the same order
  new.id := nextval('audit_log_id_seq');
  new.hash := audit_hash((select h.hash from audit_head h), new.id, new.invoice_id, new.actor, new.action, new.detail, new.at);
  update audit_head set entries = entries + 1, hash = new.hash;
  return new;
end $$;
-- Hashes older entries once, when the column is first added. Running it again would hide a change.
do $$ declare r record; prev text; begin
  if not exists (select 1 from information_schema.columns where table_schema = current_schema()
                 and table_name = 'audit_log' and column_name = 'hash') then
    alter table audit_log add column hash text;
    alter table audit_log disable trigger audit_no_change;
    for r in select * from audit_log order by id loop
      prev := audit_hash(prev, r.id, r.invoice_id, r.actor, r.action, r.detail, r.at);
      update audit_log set hash = prev where id = r.id;
    end loop;
    alter table audit_log enable trigger audit_no_change;
  end if;
end $$;
insert into audit_head (entries, hash) select count(*), (select hash from audit_log order by id desc limit 1) from audit_log
  on conflict do nothing;
drop trigger if exists audit_add on audit_log;
create trigger audit_add before insert on audit_log for each row execute function audit_chain();

alter table vendors add column if not exists confirmed boolean not null default true;
create table if not exists confirmations (
  id bigserial primary key, kind text not null check (kind in ('phone','suppliers','access','password','rules')),
  subject text not null, summary text not null, payload jsonb not null,
  requested_by bigint not null references users(id), requested_at timestamptz not null default now(),
  status text not null default 'waiting' check (status in ('waiting','confirmed','refused','replaced')),
  closed_by bigint references users(id), closed_at timestamptz
);
alter table po_lines add column if not exists loaded_at timestamptz;
-- Suspected fraud needs two approvers. The first is kept with the version of the result they saw.
alter table invoices add column if not exists first_approver bigint references users(id);
alter table invoices add column if not exists first_seen text;
