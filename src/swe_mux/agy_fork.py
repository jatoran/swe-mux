"""Forking an Antigravity CLI conversation at a chosen turn.

agy keeps a conversation in its own database (`conversations/<id>.db`, binary step
payloads) and writes `transcript_full.jsonl` as a log of it. Writing a fork the way mux
does for Claude is therefore not possible: a transcript prefix is not a conversation agy
can open. agy makes the fork instead, through `session/fork` on its ACP server
(`acp_fork.py`), and this module owns what is particular to agy about it. Measured on
agy 1.6.0, 2026-12-18, against copies of real conversations under a scratch home:

- **The cut is a whole turn.** The request names a step (`step-<n>`), and agy keeps
  everything up to the next prompt, whichever step of the turn was named. So mux offers a
  cut only where a turn has finished (`transcript_view._agy_open_turns`).
- **A request agy does not understand forks everything, without an error.** The point
  travels in a vendor field, `_meta.jetbrains.air.fork.messageId`; three other spellings
  of it each returned a complete copy. So the new conversation is read back and refused
  unless it ends inside the turn that was asked for.
- **The source is not disturbed.** It was forked while open in a terminal and while
  running a turn, kept its steps, and finished that turn.
- **The new conversation has no transcript.** agy logs only what happens after the fork,
  and its own `/fork` command does the same, so every reader mux has would show a branch
  that starts mid-conversation. The inherited records are written there before the pane
  opens; agy appended to that file and built its own log chunks from it.

Versions below `MINIMUM_VERSION` are refused before anything is started. Forking at a
step arrived in 1.5.28, and until 1.5.29 starting the ACP server could resume unrelated
interrupted conversations in the background (agy's changelog).
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import acp_fork, agy_records, cli_version
from .transcript_fork import FORK_MAX_SOURCE_BYTES, ForkOutcome, ForkRefused
from .ui_messages import ui_message

log = logging.getLogger(__name__)

MINIMUM_VERSION = (1, 5, 29)
#: One deadline over starting the server and making the fork. Measured 0.7 to 2.2 s.
FORK_TIMEOUT_SECONDS = 45.0


@dataclass(frozen=True, slots=True)
class TurnCut:
    """One finished turn to fork after, and the records that make it up."""

    #: The last live step at or before the cut, which is how agy is told the turn.
    step: int
    #: The first step of the next turn, or None when this is the newest.
    next_turn_step: int | None
    #: Every live record through the end of the turn: its step and its line.
    records: tuple[tuple[int | None, bytes], ...]


def transcript_file(data_home: Path, conversation_id: str) -> Path:
    """Where agy logs one conversation, whether or not the file exists yet."""
    return (
        data_home
        / "brain"
        / conversation_id
        / ".system_generated"
        / "logs"
        / agy_records.TRANSCRIPT_FILE_NAME
    )


def fork_conversation(
    *,
    executable: str,
    data_home: Path,
    source_path: Path,
    conversation_id: str,
    cut_offset: int,
    cwd: Path,
) -> ForkOutcome:
    """Fork ``conversation_id`` after the turn holding ``cut_offset``.

    ``cut_offset`` is a byte offset into ``source_path`` on a record boundary, as every
    cut mux makes is. Blocking; run it on a worker thread.
    """
    resolved = _supported_executable(executable)
    cut = read_cut(source_path, cut_offset)
    log.info(
        "agy fork starting source=%s step=%d next_turn_step=%s cwd=%s",
        conversation_id,
        cut.step,
        cut.next_turn_step,
        cwd,
    )
    fork_id = acp_fork.request_fork(
        [resolved, "acp", "--disable-telemetry"],
        cwd=cwd,
        conversation_id=conversation_id,
        meta={"jetbrains": {"air": {"fork": {"messageId": f"step-{cut.step}"}}}},
        timeout_seconds=FORK_TIMEOUT_SECONDS,
    )
    last_step = _verified_last_step(data_home, fork_id, cut)
    path = transcript_file(data_home, fork_id)
    records, size = _write_inherited_records(path, cut, last_step)
    log.info(
        "agy fork made source=%s fork=%s last_step=%d records=%d bytes=%d",
        conversation_id,
        fork_id,
        last_step,
        records,
        size,
    )
    return ForkOutcome(
        conversation_id=fork_id,
        path=path,
        records_written=records,
        records_dropped=0,
        attachments_copied=0,
        bytes_written=size,
    )


def _supported_executable(executable: str) -> str:
    """The real agy to run, refused when its version cannot fork safely."""
    probed = cli_version.probe(executable)
    if probed is None:
        raise ForkRefused("cli_missing", ui_message("agy_fork.missing"))
    wanted = ".".join(str(part) for part in MINIMUM_VERSION)
    token = probed.token
    if token is None or tuple(int(part) for part in token.split(".")) < MINIMUM_VERSION:
        log.info("agy fork refused version=%s minimum=%s", token, wanted)
        raise ForkRefused(
            "cli_too_old",
            ui_message("agy_fork.too_old", version=token or "?", minimum=wanted),
        )
    return probed.executable


def read_cut(source_path: Path, cut_offset: int) -> TurnCut:
    """The turn a byte offset falls in, and every live record through its end.

    A rewind leaves the records it replaced in the file, under step numbers the new ones
    reuse, so only live records may name the step or be inherited.
    """
    try:
        size = source_path.stat().st_size
        if size > FORK_MAX_SOURCE_BYTES:
            raise ForkRefused("source_too_large", ui_message("agy_fork.too_large"))
        raw = source_path.read_bytes()
    except OSError as exc:
        raise ForkRefused(
            "source_unreadable", ui_message("agy_fork.unreadable", detail=exc)
        ) from exc
    lines: list[bytes] = []
    ends: list[int] = []
    records: list[dict[str, Any]] = []
    offset = 0
    for line in raw.splitlines(keepends=True):
        offset += len(line)
        # An unterminated last line is a record agy is still writing.
        record = _decode(line) if line.endswith(b"\n") else None
        if record is not None:
            lines.append(line)
            ends.append(offset)
            records.append(record)
    superseded = agy_records.superseded_positions(records)
    live = [index for index in range(len(records)) if index not in superseded]
    step: int | None = None
    next_turn_step: int | None = None
    kept: list[tuple[int | None, bytes]] = []
    for index in live:
        record = records[index]
        number = agy_records.step_index(record)
        if ends[index] > cut_offset:
            if agy_records.is_user_prompt(record):
                next_turn_step = number
                break
        elif number is not None:
            step = number
        kept.append((number, lines[index]))
    if step is None:
        raise ForkRefused("empty_prefix", ui_message("agy_fork.empty"))
    return TurnCut(step=step, next_turn_step=next_turn_step, records=tuple(kept))


def _decode(line: bytes) -> dict[str, Any] | None:
    try:
        record = json.loads(line)
    except ValueError:
        return None
    return record if isinstance(record, dict) else None


def _verified_last_step(data_home: Path, fork_id: str, cut: TurnCut) -> int:
    """The last step of the conversation agy made, refused unless it is the turn asked for.

    A refused fork stays in agy's own conversation list. It is named in the log rather
    than deleted: it is a complete conversation, in another program's store.
    """
    store = data_home / "conversations" / f"{fork_id}.db"
    last: int | None = None
    try:
        connection = sqlite3.connect(f"file:{store.as_posix()}?mode=ro", uri=True, timeout=5.0)
        try:
            row = connection.execute("SELECT MAX(idx) FROM steps").fetchone()
        finally:
            connection.close()
        last = row[0] if row and isinstance(row[0], int) else None
    except sqlite3.Error as exc:
        log.warning("agy fork could not be read back fork=%s error=%s", fork_id, exc)
    if last is None:
        raise ForkRefused("fork_unverified", ui_message("agy_fork.unverified"))
    if last < cut.step or (cut.next_turn_step is not None and last >= cut.next_turn_step):
        log.warning(
            "agy fork ended at the wrong step fork=%s last_step=%d wanted=%d next_turn_step=%s",
            fork_id,
            last,
            cut.step,
            cut.next_turn_step,
        )
        raise ForkRefused("fork_point_ignored", ui_message("agy_fork.point_ignored"))
    return last


def _write_inherited_records(path: Path, cut: TurnCut, last_step: int) -> tuple[int, int]:
    """Write the records the fork inherited as the start of its transcript.

    Verbatim, so a record keeps the identity it has in the source. A failure costs the
    branch its earlier messages in mux and nothing in agy, which reads its own database,
    so it is logged rather than raised. A transcript that is already there is agy's own
    and is left alone.
    """
    if path.exists():
        log.info("agy fork already has a transcript path=%s", path)
        return 0, 0
    inherited = [line for step, line in cut.records if step is None or step <= last_step]
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_bytes(b"".join(inherited))
        os.replace(temporary, path)
    except OSError:
        log.exception("agy fork transcript could not be written path=%s", path)
        temporary.unlink(missing_ok=True)
        return 0, 0
    return len(inherited), sum(len(line) for line in inherited)
