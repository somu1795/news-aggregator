"""
Publisher links found on Bing News for the Google News headlines waiting for Google's (services/links),
without asking Google: Bing's news search, asked for a headline's title, often lists the same article with
the publisher's own link (in its click counter: services/feeds/parse.article_link). A result is taken only
when its title is the headline's and its link is on the site Google named as the publisher ("site"); a copy
elsewhere (MSN's) or another outlet's is not. A link found goes where Google's resolver puts its own
(RESOLVED_URL_PREFIX), so the next refresh puts it in.

Measured Dec 11, 2026, on 20 waiting headlines: 9 found at the publisher's site, 4 only as MSN copies, 1 as
another outlet's, 6 not at all. Bing's search runs hours behind the news, so a headline not found is asked
again after BING_RETRY_SECONDS. One lookup every BING_LOOKUP_GAP_SECONDS, the newest headlines first; an
answer that isn't a feed (a refusal, a challenge page) pauses them for BING_PAUSE_SECONDS.
"""

import asyncio
import difflib
import hashlib
import re
import time
from collections import Counter
from typing import Dict, Optional
from urllib.parse import urlparse

import feedparser
import httpx
import redis.asyncio as aioredis
import structlog

from config import settings
from services import links
from services.feeds.parse import article_link
from services.links.google_news import RESOLVED_URL_PREFIX, RESOLVED_URL_TTL

logger = structlog.get_logger(__name__)

SEARCH = "https://www.bing.com/news/search"
PAUSE_KEY = "bing-paused"  # In Redis, so a pause outlasts a restart
SAME_TITLE = 0.9  # How alike two titles must be (difflib's ratio, on their words): Bing's punctuation may differ
IDLE_SECONDS = 30.0  # How long the lookups rest when none is due
HEADERS = {
    "User-Agent": settings.BROWSER_USER_AGENT,
    "Accept": "application/rss+xml,application/xml;q=0.9,*/*;q=0.5",
    "Accept-Language": "en-US,en;q=0.5",
}

counts: Counter = Counter()  # This hour's lookups: asked, found, refused
_hour_started = time.monotonic()


class BingRefused(Exception):
    pass


def tried_key(link: str) -> str:
    """Redis key marking a Google link looked up on Bing lately (and not found)."""
    return "bing-tried:" + hashlib.sha256(link.encode()).hexdigest()[:32]


def _words(title: str) -> str:
    return re.sub(r"\W+", " ", title.lower()).strip()


def _on_site(link: str, site: str) -> bool:
    host = (urlparse(link).hostname or "").removeprefix("www.")
    return host == site or host.endswith("." + site)


def search_title(headline: Dict) -> str:
    """The headline's title without the " - Publisher" Google appends."""
    title, suffix = headline["title"], " - " + headline["source"]
    return title[:-len(suffix)] if len(title) > len(suffix) and title.endswith(suffix) else title


async def find(client: httpx.AsyncClient, title: str, site: str) -> Optional[str]:
    """The publisher's link for the headline `title` on `site`, as Bing News lists it; None if it doesn't. BingRefused."""
    try:
        response = await client.get(SEARCH, params={"q": title, "format": "rss"}, headers=HEADERS, follow_redirects=True)
    except httpx.HTTPError as e:
        raise BingRefused(type(e).__name__)
    if response.status_code != 200 or "xml" not in response.headers.get("content-type", ""):
        raise BingRefused(f"HTTP {response.status_code} ({response.headers.get('content-type', 'no type')})")
    for entry in feedparser.parse(response.content).entries:
        link = article_link(entry.get("link") or "")
        if (link and _on_site(link, site)
                and difflib.SequenceMatcher(None, _words(title), _words(entry.get("title") or "")).ratio() >= SAME_TITLE):
            return link
    return None


async def look_up_waiting(client: httpx.AsyncClient, redis_client: aioredis.Redis) -> int:
    """
    Looks the waiting headlines up on Bing, the newest first, those not tried lately and still waiting,
    until none is left or Bing refuses. Returns how many it found.
    """
    found = 0
    for headline in links.lookups():
        link = headline["link"]
        if await redis_client.exists(PAUSE_KEY):
            break
        if not links.looked_for(link) or await redis_client.exists(tried_key(link), f"{RESOLVED_URL_PREFIX}{link}"):
            continue  # No longer shown, tried lately, or Google's resolver has it
        try:
            publisher_link = await find(client, search_title(headline), headline["site"])
        except BingRefused as e:
            counts["refused"] += 1
            await redis_client.set(PAUSE_KEY, 1, ex=settings.BING_PAUSE_SECONDS)
            logger.warning("Bing refused a lookup, pausing them", error=str(e), seconds=settings.BING_PAUSE_SECONDS)
            break
        counts["asked"] += 1
        await redis_client.set(tried_key(link), 1, ex=settings.BING_RETRY_SECONDS)
        if publisher_link:
            await redis_client.set(f"{RESOLVED_URL_PREFIX}{link}", publisher_link, ex=RESOLVED_URL_TTL)
            counts["found"] += 1
            found += 1
        report()
        await asyncio.sleep(settings.BING_LOOKUP_GAP_SECONDS)
    return found


def report() -> None:
    """Once an hour: how many lookups Bing answered, found a link for, and refused."""
    global _hour_started
    if time.monotonic() - _hour_started < 3600:
        return
    logger.info("Bing, the past hour", asked=counts["asked"], found=counts["found"], refused=counts["refused"],
                waiting=len(links.lookups()))
    counts.clear()
    _hour_started = time.monotonic()


async def run(client: httpx.AsyncClient, redis_client: aioredis.Redis) -> None:
    """The lookups, for the refresher's whole life (an asyncio task beside the refresh cycles)."""
    while True:
        try:
            await look_up_waiting(client, redis_client)
        except Exception as e:  # The lookups must outlive any one's failure
            logger.warning("Bing lookups failed, carrying on", error=str(e) or type(e).__name__)
        report()
        await asyncio.sleep(IDLE_SECONDS)
