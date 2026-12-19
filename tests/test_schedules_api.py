"""HTTP surface for scheduled runs."""

from __future__ import annotations

import json
import time
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request

from swe_mux import app_keys as keys
from swe_mux.config import Config
from swe_mux.routes.branch import history_branch_points
from swe_mux.routes.schedules import (
    ROUTES,
    create_project_schedule,
    delete_schedule,
    list_project_schedules,
    list_schedule_runs,
    list_schedules,
    patch_schedule,
    preview_schedule,
    run_schedule_now,
    schedule_summary,
)
from swe_mux.schedule_authoring import ScheduleAuthoringService
from swe_mux.schedule_store import (
    APPROVAL_PENDING,
    DISABLED_AWAITING_APPROVAL,
    ScheduleStore,
    counts_as_active,
)
from swe_mux.scheduler import ScheduleService
from swe_mux.schedules import parse_spec
from swe_mux.server import error_middleware

from .support.claude_transcript import SOURCE_ID, write_source


class EventsStub:
    def __init__(self) -> None:
        self.emitted: list[tuple[str, dict[str, Any]]] = []

    async def emit(self, event_type: str, **payload: Any) -> None:
        self.emitted.append((event_type, payload))


class HistoryStub:
    """The reads a resume schedule needs from History, and nothing else."""

    def __init__(self, rows: dict[str, dict[str, Any]]) -> None:
        self.rows = rows
        self.reads = 0

    async def history_entry(self, run_id: str) -> dict[str, Any] | None:
        return self.rows.get(run_id)

    async def agent_runs_for_session(self, note_id: str) -> list[dict[str, Any]]:
        return [row for row in self.rows.values() if str(row.get("note_id") or "") == note_id]

    async def history_entries(self, ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        self.reads += 1
        return {value: self.rows[value] for value in ids if value in self.rows}

    async def agent_runs_for_sessions(
        self, session_ids: Sequence[str]
    ) -> dict[str, list[dict[str, Any]]]:
        self.reads += 1
        return {
            value: await self.agent_runs_for_session(value) for value in session_ids if value
        }


class AutomationStoreStub:
    async def lineage(self, run_id: str | None = None) -> list[dict[str, Any]]:
        return []

    async def lineage_children(
        self, parent_run_ids: Sequence[str]
    ) -> dict[str, list[dict[str, Any]]]:
        return {}

    async def annotations(self, **_kwargs: Any) -> list[dict[str, Any]]:
        return []


def conversation_row(directory: Path) -> dict[str, Any]:
    """A History row over a real Claude transcript, which the cut-point list reads."""
    transcript = write_source(directory)
    return {
        "id": "run_a",
        "native_id": SOURCE_ID,
        "backend": "claude",
        "name": "Storage migration",
        "cwd": str(directory),
        "project_id": "p1",
        "note_id": "",
        "agent_run_seq": 0,
        "spawned_at": 1.0,
        "agent_visible": 1,
        "auto_named": 0,
        "transcript_path": str(transcript),
        "final_context_pct": 0.4,
        "last_message_at": 2.0,
    }


def build_app(tmp_path: Path, *, enabled: frozenset[str]) -> tuple[web.Application, list[Any]]:
    store = ScheduleStore(tmp_path / "mux.db")
    spawned: list[dict[str, Any]] = []
    sessions = SimpleNamespace(sessions={})

    async def spawn(body: dict[str, Any]) -> Any:
        spawned.append(body)
        record = SimpleNamespace(id=f"pty-{len(spawned)}", state="running")
        session = SimpleNamespace(record=record)
        sessions.sessions[record.id] = session
        return session

    async def enqueue(**_kwargs: Any) -> dict[str, Any]:
        return {"id": "m1"}

    async def gate(_root: str) -> frozenset[str]:
        return enabled

    projects = SimpleNamespace(
        projects={"p1": SimpleNamespace(id="p1", name="Main", root=str(tmp_path))}
    )
    config = Config(data_dir=tmp_path)
    app = web.Application(middlewares=[error_middleware])
    app[keys.SCHEDULE_STORE] = store
    app[keys.PROJECTS] = projects
    app[keys.CONFIG] = config
    app[keys.EVENTS] = EventsStub()
    app[keys.AUTOMATION_GATE] = gate
    conversations = tmp_path / "conversations"
    conversations.mkdir(exist_ok=True)
    app[keys.HISTORY] = HistoryStub({"run_a": conversation_row(conversations)})
    app[keys.AUTOMATION_STORE] = AutomationStoreStub()
    app[keys.SCHEDULES] = ScheduleService(
        store=store,
        projects=projects,
        sessions=sessions,
        config=config,
        events=app[keys.EVENTS],
        automation_gate=gate,
        spawn_op=spawn,
        enqueue=enqueue,
    )
    app[keys.SCHEDULE_AUTHORING] = ScheduleAuthoringService(
        store=store,
        projects=projects,
        sessions=sessions,
        config=config,
        events=app[keys.EVENTS],
        automation_gate=gate,
        schedule_grant=lambda _root: "granted",
        history=app[keys.HISTORY],
        enqueue=enqueue,
    )
    app.router.add_get("/api/schedules", list_schedules)
    app.router.add_get("/api/schedules/summary", schedule_summary)
    app.router.add_post("/api/schedules/preview", preview_schedule)
    app.router.add_get("/api/projects/{project_id}/schedules", list_project_schedules)
    app.router.add_post("/api/projects/{project_id}/schedules", create_project_schedule)
    app.router.add_patch("/api/schedules/{schedule_id}", patch_schedule)
    app.router.add_delete("/api/schedules/{schedule_id}", delete_schedule)
    app.router.add_post("/api/schedules/{schedule_id}/run", run_schedule_now)
    app.router.add_get("/api/schedules/{schedule_id}/runs", list_schedule_runs)
    app.router.add_get("/api/history/{sid}/branch-points", history_branch_points)
    return app, spawned


def definition(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "label": "Nightly health check",
        "prompt": "Check the deployment and report.",
        "trigger_kind": "cron",
        "cron": "0 3 * * *",
        "backend": "claude",
    }
    body.update(overrides)
    return body


@pytest.fixture
def app_and_spawns(tmp_path: Path):  # type: ignore[no-untyped-def]
    app, spawned = build_app(tmp_path, enabled=frozenset({"scheduled_runs"}))
    yield app, spawned
    app[keys.SCHEDULE_STORE].close()


async def test_create_list_and_delete(app_and_spawns) -> None:  # type: ignore[no-untyped-def]
    app, _ = app_and_spawns
    async with TestClient(TestServer(app)) as client:
        created = await client.post("/api/projects/p1/schedules", json=definition())
        assert created.status == 201
        row = await created.json()
        assert row["label"] == "Nightly health check"
        assert row["blocked"] == ""
        assert row["next_fire_at"] > time.time()

        listed = await (await client.get("/api/projects/p1/schedules")).json()
        assert [item["id"] for item in listed["schedules"]] == [row["id"]]
        # The unscoped listing is what the tab's fleet toggle reads.
        fleet = await (await client.get("/api/schedules")).json()
        assert fleet["schedules"][0]["project_name"] == "Main"
        assert fleet["status"]["armed"] == 1

        removed = await client.delete(f"/api/schedules/{row['id']}")
        assert removed.status == 200
        assert not (await (await client.get("/api/schedules")).json())["schedules"]


async def test_validation_errors_name_the_field(app_and_spawns) -> None:  # type: ignore[no-untyped-def]
    app, _ = app_and_spawns
    async with TestClient(TestServer(app)) as client:
        response = await client.post(
            "/api/projects/p1/schedules", json=definition(cron="0 3 * *")
        )
        assert response.status == 400
        payload = await response.json()
        assert payload["code"] == "invalid_cron"
        assert payload["fields"] == {"cron": "five fields required"}


async def test_patch_replaces_and_guards_the_revision(app_and_spawns) -> None:  # type: ignore[no-untyped-def]
    app, _ = app_and_spawns
    async with TestClient(TestServer(app)) as client:
        row = await (await client.post("/api/projects/p1/schedules", json=definition())).json()
        stale = await client.patch(
            f"/api/schedules/{row['id']}",
            json={**definition(label="Renamed"), "revision": row["revision"] + 3},
        )
        assert stale.status == 409
        assert (await stale.json())["code"] == "revision_conflict"

        updated = await client.patch(
            f"/api/schedules/{row['id']}",
            json={**definition(label="Renamed"), "revision": row["revision"]},
        )
        assert (await updated.json())["label"] == "Renamed"


async def test_patch_enabled_alone_is_the_pause_switch(app_and_spawns) -> None:  # type: ignore[no-untyped-def]
    app, _ = app_and_spawns
    async with TestClient(TestServer(app)) as client:
        row = await (await client.post("/api/projects/p1/schedules", json=definition())).json()
        paused = await (
            await client.patch(f"/api/schedules/{row['id']}", json={"enabled": False})
        ).json()
        assert paused["enabled"] is False
        assert paused["next_fire_at"] is None
        assert paused["label"] == row["label"]
        armed = await (
            await client.patch(f"/api/schedules/{row['id']}", json={"enabled": True})
        ).json()
        assert armed["enabled"] is True
        assert armed["next_fire_at"] > time.time()


async def test_run_now_spawns_and_records_the_run(app_and_spawns) -> None:  # type: ignore[no-untyped-def]
    app, spawned = app_and_spawns
    async with TestClient(TestServer(app)) as client:
        row = await (await client.post("/api/projects/p1/schedules", json=definition())).json()
        assert row["run_in_progress"] is False
        result = await (await client.post(f"/api/schedules/{row['id']}/run")).json()
        assert result["run"]["outcome"] == "spawned"
        assert result["run"]["origin"] == "manual"
        assert spawned[0]["seed_text"] == "Check the deployment and report."
        # The session that run started is still open, which is what the next fire's
        # overlap guard will read, so the row says so before that fire is skipped.
        assert result["schedule"]["run_in_progress"] is True
        runs = await (await client.get(f"/api/schedules/{row['id']}/runs")).json()
        assert [item["outcome"] for item in runs["runs"]] == ["spawned"]
        # Closing that session clears it, read live rather than stored.
        app[keys.SCHEDULES].sessions.sessions["pty-1"].record.state = "exited"
        listed = await (await client.get("/api/schedules")).json()
        assert listed["schedules"][0]["run_in_progress"] is False
        # The status block carries no ceiling: there is none.
        assert listed["status"] == {"enabled": True, "total": 1, "armed": 1}


async def test_a_group_round_trips_and_a_full_edit_can_clear_it(app_and_spawns) -> None:  # type: ignore[no-untyped-def]
    """The tab writes the whole definition on every save, so the group rides it."""
    app, _ = app_and_spawns
    async with TestClient(TestServer(app)) as client:
        created = await client.post(
            "/api/projects/p1/schedules", json=definition(group="  Ops   desk ")
        )
        row = await created.json()
        assert row["group"] == "Ops desk"
        listed = await (await client.get("/api/schedules")).json()
        assert listed["schedules"][0]["group"] == "Ops desk"
        cleared = await client.patch(
            f"/api/schedules/{row['id']}",
            json=definition(group="", revision=row["revision"]),
        )
        assert (await cleared.json())["group"] == ""
        refused = await client.post(
            "/api/projects/p1/schedules", json=definition(group="x" * 61)
        )
        assert refused.status == 400
        assert (await refused.json())["fields"]["group"]
        runs = await client.post(f"/api/schedules/{row['id']}/run")
        run = (await runs.json())["run"]
        assert (run["origin"], run["requested_by"], run["requested_by_name"]) == (
            "manual",
            "",
            "",
        )


async def test_a_project_without_the_opt_in_reads_blocked(tmp_path: Path) -> None:
    """Writing a schedule is allowed; firing it is what permission gates."""
    app, spawned = build_app(tmp_path, enabled=frozenset())
    try:
        async with TestClient(TestServer(app)) as client:
            row = await (
                await client.post("/api/projects/p1/schedules", json=definition())
            ).json()
            assert row["blocked"] == "automation_disabled"
            result = await (await client.post(f"/api/schedules/{row['id']}/run")).json()
            assert result["run"]["outcome"] == "skipped"
            assert not spawned
    finally:
        app[keys.SCHEDULE_STORE].close()


async def test_preview_answers_the_next_fire_times(app_and_spawns) -> None:  # type: ignore[no-untyped-def]
    app, _ = app_and_spawns
    async with TestClient(TestServer(app)) as client:
        payload = await (
            await client.post(
                "/api/schedules/preview",
                json=definition(cron="0 3 * * *", timezone="UTC"),
            )
        ).json()
        assert len(payload["next_fires"]) == 5
        # Daily, so consecutive fires are a day apart.
        assert payload["next_fires"][1] - payload["next_fires"][0] == 86_400
        assert payload["next_fires"][0] > payload["now"]


async def test_preview_answers_while_the_name_and_prompt_are_still_blank(  # type: ignore[no-untyped-def]
    app_and_spawns,
) -> None:
    """A new schedule's editor previews before anything but the trigger is written.

    The editor re-asks only when the trigger changes, so a field outside it that failed
    the preview would leave "label is required" standing under the cron field however
    much of the name was then typed.
    """
    app, _ = app_and_spawns
    unfinished = definition(label="", prompt="", backend="", timezone="UTC")
    async with TestClient(TestServer(app)) as client:
        preview = await client.post("/api/schedules/preview", json=unfinished)
        assert preview.status == 200
        payload = await preview.json()
        assert len(payload["next_fires"]) == 5
        assert payload["next_fires"][1] - payload["next_fires"][0] == 86_400
        # Save still holds the whole definition to account; the preview is only
        # narrower about what it answers, never about what makes a trigger legal.
        saved = await client.post("/api/projects/p1/schedules", json=unfinished)
        assert saved.status == 400
        assert (await saved.json())["fields"] == {"label": "is required"}


@pytest.mark.parametrize(
    ("trigger", "code", "fields"),
    [
        ({"cron": "0 3 * *"}, "invalid_cron", {"cron": "five fields required"}),
        ({"timezone": "Mars/Olympus"}, "invalid_timezone", None),
        (
            {"trigger_kind": "interval", "interval_seconds": 60},
            "invalid_interval",
            {"interval_seconds": "outside the allowed range"},
        ),
        (
            {"trigger_kind": "once", "run_at": time.time() + 400 * 86_400},
            "invalid_run_at",
            {"run_at": "too far in the future"},
        ),
    ],
    ids=["cron", "timezone", "interval", "once_horizon"],
)
async def test_preview_refuses_a_bad_trigger_with_the_code_save_uses(  # type: ignore[no-untyped-def]
    app_and_spawns, trigger: dict[str, Any], code: str, fields: dict[str, str] | None
) -> None:
    app, _ = app_and_spawns
    async with TestClient(TestServer(app)) as client:
        # A blank name alongside the bad trigger: the trigger is what the preview reports.
        preview = await client.post(
            "/api/schedules/preview", json=definition(label="", **trigger)
        )
        assert preview.status == 400
        refused = await preview.json()
        assert refused["code"] == code
        if fields is not None:
            assert refused["fields"] == fields
        saved = await client.post("/api/projects/p1/schedules", json=definition(**trigger))
        assert saved.status == 400
        assert (await saved.json())["code"] == code


async def test_preview_applies_a_resumes_shorter_once_horizon(app_and_spawns) -> None:  # type: ignore[no-untyped-def]
    """A `once` resume may be parked 21 days ahead, a spawn a year; the preview knows which."""
    app, _ = app_and_spawns
    in_a_month = time.time() + 30 * 86_400
    async with TestClient(TestServer(app)) as client:
        spawn = await client.post(
            "/api/schedules/preview",
            json={"trigger_kind": "once", "run_at": in_a_month, "label": "", "prompt": ""},
        )
        assert spawn.status == 200
        assert (await spawn.json())["next_fires"] == [in_a_month]
        # No target yet either: what a resume reopens is not part of when it fires.
        resume = await client.post(
            "/api/schedules/preview",
            json={"action": "resume", "trigger_kind": "once", "run_at": in_a_month},
        )
        assert resume.status == 400
        refused = await resume.json()
        assert refused["code"] == "invalid_run_at"
        assert "21-day" in refused["error"]


async def test_preview_of_a_once_already_past_never_fires(app_and_spawns) -> None:  # type: ignore[no-untyped-def]
    app, _ = app_and_spawns
    async with TestClient(TestServer(app)) as client:
        payload = await (
            await client.post(
                "/api/schedules/preview",
                json={"trigger_kind": "once", "run_at": time.time() - 3_600},
            )
        ).json()
        assert payload["next_fires"] == []


async def test_unknown_schedule_is_a_404(app_and_spawns) -> None:  # type: ignore[no-untyped-def]
    app, _ = app_and_spawns
    async with TestClient(TestServer(app)) as client:
        assert (await client.post("/api/schedules/sch_nope/run")).status == 404
        assert (await client.delete("/api/schedules/sch_nope")).status == 404
        assert (await client.get("/api/schedules/sch_nope/runs")).status == 404


# The one table both suites read, so the number on the Schedule tab's badge is the
# number of rows the tab leads with (`scheduleSections` in `frontend/src/schedules.ts`).
_ACTIVE_CASES = json.loads(
    (
        Path(__file__).resolve().parents[1]
        / "frontend"
        / "test"
        / "fixtures"
        / "scheduleActiveCases.json"
    ).read_text(encoding="utf-8")
)["cases"]


@pytest.mark.parametrize("case", _ACTIVE_CASES, ids=lambda case: str(case["name"]))
def test_the_badge_rule_matches_the_table_the_tab_is_held_to(case: dict[str, Any]) -> None:
    assert (
        counts_as_active(
            enabled=case["enabled"],
            approval_state=case["approval_state"],
            last_outcome=case["last_outcome"],
        )
        is case["active"]
    )


async def test_summary_counts_each_project_and_leaves_out_what_is_off(tmp_path: Path) -> None:
    """A paused or finished schedule is a record, and a badge is not a count of records."""
    store = ScheduleStore(tmp_path / "mux.db")
    try:
        spec = parse_spec(definition())
        armed = await store.create(
            project_id="p1", project_root=str(tmp_path), spec=spec, next_fire_at=time.time() + 60
        )
        paused = await store.create(
            project_id="p1", project_root=str(tmp_path), spec=spec, next_fire_at=None
        )
        await store.set_enabled(str(paused["id"]), False, next_fire_at=None, reason="paused")
        # An agent's request is waiting on a person, so it counts while it waits.
        await store.create(
            project_id="p2",
            project_root=str(tmp_path),
            spec=spec,
            next_fire_at=None,
            enabled=False,
            disabled_reason=DISABLED_AWAITING_APPROVAL,
            approval_state=APPROVAL_PENDING,
        )
        assert await store.project_counts() == {
            "p1": {"total": 2, "active": 1},
            "p2": {"total": 1, "active": 1},
        }
        # Pausing the last armed one empties the count without emptying the Project.
        await store.set_enabled(str(armed["id"]), False, next_fire_at=None, reason="paused")
        assert (await store.project_counts())["p1"] == {"total": 2, "active": 0}
    finally:
        store.close()


async def test_summary_route_answers_for_every_project_at_once(app_and_spawns) -> None:  # type: ignore[no-untyped-def]
    app, _ = app_and_spawns
    async with TestClient(TestServer(app)) as client:
        # No schedules is an empty map, not a row of zeroes per Project.
        assert await (await client.get("/api/schedules/summary")).json() == {"projects": {}}
        row = await (await client.post("/api/projects/p1/schedules", json=definition())).json()
        await client.post("/api/projects/p1/schedules", json=definition(label="Second"))
        await client.patch(f"/api/schedules/{row['id']}", json={"enabled": False})
        payload = await (await client.get("/api/schedules/summary")).json()
        assert payload == {"projects": {"p1": {"total": 2, "active": 1}}}


async def test_the_summary_path_is_not_read_as_a_schedule_id() -> None:
    # `/api/schedules/{schedule_id}` matches this path too, and answers PATCH and DELETE.
    # The literal has to win for GET in the route table the daemon actually registers.
    app = web.Application()
    app.add_routes(ROUTES)
    match = await app.router.resolve(make_mocked_request("GET", "/api/schedules/summary"))
    assert match.handler is schedule_summary


def resume_definition(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "label": "Pick the migration back up",
        "prompt": "Carry on where we left off.",
        "action": "resume",
        "target_run_id": "run_a",
        "trigger_kind": "cron",
        "cron": "0 9 * * mon-fri",
    }
    body.update(overrides)
    return body


async def test_a_resume_schedule_is_answered_with_what_it_points_at(app_and_spawns) -> None:  # type: ignore[no-untyped-def]
    app, _ = app_and_spawns
    async with TestClient(TestServer(app)) as client:
        created = await client.post("/api/projects/p1/schedules", json=resume_definition())
        assert created.status == 201
        row = await created.json()
        assert row["action"] == "resume"
        # Resolved on read rather than stored beside the id, so a row can never go on
        # naming a conversation that has since been deleted.
        assert row["target"]["missing"] is False
        assert row["target"]["name"] == "Storage migration"
        assert row["target"]["backend"] == "claude"
        # A spawn has nothing to point at, and says so rather than carrying an empty one.
        spawn = await (await client.post("/api/projects/p1/schedules", json=definition())).json()
        assert spawn["target"] is None


async def test_a_resume_whose_conversation_is_gone_says_so(app_and_spawns) -> None:  # type: ignore[no-untyped-def]
    app, _ = app_and_spawns
    async with TestClient(TestServer(app)) as client:
        row = await (
            await client.post("/api/projects/p1/schedules", json=resume_definition())
        ).json()
        app[keys.HISTORY].rows.clear()
        listed = await (await client.get("/api/schedules")).json()
        target = next(item for item in listed["schedules"] if item["id"] == row["id"])["target"]
        assert target == {"run_id": "run_a", "missing": True}


async def test_a_row_says_which_model_its_next_run_uses(  # type: ignore[no-untyped-def]
    app_and_spawns, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _spawned = app_and_spawns
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    settings = home / ".claude" / "settings.json"
    models = app[keys.SCHEDULES].default_models
    store: ScheduleStore = app[keys.SCHEDULE_STORE]
    history = app[keys.HISTORY]

    async with TestClient(TestServer(app)) as client:

        async def write(body: dict[str, Any]) -> str:
            response = await client.post("/api/projects/p1/schedules", json=body)
            assert response.status == 201
            return str((await response.json())["id"])

        async def runs_with(schedule_id: str) -> dict[str, Any]:
            models._cache.clear()
            payload = await (await client.get("/api/schedules")).json()
            rows = {row["id"]: row["runs_with"] for row in payload["schedules"]}
            return dict(rows[schedule_id])

        named = await write(definition(model="sonnet"))
        assert await runs_with(named) == {
            "backend": "claude", "model": "sonnet", "source": "schedule",
        }
        unnamed = await write(definition(label="No model"))
        assert await runs_with(unnamed) == {"backend": "claude", "model": "", "source": ""}

        # Nothing names a default, so what its last session reported is the best answer.
        history.rows["run_last"] = {
            "id": "run_last", "note_id": "pty-last", "model": "claude-opus-5-5",
        }
        history.rows["run_later"] = {
            "id": "run_later", "note_id": "pty-last", "model": "<synthetic>",
        }
        store._db.execute(
            "UPDATE schedules SET last_session_id='pty-last' WHERE id=?", (unnamed,)
        )
        store._db.commit()
        assert await runs_with(unnamed) == {
            "backend": "claude", "model": "claude-opus-5-5", "source": "last_run",
        }

        # A written default outranks it, because that is what the next launch reads.
        settings.write_text(json.dumps({"model": "opus"}), encoding="utf-8")
        assert (await runs_with(unnamed))["source"] == "harness"
        config = tmp_path / ".swe-mux" / "config.toml"
        config.parent.mkdir(exist_ok=True)
        config.write_text(
            'version = 1\ndefault_agent_models = { claude = "haiku" }\n', encoding="utf-8"
        )
        assert await runs_with(unnamed) == {
            "backend": "claude", "model": "haiku", "source": "project",
        }
        assert (await runs_with(named))["model"] == "sonnet"

        # A resume keeps the conversation's own, whatever the defaults say.
        history.rows["run_a"]["model"] = "claude-sonnet-5-5"
        resumed = await write(resume_definition())
        assert await runs_with(resumed) == {
            "backend": "claude", "model": "claude-sonnet-5-5", "source": "conversation",
        }


async def test_the_active_listing_leaves_out_what_the_tab_folds_and_still_counts_it(  # type: ignore[no-untyped-def]
    app_and_spawns,
) -> None:
    app, _spawned = app_and_spawns
    async with TestClient(TestServer(app)) as client:
        armed = await (await client.post("/api/projects/p1/schedules", json=definition())).json()
        paused = await (await client.post("/api/projects/p1/schedules", json=definition())).json()
        await client.patch(f"/api/schedules/{paused['id']}", json={"enabled": False})

        active = await (await client.get("/api/schedules?project_id=p1&state=active")).json()
        everything = await (await client.get("/api/schedules?project_id=p1")).json()
        refused = await client.get("/api/schedules?state=paused")

    assert [row["id"] for row in active["schedules"]] == [armed["id"]]
    assert {row["id"] for row in everything["schedules"]} == {armed["id"], paused["id"]}
    # The folded section's heading is drawn from this without its rows.
    assert active["counts"] == everything["counts"] == {"total": 2, "active": 1}
    assert refused.status == 400


async def test_a_listing_does_not_read_more_often_as_it_grows(app_and_spawns) -> None:  # type: ignore[no-untyped-def]
    """The regression behind an 8 to 14 second tab: one set of reads per schedule."""
    app, _spawned = app_and_spawns
    store: ScheduleStore = app[keys.SCHEDULE_STORE]
    history = app[keys.HISTORY]
    run = store._run
    reads = 0

    async def counted(fn: Any) -> Any:
        nonlocal reads
        reads += 1
        return await run(fn)

    async with TestClient(TestServer(app)) as client:

        async def cost() -> tuple[int, int]:
            nonlocal reads
            reads = history.reads = 0
            store._run = counted  # type: ignore[method-assign]
            response = await client.get("/api/schedules")
            store._run = run  # type: ignore[method-assign]
            assert response.status == 200
            return reads, history.reads

        for kind in ("run", "latest_of_session"):
            body = resume_definition(target_kind=kind)
            assert (await client.post("/api/projects/p1/schedules", json=body)).status == 201
        few = await cost()
        for _ in range(12):
            body = resume_definition(target_kind="latest_of_session")
            assert (await client.post("/api/projects/p1/schedules", json=body)).status == 201
        assert await cost() == few


async def test_recent_runs_are_bounded_per_schedule_and_newest_first(tmp_path: Path) -> None:
    store = ScheduleStore(tmp_path / "mux.db")
    try:
        ids = []
        for count in (3, 1, 0):
            spec = parse_spec(definition())
            created = await store.create(
                project_id="p1",
                project_root=str(tmp_path),
                spec=spec,
                next_fire_at=None,
                now=1.0,
            )
            ids.append(str(created["id"]))
            for index in range(count):
                await store.claim_run(
                    schedule_id=str(created["id"]),
                    project_id="p1",
                    fire_key=f"fire-{index}",
                    due_at=None,
                    now=100.0 + index,
                )
        recent = await store.recent_runs(ids, limit=2)
        assert [run["started_at"] for run in recent[ids[0]]] == [102.0, 101.0]
        assert recent[ids[1]] == await store.runs(ids[1], limit=2)
        assert ids[2] not in recent
        assert await store.recent_runs([]) == {}
    finally:
        store.close()


async def test_a_resume_may_not_name_a_harness(app_and_spawns) -> None:  # type: ignore[no-untyped-def]
    app, _ = app_and_spawns
    async with TestClient(TestServer(app)) as client:
        response = await client.post(
            "/api/projects/p1/schedules", json=resume_definition(backend="claude")
        )
        assert response.status == 400
        payload = await response.json()
        assert payload["code"] == "invalid_backend"
        assert "backend" in payload["fields"]


async def test_history_offers_the_cut_points_a_scheduled_fork_can_pin(app_and_spawns) -> None:  # type: ignore[no-untyped-def]
    # Read from a History row rather than a live pane, because the conversation a nightly
    # fork is cut from is normally one whose session ended long ago.
    app, _ = app_and_spawns
    async with TestClient(TestServer(app)) as client:
        payload = await (await client.get("/api/history/run_a/branch-points")).json()
        assert payload["history_id"] == "run_a"
        assert payload["from_message"] is True
        assert payload["reason"] is None
        assert payload["points"]
        roles = {point["role"] for point in payload["points"]}
        assert roles == {"user", "assistant"}
        # Eligibility is the daemon's answer, per point, and travels with it.
        assert all("modes" in point for point in payload["points"])


async def test_cut_points_for_an_unknown_row_are_a_404(app_and_spawns) -> None:  # type: ignore[no-untyped-def]
    app, _ = app_and_spawns
    async with TestClient(TestServer(app)) as client:
        assert (await client.get("/api/history/run_nope/branch-points")).status == 404


async def test_cut_points_for_a_harness_that_cannot_fork_are_a_reason_not_an_error(  # type: ignore[no-untyped-def]
    app_and_spawns,
) -> None:
    app, _ = app_and_spawns
    app[keys.HISTORY].rows["run_a"]["backend"] = "pi"
    async with TestClient(TestServer(app)) as client:
        response = await client.get("/api/history/run_a/branch-points")
        assert response.status == 200
        payload = await response.json()
        assert payload["points"] == []
        assert payload["reason"] == "strategy_has_no_points"
