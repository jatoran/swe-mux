"""The scheduled-run service: the only thing that turns a due schedule into a session.

A scheduled run is the human's own deferred press of a button they could have pressed
themselves, which is what keeps this out of decision-gated territory. There are two
buttons, and each goes through the code that already owns it:

- **Run** (`action: spawn`) starts a new session through `_spawn_from_body`, the exact
  path the Run menu and the Fleet Queue approval use.
- **Resume** (`action: resume`) reopens an existing conversation through
  `session_resume.resume_run`, the exact path the History browser's Resume button uses,
  with the same five refusals worded the same way.

Follow-up messages go through the ordinary prompt queue with its readiness,
constraint, and audit contract. None of the three is re-implemented here: a second
spawn path, a second resume path, or a second delivery path would each be a second
authority, and the one that drifted would do so silently at 3 a.m.

What this module owns is the decision to fire, and every guard around it:

- **Idempotency.** The occurrence is claimed by inserting a run row under a
  unique `(schedule_id, fire_key)` index *before* anything is spawned. A daemon
  that dies mid-fire cannot double-spawn on restart, and two sweeps cannot race.
- **Missed windows.** This daemon lives in a desktop app that sleeps and gets
  redeployed, so "the machine was off at 03:00" is the normal case. A fire that
  is late by more than `MISSED_GRACE_SECONDS` is either replayed once
  (`catch_up`) or recorded as `missed` - never silently dropped, and never
  replayed once per missed occurrence.
- **Overlap.** `skip` (the default) refuses to start a second run while the
  previous one's session is still alive. Unattended agents that pile up are how
  a nightly job becomes a fleet of forgotten panes burning subscription quota.
  A resume has no other option: a CLI opens a conversation once, so `allow` is
  refused at write time rather than discovered as a nightly skip.
  This is the only bound on how many scheduled sessions are alive at once, and it
  is per schedule on purpose. An install-wide ceiling existed and was removed: it
  counted panes that had finished and were merely still open, so a few idle panes
  in one Project silently stopped every schedule in every other.
- **Daily cap.** An optional per-schedule cap, checked at fire time rather than
  trusted from the definition.
- **Enablement.** The Project must have opted into the `scheduled_runs`
  automation, and the install-wide switch must be on. Permission is checked at
  every fire, not at write time, so revoking it takes effect immediately.
- **Agent authority.** A schedule an agent armed under its Project's
  `schedule_grant` is judged against that grant again at every timer fire
  (`schedules.agent_schedule_verdict`). Lowering the level turns it back into a
  pending request rather than letting it keep the authority it was armed under.
- **Expiry.** A schedule past its end date is disarmed by the sweep before the sweep
  looks for due fires, so it cannot fire in the tick it expired in.

What an agent-authored schedule *says* when it fires is attributed rather than
anonymous: a spawn's seed and a resume's prompt are headed by a daemon-written line
naming the schedule and the agent that wrote it. A resume of the author's *own*
conversation is the answer to a request that conversation made, so its prompt is
staged armed by naming the schedule in `solicited_by` - the same receiver-side
consent a settle watch or a land handback uses - and a resume of anyone else's
conversation is staged as the authoring agent's message, armed only on that
conversation's own `accept_agent_messages` grant.

Nothing here can raise into the daemon: the loop runs under the background-task
supervisor, and a fault costs one occurrence rather than the feature.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from .background_tasks import background
from .schedule_model import ScheduleDefaultModels
from .schedule_store import (
    APPROVAL_APPROVED,
    APPROVAL_GRANTED,
    APPROVAL_PENDING,
    AUTHOR_AGENT,
    DISABLED_AWAITING_APPROVAL,
    ScheduleConflict,
    ScheduleStore,
)
from .schedules import (
    FollowUp,
    ScheduleSpec,
    agent_schedule_verdict,
    first_occurrence,
    next_occurrence,
    occurrence_key,
)
from .session_resume import (
    ResumeRefused,
    fork_run,
    record_lineage,
    resolve_latest_run,
    resume_run,
    resumes_on_a_prompt,
)
from .ui_messages import ui_message

log = logging.getLogger(__name__)

SCHEDULE_LOOP = "schedules"

# How late a fire may be before it counts as a missed window rather than an
# ordinary late tick. Generous relative to the sweep cadence and far shorter than
# any legal interval, so an ordinary busy daemon never trips it and a laptop that
# was shut always does.
MISSED_GRACE_SECONDS = 900.0

# How long an armed message waits behind a prompt its session was started on. Until the
# CLI has started on that prompt the session looks idle, and a message delivered then
# would be answered first; past it, the turn the prompt opened is what holds the message.
# A busy host has taken about twenty seconds to get there.
OPENING_PROMPT_LOAD_SECONDS = 60.0

# Reasons a fire did not start a session. These are user-facing strings in the
# Schedule tab's `last outcome`, so they say what happened rather than which
# branch was taken.
REASON_LABELS = {
    "install_disabled": "scheduled runs are switched off for this install",
    "project_missing": "the Project this schedule belongs to is no longer registered",
    "automation_disabled": "this Project has not opted into scheduled runs",
    "overlap": "the previous run's session is still live",
    "daily_cap": "this schedule reached its daily run cap",
    "missed_window": "the daemon was not running when this was due",
    "target_missing": "the conversation this schedule resumes has no History entry any more",
    "history_unavailable": "history is not available to this daemon",
    "awaiting_approval": "an agent wrote this schedule and a person has not approved it yet",
    "agent_authority_lowered": (
        "agent schedules in this Project now need a person's approval, so it is waiting "
        "in the Fleet Queue"
    ),
}

# What a `delivered` run row says. A resume found its conversation already open and,
# because the schedule asked for it, queued the prompt into that pane.
DELIVERED_REASON = "the conversation was already open, so the prompt was queued into it"

# Refusals a resume can meet that say "not now" rather than "never". They are recorded
# as `skipped` and raise no alert, because a schedule armed against a conversation the
# operator also uses by hand will meet them routinely - somebody was simply in it - and
# a nightly alert for that would teach its reader to ignore the alerts that matter.
TRANSIENT_RESUME_CODES = frozenset({"conversation_live", "conversation_held"})

# The reason a fire was refused, in the words of the cause rather than of the branch.
RESUME_REASON_LABELS = {
    "conversation_live": "the conversation is open in another session",
    "conversation_held": "another CLI process is holding this conversation",
    "context_ceiling": "the conversation is already too full to continue usefully",
}


def spec_from_row(row: dict[str, Any]) -> ScheduleSpec:
    """Rebuild the validated spec from a stored definition."""
    follow_ups = tuple(
        FollowUp(
            body=str(item.get("body") or ""),
            delay_seconds=float(item.get("delay_seconds") or 0.0),
            armed=bool(item.get("armed")),
        )
        for item in (row.get("follow_ups") or [])
        if str(item.get("body") or "").strip()
    )
    return ScheduleSpec(
        label=str(row["label"]),
        prompt=str(row["prompt"]),
        trigger_kind=str(row["trigger_kind"]),  # type: ignore[arg-type]
        cron=str(row.get("cron") or ""),
        interval_seconds=row.get("interval_seconds"),
        run_at=row.get("run_at"),
        timezone=str(row.get("timezone") or ""),
        catch_up=bool(row.get("catch_up")),
        overlap=str(row.get("overlap") or "skip"),  # type: ignore[arg-type]
        backend=str(row.get("backend") or ""),
        profile_id=str(row.get("profile_id") or ""),
        cwd=str(row.get("cwd") or ""),
        session_name=str(row.get("session_name") or ""),
        daily_run_cap=int(row.get("daily_run_cap") or 0),
        follow_ups=follow_ups,
        action=str(row.get("action") or "spawn"),  # type: ignore[arg-type]
        target_run_id=str(row.get("target_run_id") or ""),
        target_kind=str(row.get("target_kind") or "run"),  # type: ignore[arg-type]
        target_cut_message_id=str(row.get("target_cut_message_id") or ""),
        target_cut_mode=str(row.get("target_cut_mode") or ""),
        context_ceiling_pct=float(row.get("context_ceiling_pct") or 0.0),
        model=str(row.get("model") or ""),
        expires_at=row.get("expires_at"),
        when_live=str(row.get("when_live") or "skip"),  # type: ignore[arg-type]
        group=str(row.get("group") or ""),
    )


def _written_on(row: dict[str, Any]) -> str:
    created = row.get("created_at")
    if not isinstance(created, int | float):
        return "an earlier date"
    return datetime.fromtimestamp(float(created)).astimezone().strftime("%Y-%m-%d %H:%M")


def agent_message_header(row: dict[str, Any], *, kind: str) -> str:
    """The daemon-written line that heads what an agent-authored schedule says.

    Fixed wording with only names and ids substituted, so the receiving model always
    knows where the text below it came from - which is the disclosure an agent's
    `notify` makes through its envelope, applied at its fullest because a schedule
    fires long after anyone could ask the author what they meant.
    """
    label = str(row.get("label") or "")
    schedule_id = str(row.get("id") or "")
    author = str(row.get("author_name") or row.get("author_session_id") or "an agent")
    written = _written_on(row)
    if kind == "spawn":
        return (
            f'[swe-mux] This session was started by the schedule "{label}" ({schedule_id}), '
            f'which agent session "{author}" set up on {written}. Its instructions follow.'
        )
    if kind == "self":
        return (
            f'[swe-mux] Scheduled message: you set up the schedule "{label}" ({schedule_id}) '
            f"from this conversation on {written}, and it has fired."
        )
    return (
        f'[swe-mux] Scheduled message from agent session "{author}" (schedule "{label}", '
        f"{schedule_id}, set up {written}). It is not from the operator."
    )


def _resume_prompt(row: dict[str, Any], spec: ScheduleSpec) -> str:
    """What a resume says first, headed by who it is from when an agent wrote it.

    A person's is their own text and stands alone. Empty when the schedule says nothing.
    """
    if not spec.prompt.strip():
        return ""
    if str(row.get("author_kind")) != AUTHOR_AGENT:
        return spec.prompt
    kind = "self" if _resumes_its_author(row) else "other"
    return f"{agent_message_header(row, kind=kind)}\n\n{spec.prompt}"


def _resumes_its_author(row: dict[str, Any]) -> bool:
    """Whether this agent schedule reopens the conversation that wrote it."""
    author_run = str(row.get("author_run_id") or "")
    return bool(author_run) and str(row.get("target_run_id") or "") == author_run


class ScheduleService:
    """Sweeps due schedules and fires them under every guard above."""

    def __init__(
        self,
        *,
        store: ScheduleStore,
        projects: Any,
        sessions: Any,
        config: Any,
        events: Any,
        automation_gate: Callable[[str], Awaitable[frozenset[str]]],
        spawn_op: Callable[[dict[str, Any]], Awaitable[Any]],
        enqueue: Callable[..., Awaitable[dict[str, Any]]],
        send_hold: Callable[[], Awaitable[str | None]] | None = None,
        notify: Callable[..., Awaitable[dict[str, Any]]] | None = None,
        history: Any = None,
        automation_store: Any = None,
        schedule_grant: Callable[[str], str] | None = None,
        session_groups: Any = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        # Files a spawned run under its schedule's session group. Optional so the
        # existing tests construct the service unchanged; absent, runs stay loose.
        self._groups = session_groups
        # `(project_root) -> level` for `schedule_grant`, the same resolver the
        # authoring service uses at write time. Absent (older tests), an agent-armed
        # schedule keeps the authority it was armed under.
        self._schedule_grant = schedule_grant
        self.projects = projects
        self.sessions = sessions
        self.config = config
        self.events = events
        self._gate = automation_gate
        self._spawn = spawn_op
        self._enqueue = enqueue
        # Why nothing may be sent unseen right now. Unwired, a resume's prompt waits in
        # the queue, where whatever gate there is still decides.
        self._send_hold = send_hold
        self._notify = notify
        # Read-only, and only for `action: resume`: the conversation to reopen is named
        # by a history run id, and following one to where it has got to walks lineage.
        # Optional so the existing spawn-only tests construct the service unchanged.
        self._history = history
        self._automation_store = automation_store
        self._clock = clock
        self._started = False
        # What a schedule that names no model will start with, for the surfaces that
        # list them. A fire never reads it: the launch path resolves its own.
        self.default_models = ScheduleDefaultModels(config)

    # ------------------------------------------------------------------ loop

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        background.start(SCHEDULE_LOOP, self._run)

    async def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        await background.stop(SCHEDULE_LOOP)

    async def _run(self) -> None:
        cadence = max(1.0, float(getattr(self.config, "scheduled_runs_poll_seconds", 5.0)))
        while True:
            # The wait is outside the guard on purpose: time spent sleeping is not
            # this loop's cost, and counting it as such is how a cheap loop ends up
            # at the top of the `costliest` list (`background_tasks.py`).
            await asyncio.sleep(cadence)
            with background.iteration(SCHEDULE_LOOP):
                await self.tick()

    async def tick(self, now: float | None = None) -> list[dict[str, Any]]:
        """Fire every schedule that is due. Returns the run rows it settled."""
        moment = self._clock() if now is None else now
        for expired in await self.store.expire_due(moment):
            log.info(
                "schedule_expired schedule_id=%s project_id=%s author=%s",
                expired["id"],
                expired["project_id"],
                expired.get("author_kind") or "user",
            )
            await self.events.emit(
                "schedule_changed",
                source="daemon",
                action="expired",
                schedule_id=expired["id"],
                project_id=str(expired["project_id"]),
                author_kind=str(expired.get("author_kind") or "user"),
                approval_state=str(expired.get("approval_state") or ""),
            )
        due = await self.store.due(moment)
        settled: list[dict[str, Any]] = []
        for schedule in due:
            try:
                run = await self.fire(schedule, due_at=float(schedule["next_fire_at"]), now=moment)
            except Exception:  # noqa: BLE001 - one schedule must not cost the sweep
                log.exception("scheduled run failed schedule_id=%s", schedule.get("id"))
                continue
            if run is not None:
                settled.append(run)
        return settled

    # ------------------------------------------------------------------ fire

    async def run_now(
        self,
        schedule_id: str,
        *,
        requested_by: str = "",
        requested_by_name: str = "",
    ) -> dict[str, Any] | None:
        """Fire one schedule immediately, on an explicit request.

        A person's press (`origin = 'manual'`) or an agent's `mux.run_schedule`
        (`origin = 'agent'`, naming the session that asked). Either gets its own
        occurrence key, so it never consumes or collides with the timer's claim on the
        next scheduled window, and neither moves `next_fire_at`. The two differ in one
        place only: an agent's run is judged against its Project's authority like a
        timer fire, where a person's own press never is (`_agent_authority`).
        """
        schedule = await self.store.get(schedule_id)
        if schedule is None:
            return None
        origin = "agent" if requested_by else "manual"
        return await self.fire(
            schedule,
            due_at=self._clock(),
            origin=origin,
            fire_key=f"{origin}:{uuid.uuid4().hex[:12]}",
            advance=False,
            requested_by=requested_by,
            requested_by_name=requested_by_name,
        )

    async def fire(
        self,
        schedule: dict[str, Any],
        *,
        due_at: float,
        now: float | None = None,
        origin: str = "timer",
        fire_key: str | None = None,
        advance: bool = True,
        requested_by: str = "",
        requested_by_name: str = "",
    ) -> dict[str, Any] | None:
        moment = self._clock() if now is None else now
        schedule_id = str(schedule["id"])
        spec = spec_from_row(schedule)

        # Advance the trigger *first*. A fire that is refused for any reason
        # still has to move the window forward, or the sweep spins on the same
        # row every tick for as long as the refusal lasts.
        if advance:
            following = next_occurrence(spec, max(due_at, moment))
            await self.store.set_next_fire(schedule_id, following, now=moment)
            if following is None and spec.trigger_kind == "once":
                await self.store.set_enabled(
                    schedule_id, False, next_fire_at=None, reason="completed", now=moment
                )

        try:
            run = await self.store.claim_run(
                schedule_id=schedule_id,
                project_id=str(schedule["project_id"]),
                fire_key=fire_key or occurrence_key(due_at),
                due_at=due_at,
                origin=origin,
                now=moment,
                requested_by=requested_by,
                requested_by_name=requested_by_name,
            )
        except ScheduleConflict:
            # Another sweep, or a previous daemon, already owns this occurrence.
            return None

        outcome, reason, session_id, queued = await self._execute(
            schedule, spec, run, due_at=due_at, moment=moment, origin=origin
        )
        settled = await self.store.finish_run(
            str(run["id"]),
            outcome=outcome,
            reason=reason,
            session_id=session_id,
            queued_messages=queued,
            now=self._clock(),
            # A delivered resume queued into a pane this schedule did not start, so
            # that pane must not become what the overlap and concurrency guards count
            # as this schedule's own live session.
            track_session=outcome != "delivered",
        )
        await self.events.emit(
            "schedule_fired",
            session_id=session_id,
            source="schedule",
            schedule_id=schedule_id,
            project_id=str(schedule["project_id"]),
            label=spec.label,
            outcome=outcome,
            reason=reason,
            origin=origin,
            due_at=due_at,
            requested_by=requested_by or None,
        )
        if outcome == "failed" and self._notify is not None:
            await self._notify(
                agent_run_id=None,
                session_id=session_id,
                rule_id=f"schedule:{schedule_id}",
                kind="schedule-failed",
                title=ui_message("scheduler.111f71c861", value1=spec.label),
                message=reason or "the scheduled run could not start",
                severity="warn",
            )
        return settled

    async def _execute(
        self,
        schedule: dict[str, Any],
        spec: ScheduleSpec,
        run: dict[str, Any],
        *,
        due_at: float,
        moment: float,
        origin: str,
    ) -> tuple[str, str, str | None, int]:
        """Decide and perform. Returns `(outcome, reason, session_id, queued)`."""
        schedule_id = str(schedule["id"])
        if not bool(getattr(self.config, "scheduled_runs_enabled", True)):
            return "skipped", REASON_LABELS["install_disabled"], None, 0

        # A late timer fire is either replayed once or recorded as missed. A
        # manual run is never "late": the human is standing there.
        if origin == "timer" and moment - due_at > MISSED_GRACE_SECONDS and not spec.catch_up:
            return "missed", REASON_LABELS["missed_window"], None, 0

        project = self.projects.projects.get(str(schedule["project_id"]))
        if project is None:
            await self.store.set_enabled(
                schedule_id, False, next_fire_at=None, reason="project_missing", now=moment
            )
            return "skipped", REASON_LABELS["project_missing"], None, 0

        enabled = await self._gate(str(project.root))
        if "scheduled_runs" not in enabled:
            return "skipped", REASON_LABELS["automation_disabled"], None, 0

        if (withheld := await self._agent_authority(schedule, project, moment, origin)):
            return "skipped", withheld, None, 0

        cap = int(spec.daily_run_cap or 0)
        if cap:
            used = await self.store.runs_since(schedule_id, moment - 86_400)
            # The claim row for this very fire is already counted.
            if used > cap:
                return "skipped", REASON_LABELS["daily_cap"], None, 0

        # A resume that may deliver into an open conversation is decided before the
        # overlap guard, because that guard exists to stop a schedule *opening* a
        # pane - and delivering opens none. The overlap guard is the coarse version
        # of a question `claim_refusal` answers exactly for a resume.
        delivering = spec.action == "resume" and spec.when_live == "deliver"
        if delivering and (early := await self._deliver_if_live(schedule, spec, run)):
            return early

        if (
            spec.overlap == "skip"
            and not delivering
            and self._session_live(schedule.get("last_session_id"))
        ):
            return "skipped", REASON_LABELS["overlap"], None, 0

        if spec.action == "resume":
            return await self._resume(schedule, spec, run, project=project, moment=moment)

        seed = spec.prompt
        if str(schedule.get("author_kind")) == AUTHOR_AGENT:
            seed = f"{agent_message_header(schedule, kind='spawn')}\n\n{spec.prompt}"
        body: dict[str, Any] = {
            "project_id": str(project.id),
            "seed_text": seed,
        }
        if spec.backend:
            body["backend"] = spec.backend
        if spec.model:
            body["model"] = spec.model
        if spec.profile_id:
            body["profile_id"] = spec.profile_id
        if spec.cwd:
            body["cwd"] = spec.cwd
        label = (spec.session_name or spec.label).strip()[:80]
        if label:
            body["name"] = label
        try:
            session = await self._spawn(body)
        except Exception as exc:  # noqa: BLE001 - a bad definition must not kill the loop
            log.warning(
                "scheduled_spawn_failed schedule_id=%s project_id=%s error_type=%s error=%s",
                schedule_id,
                project.id,
                type(exc).__name__,
                exc,
            )
            return "failed", f"{type(exc).__name__}: {exc}"[:400], None, 0

        session_id = str(session.record.id)
        filed = await self._file_in_group(schedule, spec, session.record)
        queued = await self._queue_messages(schedule, spec, session_id, run_id=str(run["id"]))
        log.info(
            "scheduled_spawn schedule_id=%s project_id=%s session_id=%s author=%s origin=%s "
            "group=%r queued=%d",
            schedule_id,
            project.id,
            session_id,
            schedule.get("author_kind") or "user",
            origin,
            filed,
            queued,
        )
        return "spawned", "", session_id, queued

    async def _file_in_group(
        self, schedule: dict[str, Any], spec: ScheduleSpec, record: Any
    ) -> str:
        """File a spawned run under its schedule's session group. Returns the group's name.

        Placed by whoever wrote the schedule: a person's schedule files its sessions as a
        person would, so no agent may move them afterwards, and an agent's files them as
        an agent. Never raises (`SessionGroups.scheduled`): where a row is drawn may not
        fail a session that has already started.
        """
        if not spec.group or self._groups is None:
            return ""
        placer = "agent" if str(schedule.get("author_kind")) == AUTHOR_AGENT else "user"
        return str(
            await self._groups.scheduled(
                record, spec.group, by=placer, schedule_id=str(schedule["id"])
            )
        )

    # -------------------------------------------------------- agent authority

    async def _agent_authority(
        self,
        schedule: dict[str, Any],
        project: Any,
        moment: float,
        origin: str,
    ) -> str | None:
        """Why an agent-authored schedule may not fire now, or None.

        A person's schedule, and an agent's a person approved, carry that person's
        authority and are never re-judged. One an agent armed under its Project's
        grant is judged against the grant as it stands *now*: a Project lowered to
        `draft` turns it back into a pending request in the Fleet Queue, rather than
        letting it keep firing on an authority nobody would grant it today.

        A manual Run now is a person's own press and is never withheld here. An
        agent's run on demand (`origin = 'agent'`) is judged exactly like a timer fire:
        it is the same authority, exercised sooner.
        """
        if str(schedule.get("author_kind")) != AUTHOR_AGENT or origin == "manual":
            return None
        state = str(schedule.get("approval_state") or "")
        if state == APPROVAL_APPROVED:
            return None
        if state != APPROVAL_GRANTED:
            # A pending or dismissed row is never armed; reaching here means one was
            # re-armed by something other than an approval, and it must not fire.
            return REASON_LABELS["awaiting_approval"]
        if self._schedule_grant is None:
            return None
        level = self._schedule_grant(str(project.root))
        # The opt-in was checked a moment ago by the caller, with its own reason.
        verdict = agent_schedule_verdict(level, opted_in=True)
        if verdict.direct:
            return None
        updated = await self.store.set_approval(
            str(schedule["id"]),
            expected=(APPROVAL_GRANTED,),
            state=APPROVAL_PENDING,
            enabled=False,
            next_fire_at=None,
            disabled_reason=DISABLED_AWAITING_APPROVAL,
            approval_reason=verdict.reason,
            now=moment,
        )
        log.info(
            "agent_schedule_withheld schedule_id=%s project_id=%s level=%s reason=%s",
            schedule["id"],
            project.id,
            level,
            verdict.reason,
        )
        if updated is not None:
            await self.events.emit(
                "schedule_changed",
                source="daemon",
                action="requested",
                schedule_id=str(schedule["id"]),
                project_id=str(project.id),
                author_kind=AUTHOR_AGENT,
                approval_state=APPROVAL_PENDING,
            )
        return REASON_LABELS["agent_authority_lowered"]

    # ----------------------------------------------------------------- resume

    async def _resume(
        self,
        schedule: dict[str, Any],
        spec: ScheduleSpec,
        run: dict[str, Any],
        *,
        project: Any,
        moment: float,
    ) -> tuple[str, str, str | None, int]:
        """Reopen the conversation this schedule points at.

        Every guard shared with a spawn has already run. What is left is the three
        questions only a resume has, in the order that makes each answerable:

        1. **Which run.** A pinned one, or wherever that conversation has got to.
           Resolved at fire time and never cached, because the whole point of
           `latest_of_session` is that the answer moves.
        2. **Is continuing still worth it.** Only for a rolling continuation, and only
           against a stated ceiling: each resume replays the accumulated conversation
           as fresh input, and past the ceiling the early context has been compacted
           into a summary, so "always a continuation" has quietly become a summary of a
           summary. Refusing is more useful than firing.
        3. **From where.** A `fork_point` schedule writes a fresh fork of the pinned
           moment first, so this fire starts from the same context as the last one
           rather than from the last one's output.

        The resume itself goes through `session_resume.resume_run` - the same code the
        Resume button calls - so the five refusals it can meet are the same five,
        worded the same way.
        """
        schedule_id = str(schedule["id"])
        if self._history is None:
            return "failed", REASON_LABELS["history_unavailable"], None, 0
        row = await self._target_row(spec)
        if row is None:
            await self.store.set_enabled(
                schedule_id, False, next_fire_at=None, reason="target_missing", now=moment
            )
            return "skipped", REASON_LABELS["target_missing"], None, 0
        if (full := self._context_refusal(spec, row)) is not None:
            return "skipped", full, None, 0
        try:
            fork = None
            conversation_id = ""
            if spec.target_kind == "fork_point":
                fork = await fork_run(
                    row,
                    sessions=self.sessions,
                    projects=self.projects,
                    target_project_id=str(project.id),
                    message_id=spec.target_cut_message_id,
                    mode=spec.target_cut_mode,
                )
                conversation_id = str(fork["conversation_id"])
            # Asked last, so a hold that arrived while a fork was written still counts.
            held = await self._prompt_hold(row)
            opening = "" if held else _resume_prompt(schedule, spec)
            outcome = await resume_run(
                row,
                sessions=self.sessions,
                projects=self.projects,
                target_project_id=str(project.id),
                name=(spec.session_name or "").strip(),
                flow=f"scheduled resume {spec.label!r}",
                conversation_id=conversation_id,
                fork=fork,
                prompt=opening,
            )
        except ResumeRefused as refusal:
            # The pre-check in `_execute` can lose a race with a pane opening the
            # conversation in the second between them; the answer is the same.
            live_id = str(refusal.detail.get("session_id") or "")
            if refusal.code == "conversation_live" and spec.when_live == "deliver" and live_id:
                return await self._deliver_into(schedule, spec, run, live_id)
            transient = refusal.code in TRANSIENT_RESUME_CODES
            reason = RESUME_REASON_LABELS.get(refusal.code, str(refusal))[:400]
            if refusal.code == "not_agent":
                await self.store.set_enabled(
                    schedule_id, False, next_fire_at=None, reason=refusal.code, now=moment
                )
            log.log(
                logging.INFO if transient else logging.WARNING,
                "scheduled resume %s of run %s refused: %s (%s)",
                schedule_id,
                row.get("id"),
                refusal,
                refusal.code,
            )
            return ("skipped" if transient else "failed"), reason, None, 0
        except Exception as exc:  # noqa: BLE001 - one definition must not kill the loop
            log.warning(
                "scheduled_resume_failed schedule_id=%s run_id=%s error_type=%s error=%s",
                schedule_id,
                row.get("id"),
                type(exc).__name__,
                exc,
            )
            return "failed", f"{type(exc).__name__}: {exc}"[:400], None, 0
        session_id = str(outcome.session.record.id)
        await record_lineage(self._automation_store, row, outcome, origin="schedule")
        queued = await self._queue_messages(
            schedule, spec, session_id, run_id=str(run["id"]), started_on_prompt=bool(opening)
        )
        log.info(
            "scheduled_resume schedule_id=%s run_id=%s session_id=%s author=%s "
            "started_on_prompt=%s held=%r queued=%d",
            schedule_id,
            row.get("id"),
            session_id,
            schedule.get("author_kind") or "user",
            bool(opening),
            held,
            queued,
        )
        return "spawned", "", session_id, queued

    async def _prompt_hold(self, row: dict[str, Any]) -> str | None:
        """Why this resume's prompt has to wait in the queue, or None to start on it."""
        if not resumes_on_a_prompt(row.get("backend")):
            return "this CLI is not known to take a prompt when it resumes"
        if self._send_hold is None:
            return "nothing here can say whether sending is held back"
        return await self._send_hold()

    async def _deliver_if_live(
        self, schedule: dict[str, Any], spec: ScheduleSpec, run: dict[str, Any]
    ) -> tuple[str, str, str | None, int] | None:
        """Deliver into the pane that already holds this conversation, if one does.

        The conversation is resolved exactly as the resume would resolve it, and the
        rolling-continuation ceiling still applies - delivering into a conversation
        that is already too full is the same accumulation the ceiling exists to stop.
        Anything this cannot answer (no history, no row, nobody holding it) returns
        None and leaves the ordinary resume path to say why.
        """
        if self._history is None or spec.target_kind == "fork_point":
            return None
        row = await self._target_row(spec)
        if row is None:
            return None
        if (full := self._context_refusal(spec, row)) is not None:
            return "skipped", full, None, 0
        backend = str(row.get("backend") or "")
        native_id = str(row.get("native_id") or "")
        if not native_id:
            return None
        live = next(
            (
                session
                for session in self.sessions.sessions.values()
                if session.record.backend == backend
                and session.record.state not in {"exited", "crashed"}
                and session.record.native_session_id == native_id
            ),
            None,
        )
        if live is None:
            return None
        return await self._deliver_into(schedule, spec, run, str(live.record.id))

    async def _deliver_into(
        self,
        schedule: dict[str, Any],
        spec: ScheduleSpec,
        run: dict[str, Any],
        session_id: str,
    ) -> tuple[str, str, str | None, int]:
        """Queue the prompt into a pane that already holds the conversation.

        The prompt goes first, then the follow-ups, through the ordinary prompt queue -
        the same staging a resume into a new pane gets, so readiness, head-of-line
        order and the auto-delivery gate decide when it lands. Nothing here types into
        a turn that is running.
        """
        queued = await self._queue_messages(schedule, spec, session_id, run_id=str(run["id"]))
        if not queued:
            reason = "the conversation was open but its queue refused the prompt"
            return "failed", reason, session_id, 0
        log.info(
            "scheduled_resume_delivered schedule_id=%s session_id=%s author=%s queued=%d",
            schedule["id"],
            session_id,
            schedule.get("author_kind") or "user",
            queued,
        )
        return "delivered", DELIVERED_REASON, session_id, queued

    async def _target_row(self, spec: ScheduleSpec) -> dict[str, Any] | None:
        """The history row this fire resumes, resolved now rather than at write time."""
        if spec.target_kind == "latest_of_session":
            return await resolve_latest_run(
                spec.target_run_id,
                history=self._history,
                automation_store=self._automation_store,
            )
        row: dict[str, Any] | None = await self._history.history_entry(spec.target_run_id)
        return row

    def _context_refusal(self, spec: ScheduleSpec, row: dict[str, Any]) -> str | None:
        """The ceiling on a rolling continuation, or None.

        Reads the conversation's own final fill rather than estimating one: the
        history row already carries what the harness reported, so this costs a
        dictionary lookup and cannot disagree with what the session sidebar showed.
        A row with no measurement is not evidence of a full conversation, so an
        unmeasured one is allowed through.
        """
        ceiling = float(spec.context_ceiling_pct or 0.0)
        if not ceiling:
            return None
        measured = row.get("final_context_pct")
        if not isinstance(measured, int | float) or measured <= 0:
            return None
        if float(measured) < ceiling:
            return None
        return (
            f"{RESUME_REASON_LABELS['context_ceiling']} "
            f"({round(float(measured) * 100)}% of its context window, "
            f"ceiling {round(ceiling * 100)}%)"
        )

    # ------------------------------------------------------------- follow-ups

    async def _queue_messages(
        self,
        schedule: dict[str, Any],
        spec: ScheduleSpec,
        session_id: str,
        *,
        run_id: str,
        started_on_prompt: bool = False,
    ) -> int:
        """Stage what this schedule says, in order, through the ordinary prompt queue.

        Bind-on-first-run means these can be written the moment the session exists:
        each keys to the session *and* the first agent run it gets, so a message can
        never land in a conversation it was not written for. A delay becomes a
        `not_before` constraint enforced by the queue, never a timer here.

        A **spawn**'s prompt is not here - it rides argv as the seed - and neither is the
        prompt of a **resume** that started on it (``started_on_prompt``), which spares it
        the wait for the CLI to be ready for a paste (`cli_startup.py`). The prompt is
        here in the cases where nothing may be sent yet or the CLI cannot start on one
        (`_prompt_hold`), and when the conversation turned out to be open already.

        Who the message is *from* decides how it may be armed, and the queue - not this
        method - enforces it (`prompt_queue.enqueue`):

        - a person's resume stages its prompt (the editor's "Then say") as that
          person's own message, armed: a person's schedule is a deferred press of a
          button they could have pressed themselves, so the text they wrote for the
          conversation is theirs, sent when they said. It is ``user``-authored with the
          schedule as its origin, so it auto-delivers wherever the conversation has
          auto-delivery, like anything they typed and armed (the operator's decision,
          2026-12-06; before it, this prompt waited as a draft even with auto-delivery
          on, while the editor said it would be delivered);
        - a person's further messages stay ``rule`` drafts: the editor offers no way to
          arm them, and the queue never arms a ``rule`` message on its own;
        - an agent's resume of **its own** conversation is the answer to a request that
          conversation made, so it is armed by naming the schedule in `solicited_by`;
        - an agent's resume of **another** conversation is that agent's message, armed
          only under the receiving conversation's `accept_agent_messages` grant.

        Agent-authored text is headed by `agent_message_header` either way.
        """
        queued = 0
        base = self._clock()
        messages = list(spec.follow_ups)
        has_prompt = spec.action == "resume" and bool(spec.prompt.strip())
        prompt_first = has_prompt and not started_on_prompt
        if prompt_first:
            messages.insert(0, FollowUp(body=_resume_prompt(schedule, spec)))
        by_agent = str(schedule.get("author_kind")) == AUTHOR_AGENT
        own = by_agent and _resumes_its_author(schedule)
        # A message keeps its place in what the schedule says, wherever the first one went.
        first = 1 if has_prompt and started_on_prompt else 0
        for index, item in enumerate(messages, start=first):
            delay = item.delay_seconds
            if started_on_prompt and by_agent:
                # Armed below, with nothing ahead of it in the queue any more to wait for.
                delay = max(delay, OPENING_PROMPT_LOAD_SECONDS)
            constraints = {"not_before": base + delay} if delay else None
            body = item.body
            sender: dict[str, Any] = {
                "armed": item.armed,
                "sender_kind": "rule",
                "sender_id": f"schedule:{run_id}",
            }
            if own:
                sender = {
                    "armed": True,
                    "sender_kind": "rule",
                    "sender_id": f"schedule:{run_id}",
                    "solicited_by": str(schedule["id"]),
                }
            elif by_agent and spec.action == "resume":
                author = str(schedule.get("author_session_id") or "") or None
                sender = {
                    "armed": True,
                    "sender_kind": "agent",
                    "sender_id": author,
                    "origin_session_id": author,
                }
            elif prompt_first and index == 0:
                sender = {
                    "armed": True,
                    "sender_kind": "user",
                    "sender_id": f"schedule:{run_id}",
                }
            try:
                await self._enqueue(
                    target_session_id=session_id,
                    body=body,
                    sender_label=f"Schedule · {spec.label}",
                    constraints=constraints,
                    origin={
                        "kind": "schedule",
                        "label": spec.label,
                        "index": index,
                        "schedule_id": str(schedule["id"]),
                        "author_kind": str(schedule.get("author_kind") or "user"),
                    },
                    **sender,
                )
            except Exception:  # noqa: BLE001 - the session started; the queue is best effort
                log.exception(
                    "scheduled message %d could not be queued for session %s",
                    index + 1,
                    session_id,
                )
                continue
            log.info(
                "scheduled message queued schedule_id=%s run_id=%s session_id=%s index=%d "
                "sender_kind=%s armed_request=%s delay_seconds=%s",
                schedule["id"],
                run_id,
                session_id,
                index,
                sender["sender_kind"],
                sender["armed"],
                item.delay_seconds,
            )
            queued += 1
        return queued

    # ---------------------------------------------------------------- helpers

    def _session_live(self, session_id: Any) -> bool:
        if not session_id:
            return False
        session = self.sessions.sessions.get(str(session_id))
        if session is None:
            return False
        return str(getattr(session.record, "state", "")) not in {"exited", "crashed"}

    def run_in_progress(self, schedule: dict[str, Any]) -> bool:
        """Whether the session this schedule last started is still open.

        The same reading the overlap guard takes, exposed so the Schedule tab can say
        "still open" on the row *before* the next fire is skipped for it, rather than
        leaving the reader to find that out from a run row afterwards.
        """
        return self._session_live(schedule.get("last_session_id"))

    # ------------------------------------------------------------- lifecycle

    async def restore(self) -> None:
        """Repair every enabled schedule's next fire at daemon start.

        A window that passed while the process was down is deliberately left in
        the past, so the next sweep applies the missed-window policy to it rather
        than pretending it never came due.

        Only two cases are recomputed. A **cron** schedule's next fire is a
        function of a timezone database and a definition that a redeploy or an
        upgrade can change underneath the cached value, so it is derived again.
        A schedule with **no** stored fire at all is repaired because an armed
        schedule that can never fire is the failure this feature must not have.
        An interval's stored fire is left exactly as it is: recomputing it would
        restart the interval on every daemon restart, and on a desktop app that
        reloads several times an hour a 6-hourly job would then never run.
        """
        moment = self._clock()
        for schedule in await self.store.list_schedules():
            if not schedule.get("enabled"):
                continue
            stored = schedule.get("next_fire_at")
            overdue = isinstance(stored, int | float) and float(stored) <= moment
            if overdue:
                continue
            if stored is not None and str(schedule.get("trigger_kind")) != "cron":
                continue
            spec = spec_from_row(schedule)
            following = first_occurrence(spec, now=moment)
            if following != stored:
                await self.store.set_next_fire(str(schedule["id"]), following, now=moment)

    async def status(self) -> dict[str, Any]:
        schedules = await self.store.list_schedules()
        return {
            "enabled": bool(getattr(self.config, "scheduled_runs_enabled", True)),
            "total": len(schedules),
            "armed": sum(1 for item in schedules if item.get("enabled")),
        }
