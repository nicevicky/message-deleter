import os
import logging
import re
import json
import time
import hashlib
import hmac
import asyncio
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup,
    MessageEntity, ChatPermissions
)
from telegram.constants import ChatType, ChatMemberStatus
from telegram.error import BadRequest, RetryAfter, Forbidden
from telegram.ext import (
    Application, CommandHandler, MessageHandler,
    CallbackQueryHandler, ContextTypes, filters,
    ChatMemberHandler, ChatJoinRequestHandler,
)
from supabase import create_client, Client
from dotenv import load_dotenv

import security
import moderation
import ai
import db_setup
from dashboard_api import router as dashboard_router

load_dotenv()

logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

SUPABASE_URL       = os.getenv("SUPABASE_URL")
SUPABASE_KEY       = os.getenv("SUPABASE_KEY")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
WEBHOOK_URL        = os.getenv("WEBHOOK_URL")
GEMINI_API_KEY     = os.getenv("GEMINI_API_KEY")
CRON_SECRET        = os.getenv("CRON_SECRET")

# Webhook authenticity. Telegram's secret_token is derived from the bot token
# when WEBHOOK_SECRET is not supplied, so protection works with zero extra
# configuration. Override with WEBHOOK_SECRET for independent rotation.
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET") or (
    hashlib.sha256((TELEGRAM_BOT_TOKEN or "").encode()).hexdigest()[:48]
)

if not SUPABASE_URL or not SUPABASE_KEY:
    raise RuntimeError("SUPABASE_URL and SUPABASE_KEY must be configured")

supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    await startup_event()
    yield


app = FastAPI(title="GroupPilot", version="2.0.0", lifespan=_lifespan)
app.include_router(dashboard_router)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    # Telegram Web embeds Mini Apps in an iframe; allow Telegram origins only.
    response.headers.setdefault(
        "Content-Security-Policy",
        "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org")
    return response


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_UI_PAGES = {
    "index", "home", "groups", "group-settings", "channels", "moderation",
    "reports", "join-requests", "profile", "admin",
}

ptb_application = None

# ── In-memory caches ──────────────────────────────────────────────────────────
_force_sub_cache:  dict = {}
_membership_cache: dict = {}
_settings_cache:   dict = {}
_FORCE_SUB_TTL   = 120
_MEMBERSHIP_TTL  = 90
_SETTINGS_TTL    = 20
_seen_updates: "OrderedDict[int, float]" = OrderedDict()
_SEEN_LIMIT = 5000
_linked_chat_cache: dict = {}
_LINKED_CHAT_TTL = 300

# Telegram posts on behalf of anonymous group admins as this bot account.
ANONYMOUS_ADMIN_ID = 1087968824


# ─────────────────────────────────────────────────────────────────────────────
# SAFE CHAT-ID PARSER — always rsplit("_",1)[-1]. Returns 0 instead of
# raising on forged/malformed callback data.
# ─────────────────────────────────────────────────────────────────────────────
def _cid(data: str) -> int:
    return security.safe_int((data or "").rsplit("_", 1)[-1], 0) or 0


def _seen_update(update_id) -> bool:
    """Return True when this update was already processed (best effort)."""
    if update_id is None:
        return False
    now = time.monotonic()
    while _seen_updates and now - next(iter(_seen_updates.values())) > 600:
        _seen_updates.popitem(last=False)
    uid = int(update_id)
    if uid in _seen_updates:
        return True
    _seen_updates[uid] = now
    if len(_seen_updates) > _SEEN_LIMIT:
        _seen_updates.popitem(last=False)
    return False


async def ensure_application():
    """Make sure the PTB application exists (serverless cold starts)."""
    global ptb_application
    if ptb_application is None:
        await startup_event()
    return ptb_application


def _service_request_ok(request: Request) -> bool:
    """Authorise cron/service endpoints with CRON_SECRET (Bearer or header)."""
    if not CRON_SECRET:
        return False
    supplied = request.headers.get("x-cron-secret") or ""
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        supplied = auth.split(" ", 1)[1].strip()
    return security.verify_webhook_secret(supplied, CRON_SECRET)


# ─────────────────────────────────────────────────────────────────────────────
# UTILITY HELPERS
# ─────────────────────────────────────────────────────────────────────────────
def is_forwarded_message(message) -> bool:
    """True for every forwarded message, including legacy Bot API fields.

    Bot API 7+ always sends ``forward_origin``; the older fields are kept so
    updates queued by an older library version are still caught.
    """
    if getattr(message, "forward_origin", None) is not None:
        return True
    if getattr(message, "forward_from", None) is not None:
        return True
    if getattr(message, "forward_from_chat", None) is not None:
        return True
    if getattr(message, "forward_sender_name", None):
        return True
    return False


def is_channel_sender(message) -> bool:
    """True when the message was sent on behalf of a channel."""
    sender_chat = getattr(message, "sender_chat", None)
    return bool(sender_chat and getattr(sender_chat, "type", None) == ChatType.CHANNEL)


def sender_channel_id(message) -> int:
    return int(message.sender_chat.id) if is_channel_sender(message) else 0


def is_forwarded_or_channel_message(message) -> bool:
    return is_forwarded_message(message) or is_channel_sender(message)


async def get_linked_channel_id(chat, context) -> int:
    """Return the channel linked to a group, cached for a few minutes.

    ``linked_chat_id`` is only present on ``getChat`` results, not reliably on
    the ``chat`` embedded in an update, so it is fetched once and cached.
    """
    direct = int(getattr(chat, "linked_chat_id", 0) or 0)
    if direct:
        return direct
    now = time.monotonic()
    cached = _linked_chat_cache.get(chat.id)
    if cached and now - cached[1] < _LINKED_CHAT_TTL:
        return cached[0]
    value = 0
    try:
        full = await context.bot.get_chat(chat.id)
        value = int(getattr(full, "linked_chat_id", 0) or 0)
    except Exception as e:
        logger.debug(f"get_linked_channel_id {chat.id}: {e}")
    _linked_chat_cache[chat.id] = (value, now)
    return value


async def channel_sender_is_group_admin(message, chat, context) -> bool:
    """A channel may speak in a group when it is linked to it or is an admin.

    Telegram does **not** list a linked channel in ``getChatAdministrators``
    (that method returns users only), which is why checking the admin list
    alone falsely blocked a channel that the group already trusts. Automatic
    forwards from the linked channel are accepted directly, and the live
    admin list remains as a fallback for any other channel sender.
    """
    channel_id = sender_channel_id(message)
    if not channel_id or channel_id == chat.id:
        return True
    if getattr(message, "is_automatic_forward", False):
        return True
    if channel_id == await get_linked_channel_id(chat, context):
        return True
    try:
        member = await context.bot.get_chat_member(chat.id, channel_id)
        if member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER):
            return True
    except Exception:
        pass
    try:
        admins = await context.bot.get_chat_administrators(chat.id)
        return any(int(a.user.id) == channel_id for a in admins)
    except Exception:
        return False


def is_deleted_account(user) -> bool:
    if user is None:
        return False
    return (
        getattr(user, "first_name", "") == "Deleted"
        and getattr(user, "username", None) is None
        and not getattr(user, "is_bot", False)
    )


def get_user_mention_html(user) -> str:
    name = (user.first_name or "User").strip()
    if getattr(user, "username", None):
        return f'<a href="https://t.me/{user.username}">@{user.username}</a>'
    return f'<a href="tg://user?id={user.id}">{name}</a>'


def parse_welcome_template(template: str, bot_name: str, user_name: str,
                            user_id: int, chat_title: str) -> tuple:
    msg = (template
           .replace('{BOT_NAME}',      bot_name)
           .replace('{USER_NAME}',     user_name)
           .replace('{FIRST_NAME}',    user_name)
           .replace('{USER_ID}',       str(user_id))
           .replace('{CHAT_TITLE}',    chat_title)
           .replace('{CHANNEL_TITLE}', chat_title))
    btn_pat = r'\[([^\]]+)\]\(([^)]+)\)'
    buttons = re.findall(btn_pat, msg)
    msg = re.sub(btn_pat, '', msg).strip()
    return msg, buttons


def build_inline_keyboard(buttons: list):
    if not buttons:
        return None
    kb = []
    for i in range(0, len(buttons), 2):
        row = [InlineKeyboardButton(buttons[i][0], url=buttons[i][1])]
        if i + 1 < len(buttons):
            row.append(InlineKeyboardButton(buttons[i + 1][0], url=buttons[i + 1][1]))
        kb.append(row)
    return InlineKeyboardMarkup(kb)


# ─────────────────────────────────────────────────────────────────────────────
# DATABASE — GROUPS
# ─────────────────────────────────────────────────────────────────────────────
async def get_group_settings(chat_id: int):
    """Read group settings with a short TTL cache (per-message hot path)."""
    now = time.monotonic()
    cached = _settings_cache.get(chat_id)
    if cached and now - cached[1] < _SETTINGS_TTL:
        return cached[0]
    try:
        r = supabase.table('groups').select("*").eq('chat_id', chat_id).execute()
        value = r.data[0] if r.data else None
        _settings_cache[chat_id] = (value, now)
        return value
    except Exception as e:
        logger.error(f"get_group_settings: {e}"); return None


async def is_user_admin(chat_id: int, user_id: int, context) -> bool:
    # Anonymous admins act as GroupAnonymousBot; Telegram controls that id, so
    # treating it as an administrator of the chat is safe and keeps their
    # buttons and commands working.
    if int(user_id or 0) == ANONYMOUS_ADMIN_ID:
        return True
    try:
        m = await context.bot.get_chat_member(chat_id, user_id)
        return m.status in [ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER]
    except Exception:
        return False


async def is_sender_admin(chat_id: int, message, context) -> bool:
    try:
        if message.sender_chat and message.sender_chat.id == chat_id:
            return True
        if message.from_user:
            return await is_user_admin(chat_id, message.from_user.id, context)
        return False
    except Exception:
        return False


async def verify_callback_admin(chat_id: int, query, context) -> tuple:
    try:
        if query.from_user:
            ok = await is_user_admin(chat_id, query.from_user.id, context)
            return (ok, query.from_user.id, None if ok else "❌ Admins only.")
        return (False, None, "❌ Admins only.")
    except Exception as e:
        logger.error(f"verify_callback_admin: {e}")
        return (False, None, "❌ Admins only.")


async def get_chat_admins(chat_id: int, context):
    try:
        return [a.user.id for a in await context.bot.get_chat_administrators(chat_id)]
    except Exception as e:
        logger.error(f"get_chat_admins: {e}"); return []


async def add_warning(chat_id, user_id, warned_by, reason, username=None):
    try:
        return supabase.table('warnings').insert({
            "chat_id": chat_id, "user_id": user_id, "username": username,
            "warned_by": warned_by, "reason": reason,
            "warned_at": datetime.now(timezone.utc).isoformat()
        }).execute()
    except Exception as e:
        logger.error(f"add_warning: {e}"); return None


async def get_user_warnings(chat_id, user_id):
    try:
        return supabase.table('warnings').select("*").eq('chat_id', chat_id).eq('user_id', user_id).execute().data
    except Exception as e:
        logger.error(f"get_user_warnings: {e}"); return []


async def clear_user_warnings(chat_id, user_id):
    try:
        supabase.table('warnings').delete().eq('chat_id', chat_id).eq('user_id', user_id).execute()
    except Exception as e:
        logger.error(f"clear_user_warnings: {e}")


async def add_ban(chat_id, user_id, banned_by, reason, username=None):
    try:
        return supabase.table('bans').insert({
            "chat_id": chat_id, "user_id": user_id, "username": username,
            "banned_by": banned_by, "reason": reason,
            "banned_at": datetime.now(timezone.utc).isoformat(), "is_active": True
        }).execute()
    except Exception as e:
        logger.error(f"add_ban: {e}"); return None


async def get_active_ban(chat_id, user_id):
    try:
        r = supabase.table('bans').select("*").eq('chat_id', chat_id).eq('user_id', user_id).eq('is_active', True).execute()
        return r.data[0] if r.data else None
    except Exception as e:
        logger.error(f"get_active_ban: {e}"); return None


async def unban_user_in_db(chat_id, user_id):
    try:
        return supabase.table('bans').update({"is_active": False}).eq('chat_id', chat_id).eq('user_id', user_id).execute()
    except Exception as e:
        logger.error(f"unban_user_in_db: {e}"); return None


async def add_mute(chat_id, user_id, muted_by, reason, duration_minutes, username=None):
    try:
        mute_until = datetime.now(timezone.utc) + timedelta(minutes=duration_minutes)
        return supabase.table('mutes').insert({
            "chat_id": chat_id, "user_id": user_id, "username": username,
            "muted_by": muted_by, "reason": reason,
            "muted_at": datetime.now(timezone.utc).isoformat(),
            "mute_until": mute_until.isoformat(), "is_active": True
        }).execute()
    except Exception as e:
        logger.error(f"add_mute: {e}"); return None


async def get_active_mute(chat_id, user_id):
    try:
        r = supabase.table('mutes').select("*").eq('chat_id', chat_id).eq('user_id', user_id).eq('is_active', True).execute()
        if r.data:
            md = r.data[0]
            if datetime.now(timezone.utc) > datetime.fromisoformat(md['mute_until'].replace('Z', '+00:00')):
                await unmute_user_in_db(chat_id, user_id); return None
            return md
        return None
    except Exception as e:
        logger.error(f"get_active_mute: {e}"); return None


async def unmute_user_in_db(chat_id, user_id):
    try:
        return supabase.table('mutes').update({"is_active": False}).eq('chat_id', chat_id).eq('user_id', user_id).execute()
    except Exception as e:
        logger.error(f"unmute_user_in_db: {e}"); return None


async def cleanup_expired_mutes(bot):
    try:
        r = supabase.table('mutes').select("*").eq('is_active', True).lte('mute_until', datetime.now(timezone.utc).isoformat()).execute()
        count = 0
        for md in (r.data or []):
            try:
                await bot.restrict_chat_member(
                    md['chat_id'], md['user_id'],
                    ChatPermissions(can_send_messages=True, can_send_photos=True,
                                    can_send_videos=True, can_send_documents=True,
                                    can_send_audios=True, can_send_voice_notes=True,
                                    can_send_video_notes=True, can_send_polls=True), until_date=0)
                await unmute_user_in_db(md['chat_id'], md['user_id'])
                count += 1
            except Exception as e:
                logger.error(f"auto-unmute {md['user_id']}: {e}")
        return count
    except Exception as e:
        logger.error(f"cleanup_expired_mutes: {e}"); return 0


async def add_report(chat_id, reporter_id, reported_user_id, reason, reporter_username=None, reported_username=None):
    try:
        return supabase.table('reports').insert({
            "chat_id": chat_id, "reporter_id": reporter_id,
            "reporter_username": reporter_username, "reported_user_id": reported_user_id,
            "reported_username": reported_username, "reason": reason,
            "reported_at": datetime.now(timezone.utc).isoformat(), "status": "pending"
        }).execute()
    except Exception as e:
        logger.error(f"add_report: {e}"); return None


async def add_group_to_db(chat_id, chat_title, added_by, username, bot_is_admin, chat_username=None):
    try:
        ex = await get_group_settings(chat_id)
        def _g(k, d): return ex.get(k, d) if ex else d
        data = {
            "chat_id": chat_id, "chat_title": chat_title, "chat_username": chat_username,
            "added_by": added_by, "added_by_username": username, "bot_is_admin": bot_is_admin,
            "delete_promotions": _g('delete_promotions', False),
            "delete_links": _g('delete_links', False),
            "warning_timer": _g('warning_timer', 30),
            "max_word_count": _g('max_word_count', 0),
            "welcome_message": _g('welcome_message', None),
            "welcome_timer": _g('welcome_timer', 0),
            "delete_join_messages": _g('delete_join_messages', False),
            "block_forwards": _g('block_forwards', True),
            "delete_commands": _g('delete_commands', True),
            "max_warnings": _g('max_warnings', 3),
            "require_approval": _g('require_approval', False),
            "auto_approve": _g('auto_approve', False),
            "sticker_protect": _g('sticker_protect', False),
            "force_sub_channel": _g('force_sub_channel', None),
            "force_sub_message_timer": _g('force_sub_message_timer', 60),
            "member_count": _g('member_count', 0),
        }
        return supabase.table('groups').upsert(data, on_conflict='chat_id').execute()
    except Exception as e:
        logger.error(f"add_group_to_db: {e}"); return None


async def get_user_groups(user_id):
    try:
        return supabase.table('groups').select("*").eq('added_by', user_id).execute().data
    except Exception as e:
        logger.error(f"get_user_groups: {e}"); return []


async def add_banned_word(chat_id, word, added_by):
    try:
        return supabase.table('banned_words').insert({"chat_id": chat_id, "word": word.lower(), "added_by": added_by}).execute()
    except Exception as e:
        logger.error(f"add_banned_word: {e}"); return None


async def remove_banned_word(chat_id, word):
    try:
        return supabase.table('banned_words').delete().eq('chat_id', chat_id).eq('word', word.lower()).execute()
    except Exception as e:
        logger.error(f"remove_banned_word: {e}"); return None


async def get_banned_words(chat_id):
    try:
        return [i['word'] for i in supabase.table('banned_words').select("word").eq('chat_id', chat_id).execute().data]
    except Exception as e:
        logger.error(f"get_banned_words: {e}"); return []


# ─────────────────────────────────────────────────────────────────────────────
# DATABASE — USERS / MEMBERS / NOTES / JOIN / FORCE-SUB
# ─────────────────────────────────────────────────────────────────────────────
async def upsert_user(telegram_id, username=None, first_name=None, last_name=None):
    try:
        supabase.table('users').upsert({
            "telegram_id": telegram_id, "username": username,
            "first_name": first_name, "last_name": last_name,
            "last_seen": datetime.now(timezone.utc).isoformat(),
        }, on_conflict='telegram_id').execute()
    except Exception as e:
        logger.error(f"upsert_user: {e}")


async def upsert_group_member(chat_id, user_id, username=None, first_name=None):
    # Atomic upsert via RPC when the schema is applied; avoids lost updates
    # under concurrent messages from the same user.
    try:
        supabase.rpc('bump_group_member', {
            'p_chat_id': chat_id, 'p_user_id': user_id,
            'p_username': username, 'p_first_name': first_name,
        }).execute()
        return
    except Exception:
        pass
    try:
        ex = supabase.table('group_members').select("*").eq('chat_id', chat_id).eq('user_id', user_id).execute()
        if ex.data:
            supabase.table('group_members').update({
                "username": username, "first_name": first_name,
                "last_active": datetime.now(timezone.utc).isoformat(),
                "message_count": ex.data[0].get('message_count', 0) + 1,
            }).eq('chat_id', chat_id).eq('user_id', user_id).execute()
        else:
            supabase.table('group_members').insert({
                "chat_id": chat_id, "user_id": user_id, "username": username,
                "first_name": first_name, "last_active": datetime.now(timezone.utc).isoformat(),
                "message_count": 1, "joined_at": datetime.now(timezone.utc).isoformat(),
            }).execute()
    except Exception as e:
        logger.error(f"upsert_group_member: {e}")


async def get_group_members(chat_id):
    try:
        return supabase.table('group_members').select("*").eq('chat_id', chat_id).execute().data
    except Exception as e:
        logger.error(f"get_group_members: {e}"); return []


async def remove_group_member(chat_id, user_id):
    try:
        supabase.table('group_members').delete().eq('chat_id', chat_id).eq('user_id', user_id).execute()
    except Exception as e:
        logger.error(f"remove_group_member: {e}")


async def add_note(chat_id, name, content, added_by):
    try:
        supabase.table('notes').upsert(
            {"chat_id": chat_id, "name": name.lower(), "content": content, "added_by": added_by},
            on_conflict='chat_id,name').execute()
    except Exception as e:
        logger.error(f"add_note: {e}")


async def get_note(chat_id, name):
    try:
        r = supabase.table('notes').select("*").eq('chat_id', chat_id).eq('name', name.lower()).execute()
        return r.data[0] if r.data else None
    except Exception as e:
        logger.error(f"get_note: {e}"); return None


async def get_all_notes(chat_id):
    try:
        return supabase.table('notes').select("*").eq('chat_id', chat_id).execute().data
    except Exception as e:
        logger.error(f"get_all_notes: {e}"); return []


async def delete_note(chat_id, name):
    try:
        supabase.table('notes').delete().eq('chat_id', chat_id).eq('name', name.lower()).execute()
    except Exception as e:
        logger.error(f"delete_note: {e}")


async def add_join_request(chat_id, user_id, username=None, first_name=None):
    try:
        supabase.table('join_requests').upsert({
            "chat_id": chat_id, "user_id": user_id, "username": username,
            "first_name": first_name, "requested_at": datetime.now(timezone.utc).isoformat(),
            "status": "pending",
        }, on_conflict='chat_id,user_id').execute()
    except Exception as e:
        logger.error(f"add_join_request: {e}")


async def update_join_request_status(chat_id, user_id, status, reviewed_by):
    try:
        supabase.table('join_requests').update({
            "status": status, "reviewed_by": reviewed_by,
            "reviewed_at": datetime.now(timezone.utc).isoformat(),
        }).eq('chat_id', chat_id).eq('user_id', user_id).execute()
    except Exception as e:
        logger.error(f"update_join_request_status: {e}")


async def add_force_sub(chat_id, channel_id, channel_title=None, channel_username=None, added_by=0):
    try:
        supabase.table('force_sub').upsert({
            "chat_id": chat_id, "channel_id": channel_id,
            "channel_title": channel_title, "channel_username": channel_username,
            "added_by": added_by, "is_active": True,
        }, on_conflict='chat_id,channel_id').execute()
        _force_sub_cache.pop(chat_id, None)
    except Exception as e:
        logger.error(f"add_force_sub: {e}")


async def get_active_force_subs(chat_id):
    try:
        return supabase.table('force_sub').select("*").eq('chat_id', chat_id).eq('is_active', True).execute().data
    except Exception as e:
        logger.error(f"get_active_force_subs: {e}"); return []


async def remove_force_sub(chat_id, channel_id):
    try:
        supabase.table('force_sub').update({"is_active": False}).eq('chat_id', chat_id).eq('channel_id', channel_id).execute()
        _force_sub_cache.pop(chat_id, None)
    except Exception as e:
        logger.error(f"remove_force_sub: {e}")


async def check_user_force_sub(chat_id, user_id, context) -> tuple:
    force_subs = await get_active_force_subs(chat_id)
    if not force_subs:
        return True, []
    missing = []
    for fs in force_subs:
        try:
            m = await context.bot.get_chat_member(fs['channel_id'], user_id)
            if m.status in [ChatMemberStatus.LEFT, ChatMemberStatus.BANNED]:
                missing.append(fs)
        except Exception:
            missing.append(fs)
    return len(missing) == 0, missing


async def increment_member_count(chat_id):
    try:
        s = await get_group_settings(chat_id)
        if s:
            supabase.table('groups').update({"member_count": s.get('member_count', 0) + 1}).eq('chat_id', chat_id).execute()
    except Exception as e:
        logger.error(f"increment_member_count: {e}")


async def decrement_member_count(chat_id):
    try:
        s = await get_group_settings(chat_id)
        if s:
            supabase.table('groups').update({"member_count": max(0, s.get('member_count', 0) - 1)}).eq('chat_id', chat_id).execute()
    except Exception as e:
        logger.error(f"decrement_member_count: {e}")


async def update_promotion_setting(chat_id, v):
    await update_setting(chat_id, delete_promotions=v)

async def update_link_setting(chat_id, v):
    await update_setting(chat_id, delete_links=v)

async def update_warning_timer(chat_id, seconds):
    await update_setting(chat_id, warning_timer=seconds)

async def update_word_limit(chat_id, limit):
    await update_setting(chat_id, max_word_count=limit)

async def update_welcome_message(chat_id, welcome_html, timer):
    await update_setting(chat_id, welcome_message=welcome_html, welcome_timer=timer)

async def update_delete_join_messages(chat_id, v):
    await update_setting(chat_id, delete_join_messages=v)

async def update_max_warnings(chat_id, mw):
    if not (3 <= mw <= 31):
        raise ValueError("3-31 only")
    await update_setting(chat_id, max_warnings=mw)

