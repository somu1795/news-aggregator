"""
Requests sent as Chrome sends them, down to the connection: its TLS handshake and HTTP/2
settings (curl_cffi, impersonating Chrome). Headers alone don't make a browser: a server can
tell Python's TLS and HTTP/2 from Chrome's before it reads one. Google refused our link and
feed requests about twice an hour with Chrome's headers (Dec 2026).

An httpx transport, mounted for Google's host only (safe_fetch.public_client `as_chrome`):
the client still sets the headers, keeps the cookies and follows redirects, so a hop to a
publisher goes through the public-only transport like any other request.
"""

import httpx
from curl_cffi.requests import AsyncSession
from curl_cffi.requests.errors import RequestsError

# Set by curl for the connection it makes, as Chrome would: the client's would be wrong or duplicated
_CURLS_OWN = {"host", "connection", "accept-encoding", "content-length", "transfer-encoding", "keep-alive"}
# curl has already decoded the body
_DECODED = {"content-encoding", "content-length", "transfer-encoding"}


class ChromeTransport(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        self._session = None  # Made in the event loop that uses it

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self._session is None:
            # discard_cookies: the client's cookie jar is the only one, sent in its Cookie header
            self._session = AsyncSession(impersonate="chrome", discard_cookies=True)
        timeout = request.extensions.get("timeout", {}).get("read")
        try:
            answer = await self._session.request(
                request.method, str(request.url),
                headers=[(k, v) for k, v in request.headers.multi_items() if k.lower() not in _CURLS_OWN],
                data=await request.aread() or None, allow_redirects=False, timeout=timeout,
            )
        except RequestsError as e:
            raise httpx.TransportError(str(e), request=request) from e
        return httpx.Response(
            answer.status_code, request=request, content=answer.content,
            headers=[(k, v) for k, v in answer.headers.multi_items() if k.lower() not in _DECODED],
        )

    async def aclose(self) -> None:
        if self._session is not None:
            await self._session.close()
