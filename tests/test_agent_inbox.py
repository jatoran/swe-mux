"""Inbox transports, group fan-in and opt-in project streams."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from swe_mux import app_keys as keys
from swe_mux import hook_client
from swe_mux.event_bus import EventBus
from swe_mux.mcp import McpService
from swe_mux.observation import _claude
from swe_mux.prompt_queue import QueueError
from swe_mux.routes.agent_ingress import hook_ingress
from tests.test_agent_messaging import Harness, live_session
from tests.test_conversation_rollover import ORIGINAL, agent_record, rollover_manager
from tests.test_session_watch import build, make_session

pytestmark = pytest.mark.asyncio


@pytest.fixture
def fleet(tmp_path: Path) -> Iterator[Harness]:
    h = Harness(
        tmp_path,
        live_session("s1"),
        live_session("s2", native_session_id="native"),
        live_session("s3"),
        auto_delivery_enabled=True,
        auto_delivery_stable_seconds=0,
    )
    h.interject_grants[str(h.root)] = "granted"
    try:
        yield h
    finally:
        h.close()


async def send(h: Harness, text: str, **kwargs: Any) -> dict[str, Any]:
    return await h.messaging.notify(h.manager.resolve("s1"), target="s2", body=text, **kwargs)


async def test_parallel_hooks_ignore_an_in_progress_draft_and_claim_once(fleet: Harness) -> None:
    h = fleet
    session = h.manager.resolve("s2")
    session.record.state = "working"
    session.composer = SimpleNamespace(pending=True)
    await h.auto.tick()
    draft = await h.service.enqueue(target_session_id="s2", body="my unfinished prompt")
    sent = await send(h, "use version three")
    await h.service.enqueue(
        target_session_id="s2",
        sender_kind="rule",
        sender_id="session_watch",
        solicited_by="watch_1",
        armed=True,
        body="report 1",
    )
    inbox = h.auto.inbox
    args = {"session_id": "native"}
    for bad in ({"agent_id": "child"}, {"isSidechain": True}, {"session_id": "other"}):
        assert not await inbox.attach(session, "PostToolUse", {**args, **bad})
    assert not await inbox.attach(session, "Stop", args)
    results = await asyncio.gather(
        *(inbox.attach(session, "PostToolBatch", args) for _ in range(5))
    )
    (offer,) = (item for item in results if item)
    context = offer["output"]["hookSpecificOutput"]["additionalContext"]
    assert "use version three" in context and "report 1" in context and "unfinished" not in context
    assert not await inbox.acknowledge(h.manager.resolve("s1"), offer["receipt"])
    assert await inbox.acknowledge(session, offer["receipt"])
    assert not await inbox.acknowledge(session, offer["receipt"])
    assert not await inbox.attach(session, "PostToolUse", args)
    assert (await h.store.pending_head("s2") or {})["id"] == draft["id"]
    assert (await h.store.message(sent["message_id"]) or {})["state"] == "sent"
    assert (await h.store.auto_policy("s2") or {})["sends_used"] == 0
    assert session.composer.pending and not h.writes


async def test_idle_draft_clear_wakes_once_with_a_batch(fleet: Harness) -> None:
    h = fleet
    session = h.manager.resolve("s2")
    session.composer = SimpleNamespace(pending=True)
    await h.auto.tick()
    await h.service.enqueue(target_session_id="s2", body="keep this draft")
    for n in range(10):
        await h.service.enqueue(
            target_session_id="s2",
            body=f"watch {n}",
            armed=True,
            sender_kind="rule",
            solicited_by=f"watch_{n}",
        )
    for _ in range(3):
        assert not await h.auto.tick()
    assert not h.writes
    session.composer.pending = False
    await h.auto.tick()
    assert await h.auto.tick()
    assert len(h.writes) == 2 and h.writes[0][1].count("watch ") == 10
    assert "keep this draft" not in h.writes[0][1]
    assert (await h.store.auto_policy("s2") or {})["sends_used"] == 1
    assert not await h.store.inbox_pending("s2")


async def test_submission_hook_pause_wait_and_reference_identity(fleet: Harness) -> None:
    h = fleet
    s = h.manager.resolve("s2")
    s.record.backend = "codex"
    await h.auto.tick()
    await send(h, "peer text", delivery="when_idle")
    payload = {"session_id": "native", "prompt": "human text"}
    inbox = h.auto.inbox
    assert not await inbox.attach(s, "PostToolUse", payload)
    await h.auto.set_paused(True)
    assert not await inbox.attach(s, "UserPromptSubmit", payload)
    await h.auto.set_paused(False)
    s.record.state = "awaiting"
    s.record.awaiting_reason = "approval"
    assert not await inbox.attach(s, "UserPromptSubmit", payload)
    s.record.state = "working"
    s.record.awaiting_reason = None
    offer = await inbox.attach(s, "UserPromptSubmit", payload)
    assert offer
    text = offer["output"]["hookSpecificOutput"]["additionalContext"]
    assert "peer text" not in text and "read_inbox" in text
    assert payload["prompt"] == "human text" and not h.writes
    assert await inbox.acknowledge(s, offer["receipt"])
    mcp = McpService(h.manager, SimpleNamespace(), h.messaging)
    result = await mcp.dispatch_tool(s, "read_inbox", {"receipt": offer["receipt"]})
    assert "peer text" in result["messages"][0]["body"]
    s.record.agent_run_id = "another"
    with pytest.raises(QueueError):
        await inbox.read(s, offer["receipt"])


async def test_quiet_updates_and_uncertain_delivery_never_wake_again(fleet: Harness) -> None:
    h = fleet
    s = h.manager.resolve("s2")
    await h.auto.tick()
    note = await send(h, "silent", priority="fyi")
    for _ in range(3):
        assert not await h.auto.tick()
    inbox = h.auto.inbox
    assert not await inbox.attach(s, "Stop", {"session_id": "native"})
    offer = await inbox.attach(s, "PostToolUse", {"session_id": "native"})
    assert offer
    inbox.offers[offer["receipt"]].deadline = 0
    await h.auto.tick()
    assert not await inbox.acknowledge(s, offer["receipt"])
    assert (await h.store.message(note["message_id"]) or {})["state"] == "failed"
    assert not h.writes


async def test_urgent_continuations_are_bounded_and_respect_the_composer(fleet: Harness) -> None:
    s = fleet.manager.resolve("s2")
    s.record.state = "working"
    await fleet.auto.tick()
    await send(fleet, "blocker", priority="urgent")
    inbox = fleet.auto.inbox
    args = {"session_id": "native"}
    s.composer = SimpleNamespace(pending=True)
    assert not await inbox.attach(s, "Stop", args)
    s.composer.pending = False
    assert not await inbox.attach(s, "Stop", {**args, "stop_hook_active": True})
    offer = await inbox.attach(s, "Stop", args)
    assert offer and offer["output"]["decision"] == "block"
    assert await inbox.acknowledge(s, offer["receipt"])
    assert (await fleet.store.auto_policy("s2") or {})["sends_used"] == 1


async def test_human_prompt_skips_agent_draft_but_keeps_prompt_order(fleet: Harness) -> None:
    h = fleet
    await h.service.enqueue(target_session_id="s2", sender_kind="agent", body="draft")
    prompts = [await h.service.enqueue(target_session_id="s2", body=x) for x in ("one", "two")]
    with pytest.raises(QueueError, match="earlier pending"):
        await h.service.send_next(prompts[1]["id"], revision=prompts[1]["revision"])
    await h.service.send_all([(m["id"], m["revision"]) for m in prompts])
    assert "draft" not in h.writes[0][1] and "two" in h.writes[0][1]


async def test_ten_workers_one_slot_one_summary() -> None:
    watcher = make_session("owner")
    workers = [make_session(f"w{i}") for i in range(10)]
    service, queue, clock, _ = build(watcher, *workers)
    mcp = McpService(service._sessions, SimpleNamespace(), session_watch=service)
    targets = [s.record.id for s in workers]
    group = await mcp.dispatch_tool(watcher, "watch_sessions", {"targets": targets})
    assert group["until"] == 10 and service.status()["open"] == 1
    duplicate = await service.watch_sessions(watcher, targets)
    assert duplicate["watch_id"] == group["watch_id"]
    for worker in workers:
        assert not queue.messages
        result = await mcp.dispatch_tool(worker, "report_result", {"status": "completed"})
        assert result["matched"] == 1
        clock.advance(50)
        await service.tick()
    (digest,) = queue.messages
    assert digest["body"].count("completed") == 10
    assert digest["armed"] and digest["solicited_by"] == group["watch_id"]
    assert service.status()["open"] == 0


async def test_spawning_ten_fast_workers_uses_one_watch_and_one_deadline() -> None:
    owner = make_session("owner")
    workers = [make_session(f"w{i}", project_id="p2") for i in range(10)]
    service, queue, clock, _ = build(owner, *workers)
    spawn = AsyncMock(side_effect=[
        {"status": "spawned", "session_id": w.record.id} for w in workers
    ])
    mcp = McpService(service._sessions, SimpleNamespace(), session_watch=service,
                     session_control=SimpleNamespace(spawn=spawn))
    batch = {"name": "checks", "size": 10}
    ids, deadlines = set(), set()
    for i, worker in enumerate(workers):
        result = await mcp.dispatch_tool(owner, "request_spawn", {
            "prompt": "check", "watch_group": batch, "group": "sidebar",
            "watch_timeout_minutes": 5 if i == 0 else 30,
        })
        assert spawn.call_args.kwargs["watch"] is True
        assert spawn.call_args.kwargs["group"] == "sidebar"
        view = result["watch"]
        assert view["remaining"] == 9 - i
        assert "targets" not in view and "results" not in view
        ids.add(view["watch_id"])
        deadlines.add(view["expires_at"])
        assert service.status()["open"] == 1 and not queue.messages
        # Each worker finishes before the next spawn.
        assert service.report_result(worker, "completed")["matched"] == 1
        clock.advance(10)
        await service.tick()
    assert len(ids) == len(deadlines) == 1
    assert service.status()["open"] == 0
    (digest,) = queue.messages
    assert digest["body"].count("completed") == 10
    assert "checks" in digest["payload"]["watch_summary"]
    assert "10 completed" in digest["payload"]["watch_summary"]


async def test_spawn_group_retry_conflicts_and_partial_timeout() -> None:
    w, a, b, c = (make_session(key) for key in ("w", "a", "b", "c"))
    service, queue, clock, _ = build(w, a, b, c)
    spawn = AsyncMock()
    mcp = McpService(service._sessions, SimpleNamespace(), session_watch=service,
                     session_control=SimpleNamespace(spawn=spawn))

    async def join(key: str, size: int = 2, name: str = "build") -> dict[str, Any]:
        spawn.return_value = {"status": "spawned", "session_id": key}
        return await mcp.request_spawn(w, {
            "prompt": "build", "watch_group": {"name": name, "size": size},
            "watch_timeout_minutes": 1,
        })

    first = await join("a")
    retry = await join("a")
    assert retry["watch"]["status"] == "already_watching"
    assert retry["watch"]["watch_id"] == first["watch"]["watch_id"]
    assert retry["watch"]["remaining"] == 1
    assert "already_watching" in (await join("a", name="other"))["watch_error"]
    assert "watch_group_size" in (await join("b", size=3))["watch_error"]
    assert (await join("b"))["watch"]["remaining"] == 0
    full = await join("c")
    assert full["status"] == "spawned" and "watch_group_full" in full["watch_error"]
    assert (await join("c", name="partial"))["watch"]["remaining"] == 1
    clock.advance(60)
    assert "watch_group_expired" in (await join("c", name="partial"))["watch_error"]
    await service.tick()
    assert len(queue.messages) == 2
    assert "watch_group_closed" in (await join("b", name="partial"))["watch_error"]
    assert service.status()["open"] == 0
    partial = queue.messages[1]
    assert "1 unfilled" in partial["body"] and "1 unfilled" in partial["payload"]["watch_summary"]


async def test_spawn_group_is_scoped_to_the_requesting_run() -> None:
    owner, a, b = (make_session(key) for key in ("owner", "a", "b"))
    service, queue, _, _ = build(owner, a, b)
    spawn = AsyncMock(side_effect=[{"status": "spawned", "session_id": k} for k in ("a", "b")])
    mcp = McpService(service._sessions, SimpleNamespace(), session_watch=service,
                     session_control=SimpleNamespace(spawn=spawn))
    args = {"prompt": "go", "watch_group": {"name": "test", "size": 2}}
    one = await mcp.request_spawn(owner, args)
    owner.record.agent_run_id = "replaced"
    two = await mcp.request_spawn(owner, args)
    assert two["watch"]["watch_id"] != one["watch"]["watch_id"]
    assert two["watch"]["remaining"] == 1
    await service.tick()
    assert service.status()["open"] == 1 and not queue.messages
    assert service.watches_for(owner.record.id)[0]["targets"] == ["b"]


async def test_worker_can_report_before_first_sweep_and_after_awaiting_alert() -> None:
    w, a, b = make_session("w"), make_session("a", run_id=""), make_session("b")
    service, queue, clock, _ = build(w, a, b)
    await service.watch_sessions(w, ["a", "b"])
    a.record.agent_run_id = "fresh"
    assert service.report_result(a, "completed")["matched"] == 1
    b.record.state = "awaiting"
    await service.tick()
    clock.advance(10)
    assert (await service.tick())[0]["case"] == "attention"
    assert service.report_result(b, "completed")["matched"] == 1
    assert (await service.tick())[0]["case"] == "threshold"
    assert queue.messages[-1]["body"].count("completed") == 2


async def test_watch_early_alert_and_timeout() -> None:
    watcher, a, b = (make_session(key) for key in ("w", "a", "b"))
    service, queue, clock, _ = build(watcher, a, b)
    await service.watch_sessions(watcher, ["a", "b"], timeout_minutes=1)
    service.report_result(a, "blocked")
    assert (await service.tick())[0]["case"] == "attention"
    assert not await service.tick()
    service.report_result(a, "completed")
    assert not await service.tick()
    clock.advance(60)
    assert (await service.tick())[0]["case"] == "timeout"
    assert "outstanding" in queue.messages[1]["body"]
    assert len({m["correlation_id"] for m in queue.messages}) == 2


@pytest.mark.parametrize("until", ["any", 1])
async def test_group_limit_and_rollover(until: Any) -> None:
    w, a, b = (make_session(key) for key in ("w", "a", "b"))
    service, queue, _, _ = build(w, a, b)
    for bad in (0, True, 3, "typo"):
        with pytest.raises(QueueError):
            await service.watch_sessions(w, ["a", "b"], bad)
    await service.watch_sessions(w, ["a", "b"], until)
    a.record.agent_run_id = "new"
    assert service.report_result(a, "completed")["matched"] == 0
    assert (await service.tick())[0]["case"] == "threshold"
    assert "replaced" in queue.messages[0]["body"]
    await service.watch_sessions(w, ["a", "b"])
    w.record.agent_run_id = "other"
    assert not await service.tick() and len(queue.messages) == 1


async def test_channel_is_opt_in_ordered_and_run_bound(fleet: Harness) -> None:
    h = fleet
    await h.auto.tick()
    mcp = McpService(h.manager, SimpleNamespace(), h.messaging)

    async def call(sid: str, action: str, **args: Any) -> Any:
        return await mcp.dispatch_tool(
            h.manager.resolve(sid), "agent_channel", {"action": action, "channel": "api", **args}
        )

    await call("s1", "join")
    await call("s2", "join")
    with pytest.raises(QueueError):
        await call("s3", "read")
    await call("s3", "join", mode="quiet")
    post = await call("s1", "post", body="check API", mentions=["s2", "s3"])
    assert post["notifications"] == {"s2": "armed"}
    await call("s1", "post", body="second", reply_to=post["post_id"])
    page = await call("s2", "read")
    assert [m["body"] for m in page["messages"]] == ["check API", "second"]
    assert page["messages"][1]["reply_to"] == post["post_id"]
    assert not (await call("s2", "read"))["messages"]
    assert len((await call("s3", "read"))["messages"]) == 2
    await call("s3", "leave")
    h.manager.resolve("s2").record.agent_run_id = "different"
    with pytest.raises(QueueError):
        await call("s2", "read")


@pytest.mark.parametrize(
    "backend,event", [("claude", "PostToolBatch"), ("codex", "UserPromptSubmit")]
)
async def test_real_helper_round_trip(fleet: Harness, backend: str, event: str) -> None:
    record = agent_record(backend=backend)
    record.state = "working"
    manager, session = rollover_manager(record)
    manager.events = EventBus()
    manager.maybe_heal_from_own_conversation_hook = AsyncMock(return_value=False)
    manager.note_hook_cwd = lambda *_: None
    manager.note_hook_transcript_path = lambda *_: None
    fleet.manager.sessions[record.id] = session
    await fleet.auto.tick()
    message = await fleet.service.enqueue(
        target_session_id=record.id,
        sender_kind="agent",
        sender_id="s1",
        body="test message",
        armed=True,
        constraints={"delivery": "now"},
    )
    app = web.Application()
    app[keys.SESSIONS] = manager
    app[keys.EVENTS] = manager.events
    app[keys.AUTO_DELIVERY] = fleet.auto
    app[keys.AUTOMATION] = SimpleNamespace(note_native_hook=lambda _: None)
    app[keys.HOOK_INGRESS_WINDOWS] = {}
    app.router.add_post("/api/hooks/{sid}", hook_ingress)
    async with TestClient(TestServer(app)) as client:
        path = f"/api/hooks/{record.id}"
        payload = {"session_id": ORIGINAL, "hook_event_name": event, "prompt": "hello"}
        # A helper that discards replies, including a replay from disk, cannot drain.
        response = await client.post(
            path,
            json={"event": event, "payload": payload},
            headers={"X-Mux-Hook-Secret": "secret"},
        )
        assert await response.json() == {"ok": True}
        helper = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "swe_mux.hook_client",
            event,
            env={
                **os.environ,
                "MUX_HOOK_URL": str(client.make_url(path)),
                "MUX_HOOK_SECRET": "secret",
                "MUX_HOOK_SPOOL": "",
            },
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await helper.communicate(json.dumps(payload).encode())
        assert helper.returncode == 0 and out, err.decode()
        output = json.loads(out)["hookSpecificOutput"]
        assert output["hookEventName"] == event
        assert ("read_inbox" if backend == "codex" else "test message") in output[
            "additionalContext"
        ]
        assert (await fleet.store.message(message["id"]) or {})["state"] == "sent"
        assert not fleet.writes and not fleet.auto.inbox.offers


async def test_root_transcript_confirms_hook_arrival(fleet: Harness) -> None:
    s = fleet.manager.resolve("s2")
    s.record.state = "working"
    await fleet.auto.tick()
    note = await send(fleet, "watch the schema")
    inbox = fleet.auto.inbox
    offer = await inbox.attach(s, "PostToolUse", {"session_id": "native"})
    assert offer and await inbox.acknowledge(s, offer["receipt"])
    content = offer["output"]["hookSpecificOutput"]["additionalContext"]
    bus = EventBus()
    queue = bus.subscribe(name="test-inbox")
    try:
        await _claude(
            s,
            {
                "type": "attachment",
                "attachment": {
                    "type": "hook_additional_context",
                    "content": [content],
                },
            },
            bus,
        )
        observed = queue.get_nowait()
        assert observed.type == "inbox_context_observed"
        assert observed.payload["receipt"] == offer["receipt"]
        rows = await fleet.store.inbox_receipt(
            observed.session_id,
            observed.payload["run"],
            observed.payload["receipt"],
        )
        assert [m["id"] for m in rows] == [note["message_id"]]
    finally:
        bus.unsubscribe(queue)


async def test_hook_helper_prints_only_context_and_acknowledges(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    acks = []
    monkeypatch.setattr(hook_client, "_post_once", lambda *args: acks.append(args))
    detail = {"hookEventName": "PostToolBatch", "additionalContext": "notice"}
    raw = json.dumps(
        {
            "inbox": {
                "receipt": "key",
                "output": {
                    "hookSpecificOutput": {**detail, "decision": "allow"},
                    "systemMessage": "Mux",
                },
            }
        }
    ).encode()
    hook_client._print_inbox("url", "secret", raw)
    assert json.loads(capsys.readouterr().out)["hookSpecificOutput"] == detail
    assert json.loads(acks[0][2]) == {"event": "InboxAck", "receipt": "key"}
