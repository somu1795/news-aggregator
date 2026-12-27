import asyncio
import gzip
import json
import logging
import re
import threading
import time
from compression import zstd
from pathlib import Path
from unittest.mock import AsyncMock, patch

import brotli
import pytest
import redis.asyncio as aioredis
from starlette.requests import Request

import site_config
from catalog import ALL_VIEW, get_catalog, topic_view
from config import settings
from deps import get_real_ip, limiter
from keys import snapshot_key
from logging_config import RedactSearches
from main import app
from middleware.exception import SmartExceptionMiddleware
from services import archive
from services import headlines_cache
from services.headlines_cache import HeadlinesCache, accepted_encoding
from site_config import Prompts, Site

# Using a fixed time for reproducible tests
FIXED_TIME_UNIX = 1672531200 # 2023-01-01 00:00:00

async def publish_snapshot(redis_client, title="Cached News", fetched_at=None, view=ALL_VIEW):
    """Writes a snapshot to Redis the same way the refresher does."""
    fetched_at = fetched_at or time.time()
    snapshot = {
        "region": view,
        "data": [{
            "title": title,
            "link": "http://cache.com",
            "source": "BBC",
            "published": FIXED_TIME_UNIX,
            "last_updated": fetched_at,
        }],
        "fetched_at": fetched_at,
        "expires_at": fetched_at + settings.REFRESH_INTERVAL_SECONDS,
    }
    await redis_client.set(snapshot_key(view), json.dumps(snapshot))


async def publish_view(redis_client, view, *links, fetched_at=None):
    """A snapshot of a view whose items are these links (each titled after its link)."""
    fetched_at = fetched_at or time.time()
    data = [{"title": link, "link": link, "source": "BBC", "published": FIXED_TIME_UNIX, "last_updated": fetched_at}
            for link in links]
    await redis_client.set(snapshot_key(view), json.dumps({
        "region": view, "data": data, "fetched_at": fetched_at, "expires_at": fetched_at + settings.REFRESH_INTERVAL_SECONDS}))


# --- Test Endpoints ---

