"""
Headline links: a feed's link can point at an aggregator (Google News) rather than the publisher.
Each refresh phase (main views, topic views) replaces every Google link whose publisher's link is
known (apply_resolved) and leaves the others waiting for the resolver (run), which resolves them in
the background, one at a time, the newest first, through Google's gate (services/google.py), resting
GOOGLE_LINK_REST_SECONDS after each so the feeds go first.
A link left waiting is the publisher's from the next refresh after the resolver reaches it; until
then it stays Google's, which still leads to the article.

Until Dec 2026 links were resolved inside the refresh, at most a budget of them per phase so they fit
its time limit: Google got bursts at each phase's start, and the rest waited (665 of them on Dec 6).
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

# By refresh phase: {link: its newest headline's time}, the Google links its last refresh couldn't
# replace. Each refresh replaces its own, so links no longer shown stop waiting.
_waiting: Dict[str, Dict[str, float]] = {}
# By refresh phase: {link: its headline}, the waiting links whose publisher's site Google named ("site", from
# the feed), for looking them up elsewhere (services/links/bing.py). Replaced with _waiting.
_lookups: Dict[str, Dict[str, Dict]] = {}


async def apply_resolved(redis_client: aioredis.Redis, headlines: List[Dict], phase: str) -> None:
    """Replaces each Google link whose publisher's link is known; the others wait for the resolver."""
    links = sorted({h["link"] for h in headlines if google.is_google_link(h["link"])})
    try:
        cached = await redis_client.mget([f"{RESOLVED_URL_PREFIX}{link}" for link in links]) if links else []
    except Exception as e:
        logger.debug("URL cache lookup failed (non-critical)", error=str(e))
        cached = [None] * len(links)
    resolved = {link: hit for link, hit in zip(links, cached) if hit}
    waiting, lookups = {}, {}
    for headline in headlines:
        link = headline["link"]
        if link in resolved:
            headline["link"] = resolved[link]
        elif google.is_google_link(link):
            waiting[link] = max(waiting.get(link, 0), headline.get("published") or 0)
            if headline.get("site"):
                lookups[link] = headline
    _waiting[phase] = waiting
    _lookups[phase] = lookups


def looked_for(link: str) -> bool:
    """Whether the link still waits, with its publisher's site known (lookups)."""
    return any(link in phase for phase in _lookups.values())


def lookups() -> List[Dict]:
    """The waiting links' headlines whose publisher's site is known, the newest first; each link once."""
    found = {link: headline for phase in _lookups.values() for link, headline in phase.items()}
    return sorted(found.values(), key=lambda h: h.get("published") or 0, reverse=True)


def waiting() -> int:
    """How many Google links wait for the resolver."""
    return len({link for links in _waiting.values() for link in links})


async def resolve_waiting(client: httpx.AsyncClient, redis_client: aioredis.Redis) -> int:
    """
    Resolves the waiting links one at a time, the newest first, until none is left or Google's gate
    closes. Returns how many it resolved. One it couldn't resolve waits for the next refresh to list it again.
    """
    done = 0
    while not google.gate.paused("link"):
        candidates = {link: published for links in _waiting.values() for link, published in links.items()}
        if not candidates:
            break
        link = max(candidates, key=candidates.get)
        for links in _waiting.values():
            links.pop(link, None)
        if await resolve_link(client, redis_client, link) != link:
            done += 1
        if any(_waiting.values()):  # Feeds take their turns meanwhile; each connection sharing the turns rests as long between its links
            rest = random.uniform(settings.GOOGLE_LINK_REST_SECONDS, settings.GOOGLE_LINK_REST_MAX_SECONDS)
            await asyncio.sleep(rest / google.gate.sharing("link"))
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
