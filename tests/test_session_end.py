"""Ending a session never answers what is on its screen (`session_end.py`).

Measured 2026-12-07: a Claude session waiting on a "Do you want to proceed?"
approval for `npm run dev` was deleted, the stop typed `/exit` and Enter into it,
the Enter picked the dialog's default "Yes", and the dev server started as the
session died and outlived it. Exit keys are input, and the CLI reads them as input
in whatever state it is in, so they are typed only when delivery readiness proves
the CLI is at an empty prompt - and then by the daemon, through the session's one
terminal writer, under the verdict's write condition. Everything else is a hard
stop that types nothing, and the PTY owner is only ever asked for a hard stop.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any, cast

import pytest

from swe_mux import app_keys as keys
from swe_mux.composer_input import ComposerScreenReading, note_unsubmitted_delivery
from swe_mux.delivery_readiness import DeliveryReadinessTracker
from swe_mux.event_bus import EventBus
from swe_mux.models import MuxEvent, SessionRecord
from swe_mux.routes import terminal as terminal_routes
from swe_mux.session import Session, SessionManager
from swe_mux.session_end import EndDecision, decide_end_mode
from tests.support.detection_replay import ReplaySession, VirtualClock

CLAUDE_EXIT = "/exit\r"
# The screen rules classify this as `approval` before any lifecycle evidence says so
# (`test_delivery_readiness_interject.py`).
APPROVAL_SCREEN = b"\x1b[?1049h\r\n  Do you want to proceed?\r\n  enter to confirm\r\n"
WORKING_SCREEN = b"\x1b[?1049h\r\n  Thinking... (esc to interrupt)\r\n"


def _event(event_type: str, **payload: Any) -> MuxEvent:
    return MuxEvent(
        ts=time.time(),
        session_id="replay-session",
        source="transcript",
        type=event_type,
        payload=payload,
    )


def _idle_claude() -> tuple[ReplaySession, DeliveryReadinessTracker]:
    """A Claude session whose turn completed and which nothing has touched since."""
    clock = VirtualClock()
    session = ReplaySession("claude", clock)
    tracker = DeliveryReadinessTracker(clock=clock.monotonic)
    session.record.parser_status = "ready"
    session.screen.feed(b"\x1b[?1049h")
    tracker.observe(_event("turn_started"), session)
    tracker.observe(_event("turn_ended", outcome="completed"), session)
    clock.advance(5.0)
    cast(Any, session).pty = SimpleNamespace(graceful_exit=CLAUDE_EXIT)
    return session, tracker


def _decide(session: Any, tracker: DeliveryReadinessTracker) -> EndDecision:
    return decide_end_mode(
        session, readiness=lambda target: tracker.evaluate(target, record_metrics=False)
    )


# --------------------------------------------------------------- the decision


def test_an_idle_session_at_an_empty_prompt_may_be_sent_its_exit_keys() -> None:
    session, tracker = _idle_claude()
    decision = _decide(session, tracker)
    assert decision.graceful
    assert decision.reason == "at_empty_prompt"
    assert decision.delivery_state == "safe"
    # The write carries what the verdict relied on, exactly as a queue delivery does.
    assert decision.condition is not None
    assert decision.condition.input_revision == session.input_revision


@pytest.mark.parametrize(
    "awaiting", ["approval", "question", "elicitation", "rate_limit", "authentication"]
)
def test_every_awaiting_session_is_stopped_hard(awaiting: str) -> None:
    """Each of these takes an Enter as its answer, not only an approval."""
    session, tracker = _idle_claude()
    session.record.state = "awaiting"
    session.record.awaiting_reason = cast(Any, awaiting)
    decision = _decide(session, tracker)
    assert decision.mode == "hard"
    assert decision.reason == f"awaiting_{awaiting}"


@pytest.mark.parametrize(
    ("state", "reason"), [("working", "turn_in_progress"), ("starting", "agent_starting")]
)
def test_a_turn_or_launch_in_flight_is_stopped_hard(state: str, reason: str) -> None:
    session, tracker = _idle_claude()
    session.record.state = cast(Any, state)
    session.scrollback.data = WORKING_SCREEN
    assert _decide(session, tracker) == EndDecision.hard(reason, state=state)


def test_a_dialog_on_screen_wins_over_lifecycle_evidence_that_has_not_caught_up() -> None:
    """Approval stabilization holds `awaiting` back for seconds after the dialog is
    painted; the screen already says what the Enter would answer."""
    session, tracker = _idle_claude()
    session.scrollback.data = APPROVAL_SCREEN
    decision = _decide(session, tracker)
    assert decision.mode == "hard"
    assert decision.reason == "screen_approval"
    assert decision.screen == "approval"


def test_a_draft_in_the_composer_is_not_submitted_with_exit_appended() -> None:
    session, tracker = _idle_claude()
    session.screen_reading = ComposerScreenReading("draft", 11, 400, "replay-stream")
    decision = _decide(session, tracker)
    assert decision.mode == "hard"
    assert decision.reason == "composer_holds_draft"


def test_an_unsubmitted_delivery_in_the_composer_is_stopped_hard() -> None:
    session, tracker = _idle_claude()
    note_unsubmitted_delivery(session, "message-1", 16, time.time())
    decision = _decide(session, tracker)
    assert decision.mode == "hard"
    assert decision.reason == "unsubmitted_delivery_in_composer"


def test_a_shell_has_no_prompt_evidence_and_is_stopped_hard() -> None:
    """`exit` typed while a script waits at `Read-Host` or `[Y/n]` answers it."""
    session, tracker = _idle_claude()
    session.record.backend = "shell"
    session.record.state = "running"
    assert _decide(session, tracker).reason == "no_prompt_evidence"


def test_a_remote_terminal_is_stopped_hard() -> None:
    session, tracker = _idle_claude()
    session.record.runtime_boundary = "remote"
    assert _decide(session, tracker).reason == "terminal_boundary_not_local"


def test_without_readiness_nothing_proves_an_empty_prompt() -> None:
    session, _tracker = _idle_claude()
    assert decide_end_mode(session, readiness=None).reason == "readiness_unavailable"

    def broken(_session: Any) -> dict[str, Any]:
        raise RuntimeError("tracker failed")

    assert decide_end_mode(session, readiness=broken).reason == "readiness_failed"


def test_no_exit_sequence_means_nothing_to_type() -> None:
    session, tracker = _idle_claude()
    cast(Any, session).pty = SimpleNamespace(graceful_exit="")
    assert _decide(session, tracker).reason == "no_exit_sequence"


# ------------------------------------------------- the stop, through the manager


class ExitingPty:
    """A PTY whose CLI exits when it reads its exit sequence, as an idle CLI does.

    ``stop`` behaves as `PtyHost.stop` does, including typing the exit keys itself
    on a graceful stop, so a test that asserts nothing was typed would catch the
    PTY owner being asked for one.
    """

    def __init__(self, *, exits_on_keys: bool = True, on_exit: Any = None) -> None:
        self.graceful_exit = CLAUDE_EXIT
        self.writes: list[Any] = []
        self.stops: list[bool] = []
        self.alive = True
        self.exits_on_keys = exits_on_keys
        self.on_exit = on_exit

    def write(self, data: Any) -> None:
        self.writes.append(data)
        if self.exits_on_keys and data == self.graceful_exit:
            self.alive = False
            if self.on_exit is not None:
                self.on_exit()

    def resize(self, cols: int, rows: int) -> None:
        del cols, rows

    def isalive(self) -> bool:
        return self.alive

    def stop(self, *, graceful: bool = True, timeout: float = 2.0) -> None:
        del timeout
        self.stops.append(graceful)
        if graceful and self.alive:
            self.write(self.graceful_exit)
        self.alive = False


def _claude_session(
    pty: ExitingPty, *, state: str = "idle", awaiting: str | None = None
) -> Session:
    record = SessionRecord(
        "end-session",
        "claude-end",
        "project",
        "claude",
        "native-end",
        ".",
        "claude.exe",
        [],
        state=cast(Any, state),
        awaiting_reason=cast(Any, awaiting),
        agent_run_id="run-1",
    )
    return Session(record, cast(Any, pty), cast(Any, SimpleNamespace()), 64 * 1024, "secret")


def _safe_verdict(session: Any) -> dict[str, Any]:
    """What delivery readiness answers for a CLI parked at an empty prompt."""
    return {
        "delivery_state": "safe",
        "reasons": ["all_required_evidence_positive"],
        "evidence": {"pty_state": "idle", "input_revision": session.input_revision},
    }


def _manager(
    monkeypatch: pytest.MonkeyPatch, session: Session, readiness: Any = _safe_verdict
) -> tuple[SessionManager, list[str]]:
    manager = SessionManager(
        {},
        cast(Any, SimpleNamespace()),
        cast(Any, SimpleNamespace()),
        cast(Any, SimpleNamespace()),
        1024,
        "http://127.0.0.1:1",
    )
    manager.sessions[session.record.id] = session
    manager.end_readiness = readiness
    ended: list[str] = []

    async def mark_ended(target: Session, reason: str) -> None:
        # The teardown proper (history, recovery, events) is not what this pins.
        ended.append(reason)
        target.record.state = "exited"

    monkeypatch.setattr(manager, "_mark_ended", mark_ended)
    return manager, ended


@pytest.mark.asyncio
async def test_deleting_a_session_awaiting_approval_types_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reproduction: the stop must not reach the dialog with a single byte."""
    pty = ExitingPty()
    session = _claude_session(pty, state="awaiting", awaiting="approval")
    manager, ended = _manager(monkeypatch, session)

    decision = await manager.stop(session.record.id)

    assert decision.mode == "hard"
    assert decision.reason == "awaiting_approval"
    assert pty.writes == []
    assert pty.stops == [False]
    assert session.stop_decision == decision
    assert ended == ["killed"]