async def test_health_check_success(client, mock_redis):
    """Tests that the /health endpoint returns 200 and reports headline age."""
    await publish_snapshot(mock_redis, fetched_at=time.time() - 30)
    response = client.get("/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "healthy"
    assert data["redis"] is True
    assert data["version"] == settings.APP_VERSION
    assert 29 <= data["headlines"]["age_seconds"] <= 31
    assert data["headlines"]["stale"] is False

def test_health_check_no_headlines_is_stale_but_healthy(client):
    """Missing headlines are reported but don't fail the health probe."""
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["headlines"] == {"age_seconds": None, "stale": True}

async def test_health_check_redis_failure_with_snapshot_is_degraded(client, mock_redis):
    """Redis down but a snapshot in memory: still serving, so the probe passes."""
    await publish_snapshot(mock_redis)
    client.get("/api/headlines")
    mock_redis.ping = AsyncMock(side_effect=ConnectionError("Redis is down"))
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "degraded"
    assert response.json()["redis"] is False

def test_health_check_redis_failure(client, mock_redis):
    """Tests that the /health endpoint returns 503 when Redis is down and nothing can be served."""
    mock_redis.ping = AsyncMock(side_effect=ConnectionError("Redis is down"))
    response = client.get("/health")
    assert response.status_code == 503
    data = response.json()
    assert data["status"] == "unhealthy"
    assert data["redis"] is False
    assert data["version"] == settings.APP_VERSION

def test_root_endpoint_html(client):
    """The main page (retro design) is served to browsers, with every region as a tab."""
    response = client.get("/", headers={"Accept": "text/html"})
    assert response.status_code == 200
    assert "text/html" in response.headers['content-type']
    assert "NEWS.TXT" in response.text
    views = json.loads(response.text.split('<script id="views-data" type="application/json">')[1].split("</script>")[0])
    assert [v["id"] for v in views] == get_catalog().view_ids
    assert views[0] == {"id": "all", "label": "All"}
    topics = json.loads(response.text.split('<script id="topics-data" type="application/json">')[1].split("</script>")[0])
    assert [t["id"] for t in topics] == ["everything"] + [t.id for t in get_catalog().topics]

@pytest.mark.parametrize("path", ["/retro", "/archive"])
def test_old_urls_redirect_home(client, path):
    response = client.get(path, follow_redirects=False)
    assert response.status_code == 301
    assert response.headers["location"] == "/"

def test_page_has_a_content_security_policy(client):
    response = client.get("/", headers={"Accept": "text/html"})
    csp = response.headers["content-security-policy"]
    nonce = csp.split("script-src 'nonce-")[1].split("'")[0]
    assert re.search(rf'<link rel="stylesheet" href="/static/retro\.css\?v=\w+" nonce="{nonce}">', response.text)
    assert re.search(rf'<script src="/static/retro\.js\?v=\w+" nonce="{nonce}" defer></script>', response.text)
    assert "<style" not in response.text and "<script>" not in response.text
    # Inline: data, and the script that asks for the first tab's headlines early, which carries the nonce
    for tag in re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", response.text):
        assert re.search(r'type="application/(ld\+)?json"', tag) or f'nonce="{nonce}"' in tag, tag
    assert "unsafe-inline" not in csp and "frame-ancestors 'none'" in csp
    assert client.get("/", headers={"Accept": "text/html"}).headers["content-security-policy"] != csp  # Fresh per response

@pytest.mark.parametrize("name, content_type", [("retro.css", "text/css"), ("sky.js", "text/javascript"), ("settings.js", "text/javascript"), ("search.js", "text/javascript"), ("retro.js", "text/javascript")])
def test_page_assets_are_kept_by_content_hash(client, name, content_type):
    """The page links to its stylesheet and script by content hash, so they can be cached for a year."""
    url = re.search(rf'"(/static/{re.escape(name)}\?v=\w+)"', client.get("/", headers={"Accept": "text/html"}).text).group(1)
    response = client.get(url)
    assert response.status_code == 200 and response.headers["content-type"].startswith(content_type)
    assert response.content == (Path("static") / name).read_bytes()
    assert response.headers["cache-control"] == "public, max-age=31536000, immutable"
    # Any other version (an old page's link, or none) is the current file, not to be kept
    assert client.get(f"/static/{name}?v=0123456789ab").headers["cache-control"] == "no-cache"
    assert client.get(f"/static/{name}").headers["cache-control"] == "no-cache"
    assert client.get("/static/missing.js").status_code == 404

@pytest.mark.parametrize("path", ["/", "/api/headlines", "/api/search-index", "/health"])
def test_head_requests(client, path):
    assert client.head(path).status_code != 405

def test_paywall_bypass_links(client):
    """archive.today links go straight to the newest snapshot; the defunct 12ft.io is gone."""
    page = client.get("/", headers={"Accept": "text/html"}).text
    script = client.get(re.search(r'<script src="(/static/settings\.js[^"]*)"', page).group(1)).text
    assert "https://archive.ph/newest/" in script
    assert "12ft.io/" not in script

def test_root_endpoint_json(client):
    """Tests that the root endpoint serves JSON to API clients."""
    response = client.get("/", headers={"Accept": "application/json"})
    assert response.status_code == 200
    assert "application/json" in response.headers['content-type']
    data = response.json()
    assert data["message"] == "News Aggregator API is running."
    assert data["version"] == settings.APP_VERSION

async def test_get_headlines_serves_snapshot(client, mock_redis):
    """Tests that /api/headlines serves the snapshot published by the refresher."""
    await publish_snapshot(mock_redis)

    response = client.get("/api/headlines")

    assert response.status_code == 200
    assert response.headers["cache-control"].startswith("public, max-age=")
    max_age = int(response.headers["cache-control"].split("=")[1])
    assert 0 < max_age <= settings.REFRESH_INTERVAL_SECONDS
    edge = response.headers["cdn-cache-control"]  # Cloudflare keeps it at least a minute, and serves stale on errors
    assert f"max-age={max(max_age, 60)}," in edge and "stale-if-error=86400" in edge

    data = response.json()
    assert len(data["data"]) == 1
    assert data["data"][0]["title"] == "Cached News"
    assert "fetched_at" in data and "expires_at" in data

async def test_get_headlines_by_region(client, mock_redis):
    """Each region is its own snapshot; "all" is the default."""
    region = get_catalog().regions[0].id
    await publish_snapshot(mock_redis, title="Everywhere")
    await publish_snapshot(mock_redis, title="Regional", view=region)

    assert client.get("/api/headlines").json()["data"][0]["title"] == "Everywhere"
    regional = client.get(f"/api/headlines?region={region}").json()
    assert regional["region"] == region and regional["data"][0]["title"] == "Regional"

async def test_get_headlines_by_topic(client, mock_redis):
    """Each region's topic is its own snapshot; no topic means the region's main view."""
    region, topic = get_catalog().regions[0].id, get_catalog().topics[0].id
    await publish_snapshot(mock_redis, title="Regional", view=region)
    await publish_snapshot(mock_redis, title="Regional topic", view=topic_view(region, topic))
    await publish_snapshot(mock_redis, title="Everywhere topic", view=topic_view(ALL_VIEW, topic))

    assert client.get(f"/api/headlines?region={region}").json()["data"][0]["title"] == "Regional"
    assert client.get(f"/api/headlines?region={region}&topic={topic}").json()["data"][0]["title"] == "Regional topic"
    assert client.get(f"/api/headlines?topic={topic}").json()["data"][0]["title"] == "Everywhere topic"

async def test_search_index_has_each_link_once_with_its_views(client, mock_redis):
    """Every view's headlines in one response, for the page's search: each link once, with the views it's in."""
    region, topic = get_catalog().regions[0].id, get_catalog().topics[0].id
    now = time.time()
    await publish_view(mock_redis, topic_view(region, topic), "https://a.example/shared", fetched_at=now - 30)
    await publish_view(mock_redis, region, "https://a.example/regional", "https://a.example/shared", fetched_at=now - 60)
    await publish_view(mock_redis, ALL_VIEW, "https://a.example/shared", fetched_at=now - 60)

    response = client.get("/api/search-index")

    assert response.status_code == 200
    body = response.json()
    assert [(item["link"], item["views"]) for item in body["items"]] == [
        ("https://a.example/shared", [ALL_VIEW, region, topic_view(region, topic)]),  # Tab order: a region, then its topics
        ("https://a.example/regional", [region]),
    ]
    assert body["items"][1]["source"] == "BBC"  # The whole item, as in /api/headlines
    # Fresh until the soonest view is due to be refreshed
    assert body["fetched_at"] == now - 30 and body["expires_at"] == now - 60 + settings.REFRESH_INTERVAL_SECONDS
    max_age = int(response.headers["cache-control"].split("=")[1])
    assert 0 < max_age <= settings.REFRESH_INTERVAL_SECONDS - 60
    assert f"max-age={max(max_age, 60)}," in response.headers["cdn-cache-control"]

def test_search_index_before_first_refresh(client):
    response = client.get("/api/search-index")
    assert response.status_code == 503 and response.headers["retry-after"] == "10"

def test_older_headlines_are_searched_in_the_archive(client, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "ARCHIVE_PATH", str(tmp_path / "archive.db"))
    archive.archive({"all": [{"title": "Ukraine talks resume", "link": "https://a.example/1", "source": "BBC",
                              "published": FIXED_TIME_UNIX}]}, FIXED_TIME_UNIX + 60)

    response = client.get("/api/search?q=ukrane+talks")

    assert response.status_code == 200
    assert response.json() == {
        "items": [{"title": "Ukraine talks resume", "link": "https://a.example/1", "source": "BBC",
                   "published": FIXED_TIME_UNIX, "summary": None, "comments": None, "story": None, "related": []}],
        "words": ["ukraine", "talks"], "corrected": [{"from": "ukrane", "to": "ukraine"}], "next": None}
    assert client.get("/api/search?q=talks&after=r").json()["items"] == []  # Nothing found only in a summary
    assert response.headers["cache-control"] == "public, max-age=300"
    assert response.headers["cdn-cache-control"] == "public, max-age=300"

def test_archive_search_rejects_bad_parameters(client):
    assert client.get("/api/search?q=" + "a" * 201).status_code == 422
    assert client.get("/api/search").status_code == 422
    for after in ["x1", "t", "t1;", "1", "r" + "9" * 19]:
        assert client.get(f"/api/search?q=talks&after={after}").status_code == 422, after

def test_archive_search_without_an_archive(client, monkeypatch):
    monkeypatch.setattr(settings, "ARCHIVE_PATH", "")
    response = client.get("/api/search?q=talks")
    assert response.status_code == 503 and "retry-after" not in response.headers

def test_searches_are_not_written_to_the_access_log():
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d', (
        "1.2.3.4:0", "GET", "/api/search?q=private+words", "1.1", 200), None)
    other = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d', (
        "1.2.3.4:0", "GET", "/api/headlines?region=asia", "1.1", 200), None)
    assert RedactSearches().filter(record) and RedactSearches().filter(other)
    assert record.getMessage() == '1.2.3.4:0 - "GET /api/search HTTP/1.1" 200'
    assert other.getMessage() == '1.2.3.4:0 - "GET /api/headlines?region=asia HTTP/1.1" 200'

