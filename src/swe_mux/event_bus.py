from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any

from .models import MuxEvent

log = logging.getLogger(__name__)

#: Persists an event and returns its sequence number. The daemon's is synchronous
#: (`HistoryIndex.journal_event`, which numbers the event and writes it behind the
#: emit); an awaitable sink is still accepted and awaited.
EventSink = Callable[[MuxEvent], Awaitable[int | None] | int | None]

#: Lifecycle events that hooks and transcripts both report, and that `emit` folds
#: into one when two sources report the same fact (`EventBus._semantic_key`).
COALESCED_EVENT_TYPES = frozenset({"turn_started", "turn_ended", "tool_use", "approval_needed"})

#: How close together two sources' reports of one fact must land to be one report.
COALESCE_WINDOW_SECONDS = 2.0

#: Turn boundaries: one per turn, so folding one away is rare and worth a log line.
#: The other coalesced types fold once per tool call on every Claude turn.
_TURN_BOUNDARY_EVENTS = frozenset({"turn_started", "turn_ended"})

#: How many recent folds the diagnostics keep.
RECENT_COALESCED_LIMIT = 50

#: The state watchdog's source tag for a conclusion it read off the screen.
SCREEN_READING_SOURCE = "watchdog-pty"


def ended_on_screen_reading(event: MuxEvent) -> bool:
    """Whether this turn end is the watchdog's reading of a screen and nothing more.

    The agent never reported it, so the turn may still be running. Anything that acts
    on a finished turn - a delivery, an alert that says so, reading the reply aloud -
    asks this first. An end the watchdog read out of the transcript (source
    ``watchdog``) is not one of these: the agent wrote that record itself.
    """
    return event.type == "turn_ended" and event.source == SCREEN_READING_SOURCE


