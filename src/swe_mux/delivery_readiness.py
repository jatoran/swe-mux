from __future__ import annotations

import time
from collections import Counter, deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from .composer_input import ComposerScreenReading, screen_composer_empty, screen_reading_wire
from .event_bus import ended_on_screen_reading
from .harness import HARNESSES
from .models import MuxEvent
from .terminal_core import WriteCondition

DeliveryState = Literal["safe", "blocked", "unknown"]

READINESS_DEBOUNCE_SECONDS = 2.0
TERMINAL_EVIDENCE_MAX_AGE_SECONDS = 10.0
LIFECYCLE_EVIDENCE_MAX_AGE_SECONDS = 5 * 60.0
#: How old a screen verdict a *display* may show while the screen keeps changing:
#: the readiness watcher, the fleet rows and the queue summary. An unchanged screen
#: is always current through the exact-content cache, so this bounds only a screen
#: that is repainting, which is a working agent's spinner almost every time. At 36
#: sessions the watcher alone re-classified every repainting screen every second,
#: the largest GIL consumer in the daemon (`DAEMON_LOAD_ISOLATION.md` items 4, 7).
#: Authorization never reads it: `screen_state` passes zero.
DISPLAY_SCREEN_MAX_AGE_SECONDS = 2.0
# How long a freshly started agent CLI is given before its first prompt may be
# delivered. Measured 2026-07-30 against Claude Code v2.1.220 on this machine:
# the session reports idle at spawn+1.02s (consistently, 9 runs) but a submitted
# line is *silently swallowed* until spawn+~4.5s — the paste lands in the
# composer and only the CR is dropped, so the message sits there looking sent.
# A submit at idle+3.0s failed and at idle+3.5s succeeded, 3/3 either way.
#
# It is a timer because the PTY offers nothing better: output goes quiet from
# spawn+1.0s to spawn+3.4s and only *then* paints the composer (3.4s-4.25s), so
# "the terminal settled" fires inside the swallow window. That deceptive gap is
# also why the status layer's own 1-second startup fallback calls this idle.
#
# The value is ~2.3x the measured boundary and is spent from the tracker's first
# sight of the session, with the ordinary readiness debounce on top. Being early
# means a message the operator believes was delivered was not; being late costs
# a few seconds of "send anyway" on a session nobody has typed in yet.
#
# Since 2026-12-18 it is the floor and no longer the whole guard. The PTY does offer
# something better: the CLI switching bracketed paste on (`cli_startup.py`), which a
# slow host delays and this timer does not notice.
AGENT_FIRST_PROMPT_SETTLE_SECONDS = 8.0


class ReadinessSession(Protocol):
    record: Any
    observation_state: dict[str, Any]
    input_owner: str | None
    input_revision: int
    last_input_event_ts: float
    terminal_mode: str | None
    terminal_mode_updated_at: float
    # Daemon-side screen tracking (`screen_mode.py`). Optional on the protocol so
    # a stand-in without a PTY simply has no daemon evidence.
    screen: Any
    scrollback: Any
    # A queue delivery whose bytes are in this composer and whose Enter the CLI
    # was not seen to take (`composer_input.PendingSubmit`). Read through
    # ``getattr`` so a stand-in that predates it simply has none.
    pending_submit: Any
    # The input-side estimate of unsent composer text (`composer_input.ComposerState`)
    # and the browser's current screen reading of it (`Session.composer_screen`).
    # Both read through ``getattr``: a stand-in without them has no composer evidence.
    composer: Any
    # The startup of a CLI this daemon launched (`cli_startup.CliStartup`), or None.
    # Read through ``getattr`` too.
    cli_startup: Any

    @property
    def attended(self) -> bool:
        """Whether a browser has the terminal open, wherever its core runs
        (`Session.attended`). Read through ``getattr``."""
        ...


@dataclass(slots=True)
class ReadinessMemory:
    run_id: str | None
    phase: str = "unknown"
    reason: str = "no_root_lifecycle_evidence"
    source: str = "none"
    observed_at: float = 0.0
    phase_since: float = 0.0
    input_revision_at_completion: int | None = None
    screen_at_completion: str | None = None
    # The input revision when the current root turn *started*. During a turn
    # `input_revision_at_completion` is deliberately None — the CLI consumed the
    # line the operator submitted, so there is no composer boundary to compare
    # against — which leaves nothing to notice an operator typing a draft while
    # the turn runs. That draft is exactly what a mid-turn write would be pasted
    # on top of, so the interject predicate gets its own boundary.
    input_revision_at_turn_start: int | None = None
    # The last turn end was the watchdog's reading of the screen and nothing more, so
    # the turn may still be running. Cleared by the next boundary of any kind.
    completion_read_from_screen: bool = False
    # Set when this session's own transcript has been read and interpreted, which
    # a live parser status cannot show for a session that has been idle since
    # before the daemon started.
    observation_proven: bool = False
    transition_count: int = 0
    subagent_events: int = 0
    transitions: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=32))


