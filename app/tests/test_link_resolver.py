"""
Tests for link resolution order: the custom resolver is always primary, and the
fallback runs only when the custom resolver's result is still a Google URL.
"""

import asyncio
import json

import httpx
import pytest
import respx
from structlog.testing import capture_logs

from config import GoogleRoute, settings
from services import google, links
from services.chrome_transport import CHROME
from services.feeds.poller import FeedPoller
from services.google import is_google_link
from services.links.google_news import RESOLVED_URL_PREFIX, decode_with_signature, resolve_link

ARTICLE_ID = "CBMiTestArticle123"
GOOGLE_URL = f"https://news.google.com/rss/articles/{ARTICLE_ID}?oc=5"
ARTICLE_PAGE = f"https://news.google.com/rss/articles/{ARTICLE_ID}"
BATCH_URL = "https://news.google.com/_/DotsSplashUi/data/batchexecute"
PUBLISHER_URL = "https://publisher.example/story"

# Article page without the c-wiz[data-p] payload the custom resolver needs,
# but with the signature/timestamp the fallback uses.
PAGE_WITH_SIGNATURE = '<html><body><c-wiz><div jscontroller="x" data-n-a-sg="SIG" data-n-a-ts="1700000000"></div></c-wiz></body></html>'


def batch_response(url):
    return ")]}'\n\n" + json.dumps([["wrb.fr", "Fbv4je", json.dumps(["garturlres", url, 1]), None, None, None, "generic"]])


@respx.mock
async def test_custom_resolver_success_skips_fallback(mock_redis):
    """When the custom resolver finds the publisher URL, the fallback never runs."""
    respx.get(GOOGLE_URL).mock(return_value=httpx.Response(302, headers={"Location": PUBLISHER_URL}))
    respx.get(PUBLISHER_URL).mock(return_value=httpx.Response(200))
    fallback_page = respx.get(ARTICLE_PAGE)
    batch = respx.post(BATCH_URL)

    async with httpx.AsyncClient() as client:
        assert await resolve_link(client, mock_redis, GOOGLE_URL) == PUBLISHER_URL

    assert not fallback_page.called and not batch.called


@respx.mock
async def test_fallback_used_when_custom_resolver_fails(mock_redis, monkeypatch):
    """Custom resolver returns a Google URL (no c-wiz data-p) -> fallback decodes it and caches the result."""
    respx.get(GOOGLE_URL).mock(return_value=httpx.Response(200, text=PAGE_WITH_SIGNATURE))
    batch = respx.post(BATCH_URL).mock(return_value=httpx.Response(200, text=batch_response(PUBLISHER_URL)))

    async with httpx.AsyncClient() as client:
        assert await resolve_link(client, mock_redis, GOOGLE_URL) == PUBLISHER_URL

    sent = batch.calls.last.request.content.decode()
    assert "Fbv4je" in sent and ARTICLE_ID in sent and "SIG" in sent and "1700000000" in sent
    assert await mock_redis.get(f"{RESOLVED_URL_PREFIX}{GOOGLE_URL}") == PUBLISHER_URL


@respx.mock
async def test_both_fail_returns_custom_result(mock_redis, monkeypatch):
    """If the fallback also fails, the custom resolver's result is kept."""
    monkeypatch.setattr("services.links.google_news.settings.FETCH_RETRIES", 1)
    page = '<html><body>nothing useful</body></html>'
    respx.get(GOOGLE_URL).mock(return_value=httpx.Response(200, text=page))

    async with httpx.AsyncClient() as client:
        result = await resolve_link(client, mock_redis, GOOGLE_URL)

    assert result == GOOGLE_URL


@respx.mock
async def test_fallback_error_is_contained(mock_redis, monkeypatch):
    """Network errors in the fallback never propagate; the custom result is returned."""
    monkeypatch.setattr("services.links.google_news.settings.FETCH_RETRIES", 1)
    respx.get(GOOGLE_URL).mock(side_effect=httpx.ConnectError("down"))

    async with httpx.AsyncClient() as client:
        assert await resolve_link(client, mock_redis, GOOGLE_URL) == GOOGLE_URL


