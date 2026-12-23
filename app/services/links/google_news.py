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
that breaks one method, the other may still work. It reads the page the custom
resolver opened, and opens it itself only if that one couldn't.

Every request to Google goes through its gate (services/google.py), with the feeds': its pace,
its pause (a 429/503 isn't retried; the link stays Google's, uncached, until it reopens), and
Chrome's headers.
"""

import asyncio
import json
import re
from typing import Optional, Tuple
from urllib.parse import quote

import httpx
import redis.asyncio as aioredis
import structlog
from bs4 import BeautifulSoup

from config import settings
from services import google

logger = structlog.get_logger(__name__)

# --- The custom resolver ---

RESOLVED_URL_PREFIX = "resolved_url:"
RESOLVED_URL_TTL = 86400  # 24 hours
_BATCH_URL = "https://news.google.com/_/DotsSplashUi/data/batchexecute"


def _worth_retrying(error: Exception) -> bool:
    """Network errors and 5xx may pass; another 4xx, or a page we can't read, won't change on asking again."""
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code >= 500
    return isinstance(error, httpx.RequestError)


def _is_publishers_link(link) -> bool:
    return isinstance(link, str) and link.startswith(("http://", "https://")) and not google.is_google_link(link)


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


async def _open_page(client: httpx.AsyncClient, url: str) -> Optional[httpx.Response]:
    """What a Google News address leads to: Google's article page, or the publisher's. None if Google is paused or refuses."""
    route = await google.gate.turn("link")
    if not route:
        return None
    page = await client.get(url, headers=google.PAGE_HEADERS, follow_redirects=True, timeout=settings.REQUEST_TIMEOUT,
                            extensions=route.extensions)
    if google.is_googles_page(page.url):  # Whatever the publisher answered (a 403 to bots), its URL is what's asked for
        if google.gate.answer(page):
            return None
        page.raise_for_status()
    return page


async def _ask_for_link(client: httpx.AsyncClient, page: httpx.Response, **body) -> Optional[str]:
    """
    Google's answer to an article page's own request for the publisher's link, sent through the connection the
    page was opened with; None if Google is paused or refuses. `body`: httpx's data or content.
    """
    route = page.request.extensions["route"]
    if not await google.gate.turn("link", route):
        return None
    response = await client.post(_BATCH_URL, headers=google.batch_headers(str(page.url)), timeout=settings.REQUEST_TIMEOUT,
                                 extensions=route.extensions, **body)
    if google.gate.answer(response):
        return None
    response.raise_for_status()
    return response.text


async def _keep(redis_client: aioredis.Redis, url: str, link: str) -> None:
    """Caches a publisher's link found."""
    try:
        await redis_client.set(f"{RESOLVED_URL_PREFIX}{url}", link, ex=RESOLVED_URL_TTL)
    except Exception as e:
        logger.debug("URL cache write failed (non-critical)", url=url, error=str(e))


async def _ask_with_payload(client: httpx.AsyncClient, url: str, page: httpx.Response) -> Optional[str]:
    """The publisher's link, asked for with the payload on the article's page (`c-wiz[data-p]`); None if it isn't found."""
    element = BeautifulSoup(page.text, "html.parser").select_one("c-wiz[data-p]")
    if not element:
        logger.warning("Could not find c-wiz element, falling back", url=url, page=str(page.url))
        return None
    obj = json.loads(element.get("data-p").replace("%.@.", '[\"garturlreq\",'))
    payload = {"f.req": json.dumps([[["Fbv4je", json.dumps(obj[:-6] + obj[-2:]), "null", "generic"]]])}
    answer = await _ask_for_link(client, page, data=payload)
    if answer is None:
        return None
    link = _parse_batch_execute_response(answer)
    if not _is_publishers_link(link):
        logger.warning("batchexecute parsing failed, falling back to original", url=url)
        return None
    return link


