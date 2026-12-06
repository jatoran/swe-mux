"""Pages an agent names for a Preview, and where a Preview opens because of them.

The incident (2026-12-06): an agent said "ready for review at
http://127.0.0.1:48933/marketing-funnel/", the listener scan had already
registered :48933 with no page, and the sidebar row opened the server's root on
every open. These pin the whole path: what is read out of a message, how it is
remembered, what the browser is told, and what the observer hands over.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from swe_mux import observation
from swe_mux.event_bus import EventBus
from swe_mux.models import MuxEvent
from swe_mux.observation import observe_transcript
from swe_mux.preview_pages import (
    MAX_PAGES_PER_ENDPOINT,
    PAGE_RETENTION_SECONDS,
    PAGES_ANNOUNCED_EVENT,
    PAGES_CHANGED_EVENT,
    PREVIEW_PAGES_SUBSCRIBER,
    PageMark,
    PreviewPages,
    PreviewPagesService,
    extract_loopback_pages,
    valid_page,
)
from swe_mux.processes import PreviewProbeResult, PreviewRegistry
from swe_mux.transcript_view import assistant_message_text
from tests.support.settle import drained_until, until
from tests.test_observation import record
from tests.test_preview_entry import PORT, ServerInspector, _sessions


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "The redraft is ready for review at http://127.0.0.1:48933/marketing-funnel/.",
            [(48933, "marketing-funnel/")],
        ),
        # A markdown link, as Codex and Claude both write them.
        (
            "- [Scorecard](http://127.0.0.1:48933/report.html?view=yoy)",
            [(48933, "report.html?view=yoy")],
        ),
        # Emphasis, angle brackets and code spans end the URL rather than joining it.
        ("**http://localhost:5173/app/**", [(5173, "app/")]),
        ("<http://127.0.0.1:8000/docs/>", [(8000, "docs/")]),
        ("open `http://0.0.0.0:3000/#/settings` now", [(3000, "#/settings")]),
        ("IPv6 http://[::1]:4000/x and http://[::]:4001/", [(4000, "x"), (4001, "")]),
        # The root is a page too: an agent that names it means the root.
        ("server up at http://127.0.0.1:9000", [(9000, "")]),
        # Repeated in one message, reported once; first-mentioned first.
        (
            "see http://127.0.0.1:1/a then http://127.0.0.1:1/b and http://127.0.0.1:1/a",
            [(1, "a"), (1, "b")],
        ),
        # A parenthesised aside keeps a balanced paren inside the URL.
        ("(see http://127.0.0.1:7000/wiki/Foo_(bar))", [(7000, "wiki/Foo_(bar)")]),
        # Non-ASCII is percent-encoded so the pane mounts exactly one spelling.
        ("http://127.0.0.1:7001/café/", [(7001, "caf%C3%A9/")]),
    ],
)
def test_loopback_pages_are_read_out_of_prose(text: str, expected: list[tuple[int, str]]) -> None:
    assert extract_loopback_pages(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "no port: http://localhost/page",
        "not loopback: http://example.com:8080/page",
        "a LAN host: http://192.168.1.5:8080/",
        "port out of range: http://127.0.0.1:70000/",
        "walks out of the route: http://127.0.0.1:5000/a/../../api",
        "plain text with no URL at all",
    ],
)
def test_what_is_not_a_dev_server_page_is_ignored(text: str) -> None:
    assert extract_loopback_pages(text) == []


def test_a_page_is_refused_by_the_same_rule_the_pane_mounts_by() -> None:
    assert valid_page("a/b.html?x=1#top")
    assert valid_page("")
    assert not valid_page("/rooted")
    assert not valid_page("..")
    assert not valid_page("a/../../b")
    assert not valid_page("a\x00b")
    assert not valid_page("x" * 2049)
    # `..` after the path is a query value, not a walk.
    assert valid_page("page?back=..")


def test_the_newest_page_leads_and_a_repeat_moves_rather_than_duplicates() -> None:
    pages = PreviewPages(clock=lambda: 100.0)
    assert pages.note("p", 1, [PageMark("a", 1.0, "announced", "s")])
    assert pages.note("p", 1, [PageMark("b", 2.0, "announced", "s")])
    assert pages.note("p", 1, [PageMark("a", 3.0, "opened", "s")])
    assert [(mark.page, mark.source) for mark in pages.get("p", 1)] == [
        ("a", "opened"),
        ("b", "announced"),
    ]
    # Saying the same thing again changes nothing a browser would draw.
    assert not pages.note("p", 1, [PageMark("a", 4.0, "opened", "s")])
    for index in range(MAX_PAGES_PER_ENDPOINT + 3):
        pages.note("p", 1, [PageMark(f"n{index}", 10.0 + index, "announced", "s")])
    assert len(pages.get("p", 1)) == MAX_PAGES_PER_ENDPOINT


def test_remembered_pages_survive_a_restart_and_age_out(tmp_path: Path) -> None:
    path = tmp_path / "preview_pages.json"
    now = [1_000_000.0]
    first = PreviewPages(path, clock=lambda: now[0])
    first.note("p", 48933, [PageMark("marketing-funnel/", now[0], "announced", "s")])
    first.note(
        "p", 48934, [PageMark("old/", now[0] - PAGE_RETENTION_SECONDS - 1, "announced", "s")]
    )

    successor = PreviewPages(path, clock=lambda: now[0])
    assert [mark.page for mark in successor.get("p", 48933)] == ["marketing-funnel/"]
    assert successor.get("p", 48934) == []

    path.write_text("{not json", encoding="utf-8")
    assert PreviewPages(path).get("p", 48933) == []


async def _registry_with_scan(probe: Any = None) -> tuple[PreviewRegistry, Any]:
    async def not_browser_facing(_url: str) -> PreviewProbeResult:
        return PreviewProbeResult(False, 404, "text/plain", "test")

    registry = PreviewRegistry(
        cast(Any, ServerInspector()),
        cast(Any, _sessions()),
        preview_probe=probe or not_browser_facing,
    )
    await registry.ensure_detected("default")
    scanned = next(iter(registry.items.values()))
    return registry, scanned


@pytest.mark.asyncio
async def test_an_announced_page_is_where_a_scanned_preview_opens() -> None:
    registry, scanned = await _registry_with_scan()
    assert scanned.entry == ""

    changed = registry.note_announced(
        "default", "session-a", [(PORT, "marketing-funnel/"), (PORT, "k12/")]
    )

    assert changed == [scanned.id]
    described = await registry.describe(scanned)
    # The first page the message named leads, so it is where a new pane opens.
    assert [page["page"] for page in described["pages"]] == ["marketing-funnel/", "k12/"]
    assert described["pages"][0]["source"] == "announced"
    assert described["pages"][0]["session_id"] == "session-a"
    # The entry is the user's link and stays the only thing that moves an open pane.
    assert scanned.entry == ""


@pytest.mark.asyncio
async def test_a_link_the_user_opens_outranks_an_older_announcement() -> None:
    registry, scanned = await _registry_with_scan()
    registry.note_announced("default", "session-a", [(PORT, "announced/")])
    await registry.register("session-a", f"http://127.0.0.1:{PORT}/clicked.html", open_page=True)
    pages = (await registry.describe(scanned))["pages"]
    assert [(page["page"], page["source"]) for page in pages] == [
        ("clicked.html", "opened"),
        ("announced/", "announced"),
    ]


@pytest.mark.asyncio
async def test_an_announcement_before_the_server_listens_waits_for_it() -> None:
    registry = PreviewRegistry(cast(Any, ServerInspector()), cast(Any, _sessions()))
    # Nothing registered yet: remembered against the endpoint, reported for no row.
    assert registry.note_announced("default", "session-a", [(PORT, "later/")]) == []
    registry.items.clear()

    async def not_browser_facing(_url: str) -> PreviewProbeResult:
        return PreviewProbeResult(False, 404, "text/plain", "test")

    registry._preview_probe = not_browser_facing
    await registry.ensure_detected("default")
    scanned = next(iter(registry.items.values()))
    assert [page["page"] for page in (await registry.describe(scanned))["pages"]] == ["later/"]


@pytest.mark.asyncio
async def test_swe_muxs_own_port_is_never_an_announced_page() -> None:
    registry, _scanned = await _registry_with_scan()
    registry.reserved_ports = lambda: frozenset({8765})
    assert registry.note_announced("default", "s", [(8765, "preview/x/")]) == []
    assert registry.pages.get("default", 8765) == []


@pytest.mark.asyncio
async def test_a_server_whose_root_is_not_a_page_lists_on_the_page_an_agent_named() -> None:
    probed: list[str] = []

    async def page_only(url: str) -> PreviewProbeResult:
        probed.append(url)
        if url.endswith("/marketing-funnel/"):
            return PreviewProbeResult(True, 200, "text/html", "html_content_type")
        return PreviewProbeResult(False, 404, "text/plain", "status")

    registry, scanned = await _registry_with_scan(page_only)
    assert not scanned.listed
    registry.note_announced("default", "session-a", [(PORT, "marketing-funnel/#top")])
    await registry.ensure_detected("default")

    assert scanned.listed
    # The root first, then the named page without its fragment, which never reaches a server.
    assert probed[-2:] == [
        f"http://127.0.0.1:{PORT}/",
        f"http://127.0.0.1:{PORT}/marketing-funnel/",
    ]


@pytest.mark.asyncio
async def test_pages_are_forgotten_when_no_registration_serves_the_port() -> None:
    registry, scanned = await _registry_with_scan()
    registry.note_announced("default", "session-a", [(PORT, "a/")])
    registry.remove(scanned.id)
    assert registry.pages.get("default", PORT) == []


@pytest.mark.asyncio
async def test_the_service_records_announcements_and_tells_the_browser() -> None:
    registry, scanned = await _registry_with_scan()
    events = EventBus()
    browser = events.subscribe(name="browser")
    service = PreviewPagesService(registry, events)
    announced = MuxEvent(
        0.0,
        "session-a",
        "daemon",
        PAGES_ANNOUNCED_EVENT,
        {"project_id": "default", "pages": [[PORT, "marketing-funnel/"], ["bad"], [PORT, "/abs"]]},
    )

    await service.handle_event(announced)
    changed = [event for event in _drain(browser) if event.type == PAGES_CHANGED_EVENT]
    assert [event.payload["preview_id"] for event in changed] == [scanned.id]
    # The malformed and the rooted entries were dropped, never stored.
    assert [mark.page for mark in registry.pages.get("default", PORT)] == ["marketing-funnel/"]

    # Repeating the same announcement draws nothing new, so it says nothing.
    await service.handle_event(announced)
    assert not [event for event in _drain(browser) if event.type == PAGES_CHANGED_EVENT]


def _drain(queue: asyncio.Queue[Any]) -> list[Any]:
    found = []
    while not queue.empty():
        found.append(queue.get_nowait())
    return found


def _claude_reply(text: str, *, sidechain: bool = False) -> dict[str, Any]:
    return {
        "type": "assistant",
        "uuid": "u-1",
        "isSidechain": sidechain,
        "timestamp": datetime.now(UTC).isoformat(),
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
    }


def test_only_what_the_assistant_said_is_read() -> None:
    reply = _claude_reply("at http://127.0.0.1:1/a")
    assert assistant_message_text(reply, "claude") == "at http://127.0.0.1:1/a"
    assert assistant_message_text(_claude_reply("x", sidechain=True), "claude") == ""
    user = {"type": "user", "message": {"role": "user", "content": "http://127.0.0.1:1/b"}}
    assert assistant_message_text(user, "claude") == ""
    codex = {
        "type": "event_msg",
        "payload": {"type": "agent_message", "message": "ready: http://127.0.0.1:2/c"},
    }
    assert assistant_message_text(codex, "codex") == "ready: http://127.0.0.1:2/c"


def test_a_provisionally_followed_transcript_announces_nothing() -> None:
    events = EventBus()
    consumer = events.subscribe(name=PREVIEW_PAGES_SUBSCRIBER)
    session = cast(Any, SimpleNamespace(record=record("claude"), transcript_provisional=True))
    observation._announce_preview_pages(session, _claude_reply("http://127.0.0.1:1/a"), events)
    assert consumer.empty()
    session.transcript_provisional = False
    observation._announce_preview_pages(session, _claude_reply("http://127.0.0.1:1/a"), events)
    [event] = _drain(consumer)
    assert event.type == PAGES_ANNOUNCED_EVENT
    assert event.payload == {"project_id": session.record.project_id, "pages": [[1, "a"]]}


@pytest.mark.asyncio
async def test_the_observer_announces_live_replies_and_never_replayed_history(
    tmp_path: Path,
) -> None:
    path = tmp_path / "native.jsonl"
    # Already in the file at attach: history, which a restart must not re-announce.
    path.write_text(
        json.dumps(_claude_reply("old http://127.0.0.1:9/old/")) + "\n", encoding="utf-8"
    )
    session = cast(Any, SimpleNamespace(record=record("claude"), publish_update=lambda: None))
    session.record.state = "idle"
    events = EventBus()
    consumer = events.subscribe(name=PREVIEW_PAGES_SUBSCRIBER)
    stop = asyncio.Event()
    task = asyncio.create_task(observe_transcript(session, path, events, stop))
    try:
        await until(lambda: session.record.parser_status == "watching")
        with path.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(_claude_reply("ready at http://127.0.0.1:48933/marketing-funnel/"))
                + "\n"
            )
        seen = await drained_until(consumer, PAGES_ANNOUNCED_EVENT)
    finally:
        stop.set()
        await asyncio.wait_for(task, timeout=5)
    announced = [event for event in seen if event.type == PAGES_ANNOUNCED_EVENT]
    assert [event.payload["pages"] for event in announced] == [[[48933, "marketing-funnel/"]]]
    assert announced[0].session_id == session.record.id
    assert announced[0].transient is True
