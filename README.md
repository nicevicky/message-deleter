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
ai.py                2026 Gemini client, prompt, continuation and message splitting
api/main.py          Compatibility shim → re-exports main.app (no duplicated logic)
database/schema.sql  Complete idempotent schema, indexes, RLS, RPC helpers
database/migrations/ Additive upgrades for an existing database
database/rollback/   Reverses only the 2026 upgrade columns/tables
assets/              Shared dashboard design system and client
*.html               Dashboard pages (no database credentials)
tests/test_core.py   Unit tests for security and moderation primitives
tests/test_handlers.py  Mocked end-to-end handler tests (no live bot)
tests/test_ai.py     AI chunking, JSON parsing and model selection tests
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
3. Create the tables. Either paste `database/schema.sql` into the Supabase SQL
   editor, or let the app do it for you — see **Database setup** below. For an
   existing database both additive migrations
   (`2026_12_security_upgrade.sql` and `2026_12_03_reconcile_columns.sql`) only
   add columns, tables and indexes and never destroy data. Re-running
   `schema.sql` on an existing project is safe and repairs its table shapes.
4. Configure environment variables (see `.env.example`):
   - `TELEGRAM_BOT_TOKEN`
   - `SUPABASE_URL`, `SUPABASE_KEY` (service role, server only)
   - `WEBHOOK_URL` = `https://your-app.vercel.app/webhook/webhook`
   - `CRON_SECRET` (required for the cleanup endpoints)
   - optional: `WEBHOOK_SECRET`, `DASHBOARD_SESSION_SECRET`, `GEMINI_API_KEY`,
     `GEMINI_MODEL` (default `gemini-3.8-flash`)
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
| `CRON_SECRET` | yes | Authorises `/run-cleanup`, `/run-migration` and legacy join APIs |
| `WEBHOOK_SECRET` | no | Explicit webhook secret; derived automatically |
| `DASHBOARD_SESSION_SECRET` | no | Session signing key; defaults to bot token |
| `GEMINI_API_KEY` | no | AI copilot, mute reasons and per-group review |
| `GEMINI_MODEL` | no | Gemini model id; defaults to `gemini-3.8-flash` |

### Database setup — one URL, applied through the SQL editor

The app uses a single database endpoint: `SUPABASE_URL` (with `SUPABASE_KEY`).
There is no second PostgreSQL connection string and no local database driver.
Supabase's REST API can read and write rows but cannot run DDL, so schema
changes are applied once, by hand:

1. Open the Supabase dashboard → **SQL editor**.
2. Paste `database/schema.sql` and run it. It only adds missing tables,
   columns, indexes and functions, so it is safe on a live project.
3. Ask the app what it thinks is missing at any time:

  ```bash
  curl -s "https://your-app.vercel.app/db-status" -H "X-Cron-Secret: $CRON_SECRET"
  curl -s "https://your-app.vercel.app/run-migration" -H "X-Cron-Secret: $CRON_SECRET"
  ```

Both endpoints are read-only reports: `missing_tables`, `missing_columns`
(table → columns) and per-table errors, plus the file to run. A `status: ok`
means the database matches `database/schema.sql`.

Every statement is idempotent (`create table if not exists`, `add column if
not exists`), so **existing tables and rows are never touched** — only missing
objects are created. Migrations in `database/migrations/` run once each and are
recorded in `public.schema_migrations`. The runner finishes with
`notify pgrst, 'reload schema'`, which clears the
`PGRST205 ... could not find the table in the schema cache` and
`PGRST204 ... could not find the column ... in the schema cache` errors.

`create table if not exists` does not add columns to a table that already
exists, which is why an upgraded project kept answering `PGRST204` for columns
such as `groups.captcha_mode` while the table itself was present.
`database/schema.sql` therefore re-declares **every** column with
`alter table ... add column if not exists`, and it creates the unique indexes
the bot's `ON CONFLICT` upserts need (`join_requests`, `force_sub`,
`channel_members`, `captcha_sessions`, `blocked_domains`, `trusted_domains`,
`group_admins`, `automations`, `pending_deletions`, `group_stats_daily`,
`group_members`, `banned_words`, `notes`) — without them PostgreSQL answers
`42P10 there is no unique or exclusion constraint matching the ON CONFLICT
specification`.

When a dashboard or bot query reports a missing table (`PGRST205` / `42P01`)
**or a missing column** (`PGRST204` / `42703`), the app returns an actionable
message naming the table/column and the fix instead of the raw PostgREST
payload. Optional reads such as `group_stats_daily` degrade to empty analytics
instead of failing a page.

To see exactly what your database is missing without changing anything:

```bash
curl -s "https://your-app.vercel.app/db-status" -H "X-Cron-Secret: $CRON_SECRET"
```