def raw_response(client, url, accept_encoding, wait_for_encoding=True):
    """The response as sent (not decoded by the client), once the snapshot's compressed copies are ready."""
    headers = {"Accept-Encoding": accept_encoding} if accept_encoding is not None else {}
    deadline = time.time() + 5
    while True:
        request = client.build_request("GET", url, headers=headers)
        if accept_encoding is None:
            del request.headers["Accept-Encoding"]  # The client's own default
        response = client.send(request, stream=True)
        body = b"".join(response.iter_raw())
        if "content-encoding" in response.headers or not wait_for_encoding or time.time() > deadline:
            return response, body
        time.sleep(0.01)


async def test_snapshots_are_served_already_compressed(client, mock_redis):
    """Compressed once per snapshot, not per request: Caddy passes a response that has a Content-Encoding through."""
    await publish_snapshot(mock_redis)
    plain = client.get("/api/headlines", headers={"Accept-Encoding": "identity"})
    assert "content-encoding" not in plain.headers

    response, body = raw_response(client, "/api/headlines", "gzip")
    assert response.headers["content-encoding"] == "gzip" and gzip.decompress(body) == plain.content
    assert "Accept-Encoding" in response.headers["vary"]  # Caches keep the copies apart
    assert response.headers["content-length"] == str(len(body))
    assert response.headers["cache-control"].startswith("public, max-age=")

    response, body = raw_response(client, "/api/headlines", "zstd")
    assert response.headers["content-encoding"] == "zstd" and zstd.decompress(body) == plain.content
    response, body = raw_response(client, "/api/headlines", "br")
    assert response.headers["content-encoding"] == "br" and brotli.decompress(body) == plain.content
    response, body = raw_response(client, "/api/headlines", "gzip, deflate, br, zstd")  # A browser: our preference
    assert response.headers["content-encoding"] == "br"


async def test_cloudflare_gets_brotli_from_us(client, mock_redis):
    """It asks for gzip or br, never zstd, and serves what it got to every visitor: br is a fifth smaller than gzip (Dec 2026)."""
    await publish_snapshot(mock_redis)
    response, _ = raw_response(client, "/api/headlines", "gzip, br")
    assert response.headers["content-encoding"] == "br"


