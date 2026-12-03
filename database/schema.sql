-- ============================================================================
-- GroupPilot — complete Supabase / PostgreSQL schema
-- ============================================================================
-- Safe to run repeatedly: every statement is idempotent (IF NOT EXISTS).
-- Run this BEFORE deploying the upgraded bot.
--
-- Security model
-- --------------
-- The bot uses the Supabase SERVICE ROLE key on the server only.
-- Row Level Security is ENABLED on every table and NO anon policies are
-- created. That means the public anon key cannot read or write anything.
-- Never ship the service_role key to a browser, a static file or a repo.
-- ============================================================================

create extension if not exists pgcrypto;

-- ---------------------------------------------------------------------------
-- Core: users
-- ---------------------------------------------------------------------------
create table if not exists public.users (
    telegram_id   bigint primary key,
    username      text,
    first_name    text,
    last_name     text,
    language_code text,
    is_admin      boolean not null default false,
    is_blocked    boolean not null default false,
    joined_at     timestamptz not null default now(),
    last_seen     timestamptz not null default now()
);

-- ---------------------------------------------------------------------------
-- Groups (one row per Telegram group, fully independent settings)
-- ---------------------------------------------------------------------------
create table if not exists public.groups (
    chat_id                  bigint primary key,
    chat_title               text,
    chat_username            text,
    added_by                 bigint,
    added_by_username        text,
    bot_is_admin             boolean not null default false,
    member_count             integer not null default 0,

    -- content moderation
    delete_promotions        boolean not null default false,
    delete_links             boolean not null default false,
    sticker_protect          boolean not null default false,
    max_word_count           integer not null default 0,
    max_warnings             integer not null default 3,
    warning_timer            integer not null default 30,
    welcome_message          text,
    welcome_timer            integer not null default 0,
    delete_join_messages     boolean not null default false,
    require_approval         boolean not null default false,
    auto_approve             boolean not null default false,
    force_sub_channel        text,
    force_sub_message_timer  integer not null default 60,

    -- security (added by the 2026 upgrade)
    captcha_enabled          boolean not null default false,
    captcha_mode             text not null default 'button',   -- button | math | text
    captcha_timeout          integer not null default 120,     -- seconds
    captcha_kick             boolean not null default true,
    anti_flood_enabled       boolean not null default false,
    flood_limit              integer not null default 8,        -- messages
    flood_window             integer not null default 10,       -- seconds
    flood_action             text not null default 'mute',      -- mute | kick | ban
    flood_mute_minutes       integer not null default 10,
    anti_raid_enabled        boolean not null default false,
    raid_join_threshold      integer not null default 15,       -- joins / window
    raid_window              integer not null default 60,       -- seconds
    raid_action              text not null default 'lockdown',  -- lockdown | notify
    lockdown                 boolean not null default false,
    log_channel_id           bigint,
    ai_moderation_enabled    boolean not null default false,
    ai_confidence_threshold  real not null default 0.85,
    rules_text               text,
    rules_reminder_hours     integer not null default 24,
    block_media              boolean not null default false,
    block_documents          boolean not null default false,
    block_gifs               boolean not null default false,
    block_forwards           boolean not null default true,
    delete_commands          boolean not null default true,

    created_at               timestamptz not null default now(),
    updated_at               timestamptz not null default now()
);

create index if not exists groups_added_by_idx on public.groups (added_by);

-- ---------------------------------------------------------------------------
-- Group members / activity
-- ---------------------------------------------------------------------------
create table if not exists public.group_members (
    id            bigserial primary key,
    chat_id       bigint not null references public.groups(chat_id) on delete cascade,
    user_id       bigint not null,
    username      text,
    first_name    text,
    message_count bigint not null default 0,
    trusted       boolean not null default false,
    joined_at     timestamptz not null default now(),
    last_active   timestamptz not null default now(),
    unique (chat_id, user_id)
);
create index if not exists group_members_chat_idx on public.group_members (chat_id, last_active desc);
create index if not exists group_members_user_idx on public.group_members (user_id);

-- ---------------------------------------------------------------------------
-- Moderation records
-- ---------------------------------------------------------------------------
create table if not exists public.warnings (
    id         bigserial primary key,
    chat_id    bigint not null references public.groups(chat_id) on delete cascade,
    user_id    bigint not null,
    username   text,
    warned_by  bigint not null default 0,
    reason     text,
    warned_at  timestamptz not null default now()
);
create index if not exists warnings_chat_user_idx on public.warnings (chat_id, user_id);
create index if not exists warnings_chat_time_idx on public.warnings (chat_id, warned_at desc);

