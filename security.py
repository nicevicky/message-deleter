"""Security primitives for GroupPilot.

Pure-standard-library helpers so they can be unit-tested without the bot's
heavy dependencies (python-telegram-bot, supabase, fastapi).

Everything here is intentionally small and auditable:

* Telegram webhook ``secret_token`` verification (constant time)
* Telegram Mini App / WebApp ``initData`` HMAC validation
* Stateless, HMAC-signed dashboard session tokens
* Safe callback-data parsing (never raises on attacker-controlled input)
* HTML escaping for values interpolated into Telegram HTML messages
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qsl

SESSION_VERSION = "v1"
MAX_INIT_DATA_AGE = 24 * 60 * 60  # Telegram recommends rejecting stale initData (24h)


# ---------------------------------------------------------------------------
# Webhook authenticity
# ---------------------------------------------------------------------------
def verify_webhook_secret(header_value: Optional[str], expected: Optional[str]) -> bool:
    """Validate the ``X-Telegram-Bot-Api-Secret-Token`` header.

    When no secret is configured the caller decides the policy; this function
    reports False so a missing secret can never be mistaken for a pass.
    """
    if not expected or not header_value:
        return False
    return hmac.compare_digest(str(header_value), str(expected))


# ---------------------------------------------------------------------------
# Telegram WebApp initData
# ---------------------------------------------------------------------------
def _init_data_secret_key(bot_token: str) -> bytes:
    # Per Telegram docs: secret_key = HMAC_SHA256(key="WebAppData", msg=bot_token)
    return hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()


def validate_init_data(
    init_data: str,
    bot_token: str,
    max_age_seconds: int = MAX_INIT_DATA_AGE,
    now: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Verify Telegram WebApp initData and return its decoded fields.

    Returns ``None`` for anything that does not verify. Never raises.
    https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app
    """
    if not init_data or not bot_token:
        return None
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = pairs.pop("hash", None)
        if not received_hash:
            return None

        data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret_key = _init_data_secret_key(bot_token)
        calculated = hmac.new(
            secret_key, data_check_string.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(calculated, received_hash):
            return None

        auth_date = int(pairs.get("auth_date", "0") or 0)
        current = int(now if now is not None else time.time())
        if auth_date <= 0 or current - auth_date > max_age_seconds:
            return None
        if auth_date - current > 300:  # clock skew guard
            return None

        user_raw = pairs.get("user")
        if not user_raw:
            return None
        user = json.loads(user_raw)
        if not isinstance(user, dict) or not isinstance(user.get("id"), int):
            return None
        return {"user": user, "auth_date": auth_date, "raw": pairs}
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Dashboard sessions (stateless HMAC token)
# ---------------------------------------------------------------------------
def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def _session_key(secret: str) -> bytes:
    return hmac.new(secret.encode("utf-8"), b"grouppilot-dashboard-session", hashlib.sha256).digest()


def issue_session(user_id: int, secret: str, ttl_seconds: int = 12 * 60 * 60) -> str:
    """Create ``v1.<uid>.<exp>.<sig>``."""
    if not secret:
        raise ValueError("session secret is required")
    payload = f"{SESSION_VERSION}.{int(user_id)}.{int(time.time()) + int(ttl_seconds)}"
    sig = hmac.new(_session_key(secret), payload.encode("utf-8"), hashlib.sha256).digest()
    return f"{payload}.{_b64e(sig)}"


def verify_session(token: str, secret: str) -> Optional[int]:
    """Return the authenticated user id, or ``None``."""
    if not token or not secret:
        return None
    try:
        parts = token.split(".")
        if len(parts) != 4 or parts[0] != SESSION_VERSION:
            return None
        uid, exp, sig = int(parts[1]), int(parts[2]), parts[3]
        if exp < int(time.time()):
            return None
        payload = f"{parts[0]}.{parts[1]}.{parts[2]}"
        expected = hmac.new(_session_key(secret), payload.encode("utf-8"), hashlib.sha256).digest()
        if not hmac.compare_digest(_b64e(expected), sig):
            return None
        return uid
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Callback data parsing
# ---------------------------------------------------------------------------
def safe_int(value: Any, default: Optional[int] = None) -> Optional[int]:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def split_callback(data: Optional[str], max_parts: int = 8) -> Tuple[str, list]:
    """Split callback data defensively.

    Returns ``(prefix, [numeric_or_text parts])``. Never raises; malformed
    input yields an empty prefix and no parts so handlers can bail out.
    """
    if not data or not isinstance(data, str):
        return "", []
    parts = data.split("_", max_parts)
    return parts[0], parts[1:]


# ---------------------------------------------------------------------------
# Text safety
# ---------------------------------------------------------------------------
_HTML_ESCAPE = {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}


def escape_html(value: Any) -> str:
    text = "" if value is None else str(value)
    return "".join(_HTML_ESCAPE.get(ch, ch) for ch in text)


_URL_RE = re.compile(
    r"(?i)\b(?:https?://|www\.|t\.me/|telegram\.me/)[^\s<>()\[\]{}\"']+"
)
_DOMAIN_RE = re.compile(r"(?i)^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")


def extract_urls(text: Optional[str]) -> list:
    if not text:
        return []
    return [m.group(0).rstrip(".,;:!?)") for m in _URL_RE.finditer(text)]


def normalize_domain(value: str) -> Optional[str]:
    """Return a bare lowercase hostname, or ``None`` if it is not a domain."""
    if not value:
        return None
    candidate = str(value).strip().lower()
    candidate = re.sub(r"^[a-z]+://", "", candidate)
    candidate = candidate.split("/", 1)[0].split("@")[-1].split(":", 1)[0]
    candidate = candidate.strip(".")
    if candidate.startswith("www."):
        candidate = candidate[4:]
    if not _DOMAIN_RE.match(candidate):
        return None
    return candidate


def domain_from_url(url: str) -> Optional[str]:
    return normalize_domain(url)


def is_probable_phishing(url: str) -> bool:
    """Cheap heuristics for lookalike / credential-harvest hosts."""
    domain = domain_from_url(url)
    if not domain:
        return False
    labels = domain.split(".")
    # exact brand in a non-registrable subdomain, e.g. telegram.com.verify.xyz
    brands = {
        "telegram", "telegramm", "telegrm", "tlgrm", "whatsapp", "instagram",
        "facebook", "binance", "coinbase", "metamask", "trustwallet", "paypal",
        "steamcommunity", "airdrop", "giveaway",
    }
    if any(label in brands for label in labels[:-2]):
        return True
    if len(labels) > 4:
        return True
    if re.search(r"(?i)(login|verify|wallet|seed|claim|airdrop|gift|bonus)", domain):
        return True
    if re.search(r"\d{4,}", labels[0]):
        return True
    return False


def parse_duration_seconds(value: str, default: int = 0) -> int:
    """Parse ``30``, ``30s``, ``10m``, ``2h``, ``1d``, ``1w`` safely."""
    try:
        text = str(value).strip().lower()
        if not text:
            return default
        units = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
        if text[-1] in units:
            amount = int(text[:-1])
            seconds = amount * units[text[-1]]
        else:
            seconds = int(text) * 60
        if seconds < 0:
            return default
        return seconds
    except (TypeError, ValueError, IndexError):
        return default