@respx.mock
async def test_non_google_links_are_not_resolved(mock_redis):
    """Direct publisher links (e.g. Hacker News) make no network calls at all."""
    url = "https://publisher.example/direct"
    async with httpx.AsyncClient() as client:
        assert await resolve_link(client, mock_redis, url) == url
    assert not respx.calls


@respx.mock
async def test_decoder_rejects_google_or_malformed_results():
    respx.get(ARTICLE_PAGE).mock(return_value=httpx.Response(200, text=PAGE_WITH_SIGNATURE))
    respx.post(BATCH_URL).mock(side_effect=[
        httpx.Response(200, text=batch_response("https://news.google.com/still-google")),
        httpx.Response(200, text="garbage"),
    ])
    async with httpx.AsyncClient() as client:
        assert await decode_with_signature(client, GOOGLE_URL) is None
        assert await decode_with_signature(client, GOOGLE_URL) is None
        assert await decode_with_signature(client, "https://news.google.com/topics/abc") is None


def test_only_google_news_hosts_count_as_unresolved():
    assert is_google_link("https://news.google.com/rss/articles/abc")
    assert not is_google_link("https://evil.example/?u=news.google.com")
    assert not is_google_link("https://news.google.com.evil.example/a")


@respx.mock
async def test_google_asking_to_slow_down_pauses_resolution_without_retries(mock_redis, monkeypatch):
    """A 429 isn't retried; the link stays a Google one (and uncached) until a later refresh; nothing more is sent meanwhile."""
    monkeypatch.setattr("services.links.google_news.settings.FETCH_RETRIES", 3)
    page = respx.get(GOOGLE_URL).mock(return_value=httpx.Response(429))
    fallback_page = respx.get(ARTICLE_PAGE)
    other = "https://news.google.com/rss/articles/CBMiOther?oc=5"
    other_page = respx.get(other)

    async with httpx.AsyncClient() as client:
        with capture_logs() as logs:
            assert await resolve_link(client, mock_redis, GOOGLE_URL) == GOOGLE_URL
            assert await resolve_link(client, mock_redis, other) == other

    assert page.call_count == 1 and not fallback_page.called and not other_page.called
    assert [e["event"] for e in logs if e["log_level"] == "warning"] == [
        "Google asked us to slow down, pausing what goes through that connection"]  # Once, not once per link left
    assert await mock_redis.get(f"{RESOLVED_URL_PREFIX}{GOOGLE_URL}") is None


@respx.mock
async def test_googles_pause_outlasts_a_restart(mock_redis, monkeypatch):
    page = respx.get(GOOGLE_URL).mock(return_value=httpx.Response(429))
    async with httpx.AsyncClient() as client:
        await resolve_link(client, mock_redis, GOOGLE_URL)
        monkeypatch.setattr(google, "gate", google.Gate())  # The refresher restarts
        await google.gate.restore(mock_redis)
        assert await resolve_link(client, mock_redis, GOOGLE_URL) == GOOGLE_URL
    assert page.call_count == 1  # Still paused: not asked again
    assert await mock_redis.keys("host-pause:feeds:*") == []  # Google's pause is the gate's, not a feed host's



@respx.mock
async def test_googles_pauses_stop_growing_at_their_cap(mock_redis, monkeypatch):
    """
    Pauses doubling to 2 h, then 1 h, left links undecoded for hours and 20-25% of headlines on Google's (Dec 11 and
    Dec 17-23, 2026); held at 10 min, Google refuses more often but far more are decoded (1-11%, Dec 12-16).
    """
    from types import SimpleNamespace
    from services.feeds import feed_state, host_limits, poller as poller_module
    respx.get(url__regex=r"https://news\.google\.com/rss/articles/.*").mock(return_value=httpx.Response(429))
    limits = google.gate.routes[0].limits
    pauses, now = [], poller_module.time.monotonic()
    async with httpx.AsyncClient() as client:
        for n in range(5):
            clock_now = SimpleNamespace(monotonic=lambda: now, time=__import__("time").time)
            monkeypatch.setattr(poller_module, "time", clock_now)
            monkeypatch.setattr(host_limits, "time", clock_now)
            monkeypatch.setattr(feed_state, "time", clock_now)
            await resolve_link(client, mock_redis, f"https://news.google.com/rss/articles/CBMi{n}")
            pauses.append(round(limits.backoff["news.google.com"].until - now))
            now = limits.backoff["news.google.com"].until + 1
    assert pauses == [600] * 5 and settings.GOOGLE_PAUSE_MAX_SECONDS == 600


