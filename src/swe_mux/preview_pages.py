"""Pages an agent named for a Preview, remembered so the Preview opens on them.

An agent announces the page it built in its reply - "ready for review at
http://127.0.0.1:48933/marketing-funnel/" - but the Preview the listener scan
found for that server knew nothing of it and opened at the server's root, so the
reader clicked through to the page by hand on every open (2026-12-06). Only a
terminal-link click ever set a Preview's page (`PreviewRegistration.entry`), and
on a phone the sidebar row is the usual way in.

The transcript observer hands every live assistant message's loopback URLs here
(`announced_pages`, called from `observation.observe_transcript`), as a transient
event to `PreviewPagesService`, which records them on the registry. A transcript
is read rather than the terminal because it holds the model's text unwrapped: a
long URL in a narrow mobile terminal is broken across lines by the TUI that drew
it, and no screen scrape can put it back together.

Pages are keyed by (Project, port), never by preview id. An announcement often
arrives before the server is listening, or before the scan has registered it, and
one server can carry two registrations (`127.0.0.1` and `::1`), so the page
belongs to the endpoint the agent named rather than to a row that may not exist.

What the browser sees is a short newest-first list per Preview (`PreviewRegistry.describe`).
A link the user opened is recorded beside the announcements (`source: "opened"`),
so whichever came last is where a newly mounted pane opens. An announcement never
moves a pane that is already showing a page; the pane offers it instead.

Stdlib only, and nothing from the daemon's runtime: the observer imports it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import quote, urlsplit

from .background_tasks import background

if TYPE_CHECKING:
    from .event_bus import EventBus
    from .models import MuxEvent
    from .processes import PreviewRegistry

log = logging.getLogger(__name__)

#: The in-process consumer the observer addresses (`EventBus.emit_transient_to`).
PREVIEW_PAGES_SUBSCRIBER = "preview-pages"
#: The transient event the observer emits, carrying `project_id` and `pages`.
PAGES_ANNOUNCED_EVENT = "loopback_pages_announced"
#: The browser-visible event a change to a Preview's pages emits. It is not in the
#: browser's handled-without-refresh set, so it re-reads the fleet, which carries
#: the pages (`PreviewRegistry.describe`); announcements are a few an hour.
PAGES_CHANGED_EVENT = "preview_pages_changed"
#: The mirror, under the data directory.
PREVIEW_PAGES_FILE = "preview_pages.json"

#: Pages remembered per (Project, port): the menu a Preview offers, newest first.
MAX_PAGES_PER_ENDPOINT = 8
#: URLs taken from one message. A reply listing more is a table of routes, not
#: pages someone was asked to open, and the first few are the ones it led with.
MAX_PAGES_PER_MESSAGE = 8
#: Endpoints remembered across the install - a bound on the file, not a product limit.
MAX_REMEMBERED_ENDPOINTS = 256
#: An endpoint nobody named for this long is forgotten, so a port a different app
#: reuses next week does not open on last week's page.
PAGE_RETENTION_SECONDS = 7 * 24 * 60 * 60
#: The same bound the pane enforces on a page path (`previewLocation.previewPagePath`).
MAX_PAGE_CHARS = 2048
PREVIEW_PAGES_SCHEMA_VERSION = 1

PageSource = Literal["announced", "opened"]

# A loopback URL with an explicit port: a bare `http://localhost/` names no dev
# server anyone could have meant. Whitespace, quotes, angle brackets and backticks
# end it, which covers `<url>`, `"url"` and `` `url` ``.
_LOOPBACK_URL = re.compile(
    r"https?://(?:127\.0\.0\.1|localhost|0\.0\.0\.0|\[::1?\]):\d{1,5}(?:[/?#][^\s<>\"'`]*)?",
    re.IGNORECASE,
)
# Prose punctuation and markdown emphasis a URL never ends with in practice.
_TRAILING = ".,;:!?*_"
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
# Characters left as they are when the page is percent-encoded: every URL
# delimiter and `%`, so an already-encoded path is not encoded twice.
_URL_SAFE = "/?#[]@!$&'()*+,;=:%~-._"


def loopback_entry(path: str, query: str = "", fragment: str = "") -> str:
    """The page a URL names, relative to the server's root.

    The query and fragment are part of the page, not of the proxy base: they pick
    the view a link was printed for (`?year=2026&view=yoy`, `#/settings`), and
    dropping them opened every such link at the page's default view. They never
    reach a registration's ``url``, which stays the bare origin every request is
    proxied to.

    Kept percent-encoded exactly as it arrived: the pane appends it to the route
    verbatim, so decoding it here would turn a `%20` back into a space the browser
    then has to guess about.
    """
    page = path.lstrip("/")
    if query:
        page += "?" + query
    if fragment:
        page += "#" + fragment
    return page


def _trim(candidate: str) -> str:
    """Drop what prose and markdown put after a URL: `.`, `**`, a closing `)`."""
    while candidate:
        last = candidate[-1]
        if last in _TRAILING:
            candidate = candidate[:-1]
        elif last == ")" and candidate.count(")") > candidate.count("("):
            candidate = candidate[:-1]
        elif last == "]" and candidate.count("]") > candidate.count("["):
            candidate = candidate[:-1]
        else:
            break
    return candidate


def valid_page(page: str) -> bool:
    """Whether ``page`` stays inside a Preview's route, by the pane's own rule.

    The pane re-validates anything it mounts (`previewLocation.previewPagePath`);
    this refuses the same things earlier so the registry never stores one: a
    leading slash or backslash, a control character, a `..` segment, or a page
    longer than the pane will take.
    """
    if len(page) > MAX_PAGE_CHARS or _CONTROL.search(page):
        return False
    if page.startswith(("/", "\\")):
        return False
    path = re.split(r"[?#]", page, maxsplit=1)[0]
    return ".." not in path.replace("\\", "/").split("/")


def extract_loopback_pages(text: str) -> list[tuple[int, str]]:
    """``(port, page)`` for each loopback URL in ``text``, first-mentioned first.

    ``page`` is relative to the server's root and keeps its query and fragment
    (`loopback_entry`). A URL repeated in one message is reported once.
    """
    found: list[tuple[int, str]] = []
    for match in _LOOPBACK_URL.finditer(text):
        candidate = _trim(match.group(0))
        try:
            parsed = urlsplit(candidate)
            port = parsed.port
        except ValueError:
            continue
        if port is None or not 1 <= port <= 65535:
            continue
        page = quote(loopback_entry(parsed.path, parsed.query, parsed.fragment), safe=_URL_SAFE)
        if not valid_page(page) or (port, page) in found:
            continue
        found.append((port, page))
        if len(found) >= MAX_PAGES_PER_MESSAGE:
            break
    return found


@dataclass(frozen=True, slots=True)
class PageMark:
    """One page named for an endpoint: what, when, and who named it."""

    page: str
    at: float
    source: PageSource
    session_id: str

    def snapshot(self) -> dict[str, Any]:
        return asdict(self)


class PreviewPages:
    """Remembered pages per (Project, port), mirrored to ``preview_pages.json``.

    A mirror in the same sense as `PreviewStore`: the in-memory map is
    authoritative while the daemon runs, and an unreadable file costs the
    remembered pages and never the daemon's start. Without a path it is memory
    only, which is what a test that does not care about restarts gets.
    """

    def __init__(self, path: Path | None = None, *, clock: Callable[[], float] = time.time) -> None:
        self.path = path
        self._clock = clock
        self._pages: dict[tuple[str, int], list[PageMark]] = {}
        if path is not None:
            self._load(path)

    def get(self, project_id: str, port: int) -> list[PageMark]:
        return list(self._pages.get((project_id, port), ()))

    def note(self, project_id: str, port: int, marks: list[PageMark]) -> bool:
        """Put ``marks`` at the front of the endpoint's list, first one newest.

        A page already listed moves to the front instead of appearing twice.
        Returns whether the list changed, so a caller emits only on a change.
        """
        key = (project_id, port)
        before = self._pages.get(key, [])
        named = {mark.page for mark in marks}
        after = [*marks, *(mark for mark in before if mark.page not in named)]
        after = after[:MAX_PAGES_PER_ENDPOINT]
        if [(mark.page, mark.source) for mark in after] == [
            (mark.page, mark.source) for mark in before
        ]:
            # The same pages in the same order: refresh the dates, say nothing.
            self._pages[key] = after
            return False
        self._pages[key] = after
        self._bound()
        self._persist()
        return True

    def forget(self, project_id: str, port: int) -> None:
        if self._pages.pop((project_id, port), None) is not None:
            log.info("preview pages forgotten project_id=%s port=%d", project_id, port)
            self._persist()

    def _bound(self) -> None:
        now = self._clock()
        stale = [
            key
            for key, marks in self._pages.items()
            if not marks or now - marks[0].at > PAGE_RETENTION_SECONDS
        ]
        for key in stale:
            del self._pages[key]
        if len(self._pages) > MAX_REMEMBERED_ENDPOINTS:
            newest = sorted(self._pages.items(), key=lambda item: item[1][0].at, reverse=True)
            self._pages = dict(newest[:MAX_REMEMBERED_ENDPOINTS])

    def _load(self, path: Path) -> None:
        try:
            parsed = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("preview pages unreadable (%s); starting with none", exc)
            return
        endpoints = parsed.get("endpoints") if isinstance(parsed, dict) else None
        if not isinstance(endpoints, list):
            return
        for endpoint in endpoints[:MAX_REMEMBERED_ENDPOINTS]:
            try:
                key = (str(endpoint["project_id"]), int(endpoint["port"]))
                marks = [
                    PageMark(
                        page=str(mark["page"]),
                        at=float(mark["at"]),
                        source="opened" if mark.get("source") == "opened" else "announced",
                        session_id=str(mark.get("session_id") or ""),
                    )
                    for mark in endpoint["marks"][:MAX_PAGES_PER_ENDPOINT]
                ]
            except (KeyError, TypeError, ValueError):
                continue
            marks = [mark for mark in marks if valid_page(mark.page)]
            if marks:
                self._pages[key] = marks
        self._bound()
        log.info("preview pages restored endpoints=%d", len(self._pages))

    def _persist(self) -> None:
        if self.path is None:
            return
        payload = {
            "schema_version": PREVIEW_PAGES_SCHEMA_VERSION,
            "endpoints": [
                {
                    "project_id": project_id,
                    "port": port,
                    "marks": [mark.snapshot() for mark in marks],
                }
                for (project_id, port), marks in self._pages.items()
            ],
        }
        temporary = self.path.with_suffix(".json.tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            os.replace(temporary, self.path)
        except OSError as exc:
            log.warning("could not persist preview pages (%s)", exc)


def announced_pages(text: str) -> list[list[Any]]:
    """The observer's half: the pages in one assistant message, JSON-ready."""
    if "://" not in text:
        return []
    return [[port, page] for port, page in extract_loopback_pages(text)]


