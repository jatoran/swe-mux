"""Phase 7.6: agent session control - interrupt and end (CP §7.6, §16).

The first MCP tools that act on a running agent. MCP is transport, not authority
(`CONTROL_PLANE_ROADMAP.md` §7.1): this service owns every bound, and the MCP
layer is a thin caller. The bounds are the install master switch, the per-Project
three-position grant (`off` / `draft` / `granted`, defaulting to `draft` so a
human approves every action), Project scope, the fail-closed delivery-readiness
gate an interrupt must pass, a per-origin hourly budget, a reciprocal-cycle
guard, and idempotency.

The two capabilities are deliberately two tools with different blast radii:
`interrupt` stops the current turn and the session lives on; `end_session` ends
the session, the caller's own included. An agent may end itself, but it may not
erase itself: the tool returns before teardown and the record survives.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

from .conversation_target import ConversationTarget
from .harness import is_agent_harness
from .project_scope import (
    ProjectScope,
    record_scope,
    resolve_project_scope,
    split_qualified_target,
)
from .prompt_queue import QueueError
from .session_continuation import BRANCH, RESUME, Asker, Opened
from .session_groups import GroupRefused, clean_name
from .spawn_contract import SpawnWatchGroup, field_refusal, requested_spawn_model

log = logging.getLogger(__name__)

#: The end reason persisted for any agent-initiated end reached through this
#: surface - graceful or hard fallback - so a post-mortem can tell it apart from
#: an operator `killed` and a CLI `exited`.
AGENT_END_REASON = "agent_ended"

#: How long an agent-created pane must stay alive before it counts as up. The same
#: 2.5s the resume flow settled on, and for the same reason: the failures this
#: catches print one line and exit inside a second and a half. Measured 2026-08-29
#: against a launch flag a CLI rejects - `claude`, `pi`, `omp` and `opencode` all
#: exit 1 on an unusable `--model` before sending anything, so this window is what
#: turns four of the five into a sentence instead of a grey pane.
#:
#: Codex is the fifth and does not: it starts, warns, and dies on the provider's
#: 400 at the first turn. No spawn window can catch that, which is what the
#: observed-model check (`harness.model_agreement`) is for.
AGENT_SPAWN_SETTLE_SECONDS = 2.5

#: The window the per-origin budget and the reciprocal-cycle guard look back over.
_BUDGET_WINDOW_SECONDS = 3600.0
_CYCLE_WINDOW_SECONDS = 300.0

#: Refusals that arrive after a process was started and died, and so cost a spawn.
_DIED_ON_SPAWN = frozenset({"branch_sibling_failed", "resume_failed"})


_CONTINUED_NOTES = {
    BRANCH: (
        "A new session holding a copy of that conversation was opened and started on your "
        "prompt, and its pane was still up a moment later. The original was not touched. "
        "Both work in the same directory. Watch it with get_session / read_transcript, and "
        "end it with end_session when its work is done."
    ),
    RESUME: (
        "The conversation was reopened and started on your prompt, and its pane was still up "
        "a moment later. Read the answer with read_transcript, and end it with end_session "
        "when its work is done."
    ),
}
_QUEUED_NOTE = (
    "The conversation was reopened and your prompt is in its queue as a message from you. "
    "It has not been sent: message_status says what it is waiting for. End the session with "
    "end_session when its work is done."
)


class GracefulEndOp(Protocol):
    """The shared end operation (`routes/terminal._end_session_gracefully`, bound).

    ``await_prompt`` asks it to let the target finish its turn and return to its
    prompt before deciding, which only an agent ending itself wants.
    """

    def __call__(
        self, session: Any, reason: str, *, await_prompt: bool = False
    ) -> Awaitable[dict[str, Any]]: ...


@dataclass(slots=True)
class _ControlAction:
    origin_session: str
    target_session: str
    kind: str
    at: float


class SessionControlService:
    """Authority and bounds around the interrupt/graceful-end daemon operations."""

    def __init__(
        self,
        *,
        sessions: Any,
        projects: Any,
        config: Any,
        events: Any,
        readiness_evaluate: Callable[[Any], dict[str, Any]],
        automation_gate: Callable[[str], Awaitable[frozenset[str]]],
        grant_field: Callable[[str], str],
        interrupt_op: Callable[[Any], Awaitable[None]],
        graceful_end_op: GracefulEndOp,
        is_daemon_owner: Callable[[Any], bool],
        spawn_grant_field: Callable[[str], str] | None = None,
        spawn_op: Callable[[dict[str, Any]], Awaitable[Any]] | None = None,
        settle_op: Callable[[Any], Awaitable[str | None]] | None = None,
        draft_spawn: Any = None,
        continuations: Any = None,
        message_op: Callable[..., Awaitable[dict[str, Any]]] | None = None,
        groups: Any = None,
        append_observation: Any = None,
        read_observations: Any = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.sessions = sessions
        self.projects = projects
        self.config = config
        self.events = events
        self._readiness = readiness_evaluate
        self._automation_gate = automation_gate
        self._grant_field = grant_field
        self._interrupt_op = interrupt_op
        self._graceful_end_op = graceful_end_op
        self._is_daemon_owner = is_daemon_owner
        # Spawn (the Phase 7.6 follow-on). `draft_spawn` is the Phase 5 inert-
        # request producer this falls back to; `spawn_op` creates a session
        # directly on the granted path.
        self._spawn_grant_field = spawn_grant_field
        self._spawn_op = spawn_op
        # Proof that the pane the agent asked for is still up a moment later, and
        # the harness's own dying words when it is not. `None` leaves the spawn
        # unverified, which is what every caller got before this existed.
        self._settle_op = settle_op
        self._draft_spawn = draft_spawn
        # What opens a session on an existing conversation (`session_continuation.py`),
        # and the ordinary agent message, for one that turns out to be open already.
        self._continuations = continuations
        self._message_op = message_op
        # Where a session an agent starts is filed in the sidebar (`session_groups.py`).
        self._groups = groups
        self._append_observation = append_observation
        self._read_observations = read_observations
        self._clock = clock
        self._recent: deque[_ControlAction] = deque(maxlen=2000)
        # correlation_id -> the prior result, so a retried call is idempotent
        # rather than acting twice.
        self._idempotency: dict[str, dict[str, Any]] = {}
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    # ---------------------------------------------------------------- public

    async def interrupt(
        self,
        caller: Any,
        *,
        target: str,
        reason: str = "",
        correlation_id: str | None = None,
        project: str = "",
    ) -> dict[str, Any]:
        return await self._perform(
            caller,
            identity=target,
            action="interrupt",
            reason=reason,
            correlation_id=correlation_id,
            project=project,
        )

    async def end_session(
        self,
        caller: Any,
        *,
        target: str,
        reason: str = "",
        correlation_id: str | None = None,
        project: str = "",
    ) -> dict[str, Any]:
        return await self._perform(
            caller,
            identity=target,
            action="end_session",
            reason=reason,
            correlation_id=correlation_id,
            project=project,
        )

    async def spawn(
        self,
        caller: Any,
        *,
        prompt: str,
        backend: str = "",
        name: str = "",
        reason: str = "",
        correlation_id: str | None = None,
        project: str = "",
        model: str = "",
        pane: str = "",
        watch: bool = False,
        watch_timeout_minutes: Any = None,
        watch_group: SpawnWatchGroup | None = None,
        branch_from: str = "",
        from_message_id: str = "",
        mode: str = "",
        group: str = "",
    ) -> dict[str, Any]:
        """Create a session, or draft the request, per the target Project's grant.

        ``branch_from`` makes it a branch: the new session starts with a copy of that
        conversation instead of nothing. It is the same act under the same grant, budget
        and draft, because what it costs and what it can do are a spawn's.

        Authority is by target Project, like interrupt and end: a Project's
        `spawn_grant` of "granted" (with the `session_control` automation on) lets
        an agent create a session in it directly, inside a per-origin budget;
        anything else keeps the Phase 5 behaviour of an inert Fleet Queue request a
        human approves. The `project` argument names the target Project, defaulting
        to the caller's own; an agent can spawn into any registered Project that
        granted it.
        """
        text = self._spawn_prompt(prompt)
        group = self._group_name(group)
        if backend and not is_agent_harness(backend):
            raise QueueError(
                "invalid_backend", "backend must be a registered agent", status=400
            )
        if (from_message_id or mode) and not branch_from:
            raise QueueError(
                "invalid_branch",
                "from_message_id and mode say where to branch; name the conversation in "
                "branch_from",
                status=400,
            )
        correlation = str(correlation_id or "").strip()
        if correlation and correlation in self._idempotency:
            return self._idempotency[correlation]
        if branch_from:
            found = await self._conversation(caller, branch_from, project)
            self._refuse_branch_options(found, backend=backend, model=model)
            result = await self._continue(
                caller, BRANCH, found, prompt=text, name=name, reason=reason, pane=pane,
                watch=watch, watch_timeout_minutes=watch_timeout_minutes,
                from_message_id=from_message_id, mode=mode, group=group,
                watch_group=watch_group,
            )
            return self._remember(correlation, result)
        scope = resolve_project_scope(project, caller.record, self.projects)
        if scope.fleet:
            raise QueueError(
                "invalid_project",
                "a spawn belongs to one Project; name the Project the session "
                'should start in rather than passing "fleet"',
                status=400,
            )
        project_id = scope.project_id or str(caller.record.project_id or "")
        target_project = (
            self.projects.projects.get(project_id) if project_id else None
        )
        if target_project is None:
            raise QueueError(
                "no_project", "your session is not registered to a Project", status=409
            )
        grant = await self._resolve_spawn_grant(str(target_project.root))
        if grant != "granted":
            result = await self._draft_spawn_request(
                caller, prompt=text, backend=backend, name=name, reason=reason,
                project=project, model=model, pane=pane, watch=watch,
                watch_timeout_minutes=watch_timeout_minutes, group=group,
                watch_group=watch_group,
            )
        else:
            result = await self._spawn_now(
                caller, target_project, prompt=text, backend=backend, name=name,
                reason=reason, model=model, pane=pane, group=group,
            )
        return self._remember(correlation, result)

    async def resume(
        self,
        caller: Any,
        *,
        target: str,
        prompt: str,
        name: str = "",
        reason: str = "",
        correlation_id: str | None = None,
        project: str = "",
        pane: str = "",
        watch: bool = False,
        watch_timeout_minutes: Any = None,
    ) -> dict[str, Any]:
        """Reopen a past conversation now and leave it a prompt, or draft the request.

        Starting a process on somebody's conversation is a spawn, so it takes the
        Project's `spawn_grant` and the spawn budget. A conversation that is open already
        starts nothing: the prompt goes to that session as the message it is, through
        `notify` and every bound that has.
        """
        text = self._spawn_prompt(prompt)
        if not str(target or "").strip():
            raise QueueError("invalid_body", "target must name a conversation", status=400)
        correlation = str(correlation_id or "").strip()
        if correlation and correlation in self._idempotency:
            return self._idempotency[correlation]
        found = await self._conversation(caller, target, project)
        live = found.live_session
        if live is not None and str(live.record.id) == str(caller.record.id):
            raise QueueError(
                "already_open",
                "that is your own conversation and you are in it; to pick it up later use "
                "request_schedule, and to copy it use request_spawn with branch_from",
                status=409,
            )
        if live is not None:
            if self._message_op is None:
                raise QueueError(
                    "conversation_live",
                    f"that conversation is open in session {live.record.id}; use notify",
                    status=409,
                    session_id=str(live.record.id),
                )
            message = await self._message_op(
                caller, target=str(live.record.id), body=text, reason=reason, project="fleet"
            )
            return self._remember(
                correlation,
                {
                    "status": "already_open",
                    "session_id": str(live.record.id),
                    "name": str(live.record.name),
                    "backend": str(live.record.backend),
                    "project_id": str(found.project.id),
                    "project_name": str(found.project.name),
                    "message": dict(message),
                    "note": (
                        "That conversation is already open, so nothing was started and "
                        "your prompt was left in its queue, as notify would have."
                    ),
                },
            )
        result = await self._continue(
            caller, RESUME, found, prompt=text, name=name, reason=reason, pane=pane,
            watch=watch, watch_timeout_minutes=watch_timeout_minutes,
        )
        return self._remember(correlation, result)

    def _spawn_prompt(self, prompt: str) -> str:
        """The prompt, once this install is known to let an agent ask for a session."""
        if not self.config.request_spawn_enabled:
            raise QueueError(
                "request_spawn_disabled",
                "drafted spawn requests are disabled on this mux install",
                status=403,
            )
        text = str(prompt or "").strip()
        if not text:
            raise QueueError("invalid_body", "prompt must not be empty", status=400)
        return text

    def _remember(self, correlation: str, result: dict[str, Any]) -> dict[str, Any]:
        """Keep a result under its idempotency key, so a retry returns it."""
        if not correlation:
            return result
        result = {**result, "correlation_id": correlation}
        self._idempotency[correlation] = result
        return result

    async def _conversation(self, caller: Any, named: str, project: str) -> ConversationTarget:
        if self._continuations is None:
            raise QueueError(
                "spawn_unavailable",
                "this daemon cannot continue a conversation",
                status=503,
            )
        found: ConversationTarget = await self._continuations.target(caller, named, project)
        return found

    @staticmethod
    def _refuse_branch_options(
        found: ConversationTarget, *, backend: str, model: str
    ) -> None:
        """Refuse what a branch cannot honour, rather than open something else quietly."""
        source = str(found.row.get("backend") or "")
        if backend and backend != source:
            raise QueueError(
                "invalid_backend",
                f"that conversation belongs to {source} and only {source} can open a copy "
                "of it; omit backend",
                status=400,
            )
        if model:
            raise QueueError(
                "invalid_model",
                "a branch runs on the model its conversation has; omit model",
                status=400,
            )

    async def _continue(
        self,
        caller: Any,
        kind: str,
        found: ConversationTarget,
        *,
        prompt: str,
        name: str,
        reason: str,
        pane: str,
        watch: bool,
        watch_timeout_minutes: Any,
        watch_group: SpawnWatchGroup | None = None,
        from_message_id: str = "",
        mode: str = "",
        group: str = "",
    ) -> dict[str, Any]:
        """Branch or resume ``found`` now, or draft it, per its own Project's grant."""
        backend = str(found.row.get("backend") or "")
        label = str(name or "").strip()[:80]
        if await self._resolve_spawn_grant(str(found.project.root)) != "granted":
            if kind == BRANCH and not from_message_id:
                from_message_id = await self._continuations.pin(found)
                mode = "after" if from_message_id else ""
            return await self._draft_spawn_request(
                caller, prompt=prompt, backend=backend, name=label, reason=reason,
                project=str(found.project.id), pane=pane, watch=watch,
                watch_timeout_minutes=watch_timeout_minutes, group=group,
                watch_group=watch_group,
                source={
                    "action": kind,
                    "source_run_id": found.run_id,
                    "source_name": str(found.row.get("name") or found.run_id),
                    "from_message_id": from_message_id,
                    "mode": mode,
                },
            )
        self._enforce_spawn_budget(caller)
        asker = Asker.of(caller)
        opened: Opened
        try:
            if kind == BRANCH:
                opened = await self._continuations.branch(
                    found, prompt=prompt, asker=asker, name=label,
                    message_id=from_message_id, mode=mode,
                )
            else:
                opened = await self._continuations.resume(
                    found, prompt=prompt, asker=asker, name=label
                )
        except QueueError as exc:
            if exc.code in _DIED_ON_SPAWN:
                self._count_spawn(caller, "")
            await self._report_continued(caller, kind, found, reason, outcome=exc.code)
            raise
        record = opened.session.record
        filed = ""
        if opened.opened:
            self._count_spawn(caller, str(record.id))
            filed = await self._file_in_group(caller, record, group)
        if pane:
            record.pane_hint = pane
        await self._report_continued(
            caller, kind, found, reason, outcome="spawned", record=record
        )
        fork = opened.fork or {}
        return {
            "status": "spawned" if opened.opened else "already_open",
            "grant": "granted",
            "session_id": str(record.id),
            "name": str(record.name),
            "backend": str(record.backend),
            "project_id": str(found.project.id),
            "project_name": str(found.project.name),
            "cross_project": str(found.project.id) != str(caller.record.project_id or ""),
            **({"group": filed} if filed else {}),
            "continues": {"kind": kind, "run_id": found.run_id},
            **(
                {
                    "branch_point": {
                        "from_message_id": fork.get("from_message_id"),
                        "mode": fork.get("mode"),
                        "text": fork.get("from_message_text"),
                    }
                }
                if fork
                else {}
            ),
            **(
                {
                    "message": {
                        "message_id": str(opened.message.get("id") or ""),
                        "state": str(opened.message.get("state") or ""),
                    }
                }
                if opened.message
                else {}
            ),
            "note": _QUEUED_NOTE if opened.message else _CONTINUED_NOTES[kind],
        }

    @staticmethod
    def _group_name(group: str) -> str:
        """The group asked for, refused before anything is started in it."""
        if not str(group or "").strip():
            return ""
        try:
            return clean_name(group)
        except GroupRefused as refusal:
            raise QueueError(refusal.code, str(refusal), status=400) from refusal

    async def _file_in_group(self, caller: Any, record: Any, group: str) -> str:
        """File a session this caller started, and name the group it went into."""
        if self._groups is None:
            return ""
        return str(await self._groups.spawned(caller.record, record, group=group))

    def _count_spawn(self, caller: Any, session_id: str) -> None:
        self._recent.append(
            _ControlAction(
                origin_session=str(caller.record.id),
                target_session=session_id,
                kind="spawn",
                at=self._clock(),
            )
        )

    async def _report_continued(
        self,
        caller: Any,
        kind: str,
        found: ConversationTarget,
        reason: str,
        *,
        outcome: str,
        record: Any | None = None,
    ) -> None:
        await self.events.emit(
            "agent_session_control",
            session_id=str(caller.record.id),
            source="agent",
            action=kind,
            outcome=outcome,
            target_session_id=str(record.id) if record is not None else "",
            target_name=str(record.name) if record is not None else "",
            source_run_id=found.run_id,
            origin_run_id=str(getattr(caller.record, "agent_run_id", "") or ""),
            project_id=str(found.project.id),
            reason=str(reason or "")[:500],
        )

    async def _draft_spawn_request(
        self, caller: Any, **kwargs: Any
    ) -> dict[str, Any]:
        if self._draft_spawn is None:
            raise QueueError(
                "request_spawn_unavailable",
                "spawn request storage is unavailable",
                status=503,
            )
        return dict(await self._draft_spawn(caller, **kwargs))

    async def _spawn_now(
        self,
        caller: Any,
        target_project: Any,
        *,
        prompt: str,
        backend: str,
        name: str,
        reason: str,
        model: str = "",
        pane: str = "",
        group: str = "",
    ) -> dict[str, Any]:
        if self._spawn_op is None:
            raise QueueError(
                "spawn_unavailable",
                "this daemon cannot spawn a session directly",
                status=503,
            )
        resolved_backend = backend or str(getattr(caller.record, "backend", "") or "")
        # Before the budget: a request refused for naming an unusable model has
        # not spawned anything, and charging it would let a typo spend an hour's
        # allowance.
        try:
            resolved_model = await requested_spawn_model(resolved_backend, model)
        except ValueError as exc:
            raise QueueError(
                "invalid_model", field_refusal(exc, "model"), status=400
            ) from exc
        self._enforce_spawn_budget(caller)
        body: dict[str, Any] = {
            "project_id": str(target_project.id),
            "backend": resolved_backend,
            "seed_text": prompt,
        }
        if resolved_model:
            body["model"] = resolved_model
        label = str(name or "").strip()[:80]
        if label:
            body["name"] = label
        session = await self._spawn_op(body)
        if pane:
            # A one-shot placement request, not layout: panes are per-device
            # browser state, so the daemon only records what was asked for and
            # the first browser viewing the Project claims it
            # (`routes/sessions.py`, pane-hint claim). Set after the spawn so a
            # refused spawn records nothing.
            session.record.pane_hint = pane
        # Recorded before the pane is proven, because the budget counts *attempts*.
        # A spawn that starts a process and dies has spent the same real resources
        # as one that lives, and a request that fails identically every time is
        # exactly what an hourly ceiling is for.
        self._count_spawn(caller, str(session.record.id))
        # Before the pane is proven, so its row appears in its group rather than moving
        # there a few seconds later.
        filed = await self._file_in_group(caller, session.record, group)
        failure = await self._settle_spawn(session)
        if failure is not None:
            if self._groups is not None:
                await self._groups.removed(session.record)
            await self.events.emit(
                "agent_session_control",
                session_id=str(caller.record.id),
                source="agent",
                action="spawn",
                outcome="spawn_failed",
                target_session_id=str(session.record.id),
                target_name=str(session.record.name),
                origin_run_id=str(getattr(caller.record, "agent_run_id", "") or ""),
                project_id=str(target_project.id),
                reason=str(reason or "")[:500],
            )
            raise QueueError(
                "spawn_failed",
                # The harness's own words, not mux's guess at them. Four of the
                # five CLIs refuse an unusable model this way and name it; a
                # caller that is an agent can act on that and retry with another,
                # which is the whole reason the pane is not left to die
                # unannounced.
                f"the {resolved_backend} pane exited during startup and was "
                f"discarded: {failure}",
                status=502,
            )
        await self.events.emit(
            "agent_session_control",
            session_id=str(caller.record.id),
            source="agent",
            action="spawn",
            outcome="spawned",
            target_session_id=str(session.record.id),
            target_name=str(session.record.name),
            origin_run_id=str(getattr(caller.record, "agent_run_id", "") or ""),
            project_id=str(target_project.id),
            reason=str(reason or "")[:500],
        )
        cross_project = str(target_project.id) != str(caller.record.project_id or "")
        return {
            "status": "spawned",
            "grant": "granted",
            "session_id": str(session.record.id),
            "name": str(session.record.name),
            "backend": str(session.record.backend),
            "project_id": str(target_project.id),
            "project_name": str(target_project.name),
            "cross_project": cross_project,
            **({"group": filed} if filed else {}),
            **({"model_requested": resolved_model} if resolved_model else {}),
            "note": (
                "A live session was created and seeded with your prompt. If you need "
                "an update and have no watch yet, use watch_sessions. Check its work "
                "with read_transcript."
                + (
                    " The model it is actually running is not confirmed until its "
                    "first turn produces usage: read model_status back from "
                    "get_session, where `pending` means not yet answered and "
                    "`divergent` means the flag did not take."
                    if resolved_model
                    else ""
                )
            ),
        }

    async def _settle_spawn(self, session: Any) -> str | None:
        """How the new pane died inside its settle window, or `None` if it is up.

        Only on this path, and deliberately not on the HTTP spawn a person makes.
        An operator watching a pane appear sees it die; an agent gets a session id
        and a success, plans around it, and finds out much later - or never. The
        window is a fixed cost on every agent-initiated spawn and it is the right
        trade at this one call site.

        A probe that raises must not fail a spawn that worked: this proves a pane
        is dead, and it can only ever say "no evidence" when it cannot run.
        """
        if self._settle_op is None:
            return None
        try:
            return await self._settle_op(session)
        except Exception:  # noqa: BLE001 - a failed proof is not a failed spawn
            log.warning(
                "spawn_settle_probe_failed session_id=%s",
                getattr(getattr(session, "record", None), "id", "?"),
                exc_info=True,
            )
            return None

    async def _resolve_spawn_grant(self, root: str) -> str:
        """off / draft / granted for spawning into a Project root.

        "off" collapses into "draft" here: without the `session_control`
        automation the Phase 5 inert-request path is exactly the desired default,
        so there is no separate refusal - a spawn always has the draft to fall back
        on, unlike interrupt/end which have nothing to do when disabled.
        """
        if not root or self._spawn_grant_field is None:
            return "draft"
        enabled = await self._automation_gate(root)
        if "session_control" not in enabled:
            return "draft"
        return self._spawn_grant_field(root)

    def _enforce_spawn_budget(self, caller: Any) -> None:
        budget = int(self.config.agent_spawn_hourly_budget)
        if budget <= 0:
            raise QueueError(
                "origin_budget_exhausted",
                "this install allows no agent-initiated spawns",
                status=429,
            )
        cutoff = self._clock() - _BUDGET_WINDOW_SECONDS
        used = sum(
            1
            for action in self._recent
            if action.kind == "spawn"
            and action.origin_session == str(caller.record.id)
            and action.at >= cutoff
        )
        if used >= budget:
            raise QueueError(
                "origin_budget_exhausted",
                f"this session has spawned {used} sessions in the last hour "
                f"(limit {budget})",
                status=429,
            )

    # --------------------------------------------------------------- guts

    async def _perform(
        self,
        caller: Any,
        *,
        identity: str,
        action: str,
        reason: str,
        correlation_id: str | None,
        project: str,
    ) -> dict[str, Any]:
        if not self.config.session_control_enabled:
            raise QueueError(
                "session_control_disabled",
                "agent session control is disabled on this mux install.",
                status=403,
            )
        correlation = str(correlation_id or "").strip()
        if correlation and correlation in self._idempotency:
            return self._idempotency[correlation]
        target, scope = self._resolve_target(
            caller, identity, project, allow_self=(action == "end_session")
        )
        target_root = self._project_root(target)
        grant = await self._resolve_grant(target_root)
        if grant == "off":
            raise QueueError(
                "session_control_not_enabled",
                "agent session control is not enabled for this session's Project. "
                "Enable the 'session control' automation for it.",
                status=403,
            )
        if grant == "draft":
            # A draft is inert and human-reviewed, so it is unbounded here, the
            # same as `request_spawn`. The budget and the cycle guard bound the
            # granted path, which is the one that acts.
            result = await self._draft(caller, target, action, reason, target_root)
        else:
            result = await self._act(caller, target, action, reason)
        if correlation:
            result = {**result, "correlation_id": correlation}
            self._idempotency[correlation] = result
        return result

    async def _act(
        self, caller: Any, target: Any, action: str, reason: str
    ) -> dict[str, Any]:
        self._enforce_budget(caller)
        self._enforce_cycle(caller, target)
        self._recent.append(
            _ControlAction(
                origin_session=str(caller.record.id),
                target_session=str(target.record.id),
                kind=action,
                at=self._clock(),
            )
        )
        if action == "interrupt":
            self._gate_readiness(target)
            await self._interrupt_op(target)
            await self._audit(caller, target, action, "interrupted", reason)
            return {
                "status": "interrupted",
                "action": action,
                "grant": "granted",
                **self._target_view(target),
            }
        # end_session. Self-termination is permitted and is the ordinary finished
        # worker case, but it is the caller's last act: the result returns before
        # teardown begins, and the record survives to be read back.
        is_self = str(target.record.id) == str(caller.record.id)
        await self._audit(caller, target, action, "ending", reason)
        if is_self:
            # The caller is mid-turn by definition - this is its own tool call - so
            # the end waits (bounded) for it to finish that turn and come back to its
            # prompt rather than killing it before its last words reach the
            # transcript. Nothing is typed into it until then.
            self._schedule(self._graceful_end_op(target, AGENT_END_REASON, await_prompt=True))
            return {
                "status": "ending",
                "action": action,
                "grant": "granted",
                "self": True,
                "note": (
                    "You are ending yourself. Your final turn is flushed and your "
                    "record stays readable via list_sessions(include_ended) and "
                    "get_session. This is your last action."
                ),
                **self._target_view(target),
            }
        outcome = await self._graceful_end_op(target, AGENT_END_REASON)
        return {
            "status": "ended",
            "action": action,
            "grant": "granted",
            "self": False,
            "final_state": outcome.get("final_state"),
            "graceful": outcome.get("graceful"),
            "end_reason": outcome.get("reason"),
            **self._target_view(target),
        }

    async def _draft(
        self, caller: Any, target: Any, action: str, reason: str, root: str
    ) -> dict[str, Any]:
        if self._append_observation is None:
            raise QueueError(
                "session_control_unavailable",
                "this daemon cannot store the drafted control request.",
                status=503,
            )
        verb = "interrupt" if action == "interrupt" else "end"
        body = (
            f"{self._caller_name(caller)} asks to {verb} "
            f"{self._target_name(target)}"
            + (f": {reason}" if reason.strip() else "")
        )
        request = {
            "action": action,
            "target_session_id": str(target.record.id),
            "target_name": self._target_name(target),
            "reason": str(reason or "")[:500],
            "from_session": str(caller.record.id),
            "from_name": self._caller_name(caller),
            "from_run_id": str(getattr(caller.record, "agent_run_id", "") or ""),
            "project_id": str(target.record.project_id or ""),
            "status": "pending",
        }
        appended = await self._append_observation(
            root, body, kind="control_request", request=request
        )
        request_id = str(appended.get("appended_id") or "")
        await self.events.emit(
            "agent_control_drafted",
            session_id=str(caller.record.id),
            source="agent",
            request_id=request_id,
            action=action,
            target_session_id=str(target.record.id),
            project_id=str(target.record.project_id or ""),
        )
        return {
            "status": "drafted",
            "action": action,
            "grant": "draft",
            "request_id": request_id,
            "note": (
                "This wrote an inert approval request and started nothing. A human "
                "approves it in the Fleet Queue, and the approval is what acts."
            ),
            **self._target_view(target),
        }

    # ---------------------------------------------------------- resolution

    def _resolve_target(
        self, caller: Any, identity: str, project: str, *, allow_self: bool
    ) -> tuple[Any, ProjectScope]:
        text = str(identity or "").strip()
        if not text:
            raise QueueError("unknown_target", "target session is required", status=400)
        scope = resolve_project_scope(project, caller.record, self.projects)
        if text.casefold() == "self":
            target = caller
        else:
            target = self._find_in_scope(text, scope)
            if target is None and not str(project or "").strip():
                qualifier, name = split_qualified_target(text)
                if qualifier:
                    try:
                        qualified = resolve_project_scope(
                            qualifier, caller.record, self.projects
                        )
                    except ValueError:
                        qualified = None
                    if qualified is not None:
                        found = self._find_in_scope(name, qualified)
                        if found is not None:
                            target, scope = found, qualified
        if target is None:
            # Scope miss and true miss answer identically: existence outside the
            # requested scope is never confirmed.
            raise QueueError(
                "unknown_target",
                "no such session in scope. To reach another Project, pass "
                'project:"fleet" or the Project name.',
                status=404,
            )
        if str(target.record.id) == str(caller.record.id) and not allow_self:
            raise QueueError(
                "self_not_allowed",
                "interrupt cannot target your own session; interrupt your own "
                "turn from your own terminal.",
                status=400,
            )
        if not is_agent_harness(target.record.backend):
            raise QueueError(
                "not_agent_target",
                "session control targets agent sessions only, never a shell or "
                "other pane.",
                status=400,
            )
        if self._is_daemon_owner(target):
            # In scope, but forbidden at any grant: ending the session that hosts
            # the daemon takes the daemon down (job-object inheritance). A clear
            # refusal beats a lie the caller cannot act on.
            raise QueueError(
                "forbidden_target",
                "that session hosts the running daemon; ending or interrupting it "
                "would take the daemon down, so it is never a valid target.",
                status=403,
            )
        if target.record.state in {"exited", "crashed"}:
            raise QueueError(
                "target_ended", "the target session has already ended", status=409
            )
        return target, scope

    def _find_in_scope(self, text: str, scope: ProjectScope) -> Any:
        matches = [
            session
            for session in self.sessions.sessions.values()
            if scope.admits(*record_scope(session.record))
            and (
                str(session.record.id) == text
                or str(getattr(session.record, "agent_run_id", "") or "") == text
                or str(session.record.name) == text
            )
        ]
        if len(matches) > 1:
            candidates = sorted(str(session.record.id) for session in matches)
            raise QueueError(
                "ambiguous_target",
                f'"{text}" matches {len(matches)} sessions in scope; repeat with '
                f"one of these session ids: {', '.join(candidates)}",
                status=409,
                candidates=candidates,
            )
        return matches[0] if matches else None

    # ------------------------------------------------------------- bounds

    def _enforce_budget(self, caller: Any) -> None:
        budget = int(self.config.session_control_hourly_budget)
        if budget <= 0:
            raise QueueError(
                "origin_budget_exhausted",
                "this install allows no agent session-control actions.",
                status=429,
            )
        cutoff = self._clock() - _BUDGET_WINDOW_SECONDS
        used = sum(
            1
            for action in self._recent
            if action.kind != "spawn"
            and action.origin_session == str(caller.record.id)
            and action.at >= cutoff
        )
        if used >= budget:
            raise QueueError(
                "origin_budget_exhausted",
                f"this session has taken {used} control actions in the last hour "
                f"(limit {budget}).",
                status=429,
            )

    def _enforce_cycle(self, caller: Any, target: Any) -> None:
        cutoff = self._clock() - _CYCLE_WINDOW_SECONDS
        caller_id = str(caller.record.id)
        target_id = str(target.record.id)
        if caller_id == target_id:
            return
        # A→B while B→A is a loop. If the target recently controlled the caller,
        # the caller controlling the target back closes the ring.
        for action in self._recent:
            if (
                action.at >= cutoff
                and action.origin_session == target_id
                and action.target_session == caller_id
            ):
                raise QueueError(
                    "relay_cycle",
                    "that session recently controlled yours; interrupting or "
                    "ending it back closes a control loop. Ask a human instead.",
                    status=409,
                )

    def _gate_readiness(self, target: Any) -> None:
        evaluation = self._readiness(target)
        state = str(evaluation.get("delivery_state") or "unknown")
        if state != "safe":
            # Fail closed: `blocked` refuses and `unknown` never authorizes.
            # Interrupting a session mid-approval-prompt or in a menu is
            # corruption, not a stop.
            raise QueueError(
                "readiness_not_safe",
                f"the target is not safe to interrupt (readiness: {state}). "
                "Interrupting it now could corrupt an approval prompt or a menu.",
                status=409,
                delivery_state=state,
                readiness_reason=evaluation.get("reason"),
            )

    # --------------------------------------------------------------- utils

    async def _audit(
        self, caller: Any, target: Any, action: str, outcome: str, reason: str
    ) -> None:
        await self.events.emit(
            "agent_session_control",
            session_id=str(caller.record.id),
            source="agent",
            action=action,
            outcome=outcome,
            target_session_id=str(target.record.id),
            target_name=self._target_name(target),
            origin_run_id=str(getattr(caller.record, "agent_run_id", "") or ""),
            project_id=str(target.record.project_id or ""),
            reason=str(reason or "")[:500],
        )

    def _project_root(self, session: Any) -> str:
        project_id = str(getattr(session.record, "project_id", "") or "")
        if project_id and self.projects is not None:
            project = self.projects.projects.get(project_id)
            if project is not None:
                return str(project.root)
        return ""

    @staticmethod
    def _target_view(target: Any) -> dict[str, Any]:
        return {
            "target_session_id": str(target.record.id),
            "target_name": str(target.record.name),
            "target_project_id": str(target.record.project_id or ""),
        }

    @staticmethod
    def _caller_name(caller: Any) -> str:
        return str(getattr(caller.record, "name", "") or caller.record.id)

    @staticmethod
    def _target_name(target: Any) -> str:
        return str(getattr(target.record, "name", "") or target.record.id)

    def _schedule(self, coro: Awaitable[Any]) -> None:
        task = asyncio.ensure_future(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _resolve_grant(self, root: str) -> str:
        """The effective grant for a Project root: off / draft / granted.

        `off` means the `session_control` automation is switched off for the
        Project (it is on by default since 2026-08-25, withdrawn with an
        explicit `session_control = false`); the draft/granted split lives in
        the Project config field, which now also defaults to `granted` and is
        lowered by writing `draft`.
        """
        if not root:
            return "off"
        enabled = await self._automation_gate(root)
        if "session_control" not in enabled:
            return "off"
        return self._grant_field(root)
