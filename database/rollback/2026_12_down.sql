-- ============================================================================
-- Rollback for migration 2026-12-02
-- ============================================================================
-- Removes ONLY the columns and tables introduced by the upgrade.
-- Existing GroupPilot data (groups, warnings, bans, notes, channels) is kept.
-- Run manually and deliberately; take a backup first.
-- ============================================================================

begin;

-- New tables (drop in dependency-safe order)
drop table if exists public.group_stats_daily;
drop table if exists public.automations;
drop table if exists public.group_admins;
drop table if exists public.trusted_domains;
drop table if exists public.blocked_domains;
drop table if exists public.moderation_logs;
drop table if exists public.captcha_sessions;

-- New group columns
alter table public.groups drop column if exists captcha_enabled;
alter table public.groups drop column if exists captcha_mode;
alter table public.groups drop column if exists captcha_timeout;
alter table public.groups drop column if exists captcha_kick;
alter table public.groups drop column if exists anti_flood_enabled;
alter table public.groups drop column if exists flood_limit;
alter table public.groups drop column if exists flood_window;
alter table public.groups drop column if exists flood_action;
alter table public.groups drop column if exists flood_mute_minutes;
alter table public.groups drop column if exists anti_raid_enabled;
alter table public.groups drop column if exists raid_join_threshold;
alter table public.groups drop column if exists raid_window;
alter table public.groups drop column if exists raid_action;
alter table public.groups drop column if exists lockdown;
alter table public.groups drop column if exists log_channel_id;
alter table public.groups drop column if exists ai_moderation_enabled;
alter table public.groups drop column if exists ai_confidence_threshold;
alter table public.groups drop column if exists rules_text;
alter table public.groups drop column if exists rules_reminder_hours;
alter table public.groups drop column if exists block_media;
alter table public.groups drop column if exists block_documents;
alter table public.groups drop column if exists block_gifs;
alter table public.groups drop column if exists block_forwards;
alter table public.groups drop column if exists delete_commands;

commit;
