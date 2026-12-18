"""Scheduled runs: definitions, previews, and their run history."""

from __future__ import annotations

import logging
import time
from collections.abc import Sequence
from typing import Any

from aiohttp import web

from .. import (
    app_keys as keys,
)
from .. import (
    session_titles,
)
from ..config import Config
from ..errors import NotFound
from ..http_support import json_response
from ..schedule_authoring import ScheduleAuthoringService
from ..schedule_model import real_model
from ..schedule_store import APPROVAL_PENDING, ScheduleStore, counts_as_active
from ..scheduler import ScheduleService, spec_from_row
from ..schedules import (
    fires_per_day,
    first_occurrence,
    next_occurrence,
    parse_action,
    parse_spec,
    parse_trigger,
)
from ..session_resume import resolve_latest_runs
from ..ui_messages import ui_message
from .support import _human_sender_kind, _observations_project

log = logging.getLogger(__name__)


def _schedule_service(request: web.Request) -> ScheduleService:
    service = request.app.get(keys.SCHEDULES)
    if service is None:  # pragma: no cover - only a partially built app
        raise web.HTTPServiceUnavailable(text="scheduled runs are unavailable")
    return service


def _authoring(request: web.Request) -> ScheduleAuthoringService:
    service = request.app.get(keys.SCHEDULE_AUTHORING)
    if service is None:  # pragma: no cover - only a partially built app
        raise web.HTTPServiceUnavailable(text="scheduled runs are unavailable")
    return service


async def _schedule_view(request: web.Request, schedule: dict[str, Any]) -> dict[str, Any]:
    """One schedule, described exactly as the listing describes it."""
    return (await _schedule_views(request, [schedule]))[0]


async def _schedule_views(
    request: web.Request, schedules: Sequence[dict[str, Any]], *, runs: int = 5
) -> list[dict[str, Any]]:
    """Schedules, each with what a reader cannot derive from its row.

    `blocked` is the live permission answer rather than a stored flag: a Project
    can be opted out after a schedule was written, and a row that still reads
    `enabled` while nothing will ever fire is the exact lie this surface exists
    to avoid. `runs` is the recent history the tab shows under the row.

    Everything is read for the whole list at once. Read per row, 206 schedules were
    some five hundred waits on the store threads and took 8 to 14 seconds on a busy
    daemon (2026-12-18); the number of reads here does not grow with the list.
    """
    started = time.monotonic()
    store: ScheduleStore = request.app[keys.SCHEDULE_STORE]
    projects = request.app[keys.PROJECTS].projects
    gate = request.app.get(keys.AUTOMATION_GATE)
    config: Config = request.app[keys.CONFIG]
    service = _schedule_service(request)
    blocked: dict[str, str] = {}
    for project_id in dict.fromkeys(str(schedule["project_id"]) for schedule in schedules):
        project = projects.get(project_id)
        if project is None:
            reason = "project_missing"
        elif gate is not None and "scheduled_runs" not in await gate(str(project.root)):
            reason = "automation_disabled"
        else:
            reason = "" if config.scheduled_runs_enabled else "install_disabled"
        blocked[project_id] = reason
    targets = await _schedule_target_views(request, schedules)
    models = await _schedule_models(request, schedules, targets)
    recent = await store.recent_runs([str(schedule["id"]) for schedule in schedules], limit=runs)
    views = []
    for schedule in schedules:
        project = projects.get(str(schedule["project_id"]))
        views.append(
            {
                **schedule,
                "project_name": project.name if project else "",
                "blocked": blocked[str(schedule["project_id"])],
                # Read live for the same reason `blocked` is: the session a fire started
                # is closed by a person whenever they like, and this is what the overlap
                # guard will read at the next fire.
                "run_in_progress": service.run_in_progress(schedule),
                "target": targets.get(str(schedule["id"])),
                "runs_with": models[str(schedule["id"])],
                "runs": recent.get(str(schedule["id"]), []),
            }
        )
    log.debug(
        "schedule_views schedules=%d targets=%d ms=%.0f",
        len(views),
        len(targets),
        (time.monotonic() - started) * 1000,
    )
    return views


