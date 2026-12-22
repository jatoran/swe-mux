from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping, MutableMapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .harness import (
    HARNESSES,
    Backend,
    harness_for_command,
    harness_screen_env,
    is_agent_harness,
    is_backend,
    model_launch_args,
    model_refusal,
    resolve_launch_model,
    strip_model_args,
)
from .search_path import own_bundle_internals, with_normalized_search_path
from .ui_messages import ui_message

log = logging.getLogger(__name__)

# A spawn may direct a session at a subdirectory of its project (a task that runs
# in ./frontend), never outside it, and may carry a bounded environment.
MAX_SPAWN_ENV = 64


@dataclass(frozen=True, slots=True)
class SpawnWatchGroup:
    """One named batch in the requesting run, with its final size known up front."""

    name: str
    size: int

    @classmethod
    def parse(cls, value: Any) -> SpawnWatchGroup:
        if not isinstance(value, dict) or set(value) != {"name", "size"}:
            raise ValueError("watch_group requires exactly name and size")
        name, size = value["name"], value["size"]
        if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9._-]{1,64}", name):
            raise ValueError("watch_group.name must use 1-64 letters, digits, dots, _ or -")
        if type(size) is not int or not 1 <= size <= 32:
            raise ValueError("watch_group.size must be an integer from 1 to 32")
        return cls(name, size)

    def encode(self) -> str:
        """Observation request fields are strings, including on disk."""
        return json.dumps({"name": self.name, "size": self.size})


# Environment markers a live Claude Code process stamps on its children to
# identify them as nested/child sessions. When swe-mux itself is (re)launched
# from inside an agent session — the designed redeploy workflow — these leak
# down to every terminal, and a `claude` started there then reports
# "Transcript saving is off — inherited CLAUDE_CODE_CHILD_SESSION marker",
# which also breaks swe-mux's transcript-based observation. Only per-process
# identity/lifecycle markers are scrubbed; deliberate user configuration
# (feature flags, ANTHROPIC_* credentials) passes through untouched.
#
# `CLAUDE_JOB_DIR` is the worst of them because the CLI treats its mere presence
# as proof that the process *is* that background job, with no check of its own
# session kind: `jobStateNameSync` reads `<job dir>/state.json`, adopts its
# `name`, and watches the file for changes (its sibling bg-only hook is guarded,
# this one is not). Every pane the daemon spawns then shows one dead agent's
# title — in every Project, not just this one — a `/rename` in any pane renames
# them all and stamps a `custom-title` into each transcript, the per-session
# `$CLAUDE_JOB_DIR/tmp` scratch dir is shared instead of private, and live
# sessions write exit-cause files into a finished job's directory. Upstream:
# anthropics/claude-code#86531 (confirmed on 2.1.233), #59848, #82199.
CLAUDE_SESSION_MARKERS = frozenset(
    {
        "CLAUDECODE",
        "CLAUDE_CODE_CHILD_SESSION",
        "CLAUDE_CODE_ENTRYPOINT",
        "CLAUDE_CODE_SESSION_ID",
        "CLAUDE_CODE_SSE_PORT",
        "CLAUDE_CODE_EXECPATH",
        "CLAUDE_JOB_DIR",
        "CLAUDE_PID",
        "CLAUDE_EFFORT",
    }
)

# swe-mux's own per-session identity: every key `SessionManager` writes into one
# session's environment (`session.py`, the spawn's `env_extra`). Each session gets
# its own values, so an inherited copy names only the session the process was
# (re)launched from - the designed redeploy flow - and is false for anything else.
# A daemon that kept it passed that one session's id, hook URL and hook secret to
# every process it started outside a session (measured 2026-12-06: the frozen app,
# redeployed from a session, carried that session's id in all four of its
# processes), and the attribution of a detached server by its inherited id
# (`processes.py`) would then name a session that never started it.
# Configuration such as `MUX_DATA_DIR`, `MUX_SECRET_STORE` or `MUX_SHIM_DIR` is
# not identity and passes through. `tests/test_spawn_contract.py` holds this set
# to the keys `session.py` actually writes.
MUX_SESSION_IDENTITY_ENV = frozenset(
    {
        "MUX_SESSION_ID",
        "MUX_HOOK_URL",
        "MUX_PROMOTE_URL",
        "MUX_DEMOTE_URL",
        "MUX_SHIM_URL",
        "MUX_HOOK_SECRET",
        "MUX_RUNTIME_URL",
        "MUX_MCP_URL",
        "MUX_MCP_TOKEN",
        "MUX_SURFACES",
        "MUX_HOOK_SPOOL",
    }
)