SORRY_PAGE = "https://www.google.com/sorry/index?continue=https://news.google.com/rss/articles/CBMiTestArticle123"


@respx.mock
async def test_a_refusal_through_googles_sorry_page_pauses_it_too(mock_redis):
    """Google may refuse by redirecting to www.google.com/sorry, which answers the 429: a refusal like any other."""
    page = respx.get(GOOGLE_URL).mock(return_value=httpx.Response(302, headers={"Location": SORRY_PAGE}))
    respx.get(SORRY_PAGE).mock(return_value=httpx.Response(429))
    fallback_page = respx.get(ARTICLE_PAGE)
    async with httpx.AsyncClient() as client:
        with capture_logs() as logs:
            assert await resolve_link(client, mock_redis, GOOGLE_URL) == GOOGLE_URL
    assert google.gate.paused("link") and page.call_count == 1 and not fallback_page.called
    assert logs[0]["asked"] == f"GET /rss/articles/{ARTICLE_ID}"  # What was asked, not where the refusal led
    assert await mock_redis.get(f"{RESOLVED_URL_PREFIX}{GOOGLE_URL}") is None


@respx.mock
@pytest.mark.parametrize("page_url", ["https://news.google.com/articles/CBMiTestArticle123",
                                      "https://consent.google.com/m?continue=https://news.google.com/x"])
async def test_a_page_of_googles_is_not_kept_as_the_publishers_link(mock_redis, page_url):
    """Kept for 24 h, it would show Google's link all day without the resolver trying again."""
    respx.get(GOOGLE_URL).mock(return_value=httpx.Response(302, headers={"Location": page_url}))
    respx.get(page_url).mock(return_value=httpx.Response(200, text="<html></html>"))
    async with httpx.AsyncClient() as client:
        assert await resolve_link(client, mock_redis, GOOGLE_URL) == GOOGLE_URL
    assert await mock_redis.get(f"{RESOLVED_URL_PREFIX}{GOOGLE_URL}") is None


@respx.mock
@pytest.mark.parametrize("answer", [5, "/relative", "https://news.google.com/articles/x"])
async def test_an_answer_that_is_not_a_publishers_link_is_not_kept(mock_redis, answer):
    respx.get(GOOGLE_URL).mock(return_value=httpx.Response(200, text=PAGE_WITH_PAYLOAD))
    respx.post(BATCH_URL).mock(return_value=httpx.Response(200, text=batch_response(answer)))
    async with httpx.AsyncClient() as client:
        assert await resolve_link(client, mock_redis, GOOGLE_URL) == GOOGLE_URL
    assert await mock_redis.get(f"{RESOLVED_URL_PREFIX}{GOOGLE_URL}") is None


@respx.mock
async def test_a_publishers_link_that_names_google_news_is_the_publishers(mock_redis):
    tagged = PUBLISHER_URL + "?utm_source=news.google.com"
    respx.get(GOOGLE_URL).mock(return_value=httpx.Response(302, headers={"Location": tagged}))
    publisher = respx.get(tagged).mock(return_value=httpx.Response(403))
    async with httpx.AsyncClient() as client:
        assert await resolve_link(client, mock_redis, GOOGLE_URL) == tagged
    assert publisher.call_count == 1 and len(respx.calls) == 2


@respx.mock
async def test_the_fallback_reads_the_page_already_opened(mock_redis, monkeypatch):
    """One request to Google fewer, and its question goes through the connection that opened the page."""
    monkeypatch.setattr(google, "gate", google.Gate([GoogleRoute(), GoogleRoute(proxy="http://google-egress:4750")]))
    await google.gate.turn("feed")  # The direct connection's turn: the link goes through the other
    respx.get(GOOGLE_URL).mock(return_value=httpx.Response(200, text=PAGE_WITH_SIGNATURE))
    again = respx.get(ARTICLE_PAGE)
    batch = respx.post(BATCH_URL).mock(return_value=httpx.Response(200, text=batch_response(PUBLISHER_URL)))
    async with httpx.AsyncClient() as client:
        assert await resolve_link(client, mock_redis, GOOGLE_URL) == PUBLISHER_URL
    assert not again.called and len(respx.calls) == 2
    assert batch.calls.last.request.extensions["route"].name == "google-egress"


