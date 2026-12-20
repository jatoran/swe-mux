"""An agent branching or resuming a conversation (`session_continuation.py`).

Driven through `SessionControlService`, because the grant, the budget and the draft are
what stand between an agent asking and a process starting, and over real Claude
transcripts, because what a branch contains is the point of making one.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from swe_mux import session_branch, session_resume
from swe_mux.adapters import ClaudeAdapter
from swe_mux.conversation_target import resolve_conversation_target
from swe_mux.prompt_queue import QueueError
from swe_mux.session_continuation import SessionContinuations
from swe_mux.session_control import SessionControlService
from swe_mux.spawn_contract import SpawnWatchGroup

from .support.claude_transcript import read_records, write_source
from .test_branch import FakeAutomationStore, FakeBus

WORKER = "aaaaaaaa-2222-4a7b-8c9d-0e1f2a3b4c5d"


@pytest.fixture(autouse=True)
def _fast_settle(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_branch, "BRANCH_SIBLING_SETTLE_SECONDS", 0.01)
    monkeypatch.setattr(session_resume, "RESUME_SETTLE_SECONDS", 0.01)
    monkeypatch.setattr(session_resume, "RESUME_RETRY_BACKOFF_SECONDS", 0.0)


class Events(FakeBus):
    async def emit(self, name: str, **payload: Any) -> None:
        self.emitted.append((name, payload))


class World:
    """One Project, an agent that asks, and the conversations it can ask about."""

    def __init__(self, tmp_path: Path, *, grant: str = "granted") -> None:
        self.root = tmp_path / "project"
        self.root.mkdir()
        self.adapter = ClaudeAdapter(
            "claude.exe", data_home_resolver=lambda: tmp_path / "claude-home"
        )
        self.transcripts = self.adapter.transcript_path("probe", self.root).parent
        self.sessions: dict[str, Any] = {}
        self.rows: dict[str, dict[str, Any]] = {}
        self.spawned: list[dict[str, Any]] = []
        self.queued: list[dict[str, Any]] = []
        self.drafts: list[dict[str, Any]] = []
        self.notified: list[dict[str, Any]] = []
        self.dies = False
        self.brake: str | None = None
        self.events = Events()
        self.store = FakeAutomationStore({"run-worker": "Storage migration"})
        project = SimpleNamespace(id="p1", name="Main", root=str(self.root))
        projects = SimpleNamespace(projects={"p1": project})
        manager = SimpleNamespace(
            sessions=self.sessions,
            adapters={"claude": self.adapter},
            spawn=self._spawn,
            stop=self._stop,
            conversation_holder=lambda _backend, _native: None,
        )
        self.continuations = SessionContinuations(
            sessions=manager,
            projects=projects,
            history=SimpleNamespace(history_entry=self._row),
            automation_store=self.store,
            events=self.events,
            enqueue=self._enqueue,
            send_hold=self._brake,
        )
        self.control = SessionControlService(
            sessions=manager,
            projects=projects,
            config=SimpleNamespace(request_spawn_enabled=True, agent_spawn_hourly_budget=3),
            events=self.events,
            readiness_evaluate=lambda _session: {},
            automation_gate=self._gate,
            grant_field=lambda _root: grant,
            interrupt_op=self._unused,
            graceful_end_op=self._unused,
            is_daemon_owner=lambda _session: False,
            spawn_grant_field=lambda _root: grant,
            draft_spawn=self._draft,
            continuations=self.continuations,
            message_op=self._notify,
        )
        self.caller = self.conversation("caller", name="orchestrator", state="working")
        self.worker = self.conversation("worker", name="claude-9f2c", state="idle")

    def conversation(self, key: str, *, name: str, state: str) -> Any:
        native = {"caller": "aaaaaaaa-1111-4a7b-8c9d-0e1f2a3b4c5d", "worker": WORKER}[key]
        path = write_source(self.transcripts, native)
        record = SimpleNamespace(
            id=f"pane-{key}", backend="claude", native_session_id=native,
            agent_run_id=f"run-{key}", project_id="p1", project_scope_id="scope-1", name=name,
            auto_named=key == "worker", cwd=str(self.root), run_cwd=str(self.root), state=state,
            pid=10,
        )
        session = SimpleNamespace(
            record=record, agent_lifecycle_id=native, transcript_path=path,
            composer=SimpleNamespace(pending=False),
        )
        self.sessions[record.id] = session
        self.rows[record.agent_run_id] = {
            "id": record.agent_run_id, "native_id": native, "backend": "claude", "name": name,
            "cwd": str(self.root), "project_id": "p1", "agent_visible": 1,
            "auto_named": int(key == "worker"), "transcript_path": str(path),
        }
        return session

    def end(self, session: Any) -> None:
        self.sessions.pop(session.record.id)

    async def _gate(self, _root: str) -> frozenset[str]:
        return frozenset({"session_control"})

    async def _row(self, run_id: str) -> dict[str, Any] | None:
        return self.rows.get(run_id)

    async def _unused(self, *_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("not part of continuing a conversation")

    async def _spawn(self, **kwargs: Any) -> Any:
        self.spawned.append(kwargs)
        sid = f"new-{len(self.spawned)}"
        session = SimpleNamespace(
            record=SimpleNamespace(
                id=sid, backend=kwargs["backend"], name=kwargs["name"], project_id="p1",
                state="exited" if self.dies else "idle", exit_code=1 if self.dies else None,
                agent_run_id=kwargs.get("adopt_run_id") or f"run-{sid}", pid=99,
                native_session_id=kwargs.get("resume_native_id"), pane_hint=None,
            )
        )
        self.sessions[sid] = session
        return session

    async def _stop(self, sid: str) -> None:
        self.sessions.pop(sid, None)

    async def _enqueue(self, **kwargs: Any) -> dict[str, Any]:
        self.queued.append(kwargs)
        return {"id": f"msg-{len(self.queued)}", "state": "armed"}

    async def _brake(self) -> str | None:
        return self.brake

    async def _draft(self, _caller: Any, **kwargs: Any) -> dict[str, Any]:
        self.drafts.append(kwargs)
        return {"status": "drafted", "request_id": "obs-1"}

    async def _notify(self, _caller: Any, **kwargs: Any) -> dict[str, Any]:
        self.notified.append(kwargs)
        return {"message_id": "msg-live", "state": "armed"}

    def prompt(self) -> str:
        """What the newest branch was started on."""
        return str(self.spawned[-1]["args"][-1])

    def forked(self) -> list[dict[str, Any]]:
        path = self.adapter.transcript_path(
            self.spawned[-1]["resume_native_id"], Path(self.spawned[-1]["cwd"])
        )
        return [record for record in read_records(path) if record.get("uuid")]


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


# ---------------------------------------------------------------------- branch


async def test_an_agent_branches_itself_in_the_middle_of_its_turn(world: World) -> None:
    """The case a person never has: the branch is asked for from inside the turn."""
    path = world.caller.transcript_path
    with path.open("ab") as handle:
        handle.write(
            b'{"parentUuid":"a3","isSidechain":false,"type":"assistant","uuid":"a9",'
            b'"message":{"role":"assistant","content":[{"type":"tool_use","id":"tu9",'
            b'"name":"mcp__mux__request_spawn","input":{}}]}}\n'
        )
    before = path.read_bytes()

    result = await world.control.spawn(
        world.caller, prompt="Try the other approach.", branch_from="self", name="alt"
    )

    assert result["status"] == "spawned" and result["session_id"] == "new-1"
    assert result["continues"] == {"kind": "branch", "run_id": "run-caller"}
    assert result["branch_point"]["mode"] == "now"
    assert path.read_bytes() == before
    # Cut before the unanswered call, which the provider would reject the copy for.
    assert world.forked()[-1]["uuid"] == "a3"
    assert world.spawned[0]["name"] == "alt"
    assert world.store.edges[0]["relation"] == "branch"


async def test_a_branch_is_told_what_it_is_before_its_prompt(world: World) -> None:
    await world.control.spawn(world.caller, prompt="Try B.", branch_from="self")

    header, _, body = world.prompt().partition("\n\n")
    assert body == "Try B."
    assert 'of session "orchestrator" (pane-caller)' in header
    assert "It made you" in header
    # It remembers being asked to branch, and planning the original's work.
    assert "do not branch again" in header
    assert "Do not carry on with that work" in header
    assert str(world.root) in header


async def test_an_agent_branches_another_session_without_touching_it(world: World) -> None:
    before = world.worker.transcript_path.read_bytes()

    result = await world.control.spawn(
        world.caller, prompt="Review this.", branch_from="claude-9f2c"
    )

    assert result["continues"]["run_id"] == "run-worker"
    assert 'Agent session "orchestrator" (pane-caller) made you' in world.prompt()
    assert world.worker.transcript_path.read_bytes() == before
    assert world.worker.record.state == "idle" and not world.queued
    # Named for the title a person sees, not the one the session was created with.
    assert world.spawned[0]["name"] == "B1-Storage migration"


async def test_an_agent_branches_a_conversation_whose_session_is_gone(world: World) -> None:
    world.end(world.worker)

    result = await world.control.spawn(
        world.caller, prompt="What did you decide?", branch_from="run-worker"
    )

    assert result["status"] == "spawned"
    assert "The original has ended" in world.prompt()
    assert world.forked()[-1]["uuid"] == "a3"


async def test_an_agent_can_name_the_message_to_branch_at(world: World) -> None:
    reading = await session_branch.read_conversation(
        world.worker.transcript_path, "claude", WORKER
    )
    second = [m for m in reading.live_messages if m["role"] == "user"][1]

    result = await world.control.spawn(
        world.caller, prompt="Answer it differently.", branch_from="pane-worker",
        from_message_id=second["message_id"], mode="before",
    )

    assert result["branch_point"]["mode"] == "before"
    assert "up to an earlier point" in world.prompt()
    assert world.forked()[-1]["uuid"] == "a2"


@pytest.mark.parametrize(
    ("arguments", "code"),
    [
        ({"branch_from": "self", "backend": "codex"}, "invalid_backend"),
        ({"branch_from": "self", "model": "opus"}, "invalid_model"),
        ({"from_message_id": "m1"}, "invalid_branch"),
        ({"branch_from": "nobody"}, "target_not_found"),
        ({"branch_from": "self", "from_message_id": "gone"}, "branch_point_unknown"),
    ],
)
async def test_a_branch_that_cannot_be_made_as_asked_is_refused(
    world: World, arguments: dict[str, Any], code: str
) -> None:
    with pytest.raises(QueueError) as refused:
        await world.control.spawn(world.caller, prompt="Go.", **arguments)
    assert refused.value.code == code
    assert not world.spawned


async def test_branches_spend_the_spawn_budget(world: World) -> None:
    for _ in range(3):
        await world.control.spawn(world.caller, prompt="Go.", branch_from="self")
    with pytest.raises(QueueError) as refused:
        await world.control.spawn(world.caller, prompt="Go.", branch_from="self")
    assert refused.value.code == "origin_budget_exhausted"
    assert len(world.spawned) == 3


async def test_a_branch_that_dies_is_reported_and_still_counted(world: World) -> None:
    world.dies = True
    for _ in range(3):
        with pytest.raises(QueueError) as refused:
            await world.control.spawn(world.caller, prompt="Go.", branch_from="self")
        assert refused.value.code == "branch_sibling_failed"
    with pytest.raises(QueueError) as refused:
        await world.control.spawn(world.caller, prompt="Go.", branch_from="self")
    assert refused.value.code == "origin_budget_exhausted"


async def test_a_retry_with_the_same_key_branches_once(world: World) -> None:
    first = await world.control.spawn(
        world.caller, prompt="Go.", branch_from="self", correlation_id="k"
    )
    again = await world.control.spawn(
        world.caller, prompt="Go.", branch_from="self", correlation_id="k"
    )
    assert again == first and len(world.spawned) == 1


# ---------------------------------------------------------------------- resume


async def test_an_agent_resumes_a_past_conversation_now(world: World) -> None:
    world.end(world.worker)

    result = await world.control.resume(
        world.caller, target="run-worker", prompt="Is the migration safe to run?"
    )

    assert result["status"] == "spawned"
    assert result["continues"] == {"kind": "resume", "run_id": "run-worker"}
    spawn = world.spawned[0]
    # The same conversation and the same run, not a copy of either.
    assert spawn["resume_native_id"] == WORKER and spawn["adopt_run_id"] == "run-worker"
    assert spawn["name"] == "Storage migration"
    # On the command line, not pasted: a paste would have to wait for the CLI to start.
    header, _, body = world.prompt().partition("\n\n")
    assert body == "Is the migration safe to run?"
    assert 'Agent session "orchestrator" (pane-caller) reopened this conversation' in header
    assert "It is not from the operator" in header
    assert not world.queued and "message" not in result


async def test_a_resume_waits_in_the_queue_while_nothing_may_be_sent_unseen(
    world: World,
) -> None:
    """The hold is a person's, and reopening a session is no way around it."""
    world.end(world.worker)
    world.brake = "quiet hours are active"

    result = await world.control.resume(
        world.caller, target="run-worker", prompt="Is the migration safe to run?"
    )

    assert "args" not in world.spawned[0]
    message = world.queued[0]
    assert message["target_session_id"] == "new-1"
    assert message["body"].endswith("Is the migration safe to run?")
    assert "It is not from the operator" in message["body"]
    assert (message["sender_kind"], message["sender_id"]) == ("agent", "pane-caller")
    assert result["message"] == {"message_id": "msg-1", "state": "armed"}
    assert "has not been sent" in result["note"]


