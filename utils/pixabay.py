"""Random mountain landscapes from Pixabay as welcome backgrounds.

Following the Pixabay API rules, search results are cached for 24 hours and the picture itself is
downloaded (never hot-linked). The two hosts take turns fetching; if one fails the other tries.
More than USE_LIMIT pictures in USE_WINDOW seconds and the caller uses the default banner instead.
"""

import asyncio
import collections
import io
import logging
import random
import time
from typing import Optional

import aiohttp
from PIL import Image, ImageFilter, ImageOps

import config
from utils import remote

log = logging.getLogger(__name__)

API_URL = "https://pixabay.com/api/"
USE_LIMIT, USE_WINDOW = 100, 60
CACHE_SECONDS = 24 * 3600
RETRY_SECONDS = 60  # after a failed search, wait before asking again
MAX_DOWNLOAD_BYTES = 5 * 1024 * 1024
TIMEOUT = aiohttp.ClientTimeout(total=20)

_uses: collections.deque = collections.deque()
_urls: list[str] = []
_expires = 0.0
_retry_after = 0.0
_search_lock = asyncio.Lock()
_turn = 0


def is_enabled() -> bool:
    return bool(config.PIXABAY_API_KEY)


def allow_use() -> bool:
    """Count one use; False when the last USE_WINDOW seconds already had USE_LIMIT."""
    now = time.monotonic()
    while _uses and now - _uses[0] >= USE_WINDOW:
        _uses.popleft()
    if len(_uses) >= USE_LIMIT:
        return False
    _uses.append(now)
    return True


def best_crop(picture: Image.Image, width: int, height: int) -> Image.Image:
    """Scale to cover width x height, then keep the window with the most detail (ridges, skyline)."""
    scale = max(width / picture.width, height / picture.height)
    size = (max(width, round(picture.width * scale)), max(height, round(picture.height * scale)))
    scaled = picture.resize(size, Image.Resampling.LANCZOS)
    vertical = size[1] - height >= size[0] - width
    length, window = (size[1], height) if vertical else (size[0], width)
    spare = length - window
    if spare:
        edges = ImageOps.grayscale(scaled).filter(ImageFilter.FIND_EDGES)
        edges = edges.crop((2, 2, size[0] - 2, size[1] - 2))  # the filter leaves a bright border
        profile = edges.resize((1, length) if vertical else (length, 1), Image.Resampling.BOX).tobytes()
        total = [0]
        for value in profile:
            total.append(total[-1] + value)

        def score(offset: int) -> float:
            # a mild preference for the middle, so noisy foregrounds do not always win
            return (total[offset + window] - total[offset]) * (1 - 0.15 * abs(offset / spare - 0.5) * 2)

        offset = max(range(spare + 1), key=score)
    else:
        offset = 0
    box = (0, offset, width, offset + height) if vertical else (offset, 0, offset + width, height)
    return scaled.crop(box)


def _process(data: bytes) -> bytes:
    with Image.open(io.BytesIO(data)) as source:
        source.draft("RGB", (config.IMAGE_WIDTH, config.IMAGE_HEIGHT))
        picture = best_crop(source.convert("RGB"), config.IMAGE_WIDTH, config.IMAGE_HEIGHT)
    buffer = io.BytesIO()
    picture.save(buffer, "JPEG", quality=88)
    return buffer.getvalue()


async def _search() -> list[str]:
    global _urls, _expires, _retry_after
    async with _search_lock:
        now = time.monotonic()
        if (_urls and now < _expires) or now < _retry_after:
            return _urls if now < _expires else []
        params = {
            "key": config.PIXABAY_API_KEY,
            "q": "mountain landscape",
            "image_type": "photo",
            "orientation": "horizontal",
            "category": "nature",
            "safesearch": "true",
            "min_width": str(config.IMAGE_WIDTH),
            "per_page": "200",
        }
        try:
            async with remote._get_session().get(API_URL, params=params, timeout=TIMEOUT) as response:
                if response.status != 200:
                    raise ValueError(f"HTTP {response.status}")
                hits = (await response.json())["hits"]
            urls = [hit["largeImageURL"] for hit in hits]
            if not urls:
                raise ValueError("no results")
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError) as exc:
            # only the type or our own short text: aiohttp messages can contain the URL with the API key
            log.warning("Pixabay search failed (%s)", exc if type(exc) is ValueError else type(exc).__name__)
            _retry_after = now + RETRY_SECONDS
            return []
        _urls, _expires = urls, now + CACHE_SECONDS
        return _urls


async def fetch_local() -> Optional[bytes]:
    """One random, cropped picture fetched by this host, or None."""
    if not is_enabled():
        return None
    urls = await _search()
    if not urls:
        return None
    try:
        async with remote._get_session().get(random.choice(urls), timeout=TIMEOUT) as response:
            if response.status != 200:
                raise ValueError(f"HTTP {response.status}")
            data = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                data += chunk
                if len(data) > MAX_DOWNLOAD_BYTES:
                    raise ValueError("picture too large")
        return await asyncio.to_thread(_process, bytes(data))
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as exc:
        log.warning("Pixabay download failed (%s)", type(exc).__name__)
        return None


async def fetch() -> Optional[bytes]:
    """A mountain picture, fetched by the two hosts in turn. None = use the default banner."""
    global _turn
    if not allow_use():
        return None
    _turn += 1
    sources = [fetch_local, remote.mountain]
    if config.HOST_ROLE == "main" or (not config.HOST_ROLE and _turn % 2 == 0):  # support host fetches first
        sources.reverse()
    for source in sources:
        picture = await source()
        if picture is not None:
            return picture
    return None
