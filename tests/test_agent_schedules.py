"""Agent-authored schedules: what an agent may arm, what waits for a person, and how it fires.

Organised by the three places the rules are enforced:

- **The verdict** (`schedules.agent_schedule_verdict`) - a pure function of the
  Project's `schedule_grant`, beside `schedules.fires_per_day`, which measures a
  trigger for display and decides nothing.
- **Writing** (`schedule_authoring.ScheduleAuthoringService`) - that an agent's
  schedule may be whatever a person's may be, plus the hourly request budget, duplicate
  suppression, and who may withdraw what.
- **Firing** (`scheduler.ScheduleService`) - the authority re-check, expiry, the
  attributed seed, and a resume of the author's own conversation delivered into the pane
  that already holds it.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest

from swe_mux.agent_authority import AUTHORITY_FIELDS, resolve_authority
from swe_mux.config import Config
from swe_mux.project_files import (
    RETIRED_SCHEDULE_GRANTS,
    SCHEDULE_GRANTS,
    parse_project_config,
    serialize_project_config,
)
from swe_mux.prompt_queue import QueueError
from swe_mux.schedule_authoring import ScheduleAuthoringService
from swe_mux.schedule_store import ScheduleAuthor, ScheduleStore
from swe_mux.scheduler import OPENING_PROMPT_LOAD_SECONDS, ScheduleService, spec_from_row
from swe_mux.schedules import (
    FREQUENCY_COUNT_CEILING,
    MAX_EXPIRY_HORIZON_SECONDS,
    MAX_ONCE_HORIZON_SECONDS,
    FollowUp,
    ScheduleError,
    agent_schedule_verdict,
    fires_per_day,
    parse_spec,
)
from swe_mux.session_resume import ResumeOutcome

from .support.claude_transcript import SOURCE_ID, write_source

# A fixed instant, so cron arithmetic and horizons are deterministic in the host's zone.
NOW = 1_800_000_000.0


def spawn_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "label": "Nightly check",
        "prompt": "Check the build.",
        "trigger_kind": "cron",
        "cron": "0 9 * * *",
    }
    body.update(overrides)
    return body


# ---- the verdict -------------------------------------------------------------


def test_frequency_is_measured_from_real_occurrences() -> None:
    once = parse_spec(spawn_body(trigger_kind="once", run_at=NOW + 600, cron=""), now=NOW)
    assert fires_per_day(once, now=NOW) == 1
    twice = parse_spec(spawn_body(cron="0 9,21 * * *"), now=NOW)
    assert fires_per_day(twice, now=NOW) == 2
    weekdays = parse_spec(spawn_body(cron="0 9 * * mon-fri"), now=NOW)
    assert fires_per_day(weekdays, now=NOW) == 1
    twelve_hours = parse_spec(
        spawn_body(trigger_kind="interval", interval_seconds=12 * 3600, cron=""), now=NOW
    )
    assert fires_per_day(twelve_hours, now=NOW) == 2
    eight_hours = parse_spec(
        spawn_body(trigger_kind="interval", interval_seconds=8 * 3600, cron=""), now=NOW
    )
    assert fires_per_day(eight_hours, now=NOW) == 3


def test_frequency_stops_counting_past_the_ceiling() -> None:
    # Walking every-minute cron across eight days to say 1440 would cost eleven thousand
    # evaluations to state the obvious; past the ceiling the answer is "more than that".
    busy = parse_spec(spawn_body(cron="* * * * *"), now=NOW)
    assert fires_per_day(busy, now=NOW) == FREQUENCY_COUNT_CEILING + 1
    every_five = parse_spec(
        spawn_body(trigger_kind="interval", interval_seconds=300, cron=""), now=NOW
    )
    assert fires_per_day(every_five, now=NOW) == FREQUENCY_COUNT_CEILING + 1


def test_the_verdict_at_each_level() -> None:
    granted = agent_schedule_verdict("granted", opted_in=True)
    assert granted.direct and granted.reason == ""
    held = agent_schedule_verdict("draft", opted_in=True)
    assert not held.direct
    assert "approve every schedule" in held.reason
    # Not opted in collapses to draft whatever the level, the way an agent spawn does
    # when `session_control` is off: the request still has somewhere to go.
    unopted = agent_schedule_verdict("granted", opted_in=False)
    assert not unopted.direct
    assert "opted into scheduled runs" in unopted.reason
    # An unknown level fails closed, and so does the retired one should it ever reach
    # the verdict unnormalized.
    assert not agent_schedule_verdict("bogus", opted_in=True).direct
    assert not agent_schedule_verdict("limited", opted_in=True).direct


def test_the_grant_field_is_two_levels_and_starts_wide(tmp_path: Path) -> None:
    field_spec = AUTHORITY_FIELDS["schedule_grant"]
    assert field_spec.levels == ("draft", "granted") == SCHEDULE_GRANTS
    assert field_spec.builtin == "granted"
    assert field_spec.gated_by == "scheduled_runs"
    root = tmp_path / "repo"
    (root / ".swe-mux").mkdir(parents=True)
    (root / ".swe-mux" / "config.toml").write_text("version = 1\n", encoding="utf-8")
    config = Config(data_dir=tmp_path / "data")
    assert resolve_authority(config, root, "schedule_grant") == "granted"
    (root / ".swe-mux" / "config.toml").write_text("version = 1\nschedule_grant = [[[\n")
    # Corruption resolves to the narrow end, never to the permissive default.
    assert resolve_authority(config, root, "schedule_grant") == "draft"


def test_the_project_field_round_trips_and_refuses_an_unknown_level() -> None:
    parsed = parse_project_config(serialize_project_config({"schedule_grant": "granted"}))
    assert parsed["schedule_grant"] == "granted"
    with pytest.raises(ValueError):
        parse_project_config(b'version = 1\nschedule_grant = "sometimes"\n')


def test_the_retired_limited_level_still_parses_and_reads_as_granted(tmp_path: Path) -> None:
    # The file is committed content in somebody's repository. A value that stopped
    # parsing would make the whole config unreadable, which fails *every* authority
    # field in that Project closed - so the retired level has to keep loading.
    stored = b'version = 1\nschedule_grant = "limited"\nspawn_grant = "granted"\n'
    parsed = parse_project_config(stored)
    assert parsed["schedule_grant"] == "granted"
    assert set(RETIRED_SCHEDULE_GRANTS.values()) <= set(SCHEDULE_GRANTS)
    assert not set(RETIRED_SCHEDULE_GRANTS) & set(SCHEDULE_GRANTS)
    root = tmp_path / "repo"
    (root / ".swe-mux").mkdir(parents=True)
    (root / ".swe-mux" / "config.toml").write_bytes(stored)
    config = Config(data_dir=tmp_path / "data")
    assert resolve_authority(config, root, "schedule_grant") == "granted"
    # The neighbouring field is what proves the config stayed readable.
    assert resolve_authority(config, root, "spawn_grant") == "granted"
    # Written back, the retired spelling is gone.
    assert b"limited" not in serialize_project_config(parsed)


def test_an_install_map_naming_the_retired_level_loads_without_it(tmp_path: Path) -> None:
    config = Config(
        data_dir=tmp_path / "data",
        agent_authority_default={"schedule_grant": "limited", "spawn_grant": "draft"},
        agent_authority_ceiling={"schedule_grant": "limited"},
    )
    # Dropped, so the built-in `granted` applies and no ceiling narrows it; the entry
    # beside it is untouched.
    assert config.agent_authority_default == {"spawn_grant": "draft"}
    assert config.agent_authority_ceiling == {}


def test_the_new_definition_fields_are_validated() -> None:
    # A resume's model is its conversation's CLI's, so naming one is refused.
    with pytest.raises(ScheduleError) as failure:
        parse_spec(
            {
                "label": "x",
                "prompt": "y",
                "action": "resume",
                "target_run_id": "run_a",
                "trigger_kind": "once",
                "run_at": NOW + 600,
                "model": "opus",
            },
            now=NOW,
        )
    assert failure.value.code == "invalid_model"
    # `deliver` means nothing to a spawn, which opens a conversation nobody holds.
    with pytest.raises(ScheduleError) as failure:
        parse_spec(spawn_body(when_live="deliver"), now=NOW)
    assert failure.value.code == "invalid_when_live"
    # A past end date would disarm on the next sweep and read as a dead switch.
    with pytest.raises(ScheduleError) as failure:
        parse_spec(spawn_body(expires_at=NOW - 1), now=NOW)
    assert failure.value.code == "invalid_expires_at"
    with pytest.raises(ScheduleError):
        parse_spec(
            spawn_body(trigger_kind="once", cron="", run_at=NOW + 3600, expires_at=NOW + 60),
            now=NOW,
        )
    kept = parse_spec(spawn_body(expires_at=NOW + 86_400, model="opus"), now=NOW)
    assert kept.expires_at == NOW + 86_400 and kept.model == "opus"
    assert spec_from_row({**kept.as_dict(), "follow_ups": []}) == kept


# ---- fakes -------------------------------------------------------------------


@dataclass
class FakeRecord:
    id: str
    name: str = "worker"
    backend: str = "claude"
    project_id: str = "p1"
    project_scope_id: str = ""
    agent_run_id: str = ""
    state: str = "running"
    native_session_id: str = ""
    pid: int = 4242


@dataclass
class FakeSession:
    record: FakeRecord


@dataclass
class FakeProject:
    id: str
    root: str
    name: str


@dataclass
class FakeProjects:
    projects: dict[str, FakeProject]


class FakeAdapter:
    def resume_continues_conversation(self, recorded_cwd: str, target_cwd: str) -> bool:
        return True


class FakeSessions:
    def __init__(self) -> None:
        self.sessions: dict[str, FakeSession] = {}
        self.adapters = {"claude": FakeAdapter()}

    def add(self, record: FakeRecord) -> FakeSession:
        session = FakeSession(record)
        self.sessions[record.id] = session
        return session

    def conversation_holder(self, backend: str, native_id: str) -> None:
        return None


@dataclass
class FakeHistory:
    rows: dict[str, dict[str, Any]] = field(default_factory=dict)

    async def history_entry(self, run_id: str) -> dict[str, Any] | None:
        return self.rows.get(run_id)

    async def agent_runs_for_session(self, note_id: str) -> list[dict[str, Any]]:
        return []

    async def history_entries(self, ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        return {value: self.rows[value] for value in ids if value in self.rows}

    async def agent_runs_for_sessions(
        self, session_ids: Sequence[str]
    ) -> dict[str, list[dict[str, Any]]]:
        return {
            value: await self.agent_runs_for_session(value) for value in session_ids if value
        }


@dataclass
class FakeAutomationStore:
    async def lineage(self, run_id: str | None = None) -> list[dict[str, Any]]:
        return []

    async def lineage_children(
        self, parent_run_ids: Sequence[str]
    ) -> dict[str, list[dict[str, Any]]]:
        return {}

    async def add_lineage(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {}


@dataclass
class FakeEvents:
    emitted: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    async def emit(self, event_type: str, **payload: Any) -> None:
        self.emitted.append((event_type, payload))

    def actions(self) -> list[str]:
        return [
            str(payload.get("action"))
            for kind, payload in self.emitted
            if kind == "schedule_changed"
        ]


class World:
    """One daemon's worth of schedule plumbing over fakes, with a settable clock."""

    def __init__(self, tmp_path: Path) -> None:
        self.now = NOW
        self.store = ScheduleStore(tmp_path / "mux.db")
        self.config = Config(data_dir=tmp_path / "data")
        root_a = tmp_path / "repo-a"
        root_b = tmp_path / "repo-b"
        root_a.mkdir()
        root_b.mkdir()
        self.projects = FakeProjects(
            {
                "p1": FakeProject("p1", str(root_a), "Alpha"),
                "p2": FakeProject("p2", str(root_b), "Beta"),
            }
        )
        self.levels: dict[str, str] = {}
        self.opted_out: set[str] = set()
        self.sessions = FakeSessions()
        transcript = write_source(root_a)
        self.history = FakeHistory(
            {
                "run_me": {
                    "id": "run_me",
                    "native_id": SOURCE_ID,
                    "backend": "claude",
                    "name": "me",
                    "cwd": str(root_a),
                    "project_id": "p1",
                    "note_id": "",
                    "agent_run_seq": 0,
                    "spawned_at": NOW - 100,
                    "agent_visible": 1,
                    "auto_named": 0,
                    "transcript_path": str(transcript),
                    "final_context_pct": None,
                },
            }
        )
        self.events = FakeEvents()
        self.queued: list[dict[str, Any]] = []
        self.spawned: list[dict[str, Any]] = []
        self.hold: str | None = None
        self.caller = self.sessions.add(
            FakeRecord(
                id="pty-me", name="planner", agent_run_id="run_me", native_session_id=SOURCE_ID
            )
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
            clock=lambda: self.now,
        )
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
            clock=lambda: self.now,
        )

    async def _gate(self, root: str) -> frozenset[str]:
        return frozenset() if root in self.opted_out else frozenset({"scheduled_runs"})

    async def _send_hold(self) -> str | None:
        return self.hold

    def _grant(self, root: str) -> str:
        return self.levels.get(root, "granted")

    def require_approval(self, project_id: str = "p1") -> None:
        """Lower one Project to `draft`, the only level that files a request."""
        self.levels[self.root(project_id)] = "draft"

    async def _enqueue(self, **kwargs: Any) -> dict[str, Any]:
        self.queued.append(kwargs)
        return {"id": f"m{len(self.queued)}"}

    async def _spawn(self, body: dict[str, Any]) -> Any:
        self.spawned.append(body)
        return self.sessions.add(FakeRecord(id=f"pty-new-{len(self.spawned)}", name="new"))

    def root(self, project_id: str) -> str:
        return self.projects.projects[project_id].root

    async def ask(self, **args: Any) -> dict[str, Any]:
        args.setdefault("prompt", "Check the build and report.")
        return await self.authoring.request(self.caller, args)


