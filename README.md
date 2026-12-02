# GroupPilot — Telegram Group Security & Channel Management

A FastAPI + python-telegram-bot service with a Supabase/PostgreSQL backend and a
Telegram-verified web dashboard. It protects multiple groups independently:
CAPTCHA, anti-flood, anti-raid/lockdown, filters, warnings, mutes, bans,
moderation logs, analytics, channel join requests and scheduled posts.

---

## ⚠️ Security notice — rotate your Supabase key now

Earlier versions of this repository embedded a Supabase JWT with
`"role":"service_role"` inside every HTML page. That key granted full database
control to anyone who opened the page. Those files have been replaced and the
duplicated `public/` copies removed, but **the exposed key must be considered
compromised**:

1. Supabase Dashboard → Project Settings → API → **Roll the service_role key**.
2. Update `SUPABASE_KEY` in your hosting environment.
3. Run `database/schema.sql` (or the migration) to enable Row Level Security.

The dashboard no longer receives any database key. It authenticates with
Telegram WebApp `initData`, verified server-side with the bot token, and receives
a short-lived HMAC session token.

---

## Architecture

```
main.py              FastAPI app, Telegram handlers, moderation, cron jobs
dashboard_api.py     Authenticated JSON API for the web dashboard
security.py          Webhook/initData/session verification, safe parsing, escaping
moderation.py        Flood/raid trackers, spam scoring, optional AI classifier
api/main.py          Compatibility shim → re-exports main.app (no duplicated logic)
database/schema.sql  Complete idempotent schema, indexes, RLS, RPC helpers
database/migrations/ Additive upgrade for an existing database
database/rollback/   Reverses only the 2026 upgrade columns/tables
assets/              Shared dashboard design system and client
*.html               Dashboard pages (no database credentials)
tests/test_core.py   Unit tests for security and moderation primitives
```

Data flow: Telegram → webhook (secret-token verified, update de-duplicated) →
handlers → Supabase (service role, server only). The browser → `/api/*` →
HMAC session → ownership-scoped queries → Supabase.

Every group and channel row is keyed by its Telegram id; settings are never
shared between chats.

---

## Setup

1. Create a bot with [@BotFather](https://t.me/BotFather) and copy its token.
2. Create a Supabase project.
3. Run `database/schema.sql` in the Supabase SQL editor. For an existing
   database run `database/migrations/2026_12_security_upgrade.sql` instead —
   it only adds columns/tables and never destroys data.
4. Configure environment variables (see `.env.example`):
   - `TELEGRAM_BOT_TOKEN`
   - `SUPABASE_URL`, `SUPABASE_KEY` (service role, server only)
   - `WEBHOOK_URL` = `https://your-app.vercel.app/webhook/webhook`
   - `CRON_SECRET` (required for the cleanup endpoints)
   - optional: `WEBHOOK_SECRET`, `DASHBOARD_SESSION_SECRET`, `GEMINI_API_KEY`
5. Deploy. The app registers its webhook with a `secret_token`
   (`WEBHOOK_SECRET` or a SHA-256 derivation of the bot token) and rejects
   updates without the matching `X-Telegram-Bot-Api-Secret-Token` header.
6. Add the bot to a group **as administrator** with delete/restrict permissions.
7. Open the dashboard from the bot's Mini App / menu button inside Telegram.

### Environment variables

| Variable | Required | Purpose |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | yes | Bot API auth and WebApp `initData` verification |
| `SUPABASE_URL` | yes | Database endpoint |
| `SUPABASE_KEY` | yes | Service-role key (never expose) |
| `WEBHOOK_URL` | yes | Telegram webhook URL |
| `CRON_SECRET` | yes | Authorises `/run-cleanup` and legacy join APIs |
| `WEBHOOK_SECRET` | no | Explicit webhook secret; derived automatically |
| `DASHBOARD_SESSION_SECRET` | no | Session signing key; defaults to bot token |
| `GEMINI_API_KEY` | no | Optional AI review and mute-reason generation |

### Cron

`vercel.json` schedules `/run-cleanup` every minute and `/run-group-cleanup`
daily. Vercel sends `Authorization: Bearer $CRON_SECRET` when `CRON_SECRET` is
set. Both endpoints return `403` without it.

`/run-cleanup` handles expired mutes, expired CAPTCHA sessions, automatic
lockdown expiry, deferred message deletions and scheduled channel posts.

---

## Bot commands

**Moderation:** `/warn` `/mute` `/unmute` `/ban` `/unban` `/report` `/admin`
`/tagall` `/stats`

**Content:** `/setwelcome` `/clearwelcome` `/note` `/get` `/notes` `/delnote`
`/forcesub` `/removeforcesub` `/filterdeleted` `/setrules` `/rules`

**Security:** `/captcha on|off|mode button|math|text` `/antiflood [on|off|limit window action]`
`/antiraid [on|off|threshold window]` `/lockdown on|off` `/blockdomain` `/trusteddomain`
`/ai on|off` `/logchannel @channel|id|off`

**Channels:** add the bot as channel admin — it auto-registers. Approve/reject
join requests, set welcome DMs, create text/photo posts with buttons, and
schedule posts from the channel menu.

---

## Protection model

- **Anti-spam:** banned words/phrases, link and domain policy (blocked + trusted
  lists), promotion/emoji/forward heuristics, scam/Phishing scoring, optional AI
  review. AI deletes only at ≥95% confidence; lower-confidence hits are logged
  for administrator review and never auto-punished.
- **Forwards:** every forwarded message is deleted, from members and admins
  alike (`block_forwards`, on by default). The linked channel's automatic
  forwards are kept. A bot cannot stop members forwarding content *out* of a
  group — enable Telegram's native **Restrict saving content** (Group Info →
  Group Type) for that; the Bot API exposes no method for it.
