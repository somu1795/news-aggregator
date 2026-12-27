"""
What the refresher remembers about each feed between cycles (FeedState): its last headlines and validators,
when it's next due, its health; and its copy in Redis (save, restore), so a restarted refresher takes it up.
"""

import json
import time
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional

import redis.asyncio as aioredis
import structlog

from config import settings
from keys import feed_state_key

logger = structlog.get_logger(__name__)


@dataclass
class FeedState:
    items: List[Dict] = field(default_factory=list)  # Its last parsed headlines
    etag: Optional[str] = None
    last_modified: Optional[str] = None
    interval: float = 0.0  # Seconds until it's fetched again: 0 is every cycle
    next_fetch: float = 0.0  # time.monotonic()
    plain: bool = False  # Asked as a plain HTTP client, not as a browser (FeedPoller._ask)
    # Its health (note_health), by the wall clock, which a restart keeps: when it last gave a usable
    # answer (a 304, or a feed with headlines), since when it's been watched, its last error, and
    # whether it's been reported as not working
    answered_at: Optional[float] = None
    watched_since: float = field(default_factory=lambda: time.time())
    error: Optional[str] = None
    reported: bool = False

    def answered(self) -> None:
        """It gave a usable answer."""
        self.answered_at, self.error = time.time(), None

    def date_when_first_seen(self, headlines: List[Dict]) -> None:
        """
        Dates a headline its feed gives no date (`undated`), or dates in the future, to now, when first seen, and
        keeps that date: an undated one for good, one dated ahead while the feed keeps its own (`dated_ahead`),
        also once that has come. Otherwise it would read as new at every fetch, or lead "newest" until its time
        comes (Dec 2026: Daily Maverick's local times marked GMT, 2 hours ahead; ESPN's 10).
        """
        now, before = time.time(), {h["title"]: h for h in self.items}
        for headline in headlines:
            known, dated = before.get(headline["title"], {}), headline["published"]
            if headline.get("undated"):
                headline["published"] = known.get("published", now)
            elif known.get("dated_ahead") == dated:
                headline.update(published=known["published"], dated_ahead=dated)
            elif dated > now:
                headline.update(published=now, dated_ahead=dated)

    def schedule(self, changed: bool) -> None:
        """New headlines: fetch every cycle; none: skip a cycle, then twice as long each time (10, 20, 30 min)."""
        if changed:
            self.interval = 0.0
        else:
            self.interval = min(settings.FEED_MAX_INTERVAL_SECONDS,
                                max(2 * settings.REFRESH_INTERVAL_SECONDS, self.interval * 2))
        # A little early, so a feed due "in 10 minutes" is fetched by the cycle that starts then
        self.next_fetch = time.monotonic() + self.interval - settings.REFRESH_INTERVAL_SECONDS / 4

    def note_health(self, source_name: str) -> bool:
        """
        Notes a feed that has given no usable answer (a 304, or a feed with headlines) for
        FEED_DOWN_SECONDS, once in the log and in its state (which the monthly review reads:
        services/feeds/status.py), and again when it works. True if it noted either. Otherwise a broken
        feed goes unnoticed, its share of a tab taken by the others: Hacker News answered 419 for a week,
        the Guardian refused us for three days, Kyodo's feed was gone (Nov 2026).
        """
        silent = time.time() - (self.answered_at or self.watched_since)
        down = silent >= settings.FEED_DOWN_SECONDS
        if down == self.reported:
            return False
        if down:
            logger.error("Feed not working", source=source_name, hours=round(silent / 3600), error=self.error)
        else:
            logger.info("Feed working again", source=source_name)
        self.reported = down
        return True


async def save(redis_client: aioredis.Redis, feeds: Dict[str, FeedState], urls: Iterable[str]) -> bool:
    """
    Writes these feeds' states to Redis, without the articles' texts (the summarizer's copy is kept apart).
    False if Redis is unavailable.
    """
    now, mono = time.time(), time.monotonic()
    try:
        async with redis_client.pipeline(transaction=False) as pipe:
            for url in urls:
                state = feeds[url]
                pipe.set(feed_state_key(url), json.dumps({
                    "url": url, "etag": state.etag, "last_modified": state.last_modified, "interval": state.interval,
                    "plain": state.plain, "answered_at": state.answered_at, "watched_since": state.watched_since,
                    "error": state.error, "reported": state.reported, "next_fetch": now + state.next_fetch - mono,
                    "items": [{k: v for k, v in h.items() if k != "feed_text"} for h in state.items],
                }), ex=settings.FEED_STATE_TTL_SECONDS)
            await pipe.execute()
        return True
    except aioredis.RedisError as e:
        logger.warning("Feed states not saved", error=str(e))
        return False


async def restore(redis_client: aioredis.Redis) -> Dict[str, FeedState]:
    """The states a previous run left in Redis, by feed URL; those read so far if Redis fails."""
    feeds: Dict[str, FeedState] = {}
    now, mono = time.time(), time.monotonic()
    try:
        async for key in redis_client.scan_iter(match="feed-state:*"):
            value = await redis_client.get(key)
            if not value:
                continue
            saved = json.loads(value)
            feeds[saved["url"]] = FeedState(
                items=saved["items"], etag=saved["etag"], last_modified=saved["last_modified"],
                interval=saved["interval"], next_fetch=mono + saved["next_fetch"] - now,
                plain=saved.get("plain", False), answered_at=saved.get("answered_at"),
                watched_since=saved.get("watched_since", now), error=saved.get("error"),
                reported=saved.get("reported", False))
        if feeds:
            logger.info("Feed states restored", feeds=len(feeds))
    except (aioredis.RedisError, ValueError, KeyError, TypeError) as e:
        logger.warning("Feed states not restored", error=str(e))
    return feeds
