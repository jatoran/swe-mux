"""Writing schedules: the one place a schedule is created, approved, or withdrawn.

There are two authors and one write path. A **person** writes a schedule from the
Schedule tab, and it carries their authority exactly as before. An **agent** writes one
through `mux.request_schedule`, and it carries the authority its *target* Project
granted agents - `schedule_grant`, resolved through the same four layers every other
agent authority field uses (`agent_authority.py`) - decided by
`schedules.agent_schedule_verdict`.

An agent's schedule may be anything a person's may be. The definition is validated by
the same `parse_spec`, so the trigger grammar, the horizons and the overlap policy are
one set of rules for both authors, and nothing here limits how often an agent's
schedule fires, how long it lives, or how many of them a Project holds. Bounds of that
kind existed (a frequency line, a forced expiry, a per-Project cap) and were removed:
each one refused a schedule its author meant, and none of them protected anything the
Project's own level does not.

What is left is authority and one brake:

- **Authority.** The target Project's `schedule_grant` says whether the schedule is
  armed directly (`granted`, the default) or written as a pending request a person
  approves (`draft`).
- **Revocation.** `scheduler.py` re-judges an agent-armed schedule at every fire, so
  lowering the Project's level converts it back into a pending request instead of
  letting it keep the authority it was armed under.
- **Rate.** At most `agent_schedule_hourly_budget` requests per agent session per hour,
  counted from the table so the budget survives a daemon restart. This bounds a
  *looping* author, not a busy one: it is set far above anything a working agent asks
  for, and it is the only thing between a retry loop and a table of schedules.

A pending request is the schedule row itself (`schedule_store.py`), never a second copy
of the definition: the Fleet Queue and the Schedule tab both read the row, and
approving it is one conditional update that two devices cannot both win.

**Agents may change each other's schedules.** Where the schedule's own Project grants
agents direct scheduling, any agent may edit, pause, re-arm or cancel a schedule any
agent wrote (`_changeable`). One that could only be touched by the session that wrote
it outlived every session able to stop it. A schedule a *person* wrote is still theirs,
and a Project at `draft` still puts a person in front of all of it.

**MCP is transport, not authority.** `mcp.py` translates arguments and nothing else;
every bound lives here, so the HTTP route a person uses and the tool an agent uses
cannot drift into two definitions of a legal schedule.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime
from typing import Any

from .conversation_target import resolve_conversation_target
from .harness import is_agent_harness
from .mcp_contract import tool_flag
from .project_scope import resolve_project_scope
from .prompt_queue import QueueError
from .schedule_store import (
    APPROVAL_APPROVED,
    APPROVAL_DISMISSED,
    APPROVAL_GRANTED,
    APPROVAL_PENDING,
    AUTHOR_AGENT,
    DISABLED_AWAITING_APPROVAL,
    DISABLED_CANCELLED,
    DISABLED_DISMISSED,
    DISABLED_PAUSED,
    AgentEdit,
    ScheduleAuthor,
    ScheduleStore,
)
from .scheduler import spec_from_row
from .schedules import (
    FREQUENCY_COUNT_CEILING,
    SCHEDULE_GRANT_GRANTED,
    ScheduleError,
    ScheduleSpec,
    agent_schedule_verdict,
    fires_per_day,
    first_occurrence,
    next_occurrence,
    parse_spec,
    resolve_wall,
)
from .session_resume import resumable_refusal
from .spawn_contract import field_refusal, requested_spawn_model

log = logging.getLogger(__name__)

# The four ways an agent names *when*. Exactly one per request, so a body can never
# carry both a cron expression and an interval the way a partial-update surface does.
TRIGGER_ARGS = ("at", "in_minutes", "cron", "every_minutes")
# What `update_schedule` can change. Which conversation a resume reopens is absent on
# purpose: another target is another schedule.
UPDATE_ARGS = (
    "label",
    "prompt",
    *TRIGGER_ARGS,
    "timezone",
    "expires_in_days",
    "overlap",
    "daily_run_cap",
    "catch_up",
    "when_live",
    "backend",
    "model",
    "name",
    "group",
)
# What an agent's run on demand reports, per outcome: the run row's outcome names what
# happened, and this says what to do next, because the caller acts on the text.
RUN_NOTES = {
    "spawned": "A new session started from this schedule's own prompt, model and backend. "
    "Its regular timing is unchanged; check on it with get_session.",
    "delivered": "Its conversation was already open, so the prompt was queued into it "
    "instead of opening a second one.",
    "skipped": "Nothing ran; reason says which of the schedule's own rules stopped it "
    "(its overlap rule, its daily cap, the Project opt-in or the install switch). Its "
    "regular timing is unchanged.",
    "failed": "It tried and failed to start; reason says why. Its regular timing is "
    "unchanged.",
}
# A one-off must be at least this far ahead. A "schedule" for the current minute is a
# spawn the agent should have made directly, and it races the sweep that would fire it.
MIN_ONCE_LEAD_SECONDS = 60.0
# How recent a decided request still shows in the Fleet Queue.
DECIDED_VISIBLE_SECONDS = 7 * 86_400.0
# How many upcoming fire times a result spells out.
PREVIEW_FIRES = 3
# Prompt excerpt length in listings: enough to recognise a schedule, small enough that
# a list of twenty-five does not cost a context window.
LISTING_PROMPT_CHARS = 240
# Listing bounds.
DEFAULT_LIST_LIMIT = 25
MAX_LIST_LIMIT = 100


def _instant(epoch: float | None) -> dict[str, Any] | None:
    """An instant as both a number and the host's own wall clock, for an agent to read."""
    if epoch is None:
        return None
    local = datetime.fromtimestamp(float(epoch)).astimezone()
    return {"epoch": round(float(epoch), 3), "local": local.isoformat(timespec="minutes")}


def upcoming_fires(spec: ScheduleSpec, *, now: float, count: int = PREVIEW_FIRES) -> list[float]:
    """The next few instants this definition would fire, from the code that fires it."""
    fires: list[float] = []
    following = first_occurrence(spec, now=now)
    while following is not None and len(fires) < count:
        if spec.expires_at is not None and following >= spec.expires_at:
            break
        fires.append(following)
        following = next_occurrence(spec, following)
    return fires


