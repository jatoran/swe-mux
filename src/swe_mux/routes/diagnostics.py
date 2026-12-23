"""What the daemon can say about its own health, and the doctor report."""

from __future__ import annotations

import asyncio
import logging
import math
import sys
import time
from pathlib import Path
from typing import Any

from aiohttp import web

from .. import __version__, agent_surfaces, conversation_index
from .. import (
    app_keys as keys,
)
from ..background_tasks import background
from ..batched_stat import ticker as batched_stat_ticker
from ..composer_input import screen_reading_wire
from ..config import Config
from ..console_contention import ConsoleCensus, probe_console_participants
from ..deterministic_consumers import DeterministicConsumerService
from ..errors import NotFound
from ..event_bus import EventBus
from ..executor_accounting import LEDGER as EXECUTOR_LEDGER
from ..executor_accounting import AccountedThreadPoolExecutor
from ..gateway_host import terminal_transport
from ..gil_switch import gil_switch_interval_ms
from ..harness import (
    detect_installations_with_versions,
    public_harness_registry,
)
from ..http_support import json_response, request_id
from ..loop_lag import LoopLagMonitor
from ..network_usage import (
    NetworkUsage,
    request_peer,
)
from ..operational_telemetry import OperationalTelemetryStore
from ..posix_firewall import inspect_posix_firewall, posix_firewall_supported
from ..prerequisites import detect_prerequisites
from ..scrollback import SCREEN_TAIL_BYTES
from ..session import (
    SCREEN_VERDICTS,
    SessionManager,
    pty_tail_explain,
    session_cli_state_status,
    session_is_unwitnessed,
    session_terminal_status_summary,
    withhold_idle_while_repainting,
)
from ..status_timeline import StatusTimelineStore
from ..storage_usage import StorageUsage
from ..supervisor import SUPERVISOR_REVISION
from ..tailscale import (
    tailscale_ipv4,
    tailscale_status,
)
from ..tier0_store import Tier0Store
from ..transcript_view import (
    conversation_is_readable,
)
from ..ui_build import ui_build_id_cached
from ..ui_messages import error_text, ui_message
from ..windows_firewall import (
    firewall_supported,
    inspect_firewall,
)
from . import history
from .support import _query_epoch

log = logging.getLogger(__name__)

#: Where the executor reading is built: never the default executor it describes.
_DIAGNOSTICS_POOL = AccountedThreadPoolExecutor(max_workers=1, thread_name_prefix="mux-diagnostics")


