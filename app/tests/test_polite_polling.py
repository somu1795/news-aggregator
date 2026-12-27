"""Tests for polite feed polling: conditional requests, per-feed intervals, host backoff."""

import asyncio
import json
import re
import time
from email.utils import formatdate
from types import SimpleNamespace

import httpx
import pytest
import respx

from config import GoogleRoute, Settings, settings
from services import google, links
from services.feeds import feed_state, host_limits, poller as poller_module
from services.feeds import status
from services.feeds.host_limits import HostLimits
from services.feeds.poller import FeedPoller
from structlog.testing import capture_logs

FEED = "https://outlet.example/rss"


def rss(*titles):
    items = "".join(f"<item><title>{t}</title><link>https://outlet.example/{t}</link>"
                    f"<pubDate>Tue, 13 Oct 2026 10:00:00 GMT</pubDate></item>" for t in titles)
    return f"<rss><channel><title>Outlet</title>{items}</channel></rss>".encode()


def advance(monkeypatch, seconds):
    """Moves the poller's clock forward (its own: the event loop's keeps running)."""
    now = poller_module.time.monotonic() + seconds
    clock_now = SimpleNamespace(monotonic=lambda: now, time=time.time)
    monkeypatch.setattr(poller_module, "time", clock_now)
    monkeypatch.setattr(host_limits, "time", clock_now)
    monkeypatch.setattr(feed_state, "time", clock_now)


@respx.mock
async def test_unchanged_feeds_answer_304_and_their_headlines_are_reused(poller):
    route = respx.get(FEED).mock(side_effect=[
        httpx.Response(200, content=rss("a", "b"), headers={"ETag": '"v1"', "Last-Modified": "Tue, 13 Oct 2026 10:00:00 GMT"}),
        httpx.Response(304),
    ])
    async with httpx.AsyncClient() as client:
        first = await poller.fetch(client, "Outlet", FEED)
        poller.feeds[FEED].next_fetch = 0  # Due again now
        second = await poller.fetch(client, "Outlet", FEED)
    assert [h["title"] for h in second] == [h["title"] for h in first] == ["a", "b"]
    sent = route.calls[1].request.headers
    assert sent["If-None-Match"] == '"v1"' and sent["If-Modified-Since"] == "Tue, 13 Oct 2026 10:00:00 GMT"


@respx.mock
async def test_a_quiet_feed_is_fetched_less_often_and_a_busy_one_every_cycle(poller, monkeypatch):
    route = respx.get(FEED).mock(side_effect=[httpx.Response(200, content=rss("a")),
                                              httpx.Response(200, content=rss("a")),  # Nothing new
                                              httpx.Response(200, content=rss("a", "b"))])  # New story
    cycle = settings.REFRESH_INTERVAL_SECONDS
    async with httpx.AsyncClient() as client:
        await poller.fetch(client, "Outlet", FEED)  # First fetch: new, so every cycle
        advance(monkeypatch, cycle)
        await poller.fetch(client, "Outlet", FEED)  # Nothing new: wait one more cycle
        advance(monkeypatch, cycle)
        assert [h["title"] for h in await poller.fetch(client, "Outlet", FEED)] == ["a"]  # Not due: reused
        assert route.call_count == 2
        advance(monkeypatch, cycle)
        await poller.fetch(client, "Outlet", FEED)  # Due; brings "b"
        assert route.call_count == 3 and poller.feeds[FEED].interval == 0


@respx.mock
async def test_a_429_pauses_every_feed_on_that_host_without_retrying(poller, monkeypatch):
    other = "https://outlet.example/sport/rss"
    first = respx.get(FEED).mock(side_effect=[httpx.Response(200, content=rss("a")),
                                              httpx.Response(429, headers={"Retry-After": "120"}),
                                              httpx.Response(200, content=rss("a", "b"))])
    second = respx.get(other).mock(return_value=httpx.Response(200, content=rss("s")))
    async with httpx.AsyncClient() as client:
        await poller.fetch(client, "Outlet", FEED)
        poller.feeds[FEED].next_fetch = 0
        assert [h["title"] for h in await poller.fetch(client, "Outlet", FEED)] == ["a"]  # Last headlines
        assert first.call_count == 2  # No retries on 429
        assert await poller.fetch(client, "Outlet sport", other) == [] and second.call_count == 0  # Same host: paused
        advance(monkeypatch, 121)
        poller.feeds[FEED].next_fetch = 0
        assert [h["title"] for h in await poller.fetch(client, "Outlet", FEED)] == ["a", "b"]


@respx.mock
async def test_without_retry_after_the_pause_doubles(poller, monkeypatch):
    respx.get(FEED).mock(return_value=httpx.Response(503))
    pauses = []
    async with httpx.AsyncClient() as client:
        for _ in range(3):
            await poller.fetch(client, "Outlet", FEED)
            pauses.append(poller.backoff["outlet.example"].until - poller_module.time.monotonic())
            advance(monkeypatch, settings.FEED_BACKOFF_MAX_SECONDS + 1)
    first = settings.FEED_BACKOFF_SECONDS
    assert pauses == pytest.approx([first, first * 2, first * 4], abs=1)


@respx.mock
async def test_a_failing_feed_keeps_its_last_headlines(poller, monkeypatch):
    monkeypatch.setattr(settings, "FETCH_RETRIES", 1)
    respx.get(FEED).mock(side_effect=[httpx.Response(200, content=rss("a")), httpx.ConnectError("down")])
    async with httpx.AsyncClient() as client:
        await poller.fetch(client, "Outlet", FEED)
        poller.feeds[FEED].next_fetch = 0
        assert [h["title"] for h in await poller.fetch(client, "Outlet", FEED)] == ["a"]


def rss_dated(**dates):
    items = "".join(f"<item><title>{t}</title><link>https://outlet.example/{t}</link>"
                    f"<pubDate>{formatdate(at, usegmt=True)}</pubDate></item>" for t, at in dates.items())
    return f"<rss><channel><title>Outlet</title>{items}</channel></rss>".encode()


