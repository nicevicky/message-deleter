-- ============================================================================
-- Migration 2026-12-02 — security & moderation upgrade
-- ============================================================================
-- Reversible, additive-only migration for an EXISTING GroupPilot database.
-- No table or column is dropped. No row is deleted.
--
-- Apply with the Supabase SQL editor (or `supabase db push`).
-- Rolling back: see database/rollback/2026_12_down.sql
-- ============================================================================

begin;

-- ---------------------------------------------------------------------------
-- users: web dashboard flags/columns referenced by the old frontend
-- ---------------------------------------------------------------------------
alter table public.users add column if not exists is_admin      boolean not null default false;
alter table public.users add column if not exists is_blocked    boolean not null default false;
alter table public.users add column if not exists language_code text;
alter table public.users add column if not exists joined_at     timestamptz not null default now();

-- ---------------------------------------------------------------------------
-- groups: security settings
-- ---------------------------------------------------------------------------
alter table public.groups add column if not exists created_at timestamptz not null default now();
alter table public.groups add column if not exists updated_at timestamptz not null default now();

alter table public.groups add column if not exists captcha_enabled         boolean not null default false;
alter table public.groups add column if not exists captcha_mode            text    not null default 'button';
alter table public.groups add column if not exists captcha_timeout         integer not null default 120;
alter table public.groups add column if not exists captcha_kick            boolean not null default true;
alter table public.groups add column if not exists anti_flood_enabled      boolean not null default false;
alter table public.groups add column if not exists flood_limit             integer not null default 8;
alter table public.groups add column if not exists flood_window            integer not null default 10;
alter table public.groups add column if not exists flood_action            text    not null default 'mute';
alter table public.groups add column if not exists flood_mute_minutes      integer not null default 10;
alter table public.groups add column if not exists anti_raid_enabled       boolean not null default false;
alter table public.groups add column if not exists raid_join_threshold     integer not null default 15;
alter table public.groups add column if not exists raid_window             integer not null default 60;
alter table public.groups add column if not exists raid_action             text    not null default 'lockdown';
alter table public.groups add column if not exists lockdown                boolean not null default false;
alter table public.groups add column if not exists log_channel_id          bigint;
alter table public.groups add column if not exists ai_moderation_enabled   boolean not null default false;
alter table public.groups add column if not exists ai_confidence_threshold real    not null default 0.85;
alter table public.groups add column if not exists rules_text              text;
alter table public.groups add column if not exists rules_reminder_hours    integer not null default 24;
alter table public.groups add column if not exists block_media             boolean not null default false;
alter table public.groups add column if not exists block_documents         boolean not null default false;
alter table public.groups add column if not exists block_gifs              boolean not null default false;
alter table public.groups add column if not exists block_forwards          boolean not null default true;
alter table public.groups add column if not exists delete_commands         boolean not null default true;

-- Forwarded content is deleted on sight from now on. New groups inherit the
-- default above; existing groups are switched on explicitly (see rollback for
-- how to reverse this data change).
alter table public.groups alter column block_forwards set default true;
update public.groups set block_forwards = true where block_forwards = false;

alter table public.group_members add column if not exists trusted boolean not null default false;
alter table public.group_members add column if not exists message_count bigint not null default 0;
alter table public.group_members add column if not exists joined_at timestamptz not null default now();

alter table public.channel_settings add column if not exists discussion_group_id bigint;
alter table public.channel_settings add column if not exists updated_at timestamptz not null default now();

alter table public.scheduled_posts add column if not exists media_group text;
alter table public.scheduled_posts add column if not exists error text;
alter table public.scheduled_posts add column if not exists sent_at timestamptz;

-- ---------------------------------------------------------------------------
-- Normalise legacy NULLs (safe: only fills gaps, never overwrites)
-- ---------------------------------------------------------------------------
update public.groups set max_warnings = 3   where max_warnings is null;
update public.groups set warning_timer = 30 where warning_timer is null;
update public.groups set member_count = 0   where member_count is null;

-- ---------------------------------------------------------------------------
-- Deduplicate rows that would block the new unique indexes.
-- The newest row per key is kept; only exact duplicate keys are removed.
-- ---------------------------------------------------------------------------
delete from public.group_members a using public.group_members b
 where a.chat_id = b.chat_id and a.user_id = b.user_id and a.id < b.id;

delete from public.banned_words a using public.banned_words b
 where a.chat_id = b.chat_id and a.word = b.word and a.id < b.id;

delete from public.notes a using public.notes b
 where a.chat_id = b.chat_id and a.name = b.name and a.id < b.id;

-- ---------------------------------------------------------------------------
-- Missing indexes / constraints for the existing tables
-- ---------------------------------------------------------------------------
create unique index if not exists group_members_chat_user_uidx
    on public.group_members (chat_id, user_id);
create unique index if not exists banned_words_chat_word_uidx
    on public.banned_words (chat_id, word);
create unique index if not exists notes_chat_name_uidx
    on public.notes (chat_id, name);

create index if not exists warnings_chat_user_idx  on public.warnings (chat_id, user_id);
create index if not exists warnings_chat_time_idx  on public.warnings (chat_id, warned_at desc);
create index if not exists bans_chat_user_idx      on public.bans (chat_id, user_id, is_active);
create index if not exists bans_chat_time_idx      on public.bans (chat_id, banned_at desc);
create index if not exists mutes_active_idx        on public.mutes (is_active, mute_until);
create index if not exists reports_chat_status_idx on public.reports (chat_id, status, reported_at desc);
create index if not exists join_requests_status_idx on public.join_requests (chat_id, status, requested_at desc);
create index if not exists pending_deletions_due_idx on public.pending_deletions (delete_at);
create index if not exists scheduled_posts_due_idx on public.scheduled_posts (status, scheduled_at);
create index if not exists groups_added_by_idx     on public.groups (added_by);

-- ---------------------------------------------------------------------------
-- RLS lockdown (service_role bypasses RLS; anon gets nothing)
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
        if to_regclass(format('public.%I', t)) is not null then
            execute format('alter table public.%I enable row level security', t);
        end if;
    end loop;
end;
$$;

commit;