async def update_sticker_protect(chat_id, v):
    await update_setting(chat_id, sticker_protect=v)

async def update_setting(chat_id, **kwargs):
    try:
        supabase.table('groups').update(kwargs).eq('chat_id', chat_id).execute()
        _settings_cache.pop(chat_id, None)
    except Exception as e:
        logger.error(f"update_setting: {e}")


async def schedule_message_deletion(chat_id, message_id, delay_seconds):
    try:
        delete_time = datetime.now(timezone.utc) + timedelta(seconds=delay_seconds)
        supabase.table('pending_deletions').insert({
            "chat_id": chat_id, "message_id": message_id,
            "delete_at": delete_time.isoformat()
        }).execute()
    except Exception as e:
        logger.error(f"schedule_message_deletion: {e}")


async def get_due_deletions():
    try:
        r = supabase.table('pending_deletions').select("*").lte('delete_at', datetime.now(timezone.utc).isoformat()).execute()
        return r.data if r.data else []
    except Exception as e:
        logger.error(f"get_due_deletions: {e}"); return []


async def remove_pending_deletion(row_id):
    try:
        supabase.table('pending_deletions').delete().eq('id', row_id).execute()
    except Exception as e:
        logger.error(f"remove_pending_deletion: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# DATABASE — CHANNELS
# ─────────────────────────────────────────────────────────────────────────────
async def get_channel_settings(channel_id: int):
    try:
        r = supabase.table('channel_settings').select("*").eq('channel_id', channel_id).execute()
        return r.data[0] if r.data else None
    except Exception as e:
        logger.error(f"get_channel_settings: {e}"); return None


async def upsert_channel_settings(channel_id: int, data: dict):
    try:
        data['channel_id'] = channel_id
        supabase.table('channel_settings').upsert(data, on_conflict='channel_id').execute()
    except Exception as e:
        logger.error(f"upsert_channel_settings: {e}")


async def get_user_channels(user_id: int):
    try:
        return supabase.table('channel_settings').select("*").eq('added_by', user_id).execute().data
    except Exception as e:
        logger.error(f"get_user_channels: {e}"); return []


async def record_channel_join(channel_id, user_id, username=None, first_name=None, invite_source=None):
    try:
        supabase.table('channel_members').upsert({
            "channel_id": channel_id, "user_id": user_id,
            "username": username, "first_name": first_name,
            "invite_source": invite_source,
            "joined_at": datetime.now(timezone.utc).isoformat(),
        }, on_conflict='channel_id,user_id').execute()
    except Exception as e:
        logger.error(f"record_channel_join: {e}")


async def get_channel_analytics(channel_id: int) -> dict:
    try:
        today    = datetime.now(timezone.utc).date().isoformat()
        week_ago = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        total = supabase.table('channel_members').select("user_id", count='exact').eq('channel_id', channel_id).execute()
        t_day = supabase.table('channel_members').select("user_id", count='exact').eq('channel_id', channel_id).gte('joined_at', today).execute()
        t_wk  = supabase.table('channel_members').select("user_id", count='exact').eq('channel_id', channel_id).gte('joined_at', week_ago).execute()
        return {"total_members": total.count or 0, "joined_today": t_day.count or 0, "joined_this_week": t_wk.count or 0}
    except Exception as e:
        logger.error(f"get_channel_analytics: {e}")
        return {"total_members": 0, "joined_today": 0, "joined_this_week": 0}


async def save_scheduled_post(channel_id, content, scheduled_at, added_by,
                               parse_mode="HTML", buttons_json=None, photo_file_id=None):
    try:
        supabase.table('scheduled_posts').insert({
            "channel_id": channel_id, "content": content,
            "scheduled_at": scheduled_at, "added_by": added_by,
            "parse_mode": parse_mode, "buttons_json": buttons_json,
            "photo_file_id": photo_file_id, "status": "pending",
        }).execute()
    except Exception as e:
        logger.error(f"save_scheduled_post: {e}")


async def get_due_scheduled_posts():
    try:
        return supabase.table('scheduled_posts').select("*").eq('status', 'pending').lte(
            'scheduled_at', datetime.now(timezone.utc).isoformat()).execute().data or []
    except Exception as e:
        logger.error(f"get_due_scheduled_posts: {e}"); return []


async def mark_scheduled_post_sent(post_id):
    try:
        supabase.table('scheduled_posts').update({"status": "sent"}).eq('id', post_id).execute()
    except Exception as e:
        logger.error(f"mark_scheduled_post_sent: {e}")


async def record_user_onboarded(channel_id, user_id):
    try:
        supabase.table('channel_members').update({
            "onboarded": True, "onboarded_at": datetime.now(timezone.utc).isoformat()
        }).eq('channel_id', channel_id).eq('user_id', user_id).execute()
    except Exception as e:
        logger.error(f"record_user_onboarded: {e}")


async def is_user_onboarded(channel_id, user_id) -> bool:
    try:
        r = supabase.table('channel_members').select("onboarded").eq('channel_id', channel_id).eq('user_id', user_id).execute()
        return bool(r.data[0].get('onboarded', False)) if r.data else False
    except Exception as e:
        logger.error(f"is_user_onboarded: {e}"); return False


# ─────────────────────────────────────────────────────────────────────────────
# SECURITY — audit logging, CAPTCHA, domain policy, delegated staff
# ─────────────────────────────────────────────────────────────────────────────
def esc(value) -> str:
    """Escape untrusted text before interpolating into Telegram HTML."""
    return security.escape_html(value)


async def send_long_message(message, text: str, parse_mode: str = "HTML") -> int:
    """Send a complete AI answer, split safely across Telegram's 4096 limit.

    Tries formatted HTML first and falls back to plain text for a single chunk
    if the model produced markup Telegram rejects, so the tail is never lost.
    """
    chunks = ai.split_for_telegram(text)
    sent = 0
    for chunk in chunks:
        try:
            await message.reply_text(chunk, parse_mode=parse_mode)
        except BadRequest:
            await message.reply_text(chunk)
        sent += 1
    return sent


async def log_moderation(chat_id, action, actor_id=0, target_id=None, reason=None, metadata=None):
    """Persist an audit record and mirror it to the group's log channel."""
    payload = {
        "chat_id": chat_id, "actor_id": actor_id, "target_id": target_id,
        "action": action, "reason": reason, "metadata": metadata or {},
    }
    try:
        supabase.table('moderation_logs').insert(payload).execute()
    except Exception as e:
        logger.error(f"log_moderation insert: {e}")
    try:
        settings = await get_group_settings(chat_id)
        log_channel = settings.get('log_channel_id') if settings else None
        bot = ptb_application.bot if ptb_application else None
        if log_channel and bot:
            text = (
                f"🛡️ <b>{esc(action.replace('_', ' ').title())}</b>\n"
                f"Chat: <code>{chat_id}</code>\n"
                f"Actor: <code>{actor_id or 'system'}</code>\n"
            )
            if target_id:
                text += f"Target: <code>{target_id}</code>\n"
            if reason:
                text += f"Reason: {esc(reason)[:800]}\n"
            text += f"Time: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}"
            await bot.send_message(log_channel, text, parse_mode='HTML')
    except Exception as e:
        logger.debug(f"log_moderation channel: {e}")


async def bump_daily_stat(chat_id, messages=0, joins=0, leaves=0, spam=0):
    try:
        supabase.rpc('bump_daily_stat', {
            'p_chat_id': chat_id,
            'p_day': datetime.now(timezone.utc).date().isoformat(),
            'p_messages': messages, 'p_joins': joins,
            'p_leaves': leaves, 'p_spam': spam,
        }).execute()
    except Exception as e:
        logger.debug(f"bump_daily_stat: {e}")


_domain_cache: dict = {}
_DOMAIN_TTL = 60


async def get_domain_list(chat_id, table):
    key = (chat_id, table)
    now = time.monotonic()
    cached = _domain_cache.get(key)
    if cached and now - cached[1] < _DOMAIN_TTL:
        return cached[0]
    try:
        rows = supabase.table(table).select("domain").eq('chat_id', chat_id).execute().data or []
        value = {r['domain'] for r in rows if r.get('domain')}
        _domain_cache[key] = (value, now)
        return value
    except Exception as e:
        logger.error(f"get_domain_list {table}: {e}")
        return set()


async def get_domain_policy(chat_id):
    return (await get_domain_list(chat_id, 'blocked_domains'),
            await get_domain_list(chat_id, 'trusted_domains'))


async def add_domain(chat_id, table, domain, added_by):
    try:
        supabase.table(table).upsert(
            {"chat_id": chat_id, "domain": domain, "added_by": added_by},
            on_conflict='chat_id,domain').execute()
        return True
    except Exception as e:
        logger.error(f"add_domain {table}: {e}"); return False


async def remove_domain(chat_id, table, domain):
    try:
        supabase.table(table).delete().eq('chat_id', chat_id).eq('domain', domain).execute()
        return True
    except Exception as e:
        logger.error(f"remove_domain {table}: {e}"); return False


async def get_staff_role(chat_id, user_id):
    try:
        r = supabase.table('group_admins').select("role").eq('chat_id', chat_id).eq('user_id', user_id).execute()
        return r.data[0]['role'] if r.data else None
    except Exception:
        return None


# Role hierarchy. Telegram admins/owner always pass, regardless of this table.
ROLE_LEVEL = {"owner": 50, "admin": 40, "senior_moderator": 30, "moderator": 20, "helper": 10}
ACTION_MIN_ROLE = {
    "warn": 10, "report": 0, "mute": 20, "unmute": 20, "kick": 20,
    "ban": 30, "unban": 30, "settings": 40, "security": 40,
    "filters": 30, "logs": 40, "members": 30,
}


async def has_permission(chat_id, user_id, action, context) -> bool:
    """Check Telegram admin status first, then delegated GroupPilot roles."""
    if await is_user_admin(chat_id, user_id, context):
        return True
    role = await get_staff_role(chat_id, user_id)
    if not role:
        return False
    return ROLE_LEVEL.get(role, 0) >= ACTION_MIN_ROLE.get(action, 99)


async def require_group_admin(chat_id, user_id, context, action="settings") -> bool:
    return await has_permission(chat_id, user_id, action, context)


# ── CAPTCHA sessions ─────────────────────────────────────────────────────────
def _db_retry(label: str, call):
    """Run a Supabase call, repairing a missing table/column once and retrying."""
    try:
        return call()
    except Exception as exc:
        if not db_setup.has_schema_gap(exc):
            raise
        table = db_setup.missing_table_name(exc) or label
        column = db_setup.missing_column_name(exc)
        logger.warning(f"Missing schema object during {label} "
                       f"({table}.{column or '*'}); repairing once")
        db_setup.repair_once(table)
        return call()


async def create_captcha(chat_id, user_id, answer, message_id, timeout) -> bool:
    now = datetime.now(timezone.utc)
    payload = {
        "chat_id": chat_id, "user_id": user_id, "answer": answer,
        "message_id": message_id, "attempts": 0, "status": "pending",
        "created_at": now.isoformat(),
        "expires_at": (now + timedelta(seconds=int(timeout))).isoformat(),
    }
    try:
        _db_retry("captcha_sessions", lambda: supabase.table(
            'captcha_sessions').upsert(payload, on_conflict='chat_id,user_id').execute())
        return True
    except Exception as e:
        logger.error(f"create_captcha: {e}")
        return False


async def get_captcha(chat_id, user_id):
    try:
        r = _db_retry("captcha_sessions", lambda: supabase.table('captcha_sessions')
                      .select("*").eq('chat_id', chat_id).eq('user_id', user_id).execute())
        return r.data[0] if r.data else None
    except Exception as e:
        logger.error(f"get_captcha: {e}"); return None


async def set_captcha_status(chat_id, user_id, status):
    try:
        _db_retry("captcha_sessions", lambda: supabase.table('captcha_sessions')
                  .update({"status": status}).eq('chat_id', chat_id)
                  .eq('user_id', user_id).execute())
    except Exception as e:
        logger.error(f"set_captcha_status: {e}")


async def get_expired_captchas():
    try:
        r = _db_retry("captcha_sessions", lambda: supabase.table('captcha_sessions')
                      .select("*").eq('status', 'pending')
                      .lte('expires_at', datetime.now(timezone.utc).isoformat())
                      .limit(100).execute())
        return r.data or []
    except Exception as e:
        logger.error(f"get_expired_captchas: {e}"); return []


def _captcha_deadline(session: dict):
    """Parse ``expires_at`` defensively; None means "cannot prove expiry"."""
    value = (session or {}).get("expires_at")
    if isinstance(value, datetime):
        deadline = value
    else:
        try:
            deadline = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        except (TypeError, ValueError):
            return None
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    return deadline


def captcha_is_expired(session: dict) -> bool:
    deadline = _captcha_deadline(session)
    return bool(deadline and datetime.now(timezone.utc) >= deadline)


_automation_cache: dict = {}
_AUTOMATION_TTL = 60


async def get_automations(chat_id):
    now = time.monotonic()
    cached = _automation_cache.get(chat_id)
    if cached and now - cached[1] < _AUTOMATION_TTL:
        return cached[0]
    try:
        rows = supabase.table('automations').select("*").eq(
            'chat_id', chat_id).eq('enabled', True).execute().data or []
        value = {str(r.get('trigger', '')).lower(): r for r in rows}
        _automation_cache[chat_id] = (value, now)
        return value
    except Exception:
        return {}


async def get_enabled_automation(chat_id, trigger):
    return (await get_automations(chat_id)).get(str(trigger).lower())


# ─────────────────────────────────────────────────────────────────────────────
# GEMINI
# ─────────────────────────────────────────────────────────────────────────────
async def generate_mute_reason_with_gemini(warning_count, recent_warnings, offense_type) -> str:
    """A finished, pasteable mute reason from the current Gemini model."""
    fallback = f"Repeated violations ({offense_type})"
    if not GEMINI_API_KEY:
        return fallback
    try:
        ws = "\n".join(f"- {w.get('reason') or 'no reason recorded'}"
                        for w in (recent_warnings or [])[-5:]) or "None"
        prompt = (
            f"Write the mute reason a Telegram group administrator will see.\n"
            f"Warning count: {warning_count}\nOffense: {offense_type}\n"
            f"Recent warnings:\n{ws}\n\n"
            "Write 1-2 complete sentences, plain text, under 220 characters. "
            "No quotes, no markdown, no trailing ellipsis. Do not stop mid-sentence."
        )
        answer = await ai.generate(
            GEMINI_API_KEY, prompt, system=None,
            max_output_tokens=320, timeout=12, continuation_rounds=1)
        if not answer:
            return fallback
        cleaned = " ".join(answer.split()).strip(' "\n')
        return cleaned[:400] or fallback
    except Exception as e:
        logger.error(f"AI mute reason: {e}"); return fallback


# ─────────────────────────────────────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────────────────────────────────────
async def auto_mute_user(chat, user_id, username, count, warnings, max_w, context):
    reason = await generate_mute_reason_with_gemini(count, warnings, "Max warnings")
    until_date = int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp())
    try:
        await context.bot.restrict_chat_member(
            chat.id, user_id,
            ChatPermissions(can_send_messages=False, can_send_photos=False,
                            can_send_videos=False, can_send_documents=False,
                            can_send_audios=False, can_send_voice_notes=False,
                            can_send_video_notes=False, can_send_polls=False),
            until_date=until_date)
        await add_mute(chat.id, user_id, 0, reason, 60, username)
        mention = f"@{username}" if username else f"User {user_id}"
        kb = [[InlineKeyboardButton("🔊 Unmute User", callback_data=f"unmute_user_{user_id}_{chat.id}")]]
        await chat.send_message(
            f"🔇 <b>AUTO-MUTED</b>\nUser: {mention}\nDuration: 1 hour\n"
            f"Reason: {reason}\nReached {max_w} warnings.",
            reply_markup=InlineKeyboardMarkup(kb), parse_mode="HTML")
    except Exception as e:
        logger.error(f"auto_mute_user: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# CHANNEL WELCOME DM
# ─────────────────────────────────────────────────────────────────────────────
async def send_channel_welcome_dm(bot, user, channel_id, channel_title, settings) -> bool:
    try:
        template = settings.get('welcome_message') or (
            f"👋 Welcome to <b>{channel_title}</b>, {{USER_NAME}}!\n\nEnjoy the content! 🎉")
        text, buttons = parse_welcome_template(
            template, bot.username or "Bot",
            user.first_name or user.username or "Member", user.id, channel_title)
        if not buttons and settings.get('channel_username'):
            buttons = [(f"📢 Open {channel_title}", f"https://t.me/{settings['channel_username']}")]
        rm = build_inline_keyboard(buttons)
        await bot.send_message(chat_id=user.id, text=text, parse_mode='HTML', reply_markup=rm)
        logger.info(f"Channel welcome DM → user {user.id}")
        return True
    except Forbidden:
        logger.info(f"User {user.id} hasn't started bot — DM skipped."); return False
    except Exception as e:
        logger.error(f"send_channel_welcome_dm: {e}"); return False


# ─────────────────────────────────────────────────────────────────────────────
# CHANNEL JOIN REQUEST HANDLER  (unified groups + channels)
# ─────────────────────────────────────────────────────────────────────────────
async def handle_join_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    jr = update.chat_join_request
    if not jr: return
    chat = jr.chat
    user = jr.from_user

    if chat.type == ChatType.CHANNEL:
        logger.info(f"Channel join: user {user.id} → {chat.id}")
        await add_join_request(chat.id, user.id, user.username, user.first_name)
        await upsert_user(user.id, user.username, user.first_name, getattr(user, 'last_name', None))
        settings = await get_channel_settings(chat.id)
        if not settings:
            try:
                await context.bot.approve_chat_join_request(chat.id, user.id)
                await update_join_request_status(chat.id, user.id, "approved", context.bot.id)
                await record_channel_join(chat.id, user.id, user.username, user.first_name, "direct")
                try:
                    await context.bot.send_message(user.id,
                        f"👋 Welcome to <b>{chat.title}</b>, {user.first_name or 'Member'}!\n\nEnjoy! 🎉",
                        parse_mode='HTML')
                except Forbidden:
                    pass
            except Exception as e:
                logger.error(f"Channel join (no settings): {e}")
            return
        if settings.get('auto_approve', True):
            delay = settings.get('approval_delay', 0)
            if delay > 0:
                await asyncio.sleep(delay)
            try:
                await context.bot.approve_chat_join_request(chat.id, user.id)
                await update_join_request_status(chat.id, user.id, "approved", context.bot.id)
                await record_channel_join(chat.id, user.id, user.username, user.first_name, "join_request")
                if not await is_user_onboarded(chat.id, user.id):
                    if await send_channel_welcome_dm(context.bot, user, chat.id, chat.title, settings):
                        await record_user_onboarded(chat.id, user.id)
            except Exception as e:
                logger.error(f"Channel auto-approve: {e}")
        else:
            admin_id = settings.get('added_by')
            if admin_id:
                try:
                    kb = [[
                        InlineKeyboardButton("✅ Approve", callback_data=f"ch_approve_{chat.id}_{user.id}"),
                        InlineKeyboardButton("❌ Reject",  callback_data=f"ch_reject_{chat.id}_{user.id}")
                    ]]
                    await context.bot.send_message(
                        admin_id,
                        f"🔔 <b>New Join Request</b>\n\nChannel: <b>{chat.title}</b>\n"
                        f"User: {get_user_mention_html(user)}\nID: <code>{user.id}</code>",
                        parse_mode='HTML', reply_markup=InlineKeyboardMarkup(kb))
                except Exception as e:
                    logger.error(f"Notify admin: {e}")
        return

    # GROUP
    s = await get_group_settings(chat.id)
    if not s: return
    await add_join_request(chat.id, user.id, user.username, user.first_name)
    if s.get("auto_approve", False):
        try:
            await context.bot.approve_chat_join_request(chat.id, user.id)
            await update_join_request_status(chat.id, user.id, "approved", context.bot.id)
        except Exception as e:
            logger.error(f"Group auto-approve: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# CHANNEL APPROVE / REJECT CALLBACKS
# ─────────────────────────────────────────────────────────────────────────────
async def channel_approve_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    parts = q.data.split("_"); channel_id = int(parts[2]); user_id = int(parts[3])
    try:
        await context.bot.approve_chat_join_request(channel_id, user_id)
        await update_join_request_status(channel_id, user_id, "approved", q.from_user.id)
        await record_channel_join(channel_id, user_id, None, None, "manual_approve")
        settings = await get_channel_settings(channel_id)
        ch = await context.bot.get_chat(channel_id)
        try:
            u = await context.bot.get_chat(user_id)
            if settings:
                await send_channel_welcome_dm(context.bot, u, channel_id, ch.title, settings)
        except Exception: pass
        try:
            await q.message.edit_text(f"✅ User {user_id} approved.", reply_markup=None)
        except BadRequest: pass
    except Exception as e:
        await q.answer(f"❌ Error: {e}", show_alert=True)


async def channel_reject_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    parts = q.data.split("_"); channel_id = int(parts[2]); user_id = int(parts[3])
    try:
        await context.bot.decline_chat_join_request(channel_id, user_id)
        await update_join_request_status(channel_id, user_id, "rejected", q.from_user.id)
        try:
            await q.message.edit_text(f"❌ User {user_id} rejected.", reply_markup=None)
        except BadRequest: pass
    except Exception as e:
        await q.answer(f"❌ Error: {e}", show_alert=True)


# ─────────────────────────────────────────────────────────────────────────────
# CHANNEL REGISTRATION via startchannel deep-link
# When admin adds bot to a channel via t.me/BOT?startchannel=...,
# Telegram fires MY_CHAT_MEMBER with the channel. We auto-register it there.
# ─────────────────────────────────────────────────────────────────────────────
async def _register_channel(bot, chat, added_by_user):
    """
    Register (or re-register) a channel automatically when bot becomes admin.
    Called every time MY_CHAT_MEMBER fires with status=ADMINISTRATOR on a channel.
    We always upsert so that:
      - First time → creates the record with defaults
      - Re-add → updates title/username in case they changed, keeps all other settings
    Either way we DM the admin so they know it's live.
    """
    existing = await get_channel_settings(chat.id)
    ch_username = getattr(chat, 'username', None)

    if existing:
        # Update title and username in case they changed, preserve all other settings
        await upsert_channel_settings(chat.id, {
            "channel_title":    chat.title,
            "channel_username": ch_username,
            # Keep added_by as the NEW admin who re-added (so they see it in My Channels)
            "added_by":         added_by_user.id,
        })
        is_new = False
    else:
        await upsert_channel_settings(chat.id, {
            "channel_title":    chat.title,
            "channel_username": ch_username,
            "added_by":         added_by_user.id,
            "auto_approve":     True,
            "approval_delay":   0,
            "welcome_message":  None,
            "welcome_timer":    0,
            "created_at":       datetime.now(timezone.utc).isoformat(),
        })
        is_new = True

    deep_link = f"https://t.me/{bot.username}?start=channel_{chat.id}"
    is_private = not ch_username
    status_word = "Registered" if is_new else "Updated"

    try:
        await bot.send_message(
            added_by_user.id,
            f"✅ <b>Channel {status_word}!</b>\n\n"
            f"📢 <b>{chat.title}</b>\n"
            f"🆔 <code>{chat.id}</code>\n"
            f"🔒 {'Private' if is_private else 'Public'}\n\n"
            f"{'I will now:' if is_new else 'Still active:'}\n"
            f"• Auto-approve join requests\n"
            f"• Send private welcome DMs\n"
            f"• Track analytics\n\n"
            f"<b>Welcome DM deep-link:</b>\n<code>{deep_link}</code>\n"
            f"<i>Share this link so users can receive DMs immediately.</i>\n\n"
            f"Go to <b>My Channels</b> to configure settings.",
            parse_mode='HTML',
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⚙️ Channel Settings", callback_data=f"ch_settings_{chat.id}")],
                [InlineKeyboardButton("📢 My Channels",      callback_data="my_channels")],
            ])
        )
        logger.info(f"Channel {chat.id} {'registered' if is_new else 'updated'} for user {added_by_user.id}")
    except Forbidden:
        logger.info(f"Could not DM user {added_by_user.id} — they need to /start the bot first.")


