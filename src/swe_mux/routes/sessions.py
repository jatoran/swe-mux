"""The session lifecycle: listing, spawning, editing, ending, and attachments."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import shutil
import time
from pathlib import Path
from typing import Any, cast, get_args

from aiohttp import web
from aiohttp.multipart import BodyPartReader

from .. import (
    app_keys as keys,
)
from .. import operator_input, worktree_mutation
from ..adapters import BackendAdapter
from ..approvals import DEFAULT_ALLOW_RULES, normalize_rules
from ..config import Config
from ..delivery_readiness import DISPLAY_SCREEN_MAX_AGE_SECONDS
from ..git_projects import resolve_project
from ..harness import (
    HARNESSES,
    descriptor,
    has_observable_transcript,
    is_agent_harness,
    publishes_cli_state,
    require_backend,
)
from ..http_support import json_response
from ..layouts import attach_terminal, layout_terminal_ids, replace_terminal
from ..models import (
    APPROVAL_MODES,
    ProjectRecord,
    StandingActivityKind,
)
from ..profiles import resolve_agent_profile, resolve_profile
from ..project_files import (
    project_approval_ceiling,
    project_approval_rules,
    read_project_config,
)
from ..projects import LayoutRevisionConflict, ProjectManager
from ..prompt_queue import (
    delivery_summary,
    stage_seed_argv,
)
from ..session import (
    Session,
    SessionManager,
    acknowledge_turns,
    approval_mode_within,
    clear_all_standing_activity,
    clear_standing_activity,
    mark_unread,
    set_approval_mode,
)
from ..session_attachments import (
    MAX_ATTACHMENT_BYTES,
    MAX_IMAGE_BYTES,
    attachment_workspace_root,
    store_session_attachment,
)
from ..session_media import session_media_directory
from ..session_recovery import SessionRecoveryStore
from ..session_restart import (
    END_SETTLE_TIMEOUT_SECONDS,
    RESTART_END_REASON,
    RESTART_LINEAGE_RELATION,
    RestartAssessment,
    RestartBlocker,
    RestartFacts,
    assess_restart,
)
from ..session_resume import ResumeRefused, resume_run
from ..spawn_contract import (
    SpawnRequest,
    apply_spawn_model,
    resolve_contained_cwd,
    resolve_listed_cwd,
    resolve_spawn_model,
)
from ..transcript_view import conversation_is_readable
from ..ui_messages import ui_message
from . import terminal, voice
from .support import _optional_json, refuse_agent_session_caller

log = logging.getLogger(__name__)


def _session_row(app: web.Application, session: Session, *, now: float) -> dict[str, Any]:
    """One session as the fleet list serves it: the snapshot, ordered and enriched.

    Shared by the list and the single-session read, so a browser that refreshes one
    row (because an event told it only that row moved) gets exactly what a full
    list would have given it for that row, revision and generation included.
    """
    item = session.record.snapshot()
    item["_snapshot_generation"] = app[keys.DAEMON_GENERATION]
    item["_snapshot_revision"] = session.revision
    item["_snapshot_enriched"] = True
    # This readiness is display-only and never authorizes a PTY write. Reuse a
    # bounded classifier verdict so simultaneous browser refreshes cannot make
    # GET /api/sessions repeatedly scan every live terminal on the event loop.
    # On a fleet the readiness watcher is already following, that cache is
    # warm from its last tick and this endpoint scans nothing at all.
    delivery = app[keys.FLEET].readiness.evaluate(
        session,
        record_metrics=False,
        snapshot_pty_cache_seconds=DISPLAY_SCREEN_MAX_AGE_SECONDS,
    )
    item["delivery_readiness"] = delivery_summary(session.record, delivery, observed_at=now)
    # Present only while something is actually sitting in the composer, so a
    # client can treat presence as the whole signal. The character estimate
    # stays server-side: it is inferred from keystrokes, and a number on
    # screen would be read as a measurement (`composer_input.py`).
    composer = getattr(session, "composer", None)
    if composer is not None and composer.pending:
        item["unsent_input"] = {"since": composer.since}
    return item


async def list_sessions(request: web.Request) -> web.Response:
    manager: SessionManager = request.app[keys.SESSIONS]
    now = time.time()
    sessions = [
        _session_row(request.app, session, now=now) for session in manager.sessions.values()
    ]
    await _decorate_generated_titles(request.app, sessions)
    for field in ("project_id", "state", "backend"):
        value = request.query.get(field.removesuffix("_id") if field == "project_id" else field)
        if value:
            sessions = [s for s in sessions if s[field] == value]
    return json_response(sessions)


async def _decorate_generated_titles(app: web.Application, items: list[dict[str, Any]]) -> None:
    run_ids = {
        str(item.get("agent_run_id") or item.get("id"))
        for item in items
        if item.get("agent_run_id") or item.get("agent_visible")
    }
    if not run_ids:
        return
    # Filtered by run id, not swept off the newest N: a page of old History rows would
    # otherwise fall outside the window and render as never having been titled.
    annotations = await app[keys.AUTOMATION_STORE].annotations(
        agent_run_ids=sorted(run_ids), tag="title", limit=1000
    )
    by_run: dict[str, dict[str, Any]] = {}
    for annotation in annotations:
        run_id = str(annotation["agent_run_id"])
        if run_id in run_ids and run_id not in by_run:
            by_run[run_id] = annotation
    for item in items:
        run_id = str(item.get("agent_run_id") or item.get("id") or "")
        titled = by_run.get(run_id)
        if titled:
            # A provisional title is still refining and may change again; a settled
            # one is frozen. Surfacing the lifecycle stability lets a client mark an
            # auto-title that is still converging rather than reading its churn as a
            # bug. Parsed from the title_lifecycle evidence the titler records; absent
            # on legacy titles, which stay unmarked.
            titled["stability"] = _title_stability(titled.get("evidence_json"))
            item["generated_title"] = titled["content"]
            item["generated_title_annotation"] = titled


def _title_stability(evidence_json: Any) -> str | None:
    """Read `stability` out of a title annotation's title_lifecycle evidence."""
    if not isinstance(evidence_json, str) or not evidence_json:
        return None
    try:
        evidence = json.loads(evidence_json)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(evidence, list):
        return None
    for entry in evidence:
        if isinstance(entry, dict) and entry.get("kind") == "title_lifecycle":
            stability = entry.get("stability")
            return str(stability) if stability else None
    return None


def _decorate_conversation_holders(app: web.Application, items: list[dict[str, Any]]) -> None:
    """Mark history rows whose conversation a live CLI process already holds.

    A row is offered with a Resume action, and a conversation checked out by a
    background agent (or by any other live CLI) cannot take one: the resume would
    spawn a process that refuses and exits. The listing states that rather than
    letting the operator discover it by pressing the button, and it is read live
    rather than stored, because ownership ends when that process does and a stored
    flag would outlive the fact.

    One directory read for the whole page; rows of a harness that publishes no such
    state are left untouched. So is a conversation one of mux's own live panes is
    on: that is a different fact with its own refusal (`conversation_live`, which
    names the pane), and describing a pane the operator can see as "another CLI"
    would be worse than saying nothing.
    """
    manager = app.get(keys.SESSIONS)
    if manager is None or not items:
        return
    holders = manager.conversation_holders()
    if not holders:
        return
    mux_owned = {
        session.record.native_session_id
        for session in manager.sessions.values()
        if session.record.state not in {"exited", "crashed"}
    }
    for item in items:
        backend = str(item.get("backend") or "")
        if backend not in HARNESSES or not publishes_cli_state(require_backend(backend)):
            continue
        native_id = str(item.get("native_id") or "")
        if native_id in mux_owned:
            continue
        holder = holders.get(native_id)
        if holder is None:
            continue
        item["held_by"] = {
            "kind": holder.kind,
            "pid": holder.pid,
            "job_id": holder.job_id,
            "name": holder.name,
            "detail": holder.describe(),
        }


