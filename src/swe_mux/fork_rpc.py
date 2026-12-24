"""The connection a fork is asked for over: JSON-RPC on a CLI's stdin and stdout.

A CLI that can copy one of its own conversations offers that through a server it runs
itself, and speaks newline-delimited JSON-RPC to whatever started it. Antigravity's is
`agy acp` (`acp_fork.py`) and Codex's is `codex app-server` (`codex_fork.py`). What the
request says differs; starting the process, matching answers to requests, giving up on
one that never answers, and leaving nothing running afterwards do not, and live here.

One connection serves one fork and ends with it. Synchronous on purpose: a fork is a
sequence of blocking steps, so the whole of it runs on one worker thread and the caller
awaits that (`conversation_fork.fork_at`). Every wait is bounded by one deadline *inside*
this module, because a thread cannot be cancelled from outside it.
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
from types import TracebackType
from typing import IO, Any

import psutil

from .spawn_contract import scrub_session_markers
from .subprocess_flags import background_creation_flags
from .transcript_fork import ForkRefused
from .ui_messages import ui_message

log = logging.getLogger(__name__)

#: How long the server gets to leave by itself once its stdin closes. Measured on agy
#: 1.6.0 and codex 0.178.0: at once, exit code 0.
EXIT_GRACE_SECONDS = 5.0
#: How long a killed process gets to be gone. The kill only asks: on Windows it returns
#: before the process has ended.
KILL_WAIT_SECONDS = 5.0
#: Enough of the CLI's stderr to say why it would not start, and no more.
STDERR_TAIL_LINES = 20
STDERR_TAIL_CHARS = 400
#: JSON-RPC's own "there is no such method", which is how a CLI too old to fork says so.
METHOD_NOT_FOUND = -32601


class ForkConnection:
    """One server process and the newline-delimited JSON-RPC spoken with it.

    A context manager, because the process must end however the fork did. ``env`` is
    added to the daemon's own environment, less the markers that would make the server
    believe it runs inside somebody's session.
    """

    def __init__(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        timeout_seconds: float,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._deadline = time.monotonic() + timeout_seconds
        self._next_id = 0
        self._messages: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._stderr: deque[str] = deque(maxlen=STDERR_TAIL_LINES)
        self._process = subprocess.Popen(  # noqa: S603 - resolved CLI, fixed arguments
            list(argv),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(cwd),
            env={**scrub_session_markers(os.environ), **(env or {})},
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

    def __enter__(self) -> ForkConnection:
        return self

    def __exit__(
        self,
        _kind: type[BaseException] | None,
        _error: BaseException | None,
        _trace: TracebackType | None,
    ) -> None:
        self.close()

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
        self._send(
            method,
            {"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": dict(params)},
        )
        while (message := self._receive(method)) is not None:
            if message.get("id") != self._next_id or "method" in message:
                continue
            error = message.get("error")
            if error is not None:
                log.warning("fork request refused method=%s error=%s", method, error)
                if isinstance(error, dict) and error.get("code") == METHOD_NOT_FOUND:
                    raise ForkRefused("fork_unavailable", ui_message("fork_rpc.unavailable"))
                detail = error.get("message") if isinstance(error, dict) else error
                raise ForkRefused("fork_failed", ui_message("fork_rpc.refused", detail=detail))
            result = message.get("result")
            return result if isinstance(result, dict) else {}
        raise self._closed(method)

    def notify(self, method: str) -> None:
        """Tell the server something it does not answer."""
        self._send(method, {"jsonrpc": "2.0", "method": method})

    def _send(self, method: str, message: Mapping[str, Any]) -> None:
        try:
            self._stdin.write(json.dumps(message).encode("utf-8") + b"\n")
            self._stdin.flush()
        except (OSError, ValueError) as exc:
            raise self._closed(method) from exc

    def _receive(self, method: str) -> dict[str, Any] | None:
        """The next message, None once the server has closed its output."""
        remaining = self._deadline - time.monotonic()
        try:
            return self._messages.get(timeout=max(0.0, remaining))
        except queue.Empty:
            log.warning("fork request timed out method=%s", method)
            raise ForkRefused("fork_timed_out", ui_message("fork_rpc.timed_out")) from None

    def _closed(self, method: str) -> ForkRefused:
        self._readers[1].join(timeout=1.0)
        detail = " ".join(line for line in self._stderr if line)[-STDERR_TAIL_CHARS:]
        log.warning(
            "fork server closed early method=%s exit_code=%s stderr=%s",
            method,
            self._process.poll(),
            detail,
        )
        return ForkRefused("fork_failed", ui_message("fork_rpc.closed", detail=detail or "-"))

    def close(self) -> None:
        """End the server: by closing its stdin, and by force only if that is ignored.

        What it started goes too. Codex brings up every MCP server the user has
        configured before it answers (ten processes, measured), and one that does not
        watch its own stdin would otherwise outlive the fork. They are listed before the
        server ends, because a process whose parent has gone can no longer be found.
        """
        children = self._children()
        with contextlib.suppress(OSError, ValueError):
            self._stdin.close()
        try:
            self._process.wait(timeout=EXIT_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            log.warning("fork server ignored end of input, ending it pid=%d", self._process.pid)
            children = [*children, *self._children()]
            with contextlib.suppress(OSError):
                self._process.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                self._process.wait(timeout=KILL_WAIT_SECONDS)
        _end_survivors(children)
        # Joined before the pipes close, so neither reader is left on a closed handle.
        for reader in self._readers:
            reader.join(timeout=1.0)
        for stream in (self._process.stdout, self._process.stderr):
            if stream is not None:
                with contextlib.suppress(OSError, ValueError):
                    stream.close()

    def _children(self) -> list[psutil.Process]:
        found: list[psutil.Process] = []
        with contextlib.suppress(psutil.Error, OSError):
            found = psutil.Process(self._process.pid).children(recursive=True)
        return found


def _end_survivors(processes: Sequence[psutil.Process]) -> None:
    """Kill whichever of ``processes`` is still running, and wait until they are gone.

    A survivor also keeps the pipes it inherited open, and the readers would then never
    see end of file. `is_running` compares start times, so a reused pid is left alone.
    One that refuses the kill is waited for too, since that is what a process already
    on its way out does.
    """
    ending: list[psutil.Process] = []
    for process in processes:
        with contextlib.suppress(psutil.Error, OSError):
            if process.is_running():
                log.info("fork server left a process behind, ending it pid=%d", process.pid)
                ending.append(process)
                process.kill()
    if not ending:
        return
    with contextlib.suppress(psutil.Error, OSError):
        _gone, alive = psutil.wait_procs(ending, timeout=KILL_WAIT_SECONDS)
        for process in alive:
            log.warning("fork server process outlived its kill pid=%d", process.pid)
