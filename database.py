"""Per-server settings storage.

Two interchangeable backends, chosen by environment variables:
- Turso (cloud SQLite) over its HTTP API, when TURSO_DATABASE_URL and
  TURSO_AUTH_TOKEN are set. Uses aiohttp, which discord.py already installs.
- A local SQLite file (data/bot.db) otherwise.

Design notes for a 512 MB / 0.1 CPU host:
- No background tasks. Network calls only happen when a setting is read for the
  first time or changed by an admin.
- Settings are cached in memory (a few hundred bytes per server), so member
  joins and leaves never touch the database after the first read.
- Local SQLite connections are short-lived and closed immediately.
"""
import asyncio
import base64
import json
import logging
import sqlite3
import time
from contextlib import contextmanager
from typing import Any, Iterator, Optional

import aiohttp

import config

log = logging.getLogger(__name__)

Statement = tuple[str, tuple]


class DatabaseError(Exception):
    """Raised for any storage failure, whichever backend is in use."""


SCHEMA_STATEMENTS = [
    """CREATE TABLE IF NOT EXISTS guild_settings (
        guild_id   INTEGER PRIMARY KEY,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""",
    """CREATE TABLE IF NOT EXISTS welcome_settings (
        guild_id        INTEGER PRIMARY KEY REFERENCES guild_settings(guild_id) ON DELETE CASCADE,
        enabled         INTEGER NOT NULL DEFAULT 0,
        channel_id      INTEGER,
        message         TEXT    NOT NULL,
        use_embed       INTEGER NOT NULL DEFAULT 1,
        image_enabled   INTEGER NOT NULL DEFAULT 0,
        background_path TEXT,
        theme           TEXT    NOT NULL DEFAULT 'black',
        delivery        TEXT    NOT NULL DEFAULT 'channel'
    )""",
    """CREATE TABLE IF NOT EXISTS leave_settings (
        guild_id   INTEGER PRIMARY KEY REFERENCES guild_settings(guild_id) ON DELETE CASCADE,
        enabled    INTEGER NOT NULL DEFAULT 0,
        channel_id INTEGER,
        message    TEXT    NOT NULL,
        use_embed  INTEGER NOT NULL DEFAULT 1
    )""",
    """CREATE TABLE IF NOT EXISTS node_lease (
        name       TEXT PRIMARY KEY,
        holder     TEXT NOT NULL,
        expires_at INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS access_list (
        guild_id  INTEGER NOT NULL REFERENCES guild_settings(guild_id) ON DELETE CASCADE,
        kind      TEXT    NOT NULL CHECK (kind IN ('user', 'role')),
        target_id INTEGER NOT NULL,
        PRIMARY KEY (guild_id, kind, target_id)
    )""",
    """CREATE TABLE IF NOT EXISTS blocked_guilds (
        guild_id   INTEGER PRIMARY KEY,
        name       TEXT NOT NULL,
        blocked_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""",
    """CREATE TABLE IF NOT EXISTS custom_backgrounds (
        guild_id   INTEGER PRIMARY KEY,
        data       BLOB    NOT NULL,
        updated_at INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS app_assets (
        name       TEXT PRIMARY KEY,
        data       BLOB    NOT NULL,
        updated_at INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS autorole_roles (
        guild_id INTEGER NOT NULL,
        role_id  INTEGER NOT NULL,
        PRIMARY KEY (guild_id, role_id)
    )""",
    """CREATE TABLE IF NOT EXISTS bot_metrics (
        ts      INTEGER NOT NULL,
        host    TEXT    NOT NULL,
        latency REAL,
        memory  REAL,
        cpu     REAL,
        guilds  INTEGER,
        members INTEGER,
        PRIMARY KEY (ts, host)
    )""",
    """CREATE TABLE IF NOT EXISTS ai_usage (
        day     TEXT    NOT NULL,
        user_id INTEGER NOT NULL,
        count   INTEGER NOT NULL,
        PRIMARY KEY (day, user_id)
    )""",
    """CREATE TABLE IF NOT EXISTS ai_settings (
        guild_id INTEGER PRIMARY KEY,
        enabled  INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS license_keys (
        key        TEXT PRIMARY KEY,
        created_at INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS premium_guilds (
        guild_id     INTEGER PRIMARY KEY,
        activated_at INTEGER NOT NULL,
        activated_by INTEGER NOT NULL,
        key_tail     TEXT    NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS premium_settings (
        guild_id       INTEGER PRIMARY KEY,
        image_title    TEXT,
        image_subtitle TEXT,
        embed_colour   INTEGER,
        extra_messages TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS role_swap_state (
        guild_id INTEGER NOT NULL,
        user_id  INTEGER NOT NULL,
        state    TEXT    NOT NULL CHECK (state IN ('watch', 'swapped')),
        PRIMARY KEY (guild_id, user_id)
    )""",
    """CREATE TABLE IF NOT EXISTS autorole_settings (
        guild_id INTEGER PRIMARY KEY REFERENCES guild_settings(guild_id) ON DELETE CASCADE,
        enabled  INTEGER NOT NULL DEFAULT 0,
        role_id  INTEGER
    )""",
]

