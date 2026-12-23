"""What an agent transcript spent: model calls, tokens and working time, by hour and model.

The one reading of usage out of a native transcript (`design/features/agent-usage.md`).
Pure and incremental: `measure_file` reads complete records from a byte offset, folds
them into additive hourly buckets, and returns a JSON cursor that the next call resumes
from, so keeping a growing conversation current costs its new bytes and nothing else.

**Tokens mean one thing here whatever the harness.** `input_tokens` is the whole prompt
of every call, cache included; `cache_read_tokens` and `cache_write_tokens` are subsets
of it, and `reasoning_tokens` is a subset of `output_tokens`. The providers disagree:
OpenAI's `input_tokens` already includes the cached part, Anthropic's excludes both
cache parts, and OMP, Pi and Antigravity report the cached part beside the input. Each
dialect reader converts, so two harnesses can be compared.

**A reply is counted once.** Claude Code writes one record per content block and repeats
the message's usage on each, so summing records over-counted by about 2.4x (measured
2026-12-22). Repeats are folded by message id, keeping the largest figure of each field
because an early block can carry a partial output count.

**Working time is the harness's own turn duration when it states one.** Until it does,
and for a turn that never closes, time accrues record by record, and a silence longer
than `IDLE_GAP_SECONDS` counts as nobody working. When the harness then states a
duration, the difference is applied, so an open turn is visible while it runs and a
closed one says exactly what the harness said.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from . import agy_records, transcript_files
from .harness import HARNESSES, transcript_dialect

log = logging.getLogger(__name__)

#: Raised when a reading would come out differently for the same bytes; every stored
#: conversation is then measured again from its transcript.
READER_VERSION = 1

HOUR_SECONDS = 3600
#: A silence longer than this inside a turn is not working time unless the harness's own
#: turn duration says it was. A laptop asleep and a prompt nobody answered both look like
#: this; a tool that runs longer is still covered whenever the turn closes normally.
IDLE_GAP_SECONDS = 600.0
#: A Codex subagent's file opens with copies of its parent's turns, restamped when they
#: were copied but keeping the start they really had. A turn is written the moment it
#: starts, so one that claims to have started this long before its record is a copy.
COPIED_TURN_SECONDS = 60.0
#: How much of a file's head identifies it. A file whose head changed is a different
#: file under the same name and is read again from the start.
HEAD_BYTES = 1024
#: Recent message ids kept for folding repeats. Repeats are adjacent in every transcript
#: measured; the margin is for inline subagent records, which can interleave.
RECENT_MESSAGES = 16

ROOT = "root"
SUBAGENT = "subagent"

#: The summed columns of one bucket, in wire and storage order.
MEASURES = (
    "calls",
    "input_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "output_tokens",
    "reasoning_tokens",
    "worked_ms",
)
TOKEN_MEASURES = MEASURES[1:6]
_WORKED = MEASURES.index("worked_ms")

#: ``(scope, hour, model)``.
Bucket = tuple[str, int, str]
#: ``(input, cache read, cache write, output, reasoning)``, `TOKEN_MEASURES` order.
Tokens = tuple[int, int, int, int, int]

_CLAUDE_STAMP = re.compile(rb'"timestamp":"(\d{4}-[^"]{10,30})"')
_CODEX_STAMP = re.compile(rb'^\{"timestamp":"(\d{4}-[^"]{10,30})"')
_CLAUDE_INTERRUPTED = b"[Request interrupted by user"
#: Claude's label on a message the CLI wrote itself: no model ran.
_SYNTHETIC_MODEL = "<synthetic>"


def _count(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0
    return max(0, int(value))


def _epoch(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


# --- one message's figures ----------------------------------------------------------


def claude_tokens(usage: Mapping[str, Any]) -> Tokens:
    """One Claude message's usage, with the prompt made whole."""
    read = _count(usage.get("cache_read_input_tokens"))
    write = _count(usage.get("cache_creation_input_tokens"))
    details = usage.get("output_tokens_details")
    reasoning = details.get("thinking_tokens") if isinstance(details, dict) else 0
    return (
        _count(usage.get("input_tokens")) + read + write,
        read,
        write,
        _count(usage.get("output_tokens")),
        _count(reasoning),
    )


def codex_tokens(usage: Mapping[str, Any]) -> Tokens:
    """One Codex usage block. Its input already includes the cached part."""
    return (
        _count(usage.get("input_tokens")),
        _count(usage.get("cached_input_tokens")),
        _count(usage.get("cache_write_input_tokens")),
        _count(usage.get("output_tokens")),
        _count(usage.get("reasoning_output_tokens")),
    )


