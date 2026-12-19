"""Session groups: who may put a session where, and what happens to a group over its life.

The rules are tested on `GroupBook`, which is pure. `SessionGroups` is tested over a real
Project store, because the thing that would go wrong there is a write that does not survive,
or one that changes a session a person placed.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from swe_mux import app_keys as keys
from swe_mux.history import HistoryIndex
from swe_mux.projects import ProjectManager
from swe_mux.prompt_queue import QueueError
from swe_mux.routes import session_groups as group_routes
from swe_mux.session_groups import (
    MAX_NAME_LENGTH,
    UNKNOWN_SESSION_SECONDS,
    GroupBook,
    GroupRefused,
    SessionGroups,
    clean_name,
)
from tests.test_mcp import live_session, manager_for, service_for
from tests.test_session_control import _build, _caller

NOW = 1_000_000.0


def _alive(_sid: str) -> bool:
    return True


def _book(*workers: str, parent: str = "lead") -> GroupBook:
    book = GroupBook()
    for worker in workers:
        book.started(parent, worker, NOW)
    return book


def _members(book: GroupBook, group_id: str) -> set[str]:
    return {sid for sid, place in book.places.items() if place.group == group_id}


# --------------------------------------------------------------------- the rules


def test_one_worker_stays_loose_and_the_second_brings_both_into_a_group() -> None:
    book = _book("w1")
    assert book.group_workers("lead", "Auth", _alive, NOW) is None
    book.started("lead", "w2", NOW)
    group = book.group_workers("lead", "Auth", _alive, NOW)
    assert group is not None
    assert (group.shown, group.origin, group.owner) == ("Auth", "auto", "lead")
    assert _members(book, group.id) == {"w1", "w2"}
    # The session a person talks to is not folded away with its workers.
    assert book.group_of("lead") is None


def test_a_worker_that_already_ended_does_not_count_toward_a_group() -> None:
    book = _book("done", "w1")
    assert book.group_workers("lead", "Auth", lambda sid: sid != "done", NOW) is None


def test_later_workers_join_the_group_even_after_it_is_renamed() -> None:
    book = _book("w1", "w2")
    group = book.group_workers("lead", "Auth", _alive, NOW)
    assert group is not None
    group.name = "Login rework"
    book.started("lead", "w3", NOW)
    assert book.group_workers("lead", "Auth", _alive, NOW) is group
    assert _members(book, group.id) == {"w1", "w2", "w3"}
    assert len(book.groups) == 1


def test_groups_stay_flat_so_a_grouped_sessions_worker_joins_its_group() -> None:
    book = _book("w1", "w2")
    group = book.group_workers("lead", "Auth", _alive, NOW)
    assert group is not None
    book.started("w1", "reviewer", NOW)
    assert book.group_workers("w1", "w1", _alive, NOW) is group
    assert len(book.groups) == 1


def test_a_worker_a_person_moved_is_never_gathered_back() -> None:
    book = _book("w1", "w2")
    book.place("w1", "", "user", NOW)
    assert book.group_workers("lead", "Auth", _alive, NOW) is None
    book.started("lead", "w3", NOW)
    group = book.group_workers("lead", "Auth", _alive, NOW)
    assert group is not None
    assert _members(book, group.id) == {"w2", "w3"}


def test_breaking_up_a_workers_group_stops_them_being_grouped_again() -> None:
    book = _book("w1", "w2")
    group = book.group_workers("lead", "Auth", _alive, NOW)
    assert group is not None
    assert set(book.break_up(group.id, NOW)) == {"w1", "w2"}
    for worker in ("w3", "w4"):
        book.started("lead", worker, NOW)
    assert book.group_workers("lead", "Auth", _alive, NOW) is None
    assert book.groups == []


def test_a_restart_or_resume_keeps_the_rows_place_its_workers_and_its_group() -> None:
    book = _book("w1", "w2")
    group = book.group_workers("lead", "Auth", _alive, NOW)
    assert group is not None
    book.replace("w1", "w1b")
    book.replace("lead", "lead-b")
    assert _members(book, group.id) == {"w1b", "w2"}
    assert group.owner == "lead-b"
    book.started("lead-b", "w3", NOW)
    assert book.group_workers("lead-b", "Auth", _alive, NOW) is group


def test_a_group_goes_with_its_last_session_and_not_before() -> None:
    book = _book("w1", "w2")
    group = book.group_workers("lead", "Auth", _alive, NOW)
    assert group is not None
    del book.places["w1"]
    book.tidy(_alive, NOW)
    assert book.groups == [group]
    del book.places["w2"]
    book.tidy(_alive, NOW)
    assert book.groups == []


def test_a_session_the_daemon_does_not_hold_is_given_a_day_before_it_is_forgotten() -> None:
    book = _book("w1")
    book.tidy(lambda _sid: False, NOW + UNKNOWN_SESSION_SECONDS)
    assert "w1" in book.places
    book.tidy(lambda _sid: False, NOW + UNKNOWN_SESSION_SECONDS + 1)
    assert book.places == {}


def test_a_name_finds_its_group_whatever_the_capitals_and_after_a_rename() -> None:
    book = GroupBook()
    group = book.create(name="Auth", origin="agent", asked="Auth")
    assert book.named("AUTH") is group
    group.name = "Login"
    assert book.named("auth") is group
    # A group that has the name now beats one that used to.
    other = book.create(name="Auth", origin="user")
    assert book.named("auth") is other


@pytest.mark.parametrize("bad", ["", "   ", "x" * (MAX_NAME_LENGTH + 1), "a\x07b"])
def test_a_name_is_one_short_printable_line(bad: str) -> None:
    with pytest.raises(GroupRefused) as refused:
        clean_name(bad)
    assert refused.value.code == "invalid_name"


def test_a_name_is_collapsed_to_one_line() -> None:
    assert clean_name("  Auth \n rework ") == "Auth rework"


def test_order_is_refused_when_another_device_moved_first() -> None:
    book = GroupBook()
    a, b = book.create(name="a", origin="user"), book.create(name="b", origin="user")
    with pytest.raises(GroupRefused) as refused:
        book.reorder([b.id, a.id], [b.id, a.id])
    assert refused.value.code == "order_conflict"
    with pytest.raises(GroupRefused):
        book.reorder([b.id], [a.id, b.id])
    book.reorder([b.id, a.id], [a.id, b.id])
    assert [group.name for group in book.groups] == ["b", "a"]


def test_a_document_survives_a_round_trip_and_an_unreadable_one_is_empty() -> None:
    book = _book("w1", "w2")
    book.group_workers("lead", "Auth", _alive, NOW)
    assert GroupBook.parse(book.dump()).dump() == book.dump()
    unreadable: list[object] = [
        None, [], "x", {"groups": 3, "sessions": []}, {"groups": [1, {"name": "no id"}]},
    ]
    for broken in unreadable:
        assert GroupBook.parse(broken).dump() == {"groups": [], "sessions": {}}
    # Membership of a group that is not there reads as loose, never as a dangling id.
    lost = GroupBook.parse({"groups": [], "sessions": {"s": {"group": "gone"}}})
    assert lost.places["s"].group == ""


# ------------------------------------------------------------------- the service


class _Events:
    def __init__(self) -> None:
        self.emitted: list[dict[str, Any]] = []

    async def emit(self, name: str, **payload: Any) -> None:
        self.emitted.append({"name": name, **payload})


class _World:
    """One registered Project, its sessions, and the service over a real store."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.history = HistoryIndex(tmp_path / "mux.db")
        self.projects = ProjectManager(self.history)
        self.events = _Events()
        self.config = SimpleNamespace(session_group_workers=True)
        self.manager = manager_for()
        self.project_id = ""

    async def open(self) -> _World:
        await self.projects.start()
        root = self.tmp_path / "work"
        root.mkdir()
        self.project_id = (await self.projects.create("Work", str(root))).id
        self.groups = SessionGroups(
            projects=self.projects,
            sessions=self.manager,
            events=self.events,
            config=self.config,
        )
        return self

    def session(self, sid: str, **fields: Any) -> Any:
        session = live_session(sid, project_id=self.project_id)
        for key, value in fields.items():
            setattr(session.record, key, value)
        self.manager.sessions[sid] = session
        return session.record

    def shown(self) -> dict[str, set[str]]:
        book = self.groups.book(self.project_id)
        return {group.shown: _members(book, group.id) for group in book.groups}

    def group_id(self, name: str) -> str:
        group = self.groups.book(self.project_id).named(name)
        assert group is not None
        return group.id