async def _project_agent_profile(
    backend: str,
    project: ProjectRecord,
    project_values: dict[str, Any],
    config: Config,
    *,
    app: web.Application,
    project_id: str,
) -> str | None:
    """This Project's default launch profile for one harness, if it has a usable one.

    Two sources, machine-local first: the Project record (chosen in the UI) and then
    the committed `.swe-mux/config.toml`. The committed one names a profile the user
    defined locally; it never carries argv of its own.

    An unusable default degrades to a diagnostic rather than to a failed spawn. It is
    a *default*, so refusing would make one stale id in a shared repository file stop
    every agent session in the Project from starting, which is a worse outcome than
    starting without the arguments and saying so. An explicitly requested
    `profile_id` is the opposite case and still raises.
    """
    selected = project.default_agent_profiles.get(backend) or (
        project_values.get("default_agent_profiles") or {}
    ).get(backend)
    if not selected:
        return None
    try:
        resolve_agent_profile(config, str(selected), backend)
    except ValueError as exc:
        detail = exc.args[0] if exc.args else str(exc)
        message = detail.get("profile_id", str(detail)) if isinstance(detail, dict) else str(detail)
        log.warning(
            "project_launch_profile_unavailable project_id=%s backend=%s profile_id=%s reason=%s",
            project_id,
            backend,
            selected,
            message,
        )
        await app[keys.EVENTS].emit(
            "project_launch_profile_unavailable",
            source="projects",
            project_id=project_id,
            backend=backend,
            profile_id=str(selected),
            error=message,
        )
        return None
    return str(selected)


async def _spawn_from_body(
    app: web.Application, body: dict[str, Any], *, initial_output: bytes | None = None
) -> Session:
    startup_started_at = time.perf_counter()
    startup_timing_ms: dict[str, float] = {}
    spec = SpawnRequest.parse(body)
    manager: SessionManager = app[keys.SESSIONS]
    projects: ProjectManager = app[keys.PROJECTS]
    project_id = spec.project_id
    if project_id not in projects.projects:
        raise ValueError(ui_message("sessions.5b235e325f", value1=project_id))
    owning_project = projects.projects[project_id]
    config: Config = app[keys.CONFIG]
    seed_cwd = owning_project.root
    project_started_at = time.perf_counter()
    project = await resolve_project(seed_cwd)
    startup_timing_ms["project_resolution"] = round(
        (time.perf_counter() - project_started_at) * 1000, 1
    )
    config_started_at = time.perf_counter()
    project_config = await read_project_config(seed_cwd, project=project)
    startup_timing_ms["project_config"] = round((time.perf_counter() - config_started_at) * 1000, 1)
    project_values = (
        project_config["values"] if project_config["status"] in {"ready", "read-only"} else {}
    )
    if project_config["status"] == "malformed":
        await app[keys.EVENTS].emit(
            "project_configuration_error",
            source="project_file",
            path=project_config["path"],
            error=project_config.get("error"),
        )
    backend = (
        spec.backend
        or owning_project.default_backend
        or project_values.get("preferred_backend")
        or config.default_backend
    )
    if spec.completion_mode == "one_shot" and backend != "shell":
        raise ValueError(ui_message("sessions.0405670e9b"))
    # A spawn may target a subdirectory of its own project (a task that runs in
    # ./frontend); the containment check is here because this is the only layer
    # that knows which project owns the request.
    cwd = owning_project.root
    worktree_project_root: Path | None = None
    if spec.cwd:
        try:
            cwd = resolve_contained_cwd(spec.cwd, Path(owning_project.root))
        except ValueError:
            # Outside the root. Before refusing, ask git whether this is a worktree of
            # the project's own repository — parallel agent worktrees are the same
            # codebase on another branch and a session belongs in them. The git query
            # only runs on this failure path, so ordinary spawns pay nothing for it.
            cwd = resolve_listed_cwd(
                spec.cwd,
                await worktree_mutation.listed_worktree_paths(owning_project.root),
            )
            worktree_project_root = Path(owning_project.root).resolve()
    executable = spec.executable
    argv = list(spec.argv)
    profile_id: str | None = None
    profile_env: dict[str, str] | None = None
    profile_start_cwd: str | None = None
    if backend == "shell" and not executable:
        profile_id = (
            spec.profile_id
            or owning_project.default_profile_id
            or project_values.get("default_shell_profile")
            or config.default_shell_profile
        )
        profile_started_at = time.perf_counter()
        profile = resolve_profile(config, profile_id, Path(cwd).resolve())
        startup_timing_ms["profile_resolution"] = round(
            (time.perf_counter() - profile_started_at) * 1000, 1
        )
        executable = profile.executable
        argv = [*profile.argv, *argv]
        profile_env = profile.env
        # `cwd_strategy='home'` is the only thing that moves the start directory
        # away from the Project root, and it moves *only* that. Project identity,
        # transcript resolution, and every record stay on the Project cwd: the
        # session still belongs to that Project, it just does not begin its prompt
        # inside it.
        if profile.start_cwd and profile.start_cwd != str(Path(cwd).resolve()):
            profile_start_cwd = profile.start_cwd
    elif is_agent_harness(backend) and not executable:
        # Three argument slots, least specific first: the harness's global
        # `harness_args`, then this profile's, then whatever the request itself asked
        # for. The adapters already concatenate `default_args` before `opts.args`, so
        # prepending here is the whole of the composition and no adapter changes.
        selected = spec.profile_id or await _project_agent_profile(
            backend,
            owning_project,
            project_values,
            config,
            app=app,
            project_id=project_id,
        )
        if selected:
            profile_started_at = time.perf_counter()
            agent_profile = resolve_agent_profile(config, selected, backend)
            startup_timing_ms["profile_resolution"] = round(
                (time.perf_counter() - profile_started_at) * 1000, 1
            )
            profile_id = agent_profile.profile_id
            executable = agent_profile.executable or executable
            argv = [*agent_profile.argv, *argv]
            profile_env = agent_profile.env or None
            log.info(
                "launch_profile_applied project_id=%s backend=%s profile_id=%s args=%d",
                project_id,
                backend,
                profile_id,
                len(agent_profile.argv),
            )
    resolved_model = ""
    requested_model = spec.model
    if not requested_model and is_agent_harness(backend):
        # The Project's per-harness model default, applied only when the request
        # names none - an explicit model always wins. Same degrade rule as the
        # launch-profile default above: a stale name in a committed file must
        # not stop every session in the Project from starting, so it falls back
        # to no flag with a diagnostic, where an explicitly requested model
        # still refuses below.
        default_model = str((project_values.get("default_agent_models") or {}).get(backend) or "")
        if default_model:
            try:
                resolve_spawn_model(backend, default_model)
            except ValueError as exc:
                detail = exc.args[0] if exc.args else str(exc)
                message = (
                    detail.get("model", str(detail)) if isinstance(detail, dict) else str(detail)
                )
                log.warning(
                    "project_default_model_unavailable project_id=%s backend=%s model=%s reason=%s",
                    project_id,
                    backend,
                    default_model,
                    message,
                )
                await app[keys.EVENTS].emit(
                    "project_default_model_unavailable",
                    source="projects",
                    project_id=project_id,
                    backend=backend,
                    model=default_model,
                    error=message,
                )
            else:
                requested_model = default_model
    if requested_model:
        # After the profile slots and before the seed prompt: the model is a flag
        # that replaces whatever those slots set, and the seed prompt is the
        # positional that must stay last on the command line.
        resolved_model = resolve_spawn_model(backend, requested_model)
        argv = apply_spawn_model(backend, argv, resolved_model)
    if spec.seed_text:
        if not is_agent_harness(backend):
            raise ValueError({"seed_text": "seed prompts require an agent backend"})
        # Short bodies ride argv; over-bound ones are staged into the workspace
        # with a reader prompt (file I/O off-loop). Either way the agent RUNS
        # the prompt — text that must stay unsent travels as `stage_text`. The
        # prompt goes behind whatever flag this CLI reads one from
        # (`seed_prompt_argv`), because a bare positional is a prompt only to some.
        argv = [
            *argv,
            *descriptor(backend).seed_prompt_argv,
            await asyncio.to_thread(stage_seed_argv, cwd, spec.seed_text),
        ]
    if spec.stage_text and not is_agent_harness(backend):
        raise ValueError({"stage_text": "staged prompts require an agent backend"})
    if worktree_project_root is not None:
        adapter = manager.adapters.get(backend)
        if adapter is not None:
            try:
                await asyncio.to_thread(
                    adapter.preflight_worktree,
                    worktree_project_root,
                    Path(cwd).resolve(),
                )
            except Exception as exc:  # noqa: BLE001 - harness trust is best effort
                log.warning(
                    "worktree_harness_preflight_degraded project_id=%s backend=%s "
                    "path=%s error_type=%s",
                    project_id,
                    backend,
                    cwd,
                    type(exc).__name__,
                )
    spawn_values: dict[str, Any] = dict(
        backend=backend,
        name=spec.name,
        cwd=cwd,
        project_id=project_id,
        exe=executable,
        args=argv,
        shell_profile_id=profile_id,
        profile_env=profile_env,
        extra_env=dict(spec.env),
        project_label=owning_project.name,
    )
    if resolved_model:
        # Only when a model was asked for, like every other optional key here: a
        # test double or a future manager with a narrower signature must not have
        # to grow an argument to serve an ordinary spawn.
        spawn_values["model_requested"] = resolved_model
    if worktree_project_root is not None:
        spawn_values["worktree_project_root"] = worktree_project_root
    if initial_output:
        spawn_values["initial_output"] = initial_output
    if profile_start_cwd is not None:
        spawn_values["start_cwd"] = profile_start_cwd
    if isinstance(manager, SessionManager):
        spawn_values["project"] = project
        spawn_values["startup_started_at"] = startup_started_at
        spawn_values["startup_timing_ms"] = startup_timing_ms
    if spec.completion_mode != "interactive":
        spawn_values["completion_mode"] = spec.completion_mode
    session = await manager.spawn(**spawn_values)
    if spec.stage_text:
        await _stage_spawn_text(app, session, spec.stage_text)
    return session