@pytest.mark.asyncio
async def test_an_idle_session_still_gets_its_graceful_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pty = ExitingPty()
    session = _claude_session(pty)
    manager, ended = _manager(monkeypatch, session)
    revision_before = session.input_revision

    decision = await manager.stop(session.record.id)

    assert decision.graceful
    # Typed once, by the daemon through the terminal writer (so it is accounted as
    # input), and the PTY owner is asked only for the hard teardown afterwards.
    assert pty.writes == [CLAUDE_EXIT]
    assert session.input_revision == revision_before + 1
    assert pty.stops == [False]
    assert ended == ["killed"]


@pytest.mark.asyncio
async def test_input_that_lands_after_the_verdict_refuses_the_exit_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A keystroke the verdict did not see - one still on its way from the terminal
    gateway, say - must not have `/exit` appended to it."""
    pty = ExitingPty()
    session = _claude_session(pty)

    def stale_verdict(target: Any) -> dict[str, Any]:
        verdict = _safe_verdict(target)
        verdict["evidence"]["input_revision"] = target.input_revision - 1
        return verdict

    manager, _ended = _manager(monkeypatch, session, readiness=stale_verdict)

    decision = await manager.stop(session.record.id)

    assert decision.mode == "hard"
    assert decision.reason == "exit_keys_refused_input_revision_moved"
    assert pty.writes == []
    assert pty.stops == [False]


@pytest.mark.asyncio
async def test_a_cli_that_ignores_its_exit_keys_is_hard_stopped_after_the_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("swe_mux.session.STOP_EXIT_WINDOW_SECONDS", 0.05)
    pty = ExitingPty(exits_on_keys=False)
    session = _claude_session(pty)
    manager, ended = _manager(monkeypatch, session)

    await manager.stop(session.record.id)

    assert pty.writes == [CLAUDE_EXIT]
    assert pty.stops == [False]
    assert ended == ["killed"]


# ------------------------------------------------------- the agent-control end


def _app(manager: SessionManager, *, timeout: float = 5.0) -> Any:
    return {
        keys.SESSIONS: manager,
        keys.CONFIG: SimpleNamespace(session_control_graceful_timeout_s=timeout),
        keys.EVENTS: EventBus(),
    }


@pytest.mark.asyncio
async def test_agent_end_of_a_session_awaiting_approval_sends_no_interrupt_and_no_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The agent-control path used to send Ctrl+C and then the exit keys; an
    approval dialog that does not take Ctrl+C as a dismissal took the Enter."""
    pty = ExitingPty()
    session = _claude_session(pty, state="awaiting", awaiting="approval")
    manager, ended = _manager(monkeypatch, session)

    result = await terminal_routes._end_session_gracefully(_app(manager), session, "agent_ended")

    assert result["graceful"] is False
    assert result["mode_reason"] == "awaiting_approval"
    assert result["reason"] == "agent_ended"
    assert pty.writes == []
    assert pty.stops == [False]
    assert ended == ["agent_ended"]