create table if not exists public.bans (
    id         bigserial primary key,
    chat_id    bigint not null references public.groups(chat_id) on delete cascade,
    user_id    bigint not null,
    username   text,
    banned_by  bigint not null default 0,
    reason     text,
    banned_at  timestamptz not null default now(),
    is_active  boolean not null default true
);
create index if not exists bans_chat_user_idx on public.bans (chat_id, user_id, is_active);
create index if not exists bans_chat_time_idx on public.bans (chat_id, banned_at desc);

create table if not exists public.mutes (
    id          bigserial primary key,
    chat_id     bigint not null references public.groups(chat_id) on delete cascade,
    user_id     bigint not null,
    username    text,
    muted_by    bigint not null default 0,
    reason      text,
    muted_at    timestamptz not null default now(),
    mute_until  timestamptz not null,
    is_active   boolean not null default true
);
create index if not exists mutes_active_idx on public.mutes (is_active, mute_until);
create index if not exists mutes_chat_user_idx on public.mutes (chat_id, user_id, is_active);

-- ---------------------------------------------------------------------------
-- Reports / join requests / notes / force-subscribe
-- ---------------------------------------------------------------------------
create table if not exists public.reports (
    id                bigserial primary key,
    chat_id           bigint not null references public.groups(chat_id) on delete cascade,
    reporter_id       bigint not null,
    reporter_username text,
    reported_user_id  bigint not null,
    reported_username text,
    reason            text,
    status            text not null default 'pending',  -- pending | resolved | dismissed
    reviewed_by       bigint,
    reviewed_at       timestamptz,
    reported_at       timestamptz not null default now()
);
create index if not exists reports_chat_status_idx on public.reports (chat_id, status, reported_at desc);

create table if not exists public.join_requests (
    id            bigserial primary key,
    chat_id       bigint not null,
    user_id       bigint not null,
    username      text,
    first_name    text,
    status        text not null default 'pending',  -- pending | approved | rejected
    reviewed_by   bigint,
    reviewed_at   timestamptz,
    requested_at  timestamptz not null default now(),
    unique (chat_id, user_id)
);
create index if not exists join_requests_status_idx on public.join_requests (chat_id, status, requested_at desc);

create table if not exists public.notes (
    id         bigserial primary key,
    chat_id    bigint not null references public.groups(chat_id) on delete cascade,
    name       text not null,
    content    text not null,
    added_by   bigint,
    created_at timestamptz not null default now(),
    unique (chat_id, name)
);

create table if not exists public.force_sub (
    id               bigserial primary key,
    chat_id          bigint not null references public.groups(chat_id) on delete cascade,
    channel_id       bigint not null,
    channel_title    text,
    channel_username text,
    added_by         bigint not null default 0,
    is_active        boolean not null default true,
    unique (chat_id, channel_id)
);

create table if not exists public.banned_words (
    id         bigserial primary key,
    chat_id    bigint not null references public.groups(chat_id) on delete cascade,
    word       text not null,
    added_by   bigint,
    created_at timestamptz not null default now(),
    unique (chat_id, word)
);

-- ---------------------------------------------------------------------------
-- Deferred deletions (welcome/auto-delete messages)
-- ---------------------------------------------------------------------------
create table if not exists public.pending_deletions (
    id         bigserial primary key,
    chat_id    bigint not null,
    message_id bigint not null,
    delete_at  timestamptz not null,
    created_at timestamptz not null default now(),
    unique (chat_id, message_id)
);
create index if not exists pending_deletions_due_idx on public.pending_deletions (delete_at);

-- ---------------------------------------------------------------------------
-- Channels
-- ---------------------------------------------------------------------------
create table if not exists public.channel_settings (
    channel_id      bigint primary key,
    channel_title   text,
    channel_username text,
    added_by        bigint,
    auto_approve    boolean not null default true,
    approval_delay  integer not null default 0,
    welcome_message text,
    welcome_timer   integer not null default 0,
    discussion_group_id bigint,
    created_at      timestamptz not null default now(),
    updated_at      timestamptz not null default now()
);
create index if not exists channel_settings_added_by_idx on public.channel_settings (added_by);

