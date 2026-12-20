"""Approving a drafted spawn starts the session the card described.

The failure this pins is the quiet one at the end of a long chain: a field
accepted on the MCP call, stored on the row, rendered on the card, and then
dropped by the approval handler. The human agrees to "an opus session", an
ordinary one starts, and nothing anywhere reports a difference - the approval is
the only step where a dropped field is invisible to *both* parties, because the
agent that asked has moved on and the human has no reason to re-check.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from swe_mux import app_keys as keys
from swe_mux.config import Config
from swe_mux.models import ProjectRecord
from swe_mux.project_files import append_observation, read_observations
from swe_mux.routes import observations as observation_routes
from swe_mux.routes import sessions as session_routes
from swe_mux.spawn_contract import SpawnWatchGroup


class _Events:
    def __init__(self) -> None:
        self.emitted: list[tuple[str, dict[str, Any]]] = []

    async def emit(self, name: str, **payload: Any) -> None:
        self.emitted.append((name, payload))


def _request(root: Path, observation_id: str, project: ProjectRecord) -> Any:
    async def json_body() -> dict[str, Any]:
        return {"decision": "approve"}

    return SimpleNamespace(
        app={
            keys.PROJECTS: SimpleNamespace(projects={"p1": project}),
            keys.CONFIG: Config(data_dir=root / "data"),
            keys.EVENTS: _Events(),
        },
        match_info={"project_id": "p1", "observation_id": observation_id},
        json=json_body,
        headers={},
        # Sender provenance is read off the transport rather than the body, so a
        # stub has to have one. `None` is the local-console case.
        transport=None,
    )


async def _draft(root: Path, project: ProjectRecord, **fields: Any) -> str:
    result = await append_observation(
        root,
        "Spawn request from worker",
        kind="spawn_request",
        request={"status": "pending", "from_session": "s1", **fields},
    )
    return str(result["appended_id"])


@pytest.mark.asyncio
async def test_approving_starts_the_session_on_the_model_the_card_promised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "work"
    root.mkdir()
    project = ProjectRecord(id="p1", name="Work", root=str(root), position=0)
    observation_id = await _draft(
        root, project, prompt="run the migration", backend="claude", model="claude-opus-5"
    )
    bodies: list[dict[str, Any]] = []

    async def fake_spawn(_app: Any, body: dict[str, Any]) -> Any:
        bodies.append(body)
        return SimpleNamespace(
            record=SimpleNamespace(id="new-1", snapshot=lambda: {"id": "new-1"})
        )

    monkeypatch.setattr(session_routes, "_spawn_from_body", fake_spawn)
    await observation_routes.decide_observation_request(
        cast(Any, _request(root, observation_id, project))
    )
    assert bodies[0]["model"] == "claude-opus-5"
    assert bodies[0]["seed_text"] == "run the migration"
    stored = await read_observations(root)
    assert stored["observations"][0]["request"]["status"] == "approved"


@pytest.mark.asyncio
async def test_approving_a_request_that_named_no_model_carries_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The key is absent rather than empty: `--model ''` on a command line is a
    worse outcome than the default the Project already resolves to."""
    root = tmp_path / "work"
    root.mkdir()
    project = ProjectRecord(id="p1", name="Work", root=str(root), position=0)
    observation_id = await _draft(root, project, prompt="run it", backend="claude")
    bodies: list[dict[str, Any]] = []

    async def fake_spawn(_app: Any, body: dict[str, Any]) -> Any:
        bodies.append(body)
        return SimpleNamespace(
            record=SimpleNamespace(id="new-1", snapshot=lambda: {"id": "new-1"})
        )

    monkeypatch.setattr(session_routes, "_spawn_from_body", fake_spawn)
    await observation_routes.decide_observation_request(
        cast(Any, _request(root, observation_id, project))
    )
    assert "model" not in bodies[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["branch", "resume"])
async def test_approving_a_continuation_opens_the_conversation_the_card_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """The stored row is a closed list of fields, so one left off it vanishes here.

    A branch approved without its source would start an ordinary session that knows
    nothing, under a card that promised a copy of a conversation.
    """
    root = tmp_path / "work"
    root.mkdir()
    project = ProjectRecord(id="p1", name="Work", root=str(root), position=0)
    source = {
        "action": action, "source_run_id": "run-9", "source_name": "Storage migration",
        "from_message_id": "m7", "mode": "after",
    }
    observation_id = await _draft(root, project, prompt="try B", backend="claude", **source)
    opened: list[dict[str, Any]] = []

    class Continuations:
        async def open_drafted(self, request: dict[str, Any], **kwargs: Any) -> Any:
            opened.append({**request, **kwargs})
            session = SimpleNamespace(
                record=SimpleNamespace(id="new-1", snapshot=lambda: {"id": "new-1"})
            )
            return SimpleNamespace(session=session)

    async def no_spawn(_app: Any, _body: dict[str, Any]) -> Any:
        raise AssertionError("a continuation is not an ordinary spawn")

    monkeypatch.setattr(session_routes, "_spawn_from_body", no_spawn)
    request = _request(root, observation_id, project)
    request.app[keys.CONTINUATIONS] = Continuations()
    await observation_routes.decide_observation_request(cast(Any, request))

    assert {key: opened[0][key] for key in source} == source
    assert opened[0]["prompt"] == "try B" and opened[0]["from_session"] == "s1"
    stored = (await read_observations(root))["observations"][0]["request"]
    assert (stored["status"], stored["session_id"]) == ("approved", "new-1")