@respx.mock
async def test_a_headline_dated_ahead_is_dated_when_first_seen_and_stays_so(poller, mock_redis, monkeypatch):
    seen = int(time.time())
    dates = {"ahead": seen + 7200, "past": seen - 3600}
    respx.get(FEED).mock(side_effect=lambda request: httpx.Response(200, content=rss_dated(**dates)))

    async def dated_at(now, asked=poller):
        monkeypatch.setattr(feed_state, "time", SimpleNamespace(monotonic=time.monotonic, time=lambda: now))
        if FEED in asked.feeds:
            asked.feeds[FEED].next_fetch = 0  # Due again now
        async with httpx.AsyncClient() as client:
            return {h["title"]: h["published"] for h in await asked.fetch(client, "Outlet", FEED)}

    first_seen = {"ahead": seen, "past": seen - 3600}
    assert await dated_at(seen) == first_seen
    assert await dated_at(seen + 600) == first_seen
    assert await dated_at(seen + 3 * 3600) == first_seen  # The feed's date has come: it doesn't jump to it
    assert await feed_state.save(mock_redis, poller.feeds, [FEED])
    restarted = FeedPoller()
    await restarted.restore(mock_redis)
    assert await dated_at(seen + 4 * 3600, restarted) == first_seen
    dates["ahead"] = seen + 4 * 3600  # The outlet dates it anew, in the past by now
    assert (await dated_at(seen + 5 * 3600))["ahead"] == seen + 4 * 3600


@respx.mock
async def test_a_headline_without_a_date_keeps_the_time_it_was_first_seen(poller, mock_redis, monkeypatch):
    seen, titles = int(time.time()), ["old"]
    respx.get(FEED).mock(side_effect=lambda request: httpx.Response(200, content=re.sub(rb"<pubDate>.*?</pubDate>", b"", rss(*titles))))

    async def dated_at(now, asked=poller):
        monkeypatch.setattr(feed_state, "time", SimpleNamespace(monotonic=time.monotonic, time=lambda: now))
        if FEED in asked.feeds:
            asked.feeds[FEED].next_fetch = 0  # Due again now
        async with httpx.AsyncClient() as client:
            return {h["title"]: h["published"] for h in await asked.fetch(client, "Outlet", FEED)}

    assert await dated_at(seen) == {"old": seen}
    titles.append("new")
    assert await dated_at(seen + 600) == {"old": seen, "new": seen + 600}
    assert await feed_state.save(mock_redis, poller.feeds, [FEED])
    restarted = FeedPoller()
    await restarted.restore(mock_redis)
    assert await dated_at(seen + 7200, restarted) == {"old": seen, "new": seen + 600}


@pytest.mark.parametrize("retry_after", ["0", "Mon, 01 Jan 2024 00:00:00 GMT"])
@respx.mock
async def test_told_to_slow_down_for_no_time_at_all_a_host_is_paused_as_without_a_time(poller, retry_after):
    """nature.com answered 503 with "Retry-After: 0" for days: asked again every cycle, with no reason in the review."""
    respx.get(FEED).mock(return_value=httpx.Response(503, headers={"Retry-After": retry_after}))
    async with httpx.AsyncClient() as client:
        await poller.fetch(client, "Outlet", FEED)
    left = poller.backoff["outlet.example"].until - poller_module.time.monotonic()
    assert left == pytest.approx(settings.FEED_BACKOFF_SECONDS, abs=1)
    assert "503" in poller.feeds[FEED].error


def same_host_feeds(n):
    return [SimpleNamespace(name=f"Outlet {i}", url=f"https://outlet.example/{i}/rss") for i in range(n)]


@respx.mock
async def test_requests_to_one_host_are_spaced_out(poller, monkeypatch):
    monkeypatch.setattr(settings, "FEED_HOST_GAP_SECONDS", 0.05)
    started = []

    def answer(request):
        started.append(time.monotonic())
        return httpx.Response(200, content=rss("a"))
    respx.get(url__regex=r"https://outlet\.example/\d/rss").mock(side_effect=answer)
    respx.get("https://other.example/rss").mock(return_value=httpx.Response(200, content=rss("o")))
    other = SimpleNamespace(name="Other", url="https://other.example/rss")
    async with httpx.AsyncClient() as client:
        results = await poller.fetch_all(client, same_host_feeds(3) + [other])
    assert len(results) == 4 and len(started) == 3
    assert all(b - a >= 0.045 for a, b in zip(started, started[1:])), started


@respx.mock
async def test_a_429_stops_the_requests_still_waiting_their_turn(poller, monkeypatch):
    monkeypatch.setattr(settings, "FEED_HOST_GAP_SECONDS", 0.05)
    route = respx.get(url__regex=r"https://outlet\.example/\d/rss").mock(return_value=httpx.Response(429))
    async with httpx.AsyncClient() as client:
        await poller.fetch_all(client, same_host_feeds(3))
    assert route.call_count == 1


@respx.mock
async def test_429s_already_on_their_way_count_as_one(poller):
    respx.get(url__regex=r"https://outlet\.example/\d/rss").mock(return_value=httpx.Response(429))
    async with httpx.AsyncClient() as client:
        await poller.fetch_all(client, same_host_feeds(4))  # No gap: all sent before the first answer
    paused = poller.backoff["outlet.example"]
    assert paused.strikes == 1
    assert paused.until - poller_module.time.monotonic() == pytest.approx(settings.FEED_BACKOFF_SECONDS, abs=1)


@respx.mock
async def test_a_refused_feed_is_not_retried_and_is_asked_again_later(poller, monkeypatch):
    monkeypatch.setattr(settings, "FETCH_RETRIES", 3)
    route = respx.get(FEED).mock(return_value=httpx.Response(403))
    async with httpx.AsyncClient() as client:
        assert await poller.fetch(client, "Outlet", FEED) == []
        assert route.call_count == 2  # Once as each client (below); a 403 won't change on a third asking
        assert await poller.fetch(client, "Outlet", FEED) == [] and route.call_count == 2  # Not due again yet
    assert poller.feeds[FEED].interval >= 2 * settings.REFRESH_INTERVAL_SECONDS


