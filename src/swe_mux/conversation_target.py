"""Which conversation an agent means, for the tools that continue one.

A schedule that reopens a conversation, a branch of one, and a resume of one all take the
same argument and have to read it the same way, so it is read here once. `self` is the
caller's own conversation; anything else is a session id or name, live or ended, or a
history run id from `search_history`.

The answer is the history row, because that outlives the pane: a conversation whose
session ended weeks ago is as good a target as one that is open. The pane comes with it
when there is one, for a caller that has to know what the conversation is doing now.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .project_scope import resolve_project_scope
from .prompt_queue import QueueError

_ENDED = frozenset({"exited", "crashed"})


@dataclass(frozen=True, slots=True)
class ConversationTarget:
    row: dict[str, Any]
    #: The Project the conversation belongs to, which is where it can be opened.
    project: Any
    #: The pane on this conversation, running or ended, or None when there is none.
    session: Any | None

    @property
    def run_id(self) -> str:
        return str(self.row["id"])

    @property
    def live_session(self) -> Any | None:
        """The pane that has the conversation open now."""
        if self.session is None or self.session.record.state in _ENDED:
            return None
        return self.session


async def resolve_conversation_target(
    caller: Any, target: Any, project: Any, *, sessions: Any, projects: Any, history: Any
) -> ConversationTarget:
    """The conversation ``target`` names, or a `QueueError` saying why there is none.

    ``project`` widens where a session *name* is looked for, like every other tool's. It
    never moves the conversation: a CLI finds one from the directory it ran in, so
    opening it under another Project's root would open nothing, and naming a different
    Project is refused rather than ignored.
    """
    if history is None:
        raise QueueError(
            "history_unavailable", "history is not available on this daemon", status=503
        )
    record = caller.record
    named = str(target or "self").strip() or "self"
    if named.casefold() == "self":
        run_id = str(getattr(record, "agent_run_id", "") or "")
        if not run_id:
            raise QueueError(
                "no_conversation",
                "your session has no agent conversation recorded yet, so there is "
                "nothing to continue; try again after your first reply",
                status=409,
            )
    else:
        scope = resolve_project_scope(project, record, projects)
        run_id = _run_of_session(named, scope, sessions) or named
    row = await history.history_entry(run_id)
    if row is None:
        raise QueueError(
            "target_not_found",
            f"no conversation found for {named!r}; pass a session id or name, a "
            "history run id, or 'self'",
            status=404,
        )
    project_id = str(row.get("project_id") or "")
    owner = projects.projects.get(project_id) if project_id else None
    if owner is None:
        raise QueueError(
            "no_project",
            "that conversation does not belong to a registered Project, so it has "
            "nowhere to open",
            status=409,
        )
    requested = str(project or "").strip()
    if requested and requested.casefold() not in {"self", "fleet"}:
        asked = resolve_project_scope(requested, record, projects)
        if asked.project_id and asked.project_id != project_id:
            raise QueueError(
                "project_mismatch",
                f"that conversation belongs to Project {owner.name!r} and opens where it "
                "ran, so omit project or name that one",
                status=400,
            )
    return ConversationTarget(row=row, project=owner, session=pane_on(run_id, sessions))


def _run_of_session(named: str, scope: Any, sessions: Any) -> str:
    """The run a session id or name is on, or "" when no session in scope answers to it."""
    by_name: list[Any] = []
    for session in sessions.sessions.values():
        record = session.record
        if not scope.admits(
            str(record.project_id or ""), str(getattr(record, "project_scope_id", "") or "")
        ):
            continue
        if named == str(record.id):
            return str(getattr(record, "agent_run_id", "") or "")
        if named == str(record.name or ""):
            by_name.append(session)
    # One conversation can hold the name twice, as an ended pane and the one it was
    # resumed into. Different conversations cannot be told apart by it at all.
    runs = {str(getattr(item.record, "agent_run_id", "") or "") for item in by_name} - {""}
    if len(runs) > 1:
        raise QueueError(
            "ambiguous_target",
            f"{len(runs)} sessions are called {named!r}; pass the session id",
            status=409,
        )
    return runs.pop() if runs else ""


def pane_on(run_id: str, sessions: Any) -> Any | None:
    """The pane on this run, an open one before an ended one."""
    panes = [
        session
        for session in sessions.sessions.values()
        if str(getattr(session.record, "agent_run_id", "") or "") == run_id
    ]
    return next(
        (pane for pane in panes if pane.record.state not in _ENDED), panes[0] if panes else None
    )
