"""A turn end read off the screen must never end, or speak for, a turn still running.

Codex 0.177 shows its idle footer ("? for shortcuts") for the whole of a turn and
repaints only the cells that change, so the "esc to interrupt" it drew earlier falls
behind that footer in the output stream. Together with a stall clock that measured time
in state, that ended 1,239 running Codex turns in a month: every one the archive could
check. 21 queued messages were typed into turns that had not finished.

These tests hold the three things that stop it (the transcript outranks the screen, the
backstop waits for real silence, a moving pane is not an idle one) and the fourth that
makes a wrong guess harmless.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any

import pytest

from swe_mux.delivery_readiness import DeliveryReadinessTracker
from swe_mux.event_bus import EventBus, ended_on_screen_reading
from swe_mux.harness import HARNESSES
from swe_mux.models import MuxEvent
from swe_mux.push import notification_classification
from swe_mux.session import (
    STATE_WATCHDOG_PTY_STUCK_SECONDS,
    STATE_WATCHDOG_REPAINT_QUIET_SECONDS,
    STATUS_HEALTH_CONTRADICTED_IDLE_ALARM,
    fleet_status_health,
    open_turn_is_proven,
    pty_tail_explain,
    session_silence_seconds,
    watchdog_decision,
    withhold_idle_while_repainting,
)
from tests.support.detection_replay import DetectionReplay

# The bytes a working Codex 0.178 pane ends with, captured live 2026-12-18: the status
# line drawn whole, the footer redrawn after it, then only spinner dots and digits.
CODEX_WORKING_TAIL = (
    "Editing control logic (11m 02s \u2022 esc to interrupt) \u00b7 1 background terminal running\n"
    "GPT-6.3-Astra xhigh \u00b7 Context 78% used \u00b7 weekly 66% left\n"
    "? for shortcuts \u26a0 3 warnings \u00b7 f2 to view 3 \u2022 \u2022 \u2022 4 \u2022 \u2022"
)

TASK_STARTED = {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}}
TOOL_CALL = {
    "type": "response_item",
    "payload": {"type": "custom_tool_call", "name": "exec", "call_id": "c1"},
}
TOOL_OUTPUT = {
    "type": "response_item",
    "payload": {"type": "custom_tool_call_output", "call_id": "c1", "output": "ok"},
}
REASONING = {"type": "response_item", "payload": {"type": "reasoning"}}
TASK_COMPLETE = {
    "type": "event_msg",
    "payload": {"type": "task_complete", "turn_id": "t1", "duration_ms": 400_000},
}


async def _step(replay: DetectionReplay, kind: str, **fields: Any) -> None:
    await replay.step({"kind": kind, **fields})


async def _working_codex(replay: DetectionReplay, *, provisional: bool = False) -> None:
    """A Codex turn mid-flight, showing what Codex shows while it works."""
    replay.session.transcript_provisional = provisional
    for record in (TASK_STARTED, TOOL_CALL, TOOL_OUTPUT):
        await _step(replay, "transcript", record=record)
    await _step(replay, "pty_tail", data=CODEX_WORKING_TAIL)
    assert replay.session.record.state == "working"


async def _guessed_idle(replay: DetectionReplay) -> None:
    """The same turn, wrongly ended from the screen.

    Reached through the one opening left: a transcript not yet proven to be this
    pane's, a minute of silence, and a pane that stopped repainting.
    """
    await _working_codex(replay, provisional=True)
    await _step(replay, "timer", seconds=STATE_WATCHDOG_PTY_STUCK_SECONDS + 1)
    await _step(replay, "watchdog")
    assert replay.session.record.state == "idle"


# --- the screen may not end a turn the transcript proves open ------------------------


def test_the_captured_screen_is_one_the_classifier_misreads() -> None:
    # The premise. If a rule change ever reads this as `working`, the tests below stop
    # exercising the hazard and need a new capture.
    assert pty_tail_explain(CODEX_WORKING_TAIL, backend="codex")["outcome"] == "idle"


async def test_an_open_codex_turn_survives_any_length_of_silence() -> None:
    # A model writing a long patch reports nothing on any channel until it is done.
    replay = DetectionReplay("codex")
    await _working_codex(replay)
    for _ in range(20):
        await _step(replay, "timer", seconds=STATE_WATCHDOG_PTY_STUCK_SECONDS)
        await _step(replay, "watchdog")
        assert replay.session.record.state == "working"
    assert replay.session.watchdog_recoveries == 0


async def test_the_real_end_still_lands_after_that_silence() -> None:
    replay = DetectionReplay("codex")
    await _working_codex(replay)
    await _step(replay, "timer", seconds=600)
    await _step(replay, "watchdog")
    await _step(replay, "transcript", record=TASK_COMPLETE)
    assert replay.session.record.state == "idle"
    assert replay.session.record.last_turn_ms == 400_000


@pytest.mark.parametrize(
    ("backend", "verdict", "provisional", "stale_since", "proven"),
    [
        ("codex", "open", False, None, True),
        # Not measured to close every turn, so an open tail is only a missing end.
        ("claude", "open", False, None, False),
        ("omp", "open", False, None, False),
        ("shell", "open", False, None, False),
        # No evidence either way, and evidence of the opposite.
        ("codex", "unknown", False, None, False),
        ("codex", "ended", False, None, False),
        (None, "open", False, None, False),
        # Open, but perhaps not this pane's conversation.
        ("codex", "open", True, None, False),
        ("codex", "open", False, 1.0, False),
    ],
)
def test_what_counts_as_proof_that_a_turn_is_open(
    backend: Any, verdict: str, provisional: bool, stale_since: float | None, proven: bool
) -> None:
    session = SimpleNamespace(
        record=SimpleNamespace(backend=backend, observation_stale_since=stale_since),
        transcript_provisional=provisional,
    )
    assert open_turn_is_proven(session, verdict) is proven


def test_only_a_measured_harness_claims_these_traits() -> None:
    # Claiming either without measuring the CLI is how a missed end becomes permanent.
    assert [n for n, h in HARNESSES.items() if h.transcript_closes_every_turn] == ["codex"]
    assert [n for n, h in HARNESSES.items() if h.repaints_while_working] == ["codex"]


# --- the backstop waits for silence, not for a long turn -----------------------------


def test_time_in_state_alone_never_ends_a_turn() -> None:
    def decide(**clocks: Any) -> str:
        return watchdog_decision("working", tail_verdict="open", pty_state="idle", **clocks)

    hour = 3600.0
    assert decide(stalled_seconds=hour, silent_seconds=5.0) == "none"
    # A caller without an evidence clock gets no recovery rather than a wrong one.
    assert decide(stalled_seconds=hour) == "none"
    assert decide(stalled_seconds=hour, silent_seconds=hour) == "force_idle_pty"
    assert decide(stalled_seconds=hour, silent_seconds=hour, open_turn_proven=True) == "none"


@pytest.mark.parametrize(
    "newest",
    ["last_state_change_ts", "last_evidence_ts", "last_turn_hook_ts", "transcript_growth_ts"],
)
def test_silence_is_measured_from_the_newest_evidence_of_any_kind(newest: str) -> None:
    stamps: dict[str, float] = {
        "last_state_change_ts": 1_000.0,
        "last_evidence_ts": 1_000.0,
        "last_turn_hook_ts": 1_000.0,
        "transcript_growth_ts": 1_000.0,
    }
    stamps[newest] = 1_090.0
    assert session_silence_seconds(SimpleNamespace(**stamps), 1_100.0) == 10.0


async def test_a_busy_claude_turn_is_not_ended_for_being_long() -> None:
    # The clock was wrong for every harness; Claude was spared only where its own
    # published `busy` vetoed the screen.
    replay = DetectionReplay("claude")
    await _step(replay, "hook", event="UserPromptSubmit", payload={"prompt": "go"})
    await _step(replay, "pty_tail", data="> \n? for shortcuts")
    for _ in range(12):
        await _step(replay, "timer", seconds=20)
        await _step(replay, "hook", event="PostToolUse", payload={"tool_name": "Bash"})
        await _step(replay, "hook", event="PreToolUse", payload={"tool_name": "Bash"})
        await _step(replay, "watchdog")
        assert replay.session.record.state == "working"
    await _step(replay, "timer", seconds=STATE_WATCHDOG_PTY_STUCK_SECONDS + 1)
    await _step(replay, "watchdog")
    assert replay.session.record.state == "idle"


# --- a pane that is still moving is not an idle pane ---------------------------------


def test_an_idle_looking_codex_screen_is_undecided_while_it_repaints() -> None:
    raw = pty_tail_explain(CODEX_WORKING_TAIL, backend="codex")
    session = SimpleNamespace(record=SimpleNamespace(backend="codex", last_activity_ts=100.0))

    moving = withhold_idle_while_repainting(raw, session, 101.0)
    assert (moving["outcome"], moving["outcome_source"]) == ("uninformative", "output_repainting")
    # The raw reading stays visible for an incident, and the shared cache entry the
    # explanation came from is not rewritten.
    assert moving["screen_outcome"] == "idle"
    assert raw["outcome"] == "idle"

    quiet = withhold_idle_while_repainting(
        raw, session, 100.0 + STATE_WATCHDOG_REPAINT_QUIET_SECONDS
    )
    assert quiet["outcome"] == "idle"


def test_output_never_changes_any_other_reading() -> None:
    codex = SimpleNamespace(record=SimpleNamespace(backend="codex", last_activity_ts=100.0))
    for outcome in ("working", "approval", "unknown", "uninformative"):
        explanation = {"outcome": outcome, "outcome_source": "screen"}
        assert withhold_idle_while_repainting(explanation, codex, 100.0) is explanation
    # Typing echoes on a harness whose working pane is not known to keep moving.
    claude = SimpleNamespace(record=SimpleNamespace(backend="claude", last_activity_ts=100.0))
    idle = {"outcome": "idle", "outcome_source": "screen"}
    assert withhold_idle_while_repainting(idle, claude, 100.0) is idle


async def test_a_repainting_pane_is_not_ended_even_without_a_usable_transcript() -> None:
    replay = DetectionReplay("codex")
    await _working_codex(replay, provisional=True)
    for _ in range(60):
        await _step(replay, "timer", seconds=5)
        await _step(replay, "pty_output")
        await _step(replay, "watchdog")
    assert replay.session.record.state == "working"
    # Once it stops moving, the recovery that exists for this case still works.
    await _step(replay, "timer", seconds=STATE_WATCHDOG_REPAINT_QUIET_SECONDS)
    await _step(replay, "watchdog")
    assert replay.session.record.state == "idle"


# --- a guess that was wrong does no harm ---------------------------------------------


@pytest.mark.parametrize("record", [TOOL_CALL, TOOL_OUTPUT, REASONING])
async def test_work_in_the_same_turn_takes_a_guessed_end_back(record: dict[str, Any]) -> None:
    replay = DetectionReplay("codex")
    await _guessed_idle(replay)
    started_at = replay.session.observation_state["inferred_close"]["turn_started_at"]
    await _step(replay, "timer", seconds=30)
    await _step(replay, "transcript", record=record)

    session = replay.session
    assert session.record.state == "working"
    assert session.record.active_turn_id == "t1"
    # Aged from when the work began, not from the mistake.
    assert session.record.turn_started_at == started_at
    assert session.status_health_counters["inferred_idle_contradicted"] == 1
    entry = next(
        e for e in session.state_transitions if e["kind"] == "inferred_idle_contradicted"
    )
    assert entry["idle_seconds"] == pytest.approx(30.0)
    assert entry["turn_id"] == "t1"


async def test_a_guessed_end_is_not_counted_twice_into_worked_time() -> None:
    replay = DetectionReplay("codex")
    await _guessed_idle(replay)
    assert replay.session.record.worked_ms > 0
    await _step(replay, "transcript", record=TOOL_CALL)
    assert replay.session.record.worked_ms == 0
    await _step(replay, "transcript", record=TASK_COMPLETE)
    assert replay.session.record.worked_ms == 400_000


async def test_the_next_prompt_is_not_mistaken_for_the_old_turn() -> None:
    replay = DetectionReplay("codex")
    await _guessed_idle(replay)
    await _step(replay, "timer", seconds=30)
    await _step(
        replay,
        "transcript",
        record={"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t2"}},
    )
    session = replay.session
    assert session.record.active_turn_id == "t2"
    assert session.record.turn_started_at == replay.clock.wall()
    assert "inferred_idle_contradicted" not in session.status_health_counters
    assert "inferred_close" not in session.observation_state


async def test_nothing_is_delivered_on_a_guess_until_the_agent_reports_the_end() -> None:
    replay = DetectionReplay("codex")
    await _guessed_idle(replay)
    await _step(replay, "timer", seconds=30)
    guessed = replay.readiness.evaluate(replay.session)
    assert guessed["delivery_state"] == "unknown"
    assert "turn_end_unproven" in guessed["reasons"]

    await _step(replay, "transcript", record=TASK_COMPLETE)
    await _step(replay, "timer", seconds=5)
    reported = replay.readiness.evaluate(replay.session)
    assert reported["delivery_state"] == "safe", reported["reasons"]
    # A confirmation is not a misread screen, so it does not move the alarm.
    assert "inferred_idle_contradicted" not in replay.session.status_health_counters


async def test_the_agents_own_report_is_heard_within_the_merge_window() -> None:
    """Two reports of one boundary merge within two seconds. A guess and the agent's
    own report are different facts, and merging them would lose the second - leaving
    delivery waiting for an end that had already been announced."""
    bus = EventBus()
    queue = bus.subscribe()
    for source in ("watchdog-pty", "transcript", "hook"):
        await bus.emit("turn_ended", session_id="s1", source=source, turn_id="t1", turn_epoch=1)
    heard = [queue.get_nowait().source for _ in range(queue.qsize())]
    assert heard == ["watchdog-pty", "transcript"]


def test_the_clis_own_idle_state_settles_a_guess() -> None:
    def verdict(cli_status: str | None) -> list[str]:
        replay = DetectionReplay("claude")
        replay.session.cli_state = {"status": cli_status} if cli_status else None
        tracker = DeliveryReadinessTracker(clock=replay.clock.monotonic)
        tracker.observe(
            MuxEvent(0.0, replay.session.record.id, "watchdog-pty", "turn_ended", {}),
            replay.session,  # type: ignore[arg-type]
        )
        replay.clock.advance(10)
        return list(tracker.evaluate(replay.session)["reasons"])  # type: ignore[arg-type]

    assert "turn_end_unproven" in verdict(None)
    assert "turn_end_unproven" in verdict("busy")
    assert "turn_end_unproven" not in verdict("idle")


def test_a_guess_is_not_announced_as_a_finished_turn() -> None:
    def classify(source: str) -> Any:
        return notification_classification(MuxEvent(0.0, "s1", source, "turn_ended", {}))

    guessed = classify("watchdog-pty")
    assert guessed.note is None
    assert (guessed.outcome, guessed.reason) == ("suppressed", "turn_end_unproven")
    # An end the agent wrote down itself is announced, whoever read it.
    for source in ("hook", "transcript", "watchdog"):
        assert classify(source).note is not None, source


def test_only_the_screen_makes_an_end_a_guess() -> None:
    def ended(source: str, kind: str = "turn_ended") -> bool:
        return ended_on_screen_reading(MuxEvent(time.time(), "s1", source, kind, {}))

    assert ended("watchdog-pty")
    assert not ended("watchdog")
    assert not ended("transcript")
    assert not ended("watchdog-pty", "turn_started")


async def test_repeated_wrong_guesses_raise_the_fleet_alarm() -> None:
    sessions = []
    for wrong in range(STATUS_HEALTH_CONTRADICTED_IDLE_ALARM):
        health = fleet_status_health(sessions)
        assert "inferred_idle_contradicted" not in health["alarm_reasons"], wrong
        replay = DetectionReplay("codex")
        await _guessed_idle(replay)
        await _step(replay, "transcript", record=TOOL_CALL)
        sessions.append(replay.session)
    health = fleet_status_health(sessions)
    assert "inferred_idle_contradicted" in health["alarm_reasons"]
    assert (
        health["consolidation_counters"]["inferred_idle_contradicted"]
        == STATUS_HEALTH_CONTRADICTED_IDLE_ALARM
    )