# ─────────────────────────────────────────────────────────────────────────────
# CHANNEL SETTINGS / ANALYTICS / TOGGLE CALLBACKS
# ─────────────────────────────────────────────────────────────────────────────
async def channel_settings_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    channel_id = _cid(q.data)
    settings   = await get_channel_settings(channel_id)
    if not settings:
        try:
            await q.message.edit_text(
                "❌ Channel not found.\n\nAdd me as admin to your channel — "
                "it auto-registers immediately.",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("🔙 My Channels", callback_data="my_channels")
                ]]))
        except BadRequest: pass
        return

    auto  = "✅ ON" if settings.get('auto_approve', True)    else "❌ OFF"
    wel   = "✅ Set" if settings.get('welcome_message')       else "❌ Not Set"
    delay = settings.get('approval_delay', 0)
    ch_u  = settings.get('channel_username', '')
    link  = f"https://t.me/{ch_u}" if ch_u else "Private Channel"
    dl    = f"https://t.me/{context.bot.username}?start=channel_{channel_id}"

    text = (
        f"⚙️ <b>Channel Settings</b>\n\n"
        f"📢 <b>{settings.get('channel_title','Unknown')}</b>\n"
        f"🔗 {link}\n\n"
        f"✅ Auto Approve: {auto}\n"
        f"⏱ Approval Delay: {delay}s\n"
        f"💌 Welcome DM: {wel}\n\n"
        f"<b>Welcome DM deep-link:</b>\n<code>{dl}</code>"
    )
    kb = [
        [InlineKeyboardButton(f"Auto Approve: {auto}",      callback_data=f"ch_toggle_approve_{channel_id}")],
        [InlineKeyboardButton("💌 Set Welcome DM",          callback_data=f"ch_set_welcome_{channel_id}")],
        [InlineKeyboardButton("⏱ Set Approval Delay",       callback_data=f"ch_set_delay_{channel_id}")],
        [InlineKeyboardButton("📊 Analytics",               callback_data=f"ch_analytics_{channel_id}")],
        [InlineKeyboardButton("📝 Create Post",             callback_data=f"ch_post_start_{channel_id}")],
        [InlineKeyboardButton("🔙 My Channels",             callback_data="my_channels")],
    ]
    try:
        await q.message.edit_text(text, parse_mode='HTML', reply_markup=InlineKeyboardMarkup(kb))
    except BadRequest: pass


async def channel_analytics_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    channel_id = _cid(q.data)
    settings   = await get_channel_settings(channel_id)
    analytics  = await get_channel_analytics(channel_id)
    title = settings.get('channel_title','Unknown') if settings else 'Unknown'
    text = (
        f"📊 <b>Channel Analytics</b>\n\n📢 {title}\n\n"
        f"👥 Total Members (tracked): <b>{analytics['total_members']}</b>\n"
        f"📈 Joined Today: <b>{analytics['joined_today']}</b>\n"
        f"📆 Joined This Week: <b>{analytics['joined_this_week']}</b>"
    )
    kb = [[InlineKeyboardButton("🔙 Back", callback_data=f"ch_settings_{channel_id}")]]
    try:
        await q.message.edit_text(text, parse_mode='HTML', reply_markup=InlineKeyboardMarkup(kb))
    except BadRequest: pass


async def channel_toggle_approve_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    channel_id = _cid(q.data)
    settings   = await get_channel_settings(channel_id)
    if not settings: return
    new_val = not settings.get('auto_approve', True)
    await upsert_channel_settings(channel_id, {"auto_approve": new_val})
    await q.answer(f"Auto Approve: {'ON' if new_val else 'OFF'}", show_alert=True)
    q.data = f"ch_settings_{channel_id}"
    await channel_settings_handler(update, context)


async def channel_set_welcome_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    channel_id = _cid(q.data)
    context.user_data['awaiting_input'] = channel_id
    context.user_data['action']         = 'ch_set_welcome'
    text = (
        "💌 <b>Set Channel Welcome DM</b>\n\n"
        "Sent privately to every new member.\n\n"
        "<b>Variables:</b>\n"
        "• <code>{USER_NAME}</code> • <code>{USER_ID}</code>\n"
        "• <code>{CHANNEL_TITLE}</code> • <code>{BOT_NAME}</code>\n\n"
        "<b>Buttons:</b> <code>[Text](https://link)</code>\n\n"
        "<b>Example:</b>\n"
        "<code>👋 Welcome &lt;b&gt;{USER_NAME}&lt;/b&gt; to {CHANNEL_TITLE}!\n\n"
        "[📢 Open Channel](https://t.me/ch) [📋 Rules](https://t.me/ch/5)</code>\n\n"
        "✏️ Send your message now:"
    )
    try: await q.message.edit_text(text, parse_mode='HTML')
    except BadRequest: pass


async def channel_set_delay_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    channel_id = _cid(q.data)
    context.user_data['awaiting_input'] = channel_id
    context.user_data['action']         = 'ch_set_delay'
    try:
        await q.message.edit_text(
            "⏱ <b>Approval Delay</b>\nSeconds before approving:\n"
            "<code>0</code> Instant  <code>5</code>  <code>30</code>\n\n✏️ Send number:",
            parse_mode='HTML')
    except BadRequest: pass


# ─────────────────────────────────────────────────────────────────────────────
# CHANNEL POST CREATOR  (full inline UI)
# ─────────────────────────────────────────────────────────────────────────────
# State stored in context.user_data under key 'post_draft'
# Draft structure:
#   channel_id, parse_mode, text, photo_file_id, buttons_raw, scheduled_at

async def channel_post_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Entry: show parse-mode picker."""
    q = update.callback_query; await q.answer()
    channel_id = _cid(q.data)
    context.user_data['post_draft'] = {"channel_id": channel_id, "parse_mode": "HTML",
                                        "text": None, "photo_file_id": None,
                                        "buttons_raw": None, "scheduled_at": None}
    await _show_post_compose(q.message, channel_id, context, edit=True)


async def _show_post_compose(message, channel_id, context, edit=False):
    """Show the compose panel."""
    draft = context.user_data.get('post_draft', {})
    pm    = draft.get('parse_mode', 'HTML')
    txt   = draft.get('text') or '—'
    ph    = "✅ Photo attached" if draft.get('photo_file_id') else "❌ No photo"
    btns  = "✅ Buttons set" if draft.get('buttons_raw') else "❌ No buttons"
    sched = draft.get('scheduled_at') or "Now (send immediately)"

    settings = await get_channel_settings(channel_id)
    ch_title = settings.get('channel_title','Channel') if settings else 'Channel'

    preview = txt[:120] + "…" if len(txt) > 120 else txt
    body = (
        f"📝 <b>Create Post — {ch_title}</b>\n\n"
        f"📋 Parse Mode: <b>{pm}</b>\n"
        f"🖼 Photo: {ph}\n"
        f"🔘 Buttons: {btns}\n"
        f"⏰ Schedule: <code>{sched}</code>\n\n"
        f"📄 Text preview:\n<code>{preview}</code>"
    )
    pm_icon = {"HTML": "🟠", "Markdown": "🟣", "MarkdownV2": "🔵", "Plain": "⚪"}.get(pm, "🟠")
    kb = [
        [InlineKeyboardButton(f"{pm_icon} Mode: {pm}",      callback_data=f"ch_post_mode_{channel_id}")],
        [InlineKeyboardButton("✍️ Add/Edit Text",            callback_data=f"ch_post_text_{channel_id}"),
         InlineKeyboardButton("🖼 Add Photo",                callback_data=f"ch_post_photo_{channel_id}")],
        [InlineKeyboardButton("🔘 Add Buttons",              callback_data=f"ch_post_buttons_{channel_id}"),
         InlineKeyboardButton("🗑 Clear Photo",               callback_data=f"ch_post_clearphoto_{channel_id}")],
        [InlineKeyboardButton("⏰ Schedule",                  callback_data=f"ch_post_schedule_{channel_id}"),
         InlineKeyboardButton("👁 Preview",                   callback_data=f"ch_post_preview_{channel_id}")],
        [InlineKeyboardButton("🚀 Send Now",                  callback_data=f"ch_post_send_{channel_id}"),
         InlineKeyboardButton("📅 Confirm Schedule",          callback_data=f"ch_post_dosched_{channel_id}")],
        [InlineKeyboardButton("❌ Cancel",                    callback_data=f"ch_settings_{channel_id}")],
    ]
    try:
        if edit:
            await message.edit_text(body, parse_mode='HTML', reply_markup=InlineKeyboardMarkup(kb))
        else:
            await message.reply_html(body, reply_markup=InlineKeyboardMarkup(kb))
    except BadRequest as e:
        if "Message is not modified" not in str(e):
            logger.error(f"_show_post_compose: {e}")


async def ch_post_mode(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Cycle through parse modes."""
    q = update.callback_query; await q.answer()
    channel_id = _cid(q.data)
    draft = context.user_data.get('post_draft', {})
    modes = ["HTML", "Markdown", "MarkdownV2", "Plain"]
    cur   = draft.get('parse_mode', 'HTML')
    nxt   = modes[(modes.index(cur) + 1) % len(modes)] if cur in modes else 'HTML'
    draft['parse_mode'] = nxt
    context.user_data['post_draft'] = draft
    await _show_post_compose(q.message, channel_id, context, edit=True)


async def ch_post_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    channel_id = _cid(q.data)
    context.user_data['awaiting_input'] = channel_id
    context.user_data['action']         = 'ch_post_text'
    draft = context.user_data.get('post_draft', {})
    pm    = draft.get('parse_mode', 'HTML')
    try:
        await q.message.edit_text(
            f"✍️ <b>Enter Post Text</b>\n\nCurrent mode: <b>{pm}</b>\n\n"
            f"<b>HTML example:</b>\n<code>&lt;b&gt;Bold&lt;/b&gt; &lt;i&gt;Italic&lt;/i&gt; &lt;code&gt;Mono&lt;/code&gt;</code>\n\n"
            f"<b>Markdown example:</b>\n<code>*Bold* _Italic_ `Mono`</code>\n\n"
            f"<b>MarkdownV2 example:</b>\n<code>*Bold* _Italic_ `Mono` ~Strike~</code>\n\n"
            f"Send your text now\\. Use /cancel to go back\\.",
            parse_mode='HTML')
    except BadRequest: pass


async def ch_post_photo_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    channel_id = _cid(q.data)
    context.user_data['awaiting_input'] = channel_id
    context.user_data['action']         = 'ch_post_photo'
    try:
        await q.message.edit_text(
            "🖼 <b>Send Photo</b>\n\nSend me the photo you want to attach to this post.\n"
            "The caption will be taken from the text you already entered.\n\n"
            "Send /cancel to go back.",
            parse_mode='HTML')
    except BadRequest: pass


async def ch_post_clearphoto(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    channel_id = _cid(q.data)
    draft = context.user_data.get('post_draft', {})
    draft['photo_file_id'] = None
    context.user_data['post_draft'] = draft
    await q.answer("Photo cleared.", show_alert=False)
    await _show_post_compose(q.message, channel_id, context, edit=True)


async def ch_post_buttons_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    channel_id = _cid(q.data)
    context.user_data['awaiting_input'] = channel_id
    context.user_data['action']         = 'ch_post_buttons'
    try:
        await q.message.edit_text(
            "🔘 <b>Add Inline Buttons</b>\n\n"
            "Format: one button per line\n"
            "<code>Button Text - https://link</code>\n\n"
            "Example:\n"
            "<code>📢 Our Channel - https://t.me/mychannel\n"
            "💬 Support - https://t.me/support\n"
            "🌐 Website - https://example.com</code>\n\n"
            "Buttons appear 2 per row.\n\n"
            "✏️ Send your buttons now, or /cancel:",
            parse_mode='HTML')
    except BadRequest: pass


async def ch_post_schedule_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    channel_id = _cid(q.data)
    context.user_data['awaiting_input'] = channel_id
    context.user_data['action']         = 'ch_post_schedule'
    try:
        await q.message.edit_text(
            "⏰ <b>Schedule Post</b>\n\n"
            "Enter date and time in <b>UTC</b>:\n"
            "Format: <code>YYYY-MM-DD HH:MM</code>\n\n"
            "Example:\n"
            "<code>2025-12-25 09:00</code>\n\n"
            "✏️ Send the time now, or /cancel:",
            parse_mode='HTML')
    except BadRequest: pass


async def ch_post_preview(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Send a preview of the post to the admin's DM."""
    q = update.callback_query; await q.answer()
    channel_id = _cid(q.data)
    draft = context.user_data.get('post_draft', {})
    text  = draft.get('text') or ''
    photo = draft.get('photo_file_id')
    pm    = draft.get('parse_mode', 'HTML')
    btns_raw = draft.get('buttons_raw')

    if not text and not photo:
        await q.answer("❌ No content yet. Add text or photo first.", show_alert=True); return

    tg_pm = None if pm == 'Plain' else pm
    rm    = _parse_buttons_raw(btns_raw)

    try:
        if photo:
            await context.bot.send_photo(
                chat_id=q.from_user.id, photo=photo,
                caption=text or None, parse_mode=tg_pm, reply_markup=rm)
        else:
            await context.bot.send_message(
                chat_id=q.from_user.id, text=text,
                parse_mode=tg_pm, reply_markup=rm)
        await q.answer("Preview sent to your DM!", show_alert=True)
    except Exception as e:
        await q.answer(f"❌ Preview failed: {e}", show_alert=True)


async def ch_post_send_now(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Send the post immediately."""
    q = update.callback_query; await q.answer()
    channel_id = _cid(q.data)
    draft = context.user_data.get('post_draft', {})
    text  = draft.get('text') or ''
    photo = draft.get('photo_file_id')
    pm    = draft.get('parse_mode', 'HTML')
    btns_raw = draft.get('buttons_raw')

    if not text and not photo:
        await q.answer("❌ Nothing to send. Add text or photo first.", show_alert=True); return

    tg_pm = None if pm == 'Plain' else pm
    rm    = _parse_buttons_raw(btns_raw)

    try:
        if photo:
            await context.bot.send_photo(
                chat_id=channel_id, photo=photo,
                caption=text or None, parse_mode=tg_pm, reply_markup=rm)
        else:
            await context.bot.send_message(
                chat_id=channel_id, text=text,
                parse_mode=tg_pm, reply_markup=rm)
        context.user_data.pop('post_draft', None)
        try:
            await q.message.edit_text(
                "✅ <b>Post sent successfully!</b>",
                parse_mode='HTML',
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("🔙 Channel Settings", callback_data=f"ch_settings_{channel_id}")
                ]]))
        except BadRequest: pass
    except Exception as e:
        await q.answer(f"❌ Failed to send: {e}", show_alert=True)


async def ch_post_do_schedule(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Save scheduled post to DB."""
    q = update.callback_query; await q.answer()
    channel_id = _cid(q.data)
    draft = context.user_data.get('post_draft', {})
    text  = draft.get('text') or ''
    photo = draft.get('photo_file_id')
    pm    = draft.get('parse_mode', 'HTML')
    sched = draft.get('scheduled_at')
    btns_raw = draft.get('buttons_raw')

    if not text and not photo:
        await q.answer("❌ Nothing to schedule.", show_alert=True); return
    if not sched:
        await q.answer("❌ No schedule time set. Use ⏰ Schedule first.", show_alert=True); return

    # Build buttons_json
    btns_json = None
    if btns_raw:
        parsed = _parse_buttons_raw_to_list(btns_raw)
        if parsed:
            # 2 per row
            rows = []
            for i in range(0, len(parsed), 2):
                row = [{"text": parsed[i][0], "url": parsed[i][1]}]
                if i + 1 < len(parsed):
                    row.append({"text": parsed[i+1][0], "url": parsed[i+1][1]})
                rows.append(row)
            btns_json = json.dumps(rows)

    await save_scheduled_post(
        channel_id=channel_id, content=text, scheduled_at=sched,
        added_by=q.from_user.id, parse_mode=pm if pm != 'Plain' else '',
        buttons_json=btns_json, photo_file_id=photo)

    context.user_data.pop('post_draft', None)
    try:
        await q.message.edit_text(
            f"✅ <b>Post Scheduled!</b>\n\n⏰ Will be sent at: <code>{sched} UTC</code>",
            parse_mode='HTML',
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🔙 Channel Settings", callback_data=f"ch_settings_{channel_id}")
            ]]))
    except BadRequest: pass


def _parse_buttons_raw(btns_raw: str):
    """Parse buttons raw text into InlineKeyboardMarkup."""
    if not btns_raw:
        return None
    pairs = _parse_buttons_raw_to_list(btns_raw)
    if not pairs:
        return None
    kb = []
    for i in range(0, len(pairs), 2):
        row = [InlineKeyboardButton(pairs[i][0], url=pairs[i][1])]
        if i + 1 < len(pairs):
            row.append(InlineKeyboardButton(pairs[i+1][0], url=pairs[i+1][1]))
        kb.append(row)
    return InlineKeyboardMarkup(kb)


def _parse_buttons_raw_to_list(btns_raw: str):
    """Return list of (text, url) from raw input."""
    pairs = []
    for line in btns_raw.strip().splitlines():
        line = line.strip()
        if ' - ' in line:
            parts = line.split(' - ', 1)
            text  = parts[0].strip()
            url   = parts[1].strip()
            if text and url:
                pairs.append((text, url))
    return pairs


# ─────────────────────────────────────────────────────────────────────────────
# MY CHANNELS
# ─────────────────────────────────────────────────────────────────────────────
async def my_channels_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id      = update.effective_user.id
    channels     = await get_user_channels(user_id)
    bot_username = context.bot.username

    add_btn = InlineKeyboardButton(
        "➕ Add Bot to Channel",
        url=f"https://t.me/{bot_username}?startchannel=true"
            f"&admin=post_messages+edit_messages+delete_messages+invite_users"
    )

    if not channels:
        text = (
            "📢 <b>You have no registered channels yet.</b>\n\n"
            "<b>How to add your channel:</b>\n"
            "1. Click <b>\"➕ Add Bot to Channel\"</b> below\n"
            "2. Choose your channel and grant admin rights\n"
            "3. Give: <b>Invite Users</b> + <b>Manage Channel</b>\n"
            "4. Enable <b>Join Requests</b> in channel settings\n"
            "5. The channel is <b>automatically registered</b> — done!\n\n"
            "<i>Works with private and public channels.</i>"
        )
        kb = [
            [add_btn],
            [InlineKeyboardButton("❓ How it works", callback_data="how_to_add_channel")],
            [InlineKeyboardButton("🔙 Main Menu", callback_data="back_to_main")],
        ]
    else:
        text = "📢 <b>Your Channels:</b>\n\nSelect one to manage:"
        kb   = []
        for ch in channels:
            title = ch.get('channel_title','Unknown')
            kb.append([InlineKeyboardButton(f"📢 {title}", callback_data=f"ch_settings_{ch['channel_id']}")])
        kb.append([add_btn])
        kb.append([InlineKeyboardButton("🔙 Main Menu", callback_data="back_to_main")])

    rm = InlineKeyboardMarkup(kb)
    if update.callback_query:
        try:
            await update.callback_query.message.edit_text(text, parse_mode='HTML', reply_markup=rm)
        except BadRequest: pass
    else:
        await update.message.reply_html(text, reply_markup=rm)


# ─────────────────────────────────────────────────────────────────────────────
# MODERATION COMMANDS
# ─────────────────────────────────────────────────────────────────────────────
async def warn_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message; chat = message.chat
    if not await is_sender_admin(chat.id, message, context):
        await message.reply_text("⚠️ Admins only!"); return
    if not context.args or len(context.args) < 2:
        await message.reply_text("❌ Usage: /warn <username/ID> <reason>"); return
    target = context.args[0]; reason = " ".join(context.args[1:])
    target_user, target_username = None, None
    if message.reply_to_message and message.reply_to_message.from_user:
        target_user = message.reply_to_message.from_user; target_username = target_user.username
    else:
        try:
            raw = target.lstrip("@")
            cm  = await context.bot.get_chat_member(chat.id, int(raw) if raw.isdigit() else raw)
            target_user = cm.user; target_username = cm.user.username
        except Exception:
            await message.reply_text("❌ Could not find user."); return
    if not target_user:
        await message.reply_text("❌ User not found."); return
    warned_by = message.from_user.id if message.from_user else 0
    await add_warning(chat.id, target_user.id, warned_by, reason, target_username)
    warnings = await get_user_warnings(chat.id, target_user.id)
    warning_count = len(warnings)
    settings = await get_group_settings(chat.id)
    max_warnings = settings.get('max_warnings', 3) if settings else 3
    user_mention  = target_user.mention_html()
    admin_mention = "Anonymous Admin" if not message.from_user else message.from_user.mention_html()
    warn_msg = (f"⚠️ <b>WARNING #{warning_count}/{max_warnings}</b>\n"
                f"👤 {user_mention}\n🛡️ {admin_mention}\n📝 {reason}\n\nWarned by admin.")
    if warning_count >= max_warnings:
        mute_reason = await generate_mute_reason_with_gemini(warning_count, warnings, "Maximum warnings")
        until_date  = int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp())
        try:
            await context.bot.restrict_chat_member(
                chat.id, target_user.id,
                ChatPermissions(can_send_messages=False, can_send_photos=False,
                                can_send_videos=False, can_send_documents=False,
                                can_send_audios=False, can_send_voice_notes=False,
                                can_send_video_notes=False, can_send_polls=False),
                until_date=until_date)
            await add_mute(chat.id, target_user.id, warned_by, mute_reason, 60, target_username)
            kb = [[InlineKeyboardButton("🔊 Unmute", callback_data=f"unmute_user_{target_user.id}_{chat.id}")]]
            await message.reply_html(
                f"🔇 <b>AUTO-MUTED</b>\n👤 {user_mention}\n⏱ 1h\n📝 {mute_reason}\nReached {max_warnings} warnings.",
                reply_markup=InlineKeyboardMarkup(kb))
        except Exception as e:
            logger.error(f"Auto-mute: {e}")
    kb = [
        [InlineKeyboardButton("🚫 Ban",  callback_data=f"ban_from_warn_{target_user.id}_{chat.id}")],
        [InlineKeyboardButton("🔇 Mute", callback_data=f"mute_from_warn_{target_user.id}_{chat.id}")]
    ]
    await message.reply_html(warn_msg, reply_markup=InlineKeyboardMarkup(kb))


async def ban_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message; chat = message.chat
    if not await is_sender_admin(chat.id, message, context):
        await message.reply_text("⚠️ Admins only!"); return
    if not context.args:
        await message.reply_text("❌ Usage: /ban <username/ID> <reason>"); return
    target = context.args[0]; reason = " ".join(context.args[1:]) if len(context.args) > 1 else "No reason"
    target_user, target_username = None, None
    if message.reply_to_message and message.reply_to_message.from_user:
        target_user = message.reply_to_message.from_user; target_username = target_user.username
    else:
        try:
            raw = target.lstrip("@")
            cm  = await context.bot.get_chat_member(chat.id, int(raw) if raw.isdigit() else raw)
            target_user = cm.user; target_username = cm.user.username
        except Exception:
            await message.reply_text("❌ Could not find user."); return
    if not target_user: await message.reply_text("❌ User not found."); return
    if await get_active_ban(chat.id, target_user.id): await message.reply_text("❌ Already banned!"); return
    try:
        await context.bot.ban_chat_member(chat.id, target_user.id)
    except Exception as e:
        await message.reply_text(f"❌ Error: {e}"); return
    banned_by = message.from_user.id if message.from_user else 0
    await add_ban(chat.id, target_user.id, banned_by, reason, target_username)
    await log_moderation(chat.id, "ban", actor_id=banned_by, target_id=target_user.id, reason=reason)
    kb = [[InlineKeyboardButton("✅ Unban", callback_data=f"unban_user_{target_user.id}_{chat.id}")]]
    await message.reply_html(
        f"🚫 <b>BANNED</b>\n👤 {target_user.mention_html()}\n"
        f"🛡️ {'Anonymous Admin' if not message.from_user else message.from_user.mention_html()}\n📝 {reason}",
        reply_markup=InlineKeyboardMarkup(kb))


