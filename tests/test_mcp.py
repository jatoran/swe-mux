"""Phase 4.5: mux MCP v0 — read/discovery surface, identity, scope, bounds.

What these pin is the surface's contract, not its wording: caller identity is
derived from the injected token and never claimed; every tool defaults to the
caller's Project and answers "not found" identically for scope misses and true
misses; the `project` argument is the only way past that default, and the answer
says which scope produced it; output is bounded and credential-shaped content is
withheld; and the read surface is read-only end to end.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from swe_mux import mcp as mcp_module
from swe_mux.agent_context import AgentContextService
from swe_mux.agent_worktree_context import ResolvedLandWorktree, WorktreeContextRefusal
from swe_mux.git_projects import ProjectIdentity
from swe_mux.harness import release_alias_advice
from swe_mux.land_queue import LandRefusal
from swe_mux.mcp import (
    LIST_MAX_BYTES,
    TOOLS,
    TRANSCRIPT_MAX_MESSAGES,
    AmbiguousIdentity,
    McpAuthError,
    McpService,
    session_summary,
)
from swe_mux.mcp_contract import (
    CONFIGURATOR_READ_TOOL_NAMES,
    CONFIGURATOR_WRITE_TOOL_NAMES,
    READ_TOOL_NAMES,
    WRITE_TOOL_NAMES,
    claude_read_permissions,
)
from swe_mux.project_files import create_note, write_note
from swe_mux.prompt_queue import QueueError


def record(
    sid: str,
    *,
    project_id: str = "p1",
    scope_id: str = "scope-1",
    backend: str = "claude",
    state: str = "working",
    auto_named: bool = True,
) -> Any:
    return SimpleNamespace(
        id=sid,
        name=f"{backend}-{sid[:6]}",
        auto_named=auto_named,
        backend=backend,
        state=state,
        state_detail=None,
        awaiting_reason=None,
        idle_reason=None,
        model="claude-sonnet-5",
        cwd="D:/work",
        project_id=project_id,
        project_scope_id=scope_id,
        project_label="Work",
        agent_run_id=sid,
        agent_run_seq=0,
        native_session_id=sid,
        created_at=1.0,
        last_activity_ts=2.0,
        tokens_in=10,
        tokens_out=20,
        context_pct=12.5,
        spawn_env={"SECRET_THING": "sk-live-abcdef"},
    )


def live_session(sid: str, *, token: str = "", transcript: Path | None = None, **kw: Any) -> Any:
    return SimpleNamespace(
        record=record(sid, **kw),
        mcp_token=token,
        transcript_path=transcript,
    )


class HistoryStub:
    def __init__(
        self,
        rows: list[dict[str, Any]] | None = None,
        *,
        window: dict[str, Any] | None = None,
    ) -> None:
        self.rows = rows or []
        self.window = window or {"stale": True, "messages": []}
        self.page_calls: list[dict[str, Any]] = []

    async def history_page(self, **kwargs: Any) -> dict[str, Any]:
        self.page_calls.append(kwargs)
        return {"items": list(self.rows), "next_cursor": None}

    async def search_history_index(self, **kwargs: Any) -> dict[str, Any]:
        self.page_calls.append(kwargs)
        limit = int(kwargs.get("limit") or len(self.rows))
        return {
            "items": list(self.rows[:limit]),
            "has_more": len(self.rows) > limit,
            "candidate_truncated": False,
        }

    async def history_message_window(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return self.window

    async def history_entry(self, session_id: str) -> dict[str, Any] | None:
        return next((row for row in self.rows if row.get("id") == session_id), None)

    async def agent_runs_for_session(self, session_id: str) -> list[dict[str, Any]]:
        return [row for row in self.rows if row.get("note_id") == session_id]


class AutomationStoreStub:
    def __init__(
        self,
        titles: dict[str, str] | None = None,
        checkpoints: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.titles = titles or {}
        self.checkpoints = checkpoints or {}

    async def annotations(self, **_kwargs: Any) -> list[dict[str, Any]]:
        return [
            {"agent_run_id": run_id, "content": title}
            for run_id, title in self.titles.items()
        ]

    async def checkpoint(self, key: str) -> dict[str, Any] | None:
        return self.checkpoints.get(key)


class MessagingStub:
    def __init__(self) -> None:
        self.targets: list[str] = []
        self.calls: list[dict[str, Any]] = []

    async def notify(self, _caller: Any, *, target: str, **kwargs: Any) -> dict[str, Any]:
        self.targets.append(target)
        self.calls.append({"target": target, **kwargs})
        return {"target_session_id": target}


def manager_for(*sessions: Any) -> Any:
    table = {session.record.id: session for session in sessions}

    def resolve(identity: str) -> Any:
        if identity in table:
            return table[identity]
        named = [s for s in table.values() if s.record.name == identity]
        if len(named) == 1:
            return named[0]
        raise KeyError(identity)

    return SimpleNamespace(sessions=table, resolve=resolve)


def service_for(
    *sessions: Any,
    history: HistoryStub | None = None,
    titles: dict[str, str] | None = None,
    automation_store: Any = None,
    messaging: Any = None,
    agent_context: Any = None,
    projects: Any = None,
) -> McpService:
    return McpService(
        manager_for(*sessions),
        history or HistoryStub(),
        messaging=messaging,
        automation_store=automation_store or AutomationStoreStub(titles),
        agent_context=agent_context,
        projects=projects,
    )


# ------------------------------------------------------------------ identity


def test_caller_is_derived_from_the_token_never_claimed() -> None:
    caller = live_session("s1", token="tok-one")
    service = service_for(caller, live_session("s2", token="tok-two"))
    assert service.resolve_caller("Bearer tok-one") is caller
    for bad in ("Bearer wrong", "tok-one", "", None, "Bearer "):
        with pytest.raises(McpAuthError):
            service.resolve_caller(bad)


def test_an_empty_session_token_never_authenticates() -> None:
    # Pre-feature sessions (adopted from an older daemon) hold no token; an
    # empty bearer must not match their empty string.
    service = service_for(live_session("s1", token=""))
    with pytest.raises(McpAuthError):
        service.resolve_caller("Bearer ")


# ------------------------------------------------------------------- scoping


@pytest.mark.asyncio
async def test_list_sessions_is_scoped_to_the_caller_project() -> None:
    caller = live_session("s1", token="tok")
    sibling = live_session("s2", project_id="p1")
    foreign = live_session("s3", project_id="p2")
    service = service_for(caller, sibling, foreign)
    result = await service.list_sessions(caller, {})
    ids = {item["session_id"] for item in result["sessions"]}
    assert ids == {"s1", "s2"}
    you = [item for item in result["sessions"] if item.get("you")]
    assert [item["session_id"] for item in you] == ["s1"]


@pytest.mark.asyncio
async def test_list_sessions_is_combined_bounded_searchable_and_pageable() -> None:
    caller = live_session("s00", token="tok")
    live = [live_session(f"s{index:02d}") for index in range(1, 21)]
    rows = [
        {
            "id": f"ended-{index:02d}",
            "name": f"codex-ended-{index:02d}",
            "backend": "codex",
            "model": "gpt-test",
            "project_id": "p1",
            "project_scope_id": "scope-1",
            "final_state": "exited",
        }
        for index in range(20)
    ]
    service = service_for(caller, *live, history=HistoryStub(rows))

    first = await service.list_sessions(caller, {"include_ended": True, "limit": 100})
    second = await service.list_sessions(
        caller,
        {
            "include_ended": True,
            "limit": 100,
            "cursor": first["next_cursor"],
        },
    )
    first_ids = {
        item["agent_run_id"]
        for item in [*first["sessions"], *first["ended_sessions"]]
    }
    second_ids = {
        item["agent_run_id"]
        for item in [*second["sessions"], *second["ended_sessions"]]
    }

    assert first["count"] == 25
    assert first["has_more"] is True
    assert first["next_cursor"]
    assert second["count"] == 16
    assert not first_ids & second_ids
    assert len(json.dumps(first).encode("utf-8")) <= LIST_MAX_BYTES

    filtered = await service.list_sessions(
        caller, {"include_ended": True, "query": "ENDED-07"}
    )
    assert filtered["sessions"] == []
    assert [item["agent_run_id"] for item in filtered["ended_sessions"]] == [
        "ended-07"
    ]

    with pytest.raises(ValueError, match="does not match"):
        await service.list_sessions(
            caller,
            {
                "include_ended": True,
                "query": "different",
                "cursor": first["next_cursor"],
            },
        )


@pytest.mark.asyncio
async def test_sessions_include_the_same_effective_display_name_as_the_ui() -> None:
    caller = live_session("s1", token="tok")
    generated = live_session("s2")
    manual = live_session("s3", auto_named=False)
    service = service_for(
        caller,
        generated,
        manual,
        titles={"s2": "Fix Sidebar Sorting", "s3": "Ignored generated title"},
    )

    result = await service.list_sessions(caller, {})
    by_id = {item["session_id"]: item for item in result["sessions"]}

    assert by_id["s1"]["display_name"] == "claude-s1"
    assert by_id["s2"]["name"] == "claude-s2"
    assert by_id["s2"]["display_name"] == "Fix Sidebar Sorting"
    assert by_id["s3"]["display_name"] == "claude-s3"


@pytest.mark.asyncio
async def test_exact_display_name_resolves_live_sessions() -> None:
    caller = live_session("s1", token="tok")
    target = live_session("s2")
    service = service_for(caller, target, titles={"s2": "Fix Sidebar Sorting"})

    result = await service.get_session(caller, {"session_id": "Fix Sidebar Sorting"})

    assert result["session_id"] == "s2"
    assert result["name"] == "claude-s2"
    assert result["display_name"] == "Fix Sidebar Sorting"


@pytest.mark.asyncio
async def test_ambiguous_display_name_names_the_candidates_instead_of_guessing() -> None:
    caller = live_session("s1", token="tok")
    first = live_session("s2")
    second = live_session("s3")
    service = service_for(
        caller,
        first,
        second,
        titles={"s2": "Same title", "s3": "Same title"},
    )

    # Never a weak match, and never a bare "not found" either: "not found" is
    # unactionable when the session does exist twice, which is the normal case
    # once a call reaches past one Project.
    with pytest.raises(AmbiguousIdentity) as raised:
        await service.get_session(caller, {"session_id": "Same title"})
    assert raised.value.candidates == ["s2", "s3"]
    assert "s2, s3" in str(raised.value)


@pytest.mark.asyncio
async def test_notify_accepts_the_display_name_but_sends_the_stable_id() -> None:
    caller = live_session("s1", token="tok")
    target = live_session("s2")
    messaging = MessagingStub()
    service = service_for(
        caller,
        target,
        titles={"s2": "Fix Sidebar Sorting"},
        messaging=messaging,
    )

    result = await service.notify(
        caller,
        {"target": "Fix Sidebar Sorting", "body": "Review this", "delivery": "when_idle"},
    )

    assert messaging.targets == ["s2"]
    assert result["target_session_id"] == "s2"


@pytest.mark.asyncio
async def test_notify_resolves_a_display_name_across_projects_and_carries_the_scope() -> None:
    # Generated UI titles are only resolvable here, so this layer maps the name
    # to an id. It also hands the write the scope it used, because the write
    # re-checks it rather than trusting this resolution.
    caller = live_session("s1", token="tok")
    foreign = live_session("s3", project_id="p2")
    messaging = MessagingStub()
    service = service_for(
        caller,
        foreign,
        titles={"s3": "Pack The Atlas"},
        messaging=messaging,
        projects=projects_stub(),
    )

    named = await service.notify(
        caller,
        {"target": "Pack The Atlas", "body": "hi", "delivery": "when_idle", "project": "fleet"},
    )
    qualified = await service.notify(
        caller, {"target": "Pixel Lab/Pack The Atlas", "body": "hi", "delivery": "when_idle"}
    )

    assert named["target_session_id"] == "s3"
    assert messaging.calls[0]["project"] == "fleet"
    assert qualified["target_session_id"] == "s3"
    assert messaging.calls[1]["project"] == "Pixel Lab"


@pytest.mark.asyncio
async def test_notify_refuses_an_ambiguous_target_as_a_typed_result() -> None:
    caller = live_session("s1", token="tok")
    messaging = MessagingStub()
    service = service_for(
        caller,
        live_session("s2"),
        live_session("s3", project_id="p2"),
        titles={"s2": "Same title", "s3": "Same title"},
        messaging=messaging,
        projects=projects_stub(),
    )

    with pytest.raises(QueueError) as caught:
        await service.notify(
            caller,
            {
                "target": "Same title",
                "body": "which one",
                "delivery": "when_idle",
                "project": "fleet",
            },
        )

    assert caught.value.code == "ambiguous_target"
    assert caught.value.payload["candidates"] == ["s2", "s3"]
    assert not messaging.calls


@pytest.mark.asyncio
async def test_recently_ended_sessions_include_and_resolve_the_display_name() -> None:
    caller = live_session("s1", token="tok")
    history = HistoryStub(
        [
            {
                "id": "ended-1",
                "name": "codex-ended",
                "backend": "codex",
                "project_id": "p1",
                "project_scope_id": "scope-1",
                "auto_named": 1,
                "final_state": "exited",
            }
        ]
    )
    service = service_for(
        caller,
        history=history,
        titles={"ended-1": "Fix Sidebar Sorting"},
    )

    listing = await service.list_sessions(caller, {"include_ended": True})
    resolved = await service.get_session(caller, {"session_id": "Fix Sidebar Sorting"})

    assert listing["ended_sessions"][0]["display_name"] == "Fix Sidebar Sorting"
    assert resolved["session_id"] == "ended-1"
    assert resolved["display_name"] == "Fix Sidebar Sorting"


@pytest.mark.asyncio
async def test_scope_and_true_misses_answer_identically() -> None:
    # Confirming a foreign session exists is itself a leak; both answers must
    # be byte-identical "not found".
    caller = live_session("s1", token="tok")
    foreign = live_session("s3", project_id="p2")
    service = service_for(caller, foreign)
    with pytest.raises(KeyError):
        await service.get_session(caller, {"session_id": "s3"})
    with pytest.raises(KeyError):
        await service.get_session(caller, {"session_id": "never-existed"})


@pytest.mark.asyncio
async def test_search_history_passes_the_caller_project_filter() -> None:
    history = HistoryStub()
    caller = live_session("s1", token="tok")
    service = service_for(caller, history=history)
    await service.search_history(caller, {"query": "deploy"})
    assert history.page_calls[0]["project_id"] == "p1"
    assert history.page_calls[0]["limit"] <= 50


# ------------------------------------------------------- widening the scope


def projects_stub(**roots: str) -> Any:
    return SimpleNamespace(
        projects={
            pid: SimpleNamespace(id=pid, name=name, root=roots.get(pid, f"D:/{pid}"))
            for pid, name in (("p1", "Work"), ("p2", "Pixel Lab"))
        }
    )


@pytest.mark.asyncio
async def test_the_fleet_is_reachable_but_only_when_the_caller_asks() -> None:
    caller = live_session("s1", token="tok")
    sibling = live_session("s2", project_id="p1")
    foreign = live_session("s3", project_id="p2")
    service = service_for(caller, sibling, foreign, projects=projects_stub())

    default = await service.list_sessions(caller, {})
    fleet = await service.list_sessions(caller, {"project": "fleet"})
    named = await service.list_sessions(caller, {"project": "Pixel Lab"})

    assert {item["session_id"] for item in default["sessions"]} == {"s1", "s2"}
    assert {item["session_id"] for item in fleet["sessions"]} == {"s1", "s2", "s3"}
    assert {item["session_id"] for item in named["sessions"]} == {"s3"}
    # The caller stays first and its own Project outranks the rest, so widening
    # never pushes a sibling off the first page.
    assert [item["session_id"] for item in fleet["sessions"]] == ["s1", "s2", "s3"]
    assert fleet["project_scope"] == "fleet"
    assert named["project_scope"] == "Pixel Lab"


@pytest.mark.asyncio
async def test_a_default_listing_says_what_the_default_hid() -> None:
    # The hint has to live in the result: an agent reads answers far more often
    # than it reads a tool schema, and a default it cannot discover reads as a
    # prohibition.
    caller = live_session("s1", token="tok")
    service = service_for(caller, live_session("s3", project_id="p2"))

    default = await service.list_sessions(caller, {})
    fleet = await service.list_sessions(caller, {"project": "fleet"})

    assert default["project_scope"] == "self"
    assert default["live_sessions_in_other_projects"] == 1
    assert 'project:"fleet"' in default["scope_note"]
    # Nothing left to advertise once the caller has widened.
    assert "scope_note" not in fleet


@pytest.mark.asyncio
async def test_each_session_entry_names_its_project() -> None:
    caller = live_session("s1", token="tok")
    service = service_for(caller, live_session("s3", project_id="p2"))
    result = await service.list_sessions(caller, {"project": "fleet"})
    by_id = {item["session_id"]: item for item in result["sessions"]}
    assert by_id["s3"]["project_id"] == "p2"
    assert by_id["s1"]["project_label"] == "Work"


@pytest.mark.asyncio
async def test_an_unknown_project_names_the_projects_that_exist() -> None:
    caller = live_session("s1", token="tok")
    service = service_for(caller, projects=projects_stub())
    with pytest.raises(ValueError, match="Pixel Lab"):
        await service.list_sessions(caller, {"project": "pixellab"})


@pytest.mark.asyncio
async def test_a_session_in_another_project_resolves_only_under_a_wider_scope() -> None:
    caller = live_session("s1", token="tok")
    foreign = live_session("s3", project_id="p2")
    service = service_for(caller, foreign, projects=projects_stub())

    with pytest.raises(KeyError):
        await service.get_session(caller, {"session_id": "s3"})
    widened = await service.get_session(caller, {"session_id": "s3", "project": "fleet"})
    assert widened["session_id"] == "s3"
    assert widened["project_scope"] == "fleet"


@pytest.mark.asyncio
async def test_search_widens_its_project_filter_only_when_asked() -> None:
    history = HistoryStub()
    caller = live_session("s1", token="tok")
    service = service_for(caller, history=history, projects=projects_stub())

    await service.search_history(caller, {"query": "deploy", "project": "fleet"})
    await service.search_history(caller, {"query": "deploy", "project": "Pixel Lab"})

    assert history.page_calls[0]["project_id"] is None
    assert history.page_calls[1]["project_id"] == "p2"


@pytest.mark.asyncio
async def test_a_hit_from_another_project_is_not_readable_by_default() -> None:
    row = {
        "id": "run-9",
        "note_id": "session-9",
        "name": "claude-run",
        "backend": "claude",
        "project_id": "p2",
        "project_scope_id": "scope-2",
        "agent_visible": 1,
        "agent_run_seq": 1,
        "match_ordinal": 4,
        "match_role": "assistant",
        "match_ts": "2026-08-01T00:00:01Z",
        "match_mtime_ns": 1,
        "match_size": 2,
        "match_parser_version": 3,
        "excerpt": "the other project's answer",
        "match_kind": "message",
    }
    history = HistoryStub(
        [row], window={"stale": False, "messages": [{"ordinal": 4, "role": "assistant"}]}
    )
    caller = live_session("s1", token="tok")
    service = service_for(caller, history=history, projects=projects_stub())

    found = await service.search_history(caller, {"query": "answer", "project": "fleet"})
    hit_id = found["hits"][0]["hit_id"]
    assert found["hits"][0]["hit_id"]

    # The hit carries its own Project, so reading it back has to say `project`
    # again. A hit id is not a capability that widens the next call.
    with pytest.raises(KeyError):
        await service.read_transcript(caller, {"hit_id": hit_id})
    read = await service.read_transcript(caller, {"hit_id": hit_id, "project": "fleet"})
    assert read["agent_run_id"] == "run-9"


@pytest.mark.asyncio
async def test_search_history_returns_compact_hits_then_reads_only_hit_context() -> None:
    row = {
        "id": "run-1",
        "note_id": "session-1",
        "name": "claude-run",
        "backend": "claude",
        "project_id": "p1",
        "project_scope_id": "scope-1",
        "agent_visible": 1,
        "agent_run_seq": 3,
        "match_ordinal": 7,
        "match_role": "assistant",
        "match_ts": "2026-08-01T00:00:01Z",
        "match_mtime_ns": 123,
        "match_size": 456,
        "match_parser_version": 2,
        "excerpt": "the deployment needle is here",
        "match_kind": "message",
        "relevance": 0.9,
        "cwd": "D:/private/path",
    }
    history = HistoryStub(
        [row],
        window={
            "stale": False,
            "messages": [
                {"ordinal": 6, "role": "user", "ts": None, "text": "before"},
                {
                    "ordinal": 7,
                    "role": "assistant",
                    "ts": "2026-08-01T00:00:01Z",
                    "text": "the deployment needle is here",
                },
                {"ordinal": 8, "role": "user", "ts": None, "text": "after"},
            ],
        },
    )
    caller = live_session("s1", token="tok")
    service = service_for(
        caller,
        history=history,
        titles={"run-1": "Desktop packaging"},
    )

    search = await service.search_history(
        caller,
        {
            "query": "deployment needle",
            "roles": ["assistant"],
            "title_query": "packaging",
            "session_after": "2026-01-01T00:00:00Z",
            "message_before": "2027-01-01T00:00:00Z",
        },
    )

    assert search["hit_count"] == 1
    hit = search["hits"][0]
    assert hit["title"] == "Desktop packaging"
    assert hit["role"] == "assistant"
    assert hit["hit_id"]
    assert "cwd" not in hit
    assert history.page_calls[0]["search_scope"] == "assistant"
    assert history.page_calls[0]["title_query"] == "packaging"
    assert history.page_calls[0]["generated_title_run_ids"] == ("run-1",)

    context = await service.read_transcript(caller, {"hit_id": hit["hit_id"]})

    assert context["around_hit"] is True
    assert [message["text"] for message in context["messages"]] == [
        "before",
        "the deployment needle is here",
        "after",
    ]
    assert [message["is_match"] for message in context["messages"]] == [
        False,
        True,
        False,
    ]


@pytest.mark.asyncio
async def test_search_history_requires_filters_and_binds_cursor_to_query() -> None:
    caller = live_session("s1", token="tok")
    rows = [
        {
            "id": f"run-{index}",
            "name": f"run-{index}",
            "backend": "claude",
            "project_id": "p1",
            "project_scope_id": "scope-1",
            "match_ordinal": index,
            "match_role": "user",
            "match_ts": None,
            "match_mtime_ns": 1,
            "match_size": 2,
            "match_parser_version": 2,
            "excerpt": "needle",
            "match_kind": "message",
        }
        for index in range(3)
    ]
    history = HistoryStub(rows)
    service = service_for(caller, history=history)

    with pytest.raises(ValueError, match="query or at least one filter"):
        await service.search_history(caller, {})

    await service.search_history(
        caller, {"roles": ["user", "assistant"], "run_ids": ["run-0"]}
    )
    assert history.page_calls[-1]["include_metadata"] is False

    first = await service.search_history(
        caller, {"query": "needle", "limit": 2, "max_output_bytes": 2048}
    )
    assert first["next_cursor"]
    with pytest.raises(ValueError, match="does not match"):
        await service.search_history(
            caller,
            {"query": "different", "limit": 2, "cursor": first["next_cursor"]},
        )


# ------------------------------------------------- output shape and redaction


def test_session_summary_is_an_allowlist_that_cannot_leak_spawn_env() -> None:
    summary = session_summary(record("s1"), display_name="Fix Sidebar Sorting")
    flattened = json.dumps(summary)
    assert "spawn_env" not in flattened
    assert "sk-live" not in flattened
    assert summary["state"] == "working"
    assert summary["display_name"] == "Fix Sidebar Sorting"


@pytest.mark.asyncio
async def test_read_transcript_is_bounded_and_redacts_credential_shapes(
    tmp_path: Path,
) -> None:
    transcript = tmp_path / "t.jsonl"
    lines = [
        json.dumps({"type": "user", "message": {"content": f"message {index}"}})
        for index in range(300)
    ]
    lines.append(
        json.dumps(
            {"type": "user", "message": {"content": "api_key = sk-live-abcdef1234567890"}}
        )
    )
    transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")
    caller = live_session("s1", token="tok", transcript=transcript)
    service = service_for(caller)

    result = await service.read_transcript(
        caller, {"session_id": "s1", "max_messages": 10_000}
    )
    assert result["message_count"] <= TRANSCRIPT_MAX_MESSAGES
    last = result["messages"][-1]["text"]
    assert "sk-live" not in last
    assert "redacted" in last
    ordinary = result["messages"][0]["text"]
    assert ordinary.startswith("message ")


@pytest.mark.asyncio
async def test_read_transcript_defaults_to_a_small_window_and_text_budget(
    tmp_path: Path,
) -> None:
    transcript = tmp_path / "large.jsonl"
    transcript.write_text(
        "\n".join(
            json.dumps(
                {
                    "type": "user",
                    "message": {"content": f"message {index} " + ("x" * 4_000)},
                }
            )
            for index in range(30)
        )
        + "\n",
        encoding="utf-8",
    )
    caller = live_session("s1", token="tok", transcript=transcript)
    service = service_for(caller)

    result = await service.read_transcript(
        caller, {"session_id": "s1", "max_output_bytes": 1_024}
    )

    assert result["message_count"] == 12
    assert result["messages"][0]["text"].startswith("message 18 ")
    assert result["returned_text_bytes"] <= 1_024
    assert result["content_truncated"] is True

    explicit = await service.read_transcript(
        caller,
        {"session_id": "s1", "max_messages": 200, "max_output_bytes": 1_024},
    )
    assert explicit["message_count"] == 30
    assert explicit["returned_text_bytes"] <= 1_024


@pytest.mark.asyncio
async def test_read_transcript_accepts_the_display_name(tmp_path: Path) -> None:
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(
        json.dumps({"type": "user", "message": {"content": "hello"}}) + "\n",
        encoding="utf-8",
    )
    caller = live_session("s1", token="tok")
    target = live_session("s2", transcript=transcript)
    service = service_for(caller, target, titles={"s2": "Fix Sidebar Sorting"})

    result = await service.read_transcript(
        caller, {"session_id": "Fix Sidebar Sorting"}
    )

    assert result["session_id"] == "s2"
    assert result["messages"][0]["text"] == "hello"


@pytest.mark.asyncio
async def test_self_defaults_resolve_the_calling_session(tmp_path: Path) -> None:
    transcript = tmp_path / "self.jsonl"
    transcript.write_text(
        json.dumps({"type": "user", "message": {"content": "my transcript"}}) + "\n",
        encoding="utf-8",
    )
    caller = live_session("s1", token="tok", transcript=transcript)
    service = service_for(caller)

    details = await service.get_session(caller, {})
    transcript_result = await service.read_transcript(caller, {"from": "head"})

    assert details["session_id"] == "s1"
    assert transcript_result["session_id"] == "s1"
    assert transcript_result["messages"][0]["text"] == "my transcript"


@pytest.mark.asyncio
async def test_explicit_run_id_reads_a_colliding_superseded_run(tmp_path: Path) -> None:
    current_path = tmp_path / "current.jsonl"
    old_path = tmp_path / "old.jsonl"
    current_path.write_text(
        json.dumps({"type": "user", "message": {"content": "current marker"}}) + "\n",
        encoding="utf-8",
    )
    old_path.write_text(
        json.dumps({"type": "user", "message": {"content": "old marker"}}) + "\n",
        encoding="utf-8",
    )
    caller = live_session("s1", token="tok", transcript=current_path)
    caller.record.agent_run_id = "run-current"
    caller.record.agent_run_seq = 1
    history = HistoryStub(
        [
            {
                "id": "s1",
                "note_id": "s1",
                "agent_run_seq": 0,
                "name": "claude-s1",
                "backend": "claude",
                "native_id": "s1",
                "transcript_path": str(old_path),
                "project_id": "p1",
                "project_scope_id": "scope-1",
                "agent_visible": 1,
            }
        ]
    )
    service = service_for(caller, history=history)

    result = await service.read_transcript(
        caller,
        {"session_id": "self", "agent_run_id": "s1", "from": "head"},
    )

    assert result["session_id"] == "s1"
    assert result["agent_run_id"] == "s1"
    assert result["agent_run_seq"] == 0
    assert result["own_superseded_run"] is True
    assert [item["text"] for item in result["messages"]] == ["old marker"]


@pytest.mark.asyncio
async def test_explicit_run_id_cannot_read_a_siblings_superseded_run() -> None:
    caller = live_session("s1", token="tok")
    sibling = live_session("s2")
    history = HistoryStub(
        [
            {
                "id": "run-sibling-old",
                "note_id": "s2",
                "backend": "claude",
                "project_id": "p1",
                "project_scope_id": "scope-1",
                "agent_visible": 1,
            }
        ]
    )
    service = service_for(caller, sibling, history=history)

    with pytest.raises(KeyError):
        await service.read_transcript(
            caller,
            {"session_id": "s2", "agent_run_id": "run-sibling-old"},
        )


@pytest.mark.asyncio
async def test_read_transcript_pages_from_both_ends_and_binds_cursor_to_run(
    tmp_path: Path,
) -> None:
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(
        "\n".join(
            json.dumps({"type": "user", "message": {"content": f"message {index}"}})
            for index in range(6)
        )
        + "\n",
        encoding="utf-8",
    )
    caller = live_session("s1", token="tok", transcript=transcript)
    other = live_session("s2", transcript=transcript)
    service = service_for(caller, other)

    head = await service.read_transcript(
        caller, {"session_id": "s1", "from": "head", "max_messages": 2}
    )
    head_next = await service.read_transcript(
        caller,
        {"session_id": "s1", "cursor": head["next_cursor"], "max_messages": 2},
    )
    tail = await service.read_transcript(
        caller, {"session_id": "s1", "from": "tail", "max_messages": 2}
    )

    assert [item["text"] for item in head["messages"]] == ["message 0", "message 1"]
    assert [item["text"] for item in head_next["messages"]] == ["message 2", "message 3"]
    assert [item["text"] for item in tail["messages"]] == ["message 4", "message 5"]
    assert {item["agent_run_id"] for item in head["messages"]} == {"s1"}
    with pytest.raises(ValueError, match="different agent run"):
        await service.read_transcript(
            caller, {"session_id": "s2", "cursor": head["next_cursor"]}
        )


@pytest.mark.asyncio
async def test_read_transcript_system_records_require_explicit_opt_in(tmp_path: Path) -> None:
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "user",
                        "isMeta": True,
                        "message": {
                            "content": "<system-reminder>internal context</system-reminder>"
                        },
                    }
                ),
                json.dumps({"type": "user", "message": {"content": "real request"}}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    caller = live_session("s1", token="tok", transcript=transcript)
    service = service_for(caller)

    ordinary = await service.read_transcript(caller, {"session_id": "s1", "from": "head"})
    explicit = await service.read_transcript(
        caller,
        {"session_id": "s1", "from": "head", "include_system": True},
    )

    assert [item["text"] for item in ordinary["messages"]] == ["real request"]
    assert [item["role"] for item in explicit["messages"]] == ["meta", "user"]


@pytest.mark.asyncio
async def test_get_session_includes_run_brief_and_own_superseded_runs(tmp_path: Path) -> None:
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(
        json.dumps({"type": "user", "message": {"content": "opening request"}}) + "\n",
        encoding="utf-8",
    )
    caller = live_session("s1", token="tok", transcript=transcript)
    caller.record.agent_run_id = "run-current"
    caller.record.agent_run_seq = 1
    history = HistoryStub(
        [
            {
                "id": "run-old",
                "note_id": "s1",
                "agent_run_seq": 0,
                "name": "claude-s1",
                "backend": "claude",
                "project_id": "p1",
                "project_scope_id": "scope-1",
                "agent_visible": 1,
            },
            {
                "id": "run-current",
                "note_id": "s1",
                "agent_run_seq": 1,
                "name": "claude-s1",
                "backend": "claude",
                "project_id": "p1",
                "project_scope_id": "scope-1",
                "agent_visible": 1,
            },
        ]
    )
    service = service_for(caller, history=history, titles={"run-current": "Pinned work"})

    result = await service.get_session(caller, {"session_id": "s1"})

    assert result["run_brief"]["pinned_title"] == "Pinned work"
    assert result["run_brief"]["opening_request"] == "opening request"
    assert result["superseded_runs"][0]["agent_run_id"] == "run-old"
    assert result["superseded_runs"][0]["agent_run_seq"] == 0


@pytest.mark.asyncio
async def test_get_ended_session_uses_persisted_opening_request() -> None:
    caller = live_session("s1", token="tok")
    row = {
        "id": "run-old",
        "agent_run_id": "run-old",
        "name": "claude-old",
        "backend": "claude",
        "project_id": "p1",
        "project_scope_id": "scope-1",
        "agent_visible": 1,
    }
    store = AutomationStoreStub(
        checkpoints={"run-prompt:run-old": {"text": "persisted opening request"}}
    )
    service = service_for(
        caller,
        history=HistoryStub([row]),
        automation_store=store,
    )

    result = await service.get_session(caller, {"session_id": "run-old"})

    assert result["run_brief"]["opening_request"] == "persisted opening request"


@pytest.mark.asyncio
async def test_read_transcript_reports_absence_instead_of_fabricating(
    tmp_path: Path,
) -> None:
    caller = live_session("s1", token="tok", transcript=tmp_path / "missing.jsonl")
    service = service_for(caller)
    result = await service.read_transcript(caller, {"session_id": "s1"})
    assert result["messages"] == []
    assert "no transcript" in result["note"]


@pytest.mark.asyncio
async def test_read_transcript_refuses_a_stale_local_source_across_remote_boundary(
    tmp_path: Path,
) -> None:
    caller = live_session("s1", token="tok", transcript=tmp_path / "local.jsonl")
    caller.record.runtime_boundary = "remote"
    service = service_for(caller)

    result = await service.read_transcript(caller, {"session_id": "s1"})

    assert result["messages"] == []
    assert result["capability"] == "agent-bridge-unavailable"
    assert result["reason"] == "remote_terminal_boundary"
    assert result["agent_run_id"] == "s1"
    assert result["agent_run_seq"] == 0


@pytest.mark.asyncio
async def test_memory_tools_share_the_project_agent_context_inventory(
    tmp_path: Path,
) -> None:
    root = tmp_path / "project"
    home = tmp_path / "home"
    memory = home / "memory"
    root.mkdir()
    memory.mkdir(parents=True)
    (root / "AGENTS.md").write_text("project rules\n", encoding="utf-8")
    (memory / "MEMORY.md").write_text("learned fact\n", encoding="utf-8")
    (home / ".claude").mkdir()
    (home / ".claude" / "settings.json").write_text(
        '{"autoMemoryDirectory": "~/memory"}', encoding="utf-8"
    )
    context = AgentContextService(tmp_path / "backups", home=home)
    project = SimpleNamespace(id="p1", name="Work", root=str(root))
    projects = SimpleNamespace(projects={project.id: project})
    caller = live_session("s1", token="tok")
    service = service_for(
        caller,
        agent_context=context,
        projects=projects,
    )

    inventory = await service.memory_sources(caller, {})
    by_label = {item["label"]: item for item in inventory["sources"]}
    assert by_label["AGENTS.md"]["readers"] == ["codex", "omp", "pi", "opencode", "agy"]
    assert by_label["AGENTS.md"]["harness"] == "codex"
    assert by_label["AGENTS.md"]["entrypoint_kind"] == "project_root_instructions"
    assert by_label["MEMORY.md"]["harness"] == "claude"
    assert by_label["MEMORY.md"]["entrypoint_kind"] == "entrypoint"
    providers = {item["id"]: item for item in inventory["providers"]}
    assert providers["claude"]["status"] == "available"
    assert providers["pi"]["status"] == "unsupported"

    read = await service.read_memory(
        caller, {"source_id": by_label["MEMORY.md"]["id"]}
    )
    assert read["text"].replace("\r\n", "\n") == "learned fact\n"
    assert read["source"]["revision"] == by_label["MEMORY.md"]["revision"]
    assert read["source"]["harness"] == "claude"
    assert read["source"]["entrypoint_kind"] == "entrypoint"
    assert read["redacted"] is False
    with pytest.raises(ValueError, match="unknown agent context source"):
        await service.read_memory(caller, {"source_id": "memory:claude:.."})


@pytest.mark.asyncio
async def test_read_memory_withholds_credential_shaped_content(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    (root / "AGENTS.md").write_text(
        "api_key = sk-live-abcdef1234567890\n", encoding="utf-8"
    )
    context = AgentContextService(tmp_path / "backups", home=tmp_path / "home")
    project = SimpleNamespace(id="p1", name="Work", root=str(root))
    caller = live_session("s1", token="tok")
    service = service_for(
        caller,
        agent_context=context,
        projects=SimpleNamespace(projects={project.id: project}),
    )

    read = await service.read_memory(caller, {"source_id": "instruction:codex"})
    assert read["redacted"] is True
    assert "sk-live" not in read["text"]


@pytest.mark.asyncio
async def test_project_notes_are_bounded_read_only_and_project_scoped(tmp_path: Path) -> None:
    root = tmp_path / "project"
    other_root = tmp_path / "other"
    root.mkdir()
    other_root.mkdir()
    identity = ProjectIdentity("p1", "Work", str(root), "registered")
    created = await create_note(root, "Release checks", project=identity)
    await write_note(
        root,
        created["id"],
        "All manual checks passed.\n",
        created["revision"],
        title="Release checks",
        project=identity,
    )
    project = SimpleNamespace(id="p1", name="Work", root=str(root))
    foreign = SimpleNamespace(id="p2", name="Other", root=str(other_root))
    caller = live_session("s1", token="tok")
    service = service_for(
        caller,
        projects=SimpleNamespace(projects={"p1": project, "p2": foreign}),
    )

    inventory = await service.project_notes(caller, {})
    note = await service.read_project_note(
        caller, {"note_id": inventory["notes"][0]["note_id"]}
    )

    assert inventory["project"] == {"id": "p1", "name": "Work"}
    assert note["markdown"] == "All manual checks passed.\n"
    assert "path" not in json.dumps(note)
    assert not (other_root / ".swe-mux").exists()


@pytest.mark.asyncio
async def test_notes_in_another_project_are_reachable_and_labelled(tmp_path: Path) -> None:
    root = tmp_path / "project"
    other_root = tmp_path / "other"
    root.mkdir()
    other_root.mkdir()
    foreign_identity = ProjectIdentity("p2", "Pixel Lab", str(other_root), "registered")
    created = await create_note(other_root, "Sprite pipeline", project=foreign_identity)
    await write_note(
        other_root,
        created["id"],
        "Atlas packing is done.\n",
        created["revision"],
        title="Sprite pipeline",
        project=foreign_identity,
    )
    caller = live_session("s1", token="tok")
    service = service_for(
        caller,
        projects=projects_stub(p1=str(root), p2=str(other_root)),
    )

    default = await service.project_notes(caller, {})
    fleet = await service.project_notes(caller, {"project": "fleet"})
    titles = {item["title"]: item for item in fleet["notes"]}

    assert "Sprite pipeline" not in {item["title"] for item in default["notes"]}
    assert titles["Sprite pipeline"]["project_name"] == "Pixel Lab"
    # A note id belongs to one Project, so the fleet form is what makes a
    # fleet-wide listing actionable rather than decorative.
    read = await service.read_project_note(
        caller, {"note_id": titles["Sprite pipeline"]["note_id"], "project": "fleet"}
    )
    assert read["markdown"] == "Atlas packing is done.\n"
    assert read["project"]["name"] == "Pixel Lab"
    with pytest.raises(QueueError):
        await service.read_project_note(
            caller, {"note_id": titles["Sprite pipeline"]["note_id"]}
        )


# ------------------------------------------------------------------ protocol


@pytest.mark.asyncio
async def test_initialize_negotiates_and_lists_closed_tool_allowlist() -> None:
    caller = live_session("s1", token="tok")
    service = service_for(caller)
    init = await service.handle_rpc(
        caller,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18"},
        },
    )
    assert init is not None
    assert init["result"]["protocolVersion"] == "2025-06-18"
    guidance = init["result"]["instructions"]
    for term in ("notify", "hook", "watch_sessions", "watch_group", "report_result", "receipt"):
        assert term in guidance
    assert "watch_session " not in guidance
    unknown = await service.handle_rpc(
        caller,
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "initialize",
            "params": {"protocolVersion": "1999-01-01"},
        },
    )
    assert unknown is not None
    assert unknown["result"]["protocolVersion"] == "2025-06-18"

    listing = await service.handle_rpc(
        caller, {"jsonrpc": "2.0", "id": 3, "method": "tools/list"}
    )
    assert listing is not None
    names = {tool["name"] for tool in listing["result"]["tools"]}
    # One advertised watch for any number of targets. Cached clients can still call the old one.
    assert names == {
        "list_sessions",
        "get_session",
        "read_transcript",
        "search_history",
        "provenance",
        "verified_status",
        "prior_resolutions",
        "dead_ends",
        "doc_debt",
        "scan_timeline",
        "scan_search",
        "blast_radius",
        "find_definition",
        "find_callers",
        "find_references",
        "code_context",
        "test_gap",
        "memory_sources",
        "read_memory",
        "message_status",
        "project_notes",
        "read_project_note",
        "project_actions",
        "spawn_requests",
        "list_models",
        "notify",
        "revoke_message",
        "request_spawn",
        "request_resume",
        "run_action",
        "interrupt",
        "end_session",
        "set_session_group",
        "worktree_context",
        "use_worktree",
        "request_land",
        "request_verify",
        "watch_sessions",
        "report_result",
        "agent_channel",
        "read_inbox",
        "await_session",
        # Scheduling: a read over the schedule store, a grant-bounded write that
        # arms or files a schedule, the two that change or stop one, and the one that
        # runs one now without touching its timing.
        "list_schedules",
        "request_schedule",
        "update_schedule",
        "cancel_schedule",
        "run_schedule",
        # What sessions have spent, over every Project unless one is named.
        "usage_report",
    }
    assert names == {tool["name"] for tool in TOOLS}
    by_name = {tool["name"]: tool for tool in listing["result"]["tools"]}
    assert set(READ_TOOL_NAMES) | set(WRITE_TOOL_NAMES) == names
    assert all(by_name[name]["annotations"]["readOnlyHint"] for name in READ_TOOL_NAMES)
    assert all(
        not by_name[name]["annotations"]["readOnlyHint"] for name in WRITE_TOOL_NAMES
    )


@pytest.mark.asyncio
async def test_notifications_get_no_response_and_unknown_methods_error() -> None:
    caller = live_session("s1", token="tok")
    service = service_for(caller)
    silent = await service.handle_rpc(
        caller, {"jsonrpc": "2.0", "method": "notifications/initialized"}
    )
    assert silent is None
    missing = await service.handle_rpc(
        caller, {"jsonrpc": "2.0", "id": 9, "method": "resources/list"}
    )
    assert missing is not None
    assert missing["error"]["code"] == -32601


@pytest.mark.asyncio
async def test_tool_call_wraps_results_and_not_found_is_a_soft_error() -> None:
    caller = live_session("s1", token="tok")
    service = service_for(caller)
    good = await service.handle_rpc(
        caller,
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "list_sessions", "arguments": {}},
        },
    )
    assert good is not None
    payload = json.loads(good["result"]["content"][0]["text"])
    assert payload["sessions"][0]["session_id"] == "s1"
    assert good["result"]["isError"] is False
    stats = service.status()["tools"]["list_sessions"]
    assert stats["calls"] == 1
    assert stats["response_bytes"] == len(
        good["result"]["content"][0]["text"].encode("utf-8")
    )
    assert stats["truncated_results"] == 0

    miss = await service.handle_rpc(
        caller,
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "get_session", "arguments": {"session_id": "nope"}},
        },
    )
    assert miss is not None
    assert miss["result"]["isError"] is True
    assert "no such session" in miss["result"]["content"][0]["text"]


# ------------------------------------------------------ spawn/registration


def test_session_meta_mirrors_the_mcp_token_for_adoption() -> None:
    from swe_mux.session import Session, SessionManager

    session = cast(Any, SimpleNamespace(
        record=SimpleNamespace(snapshot=lambda: {"id": "s1"}),
        hook_secret="hs",
        mcp_token="mcp-tok",
        transcript_path=None,
        transcript_provisional=False,
        agent_lifecycle_id=None,
    ))
    meta = SessionManager._session_meta(session)
    assert meta["mcp_token"] == "mcp-tok"
    # And a Session constructed without one holds the never-authenticates value.
    assert Session.__init__.__kwdefaults__["mcp_token"] is None


def test_claude_adapter_registers_the_mux_mcp_server(tmp_path: Path) -> None:
    from swe_mux.adapters.base import SpawnOptions
    from swe_mux.adapters.claude import ClaudeAdapter

    adapter = ClaudeAdapter(
        "claude.exe", tmp_path, [], mcp_url="http://127.0.0.1:8765/mcp"
    )
    spec = adapter.spawn_spec("sid-1", SpawnOptions(tmp_path, None, [], "sid-1"))
    argv = list(spec.argv)
    assert "--mcp-config" in argv
    config_path = Path(argv[argv.index("--mcp-config") + 1])
    payload = json.loads(config_path.read_text(encoding="utf-8"))
    server = payload["mcpServers"]["mux"]
    assert server["type"] == "http"
    assert server["url"] == "http://127.0.0.1:8765/mcp"
    # The token is per-session env expansion, never a literal in a shared file.
    assert server["headers"]["Authorization"] == "Bearer ${MUX_MCP_TOKEN}"
    settings_path = Path(argv[argv.index("--settings") + 1])
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    # Reads are pre-allowed and writes are not, across both families. The
    # configurator reads are in here even though almost no session can call them:
    # a permission rule only decides whether the CLI *prompts*, and the daemon
    # still refuses a caller that is not a configurator, so pre-allowing them
    # grants nothing. The configurator write stays out for the same reason every
    # other write does.
    assert settings["permissions"]["allow"] == [
        f"mcp__mux__{name}"
        for name in (*READ_TOOL_NAMES, *CONFIGURATOR_READ_TOOL_NAMES)
    ]
    assert not any(
        f"mcp__mux__{name}" in settings["permissions"]["allow"]
        for name in (*WRITE_TOOL_NAMES, *CONFIGURATOR_WRITE_TOOL_NAMES)
    )


def test_codex_adapter_registers_streamable_http_with_env_bearer() -> None:
    from swe_mux.adapters.base import SpawnOptions
    from swe_mux.adapters.codex import CodexAdapter

    adapter = CodexAdapter("codex.exe", mcp_url="http://127.0.0.1:8765/mcp")
    spec = adapter.spawn_spec("sid-1", SpawnOptions(Path("."), None, [], "sid-1"))
    argv = list(spec.argv)
    assert 'mcp_servers.mux.url="http://127.0.0.1:8765/mcp"' in argv
    assert 'mcp_servers.mux.bearer_token_env_var="MUX_MCP_TOKEN"' in argv
    # No secret material on argv.
    assert not any("tok" in arg.casefold() and "token_env" not in arg for arg in argv)


def test_shims_register_mcp_only_when_the_session_holds_a_token(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from swe_mux.agent_launcher import _claude, _codex, _omp

    monkeypatch.setenv("MUX_CLAUDE_MCP_CONFIG", "C:/data/claude-mcp.json")
    monkeypatch.setenv("MUX_MCP_URL", "http://127.0.0.1:8765/mcp")
    monkeypatch.delenv("MUX_MCP_TOKEN", raising=False)
    monkeypatch.setenv("MUX_CLAUDE_ARGS", "[]")
    monkeypatch.setenv("MUX_CODEX_ARGS", "[]")
    monkeypatch.setenv("MUX_OMP_ARGS", "[]")
    monkeypatch.setenv("MUX_OMP_EXTENSION_ROOT", str(tmp_path / "omp-extensions"))
    monkeypatch.setenv("MUX_SESSION_ID", "mux-session")

    _, claude_args, _ = _claude([])
    assert "--mcp-config" not in claude_args
    _, codex_args, _ = _codex([])
    assert not any("mcp_servers" in arg for arg in codex_args)
    _, omp_args, _ = _omp([])
    omp_extension = Path(omp_args[omp_args.index("--extension") + 1])
    assert not (omp_extension / ".mcp.json").exists()

    monkeypatch.setenv("MUX_MCP_TOKEN", "tok")
    _, claude_args, _ = _claude([])
    assert claude_args[claude_args.index("--mcp-config") + 1] == "C:/data/claude-mcp.json"
    _, codex_args, _ = _codex([])
    assert any("mcp_servers.mux.url" in arg for arg in codex_args)
    _, omp_args, _ = _omp([])
    omp_extension = Path(omp_args[omp_args.index("--extension") + 1])
    server = json.loads((omp_extension / ".mcp.json").read_text(encoding="utf-8"))[
        "mcpServers"
    ]["mux"]
    assert server["headers"]["Authorization"] == "Bearer tok"


# ------------------------------------------------------------ land requests


class LandStub:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def request(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {"state": "queued", "id": "lnd_1", "branch": "worktree-alpha"}


def _land_service(session: Any, land: Any = None) -> McpService:
    project = SimpleNamespace(id="p1", name="repo", root="D:/repo")
    return McpService(
        manager_for(session),
        HistoryStub(),
        projects=SimpleNamespace(projects={"p1": project}),
        land_queue=land,
    )


@pytest.fixture
def selected_land_worktree(monkeypatch: pytest.MonkeyPatch) -> None:
    async def selected(*_args: Any, **_kwargs: Any) -> ResolvedLandWorktree:
        return ResolvedLandWorktree("D:/worktrees/alpha", "worktree-alpha", "live_cwd")

    monkeypatch.setattr(mcp_module.agent_worktree_context, "resolve_land_worktree", selected)


async def test_worktree_context_is_read_only_and_use_worktree_owns_the_path_argument(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, str | None]] = []

    async def read_context(_caller: Any, root: str, _sessions: Any) -> dict[str, Any]:
        seen.append(("read", root))
        return {"source": "primary_cwd", "landable": False}

    async def bind(
        _caller: Any, root: str, requested: str | None, _sessions: Any
    ) -> dict[str, Any]:
        seen.append((root, requested))
        return {"source": "bound", "landable": True, "worktree_root": requested}

    monkeypatch.setattr(mcp_module.agent_worktree_context, "worktree_context", read_context)
    monkeypatch.setattr(mcp_module.agent_worktree_context, "use_worktree", bind)
    caller = live_session("s1")
    service = _land_service(caller, LandStub())

    status = await service.dispatch_tool(caller, "worktree_context", {})
    selected = await service.dispatch_tool(
        caller, "use_worktree", {"worktree_root": "D:/worktrees/alpha"}
    )
    cleared = await service.dispatch_tool(caller, "use_worktree", {})

    assert status["source"] == "primary_cwd"
    assert selected["worktree_root"] == "D:/worktrees/alpha"
    assert cleared["worktree_root"] is None
    assert seen == [
        ("read", "D:/repo"),
        ("D:/repo", "D:/worktrees/alpha"),
        ("D:/repo", None),
    ]
    assert service.writes == 2


async def test_worktree_selection_refusal_reaches_the_agent_typed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def refused(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise WorktreeContextRefusal("worktree_in_use", "owned by session other")

    monkeypatch.setattr(mcp_module.agent_worktree_context, "use_worktree", refused)
    caller = live_session("s1")
    with pytest.raises(QueueError) as caught:
        await _land_service(caller, LandStub()).dispatch_tool(
            caller, "use_worktree", {"worktree_root": "D:/worktrees/alpha"}
        )
    assert caught.value.code == "worktree_in_use"
    assert caught.value.status == 409


async def test_land_resolution_refusal_is_more_actionable_than_already_landed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def refused(*_args: Any, **_kwargs: Any) -> ResolvedLandWorktree:
        raise WorktreeContextRefusal(
            "worktree_context_required", "call use_worktree before requesting a land"
        )

    monkeypatch.setattr(mcp_module.agent_worktree_context, "resolve_land_worktree", refused)
    caller = live_session("s1")
    with pytest.raises(QueueError) as caught:
        await _land_service(caller, LandStub()).dispatch_tool(caller, "request_land", {})
    assert caught.value.code == "worktree_context_required"
    assert "use_worktree" in str(caught.value)


async def test_request_land_reads_the_resolved_targetless_worktree(
    selected_land_worktree: None,
) -> None:
    """There is no target argument, so there is nothing here to forge.

    The resolver prefers the caller's live linked-worktree cwd and otherwise uses
    only the separately validated run-bound selection. The dangerous tool itself
    still accepts no checkout argument.
    """
    land = LandStub()
    caller = live_session("s1")
    caller.record.git_cwd = "D:/worktrees/alpha"
    result = await _land_service(caller, land).dispatch_tool(
        caller, "request_land", {"reason": "ready"}
    )
    assert result["state"] == "queued"
    assert land.calls[0]["worktree_root"] == "D:/worktrees/alpha"
    assert land.calls[0]["origin"] == "agent"
    assert land.calls[0]["origin_session_id"] == "s1"
    assert land.calls[0]["project_root"] == "D:/repo"
    assert land.calls[0]["kind"] == "land"
    # A land is silent when it works unless the caller says otherwise, and the absence
    # of the key means the same thing as `false`.
    assert land.calls[0]["report_success"] is False


async def test_request_land_can_ask_to_be_told_it_landed(
    selected_land_worktree: None,
) -> None:
    """The one outcome the queue never reported, opt-in at the request.

    A land announces itself by the trunk moving, which the session that asked is by
    definition not watching - it is waiting. Silence stays the default, because a fleet
    landing six branches would otherwise interrupt six agents that have moved on, and
    only the requester knows whether it has work gated on the land.

    It is a flag on `request_land` rather than a second tool - unlike `request_verify`,
    which is separate so the dangerous call is never the default spelling of the safe
    one - because this asks for the *same* act and changes only who hears about it.
    """
    land = LandStub()
    caller = live_session("s1")
    caller.record.git_cwd = "D:/worktrees/alpha"
    await _land_service(caller, land).dispatch_tool(
        caller, "request_land", {"report_success": True}
    )
    assert land.calls[0]["report_success"] is True
    # `swemux agent call request_land report_success=false` sends text; declining
    # the report must not turn it on.
    await _land_service(caller, land).dispatch_tool(
        caller, "request_land", {"report_success": "false"}
    )
    assert land.calls[1]["report_success"] is False

    schema = next(item for item in TOOLS if item["name"] == "request_land")["inputSchema"]
    assert schema["properties"]["report_success"]["type"] == "boolean"
    # Not offered on the verify tool, whose pass already reports: `additionalProperties`
    # refuses the key there rather than accepting a no-op.
    verify = next(item for item in TOOLS if item["name"] == "request_verify")["inputSchema"]
    assert "report_success" not in verify["properties"]
    assert verify["additionalProperties"] is False


async def test_request_verify_is_the_same_scoping_asking_for_a_different_act(
    selected_land_worktree: None,
) -> None:
    """A separate tool, so the dangerous call is never the default spelling of the safe one.

    It inherits `request_land`'s targetless resolution unchanged and differs in
    exactly one field.
    """
    land = LandStub()
    caller = live_session("s1")
    caller.record.git_cwd = "D:/worktrees/alpha"
    await _land_service(caller, land).dispatch_tool(
        caller, "request_verify", {"reason": "ready for the gate"}
    )
    assert land.calls[0]["kind"] == "verify"
    assert land.calls[0]["worktree_root"] == "D:/worktrees/alpha"
    assert land.calls[0]["origin"] == "agent"
    # No argument of any spelling can name another checkout on either dangerous call.
    for tool in ("request_land", "request_verify"):
        schema = next(item for item in TOOLS if item["name"] == tool)["inputSchema"]
        assert "target" not in schema["properties"]
        assert "worktree_root" not in schema["properties"]
        assert schema["additionalProperties"] is False
    selection_schema = next(item for item in TOOLS if item["name"] == "use_worktree")[
        "inputSchema"
    ]
    assert "worktree_root" in selection_schema["properties"]


async def test_request_verify_without_the_service_is_unavailable() -> None:
    caller = live_session("s1")
    caller.record.git_cwd = "D:/worktrees/alpha"
    with pytest.raises(QueueError) as caught:
        await _land_service(caller, None).dispatch_tool(caller, "request_verify", {})
    assert caught.value.code == "unavailable"


async def test_request_land_without_the_service_is_unavailable_not_a_partial_write() -> None:
    caller = live_session("s1")
    caller.record.git_cwd = "D:/worktrees/alpha"
    with pytest.raises(QueueError) as caught:
        await _land_service(caller, None).dispatch_tool(caller, "request_land", {})
    assert caught.value.code == "unavailable"


class RefusingLandStub:
    """A service that refuses, the way the real one does for an ordinary reason."""

    def __init__(self, code: str = "nothing_to_land") -> None:
        self.code = code

    async def request(self, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        raise LandRefusal(self.code, "worktree-alpha is already on the trunk")


@pytest.mark.parametrize("tool", ["request_land", "request_verify"])
async def test_a_land_service_refusal_reaches_the_agent_typed(
    tool: str, selected_land_worktree: None
) -> None:
    """A refusal is an answer, so it must not arrive as an internal error.

    The service refuses for reasons an agent can act on - the branch is already on
    the trunk, another request holds it, a precondition failed. Both HTTP routes
    translate those to a typed 409; this path did not, so the live wire answered
    `500 internal server error` and the agent learned nothing (found by the first
    ever execution of the land wire canary, ROADMAP_V2 W2.5.1).
    """
    caller = live_session("s1")
    caller.record.git_cwd = "D:/worktrees/alpha"
    with pytest.raises(QueueError) as caught:
        await _land_service(caller, RefusingLandStub()).dispatch_tool(caller, tool, {})
    assert caught.value.code == "nothing_to_land"
    assert caught.value.status == 409
    assert "already on the trunk" in str(caught.value)


async def test_request_land_from_an_unregistered_project_refuses() -> None:
    land = LandStub()
    caller = live_session("s1", project_id="other")
    caller.record.git_cwd = "D:/worktrees/alpha"
    with pytest.raises(QueueError) as caught:
        await _land_service(caller, land).dispatch_tool(caller, "request_land", {})
    assert caught.value.code == "no_project"
    assert land.calls == []


# ------------------------------------------------------------ session watches


class WatchStub:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def watch(self, caller: Any, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"caller": caller.record.id, **kwargs})
        return {"status": "watching", "watch_id": "watch_1"}


def _watch_service(session: Any, watch: Any = None) -> McpService:
    return McpService(
        manager_for(session),
        HistoryStub(),
        projects=SimpleNamespace(
            projects={"p1": SimpleNamespace(id="p1", name="repo", root="D:/repo")}
        ),
        session_watch=watch,
    )


async def test_watch_session_is_a_thin_caller_over_the_daemon_service() -> None:
    """MCP is transport: every bound lives in the service, not in the tool."""
    watch = WatchStub()
    caller = live_session("s1")
    response = await _watch_service(caller, watch).handle_rpc(
        caller, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "watch_session", "arguments": {"target": "worker", "timeout_minutes": 45},
        }},
    )
    assert response is not None and not response["result"]["isError"]
    result = json.loads(response["result"]["content"][0]["text"])
    assert result["status"] == "watching"
    assert watch.calls == [
        {"caller": "s1", "target": "worker", "timeout_minutes": 45, "project": ""}
    ]


async def test_watch_session_without_the_service_is_unavailable_not_a_silent_no_op() -> None:
    """A watch that was never armed is the exact silence the tool exists to remove."""
    caller = live_session("s1")
    with pytest.raises(QueueError) as caught:
        await _watch_service(caller, None).dispatch_tool(
            caller, "watch_session", {"target": "worker"}
        )
    assert caught.value.code == "unavailable"


def test_only_plural_watch_is_advertised_and_auto_allowed_as_a_read() -> None:
    tools = {tool["name"]: tool for tool in TOOLS}
    assert "watch_session" not in tools
    assert "watch_sessions" in READ_TOOL_NAMES
    assert "watch_sessions" not in WRITE_TOOL_NAMES
    watch = tools["watch_sessions"]
    assert watch["annotations"]["readOnlyHint"] is True
    assert watch["annotations"]["idempotentHint"] is True
    assert "mcp__mux__watch_sessions" in claude_read_permissions()
    assert "mcp__mux__watch_session" not in claude_read_permissions()
    assert "watch_sessions" in tools["await_session"]["description"]
    assert "hook" in tools["notify"]["description"]
    assert "receipt" in tools["read_inbox"]["description"]
    batch = tools["request_spawn"]["inputSchema"]["properties"]["watch_group"]
    assert batch["required"] == ["name", "size"]
    assert batch["properties"]["size"]["maximum"] == 32


# ------------------------------------------------------------ model selection


@pytest.mark.asyncio
async def test_a_session_reports_the_model_it_was_launched_on_and_whether_it_took() -> None:
    """Two facts, not one: what the launch asked for and what the harness reports.

    They are separate because they genuinely disagree - two harnesses fuzzy-match
    the launch value and a third does not validate it at all - so a single `model`
    field could never answer "did the flag take", which is the question an agent
    that chose a model has.
    """
    caller = live_session("s1", token="tok")
    caller.record.model_requested = "opus"
    caller.record.provider = "anthropic"
    caller.record.model = "claude-sonnet-5"
    service = service_for(caller)
    detail = await service.get_session(caller, {"session_id": "s1"})
    assert detail["model_requested"] == "opus"
    assert detail["model_status"] == "divergent"
    listed = await service.list_sessions(caller, {})
    assert listed["sessions"][0]["model_status"] == "divergent"


@pytest.mark.asyncio
async def test_a_session_that_chose_no_model_carries_no_verdict_about_one() -> None:
    """Absent, not null.

    A caller that never asked for a model has no question to answer here, and two
    empty fields on every row of a fleet listing would read as a reading that
    failed rather than as a question nobody asked.
    """
    caller = live_session("s1", token="tok")
    service = service_for(caller)
    detail = await service.get_session(caller, {"session_id": "s1"})
    assert "model_requested" not in detail
    assert "model_status" not in detail
    listed = await service.list_sessions(caller, {})
    assert "model_status" not in listed["sessions"][0]


@pytest.mark.asyncio
async def test_list_models_asks_the_harness_and_says_what_it_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An agent choosing a model cannot know what this host is authenticated for.

    The answer carries the command and the accepted vocabulary alongside the list,
    so a thin result is a diagnosis rather than a shrug, and it says in the same
    breath that the list is advisory - a model missing from it still spawns.
    """
    from swe_mux import model_catalog

    async def fake_catalog(harness: str, **_kwargs: Any) -> Any:
        return model_catalog.CatalogResult(
            harness=harness,
            command="opencode models",
            models=("anthropic/claude-sonnet-4-5", "openai/gpt-5.4"),
            exit_code=0,
        )

    monkeypatch.setattr(model_catalog, "catalog_for", fake_catalog)
    caller = live_session("s1", token="tok", backend="opencode")
    service = service_for(caller)
    result = await service.dispatch_tool(caller, "list_models", {})
    assert result["backend"] == "opencode"
    assert result["models"] == ["anthropic/claude-sonnet-4-5", "openai/gpt-5.4"]
    assert result["command"] == "opencode models"
    assert "provider-qualified" in result["accepts"]
    assert "advisory" in result["note"].lower()
    narrowed = await service.dispatch_tool(caller, "list_models", {"query": "CLAUDE"})
    assert narrowed["models"] == ["anthropic/claude-sonnet-4-5"]
    assert narrowed["total"] == 1 and narrowed["truncated"] is False