def _live_state_log_payload(
    app: Any, session: Any, now: float, console_census: ConsoleCensus | None = None
) -> dict[str, Any]:
    """The live half of the state-log: current fields plus the in-memory rings.

    ``console_census`` is passed in rather than measured here because it is the
    one field that walks a process tree, and this function is synchronous and
    runs on the event loop. Callers await it on a thread; ``None`` renders as an
    unmeasured census rather than as an absent key, so the shape is stable.
    """
    transcript = session.transcript_path
    transcript_mtime: float | None = None
    if transcript is not None:
        try:
            transcript_mtime = transcript.stat().st_mtime
        except OSError:
            transcript_mtime = None
    try:
        pty_tail = session.scrollback.tail_bytes(SCREEN_TAIL_BYTES).decode("utf-8", "replace")
        pty_explanation = pty_tail_explain(
            pty_tail,
            backend=session.record.backend,
            cli_state_status=session_cli_state_status(session),
            osc_title=session.osc_signals.title,
            osc_progress=session.osc_signals.progress,
            osc_status=session_terminal_status_summary(session),
        )
        # The reading the watchdog acts on, not only what the bytes say.
        pty_explanation = withhold_idle_while_repainting(pty_explanation, session, now)
    except (AttributeError, OSError, ValueError):
        pty_explanation = {
            "outcome": "unknown",
            "screen_outcome": "unknown",
            "outcome_source": "screen",
            "cli_state_status": session_cli_state_status(session),
            "rules": [],
        }
    raw_hook_sequences = session.observation_state.get("hook_sequences", {})
    hook_sequences = dict(raw_hook_sequences) if isinstance(raw_hook_sequences, dict) else {}
    return {
        "id": session.record.id,
        "live": True,
        "backend": session.record.backend,
        "state": session.record.state,
        "state_detail": session.record.state_detail,
        "state_source_priority": session.state_source_priority,
        "now": now,
        "last_state_change_ts": session.last_state_change_ts,
        "seconds_in_state": round(now - session.last_state_change_ts, 3),
        "last_hook_ts": session.last_hook_ts or None,
        "transcript_path": str(transcript) if transcript else None,
        "transcript_mtime": transcript_mtime,
        # Whether that path was proven or guessed. A provisional binding drives
        # state only, so a session reporting live turns with no tokens and a
        # placeholder conversation id is explained by this field and not a bug.
        "transcript_provisional": session.transcript_provisional,
        "process_transcript_probe": session.observation_state.get("process_transcript_probe"),
        "provisional_without_activity": bool(
            session.transcript_provisional and not session.record.parser_events_seen
        ),
        # No transcript and no hook ever: the PTY screen is the only source
        # that can move this session, which is what licenses the
        # begin/end_pty_turn watchdog pair.
        "unwitnessed": session_is_unwitnessed(session),
        "observer_restart_count": session.observer_restart_count,
        "observer_last_fault": session.observer_last_fault,
        "watchdog_recoveries": session.watchdog_recoveries,
        "hook_sequences": hook_sequences,
        "hook_sequence_duplicates": session.observation_state.get("hook_sequence_duplicates", 0),
        "observation_replay": session.observation_replay,
        # The one fault class that presents as a perfectly healthy session:
        # the transcript parses fine, it is just not this PTY's conversation
        # any more. Paired with the run counter, because "which conversation
        # am I looking at" is the question this endpoint exists to answer.
        "observation_stale_since": session.record.observation_stale_since,
        "observation_stale_reason": getattr(session, "observation_stale_reason", None),
        "observation_diagnostic": session.record.observation_diagnostic,
        # When the tailer last saw that file grow, which is what staleness is
        # actually decided on. Reported beside `transcript_mtime` because the pair
        # is the diagnosis: a frozen `transcript_mtime` next to a recent
        # `transcript_growth_ts` is a filesystem that stopped dating a live file
        # (routine for Codex rollouts on Windows), not a replaced conversation.
        "transcript_growth_ts": session.transcript_growth_ts or None,
        # Newest trustworthy timestamp carried by a record in the followed file.
        # This stays old across replay, unlike an observer-attach timestamp.
        "transcript_record_ts": getattr(session, "transcript_record_ts", 0.0) or None,
        "agent_run_id": session.record.agent_run_id,
        "agent_run_seq": session.record.agent_run_seq,
        "native_session_id": session.record.native_session_id,
        "agent_lifecycle_id": session.agent_lifecycle_id,
        "awaiting_reason": session.record.awaiting_reason,
        "standing_activity": [activity.snapshot() for activity in session.record.standing_activity],
        # Start of the current stretch of running work, and the turn fields it is
        # read against. Reported together because the diagnosis is the trio: an
        # anchor far older than `last_turn_ms` on a session with no open turn is a
        # harness that handed off to background agents, which is exactly when the
        # turn alone stops answering "how long has this been going".
        "running_work_since": session.record.running_work_since,
        "turn_started_at": session.record.turn_started_at,
        "last_turn_ms": session.record.last_turn_ms,
        # The CLI's own published state for this conversation
        # (~/.claude/sessions/<pid>.json) — corroboration only, never a
        # transition source. None until the poller matches a file.
        "cli_state": session.cli_state,
        # Last observed reading per detection-ladder layer; the flips behind
        # these values are ledgered as `layer_reading` timeline entries.
        "layer_readings": dict(session.layer_readings),
        "pty_explain": pty_explanation,
        # Who is reading this pane's pseudoconsole. A session spawned as a shell
        # and promoted around an agent typed into it has two processes that could
        # be, and exactly one that may (`console_contention.py`). Walked here
        # rather than sampled continuously: it answers a yes/no question about two
        # pids and only matters when someone is asking. `contention` is the
        # standing verdict, set by the daemon when a shell prompt arrives under a
        # live agent; a census with `agent_in_pty_tree: false` beside a live
        # `agent_pid` is the orphaned-wrapper shape.
        "console": {
            "contention": session.record.console_contention,
            "agent_launch_pending": list(session.record.agent_launch_pending),
            "census": (
                console_census or ConsoleCensus(None, None, None, None, error="not_measured")
            ).snapshot(),
        },
        "status_health": session.status_health(now),
        # Multi-device terminal arbitration. Non-zero rejections mean keystrokes
        # arrived from a client that had lost input ownership; non-zero denials
        # mean a background pane tried to take it back.
        "input_arbitration": {
            # The device classes the daemon believes are in use: a passive claim
            # from any other one is refused, so this is the first thing to check
            # when input ownership is not where it is expected to be.
            "active_devices": sorted(app[keys.DEVICE_PRESENCE].active_profiles()),
            "leading_device": app[keys.DEVICE_PRESENCE].leading_profile(),
            "owner_device": session.input_owner_device,
            "owner_epoch": session.input_owner_epoch,
            "attached_viewports": len(session.viewports),
            "geometry": list(session.geometry) if session.geometry else None,
            "input_rejections": session.input_rejections,
            "claim_denials": session.input_claim_denials,
            "claims": list(session.claim_log),
        },
        # Both sources of "is something sitting in the composer" (`composer_input.py`):
        # the input-side estimate and a browser's screen reading, only while current.
        # A row marked as holding a draft that the operator says is empty is
        # answered here - which source said so, and whether the screen agreed.
        "composer": {
            "estimate_pending": session.composer.pending,
            "estimate_since": session.composer.since or None,
            "screen": screen_reading_wire(session.composer_screen()),
            "pending_submit": getattr(session.pending_submit, "message_id", None),
        },
        # Real state changes are kept separately: a busy turn emits dozens
        # of same-state tool detail updates that would otherwise evict the
        # history explaining how the session reached its current state.
        "state_changes": list(session.state_changes),
        "transitions": list(session.state_transitions),
    }


async def _post_mortem_state_log(
    app: Any, sid: str, from_ts: float | None, to_ts: float | None
) -> web.Response:
    """State-log for a session that no longer exists, from the durable store.

    The timeline table records (session_id, agent_run_id) pairs, so the mux id
    or any of its run ids (a history row's key) reaches the same rows.
    """
    store: StatusTimelineStore = app[keys.STATUS_TIMELINE]
    timeline, truncated = await store.timeline(sid, from_ts=from_ts, to_ts=to_ts)
    history_row = await app[keys.HISTORY].history_entry(sid)
    if not timeline and not history_row:
        raise NotFound(sid, kind="session")
    runs = await store.runs_for_session(sid)
    if not runs and history_row:
        runs = await store.runs_for_session(str(history_row["id"]))
    return json_response(
        {
            "id": sid,
            "live": False,
            "history": history_row,
            "runs": runs,
            "from": from_ts,
            "to": to_ts,
            "timeline": timeline,
            "timeline_truncated": truncated,
            "timeline_sink": store.stats(),
        }
    )