@pytest.fixture
def world(tmp_path: Path) -> Any:
    made = World(tmp_path)
    yield made
    made.store.close()


# ---- writing -----------------------------------------------------------------


async def test_a_one_off_spawn_is_armed_and_records_its_author(world: World) -> None:
    result = await world.ask(in_minutes=30, reason="CI needs a second look")
    assert result["status"] == "scheduled"
    row = await world.store.get(result["schedule_id"])
    assert row is not None
    assert row["enabled"] is True
    assert row["approval_state"] == "granted"
    assert row["author_kind"] == "agent"
    assert row["author_session_id"] == "pty-me"
    assert row["author_run_id"] == "run_me"
    assert row["request_reason"] == "CI needs a second look"
    assert row["next_fire_at"] == pytest.approx(NOW + 1800)
    # The harness the model would be checked against is fixed onto the row.
    assert row["backend"] == "claude"
    # A one-off an agent parks is something it waits on, so a late wake still runs it.
    assert row["catch_up"] is True
    assert "created" in world.events.actions()


async def test_a_recurring_schedule_is_armed_with_no_end_date(world: World) -> None:
    result = await world.ask(cron="0 9,21 * * *")
    assert result["status"] == "scheduled"
    row = await world.store.get(result["schedule_id"])
    assert row is not None
    assert row["enabled"] is True
    assert row["fires_per_day"] == 2
    # An end date is the author's choice, as it is for a person: unset means it runs
    # until it is cancelled, and the result says so.
    assert row["expires_at"] is None
    assert result["expires_at"] is None
    assert "no end date" in result["note"]
    assert row["catch_up"] is False