@pytest.mark.asyncio
async def test_list_models_refuses_a_backend_that_is_not_an_agent() -> None:
    """A shell pane has no models, and "none" would read as an empty account
    rather than as the wrong question having been asked."""
    caller = live_session("s1", token="tok", backend="shell")
    service = service_for(caller)
    with pytest.raises(QueueError) as caught:
        await service.dispatch_tool(caller, "list_models", {})
    assert caught.value.code == "invalid_backend"


@pytest.mark.asyncio
async def test_request_spawn_hands_its_model_to_the_service_that_owns_the_bounds() -> None:
    """MCP is transport. The model has to reach the service or it is not a feature.

    This is the seam the plumbing failed at: `model` accepted on the wire and
    dropped between the tool and the spawn would give an agent that asked for opus
    an ordinary session and a success.
    """
    calls: list[dict[str, Any]] = []

    class ControlStub:
        async def spawn(self, _caller: Any, **kwargs: Any) -> dict[str, Any]:
            calls.append(kwargs)
            return {"status": "spawned", "session_id": "new-1"}

    caller = live_session("s1", token="tok")
    service = service_for(caller)
    service.session_control = ControlStub()
    await service.dispatch_tool(
        caller, "request_spawn", {"prompt": "go", "backend": "claude", "model": "opus"}
    )
    assert calls[0]["model"] == "opus"


