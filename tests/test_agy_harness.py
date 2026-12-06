"""The Antigravity CLI (`agy`) integration, below the registry contracts.

The registry-wide suites (`test_harness_registry.py`, `test_harness_adapter_matrix.py`,
`test_detection_replay.py`, the reconcile and telemetry fixtures) cover what every
harness owes. This file covers what is particular to agy, each test against a shape
measured from agy 1.5.13 on 2026-11-20 rather than one assumed from another CLI:

- the hook translation (`agy_hooks.py`), including the `PreToolUse` hazard;
- the in-band run state (OSC 7501, `terminal_status.py`), which is the only report
  agy makes of a permission dialog or of a turn the operator stopped;
- the transcript records (`agy_records.py`), whose step indexes have gaps and are
  reused after a rewind;
- the per-session added workspace the adapter writes (`adapters/agy.py`).
"""

from __future__ import annotations

import base64
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from swe_mux import agy_records
from swe_mux.adapters.agy import (
    SESSIONS_DIRNAME,
    AgyAdapter,
    hooks_document,
    materialize_session_workspace,
    primary_workspace,
    retire_session_directory,
    summary_workspaces,
    transcript_native_id,
)
from swe_mux.adapters.base import SpawnOptions
from swe_mux.agy_hooks import HOOK_REPLY, INSTALLED_EVENTS, normalize
from swe_mux.harness import descriptor
from swe_mux.model_catalog import parse_models
from swe_mux.runtime_cwd import OscSignalParser
from swe_mux.session import pty_tail_explain, session_terminal_status_summary
from swe_mux.terminal_status import (
    TerminalStatus,
    hook_events_for_transition,
    parse_terminal_status,
)
from swe_mux.transcript_view import parse_transcript
from tests.support.detection_replay import DetectionReplay

CONV = "1fe9af09-477c-4083-894b-7a0fe0b8b409"


def _osc(state: str, kind: str | None = None, msg: str | None = None) -> str:
    """One OSC 7501 report, byte for byte as agy writes it."""
    parts = [f"state={state}"]
    if kind:
        parts.append(f"kind={kind}")
    parts.append("app=antigravity")
    if msg:
        parts.append("msg=" + base64.b64encode(msg.encode()).decode())
    return "\x1b]7501;" + ":".join(parts) + "\x07"


def _status(state: str, kind: str | None = None) -> TerminalStatus:
    return TerminalStatus(state=state, kind=kind, app="antigravity")


# --------------------------------------------------------------------------- #
# Hooks
# --------------------------------------------------------------------------- #


def _native(event: str, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "conversationId": CONV,
        "transcriptPath": f"C:\\brain\\{CONV}\\.system_generated\\logs\\transcript_full.jsonl",
        "artifactDirectoryPath": f"C:\\brain\\{CONV}",
        "workspacePaths": ["C:\\mux\\agy-sessions\\s1\\workspace", "D:\\PROJECTS\\demo"],
        "modelName": "gemini-4-neon-high",
        "lastUserInput": "Reply with exactly the single word: one",
        "hookEventName": event,
        "cwd": "C:\\mux\\agy-sessions\\s1\\workspace",
    }
    payload.update(extra)
    return payload


def test_pre_tool_use_is_never_installed() -> None:
    """agy reads a decision off `PreToolUse` stdout and denies the call on `{}`.

    Every hook mux installs prints `{}` before anything else, so installing this one
    would refuse every tool call the agent makes - measured, not inferred.
    """
    assert "PreToolUse" not in INSTALLED_EVENTS
    document = hooks_document("C:/py/python.exe", None)
    assert set(document) == {"swe-mux"}
    assert "PreToolUse" not in document["swe-mux"]
    assert set(document["swe-mux"]) == set(INSTALLED_EVENTS)
    assert HOOK_REPLY == "{}"