async def unban_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message; chat = message.chat
    if not await is_sender_admin(chat.id, message, context):
        await message.reply_text("⚠️ Admins only!"); return
    if not context.args: await message.reply_text("❌ Usage: /unban <username/ID>"); return
    target = context.args[0]; uid = None
    if target.startswith("@"):
        r = supabase.table('bans').select("*").eq('chat_id', chat.id).eq('username', target[1:]).eq('is_active', True).execute()
        if r.data: uid = r.data[0]['user_id']
    else:
        try: uid = int(target)
        except ValueError: pass
    if not uid or not await get_active_ban(chat.id, uid):
        await message.reply_text("❌ Not found or not banned!"); return
    try:
        await context.bot.unban_chat_member(chat.id, uid)
    except Exception as e:
        await message.reply_text(f"❌ Error: {e}"); return
    await unban_user_in_db(chat.id, uid)
    await message.reply_text("✅ User unbanned!")


async def mute_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message; chat = message.chat
    if not await is_sender_admin(chat.id, message, context):
        await message.reply_text("⚠️ Admins only!"); return
    if not context.args or len(context.args) < 2:
        await message.reply_text("❌ Usage: /mute <username/ID> <duration> <reason>\nDuration: 10m 1h 1d 1w"); return
    target = context.args[0]; duration_str = context.args[1]
    reason = " ".join(context.args[2:]) if len(context.args) > 2 else "No reason"
    duration_sec = security.parse_duration_seconds(duration_str, 0)
    if duration_sec == 0: await message.reply_text("❌ Invalid duration!"); return
    if duration_sec > 366*86400: await message.reply_text("❌ Max 366 days!"); return
    target_user, target_username = None, None
    if message.reply_to_message and message.reply_to_message.from_user:
        target_user = message.reply_to_message.from_user; target_username = target_user.username
    else:
        try:
            raw = target.lstrip("@")
            cm  = await context.bot.get_chat_member(chat.id, int(raw) if raw.isdigit() else raw)
            target_user = cm.user; target_username = cm.user.username
        except Exception:
            await message.reply_text("❌ Could not find user."); return
    if not target_user: await message.reply_text("❌ User not found."); return
    if await get_active_mute(chat.id, target_user.id): await message.reply_text("❌ Already muted!"); return
    until_date = int((datetime.now(timezone.utc) + timedelta(seconds=duration_sec)).timestamp())
    try:
        await context.bot.restrict_chat_member(
            chat.id, target_user.id,
            ChatPermissions(can_send_messages=False, can_send_photos=False,
                            can_send_videos=False, can_send_documents=False,
                            can_send_audios=False, can_send_voice_notes=False,
                            can_send_video_notes=False, can_send_polls=False),
            until_date=until_date)
    except Exception as e:
        await message.reply_text(f"❌ Error: {e}"); return
    muted_by = message.from_user.id if message.from_user else 0
    warnings = await get_user_warnings(chat.id, target_user.id)
    mute_reason = await generate_mute_reason_with_gemini(len(warnings), warnings, f"Manual: {reason}")
    await add_mute(chat.id, target_user.id, muted_by, mute_reason, duration_sec//60, target_username)
    await log_moderation(chat.id, "mute", actor_id=muted_by, target_id=target_user.id,
                         reason=reason, metadata={"seconds": duration_sec})
    if duration_sec >= 604800: d = duration_sec//604800; disp = f"{d}w"
    elif duration_sec >= 86400: d = duration_sec//86400; disp = f"{d}d"
    elif duration_sec >= 3600:  h = duration_sec//3600; m=(duration_sec%3600)//60; disp = f"{h}h{m}m" if m else f"{h}h"
    else: disp = f"{duration_sec//60}m"
    kb = [[InlineKeyboardButton("🔊 Unmute", callback_data=f"unmute_user_{target_user.id}_{chat.id}")]]
    await message.reply_html(
        f"🔇 <b>MUTED</b>\n👤 {target_user.mention_html()}\n"
        f"🛡️ {'Anonymous Admin' if not message.from_user else message.from_user.mention_html()}\n"
        f"⏱ {disp}\n📝 {mute_reason}",
        reply_markup=InlineKeyboardMarkup(kb))


async def unmute_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message; chat = message.chat
    if not await is_sender_admin(chat.id, message, context):
        await message.reply_text("⚠️ Admins only!"); return
    if not context.args: await message.reply_text("❌ Usage: /unmute <username/ID>"); return
    target = context.args[0]; uid = None
    if target.startswith("@"):
        r = supabase.table('mutes').select("*").eq('chat_id', chat.id).eq('username', target[1:]).eq('is_active', True).execute()
        if r.data: uid = r.data[0]['user_id']
    else:
        try: uid = int(target)
        except ValueError: pass
    if not uid or not await get_active_mute(chat.id, uid):
        await message.reply_text("❌ Not muted!"); return
    try:
        await context.bot.restrict_chat_member(
            chat.id, uid,
            ChatPermissions(can_send_messages=True, can_send_photos=True,
                            can_send_videos=True, can_send_documents=True,
                            can_send_audios=True, can_send_voice_notes=True,
                            can_send_video_notes=True, can_send_polls=True),
            until_date=0)
    except Exception as e:
        await message.reply_text(f"❌ Error: {e}"); return
    await unmute_user_in_db(chat.id, uid)
    try:
        m = await context.bot.get_chat_member(chat.id, uid)
        mention = f"@{m.user.username}" if m.user and m.user.username else m.user.mention_html() if m.user else f"User {uid}"
    except Exception:
        mention = f"User {uid}"
    await message.reply_html(f"✅ <b>Unmuted</b>\n\n{mention} can now send messages.")


async def report_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message; chat = message.chat
    if not context.args or len(context.args) < 2:
        await message.reply_text("❌ Usage: /report <username> <reason>"); return
    target = context.args[0]; reason = " ".join(context.args[1:])
    target_user, target_username = None, None
    if message.reply_to_message and message.reply_to_message.from_user:
        target_user = message.reply_to_message.from_user; target_username = target_user.username
    else:
        try:
            raw = target.lstrip("@")
            cm  = await context.bot.get_chat_member(chat.id, int(raw) if raw.isdigit() else raw)
            target_user = cm.user; target_username = cm.user.username
        except Exception:
            await message.reply_text("❌ Could not find user."); return
    if not target_user: await message.reply_text("❌ User not found."); return
    try:
        tm = await context.bot.get_chat_member(chat.id, target_user.id)
        if tm.status in [ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER]:
            await message.reply_text("❌ Cannot report an admin!"); return
    except Exception: pass
    await add_report(chat.id, message.from_user.id, target_user.id, reason,
                     message.from_user.username or message.from_user.first_name, target_username)
    await message.reply_text("✅ Report sent to admins!")
    admins = await get_chat_admins(chat.id, context)
    report_msg = (f"🚨 <b>REPORT</b>\n📱 {chat.title}\n"
                  f"👤 Reported: {target_user.mention_html()}\n"
                  f"📝 Reporter: {message.from_user.mention_html()}\n"
                  f"📋 Reason: {reason}\n"
                  f"⏰ {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}")
    for aid in admins:
        try: await context.bot.send_message(aid, report_msg, parse_mode='HTML')
        except Exception: pass


# ─────────────────────────────────────────────────────────────────────────────
# MODERATION CALLBACKS
# ─────────────────────────────────────────────────────────────────────────────
async def unban_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    parts = q.data.split("_"); user_id = int(parts[2]); chat_id = int(parts[3])
    ok, _, msg = await verify_callback_admin(chat_id, q, context)
    if not ok: await q.answer(msg, show_alert=True); return
    try:
        await context.bot.unban_chat_member(chat_id, user_id)
        await unban_user_in_db(chat_id, user_id)
        try:
            m = await context.bot.get_chat_member(chat_id, user_id)
            mention = f"@{m.user.username}" if m.user and m.user.username else f"User {user_id}"
        except Exception:
            mention = f"User {user_id}"
        try:
            await q.message.edit_text(f"✅ <b>Unbanned</b>\n\n{mention} can rejoin.", reply_markup=None, parse_mode='HTML')
        except BadRequest: pass
    except Exception as e:
        await q.answer(f"❌ Error: {e}", show_alert=True)


async def unmute_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    parts = q.data.split("_"); user_id = int(parts[2]); chat_id = int(parts[3])
    ok, _, msg = await verify_callback_admin(chat_id, q, context)
    if not ok: await q.answer(msg, show_alert=True); return
    try:
        await context.bot.restrict_chat_member(
            chat_id, user_id,
            ChatPermissions(can_send_messages=True, can_send_photos=True,
                            can_send_videos=True, can_send_documents=True,
                            can_send_audios=True, can_send_voice_notes=True,
                            can_send_video_notes=True, can_send_polls=True), until_date=0)
        await unmute_user_in_db(chat_id, user_id)
        try:
            m = await context.bot.get_chat_member(chat_id, user_id)
            mention = f"@{m.user.username}" if m.user and m.user.username else f"User {user_id}"
        except Exception:
            mention = f"User {user_id}"
        try:
            await q.message.edit_text(f"✅ <b>Unmuted</b>\n\n{mention} can send messages.", reply_markup=None, parse_mode='HTML')
        except BadRequest: pass
    except Exception as e:
        await q.answer(f"❌ Error: {e}", show_alert=True)


async def ban_from_warn_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    parts = q.data.split("_"); user_id = int(parts[3]); chat_id = int(parts[4])
    ok, clicker, msg = await verify_callback_admin(chat_id, q, context)
    if not ok: await q.answer(msg, show_alert=True); return
    try:
        await context.bot.ban_chat_member(chat_id, user_id)
        await add_ban(chat_id, user_id, clicker or 0, "Banned from warning")
        kb = [[InlineKeyboardButton("✅ Unban", callback_data=f"unban_user_{user_id}_{chat_id}")]]
        try:
            await q.message.edit_text(f"🚫 User {user_id} banned!", reply_markup=InlineKeyboardMarkup(kb))
        except BadRequest: pass
    except Exception as e:
        await q.answer(f"❌ Error: {e}", show_alert=True)


async def mute_from_warn_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    parts = q.data.split("_"); user_id = int(parts[3]); chat_id = int(parts[4])
    ok, clicker, msg = await verify_callback_admin(chat_id, q, context)
    if not ok: await q.answer(msg, show_alert=True); return
    try:
        until_date = int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp())
        await context.bot.restrict_chat_member(
            chat_id, user_id,
            ChatPermissions(can_send_messages=False, can_send_photos=False,
                            can_send_videos=False, can_send_documents=False,
                            can_send_audios=False, can_send_voice_notes=False,
                            can_send_video_notes=False, can_send_polls=False), until_date=until_date)
        warnings = await get_user_warnings(chat_id, user_id)
        mute_reason = await generate_mute_reason_with_gemini(len(warnings), warnings, "Muted from warning")
        await add_mute(chat_id, user_id, clicker or 0, mute_reason, 60)
        kb = [[InlineKeyboardButton("🔊 Unmute", callback_data=f"unmute_user_{user_id}_{chat_id}")]]
        try:
            await q.message.edit_text(f"🔇 Muted 1h!\nReason: {mute_reason}", reply_markup=InlineKeyboardMarkup(kb))
        except BadRequest: pass
    except Exception as e:
        await q.answer(f"❌ Error: {e}", show_alert=True)


# ─────────────────────────────────────────────────────────────────────────────
# 2026 SECURITY COMMANDS
# ─────────────────────────────────────────────────────────────────────────────
async def _require_admin(update, context, action="settings") -> bool:
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not message or not chat or not user:
        return False
    if await has_permission(chat.id, user.id, action, context):
        return True
    await message.reply_text("⚠️ Admins only.")
    return False


async def captcha_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if not await _require_admin(update, context, "security"):
        return
    settings = await get_group_settings(chat.id) or {}
    arg = (context.args[0].lower() if context.args else "status")
    if arg in ("on", "off"):
        await update_setting(chat.id, captcha_enabled=(arg == "on"))
        await update.effective_message.reply_text(
            f"🔐 CAPTCHA {'enabled' if arg == 'on' else 'disabled'}.", parse_mode='HTML')
    elif arg == "mode" and len(context.args) > 1:
        mode = context.args[1].lower()
        if mode not in ("button", "math", "text"):
            await update.effective_message.reply_text("Mode must be: button, math or text.")
            return
        await update_setting(chat.id, captcha_mode=mode)
        await update.effective_message.reply_text(f"🔐 CAPTCHA mode set to <b>{mode}</b>.", parse_mode='HTML')
    else:
        await update.effective_message.reply_html(
            f"🔐 <b>CAPTCHA</b>\nStatus: {'ON' if settings.get('captcha_enabled') else 'OFF'}\n"
            f"Mode: <b>{esc(settings.get('captcha_mode', 'button'))}</b>\n"
            f"Timeout: {settings.get('captcha_timeout', 120)}s\n\n"
            "Usage: <code>/captcha on</code> · <code>/captcha off</code> · "
            "<code>/captcha mode math</code>")


async def antiflood_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if not await _require_admin(update, context, "security"):
        return
    settings = await get_group_settings(chat.id) or {}
    args = context.args
    if args and args[0].lower() in ("on", "off"):
        await update_setting(chat.id, anti_flood_enabled=(args[0].lower() == "on"))
        await update.effective_message.reply_text(f"🌊 Anti-flood {args[0].lower()}.")
        return
    if len(args) >= 2 and args[0].isdigit() and args[1].isdigit():
        limit, window = int(args[0]), int(args[1])
        if not (3 <= limit <= 100 and 3 <= window <= 300):
            await update.effective_message.reply_text("Limit 3-100, window 3-300 seconds.")
            return
        data = {"flood_limit": limit, "flood_window": window, "anti_flood_enabled": True}
        if len(args) >= 3 and args[2].lower() in ("mute", "kick", "ban"):
            data["flood_action"] = args[2].lower()
        await update_setting(chat.id, **data)
        await update.effective_message.reply_text(
            f"🌊 Anti-flood: {limit} messages / {window}s → {data.get('flood_action', settings.get('flood_action', 'mute'))}.")
        return
    await update.effective_message.reply_html(
        f"🌊 <b>Anti-flood</b>\nStatus: {'ON' if settings.get('anti_flood_enabled') else 'OFF'}\n"
        f"Limit: {settings.get('flood_limit', 8)} / {settings.get('flood_window', 10)}s\n"
        f"Action: {esc(settings.get('flood_action', 'mute'))}\n\n"
        "Usage: <code>/antiflood on</code> · <code>/antiflood 8 10 mute</code>")


async def antiraid_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if not await _require_admin(update, context, "security"):
        return
    settings = await get_group_settings(chat.id) or {}
    args = context.args
    if args and args[0].lower() in ("on", "off"):
        await update_setting(chat.id, anti_raid_enabled=(args[0].lower() == "on"))
        await update.effective_message.reply_text(f"🚨 Anti-raid {args[0].lower()}.")
        return
    if len(args) >= 2 and args[0].isdigit() and args[1].isdigit():
        threshold, window = int(args[0]), int(args[1])
        if not (3 <= threshold <= 500 and 10 <= window <= 600):
            await update.effective_message.reply_text("Threshold 3-500, window 10-600 seconds.")
            return
        await update_setting(chat.id, raid_join_threshold=threshold,
                             raid_window=window, anti_raid_enabled=True)
        await update.effective_message.reply_text(
            f"🚨 Anti-raid: {threshold} joins / {window}s → lockdown.")
        return
    await update.effective_message.reply_html(
        f"🚨 <b>Anti-raid</b>\nStatus: {'ON' if settings.get('anti_raid_enabled') else 'OFF'}\n"
        f"Threshold: {settings.get('raid_join_threshold', 15)} joins / {settings.get('raid_window', 60)}s\n\n"
        "Usage: <code>/antiraid on</code> · <code>/antiraid 15 60</code>")


async def lockdown_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if not await _require_admin(update, context, "security"):
        return
    arg = context.args[0].lower() if context.args else "status"
    if arg in ("on", "off"):
        await update_setting(chat.id, lockdown=(arg == "on"))
        moderation.raid_tracker.reset(chat.id)
        await log_moderation(chat.id, f"lockdown_{arg}",
                             actor_id=update.effective_user.id)
        await update.effective_message.reply_html(
            f"🚨 <b>Lockdown {'ENABLED' if arg == 'on' else 'disabled'}</b>\n"
            + ("New joins are temporarily banned." if arg == 'on' else "Normal joins restored."))
        return
    settings = await get_group_settings(chat.id) or {}
    await update.effective_message.reply_html(
        f"🚨 Lockdown is <b>{'ON' if settings.get('lockdown') else 'OFF'}</b>.\n"
        f"Usage: <code>/lockdown on</code> or <code>/lockdown off</code>")


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if not await _require_admin(update, context, "members"):
        return
    settings = await get_group_settings(chat.id) or {}
    try:
        total = supabase.table('group_members').select("id", count='exact').eq('chat_id', chat.id).execute().count or 0
        banned = supabase.table('bans').select("id", count='exact').eq('chat_id', chat.id).eq('is_active', True).execute().count or 0
        warned = supabase.table('warnings').select("id", count='exact').eq('chat_id', chat.id).execute().count or 0
        top = supabase.table('group_members').select("username,first_name,message_count").eq('chat_id', chat.id).order("message_count", desc=True).limit(5).execute().data or []
    except Exception as e:
        await update.effective_message.reply_text(f"❌ Stats unavailable: {e}")
        return
    try:
        days = supabase.table('group_stats_daily').select("messages,joins,leaves,spam_deleted").eq('chat_id', chat.id).order("day", desc=True).limit(7).execute().data or []
    except Exception as e:
        # The daily aggregate table is optional: show the rest of the stats
        # instead of failing the whole command.
        logger.warning(f"group_stats_daily unavailable: {e}")
        days = []
    top_lines = "\n".join(
        f"{i}. {esc(m.get('username') or m.get('first_name') or m['user_id'])} — {m.get('message_count', 0)}"
        for i, m in enumerate(top, 1)) or "No data yet"
    week_msgs = sum(int(d.get('messages', 0)) for d in days)
    week_joins = sum(int(d.get('joins', 0)) for d in days)
    week_spam = sum(int(d.get('spam_deleted', 0)) for d in days)
    await update.effective_message.reply_html(
        f"📊 <b>Group statistics</b>\n\n"
        f"👥 Tracked members: <b>{total}</b>\n"
        f"🚫 Active bans: <b>{banned}</b>\n"
        f"⚠️ Warnings: <b>{warned}</b>\n"
        f"💬 Messages (7d): <b>{week_msgs}</b>\n"
        f"📈 Joins (7d): <b>{week_joins}</b>\n"
        f"🛡️ Spam removed (7d): <b>{week_spam}</b>\n\n"
        f"<b>Most active</b>\n{top_lines}")


async def rules_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    settings = await get_group_settings(chat.id) or {}
    rules = settings.get('rules_text')
    if not rules:
        rules = "No rules have been configured yet. Admins: use <code>/setrules</code>."
    await update.effective_message.reply_html(f"📋 <b>Rules — {esc(chat.title)}</b>\n\n{rules}")


async def setrules_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if not await _require_admin(update, context, "settings"):
        return
    text = update.effective_message.text or ""
    body = text.split(None, 1)[1].strip() if len(text.split(None, 1)) > 1 else ""
    if not body:
        await update.effective_message.reply_text("Usage: /setrules <rules text>")
        return
    await update_setting(chat.id, rules_text=body[:4000])
    await log_moderation(chat.id, "rules_updated", actor_id=update.effective_user.id)
    await update.effective_message.reply_text("✅ Rules updated. Members can read them with /rules.")


async def logchannel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if not await _require_admin(update, context, "logs"):
        return
    args = context.args
    if not args:
        settings = await get_group_settings(chat.id) or {}
        current = settings.get('log_channel_id')
        await update.effective_message.reply_html(
            f"📋 Log channel: <code>{current or 'not set'}</code>\n\n"
            "Usage: <code>/logchannel @mychannel</code> or <code>/logchannel -1001234567890</code> or <code>/logchannel off</code>")
        return
    if args[0].lower() in ("off", "none", "0"):
        await update_setting(chat.id, log_channel_id=None)
        await update.effective_message.reply_text("📋 Log channel disabled.")
        return
    try:
        target = args[0]
        target_id = int(target) if target.lstrip("-").isdigit() else target
        target_chat = await context.bot.get_chat(target_id)
        await update_setting(chat.id, log_channel_id=target_chat.id)
        await update.effective_message.reply_text(f"✅ Moderation logs will be sent to {target_chat.title}.")
    except Exception as e:
        await update.effective_message.reply_text(f"❌ Could not use that channel: {e}")


async def _domain_command(update, context, table, label, command):
    chat = update.effective_chat
    if not await _require_admin(update, context, "filters"):
        return
    args = context.args
    if not args:
        values = await get_domain_list(chat.id, table)
        body = "\n".join(f"• <code>{esc(v)}</code>" for v in sorted(values)) or "None"
        await update.effective_message.reply_html(
            f"🌐 <b>{label}</b>\n{body}\n\nUsage: <code>/{command} example.com</code> or <code>/{command} remove example.com</code>")
        return
    if args[0].lower() == "remove" and len(args) > 1:
        domain = security.normalize_domain(args[1])
        if not domain:
            await update.effective_message.reply_text("❌ Invalid domain.")
            return
        await remove_domain(chat.id, table, domain)
        _domain_cache.pop((chat.id, table), None)
        await update.effective_message.reply_text(f"✅ Removed {domain}.")
        return
    domain = security.normalize_domain(args[0])
    if not domain:
        await update.effective_message.reply_text("❌ Invalid domain.")
        return
    ok = await add_domain(chat.id, table, domain, update.effective_user.id)
    _domain_cache.pop((chat.id, table), None)
    await update.effective_message.reply_text(
        f"{'✅ Added' if ok else '❌ Could not add'} {domain}.")


async def blockdomain_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _domain_command(update, context, 'blocked_domains', 'Blocked domains', 'blockdomain')


async def trusteddomain_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _domain_command(update, context, 'trusted_domains', 'Trusted domains', 'trusteddomain')


async def ai_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if not await _require_admin(update, context, "security"):
        return
    if not GEMINI_API_KEY:
        await update.effective_message.reply_text(
            "ℹ️ AI moderation is unavailable: GEMINI_API_KEY is not configured on the server.")
        return
    settings = await get_group_settings(chat.id) or {}
    args = context.args
    if args and args[0].lower() in ("on", "off"):
        await update_setting(chat.id, ai_moderation_enabled=(args[0].lower() == "on"))
        await update.effective_message.reply_text(f"🤖 AI moderation {args[0].lower()}.")
        return
    await update.effective_message.reply_html(
        f"🤖 <b>AI moderation</b>\nStatus: {'ON' if settings.get('ai_moderation_enabled') else 'OFF'}\n"
        f"Confidence threshold: {settings.get('ai_confidence_threshold', 0.85)}\n\n"
        "AI flags suspicious messages; it only deletes at ≥95% confidence and "
        "otherwise asks admins to review. Usage: <code>/ai on</code> · <code>/ai off</code>")