async def test_resuming_an_open_conversation_messages_it_instead(world: World) -> None:
    """A CLI opens a conversation once, and the session somebody is in is the answer."""
    result = await world.control.resume(world.caller, target="claude-9f2c", prompt="Status?")

    assert result["status"] == "already_open"
    assert result["session_id"] == "pane-worker"
    assert world.notified[0]["target"] == "pane-worker"
    assert world.notified[0]["body"] == "Status?"
    assert not world.spawned and not world.queued


async def test_an_agent_cannot_resume_the_conversation_it_is_in(world: World) -> None:
    with pytest.raises(QueueError) as refused:
        await world.control.resume(world.caller, target="self", prompt="Go on.")
    assert refused.value.code == "already_open"
    assert "request_schedule" in str(refused.value)


async def test_a_conversation_the_cli_deleted_is_refused(world: World) -> None:
    world.end(world.worker)
    Path(world.rows["run-worker"]["transcript_path"]).rename(world.root / "gone.jsonl")
    with pytest.raises(QueueError) as refused:
        await world.control.resume(world.caller, target="run-worker", prompt="Go on.")
    assert refused.value.code == "transcript_unavailable"
    assert not world.spawned


# ---------------------------------------------------------------------- drafts


async def test_a_project_that_wants_to_be_asked_gets_a_draft(tmp_path: Path) -> None:
    world = World(tmp_path, grant="draft")

    group = SpawnWatchGroup("audit", 3)
    result = await world.control.spawn(
        world.caller, prompt="Try B.", branch_from="self", watch=True, watch_group=group,
    )

    assert result["status"] == "drafted" and not world.spawned
    assert world.drafts[0]["watch_group"] == group
    source = world.drafts[0]["source"]
    assert source["action"] == "branch" and source["source_run_id"] == "run-caller"
    # Fixed now: the conversation moves on while the request waits.
    assert source["from_message_id"] and source["mode"] == "after"


