"""A hand-built Codex rollout, in the record shapes codex-cli 0.178.0 writes.

Every reply is written twice, as a `response_item` and as an `event_msg`, and every turn
opens with context Codex injects as a user `response_item`, because a reader that gets
either wrong offers the wrong places to fork.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

THREAD = "01a280cb-562f-7b70-885a-55920b0ee352"
INJECTED = "<environment_context>x</environment_context>"


def event(kind: str, **payload: Any) -> dict[str, Any]:
    return {
        "timestamp": "2026-12-16T21:38:59.328Z",
        "type": "event_msg",
        "payload": {"type": kind, **payload},
    }


def item(kind: str, **payload: Any) -> dict[str, Any]:
    return {
        "timestamp": "2026-12-16T21:38:59.328Z",
        "type": "response_item",
        "payload": {"type": kind, **payload},
    }


def meta(thread: str = THREAD, **extra: Any) -> dict[str, Any]:
    return {
        "timestamp": "2026-12-16T21:38:59.328Z",
        "type": "session_meta",
        "payload": {"id": thread, "session_id": thread, "history_mode": "paginated", **extra},
    }


def said(text: str) -> list[dict[str, Any]]:
    return [
        item("message", role="assistant", content=[{"type": "output_text", "text": text}]),
        event("agent_message", message=text),
    ]


def opened(turn: str, prompt: str) -> list[dict[str, Any]]:
    """A turn up to the point where the agent starts working on ``prompt``."""
    return [
        event("task_started", turn_id=turn),
        item(
            "message",
            role="user",
            content=[{"type": "input_text", "text": INJECTED}],
        ),
        item("message", role="user", content=[{"type": "input_text", "text": prompt}]),
        event("user_message", message=prompt),
    ]


def worked(call: str) -> list[dict[str, Any]]:
    return [
        item("function_call", name="shell", call_id=call, arguments="{}"),
        item("function_call_output", call_id=call, output="ok"),
    ]


def finished(turn: str) -> list[dict[str, Any]]:
    return [event("task_complete", turn_id=turn)]


def encode(records: list[dict[str, Any]]) -> bytes:
    return b"".join(
        json.dumps(record, separators=(",", ":")).encode("utf-8") + b"\n" for record in records
    )


def mid_turn() -> list[dict[str, Any]]:
    """Two finished turns, and a third stopped at a tool call nobody has answered yet."""
    return [
        meta(),
        *opened("turn-1", "Find the bug"),
        *said("Looking."),
        *worked("call-1"),
        *said("It is in the parser."),
        *finished("turn-1"),
        *opened("turn-2", "Fix it"),
        *said("Fixed."),
        *finished("turn-2"),
        *opened("turn-3", "Now branch yourself"),
        *said("Branching."),
        item("function_call", name="request_spawn", call_id="call-2", arguments="{}"),
    ]


def rollout_path(home: Path, thread: str = THREAD) -> Path:
    return home / "sessions" / "2026" / "12" / "16" / f"rollout-2026-12-16T15-38-59-{thread}.jsonl"


def write_rollout(
    home: Path, records: list[dict[str, Any]] | None = None, thread: str = THREAD
) -> Path:
    path = rollout_path(home, thread)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(encode(mid_turn() if records is None else records))
    return path