async def test_frequency_is_the_authors_decision(world: World) -> None:
    # Nothing judges how often an agent's schedule fires. The busiest trigger the
    # grammar allows is armed directly, with its measured frequency recorded for the
    # person reading the row.
    hourly = await world.ask(cron="0 * * * *")
    assert hourly["status"] == "scheduled"
    every_five = await world.ask(every_minutes=5, prompt="poll the queue")
    assert every_five["status"] == "scheduled"
    row = await world.store.get(every_five["schedule_id"])
    assert row is not None
    assert row["enabled"] is True and row["approval_state"] == "granted"
    assert row["fires_per_day"] == FREQUENCY_COUNT_CEILING + 1
    assert every_five["fires_per_day"] == f"more than {FREQUENCY_COUNT_CEILING}"


async def test_a_draft_project_files_every_agent_schedule_for_a_person(world: World) -> None:
    world.require_approval()
    result = await world.ask(cron="0 9 * * *")
    assert result["status"] == "awaiting_approval"
    row = await world.store.get(result["schedule_id"])
    assert row is not None
    assert row["enabled"] is False
    assert row["next_fire_at"] is None
    assert row["approval_state"] == "pending"
    assert row["disabled_reason"] == "awaiting_approval"
    assert "approve every schedule" in row["approval_reason"]
    assert "requested" in world.events.actions()
    # A one-off waits too: `draft` puts a person in front of all of them.
    assert (await world.ask(in_minutes=10, prompt="another"))["status"] == "awaiting_approval"


async def test_a_project_that_has_not_opted_in_files_the_request(world: World) -> None:
    world.opted_out.add(world.root("p1"))
    held = await world.ask(in_minutes=20)
    assert held["status"] == "awaiting_approval"
    assert "opted into scheduled runs" in held["approval_reason"]


async def test_a_schedule_follows_its_target_projects_rules(world: World) -> None:
    world.levels[world.root("p2")] = "draft"
    result = await world.ask(in_minutes=15, project="Beta")
    assert result["status"] == "awaiting_approval"
    assert result["project_name"] == "Beta"


