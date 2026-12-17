"""Phase 4: persistent manual prompt queue.

What these pin is the roadmap's load-bearing rules: durable order and state
across store restarts with no duplicate delivery; strict head-of-line; the
exact revision the user saw is the revision delivered; every delivery is an
explicit act with an auditable attempt record that never carries the prompt
body; ended/replaced targets strand pending work instead of losing or
retargeting it; and blocked/unknown readiness needs explicit confirmation,
with the approval/Q&A/identity protections never overridable at all.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from swe_mux.composer_input import BRACKETED_PASTE_END, BRACKETED_PASTE_START
from swe_mux.harness import paste_submit_settle_rules
from swe_mux.prompt_queue import (
    ARGV_SEED_MAX_CHARS,
    LARGE_PASTE_BYTES,
    MAX_SUBMIT_DELAY_SECONDS,
    SUBMIT_SEQUENCE,
    PromptQueueService,
    PromptQueueStore,
    QueueError,
    delivery_payload,
    delivery_summary,
    protected_reasons,
    stage_seed_argv,
)


def record(sid: str, **kw: Any) -> Any:
    defaults = dict(
        id=sid,
        name=f"claude-{sid}",
        backend="claude",
        state="idle",
        awaiting_reason=None,
        agent_run_id=f"run-{sid}",
        project_id="p1",
        last_activity_ts=0.0,
        # What a submit visibly changes, and therefore what the delivery path
        # watches. A turn opening is the only proof mux has that the CLI took
        # the carriage return rather than typing it into the composer.
        turn_epoch=0,
        turn_started_at=0.0,
    )
    defaults.update(kw)
    return SimpleNamespace(**defaults)


def live_session(sid: str, **kw: Any) -> Any:
    return SimpleNamespace(record=record(sid, **kw), pending_submit=None)


class EventsStub:
    def __init__(self) -> None:
        self.emitted: list[tuple[str, dict[str, Any]]] = []

    def emit_background(self, event_type: str, **payload: Any) -> None:
        self.emitted.append((event_type, payload))

    def subscribe(self, *, name: str = "anonymous") -> asyncio.Queue[Any]:
        return asyncio.Queue()

    def unsubscribe(self, queue: Any) -> None:
        pass


class ReadinessStub:
    def __init__(
        self,
        state: str = "safe",
        reasons: list[str] | None = None,
        *,
        interject_state: str = "blocked",
        interject_reasons: list[str] | None = None,
    ) -> None:
        self.state = state
        self.reasons = reasons if reasons is not None else ["all_required_evidence_positive"]
        # The second, strictly narrower predicate. Defaults to blocked so a test
        # that says nothing about it cannot accidentally authorize a mid-turn
        # write, which is the direction that costs something.
        self.interject_state = interject_state
        self.interject_reasons = (
            interject_reasons if interject_reasons is not None else ["not_a_running_turn"]
        )

    def screen_state(self, session: Any) -> str:
        """What the CLI's own screen shows, which the submit oracle also reads.

        Defaults to unreadable so the turn-evidence half of the oracle is what
        these cases exercise; the screen-only case sets it explicitly, because a
        harness with no hooks and no transcript has nothing else.
        """
        return str(getattr(session, "screen", "unknown"))

    def evaluate(self, session: Any, **_options: Any) -> dict[str, Any]:
        # `**_options` because the display paths pass `record_metrics` and a
        # snapshot cache bound the delivery path never uses. Swallowing them here
        # keeps the stub from having to track the tracker's tuning knobs.
        return {
            "delivery_state": self.state,
            "reason": self.reasons[0] if self.reasons else "",
            "reasons": list(self.reasons),
            "interject_state": self.interject_state,
            "interject_reasons": list(self.interject_reasons),
        }


class Harness:
    def __init__(
        self,
        tmp_path: Path,
        *sessions: Any,
        takes_submit_on: int | None = None,
    ) -> None:
        self.store = PromptQueueStore(tmp_path / "queue.db")
        self.events = EventsStub()
        self.readiness = ReadinessStub()
        self.manager = SimpleNamespace(
            sessions={session.record.id: session for session in sessions}
        )
        self.writes: list[tuple[str, str]] = []
        # Which carriage return this CLI actually consumes, 1-based, or `None`
        # for one that never does — the composer keeps the body and no turn ever
        # opens, which is the 2026-09-04 Codex failure. Modelled as a *turn*
        # rather than as terminal output on purpose: output is what the old
        # confirmation watched, and a CLI that types the Enter into its composer
        # emits exactly as much of it as one that submits.
        self.takes_submit_on = takes_submit_on
        self.submits = 0

        async def write(session: Any, data: str, *, condition: Any = None) -> None:
            self.writes.append((session.record.id, data))
            if data != SUBMIT_SEQUENCE:
                return
            self.submits += 1
            if self.takes_submit_on is not None and self.submits >= self.takes_submit_on:
                # Only the turn epoch, not the displayed state: leaving the stub
                # idle keeps every later delivery in this test observable, which
                # is what the cases about ordering and audit are actually about.
                session.record.turn_epoch += 1

        self.service = PromptQueueService(
            self.store,
            self.manager,
            self.events,
            self.readiness,
            write,
            submit_delay=0.0,
            # The ladder's shape is what these tests are about; its wall-clock is
            # a production constant and paying it here would cost six seconds a
            # case.
            submit_confirm_seconds=0.05,
            submit_retry_delays=(0.0, 0.0, 0.0),
        )


@pytest.fixture
def harness(tmp_path: Path) -> Any:
    # A healthy CLI by default: it takes the first carriage return and opens a
    # turn. The cases about a swallowed submit build their own harness, because
    # a CLI that never opens one is the defect rather than the baseline.
    built = Harness(
        tmp_path, live_session("s1"), live_session("s2"), takes_submit_on=1
    )
    yield built
    built.store.close()


# ------------------------------------------------------------- message model


@pytest.mark.asyncio
async def test_enqueue_orders_and_inserts_after(harness: Harness) -> None:
    first = await harness.service.enqueue(target_session_id="s1", body="one")
    second = await harness.service.enqueue(target_session_id="s1", body="two")
    inserted = await harness.service.enqueue(
        target_session_id="s1", body="between", insert_after=first["id"]
    )
    view = await harness.service.target_view("s1")
    bodies = [item["body"] for item in view["messages"]]
    assert bodies == ["one", "between", "two"]
    assert [item["position"] for item in view["messages"]] == [0, 1, 2]
    assert view["pending"] == 3
    assert second["state"] == "draft"
    assert inserted["target_agent_run_id"] == "run-s1"
    assert inserted["target_label"] == "claude-s1"


@pytest.mark.asyncio
async def test_queues_target_agent_sessions_only(tmp_path: Path) -> None:
    harness = Harness(tmp_path, live_session("sh", backend="shell"))
    try:
        with pytest.raises(QueueError) as caught:
            await harness.service.enqueue(target_session_id="sh", body="rm -rf /")
        assert caught.value.code == "not_agent_target"
        with pytest.raises(QueueError) as missing:
            await harness.service.enqueue(target_session_id="ghost", body="x")
        assert missing.value.status == 404
    finally:
        harness.store.close()


@pytest.mark.asyncio
async def test_edit_increments_revision_and_send_checks_it(harness: Harness) -> None:
    message = await harness.service.enqueue(target_session_id="s1", body="v1")
    edited = await harness.service.edit(message["id"], revision=1, body="v2")
    assert edited["revision"] == 2
    with pytest.raises(QueueError) as stale_edit:
        await harness.service.edit(message["id"], revision=1, body="v3")
    assert stale_edit.value.code == "revision_conflict"
    with pytest.raises(QueueError) as stale_send:
        await harness.service.send_next(message["id"], revision=1)
    assert stale_send.value.code == "revision_conflict"
    # The revision the user last saw is the revision delivered.
    result = await harness.service.send_next(message["id"], revision=2)
    assert result["status"] == "sent"
    assert delivery_payload("v2", "claude") in [data for _, data in harness.writes]


@pytest.mark.asyncio
async def test_sent_messages_are_immutable(harness: Harness) -> None:
    message = await harness.service.enqueue(target_session_id="s1", body="done")
    await harness.service.send_next(message["id"], revision=1)
    for operation in (
        harness.service.edit(message["id"], revision=1, body="x"),
        harness.service.set_armed(message["id"], True),
        harness.service.move(message["id"], after=None),
        harness.service.cancel(message["id"]),
    ):
        with pytest.raises(QueueError) as caught:
            await operation
        assert caught.value.code == "immutable_state"


@pytest.mark.asyncio
async def test_arm_unarm_and_reorder(harness: Harness) -> None:
    first = await harness.service.enqueue(target_session_id="s1", body="a")
    second = await harness.service.enqueue(target_session_id="s1", body="b", armed=True)
    assert second["state"] == "armed"
    unarmed = await harness.service.set_armed(second["id"], False)
    assert unarmed["state"] == "draft"
    moved = await harness.service.move(second["id"], after=None)
    assert moved["position"] == 0
    view = await harness.service.target_view("s1")
    assert [item["id"] for item in view["messages"]] == [second["id"], first["id"]]


# ------------------------------------------------------------- head of line


@pytest.mark.asyncio
async def test_strict_head_of_line_blocks_armed_later_items(harness: Harness) -> None:
    head = await harness.service.enqueue(target_session_id="s1", body="first")
    later = await harness.service.enqueue(target_session_id="s1", body="second", armed=True)
    with pytest.raises(QueueError) as caught:
        await harness.service.send_next(later["id"], revision=1)
    assert caught.value.code == "head_of_line_blocked"
    assert caught.value.payload["blocking_message_id"] == head["id"]
    # Skipping the head explicitly releases the line.
    await harness.service.cancel(head["id"], kind="skipped")
    result = await harness.service.send_next(later["id"], revision=1)
    assert result["status"] == "sent"
    skipped = await harness.store.message(head["id"])
    assert skipped is not None and skipped["state"] == "cancelled"
    assert skipped["cancel_kind"] == "skipped"


@pytest.mark.asyncio
async def test_delete_erases_any_non_delivering_item_and_releases_the_head(
    harness: Harness,
) -> None:
    head = await harness.service.enqueue(target_session_id="s1", body="remove me", armed=True)
    later = await harness.service.enqueue(target_session_id="s1", body="send me", armed=True)

    deleted = await harness.service.delete(head["id"])
    assert deleted["previous_state"] == "armed"
    view = await harness.service.target_view("s1")
    assert [item["id"] for item in view["messages"]] == [later["id"]]
    assert view["messages"][0]["position"] == 0
    assert view["pending"] == 1
    assert (await harness.service.send_next(later["id"], revision=1))["status"] == "sent"

    tombstone = await harness.store.message(head["id"])
    assert tombstone is not None
    assert tombstone["state"] == "deleted"
    assert tombstone["body"] == ""
    assert tombstone["deleted_at"] is not None
    assert (await harness.service.delete(head["id"]))["already_deleted"] is True
    assert any(
        event == "queue_updated" and payload.get("state") == "deleted"
        for event, payload in harness.events.emitted
    )


@pytest.mark.asyncio
async def test_delete_removes_closed_items_but_keeps_delivery_audit(harness: Harness) -> None:
    sent = await harness.service.enqueue(target_session_id="s1", body="delivered body")
    await harness.service.send_next(sent["id"], revision=1)
    skipped = await harness.service.enqueue(target_session_id="s1", body="skipped body")
    await harness.service.cancel(skipped["id"], kind="skipped")
    assert len(await harness.store.deliveries(sent["id"])) == 1

    await harness.service.delete(sent["id"])
    await harness.service.delete(skipped["id"])
    assert await harness.service.export_target("s1", redact_secrets=False) == {
        "target_session_id": "s1",
        "messages": [],
    }
    audit = await harness.store.deliveries(sent["id"])
    assert len(audit) == 1 and audit[0]["outcome"] == "sent"


@pytest.mark.asyncio
async def test_delete_rejects_a_message_already_claimed_for_delivery(harness: Harness) -> None:
    message = await harness.service.enqueue(target_session_id="s1", body="in flight")
    await harness.store.claim_for_delivery(message["id"], revision=1, idempotency_key=None)

    with pytest.raises(QueueError) as caught:
        await harness.service.delete(message["id"])
    assert caught.value.code == "delivery_in_progress"
    assert caught.value.status == 409


@pytest.mark.asyncio
async def test_deleted_correlation_tombstone_prevents_retry_resurrection(
    harness: Harness,
) -> None:
    original = await harness.service.enqueue(
        target_session_id="s1",
        body="agent message",
        sender_kind="agent",
        sender_id="s2",
        correlation_id="retry-1",
    )
    await harness.service.delete(original["id"])

    retry = await harness.service.enqueue(
        target_session_id="s1",
        body="agent message retried",
        sender_kind="agent",
        sender_id="s2",
        correlation_id="retry-1",
    )
    assert retry["id"] == original["id"]
    assert retry["state"] == "deleted"
    assert retry["deduplicated"] is True
    assert (await harness.service.target_view("s1"))["messages"] == []


@pytest.mark.asyncio
async def test_queues_are_per_target(harness: Harness) -> None:
    await harness.service.enqueue(target_session_id="s1", body="s1 head")
    other = await harness.service.enqueue(target_session_id="s2", body="s2 head")
    result = await harness.service.send_next(other["id"], revision=1)
    assert result["status"] == "sent"
    assert harness.writes[0][0] == "s2"


# ----------------------------------------------------------------- delivery


@pytest.mark.asyncio
async def test_a_paste_that_swallows_its_submit_is_pressed_until_a_turn_opens(
    tmp_path: Path,
) -> None:
    """The failure that lost relay messages: the CLI ate the Enter.

    A multi-kilobyte body becomes a placeholder chip and the CLI is busy while it
    builds one, so a submit sized for a spoken sentence lands mid-consumption and
    is swallowed. Observed live 2026-08-13 as
    `[Pasted Content 2784 chars][Pasted Content 4230 chars]` parked in a codex
    composer while the queue reported both messages sent, and again on 2026-09-04
    where the swallowed carriage returns landed in the composer *as newlines* -
    three bodies of 3896, 4245 and 3356 characters reached Codex as one
    11,499-character prompt, which is 11,497 plus the two joins.
    """
    harness = Harness(tmp_path, live_session("s1"))
    try:
        message = await harness.service.enqueue(
            target_session_id="s1", body="x" * (LARGE_PASTE_BYTES + 10)
        )
        result = await harness.service.send_next(message["id"], revision=1)
        submits = [data for _, data in harness.writes if data == SUBMIT_SEQUENCE]
        assert len(submits) == 1 + len(harness.service._submit_retry_delays)
        # The write landed either way; what is reported is that no turn opened,
        # which is the fact the old confirmation could not see at all.
        assert result["submit_confirmed"] is False
    finally:
        harness.store.close()


@pytest.mark.asyncio
async def test_a_cli_that_opens_a_turn_is_never_pressed_twice(tmp_path: Path) -> None:
    harness = Harness(tmp_path, live_session("s1"), takes_submit_on=1)
    try:
        message = await harness.service.enqueue(
            target_session_id="s1", body="x" * (LARGE_PASTE_BYTES + 10)
        )
        result = await harness.service.send_next(message["id"], revision=1)
        submits = [data for _, data in harness.writes if data == SUBMIT_SEQUENCE]
        assert len(submits) == 1
        assert result["submit_confirmed"] is True
        assert harness.manager.sessions["s1"].pending_submit is None
    finally:
        harness.store.close()


@pytest.mark.asyncio
async def test_the_ladder_stops_at_the_press_the_cli_takes(tmp_path: Path) -> None:
    """One retry was not enough, which is the whole reason for a ladder.

    The 2026-09-04 incident pressed twice for three of its messages and rescued
    exactly one; the other two sat in the composer for 9 and 54 minutes until a
    person pressed Enter. A CLI that takes the third press must cost three, not
    four, and must report a confirmed submit.
    """
    harness = Harness(tmp_path, live_session("s1"), takes_submit_on=3)
    try:
        message = await harness.service.enqueue(target_session_id="s1", body="hello")
        result = await harness.service.send_next(message["id"], revision=1)
        submits = [data for _, data in harness.writes if data == SUBMIT_SEQUENCE]
        assert len(submits) == 3
        assert result["submit_confirmed"] is True
    finally:
        harness.store.close()


@pytest.mark.asyncio
async def test_the_screen_alone_can_confirm_a_submit(tmp_path: Path) -> None:
    """A harness with no hooks and no transcript still has its own screen.

    Nothing will ever advance `turn_epoch` for such a session, so requiring
    lifecycle evidence would make every delivery to it read as unsubmitted and
    then block the next one. The CLI's working affordance is the evidence, and it
    is also the fastest of the three - it repaints in a frame.
    """
    session = live_session("s1")
    session.screen = "idle"
    harness = Harness(tmp_path, session)

    async def take_the_submit(target: Any, data: str, *, condition: Any = None) -> None:
        harness.writes.append((target.record.id, data))
        if data == SUBMIT_SEQUENCE:
            target.screen = "working"

    harness.service._write = take_the_submit
    try:
        message = await harness.service.enqueue(target_session_id="s1", body="hello")
        result = await harness.service.send_next(message["id"], revision=1)
        submits = [data for _, data in harness.writes if data == SUBMIT_SEQUENCE]
        assert len(submits) == 1
        assert result["submit_confirmed"] is True
    finally:
        harness.store.close()


@pytest.mark.asyncio
async def test_an_unsubmitted_delivery_marks_the_target(tmp_path: Path) -> None:
    """The mark that stops the pile-up, and the audit row that records the fact."""
    session = live_session("s1")
    harness = Harness(tmp_path, session)
    try:
        message = await harness.service.enqueue(target_session_id="s1", body="hello")
        await harness.service.send_next(message["id"], revision=1)
        standing = session.pending_submit
        assert standing is not None
        assert standing.message_id == message["id"]
        # `sent` stays `sent`: the bytes left the queue and are in the composer,
        # so re-sending would duplicate them. What the CLI did with them is the
        # separate fact beside it.
        rows = await harness.store.deliveries(message["id"])
        assert rows[0]["outcome"] == "sent"
        assert rows[0]["submitted"] is False
    finally:
        harness.store.close()


@pytest.mark.asyncio
async def test_a_write_into_a_running_turn_is_recorded_as_unobservable(
    tmp_path: Path,
) -> None:
    """An interject has no turn boundary to witness, so it claims neither answer.

    Reporting `False` would mark the target as holding an unsubmitted body and
    block the queue over a delivery that very likely landed; reporting `True`
    would be the old lie in a new place. It is `None`, and it is pressed once.
    """
    session = live_session("s1", state="working")
    harness = Harness(tmp_path, session)
    harness.readiness.state = "blocked"
    harness.readiness.reasons = ["root_agent_working"]
    harness.readiness.interject_state = "safe"
    harness.readiness.interject_reasons = []
    try:
        message = await harness.service.enqueue(
            target_session_id="s1", body="now please", constraints={"delivery": "now"}
        )
        result = await harness.service.send_next(message["id"], revision=1)
        submits = [data for _, data in harness.writes if data == SUBMIT_SEQUENCE]
        assert len(submits) == 1
        assert result["submit_confirmed"] is None
        assert session.pending_submit is None
        rows = await harness.store.deliveries(message["id"])
        assert rows[0]["submitted"] is None
    finally:
        harness.store.close()


@pytest.mark.asyncio
async def test_the_settle_scales_with_the_body(tmp_path: Path) -> None:
    harness = Harness(tmp_path, live_session("s1"))
    try:
        service = harness.service
        assert service._paste_settle(0, "claude") >= service._submit_delay
        assert service._paste_settle(10, "claude") < service._paste_settle(8 * 1024, "claude")
        assert service._paste_settle(8 * 1024, "claude") < MAX_SUBMIT_DELAY_SECONDS
        # Bounded, so a huge body cannot stall the delivery path.
        assert service._paste_settle(500_000, "claude") == MAX_SUBMIT_DELAY_SECONDS
        # And per harness, which is the half a global constant could not express:
        # Codex needs materially longer than Claude for the same body, and a
        # backend nobody has characterised keeps Claude's historical pair.
        for size in (0, 4 * 1024):
            assert service._paste_settle(size, "codex") > service._paste_settle(size, "claude")
            assert service._paste_settle(size, "shell") == service._paste_settle(size, "claude")
        # The service-level delay is a floor, never a ceiling: it must not be
        # able to undo a harness's own measured need.
        assert service._paste_settle(0, "codex") >= paste_submit_settle_rules("codex")[0]
    finally:
        harness.store.close()


@pytest.mark.asyncio
async def test_delivery_writes_paste_then_submit_and_audits_without_body(
    harness: Harness,
) -> None:
    message = await harness.service.enqueue(target_session_id="s1", body="line1\nline2")
    result = await harness.service.send_next(message["id"], revision=1)
    assert result["status"] == "sent"
    assert harness.writes == [
        ("s1", f"{BRACKETED_PASTE_START}line1\rline2{BRACKETED_PASTE_END}"),
        ("s1", SUBMIT_SEQUENCE),
    ]
    deliveries = await harness.store.deliveries(message["id"])
    assert len(deliveries) == 1
    attempt = deliveries[0]
    assert attempt["outcome"] == "sent"
    assert attempt["delivery_state"] == "safe"
    # Audit without duplication: no prompt text in the attempt record or events.
    assert "line1" not in str(attempt)
    assert all("line1" not in str(payload) for _, payload in harness.events.emitted)
    kinds = [name for name, _ in harness.events.emitted]
    assert "queue_delivery" in kinds and "queue_updated" in kinds


@pytest.mark.asyncio
async def test_delivery_leaves_the_authorship_mark_the_observer_reads(
    harness: Harness,
) -> None:
    """The CLI is about to fire a submit hook that looks exactly like typing.

    Authorship exists at delivery and nowhere downstream, so the observer needs
    it left behind here to decide whether the prompt refreshes
    `last_human_prompt_at` (`observation._note_prompt_authorship`).
    """
    session = harness.manager.sessions["s1"]

    human = await harness.service.enqueue(target_session_id="s1", body="mine")
    await harness.service.send_next(human["id"], revision=1)
    assert session.queue_delivery_mark is not None
    assert session.queue_delivery_mark[1] is True

    agent = await harness.service.enqueue(
        target_session_id="s1", body="theirs", sender_kind="agent", sender_id="peer",
    )
    await harness.service.send_next(agent["id"], revision=1)
    assert session.queue_delivery_mark is not None
    assert session.queue_delivery_mark[1] is False


@pytest.mark.asyncio
async def test_a_persons_scheduled_message_is_theirs_and_armed_but_not_a_prompt_now(
    harness: Harness,
) -> None:
    """A Resume later's Then say is the person's own text, sent when they said.

    It stays armed through the queue's arming floor (a human sender), and its
    delivery is not a person prompting at that moment, because they wrote it earlier.
    """
    session = harness.manager.sessions["s1"]
    scheduled = await harness.service.enqueue(
        target_session_id="s1",
        body="Morning! Start on step one.",
        armed=True,
        sender_kind="user",
        sender_id="schedule:run-1",
        sender_label="Schedule · Resume",
        origin={"kind": "schedule", "schedule_id": "sch-1", "index": 0},
    )
    assert scheduled["state"] == "armed"
    await harness.service.send_next(scheduled["id"], revision=scheduled["revision"])
    assert session.queue_delivery_mark is not None
    assert session.queue_delivery_mark[1] is False

    # The same text from a rule is not armed: the floor still holds for non-humans.
    rule = await harness.service.enqueue(
        target_session_id="s1",
        body="then summarize",
        armed=True,
        sender_kind="rule",
        sender_id="schedule:run-1",
        origin={"kind": "schedule", "schedule_id": "sch-1", "index": 1},
    )
    assert rule["state"] == "draft"


@pytest.mark.asyncio
async def test_idempotency_key_never_delivers_twice(harness: Harness) -> None:
    message = await harness.service.enqueue(target_session_id="s1", body="once")
    first = await harness.service.send_next(
        message["id"], revision=1, idempotency_key="key-1"
    )
    assert first["status"] == "sent"
    second = await harness.service.send_next(
        message["id"], revision=1, idempotency_key="key-1"
    )
    assert second["status"] == "duplicate"
    assert second["outcome"] == "sent"
    assert len([write for write in harness.writes if write[1] == SUBMIT_SEQUENCE]) == 1


@pytest.mark.asyncio
async def test_blocked_readiness_requires_explicit_confirmation(harness: Harness) -> None:
    harness.readiness.state = "blocked"
    harness.readiness.reasons = ["root_agent_working"]
    message = await harness.service.enqueue(target_session_id="s1", body="wait")
    with pytest.raises(QueueError) as caught:
        await harness.service.send_next(message["id"], revision=1)
    assert caught.value.code == "delivery_not_safe"
    blocked = await harness.store.message(message["id"])
    assert blocked is not None and blocked["state"] == "blocked"
    assert blocked["blocked_reasons"] == ["root_agent_working"]
    deliveries = await harness.store.deliveries(message["id"])
    assert deliveries[0]["outcome"] == "refused"
    # The refused attempt did not write the PTY.
    assert harness.writes == []
    result = await harness.service.send_next(message["id"], revision=1, confirm=True)
    assert result["status"] == "sent"
    assert result["confirmed"] is True


@pytest.mark.asyncio
async def test_a_refusal_does_not_consume_the_idempotency_key(harness: Harness) -> None:
    # The key guards duplicate deliveries; a refusal never wrote the PTY, so the
    # confirm retry with the same key must attempt delivery, not replay the refusal.
    harness.readiness.state = "blocked"
    harness.readiness.reasons = ["root_agent_working"]
    message = await harness.service.enqueue(target_session_id="s1", body="retry me")
    with pytest.raises(QueueError):
        await harness.service.send_next(message["id"], revision=1, idempotency_key="key-r")
    result = await harness.service.send_next(
        message["id"], revision=1, idempotency_key="key-r", confirm=True
    )
    assert result["status"] == "sent"
    # A replay of the *delivered* attempt is still a duplicate.
    replay = await harness.service.send_next(
        message["id"], revision=1, idempotency_key="key-r", confirm=True
    )
    assert replay["status"] == "duplicate"


@pytest.mark.asyncio
async def test_unknown_readiness_also_requires_confirmation(harness: Harness) -> None:
    harness.readiness.state = "unknown"
    harness.readiness.reasons = ["no_root_lifecycle_evidence"]
    message = await harness.service.enqueue(target_session_id="s1", body="x")
    with pytest.raises(QueueError):
        await harness.service.send_next(message["id"], revision=1)
    result = await harness.service.send_next(message["id"], revision=1, confirm=True)
    assert result["status"] == "sent"


@pytest.mark.asyncio
async def test_approval_protection_is_never_overridable(tmp_path: Path) -> None:
    session = live_session("s1", state="awaiting", awaiting_reason="approval")
    harness = Harness(tmp_path, session)
    harness.readiness.state = "blocked"
    harness.readiness.reasons = ["approval_required"]
    try:
        message = await harness.service.enqueue(target_session_id="s1", body="yes")
        with pytest.raises(QueueError) as caught:
            await harness.service.send_next(message["id"], revision=1, confirm=True)
        assert caught.value.code == "delivery_protected"
        assert caught.value.payload["protected"] is True
        assert harness.writes == []
        blocked = await harness.store.message(message["id"])
        assert blocked is not None and blocked["state"] == "blocked"
    finally:
        harness.store.close()


@pytest.mark.asyncio
async def test_failed_write_marks_failed_not_sent(tmp_path: Path) -> None:
    harness = Harness(tmp_path, live_session("s1"))

    async def explode(session: Any, data: str, *, condition: Any = None) -> None:
        raise OSError("pty write failed")

    harness.service._write = explode
    try:
        message = await harness.service.enqueue(target_session_id="s1", body="x")
        with pytest.raises(QueueError) as caught:
            await harness.service.send_next(message["id"], revision=1)
        assert caught.value.code == "delivery_failed"
        failed = await harness.store.message(message["id"])
        assert failed is not None and failed["state"] == "failed"
        deliveries = await harness.store.deliveries(message["id"])
        assert deliveries[0]["outcome"] == "failed"
    finally:
        harness.store.close()


# ---------------------------------------------------- stranding and identity


@pytest.mark.asyncio
async def test_session_end_strands_pending_and_fails_delivering(harness: Harness) -> None:
    pending = await harness.service.enqueue(target_session_id="s1", body="a")
    await harness.service.enqueue(target_session_id="s1", body="b", armed=True)
    await harness.store.claim_for_delivery(pending["id"], 1, None)
    await harness.service._strand("s1", "target session ended")
    view = await harness.service.target_view("s1")
    states = {item["body"]: item["state"] for item in view["messages"]}
    assert states == {"a": "failed", "b": "stranded"}
    stranded = next(item for item in view["messages"] if item["body"] == "b")
    assert stranded["stranded_reason"] == "target session ended"


@pytest.mark.asyncio
async def test_send_to_ended_target_strands(harness: Harness) -> None:
    message = await harness.service.enqueue(target_session_id="s1", body="x")
    harness.manager.sessions["s1"].record.state = "exited"
    with pytest.raises(QueueError) as caught:
        await harness.service.send_next(message["id"], revision=1, confirm=True)
    assert caught.value.code == "target_ended"
    stranded = await harness.store.message(message["id"])
    assert stranded is not None and stranded["state"] == "stranded"
    assert harness.writes == []


@pytest.mark.asyncio
async def test_replaced_run_strands_instead_of_retargeting(harness: Harness) -> None:
    message = await harness.service.enqueue(target_session_id="s1", body="x")
    harness.manager.sessions["s1"].record.agent_run_id = "run-other"
    with pytest.raises(QueueError) as caught:
        await harness.service.send_next(message["id"], revision=1, confirm=True)
    assert caught.value.code == "target_run_replaced"
    stranded = await harness.store.message(message["id"])
    assert stranded is not None and stranded["state"] == "stranded"


@pytest.mark.asyncio
async def test_binds_to_first_run_of_a_starting_session(tmp_path: Path) -> None:
    session = live_session("s1", agent_run_id=None, state="starting")
    harness = Harness(tmp_path, session)
    try:
        message = await harness.service.enqueue(target_session_id="s1", body="seed")
        assert message["target_agent_run_id"] is None
        session.record.agent_run_id = "run-first"
        session.record.state = "idle"
        result = await harness.service.send_next(message["id"], revision=1)
        assert result["status"] == "sent"
        bound = await harness.store.message(message["id"])
        assert bound is not None and bound["target_agent_run_id"] == "run-first"
    finally:
        harness.store.close()


@pytest.mark.asyncio
async def test_retarget_is_explicit_and_only_for_stranded(harness: Harness) -> None:
    message = await harness.service.enqueue(target_session_id="s1", body="orphan")
    with pytest.raises(QueueError):
        await harness.service.retarget(message["id"], target_session_id="s2")
    await harness.service._strand("s1", "target session ended")
    await harness.service.enqueue(target_session_id="s2", body="existing")
    moved = await harness.service.retarget(message["id"], target_session_id="s2")
    assert moved["state"] == "draft"
    assert moved["target_session_id"] == "s2"
    assert moved["target_agent_run_id"] == "run-s2"
    assert moved["retargeted_from"]["session_id"] == "s1"
    view = await harness.service.target_view("s2")
    assert [item["body"] for item in view["messages"]] == ["existing", "orphan"]


# --------------------------------------------------- restart survival


@pytest.mark.asyncio
async def test_queue_survives_store_restart_without_duplicate_delivery(
    tmp_path: Path,
) -> None:
    harness = Harness(tmp_path, live_session("s1"))
    first = await harness.service.enqueue(target_session_id="s1", body="ordered-1")
    await harness.service.enqueue(target_session_id="s1", body="ordered-2", armed=True)
    await harness.service.send_next(first["id"], revision=1, idempotency_key="idem-1")
    harness.store.close()

    reopened = Harness(tmp_path, live_session("s1"))
    try:
        view = await reopened.service.target_view("s1")
        assert [item["body"] for item in view["messages"]] == ["ordered-1", "ordered-2"]
        assert [item["state"] for item in view["messages"]] == ["sent", "armed"]
        # A retried send for the already-delivered item replays the recorded
        # outcome instead of writing the PTY again.
        replay = await reopened.service.send_next(
            first["id"], revision=1, idempotency_key="idem-1"
        )
        assert replay["status"] == "duplicate"
        assert reopened.writes == []
    finally:
        reopened.store.close()


@pytest.mark.asyncio
async def test_startup_reconcile_strands_missing_targets_and_fails_delivering(
    tmp_path: Path,
) -> None:
    harness = Harness(tmp_path, live_session("s1"), live_session("s2"))
    gone = await harness.service.enqueue(target_session_id="s1", body="lost target")
    mid = await harness.service.enqueue(target_session_id="s2", body="mid delivery")
    await harness.store.claim_for_delivery(mid["id"], 1, None)
    harness.store.close()

    # The next daemon adopts only s2; s1 did not survive.
    reopened = Harness(tmp_path, live_session("s2"))
    try:
        await reopened.service._reconcile_startup()
        stranded = await reopened.store.message(gone["id"])
        assert stranded is not None and stranded["state"] == "stranded"
        interrupted = await reopened.store.message(mid["id"])
        assert interrupted is not None and interrupted["state"] == "failed"
        deliveries = await reopened.store.deliveries(mid["id"])
        assert deliveries[0]["outcome"] == "failed"
        assert "restart" in str(deliveries[0]["error"])
    finally:
        reopened.store.close()


@pytest.mark.asyncio
async def test_event_loop_strands_on_session_exit(tmp_path: Path) -> None:
    harness = Harness(tmp_path, live_session("s1"))
    try:
        await harness.service.enqueue(target_session_id="s1", body="pending")
        harness.service._queue = asyncio.Queue()
        harness.service._queue.put_nowait(
            SimpleNamespace(type="session_exited", session_id="s1")
        )
        consumer = asyncio.create_task(harness.service._consume())
        await asyncio.sleep(0.05)
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
        view = await harness.service.target_view("s1")
        assert view["messages"][0]["state"] == "stranded"
    finally:
        harness.store.close()


# ------------------------------------------------------- history and export


@pytest.mark.asyncio
async def test_export_redacts_credential_shaped_bodies_by_choice(harness: Harness) -> None:
    secret = "api_key = 'sk-ant-abcdefghijklmnopqrstuvwx'"
    await harness.service.enqueue(target_session_id="s1", body=secret)
    redacted = await harness.service.export_target("s1", redact_secrets=True)
    assert "sk-ant" not in str(redacted)
    assert redacted["messages"][0]["redacted"] is True
    verbatim = await harness.service.export_target("s1", redact_secrets=False)
    assert verbatim["messages"][0]["body"] == secret


@pytest.mark.asyncio
async def test_summary_groups_by_target(harness: Harness) -> None:
    await harness.service.enqueue(target_session_id="s1", body="a")
    await harness.service.enqueue(target_session_id="s1", body="b")
    await harness.service.enqueue(target_session_id="s2", body="c")
    rows = {row["target_session_id"]: row for row in await harness.service.summary()}
    assert rows["s1"]["pending"] == 2
    assert rows["s2"]["pending"] == 1
    assert rows["s1"]["live"] is True


@pytest.mark.asyncio
async def test_prune_ages_out_terminal_items_only(harness: Harness) -> None:
    sent = await harness.service.enqueue(target_session_id="s1", body="old sent")
    await harness.service.send_next(sent["id"], revision=1)
    keep = await harness.service.enqueue(target_session_id="s1", body="still pending")
    deleted = await harness.service.enqueue(target_session_id="s1", body="old tombstone")
    await harness.service.delete(deleted["id"])

    def age(message_id: str) -> None:
        harness.store._db.execute(
            "UPDATE queue_messages SET updated_at=? WHERE id=?",
            (time.time() - 400 * 86400, message_id),
        )
        harness.store._db.commit()

    await asyncio.get_running_loop().run_in_executor(
        harness.store._executor, age, sent["id"]
    )
    await asyncio.get_running_loop().run_in_executor(
        harness.store._executor, age, keep["id"]
    )
    await asyncio.get_running_loop().run_in_executor(
        harness.store._executor, age, deleted["id"]
    )
    await harness.store.prune(90)
    assert await harness.store.message(sent["id"]) is None
    assert await harness.store.message(deleted["id"]) is None
    survivor = await harness.store.message(keep["id"])
    assert survivor is not None and survivor["state"] == "draft"


# ---------------------------------------------------------------- routes


def test_queue_routes_are_registered(tmp_path: Path) -> None:
    from swe_mux.config import Config
    from swe_mux.server import create_app

    app = create_app(Config(data_dir=tmp_path))
    routes = {(route.method, route.resource.canonical) for route in app.router.routes()}
    assert ("GET", "/api/queue") in routes
    assert ("GET", "/api/queue/messages") in routes
    assert ("POST", "/api/queue/messages") in routes
    assert ("PATCH", "/api/queue/messages/{message_id}") in routes
    assert ("DELETE", "/api/queue/messages/{message_id}") in routes
    assert ("POST", "/api/queue/messages/{message_id}/cancel") in routes
    assert ("GET", "/api/queue/messages/{message_id}/deliveries") in routes
    assert ("POST", "/api/queue/send-next") in routes
    assert ("POST", "/api/queue/send-all") in routes
    assert ("GET", "/api/queue/export") in routes
    # Phase 5 surface.
    assert ("GET", "/api/queue/auto") in routes
    assert ("POST", "/api/queue/auto/pause") in routes
    assert ("PUT", "/api/queue/auto/sessions/{sid}") in routes
    assert ("POST", "/api/queue/auto/report-unsafe") in routes
    assert ("GET", "/api/queue/mailbox") in routes
    assert (
        "POST",
        "/api/projects/{project_id}/observations/{observation_id}/decide",
    ) in routes


# ------------------------------------------------------------- schema v3


@pytest.mark.asyncio
async def test_a_v1_database_migrates_in_place(tmp_path: Path) -> None:
    """A queue written by a Phase 4 build must keep working after the upgrade.

    `CREATE TABLE IF NOT EXISTS` no-ops on the old table, so without the
    migration the Phase 5 columns would exist only in fresh databases and the
    first insert naming one would fail.
    """
    import sqlite3

    path = tmp_path / "queue.db"
    legacy = sqlite3.connect(path)
    legacy.executescript(
        """
        CREATE TABLE queue_messages (
          id TEXT PRIMARY KEY, target_session_id TEXT NOT NULL, target_agent_run_id TEXT,
          target_backend TEXT, target_label TEXT, project_id TEXT, position INTEGER NOT NULL,
          state TEXT NOT NULL, body TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
          sender_kind TEXT NOT NULL DEFAULT 'user', sender_id TEXT, origin_json TEXT,
          payload_json TEXT, constraints_json TEXT, blocked_reasons_json TEXT,
          stranded_reason TEXT, cancel_kind TEXT, retargeted_from_json TEXT,
          created_at REAL NOT NULL, updated_at REAL NOT NULL, edited_at REAL,
          armed_at REAL, sent_at REAL
        );
        CREATE TABLE queue_deliveries (
          id TEXT PRIMARY KEY, message_id TEXT NOT NULL, idempotency_key TEXT,
          revision INTEGER NOT NULL, target_session_id TEXT NOT NULL,
          target_agent_run_id TEXT, delivery_state TEXT, reasons_json TEXT,
          confirmed INTEGER NOT NULL DEFAULT 0, outcome TEXT NOT NULL, error TEXT,
          bytes INTEGER, created_at REAL NOT NULL, completed_at REAL
        );
        """
    )
    legacy.execute(
        "INSERT INTO queue_messages(id,target_session_id,position,state,body,revision,"
        "sender_kind,created_at,updated_at) VALUES('m1','s1',0,'armed','legacy',1,'user',1,1)"
    )
    legacy.commit()
    legacy.close()

    store = PromptQueueStore(path)
    try:
        kept = await store.message("m1")
        assert kept is not None and kept["body"] == "legacy"
        assert kept["chain_depth"] == 0 and kept["correlation_id"] is None
        assert kept["deleted_at"] is None
        fresh = await store.create_message(
            target_session_id="s1",
            target_agent_run_id="run-s1",
            target_backend="claude",
            target_label="claude-s1",
            project_id="p1",
            body="after the upgrade",
            armed=True,
            sender_kind="agent",
            sender_id="s2",
            correlation_id="corr-1",
            chain_depth=1,
        )
        assert fresh["chain_depth"] == 1
        # The legacy item still holds the head of the line, exactly as it did
        # before the upgrade.
        await store.cancel("m1", kind="skipped")
        claim = await store.claim_for_delivery(fresh["id"], 1, None, initiator="auto")
        assert claim["status"] == "claimed"
        rows = await store.deliveries(fresh["id"])
        assert rows[0]["initiator"] == "auto"
        # Mid-turn delivery added two more columns to tables that already exist
        # on every install, so they take the same in-place path.
        assert rows[0]["interjected"] == 0
        assert rows[0]["batch_id"] is None
        await store.set_auto_policy("s1", accept_agent_interjections=1)
        policy = await store.auto_policy("s1")
        assert policy is not None and policy["accept_agent_interjections"] == 1
    finally:
        store.close()


# ------------------------------------------------------- readiness projection


def test_protected_reasons_are_exactly_what_send_next_will_refuse() -> None:
    """One implementation, because the surfaces have to agree with the daemon.

    A reader who cannot tell "press Send anyway" from "this will be refused no
    matter what" learns the difference by pressing the button, which is the one
    moment the confirmation is meant to carry weight.
    """

    idle = record("s1")
    assert protected_reasons(idle, ["root_agent_working", "operator_recently_typed"]) == []
    assert protected_reasons(idle, ["session_ended", "root_agent_working"]) == ["session_ended"]

    # The awaiting protections are derived from the record, not from the reason
    # list, which is why this cannot be a plain set intersection.
    awaiting = record("s1", state="awaiting", awaiting_reason="approval")
    assert protected_reasons(awaiting, ["root_agent_working"]) == ["awaiting_approval"]
    unprotected = record("s1", state="awaiting", awaiting_reason="rate_limit")
    assert protected_reasons(unprotected, ["provider_rate_limit"]) == []


def test_delivery_summary_carries_what_a_surface_needs_and_grants_nothing() -> None:
    evaluation = {
        "delivery_state": "blocked",
        "reason": "terminal_input_after_completion",
        "reasons": ["terminal_input_after_completion", "operator_recently_typed"],
        "interject_state": "safe",
    }
    summary = delivery_summary(record("s1"), evaluation, observed_at=1234.5)
    assert summary == {
        "state": "blocked",
        "reason": "terminal_input_after_completion",
        "reasons": ["terminal_input_after_completion", "operator_recently_typed"],
        "protected": [],
        "interject_state": "safe",
        "observed_at": 1234.5,
        "authorized": False,
    }


def test_delivery_summary_reason_is_always_the_first_of_reasons() -> None:
    """Two fields that can disagree are one field that eventually will."""

    evaluation = {"delivery_state": "blocked", "reason": "stale_copy", "reasons": ["session_ended"]}
    summary = delivery_summary(record("s1"), evaluation, observed_at=0.0)
    assert summary["reason"] == "session_ended"
    assert summary["protected"] == ["session_ended"]


@pytest.mark.asyncio
async def test_the_target_view_carries_readiness_with_the_queue(harness: Harness) -> None:
    """So opening the Queue tab never paints a verdict it corrects a moment later.

    It rides this request rather than a second one because the readiness stream
    only follows sessions some surface can be reading, and the case it cannot see
    is exactly this one: a mobile Queue tab, which replaces the terminal rather
    than sitting beside it, on a target with nothing queued yet.
    """

    harness.readiness.state = "blocked"
    harness.readiness.reasons = ["terminal_input_after_completion"]
    view = await harness.service.target_view("s1")
    readiness = view["target"]["delivery_readiness"]
    assert readiness is not None
    assert readiness["state"] == "blocked"
    assert readiness["reason"] == "terminal_input_after_completion"
    assert readiness["authorized"] is False
    assert readiness["observed_at"] > 0


@pytest.mark.asyncio
async def test_a_target_with_no_session_reports_no_readiness_rather_than_unknown(
    harness: Harness,
) -> None:
    """A pop-out queue outliving its session has nothing to classify.

    `null` and `unknown` are different facts — the second is a verdict the tracker
    reached — and a surface that conflates them tells the reader the daemon looked
    when it could not have.
    """

    view = await harness.service.target_view("gone")
    assert view["target"]["delivery_readiness"] is None


# -------------------------------------------------------------- seed staging


def test_delivery_payload_matches_the_browser_wrapper() -> None:
    expected = f"{BRACKETED_PASTE_START}a\rb\rc\rd{BRACKETED_PASTE_END}"
    assert delivery_payload("a\r\nb\rc\nd", "claude") == expected


def test_delivery_drops_leading_newlines_rather_than_pasting_them() -> None:
    """A leading newline in a delivered body is noise at best and a submit at worst.

    Delivery has already passed the readiness gate, so the composer is empty and
    the blank line separates nothing. On Codex the same byte, at the head of a
    bracketed paste, is read as Enter — which would send whatever draft the gate
    let stand as its own turn. Dropping it is the answer that does not depend on
    a per-harness measurement, so it is the same on every backend.
    """
    expected = f"{BRACKETED_PASTE_START}body{BRACKETED_PASTE_END}"
    for backend in ("claude", "codex", "opencode", "pi", "omp", "shell"):
        assert delivery_payload("\n\nbody", backend) == expected, backend
        assert delivery_payload("\r\nbody", backend) == expected, backend


def test_no_delivery_payload_starts_with_a_bare_newline() -> None:
    for backend in ("claude", "codex", "opencode", "pi", "omp", "shell"):
        payload = delivery_payload("\nfirst\nsecond", backend)
        assert not payload.startswith(("\r", "\n")), backend
        # Interior newlines are content and stay inside the paste.
        assert payload == f"{BRACKETED_PASTE_START}first\rsecond{BRACKETED_PASTE_END}"


def test_stage_seed_argv_inlines_short_bodies(tmp_path: Path) -> None:
    assert stage_seed_argv(str(tmp_path), "fix the bug") == "fix the bug"
    assert stage_seed_argv(str(tmp_path), "-starts like a flag") == " -starts like a flag"
    assert not (tmp_path / ".swe-mux").exists()


def test_stage_seed_argv_stages_long_bodies_in_the_workspace(tmp_path: Path) -> None:
    body = "x" * (ARGV_SEED_MAX_CHARS + 1)
    prompt = stage_seed_argv(str(tmp_path), body)
    assert len(prompt) < 400
    seeds = list((tmp_path / ".swe-mux" / "seeds").glob("seed-*.md"))
    assert len(seeds) == 1
    assert seeds[0].read_text(encoding="utf-8") == body
    assert seeds[0].relative_to(tmp_path).as_posix() in prompt
    assert (tmp_path / ".swe-mux" / "seeds" / ".gitignore").read_text() == "*\n"
