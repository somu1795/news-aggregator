"""
Tests for website icons: caching them per domain, and serving them from our domain.
"""

import base64
import io
import json
import os
import subprocess
import sys
import time

import httpx
import pytest
import respx
from PIL import Image, ImageDraw

import services.safe_fetch as safe_fetch
from config import settings
from services import site_icons
from services.pixel_icons import picture_size, pixel_art, pixelate
from services.site_icons import cache_icons, icon_host, icon_key

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII=")


def source(host):
    return settings.ICON_SOURCE_URL.format(host=host)


def test_icon_host():
    assert icon_host("https://www.bbc.co.uk/news/1") == "bbc.co.uk"
    assert icon_host("https://news.ycombinator.com/item?id=1") == "news.ycombinator.com"
    assert icon_host("not a url") is None


@respx.mock
async def test_caches_each_domain_once_and_marks_missing_ones(mock_redis):
    good = respx.get(source("bbc.co.uk")).mock(return_value=httpx.Response(200, content=picture(16), headers={"content-type": "image/png"}))
    respx.get(source("unknown.example")).mock(return_value=httpx.Response(404, content=PNG, headers={"content-type": "image/png"}))
    links = ["https://www.bbc.co.uk/a", "https://bbc.co.uk/b", "https://unknown.example/c"]

    async with httpx.AsyncClient() as client:
        assert await cache_icons(client, mock_redis, links) == 1
        assert await cache_icons(client, mock_redis, links) == 0  # Both are known now: no new requests

    assert good.call_count == 1
    assert json.loads(await mock_redis.get(icon_key("bbc.co.uk")))["type"] == "image/png"
    assert await mock_redis.get(icon_key("unknown.example")) == ""
    assert 0 < await mock_redis.ttl(icon_key("unknown.example")) <= settings.ICON_FAILED_TTL_SECONDS


async def test_serves_cached_icons_only(client, mock_redis):
    await mock_redis.set(icon_key("bbc.co.uk"), json.dumps({"type": "image/png", "data": base64.b64encode(PNG).decode()}))
    response = client.get("/site-icon/bbc.co.uk")
    assert response.status_code == 200 and response.content == PNG
    assert response.headers["content-type"] == "image/png" and "max-age=604800" in response.headers["cache-control"]
    missing = client.get("/site-icon/other.example")
    assert missing.status_code == 404 and missing.headers["cache-control"] == "public, max-age=300"
    assert client.get("/site-icon/..%2Fetc").status_code == 404


async def test_icons_opened_directly_cannot_run_anything(client, mock_redis):
    """A publisher's SVG icon could carry a script; opened as a page on our domain, nothing in it may run."""
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
    await mock_redis.set(icon_key("svg.example"), json.dumps({"type": "image/svg+xml", "data": base64.b64encode(svg).decode()}))
    response = client.get("/site-icon/svg.example")
    assert response.status_code == 200 and response.headers["content-type"] == "image/svg+xml"
    assert response.headers["content-security-policy"] == "default-src 'none'; sandbox"


@pytest.fixture
def fake_dns(monkeypatch):
    """Every host is public."""
    async def resolve(host, port):
        return ["93.184.216.34"]
    monkeypatch.setattr(safe_fetch, "_resolve", resolve)