async def test_the_search_index_is_served_already_compressed(client, mock_redis):
    await publish_view(mock_redis, ALL_VIEW, "https://a.example/1")
    response, body = raw_response(client, "/api/search-index", "gzip")
    assert response.headers["content-encoding"] == "gzip"
    assert json.loads(gzip.decompress(body))["items"][0]["link"] == "https://a.example/1"


async def test_a_client_gets_only_an_encoding_it_accepts(client, mock_redis):
    await publish_snapshot(mock_redis)
    raw_response(client, "/api/headlines", "gzip")  # The compressed copies are ready
    for accept_encoding in [None, "", "identity", "deflate", "gzip;q=0", "gzip;q=0, zstd;q=0.0", "*;q=0"]:
        response, body = raw_response(client, "/api/headlines", accept_encoding, wait_for_encoding=False)
        assert "content-encoding" not in response.headers, accept_encoding
        assert json.loads(body)["data"][0]["title"] == "Cached News"
        assert "Accept-Encoding" in response.headers["vary"]
    response, _ = raw_response(client, "/api/headlines", "zstd;q=0, gzip;q=0.5", wait_for_encoding=False)
    assert response.headers["content-encoding"] == "gzip"


@pytest.mark.parametrize("header, expected", [
    ("gzip", "gzip"), ("zstd", "zstd"), ("gzip, zstd", "zstd"), ("GZIP", "gzip"), (" gzip ; q=0.8 , br", "gzip"),
    ("*", "zstd"), ("zstd;q=0, *", "gzip"), ("gzip;q=0, *;q=0.1", "zstd"), ("x-gzip", None),
    ("", None), ("identity", None), ("br", None), ("gzip;q=0", None), ("gzip;q=abc", None), ("gzip;q=", None),
    ("gzip;level=9;q=0", None), (";;,,", None), ("*;q=0, gzip", "gzip"),
])
def test_accept_encoding_is_read_as_the_standard_says(header, expected):
    assert accepted_encoding(header, ["zstd", "gzip"]) == expected


def test_only_a_ready_encoding_is_offered():
    assert accepted_encoding("gzip, zstd", ["gzip"]) == "gzip"
    assert accepted_encoding("gzip, zstd", []) is None


async def test_a_snapshot_is_served_uncompressed_until_its_copies_are_ready(mock_redis, monkeypatch):
    """No request waits for the compression: Caddy compresses the uncompressed body, as it did every one before."""
    gate = threading.Event()
    monkeypatch.setattr(headlines_cache, "_ENCODERS", {"gzip": lambda body: gate.wait(5) and gzip.compress(body)})
    await publish_snapshot(mock_redis)
    cache = HeadlinesCache(mock_redis, [ALL_VIEW])
    snapshot = await cache.get(ALL_VIEW)
    assert snapshot.encoded == {}
    gate.set()
    await cache.compressed()
    assert gzip.decompress(snapshot.encoded["gzip"]).decode() == snapshot.body
    assert (await cache.get(ALL_VIEW)) is snapshot  # Unchanged in Redis: not compressed again


async def test_a_failed_compression_leaves_the_snapshot_served_uncompressed(mock_redis, monkeypatch):
    def broken(body):
        raise OSError("no memory")
    monkeypatch.setattr(headlines_cache, "_ENCODERS", {"zstd": broken, "gzip": gzip.compress})
    await publish_snapshot(mock_redis)
    cache = HeadlinesCache(mock_redis, [ALL_VIEW])
    snapshot = await cache.get(ALL_VIEW)
    await cache.compressed()
    assert list(snapshot.encoded) == ["gzip"]  # The other encoding is still made


async def test_search_index_is_rebuilt_only_when_a_view_changes(mock_redis, monkeypatch):
    views = [ALL_VIEW, get_catalog().regions[0].id]
    await publish_view(mock_redis, ALL_VIEW, "https://a.example/1")
    cache = HeadlinesCache(mock_redis, views)
    first = await cache.search_index(views)
    assert await cache.search_index(views) is first

    await publish_view(mock_redis, views[1], "https://a.example/2")  # A view's first snapshot
    second = await cache.search_index(views)
    assert second is not first and '"https://a.example/2"' in second.body

    monkeypatch.setattr(settings, "LOCAL_CACHE_SECONDS", 0)
    await publish_view(mock_redis, ALL_VIEW, "https://a.example/3")  # A newer snapshot of a view
    third = await cache.search_index(views)
    assert '"https://a.example/3"' in third.body and '"https://a.example/1"' not in third.body
    assert await cache.search_index(views) is third

def test_get_headlines_unknown_topic(client):
    response = client.get("/api/headlines?topic=gossip")
    assert response.status_code == 404
    assert "Unknown topic" in response.json()["detail"]

def test_get_headlines_unknown_region(client):
    response = client.get("/api/headlines?region=atlantis")
    assert response.status_code == 404
    assert "asia" in response.json()["detail"]

def test_get_headlines_before_first_refresh(client):
    """Tests that a 503 with Retry-After is returned until a snapshot exists."""
    response = client.get("/api/headlines")
    assert response.status_code == 503
    assert response.headers["retry-after"] == "10"
    assert "detail" in response.json()

