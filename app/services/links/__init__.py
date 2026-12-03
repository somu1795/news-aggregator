"""
Headline links: a feed's link can point at an aggregator (Google News) rather
than the publisher. resolve_links() replaces each with the publisher's own;
links that already are the publisher's are left as they are.
"""

import asyncio
from typing import Dict, List

import httpx
import redis.asyncio as aioredis
import structlog

from config import settings
from services.links.google_news import RESOLVED_URL_PREFIX, _is_unresolved, resolve_link

logger = structlog.get_logger(__name__)

# Link resolution talks to Google; a refresh can have ~200 new links (first run),
# so bound it instead of firing them all at once.
_RESOLVE_SEMAPHORE = asyncio.Semaphore(10)


async def _within_budget(redis_client: aioredis.Redis, headlines: List[Dict]) -> List[str]:
    """
    The distinct links to resolve now: every link but Google's not yet resolved beyond
    LINK_RESOLVE_BUDGET of them, the newest first. Those stay Google's until a later refresh.
    """
    links = sorted({h["link"] for h in headlines})
    google = [link for link in links if _is_unresolved(link)]
    try:
        cached = await redis_client.mget([f"{RESOLVED_URL_PREFIX}{link}" for link in google]) if google else []
    except Exception as e:
        logger.debug("URL cache lookup failed (non-critical)", error=str(e))
        cached = [None] * len(google)
    new = [link for link, hit in zip(google, cached) if not hit]
    if len(new) <= settings.LINK_RESOLVE_BUDGET:
        return links
    newest = {}
    for h in headlines:
        newest[h["link"]] = max(newest.get(h["link"], 0), h.get("published") or 0)
    later = set(sorted(new, key=lambda link: newest[link], reverse=True)[settings.LINK_RESOLVE_BUDGET:])
    logger.info("Google links left for a later refresh", count=len(later))
    return [link for link in links if link not in later]


async def resolve_links(client: httpx.AsyncClient, redis_client: aioredis.Redis, headlines: List[Dict]) -> None:
    """Resolves each distinct link once and updates every headline that uses it."""
    links = await _within_budget(redis_client, headlines)

    async def resolve(link: str) -> str:
        async with _RESOLVE_SEMAPHORE:
            return await resolve_link(client, redis_client, link)

    # The custom resolver runs first; a fallback runs only for links it failed on.
    results = await asyncio.gather(*(resolve(link) for link in links), return_exceptions=True)
    resolved = {}
    for link, result in zip(links, results):
        if isinstance(result, Exception):
            logger.warning("Failed to resolve redirect", link=link, error=str(result))
        else:
            resolved[link] = result
    for headline in headlines:
        headline["link"] = resolved.get(headline["link"], headline["link"])