async def test_approving_a_draft_opens_the_branch_that_was_asked_for(tmp_path: Path) -> None:
    world = World(tmp_path, grant="draft")
    await world.control.spawn(world.caller, prompt="Try B.", branch_from="self")
    draft = world.drafts[0]
    with world.caller.transcript_path.open("ab") as handle:
        handle.write(
            b'{"parentUuid":"a3","isSidechain":false,"type":"user","uuid":"u8",'
            b'"origin":{"kind":"human"},"message":{"role":"user","content":"Moved on"}}\n'
        )

    opened = await world.continuations.open_drafted(
        {**draft["source"], "from_session": "pane-caller", "from_name": "orchestrator"},
        prompt=draft["prompt"], name="",
    )

    assert opened.session.record.id == "new-1"
    assert world.forked()[-1]["uuid"] == "a3"
    assert world.prompt().endswith("Try B.")


async def test_approving_a_resume_reopens_the_conversation(tmp_path: Path) -> None:
    world = World(tmp_path, grant="draft")
    world.end(world.worker)
    await world.control.resume(world.caller, target="run-worker", prompt="Still safe?")
    source = world.drafts[0]["source"]
    assert source["action"] == "resume" and not world.spawned

    await world.continuations.open_drafted(
        {**source, "from_session": "pane-caller", "from_name": "orchestrator"},
        prompt="Still safe?", name="",
    )

    assert world.spawned[0]["resume_native_id"] == WORKER
    assert world.prompt().endswith("Still safe?")


# ---------------------------------------------------------------------- naming


async def test_a_name_two_conversations_share_is_refused(world: World) -> None:
    world.worker.record.name = "orchestrator"
    with pytest.raises(QueueError) as refused:
        await world.continuations.target(world.caller, "orchestrator", "")
    assert refused.value.code == "ambiguous_target"


async def test_a_conversation_prefers_the_pane_that_has_it_open(world: World) -> None:
    ended = SimpleNamespace(
        record=SimpleNamespace(
            **{**vars(world.worker.record), "id": "pane-old", "state": "exited"}
        )
    )
    held = {"pane-old": ended, "pane-worker": world.worker}
    found = await resolve_conversation_target(
        world.caller, "claude-9f2c", "",
        sessions=SimpleNamespace(sessions=held),
        projects=SimpleNamespace(projects={"p1": SimpleNamespace(id="p1", name="Main")}),
        history=SimpleNamespace(history_entry=world._row),
    )
    assert found.live_session is world.worker
