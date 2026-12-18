"""Forking a conversation at a chosen point, whichever strategy the harness declares.

Two callers fork at a point: the Branch button (`routes/branch.py`) and a schedule that
resumes from a pinned message (`session_resume.fork_run`). They must not differ in how a
fork is made, because the second is unattended and nobody is there to see it go wrong, so
both come here once they have decided where the cut lands.

Where a cut is *legal* is `transcript_view`'s to say, and opening the fork in a pane is
the caller's.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .harness import branch_strategy, branches_whole
from .transcript_fork import (
    ForkOutcome,
    ForkPlan,
    ForkRefused,
    ForkUnsupported,
    mint_conversation_id,
    write_fork,
)
from .ui_messages import ui_message

if TYPE_CHECKING:
    from .adapters import BackendAdapter

log = logging.getLogger(__name__)

#: Generous, because the cost is the conversation's size and a long one is the case worth
#: being patient for. An `acp_fork` carries its own shorter deadline inside this one.
FORK_TIMEOUT_SECONDS = 60.0


@dataclass(frozen=True, slots=True)
class PointFork:
    """One fork to make: which conversation, where it is cut, and where it will run."""

    backend: str
    source_path: Path
    conversation_id: str
    #: None copies the conversation as it stands, for a harness that can
    #: (`harness.branches_whole`).
    cut_offset: int | None
    #: The directory the new pane runs in, not where the source sits. Claude resolves a
    #: conversation from its working directory, so a fork written beside a relocated
    #: source is one the CLI cannot open.
    cwd: Path


async def fork_at(fork: PointFork, adapter: BackendAdapter) -> ForkOutcome:
    """Make ``fork`` as a new conversation, leaving the source untouched.

    Raises ``ForkRefused`` with the reason the operator should see, ``ForkUnsupported``
    for a harness that cannot fork at a point, and ``OSError`` or ``TimeoutError`` when
    the fork could not be written.
    """
    strategy = branch_strategy(fork.backend)
    if fork.cut_offset is None and not branches_whole(fork.backend):
        raise ForkUnsupported(f"a {fork.backend} fork has to be cut somewhere")
    if strategy == "transcript_fork":
        assert fork.cut_offset is not None
        fork_id = mint_conversation_id(fork.backend)
        target_path = adapter.transcript_path(fork_id, fork.cwd)
        if target_path is None:
            raise ForkRefused(
                "no_transcript", ui_message("branch.acdf09e792", value1=fork.backend)
            )
        plan = ForkPlan(
            backend=fork.backend,
            source_path=fork.source_path,
            source_conversation_id=fork.conversation_id,
            fork_conversation_id=fork_id,
            target_path=target_path,
            cut_offset=fork.cut_offset,
            title_marker=f"[branch {fork_id[:8]}]",
        )
        work = asyncio.to_thread(write_fork, plan)
    elif strategy in {"acp_fork", "app_server_fork"}:
        work = asyncio.to_thread(
            adapter.fork_conversation,
            fork.conversation_id,
            fork.source_path,
            fork.cut_offset,
            fork.cwd,
        )
    else:
        raise ForkUnsupported(f"{fork.backend} cannot fork at a chosen point")
    log.info(
        "point fork starting backend=%s strategy=%s conversation=%s cut=%s cwd=%s",
        fork.backend,
        strategy,
        fork.conversation_id,
        fork.cut_offset,
        fork.cwd,
    )
    return await asyncio.wait_for(work, timeout=FORK_TIMEOUT_SECONDS)