create table if not exists public.channel_members (
    id            bigserial primary key,
    channel_id    bigint not null,
    user_id       bigint not null,
    username      text,
    first_name    text,
    invite_source text,
    onboarded     boolean not null default false,
    onboarded_at  timestamptz,
    joined_at     timestamptz not null default now(),
    unique (channel_id, user_id)
);
create index if not exists channel_members_channel_idx on public.channel_members (channel_id, joined_at desc);

create table if not exists public.scheduled_posts (
    id            bigserial primary key,
    channel_id    bigint not null,
    content       text,
    scheduled_at  timestamptz not null,
    added_by      bigint,
    parse_mode    text,
    buttons_json  text,
    photo_file_id text,
    media_group   text,
    status        text not null default 'pending',  -- pending | sent | failed | cancelled
    error         text,
    created_at    timestamptz not null default now(),
    sent_at       timestamptz
);
create index if not exists scheduled_posts_due_idx on public.scheduled_posts (status, scheduled_at);

-- ---------------------------------------------------------------------------
-- 2026 upgrade: CAPTCHA sessions
-- ---------------------------------------------------------------------------
create table if not exists public.captcha_sessions (
    id            bigserial primary key,
    chat_id       bigint not null,
    user_id       bigint not null,
    answer        text,
    message_id    bigint,
    attempts      integer not null default 0,
    status        text not null default 'pending',  -- pending | passed | failed | expired
    created_at    timestamptz not null default now(),
    expires_at    timestamptz not null,
    unique (chat_id, user_id)
);
create index if not exists captcha_expiry_idx on public.captcha_sessions (status, expires_at);

-- ---------------------------------------------------------------------------
-- 2026 upgrade: moderation audit log (per group)
-- ---------------------------------------------------------------------------
create table if not exists public.moderation_logs (
    id          bigserial primary key,
    chat_id     bigint,
    actor_id    bigint,
    target_id   bigint,
    action      text not null,
    reason      text,
    metadata    jsonb not null default '{}'::jsonb,
    created_at  timestamptz not null default now()
);
create index if not exists moderation_logs_chat_idx on public.moderation_logs (chat_id, created_at desc);
create index if not exists moderation_logs_action_idx on public.moderation_logs (action, created_at desc);

-- ---------------------------------------------------------------------------
-- 2026 upgrade: domain policy
-- ---------------------------------------------------------------------------
create table if not exists public.blocked_domains (
    id         bigserial primary key,
    chat_id    bigint not null references public.groups(chat_id) on delete cascade,
    domain     text not null,
    added_by   bigint,
    created_at timestamptz not null default now(),
    unique (chat_id, domain)
);

create table if not exists public.trusted_domains (
    id         bigserial primary key,
    chat_id    bigint not null references public.groups(chat_id) on delete cascade,
    domain     text not null,
    added_by   bigint,
    created_at timestamptz not null default now(),
    unique (chat_id, domain)
);

-- ---------------------------------------------------------------------------
-- 2026 upgrade: delegated staff roles
-- ---------------------------------------------------------------------------
create table if not exists public.group_admins (
    id         bigserial primary key,
    chat_id    bigint not null references public.groups(chat_id) on delete cascade,
    user_id    bigint not null,
    role       text not null default 'moderator', -- owner | admin | senior_moderator | moderator | helper
    added_by   bigint,
    created_at timestamptz not null default now(),
    unique (chat_id, user_id)
);

-- ---------------------------------------------------------------------------
-- 2026 upgrade: automations (keyword triggers + custom commands)
-- ---------------------------------------------------------------------------
create table if not exists public.automations (
    id          bigserial primary key,
    chat_id     bigint not null references public.groups(chat_id) on delete cascade,
    kind        text not null default 'keyword',  -- keyword | command | welcome | rules_reminder
    trigger     text not null,
    response    text not null,
    match_type  text not null default 'contains', -- exact | contains | regex
    buttons_json text,
    enabled     boolean not null default true,
    created_by  bigint,
    created_at  timestamptz not null default now(),
    unique (chat_id, kind, trigger)
);