# A freshly spawned Claude reaches its composer in about a second (measured live
# 2026-08-20: readiness at ~1.0s). The timeout is generous because a slow disk or
# an MCP handshake can stretch startup; hitting it does not fail the spawn.
STAGE_READY_TIMEOUT_SECONDS = 15.0


STAGE_READY_POLL_SECONDS = 0.05


async def _stage_spawn_text(app: web.Application, session: Any, text: str) -> None:
    """Leave `text` waiting in a just-spawned agent's composer, unsent.

    Spawn → wait for readiness → bracketed paste with NO carriage return, all
    daemon-side: no mounted pane is involved, so this works headless and from
    any device (proven live 2026-08-20 — the staged session stayed idle with
    zero user messages, and a later Enter submitted exactly the staged text).
    The paste goes through `operator_input.record_operator_input` so composer shadowing and
    delivery-readiness accounting see it as the partial input it is.

    A session that never reads ready still gets the paste: the PTY buffers
    input written before the CLI listens, and the live probe showed an
    immediate-after-spawn paste arriving intact. The `ready` flag on the event
    records which case this was.
    """
    deadline = time.monotonic() + STAGE_READY_TIMEOUT_SECONDS
    ready = False
    while time.monotonic() < deadline:
        if session.record.state in {"exited", "crashed"}:
            raise ValueError({"stage_text": "the session ended before its text could be staged"})
        if session.record.state == "idle":
            ready = True
            break
        await asyncio.sleep(STAGE_READY_POLL_SECONDS)
    if not ready:
        log.warning(
            "spawn_stage_not_ready session=%s state=%s waited=%.1fs",
            session.record.id,
            session.record.state,
            STAGE_READY_TIMEOUT_SECONDS,
        )
    operator_input.record_operator_input(
        app[keys.EVENTS],
        session,
        operator_input.composer_insertion_for(session.record.backend, text),
        source="spawn_stage",
    )
    await app[keys.EVENTS].emit(
        "spawn_text_staged",
        session_id=session.record.id,
        source="spawn_stage",
        characters=len(text),
        ready=ready,
    )


async def spawn_session(request: web.Request) -> web.Response:
    refuse_agent_session_caller(request, operation="spawning a session over HTTP")
    session = await _spawn_from_body(request.app, await request.json())
    return json_response(session.record.snapshot(), 201)


async def get_session(request: web.Request) -> web.Response:
    session = request.app[keys.SESSIONS].resolve(request.match_info["sid"])
    item = _session_row(request.app, session, now=time.time())
    await _decorate_generated_titles(request.app, [item])
    return json_response(item)


async def patch_session(request: web.Request) -> web.Response:
    session = request.app[keys.SESSIONS].resolve(request.match_info["sid"])
    body = await request.json()
    if "name" in body:
        session.record.name = str(body["name"]).strip() or session.record.name
        session.record.auto_named = False
    if "project_id" in body or "project" in body:
        raise ValueError(ui_message("sessions.0042ae4c14"))
    if "pin" in body:
        session.record.pinned_attention = bool(body["pin"])
    if "voice_mode" in body:
        mode = body["voice_mode"]
        if mode is not None and mode not in {"off", "on_demand", "auto"}:
            raise ValueError(ui_message("sessions.8c1da4540d"))
        session.record.voice_mode = mode
    if "voice_content" in body:
        content = body["voice_content"]
        if content is not None and content not in {"summary", "verbatim"}:
            raise ValueError(ui_message("sessions.5a2c817d83"))
        session.record.voice_content = content
    await request.app[keys.HISTORY].update_session_metadata(session.record)
    session.publish_update()
    await request.app[keys.EVENTS].emit("session_updated", session_id=session.record.id)
    return json_response(session.record.snapshot())


async def mark_session_read(request: web.Request) -> web.Response:
    """Acknowledge this session's completed turns, or hand-mark it unread.

    Separate from PATCH because it is written on a dwell timer whenever a human
    is actually looking at a pane, and must not carry PATCH's history metadata
    write. The acknowledgement is clamped and monotone in `acknowledge_turns`, so
    a replayed or out-of-order call is a no-op rather than a lost notification.

    Three shapes, because the dwell timer and the user must not be able to
    impersonate each other:

    - `{"turn_seq": N}` (or an empty body) - implicit catch-up. Refused while an
      explicit unread pin is set, which is what keeps a pane the user marked
      unread from being re-read out from under them by the timer.
    - `{"read": true}` - explicit read. Clears the pin and acknowledges every
      counted turn. Written both by the menu item and by a client whose user has
      returned to a pane they had marked unread, which is the pin's designed end:
      it exists to survive the dwell of the visit that set it.
    - `{"read": false}` - explicit unread. Sets the pin and rolls the mark back.
    """
    session = request.app[keys.SESSIONS].resolve(request.match_info["sid"])
    body = await request.json() if request.body_exists else {}
    if not isinstance(body, dict):
        raise ValueError(ui_message("sessions.fe2741b182"))
    raw = body.get("turn_seq")
    if raw is not None and (not isinstance(raw, int) or isinstance(raw, bool) or raw < 0):
        raise ValueError(ui_message("sessions.c9925d8005"))
    read = body.get("read")
    if read is not None and not isinstance(read, bool):
        raise ValueError(ui_message("sessions.28653553ff"))
    changed = (
        mark_unread(session.record)
        if read is False
        else acknowledge_turns(session.record, raw, explicit=read is True)
    )
    if changed:
        session.publish_update()
        # Other devices hold their own copy of the mark; this is what converges
        # them. A client that acknowledged it itself already shows the result.
        await request.app[keys.EVENTS].emit(
            "session_read",
            session_id=session.record.id,
            turn_seq=session.record.read_turn_seq,
            unread=session.record.unread_pin,
        )
    return json_response(
        {
            "id": session.record.id,
            "turn_seq": session.record.turn_seq,
            "read_turn_seq": session.record.read_turn_seq,
            "read_at": session.record.read_at,
            "unread_pin": session.record.unread_pin,
        }
    )


async def regenerate_session_title(request: web.Request) -> web.Response:
    session = request.app[keys.SESSIONS].resolve(request.match_info["sid"])
    record = session.record
    if not has_observable_transcript(record.backend) or not record.agent_run_id:
        raise ValueError(ui_message("sessions.64b4bb6a16"))
    if record.state in {"exited", "crashed"}:
        raise ValueError(ui_message("sessions.b87823bae5"))
    if record.auto_named is False:
        raise ValueError(ui_message("sessions.565e0b8df1"))
    await request.app[keys.EVENTS].emit(
        "title_regenerate_requested",
        session_id=record.id,
        source="user",
        force_title=True,
    )
    return json_response({"ok": True}, 202)