def picture(size, fill=(200, 30, 30, 255), bar=(255, 255, 255, 255), mode="RGBA"):
    """A PNG: a filled square with a bar across its middle."""
    im = Image.new(mode, (size, size), fill)
    ImageDraw.Draw(im).rectangle((size // 4, size * 3 // 8, size * 3 // 4, size * 5 // 8), fill=bar)
    out = io.BytesIO()
    im.save(out, "PNG")
    return out.getvalue()


@respx.mock
async def test_a_site_missing_at_the_icon_service_gets_its_own_icon_as_pixel_art(mock_redis, fake_dns):
    respx.get(source("pub.example")).mock(return_value=httpx.Response(404))
    respx.get("https://pub.example/").mock(return_value=httpx.Response(200, html=(
        '<html><head><link rel="mask-icon" href="/mask.svg"><link rel="apple-touch-icon" sizes="180x180" '
        'href="/touch.png"><link rel="icon" href="data:,"></head></html>')))
    respx.get("https://pub.example/touch.png").mock(return_value=httpx.Response(200, content=picture(180)))
    respx.get("https://pub.example/favicon.ico").mock(return_value=httpx.Response(404))
    google = respx.get(url__startswith="https://www.google.com/s2/favicons").mock(return_value=httpx.Response(200, content=picture(64)))

    async with httpx.AsyncClient() as client:
        assert await cache_icons(client, mock_redis, ["https://pub.example/story"]) == 1

    icon = json.loads(await mock_redis.get(icon_key("pub.example")))
    svg = base64.b64decode(icon["data"])
    assert icon["type"] == "image/svg+xml" and icon["via"] == "own"
    assert svg.startswith(b"<svg") and b"#c81e1e" in svg and b"#ffffff" in svg  # Its red and white
    assert google.call_count == 0  # Its own was big enough
    assert 0 < await mock_redis.ttl(icon_key("pub.example")) <= settings.ICON_TTL_SECONDS


@respx.mock
async def test_googles_copy_is_used_when_the_site_blocks_us(mock_redis, fake_dns):
    respx.get(source("blocked.example")).mock(return_value=httpx.Response(404))
    respx.get(url__startswith="https://blocked.example/").mock(return_value=httpx.Response(403))
    respx.get(url__startswith="https://www.blocked.example/").mock(return_value=httpx.Response(403))
    respx.get(settings.ICON_FALLBACK_URL.format(host="blocked.example")).mock(return_value=httpx.Response(200, content=picture(64)))
    respx.get(source("nothing.example")).mock(return_value=httpx.Response(404))
    respx.get(url__startswith="https://nothing.example/").mock(return_value=httpx.Response(404))
    respx.get(url__startswith="https://www.nothing.example/").mock(return_value=httpx.Response(404))
    respx.get(settings.ICON_FALLBACK_URL.format(host="nothing.example")).mock(return_value=httpx.Response(404))

    async with httpx.AsyncClient() as client:
        assert await cache_icons(client, mock_redis, ["https://blocked.example/a", "https://nothing.example/b"]) == 1

    assert json.loads(await mock_redis.get(icon_key("blocked.example")))["via"] == "google"
    assert await mock_redis.get(icon_key("nothing.example")) == ""  # No icon anywhere: none, retried after a day


@respx.mock
async def test_a_blank_icon_at_the_service_gives_way_to_the_sites_own(mock_redis, fake_dns):
    """Times of India's there was 16x16 clear pixels: a gap before its headlines. White alone shows nothing on the page either."""
    clear, white = (0, 0, 0, 0), (255, 255, 255, 255)
    respx.get(source("clear.example")).mock(return_value=httpx.Response(
        200, content=picture(16, fill=clear, bar=clear), headers={"content-type": "image/png"}))
    respx.get("https://clear.example/").mock(return_value=httpx.Response(200, html="<html><head></head></html>"))
    respx.get("https://clear.example/favicon.ico").mock(return_value=httpx.Response(200, content=picture(64)))
    respx.get(source("white.example")).mock(return_value=httpx.Response(
        200, content=picture(48, fill=clear, bar=white), headers={"content-type": "image/png"}))
    respx.get("https://white.example/").mock(return_value=httpx.Response(200, html="<html><head></head></html>"))
    respx.get("https://white.example/favicon.ico").mock(return_value=httpx.Response(200, content=picture(64, fill=clear, bar=white)))
    respx.get(settings.ICON_FALLBACK_URL.format(host="white.example")).mock(return_value=httpx.Response(404))
    respx.get(source("plain.example")).mock(return_value=httpx.Response(200, content=picture(16), headers={"content-type": "image/png"}))

    async with httpx.AsyncClient() as client:
        assert await cache_icons(client, mock_redis, [f"https://{name}.example/a" for name in ("clear", "white", "plain")]) == 2

    assert json.loads(await mock_redis.get(icon_key("clear.example")))["via"] == "own"
    assert await mock_redis.get(icon_key("white.example")) == ""  # Nothing better anywhere: no icon
    assert json.loads(await mock_redis.get(icon_key("plain.example")))["via"] == "service"


async def test_a_picture_we_cannot_read_is_left_to_the_browser():
    """Too large for us to redraw, or in a format we don't read: not known to be blank."""
    assert not await site_icons._is_blank(picture(3000, mode="RGB"))
    assert not await site_icons._is_blank(b"not a picture")


def test_thin_lines_survive_and_only_raster_pictures_are_read():
    im = Image.new("RGBA", (192, 192), (0, 0, 0, 0))
    ImageDraw.Draw(im).ellipse((0, 0, 191, 191), outline=(20, 20, 120, 255), width=3)  # A thin ring
    out = io.BytesIO()
    im.save(out, "PNG")
    pixels = pixelate(out.getvalue())
    assert pixels and set(pixels.values()) == {(20, 20, 120)}
    assert {(0, 8), (15, 8), (8, 0), (8, 15)} <= set(pixels)  # The ring is unbroken at its four sides
    assert (8, 8) not in pixels  # And it's still a ring

    assert pixel_art(b'<svg xmlns="http://www.w3.org/2000/svg"/>') is None  # SVG icons aren't decoded
    assert pixel_art(b"not a picture") is None
    assert pixel_art(picture(3000, mode="RGB")) is None  # Too many pixels, however small the file
    assert picture_size(picture(3000, mode="RGB")) == 0 and picture_size(picture(180)) == 180  # So it's never picked


def test_neither_the_api_nor_the_refresher_loads_the_image_library():
    """Only the separate drawing process does: an image library problem can't stop the site or its refresh."""
    env = {**os.environ, "ALLOWED_HOSTS": "testserver", "REDIS_URL": "memory://"}
    check = "import sys, main, refresher; assert 'PIL' not in sys.modules, 'Pillow was imported'"
    result = subprocess.run([sys.executable, "-c", check], cwd=os.path.dirname(os.path.dirname(__file__)),
                            env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr[-500:]


@pytest.mark.parametrize("command", [
    "import os, signal; os.kill(os.getpid(), signal.SIGKILL)",  # The image library crashes (no core dump: not SIGABRT)
    "import time; time.sleep(60)",  # Or hangs
    "x = bytearray(1 << 30)",  # Or wants far too much memory
])
async def test_a_picture_that_breaks_the_drawing_process_costs_only_its_icon(monkeypatch, command):
    monkeypatch.setattr(site_icons, "DRAW_COMMAND", [sys.executable, "-c",
                                                     "import resource; resource.setrlimit(resource.RLIMIT_AS, (256 << 20,) * 2); " + command])
    monkeypatch.setattr(site_icons, "DRAW_TIMEOUT", 0.3)
    started = time.monotonic()
    assert await site_icons._draw([picture(64)]) == (0, None)
    assert time.monotonic() - started < 5  # A hung process is killed at the timeout


async def test_the_drawing_process_redraws_the_largest_usable_picture():
    size, svg = await site_icons._draw([picture(32), picture(3000, mode="RGB"), b"junk", picture(180)])
    assert size == 180 and svg.startswith(b"<svg") and b"#c81e1e" in svg  # 3000 px is over the limit: skipped


async def test_the_drawing_process_gets_no_secrets(monkeypatch):
    monkeypatch.setenv("REDIS_URL", "redis://:secret@redis")
    show = "import os, sys; sys.stdin.buffer.read(); print(1); print('<svg' + repr(sorted(os.environ)))"
    monkeypatch.setattr(site_icons, "DRAW_COMMAND", [sys.executable, "-c", show])
    size, svg = await site_icons._draw([b"x"])
    assert size == 1 and b"REDIS_URL" not in svg
