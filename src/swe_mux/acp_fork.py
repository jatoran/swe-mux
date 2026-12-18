"""Asking a CLI to fork a conversation over the Agent Client Protocol.

ACP is the JSON-RPC-over-stdio protocol editors drive agent CLIs with, and a CLI that
serves it may offer ``session/fork``: copy one saved conversation into a new one and
answer with the new id. That is a fork a program can ask for, which a slash command in
a terminal is not.

The server is started for one fork and ended with it. Nothing here sends a prompt, so
no model is called, and nothing is typed into anybody's pane.

Synchronous on purpose: a fork is a sequence of blocking steps (start a process, talk to
it, read files), so the whole of it runs on one worker thread and the caller awaits that
(`conversation_fork.fork_at`). Every wait is bounded by one deadline *inside* this
module, because a thread cannot be cancelled from outside it.

This module knows the protocol and no CLI. Where a fork is cut, and whether the CLI did
what it was asked, belong to the harness's own module (`agy_fork.py`).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import queue
import subprocess
import threading
import time
from collections import deque
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import IO, Any

import psutil

from .spawn_contract import scrub_session_markers
from .subprocess_flags import background_creation_flags
from .transcript_fork import ForkRefused
from .ui_messages import ui_message

log = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
#: How long the server gets to leave by itself once its stdin closes. Measured on agy
#: 1.6.0: immediate, exit code 0.
EXIT_GRACE_SECONDS = 5.0
#: Enough of the CLI's stderr to say why it would not start, and no more.
STDERR_TAIL_LINES = 20
STDERR_TAIL_CHARS = 400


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
    connection = _Connection(argv, cwd=cwd, deadline=started + timeout_seconds)
    try:
        ready = connection.call(
            "initialize", {"protocolVersion": PROTOCOL_VERSION, "clientCapabilities": {}}
        )
        if not _offers_fork(ready):
            raise ForkRefused("fork_unavailable", ui_message("acp_fork.unavailable"))
        answer = connection.call(
            "session/fork",
            {
                "sessionId": conversation_id,
                "cwd": str(cwd),
                "mcpServers": [],
                "_meta": dict(meta),
            },
        )
    finally:
        connection.close()
    forked = str(answer.get("sessionId") or "")
    if not forked or forked == conversation_id:
        # The source's own id would put a second writer on a live conversation.
        raise ForkRefused("fork_failed", ui_message("acp_fork.no_conversation"))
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


class _Connection:
    """One ACP server process and the newline-delimited JSON-RPC spoken with it."""

    def __init__(self, argv: Sequence[str], *, cwd: Path, deadline: float) -> None:
        self._deadline = deadline
        self._next_id = 0
        self._messages: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._stderr: deque[str] = deque(maxlen=STDERR_TAIL_LINES)
        self._process = subprocess.Popen(  # noqa: S603 - resolved CLI, fixed arguments
            list(argv),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(cwd),
            env=scrub_session_markers(os.environ),
            creationflags=background_creation_flags(),
        )
        assert self._process.stdin and self._process.stdout and self._process.stderr
        self._stdin = self._process.stdin
        self._readers = (
            threading.Thread(
                target=self._read_messages, args=(self._process.stdout,), daemon=True
            ),
            threading.Thread(target=self._read_stderr, args=(self._process.stderr,), daemon=True),
        )
        for reader in self._readers:
            reader.start()

    def _read_messages(self, stream: IO[bytes]) -> None:
        with contextlib.suppress(OSError, ValueError):
            for line in stream:
                with contextlib.suppress(ValueError):
                    message = json.loads(line)
                    if isinstance(message, dict):
                        self._messages.put(message)
        self._messages.put(None)

    def _read_stderr(self, stream: IO[bytes]) -> None:
        with contextlib.suppress(OSError, ValueError):
            for line in stream:
                self._stderr.append(line.decode("utf-8", "replace").strip())

    def call(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        """One request and its answer, skipping the notifications between them."""
        self._next_id += 1
        request = {
            "jsonrpc": "2.0",
            "id": self._next_id,
            "method": method,
            "params": dict(params),
        }
        try:
            self._stdin.write(json.dumps(request).encode("utf-8") + b"\n")
            self._stdin.flush()
        except (OSError, ValueError) as exc:
            raise self._closed(method) from exc
        while (message := self._receive(method)) is not None:
            if message.get("id") != self._next_id or "method" in message:
                continue
            error = message.get("error")
            if error is not None:
                detail = error.get("message") if isinstance(error, dict) else error
                log.warning("acp request refused method=%s error=%s", method, error)
                raise ForkRefused("fork_failed", ui_message("acp_fork.refused", detail=detail))
            result = message.get("result")
            return result if isinstance(result, dict) else {}
        raise self._closed(method)

    def _receive(self, method: str) -> dict[str, Any] | None:
        """The next message, None once the server has closed its output."""
        remaining = self._deadline - time.monotonic()
        try:
            return self._messages.get(timeout=max(0.0, remaining))
        except queue.Empty:
            log.warning("acp request timed out method=%s", method)
            raise ForkRefused("fork_timed_out", ui_message("acp_fork.timed_out")) from None

    def _closed(self, method: str) -> ForkRefused:
        self._readers[1].join(timeout=1.0)
        detail = " ".join(line for line in self._stderr if line)[-STDERR_TAIL_CHARS:]
        log.warning(
            "acp server closed early method=%s exit_code=%s stderr=%s",
            method,
            self._process.poll(),
            detail,
        )
        return ForkRefused("fork_failed", ui_message("acp_fork.closed", detail=detail or "-"))

    def close(self) -> None:
        """End the server: by closing its stdin, and by force only if that is ignored."""
        with contextlib.suppress(OSError, ValueError):
            self._stdin.close()
        try:
            self._process.wait(timeout=EXIT_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            log.warning("acp server ignored end of input, ending it pid=%d", self._process.pid)
            self._kill_tree()
        # Joined before the pipes close, so neither reader is left on a closed handle.
        for reader in self._readers:
            reader.join(timeout=1.0)
        for stream in (self._process.stdout, self._process.stderr):
            if stream is not None:
                with contextlib.suppress(OSError, ValueError):
                    stream.close()

    def _kill_tree(self) -> None:
        # Children first: one that survives keeps the inherited pipes open, and the
        # readers would then never see end of file.
        with contextlib.suppress(psutil.Error, OSError):
            for child in psutil.Process(self._process.pid).children(recursive=True):
                with contextlib.suppress(psutil.Error, OSError):
                    child.kill()
        with contextlib.suppress(OSError):
            self._process.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            self._process.wait(timeout=EXIT_GRACE_SECONDS)
