from __future__ import annotations

import asyncio
import gzip
import re
import time
from collections import deque
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer

from swe_mux import app_keys as keys
from swe_mux.bounded_subprocess import ProcessOutcome
from swe_mux.http_origin_policy import (
    allowed_browser_host,
    browser_origin_matches_request,
    is_tailscale_ip,
)
from swe_mux.preview_transport import (
    PREVIEW_HTTP_CONCURRENCY,
    PREVIEW_WS_CONCURRENCY,
    preview_proxy,
    preview_target,
    rewrite_preview_html,
    rewrite_preview_javascript,
)
from swe_mux.processes import PreviewRegistration
from swe_mux.routes.agent_ingress import HOOK_RATE_LIMIT, hook_ingress
from swe_mux.http_support import PREVIEW_CSP, PREVIEW_SANDBOX_TOKENS
from swe_mux.server import error_middleware, security_middleware
from swe_mux.tailscale import (
    _funnel_urls,
    _serve_urls,
    _urls,
    enable_mobile_voice_serve,
    listener_host_values,
    mobile_voice_url,
)

pytestmark = pytest.mark.filterwarnings(
    "ignore:It is recommended to use web.AppKey instances for keys"
)


def test_supported_browser_hosts_are_loopback_or_tailnet_dns() -> None:
    assert allowed_browser_host("localhost")
    assert allowed_browser_host("127.0.0.1")
    assert allowed_browser_host("::1")
    assert allowed_browser_host("workstation.example-tailnet.ts.net")
    assert allowed_browser_host("100.101.102.103")
    assert allowed_browser_host("fd7a:115c:a1e0::1234")
    assert not allowed_browser_host("0.0.0.0")
    assert not allowed_browser_host("workstation.ts.net.attacker.example")
    assert not allowed_browser_host("192.168.1.20")


def test_only_tailscale_address_ranges_are_accepted() -> None:
    assert is_tailscale_ip("100.64.0.1")
    assert is_tailscale_ip("100.127.255.254")
    assert is_tailscale_ip("fd7a:115c:a1e0::1")
    assert not is_tailscale_ip("100.63.255.255")
    assert not is_tailscale_ip("192.168.1.20")


def test_listener_uses_localhost_plus_only_the_detected_tailnet_address() -> None:
    assert listener_host_values("127.0.0.1", True, "100.101.102.103") == [
        "127.0.0.1",
        "100.101.102.103",
    ]
    assert listener_host_values("127.0.0.1", False, "100.101.102.103") == ["127.0.0.1"]
    assert listener_host_values("127.0.0.1", True, None) == ["127.0.0.1"]


def test_tailscale_status_url_discovery_is_bounded_to_values() -> None:
    payload = {"TCP": {"443": {"HTTPS": True}}, "Web": {"https://mux.tail.ts.net": {}}}
    assert _urls(payload) == ["https://mux.tail.ts.net"]
    modern = {
        "TCP": {"8443": {"HTTPS": True}},
        "Web": {"mux.tail.ts.net:8443": {"Handlers": {}}},
    }
    assert _serve_urls(modern) == ["https://mux.tail.ts.net:8443"]
    assert _funnel_urls(modern) == []
    public = {**modern, "AllowFunnel": {"mux.tail.ts.net:8443": True}}
    assert _funnel_urls(public) == ["https://mux.tail.ts.net:8443"]


def _outcome(stdout: bytes = b"", *, exit_code: int = 0) -> ProcessOutcome:
    return ProcessOutcome(
        exit_code=exit_code,
        stdout=stdout,
        stderr=b"",
        stdout_truncated=False,
        stderr_truncated=False,
        duration_ms=1.0,
        timed_out=False,
    )


def test_mobile_voice_selects_only_the_dedicated_https_port() -> None:
    # The dedicated port is 443, so a port-less HTTPS authority matches while a
    # non-default HTTPS port and any plain-HTTP authority do not.
    assert mobile_voice_url(
        ["https://mux.tail.ts.net:8443", "https://mux.tail.ts.net/"]
    ) == "https://mux.tail.ts.net"
    assert mobile_voice_url(["https://mux.tail.ts.net:8443"]) is None
    assert mobile_voice_url(["http://mux.tail.ts.net"]) is None