# `screen` is the buffer each CLI draws its prompt in, so that "the screen is not
# showing the agent's prompt" can be evidence at all. Claude Code enters the
# alternate screen at startup and never leaves it; mux launches Codex with
# `tui.alternate_screen="never"` for scrollback (`codex_tui.py`), so its prompt is
# on the normal screen. Only a *contradiction* of this blocks — see `_screen_check`.
ADAPTER_DELIVERY_ETIQUETTE: dict[str, dict[str, str]] = {
    name: harness.delivery_etiquette() for name, harness in HARNESSES.items()
}


def delivery_condition(evaluation: Mapping[str, Any]) -> WriteCondition:
    """What a safe - or interject-safe - readiness verdict relied on.

    Both verdicts require the composer untouched since the boundary they judged
    (`input_revision`), the operator quiet for the debounce window, and no earlier
    delivery still sitting unsubmitted; the write re-checks exactly those, so a
    keystroke that lands after the verdict refuses the paste instead of being
    pasted over. A verdict that needed a screen reading of an empty composer to be
    safe also carries that reading's ring position, so anything drawn after it
    refuses the write too (`WriteCondition.screen_position`).

    Two writers carry it: a queue delivery (`prompt_queue`) and the exit keys a
    graceful session end types (`session_end`), because both are a line typed into
    a composer on the strength of one verdict.
    """
    evidence = evaluation.get("evidence")
    if not isinstance(evidence, Mapping):
        evidence = {}
    revision = evidence.get("input_revision")
    screen = evidence.get("composer_screen_position")
    return WriteCondition(
        input_revision=revision if isinstance(revision, int) else None,
        operator_quiet_seconds=READINESS_DEBOUNCE_SECONDS,
        no_pending_submit=True,
        screen_position=screen if isinstance(screen, int) else None,
    )


