"""The Antigravity CLI (`agy`) adapter.

Everything mux attaches to an agy pane travels in one per-session directory, passed
as `--add-dir`, because that is the one route agy offers that is scoped to a single
process and writes nothing into the user's checkout or global configuration.
Measured 2026-11-20 against agy 1.5.13:

- agy reads `<added dir>/.agents/hooks.json` and runs its commands even though the
  directory is not a trusted workspace, so the lifecycle hooks ride there.
- It connects the MCP servers in `<added dir>/.agents/mcp_config.json` on the first
  prompt. It does **not** expand `${VAR}` in that file (the bearer header arrived
  literally as `Bearer ${MUX_PROBE_TOKEN}`), so the per-session token is written
  into the file itself, owner-only, as the omp extension does.
- It loads skills from `<added dir>/.agents/skills/` (`/skills` lists them), so the
  swe-mux skill is delivered per session rather than into the project tree.

The cost, stated rather than hidden: an added directory is a workspace, so the model
is told about it (it is listed first in `workspacePaths`). It holds only `.agents/`;
the hook credentials sit one level above it, outside anything the model is pointed
at. The alternative - a plugin under `~/.gemini/config/plugins/` - would be global
and would load into the Antigravity desktop app as well.

The other half of the integration is in-band: `session_env` turns on agy's OSC 7501
run-state reports (`terminal_status.py`), which are the only report agy makes of a
permission dialog.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from .. import agy_fork, agy_records
from ..agy_hooks import INSTALLED_EVENTS
from ..bundle_swap import hook_delivery_executable
from ..harness import descriptor
from ..transcript_fork import ForkOutcome
from .base import BackendAdapter, SpawnOptions, SpawnSpec
from .claude import _UNQUOTED_SAFE, _shell_agnostic_executable_path

log = logging.getLogger(__name__)

#: Seconds agy gives one hook command. The command answers the CLI before it posts,
#: so this bounds only how long a slow daemon can hold the turn, not correctness.
HOOK_TIMEOUT_SECONDS = 15

#: Context windows agy reports for its own models, by id prefix. Measured
#: 2026-11-20 from the `context_window.context_window_size` agy hands its title
#: command for each model in `agy models` (no request sent): every `gemini-` model,
#: including the orchestrators, 1,048,576; `claude-opus-5-5` and `claude-sonnet-5-5`
#: 1,000,000; `gpt-oss-120b` 131,072. Matched by prefix so an effort suffix
#: (`-high`) is the same model.
_CONTEXT_WINDOWS: tuple[tuple[str, int], ...] = (
    ("gemini-", 1_048_576),
    ("claude-", 1_000_000),
    ("gpt-oss-", 131_072),
)

_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")

#: The per-session directory's name under the data dir.
SESSIONS_DIRNAME = "agy-sessions"
#: The workspace inside it that agy is pointed at.
WORKSPACE_DIRNAME = "workspace"


def _hook_token(value: str) -> str:
    """One hook-command token, unquoted wherever every shell agy might use agrees.

    agy hands the command line to `cmd /c` on Windows exactly as written, and its
    status-line runner was measured escaping double quotes into `\\"` before doing
    so, which no shell reads back. A path is therefore made safe to leave bare - 8.3
    short form for a space, forward slashes - by the same routine the Claude hook
    command uses, and only a token that still cannot be bare is double-quoted, which
    `cmd` reads and the log names.
    """
    candidate = _shell_agnostic_executable_path(value)
    if _UNQUOTED_SAFE.match(candidate):
        return candidate
    log.warning("agy hook command token cannot be left unquoted: %s", candidate)
    return f'"{candidate}"'


def hook_command(event: str, executable: str, identity: Path | None) -> str:
    tokens = [_hook_token(executable), "-m", "swe_mux.hook_client", f"agy.{event}"]
    if identity is not None:
        tokens.extend(["--identity", _hook_token(str(identity))])
    return " ".join(tokens)


def hooks_document(executable: str, identity: Path | None) -> dict[str, Any]:
    """The `hooks.json` agy reads: one named group, the events mux posts."""

    def handler(event: str) -> dict[str, Any]:
        return {
            "type": "command",
            "command": hook_command(event, executable, identity),
            "timeout": HOOK_TIMEOUT_SECONDS,
        }

    group: dict[str, Any] = {}
    for event in INSTALLED_EVENTS:
        if event in {"PreToolUse", "PostToolUse"}:
            # Tool events take matcher groups; the others a flat handler list.
            group[event] = [{"matcher": "*", "hooks": [handler(event)]}]
        else:
            group[event] = [handler(event)]
    return {"swe-mux": group}


def _write_private(path: Path, payload: Mapping[str, Any]) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    temporary.replace(path)
    try:
        path.chmod(0o600)
    except OSError:
        pass


def materialize_session_workspace(
    directory: Path,
    *,
    hook_executable: str,
    identity: Path | None,
    mcp_url: str | None,
    mcp_token: str | None,
    skill: bool,
) -> Path:
    """Write one pane's added workspace under ``directory`` and return it.

    Shared by the adapter and by the shell shim (`agent_launcher._agy`), because a
    CLI typed into a swe-mux shell has no adapter to do it and must still be
    observed exactly as a launched one is. ``identity`` None writes hook commands
    that read their credentials from the environment, which is the shim's case: the
    shell's own `MUX_HOOK_*` reach agy and its hooks by inheritance. Rewritten whole
    every time, so no file can hold a superseded token.
    """
    workspace = directory / WORKSPACE_DIRNAME
    agents = workspace / ".agents"
    agents.mkdir(parents=True, exist_ok=True)
    _write_private(agents / "hooks.json", hooks_document(hook_executable, identity))
    mcp_config = agents / "mcp_config.json"
    if mcp_url and mcp_token:
        _write_private(
            mcp_config,
            {
                "mcpServers": {
                    "mux": {
                        "serverUrl": mcp_url,
                        "headers": {"Authorization": f"Bearer {mcp_token}"},
                    }
                }
            },
        )
    elif mcp_config.exists():
        retired = directory / ".trash"
        retired.mkdir(exist_ok=True)
        mcp_config.replace(retired / mcp_config.name)
    if skill:
        from ..skill_install import materialize_project_skill

        materialize_project_skill(workspace)
    return workspace


def retire_session_directory(sessions_root: Path, session_id: str) -> Path | None:
    """Move one pane's directory, credentials and token included, to `.trash`."""
    source = sessions_root / session_id
    if not source.exists():
        return None
    trash = sessions_root.parent / ".trash" / SESSIONS_DIRNAME
    trash.mkdir(parents=True, exist_ok=True)
    destination = trash / session_id
    suffix = 1
    while destination.exists():
        destination = trash / f"{session_id}-{suffix}"
        suffix += 1
    shutil.move(str(source), str(destination))
    return destination