@respx.mock
async def test_a_page_the_custom_resolver_cannot_read_is_not_opened_again(mock_redis):
    """Asking Google again would bring the same page; the fallback gets its turn on it at once."""
    unreadable = PAGE_WITH_SIGNATURE.replace("<c-wiz>", '<c-wiz data-p="not json">')
    page = respx.get(GOOGLE_URL).mock(return_value=httpx.Response(200, text=unreadable))
    respx.post(BATCH_URL).mock(return_value=httpx.Response(200, text=batch_response(PUBLISHER_URL)))
    async with httpx.AsyncClient() as client:
        assert await resolve_link(client, mock_redis, GOOGLE_URL) == PUBLISHER_URL
    assert page.call_count == 1 and len(respx.calls) == 2


@respx.mock
async def test_a_publisher_refusing_the_redirect_still_gives_its_url(mock_redis):
    """Google redirected to the publisher, whose 403 (to a bot) doesn't matter: its URL is the answer."""
    respx.get(GOOGLE_URL).mock(return_value=httpx.Response(302, headers={"Location": PUBLISHER_URL}))
    publisher = respx.get(PUBLISHER_URL).mock(return_value=httpx.Response(403))
    fallback_page = respx.get(ARTICLE_PAGE)

    async with httpx.AsyncClient() as client:
        assert await resolve_link(client, mock_redis, GOOGLE_URL) == PUBLISHER_URL

    assert publisher.call_count == 1 and not fallback_page.called


@respx.mock
async def test_requests_to_google_are_spaced_out(mock_redis, monkeypatch):
    import time
    monkeypatch.setattr(settings, "GOOGLE_GAP_SECONDS", 0.05)
    monkeypatch.setattr(settings, "GOOGLE_GAP_MAX_SECONDS", 0.2)
    drawn = []

    def uniform(low, high):  # Each gap drawn at random between the two, so requests don't tick like a clock
        drawn.append((low, high))
        return low
    monkeypatch.setattr(google.random, "uniform", uniform)
    started = []

    def answer(request):
        started.append(time.monotonic())
        return httpx.Response(302, headers={"Location": f"{PUBLISHER_URL}/{request.url.path.rsplit('/', 1)[-1]}"})
    respx.get(url__regex=r"https://news\.google\.com/rss/articles/.*").mock(side_effect=answer)
    respx.get(url__regex=rf"{PUBLISHER_URL}/.*").mock(return_value=httpx.Response(200))
    headlines = [{"link": f"https://news.google.com/rss/articles/CBMi{i}", "published": i} for i in range(4)]

    async with httpx.AsyncClient() as client:
        await links.apply_resolved(mock_redis, headlines, "main")
        assert await links.resolve_waiting(client, mock_redis) == 4
    assert len(started) == 4 and all(b - a >= 0.045 for a, b in zip(started, started[1:])), started
    assert drawn.count((0.05, 0.2)) == len(started)  # Each request's gap drawn (the resolver's rests are 0 here)


@respx.mock
async def test_a_refresh_puts_in_the_links_known_and_leaves_the_rest_to_the_resolver(mock_redis):
    """Resolving inside the refresh, a budget at a time, sent Google bursts and left hundreds waiting (Dec 2026)."""
    google_links = [f"https://news.google.com/rss/articles/CBMi{i}" for i in range(3)]
    await mock_redis.set(f"{RESOLVED_URL_PREFIX}{google_links[0]}", f"{PUBLISHER_URL}/cached")  # Resolved before
    asked = respx.get(url__regex=r"https://news\.google\.com/.*")
    headlines = [{"link": link, "published": i} for i, link in enumerate(google_links)] + [{"link": PUBLISHER_URL, "published": 9}]

    await links.apply_resolved(mock_redis, headlines, "main")

    assert [h["link"] for h in headlines] == [f"{PUBLISHER_URL}/cached", google_links[1], google_links[2], PUBLISHER_URL]
    assert links.waiting() == 2 and not asked.called  # Nothing asked of Google during the refresh


