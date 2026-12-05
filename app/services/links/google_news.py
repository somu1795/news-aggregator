"""
Google News link resolution: a Google News feed links to news.google.com, not
the publisher; this finds the publisher's URL. Resolved URLs are cached in
Redis for 24 hours.

The custom resolver (resolve_redirect) always runs first, and its result is
used whenever it found the publisher's URL. The fallback (decode_with_signature)
runs only when the custom resolver really failed, i.e. its result is still a
news.google.com URL.

The fallback is deliberately independent of the custom code path: instead of
the `c-wiz[data-p]` payload, it reads the article's signature and timestamp
(`data-n-a-sg` / `data-n-a-ts`) from the article page and builds its own
batchexecute request and response parsing. If Google changes the page in a way
that breaks one method, the other may still work.

Both are polite to Google like the feeds are (services.feeds.poller.HostLimits): their
requests start LINK_RESOLVE_GAP_SECONDS apart, and a 429/503 pauses link resolution (not
retried; the links stay Google's, uncached, until a refresh after the pause).
"""

import asyncio
import json
import random
import re
import time
from http.cookiejar import Cookie
from typing import Optional
from urllib.parse import quote

import httpx
import redis.asyncio as aioredis
import structlog
from bs4 import BeautifulSoup

from config import settings
from keys import GOOGLE_COOKIES_KEY
from services.feeds.poller import HostLimits

logger = structlog.get_logger(__name__)

# --- The custom resolver ---

RESOLVED_URL_PREFIX = "resolved_url:"
RESOLVED_URL_TTL = 86400  # 24 hours

_BROWSER_UA = settings.BROWSER_USER_AGENT
_GOOGLE_HOST = "news.google.com"
# Google let a link or two through after each pause, then refused again: forgiven after one answer, its
# pauses kept restarting at 10 min. Forgiven after about a refresh's worth of answers, they keep doubling.
FORGIVE_AFTER = 50
_GOOGLE = HostLimits("links", forgive_after=FORGIVE_AFTER)  # Link resolution's own spacing and pause (one long-lived process)


async def restore_pause(redis_client: aioredis.Redis) -> None:
    """Takes up a pause Google asked for before the refresher restarted (HostLimits.restore)."""
    await _GOOGLE.restore(redis_client)


_saved_cookies: Optional[str] = None  # Google's cookies as last written to Redis


def _google_cookies(client: httpx.AsyncClient) -> list:
    return [{"name": c.name, "value": c.value, "domain": c.domain, "path": c.path, "expires": c.expires,
             "secure": c.secure} for c in client.cookies.jar if c.domain.lstrip(".").endswith("google.com")]


async def _remember_cookies(client: httpx.AsyncClient, redis_client: aioredis.Redis) -> None:
    """
    Writes Google's cookies to Redis when they changed, so a restarted refresher is the same visitor
    to Google, as a browser would be, not a new one each time.
    """
    global _saved_cookies
    cookies = json.dumps(_google_cookies(client), sort_keys=True)
    if cookies == _saved_cookies:
        return
    try:
        await redis_client.set(GOOGLE_COOKIES_KEY, cookies, ex=30 * 86400)
        _saved_cookies = cookies
    except Exception as e:
        logger.debug("Google's cookies not saved (non-critical)", error=str(e))


async def restore_cookies(client: httpx.AsyncClient, redis_client: aioredis.Redis) -> None:
    """Takes up the cookies Google gave link resolution before a restart (unexpired ones)."""
    global _saved_cookies
    try:
        saved = await redis_client.get(GOOGLE_COOKIES_KEY)
        for c in json.loads(saved) if saved else []:
            if c["expires"] is not None and c["expires"] < time.time():
                continue
            client.cookies.jar.set_cookie(Cookie(
                0, c["name"], c["value"], None, False, c["domain"], True, c["domain"].startswith("."), c["path"], True,
                c["secure"], c["expires"], False, None, None, {}))
        _saved_cookies = saved
    except Exception as e:
        logger.warning("Google's cookies not restored", error=str(e))


async def _take_turn() -> bool:
    """Waits for the next request to Google's turn; False if it asked us to slow down."""
    if _GOOGLE.paused(_GOOGLE_HOST):
        return False
    await _GOOGLE.take_turn(_GOOGLE_HOST, random.uniform(settings.LINK_RESOLVE_GAP_SECONDS,
                                                         settings.LINK_RESOLVE_GAP_MAX_SECONDS))
    return not _GOOGLE.paused(_GOOGLE_HOST)


def _slowed_down(response: httpx.Response) -> bool:
    """Whether Google answered 429/503, pausing link resolution if so."""
    if response.url.host != _GOOGLE_HOST:
        return False
    if response.status_code in (429, 503):
        seconds = _GOOGLE.back_off(_GOOGLE_HOST, response)
        logger.warning("Google asked us to slow down, pausing link resolution", status=response.status_code,
                       seconds=round(seconds))
        return True
    _GOOGLE.answered(_GOOGLE_HOST)
    return False


