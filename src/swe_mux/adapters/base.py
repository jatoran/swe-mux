from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from ..transcript_fork import ForkOutcome


@dataclass(frozen=True, slots=True)
class SpawnSpec:
    """A platform-neutral description of a process to run in a PTY.

    Adapters keep arguments structured.  Turning ``argv`` into the command-line
    representation required by a particular PTY belongs to the platform host.
    """

    executable: str
    argv: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class SpawnOptions:
    cwd: Path
    exe: str | None = None
    args: list[str] = field(default_factory=list)
    session_id: str | None = None
    mcp_token: str | None = None
    worktree_project_root: Path | None = None
    # Hook ingress credentials for this pane. Adapters that materialize a
    # per-session harness settings file write them into it so the harness carries
    # them by path rather than by inherited environment: a harness that hands the
    # conversation to a shared daemon (Claude's background jobs) propagates
    # `--settings` faithfully while the child's environment belongs to whichever
    # session started that daemon. Absent for adapters with no settings file, and
    # in tests that only exercise argv.
    hook_url: str | None = None
    hook_secret: str | None = None
    hook_spool: str | None = None


def deliver_project_skill(enabled: bool, opts: SpawnOptions) -> None:
    """Spawn-time skill delivery for harnesses that read the shared project root.

    One call site per non-Claude adapter's spawn/resume path rather than a hook
    in `session.py`, because whether a harness gets a tree write is a fact about
    that harness's CLI (it accepts no per-session skills flag) and the adapter
    is where such facts live - Claude's adapter delivers via `--plugin-dir`
    instead and never calls this. Cheap when nothing changed (one read), and a
    refusal is logged inside the materializer, never raised: a skill that could
    not be written must not stop a session from spawning.
    """
    if not enabled:
        return
    from ..skill_install import materialize_project_skill

    materialize_project_skill(opts.cwd)


class BackendAdapter(Protocol):
    name: str
    # True when the CLI itself reports conversation replacement over the daemon's
    # hook ingress (Claude's SessionStart hook). For such backends the filesystem
    # transcript-switch heuristic is never consulted: the CLI's own report is
    # strictly stronger evidence, and the heuristic is the one mechanism that can
    # latch a session onto a sibling's conversation in a shared cwd.
    reports_conversation_rollover: bool
    # True when mux dictates the conversation id at spawn, so
    # ``record.native_session_id`` is authoritative from the first moment and only
    # an exact id match may bind a transcript (Claude's injected ``--session-id``).
    # False for backends that mint their own conversation id: they carry the mux
    # session id as a placeholder until discovery, so binding has to go through
    # corroborated elimination instead. Do not infer this from the *shape* of the
    # id — both kinds are UUIDs, and treating a placeholder as authoritative leaves
    # the session permanently unobserved.
    assigns_conversation_id: bool
    # True when the CLI resolves a transcript's *directory* from its working
    # directory, so the same conversation lives at different paths depending on
    # where the CLI is standing. Such a backend can move a live conversation's file
    # out from under the daemon by changing cwd (Claude entering a native
    # worktree), which is what `locate_transcript` and the hook-reported relocation
    # path exist to follow. False for a backend that addresses a conversation by id
    # alone (Codex rollouts live in a date tree), where the path never moves.
    resolves_transcript_by_cwd: bool
    # True when ``pending_transcript_path`` can name a replacement transcript before
    # it exists (omp's terminal breadcrumb). False lets the switch watcher skip a
    # worker-thread hop every two seconds per session that could only answer None.
    announces_pending_transcript: bool

    def preflight_worktree(self, project_root: Path, worktree_path: Path) -> None:
        """Prepare harness-owned trust or permission state before a worktree spawn.

        Most harnesses have no startup trust gate. Concrete adapters override this
        only when their CLI persists such a decision outside the checkout.
        """
        del project_root, worktree_path

    def worktree_spawn_args(self, project_root: Path) -> tuple[str, ...]:
        """Return harness-specific argv granting access back to the primary checkout."""
        del project_root
        return ()

    def spawn_spec(self, sid: str, opts: SpawnOptions) -> SpawnSpec: ...
    def resume_spec(self, native_id: str, opts: SpawnOptions) -> SpawnSpec: ...
    def fork_spec(self, native_id: str, opts: SpawnOptions) -> SpawnSpec:
        """Create a new conversation from a parent without resuming its writer."""
        raise ValueError(f"{self.name} does not support CLI forks")

    def fork_conversation(
        self, native_id: str, source_path: Path, cut_offset: int | None, cwd: Path
    ) -> ForkOutcome:
        """Have the CLI copy a conversation up to ``cut_offset`` into a new one.

        Only for a harness declaring a strategy where the CLI makes the copy
        (``acp_fork``, ``app_server_fork``). ``None`` copies it exactly as it stands, and
        only reaches a harness in `harness.WHOLE_BRANCH_STRATEGIES`. Blocking: it starts a
        process and reads files, so it is called on a worker thread. Raises
        ``ForkRefused`` with the reason when no such fork exists afterwards.
        """
        del native_id, source_path, cut_offset, cwd
        raise ValueError(f"{self.name} does not copy its own conversations")

    def resume_continues_conversation(self, recorded_cwd: str, target_cwd: str) -> bool:
        """Whether resuming at ``target_cwd`` continues the recorded conversation.

        True means the CLI reopens the same conversation, under the same id, in the
        same transcript file: the resumed pane continues an agent run that already
        has a history row and must inherit it rather than open a second entry over
        one file. False means the resume lands on a genuinely new conversation, which
        earns its own row and a ``resume`` lineage edge.

        Only the adapter can answer this, because the answer is the CLI's own
        transcript-resolution rule: Claude resolves by working directory, so the
        answer depends on where the resume runs, while Codex resolves by thread id
        and reopens the original rollout wherever the pane runs.
        """
        ...

    def transcript_path(self, native_id: str, cwd: Path) -> Path | None: ...
    def locate_transcript(self, native_id: str) -> Path | None:
        """Where this conversation's transcript lives *now*, cwd unknown.

        ``transcript_path`` answers "where would this conversation live if the CLI
        were standing in `cwd`", which stops being true the moment the CLI moves:
        Claude relocates the whole file into the directory slug for its new working
        directory. This answers the same question without needing the cwd, so a
        session whose conversation moved can be re-found from its id alone.

        Costlier than ``transcript_path`` (it searches rather than computes), so
        callers reach for it only once the computed path has failed. ``None`` when
        no file answers to the id.
        """
        ...

    def pending_transcript_path(self, session_id: str, current: Path) -> Path | None:
        """Return an announced but not-yet-materialized conversation boundary.

        Most harnesses materialize the replacement transcript before mux can
        observe it and return ``None``. Harnesses with a stronger side channel,
        such as omp's terminal breadcrumb, may name the next file earlier, and
        declare ``announces_pending_transcript``; the switch watcher only asks those.
        """
        ...

    def graceful_exit_keys(self) -> str: ...
    def recent_transcripts(self, cwd: Path, created_at: float) -> list[tuple[float, Path, str]]: ...
    async def await_transcript(
        self, native_id: str, cwd: Path, created_at: float, stop: asyncio.Event
    ) -> Path | None: ...
    def transcript_native_id(self, path: Path) -> str | None: ...
    def model_context_window(self, provider: str, model: str) -> int: ...
    def cleanup(self, session_id: str) -> None: ...
    def session_env(self, session_id: str) -> Mapping[str, str]: ...
    def configure(self, executable: str, args: list[str]) -> None: ...
    def media_reference(self, path: Path) -> str: ...
