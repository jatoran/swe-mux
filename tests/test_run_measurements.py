"""A session's model and usage must be read whenever its transcript names them.

Two independent failures left agents reading `model: null`, `model_status:
"pending"` and zero tokens for a whole run on 2026-12-19, while the run's own
transcript named the model on every reply:

- Claude Code has been adding bookkeeping record types beside the conversation
  one or two a release since 2.1.272 (2026-09-15), and none was ever recognized.
  By December they were ~40% of a busy session's records and over a third of a
  short worker's opening, so the parser went `degraded` - often before the first
  reply - and a degraded parser withholds every measurement.
- A fresh Codex pane follows its rollout provisionally for the second or so until
  a hook proves it is its own, and `turn_context` - the one record naming the
  model, written once per turn at its start - lands inside that second. It was
  withheld and then never read again, because confirmation keeps the observer
  going past it.

These tests pin both fixes and the repair of runs that already ended unmeasured.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from swe_mux.event_bus import EventBus
from swe_mux.models import SessionRecord
from swe_mux.observation import (
    CLAUDE_BOOKKEEPING_RECORDS,
    PARSER_DEGRADE_MIN_EVENTS,
    PARSER_DEGRADE_UNKNOWN_RATIO,
    _claude,
    _codex,
    _record_parser_observation,
    classify_transcript_event,
    harvest_transcript_measurements,
    rejudge_parser_counts,
    release_withheld_attribution,
)
from swe_mux.reconcile import summarize_transcript
from swe_mux.session import SessionManager
from tests.support.detection_replay import ReplaySession

#: The record mix of one real scheduled Opus worker on Claude Code 2.1.353
#: (10369516, 2026-12-19), by type: the session whose model never left "pending".
#: `cost-state`, `relocated` and `worktree-state` come from two sibling runs.
#: The rest of `CLAUDE_BOOKKEEPING_RECORDS` is in `OTHER_MEASURED_TYPES`.
MEASURED_CLAUDE_MIX = {
    "assistant": 163,
    "attachment": 145,
    "user": 87,
    "data-flow-records": 72,
    "api-request": 71,
    "api-request-blob": 45,
    "mode": 43,
    "permission-mode": 43,
    "session-owner": 43,
    "api-request-route": 43,
    "atis-latch": 43,
    "last-prompt": 42,
    "ai-title": 41,
    "call-started": 40,
    "file-history-delta": 10,
    "tools-used": 9,
    "api-request-shape": 3,
    "file-history-snapshot": 2,
    "system": 2,
    "cost-state": 1,
    "relocated": 1,
    "worktree-state": 1,
}

#: Found by scanning every Claude transcript written since 2026-11-15 for a type
#: the vocabulary did not know, with how many records of each that scan saw.
OTHER_MEASURED_TYPES = {
    "custom-title": 9453,
    "agent-name": 9037,
    "derived-from": 2416,
    "data-flow-incomplete": 357,
    "continued-in": 1,
}

#: A short Sonnet worker's records up to its first reply, in file order (45755a42,
#: 2.1.348, 2026-12-16): the shape that never reported a model at all, because 14
#: of these 39 were unknown and the gate closed before the reply arrived.
SHORT_WORKER_OPENING = [
    "last-prompt", "mode", "permission-mode", "session-owner", "tools-used",
    "api-request-route", "file-history-snapshot", "attachment", "attachment",
    "file-history-snapshot", "atis-latch", "user", *["attachment"] * 8,
    "data-flow-records", *["attachment"] * 5, "api-request-shape", "api-request-blob",
    "api-request-blob", "api-request", "last-prompt", "mode", "permission-mode",
    "session-owner", "atis-latch", "api-request-route", "ai-title", "tools-used",
    "data-flow-records",
]  # fmt: skip


def record(backend: str) -> SessionRecord:
    return SessionRecord(
        "mux-id", "worker", "default", backend, "native-id", ".", f"{backend}.exe", []
    )


def opus_reply(output_tokens: int) -> dict[str, Any]:
    return {
        "type": "assistant",
        "message": {
            "model": "claude-opus-5-5",
            "content": [{"type": "tool_use", "id": f"t{output_tokens}", "name": "Bash"}],
            "usage": {
                "input_tokens": 3,
                "cache_read_input_tokens": 40_000,
                "cache_creation_input_tokens": 1_000,
                "output_tokens": output_tokens,
            },
        },
    }


def test_every_record_type_of_the_measured_claude_run_is_recognized() -> None:
    unknown = [
        kind
        for kind in MEASURED_CLAUDE_MIX
        if not classify_transcript_event("claude", {"type": kind})[0]
    ]
    assert unknown == []
    assert CLAUDE_BOOKKEEPING_RECORDS <= set(MEASURED_CLAUDE_MIX) | set(OTHER_MEASURED_TYPES), (
        "every bookkeeping type is one a real transcript was measured writing"
    )
    assert all(
        classify_transcript_event("claude", {"type": kind})[0] for kind in OTHER_MEASURED_TYPES
    )


async def test_a_short_worker_reports_its_model_from_its_first_reply() -> None:
    old_vocabulary_unknown = [
        kind for kind in SHORT_WORKER_OPENING if kind in CLAUDE_BOOKKEEPING_RECORDS
    ]
    assert len(SHORT_WORKER_OPENING) >= PARSER_DEGRADE_MIN_EVENTS
    assert len(old_vocabulary_unknown) / len(SHORT_WORKER_OPENING) >= PARSER_DEGRADE_UNKNOWN_RATIO

    session = cast(Any, ReplaySession("claude"))
    session.record.parser_status = "watching"
    events = EventBus()
    for kind in SHORT_WORKER_OPENING:
        recognized, signature = classify_transcript_event("claude", {"type": kind})
        await _record_parser_observation(session, events, recognized, signature)
    await _claude(session, opus_reply(37), events)

    assert session.record.parser_status == "ready"
    assert (session.record.model, session.record.tokens_out) == ("claude-opus-5-5", 37)


def test_the_measured_mix_would_have_degraded_the_parser_without_the_bookkeeping_types() -> None:
    """The reason the vocabulary matters: the gate is a ratio, and these records
    alone are well past it, so this is the failure and not a coincidence."""
    total = sum(MEASURED_CLAUDE_MIX.values())
    bookkeeping = sum(MEASURED_CLAUDE_MIX.get(kind, 0) for kind in CLAUDE_BOOKKEEPING_RECORDS)
    assert total >= PARSER_DEGRADE_MIN_EVENTS
    assert bookkeeping / total >= PARSER_DEGRADE_UNKNOWN_RATIO


async def test_a_claude_run_writing_bookkeeping_records_keeps_publishing_its_model() -> None:
    session = cast(Any, ReplaySession("claude"))
    session.record.parser_status = "watching"
    events = EventBus()
    # The first records a fresh scheduled run writes, before its first reply.
    for kind in ("session-owner", "api-request-route", "data-flow-records", "atis-latch"):
        recognized, signature = classify_transcript_event("claude", {"type": kind})
        await _record_parser_observation(session, events, recognized, signature)
    for kind, count in MEASURED_CLAUDE_MIX.items():
        for _ in range(count):
            recognized, signature = classify_transcript_event("claude", {"type": kind})
            await _record_parser_observation(session, events, recognized, signature)

    await _claude(session, opus_reply(161), events)

    assert session.record.parser_status == "ready"
    assert session.record.parser_unknown_events == 0
    assert session.record.model == "claude-opus-5-5"
    assert session.record.tokens_in == 41_003
    assert session.record.tokens_out == 161
    assert session.record.measurement_source == "claude-transcript"

    await _claude(session, opus_reply(900), events)
    assert session.record.tokens_out == 161 + 900, "what the run spent, not its last reply"
    assert session.record.tokens_in == 2 * 41_003
    assert session.record.context_pct == 41_003 / session.record.context_window, (
        "the context is the newest request alone"
    )


def test_counts_an_older_build_reached_are_rejudged_under_todays_vocabulary() -> None:
    """The counters ride a session-preserving restart. Left alone, verdicts from
    before the vocabulary caught up put the session straight back into `degraded`
    on its first live record."""
    claude = record("claude")
    claude.parser_events_seen = 576
    claude.parser_unknown_events = 372
    claude.parser_unknown_signatures = {
        "claude:data-flow-records": 72,
        "claude:api-request": 71,
        "claude:atis-latch": 43,
        "claude:session-owner": 42,
        "claude:api-request-route": 42,
        "claude:api-request-blob": 45,
        "claude:call-started": 40,
        "claude:tools-used": 9,
        "claude:api-request-shape": 3,
        "claude:not-a-real-record": 5,
    }

    moved = rejudge_parser_counts(claude)

    assert moved == 367
    assert claude.parser_events_seen == 943
    assert claude.parser_unknown_events == 5
    assert claude.parser_unknown_signatures == {"claude:not-a-real-record": 5}


def test_codex_signatures_are_rejudged_by_their_payload_as_well_as_their_envelope() -> None:
    codex = record("codex")
    codex.parser_unknown_events = 7
    codex.parser_unknown_signatures = {
        "codex:future_outer:item_completed": 4,
        "codex:future_outer:<none>": 3,
    }

    assert rejudge_parser_counts(codex) == 4
    assert codex.parser_unknown_signatures == {"codex:future_outer:<none>": 3}
    assert (codex.parser_events_seen, codex.parser_unknown_events) == (4, 3)


def test_a_signature_from_another_harness_is_left_alone() -> None:
    claude = record("claude")
    claude.parser_unknown_events = 2
    claude.parser_unknown_signatures = {"codex:session_meta:<none>": 2}
    assert rejudge_parser_counts(claude) == 0
    assert claude.parser_unknown_signatures == {"codex:session_meta:<none>": 2}


def provisional_codex() -> Any:
    return cast(
        Any,
        SimpleNamespace(
            record=record("codex"),
            transcript_provisional=True,
            publish_update=lambda: None,
        ),
    )


TURN_CONTEXT = {
    "type": "turn_context",
    "payload": {"model": "gpt-6.3-astra", "effort": "high", "turn_id": "turn-1"},
}
TOKEN_COUNT = {
    "type": "event_msg",
    "payload": {
        "type": "token_count",
        "info": {
            "total_token_usage": {"input_tokens": 25_000, "output_tokens": 470},
            "last_token_usage": {"total_tokens": 60_000},
            "model_context_window": 400_000,
        },
    },
}


async def test_a_codex_model_read_while_provisional_is_applied_on_confirmation() -> None:
    session = provisional_codex()
    events = EventBus()
    await _codex(session, TURN_CONTEXT, events)
    await _codex(session, TOKEN_COUNT, events)
    assert session.record.model is None, "a guess publishes no attribution"
    assert session.record.tokens_in == 0

    session.transcript_provisional = False
    assert release_withheld_attribution(session) is True

    assert session.record.model == "gpt-6.3-astra"
    assert (session.record.tokens_in, session.record.tokens_out) == (25_000, 470)
    assert session.record.measurement_source == "codex-transcript"
    assert release_withheld_attribution(session) is False, "released once"


async def test_withheld_attribution_is_never_released_while_still_a_guess() -> None:
    session = provisional_codex()
    await _codex(session, TURN_CONTEXT, EventBus())
    assert release_withheld_attribution(session) is False
    assert session.record.model is None


async def test_the_hook_confirmation_applies_the_withheld_model(tmp_path: Path) -> None:
    """The live order on 2026-12-19: bound provisionally at 03:40:00, the only
    `turn_context` read at 03:40:01, and the SessionStart hook confirmed the file
    within the same second."""
    rollout = tmp_path / "rollout-abc123.jsonl"
    rollout.write_text("{}\n", encoding="utf-8")
    session = provisional_codex()
    session.transcript_path = rollout
    session.record.native_session_id = "abc123"
    session.adapter = SimpleNamespace(
        transcript_native_id=lambda path: Path(path).stem.split("-")[-1]
    )
    session.tasks = set()
    await _codex(session, TURN_CONTEXT, EventBus())

    manager = cast(Any, SessionManager.__new__(SessionManager))

    async def session_promoted(_record: Any, _path: str) -> None:
        return None

    async def emit(_event_type: str, **_payload: Any) -> None:
        return None

    manager.history = SimpleNamespace(session_promoted=session_promoted)
    manager.events = SimpleNamespace(emit=emit)
    await SessionManager._resolve_provisional_transcript(manager, session)

    assert session.transcript_provisional is False
    assert session.record.model == "gpt-6.3-astra"


def write_jsonl(path: Path, records: list[dict[str, Any]]) -> Path:
    path.write_text("".join(json.dumps(item) + "\n" for item in records), encoding="utf-8")
    return path


def test_an_ended_claude_run_is_measured_from_its_transcript_as_live(tmp_path: Path) -> None:
    transcript = write_jsonl(
        tmp_path / "run.jsonl",
        [
            {"type": "session-owner"},
            {"type": "api-request-route"},
            {"type": "user", "message": {"content": "go"}},
            opus_reply(161),
            {"type": "data-flow-records", "records": []},
            {"type": "atis-latch"},
            {
                "type": "assistant",
                "isSidechain": True,
                "message": {"model": "claude-haiku-5-5", "usage": {"output_tokens": 9}},
            },
            opus_reply(700),
        ],
    )
    ended = record("claude")

    figures = harvest_transcript_measurements(ended, transcript)

    assert figures is not None
    assert figures["model"] == "claude-opus-5-5", "a subagent's reply is not the root's model"
    assert (figures["tokens_in"], figures["tokens_out"]) == (2 * 41_003, 161 + 700)
    assert figures["context_pct"] == 41_003 / figures["context_window"]
    assert figures["measurement_source"] == "claude-transcript"
    assert ended.model is None, "the harvest reads the record and never writes it"


def test_a_transcript_the_parser_would_call_drift_is_not_measured(tmp_path: Path) -> None:
    transcript = write_jsonl(
        tmp_path / "drift.jsonl",
        [opus_reply(10)] + [{"type": "some-future-record"}] * PARSER_DEGRADE_MIN_EVENTS,
    )
    assert harvest_transcript_measurements(record("claude"), transcript) is None


def test_an_ended_codex_run_is_measured_including_its_turn_context_model(
    tmp_path: Path,
) -> None:
    rollout = write_jsonl(
        tmp_path / "rollout.jsonl",
        [
            {"type": "session_meta", "payload": {"id": "abc", "cwd": "."}},
            TURN_CONTEXT,
            TOKEN_COUNT,
        ],
    )
    figures = harvest_transcript_measurements(record("codex"), rollout)
    assert figures is not None
    assert figures["model"] == "gpt-6.3-astra"
    assert (figures["tokens_in"], figures["tokens_out"]) == (25_000, 470)


def test_a_codex_subagent_rollout_is_not_measured_as_a_root_run(tmp_path: Path) -> None:
    rollout = write_jsonl(
        tmp_path / "child.jsonl",
        [
            {"type": "session_meta", "payload": {"id": "c", "parent_thread_id": "p"}},
            TURN_CONTEXT,
            TOKEN_COUNT,
        ],
    )
    assert harvest_transcript_measurements(record("codex"), rollout) is None


def test_the_codex_backfill_summary_reads_the_turn_context_model(tmp_path: Path) -> None:
    rollout = write_jsonl(tmp_path / "rollout.jsonl", [TURN_CONTEXT, TOKEN_COUNT])
    assert summarize_transcript(rollout, "codex")["model"] == "gpt-6.3-astra"


async def test_an_adopted_ended_run_left_unmeasured_is_repaired(tmp_path: Path) -> None:
    transcript = write_jsonl(tmp_path / "run.jsonl", [opus_reply(161)])
    ended = record("claude")
    ended.state = "exited"
    ended.agent_run_id = "run-1"
    session = cast(
        Any,
        SimpleNamespace(
            record=ended,
            transcript_path=transcript,
            transcript_provisional=False,
            tasks=set(),
            publish_update=lambda: None,
        ),
    )
    written: list[tuple[str | None, int]] = []
    emitted: Counter[str] = Counter()

    async def update_agent_summary(row: SessionRecord) -> None:
        written.append((row.model, row.tokens_out))

    async def emit(event_type: str, **_payload: Any) -> None:
        emitted[event_type] += 1

    manager = cast(Any, SessionManager.__new__(SessionManager))
    manager.history = SimpleNamespace(update_agent_summary=update_agent_summary)
    manager.events = SimpleNamespace(emit=emit)

    SessionManager._queue_unmeasured_run_repair(manager, session)
    (task,) = session.tasks
    await task

    assert (ended.model, ended.tokens_out) == ("claude-opus-5-5", 161)
    assert written == [("claude-opus-5-5", 161)]
    assert emitted["run_measurements_repaired"] == 1


def test_a_measured_or_unowned_run_is_not_reread() -> None:
    manager = cast(Any, SessionManager.__new__(SessionManager))
    measured = record("claude")
    measured.model = "claude-opus-5-5"
    measured.measurement_source = "claude-transcript"
    for row, path, provisional in (
        (measured, Path("x"), False),
        (record("claude"), None, False),
        (record("codex"), Path("x"), True),
        (record("shell"), Path("x"), False),
    ):
        session = SimpleNamespace(
            record=row, transcript_path=path, transcript_provisional=provisional, tasks=set()
        )
        SessionManager._queue_unmeasured_run_repair(manager, cast(Any, session))
        assert session.tasks == set()