@pytest.fixture
async def world(tmp_path: Path) -> Any:
    opened = await _World(tmp_path).open()
    yield opened
    opened.history.close()


async def test_two_spawned_workers_are_grouped_under_their_spawners_name(world: _World) -> None:
    lead = world.session("lead", name="Ship auth")
    assert await world.groups.spawned(lead, world.session("w1")) == ""
    assert await world.groups.spawned(lead, world.session("w2")) == "Ship auth"
    assert world.shown() == {"Ship auth": {"w1", "w2"}}
    assert world.events.emitted[-1]["name"] == "session_groups_changed"
    assert world.events.emitted[-1]["session_ids"] == ["w2"]


async def test_the_arrangement_is_still_there_after_the_daemon_restarts(world: _World) -> None:
    lead = world.session("lead", name="Ship auth")
    for worker in ("w1", "w2"):
        await world.groups.spawned(lead, world.session(worker))
    reopened = ProjectManager(world.history)
    await reopened.start()
    stored = reopened.projects[world.project_id].session_groups
    assert stored == world.projects.projects[world.project_id].session_groups
    # A layout write goes through the same row and must not cost the groups.
    await reopened.update(world.project_id, name="Renamed")
    again = ProjectManager(world.history)
    await again.start()
    assert again.projects[world.project_id].session_groups == stored


