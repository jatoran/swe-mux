"""What an agent's own process posts back: MCP calls and harness hooks."""

from __future__ import annotations

import json
import logging
import secrets
import time
from collections import deque
from pathlib import Path
from typing import Any

from aiohttp import web

from .. import (
    app_keys as keys,
)
from ..harness import HARNESSES
from ..harness_status import STATUS_EVENT
from ..hook_bounds import BOUNDS_KEY, HOOK_BODY_LIMIT
from ..http_support import json_response
from ..mcp import McpAuthError, McpService
from ..observation import (
    apply_hook_observation,
    foreign_conversation_hook_id,
    resolve_conversation_rollover,
    session_hook_event_scope,
)
from ..telemetry_otlp import PARSER_VERSION, otlp_reduction
from ..ui_messages import error_text, ui_message

log = logging.getLogger(__name__)


HOOK_RATE_WINDOW_SECONDS = 10.0


HOOK_RATE_LIMIT = 500


# Sweep rate-limit windows for sessions that no longer exist once the map grows
# past a size no live fleet reaches.
HOOK_WINDOW_SWEEP_AT = 256


# MCP tool-call budget per session. Generous for a deliberate agent, tight
# enough that a retry loop cannot pull the whole archive through the endpoint.
MCP_RATE_WINDOW_SECONDS = 60.0


MCP_RATE_LIMIT = 120


MCP_BODY_BYTES = 256 * 1024
OTLP_BODY_BYTES = 4 * 1024 * 1024


#: Hook keys the generic EventBus fan-out never carries. The first four collide with
#: EventBus metadata. `tool_response` is a tool's output: nothing that subscribes to a
#: hook event reads it, canonical telemetry takes its size and digest on its own path
#: (`observation.apply_hook_observation`), and carrying it wrote every `PostToolUse`
#: output whole into `mux.db`'s `events` table for 90 days - 53 KB a row on average
#: in the load harness, and secrets wherever a tool printed one. `BOUNDS_KEY` is the
#: hook client's note to the daemon, not part of the event.
_FAN_OUT_OMITTED_KEYS = frozenset(
    {"session_id", "source", "event_type", "scope", "tool_response", BOUNDS_KEY}
)