def test_hooks_document_matches_the_shape_agy_reads() -> None:
    group = hooks_document("C:/py/python.exe", Path("C:/mux/agy-sessions/s1/hook-identity.json"))[
        "swe-mux"
    ]
    # Tool events take matcher groups; lifecycle events a flat handler list.
    assert group["PostToolUse"][0]["matcher"] == "*"
    handler = group["PostToolUse"][0]["hooks"][0]
    assert handler["type"] == "command" and handler["timeout"] > 0
    assert handler["command"].split()[1:4] == ["-m", "swe_mux.hook_client", "agy.PostToolUse"]
    assert handler["command"].endswith("--identity C:/mux/agy-sessions/s1/hook-identity.json")
    stop = group["Stop"][0]
    assert stop["type"] == "command" and "agy.Stop" in stop["command"]
    # A quoted interpreter path never runs under agy's command runner.
    assert '"' not in stop["command"]


def test_session_start_and_first_invocation_become_the_ingress_events() -> None:
    hook_dir = "C:\\mux\\agy-sessions\\s1\\workspace"
    event, payload = normalize("SessionStart", _native("SessionStart"), hook_dir) or ("", {})
    assert event == "SessionStart"
    assert payload["session_id"] == CONV
    assert payload["model"] == "gemini-4-neon-high"
    # mux's own workspace is not the agent's, and the hook's cwd is mux's.
    assert payload["workspace_paths"] == ["D:\\PROJECTS\\demo"]
    assert "cwd" not in payload

    event, payload = normalize(
        "PreInvocation", _native("PreInvocation", invocationNum=0), hook_dir
    ) or ("", {})
    assert event == "UserPromptSubmit"
    assert payload["prompt"] == "Reply with exactly the single word: one"
    # Later model calls in the same turn are not prompts.
    assert normalize("PreInvocation", _native("PreInvocation", invocationNum=2), hook_dir) is None
    assert normalize("PostInvocation", _native("PostInvocation"), hook_dir) is None


def test_tool_and_stop_hooks_carry_their_measured_fields() -> None:
    call = {"id": "call_267958978646320858", "name": "run_command", "args": {"CommandLine": "x"}}
    event, payload = normalize("PostToolUse", _native("PostToolUse", toolCall=call)) or ("", {})
    assert event == "PostToolUse"
    assert payload["tool_use_id"] == "call_267958978646320858"
    assert payload["tool_input"] == {"CommandLine": "x"}
    event, payload = normalize(
        "PostToolUse", _native("PostToolUse", toolCall=call, error="denied")
    ) or ("", {})
    assert event == "PostToolUseFailure" and payload["error"] == "denied"
    event, payload = normalize(
        "Stop",
        _native(
            "Stop",
            terminationReason="NO_TOOL_CALL",
            fullyIdle=True,
            continuationActive=False,
            error="",
            executionNum=0,
        ),
    ) or ("", {})
    assert event == "Stop"
    assert payload["termination_reason"] == "NO_TOOL_CALL"
    assert payload["fully_idle"] is True and payload["error"] == ""


# --------------------------------------------------------------------------- #
# In-band run state (OSC 7501)
# --------------------------------------------------------------------------- #


def test_a_report_parses_and_its_message_decodes() -> None:
    status = parse_terminal_status(
        "state=blocked:kind=permission:app=antigravity:msg="
        + base64.b64encode(b"Approve Bash: echo probe-123").decode()
    )
    assert status == TerminalStatus(
        "blocked", "permission", "antigravity", "Approve Bash: echo probe-123"
    )
    assert status.summary == "state=blocked:kind=permission:app=antigravity"
    assert status.blocks_on_permission
    # The CLI's support query is not a report, and neither is garbage.
    assert parse_terminal_status("?") is None
    assert parse_terminal_status("state=:app=x") is None
    assert parse_terminal_status("state=done:app=antigravity:msg=!!notbase64").message is None


def test_the_parser_reads_reports_split_across_chunks() -> None:
    parser = OscSignalParser()
    report = _osc("blocked", "permission", "Approve Bash: echo x").encode()
    assert parser.feed(report[:9]) == []
    values = parser.feed(report[9:] + _osc("working").encode())
    assert [channel for channel, _value in values] == ["status", "status"]
    assert parser.status is not None and parser.status.state == "working"


