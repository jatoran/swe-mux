"""Session groups: named, foldable sets of one Project's sessions.

Not the sidebar's Groups of *Projects* (`ProjectGroupRecord`), which is why every name here
says "session group".

A Project carries one document (`ProjectRecord.session_groups`, stored beside its layout),
because everything in it is about that Project's sidebar and has to change together::

    {"groups":   [{"id", "name", "label", "origin", "owner", "asked"}, ...],
     "sessions": {session_id: {"parent", "group", "by", "auto_off", "at"}}}

`GroupBook` is that document with its rules, pure and synchronous. `SessionGroups` is the
daemon's one writer of it. Four rules decide the design:

- **A person's placement is final.** Every membership records who made it, and nothing an
  agent or the daemon does moves a session a person placed, including one they took out of a
  group.
- **A group is not a pane.** Membership never touches the layout, so grouping a session
  neither moves its tab nor changes what is on screen.
- **Groups are flat.** A worker started from inside a group joins that group.
- **A group lasts as long as its sessions do.** An ended session keeps its place, so resuming
  it returns it; a group none of the Project's sessions belong to is dropped.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, Literal, TypeVar

from . import session_titles
from .ui_messages import ui_message

log = logging.getLogger(__name__)

Placer = Literal["user", "agent", "auto"]
PLACERS: tuple[Placer, ...] = ("user", "agent", "auto")

#: A heading in a 254px column. Longer than that is a description, not a name.
MAX_NAME_LENGTH = 60

#: How many live workers one session needs before they are grouped for it. One helper beside
#: its parent reads fine on its own, and a heading over a single row is only noise.
AUTO_GROUP_WORKERS = 2

#: How long a session this daemon does not hold keeps its entry. Normally it leaves with the
#: session; this covers ended sessions a restart did not bring back, and waits long enough
#: that one whose supervisor is briefly unreachable is not mistaken for gone.
UNKNOWN_SESSION_SECONDS = 86400.0

_DEAD_STATES = frozenset({"exited", "crashed"})

T = TypeVar("T")


class GroupRefused(ValueError):
    """A request this module will not carry out, with a code an agent can act on."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(slots=True)
class SessionGroup:
    id: str
    #: What a person or an agent called it. Empty follows the owner's name.
    name: str = ""
    #: The owner's name when this was last written, shown once the owner is gone.
    label: str = ""
    origin: Placer = "user"
    #: The session whose workers these are, or the agent that made the group.
    owner: str = ""
    #: The name an agent first asked for. A person may rename the group since, and the agent
    #: still asking for the old name means this one rather than a second.
    asked: str = ""

    @property
    def shown(self) -> str:
        return self.name or self.label


@dataclass(slots=True)
class SessionPlace:
    #: The session that started this one, "" when a person did.
    parent: str = ""
    #: "" is loose.
    group: str = ""
    by: Placer = "auto"
    #: This session's workers are not to be grouped for it: a person broke that group up.
    auto_off: bool = False
    at: float = 0.0


def clean_name(value: object) -> str:
    """One printable line, or a refusal."""
    name = " ".join(str(value or "").split())
    if not name:
        raise GroupRefused("invalid_name", ui_message("session_groups.name_required"))
    if len(name) > MAX_NAME_LENGTH or not name.isprintable():
        raise GroupRefused(
            "invalid_name", ui_message("session_groups.name_invalid", limit=MAX_NAME_LENGTH)
        )
    return name