async def resolve_redirect(
    client: httpx.AsyncClient,
    redis_client: aioredis.Redis,
    url: str,
) -> Tuple[str, Optional[httpx.Response]]:
    """
    Resolves a Google News RSS URL: from the Redis URL cache (24h TTL), else where it redirects to, else by the
    batchexecute API. Returns the publisher's URL, or `url` if it wasn't found, and Google's article page if it
    opened one.
    """
    try:
        cached = await redis_client.get(f"{RESOLVED_URL_PREFIX}{url}")
        if cached:
            logger.debug("URL cache hit", url=url)
            return cached, None
    except Exception as e:
        logger.debug("URL cache lookup failed (non-critical)", url=url, error=str(e))

    page = None
    for attempt in range(settings.FETCH_RETRIES):
        try:
            opened = await _open_page(client, url)
            if opened is None:
                break
            if google.is_googles_page(opened.url):
                page = opened
                link = await _ask_with_payload(client, url, page)
            else:
                link = str(opened.url)
            if link and link != url:
                logger.debug("Resolved by the custom resolver", original=url, resolved=link)
                await _keep(redis_client, url, link)
            return link or url, page
        except Exception as e:
            logger.warning(
                "Redirect resolution attempt failed",
                url=url, attempt=attempt + 1, error=str(e),
            )
            if not _worth_retrying(e):
                break
            if attempt < settings.FETCH_RETRIES - 1:
                await asyncio.sleep(settings.BACKOFF_BASE ** attempt)
    return url, page


# --- The fallback, and the order of the two ---


_ARTICLE_ID = re.compile(r"news\.google\.com/(?:rss/)?articles/([^/?#]+)")


async def decode_with_signature(
    client: httpx.AsyncClient, url: str, page: Optional[httpx.Response] = None,
) -> Optional[str]:
    """
    Decodes a Google News article URL via the signature/timestamp on its page (`page`, if already opened).
    Returns None if it can't.
    """
    match = _ARTICLE_ID.search(url)
    if not match:
        return None
    article_id = match.group(1)

    page = page or await _open_page(client, f"https://news.google.com/rss/articles/{article_id}")
    if page is None:
        return None
    element = BeautifulSoup(page.text, "html.parser").select_one("c-wiz > div[jscontroller]")
    signature = element.get("data-n-a-sg") if element else None
    timestamp = element.get("data-n-a-ts") if element else None
    if not signature or not timestamp:
        return None

    inner = (
        '["garturlreq",[["X","X",["X","X"],null,null,1,1,"US:en",null,1,null,null,null,null,null,0,1],'
        f'"X","X",1,[1,1,1],1,1,null,0,0,null,0],"{article_id}",{timestamp},"{signature}"]'
    )
    answer = await _ask_for_link(client, page, content=f"f.req={quote(json.dumps([[['Fbv4je', inner]]]))}")
    if answer is None:
        return None

    try:
        # Body is ")]}'\n\n<json>"; the first entry's third element is a JSON string ["garturlres", "<url>", ...]
        decoded = json.loads(json.loads(answer.split("\n\n")[1])[0][2])[1]
    except (IndexError, KeyError, TypeError, ValueError):
        return None
    return decoded if _is_publishers_link(decoded) else None


async def resolve_link(client: httpx.AsyncClient, redis_client: aioredis.Redis, url: str) -> str:
    """Resolves a headline link: custom resolver first, fallback only if it failed."""
    try:
        return await _resolve_link(client, redis_client, url)
    finally:
        await google.gate.remember(redis_client)  # If Google paused it (or a pause was forgotten), and its cookies, for a restart


async def _resolve_link(client: httpx.AsyncClient, redis_client: aioredis.Redis, url: str) -> str:
    if not google.is_google_link(url):
        return url  # Already a publisher link (e.g. Hacker News); nothing to resolve
    resolved, page = await resolve_redirect(client, redis_client, url)
    if not google.is_google_link(resolved) or google.gate.paused("link"):  # Paused: resolved once it reopens
        return resolved

    try:
        fallback = await decode_with_signature(client, url, page)
    except Exception as e:
        logger.warning("Fallback link resolution errored", url=url, error=str(e))
        fallback = None

    if fallback is None:
        logger.warning("Custom and fallback link resolution both failed", url=url)
        return resolved

    # Debug, not info: if the custom resolver breaks, this fires for every link every
    # refresh. Its own warnings ("falling back") say that it broke.
    logger.debug("Resolved link via fallback", url=url, resolved=fallback)
    await _keep(redis_client, url, fallback)
    return fallback
