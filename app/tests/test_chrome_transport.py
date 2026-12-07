"""Requests to Google sent as Chrome sends them (services/chrome_transport.py), against a local server."""
import gzip
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from services import google
from services.chrome_transport import CHROME, ChromeTransport
from services.safe_fetch import public_client


class _Handler(BaseHTTPRequestHandler):
    seen = []
    paths = []

    def do_GET(self):
        _Handler.seen.append(self.headers)
        _Handler.paths.append(self.path)  # Names as sent: Chrome's are lower case
        if self.path == "/moved":
            self.send_response(302)
            self.send_header("Location", "/page")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = gzip.compress(b"<html>hello</html>")
        self.send_response(200)
        self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Set-Cookie", "NID=abc; Path=/")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers["Content-Length"])
        _Handler.seen.append({**dict(self.headers), "body": self.rfile.read(length).decode()})
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    _Handler.seen = []
    _Handler.paths = []
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()


async def test_an_answer_comes_back_decoded_once_and_its_cookies_go_to_the_client(server):
    async with httpx.AsyncClient(transport=ChromeTransport()) as client:
        response = await client.get(f"{server}/page", headers={"user-agent": "Ours/1.0"})
        assert response.status_code == 200 and response.text == "<html>hello</html>"
        assert client.cookies.get("NID") == "abc"
        await client.get(f"{server}/page")
    assert _Handler.seen[0]["user-agent"] == "Ours/1.0"  # Our headers win over the impersonated ones
    assert _Handler.seen[1].get_all("cookie") == ["NID=abc"]  # Sent once, by the client: the session keeps none of its own


async def test_each_connection_is_its_own_visitor_with_its_own_cookies(server):
    """One visitor's cookies through four addresses, home and datacentre, every few seconds: no person does that (Dec 2026)."""
    first, second = google.Route(), google.Route()
    async with httpx.AsyncClient(transport=ChromeTransport()) as client:
        client.cookies.set("NID", "the-clients")
        await client.get(f"{server}/page", extensions=first.extensions)  # Google sets NID=abc
        assert first.cookies.get("NID") == "abc" and client.cookies.get("NID") == "the-clients"
        await client.get(f"{server}/page", extensions=second.extensions)
        await client.get(f"{server}/page", extensions=first.extensions)
    assert _Handler.seen[0].get_all("cookie") is None  # Not the client's
    assert _Handler.seen[1].get_all("cookie") is None  # Nor the first connection's
    assert _Handler.seen[2].get_all("cookie") == ["NID=abc"]  # Its own, which Google gave it on its first answer
    assert len(list(first.cookies.jar)) == 1


async def test_the_chrome_imitated_is_the_one_googles_headers_name():
    """A user agent naming one Chrome over another Chrome's handshake is a bot's tell (Dec 2026)."""
    assert f"Chrome/{CHROME}.0.0.0 " in google.PAGE_HEADERS["user-agent"]
    assert f'"Google Chrome";v="{CHROME}"' in google.PAGE_HEADERS["sec-ch-ua"]
    assert google.batch_headers("https://news.google.com/x")["user-agent"] == google.PAGE_HEADERS["user-agent"]
    transport = ChromeTransport()
    assert transport.impersonate == f"chrome{CHROME}"


async def test_only_the_clients_headers_go_out_in_chromes_order(server):
    """curl's own (another Chrome version's hints, cache-control) contradicted ours (Dec 2026)."""
    async with httpx.AsyncClient(transport=ChromeTransport()) as client:
        await client.get(f"{server}/page", headers={"accept-language": "en-US,en;q=0.9", "user-agent": "Ours/1.0",
                                                    "sec-ch-ua": '"Google Chrome";v="158"', "priority": "u=0, i"})
    names = [name.lower() for name in _Handler.seen[0].keys()
             if name.lower() not in ("host", "upgrade", "http2-settings", "connection")]  # curl's, for plain HTTP/2
    # The priority header is curl's to send, with Chrome's HTTP/2 priorities
    assert names == ["sec-ch-ua", "user-agent", "accept", "accept-encoding", "accept-language"]


async def test_redirects_are_left_to_the_client(server):
    """So a hop to a publisher goes through the client's public-only transport, not this one."""
    async with httpx.AsyncClient(transport=ChromeTransport()) as client:
        response = await client.get(f"{server}/moved")
        assert response.status_code == 302 and response.headers["location"] == "/page"
        followed = await client.get(f"{server}/moved", follow_redirects=True)
    assert followed.status_code == 200 and str(followed.url) == f"{server}/page"


async def test_a_form_is_posted_as_given(server):
    async with httpx.AsyncClient(transport=ChromeTransport()) as client:
        response = await client.post(f"{server}/batch", data={"f.req": "[1]"})
    assert response.text == "ok" and _Handler.seen[0]["body"] == "f.req=%5B1%5D"


async def test_a_failed_connection_is_httpxs_error():
    async with httpx.AsyncClient(transport=ChromeTransport()) as client:
        with pytest.raises(httpx.TransportError):
            await client.get("http://127.0.0.1:9/")


class _Route:
    """What a request's "route" extension holds (services/google.py's Route): its proxy, told when it fails; its cookies."""
    def __init__(self, proxy):
        self.proxy = proxy
        self.cookies = httpx.Cookies()
        self.failures = 0

    def failed(self):
        self.failures += 1


async def test_a_request_goes_through_its_routes_proxy(server):
    """Google asked through another internet connection's proxy (GOOGLE_ROUTES): here the local server plays the proxy."""
    async with httpx.AsyncClient(transport=ChromeTransport()) as client:
        response = await client.get("http://upstream.example/page", extensions={"route": _Route(server)})
    assert response.status_code == 200 and _Handler.paths == ["http://upstream.example/page"]


async def test_a_route_that_cannot_connect_is_told():
    route = _Route("http://127.0.0.1:9")
    async with httpx.AsyncClient(transport=ChromeTransport()) as client:
        with pytest.raises(httpx.TransportError):
            await client.get("http://upstream.example/page", extensions={"route": route})
    assert route.failures == 1


def test_only_the_named_hosts_are_asked_as_chrome():
    client = public_client(as_chrome=["news.google.com"])
    assert isinstance(client._transport_for_url(httpx.URL("https://news.google.com/rss/articles/x")), ChromeTransport)
    assert not isinstance(client._transport_for_url(httpx.URL("https://publisher.example/a")), ChromeTransport)
