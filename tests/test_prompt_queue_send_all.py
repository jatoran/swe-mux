"""Sending a whole queue as one prompt.

What these pin: one press is one paste and one submit, so the target runs one turn over
everything; the messages sent are exactly the ones the caller saw, in that order, and
nothing is stepped over; it is all or nothing, with a refusal putting every message back
as it was; and each message keeps its own row and its own audit row.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from swe_mux import app_keys as keys
from swe_mux.prompt_queue import (
    BATCH_SEPARATOR,
    MAX_BODY_CHARS,
    SUBMIT_SEQUENCE,
    QueueError,
    combined_body,
    delivery_payload,
    leading_command,
)
from tests.test_prompt_queue import Harness, live_session


@pytest.fixture
def harness(tmp_path: Path) -> Any:
    built = Harness(tmp_path, live_session("s1"), live_session("s2"), takes_submit_on=1)
    yield built
    built.store.close()


async def _stage(harness: Harness, *bodies: str, **kw: Any) -> list[tuple[str, int]]:
    items = []
    for body in bodies:
        message = await harness.service.enqueue(target_session_id="s1", body=body, **kw)
        items.append((str(message["id"]), int(message["revision"])))
    return items


async def _states(harness: Harness) -> list[str]:
    view = await harness.service.target_view("s1")
    return [str(item["state"]) for item in view["messages"]]


# ---------------------------------------------------------------- the one prompt


@pytest.mark.asyncio
async def test_every_message_goes_in_one_paste_and_one_submit(harness: Harness) -> None:
    items = await _stage(harness, "first", "second\nwith a line", "third")
    result = await harness.service.send_all(items)
    assert result["status"] == "sent"
    text = "first\n\n---\n\nsecond\nwith a line\n\n---\n\nthird"
    assert harness.writes == [
        ("s1", delivery_payload(text, "claude")),
        ("s1", SUBMIT_SEQUENCE),
    ]
    assert [item["body"] for item in result["messages"]] == [
        "first",
        "second\nwith a line",
        "third",
    ]
    assert await _states(harness) == ["sent", "sent", "sent"]


@pytest.mark.asyncio
async def test_each_message_keeps_its_own_audit_row_under_one_batch(harness: Harness) -> None:
    items = await _stage(harness, "alpha-body", "beta-body")
    result = await harness.service.send_all(items)
    rows = [(await harness.store.deliveries(message_id))[0] for message_id, _ in items]
    assert {row["batch_id"] for row in rows} == {result["batch_id"]}
    assert result["batch_id"]
    assert {row["outcome"] for row in rows} == {"sent"}
    # One write, so each row states that write's size rather than a share of it.
    assert {row["bytes"] for row in rows} == {result["bytes"]}
    assert "alpha-body" not in str(rows)
    delivered = [
        payload for name, payload in harness.events.emitted if name == "queue_delivery"
    ]
    assert [payload["message_id"] for payload in delivered] == [item[0] for item in items]
    assert {payload["batch_size"] for payload in delivered} == {2}
    assert "alpha-body" not in str(harness.events.emitted)


@pytest.mark.asyncio
async def test_a_single_send_belongs_to_no_batch(harness: Harness) -> None:
    ((message_id, revision),) = await _stage(harness, "alone")
    await harness.service.send_next(message_id, revision=revision)
    (row,) = await harness.store.deliveries(message_id)
    assert row["batch_id"] is None


def test_the_separator_never_turns_a_message_into_a_heading() -> None:
    """In Markdown, a rule directly under a line of text makes that line a heading."""
    assert BATCH_SEPARATOR.startswith("\n\n") and BATCH_SEPARATOR.endswith("\n\n")
    assert combined_body(["one\n\n", "\r\n\ntwo"]) == "one\n\n---\n\ntwo"
    # Indentation is content; only whole blank lines at the ends are dropped.
    assert combined_body(["  indented", "x"]).startswith("  indented\n")


# ------------------------------------------------------------- what the caller saw


@pytest.mark.asyncio
async def test_a_message_that_arrived_behind_the_batch_stays_queued(harness: Harness) -> None:
    items = await _stage(harness, "one", "two")
    await _stage(harness, "arrived after the caller looked")
    await harness.service.send_all(items)
    assert await _states(harness) == ["sent", "sent", "draft"]


@pytest.mark.asyncio
async def test_nothing_ahead_of_the_batch_is_stepped_over(harness: Harness) -> None:
    items = await _stage(harness, "ahead", "two", "three")
    with pytest.raises(QueueError) as caught:
        await harness.service.send_all(items[1:])
    assert caught.value.code == "head_of_line_blocked"
    assert caught.value.payload["blocking_message_id"] == items[0][0]
    assert harness.writes == []
    assert await _states(harness) == ["draft", "draft", "draft"]


@pytest.mark.asyncio
async def test_a_reordered_queue_is_refused_rather_than_sent_in_an_unseen_order(
    harness: Harness,
) -> None:
    items = await _stage(harness, "one", "two")
    await harness.service.move(items[1][0], after=None)
    with pytest.raises(QueueError) as caught:
        await harness.service.send_all(items)
    assert caught.value.code == "queue_order_changed"
    assert harness.writes == []


@pytest.mark.asyncio
async def test_one_edited_message_refuses_the_whole_batch(harness: Harness) -> None:
    items = await _stage(harness, "one", "two")
    await harness.service.edit(items[1][0], revision=1, body="two, changed elsewhere")
    with pytest.raises(QueueError) as caught:
        await harness.service.send_all(items)
    assert caught.value.code == "revision_conflict"
    assert caught.value.payload["message_id"] == items[1][0]
    assert harness.writes == []
    # The claim is one transaction: the first message was not left `delivering`.
    assert await _states(harness) == ["draft", "draft"]
    assert await harness.store.deliveries(items[0][0]) == []


@pytest.mark.asyncio
async def test_a_batch_names_different_messages_of_one_queue(harness: Harness) -> None:
    items = await _stage(harness, "one")
    other = await harness.service.enqueue(target_session_id="s2", body="elsewhere")
    for batch in ([], [items[0], items[0]], [items[0], (other["id"], 1)]):
        with pytest.raises(QueueError) as caught:
            await harness.service.send_all(batch)
        assert caught.value.code == "invalid_batch"
        assert caught.value.status == 400
    assert harness.writes == []


# ------------------------------------------------------------------ all or nothing


@pytest.mark.asyncio
async def test_a_protection_blocks_the_head_and_puts_the_rest_back(tmp_path: Path) -> None:
    session = live_session("s1", state="awaiting", awaiting_reason="approval")
    harness = Harness(tmp_path, session)
    harness.readiness.state = "blocked"
    harness.readiness.reasons = ["approval_required"]
    try:
        items = await _stage(harness, "one", "two", armed=True)
        items += await _stage(harness, "three")
        with pytest.raises(QueueError) as caught:
            await harness.service.send_all(items, confirm=True)
        assert caught.value.code == "delivery_protected"
        assert harness.writes == []
        # The refusal is about the target, so only the message whose turn it was wears
        # it. Blocking the rest would disarm them over something they did not cause.
        assert await _states(harness) == ["blocked", "armed", "draft"]
    finally:
        harness.store.close()


@pytest.mark.asyncio
async def test_a_message_put_back_keeps_its_own_earlier_refusal(harness: Harness) -> None:
    items = await _stage(harness, "one", "two")
    harness.readiness.state = "blocked"
    harness.readiness.reasons = ["root_agent_working"]
    with pytest.raises(QueueError):
        await harness.service.send_next(items[0][0], revision=1)
    await harness.service.move(items[0][0], after=items[1][0])
    with pytest.raises(QueueError):
        await harness.service.send_all([items[1], items[0]])
    second = await harness.store.message(items[0][0])
    assert second is not None and second["state"] == "blocked"
    assert second["blocked_reasons"] == ["root_agent_working"]


@pytest.mark.asyncio
async def test_one_confirmation_overrides_for_the_whole_batch(harness: Harness) -> None:
    harness.readiness.state = "blocked"
    harness.readiness.reasons = ["root_agent_working"]
    items = await _stage(harness, "one", "two")
    with pytest.raises(QueueError) as caught:
        await harness.service.send_all(items)
    assert caught.value.code == "delivery_not_safe"
    result = await harness.service.send_all(items, confirm=True)
    assert result["confirmed"] is True
    assert await _states(harness) == ["sent", "sent"]


@pytest.mark.asyncio
async def test_a_scheduled_message_goes_early_only_on_a_confirmed_press(
    harness: Harness,
) -> None:
    items = await _stage(harness, "one")
    items += await _stage(harness, "later", constraints={"not_before": time.time() + 900})
    with pytest.raises(QueueError) as caught:
        await harness.service.send_all(items)
    assert caught.value.code == "delivery_not_due"
    assert await _states(harness) == ["draft", "draft"]
    later = await harness.store.message(items[1][0])
    assert later is not None and later["constraints"]["not_before"] > time.time()
    assert (await harness.service.send_all(items, confirm=True))["status"] == "sent"


@pytest.mark.asyncio
async def test_an_expired_message_is_cancelled_and_the_rest_wait_for_another_press(
    harness: Harness,
) -> None:
    items = await _stage(harness, "one", "stale")
    # Written to the store directly: the service refuses to schedule into the past.
    await harness.store.set_constraints(items[1][0], {"expires_at": time.time() - 5})
    with pytest.raises(QueueError) as caught:
        await harness.service.send_all(items, confirm=True)
    assert caught.value.code == "delivery_expired"
    assert harness.writes == []
    assert await _states(harness) == ["draft", "cancelled"]
    assert (await harness.service.send_all(items[:1], confirm=True))["status"] == "sent"


@pytest.mark.asyncio
async def test_only_messages_of_a_replaced_run_are_stranded(harness: Harness) -> None:
    items = await _stage(harness, "for the old conversation")
    harness.manager.sessions["s1"].record.agent_run_id = "run-2"
    items += await _stage(harness, "for the new one")
    with pytest.raises(QueueError) as caught:
        await harness.service.send_all(items, confirm=True)
    assert caught.value.code == "target_run_replaced"
    assert harness.writes == []
    assert await _states(harness) == ["stranded", "draft"]


@pytest.mark.asyncio
async def test_a_failed_write_fails_every_message_it_carried(tmp_path: Path) -> None:
    harness = Harness(tmp_path, live_session("s1"))

    async def explode(session: Any, data: str, *, condition: Any = None) -> None:
        raise OSError("pty write failed")

    harness.service._write = explode
    try:
        items = await _stage(harness, "one", "two")
        with pytest.raises(QueueError) as caught:
            await harness.service.send_all(items)
        assert caught.value.code == "delivery_failed"
        # Whether any of it landed is unknowable, so none of it may be re-sent silently.
        assert await _states(harness) == ["failed", "failed"]
    finally:
        harness.store.close()


@pytest.mark.asyncio
async def test_a_retried_press_never_delivers_twice(harness: Harness) -> None:
    items = await _stage(harness, "one", "two")
    first = await harness.service.send_all(items, idempotency_key="press-1")
    written = list(harness.writes)
    replay = await harness.service.send_all(items, idempotency_key="press-1")
    assert first["status"] == "sent"
    assert (replay["status"], replay["outcome"]) == ("duplicate", "sent")
    assert harness.writes == written


# ------------------------------------------------------------------- commands


def test_a_command_is_recognised_and_a_path_is_not() -> None:
    assert leading_command("/compact") == "/compact"
    assert leading_command("  /review-pr 12\nthen summarise") == "/review-pr"
    assert leading_command("/plugin:skill do it") == "/plugin:skill"
    for body in ("/home/me/x is broken", "//host/share", "run /compact", "/", "1/2 done"):
        assert leading_command(body) is None, body


@pytest.mark.asyncio
@pytest.mark.parametrize("bodies", [("/clear", "fix the bug"), ("fix the bug", "/compact")])
async def test_a_command_is_refused_in_either_place(
    harness: Harness, bodies: tuple[str, str]
) -> None:
    """In front it would swallow the messages behind it; behind, it would never run."""
    items = await _stage(harness, *bodies, armed=True)
    with pytest.raises(QueueError) as caught:
        await harness.service.send_all(items, confirm=True)
    assert caught.value.code == "command_in_batch"
    assert caught.value.payload["command"] in bodies
    assert harness.writes == []
    assert await _states(harness) == ["armed", "armed"]


@pytest.mark.asyncio
async def test_a_batch_is_bounded_like_a_message(harness: Harness) -> None:
    items = await _stage(harness, "x" * MAX_BODY_CHARS, "one more")
    with pytest.raises(QueueError) as caught:
        await harness.service.send_all(items, confirm=True)
    assert caught.value.code == "batch_too_large"
    assert harness.writes == []
    assert await _states(harness) == ["draft", "draft"]


# ------------------------------------------------------------- what the target sees


@pytest.mark.asyncio
@pytest.mark.parametrize(("human_too", "expected"), [(True, True), (False, False)])
async def test_one_prompt_is_a_persons_if_any_of_it_is(
    harness: Harness, human_too: bool, expected: bool
) -> None:
    items = await _stage(harness, "from a peer", sender_kind="agent", sender_id="s2")
    items += await _stage(
        harness, "another", **({} if human_too else {"sender_kind": "agent", "sender_id": "s3"})
    )
    await harness.service.send_all(items)
    assert harness.manager.sessions["s1"].queue_delivery_mark[1] is expected


@pytest.mark.asyncio
async def test_mid_turn_delivery_needs_every_message_to_have_asked(harness: Harness) -> None:
    harness.readiness.state = "blocked"
    harness.readiness.reasons = ["root_agent_working"]
    harness.readiness.interject_state = "safe"
    asked = await _stage(harness, "now", constraints={"delivery": "now"})
    mixed = asked + await _stage(harness, "when idle")
    with pytest.raises(QueueError) as caught:
        await harness.service.send_all(mixed)
    assert caught.value.code == "delivery_not_safe"
    await harness.service.set_constraints(mixed[1][0], {"delivery": "now"})
    result = await harness.service.send_all(mixed)
    assert (result["interjected"], result["confirmed"]) == (True, False)


# ------------------------------------------------------------------------- route


@pytest.mark.asyncio
async def test_the_route_validates_its_list_and_sends_it(harness: Harness) -> None:
    from swe_mux.routes.queue import ROUTES
    from swe_mux.server import error_middleware

    app = web.Application(middlewares=[error_middleware])
    app[keys.PROMPT_QUEUE] = harness.service
    app.add_routes(ROUTES)
    items = await _stage(harness, "one", "two")
    listed = [{"message_id": message_id, "revision": rev} for message_id, rev in items]
    async with TestClient(TestServer(app)) as client:
        for bad in (None, [], ["m1"], [{"message_id": "m1"}], [{"revision": 1}]):
            refused = await client.post("/api/queue/send-all", json={"messages": bad})
            assert refused.status == 400, bad
        stale = [listed[0], {**listed[1], "revision": 9}]
        conflict = await client.post("/api/queue/send-all", json={"messages": stale})
        assert conflict.status == 409
        assert (await conflict.json())["code"] == "revision_conflict"
        sent = await client.post(
            "/api/queue/send-all", json={"messages": listed, "confirm": True}
        )
        assert sent.status == 200
        payload = await sent.json()
    assert payload["status"] == "sent"
    assert [item["state"] for item in payload["messages"]] == ["sent", "sent"]