def infer_agent_executable_backend(
    executable: str | None, arguments: Sequence[str] | None
) -> Backend | None:
    """Identify a direct agent root from its retained executable contract.

    Answered from the registry (`harness_for_command`) rather than from a hardcoded
    pair of vendors. The hardcoded form recognized only Claude and Codex and returned
    ``None`` for everything else, which is a silent answer: the history repair that
    detects a row whose claimed backend disagrees with the executable actually
    launched simply never fired for omp, pi, or opencode.
    """
    name = harness_for_command(executable or "", arguments or ())
    return name if is_backend(name) else None


def scrub_session_markers(environment: Mapping[str, str]) -> dict[str, str]:
    """Drop the launching session's identity so a child gets a clean lineage.

    Both halves: the parent Claude's markers (`CLAUDE_SESSION_MARKERS`) and
    swe-mux's own per-session keys (`MUX_SESSION_IDENTITY_ENV`). A session's spawn
    then writes its own identity over this base, and a process started outside any
    session carries none.
    """
    return {
        key: value
        for key, value in environment.items()
        if key.upper() not in CLAUDE_SESSION_MARKERS
        and key.upper() not in MUX_SESSION_IDENTITY_ENV
    }


def shed_inherited_session_identity(environment: MutableMapping[str, str]) -> list[str]:
    """Remove an inherited session identity from ``environment`` in place.

    For the daemon's own `os.environ` at startup: the daemon is never a session, so
    nothing it starts may inherit one. Returns the keys removed, for the log.
    """
    removed = [
        key
        for key in list(environment)
        if key.upper() in CLAUDE_SESSION_MARKERS or key.upper() in MUX_SESSION_IDENTITY_ENV
    ]
    for key in removed:
        environment.pop(key, None)
    return removed


# The terminal on the far side of swe-mux's retained-byte WebSocket is always the
# browser's xterm.js client, never whatever launched the daemon. A frozen,
# tray-launched daemon inherits no terminal-emulator capability variables at all
# (so a spawned CLI sees neither TERM nor COLORTERM), while a daemon relaunched
# from inside a rich terminal inherits the *wrong* ones (that emulator's markers,
# describing a terminal the client is not). Either way, colour-capability
# detection in the spawned CLI (Claude Code, Codex, and every chalk/supports-color
# program) is left without a signal and prints monochrome — the whole pane renders
# in the terminal's default foreground. Describing the real terminal is therefore a
# property of the PTY, not of any one harness, so SessionManager applies it to
# every session and a newly added harness cannot silently regress to no-colour.
TERMINAL_CAPABILITY_ENV: Mapping[str, str] = {
    "TERM": "xterm-256color",
    "COLORTERM": "truecolor",
    "TERM_PROGRAM": "swe-mux",
    # Owned-but-empty rather than absent: a value we set shadows any inherited one,
    # and no CLI should key behaviour off a version/feature string swe-mux does not
    # advertise.
    "TERM_PROGRAM_VERSION": "",
    "TERM_FEATURES": "",
}

# Rich-emulator and terminal-multiplexer markers a frozen daemon may have inherited
# from whatever launched it. They describe the daemon's parent, not the xterm.js
# client, so a CLI must never conclude it is running under Windows Terminal, Kitty,
# Ghostty, WezTerm, iTerm2, VS Code, Alacritty, tmux, screen, Zellij, or CMUX.
# Empty values deliberately shadow any inherited marker.
TERMINAL_MARKER_SHADOWS: Mapping[str, str] = {
    "WT_SESSION": "",
    "KITTY_WINDOW_ID": "",
    "GHOSTTY_RESOURCES_DIR": "",
    "WEZTERM_PANE": "",
    "ITERM_SESSION_ID": "",
    "VSCODE_PID": "",
    "ALACRITTY_WINDOW_ID": "",
    "TMUX": "",
    "TMUX_PANE": "",
    "STY": "",
    "ZELLIJ": "",
    "ZELLIJ_PANE_ID": "",
    "ZELLIJ_SESSION_NAME": "",
    "CMUX_WORKSPACE_ID": "",
    "CMUX_SURFACE_ID": "",
    "CMUX_REMOTE_TRANSPORT": "",
}