def as_browser(request):
    return request.headers["User-Agent"] == settings.BROWSER_USER_AGENT


def refusing_the_browser(refusal):
    """A feed that refuses a client calling itself Chrome (the Guardian since Nov 23, 2026; Hacker News: 419)."""
    def answer(request):
        if as_browser(request):
            if isinstance(refusal, Exception):
                raise refusal
            return httpx.Response(refusal)
        return httpx.Response(200, content=rss("a"))
    return answer


# Over HTTP/2 the Guardian's refusal reached httpx as a protocol error, retried 3 times as a network error
@pytest.mark.parametrize("refusal", [403, 419, httpx.LocalProtocolError("Invalid input ConnectionInputs.RECV_DATA in state ConnectionState.CLOSED")])
@respx.mock
async def test_a_feed_refusing_the_browser_identity_is_asked_at_once_as_a_plain_client(poller, monkeypatch, refusal):
    monkeypatch.setattr(settings, "FETCH_RETRIES", 3)
    route = respx.get(FEED).mock(side_effect=refusing_the_browser(refusal))
    async with httpx.AsyncClient() as client:
        assert [h["title"] for h in await poller.fetch(client, "Outlet", FEED)] == ["a"]
        assert route.call_count == 2 and as_browser(route.calls[0].request) and not as_browser(route.calls[1].request)
        poller.feeds[FEED].next_fetch = 0  # Due again: asked as the client that got an answer, first
        assert [h["title"] for h in await poller.fetch(client, "Outlet", FEED)] == ["a"]
    assert route.call_count == 3 and not as_browser(route.calls[2].request)


@respx.mock
async def test_a_feed_refusing_the_plain_client_goes_back_to_the_browser_identity(poller):
    poller.feeds[FEED] = feed_state.FeedState(plain=True)
    route = respx.get(FEED).mock(side_effect=lambda request: httpx.Response(200, content=rss("a")) if as_browser(request)
                                 else httpx.Response(403))  # Balkan Insight, Colombia One
    async with httpx.AsyncClient() as client:
        assert [h["title"] for h in await poller.fetch(client, "Outlet", FEED)] == ["a"]
    assert route.call_count == 2 and as_browser(route.calls[1].request) and not poller.feeds[FEED].plain


@pytest.mark.parametrize("status", [404, 410])
@respx.mock
async def test_a_missing_feed_is_not_asked_again_as_another_client(poller, status):
    route = respx.get(FEED).mock(return_value=httpx.Response(status))  # Kyodo's feed, gone in its redesign
    async with httpx.AsyncClient() as client:
        assert await poller.fetch(client, "Outlet", FEED) == []
    assert route.call_count == 1 and not poller.feeds[FEED].plain


@respx.mock
async def test_a_page_that_isnt_a_feed_is_not_retried_and_is_asked_again_later(poller, monkeypatch):
    monkeypatch.setattr(settings, "FETCH_RETRIES", 3)
    challenge = b"<html><body><script>if (a && b) document.cookie='x=1'; location.href='/feed?x=1'</script></body></html>"
    route = respx.get(FEED).mock(return_value=httpx.Response(200, content=challenge))  # A bot check's page
    async with httpx.AsyncClient() as client:
        assert await poller.fetch(client, "Outlet", FEED) == []
    assert route.call_count == 1  # The same page again on the second asking
    assert poller.feeds[FEED].interval >= 2 * settings.REFRESH_INTERVAL_SECONDS


@respx.mock
async def test_a_feed_that_keeps_failing_is_asked_less_often(poller, monkeypatch):
    monkeypatch.setattr(settings, "FETCH_RETRIES", 1)
    respx.get(FEED).mock(side_effect=httpx.ConnectError("down"))
    async with httpx.AsyncClient() as client:
        await poller.fetch(client, "Outlet", FEED)
    assert poller.feeds[FEED].interval >= 2 * settings.REFRESH_INTERVAL_SECONDS


def test_an_answer_to_a_request_sent_before_a_pause_does_not_lift_it():
    limits = HostLimits()
    limits.back_off("outlet.example", httpx.Response(429))
    limits.answered("outlet.example")  # A 200 that was already on its way
    assert limits.paused("outlet.example") and limits.backoff["outlet.example"].strikes == 1


GOOGLE_FEED = "https://news.google.com/rss/x"


def test_a_google_connection_refused_within_the_hour_after_its_pause_keeps_doubling(monkeypatch):
    """Google answered a few dozen requests after each 10-min pause, then refused again (Dec 14-16, 2026): those answers don't forgive it."""
    monkeypatch.setattr(settings, "GOOGLE_PAUSE_MAX_SECONDS", 3600)  # Above the first pause, so there's room to double
    monkeypatch.setattr(google, "gate", google.Gate())
    refused = httpx.Response(429, request=httpx.Request("GET", GOOGLE_FEED))
    answered = httpx.Response(200, request=httpx.Request("GET", GOOGLE_FEED))
    limits = google.gate.routes[0].limits
    google.gate.answer(refused)
    advance(monkeypatch, settings.FEED_BACKOFF_SECONDS + 1)
    for _ in range(50):
        google.gate.answer(answered)
    google.gate.answer(refused)  # The second strike, twice as long
    assert limits.backoff["news.google.com"].until - poller_module.time.monotonic() == pytest.approx(
        2 * settings.FEED_BACKOFF_SECONDS, abs=1)
    advance(monkeypatch, 2 * settings.FEED_BACKOFF_SECONDS + settings.GOOGLE_PAUSE_MAX_SECONDS + 1)
    google.gate.answer(answered)  # An hour after the pause without a refusal: forgiven
    assert "news.google.com" not in limits.backoff



