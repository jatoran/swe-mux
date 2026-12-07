"""A detached server is attributed to the session whose identity it inherited.

Claude Code's background shells detach since 2.1.337, as Codex's one-shot shell
always did: the server's launching shell exits, Windows keeps the dead pid as its
parent, and it was never in the session's job. Neither the walk nor job membership
reaches it, so a dev server an agent started got no row, no route and no Preview.
What it keeps is `MUX_SESSION_ID`, which every session is spawned with
(`processes.ProcessInspector._collect_inherited`, engineering roadmap Q66).
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any, cast

import pytest

from swe_mux.event_bus import EventBus
from swe_mux.processes import MAX_INHERITED_READS_PER_PASS, ProcessInspector

ROOT_PID = 100
ROOT_STARTED = 7.0


class FakeHost:
    """The slice of psutil a sampling pass touches, over a table of processes."""

    def __init__(self) -> None:
        # pid -> (parent pid, creation time, environment or None when unreadable)
        self.processes: dict[int, tuple[int, float, dict[str, str] | None]] = {
            ROOT_PID: (1, ROOT_STARTED, {"MUX_SESSION_ID": "session-a"}),
        }
        self.connections: dict[int, list[Any]] = {}
        self.environ_reads: list[int] = []

    def add(
        self,
        pid: int,
        *,
        parent: int = 4242,
        created: float = 50.0,
        environment: dict[str, str] | None = None,
        listen: tuple[str, int] | None = ("::1", 5173),
    ) -> None:
        self.processes[pid] = (parent, created, environment)
        if listen is not None:
            self.connections[pid] = [
                SimpleNamespace(
                    status="LISTEN",
                    laddr=SimpleNamespace(ip=listen[0], port=listen[1]),
                    raddr=None,
                )
            ]

    def psutil(self) -> Any:
        host = self

        class Process:
            def __init__(self, pid: int) -> None:
                if pid not in host.processes:
                    raise LookupError(pid)
                self.pid = pid

            def create_time(self) -> float:
                return host.processes[self.pid][1]

            def environ(self) -> dict[str, str]:
                host.environ_reads.append(self.pid)
                environment = host.processes[self.pid][2]
                if environment is None:
                    raise PermissionError(self.pid)
                return dict(environment)

            def oneshot(self) -> Any:
                return self

            def __enter__(self) -> Any:
                return self

            def __exit__(self, *_args: object) -> None:
                return None

            def ppid(self) -> int:
                return host.processes[self.pid][0]

            def name(self) -> str:
                return "node.exe"

            def cmdline(self) -> list[str]:
                return ["node.exe", "vite.js"]

            def cpu_times(self) -> Any:
                return SimpleNamespace(user=1.0, system=0.0)

            def memory_info(self) -> Any:
                return SimpleNamespace(rss=1024)

        return SimpleNamespace(
            Process=Process,
            NoSuchProcess=LookupError,
            AccessDenied=PermissionError,
            CONN_LISTEN="LISTEN",
            CONN_ESTABLISHED="ESTABLISHED",
            _ppid_map=lambda: {pid: entry[0] for pid, entry in host.processes.items()},
        )


def _record(**overrides: Any) -> Any:
    base = dict(
        id="session-a",
        pid=ROOT_PID,
        project_id="project-a",
        agent_run_id=None,
        process_job_assignment="job",
        last_activity_ts=0.0,
        state="running",
        root_started_at=ROOT_STARTED,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _inspector(
    host: FakeHost, monkeypatch: pytest.MonkeyPatch, *records: Any
) -> ProcessInspector:
    from swe_mux import processes

    monkeypatch.setattr(processes, "psutil", host.psutil())
    monkeypatch.setattr(processes, "process_exited", lambda _pid: False)
    sessions = SimpleNamespace(
        sessions={record.id: SimpleNamespace(record=record) for record in records or [_record()]}
    )
    inspector = ProcessInspector(cast(Any, sessions), EventBus(), session_priority="normal")
    monkeypatch.setattr(inspector, "_connections_by_pid", lambda: host.connections)
    monkeypatch.setattr(inspector, "_infrastructure_handles", lambda: [])
    monkeypatch.setattr(inspector, "_sample_system_cpu", lambda: None)
    monkeypatch.setattr(inspector, "_collect_daemon_resources", lambda *_a, **_k: {})
    return inspector


def _by_pid(inspector: ProcessInspector) -> dict[int, Any]:
    return {pid: item for (pid, _created), item in inspector.owned.items()}


def test_a_detached_loopback_server_belongs_to_the_session_it_inherited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = FakeHost()
    host.add(777, environment={"MUX_SESSION_ID": "session-a"})
    inspector = _inspector(host, monkeypatch)

    inspector._collect_all()

    server = _by_pid(inspector)[777]
    assert server.session_id == "session-a"
    assert server.attribution_source == "inherited_environment"
    assert server.evidence_reason == "inherited_session_environment"
    assert server.confidence == "medium"
    assert [(item["host"], item["port"]) for item in server.listeners] == [("::1", 5173)]
    # The whole point: a server row, a route and a Preview candidate.
    assert server.server_eligible()


def test_an_environment_is_read_once_per_process_life(monkeypatch: pytest.MonkeyPatch) -> None:
    host = FakeHost()
    host.add(777, environment={"MUX_SESSION_ID": "session-a"})
    host.add(778, environment={"PATH": "x"}, listen=("127.0.0.1", 8000))
    host.add(779, environment=None, listen=("127.0.0.1", 8001))
    inspector = _inspector(host, monkeypatch)

    for _ in range(3):
        inspector._collect_all()

    assert sorted(host.environ_reads) == [777, 778, 779]
    # A recycled pid announces itself through a new parent and is read again.
    host.processes[778] = (5151, 90.0, {"MUX_SESSION_ID": "session-a"})
    inspector._collect_all()
    assert sorted(host.environ_reads) == [777, 778, 778, 779]
    assert _by_pid(inspector)[778].attribution_source == "inherited_environment"


@pytest.mark.parametrize(
    ("environment", "created", "listen", "state"),
    [
        # Nothing inherited.
        ({"PATH": "x"}, 50.0, ("::1", 5173), "running"),
        # Another daemon's session, or one this daemon forgot.
        ({"MUX_SESSION_ID": "session-z"}, 50.0, ("::1", 5173), "running"),
        # A process that could not have inherited it: started before the session.
        ({"MUX_SESSION_ID": "session-a"}, 1.0, ("::1", 5173), "running"),
        # Not a loopback server.
        ({"MUX_SESSION_ID": "session-a"}, 50.0, ("192.168.1.5", 5173), "running"),
        # An unreadable environment is no claim.
        (None, 50.0, ("::1", 5173), "running"),
        # An ended session gains nothing new; what it had ages through the orphan path.
        ({"MUX_SESSION_ID": "session-a"}, 50.0, ("::1", 5173), "exited"),
    ],
)
def test_nothing_else_is_attributed(
    monkeypatch: pytest.MonkeyPatch,
    environment: dict[str, str] | None,
    created: float,
    listen: tuple[str, int],
    state: str,
) -> None:
    host = FakeHost()
    host.add(777, environment=environment, created=created, listen=listen)
    inspector = _inspector(host, monkeypatch, _record(state=state))

    inspector._collect_all()

    assert 777 not in _by_pid(inspector)


def test_a_walked_descendant_keeps_its_stronger_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    """A process the walk reaches is never re-attributed, and its environment is never read."""
    host = FakeHost()
    host.add(200, parent=ROOT_PID, environment={"MUX_SESSION_ID": "session-a"})
    inspector = _inspector(host, monkeypatch)

    inspector._collect_all()

    assert _by_pid(inspector)[200].attribution_source == "parent_walk"
    assert host.environ_reads == []


def test_swe_muxs_own_processes_are_never_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """A daemon relaunched from a session used to carry that session's id."""
    host = FakeHost()
    host.add(900, environment={"MUX_SESSION_ID": "session-a"})
    inspector = _inspector(host, monkeypatch)
    monkeypatch.setattr(inspector, "_is_own_image", lambda pid: pid == 900)

    inspector._collect_all()

    assert 900 not in _by_pid(inspector)
    assert host.environ_reads == []


def test_reads_are_bounded_per_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    host = FakeHost()
    count = MAX_INHERITED_READS_PER_PASS + 4
    for index in range(count):
        host.add(1000 + index, environment={"PATH": "x"}, listen=("127.0.0.1", 9000 + index))
    inspector = _inspector(host, monkeypatch)

    inspector._collect_all()
    assert len(host.environ_reads) == MAX_INHERITED_READS_PER_PASS
    inspector._collect_all()
    assert sorted(host.environ_reads) == list(range(1000, 1000 + count))


def test_a_server_that_outlives_its_session_ages_like_any_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = FakeHost()
    host.add(777, environment={"MUX_SESSION_ID": "session-a"})
    record = _record()
    inspector = _inspector(host, monkeypatch, record)
    inspector._collect_all()

    record.state = "exited"
    record.last_activity_ts = time.time()
    inspector._collect_all()

    server = _by_pid(inspector)[777]
    assert server.session_id == "session-a"
    assert server.evidence_state == "escaped"
    assert server.evidence_reason == "root_session_ended_grace_pending"
    # Still listed as the session's server, which is how it is seen to outlive it.
    assert server.server_eligible()
