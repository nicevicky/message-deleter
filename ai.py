"""Gemini client for GroupPilot.

One small module for every AI call, so the model name, retry/fallback policy,
system prompt and message splitting live in one auditable place.

2026 notes
----------
* The default is ``gemini-3.8-flash`` (stable, September 2026). Google routes
  retired 2.5 requests automatically, but we name a current model explicitly.
* Gemini 3.8 removed sampling parameters, so we never send ``temperature`` to
  it. Only ``maxOutputTokens`` and an optional ``responseMimeType`` are used.
* A reply is only "complete" when ``finishReason`` is not ``MAX_TOKENS``. When
  it is, we ask the model to continue exactly where it stopped and join the
  parts. This is what stops half-sentenced moderation answers.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, List, Optional

DEFAULT_MODEL = (os.getenv("GEMINI_MODEL") or "gemini-3.8-flash").strip()
FALLBACK_MODELS = ("gemini-3.8-flash", "gemini-3.5-flash-lite", "gemini-2.5-flash")
API_ROOT = "https://generativelanguage.googleapis.com/v1beta/models"

# Telegram caps a message at 4096 characters. Leave headroom for HTML entities.
TELEGRAM_LIMIT = 4096
SAFE_LIMIT = 3800

MODERATOR_SYSTEM_PROMPT = """You are GroupPilot's moderation copilot for Telegram community administrators.

How to answer:
- Deliver the COMPLETE answer. Never stop mid-sentence, mid-list or mid-code-block.
- Be direct and practical. No filler, no "as an AI", no restating the question.
- When asked for a rule, warning, announcement or policy, return ready-to-paste text.
- Prefer short paragraphs and flat lists. Long answers are fine when the task needs them.
- Format for Telegram: use only <b>, <i>, <u>, <s>, <code>, <pre> and <a href="...">. \
Escape literal < and > as &lt; and &gt;. Never use Markdown asterisks or backticks for emphasis.
- If a request needs a moderation decision, state the risk, the recommended action, \
and a one-line reason an admin can paste into the log.
- Never invent member counts, usernames, logs or settings. If you were not given the data, \
say what you would need and how to get it in this bot.
- You cannot execute Telegram actions; you advise the human moderator."""

CLASSIFIER_PROMPT = """You are a Telegram group moderation classifier. Classify the message for
spam, scam, phishing, fraudulent giveaway or malicious advertising.
Reply with strict JSON only, no markdown:
{"spam": true|false, "confidence": 0.0-1.0, "category": "short label", "reason": "under 120 chars"}"""


# ---------------------------------------------------------------------------
# Model selection & prompt helpers
# ---------------------------------------------------------------------------
def candidate_models(model: Optional[str] = None) -> List[str]:
    """Configured model first, then known-good 2026 fallbacks, de-duplicated."""
    ordered = [model or DEFAULT_MODEL, *FALLBACK_MODELS]
    seen: List[str] = []
    for name in ordered:
        name = (name or "").strip()
        if name and name not in seen:
            seen.append(name)
    return seen


def build_prompt(question: str, context: Optional[Dict[str, Any]] = None) -> str:
    """Attach only the context we actually hold; never fabricate group data."""
    lines = [question.strip()]
    if context:
        facts = []
        for key, value in context.items():
            if value in (None, "", [], {}):
                continue
            facts.append(f"- {key}: {value}")
        if facts:
            lines.append("\nVerified context (server data, use it when relevant):")
            lines.extend(facts)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------
async def _call_model(
    client: Any,
    api_key: str,
    model: str,
    prompt: str,
    system: Optional[str],
    max_output_tokens: int,
    json_mode: bool,
    continuation_rounds: int,
) -> Optional[str]:
    contents: List[Dict[str, Any]] = [{"role": "user", "parts": [{"text": prompt}]}]
    generation: Dict[str, Any] = {"maxOutputTokens": int(max_output_tokens)}
    if json_mode:
        generation["responseMimeType"] = "application/json"

    collected: List[str] = []
    for round_index in range(max(0, continuation_rounds) + 1):
        payload: Dict[str, Any] = {"contents": contents, "generationConfig": generation}
        if system:
            payload["systemInstruction"] = {"parts": [{"text": system}]}
        try:
            response = await client.post(
                f"{API_ROOT}/{model}:generateContent",
                headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                json=payload,
            )
        except Exception:
            return None
        if response.status_code != 200:
            # A retired/unknown model must fall through to the next candidate.
            return None
        try:
            body = response.json()
        except Exception:
            return None
        candidate = (body.get("candidates") or [{}])[0]
        parts = (candidate.get("content") or {}).get("parts") or []
        piece = "".join(part.get("text", "") for part in parts).strip()
        if not piece:
            return None
        collected.append(piece)
        if candidate.get("finishReason") != "MAX_TOKENS" or round_index >= continuation_rounds:
            break
        contents = contents + [
            {"role": "model", "parts": [{"text": piece}]},
            {
                "role": "user",
                "parts": [
                    {
                        "text": (
                            "Continue exactly where you stopped. Do not repeat anything, "
                            "do not restart, and do not add a summary. Finish the answer."
                        )
                    }
                ],
            },
        ]
    return "".join(collected).strip() or None


async def generate(
    api_key: Optional[str],
    prompt: str,
    *,
    system: Optional[str] = MODERATOR_SYSTEM_PROMPT,
    model: Optional[str] = None,
    max_output_tokens: int = 4096,
    timeout: float = 45.0,
    json_mode: bool = False,
    continuation_rounds: int = 2,
) -> Optional[str]:
    """Return the full text, continuing across MAX_TOKENS, or ``None``."""
    if not api_key or not prompt:
        return None
    try:
        import httpx

        async with httpx.AsyncClient(timeout=timeout) as client:
            for name in candidate_models(model):
                text = await _call_model(
                    client, api_key, name, prompt, system,
                    max_output_tokens, json_mode, continuation_rounds,
                )
                if text:
                    return text
    except Exception:
        return None
    return None


def parse_json_reply(raw: Optional[str]) -> Optional[dict]:
    """Read a JSON object out of a model reply, tolerating code fences."""
    if not raw:
        return None
    text = raw.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.MULTILINE).strip()
    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else None
    except Exception:
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if not match:
            return None
        try:
            value = json.loads(match.group(0))
            return value if isinstance(value, dict) else None
        except Exception:
            return None


async def generate_json(
    api_key: Optional[str],
    prompt: str,
    *,
    model: Optional[str] = None,
    max_output_tokens: int = 400,
    timeout: float = 12.0,
) -> Optional[dict]:
    raw = await generate(
        api_key, prompt, system=None, model=model,
        max_output_tokens=max_output_tokens, timeout=timeout,
        json_mode=True, continuation_rounds=0,
    )
    return parse_json_reply(raw)


async def classify(text: str, api_key: Optional[str], model: Optional[str] = None) -> Optional[dict]:
    """Spam/classification verdict with clamped confidence, or ``None``."""
    if not api_key or not text or len(text.strip()) < 5:
        return None
    data = await generate_json(
        api_key, CLASSIFIER_PROMPT + "\n\nMessage:\n" + text[:4000], model=model
    )
    if not data:
        return None
    try:
        confidence = max(0.0, min(1.0, float(data.get("confidence", 0))))
    except (TypeError, ValueError):
        return None
    return {
        "spam": bool(data.get("spam")),
        "confidence": confidence,
        "category": str(data.get("category", "unknown"))[:64],
        "reason": str(data.get("reason", ""))[:200],
    }


async def answer(
    api_key: Optional[str],
    question: str,
    *,
    context: Optional[Dict[str, Any]] = None,
    model: Optional[str] = None,
    max_output_tokens: int = 4096,
) -> Optional[str]:
    return await generate(
        api_key, build_prompt(question, context),
        system=MODERATOR_SYSTEM_PROMPT, model=model,
        max_output_tokens=max_output_tokens,
    )


# ---------------------------------------------------------------------------
# Telegram-safe splitting
# ---------------------------------------------------------------------------
def _avoid_breaking_markup(window: str, cut: int) -> int:
    """Never cut inside a ``<tag>`` or an HTML entity."""
    if cut <= 0:
        return 0
    last_open = window.rfind("<")
    last_close = window.rfind(">")
    if last_open > last_close:
        cut = min(cut, last_open)
    last_amp = window.rfind("&")
    if last_amp != -1 and window.rfind(";") < last_amp and cut - last_amp <= 8:
        cut = min(cut, last_amp)
    return max(1, cut)


def _balance_code_fences(chunk: str) -> str:
    """Close an unterminated ``` block so Telegram HTML stays valid."""
    if chunk.count("```") % 2 == 1:
        return chunk.rstrip() + "\n```"
    return chunk