# Maps the short kind name used by the cogs to its table and editable columns.
_TABLES = {
    "welcome": ("welcome_settings", {"enabled", "channel_id", "message", "use_embed",
                                     "image_enabled", "background_path", "theme", "delivery"}),
    "leave": ("leave_settings", {"enabled", "channel_id", "message", "use_embed"}),
    "autorole": ("autorole_settings", {"enabled", "role_id"}),
}


# ------------------------------------------------------------------ backends
@contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    """Open a local connection, commit on success, roll back on error, always close."""
    conn = sqlite3.connect(config.DB_PATH, timeout=10)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


class _LocalBackend:
    name = "local SQLite"

    async def run(self, statements: list[Statement]) -> list[list[dict]]:
        """Run statements in one transaction; return the rows of each statement."""
        try:
            with _connect() as conn:
                results = []
                for sql, args in statements:
                    cursor = conn.execute(sql, args)
                    results.append([dict(row) for row in cursor.fetchall()] if cursor.description else [])
                return results
        except sqlite3.Error as exc:
            raise DatabaseError(str(exc)) from exc

    async def close(self) -> None:
        return None


def _encode(value: Any) -> dict:
    """Convert a Python value to a Hrana typed value."""
    if value is None:
        return {"type": "null"}
    if isinstance(value, (bool, int)):
        return {"type": "integer", "value": str(int(value))}
    if isinstance(value, float):
        return {"type": "float", "value": value}
    if isinstance(value, (bytes, bytearray)):
        return {"type": "blob", "base64": base64.b64encode(bytes(value)).decode().rstrip("=")}
    return {"type": "text", "value": str(value)}


def _decode(cell: dict) -> Any:
    """Convert a Hrana typed value back to a Python value."""
    kind = cell.get("type")
    if kind == "null":
        return None
    if kind == "integer":
        return int(cell["value"])
    if kind == "float":
        return float(cell["value"])
    if kind == "blob":
        encoded = cell["base64"]
        return base64.b64decode(encoded + "=" * (-len(encoded) % 4))   # padding may be missing
    return cell.get("value")


class _TursoBackend:
    """Minimal Turso client using the HTTP pipeline API (one request per operation)."""
    name = "Turso"

    def __init__(self, url: str, token: str) -> None:
        base = url.strip().replace("libsql://", "https://", 1).rstrip("/")
        self._endpoint = f"{base}/v2/pipeline"
        self._token = token
        self._session: Optional[aiohttp.ClientSession] = None

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                headers={"Authorization": f"Bearer {self._token}"},
                timeout=aiohttp.ClientTimeout(total=15),
            )
        return self._session

    async def _post(self, body: dict) -> dict:
        last_error: Optional[Exception] = None
        for attempt in range(2):  # one quick retry for transient network problems
            try:
                async with self._get_session().post(self._endpoint, json=body) as response:
                    if response.status != 200:
                        detail = (await response.text())[:200]
                        raise DatabaseError(f"Turso returned HTTP {response.status}: {detail}")
                    return await response.json()
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_error = exc
                await asyncio.sleep(0.5)
        raise DatabaseError(f"Could not reach Turso: {last_error}") from last_error

    async def run(self, statements: list[Statement]) -> list[list[dict]]:
        requests = [{"type": "execute", "stmt": {"sql": sql, "args": [_encode(a) for a in args]}}
                    for sql, args in statements]
        requests.append({"type": "close"})
        data = await self._post({"requests": requests})

        results: list[list[dict]] = []
        for item in data.get("results", [])[:len(statements)]:
            if item.get("type") != "ok":
                message = (item.get("error") or {}).get("message", "unknown error")
                raise DatabaseError(f"Turso rejected a statement: {message}")
            result = item["response"]["result"]
            names = [column["name"] for column in result.get("cols", [])]
            results.append([dict(zip(names, (_decode(cell) for cell in row)))
                            for row in result.get("rows", [])])
        if len(results) != len(statements):
            raise DatabaseError("Turso returned an incomplete response")
        return results

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()