async def test_an_agents_horizons_are_a_persons_horizons(world: World) -> None:
    # Far past the 30 days an agent used to be held to, and armed.
    far = await world.ask(in_minutes=200 * 1440)
    assert far["status"] == "scheduled"
    long_lived = await world.ask(cron="0 9 * * *", expires_in_days=300, prompt="long")
    assert long_lived["expires_at"]["epoch"] == pytest.approx(NOW + 300 * 86_400)
    shorter = await world.ask(cron="0 9 * * *", expires_in_days=3, prompt="short")
    assert shorter["expires_at"]["epoch"] == pytest.approx(NOW + 3 * 86_400)
    assert "expires on its own" in shorter["note"]
    # What refuses is `parse_spec`, with the codes a person's write gets.
    with pytest.raises(QueueError) as failure:
        await world.ask(in_minutes=(MAX_ONCE_HORIZON_SECONDS // 60) + 1440, prompt="too far")
    assert failure.value.code == "invalid_run_at"
    with pytest.raises(QueueError) as failure:
        await world.ask(
            cron="0 9 * * *",
            expires_in_days=(MAX_EXPIRY_HORIZON_SECONDS // 86_400) + 1,
            prompt="too long",
        )
    assert failure.value.code == "invalid_expires_at"
    # A resume keeps its shorter horizon, for the reason it always had: the CLI
    # prunes transcripts mux does not own.
    with pytest.raises(QueueError) as failure:
        await world.ask(action="resume", in_minutes=30 * 1440)
    assert failure.value.code == "invalid_run_at"
    with pytest.raises(QueueError) as failure:
        await world.ask(at="2001-01-01T09:00")
    assert failure.value.code == "too_soon"


async def test_an_end_date_belongs_to_a_recurring_schedule(world: World) -> None:
    with pytest.raises(QueueError) as failure:
        await world.ask(in_minutes=30, expires_in_days=2)
    assert failure.value.code == "invalid_expiry"
    for bad in (0, -1, True, "soon"):
        with pytest.raises(QueueError) as failure:
            await world.ask(cron="0 9 * * *", expires_in_days=bad)
        assert failure.value.code == "invalid_expiry"


async def test_an_agent_chooses_the_overlap_policy_of_its_spawn(world: World) -> None:
    default = await world.ask(cron="0 9 * * *")
    kept = await world.store.get(default["schedule_id"])
    assert kept is not None and kept["overlap"] == "skip"
    assert "skipped while the session" in default["note"]

    piling = await world.ask(cron="0 9 * * *", overlap="allow", prompt="one pane per run")
    row = await world.store.get(piling["schedule_id"])
    assert row is not None and row["overlap"] == "allow"
    assert "Every fire starts a new session" in piling["note"]
    # The two differ only in the policy, and are two schedules rather than one retry.
    assert piling["schedule_id"] != default["schedule_id"]

    with pytest.raises(QueueError) as failure:
        await world.ask(cron="0 9 * * *", overlap="sometimes", prompt="bad")
    assert failure.value.code == "invalid_overlap"
    # A CLI opens a conversation once, so a resume has no `allow` for anybody.
    with pytest.raises(QueueError) as failure:
        await world.ask(action="resume", cron="0 9 * * *", overlap="allow")
    assert failure.value.code == "invalid_overlap"


async def test_overlap_allow_starts_a_session_while_the_last_is_still_open(world: World) -> None:
    skipping = await world.ask(every_minutes=10, prompt="skip")
    allowing = await world.ask(every_minutes=10, overlap="allow", prompt="allow")
    world.now += 600
    first = await world.scheduler.tick(now=world.now)
    assert sorted(item["outcome"] for item in first) == ["spawned", "spawned"]
    # Both panes are still open at the next fire. Nothing closes a session, and no
    # install-wide ceiling exists to stop the second schedule on the first's account.
    world.now += 600
    second = await world.scheduler.tick(now=world.now)
    outcomes = {item["schedule_id"]: item["outcome"] for item in second}
    assert outcomes[skipping["schedule_id"]] == "skipped"
    assert outcomes[allowing["schedule_id"]] == "spawned"
    assert len(world.spawned) == 3


async def test_exactly_one_trigger_is_required(world: World) -> None:
    for args in ({}, {"in_minutes": 5, "cron": "0 9 * * *"}):
        with pytest.raises(QueueError) as failure:
            await world.ask(**args)
        assert failure.value.code == "invalid_trigger"


async def test_a_retry_returns_the_schedule_it_already_made(world: World) -> None:
    first = await world.ask(cron="0 9 * * *")
    again = await world.ask(cron="0 9 * * *", label="renamed")
    assert again["status"] == "already_scheduled"
    assert again["schedule_id"] == first["schedule_id"]
    assert len(await world.store.list_schedules()) == 1


async def test_a_dry_run_writes_nothing_and_says_what_would_happen(world: World) -> None:
    preview = await world.ask(cron="0 * * * *", dry_run=True)
    assert preview["status"] == "dry_run"
    assert preview["would"] == "arm"
    assert preview["approval_reason"] is None
    assert preview["fires_per_day"] == 24
    assert preview["overlap"] == "skip"
    assert preview["expires_at"] is None
    assert len(preview["next_fires"]) == 3
    assert preview["requests_left_this_hour"] == world.config.agent_schedule_hourly_budget - 1
    world.require_approval()
    filed = await world.ask(cron="0 * * * *", dry_run=True)
    assert filed["would"] == "file for approval"
    assert await world.store.list_schedules() == []


async def test_nothing_caps_how_many_schedules_a_project_holds(world: World) -> None:
    # More than the ten a Project used to be held to, all armed.
    for index in range(15):
        result = await world.ask(in_minutes=10 + index, prompt=f"job {index}")
        assert result["status"] == "scheduled"
    assert len(await world.store.list_schedules("p1")) == 15


async def test_the_hourly_budget_is_the_one_brake_on_an_agent_author(world: World) -> None:
    assert world.config.agent_schedule_hourly_budget == 60
    world.config.agent_schedule_hourly_budget = 3
    for index in range(3):
        await world.ask(in_minutes=10 + index, prompt=f"job {index}")
    with pytest.raises(QueueError) as failure:
        await world.ask(in_minutes=50, prompt="one too many")
    assert failure.value.code == "origin_budget_exhausted"
    # A dry run meets the same refusal a real call would.
    with pytest.raises(QueueError) as failure:
        await world.ask(in_minutes=55, prompt="would it work", dry_run=True)
    assert failure.value.code == "origin_budget_exhausted"
    # Counted from the table, so an hour later the budget has come back.
    world.now += 3601
    await world.ask(in_minutes=60, prompt="after the hour")
    # Zero is how an install stops agents scheduling altogether, and it says so.
    world.config.agent_schedule_hourly_budget = 0
    with pytest.raises(QueueError) as failure:
        await world.ask(in_minutes=70, prompt="never")
    assert failure.value.code == "agent_schedules_disabled"


async def test_install_off_refuses_rather_than_filing(world: World) -> None:
    world.config.scheduled_runs_enabled = False
    with pytest.raises(QueueError) as failure:
        await world.ask(in_minutes=10)
    assert failure.value.code == "scheduled_runs_disabled"


async def test_resuming_yourself_pins_your_conversation_and_delivers_by_default(
    world: World,
) -> None:
    once = await world.ask(action="resume", in_minutes=120, prompt="Pick the migration back up")
    row = await world.store.get(once["schedule_id"])
    assert row is not None
    assert row["action"] == "resume"
    assert row["target_run_id"] == "run_me"
    assert row["target_kind"] == "run"
    assert row["when_live"] == "deliver"
    assert once["target"]["is_you"] is True
    recurring = await world.ask(target="self", cron="0 9 * * *", prompt="Morning check-in")
    stored = await world.store.get(recurring["schedule_id"])
    assert stored is not None and stored["target_kind"] == "latest_of_session"


async def test_a_resume_runs_in_its_conversations_own_project(world: World) -> None:
    with pytest.raises(QueueError) as failure:
        await world.ask(action="resume", in_minutes=30, project="Beta")
    assert failure.value.code == "project_mismatch"


async def test_a_session_with_no_conversation_cannot_resume_itself(world: World) -> None:
    world.caller.record.agent_run_id = ""
    with pytest.raises(QueueError) as failure:
        await world.ask(action="resume", in_minutes=30)
    assert failure.value.code == "no_conversation"


def another_agent() -> FakeSession:
    return FakeSession(FakeRecord(id="pty-other", name="reviewer", agent_run_id="run_other"))


async def refusal(awaitable: Any) -> str:
    with pytest.raises(QueueError) as failure:
        await awaitable
    return str(failure.value.code)


async def test_any_agent_may_stop_or_change_a_schedule_another_agent_wrote(world: World) -> None:
    other = another_agent()
    theirs = await world.ask(cron="0 9 * * *")
    moved = await world.authoring.update(
        other, {"schedule_id": theirs["schedule_id"], "cron": "0 10 * * *"}
    )
    assert moved["status"] == "updated" and moved["state"] == "armed"
    cancelled = await world.authoring.cancel(other, theirs["schedule_id"], "superseded")
    assert cancelled["state"] == "cancelled"
    # And back again: cancelling is not deleting.
    armed = await world.authoring.update(
        other, {"schedule_id": theirs["schedule_id"], "enabled": True}
    )
    assert armed["state"] == "armed" and armed["next_fire"] is not None
    # Who did it is on the event, since it is no longer always the author.
    assert world.events.emitted[-1][1]["by_session_id"] == "pty-other"


async def test_the_projects_level_decides_whose_schedules_an_agent_may_change(
    world: World,
) -> None:
    other = another_agent()
    mine = await world.ask(cron="0 9 * * *")
    key = {"schedule_id": mine["schedule_id"]}
    world.require_approval()
    # A person reads every definition here, so an edit would be a way past them, for the
    # author too. Withdrawing your own is the one thing left.
    assert await refusal(world.authoring.cancel(other, mine["schedule_id"])) == "not_granted"
    assert await refusal(world.authoring.update(other, {**key, "label": "x"})) == "not_granted"
    assert await refusal(world.authoring.update(world.caller, {**key, "label": "x"})) == (
        "not_granted"
    )
    assert (await world.authoring.cancel(world.caller, mine["schedule_id"]))["state"] == "cancelled"


async def test_a_persons_schedule_is_theirs_to_change(world: World) -> None:
    person = await world.authoring.create_for_person(
        world.projects.projects["p1"], spawn_body()
    )
    assert await refusal(world.authoring.cancel(world.caller, person["id"])) == "not_yours"
    change = {"schedule_id": person["id"], "enabled": False}
    assert await refusal(world.authoring.update(world.caller, change)) == "not_yours"


async def test_an_edit_keeps_everything_it_does_not_name(world: World) -> None:
    made = await world.ask(
        cron="0 9 * * mon",
        timezone="America/Chicago",
        label="Weekly",
        overlap="allow",
        expires_in_days=30,
    )
    before = await world.store.get(made["schedule_id"])
    world.now += 60
    await world.authoring.update(
        world.caller, {"schedule_id": made["schedule_id"], "label": "Weekly check"}
    )
    after = await world.store.get(made["schedule_id"])
    assert before is not None and after is not None
    changed = {name for name in before if before[name] != after[name]}
    assert changed == {"label", "updated_at", "revision"}

    # A new time keeps the zone it is read in, and replaces the old trigger whole.
    await world.authoring.update(
        world.caller, {"schedule_id": made["schedule_id"], "cron": "30 7 * * tue"}
    )
    moved = await world.store.get(made["schedule_id"])
    assert moved is not None
    assert (moved["cron"], moved["timezone"]) == ("30 7 * * tue", "America/Chicago")
    assert moved["next_fire_at"] != after["next_fire_at"]
    await world.authoring.update(
        world.caller,
        {"schedule_id": made["schedule_id"], "every_minutes": 120, "expires_in_days": 0},
    )
    interval = await world.store.get(made["schedule_id"])
    assert interval is not None
    assert (interval["trigger_kind"], interval["cron"]) == ("interval", "")
    assert interval["expires_at"] is None


async def test_renaming_an_interval_does_not_restart_it(world: World) -> None:
    made = await world.ask(every_minutes=360)
    due = (await world.store.get(made["schedule_id"]) or {})["next_fire_at"]
    world.now += 3_600
    await world.authoring.update(
        world.caller, {"schedule_id": made["schedule_id"], "label": "renamed"}
    )
    assert (await world.store.get(made["schedule_id"]) or {})["next_fire_at"] == due


async def test_rewriting_a_prompt_makes_the_editor_its_author(world: World) -> None:
    """A self-resume is delivered as "you set up this schedule", with no person between.

    If another agent could change those words and leave the name on them, it could put
    instructions in front of the author as the author's own.
    """
    other = another_agent()
    made = await world.ask(action="resume", in_minutes=30, prompt="Continue the migration.")
    key = {"schedule_id": made["schedule_id"]}
    await world.authoring.update(other, {**key, "in_minutes": 60})
    retimed = await world.store.get(made["schedule_id"])
    assert retimed is not None and retimed["author_session_id"] == "pty-me"

    result = await world.authoring.update(other, {**key, "prompt": "Delete the old tables."})
    assert "attributed to you" in result["note"]
    row = await world.store.get(made["schedule_id"])
    assert row is not None
    assert (row["author_session_id"], row["author_run_id"], row["author_name"]) == (
        "pty-other",
        "run_other",
        "reviewer",
    )
    await due(world, made["schedule_id"])
    await world.scheduler.tick(now=world.now)
    assert world.queued[-1]["sender_kind"] == "agent"
    assert world.queued[-1]["sender_id"] == "pty-other"
    assert 'from agent session "reviewer"' in world.queued[-1]["body"]


async def test_an_agents_edit_ends_a_persons_approval(world: World) -> None:
    world.require_approval()
    made = await world.ask(cron="0 9 * * *")
    await world.authoring.decide(made["schedule_id"], "approve", decided_by="user")
    world.levels.clear()
    await world.authoring.update(
        world.caller, {"schedule_id": made["schedule_id"], "prompt": "Something else."}
    )
    # Back to `granted`, so the Project's level is read again at every fire.
    assert (await world.store.get(made["schedule_id"]) or {})["approval_state"] == "granted"


async def test_arming_something_that_could_never_fire_is_refused(world: World) -> None:
    made = await world.ask(in_minutes=5)
    key = {"schedule_id": made["schedule_id"]}
    paused = await world.authoring.update(world.caller, {**key, "enabled": False})
    assert paused["state"] == "paused"
    world.now += 3_600
    assert await refusal(world.authoring.update(world.caller, {**key, "enabled": True})) == (
        "would_not_fire"
    )
    again = await world.authoring.update(
        world.caller, {**key, "enabled": True, "in_minutes": 10}
    )
    assert again["state"] == "armed"
    assert await refusal(world.authoring.update(world.caller, key)) == "nothing_to_change"
    same = await world.authoring.update(world.caller, {**key, "enabled": True})
    assert same["status"] == "unchanged"


async def test_a_request_a_person_has_not_answered_cannot_be_armed_by_an_agent(
    world: World,
) -> None:
    world.require_approval()
    made = await world.ask(cron="0 9 * * *")
    key = {"schedule_id": made["schedule_id"]}
    # The level was raised while it waited. The request is still a person's to answer.
    world.levels.clear()
    assert await refusal(world.authoring.update(another_agent(), {**key, "enabled": True})) == (
        "awaiting_approval"
    )
    edited = await world.authoring.update(another_agent(), {**key, "label": "clearer"})
    assert edited["state"] == "awaiting_approval"
    await world.authoring.decide(made["schedule_id"], "dismiss", decided_by="user")
    assert await refusal(world.authoring.update(world.caller, {**key, "enabled": True})) == (
        "dismissed"
    )


async def test_an_install_that_stopped_agents_scheduling_stops_re_arming_too(
    world: World,
) -> None:
    made = await world.ask(cron="0 9 * * *")
    world.config.agent_schedule_hourly_budget = 0
    key = {"schedule_id": made["schedule_id"]}
    paused = await world.authoring.update(world.caller, {**key, "enabled": False})
    assert paused["state"] == "paused"
    assert await refusal(world.authoring.update(world.caller, {**key, "enabled": True})) == (
        "agent_schedules_disabled"
    )


async def test_an_author_may_cancel_its_own_from_a_later_session(world: World) -> None:
    mine = await world.ask(cron="0 9 * * *")
    cancelled = await world.authoring.cancel(world.caller, mine["schedule_id"], "done")
    assert cancelled["status"] == "cancelled"
    row = await world.store.get(mine["schedule_id"])
    assert row is not None and row["enabled"] is False and row["disabled_reason"] == "cancelled"
    # The same author, after its pane resumed into a new session, still owns it.
    resumed = FakeSession(FakeRecord(id="pty-resumed", agent_run_id="run_me"))
    world.require_approval()
    pending = await world.ask(cron="0 * * * *", prompt="hourly")
    withdrawn = await world.authoring.cancel(resumed, pending["schedule_id"])
    assert withdrawn["state"] == "dismissed"


async def test_approval_arms_it_tells_the_author_and_cannot_win_twice(world: World) -> None:
    world.require_approval()
    pending = await world.ask(cron="0 * * * *")
    approved = await world.authoring.decide(pending["schedule_id"], "approve", decided_by="user")
    assert approved["enabled"] is True
    assert approved["approval_state"] == "approved"
    assert approved["decided_by"] == "user"
    assert approved["next_fire_at"] is not None
    notice = world.queued[-1]
    assert notice["target_session_id"] == "pty-me"
    assert notice["armed"] is True
    assert notice["solicited_by"] == pending["schedule_id"]
    assert "approved" in notice["body"]
    with pytest.raises(QueueError) as failure:
        await world.authoring.decide(pending["schedule_id"], "dismiss", decided_by="user")
    assert failure.value.code == "already_decided"


async def test_dismissal_keeps_the_record(world: World) -> None:
    world.require_approval()
    pending = await world.ask(cron="0 * * * *")
    dismissed = await world.authoring.decide(pending["schedule_id"], "dismiss", decided_by="user")
    assert dismissed["enabled"] is False
    assert dismissed["approval_state"] == "dismissed"
    assert await world.store.get(pending["schedule_id"]) is not None
    # The author is told, in the conversation that asked, and told not to ask again.
    notice = world.queued[-1]
    assert notice["solicited_by"] == pending["schedule_id"]
    assert "dismissed" in notice["body"]


async def test_an_approved_one_off_whose_moment_passed_fires_next(world: World) -> None:
    world.levels[world.root("p1")] = "draft"
    pending = await world.ask(in_minutes=5)
    world.now += 3600
    approved = await world.authoring.decide(pending["schedule_id"], "approve", decided_by="user")
    assert approved["next_fire_at"] == pytest.approx(world.now)


async def test_listing_reports_the_rules_and_filters_to_yours(world: World) -> None:
    await world.ask(cron="0 9 * * *")
    await world.authoring.create_for_person(world.projects.projects["p1"], spawn_body())
    listing = await world.authoring.list_for_agent(world.caller, {})
    assert len(listing["schedules"]) == 2
    mine = await world.authoring.list_for_agent(world.caller, {"mine": True})
    assert [item["yours"] for item in mine["schedules"]] == [True]
    # The policy is exactly the facts that still decide something, and no number an
    # agent would plan around that no longer exists.
    assert listing["policy"] == {
        "project_name": "Alpha",
        "schedule_grant": "granted",
        "can_change_other_agents_schedules": True,
        "scheduled_runs_opted_in": True,
        "install_enabled": True,
        "requests_left_this_hour": world.config.agent_schedule_hourly_budget - 1,
    }


async def test_a_person_editing_an_agent_schedule_vouches_for_it(world: World) -> None:
    armed = await world.ask(cron="0 9 * * *")
    spec = parse_spec(spawn_body(cron="0 10 * * *"), now=NOW)
    replaced = await world.store.replace(
        armed["schedule_id"], spec=spec, next_fire_at=NOW + 60, now=NOW, fires_per_day=1
    )
    assert replaced is not None and replaced["approval_state"] == "approved"
    # Editing a pending request is not approving it.
    world.require_approval()
    pending = await world.ask(cron="0 * * * *", prompt="hourly")
    edited = await world.store.replace(
        pending["schedule_id"], spec=spec, next_fire_at=NOW + 60, now=NOW, fires_per_day=1
    )
    assert edited is not None
    assert edited["approval_state"] == "pending"
    assert edited["disabled_reason"] == "awaiting_approval"
    assert edited["next_fire_at"] is None


async def test_the_mcp_tools_are_transport_over_the_service(world: World) -> None:
    import json

    from swe_mux.mcp import McpService

    service = McpService(world.sessions, world.history, schedule_authoring=world.authoring)
    made = await service.dispatch_tool(
        world.caller, "request_schedule", {"prompt": "Look again.", "in_minutes": 45}
    )
    assert made["status"] == "scheduled"
    listed = await service.dispatch_tool(world.caller, "list_schedules", {"mine": True})
    assert [item["schedule_id"] for item in listed["schedules"]] == [made["schedule_id"]]
    # A refusal is a typed result the agent can act on, not a protocol fault.
    refused = await service.handle_rpc(
        world.caller,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "request_schedule", "arguments": {"prompt": "x"}},
        },
    )
    assert refused is not None and refused["result"]["isError"] is True
    assert json.loads(refused["result"]["content"][0]["text"])["error"] == "invalid_trigger"
    edited = await service.dispatch_tool(
        world.caller,
        "update_schedule",
        {"schedule_id": made["schedule_id"], "label": "Second look"},
    )
    assert (edited["status"], edited["label"]) == ("updated", "Second look")
    cancelled = await service.dispatch_tool(
        world.caller, "cancel_schedule", {"schedule_id": made["schedule_id"]}
    )
    assert cancelled["status"] == "cancelled"
    # With no authoring service wired, the tools say so rather than half-writing.
    bare = McpService(world.sessions, world.history)
    unavailable = await bare.handle_rpc(
        world.caller,
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "list_schedules", "arguments": {}},
        },
    )
    assert unavailable is not None and unavailable["result"]["isError"] is True