@respx.mock
async def test_the_resolver_takes_the_newest_links_first_and_a_refresh_then_has_them(mock_redis):
    order = []

    def answer(request):
        order.append(request.url.path.rsplit("/", 1)[-1])
        return httpx.Response(302, headers={"Location": f"{PUBLISHER_URL}/{order[-1]}"})
    respx.get(url__regex=r"https://news\.google\.com/rss/articles/.*").mock(side_effect=answer)
    respx.get(url__regex=rf"{PUBLISHER_URL}/.*").mock(return_value=httpx.Response(200))
    main = [{"link": f"https://news.google.com/rss/articles/CBMi{i}", "published": i} for i in (1, 3)]
    topics = [{"link": f"https://news.google.com/rss/articles/CBMi{i}", "published": i} for i in (2, 3)]

    async with httpx.AsyncClient() as client:
        await links.apply_resolved(mock_redis, main, "main")
        await links.apply_resolved(mock_redis, topics, "topics")
        assert await links.resolve_waiting(client, mock_redis) == 3
    assert order == ["CBMi3", "CBMi2", "CBMi1"] and links.waiting() == 0  # A link both phases show, asked once
    await links.apply_resolved(mock_redis, main, "main")  # The next refresh
    assert [h["link"] for h in main] == [f"{PUBLISHER_URL}/CBMi1", f"{PUBLISHER_URL}/CBMi3"]


@respx.mock
async def test_a_refresh_replaces_its_own_waiting_links_only(mock_redis):
    """A link no refresh shows any more stops waiting; the other phase's still wait."""
    await links.apply_resolved(mock_redis, [{"link": "https://news.google.com/rss/articles/old", "published": 1}], "main")
    await links.apply_resolved(mock_redis, [{"link": "https://news.google.com/rss/articles/topic", "published": 1}], "topics")
    await links.apply_resolved(mock_redis, [{"link": "https://news.google.com/rss/articles/new", "published": 2}], "main")
    assert links.waiting() == 2 and set(links._waiting["main"]) == {"https://news.google.com/rss/articles/new"}


@respx.mock
async def test_the_resolver_stops_while_googles_gate_is_closed(mock_redis):
    refused = respx.get(url__regex=r"https://news\.google\.com/rss/articles/.*").mock(return_value=httpx.Response(429))
    headlines = [{"link": f"https://news.google.com/rss/articles/CBMi{i}", "published": i} for i in range(3)]
    async with httpx.AsyncClient() as client:
        await links.apply_resolved(mock_redis, headlines, "main")
        assert await links.resolve_waiting(client, mock_redis) == 0
    assert refused.call_count == 1 and google.gate.paused()  # The first refusal closes it for the rest


def test_a_cycles_usual_requests_to_google_fit_the_cycle_even_at_the_longest_gaps():
    from config import Settings
    defaults = Settings.model_fields
    gap, longest = defaults["GOOGLE_GAP_SECONDS"].default, defaults["GOOGLE_GAP_MAX_SECONDS"].default
    assert 1.0 <= gap < longest  # Faster bursts got Google's 429s, which then repeated every time a pause ended (Dec 2026)
    # ~24 feed requests and ~8 new links (2 requests each) a cycle: the gate keeps up with them
    assert (24 + 2 * 8) * longest <= defaults["REFRESH_INTERVAL_SECONDS"].default


@respx.mock
async def test_the_resolver_rests_between_links_so_feeds_go_first(mock_redis, monkeypatch):
    """All three refusals in the hour after only the main views' links were resolved were article pages (Dec 6, 2026)."""
    monkeypatch.setattr(settings, "GOOGLE_LINK_REST_SECONDS", 0.2)
    monkeypatch.setattr(settings, "GOOGLE_LINK_REST_MAX_SECONDS", 0.2)
    asked, first_link = [], asyncio.Event()

    def article(request):
        asked.append(request.url.path.rsplit("/", 1)[-1])
        first_link.set()
        return httpx.Response(302, headers={"Location": f"{PUBLISHER_URL}/{asked[-1]}"})

    def feed(request):
        asked.append("feed")
        return httpx.Response(200, content=b"<rss><channel></channel></rss>")
    respx.get(url__regex=r"https://news\.google\.com/rss/articles/.*").mock(side_effect=article)
    respx.get("https://news.google.com/rss/feed").mock(side_effect=feed)
    respx.get(url__regex=rf"{PUBLISHER_URL}/.*").mock(return_value=httpx.Response(200))
    headlines = [{"link": f"https://news.google.com/rss/articles/CBMi{i}", "published": i} for i in (1, 2)]

    async with httpx.AsyncClient() as client:
        await links.apply_resolved(mock_redis, headlines, "main")
        resolver = asyncio.create_task(links.resolve_waiting(client, mock_redis))
        await first_link.wait()
        await FeedPoller(mock_redis, gates=[google.gate]).fetch(client, "Google News X", "https://news.google.com/rss/feed")
        assert await resolver == 2
    assert asked == ["CBMi2", "feed", "CBMi1"]


