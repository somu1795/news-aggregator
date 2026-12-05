"""Requests to Google sent as Chrome sends them (services/chrome_transport.py), against a local server."""
import gzip
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from services.chrome_transport import ChromeTransport
from services.safe_fetch import public_client


class _Handler(BaseHTTPRequestHandler):
    seen = []

    def do_GET(self):
        _Handler.seen.append(self.headers)  # Names as sent: Chrome's are lower case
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


def test_only_the_named_hosts_are_asked_as_chrome():
    client = public_client(as_chrome=["news.google.com"])
    assert isinstance(client._transport_for_url(httpx.URL("https://news.google.com/rss/articles/x")), ChromeTransport)
    assert not isinstance(client._transport_for_url(httpx.URL("https://publisher.example/a")), ChromeTransport)