class DeliveryReadinessTracker:
    """Conservative, read-only readiness evidence.

    The tracker never grants actuation authority. It records root lifecycle evidence and
    combines it with volatile terminal/input facts when diagnostics are requested.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self._sessions: dict[str, ReadinessMemory] = {}
        self._snapshot_pty_states: dict[str, tuple[str | None, float, str]] = {}
        self._evaluation_counts: Counter[str] = Counter()
        self._reason_counts: Counter[str] = Counter()

    def forget(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)
        self._snapshot_pty_states.pop(session_id, None)

    def _pty_state(self, session: ReadinessSession, *, snapshot_max_age: float) -> str:
        """Classify the screen, with a bounded cache only for UI snapshots.

        Two caches, with different safety arguments. Every caller reads through the
        shared exact-content cache, whose hit is by construction what a fresh scan
        of the current tail returns. On top of it, display callers may pass a
        positive ``snapshot_max_age`` and reuse a verdict measured on *older* bytes
        for that long; delivery authorization always passes ``snapshot_max_age=0``
        and so reads the current PTY tail. The fleet endpoint is diagnostic-only
        (``authorized`` is always false), so it may reuse a recent verdict instead
        of rescanning 32 KiB for every browser refresh.

        The cache is *written* by every caller, including the ones that refuse to
        read it. Classification measured 2.1 ms on a full 32 KiB tail, so a fleet
        endpoint that rescans every session per browser refresh is the expensive
        path here — and a fresh scan the readiness watcher just paid for is exactly
        the verdict that endpoint would have computed. Only reading is gated, which
        is the half that carries the safety argument: authorization never trusts a
        verdict it did not measure itself.
        """
        session_id = str(session.record.id)
        run_id = session.record.agent_run_id
        now = self.clock()
        cached = self._snapshot_pty_states.get(session_id)
        if (
            snapshot_max_age > 0
            and cached is not None
            and cached[0] == run_id
            and now - cached[1] <= snapshot_max_age
        ):
            return cached[2]

        from .session import session_screen_explanation

        # Through the shared exact-content cache (`session.SCREEN_VERDICTS`): a
        # verdict measured on these very bytes by any other caller is the verdict a
        # fresh scan would compute, so even authorization may take it.
        try:
            state = str(session_screen_explanation(session)["outcome"])
        except (AttributeError, OSError, ValueError):
            state = "unknown"
        self._snapshot_pty_states[session_id] = (run_id, now, state)
        return state

    def screen_state(self, session: ReadinessSession) -> str:
        """Classify this session's screen now, for a caller acting on it.

        The public half of :meth:`_pty_state`, pinned to the only bound
        authorization may use: measured fresh, never read from the cache. The
        queue's submit oracle consumes it, so a delivery and the readiness verdict
        that authorized it are reading one screen through one set of rules.
        """
        return self._pty_state(session, snapshot_max_age=0.0)

    def _memory(self, session: ReadinessSession) -> ReadinessMemory:
        session_id = str(session.record.id)
        run_id = session.record.agent_run_id
        memory = self._sessions.get(session_id)
        if memory is None or memory.run_id != run_id:
            now = self.clock()
            memory = ReadinessMemory(run_id=run_id, observed_at=now, phase_since=now)
            self._sessions[session_id] = memory
        return memory

    def _transition(
        self,
        memory: ReadinessMemory,
        *,
        phase: str,
        reason: str,
        event: MuxEvent,
        input_revision: int | None = None,
        screen: str | None = None,
        read_from_screen: bool = False,
    ) -> None:
        now = self.clock()
        changed = memory.phase != phase or memory.reason != reason
        if changed:
            memory.phase_since = now
            memory.transition_count += 1
        memory.phase = phase
        memory.reason = reason
        memory.source = event.source
        memory.observed_at = now
        memory.completion_read_from_screen = read_from_screen
        if input_revision is not None:
            memory.input_revision_at_completion = input_revision
            memory.screen_at_completion = screen
        elif phase != "ready":
            memory.input_revision_at_completion = None
            memory.screen_at_completion = None
        memory.transitions.append(
            {
                "phase": phase,
                "reason": reason,
                "event": event.type,
                "source": event.source,
                "scope": str(event.payload.get("scope") or "root"),
            }
        )

    def observe(self, event: MuxEvent, session: ReadinessSession | None) -> None:
        if not event.session_id or session is None:
            return
        memory = self._memory(session)
        scope = str(event.payload.get("scope") or "root")
        if scope == "subagent" or event.type == "subagent_activity":
            memory.subagent_events += 1
            memory.transitions.append(
                {
                    "phase": memory.phase,
                    "reason": "subagent_event_ignored_for_root_readiness",
                    "event": event.type,
                    "source": event.source,
                    "scope": "subagent",
                }
            )
            return

        phase_before = memory.phase
        if event.type in {"backend_detected", "session_spawned"}:
            self._sessions.pop(event.session_id, None)
            self._memory(session)
        elif event.type in {"backend_demoted", "session_exited", "session_crashed"}:
            self._transition(memory, phase="ended", reason=event.type, event=event)
        elif event.type == "turn_started":
            self._transition(memory, phase="working", reason="root_turn_started", event=event)
        elif event.type == "tool_use":
            self._transition(memory, phase="working", reason="root_tool_active", event=event)
        elif event.type in {"approval_detected", "approval_needed"}:
            kind = str(event.payload.get("kind") or "approval")
            reason = (
                "awaiting_user_input"
                if kind in {"input", "question", "elicitation"}
                else "approval_required"
            )
            self._transition(memory, phase="awaiting", reason=reason, event=event)
        elif event.type == "rate_limited":
            self._transition(
                memory, phase="rate_limited", reason="provider_rate_limit", event=event
            )
        elif event.type == "stalled":
            self._transition(memory, phase="working", reason="root_turn_stalled", event=event)
        elif event.type == "turn_aborted":
            outcome = str(event.payload.get("outcome") or "aborted")
            self._transition(
                memory, phase="aborted", reason=f"root_turn_{outcome}", event=event
            )
        elif event.type == "turn_ended":
            outcome = str(event.payload.get("outcome") or "completed")
            if outcome == "completed":
                self._transition(
                    memory,
                    phase="ready",
                    reason="root_turn_completed",
                    event=event,
                    input_revision=int(getattr(session, "input_revision", 0)),
                    # The screen the CLI was drawing its prompt on the moment it
                    # finished: the baseline a later takeover is measured against.
                    # Daemon-observed only, for the same reason the check is.
                    screen=getattr(getattr(session, "screen", None), "mode", None),
                    read_from_screen=ended_on_screen_reading(event),
                )
            elif outcome == "rate_limited":
                self._transition(
                    memory, phase="rate_limited", reason="provider_rate_limit", event=event
                )
            else:
                self._transition(
                    memory, phase="aborted", reason=f"root_turn_{outcome}", event=event
                )

        # Snapshot the composer boundary at the moment the turn begins, in one
        # place rather than at each transition that reaches `working`. Anything
        # typed after this is an operator draft sitting in the CLI's composer,
        # and a mid-turn write would be pasted on top of it.
        if memory.phase == "working":
            if phase_before != "working":
                memory.input_revision_at_turn_start = int(
                    getattr(session, "input_revision", 0)
                )
        else:
            memory.input_revision_at_turn_start = None

    def _adopt_catchup_settle(
        self, session: ReadinessSession, memory: ReadinessMemory
    ) -> None:
        """Take the observer's catch-up conclusion as this session's turn boundary.

        Only ever fills a gap. With any lifecycle evidence of its own the tracker
        ignores this, because "the transcript holds no live root turn" is weaker
        provenance than a completion record and must never overrule one — hence
        its own reason string, and the `idle` requirement on top.

        Read here rather than handled as an event because the observer that has
        it caught up during adoption, hundreds of lines of startup before the
        fleet subscribed to the bus, so the announcement reached nobody. Sessions
        left running across a restart are exactly the ones this is for.
        """
        if memory.phase != "unknown" or session.record.state != "idle":
            return
        observation_state = getattr(session, "observation_state", None)
        settled = observation_state.get("catchup_settled") if observation_state else None
        if not isinstance(settled, dict) or not settled.get("records"):
            return
        now = self.clock()
        memory.phase = "ready"
        memory.reason = "root_turn_settled_after_catchup"
        memory.source = "transcript"
        memory.observed_at = now
        memory.phase_since = now
        memory.transition_count += 1
        memory.observation_proven = True
        # Captured when the observer settled, not now: the composer-collision
        # guard has to measure from the moment the conclusion was true.
        memory.input_revision_at_completion = int(settled.get("input_revision") or 0)
        screen = settled.get("screen")
        memory.screen_at_completion = screen if isinstance(screen, str) else None
        memory.transitions.append(
            {
                "phase": "ready",
                "reason": "root_turn_settled_after_catchup",
                "event": "catchup_settled",
                "source": "transcript",
                "scope": "root",
            }
        )

    def _adopt_first_prompt_ready(
        self, session: ReadinessSession, memory: ReadinessMemory, screen_empty: bool | None
    ) -> None:
        """Let a session that has never run a turn accept its first prompt.

        Everything else here is evidence about a turn *ending*, which a session
        nobody has used yet cannot produce — so the first message to a new agent
        was refused as `no_root_lifecycle_evidence` and had to be sent with the
        operator's override, on the one session where nothing can possibly be in
        flight. The CLI's own `SessionStart` is the positive evidence that was
        being ignored.

        Deliberately narrow, because the hazard here is the reverse of the usual
        one — see `AGENT_FIRST_PROMPT_SETTLE_SECONDS` for the measurement:

        - the CLI must have announced its own start (a native hook, not the
          status layer's inferred startup-quiet fallback, which fires *inside*
          the window where a submit is swallowed);
        - the settle must have elapsed since this session was first seen;
        - nothing may ever have been typed into this PTY, unless a current screen
          reading shows the composer empty. A fresh session with keystrokes in it
          has a composer the input side cannot see the contents of, and that is
          the collision `partial_input_absent` exists to prevent; the screen is
          the one thing that can see them.
        """
        if memory.phase != "unknown" or session.record.state != "idle":
            return
        input_revision = int(getattr(session, "input_revision", 0))
        if input_revision != 0 and screen_empty is not True:
            return
        observation_state = getattr(session, "observation_state", None)
        if not observation_state or not observation_state.get("session_start_seen"):
            return
        now = self.clock()
        if now - memory.phase_since < AGENT_FIRST_PROMPT_SETTLE_SECONDS:
            return
        memory.phase = "ready"
        memory.reason = "agent_started_awaiting_first_prompt"
        memory.source = "hook"
        memory.observed_at = now
        memory.phase_since = now
        memory.transition_count += 1
        # A native hook fired for this session, which is the same capability
        # proof `_observation_check` accepts from any other hook.
        memory.observation_proven = True
        memory.input_revision_at_completion = input_revision
        memory.screen_at_completion = getattr(getattr(session, "screen", None), "mode", None)
        memory.transitions.append(
            {
                "phase": "ready",
                "reason": "agent_started_awaiting_first_prompt",
                "event": "session_start",
                "source": "hook",
                "scope": "root",
            }
        )

    @staticmethod
    def _cli_reports_idle(session: ReadinessSession) -> bool:
        """Whether the CLI's own published state says it is idle."""
        from .session import session_cli_state_status

        return session_cli_state_status(session) == "idle"

    @staticmethod
    def _composer_screen(session: ReadinessSession) -> ComposerScreenReading | None:
        """A browser's current reading of the composer (`Session.composer_screen`).

        Current is the terminal core's judgement, made where the keystrokes and the
        output both arrive, and a stand-in without the method simply has none.
        """
        reader = getattr(session, "composer_screen", None)
        if not callable(reader):
            return None
        try:
            reading = reader()
        except (AttributeError, OSError, ValueError):
            return None
        return reading if isinstance(reading, ComposerScreenReading) else None

    @staticmethod
    def _screen_evidence(session: ReadinessSession, now: float) -> tuple[str | None, str]:
        """The screen buffer this PTY's child is drawing to, and where that came from.

        The daemon's own reading wins and never expires: a child stays in the
        buffer it selected until it selects another, and the daemon sees that
        switch on the PTY whether or not anyone is watching the pane.

        The browser's report is reported alongside it but is deliberately not
        allowed to block (`_screen_check`). It is not the same kind of fact: xterm
        reports the buffer *its own* replayed copy of the stream put it in, so a
        pane that attached after the child's `?1049h` scrolled out of the retained
        scrollback reports `normal` for a child that has been on the alternate
        screen since startup. Measured on a live Claude session immediately after
        a daemon restart. A derived state that is wrong exactly when the daemon's
        own reading is missing cannot be the fallback for it.
        """
        parser = getattr(session, "screen", None)
        daemon_mode = getattr(parser, "mode", None)
        if isinstance(daemon_mode, str) and daemon_mode:
            return daemon_mode, "daemon"
        updated_at = float(getattr(session, "terminal_mode_updated_at", 0.0))
        browser_mode = getattr(session, "terminal_mode", None)
        if (
            isinstance(browser_mode, str)
            and browser_mode
            and updated_at > 0
            and now - updated_at <= TERMINAL_EVIDENCE_MAX_AGE_SECONDS
        ):
            return browser_mode, "browser"
        return None, "none"

    @staticmethod
    def _expected_screen(record: Any, memory: ReadinessMemory) -> str | None:
        """Where this session's agent prompt was, last time it was definitely there.

        The screen observed at root completion is the best answer, because the CLI
        had just finished rendering its prompt: it needs no per-version or
        per-configuration knowledge, and it does not punish a Codex launched with
        an explicit `tui.alternate_screen` override. The adapter's declaration is
        the fallback for a session whose completion predates any screen evidence.
        """
        if memory.screen_at_completion:
            return memory.screen_at_completion
        return ADAPTER_DELIVERY_ETIQUETTE.get(str(record.backend), {}).get("screen")

    @classmethod
    def _screen_check(
        cls,
        record: Any,
        memory: ReadinessMemory,
        mode: str | None,
        source: str,
        pty_state: str,
    ) -> bool:
        """False only when the daemon watched the child leave its prompt's screen.

        A veto, not a prerequisite, and only on the daemon's own reading. Absence
        of screen evidence is not evidence of danger — requiring it made `safe`
        unreachable for every session nobody happened to be watching, which is
        the entire population the queue exists to serve — and a browser's report
        is not strong enough to block on, because it describes the buffer that
        pane's replayed copy of the stream selected rather than the one the child
        did.
        """
        if pty_state == "uninformative":
            return False
        expected = cls._expected_screen(record, memory)
        if source != "daemon" or mode is None or expected is None:
            return True
        return mode == expected

    @staticmethod
    def _observation_check(session: ReadinessSession, memory: ReadinessMemory) -> bool | None:
        """Whether lifecycle evidence came from an observed harness channel.

        Parser status is deliberately absent. It measures transcript schema
        confidence for tokens, context, cost, and model fields, not whether a
        hook or recognized boundary record actually reported this turn.
        """
        if memory.source in {"hook", "transcript"}:
            return True
        if memory.observation_proven:
            return True
        if int(getattr(session.record, "parser_events_seen", 0)) > 0:
            return True
        return None

    def evaluate(
        self,
        session: ReadinessSession,
        *,
        record_metrics: bool = True,
        snapshot_pty_cache_seconds: float = 0.0,
        adopt: bool = True,
    ) -> dict[str, Any]:
        """Classify one session's delivery readiness. Never authorizes anything.

        ``adopt=False`` makes this a pure read. The two gap-filling adoptions below
        *mutate* the tracker's memory, and one of them (`_adopt_first_prompt_ready`)
        snapshots the live screen mode as `screen_at_completion` — the value every
        later `screen_at_agent_prompt` check for that run compares against. So a
        caller that merely *watches* readiness on a timer is not passive: evaluating
        once a second makes the adoption fire at the earliest instant it is legal
        rather than at the first GET or delivery attempt, and a Claude session that
        has not yet written `?1049h` would then be remembered as having completed on
        the normal screen and block on `screen_not_at_agent_prompt` for the rest of
        the run. Observers pass ``adopt=False``; the delivery path and the fleet
        endpoint keep the default, because their timing is the operator's.
        """

        now = self.clock()
        memory = self._memory(session)
        record = session.record
        # What is sitting in the composer, from the two sources that can say
        # (`composer_input.py`). A current screen reading decides; the input-side
        # estimate can only ever add a block, never lift one.
        screen_reading = self._composer_screen(session)
        estimate = getattr(session, "composer", None)
        estimate_pending = bool(getattr(estimate, "pending", False))
        screen_empty = screen_composer_empty(screen_reading, estimate)
        if adopt:
            self._adopt_catchup_settle(session, memory)
            self._adopt_first_prompt_ready(session, memory, screen_empty)
        lifecycle_age = max(0.0, now - memory.observed_at)
        terminal_mode = getattr(session, "terminal_mode", None)
        terminal_mode_updated_at = float(getattr(session, "terminal_mode_updated_at", 0.0))
        input_revision = int(getattr(session, "input_revision", 0))
        last_input_event_ts = float(getattr(session, "last_input_event_ts", 0.0))
        terminal_observer_connected = bool(getattr(session, "attended", False))
        exclusive_input_owner = bool(getattr(session, "input_owner", None))
        terminal_age = (
            max(0.0, now - terminal_mode_updated_at)
            if terminal_mode_updated_at > 0
            else None
        )
        screen_mode, screen_source = self._screen_evidence(session, now)
        pty_state = self._pty_state(
            session, snapshot_max_age=max(0.0, snapshot_pty_cache_seconds)
        )
        screen_at_agent_prompt = self._screen_check(
            record, memory, screen_mode, screen_source, pty_state
        )

        root_ready = record.state == "idle" and memory.phase == "ready"
        # A turn end only the screen suggested is not a boundary to write at: the
        # screens that get misread are exactly the ones of a CLI still working, and
        # 21 queued messages were typed into running Codex turns on that reading. The
        # CLI's own published `idle` is a second, independent witness that settles it.
        turn_end_proven = not memory.completion_read_from_screen or self._cli_reports_idle(
            session
        )
        # An agent parked at its prompt does not decay. Freshness guards against
        # an observation pipeline that died mid-turn and left a claim nobody is
        # updating; "the root turn completed and the session is still idle" is a
        # resting state that any new activity would itself contradict — a turn
        # start, an approval, or operator input all arrive through paths this
        # tracker already watches. Every other phase keeps the age bound.
        lifecycle_fresh = root_ready or lifecycle_age <= LIFECYCLE_EVIDENCE_MAX_AGE_SECONDS
        # Whether the composer holds anything the delivery would land on.
        #
        # - A current screen reading answers it outright. That is what lets a
        #   session whose operator typed and then deleted go back to deliverable:
        #   the revision moved and will not move back, but the screen shows the
        #   composer empty, and the screen is what the paste lands on.
        # - Without one, the composer counts as untouched only when no input
        #   arrived since the turn completed *and* the estimate holds nothing. The
        #   second half closes a hole the revision alone left open: text typed
        #   while the turn ran is counted into the completion boundary, so it read
        #   as untouched and a delivery was pasted after the operator's draft.
        revision_untouched = (
            memory.input_revision_at_completion is not None
            and input_revision == memory.input_revision_at_completion
        )
        partial_input_absent: bool | None
        if screen_empty is not None:
            partial_input_absent = screen_empty
        elif memory.input_revision_at_completion is None:
            partial_input_absent = None
        else:
            partial_input_absent = revision_untouched and not estimate_pending
        composer_holds_draft = screen_empty is False or (screen_empty is None and estimate_pending)
        # The verdict leans on the screen only where the input side alone would
        # refuse; only then does the write have to find the same screen standing
        # (`WriteCondition.screen_position`). Leaning on it anywhere else would make
        # a clean delivery fail over an unrelated repaint.
        screen_relied = screen_empty is True and not (revision_untouched and not estimate_pending)
        operator_quiet = now - last_input_event_ts >= READINESS_DEBOUNCE_SECONDS
        checks: dict[str, bool | None] = {
            "local_terminal_boundary": getattr(record, "runtime_boundary", "local")
            == "local",
            "live_agent_run": bool(
                record.agent_run_id and record.backend in ADAPTER_DELIVERY_ETIQUETTE
            ),
            "stable_run_identity": bool(memory.run_id and memory.run_id == record.agent_run_id),
            "root_prompt_ready": root_ready,
            "root_completion_observed": memory.phase == "ready",
            "root_completion_proven": turn_end_proven,
            "lifecycle_evidence_fresh": lifecycle_fresh,
            "observation_supported": self._observation_check(session, memory),
            "operator_quiet": operator_quiet,
            "partial_input_absent": partial_input_absent,
            "screen_at_agent_prompt": screen_at_agent_prompt,
            # An attached browser and an input owner are *not* preconditions for
            # writing to a PTY: the daemon owns the PTY, and delivery is the same
            # write whether or not a pane is rendering it. Both facts stay in the
            # evidence below for diagnostics.
            # swe-mux currently has no application-level composer. The terminal's own
            # composer is `partial_input_absent`: the screen reading, else the input
            # revision since root completion together with the estimate.
            "application_composer_empty": True,
            "adapter_etiquette_defined": record.backend in ADAPTER_DELIVERY_ETIQUETTE,
            "readiness_debounce_elapsed": now - memory.phase_since >= READINESS_DEBOUNCE_SECONDS,
        }

        hard_block_reasons: list[str] = []
        if not checks["local_terminal_boundary"]:
            hard_block_reasons.append(
                "remote_terminal_boundary"
                if getattr(record, "runtime_boundary", "local") == "remote"
                else "terminal_boundary_unknown"
            )
        if not checks["live_agent_run"]:
            hard_block_reasons.append("not_live_agent_run")
        if record.state in {"working", "starting", "running"} or memory.phase == "working":
            hard_block_reasons.append("root_agent_working")
        if record.state == "awaiting" or memory.phase == "awaiting":
            hard_block_reasons.append(memory.reason)
        if memory.phase == "rate_limited":
            hard_block_reasons.append("provider_rate_limit")
        if memory.phase == "aborted":
            hard_block_reasons.append(memory.reason)
        if record.state in {"exited", "crashed"} or memory.phase == "ended":
            hard_block_reasons.append("session_ended")
        if not screen_at_agent_prompt:
            hard_block_reasons.append("screen_not_at_agent_prompt")
        pending_submit = getattr(session, "pending_submit", None)
        # With a stuck delivery standing, the composer's contents are that delivery,
        # which its own reason below names; saying "the operator typed" about mux's
        # own bytes is the misreading that reason was created to end.
        if pending_submit is None and composer_holds_draft:
            hard_block_reasons.append("composer_holds_draft")
        elif pending_submit is None and partial_input_absent is False:
            hard_block_reasons.append("terminal_input_after_completion")
        if not operator_quiet:
            hard_block_reasons.append("operator_recently_typed")
        if pending_submit is not None:
            # A previous delivery's body is still in this composer: the daemon
            # pressed Enter, watched for a turn, and saw none
            # (`prompt_queue.PendingSubmit`). Pasting the next one on top merges
            # two messages into one prompt, which is what the CLI received on
            # 2026-09-04 — three peer messages, three `[mux] from` headers, one
            # turn.
            #
            # It is its own reason rather than the `terminal_input_after_completion`
            # this used to surface as, because that one says "the operator typed
            # something" about bytes mux itself wrote, and a reader who cannot
            # tell those apart cannot act on either. Overridable, deliberately:
            # auto-delivery never confirms and so stops here, while a human who
            # has looked at the pane keeps the ability to say the mark is wrong.
            hard_block_reasons.append("unsubmitted_delivery_in_composer")
        startup = getattr(session, "cli_startup", None)
        if startup is not None and not startup.ready(now):
            # The CLI has not taken its terminal over, so a paste would arrive damaged.
            # Every other check here can already be positive: a reopened conversation
            # reads as settled from its saved transcript, whatever its process is doing.
            hard_block_reasons.append("agent_still_starting")
        if getattr(record, "observation_stale_since", None):
            # The followed transcript is no longer the conversation this PTY runs
            # (an unfollowable in-CLI `/clear` or `/new`). Every positive readiness
            # signal below is then being read off a retired conversation, so this
            # blocks outright rather than degrading to unknown — writing into a
            # session whose state we are provably misreading is the false-safe case
            # the whole contract exists to prevent.
            hard_block_reasons.append("transcript_stale")

        unknown_reasons: list[str] = []
        if memory.phase == "unknown":
            unknown_reasons.append("no_root_lifecycle_evidence")
        if checks["observation_supported"] is None:
            unknown_reasons.append("observation_capability_unknown")
        if root_ready and not turn_end_proven:
            unknown_reasons.append("turn_end_unproven")
        if partial_input_absent is None:
            unknown_reasons.append("completion_input_boundary_unknown")
        if not checks["lifecycle_evidence_fresh"]:
            unknown_reasons.append("lifecycle_evidence_stale")
        if root_ready and not checks["readiness_debounce_elapsed"]:
            unknown_reasons.append("readiness_debounce_pending")

        if hard_block_reasons:
            delivery_state: DeliveryState = "blocked"
            reasons = list(dict.fromkeys(hard_block_reasons))
        elif unknown_reasons:
            delivery_state = "unknown"
            reasons = list(dict.fromkeys(unknown_reasons))
        elif all(value is True for value in checks.values()):
            delivery_state = "safe"
            reasons = ["all_required_evidence_positive"]
        else:
            delivery_state = "unknown"
            reasons = ["incomplete_readiness_evidence"]

        interject_state, interject_reasons = self._interject_check(
            delivery_state=delivery_state,
            hard_block_reasons=hard_block_reasons,
            checks=checks,
            pty_state=pty_state,
            memory=memory,
            input_revision=input_revision,
        )

        if record_metrics:
            self._evaluation_counts[delivery_state] += 1
            for reason in reasons:
                self._reason_counts[reason] += 1
        return {
            "session_id": record.id,
            "agent_run_id": record.agent_run_id,
            "backend": record.backend,
            "state": record.state,
            "delivery_state": delivery_state,
            "reason": reasons[0],
            "reasons": reasons,
            "checks": checks,
            "evidence": {
                "root_phase": memory.phase,
                "root_reason": memory.reason,
                "source": memory.source,
                "age_s": round(lifecycle_age, 3),
                "screen_mode": screen_mode or "unknown",
                "screen_source": screen_source,
                "pty_state": pty_state,
                "runtime_boundary": getattr(record, "runtime_boundary", "local"),
                "remote_authority": getattr(record, "remote_authority", None),
                "remote_transport_state": getattr(
                    record, "remote_transport_state", None
                ),
                "expected_screen": self._expected_screen(record, memory),
                "completion_screen": memory.screen_at_completion,
                "terminal_mode": terminal_mode or "unknown",
                "terminal_age_s": round(terminal_age, 3) if terminal_age is not None else None,
                "terminal_observer_connected": terminal_observer_connected,
                "exclusive_input_owner": exclusive_input_owner,
                "input_revision": input_revision,
                "completion_input_revision": memory.input_revision_at_completion,
                "turn_start_input_revision": memory.input_revision_at_turn_start,
                "unsubmitted_delivery": getattr(pending_submit, "message_id", None),
                "composer_screen": screen_reading_wire(screen_reading),
                "composer_estimate_pending": estimate_pending,
                # Set only when the verdict needed the screen, and then carried by
                # the delivery's write (`delivery_condition`).
                "composer_screen_position": (
                    screen_reading.position if screen_relied and screen_reading else None
                ),
                "subagent_events_ignored": memory.subagent_events,
                "recent_transitions": list(memory.transitions),
            },
            "candidate_safe": delivery_state == "safe",
            "interject_state": interject_state,
            "interject_reasons": interject_reasons,
            "authorized": False,
            "diagnostic": ", ".join(reasons),
        }

    @staticmethod
    def _interject_check(
        *,
        delivery_state: str,
        hard_block_reasons: list[str],
        checks: dict[str, bool | None],
        pty_state: str,
        memory: ReadinessMemory,
        input_revision: int,
    ) -> tuple[str, list[str]]:
        """Whether text may be written into a turn that is *currently running*.

        A second, strictly narrower predicate beside ``delivery_state`` — never a
        relaxation of it. `blocked` covers a dozen different situations and only
        one of them is "the agent is busy": the rest are an approval dialog, a
        model picker, an elicitation, a rate limit, a retired transcript, a
        remote shell. Writing into any of those is corruption rather than
        urgency, so this does not ask "is the block overridable"; it asks for a
        positive, corroborated reading that a turn is running and nothing else
        is true.

        Both a hook/transcript fact (`root_agent_working`) and the CLI's own
        screen (`pty_state == "working"`, the "esc to interrupt" affordance) must
        agree. Requiring both is what keeps the window between an approval dialog
        appearing and the daemon recording `awaiting` from reading as a running
        turn: the screen rules classify an approval prompt as `approval`, and a
        picker or viewer as `uninformative`, before any working marker is
        considered.

        It never authorizes anything. `send_next` consumes it, and only for an
        item whose sender asked for it.
        """
        if delivery_state == "safe":
            # An idle session takes an interject as an ordinary delivery.
            return "safe", []
        blockers = [
            reason for reason in hard_block_reasons if reason != "root_agent_working"
        ]
        if "root_agent_working" not in hard_block_reasons:
            # Not safe and not working: whatever is wrong, a running turn is not
            # it, and there is nothing here an interject is entitled to step over.
            blockers.append("not_a_running_turn")
        if pty_state != "working":
            # The screen has to corroborate. `uninformative` (a picker or viewer),
            # `approval`, and `authentication` all land here, as does an
            # unreadable tail — absence of corroboration is not corroboration.
            blockers.append("screen_does_not_show_a_running_turn")
        for check, failure in (
            ("stable_run_identity", "unstable_run_identity"),
            ("lifecycle_evidence_fresh", "lifecycle_evidence_stale"),
            ("observation_supported", "observation_capability_unknown"),
            ("adapter_etiquette_defined", "adapter_etiquette_undefined"),
            ("local_terminal_boundary", "non_local_terminal_boundary"),
            ("live_agent_run", "not_live_agent_run"),
        ):
            if checks.get(check) is not True:
                blockers.append(failure)
        # A draft typed *during* the turn is the composer content a mid-turn
        # paste would land on top of. `operator_quiet` only covers the last few
        # seconds, so it cannot stand in for this. Queue delivery is itself
        # accounted as operator input, so an interject already written into this
        # turn lands here too — deliberately: one splice per running turn, and
        # the boundary resets when the turn does.
        if memory.input_revision_at_turn_start is None:
            blockers.append("turn_start_input_boundary_unknown")
        elif input_revision != memory.input_revision_at_turn_start:
            blockers.append("composer_touched_since_turn_start")
        if blockers:
            return "blocked", list(dict.fromkeys(blockers))
        return "safe", []

    def metrics(self) -> dict[str, Any]:
        now = self.clock()
        return {
            "evaluations": dict(self._evaluation_counts),
            "reasons": dict(self._reason_counts),
            "tracked_sessions": len(self._sessions),
            "unknown_duration_s": round(
                sum(
                    max(0.0, now - item.phase_since)
                    for item in self._sessions.values()
                    if item.phase == "unknown"
                ),
                3,
            ),
            "transitions": sum(item.transition_count for item in self._sessions.values()),
        }