async def test_the_switch_stops_new_groups_but_still_files_a_named_one(world: _World) -> None:
    world.config.session_group_workers = False
    lead = world.session("lead")
    for worker in ("w1", "w2"):
        assert await world.groups.spawned(lead, world.session(worker)) == ""
    assert world.shown() == {}
    assert await world.groups.spawned(lead, world.session("w3"), group="Docs") == "Docs"
    # Who started whom is kept, so the agent may still move a worker it started.
    moved = await world.groups.agent_place(lead, world.session("w1"), "docs")
    assert moved["group"] == "Docs"
    assert moved["groups"] == ["Docs"]


async def test_an_agent_moves_itself_and_its_own_workers_and_nobody_else(world: _World) -> None:
    lead, other = world.session("lead"), world.session("other")
    worker = world.session("w1")
    await world.groups.spawned(lead, worker)
    await world.groups.agent_place(lead, lead, "Auth")
    await world.groups.agent_place(lead, worker, "Auth")
    assert world.shown() == {"Auth": {"lead", "w1"}}
    with pytest.raises(GroupRefused) as refused:
        await world.groups.agent_place(other, worker, "Mine")
    assert refused.value.code == "not_yours"
    # Nor may a worker move the session that started it.
    with pytest.raises(GroupRefused):
        await world.groups.agent_place(worker, lead, "")
    assert world.shown() == {"Auth": {"lead", "w1"}}
    left = await world.groups.agent_place(lead, lead, "")
    assert left["group"] is None
    assert world.shown() == {"Auth": {"w1"}}


async def test_an_agent_cannot_move_what_a_person_placed(world: _World) -> None:
    lead, worker = world.session("lead"), world.session("w1")
    await world.groups.spawned(lead, worker)
    await world.groups.create(world.project_id, "Keep here", ["w1"])
    for name in ("Auth", ""):
        with pytest.raises(GroupRefused) as refused:
            await world.groups.agent_place(lead, worker, name)
        assert refused.value.code == "placed_by_user"
    # Asking for where it already is changes nothing, so it is not an error.
    assert (await world.groups.agent_place(lead, worker, "keep here"))["group"] == "Keep here"
    assert world.shown() == {"Keep here": {"w1"}}
    place = world.groups.book(world.project_id).places["w1"]
    assert place.by == "user"


async def test_a_dismissed_spawner_leaves_its_groups_name_behind(world: _World) -> None:
    lead = world.session("lead", name="claude-1a2b")
    workers = [world.session(sid) for sid in ("w1", "w2")]
    for worker in workers:
        await world.groups.spawned(lead, worker)
    lead.name = "Ship auth"
    assert await world.groups.names(world.manager.sessions.values()) == {
        "w1": "Ship auth",
        "w2": "Ship auth",
    }
    del world.manager.sessions["lead"]
    await world.groups.removed(lead)
    assert world.shown() == {"Ship auth": {"w1", "w2"}}
    for worker in workers:
        await world.groups.removed(worker)
    assert world.shown() == {}


