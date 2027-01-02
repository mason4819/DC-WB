"""AI replies: Google Gemini first, then GroqCloud, then Cloudflare Workers AI.

A provider without keys is skipped. One that fails is skipped for COOLDOWN_SECONDS.
"""

import asyncio
import logging
import time
from typing import Optional

import aiohttp

import config
from utils import remote
from utils.persona import SYSTEM_PROMPT

log = logging.getLogger(__name__)

COOLDOWN_SECONDS = 60
MAX_TOKENS = 2048  # includes the hidden reasoning of some models
TIMEOUT = aiohttp.ClientTimeout(total=25)

_down_until: dict[str, float] = {}


async def _post(url: str, headers: dict, body: dict) -> dict:
    async with remote._get_session().post(url, headers=headers, json=body, timeout=TIMEOUT) as response:
        if response.status != 200:
            raise RuntimeError(f"HTTP {response.status}")
        return await response.json(content_type=None)


async def _gemini(messages: list[dict]) -> str:
    body = {
        "system_instruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": [
            {"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]}
            for m in messages
        ],
        "generationConfig": {"maxOutputTokens": MAX_TOKENS},
    }
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{config.GEMINI_MODEL}:generateContent"
    data = await _post(url, {"x-goog-api-key": config.GEMINI_API_KEY}, body)
    parts = data["candidates"][0]["content"]["parts"]
    return "".join(p.get("text", "") for p in parts if not p.get("thought"))


async def _openai_style(url: str, key: str, body: dict) -> str:
    data = await _post(url, {"Authorization": f"Bearer {key}"}, body)
    return data["choices"][0]["message"]["content"] or ""


async def _groq(messages: list[dict]) -> str:
    body = {
        "model": config.GROQ_MODEL,
        "messages": [{"role": "system", "content": SYSTEM_PROMPT}, *messages],
        "max_completion_tokens": MAX_TOKENS,
    }
    if "gpt-oss" in config.GROQ_MODEL:
        body.update(reasoning_effort="low", include_reasoning=False)
    return await _openai_style("https://api.groq.com/openai/v1/chat/completions", config.GROQ_API_KEY, body)


async def _cloudflare(messages: list[dict]) -> str:
    url = f"https://api.cloudflare.com/client/v4/accounts/{config.CLOUDFLARE_ACCOUNT_ID}/ai/v1/chat/completions"
    body = {
        "model": config.CLOUDFLARE_MODEL,
        "messages": [{"role": "system", "content": SYSTEM_PROMPT}, *messages],
        "max_tokens": MAX_TOKENS,
    }
    return await _openai_style(url, config.CLOUDFLARE_API_TOKEN, body)


def _providers() -> list[tuple]:
    return [
        ("Gemini", bool(config.GEMINI_API_KEY), _gemini),
        ("Groq", bool(config.GROQ_API_KEY), _groq),
        ("Cloudflare", bool(config.CLOUDFLARE_ACCOUNT_ID and config.CLOUDFLARE_API_TOKEN), _cloudflare),
    ]


def is_enabled() -> bool:
    return any(ready for _, ready, _ in _providers())


async def reply(messages: list[dict]) -> Optional[str]:
    """The first provider that answers wins. None = none of them could."""
    for name, ready, ask in _providers():
        if not ready or time.monotonic() < _down_until.get(name, 0):
            continue
        try:
            text = (await ask(messages)).strip()
            if text:
                return text
            log.warning("%s returned an empty answer", name)
        except (
            aiohttp.ClientError,
            asyncio.TimeoutError,
            RuntimeError,
            ValueError,
            KeyError,
            IndexError,
            TypeError,
        ) as exc:
            log.warning("%s failed (%s)", name, exc if type(exc) is RuntimeError else type(exc).__name__)
            _down_until[name] = time.monotonic() + COOLDOWN_SECONDS
    return None