async def test_get_headlines_does_not_hit_redis_per_request(client, mock_redis):
    """Repeated requests within LOCAL_CACHE_SECONDS are served from memory."""
    await publish_snapshot(mock_redis)
    client.get("/api/headlines")

    mock_redis.get = AsyncMock(side_effect=AssertionError("Redis should not be read"))
    for _ in range(5):
        assert client.get("/api/headlines").status_code == 200

async def test_get_headlines_picks_up_new_snapshot(client, mock_redis, monkeypatch):
    """A newly published snapshot is served once the local copy expires."""
    monkeypatch.setattr(settings, "LOCAL_CACHE_SECONDS", 0)
    await publish_snapshot(mock_redis, title="Old")
    assert client.get("/api/headlines").json()["data"][0]["title"] == "Old"

    await publish_snapshot(mock_redis, title="New")
    assert client.get("/api/headlines").json()["data"][0]["title"] == "New"

async def test_get_headlines_serves_last_snapshot_when_redis_down(client, mock_redis, monkeypatch):
    """If Redis fails, the last in-memory snapshot keeps being served."""
    monkeypatch.setattr(settings, "LOCAL_CACHE_SECONDS", 0)
    await publish_snapshot(mock_redis, title="Last good")
    client.get("/api/headlines")

    mock_redis.get = AsyncMock(side_effect=aioredis.ConnectionError("Redis is down"))
    response = client.get("/api/headlines")

    assert response.status_code == 200
    assert response.json()["data"][0]["title"] == "Last good"

# --- Test Rate Limiting ---

async def test_rate_limit_enforced_per_client_ip(client, mock_redis, monkeypatch):
    """Requests beyond API_RATE_LIMIT from one IP get 429; other IPs are unaffected."""
    await publish_snapshot(mock_redis)
    limit = int(settings.API_RATE_LIMIT.split("/")[0])
    statuses = [client.get("/api/headlines", headers={"X-Real-IP": "198.51.100.1"}).status_code for _ in range(limit + 1)]
    assert statuses[:limit] == [200] * limit
    assert statuses[-1] == 429
    assert client.get("/api/headlines", headers={"X-Real-IP": "198.51.100.2"}).status_code == 200


def make_request(headers, client_host="172.18.0.5"):
    scope = {
        "type": "http",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "client": (client_host, 1234),
    }
    return Request(scope)

def test_real_ip_uses_header_set_by_caddy():
    assert get_real_ip(make_request({"X-Real-IP": "203.0.113.7"})) == "203.0.113.7"

def test_real_ip_ignores_cloudflare_header():
    """CF-Connecting-IP is resolved by Caddy, never trusted directly by the app."""
    assert get_real_ip(make_request({"CF-Connecting-IP": "1.2.3.4"})) == "172.18.0.5"

# --- Test Admin Endpoints ---

async def test_clear_cache_admin_success(client, mock_redis):
    """Tests that the admin endpoint requests a refresh without dropping the current snapshot."""
    await publish_snapshot(mock_redis)

    response = client.post("/admin/cache/clear", headers={"X-API-Key": "test-key"})

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "message": "Refresh requested"}
    assert await mock_redis.llen(settings.REFRESH_REQUEST_KEY) == 1
    assert await mock_redis.get(snapshot_key(ALL_VIEW)) is not None

def test_clear_cache_admin_no_key(client):
    """Tests that the admin endpoint fails without an API key."""
    response = client.post("/admin/cache/clear")
    assert response.status_code == 401 # auto_error=True in APIKeyHeader

def test_clear_cache_admin_wrong_key(client):
    """Tests that the admin endpoint fails with an incorrect API key."""
    response = client.post("/admin/cache/clear", headers={"X-API-Key": "wrong-key"})
    assert response.status_code == 403

# --- Test Exception Handling ---

def assert_site_styled_error_page(response, themed=True):
    """The site's own stylesheet and nothing else: no fonts or anything from other sites, under a policy."""
    assert '<link rel="stylesheet" href="/static/retro.css">' in response.text
    assert "https://" not in response.text and "<style" not in response.text
    policy = response.headers["content-security-policy"]
    assert policy.startswith("default-src 'none'; ") and "style-src 'self';" in policy
    if themed:  # The saved theme's script and nothing else, by its nonce
        nonce = re.search(r"script-src 'nonce-([\w-]+)'", policy).group(1)
        assert re.findall(r"<script[^>]*>", response.text) == [f'<script nonce="{nonce}">'] and "showTheme" in response.text
    else:
        assert "<script" not in response.text and "script-src" not in policy
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]

def test_404_error_as_html(client):
    """Tests that a 404 error returns an HTML page for browser clients."""
    response = client.get("/non-existent-page", headers={"Accept": "text/html"})
    assert response.status_code == 404
    assert "text/html" in response.headers['content-type']
    assert "Sorry, the page you are looking for could not be found." in response.text
    assert_site_styled_error_page(response)

def test_404_error_as_json(client):
    """Tests that a 404 error returns a JSON response for API clients."""
    response = client.get("/non-existent-page", headers={"Accept": "application/json"})
    assert response.status_code == 404
    assert "application/json" in response.headers['content-type']
    assert response.json()['detail'] == "Not Found"

