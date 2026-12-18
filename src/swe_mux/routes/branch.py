"""The Branch button: where a conversation can be forked, and forking it.

Transport and layout only. What a branch is, and everything that can refuse one, live in
`session_branch.py`, which an agent's branch goes through too.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from aiohttp import web

from .. import (
    app_keys as keys,
)
from .. import session_branch
from ..errors import NotFound
from ..harness import (
    branch_strategy,
    branches_from_message,
    has_observable_transcript,
)
from ..http_support import json_response
from ..layouts import attach_terminal
from ..session import (
    SessionManager,
)
from ..session_branch import BranchRefused, BranchSource, ConversationUnreadable
from ..transcript_repair import resolve_row_transcript
from ..transcript_view import (
    CONVERSATION_DEFAULT_LIMIT,
    CONVERSATION_MAX_LIMIT,
    CutPoint,
    cut_points_from,
)

log = logging.getLogger(__name__)


def _branch_point_payload(point: CutPoint, previous: CutPoint | None, text: str) -> dict[str, Any]:
    """One offered branch point, with both cuts and why each is or is not available.

    Two cuts per message rather than one, because the two things an operator wants
    from a conversation they are re-reading are opposite: *after* an agent's reply
    continues from a point it had reached, while *before* their own message replays
    the moment they were about to send it, so it can be sent differently. Neither is
    the other with an off-by-one; a message has records on both sides of it.

    ``default_mode`` is which of the two that message is normally branched at, and it
    follows the role: a user message is a thing to redo, an agent message is a thing
    to continue from.

    ``before`` is answered from the *preceding* message, because that is the record
    the cut actually lands on. Stated here exactly as `resolve_cut_offset` decides it:
    a listing that offered a cut the request then refused would be a picker whose rows
    lie.
    """
    return {
        "message_id": point.message_id,
        "ordinal": point.ordinal,
        "role": point.role,
        "ts": point.ts,
        "text": text,
        "default_mode": "before" if point.role == "user" else "after",
        "modes": {
            "after": _branch_mode_state(point),
            "before": _branch_mode_state(previous),
        },
    }


def _branch_mode_state(cut_at: CutPoint | None) -> dict[str, Any]:
    """Whether a cut landing on ``cut_at``'s end offset is available, and why not."""
    if cut_at is None:
        return {"eligible": False, "reason": "outside_window"}
    if cut_at.refusal:
        return {"eligible": False, "reason": cut_at.refusal}
    return {"eligible": True, "reason": None}


def _branch_source(request: web.Request) -> BranchSource:
    """The conversation this pane holds, or `BranchRefused`.

    Shared by the branch-point listing and the branch itself so the two cannot
    disagree about which conversation a pane means — the listing offering points from
    one conversation while the fork cut another is the exact class of bug the
    ``agent_lifecycle_id`` anchor already exists to prevent.
    """
    manager: SessionManager = request.app[keys.SESSIONS]
    session = manager.resolve(request.match_info["sid"])
    projects = request.app.get(keys.PROJECTS)
    project = projects.projects.get(session.record.project_id) if projects is not None else None
    return session_branch.source_from_session(session, project)


def _limit(request: web.Request) -> int:
    try:
        limit = int(request.query.get("limit") or CONVERSATION_DEFAULT_LIMIT)
    except ValueError:
        raise web.HTTPBadRequest(text="limit must be an integer") from None
    return max(1, min(limit, CONVERSATION_MAX_LIMIT))


async def _listed_points(
    path: Path | None, backend: str, native_id: str | None, limit: int
) -> dict[str, Any]:
    """The points of one conversation, or the ``reason`` there are none to offer.

    Takes a conversation rather than a session, because the two pickers that need it
    do not both have a pane: the rail's Branch button has one, and choosing the fixed
    point a *schedule* will fork every night is done from a History row whose session
    ended weeks ago.
    """
    try:
        reading = await session_branch.read_conversation(path, backend, native_id)
    except ConversationUnreadable as exc:
        return {"reason": exc.reason}
    points = cut_points_from(reading, limit=limit) or []
    text_by_id = session_branch.message_texts(reading, limit)
    # Only the oldest point in the window has no preceding record to cut after, and
    # only there is "branch before this" unavailable. Whether the window itself is
    # truncated is beside the point: a fork always carries the conversation from its
    # first byte, so a bounded read costs which cuts can be *named*, never what one
    # contains.
    return {
        "points": [
            _branch_point_payload(
                point,
                points[index - 1] if index else None,
                text_by_id.get(point.message_id, ""),
            )
            for index, point in enumerate(points)
        ],
        "truncated": len(reading.live_messages or ()) > limit,
    }