-- ---------------------------------------------------------------------------
-- 2026 upgrade: daily activity aggregates (analytics)
-- ---------------------------------------------------------------------------
create table if not exists public.group_stats_daily (
    id            bigserial primary key,
    chat_id       bigint not null references public.groups(chat_id) on delete cascade,
    day           date not null,
    messages      bigint not null default 0,
    joins         bigint not null default 0,
    leaves        bigint not null default 0,
    spam_deleted  bigint not null default 0,
    unique (chat_id, day)
);

-- ---------------------------------------------------------------------------
-- updated_at maintenance
-- ---------------------------------------------------------------------------
create or replace function public.touch_updated_at()
returns trigger language plpgsql as $$
begin
    new.updated_at = now();
    return new;
end;
$$;

drop trigger if exists groups_touch_updated_at on public.groups;
create trigger groups_touch_updated_at
    before update on public.groups
    for each row execute function public.touch_updated_at();

drop trigger if exists channel_settings_touch_updated_at on public.channel_settings;
create trigger channel_settings_touch_updated_at
    before update on public.channel_settings
    for each row execute function public.touch_updated_at();

-- ---------------------------------------------------------------------------
-- Row Level Security: deny all anon/authenticated access.
-- The server's service_role key bypasses RLS.
-- ---------------------------------------------------------------------------
do $$
declare t text;
begin
    foreach t in array array[
        'users','groups','group_members','warnings','bans','mutes','reports',
        'join_requests','notes','force_sub','banned_words','pending_deletions',
        'channel_settings','channel_members','scheduled_posts','captcha_sessions',
        'moderation_logs','blocked_domains','trusted_domains','group_admins',
        'automations','group_stats_daily'
    ]
    loop
        execute format('alter table public.%I enable row level security', t);
    end loop;
end;
$$;

-- ---------------------------------------------------------------------------
-- Useful RPC: atomic message counter (avoids read-modify-write races)
-- ---------------------------------------------------------------------------
create or replace function public.bump_group_member(
    p_chat_id bigint, p_user_id bigint, p_username text, p_first_name text
) returns void language sql as $$
    insert into public.group_members (chat_id, user_id, username, first_name, message_count, last_active)
    values (p_chat_id, p_user_id, p_username, p_first_name, 1, now())
    on conflict (chat_id, user_id) do update
        set message_count = public.group_members.message_count + 1,
            username      = excluded.username,
            first_name    = excluded.first_name,
            last_active   = now();
$$;

create or replace function public.bump_daily_stat(
    p_chat_id bigint, p_day date, p_messages int default 0,
    p_joins int default 0, p_leaves int default 0, p_spam int default 0
) returns void language sql as $$
    insert into public.group_stats_daily (chat_id, day, messages, joins, leaves, spam_deleted)
    values (p_chat_id, p_day, p_messages, p_joins, p_leaves, p_spam)
    on conflict (chat_id, day) do update
        set messages     = public.group_stats_daily.messages + excluded.messages,
            joins        = public.group_stats_daily.joins + excluded.joins,
            leaves       = public.group_stats_daily.leaves + excluded.leaves,
            spam_deleted = public.group_stats_daily.spam_deleted + excluded.spam_deleted;
$$;

