"""Asking a CLI to fork a conversation over the Agent Client Protocol.

ACP is the JSON-RPC-over-stdio protocol editors drive agent CLIs with, and a CLI that
serves it may offer ``session/fork``: copy one saved conversation into a new one and
answer with the new id. That is a fork a program can ask for, which a slash command in
a terminal is not.

The server is started for one fork and ended with it (`fork_rpc.py`). Nothing here sends
a prompt, so no model is called, and nothing is typed into anybody's pane.

This module knows the protocol and no CLI. Where a fork is cut, and whether the CLI did
what it was asked, belong to the harness's own module (`agy_fork.py`).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .fork_rpc import ForkConnection
from .transcript_fork import ForkRefused
from .ui_messages import ui_message

log = logging.getLogger(__name__)

PROTOCOL_VERSION = 1


def request_fork(
    argv: Sequence[str],
    *,
    cwd: Path,
    conversation_id: str,
    meta: Mapping[str, Any],
    timeout_seconds: float,
) -> str:
    """Fork ``conversation_id`` through the ACP server ``argv`` starts, and return the new id.

    ``cwd`` is both where the server runs and the directory the new conversation is
    recorded against. ``meta`` is the request's ``_meta``, which is where a CLI takes the
    options the protocol does not define, such as the point to fork at.

    Raises ``ForkRefused`` when the server will not or cannot fork, and ``OSError`` when
    it cannot be started at all.
    """
    started = time.monotonic()
    with ForkConnection(argv, cwd=cwd, timeout_seconds=timeout_seconds) as connection:
        ready = connection.call(
            "initialize", {"protocolVersion": PROTOCOL_VERSION, "clientCapabilities": {}}
        )
        if not _offers_fork(ready):
            raise ForkRefused("fork_unavailable", ui_message("fork_rpc.unavailable"))
        answer = connection.call(
            "session/fork",
            {
                "sessionId": conversation_id,
                "cwd": str(cwd),
                "mcpServers": [],
                "_meta": dict(meta),
            },
        )
    forked = str(answer.get("sessionId") or "")
    if not forked or forked == conversation_id:
        # The source's own id would put a second writer on a live conversation.
        raise ForkRefused("fork_failed", ui_message("fork_rpc.no_conversation"))
    log.info(
        "acp fork answered source=%s fork=%s duration_ms=%.0f",
        conversation_id,
        forked,
        (time.monotonic() - started) * 1000,
    )
    return forked


def _offers_fork(ready: Mapping[str, Any]) -> bool:
    capabilities = ready.get("agentCapabilities")
    sessions = capabilities.get("sessionCapabilities") if isinstance(capabilities, dict) else None
    # The capability is an empty object when offered, so presence is the answer.
    return isinstance(sessions, dict) and sessions.get("fork") is not None
