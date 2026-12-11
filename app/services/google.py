"""
Everything the refresher sends to Google News (news.google.com), its feeds and the links it
resolves (services/links), goes through one gate (`gate`):
- its connections (Route, from GOOGLE_ROUTES): direct, and through proxies on other internet connections
  (other addresses). Each request takes the open connection whose turn comes first among those it may
  go through (each connection's kinds: feeds, links) of the lowest priority (equals share the turns);
  higher ones stand in while every lower one is paused or set aside. Gate._candidates is that choice,
  the one place a balancing or priority rule changes. A link's two requests take one connection;
- one pace on each: any two requests GOOGLE_GAP_SECONDS to GOOGLE_GAP_MAX_SECONDS apart, drawn at random
  (a person's clicks aren't a clock's ticks), feeds and links taking turns (the link resolver also
  rests between links, services/links);
- one pause on each: a 429/503 to a feed or a link pauses everything through that connection
  (Retry-After, or GOOGLE_PAUSE_MAX_SECONDS: 10 min), its strikes forgotten only after FORGIVE_AFTER answers in
  a row; kept in Redis for a restart. A connection that fails (its proxy down) is set aside for
  SET_ASIDE_SECONDS while another is open;
- quiet minutes: closed for GOOGLE_QUIET_MINUTES after every hour and half hour;
- one identity: what Chrome sends (the headers here; its TLS and HTTP/2, services/chrome_transport.py,
  the same Chrome version), and on each connection its own Google cookies (one visitor per address),
  kept in Redis so a restarted refresher is the same visitors;
- an hourly line in the log ("Google, the past hour"): requests by kind, new pauses, links resolved
  and still waiting, requests and pauses by connection; and each refusal's request, connection, how far
  into the refresh cycle it came, and how many answers Google gave there since its last refusal.

Until Dec 2026 feeds and link resolution each had their own pause and pace: Google saw two streams
interleaved, and refused one about a minute after the other had been told to slow down (in about half
of the 16 feed refusals on Dec 5). Until Dec 7, 2026 everything went out through one address, which Google
refused after ~100 answers in a row whatever the pace, while it answered another connection's. Then, for
a few hours, the connections shared one visitor's cookies, refused after 6 to 62 answers each.
"""

import json
import random
import re
import time
from collections import Counter
from http.cookiejar import Cookie
from typing import Iterable, Optional

import httpx
import redis.asyncio as aioredis
import structlog

from config import GoogleRoute, settings
from keys import GOOGLE_COOKIES_KEY
from services.chrome_transport import CHROME
from services.feeds.poller import HostLimits

logger = structlog.get_logger(__name__)

HOST = "news.google.com"
# Google let a request or two through after each pause, then refused again (its links, then its feeds,
# Dec 2026): forgiven after one answer, its pauses kept restarting at 10 min. Forgiven after about a
# refresh's worth of answers, they keep doubling.
FORGIVE_AFTER = 50
SET_ASIDE_SECONDS = 300  # A connection that failed (services/chrome_transport.py), while another is open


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


class Route:
    """
    One connection to Google: direct, or through a proxy (an HTTP proxy on another internet connection),
    with its own pace, pause and count of answers. A request sent through it carries it as its "route"
    extension, which services/chrome_transport.py follows and tells when the connection fails.
    """

    def __init__(self, proxy: Optional[str] = None, priority: int = 0, kinds: Iterable[str] = ("feed", "link")) -> None:
        self.proxy = proxy
        self.priority = priority
        self.kinds = set(kinds)  # What it's asked for: "feed", "link"
        self.name = httpx.URL(proxy).host if proxy else "direct"
        # The direct connection's pause keeps the Redis key it had before there were others
        self.limits = HostLimits("google" if proxy is None else f"google-{self.name}", forgive_after=FORGIVE_AFTER,
                                 max_pause=settings.GOOGLE_PAUSE_MAX_SECONDS)
        self.extensions = {"route": self}
        self.answers = 0  # Google's answers through it since it last refused
        self.booked = float("-inf")  # When it last took a turn (time.monotonic())
        self.set_aside_until = 0.0
        self.counts: Counter = Counter()  # Since the last report
        self.cookies = httpx.Cookies()  # Google's to it (services/chrome_transport.py): each address its own visitor
        # In Redis; direct's under the key all connections' shared before
        self.cookies_key = GOOGLE_COOKIES_KEY if proxy is None else f"{GOOGLE_COOKIES_KEY}:{self.name}"
        self.saved_cookies: Optional[str] = None  # As last written to Redis

    def paused(self) -> bool:
        return self.limits.paused(HOST)

    def set_aside(self) -> bool:
        return time.monotonic() < self.set_aside_until

    def failed(self) -> None:
        """Its connection failed: the others go first for SET_ASIDE_SECONDS."""
        if not self.set_aside():
            logger.warning("Google not reached through a connection, the others go first meanwhile",
                           connection=self.name, seconds=SET_ASIDE_SECONDS)
        self.set_aside_until = time.monotonic() + SET_ASIDE_SECONDS


