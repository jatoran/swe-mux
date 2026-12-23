from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import signal
import sys
import time
from collections.abc import Awaitable, Callable, Collection
from contextlib import suppress
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from . import process_priority
from .background_tasks import background
from .errors import NotFound
from .framed_ipc import RemoteError
from .host_metrics import process_exited, windows_image_pids
from .preview_pages import PageMark, PreviewPages, loopback_entry
from .process_fingerprint import command_hash, process_identity
from .ui_messages import ui_message

# The worker process imports this module to sample processes, so everything only
# the daemon half needs - the session model, the event bus, aiohttp for preview
# probes - is imported where it is used or for type checking only. Importing
# `session` here would load seventy modules into a worker that needs none of them.
if TYPE_CHECKING:
    from .event_bus import EventBus
    from .preview_store import PreviewStore
    from .session import Session, SessionManager

try:
    import psutil
except ImportError:  # pragma: no cover - diagnostics cover an unsynchronized dev venv
    psutil = None

log = logging.getLogger(__name__)

PROCESS_INSPECTOR_LOOP = "process-inspector"
PROCESS_ATTRIBUTION_VERSION = 2
#: How long startup waits before leaving the first pass to the background loop.
STARTUP_WORKER_WAIT_SECONDS = 30.0
#: One acknowledged slice at a time, well below both framed IPC's 16 MiB
#: unwritten limit and its 64 MiB receive cap, even on a slow host.
PROCESS_LOAD_CHUNK_BYTES = 1024 * 1024
# Creation times round-trip through float seconds on both sides; the existing
# ownership re-check uses the same tolerance.
_CREATE_TIME_TOLERANCE_SECONDS = 0.01
MAX_PROCESSES_PER_SESSION = 256
ENDED_RETENTION_SECONDS = 24 * 60 * 60.0
# How long a detected preview outlives its listener. Dev servers rebind constantly
# (a restart closes and reopens the socket), so a preview must survive that gap
# rather than vanish on every reload; a server that is actually stopped is reaped
# once the gap exceeds this.
PREVIEW_LISTENER_GRACE_SECONDS = 20.0
PREVIEW_PROBE_INITIAL_RETRY_SECONDS = 5.0
PREVIEW_PROBE_MAX_RETRY_SECONDS = 300.0
PREVIEW_PROBE_CONCURRENCY = 8
PREVIEW_PROBE_PREFIX_BYTES = 4096
HIGH_MEMORY_BYTES = 2 * 1024 * 1024 * 1024
NO_OUTPUT_SECONDS = 300.0
# Constructing a psutil.Process is the single most expensive operation in a sampling
# pass (~10-16ms each on Windows, because identity validation queries the process a
# second time). Reconstructing one per descendant per tick cost ~900ms every 5s, which
# is mostly GIL-held C work: it starved the event loop and showed up as terminal input
# that lags and then catches up. Handles are therefore cached across passes and only
# the two genuinely per-tick attributes are re-read. Identity safety is preserved by
# other means -- see _sample_handle and _owned_live.
MAX_HANDLE_CACHE = 4096
# How many unread loopback listeners one pass may read the environment of. Each read
# constructs a handle (the cost above) plus one remote-PEB read, and its verdict is
# kept for the process's life, so the bound matters only on a daemon's first pass over
# a host full of listeners: the rest are read on the passes after it.
MAX_INHERITED_READS_PER_PASS = 16
# How many new loopback listeners one pass may read the lineage of, and how far up
# it reads. A walk constructs a handle and reads a command line per ancestor, but
# ancestors are shared - one Playwright run's servers all sit under one runner - so
# a pass memoizes them, and each verdict is kept for its process's life. A listener
# over the budget is held back from preview detection until a later pass reads it.
MAX_TEST_RUNNER_WALKS_PER_PASS = 32
MAX_TEST_RUNNER_DEPTH = 12
# `swe-mux.exe -m swe_mux.<module>` is a helper an agent session spawned inside its
# own tree -- hook_client runs on every PreToolUse/PostToolUse. It shares the app's
# image with the shell and the daemon and must stay session-owned, so the image test
# below excludes it. `packaging/redeploy_desktop.py` draws exactly the same line
# before killing anything, for the same reason.
HELPER_MODULE_FLAG = "-m"
HELPER_MODULE_PREFIX = "swe_mux."
# How far up the parent chain an infrastructure ancestor is looked for. The real
# depth is one (shell -> daemon); the bound is here so a corrupt parent map cannot
# make this walk unbounded.
MAX_INFRASTRUCTURE_ANCESTORS = 8
# How often the machine is scanned for processes running our own image. Attribution
# never waits on this -- a claim is tested directly, on the pid being claimed -- so
# the scan exists only to *enumerate* swe-mux for the runtime footer, where a shell
# the daemon has no live link to would otherwise be reported as nothing at all.
# Constructing a psutil.Process is the most expensive operation in this file, so a
# whole-machine pass is priced accordingly: once a minute against a long-lived shell,
# not once per five-second tick.
OWN_IMAGE_SCAN_SECONDS = 60.0
PREVIEW_LOOPBACK_HOSTS = {"127.0.0.1", "::1"}
# A wildcard bind means "every local interface", which necessarily includes loopback:
# a server on 0.0.0.0:5173 really is reachable at 127.0.0.1:5173. Most dev servers
# bind the wildcard by default, so report those listeners at their loopback address.
# This deliberately does not relax PREVIEW_LOOPBACK_HOSTS above: the address the
# bridge dials stays a literal loopback one. A bind to a single non-loopback address
# is left alone, because it genuinely is not reachable on loopback.
WILDCARD_LOOPBACK_HOSTS = {"0.0.0.0": "127.0.0.1", "::": "::1", "::ffff:0.0.0.0": "127.0.0.1"}
LISTENER_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}
# How long one answer to "which process accepts a connection on this shared port"
# is reused while the set of listening processes is unchanged. The answer costs a
# TCP connection to the contested server plus one socket-table read, and the
# preview list that asks for it is polled; the listener set changing (one of them
# exits, a new one binds) invalidates it immediately regardless.
PORT_CONFLICT_RECHECK_SECONDS = 15.0
PORT_CONFLICT_CONNECT_TIMEOUT_SECONDS = 0.5
# `localhost` is a name, not an address, and it names both loopback families: a
# browser handed `http://localhost:5173/` tries ::1 and 127.0.0.1 and uses whichever
# answers. A preview dials one literal address, so a link naming `localhost` is
# resolved to the one actually serving that port, in this order of preference. The
# order breaks a tie (a server bound on both) and is the answer when nothing is found,
# which is what every `localhost` link resolved to before (2026-12-06): Vite on
# Windows binds `localhost` as ::1 only, so its printed link became a preview of
# 127.0.0.1, where nothing listens, and opened blank.
LOCALHOST_PREVIEW_HOSTS = ("127.0.0.1", "::1")
# A listener's command line as a port conflict reports it. Enough to recognise a
# server by its program and arguments without shipping a whole environment dump.
PORT_CONFLICT_COMMAND_CHARS = 400


def own_executable() -> str | None:
    """The executable file identifying swe-mux itself, when there is one.

    Only the frozen desktop app has one. Its shell, its daemon and its
    `--daemon-child` successors are all the *same file* on disk, which makes an
    exact path match a statement about identity rather than about a name: nothing
    else on the machine is running `dist/swe-mux/swe-mux.exe`.

    Running from source there is deliberately no such file. `sys.executable` is
    then the venv's `python.exe`, which every agent-spawned Python on the machine
    also runs, and reserving on that would strip real session processes out of the
    fleet. A dev daemon therefore keeps to the descendant walk alone.
    """
    if not bool(getattr(sys, "frozen", False)):
        return None
    try:
        return str(Path(sys.executable).resolve())
    except (OSError, ValueError):  # pragma: no cover - resolve() on a live exe
        return None


def is_session_helper_command(command: str) -> bool:
    """Whether `command` is the app image re-invoked as a session-owned helper."""
    parts = command.split()
    return any(
        flag == HELPER_MODULE_FLAG and module.startswith(HELPER_MODULE_PREFIX)
        for flag, module in zip(parts, parts[1:], strict=False)
    )


def listener_record(host: str, port: int) -> dict[str, Any]:
    """Describe one listening socket at the address a client can actually reach."""
    resolved = WILDCARD_LOOPBACK_HOSTS.get(host, host)
    return {
        "host": resolved,
        "port": port,
        "loopback": resolved in LISTENER_LOOPBACK_HOSTS,
        "url": f"http://{'[' + resolved + ']' if ':' in resolved else resolved}:{port}/",
    }


def index_listeners(conn_map: dict[int, list[Any]]) -> dict[tuple[str, int], frozenset[int]]:
    """Every listening ``(host, port)`` on the machine and the processes bound to it.

    Keyed at the address a client dials, exactly as `listener_record` reports it, so a
    wildcard bind and a loopback bind of the same port land on the same key. Two
    distinct processes under one key is a *shared port*: Windows lets a socket with
    ``SO_REUSEADDR`` - which every Python standard-library server sets - bind a port
    another process already holds, silently, and the kernel then hands each new
    connection to one of them. A server started second on such a port starts cleanly
    and never receives a request.
    """
    listening = getattr(psutil, "CONN_LISTEN", "LISTEN")
    index: dict[tuple[str, int], set[int]] = {}
    for pid, connections in conn_map.items():
        for connection in connections:
            if connection.status != listening or not connection.laddr:
                continue
            record = listener_record(str(connection.laddr.ip), int(connection.laddr.port))
            index.setdefault((record["host"], record["port"]), set()).add(pid)
    return {key: frozenset(pids) for key, pids in index.items()}


def _server_side_pid(host: str, port: int, client_port: int) -> int | None:
    """The process holding the accepted end of our own connection to ``host:port``.

    The connection table names the owner of the server-side socket, which is the
    process whose listener the kernel chose - the only direct evidence of who a
    client of a shared port is actually talking to. Unprivileged Linux and macOS
    report no pid for another user's socket, which reads as unknown, never as an
    answer.
    """
    if psutil is None:
        return None
    try:
        rows = psutil.net_connections(kind="tcp6" if ":" in host else "tcp4")
    except (psutil.AccessDenied, psutil.NoSuchProcess, OSError):
        return None
    for row in rows:
        if (
            row.laddr
            and row.raddr
            and int(row.laddr.port) == port
            and int(row.raddr.port) == client_port
            and row.pid
        ):
            return int(row.pid)
    return None


async def loopback_accepts(host: str, port: int) -> bool:
    """Whether ``host:port`` accepts a TCP connection. Nothing is sent."""
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), PORT_CONFLICT_CONNECT_TIMEOUT_SECONDS
        )
    except (OSError, TimeoutError):
        return False
    writer.close()
    with suppress(OSError, ConnectionError):
        await writer.wait_closed()
    return True


async def probe_listener_answerer(host: str, port: int) -> int | None:
    """Open one connection to ``host:port`` and report which process accepted it.

    Nothing is sent: the connection exists only so the socket table has a
    server-side row to read, and it is closed immediately. ``None`` when the port
    does not accept or the table cannot name the owner.
    """
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), PORT_CONFLICT_CONNECT_TIMEOUT_SECONDS
        )
    except (OSError, TimeoutError):
        return None
    try:
        sockname = writer.get_extra_info("sockname")
        client_port = int(sockname[1]) if sockname else 0
        if not client_port:
            return None
        return await asyncio.to_thread(_server_side_pid, host, port, client_port)
    finally:
        writer.close()
        with suppress(OSError, ConnectionError):
            await writer.wait_closed()


@dataclass(slots=True)
class OwnedProcess:
    pid: int
    parent_pid: int | None
    session_id: str
    executable: str
    command: str
    started_at: float | None
    exited_at: float | None
    cpu_pct: float
    memory_bytes: int
    listeners: list[dict[str, Any]]
    conditions: list[str]
    connections: list[dict[str, Any]] = field(default_factory=list)
    project_id: str | None = None
    agent_run_id: str | None = None
    identity_id: str | None = None
    command_hash: str = ""
    parent_lineage: list[dict[str, Any]] = field(default_factory=list)
    job_assignment: str = "unknown"
    evidence_state: str = "active"
    evidence_reason: str = "live_descendant_fingerprint_match"
    confidence: str = "high"
    first_seen: float | None = None
    last_seen: float | None = None
    last_verified_at: float | None = None
    exit_evidence: str | None = None
    inaccessible_count: int = 0
    startup_revalidated: bool = False
    # Stable ownership provenance. Evidence state/reason may change as a process
    # leaves the current walk; these fields preserve how ownership was last
    # established instead of overwriting the forensic answer with "escaped".
    attribution_version: int = PROCESS_ATTRIBUTION_VERSION
    attribution_source: str = "parent_walk"
    last_attributed_at: float | None = None
    last_job_confirmed_at: float | None = None
    # When the owning session was first observed to have ended. Stamped once so the
    # orphan grace measures from that moment; deriving it from last_seen could never
    # elapse, because last_seen is refreshed on every pass.
    root_ended_at: float | None = None
    # The test runner this process was started under (`"playwright"`, `"pytest"`...),
    # `""` when its lineage was read and holds none, and `None` while it has not been
    # read. Decided once, while the process holds a loopback listener, and carried for
    # the rest of its life: a fixture server routinely outlives the runner that
    # started it, and from then on nothing above it says what it was
    # (`ProcessInspector._classify_test_runners`).
    test_runner: str | None = None

    def snapshot(self) -> dict[str, Any]:
        """Every field plus `server_eligible`, with the nested lists copied.

        Not `dataclasses.asdict`: that walks every nested value generically, and over
        a fleet's retained processes it was the largest single cost on the event loop
        - about three quarters of its busy time, in multi-second blocks, measured with
        7,484 retained processes on 2026-09-24. The nested values are lists of flat
        dicts and a list of strings, so copying one level deep yields the same value
        `asdict` did (`test_process_observation_persistence.py` asserts the equality).
        """
        result = {name: getattr(self, name) for name in _OWNED_PROCESS_FIELDS}
        for name in _OWNED_PROCESS_LIST_FIELDS:
            result[name] = [dict(item) if isinstance(item, dict) else item for item in result[name]]
        result["server_eligible"] = self.server_eligible()
        result["test_runner_pending"] = self.test_runner_pending()
        return result

    def test_runner_pending(self) -> bool:
        """Whether this process serves loopback and its lineage is still unread.

        Preview detection holds such a listener back for a pass rather than probing
        it, because a listener probed before its lineage is read would be listed as a
        page even when a test runner started it - the one outcome the classification
        exists to prevent.
        """
        return (
            self.test_runner is None
            and self.exited_at is None
            and any(item.get("loopback") is True for item in self.listeners)
        )

    def observation(self) -> dict[str, Any]:
        """The durable projection `record_process_observations` writes, and nothing more."""
        result = {name: getattr(self, name) for name in _OBSERVATION_FIELDS}
        result["parent_lineage"] = [dict(item) for item in self.parent_lineage]
        return result

    def observation_fingerprint(self) -> tuple[Any, ...]:
        """Equal exactly when `observation()` would write the same row again."""
        return (
            *(getattr(self, name) for name in _OBSERVATION_SCALAR_FIELDS),
            tuple(tuple(sorted(item.items())) for item in self.parent_lineage),
        )

    def server_eligible(self) -> bool:
        """Whether listeners may be presented as servers owned by this session."""
        return (
            self.exited_at is None
            and self.attribution_version >= PROCESS_ATTRIBUTION_VERSION
            and self.attribution_source
            in {"session_root", "parent_walk", "job_membership", "inherited_environment"}
            and self.evidence_state in {"active", "escaped", "suspected_orphan"}
        )


_OWNED_PROCESS_FIELDS: tuple[str, ...] = tuple(item.name for item in fields(OwnedProcess))
_OWNED_PROCESS_FIELD_SET = frozenset(_OWNED_PROCESS_FIELDS)
_OWNED_PROCESS_LIST_FIELDS = ("listeners", "conditions", "connections", "parent_lineage")
#: What `OperationalTelemetryStore.record_process_observations` reads. CPU, memory,
#: listeners and connections are live readings, not evidence, and are not persisted.
_OBSERVATION_SCALAR_FIELDS = (
    "pid",
    "parent_pid",
    "session_id",
    "executable",
    "command",
    "started_at",
    "exited_at",
    "project_id",
    "agent_run_id",
    "identity_id",
    "command_hash",
    "job_assignment",
    "evidence_state",
    "evidence_reason",
    "confidence",
    "first_seen",
    "last_seen",
    "last_verified_at",
    "exit_evidence",
    "inaccessible_count",
    "startup_revalidated",
    "attribution_version",
    "attribution_source",
    "last_attributed_at",
    "last_job_confirmed_at",
)
_OBSERVATION_FIELDS = (*_OBSERVATION_SCALAR_FIELDS, "parent_lineage")
#: A retained process's identity: pid plus creation time.
_ProcessKey = tuple[int, float]

# --- the worker wire ------------------------------------------------------------
#
# With a worker process attached (`attach_worker`, `DAEMON_LOAD_ISOLATION.md` item
# 20) the sampling pass runs there, on an instance of this same class, and the
# daemon keeps `owned` as a mirror updated from deltas. These are the shapes that
# cross: an owned process is all of its fields, the listen index is a list of
# `[host, port, pids]`, and a session is the eight record fields the pass reads.
# `process_service.encode_delta` writes the delta `_decode_delta` reads; a key is
# `[pid, started_at]`, and a process the daemon already holds arrives as a patch
# of the fields that changed, because a live process's command line - most of its
# bytes - never does.

#: The `SessionRecord` fields a sampling pass reads, and nothing else.
SESSION_FACT_FIELDS = (
    "id",
    "pid",
    "state",
    "root_started_at",
    "project_id",
    "agent_run_id",
    "process_job_assignment",
    "last_activity_ts",
)


def owned_to_wire(item: OwnedProcess) -> dict[str, Any]:
    """Every field of an owned process, nested lists copied, ready for JSON."""
    result = {name: getattr(item, name) for name in _OWNED_PROCESS_FIELDS}
    for name in _OWNED_PROCESS_LIST_FIELDS:
        result[name] = [dict(entry) if isinstance(entry, dict) else entry for entry in result[name]]
    return result


def owned_from_wire(record: dict[str, Any]) -> OwnedProcess:
    """The inverse of `owned_to_wire`; a field the sender did not know keeps its default."""
    return OwnedProcess(**{name: record[name] for name in _OWNED_PROCESS_FIELDS if name in record})


def owned_key(item: OwnedProcess) -> _ProcessKey:
    return (item.pid, float(item.started_at or 0.0))


def session_facts(session: Any) -> dict[str, Any]:
    """What a sampling pass needs to know about one session, as plain data."""
    record = session.record
    return {name: getattr(record, name, None) for name in SESSION_FACT_FIELDS}


def listen_index_to_wire(index: dict[tuple[str, int], frozenset[int]]) -> list[list[Any]]:
    return [[host, port, sorted(pids)] for (host, port), pids in index.items()]


def _decode_delta(payload: bytes) -> dict[str, Any]:
    """A worker pass's reply, decoded off the loop into what `_apply_delta` applies.

    Run in a thread: a fleet's live processes all change every pass (their CPU and
    memory move), so this is a few hundred records of JSON and the objects built
    from them, which is exactly the kind of work the worker exists to keep off the
    event loop.
    """
    data = json.loads(payload) if payload else {}
    upserts: list[tuple[_ProcessKey, OwnedProcess]] = []
    for record in data.get("upserts") or []:
        item = owned_from_wire(record)
        upserts.append((owned_key(item), item))
    patches: list[tuple[_ProcessKey, dict[str, Any]]] = [
        ((int(pid), float(started)), changed)
        for pid, started, changed in data.get("patches") or []
        if isinstance(changed, dict)
    ]
    removed = [(int(pid), float(started)) for pid, started in data.get("removed") or []]
    listen_index = {
        (str(host), int(port)): frozenset(int(pid) for pid in pids)
        for host, port, pids in data.get("listen_index") or []
    }
    resources = data.get("daemon_resources")
    diagnostics = data.get("diagnostics")
    priority = data.get("priority")
    return {
        "upserts": upserts,
        "patches": patches,
        "removed": removed,
        "daemon_resources": resources if isinstance(resources, dict) else {},
        "listen_index": listen_index,
        "system_cpu_pct": data.get("system_cpu_pct"),
        # Absent when unchanged since the last delta: the list is bounded but sent
        # whole, and it changes far less often than every pass.
        "diagnostics": list(diagnostics) if isinstance(diagnostics, list) else None,
        "priority": priority if isinstance(priority, dict) else None,
    }