It probes every expected table through the REST API and returns
`missing_tables`, `missing_columns` and per-table errors. A `status: ok` means
the database matches `database/schema.sql` exactly.

On Vercel, `vercel.json` bundles `database/**` with the Python function
(`includeFiles`), so `schema.sql` and the migrations ship with the app for
reference and for the `/db-status` report.

### Telegram webhook setup

The app registers the webhook itself on startup from `WEBHOOK_URL`:

```
WEBHOOK_URL = https://your-app.vercel.app/webhook/webhook
WEBHOOK_SECRET = <optional; derived from the bot token when omitted>
```

To register or inspect it manually (useful after rotating the token or moving
domains), use the Bot API directly — no extra page is needed:

```bash
# register (secret token must match WEBHOOK_SECRET, 1-256 chars A-Za-z0-9_-)
curl -s "https://api.telegram.org/bot$TELEGRAM_BOT_TOKEN/setWebhook" \
  -d "url=https://your-app.vercel.app/webhook/webhook" \
  -d "secret_token=$WEBHOOK_SECRET" \
  -d 'allowed_updates=["message","edited_message","callback_query","my_chat_member","chat_member","chat_join_request","message_reaction"]'

# verify
curl -s "https://api.telegram.org/bot$TELEGRAM_BOT_TOKEN/getWebhookInfo"

# remove (e.g. to switch back to polling while developing)
curl -s "https://api.telegram.org/bot$TELEGRAM_BOT_TOKEN/deleteWebhook"
```

A healthy `getWebhookInfo` shows your URL, `pending_update_count: 0` and
`last_error_message` absent. Incoming requests must carry
`X-Telegram-Bot-Api-Secret-Token`; the app answers `403` otherwise.

### Cron — cron-job.org only