class _Continuing:
    """Session control as the two tools that continue a conversation see it."""

    def __init__(self, status: str = "spawned") -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._status = status

    async def spawn(self, _caller: Any, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("spawn", kwargs))
        return {"status": self._status, "session_id": "new-1"}

    async def resume(self, _caller: Any, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("resume", kwargs))
        return {"status": self._status, "session_id": "new-1"}


@pytest.mark.asyncio
async def test_a_branch_reaches_the_service_with_its_conversation_and_its_cut() -> None:
    caller = live_session("s1", token="tok")
    service = service_for(caller)
    service.session_control = control = _Continuing()
    await service.dispatch_tool(
        caller,
        "request_spawn",
        {"prompt": "go", "branch_from": " self ", "from_message_id": "m7", "mode": "before"},
    )
    name, sent = control.calls[0]
    assert name == "spawn"
    assert (sent["branch_from"], sent["from_message_id"], sent["mode"]) == ("self", "m7", "before")
    with pytest.raises(ValueError, match="mode must be"):
        await service.dispatch_tool(
            caller, "request_spawn", {"prompt": "go", "branch_from": "self", "mode": "now"}
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["spawned", "already_open", "drafted"])
async def test_a_resume_reaches_the_service_and_arms_the_watch_it_asked_for(status: str) -> None:
    caller = live_session("s1", token="tok")
    service = service_for(caller)
    service.session_control = control = _Continuing(status)
    watched: list[str] = []

    class Watch:
        async def watch(self, _caller: Any, *, target: str, **_kwargs: Any) -> dict[str, Any]:
            watched.append(target)
            return {"watch_id": "w1"}

    service.session_watch = Watch()
    result = await service.dispatch_tool(
        caller, "request_resume", {"target": "run-9", "prompt": "still true?", "watch": True}
    )
    name, sent = control.calls[0]
    assert name == "resume"
    assert (sent["target"], sent["prompt"]) == ("run-9", "still true?")
    # A draft has no session to watch yet; the approval arms it.
    if status == "drafted":
        assert result["watch_pending"] is True and not watched
    else:
        assert result["watch"] == {"watch_id": "w1"} and watched == ["new-1"]


