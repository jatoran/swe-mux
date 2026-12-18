"""Branching a conversation into a new session, whoever asked for it.

Two callers: the Branch button (`routes/branch.py`) and an agent's
`request_spawn(branch_from=…)` (`session_continuation.py`). They differ in who may ask,
where the pane goes, and whether it starts with a prompt. What a branch *is* may not
differ between them, because the second happens with nobody watching.

The source conversation is only read. Its pane, when it has one, keeps its conversation,
its identity and its run, and may be mid-turn, waiting on an approval, or ended. So may a
conversation with no pane at all, which is what a History row names.

Four strategies (`harness.BranchStrategy`), and they differ in who makes the copy:

- ``transcript_fork`` (Claude) is mux's own: it writes a new conversation file.
- ``acp_fork`` (Antigravity) and ``app_server_fork`` (Codex) have the CLI copy it, through
  a server of its own that mux starts for the one request.
- ``cli_fork`` is `codex fork`, for a Codex too old for the app server's. It opens the copy
  itself, takes no point, and is the only one that needs the source pane to be ready.

Every one is proved before it is handed back (`spawn_probe.py`). A CLI that refuses the
conversation it was given exits *after* the spawn that announced success, so an unproved
branch reaches its reader as a grey pane and no message.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import conversation_index, session_titles
from .conversation_fork import PointFork, fork_at
from .harness import (
    assigns_conversation_id,
    branch_strategy,
    branches_from_message,
    branches_whole,
    descriptor,
    has_observable_transcript,
)
from .prompt_queue import stage_seed_argv
from .spawn_probe import SpawnFailure, spawn_settled
from .transcript_fork import ForkRefused, ForkUnsupported
from .transcript_repair import resolve_row_transcript
from .transcript_view import (
    CONVERSATION_MAX_LIMIT,
    CutPoint,
    conversation_is_readable,
    cut_points_from,
    latest_cut,
    resolve_cut_offset,
)
from .ui_messages import error_text, ui_message

log = logging.getLogger(__name__)

# How long a freshly spawned sibling must stay alive before it counts as up. The
# failure this measures killed a pane 1.3s after spawn, so the window has to clear it.
BRANCH_SIBLING_SETTLE_SECONDS = 3.0
# Reading the conversation to list its branch points competes with nothing, but it
# parses a whole transcript and must not be able to hold a request open.
BRANCH_POINTS_TIMEOUT_SECONDS = 20.0
# How much of the cut message is kept on the branch's lineage edge. Enough to
# recognise which turn it was, and short enough that a lineage row never becomes a
# second copy of a conversation in a table that is not a transcript store.
BRANCH_CUT_EXCERPT_CHARS = 200

#: The cut of a branch made from where the conversation stands, as opposed to one made
#: before or after a message somebody picked.
MODE_NOW = "now"

# The fork refusals that mean this CLI cannot be asked, as opposed to would not.
_CANNOT_ASK = frozenset({"cli_too_old", "fork_unavailable"})

# A branch ordinal already carried by a name, so branching a branch does not stack
# prefixes into `B1-B2-B1-…`. The subject is what the operator recognises; the ordinal
# is bookkeeping and only the newest one is worth the width.
_BRANCH_NAME_ORDINAL = re.compile(r"^B\d+-")


class BranchRefused(Exception):
    """A branch that was not made, with the reason its asker sees."""

    def __init__(
        self, code: str, message: str, *, status: int = 409, detail: dict[str, Any] | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.detail = detail or {}

    def payload(self) -> dict[str, Any]:
        return {"error": self.message, "code": self.code, **self.detail}


class ConversationUnreadable(Exception):
    """No branch points can be read here, and ``reason`` says which way."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class BranchSource:
    """The conversation to branch, from a pane or from a History row."""

    backend: str
    #: The id the CLI knows the conversation by.
    conversation_id: str
    #: The id its file is proved against, which the transcript observer may have moved.
    native_id: str | None
    transcript_path: Path | None
    #: The directory the branch opens in: where the source runs.
    cwd: str
    project: Any
    project_id: str
    run_id: str
    name: str
    auto_named: bool
    #: The pane the source is open in, or None for a conversation without one.
    session: Any | None = None

    @property
    def label(self) -> str:
        """What a log line calls it."""
        return str(self.session.record.id) if self.session is not None else self.run_id