@pytest.mark.parametrize(
    ("previous", "current", "expected"),
    [
        # The dialog is painted, then allowed.
        (_status("working"), _status("blocked", "permission"), ["approval_needed"]),
        (_status("blocked", "permission"), _status("working"), ["approval_resolved"]),
        # Esc on the dialog: no `done`, no Stop hook, no transcript record.
        (
            _status("blocked", "permission"),
            _status("idle"),
            ["approval_resolved", "task_complete"],
        ),
        # Esc while streaming.
        (_status("working"), _status("idle"), ["task_complete"]),
        # The ordinary end, which the Stop hook reports exactly.
        (_status("done"), _status("idle"), []),
        (_status("working"), _status("done"), []),
        # The start-up sign-in check that clears by itself.
        (None, _status("blocked", "auth"), []),
        (_status("blocked", "auth"), _status("idle"), []),
        (None, _status("idle"), []),
        (_status("idle"), _status("working"), []),
        # A repeated report is not a new dialog.
        (_status("blocked", "permission"), _status("blocked", "permission"), []),
    ],
)
def test_only_the_edges_nothing_else_reports_are_translated(
    previous: TerminalStatus | None, current: TerminalStatus, expected: list[str]
) -> None:
    translated = hook_events_for_transition(previous, current)
    assert [event for event, _payload in translated] == expected
    for event, payload in translated:
        if event == "task_complete":
            assert payload["outcome"] == "interrupted" and payload["will_continue"] is False
        if event == "approval_resolved":
            # Allowed and "No, cancel" both pass through `working`: not claimable.
            assert "approved" not in payload


def test_the_report_is_read_only_for_a_harness_that_declares_it() -> None:
    """A pane where some other program printed the sequence is never classified by it."""
    from types import SimpleNamespace

    parser = OscSignalParser()
    parser.feed(_osc("blocked", "permission").encode())
    agy = SimpleNamespace(record=SimpleNamespace(backend="agy"), osc_signals=parser)
    claude = SimpleNamespace(record=SimpleNamespace(backend="claude"), osc_signals=parser)
    assert session_terminal_status_summary(agy) == "state=blocked:kind=permission:app=antigravity"
    assert session_terminal_status_summary(claude) is None
    assert descriptor("claude").terminal_status_protocol is None


async def test_a_report_on_another_harness_pane_moves_nothing() -> None:
    replay = DetectionReplay("claude")
    await replay.step({"kind": "hook", "event": "UserPromptSubmit", "payload": {}})
    assert replay.session.record.state == "working"
    await replay.step({"kind": "osc", "data": _osc("blocked", "permission", "x")})
    await replay.step({"kind": "osc", "data": _osc("idle")})
    assert replay.session.record.state == "working"


async def test_a_late_tool_result_never_reopens_a_stopped_turn() -> None:
    """'No, cancel' writes the refused call's result as the turn stops, so the
    transcript delivers it after the in-band `idle` that closed the turn."""
    replay = DetectionReplay("agy")
    planner = _planner(1, "2026-11-21T05:52:24Z", tool_calls=_CALL)
    await replay.step({"kind": "hook", "event": "UserPromptSubmit", "payload": {}})
    await replay.step({"kind": "transcript", "record": _user(0, "run it"), "ts_offset": 0})
    await replay.step({"kind": "transcript", "record": planner, "ts_offset": 0})
    await replay.step({"kind": "osc", "data": _osc("blocked", "permission", "Approve Bash")})
    assert replay.session.record.state == "awaiting"
    await replay.step({"kind": "osc", "data": _osc("working") + _osc("idle")})
    assert replay.session.record.state == "idle"
    refused = {
        "step_index": 2,
        "source": "MODEL",
        "type": "GENERIC",
        "status": "ERROR",
        "error": 'permission check failed for unsandboxed "echo x": user denied permission',
        "created_at": "2026-11-21T05:52:27Z",
        "content": "Encountered error in step execution: user denied permission",
    }
    await replay.step({"kind": "transcript", "record": refused, "ts_offset": 0})
    assert replay.session.record.state == "idle"
    results = [item for item in replay.normalized if item["type"] == "tool_result"]
    assert results and results[-1]["success"] is False