@pytest.mark.asyncio
async def test_agent_end_of_an_idle_session_types_only_the_exit_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_holder: list[Session] = []

    def exited() -> None:
        session_holder[0].record.state = "exited"

    pty = ExitingPty(on_exit=exited)
    session = _claude_session(pty)
    session_holder.append(session)
    manager, ended = _manager(monkeypatch, session)

    result = await terminal_routes._end_session_gracefully(_app(manager), session, "agent_ended")

    assert result["graceful"] is True
    assert result["mode_reason"] == "at_empty_prompt"
    # No interrupt first: there is no turn to interrupt at an empty prompt.
    assert pty.writes == [CLAUDE_EXIT]
    # The CLI exited on its keys, so no stop was needed, and the exit event will
    # say how it ended.
    assert pty.stops == []
    assert ended == []
    assert session.stop_decision is not None and session.stop_decision.graceful


@pytest.mark.asyncio
async def test_agent_end_falls_back_to_a_hard_stop_without_retyping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pty = ExitingPty(exits_on_keys=False)
    session = _claude_session(pty)
    manager, ended = _manager(monkeypatch, session)
    monkeypatch.setattr(terminal_routes, "_GRACEFUL_POLL_SECONDS", 0.01)

    result = await terminal_routes._end_session_gracefully(
        _app(manager, timeout=0.05), session, "agent_ended"
    )

    assert result["graceful"] is False
    assert result["mode_reason"] == "graceful_exit_timed_out"
    assert pty.writes == [CLAUDE_EXIT]
    assert pty.stops == [False]
    assert ended == ["agent_ended"]