@dataclass(frozen=True, slots=True)
class BranchOutcome:
    session: Any
    strategy: str
    #: What was cut and where. None for a `cli_fork`, which reports neither.
    fork: dict[str, Any] | None
    #: The prompt a `before` cut left out, for its author to send differently.
    seed_text: str | None
    attempts: int

    @property
    def conversation_id(self) -> str | None:
        return conversation_id_of(self.session)


def conversation_id_of(source: Any) -> str | None:
    """The canonical conversation id of a pane, which is what a branch forks from.

    Deliberately NOT ``record.native_session_id``: the transcript observer
    rewrites that field from whatever file it is following, and with sibling
    agents in one cwd it can latch onto a sibling's transcript (see the
    transcript-switch cross-attribution fix), so branching off it would fork the
    wrong conversation. ``agent_lifecycle_id`` is the lifecycle anchor the
    observer never overwrites.

    Where mux minted the conversation id, the mux id is itself a valid conversation
    id, so an unchanged native id is fine. Where the CLI mints its own, only a
    discovered id is meaningful and the mux id is a placeholder that would resume
    nothing.
    """
    record = source.record
    lifecycle = getattr(source, "agent_lifecycle_id", None)
    if assigns_conversation_id(record.backend):
        return str(lifecycle or record.native_session_id or record.id)
    candidate = str(lifecycle or record.native_session_id or "")
    return candidate if candidate and candidate != record.id else None


def source_from_session(session: Any, project: Any) -> BranchSource:
    """The conversation a pane holds. Raises `BranchRefused` when it holds none."""
    record = session.record
    if not has_observable_transcript(record.backend):
        raise BranchRefused("not_agent", ui_message("branch.ae9e58b676"), status=422)
    conversation = conversation_id_of(session)
    if not conversation:
        raise BranchRefused("native_id_missing", ui_message("branch.9c6bb2b817"))
    if project is None:
        raise BranchRefused("project_missing", ui_message("branch.a95062a62e"), status=422)
    return BranchSource(
        backend=record.backend,
        conversation_id=conversation,
        native_id=record.native_session_id,
        transcript_path=getattr(session, "transcript_path", None),
        cwd=_directory(getattr(record, "run_cwd", "") or record.cwd, project),
        project=project,
        project_id=str(record.project_id),
        run_id=session_titles.record_run_id(record),
        name=str(record.name),
        auto_named=bool(getattr(record, "auto_named", True)),
        session=session,
    )


async def source_from_row(
    row: dict[str, Any], project: Any, *, sessions: Any, history: Any, events: Any
) -> BranchSource:
    """The conversation a History row records, whose session may have ended long ago."""
    backend = str(row.get("backend") or "")
    if not row.get("agent_visible") or not has_observable_transcript(backend):
        raise BranchRefused("not_agent", ui_message("branch.ae9e58b676"), status=422)
    if not row.get("native_id"):
        raise BranchRefused("native_id_missing", ui_message("branch.9c6bb2b817"))
    # A row's recorded path can name a file the CLI has since moved (`transcript_repair`).
    await resolve_row_transcript(row, adapters=sessions.adapters, history=history, events=events)
    return BranchSource(
        backend=backend,
        conversation_id=str(row["native_id"]),
        native_id=str(row["native_id"]),
        transcript_path=Path(str(row["transcript_path"])) if row.get("transcript_path") else None,
        cwd=_directory(str(row.get("cwd") or ""), project),
        project=project,
        project_id=str(project.id),
        run_id=session_titles.row_run_id(row),
        name=str(row.get("name") or ""),
        auto_named=bool(row.get("auto_named", 1)),
    )


def _directory(recorded: str, project: Any) -> str:
    """Where the source ran, or the Project's root once that directory is gone.

    A finished worktree is removed while its conversations live on, and a branch is a new
    conversation: it can open anywhere the fork is written for.
    """
    return recorded if recorded and Path(recorded).is_dir() else str(project.root)


