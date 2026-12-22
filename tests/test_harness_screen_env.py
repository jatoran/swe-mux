"""A harness whose renderer is chosen by its environment is pinned to the screen it declares.

Claude Code 2.1.353 drew on the main screen under ConPTY despite `"tui": "fullscreen"`,
while every replay, repaint and scroll rule mux applies to it assumes the alternate
screen. The bounded attach replay then put bytes written at one width into xterm
scrollback at another, which is the garbled scrollback this pin exists to prevent
(`features/backends.md`, "Pinned renderer").
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from types import SimpleNamespace
from typing import Any, cast

import pytest

from swe_mux import agent_launcher
from swe_mux.adapters import ClaudeAdapter
from swe_mux.cli_startup import PASTE_MODE_DEADLINE_SECONDS, PASTE_MODE_SETTLE_SECONDS, CliStartup
from swe_mux.git_projects import ProjectIdentity
from swe_mux.harness import HARNESSES, harness_screen_env, screen_mismatch
from swe_mux.models import SessionRecord
from swe_mux.runtime_cwd import Osc7Parser, Osc133Parser, OscSignalParser
from swe_mux.screen_mode import BracketedPasteParser, ScreenModeParser, StickyModeParser
from swe_mux.session import ScrollbackBuffer, SessionManager
from swe_mux.spawn_contract import SCREEN_ENV_KEYS, base_session_env, session_terminal_env

PIN = "CLAUDE_CODE_NO_FLICKER"


def test_claude_declares_the_fullscreen_renderer_it_is_measured_against() -> None:
    claude = HARNESSES["claude"]
    assert claude.screen == "alternate"
    assert harness_screen_env("claude") == {PIN: "1"}
    # The registry is the only place a pin is declared, and every declared key is
    # one the base environment knows to drop.
    for harness in HARNESSES.values():
        for key, _value in harness.screen_env:
            assert key.upper() in SCREEN_ENV_KEYS
    assert harness_screen_env("shell") == {}
    assert harness_screen_env("not-a-harness") == {}
    assert harness_screen_env(None) == {}


def test_only_a_pinned_harness_gets_a_pin_in_its_terminal_env() -> None:
    assert session_terminal_env("claude")[PIN] == "1"
    for backend in ("shell", *[name for name in HARNESSES if not HARNESSES[name].screen_env]):
        assert PIN not in session_terminal_env(backend), backend


@pytest.mark.parametrize("backend", ["claude", "codex", "shell"])
def test_an_inherited_pin_is_dropped_from_every_session_base(backend: str) -> None:
    """A daemon redeployed from inside a session inherits that session's pin.

    Kept, it would decide the renderer of every session the daemon starts, which is
    why the pin is session policy rather than ambient configuration - the same
    reasoning that drops an inherited FORCE_COLOR.
    """
    environment = {PIN: "0", "claude_code_no_flicker": "0", "PATH": r"C:\Windows"}
    env = base_session_env(environment, backend)
    assert {key.upper() for key in env} == {"PATH"}


def test_the_shim_pins_a_cli_typed_into_a_shell() -> None:
    env = agent_launcher.child_environment({"PATH": "/usr/bin"}, backend="claude")
    assert env[PIN] == "1"
    assert env["PATH"] == "/usr/bin"


def test_the_shim_keeps_a_pin_the_shell_already_carries() -> None:
    """Present in a shell's environment only by a launch profile or the operator's hand."""
    env = agent_launcher.child_environment({"Claude_Code_No_Flicker": "0"}, backend="claude")
    assert env["Claude_Code_No_Flicker"] == "0"
    assert PIN not in env


@pytest.mark.parametrize("backend", [None, "codex", "omp"])
def test_the_shim_pins_nothing_for_a_harness_that_declares_no_pin(backend: str | None) -> None:
    assert PIN not in agent_launcher.child_environment({}, backend=backend)


def test_the_shim_passes_its_backend_to_the_child_it_spawns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spawned: list[dict[str, Any]] = []

    class _Child:
        pid = 4242

        def wait(self) -> int:
            return 0

    def _popen(command: list[str], **kwargs: Any) -> _Child:
        spawned.append(kwargs)
        return _Child()

    monkeypatch.setattr(agent_launcher.TRACE, "report", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(agent_launcher.subprocess, "Popen", _popen)
    monkeypatch.setattr(agent_launcher.shutil, "which", lambda command, path=None: command)
    monkeypatch.delenv(PIN, raising=False)

    assert agent_launcher._launch("someagent", ["--version"], "claude") == 0
    assert spawned[0]["env"][PIN] == "1"


@pytest.mark.parametrize(
    ("backend", "observed", "mismatch"),
    [
        ("claude", "alternate", None),
        # A CLI that never switched screens is drawing on the normal one.
        ("claude", None, "normal"),
        ("claude", "normal", "normal"),
        ("codex", None, None),
        ("codex", "alternate", "alternate"),
        ("shell", "alternate", None),
        ("not-a-harness", None, None),
    ],
)
def test_a_screen_mismatch_names_the_screen_actually_in_use(
    backend: str, observed: str | None, mismatch: str | None
) -> None:
    assert screen_mismatch(backend, observed) == mismatch


def test_the_screen_is_judged_once_after_the_cli_takes_its_terminal_over() -> None:
    startup = CliStartup(started_at=0.0)
    assert not startup.screen_check_due(1.0)
    startup.note(True, 2.0)
    assert not startup.screen_check_due(2.0 + PASTE_MODE_SETTLE_SECONDS - 0.1)
    assert startup.screen_check_due(2.0 + PASTE_MODE_SETTLE_SECONDS)
    assert not startup.screen_check_due(2.0 + PASTE_MODE_SETTLE_SECONDS + 1)


def test_a_startup_that_ran_out_without_a_takeover_is_never_judged() -> None:
    """No paste switch means no evidence that the CLI ever drew its UI."""
    startup = CliStartup(started_at=0.0)
    assert not startup.screen_check_due(PASTE_MODE_DEADLINE_SECONDS)
    startup.note(True, PASTE_MODE_DEADLINE_SECONDS + 1)
    assert not startup.screen_check_due(PASTE_MODE_DEADLINE_SECONDS + 60)


def _claude_session(queue: asyncio.Queue[bytes]) -> Any:
    record = SessionRecord("mux", "agent", "default", "claude", "native", ".", "claude.exe", [])
    record.state = "idle"
    startup = CliStartup(started_at=time.monotonic() - 60)
    startup.note(True, time.monotonic() - 30)
    return SimpleNamespace(
        pty=SimpleNamespace(output_queue=queue, first_output_at=time.perf_counter()),
        record=record,
        startup_started_at=time.perf_counter(),
        stopping=True,
        output_window=deque(),
        osc7=Osc7Parser(),
        osc_signals=OscSignalParser(),
        osc133=Osc133Parser(),
        cli_startup=startup,
        terminal=SimpleNamespace(
            stream=SimpleNamespace(
                screen=ScreenModeParser(),
                bracketed_paste=BracketedPasteParser(),
                sticky_modes=StickyModeParser(),
                scrollback=ScrollbackBuffer(1024),
                publish_output=lambda _chunk: None,
            )
        ),
        publish_update=lambda: None,
        startup_measurement_task=None,
        tasks=set(),
    )


async def _run_fanout(chunks: list[bytes]) -> list[tuple[str, dict[str, Any]]]:
    queue: asyncio.Queue[bytes] = asyncio.Queue()
    for chunk in [*chunks, b""]:
        await queue.put(chunk)
    session = _claude_session(queue)
    manager = cast(Any, SessionManager.__new__(SessionManager))
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(event_type: str, **payload: Any) -> None:
        events.append((event_type, payload))

    manager.events = SimpleNamespace(
        emit=emit,
        emit_background=lambda event_type, **payload: events.append((event_type, payload)),
    )
    manager._queue_runtime_cwd = lambda _session, _uri: None
    await SessionManager._fanout(manager, session)
    if session.startup_measurement_task is not None:
        await session.startup_measurement_task
    return events


async def test_a_claude_that_draws_on_the_main_screen_is_reported() -> None:
    events = await _run_fanout([b"\x1b[?2004h\x1b[?25l\xe2\x9d\xaf "])
    mismatches = [payload for kind, payload in events if kind == "harness_screen_mismatch"]
    assert len(mismatches) == 1
    assert mismatches[0]["backend"] == "claude"
    assert mismatches[0]["declared"] == "alternate"
    assert mismatches[0]["observed"] == "normal"


async def test_a_claude_on_its_declared_screen_is_not_reported_and_is_judged_once() -> None:
    events = await _run_fanout(
        [b"\x1b[?1049h\x1b[?2004h", b"\x1b[?1049l", b"later output"]
    )
    assert not [kind for kind, _payload in events if kind == "harness_screen_mismatch"]


async def test_a_claude_spawn_reaches_its_pty_with_the_pin_under_any_profile_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pin is the lowest layer: a launch profile's own value wins over it."""
    captured: list[dict[str, Any]] = []

    class FakePty:
        def __init__(self, *_args: Any, **kwargs: Any) -> None:
            captured.append(kwargs)
            self.pid = 123
            self.reaper_assignment = "fixture"
            self.output_queue: asyncio.Queue[bytes] = asyncio.Queue()
            self.first_output_at = None

        def prepare(self) -> None:
            return None

        def spawn(self) -> None:
            return None

        def isalive(self) -> bool:
            return True

    class History:
        async def register_project_scope(self, _project: ProjectIdentity) -> None:
            return None

        async def session_started(self, _record: SessionRecord, _transcript: str | None) -> None:
            return None

    monkeypatch.setattr("swe_mux.session.PtyHost", FakePty)
    monkeypatch.setenv(PIN, "0")  # inherited: dropped, never decides the renderer
    adapter = ClaudeAdapter()
    monkeypatch.setattr(adapter, "transcript_path", lambda *_args: None)
    manager = SessionManager(
        {"claude": cast(Any, adapter)},
        cast(Any, SimpleNamespace()),
        cast(Any, History()),
        cast(Any, SimpleNamespace(emit=lambda *_args, **_kwargs: asyncio.sleep(0))),
        1024,
        "http://127.0.0.1:1",
    )
    project = ProjectIdentity("scope", "Project", ".", "cwd")

    sessions = []
    for profile_env in (None, {PIN: "0"}):
        session = await asyncio.wait_for(
            manager.spawn(
                backend="claude",
                name=None,
                cwd=".",
                project_id="project",
                project=project,
                profile_env=profile_env,
            ),
            timeout=5,
        )
        sessions.append(session)

    assert captured[0]["env_extra"][PIN] == "1"
    assert PIN not in captured[0]["env_base"]
    assert captured[1]["env_extra"][PIN] == "0"

    for session in sessions:
        for task in tuple(session.tasks):
            task.cancel()
        await asyncio.gather(*session.tasks, return_exceptions=True)
        if session.registration_task is not None:
            await asyncio.gather(session.registration_task, return_exceptions=True)