# ------------------------------------------------------------------- state
_backend: Optional[Any] = None
_cache: dict[tuple[str, int], dict] = {}
_CACHE_LIMIT = 5000  # far above any realistic server count; just a safety net


async def init_db() -> None:
    """Pick the backend and create all tables. Safe to call on every start."""
    global _backend
    if config.TURSO_DATABASE_URL and config.TURSO_AUTH_TOKEN:
        _backend = _TursoBackend(config.TURSO_DATABASE_URL, config.TURSO_AUTH_TOKEN)
    else:
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        _backend = _LocalBackend()
    config.CUSTOM_BACKGROUND_DIR.mkdir(parents=True, exist_ok=True)
    await _backend.run([(sql, ()) for sql in SCHEMA_STATEMENTS])
    await _migrate()
    log.info("Database ready (%s)", _backend.name)


def backend_name() -> str:
    return _backend.name if _backend is not None else "not ready"


def cache_size() -> int:
    return len(_cache)


def clear_cache() -> None:
    """Forget every cached row. Called when this host becomes the active bot, because the
    other host may have changed settings while this one was on standby."""
    _cache.clear()


# Columns added after the first release: (name, definition). Added to existing databases on start.
_LATER_COLUMNS = [
    ("theme", "TEXT NOT NULL DEFAULT 'black'"),
    ("delivery", "TEXT NOT NULL DEFAULT 'channel'"),
]


async def _migrate() -> None:
    """Bring databases from older versions up to date (safe to run on every start)."""
    try:
        columns = {row["name"] for row in (await _backend.run([("PRAGMA table_info(welcome_settings)", ())]))[0]}
    except DatabaseError:
        columns = set()
    for name, definition in _LATER_COLUMNS:
        if name in columns:
            continue
        try:
            await _backend.run([(f"ALTER TABLE welcome_settings ADD COLUMN {name} {definition}", ())])
            log.info("Database updated: added welcome_settings.%s", name)
        except DatabaseError as exc:
            if "duplicate" not in str(exc).lower():     # already there is fine
                raise
    # The auto role used to be one column; it is now a list. Move any old value over.
    try:
        await _backend.run([
            ("INSERT OR IGNORE INTO autorole_roles (guild_id, role_id) "
             "SELECT guild_id, role_id FROM autorole_settings WHERE role_id IS NOT NULL", ()),
            ("UPDATE autorole_settings SET role_id = NULL WHERE role_id IS NOT NULL", ()),
        ])
    except DatabaseError:
        log.warning("Could not move the old auto role into the new list", exc_info=True)


async def close() -> None:
    if _backend is not None:
        await _backend.close()


def _default_statements(kind: str, guild_id: int) -> list[Statement]:
    statements: list[Statement] = [("INSERT OR IGNORE INTO guild_settings (guild_id) VALUES (?)", (guild_id,))]
    if kind == "welcome":
        statements.append(("INSERT OR IGNORE INTO welcome_settings (guild_id, message) VALUES (?, ?)",
                           (guild_id, config.DEFAULT_WELCOME_MESSAGE)))
    elif kind == "leave":
        statements.append(("INSERT OR IGNORE INTO leave_settings (guild_id, message) VALUES (?, ?)",
                           (guild_id, config.DEFAULT_LEAVE_MESSAGE)))
    else:
        statements.append(("INSERT OR IGNORE INTO autorole_settings (guild_id) VALUES (?)", (guild_id,)))
    return statements


async def get_settings(kind: str, guild_id: int) -> dict[str, Any]:
    """Return one server's settings as a dict, creating default values on first use."""
    key = (kind, guild_id)
    cached = _cache.get(key)
    if cached is not None:
        return dict(cached)

    table, _ = _TABLES[kind]
    select = (f"SELECT * FROM {table} WHERE guild_id = ?", (guild_id,))
    rows = (await _backend.run([select]))[0]
    if not rows:
        rows = (await _backend.run(_default_statements(kind, guild_id) + [select]))[-1]
    if not rows:
        raise DatabaseError("Could not create default settings")

    if len(_cache) >= _CACHE_LIMIT:
        _cache.clear()
    _cache[key] = rows[0]
    return dict(rows[0])