async def ask_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Ask the moderation copilot. Answers are sent in full, across chunks."""
    message = update.effective_message
    chat = update.effective_chat
    if not await _require_admin(update, context, "security"):
        return
    question = " ".join(context.args or []).strip()
    if not question:
        await message.reply_html(
            "🤖 <b>Moderation copilot</b>\n\n"
            "Ask for a rule, announcement, warning text or a second opinion.\n"
            "Usage: <code>/ask Should I ban this giveaway message?</code>")
        return
    if not GEMINI_API_KEY:
        await message.reply_text(
            "ℹ️ AI is unavailable: GEMINI_API_KEY is not configured on the server.")
        return

    settings = await get_group_settings(chat.id) or {}
    facts = {
        "group": chat.title,
        "group_id": chat.id,
        "rules": (settings.get("rules_text") or "not set")[:1200],
        "captcha": "on" if settings.get("captcha_enabled") else "off",
        "anti_flood": "on" if settings.get("anti_flood_enabled") else "off",
        "anti_raid": "on" if settings.get("anti_raid_enabled") else "off",
        "max_warnings": settings.get("max_warnings", 3),
        "ai_review": "on" if settings.get("ai_moderation_enabled") else "off",
    }
    thinking = await message.reply_text("🤖 Thinking…")
    answer = await ai.answer(GEMINI_API_KEY, question, context=facts)
    try:
        await thinking.delete()
    except Exception:
        pass
    if not answer:
        await message.reply_text(
            "⚠️ The AI service did not answer. Check GEMINI_API_KEY and GEMINI_MODEL.")
        return
    chunks = await send_long_message(message, answer)
    await log_moderation(
        chat.id, "ai_assist",
        actor_id=update.effective_user.id if update.effective_user else 0,
        metadata={"question": question[:200], "chunks": chunks})


# ─────────────────────────────────────────────────────────────────────────────
# ADMIN KEYBOARD
# ─────────────────────────────────────────────────────────────────────────────
async def show_admin_keyboard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message; chat = message.chat
    if not await is_sender_admin(chat.id, message, context):
        await message.reply_text("⚠️ Admins only!"); return
    kb = [
        [InlineKeyboardButton("⚠️ Warn",    callback_data=f"cmd_warn_{chat.id}"),
         InlineKeyboardButton("🔇 Mute",    callback_data=f"cmd_mute_{chat.id}"),
         InlineKeyboardButton("🚫 Ban",     callback_data=f"cmd_ban_{chat.id}")],
        [InlineKeyboardButton("🔊 Unmute",  callback_data=f"cmd_unmute_{chat.id}"),
         InlineKeyboardButton("✅ Unban",   callback_data=f"cmd_unban_{chat.id}")],
        [InlineKeyboardButton("📋 Reports", callback_data=f"cmd_reports_{chat.id}"),
         InlineKeyboardButton("📢 Tag All", callback_data=f"cmd_tagall_{chat.id}")]
    ]
    await message.reply_html(
        "🛡️ <b>Admin Commands</b>\n\n⚠️ Warn · 🔇 Mute · 🚫 Ban\n🔊 Unmute · ✅ Unban",
        reply_markup=InlineKeyboardMarkup(kb))


async def admin_keyboard_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    parts = q.data.split("_")
    if len(parts) < 3: return
    command = parts[1]; chat_id = int(parts[2])
    ok, _, msg = await verify_callback_admin(chat_id, q, context)
    if not ok: await q.answer(msg, show_alert=True); return
    instructions = {
        "warn":    "/warn @user reason",
        "mute":    "/mute @user 1h reason",
        "ban":     "/ban @user reason",
        "unmute":  "/unmute @user",
        "unban":   "/unban <user_id>",
        "reports": "Reports are sent privately. Check your DMs.",
        "tagall":  "/tagall Your announcement",
    }
    try:
        await q.message.reply_html(f"<b>{command.title()} usage:</b>\n{instructions.get(command,'Unknown')}")
    except Exception as e:
        logger.error(f"admin_keyboard_cb: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# TAG ALL / NOTES / FORCE SUB / FILTER DELETED
# ─────────────────────────────────────────────────────────────────────────────
async def tag_all_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message; chat = msg.chat
    if not await is_sender_admin(chat.id, msg, context):
        await msg.reply_text("⚠️ Admins only."); return
    note_text = " ".join(context.args) if context.args else "Attention everyone!"
    members = await get_group_members(chat.id)
    if not members: await msg.reply_text("No members tracked yet."); return
    mentions = []
    for m in members:
        if m.get("username"):
            mentions.append(f'<a href="https://t.me/{m["username"]}">@{m["username"]}</a>')
        else:
            mentions.append(f'<a href="tg://user?id={m["user_id"]}">{m.get("first_name") or "User"}</a>')
    for idx, chunk in enumerate([mentions[i:i+30] for i in range(0, len(mentions), 30)]):
        text = (note_text + "\n\n" if idx == 0 else "") + " ".join(chunk)
        try: await chat.send_message(text, parse_mode="HTML"); await asyncio.sleep(0.5)
        except Exception as e: logger.error(f"tagall chunk {idx}: {e}")


async def note_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message; chat = msg.chat
    if not await is_sender_admin(chat.id, msg, context): await msg.reply_text("⚠️ Admins only."); return
    if not context.args or len(context.args) < 2: await msg.reply_text("Usage: /note <name> <content>"); return
    await add_note(chat.id, context.args[0].lower(), " ".join(context.args[1:]), msg.from_user.id if msg.from_user else 0)
    await msg.reply_html(f"📝 Note <b>{context.args[0]}</b> saved.")


async def get_note_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message; chat = msg.chat
    if not context.args: await msg.reply_text("Usage: /get <name>"); return
    note = await get_note(chat.id, context.args[0].lower())
    if note: await msg.reply_html(f"📝 <b>{context.args[0]}</b>\n\n{note['content']}")
    else: await msg.reply_text(f"❌ No note named '{context.args[0]}'.")


async def notes_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message; chat = msg.chat
    notes = await get_all_notes(chat.id)
    if notes:
        lines = "\n".join(f"- <code>{n['name']}</code>" for n in notes)
        await msg.reply_html(f"<b>Notes ({len(notes)}):</b>\n{lines}\n\nUse /get &lt;name&gt;")
    else: await msg.reply_text("No notes yet.")


async def delnote_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message; chat = msg.chat
    if not await is_sender_admin(chat.id, msg, context): await msg.reply_text("⚠️ Admins only."); return
    if not context.args: await msg.reply_text("Usage: /delnote <name>"); return
    await delete_note(chat.id, context.args[0].lower())
    await msg.reply_html(f"🗑 Note <b>{context.args[0]}</b> deleted.")


async def forcesub_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message; chat = msg.chat
    if not await is_sender_admin(chat.id, msg, context): await msg.reply_text("⚠️ Admins only."); return
    if not context.args:
        channels = await get_active_force_subs(chat.id)
        if not channels: await msg.reply_text("No force-subscribe channels.\nUsage: /forcesub @channel")
        else:
            lines = "\n".join(f"- {c['channel_title']} (@{c.get('channel_username') or c['channel_id']})" for c in channels)
            await msg.reply_html(f"<b>Force Subscribe Channels:</b>\n{lines}")
        return
    try:
        co = await context.bot.get_chat(context.args[0])
        bm = await context.bot.get_chat_member(co.id, context.bot.id)
        if bm.status not in [ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.MEMBER]:
            await msg.reply_text("I must be a member of that channel first."); return
        await add_force_sub(chat.id, co.id, co.title or context.args[0], co.username, msg.from_user.id if msg.from_user else 0)
        await msg.reply_html(f"✅ Force subscribe enabled for <b>{co.title}</b>.")
    except Exception as e:
        logger.error(f"forcesub: {e}"); await msg.reply_text("Could not access that channel.")


async def removeforcesub_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message; chat = msg.chat
    if not await is_sender_admin(chat.id, msg, context): await msg.reply_text("⚠️ Admins only."); return
    if not context.args: await msg.reply_text("Usage: /removeforcesub @channel"); return
    try:
        co = await context.bot.get_chat(context.args[0])
        await remove_force_sub(chat.id, co.id)
        await msg.reply_html(f"✅ Force subscribe removed for <b>{co.title}</b>.")
    except Exception as e: await msg.reply_text(f"❌ Failed: {e}")


async def filter_deleted_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message; chat = msg.chat
    if not await is_sender_admin(chat.id, msg, context): await msg.reply_text("⚠️ Admins only."); return
    members = await get_group_members(chat.id); removed = 0
    for m in members:
        try:
            cm = await context.bot.get_chat_member(chat.id, m["user_id"])
            if is_deleted_account(cm.user):
                try:
                    await context.bot.ban_chat_member(chat.id, cm.user.id)
                    await context.bot.unban_chat_member(chat.id, cm.user.id)
                except Exception: pass
                await remove_group_member(chat.id, cm.user.id); removed += 1
        except (Forbidden, BadRequest):
            await remove_group_member(chat.id, m["user_id"]); removed += 1
        except Exception: pass
    await msg.reply_html(f"✅ Done. Removed <b>{removed}</b> deleted/ghost accounts.")


async def setwelcome_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message; chat = msg.chat
    if not await is_sender_admin(chat.id, msg, context): await msg.reply_text("⚠️ Admins only."); return
    if not context.args:
        await msg.reply_html(
            "📝 <b>Set Welcome Message</b>\n\nUsage: /setwelcome Your message\n\n"
            "<b>Variables:</b> <code>{USER_NAME}</code> <code>{USER_ID}</code> "
            "<code>{CHAT_TITLE}</code> <code>{BOT_NAME}</code>\n"
            "<b>Buttons:</b> <code>[Text](https://link)</code>\n\n"
            "Example:\n"
            "<code>/setwelcome 👋 Welcome &lt;b&gt;{USER_NAME}&lt;/b&gt; to {CHAT_TITLE}!\n"
            "[📋 Rules](https://t.me/c/123/5)</code>"); return
    welcome_text = " ".join(context.args)
    await update_welcome_message(chat.id, welcome_text, 0)
    bot_name  = context.bot.username or "Bot"
    user_name = msg.from_user.first_name if msg.from_user else "Member"
    preview, buttons = parse_welcome_template(welcome_text, bot_name, user_name, msg.from_user.id if msg.from_user else 0, chat.title)
    rm = build_inline_keyboard(buttons)
    await msg.reply_html(f"✅ <b>Welcome message saved!</b>\n\n<b>Preview:</b>\n\n{preview}", reply_markup=rm)


async def clearwelcome_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message; chat = msg.chat
    if not await is_sender_admin(chat.id, msg, context): await msg.reply_text("⚠️ Admins only."); return
    await update_welcome_message(chat.id, None, 0)
    await msg.reply_text("✅ Welcome message cleared.")


# ─────────────────────────────────────────────────────────────────────────────
# FORCE SUB
# ─────────────────────────────────────────────────────────────────────────────
async def check_force_sub(chat_id, user_id, context) -> list:
    import time
    now = time.monotonic()
    cached = _force_sub_cache.get(chat_id)
    if cached and (now - cached[1]) < _FORCE_SUB_TTL:
        channels = cached[0]
    else:
        channels = await get_active_force_subs(chat_id)
        _force_sub_cache[chat_id] = (channels, now)
    if not channels: return []
    not_joined = []
    async def _check(fc):
        key = (chat_id, user_id, fc["channel_id"])
        cm  = _membership_cache.get(key)
        if cm and (now - cm[1]) < _MEMBERSHIP_TTL:
            is_mem = cm[0]
        else:
            try:
                m = await context.bot.get_chat_member(fc["channel_id"], user_id)
                is_mem = m.status not in [ChatMemberStatus.LEFT, ChatMemberStatus.BANNED]
            except Exception:
                is_mem = False
            _membership_cache[key] = (is_mem, now)
        if not is_mem: not_joined.append(fc)
    await asyncio.gather(*[_check(fc) for fc in channels])
    return not_joined


# ─────────────────────────────────────────────────────────────────────────────
# TOGGLE HELPERS
# ─────────────────────────────────────────────────────────────────────────────
async def _toggle(update, context, field):
    q = update.callback_query; await q.answer()
    cid = _cid(q.data)
    s   = await get_group_settings(cid) or {}
    nv  = not s.get(field, False)
    await update_setting(cid, **{field: nv})
    await q.answer(f"{field.replace('_',' ').title()}: {'ON' if nv else 'OFF'}", show_alert=True)
    q.data = f"group_settings_{cid}"
    await group_settings_handler(update, context)


async def toggle_sticker_handler(update, context):     await _toggle(update, context, "sticker_protect")
async def toggle_autoapprove_handler(update, context): await _toggle(update, context, "auto_approve")


# ─────────────────────────────────────────────────────────────────────────────
# /start — handles deep-link channel_{id} payload
# ─────────────────────────────────────────────────────────────────────────────
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user:
        return
    bot_username = context.bot.username or "GroupPilotBot"

    if context.args:
        payload = context.args[0]
        if payload.startswith("channel_"):
            try:
                channel_id = int(payload.split("_", 1)[1])
                settings   = await get_channel_settings(channel_id)
                if settings and not await is_user_onboarded(channel_id, user.id):
                    ch = await context.bot.get_chat(channel_id)
                    if await send_channel_welcome_dm(context.bot, user, channel_id, ch.title, settings):
                        await record_user_onboarded(channel_id, user.id)
                return
            except Exception as e:
                logger.error(f"Deep-link start: {e}")

    keyboard = [
        [
            InlineKeyboardButton("➕ Add to Group",
                url=f"https://t.me/{bot_username}?startgroup=true"),
            InlineKeyboardButton("📢 Add to Channel",
                url=f"https://t.me/{bot_username}?startchannel=true"
                    f"&admin=post_messages+edit_messages+delete_messages+invite_users"),
        ],
        [
            InlineKeyboardButton("📋 My Groups",   callback_data="my_groups"),
            InlineKeyboardButton("📢 My Channels", callback_data="my_channels"),
        ],
        [InlineKeyboardButton("❓ Help", callback_data="help")],
    ]
    welcome_text = (
        f"👋 Welcome {user.mention_html()}!\n\n"
        "<b>GroupPilot</b> — Group &amp; Channel Management\n\n"
        "<b>Group Features:</b>\n"
        "✅ Auto-delete banned words, links, promotions\n"
        "✅ Warn / Mute / Ban with inline buttons\n"
        "✅ Custom welcome messages with HTML &amp; buttons\n"
        "✅ Force-subscribe, sticker protect, notes, tag-all\n"
        "✅ Auto-delete join &amp; leave system messages\n\n"
        "<b>Channel Features:</b>\n"
        "✅ Auto-register when you add me as admin\n"
        "✅ Auto-approve join requests + private welcome DM\n"
        "✅ Full post creator — text/photo/buttons/schedule\n"
        "✅ HTML / Markdown / MarkdownV2 / Plain text modes\n"
        "✅ Analytics: daily &amp; weekly join tracking\n\n"
        "🚀 Click a button to get started!"
    )
    if update.message:
        await update.message.reply_html(welcome_text, reply_markup=InlineKeyboardMarkup(keyboard))
    elif update.callback_query:
        try:
            await update.callback_query.message.edit_text(
                welcome_text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="HTML")
        except BadRequest: pass


# ─────────────────────────────────────────────────────────────────────────────
# /help
# ─────────────────────────────────────────────────────────────────────────────
async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    help_text = (
        "<b>GroupPilot Commands</b>\n\n"
        "<b>Group Admin:</b>\n"
        "/warn @user reason — Warn (auto-mutes at limit)\n"
        "/mute @user dur reason — Mute (10m 1h 1d 1w)\n"
        "/unmute @user — Unmute\n"
        "/ban @user reason — Ban\n"
        "/unban @user — Unban\n"
        "/admin — Admin keyboard\n"
        "/setwelcome message — Set welcome + live preview\n"
        "/clearwelcome — Remove welcome\n"
        "/tagall [msg] — Mention all tracked members\n"
        "/note name text — Save note\n"
        "/get name — Read note\n"
        "/notes — List notes\n"
        "/delnote name — Delete note\n"
        "/forcesub @ch — Require subscription\n"
        "/removeforcesub @ch — Remove requirement\n"
        "/filterdeleted — Kick ghost accounts\n\n"
        "<b>Security:</b>\n"
        "/captcha on|off|mode math — New-member verification\n"
        "/antiflood on — Anti-flood protection\n"
        "/antiflood 8 10 mute — 8 msgs/10s → mute\n"
        "/antiraid on — Auto-lockdown on mass joins\n"
        "/lockdown on|off — Emergency join lockdown\n"
        "/blockdomain example.com — Block a domain\n"
        "/trusteddomain example.com — Allow a domain\n"
        "/ai on|off — Optional AI spam review\n"
        "/ask question — Ask the AI moderation copilot (full answers)\n"
        "/logchannel @channel — Moderation log channel\n"
        "/setrules text · /rules — Group rules\n"
        "/stats — Group analytics\n\n"
        "<b>Welcome Variables:</b>\n"
        "<code>{USER_NAME}</code> <code>{USER_ID}</code> "
        "<code>{CHAT_TITLE}</code> <code>{BOT_NAME}</code>\n"
        "Buttons: <code>[Text](https://link)</code>\n\n"
        "<b>Members:</b>\n"
        "/report @user reason — Report to admins\n\n"
        "<b>Channels (via buttons in My Channels):</b>\n"
        "• Add bot to channel via start link — auto-registers\n"
        "• Create post: text/photo/buttons/schedule\n"
        "• Parse modes: HTML, Markdown, MarkdownV2, Plain\n"
        "• Set welcome DM, analytics, auto-approve\n\n"
        "<b>Private:</b>\n"
        "/start — Main menu\n"
        "/mygroups — Manage groups\n"
        "/help — This message"
    )
    if update.message:
        await update.message.reply_html(help_text)
    elif update.callback_query:
        try:
            await update.callback_query.message.edit_text(help_text, parse_mode="HTML")
        except BadRequest: pass


# ─────────────────────────────────────────────────────────────────────────────
# MY GROUPS
# ─────────────────────────────────────────────────────────────────────────────
async def my_groups_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    groups  = await get_user_groups(user_id)
    bot_u   = context.bot.username or "GroupPilotBot"
    if not groups:
        text = "❌ You haven't added me to any groups yet!"
        kb   = [[InlineKeyboardButton("➕ Add to Group", url=f"https://t.me/{bot_u}?startgroup=true")],
                [InlineKeyboardButton("🔙 Back", callback_data="back_to_main")]]
    else:
        text = "📋 <b>Your Groups:</b>\n\nSelect a group:"
        kb   = [[InlineKeyboardButton(f"🔧 {g['chat_title']}", callback_data=f"group_settings_{g['chat_id']}")] for g in groups]
        kb.append([InlineKeyboardButton("🔙 Back", callback_data="back_to_main")])
    rm = InlineKeyboardMarkup(kb)
    if update.callback_query:
        try: await update.callback_query.message.edit_text(text, reply_markup=rm, parse_mode='HTML')
        except BadRequest as e:
            if "Message is not modified" not in str(e): logger.error(f"my_groups: {e}")
    else:
        await update.message.reply_html(text, reply_markup=rm)


# ─────────────────────────────────────────────────────────────────────────────
# GROUP SETTINGS  — uses _cid() everywhere — no more ValueError
# ─────────────────────────────────────────────────────────────────────────────
async def group_settings_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    chat_id  = _cid(q.data)
    settings = await get_group_settings(chat_id)
    if not settings:
        try: await q.message.edit_text("❌ Group not found!")
        except BadRequest: pass
        return
    banned_words = await get_banned_words(chat_id)
    bw_text = ", ".join(banned_words) if banned_words else "None"
    def yn(v): return "✅ ON" if v else "❌ OFF"
    wl = settings.get('max_word_count', 0); tv = settings.get('warning_timer', 30)
    wt = settings.get('welcome_timer', 0);  mw = settings.get('max_warnings', 3)
    text = (
        f"⚙️ <b>Group Settings</b>\n"
        f"📱 {settings['chat_title']}\n"
        f"👤 @{settings.get('added_by_username','N/A')}\n"
        f"👥 Members: {settings.get('member_count',0)}\n\n"
        f"🎉 Welcome: {yn(settings.get('welcome_message'))} (Del: {f'{wt}s' if wt else 'Never'})\n"
        f"🚫 Banned Words: {bw_text}\n"
        f"📝 Word Limit: {f'{wl} words' if wl else '❌ OFF'}\n"
        f"📨 Del Promotions: {yn(settings.get('delete_promotions'))}\n"
        f"🌐 Del Links: {yn(settings.get('delete_links'))}\n"
        f"⏱ Warn Timer: {f'{tv//60}m' if tv>=60 else f'{tv}s'}\n"
        f"⚠️ Max Warnings: {mw}\n"
        f"👋 Del Join/Leave Msgs: {yn(settings.get('delete_join_messages'))}\n"
        f"🎭 Sticker Protect: {yn(settings.get('sticker_protect'))}\n"
        f"✅ Auto Approve: {yn(settings.get('auto_approve'))}\n"
        f"📢 Force Sub: {("@" + settings["force_sub_channel"]) if settings.get("force_sub_channel") else "❌ Not Set"}\n"
    )
    keyboard = [
        [InlineKeyboardButton("🎉 Set Welcome Message",  callback_data=f"set_welcome_{chat_id}")],
        [InlineKeyboardButton("➕ Add Banned Word",       callback_data=f"add_word_{chat_id}"),
         InlineKeyboardButton("➖ Remove Word",           callback_data=f"remove_word_{chat_id}")],
        [InlineKeyboardButton("📝 Word Count Limit",      callback_data=f"set_word_limit_{chat_id}"),
         InlineKeyboardButton("⏱ Warning Timer",          callback_data=f"set_timer_{chat_id}")],
        [InlineKeyboardButton("📨 Toggle Promotions",     callback_data=f"toggle_promo_{chat_id}"),
         InlineKeyboardButton("🌐 Toggle Links",           callback_data=f"toggle_links_{chat_id}")],
        [InlineKeyboardButton("⚠️ Max Warnings",          callback_data=f"set_max_warnings_{chat_id}"),
         # FIXED: toggle_joindel_ has no ambiguous underscores — _cid() works perfectly
         InlineKeyboardButton("👋 Toggle Join/Leave Del", callback_data=f"toggle_joindel_{chat_id}")],
        [InlineKeyboardButton("🎭 Sticker Protect",       callback_data=f"toggle_sticker_{chat_id}"),
         InlineKeyboardButton("✅ Auto Approve",           callback_data=f"toggle_autoapprove_{chat_id}")],
        [InlineKeyboardButton("🔙 Back to Groups",        callback_data="my_groups")]
    ]
    try:
        await q.message.edit_text(text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode='HTML')
    except BadRequest as e:
        if "Message is not modified" not in str(e): logger.error(f"group_settings: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# SETTINGS INPUT HANDLERS (group)
# ─────────────────────────────────────────────────────────────────────────────
async def set_welcome_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    chat_id = _cid(q.data)
    context.user_data['awaiting_input'] = chat_id
    context.user_data['action']         = 'set_welcome'
    try:
        await q.message.edit_text(
            "🎉 <b>Set Group Welcome Message</b>\n\n"
            "<b>Variables:</b> <code>{USER_NAME}</code> <code>{USER_ID}</code> "
            "<code>{CHAT_TITLE}</code> <code>{BOT_NAME}</code>\n"
            "<b>Buttons:</b> <code>[Text](https://link)</code>\n"
            "<b>HTML tags:</b> &lt;b&gt; &lt;i&gt; &lt;code&gt;\n\n"
            "⏱ I'll ask for auto-delete timer after.\n✏️ Send message now:",
            parse_mode='HTML')
    except BadRequest: pass


async def add_word_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    chat_id = _cid(q.data)
    context.user_data['awaiting_input'] = chat_id
    context.user_data['action']         = 'add_word'
    try: await q.message.edit_text("✏️ Send the word to ban.\n\n/cancel to cancel.")
    except BadRequest: pass


async def remove_word_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    chat_id = _cid(q.data)
    bw = await get_banned_words(chat_id)
    if not bw: await q.answer("No banned words!", show_alert=True); return
    context.user_data['awaiting_input'] = chat_id
    context.user_data['action']         = 'remove_word'
    try: await q.message.edit_text(f"✏️ Banned words: {', '.join(bw)}\n\nSend word to remove.\n\n/cancel")
    except BadRequest: pass


async def set_timer_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    chat_id = _cid(q.data)
    context.user_data['awaiting_input'] = chat_id
    context.user_data['action']         = 'set_timer'
    try:
        await q.message.edit_text(
            "⏱ <b>Warning Timer</b>\nExamples: <code>5s</code> <code>1m</code> <code>30</code>\n\n✏️ Send duration:",
            parse_mode='HTML')
    except BadRequest: pass


async def set_word_limit_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    chat_id = _cid(q.data)
    context.user_data['awaiting_input'] = chat_id
    context.user_data['action']         = 'set_word_limit'
    try:
        await q.message.edit_text(
            "📝 <b>Max Word Count</b>\n<code>100</code> <code>35</code> <code>0</code> (unlimited)\n\n✏️ Send number:",
            parse_mode='HTML')
    except BadRequest: pass


async def set_max_warnings_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    chat_id = _cid(q.data)
    context.user_data['awaiting_input'] = chat_id
    context.user_data['action']         = 'set_max_warnings'
    try:
        await q.message.edit_text(
            "⚠️ <b>Max Warnings (3–31)</b>\nAuto-mutes at this number.\n\n✏️ Send number:",
            parse_mode='HTML')
    except BadRequest: pass


async def toggle_promo_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    chat_id = _cid(q.data)
    settings = await get_group_settings(chat_id)
    new_val  = not settings.get('delete_promotions', False)
    await update_promotion_setting(chat_id, new_val)
    await q.answer(f"Promotion deletion {'enabled' if new_val else 'disabled'}!", show_alert=True)
    q.data = f"group_settings_{chat_id}"; await group_settings_handler(update, context)


async def toggle_links_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    chat_id = _cid(q.data)
    settings = await get_group_settings(chat_id)
    new_val  = not settings.get('delete_links', False)
    await update_link_setting(chat_id, new_val)
    await q.answer(f"Link deletion {'enabled' if new_val else 'disabled'}!", show_alert=True)
    q.data = f"group_settings_{chat_id}"; await group_settings_handler(update, context)


async def toggle_join_delete_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles toggle_joindel_{chat_id}. Deletes BOTH join AND leave service messages."""
    q = update.callback_query; await q.answer()
    chat_id  = _cid(q.data)
    settings = await get_group_settings(chat_id)
    new_val  = not settings.get('delete_join_messages', False)
    await update_delete_join_messages(chat_id, new_val)
    await q.answer(f"Join/Leave message deletion {'enabled' if new_val else 'disabled'}!", show_alert=True)
    q.data = f"group_settings_{chat_id}"; await group_settings_handler(update, context)