def cadence_text(row: dict[str, Any]) -> str:
    """The trigger in words, for an agent. The browser renders its own, localized."""
    kind = str(row.get("trigger_kind") or "")
    if kind == "once":
        moment = _instant(row.get("run_at"))
        return f"once at {moment['local']}" if moment else "once (time not set)"
    if kind == "interval":
        seconds = float(row.get("interval_seconds") or 0)
        return f"every {round(seconds / 60)} minutes"
    zone = str(row.get("timezone") or "") or "this host's local time"
    return f"cron '{row.get('cron')}' ({zone})"


def schedule_state(row: dict[str, Any], *, now: float | None = None) -> str:
    """One word for where a schedule stands, derived from the row."""
    moment = time.time() if now is None else now
    approval = str(row.get("approval_state") or "")
    reason = str(row.get("disabled_reason") or "")
    if approval == APPROVAL_PENDING:
        return "awaiting_approval"
    if approval == APPROVAL_DISMISSED:
        return "dismissed"
    if row.get("enabled"):
        expires = row.get("expires_at")
        if isinstance(expires, int | float) and expires <= moment:
            return "expired"
        return "armed"
    if reason in {"expired", "cancelled", "completed"}:
        return reason
    return "paused"


class ScheduleAuthoringService:
    """Creates, approves, dismisses and withdraws schedules for both kinds of author."""

    def __init__(
        self,
        *,
        store: ScheduleStore,
        projects: Any,
        sessions: Any,
        config: Any,
        events: Any,
        automation_gate: Callable[[str], Awaitable[frozenset[str]]],
        schedule_grant: Callable[[str], str],
        history: Any = None,
        enqueue: Callable[..., Awaitable[dict[str, Any]]] | None = None,
        delivery_brake: Callable[[], Awaitable[str | None]] | None = None,
        run_now: Callable[..., Awaitable[dict[str, Any] | None]] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        # The scheduler's own run-now path (`ScheduleService.run_now`), so an agent's run
        # on demand meets exactly the guards a timer fire and a person's press do.
        self._run_now = run_now
        self.projects = projects
        self.sessions = sessions
        self.config = config
        self.events = events
        self._gate = automation_gate
        self._grant = schedule_grant
        self._history = history
        self._enqueue = enqueue
        self._delivery_brake = delivery_brake
        self._clock = clock

    # ------------------------------------------------------------- people

    async def create_for_person(
        self, project: Any, body: dict[str, Any]
    ) -> dict[str, Any]:
        """A person's schedule. Their authority, armed on save, as it always was."""
        now = self._clock()
        spec = parse_spec(body, now=now)
        row = await self.store.create(
            project_id=str(project.id),
            project_root=str(project.root),
            spec=spec,
            next_fire_at=first_occurrence(spec, now=now),
            now=now,
            fires_per_day=fires_per_day(spec, now=now),
        )
        log.info(
            "schedule_created schedule_id=%s project_id=%s author=user trigger=%s action=%s",
            row["id"],
            project.id,
            spec.trigger_kind,
            spec.action,
        )
        await self._changed(row, source="user", action="created")
        return row

    async def decide(
        self, schedule_id: str, decision: str, *, decided_by: str
    ) -> dict[str, Any]:
        """Approve or dismiss an agent's pending schedule request.

        Approval is the human act that arms it, so it is armed from *now*: a one-off
        whose moment passed while it waited fires on the next sweep, because the
        person approving it has just read the time on the card and said yes.
        """
        if decision not in {"approve", "dismiss"}:
            raise QueueError("invalid_decision", "decision must be approve or dismiss", status=400)
        row = await self.store.get(schedule_id)
        if row is None or str(row.get("author_kind")) != AUTHOR_AGENT:
            raise QueueError("not_found", "no such agent schedule request", status=404)
        if str(row.get("approval_state")) != APPROVAL_PENDING:
            raise QueueError(
                "already_decided",
                f"this request is already {row.get('approval_state') or 'decided'}",
                status=409,
            )
        now = self._clock()
        if decision == "dismiss":
            updated = await self.store.set_approval(
                schedule_id,
                expected=(APPROVAL_PENDING,),
                state=APPROVAL_DISMISSED,
                enabled=False,
                next_fire_at=None,
                disabled_reason=DISABLED_DISMISSED,
                decided_by=decided_by,
                now=now,
            )
        else:
            spec = spec_from_row(row)
            if spec.expires_at is not None and spec.expires_at <= now:
                raise QueueError(
                    "expired",
                    "this request's end date passed before it was approved; dismiss it "
                    "and ask the agent for a new one",
                    status=409,
                )
            following = first_occurrence(spec, now=now)
            if following is None and spec.trigger_kind == "once":
                following = now
            updated = await self.store.set_approval(
                schedule_id,
                expected=(APPROVAL_PENDING,),
                state=APPROVAL_APPROVED,
                enabled=True,
                next_fire_at=following,
                disabled_reason="",
                decided_by=decided_by,
                now=now,
            )
        if updated is None:
            raise QueueError("already_decided", "this request was decided elsewhere", status=409)
        verb = "approved" if decision == "approve" else "dismissed"
        log.info(
            "agent_schedule_decided schedule_id=%s project_id=%s decision=%s decided_by=%s",
            schedule_id,
            updated["project_id"],
            verb,
            decided_by,
        )
        await self._changed(updated, source="user", action=verb)
        await self._tell_author(updated, verb)
        return updated

    async def approval_cards(self, *, project_id: str | None = None) -> list[dict[str, Any]]:
        """Agent schedule requests for the Fleet Queue: pending, plus recent decisions.

        Each card carries what a person needs to decide without opening anything
        else - the measured frequency, the next fire times from the code that will
        fire them, the end date, and why it needed them - because a cron expression is
        the one field here whose meaning cannot be read off its own text.
        """
        now = self._clock()
        rows = await self.store.approval_requests(
            project_id=project_id, decided_since=now - DECIDED_VISIBLE_SECONDS
        )
        cards: list[dict[str, Any]] = []
        for row in rows:
            project = self.projects.projects.get(str(row.get("project_id") or ""))
            spec = spec_from_row(row)
            cards.append(
                {
                    **row,
                    "project_name": project.name if project is not None else "",
                    "status": str(row.get("approval_state") or APPROVAL_PENDING),
                    "preview_fires": upcoming_fires(spec, now=now),
                    "scheduled_runs_opted_in": (
                        "scheduled_runs" in await self._gate(str(project.root))
                        if project is not None
                        else False
                    ),
                }
            )
        return cards

    # -------------------------------------------------------------- agents

    async def request(self, caller: Any, args: dict[str, Any]) -> dict[str, Any]:
        """`mux.request_schedule`: arm a schedule, or file it for approval.

        Every refusal is a typed `QueueError` whose message names the next call that
        would work, because the caller is an agent that will act on the text.
        """
        dry_run = tool_flag(args, "dry_run")
        now = self._clock()
        if not bool(getattr(self.config, "scheduled_runs_enabled", True)):
            raise QueueError(
                "scheduled_runs_disabled",
                "scheduled runs are switched off for this whole install, so nothing "
                "would fire; tell the operator if a schedule is needed",
                status=403,
            )
        action = str(args.get("action") or ("resume" if args.get("target") else "spawn"))
        if action not in {"spawn", "resume"}:
            raise QueueError("invalid_action", "action must be spawn or resume", status=400)
        resume_row: dict[str, Any] | None = None
        if action == "resume":
            resume_row, project = await self._resume_target(caller, args)
        else:
            project = self._spawn_project(caller, args)
        trigger = self._trigger(args, now=now)
        body = self._body(args, action=action, trigger=trigger, resume_row=resume_row)
        lifetime_days = self._lifetime_days(args, recurring=trigger["trigger_kind"] != "once")
        if lifetime_days is not None:
            body["expires_at"] = now + lifetime_days * 86_400.0
        try:
            spec = parse_spec(body, now=now)
        except ScheduleError as exc:
            raise QueueError(exc.code, str(exc), status=400, fields=exc.fields) from exc
        if action == "spawn":
            spec = await self._resolve_model(spec, caller)
        frequency = fires_per_day(spec, now=now)
        level = self._grant(str(project.root))
        opted_in = "scheduled_runs" in await self._gate(str(project.root))
        verdict = agent_schedule_verdict(level, opted_in=opted_in)
        existing = await self._duplicate(caller, project, spec)
        if existing is not None:
            return await self._agent_view(
                existing, caller, status="already_scheduled", now=now, extra={
                    "note": "An identical schedule you wrote is already in place; nothing new "
                    "was created. Cancel it with cancel_schedule if it is no longer wanted.",
                },
            )
        requests_left = await self._check_budget(caller, now=now)
        fires = [_instant(moment) for moment in upcoming_fires(spec, now=now)]
        if dry_run:
            return {
                "status": "dry_run",
                "would": "arm" if verdict.direct else "file for approval",
                "approval_reason": verdict.reason or None,
                "project_id": str(project.id),
                "project_name": str(project.name),
                "schedule_grant": level,
                "fires_per_day": frequency,
                "next_fires": fires,
                "expires_at": _instant(spec.expires_at),
                "overlap": spec.overlap,
                "requests_left_this_hour": requests_left,
                "note": "Nothing was written. Repeat the call without dry_run to create it.",
            }
        author = self._author(caller, str(args.get("reason") or ""))
        row = await self.store.create(
            project_id=str(project.id),
            project_root=str(project.root),
            spec=spec,
            next_fire_at=first_occurrence(spec, now=now) if verdict.direct else None,
            now=now,
            author=author,
            enabled=verdict.direct,
            disabled_reason="" if verdict.direct else DISABLED_AWAITING_APPROVAL,
            approval_state=APPROVAL_GRANTED if verdict.direct else APPROVAL_PENDING,
            approval_reason=verdict.reason,
            fires_per_day=frequency,
        )
        log.info(
            "agent_schedule_created schedule_id=%s project_id=%s author_session=%s "
            "author_run=%s action=%s trigger=%s fires_per_day=%s overlap=%s expires_at=%s "
            "level=%s verdict=%s",
            row["id"],
            project.id,
            author.session_id,
            author.run_id,
            spec.action,
            spec.trigger_kind,
            frequency,
            spec.overlap,
            spec.expires_at,
            level,
            "armed" if verdict.direct else "pending",
        )
        await self._changed(
            row, source="agent", action="created" if verdict.direct else "requested"
        )
        extra: dict[str, Any] = {"note": await self._created_note(row, spec, verdict.direct)}
        return await self._agent_view(
            row,
            caller,
            status="scheduled" if verdict.direct else "awaiting_approval",
            now=now,
            extra=extra,
        )

    async def cancel(self, caller: Any, schedule_id: str, reason: str = "") -> dict[str, Any]:
        """`mux.cancel_schedule`: withdraw a schedule an agent wrote.

        Disarmed rather than deleted, so its run history and the record of what was
        asked for stay readable. Whose it may be is `_changeable`'s rule.
        """
        row = await self._changeable(caller, schedule_id, editing=False)
        if not row.get("enabled") and str(row.get("approval_state")) != APPROVAL_PENDING:
            return await self._agent_view(
                row, caller, status="already_inactive", now=self._clock(), extra={
                    "note": "It was not armed, so there was nothing to cancel.",
                },
            )
        now = self._clock()
        expected = (str(row.get("approval_state") or ""),)
        state = (
            APPROVAL_DISMISSED
            if str(row.get("approval_state")) == APPROVAL_PENDING
            else str(row.get("approval_state") or "")
        )
        updated = await self.store.set_approval(
            str(row["id"]),
            expected=expected,
            state=state,
            enabled=False,
            next_fire_at=None,
            disabled_reason=DISABLED_CANCELLED,
            now=now,
        )
        if updated is None:
            raise QueueError(
                "changed",
                "the schedule changed while it was being cancelled; read it again",
                status=409,
            )
        log.info(
            "agent_schedule_cancelled schedule_id=%s project_id=%s by_session=%s "
            "author_session=%s reason=%r",
            updated["id"],
            updated["project_id"],
            caller.record.id,
            updated["author_session_id"],
            str(reason or "")[:200],
        )
        await self._changed(updated, source="agent", action="cancelled", caller=caller)
        return await self._agent_view(updated, caller, status="cancelled", now=now)

    async def update(self, caller: Any, args: dict[str, Any]) -> dict[str, Any]:
        """`mux.update_schedule`: change a schedule an agent wrote, pause it, or re-arm it.

        Partial, unlike the Schedule tab's save: what is not named stays as it is, because
        an agent asked to move a run to 9:00 should not have to restate its prompt. The
        result is still validated whole by `parse_spec`, so a half-legal definition cannot
        be reached by changing one field of a legal one.
        """
        row = await self._changeable(caller, str(args.get("schedule_id") or ""), editing=True)
        given = [name for name in UPDATE_ARGS if args.get(name) is not None]
        was_armed = bool(row.get("enabled"))
        armed = tool_flag(args, "enabled", default=was_armed)
        if not given and args.get("enabled") is None:
            raise QueueError(
                "nothing_to_change",
                "name at least one thing to change, e.g. prompt, cron, model, or enabled",
                status=400,
            )
        state = str(row.get("approval_state") or "")
        if state == APPROVAL_DISMISSED:
            raise QueueError(
                "dismissed",
                "this request was dismissed or withdrawn before anyone approved it, so there "
                "is nothing to change; write a new one only if the operator asks for it",
                status=409,
            )
        if state == APPROVAL_PENDING and armed:
            raise QueueError(
                "awaiting_approval",
                "a person has to approve this request before it can be armed; you can still "
                "edit it while it waits",
                status=409,
            )
        if armed and int(getattr(self.config, "agent_schedule_hourly_budget", 60)) <= 0:
            raise QueueError(
                "agent_schedules_disabled",
                "this install does not let agents arm schedules; ask the operator",
                status=403,
            )
        now = self._clock()
        if not given and armed == was_armed:
            return await self._agent_view(row, caller, status="unchanged", now=now)
        spec = spec_from_row(row)
        if given:
            spec = await self._edited(spec, caller, args, now=now)
        retimed = any(args.get(name) is not None for name in (*TRIGGER_ARGS, "timezone"))
        following: float | None = None
        if armed:
            # A schedule whose time nobody touched keeps the fire it is waiting on:
            # renaming a six-hourly one must not push its next run six hours out.
            kept = row.get("next_fire_at") if was_armed and not retimed else None
            following = float(kept) if kept is not None else first_occurrence(spec, now=now)
            if following is None or (spec.expires_at is not None and spec.expires_at <= now):
                raise QueueError(
                    "would_not_fire",
                    "its time or its end date has already passed, so armed it would never "
                    "fire; pass a new at, in_minutes, cron, every_minutes or expires_in_days",
                    status=409,
                )
        disabled_reason = str(row.get("disabled_reason") or "")
        if armed:
            disabled_reason = ""
        elif was_armed:
            disabled_reason = DISABLED_PAUSED
        rewrote = spec.prompt != str(row.get("prompt") or "") and not self._owns(caller, row)
        updated = await self.store.replace(
            str(row["id"]),
            spec=spec,
            next_fire_at=following,
            revision=int(row["revision"]),
            now=now,
            fires_per_day=fires_per_day(spec, now=now),
            agent_edit=AgentEdit(
                enabled=armed,
                disabled_reason=disabled_reason,
                author=self._author(
                    caller, str(args.get("reason") or row.get("request_reason") or "")
                )
                if rewrote
                else None,
            ),
        )
        if updated is None:
            raise QueueError(
                "changed",
                "the schedule changed while you were editing it; read it again",
                status=409,
            )
        log.info(
            "agent_schedule_updated schedule_id=%s project_id=%s by_session=%s "
            "author_session=%s fields=%s armed=%s re_authored=%s reason=%r",
            updated["id"],
            updated["project_id"],
            caller.record.id,
            row["author_session_id"],
            ",".join(given) or "-",
            armed,
            rewrote,
            str(args.get("reason") or "")[:200],
        )
        await self._changed(updated, source="agent", action="updated", caller=caller)
        extra: dict[str, Any] = {}
        if rewrote:
            extra["note"] = (
                "You rewrote its prompt, so it is now attributed to you when it runs."
            )
        return await self._agent_view(updated, caller, status="updated", now=now, extra=extra)

    async def run(self, caller: Any, args: dict[str, Any]) -> dict[str, Any]:
        """`mux.run_schedule`: fire a schedule once, now, as its own definition says.

        The schedule's prompt, model and backend, through the scheduler's run-now path,
        with its own occurrence key - so its cadence and next fire are untouched and the
        run lands in its history as `origin = 'agent'`, naming this session. Every fire
        guard still applies: the install switch, the Project opt-in, the daily cap, the
        overlap rule, and the Project's `schedule_grant` as it stands now.

        Who may is exactly who may change the schedule (`_changeable` with editing): an
        agent's schedule in a Project whose level is `granted`. A person's schedule is
        theirs, and so is pressing Run now on it. A request nobody has approved yet has
        no authority to run on. The hourly budget is the one that already bounds an
        agent author, counted over its runs, so a looping caller stops there rather than
        at the overlap rule.
        """
        if self._run_now is None:
            raise QueueError(
                "unavailable", "running a schedule now is not available here", status=503
            )
        if not bool(getattr(self.config, "scheduled_runs_enabled", True)):
            raise QueueError(
                "scheduled_runs_disabled",
                "scheduled runs are switched off for this whole install, so nothing "
                "would run; tell the operator if it is needed",
                status=403,
            )
        row = await self._changeable(caller, str(args.get("schedule_id") or ""), editing=True)
        if str(row.get("approval_state")) in {APPROVAL_PENDING, APPROVAL_DISMISSED}:
            raise QueueError(
                "not_approved",
                "a person has not approved this schedule request, so it has no authority "
                "to run on; it runs once it is approved",
                status=409,
            )
        now = self._clock()
        budget = int(getattr(self.config, "agent_schedule_hourly_budget", 60))
        if budget <= 0:
            raise QueueError(
                "agent_schedules_disabled",
                "this install does not let agents run schedules; ask the operator",
                status=403,
            )
        used = await self.store.agent_runs_since(str(caller.record.id), now - 3600.0)
        if used >= budget:
            log.warning(
                "agent_schedule_run_budget_exhausted session_id=%s used=%d budget=%d",
                caller.record.id,
                used,
                budget,
            )
            raise QueueError(
                "origin_budget_exhausted",
                f"this session has asked for {used} schedule runs in the last hour, the "
                "most this install allows; wait, or ask the operator",
                status=429,
            )
        record = caller.record
        run = await self._run_now(
            str(row["id"]),
            requested_by=str(record.id),
            requested_by_name=str(getattr(record, "name", "") or record.id),
        )
        if run is None:
            raise QueueError(
                "not_found", "no schedule with that id; list_schedules shows them", status=404
            )
        outcome = str(run.get("outcome") or "")
        log.info(
            "agent_schedule_run schedule_id=%s project_id=%s by_session=%s run_id=%s "
            "outcome=%s session_id=%s reason=%r why=%r",
            row["id"],
            row["project_id"],
            record.id,
            run.get("id"),
            outcome,
            run.get("session_id"),
            str(run.get("reason") or "")[:200],
            str(args.get("reason") or "")[:200],
        )
        current = await self.store.get(str(row["id"])) or row
        return await self._agent_view(
            current,
            caller,
            status=outcome or "started",
            now=self._clock(),
            extra={
                "run": {
                    "run_id": run.get("id"),
                    "outcome": outcome,
                    "reason": run.get("reason") or None,
                    "session_id": run.get("session_id"),
                    "origin": run.get("origin"),
                },
                "note": RUN_NOTES.get(outcome, ""),
            },
        )

    async def list_for_agent(self, caller: Any, args: dict[str, Any]) -> dict[str, Any]:
        """`mux.list_schedules`: what is scheduled in a scope, and what the rules are."""
        scope = resolve_project_scope(args.get("project"), caller.record, self.projects)
        mine = tool_flag(args, "mine")
        include_inactive = tool_flag(args, "include_inactive")
        limit = max(1, min(int(args.get("limit") or DEFAULT_LIST_LIMIT), MAX_LIST_LIMIT))
        now = self._clock()
        rows = await self.store.list_schedules(None if scope.fleet else scope.project_id or None)
        if not scope.fleet and not scope.project_id:
            rows = []
        selected: list[dict[str, Any]] = []
        for row in rows:
            if mine and not self._owns(caller, row):
                continue
            state = schedule_state(row, now=now)
            if not include_inactive and state not in {"armed", "awaiting_approval"}:
                continue
            selected.append(row)
        selected.sort(
            key=lambda item: (
                0 if item.get("enabled") else 1,
                float(item.get("next_fire_at") or float("inf")),
            )
        )
        result: dict[str, Any] = {
            "project_scope": scope.requested,
            "schedules": [
                self._compact(row, caller, now=now) for row in selected[:limit]
            ],
            "truncated": len(selected) > limit,
        }
        if not scope.fleet and scope.project_id:
            project = self.projects.projects.get(scope.project_id)
            if project is not None:
                result["policy"] = await self._policy(caller, project, now=now)
        return result

    # ------------------------------------------------------------ helpers

    async def _changeable(
        self, caller: Any, schedule_id: str, *, editing: bool
    ) -> dict[str, Any]:
        """The schedule this agent wants to change, or a refusal saying why it may not.

        The level is the schedule's own Project's, the one that decides whether an agent
        may write there: an agent that could write this schedule may change it, and it
        makes no difference which agent did write it. At `draft` a person reads every
        definition first, so an edit would be a way past them - the author may still
        withdraw its own, and that is all.
        """
        row = await self.store.get(str(schedule_id or "").strip())
        if row is None:
            raise QueueError(
                "not_found", "no schedule with that id; list_schedules shows them", status=404
            )
        if str(row.get("author_kind")) != AUTHOR_AGENT:
            raise QueueError(
                "not_yours",
                "a person wrote that schedule, so it is theirs to change; ask the operator",
                status=403,
            )
        own = self._owns(caller, row)
        if own and not editing:
            return row
        project = self.projects.projects.get(str(row.get("project_id") or ""))
        if project is None or self._grant(str(project.root)) != SCHEDULE_GRANT_GRANTED:
            raise QueueError(
                "not_granted",
                "a person approves every agent schedule in that Project, so this one cannot "
                "be changed directly; "
                + (
                    "cancel it and request a new one"
                    if own
                    else "another session wrote it, so ask the operator"
                ),
                status=403,
            )
        return row

    @staticmethod
    def _author(caller: Any, reason: str) -> ScheduleAuthor:
        record = caller.record
        return ScheduleAuthor(
            kind=AUTHOR_AGENT,
            session_id=str(record.id),
            run_id=str(getattr(record, "agent_run_id", "") or ""),
            name=str(getattr(record, "name", "") or record.id),
            project_id=str(getattr(record, "project_id", "") or ""),
            reason=reason[:500],
        )

    async def _edited(
        self, spec: ScheduleSpec, caller: Any, args: dict[str, Any], *, now: float
    ) -> ScheduleSpec:
        """The definition with the named changes laid over it, validated as a whole."""
        body = spec.as_dict()
        if spec.action == "spawn":
            # The stored row fills a target in for every schedule, and `parse_spec` refuses
            # one on a spawn rather than dropping it.
            for name in ("target_run_id", "target_kind", "target_cut_message_id"):
                del body[name]
        for name in ("prompt", "overlap", "daily_run_cap", "when_live"):
            if args.get(name) is not None:
                body[name] = args[name]
        if args.get("label") is not None:
            body["label"] = str(args["label"]).strip()[:80]
        if args.get("name") is not None:
            body["session_name"] = str(args["name"]).strip()[:80]
        if args.get("group") is not None:
            # "" takes it out of its group, the way an empty `set_session_group` does.
            body["group"] = str(args["group"])
        body["catch_up"] = tool_flag(args, "catch_up", default=spec.catch_up)
        zone = str(args["timezone"]).strip() if args.get("timezone") is not None else spec.timezone
        if any(args.get(name) not in (None, "") for name in TRIGGER_ARGS):
            # One trigger replaces the other whole, so no half of the old one survives. The
            # zone does: moving a Chicago schedule to 9:00 means 9:00 in Chicago.
            body.update({"cron": "", "interval_seconds": None, "run_at": None, "timezone": ""})
            body.update(self._trigger({**args, "timezone": zone}, now=now))
        else:
            body["timezone"] = zone
        recurring = body["trigger_kind"] != "once"
        if not recurring or args.get("expires_in_days") == 0:
            body["expires_at"] = None
        if args.get("expires_in_days") not in (None, 0):
            days = self._lifetime_days(args, recurring=recurring)
            body["expires_at"] = now + days * 86_400.0 if days is not None else None
        remodelled = args.get("backend") is not None or args.get("model") is not None
        if args.get("backend") is not None and str(args["backend"]) != spec.backend:
            # A model and a launch profile belong to the harness they were chosen for.
            body.update({"backend": str(args["backend"]), "model": "", "profile_id": ""})
        if args.get("model") is not None:
            body["model"] = str(args["model"])
        try:
            edited = parse_spec(body, now=now)
        except ScheduleError as exc:
            raise QueueError(exc.code, str(exc), status=400, fields=exc.fields) from exc
        if remodelled and edited.action == "spawn":
            edited = await self._resolve_model(edited, caller)
        return edited

    def _spawn_project(self, caller: Any, args: dict[str, Any]) -> Any:
        scope = resolve_project_scope(args.get("project"), caller.record, self.projects)
        if scope.fleet:
            raise QueueError(
                "invalid_project",
                'a schedule belongs to one Project; name it rather than passing "fleet"',
                status=400,
            )
        project = self.projects.projects.get(scope.project_id) if scope.project_id else None
        if project is None:
            raise QueueError(
                "no_project",
                "your session is not registered to a Project; pass project to name one",
                status=409,
            )
        return project

    async def _resume_target(
        self, caller: Any, args: dict[str, Any]
    ) -> tuple[dict[str, Any], Any]:
        """The history row a resume reopens, and the Project it reopens in."""
        target = await resolve_conversation_target(
            caller,
            args.get("target"),
            args.get("project"),
            sessions=self.sessions,
            projects=self.projects,
            history=self._history,
        )
        row, project = target.row, target.project
        refusal = resumable_refusal(
            row,
            projects=self.projects,
            adapters=getattr(self.sessions, "adapters", {}),
            target_project_id=str(project.id),
        )
        # A missing transcript can be a moved one the resume path repairs on its own
        # (`transcript_repair`), so only the refusals no repair can undo stop the write.
        if refusal is not None and refusal.code != "transcript_unavailable":
            raise QueueError(refusal.code, str(refusal), status=409)
        return row, project

    def _trigger(self, args: dict[str, Any], *, now: float) -> dict[str, Any]:
        given = [name for name in TRIGGER_ARGS if args.get(name) not in (None, "")]
        if len(given) != 1:
            raise QueueError(
                "invalid_trigger",
                "name exactly one of: at (an ISO-8601 time), in_minutes (one-off, from "
                "now), cron (five fields, recurring), every_minutes (recurring)",
                status=400,
            )
        kind = given[0]
        timezone = str(args.get("timezone") or "").strip()
        value = args.get(kind)
        if kind == "in_minutes":
            minutes = self._number(value, "in_minutes")
            if minutes * 60.0 < MIN_ONCE_LEAD_SECONDS:
                raise QueueError(
                    "too_soon",
                    "in_minutes must be at least 1; to start work now, use request_spawn "
                    "or request_resume",
                    status=400,
                )
            return {"trigger_kind": "once", "run_at": now + minutes * 60.0}
        if kind == "at":
            run_at = self._parse_at(str(value), timezone)
            if run_at < now + MIN_ONCE_LEAD_SECONDS:
                raise QueueError(
                    "too_soon",
                    "that time is in the past or under a minute away; to start work now, "
                    "use request_spawn or request_resume",
                    status=400,
                )
            return {"trigger_kind": "once", "run_at": run_at, "timezone": timezone}
        if kind == "every_minutes":
            minutes = self._number(value, "every_minutes")
            return {"trigger_kind": "interval", "interval_seconds": minutes * 60.0}
        return {"trigger_kind": "cron", "cron": str(value).strip(), "timezone": timezone}

    @staticmethod
    def _number(value: Any, name: str) -> float:
        if isinstance(value, bool):
            raise QueueError("invalid_trigger", f"{name} must be a number", status=400)
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise QueueError("invalid_trigger", f"{name} must be a number", status=400) from exc
        if number <= 0:
            raise QueueError("invalid_trigger", f"{name} must be positive", status=400)
        return number

    @staticmethod
    def _parse_at(text: str, timezone: str) -> float:
        """An ISO-8601 instant. A time with no offset means `timezone`, else this host."""
        try:
            moment = datetime.fromisoformat(text.strip())
        except ValueError as exc:
            raise QueueError(
                "invalid_trigger",
                f"at {text!r} is not an ISO-8601 time; use e.g. 2026-11-08T09:00 or "
                "2026-11-08T09:00:00-06:00",
                status=400,
            ) from exc
        if moment.tzinfo is not None:
            return moment.timestamp()
        try:
            return resolve_wall(timezone).epoch(moment.replace(second=0, microsecond=0))
        except ScheduleError as exc:
            raise QueueError(exc.code, str(exc), status=400) from exc

    @staticmethod
    def _lifetime_days(args: dict[str, Any], *, recurring: bool) -> float | None:
        """How long a recurring schedule runs, or None for "until someone stops it".

        An end date is the author's choice, exactly as it is for a person: unset means
        the schedule runs until it is cancelled or paused. How far ahead one may be
        set is `parse_spec`'s rule (`MAX_EXPIRY_HORIZON_SECONDS`), not a second one.
        """
        raw = args.get("expires_in_days")
        if raw in (None, ""):
            return None
        if isinstance(raw, bool) or not isinstance(raw, int | float) or raw <= 0:
            raise QueueError(
                "invalid_expiry", "expires_in_days must be a positive number", status=400
            )
        if not recurring:
            raise QueueError(
                "invalid_expiry",
                "expires_in_days applies to a recurring schedule; a one-off ends by firing",
                status=400,
            )
        return float(raw)

    def _body(
        self,
        args: dict[str, Any],
        *,
        action: str,
        trigger: dict[str, Any],
        resume_row: dict[str, Any] | None,
    ) -> dict[str, Any]:
        prompt = str(args.get("prompt") or "").strip()
        label = str(args.get("label") or "").strip() or " ".join(prompt.split())[:60]
        recurring = trigger["trigger_kind"] != "once"
        body: dict[str, Any] = {
            **trigger,
            "label": label[:80],
            "prompt": prompt,
            "action": action,
            # A one-off an agent parks is something it is waiting on, so a laptop that
            # was asleep at the time should still run it when it wakes. A recurring one
            # simply waits for its next window, the way a person's does by default.
            "catch_up": tool_flag(args, "catch_up", default=not recurring),
            "session_name": str(args.get("name") or "").strip()[:80],
            "daily_run_cap": args.get("daily_run_cap") or 0,
            "group": str(args.get("group") or ""),
        }
        if action == "resume" and resume_row is not None:
            body["target_run_id"] = str(resume_row["id"])
            body["target_kind"] = str(
                args.get("target_kind") or ("latest_of_session" if recurring else "run")
            )
            if body["target_kind"] == "fork_point":
                raise QueueError(
                    "invalid_target",
                    "agents may resume a conversation as it stands (run) or wherever it "
                    "has got to (latest_of_session); a fixed fork point is set from the UI",
                    status=400,
                )
            body["when_live"] = str(args.get("when_live") or "deliver")
            if args.get("context_ceiling_pct") is not None:
                body["context_ceiling_pct"] = args.get("context_ceiling_pct")
        else:
            body["backend"] = str(args.get("backend") or "")
            body["model"] = str(args.get("model") or "")
        if args.get("overlap") not in (None, ""):
            # Passed through for both actions and judged by `parse_spec`, which is
            # where a resume's `allow` is refused with the reason: one rule about what
            # a legal overlap is, for a person's schedule and an agent's alike.
            body["overlap"] = str(args.get("overlap"))
        return body

    async def _resolve_model(self, spec: ScheduleSpec, caller: Any) -> ScheduleSpec:
        """Validate a spawn's model against the harness it will run, at write time.

        Refused here rather than at 3 a.m., in front of the agent that can pick
        another. The backend is fixed onto the row too, so the harness the model was
        checked against is the one that runs it.
        """
        backend = spec.backend
        if not backend:
            # The caller's own harness, as `request_spawn` defaults - unless the caller
            # is not an agent (a shim inside a shell pane), in which case the spawn path
            # picks the target Project's default harness when it fires.
            own = str(getattr(caller.record, "backend", "") or "")
            backend = own if is_agent_harness(own) else ""
        try:
            model = await requested_spawn_model(backend, spec.model)
        except ValueError as exc:
            raise QueueError("invalid_model", field_refusal(exc, "model"), status=400) from exc
        return replace(spec, backend=backend, model=model or "")

    async def _duplicate(
        self, caller: Any, project: Any, spec: ScheduleSpec
    ) -> dict[str, Any] | None:
        """An active schedule this author already wrote with the same meaning.

        An agent that retries a call it could not see the answer to must not arm a
        second copy. The label is left out of the comparison - it is a name, not a
        behaviour - and so are the end date and the moment of writing, which differ on
        every retry by construction.
        """
        record = caller.record
        mine = await self.store.authored_by(
            str(record.id), str(getattr(record, "agent_run_id", "") or "")
        )
        wanted = self._fingerprint(spec.as_dict())
        for row in mine:
            if str(row.get("project_id")) != str(project.id):
                continue
            if not row.get("enabled") and str(row.get("approval_state")) != APPROVAL_PENDING:
                continue
            if self._fingerprint(row) == wanted:
                return row
        return None

    @staticmethod
    def _fingerprint(values: dict[str, Any]) -> tuple[Any, ...]:
        run_at = values.get("run_at")
        return (
            values.get("action"),
            values.get("trigger_kind"),
            values.get("cron") or "",
            values.get("interval_seconds") or 0,
            # A one-off asked for "in 30 minutes" twice, seconds apart, is one request.
            int(float(run_at) // 60) if isinstance(run_at, int | float) else None,
            values.get("timezone") or "",
            str(values.get("prompt") or "").strip(),
            values.get("target_run_id") or "",
            values.get("target_kind") or "",
            values.get("backend") or "",
            values.get("model") or "",
        )

    async def _check_budget(self, caller: Any, *, now: float) -> int:
        """Enforce the hourly request budget. Returns the requests left after this one.

        The one brake on an agent author, and it bounds a loop rather than a workload:
        the default is far above what a working agent asks for. A budget of ``0`` is
        how an install stops agents writing schedules at all, and says so. A dry run
        reports the same refusal a real call would meet, so an agent can ask "would
        this work" and get the honest answer.
        """
        budget = int(getattr(self.config, "agent_schedule_hourly_budget", 60))
        if budget <= 0:
            raise QueueError(
                "agent_schedules_disabled",
                "this install does not let agents write schedules; ask the operator",
                status=403,
            )
        used = await self.store.agent_created_since(str(caller.record.id), now - 3600.0)
        if used >= budget:
            log.warning(
                "agent_schedule_budget_exhausted session_id=%s used=%d budget=%d",
                caller.record.id,
                used,
                budget,
            )
            raise QueueError(
                "origin_budget_exhausted",
                f"this session has written {used} schedule requests in the last hour, the "
                "most this install allows; wait, or ask the operator",
                status=429,
            )
        return budget - used - 1

    def _owns(self, caller: Any, row: dict[str, Any]) -> bool:
        if str(row.get("author_kind")) != AUTHOR_AGENT:
            return False
        record = caller.record
        run_id = str(getattr(record, "agent_run_id", "") or "")
        return str(row.get("author_session_id")) == str(record.id) or bool(
            run_id and str(row.get("author_run_id")) == run_id
        )

    async def _policy(self, caller: Any, project: Any, *, now: float) -> dict[str, Any]:
        """The rules an agent schedule meets in one Project, as facts it can plan with."""
        budget = int(getattr(self.config, "agent_schedule_hourly_budget", 60))
        used = await self.store.agent_created_since(str(caller.record.id), now - 3600.0)
        level = self._grant(str(project.root))
        return {
            "project_name": str(project.name),
            "schedule_grant": level,
            "can_change_other_agents_schedules": level == SCHEDULE_GRANT_GRANTED,
            "scheduled_runs_opted_in": "scheduled_runs" in await self._gate(str(project.root)),
            "install_enabled": bool(getattr(self.config, "scheduled_runs_enabled", True)),
            "requests_left_this_hour": max(0, budget - used),
        }

    async def _created_note(self, row: dict[str, Any], spec: ScheduleSpec, armed: bool) -> str:
        parts: list[str] = []
        if armed:
            parts.append("Armed. It fires on its own; nothing more is needed from you.")
        else:
            parts.append(
                "Filed for approval: a person decides in the Fleet Queue or the Schedule "
                f"tab, because {row.get('approval_reason')}. You will get a message in "
                "this conversation when they decide, if it is still open."
            )
        if spec.action == "spawn":
            parts.append(
                "When it fires, a new session starts with your prompt as its first "
                "message, headed by a line saying which schedule started it."
            )
        else:
            own = str(row.get("target_run_id")) == str(row.get("author_run_id"))
            if spec.when_live == "deliver":
                parts.append(
                    "When it fires, the conversation is reopened in a new pane - or, if "
                    "it is already open, your prompt is queued into that pane instead."
                )
            else:
                parts.append(
                    "When it fires, the conversation is reopened in a new pane; if it is "
                    "already open at that moment, the fire is skipped."
                )
            if own:
                parts.append(
                    "A reopened conversation starts on the prompt, and an open one gets it "
                    "as a message you asked for, without waiting for a person wherever "
                    "auto-delivery is on."
                )
                if self._delivery_brake is not None:
                    brake = await self._delivery_brake()
                    if brake:
                        parts.append(
                            f"Right now {brake}, so the prompt would wait in the Queue tab "
                            "for a person to send it."
                        )
            else:
                parts.append(
                    "The prompt is attributed to you. A reopened conversation starts on it; "
                    "an open one is sent it automatically only if it accepts agent-authored "
                    "messages."
                )
        if spec.action == "spawn" and spec.recurring:
            parts.append(
                "A fire is skipped while the session its previous fire started is still "
                "open."
                if spec.overlap == "skip"
                else "Every fire starts a new session, whether or not earlier ones are "
                "still open."
            )
        if spec.recurring:
            parts.append(
                "It expires on its own at the end date shown."
                if spec.expires_at is not None
                else "It has no end date, so it runs until it is cancelled."
            )
        parts.append(
            "Change it with update_schedule, cancel it with cancel_schedule; see it with "
            "list_schedules."
        )
        return " ".join(parts)

    async def _agent_view(
        self,
        row: dict[str, Any],
        caller: Any,
        *,
        status: str,
        now: float,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        spec = spec_from_row(row)
        view = {
            "status": status,
            **self._compact(row, caller, now=now),
            "next_fires": [_instant(moment) for moment in upcoming_fires(spec, now=now)]
            if row.get("enabled")
            else [],
        }
        if extra:
            view.update(extra)
        return view

    def _compact(self, row: dict[str, Any], caller: Any, *, now: float) -> dict[str, Any]:
        project = self.projects.projects.get(str(row.get("project_id") or ""))
        frequency = int(row.get("fires_per_day") or 0)
        compact: dict[str, Any] = {
            "schedule_id": row["id"],
            "label": row["label"],
            "state": schedule_state(row, now=now),
            "action": row.get("action") or "spawn",
            "project_id": row["project_id"],
            "project_name": project.name if project is not None else None,
            "cadence": cadence_text(row),
            "fires_per_day": (
                f"more than {FREQUENCY_COUNT_CEILING}"
                if frequency > FREQUENCY_COUNT_CEILING
                else frequency
            ),
            "next_fire": _instant(row.get("next_fire_at")) if row.get("enabled") else None,
            "expires_at": _instant(row.get("expires_at")),
            "author": (
                {
                    "kind": "agent",
                    "name": row.get("author_name") or None,
                    "session_id": row.get("author_session_id") or None,
                }
                if row.get("author_kind") == AUTHOR_AGENT
                else {"kind": "user"}
            ),
            "yours": self._owns(caller, row),
            "group": row.get("group") or None,
            "prompt": str(row.get("prompt") or "")[:LISTING_PROMPT_CHARS],
        }
        if row.get("action") == "resume":
            compact["target"] = {
                "run_id": row.get("target_run_id"),
                "kind": row.get("target_kind"),
                "when_live": row.get("when_live") or "skip",
                "is_you": bool(row.get("author_run_id"))
                and str(row.get("target_run_id")) == str(row.get("author_run_id")),
            }
        elif row.get("backend") or row.get("model"):
            compact["backend"] = row.get("backend") or None
            compact["model"] = row.get("model") or None
        if row.get("approval_state") == APPROVAL_PENDING:
            compact["approval_reason"] = row.get("approval_reason") or None
        if row.get("last_outcome"):
            compact["last_run"] = {
                "outcome": row.get("last_outcome"),
                "reason": row.get("last_reason") or None,
                "at": _instant(row.get("last_fire_at")),
                "session_id": row.get("last_session_id"),
            }
        if not row.get("enabled") and row.get("disabled_reason"):
            compact["disabled_reason"] = row.get("disabled_reason")
        return compact

    async def _changed(
        self, row: dict[str, Any], *, source: str, action: str, caller: Any = None
    ) -> None:
        await self.events.emit(
            "schedule_changed",
            source=source,
            action=action,
            schedule_id=row["id"],
            project_id=str(row.get("project_id") or ""),
            author_kind=str(row.get("author_kind") or "user"),
            approval_state=str(row.get("approval_state") or ""),
            # Who changed it, which stopped being the author once agents could change each
            # other's.
            **({"by_session_id": str(caller.record.id)} if caller is not None else {}),
        )

    async def _tell_author(self, row: dict[str, Any], verb: str) -> None:
        """Tell the agent that asked what a person decided, if it is still there.

        Through the ordinary queue, armed by naming the schedule in `solicited_by`:
        the author asked a question and this is the bounded, daemon-worded answer to
        it, addressed to nobody else. Only the conversation that asked is told - a
        pane that rolled its conversation since is a different conversation, and
        best effort throughout, because the decision has already happened.
        """
        if self._enqueue is None:
            return
        session_id = str(row.get("author_session_id") or "")
        session = self.sessions.sessions.get(session_id) if session_id else None
        if session is None or str(session.record.state) in {"exited", "crashed"}:
            return
        asked_run = str(row.get("author_run_id") or "")
        live_run = str(getattr(session.record, "agent_run_id", "") or "")
        if asked_run and live_run and asked_run != live_run:
            return
        if verb == "approved":
            text = (
                f'[swe-mux] Your schedule "{row["label"]}" ({row["id"]}) was approved and '
                "is armed. Nothing more is needed from you."
            )
        else:
            text = (
                f'[swe-mux] Your schedule request "{row["label"]}" ({row["id"]}) was '
                "dismissed by the operator and will not run. Do not re-request it unless "
                "they ask you to."
            )
        try:
            await self._enqueue(
                target_session_id=session_id,
                body=text,
                armed=True,
                sender_kind="rule",
                sender_id=f"schedule:{row['id']}",
                sender_label="Schedule decision",
                solicited_by=str(row["id"]),
                origin={"kind": "schedule_decision", "schedule_id": row["id"], "decision": verb},
            )
        except Exception:  # noqa: BLE001 - the decision stands whether or not this lands
            log.warning(
                "schedule decision notice could not be queued schedule_id=%s session=%s",
                row["id"],
                session_id,
                exc_info=True,
            )
