"""
Everything the refresher sends to Google News (news.google.com), its feeds and the links it
resolves (services/links), goes through one gate (`gate`):
- one pace: any two requests GOOGLE_GAP_SECONDS to GOOGLE_GAP_MAX_SECONDS apart, drawn at random
  (a person's clicks aren't a clock's ticks), feeds and links taking turns (the link resolver also
  rests between links, services/links);
- one pause: a 429/503 to either pauses both (Retry-After, or 10 min doubling up to 2 h), its
  strikes forgotten only after FORGIVE_AFTER answers in a row; kept in Redis for a restart;
- quiet minutes: closed for GOOGLE_QUIET_MINUTES after every hour and half hour;
- one identity: what Chrome sends (the headers here; its TLS and HTTP/2, services/chrome_transport.py),
  and Google's cookies, kept in Redis so a restarted refresher is the same visitor;
- an hourly line in the log ("Google, the past hour"): requests by kind, new pauses, links resolved
  and still waiting; and each refusal's request, how far into the refresh cycle it came, and how many
  answers Google gave since its last refusal.

Until Dec 2026 feeds and link resolution each had their own pause and pace: Google saw two streams
interleaved, and refused one about a minute after the other had been told to slow down (in about half
of the 16 feed refusals on Dec 5).
"""

import json
import random
import re
import time
from collections import Counter
from http.cookiejar import Cookie
from typing import Optional

import httpx
import redis.asyncio as aioredis
import structlog

from config import settings
from keys import GOOGLE_COOKIES_KEY
from services.feeds.poller import HostLimits

logger = structlog.get_logger(__name__)

HOST = "news.google.com"
# Google let a request or two through after each pause, then refused again (its links, then its feeds,
# Dec 2026): forgiven after one answer, its pauses kept restarting at 10 min. Forgiven after about a
# refresh's worth of answers, they keep doubling.
FORGIVE_AFTER = 50


def is_google_link(url: str) -> bool:
    """Whether a link is Google News's, not the publisher's (an unresolved headline link)."""
    try:
        return httpx.URL(url).host == HOST
    except httpx.InvalidURL:
        return False


def quiet() -> bool:
    """
    Whether it's the first GOOGLE_QUIET_MINUTES after an hour or half hour, when Google is left alone:
    from Dec 5, 2026 it refused the first cycle after each, after 3 or 4 requests, though 22 had passed
    5 minutes before and nothing on the server runs then.
    """
    return time.time() // 60 % 30 < settings.GOOGLE_QUIET_MINUTES


class Gate:
    host = HOST

    def __init__(self) -> None:
        self.limits = HostLimits("google", forgive_after=FORGIVE_AFTER)
        self.counts: Counter = Counter()  # Since the last report
        self.reported = time.monotonic()
        self.cycle_started: Optional[float] = None  # When the refresh cycle under way started (time.monotonic())
        self.answers = 0  # Google's answers since it last refused
        # What a feed request sends (services/feeds/poller.py): Chrome opening the feed's address
        self.headers = PAGE_HEADERS

    def paused(self) -> bool:
        return self.limits.paused(HOST) or quiet()

    def start_cycle(self) -> None:
        """Notes that a refresh cycle starts, for the refusal log's `into_cycle`."""
        self.cycle_started = time.monotonic()

    async def turn(self, kind: str) -> bool:
        """Waits for the next request's turn ("feed" or "link"); False, and nothing to send, if Google is paused."""
        if self.paused():
            return False
        await self.limits.take_turn(HOST, random.uniform(settings.GOOGLE_GAP_SECONDS, settings.GOOGLE_GAP_MAX_SECONDS))
        if self.paused():  # Told to slow down while waiting
            return False
        self.counts[kind] += 1
        return True

    def answer(self, response: httpx.Response, **about) -> bool:
        """
        Notes Google's answer. True if it refused (429/503), pausing everything sent to it. An answer
        from elsewhere (a publisher a link led to) isn't Google's and counts for nothing.
        """
        if response.url.host != HOST:
            return False
        if response.status_code in (429, 503):
            already = self.limits.paused(HOST)  # An answer to a request sent before the pause began
            seconds = self.limits.back_off(HOST, response)
            if not already:
                self.counts["pauses"] += 1
                self.counts["paused_minutes"] += round(seconds / 60)
            into_cycle = None if self.cycle_started is None else round(time.monotonic() - self.cycle_started)
            logger.warning("Google asked us to slow down, pausing everything sent to it", status=response.status_code,
                           seconds=round(seconds), asked=f"{response.request.method} {response.request.url.path[:60]}",
                           into_cycle=into_cycle, answers_before=self.answers, **about)
            self.answers = 0
            return True
        self.answers += 1
        self.limits.answered(HOST)
        return False

    async def remember(self, redis_client: aioredis.Redis) -> None:
        """Writes Google's pause to Redis if it changed (HostLimits.remember)."""
        await self.limits.remember(redis_client, HOST)

    async def restore(self, redis_client: aioredis.Redis) -> None:
        """Takes up a pause Google asked for before the refresher restarted."""
        await self.limits.restore(redis_client)

    def report(self, waiting: int) -> None:
        """Once an hour: what was sent to Google, how it answered, how many links it resolved and how many wait."""
        if time.monotonic() - self.reported < 3600:
            return
        logger.info("Google, the past hour", feeds=self.counts["feed"], links=self.counts["link"],
                    pauses=self.counts["pauses"], paused_minutes=self.counts["paused_minutes"],
                    resolved=self.counts["resolved"], waiting=waiting)
        self.counts.clear()
        self.reported = time.monotonic()