async def _session_console_census(session: Any) -> ConsoleCensus:
    """Walk this pane's process tree off the event loop."""
    return await asyncio.to_thread(
        probe_console_participants,
        session.record.pid if session.record.pid > 0 else None,
        session.record.agent_process_pid,
    )


async def get_session_state_log(request: web.Request) -> web.Response:
    """End-detection diagnostics: transitions, faults, watchdog and layer activity.

    With `from`/`to` (epoch seconds) the response adds a `timeline` slice from
    the durable store — the live ring is flushed first, so the slice is
    complete up to the moment of the request. For an ended session the durable
    timeline is the whole answer (post-mortem mode).
    """
    sid = request.match_info["sid"]
    from_ts = _query_epoch(request, "from")
    to_ts = _query_epoch(request, "to")
    try:
        session = request.app[keys.SESSIONS].resolve(sid)
    except KeyError:
        return await _post_mortem_state_log(request.app, sid, from_ts, to_ts)
    now = time.time()
    payload = _live_state_log_payload(
        request.app, session, now, await _session_console_census(session)
    )
    store: StatusTimelineStore = request.app[keys.STATUS_TIMELINE]
    if from_ts is not None or to_ts is not None:
        await store.flush_session(session)
        timeline, truncated = await store.timeline(session.record.id, from_ts=from_ts, to_ts=to_ts)
        payload["from"] = from_ts
        payload["to"] = to_ts
        payload["timeline"] = timeline
        payload["timeline_truncated"] = truncated
    payload["timeline_sink"] = store.stats()
    return json_response(payload)


# Bounded transcript slice per agent run in a diagnostic bundle; the timeline
# names the moments, the transcript shows what the agent was actually doing.
DIAGNOSTIC_BUNDLE_MAX_MESSAGES_PER_RUN = 200


DIAGNOSTIC_BUNDLE_DEFAULT_WINDOW_SECONDS = 3600.0


async def _bundle_transcript_slices(
    app: Any,
    run_ids: list[str],
    from_ts: float,
    to_ts: float,
) -> list[dict[str, Any]]:
    """Native-timestamped transcript records inside the window, per agent run.

    Reuses history indexing: each run id is a history row whose transcript
    path is parsed through the shared cache; messages are filtered by their
    native timestamps. Runs whose transcript is gone report that instead of
    silently vanishing from the bundle.
    """
    from ..history import _message_timestamp

    slices: list[dict[str, Any]] = []
    for run_id in run_ids:
        row = await app[keys.HISTORY].history_entry(run_id)
        if not row:
            slices.append({"agent_run_id": run_id, "error": ui_message("diagnostics.12713bb28f")})
            continue
        transcript = row.get("transcript_path")
        path = Path(str(transcript)) if transcript else None
        native_id = str(row.get("native_id") or "") or None
        if not conversation_is_readable(path, str(row["backend"]), native_id):
            slices.append({"agent_run_id": run_id, "error": ui_message("diagnostics.4c3d8c6995")})
            continue
        try:
            parsed = await asyncio.to_thread(
                history._parse_conversation, path, str(row["backend"]), native_id
            )
        except (OSError, ValueError):
            slices.append({"agent_run_id": run_id, "error": ui_message("diagnostics.b342408c65")})
            continue
        in_window: list[dict[str, Any]] = []
        for message in parsed.messages:
            ts = _message_timestamp(message.get("ts"))
            if ts is None or ts < from_ts or ts > to_ts:
                continue
            in_window.append({**message, "ts_epoch": ts})
        truncated = len(in_window) > DIAGNOSTIC_BUNDLE_MAX_MESSAGES_PER_RUN
        slices.append(
            {
                "agent_run_id": run_id,
                "transcript_path": str(transcript),
                "messages": in_window[:DIAGNOSTIC_BUNDLE_MAX_MESSAGES_PER_RUN],
                "abandoned_messages": parsed.abandoned,
                "truncated": truncated,
            }
        )
    return slices