async def _schedule_models(
    request: web.Request,
    schedules: Sequence[dict[str, Any]],
    targets: dict[str, dict[str, Any]],
) -> dict[str, dict[str, str]]:
    """The model each schedule's next run will use, and how that is known.

    Keyed by schedule id. `source` is `schedule` (it names one), `conversation` (a resume
    keeps its own), `project` or `harness` (a default that applies because it names none),
    `last_run` (no default is written down, but the session it last started reported one),
    or "" when nothing says. A row that names no model used to say nothing at all, and
    nineteen of twenty-two such rows had never run, so the defaults are what answer.
    """
    projects = request.app[keys.PROJECTS].projects
    found: dict[str, dict[str, str]] = {}
    pairs: dict[str, tuple[str, str]] = {}
    for schedule in schedules:
        key = str(schedule["id"])
        backend = str(schedule.get("backend") or "")
        model, source = str(schedule.get("model") or ""), "schedule"
        if str(schedule.get("action") or "spawn") == "resume":
            target = targets.get(key) or {}
            backend = str(target.get("backend") or "")
            model, source = str(target.get("model") or ""), "conversation"
        found[key] = {"backend": backend, "model": model, "source": source if model else ""}
        project = projects.get(str(schedule["project_id"]))
        # A launch profile can carry a model of its own, which nothing here reads, so the
        # defaults it would override are not offered as the answer.
        if not model and source == "schedule" and backend and not schedule.get("profile_id"):
            if project is not None:
                pairs[key] = (str(project.root), backend)
    defaults = await _schedule_service(request).default_models.resolve(pairs.values())
    for key, pair in pairs.items():
        if defaults[pair].model:
            found[key].update(model=defaults[pair].model, source=defaults[pair].source)
    unknown = {
        str(schedule["id"]): str(schedule.get("last_session_id") or "")
        for schedule in schedules
        if not found[str(schedule["id"])]["model"]
        and str(schedule.get("action") or "spawn") != "resume"
        and schedule.get("last_session_id")
    }
    history = request.app.get(keys.HISTORY)
    if unknown and history is not None:
        runs = await history.agent_runs_for_sessions(list(unknown.values()))
        for key, session_id in unknown.items():
            reported = [real_model(run.get("model")) for run in runs.get(session_id, [])]
            if latest := next((model for model in reversed(reported) if model), ""):
                found[key].update(model=latest, source="last_run")
    return found