@pytest.mark.asyncio
async def test_mobile_voice_setup_uses_fixed_private_serve_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, ...]] = []

    async def fake_run_bounded(argv: Sequence[str], **_: object) -> ProcessOutcome:
        calls.append(tuple(argv))
        return _outcome(b"Available within your tailnet: https://mux.tail.ts.net/")

    async def status(_: str, command: str) -> tuple[object | None, str]:
        if command == "funnel":
            return None, ""
        return {
            "Web": {
                "mux.tail.ts.net:443": {
                    "Handlers": {"/": {"Proxy": "http://127.0.0.1:8765"}}
                }
            }
        }, ""

    monkeypatch.setattr("swe_mux.tailscale.tailscale_executable", lambda: "tailscale")
    monkeypatch.setattr("swe_mux.tailscale.run_bounded", fake_run_bounded)
    monkeypatch.setattr("swe_mux.tailscale._status", status)
    result = await enable_mobile_voice_serve(8765)

    assert calls[0][:5] == (
        "tailscale",
        "serve",
        "--bg",
        "--https=443",
        "http://127.0.0.1:8765",
    )
    assert result["status"] == "ready"
    assert result["url"] == "https://mux.tail.ts.net/"


@pytest.mark.asyncio
async def test_mobile_voice_setup_takes_over_a_stale_loopback_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The desktop app (8765) must reclaim the single HTTPS route even when a
    # terminal daemon left it pointing at a different loopback port (18765).
    calls: list[tuple[str, ...]] = []
    state = {"target": 18765}

    async def fake_run_bounded(argv: Sequence[str], **_: object) -> ProcessOutcome:
        calls.append(tuple(argv))
        state["target"] = 8765  # the serve command retargets the route
        return _outcome(b"Available within your tailnet: https://mux.tail.ts.net/")

    async def status(_: str, command: str) -> tuple[object | None, str]:
        if command == "funnel":
            return None, ""
        return {
            "Web": {
                "mux.tail.ts.net:443": {
                    "Handlers": {"/": {"Proxy": f"http://127.0.0.1:{state['target']}"}}
                }
            }
        }, ""

    monkeypatch.setattr("swe_mux.tailscale.tailscale_executable", lambda: "tailscale")
    monkeypatch.setattr("swe_mux.tailscale.run_bounded", fake_run_bounded)
    monkeypatch.setattr("swe_mux.tailscale._status", status)
    result = await enable_mobile_voice_serve(8765)

    assert result["status"] == "ready"
    assert calls, "the serve command must run instead of refusing"
    assert calls[-1][:5] == (
        "tailscale",
        "serve",
        "--bg",
        "--https=443",
        "http://127.0.0.1:8765",
    )


@pytest.mark.asyncio
async def test_mobile_voice_setup_refuses_a_foreign_non_loopback_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_run_bounded(_argv: Sequence[str], **_: object) -> ProcessOutcome:
        raise AssertionError("must not replace a non-loopback Serve route")

    async def status(_: str, command: str) -> tuple[object | None, str]:
        if command == "funnel":
            return None, ""
        return {
            "Web": {
                "mux.tail.ts.net:443": {"Handlers": {"/": {"Proxy": "http://192.168.1.5:9000"}}}
            }
        }, ""

    monkeypatch.setattr("swe_mux.tailscale.tailscale_executable", lambda: "tailscale")
    monkeypatch.setattr("swe_mux.tailscale.run_bounded", fake_run_bounded)
    monkeypatch.setattr("swe_mux.tailscale._status", status)
    result = await enable_mobile_voice_serve(8765)

    assert result["status"] == "error"
    assert "another private" in str(result["diagnostic"])


def test_preview_html_rewrites_root_resources_into_registration() -> None:
    source = b'<script src="/src/main.ts"></script><a href="/docs">docs</a>'
    rewritten = rewrite_preview_html(source, "/preview/preview-id/")
    assert b'src="/preview/preview-id/src/main.ts"' in rewritten
    assert b'href="/preview/preview-id/docs"' in rewritten
    assert b"class extends NativeWebSocket" in rewritten
    assert b"window.fetch" in rewritten
    javascript = b'import client from "/@vite/client"; import("/src/lazy.ts")'
    rewritten_javascript = rewrite_preview_javascript(javascript, "/preview/preview-id/")
    assert b'from "/preview/preview-id/@vite/client"' in rewritten_javascript
    assert b'import("/preview/preview-id/src/lazy.ts")' in rewritten_javascript