async def test_a_person_creates_renames_orders_empties_and_breaks_up(world: _World) -> None:
    for sid in ("a", "b", "c"):
        world.session(sid)
    project = world.project_id
    await world.groups.create(project, "One", ["a"])
    await world.groups.create(project, "Two", ["b", "c"])
    one, two = world.group_id("One"), world.group_id("Two")
    await world.groups.reorder(project, [two, one], [one, two])
    await world.groups.rename(project, two, "Second")
    assert list(world.shown()) == ["Second", "One"]
    await world.groups.move(project, ["a"], two)
    assert world.shown() == {"Second": {"a", "b", "c"}}
    await world.groups.move(project, ["a"], "")
    assert world.shown() == {"Second": {"b", "c"}}
    await world.groups.break_up(project, two)
    assert world.shown() == {}


async def test_requests_that_no_longer_make_sense_are_refused_by_code(world: _World) -> None:
    world.session("a")
    project = world.project_id
    cases = [
        (world.groups.create(project, "  ", ["a"]), "invalid_name"),
        (world.groups.create(project, "X", []), "no_sessions"),
        (world.groups.create(project, "X", ["nope"]), "unknown_session"),
        (world.groups.move(project, ["a"], "gone"), "unknown_group"),
        (world.groups.rename(project, "gone", "X"), "unknown_group"),
        (world.groups.rename("gone", "gone", "X"), "unknown_project"),
    ]
    for call, code in cases:
        with pytest.raises(GroupRefused) as refused:
            await call
        assert refused.value.code == code
    assert world.events.emitted == []


async def test_a_branch_a_person_opens_stays_beside_its_source(world: _World) -> None:
    world.session("a")
    await world.groups.create(world.project_id, "One", ["a"])
    await world.groups.follow("a", world.session("copy"))
    assert world.shown() == {"One": {"a", "copy"}}
    await world.groups.follow("loose", world.session("other"))
    assert world.shown() == {"One": {"a", "copy"}}


async def test_filing_a_session_never_fails_the_spawn_it_belongs_to(world: _World) -> None:
    async def broken(*_args: Any) -> None:
        raise OSError("disk full")

    world.projects.set_session_groups = broken  # type: ignore[method-assign]
    assert await world.groups.spawned(world.session("lead"), world.session("w1"), group="X") == ""


# -------------------------------------------------------- where the rules are reached


async def test_an_agents_spawn_is_filed_and_the_answer_says_where(world: _World) -> None:
    caller = _caller()
    caller.record.project_id = world.project_id
    world.manager.sessions[caller.record.id] = caller
    started = iter(("w1", "w2", "w3"))

    async def spawn_op(_body: dict[str, Any]) -> Any:
        sid = next(started)
        world.session(sid)
        return world.manager.sessions[sid]

    service = _build(
        caller, spawn_grant="granted", spawn_op=spawn_op, projects=world.projects,
        groups=world.groups,
    )
    assert "group" not in await service.spawn(caller, prompt="one", backend="claude")
    second = await service.spawn(caller, prompt="two", backend="claude")
    assert second["group"] == caller.record.name
    third = await service.spawn(caller, prompt="three", backend="claude", group="Docs")
    assert third["group"] == "Docs"
    assert world.shown() == {caller.record.name: {"w1", "w2"}, "Docs": {"w3"}}


async def test_a_spawn_that_dies_leaves_no_group_behind(world: _World) -> None:
    caller = _caller()
    caller.record.project_id = world.project_id

    async def spawn_op(_body: dict[str, Any]) -> Any:
        world.session("w1")
        return world.manager.sessions["w1"]

    async def settle_op(_session: Any) -> str:
        return "unknown model"

    service = _build(
        caller, spawn_grant="granted", spawn_op=spawn_op, settle_op=settle_op,
        projects=world.projects, groups=world.groups,
    )
    with pytest.raises(QueueError):
        await service.spawn(caller, prompt="go", backend="claude", group="Docs")
    assert world.shown() == {}


async def test_a_bad_group_name_is_refused_before_anything_starts() -> None:
    caller = _caller()

    async def spawn_op(_body: dict[str, Any]) -> Any:
        raise AssertionError("nothing may be started")

    service = _build(caller, spawn_grant="granted", spawn_op=spawn_op)
    with pytest.raises(QueueError) as refused:
        await service.spawn(caller, prompt="go", group="x" * (MAX_NAME_LENGTH + 1))
    assert refused.value.code == "invalid_name"