# ─────────────────────────────────────────────────────────────────────────────
# PRIVATE CHAT TEXT INPUT HANDLER
# ─────────────────────────────────────────────────────────────────────────────
async def handle_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Only process text input when we're awaiting something.
    # Photo input is handled separately by handle_photo_input.
    if 'awaiting_input' not in context.user_data:
        return

    chat_id   = context.user_data['awaiting_input']
    action    = context.user_data['action']
    user_text = update.message.text.strip() if update.message.text else ""
    is_ch     = action.startswith('ch_')
    text      = None

    if action == 'set_welcome':
        context.user_data['welcome_message_html'] = user_text
        context.user_data['action']               = 'set_welcome_timer'
        await update.message.reply_html(
            "⏱ <b>Auto-Delete Timer</b>\nExamples: <code>0</code> <code>30</code> <code>1m</code>\n\n✏️ Send time:")
        return

    elif action == 'set_welcome_timer':
        welcome_html = context.user_data.get('welcome_message_html', '')
        match = re.match(r'^(\d+)\s*(s|m)?$', user_text.strip())
        if match:
            value = int(match.group(1)); unit = match.group(2)
            ts = value * 60 if unit == 'm' else value
            du = "minutes" if unit == 'm' else "seconds"
            await update_welcome_message(chat_id, welcome_html, ts)
            bot_name  = context.bot.username or "Bot"
            user_name = update.effective_user.first_name or "Member"
            preview, buttons = parse_welcome_template(welcome_html, bot_name, user_name, update.effective_user.id, "Your Group")
            rm = build_inline_keyboard(buttons)
            kb = [[InlineKeyboardButton("🔙 Back to Settings", callback_data=f"group_settings_{chat_id}")]]
            for k in ['awaiting_input','action','welcome_message_html']: context.user_data.pop(k, None)
            await update.message.reply_html(
                f"✅ Welcome saved! Auto-delete: <b>{value} {du}</b>\n\n<b>Preview:</b>\n\n{preview}",
                reply_markup=rm or InlineKeyboardMarkup(kb))
            return
        else:
            await update.message.reply_html("❌ Invalid. Use '0', '30', or '1m'"); return

    elif action == 'add_word':
        await add_banned_word(chat_id, user_text.lower(), update.effective_user.id)
        text = f"✅ Word '<b>{user_text.lower()}</b>' added!"

    elif action == 'remove_word':
        await remove_banned_word(chat_id, user_text.lower())
        text = f"✅ Word '<b>{user_text.lower()}</b>' removed!"

    elif action == 'set_timer':
        match = re.match(r'^(\d+)\s*(s|m)?$', user_text)
        if match:
            value = int(match.group(1)); unit = match.group(2)
            await update_warning_timer(chat_id, value * 60 if unit == 'm' else value)
            text = f"✅ Warning timer set to <b>{value} {'minutes' if unit=='m' else 'seconds'}</b>!"
        else:
            await update.message.reply_html("❌ Invalid. Use '10s' or '1m'"); return

    elif action == 'set_word_limit':
        if user_text.isdigit():
            limit = int(user_text); await update_word_limit(chat_id, limit)
            text = "✅ Word limit disabled." if limit == 0 else f"✅ Max words: <b>{limit}</b>!"
        else:
            await update.message.reply_html("❌ Send a number."); return

    elif action == 'set_max_warnings':
        if user_text.isdigit() and 3 <= int(user_text) <= 31:
            await update_max_warnings(chat_id, int(user_text))
            text = f"✅ Max warnings: <b>{user_text}</b>!"
        else:
            await update.message.reply_html("❌ Must be 3–31."); return

    elif action == 'ch_set_welcome':
        await upsert_channel_settings(chat_id, {"welcome_message": user_text})
        bot_name  = context.bot.username or "Bot"
        user_name = update.effective_user.first_name or "Member"
        preview, buttons = parse_welcome_template(user_text, bot_name, user_name, update.effective_user.id, "Your Channel")
        rm = build_inline_keyboard(buttons)
        kb = [[InlineKeyboardButton("🔙 Back", callback_data=f"ch_settings_{chat_id}")]]
        for k in ['awaiting_input','action']: context.user_data.pop(k, None)
        await update.message.reply_html(
            f"✅ Channel welcome DM saved!\n\n<b>Preview:</b>\n\n{preview}",
            reply_markup=rm or InlineKeyboardMarkup(kb))
        return

    elif action == 'ch_set_delay':
        if user_text.isdigit():
            await upsert_channel_settings(chat_id, {"approval_delay": int(user_text)})
            text = f"✅ Approval delay: <b>{user_text}s</b>!"
        else:
            await update.message.reply_html("❌ Send a number."); return

    elif action == 'ch_post_text':
        draft = context.user_data.get('post_draft', {}); draft['text'] = user_text
        context.user_data['post_draft'] = draft
        for k in ['awaiting_input','action']: context.user_data.pop(k, None)
        await update.message.reply_text("✅ Text saved!")
        await _show_post_compose(update.message, chat_id, context, edit=False)
        return

    elif action == 'ch_post_buttons':
        draft = context.user_data.get('post_draft', {}); draft['buttons_raw'] = user_text
        context.user_data['post_draft'] = draft
        parsed = _parse_buttons_raw_to_list(user_text)
        for k in ['awaiting_input','action']: context.user_data.pop(k, None)
        await update.message.reply_text(f"✅ {len(parsed)} button(s) saved!")
        await _show_post_compose(update.message, chat_id, context, edit=False)
        return

    elif action == 'ch_post_schedule':
        try:
            sdt = datetime.strptime(user_text, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
            if sdt <= datetime.now(timezone.utc):
                await update.message.reply_text("❌ Must be in the future!"); return
            draft = context.user_data.get('post_draft', {}); draft['scheduled_at'] = sdt.isoformat()
            context.user_data['post_draft'] = draft
            for k in ['awaiting_input','action']: context.user_data.pop(k, None)
            await update.message.reply_text(f"✅ Scheduled for {user_text} UTC")
            await _show_post_compose(update.message, chat_id, context, edit=False)
            return
        except ValueError:
            await update.message.reply_html("❌ Invalid format. Use <code>YYYY-MM-DD HH:MM</code>"); return

    for k in ['awaiting_input','action','welcome_message_html']: context.user_data.pop(k, None)

    if text:
        back_cb  = f"ch_settings_{chat_id}" if is_ch else f"group_settings_{chat_id}"
        back_lbl = "🔙 Back to Channel" if is_ch else "🔙 Back to Settings"
        await update.message.reply_html(text, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(back_lbl, callback_data=back_cb)]]))


async def handle_photo_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle photo messages in private chat for post creator."""
    if context.user_data.get('action') != 'ch_post_photo':
        return
    channel_id = context.user_data.get('awaiting_input')
    if not channel_id:
        return
    if not update.message.photo:
        return
    draft = context.user_data.get('post_draft', {})
    draft['photo_file_id'] = update.message.photo[-1].file_id
    # Also use caption as post text if text not yet set
    if not draft.get('text') and update.message.caption:
        draft['text'] = update.message.caption
    context.user_data['post_draft'] = draft
    for k in ['awaiting_input', 'action']:
        context.user_data.pop(k, None)
    await update.message.reply_text("✅ Photo saved!")
    await _show_post_compose(update.message, channel_id, context, edit=False)


async def cancel_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    for k in ['awaiting_input','action','welcome_message_html','post_draft']:
        context.user_data.pop(k, None)
    await update.message.reply_text("✅ Operation cancelled.")


# ─────────────────────────────────────────────────────────────────────────────
# GROUP WELCOME SENDER
# ─────────────────────────────────────────────────────────────────────────────
async def send_welcome_message(chat, new_member, context, settings: dict):
    try:
        if settings and settings.get('welcome_message'):
            welcome_html = settings['welcome_message']
            bot_name  = context.bot.username or "Bot"
            user_name = new_member.first_name or new_member.username or "Member"
            msg_text, buttons = parse_welcome_template(welcome_html, bot_name, user_name, new_member.id, chat.title)
            user_lang = getattr(new_member, 'language_code', None) or 'en'
            if user_lang != 'en' and GEMINI_API_KEY:
                try:
                    texts  = [msg_text] + [b[0] for b in buttons]
                    joined = "\n---\n".join(texts)
                    prompt = (f"Translate to {user_lang}, preserving HTML tags, emojis and every line. "
                              f"Return every section in the same order, separated by ---. "
                              f"Do not shorten or omit anything:\n{joined}")
                    translated = await ai.generate(
                        GEMINI_API_KEY, prompt, system=None,
                        max_output_tokens=1200, timeout=15, continuation_rounds=1)
                    if translated:
                        parts = translated.split("\n---\n")
                        if len(parts) == len(texts):
                            msg_text = parts[0]
                            buttons  = [(parts[i+1], buttons[i][1]) for i in range(len(buttons))]
                except Exception as e:
                    logger.error(f"Translation: {e}")
            rm = build_inline_keyboard(buttons)
            try:
                wm = await chat.send_message(msg_text, reply_markup=rm, parse_mode='HTML')
                wt = settings.get('welcome_timer', 0)
                if wt > 0: await schedule_message_deletion(chat.id, wm.message_id, wt)
            except BadRequest as e:
                logger.error(f"Welcome send: {e}")
                try: await chat.send_message(f"👋 Welcome {new_member.mention_html()} to {chat.title}!", parse_mode='HTML')
                except Exception: pass
        else:
            try: await chat.send_message(f"👋 Welcome {new_member.mention_html()} to {chat.title}!", parse_mode='HTML')
            except Exception as e: logger.error(f"Default welcome: {e}")
    except Exception as e:
        logger.error(f"send_welcome_message: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# BOT ADDED TO GROUP / CHANNEL  (MY_CHAT_MEMBER)
# ─────────────────────────────────────────────────────────────────────────────
async def track_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    mcm  = update.my_chat_member
    chat = mcm.chat
    new_m = mcm.new_chat_member
    old_m = mcm.old_chat_member

    # ── CHANNEL: bot made admin → auto-register ──────────────────────────────
    if chat.type == ChatType.CHANNEL:
        if new_m.status == ChatMemberStatus.ADMINISTRATOR:
            await _register_channel(context.bot, chat, mcm.from_user)
        return

    # ── GROUP ────────────────────────────────────────────────────────────────
    if chat.type not in [ChatType.GROUP, ChatType.SUPERGROUP]:
        return

    if old_m.status == ChatMemberStatus.LEFT and new_m.status != ChatMemberStatus.LEFT:
        added_by = mcm.from_user
        try:
            member = await chat.get_member(added_by.id)
            if member.status not in [ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER]:
                await chat.send_message("⚠️ Only group admins can add me!")
                await chat.leave(); return
        except Exception as e:
            logger.error(f"track_chat_member admin check: {e}")
            await chat.leave(); return
        try:
            bm = await chat.get_member(context.bot.id)
            bot_is_admin = bm.status == ChatMemberStatus.ADMINISTRATOR
        except Exception:
            bot_is_admin = False
        if not bot_is_admin:
            await chat.send_message("⚠️ Please make me admin with 'Delete Messages' permission!")
            await chat.leave(); return
        username      = added_by.username or f"user_{added_by.id}"
        chat_username = getattr(chat, 'username', None)
        await add_group_to_db(chat.id, chat.title, added_by.id, username, bot_is_admin, chat_username)
        await chat.send_message(
            f"🎉 <b>Thank you for adding me!</b>\n\n"
            f"✅ Protecting this group!\n👤 Added by: @{username}\n\n"
            f"<b>Admin Commands:</b>\n"
            f"/warn /mute /ban /unmute /unban /admin\n"
            f"/setwelcome — Set welcome message\n"
            f"/note /get /notes — Notes system\n"
            f"/tagall — Tag all members\n\n"
            f"<b>Members:</b>\n/report — Report a user\n\n"
            f"⚙️ Full settings → private chat → My Groups",
            parse_mode='HTML')


# ─────────────────────────────────────────────────────────────────────────────
# USER JOINS / LEAVES GROUP  (CHAT_MEMBER)
# Handles: welcome, force-sub, join/leave message deletion
# ─────────────────────────────────────────────────────────────────────────────
async def user_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cmu  = update.chat_member
    if not cmu: return
    chat  = cmu.chat
    if chat.type not in [ChatType.GROUP, ChatType.SUPERGROUP]: return
    new_m = cmu.new_chat_member
    old_m = cmu.old_chat_member
    user  = new_m.user

    if old_m.status in [ChatMemberStatus.LEFT, ChatMemberStatus.BANNED] and new_m.status == ChatMemberStatus.MEMBER:
        logger.info(f"New member {user.id} joined {chat.id}")
        settings = await get_group_settings(chat.id)
        await upsert_user(user.id, user.username, user.first_name, getattr(user, 'last_name', None))
        await upsert_group_member(chat.id, user.id, user.username, user.first_name)
        await increment_member_count(chat.id)
        # Clear membership cache for this user
        for k in [k for k in _membership_cache if k[0] == chat.id and k[1] == user.id]:
            del _membership_cache[k]
        await bump_daily_stat(chat.id, joins=1)

        # ── Lockdown / anti-raid / CAPTCHA gate ───────────────────────────────
        if settings:
            if settings.get('lockdown'):
                try:
                    await context.bot.ban_chat_member(
                        chat.id, user.id, until_date=int(time.time()) + 3600)
                except Exception as e:
                    logger.error(f"lockdown kick: {e}")
                await log_moderation(chat.id, "lockdown_blocked", target_id=user.id)
                return

            if settings.get('anti_raid_enabled'):
                window = int(settings.get('raid_window', 60) or 60)
                threshold = int(settings.get('raid_join_threshold', 15) or 15)
                joins = moderation.raid_tracker.record(chat.id, window)
                if joins >= threshold:
                    action = settings.get('raid_action', 'lockdown')
                    await log_moderation(
                        chat.id, "anti_raid_activated", target_id=user.id,
                        reason=f"{joins} joins in {window}s",
                        metadata={"threshold": threshold, "window": window,
                                  "action": action})
                    await alert_admins(
                        chat,
                        f"🚨 <b>Anti-raid threshold reached</b>\n{joins} users joined in {window}s.\n"
                        + ("Lockdown is ON: new joins are temporarily banned.\n"
                           "An admin can disable it with /lockdown off."
                           if action == "lockdown" else
                           "Notify-only mode: no automatic restriction applied."))
                    if action == "lockdown":
                        await update_setting(chat.id, lockdown=True)
                        try:
                            await context.bot.ban_chat_member(
                                chat.id, user.id, until_date=int(time.time()) + 3600)
                        except Exception:
                            pass
                        return

            if settings.get('captcha_enabled'):
                if await start_captcha(chat, user, context, settings):
                    return

        if settings and settings.get('auto_approve', False):
            try:
                await context.bot.approve_chat_join_request(chat.id, user.id)
                await update_join_request_status(chat.id, user.id, 'approved', context.bot.id)
            except Exception: pass
        # Force-sub check
        is_subscribed, missing = await check_user_force_sub(chat.id, user.id, context)
        if not is_subscribed and missing:
            timer = settings.get('force_sub_message_timer', 60) if settings else 60
            channel_links = "\n".join([
                (f"• <a href='https://t.me/{fs['channel_username']}'>{fs['channel_title'] or fs['channel_username']}</a>"
                 if fs.get("channel_username") else f"• {fs.get('channel_title','Channel')}")
                for fs in missing])
            force_msg = await chat.send_message(
                f"👋 Welcome {user.mention_html()}!\n\n"
                f"⚠️ Please subscribe to join this group:\n{channel_links}",
                parse_mode='HTML')
            if timer > 0:
                await schedule_message_deletion(chat.id, force_msg.message_id, timer)
            return
        await send_welcome_message(chat, user, context, settings)

    elif new_m.status in [ChatMemberStatus.LEFT, ChatMemberStatus.BANNED]:
        logger.info(f"Member {user.id} left/banned from {chat.id}")
        await remove_group_member(chat.id, user.id)
        await decrement_member_count(chat.id)
        await bump_daily_stat(chat.id, leaves=1)
        for k in [k for k in _membership_cache if k[0] == chat.id and k[1] == user.id]:
            del _membership_cache[k]


# ─────────────────────────────────────────────────────────────────────────────
# DELETE JOIN / LEAVE SERVICE MESSAGES
# Telegram sends service messages like "X joined the group" or "X left the group"
# We intercept them here when delete_join_messages is ON.
# ─────────────────────────────────────────────────────────────────────────────
async def handle_service_messages(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Delete join/leave service messages when the setting is enabled."""
    message = update.message
    if not message: return
    chat = message.chat
    if chat.type not in [ChatType.GROUP, ChatType.SUPERGROUP]: return

    is_service = bool(
        message.new_chat_members or
        message.left_chat_member or
        message.new_chat_title or
        message.new_chat_photo or
        message.delete_chat_photo or
        message.group_chat_created or
        message.supergroup_chat_created or
        message.channel_chat_created or
        message.migrate_to_chat_id or
        message.pinned_message
    )
    if not is_service: return

    # Only delete join/leave specifically when setting is ON
    if not (message.new_chat_members or message.left_chat_member):
        return

    settings = await get_group_settings(chat.id)
    if not settings: return
    if not settings.get('delete_join_messages', False): return

    try:
        await message.delete()
    except Exception as e:
        logger.debug(f"handle_service_messages delete: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# CAPTCHA / ANTI-RAID / FLOOD ENFORCEMENT
# ─────────────────────────────────────────────────────────────────────────────
MUTED_PERMISSIONS = ChatPermissions(
    can_send_messages=False, can_send_photos=False, can_send_videos=False,
    can_send_documents=False, can_send_audios=False, can_send_voice_notes=False,
    can_send_video_notes=False, can_send_polls=False)

FULL_PERMISSIONS = ChatPermissions(
    can_send_messages=True, can_send_photos=True, can_send_videos=True,
    can_send_documents=True, can_send_audios=True, can_send_voice_notes=True,
    can_send_video_notes=True, can_send_polls=True)

# Typed-code verification must let the member actually type the code; all media
# stays blocked and every message they send is consumed by the verifier.
TEXT_ONLY_PERMISSIONS = ChatPermissions(
    can_send_messages=True, can_send_photos=False, can_send_videos=False,
    can_send_documents=False, can_send_audios=False, can_send_voice_notes=False,
    can_send_video_notes=False, can_send_polls=False)


async def restrict_member(chat_id, user_id, seconds: int = 0, permissions=None):
    until = int(time.time()) + seconds if seconds and seconds > 0 else 0
    await ptb_application.bot.restrict_chat_member(
        chat_id, user_id, permissions or MUTED_PERMISSIONS, until_date=until)


async def restore_member(chat_id, user_id):
    await ptb_application.bot.restrict_chat_member(
        chat_id, user_id, FULL_PERMISSIONS, until_date=0)


async def alert_admins(chat, text: str):
    """Best-effort alert to group admins via DM plus the chat itself."""
    try:
        await chat.send_message(text, parse_mode='HTML')
    except Exception as e:
        logger.debug(f"alert chat: {e}")
    try:
        admins = await ptb_application.bot.get_chat_administrators(chat.id)
        for admin in admins:
            admin_id = admin.user.id
            if admin_id == chat.id:
                continue
            try:
                await ptb_application.bot.send_message(admin_id, text, parse_mode='HTML')
            except Exception:
                pass
    except Exception:
        pass


def _captcha_challenge(chat_id: int, user_id: int, mode: str):
    """Return (question, answer, keyboard)."""
    if mode == "math":
        a, b = 3 + (user_id % 7), 2 + (user_id % 5)
        answer = str(a + b)
        options = {answer, str(a + b + 1), str(max(1, a + b - 1)), str(a + b + 3)}
        buttons = [InlineKeyboardButton(str(o), callback_data=f"cp_{chat_id}_{user_id}_{o}")
                   for o in sorted(options, key=int)]
        rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        return f"🧮 Solve to verify: <b>{a} + {b} = ?</b>", answer, InlineKeyboardMarkup(rows)
    if mode == "text":
        code = hashlib.sha256(f"{chat_id}:{user_id}".encode()).hexdigest()[:6].upper()
        return (f"🔐 Type this code in the group to verify: <code>{code}</code>"), code, None
    return ("🔐 Tap the button below to prove you are human.", "ok",
            InlineKeyboardMarkup([[InlineKeyboardButton(
                "✅ I'm human", callback_data=f"cp_{chat_id}_{user_id}_ok")]]))


async def start_captcha(chat, user, context, settings):
    """Mute the new member and send a challenge. Returns True if started."""
    mode = settings.get('captcha_mode', 'button')
    timeout = int(settings.get('captcha_timeout', 120) or 120)
    try:
        # Text mode needs send permission, otherwise the member is muted and can
        # never type the code. Media stays blocked; bad text is deleted.
        if mode == 'text':
            await restrict_member(
                chat.id, user.id, permissions=TEXT_ONLY_PERMISSIONS)
        else:
            await restrict_member(chat.id, user.id)
    except Exception as e:
        logger.error(f"captcha restrict: {e}")
        return False
    question, answer, kb = _captcha_challenge(chat.id, user.id, mode)
    try:
        msg = await chat.send_message(
            f"👋 {user.mention_html()}, welcome to <b>{esc(chat.title)}</b>.\n\n"
            f"{question}\n\n<i>Verification expires in {timeout}s.</i>",
            parse_mode='HTML', reply_markup=kb)
        stored = await create_captcha(chat.id, user.id, answer, msg.message_id, timeout)
        if not stored:
            # Never leave a member muted in front of a challenge whose answer was
            # not saved; that is what produced "verification expired" on tap.
            try:
                await msg.delete()
            except Exception:
                pass
            try:
                await restore_member(chat.id, user.id)
            except Exception:
                pass
            await alert_admins(
                chat,
                "⚠️ <b>Verification unavailable</b>\n"
                f"Could not store the CAPTCHA session for user <code>{user.id}</code> "
                "(database table missing or unreachable). The member was unmuted so "
                "they are not trapped; run /run-migration or apply database/schema.sql.")
            return False
        await log_moderation(chat.id, "captcha_issued", target_id=user.id,
                             metadata={"mode": mode})
        return True
    except Exception as e:
        logger.error(f"captcha send: {e}")
        try:
            await restore_member(chat.id, user.id)
        except Exception:
            pass
        return False


async def captcha_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    parts = (q.data or "").split("_")
    if len(parts) != 4:
        await q.answer("This verification link is invalid.", show_alert=True)
        return
    chat_id = security.safe_int(parts[1], 0) or 0
    user_id = security.safe_int(parts[2], 0) or 0
    answer = parts[3]
    if q.from_user is None or q.from_user.id != user_id:
        await q.answer("This verification is not for you.", show_alert=True)
        return
    session = await get_captcha(chat_id, user_id)
    if not session:
        await q.answer(
            "No active verification was found for you. Ask an admin to re-issue it.",
            show_alert=True)
        return
    if session.get('status') == 'passed':
        await q.answer("You are already verified ✅", show_alert=True)
        return
    if session.get('status') != 'pending':
        await q.answer("This verification is no longer active.", show_alert=True)
        return
    if captcha_is_expired(session):
        await set_captcha_status(chat_id, user_id, "expired")
        await q.answer("Verification expired. Ask an admin to re-issue it.", show_alert=True)
        return
    if answer.lower() != str(session['answer']).lower():
        attempts = int(session.get('attempts', 0)) + 1
        try:
            supabase.table('captcha_sessions').update({"attempts": attempts}).eq('chat_id', chat_id).eq('user_id', user_id).execute()
        except Exception:
            pass
        if attempts >= 3:
            await set_captcha_status(chat_id, user_id, "failed")
            try:
                await context.bot.ban_chat_member(chat_id, user_id, until_date=int(time.time()) + 3600)
            except Exception:
                pass
            await log_moderation(chat_id, "captcha_failed", target_id=user_id,
                                 metadata={"attempts": attempts})
            await q.answer("Too many wrong answers. You were removed.", show_alert=True)
            try:
                await q.message.delete()
            except Exception:
                pass
        else:
            await q.answer(f"Wrong answer. {3 - attempts} attempt(s) left.", show_alert=True)
        return

    await set_captcha_status(chat_id, user_id, "passed")
    try:
        await restore_member(chat_id, user_id)
    except Exception as e:
        logger.error(f"captcha restore: {e}")
    await q.answer("✅ Verified! Welcome.", show_alert=True)
    try:
        await q.message.delete()
    except Exception:
        pass
    settings = await get_group_settings(chat_id)
    if settings:
        await send_welcome_message(q.message.chat, q.from_user, context, settings)
    await log_moderation(chat_id, "captcha_passed", target_id=user_id)
    await bump_daily_stat(chat_id, joins=0)


async def captcha_text_check(message, settings, context) -> bool:
    """Handle text-mode CAPTCHA. Returns True when the message was consumed."""
    if not settings.get('captcha_enabled') or settings.get('captcha_mode') != 'text':
        return False
    if not message.from_user or not message.text:
        return False
    session = await get_captcha(message.chat.id, message.from_user.id)
    if not session or session.get('status') != 'pending':
        return False
    if captcha_is_expired(session):
        await set_captcha_status(message.chat.id, message.from_user.id, "expired")
        return False
    try:
        await message.delete()
    except Exception:
        pass
    if message.text.strip().upper() == str(session['answer']).upper():
        await set_captcha_status(message.chat.id, message.from_user.id, "passed")
        try:
            await restore_member(message.chat.id, message.from_user.id)
        except Exception:
            pass
        await message.chat.send_message(
            f"✅ {message.from_user.mention_html()} verified. Welcome!", parse_mode='HTML')
        await send_welcome_message(message.chat, message.from_user, context, settings)
        await log_moderation(message.chat.id, "captcha_passed", target_id=message.from_user.id)
    else:
        attempts = int(session.get('attempts', 0)) + 1
        try:
            _db_retry("captcha_sessions", lambda: supabase.table('captcha_sessions')
                      .update({"attempts": attempts})
                      .eq('chat_id', message.chat.id)
                      .eq('user_id', message.from_user.id).execute())
        except Exception:
            pass
        if attempts >= 3:
            await set_captcha_status(message.chat.id, message.from_user.id, "failed")
            try:
                await context.bot.ban_chat_member(
                    message.chat.id, message.from_user.id,
                    until_date=int(time.time()) + 3600)
            except Exception:
                pass
            await log_moderation(message.chat.id, "captcha_failed",
                                 target_id=message.from_user.id,
                                 metadata={"attempts": attempts})
            await message.chat.send_message(
                f"❌ {message.from_user.mention_html()} used all verification attempts "
                "and was removed for one hour.", parse_mode='HTML')
        else:
            await message.chat.send_message(
                f"❌ {message.from_user.mention_html()} wrong code. "
                f"{3 - attempts} attempt(s) left.", parse_mode='HTML')
    return True


async def enforce_flood(chat, message, user, settings) -> bool:
    """Return True when the message was handled as flooding."""
    if not settings.get('anti_flood_enabled'):
        return False
    count, repeated = moderation.flood_tracker.hit(
        chat.id, user.id, message.text or message.caption or "",
        int(settings.get('flood_limit', 8) or 8),
        int(settings.get('flood_window', 10) or 10))
    limit = int(settings.get('flood_limit', 8) or 8)
    if count < limit and not repeated:
        return False
    try:
        await message.delete()
    except Exception:
        pass
    moderation.flood_tracker.clear(chat.id, user.id)
    action = settings.get('flood_action', 'mute')
    minutes = int(settings.get('flood_mute_minutes', 10) or 10)
    try:
        if action == 'ban':
            await ptb_application.bot.ban_chat_member(chat.id, user.id)
        elif action == 'kick':
            await ptb_application.bot.ban_chat_member(chat.id, user.id, until_date=int(time.time()) + 60)
        else:
            await restrict_member(chat.id, user.id, minutes * 60)
            await add_mute(chat.id, user.id, 0, "Anti-flood", minutes, user.username)
    except Exception as e:
        logger.error(f"flood action: {e}")
    await chat.send_message(
        f"🌊 <b>Anti-flood</b>\n{user.mention_html()} sent {count} messages in "
        f"{settings.get('flood_window', 10)}s. Action: <b>{esc(action)}</b>.",
        parse_mode='HTML')
    await log_moderation(chat.id, "anti_flood", target_id=user.id,
                         reason=f"{count} messages / {settings.get('flood_window', 10)}s",
                         metadata={"action": action})
    await bump_daily_stat(chat.id, spam=1)
    return True


# ─────────────────────────────────────────────────────────────────────────────
# MESSAGE CHECK (group moderation)
# ─────────────────────────────────────────────────────────────────────────────
async def send_warning_with_count(chat, user_id, username, reason, context, offense_type="general"):
    warnings     = await get_user_warnings(chat.id, user_id)
    settings     = await get_group_settings(chat.id)
    max_warnings = settings.get('max_warnings', 3) if settings else 3
    user_mention = f"@{username}" if username else f"User {user_id}"
    if offense_type == "banned_word":
        await chat.send_message(f"⚠️ {user_mention}, your message was hidden (banned word)."); return
    await add_warning(chat.id, user_id, 0, reason, username)
    await log_moderation(chat.id, "warning", target_id=user_id, reason=reason,
                         metadata={"source": offense_type})
    warning_count = len(warnings) + 1
    warn_msg = (f"⚠️ <b>WARNING #{warning_count}/{max_warnings}</b>\n"
                f"👤 {user_mention}\n📝 Reason: {reason}")
    if warning_count >= max_warnings:
        updated     = await get_user_warnings(chat.id, user_id)
        mute_reason = await generate_mute_reason_with_gemini(warning_count, updated, f"Max warnings: {offense_type}")
        until_date  = int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp())
        try:
            await context.bot.restrict_chat_member(
                chat.id, user_id,
                ChatPermissions(can_send_messages=False, can_send_photos=False,
                                can_send_videos=False, can_send_documents=False,
                                can_send_audios=False, can_send_voice_notes=False,
                                can_send_video_notes=False, can_send_polls=False),
                until_date=until_date)
            await add_mute(chat.id, user_id, 0, mute_reason, 60, username)
            kb = [[InlineKeyboardButton("🔊 Unmute", callback_data=f"unmute_user_{user_id}_{chat.id}")]]
            await chat.send_message(
                f"🔇 <b>AUTO-MUTED</b>\n👤 {user_mention}\n⏱ 1h\n📝 {mute_reason}\n"
                f"Reached {max_warnings} warnings.",
                reply_markup=InlineKeyboardMarkup(kb), parse_mode='HTML')
        except Exception as e:
            logger.error(f"Auto-mute: {e}")
    await chat.send_message(warn_msg, parse_mode='HTML')


