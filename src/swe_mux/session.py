"""Agent/terminal session state and its SQLite-backed store.

Live sessions are owned by the PTY supervisor process, so they outlive daemon
restarts and app rebuilds; this module holds only the daemon-side view of them.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import Callable, Coroutine, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast, overload

from . import process_priority
from .adapters import BackendAdapter, SpawnOptions, SpawnSpec
from .adapters.claude import claude_data_home
from .agent_environment import capture_config_baseline
from .background_tasks import background
from .cli_startup import CliStartup
from .cli_state import CliStateMonitor, ConversationHolder, ParkedMove
from .composer_input import (
    ComposerScreenReading,
    ComposerState,
    PendingSubmit,
    clear_composer,
    clear_pending_submit,
)
from .console_contention import (
    ConsoleCensus,
    ConsoleEvidence,
    classify_shell_prompt,
    probe_console_participants,
)
from .errors import NotFound
from .event_bus import EventBus
from .git_projects import ProjectIdentity, resolve_project
from .harness import (
    AGENT_BACKENDS,
    HARNESSES,
    Backend,
    assigns_conversation_id,
    delivers_prompts_through_pty,
    descriptor,
    has_observable_transcript,
    native_id_from_args,
    native_id_matches,
    needs_resize_repaint,
    publishes_cli_state,
    repaints_scrollback,
    repaints_while_working,
    replay_needs_repaint,
    reports_lifecycle_hooks,
    require_backend,
    screen_mismatch,
    suppresses_late_color_response,
    transcript_closes_every_turn,
)
from .history import HistoryIndex
from .models import (
    APPROVAL_MODES,
    ApprovalMode,
    ApprovalPolicy,
    GitState,
    HarnessStatus,
    SessionRecord,
    SessionState,
    StandingActivity,
    StandingActivityKind,
)
from .process_reaper import ProcessReaper
from .prompt_arrival import SentPrompt
from .pty_host import PtyHost, merge_environment
from .runtime_cwd import Osc7Parser, Osc133Parser, OscSignalParser, classify_osc7_location
from .screen_mode import BracketedPasteParser, ScreenModeParser, StickyModeParser
from .scrollback import SCREEN_TAIL_BYTES, ScrollbackBuffer
from .search_path import CMD_PATH_LIMIT, own_bundle_internals, with_normalized_search_path
from .session_end import (
    STOP_EXIT_WINDOW_SECONDS,
    EndDecision,
    ReadinessOracle,
    decide_end_mode,
    type_exit_keys,
)
from .session_recovery import RecoveredSession, SessionRecoveryStore
from .spawn_contract import (
    base_session_env,
    infer_agent_executable_backend,
    session_terminal_env,
)
from .status_timeline import LedgerRing, StatusTimelineStore, note_layer_reading
from .supervisor_client import (
    SPAWN_STATE_EXITED,
    SPAWN_STATE_UNKNOWN,
    SPAWN_STATE_UNSUPPORTED,
    Liveness,
    OutputReseed,
    RemotePtyHost,
    SupervisorClient,
    SupervisorUnavailable,
    host_for_adoption,
    liveness_of,
)
from .telemetry_otlp import provider_otel_args, provider_otel_env
from .terminal_core import PtySubscriber, RemoteTerminal, TerminalCore, TerminalStream
from .terminal_status import TerminalStatus, hook_events_for_transition, parse_terminal_status
from .transcript_repair import resolve_row_transcript
from .transcript_scan import (
    TranscriptScanCache,
    cached_resolution,
    resolve_path_cached,
    resolve_paths_async,
)
from .transcript_view import conversation_is_readable

log = logging.getLogger(__name__)

# How often the observer looks for the agent having moved to another transcript,
# how long the current transcript must be quiet first, and how fresh the
# replacement must be to count as actively written.
TRANSCRIPT_SWITCH_POLL_SECONDS = 2.0
TRANSCRIPT_SWITCH_QUIET_SECONDS = 5.0
TRANSCRIPT_SWITCH_FRESH_SECONDS = 5.0

# A conversation cannot move without the CLI being handed a line (`/new`,
# `/resume`, a prompt) or running a turn, so both are the evidence the switch
# watcher waits for before it looks anywhere (`_switch_evidence_at`). The
# heuristic directory search stays armed this long after the latest of them:
# a replacement rollout appears within seconds of the line that caused it, and
# an idle pane with nothing submitted then costs nothing at all.
SWITCH_EVIDENCE_WINDOW_SECONDS = 120.0

# The OS-handle proof of which rollout a Codex process holds open runs at most
# this often per session, doubling up to the cap each time it only confirms what
# is already followed. Evidence (`_process_proof_due`) decides *whether*; this
# decides how often at most.
PROCESS_PROOF_MIN_INTERVAL_SECONDS = 10.0
PROCESS_PROOF_MAX_INTERVAL_SECONDS = 160.0

# How long the tailer's own stat of the followed file is treated as current.
# The tailer re-stats every 250 ms, so a reading older than this means it is
# busy draining (or gone) and the watcher takes one stat of its own, in a worker.
TRANSCRIPT_STAT_FRESH_SECONDS = 2.0

# The switch watcher's decisions, counted on `SessionManager.observation_costs`.
_OBSERVATION_COST_KEYS = (
    "process_proofs",
    "process_proofs_skipped",
    "heuristic_searches",
    "heuristic_searches_skipped",
    "watcher_stat_fallbacks",
)

# When the followed transcript has been quiet this long while the PTY kept
# producing output and no replacement could be corroborated, observation is marked
# stale rather than left silently pointed at a conversation that may have been
# replaced (Codex `/new` behind an unresolvable sibling is the motivating case).
# Comfortably longer than a slow tool call so an ordinary long turn never trips it:
# a working agent writes transcript records continuously, a replaced one never will.
TRANSCRIPT_STALE_SECONDS = 90.0

# `locate_transcript` searches every project directory the backend owns rather than
# computing one path, so it is the expensive way to answer "where is this
# conversation". Cheap in absolute terms (measured 9 ms over 448 directories) but
# not at the 0.5 s cadence of the binding loop, which would spend it forever on
# sessions whose CLI simply has not written its first record yet.
TRANSCRIPT_LOCATE_INTERVAL_SECONDS = 5.0

# A shell prompt rendered while a session is promoted means the nested CLI has
# exited (the shell is otherwise blocked on it). Prompts within the grace window
# of promotion are pipeline stragglers from before/around the launch.
AGENT_EXIT_PROMPT_GRACE_SECONDS = 3.0
AGENT_EXIT_TRANSCRIPT_QUIET_SECONDS = 2.0
AGENT_EXIT_CONFIRM_ATTEMPTS = 10
AGENT_EXIT_CHECK_INTERVAL_SECONDS = 1.0

# Codex lifecycle hooks may be disabled or awaiting one-time trust, and Codex does
# not create its rollout until the first submitted turn. A short quiet period after
# live PTY output remains the last-resort signal that its interactive prompt settled.
AGENT_STARTUP_QUIET_SECONDS = 1.0

# How long an ended session's own loops are given to finish on their own before
# they are cancelled (`_drain_session_loops`). Long enough for the end-of-output
# sentinel already queued behind the pane's last bytes to arrive, and for the
# ticker to notice the terminal state at the top of its one-second loop; short
# enough that it is never felt on `stop()`, which awaits it.
SESSION_LOOP_DRAIN_SECONDS = 2.0

# The transcript observer only ever returns by raising; if it does, observation
# stops and state freezes.  It is supervised and restarted with capped backoff so
# a single malformed record can never permanently strand a session as "working".
OBSERVER_RESTART_BACKOFF_MIN_SECONDS = 0.5
OBSERVER_RESTART_BACKOFF_MAX_SECONDS = 30.0

# The quiescence watchdog is the safety net behind every end-of-turn signal
# (Stop hook, turn_duration, end_turn).  When an agent has been "working"/
# "awaiting" with no state change and a quiet transcript, it re-derives the true
# state from the transcript tail and, only when that tail proves the turn is over,
# forces the session idle.  A tool in flight never reads as over, so a genuinely
# long tool call is never cut short.
try:  # psutil is optional; process identity degrades to pid-only without it.
    import psutil
except ImportError:  # pragma: no cover - diagnostics cover an unsynchronized dev venv
    psutil = None


def process_started_at(pid: int) -> float | None:
    """OS creation time for a pid, or None when it cannot be read.

    Pairing a pid with its creation time is what makes it an identity: Windows
    recycles pids aggressively, and exited sessions are retained with their pid
    intact, so anything that walks `record.pid` later must be able to prove it is
    still the same process.
    """
    if psutil is None or pid <= 0:
        return None
    try:
        return float(psutil.Process(pid).create_time())
    except Exception:  # noqa: BLE001 - psutil raises provider-specific errors
        return None


STATE_WATCHDOG_LOOP = "state-watchdog"
STATE_WATCHDOG_POLL_SECONDS = 5.0
#: Per-session work timed under one name each (`background.account`), so what the
#: whole fleet spends on it ranks in `/api/diagnostics/background` beside the
#: supervised loops: the transcript-switch watcher's ticks, the shell's nested-agent
#: discovery, and the exit checks under a promoted pane.
SWITCH_WATCH_COST = "session:transcript-switch"
AGENT_DISCOVERY_COST = "session:agent-discovery"
AGENT_EXIT_CHECK_COST = "session:agent-exit-check"
# When the transcript tail *proves* the turn ended, a residual "working" is a
# stale hook or a missed close, not real work, so recover quickly. The longer
# window only guarded against cutting a live turn short, which the tail check
# already prevents (an in-flight tool reads "open").
STATE_WATCHDOG_ENDED_STUCK_SECONDS = 6.0
STATE_WATCHDOG_TRANSCRIPT_QUIET_SECONDS = 3.0
# The PTY backstop is a last resort for when the transcript carries no terminal
# record — schema drift ("unknown") or a tail left mid-tool with no closing
# marker ("open", e.g. an interrupt/crash before its record landed, or an
# observer stuck on the wrong sibling transcript). It fires only after this long
# with no evidence of any kind (`session_silence_seconds`, never time in state,
# which every long turn exceeds) and only when the CLI is sitting at its idle
# input prompt.
STATE_WATCHDOG_PTY_STUCK_SECONDS = 60.0
# How recently a CLI that repaints for as long as it works (`repaints_while_working`)
# may have written to its terminal for its screen still to count as moving. Its
# slowest working repaint is a timer ticking once a second, so this is several missed
# ticks, while an idle pane falls silent once its turn ends.
STATE_WATCHDOG_REPAINT_QUIET_SECONDS = 5.0
# A startup dialog (Claude workspace-trust, Codex trust/update) blocks the
# session before any turn has ever run while hook-sourced idle wins the display.
# The screen must read `approval` continuously for this long before the watchdog
# raises `awaiting(approval)` — two poll passes, so a dialog flashing through a
# repaint cannot raise a phantom block.
STATE_WATCHDOG_STARTUP_DIALOG_SECONDS = 10.0
# How long a harness's own in-band report (`terminal_status.py`) may say it is
# blocked on a permission dialog while the session reads idle before the watchdog
# re-delivers that block. Longer than the approval stabilization window, so the live
# edge's own approval always lands first and this only catches the one the session
# lost. Measured 2026-11-21: a seeded agy spawn into an untrusted folder reported its
# trust dialog, ran the seed prompt with the dialog still up, and reported nothing
# more, so the prompt's turn ended into idle over a dialog that was still waiting.
STATE_WATCHDOG_TERMINAL_BLOCK_SECONDS = 10.0
# Classifier-drift self-check: a witnessed session continuously `working` for
# this long while every screen read in the window returns "unknown" means the
# tail classifier cannot see the current CLI at all — the 2026-07-31 failure
# mode, previously discoverable only by a user noticing a stuck status.
SCREEN_CLASSIFIER_BLIND_SECONDS = 120.0
# A blind screen is often an incomplete one rather than an unknown one. An
# alternate-screen CLI's write log restates its input box and footer only when they
# change, so a quiet session's tail can hold no idle marker at all, and the PTY
# backstop - the one recovery that does not need the transcript - can never fire.
# Measured 2026-10-18: Claude after an idle compaction stayed `working` until a
# viewer attached, because attaching pulses the width and the CLI restates its
# screen. The watchdog asks for that same pulse itself, at most this often per
# session, since the pulse also repaints any viewer that is attached.
STATE_WATCHDOG_BLIND_REPAINT_INTERVAL_SECONDS = 600.0
# An "awaiting" that the user has already answered is invisible to the hook that
# raised it: nothing fires when a permission dialog is dismissed. The PTY is this
# session's own ground truth for that — once the CLI is back to its working
# spinner the block is provably gone. The short guard only lets the dialog finish
# painting after the notification, so a real prompt is never cleared.
STATE_WATCHDOG_AWAITING_RESUME_SECONDS = 5.0
# Per-session ring buffer of recent state transitions and faults, surfaced by the
# state-log debug endpoint so a frozen session is diagnosable after the fact.
STATE_TRANSITION_LOG_LIMIT = 64
# Real state changes get their own ring: one busy turn emits dozens of same-state
# detail updates ("working · Read" → "working · Bash"), which would otherwise
# evict the transitions that actually explain how a session reached its state.
STATE_CHANGE_LOG_LIMIT = 64

# Status contract: which observation sources may set each user-visible state.
# Positive evidence only — ambiguity resolves to the conservative prior, never a
# guessed active state. A transition from a source outside its state's set is a
# contract violation: it is still applied (conservatively refusing could strand a
# session) but ledgered and counted so the corpus can assert zero occurrences.
STATE_EVIDENCE_SOURCES: dict[str, frozenset[str]] = {
    # Lifecycle bookkeeping the daemon itself owns (spawn/promotion/demotion).
    "starting": frozenset({"daemon"}),
    "running": frozenset({"daemon"}),
    # Active states require provider evidence; the PTY may never invent work.
    # "watchdog-pty" is admitted for `working` under two narrow rules, both
    # enforced by watchdog_decision and both requiring the CLI's own spinner to be
    # the *last* marker on screen:
    #   - `resume_working` resolves an already-answered `awaiting` back into the
    #     turn that is still running.
    #   - `begin_pty_turn` starts a turn from `idle`, but only for an
    #     *unwitnessed* session: an agent with no bound transcript that has never
    #     received a hook, i.e. one where the PTY is the only witness there is.
    #     This is the mirror of the startup-quiet PTY fallback below. A source
    #     trusted to say "the prompt is ready" has to be trusted to say "the
    #     prompt is no longer ready", or it is a one-way ratchet into a lie: a
    #     fresh Codex pane, which cannot bind its rollout until its first
    #     `agent-turn-complete` names the thread, otherwise reports "ready · turn
    #     complete" for the entire first turn (measured live at 200 s).
    "working": frozenset({"transcript", "hook", "watchdog-pty"}),
    # `watchdog-pty` covers exactly one awaiting: the startup-dialog rule, which
    # may raise `awaiting(approval)` on a session no turn has ever run — trust
    # and update dialogs block before the first turn while hook-sourced idle
    # wins the display, so no proven source can ever report them.
    "awaiting": frozenset({"transcript", "hook", "watchdog-pty"}),
    # Idle may be proven (transcript/hook boundary) or a bounded inferred
    # recovery (startup-quiet PTY fallback, quiescence watchdog, PTY backstop).
    "idle": frozenset({"transcript", "hook", "pty", "watchdog", "watchdog-pty", "daemon"}),
    # Terminal states come from the PTY (process ground truth) or the daemon.
    "exited": frozenset({"pty", "daemon"}),
    "crashed": frozenset({"pty", "daemon"}),
}

# Sources whose transitions are recovery inferences, never the primary path for a
# healthy session. Everything else is proven evidence (hook/transcript/
# notification/process). The startup-quiet PTY fallback passes inferred=True
# explicitly because "pty" is also the proven source for process exits.
INFERRED_TRANSITION_SOURCES = frozenset({"watchdog", "watchdog-pty"})

# Bound on the inferred share of turn terminals before status health alarms.
# A healthy fleet reaches terminal status by proven evidence; inferred
# recoveries are defects being absorbed, and a rising rate is a regression.
STATUS_HEALTH_MAX_INFERRED_TERMINAL_RATIO = 0.05
STATUS_HEALTH_MIN_TERMINALS_FOR_RATIO_ALARM = 20
# Screen-inferred turn ends that the same turn then proved wrong, fleet-wide,
# before status health alarms. One can be a race at the boundary; a few are a
# classifier reading a working CLI as idle, which Codex's always-visible footer
# caused 1,239 times in a month before anything counted it.
STATUS_HEALTH_CONTRADICTED_IDLE_ALARM = 3
# Stuck-active alarm. Time in state alone does NOT mean stuck — a single agent
# turn legitimately stays "working" for many minutes while tools run, and an
# elapsed-time-only bound alarms on every healthy long turn (observed live).
# The signal is the absence of *evidence*: no ledger entry at all — not even a
# tool detail change — for this long while the session claims to be active.
STATUS_HEALTH_STUCK_ACTIVE_SECONDS = 900.0
# Fleet alarm bound for the classifier-drift self-check: one blind session can
# be a strange TUI state, but two independently blind sessions mean the screen
# classifier cannot read the current CLI generation at all.
STATUS_HEALTH_CLASSIFIER_BLIND_SESSIONS = 2


def session_status_health(session: Any, *, now: float | None = None) -> dict[str, Any]:
    """Per-session status-health metrics; shared by Session and the replay harness."""
    now = time.time() if now is None else now
    counters = dict(session.status_health_counters)
    return {
        "counters": counters,
        "watchdog_recoveries": session.watchdog_recoveries,
        "watchdog_recovery_actions": dict(session.watchdog_recovery_actions),
        "observer_restarts": getattr(session, "observer_restart_count", 0),
        "reopen_blocked": counters.get("reopen_blocked", 0),
        "contract_violations": counters.get("contract_violations", 0),
        "terminals": {
            "proven": counters.get("terminal_proven", 0),
            "inferred": counters.get("terminal_inferred", 0),
        },
        "terminal_latencies": list(session.terminal_latencies),
        "seconds_in_state": round(max(0.0, now - session.last_state_change_ts), 3),
        # Time since ANY observation landed (including same-state tool detail
        # updates). Long time-in-state is normal for a working turn; long
        # time-since-evidence is what indicates a stuck session.
        "seconds_since_evidence": round(
            max(0.0, now - getattr(session, "last_evidence_ts", session.last_state_change_ts)), 3
        ),
    }


def fleet_status_health(sessions: Any, *, now: float | None = None) -> dict[str, Any]:
    """Aggregate per-session status health into the fleet soak signal.

    The alarm fires when inferred recoveries exceed the healthy bound, when the
    status contract was violated, or when a session has sat in an active state
    past the stuck bound. This is the boundary the soak matrix asserts on.
    """
    now = time.time() if now is None else now
    per_session: list[dict[str, Any]] = []
    proven_terminals = 0
    inferred_terminals = 0
    watchdog_recoveries = 0
    recovery_actions: dict[str, int] = {}
    reopen_blocked = 0
    contract_violations = 0
    observer_restarts = 0
    stuck_sessions: list[str] = []
    classifier_blind_sessions: list[str] = []
    # Fleet totals for the consolidation counters (per-session values ride each
    # session's own counters dict): classifier blindness, CLI side-state
    # disagreement, and deterministically observed nested children.
    consolidation_counters: dict[str, int] = {}
    native_claims: dict[tuple[str, str], list[str]] = {}
    path_claims: dict[tuple[str, str], list[str]] = {}
    for session in sessions:
        record = session.record
        if record.backend not in AGENT_BACKENDS:
            continue
        if record.state not in {"exited", "crashed"}:
            if record.native_session_id:
                native_claims.setdefault((record.backend, record.native_session_id), []).append(
                    record.id
                )
            transcript_path = getattr(session, "transcript_path", None)
            if transcript_path:
                path_claims.setdefault(
                    (record.backend, str(transcript_path).casefold()), []
                ).append(record.id)
        health = session.status_health()
        per_session.append(
            {
                "id": record.id,
                "backend": record.backend,
                "state": record.state,
                "awaiting_reason": getattr(record, "awaiting_reason", None),
                **health,
            }
        )
        proven_terminals += health["terminals"]["proven"]
        inferred_terminals += health["terminals"]["inferred"]
        watchdog_recoveries += health["watchdog_recoveries"]
        for action, count in health["watchdog_recovery_actions"].items():
            recovery_actions[action] = recovery_actions.get(action, 0) + count
        reopen_blocked += health["reopen_blocked"]
        contract_violations += health["contract_violations"]
        observer_restarts += health["observer_restarts"]
        if (
            record.state in {"working", "awaiting"}
            and health["seconds_since_evidence"] > STATUS_HEALTH_STUCK_ACTIVE_SECONDS
        ):
            stuck_sessions.append(record.id)
        session_counters = health["counters"]
        if session_counters.get("screen_classifier_blind"):
            classifier_blind_sessions.append(record.id)
        for key in (
            "screen_classifier_blind",
            "screen_blind_repaints",
            "cli_state_disagrees",
            "nested_children_observed",
            "standing_activity_expired",
            "inferred_idle_contradicted",
        ):
            if session_counters.get(key):
                consolidation_counters[key] = (
                    consolidation_counters.get(key, 0) + session_counters[key]
                )
    terminals = proven_terminals + inferred_terminals
    inferred_ratio = inferred_terminals / terminals if terminals else 0.0
    alarm_reasons: list[str] = []
    if (
        terminals >= STATUS_HEALTH_MIN_TERMINALS_FOR_RATIO_ALARM
        and inferred_ratio > STATUS_HEALTH_MAX_INFERRED_TERMINAL_RATIO
    ):
        alarm_reasons.append("inferred_terminal_ratio_exceeded")
    if contract_violations:
        alarm_reasons.append("status_contract_violation")
    if stuck_sessions:
        alarm_reasons.append("session_stuck_active")
    # No two live sessions may claim one conversation or tail one transcript;
    # a violation is exactly the cross-attribution that renders one session's
    # status and tokens under another's identity, so it alarms.
    identity_collisions = [
        {"kind": kind, "backend": backend, "value": value, "sessions": sorted(ids)}
        for kind, claims in (
            ("native_session_id", native_claims),
            ("transcript_path", path_claims),
        )
        for (backend, value), ids in claims.items()
        if len(ids) > 1
    ]
    if identity_collisions:
        alarm_reasons.append("identity_collision")
    if len(classifier_blind_sessions) >= STATUS_HEALTH_CLASSIFIER_BLIND_SESSIONS:
        alarm_reasons.append("screen_classifier_blind")
    if (
        consolidation_counters.get("inferred_idle_contradicted", 0)
        >= STATUS_HEALTH_CONTRADICTED_IDLE_ALARM
    ):
        alarm_reasons.append("inferred_idle_contradicted")
    return {
        "terminals": {
            "proven": proven_terminals,
            "inferred": inferred_terminals,
            "inferred_ratio": round(inferred_ratio, 4),
        },
        "watchdog_recoveries": watchdog_recoveries,
        "watchdog_recovery_actions": recovery_actions,
        "reopen_blocked": reopen_blocked,
        "contract_violations": contract_violations,
        "observer_restarts": observer_restarts,
        "stuck_sessions": stuck_sessions,
        "classifier_blind_sessions": classifier_blind_sessions,
        "consolidation_counters": consolidation_counters,
        "identity_collisions": identity_collisions,
        "bounds": {
            "max_inferred_terminal_ratio": STATUS_HEALTH_MAX_INFERRED_TERMINAL_RATIO,
            "min_terminals_for_ratio_alarm": STATUS_HEALTH_MIN_TERMINALS_FOR_RATIO_ALARM,
            "stuck_active_seconds": STATUS_HEALTH_STUCK_ACTIVE_SECONDS,
            "classifier_blind_sessions": STATUS_HEALTH_CLASSIFIER_BLIND_SESSIONS,
            "contradicted_idles": STATUS_HEALTH_CONTRADICTED_IDLE_ALARM,
        },
        "alarm": bool(alarm_reasons),
        "alarm_reasons": alarm_reasons,
        "sessions": per_session,
    }


def transition_proof(source: str, inferred: bool | None = None) -> str:
    """Classify a transition as proven evidence or a recovery inference."""
    if inferred is None:
        inferred = source in INFERRED_TRANSITION_SOURCES
    return "inferred" if inferred else "proven"


# Allowance between "the agent run began" and "the CLI created its transcript",
# absorbing clock granularity and CLI startup ordering.
_TRANSCRIPT_CREATION_SLACK_SECONDS = 5.0


def file_created_at(path: Path) -> float | None:
    """Creation time for a transcript, or None when it cannot be read.

    `st_birthtime` is the real creation time where the platform provides it
    (Windows always does); `st_ctime` is the documented fallback.
    """
    try:
        stat = path.stat()
    except OSError:
        return None
    birthtime = getattr(stat, "st_birthtime", None)
    if isinstance(birthtime, int | float) and birthtime > 0:
        return float(birthtime)
    return float(stat.st_ctime)


def _safe_mtime(path: Path) -> float | None:
    """The filesystem's last-write time, for diagnostics only.

    Never a liveness signal on its own — see `_transcript_last_write_ts`.
    """
    try:
        return float(path.stat().st_mtime)
    except OSError:
        return None


#: `_tail_stat_reading`'s answer when the tailer has no current reading of the file.
_NO_TAIL_READING = object()


def _tail_stat_reading(session: Any, current: Path) -> object:
    """The tailer's mtime for ``current`` (None: the file is missing), or the sentinel.

    The sentinel means "no current first-hand reading" - the tailer follows another
    path, has not stat-ed yet, or has not stat-ed for `TRANSCRIPT_STAT_FRESH_SECONDS`
    (it is draining a backlog) - and the caller must take its own reading.
    """
    reading = getattr(session, "transcript_stat", None)
    if not reading:
        return _NO_TAIL_READING
    path, mtime, stamp = reading
    if path != current or time.monotonic() - stamp > TRANSCRIPT_STAT_FRESH_SECONDS:
        return _NO_TAIL_READING
    return mtime


def _switch_evidence_at(session: Any, last_write: float | None) -> float:
    """When this pane last gave its CLI a reason to change conversation that the
    followed file does not explain (epoch s; zero means none).

    A conversation moves only on `/new`, `/resume`, `/fork` or a turn, so the
    evidence is a submitted line (`ComposerState.last_submit_at`, which every input
    path - browser, queue, voice, approvals - stamps) or a turn-bearing hook
    (`last_turn_hook_ts`). Either is explained away by the followed file being
    written after it, because a line answered in the same conversation lands there.
    A turn hook gets the same `TRANSCRIPT_SWITCH_QUIET_SECONDS` of slack the
    staleness rule gives it: `Stop` fires just after the turn's last record is
    written, and reading that as unexplained would arm the search after every turn.
    An idle pane has neither, so the switch watcher has nothing to look for.
    """
    written = last_write or 0.0
    evidence = 0.0
    composer = getattr(session, "composer", None)
    submitted = float(getattr(composer, "last_submit_at", 0.0) or 0.0)
    if submitted > written:
        evidence = submitted
    turn = float(getattr(session, "last_turn_hook_ts", 0.0) or 0.0)
    if turn > written + TRANSCRIPT_SWITCH_QUIET_SECONDS:
        evidence = max(evidence, turn)
    return evidence


def _proof_baseline_key(current: Path | None) -> str:
    """Which followed file a baseline process proof was taken for."""
    return str(current) if current is not None else ""


def _back_off_process_proof(state: dict[str, Any]) -> None:
    """Double the minimum spacing between proofs, up to the cap."""
    spacing = float(state.get("process_proof_spacing", PROCESS_PROOF_MIN_INTERVAL_SECONDS))
    state["process_proof_spacing"] = min(spacing * 2, PROCESS_PROOF_MAX_INTERVAL_SECONDS)


def _consuming_spool_path(spool: Path) -> Path:
    """Sibling name used while a spool file is being replayed.

    Suffix-appended rather than suffix-replaced so a session id containing a dot
    cannot collide with the live spool.
    """
    return spool.parent / f"{spool.name}.consuming"


# Once a session reaches one of these the process is gone. Only the daemon (which
# observed the exit and wrote the durable history rows) may move it out again —
# e.g. relaunch, which constructs a fresh record anyway.
TERMINAL_STATES = frozenset({"exited", "crashed"})


def _record_transition_refusal(
    session: Any,
    state: SessionState,
    source: str,
    evidence: str | None,
    now: float,
    monotonic_now: float,
) -> None:
    """Ledger a rejected transition so a refused resurrection is diagnosable."""
    ledger = getattr(session, "state_transitions", None)
    if ledger is None:
        return
    ledger.append(
        {
            "ts": now,
            "monotonic": monotonic_now,
            "kind": "transition_refused",
            "state": state,
            "previous": getattr(session.record, "state", None),
            "source": source,
            "evidence": evidence,
            "reason": "terminal_latch",
        }
    )


# --- turn completions: the counter the sidebar's unread tier reads -----------
#
# "Has this agent finished saying something since I last looked?" is a question
# none of the status axes answer on their own, and it must not be answered from
# PTY traffic: a resize repaint, an idle spinner, and a finished turn are the
# same bytes. It is answered here, from the transition contract, because only
# the daemon sees every transition - and the acknowledgement is held on the
# record for the same reason a per-browser mark could not work: it has to follow
# the user between devices and survive a reload.


def is_turn_completion(previous: SessionState | None, state: SessionState) -> bool:
    """True when a transition means the agent just stopped holding the floor.

    An approval counts from any state but itself - it is the loudest thing a
    session can want, and one raised from `idle` still needs the user. Otherwise
    only `working -> idle` qualifies. `starting -> idle` is the CLI finishing its
    boot rather than the agent finishing a turn, and counting it would make every
    freshly spawned session unread before it had said anything; `awaiting -> idle`
    is the human answering the prompt, which is their own action, not news.
    """
    if state == "awaiting":
        return previous != "awaiting"
    return state == "idle" and previous == "working"


def note_turn_completion(
    session: Any, *, source: str, evidence: str | None, now: float
) -> int | None:
    """Advance the turn counter, returning the turn that just completed.

    Deliberately does not append a ledger entry of its own: the transition that
    completed the turn is already being ledgered, and carrying `turn_seq` on
    that entry says the same thing without doubling the durable timeline's write
    rate. `/api/sessions/{sid}/state-log` can still answer "why did this row
    light up?" - the answer is the entry whose `turn_seq` matches.
    """
    record = getattr(session, "record", None)
    if record is None or not hasattr(record, "turn_seq"):
        return None
    record.turn_seq = int(getattr(record, "turn_seq", 0) or 0) + 1
    record.last_turn_end_ts = now
    record.last_turn_evidence = f"{source}:{evidence}" if evidence else source
    # A hand-set unread mark is about the turns the user has already seen listed,
    # so a *new* turn retires it: the row is unread on the ordinary counter
    # comparison from here on, and leaving the pin set would suppress the dwell
    # acknowledgement of every future turn as well.
    record.unread_pin = False
    return int(record.turn_seq)


def acknowledge_turns(
    record: Any,
    turn_seq: int | None = None,
    *,
    explicit: bool = False,
    now: float | None = None,
) -> bool:
    """Mark this session read up to `turn_seq` (its current counter when None).

    Clamped to the counter the daemon has actually reached, so a stale or
    hand-written client cannot acknowledge a turn that has not happened yet and
    silently swallow the next real one. Monotone: a second device that is behind
    cannot un-read what the first already cleared, which is what makes two
    browsers and a phone converge instead of fighting. Returns True when the
    mark actually moved.

    `explicit` distinguishes a read the user is responsible for from the dwell
    timer catching up an on-screen pane. Only the former clears a hand-set
    unread pin; the implicit path is refused outright while one is set, which is
    what lets a pane you are still looking at stay unread. The client also uses
    the explicit shape when the user comes *back* to a pane they marked, since
    the pin is meant to outlive the dwell of the marking visit and nothing more;
    only the client knows which panes are on screen, so that call is made there.
    """
    pinned = bool(getattr(record, "unread_pin", False))
    if pinned and not explicit:
        return False
    if pinned:
        record.unread_pin = False
    current = int(getattr(record, "turn_seq", 0) or 0)
    target = current if turn_seq is None else min(int(turn_seq), current)
    if target <= int(getattr(record, "read_turn_seq", 0) or 0):
        # Clearing the pin is itself a state change worth publishing, even on a
        # session with no counted turn for the mark to advance over.
        return pinned
    record.read_turn_seq = target
    record.read_at = time.time() if now is None else now
    return True


def mark_unread(record: Any) -> bool:
    """Flag this session unread on the user's explicit say-so.

    Rolls the read mark back to just before the latest counted turn rather than
    to zero: "I have not read the last thing this agent said" is what the menu
    item means, and clearing the whole history would relight the row again the
    moment some other device acknowledged an older turn. Returns True when
    something actually changed, so an idempotent second call publishes nothing.
    """
    current = int(getattr(record, "turn_seq", 0) or 0)
    read = int(getattr(record, "read_turn_seq", 0) or 0)
    target = min(read, max(current - 1, 0))
    if bool(getattr(record, "unread_pin", False)) and target == read:
        return False
    record.unread_pin = True
    record.read_turn_seq = target
    record.read_at = None
    return True


def apply_state_transition(
    session: Any,
    state: SessionState,
    detail: str | None,
    *,
    source: str,
    evidence: str | None = None,
    inferred: bool | None = None,
    awaiting_reason: str | None = None,
    idle_reason: str | None = None,
    force: bool = False,
    now: float | None = None,
    monotonic_now: float | None = None,
) -> bool:
    """Single implementation of the status-transition contract.

    Both the live Session and the deterministic replay harness apply transitions
    through this function, so arbitration, the typed ledger entry, and the
    proven/inferred health counters cannot drift between production and the
    golden corpus. Returns True when the visible state actually changed.
    """
    now = time.time() if now is None else now
    monotonic_now = time.monotonic() if monotonic_now is None else monotonic_now
    record_state = getattr(session.record, "state", None)
    if record_state in TERMINAL_STATES and state not in TERMINAL_STATES and source != "daemon":
        # Terminal latch. Exit is owned by the daemon (it saw the process end and
        # wrote the durable history rows); a late hook — a spooled SessionEnd that
        # the shim recreated after the unlink, say — must not resurrect a dead
        # session to idle. `force` deliberately does not override this: force
        # reclaims arbitration between live sources, not from process reality.
        _record_transition_refusal(session, state, source, evidence, now, monotonic_now)
        return False
    if force:
        # Authoritative evidence (interrupt/abort markers, process exit,
        # lifecycle ownership changes) reclaims arbitration from any source.
        session.state_source_priority = -1
    priority = {"pty": 0, "transcript": 1, "hook": 2}.get(source, 0)
    if priority < session.state_source_priority:
        return False
    record = session.record
    if state != "awaiting":
        awaiting_reason = None
    if state != "idle":
        idle_reason = None
    previous = record.state
    previous_awaiting = getattr(record, "awaiting_reason", None)
    previous_idle_reason = getattr(record, "idle_reason", None)
    changed = (
        previous != state
        or record.state_detail != detail
        or previous_awaiting != awaiting_reason
        or previous_idle_reason != idle_reason
    )
    session.state_source_priority = priority
    if not changed:
        return False
    proof = transition_proof(source, inferred)
    # Counted here, inside the one funnel every source arbitrates through, so a
    # turn cannot be counted twice when the hook and the transcript both report
    # it: whichever lands first is the transition, and the second is the no-op
    # `changed` check that returned above. A refused transition never reaches
    # this line, so a late hook against a dead session announces nothing.
    completed_turn = (
        note_turn_completion(session, source=source, evidence=evidence, now=now)
        if is_turn_completion(previous, state)
        else None
    )
    seconds_in_previous: float | None = None
    if previous != state:
        previous_change_monotonic = getattr(session, "last_state_change_monotonic", None)
        if previous_change_monotonic is not None:
            seconds_in_previous = max(0.0, monotonic_now - previous_change_monotonic)
        session.last_state_change_ts = now
        session.last_state_change_monotonic = monotonic_now
        # The record's mirror of the same instant. Wall-clock rather than
        # monotonic because it crosses the API boundary to a browser that has no
        # access to this process's clock origin.
        record.state_since = now
    # Any accepted transition — including a same-state detail update while tools
    # run — is evidence the session is being observed. Absence of this, not time
    # in state, is what makes a session stuck.
    session.last_evidence_ts = now
    # When a block is raised, remember when: only evidence provably newer than
    # this may clear it (the ordered transcript lags the hook side channel, so a
    # record written just before the prompt can arrive just after it).
    observation_state = getattr(session, "observation_state", None)
    if isinstance(observation_state, dict):
        if state == "awaiting":
            observation_state["awaiting_since"] = now
        elif previous == "awaiting":
            observation_state.pop("awaiting_since", None)
    # Guarded so this stays callable as a pure arbitration contract by
    # lightweight stubs that carry no diagnostics buffer.
    entry = {
        "ts": now,
        "monotonic": monotonic_now,
        "kind": "transition",
        "previous": previous,
        "state": state,
        "detail": detail,
        "awaiting_reason": awaiting_reason,
        "idle_reason": idle_reason,
        "source": source,
        "priority": priority,
        "evidence": evidence,
        "proof": proof,
        "allowed_source": source in STATE_EVIDENCE_SOURCES.get(state, frozenset()),
        "seconds_in_previous": (
            round(seconds_in_previous, 3) if seconds_in_previous is not None else None
        ),
    }
    # Present only on the transitions that completed a turn, so the timeline can
    # be filtered to them without carrying a null on every other row.
    if completed_turn is not None:
        entry["turn_seq"] = completed_turn
    ledger = getattr(session, "state_transitions", None)
    if ledger is not None:
        ledger.append(entry)
    # Real state changes also go to their own ring so a busy turn's detail churn
    # cannot evict the history that explains how the session got here.
    if previous != state:
        changes = getattr(session, "state_changes", None)
        if changes is not None:
            changes.append(entry)
    counters = getattr(session, "status_health_counters", None)
    if counters is not None and previous != state:
        counters["transitions"] = counters.get("transitions", 0) + 1
        counters[proof] = counters.get(proof, 0) + 1
        if proof == "inferred":
            key = f"inferred:{source}"
            counters[key] = counters.get(key, 0) + 1
        if source not in STATE_EVIDENCE_SOURCES.get(state, frozenset()):
            counters["contract_violations"] = counters.get("contract_violations", 0) + 1
        if previous in {"working", "awaiting"} and state in {"idle", "exited", "crashed"}:
            counters[f"terminal_{proof}"] = counters.get(f"terminal_{proof}", 0) + 1
            latencies = getattr(session, "terminal_latencies", None)
            if latencies is not None and seconds_in_previous is not None:
                latencies.append({"proof": proof, "seconds": round(seconds_in_previous, 3)})
    # A turn *opening* proves the composer was submitted, whichever path wrote
    # the carriage return — a queue delivery, a voice send, and a keystroke are
    # the same byte to the PTY but only one of them passes through the input
    # handler that tracks them. An ended session has no composer at all.
    #
    # Gated on an actual state change, not on reaching this line: a same-state
    # detail update is a tool call inside a turn already running, and a CLI that
    # accepts typing mid-turn (Claude queues it) would otherwise have the
    # operator's half-written follow-up erased by the next tool the agent ran.
    composer = getattr(session, "composer", None)
    if previous != state and state in {"working", "exited", "crashed"}:
        if composer is not None and clear_composer(composer) and ledger is not None:
            ledger.append({"ts": now, "kind": "composer", "action": "cleared", "reason": state})
        # The same proof retires a delivery the CLI was not seen to take: whatever
        # opened this turn submitted the composer, so the body the queue left
        # there is no longer standing and the next delivery must not stay blocked
        # on it (`prompt_queue`, `composer_input.PendingSubmit`).
        retired = clear_pending_submit(session)
        if retired is not None:
            log.info(
                "session %s: queue delivery %s is no longer unsubmitted (%s)",
                getattr(record, "id", "?"),
                retired.message_id,
                state,
            )
    record.state = state
    record.state_detail = detail
    if hasattr(record, "awaiting_reason"):
        record.awaiting_reason = awaiting_reason
    if hasattr(record, "idle_reason"):
        record.idle_reason = idle_reason
    return True


def note_remote_shell_submission(session: Any, data: str | bytes) -> bool:
    """Move an idle remote shell to running when the operator submits a command."""

    if isinstance(data, bytes):
        submitted = b"\r" in data or b"\n" in data
    else:
        submitted = "\r" in data or "\n" in data
    if (
        not submitted
        or getattr(session.record, "backend", None) != "shell"
        or getattr(session.record, "runtime_boundary", "local") != "remote"
        or session.record.state != "idle"
    ):
        return False
    changed = apply_state_transition(
        session,
        "running",
        "Remote command running",
        source="daemon",
        evidence="remote_shell_submission",
        force=True,
    )
    if changed:
        session.publish_update()
    return changed


# --- standing-activity annotations (the fifth status axis) -------------------
#
# Standing engagements — an armed /loop, a cron schedule, background tasks,
# live subagents — are annotations on the session, never states: they change
# nothing about SessionState, awaiting_reason, or delivery. Shared by the live
# Session and the replay harness the same way apply_state_transition is, so the
# add/refresh/expire/clear discipline cannot drift from the golden corpus.
# Every mutation lands in the transition ledger as a non-transition entry
# (kind "standing_activity", action added|updated|removed|expired).

# Grace added to evidence-implied expiries so a healthy re-arm (a loop wakeup
# firing and the model re-scheduling) does not flap the annotation.
STANDING_ACTIVITY_TTL_SLACK_SECONDS = 120.0
# Annotations refreshed by evidence recency (subagents, background tasks)
# decay after this long without any supporting evidence.
STANDING_ACTIVITY_QUIET_SECONDS = 120.0


def _standing_activity_ledger(
    session: Any,
    action: str,
    activity: StandingActivity,
    now: float,
    evidence: str | None = None,
) -> None:
    ledger = getattr(session, "state_transitions", None)
    if ledger is None:
        return
    ledger.append(
        {
            "ts": now,
            "kind": "standing_activity",
            "action": action,
            "activity": activity.kind,
            "source": activity.source,
            "evidence": evidence if evidence is not None else activity.evidence,
            "count": activity.count,
            "expires_at": activity.expires_at,
            "detail": activity.detail,
        }
    )


#: Annotation kinds that mean work is running *right now*, as opposed to a
#: scheduled engagement (`loop`, `cron`) with nothing in flight. This is the same
#: split the dot uses (`hasRunningActivity` in the frontend) and the one the
#: notification path suppresses on: an idle session with live subagents has not
#: finished, while an idle session with an armed loop genuinely has.
RUNNING_ACTIVITY_KINDS: frozenset[str] = frozenset({"subagents", "background_tasks"})

#: Ceiling on how far back the running-work anchor may be dragged by the turn it
#: is anchored to. Mirrors `MAX_TURN_DURATION_SECONDS` in `observation.py`, which
#: is the length past which a turn is treated as an unclosed boundary rather than
#: a measurement — a start that stale is exactly the input that would publish
#: "this request has run 9 hours" on a session that was idle overnight.
MAX_RUNNING_WORK_ANCHOR_AGE_SECONDS = 6 * 60 * 60


def _latch_running_work(record: Any, kind: str, now: float) -> None:
    """Anchor `running_work_since` the first time running work opens.

    Anchored to the **dispatching turn**, not to the annotation. A workflow's
    first subagent registers seconds-to-minutes after the operator asked for the
    work, and the question the anchor answers is how long the request has been
    going, not how long the newest agent has.

    Latching once is the whole point: `set_standing_activity` is also the refresh
    path, and a running annotation's count reaches zero for seconds at a time
    between a workflow's phases (measured live 2026-08-19: a 37-minute run whose
    subagent count emptied and re-opened four seconds later). Re-anchoring on
    those would report a long multi-phase run as however long its newest phase
    has lasted, which is the failure this field exists to remove.
    """
    if kind not in RUNNING_ACTIVITY_KINDS or record.running_work_since is not None:
        return
    started = record.turn_started_at
    usable = (
        isinstance(started, int | float)
        and not isinstance(started, bool)
        and 0.0 < float(started) <= now
        and now - float(started) <= MAX_RUNNING_WORK_ANCHOR_AGE_SECONDS
    )
    record.running_work_since = float(started) if usable else now


def settle_running_work_anchor(record: Any) -> bool:
    """Release the anchor when a closing root turn leaves nothing running.

    Called at every root-turn close. Nothing running at that moment is the one
    observable that means the request is over: the main loop came back, finished
    a turn, and left no agents behind. The close that *does* have running work —
    the hand-off, where the harness ends its turn precisely so background agents
    can carry on — keeps the anchor, which is the case the field exists for.

    Deliberately not driven by the annotations emptying on their own. They expire
    on a quiet timer and they gap between phases, and a request is not over
    because its evidence went quiet for two minutes.
    """
    if record.running_work_since is None:
        return False
    if any(activity.kind in RUNNING_ACTIVITY_KINDS for activity in record.standing_activity):
        return False
    record.running_work_since = None
    return True


def set_standing_activity(
    session: Any,
    kind: StandingActivityKind,
    *,
    source: str,
    evidence: str,
    expires_at: float | None = None,
    count: int | None = None,
    detail: str | None = None,
    since: float | None = None,
    now: float | None = None,
) -> bool:
    """Add or refresh one annotation. Returns True when the visible set changed.

    ``count``/``detail`` left at None keep an existing annotation's values, so a
    corroborating source that cannot know them (the PTY's background-wait line
    knows *that* tasks run, not how many) refreshes without clobbering the
    counting source. A pure TTL refresh (unchanged count and detail) updates the
    expiry silently: subagent/background evidence renews at tool-record cadence,
    and ledgering or fanning out every renewal would bury the entries that matter.
    """
    now = time.time() if now is None else now
    record = session.record
    _latch_running_work(record, kind, now)
    for activity in record.standing_activity:
        if activity.kind != kind:
            continue
        next_count = activity.count if count is None else count
        next_detail = activity.detail if detail is None else detail
        changed = bool(activity.count != next_count or activity.detail != next_detail)
        activity.source = source
        activity.evidence = evidence
        activity.expires_at = expires_at
        activity.count = next_count
        activity.detail = next_detail
        if changed:
            _standing_activity_ledger(session, "updated", activity, now)
        return changed
    activity = StandingActivity(
        kind=kind,
        source=source,
        evidence=evidence,
        since=now if since is None else since,
        expires_at=expires_at,
        count=1 if count is None else count,
        detail=detail,
    )
    record.standing_activity.append(activity)
    _standing_activity_ledger(session, "added", activity, now)
    return True


def standing_activity_kinds(session: Any) -> list[str]:
    """The open annotation kinds, for callers that only need the shape of the set.

    Events carry this rather than whole annotations: a consumer deciding whether
    to interrupt the human needs to know *that* subagents are running, never
    their count, source, or expiry, and a fat payload on every transition is paid
    by every websocket client.
    """
    record = getattr(session, "record", None)
    return [activity.kind for activity in getattr(record, "standing_activity", ()) or ()]


def clear_standing_activity(
    session: Any,
    kind: StandingActivityKind,
    *,
    evidence: str,
    now: float | None = None,
) -> bool:
    """Positively clear one annotation. Returns True when it existed."""
    now = time.time() if now is None else now
    record = session.record
    for activity in record.standing_activity:
        if activity.kind == kind:
            record.standing_activity.remove(activity)
            _standing_activity_ledger(session, "removed", activity, now, evidence=evidence)
            return True
    return False


def expire_standing_activity(session: Any, *, now: float | None = None) -> list[str]:
    """TTL sweep: drop every annotation past its expiry. Returns dropped kinds.

    An expiry is an annotation that was never positively cleared — usually the
    normal decay path (a loop that stopped being re-armed), but a rising rate is
    a drift signal, so each one also counts in status health.
    """
    now = time.time() if now is None else now
    record = session.record
    expired = [
        activity
        for activity in record.standing_activity
        if activity.expires_at is not None and now >= activity.expires_at
    ]
    if not expired:
        return []
    counters = getattr(session, "status_health_counters", None)
    for activity in expired:
        record.standing_activity.remove(activity)
        _standing_activity_ledger(session, "expired", activity, now)
        if counters is not None:
            counters["standing_activity_expired"] = counters.get("standing_activity_expired", 0) + 1
    return [activity.kind for activity in expired]


def clear_all_standing_activity(session: Any, *, evidence: str, now: float | None = None) -> bool:
    """Run-scope clear for lifecycle seams (rollover, heal, promote, demote, end).

    The annotations belong to the agent run that just ended; carrying any of
    them into the successor is the annotation-axis version of cross-attribution.
    """
    now = time.time() if now is None else now
    record = session.record
    # The anchor is scoped to the annotations it was latched from, so it goes
    # with them. Unlike the per-kind clear — which is also how a workflow's
    # subagent count reaches zero between phases, and must leave the anchor
    # standing — this one is a statement that the run holds nothing at all.
    released = record.running_work_since is not None
    record.running_work_since = None
    if not record.standing_activity:
        return released
    for activity in tuple(record.standing_activity):
        _standing_activity_ledger(session, "removed", activity, now, evidence=evidence)
    record.standing_activity.clear()
    return True


def revoke_approval_policy(session: Any, *, evidence: str) -> bool:
    """Return an auto-approval grant to `wait` at a run-identity seam.

    Belt and braces on purpose. `ApprovalPolicy.effective_mode` already refuses
    to apply a grant whose `run_id` is not the session's current one, so this
    cannot be the thing that keeps authority correct — it runs at exactly the
    seams that change `agent_run_id`, so by the time it is reached the grant is
    already inert.

    What it fixes is legibility: without it the record keeps rendering
    "allow_all" in the strip and the sidebar badge for a conversation where it
    no longer applies, and an operator reading a mode that is silently not in
    effect is how a safety control loses its meaning.
    """
    record = session.record
    if record.approval_policy.mode == "wait":
        return False
    previous = record.approval_policy
    record.approval_policy = ApprovalPolicy()
    transitions = getattr(session, "state_transitions", None)
    if transitions is not None:
        transitions.append(
            {
                "ts": time.time(),
                "kind": "approval_mode_revoked",
                "evidence": evidence,
                "previous_mode": previous.mode,
                "auto_approved": previous.auto_approved,
            }
        )
    return True


#: Ordered weakest-first, so "is this mode within the ceiling" is an index
#: comparison rather than a table of pairs that can disagree with itself.
_APPROVAL_STRENGTH = {mode: index for index, mode in enumerate(APPROVAL_MODES)}


def approval_mode_within(mode: str, ceiling: str) -> bool:
    """Whether `mode` is no stronger than `ceiling`. Unknown values fail closed."""
    if mode not in _APPROVAL_STRENGTH or ceiling not in _APPROVAL_STRENGTH:
        return False
    return _APPROVAL_STRENGTH[mode] <= _APPROVAL_STRENGTH[ceiling]


def set_approval_mode(
    session: Any,
    mode: ApprovalMode,
    *,
    rules: list[str],
    ttl_seconds: float,
    max_auto: int,
    set_by: str,
    now: float | None = None,
) -> ApprovalPolicy:
    """Grant, change, or revoke this conversation's auto-approval mode.

    The grant binds to the session's *current* `agent_run_id` and always carries
    an expiry, so there is no path by which an operator produces standing
    authority: the two ways this ends without anyone acting are the clock and
    the answer budget, and both are set here rather than left optional.

    Counters reset on every change, including a change between two non-`wait`
    modes. A grant is the unit being authorized, so carrying a spent budget into
    a fresh one would let a session that had exhausted `allowlisted` be handed a
    silent zero-budget `allow_all`.
    """
    now = time.time() if now is None else now
    record = session.record
    previous: ApprovalPolicy = record.approval_policy
    granted: ApprovalPolicy
    if mode == "wait":
        granted = ApprovalPolicy()
    else:
        granted = ApprovalPolicy(
            mode=mode,
            run_id=record.agent_run_id or None,
            expires_at=now + max(1.0, ttl_seconds),
            granted_at=now,
            set_by=set_by[:64],
            rules=list(rules) if mode == "allowlisted" else [],
            max_auto=max(1, max_auto),
        )
    record.approval_policy = granted
    transitions = getattr(session, "state_transitions", None)
    if transitions is not None:
        transitions.append(
            {
                "ts": now,
                "kind": "approval_mode_set",
                "mode": mode,
                "previous_mode": previous.mode,
                "set_by": set_by[:64],
                "run_id": granted.run_id,
                "expires_at": granted.expires_at,
                "rules": len(granted.rules),
                "max_auto": granted.max_auto,
                # The count the retired grant reached, so the timeline answers
                # "how much did that mode actually do" after it is gone.
                "previous_auto_approved": previous.auto_approved,
            }
        )
    return granted


# Exit codes that signal a clean or intentionally-interrupted shutdown rather
# than a crash. 0 is a normal exit; 130 is the POSIX 128+SIGINT convention;
# STATUS_CONTROL_C_EXIT (0xC000013A) is what Windows reports for a console app
# terminated by Ctrl+C. Quitting an interactive agent (double Ctrl+C, /exit)
# lands on one of these, so it must not be surfaced as "crashed".
CLEAN_EXIT_CODES = frozenset({0, 130, 0xC000013A, -1073741510})

# The `SessionState` members that mean the process is gone. An ended session is
# retained in the live table (its scrollback and exit code are what a task result
# is read from), so "is it still running" is this test rather than a lookup miss.
# Defined beside the lifecycle it describes rather than in each consumer: the
# names are not guessable from the outside ("ended" is not one of them), and a
# consumer that guessed wrong reported a finished one-shot step as still running.
TERMINAL_SESSION_STATES = frozenset({"exited", "crashed"})


def terminal_exit_outcome(
    completion_mode: str, *, stopping: bool, exit_code: int | None, reason: str
) -> tuple[SessionState, str, str | None]:
    """Map a PTY root exit to the user-visible terminal lifecycle."""
    completed = completion_mode == "one_shot" and exit_code == 0
    # An unreadable exit code (None) is not treated as a crash: we only flag a
    # crash when the process reports a code that is neither clean nor an interrupt.
    clean = stopping or completed or exit_code is None or exit_code in CLEAN_EXIT_CODES
    state: SessionState = "exited" if clean else "crashed"
    final_reason = "completed" if completed else reason
    detail = (
        f"exit code {exit_code}"
        if completion_mode == "one_shot" and exit_code is not None
        else None
    )
    return state, final_reason, detail


WatchdogAction = Literal[
    "none",
    "force_idle_ended",
    "force_idle_pty",
    "resume_working",
    "begin_pty_turn",
    "end_pty_turn",
    "startup_dialog_block",
    "startup_dialog_clear",
    "terminal_status_block",
]

# What the CLI is showing right now, read from named parts of its terminal
# evidence. Agent-owned viewers deliberately return `uninformative`: their body
# text describes another screen and must not be mistaken for live lifecycle
# evidence by any PTY consumer.
PtyTailState = Literal[
    "working",
    "approval",
    "authentication",
    "transport_ended",
    "idle",
    "uninformative",
    "unknown",
]
ScreenRuleState = Literal[
    "working",
    "approval",
    "authentication",
    "transport_ended",
    "idle",
    "background_wait",
    "uninformative",
]
ScreenRegionKind = Literal[
    "whole_tail",
    "bottom_non_empty_lines",
    "after_last_prompt_marker",
    "osc_title",
    "osc_progress",
    "osc_status",
]


@dataclass(frozen=True, slots=True)
class ScreenRegion:
    kind: ScreenRegionKind
    lines: int = 0


@dataclass(frozen=True, slots=True)
class ScreenRule:
    id: str
    state: ScreenRuleState
    region: ScreenRegion
    predicate: re.Pattern[str]
    backends: frozenset[str] | None = None
    #: ASCII text every match of `predicate` contains, case-insensitively. A tail
    #: that lacks any of it cannot match, and is answered without running the
    #: predicate (`_screen_needles`). A `_contains` predicate needs none declared:
    #: its literal is its needle.
    requires: tuple[str, ...] = ()


WHOLE_TAIL = ScreenRegion("whole_tail")
AFTER_LAST_PROMPT_MARKER = ScreenRegion("after_last_prompt_marker")
OSC_TITLE = ScreenRegion("osc_title")
OSC_PROGRESS = ScreenRegion("osc_progress")
#: A harness's own OSC 7501 run state, as `TerminalStatus.summary`. Present only for a
#: harness declaring `terminal_status_protocol`; empty for every other pane.
OSC_STATUS = ScreenRegion("osc_status")


def bottom_non_empty_lines(lines: int) -> ScreenRegion:
    if lines < 1:
        raise ValueError("screen region line count must be positive")
    return ScreenRegion("bottom_non_empty_lines", lines)


#: The literal behind every `_contains` predicate, which is that rule's needle.
_LITERAL_PREDICATES: dict[re.Pattern[str], str] = {}


def _contains(value: str) -> re.Pattern[str]:
    pattern = re.compile(re.escape(value), re.IGNORECASE)
    _LITERAL_PREDICATES[pattern] = value
    return pattern


# Declared order is conflict precedence. The first matching rule wins.
# Viewer predicates are deliberately conjunctive and footer-scoped so ordinary
# transcript prose containing words such as "model" or "resume" cannot hide a
# live state reading.
PTY_RULES: tuple[ScreenRule, ...] = (
    ScreenRule(
        "viewer.model_picker",
        "uninformative",
        bottom_non_empty_lines(12),
        re.compile(r"(?is)(?:select|choose) (?:a )?model.*(?:enter to select|esc to cancel)"),
    ),
    ScreenRule(
        "viewer.resume_list",
        "uninformative",
        bottom_non_empty_lines(12),
        re.compile(
            r"(?is)resume (?:a )?(?:conversation|session).*(?:enter to select|esc to cancel)"
        ),
    ),
    ScreenRule(
        "viewer.transcript",
        "uninformative",
        bottom_non_empty_lines(12),
        re.compile(r"(?is)transcript.*(?:esc to (?:close|go back)|press q to (?:quit|close))"),
    ),
    # Claude Code's agents view, which `←` on an empty composer opens (measured
    # 2026-10-18, v2.1.302): a list of every background session on the machine over
    # a composer of its own whose Enter *creates a new session*. Its list rows carry
    # the `…` the spinner rule keys on, so it used to read as `working`; and a
    # delivery written into it would start a stray agent rather than reach this one.
    # Keyed on its footer alone, whose two observed forms are its own.
    ScreenRule(
        "viewer.claude_agents",
        "uninformative",
        bottom_non_empty_lines(3),
        re.compile(
            r"(?i)\benter to (?:return|create)\b[^\n]*·[^\n]*(?:space to reply|esc to clear)"
        ),
        frozenset({"claude"}),
        requires=("enter to",),
    ),
    ScreenRule(
        "viewer.omp_model_picker",
        "uninformative",
        bottom_non_empty_lines(12),
        re.compile(r"(?is)all available models.*enter assign roles.*type to search.*esc close"),
    ),
    ScreenRule(
        "viewer.omp_session_tree",
        "uninformative",
        bottom_non_empty_lines(12),
        re.compile(r"(?is)session tree.*enter: switch.*search:"),
    ),
    ScreenRule(
        "ssh.authentication.host_key",
        "authentication",
        bottom_non_empty_lines(12),
        re.compile(r"(?is)are you sure you want to continue connecting.*(?:yes/no|fingerprint)"),
    ),
    ScreenRule(
        "ssh.authentication.password",
        "authentication",
        bottom_non_empty_lines(6),
        re.compile(
            r"(?im)(?:^|\n)(?:[^@\n]{1,80}@[^:\n]{1,160}'s password|"
            r"enter passphrase for key '[^'\n]{1,240}'):\s*$"
        ),
    ),
    ScreenRule(
        "ssh.authentication.challenge",
        "authentication",
        bottom_non_empty_lines(10),
        re.compile(
            r"(?im)(?:verification|authentication|one[- ]time|security) code\s*:|"
            r"keyboard-interactive|\b(?:otp|mfa|duo)\b[^\n]*:\s*$"
        ),
    ),
    ScreenRule(
        "ssh.transport.connection_closed",
        "transport_ended",
        bottom_non_empty_lines(8),
        re.compile(r"(?im)connection (?:to .+ )?closed"),
    ),
    ScreenRule(
        "ssh.transport.client_loop",
        "transport_ended",
        bottom_non_empty_lines(8),
        re.compile(r"(?im)client_loop:[^\n]*(?:broken pipe|connection reset|timed out)"),
    ),
    ScreenRule(
        "ssh.transport.failure",
        "transport_ended",
        bottom_non_empty_lines(8),
        re.compile(
            r"(?im)(?:connection reset|broken pipe|timeout, server not responding|"
            r"connection timed out)"
        ),
    ),
    # A harness's own run state (OSC 7501, `terminal_status.py`), which is the CLI
    # saying what it is doing rather than the screen being read for it. After the
    # viewer and ssh rules, so a picker it opened still reads as uninformative, and
    # ahead of every footer rule: Antigravity's working footer is "esc to cancel",
    # which `approval.cancel` would read as a dialog, and its idle one is the "? for
    # shortcuts" that `idle.shortcuts` keys on whatever the agent is doing.
    ScreenRule("status.osc7501.blocked", "approval", OSC_STATUS, re.compile(r"^state=blocked\b")),
    ScreenRule("status.osc7501.working", "working", OSC_STATUS, re.compile(r"^state=working\b")),
    ScreenRule(
        "status.osc7501.idle", "idle", OSC_STATUS, re.compile(r"^state=(?:idle|done)\b")
    ),
    ScreenRule(
        "approval.question", "approval", AFTER_LAST_PROMPT_MARKER, _contains("do you want to")
    ),
    ScreenRule(
        "approval.command",
        "approval",
        AFTER_LAST_PROMPT_MARKER,
        _contains("allow this command"),
    ),
    ScreenRule("approval.codex", "approval", AFTER_LAST_PROMPT_MARKER, _contains("allow codex to")),
    ScreenRule("approval.cancel", "approval", AFTER_LAST_PROMPT_MARKER, _contains("esc to cancel")),
    ScreenRule("approval.amend", "approval", AFTER_LAST_PROMPT_MARKER, _contains("tab to amend")),
    ScreenRule(
        "approval.confirm",
        "approval",
        AFTER_LAST_PROMPT_MARKER,
        _contains("enter to confirm"),
    ),
    ScreenRule(
        "working.interrupt",
        "working",
        AFTER_LAST_PROMPT_MARKER,
        _contains("esc to interrupt"),
    ),
    ScreenRule(
        "working.spinner",
        "working",
        AFTER_LAST_PROMPT_MARKER,
        _contains("…"),
        frozenset({"claude"}),
    ),
    # Captured from pi 0.84.1 on Windows ConPTY, 2026-08-10. pi paints a
    # braille spinner and the literal word on the normal screen while a turn
    # runs: " ⠏ Working...". Scoped to the bottom lines rather than the whole
    # tail so a transcript that merely contains the word cannot fake it.
    #
    # pi gets a working marker and deliberately no idle marker. Its persistent
    # status footer ("$0.000 (sub) 0.0%/272k … gpt-5.6-sol • medium") is present
    # on *both* the idle and the working screen, so it identifies the harness,
    # not the state. Keying idle on it would mean asserting "no working marker",
    # which reads any pi dialog this capture did not cover as ready-for-input —
    # a false safe, and the codebase records that as the dangerous direction.
    # A working-only rule can block delivery or detect activity but can never
    # grant safety, and pi's hooks already prove idle.
    ScreenRule(
        "working.pi_spinner",
        "working",
        bottom_non_empty_lines(6),
        re.compile(r"(?i)\bworking\.\.\."),
        frozenset({"pi"}),
    ),
    ScreenRule("idle.shortcuts", "idle", AFTER_LAST_PROMPT_MARKER, _contains("? for shortcuts")),
    ScreenRule(
        "idle.mode_cycle",
        "idle",
        AFTER_LAST_PROMPT_MARKER,
        _contains("(shift+tab to cycle)"),
    ),
    ScreenRule(
        "idle.omp_prompt",
        "idle",
        bottom_non_empty_lines(4),
        re.compile(r"(?is)π\s*>.*\(sub\)\s*▶"),
    ),
    ScreenRule(
        "background.still_running",
        "background_wait",
        AFTER_LAST_PROMPT_MARKER,
        re.compile(r"\d+\s+[a-z]+s?\s+still running", re.IGNORECASE),
        requires=("still running",),
    ),
    ScreenRule(
        "background.waiting_count",
        "background_wait",
        AFTER_LAST_PROMPT_MARKER,
        re.compile(r"waiting for\s+\d+\s+background task", re.IGNORECASE),
        requires=("waiting for", "background task"),
    ),
)


def _screen_needles(rule: ScreenRule) -> tuple[str, ...]:
    """The lowercased text a match of ``rule`` must contain; empty when unknown.

    Only ASCII needles qualify, because `_casefolded` proves its equivalence with
    the regex engine's case folding for ASCII alone.
    """
    literal = _LITERAL_PREDICATES.get(rule.predicate)
    needles = rule.requires or ((literal,) if literal is not None else ())
    if not needles or not all(needle.isascii() for needle in needles):
        return ()
    return tuple(needle.lower() for needle in needles)


#: Each rule's needles, in `PTY_RULES` order.
_PTY_RULE_NEEDLES = tuple(_screen_needles(rule) for rule in PTY_RULES)

_PROMPT_FRAME_RULES = tuple(
    rule for rule in PTY_RULES if rule.region.kind == "after_last_prompt_marker"
)
_PROMPT_FRAME_MARKERS = tuple(
    (rule.predicate, _screen_needles(rule)) for rule in _PROMPT_FRAME_RULES
)

#: The only characters `re.IGNORECASE` folds onto an ASCII letter that `str.lower`
#: does not: U+0130 and U+0131 onto i, U+017F onto s (measured over every code
#: point; U+212A, the Kelvin sign, lowers to k under both). U+0130 is also the one
#: character `str.lower` turns into two.
_FOLD_EXCEPTIONS = ("\u0130", "\u0131", "\u017f")


def _casefolded(normalized: str) -> str | None:
    """``normalized.lower()``, when ``needle in`` it answers exactly what a
    case-insensitive regex scan for that ASCII needle would; otherwise None.

    Ten of the rules look for fixed phrases that most screens do not show, and
    each scan of a 32 KiB tail cost about 90 us (one regex, 430 us), so on a
    screen without them most of a classification was spent proving absences.
    A substring test on the lowered tail proves the same absence in C, and the
    predicate still runs, unchanged, wherever its needle is present. Within the
    three exceptions above the two disagree, so a tail containing one is
    classified the slow way.
    """
    if any(character in normalized for character in _FOLD_EXCEPTIONS):
        return None
    return normalized.lower()


def _absent(needles: tuple[str, ...], folded: str | None) -> bool:
    """True when a rule with these needles provably cannot match the tail."""
    return folded is not None and any(needle not in folded for needle in needles)


# Escape sequences ride the same byte stream as the text and break it two ways.
# Window titles (OSC 0/2) carry arbitrary task text the CLI rewrites while
# working — text that could contain any marker, including the spinner ellipsis —
# so they are removed outright (including one the tail window cut mid-write).
# Cursor and styling codes land *inside* phrases: the current CLI positions
# every word of "Enter to confirm · Esc to cancel" at an absolute column
# (`Enter\x1b[8Gto\x1b[11Gconfirm`), so the spacing exists only as cursor
# movement and the marker is not a contiguous substring of the raw stream.
# Cursor movement therefore reads as a space, styling as nothing, and runs of
# whitespace collapse — restoring write-order prose, which is what the ordering
# comparison has always meant.
_OSC_TITLE_SEQUENCE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_OSC_TITLE_UNTERMINATED = re.compile(r"\x1b\][^\x07\x1b]*\Z")
_CSI_CURSOR_MOVEMENT = re.compile(r"\x1b\[[0-9;]*[ABCDEFGHfd]")
_CSI_OR_SIMPLE_ESCAPE = re.compile(r"\x1b\[[0-9;:?<=>]*[A-Za-z@`~]|\x1b[=>()#][0-9A-Za-z]?")
_TAIL_HORIZONTAL_WHITESPACE_RUN = re.compile(r"[^\S\r\n\x0b\x0c]+|[\x00-\x08\x0b\x0c\x0e-\x1f]+")


def _normalize_tail_text(tail: str) -> str:
    text = _OSC_TITLE_UNTERMINATED.sub("", _OSC_TITLE_SEQUENCE.sub("", tail))
    text = _CSI_CURSOR_MOVEMENT.sub(" ", text)
    text = _CSI_OR_SIMPLE_ESCAPE.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return _TAIL_HORIZONTAL_WHITESPACE_RUN.sub(" ", text)


def screen_region_text(
    region: ScreenRegion,
    normalized_tail: str,
    *,
    osc_title: str | None = None,
    osc_progress: str | None = None,
    osc_status: str | None = None,
    folded: str | None = None,
) -> str:
    """The part of a normalized tail a rule reads.

    ``folded`` is `_casefolded(normalized_tail)` when the caller already has it;
    without it the marker search proves nothing absent and scans every marker.
    """
    if region.kind == "whole_tail":
        return normalized_tail
    if region.kind == "bottom_non_empty_lines":
        lines = [line for line in normalized_tail.splitlines() if line.strip()]
        return "\n".join(lines[-region.lines :])
    if region.kind == "osc_title":
        return osc_title or ""
    if region.kind == "osc_progress":
        return osc_progress or ""
    if region.kind == "osc_status":
        return osc_status or ""
    starts = [
        match.start()
        for predicate, needles in _PROMPT_FRAME_MARKERS
        if not _absent(needles, folded)
        for match in predicate.finditer(normalized_tail)
    ]
    return normalized_tail[max(starts, default=0) :]


def pty_tail_explain(
    tail: str,
    *,
    backend: str | None = None,
    cli_state_status: str | None = None,
    osc_title: str | None = None,
    osc_progress: str | None = None,
    osc_status: str | None = None,
) -> dict[str, Any]:
    """Return the effective classifier outcome and bounded evidence for every rule.

    Claude's raw ConPTY stream is a write log, not a terminal-cell snapshot. During
    parallel tool use its spinner can repaint after a permission dialog while the
    dialog remains visibly active elsewhere on screen. Claude's own per-process
    state reports ``waiting`` for exactly that dialog lifetime, so it conservatively
    corroborates approval and prevents append order from hiding the prompt. Its
    ``busy`` state also vetoes a raw idle frame: one parallel tool can repaint the
    input prompt after it finishes while a sibling tool is still running.
    """
    normalized = _normalize_tail_text(tail)
    folded = _casefolded(normalized)
    # Most rules share one of only a few regions. Computing the region per rule
    # repeatedly rescanned the whole 32 KiB tail, including every prompt-frame
    # regular expression, for each readiness evaluation. Fleet snapshots evaluate
    # every session, so that redundant scan became a daemon event-loop hot path.
    regions: dict[ScreenRegion, str] = {}
    evaluations: list[dict[str, Any]] = []
    outcome: PtyTailState = "unknown"
    for rule, needles in zip(PTY_RULES, _PTY_RULE_NEEDLES, strict=True):
        applicable = rule.backends is None or backend is None or backend in rule.backends
        text = regions.get(rule.region)
        if text is None:
            text = screen_region_text(
                rule.region,
                normalized,
                osc_title=osc_title,
                osc_progress=osc_progress,
                osc_status=osc_status,
                folded=folded,
            )
            regions[rule.region] = text
        # Every region is a part of the normalized tail (or an OSC string, which
        # no needle-bearing rule reads), so a needle absent from the whole tail is
        # absent from the region too.
        matched = (
            applicable
            and not _absent(needles, folded)
            and rule.predicate.search(text) is not None
        )
        evaluations.append(
            {
                "id": rule.id,
                "state": rule.state,
                "applicable": applicable,
                "region": rule.region.kind,
                "region_lines": rule.region.lines or None,
                "matched": matched,
                "preview": text[-240:],
            }
        )
        if matched and rule.state != "background_wait" and outcome == "unknown":
            outcome = cast(PtyTailState, rule.state)
    screen_outcome = outcome
    if outcome == "authentication" and any(
        item["matched"] and str(item["id"]).startswith("ssh.authentication.")
        for item in evaluations
    ):
        for item in evaluations:
            item["preview"] = "[SSH authentication prompt withheld]"
    normalized_cli_status = str(cli_state_status or "").strip().lower() or None
    # A CLI-state reading may only arbitrate for a harness that actually publishes
    # one, which the descriptor declares (`publishes_cli_state`). `None` is the
    # caller that did not name a backend while supplying a reading, and only the
    # readers of such a file do that.
    cli_state_arbitrates = backend is None or publishes_cli_state(backend)
    cli_waiting = cli_state_arbitrates and normalized_cli_status == "waiting"
    cli_busy_overrides_idle = (
        cli_state_arbitrates and normalized_cli_status == "busy" and screen_outcome == "idle"
    )
    if cli_waiting:
        outcome = "approval"
    elif cli_busy_overrides_idle:
        outcome = "working"
    if cli_waiting:
        outcome_source = "cli_state_waiting"
    elif cli_busy_overrides_idle:
        outcome_source = "cli_state_busy"
    else:
        outcome_source = "screen"
    return {
        "outcome": outcome,
        "screen_outcome": screen_outcome,
        "outcome_source": outcome_source,
        "cli_state_status": normalized_cli_status,
        "rules": evaluations,
    }


def pty_tail_waiting_on_background(tail: str, *, backend: str | None = None) -> bool:
    """True when the live frame shows the CLI waiting on background work."""
    return explanation_waits_on_background(pty_tail_explain(tail, backend=backend))


def pty_tail_state(
    tail: str,
    *,
    backend: str | None = None,
    cli_state_status: str | None = None,
    osc_status: str | None = None,
) -> PtyTailState:
    """Classify the CLI's current screen with available CLI corroboration."""
    return cast(
        PtyTailState,
        pty_tail_explain(
            tail,
            backend=backend,
            cli_state_status=cli_state_status,
            osc_status=osc_status,
        )["outcome"],
    )


def session_cli_state_status(session: Any) -> str | None:
    """Return one session's normalized CLI-published status, when available."""
    cli_state = getattr(session, "cli_state", None)
    if not isinstance(cli_state, dict):
        return None
    status = str(cli_state.get("status") or "").strip().lower()
    return status or None


def pty_tail_appears_idle(tail: str, *, backend: str | None = None) -> bool:
    """True only when the CLI's latest frame is its idle input prompt."""
    return pty_tail_state(tail, backend=backend) == "idle"


#: Distinct screens remembered: a few per session for a large fleet.
SCREEN_VERDICT_CACHE_SIZE = 512

#: Whether any rule reads the OSC title or progress. None does today, so those two
#: inputs cannot change an explanation and are left out of the cache key: keying on
#: them split the state watchdog's entries (it passes them) from every other
#: caller's (which do not). Derived from the rules rather than asserted, so a rule
#: that starts reading them puts them back on the key by itself.
_RULES_READ_OSC = any(rule.region.kind in {"osc_title", "osc_progress"} for rule in PTY_RULES)


class ScreenVerdictCache:
    """Screen explanations keyed on the exact tail bytes and every other input.

    Screen classification was the daemon's largest GIL consumer, 44% of all samples
    at 36 sessions (`DAEMON_LOAD_ISOLATION.md` item 4), because several callers each
    classified the same 32 KiB tails on their own schedules: the readiness watcher
    every second, the fleet rows, the queue summary, the state watchdog and the
    observation helpers. `pty_tail_explain` is a pure function of the tail and the
    arbitration inputs, so one explanation per distinct input answers all of them,
    and a quiet session's screen is classified once rather than once per caller per
    tick.

    The key is a 128-bit BLAKE2b digest of the raw bytes (a C loop, about a
    hundredth of the regex work it replaces) plus the backend, the normalized CLI
    status and the OSC title and progress. A hit is therefore exactly what a
    recompute would return, which is what lets authorization use it: it never trusts
    a verdict measured on different bytes. Returned explanations are shared and must
    be treated as read-only.
    """

    def __init__(self, maxsize: int = SCREEN_VERDICT_CACHE_SIZE) -> None:
        self._maxsize = maxsize
        self._entries: OrderedDict[tuple[Any, ...], dict[str, Any]] = OrderedDict()
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0
        self.classify_seconds = 0.0

    def explain(
        self,
        raw: bytes,
        *,
        backend: str | None = None,
        cli_state_status: str | None = None,
        osc_title: str | None = None,
        osc_progress: str | None = None,
        osc_status: str | None = None,
    ) -> dict[str, Any]:
        cli_status = str(cli_state_status or "").strip().lower() or None
        # The classifier itself is an input too: a test that substitutes it must
        # neither read verdicts the real one cached nor leave its own behind for the
        # next test in the same process.
        classifier = pty_tail_explain
        if not _RULES_READ_OSC:
            osc_title = osc_progress = None
        key = (
            hashlib.blake2b(raw, digest_size=16).digest(),
            len(raw),
            backend,
            cli_status,
            osc_title,
            osc_progress,
            # Always on the key, unlike the title and progress: rules read it, it is a
            # short summary rather than free text, and it is None on every pane that
            # does not speak the protocol, so it splits nothing there.
            osc_status,
            classifier,
        )
        with self._lock:
            cached = self._entries.get(key)
            if cached is not None:
                self._entries.move_to_end(key)
                self.hits += 1
                return cached
        started = time.perf_counter()
        explanation = classifier(
            raw.decode("utf-8", "replace"),
            backend=backend,
            cli_state_status=cli_status,
            osc_title=osc_title,
            osc_progress=osc_progress,
            osc_status=osc_status,
        )
        elapsed = time.perf_counter() - started
        with self._lock:
            self._entries[key] = explanation
            while len(self._entries) > self._maxsize:
                self._entries.popitem(last=False)
            self.misses += 1
            self.classify_seconds += elapsed
        return explanation

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            hits, misses, seconds = self.hits, self.misses, self.classify_seconds
            entries = len(self._entries)
        asked = hits + misses
        return {
            "entries": entries,
            "hits": hits,
            "classifications": misses,
            "hit_rate": round(hits / asked, 4) if asked else None,
            "classify_seconds": round(seconds, 3),
            "mean_classify_ms": round(1000 * seconds / misses, 3) if misses else None,
        }


#: The process-wide cache every screen classifier reads through.
SCREEN_VERDICTS = ScreenVerdictCache()


def session_screen_explanation(session: Any, *, with_osc: bool = False) -> dict[str, Any]:
    """Explain one session's current screen through the shared cache.

    ``with_osc`` adds the OSC title and progress, which only the state watchdog's
    rules read; the other callers leave them out and share entries with each other.
    Returns a shared explanation (read-only); a session without a readable
    scrollback explains as ``unknown``.
    """
    cli_state_status = session_cli_state_status(session)
    scrollback = getattr(session, "scrollback", None)
    raw: bytes | None = None
    if scrollback is not None:
        try:
            raw = scrollback.tail_bytes(SCREEN_TAIL_BYTES)
        except (OSError, ValueError):
            raw = None
    if raw is None:
        return {
            "outcome": "unknown",
            "screen_outcome": "unknown",
            "outcome_source": "screen",
            "cli_state_status": cli_state_status,
            "rules": [],
        }
    osc_signals = getattr(session, "osc_signals", None) if with_osc else None
    return SCREEN_VERDICTS.explain(
        raw,
        backend=session.record.backend,
        cli_state_status=cli_state_status,
        osc_title=getattr(osc_signals, "title", None),
        osc_progress=getattr(osc_signals, "progress", None),
        osc_status=session_terminal_status_summary(session),
    )


async def apply_terminal_status(
    session: Any,
    previous: TerminalStatus | None,
    values: list[tuple[str, str]],
    events: Any,
) -> None:
    """Apply a harness's in-band run-state transitions as the hooks they stand for.

    ``values`` is what `OscSignalParser.feed` returned for one chunk and
    ``previous`` the parser's reading before it. Live output only: the reseed and
    attach replays feed the same parser to rebuild the reading, and must not replay
    last hour's approval. Each report in the chunk is a transition from the one
    before it, so two that arrived together (an approval answered within one read)
    are both applied, in order. Never raises into the output loop.
    """
    backend = session.record.backend
    harness = HARNESSES.get(backend)
    if harness is None or harness.terminal_status_protocol is None:
        return
    from .observation import apply_hook_observation

    for channel, value in values:
        if channel != "status":
            continue
        current = parse_terminal_status(value)
        if current is None:
            continue
        translated = hook_events_for_transition(previous, current)
        log.info(
            "terminal_status session=%s backend=%s from=%s to=%s events=%s",
            session.record.id,
            backend,
            previous.summary if previous is not None else None,
            current.summary,
            ",".join(event_type for event_type, _payload in translated) or None,
        )
        previous = current
        for event_type, payload in translated:
            try:
                await apply_hook_observation(session, event_type, payload, events)
            except Exception:
                log.exception(
                    "terminal_status apply failed session=%s event=%s",
                    session.record.id,
                    event_type,
                )


def agent_process_pid(session: Any) -> int | None:
    """The promoted CLI's own pid, from whichever source has one.

    The shim's report is preferred because it is the launch itself speaking and it
    exists for every harness. `cli_state` is the fallback and covers a shim-less
    launch of a harness that publishes its own state file; it is deliberately
    second, since it describes a *conversation* and a stale one can name a pid that
    has already been recycled.
    """
    reported = getattr(getattr(session, "record", None), "agent_process_pid", None)
    if isinstance(reported, int) and reported > 0:
        return reported
    state = getattr(session, "cli_state", None)
    if isinstance(state, dict):
        candidate = state.get("pid")
        if isinstance(candidate, int) and candidate > 0:
            return candidate
    return None


def session_terminal_status_summary(session: Any) -> str | None:
    """The run state this session's harness last reported in-band, or None.

    None unless the harness declares the protocol, so a pane in which some program
    merely printed the sequence is never classified by it.
    """
    backend = getattr(getattr(session, "record", None), "backend", None)
    if not isinstance(backend, str) or backend not in HARNESSES:
        return None
    if HARNESSES[backend].terminal_status_protocol is None:
        return None
    status = getattr(getattr(session, "osc_signals", None), "status", None)
    summary = getattr(status, "summary", None)
    return summary if isinstance(summary, str) else None


def explanation_waits_on_background(explanation: Mapping[str, Any]) -> bool:
    """Whether an explanation's live frame shows the CLI waiting on background work."""
    return any(
        item["matched"] and item["state"] == "background_wait"
        for item in explanation.get("rules") or ()
    )


def session_is_unwitnessed(session: Any) -> bool:
    """True when this agent's PTY screen is the only source that can ever speak.

    Not "no evidence yet" — *no channel*. Both tiers that are allowed to prove
    work are structurally absent: no transcript is bound (so the ordered record
    cannot be read, provisionally or otherwise) and no hook has ever arrived (so
    the side channel has never reached this session).

    This is a real, reachable configuration rather than a defensive guard. Codex
    lifecycle hooks may be disabled, untrusted, or unreachable; because Codex
    mints its own thread id, the compatibility binding signal is then the
    `agent-turn-complete` notify at the *end* of turn one. Until then a fresh pane
    may have neither tier. It is also where a misconfigured `notify` program or a
    hook ingress the CLI cannot reach leaves a session permanently, which is why
    the predicate is written in terms of the channels rather than in terms of Codex.

    Deliberately one hook, not one *recent* hook: a session that has ever been
    witnessed has a working channel, and a temporary silence on it is what the
    stall-gated recoveries above are for.
    """
    if getattr(session.record, "backend", None) not in AGENT_BACKENDS:
        return False
    if getattr(session, "transcript_path", None) is not None:
        # A provisional file containing only setup records has never witnessed
        # a turn. It must not disable the owner-submit + PTY fallback forever.
        if not (
            getattr(session, "transcript_provisional", False)
            and not getattr(session.record, "parser_events_seen", 0)
        ):
            return False
    return not getattr(session, "last_hook_ts", 0.0)


def watchdog_decision(
    state: SessionState,
    *,
    stalled_seconds: float,
    tail_verdict: str | None,
    pty_state: PtyTailState,
    silent_seconds: float | None = None,
    open_turn_proven: bool = False,
    awaiting_reason: str | None = None,
    unwitnessed: bool = False,
    unwitnessed_turn_armed: bool = False,
    startup_no_turn: bool = False,
    startup_dialog_seconds: float | None = None,
    startup_dialog_raised: bool = False,
    terminal_block_seconds: float | None = None,
) -> WatchdogAction:
    """Pure quiescence-watchdog decision, shared with the replay harness.

    ``resume_working`` closes the one gap the transcript cannot: an `awaiting`
    the user already answered. Nothing fires when a permission dialog is
    dismissed, and an approved long-running tool writes no transcript record
    until it finishes, so the CLI's own working spinner is the only timely
    proof the block is gone. It may only ever move `awaiting` → `working`
    inside a turn that is already running — never start a turn from `idle`.

    ``force_idle_ended`` only when the transcript tail proves the turn ended;
    ``force_idle_pty`` only when the tail carries no proof ("unknown"/"open")
    yet the CLI sits at its idle prompt and nothing at all has been heard from it
    for the full window. A real pending dialog reads "approval", so it is never
    cut short.

    Two things keep that last rule from ending a turn that is running.
    ``silent_seconds`` is time since *any* evidence (`session_silence_seconds`),
    because ``stalled_seconds`` is only time in state and every turn longer than a
    minute has plenty of it. None means the caller has no such clock, and then the
    rule never fires. ``open_turn_proven`` means the transcript itself proves the
    turn is still open (`open_turn_is_proven`), which no reading of a screen may
    overrule.

    ``begin_pty_turn``/``end_pty_turn`` are the *unwitnessed* pair, and the only
    rules here that read an `idle` session. ``unwitnessed`` means this agent has
    no bound transcript and has never received a hook: there is no other source
    that could ever speak, so refusing the PTY does not keep the status
    conservative, it freezes it. Both directions require the marker to be the
    *last* one on screen (`pty_tail_state` is ordering-aware), which is also what
    makes them safe around a dialog: a pending approval reads "approval", never
    "working" or "idle", so this pair can neither start a turn on top of a
    prompt the user has not answered nor close one that is still blocked.

    Deliberately symmetric and deliberately not stall-gated. The stall windows
    below exist because a *proven* source might still be about to speak; here
    nothing else can, so waiting only lengthens a status that is already wrong.

    ``tail_verdict=None`` means the transcript tail has not been read: the
    caller is doing the cheap pass that can only resume an awaiting session.

    ``terminal_status_block`` reads an `idle` session too, and needs no stall or
    no-turn gate, because its evidence is not the screen: it is the harness saying,
    in-band, that it is blocked on a dialog (`terminal_block_observation`). Every
    transition of that report is delivered, so a standing one is current rather
    than a repaint that may have scrolled away.
    """
    if (
        state == "idle"
        and terminal_block_seconds is not None
        and terminal_block_seconds >= STATE_WATCHDOG_TERMINAL_BLOCK_SECONDS
    ):
        return "terminal_status_block"
    if unwitnessed:
        if state == "idle" and unwitnessed_turn_armed and pty_state == "working":
            return "begin_pty_turn"
        if state == "working" and pty_state == "idle":
            return "end_pty_turn"
    # Startup dialogs (Claude workspace-trust, Codex trust/update) block a
    # session no turn has ever run while the displayed state reads idle: the
    # SessionStart hook fires before the trust gate, and typed input lands in
    # the dialog. Gated hard on "no turn yet" so this can never fight
    # mid-conversation evidence, and on a sustained approval screen so a
    # repaint cannot raise a phantom block. The same pair un-blocks: only the
    # rule that raised the awaiting may clear it from the screen alone.
    if startup_no_turn:
        if (
            state == "idle"
            and pty_state == "approval"
            and (startup_dialog_seconds or 0.0) >= STATE_WATCHDOG_STARTUP_DIALOG_SECONDS
        ):
            return "startup_dialog_block"
        if state == "awaiting" and startup_dialog_raised and pty_state in {"working", "idle"}:
            return "startup_dialog_clear"
    if state not in {"working", "awaiting"}:
        return "none"
    if (
        state == "awaiting"
        # Approval is the only block whose dialog the tail classifier can see, so
        # it is the only one where "the spinner is up" proves the block is gone.
        # A Codex question or an elicitation shows neither an approval nor an idle
        # marker, while redraw history in the same tail still holds "esc to
        # interrupt" from before the block — which would resume the session to
        # `working` and hide a prompt the user must answer.
        and (awaiting_reason or "approval") == "approval"
        and pty_state == "working"
        and stalled_seconds >= STATE_WATCHDOG_AWAITING_RESUME_SECONDS
    ):
        return "resume_working"
    if tail_verdict is None:
        return "none"
    if stalled_seconds < STATE_WATCHDOG_ENDED_STUCK_SECONDS:
        return "none"
    if tail_verdict == "ended":
        return "force_idle_ended"
    if (
        tail_verdict in {"unknown", "open"}
        and not open_turn_proven
        and silent_seconds is not None
        and silent_seconds >= STATE_WATCHDOG_PTY_STUCK_SECONDS
        and pty_state == "idle"
    ):
        return "force_idle_pty"
    return "none"


def session_silence_seconds(session: Any, now: float) -> float:
    """Seconds since anything at all reported on this session's turn.

    The newest of an accepted transition (including a same-state one, which every
    tool call produces), a root-turn hook, and growth of the followed transcript.
    Time in state is not this: a busy turn stays `working` for many minutes while
    evidence arrives every few seconds, and reading the one as the other made the
    PTY backstop eligible for the whole of every turn longer than its window.
    Shared by the live watchdog pass and the replay harness.
    """
    heard = max(
        float(getattr(session, name, 0.0) or 0.0)
        for name in (
            "last_state_change_ts",
            "last_evidence_ts",
            "last_turn_hook_ts",
            "transcript_growth_ts",
        )
    )
    return max(0.0, now - heard)


def open_turn_is_proven(session: Any, tail_verdict: str | None) -> bool:
    """Whether the transcript proves this session's root turn is still running.

    True only for a CLI measured to close every turn explicitly
    (`transcript_closes_every_turn`), and only while the followed file is known to be
    this conversation's: one adopted by elimination (`transcript_provisional`) or
    already judged retired (`observation_stale_since`) can be open for reasons that
    have nothing to do with this pane. Shared with the replay harness.
    """
    return (
        tail_verdict == "open"
        and transcript_closes_every_turn(session.record.backend)
        and not getattr(session, "transcript_provisional", False)
        and getattr(session.record, "observation_stale_since", None) is None
    )


def withhold_idle_while_repainting(
    explanation: dict[str, Any], session: Any, now: float
) -> dict[str, Any]:
    """Read an idle-looking screen as undecided while its CLI is still repainting it.

    Only for a CLI that repaints as long as it works (`repaints_while_working`), whose
    footer looks idle during a turn. The result is ``uninformative`` rather than
    ``working`` on purpose: typing into an idle composer also produces output, and a
    ``working`` reading may resume an answered approval or open an unwitnessed turn,
    while ``uninformative`` only withholds a conclusion until the pane goes quiet.

    For the watchdog's readings only. Delivery readiness rests on the turn boundary,
    and the queue's submit check reads the echo of its own paste, so neither may have
    the idle marker withheld by output. Returns a new mapping when it changes one,
    because the one passed in may be the shared cache entry.
    """
    if explanation["outcome"] != "idle" or not repaints_while_working(session.record.backend):
        return explanation
    last_output_at = getattr(session.record, "last_activity_ts", None)
    if not isinstance(last_output_at, int | float):
        return explanation
    if now - last_output_at >= STATE_WATCHDOG_REPAINT_QUIET_SECONDS:
        return explanation
    return {**explanation, "outcome": "uninformative", "outcome_source": "output_repainting"}


def startup_dialog_observation(
    session: Any, pty_state: PtyTailState, now: float
) -> tuple[bool, float | None]:
    """Track continuous approval-screen time for a session with no turn yet.

    Returns ``(no_turn, seconds_on_approval_screen)``. Shared by the live
    watchdog pass and the replay harness so the 10 s sustain requirement cannot
    drift between them. The tracker resets the moment a turn runs or the screen
    stops reading `approval`.
    """
    state = session.observation_state
    no_turn = not state.get("root_turn_active") and not state.get("root_completion_seen")
    if not no_turn or pty_state != "approval":
        session.startup_dialog_screen_since = None
        return no_turn, None
    if session.startup_dialog_screen_since is None:
        session.startup_dialog_screen_since = now
    return True, max(0.0, now - session.startup_dialog_screen_since)


def terminal_block_observation(session: Any, now: float) -> float | None:
    """Seconds this harness has reported, in-band, a permission block not yet re-raised.

    None unless the harness declares a run-state protocol, its latest report blocks
    on a permission dialog, and the watchdog has not already re-delivered this block
    (`terminal_status_block`). Shared by the live watchdog pass and the replay
    harness. The clock starts when a pass first sees the block, which is at most one
    pass late, and both trackers reset the moment the report stops blocking - so a
    block is re-delivered once, and the next one is a new block.
    """
    backend = getattr(getattr(session, "record", None), "backend", None)
    harness = HARNESSES.get(backend) if isinstance(backend, str) else None
    status = getattr(getattr(session, "osc_signals", None), "status", None)
    blocked = (
        harness is not None
        and harness.terminal_status_protocol is not None
        and status is not None
        and status.blocks_on_permission
    )
    if not blocked:
        session.terminal_block_since = None
        session.observation_state.pop("terminal_block_raised", None)
        return None
    if session.observation_state.get("terminal_block_raised"):
        return None
    since = session.terminal_block_since
    if not isinstance(since, (int, float)):
        since = now
        session.terminal_block_since = since
    return max(0.0, now - float(since))


def note_classifier_blindness(session: Any, pty_state: PtyTailState, now: float) -> bool:
    """Count a witnessed working session whose screen classifier reads nothing.

    The 2026-07-31 marker-drift incident ran for weeks with `pty_tail_state`
    returning "unknown" on every busy screen — every screen-based recovery
    silently disabled, discovered only by a user noticing a stuck status. This
    turns the next CLI redesign into a counter within minutes. Zero
    false-positive cost: it changes no state, it only counts once per
    continuous blind window.
    """
    if session.record.state != "working" or session_is_unwitnessed(session):
        session.classifier_blind_since = None
        session.classifier_blind_counted = False
        return False
    if pty_state != "unknown":
        session.classifier_blind_since = None
        session.classifier_blind_counted = False
        return False
    if session.classifier_blind_since is None:
        session.classifier_blind_since = now
        return False
    if (
        session.classifier_blind_counted
        or now - session.classifier_blind_since < SCREEN_CLASSIFIER_BLIND_SECONDS
    ):
        return False
    session.classifier_blind_counted = True
    counters = getattr(session, "status_health_counters", None)
    if counters is not None:
        counters["screen_classifier_blind"] = counters.get("screen_classifier_blind", 0) + 1
    ledger = getattr(session, "state_transitions", None)
    if ledger is not None:
        ledger.append(
            {
                "ts": now,
                "kind": "screen_classifier_blind",
                "blind_seconds": round(now - session.classifier_blind_since, 3),
                "state": session.record.state,
            }
        )
    return True


def blind_repaint_due(
    state: SessionState,
    *,
    backend: str,
    silent_seconds: float,
    tail_verdict: str | None,
    pty_state: PtyTailState,
    cli_state_status: str | None,
    last_repaint_at: float | None,
    now: float,
) -> bool:
    """Whether the watchdog should make this session's CLI restate its screen.

    Pure, shared with the replay harness. True only where the PTY backstop is the
    one recovery left and a restated screen is the one thing it lacks: `working`
    with nothing heard for the backstop's whole window, a transcript tail that proves nothing
    (``unknown``/``open``), and a screen that reads nothing at all. Every narrower
    reading is excluded on purpose:

    - a screen reading ``working``, ``approval`` or ``uninformative`` is already an
      answer, and a pulse would not change it;
    - a CLI reporting ``busy`` vetoes an idle screen anyway (`pty_tail_explain`), so
      the restated frame could not end the turn, and ``waiting`` is a dialog;
    - ``awaiting`` is left alone, because a block the classifier cannot read is the
      case where hiding a prompt is the cost;
    - a harness whose retained bytes are a transcript rather than a frame stream
      (`replay_needs_repaint`) is not blind for this reason, and its pulse can cost a
      whole transcript re-render.
    """
    if state != "working" or pty_state != "unknown":
        return False
    if tail_verdict not in {"unknown", "open"}:
        return False
    if silent_seconds < STATE_WATCHDOG_PTY_STUCK_SECONDS:
        return False
    if cli_state_status in {"busy", "waiting"}:
        return False
    if not replay_needs_repaint(backend):
        return False
    return (
        last_repaint_at is None
        or now - last_repaint_at >= STATE_WATCHDOG_BLIND_REPAINT_INTERVAL_SECONDS
    )


async def apply_watchdog_recovery(
    session: Any,
    events: EventBus,
    action: WatchdogAction,
    *,
    stalled_seconds: float | None = None,
    tail_verdict: str | None = None,
) -> None:
    """Apply a non-"none" watchdog decision; shared with the replay harness.

    A completion recorded but never applied leaves the bookkeeping "completion
    seen, turn inactive", which would make _finish_root_turn a no-op. Re-open
    the turn so the forced close always lands and re-emits the boundary.
    """
    from .observation import (
        _begin_root_turn,
        _finish_root_turn,
        _transition,
        remember_inferred_close,
    )

    if action == "terminal_status_block":
        # The harness still reports the dialog the session lost: re-deliver the
        # report's own hook event, through the path the live edge takes, so it is
        # stabilized, ledgered and answered exactly as that edge's would have been,
        # and cleared by the same `approval_resolved` when the report moves on.
        from .observation import apply_hook_observation

        session.observation_state["terminal_block_raised"] = True
        session.note_watchdog_recovery(
            "terminal_status_block",
            stalled_seconds=stalled_seconds,
            tail_verdict=tail_verdict,
        )
        status = session.osc_signals.status
        translated = hook_events_for_transition(None, status) if status is not None else []
        log.info(
            "terminal_status_block session=%s backend=%s report=%s standing_s=%s events=%s",
            session.record.id,
            session.record.backend,
            status.summary if status is not None else None,
            round(stalled_seconds, 1) if stalled_seconds is not None else None,
            ",".join(event_type for event_type, _payload in translated) or None,
        )
        for event_type, payload in translated:
            await apply_hook_observation(session, event_type, payload, events)
        return
    if action == "startup_dialog_block":
        # A blocking dialog on a session no turn has ever run. Not a turn event:
        # nothing started, nothing can finish — only the displayed state and the
        # delivery gate change. Forced: the hook-sourced startup idle holds
        # arbitration at hook priority and would refuse a PTY-priority block
        # forever. Safe to reclaim because the no-turn gate guarantees no
        # hook-raised approval can exist yet, and a new turn resets arbitration
        # so real evidence takes ownership the moment it speaks.
        session.observation_state["startup_dialog_raised"] = True
        session.note_watchdog_recovery(
            "startup_dialog_block",
            stalled_seconds=stalled_seconds,
            tail_verdict=tail_verdict,
        )
        await _transition(
            session,
            events,
            "awaiting",
            "startup dialog",
            source="watchdog-pty",
            force=True,
            inferred=True,
            awaiting_reason="approval",
            evidence="startup_dialog",
        )
        return
    if action == "startup_dialog_clear":
        # Only the rule that raised the block may clear it from the screen
        # alone; a hook- or transcript-raised awaiting never passes the gate.
        session.observation_state.pop("startup_dialog_raised", None)
        session.note_watchdog_recovery(
            "startup_dialog_cleared",
            stalled_seconds=stalled_seconds,
            tail_verdict=tail_verdict,
        )
        await _transition(
            session,
            events,
            "idle",
            source="watchdog-pty",
            force=True,
            inferred=True,
            evidence="startup_dialog_cleared",
        )
        return
    if action == "begin_pty_turn":
        # Opening a turn, not repairing one: go through the normal turn-start
        # path so the bookkeeping, `turn_started` event, and delivery readiness
        # see exactly what a transcript- or hook-started turn produces. Pre-setting
        # `root_turn_active` (as the repair actions below do) would suppress that
        # emit and leave the turn half-open.
        session.note_watchdog_recovery(
            "pty_turn_started_unwitnessed",
            stalled_seconds=stalled_seconds,
            tail_verdict=tail_verdict,
        )
        await _begin_root_turn(
            session,
            events,
            source="watchdog-pty",
            evidence="pty_working_spinner_unwitnessed",
        )
        return
    session.observation_state["root_turn_active"] = True
    session.observation_state["root_completion_seen"] = False
    if action == "end_pty_turn":
        # The same screen that opened this turn now shows the input prompt. No
        # stall window: nothing else can ever close it, so waiting would only
        # hold a session at "working" after it has visibly finished.
        session.note_watchdog_recovery(
            "pty_turn_ended_unwitnessed",
            stalled_seconds=stalled_seconds,
            tail_verdict=tail_verdict,
        )
        await _finish_root_turn(
            session,
            events,
            source="watchdog-pty",
            force=True,
            inferred=True,
            evidence="pty_idle_prompt_unwitnessed",
        )
        session.observation_state.pop("unwitnessed_turn_armed", None)
    elif action == "resume_working":
        # The block is gone but the turn is not: reclaim arbitration from the
        # hook that raised the awaiting and let the run finish normally. The
        # turn bookkeeping above guarantees the eventual close still lands.
        session.note_watchdog_recovery(
            "pty_working_after_awaiting",
            stalled_seconds=stalled_seconds,
            tail_verdict=tail_verdict,
        )
        await _transition(
            session,
            events,
            "working",
            source="watchdog-pty",
            force=True,
            inferred=True,
            evidence="pty_working_spinner_after_awaiting",
        )
    elif action == "force_idle_ended":
        session.note_watchdog_recovery(
            "transcript_tail_terminal",
            stalled_seconds=stalled_seconds,
            tail_verdict=tail_verdict,
        )
        await _finish_root_turn(
            session,
            events,
            source="watchdog",
            force=True,
            evidence="transcript_tail=ended",
        )
    elif action == "force_idle_pty":
        # No terminal record exists (schema drift, or a turn cut off before its
        # marker), but the PTY shows the idle prompt and no in-flight tool. This
        # is the last-resort backstop; mark it inferred for honesty.
        session.note_watchdog_recovery(
            "pty_idle_prompt",
            stalled_seconds=stalled_seconds,
            tail_verdict=tail_verdict,
        )
        # Kept before the close takes the turn's identity down, so later activity in
        # the same turn can put it back and count the guess as wrong.
        remember_inferred_close(session)
        await _finish_root_turn(
            session,
            events,
            source="watchdog-pty",
            force=True,
            inferred=True,
            evidence=f"pty_idle_prompt,tail={tail_verdict}",
        )


class _TerminalView[T]:
    """A `Session` attribute that lives on the session's terminal core.

    The terminal moved into `terminal_core`, and every reader of these names -
    delivery readiness, automation's attended checks, the diagnostics, the tests -
    kept reading and writing them on the session. ``on_stream`` names the ones that
    live on the core's output stream rather than on the core itself.
    """

    def __init__(self, *, on_stream: bool = False) -> None:
        self.on_stream = on_stream
        self.name = ""

    def __set_name__(self, owner: type, name: str) -> None:
        self.name = name

    def _target(self, session: Session) -> Any:
        core = session.terminal
        return core.stream if self.on_stream else core

    @overload
    def __get__(self, session: None, owner: type | None = None) -> _TerminalView[T]: ...

    @overload
    def __get__(self, session: Session, owner: type | None = None) -> T: ...

    def __get__(
        self, session: Session | None, owner: type | None = None
    ) -> T | _TerminalView[T]:
        if session is None:
            return self
        value: T = getattr(self._target(session), self.name)
        return value

    def __set__(self, session: Session, value: T) -> None:
        setattr(self._target(session), self.name, value)


class _SessionTerminalDescriptor:
    """The terminal core's view of a session hosted in this process: read live."""

    __slots__ = ("_session",)

    def __init__(self, session: Session) -> None:
        self._session = session

    @property
    def session_id(self) -> str:
        return self._session.record.id

    @property
    def backend(self) -> str:
        return str(self._session.record.backend)

    @property
    def state(self) -> str:
        return str(self._session.record.state)

    @property
    def created_at(self) -> float:
        return self._session.record.created_at

    @property
    def stopping(self) -> bool:
        return self._session.stopping

    @property
    def ended(self) -> bool:
        return self._session.record.state in {"exited", "crashed"}

    @property
    def needs_resize_repaint(self) -> bool:
        return needs_resize_repaint(self._session.record.backend)

    @property
    def repaints_scrollback(self) -> bool:
        return repaints_scrollback(self._session.record.backend)

    @property
    def replay_needs_repaint(self) -> bool:
        return replay_needs_repaint(self._session.record.backend)

    @property
    def suppresses_late_color_response(self) -> bool:
        return suppresses_late_color_response(self._session.record.backend)


def reset_session_observation_state(session: Any, evidence: str) -> None:
    """Reset run-scoped observation state without leaving delayed work behind."""
    # Local import avoids the observation -> session module cycle.
    from .observation import cancel_pending_approval

    cancel_pending_approval(session, evidence)
    previous = session.observation_state if isinstance(session.observation_state, dict) else {}
    # Ordered hook delivery belongs to the live harness process, not one
    # conversation run. OMP keeps the same extension instance and sequence
    # across /new, /fork, /resume, and /clear, so resetting this ledger at a
    # rollover would let a delayed pre-rollover retry mutate the new run.
    hook_sequences = previous.get("hook_sequences")
    hook_sequence_duplicates = previous.get("hook_sequence_duplicates")
    session.observation_state = {
        "root_turn_active": False,
        "root_completion_seen": False,
        "codex_scope": "root",
    }
    session.record.active_turn_id = None
    session.record.interrupt_pending_at = None
    session.record.interrupt_pending_source = None
    if isinstance(hook_sequences, dict):
        session.observation_state["hook_sequences"] = dict(hook_sequences)
    if isinstance(hook_sequence_duplicates, int) and hook_sequence_duplicates >= 0:
        session.observation_state["hook_sequence_duplicates"] = hook_sequence_duplicates


# How often a session that stays unreachable repeats itself in the log. The
# first line is immediate; the repeats exist so a supervisor that never comes
# back is visible in `daemon.log` as an ongoing condition rather than as one
# line an hour of scrollback ago.
UNREACHABLE_LOG_INTERVAL_SECONDS = 60.0


def note_supervisor_unreachable(session: Session) -> None:
    """Record and log that this session's console cannot be reached right now.

    Deliberately not a state transition: `unreachable` is a property of this
    daemon's connection, not of the agent, and writing it into the session's
    durable state would be the same mistake as ending it.
    """
    now = time.time()
    first = session.supervisor_unreachable_since is None
    if first:
        session.supervisor_unreachable_since = now
    elapsed = now - (session.supervisor_unreachable_since or now)
    monotonic_now = time.monotonic()
    if (
        not first
        and monotonic_now - session.supervisor_unreachable_logged_at
        < UNREACHABLE_LOG_INTERVAL_SECONDS
    ):
        return
    session.supervisor_unreachable_logged_at = monotonic_now
    log.warning(
        "session %s (%s): pseudoconsole unreachable for %.1fs - the supervisor process "
        "is alive but its socket is not; observation is frozen and no end will be "
        "recorded while the daemon reattaches (swemux reload-daemon also reattaches).",
        session.record.id,
        session.record.name,
        elapsed,
    )


def note_supervisor_reachable(session: Session) -> None:
    """Clear a previously reported unreachable window, once."""
    since = session.supervisor_unreachable_since
    if since is None:
        return
    session.supervisor_unreachable_since = None
    session.supervisor_unreachable_logged_at = 0.0
    log.info(
        "session %s (%s): pseudoconsole reachable again after %.1fs",
        session.record.id,
        session.record.name,
        time.time() - since,
    )


class Session:
    # The terminal's state lives on `self.terminal` (`terminal_core`); these keep the
    # names every reader used before it moved there.
    scrollback: _TerminalView[ScrollbackBuffer] = _TerminalView(on_stream=True)
    attach_replay_bytes: _TerminalView[int | None] = _TerminalView(on_stream=True)
    subscribers: _TerminalView[set[PtySubscriber]] = _TerminalView(on_stream=True)
    screen: _TerminalView[ScreenModeParser] = _TerminalView(on_stream=True)
    bracketed_paste: _TerminalView[BracketedPasteParser] = _TerminalView(on_stream=True)
    sticky_modes: _TerminalView[StickyModeParser] = _TerminalView(on_stream=True)
    attachments_seen: _TerminalView[int] = _TerminalView()
    input_owner: _TerminalView[str | None] = _TerminalView()
    input_owner_socket: _TerminalView[Any] = _TerminalView()
    input_owner_epoch: _TerminalView[int] = _TerminalView()
    input_owner_device: _TerminalView[str | None] = _TerminalView()
    input_owner_gesture_ts: _TerminalView[float | None] = _TerminalView()
    input_rejections: _TerminalView[int] = _TerminalView()
    last_input_reject_report_ts: _TerminalView[float] = _TerminalView()
    last_client_repaint_ts: _TerminalView[float] = _TerminalView()
    client_diagnostic_timestamps: _TerminalView[dict[str, float]] = _TerminalView()
    resize_repaint_deadline: _TerminalView[float] = _TerminalView()
    resize_repaint_task: _TerminalView[asyncio.Task[None] | None] = _TerminalView()
    input_claim_denials: _TerminalView[int] = _TerminalView()
    claim_refusals: _TerminalView[dict[str, float]] = _TerminalView()
    claim_log: _TerminalView[deque[dict[str, Any]]] = _TerminalView()
    viewports: _TerminalView[dict[str, tuple[int, int]]] = _TerminalView()
    geometry: _TerminalView[tuple[int, int] | None] = _TerminalView()
    last_input_event_ts: _TerminalView[float] = _TerminalView()
    last_input_report_ts: _TerminalView[float] = _TerminalView()
    input_revision: _TerminalView[int] = _TerminalView()
    composer: _TerminalView[ComposerState] = _TerminalView()
    pending_submit: _TerminalView[PendingSubmit | None] = _TerminalView()
    terminal_mode: _TerminalView[str | None] = _TerminalView()
    terminal_mode_updated_at: _TerminalView[float] = _TerminalView()

    def __init__(
        self,
        record: SessionRecord,
        pty: PtyHost | RemotePtyHost,
        adapter: BackendAdapter,
        max_scrollback: int,
        hook_secret: str,
        ownership_job: ProcessReaper | None = None,
        startup_started_at: float | None = None,
        *,
        mcp_token: str | None = None,
        attach_replay_bytes: int | None = None,
    ) -> None:
        self.record, self.pty, self.adapter = record, pty, adapter
        self.tasks: set[asyncio.Task[Any]] = set()
        self.stopping = False
        # How a deliberate stop ended this session (`session_end.py`), carried onto
        # the `session_exited`/`session_crashed` event so the durable record says
        # whether exit keys were typed. None for a session that ended on its own.
        self.stop_decision: EndDecision | None = None
        # The terminal: ring, replay, subscribers, input ownership, geometry, repaint
        # and input accounting. The stream id is minted per Session object, so a
        # respawned id, a cold or inactive session rebuilt from disk, and an
        # in-process pane after a restart can never share one (`stream_id`).
        # A `RemoteTerminal` takes its place when the terminal gateway runs the
        # core; it keeps this stream and answers the same names from a mirror
        # (`terminal_placement.py`).
        self.terminal: TerminalCore | RemoteTerminal = self._terminal_core(
            TerminalStream(
                max_scrollback,
                attach_replay_bytes=attach_replay_bytes,
                stream_id=f"{record.id}@daemon.{secrets.token_hex(6)}",
                remote_stream=lambda: getattr(self.pty, "stream", ""),
                rebuilt=lambda: bool(
                    self.record.cold or getattr(self.record, "inactive", False)
                ),
            )
        )
        # The last screen explanation and every input it was derived from, so the
        # several readers that ask per status pass share one regex pass over the
        # tail (`SessionManager._pty_tail_explanation`).
        self._pty_tail_explanation_cache: tuple[tuple[Any, ...], dict[str, Any]] | None = None
        self.stop_event = asyncio.Event()
        self.hook_secret = hook_secret
        # MCP caller identity (CP §7.4): minted at spawn, injected into the
        # session env, recovered from supervisor meta at adoption. Empty means
        # "no MCP identity" (pre-feature session) and must never authenticate.
        self.mcp_token = mcp_token or ""
        self.ownership_job = ownership_job
        self.startup_started_at = startup_started_at or time.perf_counter()
        self.startup_measurement_task: asyncio.Task[Any] | None = None
        self.registration_task: asyncio.Task[Any] | None = None
        # The observed model this session has already been reported as diverging
        # from its launch flag on. A guard rather than a fact: the divergence
        # itself is derived on every read (`harness.model_agreement`), and this
        # only stops one wrong model from writing a log line per observation
        # update for the life of the pane.
        self.model_divergence_noted = ""
        self.revision = 0
        self.state_source_priority = -1
        # Diagnostics for end-detection health: when the state last changed, when a
        # native hook last arrived, a bounded transition/fault log, and observer
        # supervision counters.  These feed the state-log debug endpoint and the
        # quiescence watchdog; none are serialized into the frequent record snapshot.
        self.last_state_change_ts = time.time()
        self.last_state_change_monotonic = time.monotonic()
        # A record adopted from an older daemon carries no `state_since`; seed it
        # here so an age reads as "since adoption" rather than 1970.
        if not self.record.state_since:
            self.record.state_since = self.last_state_change_ts
        self.last_evidence_ts = time.time()
        self.last_hook_ts = 0.0
        # Wall clock at which *this daemon* spawned this session, and only then:
        # `None` for a session adopted from the supervisor or restored from cold.
        # It is what licenses `doctor.hook_ingress` to read a silent `last_hook_ts`
        # as a broken hook channel. A spawn is the one moment a working channel
        # must speak (SessionStart fires unconditionally), whereas an adopted
        # session's counter is merely reset by the restart and an idle one has no
        # reason to speak again for hours - reading that as a fault would flag
        # every healthy session after every reload.
        self.hook_channel_watch_since: float | None = None
        # How far the agent CLI this daemon started here is from taking a paste. None for
        # a shell and for a session adopted already running (`cli_startup.py`).
        self.cli_startup: CliStartup | None = None
        # Only hooks whose event *must* have produced transcript records — a prompt
        # submitted, a tool run, a turn stopped. Staleness detection keys off this
        # and not `last_hook_ts`, because the hook that fires most often on a quiet
        # session is `Notification:idle_prompt` ("waiting for your input"), which by
        # definition accompanies no transcript activity at all. Keying off every
        # hook made every healthy idle agent look like a replaced conversation
        # 90 s after its last turn.
        self.last_turn_hook_ts = 0.0
        # Wall clock when the tailer last saw the *followed* transcript grow past
        # the bytes that existed when it attached. This, not `stat().st_mtime`, is
        # what "the file is still being written" has to be measured with.
        #
        # Windows does not keep a live file's last-write time current. Measured
        # 2026-08-06 on five Codex rollouts: every one reported an mtime frozen at
        # the file's *creation*, 290 s to 3.5 h behind content that had grown to
        # 5 MB, and `os.stat`, `GetFileAttributesExW`, `FindFirstFileW`, and
        # `GetFileInformationByHandle` all agreed — so there is no better call to
        # reach for. `st_size` stays accurate throughout, which is why the tailer's
        # own growth reading is trustworthy where the timestamp is not. Claude
        # transcripts were unaffected in the same survey, but the fix is not
        # backend-specific: nothing here may assume a CLI keeps timestamps live.
        #
        # Reset whenever the followed path changes, because it describes one file.
        self.transcript_growth_ts = 0.0
        # Provider timestamp carried by the newest valid record read from the
        # followed transcript. This covers the bind race where the first observer
        # attaches after a complete turn is already in the file: those bytes are
        # historical to the tailer, but their timestamp still proves when this
        # exact conversation wrote them. Kept separate from growth so a daemon
        # restart never invents a fresh write merely by replaying old bytes.
        self.transcript_record_ts = 0.0
        # The tailer's latest stat of the followed file, taken in its worker every
        # 250 ms: (path, mtime or None when the file is missing, monotonic stamp).
        # The switch watcher reads this instead of stat-ing on the event loop,
        # which was among its most frequent stall frames (2026-10-12).
        self.transcript_stat: tuple[Path, float | None, float] | None = None
        diagnostic = record.observation_diagnostic or ""
        if " last written " in diagnostic:
            self.observation_stale_reason: str | None = "transcript_stale"
        elif " is missing " in diagnostic:
            self.observation_stale_reason = "transcript_missing"
        elif record.observation_stale_since is not None:
            self.observation_stale_reason = "explicit_conversation_mismatch"
        else:
            self.observation_stale_reason = None
        # The transition ledger is a LedgerRing rather than a plain deque: each
        # append is stamped with a monotonic seq and the run id current at that
        # moment, and nudges the durable status-timeline sink when the manager
        # attached one (status_timeline.py). Producers and consumers see the
        # same bounded-ring interface as before.
        self.state_transitions: LedgerRing = LedgerRing(
            STATE_TRANSITION_LOG_LIMIT,
            run_id_provider=lambda: record.agent_run_id or record.id,
        )
        self.state_changes: deque[dict[str, Any]] = deque(maxlen=STATE_CHANGE_LOG_LIMIT)
        # Last observed reading per detection-ladder layer (pty_tail, cli_state,
        # hook_recency), so `note_layer_reading` ledgers changes and only changes.
        self.layer_readings: dict[str, str] = {}
        self.observer_restart_count = 0
        self.observer_last_fault: dict[str, Any] | None = None
        self.watchdog_recoveries = 0
        # Startup-dialog rule: when the screen began continuously reading
        # `approval` on a session no turn has ever run (see watchdog_decision).
        self.startup_dialog_screen_since: float | None = None
        # When a watchdog pass first saw this harness report itself blocked on a
        # dialog (`terminal_block_observation`); None while it does not.
        self.terminal_block_since: float | None = None
        # Classifier-drift self-check: when the current continuous
        # working-but-screen-unknown window began, and whether it was counted.
        self.classifier_blind_since: float | None = None
        self.classifier_blind_counted = False
        # When the watchdog last pulsed this session's width so a blind screen
        # would be restated (`blind_repaint_due`). Rate-limits the pulse.
        self.blind_repaint_at: float | None = None
        # Latest CLI-published side state for this session's conversation
        # (~/.claude/sessions/<pid>.json), corroboration only — never a
        # transition source. None until the poller matches a file.
        self.cli_state: dict[str, Any] | None = None
        # Status-health metrics: proven/inferred transition counts, per-source
        # inferred recoveries, contract violations, terminal outcomes, blocked
        # reopen attempts, and recent working→terminal latencies. These feed the
        # state-log endpoint and the fleet status-health diagnostic.
        self.status_health_counters: dict[str, int] = {}
        self.watchdog_recovery_actions: dict[str, int] = {}
        self.terminal_latencies: deque[dict[str, Any]] = deque(maxlen=32)
        self.agent_stop_event = asyncio.Event()
        # Set once `_mark_ended` has finished *all* of its teardown - the history
        # row, the transcript index, the recovery row - not merely flipped the state.
        # The state reads `exited` at the first line of that method and the run row
        # is still being written for some time after, so anything that must act on
        # a fully retired run (an in-place restart resuming the same conversation)
        # waits for this rather than for the state.
        self.end_settled = asyncio.Event()
        # An in-place restart owns this session from its first refusal check to the
        # replacement's layout swap; a second request in that window is refused.
        self.restart_in_progress = False
        self.observer_task: asyncio.Task[Any] | None = None
        self.transcript_path: Path | None = None
        # A transcript adopted by elimination rather than by identity evidence
        # (`_may_adopt_sole_candidate`). It may drive *state* and nothing else:
        # see `provisional_observation_blocks` for the exact list and why.
        self.transcript_provisional = False
        # A transcript path the CLI named for itself in a hook, staged by the
        # ingress task for the observer's switch watcher to pick up. Two objects
        # because they answer different questions: the path is *what* to follow, the
        # event is *when* — without it a relocation would wait out a poll tick while
        # the session showed a frozen conversation.
        self.pending_transcript_path: Path | None = None
        self.transcript_relocation_signal = asyncio.Event()
        self.detection_task: asyncio.Task[Any] | None = None
        # The launcher-generated lifecycle id remains stable even when an
        # adapter later discovers and records a different native transcript id.
        # Demotion must match this token so Codex can return to its parent shell.
        self.agent_lifecycle_id: str | None = None
        # Root prompts this pane's user submitted, bounded and captured from the hook
        # ingress, so a session can be titled from the user's actual request before any
        # turn has completed — the tab needs a name at the moment you spawn three panes,
        # not a minute later. Both belong to the conversation, so a rollover clears them.
        #
        # `first_user_prompt` is what the titler reads, and it is deliberately not the
        # latest one: a title attempt that fails (a provider rate limit is the usual
        # cause) is retried on a later turn, and titling that retry from the newest
        # prompt is what made tab names drift away from what the session is about.
        self.first_user_prompt: str | None = None
        self.last_user_prompt: str | None = None
        # Detection is a fallback for agents launched without the mux shim. Once a
        # native run has explicitly exited, its still-recent transcript must not
        # immediately promote the containing shell again. An explicit launcher
        # promotion may reuse the same native id (for example, resume).
        self.ignored_detection_runs: set[tuple[str, str]] = set()
        self.osc7 = Osc7Parser()
        self.osc_signals = OscSignalParser()
        self.osc133 = Osc133Parser()
        self.cwd_debounce_task: asyncio.Task[Any] | None = None
        self.cwd_switches: deque[float] = deque()
        self.cwd_telemetry_dropped = 0
        # When this session's pseudoconsole became unreachable (the supervisor is
        # alive, its socket is not). Observation freezes for as long as it is set;
        # nothing about it is durable, because nothing about it is an ending.
        self.supervisor_unreachable_since: float | None = None
        self.supervisor_unreachable_logged_at = 0.0
        self.observation_state: dict[str, Any] = {
            "root_turn_active": False,
            "root_completion_seen": False,
            "codex_scope": "root",
        }
        # A short-lived approval candidate is mirrored separately from the
        # public SessionRecord. The supervisor retains it across daemon reloads
        # so the stabilization timer cannot silently disappear mid-window.
        self.approval_candidate: dict[str, Any] | None = None
        # True while the observer replays transcript content that predates its
        # attachment; state transitions and update fanout are suppressed then.
        self.observation_replay = False
        # The timestamp of the transcript record currently being dispatched, which
        # is what turn boundaries are dated from (`observation._turn_now`). Scoped
        # to one dispatch and restored on the way out, so it is never persisted and
        # never describes anything but the record in flight; `None` outside one.
        self.observation_record_ts: float | None = None
        # `(delivered_at, authored_by_a_human)` for the most recent prompt mux
        # typed into this pane itself. The submit hook it is about to provoke is
        # indistinguishable from one a person typed, so the queue leaves this
        # behind for the observer to consume and expire.
        self.queue_delivery_mark: tuple[float, bool] | None = None
        # The same fact for a prompt mux put on the command line that started this pane:
        # the first submit is that prompt and not a person typing now. A flag rather than
        # a dated mark, because a CLI can load for longer than the mark lives, and
        # consumed by the first submit, which can only be the prompt it describes.
        self.opening_prompt_unattended = False
        # The queued prompt submitted last, until the CLI reports what it received.
        self.sent_prompt: SentPrompt | None = None
        # Set when this PTY was promoted around a nested agent CLI; used to
        # ignore shell-prompt echoes from just before/around the promotion.
        self.agent_promoted_at: float | None = None
        # Agent backends whose name has appeared in this (still unpromoted) shell's
        # output: an agent launch is in flight and will create a transcript here.
        self.pending_agent_backends: set[str] = set()
        self.agent_exit_check_task: asyncio.Task[Any] | None = None
        self.agent_ready_task: asyncio.Task[Any] | None = None
        self.output_window: deque[tuple[float, int]] = deque()
        # Native transcripts report tool results by opaque invocation id.  Keep
        # this correlation in memory only; normalized events expose the stable
        # tool name without persisting backend-specific transcript identifiers.
        self.tool_names: dict[str, str] = {}
        # Same correlation for the tool's normalized target, so a tool_result can
        # carry the target its tool_use captured (Tier 0 fingerprints results
        # per-action rather than collapsing them onto one value).
        self.tool_targets: dict[str, str] = {}
        # Supervisor-backed sessions mirror their metadata (record snapshot,
        # hook secret, transcript path) into the supervisor so a future daemon
        # can rebuild this Session after a restart. None for in-process PTYs.
        self.meta_sink: Callable[[], None] | None = None
        # Writes operator-class input to this PTY with the full evidence
        # accounting (`input_revision`, `terminal_input`, composer and interrupt
        # bookkeeping) that every human-input path owes delivery readiness.
        # Set by the server, which owns those helpers; the observer calls it to
        # deliver an approval it has already decided (`approvals.md`). None on a
        # session the server never wired, and the observer then writes nothing —
        # a silent no-op is the correct failure, because the ordinary visible
        # approval is still armed behind it.
        self.approval_input_sink: Callable[[str, str], None] | None = None
        # Reads the same metadata blob for the durable recovery registry, which
        # unlike the supervisor mirror survives the PTY owner's own death. Set
        # for every session, supervised or in-process, because the case it covers
        # (both processes gone) does not care which one owned the PTY.
        self.recovery_meta: Callable[[], dict[str, Any]] | None = None
        # Called by the hook path the moment this session's conversation id is
        # proven, so the manager can confirm or discard a provisional transcript
        # binding. Sync: it schedules its own task rather than blocking the hook.
        self.provisional_binding_sink: Callable[[], None] | None = None

    def _terminal_core(self, stream: TerminalStream) -> TerminalCore:
        return TerminalCore(
            stream,
            pty=lambda: self.pty,
            descriptor=_SessionTerminalDescriptor(self),
            tasks=self.tasks,
        )

    def new_terminal_core(self) -> TerminalCore:
        """A fresh in-process core over this session's own stream, for a terminal
        coming back from the gateway: the stream never moved, only the core did."""
        return self._terminal_core(self.terminal.stream)

    def terminal_snapshot(self) -> tuple[dict[str, Any], int]:
        """The record snapshot and revision a terminal frame carries."""
        return self.record.snapshot(), self.revision

    def composer_screen(self) -> ComposerScreenReading | None:
        """A browser's current reading of the composer, wherever the core runs
        (`TerminalCore.composer_screen`); None when nothing current is known."""
        return self.terminal.composer_screen()

    @property
    def attended(self) -> bool:
        """Whether a browser has this session's terminal open right now.

        Asked of the terminal rather than of `subscribers`, which counts only the
        browsers attached in this process: a session served by the terminal gateway
        has its browsers there (`RemoteTerminal.attached_connections`).
        """
        return self.terminal.attached_connections > 0

    def subscribe(self, maxsize: int = 1024) -> PtySubscriber:
        return self.terminal.stream.subscribe(maxsize)

    def unsubscribe(self, subscriber: PtySubscriber) -> None:
        self.terminal.stream.unsubscribe(subscriber)

    def replay_and_subscribe(self) -> tuple[dict[str, Any], int, bytes, PtySubscriber]:
        """Atomically snapshot replay bytes and register for subsequent output.

        An attach with no position (`attach_and_subscribe`): a new attachment
        neither misses nor duplicates the boundary chunk, and `attach_replay_bytes`
        bounds only what it replays.
        """
        snapshot, revision, _kind, payload, _position, subscriber = self.attach_and_subscribe(None)
        return snapshot, revision, payload, subscriber

    @property
    def stream_id(self) -> str:
        """Which byte stream this session's ring positions count (`TerminalStream`)."""
        return self.terminal.stream.stream_id

    def attach_and_subscribe(
        self, since: int | None, stream: str | None = None
    ) -> tuple[dict[str, Any], int, str, bytes, int, PtySubscriber]:
        """One atomic attach decision: what this client gets, and from where.

        A delta when the ring provably holds every byte after ``since`` in the
        same ``stream``, the bounded replay otherwise (`TerminalStream.attach`).
        """
        return self.terminal.stream.attach(since, stream, self.terminal_snapshot)

    def replay_bytes(self) -> bytes:
        return self.terminal.stream.replay_bytes()

    def replay_window_truncated(self) -> bool:
        return self.terminal.stream.replay_window_truncated()

    def set_viewport(self, connection_id: str, cols: int, rows: int, *, hidden: bool) -> None:
        self.terminal.set_viewport(connection_id, cols, rows, hidden=hidden)

    def apply_geometry(self) -> bool:
        return self.terminal.apply_geometry()

    async def repaint_current_geometry(self) -> bool:
        return await self.terminal.repaint_current_geometry()

    def geometry_frame(self) -> dict[str, Any]:
        return self.terminal.geometry_frame()

    def publish_control(self, frame: dict[str, Any]) -> None:
        self.terminal.stream.publish_control(frame)

    def publish_output(self, data: bytes) -> None:
        self.terminal.stream.publish_output(data)

    def publish_update(self) -> None:
        self.revision += 1
        self.terminal.publish_update(
            {
                "type": "update",
                "snapshot": self.record.snapshot(),
                "revision": self.revision,
            }
        )
        # getattr-guarded so publish_update stays callable from lightweight
        # stubs that exercise transition() as a pure arbitration contract.
        meta_sink = getattr(self, "meta_sink", None)
        if meta_sink is not None:
            try:
                meta_sink()
            except Exception:
                log.debug("session meta sink failed", exc_info=True)

    def publish_exit(self, reason: str) -> None:
        self.revision += 1
        self.terminal.publish_exit(
            {
                "type": "exit",
                "snapshot": self.record.snapshot(),
                "revision": self.revision,
                "reason": reason,
            }
        )

    def transition(
        self,
        state: SessionState,
        detail: str | None,
        *,
        source: str,
        evidence: str | None = None,
        inferred: bool | None = None,
        awaiting_reason: str | None = None,
        idle_reason: str | None = None,
        force: bool = False,
    ) -> bool:
        """Apply a state transition only when its observation source is authoritative.

        Every applied transition lands in the typed ledger with the evidence
        that justified it and its proven/inferred classification; see
        apply_state_transition for the shared contract.
        """
        changed = apply_state_transition(
            self,
            state,
            detail,
            source=source,
            evidence=evidence,
            inferred=inferred,
            awaiting_reason=awaiting_reason,
            idle_reason=idle_reason,
            force=force,
        )
        if changed:
            self.publish_update()
        return changed

    def note_observer_fault(self, error: str, path: Path | None) -> None:
        """Record that the transcript observer crashed and is being restarted."""
        self.observer_restart_count += 1
        fault = {
            "ts": time.time(),
            "kind": "observer_fault",
            "error": error[:500],
            "path": str(path) if path else None,
            "restart_count": self.observer_restart_count,
        }
        self.observer_last_fault = fault
        self.state_transitions.append(fault)

    def note_watchdog_recovery(
        self,
        action: str,
        detail: str | None = None,
        *,
        stalled_seconds: float | None = None,
        tail_verdict: str | None = None,
    ) -> None:
        """Record that the quiescence watchdog resolved a stuck state."""
        self.watchdog_recoveries += 1
        self.watchdog_recovery_actions[action] = self.watchdog_recovery_actions.get(action, 0) + 1
        self.state_transitions.append(
            {
                "ts": time.time(),
                "kind": "watchdog_recovery",
                "action": action,
                "detail": detail,
                "stalled_seconds": (
                    round(stalled_seconds, 3) if stalled_seconds is not None else None
                ),
                "tail_verdict": tail_verdict,
            }
        )

    def note_reopen_blocked(self, source: str) -> None:
        """Record a late, unordered begin refused by the closed_by_transcript latch.

        Each occurrence is a hook/transcript race that would have reopened
        "working" on a finished session; the count is a regression signal.
        """
        counters = self.status_health_counters
        counters["reopen_blocked"] = counters.get("reopen_blocked", 0) + 1
        self.state_transitions.append(
            {
                "ts": time.time(),
                "kind": "reopen_blocked",
                "source": source,
                "state": self.record.state,
            }
        )

    def status_health(self, now: float | None = None) -> dict[str, Any]:
        """Per-session status-health metrics for diagnostics and soak bounds."""
        return session_status_health(self, now=now)

    def take_resync(
        self, subscriber: PtySubscriber
    ) -> tuple[int, int, bytes, dict[str, Any], int, int, dict[str, Any] | None]:
        """Capture a deterministic recovery boundary (`TerminalStream.take_resync`)."""
        return self.terminal.stream.take_resync(subscriber, self.terminal_snapshot)

    def reseed_from_supervisor(self, reseed: OutputReseed) -> None:
        """Adopt the supervisor's buffer after a stretch of output was lost on the way.

        The daemon's ring had a hole the supervisor no longer retained, so it is
        replaced, exactly as an adoption seeds it: the ring takes the supervisor's
        bytes and position, and the parsers that derive standing state from the
        stream are rebuilt from those bytes, because whatever they had read
        before the hole may have ended mid-sequence. The prompt scanners restart
        empty instead of replaying - a replay would fire prompts already acted on.
        Every attached terminal is resynced, since its cursor is in the old ring.
        """
        previous = self.scrollback.position
        self.terminal.stream.reseed(reseed.data, reseed.position)
        self.osc_signals = OscSignalParser()
        self.osc_signals.feed(reseed.data)
        self.osc7 = Osc7Parser()
        self.osc133 = Osc133Parser()
        log.warning(
            "session %s (%s): output from the supervisor had a hole it no longer retained; "
            "re-seeded the ring from its %d byte(s) at position %d (was %d) and resynced %d "
            "terminal(s)",
            self.record.id,
            self.record.name,
            len(reseed.data),
            reseed.position,
            previous,
            len(self.subscribers),
        )


class SessionManager:
    def __init__(
        self,
        adapters: dict[str, BackendAdapter],
        reaper: ProcessReaper,
        history: HistoryIndex,
        events: EventBus,
        max_scrollback: int,
        ingress_url: str,
        child_env: dict[str, str] | None = None,
        hook_spool_dir: Path | None = None,
        supervisor: SupervisorClient | None = None,
        attach_replay_bytes: int | None = None,
        status_timeline: StatusTimelineStore | None = None,
        recovery: SessionRecoveryStore | None = None,
        agent_surfaces: dict[str, str] | None = None,
        native_otel_enabled: bool = False,
    ) -> None:
        self.adapters, self.reaper, self.history, self.events = adapters, reaper, history, events
        # Durable sink for the per-session transition ledgers; None in tests
        # that exercise the manager without persistence.
        self.status_timeline = status_timeline
        # Durable registry that outlives this process and its PTY owner, so a
        # session whose end nobody recorded comes back cold instead of vanishing.
        # None in tests and whenever `session_recovery_enabled` is off.
        self.recovery = recovery
        # Cold sessions rebuilt at boot, and supervisor-owned sessions this daemon
        # converted to cold after proving the supervisor's process was gone. Both
        # are surfaced at /health so a recovery that fires is never only a log line.
        self.cold_sessions_restored = 0
        self.max_scrollback = max_scrollback
        # Scheduling class a new root is lowered to right after spawn, so its whole
        # tree inherits it (process_priority.py). The server sets it from config;
        # "normal" leaves spawned processes at whatever the supervisor gave them.
        self.session_process_priority = "normal"
        # Retention budget above, replay budget here: every Session this manager
        # builds is bound by it, whether spawned or adopted from the supervisor.
        self.attach_replay_bytes = attach_replay_bytes
        self.ingress_url = ingress_url.rstrip("/")
        self.child_env = child_env or {}
        # Per-harness `MUX_SURFACES` values ("mcp,cli", "mcp", "cli", or ""),
        # computed once at daemon start from the two capability maps
        # (`agent_surfaces.py`) and stamped into every agent pane's environment
        # so the shipped skill can read what this session actually holds.
        # Restart-scoped like every other per-harness toggle. None (tests,
        # minimal wiring) stamps nothing.
        self.agent_surfaces = agent_surfaces
        self.native_otel_enabled = native_otel_enabled
        self.hook_spool_dir = hook_spool_dir
        if hook_spool_dir is not None:
            hook_spool_dir.mkdir(parents=True, exist_ok=True)
        # When set, PTYs are spawned in the out-of-process supervisor so live
        # sessions survive a daemon restart; in-process spawning remains the
        # fallback whenever the supervisor is unreachable.
        self.supervisor = supervisor
        # Installed by the composition root. Revoke forced daemon recovery
        # durably before any live PTY can become owned by this process.
        self.before_local_pty: Callable[[], None] | None = None
        # Supervised sessions this daemon could not rebuild at adoption. They keep
        # running with no UI handle, so the count is surfaced at /health.
        self.unadopted_supervisor_sessions = 0
        self.sessions: dict[str, Session] = {}
        # Repairs discovered while adopting supervisor metadata are consumed by
        # the composition root to invalidate rebuildable provider telemetry.
        self.identity_repairs: list[tuple[str, str | None]] = []
        # Builds the per-session operator write path (`Session.approval_input_sink`).
        # Installed by the composition root, which owns the input accounting.
        self.operator_input_sink_factory: Callable[[Session], Callable[[str, str], None]] | None = (
            None
        )
        # Puts a session's terminal where it belongs - this daemon or the terminal
        # gateway (`terminal_placement.TerminalPlacement.place`) - when the session
        # starts and when it ends. Installed by the composition root; None keeps
        # every terminal here.
        self.terminal_placement: Callable[[Session], None] | None = None
        # Which provider account a session started now would authenticate as.
        # Installed by the composition root, which owns the account manager;
        # asking it here rather than importing keeps the dependency one-way,
        # since that manager already holds this one. None on a manager built
        # without it, and a session then simply carries no account stamp.
        self.provider_attribution: Callable[[str], dict[str, str | None] | None] | None = None
        # Delivery readiness, bound by the composition root once the fleet tracker
        # exists. It is what lets a stop type the harness's exit keys at all: only a
        # `safe` verdict proves the CLI sits at an empty prompt, so without it every
        # stop is a hard one (`session_end.py`).
        self.end_readiness: ReadinessOracle | None = None
        # Daemon-configured bounds stamped onto every session as it is wired, so
        # the observer reads them off the session it already has instead of
        # importing config — the same shape `approval_stabilization_seconds`
        # already uses for its test overrides.
        self.session_defaults: dict[str, Any] = {}
        # Collision groups the live identity sweep has already reported, so a
        # persistent (unhealable) conflict logs once rather than every pass.
        self._known_identity_collisions: set[tuple[str, str]] = set()
        # The `cli-state` corroboration layer (status-detection.md § ladder):
        # Claude's own per-process side state, polled on the watchdog cadence.
        # Corroboration only in this phase — it never drives SessionState.
        self.cli_state_monitor = CliStateMonitor(claude_data_home() / "sessions")
        # Transcript directory listings, scanned in a worker thread and shared by
        # every session standing in the same cwd (`transcript_scan.py`). The
        # discovery and switch-watch loops read through this rather than calling
        # the adapter on the loop, which at seven fresh sessions in one 836-file
        # directory was the load that made the daemon read as hung (2026-09-14).
        self.transcript_scans = TranscriptScanCache()
        # What the switch watcher actually spent, by decision. An idle fleet should
        # read as `*_skipped` climbing and `process_proofs`/`heuristic_searches`
        # flat; the reverse is the 2026-10-12 shape this counts against.
        self.observation_costs: dict[str, int] = dict.fromkeys(_OBSERVATION_COST_KEYS, 0)

    def observation_cost_snapshot(self) -> dict[str, Any]:
        """Switch-watcher counters plus the caches it reads, for diagnostics."""
        from .adapters.codex import rollout_identity_stats

        costs = getattr(self, "observation_costs", None) or {}
        snapshot: dict[str, Any] = {key: int(costs.get(key, 0)) for key in _OBSERVATION_COST_KEYS}
        snapshot["rollout_identities"] = rollout_identity_stats()
        if sys.platform == "win32":
            from .win_process_files import query_stats

            snapshot["open_file_queries"] = query_stats()
        return snapshot

    def _count_observation_cost(self, key: str) -> None:
        costs = getattr(self, "observation_costs", None)
        if costs is None:
            # Managers built with `__new__` in tests never ran `__init__`.
            costs = self.observation_costs = dict.fromkeys(_OBSERVATION_COST_KEYS, 0)
        costs[key] = costs.get(key, 0) + 1

    async def _recent_transcripts(
        self, adapter: BackendAdapter, cwd: Path, created_at: float
    ) -> list[tuple[float, Path, str]]:
        """`adapter.recent_transcripts`, off the loop and shared per directory."""
        scans: TranscriptScanCache | None = getattr(self, "transcript_scans", None)
        if scans is None:
            # Managers built with `__new__` in tests never ran `__init__`.
            scans = self.transcript_scans = TranscriptScanCache()
        return await scans.recent(adapter, cwd, created_at)

    def conversation_holder(self, backend: str, native_id: str) -> ConversationHolder | None:
        """The live CLI process already holding ``native_id``, if there is one.

        A conversation opens once. Anything that would resume one has to ask this
        first, because the CLI answers a second opener by exiting rather than by
        failing to start, which arrives *after* the caller has announced success.
        The mux-side check ("is one of my own panes on it") is a different and
        narrower question: it cannot see a background agent, another terminal, or
        anything else that outlives the pane that started it.
        """
        return self.cli_state_monitor.conversation_holder(require_backend(backend), native_id)

    def conversation_holders(self) -> dict[str, ConversationHolder]:
        """Every conversation a live CLI process holds, by conversation id.

        One directory read for a whole page of history rows, so a listing can mark
        what cannot be resumed instead of offering an action that would fail.
        """
        return self.cli_state_monitor.conversation_holders()

    async def _resolve_failed_supervisor_spawn(
        self, remote: RemotePtyHost, error: BaseException
    ) -> RemotePtyHost | None:
        """Decide what a failed supervisor spawn RPC actually means.

        The failure the daemon sees is "no reply", and that says nothing about
        the child. The supervisor reserves the session id *before* creating the
        process and finishes the spawn regardless of whether its reply lands, so
        the old unconditional in-process fallback could put a second agent in the
        same workspace (audit F2). Ask before falling back:

        - ``unknown`` - the supervisor never reserved the id. The failure
          provably precedes reservation, so an in-process PTY is safe.
        - ``reserved``/``live`` - it has the id. Adopt the session that already
          exists; this connection is subscribed to it and its output is arriving.
        - ``exited`` - it ran and is over. Adopt the ended session so the record
          shows what happened rather than starting a second attempt.
        - ``unsupported`` - a supervisor predating the query. Nothing can be
          learned, so keep the historical behavior and say plainly in the log
          that the fallback is being taken on ambiguous evidence.
        - ``indeterminate`` - the question could not be delivered. If the
          supervisor process is still alive, a fallback would be a coin flip on
          duplicating an agent, so the spawn fails instead. If it is confirmed
          gone, its kill-on-close job took any child with it and the fallback is
          safe again.

        Returns the host to use, or ``None`` when the caller should fall back to
        an in-process PTY.
        """
        client = self.supervisor
        sid = remote.sid
        if client is None:
            return None
        log.error("supervisor spawn failed for %s", sid, exc_info=error)
        status = await client.resolve_spawn_outcome(sid)
        if status.reserved_or_live or status.state == SPAWN_STATE_EXITED:
            client.adopt_spawned(remote, status)
            return remote
        if status.state == SPAWN_STATE_UNKNOWN:
            log.warning(
                "supervisor spawn for %s failed before the session was reserved "
                "(supervisor reports 'unknown'); falling back to an in-process PTY",
                sid,
            )
            client.unregister_host(remote)
            return None
        if status.state == SPAWN_STATE_UNSUPPORTED:
            # Documented ambiguity, not a fault: this daemon is allowed to drive a
            # supervisor older than itself rather than reap live sessions to
            # update it. The fallback below is the pre-existing behavior, and the
            # risk it carries is exactly why the query exists.
            log.error(
                "supervisor spawn for %s failed and this supervisor cannot answer "
                "spawn_status (%s); falling back to an in-process PTY WITHOUT knowing "
                "whether the supervisor already started a process for this session - "
                "if it did, two processes now share the workspace. Deploy the "
                "supervisor update (D1) to close this gap.",
                sid,
                status.detail or "unknown message type",
            )
            client.unregister_host(remote)
            return None
        if client.supervisor_process_alive():
            client.unregister_host(remote)
            raise SupervisorUnavailable(
                f"the supervisor could not be asked what became of the spawn for {sid} "
                f"({status.detail or status.state}) and its process (pid "
                f"{client.supervisor_pid}) is still alive; refusing an in-process "
                "fallback that could duplicate the agent"
            )
        log.warning(
            "supervisor spawn for %s failed and the supervisor process (pid %d) is gone "
            "(%s); its kill-on-close job reaped any child, so falling back in-process",
            sid,
            client.supervisor_pid,
            status.detail or status.state,
        )
        client.unregister_host(remote)
        return None

    async def spawn(
        self,
        *,
        backend: str,
        name: str | None,
        cwd: str | None,
        project_id: str,
        exe: str | None = None,
        args: list[str] | None = None,
        resume_native_id: str | None = None,
        fork_native_id: str | None = None,
        adopt_run_id: str | None = None,
        auto_named: bool | None = None,
        shell_profile_id: str | None = None,
        profile_env: dict[str, str] | None = None,
        extra_env: dict[str, str] | None = None,
        retain_extra_env: bool = True,
        project_label: str | None = None,
        project: ProjectIdentity | None = None,
        startup_started_at: float | None = None,
        startup_timing_ms: dict[str, float] | None = None,
        completion_mode: Literal["interactive", "one_shot"] = "interactive",
        worktree_project_root: Path | None = None,
        initial_output: bytes | None = None,
        start_cwd: str | None = None,
        model_requested: str | None = None,
        opening_prompt_unattended: bool = False,
    ) -> Session:
        startup_started_at = startup_started_at or time.perf_counter()
        startup_timing_ms = dict(startup_timing_ms or {})
        if backend not in self.adapters:
            raise ValueError(f"unknown backend: {backend}")
        backend = require_backend(backend)
        if completion_mode not in {"interactive", "one_shot"}:
            raise ValueError(f"unknown completion mode: {completion_mode}")
        if completion_mode == "one_shot" and backend != "shell":
            raise ValueError("one-shot completion is available only for shell sessions")
        if fork_native_id and resume_native_id:
            raise ValueError("a session cannot both fork and resume a conversation")
        # Inheriting a run means claiming an existing conversation's history row,
        # so it is only ever valid for the pane that is resuming that exact
        # conversation. Anything else would point two conversations at one row.
        if adopt_run_id and (backend not in AGENT_BACKENDS or not resume_native_id):
            raise ValueError("adopting an agent run requires resuming its conversation")
        sid = str(uuid.uuid4())
        native_id = resume_native_id or sid
        hook_secret = secrets.token_urlsafe(24)
        mcp_token = secrets.token_urlsafe(32)
        resolved_cwd = Path(cwd or Path.cwd()).resolve()
        if not resolved_cwd.is_dir():
            raise ValueError(f"cwd does not exist: {resolved_cwd}")
        # Where the child process actually starts. This is the Project cwd for
        # every profile except `cwd_strategy='home'`, and it is deliberately kept
        # separate from `resolved_cwd`: Project identity, transcript resolution,
        # worktree containment and every persisted record must keep naming the
        # Project, or choosing "start in my home directory" would quietly move the
        # session into a different Project (or none).
        pty_cwd = resolved_cwd
        if start_cwd:
            candidate = Path(start_cwd).resolve()
            if candidate.is_dir():
                pty_cwd = candidate
            else:
                log.warning(
                    "launch profile start directory does not exist, using the project root: %s",
                    candidate,
                )
        adapter = self.adapters[backend]
        # One source of truth for the pane's hook identity: the child environment
        # below and the per-session harness settings file the adapter writes must
        # never disagree about which session a hook speaks for.
        hook_url = f"{self.ingress_url}/api/hooks/{sid}"
        hook_spool = (
            str(self.hook_spool_dir / f"{sid}.jsonl") if self.hook_spool_dir is not None else None
        )
        opts = SpawnOptions(
            resolved_cwd,
            exe,
            args or [],
            sid,
            mcp_token,
            worktree_project_root,
            hook_url=hook_url,
            hook_secret=hook_secret,
            hook_spool=hook_spool,
        )
        if fork_native_id:
            spawn_spec = adapter.fork_spec(fork_native_id, opts)
            log.info(
                "session fork launching session=%s backend=%s parent=%s cwd=%s",
                sid,
                backend,
                fork_native_id,
                resolved_cwd,
            )
        elif resume_native_id:
            spawn_spec = adapter.resume_spec(native_id, opts)
        else:
            spawn_spec = adapter.spawn_spec(native_id, opts)
        otel_args = provider_otel_args(
            backend,
            enabled=self.native_otel_enabled,
            ingress_url=self.ingress_url,
            session_id=sid,
            secret=hook_secret,
        )
        if otel_args:
            spawn_spec = SpawnSpec(
                executable=spawn_spec.executable,
                argv=(*spawn_spec.argv, *otel_args),
                env=spawn_spec.env,
            )
        record = SessionRecord(
            sid,
            name or f"{backend}-{sid[:6]}",
            project_id,
            backend,
            native_id,
            str(resolved_cwd),
            spawn_spec.executable,
            list(spawn_spec.argv),
            shell_profile_id=shell_profile_id,
            # A resume carries the conversation's own name forward, so the pane is
            # not user-named just because a name was supplied: the caller passes
            # the flag the conversation already had, and a conversation nobody
            # renamed stays auto-titleable.
            auto_named=(name is None) if auto_named is None else auto_named,
            state="running" if backend == "shell" else "starting",
            startup_timing_ms=startup_timing_ms,
            completion_mode=completion_mode,
        )
        # Retained beside the argv it was composed into, because the argv is not a
        # readable answer: `--model` and `-c model=…` are two spellings, a resume
        # replays whatever the original launch built, and nothing downstream
        # should have to re-parse a command line to learn what was asked for.
        record.model_requested = model_requested or None
        record.spawn_backend = backend
        record.spawn_native_session_id = native_id
        record.spawn_agent_run_id = adopt_run_id
        record.spawn_env = dict(extra_env or {}) if retain_extra_env else {}
        # Stamped here because this is the only moment it is knowable: the CLI
        # about to start reads its credential file once, and a switch made later
        # does not reach back into it. Never allowed to fail a spawn - an account
        # manager that cannot answer costs one unattributed row, not a terminal.
        attribution = getattr(self, "provider_attribution", None)
        if callable(attribution):
            try:
                stamp = attribution(backend)
            except Exception:
                log.exception("could not read the provider account for %s", sid)
                stamp = None
            if stamp is not None:
                record.spawn_provider = stamp.get("provider")
                record.spawn_provider_account_id = stamp.get("account_id")
                record.spawn_provider_account_uuid = stamp.get("provider_account_id")
        if project is None:
            project_started_at = time.perf_counter()
            project = await resolve_project(resolved_cwd)
            startup_timing_ms["project_resolution"] = round(
                (time.perf_counter() - project_started_at) * 1000, 1
            )
        record.repository_id = project.id
        record.project_label = project_label or project.label
        record.project_root = project.root
        record.project_scope_id = project.id
        record.repo_group_id = project.repo_group_id
        record.spawn_cwd = str(resolved_cwd)
        record.spawn_project_scope_id = project.id
        record.spawn_repo_group_id = project.repo_group_id
        record.spawn_project_label = record.project_label
        record.spawn_project_root = project.root
        record.runtime_cwd = str(resolved_cwd)
        if backend in AGENT_BACKENDS:
            record.agent_run_id = adopt_run_id or sid
            # The run's start stays this PTY's own: it is the floor for spooled
            # hook replay and transcript candidacy, and backdating it to the
            # resumed conversation's start would re-admit a retired pane's events.
            record.agent_run_started_at = record.created_at
            record.agent_loaded_at = record.created_at
            record.run_cwd = str(resolved_cwd)
            record.run_project_scope_id = project.id
            record.run_repo_group_id = project.repo_group_id
        env_extra = {
            # Terminal capability, lowest precedence: colour never depends on how
            # the daemon was launched, and agent harnesses also get colour forced
            # past their TTY-hiding launch chain (see spawn_contract). Central here
            # so no harness can be forgotten. Everything below overrides it.
            **session_terminal_env(backend),
            **self.child_env,
            **{
                key: value
                for candidate in self.adapters.values()
                for key, value in candidate.session_env(sid).items()
            },
            **spawn_spec.env,
            **(profile_env or {}),
            # A task step's own env is the most specific instruction available, so
            # it wins over the shell profile's; mux identity below still wins over
            # both so a task shell can never spoof another session's hooks.
            **(extra_env or {}),
            "MUX_SESSION_ID": sid,
            "MUX_HOOK_URL": hook_url,
            "MUX_PROMOTE_URL": f"{self.ingress_url}/api/sessions/{sid}/promote",
            "MUX_DEMOTE_URL": f"{self.ingress_url}/api/sessions/{sid}/demote",
            # Where the agent shim reports its own lifecycle. Separate from
            # promote/demote because it is diagnostics rather than identity: it
            # never changes the session's backend, and the one fact it publishes
            # that the daemon acts on — the real CLI's pid — is what lets a shell
            # prompt under a promoted pane be classified rather than guessed
            # (`console_contention.py`).
            "MUX_SHIM_URL": f"{self.ingress_url}/api/sessions/{sid}/shim-report",
            "MUX_HOOK_SECRET": hook_secret,
            # Where an injected extension publishes a runtime inventory (its live
            # MCP tool list). Separate from the hook URL because it is not a
            # lifecycle event: nothing about session status, history, or the
            # prompt queue may depend on it, and routing it through hook ingress
            # would put a drawer feature on the path Claude blocks a user's turn
            # on. Same per-session secret, so it needs no second credential.
            "MUX_RUNTIME_URL": f"{self.ingress_url}/api/sessions/{sid}/runtime-inventory",
            "MUX_MCP_URL": f"{self.ingress_url}/mcp",
            "MUX_MCP_TOKEN": mcp_token,
            # Which fleet surfaces this pane's harness holds ("mcp,cli", "mcp",
            # "cli", or "" for neither) - what lets the one shared skill teach
            # the capability that is actually present instead of guessing.
            # Agent panes only: a shell has no fleet surface set to advertise.
            **(
                {"MUX_SURFACES": self.agent_surfaces.get(backend, "")}
                if self.agent_surfaces is not None and backend in AGENT_BACKENDS
                else {}
            ),
            **({"MUX_HOOK_SPOOL": hook_spool} if hook_spool is not None else {}),
        }
        pty_started_at = time.perf_counter()
        # Scrubbed base environment: a daemon (re)launched from inside an agent
        # session must not pass parent-Claude markers to terminals, and an agent
        # pane additionally drops any inherited NO_COLOR that would fight the colour
        # it forces (see spawn_contract.base_session_env).
        env_base = base_session_env(os.environ, backend)
        # The override layers carry a PATH of their own (the shim directory's is
        # built from the daemon's), and the winning layer's value is what the child
        # sees, so it is normalized the same way the base is (`search_path`).
        env_extra, path_report = with_normalized_search_path(
            env_extra, exclude_under=own_bundle_internals()
        )
        if path_report is not None and path_report.changed:
            log.debug(
                "session search path normalized session=%s entries=%d->%d chars=%d->%d "
                "duplicates=%d excluded=%d",
                sid,
                path_report.entries_before,
                path_report.entries_after,
                path_report.chars_before,
                path_report.chars_after,
                path_report.duplicates_removed,
                len(path_report.excluded),
            )
        if path_report is not None and path_report.exceeds_cmd_limit:
            log.warning(
                "session search path exceeds cmd.exe's %d-character limit even after "
                "normalization session=%s chars=%d entries=%d; commands run through cmd "
                "in this session will not resolve - shorten the system or user PATH",
                CMD_PATH_LIMIT,
                sid,
                path_report.chars_after,
                path_report.entries_after,
            )
        env_extra.update(
            provider_otel_env(
                backend,
                enabled=self.native_otel_enabled,
                ingress_url=self.ingress_url,
                session_id=sid,
                secret=hook_secret,
            )
        )
        pty: PtyHost | RemotePtyHost | None = None
        if self.supervisor is not None and self.supervisor.connected:
            remote = RemotePtyHost(
                self.supervisor,
                sid,
                appname=spawn_spec.executable,
                argv=tuple(spawn_spec.argv),
                cwd=str(pty_cwd),
                # The supervisor spawns children with exactly this daemon-built
                # environment; its own (potentially stale) environ is excluded.
                env=merge_environment(env_base, env_extra),
                graceful_exit=adapter.graceful_exit_keys(),
                max_scrollback=self.max_scrollback,
                initial_output=initial_output or b"",
                # Adoptable from its first instant. The meta mirror is coalesced
                # (~0.5s), so a daemon crash inside that window used to leave the
                # supervisor holding a live session with meta {} — permanently
                # unadoptable, invisible in the UI, and stoppable only by reaping
                # every session.
                meta={
                    "record": record.snapshot(),
                    "hook_secret": hook_secret,
                    "mcp_token": mcp_token,
                },
            )
            remote.prepare()
            try:
                await asyncio.to_thread(remote.spawn)
                pty = remote
            except Exception as exc:
                pty = await self._resolve_failed_supervisor_spawn(remote, exc)
        if pty is None:
            if self.before_local_pty is not None:
                await asyncio.to_thread(self.before_local_pty)
            pty = PtyHost(
                spawn_spec.executable,
                spawn_spec.argv,
                str(pty_cwd),
                reaper=self.reaper,
                graceful_exit=adapter.graceful_exit_keys(),
                env_extra=env_extra,
                env_base=env_base,
            )
            # winpty/ConPTY process creation is synchronous and can be slow when
            # Windows security scanning or a shell profile is busy. Keep it off the
            # aiohttp loop so the UI, event stream, and other terminals stay
            # responsive meanwhile.
            pty.prepare()
            await asyncio.to_thread(pty.spawn)
        startup_timing_ms["pty_spawn"] = round((time.perf_counter() - pty_started_at) * 1000, 1)
        record.pid = pty.pid
        # Lowered before anything else looks at the tree, so the shell's own first
        # children inherit the class; the inspector's pass catches any that slipped
        # through the window between the spawn and this call.
        if self.session_process_priority != "normal":
            await asyncio.to_thread(
                process_priority.apply_session_root, record.pid, self.session_process_priority
            )
        record.root_started_at = await asyncio.to_thread(process_started_at, record.pid)
        record.process_job_assignment = pty.reaper_assignment
        registration_started_at = time.perf_counter()
        ownership_job: ProcessReaper | None = None
        ownership_error: str | None = None
        # Supervisor-owned PTYs get their nested per-session job supervisor-side;
        # a daemon-held job handle would kill the tree on daemon exit and defeat
        # the whole survival property.
        create_child = (
            None if isinstance(pty, RemotePtyHost) else getattr(self.reaper, "create_child", None)
        )
        if create_child:
            try:
                ownership_job = create_child()
                ownership_job.assign(record.pid)
                record.process_job_assignment += ";nested_session_job_assigned"
            except OSError as exc:
                ownership_error = str(exc)
                record.process_job_assignment += f";nested_session_job_failed:{ownership_error}"
                if ownership_job:
                    ownership_job.close()
                ownership_job = None
        session = Session(
            record,
            pty,
            adapter,
            self.max_scrollback,
            hook_secret,
            ownership_job,
            startup_started_at,
            mcp_token=mcp_token,
            attach_replay_bytes=self.attach_replay_bytes,
        )
        if initial_output:
            session.scrollback.append(initial_output)
        # Set on the spawn path and nowhere else; see the attribute's own comment.
        session.hook_channel_watch_since = time.time()
        # Before the session is reachable, so the hook it describes cannot come first.
        session.opening_prompt_unattended = opening_prompt_unattended
        if delivers_prompts_through_pty(backend):
            session.cli_startup = CliStartup(time.monotonic())
        self.sessions[sid] = session
        self._attach_ledger_sink(session)
        self._attach_operator_input(session)
        self._attach_recovery(session)
        if isinstance(pty, RemotePtyHost):
            self._attach_meta_sink(session)
        transcript = adapter.transcript_path(native_id, resolved_cwd)
        if transcript is not None:
            # A pane must never start out tailing a file a live pane already
            # follows: two sessions on one transcript violate the identity
            # invariant. CLI forks start with a fresh placeholder; discovery
            # binds their own rollout when the CLI reports the new conversation.
            _, claimed_paths = self._live_transcript_claims(session)
            if self._path_key(transcript) in claimed_paths:
                transcript = None
        # The PTY is usable now. Durable history/event registration shares SQLite
        # with transcript reconciliation and can occasionally queue behind a large
        # import. Never hide an already-running shell behind that bookkeeping.
        registration_task = asyncio.create_task(
            self._persist_spawn_registration(
                session,
                project,
                str(transcript) if transcript else None,
                ownership_error,
                registration_started_at,
            ),
            name=f"register-{sid}",
        )
        session.registration_task = registration_task
        session.tasks.add(registration_task)
        registration_task.add_done_callback(session.tasks.discard)
        self._start_session_task(session, self._fanout(session), f"fanout-{sid}")
        self._start_session_task(session, self._ticker(session), f"ticker-{sid}")
        self._capture_agent_env_baseline(session)
        if has_observable_transcript(backend):
            record.parser_status = "waiting"
            self._start_observer(session, transcript)
        elif backend == "shell":
            self._start_detection(session)
        startup_timing_ms["registration"] = round(
            (time.perf_counter() - registration_started_at) * 1000, 1
        )
        startup_timing_ms["server_ready"] = round(
            (time.perf_counter() - startup_started_at) * 1000, 1
        )
        # Before the session is returned, so the browser that opens it finds its
        # terminal already where it will be served.
        self._place_terminal(session)
        return session

    def _place_terminal(self, session: Session) -> None:
        # getattr-guarded for managers built without `__init__` by tests.
        placement = getattr(self, "terminal_placement", None)
        if placement is None:
            return
        try:
            placement(session)
        except Exception:
            # The terminal stays where it was, which still serves it.
            log.exception("could not place the terminal of session %s", session.record.id)

    async def _persist_spawn_registration(
        self,
        session: Session,
        project: ProjectIdentity,
        transcript: str | None,
        ownership_error: str | None,
        started_at: float,
    ) -> None:
        """Persist spawn metadata after the live session is already attachable."""

        try:
            # First, and before any history write: until this row exists the
            # session is unrecoverable, and a crash inside that window is exactly
            # what cold recovery is for. It is one small INSERT on the recovery
            # store's own worker, while the history writes below share SQLite with
            # transcript reconciliation and can queue behind a large import.
            # `_mark_ended` awaits this whole task before closing the row, so the
            # open and the close can never race.
            if self.recovery is not None:
                await self.recovery.open_session(session)
            await self.history.register_project_scope(project)
            if session.record.spawn_agent_run_id:
                await self.history.resume_agent_run(session.record, transcript)
            else:
                await self.history.session_started(session.record, transcript)
            await self.events.emit(
                "session_spawned",
                session_id=session.record.id,
                backend=session.record.backend,
                name=session.record.name,
                project_scope_id=session.record.project_scope_id,
                repo_group_id=session.record.repo_group_id,
            )
            if ownership_error:
                await self.events.emit(
                    "process_ownership_degraded",
                    session_id=session.record.id,
                    source="process",
                    error=ownership_error,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            # A persistence failure is operationally important, but it must not
            # tear down the PTY or strand the browser's optimistic session tab.
            log.exception("session spawn registration failed: %s", session.record.id)
        finally:
            session.record.startup_timing_ms["durable_registration"] = round(
                (time.perf_counter() - started_at) * 1000,
                1,
            )
            session.publish_update()

    async def job_process_ids(self) -> dict[str, list[int]]:
        """Per-session Win32 job membership, merged across both PTY ownerships.

        Process attribution walks *down* from the session root, which cannot
        reach a descendant whose intermediate parent has exited -- Windows never
        clears the dead ppid and never re-parents. That is the normal shape for
        anything Codex starts, because its shell tool runs one-shot and must
        detach whatever it launches. Job membership is the ownership record that
        survives it.

        Supervisor-owned sessions hold their job handle in the supervisor and
        are fetched over RPC; a daemon-owned PTY (supervisor disabled or
        unreachable) holds its own and is read directly. Either source missing
        yields no entry, and the caller keeps the parent walk as its only
        evidence.
        """
        result: dict[str, list[int]] = {}
        client = self.supervisor
        if client is not None and client.connected:
            result.update(await client.job_pids())
        local: dict[str, list[int]] = {}
        for sid, session in self.sessions.items():
            job = session.ownership_job
            if job is None or sid in result:
                continue
            try:
                local[sid] = await asyncio.to_thread(job.process_ids)
            except OSError:
                continue
        result.update(local)
        return result

    @staticmethod
    async def _await_registration(session: Session) -> None:
        task = getattr(session, "registration_task", None)
        if task is not None and task is not asyncio.current_task() and not task.done():
            await asyncio.shield(task)

    def _attach_meta_sink(self, session: Session) -> None:
        client = self.supervisor
        if client is None:
            return

        def push() -> None:
            client.queue_meta(session.record.id, self._session_meta(session))

        session.meta_sink = push
        push()

    def _capture_agent_env_baseline(self, session: Session) -> None:
        """Snapshot the agent configuration this CLI generation is loading.

        Fire-and-forget rather than awaited on the spawn path: it is a bounded
        read of a handful of small files, but it is filesystem work and the PTY
        is already attachable. The window it opens is the only inaccuracy - a
        config edited between exec and this read is baselined as if the CLI had
        loaded it - and it is microseconds against the hours a session lives.

        Not attempted for a session with no live CLI generation, and dropped if
        a newer generation started while the read was in flight: a baseline that
        does not belong to the process it describes is worse than none, because
        the tab presents it as fact rather than as a guess.
        """
        record = session.record
        if record.backend not in AGENT_BACKENDS or record.agent_loaded_at is None:
            return
        task = asyncio.create_task(
            self._read_agent_env_baseline(session), name=f"env-baseline-{record.id}"
        )
        session.tasks.add(task)
        task.add_done_callback(session.tasks.discard)

    async def _read_agent_env_baseline(self, session: Session) -> None:
        record = session.record
        generation = record.agent_loaded_at
        try:
            baseline = await asyncio.to_thread(
                capture_config_baseline,
                backend=record.backend,
                cwd=record.agent_environment_cwd,
                args=list(record.args),
            )
        except (OSError, ValueError):
            log.debug("agent config baseline unavailable session=%s", record.id, exc_info=True)
            return
        if record.agent_loaded_at != generation:
            return
        record.agent_env_baseline = baseline

    def _attach_recovery(self, session: Session) -> None:
        """Track a live session for the durable recovery registry.

        The store samples rather than being nudged, so this is a standing
        registration and not a sink. It hands over the *same* metadata blob the
        supervisor mirror uses, minus the two credentials that must not rest on
        disk (`session_recovery.redact_meta`), so the two recovery paths rebuild
        a session from one description instead of two that can drift.
        """
        store = self.recovery
        if store is None:
            return
        session.recovery_meta = lambda: self._session_meta(session)
        store.attach(session)

    def _attach_ledger_sink(self, session: Session) -> None:
        """Wire the transition ledger into the durable status timeline.

        Same guarded-callback discipline as the meta sink: the ring nudges the
        store's dirty set synchronously and the write happens later, batched,
        on the store's own SQLite worker — never on a transition or the hook
        ingress. getattr-guarded because tests build partial managers via
        __new__ (the identity_repairs precedent).
        """
        store = getattr(self, "status_timeline", None)
        if store is not None:
            store.attach(session)

    def _attach_operator_input(self, session: Session) -> None:
        """Give this session the write path an approval delivery needs.

        The factory is installed by the server, which owns the input-accounting
        helpers (`input_revision`, `terminal_input`, composer and interrupt
        bookkeeping) that a PTY write must not skip. Absent factory leaves the
        sink `None` and the observer writes nothing, which is the correct
        degradation: the ordinary visible approval is armed behind it either way.
        getattr-guarded for the partial managers tests build via `__new__`.
        """
        factory = getattr(self, "operator_input_sink_factory", None)
        if callable(factory):
            session.approval_input_sink = factory(session)
        for name, value in (getattr(self, "session_defaults", None) or {}).items():
            setattr(session, name, value)

    @staticmethod
    def _session_meta(session: Session) -> dict[str, Any]:
        # A provisional path is deliberately not mirrored. The successor daemon
        # reads this metadata as an *established* binding and starts its observer
        # on it directly, which would silently promote a guess to a fact across a
        # restart — and across exactly the restart that erased the reasoning
        # behind it. Omitting it costs one re-derivation: the adopted session
        # re-enters `_await_owned_transcript` and either exact-matches (the hook
        # bound it in the meantime) or guesses again under the same rules.
        transcript = None if session.transcript_provisional else session.transcript_path
        observation_state = getattr(session, "observation_state", {})
        hook_sequences = observation_state.get("hook_sequences")
        ordered_hook_state = (
            {
                str(source)[:64]: sequence
                for source, sequence in hook_sequences.items()
                if isinstance(source, str)
                and isinstance(sequence, int)
                and not isinstance(sequence, bool)
                and sequence > 0
            }
            if isinstance(hook_sequences, dict)
            else {}
        )
        hook_sequence_duplicates = observation_state.get("hook_sequence_duplicates", 0)
        return {
            "record": session.record.snapshot(),
            "hook_secret": session.hook_secret,
            "mcp_token": session.mcp_token,
            "transcript_path": str(transcript) if transcript else None,
            "agent_lifecycle_id": session.agent_lifecycle_id,
            "approval_candidate": getattr(session, "approval_candidate", None),
            "hook_sequences": ordered_hook_state,
            "hook_sequence_duplicates": (
                hook_sequence_duplicates
                if isinstance(hook_sequence_duplicates, int)
                and not isinstance(hook_sequence_duplicates, bool)
                and hook_sequence_duplicates >= 0
                else 0
            ),
        }

    @staticmethod
    def _infer_spawn_backend(record: SessionRecord) -> Backend:
        """Recover the immutable root provider from legacy supervisor metadata."""
        if record.spawn_backend == "shell" or record.spawn_backend in AGENT_BACKENDS:
            return record.spawn_backend
        inferred = infer_agent_executable_backend(record.exe, record.args)
        if inferred is not None:
            return inferred
        # Older direct-agent records already used the mux id as their durable
        # history owner. A promoted shell receives a separate run id — as does a
        # root agent that has rolled its conversation, which is what agent_run_seq
        # distinguishes from the promoted case, and one that inherited the run of
        # the conversation it resumed, which spawn_agent_run_id distinguishes.
        if record.backend in AGENT_BACKENDS and (
            record.agent_run_id == record.id
            or record.agent_run_seq > 0
            or (
                record.spawn_agent_run_id is not None
                and record.agent_run_id == record.spawn_agent_run_id
            )
        ):
            return record.backend
        return "shell"

    @classmethod
    def _ensure_spawn_identity(cls, record: SessionRecord) -> None:
        record.spawn_backend = cls._infer_spawn_backend(record)
        if record.agent_loaded_at is None:
            if record.spawn_backend in AGENT_BACKENDS:
                record.agent_loaded_at = record.created_at
            elif record.backend in AGENT_BACKENDS:
                # Compatibility for supervisor records written before this field
                # existed. The first observed run is the closest durable floor.
                record.agent_loaded_at = record.agent_run_started_at or record.created_at
        if record.spawn_native_session_id:
            return
        # Which argv tokens carry a conversation id is the harness's own CLI grammar,
        # declared once on its descriptor. Matching the strings here recognized only
        # Claude and Codex, so an omp, pi, or opencode pane spawned as a resume kept
        # its placeholder id with nothing reporting that it had.
        native_id = native_id_from_args(record.spawn_backend, record.args)
        record.spawn_native_session_id = native_id or record.id

    @staticmethod
    def _path_key(path: Path | str) -> str:
        # Cached: `_live_transcript_claims` asks this for every live session's
        # transcript on every discovery tick, and a realpath syscall per session
        # per tick per caller is what a fifty-session fleet spends its loop on.
        return resolve_path_cached(path).casefold()

    def _live_transcript_claims(
        self, exclude: Session | None = None
    ) -> tuple[set[tuple[str, str]], set[str]]:
        native_ids: set[tuple[str, str]] = set()
        paths: set[str] = set()
        for other in getattr(self, "sessions", {}).values():
            if other is exclude or other.record.state in {"exited", "crashed"}:
                continue
            if other.record.backend in AGENT_BACKENDS:
                native_ids.add((other.record.backend, other.record.native_session_id))
                transcript_path = getattr(other, "transcript_path", None)
                if transcript_path:
                    paths.add(self._path_key(transcript_path))
        return native_ids, paths

    async def _prime_claim_keys(
        self, session: Session | None, extra: Iterable[Path | str] = ()
    ) -> None:
        """Resolve, in one worker call, every path the sync claim checks will key.

        `_live_transcript_claims`, `_path_key`, `_resolved_cwd` and
        `_same_cwd_siblings` read keys through `resolve_path_cached`, which only
        pays a syscall the first time it sees a path. Async callers prime here
        first, so that one time is never on the loop: the fleet's transcript paths
        and working directories, plus whatever the caller is about to compare.
        """
        paths: list[Path | str] = list(extra)
        for other in getattr(self, "sessions", {}).values():
            record = getattr(other, "record", None)
            if record is None or getattr(record, "state", None) in {"exited", "crashed"}:
                continue
            transcript = getattr(other, "transcript_path", None)
            if transcript:
                paths.append(transcript)
            cwd = getattr(record, "run_cwd", None) or getattr(record, "cwd", None)
            if cwd:
                paths.append(cwd)
        if session is not None:
            cwd = session.record.run_cwd or session.record.cwd
            if cwd:
                paths.append(cwd)
        await resolve_paths_async(paths)

    def _unclaimed_transcripts(
        self,
        session: Session,
        candidates: list[tuple[float, Path, str]],
    ) -> list[tuple[float, Path, str]]:
        claimed_ids, claimed_paths = self._live_transcript_claims(session)
        backend = session.adapter.name
        distinct: dict[tuple[str, str], tuple[float, Path, str]] = {}
        for item in candidates:
            modified, path, native_id = item
            if (backend, native_id) in claimed_ids:
                continue
            if self._path_key(path) in claimed_paths:
                continue
            if (backend, native_id) in session.ignored_detection_runs:
                continue
            key = (native_id, self._path_key(path))
            if key not in distinct or modified > distinct[key][0]:
                distinct[key] = item
        return list(distinct.values())

    async def _named_conversation_transcript(self, session: Session, cwd: Path) -> Path | None:
        """This pane's own conversation file, when the adapter can name it outright.

        Only for an id mux did not invent: a backend that mints its own conversation
        id carries the mux session id as a placeholder until discovery, and asking
        where *that* conversation lives is asking about a conversation nobody has
        seen. A resumed pane is the case this exists for. Its id came from the row it
        resumed, its file already exists, and its mtime predates the pane — so the
        recency scan below can never see it, and on Windows an open rollout's mtime
        can stay frozen at creation for hours, which makes "wait for the mtime to
        catch up" no fallback at all. Before this, a resumed Codex pane stayed
        unobserved for its whole life unless it happened to write a turn *and* the
        mtime happened to refresh: no transcript tab, no tokens, no context, and a
        history entry that could never be resumed again.

        Identity is still proved, never guessed: the adapter answers from the file's
        own first record, and the same claim rules as `_unclaimed_transcripts` apply,
        so this can only ever bind a file no live pane owns.
        """
        record = session.record
        if not record.native_session_id or record.native_session_id == record.id:
            return None
        adapter = session.adapter
        native_id = record.native_session_id

        def locate() -> Path | None:
            path = adapter.transcript_path(native_id, cwd)
            return path if path is not None and path.is_file() else None

        try:
            # In a thread, adapter lookup included: this runs on the 0.5s discovery
            # tick of every session waiting for its CLI's first record, and a Codex
            # lookup walks the rollout tree and reads a header to prove the id.
            path = await asyncio.to_thread(locate)
        except OSError:
            return None
        if path is None:
            return None
        backend = session.adapter.name
        await self._prime_claim_keys(session, (path,))
        claimed_ids, claimed_paths = self._live_transcript_claims(session)
        if (backend, record.native_session_id) in claimed_ids:
            return None
        if self._path_key(path) in claimed_paths:
            return None
        if (backend, record.native_session_id) in session.ignored_detection_runs:
            return None
        return path

    def _relocated_conversation_transcript(
        self,
        adapter: Any,
        backend: str,
        native_id: str,
        claimed_ids: set[tuple[str, str]],
        claimed_paths: set[str],
    ) -> Path | None:
        """This conversation's file when the cwd it was computed from is no longer true.

        `_named_conversation_transcript` asks the adapter where the conversation
        *would* live given a cwd, which is the right question right up until the CLI
        moves: Claude relocates the file into the slug for its new working directory
        when a session enters a native worktree, and every path the daemon derived
        from the spawn cwd stops existing. Across a daemon restart there is then
        nothing left to adopt — the mirrored path is dead, the recency scan reads the
        wrong directory, and the session comes back permanently unobserved.

        Searching by conversation id is safe here in a way an mtime scan is not: mux
        dictates the id at spawn, so a file named after it is this session's by
        construction. The ordinary claim rules still apply on top, so a file a live
        sibling already follows is never taken.
        """
        if not native_id:
            return None
        if (backend, native_id) in claimed_ids:
            return None
        locate = getattr(adapter, "locate_transcript", None)
        if locate is None:
            return None
        try:
            path = cast("Path | None", locate(native_id))
        except OSError:
            return None
        if path is None or self._path_key(path) in claimed_paths:
            return None
        return path

    async def _await_owned_transcript(
        self, session: Session, stop_event: asyncio.Event
    ) -> tuple[Path, bool] | None:
        """Wait for a transcript this live PTY may follow, and say how strongly.

        Returns ``(path, provisional)``. ``provisional=False`` is an exact
        conversation-id match and binds everything. ``provisional=True`` is an
        adoption by elimination and may only drive state
        (`_may_adopt_sole_candidate`).
        """
        located_at = 0.0
        while not stop_event.is_set():
            cwd = Path(session.record.run_cwd or session.record.cwd)
            started = session.record.agent_run_started_at or session.record.created_at
            direct = await self._named_conversation_transcript(session, cwd)
            if direct is not None:
                return direct, False
            proven = await self._process_owned_transcript(session)
            if proven is not None:
                return proven, False
            try:
                listing = await self._recent_transcripts(session.adapter, cwd, started)
                await self._prime_claim_keys(session, [item[1] for item in listing])
                candidates = self._unclaimed_transcripts(session, listing)
            except OSError:
                candidates = []
            exact = [item for item in candidates if item[2] == session.record.native_session_id]
            if exact:
                return max(exact)[1], False
            # Every candidate above was read out of the directory the *spawn* cwd
            # names. A conversation whose CLI has since moved is not in there at all,
            # so before falling back to elimination, ask where the file actually is.
            # Throttled and off-thread: this searches rather than computes, and the
            # common reason to be in this loop is a CLI that has simply not written
            # its first record yet.
            now = time.monotonic()
            if (
                getattr(session.adapter, "resolves_transcript_by_cwd", False)
                and session.record.native_session_id
                and now - located_at >= TRANSCRIPT_LOCATE_INTERVAL_SECONDS
            ):
                located_at = now
                claimed_ids, claimed_paths = self._live_transcript_claims(session)
                located = await asyncio.to_thread(
                    self._relocated_conversation_transcript,
                    session.adapter,
                    session.adapter.name,
                    session.record.native_session_id,
                    claimed_ids,
                    claimed_paths,
                )
                if located is not None:
                    return located, False
            # In a thread: the creation-time gate is a stat, and this loop ticks
            # every 0.5 s for as long as the CLI has not written its first record.
            if len(candidates) == 1 and await asyncio.to_thread(
                self._may_adopt_sole_candidate, session, candidates[0][1], started
            ):
                return candidates[0][1], True
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=0.5)
            except TimeoutError:
                pass
        return None

    @staticmethod
    def _process_proof_due(
        session: Session, current: Path | None, last_write: float | None, now: float
    ) -> str | None:
        """Why the OS-handle proof should run now, or None when it should not.

        The proof answers "which rollout does this pane's Codex process hold open",
        and the answer can only change when the conversation moves. A conversation
        cannot move without the CLI being handed a line or running a turn
        (`_switch_evidence_at`), so after one baseline proof per followed file the
        proof waits for such evidence - and for the evidence to have settled
        without the followed file being written, because a prompt answered in the
        same conversation writes it and proves the file still followed. Before this
        (2026-09-22 to 2026-10-12) it ran every 10 s for every idle Codex pane,
        forever, and each run enumerated the host's ~450,000 handles under the GIL.

        A pane that follows nothing yet, or follows a provisional binding, keeps
        probing without evidence, because finding the file or upgrading a guess to
        a proof is what this exists for; that probing backs off while the answer
        stays empty (`process_proof_spacing`), and fresh evidence cuts the wait
        back to the minimum. No proof ever runs closer together than
        `PROCESS_PROOF_MIN_INTERVAL_SECONDS`.
        """
        state = session.observation_state
        since = now - float(state.get("process_transcript_probe_at", 0.0))
        if since < PROCESS_PROOF_MIN_INTERVAL_SECONDS:
            return None
        evidence = _switch_evidence_at(session, last_write)
        fresh = evidence > float(state.get("process_proof_evidence", 0.0))
        searching = "unbound" if current is None else None
        if searching is None and getattr(session, "transcript_provisional", False):
            searching = "provisional"
        if searching is not None:
            spacing = float(state.get("process_proof_spacing", PROCESS_PROOF_MIN_INTERVAL_SECONDS))
            return searching if fresh or since >= spacing else None
        if state.get("process_proof_baseline") != _proof_baseline_key(current):
            return "baseline"
        if not fresh:
            return None
        if time.time() - evidence < TRANSCRIPT_SWITCH_QUIET_SECONDS:
            # Not settled: the CLI may yet write this line into the followed file.
            return None
        return "evidence"

    async def _process_owned_transcript(
        self,
        session: Session,
        current: Path | None = None,
        last_write: float | None = None,
    ) -> Path | None:
        resolver = getattr(session.adapter, "process_transcript_path", None)
        if not callable(resolver) or session.record.pid <= 0 or not session.record.root_started_at:
            return None
        now = time.monotonic()
        state = session.observation_state
        reason = self._process_proof_due(session, current, last_write, now)
        if reason is None:
            self._count_observation_cost("process_proofs_skipped")
            return None
        self._count_observation_cost("process_proofs")
        state["process_transcript_probe_at"] = now
        state["process_proof_baseline"] = _proof_baseline_key(current)
        state["process_proof_evidence"] = max(
            float(state.get("process_proof_evidence", 0.0)),
            _switch_evidence_at(session, last_write),
        )
        state["process_proof_reason"] = reason
        native_before = session.record.native_session_id
        adapter = session.adapter
        pid, started_at = session.record.pid, session.record.root_started_at

        def prove() -> tuple[Path | None, str | None]:
            # The OS query and the identity read it needs both run here: the
            # identity read was on the loop until 2026-10-12, where its `realpath`
            # was the single most frequent frame in the stall log.
            proven = resolver(pid, started_at)
            if not isinstance(proven, Path):
                return None, None
            return proven, adapter.transcript_native_id(proven)

        path, native = await asyncio.to_thread(prove)
        # A hook may have bound/rolled this session while the OS query ran.
        if path is None or native_before != session.record.native_session_id:
            state["process_transcript_probe"] = "unavailable_or_superseded"
            _back_off_process_proof(state)
            return None
        await self._prime_claim_keys(session, (path,) if current is None else (path, current))
        claimed_ids, claimed_paths = self._live_transcript_claims(session)
        if (
            not native
            or (session.record.backend, native) in claimed_ids
            or self._path_key(path) in claimed_paths
        ):
            state["process_transcript_probe"] = "identity_unavailable_or_owned_elsewhere"
            _back_off_process_proof(state)
            return None
        if current is not None and self._path_key(path) == self._path_key(current):
            # Confirmed what is already followed: nothing moved, so the next proof
            # (which still needs fresh evidence) may wait longer.
            _back_off_process_proof(state)
        else:
            state["process_proof_spacing"] = PROCESS_PROOF_MIN_INTERVAL_SECONDS
        state["process_transcript_probe"] = "root_process_open_file"
        if state.get("process_transcript_proof") != str(path):
            state["process_transcript_proof"] = str(path)
            evidence = {
                "native_session_id": native,
                "transcript_path": str(path),
                "pty_pid": session.record.pid,
                "reason": "root_process_open_file",
            }
            session.state_transitions.append(
                {"ts": time.time(), "kind": "transcript_process_binding", **evidence}
            )
            log.info(
                "session %s transcript proven by root process: %s", session.record.id, path.name
            )
            await self.events.emit(
                "transcript_process_binding",
                session_id=session.record.id,
                source="process",
                backend=session.record.backend,
                **evidence,
            )
        return path

    @staticmethod
    def _may_adopt_sole_candidate(session: Session, candidate: Path, started: float) -> bool:
        """Whether the sole unclaimed candidate may be followed *provisionally*.

        Never for identity. The candidate pool is the backend's shared per-cwd
        transcript directory, so "the only unclaimed file" can easily be an
        unmanaged CLI's conversation (a headless `claude -p` from a script, a
        plain-terminal `codex`), and no filesystem gate separates them:

        - For a backend that mints its own conversation id, "created after this run
          began" plus "our PTY was producing output when it appeared" both pass for an
          outsider, because an agent TUI repaints continuously — verified live: an
          unbound Codex pane adopted the rollout of a `codex` run started outside mux
          in the same cwd, rekeying itself to the stranger's thread.
        - Nothing in Codex's `session_meta` separates them either. `originator`
          distinguishes only the headless `codex exec` case (`codex_exec`/`exec`); an
          interactive outsider reports `codex-tui`/`cli`, exactly like ours.

        So identity still comes only from a hook, which an outsider cannot forge:
        it arrives over this session's own loopback ingress authenticated with this
        session's own secret, and Codex names its `thread-id` on
        `agent-turn-complete` (`_bind_native_id_from_hook`).

        What changed is the *consequence* of following a file. Adoption used to
        mean rekeying `native_session_id`, writing the history row, and publishing
        the file's tokens and context — all of which mis-render a stranger's work
        under this pane's identity, which is why this returned False outright. A
        provisional follow does none of that (`provisional_observation_blocks`);
        it may move turn state and nothing else. The worst case for a wrong guess
        is therefore a pane that reads "working" while an unrelated codex runs:
        cosmetic, self-correcting on the next real hook, and strictly more
        conservative for delivery than the alternative.

        The alternative is not "stay safe", it is "say nothing". Codex cannot name
        its thread until its first turn *ends*, so refusing here left every fresh
        pane reporting "ready · turn complete" for the whole first turn while its
        rollout sat on disk unread — measured live at 200 s, with the rollout's own
        `task_started` written 4 s after spawn.

        Gates, all required:

        - The backend must mint its own conversation id. Claude never needs this
          path (its transcript is *derived* from the id mux injected as
          `--session-id`, so the exact match always exists), and taking it there
          would be a pure downgrade.
        - The session must still be unbound, so this can never displace or race a
          conversation the daemon already established.
        - The file must have been *created* around this agent run's start, not
          merely written to recently. This is the one gate the original analysis
          did not apply: `recent_transcripts` filters on mtime, which any live
          outsider passes continuously, while creation time is a fact about the
          file's own origin that a long-running outsider cannot satisfy.
        """
        adapter = getattr(session, "adapter", None)
        if getattr(adapter, "assigns_conversation_id", True):
            return False
        from .observation import conversation_unbound

        if not conversation_unbound(session):
            return False
        created = file_created_at(candidate)
        if created is None:
            return False
        return abs(created - started) <= _TRANSCRIPT_CREATION_SLACK_SECONDS

    def _adoption_transcript_claims(
        self,
        records: dict[str, SessionRecord],
        metas: dict[str, dict[str, Any]],
        exclude_sid: str,
    ) -> tuple[set[tuple[str, str]], set[str]]:
        """Return claims backed by each other session's root-process identity."""
        native_ids: set[tuple[str, str]] = set()
        paths: set[str] = set()
        for other_sid, other in records.items():
            if other_sid == exclude_sid or other.state in {"exited", "crashed"}:
                continue
            root_backend = other.spawn_backend or "shell"
            backend = root_backend if root_backend in AGENT_BACKENDS else other.backend
            if backend not in AGENT_BACKENDS:
                continue
            # A direct root agent has priority over mutable metadata. For a
            # promoted shell, the active backend/native pair remains authoritative.
            claim_ids: set[str] = set()
            # Whether mux dictated this pane's conversation id at spawn, which is
            # what makes the id a standing claim rather than a discovered guess.
            mux_minted_id = assigns_conversation_id(backend)
            if root_backend in AGENT_BACKENDS:
                if other.agent_run_seq > 0 and other.backend == backend:
                    # A rolled conversation is no longer the one it spawned with,
                    # so a borrowed (resume) spawn id claims nothing and the
                    # live id claims the file.
                    claim_ids.add(other.native_session_id)
                    if mux_minted_id:
                        # But the conversation named by this pane's own mux id was
                        # minted for this pane and can never be another live pane's:
                        # a sibling holding it after this pane rolled can only have
                        # been cross-attributed onto it. Without this standing claim,
                        # the rightful owner's own corruption hid the conflict from
                        # every sibling.
                        claim_ids.add(other.id)
                elif mux_minted_id:
                    claim_ids.add(other.spawn_native_session_id or other.id)
                elif other.backend == backend:
                    claim_ids.add(other.native_session_id)
            else:
                claim_ids.add(other.native_session_id)
            for native_id in claim_ids:
                if native_id:
                    native_ids.add((backend, native_id))
            raw_path = metas.get(other_sid, {}).get("transcript_path")
            if other.backend == backend and isinstance(raw_path, str) and raw_path:
                paths.add(self._path_key(raw_path))
        return native_ids, paths

    def _adoption_transcript(
        self,
        record: SessionRecord,
        meta: dict[str, Any],
        records: dict[str, SessionRecord],
        metas: dict[str, dict[str, Any]],
    ) -> Path | None:
        backend = record.spawn_backend or "shell"
        if backend not in AGENT_BACKENDS:
            return None
        adapter = self.adapters[backend]
        claimed_ids, claimed_paths = self._adoption_transcript_claims(records, metas, record.id)
        current_raw = meta.get("transcript_path")
        current = Path(current_raw) if isinstance(current_raw, str) and current_raw else None
        if current is not None and record.backend == backend and current.is_file():
            # `is_file` because a mirrored path is only a memory of where the file
            # was. A Claude session that entered a worktree while the daemon was down
            # left this path behind entirely, and re-adopting it hands the observer a
            # name for something that no longer exists — which then fails silently,
            # since a missing file is exactly what the staleness guard cannot read.
            current_native = adapter.transcript_native_id(current)
            if (
                current_native
                and (backend, current_native) not in claimed_ids
                and self._path_key(current) not in claimed_paths
            ):
                return current
        cwd = Path(record.run_cwd or record.spawn_cwd or record.cwd)
        # After a conversation rollover the spawn id names a retired conversation;
        # the live native id is what this run is expected to be writing.
        expected = (
            record.native_session_id if record.agent_run_seq > 0 else record.spawn_native_session_id
        )
        # A conversation the adapter can name outright needs no correlation. This is
        # what re-binds a resumed pane across a daemon restart that lost its mirrored
        # path: its transcript is older than the pane, so the recency scan below is
        # blind to it (`_named_conversation_transcript`).
        if expected and expected != record.id:
            try:
                named = adapter.transcript_path(expected, cwd)
            except OSError:
                named = None
            if (
                named is not None
                and named.is_file()
                and (backend, expected) not in claimed_ids
                and self._path_key(named) not in claimed_paths
            ):
                return named
        try:
            candidates = adapter.recent_transcripts(cwd, record.created_at)
        except OSError:
            return None
        unclaimed = [
            (modified, path, native_id)
            for modified, path, native_id in candidates
            if (backend, native_id) not in claimed_ids and self._path_key(path) not in claimed_paths
        ]
        exact = [item for item in unclaimed if item[2] == expected]
        if exact:
            return max(exact)[1]
        # Everything above reads the directory the recorded cwd names. A session
        # whose CLI moved (a Claude native worktree) writes somewhere else entirely,
        # so ask for the conversation by id before settling for elimination.
        located = self._relocated_conversation_transcript(
            adapter, backend, expected or record.id, claimed_ids, claimed_paths
        )
        if located is not None:
            return located
        # Ambiguity is not identity evidence. Waiting for a lifecycle hook or a
        # unique transcript is safer than attaching a sibling's conversation.
        distinct = {self._path_key(item[1]): item for item in unclaimed}
        return next(iter(distinct.values()))[1] if len(distinct) == 1 else None

    @staticmethod
    def _reset_provider_observation(record: SessionRecord) -> None:
        record.state = "starting"
        record.state_detail = None
        record.awaiting_reason = None
        record.tokens_in = 0
        record.tokens_out = 0
        record.tokens_cache_read = 0
        record.tokens_cache_write = 0
        record.cost_usd = 0.0
        record.context_window = 0
        record.context_pct = 0
        record.context_peak_pct = 0
        record.compaction_count = 0
        record.last_compaction_at = None
        record.compaction_capability = None
        record.compaction_confidence = None
        record.provider = None
        record.provider_account_hashes = {}
        record.model = None
        record.measurement_source = None
        record.harness_status = HarnessStatus()
        record.parser_status = "waiting"
        record.parser_diagnostic = None
        record.parser_events_seen = 0
        record.parser_unknown_events = 0
        record.parser_unknown_signatures = {}
        record.parser_schema_version = None
        record.observation_stale_since = None
        record.observation_diagnostic = None
        # Run-scoped like the annotations: a turn duration measured in a replaced
        # conversation is not this one's, and keeping it would date the new run's
        # first idle with the old run's last turn.
        record.last_turn_ms = None
        # And the sum of them, for the same reason at a longer range: a total
        # that survived the replacement would report the new conversation as
        # hours old on its first turn.
        record.worked_ms = 0.0
        record.turn_started_at = None
        record.turn_epoch = 0
        record.active_turn_id = None
        record.interrupt_pending_at = None
        record.interrupt_pending_source = None
        # Same scope: a prompt addressed to the conversation being replaced was
        # not addressed to this one, and carrying it over would report the new
        # run as hours into work nobody has asked it for yet.
        record.last_human_prompt_at = None
        # Same again: the anchor dates work dispatched by the conversation being
        # replaced, so carrying it over would report the successor as hours into
        # a request it has not been given.
        record.running_work_since = None
        # Annotations describe the observation identity being reset here. This is
        # a silent record-level clear for the adoption-repair paths (no Session,
        # no ledger yet); live callers ledger via clear_all_standing_activity
        # *before* reaching this.
        record.standing_activity.clear()
        # Same argument for the approval grant: it was authorized against the
        # observation identity being replaced here. `effective_mode` would refuse
        # it anyway on the run-id mismatch; this stops the record from displaying
        # authority that is no longer in force.
        record.approval_policy = ApprovalPolicy()

    def _reconcile_adopted_root_identity(
        self,
        record: SessionRecord,
        meta: dict[str, Any],
        records: dict[str, SessionRecord],
        metas: dict[str, dict[str, Any]],
    ) -> tuple[Path | None, str | None, dict[str, str] | None]:
        """Reassert a direct agent's provider ownership after daemon reload."""
        backend = record.spawn_backend or "shell"
        raw_path = meta.get("transcript_path")
        current_path = Path(raw_path) if isinstance(raw_path, str) and raw_path else None
        if backend == "shell":
            if record.backend not in AGENT_BACKENDS:
                return current_path, None, None
            claimed_ids, claimed_paths = self._adoption_transcript_claims(records, metas, record.id)
            current_claimed = (record.backend, record.native_session_id) in claimed_ids or (
                current_path is not None and self._path_key(current_path) in claimed_paths
            )
            if not current_claimed:
                return current_path, None, None
            previous = {
                "backend": record.backend,
                "native_session_id": record.native_session_id,
                "transcript_path": str(current_path) if current_path else "",
            }
            bad_run_id = record.agent_run_id
            record.backend = "shell"
            record.native_session_id = record.spawn_native_session_id or record.id
            record.agent_run_id = None
            record.agent_run_started_at = None
            record.agent_loaded_at = None
            record.agent_env_baseline = {}
            record.run_cwd = None
            record.run_project_scope_id = None
            record.run_repo_group_id = None
            record.repository_id = record.spawn_project_scope_id
            record.project_scope_id = record.spawn_project_scope_id
            record.repo_group_id = record.spawn_repo_group_id
            record.project_label = record.spawn_project_label
            record.project_root = record.spawn_project_root
            if record.auto_named:
                record.name = f"shell-{record.id[:6]}"
            self._reset_provider_observation(record)
            record.state = "running"
            record.parser_status = "not_applicable"
            return None, bad_run_id, previous
        if backend not in AGENT_BACKENDS:
            return current_path, None, None
        transcript = self._adoption_transcript(record, meta, records, metas)
        adapter = self.adapters[backend]
        transcript_native = adapter.transcript_native_id(transcript) if transcript else None
        claimed_ids, claimed_paths = self._adoption_transcript_claims(records, metas, record.id)
        current_claimed = (record.backend, record.native_session_id) in claimed_ids or (
            current_path is not None and self._path_key(current_path) in claimed_paths
        )
        # A root agent's run id is normally its session id, and anything else is
        # corruption to repair. A conversation rollover is the one legitimate
        # exception: `agent_run_seq > 0` records that the daemon itself minted a
        # successor run for this PTY, so the id is expected rather than bad. Without
        # this the first daemon restart after a `/clear` would "repair" the live run
        # away and quarantine its history row as misattributed.
        rolled = record.agent_run_seq > 0 and bool(record.agent_run_id)
        # A resumed pane is the second legitimate exception, and the mirror of the
        # first: it inherited the run of the conversation it resumed, so a run id
        # that is not the session id is expected from its first moment. The
        # evidence is immutable spawn metadata rather than a counter, and it
        # lapses on its own — a later rollover mints a run of this pane's own,
        # which stops matching.
        adopted = (
            record.agent_run_seq == 0
            and record.spawn_agent_run_id is not None
            and record.agent_run_id == record.spawn_agent_run_id
        )
        # The exception does not extend to a rolled conversation that a sibling's
        # root identity claims: two panes cannot write one transcript, and the
        # sibling's claim is immutable spawn evidence while this record's rolled id
        # is mutable observer output. Blanket-trusting it is how a cross-attributed
        # identity survived every daemon restart. Treat the roll as corrupt and let
        # the repair below fall back to this pane's own spawn anchor.
        if (rolled or adopted) and (backend, record.native_session_id) in claimed_ids:
            rolled = False
            adopted = False
        expected_run_id = record.agent_run_id if rolled or adopted else record.id
        changed = (
            record.backend != backend
            or current_claimed
            or record.agent_run_id != expected_run_id
            or (
                current_path is not None
                and (
                    transcript is None or self._path_key(current_path) != self._path_key(transcript)
                )
            )
        )
        if not changed:
            return transcript or current_path, None, None
        previous = {
            "backend": record.backend,
            "native_session_id": record.native_session_id,
            "transcript_path": str(current_path) if current_path else "",
        }
        # A repaired-away run id is normally this pane's own misattributed row, and
        # quarantining it is how its copied messages stop surfacing. An inherited
        # one is not the pane's: it is the resumed conversation's own row, holding
        # that conversation's history, so it is dropped rather than quarantined.
        bad_run_id = (
            record.agent_run_id
            if record.agent_run_id not in {expected_run_id, record.spawn_agent_run_id}
            else None
        )
        record.backend = backend
        fallback_native_id = (
            record.native_session_id if rolled else (record.spawn_native_session_id or record.id)
        )
        record.native_session_id = transcript_native or fallback_native_id
        record.agent_run_id = expected_run_id
        if not rolled:
            record.agent_run_started_at = record.created_at
            # A repaired root is back on its spawn conversation. Clearing the roll
            # counter also drops the (equally corrupt) persisted lifecycle anchor
            # in the adoption path below, which only honours it for rolled roots.
            record.agent_run_seq = 0
        record.run_cwd = record.spawn_cwd or record.cwd
        record.run_project_scope_id = record.spawn_project_scope_id or record.project_scope_id
        record.run_repo_group_id = record.spawn_repo_group_id or record.repo_group_id
        record.repository_id = record.spawn_project_scope_id or record.repository_id
        record.project_scope_id = record.spawn_project_scope_id or record.project_scope_id
        record.repo_group_id = record.spawn_repo_group_id or record.repo_group_id
        record.project_label = record.spawn_project_label or record.project_label
        record.project_root = record.spawn_project_root or record.project_root
        if record.auto_named:
            record.name = f"{backend}-{record.id[:6]}"
        self._reset_provider_observation(record)
        return transcript, bad_run_id, previous

    async def adopt_supervisor_sessions(self) -> int:
        """Rebuild live sessions announced by the supervisor at daemon boot.

        This is the reattach half of the session-preserving reload: the
        supervisor kept the ConPTYs and authoritative scrollback while the
        daemon was gone; each entry's mirrored metadata rebuilds the record,
        the scrollback snapshot seeds the local mirror, and the normal fanout/
        observer/detection machinery resumes from there.
        """
        client = self.supervisor
        if client is None:
            return 0
        records: dict[str, SessionRecord] = {}
        metas: dict[str, dict[str, Any]] = {}
        for info in client.initial_sessions:
            sid = str(info.get("sid") or "")
            raw_meta = info.get("meta")
            pre_meta = raw_meta if isinstance(raw_meta, dict) else {}
            snapshot = pre_meta.get("record")
            if not sid or not isinstance(snapshot, dict):
                continue
            try:
                parsed_record = SessionRecord.from_snapshot(snapshot)
            except (TypeError, ValueError):
                continue
            self._ensure_spawn_identity(parsed_record)
            records[sid] = parsed_record
            metas[sid] = pre_meta
        adopted = 0
        self.unadopted_supervisor_sessions = 0
        for info in client.initial_sessions:
            sid = str(info.get("sid") or "")
            if not sid or sid in self.sessions:
                continue
            raw_meta = info.get("meta")
            meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
            record_snapshot = meta.get("record")
            if not isinstance(record_snapshot, dict):
                # Nothing to rebuild from. Leave the entry untouched: killing it
                # would violate the survival contract, and a daemon that does
                # know it may still come back. Counted, because otherwise a live
                # agent running with no UI handle is visible only as a log line.
                log.warning("supervised session %s has no metadata; not adopting", sid)
                self.unadopted_supervisor_sessions += 1
                continue
            record = records.get(sid)
            if record is None:
                log.warning("could not rebuild session record for %s", sid)
                self.unadopted_supervisor_sessions += 1
                continue
            if record.state in {"exited", "crashed"}:
                # Fully ended and already persisted by a previous daemon; the
                # supervisor entry is a leftover.
                client.notify({"t": "remove", "sid": sid})
                continue
            host = host_for_adoption(client, info)
            host.prepare()
            try:
                response, replay = await client.subscribe(host)
            except Exception:
                log.exception("could not subscribe to supervised session %s", sid)
                client.unregister_host(host)
                self.unadopted_supervisor_sessions += 1
                continue
            transcript_path, bad_run_id, previous_identity = self._reconcile_adopted_root_identity(
                record, meta, records, metas
            )
            # The preflight maps are also consulted by sessions adopted later in
            # this pass. Replace stale ownership evidence immediately so a
            # repaired record cannot make its former sibling path look claimed.
            meta["transcript_path"] = str(transcript_path) if transcript_path else None
            adapter = self.adapters.get(record.backend) or self.adapters["shell"]
            hook_secret = str(meta.get("hook_secret") or "") or secrets.token_urlsafe(24)
            # Never regenerate the MCP token: the agent holds the original in its
            # env, so a fresh one would authenticate nobody. Empty stays empty.
            session = Session(
                record,
                host,
                adapter,
                self.max_scrollback,
                hook_secret,
                mcp_token=str(meta.get("mcp_token") or ""),
                attach_replay_bytes=self.attach_replay_bytes,
            )
            raw_hook_sequences = meta.get("hook_sequences")
            if isinstance(raw_hook_sequences, dict):
                session.observation_state["hook_sequences"] = {
                    str(source)[:64]: sequence
                    for source, sequence in raw_hook_sequences.items()
                    if isinstance(source, str)
                    and isinstance(sequence, int)
                    and not isinstance(sequence, bool)
                    and sequence > 0
                }
            raw_hook_sequence_duplicates = meta.get("hook_sequence_duplicates")
            if (
                isinstance(raw_hook_sequence_duplicates, int)
                and not isinstance(raw_hook_sequence_duplicates, bool)
                and raw_hook_sequence_duplicates >= 0
            ):
                session.observation_state["hook_sequence_duplicates"] = raw_hook_sequence_duplicates
            raw_approval_candidate = meta.get("approval_candidate")
            if isinstance(raw_approval_candidate, dict):
                raw_candidate_started_at = raw_approval_candidate.get("started_at")
                try:
                    candidate_started_at = (
                        float(raw_candidate_started_at)
                        if isinstance(raw_candidate_started_at, (int, float, str))
                        else 0.0
                    )
                except (TypeError, ValueError):
                    candidate_started_at = 0.0
                if candidate_started_at > 0.0 and math.isfinite(candidate_started_at):
                    session.approval_candidate = {
                        "started_at": candidate_started_at,
                        "source": str(raw_approval_candidate.get("source") or "hook"),
                        "evidence": str(
                            raw_approval_candidate.get("evidence") or "approval:restored"
                        ),
                        "detail": str(raw_approval_candidate.get("detail") or "Approval needed"),
                    }
            if previous_identity is not None:
                # The candidate belonged to the disputed run. Identity repair
                # deliberately refuses to carry run-scoped attention across it.
                session.approval_candidate = None
            session.scrollback.seed(replay, int(response.get("position", len(replay))))
            # The screen switch is written once, at startup, and never repeated.
            # Replaying the retained bytes through the parser is what keeps an
            # adopted session's screen mode known across a daemon restart; without
            # it the fact would be lost for the whole remaining life of the PTY.
            session.screen.feed(replay)
            session.bracketed_paste.feed(replay)
            session.sticky_modes.feed(replay)
            session.osc_signals.feed(replay)
            session.transcript_path = transcript_path
            lifecycle = meta.get("agent_lifecycle_id")
            # The lifecycle anchor is what Branch forks from and what the exit
            # check demotes against, and the observer never rewrites it. A promoted
            # shell has always carried one; a *root* agent now does too once it has
            # rolled its conversation, and dropping it there would send Branch back
            # to the pre-rollover conversation after every daemon restart.
            session.agent_lifecycle_id = (
                lifecycle
                if isinstance(lifecycle, str)
                and lifecycle
                and record.backend in AGENT_BACKENDS
                and (record.spawn_backend == "shell" or record.agent_run_seq > 0)
                else None
            )
            if record.spawn_backend == "shell" and record.backend in AGENT_BACKENDS:
                session.agent_promoted_at = time.time()
            self.sessions[sid] = session
            self._attach_ledger_sink(session)
            self._attach_operator_input(session)
            self._attach_meta_sink(session)
            # Adopted sessions rejoin the durable registry too, or a session that
            # survived one restart would silently stop being checkpointed and its
            # row would stop being updated - so the *next* crash, the one this
            # exists for, would recover it from whatever the previous daemon last
            # wrote. `open_session` is an upsert, which also restores a row that
            # retention pruned or that a previous daemon closed in error.
            if self.recovery is not None:
                self._attach_recovery(session)
                try:
                    await self.recovery.open_session(session)
                except Exception:
                    log.exception("could not re-open the recovery row for %s", sid)
            if session.approval_candidate is not None:
                # Local import avoids the observation -> session module cycle.
                from .observation import restore_pending_approval

                await restore_pending_approval(session, self.events)
            # Identity repair mutates record.state directly (it runs before the
            # Session exists). Ledger it now that one does, so the state-log after
            # a restart does not start with a state nothing explains — the
            # scenario where the ledger is most needed.
            if previous_identity is not None:
                apply_state_transition(
                    session,
                    record.state,
                    record.state_detail,
                    source="daemon",
                    evidence="adoption:identity_repair",
                    force=True,
                )
            self._start_session_task(session, self._fanout(session), f"fanout-{sid}")
            self._start_session_task(session, self._ticker(session), f"ticker-{sid}")
            if host.isalive():
                if previous_identity is not None:
                    if not hasattr(self, "identity_repairs"):
                        self.identity_repairs = []
                    self.identity_repairs.append((sid, record.agent_run_id))
                    if bad_run_id:
                        await self.history.quarantine_misattributed_agent_run(
                            bad_run_id, "root_identity_reconciled"
                        )
                    if record.backend in AGENT_BACKENDS:
                        await self.history.session_promoted(
                            record,
                            str(session.transcript_path) if session.transcript_path else "",
                        )
                        await self.history.reopen_agent_run(record.agent_run_id or record.id)
                    await self.events.emit(
                        "session_identity_reconciled",
                        session_id=sid,
                        source="daemon",
                        previous=previous_identity,
                        backend=record.backend,
                        native_session_id=record.native_session_id,
                        transcript_path=(
                            str(session.transcript_path) if session.transcript_path else None
                        ),
                    )
                if has_observable_transcript(record.backend):
                    self._start_observer(session, session.transcript_path)
                elif record.backend == "shell":
                    self._start_detection(session)
            else:
                await self._mark_ended(session, "process_exit")
                self._queue_unmeasured_run_repair(session)
            adopted += 1
            await self.events.emit(
                "session_reattached",
                session_id=sid,
                source="daemon",
                backend=record.backend,
                pid=record.pid,
            )
        return adopted

    async def restore_cold_sessions(
        self, *, project_exists: Callable[[str], bool] | None = None
    ) -> int:
        """Rebuild sessions whose end nobody was able to record.

        Runs **after** supervisor adoption, and that order is the whole
        correctness argument: a row still marked open describes a session this
        daemon's predecessor never closed, and the only thing that distinguishes
        "still running, just handed back by the supervisor" from "its process
        died with the daemon" is whether adoption already claimed the id. Running
        this first would show a live agent as a dead pane.

        A cold session is deliberately an ordinary `Session` in the registry
        rather than a parallel kind of thing: that is what puts it back in
        `GET /api/sessions`, back in the sidebar, back in the persisted pane
        layout (which the browser prunes against the live set), and within reach
        of the Resume it already had. It carries `state="crashed"` so every
        consumer that gates on a terminal state excludes it without being taught
        anything, plus `cold=True` for the handful of places that must tell a
        recovered session from one that merely exited.

        No fanout, no ticker, no observer, no detection: there is no process to
        observe. The session exists to be looked at, resumed, or dismissed.
        """
        store = self.recovery
        if store is None:
            return 0
        try:
            # Adopted sessions are excluded inside the query rather than filtered
            # out here: reading a checkpoint is file I/O on the startup path, and
            # after a session-preserving restart every open row belongs to a live
            # adopted session.
            rows = await store.open_rows(exclude=tuple(self.sessions))
        except Exception:
            log.exception("could not read the session recovery registry")
            return 0
        restored = 0
        for row in rows:
            if row.session_id in self.sessions:
                # Adoption already rebuilt it from the supervisor: the process is
                # alive and this row is simply the one it has been updating.
                continue
            if project_exists is not None and not project_exists(row.project_id):
                # Nowhere to render it. Closing the row rather than leaving it
                # open keeps it from being reconsidered on every later boot.
                await store.close_session(row.session_id, "project_missing")
                continue
            try:
                session = self._build_cold_session(row, reason="daemon_lost")
            except Exception:
                log.exception("could not rebuild cold session %s", row.session_id)
                continue
            self.sessions[row.session_id] = session
            self._attach_ledger_sink(session)
            self._attach_operator_input(session)
            restored += 1
            await self.events.emit(
                "session_cold_restored",
                session_id=row.session_id,
                source="daemon",
                backend=session.record.backend,
                reason="daemon_lost",
                terminal_bytes=session.scrollback.size,
                terminal_captured_at=session.record.cold_terminal_at,
                terminal_skipped=session.record.cold_terminal_skipped,
            )
        self.cold_sessions_restored = restored
        if restored:
            log.warning(
                "%d session(s) recovered cold: their processes are gone, and the "
                "daemon that owned them never recorded how they ended",
                restored,
            )
        return restored

    async def restore_inactive_sessions(
        self, *, project_exists: Callable[[str], bool] | None = None
    ) -> int:
        """Restore intentionally inactive rows and finish interrupted stand-downs."""
        store = self.recovery
        if store is None:
            return 0
        try:
            rows = await store.inactive_rows()
        except Exception:
            log.exception("could not read inactive sessions from the durable registry")
            return 0
        restored = 0
        for row in rows:
            if project_exists is not None and not project_exists(row.project_id):
                await store.discard(row.session_id)
                continue
            existing = self.sessions.get(row.session_id)
            if existing is not None:
                existing.record.inactive = True
                existing.record.inactive_since = row.inactive_at
                existing.record.requested_end_reason = "stood_down"
                if existing.record.state not in TERMINAL_SESSION_STATES:
                    await self.stop(row.session_id, reason="stood_down")
                await store.mark_inactive(existing)
                existing.publish_update()
                session = existing
            else:
                try:
                    session = self._build_inactive_session(row)
                except Exception:
                    log.exception("could not rebuild inactive session %s", row.session_id)
                    continue
                self.sessions[row.session_id] = session
                self._attach_ledger_sink(session)
                self._attach_operator_input(session)
            restored += 1
            await self.events.emit(
                "session_inactive_restored",
                session_id=row.session_id,
                source="daemon",
                backend=session.record.backend,
                inactive_since=session.record.inactive_since,
            )
        return restored

    def _build_inactive_session(self, row: RecoveredSession) -> Session:
        """One intentionally stopped session as a dead, visible registry entry."""
        session = self._build_cold_session(row, reason="stood_down")
        record = session.record
        record.state = "exited"
        record.state_detail = "inactive; no process is running"
        record.cold = False
        record.cold_since = None
        record.cold_reason = None
        record.inactive = True
        record.inactive_since = row.inactive_at or row.updated_at
        record.requested_end_reason = "stood_down"
        record.pid = -1
        record.root_started_at = None
        return session

    def _build_cold_session(self, row: RecoveredSession, *, reason: str) -> Session:
        """One recovered registry row as a dead-but-visible `Session`."""
        record = SessionRecord.from_snapshot(dict(row.meta.get("record") or {}))
        self._ensure_spawn_identity(record)
        now = time.time()
        record.state = "crashed"
        record.state_since = now
        record.state_detail = "recovered after an unexpected shutdown"
        record.cold = True
        record.cold_since = now
        record.cold_reason = reason
        record.cold_terminal_at = row.terminal.captured_at if row.terminal else None
        record.cold_terminal_skipped = row.checkpoint_skipped
        record.inactive = False
        record.inactive_since = None
        record.pid = -1
        record.root_started_at = None
        # Everything below described a running process. A dead one holds no
        # standing engagements, has no open turn, is waiting on nothing, and its
        # exit code is genuinely unknown - reporting the last one observed would
        # be inventing a cause of death.
        record.standing_activity = []
        record.turn_started_at = None
        record.running_work_since = None
        record.active_turn_id = None
        record.awaiting_reason = None
        record.idle_reason = None
        record.interrupt_pending_at = None
        record.interrupt_pending_source = None
        record.requested_end_reason = None
        record.exit_code = None
        record.runtime_cwd_live = False
        adapter = self.adapters.get(record.backend) or self.adapters["shell"]
        host = PtyHost(
            record.exe,
            tuple(record.args),
            record.spawn_cwd or record.cwd,
            cols=(row.terminal.geometry or (120, 30))[0] if row.terminal else 120,
            rows=(row.terminal.geometry or (120, 30))[1] if row.terminal else 30,
        )
        # Prepared but never spawned: `PtyHost` with no child is already exactly
        # the contract a cold session needs (`isalive()` False, `pid` -1,
        # `release`/`stop` no-ops, writes refused), so this needs no second
        # implementation of a host that does nothing.
        host.prepare()
        session = Session(
            record,
            host,
            adapter,
            self.max_scrollback,
            # A fresh unguessable secret rather than the one this session ran
            # with: that one is not persisted, and an empty string would
            # *authenticate* - `compare_digest("", "")` is True, so a hook with no
            # header would be accepted by a session that must accept nothing.
            secrets.token_urlsafe(24),
            mcp_token="",
            attach_replay_bytes=self.attach_replay_bytes,
        )
        if row.terminal is not None and row.terminal.data:
            # Position starts at the restored length, not at the pre-crash ring
            # position: this is a new stream, and `_delta_covers` refuses deltas
            # on a cold session for the same reason.
            session.scrollback.seed(row.terminal.data, len(row.terminal.data))
            # The same replay the adoption path performs, and for the same
            # reason: the modes a child set once and never repeated are only
            # recoverable by re-reading the bytes that set them, and without this
            # the attach preamble would restore nothing.
            session.screen.feed(row.terminal.data)
            session.bracketed_paste.feed(row.terminal.data)
            session.sticky_modes.feed(row.terminal.data)
            session.osc_signals.feed(row.terminal.data)
        transcript = row.meta.get("transcript_path")
        if isinstance(transcript, str) and transcript:
            # Read-only: nothing tails it, but the Transcript tab and Resume both
            # navigate by it, and for an agent that file is the real recovery.
            session.transcript_path = Path(transcript)
        return session

    def _start_observer(self, session: Session, transcript: Path | None) -> None:
        if session.observer_task and not session.observer_task.done():
            session.agent_stop_event.set()
            session.observer_task.cancel()
        session.agent_stop_event = asyncio.Event()
        session.transcript_path = transcript
        # Every caller that hands a path here derived it from identity evidence
        # (spawn id, hook-reported rollover, adoption metadata). Only the
        # elimination path inside `_observe` sets this, and it clears here so a
        # re-bind can never inherit a previous run's provisional standing.
        session.transcript_provisional = False
        session.provisional_binding_sink = lambda: self._queue_provisional_resolution(session)
        task = asyncio.create_task(
            self._observe(session, transcript, session.agent_stop_event),
            name=f"observe-{session.record.id}",
        )
        session.observer_task = task
        session.tasks.add(task)

    def _queue_provisional_resolution(self, session: Session) -> None:
        """Schedule provisional-binding resolution off the hook request path."""
        if not session.transcript_provisional:
            return
        task = asyncio.create_task(
            self._resolve_provisional_transcript(session),
            name=f"provisional-bind-{session.record.id}",
        )
        session.tasks.add(task)
        task.add_done_callback(session.tasks.discard)

    def _queue_unmeasured_run_repair(self, session: Session) -> None:
        """Measure an adopted, already-ended run that never got its measurements.

        Its observer is gone, so nothing else will ever read its transcript again.
        A run lands here when an older build withheld its model and usage until
        it exited (the 2026-12-19 vocabulary gap) - a session-preserving restart
        onto the build that understands its transcript is the moment it can be
        put right. Off the adoption path: it reads a whole file.
        """
        record = session.record
        # Which harnesses can be measured this way is the harvest's own
        # exhaustive dispatch; anything else it answers with None.
        if not has_observable_transcript(record.backend):
            return
        if record.model and record.measurement_source:
            return
        if session.transcript_path is None or session.transcript_provisional:
            return
        task = asyncio.create_task(
            self._repair_unmeasured_run(session), name=f"measure-ended-{record.id}"
        )
        session.tasks.add(task)
        task.add_done_callback(session.tasks.discard)

    async def _repair_unmeasured_run(self, session: Session) -> None:
        from .observation import harvest_transcript_measurements

        record = session.record
        path = session.transcript_path
        if path is None:
            return
        try:
            figures = await asyncio.to_thread(harvest_transcript_measurements, record, path)
        except OSError as exc:
            log.info(
                "session %s: ended run left unmeasured; its transcript %s is unreadable: %s",
                record.id,
                path,
                exc,
            )
            return
        if figures is None:
            log.info(
                "session %s: ended run left unmeasured; transcript %s yields no measurement "
                "this build may claim",
                record.id,
                path.name,
            )
            return
        for name, value in figures.items():
            setattr(record, name, value)
        log.info(
            "session %s: measured ended run from its transcript %s (model=%s tokens_in=%s "
            "tokens_out=%s source=%s)",
            record.id,
            path.name,
            record.model,
            record.tokens_in,
            record.tokens_out,
            record.measurement_source,
        )
        await self.events.emit(
            "run_measurements_repaired",
            session_id=record.id,
            source="daemon",
            backend=record.backend,
            model=record.model,
            tokens_in=record.tokens_in,
            tokens_out=record.tokens_out,
            measurement_source=record.measurement_source,
        )
        if record.agent_run_id:
            await self.history.update_agent_summary(record)
        session.publish_update()

    async def _resolve_provisional_transcript(self, session: Session) -> None:
        """Confirm or discard a guessed transcript now that the id is proven.

        Runs in its own task, never inside the observer, so the discard branch is
        free to restart that observer without cancelling its own caller.
        """
        if not session.transcript_provisional:
            return
        path = session.transcript_path
        native_id = session.record.native_session_id
        observed = session.adapter.transcript_native_id(path) if path is not None else None
        if path is not None and observed and observed == native_id:
            # The guess was right. Everything the provisional standing withheld —
            # identity-derived history, tokens, context, model — is now safe. The
            # observer already tailing this file simply keeps going, which is why
            # what it held back is applied here: it will not read those records
            # again, and a Codex turn names its model only in its first record.
            from .observation import release_withheld_attribution

            session.transcript_provisional = False
            release_withheld_attribution(session)
            await self.history.session_promoted(session.record, str(path))
            await self.events.emit(
                "transcript_binding_confirmed",
                session_id=session.record.id,
                source="hook",
                scope="root",
                backend=session.record.backend,
                transcript_path=str(path),
                native_session_id=native_id,
            )
            session.publish_update()
            return
        # Refuted: the pane was following someone else's conversation. Nothing
        # durable was written under it (that is the point of the standing), so
        # dropping the guess is complete. Re-entering the observer with no path
        # now takes the exact-match route, which exists from this moment on.
        log.info(
            "session %s discarding provisional transcript %s: conversation is %s",
            session.record.id,
            path.name if path is not None else "<none>",
            native_id,
        )
        await self.events.emit(
            "transcript_binding_discarded",
            session_id=session.record.id,
            source="hook",
            scope="root",
            backend=session.record.backend,
            transcript_path=str(path) if path is not None else None,
            native_session_id=native_id,
        )
        self._start_observer(session, None)

    def _start_detection(self, session: Session) -> None:
        if session.detection_task and not session.detection_task.done():
            session.detection_task.cancel()
        task = asyncio.create_task(
            self._detect_nested_agent(session), name=f"detect-{session.record.id}"
        )
        session.detection_task = task
        session.tasks.add(task)

    async def _detect_nested_agent(self, session: Session) -> None:
        scan_cursor = session.scrollback.position
        detection_started_at = time.time()
        agent_names = [name for name in self.adapters if name != "shell"]
        max_name_len = max((len(name) for name in agent_names), default=0)
        # Published on the session so a sibling agent's transcript-switch watcher
        # can see that an unpromoted agent launch is in flight in this cwd and
        # refuse to adopt the transcript that launch is about to create.
        seen_names: set[str] = session.pending_agent_backends
        seen_names.clear()
        carry = b""
        while not session.stop_event.is_set() and session.pty.isalive():
            if session.record.backend != "shell":
                return
            if session.record.runtime_boundary != "local":
                try:
                    await asyncio.wait_for(session.stop_event.wait(), timeout=0.5)
                except TimeoutError:
                    pass
                continue
            # Scan only output produced since the previous poll, accumulating which
            # agent names have appeared. A plain shell may never launch an agent, so
            # re-joining and re-lowercasing the whole retained scrollback twice a
            # second is pure waste; the carry tail catches a name split across the
            # poll boundary, and remembering names keeps the sticky wait-for-transcript
            # behavior even after the echoed command scrolls out of the window.
            current = session.scrollback.position
            if current > scan_cursor:
                with background.account(AGENT_DISCOVERY_COST):
                    haystack = (carry + session.scrollback.bytes_since(scan_cursor)).lower()
                    scan_cursor = current
                    before = len(seen_names)
                    for name in agent_names:
                        if name.encode() in haystack:
                            seen_names.add(name)
                    carry = haystack[-(max_name_len - 1) :] if max_name_len > 1 else b""
                    if len(seen_names) != before:
                        # Publish the launch window. A pane still reading as `shell`
                        # while an agent boots inside it applies shell input encoding
                        # to an agent composer, and on the frozen app that window was
                        # measured at ~10 s — long enough to cover the CLI's own
                        # terminal capability probes and a user's first keystrokes.
                        session.record.agent_launch_pending = sorted(seen_names)
                        session.publish_update()
            # Full-screen CLIs redraw the echoed command quickly and ANSI can split
            # prompt text, so exact ``> claude`` matching is not reliable. Only
            # output and native transcript activity created during this detection
            # pass may promote the shell; retained output from an ended agent must
            # never identify a new run.
            launched = [self.adapters[name] for name in seen_names]
            if not launched:
                try:
                    await asyncio.wait_for(session.stop_event.wait(), timeout=0.5)
                except TimeoutError:
                    pass
                continue
            try:
                detection_cwd = Path(session.record.runtime_cwd or session.record.cwd)
                with background.account(AGENT_DISCOVERY_COST):
                    candidates = [
                        (modified, adapter.name, path, native_id)
                        for adapter in launched
                        for modified, path, native_id in await self._recent_transcripts(
                            adapter, detection_cwd, detection_started_at
                        )
                        if (adapter.name, native_id) not in session.ignored_detection_runs
                    ]
            except OSError:
                # The CLI's own startup cleanup deletes old transcripts under the
                # glob. One unlucky stat must not kill the shim-less promotion
                # fallback for the rest of the session's life.
                candidates = []
            claimed_ids, claimed_paths = self._live_transcript_claims(session)
            distinct = {
                (backend, native_id, self._path_key(path)): (
                    modified,
                    backend,
                    path,
                    native_id,
                )
                for modified, backend, path, native_id in candidates
                if (backend, native_id) not in claimed_ids
                and self._path_key(path) not in claimed_paths
            }
            if len(distinct) == 1:
                _, backend, path, native_id = next(iter(distinct.values()))
                backend = require_backend(backend)
                await self._begin_agent_run(session)
                session.adapter = self.adapters[backend]
                session.pty.graceful_exit = session.adapter.graceful_exit_keys()
                session.record.backend = backend
                session.record.native_session_id = native_id
                session.transition(
                    "starting", None, source="daemon", evidence="backend_detected", force=True
                )
                session.record.parser_status = "waiting"
                session.record.parser_diagnostic = None
                session.record.parser_events_seen = 0
                session.record.parser_unknown_events = 0
                session.record.parser_unknown_signatures = {}
                session.record.parser_schema_version = None
                reset_session_observation_state(session, "backend_detected")
                session.agent_promoted_at = time.time()
                # This path has no shim, so no process id will ever be reported
                # for the CLI; the console check falls back to `cli_state` and,
                # failing that, to the transcript. Clearing is still owed: the
                # launch window is over and any earlier contention belonged to a
                # run that has ended.
                self._reset_console_identity(session)
                session.publish_update()
                await self.history.session_promoted(session.record, str(path))
                await self.events.emit(
                    "backend_detected",
                    session_id=session.record.id,
                    backend=backend,
                    native_session_id=native_id,
                )
                self._start_observer(session, path)
                return
            try:
                await asyncio.wait_for(session.stop_event.wait(), timeout=0.5)
            except TimeoutError:
                pass

    async def promote(
        self, sid: str, backend: str, native_id: str, launch_cwd: str | None = None
    ) -> Session:
        if backend not in AGENT_BACKENDS:
            raise ValueError(f"cannot promote session to {backend}")
        backend = require_backend(backend)
        session = self.resolve(sid)
        self._ensure_spawn_identity(session.record)
        if session.record.runtime_boundary != "local":
            log.warning(
                "session %s rejected %s promotion across remote boundary",
                session.record.id,
                backend,
            )
            raise ValueError("agent promotion is unavailable inside a remote shell")
        if session.record.spawn_backend in AGENT_BACKENDS:
            await self.events.emit(
                "backend_promotion_ignored",
                session_id=session.record.id,
                source="daemon",
                reason="root_agent_owns_pty",
                root_backend=session.record.spawn_backend,
                requested_backend=backend,
                requested_native_session_id=native_id,
            )
            return session
        if session.record.backend == backend and session.agent_lifecycle_id == native_id:
            return session
        if session.record.backend == backend and session.record.native_session_id == native_id:
            session.agent_lifecycle_id = native_id
            return session
        if session.record.backend in AGENT_BACKENDS:
            await self.events.emit(
                "backend_promotion_ignored",
                session_id=session.record.id,
                source="daemon",
                reason="agent_run_already_active",
                root_backend=session.record.spawn_backend,
                requested_backend=backend,
                requested_native_session_id=native_id,
            )
            return session
        session.ignored_detection_runs.discard((backend, native_id))
        session.agent_lifecycle_id = native_id
        # Anything spooled before this promotion belongs to a run that is over.
        self.discard_hook_spool(session.record.id)
        await self._begin_agent_run(session, launch_cwd)
        adapter = self.adapters[backend]
        session.adapter = adapter
        session.pty.graceful_exit = adapter.graceful_exit_keys()
        session.record.backend = backend
        session.record.native_session_id = native_id
        session.transition("starting", None, source="daemon", evidence="promotion", force=True)
        session.record.parser_status = "waiting"
        session.record.parser_diagnostic = None
        session.record.parser_events_seen = 0
        session.record.parser_unknown_events = 0
        session.record.parser_unknown_signatures = {}
        session.record.parser_schema_version = None
        reset_session_observation_state(session, "promotion")
        clear_all_standing_activity(session, evidence="promotion")
        revoke_approval_policy(session, evidence="promotion")
        session.record.state_detail = None
        session.state_source_priority = -1
        session.agent_promoted_at = time.time()
        # A new agent generation owns the console from here. The previous run's
        # process id, and any contention it was in, are facts about a process that
        # is gone; the shim's `child_started` report repopulates the pid moments
        # later, and inheriting the old one would point liveness checks at a pid
        # Windows has very likely already recycled.
        self._reset_console_identity(session)
        if session.record.auto_named:
            session.record.name = Path(session.record.run_cwd or session.record.cwd).name or backend
        session.publish_update()
        transcript = adapter.transcript_path(
            native_id, Path(session.record.run_cwd or session.record.cwd)
        )
        await self.history.session_promoted(session.record, str(transcript) if transcript else "")
        await self.events.emit(
            "backend_detected",
            session_id=session.record.id,
            source="daemon",
            backend=backend,
            native_session_id=native_id,
        )
        self._start_observer(session, transcript)
        return session

    async def demote(self, sid: str, backend: str, native_id: str) -> Session:
        session = self.resolve(sid)
        await self._await_registration(session)
        self._ensure_spawn_identity(session.record)
        if session.record.spawn_backend in AGENT_BACKENDS:
            await self.events.emit(
                "backend_demotion_ignored",
                session_id=session.record.id,
                source="daemon",
                reason="root_agent_owns_pty",
                root_backend=session.record.spawn_backend,
                requested_backend=backend,
                requested_native_session_id=native_id,
            )
            return session
        if session.record.backend != backend:
            return session
        lifecycle_id = session.agent_lifecycle_id or session.record.native_session_id
        if lifecycle_id != native_id:
            return session
        observed_native_id = session.record.native_session_id
        session.ignored_detection_runs.add((backend, native_id))
        session.ignored_detection_runs.add((backend, observed_native_id))
        await self.history.update_agent_summary(session.record)
        await self.history.agent_run_ended(session.record, "agent_exit")
        await self._stop_observer(session)
        session.agent_lifecycle_id = None
        session.adapter = self.adapters["shell"]
        session.pty.graceful_exit = session.adapter.graceful_exit_keys()
        session.record.backend = "shell"
        session.record.native_session_id = session.record.id
        session.transition("running", None, source="daemon", evidence="demotion", force=True)
        session.record.context_window = 0
        session.record.context_pct = 0
        session.record.parser_status = "not_applicable"
        session.record.parser_diagnostic = None
        session.record.parser_events_seen = 0
        session.record.parser_unknown_events = 0
        session.record.parser_unknown_signatures = {}
        session.record.parser_schema_version = None
        reset_session_observation_state(session, "demotion")
        clear_all_standing_activity(session, evidence="demotion")
        revoke_approval_policy(session, evidence="demotion")
        session.observation_replay = False
        session.agent_promoted_at = None
        self._reset_console_identity(session)
        session.transcript_path = None
        session.transcript_provisional = False
        # The spool is keyed by mux session id, which survives demotion. Anything
        # the ending agent run left behind would replay into the next promotion.
        self.discard_hook_spool(session.record.id)
        session.record.agent_run_id = None
        session.record.agent_run_started_at = None
        session.record.agent_loaded_at = None
        session.record.agent_env_baseline = {}
        session.record.run_cwd = None
        session.record.run_project_scope_id = None
        session.record.run_repo_group_id = None
        session.record.repository_id = session.record.spawn_project_scope_id
        session.record.project_label = session.record.spawn_project_label
        session.record.project_root = session.record.spawn_project_root
        session.record.project_scope_id = session.record.spawn_project_scope_id
        session.record.repo_group_id = session.record.spawn_repo_group_id
        session.state_source_priority = -1
        if session.record.auto_named:
            session.record.name = f"shell-{session.record.id[:6]}"
        session.publish_update()
        await self.events.emit(
            "backend_demoted",
            session_id=session.record.id,
            source="daemon",
            backend=backend,
            native_session_id=observed_native_id,
        )
        self._start_detection(session)
        return session

    async def _stop_observer(self, session: Session) -> None:
        """Halt transcript observation and wait for the tail task to be gone.

        Callers that are about to rewrite the record's conversation identity must
        do this first: a still-running observer re-derives ``native_session_id``
        from the file it is tailing at the top of every loop, so a cancellation
        that has not landed yet can put the *previous* conversation's id back over
        the one just written.
        """
        session.agent_stop_event.set()
        if session.observer_task and not session.observer_task.done():
            session.observer_task.cancel()
            await asyncio.gather(session.observer_task, return_exceptions=True)
        session.observer_task = None

    async def _apply_conversation_rollover(
        self,
        session: Session,
        *,
        native_id: str,
        transcript: Path | None,
        reason: str,
        source: str,
        confirmed: bool = True,
    ) -> bool:
        """Retire the current agent run and open a new one on the same PTY.

        An in-CLI ``/clear`` (Claude) or ``/new`` (Codex) replaces the provider
        conversation underneath a live session: new native id, new transcript file,
        same PTY, same mux session, same hook secret and MCP token. That is a new
        *agent run*, and treating it as one is what keeps every run-scoped consumer
        honest — queue bindings strand instead of delivering into a wiped
        conversation, Tier 0 facts and detector evidence stop spanning the seam,
        the titler retitles, and Branch forks the conversation the user is actually
        in rather than its predecessor.

        The outgoing run is closed exactly as an agent exit closes it, so its
        history row keeps its own native id, transcript path, indexed messages, and
        final token/context figures. The successor gets a *new* row. Nothing that
        measured the old conversation carries into the new one.

        Does not touch the observer task — the two callers differ on that. Returns
        ``True`` when a rollover actually happened.
        """
        record = session.record
        backend = record.backend
        if backend not in AGENT_BACKENDS or session.stopping:
            return False
        if record.state in TERMINAL_STATES:
            return False
        if not native_id or native_id == record.native_session_id:
            return False
        if session.agent_lifecycle_id == native_id:
            return False
        owner = self._live_conversation_owner(session, backend, native_id)
        if owner is not None:
            # An in-CLI `/resume` onto a conversation a live sibling owns. Following
            # it would put two panes on one conversation and — because a rollover
            # moves `agent_lifecycle_id` — would make this pane look like a rightful
            # owner to the identity sweep, which then heals neither and leaves the
            # collision standing. Verified live: two panes both reported the same
            # conversation, and its tokens, indefinitely.
            #
            # Refusing keeps this pane's identity intact, but its CLI really is
            # writing somewhere else now, so our view of it is no longer true:
            # fail closed the same way an unfollowable rollover does.
            record.observation_stale_since = time.time()
            session.observation_stale_reason = "conversation_owned_elsewhere"
            record.observation_diagnostic = (
                f"the CLI moved to conversation {native_id}, which live session "
                f"{owner.record.id} owns; refusing to follow it"
            )
            session.state_transitions.append(
                {
                    "ts": time.time(),
                    "kind": "observation_liveness_lost",
                    "reason": "rollover_claimed_by_live_sibling",
                    "native_session_id": native_id,
                }
            )
            log.warning(
                "session %s tried to roll onto conversation %s owned by live session %s",
                record.id,
                native_id,
                owner.record.id,
            )
            await self.events.emit(
                "conversation_rollover_refused",
                session_id=record.id,
                source="daemon",
                backend=backend,
                native_session_id=native_id,
                owner_session_id=owner.record.id,
                reason="claimed_by_live_sibling",
            )
            session.publish_update()
            return False
        await self._await_registration(session)
        previous_run_id = record.agent_run_id
        previous_native_id = record.native_session_id
        # Close the outgoing run against its own final numbers, before any reset.
        await self.history.update_agent_summary(record)
        await self.history.agent_run_ended(record, reason)
        # Spooled hook events and the retired conversation both belong to the run
        # that just ended; replaying either into the successor is cross-attribution.
        self.discard_hook_spool(record.id)
        if previous_native_id:
            session.ignored_detection_runs.add((backend, previous_native_id))
        record.agent_run_id = str(uuid.uuid4())
        record.agent_run_started_at = time.time()
        record.agent_run_seq += 1
        record.native_session_id = native_id
        # The lifecycle anchor is what Branch forks from and what identity
        # reconciliation heals back to, so a harness whose CLI reports its own
        # rollovers only moves the anchor on a confirmed one. A heuristic transcript
        # switch is the daemon's guess, and letting it rewrite the anchor is how a
        # single wrong guess became permanent, unrepairable cross-attribution.
        # A harness that reports no rollover (Codex) has nothing stronger to wait
        # for: the heuristic is its only signal, and the anchor doubles as its
        # demotion token, so there the guess must move it.
        if confirmed or not descriptor(backend).reports_conversation_rollover:
            session.agent_lifecycle_id = native_id
        session.transcript_path = transcript
        # Transcript liveness evidence belongs to the file it was observed on.
        session.transcript_growth_ts = 0.0
        session.transcript_record_ts = 0.0
        # The retired conversation's prompts must not title the new one.
        session.first_user_prompt = None
        session.last_user_prompt = None
        record.observation_stale_since = None
        record.observation_diagnostic = None
        session.observation_stale_reason = None
        record.tokens_in = 0
        record.tokens_out = 0
        record.tokens_cache_read = 0
        record.tokens_cache_write = 0
        record.cost_usd = 0.0
        record.context_window = 0
        record.context_pct = 0.0
        record.context_peak_pct = 0.0
        record.compaction_count = 0
        record.last_compaction_at = None
        record.compaction_capability = None
        record.compaction_confidence = None
        record.model = None
        record.measurement_source = None
        # The next hook refills the permission mode within the turn and the next
        # status report refills the rest; what must not survive is the retired
        # conversation's effort and limits standing in for the new one's.
        record.harness_status = HarnessStatus()
        record.parser_status = "waiting"
        record.parser_diagnostic = None
        record.parser_events_seen = 0
        record.parser_unknown_events = 0
        record.parser_unknown_signatures = {}
        record.parser_schema_version = None
        reset_session_observation_state(session, f"conversation_rolled:{source}")
        clear_all_standing_activity(session, evidence=f"conversation_rolled:{source}")
        revoke_approval_policy(session, evidence=f"conversation_rolled:{source}")
        session.observation_replay = False
        session.agent_promoted_at = time.time()
        session.state_source_priority = -1
        session.transition(
            "starting", None, source="daemon", evidence=f"conversation_rolled:{source}", force=True
        )
        await self.history.session_promoted(record, str(transcript) if transcript else "")
        session.publish_update()
        await self.events.emit(
            "agent_conversation_rolled",
            session_id=record.id,
            source="daemon",
            backend=backend,
            reason=reason,
            trigger=source,
            previous_agent_run_id=previous_run_id,
            agent_run_id=record.agent_run_id,
            previous_native_session_id=previous_native_id,
            native_session_id=native_id,
            agent_run_seq=record.agent_run_seq,
        )
        return True

    async def roll_agent_conversation(
        self,
        sid: str,
        *,
        native_id: str,
        reason: str,
        source: str,
        transcript: Path | None = None,
    ) -> bool:
        """Public rollover entry point for callers outside the observer.

        Never call this *from* the observer task: it stops and restarts
        observation, which would cancel the caller. The observer applies the
        rollover in place instead and keeps following.
        """
        session = self.sessions.get(sid)
        if session is None:
            return False
        record = session.record
        if not reports_lifecycle_hooks(record.backend):
            return False
        adapter = self.adapters.get(record.backend)
        if transcript is None and adapter is not None:
            transcript = adapter.transcript_path(native_id, Path(record.run_cwd or record.cwd))
        # Stop first: an in-flight observer would otherwise re-bind the retired
        # conversation id from the file it is still tailing.
        await self._stop_observer(session)
        rolled = await self._apply_conversation_rollover(
            session,
            native_id=native_id,
            transcript=transcript,
            reason=reason,
            source=source,
        )
        self._start_observer(session, transcript if rolled else session.transcript_path)
        return rolled

    async def _observe(
        self, session: Session, transcript: Path | None, stop_event: asyncio.Event
    ) -> None:
        from .observation import observe_transcript

        adapter = session.adapter
        path = transcript
        provisional = False
        if path is None or not await asyncio.to_thread(path.exists):
            found = await self._await_owned_transcript(session, stop_event)
            path, provisional = found if found else (None, False)
        backoff = OBSERVER_RESTART_BACKOFF_MIN_SECONDS
        while path and not stop_event.is_set():
            self._aim_observer(session, path)
            session.transcript_provisional = provisional
            # Off the loop: an adapter answers this from the file's own first record.
            native_id = await asyncio.to_thread(adapter.transcript_native_id, path)
            if native_id and native_id != session.record.native_session_id and not provisional:
                # A harness that mints its own id binds a placeholder until the
                # transcript names the real conversation, so re-deriving from the
                # file is correct there. Where mux dictated the id
                # (`assigns_conversation_id`), the record identity is authoritative
                # and every path handed to the observer was derived from it — a
                # mismatched stem means the path is wrong, and rekeying the record to
                # match it is exactly the cross-attribution this design forbids.
                #
                # A provisional follow never reaches here: the whole point is that
                # the file was chosen by elimination, so its id is precisely what
                # has not been established. Identity waits for the hook.
                if assigns_conversation_id(session.record.backend):
                    log.warning(
                        "observer for session %s handed transcript %s that does not "
                        "match its conversation %s; keeping the record identity",
                        session.record.id,
                        path.name,
                        session.record.native_session_id,
                    )
                else:
                    session.record.native_session_id = native_id
            await self._await_registration(session)
            if provisional:
                # The history row is keyed by conversation and carries the
                # transcript path: writing it now would file a possibly-foreign
                # conversation under this pane, which is the cross-attribution
                # this whole path is designed to avoid. `promote_provisional_
                # transcript` writes it if and when the hook confirms the file.
                await self.events.emit(
                    "transcript_provisionally_bound",
                    session_id=session.record.id,
                    source="daemon",
                    scope="root",
                    backend=session.record.backend,
                    transcript_path=str(path),
                )
            else:
                await self.history.session_promoted(session.record, str(path))
            observe_task = asyncio.create_task(
                observe_transcript(session, path, self.events, stop_event),
                name=f"observe-tail-{session.record.id}",
            )
            try:
                switch = await self._watch_transcript_switch(
                    session, path, stop_event, observe_task
                )
            finally:
                if not observe_task.done():
                    observe_task.cancel()
                await asyncio.gather(observe_task, return_exceptions=True)
            if switch is not None:
                process_proven = session.observation_state.pop("process_transcript_switch", False)
                switched_native = await asyncio.to_thread(adapter.transcript_native_id, switch)
                if process_proven and provisional:
                    # The old file was only a guess, so there is no owned run to
                    # retire. Bind and replay the proven file in this same run.
                    provisional = False
                    session.record.native_session_id = (
                        switched_native or session.record.native_session_id
                    )
                # Following a different transcript is not a file-path detail: the
                # CLI is on another conversation, so the agent run ends here and a
                # new one begins. Applied in place rather than through
                # roll_agent_conversation, which would cancel this very task.
                #
                # Unless the file being left was never ours to begin with. A
                # rollover retires a conversation — it rekeys identity, closes the
                # history row, and mints a new agent run — and none of that is
                # meaningful for a guess. Re-aim the guess instead and stay
                # provisional; the hook still decides what this session really is.
                # A file naming the conversation this session already owns is a
                # *relocation*, not a rollover. Rolling would rekey identity,
                # close the history row, and mint a new agent run for a
                # conversation that never ended - the annotation-and-identity
                # damage of a `/clear` applied to a session that only changed
                # directory.
                if (
                    switched_native
                    and not provisional
                    and switched_native != session.record.native_session_id
                ):
                    await self._apply_conversation_rollover(
                        session,
                        native_id=switched_native,
                        transcript=switch,
                        reason="conversation_rolled",
                        source="process" if process_proven else "transcript_switch",
                        confirmed=bool(process_proven),
                    )
                path = switch
                backoff = OBSERVER_RESTART_BACKOFF_MIN_SECONDS
                continue
            if stop_event.is_set():
                break
            # _watch_transcript_switch returned without a new file and the tail task
            # is finished. observe_transcript only ends by raising (its loop runs
            # until stop_event); a bare return means nothing is left to follow. A
            # raised exception must not silently end observation — that is exactly
            # what freezes a session as "working". Log it, record the fault, back
            # off, and re-tail the same file so a later terminal record is still seen.
            fault = None if observe_task.cancelled() else observe_task.exception()
            if fault is None:
                break
            log.exception(
                "transcript observer for session %s crashed; restarting",
                session.record.id,
                exc_info=fault,
            )
            session.note_observer_fault(repr(fault), path)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=backoff)
            except TimeoutError:
                pass
            backoff = min(backoff * 2, OBSERVER_RESTART_BACKOFF_MAX_SECONDS)

    async def _watch_transcript_switch(
        self,
        session: Session,
        current: Path,
        stop_event: asyncio.Event,
        observe_task: asyncio.Task[Any],
    ) -> Path | None:
        """Follow the agent when it moves to another native conversation.

        In-CLI resume/new-conversation switches the CLI to a different transcript
        file without any daemon-visible lifecycle signal. When the observed file
        goes quiet and another transcript for the same run cwd is being actively
        written (and is not owned by another live session), observation moves.

        Backends whose CLI reports conversation replacement itself (Claude's
        SessionStart ingress) never take the heuristic path: their rollovers
        arrive through `roll_agent_conversation`, and guessing from mtimes is the
        one mechanism that can latch onto a sibling's conversation in a shared
        cwd. For them this watcher only keeps staleness detection alive.

        Nothing here touches the filesystem on the event loop. One "last written"
        reading is taken per tick (the tailer's own stat when it is current, else
        one stat in a worker) and handed to every rule below, and the searches
        that do read files run in workers - and only when the pane has given its
        CLI something that could have moved the conversation (`_switch_evidence_at`).
        """
        heuristic = not getattr(session.adapter, "reports_conversation_rollover", False)
        while not stop_event.is_set() and not observe_task.done():
            await self._await_switch_tick(session, stop_event)
            if stop_event.is_set() or observe_task.done():
                break
            if not has_observable_transcript(session.record.backend):
                break
            with background.account(SWITCH_WATCH_COST):
                last_write = await self._transcript_last_write(session, current)
                # An exact OS ownership proof precedes filesystem heuristics. Include
                # the same path to upgrade a provisional binding without waiting for
                # a first-turn completion hook.
                if (
                    session.transcript_provisional
                    or time.time() - (last_write or 0) >= TRANSCRIPT_SWITCH_QUIET_SECONDS
                ):
                    proven = await self._process_owned_transcript(session, current, last_write)
                    if proven is not None and (proven != current or session.transcript_provisional):
                        session.observation_state["process_transcript_switch"] = True
                        return proven
                # The CLI's own word first. A hook names the file it is writing, which
                # settles in one comparison what the readings below have to infer from
                # a cwd the poller happened to catch and a path the daemon recomputes.
                reported = await self._consume_staged_relocation(session, current)
                if reported is not None:
                    await self.events.emit(
                        "transcript_relocated",
                        session_id=session.record.id,
                        source="hook",
                        backend=session.record.backend,
                        previous=str(current),
                        path=str(reported),
                    )
                    log.info(
                        "session %s transcript relocated to %s (reported by the CLI)",
                        session.record.id,
                        reported,
                    )
                    return reported
                pending_resolver = getattr(session.adapter, "pending_transcript_path", None)
                # Only an adapter with a side channel can answer anything but None, and
                # asking the rest cost a worker hop per session every tick for nothing.
                # An adapter that does not say is asked.
                if not getattr(session.adapter, "announces_pending_transcript", True):
                    pending_resolver = None
                try:
                    # In a worker: omp answers this from a breadcrumb file on disk.
                    pending = (
                        await asyncio.to_thread(pending_resolver, session.record.id, current)
                        if callable(pending_resolver)
                        else None
                    )
                except (OSError, ValueError):
                    pending = None
                if isinstance(pending, Path):
                    await self.events.emit(
                        "transcript_retargeted",
                        session_id=session.record.id,
                        source="breadcrumb",
                        backend=session.record.backend,
                        previous=str(current),
                        path=str(pending),
                    )
                    return pending
                # Only a followed file that is gone can have been relocated, and the
                # reading above already says whether it is: a live file costs nothing.
                relocated = None
                if last_write is None:
                    await self._prime_claim_keys(session, (current,))
                    relocated = await asyncio.to_thread(
                        self._relocated_transcript_candidate, session, current
                    )
                if relocated is not None:
                    await self.events.emit(
                        "transcript_relocated",
                        session_id=session.record.id,
                        source="daemon",
                        backend=session.record.backend,
                        previous=str(current),
                        path=str(relocated),
                    )
                    return relocated
                candidate = None
                if heuristic:
                    if self._switch_search_armed(session, last_write):
                        self._count_observation_cost("heuristic_searches")
                        candidate = await self._transcript_switch_candidate(
                            session, current, known_last_write=last_write
                        )
                    else:
                        self._count_observation_cost("heuristic_searches_skipped")
                if candidate is not None:
                    await self.events.emit(
                        "transcript_retargeted",
                        session_id=session.record.id,
                        source="daemon",
                        backend=session.record.backend,
                        previous=str(current),
                        path=str(candidate),
                    )
                    return candidate
                await self._note_transcript_staleness(session, current, known_last_write=last_write)
        return None

    @staticmethod
    def _switch_search_armed(session: Session, last_write: float | None) -> bool:
        """Whether the heuristic directory search has anything to look for.

        A replacement conversation appears within seconds of the line or turn that
        made it, so the search runs only while such evidence is newer than the
        followed file's last write and younger than `SWITCH_EVIDENCE_WINDOW_SECONDS`
        - and always for a provisional binding, which is a guess being refined. An
        idle pane therefore walks no directory and reads no header at all, where
        every idle Codex pane used to walk the whole rollout tree every 2 s.
        """
        if getattr(session, "transcript_provisional", False):
            return True
        evidence = _switch_evidence_at(session, last_write)
        return evidence > 0 and time.time() - evidence <= SWITCH_EVIDENCE_WINDOW_SECONDS

    async def _consume_staged_relocation(self, session: Session, current: Path) -> Path | None:
        """`_staged_transcript_relocation` with its file checks off the loop.

        The signal and the staged path are consumed here on the loop (the event is
        an asyncio object and the hand-off ordering is what keeps a report from
        being dropped); only the validation, which stats and resolves, moves.
        """
        session.transcript_relocation_signal.clear()
        staged = session.pending_transcript_path
        if staged is None:
            return None
        session.pending_transcript_path = None
        if getattr(session, "transcript_provisional", False):
            return None
        await self._prime_claim_keys(session, (staged, current))
        return await asyncio.to_thread(self._validate_staged_relocation, session, staged, current)

    @staticmethod
    async def _await_switch_tick(session: Session, stop_event: asyncio.Event) -> None:
        """Sleep one watch tick, waking early when a hook names a new transcript.

        The poll interval is sized for the filesystem readings below, which have
        nothing better to do than look again. A hook is not a reading: the CLI has
        already told us where it is writing, and every tick spent sleeping on that
        is a tick the session spends showing a conversation it has left.
        """
        waiters = [
            asyncio.ensure_future(stop_event.wait()),
            asyncio.ensure_future(session.transcript_relocation_signal.wait()),
        ]
        try:
            await asyncio.wait(
                waiters,
                timeout=TRANSCRIPT_SWITCH_POLL_SECONDS,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for waiter in waiters:
                waiter.cancel()
            await asyncio.gather(*waiters, return_exceptions=True)

    def _staged_transcript_relocation(self, session: Session, current: Path) -> Path | None:
        """The transcript path a hook reported for this session's own conversation.

        Staged by `note_hook_transcript_path` on the ingress task and consumed here,
        because re-aiming observation means stopping and restarting the tail task and
        the hook handler must never do that: Claude blocks on the POST.

        Cleared before it is read, never after. A hook landing in the gap then leaves
        the signal set and costs one spurious tick, where the other order would drop
        the report entirely and leave the session following a dead file.
        """
        session.transcript_relocation_signal.clear()
        staged = session.pending_transcript_path
        if staged is None:
            return None
        session.pending_transcript_path = None
        if getattr(session, "transcript_provisional", False):
            # A provisional follow has not established which conversation this is,
            # so there is no identity for a reported path to match against.
            return None
        return self._validate_staged_relocation(session, staged, current)

    def _validate_staged_relocation(
        self, session: Session, staged: Path, current: Path
    ) -> Path | None:
        """Whether a hook-reported path is this conversation's live file. Reads disk."""
        if self._path_key(staged) == self._path_key(current) or not staged.is_file():
            return None
        native_id = session.record.native_session_id
        if not native_id or session.adapter.transcript_native_id(staged) != native_id:
            return None
        _claimed_ids, claimed_paths = self._live_transcript_claims(session)
        if self._path_key(staged) in claimed_paths:
            return None
        return staged

    def note_hook_transcript_path(self, session: Session, payload: dict[str, Any]) -> None:
        """Stage the transcript file the CLI itself says it is writing.

        Every Claude hook payload carries `transcript_path`, and until now the daemon
        read it only when the payload also reported a *new conversation id* — so the
        one case it could not see was the file moving while the conversation stayed
        the same. That is precisely what entering a native worktree does, and the
        result was a session that went silently unobserved for the rest of its life:
        no reader tab, frozen tokens, no titles, and a history row pointing at a path
        that no longer existed.

        The evidence is strong enough to act on without corroboration. The POST is
        loopback-only and authenticated with this session's own hook secret; the
        caller has already established that the payload speaks for *this* session's
        conversation (`foreign_conversation_hook_id`); and the reported file must
        still be the one named after that conversation id, which mux dictated at
        spawn. A nested child CLI inherits the hook wiring but not the id, so it
        cannot point this session anywhere.

        Explicitly not a rollover. The conversation did not end - it changed address.
        Rolling would rekey identity, close the history row, and mint a new agent run
        for a session that only changed directory.
        """
        record = session.record
        if not reports_lifecycle_hooks(record.backend) or session.stopping:
            return
        if not descriptor(record.backend).reports_transcript_path:
            return
        if not getattr(session.adapter, "resolves_transcript_by_cwd", False):
            # A backend that addresses conversations by id never moves a file, so a
            # differing path here would be a report about some other conversation.
            return
        raw = str(payload.get("transcript_path") or "").strip()
        if not raw or not record.native_session_id:
            return
        current = session.transcript_path
        # Textual normcase first and `_path_key` only on a genuine difference: this
        # runs on every hook of every turn, and `_path_key` resolves the path, which
        # is filesystem I/O for a question that is almost always "no, same file".
        if current is not None and os.path.normcase(raw) == os.path.normcase(str(current)):
            return
        reported = Path(raw)
        if session.adapter.transcript_native_id(reported) != record.native_session_id:
            return
        # This runs on the hook ingress task, so the comparison takes only what is
        # already resolved. A spelling never seen before is staged and the switch
        # watcher, which rechecks identity in a worker, discards it if it turns out
        # to be the followed file after all.
        if current is not None:
            reported_key = cached_resolution(reported)
            current_key = cached_resolution(current)
            if (
                reported_key is not None
                and current_key is not None
                and reported_key.casefold() == current_key.casefold()
            ):
                return
        session.pending_transcript_path = reported
        session.transcript_relocation_signal.set()

    def _relocated_transcript_candidate(self, session: Session, current: Path) -> Path | None:
        """The same conversation's file after the CLI's cwd moved it.

        Claude derives a transcript's directory from the CLI's working directory,
        so entering a native worktree *moves the file*: the path resolved at
        spawn stops existing and a file with the same name appears under the new
        directory's slug. Nothing in the daemon is told. Measured live
        2026-08-06 on a session that entered `.claude/worktrees/<name>`: the
        observer sat on a path that no longer existed, `parser_status` stayed
        frozen at `ready` from its last successful read, and because
        `_transcript_authoritative` reads that field it kept suppressing the hook
        tier as redundant. The result was a session latched `idle` for four
        minutes while its own screen showed the working spinner, its cli-state
        file read `busy`, and root turn hooks kept arriving 8 s apart - every
        layer that could have spoken was either blind or being dropped.

        This is emphatically **not** the mtime heuristic in
        `_transcript_switch_candidate`, and needs none of its ownership
        analysis. That one guesses *which* conversation a session moved to and
        can latch onto a sibling's; this one re-finds a file named by the
        conversation id the session already owns. Both halves are proven, not
        inferred: the followed path is gone, and the candidate's stem is this
        session's own `native_session_id`.

        Requires an adapter that derives a path from (native id, cwd) - Claude.
        Codex mints rollout filenames the daemon cannot reconstruct, so it falls
        through to the staleness net instead.
        """
        record = session.record
        native_id = record.native_session_id
        if not native_id or getattr(session, "transcript_provisional", False):
            return None
        if current.exists():
            # A live file is never relocated out from under us; only the CLI
            # moving its own conversation makes the followed path disappear.
            return None
        cli_state = getattr(session, "cli_state", None)
        cwd = str(cli_state.get("cwd") or "") if isinstance(cli_state, dict) else ""
        if not cwd or self._path_key(cwd) == self._path_key(record.run_cwd or record.cwd):
            return None
        resolver = getattr(session.adapter, "transcript_path", None)
        if resolver is None:
            return None
        try:
            candidate = cast("Path", resolver(native_id, Path(cwd)))
        except (OSError, ValueError):
            return None
        if candidate == current or not candidate.exists():
            return None
        if session.adapter.transcript_native_id(candidate) != native_id:
            return None
        return candidate

    @staticmethod
    def _aim_observer(session: Session, path: Path) -> None:
        """Point the session at `path`, discarding growth evidence if it moved.

        Transcript growth and record timestamps describe one file, so re-aiming
        has to invalidate them. Re-tailing the *same* file after an observer fault must not: the
        observer loop runs this on every restart, and clearing there would drop the
        session back onto the filesystem timestamp this evidence exists to replace
        — silently, and for as long as the agent then stayed quiet.
        """
        if session.transcript_path != path:
            session.transcript_growth_ts = 0.0
            session.transcript_record_ts = 0.0
            session.transcript_stat = None
        session.transcript_path = path

    @staticmethod
    def _transcript_last_write_ts(session: Session, current: Path) -> float | None:
        """When the followed transcript was last written, as well as we can know it.

        `stat().st_mtime` alone is **not** that answer. Windows does not keep a
        live file's last-write time current: measured 2026-08-06, every long Codex
        rollout on this machine reported an mtime frozen at the file's creation
        while its content ran hours ahead, and every Win32 timestamp API agreed, so
        there is no better call to substitute. Trusting it made
        `_note_transcript_staleness` fire on healthy Codex sessions roughly 90 s
        into their life and then keep flapping — which hard-blocks delivery on
        `transcript_stale`, so an armed queue message sat unsent at the exact moment
        the agent finished and was ready for it.

        The tailer's own reading is the fix: it polls `st_size` (which stays
        accurate) every 250 ms and stamps `transcript_growth_ts` when bytes appear
        past its attach snapshot. That is a first-hand observation of a write rather
        than the filesystem's opinion about one.

        The newest valid provider record timestamp covers the remaining bind race:
        the observer can attach after a complete first turn is already present, so
        the tailer correctly labels those bytes historical and reports no growth.
        Replaying an old file does not make this value fresh because it retains the
        record's original wall time. All three readings are lower bounds on "this
        file was alive at T", so the later one is the better answer.

        The filesystem reading comes from the tailer's own stat when it is current
        (`Session.transcript_stat`), so for a followed file this takes no syscall;
        only without one does it stat, and the loop-side caller
        (`_transcript_last_write`) does that in a worker.
        """
        reading = _tail_stat_reading(session, current)
        if reading is _NO_TAIL_READING:
            try:
                mtime: float = current.stat().st_mtime
            except OSError:
                return None
        elif reading is None:
            return None
        else:
            mtime = cast(float, reading)
        return max(
            mtime,
            float(getattr(session, "transcript_growth_ts", 0.0)),
            float(getattr(session, "transcript_record_ts", 0.0)),
        )

    async def _transcript_last_write(self, session: Session, current: Path) -> float | None:
        """`_transcript_last_write_ts` without a stat on the event loop.

        Answered in place from the tailer's current reading; otherwise (the tailer is
        draining a large backlog, or has not started) one stat in a worker.
        """
        if _tail_stat_reading(session, current) is not _NO_TAIL_READING:
            return self._transcript_last_write_ts(session, current)
        self._count_observation_cost("watcher_stat_fallbacks")
        return await asyncio.to_thread(self._transcript_last_write_ts, session, current)

    async def _clear_transcript_staleness(self, session: Session, evidence: str) -> None:
        """Retract the staleness claim once the followed file proves itself alive.

        Without this the flag is a one-way door for anything the observer cannot
        parse: `_record_parser_observation` clears it on a *record*, so a file that
        resumes growing without yielding a complete record — or one marked stale by
        a transient — stays blocked for delivery until the session ends.
        """
        record = session.record
        marked = record.observation_stale_since
        if marked is None:
            return
        record.observation_stale_since = None
        record.observation_diagnostic = None
        session.observation_stale_reason = None
        session.state_transitions.append(
            {
                "ts": time.time(),
                "kind": "observation_liveness_restored",
                "reason": evidence,
            }
        )
        log.info(
            "session %s observation no longer stale after %.1fs (%s)",
            record.id,
            max(0.0, time.time() - marked),
            evidence,
        )
        session.publish_update()
        await self.events.emit(
            "observation_stale_cleared",
            session_id=record.id,
            source="daemon",
            backend=record.backend,
            evidence=evidence,
            stale_for_s=round(max(0.0, time.time() - marked), 3),
        )

    async def _note_transcript_staleness(
        self, session: Session, current: Path, *, known_last_write: object = _NO_TAIL_READING
    ) -> None:
        """Fail closed when the conversation moved somewhere we cannot prove.

        A Codex `SessionStart` normally reports `/new`, but hooks may be disabled,
        untrusted, or unavailable. In that fallback path, a `/new` behind a sibling
        that cannot be ruled out leaves the observer tailing a file that will never
        change again. Silence alone is not evidence of that — an idle agent is also quiet.
        The evidence is a hook whose event *must* have written transcript records
        (a prompt submitted, a tool run, a turn stopped) arriving after the file
        went dead: the CLI ran a turn and none of it landed where we are looking.

        `last_turn_hook_ts`, never `last_hook_ts`. The most frequent hook on a quiet
        session is `Notification:idle_prompt`, which fires ~60 s after a turn ends to
        say the agent is waiting — it accompanies no transcript activity by design,
        so counting it flagged every healthy idle agent in the fleet.

        "Last written" is `_transcript_last_write_ts`, never `stat().st_mtime` on
        its own — the filesystem's timestamp for a file a CLI holds open is not
        reliable, and believing it turned this fail-closed guard into a false alarm
        on every healthy long-lived Codex session.

        Marking it stale is what stops the session from reporting a retired
        conversation's status as live: hooks resume driving state
        (`_transcript_authoritative` goes false) and delivery hard-blocks. It is
        cleared by the next record read on any followed transcript, by the followed
        file growing again (below), or by a rollover.

        ``known_last_write`` is the switch watcher's reading for this tick, taken
        off the loop; called without it this takes its own.
        """
        record = session.record
        last_write = (
            self._transcript_last_write_ts(session, current)
            if known_last_write is _NO_TAIL_READING
            else cast("float | None", known_last_write)
        )
        now = time.time()
        if last_write is None:
            # The followed file is unreadable or gone. This used to return -
            # "no reading" was treated as "no evidence" - which made the one
            # guard written for a conversation that moved unreachable in the
            # case where it moved *hardest*: a relocated transcript leaves a
            # path that does not exist, so there is no timestamp to be quiet.
            # The session then kept `parser_status == "ready"` from its last
            # successful read, and that keeps hooks suppressed as redundant to a
            # transcript that can no longer report anything.
            #
            # A vanished file is only *evidence* alongside a turn hook: the CLI
            # ran a turn and none of it landed where we are looking. Without one
            # this is an ordinary startup race (the observer is aimed before the
            # CLI creates the file) and must stay silent.
            if record.observation_stale_since is not None or not session.last_turn_hook_ts:
                return
            if now - session.last_turn_hook_ts > TRANSCRIPT_STALE_SECONDS:
                return
            record.observation_stale_since = now
            session.observation_stale_reason = "transcript_missing"
            record.observation_diagnostic = (
                f"transcript {current.name} is missing while the CLI kept reporting "
                "activity; the conversation may have moved"
            )
            session.state_transitions.append(
                {
                    "ts": now,
                    "kind": "observation_liveness_lost",
                    "reason": "transcript_missing",
                    "transcript_path": str(current),
                }
            )
            log.warning(
                "session %s observation stale: transcript %s missing with a turn hook %.0fs ago",
                record.id,
                current,
                now - session.last_turn_hook_ts,
            )
            session.publish_update()
            await self.events.emit(
                "observation_stale",
                session_id=record.id,
                source="daemon",
                backend=record.backend,
                transcript_path=str(current),
                transcript_last_write=None,
                transcript_mtime=None,
                transcript_growth_ts=float(getattr(session, "transcript_growth_ts", 0.0)),
                last_turn_hook_ts=session.last_turn_hook_ts,
                reason="transcript_missing",
            )
            return
        if record.observation_stale_since is not None:
            # Already blocked. The only thing worth checking is whether the file we
            # gave up on has been written since we did, which retracts the claim.
            # Deliberately *not* the negation of the predicate below: the other two
            # callers that set this flag (a rollover refused because a live sibling
            # owns the conversation, a CLI-reported rollover that could not be
            # adopted) know the CLI is elsewhere, and quiet on the abandoned file is
            # not permission to forget that.
            corroborates_latest_turn = (
                getattr(session, "observation_stale_reason", None)
                in {"transcript_stale", "transcript_missing"}
                and session.last_turn_hook_ts > 0.0
                and session.last_turn_hook_ts <= last_write + TRANSCRIPT_SWITCH_QUIET_SECONDS
            )
            if corroborates_latest_turn:
                await self._clear_transcript_staleness(
                    session, "transcript_record_corroborated_turn"
                )
            elif last_write > record.observation_stale_since:
                await self._clear_transcript_staleness(session, "transcript_written_again")
            return
        stale = (
            now - last_write >= TRANSCRIPT_STALE_SECONDS
            and session.last_turn_hook_ts > last_write + TRANSCRIPT_SWITCH_QUIET_SECONDS
        )
        if not stale:
            return
        record.observation_stale_since = now
        session.observation_stale_reason = "transcript_stale"
        record.observation_diagnostic = (
            f"transcript {current.name} last written "
            f"{int(now - last_write)}s ago while the CLI kept reporting activity; "
            "the conversation may have been replaced"
        )
        session.state_transitions.append(
            {
                "ts": now,
                "kind": "observation_liveness_lost",
                "reason": "transcript_stale",
                "transcript_path": str(current),
            }
        )
        # Warned, not just emitted: this blocks delivery and revokes the
        # transcript's authority, and the 2026-08-06 false-positive incident left
        # nothing in `daemon.log` at all — it took a query against the `events`
        # table to find. Both readings are on the line so the log alone
        # distinguishes a dead file from a filesystem that stopped dating a live one.
        log.warning(
            "session %s observation stale: transcript %s last written %.0fs ago "
            "(mtime %.0fs ago, growth %.0fs ago, record %.0fs ago) with a turn hook %.0fs ago",
            record.id,
            current.name,
            now - last_write,
            now - (_safe_mtime(current) or now),
            now - (getattr(session, "transcript_growth_ts", 0.0) or now),
            now - (getattr(session, "transcript_record_ts", 0.0) or now),
            now - (session.last_turn_hook_ts or now),
        )
        session.publish_update()
        await self.events.emit(
            "observation_stale",
            session_id=record.id,
            source="daemon",
            backend=record.backend,
            transcript_path=str(current),
            transcript_last_write=last_write,
            # Both inputs, so a post-mortem can tell a genuinely dead file from a
            # filesystem that stopped dating a live one.
            transcript_mtime=_safe_mtime(current),
            transcript_growth_ts=float(getattr(session, "transcript_growth_ts", 0.0)),
            transcript_record_ts=float(getattr(session, "transcript_record_ts", 0.0)),
            last_turn_hook_ts=session.last_turn_hook_ts,
        )

    @staticmethod
    def _resolved_cwd(record: SessionRecord) -> Path:
        # Cached (`transcript_scan.resolve_path_cached`): this runs once per live
        # session per `_same_cwd_siblings` call, which the switch watcher makes
        # every two seconds per session, and every stall dump of 2026-09-14 had
        # the loop inside this realpath.
        return Path(resolve_path_cached(record.run_cwd or record.cwd))

    def _same_cwd_siblings(self, session: Session, cwd: Path) -> list[Session]:
        key = Path(resolve_path_cached(cwd))
        return [
            other
            for other in self.sessions.values()
            if other is not session
            and other.record.state not in TERMINAL_STATES
            and self._resolved_cwd(other.record) == key
        ]

    def _pending_agent_launch_sibling(self, session: Session, cwd: Path) -> bool:
        """An unpromoted shell here is about to create a transcript of its own.

        Its shim-less launch has echoed the agent's name but has not been promoted
        yet, so it owns no transcript and no native id — there is nothing to rule
        it out *with*. This session's 2s switch watcher can beat that shell's 0.5s
        detection loop to the claim, stealing the new CLI's conversation and
        permanently rekeying this record. Blocks unconditionally.
        """
        backend = session.record.backend
        return any(
            other.record.backend == "shell" and backend in other.pending_agent_backends
            for other in self._same_cwd_siblings(session, cwd)
        )

    def _unresolved_transcript_sibling(
        self,
        session: Session,
        cwd: Path,
        created: float,
        sibling_writes: Mapping[str, float | None] | None = None,
    ) -> bool:
        """True when a same-backend sibling here cannot be excluded as the writer.

        The blanket "any sibling in this cwd blocks the switch" rule was correct
        but far too broad: in a project with two agents open it suppressed every
        in-CLI conversation change forever, which is how a `/clear` left the
        observer tailing a dead file. The ambiguity it defends against is specific
        — *which* session created this new transcript — and two pieces of evidence
        already on the record settle it per candidate:

        - a sibling whose own transcript was still being written after the
          candidate appeared is demonstrably still on its own conversation, and
        - a sibling whose PTY produced nothing across the candidate's creation
          cannot have produced the candidate (the mirror of the corroboration
          ``_session_could_have_written`` applies to this session).

        Anything else — a quiet sibling that was also talking, or one with no
        transcript bound yet — stays a blocker. Uncertainty keeps the old answer.

        ``sibling_writes`` holds readings the caller already took off the loop,
        keyed by session id (`_sibling_last_writes`); a sibling missing from it is
        read here.
        """
        backend = session.record.backend
        for other in self._same_cwd_siblings(session, cwd):
            if other.record.backend != backend:
                continue
            sibling_path = getattr(other, "transcript_path", None)
            if sibling_path is not None:
                # The sibling's own growth reading counts here for the same reason
                # it does for ours: a frozen mtime would hide the very evidence
                # that clears this sibling of having written the candidate.
                if sibling_writes is not None and other.record.id in sibling_writes:
                    sibling_write = sibling_writes[other.record.id]
                else:
                    sibling_write = self._transcript_last_write_ts(other, sibling_path)
                if sibling_write is not None and sibling_write > created:
                    continue
            last_output = other.record.last_activity_ts
            if last_output and last_output < created - TRANSCRIPT_SWITCH_QUIET_SECONDS:
                continue
            return True
        return False

    async def _transcript_switch_candidate(
        self, session: Session, current: Path, *, known_last_write: object = _NO_TAIL_READING
    ) -> Path | None:
        """The transcript the agent appears to have moved to, by mtime and ownership.

        The directory listing comes through the shared off-loop scan; the
        per-candidate creation-time stats and the siblings' last-write readings
        run in one worker call; and the path keys the sibling rules compare are
        resolved in a worker first (`_prime_claim_keys`). The ownership analysis
        stays on the loop because it reads live session state. ``known_last_write``
        is the switch watcher's reading for this tick; without it this takes its own.
        """
        record = session.record
        now = time.time()
        # "The file we follow has gone quiet" is the precondition for retargeting at
        # all. Read from `stat().st_mtime` alone it was not enforced on Windows,
        # where a live transcript's timestamp can sit frozen at its creation — so
        # this ran its candidate search against an actively-written file, and the
        # only thing standing between that and adopting a sibling's conversation
        # was the ownership evidence below.
        last_write = (
            self._transcript_last_write_ts(session, current)
            if known_last_write is _NO_TAIL_READING
            else cast("float | None", known_last_write)
        )
        if last_write is None:
            last_write = 0.0
        if now - last_write < TRANSCRIPT_SWITCH_QUIET_SECONDS:
            return None
        started = record.agent_run_started_at or record.created_at
        cwd = Path(record.run_cwd or record.cwd)
        await self._prime_claim_keys(session, (cwd,))
        # A shim-less agent launch in a sibling shell is about to create a
        # transcript here and cannot be ruled out by any evidence, so it blocks
        # every candidate. Same-backend siblings are evaluated per candidate below.
        if self._pending_agent_launch_sibling(session, cwd):
            return None
        other_native_ids = {
            other.record.native_session_id
            for other in self.sessions.values()
            if other is not session
        }
        other_paths = {
            str(other.transcript_path)
            for other in self.sessions.values()
            if other is not session and other.transcript_path
        }
        best: tuple[float, Path] | None = None
        try:
            candidates = await self._recent_transcripts(session.adapter, cwd, started)
        except OSError:
            return None
        candidate_last_write = getattr(session.adapter, "transcript_last_write_ts", None)
        if callable(candidate_last_write):

            def fresh_candidates() -> list[tuple[float, Path, str]]:
                fresh: list[tuple[float, Path, str]] = []
                for modified, path, native in candidates:
                    try:
                        fresh.append((candidate_last_write(path, modified), path, native))
                    except OSError:
                        continue
                return fresh

            candidates = await asyncio.to_thread(fresh_candidates)
        plausible: list[tuple[float, Path]] = []
        for modified, path, native_id in candidates:
            if path == current or str(path) in other_paths:
                continue
            if native_id in other_native_ids:
                continue
            if (session.adapter.name, native_id) in session.ignored_detection_runs:
                continue
            if now - modified > TRANSCRIPT_SWITCH_FRESH_SECONDS:
                continue
            plausible.append((modified, path))
        if not plausible:
            return None
        # One worker call for every candidate's creation time, rather than a stat
        # on the loop per candidate (`_session_could_have_written` needs the same
        # reading, so it takes it as an argument instead of stat-ing again), and
        # for the readings the sibling rule compares those times against.
        siblings = [
            (other, other.transcript_path)
            for other in self._same_cwd_siblings(session, cwd)
            if other.record.backend == record.backend and other.transcript_path is not None
        ]

        def read_times() -> tuple[list[float | None], dict[str, float | None]]:
            created = [file_created_at(path) for _, path in plausible]
            writes = {
                other.record.id: self._transcript_last_write_ts(other, path)
                for other, path in siblings
            }
            return created, writes

        created_ats, sibling_writes = await asyncio.to_thread(read_times)
        for (modified, path), created in zip(plausible, created_ats, strict=True):
            if not self._session_could_have_written(session, path, created):
                continue
            if created is None or self._unresolved_transcript_sibling(
                session, cwd, created, sibling_writes
            ):
                continue
            if best is None or modified > best[0]:
                best = (modified, path)
        return best[1] if best else None

    @staticmethod
    def _session_could_have_written(
        session: Session, candidate: Path, created: float | None = None
    ) -> bool:
        """Corroborate that *this* PTY produced the candidate transcript.

        The candidate pool is the backend's shared per-cwd transcript directory,
        which every CLI on the machine writes into — a VS Code Claude extension or
        a one-off terminal `claude` in the same repo lands there too. Without
        corroboration an idle mux session adopts that outsider's conversation,
        rekeys its own native_session_id, rebinds its history row, and renders the
        outsider's status and tokens as its own.

        The corroboration is cheap and hard to fake: if this session's CLI wrote
        the file, this session's PTY produced output while the file was being
        written. An outside CLI leaves our PTY silent.

        `created` is the candidate's creation time when the caller already read
        it; otherwise it is read here.
        """
        if created is None:
            created = file_created_at(candidate)
        if created is None:
            return False
        last_output = session.record.last_activity_ts
        if not last_output:
            return False
        # Output must have continued after the candidate appeared, with a small
        # allowance for the CLI writing its first record before it repaints.
        return last_output >= created - TRANSCRIPT_SWITCH_QUIET_SECONDS

    def _owns_minted_conversation(self, session: Session, native_id: str) -> bool:
        """Evidence that this pane's claim on the conversation is legitimate.

        Only meaningful for a harness that lets mux mint the conversation id
        (`assigns_conversation_id`); a harness whose CLI mints its own has no
        provable anchor to test against, which is why callers gate on that first.

        The evidence: its own mux id (the one injected at spawn), a CLI-confirmed
        lifecycle anchor, or an unrolled resume still sitting on the conversation it
        was spawned to resume. Anything else claiming a contested conversation is
        holding observer output, not identity evidence.
        """
        record = session.record
        return (
            record.id == native_id
            or session.agent_lifecycle_id == native_id
            or (record.agent_run_seq == 0 and record.spawn_native_session_id == native_id)
        )

    def _live_conversation_owner(
        self, session: Session, backend: str, native_id: str
    ) -> Session | None:
        """The live session that legitimately holds `native_id`, if any.

        Used to refuse a rollover onto a conversation somebody else is already on.
        A sibling only counts as the owner when its own claim is supported by
        identity evidence; deferring to a sibling that is itself misattributed
        would freeze the corruption in place instead of letting the sweep heal it.
        """
        for other in self.sessions.values():
            if other is session:
                continue
            record = other.record
            if (
                record.backend != backend
                or record.state in TERMINAL_STATES
                or other.stopping
                or record.native_session_id != native_id
            ):
                continue
            if assigns_conversation_id(backend) and not self._owns_minted_conversation(
                other, native_id
            ):
                continue
            return other
        return None

    async def _reconcile_identity_collisions(self) -> None:
        """Enforce that no two live sessions claim one conversation.

        The observer machinery is designed never to create such a claim, so a
        collision means corrupted state (legacy heuristic switches, or an in-CLI
        resume of a live sibling's conversation). Every group is reported once.

        A member whose harness lets mux mint the conversation id, and whose claim is
        unsupported by identity evidence, is healed back to its own anchor, because
        there the anchor is provable: the conversation named by the pane's own mux
        id, or the last one the CLI itself confirmed over the hook ingress. A harness
        that mints its own id has no such anchor, so its collisions are reported and
        otherwise left alone.
        """
        groups: dict[tuple[str, str], list[Session]] = {}
        for session in tuple(self.sessions.values()):
            record = session.record
            if (
                record.backend in AGENT_BACKENDS
                and record.state not in TERMINAL_STATES
                and not session.stopping
                and record.native_session_id
            ):
                groups.setdefault((record.backend, record.native_session_id), []).append(session)
        collisions = {key: members for key, members in groups.items() if len(members) > 1}
        self._known_identity_collisions &= set(collisions)
        for (backend, native_id), members in collisions.items():
            if (backend, native_id) not in self._known_identity_collisions:
                self._known_identity_collisions.add((backend, native_id))
                log.warning(
                    "identity collision: sessions %s all claim %s conversation %s",
                    ", ".join(sorted(s.record.id for s in members)),
                    backend,
                    native_id,
                )
                await self.events.emit(
                    "identity_collision_detected",
                    source="daemon",
                    backend=backend,
                    native_session_id=native_id,
                    session_ids=sorted(s.record.id for s in members),
                )
            if not assigns_conversation_id(backend):
                continue
            for session in members:
                if not self._owns_minted_conversation(session, native_id):
                    await self._heal_minted_identity(session, native_id)

    async def maybe_heal_from_own_conversation_hook(
        self, session: Session, payload: dict[str, Any]
    ) -> bool:
        """Heal a session whose own spawn conversation speaks while bound elsewhere.

        A harness that lets mux mint the conversation id is spawned carrying the mux
        id, so a hook naming exactly ``record.id`` can only come from the
        conversation this PTY was created to run. If the record is bound to some
        other conversation at that moment, the binding is corruption (a nested child
        CLI rolled the identity away) and the pane's own conversation speaking is the
        strongest possible proof. A harness that mints its own id never satisfies the
        premise, so it is refused up front rather than healed on a coincidence.

        The one legitimate way the spawn conversation retires is an in-CLI
        replacement (`/clear`), and a rollover records exactly that in
        ``ignored_detection_runs``, so a retired conversation's stale hook can
        never un-clear a session. The set is in-memory and dies with the daemon,
        which is correct on both sides: a retired conversation cannot outlive its
        CLI process to speak after a restart, while a corrupted binding adopted
        from the supervisor is healed by the first real hook that arrives.
        """
        record = session.record
        if (
            not assigns_conversation_id(record.backend)
            or record.state in TERMINAL_STATES
            or session.stopping
        ):
            return False
        native_id = str(payload.get("session_id") or payload.get("sessionId") or "")
        if not native_id_matches(record.backend, native_id) or native_id != record.id:
            return False
        disputed = record.native_session_id or ""
        if not disputed or disputed == native_id:
            return False
        if (record.backend, native_id) in session.ignored_detection_runs:
            return False
        await self._heal_minted_identity(session, disputed, trigger="own_conversation_hook")
        return record.native_session_id == native_id

    async def _heal_minted_identity(
        self, session: Session, disputed: str, *, trigger: str = "live_sweep"
    ) -> None:
        """Send a session back to the conversation mux minted for it.

        The disputed conversation provably is not this pane's, so keeping the
        observer on it renders a sibling's status and tokens under this
        session's identity. The heal is the inverse of the corruption: restore
        the strongest available anchor, rebind the observer to that
        conversation's deterministic transcript, and point the history row at
        it. If the anchor is the spawn conversation, the pane's original run
        row is reopened and the run minted for the stolen conversation is
        quarantined; otherwise the current run row is repaired in place and its
        copied messages dropped so the correct file reindexes from the start.
        """
        record = session.record
        anchor_candidates: list[str | None] = [session.agent_lifecycle_id]
        if assigns_conversation_id(record.spawn_backend):
            anchor_candidates.extend([record.spawn_native_session_id, record.id])
        anchor = next(
            (
                candidate
                for candidate in anchor_candidates
                if candidate
                and candidate != disputed
                and native_id_matches(record.backend, candidate)
            ),
            None,
        )
        if anchor is None:
            return
        previous = {
            "backend": record.backend,
            "native_session_id": record.native_session_id,
            "transcript_path": str(session.transcript_path) if session.transcript_path else "",
        }
        await self._stop_observer(session)
        bad_run_id: str | None = None
        if anchor == record.id:
            # An inherited run row belongs to the conversation this pane resumed,
            # not to this pane, so leaving it behind is all that is warranted:
            # quarantining it would delete a conversation's real history over a
            # dispute about which conversation this PTY is on.
            if record.agent_run_id and record.agent_run_id not in {
                record.id,
                record.spawn_agent_run_id,
            }:
                bad_run_id = record.agent_run_id
            record.agent_run_id = record.id
            record.agent_run_started_at = record.created_at
            record.agent_run_seq = 0
        record.native_session_id = anchor
        session.agent_lifecycle_id = anchor
        # Ledgered clear first: _reset_provider_observation empties the record's
        # annotation list silently, which would leave nothing to ledger.
        clear_all_standing_activity(session, evidence="identity_reconciled")
        revoke_approval_policy(session, evidence="identity_reconciled")
        self._reset_provider_observation(record)
        reset_session_observation_state(session, "identity_reconciled")
        session.observation_replay = False
        session.state_source_priority = -1
        session.transcript_path = None
        session.transcript_provisional = False
        apply_state_transition(
            session,
            "starting",
            None,
            source="daemon",
            evidence="identity_reconciled",
            force=True,
        )
        transcript = session.adapter.transcript_path(anchor, Path(record.run_cwd or record.cwd))
        run_id = record.agent_run_id or record.id
        if bad_run_id:
            await self.history.quarantine_misattributed_agent_run(
                bad_run_id, "live_identity_reconciled"
            )
        else:
            await self.history.reset_run_transcript_copy(run_id)
        await self.history.session_promoted(record, str(transcript) if transcript else "")
        await self.history.reopen_agent_run(run_id)
        session.publish_update()
        await self.events.emit(
            "session_identity_reconciled",
            session_id=record.id,
            source="daemon",
            previous=previous,
            backend=record.backend,
            native_session_id=anchor,
            transcript_path=str(transcript) if transcript else None,
            trigger=trigger,
        )
        self._start_observer(session, transcript)

    async def state_watchdog_loop(self) -> None:
        """Safety net for a session left "working"/"awaiting" after its turn ended.

        Runs independently of the observer and hooks. When an agent has been busy
        with no state change and a quiet transcript for the stuck window, it drains
        any spooled hook fallback, then re-derives the true state from the
        transcript tail. It only forces idle when that tail proves the turn is
        over, so a legitimately long tool call (whose tail reads as mid-tool) is
        never cut short.
        """
        while True:
            await asyncio.sleep(STATE_WATCHDOG_POLL_SECONDS)
            # Never let the safety net die silently; the guard also publishes the
            # loop's liveness and fault count to /api/diagnostics/background.
            with background.iteration(STATE_WATCHDOG_LOOP):
                await self._reconcile_identity_collisions()
                now = time.time()
                # File I/O off the loop - including resolving each session's cwd,
                # which `observe` groups by - and counter/ledger application on it.
                cli_states = await asyncio.to_thread(
                    self.cli_state_monitor.poll,
                    [
                        session.record.run_cwd or session.record.cwd
                        for session in tuple(self.sessions.values())
                    ],
                )
                parked_moves = self.cli_state_monitor.observe(
                    cli_states, tuple(self.sessions.values()), now
                )
                for move in parked_moves:
                    await self._follow_parked_conversation(move)
                for session in tuple(self.sessions.values()):
                    await self._watchdog_check_session(session, now)

    async def _follow_parked_conversation(self, move: ParkedMove) -> None:
        """Roll a pane onto the background job its conversation moved into.

        Claude Code 2.1.227 can park a pane's conversation into a job hosted by a
        shared ``claude daemon run`` process ("Your conversation moved to the
        background"). The pane keeps its spawn conversation id and its transcript
        stops growing while every record lands in the job's own conversation, and
        no hook reports the move: the background CLI is not a child of this PTY,
        so it carries neither this pane's hook credentials nor its conversation.
        Without this the pane is observationally dead — measured 2026-08-10, one
        sat displayed idle and nameless for 42 minutes while its job ran.

        Safe to call here and nowhere inside the observer: the rollover stops and
        restarts observation, which would cancel an observer that called it.
        """
        session = self.sessions.get(move.session_id)
        if session is None:
            return
        log.info(
            "session %s following backgrounded conversation %s (job %s, state %s)",
            move.session_id,
            move.native_session_id,
            move.job_id,
            move.job_state or "unknown",
        )
        try:
            rolled = await self.roll_agent_conversation(
                move.session_id,
                native_id=move.native_session_id,
                reason="conversation_backgrounded",
                source="cli_state",
                # The job names the file it writes; deriving it from the pane's
                # cwd instead re-guesses what the CLI already published.
                transcript=Path(move.transcript) if move.transcript else None,
            )
        except Exception:
            log.exception(
                "session %s could not follow backgrounded conversation %s",
                move.session_id,
                move.native_session_id,
            )
            return
        if not rolled:
            log.warning(
                "session %s refused the backgrounded conversation %s from job %s",
                move.session_id,
                move.native_session_id,
                move.job_id,
            )

    async def _watchdog_check_session(self, session: Session, now: float) -> None:
        """Re-derive one session's true state and force idle if its turn is over.

        Force-idles only when the transcript tail *proves* the turn ended, or, as a
        last resort, when the transcript gives no proof of an end ("unknown"/"open")
        yet the PTY shows the idle prompt and nothing has been heard from the session
        for the full window. A screen its CLI is still repainting shows no such thing,
        and a transcript that proves the turn open overrules the screen altogether.
        """
        from .observation import (
            INTERRUPT_PTY_SETTLE_SECONDS,
            _finish_root_turn,
            expire_interrupt_intent,
            transcript_tail_turn_state,
        )

        record = session.record
        if record.state in TERMINAL_STATES:
            # Nothing here can apply to a session with no process. The terminal
            # latch already refuses every transition this would attempt, so the
            # work was only ever wasted - but it stopped being *only* wasted once
            # ended panes started being retained and a crash could restore dozens
            # of cold sessions at boot, each re-reading a buffer that will never
            # change, twice a pass, forever.
            return
        if await SessionManager._check_ssh_boundary_state(self, session, now):
            return
        interrupt_requested_at = record.interrupt_pending_at
        if interrupt_requested_at is not None:
            interrupt_pty = self._pty_tail_explanation(session)
            interrupt_pty_state = cast(PtyTailState, interrupt_pty["outcome"])
            self._note_pty_tail_readings(session, interrupt_pty, now=now)
            interrupt_age = max(0.0, now - interrupt_requested_at)
            if (
                interrupt_age >= INTERRUPT_PTY_SETTLE_SECONDS
                and interrupt_pty_state == "idle"
                and session.observation_state.get("root_turn_active")
            ):
                session.note_watchdog_recovery(
                    "interrupt_confirmed_pty",
                    stalled_seconds=interrupt_age,
                    tail_verdict="interrupt_intent+pty_idle",
                )
                await _finish_root_turn(
                    session,
                    self.events,
                    source="watchdog-pty",
                    outcome="interrupted",
                    force=True,
                    inferred=True,
                    evidence="interrupt_intent+pty_idle",
                )
                return
            expire_interrupt_intent(session, now=now)
        if not has_observable_transcript(record.backend):
            return
        # Annotation TTL sweep runs before any early return below: expiry is
        # time-based and owes nothing to turn state or transcript quiet.
        if expire_standing_activity(session, now=now):
            session.publish_update()
        await self._drain_hook_spool(session)
        # Hook-recency layer reading, before any early return: crossing the
        # staleness threshold (or the first turn hook arriving) is ledgered
        # once per flip, so a post-mortem can say what this layer read at any
        # moment. `last_turn_hook_ts`, never `last_hook_ts` — idle_prompt
        # notifications accompany no transcript activity by design.
        # getattr-guarded for the lightweight watchdog stand-ins in tests.
        last_turn_hook_ts = getattr(session, "last_turn_hook_ts", 0.0)
        if last_turn_hook_ts:
            since_turn_hook = now - last_turn_hook_ts
            note_layer_reading(
                session,
                "hook_recency",
                "stale" if since_turn_hook >= TRANSCRIPT_STALE_SECONDS else "fresh",
                now=now,
                detail={"seconds_since_turn_hook": round(since_turn_hook, 1)},
            )
        else:
            note_layer_reading(session, "hook_recency", "never", now=now)
        if session.observation_replay:
            return
        # The unwitnessed pair runs before the active-state gate below, because it
        # is the only rule here that reads an `idle` session — the state a fresh
        # Codex pane is stranded in for its whole first turn.
        if session_is_unwitnessed(session) and await self._check_unwitnessed_pty_turn(session, now):
            return
        # A harness that reports its own dialogs in-band can be left idle under one
        # (its live edge superseded by a prompt that ran while the dialog stayed
        # up); the report is the CLI's own and current, so re-deliver it.
        block_seconds = terminal_block_observation(session, now)
        if record.state == "idle" and block_seconds is not None:
            block_action = watchdog_decision(
                record.state,
                stalled_seconds=now - session.last_state_change_ts,
                tail_verdict=None,
                pty_state="approval",
                terminal_block_seconds=block_seconds,
            )
            if block_action == "terminal_status_block":
                await apply_watchdog_recovery(
                    session,
                    self.events,
                    block_action,
                    stalled_seconds=block_seconds,
                    tail_verdict=None,
                )
                return
        # Startup dialogs also read idle sessions: a trust/update dialog blocks
        # before any turn has ever run while hook-sourced idle wins the display.
        # Inline rather than a method so the lightweight manager stand-ins in
        # tests exercise this rule through the same call they already make.
        if record.state in {"idle", "awaiting"}:
            dialog_pty_explanation = self._pty_tail_explanation(session)
            dialog_pty_state = cast(PtyTailState, dialog_pty_explanation["outcome"])
            self._note_pty_tail_readings(session, dialog_pty_explanation, now=now)
            no_turn, dialog_seconds = startup_dialog_observation(session, dialog_pty_state, now)
            if no_turn:
                dialog_action = watchdog_decision(
                    record.state,
                    stalled_seconds=now - session.last_state_change_ts,
                    tail_verdict=None,
                    pty_state=dialog_pty_state,
                    awaiting_reason=record.awaiting_reason,
                    startup_no_turn=True,
                    startup_dialog_seconds=dialog_seconds,
                    startup_dialog_raised=bool(
                        session.observation_state.get("startup_dialog_raised")
                    ),
                )
                if dialog_action in {"startup_dialog_block", "startup_dialog_clear"}:
                    await apply_watchdog_recovery(
                        session,
                        self.events,
                        dialog_action,
                        stalled_seconds=dialog_seconds,
                        tail_verdict=None,
                    )
                    return
        else:
            session.startup_dialog_screen_since = None
        if record.state not in {"working", "awaiting"}:
            # Leaving the active states ends any blind window.
            session.classifier_blind_since = None
            session.classifier_blind_counted = False
            return
        stalled = now - session.last_state_change_ts
        pty_explanation = self._pty_tail_explanation(session)
        pty_state = cast(PtyTailState, pty_explanation["outcome"])
        self._note_pty_tail_readings(session, pty_explanation, now=now)
        note_classifier_blindness(session, pty_state, now)
        # An answered permission prompt is resolved from the PTY alone and must
        # be checked before the transcript-quiet gate below: after approval the
        # transcript is usually *busy*, which would skip this pass entirely.
        if (
            watchdog_decision(
                record.state,
                stalled_seconds=stalled,
                tail_verdict=None,
                pty_state=pty_state,
                awaiting_reason=record.awaiting_reason,
            )
            == "resume_working"
        ):
            await apply_watchdog_recovery(
                session,
                self.events,
                "resume_working",
                stalled_seconds=stalled,
                tail_verdict=None,
            )
            return
        if stalled < STATE_WATCHDOG_ENDED_STUCK_SECONDS:
            return
        path = session.transcript_path
        verdict: str | None
        if path is None:
            # No transcript at all (never bound, or bound to a file that has since
            # gone) is exactly the case the PTY backstop is documented to cover:
            # returning here made "wrong/missing transcript still recovers"
            # unreachable, which is also the case with no other recovery path.
            verdict = "unknown"
        else:
            try:
                mtime = path.stat().st_mtime
            except OSError:
                verdict = "unknown"
            else:
                if now - mtime < STATE_WATCHDOG_TRANSCRIPT_QUIET_SECONDS:
                    # The transcript is still moving; the live observer owns it.
                    return
                verdict = await asyncio.to_thread(transcript_tail_turn_state, record.backend, path)
        # Re-derive after the await. `stalled`/`pty_state`/`record.state` were
        # captured before a threaded tail read that can take real time, and an
        # approval raised inside that window would otherwise be judged against
        # pre-approval evidence and instantly resumed to `working` — hiding a
        # prompt the user has not answered, the one outcome this design forbids.
        if record.state not in {"working", "awaiting"}:
            return
        checked_at = time.time()
        stalled = checked_at - session.last_state_change_ts
        silent = session_silence_seconds(session, checked_at)
        pty_explanation = self._pty_tail_explanation(session)
        pty_state = cast(PtyTailState, pty_explanation["outcome"])
        self._note_pty_tail_readings(session, pty_explanation, now=now)
        # PTY ground-truth backstop. The transcript may give no proof the turn
        # ended: "unknown" (schema drift) or "open" (the tail is a tool_use/
        # tool_result, so by the record the model still owes a response). Both
        # happen when the true terminal signal is missing entirely — a Stop hook
        # that never fired, a turn interrupted or crashed before its marker landed,
        # an observer stuck on the wrong sibling transcript. In every such case the
        # CLI sitting at its idle input prompt, with nothing heard from it for the
        # full window, is decisive: the PTY belongs to *this* session (never
        # mis-attributed like a transcript can be).
        #
        # It is not decisive against a transcript that proves the turn open. Some
        # CLIs show their idle footer during a turn, and a model that is thinking or
        # writing a long patch reports nothing on any channel until it is done, so
        # both halves of the backstop are true of a perfectly healthy turn.
        action = watchdog_decision(
            record.state,
            stalled_seconds=stalled,
            silent_seconds=silent,
            tail_verdict=verdict,
            pty_state=pty_state,
            open_turn_proven=open_turn_is_proven(session, verdict),
            awaiting_reason=record.awaiting_reason,
        )
        if action == "none":
            SessionManager._request_blind_repaint(
                self,
                session,
                now=now,
                silent_seconds=silent,
                tail_verdict=verdict,
                pty_explanation=pty_explanation,
            )
            return
        await apply_watchdog_recovery(
            session,
            self.events,
            action,
            stalled_seconds=stalled,
            tail_verdict=verdict,
        )

    def _request_blind_repaint(
        self,
        session: Session,
        *,
        now: float,
        silent_seconds: float,
        tail_verdict: str | None,
        pty_explanation: dict[str, Any],
    ) -> None:
        """Pulse a blind session's width so its CLI restates the whole screen.

        The PTY backstop reads the screen on the *next* pass, so this only starts the
        pulse and returns: the watchdog visits every session in turn, and a gateway
        round trip awaited here would delay all of them. Called as an unbound method
        so the lightweight watchdog stand-ins in tests, which carry no terminal, fall
        straight through the `repaint_current_geometry` guard.
        """
        repaint = getattr(session, "repaint_current_geometry", None)
        if repaint is None:
            return
        if not blind_repaint_due(
            session.record.state,
            backend=session.record.backend,
            silent_seconds=silent_seconds,
            tail_verdict=tail_verdict,
            pty_state=cast(PtyTailState, pty_explanation["outcome"]),
            cli_state_status=pty_explanation.get("cli_state_status"),
            last_repaint_at=session.blind_repaint_at,
            now=now,
        ):
            return
        # Stamped before the pulse runs, so the next pass cannot start a second one
        # while the first is still crossing to the gateway.
        session.blind_repaint_at = now
        counters = session.status_health_counters
        counters["screen_blind_repaints"] = counters.get("screen_blind_repaints", 0) + 1
        self._start_session_task(
            session,
            SessionManager._run_blind_repaint(
                self,
                session,
                silent_seconds=silent_seconds,
                tail_verdict=tail_verdict,
            ),
            name=f"blind-repaint-{session.record.id}",
        )

    async def _run_blind_repaint(
        self,
        session: Session,
        *,
        silent_seconds: float,
        tail_verdict: str | None,
    ) -> None:
        """Run one blind-screen pulse and record what it did, in all three places a
        post-mortem looks: the session's ledger (and so the durable timeline), the
        event log, and `daemon.log`."""
        try:
            applied = await session.repaint_current_geometry()
        except Exception:
            log.exception("blind-screen repaint failed for session %s", session.record.id)
            applied = False
        session.state_transitions.append(
            {
                "ts": time.time(),
                "kind": "screen_repaint_requested",
                "reason": "screen_blind",
                "applied": applied,
                "silent_seconds": round(silent_seconds, 3),
                "tail_verdict": tail_verdict,
            }
        )
        log.info(
            "screen_blind_repaint session=%s applied=%s silent_s=%.0f tail=%s",
            session.record.id,
            applied,
            silent_seconds,
            tail_verdict,
        )
        await self.events.emit(
            "terminal_repaint_requested",
            session_id=session.record.id,
            source="watchdog-pty",
            reason="screen_blind",
            backend=session.record.backend,
            applied=applied,
        )

    async def _check_ssh_boundary_state(self, session: Session, now: float) -> bool:
        """Apply SSH prompt and disconnect evidence before agent-only watchdog gates."""
        explanation = self._pty_tail_explanation(session)
        outcome = cast(PtyTailState, explanation["outcome"])
        if outcome not in {"authentication", "transport_ended"}:
            if session.record.awaiting_reason != "authentication":
                return False
            apply_state_transition(
                session,
                "running" if session.record.backend == "shell" else "idle",
                None,
                source="daemon",
                evidence="ssh_authentication_cleared",
                force=True,
            )
            session.record.remote_transport_state = (
                "connected" if session.record.runtime_boundary == "remote" else None
            )
            session.publish_update()
            await self.events.emit(
                "ssh_authentication_cleared",
                session_id=session.record.id,
                source="watchdog-pty",
                boundary=session.record.runtime_boundary,
            )
            return False

        self._note_pty_tail_readings(session, explanation, now=now)
        if outcome == "authentication":
            if session.record.runtime_boundary != "remote":
                matched = {str(item["id"]) for item in explanation["rules"] if item["matched"]}
                if matched & {
                    "ssh.authentication.host_key",
                    "ssh.authentication.password",
                }:
                    SessionManager._accept_remote_boundary(
                        self, session, "unknown", source="ssh-prompt"
                    )
            session.record.remote_transport_state = "authentication"
            if session.record.awaiting_reason != "authentication":
                apply_state_transition(
                    session,
                    "awaiting",
                    "SSH authentication required",
                    source="watchdog-pty",
                    evidence="ssh_authentication_prompt",
                    awaiting_reason="authentication",
                    force=True,
                )
                session.publish_update()
                log.info("session %s is waiting for SSH authentication", session.record.id)
                await self.events.emit(
                    "ssh_authentication_required",
                    session_id=session.record.id,
                    source="watchdog-pty",
                    boundary=session.record.runtime_boundary,
                )
            return True

        matched = {str(item["id"]) for item in explanation["rules"] if item["matched"]}
        strong_transport_evidence = bool(
            matched
            & {
                "ssh.transport.connection_closed",
                "ssh.transport.client_loop",
            }
        )
        if session.record.runtime_boundary != "remote" and not strong_transport_evidence:
            return False
        if session.record.runtime_boundary != "remote":
            SessionManager._accept_remote_boundary(self, session, "unknown", source="ssh-transport")
        if not session.observation_state.get("ssh_transport_ended"):
            session.observation_state["ssh_transport_ended"] = now
            session.record.remote_transport_state = "ended"
            session.publish_update()
            log.info("session %s observed an ended SSH transport", session.record.id)
            await self.events.emit(
                "ssh_transport_ended",
                session_id=session.record.id,
                source="watchdog-pty",
                boundary=session.record.runtime_boundary,
            )
        return session.record.runtime_boundary == "remote"

    async def _check_unwitnessed_pty_turn(self, session: Session, now: float) -> bool:
        """Drive turn state from the screen while nothing else can. True if applied.

        Only reached for a session `session_is_unwitnessed` accepts, so this can
        neither outrank nor pre-empt a real source: the moment a transcript binds
        (even provisionally) or a single hook lands, the predicate goes false and
        this path stands down for the rest of the session's life. The transition
        itself is filed at PTY priority, so ordered evidence arriving in the same
        turn takes ownership without needing to force.
        """
        record = session.record
        action = watchdog_decision(
            record.state,
            stalled_seconds=now - session.last_state_change_ts,
            tail_verdict=None,
            pty_state=self._pty_tail_state(session),
            awaiting_reason=record.awaiting_reason,
            unwitnessed=True,
            unwitnessed_turn_armed=bool(session.observation_state.get("unwitnessed_turn_armed")),
        )
        if action not in {"begin_pty_turn", "end_pty_turn"}:
            return False
        await apply_watchdog_recovery(
            session,
            self.events,
            action,
            stalled_seconds=now - session.last_state_change_ts,
            tail_verdict=None,
        )
        return True

    def _hook_spool_path(self, session_id: str) -> Path | None:
        # getattr keeps lifecycle paths callable from the partially-constructed
        # managers the unit tests build; a real manager always sets the field.
        spool_dir: Path | None = getattr(self, "hook_spool_dir", None)
        if spool_dir is None:
            return None
        return spool_dir / f"{session_id}.jsonl"

    def discard_hook_spool(self, session_id: str) -> None:
        """Drop any spooled hooks belonging to a run that is over.

        The spool file is keyed by mux session id, which is stable across
        demote/re-promote — so a terminal event left behind by one agent run would
        otherwise replay into the next one and force it idle mid-turn.
        """
        path = self._hook_spool_path(session_id)
        if path is None:
            return
        path.unlink(missing_ok=True)
        _consuming_spool_path(path).unlink(missing_ok=True)

    async def _drain_hook_spool(self, session: Session) -> None:
        """Replay hook events the shim spooled to disk after a failed POST.

        Stop/SessionEnd delivered over a lost HTTP request would otherwise vanish;
        the shim appends them here as a durable fallback that the daemon consumes.

        A spooled event is only replayed when it can still be true: it must be
        newer than the current agent run's start (a leftover from a previous run
        is not evidence about this one) and newer than the current turn's start (a
        Stop from turn N must not close turn N+1).
        """
        path = self._hook_spool_path(session.record.id)
        if path is None:
            return
        from .observation import (
            apply_hook_observation,
            foreign_conversation_hook_id,
            resolve_conversation_rollover,
        )

        record = session.record
        if record.state in TERMINAL_STATES:
            # The process is gone; nothing spooled can be about a live turn, and
            # replaying a SessionEnd here used to resurrect the session to idle.
            self.discard_hook_spool(record.id)
            return
        try:
            stat = await asyncio.to_thread(path.stat)
        except OSError:
            return
        if not stat.st_size or record.state in TERMINAL_STATES:
            return
        # Only consume when the shim is not mid-append, so a partial line is never
        # parsed and a concurrent write is not truncated away.
        if time.time() - stat.st_mtime < 1.0:
            return
        # Consume by rename: a shim append landing after this snapshot goes to a
        # fresh file instead of being truncated away by the rewrite that used to
        # follow the read.
        consuming = _consuming_spool_path(path)
        try:
            if consuming.exists():
                # A previous drain died mid-replay: fold the live spool onto the
                # leftover so nothing is lost, then consume the combined file.
                consuming.write_bytes(consuming.read_bytes() + path.read_bytes())
                path.unlink(missing_ok=True)
            else:
                # On Windows this fails outright while the shim holds the file
                # open, which is the desired outcome: retry on the next pass
                # rather than truncate an append away.
                path.replace(consuming)
            data = consuming.read_bytes()
        except OSError:
            return
        consumed = data.rfind(b"\n") + 1
        remainder = data[consumed:]
        try:
            if remainder:
                # A trailing partial line goes back to the live spool so the
                # shim's completion of it is not orphaned.
                tail = path.read_bytes() if path.exists() else b""
                path.write_bytes(remainder + tail)
            consuming.unlink(missing_ok=True)
        except OSError:
            pass
        if not consumed:
            return
        log.info("hook_spool_consumed session_id=%s bytes=%d", record.id, consumed)
        floor = self._hook_spool_floor(session)
        for line in data[:consumed].split(b"\n"):
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line.decode("utf-8", "replace"))
            except json.JSONDecodeError:
                continue
            if not isinstance(item, dict):
                continue
            event_type = str(item.get("event") or item.get("type") or "")
            payload = item.get("payload")
            if not event_type or not isinstance(payload, dict):
                continue
            raw_spooled_at = item.get("spooled_at")
            spooled_at = float(raw_spooled_at) if isinstance(raw_spooled_at, int | float) else None
            if spooled_at is not None and spooled_at < floor:
                session.state_transitions.append(
                    {
                        "ts": time.time(),
                        "kind": "hook_spool_discarded",
                        "event": event_type,
                        "spooled_at": spooled_at,
                        "floor": floor,
                    }
                )
                continue
            # Same identity discipline as the live ingress: the pane's own spawn
            # conversation heals a stolen binding, and a foreign conversation's
            # spooled event neither refreshes liveness nor drives state (the
            # observation layer ledgers and drops it).
            decision = await resolve_conversation_rollover(
                session, event_type, payload, self.events
            )
            if decision.refused is not None:
                await self.events.emit(
                    "conversation_rollover_refused",
                    session_id=record.id,
                    source="hook-spool",
                    backend=record.backend,
                    native_session_id=decision.refused,
                    reason=decision.refusal_reason,
                )
                continue
            if decision.roll_to is not None:
                reported = payload.get("transcript_path")
                try:
                    await self.roll_agent_conversation(
                        record.id,
                        native_id=decision.roll_to,
                        reason="conversation_rolled",
                        source="hook-spool",
                        transcript=Path(reported)
                        if isinstance(reported, str) and reported
                        else None,
                    )
                except Exception:
                    log.exception("spooled conversation rollover failed for session %s", record.id)
                    record.observation_stale_since = time.time()
                    record.observation_diagnostic = (
                        "the CLI reported a new conversation that could not be adopted"
                    )
                    session.observation_stale_reason = "rollover_adoption_failed"
                    session.publish_update()
                    continue
            await self.maybe_heal_from_own_conversation_hook(session, payload)
            if foreign_conversation_hook_id(session, payload) is None:
                session.last_hook_ts = time.time()
                session.state_transitions.append(
                    {"ts": time.time(), "kind": "hook_spool_replay", "event": event_type}
                )
            try:
                await apply_hook_observation(session, event_type, payload, self.events)
            except Exception:
                log.exception("failed to replay spooled hook %s", event_type)

    @staticmethod
    def _hook_spool_floor(session: Session) -> float:
        """Oldest spool timestamp that can still describe the session's live turn."""
        record = session.record
        floor = float(record.agent_run_started_at or record.created_at)
        observation_state = getattr(session, "observation_state", None)
        if isinstance(observation_state, dict):
            turn_started = observation_state.get("turn_started_at")
            if isinstance(turn_started, int | float):
                floor = max(floor, float(turn_started))
        return floor

    @staticmethod
    def _pty_tail_explanation(session: Session) -> dict[str, Any]:
        """Explain the raw screen and effective CLI-corroborated PTY state.

        Through the process-wide `SCREEN_VERDICTS`, whose key is the screen's exact
        content plus every arbitration input, so a hit is the answer a recompute
        would give. The per-session cache this replaced served only the watchdog;
        the readiness watcher, the fleet rows and the queue summary classified the
        same bytes again on their own schedules. A shallow copy, because callers
        here annotate the result.
        """
        return withhold_idle_while_repainting(
            dict(session_screen_explanation(session, with_osc=True)), session, time.time()
        )

    @staticmethod
    def _note_pty_tail_readings(
        session: Session,
        explanation: dict[str, Any],
        *,
        now: float,
    ) -> None:
        """Ledger raw screen and effective PTY readings independently."""
        note_layer_reading(
            session,
            "pty_tail_screen",
            str(explanation["screen_outcome"]),
            now=now,
        )
        note_layer_reading(
            session,
            "pty_tail",
            str(explanation["outcome"]),
            now=now,
        )
        note_layer_reading(
            session,
            "pty_tail_arbitration",
            str(explanation["outcome_source"]),
            now=now,
        )

    @staticmethod
    def _pty_tail_state(session: Session) -> PtyTailState:
        """Classify what this session's CLI is showing right now."""
        return cast(
            PtyTailState,
            SessionManager._pty_tail_explanation(session)["outcome"],
        )

    def _pty_appears_idle(self, session: Session) -> bool:
        """Apply the shared idle-prompt heuristic to this session's scrollback tail."""
        return self._pty_tail_state(session) == "idle"

    def _start_session_task(
        self, session: Session, coro: Coroutine[Any, Any, None], name: str
    ) -> asyncio.Task[None]:
        """Own one of a session's long-lived loops the way every sibling site does.

        The discard callback is not bookkeeping garnish: without it `session.tasks`
        only ever grows, and — the failure this exists for — a task nothing else
        holds a reference to is collected while it is still awaiting, which asyncio
        reports as an unowned `Task was destroyed but it is pending!` with no
        session id in it. 48 of those came from `fanout-*` between 2026-08-19 and
        the D3 soak.
        """
        task = asyncio.create_task(coro, name=name)
        session.tasks.add(task)
        task.add_done_callback(session.tasks.discard)
        return task

    async def _drain_session_loops(self, session: Session) -> None:
        """End the fanout and ticker of a session whose PTY is gone.

        Ownership alone does not finish them: the fanout blocks on
        `output_queue.get()`, and the queue is only ever fed again by a PTY that no
        longer exists — so on every end that did not arrive as the queue's own
        end-of-output sentinel (a supervisor that died, an adopted session found
        dead, a hard `stop()` whose sentinel never came) it waits forever, and the
        ERROR appears whenever the `Session` is finally collected.

        The wait comes before the cancel because the sentinel is *ordered behind
        the session's last output*: cancelling immediately would drop the final
        bytes of a pane out of the scrollback and out of the change record it
        feeds. `SESSION_LOOP_DRAIN_SECONDS` is how long that ordering is worth
        waiting for; past it the bytes are not coming.

        Called from `_mark_ended`, which the fanout itself may be running inside —
        hence the `current_task` exclusion, without which a session ending on its
        own sentinel would cancel the very task doing the ending.
        """
        current = asyncio.current_task()
        loops = [
            task
            for task in tuple(session.tasks)
            if task is not current
            and not task.done()
            and task.get_name().startswith(("fanout-", "ticker-"))
        ]
        if not loops:
            return
        _, pending = await asyncio.wait(loops, timeout=SESSION_LOOP_DRAIN_SECONDS)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
            log.info(
                "session_loops_cancelled session=%s tasks=%s grace_s=%g",
                session.record.id,
                ",".join(sorted(task.get_name() for task in pending)),
                SESSION_LOOP_DRAIN_SECONDS,
            )

    def _check_declared_screen(self, session: Session, observed: str | None) -> None:
        """Compare the screen a freshly started CLI chose with the one its descriptor declares.

        Every replay, repaint and scroll rule mux applies to a harness is keyed on
        `HarnessDescriptor.screen`, and a CLI can change renderer under it with no other
        visible symptom: Claude Code 2.1.353 drew on the main screen for three days while
        mux pulsed and replayed it as fullscreen, and the first sign was garbled scrollback.
        Reported, never acted on: the rules stay keyed on the declaration because the live
        reading is not available for every session (an adopted session's switch may have
        left the retained ring), and a rule that changed with the reading would change
        behaviour across a daemon restart.
        """
        backend = session.record.backend
        effective = screen_mismatch(backend, observed)
        declared = HARNESSES[backend].screen if backend in HARNESSES else None
        if effective is None:
            log.info(
                "harness_screen_checked session_id=%s backend=%s declared=%s observed=%s",
                session.record.id,
                backend,
                declared,
                observed or "normal",
            )
            return
        log.warning(
            "harness_screen_mismatch session_id=%s backend=%s declared=%s observed=%s",
            session.record.id,
            backend,
            declared,
            effective,
        )
        self.events.emit_background(
            "harness_screen_mismatch",
            session_id=session.record.id,
            backend=backend,
            declared=declared,
            observed=effective,
        )

    async def _fanout(self, session: Session) -> None:
        # unsupervised-loop-ok: scoped to one session, not the daemon. It ends with
        # its PTY, so it has no place in a registry keyed by singleton loop name.
        while True:
            chunk = await session.pty.output_queue.get()
            if isinstance(chunk, OutputReseed):
                session.reseed_from_supervisor(chunk)
                continue
            if chunk == b"":
                if not session.stopping:
                    await self._mark_ended(session, "process_exit")
                return
            session.record.last_activity_ts = time.time()
            timing_changed = False
            if "first_output" not in session.record.startup_timing_ms:
                first_output_at = getattr(session.pty, "first_output_at", None)
                session.record.startup_timing_ms["first_output"] = round(
                    ((first_output_at or time.perf_counter()) - session.startup_started_at) * 1000,
                    1,
                )
                timing_changed = True
            session.output_window.append((session.record.last_activity_ts, len(chunk)))
            while (
                session.output_window
                and session.record.last_activity_ts - session.output_window[0][0] > 60
            ):
                session.output_window.popleft()
            # The terminal's parsers and ring, reached once: this runs for every chunk
            # of every session, and each read through a Session view is a lookup.
            stream = session.terminal.stream
            stream.screen.feed(chunk)
            stream.bracketed_paste.feed(chunk)
            startup = getattr(session, "cli_startup", None)
            if startup is not None and startup.note(
                stream.bracketed_paste.enabled, at := time.monotonic()
            ):
                log.info(
                    "cli_paste_mode_on session_id=%s backend=%s after_s=%.1f",
                    session.record.id,
                    session.record.backend,
                    at - startup.started_at,
                )
            if startup is not None and startup.screen_check_due(time.monotonic()):
                self._check_declared_screen(session, stream.screen.mode)
            stream.sticky_modes.feed(chunk)
            previous_status = getattr(session.osc_signals, "status", None)
            osc_values = session.osc_signals.feed(chunk)
            shell_prompt_marker = self._note_shell_breakpoints(session, chunk)
            prompt_uris = session.osc7.feed(chunk)
            if prompt_uris and "first_prompt" not in session.record.startup_timing_ms:
                session.record.startup_timing_ms["first_prompt"] = round(
                    (time.perf_counter() - session.startup_started_at) * 1000, 1
                )
                timing_changed = True
            for uri in prompt_uris:
                self._queue_runtime_cwd(session, uri)
            if (prompt_uris or shell_prompt_marker) and session.record.backend in AGENT_BACKENDS:
                self._queue_agent_exit_check(session)
            stream.scrollback.append(chunk)
            stream.publish_output(chunk)
            if osc_values:
                await self._apply_terminal_status(session, previous_status, osc_values)
            if session.record.backend in AGENT_BACKENDS and session.record.state == "starting":
                self._queue_agent_ready_check(session)
            if timing_changed:
                session.publish_update()
            if prompt_uris:
                self._schedule_startup_measurement(session, "first_prompt")

    async def _apply_terminal_status(
        self,
        session: Session,
        previous: TerminalStatus | None,
        values: list[tuple[str, str]],
    ) -> None:
        """Live output only: see `apply_terminal_status`."""
        await apply_terminal_status(session, previous, values, self.events)

    def _note_shell_breakpoints(self, session: Session, chunk: bytes) -> bool:
        """Consume OSC 133 shell-integration markers, whatever this pane is.

        Two consumers, and separating them is the point. `shell_command_finished`
        is attention ranking's breakpoint and belongs only to a shell: an agent
        pane's "finished" is the agent's, not the human's.

        A prompt marker (`A`) under a *promoted* pane is a different fact
        entirely, and the parser used to be skipped there so it was never seen.
        The shell that launched the agent is supposed to be blocked for the
        agent's whole life; a prompt from it means either the CLI exited or
        something in the launch chain unblocked and there are now two readers on
        one pseudoconsole (`console_contention.py`). Returning that lets the
        caller run the same check OSC 7 already triggers, so the pane is covered
        whether the profile carries cwd reporting, breakpoint markers, or both.
        """
        markers = session.osc133.feed(chunk)
        if not markers:
            return False
        if session.record.backend in AGENT_BACKENDS:
            return any(marker == "A" for marker, _ in markers)
        if any(marker == "D" for marker, _ in markers):
            self.events.emit_background(
                "shell_command_finished",
                session_id=session.record.id,
                source="daemon",
                exit_status=session.osc133.last_exit_status,
            )
        return False

    def _queue_agent_ready_check(self, session: Session) -> None:
        """Use settled PTY output only while semantic startup evidence is absent."""

        task = session.agent_ready_task
        if task is not None and not task.done():
            return
        task = asyncio.create_task(
            self._confirm_agent_ready(session), name=f"agent-ready-{session.record.id}"
        )
        session.agent_ready_task = task
        session.tasks.add(task)
        task.add_done_callback(session.tasks.discard)

    async def _confirm_agent_ready(self, session: Session) -> None:
        while not session.stopping and session.record.state == "starting" and session.pty.isalive():
            quiet_for = time.time() - session.record.last_activity_ts
            remaining = AGENT_STARTUP_QUIET_SECONDS - quiet_for
            if remaining > 0:
                await asyncio.sleep(remaining)
                continue
            previous = session.record.state
            if session.transition(
                "idle",
                None,
                source="pty",
                evidence="startup_quiet_fallback",
                inferred=True,
            ):
                await self.events.emit(
                    "state_changed",
                    session_id=session.record.id,
                    source="pty",
                    previous=previous,
                    state="idle",
                    detail=None,
                    # This is the second producer of `state_changed`, and it was
                    # the quieter one: it never stamped `proof`, so an inferred
                    # startup idle reached consumers looking exactly as solid as a
                    # hook-proven turn end. Keep the two payloads in step.
                    idle_reason=None,
                    standing=standing_activity_kinds(session),
                    proof=transition_proof("pty", True),
                    capability="startup_quiet_fallback",
                )
            return

    def _queue_agent_exit_check(self, session: Session) -> None:
        promoted_at = session.agent_promoted_at
        if promoted_at is None or time.time() - promoted_at < AGENT_EXIT_PROMPT_GRACE_SECONDS:
            return
        if session.agent_exit_check_task and not session.agent_exit_check_task.done():
            return
        task = asyncio.create_task(
            self._confirm_agent_exit(session), name=f"agent-exit-{session.record.id}"
        )
        session.agent_exit_check_task = task
        session.tasks.add(task)
        task.add_done_callback(session.tasks.discard)

    async def _confirm_agent_exit(self, session: Session) -> None:
        """Resolve what a shell prompt under a promoted session means.

        The shim posts an authenticated demotion, but agents launched without it
        (profile PATH rewrites, manual launches) would otherwise stay [claude]/
        [codex] forever. The transcript-quiet requirement keeps a still-writing
        agent from being demoted by any stray prompt sequence; the bounded retry
        absorbs exit-time transcript writes.

        **There are three answers, not two.** This loop used to demote or give up,
        and giving up is what it did during the 2026-08-27 incident: the shell had
        the console back while the CLI was still alive and still writing, so every
        attempt saw a busy transcript, the task ended, and mux went on presenting a
        healthy agent pane over a terminal two processes were fighting for. That
        third state is now measured (`console_contention.py`) rather than left as
        the loop's silence, and it is checked *first* — a live CLI plus a shell
        prompt is contention whatever the transcript says.
        """
        for _attempt in range(AGENT_EXIT_CONFIRM_ATTEMPTS):
            await asyncio.sleep(AGENT_EXIT_CHECK_INTERVAL_SECONDS)
            if session.stop_event.is_set() or session.stopping:
                return
            backend = session.record.backend
            if backend not in AGENT_BACKENDS:
                return
            with background.account(AGENT_EXIT_CHECK_COST):
                census = await asyncio.to_thread(
                    probe_console_participants,
                    session.record.pid if session.record.pid > 0 else None,
                    self._agent_process_pid(session),
                )
                verdict = classify_shell_prompt(
                    ConsoleEvidence(
                        backend_is_agent=True,
                        seconds_since_promotion=time.time() - (session.agent_promoted_at or 0.0),
                        agent_pid=census.agent_pid,
                        agent_alive=None if census.error else census.agent_alive,
                        agent_in_pty_tree=None if census.error else census.agent_in_pty_tree,
                        transcript_quiet=self._transcript_is_quiet(session),
                    )
                )
            if verdict.contended:
                await self._note_console_contention(session, census, verdict.reason)
                return
            if verdict.verdict == "agent_gone":
                native_id = session.agent_lifecycle_id or session.record.native_session_id
                await self.demote(session.record.id, backend, native_id)
                return

    @staticmethod
    def _reset_console_identity(session: Session) -> None:
        """Forget which process owned this pane's console, at a run seam.

        Called from both promotion and demotion because both replace the answer.
        A pid is not an identity on Windows — it is recycled aggressively — so
        carrying one across a seam is how a liveness check ends up reporting on
        somebody else's process.
        """
        session.record.agent_process_pid = None
        session.record.console_contention = None
        session.record.agent_launch_pending = []

    @staticmethod
    def _agent_process_pid(session: Session) -> int | None:
        return agent_process_pid(session)

    @staticmethod
    def _transcript_is_quiet(session: Session) -> bool:
        path = session.transcript_path
        if path is None:
            return True
        try:
            return time.time() - path.stat().st_mtime >= AGENT_EXIT_TRANSCRIPT_QUIET_SECONDS
        except OSError:
            return True

    async def _note_console_contention(
        self, session: Session, census: ConsoleCensus, reason: str
    ) -> None:
        """Publish "this pane has two readers" once per stretch of it.

        Never demotes. The run is not over — dropping the agent's identity would
        take its transcript binding, its token accounting, and its queue eligibility
        with it, which is a worse pane than the one the user already has. The
        session keeps its backend and gains a standing report the UI can state and
        an operator can act on.
        """
        report = {
            "reason": reason,
            "since": time.time(),
            "census": census.snapshot(),
        }
        previous = session.record.console_contention
        session.record.console_contention = report
        if previous and previous.get("reason") == reason:
            # Already standing and unchanged. Refreshing the census is worth doing;
            # re-emitting the event on every prompt the shell prints is not.
            return
        log.warning(
            "session %s console contention (%s): agent pid %s alive=%s in_tree=%s root=%s",
            session.record.id,
            reason,
            census.agent_pid,
            census.agent_alive,
            census.agent_in_pty_tree,
            census.root_pid,
        )
        session.publish_update()
        await self.events.emit(
            "agent_console_contended",
            session_id=session.record.id,
            source="daemon",
            backend=session.record.backend,
            reason=reason,
            agent_pid=census.agent_pid,
            root_pid=census.root_pid,
            agent_in_pty_tree=census.agent_in_pty_tree,
            participants=[item.name for item in census.participants],
        )

    async def record_shim_report(self, sid: str, body: dict[str, Any]) -> None:
        """Ingest one `agent_launcher` lifecycle report.

        Everything is durable telemetry; exactly one field changes daemon
        behaviour. ``child_pid`` is the real CLI's process id, and it is what turns
        `_confirm_agent_exit` from a transcript guess into a measurement.
        ``child_outlived_shim`` is the same defect proven from the other side — the
        wrapper stopped waiting while the agent kept the console — and is reported
        as contention immediately rather than waiting for a shell prompt to arrive.
        """
        try:
            session = self.resolve(sid)
        except NotFound:
            return
        kind = str(body.get("kind") or "")
        child_pid = body.get("child_pid")
        if isinstance(child_pid, int) and child_pid > 0:
            session.record.agent_process_pid = child_pid
        await self.events.emit(
            "agent_shim_report",
            session_id=sid,
            source="shim",
            **{
                key: value
                for key, value in body.items()
                # The shim already withholds argument values (`argv_shape`); this
                # is the second boundary, so a future field cannot widen what a
                # report carries without being named here.
                if key
                in {
                    "kind",
                    "backend",
                    "shim_pid",
                    "parent_pid",
                    "child_pid",
                    "executable",
                    "exit_code",
                    "exit_path",
                    "child_outlived_shim",
                    "elapsed_ms",
                    "boot_ms",
                    "argv_flags",
                    "argv_count",
                    "native_id_assigned",
                    "frozen",
                    "console_window",
                    "std_handles",
                    "stdio_mode",
                }
            },
        )
        if kind == "exited" and body.get("child_outlived_shim") is True:
            census = await asyncio.to_thread(
                probe_console_participants,
                session.record.pid if session.record.pid > 0 else None,
                self._agent_process_pid(session),
            )
            await self._note_console_contention(session, census, "shim_exited_first")

    def _schedule_startup_measurement(self, session: Session, milestone: str) -> None:
        if session.startup_measurement_task is not None:
            return
        task = asyncio.create_task(
            self.events.emit(
                "session_startup_measured",
                session_id=session.record.id,
                source="daemon",
                milestone=milestone,
                backend=session.record.backend,
                shell_profile_id=session.record.shell_profile_id,
                timing_ms=dict(session.record.startup_timing_ms),
            ),
            name=f"startup-measurement-{session.record.id}",
        )
        session.startup_measurement_task = task
        session.tasks.add(task)
        task.add_done_callback(session.tasks.discard)

    def _queue_runtime_cwd(self, session: Session, uri: str) -> None:
        location = classify_osc7_location(uri)
        if location.kind == "remote":
            self._accept_remote_boundary(session, location.authority or "remote")
            return
        path = location.path
        if location.kind != "local" or path is None:
            self._drop_runtime_cwd(session)
            return
        now = time.monotonic()
        while session.cwd_switches and now - session.cwd_switches[0] >= 60:
            session.cwd_switches.popleft()
        if len(session.cwd_switches) >= 12:
            self._drop_runtime_cwd(session)
            return
        if session.cwd_debounce_task and not session.cwd_debounce_task.done():
            session.cwd_debounce_task.cancel()
        task = asyncio.create_task(
            self._accept_runtime_cwd(session, path), name=f"cwd-telemetry-{session.record.id}"
        )
        session.cwd_debounce_task = task
        session.tasks.add(task)
        # A shell emits OSC 7 once per prompt, so without the discard the set
        # grows by a dead Task per prompt for the life of a weeks-old daemon.
        task.add_done_callback(session.tasks.discard)

    def _accept_remote_boundary(
        self, session: Session, authority: str, *, source: str = "osc7"
    ) -> None:
        record = session.record
        if record.runtime_boundary == "remote" and record.remote_authority == authority:
            changed = record.remote_transport_state != "connected"
            if changed:
                record.remote_transport_state = "connected"
                getattr(session, "observation_state", {}).pop("ssh_transport_ended", None)
            if source == "osc7" and record.backend == "shell":
                changed = (
                    apply_state_transition(
                        session,
                        "idle",
                        "Remote shell prompt",
                        source="daemon",
                        evidence="remote_shell_prompt",
                        force=True,
                    )
                    or changed
                )
            if changed:
                session.publish_update()
            return
        now = time.time()
        record.runtime_boundary = "remote"
        record.remote_authority = authority
        record.remote_since = now
        record.remote_transport_state = "connected"
        getattr(session, "observation_state", {}).pop("ssh_transport_ended", None)
        record.runtime_cwd_live = False
        record.runtime_cwd_source = f"remote-{source}"
        record.runtime_cwd_updated_at = now
        record.runtime_project_scope_id = None
        record.git = GitState()
        if source == "osc7" and record.backend == "shell":
            apply_state_transition(
                session,
                "idle",
                "Remote shell prompt",
                source="daemon",
                evidence="remote_shell_prompt",
                force=True,
            )
        session.publish_update()
        log.info(
            "session %s crossed remote terminal boundary authority=%s",
            record.id,
            authority,
        )
        task = asyncio.create_task(
            self.events.emit(
                "session_boundary_changed",
                session_id=record.id,
                source=source,
                boundary="remote",
                authority=authority,
            ),
            name=f"remote-boundary-{record.id}",
        )
        session.tasks.add(task)
        task.add_done_callback(session.tasks.discard)

    async def _accept_runtime_cwd(
        self,
        session: Session,
        path: Path,
        *,
        source: str = "osc7",
        channel: str = "pty",
        debounce: float = 1.25,
    ) -> None:
        """Adopt a reported working directory as this session's live cwd.

        The debounce exists for OSC 7, which a shell emits on every prompt and
        therefore several times during one `cd`. A hook reports a cwd the CLI has
        already settled on, so it waits for nothing.

        Deliberately does not touch `project_id`/`repository_id`. A worktree is the
        same Project as the checkout it was cut from, and a session that steps into
        one must not vanish from its group in the sidebar.
        """
        try:
            if debounce:
                await asyncio.sleep(debounce)
            if not await asyncio.to_thread(path.is_dir) or session.stop_event.is_set():
                return
            value = str(path)
            boundary_changed = session.record.runtime_boundary != "local"
            if (
                not boundary_changed
                and session.record.runtime_cwd_live
                and session.record.runtime_cwd == value
            ):
                return
            now = time.monotonic()
            while session.cwd_switches and now - session.cwd_switches[0] >= 60:
                session.cwd_switches.popleft()
            if len(session.cwd_switches) >= 12:
                self._drop_runtime_cwd(session)
                return
            project = await resolve_project(path)
            known = await self.history.project_scope(project.id)
            session.cwd_switches.append(now)
            session.record.runtime_cwd = value
            session.record.runtime_cwd_live = True
            session.record.runtime_cwd_source = source
            session.record.runtime_cwd_updated_at = time.time()
            session.record.runtime_project_scope_id = project.id if known else None
            session.record.runtime_boundary = "local"
            session.record.remote_authority = None
            session.record.remote_since = None
            session.record.remote_transport_state = None
            getattr(session, "observation_state", {}).pop("ssh_transport_ended", None)
            session.record.git = GitState()
            if session.record.awaiting_reason == "authentication":
                apply_state_transition(
                    session,
                    "running" if session.record.backend == "shell" else "idle",
                    None,
                    source="daemon",
                    evidence="local_boundary_restored",
                    force=True,
                )
            session.publish_update()
            await self.events.emit(
                "runtime_cwd_changed",
                session_id=session.record.id,
                source=channel,
                cwd=value,
                project_scope_id=session.record.runtime_project_scope_id,
                dropped=session.cwd_telemetry_dropped,
            )
            if boundary_changed:
                await self.events.emit(
                    "session_boundary_changed",
                    session_id=session.record.id,
                    source=channel,
                    boundary="local",
                )
        except asyncio.CancelledError:
            raise

    def note_hook_cwd(self, session: Session, payload: dict[str, Any]) -> None:
        """Take the working directory the CLI reports in its own hooks as live cwd.

        An agent pane never produced cwd telemetry before this. OSC 7 comes from a
        shell drawing its prompt, and a CLI holding the terminal draws no prompt, so
        `runtime_cwd_live` stayed False for the entire life of every Claude session
        and `git_cwd` fell back to the spawn directory. A session working inside a
        native worktree therefore had its Git rail, diff, and branch chip reporting
        the primary checkout - a different branch and a different set of changes than
        the one the agent was editing.

        Rate limiting and validation are the OSC 7 path's, unchanged: a directory
        that does not exist is ignored, and a session that changes cwd more than
        twelve times a minute has its telemetry dropped rather than trusted.
        """
        record = session.record
        if session.stopping or session.stop_event.is_set():
            return
        if record.runtime_boundary != "local":
            return
        raw = str(payload.get("cwd") or "").strip()
        if not raw:
            return
        # Compared before scheduling, not inside the task: this fires on every hook
        # of every turn, and the value is the same one all day.
        if record.runtime_cwd_live and record.runtime_cwd == raw:
            return
        if session.cwd_debounce_task and not session.cwd_debounce_task.done():
            session.cwd_debounce_task.cancel()
        task = asyncio.create_task(
            self._accept_runtime_cwd(
                session, Path(raw), source="hook", channel="hook", debounce=0.0
            ),
            name=f"cwd-hook-{record.id}",
        )
        session.cwd_debounce_task = task
        session.tasks.add(task)
        # Same leak as the OSC 7 site above, on the once-per-turn hook path.
        task.add_done_callback(session.tasks.discard)

    @staticmethod
    def _drop_runtime_cwd(session: Session) -> None:
        session.cwd_telemetry_dropped = min(session.cwd_telemetry_dropped + 1, 1_000_000)
        session.record.runtime_cwd_dropped = session.cwd_telemetry_dropped

    async def _begin_agent_run(self, session: Session, launch_cwd: str | None = None) -> None:
        """Capture immutable ownership for one agent invocation."""
        await self._await_registration(session)
        if session.record.agent_run_id:
            return
        cwd = Path(
            launch_cwd
            or session.record.runtime_cwd
            or session.record.spawn_cwd
            or session.record.cwd
        )
        if not cwd.is_dir():
            cwd = Path(session.record.spawn_cwd or session.record.cwd)
        project = await resolve_project(cwd)
        await self.history.register_project_scope(project)
        session.record.agent_run_id = str(uuid.uuid4())
        started_at = time.time()
        session.record.agent_run_started_at = started_at
        session.record.agent_loaded_at = started_at
        session.record.run_cwd = str(cwd.resolve())
        session.record.run_project_scope_id = project.id
        session.record.run_repo_group_id = project.repo_group_id
        session.record.tokens_in = 0
        session.record.tokens_out = 0
        session.record.tokens_cache_read = 0
        session.record.tokens_cache_write = 0
        session.record.cost_usd = 0.0
        session.record.context_window = 0
        session.record.context_pct = 0
        session.record.context_peak_pct = 0
        session.record.model = None
        session.record.measurement_source = None
        session.record.harness_status = HarnessStatus()
        # A new run means a new CLI generation (a promotion, or a launcher-driven
        # relaunch), so the old snapshot describes a process that is gone. The
        # replacement is taken at the end of this method, once `run_cwd` and the
        # runtime cwd are settled: a baseline read from the previous project's
        # directory would report every project-scoped layer as drifted.
        session.record.agent_env_baseline = {}
        if launch_cwd:
            session.record.runtime_cwd = session.record.run_cwd
            session.record.runtime_cwd_live = True
            session.record.runtime_cwd_source = "agent-launcher"
            session.record.runtime_cwd_updated_at = time.time()
            session.record.runtime_project_scope_id = project.id
        # Compatibility fields describe the active authoritative owner. Explicit
        # spawn/runtime/run fields remove the old ambiguity for new clients.
        session.record.repository_id = project.id
        session.record.project_label = project.label
        session.record.project_root = project.root
        session.record.project_scope_id = project.id
        session.record.repo_group_id = project.repo_group_id
        self._capture_agent_env_baseline(session)

    async def _ticker(self, session: Session) -> None:
        while not session.stopping and session.record.state not in {"exited", "crashed"}:
            await asyncio.sleep(1)
            liveness = liveness_of(session.pty)
            if liveness is Liveness.UNREACHABLE:
                # The supervisor process is alive and its socket is not. The child
                # is still running, so ending the session here would persist an
                # exit that never happened, hide a working agent from the UI, and
                # be contradicted by the next daemon start, which re-adopts it.
                # Freeze instead: no state transition, no meta push (nothing can
                # reach the supervisor anyway), and keep ticking so the session
                # resumes by itself if the connection comes back.
                note_supervisor_unreachable(session)
                continue
            note_supervisor_reachable(session)
            if liveness is Liveness.DEAD:
                await self._mark_ended(session, "process_exit")
                return
            if session.meta_sink is not None:
                # Catches metadata changes that never pass through
                # publish_update (e.g. an observer retargeting the transcript
                # path); the client dedupes, so unchanged state costs nothing.
                try:
                    session.meta_sink()
                except Exception:
                    log.debug("session meta sink failed", exc_info=True)

    async def _settle_run_transcript(self, session: Session) -> Path | None:
        """Where this session's conversation finally lives, written down for good.

        A recorded transcript path is a fact about the moment it was written, not a
        durable address: the CLI re-homes a conversation into the project slug for a new
        working directory when a session enters or leaves a native worktree, and mux
        follows that move while the pane is alive. When the pane dies the follower dies
        with it, so whatever address was true at that instant is the one the row keeps
        forever - and if the file moves once more on the way out, the row is wrong from
        then on, with nothing left to notice (`transcript_repair`).

        Session end is the one moment the address stops moving, which makes it the right
        place to spend a search. It also decides what the final index reads, which is why
        the caller runs this before indexing rather than after.

        Returns the readable path, or ``None``. ``None`` is *not* "unreadable" on its
        own: a store-backed harness keeps no file and is readable with no path at all,
        so the caller re-asks `conversation_is_readable` rather than testing for a path.
        """
        record = session.record
        if not has_observable_transcript(record.backend):
            return session.transcript_path
        run_id = record.agent_run_id or record.id
        try:
            row = await self.history.history_entry(run_id)
            if row is None:
                return session.transcript_path
            located = await resolve_row_transcript(
                row, adapters=self.adapters, history=self.history, events=self.events
            )
        except Exception:
            # This runs on the exit path, where the rest of the teardown matters more
            # than the address does. Falling back to what the pane last knew leaves the
            # row exactly as it was, which the read-path repair can still fix later.
            log.warning("could not settle the transcript for run %s", run_id, exc_info=True)
            return session.transcript_path
        if located.repaired:
            # The pane is dead but still readable, and its reader tab reads this field.
            session.transcript_path = located.path
        return located.path

    async def _mark_ended(self, session: Session, reason: str) -> None:
        if session.record.state in {"exited", "crashed"}:
            return
        try:
            await self._retire_ended_session(session, reason)
        finally:
            # Set however the teardown ended, including by raising: a waiter that
            # outlived a failed teardown would otherwise wait out its whole bound for
            # an end that has already happened.
            settled = getattr(session, "end_settled", None)
            if settled is not None:
                settled.set()

    async def _retire_ended_session(self, session: Session, reason: str) -> None:
        exit_status = getattr(session.pty, "exit_status", None)
        exit_code = exit_status() if callable(exit_status) else None
        session.record.exit_code = exit_code
        # A deliberate end operation (Phase 7.6 agent control) stamps the reason it
        # wants persisted before the CLI exits, so a graceful agent-initiated end
        # records `agent_ended` even when the ordinary process-exit watcher, not
        # the end operation itself, is what reaches this method.
        effective_reason = session.record.requested_end_reason or reason
        state, final_reason, detail = terminal_exit_outcome(
            session.record.completion_mode,
            stopping=session.stopping,
            exit_code=exit_code,
            reason=effective_reason,
        )
        # Ledger the terminal transition without an update frame: publish_exit
        # below already carries the final snapshot to every subscriber.
        apply_state_transition(
            session,
            state,
            detail if detail is not None else session.record.state_detail,
            source="pty",
            evidence=f"process_exit:{final_reason}",
            force=True,
        )
        # A dead process holds no standing engagements; publish_exit below
        # carries the cleared set in its final snapshot.
        clear_all_standing_activity(session, evidence=f"process_exit:{final_reason}")
        revoke_approval_policy(session, evidence=f"process_exit:{final_reason}")
        release_pty = getattr(session.pty, "release", None)
        if callable(release_pty):
            # Session scrollback is independent of ConPTY. Detach the ended
            # pseudoconsole now so its conhost cannot live as long as this
            # retained crashed/completed session record.
            release_pty()
        session.record.last_activity_ts = time.time()
        self._schedule_startup_measurement(session, "session_end")
        if session.startup_measurement_task:
            await asyncio.gather(session.startup_measurement_task, return_exceptions=True)
        await self._await_registration(session)
        session.agent_stop_event.set()
        if session.cwd_debounce_task and not session.cwd_debounce_task.done():
            session.cwd_debounce_task.cancel()
        if session.record.agent_run_id:
            await self.history.update_agent_summary(session.record)
            await self.history.agent_run_ended(session.record, final_reason)
        for adapter in self.adapters.values():
            adapter.cleanup(session.record.id)
        self.discard_hook_spool(session.record.id)
        if session.ownership_job:
            session.ownership_job.close()
            session.ownership_job = None
        await self.history.session_ended(session.record, final_reason)
        session.publish_exit(final_reason)
        # After the exit frame, so a terminal the gateway held comes back only once
        # its browsers there have seen the session end.
        self._place_terminal(session)
        stop_decision = getattr(session, "stop_decision", None)
        await self.events.emit(
            "session_exited" if session.record.state == "exited" else "session_crashed",
            session_id=session.record.id,
            source="pty",
            reason=final_reason,
            exit_code=exit_code,
            # Whether a deliberate stop typed the harness's exit keys, and why; both
            # None for a process that ended on its own.
            stop_mode=stop_decision.mode if stop_decision is not None else None,
            stop_mode_reason=stop_decision.reason if stop_decision is not None else None,
        )
        settled = await self._settle_run_transcript(session)
        # Readable rather than "is a file": a store-backed harness has no path, and
        # the file test skipped indexing every opencode conversation mux ran.
        if conversation_is_readable(
            settled, session.record.backend, session.record.native_session_id
        ):
            try:
                await self.history.index_transcript(
                    session.record.agent_run_id or session.record.id,
                    settled,
                    session.record.backend,
                    native_id=session.record.native_session_id,
                )
            except (OSError, ValueError, sqlite3.Error):
                log.warning(
                    "could not index ended session transcript %s",
                    session.record.id,
                    exc_info=True,
                )
        timeline_store = getattr(self, "status_timeline", None)
        if timeline_store is not None:
            # Final drain now rather than at the next batch window: an ended
            # session's terminal entries are exactly what a post-mortem needs,
            # and the Session object is about to lose its last strong holder.
            try:
                await timeline_store.flush_session(session)
            except Exception:
                log.exception(
                    "could not flush status timeline for ended session %s",
                    session.record.id,
                )
        recovery = getattr(self, "recovery", None)
        if recovery is not None:
            # Closing the row is the whole clean-end marker: an end that is
            # recorded is an end nobody has to guess at on the next boot. It runs
            # after `_await_registration` above, so it can never close a row the
            # spawn task has not opened yet, and it is deliberately last-ish -
            # everything above it is what makes the end *durable*, and a row
            # closed before them would hide a session whose history never landed.
            try:
                await recovery.close_session(session.record.id, final_reason)
            except Exception:
                log.exception(
                    "could not close recovery row for ended session %s", session.record.id
                )
        # Last, because everything above is what makes the end durable and the
        # fanout is what carries the pane's final bytes into it. After this the
        # session owns no running loop, so no pending task can outlive the
        # `Session` and be collected mid-await.
        await self._drain_session_loops(session)

    def end_decision(self, session: Session) -> EndDecision:
        """Whether stopping ``session`` now may type its exit keys (`session_end.py`)."""
        return decide_end_mode(session, readiness=self.end_readiness)

    async def stop(
        self, sid: str, *, reason: str = "killed", decision: EndDecision | None = None
    ) -> EndDecision:
        """Stop a session and persist how it ended.

        The default reason is `killed` - an operator or daemon stop, the only caller
        before Phase 7.6. A deliberate agent end passes `agent_ended` so a
        post-mortem can tell an agent-initiated end from an operator kill even when
        this path is the graceful end's fallback.

        The harness's exit keys are typed only when ``decision`` (computed here when
        the caller has none) says the CLI is at an empty prompt, and then by this
        daemon through the session's terminal writer under the verdict's write
        condition, with `STOP_EXIT_WINDOW_SECONDS` for the CLI to act on them.
        Otherwise nothing is typed. Either way the PTY owner is asked only for a
        hard stop, so it never types anything itself (`session_end.py`). The
        decision is logged on every stop and returned, and it rides the session's
        exit event into the durable record.
        """
        session = self.sessions[sid]
        if decision is None:
            decision = self.end_decision(session)
        fields = {
            "session_id": sid,
            "backend": session.record.backend,
            "end_reason": reason,
            "pty_owner": "supervisor" if isinstance(session.pty, RemotePtyHost) else "daemon",
        }
        log.info("session_stop", extra={**fields, **decision.log_fields()})
        session.stopping = True
        session.stop_event.set()
        # Stamped before any key is typed: a CLI that exits on its keys can be
        # retired by the ordinary exit path while this waits, and that path is the
        # one that writes the exit event carrying it.
        session.stop_decision = decision
        if reason != "killed":
            session.record.requested_end_reason = reason
        if decision.graceful:
            started = time.monotonic()
            typed = await type_exit_keys(session, decision)
            exited = False
            if typed.graceful:
                exited = await self._await_pty_exit(session, STOP_EXIT_WINDOW_SECONDS)
            log.info(
                "session_stop_exit_keys",
                extra={
                    **fields,
                    **typed.log_fields(),
                    "exited": exited,
                    "waited_ms": round((time.monotonic() - started) * 1000),
                },
            )
            decision = typed
        session.stop_decision = decision
        await asyncio.to_thread(functools.partial(session.pty.stop, graceful=False))
        await self._mark_ended(session, reason)
        return decision

    @staticmethod
    async def _await_pty_exit(session: Session, seconds: float) -> bool:
        """Whether the child exits within ``seconds``, polled as `PtyHost.stop` did."""
        deadline = time.monotonic() + seconds
        while session.pty.isalive():
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.05)
        return True

    async def shutdown(self, *, intent: str = "quit") -> None:
        """Stop sessions for daemon shutdown.

        ``intent="quit"`` is today's behavior: every live session is stopped
        and its end persisted. ``intent="detach"`` is the session-preserving
        reload path: supervisor-owned sessions are left running untouched
        (their metadata is flushed so the next daemon can reattach) and only
        in-process fallback sessions — which die with this process regardless —
        are stopped cleanly.
        """
        preserved = [
            session
            for session in self.sessions.values()
            if intent == "detach" and isinstance(session.pty, RemotePtyHost)
        ]
        # Stop the per-session tickers of preserved sessions *first*. The ticker
        # now refuses to end a session it cannot see (`Liveness.UNREACHABLE`), so
        # this is no longer the only thing standing between a deliberate detach
        # and a fabricated exit - but a ticker that keeps logging "unreachable"
        # about a daemon that is deliberately going away is noise, and stopping
        # them here keeps the detach silent.
        for session in preserved:
            session.stopping = True
            for task in tuple(session.tasks):
                if task.get_name().startswith("ticker-"):
                    task.cancel()
        targets = [
            sid
            for sid, session in self.sessions.items()
            if session.record.state not in {"exited", "crashed"}
            and not (intent == "detach" and isinstance(session.pty, RemotePtyHost))
        ]
        await asyncio.gather(*(self.stop(sid) for sid in targets), return_exceptions=True)
        if intent == "detach" and self.supervisor is not None:
            await self.supervisor.flush_meta()

    def resolve(self, identity: str) -> Session:
        if identity in self.sessions:
            return self.sessions[identity]
        matches = [s for s in self.sessions.values() if s.record.name == identity]
        if len(matches) != 1:
            raise NotFound(identity, kind="session")
        return matches[0]