async def update_settings(kind: str, guild_id: int, **fields: Any) -> None:
    """Update one or more columns for a server. Unknown column names are rejected."""
    table, allowed = _TABLES[kind]
    unknown = set(fields) - allowed
    if unknown or not fields:
        raise ValueError(f"Invalid columns for {table}: {sorted(unknown)}")
    assignments = ", ".join(f"{column} = ?" for column in fields)
    statements = _default_statements(kind, guild_id)
    statements.append((f"UPDATE {table} SET {assignments} WHERE guild_id = ?", (*fields.values(), guild_id)))
    await _backend.run(statements)

    cached = _cache.get((kind, guild_id))  # keep the cache in step, only after a successful write
    if cached is not None:
        cached.update(fields)


# ------------------------------------------------------------ failover lease
# One row says which host currently owns the Discord connection. Expiry is judged
# with the database's own clock, so the two hosts never have to agree on the time.
LEASE_NAME = "discord"
_DB_NOW = "CAST(strftime('%s','now') AS INTEGER)"


async def try_acquire_lease(holder: str, ttl: int) -> bool:
    """Take or renew the lease. True only if `holder` owns it afterwards (atomic)."""
    statement = (
        f"""INSERT INTO node_lease (name, holder, expires_at) VALUES (?, ?, {_DB_NOW} + ?)
            ON CONFLICT(name) DO UPDATE SET holder = excluded.holder, expires_at = excluded.expires_at
            WHERE node_lease.holder = excluded.holder OR node_lease.expires_at <= {_DB_NOW}
            RETURNING holder""",
        (LEASE_NAME, holder, ttl),
    )
    rows = (await _backend.run([statement]))[0]
    return bool(rows) and rows[0]["holder"] == holder


async def release_lease(holder: str) -> None:
    """Give the lease up immediately so the other host can take over without waiting."""
    await _backend.run([("UPDATE node_lease SET expires_at = 0 WHERE name = ? AND holder = ?",
                         (LEASE_NAME, holder))])


# ------------------------------------------------------- command access list
# Which members and roles may use the setup commands (besides the owner and Administrators).
MAX_ACCESS_ENTRIES = 25  # per kind (users / roles) per server


async def get_access(guild_id: int) -> dict[str, list[int]]:
    """Return {"user": [ids], "role": [ids]}. Read once per server, then served from memory."""
    key = ("access", guild_id)
    cached = _cache.get(key)
    if cached is None:
        rows = (await _backend.run([("SELECT kind, target_id FROM access_list WHERE guild_id = ?",
                                     (guild_id,))]))[0]
        cached = {"user": [r["target_id"] for r in rows if r["kind"] == "user"],
                  "role": [r["target_id"] for r in rows if r["kind"] == "role"]}
        if len(_cache) >= _CACHE_LIMIT:
            _cache.clear()
        _cache[key] = cached
    return {kind: list(ids) for kind, ids in cached.items()}


async def add_access(guild_id: int, kind: str, target_id: int) -> str:
    """Add a member or role. Returns "added", "exists" or "full"."""
    current = await get_access(guild_id)
    if target_id in current[kind]:
        return "exists"
    if len(current[kind]) >= MAX_ACCESS_ENTRIES:
        return "full"
    await _backend.run([
        ("INSERT OR IGNORE INTO guild_settings (guild_id) VALUES (?)", (guild_id,)),
        ("INSERT OR IGNORE INTO access_list (guild_id, kind, target_id) VALUES (?, ?, ?)",
         (guild_id, kind, target_id)),
    ])
    _cache[("access", guild_id)] = {**current, kind: [*current[kind], target_id]}
    return "added"


async def remove_access(guild_id: int, kind: str, target_id: int) -> bool:
    """Remove a member or role. Returns False if it was not on the list."""
    current = await get_access(guild_id)
    if target_id not in current[kind]:
        return False
    await _backend.run([("DELETE FROM access_list WHERE guild_id = ? AND kind = ? AND target_id = ?",
                         (guild_id, kind, target_id))])
    _cache[("access", guild_id)] = {**current, kind: [i for i in current[kind] if i != target_id]}
    return True


async def set_access(guild_id: int, kind: str, target_ids: list[int]) -> None:
    """Replace the whole list of members or roles of one kind (used by the settings panel)."""
    unique = list(dict.fromkeys(target_ids))[:MAX_ACCESS_ENTRIES]
    statements = [("INSERT OR IGNORE INTO guild_settings (guild_id) VALUES (?)", (guild_id,)),
                  ("DELETE FROM access_list WHERE guild_id = ? AND kind = ?", (guild_id, kind))]
    statements += [("INSERT INTO access_list (guild_id, kind, target_id) VALUES (?, ?, ?)", (guild_id, kind, tid))
                   for tid in unique]
    await _backend.run(statements)
    current = await get_access(guild_id)
    _cache[("access", guild_id)] = {**current, kind: unique}