def contains_link_in_caption(caption: str, caption_entities: list) -> bool:
    if not caption: return False
    if caption_entities:
        for e in caption_entities:
            if e.type in [MessageEntity.TEXT_LINK, MessageEntity.URL]: return True
    for p in [r'https?://\S+', r'www\.\S+', r't\.me/\S+']:
        if re.search(p, caption, re.IGNORECASE): return True
    return False


async def delete_group_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Keep group chats clean: remove bot commands once they are dispatched.

    Runs in handler group 1 — *after* the command handlers in group 0. Deleting
    in group -1 removed the message before the handler replied, so every reply
    failed with "message to reply not found" and commands looked broken. With
    the cleanup last, the reply lands and only the command message disappears.
    When the bot lacks Delete Messages rights the delete fails quietly.
    """
    message = getattr(update, "message", None)
    if not message or not message.text or not message.text.startswith("/"):
        return
    chat = message.chat
    if chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    settings = await get_group_settings(chat.id)
    if settings and settings.get("delete_commands", True) is False:
        return
    try:
        await message.delete()
    except Exception as e:
        logger.debug(f"command cleanup: {e}")


async def check_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    if not message: return
    chat = message.chat
    if chat.type not in [ChatType.GROUP, ChatType.SUPERGROUP]: return
    settings = await get_group_settings(chat.id)
    if not settings: return

    # ── Channel senders ──────────────────────────────────────────────────────
    # A channel that is not an administrator of this group may never post here.
    # This runs before the admin exemption because ``sender_chat`` alone is not
    # proof of an admin: it is attacker-influenceable update data.
    if is_channel_sender(message) and not await channel_sender_is_group_admin(message, chat, context):
        try:
            await message.delete()
        except Exception as e:
            logger.debug(f"channel sender delete: {e}")
        await log_moderation(chat.id, "channel_message_blocked",
                             target_id=sender_channel_id(message),
                             reason="channel is not a group admin")
        await bump_daily_stat(chat.id, spam=1)
        return

    # ── Forwards ─────────────────────────────────────────────────────────────
    # Block forwarded content from everyone, admins included. The linked
    # channel's automatic forwards are legitimate and stay. Bots cannot stop
    # members forwarding *out* of a group: that needs Telegram's native
    # "Restrict saving content" toggle in Group Info > Group Type.
    if (settings.get('block_forwards', True)
            and is_forwarded_message(message)
            and not getattr(message, "is_automatic_forward", False)):
        try:
            await message.delete()
        except Exception as e:
            logger.debug(f"forward delete: {e}")
        await log_moderation(
            chat.id, "forward_blocked",
            target_id=message.from_user.id if message.from_user else sender_channel_id(message),
            reason="forwarded message")
        await bump_daily_stat(chat.id, spam=1)
        return

    # Exempt check
    is_admin_or_exempt = False
    if message.sender_chat and message.sender_chat.id == chat.id:          is_admin_or_exempt = True
    elif message.from_user and message.from_user.id == ANONYMOUS_ADMIN_ID:  is_admin_or_exempt = True
    elif message.sender_chat and message.sender_chat.type == ChatType.CHANNEL: is_admin_or_exempt = True
    else:
        try:
            if message.from_user:
                m = await chat.get_member(message.from_user.id)
                if m.status in [ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER]:
                    is_admin_or_exempt = True
        except Exception: pass
    if is_admin_or_exempt: return
    if not message.from_user: return

    user     = message.from_user
    user_id  = user.id
    username = user.username or user.first_name or str(user_id)

    if is_deleted_account(user):
        try:
            await message.delete()
            await context.bot.ban_chat_member(chat.id, user_id)
            await context.bot.unban_chat_member(chat.id, user_id)
        except Exception: pass
        return

    # Text-mode CAPTCHA consumes the verification message before moderation.
    try:
        if await captcha_text_check(message, settings, context):
            return
    except Exception as e:
        logger.error(f"captcha_text_check: {e}")

    await upsert_user(user_id, user.username, user.first_name, getattr(user, 'last_name', None))
    await upsert_group_member(chat.id, user_id, user.username, user.first_name)

    # Unverified members may not chat until they solve the CAPTCHA.
    if settings.get('captcha_enabled'):
        session = await get_captcha(chat.id, user_id)
        if session and session.get('status') == 'pending':
            if settings.get('captcha_mode') != 'text':
                try:
                    await message.delete()
                except Exception:
                    pass
                try:
                    await chat.send_message(
                        f"🔐 {user.mention_html()} please complete verification above first.",
                        parse_mode='HTML')
                except Exception:
                    pass
            return

    # Anti-flood (sliding window, per user per group).
    if await enforce_flood(chat, message, user, settings):
        return

    # Force subscribe
    not_joined = await check_force_sub(chat.id, user_id, context)
    if not_joined:
        keyboard = []; channel_names = []
        for fc in not_joined:
            title = fc.get('channel_title') or fc.get('channel_username') or str(fc['channel_id'])
            channel_names.append(f"<b>{title}</b>")
            link = (f"https://t.me/{fc['channel_username']}" if fc.get('channel_username')
                    else f"https://t.me/c/{str(fc['channel_id']).replace('-100','')}")
            keyboard.append([InlineKeyboardButton(f"➕ Join {title}", url=link)])
        user_mention  = get_user_mention_html(user)
        channels_text = " and ".join(channel_names)
        warn_text = (f"⚠️ {user_mention}, you must join {channels_text} "
                     f"before sending messages here.\n\nJoin below, then send again.")
        timer = settings.get('force_sub_message_timer', 120)
        async def _del():
            try: await message.delete()
            except Exception: pass
        async def _warn():
            try:
                wm = await chat.send_message(warn_text, parse_mode="HTML",
                                              reply_markup=InlineKeyboardMarkup(keyboard))
                if timer > 0: await schedule_message_deletion(chat.id, wm.message_id, timer)
            except Exception as e: logger.error(f"Force sub warn: {e}")
        await asyncio.gather(_del(), _warn()); return

    # Sticker protect
    if settings.get('sticker_protect', False) and message.sticker:
        try:
            await message.delete(); wt = settings.get('warning_timer', 30)
            warn = await chat.send_message(f"⚠️ @{username}, stickers are not allowed here.")
            if wt > 0: await schedule_message_deletion(chat.id, warn.message_id, wt)
        except Exception as e: logger.error(f"Sticker protect: {e}")
        return

    # Photo caption link
    if settings.get('delete_links', False) and message.photo and message.caption:
        if contains_link_in_caption(message.caption, message.caption_entities):
            try:
                await message.delete()
                await send_warning_with_count(chat, user_id, username,
                                              "Links in photo captions not allowed", context, "photo_caption_link")
            except Exception as e: logger.error(f"Photo caption link: {e}")
            return

    msg_text = message.text or message.caption or ""
    entities = message.entities or message.caption_entities or []

    # ── Content locks ────────────────────────────────────────────────────────
    blocked_kind = None
    if settings.get('block_gifs') and message.animation:
        blocked_kind = "GIFs"
    elif settings.get('block_documents') and message.document:
        blocked_kind = "documents"
    elif settings.get('block_media') and (message.photo or message.video or
                                          message.video_note or message.audio):
        blocked_kind = "media"
    if blocked_kind:
        try:
            await message.delete()
            await log_moderation(chat.id, "content_blocked", target_id=user_id,
                                 metadata={"kind": blocked_kind}, reason=blocked_kind)
            await bump_daily_stat(chat.id, spam=1)
        except Exception as e:
            logger.error(f"content lock: {e}")
        return

    if not msg_text:
        return

    # ── Word count ───────────────────────────────────────────────────────────
    max_wc = settings.get('max_word_count', 0) or 0
    if max_wc > 0:
        wc = len(msg_text.split())
        if wc > max_wc:
            try:
                await message.delete()
                await send_warning_with_count(chat, user_id, username,
                                              f"Too long ({wc} words, max {max_wc})", context, "word_limit")
            except Exception as e: logger.error(f"Word count: {e}")
            return

    # ── Promotions (legacy toggle) ───────────────────────────────────────────
    if settings.get('delete_promotions', False):
        reason = None
        if is_forwarded_or_channel_message(message): reason = "forwarded or channel message"
        elif message.via_bot: reason = "sent via bot"
        elif message.from_user and message.from_user.is_bot: reason = "bot message"
        else:
            ep = (r'[\U0001F000-\U0001FFFF]|[\U00002600-\U000027BF]|[\U0001F600-\U0001F64F]'
                  r'|[\U0001F300-\U0001F5FF]|[\U0001F680-\U0001F6FF]|[\u200d\u2600-\u26FF\u2700-\u27BF]')
            ems = re.findall(ep, msg_text); tl = len(msg_text or "") or 1
            if len(ems) > 15 or (tl > 10 and len(ems)/tl > 0.4): reason = "too many emojis"
        if reason:
            try:
                await message.delete()
                await send_warning_with_count(chat, user_id, username,
                                              f"{reason} is not allowed", context, reason.replace(" ","_"))
            except Exception as e: logger.error(f"Promo: {e}")
            return

    # ── Domain policy + heuristics ───────────────────────────────────────────
    blocked_domains, trusted_domains = await get_domain_policy(chat.id)
    urls = security.extract_urls(msg_text)
    for entity in entities:
        if entity.type == MessageEntity.TEXT_LINK and getattr(entity, 'url', None):
            urls.append(entity.url)
        elif entity.type == MessageEntity.URL:
            urls.append(msg_text[entity.offset:entity.offset + entity.length])
    domains = [d for d in (security.domain_from_url(u) for u in urls) if d]

    if blocked_domains:
        hit = next((d for d in domains if d in blocked_domains or
                    any(d.endswith("." + b) for b in blocked_domains)), None)
        if hit:
            try:
                await message.delete()
                await send_warning_with_count(chat, user_id, username,
                                              f"Blocked domain: {hit}", context, "blocked_domain")
                await log_moderation(chat.id, "blocked_domain", target_id=user_id, reason=hit)
                await bump_daily_stat(chat.id, spam=1)
            except Exception as e:
                logger.error(f"blocked domain: {e}")
            return

    # Traditional link lock, with trusted-domain exemptions.
    if settings.get('delete_links', False) and urls:
        untrusted = [u for u in urls if (security.domain_from_url(u) or "") not in trusted_domains]
        if untrusted:
            try:
                await message.delete()
                await send_warning_with_count(chat, user_id, username,
                                              "Links are not allowed", context, "link")
                await bump_daily_stat(chat.id, spam=1)
            except Exception as e:
                logger.error(f"Link: {e}")
            return

    # ── Rule-based spam score ────────────────────────────────────────────────
    forwarded = is_forwarded_or_channel_message(message)
    score, reasons = moderation.score_spam(msg_text, trusted_domains, blocked_domains, forwarded)
    if score >= 0.75:
        try:
            await message.delete()
            await send_warning_with_count(chat, user_id, username,
                                          "suspected spam (" + "; ".join(reasons[:2]) + ")",
                                          context, "spam")
            await log_moderation(chat.id, "spam_deleted", target_id=user_id,
                                 reason="; ".join(reasons), metadata={"score": score})
            await bump_daily_stat(chat.id, spam=1)
        except Exception as e:
            logger.error(f"spam score: {e}")
        return
    if score >= 0.45:
        await log_moderation(chat.id, "spam_review", target_id=user_id,
                             reason="; ".join(reasons), metadata={"score": score})

    # ── Optional AI review (never auto-punishes on low confidence) ───────────
    if settings.get('ai_moderation_enabled') and GEMINI_API_KEY and (urls or score >= 0.3):
        verdict = await moderation.ai_classify(msg_text, GEMINI_API_KEY)
        if verdict and verdict['spam']:
            threshold = float(settings.get('ai_confidence_threshold', 0.85) or 0.85)
            if verdict['confidence'] >= max(threshold, 0.95):
                try:
                    await message.delete()
                    await send_warning_with_count(chat, user_id, username,
                                                  f"AI detected {verdict['category']}", context, "ai_spam")
                    await log_moderation(chat.id, "ai_spam_deleted", target_id=user_id,
                                         reason=verdict['reason'], metadata=verdict)
                    await bump_daily_stat(chat.id, spam=1)
                    return
                except Exception as e:
                    logger.error(f"AI delete: {e}")
            elif verdict['confidence'] >= threshold:
                await log_moderation(chat.id, "ai_spam_review", target_id=user_id,
                                     reason=verdict['reason'], metadata=verdict)
                await alert_admins(
                    chat, f"🤖 <b>AI review needed</b>\nUser: {user.mention_html()}\n"
                          f"Category: {esc(verdict['category'])}\nConfidence: {verdict['confidence']:.0%}\n"
                          f"<i>Not deleted automatically.</i>")

    # ── Automations (keyword replies) ────────────────────────────────────────
    if len(msg_text) <= 300:
        try:
            automation = await get_enabled_automation(chat.id, msg_text.strip().lower())
            if automation:
                reply_text, reply_buttons = parse_welcome_template(
                    automation.get('response') or '', context.bot.username or 'Bot',
                    user.first_name or 'Member', user_id, chat.title)
                await message.reply_html(
                    reply_text, reply_markup=build_inline_keyboard(reply_buttons) if reply_buttons else None)
        except Exception as e:
            logger.error(f"automation: {e}")

    # ── Banned words ─────────────────────────────────────────────────────────
    banned_words = await get_banned_words(chat.id)
    if banned_words:
        msg_lower = msg_text.lower()
        for word in banned_words:
            if re.search(r'\b' + re.escape(word) + r'\b', msg_lower):
                try:
                    await message.delete()
                    await send_warning_with_count(chat, user_id, username, "banned word", context, "banned_word")
                    await log_moderation(chat.id, "banned_word", target_id=user_id, reason=word)
                    await bump_daily_stat(chat.id, spam=1)
                except Exception as e: logger.error(f"Banned word: {e}")
                return


# ─────────────────────────────────────────────────────────────────────────────
# CALLBACK ROUTER
# ─────────────────────────────────────────────────────────────────────────────
async def _route_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q    = update.callback_query
    data = q.data

    if   data == "my_groups":                      await my_groups_handler(update, context)
    elif data == "my_channels":                    await my_channels_command(update, context)
    elif data == "how_to_add_channel":
        await q.answer()
        bot_u = context.bot.username
        try:
            await q.message.edit_text(
                "📢 <b>How to Add a Channel</b>\n\n"
                "1. Click the button below\n"
                "2. Choose your channel and give me admin rights\n"
                "3. Permissions needed: <b>Invite Users</b> + <b>Manage Channel</b>\n"
                "4. Enable <b>Join Requests</b> in channel settings\n"
                "5. I auto-register — no command needed!\n\n"
                "<i>Works with private channels too.</i>",
                parse_mode='HTML',
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("➕ Add Me to Channel",
                        url=f"https://t.me/{bot_u}?startchannel=true"
                            f"&admin=post_messages+edit_messages+delete_messages+invite_users")],
                    [InlineKeyboardButton("🔙 Back", callback_data="my_channels")]
                ]))
        except BadRequest: pass
    elif data == "help":                           await help_command(update, context)
    elif data == "back_to_main":                   await start(update, context)
    # Group settings
    elif data.startswith("group_settings_"):       await group_settings_handler(update, context)
    elif data.startswith("set_welcome_"):          await set_welcome_handler(update, context)
    elif data.startswith("add_word_"):             await add_word_handler(update, context)
    elif data.startswith("remove_word_"):          await remove_word_handler(update, context)
    elif data.startswith("set_timer_"):            await set_timer_handler(update, context)
    elif data.startswith("set_word_limit_"):       await set_word_limit_handler(update, context)
    elif data.startswith("toggle_promo_"):         await toggle_promo_handler(update, context)
    elif data.startswith("toggle_links_"):         await toggle_links_handler(update, context)
    elif data.startswith("toggle_joindel_"):       await toggle_join_delete_handler(update, context)
    elif data.startswith("toggle_sticker_"):       await toggle_sticker_handler(update, context)
    elif data.startswith("toggle_autoapprove_"):   await toggle_autoapprove_handler(update, context)
    elif data.startswith("set_max_warnings_"):     await set_max_warnings_handler(update, context)
    # Moderation
    elif data.startswith("unban_user_"):           await unban_callback_handler(update, context)
    elif data.startswith("unmute_user_"):          await unmute_callback_handler(update, context)
    elif data.startswith("ban_from_warn_"):        await ban_from_warn_callback_handler(update, context)
    elif data.startswith("mute_from_warn_"):       await mute_from_warn_callback_handler(update, context)
    elif data.startswith("cmd_"):                  await admin_keyboard_callback_handler(update, context)
    # Channel management
    elif data.startswith("ch_settings_"):          await channel_settings_handler(update, context)
    elif data.startswith("ch_analytics_"):         await channel_analytics_handler(update, context)
    elif data.startswith("ch_toggle_approve_"):    await channel_toggle_approve_callback(update, context)
    elif data.startswith("ch_set_welcome_"):       await channel_set_welcome_callback(update, context)
    elif data.startswith("ch_set_delay_"):         await channel_set_delay_callback(update, context)
    elif data.startswith("ch_approve_"):           await channel_approve_callback(update, context)
    elif data.startswith("ch_reject_"):            await channel_reject_callback(update, context)
    # Post creator
    elif data.startswith("ch_post_start_"):        await channel_post_start(update, context)
    elif data.startswith("ch_post_mode_"):         await ch_post_mode(update, context)
    elif data.startswith("ch_post_text_"):         await ch_post_text(update, context)
    elif data.startswith("ch_post_photo_"):        await ch_post_photo_prompt(update, context)
    elif data.startswith("ch_post_clearphoto_"):   await ch_post_clearphoto(update, context)
    elif data.startswith("ch_post_buttons_"):      await ch_post_buttons_prompt(update, context)
    elif data.startswith("ch_post_schedule_"):     await ch_post_schedule_prompt(update, context)
    elif data.startswith("ch_post_preview_"):      await ch_post_preview(update, context)
    elif data.startswith("ch_post_send_"):         await ch_post_send_now(update, context)
    elif data.startswith("ch_post_dosched_"):      await ch_post_do_schedule(update, context)
    else:
        try: await q.answer()
        except Exception: pass


# Callback prefixes that mutate group configuration and therefore need a
# verified administrator (Telegram admin or delegated GroupPilot role).
_GROUP_ADMIN_CALLBACKS = (
    "group_settings_", "set_welcome_", "add_word_", "remove_word_",
    "set_timer_", "set_word_limit_", "toggle_promo_", "toggle_links_",
    "toggle_joindel_", "toggle_sticker_", "toggle_autoapprove_",
    "set_max_warnings_", "toggle_captcha_", "toggle_flood_", "toggle_raid_",
    "toggle_ai_",
)


async def _authorize_group_callback(data: str, q, context) -> bool:
    chat_id = _cid(data)
    if not chat_id or not q.from_user:
        return False
    if await has_permission(chat_id, q.from_user.id, "settings", context):
        return True
    settings = await get_group_settings(chat_id)
    return bool(settings and settings.get('added_by') == q.from_user.id)


async def _authorize_channel_callback(data: str, q, context) -> bool:
    if data.startswith(("ch_approve_", "ch_reject_")):
        parts = data.split("_")
        channel_id = security.safe_int(parts[2], 0) if len(parts) > 2 else 0
    else:
        channel_id = _cid(data)
    if not channel_id or not q.from_user:
        return False
    if await is_user_admin(channel_id, q.from_user.id, context):
        return True
    settings = await get_channel_settings(channel_id)
    return bool(settings and settings.get('added_by') == q.from_user.id)


async def callback_query_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Authorisation gate for every inline button, then dispatch."""
    q = update.callback_query
    if not q or not q.data:
        return
    data = q.data
    try:
        if data.startswith("cp_"):
            await captcha_callback(update, context)
            return

        if data.startswith("ch_"):
            if not await _authorize_channel_callback(data, q, context):
                await q.answer("❌ Channel admins only.", show_alert=True)
                return
        elif data.startswith(_GROUP_ADMIN_CALLBACKS):
            if not await _authorize_group_callback(data, q, context):
                await q.answer("❌ Group admins only.", show_alert=True)
                return

        await _route_callback(update, context)
    except Exception as e:
        logger.error(f"callback router ({data[:48]}): {e}")
        try:
            await q.answer("⚠️ This action expired. Please reopen the menu.", show_alert=True)
        except Exception:
            pass