async def test_a_final_response_read_after_the_stop_hook_closes_nothing_twice() -> None:
    """The Stop hook and the final planner response report one turn end, in either order.

    Measured live 2026-12-06: the hook landed 21 ms before the tailer read the final
    record. The record opened a second turn and closed it in the same pass, and the
    bus folded that close into the hook's, so delivery readiness was left holding a
    `turn_started` with no end - `root_agent_working` on an idle session, and a queued
    message that never delivered.
    """
    replay = DetectionReplay("agy")
    await replay.step({"kind": "hook", "event": "UserPromptSubmit", "payload": {}})
    await replay.step({"kind": "transcript", "record": _user(0, "run it"), "ts_offset": 0})
    planner = _planner(1, "2026-11-21T05:52:24Z", tool_calls=_CALL)
    await replay.step({"kind": "transcript", "record": planner, "ts_offset": 0})
    result = {**_RESULT, "source": "MODEL", "created_at": "2026-11-21T05:52:25Z"}
    await replay.step({"kind": "transcript", "record": result, "ts_offset": 0})
    # The answer streams for a while; the hook reports its end first.
    await replay.step({"kind": "timer", "seconds": 5})
    await replay.step(
        {"kind": "hook", "event": "Stop", "payload": {"termination_reason": "NO_TOOL_CALL"}}
    )
    assert replay.session.record.state == "idle"
    turns_before = replay.session.record.turn_seq
    final = _planner(3, "2026-11-21T05:52:30Z", content="Done.")
    await replay.step({"kind": "transcript", "record": final, "ts_offset": 0})

    assert replay.session.record.state == "idle"
    # No phantom turn: nothing re-marks the session unread or plays a second sound.
    assert replay.session.record.turn_seq == turns_before
    boundaries = [
        (item["type"], item["source"])
        for item in replay.normalized
        if item["type"] in {"turn_started", "turn_ended"}
    ]
    assert boundaries == [("turn_started", "hook"), ("turn_ended", "hook")]
    evaluation = replay.readiness.evaluate(replay.session)
    assert evaluation["evidence"]["root_phase"] == "ready"
    assert "root_agent_working" not in evaluation["reasons"]


async def _run_seed_behind_the_trust_dialog(replay: DetectionReplay) -> None:
    """The live sequence of a seeded agy spawn into an untrusted folder.

    Measured 2026-11-21 in the redeployed app: agy reported the trust dialog
    (`blocked:permission`, "Trust this folder?"), then ran the `-i` prompt while the
    dialog stayed up, and reported nothing further, so the turn ended on its
    transcript with the dialog still waiting.
    """
    await replay.step(
        {"kind": "osc", "data": _osc("blocked", "permission", "Trust this folder?")}
    )
    await replay.step({"kind": "timer", "seconds": 1.9})
    await replay.step({"kind": "hook", "event": "UserPromptSubmit", "payload": {}})
    await replay.step({"kind": "transcript", "record": _user(0, "reply"), "ts_offset": 0})
    final = _planner(1, "2026-11-21T06:43:37Z", content="AGY_LIVE_OK")
    await replay.step({"kind": "transcript", "record": final, "ts_offset": 0})


async def test_a_turn_that_ends_under_a_reported_dialog_leaves_it_awaiting() -> None:
    replay = DetectionReplay("agy")
    await _run_seed_behind_the_trust_dialog(replay)
    assert replay.session.record.state == "idle"
    for _ in range(4):
        await replay.step({"kind": "timer", "seconds": 5})
        await replay.step({"kind": "watchdog"})
    assert replay.session.record.state == "awaiting"
    assert replay.session.record.awaiting_reason == "approval"
    # Answering the dialog is the report leaving `blocked`, which the live edge
    # already translates; nothing else may clear it.
    await replay.step({"kind": "osc", "data": _osc("idle")})
    assert replay.session.record.state == "idle"
    await replay.step({"kind": "timer", "seconds": 30})
    await replay.step({"kind": "watchdog"})
    assert replay.session.record.state == "idle"