def _worth_retrying(error: Exception) -> bool:
    """Network errors and 5xx may pass; another 4xx won't change on asking again."""
    return not isinstance(error, httpx.HTTPStatusError) or error.response.status_code >= 500


def _parse_batch_execute_response(response_text: str) -> Optional[str]:
    """
    Safely parses the complex JSON-like string from Google's batchexecute endpoint.
    """
    try:
        cleaned_text = response_text.replace(")]}'", "")
        outer_array = json.loads(cleaned_text)
        inner_json_string = outer_array[0][2]
        inner_array = json.loads(inner_json_string)
        return inner_array[1]
    except (json.JSONDecodeError, IndexError, TypeError) as e:
        logger.warning(
            "Failed to parse batchexecute response",
            error=str(e),
            snippet=response_text[:200],
        )
        return None


async def resolve_redirect(
    client: httpx.AsyncClient,
    redis_client: aioredis.Redis,
    url: str,
) -> str:
    """
    Resolves a Google News RSS URL. Checks a Redis URL cache first (24h TTL),
    then attempts standard redirect following, then the batchexecute API.
    """
    # 1. Check the URL cache
    cache_key = f"{RESOLVED_URL_PREFIX}{url}"
    try:
        cached = await redis_client.get(cache_key)
        if cached:
            logger.debug("URL cache hit", url=url)
            return cached
    except Exception as e:
        logger.debug("URL cache lookup failed (non-critical)", url=url, error=str(e))

    resolved_url = url  # Default fallback

    for attempt in range(settings.FETCH_RETRIES):
        if not await _take_turn():
            break
        try:
            # 2. Initial GET, following redirects
            initial_resp = await client.get(
                url, headers=_PAGE_HEADERS, follow_redirects=True, timeout=settings.REQUEST_TIMEOUT,
            )
            final_url = str(initial_resp.url)
            if "news.google.com" not in final_url:  # Whatever the publisher answered (a 403 to bots), that's its URL
                logger.debug("Resolved via standard redirect", original=url, resolved=final_url)
                resolved_url = final_url
                break
            if _slowed_down(initial_resp):
                break
            initial_resp.raise_for_status()

            # 3. Parse the HTML landing page for batchexecute data
            soup = BeautifulSoup(initial_resp.text, "html.parser")
            c_wiz_element = soup.select_one("c-wiz[data-p]")
            if not c_wiz_element:
                logger.warning("Could not find c-wiz element, falling back", url=url, fallback=final_url)
                resolved_url = final_url
                break

            data_p = c_wiz_element.get("data-p")
            obj = json.loads(data_p.replace("%.@.", '[\"garturlreq\",'))

            # 4. POST to batchexecute
            payload = {
                "f.req": json.dumps([[["Fbv4je", json.dumps(obj[:-6] + obj[-2:]), "null", "generic"]]])
            }
            batch_url = "https://news.google.com/_/DotsSplashUi/data/batchexecute"
            if not await _take_turn():
                break
            response = await client.post(
                batch_url, headers=_batch_headers(final_url), data=payload, timeout=settings.REQUEST_TIMEOUT,
            )
            if _slowed_down(response):
                break
            response.raise_for_status()

            # 5. Extract final URL
            article_url = _parse_batch_execute_response(response.text)
            if article_url:
                logger.debug("Resolved via batchexecute", original=url, resolved=article_url)
                resolved_url = article_url
            else:
                logger.warning("batchexecute parsing failed, falling back to original", url=url)
            break

        except Exception as e:
            logger.warning(
                "Redirect resolution attempt failed",
                url=url, attempt=attempt + 1, error=str(e),
            )
            if not _worth_retrying(e):
                break
            if attempt < settings.FETCH_RETRIES - 1:
                await asyncio.sleep(settings.BACKOFF_BASE ** attempt)

    # 6. Cache the resolved URL (only if it actually resolved to something different)
    if resolved_url != url:
        try:
            await redis_client.set(cache_key, resolved_url, ex=RESOLVED_URL_TTL)
        except Exception as e:
            logger.debug("URL cache write failed (non-critical)", url=url, error=str(e))

    return resolved_url


# --- The fallback, and the order of the two ---


