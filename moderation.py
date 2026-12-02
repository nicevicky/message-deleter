"""Moderation engine for GroupPilot.

Pure helpers (flood/raid windows, spam scoring) plus an optional async AI
classifier. Rule-based checks always run first; AI can only *flag* a message
for administrator review, never punish on its own.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections import defaultdict, deque
from typing import Deque, Dict, List, Optional, Tuple

import security


# ---------------------------------------------------------------------------
# Sliding-window trackers
# ---------------------------------------------------------------------------
class FloodTracker:
    """Per-(chat,user) sliding window of (timestamp, normalised text)."""

    def __init__(self, max_keys: int = 20_000) -> None:
        self._events: Dict[Tuple[int, int], Deque[Tuple[float, str]]] = defaultdict(deque)
        self._max_keys = max_keys

    def hit(self, chat_id: int, user_id: int, text: str, limit: int, window: int) -> Tuple[int, bool]:
        """Record a message. Returns (count_in_window, repeated_text).

        ``repeated_text`` is True when the exact same normalised text was sent
        at least 3 times inside the window.
        """
        now = time.monotonic()
        cutoff = now - max(1, int(window))
        key = (int(chat_id), int(user_id))
        bucket = self._events[key]
        while bucket and bucket[0][0] < cutoff:
            bucket.popleft()
        normalized = re.sub(r"\s+", " ", (text or "").strip().lower())[:512]
        bucket.append((now, normalized))

        count = len(bucket)
        repeated = bool(normalized) and sum(1 for _, t in bucket if t == normalized) >= 3

        # Bound memory in long-running processes.
        if len(self._events) > self._max_keys:
            for old_key in list(self._events)[: self._max_keys // 4]:
                self._events.pop(old_key, None)
        return count, repeated

    def clear(self, chat_id: int, user_id: int) -> None:
        self._events.pop((int(chat_id), int(user_id)), None)


class RaidTracker:
    """Per-chat sliding window of join timestamps."""

    def __init__(self, max_keys: int = 5_000) -> None:
        self._joins: Dict[int, Deque[float]] = defaultdict(deque)
        self._max_keys = max_keys

    def record(self, chat_id: int, window: int) -> int:
        now = time.monotonic()
        cutoff = now - max(1, int(window))
        bucket = self._joins[int(chat_id)]
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        bucket.append(now)
        if len(self._joins) > self._max_keys:
            for old_key in list(self._joins)[: self._max_keys // 4]:
                self._joins.pop(old_key, None)
        return len(bucket)

    def reset(self, chat_id: int) -> None:
        self._joins.pop(int(chat_id), None)


flood_tracker = FloodTracker()
raid_tracker = RaidTracker()


# ---------------------------------------------------------------------------
# Rule-based spam scoring
# ---------------------------------------------------------------------------
SCAM_TERMS = {
    "airdrop", "presale", "giveaway", "free crypto", "double your", "seed phrase",
    "wallet connect", "connect wallet", "claim reward", "claim your", "usdt",
    "investment plan", "guaranteed profit", "signal group", "pump", "dm me",
    "click here", "limited offer", "only today", "telegram support", "account suspended",
    "verify your account", "unusual login", "customer support", "official support",
}
SHORTENERS = {
    "bit.ly", "tinyurl.com", "t.co", "goo.gl", "cutt.ly", "rb.gy", "is.gd",
    "shorturl.at", "rebrand.ly", "tiny.cc", "ow.ly", "buff.ly",
}
AD_TERMS = {"join my channel", "join our channel", "subscribe", "promo", "promotion", "advertising"}

_EMOJI_RE = re.compile(
    "[" "\U0001F000-\U0001FAFF" "\U00002600-\U000027BF" "\U0001F1E6-\U0001F1FF" "]+"
)


def normalize_text(text: Optional[str]) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip().lower()


def score_spam(
    text: Optional[str],
    trusted_domains: Optional[set] = None,
    blocked_domains: Optional[set] = None,
    forwarded: bool = False,
) -> Tuple[float, List[str]]:
    """Return a 0..1 heuristic spam score and human-readable reasons.

    This is intentionally conservative: only a score >= 0.75 should trigger an
    automatic deletion, and the caller decides the policy.
    """
    trusted_domains = trusted_domains or set()
    blocked_domains = blocked_domains or set()
    body = normalize_text(text)
    urls = security.extract_urls(text)
    domains = [d for d in (security.domain_from_url(u) for u in urls) if d]
    reasons: List[str] = []
    score = 0.0

    if blocked_domains and any(d in blocked_domains or any(d.endswith("." + b) for b in blocked_domains) for d in domains):
        score += 0.8
        reasons.append("blocked domain")

    untrusted = [d for d in domains if d not in trusted_domains]
    if len(untrusted) >= 3:
        score += 0.35
        reasons.append("multiple links")
    if any(d in SHORTENERS for d in domains):
        score += 0.3
        reasons.append("link shortener")

    hits = sorted({term for term in SCAM_TERMS if term in body})
    if hits:
        score += min(0.45, 0.15 * len(hits))
        reasons.append("scam keywords: " + ", ".join(hits[:4]))

    if re.search(r"(?i)(t\.me/\+|t\.me/joinchat)", body):
        score += 0.2
        reasons.append("invite link")

    if forwarded:
        score += 0.15
        reasons.append("forwarded advertisement")

    emojis = _EMOJI_RE.findall(text or "")
    emoji_chars = sum(len(e) for e in emojis)
    if emoji_chars >= 12:
        score += 0.25
        reasons.append("emoji flood")
    if len(body) > 20 and sum(ch.isupper() for ch in text or "") / max(1, len(text or "")) > 0.7:
        score += 0.2
        reasons.append("all caps")
    if any(term in body for term in AD_TERMS) and urls:
        score += 0.2
        reasons.append("advertisement with link")

    # Lookalike / phishing hosts are strong signals.
    if any(security.is_probable_phishing(u) for u in urls):
        score += 0.4
        reasons.append("suspicious hostname")

    return min(1.0, round(score, 2)), reasons


# ---------------------------------------------------------------------------
# Optional AI review (never blocks the event loop, never auto-punishes)
# ---------------------------------------------------------------------------
AI_PROMPT = (
    "You are a Telegram group moderation classifier. Classify the message for "
    "spam, scam, phishing, fraudulent giveaway or malicious advertising. "
    "Reply with strict JSON only: "
    '{"spam": true|false, "confidence": 0.0-1.0, "category": "short label", '
    '"reason": "under 120 chars"}. Do not include markdown.'
)


async def ai_classify(
    text: str,
    api_key: Optional[str],
    model: str = "gemini-2.5-flash",
    timeout: float = 8.0,
) -> Optional[dict]:
    """Return ``{spam, confidence, category, reason}`` or None on any failure."""
    if not api_key or not text or len(text) < 5:
        return None
    try:
        import httpx  # imported lazily so the pure helpers stay dependency-free

        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent"
        )
        payload = {
            "contents": [{"parts": [{"text": AI_PROMPT + "\n\nMessage:\n" + text[:4000]}]}],
            "generationConfig": {"maxOutputTokens": 160, "temperature": 0.1},
        }
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                url,
                headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                json=payload,
            )
        if resp.status_code != 200:
            return None
        raw = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
        raw = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.MULTILINE).strip()
        data = json.loads(raw)
        confidence = float(data.get("confidence", 0))
        return {
            "spam": bool(data.get("spam")),
            "confidence": max(0.0, min(1.0, confidence)),
            "category": str(data.get("category", "unknown"))[:64],
            "reason": str(data.get("reason", ""))[:200],
        }
    except (asyncio.TimeoutError, Exception):
        return None


def should_autodelete(score: float, threshold: float = 0.75) -> bool:
    return score >= threshold