def test_preview_html_rewrites_inline_module_specifiers() -> None:
    # @vitejs/plugin-react's refresh preamble is an inline module: no src attribute to
    # rewrite, and an unprefixed "/@react-refresh" 404s on the mux origin, which throws
    # "can't detect preamble" in every transformed module and renders a white page.
    source = (
        b'<head><script type="module">import { injectIntoGlobalHook } from "/@react-refresh";\n'
        b"injectIntoGlobalHook(window);</script>"
        b'<script type="application/json">{"src": "/keep/me.json"}</script>'
        b'<script type="module" src="/src/main.tsx"></script></head>'
    )
    rewritten = rewrite_preview_html(source, "/preview/preview-id/")

    assert b'from "/preview/preview-id/@react-refresh"' in rewritten
    assert b'import { injectIntoGlobalHook } from "/@react-refresh"' not in rewritten
    # Data blocks are not JavaScript: their bytes stay exactly as the upstream sent them.
    assert b'{"src": "/keep/me.json"}' in rewritten
    assert b'src="/preview/preview-id/src/main.tsx"' in rewritten
    # The injected bridge is appended after the rewrite, so its own source is untouched.
    assert b"class extends NativeWebSocket" in rewritten


def test_preview_bridge_routes_event_streams_and_publishes_its_mount_point() -> None:
    rewritten = rewrite_preview_html(b"<html><head></head></html>", "/preview/preview-id/")

    # SSE is the third transport an app reaches for; unrouted it 404s on the mux origin.
    assert b"class extends NativeEventSource" in rewritten
    assert b"const NativeEventSource=window.EventSource" in rewritten
    # Location is not patchable, so a client-side router has to be told its basename.
    assert b"window.__MUX_PREVIEW_BASE__=prefix" in rewritten
    assert b'const prefix="/preview/preview-id/"' in rewritten


def test_preview_bridge_routes_resources_created_after_page_load() -> None:
    rewritten = rewrite_preview_html(b"<html><head></head></html>", "/preview/preview-id/")

    assert b"Element.prototype.setAttribute=function" in rewritten
    assert rb"source.replace(/(\b(?:src|href|action)\s*=\s*" in rewritten
    assert b"\x08" not in rewritten
    assert b'patchMarkupProperty("innerHTML")' in rewritten
    assert b"Element.prototype.insertAdjacentHTML=function" in rewritten
    assert b'["HTMLImageElement","src"]' in rewritten
    assert b"new MutationObserver" in rewritten


def test_preview_html_routes_other_project_loopback_services_through_mux() -> None:
    rewritten = rewrite_preview_html(
        b"<html><head></head></html>",
        "/preview/frontend-preview/",
        {"http://127.0.0.1:37655": "/preview/backend-preview/"},
    )

    assert b'"http://127.0.0.1:37655":"/preview/backend-preview/"' in rewritten
    assert b"const projectPrefix=serviceRoute(url)" in rewritten
    # A URL already routed through mux is never routed again, and the page's own
    # origin (swe-mux) is never a service: the two rules that keep rewriting finite.
    assert b'url.pathname.startsWith("/preview/")' in rewritten
    assert b"if(origin===pageOrigin)return undefined;" in rewritten


def test_browser_origin_must_match_host_and_explicit_port() -> None:
    assert browser_origin_matches_request("http://100.101.102.103:8765", "100.101.102.103:8765")
    assert browser_origin_matches_request("https://mux.example.ts.net", "mux.example.ts.net")
    assert not browser_origin_matches_request("http://100.101.102.103:9999", "100.101.102.103:8765")
    assert not browser_origin_matches_request("https://attacker.example", "mux.example.ts.net")


def test_preview_target_never_accepts_a_changed_destination() -> None:
    item = SimpleNamespace(url="http://127.0.0.1:5173/base/")
    target, origin = preview_target(item, "src/main.ts", "v=1")
    assert target == "http://127.0.0.1:5173/base/src/main.ts?v=1"
    assert origin == "http://127.0.0.1:5173"
    with pytest.raises(ValueError, match="loopback"):
        preview_target(SimpleNamespace(url="http://169.254.169.254/"), "metadata")