def _file_uri_path(value: str) -> str:
    """A `file:` URI as the path it names; any other string unchanged.

    A drive-letter path is spelled the Windows way whatever host reads it
    (`file:///C:/x/y` is `C:\\x\\y`), because that is the only host it can name and
    the spelling the CLI's own hook payloads use for the same directory.
    """
    if not value.startswith("file:"):
        return value
    path = unquote(urlsplit(value).path)
    if re.match(r"^/[A-Za-z]:", path):
        return path[1:].replace("/", "\\")
    return path


def summary_workspaces(data_home: Path, conversation_id: str) -> list[str] | None:
    """The workspaces agy recorded for one conversation, or None when it has no row.

    Read from agy's own `conversation_summaries.db` (read-only), because a
    transcript names no directory. A conversation whose `parent_conversation_id` is
    set is a subagent's, which is not a conversation of its own for History, and
    answers an empty list.
    """
    store = data_home / "conversation_summaries.db"
    if not store.is_file():
        return None
    try:
        connection = sqlite3.connect(f"file:{store.as_posix()}?mode=ro", uri=True, timeout=1.0)
    except sqlite3.Error:
        return None
    try:
        row = connection.execute(
            "SELECT workspace_uris, parent_conversation_id FROM conversation_summaries"
            " WHERE conversation_id = ?",
            (conversation_id,),
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        connection.close()
    if row is None:
        return None
    if row[1]:
        return []
    try:
        uris = json.loads(row[0] or "[]")
    except ValueError:
        return None
    return [_file_uri_path(item) for item in uris if isinstance(item, str)]


def primary_workspace(workspaces: list[str], sessions_root: Path | None = None) -> str | None:
    """The directory the CLI was standing in, from a conversation's workspace list.

    agy lists `--add-dir` directories ahead of the working directory (measured:
    `[<added>, <cwd>]`), so the last entry that is not one of mux's own per-session
    workspaces is the cwd.
    """
    marker = f"/{SESSIONS_DIRNAME}/"
    candidates = [
        item
        for item in workspaces
        if marker not in item.replace("\\", "/").lower()
        and not (sessions_root is not None and _is_under(item, sessions_root))
    ]
    return candidates[-1] if candidates else None


def _is_under(path: str, root: Path) -> bool:
    try:
        Path(path).resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


def context_window(model: str) -> int:
    """The context window agy reports for ``model``, or 0 when unmeasured."""
    name = model.strip().lower()
    for prefix, window in _CONTEXT_WINDOWS:
        if name.startswith(prefix):
            return window
    return 0


def transcript_native_id(path: Path) -> str | None:
    """The conversation a `brain/<id>/.system_generated/logs/` transcript belongs to."""
    if path.name != agy_records.TRANSCRIPT_FILE_NAME:
        return None
    parents = path.parents
    if len(parents) < 3 or parents[0].name != "logs" or parents[1].name != ".system_generated":
        return None
    candidate = parents[2].name
    return candidate if _UUID.fullmatch(candidate) else None


class AgyAdapter(BackendAdapter):
    name = "agy"
    reports_conversation_rollover = descriptor("agy").reports_conversation_rollover
    assigns_conversation_id = descriptor("agy").assigns_conversation_id
    resolves_transcript_by_cwd = descriptor("agy").resolves_transcript_by_cwd
    announces_pending_transcript = False

    def __init__(
        self,
        default_exe: str = "agy",
        default_args: list[str] | None = None,
        *,
        data_home: Path | None = None,
        data_dir: Path | None = None,
        mcp_url: str | None = None,
        instrument: bool = True,
        skill: bool = False,
        hook_executable: str | None = None,
    ) -> None:
        self.default_exe = default_exe
        self.default_args = list(default_args or [])
        self._data_home = data_home
        self._sessions_root = data_dir / SESSIONS_DIRNAME if data_dir else None
        self._mcp_url = mcp_url
        # "Launch clean": no added workspace at all, so no hooks, no MCP, and no
        # session skill; the pane runs unobserved.
        self.instrument = instrument
        self.skill = skill
        self._hook_executable = hook_executable or hook_delivery_executable(data_dir)

    @property
    def data_home(self) -> Path:
        return self._data_home or descriptor("agy").data_home()

    # --- spawn -----------------------------------------------------------------

    def spawn_spec(self, sid: str, opts: SpawnOptions) -> SpawnSpec:
        return SpawnSpec(
            opts.exe or self.default_exe,
            tuple(self._args([], opts.session_id or sid, opts)),
        )

    def resume_spec(self, native_id: str, opts: SpawnOptions) -> SpawnSpec:
        return SpawnSpec(
            opts.exe or self.default_exe,
            tuple(self._args(["--conversation", native_id], opts.session_id or native_id, opts)),
        )

    def fork_conversation(
        self, native_id: str, source_path: Path, cut_offset: int | None, cwd: Path
    ) -> ForkOutcome:
        if cut_offset is None:
            # agy copies a running turn's steps without marking them unfinished, so it is
            # always given a turn to stop at.
            raise ValueError("an Antigravity fork needs a place to be cut")
        return agy_fork.fork_conversation(
            executable=self.default_exe,
            data_home=self.data_home,
            source_path=source_path,
            conversation_id=native_id,
            cut_offset=cut_offset,
            cwd=cwd,
        )

    def worktree_spawn_args(self, project_root: Path) -> tuple[str, ...]:
        # The primary checkout as a second workspace, which is what lets an agent in
        # a worktree read the files it was branched from.
        return ("--add-dir", str(project_root.resolve()))

    def _args(self, prefix: list[str], session_id: str, opts: SpawnOptions) -> list[str]:
        args = list(prefix)
        workspace = self._session_workspace(session_id, opts) if self.instrument else None
        if workspace is not None:
            args.extend(["--add-dir", str(workspace)])
        if opts.worktree_project_root is not None:
            args.extend(self.worktree_spawn_args(opts.worktree_project_root))
        return [*args, *self.default_args, *opts.args]

    def session_directory(self, session_id: str) -> Path | None:
        if self._sessions_root is None:
            return None
        return self._sessions_root / session_id

    def _session_workspace(self, session_id: str, opts: SpawnOptions) -> Path | None:
        """Materialize this pane's added workspace and return it, or None.

        Rewritten whole on every spawn and resume, so it can never hold a superseded
        secret or token. A failure is logged and the pane spawns unobserved rather
        than not at all.
        """
        directory = self.session_directory(session_id)
        if directory is None:
            return None
        try:
            directory.mkdir(parents=True, exist_ok=True)
            identity = self._write_identity(directory, opts)
            workspace = materialize_session_workspace(
                directory,
                hook_executable=self._hook_executable,
                identity=identity,
                mcp_url=self._mcp_url,
                mcp_token=opts.mcp_token,
                skill=self.skill,
            )
        except OSError:
            log.exception("agy session workspace could not be written session=%s", session_id)
            return None
        log.info(
            "agy session workspace ready session=%s workspace=%s mcp=%s skill=%s identity=%s",
            session_id,
            workspace,
            bool(self._mcp_url and opts.mcp_token),
            self.skill,
            identity is not None,
        )
        return workspace

    @staticmethod
    def _write_identity(directory: Path, opts: SpawnOptions) -> Path | None:
        """This pane's hook credentials, beside - not inside - the added workspace."""
        if not opts.hook_url or not opts.hook_secret:
            return None
        payload = {"url": opts.hook_url, "secret": opts.hook_secret}
        if opts.hook_spool:
            payload["spool"] = opts.hook_spool
        path = directory / "hook-identity.json"
        _write_private(path, payload)
        return path

    def resume_continues_conversation(self, recorded_cwd: str, target_cwd: str) -> bool:
        # `--conversation <id>` reopens the conversation by id wherever the CLI runs.
        del recorded_cwd, target_cwd
        return True

    # --- transcripts -------------------------------------------------------------

    def _transcript_for(self, native_id: str) -> Path:
        return agy_fork.transcript_file(self.data_home, native_id)

    def transcript_path(self, native_id: str, cwd: Path) -> Path | None:
        del cwd
        return self.locate_transcript(native_id)

    def locate_transcript(self, native_id: str) -> Path | None:
        if not native_id or not _UUID.fullmatch(native_id):
            return None
        path = self._transcript_for(native_id)
        return path if path.is_file() else None

    def pending_transcript_path(self, session_id: str, current: Path) -> Path | None:
        del session_id, current
        return None

    def graceful_exit_keys(self) -> str:
        # Measured: two Ctrl+D on an empty composer exit and print the resume line.
        return "\x04\x04"

    def recent_transcripts(self, cwd: Path, created_at: float) -> list[tuple[float, Path, str]]:
        """Conversations in ``cwd`` modified since ``created_at``, from agy's own index."""
        store = self.data_home / "conversation_summaries.db"
        if not store.is_file():
            return []
        try:
            connection = sqlite3.connect(f"file:{store.as_posix()}?mode=ro", uri=True, timeout=1.0)
        except sqlite3.Error:
            return []
        try:
            rows = connection.execute(
                "SELECT conversation_id, workspace_uris, parent_conversation_id"
                " FROM conversation_summaries ORDER BY last_modified_time DESC LIMIT 50"
            ).fetchall()
        except sqlite3.Error:
            return []
        finally:
            connection.close()
        recent: list[tuple[float, Path, str]] = []
        for conversation_id, raw_uris, parent in rows:
            if parent or not isinstance(conversation_id, str):
                continue
            path = self.locate_transcript(conversation_id)
            if path is None:
                continue
            try:
                modified = path.stat().st_mtime
            except OSError:
                continue
            if modified + 2 < created_at:
                continue
            try:
                uris = json.loads(raw_uris or "[]")
            except ValueError:
                continue
            workspaces = [_file_uri_path(item) for item in uris if isinstance(item, str)]
            workspace = primary_workspace(workspaces, self._sessions_root)
            if workspace and _same_directory(workspace, cwd):
                recent.append((modified, path, conversation_id))
        return recent

    async def await_transcript(
        self, native_id: str, cwd: Path, created_at: float, stop: asyncio.Event
    ) -> Path | None:
        del cwd, created_at
        while not stop.is_set():
            path = self.locate_transcript(native_id)
            if path is not None:
                return path
            try:
                await asyncio.wait_for(stop.wait(), timeout=0.25)
            except TimeoutError:
                pass
        return None

    def transcript_native_id(self, path: Path) -> str | None:
        return transcript_native_id(path)

    def model_context_window(self, provider: str, model: str) -> int:
        del provider
        return context_window(model)

    # --- lifecycle ---------------------------------------------------------------

    def cleanup(self, session_id: str) -> None:
        """Move this pane's directory, credentials and token included, to `.trash`."""
        if self._sessions_root is None:
            return
        try:
            destination = retire_session_directory(self._sessions_root, session_id)
        except OSError:
            log.exception("agy session directory could not be retired session=%s", session_id)
            return
        if destination is not None:
            log.info("agy session directory retired session=%s to=%s", session_id, destination)

    def session_env(self, session_id: str) -> dict[str, str]:
        del session_id
        # agy reports its run state in-band only when the terminal says it can read
        # the reports; mux's emulator cannot answer the CLI's support query, so it
        # is told directly.
        return {"AGY_CLI_OSC7501": "on"}

    def configure(self, executable: str, args: list[str]) -> None:
        self.default_exe = executable
        self.default_args = list(args)

    def media_reference(self, path: Path) -> str:
        return str(path)


def _same_directory(left: str, right: Path) -> bool:
    try:
        return os.path.normcase(str(Path(left).resolve())) == os.path.normcase(str(right.resolve()))
    except OSError:
        return os.path.normcase(os.path.abspath(left)) == os.path.normcase(
            os.path.abspath(str(right))
        )