@respx.mock
async def test_a_google_feed_refused_pauses_link_resolution_too(mock_redis, monkeypatch):
    """One pause for everything sent to Google: told to slow down, the links kept knocking and were refused a minute later (Dec 2026)."""
    respx.get(GOOGLE_FEED).mock(return_value=httpx.Response(429))
    link = respx.get("https://news.google.com/rss/articles/CBMi1")
    poller = FeedPoller(mock_redis, gates=[google.gate])
    async with httpx.AsyncClient() as client:
        await poller.fetch(client, "Google News X", GOOGLE_FEED)
        await links.apply_resolved(mock_redis, [{"link": "https://news.google.com/rss/articles/CBMi1", "published": 1}], "main")
        assert await links.resolve_waiting(client, mock_redis) == 0
    assert google.gate.paused() and not link.called
    assert "news.google.com" not in poller.backoff  # The gate's pause, not the poller's own



def test_a_google_refusal_says_what_was_refused_and_when(monkeypatch):
    """Most refusals came in a cycle's first seconds (Dec 6, 2026); the log didn't say which request, or after how many answers."""
    answered = httpx.Response(200, request=httpx.Request("GET", GOOGLE_FEED))
    refused = httpx.Response(429, request=httpx.Request("POST", "https://news.google.com/_/DotsSplashUi/data/batchexecute?rpcids=Fbv4je"))
    monkeypatch.setattr(google, "time", poller_module.time)
    google.gate.start_cycle()
    for _ in range(3):
        google.gate.answer(answered)
    advance(monkeypatch, 12)
    monkeypatch.setattr(google, "time", poller_module.time)  # One clock for the gate and its pause
    with capture_logs() as logs:
        google.gate.answer(refused)
    refusal = next(log for log in logs if log["event"].startswith("Google asked us to slow down"))
    assert refusal["asked"] == "POST /_/DotsSplashUi/data/batchexecute"
    assert refusal["into_cycle"] == 12
    assert refusal["answers_before"] == 3
    google.gate.answer(refused)  # Answered after the pause began: the count starts again from the refusal
    advance(monkeypatch, settings.FEED_BACKOFF_SECONDS + 1)
    google.gate.answer(answered)
    with capture_logs() as logs:
        google.gate.answer(refused)
    assert logs[0]["answers_before"] == 1

# --- Google through other internet connections (GOOGLE_ROUTES): Google refused our one address after ~100
# answers in a row, whatever the pace (Dec 2026), and answered another connection's while it did ---

PROXY = "http://google-egress:4750"
TWO = [GoogleRoute(), GoogleRoute(proxy=PROXY)]


def via(route, status, url=GOOGLE_FEED):
    return httpx.Response(status, request=httpx.Request("GET", url, extensions={"route": route}))


async def test_with_a_second_connection_googles_requests_take_turns_between_them():
    gate = google.Gate(TWO)
    assert [route.name for route in gate.routes] == ["direct", "google-egress"]
    assert [(await gate.turn("feed")).name for _ in range(4)] == ["direct", "google-egress", "direct", "google-egress"]


async def test_each_connection_keeps_its_own_pace(monkeypatch):
    monkeypatch.setattr(settings, "GOOGLE_GAP_SECONDS", 0.1)
    monkeypatch.setattr(settings, "GOOGLE_GAP_MAX_SECONDS", 0.1)
    gate = google.Gate(TWO)
    started = time.monotonic()
    await asyncio.gather(*(gate.turn("feed") for _ in range(4)))
    assert 0.09 <= time.monotonic() - started < 0.19  # Two turns on each, one gap apart: not three gaps on one


async def test_a_refusal_pauses_only_the_connection_it_came_through():
    gate = google.Gate(TWO)
    direct, other = gate.routes
    assert gate.answer(via(direct, 429))
    assert not gate.paused()
    assert [await gate.turn("feed") for _ in range(2)] == [other, other]
    gate.answer(via(other, 429))
    assert gate.paused() and await gate.turn("feed") is None


async def test_a_links_second_request_waits_for_its_first_ones_connection():
    """An article's page asks for the publisher's link from where it was opened: one visitor, one address."""
    gate = google.Gate(TWO)
    direct, other = gate.routes
    await gate.turn("link")  # Direct's turn
    assert await gate.turn("link", direct) is direct
    gate.answer(via(direct, 429))
    assert await gate.turn("link", direct) is None  # Not sent through the other connection instead


async def test_a_connection_that_fails_is_set_aside_while_another_answers(monkeypatch):
    gate = google.Gate(TWO)
    direct, other = gate.routes
    other.failed()  # The second connection or its proxy is down
    assert [await gate.turn("feed") for _ in range(3)] == [direct] * 3
    advance(monkeypatch, google.SET_ASIDE_SECONDS + 1)
    monkeypatch.setattr(google, "time", poller_module.time)
    assert {await gate.turn("feed") for _ in range(2)} == {direct, other}


async def test_the_only_connection_is_used_even_after_it_failed():
    gate = google.Gate()
    gate.routes[0].failed()
    assert await gate.turn("feed") is gate.routes[0]


async def test_each_connections_pause_outlasts_a_restart(mock_redis):
    gate = google.Gate(TWO)
    gate.answer(via(gate.routes[1], 429))
    await gate.remember(mock_redis)
    restarted = google.Gate(TWO)
    await restarted.restore(mock_redis)
    assert restarted.routes[1].paused() and not restarted.routes[0].paused()
    assert await mock_redis.keys("host-pause:google:*") == []  # The direct connection's pause is kept apart


def test_a_refusal_and_the_hourly_line_say_which_connection(monkeypatch):
    gate = google.Gate(TWO)
    with capture_logs() as logs:
        gate.answer(via(gate.routes[1], 429))
    assert logs[0]["connection"] == "google-egress"
    gate.counts["feed"] += 1
    gate.routes[0].counts["requests"] += 3
    gate.reported -= 3600
    with capture_logs() as logs:
        gate.report(waiting=0)
    assert logs[0]["connections"] == {"direct": {"requests": 3, "pauses": 0}, "google-egress": {"requests": 0, "pauses": 1}}


async def test_any_number_of_connections_take_turns():
    gate = google.Gate(TWO + [GoogleRoute(proxy="http://third-egress:4750")])
    assert [(await gate.turn("feed")).name for _ in range(6)] == ["direct", "google-egress", "third-egress"] * 2