# What Chrome sends (matching BROWSER_USER_AGENT's version and platform): only its user agent, with Python's
# other headers, was easy to tell from a browser. Its accept-encoding (gzip, deflate, br, zstd) is httpx's own,
# with brotli and zstandard installed.
_CHROME = re.search(r"Chrome/(\d+)", _BROWSER_UA).group(1)
_CHROME_HINTS = {
    "sec-ch-ua": f'"Chromium";v="{_CHROME}", "Google Chrome";v="{_CHROME}", "Not_A Brand";v="99"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}
# Opening an article's link from outside Google, as from a feed reader: no referer, so our site isn't named
_PAGE_HEADERS = {
    **_CHROME_HINTS,
    "upgrade-insecure-requests": "1",
    "user-agent": _BROWSER_UA,
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,"
              "application/signed-exchange;v=b3;q=0.7",
    "sec-fetch-site": "none",
    "sec-fetch-mode": "navigate",
    "sec-fetch-user": "?1",
    "sec-fetch-dest": "document",
    "accept-language": "en-US,en;q=0.9",
    "priority": "u=0, i",
}


def _batch_headers(page_url: str) -> dict:
    """What the article's page sends with its own request for the publisher's link."""
    return {
        **_CHROME_HINTS,
        "user-agent": _BROWSER_UA,
        "content-type": "application/x-www-form-urlencoded;charset=UTF-8",
        "x-same-domain": "1",
        "accept": "*/*",
        "origin": "https://news.google.com",
        "sec-fetch-site": "same-origin",
        "sec-fetch-mode": "cors",
        "sec-fetch-dest": "empty",
        "referer": page_url,
        "accept-language": "en-US,en;q=0.9",
        "priority": "u=1, i",
    }


_ARTICLE_ID = re.compile(r"news\.google\.com/(?:rss/)?articles/([^/?#]+)")
_BATCH_URL = "https://news.google.com/_/DotsSplashUi/data/batchexecute"

# The fallback only runs for links the custom resolver failed on; if that's
# every link (Google changed something), don't fire them all at once.
_FALLBACK_SEMAPHORE = asyncio.Semaphore(5)


def _is_unresolved(url: str) -> bool:
    try:
        return httpx.URL(url).host == "news.google.com"
    except httpx.InvalidURL:
        return False


async def decode_with_signature(client: httpx.AsyncClient, url: str) -> Optional[str]:
    """Decodes a Google News article URL via its signature/timestamp. Returns None if it can't."""
    match = _ARTICLE_ID.search(url)
    if not match:
        return None
    article_id = match.group(1)

    async with _FALLBACK_SEMAPHORE:
        if not await _take_turn():
            return None
        page = await client.get(
            f"https://news.google.com/rss/articles/{article_id}",
            headers=_PAGE_HEADERS,
            follow_redirects=True,
            timeout=settings.REQUEST_TIMEOUT,
        )
        if _slowed_down(page):
            return None
        page.raise_for_status()
        element = BeautifulSoup(page.text, "html.parser").select_one("c-wiz > div[jscontroller]")
        signature = element.get("data-n-a-sg") if element else None
        timestamp = element.get("data-n-a-ts") if element else None
        if not signature or not timestamp:
            return None

        inner = (
            '["garturlreq",[["X","X",["X","X"],null,null,1,1,"US:en",null,1,null,null,null,null,null,0,1],'
            f'"X","X",1,[1,1,1],1,1,null,0,0,null,0],"{article_id}",{timestamp},"{signature}"]'
        )
        if not await _take_turn():
            return None
        response = await client.post(
            _BATCH_URL,
            headers=_batch_headers(str(page.url)),
            content=f"f.req={quote(json.dumps([[['Fbv4je', inner]]]))}",
            timeout=settings.REQUEST_TIMEOUT,
        )
        if _slowed_down(response):
            return None
        response.raise_for_status()

    try:
        # Body is ")]}'\n\n<json>"; the first entry's third element is a JSON string ["garturlres", "<url>", ...]
        decoded = json.loads(json.loads(response.text.split("\n\n")[1])[0][2])[1]
    except (IndexError, KeyError, TypeError, ValueError):
        return None
    if isinstance(decoded, str) and decoded.startswith("http") and not _is_unresolved(decoded):
        return decoded
    return None


async def resolve_link(client: httpx.AsyncClient, redis_client: aioredis.Redis, url: str) -> str:
    """Resolves a headline link: custom resolver first, fallback only if it failed."""
    try:
        return await _resolve_link(client, redis_client, url)
    finally:
        await _GOOGLE.remember(redis_client, _GOOGLE_HOST)  # If Google paused it (or a pause was forgotten), for a restart
        await _remember_cookies(client, redis_client)


async def _resolve_link(client: httpx.AsyncClient, redis_client: aioredis.Redis, url: str) -> str:
    if not _is_unresolved(url):
        return url  # Already a publisher link (e.g. Hacker News); nothing to resolve
    resolved = await resolve_redirect(client, redis_client, url)
    if not _is_unresolved(resolved) or _GOOGLE.paused(_GOOGLE_HOST):  # Paused: a later refresh resolves it
        return resolved

    try:
        fallback = await decode_with_signature(client, url)
    except Exception as e:
        logger.warning("Fallback link resolution errored", url=url, error=str(e))
        fallback = None

    if fallback is None:
        logger.warning("Custom and fallback link resolution both failed", url=url)
        return resolved

    # Debug, not info: if the custom resolver breaks, this fires for every link every
    # refresh. Its own warnings ("falling back") say that it broke.
    logger.debug("Resolved link via fallback", url=url, resolved=fallback)
    try:
        # Overwrites anything the custom resolver cached (e.g. a Google landing URL)
        await redis_client.set(f"{RESOLVED_URL_PREFIX}{url}", fallback, ex=RESOLVED_URL_TTL)
    except Exception as e:
        logger.debug("URL cache write failed (non-critical)", url=url, error=str(e))
    return fallback
