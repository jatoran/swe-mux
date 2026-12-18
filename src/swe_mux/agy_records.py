"""The Antigravity CLI's transcript records, read once for every consumer.

agy writes `brain/<conversation>/.system_generated/logs/transcript_full.jsonl`, one
JSON object per step, append-only (measured over every conversation on the
development host, 2026-09-03 to 2026-11-20, agy 1.5.x). Every record carries
`step_index`, `source`, `type`, `status`, `created_at` (ISO, UTC, to the second),
and usually `content`. Two things about `step_index` are not what the name
promises, and both were seen in real conversations:

- it has gaps. A step the CLI never finished is never written: a tool call the
  operator refused on its permission dialog leaves its planner response with no
  result and the next prompt one step further on;
- it is reused. Rewinding the conversation to an earlier prompt writes the new
  records under the old indexes, below the ones they replace, so a file can hold
  steps `50, 51, 50, 51`. What is current is the later copy (`current_records`).

So a record is identified by its step *and* its timestamp (`record_key`), never by
its step alone. Five types exist:

- `USER_INPUT` (source `USER_EXPLICIT`): a prompt, wrapped in `<USER_REQUEST>`
  plus metadata blocks the CLI adds.
- `PLANNER_RESPONSE` (`MODEL`): one model call - `content`, `thinking`,
  `tool_calls[{name,args}]`, and sometimes `model`, `input_tokens`,
  `output_tokens`, `cache_read_tokens`.
- `GENERIC` (`MODEL`): one tool result, in call order. `status` `ERROR` carries
  `error`; `RUNNING` means the tool went on in a background task.
- `SYSTEM_MESSAGE` (`SYSTEM`): an instruction the CLI injected, never the user's.
- `ERROR_MESSAGE` (`SYSTEM`): the turn stopped on an error, named in `error`. The
  one measured is the operator's Esc while the model streams (`The stream was
  interrupted. ...`); the response that was streaming is never written.

A tool call carries no id, so a result is paired with its call by position: each
`GENERIC` answers the oldest call of the latest planner response still unanswered,
and a newer planner response retires whatever the older one left unanswered (the
gap case above). `call_id` synthesizes a stable id from the planner record and the
call's index, which is what every downstream reader keys on.

A planner response with no tool calls *and some content* is the agent's answer and
ends the turn, which is the CLI's own rule (its Stop hook reports
`terminationReason: NO_TOOL_CALL` for exactly that step). One with neither is not
an answer: it is the reasoning the CLI saved before the reply began streaming, and
is followed either by more of the turn or by an `ERROR_MESSAGE` (measured: every
final response in the corpus has content, and the only empty one preceded an
interrupt).

Pure and dependency-free, because three readers share it: the live observer
(`observation.py`), the Transcript view (`transcript_view.py`), and discovery.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

USER_INPUT = "USER_INPUT"
PLANNER_RESPONSE = "PLANNER_RESPONSE"
GENERIC = "GENERIC"
SYSTEM_MESSAGE = "SYSTEM_MESSAGE"
ERROR_MESSAGE = "ERROR_MESSAGE"
KNOWN_RECORD_TYPES = frozenset(
    {USER_INPUT, PLANNER_RESPONSE, GENERIC, SYSTEM_MESSAGE, ERROR_MESSAGE}
)

TRANSCRIPT_FILE_NAME = "transcript_full.jsonl"

_USER_REQUEST = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_RESULT_STAMP = re.compile(r"^(?:Created|Completed) At: .*$")
_EXIT_CODE = re.compile(r"(?:command|the command) exited with code (-?\d+)", re.IGNORECASE)
_STAMP_DIGITS = re.compile(r"\D")

# agy's argument names, mapped onto the keys `tool_evidence` reads. Measured from
# the local corpus: `run_command{CommandLine,Cwd}`, `view_file{AbsolutePath}`,
# `read_file{Path}`, `write_file{Path,Content}`, `edit_file{Path,Target,
# Replacement}`, `list_dir{DirectoryPath}`, `find_by_name{SearchDirectory,Pattern}`.
_ARGUMENT_KEYS = {
    "CommandLine": "command",
    "AbsolutePath": "file_path",
    "Path": "file_path",
    "TargetFile": "file_path",
    "DirectoryPath": "path",
    "SearchDirectory": "path",
    "SearchPath": "path",
    "Pattern": "pattern",
    "Query": "pattern",
    "Url": "url",
    "Content": "content",
    "CodeContent": "content",
    "Replacement": "new_string",
    "ReplacementContent": "new_string",
    "Target": "old_string",
}
# Annotations the CLI adds to every call for its own display, never the tool's input.
_DISPLAY_ARGUMENTS = frozenset({"toolAction", "toolSummary"})


def record_type(record: Mapping[str, Any]) -> str:
    return str(record.get("type") or "")


def is_user_prompt(record: Mapping[str, Any]) -> bool:
    return record_type(record) == USER_INPUT


def user_request_text(content: Any) -> str:
    """The words the user typed, without the metadata blocks the CLI appends."""
    text = str(content or "")
    match = _USER_REQUEST.search(text)
    return (match.group(1) if match else text).strip()


def tool_calls(record: Mapping[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """A planner response's calls as ``(name, args)``, in the order the CLI runs them."""
    if record_type(record) != PLANNER_RESPONSE:
        return []
    raw = record.get("tool_calls")
    if not isinstance(raw, list):
        return []
    calls: list[tuple[str, dict[str, Any]]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name") or "tool")
        args = item.get("args")
        calls.append((name, dict(args) if isinstance(args, Mapping) else {}))
    return calls


def record_key(record: Mapping[str, Any]) -> str:
    """What identifies one record: its step and when it was written.

    The step alone is not unique once a conversation has been rewound, and two
    writes of one step within the same second would need a rewind inside that
    second.
    """
    stamp = _STAMP_DIGITS.sub("", str(record.get("created_at") or ""))
    return f"{record.get('step_index')}-{stamp}"


def call_id(planner: Mapping[str, Any], index: int) -> str:
    """A stable id for one call of ``planner``, since the CLI writes none."""
    return f"agy-{record_key(planner)}-{index}"


def is_final_response(record: Mapping[str, Any]) -> bool:
    """The agent's answer: a planner response with content and no tool call."""
    return (
        record_type(record) == PLANNER_RESPONSE
        and not tool_calls(record)
        and bool(str(record.get("content") or "").strip())
    )


def error_outcome(record: Mapping[str, Any]) -> str:
    """How an `ERROR_MESSAGE` ended its turn: ``interrupted`` or ``error``."""
    text = f"{record.get('error') or ''} {record.get('content') or ''}".lower()
    return "interrupted" if "interrupted" in text else "error"


def step_index(record: Mapping[str, Any]) -> int | None:
    """A record's step, or None where the CLI wrote none. Not unique: see the module."""
    step = record.get("step_index")
    return step if isinstance(step, int) and not isinstance(step, bool) else None


def superseded_positions(records: Sequence[Mapping[str, Any]]) -> set[int]:
    """Positions in ``records`` that a later rewind took out of the conversation.

    A record whose step is not past the last live one rewrites history from that
    step on, so every live record at or after that step is superseded. A record with
    no integer step keeps its place and never rewinds anything. Linear in the
    records: each is superseded at most once.
    """
    superseded: set[int] = set()
    live: list[tuple[int, int]] = []  # (step, position) of live stepped records
    for position, record in enumerate(records):
        step = step_index(record)
        if step is None:
            continue
        while live and live[-1][0] >= step:
            superseded.add(live.pop()[1])
        live.append((step, position))
    return superseded


def current_records(records: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The records still in the conversation, in file order, after any rewind."""
    superseded = superseded_positions(records)
    return [record for position, record in enumerate(records) if position not in superseded]


def evidence_input(args: Mapping[str, Any]) -> dict[str, Any]:
    """A call's arguments under the keys the shared tool-evidence readers know."""
    normalized: dict[str, Any] = {}
    for key, value in args.items():
        if key in _DISPLAY_ARGUMENTS:
            continue
        normalized.setdefault(_ARGUMENT_KEYS.get(key, key), value)
    return normalized


def tool_summary(args: Mapping[str, Any]) -> str | None:
    """The CLI's own one-line label for a call, when it wrote one."""
    for key in ("toolSummary", "toolAction"):
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def result_text(record: Mapping[str, Any]) -> str:
    """A tool result's body without the `Created At`/`Completed At` stamp lines."""
    lines = str(record.get("content") or "").splitlines()
    return "\n".join(line for line in lines if not _RESULT_STAMP.match(line)).strip()


def result_failed(record: Mapping[str, Any]) -> bool:
    return str(record.get("status") or "") == "ERROR" or bool(record.get("error"))


def result_backgrounded(record: Mapping[str, Any]) -> bool:
    """The call returned while its work continues in a background task."""
    return str(record.get("status") or "") == "RUNNING"


def command_exit_code(text: str) -> int | None:
    match = _EXIT_CODE.search(text)
    return int(match.group(1)) if match else None


def token_usage(record: Mapping[str, Any]) -> tuple[int, int, int] | None:
    """``(input, output, cache_read)`` of one model call, or None when unreported.

    `input_tokens` excludes the cached prefix (measured: a follow-up call reports
    2181 input beside 6911 cache read against a 9092-token prompt), so the prompt
    size is their sum.
    """
    if record_type(record) != PLANNER_RESPONSE:
        return None
    if not any(key in record for key in ("input_tokens", "output_tokens", "cache_read_tokens")):
        return None
    return (
        _count(record.get("input_tokens")),
        _count(record.get("output_tokens")),
        _count(record.get("cache_read_tokens")),
    )


def _count(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def tail_turn_state(records: Iterable[Mapping[str, Any]]) -> str:
    """``open``, ``ended``, or ``unknown`` for a run of records in file order.

    A prompt opens a turn; a planner response with calls keeps it open until every
    call has a result, or until a newer planner response retires the ones left
    unanswered; a final response (`is_final_response`) or an `ERROR_MESSAGE` ends
    it. A `SYSTEM_MESSAGE`, and a planner response that is only reasoning, say
    nothing about the turn by themselves.
    """
    verdict = "unknown"
    pending = 0
    for record in records:
        kind = record_type(record)
        if kind == USER_INPUT:
            verdict, pending = "open", 0
        elif kind == PLANNER_RESPONSE:
            calls = len(tool_calls(record))
            if calls:
                verdict, pending = "open", calls
            elif is_final_response(record):
                verdict, pending = "ended", 0
            else:
                verdict = "open"
        elif kind == GENERIC:
            pending = max(0, pending - 1)
            verdict = "open"
        elif kind == ERROR_MESSAGE:
            verdict, pending = "ended", 0
    return "open" if pending else verdict