def test_500_error_in_endpoint_as_html(client):
    """Tests that an error within an endpoint returns a 500 HTML page."""
    with patch.object(app.state.headlines_cache, "get", side_effect=ValueError("Something broke badly")):
        response = client.get("/api/headlines", headers={"Accept": "text/html"})

    assert response.status_code == 500
    assert "text/html" in response.headers['content-type']
    # Check for text from the templates/500.html template
    assert "An unexpected server error occurred." in response.text
    assert_site_styled_error_page(response)

def test_500_error_in_template_rendering_as_html(client):
    """Tests that a template rendering failure returns the static fallback error page."""
    # Break template rendering both in the route and in the error handler
    crash = ValueError("Template engine crashed")
    with patch("routes.frontend.templates.TemplateResponse", side_effect=crash), \
         patch("middleware.exception.templates.TemplateResponse", side_effect=crash):
        response = client.get("/", headers={"Accept": "text/html"})

    assert response.status_code == 500
    assert "text/html" in response.headers['content-type']
    # Check for text from the static templates/error.html template
    assert "Something went wrong." in response.text
    assert_site_styled_error_page(response, themed=False)

# --- Test Docs Endpoint ---

def test_docs_disabled_by_default(client):
    """Tests that the /docs endpoint is disabled by default."""
    response = client.get("/docs")
    assert response.status_code == 404

async def test_get_headlines_does_not_wait_for_slow_redis(client, mock_redis, monkeypatch):
    """While one request is stuck re-syncing from a hung Redis, others get the current copy at once."""
    await publish_snapshot(mock_redis, title="Current")
    cache = HeadlinesCache(mock_redis, [ALL_VIEW])
    await cache.get(ALL_VIEW)
    monkeypatch.setattr(settings, "LOCAL_CACHE_SECONDS", 0)

    release = asyncio.Event()
    async def hung_get(key):
        await release.wait()
    mock_redis.get = hung_get

    stuck = asyncio.create_task(cache.get(ALL_VIEW))  # Takes the lock and hangs on Redis
    await asyncio.sleep(0)
    snapshot = await asyncio.wait_for(cache.get(ALL_VIEW), timeout=0.5)
    assert '"Current"' in snapshot.body

    release.set()
    await stuck

@pytest.mark.parametrize("country, region", [("IN", "asia"), ("GB", "europe"), ("BR", "americas"), ("T1", "all"), (None, "all")])
def test_page_starts_on_the_visitors_region(client, country, region):
    headers = {"Accept": "text/html", **({"CF-IPCountry": country} if country else {})}
    page = client.get("/", headers=headers).text
    assert json.loads(page.split('<script id="home-data" type="application/json">')[1].split("</script>")[0]) == region


@pytest.mark.parametrize("country, south", [("AU", True), ("AR", True), ("ZA", True), ("ID", True), ("GB", False), ("US", False), ("KE", False), (None, False)])
def test_page_shows_the_moon_as_seen_from_the_visitors_hemisphere(client, country, south):
    headers = {"Accept": "text/html", **({"CF-IPCountry": country} if country else {})}
    page = client.get("/", headers=headers).text
    assert json.loads(page.split('<script id="moon-data" type="application/json">')[1].split("</script>")[0])["south"] == south


@pytest.mark.parametrize("latitude, longitude, position", [
    ("-33.86785", "151.20732", [-33.9, 151.2]),  # Rounded to about 11 km
    ("13.0827", "80.2707", [13.1, 80.3]),
    (None, None, None),  # Cloudflare's location headers off
    ("", "80.27", None), ("north", "80.27", None), ("nan", "80.27", None),
    ("91", "80.27", None), ("13.08", "-180.5", None),
])
def test_page_gets_the_visitors_rough_position_for_the_moons_tilt(client, latitude, longitude, position):
    headers = {"Accept": "text/html", "CF-IPCountry": "AU"}
    if latitude is not None:
        headers.update({"CF-IPLatitude": latitude, "CF-IPLongitude": longitude})
    page = client.get("/", headers=headers).text
    assert json.loads(page.split('<script id="moon-data" type="application/json">')[1].split("</script>")[0]) == {"south": True, "position": position}


@pytest.mark.parametrize("theme, color", [("light", "#f3efe4"), ("dark", "#120f0a")])
def test_page_opens_in_the_default_theme(client, monkeypatch, theme, color):
    monkeypatch.setattr(settings, "DEFAULT_THEME", theme)
    page = client.get("/", headers={"Accept": "text/html"}).text
    assert f'<html lang="en" data-theme="{theme}">' in page
    assert f'<meta name="theme-color" content="{color}">' in page


@pytest.mark.parametrize("theme, color", [("light", "#f3efe4"), ("dark", "#120f0a")])
def test_the_installed_app_opens_in_the_pages_colours(client, monkeypatch, theme, color):
    monkeypatch.setattr(settings, "DEFAULT_THEME", theme)
    manifest = client.get("/manifest.webmanifest").json()
    assert manifest["background_color"] == manifest["theme_color"] == color


@pytest.mark.parametrize("path", ["/", "/help", "/moon"])
def test_the_saved_theme_is_set_before_the_page_is_drawn(client, path):
    """Set by the page's deferred scripts, a dark reader's page opened light for a moment, every time."""
    page = client.get(path, headers={"Accept": "text/html"}).text
    assert page.index('showTheme(localStorage.getItem("retroTheme"))') < page.index('<link rel="stylesheet"')