- **Channel senders:** a message whose `sender_chat` is a channel is accepted
  only when that channel is listed in the group's live administrator list.
  Anything else is deleted and logged as `channel_message_blocked`.
- **Command hygiene:** `/commands` sent in a group are deleted after dispatch
  (`delete_commands`, on by default), so the chat stays clean; the bot needs
  Delete Messages rights for this and fails quietly without them.
- **Anti-flood:** per-(chat,user) sliding window with configurable count,
  window, action (mute/kick/ban) and mute duration.
- **Anti-raid:** per-chat join-rate window; crossing the threshold enables
  lockdown, bans the triggering joiner for one hour and alerts admins.
  Lockdown lifts automatically after one hour or via `/lockdown off`.
- **CAPTCHA:** button, math or typed-code mode; mutes the joiner, expires after
  the configured timeout, three wrong answers remove the member.
- **Logging:** every moderation event is stored in `moderation_logs` and mirrored
  to the group's configured log channel.
- **Authorization:** every inline button that changes configuration verifies a
  Telegram administrator (or delegated `group_admins` role) before acting;
  forged/malformed callback data is rejected without raising.

---

## Dashboard

Dark/light responsive console with real data only: overview metrics, group list,
per-group settings, filter management, moderation actions, reports, join
requests, security posture audit and profile. It shows an explicit error when
opened outside Telegram, because identity cannot be verified there.

---

## Tests

```bash
python3 -m unittest discover -s tests -v
python3 -m py_compile main.py dashboard_api.py security.py moderation.py
```

The tests cover `initData` HMAC validation (valid/tampered/stale), session
signing and expiry, webhook secret comparison, domain parsing, duration parsing,
safe callback parsing, HTML escaping, flood/raid windows and spam scoring.

`tests/test_handlers.py` drives the real handlers with genuine
python-telegram-bot objects and a fake Bot that records API calls, with all
database helpers mocked: CAPTCHA issue/pass/fail, anti-flood mute/ban, anti-raid
lockdown and notify-only, moderation-log persistence and log-channel mirroring
(including HTML escaping), forward blocking, channel-sender authorization and
group command cleanup.

Live Telegram operations (a real bot token, a real Supabase project, channel
publishing) still require manual end-to-end verification.

---

## Limitations

- In-memory flood/raid windows are per process. Serverless instances do not share
  them; durable moderation records are still written to the database.
- Telegram administrator rights are checked live for every sensitive action; the
  bot itself must be an admin with the relevant permissions. Without them it
  cannot delete, mute or ban, and those calls fail quietly.
- Forwarding *out* of the group is a Telegram chat setting, not a Bot API
  capability; only a group owner can enable Restrict saving content.
- Channel subscriber analytics are limited to members the bot actually observes
  through join requests; Telegram does not expose a full subscriber list.
- `group_admins` roles can be seeded directly in the database; there is no role
  management UI yet.