async def test_a_trust_dialog_at_launch_awaits_and_answering_it_returns_to_idle() -> None:
    """With no seed prompt nothing supersedes the live edge, so it raises the block
    itself; answering it with no turn running is idle, not a phantom turn."""
    replay = DetectionReplay("agy")
    await replay.step(
        {"kind": "osc", "data": _osc("blocked", "permission", "Trust this folder?")}
    )
    await replay.step({"kind": "timer", "seconds": 6})
    await replay.step({"kind": "watchdog"})
    assert replay.session.record.state == "awaiting"
    await replay.step({"kind": "osc", "data": _osc("idle")})
    assert replay.session.record.state == "idle"
    raised = [item for item in replay.normalized if item["type"] == "approval_needed"]
    assert len(raised) == 1


async def test_a_standing_block_is_raised_once_not_on_every_pass() -> None:
    replay = DetectionReplay("agy")
    await _run_seed_behind_the_trust_dialog(replay)
    for _ in range(12):
        await replay.step({"kind": "timer", "seconds": 5})
        await replay.step({"kind": "watchdog"})
    raised = [item for item in replay.normalized if item["type"] == "approval_needed"]
    assert len(raised) == 2  # the live edge's, and the one re-delivery


def test_the_screen_rules_read_the_report_before_the_footer() -> None:
    """agy's working footer says `esc to cancel`, which the generic dialog rule reads
    as a dialog; the report is ordered ahead of it."""
    working = pty_tail_explain(
        "esc to cancel  Gemini 4 Neon · high",
        backend="agy",
        osc_status="state=working:app=antigravity",
    )
    assert working["outcome"] == "working"
    blocked = pty_tail_explain(
        "Run this command?\n> 1. Yes", backend="agy", osc_status="state=blocked:kind=permission"
    )
    assert blocked["outcome"] == "approval"
    idle = pty_tail_explain("> \n? for shortcuts", backend="agy", osc_status="state=idle:app=a")
    assert idle["outcome"] == "idle"


# --------------------------------------------------------------------------- #
# Transcript records
# --------------------------------------------------------------------------- #


def _planner(step: int, created: str, **fields: Any) -> dict[str, Any]:
    return {
        "step_index": step,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "created_at": created,
        **fields,
    }


def _user(step: int, text: str, created: str = "2026-11-21T05:41:45Z") -> dict[str, Any]:
    return {
        "step_index": step,
        "source": "USER_EXPLICIT",
        "type": "USER_INPUT",
        "status": "DONE",
        "created_at": created,
        "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nx\n"
        "</ADDITIONAL_METADATA>",
    }


_CALL = [{"name": "run_command", "args": {"CommandLine": "echo x", "toolSummary": "Echo"}}]
_RESULT = {"step_index": 2, "type": "GENERIC", "status": "DONE", "content": "x"}


def test_a_reasoning_only_planner_response_does_not_end_the_turn() -> None:
    """Measured: the one planner record with neither content nor a call preceded an
    interrupted stream, while every final response in the corpus has content."""
    thinking = _planner(1, "2026-11-21T05:41:46Z", thinking="Initial plan")
    assert not agy_records.is_final_response(thinking)
    assert agy_records.tail_turn_state([_user(0, "essay"), thinking]) == "open"
    error = {
        "step_index": 2,
        "source": "SYSTEM",
        "type": "ERROR_MESSAGE",
        "error": "The stream was interrupted. Please continue the task you were working on.",
    }
    assert agy_records.tail_turn_state([_user(0, "essay"), thinking, error]) == "ended"
    assert agy_records.error_outcome(error) == "interrupted"
    assert agy_records.error_outcome({"type": "ERROR_MESSAGE", "error": "quota"}) == "error"
    final = _planner(3, "2026-11-21T05:41:56Z", content="after")
    assert agy_records.is_final_response(final)
    assert agy_records.tail_turn_state([_user(0, "x"), final]) == "ended"


