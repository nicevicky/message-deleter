-- ============================================================================
-- Column reconciliation — makes an EXISTING database match database/schema.sql
-- ============================================================================
-- `create table if not exists` never adds columns to a table that already
-- exists. A project created by an older GroupPilot therefore keeps working
-- with an old table shape, and every new column makes Supabase/PostgREST
-- answer PGRST204 "Could not find the 'x' column of 'y' in the schema cache".
--
-- This file adds every schema column with ADD COLUMN IF NOT EXISTS, then
-- creates the unique indexes the bot's ON CONFLICT upserts depend on (without
-- them PostgreSQL answers 42P10 "there is no unique or exclusion constraint
-- matching the ON CONFLICT specification").
--
-- Additive and idempotent: nothing is dropped, no row is deleted (the only
-- DELETE statements remove exact duplicate keys that would block an index).
-- ============================================================================

begin;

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

commit;