async def get_session_diagnostic_bundle(request: web.Request) -> web.Response:
    """One-fetch investigation artifact for a status incident.

    Packages, for the requested window (default: the last hour): the durable
    detection timeline, the current state-log fields (live sessions), the
    fleet status-health aggregate, and the transcript records whose native
    timestamps fall inside the window. STATUS_INCIDENT_RUNBOOK.md documents
    how to read it.
    """
    from ..session import fleet_status_health

    sid = request.match_info["sid"]
    now = time.time()
    to_ts = _query_epoch(request, "to")
    from_ts = _query_epoch(request, "from")
    if to_ts is None:
        to_ts = now
    if from_ts is None:
        from_ts = to_ts - DIAGNOSTIC_BUNDLE_DEFAULT_WINDOW_SECONDS
    store: StatusTimelineStore = request.app[keys.STATUS_TIMELINE]
    session = None
    try:
        session = request.app[keys.SESSIONS].resolve(sid)
    except KeyError:
        pass
    state_log: dict[str, Any] | None = None
    identity = sid
    if session is not None:
        await store.flush_session(session)
        state_log = _live_state_log_payload(
            request.app, session, now, await _session_console_census(session)
        )
        identity = session.record.id
    timeline, truncated = await store.timeline(identity, from_ts=from_ts, to_ts=to_ts)
    history_row = await request.app[keys.HISTORY].history_entry(identity)
    if session is None and not timeline and not history_row:
        raise NotFound(sid, kind="session")
    # Every run the window touches: the timeline's own run keys, plus the live
    # run and the history row for sessions the durable rows do not (yet) cover.
    run_ids = [str(entry["agent_run_id"]) for entry in timeline]
    if session is not None:
        run_ids.append(str(session.record.agent_run_id or session.record.id))
    if history_row:
        run_ids.append(str(history_row["id"]))
    ordered_runs = list(dict.fromkeys(run_ids))
    transcripts = await _bundle_transcript_slices(request.app, ordered_runs, from_ts, to_ts)
    return json_response(
        {
            "id": identity,
            "live": session is not None,
            "from": from_ts,
            "to": to_ts,
            "now": now,
            "state_log": state_log,
            "history": history_row,
            "runs": ordered_runs,
            "timeline": timeline,
            "timeline_truncated": truncated,
            "timeline_sink": store.stats(),
            "fleet_status_health": fleet_status_health(
                request.app[keys.SESSIONS].sessions.values()
            ),
            "transcripts": transcripts,
        }
    )


async def get_status_health(request: web.Request) -> web.Response:
    """Fleet status-health diagnostic: inferred-recovery counts, bounds, alarm.

    A healthy fleet reaches terminal status by proven evidence; a rise in
    inferred recoveries, a contract violation, or a session stuck active past
    the bound raises the alarm the soak matrix asserts on.
    """
    from ..session import fleet_status_health

    return json_response(fleet_status_health(request.app[keys.SESSIONS].sessions.values()))