@pytest.mark.parametrize("name", ["request_spawn", "request_schedule", "update_schedule"])
def test_every_tool_that_takes_a_model_says_an_alias_follows_releases(name: str) -> None:
    """43 schedules sat pinned to one release because no tool said there was a choice."""
    schema = next(item for item in TOOLS if item["name"] == name)["inputSchema"]
    assert release_alias_advice() in schema["properties"]["model"]["description"]


@pytest.mark.asyncio
async def test_list_models_names_the_aliases_of_a_harness_that_publishes_no_list() -> None:
    caller = live_session("s1", token="tok", backend="claude")
    result = await service_for(caller).dispatch_tool(caller, "list_models", {})
    assert result["models"] == []
    assert result["aliases"] == ["fable", "haiku", "opus", "sonnet"]


def test_list_models_is_declared_a_read_and_annotated_as_one() -> None:
    """It runs the harness's own listing command and changes nothing."""
    assert "list_models" in READ_TOOL_NAMES
    assert "list_models" not in WRITE_TOOL_NAMES
    tool = next(item for item in TOOLS if item["name"] == "list_models")
    assert tool["annotations"]["readOnlyHint"] is True
    assert "mcp__mux__list_models" in claude_read_permissions()


# ---------------------------------------------------- coordination surfaces


