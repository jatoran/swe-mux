"""Keeps the usage index current: which transcripts to read, where, and how fast.

`design/features/agent-usage.md`. The reading itself is `usage_reader.measure_file`;
this module finds a conversation's files, runs the reading in the worker process, and
persists what comes back from the daemon, which is the only process that writes
`mux.db` (`worker-process.md`).

Running conversations are read every pass, which costs their new bytes. Everything else
is a backlog, worked newest first and paced: on the development host the first pass over
history was 75 GB of transcripts, and the worker shares its interpreter with process
sampling and telemetry, so the backlog rests for as long as it works.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import codex_history, opencode_store, transcript_files
from .background_tasks import background
from .framed_ipc import RemoteError, RequestRefused
from .harness import HARNESSES, transcript_dialect
from .usage import HOST_MAX_DEFERRAL_SECONDS, HostLoad, host_pressure, sample_host_load
from .usage_reader import (
    FILE_BACKENDS,
    READER_VERSION,
    ROOT,
    SUBAGENT,
    WHOLE_PROMPT_DIALECTS,
    measure_file,
    opencode_rows,
)

if TYPE_CHECKING:
    from .history import HistoryIndex
    from .usage_index import Candidate, UsageIndexStore, UsageQuery
    from .worker import Reply, Worker

log = logging.getLogger(__name__)

USAGE_SERVICE = "usage"
USAGE_INDEX_LOOP = "usage-index"

PASS_INTERVAL_SECONDS = 60.0
#: How long one pass works on the backlog before it looks at running sessions again.
PASS_BUDGET_SECONDS = 45.0
#: Bytes read per request. Small enough that a stop, or a running session, waits for a
#: fraction of a second of reading rather than for a whole transcript.
CALL_BYTES = 24 * 1024 * 1024
CALL_TIMEOUT_SECONDS = 180.0
#: Rest after each backlog read, as a multiple of the time it took.
BACKLOG_REST_RATIO = 1.0
#: The one "file" of a conversation kept in its harness's own database.
STORE_NAME = "store"
#: How long a report waits for running sessions to be brought up to date.
REFRESH_TIMEOUT_SECONDS = 5.0


# --- finding a conversation's files ---------------------------------------------------


class CodexCatalog:
    """Which rollout files belong to which root conversation.

    A Codex conversation is several files: its own segments, and a file per subagent
    and per approval review, each naming the root in its first record. Nothing in the
    root names them back, so the tree is listed; a directory is listed again only when
    its own mtime moved, which on every platform happens when a file appears in it.
    """

    def __init__(self) -> None:
        self._listed: dict[Path, int] = {}
        #: file -> (its thread, the thread it says it belongs to).
        self._files: dict[Path, tuple[str, str]] = {}
        self._by_root: dict[str, list[Path]] = {}

    def refresh(self, home: Path) -> None:
        changed = False
        for tree in (home / "sessions", home / "archived_sessions"):
            for directory, _, names in os.walk(tree):
                folder = Path(directory)
                try:
                    stamp = folder.stat().st_mtime_ns
                except OSError:
                    continue
                if self._listed.get(folder) == stamp:
                    continue
                self._listed[folder] = stamp
                for name in names:
                    changed = self._add(folder / name) or changed
        if changed:
            self._index()

    def _add(self, path: Path) -> bool:
        plain = transcript_files.canonical(path)
        ids = codex_history.rollout_ids(plain.name)
        if ids is None or plain in self._files:
            return False
        try:
            meta = codex_history.metadata(plain)
        except OSError:
            return False
        thread = str(meta.get("id") or ids[0]).lower()
        owner = str(meta.get("parent_thread_id") or "").lower()
        root = str(meta.get("session_id") or "").lower()
        # `session_id` names the root outright; older files name only their parent.
        self._files[plain] = (thread, root if owner and root else owner or thread)
        return True

    def _index(self) -> None:
        owners = {thread: owner for thread, owner in self._files.values()}
        by_root: dict[str, list[Path]] = defaultdict(list)
        for path, (thread, _) in self._files.items():
            by_root[self._root(thread, owners)].append(path)
        self._by_root = dict(by_root)

    @staticmethod
    def _root(thread: str, owners: Mapping[str, str]) -> str:
        seen = {thread}
        while (owner := owners.get(thread, thread)) not in seen:
            seen.add(owner)
            thread = owner
        return thread

    def files(self, thread: str) -> list[tuple[Path, str]]:
        """The files of a root conversation with their scope; empty for a subagent."""
        thread = thread.lower()
        return [
            (path, ROOT if self._files[path][0] == thread else SUBAGENT)
            for path in sorted(self._by_root.get(thread, ()), key=lambda item: item.name)
        ]

    def is_child(self, thread: str) -> bool:
        thread = thread.lower()
        return thread not in self._by_root and any(
            known == thread for known, _ in self._files.values()
        )


def _claude_files(path: Path) -> list[tuple[str, Path, str]]:
    found = [("root", path, ROOT)]
    folder = path.with_suffix("") / "subagents"
    if folder.is_dir():
        found += [
            (item.relative_to(folder).as_posix(), item, SUBAGENT)
            for item in sorted(folder.rglob("*.jsonl"))
        ]
    return found


def _physical(path: Path) -> str:
    """What changes when a transcript's bytes do. The size leads because Windows does not
    move the mtime of a file its writer holds open."""
    held = transcript_files.physical(path)
    if held is None:
        raise FileNotFoundError(str(path))
    stat = held.stat()
    return f"{held.suffix}:{stat.st_size}:{stat.st_mtime_ns}"


class UsageMeasurer:
    """Measures one conversation per request. Blocking; holds only the Codex catalog."""

    def __init__(self) -> None:
        self._codex = CodexCatalog()

    def measure(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Read what is new in one conversation, up to `max_bytes`.

        `request`: `backend`, `native_id`, `path`, `files` (`UsageIndexStore.files`) and
        `max_bytes`. The answer is what `UsageIndexStore.apply` commits.
        """
        backend, native_id = str(request["backend"]), str(request["native_id"])
        if backend not in FILE_BACKENDS:
            return self._store_backed(backend, native_id, request["files"])
        path = Path(str(request["path"])) if request["path"] else None
        found = self._files(backend, native_id, path)
        if found is None:
            return {"state": "child", "files": [], "bytes": 0}
        known: Mapping[str, Mapping[str, Any]] = request["files"]
        remaining = int(request["max_bytes"])
        files: list[dict[str, Any]] = []
        total = 0
        partial = False
        problems: list[str] = []
        present = 0
        for name, item, scope in found:
            held = known.get(name) or {}
            try:
                physical = _physical(item)
                present += 1
                cursor = held.get("cursor")
                if physical == held.get("physical") and _current(cursor):
                    continue
                if remaining <= 0:
                    partial = True
                    break
                reading = measure_file(
                    item, backend, scope=scope, cursor=cursor, max_bytes=remaining
                )
            except OSError as exc:
                problems.append(f"{name}: {exc.strerror or type(exc).__name__}")
                continue
            remaining -= reading.bytes_read
            total += reading.bytes_read
            partial = partial or reading.more
            files.append(
                {
                    "name": name,
                    "rows": reading.rows,
                    "cursor": reading.cursor,
                    "replace": reading.replace,
                    # Not yet at the end: an unchanged file must still be read again.
                    "physical": "" if reading.more else physical,
                }
            )
        if not present:
            return {
                "state": "unavailable",
                "files": [],
                "bytes": 0,
                "reason": problems[0] if problems else "no transcript",
            }
        return {
            "state": "partial" if partial else "measured",
            "files": files,
            "bytes": total,
            "reason": "; ".join(problems[:3]),
        }

    def _files(
        self, backend: str, native_id: str, path: Path | None
    ) -> list[tuple[str, Path, str]] | None:
        """Every file of the conversation, or None when it is another one's subagent."""
        dialect = transcript_dialect(backend)
        if dialect == "codex":
            self._codex.refresh(_rollout_home(backend, path))
            files = self._codex.files(native_id)
            if files:
                return [(item.name, item, scope) for item, scope in files]
            if self._codex.is_child(native_id):
                return None
            return [(path.name, path, ROOT)] if path is not None else []
        if path is None:
            return []
        return _claude_files(path) if dialect == "claude" else [("root", path, ROOT)]

    @staticmethod
    def _store_backed(
        backend: str, native_id: str, known: Mapping[str, Mapping[str, Any]]
    ) -> dict[str, Any]:
        """A conversation kept in the harness's own database rather than in a file.

        Read whole whenever its watermark moved: it is one small indexed query.
        """
        harness = HARNESSES[backend]
        if harness.conversation_store_file is None:
            raise ValueError(f"{backend} has neither a transcript file nor a store")
        found = opencode_store.usage_messages(
            harness.data_home() / harness.conversation_store_file, native_id
        )
        if found is None:
            return {"state": "unavailable", "files": [], "bytes": 0, "reason": "not in its store"}
        watermark, messages = found
        held = known.get(STORE_NAME) or {}
        if watermark == held.get("physical") and _current(held.get("cursor")):
            return {"state": "measured", "files": [], "bytes": 0}
        return {
            "state": "measured",
            "bytes": 0,
            "files": [
                {
                    "name": STORE_NAME,
                    "rows": opencode_rows(messages),
                    "cursor": {"version": READER_VERSION},
                    "replace": True,
                    "physical": watermark,
                }
            ],
        }


