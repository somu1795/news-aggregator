"""Tests for reading a feed's items (services/feeds/parse.py): what is kept of each, and what is skipped."""

import feedparser

import calendar

import pytest

from services.feeds.parse import discussion_link, feed_text, parse


def test_a_feed_item_without_a_title_or_link_is_skipped():
    feed = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>Feed</title>
        <item><title>Bridge approved</title><link>https://pub.example/1</link></item>
        <item><link>https://pub.example/2</link><description>No title</description></item>
        <item><title>No link</title></item>
        </channel></rss>"""
    assert [h["title"] for h in parse(feed, "Feed")] == ["Bridge approved"]


def test_a_photo_credit_in_an_items_source_is_not_taken_for_its_publisher():
    # France 24 puts each photo's credit in <source>, pointing at the photo; Google News puts the publisher there
    feed = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>Feed</title>
        <item><title>Credit</title><link>https://pub.example/1</link>
            <source url="https://img.example/display/1.jpg">\xc2\xa9 Fred Tanneau, AFP</source></item>
        <item><title>Credit without the sign</title><link>https://pub.example/2</link>
            <source url="https://img.example/w:1024/2.JPEG">Stringer, Reuters</source></item>
        <item><title>Publisher</title><link>https://pub.example/3</link>
            <source url="https://www.bbc.co.uk">BBC</source></item>
        </channel></rss>"""
    assert [h["source"] for h in parse(feed, "France 24 Europe")] == ["France 24 Europe", "France 24 Europe", "BBC"]


def test_comments_link_to_the_article_itself_is_dropped():
    article = "https://mexiconewsdaily.com/news/story/"
    assert discussion_link(article, article) is None
    assert discussion_link(article, article + "#comments") is None
    assert discussion_link(article, None) is None
    assert discussion_link("https://hn.example/a", "https://news.ycombinator.com/item?id=1") == "https://news.ycombinator.com/item?id=1"


def test_feed_text_prefers_the_full_content_as_plain_text():
    xml = """<rss xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel><item>
      <title>T</title><link>https://pub.example/1</link><description>Short teaser</description>
      <content:encoded><![CDATA[<p>First   paragraph.</p><p>Second &amp; last.</p>]]></content:encoded>
    </item><item><title>U</title><link>https://pub.example/2</link></item></channel></rss>"""
    entries = feedparser.parse(xml).entries
    assert feed_text(entries[0]) == "First paragraph.Second & last."
    assert feed_text(entries[1]) == ""


def test_a_bing_news_item_links_to_its_publisher_and_names_it():
    # Bing News search feeds wrap each link in a click counter that carries the article's address
    feed = b"""<?xml version="1.0" encoding="utf-8" ?><rss version="2.0"
        xmlns:News="https://www.bing.com/news/search?q=cricket&amp;format=rss"><channel><title>cricket - BingNews</title>
        <item><title>Test cricket will remain</title>
            <link>http://www.bing.com/news/apiclick.aspx?ref=FexRss&amp;aid=&amp;tid=6b1a&amp;url=https%3a%2f%2fsports.ndtv.com%2fcricket%2fkapil-dev-12345%3fsrc%3drss&amp;c=6219&amp;mkt=en-in</link>
            <News:Source>NDTV Sports</News:Source></item>
        <item><title>A click counter without an address</title>
            <link>http://www.bing.com/news/apiclick.aspx?ref=FexRss&amp;tid=1</link></item>
        </channel></rss>"""
    headlines = parse(feed, "Bing News India Sport")
    assert [(h["link"], h["source"]) for h in headlines] == [
        ("https://sports.ndtv.com/cricket/kapil-dev-12345?src=rss", "NDTV Sports"),
    ]


def test_a_google_news_item_keeps_its_publishers_website():
    # Google names the publisher's site in <source url>: a link found for it elsewhere must be on that site
    feed = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>Google News</title>
        <item><title>Budget passed - The Hindu</title><link>https://news.google.com/rss/articles/CBMi1</link>
            <source url="https://www.thehindu.com">The Hindu</source></item>
        <item><title>Credit</title><link>https://pub.example/2</link>
            <source url="https://img.example/display/2.jpg">\xc2\xa9 Fred Tanneau, AFP</source></item>
        <item><title>No source</title><link>https://pub.example/3</link></item>
        </channel></rss>"""
    assert [h.get("site") for h in parse(feed, "Google News India")] == ["thehindu.com", None, None]


def test_an_item_dated_only_by_its_update_keeps_that_date():
    """Science's and Nature's feeds give dc:date (feedparser's "updated") and no pubDate: they read as new at every fetch."""
    feed = b"""<?xml version="1.0"?><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns="http://purl.org/rss/1.0/"
        xmlns:dc="http://purl.org/dc/elements/1.1/"><item><title>Nautiluses make pearls</title><link>https://science.example/n</link>
        <dc:date>2026-12-24\nT02:00:00\nZ</dc:date></item></rdf:RDF>"""
    [headline] = parse(feed, "Science")
    assert headline["published"] == calendar.timegm((2026, 12, 24, 2, 0, 0))


@pytest.mark.parametrize("written, title", [
    ("Visiting the <i>jikka</i>: a guide", "Visiting the jikka: a guide"),
    ('How <span class="italic">The <em>Register</em></span> tests CPUs', "How The Register tests CPUs"),
    ("Fish &amp; chips &#x27;til late", "Fish & chips 'til late"),
    ("An ASCII pelican in a single <pre>", "An ASCII pelican in a single <pre>"),  # What it's about, not formatting
    ("The <b> tag at 30", "The <b> tag at 30"),
    ("AT&T buys R&D; shares up", "AT&T buys R&D; shares up"),
])
def test_a_title_is_plain_text(written, title):
    item = f"<item><title><![CDATA[{written}]]></title><link>https://pub.example/a</link></item>"
    [headline] = parse(f"<rss><channel>{item}</channel></rss>".encode(), "Outlet")
    assert headline["title"] == title