def test_the_surface_gate_makes_neither_an_enforced_state() -> None:
    """Phase 23 W4: a harness with both capability surfaces off has sessions
    whose tokens authenticate nothing - refused at the endpoint both
    transports share, not in any client."""
    caller = live_session("s1", token="tok")
    service = service_for(caller)
    service.surface_gate = lambda backend: False
    with pytest.raises(McpAuthError, match="switched off"):
        service.resolve_caller("Bearer tok")
    service.surface_gate = lambda backend: True
    assert service.resolve_caller("Bearer tok") is caller


@pytest.mark.asyncio
async def test_a_tool_call_credits_attention_once_per_throttle_window() -> None:
    """An authenticated call is 'somebody is reading the deliveries' evidence,
    throttled so a burst costs one write."""
    caller = live_session("s1", token="tok")
    service = service_for(caller)
    credited: list[str] = []

    async def credit(session_id: str) -> None:
        credited.append(session_id)

    service.attention_credit = credit
    await service.dispatch_tool(caller, "list_sessions", {})
    await service.dispatch_tool(caller, "list_sessions", {})
    assert credited == ["s1"]


@pytest.mark.asyncio
async def test_a_failed_attention_credit_never_fails_the_call() -> None:
    caller = live_session("s1", token="tok")
    service = service_for(caller)

    async def broken(session_id: str) -> None:
        raise RuntimeError("bookkeeping down")

    service.attention_credit = broken
    result = await service.dispatch_tool(caller, "list_sessions", {})
    assert "sessions" in result