def test_without_javascript_the_page_leads_to_the_plain_text(client):
    page = client.get("/", headers={"Accept": "text/html"}).text
    assert '<a href="/all.txt">' in re.search(r"<main>.*?<noscript>(.*?)</noscript>", page, re.S).group(1)


@pytest.mark.parametrize("accept", [None, "*/*", "text/html", "text/html,application/json;q=0.9"])
def test_root_serves_the_page_unless_only_json_is_asked_for(client, accept):
    """Crawlers and tools often send */* or no Accept header: they get the page, not the status JSON."""
    response = client.get("/", headers={"Accept": accept} if accept else {})
    assert "text/html" in response.headers["content-type"]
    assert "Accept" in response.headers["vary"].split(", ")


def test_root_json_varies_on_accept(client):
    assert "Accept" in client.get("/", headers={"Accept": "application/json"}).headers["vary"].split(", ")


def test_page_describes_the_site_as_structured_data(client):
    page = client.get("/", headers={"Accept": "text/html"}).text
    data = json.loads(page.split('<script type="application/ld+json">')[1].split("</script>")[0])
    assert data["@type"] == "WebSite" and data["name"] == "news.txt"
    assert data["url"] == "https://testserver/"


def test_robots_txt_allows_search_but_not_ai_training(client):
    response = client.get("/robots.txt")
    assert response.headers["content-type"].startswith("text/plain")
    groups = [group.splitlines() for group in response.text.strip().split("\n\n")]
    assert groups[0] == ["User-agent: *", "Content-Signal: search=yes, ai-train=no", "Allow: /"]
    assert groups[1][-1] == "Disallow: /" and "User-agent: GPTBot" in groups[1] and "User-agent: ClaudeBot" in groups[1]
    assert not any("SearchBot" in line or "-User" in line for line in groups[1])  # AI search readers stay allowed
    assert groups[2] == ["Sitemap: https://testserver/sitemap.xml"]


def test_sitemap_lists_the_page(client):
    response = client.get("/sitemap.xml")
    assert response.headers["content-type"].startswith("application/xml")
    assert "<loc>https://testserver/</loc>" in response.text


def test_the_site_is_named_by_its_config(client, monkeypatch):
    monkeypatch.setattr(site_config, "_site", Site(name="local.txt", description="News of our town.",
                                                   prompts=Prompts(summary="s", same_story="t", same_story_articles="t (articles)", subject="u")))
    page = client.get("/", headers={"Accept": "text/html"}).text
    assert "<title>local.txt</title>" in page and "LOCAL.TXT" in page and "News of our town." in page
    manifest = client.get("/manifest.webmanifest")
    assert manifest.headers["content-type"] == "application/manifest+json"
    assert manifest.json()["name"] == "local.txt" and manifest.json()["description"] == "News of our town."


def test_page_and_help_link_to_the_heatmap(client):
    assert re.search(r'<a href="/heatmap/"[^>]*>heatmap</a>', client.get("/").text)
    assert 'href="/heatmap/"' in client.get("/help").text


def test_the_heatmap_page_asks_caddy_only_for_what_it_serves_under_heatmap():
    caddy = Path(__file__).parents[2] / "caddy"
    caddyfile = (caddy / "Caddyfile").read_text()
    assert "@heatmap path /heatmap/*" in caddyfile and "@heatmap_data path /heatmap/heatmap.json /heatmap/stories.json" in caddyfile
    served = {"heatmap.json", "stories.json"} | {f.name for f in (caddy / "static" / "heatmap").iterdir()}
    page = (caddy / "static" / "heatmap" / "index.html").read_text() + (caddy / "static" / "heatmap" / "heatmap.js").read_text()
    asked = set(re.findall(r'"/heatmap/([^"]+)"', page))
    assert asked >= {"heatmap.css", "heatmap.js", "heatmap.json", "stories.json", "map.json"} and asked <= served
    assert "/stats" not in page


def test_an_unexpected_error_tells_api_clients_nothing_about_the_server():
    request = Request({"type": "http", "method": "GET", "path": "/api/headlines", "query_string": b"x=1",
                       "headers": [(b"accept", b"application/json")], "server": ("testserver", 80), "scheme": "http"})
    response = SmartExceptionMiddleware._build_error_response(request, RuntimeError("database password is hunter2"))
    assert response.status_code == 500
    assert json.loads(response.body) == {"error": "Internal Server Error"}


def test_site_icons_and_the_admin_route_are_rate_limited():
    assert {"routes.site_icons.site_icon", "routes.admin.clear_cache"} <= set(limiter._route_limits)


def _moon_data(html):
    return json.loads(html.split('<script id="moon-data" type="application/json">')[1].split("</script>")[0])


def test_moon_page_is_served(client):
    """The moon page: the news page's look, a way back, and the moon data the header gets."""
    response = client.get("/moon", headers={"Accept": "text/html"})
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "NEWS.TXT / moon" in response.text
    assert re.search(r"<title>[^<]+ / moon</title>", response.text)
    assert re.search(r'<a id="back" href="/"', response.text)
    assert set(_moon_data(response.text)) == {"south", "position"}


