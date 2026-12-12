-- Supabase schema for the Telegram AI Coding Assistant (idempotent)
create table if not exists public.tg_users (
  tg_user_id   bigint primary key,
  username     text,
  first_name   text,
  created_at   timestamptz not null default now(),
  last_seen_at timestamptz not null default now()
);

create table if not exists public.tg_conversations (
  id          bigserial primary key,
  tg_user_id  bigint not null references public.tg_users(tg_user_id) on delete cascade,
  title       text not null default 'New chat',
  created_at  timestamptz not null default now(),
  updated_at  timestamptz not null default now()
);
create index if not exists idx_tg_conversations_user on public.tg_conversations(tg_user_id, updated_at desc);

create table if not exists public.tg_messages (
  id              bigserial primary key,
  conversation_id bigint not null references public.tg_conversations(id) on delete cascade,
  role            text not null check (role in ('user','assistant','system')),
  content         text not null,
  tokens          integer,
  created_at      timestamptz not null default now()
);
create index if not exists idx_tg_messages_conv on public.tg_messages(conversation_id, id);

create table if not exists public.tg_user_settings (
  tg_user_id    bigint primary key references public.tg_users(tg_user_id) on delete cascade,
  model         text not null default 'glm-5.3-flash',
  daily_cap     integer not null default 100,
  updated_at    timestamptz not null default now()
);

create table if not exists public.tg_usage (
  day         date not null,
  tg_user_id  bigint not null references public.tg_users(tg_user_id) on delete cascade,
  n_requests  integer not null default 0,
  primary key (day, tg_user_id)
);