async def read_conversation(path: Path | None, backend: str, native_id: str | None) -> Any:
    """This conversation's indexed reading, which says where it can be cut.

    Where the cuts are and what each one would be recognised by both come from the one
    reading, so a point can never be offered with somebody else's words beside it.
    """
    if not await asyncio.to_thread(conversation_is_readable, path, backend, native_id):
        raise ConversationUnreadable("no_transcript")
    if path is None:
        raise ConversationUnreadable("dialect_unsupported")
    try:
        reading = await conversation_index.snapshot_async(
            path, backend, native_id, wait_seconds=BRANCH_POINTS_TIMEOUT_SECONDS
        )
    except (OSError, conversation_index.IndexBuilding) as exc:
        raise ConversationUnreadable("unreadable") from exc
    if cut_points_from(reading, limit=1) is None:
        raise ConversationUnreadable("dialect_unsupported")
    return reading


def message_texts(reading: Any, limit: int) -> dict[str, str]:
    live = reading.live_messages or ()
    return {str(message["message_id"]): str(message.get("text") or "") for message in live[-limit:]}


async def newest_point(source: BranchSource) -> str:
    """The message a branch asked for now would be cut after, or "" when there is none.

    For a request a person decides on later: the conversation moves on meanwhile, and the
    branch they approve has to be the one that was asked for.
    """
    try:
        reading = await read_conversation(
            source.transcript_path, source.backend, source.native_id
        )
    except ConversationUnreadable:
        return ""
    points = cut_points_from(reading, limit=CONVERSATION_MAX_LIMIT) or []
    return next((point.message_id for point in reversed(points) if not point.refusal), "")


async def branch(
    source: BranchSource,
    *,
    sessions: Any,
    automation_store: Any,
    events: Any,
    message_id: str = "",
    mode: str = "",
    latest: bool = False,
    name: str = "",
    prompt: str = "",
) -> BranchOutcome:
    """Branch ``source`` into a new session and prove that it came up.

    ``message_id`` and ``mode`` name the cut. Without one, ``latest`` asks for the
    conversation as it stands; otherwise the cut is at its newest message, on the side
    that message's role suggests. A harness that can copy a conversation whole does that
    either way.

    ``prompt`` is what the new session starts on. It travels on the command line, as a
    spawned session's first prompt does: the branch exists for it.
    """
    strategy = branch_strategy(source.backend)
    if strategy is None:
        # Every remaining harness's resume appends to the *same* session file, so
        # two live processes would interleave writes into one conversation. Refused
        # outright rather than corrupted politely.
        raise BranchRefused(
            "branch_unsupported", ui_message("branch.8552cc9b79", value1=source.backend), status=422
        )
    if message_id and not branches_from_message(source.backend):
        raise BranchRefused(
            "branch_point_unsupported",
            ui_message("branch.88a4b393f2", value1=source.backend),
            status=422,
        )
    started_at = time.monotonic()
    fork: dict[str, Any] | None = None
    seed_text: str | None = None
    made_by: str = strategy
    try:
        fork, seed_text = await _make_fork(source, sessions, message_id, mode, latest=latest)
        identity = {"resume_native_id": fork["conversation_id"]}
    except BranchRefused as refusal:
        if refusal.code not in _CANNOT_ASK or message_id or not branches_whole(source.backend):
            raise
        if blocked := readiness_refusal(source.session):
            raise blocked from refusal
        made_by = "cli_fork"
        identity = {"fork_native_id": source.conversation_id}
        log.info(
            "branch falls back to the CLI's own fork source=%s conversation=%s reason=%s",
            source.label,
            source.conversation_id,
            refusal.code,
        )
    session, attempts, failure = await _spawn_sibling(
        sessions,
        source,
        name=name or await _branch_name(automation_store, source),
        prompt=prompt,
        **identity,
    )
    if session is None:
        raise _did_not_open(source, fork, attempts, failure)
    outcome = BranchOutcome(session, made_by, fork, seed_text, attempts)
    await _record_lineage(automation_store, source, outcome)
    if events is not None:
        events.emit_background(
            "session_branched",
            session_id=source.session.record.id if source.session is not None else None,
            source_run_id=source.run_id,
            backend=source.backend,
            strategy=made_by,
            original=source.conversation_id,
            # A CLI fork starts with a placeholder until its own hook/discovery binds it.
            # The parent is only an input to the command, never the sibling's identity.
            branch_id=outcome.conversation_id,
            sibling_id=session.record.id,
            from_message_id=(fork or {}).get("from_message_id"),
            mode=(fork or {}).get("mode"),
            records_written=(fork or {}).get("records_written"),
            attempts=attempts,
            duration_ms=round((time.monotonic() - started_at) * 1000, 1),
        )
    log.info(
        "branch completed source=%s original=%s branch=%s sibling=%s strategy=%s attempts=%d "
        "in %.1fs",
        source.label,
        source.conversation_id,
        outcome.conversation_id,
        session.record.id,
        made_by,
        attempts,
        time.monotonic() - started_at,
    )
    return outcome