def pi_tokens(usage: Mapping[str, Any]) -> Tokens:
    """One OMP or Pi message's usage, which reports the cached part beside the input."""
    read, write = _count(usage.get("cacheRead")), _count(usage.get("cacheWrite"))
    return (
        _count(usage.get("input")) + read + write,
        read,
        write,
        _count(usage.get("output")),
        _count(usage.get("reasoningTokens") or usage.get("reasoning")),
    )


def opencode_tokens(usage: Mapping[str, Any]) -> Tokens:
    """One OpenCode message's tokens, which report cache and reasoning beside the rest."""
    cache = usage.get("cache")
    cache = cache if isinstance(cache, dict) else {}
    read, write = _count(cache.get("read")), _count(cache.get("write"))
    reasoning = _count(usage.get("reasoning"))
    return (
        _count(usage.get("input")) + read + write,
        read,
        write,
        _count(usage.get("output")) + reasoning,
        reasoning,
    )


class MessageFold:
    """What each record adds, given that one message can be stated by several records."""

    def __init__(self, recent: Iterable[tuple[str, Iterable[int]]] = ()) -> None:
        self._recent: dict[str, list[int]] = {
            str(key): [int(item) for item in values] for key, values in recent
        }

    def add(self, message_id: str, tokens: Tokens) -> tuple[bool, Tokens]:
        """``(is a new message, tokens not yet counted)``.

        A message without an id cannot be recognized again, so it always counts.
        """
        if not message_id:
            return True, tokens
        known = self._recent.pop(message_id, None)
        if known is None:
            self._recent[message_id] = list(tokens)
            while len(self._recent) > RECENT_MESSAGES:
                self._recent.pop(next(iter(self._recent)))
            return True, tokens
        merged = [max(old, new) for old, new in zip(known, tokens, strict=True)]
        self._recent[message_id] = merged
        added = [new - old for old, new in zip(known, merged, strict=True)]
        return False, (added[0], added[1], added[2], added[3], added[4])

    def dump(self) -> list[list[Any]]:
        return [[key, values] for key, values in self._recent.items()]


class ClaudeRunTotals:
    """A Claude conversation's running totals, for the live session record.

    The observer replays a transcript from its first byte on every attach, so it starts
    a fresh one of these per pass and the total is rebuilt rather than added to.
    """

    def __init__(self) -> None:
        self._fold = MessageFold()
        self.tokens: Tokens = (0, 0, 0, 0, 0)

    def add(self, message: Mapping[str, Any]) -> None:
        usage = message.get("usage")
        if not isinstance(usage, dict) or not usage:
            return
        _, added = self._fold.add(str(message.get("id") or ""), claude_tokens(usage))
        old = self.tokens
        self.tokens = (
            old[0] + added[0],
            old[1] + added[1],
            old[2] + added[2],
            old[3] + added[3],
            old[4] + added[4],
        )


# --- buckets and the turn clock ------------------------------------------------------