async def _schedule_target_views(
    request: web.Request, schedules: Sequence[dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    """What each resume schedule points at, named the way the operator would name it.

    Keyed by schedule id; a schedule that starts a new session has no entry.

    Resolved on read rather than stored beside the id, for the same reason `blocked`
    is: a stored label would keep claiming a conversation that has since been deleted
    from History, and a row that reads armed against a target that no longer exists is
    exactly the lie this surface exists to avoid. ``missing`` is the honest answer, and
    the schedule's next fire will disable itself on it.

    For a rolling continuation this also reports where the conversation has actually
    got to, which is the one thing about that kind a reader cannot work out for
    themselves.
    """
    pointing = {
        str(schedule["id"]): schedule
        for schedule in schedules
        if str(schedule.get("action") or "spawn") == "resume"
    }
    if not pointing:
        return {}
    run_ids = {key: str(item.get("target_run_id") or "") for key, item in pointing.items()}
    history = request.app.get(keys.HISTORY)
    rows: dict[str, dict[str, Any]] = {}
    latest: dict[str, dict[str, Any]] = {}
    if history is not None:
        rows = await history.history_entries([value for value in run_ids.values() if value])
        rolling = [
            run_ids[key]
            for key, item in pointing.items()
            if run_ids[key] in rows and str(item.get("target_kind")) == "latest_of_session"
        ]
        if rolling:
            latest = await resolve_latest_runs(
                rolling, history=history, automation_store=request.app[keys.AUTOMATION_STORE]
            )
    # The two-name rule is `session_titles.py`'s, and asking it is what keeps this row in
    # step with the History browser, the sidebar, and every other surface that names a run.
    titles = await session_titles.generated_titles(
        request.app.get(keys.AUTOMATION_STORE),
        {session_titles.row_run_id(row) for row in (*rows.values(), *latest.values())},
    )
    views: dict[str, dict[str, Any]] = {}
    for key, item in pointing.items():
        run_id = run_ids[key]
        row = rows.get(run_id)
        if row is None:
            views[key] = {"run_id": run_id, "missing": True}
            continue
        resolved = row
        if str(item.get("target_kind")) == "latest_of_session":
            resolved = latest.get(run_id) or row
        views[key] = {
            "run_id": run_id,
            "missing": False,
            "backend": str(row.get("backend") or ""),
            "name": session_titles.row_display_name(row, titles),
            "resolved_run_id": str(resolved["id"]),
            "resolved_name": session_titles.row_display_name(resolved, titles),
            "resolved_at": resolved.get("last_message_at") or resolved.get("spawned_at"),
            "context_pct": resolved.get("final_context_pct"),
            "model": real_model(resolved.get("model")),
        }
    return views


def _is_active(schedule: dict[str, Any]) -> bool:
    return counts_as_active(
        enabled=schedule["enabled"],
        approval_state=schedule["approval_state"],
        last_outcome=schedule["last_outcome"],
    )


async def list_schedules(request: web.Request) -> web.Response:
    """Every schedule, or one Project's.

    The unscoped form is what makes the tab's fleet toggle possible: "what fires
    tonight" is not a per-Project question, even though every schedule belongs to
    exactly one Project.

    `state=active` leaves out what the tab folds away. Finished schedules are kept as a
    record and only accumulate - 175 of one Project's 206, and 88% of its answer - so a
    reader who has not opened that section should not wait for it. `counts` says how
    many there are either way, which is what the folded section's heading shows.
    """
    state = request.query.get("state") or "all"
    if state not in {"all", "active"}:
        raise ValueError(ui_message("schedules.list_state", value1=state))
    store: ScheduleStore = request.app[keys.SCHEDULE_STORE]
    project_id = request.query.get("project_id") or None
    if project_id and project_id not in request.app[keys.PROJECTS].projects:
        raise ValueError(ui_message("schedules.5b235e325f", value1=project_id))
    rows = await store.list_schedules(project_id)
    active = [row for row in rows if _is_active(row)]
    service = _schedule_service(request)
    return json_response(
        {
            "schedules": await _schedule_views(request, active if state == "active" else rows),
            "counts": {"total": len(rows), "active": len(active)},
            "status": await service.status(),
        }
    )


async def schedule_summary(request: web.Request) -> web.Response:
    """Per-Project schedule counts, for the Schedule tab's badge.

    Deliberately not the listing: a listing resolves every row's live permission
    answer, its target conversation and its recent runs, which is the right cost
    for a tab somebody opened and the wrong one for a number redrawn on every
    schedule change. `active` is what the tab leads with (`counts_as_active`), so
    the badge and the tab cannot disagree about how many there are.
    """
    store: ScheduleStore = request.app[keys.SCHEDULE_STORE]
    return json_response({"projects": await store.project_counts()})


async def list_project_schedules(request: web.Request) -> web.Response:
    project = _observations_project(request)
    store: ScheduleStore = request.app[keys.SCHEDULE_STORE]
    rows = await store.list_schedules(project.id)
    service = _schedule_service(request)
    return json_response(
        {
            "project_id": project.id,
            "schedules": await _schedule_views(request, rows),
            "status": await service.status(),
        }
    )


async def create_project_schedule(request: web.Request) -> web.Response:
    """Write a new schedule for one Project.

    Permission is deliberately *not* required to write one: a user may author a
    schedule and opt the Project in afterwards, and refusing the write would make
    the toggle discoverable only by failing. What permission gates is firing, and
    the response says so through `blocked`.
    """
    project = _observations_project(request)
    body = await request.json()
    schedule = await _authoring(request).create_for_person(project, body)
    return json_response(await _schedule_view(request, schedule), 201)


async def patch_schedule(request: web.Request) -> web.Response:
    """Replace a definition, or arm/disarm it.

    A body carrying only `enabled` is the pause switch and keeps the existing
    definition; anything else is a full replacement validated exactly like a
    create, because a schedule is small and a partial-update surface over a
    trigger is how one ends up with a cron expression and an interval both set.
    """
    store: ScheduleStore = request.app[keys.SCHEDULE_STORE]
    schedule_id = request.match_info["schedule_id"]
    current = await store.get(schedule_id)
    if current is None:
        raise NotFound(schedule_id, kind="schedule")
    body = await request.json()
    revision = body.get("revision")
    if revision is not None and not isinstance(revision, int):
        raise ValueError(ui_message("schedules.00d3952d5c"))
    now = time.time()
    if set(body) <= {"enabled", "revision"} and "enabled" in body:
        spec = spec_from_row(current)
        enabled = bool(body["enabled"])
        if enabled and str(current.get("approval_state")) == APPROVAL_PENDING:
            # Arming an agent's pending request from the tab is approving it, and goes
            # through the one approval path so the decision is recorded and the agent
            # that asked is told.
            approved = await _authoring(request).decide(
                schedule_id, "approve", decided_by=_human_sender_kind(request)
            )
            return json_response(await _schedule_view(request, approved))
        if enabled and spec.expires_at is not None and spec.expires_at <= now:
            # Re-arming an expired row would disarm it again on the next sweep, which
            # reads as a switch that does nothing; the end date is what needs moving.
            return json_response(
                {"error": ui_message("schedules.rearm_expired"), "code": "expired"}, 409
            )
        updated = await store.set_enabled(
            schedule_id,
            enabled,
            next_fire_at=first_occurrence(spec, now=now) if enabled else None,
            reason="" if enabled else "paused",
            now=now,
        )
    else:
        spec = parse_spec(body)
        updated = await store.replace(
            schedule_id,
            spec=spec,
            next_fire_at=first_occurrence(spec, now=now),
            revision=revision,
            now=now,
            fires_per_day=fires_per_day(spec, now=now),
        )
        if updated is None:
            return json_response(
                {
                    "error": ui_message("schedules.de784dcebc"),
                    "code": "revision_conflict",
                },
                409,
            )
    if updated is None:
        raise NotFound(schedule_id, kind="schedule")
    await request.app[keys.EVENTS].emit(
        "schedule_changed",
        source="user",
        action="updated",
        schedule_id=schedule_id,
        project_id=str(updated["project_id"]),
    )
    return json_response(await _schedule_view(request, updated))


async def delete_schedule(request: web.Request) -> web.Response:
    store: ScheduleStore = request.app[keys.SCHEDULE_STORE]
    schedule_id = request.match_info["schedule_id"]
    existing = await store.get(schedule_id)
    if not await store.delete(schedule_id):
        raise NotFound(schedule_id, kind="schedule")
    await request.app[keys.EVENTS].emit(
        "schedule_changed",
        source="user",
        action="deleted",
        schedule_id=schedule_id,
        project_id=str(existing["project_id"]) if existing else "",
    )
    return json_response({"deleted": True, "id": schedule_id})


async def run_schedule_now(request: web.Request) -> web.Response:
    """Fire one schedule immediately.

    Still subject to every fire-time guard except lateness - an explicit request
    is never a missed window - so "Run now" cannot be used to walk around the
    Project opt-in or the overlap policy.
    """
    service = _schedule_service(request)
    schedule_id = request.match_info["schedule_id"]
    run = await service.run_now(schedule_id)
    if run is None:
        raise NotFound(schedule_id, kind="schedule")
    store: ScheduleStore = request.app[keys.SCHEDULE_STORE]
    schedule = await store.get(schedule_id)
    return json_response(
        {
            "run": run,
            "schedule": await _schedule_view(request, schedule) if schedule else None,
        }
    )


async def decide_schedule(request: web.Request) -> web.Response:
    """Approve or dismiss an agent's pending schedule request.

    The Fleet Queue and the Schedule tab both call this; a decision taken on one
    device answers `already_decided` on the other rather than winning twice.
    """
    schedule_id = request.match_info["schedule_id"]
    body = await request.json()
    decision = str(body.get("decision") or "").strip()
    updated = await _authoring(request).decide(
        schedule_id, decision, decided_by=_human_sender_kind(request)
    )
    return json_response(await _schedule_view(request, updated))


async def list_schedule_runs(request: web.Request) -> web.Response:
    store: ScheduleStore = request.app[keys.SCHEDULE_STORE]
    schedule_id = request.match_info["schedule_id"]
    if await store.get(schedule_id) is None:
        raise NotFound(schedule_id, kind="schedule")
    limit = int(request.query.get("limit") or 50)
    return json_response({"runs": await store.runs(schedule_id, limit=limit)})


async def preview_schedule(request: web.Request) -> web.Response:
    """Answer "when would this trigger fire" for an unsaved definition.

    The editor calls this on every trigger change. A cron expression is the one
    field in this feature whose meaning cannot be read off its own text, and a
    surface that shows the next fire times is the difference between writing one
    confidently and finding out at 3 a.m.

    It reads the trigger and the action and nothing else (`parse_trigger`, the same
    validation Save runs on those fields). The editor re-asks only when one of those
    changes, so a field outside them - a name or a prompt still blank while the
    trigger is being written - must not be able to fail the answer: the error would
    stand under the trigger until the trigger itself was edited.
    """
    body = await request.json()
    now = time.time()
    action = parse_action(body)
    trigger = parse_trigger(body, action=action, now=now)
    fires: list[float] = []
    cursor = now
    for _ in range(5):
        following = next_occurrence(trigger, cursor)
        if following is None:
            break
        fires.append(following)
        cursor = following
    log.debug(
        "schedule_preview trigger=%s action=%s fires=%d",
        trigger.trigger_kind,
        action,
        len(fires),
    )
    return json_response({"next_fires": fires, "now": now})


ROUTES: tuple[web.RouteDef, ...] = (
    # Scheduled runs. Definitions are Project-owned (a spawn belongs to
    # exactly one Project) while the listing is also reachable unscoped,
    # because "what fires tonight" spans them.
    web.get("/api/schedules", list_schedules),
    # Registered ahead of the `{schedule_id}` resources so the literal path is the
    # one that answers a GET for it.
    web.get("/api/schedules/summary", schedule_summary),
    web.post("/api/schedules/preview", preview_schedule),
    web.get("/api/projects/{project_id}/schedules", list_project_schedules),
    web.post("/api/projects/{project_id}/schedules", create_project_schedule),
    web.patch("/api/schedules/{schedule_id}", patch_schedule),
    web.delete("/api/schedules/{schedule_id}", delete_schedule),
    web.post("/api/schedules/{schedule_id}/run", run_schedule_now),
    # Approving or dismissing an agent's pending request: the human act that arms
    # it, or the one that says no. Reachable from the phone like every decision.
    web.post("/api/schedules/{schedule_id}/decide", decide_schedule),
    web.get("/api/schedules/{schedule_id}/runs", list_schedule_runs),
)