async def clear_access(guild_id: int) -> None:
    """Empty the list, which returns the server to the default rule (Manage Server)."""
    await _backend.run([("DELETE FROM access_list WHERE guild_id = ?", (guild_id,))])
    _cache[("access", guild_id)] = {"user": [], "role": []}


# ------------------------------------------------------------ back office
MAX_BLOCKED = 500


async def peek_settings(kind: str, guild_id: int) -> Optional[dict[str, Any]]:
    """Read one server's settings WITHOUT creating default rows. None if it never configured them."""
    cached = _cache.get((kind, guild_id))
    if cached is not None:
        return dict(cached)
    table, _ = _TABLES[kind]
    rows = (await _backend.run([(f"SELECT * FROM {table} WHERE guild_id = ?", (guild_id,))]))[0]
    return rows[0] if rows else None


async def delete_guild_data(guild_id: int) -> None:
    """Remove everything stored for a server (settings, management list)."""
    tables = ("access_list", "welcome_settings", "leave_settings", "autorole_settings", "autorole_roles", "custom_backgrounds",
              "role_swap_state", "premium_settings", "ai_settings", "guild_settings")
    await _backend.run([(f"DELETE FROM {table} WHERE guild_id = ?", (guild_id,)) for table in tables])
    for key in [key for key in _cache if key[1] == guild_id]:
        _cache.pop(key, None)


async def get_blocked() -> dict[int, str]:
    """Servers the bot must leave on sight: {guild_id: name}."""
    cached = _cache.get(("blocked", 0))
    if cached is None:
        rows = (await _backend.run([("SELECT guild_id, name FROM blocked_guilds", ())]))[0]
        cached = {"items": {row["guild_id"]: row["name"] for row in rows}}
        _cache[("blocked", 0)] = cached
    return dict(cached["items"])


async def add_blocked(guild_id: int, name: str) -> str:
    """Returns "added", "exists" or "full"."""
    current = await get_blocked()
    if guild_id in current:
        return "exists"
    if len(current) >= MAX_BLOCKED:
        return "full"
    await _backend.run([("INSERT OR REPLACE INTO blocked_guilds (guild_id, name) VALUES (?, ?)", (guild_id, name))])
    _cache[("blocked", 0)] = {"items": {**current, guild_id: name}}
    return "added"


async def remove_blocked(guild_id: int) -> bool:
    current = await get_blocked()
    if guild_id not in current:
        return False
    await _backend.run([("DELETE FROM blocked_guilds WHERE guild_id = ?", (guild_id,))])
    current.pop(guild_id)
    _cache[("blocked", 0)] = {"items": current}
    return True


async def get_lease() -> Optional[dict[str, Any]]:
    """Who owns the failover lease and for how many more seconds (database clock)."""
    rows = (await _backend.run([(
        f"SELECT holder, expires_at - {_DB_NOW} AS seconds_left FROM node_lease WHERE name = ?",
        (LEASE_NAME,))]))[0]
    return rows[0] if rows else None


# ------------------------------------------------------------- stored images
# Images live in the database, so they survive restarts, redeploys and a switch to the other host.
async def save_background(guild_id: int, data: bytes) -> int:
    """Store a server's (already resized) background. Returns a version number for cache file names."""
    version = time.time_ns() // 1_000_000
    await _backend.run([("INSERT OR REPLACE INTO custom_backgrounds (guild_id, data, updated_at) VALUES (?, ?, ?)",
                         (guild_id, data, version))])
    return version


async def load_background(guild_id: int) -> Optional[bytes]:
    rows = (await _backend.run([("SELECT data FROM custom_backgrounds WHERE guild_id = ?", (guild_id,))]))[0]
    return rows[0]["data"] if rows else None


async def delete_background(guild_id: int) -> None:
    await _backend.run([("DELETE FROM custom_backgrounds WHERE guild_id = ?", (guild_id,))])


async def get_asset(name: str) -> Optional[bytes]:
    """A bot-wide image such as the loading thumbnail. Cached in memory (a few hundred KB at most)."""
    key = (f"asset:{name}", 0)
    cached = _cache.get(key)
    if cached is None:
        rows = (await _backend.run([("SELECT data FROM app_assets WHERE name = ?", (name,))]))[0]
        cached = {"data": rows[0]["data"] if rows else None}
        _cache[key] = cached
    return cached["data"]