PAGE_WITH_PAYLOAD = '<html><body><c-wiz data-p="%.@.1,2,3,4,5,6,7,8]"></c-wiz></body></html>'


@respx.mock
async def test_requests_to_google_look_like_chrome_opening_the_link(mock_redis):
    """Only a Chrome user agent, with Python's other headers, was easy to tell from a browser (Dec 2026)."""
    page = respx.get(GOOGLE_URL).mock(return_value=httpx.Response(200, text=PAGE_WITH_PAYLOAD))
    batch = respx.post(BATCH_URL).mock(return_value=httpx.Response(200, text=batch_response(PUBLISHER_URL)))
    async with httpx.AsyncClient() as client:
        assert await resolve_link(client, mock_redis, GOOGLE_URL) == PUBLISHER_URL

    version = CHROME
    opened = page.calls.last.request.headers
    assert f'"Google Chrome";v="{version}"' in opened["sec-ch-ua"] and opened["sec-ch-ua-platform"] == '"Windows"'
    assert opened["sec-fetch-mode"] == "navigate" and opened["sec-fetch-site"] == "none"
    assert opened["accept"].startswith("text/html") and opened["accept-language"].startswith("en-US")
    assert "referer" not in opened  # Our site's address isn't given away
    asked = batch.calls.last.request.headers
    assert asked["origin"] == "https://news.google.com" and asked["referer"] == GOOGLE_URL  # Asked from the article's page
    assert asked["x-same-domain"] == "1" and asked["sec-fetch-mode"] == "cors" and asked["sec-fetch-site"] == "same-origin"
    assert asked["user-agent"] == opened["user-agent"] and asked["sec-ch-ua"] == opened["sec-ch-ua"]


@respx.mock
async def test_a_links_page_and_its_request_for_the_publisher_go_through_one_connection(mock_redis, monkeypatch):
    monkeypatch.setattr(google, "gate", google.Gate([GoogleRoute(), GoogleRoute(proxy="http://google-egress:4750")]))
    await google.gate.turn("feed")  # The direct connection's turn: the link goes through the other
    page = respx.get(GOOGLE_URL).mock(return_value=httpx.Response(200, text=PAGE_WITH_PAYLOAD))
    batch = respx.post(BATCH_URL).mock(return_value=httpx.Response(200, text=batch_response(PUBLISHER_URL)))
    async with httpx.AsyncClient() as client:
        assert await resolve_link(client, mock_redis, GOOGLE_URL) == PUBLISHER_URL
    assert page.calls.last.request.extensions["route"].name == "google-egress"
    assert batch.calls.last.request.extensions["route"].name == "google-egress"


@respx.mock
async def test_the_fallbacks_two_requests_go_through_one_connection_too(mock_redis, monkeypatch):
    monkeypatch.setattr(google, "gate", google.Gate([GoogleRoute(), GoogleRoute(proxy="http://google-egress:4750")]))
    await google.gate.turn("feed")
    respx.get(ARTICLE_PAGE).mock(return_value=httpx.Response(200, text=PAGE_WITH_SIGNATURE))
    batch = respx.post(BATCH_URL).mock(return_value=httpx.Response(200, text=batch_response(PUBLISHER_URL)))
    async with httpx.AsyncClient() as client:
        assert await decode_with_signature(client, GOOGLE_URL) == PUBLISHER_URL
    assert batch.calls.last.request.extensions["route"].name == "google-egress"