def test_a_newer_planner_response_retires_an_unanswered_call() -> None:
    """A refused call is never written, so its step index is simply skipped."""
    records = [
        _user(0, "find it"),
        _planner(7, "2026-09-03T19:12:15Z", tool_calls=_CALL),
        _planner(9, "2026-09-03T19:12:16Z", tool_calls=_CALL),
        _RESULT,
        _planner(11, "2026-09-03T19:12:18Z", content="found"),
    ]
    assert agy_records.tail_turn_state(records) == "ended"
    assert agy_records.tail_turn_state(records[:3]) == "open"


def test_a_rewound_step_is_a_different_record() -> None:
    """Rewinding writes new records under the old step indexes, below the old ones."""
    first = _planner(51, "2026-09-03T19:12:57Z", content="a", tool_calls=_CALL)
    again = _planner(51, "2026-09-03T19:13:50Z", content="b", tool_calls=_CALL)
    assert agy_records.record_key(first) != agy_records.record_key(again)
    assert agy_records.call_id(first, 0) != agy_records.call_id(again, 0)
    assert agy_records.call_id(first, 0) == agy_records.call_id(dict(first), 0)
    records = [
        _user(49, "brainstorm a"),
        _user(50, "conference", "2026-09-03T19:12:57Z"),
        first,
        _user(50, "company-only", "2026-09-03T19:13:50Z"),
        again,
        _user(52, "next", "2026-09-03T19:14:00Z"),
    ]
    assert agy_records.superseded_positions(records) == {1, 2}
    assert [r.get("content") for r in agy_records.current_records(records)][-2:] == [
        "b",
        records[-1]["content"],
    ]


def test_the_transcript_view_drops_the_rewound_branch(tmp_path: Path) -> None:
    path = tmp_path / "transcript_full.jsonl"
    records = [
        _user(0, "first question", "2026-09-03T19:12:00Z"),
        _planner(1, "2026-09-03T19:12:01Z", content="first answer"),
        _user(0, "edited question", "2026-09-03T19:13:00Z"),
        _planner(1, "2026-09-03T19:13:01Z", content="edited answer"),
    ]
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    messages = parse_transcript(path, "agy")
    texts = [block["text"] for m in messages for block in m["content"] if block["type"] == "text"]
    assert texts == ["edited question", "edited answer"]


def test_call_arguments_map_onto_the_shared_evidence_keys() -> None:
    mapped = agy_records.evidence_input(
        {
            "CommandLine": "pytest",
            "AbsolutePath": "D:\\x.py",
            "Content": "def add(a, b): return a + b\n",
            "toolAction": "Running",
            "toolSummary": "Run tests",
        }
    )
    assert mapped == {
        "command": "pytest",
        "file_path": "D:\\x.py",
        "content": "def add(a, b): return a + b\n",
    }


def test_usage_reports_input_beside_the_cached_prefix() -> None:
    record = _planner(
        1, "2026-11-21T05:44:52Z", input_tokens=2152, output_tokens=38, cache_read_tokens=6947
    )
    assert agy_records.token_usage(record) == (2152, 38, 6947)
    assert agy_records.token_usage(_planner(1, "x")) is None
    assert agy_records.user_request_text(_user(0, "hello")["content"]) == "hello"


