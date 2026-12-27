"""
Fetching feeds politely. The refresher keeps one FeedPoller for its whole
life (a single long-lived process): what it remembers about each feed and
host between cycles is what makes polling polite (see FeedPoller.fetch).

A concurrency semaphore, not a rate limiter, bounds outgoing requests without
throttling throughput.
"""

import asyncio
import random
import time
from collections import Counter
from typing import Dict, Iterable, List, Optional
from urllib.parse import urlparse

import httpx
import redis.asyncio as aioredis
import structlog

from catalog import Catalog, NewsSource, TopicSource
from config import settings
from keys import TOPIC_BATCH_KEY
from services.feeds import feed_state
from services.feeds.feed_state import FeedState
from services.feeds.host_limits import HostLimits
from services.feeds.parse import parse

logger = structlog.get_logger(__name__)

# Concurrency semaphore — limits parallel outgoing HTTP requests.
# Much more efficient than the previous 20-req/min rate limiter which
# guaranteed 90s+ latency on cache misses with 30+ headlines to resolve.
_OUTGOING_SEMAPHORE = asyncio.Semaphore(15)


_FEED_HEADERS = {
    "User-Agent": settings.BROWSER_USER_AGENT,
    "Accept": "application/xml,application/xhtml+xml,text/html;q=0.9, text/plain;q=0.8,*/*;q=0.5",
    "Accept-Language": "en-US,en;q=0.5",
}


MAX_FEED_BYTES = 10_000_000  # The largest feeds are ~1 MB


def _refused(status: int) -> bool:
    """An answer that may depend on who asks: a 4xx other than gone (404, 410) or slow down (429)."""
    return 400 <= status < 500 and status not in (404, 410, 429)