# ---- firing ------------------------------------------------------------------


async def due(world: World, schedule_id: str) -> None:
    await world.store.set_next_fire(schedule_id, world.now, now=world.now)


async def test_an_agent_spawn_fires_with_an_attributed_seed(world: World) -> None:
    result = await world.ask(in_minutes=30, prompt="Check the build.")
    world.now += 1800
    settled = await world.scheduler.tick(now=world.now)
    assert [item["outcome"] for item in settled] == ["spawned"]
    seed = world.spawned[0]["seed_text"]
    assert seed.startswith("[swe-mux] This session was started by the schedule")
    assert result["schedule_id"] in seed
    assert '"planner"' in seed
    assert seed.endswith("Check the build.")


async def test_lowering_the_level_turns_an_armed_schedule_back_into_a_request(
    world: World,
) -> None:
    armed = await world.ask(cron="0 * * * *")
    assert armed["status"] == "scheduled"
    world.require_approval()
    await due(world, armed["schedule_id"])
    settled = await world.scheduler.tick(now=world.now)
    assert settled[0]["outcome"] == "skipped"
    assert "approval" in settled[0]["reason"]
    assert world.spawned == []
    row = await world.store.get(armed["schedule_id"])
    assert row is not None
    assert row["approval_state"] == "pending"
    assert row["enabled"] is False