async def get_background_health(request: web.Request) -> web.Response:
    """Background-task diagnostic: which long-lived loops are alive and faulting.

    Every loop is supervised (restart with capped backoff) and every event-bus
    drop is attributed, so a dead poller or a starved consumer is visible here
    rather than presenting as a feature that quietly stopped working.
    """
    tier0: Tier0Store = request.app[keys.TIER0]
    events: EventBus = request.app[keys.EVENTS]
    consumers: DeterministicConsumerService = request.app[keys.DETERMINISTIC_CONSUMERS]
    loop_lag: LoopLagMonitor = request.app[keys.LOOP_LAG]
    return json_response(
        {
            **background.health(),
            # Read this before the per-loop numbers when the question is "why does the
            # UI feel slow". Loop cost tells you which subsystem is expensive; this
            # tells you whether anything is blocking the thread every request, frame
            # and keystroke shares.
            "loop_lag": loop_lag.snapshot(),
            # The switch interval in force (`gil_switch.py`): what each GIL hand-back
            # to the loop can cost while a worker is runnable.
            "gil_switch_interval_ms": gil_switch_interval_ms(),
            # The link to the PTY supervisor: what it announced, how often this daemon
            # fell behind it (`gaps`), how each hole was filled, and reattachments.
            "supervisor_link": (
                supervisor.link_stats()
                if (supervisor := request.app.get(keys.SUPERVISOR)) is not None
                else None
            ),
            # The worker process (`worker_host.py`): whether it is up, which pid, how
            # often it has been restarted and why the last one ended.
            "worker": (
                worker.health() if (worker := request.app.get(keys.WORKER)) is not None else None
            ),
            # The terminal gateway (`gateway_host.py`): which process, found or
            # started, how often replaced or restarted, and the connection to it.
            "terminal_gateway": (
                gateway.health()
                if (gateway := request.app.get(keys.TERMINAL_GATEWAY)) is not None
                else None
            ),
            # Where the loop was during each stall the monitor counted, from the
            # GIL-free dump the loop arms itself. `loop_lag` says how long; this says
            # what, and whether a starved canary thread makes it a native-code stall.
            "stall_watchdog": request.app[keys.STALL_WATCHDOG].snapshot(),
            # CPU spent off the loop, per callable, across every accounted executor
            # (`executor_accounting.py`): which background work costs the most, since
            # start and over the last minute, and each pool's backlog right now. Built
            # off the loop, on a thread of its own rather than the default executor:
            # the reading exists to diagnose a saturated pool, and asking that pool for
            # it would hang the endpoint exactly when it is needed.
            "executor_work": await asyncio.get_running_loop().run_in_executor(
                _DIAGNOSTICS_POOL, EXECUTOR_LEDGER.snapshot
            ),
            # The worktree graveyard's purger (`worktree_graveyard.GraveyardPurger`):
            # what it is deleting, what waits, and how many requests it absorbed.
            "worktree_graveyard": (
                purger.status()
                if (purger := request.app.get(keys.GRAVEYARD_PURGER)) is not None
                else None
            ),
            # The shared screen-verdict cache (`session.SCREEN_VERDICTS`): how many
            # classifications ran and how many asks were answered without one.
            # Classification was the daemon's largest GIL consumer before it.
            "screen_classification": SCREEN_VERDICTS.snapshot(),
            # The transcript tailers' shared stat passes (`batched_stat.py`): one
            # worker hop per tick for every followed file. `stats / passes` is how
            # many tailers each hop served.
            "transcript_stats": batched_stat_ticker().snapshot(),
            # The prompt queue's per-tick reads answered from memory between writes
            # (`PromptQueueStore`): a fleet whose queues are quiet reads as `hits`
            # climbing by about the number of enabled sessions a second.
            "queue_reads": (
                queue_store.read_cache_snapshot()
                if (queue_store := request.app.get(keys.PROMPT_QUEUE_STORE)) is not None
                else None
            ),
            # Event persistence behind the emit (`event_journal.py`): `pending` is
            # what a hard kill would lose, and `events_per_batch` is how many single
            # inserts each transaction replaced.
            "event_journal": (
                history.journal.snapshot()
                if (history := request.app.get(keys.HISTORY)) is not None
                else None
            ),
            # The shared off-loop transcript directory scans (`transcript_scan.py`).
            # A cache that stops sharing reads as misses climbing with the fleet
            # and `slow_scans` counting; the loop_lag above is where that lands.
            "transcript_scans": request.app[keys.SESSIONS].transcript_scans.snapshot(),
            # The shared incremental conversation reader (`conversation_index.py`):
            # builds, appends decoded, rebuilds after a rewrite, single-flight joins and
            # evictions. A reader that stopped extending reads as `builds` climbing.
            "transcript_index": conversation_index.status(),
            # What the switch watcher spent and skipped (`session.py`
            # `_watch_transcript_switch`): an idle fleet reads as `*_skipped`
            # climbing and `process_proofs`/`heuristic_searches` flat. Also the
            # rollout identity cache and, on Windows, the per-process handle query.
            "transcript_observation": request.app[keys.SESSIONS].observation_cost_snapshot(),
            # Whether each bound listener still has its socket, and how many times
            # one had to be re-created (`listener_guard.py`). Absent on a daemon
            # started without `__main__.serve` (tests build the app directly).
            "listener_guard": (
                guard.snapshot() if (guard := request.app.get(keys.LISTENER_GUARD)) else None
            ),
            # What the inspector has lowered to keep the fleet below this process.
            "process_priority": request.app[keys.PROCESS_INSPECTOR].priority_stats(),
            # Where the inspector's sampling passes run - the worker process, or here
            # while it is away - and what one costs this process: the round trip and
            # the size of the delta it decoded.
            "process_sampling": request.app[keys.PROCESS_INSPECTOR].sampling_stats(),
            # The headless-browser ghost sweep: what it parked, and where its sweeps
            # ran (the worker, or here while it was away or failed).
            "ghost_windows": (
                ghost.diagnostics() if (ghost := request.app.get(keys.GHOST_WINDOWS)) else None
            ),
            # Where the native-conversation discovery walks ran: the worker, or here
            # while it was away or a call to it failed (`transcript_discovery.py`).
            "transcript_discovery": (
                scanner.stats()
                if (scanner := request.app.get(keys.TRANSCRIPT_SCANNER)) is not None
                else None
            ),
            # How far the usage index has read, and what it still has waiting. A loop
            # that stopped looks exactly like a fleet that stopped spending.
            "usage_index": (
                indexer.status()
                if (indexer := request.app.get(keys.USAGE_INDEXER)) is not None
                else None
            ),
            # Why each Git read happened (`initial`, `change`, `sweep`, or `poll` for a
            # checkout that fell back to timed polling) and the OS watches behind it.
            # `poll` climbing with `watch.unwatched_roots` above zero is a watch that
            # failed; `watch.last_failure` says which and why.
            "git_monitor": (
                monitor.status() if (monitor := request.app.get(keys.GIT_MONITOR)) else None
            ),
            "event_bus": events.drop_stats(),
            "canonical_telemetry": (
                request.app[keys.CANONICAL_TELEMETRY].health()
                if keys.CANONICAL_TELEMETRY in request.app
                else {"running": False, "accepted": 0, "queue_depth": 0}
            ),
            "tier0_capture": tier0.capture_stats(),
            "git_provenance": request.app[keys.GIT_PROVENANCE].status(),
            # A detector that stopped producing findings is indistinguishable from
            # a quiet fleet unless the loop's own liveness is reported.
            "deterministic_consumers": consumers.status(),
            # Ranking that stopped routing looks exactly like a quiet fleet from
            # the inbox, so its counters and its loop liveness are reported here.
            "attention_ranking": request.app[keys.ATTENTION_RANKING].status(),
            "attention_narration": request.app[keys.ATTENTION_NARRATOR].status(),
            "project_contexts": request.app[keys.PROJECT_CONTEXTS].status(),
            "scan_timeline": request.app[keys.SCAN_TIMELINE].status(),
            "mcp": request.app[keys.MCP].status(),
            # A watch service that stopped resolving is indistinguishable from a
            # fleet nobody is watching, so its counters and open count are here.
            "session_watch": request.app[keys.SESSION_WATCH].status(),
            "plugins": await request.app[keys.PLUGINS].status(),
        }
    )


async def get_notification_diagnostics(request: web.Request) -> web.Response:
    """Content-free notification planner and delivery outcomes for a recent window."""

    try:
        days = float(request.query.get("days", "7"))
    except ValueError as exc:
        raise ValueError(ui_message("diagnostics.3974dbe4c9")) from exc
    telemetry: OperationalTelemetryStore = request.app[keys.TELEMETRY]
    if not math.isfinite(days) or days <= 0 or days > telemetry.retention_days:
        raise ValueError(ui_message("diagnostics.27fa976c31", value1=telemetry.retention_days))
    until = time.time()
    return json_response(
        await telemetry.notification_decision_summary(
            since=until - days * 86400,
            until=until,
        )
    )


async def get_network_usage(request: web.Request) -> web.Response:
    """Application-payload counters for one daemon boot or explicit measurement window."""

    meter: NetworkUsage = request.app[keys.NETWORK_USAGE]
    return json_response(meter.snapshot())