class ProcessInspector:
    def __init__(
        self,
        sessions: SessionManager,
        events: EventBus,
        cadence: float = 5.0,
        *,
        telemetry: Any | None = None,
        orphan_grace_seconds: float = 15.0,
        session_priority: str = "normal",
    ) -> None:
        self.sessions = sessions
        self.events = events
        self.cadence = cadence
        self.telemetry = telemetry
        self.orphan_grace_seconds = orphan_grace_seconds
        # Scheduling class every session-owned process is held at or below
        # (process_priority.py). Enforced on the walk rather than only at spawn,
        # because a child can raise itself and a session adopted from a previous
        # daemon was spawned before the policy existed. "normal" turns it off.
        self.session_priority = session_priority
        self._priority_lowered_total = 0
        self._priority_denied: set[int] = set()
        self._priority_last_pass = 0
        # pid -> (parent pid when read, creation time, inherited MUX_SESSION_ID or
        # None) for every loopback listener outside the session trees, read once per
        # process life (`_collect_inherited`). Rebuilt each pass from the pids still
        # listening, so it is bounded by the host's listeners.
        self._inherited: dict[int, tuple[int | None, float, str | None]] = {}
        # Which process is "the daemon" to the pass. Its own pid in the daemon; the
        # daemon's pid when this instance runs in the worker process (`process_service`).
        self.daemon_pid_override: int | None = None
        # The worker process the pass runs in, when one is attached (`attach_worker`).
        self._worker: Any | None = None
        # The terminal gateway host (`attach_gateway`), whose `pid` is infrastructure.
        self._gateway: Any | None = None
        # The worker incarnation whose sampler holds this mirror, or None when the
        # mirror changed here (a restore, a pass run in-process) and must be loaded
        # into the worker before its next pass.
        self._synced_generation: int | None = None
        self._startup_pending = False
        # The worker's last priority report, which `priority_stats` answers with.
        self._remote_priority: dict[str, Any] | None = None
        self._sampling: dict[str, Any] = {
            "remote_passes": 0,
            "local_passes": 0,
            "remote_failures": 0,
            "deferred_passes": 0,
            "consecutive_deferrals": 0,
            "loads": 0,
            "last_load_bytes": 0,
            "last_load_chunks": 0,
            "last_remote_seconds": None,
            "last_delta_bytes": 0,
            "last_upserts": 0,
            "last_patches": 0,
            "last_failure": "",
        }
        self.owned: dict[tuple[int, float], OwnedProcess] = {}
        self._task: asyncio.Task[None] | None = None
        self._listeners: set[tuple[str, int, str]] = set()
        self._cpu_samples: dict[tuple[int, float], tuple[float, float]] = {}
        self._system_cpu_times: tuple[float, float] | None = None
        self._system_cpu_pct: float | None = None
        self._sample_lock = asyncio.Lock()
        self._last_collect = 0.0
        self._last_persist = 0.0
        # What each retained process last wrote to `process_evidence`, so a persist
        # writes only rows that changed. An exited process stops changing, and the
        # retained set is mostly those (7,377 of 7,484 when measured), so rewriting
        # all of them every pass was pure cost.
        self._persisted: dict[tuple[int, float], tuple[Any, ...]] = {}
        # Live psutil.Process handles reused across passes, keyed by pid.
        self._handles: dict[int, tuple[Any, int]] = {}
        # (name, command, command_hash) per pid. A live process never renames itself and
        # its command line is fixed at exec, so this is read once per handle rather than
        # per pass; cmdline() is a remote-PEB read and was ~40% of the per-process cost.
        self._static: dict[int, tuple[str, str, str]] = {}
        # The executable this daemon is running, when that identifies swe-mux itself,
        # and the per-pid answer to "is this that same file, run as infrastructure".
        # Reading exe() is a remote handle open, so it is cached like the rest of a
        # process's fixed identity: a live pid never changes its image.
        self._own_executable = own_executable()
        self._own_image: dict[int, bool] = {}
        self._own_image_pids: set[int] = set()
        self._own_image_scanned_at = 0.0
        # pid -> child pids, rebuilt once per pass from a single system-wide parent map.
        self._children_by_pid: dict[int, list[int]] = {}
        # pid -> parent pid from that same map, used to detect pid reuse for free.
        self._parents: dict[int, int] = {}
        # session_id -> pids in that session's Win32 job, refreshed before each
        # collection. Reaches detached descendants the parent walk cannot; see
        # _tree_handles and SessionManager.job_process_ids.
        self._job_pids: dict[str, list[int]] = {}
        # (host, port) -> every process listening there, machine-wide, from the same
        # socket table the pass already reads. Session attribution only ever looks
        # at a session's own processes, so without this a foreign server holding the
        # same port as a session's server - the one that actually answers - was
        # invisible to everything that decides what a Preview shows.
        self._listen_index: dict[tuple[str, int], frozenset[int]] = {}
        # (host, port) -> (listener set, monotonic time, answering pid) for the last
        # answerer probe of a shared port; see PORT_CONFLICT_RECHECK_SECONDS.
        self._answerers: dict[tuple[str, int], tuple[frozenset[int], float, int | None]] = {}
        # Bounded, deduplicated diagnostics for ownership decisions. These are
        # intentionally command-free and also go to the durable rolling daemon log.
        self._ownership_diagnostics: list[dict[str, Any]] = []
        self._ownership_diagnostic_keys: set[tuple[Any, ...]] = set()
        self._daemon_resources: dict[str, Any] = {
            "pid": self._daemon_pid(),
            "processes": 0,
            "cpu_pct": 0.0,
            "memory_bytes": 0,
            "listeners": 0,
            "connections": 0,
            "members": [],
        }

    async def restore(self) -> None:
        """Load bounded durable fingerprints before startup revalidation."""
        if self.telemetry is None:
            return
        for item in await self.telemetry.process_candidates():
            started = float(item.get("creation_time") or 0)
            if not started:
                continue
            # An already-exited fingerprint can never become live again, and its
            # durable record stays in process_evidence regardless. Restoring it
            # would only republish a previous daemon run's dead processes into
            # the live fleet. Only candidates that might still be running are
            # worth revalidating.
            if item.get("exited_at"):
                continue
            process = OwnedProcess(
                pid=int(item["pid"]),
                parent_pid=item.get("parent_pid"),
                session_id=str(item["session_id"]),
                executable=str(item.get("executable") or "unavailable"),
                command="",
                started_at=started,
                exited_at=item.get("exited_at"),
                cpu_pct=0,
                memory_bytes=0,
                listeners=[],
                conditions=[],
                project_id=item.get("project_id"),
                agent_run_id=item.get("agent_run_id"),
                identity_id=str(item["identity_id"]),
                command_hash=str(item.get("command_hash") or ""),
                parent_lineage=list(item.get("parent_lineage") or []),
                job_assignment=str(item.get("job_assignment") or "unknown"),
                evidence_state=str(item.get("state") or "stale"),
                evidence_reason=str(item.get("reason") or "restored_evidence"),
                confidence=str(item.get("confidence") or "low"),
                first_seen=item.get("first_seen"),
                last_seen=item.get("last_seen"),
                last_verified_at=item.get("last_verified_at"),
                exit_evidence=item.get("exit_evidence"),
                inaccessible_count=int(item.get("inaccessible_count") or 0),
                attribution_version=int(item.get("attribution_version") or 1),
                attribution_source=str(item.get("attribution_source") or "legacy"),
                last_attributed_at=item.get("last_attributed_at"),
                last_job_confirmed_at=item.get("last_job_confirmed_at"),
            )
            key = (process.pid, started)
            existing = self.owned.get(key)
            if existing is None or float(process.last_seen or 0) > float(existing.last_seen or 0):
                self.owned[key] = process
        # The mirror changed here, so a worker that already loaded it holds less.
        self._synced_generation = None
        if self.available:
            # The startup pass is the cold one - a full sweep measured at 20.7 s on a
            # 482-process host - and the whole point of the worker is that it is not
            # paid on this interpreter. This runs in a deferred task, so waiting for
            # the worker costs the start nothing. A later pass can retry startup.
            worker = self._worker
            if worker is not None and getattr(worker, "enabled", False):
                await worker.wait_ready(STARTUP_WORKER_WAIT_SECONDS)
            await self.reconcile(startup=True)

    @property
    def available(self) -> bool:
        return psutil is not None

    def _daemon_pid(self) -> int:
        """The daemon's pid: this process's, unless this instance samples for it elsewhere."""
        override = self.daemon_pid_override
        return override if override is not None else os.getpid()

    def _diagnose_once(
        self,
        kind: str,
        key: tuple[Any, ...],
        *,
        level: int = logging.WARNING,
        **detail: Any,
    ) -> None:
        diagnostic_key = (kind, *key)
        if diagnostic_key in self._ownership_diagnostic_keys:
            return
        if len(self._ownership_diagnostic_keys) >= 1024:
            self._ownership_diagnostic_keys.clear()
        self._ownership_diagnostic_keys.add(diagnostic_key)
        entry = {"ts": time.time(), "kind": kind, **detail}
        self._ownership_diagnostics.append(entry)
        self._ownership_diagnostics = self._ownership_diagnostics[-100:]
        fields = " ".join(f"{name}={value}" for name, value in detail.items())
        log.log(level, "process ownership diagnostic kind=%s %s", kind, fields)

    def start(self) -> None:
        self._task = background.start(PROCESS_INSPECTOR_LOOP, self._run)

    async def stop(self) -> None:
        await background.stop(PROCESS_INSPECTOR_LOOP)
        self._task = None

    async def _run(self) -> None:
        while True:
            await background.pace(PROCESS_INSPECTOR_LOOP, self.cadence, deferrable=True)
            with background.iteration(PROCESS_INSPECTOR_LOOP):
                await self.reconcile()

    async def _refresh_job_pids(self) -> None:
        """Re-read per-session job membership before a collection pass.

        Kept off the sampling thread because the supervisor-owned half is an
        RPC. One request per pass covers every session, so this does not scale
        with fleet size; a failure leaves the previous map in place rather than
        blanking attribution on a single dropped response.
        """
        source = getattr(self.sessions, "job_process_ids", None)
        if source is None:
            return
        try:
            self._job_pids = await source()
        except Exception:  # noqa: BLE001 - attribution must never break sampling
            log.debug("job pid refresh failed; keeping previous map", exc_info=True)

    async def reconcile(self, *, startup: bool = False) -> None:
        if psutil is None:
            return
        await self._refresh_job_pids()
        async with self._sample_lock:
            if not await self._sample_pass(startup=startup, prune=True):
                return  # No fresh evidence to publish or persist.
        now = time.time()
        # Escaped processes with current provenance remain owned. They are absent
        # from the downward walk by definition, but their live listener must agree
        # across the API, event stream, and Preview lifetime logic.
        snapshots = [
            item
            for item in self.owned.values()
            if item.exited_at is None and item.attribution_version >= PROCESS_ATTRIBUTION_VERSION
        ]
        previous_listeners = self._listeners
        current_listeners = {
            (process.session_id, int(listener["port"]), str(listener["host"]))
            for process in snapshots
            if process.server_eligible()
            for listener in process.listeners
        }
        self._listeners = current_listeners
        for session_id, port, host in current_listeners - previous_listeners:
            await self.events.emit(
                "listener_detected",
                session_id=session_id,
                source="process",
                host=host,
                port=port,
            )
        for session_id, port, host in previous_listeners - current_listeners:
            await self.events.emit(
                "listener_closed",
                session_id=session_id,
                source="process",
                host=host,
                port=port,
            )
        self._fast_clear_background_annotations(snapshots, now)
        if self.telemetry is not None and (
            startup or now - self._last_persist >= max(10.0, self.cadence * 2)
        ):
            await self._persist_observations()
            self._last_persist = now

    async def _persist_observations(self) -> None:
        """Write the retained processes whose durable row changed since the last write.

        The projection is built in a worker thread under the sample lock, so the
        event loop never serializes the retained set and a collection pass cannot
        mutate a process halfway through being read. The written fingerprints are
        committed only after the store accepted the rows, so a failed write is
        retried in full on the next pass rather than silently skipped.
        """
        assert self.telemetry is not None
        async with self._sample_lock:
            rows, written, retained = await asyncio.to_thread(self._changed_observations)
        if rows:
            await self.telemetry.record_process_observations(rows)
        persisted = {key: value for key, value in self._persisted.items() if key in retained}
        persisted.update(written)
        self._persisted = persisted
        log.debug("process observations persisted changed=%d retained=%d", len(rows), len(retained))

    def _changed_observations(
        self,
    ) -> tuple[list[dict[str, Any]], dict[_ProcessKey, tuple[Any, ...]], set[_ProcessKey]]:
        rows: list[dict[str, Any]] = []
        written: dict[_ProcessKey, tuple[Any, ...]] = {}
        retained: set[_ProcessKey] = set()
        persisted = self._persisted
        for key, process in list(self.owned.items()):
            retained.add(key)
            fingerprint = process.observation_fingerprint()
            if persisted.get(key) == fingerprint:
                continue
            rows.append(process.observation())
            written[key] = fingerprint
        return rows, written, retained

    def infrastructure_loopback_ports(self) -> frozenset[int]:
        """Loopback ports swe-mux's own processes listen on, as of the last sample.

        The supervisor's RPC port and the desktop shell's optional WebView2 debugging
        port live here beside the daemon's own; `PreviewRegistry` refuses all of them
        as Preview destinations.
        """
        ports: set[int] = set()
        for member in self._daemon_resources.get("members") or []:
            for listener in member.get("listeners") or []:
                if listener.get("loopback") is True:
                    with suppress(TypeError, ValueError):
                        ports.add(int(listener["port"]))
        return frozenset(ports)

    def live_listeners(self) -> set[tuple[str, int, str]]:
        """`(session_id, port, host)` for every listener seen by the last reconcile."""
        return set(self._listeners)

    def listener_pids(self, host: str, port: int) -> frozenset[int]:
        """Every process listening at ``host:port`` machine-wide, as of the last sample."""
        return self._listen_index.get((host, port), frozenset())

    async def port_conflict(
        self, host: str, port: int, *, session_id: str
    ) -> dict[str, Any] | None:
        """Describe a port more than one process is listening on, or ``None``.

        ``session_id`` is the session a Preview of this port believes it is showing;
        each listener says whether it belongs to that session, and the answer says
        whether the process that actually accepted a probe connection does. That
        last fact is the one a reader needs: a Preview whose owner's server never
        receives a request renders whatever the other process serves, with nothing
        on screen to say it is not the application they launched.
        """
        pids = self.listener_pids(host, port)
        if len(pids) < 2:
            self._answerers.pop((host, port), None)
            return None
        if self._worker_synced():
            # The answerer probe reads the whole socket table and the description
            # opens foreign processes: both belong where the handles are.
            worker = self._worker
            assert worker is not None
            with suppress(Exception):
                reply, _ = await worker.call(
                    "processes",
                    "port_conflict",
                    {"host": host, "port": port, "session_id": session_id},
                    timeout_seconds=15.0,
                )
                conflict = reply.get("conflict")
                return conflict if isinstance(conflict, dict) else None
        if self._worker_enabled():
            return None
        now = time.monotonic()
        cached = self._answerers.get((host, port))
        fresh = cached is not None and now - cached[1] < PORT_CONFLICT_RECHECK_SECONDS
        if cached is not None and fresh and cached[0] == pids:
            answering = cached[2]
        else:
            answering = await probe_listener_answerer(host, port)
            self._answerers[(host, port)] = (pids, now, answering)
        listeners = await asyncio.to_thread(self._describe_listener_pids, sorted(pids))
        for listener in listeners:
            listener["owner"] = listener.get("session_id") == session_id
        owner_pids = {int(item["pid"]) for item in listeners if item["owner"]}
        return {
            "host": host,
            "port": port,
            "listeners": listeners,
            "answering_pid": answering if answering in pids else None,
            "answering_is_owner": (answering in owner_pids) if answering in pids else None,
        }

    def _describe_listener_pids(self, pids: list[int]) -> list[dict[str, Any]]:
        """Name each process on a shared port, owned by a session or not.

        A foreign process is exactly the interesting case - an orphaned server from a
        session that has since ended, or one started outside swe-mux - so it is read
        straight from the OS rather than skipped for lacking attribution. The read is
        paid only when a port is actually shared.
        """
        owned = {
            item.pid: item
            for item in self.owned.values()
            if item.exited_at is None and item.attribution_version >= PROCESS_ATTRIBUTION_VERSION
        }
        described: list[dict[str, Any]] = []
        for pid in pids:
            item = owned.get(pid)
            if item is not None:
                described.append(
                    {
                        "pid": pid,
                        "executable": item.executable,
                        "command": item.command[:PORT_CONFLICT_COMMAND_CHARS],
                        "started_at": item.started_at,
                        "session_id": item.session_id,
                        "project_id": item.project_id,
                        "evidence_state": item.evidence_state,
                    }
                )
                continue
            entry: dict[str, Any] = {
                "pid": pid,
                "executable": "",
                "command": "",
                "started_at": None,
                "session_id": None,
                "project_id": None,
                "evidence_state": None,
            }
            if psutil is not None:
                try:
                    process = psutil.Process(pid)
                    with process.oneshot():
                        entry["executable"] = process.name()
                        entry["started_at"] = float(process.create_time())
                        with suppress(psutil.AccessDenied):
                            entry["command"] = " ".join(process.cmdline())[
                                :PORT_CONFLICT_COMMAND_CHARS
                            ]
                except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                    pass
            described.append(entry)
        return described

    # Grace between an annotation appearing and the process tree being trusted to
    # refute it: a launch's child may not exist yet on the pass that races it.
    BACKGROUND_FAST_CLEAR_MIN_AGE_SECONDS = 15.0

    @staticmethod
    def _could_be_background_task(item: Any, root_pid: int | None, threshold: float) -> bool:
        """Whether one live descendant could be the task the annotation names.

        Two exclusions, both structural rather than name-matched:

        - The CLI root itself, which is the process the descendants hang off.
        - Anything that was **already running when the annotation opened**. A
          background task's process starts when the launch that opened the
          annotation runs, so a descendant older than the annotation cannot be
          it - that is what separates a task from the CLI's own long-lived
          children (language servers, stdio MCP servers, console hosts) without
          matching on their names, which would drift with every CLI release.

        An unreadable start time counts as task-capable. Every uncertainty here
        has to fall that way: refusing to clear leaves the TTL in charge, while a
        wrong clear retracts a true "an agent is still working" the user is
        relying on.
        """
        if root_pid is not None and getattr(item, "pid", None) == root_pid:
            return False
        started = getattr(item, "started_at", None)
        if not isinstance(started, int | float):
            return True
        return float(started) >= threshold

    def _fast_clear_background_annotations(self, snapshots: list[Any], now: float) -> None:
        """A vanished process cannot still be working — the strongest *clear*.

        A `background_tasks` annotation whose session has no live descendant that
        *could be that task* is cleared immediately instead of waiting out its
        30-minute TTL. Never the reverse: descendants alone open nothing (an MCP
        server child is not a background task).

        The candidate test used to be "the session has exactly one descendant,
        the CLI root". That is the right intent and an unreachable gate: a Claude
        session that has opened a file holds a language server, and one with a
        stdio MCP server holds that too, so real sessions carry 4-10 permanent
        children and the count was never 1. Measured on the live fleet
        2026-08-06, the one positive clear that does not depend on the transcript
        had therefore never fired on any session that could run a background task
        at all. `_could_be_background_task` replaces the count with a per-process
        question that those helpers answer "no" to by construction.
        """
        from .harness import is_agent_harness
        from .session import clear_standing_activity

        live: dict[str, list[Any]] = {}
        for item in snapshots:
            live.setdefault(item.session_id, []).append(item)
        for session in self.sessions.sessions.values():
            # getattr-guarded like the rest of the inspector: tests drive it
            # with lightweight record stand-ins.
            record = session.record
            if not is_agent_harness(getattr(record, "backend", None)):
                continue
            if getattr(record, "state", None) in {"exited", "crashed"}:
                continue
            standing = getattr(record, "standing_activity", None) or []
            annotation = next((a for a in standing if a.kind == "background_tasks"), None)
            if annotation is None:
                continue
            if now - annotation.since < self.BACKGROUND_FAST_CLEAR_MIN_AGE_SECONDS:
                continue
            descendants = live.get(record.id) or []
            if not descendants:
                # The root itself is gone; session exit owns that transition and
                # clears the whole annotation set with it.
                continue
            root_pid = getattr(record, "pid", None)
            # The same grace absorbs the launch/observation race in the other
            # direction: a task process can be a moment older than the record
            # that opened the annotation.
            threshold = annotation.since - self.BACKGROUND_FAST_CLEAR_MIN_AGE_SECONDS
            if any(
                self._could_be_background_task(item, root_pid, threshold) for item in descendants
            ):
                continue
            if clear_standing_activity(
                session, "background_tasks", evidence="process:no_task_descendants", now=now
            ):
                observation_state = getattr(session, "observation_state", None)
                if isinstance(observation_state, dict):
                    # The launch bookkeeping described the annotation just
                    # cleared. `background_closed` deliberately survives: it is
                    # what keeps a duplicate completion from decrementing a
                    # later annotation that has nothing to do with it.
                    observation_state.get("background_open", {}).clear()
                    observation_state.get("background_labels", {}).clear()
                session.publish_update()

    async def _ensure_sampled(self, *, force: bool = False) -> None:
        """Collect a fresh sample only when the cached one is stale.

        The background loop already refreshes every ``cadence`` seconds, so HTTP read
        paths (session snapshot, fleet view, preview candidates) can reuse that sample
        instead of forcing a full descendant re-walk plus socket enumeration on every
        poll. ``force`` is used by ownership-sensitive actions that require live state.

        While the daemon sheds load the background pass waits (`background.pace`), and a
        read must not quietly take its place: a stale sample stays good enough, inside
        the same bounded allowance, unless ``force`` asks for live state.

        With passes running in the worker a read never waits on one: the loop keeps
        the mirror within a cadence of the live tree, and a read that queued behind a
        pass in another process paid that pass's whole latency under load (measured,
        `DAEMON_LOAD_ISOLATION.md` item 20). ``force`` still samples.
        """
        if not force and self._worker_enabled():
            return
        due = force or self._sample_due()
        if due:
            await self._refresh_job_pids()
        async with self._sample_lock:
            # Re-checked under the lock: a caller ahead of this one may just have
            # collected.
            if force or (due and time.monotonic() - self._last_collect >= self.cadence):
                refreshed = await self._sample_pass(startup=False, prune=False)
                if force and not refreshed:
                    raise ValueError(ui_message("processes.dfa823b9f8"))

    # -- where the pass runs -----------------------------------------------------------

    def attach_worker(self, worker: Any) -> None:
        """Run sampling passes in `worker` (a `WorkerHost`) while it is ready.

        `owned` and the rest of the sampled state then become a mirror of the
        worker's sampler, updated from a delta after each pass. While the worker
        recovers, serve the last good mirror. A Windows process lookup can hold
        the GIL for tens of seconds even inside asyncio.to_thread.
        """
        self._worker = worker
        self._synced_generation = None

    def attach_gateway(self, gateway: Any) -> None:
        """Name the terminal gateway (a `GatewayHost`) as infrastructure, by its pid.

        Like the supervisor it outlives the daemon that started it, so after a
        restart it is no descendant of this one; from source it is not even this
        process's image. The daemon knows it by pid regardless.
        """
        self._gateway = gateway

    def _worker_enabled(self) -> bool:
        return self._worker is not None and bool(getattr(self._worker, "enabled", True))

    def _worker_synced(self) -> bool:
        worker = self._worker
        return (
            worker is not None
            and self._worker_enabled()
            and bool(getattr(worker, "ready", False))
            and self._synced_generation is not None
            and self._synced_generation == worker.generation
        )

    async def _sample_pass(self, *, startup: bool, prune: bool) -> bool:
        """Whether a fresh pass was applied. Caller holds the sample lock."""
        self._startup_pending = self._startup_pending or startup
        if self._worker_enabled():
            worker = self._worker
            assert worker is not None
            if not worker.ready:
                return self._defer_sample("worker unavailable")
            try:
                await self._remote_pass(startup=self._startup_pending)
            except asyncio.CancelledError:
                # The worker may already have advanced its delta baseline.
                self._synced_generation = None
                raise
            except Exception as exc:  # noqa: BLE001 - retry from the mirror next pass
                self._sampling["remote_failures"] += 1
                return self._defer_sample(f"{type(exc).__name__}: {exc}"[:300])
        else:
            await asyncio.to_thread(self._collect_all, self._startup_pending)
            self._sampling["local_passes"] += 1
            self._synced_generation = None
        self._startup_pending = False
        if deferred := self._sampling["consecutive_deferrals"]:
            log.info("process sampling resumed after %d deferred passes", deferred)
            self._sampling["consecutive_deferrals"] = 0
        if prune:
            self._prune_retention(time.time())
        return True

    def _defer_sample(self, reason: str) -> bool:
        self._synced_generation = None
        self._sampling["deferred_passes"] += 1
        self._sampling["consecutive_deferrals"] += 1
        count = self._sampling["consecutive_deferrals"]
        if count == 1 or count % 50 == 0 or reason != self._sampling["last_failure"]:
            log.warning(
                "process sampling deferred, keeping last readings (%s) consecutive=%d",
                reason,
                count,
                extra={"process_sample_deferrals": count, "process_sample_failure": reason},
            )
        self._sampling["last_failure"] = reason
        return False

    def _prune_retention(self, now: float) -> None:
        """Forget ended processes older than `ENDED_RETENTION_SECONDS`."""
        expired = [
            key
            for key, process in self.owned.items()
            if process.exited_at is not None and now - process.exited_at >= ENDED_RETENTION_SECONDS
        ]
        for key in expired:
            del self.owned[key]

    async def _remote_pass(self, *, startup: bool) -> None:
        worker = self._worker
        assert worker is not None
        generation = worker.generation
        if self._synced_generation != generation:
            await self._load_worker(worker)
        facts = [session_facts(session) for session in self.sessions.sessions.values()]
        request = {
            "sessions": facts,
            "job_pids": self._job_pids,
            "supervisor_pid": self._supervisor_pid(),
            "gateway_pid": self._gateway_pid(),
            "daemon_pid": os.getpid(),
            "orphan_grace_seconds": self.orphan_grace_seconds,
            "session_priority": self.session_priority,
        }
        started = time.perf_counter()
        _, payload = await worker.call(
            "processes",
            "sample",
            {"startup": startup},
            json.dumps(request).encode("utf-8"),
            timeout_seconds=max(60.0, self.cadence * 6),
        )
        delta = await asyncio.to_thread(_decode_delta, payload)
        if worker.generation != generation or not self._apply_delta(delta):
            raise RuntimeError("process sampler changed or diverged during the pass")
        self._synced_generation = generation
        self._last_collect = time.monotonic()
        self._sampling["remote_passes"] += 1
        self._sampling["last_remote_seconds"] = round(time.perf_counter() - started, 4)
        self._sampling["last_delta_bytes"] = len(payload)
        self._sampling["last_upserts"] = len(delta["upserts"])
        self._sampling["last_patches"] = len(delta["patches"])

    def _encode_live_mirror(self) -> tuple[bytes, int]:
        # Exited records belong to the daemon's 24-hour history. Replaying it
        # used to send 80+ MB on every restart, growing with every short-lived tool.
        live = [owned_to_wire(item) for item in self.owned.values() if item.exited_at is None]
        data = {"owned": live, "diagnostics": self._ownership_diagnostics}
        return json.dumps(data, separators=(",", ":")).encode("utf-8"), len(live)

    async def _load_worker(self, worker: Any) -> None:
        """Replace the worker's live state, with one acknowledged chunk in flight."""
        generation = worker.generation
        payload, count = await asyncio.to_thread(self._encode_live_mirror)
        load_id = uuid4().hex
        offsets = range(0, len(payload), PROCESS_LOAD_CHUNK_BYTES)
        for offset in offsets:
            if generation != worker.generation:
                raise RuntimeError("worker changed during process load")
            header = {"load_id": load_id, "offset": offset, "total": len(payload)}
            chunk = payload[offset : offset + PROCESS_LOAD_CHUNK_BYTES]
            reply, _ = await worker.call("processes", "load", header, chunk, timeout_seconds=120.0)
        if generation != worker.generation or reply.get("retained") != count:
            raise RuntimeError("worker did not confirm the complete process load")
        self._sampling["loads"] += 1
        self._sampling["last_load_bytes"] = len(payload)
        self._sampling["last_load_chunks"] = len(offsets)
        log.info(
            "process sampler loaded generation=%d live=%d bytes=%d chunks=%d",
            generation,
            count,
            len(payload),
            len(offsets),
            extra={"worker_generation": generation, "process_load_id": load_id},
        )

    def _apply_delta(self, delta: dict[str, Any]) -> bool:
        """Apply a decoded delta to the mirror; False when a patch found nothing to patch.

        On the loop, so no reader ever sees a process half-patched; the costly part,
        decoding and building the new records, already happened in a thread.
        """
        owned = self.owned
        if any(key not in owned for key, _ in delta["patches"]):
            return False
        for key, item in delta["upserts"]:
            owned[key] = item
        for key, changed in delta["patches"]:
            target = owned[key]
            for name, value in changed.items():
                if name in _OWNED_PROCESS_FIELD_SET:
                    setattr(target, name, value)
        for key in delta["removed"]:
            owned.pop(key, None)
        self._daemon_resources = delta["daemon_resources"]
        self._listen_index = delta["listen_index"]
        self._system_cpu_pct = delta["system_cpu_pct"]
        if delta["diagnostics"] is not None:
            self._ownership_diagnostics = delta["diagnostics"]
        self._remote_priority = delta["priority"]
        return True

    def sampling_stats(self) -> dict[str, Any]:
        """Where passes ran and what they cost, for `/api/diagnostics/background`."""
        return {
            "in_worker": self._worker_synced(),
            "worker_attached": self._worker is not None,
            **self._sampling,
        }

    def _sample_due(self) -> bool:
        age = time.monotonic() - self._last_collect
        if age < self.cadence:
            return False
        return not background.defer(
            PROCESS_INSPECTOR_LOOP, overdue=age - self.cadence, cadence=self.cadence
        )

    def _refresh_tree(self) -> None:
        """Rebuild the parent/child index from one system-wide snapshot.

        ``Process.children(recursive=True)`` takes its own snapshot of every process on
        the machine, so calling it once per session root re-walked the whole table N
        times per tick (~16ms each). One shared map serves every root and the daemon
        tree. ``_ppid_map`` is psutil-private; if it is ever withdrawn the walk falls
        back to ``children(recursive=True)`` via ``_descendants`` returning ``None``.

        **``_parents`` is the only permitted source of a parent pid in a sampling
        pass.** ``Process.ppid()`` on Windows is ``ppid_map()[pid]``: it rebuilds this
        exact table, for every call, and unlike name/cmdline/memory it is not memoized
        by ``oneshot()``. One unguarded call site was enough to make sampling
        O(processes²) — measured 2026-08-05 with py-spy against the live daemon, it was
        **45.2% of all samples** while ``process-inspector`` ticked only every ~6.5 s,
        which is also why iteration-count instrumentation never showed it. Read this
        map; fall back to ``ppid()`` only for a pid younger than the last refresh.
        """
        self._children_by_pid = {}
        self._parents = {}
        ppid_map = getattr(psutil, "_ppid_map", None)
        if ppid_map is None:
            return
        try:
            table = dict(ppid_map())
        except Exception:  # pragma: no cover - defensive around a private API
            return
        children: dict[int, list[int]] = {}
        for child, parent in table.items():
            children.setdefault(parent, []).append(child)
        self._children_by_pid = children
        self._parents = table

    def _tree_handles(
        self, root_pid: int, limit: int, *, stop_pids: set[int] | None = None
    ) -> list[Any]:
        """Cached psutil handles for ``root_pid`` and its real descendants, root first.

        ``stop_pids`` are included but never traversed. The PTY supervisor is the one
        that matters: it parents *every* live session, so a walk that descends through
        it absorbs the whole fleet. The docstring below records that happening once
        through a recycled parent link; it can also happen through a real one, because
        a freshly spawned supervisor genuinely is a child of the daemon until the next
        daemon restart leaves it parentless. Reserving the supervisor as swe-mux's own
        is right; reserving everything it hosts is not.

        **A raw parent map is not a process tree.** Windows never clears a dead
        parent's pid from a child's ppid field and recycles pids aggressively, so the
        map contains parent links that were never real: a long-lived process keeps
        pointing at a pid that now belongs to something else entirely. Walking it
        naively does not merely add a stray row — it can splice two unrelated trees
        together. One such link made the PTY supervisor look like a descendant of one
        session, and because the supervisor parents *every* session, that session
        absorbed the whole fleet while the others reported zero processes.

        `Process.children(recursive=True)` guards this by rejecting any descendant that
        predates the root, and this walk must reproduce that rule exactly rather than
        trust the map. An excluded pid is not traversed either: everything under a link
        that was never real is equally not ours.
        """
        if psutil is None:
            return []
        root = self._handle(root_pid)
        if root is None:
            return []
        stop = stop_pids or set()
        if not self._children_by_pid:
            try:
                walked = [root, *root.children(recursive=True)]
            except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                return [root]
            return self._prune_stopped(walked, root_pid, stop)[:limit]
        try:
            root_started = float(root.create_time())
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            return [root]
        handles: list[Any] = [root]
        seen: set[int] = {root_pid}
        # Carry the actual parent's creation time down every edge. Comparing only
        # with the root misses the common Windows failure where a long-lived child
        # retains a dead parent pid and that pid is later recycled by a newer,
        # unrelated descendant of the session.
        stack: list[tuple[int, int, float]] = (
            []
            if root_pid in stop
            else [(pid, root_pid, root_started) for pid in self._children_by_pid.get(root_pid, ())]
        )
        while stack and len(handles) < limit:
            pid, parent_pid, parent_started = stack.pop()
            if pid in seen:
                continue
            seen.add(pid)
            handle = self._handle(pid)
            if handle is None:
                continue
            try:
                started = float(handle.create_time())
            except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                continue
            if started + _CREATE_TIME_TOLERANCE_SECONDS < parent_started:
                self._diagnose_once(
                    "causally_impossible_parent_edge",
                    (root_pid, parent_pid, pid, parent_started, started),
                    root_pid=root_pid,
                    parent_pid=parent_pid,
                    child_pid=pid,
                    parent_started_at=parent_started,
                    child_started_at=started,
                )
                continue
            handles.append(handle)
            if pid in stop:
                continue
            stack.extend(
                (child_pid, pid, started) for child_pid in self._children_by_pid.get(pid, ())
            )
        return handles

    @staticmethod
    def _prune_stopped(walked: list[Any], root_pid: int, stop: set[int]) -> list[Any]:
        """Drop everything strictly below a ``stop`` pid from a psutil-walked subtree.

        Only reached when ``psutil._ppid_map`` has been withdrawn and the walk fell
        back to ``children(recursive=True)``, which has no boundary of its own. The
        subtree is already in hand, so its own parent links are enough to rebuild it;
        no system-wide snapshot is taken.
        """
        if not stop:
            return walked
        parents: dict[int, int] = {}
        for handle in walked:
            try:
                parents[int(handle.pid)] = int(handle.ppid())
            except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                continue
        kept: list[Any] = []
        for handle in walked:
            pid = int(handle.pid)
            cursor = parents.get(pid)
            below = False
            # Bounded by the subtree's own size; a cycle cannot outlast it.
            for _ in range(len(walked)):
                if cursor is None or cursor == root_pid:
                    break
                if cursor in stop:
                    below = True
                    break
                cursor = parents.get(cursor)
            if not below:
                kept.append(handle)
        return kept

    def _handle(self, pid: int) -> Any | None:
        """Return a cached handle for ``pid``, constructing one only when unseen.

        A cached handle memoizes its creation time, so a pid recycled onto a different
        process would keep the old identity. The parent map read this pass closes that
        window at no cost: Windows never changes a live process's parent pid, so a
        changed parent means the pid was recycled and the handle is rebuilt.
        """
        if psutil is None:
            return None
        cached = self._handles.get(pid)
        parent = self._parents.get(pid)
        if cached is not None:
            handle, captured_parent = cached
            if parent is None or parent == captured_parent:
                return handle
            self._forget(pid)
        if process_exited(pid):
            # A child that exits between this pass's process table and its walk. Left
            # to psutil, the construction below learns that by enumerating every pid
            # on the host with the GIL held, once per such child: 4.8% of the daemon's
            # GIL samples at 36 sessions (`DAEMON_LOAD_ISOLATION.md` item 6).
            return None
        try:
            handle = psutil.Process(pid)
            captured_parent = parent if parent is not None else int(handle.ppid())
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            return None
        if len(self._handles) < MAX_HANDLE_CACHE:
            self._handles[pid] = (handle, captured_parent)
        return handle

    def _enforce_priority(self, process: Any, pid: int, executable: str) -> None:
        """Hold one session-owned process at or below the configured class.

        Runs on the sampling thread, after the pass has resolved the pid to a session
        and rejected every infrastructure fingerprint - never inside the walk, where
        the daemon's own successor can appear as a session descendant. The cost is
        one `GetPriorityClass` per owned process per pass and a set only when
        something is above target. A refusal is remembered per pid so it is logged
        once rather than every five seconds.
        """
        if self.session_priority == "normal":
            return
        outcome = process_priority.lower_process(process, self.session_priority)
        if outcome == process_priority.LOWERED:
            self._priority_lowered_total += 1
            self._priority_last_pass += 1
            log.info(
                "session_process_priority pid=%d executable=%s target=%s outcome=%s "
                "source=inspector",
                pid,
                executable,
                self.session_priority,
                outcome,
            )
        elif outcome == process_priority.DENIED and pid not in self._priority_denied:
            self._priority_denied.add(pid)
            log.warning(
                "session_process_priority pid=%d executable=%s target=%s outcome=denied",
                pid,
                executable,
                self.session_priority,
            )

    def priority_stats(self) -> dict[str, Any]:
        """What the enforcement has done, for `/api/diagnostics/background`.

        The worker's report while passes run there: it is the process that holds
        the handles and lowers the priorities.
        """
        if self._remote_priority is not None and self._synced_generation is not None:
            return dict(self._remote_priority)
        return self._local_priority_stats()

    def _local_priority_stats(self) -> dict[str, Any]:
        return {
            "target": self.session_priority,
            "lowered_total": self._priority_lowered_total,
            "lowered_last_pass": self._priority_last_pass,
            "denied_pids": len(self._priority_denied),
        }

    def _forget(self, pid: int) -> None:
        self._handles.pop(pid, None)
        self._static.pop(pid, None)
        self._own_image.pop(pid, None)

    def _identity(self, handle: Any, pid: int) -> tuple[str, str, str]:
        """`(name, command, command_hash)` for a handle, read once and then reused."""
        cached = self._static.get(pid)
        if cached is not None:
            return cached
        if psutil is None:
            return (f"PID {pid}", "", "")
        failed = False
        try:
            name = str(handle.name())
        except (AttributeError, psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            name = f"PID {pid}"
            failed = True
        try:
            command = " ".join(str(part) for part in handle.cmdline())[:1000]
        except (AttributeError, psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            command = ""
            failed = True
        entry = (name, command, command_hash(command))
        # Only a complete read is worth keeping. Caching a placeholder produced by a
        # transient AccessDenied would pin it for the life of the handle, where the
        # previous per-pass read would have recovered on the very next tick. A process
        # that genuinely reports an empty command line does not raise and still caches.
        if not failed and len(self._static) < MAX_HANDLE_CACHE:
            self._static[pid] = entry
        return entry

    def _supervisor_pid(self) -> int | None:
        """The PTY supervisor this daemon is driving, when there is one.

        The supervisor is swe-mux's own process but is not reachable from the daemon:
        it is spawned to break away and it survives daemon restarts, so within a
        restart or two it is parentless. The daemon knows it by pid regardless.
        """
        client = getattr(self.sessions, "supervisor", None)
        pid = getattr(client, "supervisor_pid", None)
        if not isinstance(pid, int) or pid <= 0:
            return None
        return pid

    def _gateway_pid(self) -> int | None:
        """The terminal gateway this daemon drives, when there is one.

        Read from the attached host in the daemon, and from the request's mirror
        (`sessions.terminal_gateway_pid`) in the worker that samples for it.
        """
        gateway = self._gateway
        pid = (
            getattr(gateway, "pid", None)
            if gateway is not None
            else getattr(self.sessions, "terminal_gateway_pid", None)
        )
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            return None
        return pid

    def _is_own_image(self, pid: int) -> bool:
        """Whether `pid` is running swe-mux's own executable as infrastructure.

        This is the test an ancestor walk cannot replace. A `reload-daemon` spawns
        the successor daemon as a child of the *outgoing* one, whose pid is dead
        within the second, so from the second restart onward there is no live chain
        upward to the desktop shell at all - and the shell is precisely the process
        that a redeploy run from inside a session leaves attributed to that session.
        Identity survives that; lineage does not.
        """
        if self._own_executable is None or psutil is None:
            return False
        cached = self._own_image.get(pid)
        if cached is not None:
            return cached
        handle = self._handle(pid)
        answer = False
        if handle is not None:
            try:
                image = str(Path(handle.exe()).resolve())
            except (
                AttributeError,
                psutil.NoSuchProcess,
                psutil.AccessDenied,
                OSError,
                ValueError,
            ):
                # An unreadable image is not ours as far as anything here can tell.
                # That is the safe direction for attribution and the unsafe one for
                # the action gate, which is why the gate is not the only guard: a
                # process swe-mux cannot even open is one it cannot signal either.
                image = ""
            if image and image == self._own_executable:
                _, command, _ = self._identity(handle, pid)
                answer = not is_session_helper_command(command)
        self._own_image[pid] = answer
        return answer

    def _scan_own_image_pids(self) -> set[int]:
        """Every live pid running our own executable, refreshed on a slow cadence.

        Only the enumeration needs this. Reservation asks `_is_own_image` about the
        pid in front of it and is never delayed by the cadence; what the scan adds is
        the ability to *find* a desktop shell nothing points at, so the runtime footer
        can report it. Windows supplies basenames in a single Toolhelp snapshot,
        so only candidates need the full path and command check.
        """
        if self._own_executable is None or psutil is None:
            return set()
        now = time.monotonic()
        # A pid that has left the system parent table is gone, and waiting out the
        # cadence would keep enumerating it - or, once Windows recycles it, something
        # else entirely. Losing one is therefore the signal to look again now.
        fresh = self._own_image_pids and (
            not self._parents or self._own_image_pids <= self._parents.keys()
        )
        if fresh and now - self._own_image_scanned_at < OWN_IMAGE_SCAN_SECONDS:
            return self._own_image_pids
        wanted = Path(self._own_executable).name.casefold()
        try:
            candidates = windows_image_pids(wanted)
            if candidates is None:
                iterator = getattr(psutil, "process_iter", None)
                if iterator is None:
                    return self._own_image_pids
                candidates = set()
                for process in iterator(["pid", "name"]):
                    try:
                        name = str((process.info or {}).get("name") or "")
                    except (psutil.NoSuchProcess, psutil.AccessDenied, OSError, AttributeError):
                        continue
                    if name.casefold() == wanted:
                        candidates.add(int(process.pid))
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError) as exc:
            log.debug("process image enumeration unavailable: %s", exc)
            return self._own_image_pids
        found = {pid for pid in candidates if self._is_own_image(pid)}
        self._own_image_pids = found
        self._own_image_scanned_at = now
        return found

    def _infrastructure_handles(self) -> list[Any]:
        """Handles for every process that is swe-mux itself, this daemon included.

        Three sources, because no one of them sees all of it. The descendant walk
        finds what this daemon started. The ancestor walk finds the desktop shell
        that started this daemon, while that link is still live. The slow image scan
        finds the shell after a `reload-daemon` has broken that link, and brings its
        WebView2 host with it.

        Enumeration and reservation are deliberately separate. A claim is answered by
        `_is_own_image` on the pid being claimed, immediately and regardless of when
        this list was last built; the list only decides what the runtime footer can
        see and report.

        The supervisor is added by pid and made a traversal boundary in the same
        breath: it is ours, everything it hosts is the fleet's.
        """
        if psutil is None:
            return []
        # The action gate calls this outside a sampling pass, where the map may be
        # from the previous tick or absent entirely. Refreshing only when it is empty
        # keeps the per-tick path at one snapshot and still lets the gate stand on its
        # own: it must not be correct only because something else ran first.
        if not self._children_by_pid:
            self._refresh_tree()
        supervisor = self._supervisor_pid()
        stop = {supervisor} if supervisor is not None else set()
        handles: list[Any] = []
        seen: set[int] = set()

        def add_tree(root_pid: int) -> None:
            for handle in self._tree_handles(root_pid, MAX_PROCESSES_PER_SESSION, stop_pids=stop):
                pid = int(handle.pid)
                if pid in seen:
                    continue
                seen.add(pid)
                handles.append(handle)

        add_tree(self._daemon_pid())
        # Deliberately no creation-time check on these edges, unlike every downward
        # one. There, a recycled parent pid splices in a process that is not ours; here
        # the edge is only ever followed to a pid the image test has already declared
        # ours, and a recycled pid running our own executable is swe-mux whether or not
        # it is really this daemon's parent. The check could not change an answer.
        cursor = self._parents.get(self._daemon_pid())
        for _ in range(MAX_INFRASTRUCTURE_ANCESTORS):
            if cursor is None or cursor in seen or not self._is_own_image(cursor):
                break
            add_tree(cursor)
            cursor = self._parents.get(cursor)
        for pid in sorted(self._scan_own_image_pids()):
            if pid not in seen:
                add_tree(pid)
        if supervisor is not None and supervisor not in seen:
            handle = self._handle(supervisor)
            if handle is not None:
                seen.add(supervisor)
                handles.append(handle)
        gateway = self._gateway_pid()
        if gateway is not None and gateway not in seen:
            handle = self._handle(gateway)
            if handle is not None:
                seen.add(gateway)
                handles.append(handle)
        return handles

    def _fingerprints(self, handles: list[Any]) -> set[tuple[int, float]]:
        result: set[tuple[int, float]] = set()
        for process in handles:
            try:
                result.add((int(process.pid), float(process.create_time())))
            except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                continue
        return result

    def _is_infrastructure(self, key: tuple[int, float], base: set[tuple[int, float]]) -> bool:
        """Whether a fingerprint is swe-mux's own and must never be session-owned.

        `base` is the enumerated topology; the image test then answers for a pid the
        enumeration has not reached. Keeping the second half as a predicate rather
        than folding it into `base` is what makes it cheap: it is asked only about
        pids some session is actually claiming, never about the machine.
        """
        return key in base or self._is_own_image(key[0])

    def _has_live_sessions(self) -> bool:
        """Whether any session could own a process this pass.

        `getattr`-guarded like the rest of the inspector, which tests drive with
        lightweight record stand-ins rather than real sessions.
        """
        for session in self.sessions.sessions.values():
            if getattr(session.record, "state", None) not in {"exited", "crashed"}:
                return True
        return False

    def _sample_system_cpu(self) -> None:
        """Update normalized whole-machine CPU usage from cumulative OS counters."""
        cpu_times = getattr(psutil, "cpu_times", None)
        if cpu_times is None:
            return
        try:
            sample = cpu_times()
            total = sum(float(value) for value in sample)
            # Linux includes guest time in user/nice, so counting the guest fields
            # again inflates the denominator. I/O wait is idle capacity, matching
            # psutil.cpu_percent's cross-platform definition of system utilization.
            total -= float(getattr(sample, "guest", 0.0))
            total -= float(getattr(sample, "guest_nice", 0.0))
            busy = total - float(getattr(sample, "idle", 0.0))
            busy -= float(getattr(sample, "iowait", 0.0))
        except (OSError, TypeError, ValueError):
            log.debug("system CPU sample unavailable", exc_info=True)
            return
        previous = self._system_cpu_times
        self._system_cpu_times = (total, busy)
        if previous is None:
            return
        total_delta = total - previous[0]
        if total_delta <= 0:
            return
        busy_delta = max(0.0, busy - previous[1])
        self._system_cpu_pct = round(min(100.0, busy_delta / total_delta * 100), 1)

    def _collect_all(self, startup: bool = False) -> list[OwnedProcess]:
        self._sample_system_cpu()
        # An empty fleet is not a cheap pass, it is a pass with nothing to answer. The
        # two most expensive things here run before any session is consulted: the whole
        # OS socket table (`_connections_by_pid`) and the system-wide parent map
        # (`_refresh_tree`). With no live sessions to attribute a process to and no
        # retained rows to retire, every one of those bytes is spent deciding nothing.
        # Measured on an idle daemon: 166 passes, ~20ms each, and `_refresh_tree` was
        # 40.8% of the profile of a daemon holding 0.7% of a core, which is to say most
        # of what it was doing at all.
        #
        # `startup` still runs: the first pass establishes the daemon's own
        # infrastructure fingerprints, which later passes exclude from session
        # attribution. Retained rows still run, because a process outliving its session
        # has to be seen exiting.
        if not startup and not self.owned and not self._has_live_sessions():
            return []
        result: list[OwnedProcess] = []
        session_seen: set[tuple[int, float]] = set()
        daemon_seen: set[tuple[int, float]] = set()
        self._priority_last_pass = 0
        # Enumerate the whole OS socket table once and bucket by owning PID. Calling
        # net_connections() per process would rescan the entire table for every one of
        # potentially hundreds of descendants each tick.
        conn_map = self._connections_by_pid()
        self._listen_index = index_listeners(conn_map)
        self._refresh_tree()
        daemon_candidates = (
            self._infrastructure_handles()
            if psutil is not None and hasattr(psutil, "Process")
            else []
        )
        infrastructure = self._fingerprints(daemon_candidates)
        now = time.time()
        # Iterating the retained rows rather than the topology is what lets the image
        # test reach a row the enumeration cannot: a desktop shell a redeploy left
        # attributed to a since-ended session is no longer produced by any walk, only
        # revalidated, so a topology-only sweep never revisits it.
        for key in list(self.owned):
            existing = self.owned.get(key)
            if existing is None or existing.exited_at is not None:
                continue
            if not self._is_infrastructure(key, infrastructure):
                continue
            self._diagnose_once(
                "persisted_session_claimed_infrastructure",
                (*key, existing.session_id),
                pid=key[0],
                creation_time=key[1],
                session_id=existing.session_id,
            )
            self._invalidate_attribution(key, now, "reserved_infrastructure_fingerprint")

        claims: dict[tuple[int, float], list[OwnedProcess]] = {}
        for session in self.sessions.sessions.values():
            for item in self._collect_session(session, conn_map):
                key = (item.pid, item.started_at or 0.0)
                claims.setdefault(key, []).append(item)

        source_rank = {"session_root": 3, "job_membership": 2, "parent_walk": 1}
        for key, candidates in claims.items():
            if self._is_infrastructure(key, infrastructure):
                self._diagnose_once(
                    "session_claimed_infrastructure",
                    key,
                    pid=key[0],
                    creation_time=key[1],
                    session_ids=sorted(item.session_id for item in candidates),
                )
                self._invalidate_attribution(key, now, "reserved_infrastructure_fingerprint")
                continue
            highest = max(source_rank.get(item.attribution_source, 0) for item in candidates)
            winners = [
                item
                for item in candidates
                if source_rank.get(item.attribution_source, 0) == highest
            ]
            if len(winners) != 1:
                self._diagnose_once(
                    "ambiguous_session_ownership",
                    (*key, *(sorted(item.session_id for item in candidates))),
                    pid=key[0],
                    creation_time=key[1],
                    session_ids=sorted(item.session_id for item in candidates),
                    sources=sorted(item.attribution_source for item in candidates),
                )
                self._invalidate_attribution(key, now, "ambiguous_session_ownership")
                continue
            winner = winners[0]
            if len(candidates) > 1:
                self._diagnose_once(
                    "session_ownership_conflict_resolved",
                    (*key, winner.session_id),
                    level=logging.INFO,
                    pid=key[0],
                    creation_time=key[1],
                    owner_session_id=winner.session_id,
                    rejected_session_ids=sorted(
                        item.session_id for item in candidates if item is not winner
                    ),
                    source=winner.attribution_source,
                )
            session_seen.add(key)
            self.owned[key] = winner
            result.append(winner)
            # Only now: the pid is session-owned and not infrastructure. Enforcing
            # inside the walk lowered the daemon itself on 2026-09-01, because a
            # redeploy launched from a session's shell put the new app under that
            # session's tree and the infrastructure fingerprint had not yet spoken.
            handle_entry = self._handles.get(key[0])
            if handle_entry is not None and not self._is_own_image(key[0]):
                self._enforce_priority(handle_entry[0], key[0], winner.executable)
        claimed_pids = {pid for pid, _ in claims}
        for item in self._collect_inherited(conn_map, claimed_pids, infrastructure):
            key = (item.pid, item.started_at or 0.0)
            session_seen.add(key)
            self.owned[key] = item
            result.append(item)
        self._classify_test_runners(result, infrastructure)
        attributed_pids = {item.pid for item in result}
        self._daemon_resources = self._collect_daemon_resources(
            attributed_pids, daemon_seen, conn_map, candidates=daemon_candidates
        )
        self._revalidate_unseen(session_seen, conn_map, now, startup)
        sampled = session_seen | daemon_seen
        self._cpu_samples = {
            key: sample for key, sample in self._cpu_samples.items() if key in sampled
        }
        # A handle for a pid that left the tree is dead weight and, worse, would still
        # answer with its memoized identity if that pid were later recycled. Dropping it
        # here means every pid re-enters through _handle's fresh construction.
        live_pids = {pid for pid, _ in sampled}
        self._handles = {pid: entry for pid, entry in self._handles.items() if pid in live_pids}
        self._static = {pid: entry for pid, entry in self._static.items() if pid in live_pids}
        self._own_image = {
            pid: answer for pid, answer in self._own_image.items() if pid in live_pids
        }
        self._last_collect = time.monotonic()
        return result

    def _collect_daemon_resources(
        self,
        attributed_pids: set[int],
        seen: set[tuple[int, float]],
        conn_map: dict[int, list[Any]] | None = None,
        *,
        candidates: list[Any] | None = None,
    ) -> dict[str, Any]:
        """Sample daemon/infrastructure processes not already owned by a session.

        Session descendants are children of the daemon too. Excluding their PIDs keeps
        the resource footer additive without counting the same process twice. Detailed
        members let the fleet inspector explain that aggregate without granting session
        process controls over swe-mux itself.

        "Infrastructure" here is the whole of swe-mux, not the daemon's descendants:
        the desktop shell and its WebView2 host, and the supervisor, are ours and were
        previously reported as nothing at all. The footer read `processes: 1` on a
        frozen app whose shell alone held 69 MiB - an undercount of its own footprint,
        from the same descendant-only definition that let a session claim the shell.
        """
        daemon_pid = self._daemon_pid()
        empty = {
            "pid": daemon_pid,
            "processes": 0,
            "cpu_pct": 0.0,
            "memory_bytes": 0,
            "listeners": 0,
            "connections": 0,
            "members": [],
        }
        if psutil is None or not hasattr(psutil, "Process"):
            return empty
        candidates = candidates or self._infrastructure_handles()
        if not candidates:
            return empty
        sampled_at = time.monotonic()
        process_count = 0
        cpu_total = 0.0
        memory_total = 0
        listener_total = 0
        connection_total = 0
        members: list[dict[str, Any]] = []
        sampled_pids: set[int] = set()
        for process in candidates:
            pid = int(process.pid)
            if pid in sampled_pids or (pid != daemon_pid and pid in attributed_pids):
                continue
            sampled_pids.add(pid)
            try:
                with process.oneshot():
                    started_at = float(process.create_time())
                    cpu_times = process.cpu_times()
                    memory = int(process.memory_info().rss)
                sample_key = (pid, started_at)
                total_cpu = float(cpu_times.user + cpu_times.system)
                previous = self._cpu_samples.get(sample_key)
                cpu = (
                    max(0.0, (total_cpu - previous[1]) / (sampled_at - previous[0]) * 100)
                    if previous and sampled_at > previous[0]
                    else 0.0
                )
                self._cpu_samples[sample_key] = (sampled_at, total_cpu)
                seen.add(sample_key)
            except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                continue
            parent_pid = self._parents.get(pid)
            if parent_pid is None:
                try:
                    parent_pid = int(process.ppid())
                except (AttributeError, psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                    parent_pid = None
            executable, command, _ = self._identity(process, pid)
            listeners, connections = self._network_from(pid, conn_map or {})
            conditions: list[str] = []
            if cpu >= 90:
                conditions.append("high_cpu")
            if memory >= HIGH_MEMORY_BYTES:
                conditions.append("high_memory")
            process_count += 1
            cpu_total += cpu
            memory_total += memory
            listener_total += len(listeners)
            connection_total += len(connections)
            members.append(
                {
                    "pid": pid,
                    "parent_pid": parent_pid,
                    "executable": executable,
                    "command": command,
                    "started_at": started_at,
                    "cpu_pct": round(cpu, 1),
                    "memory_bytes": memory,
                    "listeners": listeners,
                    "connections": connections,
                    "conditions": conditions,
                }
            )
        members.sort(key=lambda item: (item["pid"] != daemon_pid, item["pid"]))
        return {
            "pid": daemon_pid,
            "processes": process_count,
            "cpu_pct": round(cpu_total, 1),
            "memory_bytes": memory_total,
            "listeners": listener_total,
            "connections": connection_total,
            "members": members,
        }

    def _invalidate_attribution(self, key: tuple[int, float], now: float, reason: str) -> None:
        """Retire a live process claim without asserting that the OS process exited."""
        item = self.owned.get(key)
        if item is None or item.exited_at is not None:
            return
        item.exited_at = now
        item.evidence_state = "stale"
        item.evidence_reason = reason
        item.exit_evidence = "ownership_rejected"
        item.confidence = "high"
        item.last_verified_at = now
        item.listeners = []
        item.connections = []
        item.conditions = sorted(set([*item.conditions, "ownership_rejected"]))

    @staticmethod
    def _mark_exited(item: OwnedProcess, now: float) -> None:
        """Record that a tracked process no longer exists."""
        item.exited_at = now
        item.evidence_state = "exited"
        item.evidence_reason = "process_no_longer_exists"
        item.exit_evidence = "no_such_process"
        item.last_verified_at = now
        item.cpu_pct = 0
        item.listeners = []
        item.connections = []

    def _revalidate_unseen(
        self,
        seen: set[tuple[int, float]],
        conn_map: dict[int, list[Any]],
        now: float,
        startup: bool,
    ) -> None:
        if psutil is None:
            return
        process_factory = getattr(psutil, "Process", None)
        # This pass's system-wide process table (`_refresh_tree`), empty when the
        # snapshot was unavailable. A row whose pid is absent from it has exited: the
        # table is one atomic snapshot taken after that row was last seen, so it is
        # answered here without asking psutil. Asking was the expensive way to learn
        # it - on Windows psutil confirms every "no such process" by enumerating every
        # pid on the host (27 ms on a 1,200-process host, GIL held), and a fleet whose
        # tools start and finish short-lived children paid that once per exit: 12.4%
        # of the daemon's GIL samples at 36 sessions (`DAEMON_LOAD_ISOLATION.md` item 6).
        live_pids = self._parents
        for key, item in list(self.owned.items()):
            if key in seen or item.exited_at is not None:
                continue
            # Version 1 trusted only root-relative time. It could therefore retain
            # an unrelated listener forever after a recycled intermediate pid
            # spliced that process into one sample. Current tree/job evidence has
            # already replaced every legitimate live row with version 2; anything
            # still unseen here is uncorroborated legacy ownership.
            if item.attribution_version < PROCESS_ATTRIBUTION_VERSION:
                self._diagnose_once(
                    "legacy_attribution_retired",
                    (item.session_id, item.pid, item.started_at),
                    level=logging.INFO,
                    session_id=item.session_id,
                    pid=item.pid,
                    creation_time=item.started_at,
                    prior_state=item.evidence_state,
                )
                self._invalidate_attribution(key, now, "legacy_attribution_uncorroborated")
                continue
            if process_factory is None:
                item.exited_at = now
                item.evidence_state = "exited"
                item.evidence_reason = "process_no_longer_in_descendant_walk"
                item.exit_evidence = "not_observed"
                continue
            # In the table but exited since it was taken: the same answer, from one
            # cheap probe rather than from psutil's enumeration.
            if (live_pids and item.pid not in live_pids) or process_exited(item.pid):
                self._mark_exited(item, now)
                continue
            try:
                process = process_factory(item.pid)
                created = float(process.create_time())
            except psutil.NoSuchProcess:
                self._mark_exited(item, now)
                continue
            except (psutil.AccessDenied, OSError):
                item.evidence_state = "stale" if startup else "inaccessible"
                item.evidence_reason = (
                    "startup_fingerprint_unverifiable"
                    if startup
                    else "fingerprint_revalidation_access_denied"
                )
                item.confidence = "low"
                item.inaccessible_count += 1
                item.last_verified_at = now
                item.startup_revalidated = startup
                continue
            if abs(created - float(item.started_at or 0)) > 0.01:
                item.exited_at = now
                item.evidence_state = "stale"
                item.evidence_reason = "pid_reused_creation_time_mismatch"
                item.exit_evidence = "pid_reused"
                item.confidence = "high"
                item.last_verified_at = now
                item.startup_revalidated = startup
                continue
            try:
                with process.oneshot():
                    # `_parents` first, and `oneshot()` is not the reason. On Windows
                    # `Process.ppid()` is `ppid_map()[pid]` — a *whole system* parent-table
                    # snapshot per call — and it carries no `@memoize_when_activated`, so
                    # `oneshot()` does not cache it the way it caches name/cmdline/memory.
                    # Calling it per tracked process made each pass O(processes²) against a
                    # map `_refresh_tree` already built once for this pass. The fallback is
                    # for a pid that appeared after that refresh, where one snapshot is the
                    # right price rather than the default one.
                    item.parent_pid = self._parents.get(item.pid)
                    if item.parent_pid is None:
                        item.parent_pid = process.ppid()
                    item.executable = process.name()
                    current_command = " ".join(process.cmdline())[:1000]
                    item.memory_bytes = process.memory_info().rss
                if current_command:
                    item.command = current_command
                    item.command_hash = command_hash(current_command)
                item.listeners, item.connections = self._network_from(item.pid, conn_map)
            except (psutil.AccessDenied, psutil.NoSuchProcess, OSError):
                item.inaccessible_count += 1
            session = self.sessions.sessions.get(item.session_id)
            root_ended = session is None or session.record.state in {"exited", "crashed"}
            if not root_ended:
                item.root_ended_at = None
            elif item.root_ended_at is None:
                # Stamp once, on the first pass that observes the root ended. The
                # last_seen fallback is only meaningful at that instant: it still holds
                # the previous pass's value (or the previous daemon run's, after a
                # restore), because this loop refreshes it further down. Re-deriving it
                # every pass -- the original behaviour -- made ended_at track now, so the
                # grace could never elapse and a real orphan stayed "grace pending"
                # forever instead of escalating to suspected_orphan.
                item.root_ended_at = (
                    float(session.record.last_activity_ts)
                    if session is not None
                    else float(item.last_seen or item.first_seen or now)
                )
            ended_at = item.root_ended_at if item.root_ended_at is not None else now
            if root_ended and now - ended_at >= self.orphan_grace_seconds:
                item.evidence_state = "suspected_orphan"
                item.evidence_reason = "survived_root_session_grace_with_matching_fingerprint"
                item.confidence = "high" if item.command_hash else "medium"
                item.conditions = sorted(set([*item.conditions, "suspected_orphan"]))
            else:
                item.evidence_state = "escaped"
                item.evidence_reason = (
                    "root_session_ended_grace_pending"
                    if root_ended
                    else "matching_process_outside_current_descendant_walk"
                )
                item.confidence = "medium"
                item.conditions = sorted(set([*item.conditions, "escaped_job_tree"]))
            item.last_seen = now
            item.last_verified_at = now
            item.startup_revalidated = startup

    def _collect_unique_memory(self, pids: list[int]) -> dict[int, int]:
        """Unique set size per pid: memory that ending the process would really return.

        ``memory_bytes`` is RSS, which on Windows is the working set and therefore counts
        every shared page once per process mapping it -- the loader image, shared
        libraries, copy-on-write pages. Summing it across a session tree overstates the
        fleet's real footprint substantially (measured ~3.3 GiB summed RSS against ~2.0
        GiB summed USS for the same processes). USS is the honest number but costs about
        200x an RSS read because it walks each working set, so it is never sampled on the
        reconcile cadence -- only when a client opens a view that shows it.
        """
        if psutil is None:
            return {}
        result: dict[int, int] = {}
        for pid in pids:
            cached = self._handles.get(pid)
            process = cached[0] if cached is not None else None
            if process is None:
                try:
                    process = psutil.Process(pid)
                except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                    continue
            try:
                result[pid] = int(process.memory_full_info().uss)
            except (AttributeError, psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                continue
        return result

    async def _unique_memory(self, pids: list[int]) -> dict[int, int]:
        """`_collect_unique_memory`, in the worker while passes run there."""
        if self._worker_synced():
            worker = self._worker
            assert worker is not None
            try:
                _, payload = await worker.call(
                    "processes",
                    "unique_memory",
                    {},
                    json.dumps(pids).encode("utf-8"),
                    timeout_seconds=60.0,
                )
                return {int(pid): int(value) for pid, value in json.loads(payload).items()}
            except Exception:  # noqa: BLE001 - USS is an optional column
                log.debug("unique memory from the worker unavailable", exc_info=True)
        if self._worker_enabled():
            return {}
        return await asyncio.to_thread(self._collect_unique_memory, pids)

    def _connections_by_pid(self) -> dict[int, list[Any]]:
        if psutil is None:
            return {}
        try:
            connections = psutil.net_connections(kind="inet")
        except (psutil.AccessDenied, psutil.NoSuchProcess, OSError):
            return {}
        grouped: dict[int, list[Any]] = {}
        for connection in connections:
            if connection.pid is None or not connection.laddr:
                continue
            grouped.setdefault(connection.pid, []).append(connection)
        return grouped

    def _job_handles(self, session_id: str, walked: list[Any]) -> list[Any]:
        """Handles for job members the parent walk could not reach.

        The walk can only descend through *live* parents. Windows neither
        re-parents an orphan nor clears the dead pid from its ppid field, so a
        descendant whose intermediate parent has exited is permanently
        unreachable from the root -- and that is the normal outcome for anything
        an agent starts detached, which is the only way Codex's one-shot shell
        tool can leave a server running. The listener is real, owned, and dies
        with the session; only the *evidence path* was missing.

        Job membership is not a weaker substitute for the creation-time-guarded
        walk, it is a stronger claim: a process is in a job only by having been
        spawned inside it, and Windows removes a pid from the list the instant
        it exits, so a recycled pid cannot appear here by coincidence. That is
        why these handles are not re-filtered against the root's creation time
        the way mapped children are -- there is no stale-link failure mode to
        guard against.

        Children of a job member are themselves job members, so nothing needs
        traversing; the list is already transitive.
        """
        pids = self._job_pids.get(session_id)
        if not pids:
            return []
        known = {int(handle.pid) for handle in walked}
        extra: list[Any] = []
        # The membership list is read from the supervisor before the pass takes its
        # process table, so a member the table lacks exited in between. Building a
        # handle to learn that costs a host-wide enumeration on Windows; this list is
        # where nearly all of them came from, because short-lived tool children are
        # job members that finish between the two reads.
        table = self._parents
        for pid in pids:
            if pid in known:
                continue
            known.add(pid)
            if table and pid not in table:
                continue
            handle = self._handle(pid)
            if handle is None:
                continue
            extra.append(handle)
        return extra

    def _collect_session(
        self, session: Session, conn_map: dict[int, list[Any]]
    ) -> list[OwnedProcess]:
        if psutil is None or session.record.pid <= 0:
            return []
        # Ended sessions stay listed (the user keeps them for scrollback) with
        # record.pid never cleared. Walking that pid is the one place the
        # PID+creation-time discipline used to be skipped: Windows recycles pids
        # aggressively, so an unrelated tree would be attributed to the dead
        # session as high-confidence evidence, with terminate offered on it.
        if session.record.state in {"exited", "crashed"}:
            return []
        processes = self._tree_handles(session.record.pid, MAX_PROCESSES_PER_SESSION)
        if not processes:
            return []
        # The root's creation time was captured at spawn; a mismatch means this
        # pid now belongs to someone else. Sessions adopted from an older
        # supervisor have no reference and fall back to pid-only, as before.
        expected_start = session.record.root_started_at
        if expected_start is not None:
            try:
                actual_start = float(processes[0].create_time())
            except Exception:  # noqa: BLE001 - psutil raises provider-specific errors
                return []
            if abs(actual_start - expected_start) > _CREATE_TIME_TOLERANCE_SECONDS:
                return []
        # Only now that the root is fingerprint-verified is job membership safe to
        # trust: the job handle is keyed to this session, so if the root turned out
        # to be a recycled pid its job would describe someone else's tree.
        job_only = self._job_handles(session.record.id, processes)
        processes = [*processes, *job_only][:MAX_PROCESSES_PER_SESSION]
        job_only_pids = {int(handle.pid) for handle in job_only}
        result: list[OwnedProcess] = []
        for process in processes:
            pid = int(process.pid)
            source = (
                "session_root"
                if pid == session.record.pid
                else "job_membership"
                if pid in job_only_pids
                else "parent_walk"
            )
            observed = self._observe_owned(process, session, conn_map, attribution_source=source)
            if observed is not None:
                result.append(observed)
        by_pid = {item.pid: item for item in result}
        for item in result:
            lineage: list[dict[str, Any]] = []
            parent = item.parent_pid
            visited: set[int] = set()
            while parent and parent in by_pid and parent not in visited and len(lineage) < 32:
                visited.add(parent)
                ancestor = by_pid[parent]
                lineage.append({"pid": ancestor.pid, "creation_time": ancestor.started_at})
                parent = ancestor.parent_pid
            item.parent_lineage = lineage
        return result

    def _collect_inherited(
        self,
        conn_map: dict[int, list[Any]],
        claimed_pids: set[int],
        infrastructure: set[tuple[int, float]],
    ) -> list[OwnedProcess]:
        """Loopback servers outside every session tree, owned by the session they inherited.

        A server an agent starts to outlive one tool call is routinely detached: its
        launching shell exits, Windows keeps the dead pid as its parent, and it was
        never in the session's job, so neither the walk nor job membership reaches
        it. For Claude Code on Windows the job half is swe-mux's own: its Bash tool
        runs in Git Bash, whose MSYS2 runtime breaks every child away from a job that
        permits breakaway, which the session jobs do (measured 2026-12-07,
        `runtime-rules.md` "Open gap"). Claude Code's background shells do this
        since 2.1.337, as Codex's one-shot shell always did (measured 2026-12-06: a
        Vite server Claude started
        got no row, no route and no Preview, and outlived its session). What the
        server keeps is the environment it was started with, which carries the
        `MUX_SESSION_ID` every session is spawned with (`session.py`) - a signal that
        survives any process topology. The operator chose it over an
        agent-declared registration (engineering roadmap Q66).

        Narrow on purpose. Only a process holding a loopback listener is read, only
        one no session's walk or job claimed (an ambiguous claim is not settled
        here), never swe-mux's own processes, and only for a live session whose root
        started before it, so an identity cannot be credited to a session that could
        not have passed it on. A row built here ages like any other once its session
        ends (`_revalidate_unseen`), which is what shows a server that outlived its
        session. Nothing here lowers a priority, unlike the walk: the variable is
        inherited at any distance - a long-lived app launched from a pane carries it
        too - and a row is a weaker act than a priority change.
        """
        if psutil is None or not hasattr(psutil, "Process"):
            return []
        listening = getattr(psutil, "CONN_LISTEN", "LISTEN")
        own_pid = os.getpid()
        verdicts: dict[int, tuple[int | None, float, str | None]] = {}
        result: list[OwnedProcess] = []
        reads = 0
        for pid, connections in conn_map.items():
            if pid <= 0 or pid == own_pid or pid in claimed_pids:
                continue
            if not any(
                connection.status == listening
                and connection.laddr
                and listener_record(str(connection.laddr.ip), int(connection.laddr.port))[
                    "loopback"
                ]
                for connection in connections
            ):
                continue
            parent = self._parents.get(pid)
            verdict = self._inherited.get(pid)
            if verdict is None or (parent is not None and parent != verdict[0]):
                if reads >= MAX_INHERITED_READS_PER_PASS:
                    continue
                reads += 1
                verdict = self._read_inherited(pid, parent, infrastructure)
                if verdict is None:
                    continue
            verdicts[pid] = verdict
            _parent, created, session_id = verdict
            if session_id is None or self._is_infrastructure((pid, created), infrastructure):
                continue
            session = self.sessions.sessions.get(session_id)
            if session is None or session.record.state in {"exited", "crashed"}:
                continue
            record = session.record
            root_started = getattr(record, "root_started_at", None)
            if root_started is not None and created + _CREATE_TIME_TOLERANCE_SECONDS < float(
                root_started
            ):
                self._diagnose_once(
                    "inherited_identity_predates_session",
                    (pid, created, session_id),
                    pid=pid,
                    creation_time=created,
                    session_id=session_id,
                    session_root_started_at=root_started,
                )
                continue
            handle = self._handle(pid)
            if handle is None:
                continue
            observed = self._observe_owned(
                handle, session, conn_map, attribution_source="inherited_environment"
            )
            if observed is None:
                continue
            if abs(float(observed.started_at or 0.0) - created) > _CREATE_TIME_TOLERANCE_SECONDS:
                # The pid was recycled since it was read; read it again next pass.
                verdicts.pop(pid, None)
                continue
            previous = self.owned.get((pid, created))
            if previous is None or previous.attribution_source != "inherited_environment":
                log.info(
                    "process attributed by inherited session identity pid=%d "
                    "creation_time=%.3f session_id=%s executable=%s listeners=%s",
                    pid,
                    created,
                    session_id,
                    observed.executable,
                    ",".join(f"{item['host']}:{item['port']}" for item in observed.listeners),
                )
            result.append(observed)
        self._inherited = verdicts
        return result

    def _classify_test_runners(
        self, result: list[OwnedProcess], infrastructure: set[tuple[int, float]]
    ) -> None:
        """Say which loopback servers a test runner started.

        A browser-test run starts real servers as fixtures - Playwright's `webServer`
        entries, a pytest fixture's `http.server` - and they answer `GET /` with HTML
        like any dev server, so the probe listed every one as a Preview. One sharded
        Playwright run put sixteen rows under one session for the five minutes it ran
        (open-calc, 2026-12-20: eight parts, each an editor and a fixtures server).
        What separates them from a dev server an agent started is the process that
        launched them, so each listener's live lineage is read once, up to
        `MAX_TEST_RUNNER_DEPTH` ancestors, and matched by `command_test_runner`.

        Only listeners are read, because only a listener can become a Preview, and a
        verdict is never revisited (`_observe_owned` carries it). A listener whose
        runner exited before its first pass reads `""` and is probed as before; that
        is the one case this cannot see, and it is the old behaviour rather than a
        new failure.
        """
        budget = MAX_TEST_RUNNER_WALKS_PER_PASS
        # pid -> (creation time, command), or None when unreadable or swe-mux's own.
        # Ancestors are shared across a run's servers, so one pass reads each once.
        ancestors: dict[int, tuple[float, str] | None] = {}
        for item in result:
            if budget <= 0:
                return
            if not item.test_runner_pending():
                continue
            budget -= 1
            item.test_runner = self._test_runner_of(item, infrastructure, ancestors)
            if item.test_runner:
                log.info(
                    "listener started by a test runner pid=%d session_id=%s runner=%s "
                    "listeners=%s",
                    item.pid,
                    item.session_id,
                    item.test_runner,
                    ",".join(f"{entry['host']}:{entry['port']}" for entry in item.listeners),
                )

    def _test_runner_of(
        self,
        item: OwnedProcess,
        infrastructure: set[tuple[int, float]],
        ancestors: dict[int, tuple[float, str] | None],
    ) -> str:
        """The runner in ``item``'s own command or live lineage, else ``""``.

        The walk follows `_parents`, so it needs the same guard every downward walk
        here has: Windows keeps a dead parent's pid in the child's record and recycles
        pids, so a link is followed only while the parent was created no later than
        its child. A broken link ends the walk rather than skipping past it, because
        everything above a recycled pid belongs to some other tree. So does any of
        swe-mux's own processes: the supervisor parents every session, and nothing
        above a session root is the session's.
        """
        runner = command_test_runner(item.command)
        if runner:
            return runner
        child_started = float(item.started_at or 0.0)
        pid = item.parent_pid
        for _ in range(MAX_TEST_RUNNER_DEPTH):
            if pid is None or pid <= 0 or pid == item.pid:
                return ""
            if pid not in ancestors:
                ancestors[pid] = self._read_ancestor(pid, infrastructure)
            entry = ancestors[pid]
            if entry is None:
                return ""
            created, command = entry
            if created > child_started + _CREATE_TIME_TOLERANCE_SECONDS:
                return ""
            runner = command_test_runner(command)
            if runner:
                return runner
            child_started = created
            pid = self._parents.get(pid)
        return ""

    def _read_ancestor(
        self, pid: int, infrastructure: set[tuple[int, float]]
    ) -> tuple[float, str] | None:
        """``(creation time, command)`` for one ancestor, or None to end the walk.

        A shell is walked through but its command is reported empty, so it never
        matches. Its command line is a script, not one program: an agent's Bash tool
        runs `bash -c "npm run dev & npx playwright test"` as one process, and
        matching that would mark the dev server a fixture. A real runner always runs
        as its own process below the shell (`node ...cli.js test`, `python -m
        pytest`), so nothing is lost (measured live 2026-12-20: a control server
        started in the same command as a fake runner was marked until this rule).
        """
        handle = self._handle(pid)
        if handle is None:
            return None
        try:
            created = float(handle.create_time())
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            return None
        if self._is_infrastructure((pid, created), infrastructure):
            return None
        name, command, _hash = self._identity(handle, pid)
        if is_shell_name(name):
            return (created, "")
        return (created, command)

    def _read_inherited(
        self, pid: int, parent: int | None, infrastructure: set[tuple[int, float]]
    ) -> tuple[int | None, float, str | None] | None:
        """``(parent, creation time, inherited session id)`` for one listener, read once.

        ``None`` when the process is gone, so nothing is remembered for it. A process
        whose environment cannot be read (another user's, a protected one) or that
        is swe-mux's own is remembered with no identity, so it is never read again.
        """
        if process_exited(pid):
            return None
        try:
            handle = psutil.Process(pid)
            created = float(handle.create_time())
        except psutil.NoSuchProcess:
            return None
        except (psutil.AccessDenied, OSError):
            return (parent, 0.0, None)
        if self._is_infrastructure((pid, created), infrastructure):
            return (parent, created, None)
        try:
            environment = handle.environ()
        except psutil.NoSuchProcess:
            return None
        except (psutil.AccessDenied, OSError):
            log.debug("inherited identity unreadable pid=%d", pid)
            return (parent, created, None)
        session_id = str(environment.get("MUX_SESSION_ID") or "").strip() or None
        log.debug("inherited identity read pid=%d session_id=%s", pid, session_id or "-")
        if session_id is not None and len(self._handles) < MAX_HANDLE_CACHE:
            # The handle is already built; the attribution that follows reuses it.
            captured = parent if parent is not None else int(handle.ppid())
            self._handles[pid] = (handle, captured)
        return (parent, created, session_id)

    def _observe_owned(
        self,
        process: Any,
        session: Session,
        conn_map: dict[int, list[Any]],
        *,
        attribution_source: str,
    ) -> OwnedProcess | None:
        """One sampled reading of a process this pass attributes to ``session``.

        Every attribution source builds its row here, so a walked descendant, a job
        member and a server attributed by its inherited identity are sampled, aged
        and persisted identically; only the evidence they carry differs. ``None``
        when the process vanished or refused the read mid-sample.
        """
        pid = int(process.pid)
        observed_at = time.time()
        # Only cpu_times and memory_info actually move between passes. Name and
        # command line are fixed for the life of a process, so they come from the
        # identity cache instead of a per-tick remote-PEB read.
        executable, command, identity_hash = self._identity(process, pid)
        try:
            with process.oneshot():
                started_at = float(process.create_time())
                cpu_times = process.cpu_times()
                memory = int(process.memory_info().rss)
            parent_pid = self._parents.get(pid)
            if parent_pid is None:
                parent_pid = int(process.ppid())
            sample_key = (pid, started_at)
            sampled_at = time.monotonic()
            total_cpu = float(cpu_times.user + cpu_times.system)
            previous = self._cpu_samples.get(sample_key)
            cpu = (
                max(0.0, (total_cpu - previous[1]) / (sampled_at - previous[0]) * 100)
                if previous and sampled_at > previous[0]
                else 0.0
            )
            self._cpu_samples[sample_key] = (sampled_at, total_cpu)
            listeners, connections = self._network_from(pid, conn_map)
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            self._forget(pid)
            return None
        conditions: list[str] = []
        if cpu >= 90:
            conditions.append("high_cpu")
        if memory >= HIGH_MEMORY_BYTES:
            conditions.append("high_memory")
        if listeners and time.time() - session.record.last_activity_ts >= NO_OUTPUT_SECONDS:
            conditions.append("no_pty_output")
        existing = self.owned.get((pid, started_at))
        observed = OwnedProcess(
            pid,
            parent_pid,
            session.record.id,
            executable,
            command,
            started_at,
            None,
            round(cpu, 1),
            memory,
            listeners,
            conditions,
            connections,
            project_id=session.record.project_id,
            agent_run_id=session.record.agent_run_id,
            identity_id=process_identity(session.record.id, pid, started_at),
            command_hash=identity_hash,
            job_assignment=session.record.process_job_assignment,
            first_seen=existing.first_seen if existing else observed_at,
            last_seen=observed_at,
            last_verified_at=observed_at,
            startup_revalidated=existing.startup_revalidated if existing else False,
            attribution_version=PROCESS_ATTRIBUTION_VERSION,
            attribution_source=attribution_source,
            last_attributed_at=observed_at,
            last_job_confirmed_at=(
                observed_at
                if attribution_source == "job_membership"
                else existing.last_job_confirmed_at
                if existing
                else None
            ),
            # Once read, a lineage verdict is the process's for life: the runner
            # that started a fixture server usually exits first, and a re-read
            # after that would find nothing above it.
            test_runner=existing.test_runner if existing else None,
        )
        if attribution_source == "job_membership":
            # Same state and confidence as a walked descendant -- the process
            # is live and provably this session's -- but the reason names the
            # evidence, so an operator seeing a parentless row in the tree can
            # tell "detached, job-owned" from "lineage not sampled".
            observed.evidence_reason = "live_job_object_member"
        elif attribution_source == "inherited_environment":
            # Outside every session tree and job, owned by what it inherited
            # (`_collect_inherited`). Medium: the variable is the session's own
            # stamp, but it is inherited at any distance and read from the
            # process rather than from the OS's own bookkeeping.
            observed.evidence_reason = "inherited_session_environment"
            observed.confidence = "medium"
        return observed

    def _network_for(self, process: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        if psutil is None:
            return [], []
        listeners: list[dict[str, Any]] = []
        established: list[dict[str, Any]] = []
        try:
            connections = process.net_connections(kind="inet")
        except (psutil.AccessDenied, psutil.NoSuchProcess, OSError):
            return listeners, established
        for connection in connections:
            if not connection.laddr:
                continue
            if connection.status == psutil.CONN_LISTEN:
                listeners.append(
                    listener_record(str(connection.laddr.ip), int(connection.laddr.port))
                )
            elif connection.status == psutil.CONN_ESTABLISHED and connection.raddr:
                established.append(
                    {
                        "local_host": str(connection.laddr.ip),
                        "local_port": int(connection.laddr.port),
                        "remote_host": str(connection.raddr.ip),
                        "remote_port": int(connection.raddr.port),
                    }
                )
        return listeners, established

    def _network_from(
        self, pid: int, conn_map: dict[int, list[Any]]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        if psutil is None:
            return [], []
        listeners: list[dict[str, Any]] = []
        established: list[dict[str, Any]] = []
        for connection in conn_map.get(pid, ()):
            if not connection.laddr:
                continue
            if connection.status == psutil.CONN_LISTEN:
                record = listener_record(str(connection.laddr.ip), int(connection.laddr.port))
                others = self._listen_index.get((record["host"], record["port"]), frozenset())
                if len(others - {pid}) > 0:
                    # Another process holds this same port. Which of them a client
                    # reaches is the kernel's choice, so the row says so rather than
                    # presenting this one as the server at that address.
                    record["shared_with"] = sorted(others - {pid})
                listeners.append(record)
            elif connection.status == psutil.CONN_ESTABLISHED and connection.raddr:
                established.append(
                    {
                        "local_host": str(connection.laddr.ip),
                        "local_port": int(connection.laddr.port),
                        "remote_host": str(connection.raddr.ip),
                        "remote_port": int(connection.raddr.port),
                    }
                )
        return listeners, established

    def _listeners_for(self, process: Any) -> list[dict[str, Any]]:
        return self._network_for(process)[0]

    async def snapshot(
        self, session_id: str, *, force: bool = False, include_ended: bool = False
    ) -> dict[str, Any]:
        if session_id not in self.sessions.sessions and not any(
            item.session_id == session_id for item in self.owned.values()
        ):
            raise NotFound(session_id, kind="session")
        if not self.available:
            session = self.sessions.sessions.get(session_id)
            record = session.record if session else None
            return {
                "available": False,
                "diagnostic": "psutil is not installed in the active environment",
                "session_id": session_id,
                "project_scope_id": record.trusted_scope_id if record else None,
                "repo_group_id": (
                    record.run_repo_group_id
                    if record and record.agent_run_id
                    else record.spawn_repo_group_id
                    if record
                    else None
                ),
                "processes": [],
                "ownership_diagnostics": list(self._ownership_diagnostics),
            }
        await self._ensure_sampled(force=force)
        processes = [
            item.snapshot()
            for item in self.owned.values()
            if item.session_id == session_id and (include_ended or item.exited_at is None)
        ]
        processes.sort(key=lambda item: (item["exited_at"] is not None, item["pid"]))
        live_session = self.sessions.sessions.get(session_id)
        record = live_session.record if live_session else None
        evidence = next(
            (item for item in self.owned.values() if item.session_id == session_id), None
        )
        return {
            "available": True,
            "session_id": session_id,
            "project_id": record.project_id
            if record
            else evidence.project_id
            if evidence
            else None,
            "project_scope_id": record.trusted_scope_id if record else None,
            "repo_group_id": (
                record.run_repo_group_id
                if record and record.agent_run_id
                else record.spawn_repo_group_id
                if record
                else None
            ),
            "processes": processes[:MAX_PROCESSES_PER_SESSION],
            "ownership_diagnostics": list(self._ownership_diagnostics),
        }

    async def snapshot_all(
        self, *, include_ended: bool = False, unique_memory: bool = False
    ) -> dict[str, Any]:
        """Return one coherently sampled process tree for every live mux session.

        Ended records are excluded by default. They carry no available action,
        are already absent from every total, and their durable history lives in
        `process_evidence`; including them would only grow a polled payload with
        rows the operator cannot act on.

        ``unique_memory`` adds per-process and total USS. It is opt-in because it is
        ~200x the cost of the RSS already sampled, so only user-opened views ask.
        """
        if not self.available:
            return {
                "available": False,
                "system_cpu_pct": None,
                "diagnostic": "psutil is not installed in the active environment",
                "sessions": [],
                "totals": {
                    "processes": 0,
                    "cpu_pct": 0.0,
                    "memory_bytes": 0,
                    "listeners": 0,
                    "connections": 0,
                },
                "daemon": self._daemon_resources,
                "ownership_diagnostics": list(self._ownership_diagnostics),
            }
        await self._ensure_sampled()
        groups: list[dict[str, Any]] = []
        all_processes: list[dict[str, Any]] = []
        # One pass over the owned processes, not one per session. The projection is
        # unchanged: `by_session` reproduces the per-session filter, and
        # `project_of_session` the first-match fallback the group used, both in the
        # same `self.owned` iteration order the comprehensions walked.
        by_session: dict[str, list[dict[str, Any]]] = {}
        project_of_session: dict[str, str | None] = {}
        for owned in self.owned.values():
            project_of_session.setdefault(owned.session_id, owned.project_id)
            if include_ended or owned.exited_at is None:
                by_session.setdefault(owned.session_id, []).append(owned.snapshot())
        session_ids = list(self.sessions.sessions)
        session_ids.extend(sorted(set(project_of_session) - set(self.sessions.sessions)))
        for session_id in session_ids:
            session = self.sessions.sessions.get(session_id)
            processes = by_session.get(session_id, [])
            processes.sort(key=lambda item: (item["exited_at"] is not None, item["pid"]))
            # A session whose processes have all ended contributes nothing to act
            # on. Keep live sessions listed even while empty so the operator can
            # still see the session itself; drop dead sessions entirely. A
            # survivor (escaped/suspected_orphan) is never ended, so a session
            # holding one still appears.
            if not processes and session is None:
                continue
            all_processes.extend(processes)
            groups.append(
                {
                    "session_id": session_id,
                    "project_id": (
                        session.record.project_id if session else project_of_session.get(session_id)
                    ),
                    "project_scope_id": session.record.trusted_scope_id if session else None,
                    "repo_group_id": (
                        session.record.run_repo_group_id
                        if session and session.record.agent_run_id
                        else session.record.spawn_repo_group_id
                        if session
                        else None
                    ),
                    "processes": processes[:MAX_PROCESSES_PER_SESSION],
                }
            )
        live = [item for item in all_processes if item["exited_at"] is None]
        daemon = self._daemon_resources
        totals: dict[str, Any] = {
            "processes": len(live),
            "cpu_pct": round(sum(float(item["cpu_pct"]) for item in live), 1),
            "memory_bytes": sum(int(item["memory_bytes"]) for item in live),
            "listeners": sum(len(item["listeners"]) for item in live),
            "connections": sum(len(item["connections"]) for item in live),
        }
        if unique_memory:
            daemon_members = list(daemon.get("members") or [])
            pids = [int(item["pid"]) for item in live]
            pids.extend(int(item["pid"]) for item in daemon_members)
            unique_by_pid = await self._unique_memory(pids)
            for item in all_processes:
                item["memory_unique_bytes"] = unique_by_pid.get(int(item["pid"]))
            daemon = dict(daemon)
            daemon["members"] = [
                {**item, "memory_unique_bytes": unique_by_pid.get(int(item["pid"]))}
                for item in daemon_members
            ]
            daemon["memory_unique_bytes"] = sum(
                unique_by_pid.get(int(item["pid"]), 0) for item in daemon_members
            )
            totals["memory_unique_bytes"] = sum(
                unique_by_pid.get(int(item["pid"]), 0) for item in live
            )
        return {
            "available": True,
            "system_cpu_pct": self._system_cpu_pct,
            "sessions": groups,
            "daemon": daemon,
            "totals": totals,
            "ownership_diagnostics": list(self._ownership_diagnostics),
        }

    async def snapshot_summary_all(self) -> dict[str, Any]:
        """Return the fields used by always-mounted resource and process-watch surfaces.

        Full ownership evidence, process identity, parent lineage, connections, and daemon
        members belong to the explicitly opened inspector. Re-sending them on the app's
        background watch interval made an idle remote browser consume more bandwidth than an
        active terminal.
        """

        snapshot = await self.snapshot_all()
        if not snapshot.get("available"):
            return snapshot
        process_fields = {
            "pid",
            "command",
            "exited_at",
            "cpu_pct",
            "memory_bytes",
            "listeners",
            "server_eligible",
        }
        sessions = []
        for group in snapshot["sessions"]:
            sessions.append(
                {
                    "session_id": group["session_id"],
                    "project_id": group.get("project_id"),
                    "processes": [
                        {key: value for key, value in process.items() if key in process_fields}
                        for process in group["processes"]
                    ],
                }
            )
        daemon = dict(snapshot["daemon"])
        daemon.pop("members", None)
        return {
            "available": True,
            "system_cpu_pct": snapshot.get("system_cpu_pct"),
            "sessions": sessions,
            "daemon": daemon,
            "totals": snapshot["totals"],
        }

    def _owned_live(
        self, session_id: str, pid: int, identity_id: str | None = None
    ) -> tuple[Any, OwnedProcess]:
        if psutil is None:
            raise ValueError(ui_message("processes.dfa823b9f8"))
        matches = [
            item
            for item in self.owned.values()
            if item.session_id == session_id and item.pid == pid and item.exited_at is None
        ]
        if len(matches) != 1:
            raise ValueError(ui_message("processes.36c1941ecc"))
        item = matches[0]
        if item.attribution_version < PROCESS_ATTRIBUTION_VERSION:
            raise ValueError(ui_message("processes.288252adae"))
        # Deliberately re-derived here rather than read off the row's evidence. This
        # is the last gate before a signal, and it has to hold even when attribution
        # was wrong: a mislabelled desktop shell offered "Terminate tree" is the UI
        # closing itself, which no amount of correct escalation elsewhere excuses.
        if self._is_infrastructure(
            (item.pid, float(item.started_at or 0)),
            self._fingerprints(self._infrastructure_handles()),
        ):
            raise ValueError(ui_message("processes.eb6a4a617d"))
        if identity_id and item.identity_id != identity_id:
            raise ValueError(ui_message("processes.e6b73e93cf"))
        try:
            process = psutil.Process(pid)
            if abs(process.create_time() - (item.started_at or 0)) > 0.01:
                raise ValueError(ui_message("processes.c1c1d2bc79"))
        except psutil.NoSuchProcess as exc:
            raise ValueError(ui_message("processes.f788b75ef7")) from exc
        except (psutil.AccessDenied, OSError) as exc:
            raise ValueError(ui_message("processes.2b15fd491d")) from exc
        return process, item

    @staticmethod
    def _deliver(process: Any, pid: int, action: str, *, root_pid: int | None) -> bool:
        """Signal one verified process; True when it is a session root to interrupt.

        A session root is interrupted through its PTY, which only the daemon holds,
        so that one case is answered rather than delivered. Runs in a thread, here
        or in the worker (`process_service`), after `_owned_live` has verified the
        process; an action it does not know is refused only after that check, as it
        always was.
        """
        if action == "interrupt":
            if root_pid is not None and pid == root_pid:
                return True
            if os.name == "nt":
                # psutil rejects SIGINT on Windows, so this action was unusable
                # for every non-root descendant on the primary platform. A console
                # child in its own group takes CTRL_BREAK; anything else has no
                # interrupt at all, and saying so beats a raw psutil ValueError.
                try:
                    process.send_signal(getattr(signal, "CTRL_BREAK_EVENT", signal.SIGTERM))
                except (OSError, ValueError, psutil.Error) as exc:
                    raise ValueError(ui_message("processes.2fcb0bb3ca")) from exc
            else:
                process.send_signal(signal.SIGINT)
        elif action == "terminate":
            process.terminate()
        elif action == "terminate_tree":
            children = process.children(recursive=True)
            # Descendants of a fingerprint-verified root are part of the tree by
            # construction. Matching them against the owned set by *raw pid* let a
            # child that respawned since the last sample (a dev server restarting)
            # survive "terminate tree" while the user believed it was gone — and
            # let a recycled pid be matched on nothing but its number.
            for child in reversed(children):
                with suppress(psutil.Error, OSError):
                    child.terminate()
            process.terminate()
        else:
            raise ValueError(ui_message("processes.db69f182d8"))
        return False

    async def _remote_act(
        self, session_id: str, pid: int, action: str, identity_id: str | None
    ) -> bool | None:
        """Verify and signal in the worker; None when there is none to ask.

        The worker holds the handles and the fresh process table the check is made
        against. A lost reply must never lead to a second signal in the daemon.
        """
        if not self._worker_enabled():
            return None
        if not self._worker_synced():
            raise ValueError(ui_message("processes.dfa823b9f8"))
        from .worker_host import WorkerUnavailable

        worker = self._worker
        assert worker is not None
        try:
            reply, _ = await worker.call(
                "processes",
                "act",
                {
                    "session_id": session_id,
                    "pid": pid,
                    "action": action,
                    "identity_id": identity_id,
                },
                timeout_seconds=30.0,
            )
        except (WorkerUnavailable, TimeoutError) as exc:
            raise ValueError(ui_message("processes.dfa823b9f8")) from exc
        except RemoteError as exc:
            raise RuntimeError(ui_message("processes.b4dd515702", value1=exc.error)) from exc
        refused = reply.get("refused")
        if isinstance(refused, str):
            raise ValueError(refused)
        return bool(reply.get("root_interrupt"))

    async def act(
        self,
        session_id: str,
        pid: int,
        action: str,
        *,
        identity_id: str | None = None,
    ) -> dict[str, Any]:
        await self._ensure_sampled(force=True)
        session = self.sessions.sessions.get(session_id)
        root_pid = session.record.pid if session else None
        remote = await self._remote_act(session_id, pid, action, identity_id)
        if remote is not None:
            root_interrupt = remote
        else:
            process, _ = self._owned_live(session_id, pid, identity_id)
            root_interrupt = await asyncio.to_thread(
                self._deliver, process, pid, action, root_pid=root_pid
            )
        if root_interrupt and session is not None:
            # The session's root is interrupted through its PTY - through the
            # terminal core's one writer, and deliberately unaccounted: a process
            # action is not operator input to the composer (`delivery-readiness.md`).
            session.terminal.write(b"\x03")
        await self.events.emit(
            "process_action",
            session_id=session_id,
            source="user",
            pid=pid,
            action=action,
        )
        # The action succeeded. A failing follow-up refresh must not tell the
        # operator that the signal failed and invite them to send it again.
        if remote is not None:
            with suppress(ValueError):
                await self._ensure_sampled(force=True)
        return await self.snapshot(session_id, force=remote is None)


def preview_id(project_id: str, scheme: str, host: str, port: int) -> str:
    """The routing identity of one preview endpoint, stable across daemon restarts.

    A preview id is not decoration: it is the path segment of the proxy route
    (`/preview/<id>/`), which is how a phone reaches a dev server over the
    tailnet, and PreviewPane offers a button to copy that URL. Minting it from
    `uuid4` made every such URL die on any daemon restart - a redeploy, a
    "Reload daemon", a crash - because the registry is rebuilt from scratch and
    the still-running server is re-detected under a fresh id. The server was
    never the casualty; the route to it was.

    Derived from the endpoint identity the registry already dedupes on
    (`_existing_endpoint`), so re-detecting the same server reproduces the same
    id. Session id is deliberately not in the material: ownership legitimately
    moves between sessions in the same Project (a frontend terminal often prints
    the backend's URL), and the existing code already reassigns it while keeping
    the id.
    """
    # chr(0) rather than a printable separator: a project id or host containing
    # the delimiter would otherwise let two different endpoints hash alike.
    material = chr(0).join((project_id, scheme, host, str(port)))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def static_preview_id(project_id: str, worktree: str, doc_root: str, entry: str) -> str:
    """The routing identity of one static document preview.

    Same contract as ``preview_id`` and for the same reason: the id is the path
    segment of ``/preview/<id>/``, which is the URL a phone opens over the
    tailnet, so re-previewing the same file must reproduce it exactly. Derived
    from what the registry dedupes a static preview on - the Project, the exact
    worktree, the served directory, and the entry file within it - and from
    nothing that legitimately changes underneath it. There is no session in the
    material because a static preview has no owning session at all.
    """
    material = chr(0).join(("static", project_id, worktree, doc_root, entry))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def static_preview_url(doc_root: str, entry: str) -> str:
    """The `file://` identity a static preview is displayed and titled by.

    Not a destination anything fetches - the daemon reads the bytes itself. It
    exists because every surface above the registry titles a preview by its
    ``url``, and "the absolute path of the document" is the honest answer to what
    a static preview points at.
    """
    absolute = Path(doc_root, entry).as_posix()
    return f"file:///{absolute.lstrip('/')}"


@dataclass(slots=True)
class PreviewRegistration:
    id: str
    session_id: str
    project_id: str
    url: str
    host: str
    port: int
    source: str
    created_at: float
    project_scope_id: str | None = None
    repo_group_id: str | None = None
    viewport: str = "responsive"
    # Every live listener needs a routing identity, but only browser-facing or
    # explicitly opened endpoints belong in navigation.
    listed: bool = True
    # ``loopback`` proxies to a session-owned development server; ``static``
    # serves a directory of the Project checkout from the daemon itself. The two
    # share every surface above the fetch - the proxy route, the sidebar row, the
    # workspace leaf, capture, external open - and differ only in where the bytes
    # come from, which is why this is a field rather than a second registry.
    kind: str = "loopback"
    # A loopback preview is known by host:port. A static one has neither, so its
    # file name is the only thing that identifies it on a tab or a sidebar row.
    label: str = ""
    # Static only: the absolute directory served. Serving the directory rather
    # than the single file is what makes a page's own ``./style.css`` and
    # ``../assets/x.png`` resolve.
    doc_root: str = ""
    # The page a pane opens at, relative to the route's root and without a leading
    # slash. Static: the entry file within ``doc_root``. Loopback: the path, query
    # and fragment of the last URL the user opened for this endpoint ("" for the
    # server's root; `loopback_entry`). It is
    # never part of ``url``, which stays the bare origin for a loopback preview: a
    # path folded into the proxy base rebased every root-relative asset under it,
    # and turned a printed ``/page.html`` into a request for ``/page.html/``.
    entry: str = ""
    # Loopback only: the listener is a plain file server (``python -m http.server``,
    # ``http-server``, ...) with no reload of its own, so the pane follows file
    # changes by default. A dev server with HMR reloads itself, and a second reload
    # from the pane would throw its state away.
    static_server: bool = False
    # Static only: the same directory expressed relative to the checkout root
    # ("" when it *is* the root). The Project file watcher speaks in checkout
    # relative paths, so without this the browser would have to subtract one
    # absolute path from another across two path syntaxes to know which change
    # events belong to this preview.
    doc_root_relative: str = ""
    # Static only: the exact worktree root the doc root was resolved inside, or
    # "" for the Project root. Without it a preview opened from a worktree file
    # tab would silently serve the primary checkout's copy of the same path.
    worktree: str = ""

    def snapshot(self) -> dict[str, Any]:
        return asdict(self)


class PreviewDestinationReserved(ValueError):
    """A Preview may never point at a listener that belongs to swe-mux itself.

    swe-mux's own origin is not a development server. Registered as one, it entered
    every sibling preview's route table, and the runtime bridge then treated each
    same-origin URL in those documents as a Project service and re-prefixed it on
    every mutation - an unbounded loop in whichever renderer drew the page, which in
    the desktop app was the app's own (2026-09-24). The transport answers 409 with
    ``code`` so the browser can open such a link externally instead of reporting a
    failure.
    """

    code = "preview_destination_reserved"


#: `/preview/<id>/...` - a link that is already a Preview route rather than a server.
_PREVIEW_ROUTE_PATH = re.compile(r"^/preview/([^/]+)/")

#: Commands that start a plain file server: one that serves bytes off disk and has
#: no reload channel of its own. Matched against the listener's command line, so
#: each pattern names the program rather than a word that could appear in an
#: argument. Deliberately absent: `live-server` and every bundler dev server, which
#: reload the page themselves.
_STATIC_FILE_SERVER_COMMANDS = (
    re.compile(r"(?:^|\s)-m\s+(?:http\.server|SimpleHTTPServer)(?:\s|$)"),
    re.compile(r"(?:^|[\s\\/])http-server(?:\.cmd|\.js)?(?:\s|$)"),
    re.compile(r"[\\/]node_modules[\\/]serve[\\/]"),
    re.compile(r"(?:^|\s)(?:npx|pnpm\s+dlx|bunx)(?:\.cmd)?\s+serve(?:\s|$)"),
    re.compile(r"(?:^|[\s\\/])php(?:\.exe)?\s+-S\s"),
    re.compile(r"(?:^|[\s\\/])ruby(?:\.exe)?\s+-run\s+-e\s+httpd"),
    re.compile(r"(?:^|[\s\\/])(?:miniserve|static-web-server)(?:\.exe)?(?:\s|$)"),
)


def _origin_url(scheme: str, host: str, port: int) -> str:
    """A loopback preview's proxy base: the origin and nothing below it."""
    netloc = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    return urlunsplit((scheme, netloc, "/", "", ""))


def is_static_file_server(command: str) -> bool:
    """Whether a listener's command line starts a plain file server."""
    return any(pattern.search(command) for pattern in _STATIC_FILE_SERVER_COMMANDS)


#: Test runners, by the name a log line and the Processes detail give them. Matched
#: against a whole command line (argv joined by spaces, so a token may be a path
#: holding spaces), so each pattern names the program and, where the program is also
#: something else, its test subcommand: `cargo test` and not `cargo run`, `go test`
#: and not `go run`. Deliberately absent: `npm test` and its siblings, which run
#: whatever a package's script says - the runner the script starts is matched instead.
_TEST_RUNNER_COMMANDS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # `npx playwright test`, `playwright.cmd test`, and what both end in:
    # `node ...\@playwright\test\cli.js test` (or the `playwright` package's cli.js).
    (
        "playwright",
        re.compile(
            r"(?:^|[\s\\/])playwright(?:\.cmd|\.ps1|\.exe)?\s+test(?:\s|$)"
            r"|[\\/]@?playwright[\\/](?:test[\\/])?cli\.js\s+test(?:\s|$)"
        ),
    ),
    ("vitest", re.compile(r"(?:^|[\s\\/])vitest(?:\.cmd|\.ps1|\.mjs|\.js)?(?:\s|$)")),
    (
        "jest",
        re.compile(r"(?:^|[\s\\/])jest(?:\.cmd|\.ps1|\.js)?(?:\s|$)|[\\/]jest-cli[\\/]bin[\\/]"),
    ),
    ("mocha", re.compile(r"(?:^|[\s\\/])_?mocha(?:\.cmd|\.ps1|\.js)?(?:\s|$)")),
    ("cypress", re.compile(r"(?:^|[\s\\/])cypress(?:\.cmd|\.ps1|\.exe)?\s+(?:run|open)(?:\s|$)")),
    (
        "pytest",
        re.compile(r"(?:^|\s)-m\s+pytest(?:\s|$)|(?:^|[\s\\/])(?:py\.test|pytest)(?:\.exe)?(?:\s|$)"),
    ),
    (
        "cargo test",
        re.compile(
            r"(?:^|[\s\\/])cargo(?:\.exe)?\s+(?:\+\S+\s+)?(?:test|nextest)(?:\s|$)"
            r"|(?:^|[\s\\/])cargo-nextest(?:\.exe)?(?:\s|$)"
        ),
    ),
    ("go test", re.compile(r"(?:^|[\s\\/])go(?:\.exe)?\s+test(?:\s|$)")),
    ("dotnet test", re.compile(r"(?:^|[\s\\/])dotnet(?:\.exe)?\s+test(?:\s|$)")),
    ("node --test", re.compile(r"(?:^|[\s\\/])node(?:\.exe)?\s+--test(?:[\s=]|$)")),
    ("bun test", re.compile(r"(?:^|[\s\\/])bun(?:\.exe)?\s+test(?:\s|$)")),
    ("deno test", re.compile(r"(?:^|[\s\\/])deno(?:\.exe)?\s+test(?:\s|$)")),
)


#: Shells, by executable name without `.exe`. A shell's command line is a script
#: that may name a runner beside anything else it starts, so the lineage walk never
#: matches one (`ProcessInspector._read_ancestor`).
_SHELL_NAMES = frozenset(
    {"bash", "sh", "zsh", "dash", "ksh", "fish", "nu", "cmd", "powershell", "pwsh"}
)


def is_shell_name(name: str) -> bool:
    """Whether an executable name is a command shell."""
    base = name.strip().rsplit("/", 1)[-1].rsplit("\\", 1)[-1].casefold()
    return base.removesuffix(".exe") in _SHELL_NAMES


def command_test_runner(command: str) -> str:
    """The test runner a command line starts, or ``""``.

    A loopback server under one is a fixture of a test run, not something to
    preview, so detection keeps it route-only (`PreviewRegistry.ensure_detected`).
    """
    for name, pattern in _TEST_RUNNER_COMMANDS:
        if pattern.search(command):
            return name
    return ""


@dataclass(frozen=True, slots=True)
class PreviewProbeResult:
    browser_preview: bool
    status: int | None
    content_type: str
    reason: str


def classify_preview_response(
    status: int, content_type: str, prefix: bytes, location: str = ""
) -> PreviewProbeResult:
    """Classify a bounded HTTP response as browser navigation or service plumbing."""
    media_type = content_type.partition(";")[0].strip().casefold()
    if 300 <= status < 400 and location:
        target = urlsplit(location)
        if not target.scheme and not target.netloc:
            return PreviewProbeResult(True, status, media_type, "relative_redirect")
    if not 200 <= status < 300:
        return PreviewProbeResult(False, status, media_type, f"http_status_{status}")
    if media_type in {"text/html", "application/xhtml+xml"}:
        return PreviewProbeResult(True, status, media_type, "html_content_type")
    if b"<html" in prefix.lstrip().lower()[:1024]:
        return PreviewProbeResult(True, status, media_type, "html_signature")
    return PreviewProbeResult(False, status, media_type, f"content_type_{media_type or 'missing'}")


async def probe_browser_preview(url: str) -> PreviewProbeResult:
    """Read only enough of one loopback endpoint to decide if it is browser-facing."""
    from aiohttp import ClientError, ClientSession, ClientTimeout

    timeout = ClientTimeout(total=1.5, sock_connect=0.5, sock_read=1.0)
    try:
        async with ClientSession(timeout=timeout) as client:
            async with client.get(
                url,
                allow_redirects=False,
                headers={
                    "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.1",
                    "User-Agent": "swe-mux-preview-detector/1",
                },
            ) as response:
                prefix = await response.content.read(PREVIEW_PROBE_PREFIX_BYTES)
                return classify_preview_response(
                    response.status,
                    response.headers.get("Content-Type", ""),
                    prefix,
                    response.headers.get("Location", ""),
                )
    except TimeoutError:
        return PreviewProbeResult(False, None, "", "timeout")
    except (ClientError, OSError) as exc:
        return PreviewProbeResult(False, None, "", type(exc).__name__)


class PreviewRegistry:
    def __init__(
        self,
        inspector: ProcessInspector,
        sessions: SessionManager,
        *,
        preview_probe: Callable[[str], Awaitable[PreviewProbeResult]] | None = None,
        store: PreviewStore | None = None,
        reserved_ports: Callable[[], Collection[int]] | None = None,
        pages: PreviewPages | None = None,
        accepts: Callable[[str, int], Awaitable[bool]] | None = None,
    ) -> None:
        self.inspector = inspector
        self.sessions = sessions
        self.items: dict[str, PreviewRegistration] = {}
        # Pages named for each (Project, port), by an agent or a link the user
        # opened; see `preview_pages.py`. Memory-only unless the daemon passes a
        # mirrored one.
        self.pages = pages or PreviewPages()
        self._listener_seen: dict[str, float] = {}
        self._preview_probe = preview_probe or probe_browser_preview
        # Which loopback address answers a `localhost` link no session's listener
        # explains; injectable because a test host may have no IPv6 loopback.
        self._accepts = accepts or loopback_accepts
        self._preview_probe_state: dict[str, tuple[str, int, float]] = {}
        # preview id -> (listening pids, answering pid) last logged as a shared port,
        # so the warning fires when a conflict appears or changes rather than per poll.
        self._conflicts_logged: dict[str, tuple[tuple[int, ...], int | None]] = {}
        # (session id, pid, port) already logged as an agent CLI's own listener, so
        # the skip is recorded once per listener rather than on every poll.
        self._agent_cli_listeners_logged: set[tuple[str, int, int]] = set()
        # (preview id, process identity) already logged as a test runner's fixture.
        self._test_runner_listeners_logged: set[tuple[str, str]] = set()
        # The loopback ports swe-mux itself serves on - the daemon's own port and
        # whatever its infrastructure (supervisor, desktop WebView2) listens on. A
        # callable because the infrastructure half is only known after sampling.
        self._reserved_ports = reserved_ports or (lambda: ())
        # Optional so every test that only exercises detection can omit it: a
        # detected preview is rediscovered and needs nothing from disk.
        self._store = store
        if store is not None:
            self._restore(store)

    @staticmethod
    def agent_cli_process(session: Any, process: dict[str, Any]) -> tuple[str, str] | None:
        """`(harness, signal)` when this process is an agent CLI itself, else None.

        An agent CLI's own ports are never probed. They are its plumbing - agy runs
        two local HTTPS servers for its language server - and a preview probe is a
        plaintext `GET /`. Go's HTTPS server logs every such request to stderr,
        which is the agent's own terminal, so each probe wrote a line into agy's
        screen and wrecked the frame it was drawing; the retry backoff repeated it at
        5, 10, 20, 40, 80 and 160 seconds and then every 5 minutes for the pane's life
        (measured 2026-11-21: the daemon was the only client of those ports). Nothing
        an agent CLI serves itself is a page anyone previews; what an agent starts -
        a dev server, a static file server - is a child process and is still probed.

        Three signals, any one sufficient, because the CLI is not always the root:
        an agent session's root pid, the pid the launch shim reported (which is also
        what covers an agent started from a shell pane), and the registry's own
        reading of the command line (`harness_for_command`), which covers an agent
        CLI run anywhere in a session's tree with no report at all - an agent
        launching another headless, or a shim-less launch. A task or shell
        session's root is never assumed, since there the root may be the server.
        """
        from .harness import harness_for_command, is_agent_harness
        from .session import agent_process_pid

        record = getattr(session, "record", None)
        backend = getattr(record, "backend", None)
        pid = process.get("pid")
        if isinstance(pid, int) and pid > 0:
            if is_agent_harness(backend) and pid == getattr(record, "pid", None):
                return str(backend), "session_root"
            if pid == agent_process_pid(session):
                return str(backend), "shim_report"
        executable = str(process.get("executable") or "")
        # `command` is the argv joined by spaces, so the entry script of a CLI run
        # through Node is one of its first few tokens rather than a parsed argv[1].
        tokens = str(process.get("command") or "").split()[1:6]
        for candidate in tokens or [""]:
            harness = harness_for_command(executable, (candidate,))
            if harness is not None:
                return harness, "command"
        return None

    def reserved_ports(self) -> frozenset[int]:
        """Loopback ports that belong to swe-mux and can never be a Preview destination."""
        try:
            return frozenset(int(port) for port in self._reserved_ports())
        except Exception:  # noqa: BLE001 - a failed lookup must not break previews
            log.exception("reserved preview port lookup failed")
            return frozenset()

    @staticmethod
    def _targets_swe_mux(item: PreviewRegistration, reserved: frozenset[int]) -> bool:
        return (
            item.kind == "loopback"
            and item.host in PREVIEW_LOOPBACK_HOSTS
            and item.port in reserved
        )

    def _restore(self, store: PreviewStore) -> None:
        """Bring approved previews back from the mirror.

        Their whole reason for existing is that mux cannot find them again on its
        own, so without this a redeploy - or an ordinary "Reload daemon" - silently
        cost the user every preview they had added by hand.

        An entry pointing at swe-mux itself is dropped and the mirror rewritten:
        registration refuses those now, and one written before that rule is the
        exact record that froze the desktop app on 2026-09-24.
        """
        dropped = 0
        migrated = 0
        reserved = self.reserved_ports()
        for record in store.load():
            try:
                item = PreviewRegistration(**record)
            except TypeError as exc:
                log.warning("skipping unrestorable preview %s (%s)", record.get("id"), exc)
                continue
            # Detection owns its own entries and re-creates them within a poll.
            # Restoring one would only race that with a stale session id.
            if item.source == "detected":
                continue
            if item.kind == "loopback" and self._split_legacy_path(item):
                migrated += 1
            if self._targets_swe_mux(item, reserved):
                dropped += 1
                log.warning(
                    "dropping restored preview preview_id=%s project_id=%s port=%d: "
                    "it points at swe-mux's own listener, not a development server",
                    item.id,
                    item.project_id,
                    item.port,
                )
                continue
            self.items[item.id] = item
        if self.items:
            log.info("restored %d approved preview(s)", len(self.items))
        if dropped or migrated:
            self._persist()

    @staticmethod
    def _split_legacy_path(item: PreviewRegistration) -> bool:
        """Move a path an older build folded into a loopback ``url`` into ``entry``.

        Those builds kept the printed path as the proxy base, so a mirror written by
        one carries `http://127.0.0.1:9763/docs/` where the base is now the origin.
        The id does not change - it was always derived from the origin alone.
        """
        parsed = urlsplit(item.url)
        if not parsed.path or parsed.path == "/":
            return False
        entry = loopback_entry(parsed.path)
        log.info(
            "preview migrated a path out of its proxy base preview_id=%s url=%s entry=%s",
            item.id,
            item.url,
            entry,
        )
        item.url = _origin_url(parsed.scheme, item.host, item.port)
        if not item.entry:
            item.entry = entry
        return True

    def _persist(self) -> None:
        """Mirror the approved set. Called on every change to it, never on detection."""
        if self._store is None:
            return
        self._store.save(
            [item.snapshot() for item in self.items.values() if item.source != "detected"]
        )

    def prune(self, now: float | None = None) -> list[PreviewRegistration]:
        """Drop detected previews whose server has stopped listening.

        A preview is registered against a listener this session owns, so when that
        listener goes away for good the preview points at nothing and must stop
        occupying a tab and a sidebar row. Liveness is only rechecked here, never
        assumed: a listener still up refreshes its timestamp, and only an absence
        longer than PREVIEW_LISTENER_GRACE_SECONDS reaps it, so a restarting dev
        server keeps its tab.

        User-approved previews are never reaped. mux could not attribute that
        listener to the session in the first place (it may be in WSL, Docker, or
        another process tree), so its absence from the owned set is not evidence
        that it stopped. Those stay until removed explicitly. Static previews are
        covered by the same rule for a stronger reason: they have no listener to
        observe at all, so there is no absence that could ever mean anything.
        """
        moment = time.time() if now is None else now
        live = self.inspector.live_listeners()
        removed: list[PreviewRegistration] = []
        for item in list(self.items.values()):
            if item.source != "detected":
                continue
            if (item.session_id, item.port, item.host) in live:
                self._listener_seen[item.id] = moment
                continue
            last_seen = self._listener_seen.setdefault(item.id, moment)
            if moment - last_seen >= PREVIEW_LISTENER_GRACE_SECONDS:
                del self.items[item.id]
                self._listener_seen.pop(item.id, None)
                self._preview_probe_state.pop(item.id, None)
                self._forget_pages_if_unserved(item)
                removed.append(item)
        return removed

    @staticmethod
    def _endpoint_key(url: str) -> tuple[str, str, int]:
        parsed = urlsplit(url)
        return (
            parsed.scheme,
            parsed.hostname or "",
            parsed.port or (443 if parsed.scheme == "https" else 80),
        )

    def _existing_endpoint(
        self, project_id: str, scheme: str, host: str, port: int
    ) -> PreviewRegistration | None:
        return next(
            (
                item
                for item in self.items.values()
                if item.project_id == project_id
                and item.kind == "loopback"
                and self._endpoint_key(item.url) == (scheme, host, port)
            ),
            None,
        )

    def _set_entry(self, item: PreviewRegistration, entry: str | None, *, reason: str) -> None:
        """Point a loopback preview's pane at the page the user just opened.

        ``None`` means the caller named no page (the listener scan), which must
        never overwrite one a person chose. An explicit root URL is a choice too,
        so ``""`` does overwrite.
        """
        if entry is None:
            return
        if item.kind == "loopback":
            # A link the user opened is a page they chose, so it joins the pages an
            # agent named and the newest of them is where a new pane opens.
            self.pages.note(
                item.project_id,
                item.port,
                [PageMark(entry, time.time(), "opened", item.session_id)],
            )
        if entry == item.entry:
            return
        log.info(
            "preview entry set preview_id=%s session_id=%s port=%d entry=%s previous=%s reason=%s",
            item.id,
            item.session_id,
            item.port,
            entry or "/",
            item.entry or "/",
            reason,
        )
        item.entry = entry

    def endpoint_previews(self, project_id: str, port: int) -> list[PreviewRegistration]:
        """The loopback registrations for one Project's port (one per host it binds)."""
        return [
            item
            for item in self.items.values()
            if item.kind == "loopback" and item.project_id == project_id and item.port == port
        ]

    def note_announced(
        self, project_id: str, session_id: str, pages: list[tuple[int, str]]
    ) -> list[str]:
        """Remember the pages an agent named; the ids of Previews whose pages changed.

        The first page a message names becomes the newest, so it is where a new
        pane opens. A page on swe-mux's own port is not a dev server's and is
        skipped. A route-only registration for the port is re-probed on the next
        scan, now against the named page as well as the root
        (`_listing_probe_urls`), because an agent naming a page is the strongest
        sign there is that the server serves one.
        """
        reserved = self.reserved_ports()
        by_port: dict[int, list[PageMark]] = {}
        now = time.time()
        for port, page in pages:
            if port in reserved:
                continue
            by_port.setdefault(port, []).append(PageMark(page, now, "announced", session_id))
        changed: list[str] = []
        for port, marks in by_port.items():
            if not self.pages.note(project_id, port, marks):
                continue
            previews = self.endpoint_previews(project_id, port)
            log.info(
                "preview page announced project_id=%s session_id=%s port=%d page=%s "
                "pages=%d previews=%s",
                project_id,
                session_id,
                port,
                marks[0].page or "/",
                len(marks),
                ",".join(item.id for item in previews) or "-",
            )
            for item in previews:
                if not item.listed:
                    self._preview_probe_state.pop(item.id, None)
                changed.append(item.id)
        return changed

    def _listing_probe_urls(self, item: PreviewRegistration, root_url: str) -> list[str]:
        """What to probe to decide whether a listener serves a page: its root, then
        the newest page named for it, so a server whose `/` is a 404 or an API still
        lists when an agent said where its page is."""
        urls = [root_url]
        named = self.pages.get(item.project_id, item.port)
        if named:
            page = named[0].page.split("#", 1)[0]
            if page:
                urls.append(root_url.rstrip("/") + "/" + page)
        return urls

    def _record_detected(
        self,
        session: Any,
        url: str,
        *,
        host: str,
        port: int,
        listed: bool = True,
        entry: str | None = None,
        static_server: bool | None = None,
    ) -> PreviewRegistration:
        parsed = urlsplit(url)
        existing = self._existing_endpoint(session.record.project_id, parsed.scheme, host, port)
        if existing is not None:
            self._set_entry(existing, entry, reason="opened")
            if static_server is not None:
                existing.static_server = static_server
            # Endpoint identity is project-wide. If it was first opened from a
            # terminal that merely printed another service's URL, retain its stable
            # Preview id but move ownership to the session that actually listens.
            existing.session_id = session.record.id
            existing.project_id = session.record.project_id
            existing.source = "detected"
            existing.project_scope_id = getattr(
                session.record,
                "trusted_scope_id",
                getattr(session.record, "project_scope_id", None),
            )
            existing.repo_group_id = getattr(session.record, "repo_group_id", None)
            existing.listed = existing.listed or listed
            if existing.listed:
                self._preview_probe_state.pop(existing.id, None)
            self._listener_seen[existing.id] = time.time()
            return existing
        item = PreviewRegistration(
            preview_id(session.record.project_id, parsed.scheme, host, port),
            session.record.id,
            session.record.project_id,
            _origin_url(parsed.scheme, host, port),
            host,
            port,
            "detected",
            time.time(),
            getattr(
                session.record,
                "trusted_scope_id",
                getattr(session.record, "project_scope_id", None),
            ),
            getattr(session.record, "repo_group_id", None),
            entry=entry or "",
            static_server=bool(static_server),
        )
        self.items[item.id] = item
        item.listed = listed
        self._listener_seen[item.id] = time.time()
        return item

    async def ensure_detected(self, project_id: str | None = None) -> None:
        """Register live project listeners without opening workspace tabs.

        Registrations are routing identities, not layout state. Keeping every live
        project service registered lets one sandboxed Preview safely reach another
        through mux while the user still chooses which service tabs to open.
        """
        snapshot_all = getattr(self.inspector, "snapshot_all", None)
        if snapshot_all is None:
            return
        snapshot = await snapshot_all()
        probe_targets: list[tuple[PreviewRegistration, str]] = []
        now = time.monotonic()
        reserved = self.reserved_ports()
        for group in snapshot.get("sessions", []):
            if project_id is not None and group.get("project_id") != project_id:
                continue
            session = self.sessions.sessions.get(str(group.get("session_id") or ""))
            if session is None:
                continue
            endpoints: dict[tuple[str, int], tuple[str, str, str, bool, str, bool]] = {}
            for process in group.get("processes", []):
                agent_cli = self.agent_cli_process(session, process)
                if agent_cli is not None:
                    self._note_agent_cli_listeners(session, process, *agent_cli)
                    continue
                for listener in process.get("listeners", []):
                    if listener.get("loopback") is not True:
                        continue
                    host = str(listener.get("host") or "")
                    port = int(listener.get("port") or 0)
                    url = str(listener.get("url") or "")
                    if host not in PREVIEW_LOOPBACK_HOSTS or not 1 <= port <= 65535 or not url:
                        continue
                    if port in reserved:
                        continue
                    scheme = urlsplit(url).scheme
                    key = (scheme, port)
                    current = endpoints.get(key)
                    if current is None or (host == "127.0.0.1" and current[0] != host):
                        process_identity = str(
                            process.get("identity_id")
                            or f"{process.get('pid')}:{process.get('started_at')}"
                        )
                        endpoints[key] = (
                            host,
                            url,
                            process_identity,
                            is_static_file_server(str(process.get("command") or "")),
                            str(process.get("test_runner") or ""),
                            process.get("test_runner_pending") is True,
                        )
            for (_, port), entry in endpoints.items():
                host, url, process_identity, static_server, test_runner, pending = entry
                # Registered either way: a route-only identity is what lets one
                # sandboxed Preview reach a sibling service, and what an explicit
                # action (a printed link, a Processes row) promotes.
                item = self._record_detected(
                    session,
                    url,
                    host=host,
                    port=port,
                    listed=False,
                    static_server=static_server,
                )
                if item.listed:
                    continue
                if test_runner:
                    # A fixture of a test run is not a page anyone asked to see, and
                    # a parallel run starts them by the dozen. Never probed, so never
                    # listed on its own; Processes and a link click still reach it.
                    self._note_test_runner_listener(
                        session, item, test_runner, process_identity
                    )
                    continue
                if pending:
                    # Its lineage is read on a later pass; probing first would list a
                    # test fixture before anything could say it was one.
                    continue
                previous = self._preview_probe_state.get(item.id)
                if previous is not None and previous[0] == process_identity and now < previous[2]:
                    continue
                attempts = (
                    previous[1] + 1
                    if previous is not None and previous[0] == process_identity
                    else 1
                )
                retry = min(
                    PREVIEW_PROBE_INITIAL_RETRY_SECONDS * (2 ** min(attempts - 1, 6)),
                    PREVIEW_PROBE_MAX_RETRY_SECONDS,
                )
                self._preview_probe_state[item.id] = (process_identity, attempts, now + retry)
                probe_targets.append((item, url))

        semaphore = asyncio.Semaphore(PREVIEW_PROBE_CONCURRENCY)

        async def classify(item: PreviewRegistration, root_url: str) -> None:
            for url in self._listing_probe_urls(item, root_url):
                if await classify_one(item, url):
                    return

        async def classify_one(item: PreviewRegistration, url: str) -> bool:
            try:
                async with semaphore:
                    result = await self._preview_probe(url)
            except Exception:
                log.exception(
                    "preview classification failed session_id=%s project_id=%s "
                    "preview_id=%s url=%s",
                    item.session_id,
                    item.project_id,
                    item.id,
                    url,
                )
                return False
            if result.browser_preview:
                item.listed = True
                self._preview_probe_state.pop(item.id, None)
                log.info(
                    "preview auto-listed session_id=%s project_id=%s preview_id=%s url=%s "
                    "status=%s content_type=%s reason=%s",
                    item.session_id,
                    item.project_id,
                    item.id,
                    url,
                    result.status,
                    result.content_type,
                    result.reason,
                )
                return True
            log.debug(
                "preview candidate retained session_id=%s project_id=%s preview_id=%s url=%s "
                "status=%s content_type=%s reason=%s",
                item.session_id,
                item.project_id,
                item.id,
                url,
                result.status,
                result.content_type,
                result.reason,
            )
            return False

        if probe_targets:
            await asyncio.gather(*(classify(item, url) for item, url in probe_targets))

    def _note_test_runner_listener(
        self, session: Any, item: PreviewRegistration, runner: str, process_identity: str
    ) -> None:
        """Log, once per listening process, that a test fixture stays route-only."""
        key = (item.id, process_identity)
        if key in self._test_runner_listeners_logged:
            return
        self._test_runner_listeners_logged.add(key)
        if len(self._test_runner_listeners_logged) > 4096:
            # Fixtures come and go by the dozen per run; the set only has to stop a
            # repeat line per poll, so forgetting old runs costs one more line each.
            self._test_runner_listeners_logged = {key}
        log.info(
            "preview detection keeps test-runner listener route-only session_id=%s "
            "project_id=%s preview_id=%s runner=%s url=%s",
            getattr(session.record, "id", ""),
            item.project_id,
            item.id,
            runner,
            item.url,
        )

    def _note_agent_cli_listeners(
        self, session: Any, process: dict[str, Any], harness: str, signal: str
    ) -> None:
        """Log, once per listener, that an agent CLI's own port was not probed."""
        session_id = str(getattr(session.record, "id", "") or "")
        pid = int(process.get("pid") or 0)
        for listener in process.get("listeners", []):
            port = int(listener.get("port") or 0)
            key = (session_id, pid, port)
            if not port or key in self._agent_cli_listeners_logged:
                continue
            self._agent_cli_listeners_logged.add(key)
            log.info(
                "preview detection skips agent CLI listener session_id=%s harness=%s "
                "signal=%s pid=%s host=%s port=%s",
                session_id,
                harness,
                signal,
                pid,
                listener.get("host"),
                port,
            )

    def routes_for_project(self, project_id: str) -> dict[str, str]:
        """Sibling service origins a preview document may reach through mux.

        swe-mux's own listeners never appear, whatever the registry holds: the page
        is served from that origin, so mapping it would make every same-origin URL in
        the document look like a service to re-route.
        """
        routes: dict[str, str] = {}
        reserved = self.reserved_ports()
        for item in self.items.values():
            if item.project_id != project_id:
                continue
            # A static preview has no origin to map: its `file://` url names bytes
            # on disk, not a service another preview could dial.
            if item.kind != "loopback":
                continue
            if self._targets_swe_mux(item, reserved):
                continue
            parsed = urlsplit(item.url)
            host = parsed.hostname or ""
            displayed_host = f"[{host}]" if ":" in host else host
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
            default_port = (parsed.scheme == "http" and port == 80) or (
                parsed.scheme == "https" and port == 443
            )
            origin = f"{parsed.scheme}://{displayed_host}"
            if not default_port:
                origin += f":{port}"
            routes[origin] = f"/preview/{item.id}/"
        return routes

    async def register(
        self, session_id: str, url: str, *, approved: bool = False, open_page: bool = False
    ) -> PreviewRegistration:
        session = self.sessions.resolve(session_id)
        try:
            parsed = urlsplit(url)
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
        except ValueError as exc:
            raise ValueError(ui_message("processes.5d613de01d")) from exc
        host = parsed.hostname or ""
        if parsed.scheme not in {"http", "https"}:
            raise ValueError(ui_message("processes.33448ef69e"))
        # `localhost` is accepted here and nowhere further in: it is resolved below
        # to one literal loopback address before anything is matched, recorded or
        # dialed. See LOCALHOST_PREVIEW_HOSTS.
        if host not in PREVIEW_LOOPBACK_HOSTS and host != "localhost":
            raise ValueError(ui_message("processes.7d92599cf8"))
        if parsed.username or parsed.password:
            raise ValueError(ui_message("processes.39b46288ce"))
        if not 1 <= port <= 65535:
            raise ValueError(ui_message("processes.5d613de01d"))
        if port in self.reserved_ports():
            # A copied Preview link (`http://127.0.0.1:<mux>/preview/<id>/...`) names a
            # registration that already exists: open that one. Anything else on this
            # port is swe-mux's own UI or API, which is never a development server.
            named = _PREVIEW_ROUTE_PATH.match(parsed.path or "")
            existing = self.items.get(named.group(1)) if named else None
            if existing is not None:
                log.info(
                    "preview link names an existing preview preview_id=%s session_id=%s",
                    existing.id,
                    session.record.id,
                )
                if named is not None and existing.kind == "loopback":
                    self._set_entry(
                        existing,
                        loopback_entry(parsed.path[named.end() :], parsed.query, parsed.fragment),
                        reason="copied_link",
                    )
                    if existing.source == "user-approved":
                        self._persist()
                return existing
            log.warning(
                "preview registration refused session_id=%s host=%s port=%d: the "
                "destination is swe-mux's own listener",
                session.record.id,
                host,
                port,
            )
            raise PreviewDestinationReserved(
                f"{host}:{port} is swe-mux itself, not a development server"
            )
        # A path below the root always names a page. A bare root names one only when
        # the caller says the URL is a link the user followed: selecting a server in
        # Processes sends its root too, and that must not undo the page they opened.
        # A query or fragment picks a view of the root page, so it names a page too.
        names_page = (
            open_page or parsed.path not in {"", "/"} or bool(parsed.query or parsed.fragment)
        )
        entry = loopback_entry(parsed.path, parsed.query, parsed.fragment) if names_page else None
        # Force one coherent process sample, then attribute this endpoint across the
        # whole Project. A frontend terminal often prints its backend URL; the URL
        # still belongs to the backend session, not whichever terminal was clicked.
        named_host = host
        candidates = LOCALHOST_PREVIEW_HOSTS if host == "localhost" else (host,)
        owner = None
        owner_command = ""
        project_sessions = [
            candidate
            for candidate in self.sessions.sessions.values()
            if candidate.record.project_id == session.record.project_id
        ]
        project_sessions.sort(key=lambda candidate: candidate.record.id != session.record.id)
        for index, candidate in enumerate(project_sessions):
            snapshot = await self.inspector.snapshot(candidate.record.id, force=index == 0)
            bound: dict[str, dict[str, Any]] = {}
            for process in snapshot["processes"]:
                for listener in process["listeners"]:
                    if (
                        listener["port"] == port
                        and listener.get("loopback") is True
                        and listener.get("host") in candidates
                    ):
                        bound.setdefault(str(listener["host"]), process)
            chosen = next((address for address in candidates if address in bound), None)
            if chosen is not None:
                owner = candidate
                owner_command = str(bound[chosen].get("command") or "")
                host = chosen
                break
        if owner is None and not approved:
            raise ValueError(ui_message("processes.7a2477fdc4"))
        if named_host == "localhost":
            resolved_by = "listener"
            if owner is None:
                # Nothing this Project owns explains the port (a server in WSL, in
                # Docker, or started outside swe-mux), so ask the port itself.
                resolved_by = "default"
                host = candidates[0]
                for address in candidates:
                    if await self._accepts(address, port):
                        host, resolved_by = address, "connect"
                        break
            log.info(
                "preview localhost resolved session_id=%s port=%d host=%s via=%s",
                session.record.id,
                port,
                host,
                resolved_by,
            )
        # The origin is the proxy base and the path is only where the pane opens;
        # see `PreviewRegistration.entry` for what folding the two together broke.
        normalized_url = _origin_url(parsed.scheme, host, port)
        if owner is not None:
            return self._record_detected(
                owner,
                normalized_url,
                host=host,
                port=port,
                entry=entry,
                static_server=is_static_file_server(owner_command),
            )
        existing = self._existing_endpoint(session.record.project_id, parsed.scheme, host, port)
        if existing:
            if entry is not None and entry != existing.entry:
                self._set_entry(existing, entry, reason="opened")
                if existing.source == "user-approved":
                    self._persist()
            return existing
        item = PreviewRegistration(
            preview_id(session.record.project_id, parsed.scheme, host, port),
            session.record.id,
            session.record.project_id,
            normalized_url,
            host,
            port,
            "user-approved",
            time.time(),
            getattr(
                session.record,
                "trusted_scope_id",
                getattr(session.record, "project_scope_id", None),
            ),
            getattr(session.record, "repo_group_id", None),
            entry=entry or "",
        )
        self.items[item.id] = item
        self._listener_seen[item.id] = time.time()
        # This is the preview nothing will ever rediscover, so the mirror is
        # written before the caller is told it exists.
        self._persist()
        return item

    def register_static(
        self,
        *,
        project_id: str,
        doc_root: str,
        entry: str,
        doc_root_relative: str = "",
        worktree: str = "",
        label: str = "",
        project_scope_id: str | None = None,
        repo_group_id: str | None = None,
    ) -> PreviewRegistration:
        """Register a directory of the Project checkout as a browser-facing Preview.

        No process, no port, no owning session. A static preview exists because a
        document in the repository is worth looking at rendered, and the whole
        point of routing it through the Preview registry rather than inventing a
        second viewer is that everything above the fetch already works: the
        `/preview/<id>/` route a phone can open over the tailnet, the sidebar row,
        the workspace leaf with its viewport presets and capture, external open.

        The caller resolves and validates the paths, because it is the layer that
        knows which Project and which worktree the request is scoped to. Both
        arrive absolute and already proven to be inside that checkout.

        Re-registering the same document is idempotent by id, which is what makes
        "preview this file" safe to press twice: it reactivates the registration
        that already exists instead of minting a rival one on a new URL.
        """
        identity = static_preview_id(project_id, worktree, doc_root, entry)
        existing = self.items.get(identity)
        if existing is not None:
            existing.label = label or existing.label
            existing.listed = True
            self._persist()
            return existing
        item = PreviewRegistration(
            identity,
            # Deliberately unowned. A static preview is Project-scoped like the
            # file browser it is opened from, and tying it to whichever session
            # happened to be focused would make it disappear when that session
            # ended - taking a document that is still perfectly readable with it.
            "",
            project_id,
            static_preview_url(doc_root, entry),
            "",
            0,
            "static",
            time.time(),
            project_scope_id,
            repo_group_id,
            kind="static",
            label=label or entry,
            doc_root=doc_root,
            entry=entry,
            doc_root_relative=doc_root_relative,
            worktree=worktree,
        )
        self.items[identity] = item
        # Nothing rediscovers a static preview - there is no listener to poll - so
        # the mirror is written before the caller is told it exists, exactly as
        # for a user-approved one.
        self._persist()
        return item

    async def describe(self, item: PreviewRegistration) -> dict[str, Any]:
        """A registration as the browser receives it: the record plus live facts.

        ``port_conflict`` is a reading of the machine, not part of the registration,
        so it is never mirrored to disk; it is recomputed on every read from the last
        process sample. ``None`` means one process owns the port - or, for a static
        preview, that there is no port at all.
        """
        snapshot = item.snapshot()
        conflict = None
        check = getattr(self.inspector, "port_conflict", None)
        if check is not None and item.kind == "loopback" and item.port not in self.reserved_ports():
            try:
                conflict = await check(item.host, item.port, session_id=item.session_id)
            except Exception:  # noqa: BLE001 - a diagnostic must never hide a preview
                log.exception("preview port conflict check failed preview_id=%s", item.id)
        self._note_conflict(item, conflict)
        snapshot["port_conflict"] = conflict
        # Newest first; the pane opens on the first and offers the rest. Like the
        # conflict, a reading kept beside the registration, never inside it.
        snapshot["pages"] = (
            [mark.snapshot() for mark in self.pages.get(item.project_id, item.port)]
            if item.kind == "loopback"
            else []
        )
        return snapshot

    def _forget_pages_if_unserved(self, item: PreviewRegistration) -> None:
        """Drop an endpoint's pages once no registration serves it any more, so a
        later server on the same port does not open on the last one's pages."""
        if item.kind == "loopback" and not self.endpoint_previews(item.project_id, item.port):
            self.pages.forget(item.project_id, item.port)

    def _note_conflict(self, item: PreviewRegistration, conflict: dict[str, Any] | None) -> None:
        """Log a shared port once when it appears or changes, and once when it clears."""
        if conflict is None:
            if self._conflicts_logged.pop(item.id, None) is not None:
                log.info("preview port no longer shared preview_id=%s port=%d", item.id, item.port)
            return
        pids = tuple(int(listener["pid"]) for listener in conflict["listeners"])
        signature = (pids, conflict["answering_pid"])
        if self._conflicts_logged.get(item.id) == signature:
            return
        self._conflicts_logged[item.id] = signature
        log.warning(
            "preview port shared by %d processes preview_id=%s session_id=%s project_id=%s "
            "host=%s port=%d pids=%s answering_pid=%s answering_is_owner=%s",
            len(pids),
            item.id,
            item.session_id,
            item.project_id,
            item.host,
            item.port,
            ",".join(str(pid) for pid in pids),
            conflict["answering_pid"],
            conflict["answering_is_owner"],
            extra={
                "preview_id": item.id,
                "port": item.port,
                "listeners": conflict["listeners"],
            },
        )

    def remove(self, preview_id: str) -> None:
        if preview_id not in self.items:
            raise NotFound(preview_id, kind="preview")
        removed = self.items.pop(preview_id)
        self._listener_seen.pop(preview_id, None)
        self._preview_probe_state.pop(preview_id, None)
        self._conflicts_logged.pop(preview_id, None)
        self._forget_pages_if_unserved(removed)
        # Removing an approved preview is a decision that must outlive the daemon,
        # or the next restart would bring back the one the user just deleted.
        if removed.source != "detected":
            self._persist()

    async def list(self, session_id: str | None = None) -> dict[str, Any]:
        await self.ensure_detected()
        candidates: list[dict[str, Any]] = []
        if session_id:
            snapshot = await self.inspector.snapshot(session_id)
            candidates = [
                {"session_id": session_id, **listener}
                for process in snapshot["processes"]
                for listener in process["listeners"]
                if listener["loopback"]
            ]
        listed = [
            item
            for item in self.items.values()
            if item.listed and (not session_id or item.session_id == session_id)
        ]
        return {
            "items": list(await asyncio.gather(*(self.describe(item) for item in listed))),
            "candidates": candidates,
        }
