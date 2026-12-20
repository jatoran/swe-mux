"""A server a test runner started is a fixture of the run, not a Preview.

A sharded Playwright run in open-calc (2026-12-20) started an editor and a fixtures
server per part, eight parts at once, and both answer `GET /` with HTML. The probe
listed every one, so one session carried sixteen `server :182xx` rows for the five
minutes the run took. What tells them from a dev server is the process that
launched them: the sampling pass reads each new listener's live lineage once
(`ProcessInspector._classify_test_runners`), and preview detection keeps a fixture
route-only (`PreviewRegistry.ensure_detected`).
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

from swe_mux.event_bus import EventBus
from swe_mux.models import SessionRecord
from swe_mux.processes import (
    PreviewProbeResult,
    PreviewRegistry,
    ProcessInspector,
    command_test_runner,
    is_shell_name,
    listener_record,
)

ROOT_PID = 100
ROOT_STARTED = 7.0

# The command lines the incident actually ran, as psutil joins them.
PLAYWRIGHT_RUNNER = (
    "C:\\Program Files\\nodejs\\node.exe "
    "D:\\PROJECTS\\open-calc\\tests\\browser\\node_modules\\.bin\\\\..\\@playwright\\test\\cli.js "
    "test --output=D:\\PROJECTS\\open-calc\\tests\\browser\\test-results\\part-1 editor.spec.mjs"
)
NPX_PLAYWRIGHT = (
    "C:\\Program Files\\nodejs\\node.exe "
    "C:\\Program Files\\nodejs\\node_modules\\npm\\bin\\npx-cli.js playwright test --output=x"
)


@pytest.mark.parametrize(
    ("command", "runner"),
    [
        (PLAYWRIGHT_RUNNER, "playwright"),
        (NPX_PLAYWRIGHT, "playwright"),
        ("npx playwright test --project=chromium", "playwright"),
        ("node C:\\x\\node_modules\\playwright\\cli.js test", "playwright"),
        ("C:\\x\\node_modules\\.bin\\playwright.cmd test", "playwright"),
        ("node C:\\x\\node_modules\\vitest\\vitest.mjs run", "vitest"),
        ("node C:\\x\\node_modules\\jest\\bin\\jest.js --ci", "jest"),
        ("node C:\\x\\node_modules\\mocha\\bin\\_mocha spec", "mocha"),
        ("npx cypress run --spec a", "cypress"),
        ("python -m pytest -q tests", "pytest"),
        ("uv run pytest tests/test_x.py", "pytest"),
        ("C:\\venv\\Scripts\\pytest.exe -k server", "pytest"),
        ("cargo test -p casual-calc-collab-server", "cargo test"),
        ("cargo +nightly test", "cargo test"),
        ("cargo nextest run", "cargo test"),
        ("C:\\Program Files\\Go\\bin\\go.exe test ./...", "go test"),
        ("dotnet test Api.Tests", "dotnet test"),
        ("node --test test/", "node --test"),
        ("bun test", "bun test"),
        ("deno test -A", "deno test"),
        # What the incident's servers themselves were, and ordinary dev servers.
        ("python3 ../../webapp/serve.py 18210", ""),
        ("python3 -m http.server 18211 --bind 127.0.0.1 --directory ../../fixtures/generated", ""),
        ("cargo run --locked -p casual-calc-collab-server", ""),
        ("node C:\\x\\node_modules\\vite\\bin\\vite.js --port 5173", ""),
        ("npm run dev", ""),
        ("go run .", ""),
        # `npm test` runs whatever the script says; the runner it starts is matched.
        ("npm test", ""),
        # A report server is a page someone opens on purpose.
        ("npx playwright show-report", ""),
        ("node server.js --test-mode", ""),
        ("", ""),
    ],
)
def test_a_command_line_names_its_test_runner(command: str, runner: str) -> None:
    assert command_test_runner(command) == runner


class FakeHost:
    """The slice of psutil a sampling pass touches, over a table of processes."""

    def __init__(self) -> None:
        # pid -> (parent pid, creation time, environment, command line)
        self.processes: dict[int, tuple[int, float, dict[str, str], str]] = {
            ROOT_PID: (1, ROOT_STARTED, {"MUX_SESSION_ID": "session-a"}, "claude.exe"),
        }
        self.connections: dict[int, list[Any]] = {}
        self.cmdline_reads: list[int] = []

    def add(
        self,
        pid: int,
        command: str,
        *,
        parent: int,
        created: float,
        environment: dict[str, str] | None = None,
        listen: int | None = None,
    ) -> None:
        self.processes[pid] = (parent, created, environment or {}, command)
        if listen is not None:
            self.connections[pid] = [
                SimpleNamespace(
                    status="LISTEN",
                    laddr=SimpleNamespace(ip="127.0.0.1", port=listen),
                    raddr=None,
                )
            ]

    def remove(self, pid: int) -> None:
        self.processes.pop(pid, None)
        self.connections.pop(pid, None)

    def psutil(self) -> Any:
        host = self

        class Process:
            def __init__(self, pid: int) -> None:
                if pid not in host.processes:
                    raise LookupError(pid)
                self.pid = pid

            def _entry(self) -> tuple[int, float, dict[str, str], str]:
                if self.pid not in host.processes:
                    raise LookupError(self.pid)
                return host.processes[self.pid]

            def create_time(self) -> float:
                return self._entry()[1]

            def environ(self) -> dict[str, str]:
                return dict(self._entry()[2])

            def oneshot(self) -> Any:
                return self

            def __enter__(self) -> Any:
                return self

            def __exit__(self, *_args: object) -> None:
                return None

            def ppid(self) -> int:
                return self._entry()[0]

            def name(self) -> str:
                return self._entry()[3].split(" ", 1)[0] or "proc"

            def cmdline(self) -> list[str]:
                host.cmdline_reads.append(self.pid)
                return self._entry()[3].split(" ")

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


def _inspector(host: FakeHost, monkeypatch: pytest.MonkeyPatch) -> ProcessInspector:
    from swe_mux import processes

    monkeypatch.setattr(processes, "psutil", host.psutil())
    monkeypatch.setattr(processes, "process_exited", lambda pid: pid not in host.processes)
    record = SimpleNamespace(
        id="session-a",
        pid=ROOT_PID,
        project_id="project-a",
        agent_run_id=None,
        process_job_assignment="job",
        last_activity_ts=0.0,
        state="running",
        root_started_at=ROOT_STARTED,
        backend="claude",
    )
    sessions = SimpleNamespace(sessions={"session-a": SimpleNamespace(record=record)})
    inspector = ProcessInspector(cast(Any, sessions), EventBus(), session_priority="normal")
    monkeypatch.setattr(inspector, "_connections_by_pid", lambda: host.connections)
    monkeypatch.setattr(inspector, "_infrastructure_handles", lambda: [])
    monkeypatch.setattr(inspector, "_sample_system_cpu", lambda: None)
    monkeypatch.setattr(inspector, "_collect_daemon_resources", lambda *_a, **_k: {})
    return inspector


def _by_pid(inspector: ProcessInspector) -> dict[int, Any]:
    return {pid: item for (pid, _created), item in inspector.owned.items()}


def _playwright_run(host: FakeHost, *, base: int = 300, port: int = 18210) -> None:
    """One part of the incident's run: a runner under the session, servers under it."""
    host.add(base, NPX_PLAYWRIGHT, parent=ROOT_PID, created=20.0)
    host.add(base + 1, PLAYWRIGHT_RUNNER, parent=base, created=21.0)
    host.add(base + 2, "cmd.exe /c python3 ../../webapp/serve.py", parent=base + 1, created=22.0)
    host.add(
        base + 3,
        f"python3 ../../webapp/serve.py {port}",
        parent=base + 2,
        created=23.0,
        listen=port,
    )