def test_moon_page_has_the_content_security_policy(client):
    response = client.get("/moon", headers={"Accept": "text/html"})
    csp = response.headers["content-security-policy"]
    nonce = csp.split("script-src 'nonce-")[1].split("'")[0]
    assert re.search(rf'<link rel="stylesheet" href="/static/retro\.css\?v=\w+" nonce="{nonce}">', response.text)
    for name in ("sky", "moonart", "earth", "moon"):
        assert re.search(rf'<script src="/static/{name}\.js\?v=\w+" nonce="{nonce}" defer></script>', response.text)
    assert "<style" not in response.text and "<script>" not in response.text and "style=" not in response.text
    assert "unsafe-inline" not in csp and "frame-ancestors 'none'" in csp


def test_moon_page_answers_head(client):
    assert client.head("/moon").status_code == 200


def test_moon_page_passes_the_visitors_position(client):
    response = client.get("/moon", headers={"Accept": "text/html", "cf-ipcountry": "AU", "cf-iplatitude": "-33.87", "cf-iplongitude": "151.21"})
    assert _moon_data(response.text) == {"south": True, "position": [-33.9, 151.2]}


def test_the_header_moon_leads_to_the_moon_page(client):
    html = client.get("/", headers={"Accept": "text/html"}).text
    assert re.search(r'<a [^>]*id="moon"[^>]*href="/moon"|<a [^>]*href="/moon"[^>]*id="moon"', html)


def test_moon_page_lists_the_phase_names_itself(client):
    """Written in the page, not added by its script, so the list doesn't push the page down when the script runs."""
    html = client.get("/moon", headers={"Accept": "text/html"}).text
    names = re.findall(r"<li>([a-z ]+)</li>", html.split('<ol id="phase-names">')[1].split("</ol>")[0])
    assert names == ["new moon", "waxing crescent", "first quarter", "waxing gibbous", "full moon", "waning gibbous",
                     "last quarter", "waning crescent"]


# --- The help page: how to use the site ---

def test_help_page_is_served_with_a_way_back(client):
    response = client.get("/help", headers={"Accept": "text/html"})
    assert response.status_code == 200 and "text/html" in response.headers["content-type"]
    assert "NEWS.TXT / help" in response.text and re.search(r"<title>[^<]+ / help</title>", response.text)
    assert re.search(r'<a id="back" href="/"', response.text)


def test_help_page_names_every_tab_and_key_from_the_config(client):
    from catalog import get_catalog
    text = client.get("/help", headers={"Accept": "text/html"}).text
    catalog = get_catalog()
    for tab in catalog.view_ids + [t.id for t in catalog.topics]:
        assert f"<b>{tab}</b>" in text
    for key in ("1", "t", "/", "s", "r", "d", "a", "Esc"):
        assert f'<span class="key">{key}</span>' in text
    assert "curl https://testserver/all.txt" in text  # The site's own address


def test_help_page_has_the_content_security_policy(client):
    response = client.get("/help", headers={"Accept": "text/html"})
    csp = response.headers["content-security-policy"]
    nonce = csp.split("script-src 'nonce-")[1].split("'")[0]
    assert re.search(rf'<link rel="stylesheet" href="/static/retro\.css\?v=\w+" nonce="{nonce}">', response.text)
    assert "<script>" not in response.text and f'<script nonce="{nonce}">' in response.text
    assert "<style" not in response.text and "style=" not in response.text and "unsafe-inline" not in csp


def test_help_page_answers_head(client):
    assert client.head("/help").status_code == 200


def test_the_page_links_to_help(client):
    assert re.search(r'<a href="/help"[^>]*>help</a>', client.get("/", headers={"Accept": "text/html"}).text)


def test_the_api_schema_is_only_served_with_its_docs(client):
    assert client.get("/openapi.json").status_code == 404


@pytest.mark.parametrize("address, counted_as", [
    ("203.0.113.7", "203.0.113.7"),
    ("2001:db8:1:2:aaaa::1", "2001:db8:1:2::/64"),  # A connection has at least a /64 of its own
    ("2001:db8:1:2:bbbb::9", "2001:db8:1:2::/64"),
    ("::ffff:203.0.113.7", "::ffff:203.0.113.7"),
    ("not an address", "not an address"),
])
def test_request_limits_count_an_ipv6_connection_once(address, counted_as):
    assert get_real_ip(Request({"type": "http", "headers": [(b"x-real-ip", address.encode())]})) == counted_as


async def test_snapshots_are_compressed_one_at_a_time(mock_redis, monkeypatch):
    running, most = [], []

    def slow(body):
        running.append(1)
        most.append(len(running))
        time.sleep(0.01)
        running.pop()
        return b"x"
    monkeypatch.setattr(headlines_cache, "_ENCODERS", {"gzip": slow})
    cache = headlines_cache.HeadlinesCache(mock_redis, ["a", "b", "c", "d"])
    for view in "abcd":
        await mock_redis.set(headlines_cache.snapshot_key(view), json.dumps({"fetched_at": 1, "expires_at": 2, "view": view}))
    await cache.warm()
    await cache.compressed()
    assert len(most) == 4 and max(most) == 1