async def session_branch_points(request: web.Request) -> web.Response:
    """Where this session's conversation can be forked, and what each point says.

    A listing rather than a capability flag because eligibility is per point, not per
    harness: the same conversation offers a legal cut after one reply and an illegal
    one after the next, purely because the second asked for a tool whose result had
    not yet arrived. A picker that cannot say which is which would offer a branch
    that writes a conversation the provider rejects.

    Every "nothing to offer" case answers 200 with a ``reason``. Opening the picker
    on a pane that has not spoken yet is an ordinary thing to do, not an error.
    """
    try:
        source = _branch_source(request)
    except BranchRefused as refusal:
        return json_response(refusal.payload(), refusal.status)
    limit = _limit(request)
    empty: dict[str, Any] = {
        "session_id": source.session.record.id if source.session is not None else "",
        "backend": source.backend,
        "conversation_id": source.conversation_id,
        "strategy": branch_strategy(source.backend),
        "from_message": branches_from_message(source.backend),
        "points": [],
        "truncated": False,
        "reason": None,
    }
    if not branches_from_message(source.backend):
        return json_response({**empty, "reason": "strategy_has_no_points"})
    return json_response(
        {
            **empty,
            **await _listed_points(
                source.transcript_path, source.backend, source.native_id, limit
            ),
        }
    )


async def history_branch_points(request: web.Request) -> web.Response:
    """Where an *ended* conversation can be forked, for a schedule to pin a point in.

    The same listing `session_branch_points` produces, read from a History row instead
    of a live pane. It exists because the fixed point a nightly fork-and-resume cuts at
    is chosen from History - the pane that held that conversation is usually long gone,
    and requiring one would restrict the choice to conversations that happen to be open.

    Every "nothing to offer" case answers 200 with a ``reason``, for the same reason the
    session listing does: asking a conversation with nothing to fork is ordinary.
    """
    row = await request.app[keys.HISTORY].history_entry(request.match_info["sid"])
    if not row:
        raise NotFound(request.match_info["sid"], kind="session")
    backend = str(row.get("backend") or "")
    limit = _limit(request)
    empty: dict[str, Any] = {
        "history_id": str(row["id"]),
        "backend": backend,
        "conversation_id": str(row.get("native_id") or ""),
        "strategy": branch_strategy(backend),
        "from_message": branches_from_message(backend),
        "points": [],
        "truncated": False,
        "reason": None,
    }
    if not row.get("agent_visible") or not has_observable_transcript(backend):
        return json_response({**empty, "reason": "not_agent"})
    if not branches_from_message(backend):
        return json_response({**empty, "reason": "strategy_has_no_points"})
    # A row's recorded path can name a file the CLI has since moved, which reads here as
    # a conversation with no branch points rather than as a lookup that missed
    # (`transcript_repair`).
    await resolve_row_transcript(
        row,
        # A read route must not start requiring the session manager to answer: with no
        # adapters there is nothing to search with, and the resolution degrades to the
        # plain readability test it replaced.
        adapters=getattr(request.app.get(keys.SESSIONS), "adapters", {}),
        history=request.app[keys.HISTORY],
        events=request.app[keys.EVENTS],
    )
    path = Path(str(row["transcript_path"])) if row.get("transcript_path") else None
    listed = await _listed_points(path, backend, str(row.get("native_id") or ""), limit)
    return json_response({**empty, **listed})


async def branch_session(request: web.Request) -> web.Response:
    """Fork this pane's conversation into a new pane beside it (`session_branch.py`)."""
    try:
        source = _branch_source(request)
        body = await request.json() if request.can_read_body else {}
        outcome = await session_branch.branch(
            source,
            sessions=request.app[keys.SESSIONS],
            automation_store=request.app.get(keys.AUTOMATION_STORE),
            events=request.app.get(keys.EVENTS),
            message_id=str(body.get("from_message_id") or ""),
            mode=str(body.get("mode") or ""),
            name=str(body.get("name") or ""),
        )
    except BranchRefused as refusal:
        return json_response(refusal.payload(), refusal.status)
    source_id = request.app[keys.SESSIONS].resolve(request.match_info["sid"]).record.id
    sibling = outcome.session.record
    project = source.project
    next_layout = attach_terminal(
        project.layout,
        sibling.id,
        target_id=body.get("target_session_id") or source_id,
        direction=body.get("direction") or "after",
    )
    try:
        await request.app[keys.PROJECTS].update(
            source.project_id, layout=next_layout, layout_revision=project.layout_revision
        )
    except Exception:
        manager: SessionManager = request.app[keys.SESSIONS]
        await manager.stop(sibling.id)
        manager.sessions.pop(sibling.id, None)
        raise
    groups = request.app.get(keys.SESSION_GROUPS)
    if groups is not None:
        await groups.follow(source_id, sibling)
    return json_response(
        {
            "session": sibling.snapshot(),
            "source": source_id,
            "strategy": outcome.strategy,
            "fork": outcome.fork,
            "seed_text": outcome.seed_text,
        },
        201,
    )


ROUTES: tuple[web.RouteDef, ...] = (
    web.get("/api/sessions/{sid}/branch-points", session_branch_points),
    web.post("/api/sessions/{sid}/branch", branch_session),
    web.get("/api/history/{sid}/branch-points", history_branch_points),
)