async def _make_fork(
    source: BranchSource, sessions: Any, message_id: str, mode: str, *, latest: bool
) -> tuple[dict[str, Any], str | None]:
    """Make the forked conversation. Returns ``(fork_details, seed_text)``.

    ``seed_text`` is the message the cut excluded, and only for a ``before`` cut on
    something a person typed: the point of replaying that moment is to send it
    differently, and handing the words back is what makes editing them the obvious next
    act rather than retyping from memory.
    """
    adapter = sessions.adapters.get(source.backend)
    if adapter is None:
        raise BranchRefused(
            "adapter_missing", ui_message("branch.7e3677ad1e", value1=source.backend), status=422
        )
    cut, point, mode, texts = await _choose_cut(source, message_id, mode, latest=latest)
    if source.transcript_path is None:
        raise BranchRefused(
            "no_transcript", ui_message("branch.acdf09e792", value1=source.backend)
        )
    log.info(
        "branch fork starting source=%s conversation=%s at %s/%s cut=%s cwd=%s",
        source.label,
        source.conversation_id,
        point.message_id if point else "-",
        mode,
        cut,
        source.cwd,
    )
    try:
        written = await fork_at(
            PointFork(
                backend=source.backend,
                source_path=source.transcript_path,
                conversation_id=source.conversation_id,
                cut_offset=cut,
                cwd=Path(source.cwd),
            ),
            adapter,
        )
    except ForkRefused as exc:
        log.warning("branch fork of %s refused: %s (%s)", source.conversation_id, exc, exc.code)
        raise BranchRefused(exc.code, error_text(exc)) from exc
    except ForkUnsupported as exc:
        raise BranchRefused("branch_unsupported", error_text(exc), status=422) from exc
    except (OSError, TimeoutError) as exc:
        log.error("branch fork of %s failed to write: %s", source.conversation_id, exc)
        raise BranchRefused(
            "fork_write_failed", ui_message("branch.2e57b60977", value1=exc), status=500
        ) from exc
    text = texts.get(point.message_id, "") if point else ""
    details = {
        "conversation_id": written.conversation_id,
        "path": str(written.path),
        "cut_offset": cut,
        "from_message_id": point.message_id if point else None,
        "from_message_role": point.role if point else None,
        # Kept with the branch rather than resolved from `cut_offset` on demand. The
        # only reader is a human asking "where did this come from", weeks later, by
        # which time the parent transcript may have been compacted, relocated by a cwd
        # change, or deleted outright - and re-reading a whole conversation to render
        # one line is the wrong shape even when it is still there.
        "from_message_text": cut_excerpt(text),
        "mode": mode,
        "records_written": written.records_written,
        "records_dropped": written.records_dropped,
        "attachments_copied": written.attachments_copied,
        "bytes_written": written.bytes_written,
    }
    redo = mode == "before" and point is not None and point.role == "user"
    return details, (text or None) if redo else None