async def test_a_preferred_connection_takes_every_turn_and_the_others_stand_in_while_it_cannot():
    gate = google.Gate([GoogleRoute(priority=1), GoogleRoute(proxy=PROXY), GoogleRoute(proxy="http://third-egress:4750")])
    direct, preferred, other = gate.routes
    assert {await gate.turn("feed") for _ in range(4)} == {preferred, other}  # The two preferred share the turns
    preferred.failed()
    assert [await gate.turn("feed") for _ in range(2)] == [other, other]
    gate.answer(via(other, 429))
    assert [await gate.turn("feed") for _ in range(2)] == [direct, direct]  # Both preferred out: the stand-in


async def test_a_connection_for_feeds_only_is_never_asked_for_a_link():
    """Google gave a VPS's address its feeds, but not the publishers' links (Dec 7, 2026)."""
    gate = google.Gate([GoogleRoute(), GoogleRoute(proxy=PROXY, kinds=["feed"])])
    direct, feeds = gate.routes
    assert [await gate.turn("link") for _ in range(3)] == [direct] * 3
    assert {await gate.turn("feed") for _ in range(2)} == {direct, feeds}
    assert gate.sharing("link") == 1 and gate.sharing("feed") == 2


async def test_feeds_go_through_their_own_connections_first_and_the_home_ones_stand_in():
    gate = google.Gate([GoogleRoute(priority=1), GoogleRoute(proxy=PROXY, kinds=["feed"])])
    direct, feeds = gate.routes
    assert [await gate.turn("feed") for _ in range(2)] == [feeds, feeds]
    assert await gate.turn("link") is direct  # The lowest priority among the link connections
    gate.answer(via(feeds, 429))
    assert await gate.turn("feed") is direct


def test_a_kind_of_request_with_no_connection_is_refused():
    with pytest.raises(ValueError):
        google.Gate([GoogleRoute(proxy=PROXY, kinds=["feed"])])  # Links could never be resolved


def test_two_connections_through_one_proxy_host_are_refused():
    """Their pauses would share one Redis key."""
    with pytest.raises(ValueError):
        google.Gate([GoogleRoute(proxy=PROXY), GoogleRoute(proxy="http://google-egress:4751")])


def test_the_connections_are_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("GOOGLE_ROUTES", '[{}, {"proxy": "http://google-egress:4750", "priority": 1, "kinds": ["feed"]}]')
    assert Settings().GOOGLE_ROUTES == [GoogleRoute(), GoogleRoute(proxy=PROXY, priority=1, kinds=["feed"])]
    assert GoogleRoute().kinds == ["feed", "link"]
    monkeypatch.delenv("GOOGLE_ROUTES")
    assert Settings().GOOGLE_ROUTES == [GoogleRoute()]  # Direct only, as before


@respx.mock
async def test_google_feeds_go_through_either_connection(mock_redis, monkeypatch):
    monkeypatch.setattr(google, "gate", google.Gate(TWO))
    feed = respx.get(url__startswith="https://news.google.com/rss/").mock(return_value=httpx.Response(200, content=rss("g")))
    feeds = [SimpleNamespace(name=f"Google {i}", url=f"https://news.google.com/rss/{i}") for i in range(2)]
    async with httpx.AsyncClient() as client:
        await FeedPoller(mock_redis, gates=[google.gate]).fetch_all(client, feeds)
    assert {call.request.extensions["route"].name for call in feed.calls} == {"direct", "google-egress"}


@respx.mock
async def test_google_feeds_and_links_take_turns_at_one_pace(mock_redis, monkeypatch):
    monkeypatch.setattr(settings, "GOOGLE_GAP_SECONDS", 0.05)
    monkeypatch.setattr(settings, "GOOGLE_GAP_MAX_SECONDS", 0.05)
    started = []

    def answer(request):
        started.append(time.monotonic())
        if "/articles/" in request.url.path:
            return httpx.Response(302, headers={"Location": "https://publisher.example/a"})
        return httpx.Response(200, content=rss("g"))
    respx.get(url__startswith="https://news.google.com/").mock(side_effect=answer)
    respx.get("https://publisher.example/a").mock(return_value=httpx.Response(200))
    poller = FeedPoller(mock_redis, gates=[google.gate])
    feeds = [SimpleNamespace(name=f"Google {i}", url=f"https://news.google.com/rss/{i}") for i in range(2)]
    async with httpx.AsyncClient() as client:
        await links.apply_resolved(mock_redis, [{"link": "https://news.google.com/rss/articles/CBMi1", "published": 1}], "main")
        await asyncio.gather(poller.fetch_all(client, feeds), links.resolve_waiting(client, mock_redis))
    started.sort()
    assert len(started) == 3 and all(b - a >= 0.045 for a, b in zip(started, started[1:])), started


@respx.mock
async def test_a_google_feed_is_asked_as_chrome_opening_it(mock_redis):
    route = respx.get(GOOGLE_FEED).mock(return_value=httpx.Response(200, content=rss("g")))
    async with httpx.AsyncClient() as client:
        await FeedPoller(mock_redis, gates=[google.gate]).fetch(client, "Google News X", GOOGLE_FEED)
    asked = route.calls.last.request.headers
    assert asked["user-agent"] == google.PAGE_HEADERS["user-agent"] and asked["sec-fetch-mode"] == "navigate"
    assert asked["accept-language"] == "en-US,en;q=0.9"  # As its links are asked: one visitor, not two


@respx.mock
async def test_a_pause_and_its_strikes_outlast_a_restart(mock_redis, monkeypatch):
    respx.get(FEED).mock(return_value=httpx.Response(429))
    async with httpx.AsyncClient() as client:
        await FeedPoller(mock_redis).fetch(client, "Outlet", FEED)  # Paused 10 min, then the refresher restarts
        restarted = FeedPoller(mock_redis)
        await restarted.restore(mock_redis)
        assert restarted.paused("outlet.example")
        assert restarted.backoff["outlet.example"].until - poller_module.time.monotonic() == pytest.approx(
            settings.FEED_BACKOFF_SECONDS, abs=1)
        assert await restarted.fetch(client, "Outlet", FEED) == [] and respx.calls.call_count == 1  # Not asked
        advance(monkeypatch, settings.FEED_BACKOFF_SECONDS + 1)
        await restarted.fetch(client, "Outlet", FEED)  # Refused again: the second strike, twice as long
    assert restarted.backoff["outlet.example"].until - poller_module.time.monotonic() == pytest.approx(
        2 * settings.FEED_BACKOFF_SECONDS, abs=1)