def terminal_env() -> dict[str, str]:
    """Harness-agnostic environment describing swe-mux's xterm.js PTY.

    Every session is spawned with this so a CLI's colour detection sees a 24-bit
    xterm regardless of how (or from where) the daemon itself was launched. It is
    the lowest-precedence layer of a session's environment: an adapter's own spawn
    env, a user's shell profile, and a task's env all override it. Adapters add
    only their own namespaced tuning (e.g. OMP's ``PI_*`` variables) on top.
    """
    return {**TERMINAL_CAPABILITY_ENV, **TERMINAL_MARKER_SHADOWS}


# Colour capability alone is a signal a CLI may still ignore. Colour detection in
# the Node ecosystem (Claude Code via chalk/supports-color) gates on the stream
# being a TTY first — ``if (!isTTY && FORCE_COLOR === undefined) return 0`` — and
# swe-mux launches agents through a shim -> windowed frozen ``swe-mux.exe`` ->
# ``cmd.exe`` -> node chain that hides the ConPTY's TTY-ness from that check, so
# TERM/COLORTERM never get consulted and the pane renders monochrome. Rust CLIs
# (Codex, OMP) key off COLORTERM regardless and are unaffected, but the fix has to
# hold for every agent harness, present and future. FORCE_COLOR (Node) and
# CLICOLOR_FORCE (the BSD/Rust/Go convention) together force colour independent of
# TTY detection. This is scoped to agent harnesses on purpose: they are
# always-interactive TUIs that own the terminal, whereas a plain shell must keep
# honouring pipe semantics (a forced flag would leak ANSI into ``cmd > file``).
AGENT_FORCE_COLOR_ENV: Mapping[str, str] = {
    "FORCE_COLOR": "3",
    "CLICOLOR_FORCE": "1",
}

# Every key any harness pins its renderer with (`HarnessDescriptor.screen_env`),
# upper-cased because Windows environment names are case-insensitive. Session policy
# in the same sense as the forced-colour pair, so `base_session_env` drops an
# inherited copy: a daemon redeployed from inside a session inherits that session's
# value, which would otherwise decide the renderer of every session it starts.
SCREEN_ENV_KEYS: frozenset[str] = frozenset(
    key.upper() for harness in HARNESSES.values() for key, _value in harness.screen_env
)


def session_terminal_env(backend: str) -> dict[str, str]:
    """The terminal environment a session of ``backend`` is spawned with.

    Every session gets :func:`terminal_env`; agent harnesses additionally get
    :data:`AGENT_FORCE_COLOR_ENV` because their launch chain can hide the PTY from
    a CLI's colour detection, and the environment that pins their renderer to the
    screen their descriptor declares (`harness.harness_screen_env`). This is the
    lowest-precedence layer of a session's environment — adapter, shell-profile, and
    task env all override it, which is how a launch profile opts a harness out of
    the pinned renderer.
    """
    env = terminal_env()
    if is_agent_harness(backend):
        env.update(AGENT_FORCE_COLOR_ENV)
        env.update(harness_screen_env(backend))
    return env


def base_session_env(environment: Mapping[str, str], backend: str) -> dict[str, str]:
    """The scrubbed daemon environment a session of ``backend`` inherits.

    Always drops the launching session's identity (:func:`scrub_session_markers`),
    inherited forced-colour flags, and inherited renderer pins (:data:`SCREEN_ENV_KEYS`).
    The latter two are session policy rather than ambient user configuration: agent
    panes add the known values back through :func:`session_terminal_env`, shells must
    keep pipe output free of forced ANSI, and a CLI typed into a shell gets its
    renderer pin from the agent shim (`agent_launcher.child_environment`).
    Agent harnesses additionally drop ``NO_COLOR``: those panes force colour
    (:func:`session_terminal_env`), so an ambient ``NO_COLOR`` — inherited when the
    daemon was (re)launched from inside an agent session, the designed redeploy
    flow — only contradicts the force. Node then warns (``NO_COLOR ignored due to
    FORCE_COLOR``) and a ``NO_COLOR``-first CLI (Codex strips colour while keeping
    bold/dim) refuses colour outright despite ``CLICOLOR_FORCE``. A ``NO_COLOR``
    override that a session's terminal env cannot add is instead removed here.
    A deliberate per-session opt-out still works through shell-profile or task env,
    which override this base. Shells keep an inherited ``NO_COLOR`` (no-color.org).

    PATH is normalized (:mod:`search_path`): duplicates dropped, first occurrence
    kept, and the frozen bundle's own `_internal` entries removed. That is what stops a
    redeploy run from inside a session from handing its successor one more copy of the
    session's PATH layer every time.
    """
    base = {
        key: value
        for key, value in scrub_session_markers(environment).items()
        if key.upper() not in {"FORCE_COLOR", "CLICOLOR_FORCE"}
        and key.upper() not in SCREEN_ENV_KEYS
    }
    if is_agent_harness(backend):
        base = {key: value for key, value in base.items() if key.upper() != "NO_COLOR"}
    base, _report = with_normalized_search_path(base, exclude_under=own_bundle_internals())
    return base