# --- What Chrome sends (matching BROWSER_USER_AGENT's version and platform) ---
# Only its user agent, with Python's other headers, was easy to tell from a browser. The headers are in
# Chrome's order; services/chrome_transport.py keeps it, and adds none of its own.

_USER_AGENT = settings.BROWSER_USER_AGENT
_CHROME = re.search(r"Chrome/(\d+)", _USER_AGENT).group(1)
_HINTS = {
    "sec-ch-ua": f'"Chromium";v="{_CHROME}", "Google Chrome";v="{_CHROME}", "Not_A Brand";v="99"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}
# Opening a Google News address (an article's link, a feed) from outside Google, as from a feed reader:
# no referer, so our site isn't named
PAGE_HEADERS = {
    **_HINTS,
    "upgrade-insecure-requests": "1",
    "user-agent": _USER_AGENT,
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,"
              "application/signed-exchange;v=b3;q=0.7",
    "sec-fetch-site": "none",
    "sec-fetch-mode": "navigate",
    "sec-fetch-user": "?1",
    "sec-fetch-dest": "document",
    "accept-encoding": "gzip, deflate, br, zstd",
    "accept-language": "en-US,en;q=0.9",
    "priority": "u=0, i",
}


def batch_headers(page_url: str) -> dict:
    """What an article's page sends with its own request for the publisher's link."""
    return {
        **_HINTS,
        "x-same-domain": "1",
        "user-agent": _USER_AGENT,
        "content-type": "application/x-www-form-urlencoded;charset=UTF-8",
        "accept": "*/*",
        "origin": "https://news.google.com",
        "sec-fetch-site": "same-origin",
        "sec-fetch-mode": "cors",
        "sec-fetch-dest": "empty",
        "referer": page_url,
        "accept-encoding": "gzip, deflate, br, zstd",
        "accept-language": "en-US,en;q=0.9",
        "priority": "u=1, i",
    }


# --- Google's cookies ---

_saved_cookies: Optional[str] = None  # As last written to Redis


def _google_cookies(client: httpx.AsyncClient) -> list:
    return [{"name": c.name, "value": c.value, "domain": c.domain, "path": c.path, "expires": c.expires,
             "secure": c.secure} for c in client.cookies.jar if c.domain.lstrip(".").endswith("google.com")]


async def remember_cookies(client: httpx.AsyncClient, redis_client: aioredis.Redis) -> None:
    """Writes Google's cookies to Redis when they changed, so a restarted refresher is the same visitor, as a browser would be."""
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
    """Takes up the cookies Google gave before a restart (unexpired ones)."""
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


gate = Gate()