class EventBus:
    def __init__(
        self,
        sink: EventSink | None = None,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._subscribers: set[asyncio.Queue[MuxEvent]] = set()
        self._sink = sink
        self._clock = clock
        self._semantic_events: dict[tuple[object, ...], MuxEvent] = {}
        self._background: set[asyncio.Task[MuxEvent]] = set()
        # A full subscriber queue drops events on the floor. That is the correct
        # backpressure policy (one slow consumer must not stall the bus), but a
        # silent drop is indistinguishable from "nothing happened" for durable
        # consumers like Tier 0 — so every drop is attributed and counted.
        self._labels: dict[int, str] = {}
        self._drops: dict[str, int] = {}
        self._last_drop_ts: dict[str, float] = {}
        # A folded report never reaches a subscriber or the `events` table, so it
        # leaves no trace there; these are the only record that it happened.
        self._coalesced: dict[str, int] = {}
        self._recent_coalesced: deque[dict[str, Any]] = deque(maxlen=RECENT_COALESCED_LIMIT)

    def emit_background(
        self,
        event_type: str,
        *,
        session_id: str | None = None,
        source: str = "daemon",
        **payload: Any,
    ) -> asyncio.Task[MuxEvent]:
        """Persist non-critical telemetry without blocking an interactive path.

        SQLite durability can briefly queue behind transcript reconciliation. Terminal
        attach/input/detach telemetry must never inherit that latency, so callers that
        do not need a sequence number can schedule the ordinary durable emit here.
        """

        task = asyncio.create_task(
            self.emit(
                event_type,
                session_id=session_id,
                source=source,
                **payload,
            ),
            name=f"event-{event_type}",
        )
        self._background.add(task)

        def finished(done: asyncio.Task[MuxEvent]) -> None:
            self._background.discard(done)
            if done.cancelled():
                return
            try:
                done.result()
            except Exception:
                log.exception("background event persistence failed: %s", event_type)

        task.add_done_callback(finished)
        return task

    def emit_transient(
        self,
        event_type: str,
        *,
        session_id: str | None = None,
        source: str = "daemon",
        **payload: Any,
    ) -> MuxEvent:
        """Fan one event out to live subscribers **without persisting it**.

        See ``MuxEvent.transient``: the event reaches everyone currently subscribed,
        carries no sequence number, and leaves the capped `events` history untouched.
        For derived current-state fanout at a per-second cadence, where writing a row
        would evict real history rather than add to it.

        Its own method rather than a flag on `emit`, because `emit` takes its payload
        as `**kwargs`: a keyword-only `transient=` there would silently swallow any
        event that legitimately wanted a payload field of that name, and the failure
        would be a missing field rather than an error.

        Synchronous, because there is no sink to await. That also means it is safe to
        call from a path that must not yield — nothing here can be interleaved with.

        The coalescing `emit` applies to retried lifecycle events is deliberately not
        applied: that dedupe exists for unordered side channels delivering the same
        fact twice, and a transient event has no retry to collapse.
        """

        event = MuxEvent(
            self._clock(), session_id, source, event_type, payload, transient=True
        )
        for queue in tuple(self._subscribers):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                self._record_drop(queue, event)
        return event

    def emit_transient_to(
        self,
        subscriber: str,
        event_type: str,
        *,
        session_id: str | None = None,
        source: str = "daemon",
        **payload: Any,
    ) -> MuxEvent:
        """Deliver content-sensitive evidence to one named in-process consumer.

        Provider hook output may be needed long enough to hash and measure it but
        must not enter the generic event history or reach unrelated subscribers.
        The consumer stores only its reduced metadata and provenance.
        """

        event = MuxEvent(
            self._clock(), session_id, source, event_type, payload, transient=True
        )
        for queue in tuple(self._subscribers):
            if self._labels.get(id(queue)) != subscriber:
                continue
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                self._record_drop(queue, event)
        return event

    async def emit(
        self,
        event_type: str,
        *,
        session_id: str | None = None,
        source: str = "daemon",
        **payload: Any,
    ) -> MuxEvent:
        event = MuxEvent(self._clock(), session_id, source, event_type, payload)
        if event_type in COALESCED_EVENT_TYPES:
            semantic = self._semantic_key(event)
            previous = self._semantic_events.get(semantic)
            if (
                previous
                and previous.source != source
                and event.ts - previous.ts < COALESCE_WINDOW_SECONDS
            ):
                self._record_coalesced(event, previous)
                return previous
            self._semantic_events[semantic] = event
            if len(self._semantic_events) > 2048:
                cutoff = event.ts - 10
                self._semantic_events = {
                    key: value for key, value in self._semantic_events.items() if value.ts >= cutoff
                }
        if self._sink:
            sequence = self._sink(event)
            if inspect.isawaitable(sequence):
                sequence = await sequence
            event.seq = int(sequence or 0)
        for queue in tuple(self._subscribers):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                self._record_drop(queue, event)
        return event

    @staticmethod
    def _semantic_key(event: MuxEvent) -> tuple[object, ...]:
        """What makes two reports the same fact rather than two facts.

        Folding exists because hooks and transcripts are unordered side channels that
        each report one turn boundary or one tool call. Folding two *different*
        facts is the failure, and it is silent: the second never reaches a
        subscriber, so a consumer that tracks turns from these events sees a start
        with no end.

        - `call_id` is the only safe discriminator for parallel calls of one tool;
          the older shape (`tool`, `kind`) keeps hook-only harnesses working without
          collapsing two native calls merely because they overlap.
        - `turn_epoch` is the observer's turn generation, stamped on every
          `turn_started` and `turn_ended` it emits. It is what tells one turn from the
          next on a harness that writes no native `turn_id`. Without it, a turn
          closed by a hook and a second turn opened and closed by a transcript record
          21 ms later shared a key, and the second close was folded into the first
          (agy, measured 2026-12-06): delivery readiness was left `working` on an
          idle session and its queued message never delivered.
        - Whether the end was read off the screen, because the agent's own report of
          the same end is the fact consumers wait for after a guessed one
          (`ended_on_screen_reading`), and it can follow within the window.
        """
        payload = event.payload
        return (
            event.session_id,
            event.type,
            payload.get("call_id"),
            payload.get("tool"),
            payload.get("kind"),
            payload.get("scope", "root"),
            payload.get("turn_id"),
            payload.get("turn_epoch"),
            ended_on_screen_reading(event),
        )

    def _record_coalesced(self, event: MuxEvent, kept: MuxEvent) -> None:
        count = self._coalesced.get(event.type, 0) + 1
        self._coalesced[event.type] = count
        entry = {
            "ts": event.ts,
            "session_id": event.session_id,
            "type": event.type,
            "kept_source": kept.source,
            "kept_seq": kept.seq,
            "folded_source": event.source,
            "after_ms": round((event.ts - kept.ts) * 1000, 1),
            "turn_epoch": event.payload.get("turn_epoch"),
            "turn_id": event.payload.get("turn_id"),
            "call_id": event.payload.get("call_id"),
        }
        self._recent_coalesced.append(entry)
        # A turn boundary has exactly one report per source per turn, so a fold is
        # rare and is the evidence to read first when a consumer's turn tracking
        # disagrees with the session's state. Tool calls fold on every Claude call.
        level = logging.INFO if event.type in _TURN_BOUNDARY_EVENTS else logging.DEBUG
        log.log(
            level,
            "event bus coalesced %s session_id=%s folded_source=%s kept_source=%s "
            "kept_seq=%s after_ms=%s turn_epoch=%s turn_id=%s call_id=%s",
            event.type,
            event.session_id,
            event.source,
            kept.source,
            kept.seq,
            entry["after_ms"],
            entry["turn_epoch"],
            entry["turn_id"],
            entry["call_id"],
        )

    def _record_drop(self, queue: asyncio.Queue[MuxEvent], event: MuxEvent) -> None:
        label = self._labels.get(id(queue), "anonymous")
        count = self._drops.get(label, 0) + 1
        self._drops[label] = count
        self._last_drop_ts[label] = event.ts
        # First drop per subscriber is loud (it means a consumer fell behind or
        # died); afterwards the counter carries the signal without log spam.
        if count == 1 or count % 1000 == 0:
            log.warning(
                "event bus dropped %s for subscriber %r (%d dropped total)",
                event.type,
                label,
                count,
            )

    def drop_stats(self) -> dict[str, Any]:
        """Per-subscriber drop counts, and folded duplicates, for diagnostics.

        Also reports live queue depth so a consumer that is merely slow can be
        told apart from one that has stopped draining entirely. A folded report
        is the other way an event reaches nobody, so it is counted here too, per
        type, with the most recent folds named.
        """
        depths: dict[str, int] = {}
        for queue in self._subscribers:
            depths[self._labels.get(id(queue), "anonymous")] = queue.qsize()
        return {
            "subscribers": len(self._subscribers),
            "dropped": dict(self._drops),
            "dropped_total": sum(self._drops.values()),
            "last_drop_ts": dict(self._last_drop_ts),
            "queue_depth": depths,
            "coalesced": dict(self._coalesced),
            "coalesced_total": sum(self._coalesced.values()),
            "recent_coalesced": list(self._recent_coalesced),
        }

    def subscriber_count(self, name: str) -> int:
        """How many live subscribers registered under ``name``.

        For loops whose only consumer is a browser: a producer that costs real work
        per tick should be able to ask whether anyone is listening, rather than
        computing a fanout nobody receives. Counted by label because the daemon's
        own consumers subscribe to the same bus, so a bare subscriber count is
        never zero and answers a different question.
        """

        return sum(1 for queue in self._subscribers if self._labels.get(id(queue)) == name)

    def subscribe(self, *, name: str = "anonymous") -> asyncio.Queue[MuxEvent]:
        queue: asyncio.Queue[MuxEvent] = asyncio.Queue(maxsize=1024)
        self._subscribers.add(queue)
        self._labels[id(queue)] = name
        return queue

    def unsubscribe(self, queue: asyncio.Queue[MuxEvent]) -> None:
        self._subscribers.discard(queue)
        # Drop counts outlive the subscription on purpose: a leaked or churned
        # subscriber's losses must stay visible in diagnostics.
        self._labels.pop(id(queue), None)