@pytest.mark.asyncio
async def test_notify_leaves_an_omitted_delivery_to_the_daemon_default() -> None:
    """Omitting `delivery` is the ordinary call (2026-11-08), and the transport
    passes the absence through rather than choosing: the daemon operation owns
    the install default, so the CLI passthrough and a raw JSON-RPC caller get
    the same one as a schema-reading client."""
    caller = live_session("s1", token="tok")
    messaging = MessagingStub()
    service = service_for(caller, live_session("s2"), messaging=messaging)
    result = await service.notify(caller, {"target": "s2", "body": "hi"})
    assert result["target_session_id"] == "s2"
    assert messaging.calls[0]["delivery"] is None
    # Neither mode needs a reason any more: mid-turn is the default, so asking for
    # it says nothing that needs justifying.
    await service.notify(caller, {"target": "s2", "body": "hi", "delivery": "now"})
    await service.notify(caller, {"target": "s2", "body": "hi", "delivery": "when_idle"})
    assert [call["delivery"] for call in messaging.calls[1:]] == ["now", "when_idle"]


@pytest.mark.asyncio
async def test_notify_refuses_a_delivery_spelling_neither_mode_has() -> None:
    caller = live_session("s1", token="tok")
    messaging = MessagingStub()
    service = service_for(caller, live_session("s2"), messaging=messaging)
    with pytest.raises(ValueError, match="leave it out for the install default"):
        await service.notify(
            caller, {"target": "s2", "body": "hi", "delivery": "soon"}
        )
    assert messaging.calls == []