async def clear_session_standing_activity(request: web.Request) -> web.Response:
    """Manually retract a standing-activity annotation the user can see is wrong.

    Every annotation source is evidence about something the daemon cannot
    observe directly, so any of them can be left holding a claim the user knows
    is false - a completion notification that never arrived, a set adopted
    across a daemon restart whose closes were read as history. The decay path
    for that is a 30-minute TTL, which is a long time to look at a session that
    says an agent is still working when nothing is.

    Bounded on purpose: annotations are not states, so this cannot move
    `SessionState`, `awaiting_reason`, or `delivery_state`, and it cannot
    *assert* activity - only retract it. The run-scoped launch bookkeeping goes
    with it, so a later duplicate completion cannot decrement a fresh
    annotation, and the clear is ledgered like every other one (evidence
    `manual`) rather than silently mutating the record.
    """
    session = request.app[keys.SESSIONS].resolve(request.match_info["sid"])
    try:
        body = await request.json()
    except (ValueError, json.JSONDecodeError):
        body = {}
    kind = str((body or {}).get("kind") or "").strip()
    if kind:
        if kind not in get_args(StandingActivityKind):
            raise ValueError(ui_message("sessions.0577780fcc", value1=kind))
        cleared = clear_standing_activity(
            session, cast(StandingActivityKind, kind), evidence="manual"
        )
    else:
        cleared = clear_all_standing_activity(session, evidence="manual")
    if cleared:
        observation_state = getattr(session, "observation_state", None)
        if isinstance(observation_state, dict) and kind in {"", "background_tasks"}:
            observation_state.get("background_open", {}).clear()
            observation_state.get("background_labels", {}).clear()
        if isinstance(observation_state, dict) and kind in {"", "subagents"}:
            # Both tiers, or the retraction does not hold: the launch registry and
            # the hook counter each re-derive the count the next time any evidence
            # arrives, so leaving either would put back what the user just said is
            # wrong.
            observation_state.get("subagent_launches", {}).clear()
            observation_state["subagent_hook_count"] = 0
        session.publish_update()
    return json_response(
        {
            "ok": True,
            "cleared": cleared,
            "standing_activity": [
                activity.snapshot() for activity in session.record.standing_activity
            ],
        }
    )


def _approval_project_root(app: web.Application, session: Any) -> Path | None:
    """The Project root whose `.swe-mux/config.toml` governs this session."""
    project_id = getattr(session.record, "project_id", "")
    project = app[keys.PROJECTS].projects.get(project_id) if project_id else None
    if project is not None and project.root:
        return Path(project.root)
    cwd = getattr(session.record, "trusted_cwd", "") or getattr(session.record, "cwd", "")
    return Path(cwd) if cwd else None


async def _approval_context(app: web.Application, session: Any) -> dict[str, Any]:
    """Everything the strip needs to render, and the endpoint needs to decide.

    The two Project-file reads happen here — off the hook path, on an explicit
    request — and never inside a decision, which runs while the agent is parked.
    """
    config = app[keys.CONFIG]
    harness = descriptor(session.record.backend) if session.record.backend in HARNESSES else None
    supported = bool(harness and harness.hook_approval_decisions)
    root = _approval_project_root(app, session)
    if root is None:
        rules, ceiling = None, "wait"
    else:
        rules, ceiling = await asyncio.gather(
            asyncio.to_thread(project_approval_rules, root),
            asyncio.to_thread(project_approval_ceiling, root),
        )
    effective_rules = normalize_rules(list(DEFAULT_ALLOW_RULES) if rules is None else rules)
    if not config.approval_allow_all_permitted and ceiling == "allow_all":
        ceiling = "allowlisted"
    unavailable: str | None = None
    if not config.approval_auto_enabled:
        unavailable = "off for this install"
    elif not supported:
        name = harness.display_name if harness else session.record.backend
        unavailable = f"{name} cannot answer approvals through a hook"
    elif not session.record.agent_run_id:
        unavailable = "no agent conversation is running here"
    elif ceiling == "wait":
        unavailable = "this Project does not permit auto-approval"
    return {
        "supported": supported,
        "enabled": bool(config.approval_auto_enabled),
        "ceiling": ceiling,
        "rules": effective_rules,
        "rules_source": "project" if rules is not None else "default",
        "unavailable": unavailable,
        "ttl_seconds": config.approval_grant_ttl_minutes * 60.0,
        "max_auto": config.approval_max_auto_per_grant,
    }


def _approval_snapshot(session: Any, context: dict[str, Any]) -> dict[str, Any]:
    policy = session.record.approval_policy
    now = time.time()
    return {
        **context,
        "policy": policy.snapshot(),
        # The mode that is actually in force, which is not always the stored one:
        # an expired grant or one made against a replaced conversation still
        # reads its stored mode and applies as `wait`. The UI renders this.
        "effective_mode": policy.effective_mode(session.record.agent_run_id or None, now),
        "modes": list(APPROVAL_MODES),
    }


async def get_session_approvals(request: web.Request) -> web.Response:
    session = request.app[keys.SESSIONS].resolve(request.match_info["sid"])
    context = await _approval_context(request.app, session)
    return json_response(_approval_snapshot(session, context))


async def put_session_approvals(request: web.Request) -> web.Response:
    """Set this conversation's approval mode.

    Refusals are explicit and named rather than silently downgrading to `wait`:
    an operator who selects `allow_all` and gets `wait` with no explanation will
    reasonably conclude the control does not work, and then stop trusting the
    one it does have.
    """
    session = request.app[keys.SESSIONS].resolve(request.match_info["sid"])
    body = await request.json()
    mode = str((body or {}).get("mode") or "").strip()
    if mode not in APPROVAL_MODES:
        return json_response(
            {
                "error": ui_message("sessions.a9352886d4", value1=", ".join(APPROVAL_MODES)),
                "code": "invalid_mode",
            },
            400,
        )
    context = await _approval_context(request.app, session)
    if mode != "wait":
        if context["unavailable"]:
            return json_response(
                {"error": context["unavailable"], "code": "approvals_unavailable"}, 409
            )
        if not approval_mode_within(mode, str(context["ceiling"])):
            return json_response(
                {
                    "error": (
                        f"this Project's approval ceiling is {context['ceiling']}"
                        if context["ceiling"] != "allowlisted"
                        or request.app[keys.CONFIG].approval_allow_all_permitted
                        else "allow_all is disabled for this install"
                    ),
                    "code": "above_ceiling",
                },
                409,
            )
        if mode == "allowlisted" and not context["rules"]:
            return json_response(
                {
                    "error": ui_message("sessions.40c9736781"),
                    "code": "empty_allowlist",
                },
                409,
            )
    set_approval_mode(
        session,
        mode,
        rules=list(context["rules"]),
        ttl_seconds=float(context["ttl_seconds"]),
        max_auto=int(context["max_auto"]),
        set_by=str((body or {}).get("set_by") or "ui"),
    )
    session.publish_update()
    await request.app[keys.EVENTS].emit(
        "approval_mode_set",
        session_id=session.record.id,
        source="user",
        mode=mode,
    )
    return json_response(_approval_snapshot(session, context))


async def approve_pending_request(request: web.Request) -> web.Response:
    """Answer the approval this session is showing right now, once.

    Not a mode and deliberately not routed through the policy: this is the
    operator pressing the button the CLI is already displaying, from a device
    that may not have a keyboard on the pane. The guards are the ones the voice
    path established - the same session, the same agent run, this session's own
    screen still classifying as an approval, and the same prompt fingerprint -
    minus voice's two-step challenge, because that exists to compensate for a
    caller who cannot see the screen and a UI button sits next to it.
    """
    session = request.app[keys.SESSIONS].resolve(request.match_info["sid"])
    current = voice._current_voice_approval(session)
    if current is None:
        return json_response(
            {"error": ui_message("sessions.dc1d9f7c1b"), "code": "no_approval"}, 409
        )
    operation, fingerprint = current
    expected = str((await _optional_json(request)).get("fingerprint") or "")
    if expected and expected != fingerprint:
        # The dialog changed between render and click. Answering the new one
        # would be approving something the operator never read.
        return json_response(
            {"error": ui_message("sessions.75083b9671"), "code": "fingerprint_changed"}, 409
        )
    operator_input.record_operator_input(
        request.app[keys.EVENTS], session, "\r", source="approve-once"
    )
    await request.app[keys.EVENTS].emit(
        "approval_answered_once",
        session_id=session.record.id,
        source="user",
        detail=operation,
    )
    return json_response({"ok": True, "operation": operation, "fingerprint": fingerprint})