WORKTREE_CWD_REFUSAL = "cwd must stay inside the Project root, or be a git worktree of it"


def resolve_listed_cwd(value: str, allowed: Mapping[str, str]) -> str:
    """Resolve a spawn cwd against an explicit allow-list of absolute directories.

    The escape hatch from :func:`resolve_contained_cwd`, and deliberately the *only*
    one: a parallel agent worktree is the same repository on another branch, so a
    session belongs there, but it lives outside the Project root and containment
    rejects it. ``allowed`` is keyed by casefolded resolved path and is expected to
    come from ``git worktree list`` — git itself is the authority on which paths are
    worktrees of a given repo, so this cannot be talked into an arbitrary directory
    the way accepting any absolute path could.

    Relative values are refused outright here: they are only meaningful against a
    root, and this path has none.
    """
    target = Path(value)
    if not target.is_absolute():
        raise ValueError(WORKTREE_CWD_REFUSAL)
    match = allowed.get(str(target.resolve(strict=False)).casefold())
    if not match:
        raise ValueError(WORKTREE_CWD_REFUSAL)
    return str(Path(match).resolve(strict=False))


def resolve_contained_cwd(value: str, root: Path) -> str:
    """Resolve a spawn/action cwd, refusing anything outside the project root.

    The containment check for both entry points: a Project Action step's declared cwd
    and a spawn request's ``cwd`` field. Relative values resolve against the root, and
    symlinks are collapsed before the comparison so a link inside the project cannot
    point a session at an arbitrary directory.

    Spawns may fall back to :func:`resolve_listed_cwd` when this refuses. Project
    Actions deliberately may not: an action is repo-authored script content, so its
    reach stays bounded by the Project root.
    """
    target = Path(value) if value else root
    if not target.is_absolute():
        target = root / target
    target = target.resolve(strict=False)
    try:
        target.relative_to(root.resolve(strict=False))
    except ValueError as exc:
        raise ValueError(ui_message("spawn_contract.c20d54d7ce")) from exc
    return str(target)


def parse_spawn_env(value: Any) -> dict[str, str]:
    """Validate an environment mapping supplied with a spawn or action step."""
    if value is None:
        return {}
    if not isinstance(value, dict) or len(value) > MAX_SPAWN_ENV:
        raise ValueError(ui_message("spawn_contract.8b5b846eee", value1=MAX_SPAWN_ENV))
    result: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not key or "=" in key or "\0" in key:
            raise ValueError(ui_message("spawn_contract.d3efe8bbe9"))
        if not isinstance(item, (str, int, float, bool)):
            raise ValueError(ui_message("spawn_contract.948f6235ed"))
        text = str(item)
        if "\0" in text:
            raise ValueError(ui_message("spawn_contract.c84845d7d6"))
        result[key] = text
    return result


# A model name is a short token beside a flag, not a body of text. The ceiling is
# generous enough for a dated snapshot with a context suffix and small enough that
# nothing can smuggle a command line through it.
MAX_SPAWN_MODEL_CHARS = 100


def resolve_spawn_model(backend: str, model: str) -> str:
    """The value `backend`'s CLI is given for `model`, or raise.

    The single place both entry points ask the question, so the assistant's card
    and the spawn handler cannot disagree about whether a model is usable. Raising
    the contract's field-keyed `ValueError` keeps the refusal shaped like every
    other one here: the HTTP layer renders it as a 400 and the assistant lifts the
    sentence out for the operator.
    """
    text = str(model or "").strip()
    if not text:
        raise ValueError({"model": "must be a non-empty string"})
    if not is_agent_harness(backend):
        raise ValueError({"model": "a model can only be chosen for an agent session"})
    refusal = model_refusal(backend, text)
    if refusal is not None:
        raise ValueError({"model": refusal})
    resolved = resolve_launch_model(backend, text)
    # Unreachable while `model_refusal` and `resolve_launch_model` read the same
    # declaration, and asserted rather than assumed because the alternative is
    # spawning with a bare flag and no value.
    if not resolved:
        raise ValueError({"model": f"could not resolve the model {text!r}"})
    return resolved