class Gate:
    host = HOST

    def __init__(self, routes: Iterable[GoogleRoute] = (GoogleRoute(),)) -> None:
        self.routes = [Route(route.proxy, route.priority, route.kinds) for route in routes]
        names = [route.name for route in self.routes]
        if len(set(names)) < len(names):  # Their pauses are kept in Redis by name
            raise ValueError(f"Google's connections need distinct names (proxy hosts): {names}")
        if not all(any(kind in route.kinds for route in self.routes) for kind in ("feed", "link")):
            raise ValueError("Google's connections must include one for feeds and one for links")
        self.counts: Counter = Counter()  # Since the last report
        self.reported = time.monotonic()
        self.cycle_started: Optional[float] = None  # When the refresh cycle under way started (time.monotonic())
        # What a feed request sends (services/feeds/poller.py): Chrome opening the feed's address
        self.headers = PAGE_HEADERS

    def paused(self, kind: Optional[str] = None) -> bool:
        """Whether nothing (of that kind: "feed", "link") may be sent to Google: its connections all paused, or a quiet minute."""
        return quiet() or all(route.paused() for route in self.routes if kind is None or kind in route.kinds)

    def sharing(self, kind: str) -> int:
        """How many connections share that kind's turns now (at least 1): the link resolver's rest is shared between them."""
        return max(1, len(self._candidates(kind)))

    def start_cycle(self) -> None:
        """Notes that a refresh cycle starts, for the refusal log's `into_cycle`."""
        self.cycle_started = time.monotonic()

    def _candidates(self, kind: str) -> list:
        """
        The connections that share that kind's turns now: of those it may go through, the open ones (not
        paused; set aside only if all are) of the lowest priority among them.
        """
        open_routes = [route for route in self.routes if kind in route.kinds and not route.paused()]
        usable = [route for route in open_routes if not route.set_aside()] or open_routes
        first = min((route.priority for route in usable), default=None)
        return [route for route in usable if route.priority == first]

    def _next_route(self, kind: str) -> Optional[Route]:
        """Of the connections sharing that kind's turns, the one whose turn comes first (on a tie, the one that waited longest)."""
        now = time.monotonic()
        return min(self._candidates(kind), default=None,
                   key=lambda route: (max(now, route.limits.next_turn.get(HOST, now)), route.booked))

    async def turn(self, kind: str, route: Optional[Route] = None) -> Optional[Route]:
        """
        Waits for the next request's turn ("feed" or "link"), on `route` if given (a link's second request),
        else on whichever connection's comes first. Returns the connection to send it through (its
        `extensions`), or None, and nothing to send, if Google is paused there.
        """
        route = route or self._next_route(kind)
        if route is None or route.paused() or quiet():
            return None
        route.booked = time.monotonic()
        await route.limits.take_turn(HOST, random.uniform(settings.GOOGLE_GAP_SECONDS, settings.GOOGLE_GAP_MAX_SECONDS))
        if route.paused() or quiet():  # Told to slow down while waiting
            return None
        self.counts[kind] += 1
        route.counts["requests"] += 1
        return route

    def answer(self, response: httpx.Response, **about) -> bool:
        """
        Notes Google's answer. True if it refused (429/503), pausing everything sent through that connection.
        An answer from elsewhere (a publisher a link led to) isn't Google's and counts for nothing.
        """
        if response.url.host != HOST:
            return False
        route = response.request.extensions.get("route") or self.routes[0]
        if response.status_code in (429, 503):
            already = route.paused()  # An answer to a request sent before the pause began
            seconds = route.limits.back_off(HOST, response)
            if not already:
                self.counts["pauses"] += 1
                self.counts["paused_minutes"] += round(seconds / 60)
                route.counts["pauses"] += 1
            into_cycle = None if self.cycle_started is None else round(time.monotonic() - self.cycle_started)
            logger.warning("Google asked us to slow down, pausing what goes through that connection",
                           status=response.status_code, seconds=round(seconds), connection=route.name,
                           asked=f"{response.request.method} {response.request.url.path[:60]}",
                           into_cycle=into_cycle, answers_before=route.answers, **about)
            route.answers = 0
            return True
        route.answers += 1
        route.limits.answered(HOST)
        return False

    async def remember(self, redis_client: aioredis.Redis) -> None:
        """Writes each connection's pause (HostLimits.remember) and Google's cookies to Redis if they changed."""
        for route in self.routes:
            await route.limits.remember(redis_client, HOST)
            await _remember_cookies(route, redis_client)

    async def restore(self, redis_client: aioredis.Redis) -> None:
        """Takes up the pauses Google asked for, and each connection's cookies, from before the refresher restarted."""
        for route in self.routes:
            await route.limits.restore(redis_client)
            await _restore_cookies(route, redis_client)

    def report(self, waiting: int) -> None:
        """Once an hour: what was sent to Google, how it answered, how many links it resolved and how many wait."""
        if time.monotonic() - self.reported < 3600:
            return
        logger.info("Google, the past hour", feeds=self.counts["feed"], links=self.counts["link"],
                    pauses=self.counts["pauses"], paused_minutes=self.counts["paused_minutes"],
                    resolved=self.counts["resolved"], waiting=waiting,
                    connections={route.name: {"requests": route.counts["requests"], "pauses": route.counts["pauses"]}
                                 for route in self.routes})
        self.counts.clear()
        for route in self.routes:
            route.counts.clear()
        self.reported = time.monotonic()