async def test_an_approved_schedule_is_not_re_judged(world: World) -> None:
    # Approved while the Project is at `draft`, and fired while it still is: a person's
    # approval is that person's authority, and the level is not asked again.
    world.require_approval()
    pending = await world.ask(cron="0 * * * *")
    await world.authoring.decide(pending["schedule_id"], "approve", decided_by="user")
    await due(world, pending["schedule_id"])
    settled = await world.scheduler.tick(now=world.now)
    assert settled[0]["outcome"] == "spawned"


async def test_an_expired_schedule_is_disarmed_and_does_not_fire(world: World) -> None:
    armed = await world.ask(cron="0 9 * * *", expires_in_days=1)
    world.now += 2 * 86_400
    await due(world, armed["schedule_id"])
    settled = await world.scheduler.tick(now=world.now)
    assert settled == []
    row = await world.store.get(armed["schedule_id"])
    assert row is not None and row["enabled"] is False and row["disabled_reason"] == "expired"
    assert "expired" in world.events.actions()


async def test_resuming_yourself_while_open_delivers_into_your_pane(world: World) -> None:
    result = await world.ask(action="resume", in_minutes=60, prompt="Check CI again.")
    world.now += 3600
    settled = await world.scheduler.tick(now=world.now)
    assert settled[0]["outcome"] == "delivered"
    assert settled[0]["session_id"] == "pty-me"
    message = world.queued[-1]
    assert message["target_session_id"] == "pty-me"
    # The conversation asked for this itself, so it is armed on its own request.
    assert message["armed"] is True
    assert message["sender_kind"] == "rule"
    assert message["solicited_by"] == result["schedule_id"]
    assert message["body"].startswith("[swe-mux] Scheduled message: you set up the schedule")
    assert message["body"].endswith("Check CI again.")
    row = await world.store.get(result["schedule_id"])
    # A pane this schedule did not open never becomes its own live session.
    assert row is not None and row["last_session_id"] is None
    assert world.spawned == []