class _WatchStub:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def watch(self, caller: Any, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"caller": caller.record.id, **kwargs})
        return {"watch_id": "watch_ok", "status": "watching"}

    async def watch_sessions(
        self, caller: Any, targets: list[str], **kwargs: Any
    ) -> dict[str, Any]:
        return await self.watch(caller, target=targets[0], **kwargs)


def _requester(run_id: str = "run-1") -> Any:
    return SimpleNamespace(record=SimpleNamespace(id="s1", agent_run_id=run_id))


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [None, SpawnWatchGroup("audit", 3)])
async def test_approving_arms_the_watch_the_request_deferred(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: SpawnWatchGroup | None
) -> None:
    """The consent travels with the request: watch=true on the draft becomes a
    real settle watch for the requester at the moment a human approves - and
    only while the requesting conversation is still the run that asked."""
    root = tmp_path / "work"
    root.mkdir()
    project = ProjectRecord(id="p1", name="Work", root=str(root), position=0)
    observation_id = await _draft(
        root,
        project,
        prompt="run it",
        backend="claude",
        from_run_id="run-1",
        watch="true",
        watch_timeout_minutes="45",
        **({"watch_group": batch.encode()} if batch else {}),
    )
    watch = _WatchStub()

    async def fake_spawn(_app: Any, body: dict[str, Any]) -> Any:
        return SimpleNamespace(
            record=SimpleNamespace(id="new-1", snapshot=lambda: {"id": "new-1"})
        )

    monkeypatch.setattr(session_routes, "_spawn_from_body", fake_spawn)
    request = _request(root, observation_id, project)
    request.app[keys.SESSIONS] = SimpleNamespace(sessions={"s1": _requester()})
    request.app[keys.SESSION_WATCH] = watch

    await observation_routes.decide_observation_request(cast(Any, request))

    assert watch.calls[0]["caller"] == "s1"
    assert watch.calls[0]["target"] == "new-1"
    assert watch.calls[0]["timeout_minutes"] == "45"
    assert watch.calls[0].get("spawn_group") == batch


@pytest.mark.asyncio
async def test_a_rolled_requester_gets_no_watch_and_the_approval_still_lands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "work"
    root.mkdir()
    project = ProjectRecord(id="p1", name="Work", root=str(root), position=0)
    observation_id = await _draft(
        root, project, prompt="run it", backend="claude",
        from_run_id="run-1", watch="true",
    )
    watch = _WatchStub()

    async def fake_spawn(_app: Any, body: dict[str, Any]) -> Any:
        return SimpleNamespace(
            record=SimpleNamespace(id="new-1", snapshot=lambda: {"id": "new-1"})
        )

    monkeypatch.setattr(session_routes, "_spawn_from_body", fake_spawn)
    request = _request(root, observation_id, project)
    request.app[keys.SESSIONS] = SimpleNamespace(
        sessions={"s1": _requester(run_id="run-2")}
    )
    request.app[keys.SESSION_WATCH] = watch

    response = await observation_routes.decide_observation_request(cast(Any, request))

    assert watch.calls == []
    assert response.status == 201
    stored = await read_observations(root)
    assert stored["observations"][0]["request"]["status"] == "approved"


@pytest.mark.asyncio
async def test_approving_applies_the_deferred_pane_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "work"
    root.mkdir()
    project = ProjectRecord(id="p1", name="Work", root=str(root), position=0)
    observation_id = await _draft(
        root, project, prompt="run it", backend="claude", pane="split_vertical"
    )
    spawned: list[Any] = []

    async def fake_spawn(_app: Any, body: dict[str, Any]) -> Any:
        session = SimpleNamespace(
            record=SimpleNamespace(id="new-1", pane_hint="", snapshot=lambda: {"id": "new-1"})
        )
        spawned.append(session)
        return session

    monkeypatch.setattr(session_routes, "_spawn_from_body", fake_spawn)
    await observation_routes.decide_observation_request(
        cast(Any, _request(root, observation_id, project))
    )
    assert spawned[0].record.pane_hint == "split_vertical"


@pytest.mark.asyncio
async def test_approving_files_the_session_under_the_agent_that_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An approved worker is that agent's as much as one it started directly, named group
    included; a requester that is gone by then costs the filing and not the spawn."""
    root = tmp_path / "work"
    root.mkdir()
    project = ProjectRecord(id="p1", name="Work", root=str(root), position=0)
    filed: list[tuple[str, str, str]] = []

    class Groups:
        async def spawned(self, parent: Any, child: Any, *, group: str = "") -> str:
            filed.append((parent.id, child.id, group))
            return group

    async def fake_spawn(_app: Any, body: dict[str, Any]) -> Any:
        return SimpleNamespace(
            record=SimpleNamespace(id="new-1", snapshot=lambda: {"id": "new-1"})
        )

    monkeypatch.setattr(session_routes, "_spawn_from_body", fake_spawn)
    for sessions in ({"s1": SimpleNamespace(record=SimpleNamespace(id="s1"))}, {}):
        observation_id = await _draft(
            root, project, prompt="run it", backend="claude", group="Docs"
        )
        request = _request(root, observation_id, project)
        request.app[keys.SESSIONS] = SimpleNamespace(sessions=sessions)
        request.app[keys.SESSION_GROUPS] = Groups()
        response = await observation_routes.decide_observation_request(cast(Any, request))
        assert response.status == 201
    assert filed == [("s1", "new-1", "Docs")]