def _proxy_application(registration: PreviewRegistration) -> web.Application:
    app = web.Application(middlewares=[security_middleware], client_max_size=12 * 1024 * 1024)
    app[keys.PREVIEWS] = SimpleNamespace(items={registration.id: registration})
    app[keys.SESSIONS] = SimpleNamespace(sessions={registration.session_id: object()})
    app[keys.PREVIEW_HTTP_SEMAPHORE] = asyncio.Semaphore(PREVIEW_HTTP_CONCURRENCY)
    app[keys.PREVIEW_WS_SEMAPHORE] = asyncio.Semaphore(PREVIEW_WS_CONCURRENCY)
    app.router.add_route("*", "/preview/{preview_id}/{tail:.*}", preview_proxy)
    return app


@pytest.mark.asyncio
async def test_preview_proxy_preserves_http_methods_query_and_upstream_origin() -> None:
    async def inspect(request: web.Request) -> web.Response:
        return web.json_response(
            {
                "method": request.method,
                "query": request.query_string,
                "body": (await request.read()).decode(),
                "origin": request.headers.get("Origin"),
            }
        )

    upstream_app = web.Application()
    upstream_app.router.add_route("*", "/api/items", inspect)
    async with TestServer(upstream_app, host="127.0.0.1") as upstream:
        registration = PreviewRegistration(
            "preview-a",
            "session-a",
            "default",
            f"http://127.0.0.1:{upstream.port}/",
            "127.0.0.1",
            upstream.port,
            "detected",
            0,
        )
        async with TestClient(TestServer(_proxy_application(registration))) as client:
            origin = str(client.make_url("/")).rstrip("/")
            response = await client.post(
                "/preview/preview-a/api/items?mode=mobile",
                data=b"payload",
                headers={"Origin": origin, "Content-Type": "text/plain"},
            )
            assert response.status == 200
            payload = await response.json()
            assert payload == {
                "method": "POST",
                "query": "mode=mobile",
                "body": "payload",
                "origin": f"http://127.0.0.1:{upstream.port}",
            }
            assert response.headers["X-Content-Type-Options"] == "nosniff"


@pytest.mark.asyncio
async def test_preview_proxy_bridges_websocket_subprotocol_and_messages() -> None:
    async def hmr(request: web.Request) -> web.WebSocketResponse:
        assert request.headers["Origin"].startswith("http://127.0.0.1:")
        ws = web.WebSocketResponse(protocols=("vite-hmr",))
        await ws.prepare(request)
        async for message in ws:
            if message.type == WSMsgType.TEXT:
                await ws.send_str(f"hmr:{message.data}")
        return ws

    upstream_app = web.Application()
    upstream_app.router.add_get("/hmr", hmr)
    async with TestServer(upstream_app, host="127.0.0.1") as upstream:
        registration = PreviewRegistration(
            "preview-a",
            "session-a",
            "default",
            f"http://127.0.0.1:{upstream.port}/",
            "127.0.0.1",
            upstream.port,
            "detected",
            0,
        )
        async with TestClient(TestServer(_proxy_application(registration))) as client:
            origin = str(client.make_url("/")).rstrip("/")
            ws = await client.ws_connect(
                "/preview/preview-a/hmr",
                protocols=("vite-hmr",),
                headers={"Origin": origin},
            )
            assert ws.protocol == "vite-hmr"
            await ws.send_str("update")
            assert (await ws.receive()).data == "hmr:update"
            await ws.close()