# ─────────────────────────────────────────────────────────────────────────────
# FASTAPI / WEBHOOK SETUP
# ─────────────────────────────────────────────────────────────────────────────
@app.on_event("startup")
async def startup_event():
    global ptb_application
    if ptb_application is not None: return

    # Create any missing tables from database/schema.sql (idempotent, once per
    # process) so a fresh Supabase project or a newly added table never breaks
    # the dashboard with PGRST205. No-op unless DATABASE_URL is configured.
    try:
        report = db_setup.ensure_schema_if_configured()
        if report:
            if report.get("created_tables"):
                logger.info(f"Schema: created {', '.join(report['created_tables'])}")
            if report.get("missing_tables"):
                logger.warning(f"Schema still missing: {', '.join(report['missing_tables'])}")
            for table, cols in (report.get("missing_columns") or {}).items():
                logger.warning(f"Schema still missing columns: {table}.{', '.join(cols)}")
            for err in report.get("errors", [])[:3]:
                logger.warning(f"Schema statement failed ({err.get('code')}): {err.get('error')}")
    except Exception as e:
        logger.warning(f"Automatic schema check skipped: {e}")
    else:
        if not db_setup.database_url():
            logger.warning(
                "DATABASE_URL is not set — missing tables cannot be created "
                "automatically. Add the Supabase PostgreSQL URI (or call "
                "/run-migration with DATABASE_URL configured) so pages stop "
                "reporting PGRST205 for missing tables.")

    if not TELEGRAM_BOT_TOKEN:
        logger.error("TELEGRAM_BOT_TOKEN is not set — bot handlers are disabled "
                     "(the web app and health endpoint remain available).")
        return
    ptb_application = Application.builder().token(TELEGRAM_BOT_TOKEN).build()

    gf = filters.ChatType.GROUP | filters.ChatType.SUPERGROUP

    # Private commands
    ptb_application.add_handler(CommandHandler("start",        start,               filters.ChatType.PRIVATE))
    ptb_application.add_handler(CommandHandler("help",         help_command,        filters.ChatType.PRIVATE))
    ptb_application.add_handler(CommandHandler("mygroups",     my_groups_handler,   filters.ChatType.PRIVATE))
    ptb_application.add_handler(CommandHandler("mychannels",   my_channels_command, filters.ChatType.PRIVATE))
    ptb_application.add_handler(CommandHandler("cancel",       cancel_handler,      filters.ChatType.PRIVATE))

    # Group commands
    ptb_application.add_handler(CommandHandler("warn",           warn_command,           gf))
    ptb_application.add_handler(CommandHandler("mute",           mute_command,           gf))
    ptb_application.add_handler(CommandHandler("unmute",         unmute_command,         gf))
    ptb_application.add_handler(CommandHandler("ban",            ban_command,            gf))
    ptb_application.add_handler(CommandHandler("unban",          unban_command,          gf))
    ptb_application.add_handler(CommandHandler("report",         report_command,         gf))
    ptb_application.add_handler(CommandHandler("admin",          show_admin_keyboard,    gf))
    ptb_application.add_handler(CommandHandler("tagall",         tag_all_command,        gf))
    ptb_application.add_handler(CommandHandler("note",           note_command,           gf))
    ptb_application.add_handler(CommandHandler("get",            get_note_command,       gf))
    ptb_application.add_handler(CommandHandler("notes",          notes_command,          gf))
    ptb_application.add_handler(CommandHandler("delnote",        delnote_command,        gf))
    ptb_application.add_handler(CommandHandler("forcesub",       forcesub_command,       gf))
    ptb_application.add_handler(CommandHandler("removeforcesub", removeforcesub_command, gf))
    ptb_application.add_handler(CommandHandler("filterdeleted",  filter_deleted_command, gf))
    ptb_application.add_handler(CommandHandler("setwelcome",     setwelcome_command,     gf))
    ptb_application.add_handler(CommandHandler("clearwelcome",   clearwelcome_command,   gf))
    # 2026 security commands
    ptb_application.add_handler(CommandHandler("captcha",        captcha_command,        gf))
    ptb_application.add_handler(CommandHandler("antiflood",      antiflood_command,      gf))
    ptb_application.add_handler(CommandHandler("antiraid",       antiraid_command,       gf))
    ptb_application.add_handler(CommandHandler("lockdown",       lockdown_command,       gf))
    ptb_application.add_handler(CommandHandler("stats",          stats_command,          gf))
    ptb_application.add_handler(CommandHandler("rules",          rules_command,          gf))
    ptb_application.add_handler(CommandHandler("setrules",       setrules_command,       gf))
    ptb_application.add_handler(CommandHandler("logchannel",     logchannel_command,     gf))
    ptb_application.add_handler(CommandHandler("blockdomain",    blockdomain_command,    gf))
    ptb_application.add_handler(CommandHandler("trusteddomain",  trusteddomain_command,  gf))
    ptb_application.add_handler(CommandHandler("ai",             ai_command,             gf))
    ptb_application.add_handler(CommandHandler("ask",            ask_command,            gf))

    # Callbacks
    ptb_application.add_handler(CallbackQueryHandler(callback_query_router))

    # Private text input
    ptb_application.add_handler(MessageHandler(
        filters.TEXT & filters.ChatType.PRIVATE & ~filters.COMMAND, handle_input))

    # Private PHOTO input (for post creator)
    ptb_application.add_handler(MessageHandler(
        filters.PHOTO & filters.ChatType.PRIVATE, handle_photo_input))

    # Bot membership changes (groups AND channels)
    ptb_application.add_handler(ChatMemberHandler(track_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))

    # User joins/leaves groups
    ptb_application.add_handler(ChatMemberHandler(user_chat_member, ChatMemberHandler.CHAT_MEMBER))

    # Join requests (groups + channels)
    ptb_application.add_handler(ChatJoinRequestHandler(handle_join_request))

    # Service messages (join/leave text deletion)
    ptb_application.add_handler(MessageHandler(
        (filters.StatusUpdate.NEW_CHAT_MEMBERS | filters.StatusUpdate.LEFT_CHAT_MEMBER) & gf,
        handle_service_messages))

    # Command hygiene: delete the command message after the command has run,
    # so replies still have a message to attach to.
    ptb_application.add_handler(
        MessageHandler(filters.COMMAND & gf, delete_group_command), group=1)

    # Group message moderation. Commands are handled above and must not also be
    # moderated as chat text (that could delete or warn on the command itself).
    ptb_application.add_handler(MessageHandler(filters.PHOTO       & gf, check_message))
    ptb_application.add_handler(MessageHandler(filters.Sticker.ALL & gf, check_message))
    ptb_application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & gf, check_message))

    try:
        await ptb_application.initialize()
        await ptb_application.start()
    except Exception as e:
        # A revoked/invalid token must not take the whole web service down:
        # health checks, the dashboard and the API should still be reachable.
        logger.error(f"Telegram initialisation failed; bot handlers disabled: {e}")
        ptb_application = None
        return

    if WEBHOOK_URL:
        try:
            await ptb_application.bot.set_webhook(
                url=WEBHOOK_URL,
                secret_token=WEBHOOK_SECRET,
                allowed_updates=["message","edited_message","callback_query",
                                  "my_chat_member","chat_member","chat_join_request",
                                  "message_reaction"])
            logger.info(f"Webhook set → {WEBHOOK_URL} (secret token enforced)")
        except RetryAfter as e:
            logger.warning(f"Rate limited: {e}")
        except Exception as e:
            logger.error(f"set_webhook: {e}")
    else:
        logger.error("WEBHOOK_URL not set!")

    try:
        await ptb_application.bot.set_my_commands([
            ("start", "Open the main menu"),
            ("help", "Command reference"),
            ("admin", "Moderation keyboard"),
            ("warn", "Warn a member"),
            ("mute", "Mute a member"),
            ("ban", "Ban a member"),
            ("captcha", "CAPTCHA on/off"),
            ("antiflood", "Anti-flood settings"),
            ("antiraid", "Anti-raid settings"),
            ("lockdown", "Emergency lockdown on/off"),
            ("stats", "Group statistics"),
            ("ask", "Ask the AI moderation copilot"),
            ("rules", "Show group rules"),
            ("report", "Report a member"),
        ])
    except Exception as e:
        logger.debug(f"set_my_commands: {e}")


@app.post("/webhook/webhook")
async def telegram_webhook(request: Request):
    """Telegram update ingress.

    Requests must carry the secret token configured via setWebhook. Without
    this check anyone who learns the URL can forge updates and trigger
    moderation actions.
    """
    supplied = request.headers.get("x-telegram-bot-api-secret-token")
    if not security.verify_webhook_secret(supplied, WEBHOOK_SECRET):
        logger.warning("Rejected webhook request with a missing/invalid secret token")
        return Response(status_code=403)
    try:
        application = await ensure_application()
        if application is None:
            logger.error("Webhook received but the bot is not configured")
            return Response(status_code=503)
        data = await request.json()
        update = Update.de_json(data, application.bot)
        if update is None:
            return Response(status_code=400)
        if _seen_update(getattr(update, 'update_id', None)):
            logger.info(f"Duplicate update {update.update_id} ignored")
            return Response(status_code=200)
        try:
            await application.process_update(update)
        except Exception as e:
            # Handler errors must not make Telegram replay the same update.
            logger.exception(f"Update {getattr(update, 'update_id', '?')} failed: {e}")
        return Response(status_code=200)
    except json.JSONDecodeError:
        return Response(status_code=400)
    except Exception as e:
        logger.error(f"Webhook error: {e}")
        return Response(status_code=500)


@app.api_route("/", methods=["GET", "POST"])
async def health_check(request: Request):
    # Browsers get the dashboard; monitoring agents get JSON.
    if "text/html" in (request.headers.get("accept") or ""):
        index_path = os.path.join(BASE_DIR, "index.html")
        if os.path.exists(index_path):
            from fastapi.responses import FileResponse
            return FileResponse(index_path)
    return {"status": "ok", "bot": "GroupPilot"}


# Local/non-Vercel page serving. Vercel serves these as static files; these
# routes make `uvicorn main:app` a complete, self-contained preview server.
try:
    from fastapi.responses import FileResponse
    from fastapi.staticfiles import StaticFiles

    app.mount("/assets", StaticFiles(directory=os.path.join(BASE_DIR, "assets")), name="assets")

    @app.get("/{page_name}.html")
    async def ui_page(page_name: str):
        if page_name not in _UI_PAGES:
            return Response(status_code=404)
        return FileResponse(os.path.join(BASE_DIR, f"{page_name}.html"))

except Exception as _static_error:  # static assets are optional at runtime
    logger.warning(f"Static UI mount skipped: {_static_error}")


@app.post("/api/approve-join")
async def approve_join_api(request: Request):
    if not _service_request_ok(request):
        return Response(status_code=403)
    try:
        application = await ensure_application()
        d = await request.json()
        chat_id, user_id = int(d["chat_id"]), int(d["user_id"])
        await application.bot.approve_chat_join_request(chat_id, user_id)
        supabase.table("join_requests").update({"status": "approved"}).eq("chat_id", chat_id).eq("user_id", user_id).execute()
        await log_moderation(chat_id, "join_approved", actor_id=0, target_id=user_id)
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "detail": str(e)}


@app.post("/api/reject-join")
async def reject_join_api(request: Request):
    if not _service_request_ok(request):
        return Response(status_code=403)
    try:
        application = await ensure_application()
        d = await request.json()
        chat_id, user_id = int(d["chat_id"]), int(d["user_id"])
        await application.bot.decline_chat_join_request(chat_id, user_id)
        supabase.table("join_requests").update({"status": "rejected"}).eq("chat_id", chat_id).eq("user_id", user_id).execute()
        await log_moderation(chat_id, "join_rejected", actor_id=0, target_id=user_id)
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "detail": str(e)}


# ─────────────────────────────────────────────────────────────────────────────
# DATABASE SETUP — /run-migration  (create missing tables, apply migrations)
# ─────────────────────────────────────────────────────────────────────────────
def probe_schema_via_rest() -> dict:
    """Report missing tables/columns using only the PostgREST REST API."""
    return db_setup.probe_schema_rest(SUPABASE_URL, SUPABASE_KEY)


@app.get("/db-status")
async def db_status(request: Request):
    """Report which expected tables/columns are missing (read-only).

    Protected by CRON_SECRET. Useful when a page reports a database error:
    the response names the exact table or column that ``database/schema.sql``
    will create. Never changes data.
    """
    if not _service_request_ok(request):
        return Response(status_code=403)
    probe = probe_schema_via_rest()
    incomplete = bool(
        probe["missing_tables"] or probe["missing_columns"] or probe["errors"]
    )
    payload = {
        "status": "incomplete" if incomplete else "ok",
        **probe,
        "database_url_configured": bool(db_setup.database_url()),
    }
    if incomplete:
        payload["detail"] = db_setup.setup_instructions()
    return payload


@app.api_route("/run-migration", methods=["GET", "POST"])
async def run_migration(request: Request):
    """Create every table in database/schema.sql that is missing.

    Protected by CRON_SECRET (X-Cron-Secret header or Bearer token). Safe to
    call repeatedly: existing tables, indexes, functions and migrations are
    skipped, and no data is ever dropped.
    """
    if not _service_request_ok(request):
        return Response(status_code=403)
    if not db_setup.database_url():
        # No DDL connection: still tell the operator exactly what is missing.
        probe = probe_schema_via_rest()
        return JSONResponse(status_code=503, content={
            "status": "needs_database_url",
            "detail": db_setup.setup_instructions(),
            "missing_tables": probe["missing_tables"],
            "missing_columns": probe["missing_columns"],
            "errors": probe["errors"],
            "fix": "Run database/schema.sql in the Supabase SQL editor, or set "
                   "DATABASE_URL and call this endpoint again.",
        })
    try:
        report = db_setup.ensure_schema()
    except db_setup.SchemaError as e:
        return JSONResponse(status_code=503,
                            content={"status": "error", "detail": str(e)})
    except Exception as e:  # connection / auth problems
        logger.error(f"Migration failed: {e}")
        return JSONResponse(status_code=500,
                            content={"status": "error", "detail": str(e)})
    missing_columns = report.get("missing_columns") or {}
    payload = {
        "status": "ok" if report.get("ok") else "partial",
        "applied": report.get("applied", 0),
        "skipped": report.get("skipped", 0),
        "created_tables": report.get("created_tables", []),
        "missing_tables": report.get("missing_tables", []),
        "missing_columns": missing_columns,
        "migrations": report.get("migrations", []),
        "errors": report.get("errors", [])[:5],
    }
    if (report.get("missing_tables") or missing_columns) and not db_setup.database_url():
        payload["detail"] = db_setup.setup_instructions()
    return payload


# ─────────────────────────────────────────────────────────────────────────────
# CRON — /run-cleanup  (message deletion + mute expiry + SCHEDULED POSTS)
# ─────────────────────────────────────────────────────────────────────────────
@app.get("/run-cleanup")
async def run_cleanup_job(request: Request):
    if not _service_request_ok(request):
        return Response(status_code=403)
    application = await ensure_application()
    if application is None:
        return {"status": "disabled", "detail": "TELEGRAM_BOT_TOKEN is not configured"}
    deleted_count = 0; unmuted_count = 0; posts_sent = 0
    captcha_expired = 0; lockdowns_lifted = 0

    # 1. Expire mutes
    try: unmuted_count = await cleanup_expired_mutes(application.bot)
    except Exception as e: logger.error(f"Mute cleanup: {e}")

    # 1b. Expire unverified CAPTCHA sessions
    try:
        for session in await get_expired_captchas():
            chat_id, user_id = session['chat_id'], session['user_id']
            settings = await get_group_settings(chat_id)
            try:
                if settings and settings.get('captcha_kick', True):
                    await application.bot.ban_chat_member(
                        chat_id, user_id, until_date=int(time.time()) + 3600)
                else:
                    await restore_member(chat_id, user_id)
            except Exception as e:
                logger.error(f"captcha expiry action: {e}")
            await set_captcha_status(chat_id, user_id, "expired")
            await log_moderation(chat_id, "captcha_expired", target_id=user_id)
            captcha_expired += 1
    except Exception as e:
        logger.error(f"captcha cleanup: {e}")

    # 1c. Lift automatic lockdowns after one hour
    try:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=1)
        rows = supabase.table('groups').select("chat_id,updated_at").eq('lockdown', True).execute().data or []
        for row in rows:
            try:
                updated = datetime.fromisoformat(row['updated_at'].replace('Z', '+00:00'))
            except Exception:
                updated = cutoff
            if updated < cutoff:
                await update_setting(row['chat_id'], lockdown=False)
                await log_moderation(row['chat_id'], "lockdown_lifted", reason="automatic after 1h")
                lockdowns_lifted += 1
    except Exception as e:
        logger.error(f"lockdown cleanup: {e}")

    # 2. Delete scheduled messages
    try:
        for item in (await get_due_deletions()):
            try:
                await application.bot.delete_message(chat_id=item['chat_id'], message_id=item['message_id'])
                deleted_count += 1
            except Exception as e: logger.error(f"Delete msg {item['message_id']}: {e}")
            await remove_pending_deletion(item['id'])
    except Exception as e: logger.error(f"Deletion cleanup: {e}")

    # 3. Send scheduled posts
    try:
        for post in (await get_due_scheduled_posts()):
            try:
                rm = None
                if post.get('buttons_json'):
                    bdata = json.loads(post['buttons_json'])
                    kb    = [[InlineKeyboardButton(b['text'], url=b['url']) for b in row] for row in bdata]
                    rm    = InlineKeyboardMarkup(kb)
                tg_pm = post.get('parse_mode') or None  # empty string → None
                photo = post.get('photo_file_id')
                if photo:
                    await application.bot.send_photo(
                        chat_id=post['channel_id'], photo=photo,
                        caption=post['content'] or None, parse_mode=tg_pm, reply_markup=rm)
                else:
                    await application.bot.send_message(
                        chat_id=post['channel_id'], text=post['content'],
                        parse_mode=tg_pm, reply_markup=rm)
                await mark_scheduled_post_sent(post['id'])
                posts_sent += 1
                logger.info(f"Scheduled post {post['id']} sent to channel {post['channel_id']}")
            except Exception as e: logger.error(f"Scheduled post {post['id']}: {e}")
    except Exception as e: logger.error(f"Scheduled posts: {e}")

    return {"status": "ok", "deleted_count": deleted_count,
            "unmuted_count": unmuted_count, "posts_sent": posts_sent,
            "captcha_expired": captcha_expired, "lockdowns_lifted": lockdowns_lifted}


async def delete_group_and_words(chat_id: int):
    try:
        supabase.table('banned_words').delete().eq('chat_id', chat_id).execute()
        supabase.table('groups').delete().eq('chat_id', chat_id).execute()
    except Exception as e: logger.error(f"delete_group_and_words {chat_id}: {e}")


@app.get("/run-group-cleanup")
async def run_group_cleanup(request: Request):
    if not _service_request_ok(request):
        return Response(status_code=403)
    application = await ensure_application()
    try: groups = [g['chat_id'] for g in supabase.table('groups').select('chat_id').execute().data]
    except Exception as e: logger.error(f"run_group_cleanup: {e}"); return {"status": "error"}
    removed = []
    for chat_id in groups:
        try: await application.bot.get_chat(chat_id)
        except Forbidden:
            await delete_group_and_words(chat_id); removed.append(chat_id)
        except BadRequest as e:
            if "chat not found" in str(e).lower():
                await delete_group_and_words(chat_id); removed.append(chat_id)
        except RetryAfter as e: await asyncio.sleep(e.retry_after)
        except Exception as e: logger.error(f"Group cleanup {chat_id}: {e}")
    return {"status": "ok", "removed": removed}