async def test_context_is_measured_without_an_adapter_instance() -> None:
    """The window is agy's measured table, read by the observer itself.

    It used to be asked of the session's adapter, which a replay and a reconcile do
    not have, so agy's first live telemetry canary measured tokens and reported a
    context window of 0. The records are the shape that run wrote.
    """
    replay = DetectionReplay("agy")
    await replay.step({"kind": "transcript", "record": _user(0, "read it"), "ts_offset": 0})
    await replay.step(
        {
            "kind": "transcript",
            "record": _planner(
                1,
                "2026-11-21T06:12:38Z",
                model="gemini-4-neon-high",
                input_tokens=9036,
                cache_read_tokens=0,
                output_tokens=205,
                tool_calls=_CALL,
            ),
            "ts_offset": 0,
        }
    )
    await replay.step(
        {
            "kind": "transcript",
            "record": _planner(
                3,
                "2026-11-21T06:12:43Z",
                model="gemini-4-neon-high",
                input_tokens=2365,
                cache_read_tokens=6979,
                output_tokens=26,
                content="PHASE2_CANARY_OK",
            ),
            "ts_offset": 0,
        }
    )
    record = replay.session.record
    assert record.model == "gemini-4-neon-high"
    assert record.context_window == 1_048_576
    assert record.context_pct == pytest.approx((2365 + 6979) / 1_048_576)
    assert (record.tokens_in, record.tokens_out, record.tokens_cache_read) == (11401, 231, 6979)


def test_the_model_catalog_reads_agy_models_output() -> None:
    catalog = descriptor("agy").model_selection
    assert catalog is not None and catalog.catalog is not None
    text = (
        "gemini-4-neon-high\tGemini 4 Neon (High)\n"
        "claude-opus-5-5\tClaude Opus 5.5\n"
        "not a model line\n"
    )
    assert parse_models(catalog.catalog, text) == ("gemini-4-neon-high", "claude-opus-5-5")


def test_the_composer_estimate_uses_agys_measured_keys() -> None:
    """Ctrl+C keeps an agy draft and one Ctrl+U kills one line, so neither is a clear;
    the declared burst is (measured with the submitted prompt as the oracle)."""
    from swe_mux.composer_input import classify_composer_write

    agy = descriptor("agy")

    def kind(data: str, harness: Any = agy) -> str:
        return classify_composer_write(
            data,
            False,
            harness.composer_clear_keys,
            harness.composer_newline,
            harness.interrupt_clears_composer,
        ).kind

    assert not agy.interrupt_clears_composer
    assert kind("\x03") == "none"
    assert kind("\x15") == "none"
    assert kind(agy.composer_clear_keys) == "clear"
    assert kind("\x1b\r") == "edit"
    # Every harness measured before agy does discard on Ctrl+C.
    assert kind("\x03", descriptor("claude")) == "clear"


# --------------------------------------------------------------------------- #
# Adapter: the per-session added workspace
# --------------------------------------------------------------------------- #


def _options(tmp_path: Path, **extra: Any) -> SpawnOptions:
    return SpawnOptions(
        cwd=tmp_path / "work",
        session_id="s1",
        hook_url="http://127.0.0.1:8765/api/hooks/s1",
        hook_secret="hook-secret",
        mcp_token="mcp-token",
        **extra,
    )


def test_spawn_points_agy_at_the_session_workspace(tmp_path: Path) -> None:
    adapter = AgyAdapter(
        "agy", data_dir=tmp_path, mcp_url="http://127.0.0.1:8765/mcp", hook_executable="py"
    )
    spec = adapter.spawn_spec("s1", _options(tmp_path))
    workspace = tmp_path / SESSIONS_DIRNAME / "s1" / "workspace"
    assert list(spec.argv) == ["--add-dir", str(workspace)]
    agents = workspace / ".agents"
    hooks = json.loads((agents / "hooks.json").read_text(encoding="utf-8"))
    assert "--identity" in hooks["swe-mux"]["Stop"][0]["command"]
    # agy does not expand `${VAR}`, so the token is in the file, owner-only.
    mcp = json.loads((agents / "mcp_config.json").read_text(encoding="utf-8"))
    assert mcp["mcpServers"]["mux"]["headers"]["Authorization"] == "Bearer mcp-token"
    # The credentials sit beside the workspace, outside what the model is shown.
    identity = json.loads(
        (tmp_path / SESSIONS_DIRNAME / "s1" / "hook-identity.json").read_text(encoding="utf-8")
    )
    assert identity["secret"] == "hook-secret"
    assert not (workspace / "hook-identity.json").exists()
    resume = adapter.resume_spec(CONV, _options(tmp_path))
    assert list(resume.argv)[:2] == ["--conversation", CONV]
    assert adapter.session_env("s1") == {"AGY_CLI_OSC7501": "on"}


