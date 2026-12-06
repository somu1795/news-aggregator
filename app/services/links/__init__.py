"""
Headline links: a feed's link can point at an aggregator (Google News) rather than the publisher.
Each refresh phase replaces every Google link whose publisher's link is known (apply_resolved). The
main views leave the others waiting for the resolver (run), which resolves them in the background,
one at a time, the newest first, through Google's gate (services/google.py), resting
GOOGLE_LINK_REST_SECONDS after each so the feeds go first. A link left
waiting is the publisher's from the next refresh after the resolver reaches it; until then it stays
Google's, which still leads to the article. The topic tabs keep Google's for the links not known.

Until Dec 2026 links were resolved inside the refresh, at most a budget of them per phase so they fit
its time limit: Google got bursts at each phase's start, and the rest waited (665 of them on Dec 6).
Then the topic tabs' links waited for the resolver too: 9 in 10 of those waiting, they kept it asking
Google until it refused, about 2.5 times an hour, pausing its feeds as well.
"""

import asyncio
import random
from typing import Dict, List

import httpx
import redis.asyncio as aioredis
import structlog

from config import settings
from services import google
from services.links.google_news import RESOLVED_URL_PREFIX, resolve_link

logger = structlog.get_logger(__name__)

IDLE_SECONDS = 5.0  # How long the resolver rests when nothing waits, or Google's gate is closed

# {link: its newest headline's time}, the Google links the main views' last refresh couldn't replace.
# Each refresh replaces them, so links no longer shown stop waiting.
_waiting: Dict[str, float] = {}


async def apply_resolved(redis_client: aioredis.Redis, headlines: List[Dict], resolve_rest: bool) -> None:
    """
    Replaces each Google link whose publisher's link is known. With `resolve_rest` (the main views),
    the others wait for the resolver; without (the topic tabs), they stay Google's.
    """
    links = sorted({h["link"] for h in headlines if google.is_google_link(h["link"])})
    try:
        cached = await redis_client.mget([f"{RESOLVED_URL_PREFIX}{link}" for link in links]) if links else []
    except Exception as e:
        logger.debug("URL cache lookup failed (non-critical)", error=str(e))
        cached = [None] * len(links)
    resolved = {link: hit for link, hit in zip(links, cached) if hit}
    waiting = {}
    for headline in headlines:
        link = headline["link"]
        if link in resolved:
            headline["link"] = resolved[link]
        elif google.is_google_link(link):
            waiting[link] = max(waiting.get(link, 0), headline.get("published") or 0)
    if resolve_rest:
        _waiting.clear()
        _waiting.update(waiting)


def waiting() -> int:
    """How many Google links wait for the resolver."""
    return len(_waiting)


async def resolve_waiting(client: httpx.AsyncClient, redis_client: aioredis.Redis) -> int:
    """
    Resolves the waiting links one at a time, the newest first, until none is left or Google's gate
    closes. Returns how many it resolved. One it couldn't resolve waits for the next refresh to list it again.
    """
    done = 0
    while not google.gate.paused() and _waiting:
        link = max(_waiting, key=_waiting.get)
        del _waiting[link]
        if await resolve_link(client, redis_client, link) != link:
            done += 1
        if _waiting:  # Feeds take their turns meanwhile
            await asyncio.sleep(random.uniform(settings.GOOGLE_LINK_REST_SECONDS, settings.GOOGLE_LINK_REST_MAX_SECONDS))
    google.gate.counts["resolved"] += done
    return done


async def run(client: httpx.AsyncClient, redis_client: aioredis.Redis) -> None:
    """The resolver, for the refresher's whole life (an asyncio task beside the refresh cycles)."""
    while True:
        try:
            await resolve_waiting(client, redis_client)
        except Exception as e:  # The resolver must outlive any one link's failure
            logger.warning("Link resolver failed, carrying on", error=str(e) or type(e).__name__)
        await asyncio.sleep(IDLE_SECONDS)