@pytest.mark.asyncio
async def test_security_boundary_accepts_tailnet_and_serve_origins_only() -> None:
    async def mutate(_: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def socket(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.close()
        return ws

    app = web.Application(middlewares=[security_middleware])
    app.router.add_post("/mutate", mutate)
    app.router.add_get("/socket", socket)
    async with TestClient(TestServer(app)) as client:
        direct = await client.post(
            "/mutate",
            headers={
                "Host": "100.101.102.103:8765",
                "Origin": "http://100.101.102.103:8765",
            },
        )
        assert direct.status == 200
        serve = await client.post(
            "/mutate",
            headers={"Host": "mux.example.ts.net", "Origin": "https://mux.example.ts.net"},
        )
        assert serve.status == 200
        crossed = await client.post(
            "/mutate",
            headers={"Host": "mux.example.ts.net", "Origin": "https://attacker.example"},
        )
        assert crossed.status == 403
        lan = await client.post(
            "/mutate",
            headers={"Host": "192.168.1.10:8765", "Origin": "http://192.168.1.10:8765"},
        )
        assert lan.status == 421
        ws = await client.ws_connect(
            "/socket",
            headers={
                "Host": "100.101.102.103:8765",
                "Origin": "http://100.101.102.103:8765",
            },
        )
        await ws.close()


@pytest.mark.asyncio
async def test_hook_ingress_rejects_expired_sessions_and_bounded_bursts() -> None:
    class Events:
        async def emit(self, *_: object, **__: object) -> None:
            return None

    record = SimpleNamespace(id="session-a", state="running")
    session = SimpleNamespace(record=record, hook_secret="secret")
    app = web.Application(middlewares=[error_middleware, security_middleware])
    app[keys.SESSIONS] = SimpleNamespace(resolve=lambda _: session)
    app[keys.EVENTS] = Events()
    app[keys.HOOK_INGRESS_WINDOWS] = {"session-a": deque([time.monotonic()] * HOOK_RATE_LIMIT)}
    app.router.add_post("/api/hooks/{sid}", hook_ingress)
    async with TestClient(TestServer(app)) as client:
        limited = await client.post(
            "/api/hooks/session-a",
            json={"event": "Stop", "payload": {}},
            headers={"X-Mux-Hook-Secret": "secret"},
        )
        assert limited.status == 429
        record.state = "exited"
        app[keys.HOOK_INGRESS_WINDOWS]["session-a"].clear()
        expired = await client.post(
            "/api/hooks/session-a",
            json={"event": "Stop", "payload": {}},
            headers={"X-Mux-Hook-Secret": "secret"},
        )
        assert expired.status == 410


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("boundary", "reason"),
    [
        ("remote", "remote_terminal_boundary"),
        ("unknown", "terminal_boundary_unknown"),
    ],
)
async def test_hook_ingress_is_unavailable_across_a_nonlocal_boundary(
    boundary: str, reason: str
) -> None:
    record = SimpleNamespace(id="session-a", state="running", runtime_boundary=boundary)
    session = SimpleNamespace(record=record, hook_secret="secret")
    app = web.Application(middlewares=[error_middleware, security_middleware])
    app[keys.SESSIONS] = SimpleNamespace(resolve=lambda _: session)
    app[keys.HOOK_INGRESS_WINDOWS] = {}
    app.router.add_post("/api/hooks/{sid}", hook_ingress)

    async with TestClient(TestServer(app)) as client:
        response = await client.post(
            "/api/hooks/session-a",
            json={"event": "Stop", "payload": {}},
            headers={"X-Mux-Hook-Secret": "secret"},
        )
        payload = await response.json()

    assert response.status == 409
    assert payload["capability"] == "agent-bridge-unavailable"
    assert payload["reason"] == reason


@pytest.mark.asyncio
async def test_hook_ingress_refuses_a_pane_that_runs_no_agent() -> None:
    """A hook into a plain shell pane is a 409, not a 500 with a traceback.

    Shell panes carry hook credentials so an agent launched inside one can report
    once it promotes the pane; before that there is no agent run to speak for.
    The ingress used to look the backend up in the harness registry and raise
    `KeyError: 'shell'`, which the error middleware answered as a 500 - and the
    hook client resends a 5xx, so every such POST arrived three times.
    """
    record = SimpleNamespace(id="session-a", state="running", backend="shell")
    session = SimpleNamespace(record=record, hook_secret="secret", observation_state={})
    app = web.Application(middlewares=[error_middleware, security_middleware])
    app[keys.SESSIONS] = SimpleNamespace(resolve=lambda _: session, sessions={})
    app[keys.HOOK_INGRESS_WINDOWS] = {}
    app.router.add_post("/api/hooks/{sid}", hook_ingress)

    async with TestClient(TestServer(app)) as client:
        response = await client.post(
            "/api/hooks/session-a",
            json={"event": "PostToolUse", "payload": {"tool_name": "Bash"}},
            headers={"X-Mux-Hook-Secret": "secret"},
        )
        payload = await response.json()

    assert response.status == 409
    assert payload["code"] == "not_an_agent_session"
    assert payload["backend"] == "shell"


@pytest.mark.asyncio
async def test_hook_ingress_requires_and_deduplicates_ordered_omp_sequences(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    applied: list[tuple[str, dict[str, object]]] = []

    class Events:
        async def emit(self, *_: object, **__: object) -> None:
            return None

    async def apply(
        _session: object, event_type: str, payload: dict[str, object], _events: object
    ) -> None:
        applied.append((event_type, payload))

    async def heal(_session: object, _payload: object) -> None:
        return None

    monkeypatch.setattr("swe_mux.routes.agent_ingress.apply_hook_observation", apply)
    monkeypatch.setattr(
        "swe_mux.routes.agent_ingress.foreign_conversation_hook_id", lambda _session, _payload: None
    )
    record = SimpleNamespace(
        id="00000000-0000-4000-8000-000000000001",
        native_session_id="00000000-0000-4000-8000-000000000001",
        backend="omp",
        state="running",
    )
    session = SimpleNamespace(
        record=record,
        adapter=SimpleNamespace(assigns_conversation_id=False),
        hook_secret="secret",
        observation_state={},
        state_transitions=deque(),
        last_hook_ts=0.0,
        last_turn_hook_ts=0.0,
    )
    sessions = SimpleNamespace(
        sessions={record.id: session},
        resolve=lambda _sid: session,
        maybe_heal_from_own_conversation_hook=heal,
        note_hook_cwd=lambda _session, _payload: None,
        note_hook_transcript_path=lambda _session, _payload: None,
    )
    app = web.Application(middlewares=[error_middleware, security_middleware])
    app[keys.SESSIONS] = sessions
    app[keys.EVENTS] = Events()
    app[keys.AUTOMATION] = SimpleNamespace(note_native_hook=lambda _sid: None)
    app[keys.HOOK_INGRESS_WINDOWS] = {}
    app.router.add_post("/api/hooks/{sid}", hook_ingress)
    headers = {"X-Mux-Hook-Secret": "secret"}
    envelope = {
        "event": "task_started",
        "source": "omp-extension",
        "sequence": 1,
        "payload": {"omp_event": "agent_start"},
    }
    async with TestClient(TestServer(app)) as client:
        first = await client.post(f"/api/hooks/{record.id}", json=envelope, headers=headers)
        duplicate = await client.post(f"/api/hooks/{record.id}", json=envelope, headers=headers)
        duplicate_body = await duplicate.json()
        second = await client.post(
            f"/api/hooks/{record.id}",
            json={**envelope, "sequence": 2},
            headers=headers,
        )
        missing = await client.post(
            f"/api/hooks/{record.id}",
            json={"event": "task_started", "payload": {}},
            headers=headers,
        )

    assert first.status == 200
    assert duplicate.status == 200
    assert duplicate_body == {"ok": True, "ignored": "duplicate_or_stale_sequence"}
    assert second.status == 200
    assert missing.status == 400
    assert [event for event, _ in applied] == ["task_started", "task_started"]
    assert session.observation_state["hook_sequences"] == {"omp-extension": 2}
    assert session.observation_state["hook_sequence_duplicates"] == 1
    assert any(item.get("kind") == "hook_sequence_duplicate" for item in session.state_transitions)


def _passthrough_registration(port: int) -> PreviewRegistration:
    return PreviewRegistration(
        "preview-a",
        "session-a",
        "default",
        f"http://127.0.0.1:{port}/",
        "127.0.0.1",
        port,
        "detected",
        0,
    )


@pytest.mark.asyncio
async def test_preview_proxy_streams_full_decompressed_body_for_gzip_upstream() -> None:
    raw = b"x" * 50000

    async def gzipped(_: web.Request) -> web.Response:
        # Upstream declares a (compressed) Content-Length via Content-Encoding: gzip.
        return web.Response(
            body=gzip.compress(raw),
            headers={"Content-Encoding": "gzip", "Content-Type": "application/json"},
        )

    upstream_app = web.Application()
    upstream_app.router.add_get("/data.json", gzipped)
    async with TestServer(upstream_app, host="127.0.0.1") as upstream:
        registration = _passthrough_registration(upstream.port)
        async with TestClient(TestServer(_proxy_application(registration))) as client:
            response = await client.get("/preview/preview-a/data.json")
            assert response.status == 200
            body = await response.read()
            # The passthrough must deliver the FULL decompressed body, never a copy
            # silently truncated to the upstream's compressed Content-Length.
            assert len(body) == len(raw)
            assert body == raw


@pytest.mark.asyncio
async def test_preview_proxy_streams_identity_binary_passthrough() -> None:
    raw = bytes(range(256)) * 400  # 102400 binary bytes

    async def binary(_: web.Request) -> web.Response:
        return web.Response(
            body=raw,
            headers={
                "Content-Type": "image/png",
                "Cache-Control": "public, max-age=300",
                "Expires": "Wed, 21 Oct 2037 07:28:00 GMT",
                "ETag": '"image-v1"',
            },
        )

    upstream_app = web.Application()
    upstream_app.router.add_get("/img.png", binary)
    async with TestServer(upstream_app, host="127.0.0.1") as upstream:
        registration = _passthrough_registration(upstream.port)
        async with TestClient(TestServer(_proxy_application(registration))) as client:
            response = await client.get("/preview/preview-a/img.png")
            assert response.status == 200
            assert response.headers["X-Content-Type-Options"] == "nosniff"
            assert response.headers["Cache-Control"] == "no-cache"
            assert "Expires" not in response.headers
            assert response.headers["ETag"] == '"image-v1"'
            body = await response.read()
            assert body == raw


@pytest.mark.asyncio
async def test_preview_proxy_head_returns_empty_body() -> None:
    async def binary(_: web.Request) -> web.Response:
        return web.Response(body=b"abcdef", headers={"Content-Type": "image/png"})

    upstream_app = web.Application()
    upstream_app.router.add_route("*", "/img.png", binary)
    async with TestServer(upstream_app, host="127.0.0.1") as upstream:
        registration = _passthrough_registration(upstream.port)
        async with TestClient(TestServer(_proxy_application(registration))) as client:
            response = await client.head("/preview/preview-a/img.png")
            assert response.status == 200
            assert await response.read() == b""


@pytest.mark.asyncio
async def test_a_proxied_page_is_sandboxed_whatever_policy_its_server_sends() -> None:
    """The pane's External button opens the route as its own tab on the app origin.

    Without a CSP sandbox that page would run with the API's authority, since the
    origin is the authority and there is no login. A dev server's own policy must
    not be able to replace the sandbox: the proxy never forwards it.
    """

    async def page(_: web.Request) -> web.Response:
        return web.Response(
            text="<html><head></head><body>app</body></html>",
            content_type="text/html",
            headers={"Content-Security-Policy": "default-src *"},
        )

    upstream_app = web.Application()
    upstream_app.router.add_get("/", page)
    upstream_app.router.add_get("/assets/app.js", page)
    async with TestServer(upstream_app, host="127.0.0.1") as upstream:
        registration = _passthrough_registration(upstream.port)
        async with TestClient(TestServer(_proxy_application(registration))) as client:
            for path in ("/preview/preview-a/", "/preview/preview-a/assets/app.js"):
                response = await client.get(path)
                assert response.status == 200
                policies = response.headers.getall("Content-Security-Policy")
                assert policies == [PREVIEW_CSP], path
                assert policies[0].startswith(f"sandbox {PREVIEW_SANDBOX_TOKENS};")
                assert "allow-same-origin" not in policies[0]


def test_the_pane_iframe_and_the_preview_policy_grant_the_same_sandbox() -> None:
    """An externally opened preview must be held exactly as the pane holds it."""
    root = Path(__file__).parents[1] / "frontend" / "src"
    source = (root / "previewLocation.ts").read_text(encoding="utf-8")
    match = re.search(r"export const PREVIEW_SANDBOX =\s*'([^']+)'", source)
    assert match is not None
    assert match.group(1) == PREVIEW_SANDBOX_TOKENS
    assert "sandbox={PREVIEW_SANDBOX}" in (root / "PreviewPane.tsx").read_text(encoding="utf-8")
