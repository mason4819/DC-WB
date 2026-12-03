"""Central configuration: paths, limits and default texts.

Nothing here is a per-server setting. Per-server settings live in SQLite.
"""
import os
import re
import socket
import time
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

# Version: the whole number is bumped for important updates, the decimal for small ones (V2.1 -> V2.2 -> V3.0).
# This is the only place to change it; see CHANGELOG.md.
VERSION = "V4.0"

STARTED_AT = time.time()  # roughly when this process started (for the uptime display)

# --- Environment -----------------------------------------------------------
TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
# Set SYNC_COMMANDS=false after the first successful start to skip re-syncing.
SYNC_COMMANDS = os.getenv("SYNC_COMMANDS", "true").strip().lower() in {"1", "true", "yes", "on"}
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").strip().upper()
# Render (and similar hosts) set PORT for web services. When present, a tiny health
# check server starts so uptime monitors can ping the bot. 0 = no web server.
def _first_port() -> int:
    for key in ("PORT", "SERVER_PORT", "WORKER_PORT"):
        value = os.getenv(key, "").strip()
        if value.isdigit():
            return int(value)
    return 0


PORT = _first_port()

# Optional external database (Turso). When both are set, settings are stored there
# instead of the local SQLite file, so they survive redeploys on hosts with a
# temporary disk. Accepts libsql:// or https:// URLs.
TURSO_DATABASE_URL = os.getenv("TURSO_DATABASE_URL", "").strip()
TURSO_AUTH_TOKEN = os.getenv("TURSO_AUTH_TOKEN", "").strip()

# Optional: offload welcome image rendering to a second host running worker.py
# (for example on Wispbyte). If the worker is unreachable the bot renders locally.
IMAGE_WORKER_URL = os.getenv("IMAGE_WORKER_URL", "").strip().rstrip("/")
IMAGE_WORKER_SECRET = os.getenv("IMAGE_WORKER_SECRET", "").strip()

def _int_list(name: str) -> list[int]:
    return [int(part) for part in re.split(r"[,\s]+", os.getenv(name, "")) if part.isdigit()]


# Back office (the 後臺 button inside /設定): the Discord user IDs allowed to use it, separated by
# commas or spaces. Only these IDs; if empty, nobody can use it. Set on every host.
OWNER_IDS = _int_list("OWNER_IDS")
# Optional, only for cleaning up: older versions registered /後臺 in this one server. Set it once so
# the next command sync also removes that leftover command there.
ADMIN_GUILD_ID = next(iter(_int_list("ADMIN_GUILD_ID")), 0)

# --- Two-host failover (Render <-> Wispbyte) --------------------------------
# Failover needs the shared Turso database, which also holds the "who is active" lease.
NODE_NAME = os.getenv("NODE_NAME", "").strip() or socket.gethostname()
# Public URL of the other host. Used for heartbeat pings (and image offloading if
# IMAGE_WORKER_URL is also set). Falls back to IMAGE_WORKER_URL.
PEER_URL = (os.getenv("PEER_URL", "").strip() or IMAGE_WORKER_URL).rstrip("/")
HA_ENABLED = bool(TURSO_DATABASE_URL and TURSO_AUTH_TOKEN)

# Optional low-priority busywork while the process has nothing to do (see busywork.py).
KEEP_BUSY = os.getenv("KEEP_BUSY", "true").strip().lower() in {"1", "true", "yes", "on"}
KEEP_BUSY_PERCENT = float(os.getenv("KEEP_BUSY_PERCENT", "1") or 1)

# --- Paths -----------------------------------------------------------------
# Set DATA_DIR to a persistent disk path on hosts that provide one (e.g. /var/data on Render).
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR / "data"))).expanduser()
DB_PATH = DATA_DIR / "bot.db"
CUSTOM_BACKGROUND_DIR = DATA_DIR / "backgrounds"  # per-server uploaded backgrounds
ASSETS_DIR = BASE_DIR / "assets"
FONT_DIR = ASSETS_DIR / "fonts"
DEFAULT_BACKGROUND = ASSETS_DIR / "backgrounds" / "default.png"

# --- Welcome image ---------------------------------------------------------
IMAGE_WIDTH = 1200
IMAGE_HEIGHT = 406                                      # same ratio as the default banner (500x169)
MAX_BACKGROUND_BYTES = 15 * 1024 * 1024                 # upload limit for any image: 15 MB
MAX_BACKGROUND_PIXELS = 16_000_000                      # PNG: it is decoded fully, so this protects RAM
MAX_JPEG_PIXELS = 80_000_000                            # JPEG is decoded at reduced size (draft mode)
MAX_STORED_BACKGROUND_BYTES = 600 * 1024                # what is kept in the database after resizing

# The "generating..." thumbnail shown next to the placeholder embed (a transparent GIF).
LOADING_IMAGE = ASSETS_DIR / "loading.gif"
LOADING_SIZE = 240                                      # pixels; it is shown small
LOADING_MAX_FRAMES = 40
LOADING_MAX_PIXELS = 6_000_000                          # it is shrunk to 240 px anyway, so no need for more
LOADING_MAX_BYTES = 2 * 1024 * 1024                     # what is kept in the database

