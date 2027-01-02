"""Small web server that every host runs.

GET  /, /health  answers "OK" (Abasthan's port check, UptimeRobot, the other host's heartbeat)
GET  /status     shows this host's name, whether it is the active bot or on standby, and how the other
                 host looked at the last check (the website reads this; see STATUS_ALLOW_ORIGIN)
POST /render     draws a welcome image for the other host (signed with IMAGE_WORKER_SECRET)
"""

import asyncio
import base64
import binascii
import hmac
import json
import logging
import time
from typing import Callable, Optional

from aiohttp import web

import busywork
import config
import ha
from utils import pixabay
from utils.image import DEFAULT_THEME, RENDER_LOCK, THEMES, build_welcome_image
from utils.remote import sign

log = logging.getLogger(__name__)

MAX_REQUEST_BYTES = 3 * 1024 * 1024  # avatar + background + text
MAX_AGE_SECONDS = 60  # reject old (replayed) requests


def _text(data: dict, key: str) -> str:
    value = data[key]
    if not isinstance(value, str) or len(value) > 200:
        raise ValueError(key)
    return value


def _optional_bytes(data: dict, key: str) -> Optional[bytes]:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(key)
    return base64.b64decode(value, validate=True)


async def _ok(request: web.Request) -> web.Response:
    return web.Response(text="OK")


def _signed(request: web.Request, body: bytes) -> bool:
    """True if the other host signed this request recently."""
    timestamp = request.headers.get("X-Timestamp", "")
    try:
        fresh = abs(time.time() - float(timestamp)) <= MAX_AGE_SECONDS
    except ValueError:
        return False
    signature = request.headers.get("X-Signature", "")
    return fresh and hmac.compare_digest(signature, sign(config.IMAGE_WORKER_SECRET, timestamp, body))


async def _mountain(request: web.Request) -> web.Response:
    body = await request.read()
    if not config.IMAGE_WORKER_SECRET or body != b"mountain" or not _signed(request, body):
        return web.Response(status=401, text="unauthorized")
    with busywork.busy():
        picture = await pixabay.fetch_local()
    if picture is None:
        return web.Response(status=503, text="no picture")
    return web.Response(body=picture, content_type="image/jpeg")


async def _handover(request: web.Request) -> web.Response:
    body = await request.read()
    if not config.IMAGE_WORKER_SECRET or body != b"handover" or not _signed(request, body):
        return web.Response(status=401, text="unauthorized")
    supervisor = ha.active_supervisor
    if config.HOST_ROLE != "support" or supervisor is None or supervisor.role != "leader":
        return web.Response(status=409, text="not leading as support")
    log.info("The main host is back; handing the lead to it")
    supervisor.request_handover(0)
    return web.Response(text="ok")


async def _render(request: web.Request) -> web.Response:
    secret = config.IMAGE_WORKER_SECRET
    if not secret:
        return web.Response(status=503, text="image worker is not configured")
    body = await request.read()
    if not _signed(request, body):
        return web.Response(status=401, text="unauthorized")

    try:
        data = json.loads(body)
        avatar = _optional_bytes(data, "avatar")
        background = _optional_bytes(data, "background")
        display_name = _text(data, "display_name")
        server_name = _text(data, "server_name")
        alt_name = _text(data, "alt_name")
        member_count = int(data["member_count"])
        if not 0 <= member_count <= 10**9:
            raise ValueError("member_count")
        theme = data.get("theme") if data.get("theme") in THEMES else DEFAULT_THEME  # older hosts send none
        title = data.get("title") if isinstance(data.get("title"), str) and len(data["title"]) <= 64 else "WELCOME"
        subtitle = (
            data.get("subtitle")
            if isinstance(data.get("subtitle"), str) and len(data["subtitle"]) <= 128
            else "歡迎加入 {server}"
        )
        if background is None and data.get("banner") is True:
            background = config.DEFAULT_BACKGROUND
    except (ValueError, KeyError, TypeError, binascii.Error):
        return web.Response(status=400, text="bad request")

    try:
        async with RENDER_LOCK:
            with busywork.busy():
                image = await asyncio.to_thread(
                    build_welcome_image,
                    avatar,
                    display_name,
                    server_name,
                    member_count,
                    background,
                    alt_name,
                    theme,
                    title,
                    subtitle,
                )
        return web.Response(body=image.getvalue(), content_type="image/png")
    except Exception:
        log.exception("Rendering a request from the other host failed")
        return web.Response(status=500, text="render failed")


def create_app(role: Callable[[], str]) -> web.Application:
    async def status(request: web.Request) -> web.Response:
        headers = {"Cache-Control": "no-store"}
        if config.STATUS_ALLOW_ORIGIN:  # lets the website show this host (and its peer) in a browser
            headers["Access-Control-Allow-Origin"] = config.STATUS_ALLOW_ORIGIN
        return web.json_response(
            {"node": config.NODE_NAME, "version": config.VERSION, "role": role(), "peer": dict(ha.peer)},
            headers=headers,
        )

    app = web.Application(client_max_size=MAX_REQUEST_BYTES)
    app.add_routes(
        [
            web.get("/", _ok),
            web.get("/health", _ok),
            web.get("/status", status),
            web.post("/render", _render),
            web.post("/mountain", _mountain), web.post("/handover", _handover),
        ]
    )
    return app


async def start(port: int, role: Callable[[], str]) -> Optional[web.AppRunner]:
    """Start the small health and image-worker server on the configured port."""
    runner = web.AppRunner(create_app(role), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    log.info("Web server listening on port %d", port)
    return runner


async def stop(runner: Optional[web.AppRunner]) -> None:
    if runner is not None:
        await runner.cleanup()