This project does **not** use Vercel Cron. Vercel Hobby rejects any schedule
that runs more than once a day (`* * * * *` fails with "Hobby accounts are
limited to daily cron jobs"), so the schedules live in `cron-job.org` instead.
Both endpoints stay protected by `CRON_SECRET` and return `403` without it.

Create two jobs at [cron-job.org](https://cron-job.org) pointing at your
deployment. In each job add a custom request header:

```
X-Cron-Secret: <your CRON_SECRET>
```

| Job | URL | Schedule |
|---|---|---|
| Cleanup | `https://your-app.vercel.app/run-cleanup` | every 1–5 minutes |
| Group sweep | `https://your-app.vercel.app/run-group-cleanup` | daily, e.g. 03:00 |

Both URLs are plain GET endpoints on the same domain as the dashboard — no
query string, no API key in the URL. Replace `your-app.vercel.app` with your
own deployment host; the **Security audit** page (`/admin`) shows the exact
absolute URLs for the current deployment with a Copy button, so you never have
to type the host by hand.

#### Adding a job in cron-job.org, step by step

1. Sign in, **Create cronjob**.
2. **Title**: `GroupPilot cleanup`.
3. **URL**: `https://your-app.vercel.app/run-cleanup`.
4. **Execution schedule**: every 1–5 minutes (the smallest interval the free
   plan allows). Do not use every second.
5. **Request method**: `GET`.
6. Open **Advanced** → **Headers** → add `X-Cron-Secret` with the value of your
   `CRON_SECRET` environment variable.
7. Save, then use **Test run**. A working job answers HTTP `200` with
   `{"status":"ok","deleted_count":0,...}`. A `403` means the header is
   missing or wrong.
8. Repeat for `GroupPilot group sweep` → `/run-group-cleanup`, schedule daily
   at 03:00.

The bot's Telegram webhook is unrelated to these jobs: the app registers
`https://your-app.vercel.app/webhook/webhook` itself on startup from
`WEBHOOK_URL`. Point cron-job.org at `/run-cleanup` and `/run-group-cleanup`
only — never at the Telegram webhook, which expects Telegram's secret token
header and signed update bodies.

#### Warnings on the Security audit page

`/admin` now calls `GET /api/automation` and lists what is backing up:

- `CRON_SECRET` missing → blocking error, because both endpoints answer `403`.
- Messages in `pending_deletions` whose `delete_at` has passed → auto-delete is
  not running.
- Pending `scheduled_posts` whose `scheduled_at` has passed → scheduled channel
  posts are stuck.
- CAPTCHA sessions past `expires_at`, active mutes past `mute_until`, and
  groups locked down for more than an hour → their timers only advance inside
  `/run-cleanup`.
- Any automation table that cannot be read → run `database/schema.sql`.

A healthy panel says `No backlog — the cleanup job is keeping up`.

Use the HTTP **GET** method and expect a JSON body with `"status":"ok"`. An
`Authorization: Bearer <CRON_SECRET>` header works too, if you prefer it over
`X-Cron-Secret`.

`/run-cleanup` handles expired mutes, expired CAPTCHA sessions, automatic
lockdown expiry, deferred message deletions and due scheduled channel posts,
so one job covers all time-based work. `/run-group-cleanup` removes groups the
bot was kicked from.

> Keep the schedule at 1–5 minutes, not every second: each run wakes the
> serverless function, and scheduled channel posts are only due to the minute.

---

## Bot commands

**Moderation:** `/warn` `/mute` `/unmute` `/ban` `/unban` `/report` `/admin`
`/tagall` `/stats`

**Content:** `/setwelcome` `/clearwelcome` `/note` `/get` `/notes` `/delnote`
`/forcesub` `/removeforcesub` `/filterdeleted` `/setrules` `/rules`

**Security:** `/captcha on|off|mode button|math|text` `/antiflood [on|off|limit window action]`
`/antiraid [on|off|threshold window]` `/lockdown on|off` `/blockdomain` `/trusteddomain`
`/ai on|off` `/logchannel @channel|id|off`

**AI copilot:** `/ask <question>` — asks the 2026 Gemini model for rules,
announcements, warning text or a second opinion. Answers are continued across
`MAX_TOKENS` and split safely across Telegram's 4096-character limit, so long
replies arrive complete instead of being cut off at the first message.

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
  when it is the group's **linked channel** (automatic forwards included) or a
  channel that the live administrator list reports as an admin. Telegram does
  not include a linked channel in `getChatAdministrators`, so the previous
  admin-list-only check wrongly deleted every post from a linked channel.
  Anything else is deleted and logged as `channel_message_blocked`.
- **Anonymous admins:** the reserved GroupAnonymousBot identity is recognised
  for commands and inline buttons, so anonymous group admins keep full access.
- **Command cleanup:** group commands are deleted *after* the command runs, so
  replies still have a message to attach to; text moderation ignores commands.
- **Command hygiene:** `/commands` sent in a group are deleted after dispatch
  (`delete_commands`, on by default), so the chat stays clean; the bot needs
  Delete Messages rights for this and fails quietly without them.
- **Anti-flood:** per-(chat,user) sliding window with configurable count,
  window, action (mute/kick/ban) and mute duration.
- **Anti-raid:** per-chat join-rate window; crossing the threshold enables
  lockdown, bans the triggering joiner for one hour and alerts admins.
  Lockdown lifts automatically after one hour or via `/lockdown off`.
- **CAPTCHA:** button, math or typed-code mode. Button/math joiners are muted;
  typed-code joiners keep text permission (otherwise they could never type the
  code) while media stays blocked and every attempt is consumed. Sessions are
  written before the challenge is shown; if the database cannot store one, the
  member is unmuted and admins are alerted instead of leaving a dead button.
  Expiry parsing is defensive, and three wrong answers remove the member.
- **Logging:** every moderation event is stored in `moderation_logs` and mirrored
  to the group's configured log channel.
- **Authorization:** every inline button that changes configuration verifies a
  Telegram administrator (or delegated `group_admins` role) before acting;
  forged/malformed callback data is rejected without raising.

---

## Dashboard

Dark/light responsive console with real data only: overview metrics, group list,
per-group settings, 30-day insights, filter management, moderation actions,
reports, join requests, security posture audit and profile. It shows an explicit
error when opened outside Telegram, because identity cannot be verified there.

**Channels** (`channels.html`) is a full channel console behind the same
Telegram-verified session:

- approval mode — auto-approve on/off and a per-channel approval delay;
- welcome DM — template, `{USER_NAME}`/`{CHAT_TITLE}` variables and auto-delete timer;
- join analytics — tracked members, today/7-day joins, 30-day bar chart and the
  most recent joiners the bot actually observed;
- scheduled posts — queue a text/photo post with HTML/Markdown/plain parse mode
  and cancel pending posts before the cleanup job sends them.

**Moderation** can now warn, mute, ban, kick, unban and unmute a user id
directly from the dashboard. Every action re-checks group ownership, calls
Telegram first and only then writes the local record and audit log.

---

## Tests

```bash
python3 -m unittest discover -s tests -v
python3 -m py_compile main.py dashboard_api.py security.py moderation.py ai.py
```

The tests cover `initData` HMAC validation (valid/tampered/stale), session
signing and expiry, webhook secret comparison, domain parsing, duration parsing,
safe callback parsing, HTML escaping, flood/raid windows and spam scoring.

`tests/test_ai.py` covers Telegram-safe chunking (paragraph/word boundaries,
HTML tags, fenced code) and JSON reply parsing. `tests/test_handlers.py`
drives the real handlers with genuine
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