@respx.mock
async def test_a_host_answering_after_its_pause_is_forgotten_across_restarts_too(mock_redis, monkeypatch):
    respx.get(FEED).mock(side_effect=[httpx.Response(429), httpx.Response(200, content=rss("a"))])
    poller = FeedPoller(mock_redis)
    async with httpx.AsyncClient() as client:
        await poller.fetch(client, "Outlet", FEED)
        advance(monkeypatch, settings.FEED_BACKOFF_SECONDS + 1)
        await poller.fetch(client, "Outlet", FEED)
    restarted = FeedPoller(mock_redis)
    await restarted.restore(mock_redis)
    assert "outlet.example" not in restarted.backoff and await mock_redis.keys("host-pause:*") == []


async def test_without_redis_pauses_are_only_remembered_in_memory(monkeypatch):
    class Down:
        def scan_iter(self, *args, **kwargs):
            raise poller_module.aioredis.RedisError("down")
        async def get(self, *args, **kwargs):
            raise poller_module.aioredis.RedisError("down")
        async def set(self, *args, **kwargs):
            raise poller_module.aioredis.RedisError("down")
    poller = FeedPoller(Down())
    await poller.restore(poller.redis)
    poller.back_off("outlet.example", httpx.Response(429))
    await poller.remember(poller.redis, "outlet.example")
    assert poller.paused("outlet.example")


TOPIC_FEEDS = SimpleNamespace(topic_feeds=[SimpleNamespace(name="Paused Sports", url="https://paused.example/rss"),
                                           SimpleNamespace(name="Outlet Sports", url=FEED)])


@respx.mock
async def test_topic_feeds_skipped_for_a_pause_are_fetched_once_it_ends(poller, monkeypatch):
    paused = respx.get("https://paused.example/rss").mock(side_effect=[httpx.Response(429),
                                                                      httpx.Response(200, content=rss("p"))])
    respx.get(FEED).mock(return_value=httpx.Response(200, content=rss("a")))
    cycle = settings.REFRESH_INTERVAL_SECONDS
    async with httpx.AsyncClient() as client:
        results = await poller.fetch_topic_feeds(client, TOPIC_FEEDS)
        assert results["Paused Sports"] == [] and results["Outlet Sports"]
        advance(monkeypatch, cycle)
        await poller.fetch_topic_feeds(client, TOPIC_FEEDS)  # Still paused: not asked
        assert paused.call_count == 1
        advance(monkeypatch, settings.FEED_BACKOFF_SECONDS)  # The pause is over, the batch isn't due yet
        results = await poller.fetch_topic_feeds(client, TOPIC_FEEDS)
        assert [h["title"] for h in results["Paused Sports"]] == ["p"] and results["Outlet Sports"]
        advance(monkeypatch, cycle)
        await poller.fetch_topic_feeds(client, TOPIC_FEEDS)  # Caught up: it waits for the batch again
    assert paused.call_count == 2


# The whole batch at once (~35 Google sections a second apart, every 30 min) drew Google's 429 at nearly
# every batch (Dec 5, 2026): each cycle asks a slice, a host's feeds spread over the batch's cycles
@respx.mock
async def test_topic_feeds_are_asked_a_slice_a_cycle_each_hosts_spread_over_the_batch(poller, monkeypatch):
    slices = settings.TOPIC_FEEDS_INTERVAL_SECONDS // settings.REFRESH_INTERVAL_SECONDS
    google = [SimpleNamespace(name=f"Google {i}", url=f"https://news.google.com/rss/{i}") for i in range(2 * slices)]
    catalog = SimpleNamespace(topic_feeds=google)
    route = respx.get(url__startswith="https://news.google.com/").mock(return_value=httpx.Response(200, content=rss("g")))
    asked = []
    async with httpx.AsyncClient() as client:
        for cycle in range(slices + 1):
            before = route.call_count
            results = await poller.fetch_topic_feeds(client, catalog)
            asked.append(route.call_count - before)
            advance(monkeypatch, settings.REFRESH_INTERVAL_SECONDS)
    assert asked == [2] * (slices + 1)  # The last: the next batch's first slice
    assert len({str(call.request.url) for call in route.calls}) == 2 * slices  # Each asked once a batch
    assert set(results) == {s.name for s in google} and all(results.values())


@respx.mock
async def test_a_restart_mid_batch_asks_only_the_slices_still_to_come(mock_redis, monkeypatch):
    slices = settings.TOPIC_FEEDS_INTERVAL_SECONDS // settings.REFRESH_INTERVAL_SECONDS
    google = [SimpleNamespace(name=f"Google {i}", url=f"https://news.google.com/rss/{i}") for i in range(slices)]
    catalog = SimpleNamespace(topic_feeds=google)
    route = respx.get(url__startswith="https://news.google.com/").mock(return_value=httpx.Response(200, content=rss("g")))
    clock = {"monotonic": time.monotonic(), "time": time.time()}
    clock_now = SimpleNamespace(monotonic=lambda: clock["monotonic"], time=lambda: clock["time"])
    monkeypatch.setattr(poller_module, "time", clock_now)
    monkeypatch.setattr(host_limits, "time", clock_now)
    monkeypatch.setattr(feed_state, "time", clock_now)
    async with httpx.AsyncClient() as client:
        before = FeedPoller(mock_redis)
        for _ in range(2):
            await before.fetch_topic_feeds(client, catalog)
            clock["monotonic"] += settings.REFRESH_INTERVAL_SECONDS  # The restart's wall clock moves too
            clock["time"] += settings.REFRESH_INTERVAL_SECONDS
        restarted = FeedPoller(mock_redis)
        await restarted.restore(mock_redis)
        await restarted.fetch_topic_feeds(client, catalog)  # The third slice, not the first two again
    assert [str(call.request.url) for call in route.calls] == [s.url for s in google[:3]]