async def _choose_cut(
    source: BranchSource, message_id: str, mode: str, *, latest: bool
) -> tuple[int | None, CutPoint | None, str, dict[str, str]]:
    """``(cut, the message it is at, mode, text by message)``, or a refusal.

    A ``None`` cut is the whole conversation, which only a harness that can copy one
    exactly as it stands is ever given.
    """
    whole = not message_id and branches_whole(source.backend)
    try:
        reading = await read_conversation(
            source.transcript_path, source.backend, source.native_id
        )
    except ConversationUnreadable as exc:
        if whole:
            # The CLI copies its own conversation, so mux not being able to read it costs
            # the branch a description of where it was made and nothing else.
            log.info("branch source not described source=%s reason=%s", source.label, exc.reason)
            return None, None, MODE_NOW, {}
        raise BranchRefused(
            exc.reason, ui_message("branch.3751b5132f", value1=exc.reason)
        ) from exc
    texts = message_texts(reading, CONVERSATION_MAX_LIMIT)
    points = cut_points_from(reading, limit=CONVERSATION_MAX_LIMIT) or []
    if whole:
        return None, points[-1] if points else None, MODE_NOW, texts
    if not points:
        raise BranchRefused("no_messages", ui_message("branch.ddba6c1064"))
    if latest and not message_id:
        newest = latest_cut(reading)
        if newest is None:
            refusal = points[-1].refusal or "unanswered_tool_calls"
            raise BranchRefused(refusal, ui_message("branch.02aa5cae91", value1=refusal))
        return newest[0], newest[1], MODE_NOW, texts
    chosen_id = message_id or points[-1].message_id
    chosen = next((point for point in points if point.message_id == chosen_id), None)
    side = mode or ("before" if chosen is not None and chosen.role == "user" else "after")
    if side not in {"before", "after"}:
        raise BranchRefused("bad_mode", ui_message("branch.8132d0cdab"), status=422)
    cut, detail = resolve_cut_offset(points, chosen_id, side)
    if cut is None:
        assert isinstance(detail, str)
        log.info("branch refused for %s at %s/%s: %s", source.label, chosen_id, side, detail)
        raise BranchRefused(detail, ui_message("branch.02aa5cae91", value1=detail))
    assert isinstance(detail, CutPoint)
    return cut, detail, side, texts


def cut_excerpt(text: str) -> str:
    """One bounded line naming the message a branch was cut at."""
    flattened = " ".join(text.split())
    if len(flattened) <= BRANCH_CUT_EXCERPT_CHARS:
        return flattened
    return flattened[: BRANCH_CUT_EXCERPT_CHARS - 1] + "…"


def readiness_refusal(session: Any | None) -> BranchRefused | None:
    """Why the CLI's own fork command may not be used on this pane yet, or None.

    `cli_fork` has no chosen cut point, so keep the readiness gate to avoid
    branching an incomplete turn or leaving a pending prompt out of the branch. Every
    other strategy answers this from the saved conversation and is not gated.

    Permissive where it cannot see: a record with no state is not evidence of a bad
    state, and this gate exists to catch the known-bad ones rather than to demand
    proof of health.
    """
    state = getattr(session.record, "state", "") if session is not None else "exited"
    composer = getattr(session, "composer", None)
    if state in {"exited", "crashed"}:
        code, why = "source_not_live", "the session has ended"
    elif state == "working":
        code, why = "source_busy", "the agent is mid-turn"
    elif state == "awaiting":
        code, why = "source_busy", "the agent is waiting on an approval"
    elif composer is not None and getattr(composer, "pending", False):
        code, why = "source_composer_dirty", "the composer holds unsent text"
    else:
        return None
    return BranchRefused(code, ui_message("branch.7f684b0e2c", value1=why))