class _Ledger:
    """Additive hourly buckets."""

    def __init__(self) -> None:
        self.buckets: dict[Bucket, list[float]] = {}

    def _bucket(self, scope: str, at: float, model: str) -> list[float]:
        key = (scope, int(at // HOUR_SECONDS) * HOUR_SECONDS, model)
        return self.buckets.setdefault(key, [0.0] * len(MEASURES))

    def call(self, scope: str, at: float, model: str, tokens: Tokens, *, new: bool) -> None:
        bucket = self._bucket(scope, at, model)
        bucket[0] += 1 if new else 0
        for index, value in enumerate(tokens, start=1):
            bucket[index] += value

    def worked(self, scope: str, at: float, model: str, milliseconds: float) -> None:
        self._bucket(scope, at, model)[_WORKED] += milliseconds

    def rows(self) -> list[list[Any]]:
        return [
            [*key, *(int(value) for value in values[:_WORKED]), round(values[_WORKED], 1)]
            for key, values in sorted(self.buckets.items())
            if any(values)
        ]


@dataclass
class _Clock:
    """One agent's open turn, and the working time it has accrued so far."""

    scope: str
    open: bool = False
    #: The model said it was finished; only a new prompt or the harness's own duration
    #: record is expected next, and the wait for either is not work.
    stopped: bool = False
    last: float = 0.0
    model: str = ""
    accrued_ms: float = 0.0
    #: Time before the turn's first reply, held until that reply names the model.
    pending: dict[str, float] = field(default_factory=dict)

    def begin(self, at: float, model: str = "") -> None:
        self.open, self.stopped, self.last = True, False, at
        self.model, self.accrued_ms, self.pending = model, 0.0, {}

    def touch(self, ledger: _Ledger, at: float, model: str = "") -> None:
        """Account for the time since the previous record, to `model` when it is named."""
        if not self.open:
            return
        if model:
            self.model = model
        gap = at - self.last
        if 0 < gap <= IDLE_GAP_SECONDS:
            milliseconds = gap * 1000.0
            self.accrued_ms += milliseconds
            if self.model:
                ledger.worked(self.scope, self.last, self.model, milliseconds)
            else:
                hour = str(int(self.last // HOUR_SECONDS) * HOUR_SECONDS)
                self.pending[hour] = self.pending.get(hour, 0.0) + milliseconds
        self.last = max(self.last, at)
        if self.model and self.pending:
            for hour, milliseconds in self.pending.items():
                ledger.worked(self.scope, float(hour), self.model, milliseconds)
            self.pending = {}

    def close(self, ledger: _Ledger, reported_ms: Any = None) -> None:
        """End the turn; a duration the harness states replaces the accrued one."""
        if self.open and self.model and _count(reported_ms) > 0:
            ledger.worked(
                self.scope, self.last, self.model, float(reported_ms) - self.accrued_ms
            )
        self.begin(self.last)
        self.open = False

    def dump(self) -> dict[str, Any]:
        return dict(vars(self))


# --- dialect readers -----------------------------------------------------------------


class _Reader:
    """Folds one harness's records into a ledger. Subclasses implement `feed`."""

    def __init__(self, scope: str, state: Mapping[str, Any] | None = None) -> None:
        state = state or {}
        self.ledger = _Ledger()
        self.scope = str(state.get("scope") or scope)
        clock = state.get("clock")
        self.clock = _Clock(**clock) if isinstance(clock, dict) else _Clock(self.scope)
        self.fold = MessageFold(state.get("recent") or ())

    def feed(self, line: bytes) -> None:
        """Account for one complete record."""
        raise NotImplementedError

    def dump(self) -> dict[str, Any]:
        return {"scope": self.scope, "clock": self.clock.dump(), "recent": self.fold.dump()}


class _ClaudeReader(_Reader):
    def feed(self, line: bytes) -> None:
        # Substring tests first: most of a transcript is tool output, and decoding it
        # to find out it is not a reply would dominate the cost of a read.
        if b'"type":"assistant"' in line and b'"usage"' in line:
            record = _object(line)
            if record is not None and record.get("type") == "assistant":
                self._reply(record)
                return
        if b'"subtype":"turn_duration"' in line and b'"type":"system"' in line:
            record = _object(line)
            if record is not None and record.get("type") == "system":
                self.clock.close(self.ledger, record.get("durationMs"))
                return
        if b'"type":"user"' in line:
            self._user(line)

    def _reply(self, record: dict[str, Any]) -> None:
        message = record.get("message")
        at = _epoch(record.get("timestamp"))
        if at is None or not isinstance(message, dict):
            return
        # An inline subagent record sits inside the root's own turn, so it moves the
        # root's clock without renaming the root's model.
        inline = record.get("isSidechain") is True and self.scope == ROOT
        model = str(message.get("model") or "")
        named = "" if model == _SYNTHETIC_MODEL else model
        if not self.clock.open and not inline:
            self.clock.begin(at, named)
        self.clock.touch(self.ledger, at, "" if inline else named)
        if not inline:
            self.clock.stopped = message.get("stop_reason") in {"end_turn", "stop_sequence"}
        usage = message.get("usage")
        if not named or not isinstance(usage, dict) or not usage:
            return
        new, added = self.fold.add(str(message.get("id") or ""), claude_tokens(usage))
        self.ledger.call(SUBAGENT if inline else self.scope, at, named, added, new=new)

    def _user(self, line: bytes) -> None:
        # The record's own timestamp follows its message, whose tool output may quote
        # other timestamps, so the last one is the record's.
        stamps = _CLAUDE_STAMP.findall(line)
        at = _epoch(stamps[-1].decode("ascii", "replace")) if stamps else None
        if at is None:
            return
        if b'"tool_result"' in line:
            self.clock.touch(self.ledger, at)
            return
        if _CLAUDE_INTERRUPTED in line:
            self.clock.touch(self.ledger, at)
            self.clock.close(self.ledger)
            return
        if b'"isMeta":true' in line:
            # Text the CLI injected, such as a Stop hook's reply. It continues a turn
            # and never starts one.
            self.clock.touch(self.ledger, at)
            return
        if self.clock.open and not self.clock.stopped:
            self.clock.touch(self.ledger, at)
            return
        self.clock.begin(at)


class _CodexReader(_Reader):
    def __init__(self, scope: str, state: Mapping[str, Any] | None = None) -> None:
        super().__init__(scope, state)
        state = state or {}
        previous = state.get("previous")
        self.previous: list[int] | None = list(previous) if isinstance(previous, list) else None
        self.model = str(state.get("model") or "")

    def feed(self, line: bytes) -> None:
        # The envelope leads every record, so the type is in the first bytes and a
        # large payload is never searched or decoded for it.
        head = line[:260]
        stamp = _CODEX_STAMP.match(head)
        at = _epoch(stamp[1].decode("ascii", "replace")) if stamp else None
        if at is None:
            return
        if b'"type":"token_count"' in head:
            self.clock.touch(self.ledger, at)
            self._tokens(_payload(line), at)
        elif b'"type":"turn_context"' in head:
            self.model = str(_payload(line).get("model") or "") or self.model
            self.clock.touch(self.ledger, at, self.model)
        elif b'"type":"task_started"' in head:
            started = _payload(line).get("started_at")
            if isinstance(started, int | float) and at - started > COPIED_TURN_SECONDS:
                # A turn inherited from the parent: its time is the parent's.
                self.clock.close(self.ledger)
                return
            # The model is named by the turn_context that follows, so a turn that
            # changes it is not credited to the last turn's.
            self.clock.begin(at)
        elif b'"type":"task_complete"' in head or b'"type":"turn_aborted"' in head:
            self.clock.touch(self.ledger, at)
            self.clock.close(self.ledger, _payload(line).get("duration_ms"))
        else:
            self.clock.touch(self.ledger, at)

    def _tokens(self, payload: dict[str, Any], at: float) -> None:
        info = payload.get("info")
        if not isinstance(info, dict) or not self.model:
            return
        total = info.get("total_token_usage")
        last = info.get("last_token_usage")
        if not isinstance(total, dict):
            return
        running = codex_tokens(total)
        latest = codex_tokens(last) if isinstance(last, dict) else running
        previous, self.previous = self.previous, list(running)
        if previous is None or running[0] < previous[0] or running[3] < previous[3]:
            # A file's first count, or a counter that restarted: the running total
            # may carry another file's history, the latest call never does.
            added = latest
        else:
            deltas = [max(0, new - old) for old, new in zip(previous, running, strict=True)]
            added = (deltas[0], deltas[1], deltas[2], deltas[3], deltas[4])
        if any(added):
            # The same count is restated between calls; only a change is a call.
            self.ledger.call(self.scope, at, self.model, added, new=True)

    def dump(self) -> dict[str, Any]:
        return {**super().dump(), "previous": self.previous, "model": self.model}


class _PiReader(_Reader):
    """OMP and Pi, which share one session format."""

    def feed(self, line: bytes) -> None:
        if b'"type":"message"' not in line:
            return
        record = _object(line)
        message = record.get("message") if record is not None else None
        if record is None or record.get("type") != "message" or not isinstance(message, dict):
            return
        at = _epoch(record.get("timestamp"))
        if at is None:
            return
        role = message.get("role")
        if role == "user":
            if self.clock.open and not self.clock.stopped:
                self.clock.touch(self.ledger, at)
            else:
                self.clock.begin(at)
        elif role == "assistant":
            self._reply(record, message, at)
        else:
            self.clock.touch(self.ledger, at)

    def _reply(self, record: dict[str, Any], message: dict[str, Any], at: float) -> None:
        model = str(message.get("model") or "")
        if not self.clock.open:
            self.clock.begin(at, model)
        self.clock.touch(self.ledger, at, model)
        self.clock.stopped = message.get("stopReason") not in {"toolUse", None}
        usage = message.get("usage")
        if not model or not isinstance(usage, dict) or not usage:
            return
        new, added = self.fold.add(str(record.get("id") or ""), pi_tokens(usage))
        self.ledger.call(self.scope, at, model, added, new=new)


class _AgyReader(_Reader):
    def feed(self, line: bytes) -> None:
        record = _object(line)
        at = _epoch(record.get("created_at")) if record is not None else None
        if record is None or at is None:
            return
        if agy_records.is_user_prompt(record):
            self.clock.begin(at)
            return
        model = str(record.get("model") or "")
        self.clock.touch(self.ledger, at, model)
        usage = agy_records.token_usage(record)
        if usage is not None and model:
            tokens_in, tokens_out, cache_read = usage
            new, added = self.fold.add(
                agy_records.record_key(record),
                (tokens_in + cache_read, cache_read, 0, tokens_out, 0),
            )
            self.ledger.call(self.scope, at, model, added, new=new)
        if agy_records.is_final_response(record):
            self.clock.close(self.ledger)


#: By record format, not by harness: OMP and Pi write the same one.
_READERS: dict[str, Callable[[str, Mapping[str, Any] | None], _Reader]] = {
    "claude": _ClaudeReader,
    "codex": _CodexReader,
    "pi": _PiReader,
    "agy": _AgyReader,
}

#: Harnesses whose transcript is a file this module reads.
FILE_BACKENDS = frozenset(
    name
    for name, harness in HARNESSES.items()
    if harness.measurement_source == "transcript" and harness.transcript_dialect in _READERS
)
#: Formats whose live observer states a session's `tokens_in` as the whole prompt, so a
#: measured total may be written over it (`HistoryIndex.apply_measured_usage`).
WHOLE_PROMPT_DIALECTS = frozenset({"claude", "codex"})


def opencode_rows(messages: Iterable[Mapping[str, Any]]) -> list[list[Any]]:
    """Buckets of one OpenCode conversation, from `opencode_store.usage_messages`.

    A message states when it was created and completed, tool runs included, so working
    time is their sum and needs no clock.
    """
    ledger = _Ledger()
    for message in messages:
        times = message.get("time")
        usage = message.get("tokens")
        model = str(message.get("modelID") or "")
        if not isinstance(times, dict) or not model:
            continue
        created = _count(times.get("created"))
        if not created:
            continue
        at = created / 1000.0
        tokens = opencode_tokens(usage) if isinstance(usage, dict) else (0, 0, 0, 0, 0)
        if any(tokens):
            ledger.call(ROOT, at, model, tokens, new=True)
        ledger.worked(ROOT, at, model, max(0, _count(times.get("completed")) - created))
    return ledger.rows()


def _object(line: bytes) -> dict[str, Any] | None:
    try:
        record = json.loads(line)
    except ValueError:
        return None
    return record if isinstance(record, dict) else None


def _payload(line: bytes) -> dict[str, Any]:
    record = _object(line)
    payload = record.get("payload") if record is not None else None
    return payload if isinstance(payload, dict) else {}


# --- one file ------------------------------------------------------------------------


@dataclass(frozen=True)
class FileReading:
    """What one `measure_file` call read. `rows` add to what earlier calls returned."""

    #: ``[scope, hour, model, *MEASURES]``.
    rows: list[list[Any]]
    cursor: dict[str, Any]
    #: The file was read from its start, so earlier rows for it must be dropped first.
    replace: bool
    #: The byte budget ran out before the file did.
    more: bool
    bytes_read: int


def _head(path: Path, length: int) -> str:
    with transcript_files.open_binary(path) as handle:
        return hashlib.sha256(handle.read(length)).hexdigest()


def measure_file(
    path: Path,
    backend: str,
    *,
    scope: str = ROOT,
    cursor: Mapping[str, Any] | None = None,
    max_bytes: int | None = None,
) -> FileReading:
    """Read what `cursor` has not covered yet, up to about `max_bytes`.

    A cursor from another reader version, or for a file that is not the one it was
    taken from, is discarded and the file is read from the start. Raises `OSError` when
    the file cannot be read. Blocking: call it off the event loop.
    """
    offset, state = 0, None
    head_length, head = 0, ""
    if cursor and cursor.get("version") == READER_VERSION:
        head_length, head = int(cursor["head_length"]), str(cursor["head"])
        if _head(path, head_length) == head:
            offset, state = int(cursor["offset"]), cursor["state"]
    reader = _READERS[transcript_dialect(backend) or ""](scope, state)
    start = offset
    more = False
    with transcript_files.open_binary(path) as handle:
        if offset:
            # A file shorter than what was read is a rewritten one.
            handle.seek(offset - 1)
            if not handle.read(1):
                return measure_file(path, backend, scope=scope, max_bytes=max_bytes)
        # unsupervised-loop-ok: one pass over one file, ended by its end or the byte budget
        while True:
            line = handle.readline()
            if not line:
                break
            if not line.endswith(b"\n") and _object(line) is None:
                break  # still being written
            offset += len(line)
            reader.feed(line)
            if max_bytes is not None and offset - start >= max_bytes:
                more = True
                break
    if head_length < HEAD_BYTES:
        head_length = min(offset, HEAD_BYTES)
        head = _head(path, head_length)
    return FileReading(
        rows=reader.ledger.rows(),
        cursor={
            "version": READER_VERSION,
            "offset": offset,
            "head_length": head_length,
            "head": head,
            "state": reader.dump(),
        },
        replace=start == 0,
        more=more,
        bytes_read=offset - start,
    )