async def test_the_resolvers_rest_is_shared_by_the_open_connections(mock_redis, monkeypatch):
    """Two connections, each at the pace one had: twice the links, each address asked as often as before."""
    monkeypatch.setattr(google, "gate", google.Gate([GoogleRoute(), GoogleRoute(proxy="http://google-egress:4750")]))
    monkeypatch.setattr(settings, "GOOGLE_LINK_REST_SECONDS", 20.0)
    monkeypatch.setattr(settings, "GOOGLE_LINK_REST_MAX_SECONDS", 20.0)
    rests = []

    async def sleep(seconds):
        rests.append(seconds)
    monkeypatch.setattr(links.asyncio, "sleep", sleep)

    async def resolved(client, redis_client, link):
        return "https://publisher.example/" + link[-1]
    monkeypatch.setattr(links, "resolve_link", resolved)
    headlines = [{"link": f"https://news.google.com/rss/articles/CBMi{i}", "published": i} for i in (1, 2, 3)]
    await links.apply_resolved(mock_redis, headlines, "main")
    await links.resolve_waiting(None, mock_redis)
    google.gate.answer(httpx.Response(429, request=httpx.Request("GET", GOOGLE_URL, extensions={"route": google.gate.routes[1]})))
    await links.apply_resolved(mock_redis, headlines, "main")
    await links.resolve_waiting(None, mock_redis)
    assert rests == [10.0, 10.0, 20.0, 20.0]


async def test_a_stand_in_connection_does_not_shorten_the_resolvers_rest(mock_redis, monkeypatch):
    """Only the connections sharing the turns share the rest: a stand-in one isn't asked meanwhile."""
    monkeypatch.setattr(google, "gate", google.Gate([GoogleRoute(), GoogleRoute(proxy="http://google-egress:4750", priority=1)]))
    assert google.gate.sharing("link") == 1
    google.gate.routes[0].failed()
    assert google.gate.sharing("link") == 1  # Now the stand-in alone


@respx.mock
async def test_the_fallback_asks_like_chrome_too(mock_redis):
    respx.get(ARTICLE_PAGE).mock(return_value=httpx.Response(200, text=PAGE_WITH_SIGNATURE))
    batch = respx.post(BATCH_URL).mock(return_value=httpx.Response(200, text=batch_response(PUBLISHER_URL)))
    async with httpx.AsyncClient() as client:
        assert await decode_with_signature(client, GOOGLE_URL) == PUBLISHER_URL
    assert respx.calls[0].request.headers["sec-fetch-mode"] == "navigate"
    assert batch.calls.last.request.headers["origin"] == "https://news.google.com"


async def test_each_connections_cookies_outlast_a_restart(mock_redis, monkeypatch):
    """A browser keeps Google's cookies; a restart made us a new visitor every time. Each connection is its own."""
    routes = [GoogleRoute(), GoogleRoute(proxy="http://egress-a:4750")]
    monkeypatch.setattr(google, "gate", google.Gate(routes))
    direct, proxied = google.gate.routes
    direct.cookies.set("NID", "home", domain=".google.com")
    proxied.cookies.set("NID", "away", domain=".google.com")
    proxied.cookies.set("session", "x", domain="publisher.example")  # Not Google's to keep
    await google.gate.remember(mock_redis)
    assert "home" in await mock_redis.get("google-cookies")  # Direct keeps the visitor it was before

    restarted = google.Gate(routes)
    await restarted.restore(mock_redis)
    assert restarted.routes[0].cookies.get("NID", domain=".google.com") == "home"
    assert restarted.routes[1].cookies.get("NID", domain=".google.com") == "away"
    assert [c.name for c in restarted.routes[1].cookies.jar] == ["NID"]


@respx.mock
async def test_google_may_answer_in_brotli_or_zstandard_as_to_chrome(mock_redis):
    """Chrome accepts br and zstd (smaller than gzip); a client that can't read them didn't offer them."""
    import brotli
    page = respx.get(GOOGLE_URL).mock(return_value=httpx.Response(
        200, content=brotli.compress(PAGE_WITH_PAYLOAD.encode()), headers={"content-encoding": "br"}))
    respx.post(BATCH_URL).mock(return_value=httpx.Response(200, text=batch_response(PUBLISHER_URL)))
    async with httpx.AsyncClient() as client:
        assert await resolve_link(client, mock_redis, GOOGLE_URL) == PUBLISHER_URL
    offered = {e.strip() for e in page.calls.last.request.headers["accept-encoding"].split(",")}
    assert {"gzip", "deflate", "br", "zstd"} <= offered