async def reset_network_usage(request: web.Request) -> web.Response:
    """Start a fresh measurement window without restarting the daemon or any session."""

    meter: NetworkUsage = request.app[keys.NETWORK_USAGE]
    previous = meter.snapshot()
    totals = previous["totals"]
    log.info(
        "network usage counters reset by peer %s after %.1fs: "
        "http_rx=%d http_tx=%d ws_rx=%d ws_tx=%d",
        request_peer(request),
        previous["uptime_seconds"],
        totals["http"]["request_bytes"],
        totals["http"]["response_bytes"],
        totals["websocket"]["received_bytes"],
        totals["websocket"]["sent_bytes"],
    )
    meter.reset()
    return json_response({"reset": True, "previous": previous})


async def get_storage_usage(request: web.Request) -> web.Response:
    """swe-mux's on-disk footprint: data-dir buckets plus per-Project `.swe-mux`.

    Read-only measurement of the bytes swe-mux stores, never the host drive's
    capacity. The walk is I/O-heavy (the WebView2 cache dominates), so it runs
    off the event loop and behind a TTL cache; `?refresh=1` forces a re-measure.
    """
    storage: StorageUsage = request.app[keys.STORAGE_USAGE]
    force = request.query.get("refresh", "").lower() in {"1", "true", "yes"}
    report = await asyncio.to_thread(storage.snapshot, force=force)
    response = json_response(report)
    response.headers["Cache-Control"] = "no-store"
    return response


# Log tails are bounded so the copyable blob stays pasteable and the read is
# cheap. daemon.log and redeploy.log are the two records a first-connect or
# redeploy failure leaves behind.
_DIAGNOSTICS_LOG_TAIL_BYTES = 64 * 1024


def _log_tail(path: Path, max_bytes: int = _DIAGNOSTICS_LOG_TAIL_BYTES) -> dict[str, object]:
    """Read the last ``max_bytes`` of a log file as decoded lines, best-effort."""
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            if size > max_bytes:
                handle.seek(size - max_bytes)
            data = handle.read()
    except OSError as exc:
        return {"path": str(path), "present": False, "error": error_text(exc), "lines": []}
    text = data.decode("utf-8", "replace")
    return {
        "path": str(path),
        "present": True,
        "bytes": size,
        "truncated": size > max_bytes,
        "lines": text.splitlines(),
    }


async def diagnostics_export(request: web.Request) -> web.Response:
    """One copyable blob aggregating what a first-connect report always needs.

    Bundles the sanitized config, remote-connection state, firewall status,
    network counters, the fleet status-health aggregate, and the tails of
    daemon.log and redeploy.log. Everything here is already sanitized: the config
    goes through ``public_dict`` (no secrets), and the two logs are command-free
    by design, so no terminal bytes or message content are ever included. Mirrors
    Orca's ``buildConnectionDiagnosticsReport`` intent, adapted to swe-mux's
    daemon-side pieces.
    """
    from ..session import fleet_status_health

    config: Config = request.app[keys.CONFIG]
    sessions: SessionManager = request.app[keys.SESSIONS]
    meter: NetworkUsage = request.app[keys.NETWORK_USAGE]
    store: StatusTimelineStore = request.app[keys.STATUS_TIMELINE]
    supervisor = request.app.get(keys.SUPERVISOR)

    remote = await tailscale_status(config.port, tailnet_enabled=config.tailnet_enabled)
    firewall: dict[str, object] = {"supported": False}
    if firewall_supported():
        serve_active = bool(remote.get("serve_configured") or remote.get("mobile_voice_configured"))
        firewall = await inspect_firewall(
            config.port,
            await tailscale_ipv4(),
            serve_active=serve_active,
            gateway_port=config.active_terminal_gateway_port(),
        )
    elif posix_firewall_supported():
        firewall = await inspect_posix_firewall(
            config.port,
            await tailscale_ipv4(),
            gateway_port=config.active_terminal_gateway_port(),
        )

    live = sum(session.pty.isalive() for session in sessions.sessions.values())
    export = {
        "generated_at": time.time(),
        "swe_mux_version": __version__,
        "platform": {
            "system": sys.platform,
            "python": sys.version.split()[0],
            "frozen": bool(getattr(sys, "frozen", False)),
        },
        "daemon": {
            "port": config.port,
            "host": config.host,
            "data_dir": str(config.data_dir),
            "live_sessions": live,
            "supervisor_state": (
                "connected"
                if supervisor is not None and supervisor.connected
                else "lost"
                if supervisor is not None and getattr(supervisor, "lost", False)
                else "absent"
            ),
        },
        "config": config.public_dict(),
        "remote_status": remote,
        "firewall": firewall,
        "network_usage": meter.snapshot(),
        "status_health": fleet_status_health(sessions.sessions.values()),
        "status_timeline_sink": store.stats(),
        # Counters only. The recovery store also holds terminal bytes, which are
        # whatever the child printed and therefore never leave the machine in an
        # export - the same reason scrollback itself is not in this bundle.
        "session_recovery_sink": (
            recovery_store.stats()
            if (recovery_store := request.app.get(keys.SESSION_RECOVERY)) is not None
            else None
        ),
        "cold_sessions": [
            {
                "id": session.record.id,
                "name": session.record.name,
                "backend": session.record.backend,
                "project_id": session.record.project_id,
                "cold_since": session.record.cold_since,
                "cold_reason": session.record.cold_reason,
                "terminal_captured_at": session.record.cold_terminal_at,
                "terminal_skipped": session.record.cold_terminal_skipped,
                "terminal_bytes": session.scrollback.size,
            }
            for session in sessions.sessions.values()
            if session.record.cold
        ],
        "logs": {
            "daemon": _log_tail(config.data_dir / "daemon.log"),
            "redeploy": _log_tail(config.data_dir / "redeploy.log"),
        },
    }
    response = json_response(export)
    response.headers["Cache-Control"] = "no-store"
    return response


