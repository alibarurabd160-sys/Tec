-- Supabase → SQL Editor এ পুরোটা পেস্ট করে Run করুন।
-- আগে একবার রান করে থাকলেও আবার রান করা নিরাপদ (পুরনো ডেটা মুছবে না)।

create table if not exists resellers (
  id uuid primary key default gen_random_uuid(),
  username text unique not null,
  password_hash text not null,
  credits integer not null default 0,
  active boolean not null default true,
  created_at timestamptz not null default now()
);

create table if not exists licenses (
  id uuid primary key default gen_random_uuid(),
  key text unique not null,
  duration_hours integer not null,
  device_id text,
  activated_at timestamptz,
  expires_at timestamptz,
  revoked boolean not null default false,
  note text,
  created_at timestamptz not null default now()
);

alter table licenses
  add column if not exists reseller_id uuid references resellers(id) on delete set null;

alter table licenses add column if not exists first_ip text;
alter table licenses add column if not exists last_ip text;
alter table licenses add column if not exists last_seen_at timestamptz;
alter table licenses add column if not exists use_count integer not null default 0;

create table if not exists key_logs (
  id uuid primary key default gen_random_uuid(),
  license_id uuid not null references licenses(id) on delete cascade,
  ip text,
  device_id text,
  result text not null,
  created_at timestamptz not null default now()
);
create index if not exists key_logs_license_idx on key_logs(license_id, created_at desc);

create table if not exists settings (
  key text primary key,
  value text not null
);

-- RLS চালু, কোনো policy নেই: anon key দিয়ে কেউ কিছু পড়তে/লিখতে পারবে না।
alter table resellers enable row level security;
alter table licenses enable row level security;
alter table settings enable row level security;
alter table key_logs enable row level security;