def split_for_telegram(text: str, limit: int = SAFE_LIMIT) -> List[str]:
    """Split text into ordered chunks that each fit a Telegram message.

    Prefers paragraph, then line, then sentence, then word boundaries so a
    reply is never cut mid-word. Fenced code blocks are closed and reopened.
    """
    text = (text or "").strip()
    if not text:
        return []
    limit = max(200, int(limit))
    chunks: List[str] = []
    remaining = text
    reopen_fence = False

    while len(remaining) > limit:
        prefix = "```\n" if reopen_fence else ""
        budget = limit - len(prefix)
        window = remaining[:budget]
        candidates = [
            window.rfind("\n\n"),
            window.rfind("\n"),
            window.rfind(". "),
            window.rfind("? "),
            window.rfind("! "),
            window.rfind(" "),
        ]
        cut = max(candidates)
        if cut < budget // 2:
            cut = budget
        cut = _avoid_breaking_markup(window, cut)
        chunk = remaining[:cut].rstrip()
        if not chunk:
            chunk = remaining[:budget]
            cut = len(chunk)
        chunk = _balance_code_fences(prefix + chunk)
        chunks.append(chunk)
        reopen_fence = chunk.count("```") % 2 == 1
        remaining = remaining[cut:].lstrip()

    tail = ("```\n" if reopen_fence else "") + remaining
    if tail.strip():
        chunks.append(_balance_code_fences(tail))
    return chunks