async def _discard_session_media(app: web.Application, session_id: str) -> None:
    """Clear a removed session's attachment and paste directory, off the event loop.

    Unbounded filesystem work: the directory holds every image and file the operator
    ever handed this session. Run inline it stalls the loop that carries every other
    session's PTY output, and the sessions with the most attachments are exactly the
    long-lived ones whose close is already the slowest.
    """
    await asyncio.to_thread(
        shutil.rmtree,
        session_media_directory(app[keys.CONFIG].data_dir, session_id),
        ignore_errors=True,
    )


async def delete_session(request: web.Request) -> web.Response:
    """Stop a session and drop it from the registry.

    Can be slow for a live session: an agent known to sit at an empty prompt is
    sent its exit keys and given time to act on them before the tree is
    force-killed, and anything else is force-killed without a keystroke, because
    exit keys typed into a dialog answer it (`session_end.py`); the run is then
    persisted. The UI no longer waits for any of that: it removes the session on
    sight and settles this request in the background, so the durable
    `session_removed` event is the only remaining record of how long a close
    actually took, whether it was live when asked, and how it was stopped. Keep it:
    without it, a close that quietly starts taking ten seconds is invisible to
    everyone.
    """
    refuse_agent_session_caller(request, operation="killing a session over HTTP")
    manager: SessionManager = request.app[keys.SESSIONS]
    session = manager.resolve(request.match_info["sid"])
    started = time.monotonic()
    was_live = session.record.state not in {"exited", "crashed"}
    decision = await manager.stop(session.record.id) if was_live else None
    stopped = time.monotonic()
    manager.sessions.pop(session.record.id, None)
    attachment_locks = request.app.get(keys.ATTACHMENT_LOCKS, {})
    for key in tuple(attachment_locks):
        if key[1] == session.record.id:
            attachment_locks.pop(key, None)
    await _discard_session_media(request.app, session.record.id)
    recovery: SessionRecoveryStore | None = request.app.get(keys.SESSION_RECOVERY)
    if recovery is not None:
        # Dismissal is the one thing that deletes recovery data. An ordinary end
        # only *closes* the row, because "this session finished" and "I am done
        # looking at this session" are different statements, and only the second
        # one is a reason to throw away what it printed.
        await recovery.discard(session.record.id)
    groups = request.app.get(keys.SESSION_GROUPS)
    if groups is not None:
        await groups.removed(session.record)
    request.app[keys.EVENTS].emit_background(
        "session_removed",
        session_id=session.record.id,
        source="http",
        was_live=was_live,
        exit_code=session.record.exit_code,
        stop_mode=decision.mode if decision is not None else None,
        stop_mode_reason=decision.reason if decision is not None else None,
        stop_ms=round((stopped - started) * 1000),
        total_ms=round((time.monotonic() - started) * 1000),
    )
    return json_response({"ok": True})


async def stand_down_session(request: web.Request) -> web.Response:
    """Terminate a session's process tree while retaining its visible identity."""
    manager: SessionManager = request.app[keys.SESSIONS]
    session = manager.resolve(request.match_info["sid"])
    if session.record.inactive:
        return json_response(session.record.snapshot())
    if session.record.state in {"exited", "crashed"}:
        raise ValueError(ui_message("sessions.9dd9e9eb18"))
    recovery: SessionRecoveryStore | None = request.app.get(keys.SESSION_RECOVERY)
    if recovery is None:
        raise RuntimeError(ui_message("sessions.7edf68a0fa"))
    started = time.monotonic()
    session.record.inactive = True
    session.record.inactive_since = time.time()
    session.record.requested_end_reason = "stood_down"
    session.publish_update()
    # Desired state first. A daemon restart in the stop window finishes this
    # operation instead of re-adopting the resource the operator turned off.
    await recovery.mark_inactive(session)
    await manager.stop(session.record.id, reason="stood_down")
    await recovery.mark_inactive(session)
    await request.app[keys.EVENTS].emit(
        "session_stood_down",
        session_id=session.record.id,
        source="http",
        backend=session.record.backend,
        duration_ms=round((time.monotonic() - started) * 1000),
    )
    return json_response(session.record.snapshot())


async def _install_replacement(
    app: web.Application,
    *,
    old: Session,
    session: Session,
    resumed: bool,
    relation: str,
    discard_media: bool,
) -> None:
    """Swap a proven replacement into the old session's pane and retire the old one.

    One implementation for every in-place replacement - Resume of a retained pane and
    Restart of a live agent - because the order is the contract: the layout is
    written first and only then is the old identity dropped, so a failed layout
    write leaves the old pane (and its Resume button) exactly where it was and
    discards the replacement instead.

    The Project is read here rather than by the caller, because a restart takes
    seconds between its first check and this point and the layout revision it must
    honour is the one current *now*.

    ``discard_media`` is False for a restart: the conversation continues, and the
    pasted images and attachments it was handed are paths that conversation may
    still read back.
    """
    manager: SessionManager = app[keys.SESSIONS]
    try:
        await _write_replacement_layout(app, old=old, session=session)
    except Exception:
        await manager.stop(session.record.id)
        manager.sessions.pop(session.record.id, None)
        raise

    # The layout write is the commit point: the replacement is live and in the pane,
    # so nothing below may raise into a caller that would report the swap as failed.
    manager.sessions.pop(old.record.id, None)
    attachment_locks = app.get(keys.ATTACHMENT_LOCKS, {})
    for key in tuple(attachment_locks):
        if key[1] == old.record.id:
            attachment_locks.pop(key, None)
    groups = app.get(keys.SESSION_GROUPS)
    if groups is not None:
        # Logs and swallows its own failures, so it may sit past the commit point.
        await groups.replaced(old.record.id, session.record.id)
    try:
        await _retire_replaced_session(
            app,
            old=old,
            session=session,
            resumed=resumed,
            relation=relation,
            discard_media=discard_media,
        )
    except Exception:
        log.exception(
            "session_replacement_cleanup_failed replaced=%s session_id=%s relation=%s",
            old.record.id,
            session.record.id,
            relation,
        )


#: Layout writes a replacement retries when another writer moved the revision between
#: its read and its write. Clients write layouts constantly (focus, tab switches) and a
#: restart's layout step lands seconds after its first read, so one lost race is
#: ordinary; three in a row means something is rewriting the layout continuously.
REPLACEMENT_LAYOUT_ATTEMPTS = 3


async def _write_replacement_layout(
    app: web.Application, *, old: Session, session: Session
) -> None:
    """Put ``session`` where ``old`` sits in its Project's layout, re-reading on a race.

    Each attempt reads the layout and its revision afresh, so a client write that
    landed during the seconds a replacement takes to spawn - including one that placed
    the replacement itself (`replace_terminal` withdraws that placement) - is built
    upon rather than refused.
    """
    projects = app[keys.PROJECTS]
    for attempt in range(1, REPLACEMENT_LAYOUT_ATTEMPTS + 1):
        project = projects.projects.get(old.record.project_id)
        if project is None:
            raise ValueError(ui_message("sessions.1ee7ee553c"))
        current_layout = project.layout
        next_layout = (
            replace_terminal(current_layout, old.record.id, session.record.id)
            if old.record.id in layout_terminal_ids(current_layout)
            else attach_terminal(current_layout, session.record.id)
        )
        try:
            await projects.update(
                old.record.project_id,
                layout=next_layout,
                layout_revision=project.layout_revision,
            )
            return
        except LayoutRevisionConflict:
            if attempt == REPLACEMENT_LAYOUT_ATTEMPTS:
                raise
            log.info(
                "session_replacement_layout_raced replaced=%s session_id=%s attempt=%d",
                old.record.id,
                session.record.id,
                attempt,
            )