async def test_a_drafted_spawn_carries_its_group_to_the_approval() -> None:
    caller = _caller()
    drafted: list[dict[str, Any]] = []

    async def draft_spawn(_caller: Any, **kwargs: Any) -> dict[str, Any]:
        drafted.append(kwargs)
        return {"request_id": "r1", "status": "drafted"}

    service = _build(caller, spawn_grant="draft", draft_spawn=draft_spawn)
    await service.spawn(caller, prompt="go", backend="claude", group=" Docs ")
    assert drafted[0]["group"] == "Docs"


async def test_the_tool_files_the_caller_and_a_list_shows_and_finds_the_group(
    world: _World,
) -> None:
    caller = live_session("lead", project_id=world.project_id, token="tok")
    world.manager.sessions["lead"] = caller
    world.session("other")
    service = service_for(*world.manager.sessions.values())
    service.session_groups = world.groups
    placed = await service.dispatch_tool(caller, "set_session_group", {"group": "Auth"})
    assert (placed["session_id"], placed["group"]) == ("lead", "Auth")
    listed = await service.dispatch_tool(caller, "list_sessions", {"query": "auth"})
    assert [(row["session_id"], row["group"]) for row in listed["sessions"]] == [("lead", "Auth")]
    everyone = await service.dispatch_tool(caller, "list_sessions", {})
    assert all("group" not in row for row in everyone["sessions"] if row["session_id"] == "other")
    assert (await service.dispatch_tool(caller, "get_session", {}))["group"] == "Auth"
    with pytest.raises(QueueError) as refused:
        await service.dispatch_tool(
            caller, "set_session_group", {"session_id": "other", "group": "Auth"}
        )
    assert refused.value.code == "not_yours"


async def test_a_person_edits_groups_over_http_and_an_agents_pane_may_not(world: _World) -> None:
    for sid in ("a", "b"):
        world.session(sid)
    app = web.Application()
    app[keys.SESSION_GROUPS] = world.groups
    app[keys.PROJECTS] = world.projects
    app[keys.SESSIONS] = world.manager
    app.add_routes(list(group_routes.ROUTES))
    base = f"/api/projects/{world.project_id}/session-groups"
    async with TestClient(TestServer(app)) as client:
        made = await client.post(base, json={"name": "One", "session_ids": ["a"]})
        document = (await made.json())["session_groups"]
        group = document["groups"][0]["id"]
        assert document["sessions"]["a"]["by"] == "user"
        renamed = await client.patch(f"{base}/{group}", json={"name": "First"})
        assert (await renamed.json())["session_groups"]["groups"][0]["name"] == "First"
        await client.put(f"{base}/members", json={"session_ids": ["b"], "group_id": group})
        assert world.shown() == {"First": {"a", "b"}}
        stale = await client.put(
            f"{base}/order", json={"group_ids": [group], "expected_order": []}
        )
        assert (stale.status, (await stale.json())["code"]) == (409, "order_conflict")
        gone = await client.put(f"{base}/members", json={"session_ids": ["a"], "group_id": "x"})
        assert gone.status == 404

        agent = live_session("agent", project_id=world.project_id, token="tok")
        world.manager.sessions["agent"] = agent
        refused = await client.delete(
            f"{base}/{group}",
            headers={"X-Mux-Caller-Session": "agent", "X-Mux-Caller-Token": "tok"},
        )
        assert refused.status == 403
        assert world.shown() == {"First": {"a", "b"}}
        assert (await client.delete(f"{base}/{group}")).status == 200
        assert world.shown() == {}


async def test_a_schedules_run_is_filed_under_its_group_by_whoever_wrote_it(
    world: _World,
) -> None:
    first = world.session("s1")
    assert await world.groups.scheduled(first, "Intelligence", by="user", schedule_id="sch_1") == (
        "Intelligence"
    )
    # The same group whatever the capitals, so a schedule's runs gather under one heading.
    assert await world.groups.scheduled(world.session("s2"), "intelligence", by="agent") == (
        "Intelligence"
    )
    assert world.shown() == {"Intelligence": {"s1", "s2"}}
    book = world.groups.book(world.project_id)
    # A person's schedule places as a person would, so no agent may move the row later.
    assert (book.places["s1"].by, book.places["s2"].by) == ("user", "agent")
    # A name the sidebar would refuse files nothing, and fails nothing.
    assert await world.groups.scheduled(world.session("s3"), "x" * 61, by="user") == ""
    assert "s3" not in world.groups.book(world.project_id).places