def test_launch_clean_adds_no_workspace(tmp_path: Path) -> None:
    adapter = AgyAdapter("agy", data_dir=tmp_path, instrument=False, hook_executable="py")
    assert list(adapter.spawn_spec("s1", _options(tmp_path)).argv) == []
    assert not (tmp_path / SESSIONS_DIRNAME).exists()


def test_a_withdrawn_token_retires_the_mcp_file_rather_than_keeping_it(tmp_path: Path) -> None:
    directory = tmp_path / SESSIONS_DIRNAME / "s1"
    kwargs: dict[str, Any] = {"hook_executable": "py", "identity": None, "skill": False}
    materialize_session_workspace(directory, mcp_url="http://x/mcp", mcp_token="t", **kwargs)
    workspace = materialize_session_workspace(directory, mcp_url=None, mcp_token=None, **kwargs)
    assert not (workspace / ".agents" / "mcp_config.json").exists()
    assert (directory / ".trash" / "mcp_config.json").is_file()


def test_the_session_skill_is_delivered_into_the_added_workspace(tmp_path: Path) -> None:
    workspace = materialize_session_workspace(
        tmp_path / "s1",
        hook_executable="py",
        identity=None,
        mcp_url=None,
        mcp_token=None,
        skill=True,
    )
    assert (workspace / ".agents" / "skills" / "swe-mux" / "SKILL.md").is_file()


def test_cleanup_moves_the_session_directory_to_trash(tmp_path: Path) -> None:
    root = tmp_path / SESSIONS_DIRNAME
    (root / "s1").mkdir(parents=True)
    (root / "s1" / "hook-identity.json").write_text("{}", encoding="utf-8")
    destination = retire_session_directory(root, "s1")
    assert destination == tmp_path / ".trash" / SESSIONS_DIRNAME / "s1"
    assert (destination / "hook-identity.json").is_file()
    assert not (root / "s1").exists()
    assert retire_session_directory(root, "s1") is None


def test_the_conversation_directory_comes_from_agys_own_index(tmp_path: Path) -> None:
    store = tmp_path / "conversation_summaries.db"
    connection = sqlite3.connect(store)
    connection.execute(
        "CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY,"
        " workspace_uris TEXT, parent_conversation_id TEXT)"
    )
    connection.executemany(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?)",
        [
            (
                CONV,
                json.dumps(
                    [
                        "file:///C:/Users/me/.mux/agy-sessions/s1/workspace",
                        "file:///D:/PROJECTS/my%20demo",
                    ]
                ),
                "",
            ),
            ("child", json.dumps(["file:///D:/PROJECTS/demo"]), CONV),
        ],
    )
    connection.commit()
    connection.close()
    workspaces = summary_workspaces(tmp_path, CONV)
    assert workspaces == [
        "C:\\Users\\me\\.mux\\agy-sessions\\s1\\workspace",
        "D:\\PROJECTS\\my demo",
    ]
    assert primary_workspace(workspaces) == "D:\\PROJECTS\\my demo"
    assert summary_workspaces(tmp_path, "child") == []
    assert summary_workspaces(tmp_path, "absent") is None


def test_a_transcript_path_names_its_conversation() -> None:
    path = Path("C:/h/.gemini/antigravity-cli/brain") / CONV / ".system_generated/logs"
    assert transcript_native_id(path / "transcript_full.jsonl") == CONV
    assert transcript_native_id(path / "transcript.jsonl") is None
    assert (
        transcript_native_id(
            Path("C:/brain/not-a-uuid/.system_generated/logs/transcript_full.jsonl")
        )
        is None
    )
