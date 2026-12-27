"""
Smart exception handling middleware (pure ASGI implementation).

Renders HTML error pages for browser clients and JSON responses for API clients.
Includes a fallback to a static error page if template rendering itself fails.

Uses the pure ASGI interface instead of BaseHTTPMiddleware to avoid:
  - Full request body buffering
  - Broken streaming responses
  - Background task interference
"""

import secrets

import structlog
from fastapi import Request
from fastapi.exception_handlers import http_exception_handler as default_http_exception_handler
from fastapi.responses import JSONResponse, FileResponse
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

from config import settings
from site_config import get_site

logger = structlog.get_logger(__name__)

templates = Jinja2Templates(directory="templates")

# Error pages use the page's stylesheet (static/retro.css), the script that sets the saved theme (`script`: its nonce;
# templates/theme.html) and nothing else
_CSP = "default-src 'none'; {script}style-src 'self'; img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"


class SmartExceptionMiddleware:
    """Pure ASGI middleware for content-negotiated error handling."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        response_started = False

        async def send_wrapper(message: dict) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception as exc:
            if response_started:
                # Headers already sent — we cannot replace the response.
                # Re-raise so Uvicorn logs the error and closes the connection.
                raise

            logger.error("Unhandled exception", error=str(exc), exc_info=True)
            response = self._build_error_response(Request(scope), exc)
            await response(scope, receive, send)

    @staticmethod
    async def http_exception_handler(request: Request, exc: HTTPException) -> Response:
        """
        Handles HTTPExceptions (including routing 404s, which never reach the
        middleware): HTML error pages for browsers, FastAPI's standard
        {"detail": ...} JSON (with any headers, e.g. Retry-After) for API clients.
        """
        if "text/html" in request.headers.get("accept", "").lower():
            return SmartExceptionMiddleware._build_error_response(request, exc)
        return await default_http_exception_handler(request, exc)

    @staticmethod
    def _build_error_response(request: Request, exc: Exception) -> Response:
        """Build the appropriate error response based on the Accept header."""
        status_code = 500
        detail = "Internal Server Error"
        if isinstance(exc, HTTPException):
            status_code = exc.status_code
            detail = exc.detail

        accept_header = request.headers.get("accept", "").lower()
        if "text/html" in accept_header:
            try:
                # Try to render the rich error template first
                template_name = "404.html" if status_code == 404 else "500.html"
                nonce = secrets.token_urlsafe(16)
                response = templates.TemplateResponse(
                    request,
                    template_name,
                    {"detail": detail, "site": get_site(), "default_theme": settings.DEFAULT_THEME, "csp_nonce": nonce},
                    status_code=status_code,
                )
                response.headers["Content-Security-Policy"] = _CSP.format(script=f"script-src 'nonce-{nonce}'; ")
                return response
            except Exception as template_exc:
                # If templating fails, serve the static error page
                logger.error("Template rendering failed", template=template_name, error=str(template_exc))
                return FileResponse("templates/error.html", status_code=500, headers={"Content-Security-Policy": _CSP.format(script="")})

        # Fallback for non-HTML clients (APIs)
        return JSONResponse(
            status_code=status_code,
            content={"error": detail},
        )