def hook_event_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Remove hook-owned envelope keys that collide with EventBus metadata.

    ``source`` is the collision that mattered: the CLI uses it for *why the
    session started* (`startup` / `resume` / `clear` / `compact`) while the
    EventBus uses it for *which channel observed this*. Dropping it lost the one
    field that explains a conversation rollover, so it is preserved under
    ``start_source`` instead.
    """
    kept = {key: value for key, value in payload.items() if key not in _FAN_OUT_OMITTED_KEYS}
    start_source = payload.get("source")
    if isinstance(start_source, str) and start_source:
        kept["start_source"] = start_source
    return kept


_HOOK_EVENT_TYPES = {event for harness in HARNESSES.values() for event in harness.hook_events} | {
    # Compatibility events emitted by older Codex notify integrations and test
    # probes. Native hook catalogs live on the descriptors above.
    "turn_started",
    "turn_ended",
    "agent-turn-complete",
    "approval_needed",
    "approval-requested",
    "task_started",
    "task_complete",
    "rate_limit",
    "rate_limited",
    # The Claude status-line tee (`hook_client Status`). Accepted on the same
    # authenticated route because it speaks for the same conversation, but it
    # is a measurement rather than a lifecycle event: `apply_hook_observation`
    # folds it into the record and returns before any state branch, and the
    # generic fan-out below skips it so its per-message snapshot never lands on
    # the EventBus whole.
    STATUS_EVENT,
}


_NORMALIZED_HOOK_EVENT_TYPES = {
    "turn_started",
    "turn_ended",
    "approval_needed",
    "task_started",
    "task_complete",
    "approval_resolved",
    "context_compacted",
    "rate_limit",
    "rate_limited",
}


# Hooks whose event necessarily wrote records into the *root* transcript: a prompt
# was submitted, a tool ran, a turn stopped. Only these date the "the CLI ran a turn
# and none of it landed in the file we are following" evidence that marks observation
# stale (`_note_transcript_staleness`).
#
# Deliberately excludes `Notification` — its most common form, `idle_prompt`, fires
# ~60 s *after* a turn ends to report that the agent is waiting, so it is guaranteed
# to arrive with no accompanying transcript activity. Including it marked every
# healthy idle agent in the fleet as stale (8 false positives across 4 sessions on
# the first live pass, and zero true ones). Also excludes `SessionStart`/`SessionEnd`
# (lifecycle, not turn content) and the subagent hooks, whose records go to sidechain
# files rather than the root transcript.
#
# `agent-turn-complete` is Codex's raw turn-end notify and MUST be here. Lifecycle
# hooks can be disabled, untrusted, or unavailable, so a `/new` behind a sibling
# that cannot be ruled out can still be invisible. This set is tested against the
# *raw* event type, so omitting the compatibility notify made
# `_note_transcript_staleness` unreachable for the one backend it was written for.
# Verified live: a Codex pane rolled by `/new` kept reporting the abandoned
# conversation as live, with its retired token counts, for 200s while
# `last_turn_hook_ts` stayed unset.
_TRANSCRIPT_BACKED_HOOK_EVENTS = {
    "UserPromptSubmit",
    "PreToolUse",
    "PostToolUse",
    "PostToolUseFailure",
    "Stop",
    "agent-turn-complete",
    "turn_started",
    "turn_ended",
    "task_started",
    "task_complete",
}


async def mcp_endpoint(request: web.Request) -> web.Response:
    """The mux MCP v0 endpoint: JSON-RPC over streamable HTTP (`mcp.py`).

    Same-host trust boundary per the 2026-07-28 decision (`ROADMAP.md` Phase
    4.5): loopback-only like hook ingress, bearer token as caller *identity*
    and Project read scope. Read-only end to end — the service exposes no tool
    that can enqueue, deliver, spawn, or write to a PTY.
    """
    if request.content_length is not None and request.content_length > MCP_BODY_BYTES:
        raise web.HTTPRequestEntityTooLarge(
            max_size=MCP_BODY_BYTES, actual_size=request.content_length
        )
    peer = request.transport.get_extra_info("peername") if request.transport else None
    host = peer[0] if peer else ""
    if host not in {"127.0.0.1", "::1"}:
        raise web.HTTPForbidden(text="the mux MCP endpoint is loopback-only")
    service: McpService = request.app[keys.MCP]
    try:
        caller = service.resolve_caller(request.headers.get("Authorization"))
    except McpAuthError as exc:
        return json_response({"error": error_text(exc)}, 401)
    now = time.monotonic()
    windows: dict[str, deque[float]] = request.app[keys.MCP_RATE_WINDOWS]
    if len(windows) > HOOK_WINDOW_SWEEP_AT:
        live = request.app[keys.SESSIONS].sessions
        for stale in [sid for sid in windows if sid not in live]:
            windows.pop(stale, None)
    window = windows.setdefault(caller.record.id, deque())
    while window and now - window[0] >= MCP_RATE_WINDOW_SECONDS:
        window.popleft()
    if len(window) >= MCP_RATE_LIMIT:
        raise web.HTTPTooManyRequests(
            text="MCP call rate limit exceeded", headers={"Retry-After": "5"}
        )
    window.append(now)
    try:
        message = json.loads(await request.read())
    except ValueError:
        return json_response(
            {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": ui_message("agent_ingress.479fb0d12a")},
            },
            400,
        )
    if not isinstance(message, dict):
        # JSON-RPC batching was removed in protocol 2025-06-18; no client we
        # target sends it.
        return json_response(
            {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": ui_message("agent_ingress.b283ce6b35")},
            },
            400,
        )
    response = await service.handle_rpc(caller, message)
    if response is None:
        return web.Response(status=202)
    return json_response(response)


async def hook_ingress(request: web.Request) -> web.Response:
    if request.content_length is not None and request.content_length > HOOK_BODY_LIMIT:
        raise web.HTTPRequestEntityTooLarge(
            max_size=HOOK_BODY_LIMIT, actual_size=request.content_length
        )
    peer = request.transport.get_extra_info("peername") if request.transport else None
    host = peer[0] if peer else ""
    if host not in {"127.0.0.1", "::1"}:
        raise web.HTTPForbidden(text="hook ingress is loopback-only")
    sid = request.match_info["sid"]
    session = request.app[keys.SESSIONS].resolve(sid)
    if session.record.state in {"exited", "crashed"}:
        raise web.HTTPGone(text="hook session has ended")
    supplied = request.headers.get("X-Mux-Hook-Secret", "")
    if not secrets.compare_digest(supplied, session.hook_secret):
        raise web.HTTPForbidden(text="invalid hook secret")
    boundary = getattr(session.record, "runtime_boundary", "local")
    if boundary != "local":
        return json_response(
            {
                "error": ui_message("agent_ingress.5926ffd2a8"),
                "code": "agent_bridge_unavailable",
                "capability": "agent-bridge-unavailable",
                "reason": (
                    "remote_terminal_boundary"
                    if boundary == "remote"
                    else "terminal_boundary_unknown"
                ),
                "boundary": boundary,
            },
            409,
        )
    now = time.monotonic()
    windows: dict[str, deque[float]] = request.app[keys.HOOK_INGRESS_WINDOWS]
    if len(windows) > HOOK_WINDOW_SWEEP_AT:
        # One entry plus up to HOOK_RATE_LIMIT timestamps per session that ever
        # received a hook, retained for the daemon's (weeks-long) lifetime.
        live = request.app[keys.SESSIONS].sessions
        for stale in [sid for sid in windows if sid not in live]:
            windows.pop(stale, None)
    window = windows.setdefault(session.record.id, deque())
    while window and now - window[0] >= HOOK_RATE_WINDOW_SECONDS:
        window.popleft()
    if len(window) >= HOOK_RATE_LIMIT:
        raise web.HTTPTooManyRequests(
            text="hook event burst limit exceeded", headers={"Retry-After": "1"}
        )
    window.append(now)
    raw = await request.read()
    if len(raw) > HOOK_BODY_LIMIT:
        raise web.HTTPRequestEntityTooLarge(max_size=HOOK_BODY_LIMIT, actual_size=len(raw))
    body = json.loads(raw)
    if not isinstance(body, dict):
        raise ValueError(ui_message("agent_ingress.8081a46fcf"))
    event_type = str(body.get("event") or body.get("type") or "hook")
    if event_type == "InboxAck":
        accepted = await request.app[keys.AUTO_DELIVERY].inbox.acknowledge(
            session, str(body.get("receipt") or "")
        )
        return json_response({"ok": accepted})
    if event_type not in _HOOK_EVENT_TYPES:
        raise ValueError(ui_message("agent_ingress.0056b95d27"))
    payload = body.get("payload") or {}
    if not isinstance(payload, dict):
        raise ValueError(ui_message("agent_ingress.14ba3353b8"))
    harness = HARNESSES.get(str(getattr(session.record, "backend", "") or ""))
    if harness is None:
        # A hook speaks for an agent run, and a plain shell pane has none until an
        # agent launched inside it promotes the pane. This used to reach
        # `descriptor()` and fail as a 500 with a traceback per POST; it is a
        # deliberate refusal, and a 4xx is also what stops the hook client
        # resending a request that can never succeed.
        return json_response(
            {
                "error": ui_message("agent_ingress.43f49b7cb9"),
                "code": "not_an_agent_session",
                "backend": str(getattr(session.record, "backend", "") or ""),
            },
            409,
        )
    hook_source = str(body.get("source") or "")[:64]
    sequence_value = body.get("sequence")
    sequence: int | None = None
    sequence_state = session.observation_state.setdefault("hook_sequences", {})
    if not isinstance(sequence_state, dict):
        sequence_state = {}
        session.observation_state["hook_sequences"] = sequence_state
    if sequence_value is not None:
        if isinstance(sequence_value, bool) or not isinstance(sequence_value, int):
            raise ValueError(ui_message("agent_ingress.0feaf3c734"))
        if sequence_value < 1 or not hook_source:
            raise ValueError(ui_message("agent_ingress.f41d91df72"))
        sequence = sequence_value
        previous_sequence = sequence_state.get(hook_source)
        if isinstance(previous_sequence, int) and sequence <= previous_sequence:
            duplicate_count = session.observation_state.get("hook_sequence_duplicates", 0)
            session.observation_state["hook_sequence_duplicates"] = (
                duplicate_count + 1 if isinstance(duplicate_count, int) else 1
            )
            session.state_transitions.append(
                {
                    "ts": time.time(),
                    "kind": "hook_sequence_duplicate",
                    "source": hook_source,
                    "previous": previous_sequence,
                    "sequence": sequence,
                }
            )
            return json_response({"ok": True, "ignored": "duplicate_or_stale_sequence"})
        if isinstance(previous_sequence, int) and sequence > previous_sequence + 1:
            session.state_transitions.append(
                {
                    "ts": time.time(),
                    "kind": "hook_sequence_gap",
                    "source": hook_source,
                    "previous": previous_sequence,
                    "sequence": sequence,
                }
            )
    elif harness.hook_ordering_guarantee:
        raise ValueError(ui_message("agent_ingress.bc3ed110d2"))
    event_payload = hook_event_payload(payload)
    # Session-aware: a harness that runs subagents as separate threads emits
    # events that only *name* a child thread, and the payload alone cannot tell
    # one of those from the root's own.
    scope = session_hook_event_scope(session, event_type, payload)
    # An in-CLI `/clear` replaces the conversation under a live PTY: the CLI
    # reports its new id here, and that ends the current agent run. Rolled before
    # the observation below so the SessionStart transition lands on the new run.
    # Claude blocks on this POST, so a failure must not break the user's `/clear`
    # — but it must not degrade to the old silent-swap behaviour either. Failing
    # closed marks observation stale, which is exactly true: we know the
    # conversation moved and we did not manage to follow it.
    decision = await resolve_conversation_rollover(
        session, event_type, payload, request.app[keys.EVENTS]
    )
    if decision.roll_to is not None:
        reported_transcript = (
            str(payload.get("transcript_path") or "") if harness.reports_transcript_path else ""
        )
        try:
            await request.app[keys.SESSIONS].roll_agent_conversation(
                session.record.id,
                native_id=decision.roll_to,
                reason="conversation_rolled",
                source=str(payload.get("source") or "hook"),
                # The CLI names the file it is now writing; deriving it from the
                # session cwd instead re-guesses what the hook already proves.
                transcript=Path(reported_transcript) if reported_transcript else None,
            )
        except Exception:
            log.exception(
                "conversation rollover failed for session %s; marking observation stale",
                session.record.id,
            )
            session.record.observation_stale_since = time.time()
            session.observation_stale_reason = "rollover_adoption_failed"
            session.record.observation_diagnostic = (
                "the CLI reported a new conversation that could not be adopted"
            )
            session.state_transitions.append(
                {
                    "ts": time.time(),
                    "kind": "observation_liveness_lost",
                    "reason": "rollover_unadoptable",
                }
            )
            session.publish_update()
    elif decision.refused is not None:
        session.state_transitions.append(
            {
                "ts": time.time(),
                "kind": "conversation_rollover_refused",
                "native_session_id": decision.refused,
                "reason": decision.refusal_reason,
            }
        )
        await request.app[keys.EVENTS].emit(
            "conversation_rollover_refused",
            session_id=session.record.id,
            source="hook",
            backend=session.record.backend,
            native_session_id=decision.refused,
            reason=decision.refusal_reason,
        )
        # A refused SessionStart belongs to another process generation. It is
        # diagnostic evidence only and must not continue into binding, liveness,
        # automation, or status observation. Continuing used to let a Codex
        # startup emitted around compaction force the active root session idle.
        return json_response({"ok": True, "ignored": "foreign_conversation"})
    # The session's own spawn conversation speaking while the record is bound
    # elsewhere is proof the identity was stolen (a nested child rolled it away);
    # heal before the foreign check below would discard the evidence.
    await request.app[keys.SESSIONS].maybe_heal_from_own_conversation_hook(session, payload)
    if foreign_conversation_hook_id(session, payload) is None:
        # Only this session's own conversation counts as evidence: a nested
        # child's hooks must not refresh liveness, date staleness, or reach the
        # event bus as this session's activity.
        session.last_hook_ts = time.time()
        if event_type in _TRANSCRIPT_BACKED_HOOK_EVENTS and scope != "subagent":
            # Root scope only. `last_turn_hook_ts` means "the CLI ran a turn
            # whose records must have landed in the transcript we follow", and a
            # *subagent's* tool call is not that: a background subagent writes
            # nothing into the root transcript. Counting its PreToolUse/PostToolUse
            # stream here made a session waiting on background agents look like a
            # conversation that had been replaced — a quiet root transcript plus
            # a "turn" hook is exactly `_note_transcript_staleness`'s trigger —
            # so `observation_stale_since` false-fired, revoking transcript
            # authority and painting the status line's staleness warning on a
            # perfectly healthy session (measured live 2026-08-02, 666s).
            session.last_turn_hook_ts = session.last_hook_ts
        # Where the CLI says it is standing, and which file it says it is writing.
        # Both are only meaningful for a hook that speaks for this session's own
        # conversation, which is why they live inside this branch: a nested child
        # inherits the hook wiring, and letting its readings through would move a
        # session's cwd and its observation onto a conversation it does not own.
        # Only staged here — the ingress must return fast, because Claude blocks the
        # user's turn on this POST.
        request.app[keys.SESSIONS].note_hook_cwd(session, payload)
        request.app[keys.SESSIONS].note_hook_transcript_path(session, payload)
        request.app[keys.AUTOMATION].note_native_hook(session.record.id)
        if event_type not in _NORMALIZED_HOOK_EVENT_TYPES and event_type != STATUS_EVENT:
            await request.app[keys.EVENTS].emit(
                event_type,
                session_id=session.record.id,
                source="hook",
                scope=scope,
                **event_payload,
            )
    hook_decision = await apply_hook_observation(
        session, event_type, payload, request.app[keys.EVENTS]
    )
    if sequence is not None:
        sequence_state = session.observation_state.setdefault("hook_sequences", {})
        if isinstance(sequence_state, dict):
            sequence_state[hook_source] = sequence
    if hook_decision is not None:
        # Relayed verbatim to the shim, which prints it for the CLI to read. The
        # harness-specific shape is composed here (where the registry lives)
        # rather than in the shim, which runs as a fresh interpreter for every
        # hook and imports nothing from the package.
        return json_response({"ok": True, "hookSpecificOutput": hook_decision})
    if (
        request.headers.get("X-Mux-Inbox") == "1" and scope == "root"
        and foreign_conversation_hook_id(session, payload) is None
        and event_type in {"UserPromptSubmit", "PostToolUse", "PostToolUseFailure",
                           "PostToolBatch", "Stop"}
    ):
        inbox = request.app[keys.AUTO_DELIVERY].inbox
        try:
            offer = await inbox.attach(session, event_type, payload)
        except Exception:
            log.exception("hook inbox unavailable session=%s event=%s", sid, event_type)
        else:
            if offer:
                return json_response({"ok": True, "inbox": offer})
    return json_response({"ok": True})


async def telemetry_otlp_logs(request: web.Request) -> web.Response:
    """Session-authenticated local OTLP/JSON ingress with immediate content reduction."""

    if request.content_length is not None and request.content_length > OTLP_BODY_BYTES:
        raise web.HTTPRequestEntityTooLarge(
            max_size=OTLP_BODY_BYTES, actual_size=request.content_length
        )
    peer = request.transport.get_extra_info("peername") if request.transport else None
    host = peer[0] if peer else ""
    if host not in {"127.0.0.1", "::1"}:
        raise web.HTTPForbidden(text="telemetry ingress is loopback-only")
    session = request.app[keys.SESSIONS].resolve(request.match_info["sid"])
    supplied = request.headers.get("X-Mux-Hook-Secret", "")
    if not secrets.compare_digest(supplied, session.hook_secret):
        raise web.HTTPForbidden(text="invalid telemetry secret")
    service = request.app[keys.CANONICAL_TELEMETRY]
    if service.forwards_otlp:
        # Parsed in the worker process, not on this loop: a body is up to
        # `OTLP_BODY_BYTES` of JSON (`DAEMON_LOAD_ISOLATION.md` item 21).
        body = await request.read()
        try:
            forwarded = await service.ingest_otlp(session, body)
        except ValueError as exc:
            raise web.HTTPBadRequest(text=str(exc)) from None
        if forwarded is not None:
            partial = {"rejectedLogRecords": forwarded["rejected"], "errorMessage": ""}
            return json_response({"partialSuccess": partial})
        # No worker right now: parse it here and let the events wait in the buffer.
    try:
        payload = await request.json()
        reduction = otlp_reduction(
            payload,
            session_id=session.record.id,
            backend=session.record.backend,
        )
    except (ValueError, json.JSONDecodeError) as exc:
        raise web.HTTPBadRequest(text=str(exc)) from None
    # The raw body is dropped here. What survives is the reduced events and a
    # count of which provider event names arrived, so a renamed attribute shows
    # up as drift in the quality view rather than as a quietly emptier ledger.
    service.note_parser_signatures(
        backend=str(session.record.backend),
        harness_version=reduction.harness_version,
        parser_version=PARSER_VERSION,
        signatures=reduction.signatures,
    )
    accepted = sum(service.enqueue_provider_event(event) for event in reduction.events)
    rejected = len(reduction.events) - accepted
    return json_response(
        {
            "partialSuccess": {
                "rejectedLogRecords": rejected,
                "errorMessage": "ingress queue full" if rejected else "",
            }
        }
    )


ROUTES: tuple[web.RouteDef, ...] = (
    web.post("/api/hooks/{sid}", hook_ingress),
    web.post("/api/telemetry/otlp/{sid}/v1/logs", telemetry_otlp_logs),
    web.post("/api/telemetry/otlp/{sid}/v1/metrics", telemetry_otlp_logs),
    web.post("/mcp", mcp_endpoint),
)