async def _spawn_sibling(
    manager: Any, source: BranchSource, *, name: str, prompt: str, **identity: Any
) -> tuple[Any, int, SpawnFailure | None]:
    """Open the fork in a pane and prove it survived, once.

    Nothing races the parent's writer, so a second attempt is no closer to succeeding than
    the first, and for a CLI fork it would create an orphan conversation.
    """
    if prompt:
        # Behind whatever flag this CLI reads a first prompt from, exactly as a spawned
        # session's is (`routes/sessions._spawn_from_body`).
        identity["args"] = [
            *descriptor(source.backend).seed_prompt_argv,
            await asyncio.to_thread(stage_seed_argv, source.cwd, prompt),
        ]
        identity["opening_prompt_unattended"] = True
    return await spawn_settled(
        manager,
        flow=f"branch sibling for {source.label}",
        settle_seconds=BRANCH_SIBLING_SETTLE_SECONDS,
        attempts=1,
        retry_backoff_seconds=0,
        backend=source.backend,
        name=name,
        cwd=source.cwd,
        project_id=source.project_id,
        project_label=source.project.name,
        **identity,
    )


def _did_not_open(
    source: BranchSource, fork: dict[str, Any] | None, attempts: int, failure: SpawnFailure | None
) -> BranchRefused:
    detail = failure.describe() if failure is not None else "no failure recorded"
    log.error(
        "branch of %s could not open the fork after %d attempts: %s",
        source.conversation_id,
        attempts,
        detail,
    )
    return BranchRefused(
        "branch_sibling_failed",
        f"the branch was created but would not open ({detail}); reopen it from History"
        if fork is not None
        else f"the branch could not be opened ({detail})",
        status=503,
        detail={"attempts": attempts, "conversation_id": (fork or {}).get("conversation_id")},
    )


async def _branch_name(store: Any, source: BranchSource) -> str:
    """What to call the new pane: the source conversation's own subject, marked.

    Deliberately the source's **display** name rather than its stored one. Those differ
    for exactly the sessions worth branching: a session nobody renamed shows its
    generated title while the stored name is still the spawn default, so naming the
    branch after the raw field produced `claude-6vried branch` for a conversation the
    operator knows as "Update ABC". The two-name rule is `session_titles.py`'s.

    The ordinal counts the branches already cut from this conversation, so a second
    branch of one source is `B2-` rather than a duplicate of the first. It is a label,
    not an identity: branches at different depths of one tree can share a number, and
    the daemon never reads it back.

    The name is passed to `spawn`, which treats an explicit name as a rename
    (`auto_named=False`), so the titler cannot take it back the moment the branch says
    its first word.
    """
    titles = await session_titles.generated_titles(store, {source.run_id})
    display = (titles.get(source.run_id) if source.auto_named else None) or source.name
    subject = _BRANCH_NAME_ORDINAL.sub("", display).strip()
    ordinal = 1
    if store is not None:
        try:
            edges = await store.lineage(source.run_id)
        except Exception as exc:  # noqa: BLE001 - a name must not be able to fail a branch
            log.warning("branch could not count prior branches of %s: %s", source.run_id, exc)
            edges = []
        ordinal += sum(
            1
            for edge in edges
            if edge.get("relation") == "branch" and edge.get("parent_run_id") == source.run_id
        )
    return f"B{ordinal}-{subject}" if subject else f"B{ordinal}-branch"


async def _record_lineage(store: Any, source: BranchSource, outcome: BranchOutcome) -> None:
    """Record the branch edge, so the fork point survives the request that made it.

    Written after the pane is proved up rather than before it: an edge to a
    conversation that never opened would describe a branch nobody can visit. Failure
    to record it is logged and swallowed — the branch itself is done, and losing the
    edge degrades the tree view rather than the conversation.
    """
    if store is None:
        return
    record = outcome.session.record
    child = record.agent_run_id or record.id
    if source.run_id == child:
        return
    fork = outcome.fork or {}
    try:
        await store.add_lineage(
            source.run_id,
            child,
            "branch",
            {
                "backend": source.backend,
                "strategy": outcome.strategy,
                "source_conversation_id": source.conversation_id,
                "branch_conversation_id": outcome.conversation_id,
                "from_message_id": fork.get("from_message_id"),
                "from_message_role": fork.get("from_message_role"),
                "from_message_text": fork.get("from_message_text"),
                "mode": fork.get("mode"),
                "cut_offset": fork.get("cut_offset"),
            },
        )
    except Exception as exc:  # noqa: BLE001 - the branch succeeded; the edge is bookkeeping
        log.warning(
            "branch of %s could not record its lineage edge: %s", source.conversation_id, exc
        )
