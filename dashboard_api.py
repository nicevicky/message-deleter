"""Authenticated JSON API for the GroupPilot web dashboard.

Replaces the old practice of shipping a Supabase service-role key to the
browser. The browser now talks only to these endpoints, authenticated with a
Telegram-WebApp-verified, HMAC-signed session token.

Every query is scoped to groups/channels the authenticated Telegram user
actually added to the bot. Client-supplied chat ids are never trusted without
an ownership check.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field
from supabase import create_client

import security

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
SESSION_SECRET = (
    os.getenv("DASHBOARD_SESSION_SECRET")
    or os.getenv("TELEGRAM_BOT_TOKEN")
    or ""
)

router = APIRouter(prefix="/api", tags=["dashboard"])

supabase = create_client(SUPABASE_URL, SUPABASE_KEY) if SUPABASE_URL and SUPABASE_KEY else None


def db():
    if supabase is None:
        raise HTTPException(status_code=503, detail="Database is not configured")
    return supabase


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
            counts["warnings"] = (
                db().table("warnings").select("id", count="exact").in_("chat_id", ids).execute().count or 0
            )
            counts["bans"] = (
                db().table("bans").select("id", count="exact").in_("chat_id", ids)
                .eq("is_active", True).execute().count or 0
            )
            counts["mutes"] = (
                db().table("mutes").select("id", count="exact").in_("chat_id", ids)
                .eq("is_active", True).execute().count or 0
            )
            counts["pending_reports"] = (
                db().table("reports").select("id", count="exact").in_("chat_id", ids)
                .eq("status", "pending").execute().count or 0
            )
            counts["pending_joins"] = (
                db().table("join_requests").select("id", count="exact").in_("chat_id", ids)
                .eq("status", "pending").execute().count or 0
            )
            recent = (
                db().table("moderation_logs").select("*").in_("chat_id", ids)
                .order("created_at", desc=True).limit(12).execute().data or []
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Database error: {exc}") from exc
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
    try:
        db().table("groups").update(data).eq("chat_id", chat_id).execute()
        db().table("moderation_logs").insert({
            "chat_id": chat_id, "actor_id": uid, "action": "settings_updated",
            "metadata": {"fields": sorted(data.keys())},
        }).execute()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Database error: {exc}") from exc
    return {"status": "ok", "updated": sorted(data.keys())}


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
        raise HTTPException(status_code=502, detail=f"Database error: {exc}") from exc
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
        raise HTTPException(status_code=502, detail=f"Database error: {exc}") from exc
    return {"status": "ok"}


@router.get("/moderation")
async def moderation(limit: int = Query(default=50, ge=1, le=200), uid: int = Depends(current_uid)):
    ids = owned_group_ids(uid)
    if not ids:
        return {"warnings": [], "bans": [], "mutes": []}
    try:
        warnings = db().table("warnings").select("*").in_("chat_id", ids).order("warned_at", desc=True).limit(limit).execute().data or []
        bans = db().table("bans").select("*").in_("chat_id", ids).eq("is_active", True).order("banned_at", desc=True).limit(limit).execute().data or []
        mutes = db().table("mutes").select("*").in_("chat_id", ids).eq("is_active", True).order("muted_at", desc=True).limit(limit).execute().data or []
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Database error: {exc}") from exc
    return {"warnings": warnings, "bans": bans, "mutes": mutes}


class ModerationAction(BaseModel):
    chat_id: int
    user_id: int


@router.post("/moderation/{action}")
async def moderation_action(action: str, body: ModerationAction, uid: int = Depends(current_uid)):
    if action not in ("unban", "unmute"):
        raise HTTPException(status_code=400, detail="Unsupported action")
    require_group(uid, body.chat_id)
    if action == "unban":
        ok = await _telegram("unbanChatMember", {"chat_id": body.chat_id, "user_id": body.user_id, "only_if_banned": True})
    else:
        ok = await _telegram("restrictChatMember", {
            "chat_id": body.chat_id, "user_id": body.user_id,
            "permissions": {"can_send_messages": True, "can_send_photos": True,
                            "can_send_videos": True, "can_send_documents": True,
                            "can_send_audios": True, "can_send_polls": True,
                            "can_send_voice_notes": True, "can_send_video_notes": True},
        })
    if not ok:
        raise HTTPException(status_code=502, detail="Telegram rejected the action")
    try:
        if action == "unban":
            db().table("bans").update({"is_active": False}).eq("chat_id", body.chat_id).eq("user_id", body.user_id).execute()
        else:
            db().table("mutes").update({"is_active": False}).eq("chat_id", body.chat_id).eq("user_id", body.user_id).execute()
        db().table("moderation_logs").insert({
            "chat_id": body.chat_id, "actor_id": uid, "target_id": body.user_id,
            "action": action,
        }).execute()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Database error: {exc}") from exc
    return {"status": "ok"}


@router.get("/reports")
async def reports(uid: int = Depends(current_uid)):
    ids = owned_group_ids(uid)
    if not ids:
        return {"reports": []}
    try:
        rows = db().table("reports").select("*").in_("chat_id", ids).order("reported_at", desc=True).limit(100).execute().data or []
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Database error: {exc}") from exc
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
        raise HTTPException(status_code=502, detail=f"Database error: {exc}") from exc
    return {"status": "ok"}


@router.get("/join-requests")
async def join_requests(uid: int = Depends(current_uid)):
    ids = owned_group_ids(uid)
    if not ids:
        return {"requests": []}
    try:
        rows = db().table("join_requests").select("*").in_("chat_id", ids).eq("status", "pending").order("requested_at", desc=True).limit(100).execute().data or []
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Database error: {exc}") from exc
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


@router.get("/channels")
async def channels(uid: int = Depends(current_uid)):
    return {"channels": owned_channels(uid)}


@router.get("/analytics/{chat_id}")
async def analytics(chat_id: int, uid: int = Depends(current_uid)):
    require_group(uid, chat_id)
    since = (datetime.now(timezone.utc).date() - timedelta(days=29)).isoformat()
    try:
        stats = db().table("group_stats_daily").select("*").eq("chat_id", chat_id).gte("day", since).order("day").execute().data or []
        top = db().table("group_members").select("user_id,username,first_name,message_count").eq("chat_id", chat_id).order("message_count", desc=True).limit(10).execute().data or []
        logs = db().table("moderation_logs").select("action").eq("chat_id", chat_id).gte("created_at", since).execute().data or []
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Database error: {exc}") from exc
    actions = {}
    for row in logs:
        actions[row["action"]] = actions.get(row["action"], 0) + 1
    return {"daily": stats, "top_members": top, "actions": actions}
