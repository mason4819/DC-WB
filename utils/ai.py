"""AI replies: Google Gemini first, then GroqCloud, then Cloudflare Workers AI.

A provider without keys is skipped. One that fails is skipped for COOLDOWN_SECONDS.
"""

import asyncio
import datetime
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

TAIPEI = datetime.timezone(datetime.timedelta(hours=8), "Asia/Taipei")  # Taiwan has no daylight saving


def system_prompt(now: Optional[datetime.datetime] = None) -> str:
    """The persona plus the current Taipei time, rebuilt for every request."""
    now = (now or datetime.datetime.now(TAIPEI)).astimezone(TAIPEI)
    weekday = "一二三四五六日"[now.weekday()]
    return (
        f"{SYSTEM_PROMPT}\n\n【目前時間】\n"
        f"台北時間（Asia/Taipei，UTC+8）：{now.year} 年 {now.month} 月 {now.day} 日（星期{weekday}）{now:%H:%M}。\n"
        "需要日期、時間、星期或天數時以此為準，問候與反應也要符合現在的時段。沒被問到時不必特地報時。"
    )


async def _post(url: str, headers: dict, body: dict) -> dict:
    async with remote._get_session().post(url, headers=headers, json=body, timeout=TIMEOUT) as response:
        if response.status != 200:
            raise RuntimeError(f"HTTP {response.status}")
        return await response.json(content_type=None)


async def _gemini(messages: list[dict]) -> str:
    body = {
        "system_instruction": {"parts": [{"text": system_prompt()}]},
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
        "messages": [{"role": "system", "content": system_prompt()}, *messages],
        "max_completion_tokens": MAX_TOKENS,
    }
    if "gpt-oss" in config.GROQ_MODEL:
        body.update(reasoning_effort="low", include_reasoning=False)
    return await _openai_style("https://api.groq.com/openai/v1/chat/completions", config.GROQ_API_KEY, body)


async def _cloudflare(messages: list[dict]) -> str:
    url = f"https://api.cloudflare.com/client/v4/accounts/{config.CLOUDFLARE_ACCOUNT_ID}/ai/v1/chat/completions"
    body = {
        "model": config.CLOUDFLARE_MODEL,
        "messages": [{"role": "system", "content": system_prompt()}, *messages],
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


def with_time(messages: list[dict]) -> list[dict]:
    """Also put the time right next to the question: models often overlook the end of a long system prompt."""
    now = datetime.datetime.now(TAIPEI)
    stamp = f"〔系統資訊：現在是台北時間 {now:%Y-%m-%d %H:%M}，星期{'一二三四五六日'[now.weekday()]}〕"
    last = messages[-1]
    return [*messages[:-1], {**last, "content": f"{stamp}\n{last['content']}"}]


async def reply(messages: list[dict]) -> Optional[str]:
    """The first provider that answers wins. None = none of them could."""
    messages = with_time(messages)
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