@pytest.mark.asyncio
async def test_a_self_end_waits_for_its_own_turn_to_finish_before_typing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An agent ending itself is mid-turn by definition; it is let back to its
    prompt, and nothing is typed while it is still working."""
    session_holder: list[Session] = []

    def exited() -> None:
        session_holder[0].record.state = "exited"

    pty = ExitingPty(on_exit=exited)
    session = _claude_session(pty, state="working")
    session_holder.append(session)
    manager, _ended = _manager(monkeypatch, session)
    monkeypatch.setattr(terminal_routes, "_GRACEFUL_POLL_SECONDS", 0.0)
    decided = manager.end_decision
    writes_while_working: list[list[Any]] = []

    def end_decision(target: Session) -> EndDecision:
        if target.record.state == "working":
            writes_while_working.append(list(pty.writes))
            if len(writes_while_working) == 3:
                target.record.state = "idle"  # its turn ends while the end waits
        return decided(target)

    monkeypatch.setattr(manager, "end_decision", end_decision)

    result = await terminal_routes._end_session_gracefully(
        _app(manager), session, "agent_ended", await_prompt=True
    )

    assert writes_while_working == [[], [], []]
    assert result["graceful"] is True
    assert pty.writes == [CLAUDE_EXIT]
    assert pty.stops == []