@dataclass(slots=True)
class GroupBook:
    """One Project's session groups, in sidebar order, and where each session sits."""

    groups: list[SessionGroup] = field(default_factory=list)
    places: dict[str, SessionPlace] = field(default_factory=dict)

    @classmethod
    def parse(cls, document: object) -> GroupBook:
        """Read a stored document, keeping only what is well formed.

        Never raises: a Project whose groups cannot be read still has to open, and what is
        lost is an arrangement.
        """
        source = document if isinstance(document, dict) else {}
        book = cls()
        raw_groups = source.get("groups")
        for raw in raw_groups if isinstance(raw_groups, list) else []:
            if not isinstance(raw, dict) or not str(raw.get("id") or ""):
                continue
            if book.group(str(raw["id"])) is None:
                book.groups.append(
                    SessionGroup(
                        id=str(raw["id"]),
                        name=str(raw.get("name") or ""),
                        label=str(raw.get("label") or ""),
                        origin=_placer(raw.get("origin")),
                        owner=str(raw.get("owner") or ""),
                        asked=str(raw.get("asked") or ""),
                    )
                )
        known = {group.id for group in book.groups}
        raw_places = source.get("sessions")
        for session_id, raw in (raw_places if isinstance(raw_places, dict) else {}).items():
            if not isinstance(raw, dict):
                continue
            group = str(raw.get("group") or "")
            at = raw.get("at")
            book.places[str(session_id)] = SessionPlace(
                parent=str(raw.get("parent") or ""),
                group=group if group in known else "",
                by=_placer(raw.get("by")),
                auto_off=bool(raw.get("auto_off")),
                at=float(at) if isinstance(at, int | float) else 0.0,
            )
        return book

    def dump(self) -> dict[str, Any]:
        return {
            "groups": [
                {
                    "id": group.id,
                    "name": group.name,
                    "label": group.label,
                    "origin": group.origin,
                    "owner": group.owner,
                    "asked": group.asked,
                }
                for group in self.groups
            ],
            "sessions": {
                session_id: {
                    "parent": place.parent,
                    "group": place.group,
                    "by": place.by,
                    "auto_off": place.auto_off,
                    "at": place.at,
                }
                for session_id, place in self.places.items()
            },
        }

    # ------------------------------------------------------------------ reads

    def group(self, group_id: str) -> SessionGroup | None:
        return next((group for group in self.groups if group.id == group_id), None)

    def require(self, group_id: str) -> SessionGroup:
        group = self.group(group_id)
        if group is None:
            raise GroupRefused("unknown_group", ui_message("session_groups.unknown_group"))
        return group

    def group_of(self, session_id: str) -> SessionGroup | None:
        place = self.places.get(session_id)
        return self.group(place.group) if place is not None and place.group else None

    def named(self, name: str) -> SessionGroup | None:
        """The group this name means, whatever its capitals.

        A current name wins over one a group used to be asked for by, so renaming a group
        never shadows another that has the name now.
        """
        wanted = name.casefold()
        current = (group for group in self.groups if group.shown.casefold() == wanted)
        asked = (group for group in self.groups if group.asked.casefold() == wanted)
        return next(current, None) or next(asked, None)

    def workers_of(self, parent: str) -> list[str]:
        return [sid for sid, place in self.places.items() if place.parent == parent]

    # ----------------------------------------------------------------- writes

    def create(
        self, *, name: str = "", label: str = "", origin: Placer, owner: str = "", asked: str = ""
    ) -> SessionGroup:
        group = SessionGroup(
            id=str(uuid.uuid4()), name=name, label=label, origin=origin, owner=owner, asked=asked
        )
        self.groups.append(group)
        return group

    def place(self, session_id: str, group_id: str, by: Placer, now: float) -> None:
        if group_id:
            self.require(group_id)
        place = self.places.setdefault(session_id, SessionPlace())
        place.group, place.by, place.at = group_id, by, now

    def started(self, parent: str, child: str, now: float) -> None:
        """Record who started ``child``. Where it sits is decided separately."""
        place = self.places.setdefault(child, SessionPlace(at=now))
        place.parent = parent

    def group_workers(
        self, parent: str, label: str, live: Callable[[str], bool], now: float
    ) -> SessionGroup | None:
        """Put ``parent``'s loose workers together, once there are enough of them.

        A worker of a grouped session joins that group at once: groups do not nest, and the
        session that started it is already filed there. Otherwise the parent stays outside,
        so folding its workers away never hides the session a person is talking to.
        """
        loose = [
            sid
            for sid in self.workers_of(parent)
            if not self.places[sid].group and self.places[sid].by != "user" and live(sid)
        ]
        if not loose:
            return None
        group = self.group_of(parent) or next(
            (item for item in self.groups if item.origin == "auto" and item.owner == parent), None
        )
        if group is None:
            above = self.places.get(parent)
            if len(loose) < AUTO_GROUP_WORKERS or (above is not None and above.auto_off):
                return None
            group = self.create(label=label, origin="auto", owner=parent)
        for sid in loose:
            self.place(sid, group.id, "auto", now)
        return group

    def break_up(self, group_id: str, now: float) -> list[str]:
        """Dissolve a group on a person's word. Its sessions stay out until one says otherwise."""
        group = self.require(group_id)
        members = [sid for sid, place in self.places.items() if place.group == group_id]
        for sid in members:
            self.place(sid, "", "user", now)
        if group.origin == "auto" and group.owner:
            owner = self.places.setdefault(group.owner, SessionPlace(at=now))
            owner.auto_off = True
        self.groups.remove(group)
        return members

    def reorder(self, ordered: list[str], expected: list[str]) -> None:
        current = [group.id for group in self.groups]
        if expected != current:
            raise GroupRefused("order_conflict", ui_message("session_groups.order_conflict"))
        if sorted(ordered) != sorted(current):
            raise GroupRefused("invalid_order", ui_message("session_groups.order_incomplete"))
        self.groups.sort(key=lambda group: ordered.index(group.id))

    def replace(self, old: str, new: str) -> None:
        """Follow one sidebar row across a restart or resume, which gives it a new id."""
        carried = self.places.pop(old, None)
        if carried is not None:
            started_by = self.places.get(new)
            if started_by is not None and not carried.parent:
                carried.parent = started_by.parent
            self.places[new] = carried
        for place in self.places.values():
            if place.parent == old:
                place.parent = new
        for group in self.groups:
            if group.owner == old:
                group.owner = new

    def tidy(self, known: Callable[[str], bool], now: float) -> None:
        """Drop entries for sessions long gone, and groups nothing belongs to."""
        for sid, place in list(self.places.items()):
            if not known(sid) and now - place.at > UNKNOWN_SESSION_SECONDS:
                del self.places[sid]
        used = {place.group for place in self.places.values()}
        self.groups = [group for group in self.groups if group.id in used]


