"""Continuing a conversation because an agent asked: a branch of it, or a resume.

`request_spawn(branch_from=…)` and `request_resume` both end here, whether the call acted
at once or a person approved it later, so the two paths cannot open different things.
Whether the agent may ask at all is `session_control.py`'s, and how a branch or a resume
is made is `session_branch.py`'s and `session_resume.py`'s. What is left, and lives here,
is what the new session is told.

That matters more than it looks. A branch holds a conversation in which it *is* the
original: it was asked to do the work, it remembers planning it, and the request to
branch is the last thing it knows. Left to infer the rest it would carry on with the
original's work beside the original, or make the branch it was asked for again. So it is
told what it is, what the other session is doing, and that they share a directory, in
fixed words with only names and ids filled in.

Both start on their prompt, from the CLI's own command line, as a spawned session does.
Pasting it into the new pane instead loses the start of it: Codex replaces its composer
when it finishes loading, about twenty seconds in, and a paste that lands across that
moment arrives without its beginning (measured 2026-12-18 on 0.178.0). Nothing on the
daemon's side can see the moment, because a reopened conversation looks idle throughout.

The prompt queue still carries a resume's prompt in two cases: while automatic delivery is
held back for the whole install, which is a person saying nothing is to be sent unseen, and
for a CLI not known to take a prompt when it resumes.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from . import session_titles
from .conversation_target import ConversationTarget, pane_on, resolve_conversation_target
from .harness import branch_strategy
from .prompt_queue import QueueError
from .session_branch import (
    BranchOutcome,
    BranchRefused,
    BranchSource,
    branch,
    newest_point,
    source_from_row,
    source_from_session,
)
from .session_resume import ResumeRefused, record_lineage, resume_run

log = logging.getLogger(__name__)

BRANCH = "branch"
RESUME = "resume"


@dataclass(frozen=True, slots=True)
class Asker:
    """The agent session a continuation was asked for by."""

    session_id: str
    name: str
    run_id: str

    @classmethod
    def of(cls, session: Any) -> Asker:
        record = session.record
        return cls(
            str(record.id),
            str(getattr(record, "name", "") or record.id),
            str(getattr(record, "agent_run_id", "") or ""),
        )


@dataclass(frozen=True, slots=True)
class Opened:
    """The session now on the conversation, and what it took."""

    session: Any
    #: False when the conversation was already open and the prompt went to that pane.
    opened: bool
    #: What was cut and where, for a branch the CLI did not make by itself.
    fork: dict[str, Any] | None = None
    #: The queued prompt of a resume that did not start on it.
    message: dict[str, Any] | None = None


class SessionContinuations:
    def __init__(
        self,
        *,
        sessions: Any,
        projects: Any,
        history: Any,
        automation_store: Any,
        events: Any,
        enqueue: Callable[..., Awaitable[dict[str, Any]]],
        delivery_brake: Callable[[], Awaitable[str | None]],
    ) -> None:
        self._sessions = sessions
        self._projects = projects
        self._history = history
        self._store = automation_store
        self._events = events
        self._enqueue = enqueue
        self._delivery_brake = delivery_brake

    async def target(self, caller: Any, named: Any, project: Any) -> ConversationTarget:
        """The conversation an agent named."""
        return await resolve_conversation_target(
            caller,
            named,
            project,
            sessions=self._sessions,
            projects=self._projects,
            history=self._history,
        )

    async def pin(self, target: ConversationTarget) -> str:
        """The message a branch made now would be cut after, for one approved later."""
        return await newest_point(await self._source(target))

    async def open_drafted(self, request: dict[str, Any], *, prompt: str, name: str) -> Opened:
        """Carry out a request a person has approved.

        The cut was fixed when the agent asked. When nothing could be fixed, because the
        conversation was still in its first turn, the branch is made from where it stands.
        """
        run_id = str(request.get("source_run_id") or "")
        row = await self._history.history_entry(run_id) if run_id else None
        project = self._projects.projects.get(str((row or {}).get("project_id") or ""))
        if row is None or project is None:
            raise QueueError(
                "target_not_found", "the conversation this request names is gone", status=404
            )
        target = ConversationTarget(
            row=row, project=project, session=pane_on(run_id, self._sessions)
        )
        asker = Asker(
            str(request.get("from_session") or ""),
            str(request.get("from_name") or "an agent"),
            str(request.get("from_run_id") or ""),
        )
        if request.get("action") == RESUME:
            return await self.resume(target, prompt=prompt, asker=asker, name=name)
        return await self.branch(
            target,
            prompt=prompt,
            asker=asker,
            name=name,
            message_id=str(request.get("from_message_id") or ""),
            mode=str(request.get("mode") or ""),
        )

    async def branch(
        self,
        target: ConversationTarget,
        *,
        prompt: str,
        asker: Asker,
        name: str = "",
        message_id: str = "",
        mode: str = "",
    ) -> Opened:
        try:
            source = await self._source(target)
            outcome: BranchOutcome = await branch(
                source,
                sessions=self._sessions,
                automation_store=self._store,
                events=self._events,
                message_id=message_id,
                mode=mode,
                latest=True,
                name=name,
                prompt=f"{self._branch_header(source, target, asker, message_id)}\n\n{prompt}",
            )
        except BranchRefused as refusal:
            raise _queue_error(refusal, refusal.status) from refusal
        return Opened(outcome.session, True, fork=outcome.fork)

    async def resume(
        self, target: ConversationTarget, *, prompt: str, asker: Asker, name: str = ""
    ) -> Opened:
        """Reopen the conversation on the prompt, or find it open and leave it a message."""
        live = target.live_session
        if live is None:
            row = dict(target.row)
            # A branch is a resume of the copy that was made for it, so a harness that can
            # be branched is one whose resume has been measured taking a prompt.
            starts_on_it = (
                branch_strategy(row.get("backend")) is not None
                and await self._delivery_brake() is None
            )
            titles = await session_titles.generated_titles(
                self._store, {session_titles.row_run_id(row)}
            )
            row["generated_title"] = titles.get(session_titles.row_run_id(row), "")
            try:
                outcome = await resume_run(
                    row,
                    sessions=self._sessions,
                    projects=self._projects,
                    target_project_id=str(target.project.id),
                    name=name,
                    flow=f"resume asked for by session {asker.session_id}",
                    prompt=f"{_resume_header(asker, True)}\n\n{prompt}" if starts_on_it else "",
                )
            except ResumeRefused as refusal:
                raise _queue_error(refusal, refusal.status) from refusal
            await record_lineage(self._store, row, outcome, origin="agent")
            live = outcome.session
            if starts_on_it:
                log.info(
                    "conversation reopened on its prompt run=%s session=%s asked_by=%s",
                    target.run_id,
                    live.record.id,
                    asker.session_id,
                )
                return Opened(live, True)
            opened = True
        else:
            opened = False
        message = await self._enqueue(
            target_session_id=str(live.record.id),
            body=f"{_resume_header(asker, opened)}\n\n{prompt}",
            # Not a claim of authority. An agent's message is armed for delivery and sent
            # only while the receiving conversation accepts agent messages.
            armed=True,
            sender_kind="agent",
            sender_id=asker.session_id or None,
            sender_label=asker.name,
            origin_session_id=asker.session_id or None,
            origin={
                "kind": RESUME,
                "from_session": asker.session_id,
                "from_name": asker.name,
                "from_run_id": asker.run_id,
            },
        )
        log.info(
            "conversation continued run=%s session=%s opened=%s asked_by=%s message=%s",
            target.run_id,
            live.record.id,
            opened,
            asker.session_id,
            message.get("id"),
        )
        return Opened(live, opened, message=message)

    async def _source(self, target: ConversationTarget) -> BranchSource:
        live = target.live_session
        try:
            # An open pane's own account of itself wins: its row is written behind it, and
            # may not yet name the conversation a fresh Codex pane is on.
            if live is not None:
                return source_from_session(live, target.project)
            return await source_from_row(
                dict(target.row),
                target.project,
                sessions=self._sessions,
                history=self._history,
                events=self._events,
            )
        except BranchRefused as refusal:
            raise _queue_error(refusal, refusal.status) from refusal

    @staticmethod
    def _branch_header(
        source: BranchSource, target: ConversationTarget, asker: Asker, message_id: str
    ) -> str:
        live = target.live_session
        session_id = str(live.record.id) if live is not None else ""
        itself = bool(session_id) and session_id == asker.session_id
        named = f'"{source.name}"' + (f" ({session_id})" if session_id else "")
        made_by = (
            "It made you"
            if itself
            else f'Agent session "{asker.name}" ({asker.session_id}) made you'
        )
        shared = "up to an earlier point" if message_id else "up to that moment"
        lines = [
            f"[swe-mux] You are a branch: a new session holding a copy of the conversation "
            f"of session {named} {shared}. {made_by}, and that is already done, so do not "
            "branch again for the same request."
        ]
        if live is not None:
            lines.append(
                "The original is still open and keeps the work it was doing. Do not carry "
                f"on with that work. You are both in {source.cwd}, so either of you can "
                "change files the other is using."
            )
        else:
            lines.append("The original has ended. Do only what is asked below.")
        lines.append("Your instructions follow.")
        return " ".join(lines)


def _resume_header(asker: Asker, opened: bool) -> str:
    did = "reopened this conversation and left" if opened else "left"
    return (
        f'[swe-mux] Agent session "{asker.name}" ({asker.session_id}) {did} the message '
        "below. It is not from the operator."
    )


def _queue_error(refusal: BranchRefused | ResumeRefused, status: int) -> QueueError:
    return QueueError(refusal.code, str(refusal), status=status, **refusal.detail)