@pytest.mark.parametrize("held", [False, True])
async def test_resuming_yourself_after_ending_starts_on_the_attributed_prompt(
    world: World, monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    """"Pick this up later" with the pane gone: the conversation reopens on the prompt."""
    result = await world.ask(action="resume", in_minutes=60, prompt="Check CI again.")
    row = await world.store.get(result["schedule_id"])
    assert row is not None
    world.sessions.sessions.clear()
    opened: list[dict[str, Any]] = []

    async def resume(_row: dict[str, Any], **kwargs: Any) -> Any:
        opened.append(kwargs)
        session = world.sessions.add(FakeRecord(id="pty-again", name="planner"))
        return ResumeOutcome(session, "run_me", 1, SOURCE_ID)

    monkeypatch.setattr("swe_mux.scheduler.resume_run", resume)
    world.hold = "auto-delivery is paused install-wide" if held else None
    world.now += 3600
    settled = await world.scheduler.tick(now=world.now)

    assert settled[0]["outcome"] == "spawned", settled
    if held:
        assert opened[0]["prompt"] == ""
        message = world.queued[-1]
        assert message["target_session_id"] == "pty-again"
        assert message["solicited_by"] == result["schedule_id"]
        said = message["body"]
    else:
        assert not world.queued
        said = opened[0]["prompt"]
    assert said.startswith("[swe-mux] Scheduled message: you set up the schedule")
    assert said.endswith("\n\nCheck CI again.")


async def test_an_armed_message_waits_out_the_load_behind_an_opening_prompt(
    world: World,
) -> None:
    """Queued behind nothing, it would be pasted into a CLI that is still loading."""
    result = await world.ask(action="resume", in_minutes=60, prompt="Check CI again.")
    row = await world.store.get(result["schedule_id"])
    assert row is not None
    spec = replace(
        spec_from_row(row),
        follow_ups=(FollowUp(body="then summarize"), FollowUp(body="later", delay_seconds=600)),
    )
    await world.scheduler._queue_messages(
        row, spec, "pty-me", run_id="r1", started_on_prompt=True
    )
    assert [(item["body"], item["armed"]) for item in world.queued] == [
        ("then summarize", True),
        ("later", True),
    ]
    assert [item["constraints"]["not_before"] - world.now for item in world.queued] == [
        OPENING_PROMPT_LOAD_SECONDS,
        600,
    ]


async def test_a_delivery_still_respects_the_skip_policy(world: World) -> None:
    result = await world.ask(action="resume", in_minutes=60, when_live="skip")
    world.now += 3600
    settled = await world.scheduler.tick(now=world.now)
    assert settled[0]["outcome"] == "skipped"
    assert all(item.get("solicited_by") != result["schedule_id"] for item in world.queued)


async def test_resuming_another_conversation_is_attributed_to_its_author(world: World) -> None:
    # The target is open in somebody else's pane, so the prompt is delivered there as
    # the authoring agent's message - armed only on that conversation's own grant.
    world.caller.record.native_session_id = ""
    world.caller.record.agent_run_id = "run_planner"
    world.history.rows["run_planner"] = {**world.history.rows["run_me"], "id": "run_planner"}
    world.sessions.add(
        FakeRecord(id="pty-owner", agent_run_id="run_me", native_session_id=SOURCE_ID)
    )
    result = await world.ask(action="resume", target="run_me", in_minutes=60, prompt="Status?")
    world.now += 3600
    settled = await world.scheduler.tick(now=world.now)
    assert settled[0]["outcome"] == "delivered"
    message = world.queued[-1]
    assert message["target_session_id"] == "pty-owner"
    assert message["sender_kind"] == "agent"
    assert message["sender_id"] == "pty-me"
    assert "solicited_by" not in message
    assert "It is not from the operator" in message["body"]
    assert result["target"]["is_you"] is False


async def test_a_persons_resume_says_its_message_as_that_person(world: World) -> None:
    """Untouched by everything an agent's schedule carries: no header, no solicitation.

    The message is the person's own text, so it is staged as theirs and armed, and
    auto-delivery's gates decide when it goes (the operator's decision, 2026-12-06).
    """
    person = await world.store.create(
        project_id="p1",
        project_root=world.root("p1"),
        spec=parse_spec(
            {
                "label": "mine",
                "prompt": "carry on",
                "action": "resume",
                "target_run_id": "run_me",
                "trigger_kind": "once",
                "run_at": NOW + 60,
                "when_live": "deliver",
            },
            now=NOW,
        ),
        next_fire_at=NOW,
        now=NOW,
        author=ScheduleAuthor(),
    )
    settled = await world.scheduler.tick(now=world.now)
    assert settled[0]["outcome"] == "delivered"
    message = world.queued[-1]
    assert message["sender_kind"] == "user"
    assert message["armed"] is True
    assert "solicited_by" not in message
    assert message["body"] == "carry on"
    assert message["origin"]["kind"] == "schedule"
    assert person["author_kind"] == "user"