class PreviewPagesService:
    """Records the pages the observer reports, and tells browsers what changed."""

    def __init__(self, registry: PreviewRegistry, events: EventBus) -> None:
        self.registry = registry
        self.events = events
        self._queue: asyncio.Queue[MuxEvent] | None = None
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self._queue = self.events.subscribe(name=PREVIEW_PAGES_SUBSCRIBER)
        self._task = background.start(PREVIEW_PAGES_SUBSCRIBER, self._consume)

    async def stop(self) -> None:
        if self._queue is not None:
            self.events.unsubscribe(self._queue)
        if self._task is not None:
            await background.stop(PREVIEW_PAGES_SUBSCRIBER)
        self._queue = None
        self._task = None

    async def _consume(self) -> None:
        assert self._queue is not None
        while True:
            event = await self._queue.get()
            with background.iteration(PREVIEW_PAGES_SUBSCRIBER):
                await self.handle_event(event)

    async def handle_event(self, event: MuxEvent) -> None:
        if event.type != PAGES_ANNOUNCED_EVENT:
            return
        payload = event.payload or {}
        project_id = str(payload.get("project_id") or "")
        session_id = str(event.session_id or "")
        pages: list[tuple[int, str]] = []
        for item in payload.get("pages") or []:
            try:
                port, page = int(item[0]), str(item[1])
            except (TypeError, ValueError, IndexError):
                continue
            if valid_page(page):
                pages.append((port, page))
        if not project_id or not pages:
            return
        changed = self.registry.note_announced(project_id, session_id, pages)
        for preview_id in changed:
            await self.events.emit(
                PAGES_CHANGED_EVENT,
                session_id=session_id or None,
                source="daemon",
                preview_id=preview_id,
            )