def _placer(value: object) -> Placer:
    for placer in PLACERS:
        if placer == value:
            return placer
    return "user"


class SessionGroups:
    """The one writer of every Project's session groups."""

    def __init__(
        self,
        *,
        projects: Any,
        sessions: Any,
        events: Any,
        config: Any,
        titles: Any = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.projects = projects
        self.sessions = sessions
        self.events = events
        self.config = config
        self._titles = titles
        self._clock = clock
        # Every write reads the document, changes it and puts it back, across awaits.
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ reads

    def book(self, project_id: str) -> GroupBook:
        project = self.projects.projects.get(project_id)
        return GroupBook.parse(getattr(project, "session_groups", None))

    async def names(self, sessions: Iterable[Any]) -> dict[str, str]:
        """The shown group name of each of these sessions that is in one."""
        books: dict[str, GroupBook] = {}
        found: dict[str, SessionGroup] = {}
        for session in sessions:
            record = session.record
            project_id = str(record.project_id or "")
            book = books.setdefault(project_id, self.book(project_id))
            group = book.group_of(str(record.id))
            if group is not None:
                found[str(record.id)] = group
        owners = await self._owner_names(found.values())
        return {
            sid: group.name or owners.get(group.owner) or group.label
            for sid, group in found.items()
        }

    # ------------------------------------------------------- what the daemon does

    async def spawned(self, parent: Any, child: Any, *, group: str = "") -> str:
        """File a session an agent started. Returns the name of the group it is in.

        Never raises: where a row is drawn may not fail a session that is already running.
        """
        try:
            return await self._spawned(parent, child, group)
        except Exception:  # noqa: BLE001 - arrangement never costs a running session
            log.exception(
                "session_group_spawn_failed parent=%s session=%s", parent.id, child.id
            )
            return ""

    async def _spawned(self, parent: Any, child: Any, name: str) -> str:
        parent_id, child_id = str(parent.id), str(child.id)
        label = (await self._record_names([parent]))[parent_id]
        now = self._clock()

        def change(book: GroupBook) -> SessionGroup | None:
            book.started(parent_id, child_id, now)
            if name:
                target = book.named(name) or book.create(
                    name=name, origin="agent", owner=parent_id, asked=name
                )
                book.place(child_id, target.id, "agent", now)
                return target
            if not self.config.session_group_workers:
                return None
            return book.group_workers(parent_id, label, self._live, now)

        group = await self._edit(
            str(child.project_id or ""), change, "spawned", "agent", sessions=[child_id]
        )
        return group.shown if group is not None else ""

    async def scheduled(
        self, child: Any, name: str, *, by: Placer, schedule_id: str = ""
    ) -> str:
        """File a session a schedule started under the group the schedule names.

        Placed by whoever wrote the schedule: ``user`` for a person's, which no agent may
        move afterwards, and ``agent`` for an agent's. The group is made when it does not
        exist yet - it disappears with its last session, while the schedule that names it
        waits for its next run. Returns the group's shown name. Never raises: where a row
        is drawn may not fail a session that is already running.
        """
        try:
            wanted = clean_name(name)
            child_id = str(child.id)
            now = self._clock()

            def change(book: GroupBook) -> SessionGroup | None:
                place = book.places.get(child_id)
                if place is not None and place.by == "user" and place.group:
                    # A brand-new session has no place; this is only belt and braces.
                    return book.group(place.group)
                target = book.named(wanted) or book.create(
                    name=wanted, origin=by, owner="", asked=wanted
                )
                book.place(child_id, target.id, by, now)
                return target

            group = await self._edit(
                str(child.project_id or ""), change, "scheduled", by, sessions=[child_id]
            )
            return group.shown if group is not None else ""
        except Exception:  # noqa: BLE001 - arrangement never costs a running session
            log.exception(
                "session_group_schedule_failed schedule_id=%s session=%s group=%r",
                schedule_id,
                getattr(child, "id", ""),
                name,
            )
            return ""

    async def follow(self, source_id: str, child: Any) -> None:
        """Keep a session a person branched beside the one it came from."""

        def change(book: GroupBook) -> SessionGroup | None:
            group = book.group_of(source_id)
            if group is not None:
                book.place(str(child.id), group.id, "auto", self._clock())
            return group

        try:
            await self._edit(
                str(child.project_id or ""), change, "branched", "user", sessions=[str(child.id)]
            )
        except Exception:  # noqa: BLE001 - as `spawned`
            log.exception("session_group_follow_failed session=%s", child.id)

    async def replaced(self, old_id: str, new_id: str) -> None:
        """Carry a row's place, and everything pointing at it, onto its new session id."""
        await self._everywhere(lambda book: book.replace(old_id, new_id), "replaced", [new_id])

    async def removed(self, record: Any) -> None:
        """Forget a dismissed session, and its group when it was the last one in it.

        Its record and not just its id: a group still named after it needs the name once more.
        """
        session_id = str(record.id)
        await self._everywhere(
            lambda book: book.places.pop(session_id, None),
            "session_removed",
            [session_id],
            leaving=record,
        )

    # --------------------------------------------------------- what an agent may do

    async def agent_place(self, caller: Any, target: Any, name: str) -> dict[str, Any]:
        """Move ``target`` into the group called ``name``, or out of any when it is empty."""
        caller_id, target_id = str(caller.id), str(target.id)
        wanted = clean_name(name) if str(name or "").strip() else ""
        now = self._clock()

        def change(book: GroupBook) -> SessionGroup | None:
            place = book.places.get(target_id)
            if target_id != caller_id and (place is None or place.parent != caller_id):
                raise GroupRefused(
                    "not_yours", ui_message("session_groups.not_your_session")
                )
            group = (
                (book.named(wanted) or book.create(
                    name=wanted, origin="agent", owner=caller_id, asked=wanted
                ))
                if wanted
                else None
            )
            group_id = group.id if group is not None else ""
            if place is not None and place.by == "user" and place.group != group_id:
                raise GroupRefused(
                    "placed_by_user", ui_message("session_groups.placed_by_user")
                )
            if place is None or place.group != group_id:
                book.place(target_id, group_id, "agent", now)
            return group

        project_id = str(target.project_id or "")
        group = await self._edit(project_id, change, "moved", "agent", sessions=[target_id])
        book = self.book(project_id)
        return {
            "session_id": target_id,
            "group": group.shown if group is not None else None,
            # So the next session goes into this one rather than a near-duplicate of it.
            "groups": [item.shown for item in book.groups],
        }

    # -------------------------------------------------------- what a person may do

    async def create(self, project_id: str, name: object, session_ids: list[str]) -> None:
        label = clean_name(name)
        self._own(project_id, session_ids)
        if not session_ids:
            raise GroupRefused("no_sessions", ui_message("session_groups.sessions_required"))

        def change(book: GroupBook) -> SessionGroup:
            group = book.create(name=label, origin="user")
            for sid in session_ids:
                book.place(sid, group.id, "user", self._clock())
            return group

        await self._edit(project_id, change, "created", "user", sessions=session_ids)

    async def rename(self, project_id: str, group_id: str, name: object) -> None:
        label = clean_name(name)

        def change(book: GroupBook) -> SessionGroup:
            group = book.require(group_id)
            group.name = label
            return group

        await self._edit(project_id, change, "renamed", "user")

    async def break_up(self, project_id: str, group_id: str) -> None:
        freed: list[str] = []

        def change(book: GroupBook) -> SessionGroup:
            group = book.require(group_id)
            freed.extend(book.break_up(group_id, self._clock()))
            return group

        await self._edit(project_id, change, "broken_up", "user", sessions=freed)

    async def move(self, project_id: str, session_ids: list[str], group_id: str) -> None:
        self._own(project_id, session_ids)

        def change(book: GroupBook) -> SessionGroup | None:
            for sid in session_ids:
                book.place(sid, group_id, "user", self._clock())
            return book.group(group_id)

        await self._edit(project_id, change, "moved", "user", sessions=session_ids)

    async def reorder(self, project_id: str, ordered: list[str], expected: list[str]) -> None:
        def change(book: GroupBook) -> None:
            book.reorder(ordered, expected)

        await self._edit(project_id, change, "reordered", "user")

    # --------------------------------------------------------------- internals

    def _known(self, session_id: str) -> bool:
        return session_id in self.sessions.sessions

    def _live(self, session_id: str) -> bool:
        session = self.sessions.sessions.get(session_id)
        return session is not None and session.record.state not in _DEAD_STATES

    def _own(self, project_id: str, session_ids: list[str]) -> None:
        for sid in session_ids:
            session = self.sessions.sessions.get(sid)
            if session is None or str(session.record.project_id or "") != project_id:
                raise GroupRefused(
                    "unknown_session", ui_message("session_groups.unknown_session")
                )

    async def _owner_names(
        self, groups: Iterable[SessionGroup], leaving: Any = None
    ) -> dict[str, str]:
        """What the owners of unnamed groups are called now, for those still here."""
        owners = {group.owner for group in groups if not group.name and group.owner}
        records = [
            self.sessions.sessions[sid].record
            for sid in owners
            if sid in self.sessions.sessions
        ]
        if leaving is not None and str(leaving.id) in owners:
            records.append(leaving)
        return await self._record_names(records) if records else {}

    async def _record_names(self, records: list[Any]) -> dict[str, str]:
        titles = await session_titles.generated_titles(
            self._titles, {session_titles.record_run_id(record) for record in records}
        )
        return {
            str(record.id): session_titles.record_display_name(record, titles)
            for record in records
        }

    async def _everywhere(
        self,
        change: Callable[[GroupBook], object],
        action: str,
        sessions: list[str],
        *,
        leaving: Any = None,
    ) -> None:
        # Every Project, because a session's workers may be in another one.
        for project_id in list(self.projects.projects):
            try:
                await self._edit(
                    project_id, change, action, "daemon", sessions=sessions, leaving=leaving
                )
            except Exception:  # noqa: BLE001 - as `spawned`
                log.exception(
                    "session_group_upkeep_failed project=%s action=%s", project_id, action
                )

    async def _edit(
        self,
        project_id: str,
        change: Callable[[GroupBook], T],
        action: str,
        by: str,
        *,
        sessions: list[str] | None = None,
        leaving: Any = None,
    ) -> T:
        """Apply ``change`` to one Project's book, and say so when it changed anything."""
        async with self._lock:
            if project_id not in self.projects.projects:
                raise GroupRefused("unknown_project", ui_message("session_groups.unknown_project"))
            book = self.book(project_id)
            before = book.dump()
            # An unnamed group goes by its owner's name, and this is the copy that outlives
            # the owner. A new title alone is not an edit, except as the owner leaves: after
            # that there is nobody to ask.
            owners = await self._owner_names(book.groups, leaving)
            for item in book.groups:
                item.label = owners.get(item.owner) or item.label
            if leaving is None:
                before = book.dump()
            result = change(book)
            book.tidy(self._known, self._clock())
            after = book.dump()
            if after == before:
                return result
            await self.projects.set_session_groups(project_id, after)
        group = result if isinstance(result, SessionGroup) else None
        detail = {
            "project_id": project_id,
            "action": action,
            "by": by,
            "group_id": group.id if group is not None else "",
            "group_name": group.shown if group is not None else "",
            "session_ids": list(sessions or []),
        }
        log.info(
            "session_groups_changed project_id=%s action=%s by=%s group_id=%s sessions=%s "
            "groups=%d",
            project_id,
            action,
            by,
            detail["group_id"] or "-",
            ",".join(detail["session_ids"]) or "-",
            len(after["groups"]),
        )
        await self.events.emit("session_groups_changed", source=by, **detail)
        return result