# --- Bot status monitor (cogs/monitor.py) -----------------------------------
def _env_int(name: str, default: int) -> int:
    value = os.getenv(name, "").strip()
    return int(value) if value.isdigit() else default


MONITOR_ENABLED = os.getenv("MONITOR", "true").strip().lower() in {"1", "true", "yes", "on"}
MONITOR_INTERVAL = 30                    # seconds between samples (kept in memory, costs almost nothing)
# Where the status chart is posted (one message that is edited, not a new message every time).
STATUS_GUILD_ID = _env_int("STATUS_GUILD_ID", 1568243245777944617)
STATUS_CHANNEL_ID = _env_int("STATUS_CHANNEL_ID", 1568248329240842291)
CHART_MINUTES = min(max(_env_int("CHART_MINUTES", 60), 10), 720)      # how far back the chart shows
MONITOR_POST_EVERY = max(_env_int("MONITOR_POST_EVERY", 4), 1)        # redraw + edit the chart every N samples (4 = every 2 min)
MONITOR_WRITE_EVERY = max(_env_int("MONITOR_WRITE_EVERY", 10), 1)     # save samples to the database in one batch every N samples
METRIC_RETENTION_HOURS = 24              # older samples are deleted from the database

# --- AI chat (cogs/chat.py) -----------------------------------------------------
# When the bot is @mentioned (not @everyone) or sent a private message, it answers in a bored,
# cheeky tone using the Groq API. Without GROQ_API_KEY the feature is off and the bot does not
# even subscribe to message events.
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
AI_ENABLED = bool(GROQ_API_KEY) and os.getenv("AI_ENABLED", "true").strip().lower() not in {"0", "false", "no", "off"}
AI_MODEL = os.getenv("AI_MODEL", "").strip() or "openai/gpt-oss-20b"
AI_DAILY_LIMIT = max(_env_int("AI_DAILY_LIMIT", 20), 1)               # replies per person per day (Taiwan time)
AI_GLOBAL_DAILY_LIMIT = max(_env_int("AI_GLOBAL_DAILY_LIMIT", 0), 0)  # replies per day over everyone, 0 = no cap
AI_COOLDOWN_SECONDS = max(_env_int("AI_COOLDOWN_SECONDS", 5), 1)      # minimum gap between two replies to the same person
AI_SYSTEM_PROMPT = os.getenv("AI_SYSTEM_PROMPT", "").strip()          # optional: replaces the built-in personality text

# --- Public status page ---------------------------------------------------------
# The website reads GET /status from the browser, so that answer carries a CORS header for the
# site. Set STATUS_ALLOW_ORIGIN to "*" to allow any site, or to an empty value to switch it off.
STATUS_ALLOW_ORIGIN = os.getenv("STATUS_ALLOW_ORIGIN", "https://mason4819.github.io").strip()

# --- Rotating bot status (cogs/status.py) -------------------------------------
STATUS_INTERVAL = max(_env_int("STATUS_INTERVAL", 30), 5)              # seconds between presence changes (Discord allows 5 at the fastest)

# --- Role swap rule (cogs/roleswap.py) ------------------------------------------
# In this server: when a member LOSES the watch role the bot gives them the replacement role;
# when that member later loses the replacement role, the bot gives the watch role back.
ROLE_SWAP_GUILD_ID = _env_int("ROLE_SWAP_GUILD_ID", 1568243245777944617)
ROLE_SWAP_WATCH_ROLE_ID = _env_int("ROLE_SWAP_WATCH_ROLE_ID", 1568515436343984288)
ROLE_SWAP_GIVE_ROLE_ID = _env_int("ROLE_SWAP_GIVE_ROLE_ID", 1568489425074135151)

# --- Invite command (cogs/invite.py) -----------------------------------------
# Bot homepage shown on the /邀請 embed. Override with HOMEPAGE_URL in .env if it moves.
HOMEPAGE_URL = os.getenv("HOMEPAGE_URL", "").strip() or "https://mason4819.github.io/%E8%BF%8E%E8%B3%93%E5%AE%A2WCB/"
INVITE_COOLDOWN_SECONDS = 30            # per member, so nobody can flood a channel with invite cards
INVITE_COLOR = 0x8E9297

# --- Message defaults and limits -------------------------------------------
DEFAULT_WELCOME_MESSAGE = "歡迎 {user} 加入 {server}！你是第 {member_count} 位成員。"
DEFAULT_LEAVE_MESSAGE = "{username} 離開了 {server}，目前共有 {member_count} 位成員。"
MAX_MESSAGE_LENGTH = 1000

# --- Embed colours ---------------------------------------------------------
WELCOME_COLOR = 0x8E9297   # neutral grey for system embeds; welcome embeds follow the image theme
LEAVE_COLOR = 0x6B7280
WARNING_COLOR = 0xF59E0B