def _current(cursor: Any) -> bool:
    return isinstance(cursor, dict) and cursor.get("version") == READER_VERSION


def _rollout_home(backend: str, path: Path | None) -> Path:
    for ancestor in path.parents if path is not None else ():
        if ancestor.name in {"sessions", "archived_sessions"}:
            return ancestor.parent
    return HARNESSES[backend].data_home()


# --- the worker's service -------------------------------------------------------------


class UsageService:
    """The worker's `usage` service: one method, `measure`."""

    name = USAGE_SERVICE

    def __init__(self) -> None:
        self._measurer = UsageMeasurer()
        self._lock = asyncio.Lock()

    async def start(self, worker: Worker) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def handle(self, method: str, header: dict[str, Any], payload: bytes) -> Reply:
        if method != "measure":
            raise RequestRefused(f"unknown method {self.name}.{method}")
        async with self._lock:
            return {}, await asyncio.to_thread(self._measure, payload)

    def _measure(self, payload: bytes) -> bytes:
        return json.dumps(
            self._measurer.measure(json.loads(payload)), separators=(",", ":")
        ).encode("utf-8")


# --- the daemon's side ----------------------------------------------------------------


class UsageIndexer:
    """The loop that keeps `UsageIndexStore` current, and history's totals with it."""

    def __init__(
        self,
        store: UsageIndexStore,
        history: HistoryIndex,
        *,
        host_load: Callable[[], Awaitable[HostLoad]] = sample_host_load,
    ) -> None:
        self.store = store
        self._history = history
        self._host_load = host_load
        self._busy_since: float | None = None
        self._worker: Any = None
        self._local = UsageMeasurer()
        # One conversation at a time: two readings of one from the same cursor would
        # both be added.
        self._lock = asyncio.Lock()
        self._started = False
        self.passes = 0
        self.conversations_read = 0
        self.bytes_read = 0
        self.remote_calls = 0
        self.local_calls = 0
        self.failures = 0
        self.history_rows_corrected = 0
        self.last_failure = ""
        self.last_pass_at: float | None = None
        self.last_backlog = 0

    def attach_worker(self, worker: Any) -> None:
        """Read in `worker` (a `WorkerHost`) rather than in this process."""
        self._worker = worker

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        background.start(USAGE_INDEX_LOOP, self._run)

    async def stop(self) -> None:
        if self._started:
            self._started = False
            await background.stop(USAGE_INDEX_LOOP)

    def close(self) -> None:
        self.store.close()

    async def report(
        self, query: UsageQuery, *, admits: Callable[[str, str], bool] | None = None
    ) -> dict[str, Any]:
        """The usage report every caller gets, running sessions brought up to date first."""
        started = time.monotonic()
        current = await self.refresh_running()
        report = await self.store.report(query, admits=admits)
        if not current:
            report["coverage"]["running_sessions_up_to_date"] = False
        log.info(
            "usage report model=%r backend=%r group_by=%s sessions=%s waiting=%s seconds=%.2f",
            query.model,
            query.backend,
            query.group_by,
            report["totals"]["sessions"],
            report["coverage"]["still_being_read"],
            time.monotonic() - started,
        )
        return report

    def status(self) -> dict[str, Any]:
        return {
            "running": self._started,
            "passes": self.passes,
            "last_pass_at": self.last_pass_at,
            "backlog": self.last_backlog,
            "waiting_for_quiet_host": self._busy_since is not None,
            "conversations_read": self.conversations_read,
            "bytes_read": self.bytes_read,
            "remote_calls": self.remote_calls,
            "local_calls": self.local_calls,
            "failures": self.failures,
            "last_failure": self.last_failure,
            "history_rows_corrected": self.history_rows_corrected,
        }

    async def _run(self) -> None:
        while True:
            busy = False
            with background.iteration(USAGE_INDEX_LOOP):
                busy = await self.run_pass()
            await background.pace(
                USAGE_INDEX_LOOP, 1.0 if busy else PASS_INTERVAL_SECONDS, deferrable=True
            )

    async def run_pass(self) -> bool:
        """Read running conversations, then backlog for a while. True to go on at once."""
        if not self._can_read():
            return False
        started = time.monotonic()
        read, size = self.conversations_read, self.bytes_read
        if self.passes % 60 == 0:
            forgotten = await self.store.forget_deleted()
            if forgotten:
                log.info("usage index dropped %d deleted conversation(s)", forgotten)
        candidates = await self.store.candidates()
        for candidate in candidates:
            if candidate.live:
                await self._read(candidate, rest=False)
        backlog = [candidate for candidate in candidates if not candidate.live]
        left = len(backlog)
        waiting = left > 0 and await self._host_is_busy()
        budget_ends = time.monotonic() + PASS_BUDGET_SECONDS
        for candidate in backlog:
            if waiting or time.monotonic() > budget_ends:
                break
            await self._read(candidate, rest=True)
            left -= 1
        self.passes += 1
        self.last_pass_at = time.time()
        self.last_backlog = left
        if self.conversations_read > read:
            log.info(
                "usage index pass conversations=%d bytes=%d waiting=%s seconds=%.1f",
                self.conversations_read - read,
                self.bytes_read - size,
                left,
                time.monotonic() - started,
            )
        return left > 0 and not waiting

    async def _host_is_busy(self) -> bool:
        """Whether the backlog should wait for a quieter host: a long history is tens of
        gigabytes, and none of it is urgent. The rule and its bound are the ones a
        scheduled ccusage refresh follows, so a host that is never idle is still read."""
        reason = host_pressure(await self._host_load())
        now = time.monotonic()
        if reason is None:
            if self._busy_since is not None:
                log.info("usage backlog resumed waited_s=%.0f", now - self._busy_since)
            self._busy_since = None
            return False
        if self._busy_since is None:
            self._busy_since = now
            log.info("usage backlog waits for a quieter host: %s", reason)
        return now - self._busy_since < HOST_MAX_DEFERRAL_SECONDS

    async def refresh_running(self, timeout_seconds: float = REFRESH_TIMEOUT_SECONDS) -> bool:
        """Bring running conversations up to date for a report; whether it finished."""
        if not self._can_read():
            return False
        try:
            async with asyncio.timeout(timeout_seconds):
                for candidate in await self.store.candidates(live_only=True):
                    await self._read(candidate, rest=False)
        except TimeoutError:
            log.info("usage report answered before every running session was re-read")
            return False
        return True

    def _can_read(self) -> bool:
        """In the worker when one is configured, and only there: a restarting worker is
        back in seconds, and reading here would put the work back on the daemon's GIL."""
        return self._worker is None or not self._worker.enabled or bool(self._worker.ready)

    async def _read(self, candidate: Candidate, *, rest: bool) -> None:
        backend, native_id = candidate.backend, candidate.native_id
        try:
            # unsupervised-loop-ok: one conversation, inside the supervised pass
            while True:
                started = time.monotonic()
                async with self._lock:
                    reading = await self._measure(candidate)
                    await self.store.apply(backend, native_id, reading)
                self.bytes_read += int(reading["bytes"])
                if rest:
                    await asyncio.sleep((time.monotonic() - started) * BACKLOG_REST_RATIO)
                if reading["state"] != "partial":
                    break
            self.conversations_read += 1
            if reading["state"] == "measured" and not candidate.live:
                await self._correct_history(backend, native_id)
        except (OSError, RemoteError, ValueError, KeyError) as exc:
            self.failures += 1
            self.last_failure = f"{backend}:{native_id}: {type(exc).__name__}: {exc}"
            log.warning(
                "usage index could not read conversation backend=%s native_id=%s",
                backend,
                native_id,
                exc_info=True,
            )

    async def _measure(self, candidate: Candidate) -> dict[str, Any]:
        request = {
            "backend": candidate.backend,
            "native_id": candidate.native_id,
            "path": candidate.transcript_path,
            "files": await self.store.files(candidate.backend, candidate.native_id),
            "max_bytes": CALL_BYTES,
        }
        if self._worker is None or not self._worker.enabled:
            self.local_calls += 1
            return await asyncio.to_thread(self._local.measure, request)
        self.remote_calls += 1
        _, body = await self._worker.call(
            USAGE_SERVICE,
            "measure",
            payload=json.dumps(request, separators=(",", ":")).encode("utf-8"),
            timeout_seconds=CALL_TIMEOUT_SECONDS,
        )
        reading: dict[str, Any] = json.loads(body)
        return reading

    async def _correct_history(self, backend: str, native_id: str) -> None:
        """State the measured totals on the conversation's ended history rows.

        A live session's observer keeps its own row current; once it ends, the row says
        what the transcript says, which also covers a resumed Codex conversation whose
        counter restarted with its new file. Only where that row means the same thing by
        `tokens_in`; the other harnesses' rows keep what their CLI reports.
        """
        if transcript_dialect(backend) not in WHOLE_PROMPT_DIALECTS:
            return
        totals = await self.store.root_totals(backend, native_id)
        if totals is None:
            return
        changed = await self._history.apply_measured_usage(
            backend,
            native_id,
            tokens_in=totals.tokens_in,
            tokens_out=totals.tokens_out,
            tokens_cache_read=totals.tokens_cache_read,
            tokens_cache_write=totals.tokens_cache_write,
        )
        self.history_rows_corrected += changed


__all__ = [
    "USAGE_INDEX_LOOP",
    "USAGE_SERVICE",
    "CodexCatalog",
    "UsageIndexer",
    "UsageMeasurer",
    "UsageService",
]
