"""Licence keys and the advanced features they unlock.

A key looks like XXXXXX-XXXXXX-XXXXXX-XXX (letters and digits). Keys are one-time: the first
server that uses one gets the advanced features and the key is deleted at once. Keys are added
by the bot owner (back office, or straight into the license_keys table).

Everything a server may customise once it is active is read through the small helpers below, so
the rest of the bot never has to know the rules, and a server without the features behaves
exactly as before.
"""
import random
import re
import secrets
import time
from typing import Optional

import database

KEY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"        # no 0/O/1/I, so keys are easy to read out loud
GROUPS = (6, 6, 6, 3)
KEY_PATTERN = re.compile(r"^[A-Z0-9]{6}-[A-Z0-9]{6}-[A-Z0-9]{6}-[A-Z0-9]{3}$")
CONTACT = "@mason48191（Discord）"

# What the advanced features are (shown in the /設定 panel).
FEATURES = (
    "自動身分組上限提高到 25 個",
    "自訂歡迎圖片的標題與副標題文字",
    "自訂歡迎嵌入訊息的顏色",
    "隨機歡迎詞：準備多則歡迎訊息，每位新成員隨機收到一則",
)
MAX_TITLE = 16
MAX_SUBTITLE = 30
MAX_EXTRA_MESSAGES = 5
DEFAULT_TITLE = "WELCOME"
DEFAULT_SUBTITLE = "歡迎加入 {server}"


# ---------------------------------------------------------------- key format
def generate_key() -> str:
    return "-".join("".join(secrets.choice(KEY_ALPHABET) for _ in range(size)) for size in GROUPS)


def normalise(text: str) -> Optional[str]:
    """Turn what someone typed into the canonical key, or None if it cannot be a key."""
    compact = re.sub(r"[\s\-_]", "", text or "").upper()
    if len(compact) != sum(GROUPS) or not compact.isalnum() or not compact.isascii():
        return None
    parts, start = [], 0
    for size in GROUPS:
        parts.append(compact[start:start + size])
        start += size
    key = "-".join(parts)
    return key if KEY_PATTERN.match(key) else None


def extract_keys(text: str) -> tuple[list[str], int]:
    """Keys found in pasted text (one per line, or separated by spaces or commas), plus how many pieces were rejected."""
    keys, bad = [], 0
    for piece in re.split(r"[\s,;]+", text or ""):
        if not piece:
            continue
        key = normalise(piece)
        if key:
            keys.append(key)
        else:
            bad += 1
    return list(dict.fromkeys(keys)), bad


# ---------------------------------------------------------------- guessing protection
class Throttle:
    """Stops someone from guessing keys: after too many wrong tries, they wait a while."""

    def __init__(self, limit: int = 5, window: int = 900, lock: int = 900) -> None:
        self.limit, self.window, self.lock = limit, window, lock
        self._fails: dict[int, list[float]] = {}
        self._locked: dict[int, float] = {}

    def wait(self, user_id: int) -> int:
        """Seconds this user still has to wait (0 = may try)."""
        until = self._locked.get(user_id, 0.0)
        left = until - time.monotonic()
        if left > 0:
            return int(left) + 1
        self._locked.pop(user_id, None)
        return 0

    def fail(self, user_id: int) -> None:
        now = time.monotonic()
        recent = [t for t in self._fails.get(user_id, []) if now - t < self.window] + [now]
        if len(recent) >= self.limit:
            self._locked[user_id] = now + self.lock
            recent = []
        self._fails[user_id] = recent
        if len(self._fails) > 2000:               # never grow without limit
            self._fails = {k: v for k, v in self._fails.items() if v and now - v[-1] < self.window}

    def success(self, user_id: int) -> None:
        self._fails.pop(user_id, None)


throttle = Throttle()


# ---------------------------------------------------------------- activation
async def activate(guild_id: int, user_id: int, raw: str) -> tuple[bool, str]:
    """Try to activate a server with typed-in text. Returns (success, message for the person)."""
    wait = throttle.wait(user_id)
    if wait:
        return False, f"輸入錯誤的次數太多了，請 {max(1, wait // 60)} 分鐘後再試。"
    key = normalise(raw)
    if key is None:
        throttle.fail(user_id)
        return False, "序號格式不正確。格式是 XXXXXX-XXXXXX-XXXXXX-XXX（英文字母和數字）。"
    result = await database.redeem_key(guild_id, user_id, key)
    if result == "already":
        return False, "這個伺服器已經啟用過進階功能了，不需要再輸入序號。"
    if result == "invalid":
        throttle.fail(user_id)
        return False, f"這組序號無效，或已經被使用過。取得序號請聯絡 {CONTACT}。"
    throttle.success(user_id)
    return True, "已啟用這個伺服器的進階功能。這組序號已經作廢，只能使用一次。到 /設定 的「進階功能」可以查看與設定。"


# ---------------------------------------------------------------- what the features change
async def autorole_limit(guild_id: int) -> int:
    return database.PREMIUM_MAX_AUTOROLES if await database.is_premium(guild_id) else database.MAX_AUTOROLES


async def embed_colour(guild_id: int, theme_colour: int) -> int:
    """The welcome embed colour: the server's own one if it has the features and chose one."""
    if not await database.is_premium(guild_id):
        return theme_colour
    custom = (await database.get_premium_settings(guild_id))["embed_colour"]
    return custom if custom is not None else theme_colour


async def welcome_text(guild_id: int, main_message: str) -> str:
    """The message to use for this member: the main one, or (with the features) a random one of several."""
    if not await database.is_premium(guild_id):
        return main_message
    extras = (await database.get_premium_settings(guild_id))["extra_messages"]
    return random.choice([main_message, *extras]) if extras else main_message


async def image_texts(guild_id: int) -> tuple[str, str]:
    """(title, subtitle template) drawn on the welcome image."""
    if await database.is_premium(guild_id):
        custom = await database.get_premium_settings(guild_id)
        return custom["image_title"] or DEFAULT_TITLE, custom["image_subtitle"] or DEFAULT_SUBTITLE
    return DEFAULT_TITLE, DEFAULT_SUBTITLE


def parse_colour(text: str) -> Optional[int]:
    """'#RRGGBB' or 'RRGGBB' to an integer colour, or None if it is not one."""
    match = re.fullmatch(r"#?([0-9a-fA-F]{6})", (text or "").strip())
    return int(match.group(1), 16) if match else None


def colour_text(value: Optional[int]) -> str:
    return f"#{value:06X}" if value is not None else ""