def field_refusal(exc: ValueError, field: str) -> str:
    """The sentence a field-keyed contract `ValueError` carries for `field`.

    Every refusal here is raised as `{"field": "why"}` so the HTTP layer can render
    it as a 400 against the right input. A caller that is an agent rather than a
    form wants the sentence, not the mapping, and this is the one place that knows
    how to get one out of the other.
    """
    detail = exc.args[0] if exc.args else str(exc)
    if isinstance(detail, dict):
        return str(detail.get(field, detail))
    return str(detail)


async def requested_spawn_model(backend: str, model: str) -> str:
    """`model` resolved for `backend`, `""` when none was asked for, or raise.

    The entry point for callers that are not a person: an agent naming a model has
    no card to read a refusal off and no pane to watch die, so the refusal has to
    carry what would have worked. Where the harness can list its own models
    (`model_catalog.py`) the message names the closest ones it actually has, which
    turns "that name is wrong" into a next call rather than a guess.

    The catalogue is consulted **only to explain a refusal**, never to produce
    one. A model absent from a CLI's list still spawns, because every such list
    lags the vendor that fills it.
    """
    text = str(model or "").strip()
    if not text:
        return ""
    if not str(backend or "").strip():
        raise ValueError(
            {
                "model": (
                    "name the harness as well (backend): whether a model can be "
                    "chosen, and which names are accepted, is a property of the CLI"
                )
            }
        )
    try:
        return resolve_spawn_model(backend, text)
    except ValueError as exc:
        message = field_refusal(exc, "model")
        raise ValueError({"model": await _with_suggestions(backend, text, message)}) from exc


async def _with_suggestions(backend: str, model: str, message: str) -> str:
    """`message` plus the catalogue entries a refused `model` was reaching for."""
    # Imported here rather than at module scope: this module is the spawn
    # vocabulary and is imported on every spawn, while the catalogue runs
    # subprocesses and is wanted only when something has already gone wrong.
    from .model_catalog import catalog_for, suggest

    try:
        result = await catalog_for(backend)
    except Exception:  # noqa: BLE001 - a better error message may never become the error
        log.warning("spawn_model_suggestions_unavailable backend=%s", backend)
        return message
    hits = suggest(backend, model, result.models)
    if not hits:
        return message
    return f"{message}. This machine has: {', '.join(hits)}"


def apply_spawn_model(backend: str, args: Sequence[str], resolved_model: str) -> list[str]:
    """`args` with the request's model in place of any the earlier slots set.

    Replacement rather than concatenation: a launch profile setting `--model` is a
    supported and documented thing to do, so a request naming its own model has to
    win outright instead of leaving the CLI to pick between two flags.
    """
    return [
        *strip_model_args(backend, args),
        *model_launch_args(backend, resolved_model),
    ]