async def get_doctor_report(request: web.Request) -> web.Response:
    """Consolidated read-only diagnostics: `swemux doctor` without --export.

    One structured report over the diagnostics the daemon already serves plus the
    observation-freshness check that nothing else exposes. Assembly is pure and
    lives in `doctor.py`; the gathering is `_doctor_report`, shared with the
    configurator's own diagnostics tool so the two can never disagree about this
    install's health. Everything here is already sanitized (public config,
    connection state, firewall, status health) and the freshness rows are
    content-free, so no secret, terminal byte, or message body is ever included.
    """
    response = json_response(await _doctor_report(request.app))
    response.headers["Cache-Control"] = "no-store"
    return response


async def _doctor_report(app: web.Application) -> dict[str, Any]:
    """Gather every diagnostic payload and assemble the report."""
    from ..doctor import build_doctor_report, hook_ingress_silence, observation_freshness
    from ..session import fleet_status_health

    config: Config = app[keys.CONFIG]
    sessions: SessionManager = app[keys.SESSIONS]
    supervisor = app.get(keys.SUPERVISOR)

    live = sum(session.pty.isalive() for session in sessions.sessions.values())
    supervisor_state = (
        "connected"
        if supervisor is not None and supervisor.connected
        else "lost"
        if supervisor is not None and getattr(supervisor, "lost", False)
        else "absent"
    )
    health = {
        "ok": True,
        "version": __version__,
        "live_sessions": live,
        "ui_build_id": await ui_build_id_cached(app[keys.FRONTEND_DIR]),
        "supervisor_state": supervisor_state,
        "supervisor_unadopted": int(getattr(sessions, "unadopted_supervisor_sessions", 0) or 0),
        # The running supervisor's revision against the one this build ships; a
        # lower one is still working, and is updated only by a session reap.
        "supervisor_revision": (
            getattr(supervisor, "supervisor_revision", None) if supervisor is not None else None
        ),
        "supervisor_revision_shipped": SUPERVISOR_REVISION,
        "terminal_transport": terminal_transport(app.get(keys.TERMINAL_GATEWAY)),
    }
    remote = await tailscale_status(config.port, tailnet_enabled=config.tailnet_enabled)
    firewall: dict[str, Any] = {"supported": False}
    if firewall_supported():
        serve_active = bool(remote.get("serve_configured") or remote.get("mobile_voice_configured"))
        firewall = await inspect_firewall(
            config.port,
            await tailscale_ipv4(),
            serve_active=serve_active,
            gateway_port=config.active_terminal_gateway_port(),
        )
    elif posix_firewall_supported():
        # The POSIX equivalent is a reachability probe plus the exact command this
        # host's firewall tool would need, never a rule edit: opening a port is a
        # security decision that requires root, and a daemon must not make it.
        firewall = await inspect_posix_firewall(
            config.port,
            await tailscale_ipv4(),
            gateway_port=config.active_terminal_gateway_port(),
        )
    prerequisites = await asyncio.to_thread(detect_prerequisites, dict(config.tool_paths))
    installations = await asyncio.to_thread(
        detect_installations_with_versions, dict(config.harness_exe)
    )
    now = time.time()
    report: dict[str, Any] = build_doctor_report(
        health=health,
        remote=remote,
        firewall=firewall,
        prerequisites=prerequisites,
        status_health=fleet_status_health(sessions.sessions.values()),
        background=background.health(),
        harnesses=public_harness_registry(installations),
        freshness=observation_freshness(sessions.sessions.values(), now=now),
        platform={
            "system": sys.platform,
            "python": sys.version.split()[0],
            "frozen": bool(getattr(sys, "frozen", False)),
        },
        daemon={"host": config.host, "port": config.port},
        now=now,
        wsl_bridges=await asyncio.to_thread(_wsl_bridge_report, config),
        optional_assets=await asyncio.to_thread(_optional_asset_report, app),
        # The instrumentation gate is per-harness and defaults to on, so an
        # absent key means instrumented; a "launch clean" harness is supposed to
        # produce no hooks and must never be reported as a broken channel.
        hook_silence=hook_ingress_silence(
            sessions.sessions.values(),
            now=now,
            instrumented=lambda backend: config.harness_instrument_enabled.get(backend, True),
        ),
        surface_warnings=[
            {"backend": warning.backend, "code": warning.code, "message": warning.message}
            for warning in agent_surfaces.coherence_warnings(config)
        ],
        stall_profiler=(
            watchdog.profiler_status()
            if (watchdog := app.get(keys.STALL_WATCHDOG)) is not None
            else None
        ),
    )
    return report


