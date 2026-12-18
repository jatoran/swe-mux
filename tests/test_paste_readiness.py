"""A prompt is pasted only into a CLI that can take it, and what arrived is checked.

Two halves of one failure. On 2026-12-18 a prompt queued into a Codex pane that had just been
reopened reached the model without its first 35 characters or any of its line breaks, and the
model answered correctly, so nothing said so. The first half is the wait for the CLI to take
its terminal over (`cli_startup.py`), the second the comparison of what the CLI reports with
what was sent (`prompt_arrival.py`).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from swe_mux.agent_messaging import AgentMessagingService
from swe_mux.cli_startup import (
    PASTE_MODE_DEADLINE_SECONDS,
    PASTE_MODE_SETTLE_SECONDS,
    CliStartup,
)
from swe_mux.delivery_readiness import DeliveryReadinessTracker
from swe_mux.event_bus import EventBus
from swe_mux.prompt_arrival import (
    END_LOST,
    INTACT,
    LINE_BREAKS_LOST,
    MIDDLE_LOST,
    START_LOST,
    SentPrompt,
    compare,
    note_received,
)
from swe_mux.prompt_queue import SUBMIT_SEQUENCE
from tests.support.detection_replay import ReplaySession, VirtualClock
from tests.support.settle import until
from tests.test_prompt_queue import Harness, live_session

SENT = (
    '[swe-mux] Agent session "claude-0c37ba" (65eba3d2-9172-42dc-b80b-29ec9979a408) reopened '
    "this conversation and left the message below. It is not from the operator.\n\n"
    "You were ended and have been reopened, as a test. Run no commands. Reply with the code "
    "word again, in upper case, followed by the word RESUMED."
)


# ------------------------------------------------------------------ the startup


def test_a_cli_is_ready_a_settle_after_it_turns_paste_mode_on() -> None:
    startup = CliStartup(100.0)
    assert startup.note(None, 101.0) is False
    assert startup.ready(119.0) is False, "a slow start is not a ready one"
    assert startup.note(True, 120.0) is True
    assert startup.note(True, 121.0) is False, "it came on once"
    assert startup.ready(120.0 + PASTE_MODE_SETTLE_SECONDS - 0.1) is False
    assert startup.ready(120.0 + PASTE_MODE_SETTLE_SECONDS) is True


def test_a_cli_that_hands_over_to_its_next_screen_starts_the_count_again() -> None:
    startup = CliStartup(0.0)
    startup.note(True, 3.0)
    startup.note(False, 6.0)
    assert startup.ready(3.0 + PASTE_MODE_SETTLE_SECONDS) is False
    assert startup.note(True, 12.0) is True
    assert startup.ready(12.0 + PASTE_MODE_SETTLE_SECONDS) is True


def test_once_started_a_cli_stays_started() -> None:
    """A later switch is the CLI's own business, an external editor for one."""
    startup = CliStartup(0.0)
    startup.note(True, 3.0)
    assert startup.ready(20.0)
    startup.note(False, 21.0)
    assert startup.ready(21.0)


def test_a_cli_that_never_announces_itself_does_not_hold_its_messages_for_good() -> None:
    startup = CliStartup(0.0)
    assert startup.ready(PASTE_MODE_DEADLINE_SECONDS - 1) is False
    assert startup.ready(PASTE_MODE_DEADLINE_SECONDS) is True


# --------------------------------------------------------------------- the gate


def _reopened(startup: CliStartup | None) -> tuple[ReplaySession, DeliveryReadinessTracker, Any]:
    """A pane just reopened on a conversation whose saved transcript ends at rest."""
    clock = VirtualClock()
    session = ReplaySession("codex", clock)
    tracker = DeliveryReadinessTracker(clock=clock.monotonic)
    session.record.state = "idle"
    session.record.parser_status = "ready"
    session.observation_state["catchup_settled"] = {
        "records": 12, "input_revision": 0, "screen": "normal",
    }
    cast(Any, session).cli_startup = startup
    tracker.evaluate(cast(Any, session))
    return session, tracker, clock


def test_a_reopened_pane_holds_its_messages_until_the_cli_is_ready() -> None:
    clock = VirtualClock()
    startup = CliStartup(clock.monotonic())
    session, tracker, clock = _reopened(startup)
    clock.advance(5.0)
    held = tracker.evaluate(cast(Any, session))
    # Everything else is satisfied, which is how the damaged message was let through.
    assert held["delivery_state"] == "blocked"
    assert held["reasons"] == ["agent_still_starting"]

    startup.note(True, clock.monotonic())
    clock.advance(PASTE_MODE_SETTLE_SECONDS + 0.1)
    assert tracker.evaluate(cast(Any, session))["delivery_state"] == "safe"


def test_a_session_adopted_already_running_is_not_asked_to_start_again() -> None:
    """The switch may be long gone from what was kept of its output."""
    session, tracker, clock = _reopened(None)
    clock.advance(5.0)
    assert tracker.evaluate(cast(Any, session))["delivery_state"] == "safe"