def test_a_server_under_a_test_runner_is_marked_and_a_dev_server_is_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = FakeHost()
    _playwright_run(host)
    host.add(600, "bash.exe -c npm run dev", parent=ROOT_PID, created=30.0)
    host.add(601, "node vite.js --port 5173", parent=600, created=31.0, listen=5173)
    inspector = _inspector(host, monkeypatch)

    inspector._collect_all()

    owned = _by_pid(inspector)
    assert owned[303].test_runner == "playwright"
    assert owned[601].test_runner == ""
    # Only listeners are classified: nothing else can become a Preview.
    assert owned[302].test_runner is None
    snapshot = owned[303].snapshot()
    assert snapshot["test_runner"] == "playwright"
    assert snapshot["test_runner_pending"] is False


def _detached_run(host: FakeHost) -> None:
    """The incident's own shape: Claude's Bash tool detaches, so the servers were
    attributed by inherited identity, with their runner above a dead shell and so
    outside every session's walk."""
    host.add(300, NPX_PLAYWRIGHT, parent=4242, created=20.0)
    host.add(301, PLAYWRIGHT_RUNNER, parent=300, created=21.0)
    host.add(
        303,
        "python3 -m http.server 18211",
        parent=301,
        created=23.0,
        environment={"MUX_SESSION_ID": "session-a"},
        listen=18211,
    )