async def _retire_replaced_session(
    app: web.Application,
    *,
    old: Session,
    session: Session,
    resumed: bool,
    relation: str,
    discard_media: bool,
) -> None:
    """The durable bookkeeping after a committed swap: lineage, recovery, media."""
    source_run_id = old.record.agent_run_id or old.record.id
    child_run_id = session.record.agent_run_id or session.record.id
    if resumed and child_run_id != source_run_id:
        await app[keys.AUTOMATION_STORE].add_lineage(
            source_run_id,
            child_run_id,
            relation,
            {"backend": old.record.backend, "project_id": old.record.project_id},
        )
    recovery: SessionRecoveryStore | None = app.get(keys.SESSION_RECOVERY)
    if recovery is not None:
        await recovery.discard(old.record.id)
    if discard_media:
        await _discard_session_media(app, old.record.id)


async def resume_retained_session(request: web.Request) -> web.Response:
    """Replace an inactive session or ended agent with a proven process in its pane."""
    started = time.monotonic()
    manager: SessionManager = request.app[keys.SESSIONS]
    old = manager.resolve(request.match_info["sid"])
    if old.record.state not in {"exited", "crashed"}:
        raise ValueError(ui_message("sessions.cc8d22feac"))
    if old.record.backend == "shell" and not old.record.inactive:
        raise ValueError(ui_message("sessions.983cad928c"))
    if old.record.project_id not in request.app[keys.PROJECTS].projects:
        raise ValueError(ui_message("sessions.1ee7ee553c"))

    source_run_id = old.record.agent_run_id or old.record.id
    outcome = None
    if old.record.backend == "shell":
        if not old.record.exe:
            raise ValueError(ui_message("sessions.10315d35ce"))
        body: dict[str, Any] = {
            "project_id": old.record.project_id,
            "backend": "shell",
            "name": old.record.name,
            "executable": old.record.exe,
            "argv": list(old.record.args),
            "completion_mode": old.record.completion_mode,
            "env": dict(old.record.spawn_env),
        }
        if old.record.spawn_cwd:
            body["cwd"] = old.record.spawn_cwd
        session = await _spawn_from_body(request.app, body)
        session.record.relaunchable = old.record.relaunchable
        session.publish_update()
    else:
        row = await request.app[keys.HISTORY].history_entry(source_run_id)
        if row is None:
            raise ValueError(ui_message("sessions.c040292d64"))
        try:
            outcome = await resume_run(
                row,
                sessions=manager,
                projects=request.app[keys.PROJECTS],
                target_project_id=old.record.project_id,
                name=old.record.name,
            )
        except ResumeRefused as refusal:
            return json_response(refusal.payload(), refusal.status)
        session = outcome.session

    await _install_replacement(
        request.app,
        old=old,
        session=session,
        resumed=outcome is not None,
        relation="resume",
        discard_media=True,
    )
    event_type = (
        "session_resumed_from_inactive" if old.record.inactive else "session_resumed_from_ended"
    )
    duration_ms = round((time.monotonic() - started) * 1000)
    await request.app[keys.EVENTS].emit(
        event_type,
        session_id=session.record.id,
        source="http",
        replaced=old.record.id,
        backend=session.record.backend,
        agent_run_id=session.record.agent_run_id or session.record.id,
        recovered=bool(old.record.cold),
        duration_ms=duration_ms,
    )
    log.info(
        "retained session resumed session_id=%s replaced=%s backend=%s recovered=%s duration_ms=%d",
        session.record.id,
        old.record.id,
        session.record.backend,
        bool(old.record.cold),
        duration_ms,
    )
    return json_response({"session": session.record.snapshot(), "replaced": old.record.id}, 201)


async def relaunch_session(request: web.Request) -> web.Response:
    """Replay a task-launched shell in place: spawn a fresh copy, retire the old.

    Relaunch-from-record: the replacement re-runs the exact retained
    executable/argv/cwd/env, so no task file is re-read and no trust re-approval is
    needed. All four are replayed from the record because a task step's directory and
    environment are spawn inputs in their own right, not something recoverable from
    the argv. Only sessions the daemon marked relaunchable qualify; agent and plain
    shell sessions are rejected so this never touches their lifecycle.

    A **cold** shell is the one deliberate widening of that rule. The gate exists
    to keep this away from a live lifecycle, and a cold session has none: its
    process died with the daemon that owned it, and re-running its recorded argv
    is the only way back. Cold *agents* stay excluded - replaying an agent's argv
    would start a fresh conversation while re-injecting the old one's
    `--session-id`, where the operator asked to return to the conversation. That
    is Resume's job, and a cold agent already has it.
    """
    manager: SessionManager = request.app[keys.SESSIONS]
    old = manager.resolve(request.match_info["sid"])
    cold_shell = bool(old.record.cold and old.record.backend == "shell")
    # The recovered-agent case first, so it gets its own answer rather than the
    # generic refusal: the operator asked for a way back and there is one.
    if old.record.cold and not cold_shell:
        raise ValueError(ui_message("sessions.2884747508"))
    if not old.record.relaunchable and not cold_shell:
        raise ValueError(ui_message("sessions.2e2509d413"))
    if not old.record.exe:
        raise ValueError(ui_message("sessions.223f9935d8"))
    body = {
        "project_id": old.record.project_id,
        "backend": "shell",
        "name": old.record.name,
        "executable": old.record.exe,
        "argv": list(old.record.args),
        "completion_mode": old.record.completion_mode,
        "env": dict(old.record.spawn_env),
    }
    if old.record.spawn_cwd:
        body["cwd"] = old.record.spawn_cwd
    # Spawn the replacement first: if it raises, the original is left fully intact.
    session = await _spawn_from_body(request.app, body)
    # A cold shell was never a task terminal, so relaunching one must not promote
    # it into one: the flag drives a Relaunch affordance that only makes sense for
    # a step whose argv the daemon vouches for.
    session.record.relaunchable = old.record.relaunchable
    session.publish_update()
    old_id = old.record.id
    if old.record.state not in {"exited", "crashed"}:
        await manager.stop(old_id)
    manager.sessions.pop(old_id, None)
    attachment_locks = request.app.get(keys.ATTACHMENT_LOCKS, {})
    for key in tuple(attachment_locks):
        if key[1] == old_id:
            attachment_locks.pop(key, None)
    await _discard_session_media(request.app, old_id)
    recovery: SessionRecoveryStore | None = request.app.get(keys.SESSION_RECOVERY)
    if recovery is not None:
        # The replacement supersedes it, which is the operator being done with it.
        await recovery.discard(old_id)
    groups = request.app.get(keys.SESSION_GROUPS)
    if groups is not None:
        await groups.replaced(old_id, session.record.id)
    return json_response({"session": session.record.snapshot(), "replaced": old_id}, 201)


# ------------------------------------------------------------ in-place restart


async def _restart_facts(
    app: web.Application, session: Session
) -> tuple[RestartFacts, dict[str, Any] | None]:
    """Everything the restart policy needs that the session record does not carry.

    Each read is cheap and off the loop where it touches the disk or the process
    table: the probe runs every time a session menu opens, so it must never be the
    thing that stalls a terminal.
    """
    record = session.record
    run_id = str(getattr(record, "agent_run_id", "") or "")
    row = await app[keys.HISTORY].history_entry(run_id) if run_id else None
    native_id = str(getattr(record, "native_session_id", "") or "")
    candidates = [
        Path(str(row["transcript_path"])) if row and row.get("transcript_path") else None,
        getattr(session, "transcript_path", None),
    ]

    def readable() -> bool:
        # A store-backed harness has no path and answers from its store either way.
        paths = [path for path in candidates if path is not None] or [None]
        return any(conversation_is_readable(path, str(record.backend), native_id) for path in paths)

    transcript_readable, hosts_daemon = await asyncio.gather(
        asyncio.to_thread(readable),
        asyncio.to_thread(terminal._session_owns_daemon, session),
    )
    queued = 0
    queue_store = app.get(keys.PROMPT_QUEUE_STORE)
    if queue_store is not None:
        queued = int((await queue_store.messages_for_target(str(record.id))).get("pending") or 0)
    open_land = False
    land_queue = app.get(keys.LAND_QUEUE)
    if land_queue is not None:
        open_land = bool(await land_queue.origin_windows([str(record.id)], 0.0))
    last_input = float(getattr(session, "last_input_event_ts", 0.0) or 0.0)
    facts = RestartFacts(
        project_known=str(record.project_id) in app[keys.PROJECTS].projects,
        transcript_readable=transcript_readable,
        hosts_daemon=hosts_daemon,
        queued_messages=queued,
        open_land_request=open_land,
        history_row_known=row is not None,
        input_age_seconds=(time.monotonic() - last_input) if last_input > 0 else None,
    )
    return facts, row


