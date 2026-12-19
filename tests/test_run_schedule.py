"""Running a schedule on demand, and filing a schedule's runs under a session group.

`mux.run_schedule` fires a schedule once, now, through the scheduler's own run-now path:
its own prompt and model, a fresh occurrence key so the cadence and the next fire are
untouched, and every fire guard a timer fire meets. Who may is exactly who may change
the schedule. The run lands in the schedule's history as `origin = 'agent'`, naming the
session that asked.

A schedule's `group` files each spawned run under that session-group heading, placed by
whoever wrote the schedule, and is what the Schedule tab sections by.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from swe_mux.schedule_authoring import ScheduleAuthoringService
from swe_mux.schedule_store import ScheduleStore
from swe_mux.scheduler import ScheduleService
from swe_mux.schedules import ScheduleError, parse_spec

from .test_agent_schedules import NOW, FakeAutomationStore, World, another_agent, refusal


class FakeGroups:
    """Records what the scheduler asked `SessionGroups.scheduled` to do."""

    def __init__(self) -> None:
        self.filed: list[tuple[str, str, str, str]] = []

    async def scheduled(self, child: Any, name: str, *, by: str, schedule_id: str = "") -> str:
        self.filed.append((str(child.id), name, by, schedule_id))
        return name


class RunWorld(World):
    """The agent-schedule world, with run-now and session groups wired as the daemon does."""

    def __init__(self, tmp_path: Path) -> None:
        super().__init__(tmp_path)
        self.groups = FakeGroups()
        self.scheduler = ScheduleService(
            store=self.store,
            projects=self.projects,
            sessions=self.sessions,
            config=self.config,
            events=self.events,
            automation_gate=self._gate,
            spawn_op=self._spawn,
            enqueue=self._enqueue,
            send_hold=self._send_hold,
            history=self.history,
            automation_store=FakeAutomationStore(),
            schedule_grant=self._grant,
            session_groups=self.groups,
            clock=lambda: self.now,
        )
        self.authoring = ScheduleAuthoringService(
            store=self.store,
            projects=self.projects,
            sessions=self.sessions,
            config=self.config,
            events=self.events,
            automation_gate=self._gate,
            schedule_grant=self._grant,
            history=self.history,
            enqueue=self._enqueue,
            run_now=self.scheduler.run_now,
            clock=lambda: self.now,
        )

    async def run(self, schedule_id: str, caller: Any = None) -> dict[str, Any]:
        return await self.authoring.run(caller or self.caller, {"schedule_id": schedule_id})

    async def history(self, schedule_id: str) -> list[dict[str, Any]]:  # type: ignore[override]
        return await self.store.runs(schedule_id)


@pytest.fixture
def world(tmp_path: Path) -> Any:
    made = RunWorld(tmp_path)
    yield made
    made.store.close()


async def test_an_agent_runs_a_schedule_now_without_touching_its_timing(world: RunWorld) -> None:
    made = await world.ask(cron="0 9 * * *", prompt="Review the procurement feed.")
    before = await world.store.get(made["schedule_id"])
    assert before is not None

    result = await world.run(made["schedule_id"])

    assert result["status"] == "spawned"
    assert result["run"]["origin"] == "agent"
    assert result["run"]["session_id"] == "pty-new-1"
    assert "Review the procurement feed." in world.spawned[0]["seed_text"]
    after = await world.store.get(made["schedule_id"])
    assert after is not None
    assert after["next_fire_at"] == before["next_fire_at"], "the cadence is untouched"
    assert after["enabled"] is True
    (run,) = await world.store.runs(made["schedule_id"])
    assert (run["origin"], run["requested_by"], run["requested_by_name"]) == (
        "agent",
        "pty-me",
        "planner",
    )


async def test_the_overlap_rule_still_applies_and_the_skip_is_reported(world: RunWorld) -> None:
    made = await world.ask(cron="0 9 * * *")
    await world.run(made["schedule_id"])
    again = await world.run(made["schedule_id"])
    assert again["status"] == "skipped"
    assert again["run"]["reason"]
    assert "overlap rule" in again["note"]
    assert len(world.spawned) == 1


async def test_the_daily_cap_still_applies(world: RunWorld) -> None:
    made = await world.ask(cron="0 9 * * *", daily_run_cap=1, overlap="allow")
    assert (await world.run(made["schedule_id"]))["status"] == "spawned"
    assert (await world.run(made["schedule_id"]))["status"] == "skipped"
    assert len(world.spawned) == 1


async def test_any_agent_may_run_what_it_may_change(world: RunWorld) -> None:
    made = await world.ask(cron="0 9 * * *")
    result = await world.run(made["schedule_id"], caller=another_agent())
    assert result["status"] == "spawned"
    (run,) = await world.store.runs(made["schedule_id"])
    assert run["requested_by"] == "pty-other"


async def test_a_persons_schedule_is_theirs_to_run(world: RunWorld) -> None:
    project = world.projects.projects["p1"]
    row = await world.authoring.create_for_person(
        project, {"label": "Nightly", "prompt": "Go.", "trigger_kind": "cron", "cron": "0 2 * * *"}
    )
    assert await refusal(world.run(row["id"])) == "not_yours"
    assert world.spawned == []


async def test_a_draft_project_refuses_an_agents_run(world: RunWorld) -> None:
    made = await world.ask(cron="0 9 * * *")
    world.require_approval()
    assert await refusal(world.run(made["schedule_id"])) == "not_granted"
    assert world.spawned == []


async def test_a_request_nobody_approved_cannot_run(world: RunWorld) -> None:
    # A Project that has not opted in files the request even at the `granted` level.
    world.opted_out.add(world.root("p1"))
    made = await world.ask(cron="0 9 * * *")
    assert made["status"] == "awaiting_approval"
    world.opted_out.clear()
    assert await refusal(world.run(made["schedule_id"])) == "not_approved"


async def test_the_hourly_budget_bounds_a_looping_runner(world: RunWorld) -> None:
    made = await world.ask(cron="0 9 * * *", overlap="allow")
    world.config.agent_schedule_hourly_budget = 2
    await world.run(made["schedule_id"])
    await world.run(made["schedule_id"])
    assert await refusal(world.run(made["schedule_id"])) == "origin_budget_exhausted"
    world.now += 3601
    assert (await world.run(made["schedule_id"]))["status"] == "spawned"


async def test_an_unknown_schedule_is_not_found(world: RunWorld) -> None:
    assert await refusal(world.run("sch_nope")) == "not_found"


async def test_install_off_refuses_a_run(world: RunWorld) -> None:
    made = await world.ask(cron="0 9 * * *")
    world.config.scheduled_runs_enabled = False
    assert await refusal(world.run(made["schedule_id"])) == "scheduled_runs_disabled"


async def test_a_persons_run_now_is_still_manual_and_names_nobody(world: RunWorld) -> None:
    made = await world.ask(cron="0 9 * * *")
    run = await world.scheduler.run_now(made["schedule_id"])
    assert run is not None
    assert (run["origin"], run["requested_by"]) == ("manual", "")


# ---- groups ----------------------------------------------------------------------


async def test_a_spawned_run_is_filed_under_its_schedules_group(world: RunWorld) -> None:
    made = await world.ask(cron="0 9 * * *", group="  Intelligence   pipeline ")
    assert made["group"] == "Intelligence pipeline"
    await world.run(made["schedule_id"])
    assert world.groups.filed == [
        ("pty-new-1", "Intelligence pipeline", "agent", made["schedule_id"])
    ]


async def test_a_persons_schedule_files_its_runs_as_a_person_would(world: RunWorld) -> None:
    project = world.projects.projects["p1"]
    row = await world.authoring.create_for_person(
        project,
        {
            "label": "Nightly",
            "prompt": "Go.",
            "trigger_kind": "cron",
            "cron": "0 2 * * *",
            "group": "Ops",
        },
    )
    await world.scheduler.run_now(row["id"])
    assert world.groups.filed == [("pty-new-1", "Ops", "user", row["id"])]


async def test_an_ungrouped_run_is_left_where_it_lands(world: RunWorld) -> None:
    made = await world.ask(cron="0 9 * * *")
    await world.run(made["schedule_id"])
    assert world.groups.filed == []


async def test_the_group_is_changed_and_cleared_like_any_other_field(world: RunWorld) -> None:
    made = await world.ask(cron="0 9 * * *", group="Intel")
    moved = await world.authoring.update(
        world.caller, {"schedule_id": made["schedule_id"], "group": "Procurement"}
    )
    assert moved["group"] == "Procurement"
    cleared = await world.authoring.update(
        world.caller, {"schedule_id": made["schedule_id"], "group": ""}
    )
    assert cleared["group"] is None
    row = await world.store.get(made["schedule_id"])
    assert row is not None and row["group"] == ""


async def test_list_schedules_says_which_group_each_is_in(world: RunWorld) -> None:
    await world.ask(cron="0 9 * * *", group="Intel")
    listing = await world.authoring.list_for_agent(world.caller, {})
    assert [item["group"] for item in listing["schedules"]] == ["Intel"]


def test_a_group_name_meets_the_sidebars_rule() -> None:
    body = {"label": "x", "prompt": "y", "trigger_kind": "cron", "cron": "0 9 * * *"}
    assert parse_spec({**body, "group": "  Two   words "}, now=NOW).group == "Two words"
    assert parse_spec({**body, "group": ""}, now=NOW).group == ""
    with pytest.raises(ScheduleError) as failure:
        parse_spec({**body, "group": "x" * 61}, now=NOW)
    assert failure.value.code == "invalid_group"
    with pytest.raises(ScheduleError):
        parse_spec({**body, "group": 7}, now=NOW)


async def test_a_group_on_a_resume_is_kept_for_the_tab(world: RunWorld) -> None:
    made = await world.ask(in_minutes=30, target="self", group="Intel")
    row = await world.store.get(made["schedule_id"])
    assert row is not None and row["group"] == "Intel"


# ---- the store -------------------------------------------------------------------


def test_an_older_database_gains_the_new_columns(tmp_path: Path) -> None:
    """Schema 4 adds columns by ALTER, so a database from before it opens and keeps its rows."""
    path = tmp_path / "mux.db"
    db = sqlite3.connect(path)
    db.executescript(
        """
        CREATE TABLE schedules(id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
          project_root TEXT NOT NULL DEFAULT '', label TEXT NOT NULL,
          enabled INTEGER NOT NULL DEFAULT 1, trigger_kind TEXT NOT NULL,
          cron TEXT NOT NULL DEFAULT '', interval_seconds REAL, run_at REAL,
          timezone TEXT NOT NULL DEFAULT '', catch_up INTEGER NOT NULL DEFAULT 0,
          overlap TEXT NOT NULL DEFAULT 'skip', backend TEXT NOT NULL DEFAULT '',
          profile_id TEXT NOT NULL DEFAULT '', cwd TEXT NOT NULL DEFAULT '',
          session_name TEXT NOT NULL DEFAULT '', prompt TEXT NOT NULL,
          follow_ups_json TEXT NOT NULL DEFAULT '[]',
          daily_run_cap INTEGER NOT NULL DEFAULT 0, next_fire_at REAL, last_fire_at REAL,
          last_session_id TEXT, last_outcome TEXT NOT NULL DEFAULT '',
          last_reason TEXT NOT NULL DEFAULT '', disabled_reason TEXT NOT NULL DEFAULT '',
          created_at REAL NOT NULL, updated_at REAL NOT NULL,
          revision INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE schedule_runs(id TEXT PRIMARY KEY, schedule_id TEXT NOT NULL,
          project_id TEXT NOT NULL, fire_key TEXT NOT NULL, due_at REAL,
          started_at REAL NOT NULL, finished_at REAL,
          outcome TEXT NOT NULL DEFAULT 'started', reason TEXT NOT NULL DEFAULT '',
          session_id TEXT, origin TEXT NOT NULL DEFAULT 'timer',
          queued_messages INTEGER NOT NULL DEFAULT 0);
        INSERT INTO schedules(id, project_id, label, trigger_kind, cron, prompt, created_at,
          updated_at) VALUES('sch_old', 'p1', 'Old', 'cron', '0 9 * * *', 'Go.', 1, 1);
        INSERT INTO schedule_runs(id, schedule_id, project_id, fire_key, started_at)
          VALUES('run_old', 'sch_old', 'p1', 'k', 1);
        """
    )
    db.commit()
    db.close()

    store = ScheduleStore(path)
    try:
        import asyncio

        row = asyncio.run(store.get("sch_old"))
        runs = asyncio.run(store.runs("sch_old"))
    finally:
        store.close()
    assert row is not None and row["group"] == ""
    assert runs[0]["requested_by"] == "" and runs[0]["origin"] == "timer"