def test_a_detached_fixture_is_classified_through_its_live_lineage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = FakeHost()
    _detached_run(host)
    inspector = _inspector(host, monkeypatch)

    inspector._collect_all()

    server = _by_pid(inspector)[303]
    assert server.attribution_source == "inherited_environment"
    assert server.test_runner == "playwright"


def test_an_ancestor_is_read_once_and_the_verdict_outlives_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The runner is nobody's row, so nothing caches its command line between
    passes; a re-walk every pass would re-read it every five seconds. And a fixture
    routinely outlives its runner, after which nothing above it says what it was."""
    host = FakeHost()
    _detached_run(host)
    inspector = _inspector(host, monkeypatch)

    for _ in range(3):
        inspector._collect_all()
    assert host.cmdline_reads.count(300) == 0  # The walk stopped at the runner.
    assert host.cmdline_reads.count(301) == 1

    for pid in (300, 301):
        host.remove(pid)
    inspector._collect_all()
    inspector._collect_all()

    server = _by_pid(inspector)[303]
    assert server.exited_at is None
    assert server.test_runner == "playwright"
    assert server.snapshot()["test_runner_pending"] is False


def test_a_shell_that_names_a_runner_marks_only_what_the_runner_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An agent's Bash tool runs one `bash -c` per command, so a dev server and a
    test run started in the same command share a shell whose script names the
    runner. Measured live on 2026-12-20: the dev server was marked a fixture until
    the walk stopped matching shells."""
    host = FakeHost()
    host.add(
        200,
        "bash.exe -c npm run dev & npx playwright test",
        parent=ROOT_PID,
        created=20.0,
    )
    host.add(201, "node vite.js --port 5173", parent=200, created=21.0, listen=5173)
    host.add(210, NPX_PLAYWRIGHT, parent=200, created=21.0)
    host.add(211, PLAYWRIGHT_RUNNER, parent=210, created=22.0)
    host.add(212, "cmd.exe /c python3 serve.py 18210", parent=211, created=23.0)
    host.add(213, "python3 serve.py 18210", parent=212, created=24.0, listen=18210)
    inspector = _inspector(host, monkeypatch)

    inspector._collect_all()

    owned = _by_pid(inspector)
    assert owned[201].test_runner == ""
    assert owned[213].test_runner == "playwright"


@pytest.mark.parametrize(
    ("name", "shell"),
    [
        ("bash.exe", True),
        ("C:\\Program Files\\Git\\usr\\bin\\sh.exe", True),
        ("cmd.exe", True),
        ("pwsh", True),
        ("PowerShell.EXE", True),
        ("node.exe", False),
        ("python3.13.exe", False),
        ("bashful", False),
    ],
)
def test_a_shell_is_known_by_its_executable_name(name: str, shell: bool) -> None:
    assert is_shell_name(name) is shell