def test_notify_schema_makes_delivery_optional_and_says_what_omitting_it_does() -> None:
    from swe_mux.mcp import TOOLS

    notify = next(tool for tool in TOOLS if tool["name"] == "notify")
    schema = notify["inputSchema"]
    assert schema["required"] == ["target", "body"]
    delivery = schema["properties"]["delivery"]
    assert set(delivery["enum"]) == {"now", "when_idle"}
    assert "Leave it out" in delivery["description"]
    assert "delivery_fallback" in delivery["description"]


class AwaitStub:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def await_settle(self, caller: Any, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"caller": caller.record.id, **kwargs})
        return {"case": "settled", "target_state": "idle"}

    async def watch(self, caller: Any, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"watch": True, "caller": caller.record.id, **kwargs})
        return {"watch_id": "watch_abc", "status": "watching"}


@pytest.mark.asyncio
async def test_await_session_is_a_thin_caller_over_the_watch_service() -> None:
    caller = live_session("s1", token="tok")
    stub = AwaitStub()
    service = service_for(caller)
    service.session_watch = stub
    result = await service.await_session(
        caller, {"target": "worker", "until": ["ended"], "timeout_seconds": 30}
    )
    assert result == {"case": "settled", "target_state": "idle"}
    assert stub.calls[0]["target"] == "worker"
    assert stub.calls[0]["until"] == ["ended"]
    assert stub.calls[0]["timeout_seconds"] == 30