async def _assess(
    app: web.Application, session: Session
) -> tuple[RestartAssessment, dict[str, Any] | None]:
    record = session.record
    # The two refusals that need no reads at all answer without any, which is what
    # keeps the menu of a shell or an ended pane free.
    cheap = assess_restart(session, RestartFacts())
    if cheap.blockers and cheap.blockers[0].code in {"not_agent", "session_ended"}:
        return cheap, None
    facts, row = await _restart_facts(app, session)
    assessment = assess_restart(session, facts)
    log.debug(
        "session_restart_assessed session_id=%s eligible=%s codes=%s",
        record.id,
        assessment.eligible,
        ",".join(item.code for item in assessment.blockers),
    )
    return assessment, row


async def get_restart_eligibility(request: web.Request) -> web.Response:
    """Whether this session can be restarted in place, and what a forced one loses.

    A probe rather than a field on every snapshot: the answer needs the queue, the
    land queue, the transcript, and the daemon's ancestry, and only the menu that
    offers the action needs it - at the moment it opens.
    """
    session = request.app[keys.SESSIONS].resolve(request.match_info["sid"])
    assessment, _row = await _assess(request.app, session)
    return json_response({"session_id": session.record.id, **assessment.payload()})


async def restart_session(request: web.Request) -> web.Response:
    """Restart a live agent into a fresh process on the same conversation, in place.

    Ends the CLI through the shared graceful end, waits for its teardown to finish,
    and resumes the same conversation through the single resume authority into the
    same pane (`session_restart.py`). Operator-only: refused for an agent session's
    own caller identity, and absent from the agent MCP surface.

    A failure after the old process has ended leaves the pane showing that ended
    session, whose ordinary Resume is then the way back - the conversation is on
    disk throughout, so nothing a failed restart does can lose it.
    """
    refuse_agent_session_caller(request, operation="restarting a session over HTTP")
    force = (await _optional_json(request)).get("force") is True
    old = request.app[keys.SESSIONS].resolve(request.match_info["sid"])
    operation_id = secrets.token_hex(6)
    started = time.monotonic()
    assessment, row = await _assess(request.app, old)
    if getattr(old, "restart_in_progress", False):
        # Re-read after the awaits above: a second request can pass the assessment
        # while the first is still gathering, and only this synchronous check-and-set
        # (no await between it and the assignment below) is atomic on the loop.
        assessment = RestartAssessment(
            (
                RestartBlocker(
                    "restart_in_progress", "this session is already being restarted", False
                ),
            )
        )
    if not assessment.permits(force=force):
        log.info(
            "session_restart_refused operation_id=%s session_id=%s backend=%s code=%s "
            "force=%s force_allowed=%s",
            operation_id,
            old.record.id,
            old.record.backend,
            assessment.payload()["code"],
            force,
            assessment.force_allowed,
        )
        payload = assessment.payload()
        return json_response(
            {"error": payload["reason"], "session_id": old.record.id, **payload}, 409
        )
    if row is None:  # `history_unavailable` is an identity refusal, so this cannot pass
        raise RuntimeError(ui_message("sessions.1daba668c7"))
    old.restart_in_progress = True
    try:
        return await _restart_in_place(
            request.app,
            old,
            row,
            overridden=[item.code for item in assessment.blockers],
            operation_id=operation_id,
            started=started,
        )
    finally:
        old.restart_in_progress = False


async def _restart_in_place(
    app: web.Application,
    old: Session,
    row: dict[str, Any],
    *,
    overridden: list[str],
    operation_id: str,
    started: float,
) -> web.Response:
    record = old.record
    run_id = str(record.agent_run_id or record.id)
    log.info(
        "session_restart_started operation_id=%s session_id=%s backend=%s run_id=%s "
        "native_id=%s forced=%s overridden=%s",
        operation_id,
        record.id,
        record.backend,
        run_id,
        record.native_session_id,
        bool(overridden),
        ",".join(overridden) or "-",
    )
    ended = await terminal._end_session_gracefully(app, old, RESTART_END_REASON)
    exited_at = time.monotonic()
    log.info(
        "session_restart_exited operation_id=%s session_id=%s graceful=%s state=%s exit_ms=%d",
        operation_id,
        record.id,
        ended.get("graceful"),
        ended.get("final_state"),
        round((exited_at - started) * 1000),
    )
    try:
        await asyncio.wait_for(old.end_settled.wait(), timeout=END_SETTLE_TIMEOUT_SECONDS)
    except TimeoutError:
        log.warning(
            "session_restart_settle_timeout operation_id=%s session_id=%s waited_s=%.0f",
            operation_id,
            record.id,
            END_SETTLE_TIMEOUT_SECONDS,
        )
        return await _restart_failed(
            app,
            old,
            operation_id=operation_id,
            code="restart_settle_timeout",
            message=(ui_message("sessions.83dd7496f2")),
            status=503,
        )
    settled_at = time.monotonic()
    # Re-read: the teardown may have repaired the transcript path on the row.
    row = await app[keys.HISTORY].history_entry(run_id) or row
    try:
        outcome = await resume_run(
            row,
            sessions=app[keys.SESSIONS],
            projects=app[keys.PROJECTS],
            target_project_id=record.project_id,
            # An auto-named pane keeps following its generated title; a pinned name
            # stays pinned. Passing the name for both would pin every restarted pane.
            name="" if getattr(record, "auto_named", True) else record.name,
            flow=f"restart of session {record.id}",
        )
    except ResumeRefused as refusal:
        return await _restart_failed(
            app,
            old,
            operation_id=operation_id,
            code=refusal.code,
            message=str(refusal),
            status=refusal.status,
            detail=refusal.detail,
        )
    session = outcome.session
    resumed_at = time.monotonic()
    try:
        await _install_replacement(
            app,
            old=old,
            session=session,
            resumed=True,
            relation=RESTART_LINEAGE_RELATION,
            discard_media=False,
        )
    except Exception as exc:
        # Anything escaping the helper was raised before its commit point, so the
        # replacement is already stopped and the old pane is still in the layout: the
        # same outcome as a refused resume, reported the same way.
        unexpected = not isinstance(exc, ValueError)
        if unexpected:
            log.exception(
                "session_restart_replace_crashed operation_id=%s session_id=%s replacement=%s",
                operation_id,
                record.id,
                session.record.id,
            )
        return await _restart_failed(
            app,
            old,
            operation_id=operation_id,
            code="restart_replace_failed",
            message=ui_message("sessions.e53a6d3d16", value1=exc),
            status=500 if unexpected else 409,
        )
    finished = time.monotonic()
    timings = {
        "exit_ms": round((exited_at - started) * 1000),
        "settle_ms": round((settled_at - exited_at) * 1000),
        "resume_ms": round((resumed_at - settled_at) * 1000),
        "layout_ms": round((finished - resumed_at) * 1000),
        "duration_ms": round((finished - started) * 1000),
    }
    await app[keys.EVENTS].emit(
        "session_restarted",
        session_id=session.record.id,
        source="http",
        replaced=record.id,
        backend=session.record.backend,
        agent_run_id=session.record.agent_run_id or session.record.id,
        graceful=bool(ended.get("graceful")),
        forced=bool(overridden),
        overridden=overridden,
        attempts=outcome.attempts,
        **timings,
    )
    log.info(
        "session_restart_completed operation_id=%s session_id=%s replaced=%s backend=%s "
        "graceful=%s attempts=%d exit_ms=%d settle_ms=%d resume_ms=%d layout_ms=%d "
        "duration_ms=%d",
        operation_id,
        session.record.id,
        record.id,
        session.record.backend,
        bool(ended.get("graceful")),
        outcome.attempts,
        timings["exit_ms"],
        timings["settle_ms"],
        timings["resume_ms"],
        timings["layout_ms"],
        timings["duration_ms"],
    )
    return json_response(
        {
            "session": session.record.snapshot(),
            "replaced": record.id,
            "graceful": bool(ended.get("graceful")),
            "overridden": overridden,
            **timings,
        },
        201,
    )


