"""
Requests sent as Chrome sends them, down to the connection: its TLS handshake and HTTP/2
settings (curl_cffi, impersonating Chrome). Headers alone don't make a browser: a server can
tell Python's TLS and HTTP/2 from Chrome's before it reads one. Google refused our link and
feed requests about twice an hour with Chrome's headers (Dec 2026).

An httpx transport, mounted for Google's host only (safe_fetch.public_client `as_chrome`): the
client still sets the headers (services/google.py, all of them: curl adds none of its own, whose
Chrome version differed from ours), keeps the cookies, decodes the answer and follows redirects,
so a hop to a publisher goes through the public-only transport like any other request. The
headers go out in Chrome's order. A request's "route" extension (services/google.py's Route), if any,
names the proxy it goes through, is told when the connection fails, and has its own cookies: each
connection (each address) is its own visitor to Google, the client's cookies neither sent nor given
Google's there.
"""

import httpx
from curl_cffi.requests import AsyncSession
from curl_cffi.requests.errors import RequestsError

# The Chrome imitated, newest curl_cffi has (0.17: 152): Google's headers name it (services/google.py)
CHROME = "152"

# Set by curl for the connection it makes: the client's would be wrong or duplicated
_CURLS_OWN = {"host", "connection", "content-length", "transfer-encoding", "keep-alive"}
# Chrome's order (a page, and a page's own request); others go after the cookie, as its conditional headers do
_CHROME_ORDER = ["sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform", "upgrade-insecure-requests", "x-same-domain",
                 "user-agent", "content-type", "accept", "origin", "sec-fetch-site", "sec-fetch-mode", "sec-fetch-user",
                 "sec-fetch-dest", "referer", "accept-encoding", "accept-language", "cookie"]
_LAST = "priority"


def _in_chromes_order(headers: httpx.Headers) -> list:
    def place(name: str) -> int:
        if name == _LAST:
            return len(_CHROME_ORDER) + 1
        return _CHROME_ORDER.index(name) if name in _CHROME_ORDER else len(_CHROME_ORDER)
    named = [(k.lower(), v) for k, v in headers.multi_items() if k.lower() not in _CURLS_OWN]
    return sorted(named, key=lambda header: place(header[0]))  # Stable: equals keep the client's order


class ChromeTransport(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        self._session = None  # Made in the event loop that uses it
        self.impersonate = f"chrome{CHROME}"

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self._session is None:
            # discard_cookies: the client's cookie jar is the only one, sent in its Cookie header
            self._session = AsyncSession(impersonate=self.impersonate, default_headers=False, discard_cookies=True)
        timeout = request.extensions.get("timeout", {}).get("read")
        route = request.extensions.get("route")
        if route:  # Its own cookies, not the client's
            request.headers.pop("cookie", None)
            route.cookies.set_cookie_header(request)
        try:
            answer = await self._session.request(
                request.method, str(request.url), headers=_in_chromes_order(request.headers),
                data=await request.aread() or None, allow_redirects=False, timeout=timeout,
                accept_encoding=None,  # The client's accept-encoding, in its place; the client decodes the answer
                proxy=route.proxy if route else None,
            )
        except RequestsError as e:
            if route:
                route.failed()
            raise httpx.TransportError(str(e), request=request) from e
        headers = [(k, v) for k, v in answer.headers.multi_items() if k.lower() != "transfer-encoding"]
        if route:  # Kept by the connection, not given to the client
            route.cookies.extract_cookies(httpx.Response(answer.status_code, request=request, headers=headers))
            headers = [(k, v) for k, v in headers if k.lower() != "set-cookie"]
        return httpx.Response(answer.status_code, request=request, content=answer.content, headers=headers)

    async def aclose(self) -> None:
        if self._session is not None:
            await self._session.close()