async def set_asset(name: str, data: bytes) -> None:
    await _backend.run([("INSERT OR REPLACE INTO app_assets (name, data, updated_at) VALUES (?, ?, ?)",
                         (name, data, time.time_ns() // 1_000_000))])
    _cache[(f"asset:{name}", 0)] = {"data": data}


async def delete_asset(name: str) -> None:
    await _backend.run([("DELETE FROM app_assets WHERE name = ?", (name,))])
    _cache[(f"asset:{name}", 0)] = {"data": None}


# ------------------------------------------------------------ auto roles (a list)
MAX_AUTOROLES = 10
PREMIUM_MAX_AUTOROLES = 25      # a Discord menu holds at most 25 options


async def get_autoroles(guild_id: int) -> list[int]:
    """Role IDs given to every new member, oldest first. Read once per server, then from memory."""
    key = ("autoroles", guild_id)
    cached = _cache.get(key)
    if cached is None:
        rows = (await _backend.run([("SELECT role_id FROM autorole_roles WHERE guild_id = ? ORDER BY rowid", (guild_id,))]))[0]
        cached = {"ids": [row["role_id"] for row in rows]}
        if len(_cache) >= _CACHE_LIMIT:
            _cache.clear()
        _cache[key] = cached
    return list(cached["ids"])


async def add_autorole(guild_id: int, role_id: int) -> str:
    """Returns "added", "exists" or "full"."""
    current = await get_autoroles(guild_id)
    if role_id in current:
        return "exists"
    if len(current) >= MAX_AUTOROLES:
        return "full"
    await _backend.run([("INSERT OR IGNORE INTO guild_settings (guild_id) VALUES (?)", (guild_id,)),
                        ("INSERT OR IGNORE INTO autorole_roles (guild_id, role_id) VALUES (?, ?)", (guild_id, role_id))])
    _cache[("autoroles", guild_id)] = {"ids": [*current, role_id]}
    return "added"


async def remove_autorole(guild_id: int, role_id: Optional[int] = None) -> int:
    """Remove one role, or every role when role_id is None. Returns how many were removed."""
    current = await get_autoroles(guild_id)
    keep = [] if role_id is None else [r for r in current if r != role_id]
    removed = len(current) - len(keep)
    if removed:
        if role_id is None:
            await _backend.run([("DELETE FROM autorole_roles WHERE guild_id = ?", (guild_id,))])
        else:
            await _backend.run([("DELETE FROM autorole_roles WHERE guild_id = ? AND role_id = ?", (guild_id, role_id))])
        _cache[("autoroles", guild_id)] = {"ids": keep}
    return removed


async def set_autoroles(guild_id: int, role_ids: list[int], limit: int = MAX_AUTOROLES) -> None:
    """Replace the whole list (at most `limit` roles; servers with the advanced features get more)."""
    unique = list(dict.fromkeys(role_ids))[:limit]
    statements = [("INSERT OR IGNORE INTO guild_settings (guild_id) VALUES (?)", (guild_id,)),
                  ("DELETE FROM autorole_roles WHERE guild_id = ?", (guild_id,))]
    statements += [("INSERT INTO autorole_roles (guild_id, role_id) VALUES (?, ?)", (guild_id, rid)) for rid in unique]
    await _backend.run(statements)
    _cache[("autoroles", guild_id)] = {"ids": unique}


# ------------------------------------------------------------ bot metrics (for the status chart)
async def add_metric(ts: int, host: str, latency: Optional[float], memory: Optional[float],
                     cpu: Optional[float], guilds: int, members: int) -> None:
    await _backend.run([("INSERT OR REPLACE INTO bot_metrics (ts, host, latency, memory, cpu, guilds, members) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?)", (ts, host, latency, memory, cpu, guilds, members))])


async def load_metrics(since_ts: int) -> list[dict]:
    return (await _backend.run([("SELECT ts, host, latency, memory, cpu, guilds, members FROM bot_metrics "
                                 "WHERE ts >= ? ORDER BY ts", (since_ts,))]))[0]


async def prune_metrics(before_ts: int) -> None:
    await _backend.run([("DELETE FROM bot_metrics WHERE ts < ?", (before_ts,))])


async def add_metrics(rows: list[dict]) -> None:
    """Save several samples in ONE request (one round trip instead of one per sample)."""
    if not rows:
        return
    await _backend.run([("INSERT OR REPLACE INTO bot_metrics (ts, host, latency, memory, cpu, guilds, members) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?)",
                         (r["ts"], r["host"], r["latency"], r["memory"], r["cpu"], r["guilds"], r["members"]))
                        for r in rows])


# ------------------------------------------------------------ role swap (cogs/roleswap.py)
async def load_role_swap(guild_id: int) -> dict[int, str]:
    """{user_id: 'watch' | 'swapped'} for one server."""
    rows = (await _backend.run([("SELECT user_id, state FROM role_swap_state WHERE guild_id = ?", (guild_id,))]))[0]
    return {row["user_id"]: row["state"] for row in rows}


async def save_role_swap(guild_id: int, changes: dict[int, Optional[str]]) -> None:
    """Apply many changes at once. A state of None deletes the member's row."""
    statements: list[Statement] = []
    for user_id, state in changes.items():
        if state is None:
            statements.append(("DELETE FROM role_swap_state WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)))
        else:
            statements.append(("INSERT OR REPLACE INTO role_swap_state (guild_id, user_id, state) VALUES (?, ?, ?)",
                               (guild_id, user_id, state)))
    for start in range(0, len(statements), 100):          # keep each request a sensible size
        await _backend.run(statements[start:start + 100])


# ------------------------------------------------- licence keys and advanced-feature servers
async def is_premium(guild_id: int) -> bool:
    """Has this server activated the advanced features? Read once per server, then from memory."""
    key = ("premium", guild_id)
    cached = _cache.get(key)
    if cached is None:
        rows = (await _backend.run([("SELECT 1 AS yes FROM premium_guilds WHERE guild_id = ?", (guild_id,))]))[0]
        cached = {"on": bool(rows)}
        if len(_cache) >= _CACHE_LIMIT:
            _cache.clear()
        _cache[key] = cached
    return cached["on"]


async def get_premium(guild_id: int) -> Optional[dict]:
    rows = (await _backend.run([("SELECT guild_id, activated_at, activated_by, key_tail FROM premium_guilds "
                                 "WHERE guild_id = ?", (guild_id,))]))[0]
    return rows[0] if rows else None


async def redeem_key(guild_id: int, user_id: int, key: str) -> str:
    """Use a key for a server. Returns "ok", "invalid" (unknown or already used) or "already" (server is active).

    The key is deleted in the same statement that finds it, so two people can never use it twice.
    A server that is already active does not use up a key.
    """
    if await is_premium(guild_id):
        return "already"
    deleted = (await _backend.run([("DELETE FROM license_keys WHERE key = ? RETURNING key", (key,))]))[0]
    if not deleted:
        return "invalid"
    try:
        await _backend.run([("INSERT OR REPLACE INTO premium_guilds (guild_id, activated_at, activated_by, key_tail) "
                             "VALUES (?, ?, ?, ?)", (guild_id, int(time.time()), user_id, key[-3:]))])
    except DatabaseError:
        try:                                    # the key was consumed but the server was not saved: give the key back
            await _backend.run([("INSERT OR IGNORE INTO license_keys (key, created_at) VALUES (?, ?)", (key, int(time.time())))])
        except DatabaseError:
            log.error("Key ending %s was used but the server %s could not be saved, and the key could not be restored",
                      key[-3:], guild_id)
        raise
    _cache[("premium", guild_id)] = {"on": True}
    return "ok"


async def add_keys(keys: list[str]) -> int:
    """Add unused keys (already known ones are skipped). Returns how many were new."""
    if not keys:
        return 0
    before = await count_keys()
    now = int(time.time())
    for start in range(0, len(keys), 100):
        await _backend.run([("INSERT OR IGNORE INTO license_keys (key, created_at) VALUES (?, ?)", (key, now))
                            for key in keys[start:start + 100]])
    return await count_keys() - before


async def count_keys() -> int:
    return (await _backend.run([("SELECT COUNT(*) AS n FROM license_keys", ())]))[0][0]["n"]


async def list_premium_guilds() -> list[dict]:
    return (await _backend.run([("SELECT guild_id, activated_at, activated_by, key_tail FROM premium_guilds "
                                 "ORDER BY activated_at DESC", ())]))[0]


async def revoke_premium(guild_id: int) -> None:
    await _backend.run([("DELETE FROM premium_guilds WHERE guild_id = ?", (guild_id,))])
    _cache[("premium", guild_id)] = {"on": False}


PREMIUM_DEFAULTS = {"image_title": None, "image_subtitle": None, "embed_colour": None, "extra_messages": []}


async def get_premium_settings(guild_id: int) -> dict:
    """Customisation chosen by a server with the advanced features. Read once, then from memory."""
    key = ("premium_settings", guild_id)
    cached = _cache.get(key)
    if cached is None:
        rows = (await _backend.run([("SELECT image_title, image_subtitle, embed_colour, extra_messages "
                                     "FROM premium_settings WHERE guild_id = ?", (guild_id,))]))[0]
        cached = dict(PREMIUM_DEFAULTS)
        if rows:
            row = rows[0]
            cached.update(image_title=row["image_title"], image_subtitle=row["image_subtitle"],
                          embed_colour=row["embed_colour"], extra_messages=_load_messages(row["extra_messages"]))
        if len(_cache) >= _CACHE_LIMIT:
            _cache.clear()
        _cache[key] = cached
    return {**cached, "extra_messages": list(cached["extra_messages"])}


def _load_messages(text: Optional[str]) -> list[str]:
    try:
        value = json.loads(text) if text else []
    except ValueError:
        return []
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


async def update_premium_settings(guild_id: int, **fields) -> None:
    """Change some of: image_title, image_subtitle, embed_colour, extra_messages (a list)."""
    current = await get_premium_settings(guild_id)
    current.update(fields)
    await _backend.run([("INSERT OR REPLACE INTO premium_settings (guild_id, image_title, image_subtitle, embed_colour, "
                         "extra_messages) VALUES (?, ?, ?, ?, ?)",
                         (guild_id, current["image_title"], current["image_subtitle"], current["embed_colour"],
                          json.dumps(current["extra_messages"], ensure_ascii=False)))])
    _cache[("premium_settings", guild_id)] = current


# ------------------------------------------------------------------------ AI chat
async def ai_guild_enabled(guild_id: int) -> bool:
    """Has this server's admin switched the chat feature on? Off by default. Read once, then from memory."""
    key = ("ai_guild", guild_id)
    cached = _cache.get(key)
    if cached is None:
        rows = (await _backend.run([("SELECT enabled FROM ai_settings WHERE guild_id = ?", (guild_id,))]))[0]
        cached = {"on": bool(rows and rows[0]["enabled"])}
        if len(_cache) >= _CACHE_LIMIT:
            _cache.clear()
        _cache[key] = cached
    return cached["on"]


async def set_ai_guild_enabled(guild_id: int, enabled: bool) -> None:
    await _backend.run([("INSERT OR REPLACE INTO ai_settings (guild_id, enabled) VALUES (?, ?)", (guild_id, int(enabled)))])
    _cache[("ai_guild", guild_id)] = {"on": bool(enabled)}


async def ai_used(day: str, user_id: int) -> int:
    """How many chat replies this person (user_id 0 = everyone together) has had on this day."""
    key = ("ai_used", day, user_id)
    cached = _cache.get(key)
    if cached is None:
        rows = (await _backend.run([("SELECT count FROM ai_usage WHERE day = ? AND user_id = ?", (day, user_id))]))[0]
        cached = {"n": rows[0]["count"] if rows else 0}
        if len(_cache) >= _CACHE_LIMIT:
            _cache.clear()
        _cache[key] = cached
    return cached["n"]


_AI_COUNT_SQL = ("INSERT INTO ai_usage (day, user_id, count) VALUES (?, ?, 1) "
                 "ON CONFLICT(day, user_id) DO UPDATE SET count = count + 1 RETURNING count")


async def ai_reserve(day: str, user_id: int) -> tuple[int, int]:
    """Count one reply for this person and for everyone together. Returns (person's count, everyone's count)."""
    rows = await _backend.run([(_AI_COUNT_SQL, (day, user_id)), (_AI_COUNT_SQL, (day, 0))])
    person, total = rows[0][0]["count"], rows[1][0]["count"]
    _cache[("ai_used", day, user_id)] = {"n": person}
    _cache[("ai_used", day, 0)] = {"n": total}
    return person, total


async def ai_refund(day: str, user_id: int) -> None:
    """Take back one counted reply (the AI did not answer after all)."""
    await _backend.run([("UPDATE ai_usage SET count = MAX(count - 1, 0) WHERE day = ? AND user_id IN (?, 0)", (day, user_id))])
    for who in (user_id, 0):
        cached = _cache.get(("ai_used", day, who))
        if cached:
            cached["n"] = max(cached["n"] - 1, 0)


async def ai_cleanup(keep_from_day: str) -> None:
    """Forget the counts of days before keep_from_day (the table never grows)."""
    await _backend.run([("DELETE FROM ai_usage WHERE day < ?", (keep_from_day,))])
