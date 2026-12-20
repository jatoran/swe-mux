"""Forking a Codex conversation, at a chosen turn or exactly where it stands.

`codex fork` opens the copy in a terminal and takes no point, so it could only branch an
idle session from now. Codex's own app server offers the same fork as a request,
`thread/fork`, and that one takes a turn and does not care what the source is doing.
Measured on codex-cli 0.178.0, 2026-12-18, on copies of real conversations:

- **The source is only read.** A conversation cut off in the middle of a tool call was
  forked and its file was byte-identical afterwards.
- **With no turn named, an unfinished turn is kept.** Codex marks it interrupted in the
  copy, so the agent that opens it sees what it had done and that it was stopped. That is
  what lets an agent branch itself, which it can only ever ask for mid-turn.
- **A named turn is honoured or refused.** An unknown id and a turn that is still running
  each came back as an error. A CLI too old to know the field would ignore it and copy
  everything, which is what `MINIMUM_VERSION` and the read-back are for.
- **The copy refers to its parent.** A paginated fork holds a reference to the parent's
  file rather than its messages (`codex_history.py`), so deleting the parent breaks it.
- **It inherits the parent's model and permissions.** They are stored with the thread.

`deferGoalContinuation` is always sent. A conversation with an active goal would
otherwise start working in the app server, in a fork nobody has opened.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import __version__, cli_version, codex_history, transcript_files
from .fork_rpc import ForkConnection
from .transcript_fork import ForkOutcome, ForkRefused
from .ui_messages import ui_message

log = logging.getLogger(__name__)

#: The first release line carrying `lastTurnId`, `deferGoalContinuation` and forks of
#: paginated conversations together (read from the tagged protocol sources).
MINIMUM_VERSION = (0, 146, 0)
#: One deadline over starting the server and making the fork. Measured 0.7 to 2.1 s.
FORK_TIMEOUT_SECONDS = 45.0
#: How long the fork's own file may take to appear once Codex has named it.
FILE_WAIT_SECONDS = 3.0
FILE_POLL_SECONDS = 0.05

_TURN_ENDS = frozenset({"task_complete", "turn_aborted"})


@dataclass(frozen=True, slots=True)
class _Turn:
    turn_id: str
    ended: bool


def fork_conversation(
    *,
    executable: str,
    command: Sequence[str] | None,
    data_home: Path,
    source_path: Path,
    conversation_id: str,
    cut_offset: int | None,
    cwd: Path,
) -> ForkOutcome:
    """Fork ``conversation_id`` after the turn holding ``cut_offset``, or all of it.

    ``cut_offset`` is a byte offset on a record boundary, in the coordinates
    `codex_history` reads the conversation in. ``None`` copies the conversation as it
    stands, including a turn that is still running.

    ``command`` starts the CLI without the batch shim npm installs it behind, and is None
    when ``executable`` needs no such help. Blocking; run it on a worker thread.
    """
    resolved = _supported_executable(executable)
    turn = None if cut_offset is None else _finished_turn_at(source_path, cut_offset)
    started = time.monotonic()
    log.info(
        "codex fork starting source=%s through_turn=%s cwd=%s", conversation_id, turn or "-", cwd
    )
    with ForkConnection(
        [*(command or [resolved]), "app-server"],
        cwd=cwd,
        timeout_seconds=FORK_TIMEOUT_SECONDS,
        env={"CODEX_HOME": str(data_home)},
    ) as connection:
        connection.call(
            "initialize",
            {
                "clientInfo": {"name": "swe_mux", "title": "swe-mux", "version": __version__},
                # `excludeTurns` and `deferGoalContinuation` are refused without this.
                "capabilities": {"experimentalApi": True},
            },
        )
        connection.notify("initialized")
        answer = connection.call(
            "thread/fork",
            {
                "threadId": conversation_id,
                "cwd": str(cwd),
                "excludeTurns": True,
                "deferGoalContinuation": True,
                **({"lastTurnId": turn} if turn else {}),
            },
        )
        # Read back while the server is up: it writes the file, and has not been told to
        # leave until the block ends.
        fork_id, path = _named_fork(answer, conversation_id)
        _wait_for(path)
    _verify(path, fork_id, conversation_id, turn)
    raw = path.read_bytes()
    log.info(
        "codex fork made source=%s fork=%s through_turn=%s bytes=%d duration_ms=%.0f",
        conversation_id,
        fork_id,
        turn or "-",
        len(raw),
        (time.monotonic() - started) * 1000,
    )
    return ForkOutcome(
        conversation_id=fork_id,
        path=path,
        records_written=raw.count(b"\n"),
        records_dropped=0,
        attachments_copied=0,
        bytes_written=len(raw),
    )


def _supported_executable(executable: str) -> str:
    """The real Codex to run, refused when it is too old to fork this way."""
    probed = cli_version.probe(executable)
    if probed is None:
        raise ForkRefused("cli_missing", ui_message("codex_fork.missing"))
    wanted = ".".join(str(part) for part in MINIMUM_VERSION)
    token = probed.token
    if token is None or tuple(int(part) for part in token.split(".")) < MINIMUM_VERSION:
        log.info("codex fork refused version=%s minimum=%s", token, wanted)
        raise ForkRefused(
            "cli_too_old",
            ui_message("codex_fork.too_old", version=token or "?", minimum=wanted),
        )
    return probed.executable


def _named_fork(answer: dict[str, Any], conversation_id: str) -> tuple[str, Path]:
    thread = answer.get("thread")
    thread = thread if isinstance(thread, dict) else {}
    fork_id, path = str(thread.get("id") or ""), str(thread.get("path") or "")
    if not fork_id or not path or fork_id == conversation_id:
        # The source's own id would put a second writer on a live conversation.
        raise ForkRefused("fork_failed", ui_message("fork_rpc.no_conversation"))
    return fork_id, Path(path)


def _wait_for(path: Path) -> None:
    deadline = time.monotonic() + FILE_WAIT_SECONDS
    while not path.is_file():
        if time.monotonic() >= deadline:
            log.warning("codex fork never wrote its file path=%s", path)
            raise ForkRefused("fork_unverified", ui_message("codex_fork.unverified"))
        time.sleep(FILE_POLL_SECONDS)


def _verify(path: Path, fork_id: str, conversation_id: str, turn: str | None) -> None:
    """Refuse a copy that is not of this conversation, or does not end at ``turn``.

    A refused copy stays in Codex's own list and is named in the log rather than
    deleted: it is a complete conversation, in another program's store.
    """
    try:
        meta = codex_history.metadata(path)
        turns = _turns(path) if turn else []
    except OSError as exc:
        log.warning("codex fork could not be read back fork=%s error=%s", fork_id, exc)
        raise ForkRefused("fork_unverified", ui_message("codex_fork.unverified")) from exc
    if meta.get("id") != fork_id or meta.get("forked_from_id") != conversation_id:
        log.warning(
            "codex fork names another conversation fork=%s id=%s forked_from=%s wanted=%s",
            fork_id,
            meta.get("id"),
            meta.get("forked_from_id"),
            conversation_id,
        )
        raise ForkRefused("fork_unverified", ui_message("codex_fork.unverified"))
    if turn and (not turns or turns[-1].turn_id != turn):
        log.warning(
            "codex fork ended at the wrong turn fork=%s last_turn=%s wanted=%s",
            fork_id,
            turns[-1].turn_id if turns else None,
            turn,
        )
        raise ForkRefused("fork_point_ignored", ui_message("codex_fork.point_ignored"))


def _finished_turn_at(path: Path, cut_offset: int) -> str:
    """The id of the turn ``cut_offset`` falls in, refused while that turn is running."""
    try:
        turns = _turns(path, through=cut_offset)
    except OSError as exc:
        raise ForkRefused(
            "source_unreadable", ui_message("codex_fork.unreadable", detail=exc)
        ) from exc
    if not turns:
        raise ForkRefused("empty_prefix", ui_message("codex_fork.empty"))
    if not turns[-1].ended:
        raise ForkRefused("turn_unfinished", ui_message("codex_fork.turn_unfinished"))
    return turns[-1].turn_id


def _turns(path: Path, *, through: int | None = None) -> list[_Turn]:
    """The conversation's surviving turns, up to the one holding the byte ``through``.

    A rolled-back turn is still in the file and no longer in the conversation, so it is
    taken off the end exactly as Codex does. A turn is over once it says so or another
    begins.
    """
    turns: list[_Turn] = []
    for end, payload in _turn_records(path):
        kind = payload.get("type")
        past_cut = through is not None and end > through
        if kind == "task_started":
            if turns:
                turns[-1] = _Turn(turns[-1].turn_id, True)
            if past_cut:
                break
            turns.append(_Turn(str(payload.get("turn_id") or ""), False))
        elif kind in _TURN_ENDS:
            if turns and payload.get("turn_id") in {None, turns[-1].turn_id}:
                turns[-1] = _Turn(turns[-1].turn_id, True)
            if past_cut:
                break
        elif kind == "thread_rolled_back" and not past_cut:
            count = payload.get("num_turns")
            if isinstance(count, int) and not isinstance(count, bool) and count > 0:
                del turns[max(0, len(turns) - count) :]
    return turns


def _turn_records(path: Path) -> Iterator[tuple[int, dict[str, Any]]]:
    """Every turn marker with the offset it ends at, reading only those records.

    Line by line and decoding next to none of them: a Codex conversation reaches
    hundreds of megabytes, nearly all of it tool output.
    """
    base = 0
    for source, length in codex_history.segments(path):
        with transcript_files.open_binary(source) as handle:
            while (offset := handle.tell()) < length:
                line = handle.readline(length - offset)
                head = line[:400]
                if b'"event_msg"' not in head or not (
                    b'"task_' in head or b'"turn_aborted"' in head or b'"thread_rolled_' in head
                ):
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue  # the record Codex is still writing
                payload = record.get("payload") if isinstance(record, dict) else None
                if isinstance(payload, dict):
                    yield base + offset + len(line), payload
        base += length
