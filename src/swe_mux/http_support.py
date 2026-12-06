"""Transport primitives any module that touches an HTTP response may use.

Separate from `routes/support.py`, which resolves a request to the Project or
session it names: these four know nothing about swe-mux's domains, and modules
below the route layer (`preview_transport`) need them too. A module there
reaching up into `routes/` would invert the dependency direction the package
boundary exists to state.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
from typing import Any

from aiohttp import web

from .network_usage import (
    compact_json_response,
)
from .ui_messages import UI_LOCALE, localize_payload

log = logging.getLogger(__name__)

#: Response (and accepted request) header carrying the per-request correlation
#: id. The hyphenated spelling is the one proxies, browser devtools and log
#: aggregators already know.
REQUEST_ID_HEADER = "X-Request-ID"
#: Where `correlation_middleware` parks the same id on the request, for a
#: handler that wants to put it in a response body or hand it to a service.
#: A typed `web.RequestKey` for the same reason `app_keys.py` uses `web.AppKey`:
#: aiohttp warns on bare string keys, and request-scoped state has exactly one
#: writer here, so the key belongs beside the header it mirrors.
REQUEST_ID_KEY: web.RequestKey[str] = web.RequestKey("request_id")
#: aiohttp's default access format plus the correlation id, so a line in
#: `access.log` can be joined to the lines it caused in `daemon.log`. `%{…}o`
#: reads a *response* header, which is where `correlation_middleware` stamps it.
ACCESS_LOG_FORMAT = (
    f'%a %t "%r" %s %b "%{{Referer}}i" "%{{User-Agent}}i" request_id=%{{{REQUEST_ID_HEADER}}}o'
)


def request_id(request: web.Request) -> str:
    """This request's correlation id, or empty outside the middleware chain."""
    value = request.get(REQUEST_ID_KEY, "")
    return value if isinstance(value, str) else ""


def json_response(data: Any, status: int = 200) -> web.Response:
    return compact_json_response(localize_payload(data), status=status)


def etag_matches(header: str | None, etag: str) -> bool:
    """RFC 9110 `If-None-Match`: `*`, or any listed tag by weak comparison.

    Weak comparison, so `W/"x"` and `"x"` name the same reading and a client library
    that strips the prefix does not silently stop matching.
    """
    if not header:
        return False
    candidates = [item.strip() for item in header.split(",")]
    if "*" in candidates:
        return True
    target = etag.removeprefix("W/")
    return any(item.removeprefix("W/") == target for item in candidates if item)


def revalidated_json(request: web.Request, etag: str, build: Any) -> web.Response:
    """A JSON response a browser may store but must revalidate, or its 304.

    ``build`` is a zero-argument callable producing the body, so a matching
    `If-None-Match` answers without building or serialising anything. `no-cache` is
    "store, but revalidate before every use", which is what makes a browser send the
    conditional request at all; `fetch` turns the 304 back into the stored 200.
    """
    if UI_LOCALE.get() != "en":
        etag = etag.rstrip('"') + "-ui-" + UI_LOCALE.get() + '"'
    headers = {"ETag": etag, "Cache-Control": "no-cache"}
    if etag_matches(request.headers.get("If-None-Match"), etag):
        return web.Response(status=304, headers=headers)
    response = json_response(build())
    response.headers.update(headers)
    return response


def log_task_failure(task: asyncio.Task[Any]) -> None:
    """Surface a one-shot background task's death instead of swallowing it."""
    if task.cancelled():
        return
    if (error := task.exception()) is not None:
        log.error("background task %s failed", task.get_name(), exc_info=error)


def is_loopback_peer(value: str) -> bool:
    peer = value.split("%", 1)[0]
    try:
        return ipaddress.ip_address(peer).is_loopback
    except ValueError:
        return False


#: What a previewed document may do: exactly the `sandbox` tokens the pane's
#: iframe grants (`PreviewPane.tsx`), kept equal so the pane and an externally
#: opened tab behave the same.
#: `allow-same-origin` is absent on purpose, and it is the point of the policy.
#: A Preview is served from the daemon's own origin, and that origin *is* the
#: authority - swe-mux has no login, so anything same-origin can drive the API.
#: The iframe already withholds `allow-same-origin`, but the pane's `external`
#: button navigates to the route directly, where only this header stands between
#: the previewed page and `/api`. Before 2026-12-06 only static previews carried
#: it, so a dev server's page opened externally ran with the API's authority.
#: A CSP `sandbox` puts the document in an opaque origin however it was reached;
#: its `Origin: null` mutations are then refused outside `/preview/` by the
#: security middleware. The cost is that a previewed page has no `localStorage`
#: or cookies in either place.
PREVIEW_SANDBOX_TOKENS = (
    "allow-downloads allow-forms allow-modals allow-pointer-lock allow-popups allow-scripts"
)

#: Every `/preview/` response's policy. The proxy never forwards an upstream
#: `Content-Security-Policy` (`preview_transport._PROXY_RESPONSE_HEADERS`), so a
#: dev server cannot replace this one.
PREVIEW_CSP = (
    f"sandbox {PREVIEW_SANDBOX_TOKENS}; "
    "default-src * data: blob: 'unsafe-inline' 'unsafe-eval'; "
    "connect-src * data: blob:; frame-ancestors 'self'"
)


def apply_security_headers(response: web.StreamResponse, request: web.Request) -> None:
    """Stamp response security headers.

    Shared by the security middleware and the preview passthrough, which streams
    its own StreamResponse and so must set these before it calls prepare() (the
    middleware's post-handler stamping would otherwise be too late).
    """
    if request.path.startswith("/preview/"):
        csp = PREVIEW_CSP
    else:
        csp = (
            # 'wasm-unsafe-eval' permits the note editor's local WebAssembly
            # compilation without allowing general eval or any network access.
            "default-src 'self'; script-src 'self' 'wasm-unsafe-eval'; "
            "connect-src 'self' ws: wss:; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
            "frame-src 'self'; frame-ancestors 'none'; base-uri 'self'"
        )
    response.headers.setdefault("Content-Security-Policy", csp)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    # microphone=(self) keeps third-party frames blocked while allowing the app's
    # own dictation (STT) feature to request the microphone on secure contexts.
    response.headers.setdefault(
        "Permissions-Policy", "camera=(), microphone=(self), geolocation=()"
    )
    if not request.path.startswith("/preview/"):
        response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        response.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