def test_a_recycled_parent_pid_is_not_followed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows keeps a dead parent's pid in the child's record and recycles pids,
    so a runner created after the server cannot be the one that started it."""
    host = FakeHost()
    host.add(301, PLAYWRIGHT_RUNNER, parent=4242, created=90.0)
    host.add(
        303,
        "python3 -m http.server 8000",
        parent=301,
        created=23.0,
        environment={"MUX_SESSION_ID": "session-a"},
        listen=8000,
    )
    inspector = _inspector(host, monkeypatch)

    inspector._collect_all()

    assert _by_pid(inspector)[303].test_runner == ""


def test_listeners_past_the_budget_wait_for_a_later_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from swe_mux import processes

    monkeypatch.setattr(processes, "MAX_TEST_RUNNER_WALKS_PER_PASS", 1)
    host = FakeHost()
    _playwright_run(host, base=300, port=18210)
    _playwright_run(host, base=400, port=18220)
    inspector = _inspector(host, monkeypatch)

    inspector._collect_all()
    first = _by_pid(inspector)
    verdicts = sorted(str(first[pid].test_runner) for pid in (303, 403))
    assert verdicts == ["None", "playwright"]
    assert sorted(first[pid].test_runner_pending() for pid in (303, 403)) == [False, True]

    inspector._collect_all()
    second = _by_pid(inspector)
    assert [second[pid].test_runner for pid in (303, 403)] == ["playwright", "playwright"]


# --- preview detection ------------------------------------------------------------


def _session_record() -> SessionRecord:
    record = SessionRecord(
        "session-a", "session-a", "project-a", "claude", "native", ".", "claude", []
    )
    record.pid = -1
    record.state = "running"
    return record


class SnapshotInspector:
    def __init__(self, processes: list[dict[str, Any]]) -> None:
        self.processes = processes

    async def snapshot_all(self) -> dict[str, Any]:
        return {
            "available": True,
            "sessions": [
                {
                    "available": True,
                    "session_id": "session-a",
                    "project_id": "project-a",
                    "processes": self.processes,
                }
            ],
        }

    async def snapshot(self, session_id: str, *, force: bool = False) -> dict[str, Any]:
        return {"available": True, "session_id": session_id, "processes": self.processes}


def _registry(
    processes: list[dict[str, Any]], probes: list[str]
) -> tuple[PreviewRegistry, SnapshotInspector]:
    async def classify(url: str) -> PreviewProbeResult:
        probes.append(url)
        return PreviewProbeResult(True, 200, "text/html", "html_content_type")

    inspector = SnapshotInspector(processes)
    by_id = {"session-a": SimpleNamespace(record=_session_record())}
    sessions = SimpleNamespace(sessions=by_id, resolve=by_id.get)
    return (
        PreviewRegistry(cast(Any, inspector), cast(Any, sessions), preview_probe=classify),
        inspector,
    )


@pytest.mark.asyncio
async def test_a_test_fixture_is_routed_but_never_probed_or_listed() -> None:
    probes: list[str] = []
    registry, _ = _registry(
        [
            {
                "pid": 303,
                "command": "python3 ../../webapp/serve.py 18210",
                "listeners": [listener_record("127.0.0.1", 18210)],
                "test_runner": "playwright",
                "test_runner_pending": False,
            },
            {
                "pid": 601,
                "command": "node vite.js",
                "listeners": [listener_record("127.0.0.1", 5173)],
                "test_runner": "",
                "test_runner_pending": False,
            },
        ],
        probes,
    )

    await registry.ensure_detected("project-a")
    await registry.ensure_detected("project-a")

    assert probes == ["http://127.0.0.1:5173/"]
    # Both stay routable, so a sibling Preview can still reach the fixture.
    assert set(registry.routes_for_project("project-a")) == {
        "http://127.0.0.1:18210",
        "http://127.0.0.1:5173",
    }
    listed = (await registry.list())["items"]
    assert [item["port"] for item in listed] == [5173]


@pytest.mark.asyncio
async def test_a_listener_with_unread_lineage_is_probed_once_it_is_read() -> None:
    probes: list[str] = []
    process: dict[str, Any] = {
        "pid": 601,
        "command": "node vite.js",
        "listeners": [listener_record("127.0.0.1", 5173)],
        "test_runner": None,
        "test_runner_pending": True,
    }
    registry, _ = _registry([process], probes)

    await registry.ensure_detected("project-a")
    assert probes == []
    assert (await registry.list())["items"] == []

    process.update(test_runner="", test_runner_pending=False)
    await registry.ensure_detected("project-a")
    assert probes == ["http://127.0.0.1:5173/"]
    assert [item["port"] for item in (await registry.list())["items"]] == [5173]


@pytest.mark.asyncio
async def test_an_explicit_open_still_lists_a_test_fixture() -> None:
    """A printed link the user clicked, or a Processes row, is a request to see it."""
    probes: list[str] = []
    registry, _ = _registry(
        [
            {
                "pid": 303,
                "command": "python3 ../../webapp/serve.py 18210",
                "listeners": [listener_record("127.0.0.1", 18210)],
                "test_runner": "playwright",
                "test_runner_pending": False,
            }
        ],
        probes,
    )
    await registry.ensure_detected("project-a")

    opened = await registry.register("session-a", "http://127.0.0.1:18210/editor.html")
    await registry.ensure_detected("project-a")

    assert opened.listed is True
    assert opened.entry == "editor.html"
    assert [item["port"] for item in (await registry.list())["items"]] == [18210]
    assert probes == []