-- ============================================================================
-- Column + unique-index reconciliation (safe to run on an existing database)
-- ============================================================================
-- `create table if not exists` never adds columns to a table that already
-- exists, so a database created by an older GroupPilot keeps its old shape and
-- PostgREST answers PGRST204 ("Could not find the 'x' column ... in the schema
-- cache"). Every column is therefore re-declared with ADD COLUMN IF NOT EXISTS,
-- and every ON CONFLICT target gets its unique index (without one PostgreSQL
-- answers 42P10 "there is no unique or exclusion constraint matching the ON
-- CONFLICT specification"). Additive only: nothing is dropped; the only
-- DELETE statements remove exact duplicate keys that would block an index.

-- users
alter table public.users add column if not exists telegram_id bigint;
alter table public.users add column if not exists username text;
alter table public.users add column if not exists first_name text;
alter table public.users add column if not exists last_name text;
alter table public.users add column if not exists language_code text;
alter table public.users add column if not exists is_admin boolean not null default false;
alter table public.users add column if not exists is_blocked boolean not null default false;
alter table public.users add column if not exists joined_at timestamptz not null default now();
alter table public.users add column if not exists last_seen timestamptz not null default now();

-- groups
alter table public.groups add column if not exists chat_id bigint;
alter table public.groups add column if not exists chat_title text;
alter table public.groups add column if not exists chat_username text;
alter table public.groups add column if not exists added_by bigint;
alter table public.groups add column if not exists added_by_username text;
alter table public.groups add column if not exists bot_is_admin boolean not null default false;
alter table public.groups add column if not exists member_count integer not null default 0;
alter table public.groups add column if not exists delete_promotions boolean not null default false;
alter table public.groups add column if not exists delete_links boolean not null default false;
alter table public.groups add column if not exists sticker_protect boolean not null default false;
alter table public.groups add column if not exists max_word_count integer not null default 0;
alter table public.groups add column if not exists max_warnings integer not null default 3;
alter table public.groups add column if not exists warning_timer integer not null default 30;
alter table public.groups add column if not exists welcome_message text;
alter table public.groups add column if not exists welcome_timer integer not null default 0;
alter table public.groups add column if not exists delete_join_messages boolean not null default false;
alter table public.groups add column if not exists require_approval boolean not null default false;
alter table public.groups add column if not exists auto_approve boolean not null default false;
alter table public.groups add column if not exists force_sub_channel text;
alter table public.groups add column if not exists force_sub_message_timer integer not null default 60;
alter table public.groups add column if not exists captcha_enabled boolean not null default false;
alter table public.groups add column if not exists captcha_mode text not null default 'button';
alter table public.groups add column if not exists captcha_timeout integer not null default 120;
alter table public.groups add column if not exists captcha_kick boolean not null default true;
alter table public.groups add column if not exists anti_flood_enabled boolean not null default false;
alter table public.groups add column if not exists flood_limit integer not null default 8;
alter table public.groups add column if not exists flood_window integer not null default 10;
alter table public.groups add column if not exists flood_action text not null default 'mute';
alter table public.groups add column if not exists flood_mute_minutes integer not null default 10;
alter table public.groups add column if not exists anti_raid_enabled boolean not null default false;
alter table public.groups add column if not exists raid_join_threshold integer not null default 15;
alter table public.groups add column if not exists raid_window integer not null default 60;
alter table public.groups add column if not exists raid_action text not null default 'lockdown';
alter table public.groups add column if not exists lockdown boolean not null default false;
alter table public.groups add column if not exists log_channel_id bigint;
alter table public.groups add column if not exists ai_moderation_enabled boolean not null default false;
alter table public.groups add column if not exists ai_confidence_threshold real not null default 0.85;
alter table public.groups add column if not exists rules_text text;
alter table public.groups add column if not exists rules_reminder_hours integer not null default 24;
alter table public.groups add column if not exists block_media boolean not null default false;
alter table public.groups add column if not exists block_documents boolean not null default false;
alter table public.groups add column if not exists block_gifs boolean not null default false;
alter table public.groups add column if not exists block_forwards boolean not null default true;
alter table public.groups add column if not exists delete_commands boolean not null default true;
alter table public.groups add column if not exists created_at timestamptz not null default now();
alter table public.groups add column if not exists updated_at timestamptz not null default now();

-- group_members
alter table public.group_members add column if not exists id bigserial;
alter table public.group_members add column if not exists chat_id bigint references public.groups(chat_id) on delete cascade;
alter table public.group_members add column if not exists user_id bigint;
alter table public.group_members add column if not exists username text;
alter table public.group_members add column if not exists first_name text;
alter table public.group_members add column if not exists message_count bigint not null default 0;
alter table public.group_members add column if not exists trusted boolean not null default false;
alter table public.group_members add column if not exists joined_at timestamptz not null default now();
alter table public.group_members add column if not exists last_active timestamptz not null default now();

-- warnings
alter table public.warnings add column if not exists id bigserial;
alter table public.warnings add column if not exists chat_id bigint references public.groups(chat_id) on delete cascade;
alter table public.warnings add column if not exists user_id bigint;
alter table public.warnings add column if not exists username text;
alter table public.warnings add column if not exists warned_by bigint not null default 0;
alter table public.warnings add column if not exists reason text;
alter table public.warnings add column if not exists warned_at timestamptz not null default now();

-- bans
alter table public.bans add column if not exists id bigserial;
alter table public.bans add column if not exists chat_id bigint references public.groups(chat_id) on delete cascade;
alter table public.bans add column if not exists user_id bigint;
alter table public.bans add column if not exists username text;
alter table public.bans add column if not exists banned_by bigint not null default 0;
alter table public.bans add column if not exists reason text;
alter table public.bans add column if not exists banned_at timestamptz not null default now();
alter table public.bans add column if not exists is_active boolean not null default true;

-- mutes
alter table public.mutes add column if not exists id bigserial;
alter table public.mutes add column if not exists chat_id bigint references public.groups(chat_id) on delete cascade;
alter table public.mutes add column if not exists user_id bigint;
alter table public.mutes add column if not exists username text;
alter table public.mutes add column if not exists muted_by bigint not null default 0;
alter table public.mutes add column if not exists reason text;
alter table public.mutes add column if not exists muted_at timestamptz not null default now();
alter table public.mutes add column if not exists mute_until timestamptz;
alter table public.mutes add column if not exists is_active boolean not null default true;

-- reports
alter table public.reports add column if not exists id bigserial;
alter table public.reports add column if not exists chat_id bigint references public.groups(chat_id) on delete cascade;
alter table public.reports add column if not exists reporter_id bigint;
alter table public.reports add column if not exists reporter_username text;
alter table public.reports add column if not exists reported_user_id bigint;
alter table public.reports add column if not exists reported_username text;
alter table public.reports add column if not exists reason text;
alter table public.reports add column if not exists status text not null default 'pending';
alter table public.reports add column if not exists reviewed_by bigint;
alter table public.reports add column if not exists reviewed_at timestamptz;
alter table public.reports add column if not exists reported_at timestamptz not null default now();

-- join_requests
alter table public.join_requests add column if not exists id bigserial;
alter table public.join_requests add column if not exists chat_id bigint;
alter table public.join_requests add column if not exists user_id bigint;
alter table public.join_requests add column if not exists username text;
alter table public.join_requests add column if not exists first_name text;
alter table public.join_requests add column if not exists status text not null default 'pending';
alter table public.join_requests add column if not exists reviewed_by bigint;
alter table public.join_requests add column if not exists reviewed_at timestamptz;
alter table public.join_requests add column if not exists requested_at timestamptz not null default now();

-- notes
alter table public.notes add column if not exists id bigserial;
alter table public.notes add column if not exists chat_id bigint references public.groups(chat_id) on delete cascade;
alter table public.notes add column if not exists name text;
alter table public.notes add column if not exists content text;
alter table public.notes add column if not exists added_by bigint;
alter table public.notes add column if not exists created_at timestamptz not null default now();

-- force_sub
alter table public.force_sub add column if not exists id bigserial;
alter table public.force_sub add column if not exists chat_id bigint references public.groups(chat_id) on delete cascade;
alter table public.force_sub add column if not exists channel_id bigint;
alter table public.force_sub add column if not exists channel_title text;
alter table public.force_sub add column if not exists channel_username text;
alter table public.force_sub add column if not exists added_by bigint not null default 0;
alter table public.force_sub add column if not exists is_active boolean not null default true;

-- banned_words
alter table public.banned_words add column if not exists id bigserial;
alter table public.banned_words add column if not exists chat_id bigint references public.groups(chat_id) on delete cascade;
alter table public.banned_words add column if not exists word text;
alter table public.banned_words add column if not exists added_by bigint;
alter table public.banned_words add column if not exists created_at timestamptz not null default now();

-- pending_deletions
alter table public.pending_deletions add column if not exists id bigserial;
alter table public.pending_deletions add column if not exists chat_id bigint;
alter table public.pending_deletions add column if not exists message_id bigint;
alter table public.pending_deletions add column if not exists delete_at timestamptz;
alter table public.pending_deletions add column if not exists created_at timestamptz not null default now();

-- channel_settings
alter table public.channel_settings add column if not exists channel_id bigint;
alter table public.channel_settings add column if not exists channel_title text;
alter table public.channel_settings add column if not exists channel_username text;
alter table public.channel_settings add column if not exists added_by bigint;
alter table public.channel_settings add column if not exists auto_approve boolean not null default true;
alter table public.channel_settings add column if not exists approval_delay integer not null default 0;
alter table public.channel_settings add column if not exists welcome_message text;
alter table public.channel_settings add column if not exists welcome_timer integer not null default 0;
alter table public.channel_settings add column if not exists discussion_group_id bigint;
alter table public.channel_settings add column if not exists created_at timestamptz not null default now();
alter table public.channel_settings add column if not exists updated_at timestamptz not null default now();

-- channel_members
alter table public.channel_members add column if not exists id bigserial;
alter table public.channel_members add column if not exists channel_id bigint;
alter table public.channel_members add column if not exists user_id bigint;
alter table public.channel_members add column if not exists username text;
alter table public.channel_members add column if not exists first_name text;
alter table public.channel_members add column if not exists invite_source text;
alter table public.channel_members add column if not exists onboarded boolean not null default false;
alter table public.channel_members add column if not exists onboarded_at timestamptz;
alter table public.channel_members add column if not exists joined_at timestamptz not null default now();

-- scheduled_posts
alter table public.scheduled_posts add column if not exists id bigserial;
alter table public.scheduled_posts add column if not exists channel_id bigint;
alter table public.scheduled_posts add column if not exists content text;
alter table public.scheduled_posts add column if not exists scheduled_at timestamptz;
alter table public.scheduled_posts add column if not exists added_by bigint;
alter table public.scheduled_posts add column if not exists parse_mode text;
alter table public.scheduled_posts add column if not exists buttons_json text;
alter table public.scheduled_posts add column if not exists photo_file_id text;
alter table public.scheduled_posts add column if not exists media_group text;
alter table public.scheduled_posts add column if not exists status text not null default 'pending';
alter table public.scheduled_posts add column if not exists error text;
alter table public.scheduled_posts add column if not exists created_at timestamptz not null default now();
alter table public.scheduled_posts add column if not exists sent_at timestamptz;

-- captcha_sessions
alter table public.captcha_sessions add column if not exists id bigserial;
alter table public.captcha_sessions add column if not exists chat_id bigint;
alter table public.captcha_sessions add column if not exists user_id bigint;
alter table public.captcha_sessions add column if not exists answer text;
alter table public.captcha_sessions add column if not exists message_id bigint;
alter table public.captcha_sessions add column if not exists attempts integer not null default 0;
alter table public.captcha_sessions add column if not exists status text not null default 'pending';
alter table public.captcha_sessions add column if not exists created_at timestamptz not null default now();
alter table public.captcha_sessions add column if not exists expires_at timestamptz;

-- moderation_logs
alter table public.moderation_logs add column if not exists id bigserial;
alter table public.moderation_logs add column if not exists chat_id bigint;
alter table public.moderation_logs add column if not exists actor_id bigint;
alter table public.moderation_logs add column if not exists target_id bigint;
alter table public.moderation_logs add column if not exists action text;
alter table public.moderation_logs add column if not exists reason text;
alter table public.moderation_logs add column if not exists metadata jsonb not null default '{}'::jsonb;
alter table public.moderation_logs add column if not exists created_at timestamptz not null default now();

-- blocked_domains
alter table public.blocked_domains add column if not exists id bigserial;
alter table public.blocked_domains add column if not exists chat_id bigint references public.groups(chat_id) on delete cascade;
alter table public.blocked_domains add column if not exists domain text;
alter table public.blocked_domains add column if not exists added_by bigint;
alter table public.blocked_domains add column if not exists created_at timestamptz not null default now();

-- trusted_domains
alter table public.trusted_domains add column if not exists id bigserial;
alter table public.trusted_domains add column if not exists chat_id bigint references public.groups(chat_id) on delete cascade;
alter table public.trusted_domains add column if not exists domain text;
alter table public.trusted_domains add column if not exists added_by bigint;
alter table public.trusted_domains add column if not exists created_at timestamptz not null default now();

-- group_admins
alter table public.group_admins add column if not exists id bigserial;
alter table public.group_admins add column if not exists chat_id bigint references public.groups(chat_id) on delete cascade;
alter table public.group_admins add column if not exists user_id bigint;
alter table public.group_admins add column if not exists role text not null default 'moderator';
alter table public.group_admins add column if not exists added_by bigint;
alter table public.group_admins add column if not exists created_at timestamptz not null default now();

-- automations
alter table public.automations add column if not exists id bigserial;
alter table public.automations add column if not exists chat_id bigint references public.groups(chat_id) on delete cascade;
alter table public.automations add column if not exists kind text not null default 'keyword';
alter table public.automations add column if not exists trigger text;
alter table public.automations add column if not exists response text;
alter table public.automations add column if not exists match_type text not null default 'contains';
alter table public.automations add column if not exists buttons_json text;
alter table public.automations add column if not exists enabled boolean not null default true;
alter table public.automations add column if not exists created_by bigint;
alter table public.automations add column if not exists created_at timestamptz not null default now();

-- group_stats_daily
alter table public.group_stats_daily add column if not exists id bigserial;
alter table public.group_stats_daily add column if not exists chat_id bigint references public.groups(chat_id) on delete cascade;
alter table public.group_stats_daily add column if not exists day date;
alter table public.group_stats_daily add column if not exists messages bigint not null default 0;
alter table public.group_stats_daily add column if not exists joins bigint not null default 0;
alter table public.group_stats_daily add column if not exists leaves bigint not null default 0;
alter table public.group_stats_daily add column if not exists spam_deleted bigint not null default 0;

-- ---------------------------------------------------------------------------
-- Upsert targets: ON CONFLICT needs a real unique index on these columns.
-- Duplicates are removed first (newest row kept) so the index can be built.
-- ---------------------------------------------------------------------------
delete from public.join_requests a using public.join_requests b
 where a.chat_id = b.chat_id and a.user_id = b.user_id and a.id < b.id;
delete from public.force_sub a using public.force_sub b
 where a.chat_id = b.chat_id and a.channel_id = b.channel_id and a.id < b.id;
delete from public.channel_members a using public.channel_members b
 where a.channel_id = b.channel_id and a.user_id = b.user_id and a.id < b.id;
delete from public.captcha_sessions a using public.captcha_sessions b
 where a.chat_id = b.chat_id and a.user_id = b.user_id and a.id < b.id;
delete from public.blocked_domains a using public.blocked_domains b
 where a.chat_id = b.chat_id and a.domain = b.domain and a.id < b.id;
delete from public.trusted_domains a using public.trusted_domains b
 where a.chat_id = b.chat_id and a.domain = b.domain and a.id < b.id;
delete from public.group_admins a using public.group_admins b
 where a.chat_id = b.chat_id and a.user_id = b.user_id and a.id < b.id;
delete from public.automations a using public.automations b
 where a.chat_id = b.chat_id and a.kind = b.kind and a.trigger = b.trigger and a.id < b.id;
delete from public.pending_deletions a using public.pending_deletions b
 where a.chat_id = b.chat_id and a.message_id = b.message_id and a.id < b.id;
delete from public.group_stats_daily a using public.group_stats_daily b
 where a.chat_id = b.chat_id and a.day = b.day and a.id < b.id;
delete from public.group_members a using public.group_members b
 where a.chat_id = b.chat_id and a.user_id = b.user_id and a.id < b.id;
delete from public.banned_words a using public.banned_words b
 where a.chat_id = b.chat_id and a.word = b.word and a.id < b.id;
delete from public.notes a using public.notes b
 where a.chat_id = b.chat_id and a.name = b.name and a.id < b.id;

create unique index if not exists join_requests_chat_user_uidx
    on public.join_requests (chat_id, user_id);
create unique index if not exists force_sub_chat_channel_uidx
    on public.force_sub (chat_id, channel_id);
create unique index if not exists channel_members_channel_user_uidx
    on public.channel_members (channel_id, user_id);
create unique index if not exists captcha_sessions_chat_user_uidx
    on public.captcha_sessions (chat_id, user_id);
create unique index if not exists blocked_domains_chat_domain_uidx
    on public.blocked_domains (chat_id, domain);
create unique index if not exists trusted_domains_chat_domain_uidx
    on public.trusted_domains (chat_id, domain);
create unique index if not exists group_admins_chat_user_uidx
    on public.group_admins (chat_id, user_id);
create unique index if not exists automations_chat_kind_trigger_uidx
    on public.automations (chat_id, kind, trigger);
create unique index if not exists pending_deletions_chat_message_uidx
    on public.pending_deletions (chat_id, message_id);
create unique index if not exists group_stats_daily_chat_day_uidx
    on public.group_stats_daily (chat_id, day);
create unique index if not exists group_members_chat_user_uidx
    on public.group_members (chat_id, user_id);
create unique index if not exists banned_words_chat_word_uidx
    on public.banned_words (chat_id, word);
create unique index if not exists notes_chat_name_uidx
    on public.notes (chat_id, name);

-- Make PostgREST drop its cached table/column list (PGRST204/PGRST205).
notify pgrst, 'reload schema';