async def _restart_failed(
    app: web.Application,
    old: Session,
    *,
    operation_id: str,
    code: str,
    message: str,
    status: int,
    detail: dict[str, Any] | None = None,
) -> web.Response:
    """Report a restart that ended the old process but could not replace it."""
    log.error(
        "session_restart_failed operation_id=%s session_id=%s backend=%s code=%s detail=%s",
        operation_id,
        old.record.id,
        old.record.backend,
        code,
        message,
    )
    await app[keys.EVENTS].emit(
        "session_restart_failed",
        session_id=old.record.id,
        source="http",
        backend=old.record.backend,
        code=code,
    )
    return json_response(
        {
            "error": message,
            "code": code,
            "stopped": True,
            "session_id": old.record.id,
            **(detail or {}),
        },
        status,
    )


async def _upload_session_attachment(
    request: web.Request,
    *,
    image_only: bool,
) -> web.Response:
    allowed_gestures = (
        {"terminal-image", "clipboard-image"} if image_only else {"terminal-attachment"}
    )
    if request.headers.get("X-Mux-User-Gesture") not in allowed_gestures:
        noun = "image upload" if image_only else "attachment upload"
        raise web.HTTPForbidden(text=f"terminal {noun} requires an explicit user action")
    session = request.app[keys.SESSIONS].resolve(request.match_info["sid"])
    adapter: BackendAdapter = request.app[keys.SESSIONS].adapters[session.record.backend]
    if not is_agent_harness(session.record.backend):
        raise ValueError(ui_message("sessions.587e0704c6"))
    if session.record.state in {"exited", "crashed"}:
        raise ValueError(ui_message("sessions.236bc99e80"))
    project = request.app[keys.PROJECTS].projects.get(session.record.project_id)
    if project is None:
        raise ValueError(ui_message("sessions.1ee7ee553c"))
    workspace = await asyncio.to_thread(
        attachment_workspace_root,
        project.root,
        session.record.spawn_cwd or session.record.cwd,
    )
    if not request.content_type.startswith("multipart/"):
        raise ValueError(ui_message("sessions.84deeee80e"))
    reader = await request.multipart()
    part = await reader.next()
    if not isinstance(part, BodyPartReader) or part.name != "file":
        raise ValueError(ui_message("sessions.94bb1bc481"))
    media_type = str(part.headers.get("Content-Type", "")).split(";", 1)[0].lower()
    data = bytearray()
    max_bytes = MAX_IMAGE_BYTES if image_only else MAX_ATTACHMENT_BYTES
    while chunk := await part.read_chunk(size=64 * 1024):
        data.extend(chunk)
        if len(data) > max_bytes:
            limit = "10 MiB" if image_only else "25 MiB"
            raise ValueError(ui_message("sessions.2808ab6598", value1=limit))
    if await reader.next() is not None:
        raise ValueError(ui_message("sessions.6de66335ae"))
    filename = part.filename or "attachment"
    lock_key = (str(workspace), session.record.id)
    lock = request.app[keys.ATTACHMENT_LOCKS].setdefault(lock_key, asyncio.Lock())
    async with lock:
        stored = await asyncio.to_thread(
            store_session_attachment,
            workspace,
            session.record.id,
            filename,
            media_type,
            data,
            image_only=image_only,
        )
    reference = adapter.media_reference(stored.path) if stored.kind == "image" else str(stored.path)
    await request.app[keys.EVENTS].emit(
        "session_media_uploaded" if image_only else "session_attachment_uploaded",
        session_id=session.record.id,
        attachment_kind=stored.kind,
        media_type=stored.media_type,
        bytes=stored.bytes,
    )
    return json_response(stored.payload(reference), 201)


async def upload_session_attachment(request: web.Request) -> web.Response:
    return await _upload_session_attachment(request, image_only=False)


async def upload_session_media(request: web.Request) -> web.Response:
    """Compatibility endpoint for older image-paste clients."""
    return await _upload_session_attachment(request, image_only=True)


async def promote_session(request: web.Request) -> web.Response:
    session = request.app[keys.SESSIONS].resolve(request.match_info["sid"])
    supplied = request.headers.get("X-Mux-Hook-Secret", "")
    if not secrets.compare_digest(supplied, session.hook_secret):
        raise web.HTTPForbidden(text="invalid hook secret")
    body = await request.json()
    promoted = await request.app[keys.SESSIONS].promote(
        session.record.id,
        str(body["backend"]),
        str(body["native_id"]),
        str(body["cwd"]) if body.get("cwd") else None,
    )
    return json_response(promoted.record.snapshot())


async def demote_session(request: web.Request) -> web.Response:
    session = request.app[keys.SESSIONS].resolve(request.match_info["sid"])
    supplied = request.headers.get("X-Mux-Hook-Secret", "")
    if not secrets.compare_digest(supplied, session.hook_secret):
        raise web.HTTPForbidden(text="invalid hook secret")
    body = await request.json()
    demoted = await request.app[keys.SESSIONS].demote(
        session.record.id, str(body["backend"]), str(body["native_id"])
    )
    return json_response(demoted.record.snapshot())


async def report_session_shim(request: web.Request) -> web.Response:
    """Ingest one lifecycle report from `~/.mux/bin/<harness>` (`agent_launcher`).

    Diagnostics, not identity: nothing here promotes, demotes, or transitions a
    session. The single fact the daemon *acts* on is the child pid, which turns a
    shell prompt under a promoted pane from a guess into a measurement
    (`console_contention.py`). Everything else lands as a durable event so a launch
    incident can be read back from `GET /api/events?session=<id>` instead of from a
    live process walk.

    Same per-session secret as promote/demote, because it comes from the same
    process over the same ingress and needs no second credential.
    """
    session = request.app[keys.SESSIONS].resolve(request.match_info["sid"])
    supplied = request.headers.get("X-Mux-Hook-Secret", "")
    if not secrets.compare_digest(supplied, session.hook_secret):
        raise web.HTTPForbidden(text="invalid hook secret")
    body = await request.json()
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="shim report must be an object")
    await request.app[keys.SESSIONS].record_shim_report(session.record.id, body)
    return json_response({"ok": True})


async def claim_pane_hint(request: web.Request) -> web.Response:
    """Atomically take a session's one-shot pane-placement hint.

    Every browser viewing the Project sees `pane_hint` on the session row and
    races to claim it; the first request wins and acts (opens the split), the
    rest read `{"hint": ""}` and do nothing. Clearing on read is what makes
    "the focused client acts on it once" true with several devices attached -
    the hint is a request, not layout, and layout stays per-device.
    """
    session = request.app[keys.SESSIONS].resolve(request.match_info["sid"])
    hint = str(getattr(session.record, "pane_hint", "") or "")
    if hint:
        session.record.pane_hint = ""
        session.publish_update()
    return json_response({"hint": hint})


ROUTES: tuple[web.RouteDef, ...] = (
    web.get("/api/sessions", list_sessions),
    web.post("/api/sessions", spawn_session),
    web.get("/api/sessions/{sid}", get_session),
    web.patch("/api/sessions/{sid}", patch_session),
    web.post("/api/sessions/{sid}/read", mark_session_read),
    web.post("/api/sessions/{sid}/title/regenerate", regenerate_session_title),
    web.post("/api/sessions/{sid}/standing-activity/clear", clear_session_standing_activity),
    web.get("/api/sessions/{sid}/approvals", get_session_approvals),
    web.put("/api/sessions/{sid}/approvals", put_session_approvals),
    web.post("/api/sessions/{sid}/approvals/approve-once", approve_pending_request),
    web.delete("/api/sessions/{sid}", delete_session),
    web.post("/api/sessions/{sid}/stand-down", stand_down_session),
    web.post("/api/sessions/{sid}/resume", resume_retained_session),
    web.post("/api/sessions/{sid}/relaunch", relaunch_session),
    web.get("/api/sessions/{sid}/restart", get_restart_eligibility),
    web.post("/api/sessions/{sid}/restart", restart_session),
    web.post("/api/sessions/{sid}/attachments", upload_session_attachment),
    web.post("/api/sessions/{sid}/media", upload_session_media),
    web.post("/api/sessions/{sid}/promote", promote_session),
    web.post("/api/sessions/{sid}/demote", demote_session),
    web.post("/api/sessions/{sid}/shim-report", report_session_shim),
    web.post("/api/sessions/{sid}/pane-hint/claim", claim_pane_hint),
)