@dataclass(frozen=True, slots=True)
class SpawnRequest:
    project_id: str
    backend: str | None = None
    profile_id: str | None = None
    executable: str | None = None
    argv: tuple[str, ...] = field(default_factory=tuple)
    name: str | None = None
    completion_mode: str = "interactive"
    # Both are project-relative capabilities: ``cwd`` is containment-checked
    # against the owning project's root by the spawn handler, which is the only
    # place that knows it.
    cwd: str | None = None
    env: Mapping[str, str] = field(default_factory=dict)
    # A new agent session's seed prompt as text, with no argv length ceiling:
    # the spawn handler turns it into an argv prompt directly, or stages an
    # over-bound body into the workspace with a short reader prompt
    # (`prompt_queue.stage_seed_argv`). The agent RUNS this prompt — it is
    # submitted by construction, not staged. Agent backends only.
    seed_text: str | None = None
    # Text left waiting in the new agent's composer, unsent: the spawn handler
    # waits for the session to become ready and writes a bracketed paste with
    # no carriage return, so the operator reviews and presses Enter themselves.
    # Mutually exclusive with ``seed_text``. Agent backends only.
    stage_text: str | None = None
    # The model this session's CLI should run, as the operator named it. The spawn
    # handler maps it to the harness's own argv (`resolve_spawn_model`) once the
    # backend is resolved, because whether a model can be chosen at all - and which
    # names are accepted - is a per-harness declaration. Agent backends only.
    model: str | None = None

    @classmethod
    def parse(cls, body: dict[str, Any]) -> SpawnRequest:
        known = {
            "backend",
            "profile_id",
            "executable",
            "exe",
            "argv",
            "exe_args",
            "project_id",
            "project",
            "name",
            "completion_mode",
            "cwd",
            "env",
            "seed_text",
            "stage_text",
            "model",
        }
        unknown = set(body) - known
        if unknown:
            raise ValueError({key: "unknown spawn field" for key in sorted(unknown)})
        backend = str(body["backend"]) if body.get("backend") else None
        profile = str(body["profile_id"]) if body.get("profile_id") else None
        executable = body.get("executable", body.get("exe"))
        raw_argv = body.get("argv", body.get("exe_args", []))
        if not isinstance(raw_argv, list) or not all(isinstance(item, str) for item in raw_argv):
            raise ValueError({"argv": "must be an array of strings"})
        if backend and backend != "shell" and not is_agent_harness(backend):
            raise ValueError({"backend": "must be shell or a registered agent"})
        if profile and executable:
            raise ValueError({"executable": "cannot be combined with profile_id"})
        if executable is not None and not str(executable).strip():
            raise ValueError({"executable": "cannot be empty"})
        project_id = str(body.get("project_id") or body.get("project") or "").strip()
        if not project_id:
            raise ValueError({"project_id": "is required"})
        completion_mode = str(body.get("completion_mode") or "interactive")
        if completion_mode not in {"interactive", "one_shot"}:
            raise ValueError({"completion_mode": "must be interactive or one_shot"})
        raw_cwd = body.get("cwd")
        if raw_cwd is not None and (not isinstance(raw_cwd, str) or not raw_cwd.strip()):
            raise ValueError({"cwd": "must be a non-empty string"})
        try:
            environment = parse_spawn_env(body.get("env"))
        except ValueError as exc:
            raise ValueError({"env": str(exc)}) from exc
        raw_seed = body.get("seed_text")
        if raw_seed is not None:
            if not isinstance(raw_seed, str) or not raw_seed.strip():
                raise ValueError({"seed_text": "must be a non-empty string"})
            if len(raw_seed) > 500_000:
                raise ValueError({"seed_text": "must contain at most 500000 characters"})
        raw_stage = body.get("stage_text")
        if raw_stage is not None:
            if not isinstance(raw_stage, str) or not raw_stage.strip():
                raise ValueError({"stage_text": "must be a non-empty string"})
            if len(raw_stage) > 500_000:
                raise ValueError({"stage_text": "must contain at most 500000 characters"})
        raw_model = body.get("model")
        if raw_model is not None:
            if not isinstance(raw_model, str) or not raw_model.strip():
                raise ValueError({"model": "must be a non-empty string"})
            if len(raw_model) > MAX_SPAWN_MODEL_CHARS:
                raise ValueError(
                    {"model": f"must contain at most {MAX_SPAWN_MODEL_CHARS} characters"}
                )
            # Only an explicit `shell` is refused here. Every other case needs the
            # resolved backend, which lives one layer up with the Project defaults,
            # and refusing on a guess would be worse than refusing late.
            if backend == "shell":
                raise ValueError({"model": "a model can only be chosen for an agent session"})
        if raw_seed is not None and raw_stage is not None:
            # One submits, the other deliberately does not; carrying both would
            # make the session run one prompt with another parked on top of it.
            raise ValueError(
                {"stage_text": "cannot be combined with seed_text: one runs, one stages"}
            )
        return cls(
            project_id=project_id,
            backend=backend,
            profile_id=profile,
            executable=str(executable) if executable else None,
            argv=tuple(raw_argv),
            name=str(body["name"]) if body.get("name") else None,
            completion_mode=completion_mode,
            cwd=raw_cwd.strip() if isinstance(raw_cwd, str) else None,
            env=environment,
            seed_text=raw_seed,
            stage_text=raw_stage,
            model=raw_model.strip() if isinstance(raw_model, str) else None,
        )
