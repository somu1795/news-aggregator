"""
Publisher links found on Bing News for Google News headlines (services/links/bing.py): only the same
title on the site Google named; not found is asked again later; Bing refusing pauses the lookups.
"""

from urllib.parse import quote

import httpx
import pytest
import respx

from config import settings
from services import links
from services.links import bing
from services.links.google_news import RESOLVED_URL_PREFIX

GOOGLE = "https://news.google.com/rss/articles/CBMi"
TITLE = "India-EU FTA clears final hurdle, EU Council confirms deal"


@pytest.fixture(autouse=True)
def no_gap(monkeypatch):
    monkeypatch.setattr(settings, "BING_LOOKUP_GAP_SECONDS", 0)

def google_headline(n, title=TITLE, site="thehindu.com", published=0.0):
    return {"title": f"{title} - The Hindu", "link": f"{GOOGLE}{n}", "source": "The Hindu", "site": site, "published": published}


def bing_feed(*items):
    """Bing News search's RSS: (title, publisher's link) items, each link in Bing's click counter."""
    entries = "".join(
        f"<item><title>{title}</title><link>http://www.bing.com/news/apiclick.aspx?ref=FexRss&amp;aid=&amp;"
        f"url={quote(link, safe='')}&amp;c=1</link><News:Source>Pub</News:Source></item>" for title, link in items)
    return httpx.Response(200, headers={"content-type": "application/rss+xml"}, content=(
        '<?xml version="1.0" encoding="utf-8" ?><rss version="2.0" xmlns:News="https://www.bing.com/news/search">'
        f"<channel><title>Bing News</title>{entries}</channel></rss>").encode())


def bing_search():
    return respx.get(url__startswith=bing.SEARCH)


@respx.mock
async def test_a_headline_found_on_bing_at_its_publishers_site_gets_that_link(mock_redis):
    search = bing_search().mock(return_value=bing_feed(
        (TITLE, "https://www.msn.com/en-in/news/india/fta/ar-AA1"),  # A copy elsewhere: not the publisher's
        ("EU Council's vote: what the trade deal means for India", "https://www.thehindu.com/news/other"),  # Another article
        (TITLE, "https://www.thehindu.com/news/national/fta/article1.ece"),
    ))
    headlines = [google_headline(1)]
    await links.apply_resolved(mock_redis, headlines, "main")

    async with httpx.AsyncClient() as client:
        assert await bing.look_up_waiting(client, mock_redis) == 1

    assert search.calls.last.request.url.params["q"] == TITLE  # Without Google's " - The Hindu"
    await links.apply_resolved(mock_redis, headlines, "main")  # The next refresh
    assert headlines[0]["link"] == "https://www.thehindu.com/news/national/fta/article1.ece"


@respx.mock
async def test_a_subdomain_of_the_publishers_site_counts(mock_redis):
    bing_search().mock(return_value=bing_feed((TITLE, "https://sports.ndtv.com/cricket/story-1")))
    await links.apply_resolved(mock_redis, [google_headline(1, site="ndtv.com")], "main")
    async with httpx.AsyncClient() as client:
        assert await bing.look_up_waiting(client, mock_redis) == 1


@respx.mock
async def test_a_headline_not_found_is_asked_again_only_later(mock_redis):
    search = bing_search().mock(return_value=bing_feed())
    await links.apply_resolved(mock_redis, [google_headline(1)], "main")
    async with httpx.AsyncClient() as client:
        assert await bing.look_up_waiting(client, mock_redis) == 0
        assert await bing.look_up_waiting(client, mock_redis) == 0
    assert search.call_count == 1
    assert 0 < await mock_redis.ttl(bing.tried_key(f"{GOOGLE}1")) <= settings.BING_RETRY_SECONDS


@respx.mock
async def test_newest_headlines_are_looked_up_first_and_known_links_never(mock_redis):
    search = bing_search().mock(return_value=bing_feed())
    await mock_redis.set(f"{RESOLVED_URL_PREFIX}{GOOGLE}3", "https://www.thehindu.com/known")  # Google's resolver had it
    headlines = [google_headline(n, title=f"Story {n}", published=n) for n in (1, 2, 3)]
    headlines.append({"title": "No site named", "link": f"{GOOGLE}4", "source": "Pub", "site": None, "published": 9})
    await links.apply_resolved(mock_redis, headlines, "main")
    await mock_redis.delete(f"{RESOLVED_URL_PREFIX}{GOOGLE}3")  # Still skipped: the refresh put its link in
    async with httpx.AsyncClient() as client:
        await bing.look_up_waiting(client, mock_redis)
    assert [call.request.url.params["q"] for call in search.calls] == ["Story 2", "Story 1"]


@respx.mock
async def test_bing_refusing_pauses_the_lookups(mock_redis):
    search = bing_search().mock(return_value=httpx.Response(200, headers={"content-type": "text/html"},
                                                             content=b"<html>Please solve this challenge</html>"))
    await links.apply_resolved(mock_redis, [google_headline(n, title=f"Story {n}") for n in (1, 2)], "main")
    async with httpx.AsyncClient() as client:
        assert await bing.look_up_waiting(client, mock_redis) == 0
        assert await bing.look_up_waiting(client, mock_redis) == 0  # Still paused
    assert search.call_count == 1
    assert 0 < await mock_redis.ttl(bing.PAUSE_KEY) <= settings.BING_PAUSE_SECONDS
    for n in (1, 2):  # Neither counts as tried: the one refused is asked again after the pause
        assert await mock_redis.get(bing.tried_key(f"{GOOGLE}{n}")) is None


@respx.mock
async def test_a_headline_no_longer_shown_is_not_looked_up(mock_redis):
    # A pass can take a while: a refresh meanwhile may leave a headline out
    asked = []

    async def answer(request):
        asked.append(request.url.params["q"])
        await links.apply_resolved(mock_redis, [google_headline(2, title="Story 2", published=2)], "main")  # Story 1 left
        return bing_feed()
    bing_search().mock(side_effect=answer)
    await links.apply_resolved(mock_redis, [google_headline(n, title=f"Story {n}", published=n) for n in (1, 2)], "main")
    async with httpx.AsyncClient() as client:
        await bing.look_up_waiting(client, mock_redis)
    assert asked == ["Story 2"]