@pytest.mark.asyncio
async def test_await_session_without_the_service_answers_unavailable() -> None:
    caller = live_session("s1", token="tok")
    service = service_for(caller)
    with pytest.raises(QueueError) as caught:
        await service.await_session(caller, {"target": "worker"})
    assert caught.value.code == "unavailable"


class SpawnControlStub:
    def __init__(self, status: str = "spawned") -> None:
        self.status = status
        self.calls: list[dict[str, Any]] = []

    async def spawn(self, _caller: Any, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        if self.status == "spawned":
            return {"status": "spawned", "session_id": "new1", "name": "claude-new1"}
        return {"status": "drafted", "request_id": "req1"}


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [
    {"watch_group": None},
    {"watch_group": "build"},
    {"watch_group": {"name": "build"}},
    {"watch_group": {"name": "bad name", "size": 2}},
    {"watch_group": {"name": "build", "size": 2, "extra": True}},
    *({"watch_group": {"name": "build", "size": n}} for n in (True, 2.5, 0, 33, "3")),
    {"watch_group": {"name": "build", "size": 2}, "watch": "false"},
    {"watch_group": {"name": "build", "size": 2}, "watch_timeout_minutes": 1.5},
])
async def test_invalid_group_is_refused_before_spawn(options: dict[str, Any]) -> None:
    caller = live_session("s1", token="tok")
    control = SpawnControlStub()
    service = service_for(caller)
    service.session_control = control
    with pytest.raises(ValueError, match="watch"):
        await service.request_spawn(caller, {"prompt": "go", **options})
    assert control.calls == []


@pytest.mark.asyncio
async def test_request_spawn_watch_arms_the_same_watch_watch_session_would() -> None:
    caller = live_session("s1", token="tok")
    control = SpawnControlStub()
    watch = AwaitStub()
    service = service_for(caller)
    service.session_control = control
    service.session_watch = watch
    result = await service.request_spawn(
        caller, {"prompt": "do the thing", "watch": True, "watch_timeout_minutes": 45}
    )
    assert result["status"] == "spawned"
    assert result["watch"]["watch_id"] == "watch_abc"
    armed = [call for call in watch.calls if call.get("watch")]
    assert armed[0]["target"] == "new1"
    assert armed[0]["timeout_minutes"] == 45
    # The service was told what was deferred, so a draft can carry it.
    assert control.calls[0]["watch"] is True


@pytest.mark.asyncio
async def test_a_failed_watch_never_fails_the_spawn() -> None:
    caller = live_session("s1", token="tok")
    control = SpawnControlStub()
    service = service_for(caller)
    service.session_control = control
    service.session_watch = None
    result = await service.request_spawn(caller, {"prompt": "go", "watch": True})
    assert result["status"] == "spawned"
    assert "watch_error" in result
    assert "watch" not in result


@pytest.mark.asyncio
async def test_a_drafted_spawn_reports_the_watch_as_pending() -> None:
    caller = live_session("s1", token="tok")
    control = SpawnControlStub(status="drafted")
    service = service_for(caller)
    service.session_control = control
    result = await service.request_spawn(caller, {"prompt": "go", "watch": True})
    assert result["status"] == "drafted"
    assert result["watch_pending"] is True


@pytest.mark.asyncio
async def test_request_spawn_arms_no_watch_unless_asked() -> None:
    """Watching is opt-in: the schema says so, and a spawn that leaves the
    field out arms nothing and tells the spawn path nothing was deferred."""
    from swe_mux.mcp import TOOLS

    schema = next(tool for tool in TOOLS if tool["name"] == "request_spawn")["inputSchema"]
    assert schema["properties"]["watch"]["default"] is False

    caller = live_session("s1", token="tok")
    control = SpawnControlStub()
    watch = AwaitStub()
    service = service_for(caller)
    service.session_control = control
    service.session_watch = watch
    result = await service.request_spawn(caller, {"prompt": "go"})
    assert result["status"] == "spawned"
    assert "watch" not in result
    assert watch.calls == []
    assert control.calls[0]["watch"] is False


@pytest.mark.parametrize(
    ("value", "default", "expected"),
    [
        (None, False, False),
        (None, True, True),
        (True, False, True),
        (False, True, False),
        ("true", False, True),
        (" TRUE ", False, True),
        ("false", True, False),
        ("False", True, False),
    ],
)
def test_tool_flag_reads_booleans_and_the_cli_spellings(
    value: Any, default: bool, expected: bool
) -> None:
    """Every boolean a mux tool takes is read through this one parser, because
    `swemux agent call` sends `key=value` as text and `bool("false")` is true."""
    from swe_mux.mcp_contract import tool_flag

    args = {} if value is None else {"flag": value}
    assert tool_flag(args, "flag", default=default) is expected


@pytest.mark.parametrize("value", ["yes", "", "0", "1", 0, 1, [], {}])
def test_tool_flag_refuses_what_is_not_a_flag(value: Any) -> None:
    from swe_mux.mcp_contract import tool_flag

    with pytest.raises(ValueError, match="flag must be true or false"):
        tool_flag({"flag": value}, "flag")


def test_no_mux_tool_reads_a_boolean_argument_by_truthiness() -> None:
    """A new boolean read with `bool(args.get(...))` reintroduces the
    `"false"`-is-true bug on the CLI transport; this keeps the parser the only
    reading."""
    import re
    from pathlib import Path

    import swe_mux

    root = Path(swe_mux.__file__).parent
    pattern = re.compile(r"bool\(\s*args\.get\(")
    offenders = [
        f"{name}:{number}"
        for name in ("mcp.py", "schedule_authoring.py")
        for number, line in enumerate(
            (root / name).read_text(encoding="utf-8").splitlines(), start=1
        )
        if pattern.search(line)
    ]
    assert offenders == []


@pytest.mark.asyncio
async def test_notify_dry_run_false_as_text_really_sends() -> None:
    """`swemux agent call notify ... dry_run=false` must send, not rehearse."""
    caller = live_session("s1", token="tok")
    service = service_for(caller)
    seen: list[bool] = []

    class MessagingStub:
        async def notify(self, _caller: Any, **kwargs: Any) -> dict[str, Any]:
            seen.append(kwargs["dry_run"])
            return {"state": "pending"}

    async def resolve_target(_caller: Any, target: str, project: str) -> tuple[str, str]:
        return target, project

    service._messaging = MessagingStub  # type: ignore[method-assign,assignment]
    service._notify_target = resolve_target  # type: ignore[method-assign]
    await service.notify(caller, {"target": "s2", "body": "hi", "dry_run": "false"})
    await service.notify(caller, {"target": "s2", "body": "hi", "dry_run": "true"})
    assert seen == [False, True]
    # Only the real send counts as a write.
    assert service.writes == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("value", "armed"), [("false", False), ("False", False), ("true", True), (False, False)]
)
async def test_request_spawn_reads_watch_as_a_flag_not_as_truthiness(
    value: Any, armed: bool
) -> None:
    """`swemux agent call request_spawn watch=false` sends the string "false",
    which `bool()` reads as true; declining a watch must not arm one."""
    caller = live_session("s1", token="tok")
    control = SpawnControlStub()
    watch = AwaitStub()
    service = service_for(caller)
    service.session_control = control
    service.session_watch = watch
    result = await service.request_spawn(caller, {"prompt": "go", "watch": value})
    assert ("watch" in result) is armed
    assert bool(watch.calls) is armed
    assert control.calls[0]["watch"] is armed


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["yes", "", 1, "0"])
async def test_request_spawn_refuses_a_watch_value_that_is_not_a_flag(value: Any) -> None:
    caller = live_session("s1", token="tok")
    control = SpawnControlStub()
    service = service_for(caller)
    service.session_control = control
    with pytest.raises(ValueError, match="watch must be true or false"):
        await service.request_spawn(caller, {"prompt": "go", "watch": value})
    assert control.calls == []


@pytest.mark.asyncio
async def test_request_spawn_refuses_an_unknown_pane_hint() -> None:
    caller = live_session("s1", token="tok")
    service = service_for(caller)
    service.session_control = SpawnControlStub()
    with pytest.raises(ValueError, match="pane must be"):
        await service.request_spawn(caller, {"prompt": "go", "pane": "floating"})