@respx.mock
async def test_a_topic_feed_that_answered_with_an_error_waits_for_the_next_batch(poller, monkeypatch):
    gone = respx.get("https://paused.example/rss").mock(return_value=httpx.Response(404))
    respx.get(FEED).mock(return_value=httpx.Response(200, content=rss("a")))
    async with httpx.AsyncClient() as client:
        await poller.fetch_topic_feeds(client, TOPIC_FEEDS)
        advance(monkeypatch, 2 * settings.REFRESH_INTERVAL_SECONDS)  # Its own interval is over, the batch's isn't
        await poller.fetch_topic_feeds(client, TOPIC_FEEDS)
    assert gone.call_count == 1


# A restarted refresher takes up each feed where it was: a restart left every feed due at once, and ~100
# Google feeds asked within minutes drew a 429 and a 10-minute pause on every restart
@respx.mock
async def test_a_restart_takes_up_each_feeds_schedule_headlines_and_validators(mock_redis, monkeypatch):
    route = respx.get(FEED).mock(side_effect=[
        httpx.Response(200, content=rss("a", "b"), headers={"ETag": '"v1"'}),
        httpx.Response(304),
        httpx.Response(304),
    ])
    cycle = settings.REFRESH_INTERVAL_SECONDS
    before = FeedPoller(mock_redis)
    async with httpx.AsyncClient() as client:
        await before.fetch_all(client, [SimpleNamespace(name="Outlet", url=FEED)])
        advance(monkeypatch, cycle)
        await before.fetch_all(client, [SimpleNamespace(name="Outlet", url=FEED)])  # Unchanged: next asked in 2 cycles
        restarted = FeedPoller(mock_redis)
        await restarted.restore(mock_redis)
        results = await restarted.fetch_all(client, [SimpleNamespace(name="Outlet", url=FEED)])
        assert [h["title"] for h in results["Outlet"]] == ["a", "b"] and route.call_count == 2  # Not due: not asked
        advance(monkeypatch, 2 * cycle)
        results = await restarted.fetch_all(client, [SimpleNamespace(name="Outlet", url=FEED)])
    assert route.call_count == 3 and route.calls[2].request.headers["If-None-Match"] == '"v1"'
    assert [h["title"] for h in results["Outlet"]] == ["a", "b"]


@respx.mock
async def test_a_restart_keeps_asking_a_feed_as_the_client_it_answered(mock_redis, monkeypatch):
    route = respx.get(FEED).mock(side_effect=refusing_the_browser(403))
    async with httpx.AsyncClient() as client:
        await FeedPoller(mock_redis).fetch_all(client, [SimpleNamespace(name="Outlet", url=FEED)])
        restarted = FeedPoller(mock_redis)
        await restarted.restore(mock_redis)
        advance(monkeypatch, settings.FEED_MAX_INTERVAL_SECONDS)
        await restarted.fetch_all(client, [SimpleNamespace(name="Outlet", url=FEED)])
    assert route.call_count == 3 and not as_browser(route.calls[2].request)


@respx.mock
async def test_a_feeds_saved_headlines_leave_out_the_article_texts(mock_redis):
    feed = (b"<rss><channel><title>Outlet</title><item><title>a</title><link>https://outlet.example/a</link>"
            b"<description>" + b"word " * 500 + b"</description></item></channel></rss>")
    respx.get(FEED).mock(return_value=httpx.Response(200, content=feed))
    async with httpx.AsyncClient() as client:
        results = await FeedPoller(mock_redis).fetch_all(client, [SimpleNamespace(name="Outlet", url=FEED)])
    assert results["Outlet"][0]["feed_text"]  # Still there for this cycle (the summarizer's copy is stored apart)
    saved = [await mock_redis.get(key) for key in await mock_redis.keys("feed-state:*")]
    assert len(saved) == 1 and b"word word" not in (saved[0] if isinstance(saved[0], bytes) else saved[0].encode())


@respx.mock
async def test_a_restart_keeps_the_topic_batchs_time_and_its_headlines(mock_redis):
    paused = respx.get("https://paused.example/rss").mock(return_value=httpx.Response(200, content=rss("p")))
    outlet = respx.get(FEED).mock(return_value=httpx.Response(200, content=rss("a")))
    async with httpx.AsyncClient() as client:
        await FeedPoller(mock_redis).fetch_topic_feeds(client, TOPIC_FEEDS)
        restarted = FeedPoller(mock_redis)
        await restarted.restore(mock_redis)
        results = await restarted.fetch_topic_feeds(client, TOPIC_FEEDS)  # The batch isn't due: nothing asked
    assert paused.call_count == outlet.call_count == 1
    assert [h["title"] for h in results["Paused Sports"]] == ["p"] and [h["title"] for h in results["Outlet Sports"]] == ["a"]


async def test_without_redis_feeds_start_afresh_as_before():
    class Down:
        def scan_iter(self, *args, **kwargs):
            raise poller_module.aioredis.RedisError("down")
        async def get(self, *args, **kwargs):
            raise poller_module.aioredis.RedisError("down")
        def pipeline(self, *args, **kwargs):
            raise poller_module.aioredis.RedisError("down")
    poller = FeedPoller(Down())
    await poller.restore(poller.redis)  # Nothing restored, nothing raised
    poller.dirty.add(FEED)
    await poller.save_feeds()
    assert poller.feeds == {}


# --- A feed that stops working is noted (Hacker News refused us for a week before anyone noticed, Nov 2026) ---

DAY = 86400


def later(monkeypatch, seconds):
    """Moves both of the poller's clocks forward: its schedule's and the wall clock its health uses."""
    mono, wall = poller_module.time.monotonic() + seconds, poller_module.time.time() + seconds
    clock_now = SimpleNamespace(monotonic=lambda: mono, time=lambda: wall)
    monkeypatch.setattr(poller_module, "time", clock_now)
    monkeypatch.setattr(host_limits, "time", clock_now)
    monkeypatch.setattr(feed_state, "time", clock_now)


