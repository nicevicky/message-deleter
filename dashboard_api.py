"""Authenticated JSON API for the GroupPilot web dashboard.

Replaces the old practice of shipping a Supabase service-role key to the
browser. The browser now talks only to these endpoints, authenticated with a
Telegram-WebApp-verified, HMAC-signed session token.

Every query is scoped to groups/channels the authenticated Telegram user
actually added to the bot. Client-supplied chat ids are never trusted without
an ownership check.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field
from supabase import create_client

import db_setup
import security

logger = logging.getLogger(__name__)

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
SESSION_SECRET = (
    os.getenv("DASHBOARD_SESSION_SECRET")
    or os.getenv("TELEGRAM_BOT_TOKEN")
    or ""
)

router = APIRouter(prefix="/api", tags=["dashboard"])

_SUPABASE_CLIENT = create_client(SUPABASE_URL, SUPABASE_KEY) if SUPABASE_URL and SUPABASE_KEY else None
# Writes are filtered by the schema guard so one column the live table does not
# have yet (PGRST204) or a table that is still missing (PGRST205) can never
# break a whole page: the known fields are saved and the gap is reported.
supabase = db_setup.guarded_client(_SUPABASE_CLIENT)


def db():
    if supabase is None:
        raise HTTPException(status_code=503, detail="Database is not configured")
    return supabase


def _repair_and_retry(build, label: str):
    """Run a query, turning a missing table/column into an actionable 503.

    A missing table (PGRST205 from PostgREST, 42P01 from PostgreSQL) or a
    missing column (PGRST204 / 42703 — the usual symptom when an existing
    table predates a schema upgrade) is answered with the exact object to add
    and the file to run in the Supabase SQL editor. The app talks to Supabase
    over REST only, so no second PostgreSQL connection is used.
    """
    try:
        return build()
    except Exception as exc:
        if not db_setup.has_schema_gap(exc):
            raise
        table = db_setup.missing_table_name(exc) or label
        column = db_setup.missing_column_name(exc)
        logger.warning(f"Missing schema object during {label}: {exc}")
        raise HTTPException(
            status_code=503,
            detail=db_setup.setup_instructions(table, column),
        ) from exc


def db_read(build, default, label: str):
    """Read a table/column that may not exist yet; degrade instead of failing."""
    try:
        return _repair_and_retry(build, label)
    except HTTPException:
        return default
    except Exception as exc:
        if db_setup.has_schema_gap(exc):
            logger.warning(f"Schema object unavailable ({label}): {exc}")
            return default
        raise


def db_error(exc: BaseException, label: str = "query") -> HTTPException:
    """Translate a database failure into a useful HTTP error."""
    if db_setup.has_schema_gap(exc):
        table = db_setup.missing_table_name(exc) or label
        column = db_setup.missing_column_name(exc)
        return HTTPException(
            status_code=503,
            detail=db_setup.setup_instructions(table, column),
        )
    logger.warning(f"Database error ({label}): {exc}")
    return HTTPException(status_code=502, detail=f"Database error: {exc}")


def soft_query(build, default, label: str):
    """Backwards-compatible alias for optional-table reads."""
    return db_read(build, default, label)


def skipped_fields(table: str, payload: dict) -> list:
    """Fields in ``payload`` that the live table cannot store yet."""
    if not payload or supabase is None:
        return []
    try:
        return db_setup.GUARD.unsupported_fields(supabase, table, payload)
    except Exception:
        return []


def with_skipped(result: dict, table: str, requested: dict, skipped: list) -> dict:
    """Report saved and skipped fields, with the fix when something was skipped."""
    result["updated"] = [k for k in sorted(requested) if k not in skipped]
    if skipped:
        result["skipped"] = skipped
        result["detail"] = db_setup.setup_instructions(table, skipped[0])
    return result


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------
class TelegramLogin(BaseModel):
    initData: str = Field(min_length=1, max_length=8192)


def current_uid(authorization: Optional[str] = Header(default=None)) -> int:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Missing session")
    uid = security.verify_session(authorization.split(" ", 1)[1].strip(), SESSION_SECRET)
    if not uid:
        raise HTTPException(status_code=401, detail="Invalid or expired session")
    return uid


@router.post("/auth/telegram")
async def auth_telegram(payload: TelegramLogin):
    data = security.validate_init_data(payload.initData, BOT_TOKEN or "")
    if not data:
        raise HTTPException(status_code=401, detail="Telegram verification failed")
    user = data["user"]
    uid = int(user["id"])
    try:
        db().table("users").upsert(
            {
                "telegram_id": uid,
                "username": user.get("username"),
                "first_name": user.get("first_name"),
                "last_name": user.get("last_name"),
                "language_code": user.get("language_code"),
                "last_seen": datetime.now(timezone.utc).isoformat(),
            },
            on_conflict="telegram_id",
        ).execute()
    except Exception:
        # Login should still work if analytics storage is temporarily down.
        pass
    return {
        "token": security.issue_session(uid, SESSION_SECRET),
        "user": {
            "id": uid,
            "first_name": user.get("first_name"),
            "username": user.get("username"),
        },
    }


@router.get("/me")
async def me(uid: int = Depends(current_uid)):
    try:
        rows = db().table("users").select("*").eq("telegram_id", uid).limit(1).execute().data
    except Exception:
        rows = []
    user = rows[0] if rows else {"telegram_id": uid}
    return {"user": user}


# ---------------------------------------------------------------------------
# Ownership helpers
# ---------------------------------------------------------------------------
def owned_groups(uid: int) -> list:
    try:
        return db().table("groups").select("*").eq("added_by", uid).execute().data or []
    except Exception:
        return []


def owned_group_ids(uid: int) -> list:
    return [g["chat_id"] for g in owned_groups(uid)]


def require_group(uid: int, chat_id: int) -> dict:
    rows = [g for g in owned_groups(uid) if int(g.get("chat_id", 0)) == int(chat_id)]
    if not rows:
        raise HTTPException(status_code=404, detail="Group not found")
    return rows[0]


def owned_channels(uid: int) -> list:
    try:
        return db().table("channel_settings").select("*").eq("added_by", uid).execute().data or []
    except Exception:
        return []


EDITABLE_GROUP_FIELDS = {
    "welcome_message", "welcome_timer", "rules_text", "rules_reminder_hours",
    "delete_promotions", "delete_links", "sticker_protect", "max_word_count",
    "max_warnings", "warning_timer", "delete_join_messages", "auto_approve",
    "captcha_enabled", "captcha_mode", "captcha_timeout", "captcha_kick",
    "anti_flood_enabled", "flood_limit", "flood_window", "flood_action",
    "flood_mute_minutes", "anti_raid_enabled", "raid_join_threshold",
    "raid_window", "raid_action", "lockdown", "log_channel_id",
    "ai_moderation_enabled", "ai_confidence_threshold",     "block_media", "block_documents", "block_gifs", "block_forwards",
    "delete_commands",
}


class GroupSettingsUpdate(BaseModel):
    welcome_message: Optional[str] = Field(default=None, max_length=4000)
    welcome_timer: Optional[int] = Field(default=None, ge=0, le=86400)
    rules_text: Optional[str] = Field(default=None, max_length=4000)
    rules_reminder_hours: Optional[int] = Field(default=None, ge=0, le=720)
    delete_promotions: Optional[bool] = None
    delete_links: Optional[bool] = None
    sticker_protect: Optional[bool] = None
    max_word_count: Optional[int] = Field(default=None, ge=0, le=1000)
    max_warnings: Optional[int] = Field(default=None, ge=3, le=31)
    warning_timer: Optional[int] = Field(default=None, ge=0, le=86400)
    delete_join_messages: Optional[bool] = None
    auto_approve: Optional[bool] = None
    captcha_enabled: Optional[bool] = None
    captcha_mode: Optional[str] = Field(default=None, pattern="^(button|math|text)$")
    captcha_timeout: Optional[int] = Field(default=None, ge=30, le=3600)
    captcha_kick: Optional[bool] = None
    anti_flood_enabled: Optional[bool] = None
    flood_limit: Optional[int] = Field(default=None, ge=3, le=100)
    flood_window: Optional[int] = Field(default=None, ge=3, le=300)
    flood_action: Optional[str] = Field(default=None, pattern="^(mute|kick|ban)$")
    flood_mute_minutes: Optional[int] = Field(default=None, ge=1, le=10080)
    anti_raid_enabled: Optional[bool] = None
    raid_join_threshold: Optional[int] = Field(default=None, ge=3, le=500)
    raid_window: Optional[int] = Field(default=None, ge=10, le=600)
    raid_action: Optional[str] = Field(default=None, pattern="^(lockdown|notify)$")
    lockdown: Optional[bool] = None
    log_channel_id: Optional[int] = None
    ai_moderation_enabled: Optional[bool] = None
    ai_confidence_threshold: Optional[float] = Field(default=None, ge=0.5, le=1.0)
    block_media: Optional[bool] = None
    block_documents: Optional[bool] = None
    block_gifs: Optional[bool] = None
    block_forwards: Optional[bool] = None
    delete_commands: Optional[bool] = None


# ---------------------------------------------------------------------------
# Dashboard data
# ---------------------------------------------------------------------------
@router.get("/overview")
async def overview(uid: int = Depends(current_uid)):
    groups = owned_groups(uid)
    ids = [g["chat_id"] for g in groups]
    counts = {
        "groups": len(groups),
        "channels": len(owned_channels(uid)),
        "warnings": 0,
        "bans": 0,
        "mutes": 0,
        "pending_reports": 0,
        "pending_joins": 0,
    }
    recent = []
    if ids:
        try:
            counts["warnings"] = db_read(
                lambda: db().table("warnings").select("id", count="exact").in_("chat_id", ids).execute().count or 0,
                0, "warnings")
            counts["bans"] = db_read(
                lambda: db().table("bans").select("id", count="exact").in_("chat_id", ids)
                .eq("is_active", True).execute().count or 0, 0, "bans")
            counts["mutes"] = db_read(
                lambda: db().table("mutes").select("id", count="exact").in_("chat_id", ids)
                .eq("is_active", True).execute().count or 0, 0, "mutes")
            counts["pending_reports"] = db_read(
                lambda: db().table("reports").select("id", count="exact").in_("chat_id", ids)
                .eq("status", "pending").execute().count or 0, 0, "reports")
            counts["pending_joins"] = db_read(
                lambda: db().table("join_requests").select("id", count="exact").in_("chat_id", ids)
                .eq("status", "pending").execute().count or 0, 0, "join_requests")
            recent = db_read(
                lambda: db().table("moderation_logs").select("*").in_("chat_id", ids)
                .order("created_at", desc=True).limit(12).execute().data or [],
                [], "moderation_logs")
        except Exception as exc:
            raise db_error(exc, "overview") from exc
    return {"counts": counts, "recent_logs": recent, "groups": groups[:5]}


@router.get("/groups")
async def groups(uid: int = Depends(current_uid)):
    rows = owned_groups(uid)
    rows.sort(key=lambda g: g.get("created_at") or "", reverse=True)
    return {"groups": rows}


@router.get("/groups/{chat_id}")
async def group_detail(chat_id: int, uid: int = Depends(current_uid)):
    group = require_group(uid, chat_id)
    def safe(table, select="*"):
        try:
            return db().table(table).select(select).eq("chat_id", chat_id).execute().data or []
        except Exception:
            return []
    return {
        "group": group,
        "banned_words": [w["word"] for w in safe("banned_words", "word")],
        "blocked_domains": [d["domain"] for d in safe("blocked_domains", "domain")],
        "trusted_domains": [d["domain"] for d in safe("trusted_domains", "domain")],
        "staff": safe("group_admins"),
    }


@router.patch("/groups/{chat_id}")
async def update_group(chat_id: int, payload: GroupSettingsUpdate, uid: int = Depends(current_uid)):
    require_group(uid, chat_id)
    data = payload.model_dump(exclude_unset=True)
    data = {k: v for k, v in data.items() if k in EDITABLE_GROUP_FIELDS}
    if not data:
        raise HTTPException(status_code=400, detail="No editable fields supplied")
    skipped = skipped_fields("groups", data)
    try:
        db().table("groups").update(data).eq("chat_id", chat_id).execute()
    except Exception as exc:
        raise db_error(exc) from exc
    # Audit logging must never make a saved setting look like a failure.
    try:
        db().table("moderation_logs").insert({
            "chat_id": chat_id, "actor_id": uid, "action": "settings_updated",
            "metadata": {"fields": sorted(data.keys())},
        }).execute()
    except Exception as exc:
        logger.warning(f"settings audit log skipped: {exc}")
    return with_skipped({"status": "ok"}, "groups", data, skipped)


class WordBody(BaseModel):
    word: str = Field(min_length=1, max_length=120)
    kind: str = Field(default="word", pattern="^(word|blocked_domain|trusted_domain)$")


@router.post("/groups/{chat_id}/words")
async def add_word(chat_id: int, body: WordBody, uid: int = Depends(current_uid)):
    require_group(uid, chat_id)
    table = {"word": "banned_words", "blocked_domain": "blocked_domains",
             "trusted_domain": "trusted_domains"}[body.kind]
    value = body.word.strip().lower()
    if body.kind != "word":
        value = security.normalize_domain(value) or ""
        if not value:
            raise HTTPException(status_code=400, detail="Invalid domain")
    try:
        db().table(table).upsert(
            {"chat_id": chat_id, ("word" if body.kind == "word" else "domain"): value,
             "added_by": uid},
            on_conflict=("chat_id,word" if body.kind == "word" else "chat_id,domain"),
        ).execute()
    except Exception as exc:
        raise db_error(exc) from exc
    return {"status": "ok", "value": value}


@router.delete("/groups/{chat_id}/words")
async def remove_word(
    chat_id: int,
    value: str = Query(min_length=1, max_length=120),
    kind: str = Query(default="word", pattern="^(word|blocked_domain|trusted_domain)$"),
    uid: int = Depends(current_uid),
):
    require_group(uid, chat_id)
    table = {"word": "banned_words", "blocked_domain": "blocked_domains",
             "trusted_domain": "trusted_domains"}[kind]
    column = "word" if kind == "word" else "domain"
    try:
        db().table(table).delete().eq("chat_id", chat_id).eq(column, value.strip().lower()).execute()
    except Exception as exc:
        raise db_error(exc) from exc
    return {"status": "ok"}


@router.get("/moderation")
async def moderation(limit: int = Query(default=50, ge=1, le=200), uid: int = Depends(current_uid)):
    ids = owned_group_ids(uid)
    if not ids:
        return {"warnings": [], "bans": [], "mutes": []}
    warnings = db_read(
        lambda: db().table("warnings").select("*").in_("chat_id", ids).order("warned_at", desc=True).limit(limit).execute().data or [],
        [], "warnings")
    bans = db_read(
        lambda: db().table("bans").select("*").in_("chat_id", ids).eq("is_active", True).order("banned_at", desc=True).limit(limit).execute().data or [],
        [], "bans")
    mutes = db_read(
        lambda: db().table("mutes").select("*").in_("chat_id", ids).eq("is_active", True).order("muted_at", desc=True).limit(limit).execute().data or [],
        [], "mutes")
    return {"warnings": warnings, "bans": bans, "mutes": mutes}


class ModerationAction(BaseModel):
    chat_id: int
    user_id: int
    reason: Optional[str] = Field(default=None, max_length=400)
    duration_hours: Optional[int] = Field(default=24, ge=1, le=8760)


MODERATION_ACTIONS = ("warn", "mute", "ban", "kick", "unban", "unmute")

NO_PERMISSIONS = {
    "can_send_messages": False, "can_send_photos": False, "can_send_videos": False,
    "can_send_documents": False, "can_send_audios": False, "can_send_polls": False,
    "can_send_voice_notes": False, "can_send_video_notes": False,
}
ALL_MESSAGE_PERMISSIONS = {
    "can_send_messages": True, "can_send_photos": True, "can_send_videos": True,
    "can_send_documents": True, "can_send_audios": True, "can_send_polls": True,
    "can_send_voice_notes": True, "can_send_video_notes": True,
}


@router.post("/moderation/{action}")
async def moderation_action(action: str, body: ModerationAction, uid: int = Depends(current_uid)):
    """Warn, mute, ban, kick, unban or unmute from the dashboard.

    Every action re-checks that the caller owns the group, then executes the
    Telegram call before touching the local records, so a rejected API call
    never leaves a phantom ban in the database.
    """
    if action not in MODERATION_ACTIONS:
        raise HTTPException(status_code=400, detail="Unsupported action")
    require_group(uid, body.chat_id)

    reason = (body.reason or "").strip()[:400] or f"{action.title()} from dashboard"
    hours = int(body.duration_hours or 24)
    until = int((datetime.now(timezone.utc) + timedelta(hours=hours)).timestamp())

    if action == "warn":
        try:
            db().table("warnings").insert({
                "chat_id": body.chat_id, "user_id": body.user_id,
                "warned_by": uid, "reason": reason,
            }).execute()
            count = (
                db().table("warnings").select("id", count="exact")
                .eq("chat_id", body.chat_id).eq("user_id", body.user_id)
                .execute().count or 0
            )
        except Exception as exc:
            raise db_error(exc) from exc
        return {"status": "ok", "action": action, "warnings": count}

    if action == "mute":
        ok = await _telegram("restrictChatMember", {
            "chat_id": body.chat_id, "user_id": body.user_id,
            "permissions": NO_PERMISSIONS, "until_date": until,
        })
    elif action == "ban":
        ok = await _telegram("banChatMember", {
            "chat_id": body.chat_id, "user_id": body.user_id,
        })
    elif action == "kick":
        ok = await _telegram("banChatMember", {
            "chat_id": body.chat_id, "user_id": body.user_id,
        }) and await _telegram("unbanChatMember", {
            "chat_id": body.chat_id, "user_id": body.user_id, "only_if_banned": True,
        })
    elif action == "unban":
        ok = await _telegram("unbanChatMember", {
            "chat_id": body.chat_id, "user_id": body.user_id, "only_if_banned": True,
        })
    else:  # unmute
        ok = await _telegram("restrictChatMember", {
            "chat_id": body.chat_id, "user_id": body.user_id,
            "permissions": ALL_MESSAGE_PERMISSIONS,
        })
    if not ok:
        raise HTTPException(status_code=502, detail="Telegram rejected the action")

    try:
        if action in ("ban", "kick"):
            db().table("bans").insert({
                "chat_id": body.chat_id, "user_id": body.user_id,
                "banned_by": uid, "reason": reason, "is_active": action == "ban",
            }).execute()
            if action == "kick":
                db().table("bans").update({"is_active": False}).eq(
                    "chat_id", body.chat_id).eq("user_id", body.user_id).execute()
        elif action == "unban":
            db().table("bans").update({"is_active": False}).eq(
                "chat_id", body.chat_id).eq("user_id", body.user_id).execute()
        elif action == "mute":
            db().table("mutes").insert({
                "chat_id": body.chat_id, "user_id": body.user_id,
                "muted_by": uid, "reason": reason,
                "mute_until": (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat(),
            }).execute()
        elif action == "unmute":
            db().table("mutes").update({"is_active": False}).eq(
                "chat_id", body.chat_id).eq("user_id", body.user_id).execute()
    except Exception as exc:
        raise db_error(exc) from exc
    # The audit trail is optional: the Telegram action already succeeded, so a
    # missing log table must not turn a finished ban into an error page.
    try:
        db().table("moderation_logs").insert({
            "chat_id": body.chat_id, "actor_id": uid, "target_id": body.user_id,
            "action": action, "reason": reason,
        }).execute()
    except Exception as exc:
        logger.warning(f"moderation audit log skipped: {exc}")
    return {"status": "ok", "action": action}


@router.get("/reports")
async def reports(uid: int = Depends(current_uid)):
    ids = owned_group_ids(uid)
    if not ids:
        return {"reports": []}
    rows = db_read(
        lambda: db().table("reports").select("*").in_("chat_id", ids).order("reported_at", desc=True).limit(100).execute().data or [],
        [], "reports")
    return {"reports": rows}


class ReportUpdate(BaseModel):
    status: str = Field(pattern="^(pending|resolved|dismissed)$")


@router.patch("/reports/{report_id}")
async def update_report(report_id: int, body: ReportUpdate, uid: int = Depends(current_uid)):
    ids = owned_group_ids(uid)
    if not ids:
        raise HTTPException(status_code=404, detail="Report not found")
    try:
        rows = db().table("reports").select("*").eq("id", report_id).execute().data or []
        if not rows or int(rows[0]["chat_id"]) not in [int(i) for i in ids]:
            raise HTTPException(status_code=404, detail="Report not found")
        db().table("reports").update({
            "status": body.status,
            "reviewed_by": uid,
            "reviewed_at": datetime.now(timezone.utc).isoformat(),
        }).eq("id", report_id).execute()
    except HTTPException:
        raise
    except Exception as exc:
        raise db_error(exc) from exc
    return {"status": "ok"}


@router.get("/join-requests")
async def join_requests(uid: int = Depends(current_uid)):
    ids = owned_group_ids(uid)
    if not ids:
        return {"requests": []}
    rows = db_read(
        lambda: db().table("join_requests").select("*").in_("chat_id", ids).eq("status", "pending").order("requested_at", desc=True).limit(100).execute().data or [],
        [], "join_requests")
    return {"requests": rows}


class JoinDecision(BaseModel):
    approve: bool


async def _telegram(method: str, payload: dict) -> bool:
    if not BOT_TOKEN:
        return False
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}", json=payload)
        return resp.status_code == 200 and bool(resp.json().get("ok"))
    except Exception:
        return False


@router.post("/join-requests/{chat_id}/{user_id}")
async def decide_join(
    chat_id: int, user_id: int, body: JoinDecision, uid: int = Depends(current_uid)
):
    require_group(uid, chat_id)
    method = "approveChatJoinRequest" if body.approve else "declineChatJoinRequest"
    ok = await _telegram(method, {"chat_id": chat_id, "user_id": user_id})
    if not ok:
        raise HTTPException(status_code=502, detail="Telegram rejected the request")
    try:
        db().table("join_requests").update({
            "status": "approved" if body.approve else "rejected",
            "reviewed_by": uid,
            "reviewed_at": datetime.now(timezone.utc).isoformat(),
        }).eq("chat_id", chat_id).eq("user_id", user_id).execute()
    except Exception:
        pass
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Channels
# ---------------------------------------------------------------------------
CHANNEL_EDITABLE_FIELDS = {
    "auto_approve", "approval_delay", "welcome_message", "welcome_timer",
    "discussion_group_id",
}


def require_channel(uid: int, channel_id: int) -> dict:
    rows = [c for c in owned_channels(uid) if int(c.get("channel_id", 0)) == int(channel_id)]
    if not rows:
        raise HTTPException(status_code=404, detail="Channel not found")
    return rows[0]


class ChannelSettingsUpdate(BaseModel):
    auto_approve: Optional[bool] = None
    approval_delay: Optional[int] = Field(default=None, ge=0, le=86400)
    welcome_message: Optional[str] = Field(default=None, max_length=4000)
    welcome_timer: Optional[int] = Field(default=None, ge=0, le=86400)
    discussion_group_id: Optional[int] = None


class ScheduledPostCreate(BaseModel):
    content: str = Field(min_length=1, max_length=4000)
    scheduled_at: str = Field(min_length=10, max_length=40)
    parse_mode: Optional[str] = Field(default="HTML", pattern="^(HTML|Markdown|MarkdownV2|Plain)$")
    photo_file_id: Optional[str] = Field(default=None, max_length=400)


@router.get("/channels")
async def channels(uid: int = Depends(current_uid)):
    rows = owned_channels(uid)
    rows.sort(key=lambda c: c.get("created_at") or "", reverse=True)
    return {"channels": rows}


def _channel_join_series(channel_id: int, days: int = 30) -> list:
    start = (datetime.now(timezone.utc) - timedelta(days=days - 1)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    counts = {}
    for offset in range(days):
        day = (start + timedelta(days=offset)).date()
        counts[day.isoformat()] = 0
    try:
        rows = (
            db().table("channel_members").select("joined_at")
            .eq("channel_id", channel_id).gte("joined_at", start.isoformat())
            .limit(5000).execute().data or []
        )
    except Exception:
        rows = []
    for row in rows:
        key = str(row.get("joined_at") or "")[:10]
        if key in counts:
            counts[key] += 1
    return [{"day": day, "joins": total} for day, total in counts.items()]


@router.get("/channels/{channel_id}")
async def channel_detail(channel_id: int, uid: int = Depends(current_uid)):
    channel = require_channel(uid, channel_id)

    def safe(fn, fallback):
        try:
            return fn()
        except Exception:
            return fallback

    total = safe(lambda: db().table("channel_members").select("id", count="exact")
                 .eq("channel_id", channel_id).execute().count or 0, 0)
    onboarded = safe(lambda: db().table("channel_members").select("id", count="exact")
                     .eq("channel_id", channel_id).eq("onboarded", True).execute().count or 0, 0)
    week_ago = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    joined_week = safe(lambda: db().table("channel_members").select("id", count="exact")
                       .eq("channel_id", channel_id).gte("joined_at", week_ago)
                       .execute().count or 0, 0)
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    joined_today = safe(lambda: db().table("channel_members").select("id", count="exact")
                        .eq("channel_id", channel_id).gte("joined_at", today)
                        .execute().count or 0, 0)
    pending_posts = safe(lambda: db().table("scheduled_posts").select("id", count="exact")
                         .eq("channel_id", channel_id).eq("status", "pending")
                         .execute().count or 0, 0)
    recent_members = safe(lambda: db().table("channel_members")
                          .select("user_id,username,first_name,joined_at,onboarded,invite_source")
                          .eq("channel_id", channel_id).order("joined_at", desc=True)
                          .limit(10).execute().data or [], [])
    return {
        "channel": channel,
        "analytics": {
            "total_members": total,
            "onboarded": onboarded,
            "joined_this_week": joined_week,
            "joined_today": joined_today,
            "pending_posts": pending_posts,
            "daily": _channel_join_series(channel_id),
        },
        "recent_members": recent_members,
    }


@router.patch("/channels/{channel_id}")
async def update_channel(
    channel_id: int, payload: ChannelSettingsUpdate, uid: int = Depends(current_uid)
):
    require_channel(uid, channel_id)
    data = payload.model_dump(exclude_unset=True)
    data = {k: v for k, v in data.items() if k in CHANNEL_EDITABLE_FIELDS}
    if not data:
        raise HTTPException(status_code=400, detail="No editable fields supplied")
    saved = dict(data)
    data["updated_at"] = datetime.now(timezone.utc).isoformat()
    skipped = skipped_fields("channel_settings", data)
    try:
        db().table("channel_settings").update(data).eq("channel_id", channel_id).execute()
    except Exception as exc:
        raise db_error(exc) from exc
    return with_skipped({"status": "ok"}, "channel_settings", saved, skipped)


@router.get("/channels/{channel_id}/posts")
async def list_channel_posts(
    channel_id: int, limit: int = Query(default=40, ge=1, le=200),
    uid: int = Depends(current_uid),
):
    require_channel(uid, channel_id)
    rows = db_read(
        lambda: db().table("scheduled_posts").select("*")
        .eq("channel_id", channel_id).order("created_at", desc=True)
        .limit(limit).execute().data or [],
        [], "scheduled_posts")
    return {"posts": rows}


@router.post("/channels/{channel_id}/posts")
async def create_channel_post(
    channel_id: int, body: ScheduledPostCreate, uid: int = Depends(current_uid)
):
    require_channel(uid, channel_id)
    try:
        when = datetime.fromisoformat(body.scheduled_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="scheduled_at must be an ISO timestamp") from exc
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    if when < datetime.now(timezone.utc) - timedelta(minutes=5):
        raise HTTPException(status_code=400, detail="scheduled_at is in the past")
    row = {
        "channel_id": channel_id,
        "content": body.content.strip(),
        "scheduled_at": when.astimezone(timezone.utc).isoformat(),
        "added_by": uid,
        "parse_mode": body.parse_mode or "HTML",
        "photo_file_id": body.photo_file_id or None,
        "status": "pending",
    }
    try:
        result = db().table("scheduled_posts").insert(row).execute()
    except Exception as exc:
        raise db_error(exc) from exc
    return {"status": "ok", "post": (result.data or [row])[0]}


@router.delete("/channels/{channel_id}/posts/{post_id}")
async def cancel_channel_post(
    channel_id: int, post_id: int, uid: int = Depends(current_uid)
):
    require_channel(uid, channel_id)
    try:
        rows = (
            db().table("scheduled_posts").select("id,status")
            .eq("channel_id", channel_id).eq("id", post_id).execute().data or []
        )
        if not rows:
            raise HTTPException(status_code=404, detail="Post not found")
        if rows[0].get("status") != "pending":
            raise HTTPException(status_code=409, detail="Only pending posts can be cancelled")
        db().table("scheduled_posts").update({"status": "cancelled"}).eq("id", post_id).execute()
    except HTTPException:
        raise
    except Exception as exc:
        raise db_error(exc) from exc
    return {"status": "ok"}


@router.get("/analytics/{chat_id}")
async def analytics(chat_id: int, uid: int = Depends(current_uid)):
    require_group(uid, chat_id)
    since = (datetime.now(timezone.utc).date() - timedelta(days=29)).isoformat()
    stats = db_read(
        lambda: db().table("group_stats_daily").select("*").eq("chat_id", chat_id).gte("day", since).order("day").execute().data or [],
        [], "group_stats_daily")
    top = db_read(
        lambda: db().table("group_members").select("user_id,username,first_name,message_count").eq("chat_id", chat_id).order("message_count", desc=True).limit(10).execute().data or [],
        [], "group_members")
    logs = db_read(
        lambda: db().table("moderation_logs").select("action").eq("chat_id", chat_id).gte("created_at", since).execute().data or [],
        [], "moderation_logs")
    actions = {}
    for row in logs:
        actions[row["action"]] = actions.get(row["action"], 0) + 1
    return {"daily": stats, "top_members": top, "actions": actions}


# ---------------------------------------------------------------------------
# Automation health — cron-job.org wiring and auto-delete backlog
# ---------------------------------------------------------------------------
def _soft_count(build, label: str, errors: dict) -> int:
    """Count rows for the automation panel, never failing the whole page."""
    try:
        return len(build() or [])
    except Exception as exc:  # missing table/column or network hiccup
        message = getattr(exc, "message", None) or str(exc)
        errors[label] = str(message)[:300]
        return 0


def _stale_lockdowns(rows: list) -> int:
    cutoff = datetime.now(timezone.utc) - timedelta(hours=1)
    stale = 0
    for row in rows:
        if not row.get("lockdown"):
            continue
        try:
            updated = datetime.fromisoformat(str(row.get("updated_at")).replace("Z", "+00:00"))
            if updated.tzinfo is None:
                updated = updated.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            updated = cutoff
        if updated < cutoff:
            stale += 1
    return stale


@router.get("/automation")
async def automation(uid: int = Depends(current_uid)):
    """Report whether the cron-job.org jobs are wired, and what is backing up.

    The dashboard cannot know when cron-job.org last fired, but every job the
    app relies on leaves work behind: due deletions, due scheduled posts,
    expired CAPTCHAs, expired mutes and lockdowns older than an hour. A
    non-zero backlog is proof that `/run-cleanup` is not being called, so the
    operator sees a warning instead of silently undelivered deletions.
    """
    now = datetime.now(timezone.utc)
    chat_ids = owned_group_ids(uid)
    channel_ids = [int(c["channel_id"]) for c in owned_channels(uid) if c.get("channel_id")]
    group_rows = owned_groups(uid)
    errors: dict = {}

    # owned_groups() hides read failures on purpose; probe once here so an
    # unreachable database or missing table is reported instead of looking
    # like a healthy, empty account.
    try:
        db().table("groups").select("chat_id").limit(1).execute()
    except Exception as exc:
        message = getattr(exc, "message", None) or str(exc)
        errors["groups"] = str(message)[:300]

    def scoped(table: str, column: str, build):
        if not chat_ids:
            return 0
        return _soft_count(lambda: build(db().table(table).select("id").in_(column, chat_ids)), table, errors)

    deletions_due = scoped(
        "pending_deletions", "chat_id",
        lambda q: q.lte("delete_at", now.isoformat()).limit(500).execute().data)
    deletions_queued = scoped(
        "pending_deletions", "chat_id",
        lambda q: q.limit(1000).execute().data)
    captchas_expired = scoped(
        "captcha_sessions", "chat_id",
        lambda q: q.eq("status", "pending").lte("expires_at", now.isoformat()).limit(500).execute().data)
    mutes_expired = scoped(
        "mutes", "chat_id",
        lambda q: q.eq("is_active", True).lte("mute_until", now.isoformat()).limit(500).execute().data)

    posts_due = 0
    if channel_ids:
        posts_due = _soft_count(
            lambda: db().table("scheduled_posts").select("id")
            .in_("channel_id", channel_ids).eq("status", "pending")
            .lte("scheduled_at", now.isoformat()).limit(500).execute().data,
            "scheduled_posts", errors)

    lockdowns_stale = _stale_lockdowns(group_rows)
    cron_secret = bool(os.getenv("CRON_SECRET"))
    webhook_secret = bool(os.getenv("WEBHOOK_SECRET") or BOT_TOKEN)

    warnings = []
    if not cron_secret:
        warnings.append({
            "level": "error",
            "title": "CRON_SECRET is not set",
            "detail": "Both cleanup endpoints answer 403, so nothing that runs on a "
                      "timer can ever work: no auto-delete, no scheduled posts, no "
                      "CAPTCHA expiry, no mute expiry, no lockdown release.",
        })
    if deletions_due:
        warnings.append({
            "level": "warn",
            "title": f"{deletions_due} message(s) waiting to be deleted",
            "detail": "Auto-delete saves rows in pending_deletions and waits for "
                      "/run-cleanup to remove them. Non-zero means the job is not "
                      "running (or the schedule is too slow).",
        })
    if posts_due:
        warnings.append({
            "level": "warn",
            "title": f"{posts_due} scheduled channel post(s) overdue",
            "detail": "/run-cleanup sends due channel posts. Without it they stay "
                      "pending forever.",
        })
    if captchas_expired:
        warnings.append({
            "level": "warn",
            "title": f"{captchas_expired} CAPTCHA session(s) past their deadline",
            "detail": "/run-cleanup kicks or restores unverified members when the "
                      "CAPTCHA timer runs out.",
        })
    if mutes_expired:
        warnings.append({
            "level": "warn",
            "title": f"{mutes_expired} mute(s) past their expiry",
            "detail": "/run-cleanup lifts expired mutes, so these members stay "
                      "restricted until it runs.",
        })
    if lockdowns_stale:
        warnings.append({
            "level": "warn",
            "title": f"{lockdowns_stale} group(s) locked down for over an hour",
            "detail": "Automatic lockdown release happens inside /run-cleanup.",
        })
    if errors:
        warnings.append({
            "level": "error",
            "title": "Some automation tables could not be read",
            "detail": "Run database/schema.sql in the Supabase SQL editor. "
                      + "; ".join(f"{k}: {v}" for k, v in errors.items()),
        })
    if not warnings:
        warnings.append({
            "level": "ok",
            "title": "No backlog — the cleanup job is keeping up",
            "detail": "Nothing is waiting to be deleted or sent right now.",
        })

    return {
        "status": "ok",
        "now": now.isoformat(),
        "groups": len(group_rows),
        "channels": len(channel_ids),
        "cron_secret_configured": cron_secret,
        "webhook_secret_configured": webhook_secret,
        "backlog": {
            "deletions_due": deletions_due,
            "deletions_queued": deletions_queued,
            "posts_due": posts_due,
            "captchas_expired": captchas_expired,
            "mutes_expired": mutes_expired,
            "lockdowns_stale": lockdowns_stale,
        },
        "warnings": warnings,
    }