def _optional_asset_report(app: web.Application) -> list[dict[str, Any]]:
    """Probe the first-use assets: a local import and local filesystem reads only.

    In a thread because every probe touches the disk (a Playwright browsers root,
    the Hugging Face cache, the Kokoro state file) and one of them may import
    `faster_whisper`, which is not a cost to pay on the event loop. Nothing here
    downloads or launches anything - that is the property the whole task exists to
    establish, and a diagnostics read is the last place to break it.
    """
    from ..doctor import optional_asset_rows
    from ..install_location import extra_install_command
    from ..preview_capture import capture_capability
    from ..voice import COMMAND_PROFILE

    config: Config = app[keys.CONFIG]
    voice_service = app.get(keys.VOICE)
    voice: dict[str, Any] = {
        "tts_enabled": config.tts_enabled,
        "tts_engine": config.tts_engine,
        "stt_enabled": config.stt_enabled,
        "stt_engine": config.stt_engine,
    }
    if voice_service is not None:
        voice["kokoro"] = voice_service.kokoro_model_status()
        voice["runtime"] = voice["kokoro"]["runtime"]
        voice["whisper"] = voice_service.whisper_models.statuses(
            config.stt_whisper_model, voice_service.decode_model(COMMAND_PROFILE)
        )
    return optional_asset_rows(
        capture=capture_capability().as_dict(),
        voice=voice,
        voice_local_install=extra_install_command("voice-local"),
    )


def _wsl_bridge_report(config: Any) -> list[dict[str, Any]]:
    """Bridge status per WSL distribution, including when the bridge is switched off.

    The first version returned nothing unless `wsl_bridge_enabled` was already on,
    which made the diagnostic silent in exactly the situation it exists for: a host
    with WSL and a native agent in it, where the user has no idea the bridge is
    possible. A check that only speaks after you have already found the feature is
    not a check.

    What stays true off the opt-in is that it does not *probe*. Inspecting a
    distribution starts it, and a diagnostics read must not spend seconds booting
    something the user did not ask about. So an off host reports one row per
    distribution saying the bridge is available to enable, and a running
    distribution is still inspected cheaply because it costs nothing extra.
    """
    from ..wsl_bridge import cached_bridge_status, list_distros, running_distros, wsl_available

    if not wsl_available():
        return []
    enabled = bool(getattr(config, "wsl_bridge_enabled", False))
    running = running_distros()
    rows: list[dict[str, Any]] = []
    for distro in list_distros():
        if enabled or distro in running:
            # Reachability is only meaningful once the daemon is actually meant to
            # be listening, so the port is passed only when the feature is on.
            row = cached_bridge_status(
                distro, daemon_port=config.port if enabled else None
            ).as_dict()
            # Stamped on every row, not just the ones skipped below: a running
            # distribution on a host with the bridge switched off still has real
            # findings, and without this the reader cannot tell whether "not
            # available" means broken or simply not turned on.
            row["enabled"] = enabled
            if not enabled:
                existing = row.get("reasons")
                reasons = [str(item) for item in existing] if isinstance(existing, list) else []
                row["reasons"] = [ui_message("route_diagnostics.5a15024d29"), *reasons]
            rows.append(row)
            continue
        rows.append(
            {
                "distro": distro,
                "available": False,
                "enabled": False,
                "harnesses": [],
                "installed": False,
                "reachable": None,
                "reasons": [ui_message("route_diagnostics.aa901ae004", value1=distro)],
            }
        )
    return rows


async def localization_diagnostic(request: web.Request) -> web.Response:
    """Record bounded catalog diagnostics without accepting copy, values, or user content."""
    body = await request.json()
    entries = body.get("entries") if isinstance(body, dict) else None
    if not isinstance(entries, list) or not 1 <= len(entries) <= 20:
        raise ValueError(ui_message("localization.invalid_diagnostic"))
    validated = []
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) - {
            "operation",
            "locale",
            "message_id",
            "reason",
        }:
            raise ValueError(ui_message("localization.invalid_diagnostic"))
        operation = entry.get("operation")
        language = entry.get("locale")
        message_id = entry.get("message_id", "")
        reason = entry.get("reason", "")
        if (
            not isinstance(operation, str)
            or operation not in {"message_fallback", "language_changed", "locale_loaded"}
            or not isinstance(language, str)
            or language not in {"en", "zh-Hans"}
            or not isinstance(message_id, str)
            or len(message_id) > 160
            or any(
                not (char.isascii() and (char.isalnum() or char in "._:-")) for char in message_id
            )
            or not isinstance(reason, str)
            or reason not in {"", "invalid_message", "invalid_rich_message"}
        ):
            raise ValueError(ui_message("localization.invalid_diagnostic"))
        validated.append((operation, language, message_id, reason))
    for operation, language, message_id, reason in validated:
        emit = log.warning if operation == "message_fallback" else log.info
        emit(
            "ui_localization operation=%s locale=%s message_id=%s reason=%s request_id=%s",
            operation,
            language,
            message_id,
            reason,
            request_id(request),
        )
    return json_response({"recorded": len(validated)})


ROUTES: tuple[web.RouteDef, ...] = (
    web.post("/api/diagnostics/localization", localization_diagnostic),
    web.get("/api/sessions/{sid}/state-log", get_session_state_log),
    web.get("/api/sessions/{sid}/diagnostic-bundle", get_session_diagnostic_bundle),
    web.get("/api/diagnostics/status-health", get_status_health),
    web.get("/api/diagnostics/background", get_background_health),
    web.get("/api/diagnostics/notifications", get_notification_diagnostics),
    web.get("/api/diagnostics/network", get_network_usage),
    web.delete("/api/diagnostics/network", reset_network_usage),
    web.get("/api/diagnostics/storage", get_storage_usage),
    web.get("/api/diagnostics/export", diagnostics_export),
    web.get("/api/diagnostics/doctor", get_doctor_report),
)
