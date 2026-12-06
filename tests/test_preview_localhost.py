"""A `localhost` preview link opens the loopback address that actually serves the port.

The regression this pins (2026-12-06): the browser rewrote every `localhost` link to
127.0.0.1 before the daemon saw it. Vite on Windows binds `localhost` as ::1 only, so
clicking the URL it prints registered a user-approved preview of 127.0.0.1:5173,
where nothing listens, and the pane opened blank. `localhost` names both loopback
families, so the daemon now resolves it against the listeners it knows, then against
the port itself, and only then falls back to 127.0.0.1.
"""

from __future__ import annotations

from typing import Any, cast

import pytest

from swe_mux.processes import PreviewProbeResult, PreviewRegistry

from .test_processes_phase4 import FakeSession, FakeSessionManager, session_record

PORT = 5173


class BoundInspector:
    """One session whose dev server listens on `PORT` at each of `hosts`."""

    def __init__(self, *hosts: str) -> None:
        self.hosts = hosts

    def _group(self) -> dict[str, Any]:
        return {
            "available": True,
            "session_id": "session-a",
            "project_id": "default",
            "processes": [
                {
                    "pid": 77,
                    "command": "node.exe node_modules/vite/bin/vite.js",
                    "listeners": [
                        {"host": host, "port": PORT, "loopback": True} for host in self.hosts
                    ],
                }
            ],
        }

    async def snapshot(self, session_id: str, *, force: bool = False) -> dict[str, Any]:
        return self._group()

    async def snapshot_all(self) -> dict[str, Any]:
        return {"available": True, "sessions": [self._group()]}


def _registry(*hosts: str, answering: tuple[str, ...] = ()) -> tuple[PreviewRegistry, list[str]]:
    asked: list[str] = []

    async def not_browser_facing(_url: str) -> PreviewProbeResult:
        return PreviewProbeResult(False, 200, "text/html", "test")

    async def accepts(host: str, port: int) -> bool:
        asked.append(host)
        return port == PORT and host in answering

    record = session_record("session-a", "default")
    sessions = FakeSessionManager({"session-a": FakeSession(record)})
    registry = PreviewRegistry(
        cast(Any, BoundInspector(*hosts)),
        cast(Any, sessions),
        preview_probe=not_browser_facing,
        accepts=accepts,
    )
    return registry, asked


@pytest.mark.asyncio
async def test_a_localhost_link_opens_the_ipv6_loopback_a_server_bound_alone() -> None:
    registry, asked = _registry("::1")

    opened = await registry.register(
        "session-a", f"http://localhost:{PORT}/cart?view=1", approved=True, open_page=True
    )

    assert (opened.host, opened.url) == ("::1", f"http://[::1]:{PORT}/")
    # Attributed to the session that owns the listener, as any detected preview is.
    assert opened.source == "detected"
    assert opened.entry == "cart?view=1"
    assert asked == []  # the listener set answered; the port was never dialed


@pytest.mark.asyncio
async def test_a_localhost_link_prefers_ipv4_when_the_server_binds_both() -> None:
    registry, _ = _registry("::1", "127.0.0.1")

    opened = await registry.register("session-a", f"http://localhost:{PORT}/", approved=True)

    assert opened.url == f"http://127.0.0.1:{PORT}/"


@pytest.mark.asyncio
async def test_an_unattributed_localhost_server_is_found_by_the_address_that_answers() -> None:
    # A server in WSL, in Docker, or started outside swe-mux: no session's listener
    # explains the port, so the port itself is asked, in preference order.
    registry, asked = _registry(answering=("::1",))

    opened = await registry.register("session-a", f"http://localhost:{PORT}/", approved=True)

    assert (opened.url, opened.source) == (f"http://[::1]:{PORT}/", "user-approved")
    assert asked == ["127.0.0.1", "::1"]


@pytest.mark.asyncio
async def test_a_localhost_link_nothing_answers_keeps_the_old_ipv4_default() -> None:
    registry, _ = _registry()

    opened = await registry.register("session-a", f"http://localhost:{PORT}/", approved=True)

    assert opened.url == f"http://127.0.0.1:{PORT}/"


@pytest.mark.asyncio
async def test_an_unapproved_localhost_link_with_no_listener_is_still_refused() -> None:
    registry, asked = _registry(answering=("127.0.0.1", "::1"))

    with pytest.raises(ValueError):
        await registry.register("session-a", f"http://localhost:{PORT}/")
    assert asked == []  # approval is checked before anything is dialed


@pytest.mark.asyncio
async def test_a_literal_address_is_never_redirected_to_the_other_family() -> None:
    # `127.0.0.1` names one address; a server on ::1 alone does not serve it, and the
    # browser would not reach it there either.
    registry, asked = _registry("::1", answering=("::1",))

    opened = await registry.register("session-a", f"http://127.0.0.1:{PORT}/", approved=True)

    assert (opened.url, opened.source) == (f"http://127.0.0.1:{PORT}/", "user-approved")
    assert asked == []


@pytest.mark.asyncio
async def test_the_same_server_reached_by_name_and_by_address_is_one_preview() -> None:
    registry, _ = _registry("::1")

    by_name = await registry.register("session-a", f"http://localhost:{PORT}/", approved=True)
    by_address = await registry.register("session-a", f"http://[::1]:{PORT}/", approved=True)

    assert by_name is by_address