# --------------------------------------------------------------- what arrived


def test_the_message_that_started_this_is_called_what_it_was() -> None:
    received = SENT.replace("\n\n", "")[35:]
    assert compare(SENT, received) == START_LOST


@pytest.mark.parametrize(
    ("received", "verdict"),
    [
        (SENT, INTACT),
        (SENT.replace("\n", "\r\n"), INTACT),
        (f'<pasted_content id="6b18">\n{SENT}\n</pasted_content id="6b18">', INTACT),
        (SENT.replace("\n\n", "\n"), INTACT),
        (SENT.replace("\n\n", ""), LINE_BREAKS_LOST),
        (SENT.replace("\n\n", " "), LINE_BREAKS_LOST),
        (SENT[:200], END_LOST),
        (SENT[:100] + SENT[180:], MIDDLE_LOST),
        # Not matched is not damaged: a placeholder, or a person's own prompt first.
        ("[Pasted Content 331 chars]", None),
        ("also, check the build", None),
        ("", None),
    ],
)
def test_damage_is_named_only_on_evidence(received: str, verdict: str | None) -> None:
    assert compare(SENT, received) == verdict


def test_a_command_is_not_expected_to_come_back_as_typed() -> None:
    assert compare("/compact keep the plan", "compacted") is None


def test_another_prompt_first_leaves_the_wait_standing() -> None:
    heard: list[str] = []
    session = SimpleNamespace(sent_prompt=SentPrompt(SENT, 100.0, heard.append))
    note_received(session, "also, check the build", 50.0)
    assert not heard and session.sent_prompt is not None
    note_received(session, SENT, 51.0)
    assert heard == [INTACT] and session.sent_prompt is None


def test_a_report_that_comes_too_late_is_not_matched() -> None:
    heard: list[str] = []
    session = SimpleNamespace(sent_prompt=SentPrompt(SENT, 100.0, heard.append))
    note_received(session, SENT, 100.0)
    assert not heard and session.sent_prompt is None


async def test_the_clis_own_report_reaches_the_comparison() -> None:
    from swe_mux.observation import apply_hook_observation

    heard: list[str] = []
    session = cast(Any, ReplaySession("codex"))
    session.record.parser_status = "ready"
    session.sent_prompt = SentPrompt(SENT, float("inf"), heard.append)
    await apply_hook_observation(
        session, "UserPromptSubmit", {"prompt": SENT.replace("\n\n", "")}, EventBus()
    )
    assert heard == [LINE_BREAKS_LOST]


# ------------------------------------------------------------ what is recorded


@pytest.mark.parametrize(
    ("received", "arrival"),
    [(SENT, INTACT), (SENT.replace("\n\n", ""), LINE_BREAKS_LOST)],
    ids=["intact", "damaged"],
)
async def test_how_a_message_arrived_is_recorded_for_its_sender(
    tmp_path: Path, received: str, arrival: str
) -> None:
    target = live_session("s1")
    harness = Harness(tmp_path, target, live_session("s2"), takes_submit_on=1)
    write = harness.service._write

    async def reporting_write(session: Any, data: str, *, condition: Any = None) -> None:
        await write(session, data, condition=condition)
        if data == SUBMIT_SEQUENCE:
            # A hook is quicker than the wait for a turn, so it lands inside the submit.
            note_received(session, received, 0.0)

    harness.service._write = reporting_write
    try:
        message = await harness.service.enqueue(
            target_session_id="s1", body=SENT, sender_kind="agent", sender_id="s2",
            origin_session_id="s2",
        )
        assert message["arrival"] is None
        result = await harness.service.send_next(message["id"], revision=1)
        assert result["submit_confirmed"] is True and target.sent_prompt is None
        await until(lambda: not harness.service._arrivals)

        stored = await harness.store.message(message["id"])
        assert stored is not None
        assert (stored["state"], stored["arrival"]) == ("sent", arrival)
        messaging = AgentMessagingService.__new__(AgentMessagingService)
        messaging.queue = harness.service
        status = await messaging.message_status(harness.manager.sessions["s2"], message["id"])
        assert status["status"] == "delivered" and status["arrival"] == arrival
        assert ("damaged" in status.get("note", "")) is (arrival != INTACT)
        # A damaged one refreshes the Queue tab, which has already drawn it as sent.
        assert len(harness.writes) == 2, "nothing is sent a second time"
    finally:
        await harness.service.stop()
        harness.store.close()


async def test_a_prompt_left_in_the_composer_is_not_waited_for(tmp_path: Path) -> None:
    """A person may finish it by hand, and what they send is not what was sent."""
    target = live_session("s1")
    harness = Harness(tmp_path, target)
    try:
        message = await harness.service.enqueue(target_session_id="s1", body=SENT)
        result = await harness.service.send_next(message["id"], revision=1)
        assert result["submit_confirmed"] is False
        assert target.sent_prompt is None
    finally:
        harness.store.close()