async def cycle(poller, client):
    for state in poller.feeds.values():
        state.next_fetch = 0  # Due
    return await poller.fetch_all(client, [SimpleNamespace(name="Outlet", url=FEED)])


def noted(logs):
    return [(entry["event"], entry["source"]) for entry in logs if entry["event"] in ("Feed not working", "Feed working again")]


@respx.mock
async def test_a_feed_with_no_usable_answer_for_a_day_is_noted_once(poller, monkeypatch):
    respx.get(FEED).mock(return_value=httpx.Response(404))  # Kyodo's feed, gone in its redesign
    async with httpx.AsyncClient() as client:
        with capture_logs() as logs:
            await cycle(poller, client)
            later(monkeypatch, DAY - 60)
            await cycle(poller, client)
            assert noted(logs) == []  # Not a day yet
            later(monkeypatch, 120)
            await cycle(poller, client)
            later(monkeypatch, 3600)
            await cycle(poller, client)
    assert noted(logs) == [("Feed not working", "Outlet")]
    assert "404" in next(e for e in logs if e["event"] == "Feed not working")["error"]


@respx.mock
async def test_a_noted_feed_that_answers_again_is_noted_working(poller, monkeypatch):
    monkeypatch.setattr(settings, "FETCH_RETRIES", 1)
    feed = respx.get(FEED).mock(return_value=httpx.Response(500))
    async with httpx.AsyncClient() as client:
        with capture_logs() as logs:
            await cycle(poller, client)
            later(monkeypatch, DAY + 60)
            await cycle(poller, client)
            feed.mock(return_value=httpx.Response(200, content=rss("a")))
            later(monkeypatch, 600)
            await cycle(poller, client)
    assert noted(logs) == [("Feed not working", "Outlet"), ("Feed working again", "Outlet")]


@respx.mock
async def test_a_feed_with_no_headlines_counts_as_not_working(poller, monkeypatch):
    respx.get(FEED).mock(return_value=httpx.Response(200, content=rss()))
    async with httpx.AsyncClient() as client:
        await cycle(poller, client)
        later(monkeypatch, DAY + 60)
        await cycle(poller, client)
    assert poller.feeds[FEED].reported


@respx.mock
async def test_a_quiet_feed_answering_304_is_working(poller, monkeypatch):
    respx.get(FEED).mock(side_effect=[httpx.Response(200, content=rss("a"), headers={"ETag": '"v1"'})] + [httpx.Response(304)] * 10)
    async with httpx.AsyncClient() as client:
        for _ in range(5):
            await cycle(poller, client)
            later(monkeypatch, DAY / 2)
    assert not poller.feeds[FEED].reported


@respx.mock
async def test_a_restart_neither_notes_a_feed_again_nor_forgets_how_long_it_failed(mock_redis, monkeypatch):
    respx.get(FEED).mock(return_value=httpx.Response(404))
    async with httpx.AsyncClient() as client:
        with capture_logs() as logs:
            before = FeedPoller(mock_redis)
            await cycle(before, client)
            later(monkeypatch, DAY - 600)
            await cycle(before, client)
            restarted = FeedPoller(mock_redis)
            await restarted.restore(mock_redis)
            later(monkeypatch, 1200)
            await cycle(restarted, client)  # A day since its last usable answer, across the restart
            again = FeedPoller(mock_redis)
            await again.restore(mock_redis)
            later(monkeypatch, 600)
            await cycle(again, client)
    assert noted(logs) == [("Feed not working", "Outlet")]


# The monthly review (MAINTENANCE.md) reads the feeds' state now: logs don't outlast a deploy
@respx.mock
async def test_the_review_lists_the_feeds_not_working_now(mock_redis, monkeypatch):
    working = "https://working.example/rss"
    respx.get(FEED).mock(return_value=httpx.Response(404))
    respx.get(working).mock(return_value=httpx.Response(200, content=rss("a")))
    sources = [SimpleNamespace(name="Outlet", url=FEED), SimpleNamespace(name="Working", url=working)]
    poller = FeedPoller(mock_redis)
    async with httpx.AsyncClient() as client:
        await poller.fetch_all(client, sources)
        later(monkeypatch, DAY + 60)
        for state in poller.feeds.values():
            state.next_fetch = 0
        await poller.fetch_all(client, sources)
    monkeypatch.setattr(status, "time", poller_module.time)  # The review reads the same (moved) clock
    report = await status.report(mock_redis, SimpleNamespace(feeds=sources))
    assert "Outlet" in report and "404" in report and "1 day" in report and "Working" not in report
    poller.feeds[FEED].reported = False
    poller.dirty.add(FEED)
    await poller.save_feeds()
    assert await status.report(mock_redis, SimpleNamespace(feeds=sources)) == "Every feed is working.\n"


async def test_the_review_command_connects_as_the_services_do(mock_redis, monkeypatch, capsys):
    import inspect
    from services import redis_client
    real = redis_client.create_redis_client

    def checked(*args, **kwargs):
        inspect.signature(real).bind(*args, **kwargs)  # Called as the real one must be
        return mock_redis

    monkeypatch.setattr(redis_client, "create_redis_client", checked)
    monkeypatch.setattr(status, "get_catalog", lambda: SimpleNamespace(feeds=[]))
    await status.main()
    assert capsys.readouterr().out == "Every feed is working.\n"


@respx.mock
async def test_an_oversized_feed_is_dropped_without_reading_it_all(poller, monkeypatch):
    monkeypatch.setattr(poller_module, "MAX_FEED_BYTES", 100_000)
    sent = []

    async def endless():
        for _ in range(1000):
            sent.append(1)
            yield b"x" * 10_000
    route = respx.get("https://huge.example/rss").mock(return_value=httpx.Response(200, stream=Endless(endless)))
    async with httpx.AsyncClient() as client:
        assert await poller.fetch(client, "Huge", "https://huge.example/rss") == []
    assert route.call_count == 1 and len(sent) < 20  # Not retried, and cut off
    assert "larger than" in poller.feeds["https://huge.example/rss"].error


class Endless(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks

    def __aiter__(self):
        return self.chunks()