# --- What Chrome sends (BROWSER_USER_AGENT's platform; the Chrome version services/chrome_transport.py imitates) ---
# Only its user agent, with Python's other headers, was easy to tell from a browser. The headers are in
# Chrome's order; services/chrome_transport.py keeps it, and adds none of its own.

_CHROME = CHROME
_USER_AGENT = re.sub(r"Chrome/[\d.]+", f"Chrome/{_CHROME}.0.0.0", settings.BROWSER_USER_AGENT)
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


# --- Google's cookies, each connection's ---


async def _remember_cookies(route: Route, redis_client: aioredis.Redis) -> None:
    """Writes the connection's Google cookies to Redis when they changed, so a restarted refresher is the same visitor, as a browser would be."""
    cookies = json.dumps([{"name": c.name, "value": c.value, "domain": c.domain, "path": c.path, "expires": c.expires,
                           "secure": c.secure} for c in route.cookies.jar if c.domain.lstrip(".").endswith("google.com")],
                         sort_keys=True)
    if cookies == route.saved_cookies:
        return
    try:
        await redis_client.set(route.cookies_key, cookies, ex=30 * 86400)
        route.saved_cookies = cookies
    except Exception as e:
        logger.debug("Google's cookies not saved (non-critical)", error=str(e))


async def _restore_cookies(route: Route, redis_client: aioredis.Redis) -> None:
    """Takes up the cookies Google gave the connection before a restart (unexpired ones)."""
    try:
        saved = await redis_client.get(route.cookies_key)
        for c in json.loads(saved) if saved else []:
            if c["expires"] is not None and c["expires"] < time.time():
                continue
            route.cookies.jar.set_cookie(Cookie(
                0, c["name"], c["value"], None, False, c["domain"], True, c["domain"].startswith("."), c["path"], True,
                c["secure"], c["expires"], False, None, None, {}))
        route.saved_cookies = saved
    except Exception as e:
        logger.warning("Google's cookies not restored", error=str(e), connection=route.name)


gate = Gate(settings.GOOGLE_ROUTES)