class FeedPoller(HostLimits):
    """
    Every feed's last headlines, validators and schedule, and every host's pause, kept between cycles; and in
    Redis, so a restarted refresher takes them up (restore). Without them every feed was due at once after a
    restart: ~100 Google feeds asked within minutes drew a 429 and a 10-minute pause on every restart. A feed's
    state (services/feeds/feed_state.py) is saved after each round of fetches that asked it; if Redis is
    unavailable, a restart starts afresh, as before.
    """

    def __init__(self, redis_client: Optional[aioredis.Redis] = None, gates: Iterable = ()):
        super().__init__("feeds")
        self.redis = redis_client
        # Hosts asked only through a gate of their own (services/google.py): its pace, pause and headers, not ours
        self.gates = {gate.host: gate for gate in gates}
        self.feeds: Dict[str, FeedState] = {}  # By feed URL
        self.dirty: set = set()  # Feeds asked since their state was last saved
        # The topic feeds' batch: {"at": when it began (monotonic time), "done": its slices asked,
        # "results": {source name: headlines}, "missed": names of those it left out for a paused host}
        self.topic_feeds: Dict = {"at": float("-inf"), "done": 0, "results": {}, "missed": set()}

    async def fetch(self, client: httpx.AsyncClient, source_name: str, url: str) -> List[Dict]:
        """
        A feed's headlines, fetched politely:
        - each feed has its own interval: a fetch that brings no new headlines doubles
          it (up to FEED_MAX_INTERVAL_SECONDS), new headlines reset it to every cycle;
          in between, its last headlines are reused without a request;
        - conditional requests (ETag / Last-Modified): an unchanged feed answers 304;
        - requests start after a small random delay, and FEED_HOST_GAP_SECONDS apart on
          one host, so they don't all go out at once (a host with a gate: at its pace);
        - a 429 or 503 pauses every feed on that host (Retry-After, or a doubling
          backoff), with no retries, and stops those still waiting their turn; network
          errors and other 5xx are retried with backoff (each retry waits its turn too),
          other 4xx (403, 404: asking again won't help) and pages that aren't feeds aren't;
        - a feed that refuses the browser identity is asked as a plain client, or the other way round (_ask);
        - a feed that can't be fetched is asked less often, like a quiet one.
        When a feed can't be fetched, its last headlines are reused (they still age
        out after MAX_HEADLINE_AGE_HOURS).
        """
        state = self.feeds.setdefault(url, FeedState())
        host = urlparse(url).hostname or ""
        if self._paused(host) or time.monotonic() < state.next_fetch:
            return state.items
        self.dirty.add(url)
        await asyncio.sleep(random.uniform(0, settings.FEED_JITTER_SECONDS))
        for attempt in range(settings.FETCH_RETRIES):
            turn = await self._turn(host)
            if not turn:  # Told to slow down while waiting
                return state.items
            try:
                response = await self._ask(client, source_name, url, state, host, turn)
                if response is None:  # Told to slow down while waiting to ask again
                    return state.items
                if await self._slowed_down(host, response, source_name):
                    state.error = f"HTTP {response.status_code}: asked to slow down"  # For the review, if it goes on for a day
                    return state.items
                if response.status_code == 304:
                    state.answered()
                    state.schedule(changed=False)
                    return state.items
                response.raise_for_status()
                headlines = parse(response.content, source_name)
                break
            except Exception as e:
                state.error = str(e).splitlines()[0] if str(e) else type(e).__name__
                logger.warning(
                    "Feed fetch attempt failed",
                    source=source_name, attempt=attempt + 1, error=str(e),
                )
                # Other 4xx, a refusal over HTTP/2 (_ask) or a page that isn't a feed (a bot check's): asking again at once won't help
                if (isinstance(e, (ValueError, httpx.ProtocolError))
                        or isinstance(e, httpx.HTTPStatusError) and e.response.status_code < 500):
                    state.schedule(changed=False)
                    return state.items
                if attempt < settings.FETCH_RETRIES - 1:
                    await asyncio.sleep(settings.BACKOFF_BASE ** attempt)
                else:
                    state.schedule(changed=False)
                    logger.error(
                        "Feed fetch exhausted all retries",
                        source=source_name, retries=settings.FETCH_RETRIES,
                        exc_info=True,
                    )
                    return state.items
        known = {h["title"] for h in state.items}  # By title: links are rewritten once resolved (services.links.apply_resolved)
        changed = not state.items or any(h["title"] not in known for h in headlines)
        state.date_when_first_seen(headlines)
        state.items = headlines
        state.etag = response.headers.get("etag")
        state.last_modified = response.headers.get("last-modified")
        if headlines:
            state.answered()
        else:
            state.error = "the feed had no headlines"
        state.schedule(changed)
        logger.info("Fetched headlines from source", count=len(headlines), source=source_name)
        return headlines

    async def _ask(self, client: httpx.AsyncClient, source_name: str, url: str, state: FeedState,
                   host: str, turn) -> Optional[httpx.Response]:
        """
        Asks for a feed as the client it last answered: a browser (BROWSER_USER_AGENT), or a plain HTTP
        client (httpx's own User-Agent). Refused (_refused), it asks once more at once as the other, and
        keeps to that one. Sites' bot rules differ and change: since Nov 23, 2026 the Guardian refuses a
        client calling itself Chrome without being one (403; over HTTP/2 an error httpx reports as a
        protocol error) and Hacker News answers it 419, while Balkan Insight and Colombia One refuse a
        plain client. None if the host is paused while this waits its turn to ask again. A host with a
        gate is asked once, as its gate says, through the connection its turn came on (`turn`).
        """
        if host in self.gates:
            return await self._get(client, url, state, host, turn.extensions)
        try:
            response = await self._get(client, url, state, host)
            if not _refused(response.status_code):
                return response
        except httpx.ProtocolError:
            pass
        state.plain = not state.plain
        logger.info("Feed asked as another client", source=source_name, plain=state.plain)
        if not await self._turn(host):
            return None
        return await self._get(client, url, state, host)

    def _paused(self, host: str) -> bool:
        gate = self.gates.get(host)
        return gate.paused("feed") if gate else self.paused(host)

    async def _turn(self, host: str):
        """
        Waits for the next request to this host's turn; falsy if it's paused meanwhile. A gate's turn
        is the connection to send it through (services/google.py's Route).
        """
        gate = self.gates.get(host)
        if gate:
            return await gate.turn("feed")
        await self.take_turn(host, settings.FEED_HOST_GAP_SECONDS)
        return not self.paused(host)

    async def _slowed_down(self, host: str, response: httpx.Response, source_name: str) -> bool:
        """Notes a host's answer: True if it asked us to slow down (429/503), pausing it (or its gate)."""
        gate = self.gates.get(host)
        if gate:
            refused = gate.answer(response, source=source_name)
            if self.redis:
                await gate.remember(self.redis)
            return refused
        if response.status_code in (429, 503):
            seconds = self.back_off(host, response)
            logger.warning("Feed host asked us to slow down, pausing it", source=source_name, host=host,
                           status=response.status_code, seconds=round(seconds))
            refused = True
        else:
            self.answered(host)
            refused = False
        if self.redis:
            await self.remember(self.redis, host)  # Only writes if the pause changed
        return refused

    async def _get(self, client: httpx.AsyncClient, url: str, state: FeedState, host: str,
                   extensions: Optional[dict] = None) -> httpx.Response:
        gate = self.gates.get(host)
        headers = dict(gate.headers) if gate else {k: v for k, v in _FEED_HEADERS.items() if not (state.plain and k == "User-Agent")}
        if state.etag:
            headers["If-None-Match"] = state.etag
        if state.last_modified:
            headers["If-Modified-Since"] = state.last_modified
        async with _OUTGOING_SEMAPHORE:
            async with client.stream("GET", url, headers=headers, follow_redirects=True, extensions=extensions) as response:
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body += chunk
                    if len(body) > MAX_FEED_BYTES:
                        raise ValueError(f"the feed is larger than {MAX_FEED_BYTES // 1_000_000} MB")
                response._content = bytes(body)  # As response.aread() does, which has no limit
                return response

    async def fetch_all(self, client: httpx.AsyncClient, sources: List[NewsSource | TopicSource]) -> Dict[str, List[Dict]]:
        """Fetches every feed concurrently; a feed that errors contributes nothing."""
        results = await asyncio.gather(
            *(self.fetch(client, source.name, source.url) for source in sources), return_exceptions=True,
        )
        results_by_source: Dict[str, List[Dict]] = {}
        for source, result in zip(sources, results):
            if isinstance(result, Exception):
                logger.error("Unexpected error fetching source", source=source.name, error=str(result))
                results_by_source[source.name] = []
            else:
                results_by_source[source.name] = result
        self.check_health(sources)
        await self.save_feeds()
        return results_by_source

    def check_health(self, sources: List[NewsSource | TopicSource]) -> None:
        """Notes the feeds that stopped working, or work again (FeedState.note_health)."""
        for source in sources:
            state = self.feeds.get(source.url)
            if state and state.note_health(source.name):
                self.dirty.add(source.url)

    async def save_feeds(self) -> None:
        """Writes the state of the feeds asked since the last save to Redis (see the class)."""
        if self.redis and self.dirty and await feed_state.save(self.redis, self.feeds, self.dirty):
            self.dirty.clear()

    async def restore(self, redis_client: aioredis.Redis) -> None:
        """Takes up the host pauses, feed states and topic batch time a previous run left in Redis (at a restart)."""
        await super().restore(redis_client)
        self.feeds.update(await feed_state.restore(redis_client))
        try:
            batch = await redis_client.get(TOPIC_BATCH_KEY)
            if batch:
                elapsed = time.time() - float(batch)
                self.topic_feeds["at"] = time.monotonic() - elapsed
                # The slices asked before this run's first cycle (when the last run had one due); the first, when the batch began
                self.topic_feeds["done"] = max(1, self._slices_due(elapsed - settings.REFRESH_INTERVAL_SECONDS))
        except (aioredis.RedisError, ValueError) as e:
            logger.warning("Topic batch time not restored", error=str(e))

    async def fetch_topic_feeds(self, client: httpx.AsyncClient, catalog: Catalog) -> Dict[str, List[Dict]]:
        """
        Topic feeds change slowly and are many, so each is fetched once a batch, every
        TOPIC_FEEDS_INTERVAL_SECONDS, and reused in between. A batch is asked a slice a cycle, a host's
        feeds dealt out over its cycles (_topic_slices): asked at once, ~35 Google sections a second
        apart drew Google's 429 at nearly every batch (Dec 5, 2026).
        One a batch left out because its host was paused, with no headlines to reuse (after a
        restart), is asked again every cycle until its host answers, not only at the next batch:
        otherwise a batch that falls in a Google pause leaves the topic tabs without Google's.
        """
        batch = self.topic_feeds
        if time.monotonic() - batch["at"] >= settings.TOPIC_FEEDS_INTERVAL_SECONDS:
            batch.update(at=time.monotonic(), done=0)
            if self.redis:
                try:
                    await self.redis.set(TOPIC_BATCH_KEY, str(time.time()), ex=settings.FEED_STATE_TTL_SECONDS)
                except aioredis.RedisError as e:
                    logger.warning("Topic batch time not saved", error=str(e))
        due = self._slices_due(time.monotonic() - batch["at"])
        slices = self._topic_slices(catalog)
        sources = [s for s in catalog.topic_feeds if batch["done"] <= slices[s.name] < due or s.name in batch["missed"]]
        batch["done"] = max(batch["done"], due)
        if sources:
            results = await self.fetch_all(client, sources)
            batch["missed"] = batch["missed"] - {s.name for s in sources} | self._missed(sources, results)
        batch["results"] = {s.name: self.feeds[s.url].items if s.url in self.feeds else [] for s in catalog.topic_feeds}
        return batch["results"]

    @staticmethod
    def _slice_count() -> int:
        return max(1, settings.TOPIC_FEEDS_INTERVAL_SECONDS // settings.REFRESH_INTERVAL_SECONDS)

    def _slices_due(self, elapsed: float) -> int:
        """How many of a batch's slices are due this long after it began (a quarter cycle early, as in FeedState.schedule)."""
        cycle = settings.REFRESH_INTERVAL_SECONDS
        return min(self._slice_count(), int((elapsed + cycle / 4) // cycle) + 1)

    def _topic_slices(self, catalog: Catalog) -> Dict[str, int]:
        """Each topic feed's slice of the batch: a host's feeds take turns over the slices."""
        count, of_host = self._slice_count(), Counter()
        slices = {}
        for source in catalog.topic_feeds:
            host = urlparse(source.url).hostname or ""
            slices[source.name] = of_host[host] % count
            of_host[host] += 1
        return slices

    def _missed(self, sources: List[NewsSource | TopicSource], results: Dict[str, List[Dict]]) -> set:
        """The feeds that came back empty because their host is paused."""
        return {s.name for s in sources if not results[s.name] and self._paused(urlparse(s.url).hostname or "")}
