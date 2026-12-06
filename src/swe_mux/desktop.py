from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import secrets
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import webbrowser
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, TextIO

from .app_page import app_url
from .config import Config, load_config
from .daemon_recovery import PROBE_TIMEOUT_SECONDS, DaemonRecovery, recovery_lock
from .desktop_links import (
    OPEN_LINK_FLAG,
    SessionLink,
    delivery_script,
    drain_links,
    page_url,
    parse_session_link,
    post_link,
    register_link_protocol,
)
from .desktop_permissions import WebviewMicrophoneGrant
from .desktop_renderer import BROWSER_ARGUMENTS_ENV, RendererGuard, configure_webview_isolation
from .desktop_webview import await_webview_control, on_ui_thread
from .desktop_window_state import (
    DEFAULT_WINDOW_HEIGHT,
    DEFAULT_WINDOW_WIDTH,
    MIN_WINDOW_HEIGHT,
    MIN_WINDOW_WIDTH,
    WINDOW_STATE_NAME,
    DesktopWindowState,
    WindowStateRecorder,
    fit_window_state,
    load_window_state,
    save_window_state,
)
from .lifecycle import ledger
from .logsetup import enable_crash_tracebacks
from .process_reaper import process_in_job
from .subprocess_flags import popen_outside_job
from .ui_messages import configure_native_language, native_label, native_text, ui_message

CONTROL_TOKEN_ENV = "SWE_MUX_DESKTOP_CONTROL_TOKEN"
#: Opt-in CDP port for the shell's WebView2. Unset means no port at all.
WEBVIEW_DEBUG_PORT_ENV = "SWE_MUX_WEBVIEW_DEBUG_PORT"
CONTROL_TOKEN_NAME = "desktop-control.token"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "swe-mux"
ERROR_ALREADY_EXISTS = 183
#: `AllowSetForegroundWindow(ASFW_ANY)`: lets the running instance take the foreground.
ASFW_ANY = 0xFFFFFFFF
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 258
MB_OK = 0x00000000
MB_YESNO = 0x00000004
MB_ICONQUESTION = 0x00000020
MB_ICONWARNING = 0x00000030
MB_SETFOREGROUND = 0x00010000
MB_TOPMOST = 0x00040000
ID_YES = 6
# How long a freshly spawned daemon may take to answer `/api/health` before the
# tray stops waiting for it and brings the window up anyway. A daemon binds its
# port only after opening its databases and reattaching supervised sessions, and
# a start right after a redeploy pays for that with a cold page cache: measured
# 2026-08-06, the same daemon took 14s warm and 36s on the start that followed a
# bundle rebuild. The old 30s budget expired inside that window and killed the
# tray while the daemon it had spawned went on to serve normally, which is why
# this mirrors `packaging/redeploy_desktop.py`: generous for a slow start, and
# irrelevant to a real failure because a child that exits is detected at once.
DAEMON_HEALTH_TIMEOUT_SECONDS = 300.0
# Cadence of the post-start health poll that loads the window once a daemon that
# outlived the budget finally answers.
DAEMON_HEALTH_POLL_SECONDS = 0.5
# How long a link delivery waits for pywebview to have built its WebView2 control. The
# running window has one already; this only matters for a link that arrives while the
# shell is still starting, and the fallback after it is a plain navigation.
LINK_CONTROL_WAIT_SECONDS = 15.0
# How long a link delivery waits for the UI thread to run the posted script.
LINK_UI_WAIT_SECONDS = 5.0
# The tray-menu restart waits far less, and for a different reason: pystray runs
# a menu action on its message thread, so waiting there freezes the tray. It also
# has nothing to wait for - the window already exists and its SPA reconnects to
# the returning daemon by itself. Long enough to catch a daemon that dies on
# contact, short enough that the tray stays usable if one does not.
DAEMON_RESTART_WAIT_SECONDS = 30.0

# Where a console-less launch sends the output it would otherwise have nowhere to
# put. `swe-mux` is a `[project.gui-scripts]` entry, so its launcher is the
# `pythonw`-style one: it opens no console, and Python therefore gives the
# process `sys.stdout is None` and `sys.stderr is None`. Everything that would
# have been printed - an argparse usage error, an unhandled traceback, a
# warning - is then either discarded or, worse, raises `AttributeError` on
# `None.write` inside the code that was reporting the original fault. This file
# is the substitute, and `redirect_gui_streams` installs it before anything else
# runs.
GUI_LOG_NAME = "desktop-shell.log"
GUI_LOG_MAX_BYTES = 1024 * 1024

_gui_log: TextIO | None = None


def local_url(config: Config) -> str:
    host = f"[{config.host}]" if ":" in config.host else config.host
    return f"http://{host}:{config.port}"


def instance_key(config_path: Path) -> str:
    normalized = str(config_path.resolve()).casefold().encode("utf-8")
    return hashlib.sha256(normalized).hexdigest()[:20]


def load_or_create_control_token(data_dir: Path) -> str:
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / CONTROL_TOKEN_NAME
    try:
        existing = path.read_text(encoding="ascii").strip()
    except OSError:
        existing = ""
    if len(existing) >= 32:
        return existing
    token = secrets.token_urlsafe(32)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(token + "\n", encoding="ascii")
    try:
        temporary.chmod(0o600)
    except OSError:
        pass
    os.replace(temporary, path)
    return token


def _rotate_console_log(path: Path) -> None:
    """Keep the previous daemon's console output as ``.1`` instead of growing forever.

    The redirect is a crash catcher, so the generation that matters is the one
    from the daemon that just died; one rotated copy preserves it. Skipped when
    the file is still held open (a predecessor that has not finished exiting).
    """
    try:
        if path.is_file() and path.stat().st_size > 0:
            os.replace(path, path.with_suffix(".log.1"))
    except OSError:
        pass


def health_snapshot(url: str, *, timeout: float = 1.0) -> dict[str, object] | None:
    try:
        with urllib.request.urlopen(f"{url}/api/health", timeout=timeout) as response:
            payload = json.load(response)
    except (OSError, ValueError, urllib.error.URLError):
        return None
    return payload if isinstance(payload, dict) and payload.get("ok") is True else None


def request_daemon_shutdown(
    url: str, token: str, *, timeout: float = 5.0, mode: str = "quit"
) -> bool:
    """Intent-signaled daemon shutdown: "quit" reaps sessions, "restart" preserves
    supervisor-owned sessions for the next daemon to reattach."""
    request = urllib.request.Request(
        f"{url}/api/desktop/shutdown",
        data=json.dumps({"mode": mode}).encode("utf-8"),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return int(response.status) == 202
    except (OSError, urllib.error.URLError):
        return False


def daemon_command(
    config_path: Path,
    *,
    executable: str | None = None,
    frozen: bool | None = None,
) -> list[str]:
    executable = executable or sys.executable
    frozen = bool(getattr(sys, "frozen", False)) if frozen is None else frozen
    config_args = ["--config", str(config_path)]
    if frozen:
        return [executable, "--daemon-child", *config_args]
    return [executable, "-m", "swe_mux", *config_args]


def startup_command(
    config_path: Path,
    *,
    executable: str | None = None,
    frozen: bool | None = None,
) -> str:
    executable = executable or sys.executable
    frozen = bool(getattr(sys, "frozen", False)) if frozen is None else frozen
    if frozen:
        parts = [executable, "--hidden", "--config", str(config_path)]
    else:
        python = Path(executable)
        pythonw = python.with_name("pythonw.exe")
        parts = [str(pythonw if pythonw.exists() else python), "-m", "swe_mux.desktop"]
        parts.extend(["--hidden", "--config", str(config_path)])
    return subprocess.list2cmdline(parts)


def _shell_import_failure(exc: ImportError) -> str:
    """What to tell someone whose tray cannot import its toolkit.

    This message is read in a message box by a person who has just installed
    swe-mux and double-clicked something, so it gets one job: name a command
    they can run *here*. It used to name two that they could not - `uv sync
    --extra desktop` needs a checkout, and "acquire them from Settings" needs a
    running daemon, which needed a terminal - which made the first-run failure of
    a desktop app a dead end that pointed back at a console.

    Since 2026-08-30 `pystray` and `pywebview` are base dependencies, so reaching
    this at all means a partially-installed environment rather than an option
    nobody picked, and the remedy is a reinstall derived from how this copy got
    here (`install_location.reinstall_command`).
    """
    from .desktop_runtime import missing_shell_modules
    from .install_location import detect_install_location

    missing = missing_shell_modules()
    names = ", ".join(missing) if missing else str(exc)
    lines = [
        f"The swe-mux desktop shell cannot start: this Python cannot import {names}.",
        "",
        "These ship as ordinary dependencies of swe-mux on Windows, so an install "
        "that has them missing is incomplete rather than minimal.",
    ]
    try:
        remedy = detect_install_location().reinstall_command()
    except Exception:  # noqa: BLE001 - a diagnostic must not fail over a diagnostic
        remedy = ""
    if remedy:
        lines += ["", f"Reinstall with:  {remedy}"]
    lines += [
        "",
        "swe-mux itself is unaffected - `muxd` still serves the browser UI at "
        "http://127.0.0.1:8765 without the tray.",
    ]
    return "\n".join(lines)


def create_tray_image(size: int = 64):  # type: ignore[no-untyped-def]
    from PIL import Image, ImageDraw

    scale = max(1, size // 16)
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle(
        (2 * scale, 2 * scale, size - 2 * scale, size - 2 * scale),
        radius=3 * scale,
        fill=(9, 10, 12, 255),
        outline=(139, 212, 80, 255),
        width=max(1, scale),
    )
    draw.line(
        (5 * scale, 6 * scale, 8 * scale, 8 * scale, 5 * scale, 10 * scale),
        fill=(139, 212, 80, 255),
        width=max(2, scale),
        joint="curve",
    )
    draw.line(
        (9 * scale, 11 * scale, 12 * scale, 11 * scale),
        fill=(217, 221, 226, 255),
        width=max(1, scale),
    )
    return image


def _run_key_enabled(config: Config) -> bool:
    """Whether `HKCU\\...\\Run` holds this install's own login command."""
    if sys.platform != "win32":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            value, _ = winreg.QueryValueEx(key, RUN_VALUE)
    except OSError:
        return False
    assert config.config_path is not None
    return str(value) == startup_command(config.config_path)


def _startup_shortcut_present() -> bool:
    """Whether a `shell:startup` link written by `shortcuts.py` is in place."""
    from .shortcuts import SHORTCUT_FILENAME, SLOT_STARTUP, resolve_folders

    try:
        return (resolve_folders().for_slot(SLOT_STARTUP) / SHORTCUT_FILENAME).is_file()
    except Exception:  # noqa: BLE001 - a known-folder lookup must not break the menu
        return False


def _remove_startup_shortcut(config: Config) -> None:
    """Take back a `shell:startup` link when the toggle is turned off.

    Uses `apply_shortcuts(remove=True)` rather than unlinking the file, because
    removal there addresses all three slots by design and is the one code path
    that knows how this project's links are named and recorded.
    """
    from .shortcuts import apply_shortcuts

    try:
        apply_shortcuts(config=config, remove=True)
    except Exception as exc:  # noqa: BLE001 - reported, never raised at a menu click
        ledger(config.data_dir, f"could not remove the login shortcut: {exc}")


def _ask_yes_no(title: str, message: str) -> bool:
    """A modal yes/no, or False anywhere that cannot show one.

    False rather than True for an unanswerable question: this gates writing files
    into the user's Start Menu, and the safe reading of "nobody could be asked" is
    that nobody said yes.
    """
    if sys.platform != "win32":
        return False
    result = ctypes.windll.user32.MessageBoxW(
        None,
        native_text(message),
        native_text(title),
        MB_YESNO | MB_ICONQUESTION | MB_SETFOREGROUND | MB_TOPMOST,
    )
    return int(result) == ID_YES


def show_desktop_warning(title: str, message: str) -> None:
    """Show tray-owned feedback even while the WebView is hidden."""
    if sys.platform == "win32":
        ctypes.windll.user32.MessageBoxW(
            None,
            native_text(message),
            native_text(title),
            MB_OK | MB_ICONWARNING | MB_SETFOREGROUND | MB_TOPMOST,
        )
    else:
        print(f"swe-mux: {message}", file=sys.stderr)


class WindowsSingleInstance:
    def __init__(self, key: str) -> None:
        if sys.platform != "win32":
            raise RuntimeError(ui_message("desktop.afd6c8f499"))
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        self.kernel32.CreateMutexW.restype = ctypes.c_void_p
        self.kernel32.CreateEventW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_bool,
            ctypes.c_bool,
            ctypes.c_wchar_p,
        ]
        self.kernel32.CreateEventW.restype = ctypes.c_void_p
        self.kernel32.SetEvent.argtypes = [ctypes.c_void_p]
        self.kernel32.SetEvent.restype = ctypes.c_bool
        self.kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        self.kernel32.WaitForSingleObject.restype = ctypes.c_uint32
        self.kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        self.kernel32.CloseHandle.restype = ctypes.c_bool
        self.mutex = self.kernel32.CreateMutexW(None, False, f"Local\\swe-mux-desktop-{key}")
        if not self.mutex:
            raise ctypes.WinError(ctypes.get_last_error())
        self.already_running = ctypes.get_last_error() == ERROR_ALREADY_EXISTS
        self.event = self.kernel32.CreateEventW(
            None, False, False, f"Local\\swe-mux-desktop-show-{key}"
        )
        if not self.event:
            self.close()
            raise ctypes.WinError(ctypes.get_last_error())

    def signal_existing(self) -> None:
        """Wake the running instance, and let it take the foreground when it does.

        Windows gives foreground rights to the process the user just started (from a
        shortcut, or from a browser opening a ``swe-mux://`` link), not to the instance
        that was already running, which would otherwise only flash in the taskbar.
        Passing them on is best effort: refused, the window still restores.
        """
        if not self.event:
            return
        with suppress(Exception):
            ctypes.windll.user32.AllowSetForegroundWindow(ctypes.c_uint32(ASFW_ANY))
        self.kernel32.SetEvent(self.event)

    def wait_for_activation(self, timeout_ms: int = 500) -> bool:
        return bool(
            self.event
            and self.kernel32.WaitForSingleObject(self.event, timeout_ms) == WAIT_OBJECT_0
        )

    def close(self) -> None:
        if getattr(self, "event", None):
            self.kernel32.CloseHandle(self.event)
            self.event = None
        if getattr(self, "mutex", None):
            self.kernel32.CloseHandle(self.mutex)
            self.mutex = None


class DesktopRuntime:
    def __init__(
        self, config: Config, *, hidden: bool = False, initial_link: SessionLink | None = None
    ) -> None:
        self.config = config
        configure_native_language(config.config_path)
        self.hidden = hidden
        self.url = local_url(config)
        # A cold launch from a `swe-mux://` link opens straight onto the linked session; the
        # page reads it from its own URL exactly as it reads a web link.
        self.initial_link = initial_link
        self.start_url = page_url(self.url, initial_link) if initial_link else app_url(self.url)
        self.child: subprocess.Popen[bytes] | None = None
        self.window: Any = None
        self.icon: Any = None
        self.window_state_path = config.data_dir / WINDOW_STATE_NAME
        self.window_state_recorder: WindowStateRecorder | None = None
        # pywebview's WebView2 backend answers no permission request at all, so
        # without this the microphone is whatever the installed runtime does with
        # an unhandled one, for whatever origin the shell has been pointed at.
        # This makes it the daemon's origin, only, and nothing else.
        self.microphone_grant = WebviewMicrophoneGrant(
            self.url, note=lambda message: ledger(config.data_dir, message)
        )
        self.exiting = False
        self.stop = threading.Event()
        # A crashed or hung page is reloaded with Preview documents paused, so a
        # restored tab cannot freeze the window again (`desktop_renderer.py`).
        self.renderer_guard = RendererGuard(
            self.url,
            note=lambda message: ledger(config.data_dir, message),
            warn=self._warn_in_background,
            stop=self.stop,
        )
        #: The operator's own WebView2 browser arguments, handed back to children.
        self.inherited_browser_arguments: str | None = os.environ.get(BROWSER_ARGUMENTS_ENV)
        self.recovery_pause = threading.Event()
        assert config.config_path is not None
        self.instance = WindowsSingleInstance(instance_key(config.config_path))
        self.token = load_or_create_control_token(config.data_dir)
        enable_crash_tracebacks(config.data_dir)
        if process_in_job():
            # The tray has no console; the ledger is the only place this
            # warning can survive. A tray inside a session's kill-on-close Job
            # dies (with its daemon) when that session is removed.
            ledger(
                config.data_dir,
                f"tray pid {os.getpid()} started inside a Windows Job object "
                "(launched from within a session?); it and its daemon may be "
                "terminated when that Job closes",
            )

    def ensure_daemon(self, *, wait_seconds: float | None = None) -> bool:
        """Start the daemon unless one is already serving; report whether it answered.

        **A daemon that is still running has not failed - it is still starting.**
        Only a child that actually exits is a failure, and it is raised as one
        immediately rather than after the budget. Exhausting the budget with the
        child alive returns False, which leaves the caller to keep the tray up
        and load the window once health arrives.

        The budget resolves at call time rather than as a default argument value,
        so `DAEMON_HEALTH_TIMEOUT_SECONDS` stays the single authority for it.
        """
        budget = DAEMON_HEALTH_TIMEOUT_SECONDS if wait_seconds is None else wait_seconds
        if health_snapshot(self.url) is not None:
            return True
        self._spawn_daemon()
        assert self.child is not None
        started = time.monotonic()
        deadline = started + budget
        while time.monotonic() < deadline:
            if health_snapshot(self.url, timeout=0.5) is not None:
                ledger(
                    self.config.data_dir,
                    f"daemon pid {self.child.pid} answered health after "
                    f"{time.monotonic() - started:.1f}s",
                )
                return True
            code = self.child.poll()
            if code is not None:
                raise RuntimeError(
                    ui_message(
                        "desktop.03d33454ca",
                        value1=code,
                        value2=time.monotonic() - started,
                        value3=self.config.data_dir / "desktop-daemon.log",
                    )
                )
            time.sleep(0.15)
        ledger(
            self.config.data_dir,
            f"daemon pid {self.child.pid} is still starting after "
            f"{budget:.0f}s; the tray will load the window when it answers",
        )
        return False

    def _spawn_daemon(self) -> None:
        assert self.config.config_path is not None
        from .spawn_contract import scrub_claude_session_markers

        # Scrubbed so a shell launched from inside an agent session cannot pass
        # parent-Claude child-session markers down to every terminal.
        environment = scrub_claude_session_markers(os.environ)
        environment[CONTROL_TOKEN_ENV] = self.token
        # The shell adds sandboxed-iframe isolation for its own WebView2 only; the
        # daemon, and every terminal it spawns, gets the operator's value back.
        inherited = getattr(self, "inherited_browser_arguments", None)
        if inherited is None:
            environment.pop(BROWSER_ARGUMENTS_ENV, None)
        else:
            environment[BROWSER_ARGUMENTS_ENV] = inherited
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        log_path = self.config.data_dir / "desktop-daemon.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        _rotate_console_log(log_path)
        with log_path.open("ab", buffering=0) as log:
            # cwd anchors in the data dir: an Explorer launch inherits
            # cwd=dist/swe-mux, and any long-lived process anchored there locks
            # the dist tree against session-preserving rebuilds. Breakaway
            # spawn: a tray relaunched from inside a session sits in that
            # session's kill-on-close Job, and the daemon must not inherit it.
            self.child = popen_outside_job(
                daemon_command(self.config.config_path),
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                cwd=str(self.config.data_dir),
                creationflags=flags,
            )
        ledger(self.config.data_dir, f"tray spawned daemon pid {self.child.pid}")
        self._watch_daemon_exit(self.child)

    def _spawn_recovery_daemon(self) -> dict[str, Any]:
        import psutil

        self._spawn_daemon()
        assert self.child is not None
        return {"pid": self.child.pid, "created_at": psutil.Process(self.child.pid).create_time()}

    def _start_daemon_recovery(self) -> None:
        recovery = DaemonRecovery(
            self.config.data_dir,
            self.token,
            # A longer probe than the window's: this one decides whether to kill
            # the daemon, and a loaded loop that answers in 1.5s is not hung.
            health=lambda: health_snapshot(self.url, timeout=PROBE_TIMEOUT_SECONDS) is not None,
            spawn=self._spawn_recovery_daemon,
            stop=self.stop,
            pause=self.recovery_pause,
        )
        threading.Thread(target=recovery.run, name="mux-daemon-recovery", daemon=True).start()

    def _watch_daemon_exit(self, child: subprocess.Popen[bytes]) -> None:
        """Ledger the daemon's exit code; external kills leave no other trace.

        A daemon terminated by a closing Job object or taskkill writes nothing
        of its own, so the tray — which holds the process handle — is the only
        observer that can record how the child actually ended.
        """

        def wait() -> None:
            code = child.wait()
            ledger(
                self.config.data_dir,
                f"daemon pid {child.pid} exited with code {code}",
            )

        threading.Thread(target=wait, name="mux-daemon-exit-watch", daemon=True).start()

    def _warn_in_background(self, title: str, message: str) -> None:
        """A modal warning that blocks nothing: the caller may be the WinForms UI thread."""
        threading.Thread(
            target=show_desktop_warning,
            args=(title, message),
            name="swe-mux-warning",
            daemon=True,
        ).start()

    def show(self, *_: object) -> None:
        if self.window is None or self.exiting:
            return
        self.window.show()
        self.window.restore()

    def _load_window_state(self, webview: Any) -> DesktopWindowState | None:
        try:
            saved = load_window_state(self.window_state_path)
        except FileNotFoundError:
            ledger(
                self.config.data_dir,
                f"desktop window state absent; using {DEFAULT_WINDOW_WIDTH}x"
                f"{DEFAULT_WINDOW_HEIGHT} centered",
            )
            return None
        except (OSError, ValueError) as exc:
            ledger(
                self.config.data_dir,
                f"desktop window state invalid; using defaults ({exc})",
            )
            return None

        try:
            restored = fit_window_state(saved, webview.screens)
        except Exception as exc:
            ledger(
                self.config.data_dir,
                f"desktop monitor inventory unavailable; restoring saved bounds unchanged ({exc})",
            )
            restored = saved
        if restored != saved:
            try:
                save_window_state(self.window_state_path, restored)
            except OSError as exc:
                ledger(
                    self.config.data_dir,
                    f"desktop window state adjustment could not be saved ({exc})",
                )
            else:
                ledger(
                    self.config.data_dir,
                    "desktop window state fitted to current monitors "
                    f"x={restored.x} y={restored.y} width={restored.width} "
                    f"height={restored.height} maximized={restored.maximized}",
                )
        else:
            ledger(
                self.config.data_dir,
                "desktop window state restored "
                f"x={restored.x} y={restored.y} width={restored.width} "
                f"height={restored.height} maximized={restored.maximized}",
            )
        return restored

    def _window_state_saved(self, state: DesktopWindowState) -> None:
        ledger(
            self.config.data_dir,
            "desktop window state saved "
            f"x={state.x} y={state.y} width={state.width} "
            f"height={state.height} maximized={state.maximized}",
        )

    def _window_state_failed(self, exc: Exception) -> None:
        ledger(self.config.data_dir, f"desktop window state save failed ({exc})")

    def _flush_window_state(self) -> None:
        recorder = getattr(self, "window_state_recorder", None)
        if recorder is not None:
            recorder.flush()

    def _capture_initial_window_state(self, *_: object) -> None:
        recorder = self.window_state_recorder
        if recorder is None:
            return
        try:
            x = self.window.x
            y = self.window.y
            width = self.window.width
            height = self.window.height
        except Exception as exc:
            ledger(
                self.config.data_dir,
                f"desktop initial window geometry unavailable ({exc})",
            )
            return
        recorder.moved(x, y)
        recorder.resized(width, height)

    def open_external(self, *_: object) -> None:
        webbrowser.open(app_url(self.url), new=2)

    def reload_window(self, *_: object) -> None:
        if self.window is None or self.exiting:
            return
        ledger(self.config.data_dir, "tray requested a window reload with previews paused")
        self.renderer_guard.safe_reload()
        self.show()

    def startup_enabled(self, _item: object | None = None) -> bool:
        """Whether *anything* starts swe-mux at login, not just this menu item.

        There are two mechanisms and they were written by different features:
        this toggle writes an `HKCU\\...\\Run` value, and `shortcuts.py` writes a
        `.lnk` into `shell:startup` for `swemux install-shortcut --startup` and for
        the first-run offer. Windows honours both, so reporting only the registry
        one meant a tick box that read "off" beside a swe-mux that demonstrably
        did start with Windows - and toggling it "on" then left two entries
        racing to launch the same single-instance app.

        Either present is enabled. `toggle_startup` clears both when it turns the
        setting off, which is what makes that true rather than optimistic.
        """
        return _run_key_enabled(self.config) or _startup_shortcut_present()

    def toggle_startup(self, icon: object, _item: object) -> None:
        import winreg

        assert self.config.config_path is not None
        if self.startup_enabled():
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
                with suppress(OSError):
                    winreg.DeleteValue(key, RUN_VALUE)
            # The other mechanism, or the user turns it off and it stays on.
            _remove_startup_shortcut(self.config)
        else:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
                winreg.SetValueEx(
                    key,
                    RUN_VALUE,
                    0,
                    winreg.REG_SZ,
                    startup_command(self.config.config_path),
                )
        update = getattr(icon, "update_menu", None)
        if update:
            update()

    def offer_shortcuts(self) -> None:
        """Ask once, on the first start that could have been the last confusing one.

        Runs on its own thread: `MessageBoxW` is modal and pystray dispatches menu
        callbacks on the thread that owns the icon, so doing this inline would
        freeze the tray behind a dialog nobody has answered yet.

        Every failure here is swallowed into the ledger. The offer is a
        convenience on top of a working app, and a shortcut writer that takes the
        tray down with it would be a strictly worse trade than never offering.
        """
        from . import first_run
        from .install_location import INSTALL_FROZEN, detect_install_location
        from .shortcuts import SHORTCUT_FILENAME, SLOT_START_MENU, resolve_folders

        try:
            location = detect_install_location()
            folders = resolve_folders()
            present = (folders.for_slot(SLOT_START_MENU) / SHORTCUT_FILENAME).is_file()
            if not first_run.should_offer(
                data_dir=self.config.data_dir,
                frozen=location.kind == INSTALL_FROZEN,
                start_menu_present=present,
            ):
                return
            accepted = _ask_yes_no(first_run.OFFER_TITLE, first_run.OFFER_TEXT)
            first_run.record_answer(self.config.data_dir, accepted=accepted)
            ledger(
                self.config.data_dir,
                f"first-run shortcut offer: {'accepted' if accepted else 'declined'}",
            )
            if not accepted:
                return
            from .shortcuts import apply_shortcuts

            report = apply_shortcuts(
                config=self.config,
                slots=first_run.OFFER_SLOTS,
                location=location,
            )
            if not report.ok:
                show_desktop_warning(
                    ui_message("desktop.48ccb0e0f1"),
                    ui_message("desktop.7bdad06c40", value1=self.config.data_dir / "lifecycle.log"),
                )
        except Exception as exc:  # noqa: BLE001 - never take the tray down for this
            ledger(self.config.data_dir, f"first-run shortcut offer failed: {exc}")

    def close_to_tray(self) -> bool | None:
        if self.exiting:
            return None
        self._flush_window_state()
        self.window.hide()
        return False

    def hide_minimized(self) -> None:
        if not self.exiting:
            self.window.hide()

    def restart_daemon(self, *_: object) -> None:
        # Ledgered on entry and on failure: this runs as a tray callback, where an
        # exception is swallowed, so before this a click that did nothing left no
        # trace at all (2026-10-22, a restart tried during a hang).
        ledger(self.config.data_dir, "tray restart requested")
        pause = getattr(self, "recovery_pause", None)
        if pause is not None:
            pause.set()
        try:
            # Drain an already committed automatic recovery without holding the
            # fence across HTTP: the daemon needs it to record detach intent.
            with recovery_lock(self.config.data_dir):
                pass
            self._restart_daemon()
        except Exception as exc:  # noqa: BLE001 - the tray would otherwise drop it unseen
            ledger(self.config.data_dir, f"tray restart failed: {type(exc).__name__}: {exc}")
            show_desktop_warning(ui_message("desktop.b8864cf013"), str(exc) or type(exc).__name__)
        finally:
            if pause is not None:
                pause.clear()

    def _restart_daemon(self) -> None:
        """Replace the daemon process while supervisor-owned sessions keep running.

        The session-preserving half of "reload with my changes": the daemon is
        asked to detach (mode=restart), then a fresh daemon is spawned and
        reattaches to the supervisor's live sessions.
        """
        if self.exiting:
            return
        if health_snapshot(self.url) is not None:
            ledger(self.config.data_dir, "tray restart: asking the serving daemon to detach")
            if not request_daemon_shutdown(self.url, self.token, mode="restart"):
                ledger(self.config.data_dir, "tray restart: the daemon refused the restart request")
                show_desktop_warning(
                    ui_message("desktop.b8864cf013"),
                    ui_message("desktop.418a860ca9"),
                )
                return
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and health_snapshot(self.url, timeout=0.25):
                time.sleep(0.1)
            if self.child is not None and self.child.poll() is None:
                try:
                    self.child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.child.terminate()
            self.child = None
        else:
            ledger(self.config.data_dir, "tray restart: no daemon answered health; starting one")
        try:
            if not self.ensure_daemon(wait_seconds=DAEMON_RESTART_WAIT_SECONDS):
                show_desktop_warning(
                    ui_message("desktop.bd3f3ccdf6"),
                    ui_message("desktop.848a6e20b7"),
                )
        except RuntimeError as exc:
            show_desktop_warning(ui_message("desktop.b8864cf013"), str(exc))

    def _reap_supervisor(self) -> None:
        """Reap supervised sessions ourselves when the daemon runs out of budget.

        The tray holds the config, so it can do what the daemon did not finish.
        The supervisor's Job close is the authoritative reap; history
        finalization is worth losing next to leaving agents running invisibly.
        """
        try:
            import asyncio

            from .supervisor_client import kill_server

            if asyncio.run(kill_server(self.config)):
                ledger(self.config.data_dir, "tray reaped the PTY supervisor on quit")
        except Exception as exc:
            ledger(self.config.data_dir, f"tray could not reap the PTY supervisor: {exc}")

    def quit(self, *_: object) -> None:
        if self.exiting:
            return
        self.stop.set()  # Fence automatic recovery before asking the daemon to quit.
        with recovery_lock(self.config.data_dir):
            pass
        self._flush_window_state()
        stopped = request_daemon_shutdown(self.url, self.token, mode="quit")
        if stopped:
            deadline = time.monotonic() + 15
            while (
                time.monotonic() < deadline and health_snapshot(self.url, timeout=0.25) is not None
            ):
                time.sleep(0.1)
            if (
                health_snapshot(self.url, timeout=0.25) is not None
                and self.child is not None
                and self.child.poll() is None
            ):
                # The daemon overran its budget mid-teardown, so the supervisor
                # may never have received `reap_all_and_exit`. Terminating the
                # daemon alone would leave the supervisor and its remaining
                # agents running headless — the user believes everything quit
                # while sessions keep consuming quota and reappear next launch.
                self._reap_supervisor()
                self.child.terminate()
        elif self.child is None and health_snapshot(self.url) is not None:
            show_desktop_warning(
                ui_message("desktop.42bcb230f0"),
                ui_message("desktop.fcf68aed85"),
            )
        elif self.child is not None and self.child.poll() is None:
            self.child.terminate()
        self.exiting = True
        self.stop.set()
        if self.icon is not None:
            self.icon.stop()
        if self.window is not None:
            self.window.destroy()

    def activation_loop(self) -> None:
        while not self.stop.is_set():
            if self.instance.wait_for_activation():
                self.show()
                self.deliver_pending_links()

    def deliver_pending_links(self) -> None:
        """Hand every link a second launch left in the mailbox to the window, oldest first.

        Each is applied by the page in order, so the last one is what stays focused, and
        every one that carried a browser tab's hand-off id is reported back to that tab.
        """
        try:
            drained = drain_links(self.config.data_dir)
        except Exception as exc:  # noqa: BLE001 - a bad mailbox must not end activation
            ledger(self.config.data_dir, f"desktop link mailbox unreadable: {exc}")
            return
        if drained.dropped:
            summary = " ".join(
                f"{reason}={count}" for reason, count in sorted(drained.dropped.items())
            )
            ledger(self.config.data_dir, f"desktop link mailbox dropped {summary}")
        for link in drained.links:
            self.deliver_link(link)

    def deliver_link(self, link: SessionLink) -> None:
        """Put `link` in front of the running page without reloading it, if it can.

        `ExecuteScriptAsync` posted to the UI thread, for the reasons `desktop_permissions`
        gives for its marker: `evaluate_js` blocks on pywebview's readiness and round-trips a
        result nobody needs. The script itself falls back to navigating when the document is
        not the app. Only when there is no WebView2 control to talk to at all does this
        navigate from here instead, which reloads the page onto the link.
        """
        window = self.window
        if window is None or self.exiting:
            ledger(
                self.config.data_dir,
                f"desktop link dropped session={link.session_id} handoff={link.handoff or '-'}: "
                "no window",
            )
            return
        script = delivery_script(link, self.url)
        try:
            control = await_webview_control(window, wait_seconds=LINK_CONTROL_WAIT_SECONDS)
        except Exception:  # noqa: BLE001 - the navigation fallback below still works
            control = None
        outcome: list[str] = []
        ran = threading.Event()

        def push() -> None:
            try:
                core = control.CoreWebView2 if control is not None else None
                if core is None:
                    outcome.append("no-core")
                    return
                core.ExecuteScriptAsync(script)
                outcome.append("script")
            except Exception as exc:  # noqa: BLE001 - reported on the caller's thread
                outcome.append(f"error {type(exc).__name__}: {exc}")
            finally:
                ran.set()

        if control is not None:
            try:
                # Posted, then waited on with a bound: a wedged UI thread must not take
                # the activation loop (and every later launch's "bring forward") with it.
                on_ui_thread(window.native, push, wait=False)
            except Exception as exc:  # noqa: BLE001
                outcome.append(f"error {type(exc).__name__}: {exc}")
                ran.set()
            if not ran.wait(LINK_UI_WAIT_SECONDS):
                # Still queued on a busy UI thread; it runs the script when it gets there,
                # so navigating as well would only reload the page under it.
                outcome.append("queued")
        via = outcome[0] if outcome else "no-control"
        if via not in {"script", "queued"}:
            try:
                window.load_url(page_url(self.url, link))
            except Exception as exc:  # noqa: BLE001
                ledger(
                    self.config.data_dir,
                    f"desktop link failed session={link.session_id} "
                    f"handoff={link.handoff or '-'}: {type(exc).__name__}: {exc}",
                )
                return
            via = f"navigate ({via})"
        ledger(
            self.config.data_dir,
            f"desktop link delivered session={link.session_id} "
            f"handoff={link.handoff or '-'} via={via}",
        )

    def register_link_type(self) -> None:
        """Keep the per-user `swe-mux://` registration pointing at this shell.

        Every start, because the registration must name the executable that would answer
        it: a redeploy, an update or a move changes that, and an entry naming a missing
        program is what the daemon refuses to send a browser tab to. Writes only when
        the value differs, and never fails the start.
        """
        assert self.config.config_path is not None
        try:
            command = register_link_protocol(self.config.config_path)
        except OSError as exc:
            ledger(self.config.data_dir, f"could not register the swe-mux:// link type: {exc}")
            return
        if command is not None:
            ledger(self.config.data_dir, f"registered the swe-mux:// link type: {command}")

    def load_when_healthy(self) -> None:
        """Load the window once a daemon that outlived the start budget answers.

        Runs on the WebView's post-start thread, so the tray, the activation
        signal and the window all exist while it waits. The window was created
        against a daemon that was not serving yet and is showing WebView2's
        connection error until this reload lands. Only a daemon that exits ends
        the wait, because uptime alone is never evidence of failure.
        """
        while not self.stop.is_set():
            if health_snapshot(self.url, timeout=0.5) is not None:
                ledger(self.config.data_dir, "daemon answered health; loading the window")
                window = self.window
                if window is not None:
                    window.load_url(self.start_url)
                return
            child = self.child
            if child is not None and child.poll() is not None:
                ledger(
                    self.config.data_dir,
                    f"daemon pid {child.pid} exited (code {child.returncode}) before it "
                    "ever answered health",
                )
                show_desktop_warning(
                    ui_message("desktop.bb892d4a33"),
                    ui_message(
                        "desktop.9102e72e8f",
                        value1=child.returncode,
                        value2=self.config.data_dir / "desktop-daemon.log",
                    ),
                )
                return
            time.sleep(DAEMON_HEALTH_POLL_SECONDS)

    def _enable_webview_debugging(self, webview: Any) -> None:
        """Open a CDP port on the shell's WebView2 when asked, and only then.

        The shell runs with ``debug=False``, so a client-side failure inside it
        has no console, no devtools and no network tab, and the daemon's logs
        cannot see it either: a request that never leaves the page leaves no
        trace anywhere. That is not hypothetical - a `talk:error` whose whole
        cause was client side cost an afternoon precisely because there was
        nowhere to look. This is the somewhere.

        Off unless ``SWE_MUX_WEBVIEW_DEBUG_PORT`` names a port, because it is a
        real surface: anything that can reach the port can drive the page.
        Chromium binds it to loopback only.
        """
        raw = os.environ.get(WEBVIEW_DEBUG_PORT_ENV, "").strip()
        if not raw:
            return
        try:
            port = int(raw)
        except ValueError:
            ledger(self.config.data_dir, f"{WEBVIEW_DEBUG_PORT_ENV}={raw!r} is not a port")
            return
        if not 1 <= port <= 65535:
            ledger(self.config.data_dir, f"{WEBVIEW_DEBUG_PORT_ENV}={port} is out of range")
            return
        webview.settings["REMOTE_DEBUGGING_PORT"] = port
        ledger(self.config.data_dir, f"webview remote debugging on 127.0.0.1:{port}")

    def run(self) -> None:
        try:
            import pystray
            import webview
        except ImportError as exc:
            raise RuntimeError(_shell_import_failure(exc)) from exc

        # A daemon that has not answered yet still gets a tray and a window: the
        # shell is the only way to reach the app, and exiting here used to strand
        # the user with a healthy daemon and nothing to talk to it.
        healthy = self.ensure_daemon()
        self._start_daemon_recovery()
        self.register_link_type()
        if self.initial_link is not None:
            ledger(
                self.config.data_dir,
                f"desktop shell opening on link session={self.initial_link.session_id} "
                f"handoff={self.initial_link.handoff or '-'}",
            )
        webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True
        self._enable_webview_debugging(webview)
        # Before pywebview creates the WebView2 environment, which reads it once.
        configure_webview_isolation(lambda message: ledger(self.config.data_dir, message))
        window_state = self._load_window_state(webview)
        self.window_state_recorder = WindowStateRecorder(
            self.window_state_path,
            window_state,
            on_saved=self._window_state_saved,
            on_error=self._window_state_failed,
        )
        self.window = webview.create_window(
            "swe-mux",
            self.start_url,
            width=window_state.width if window_state else DEFAULT_WINDOW_WIDTH,
            height=window_state.height if window_state else DEFAULT_WINDOW_HEIGHT,
            x=window_state.x if window_state else None,
            y=window_state.y if window_state else None,
            min_size=(MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT),
            hidden=self.hidden,
            maximized=window_state.maximized if window_state else False,
            text_select=True,
            background_color="#090a0c",
        )
        # Armed here rather than after `webview.start()`, which never returns
        # while the app is up. The control it needs is built inside that call,
        # so the grant polls for it on its own thread.
        self.microphone_grant.attach(self.window)
        self.renderer_guard.attach(self.window)
        self.window.events.closing += self.close_to_tray
        self.window.events.shown += self._capture_initial_window_state
        self.window.events.moved += self.window_state_recorder.moved
        self.window.events.resized += self.window_state_recorder.resized
        self.window.events.maximized += self.window_state_recorder.maximized
        self.window.events.minimized += self.window_state_recorder.minimized
        self.window.events.restored += self.window_state_recorder.restored
        self.window.events.minimized += self.hide_minimized
        menu_items = [
            pystray.MenuItem(
                native_label("desktop.b13472970c", self.config.config_path), self.show, default=True
            ),
            pystray.MenuItem(
                native_label("desktop.62a2dc1bd5", self.config.config_path), self.open_external
            ),
            # Reachable when the page itself is not: it terminates the page's renderer
            # rather than asking a hung one to navigate, and reloads with Preview
            # documents paused so a restored tab cannot freeze it again.
            pystray.MenuItem(
                native_label("desktop.9c0d730e70", self.config.config_path), self.reload_window
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                native_label("desktop.0bfcd9317d", self.config.config_path),
                self.toggle_startup,
                checked=self.startup_enabled,
            ),
        ]
        if self.config.pty_supervisor_enabled:
            # Only meaningful with the PTY supervisor: without it a daemon
            # restart kills every session, so the item would be a footgun. The
            # setting is on by default, so this is now shown almost always -
            # and it is the *setting*, not evidence a supervisor attached. A
            # daemon whose supervisor failed to spawn shows the item and
            # `/api/daemon/restart` refuses it with 409, which is the honest
            # order: the route knows the runtime state and the tray does not.
            menu_items.append(
                pystray.MenuItem(
                    native_label("desktop.d601877331", self.config.config_path), self.restart_daemon
                )
            )
        menu_items.extend(
            [
                pystray.Menu.SEPARATOR,
                pystray.MenuItem(
                    native_label("desktop.5a49dba90b", self.config.config_path), self.quit
                ),
            ]
        )
        self.icon = pystray.Icon(
            "swe-mux",
            create_tray_image(),
            "swe-mux",
            menu=pystray.Menu(*menu_items),
        )
        threading.Thread(target=self.icon.run, name="swe-mux-tray", daemon=True).start()
        threading.Thread(target=self.activation_loop, name="swe-mux-activate", daemon=True).start()
        # After the tray exists, so the app the dialog is talking about is
        # visibly running behind it, and on its own thread so a dialog left
        # unanswered costs nothing.
        # Desktop integration is one resumable step in the shared onboarding UI.
        # A separate native prompt would race the browser's setup sequence.
        try:
            webview.start(
                None if healthy else self.load_when_healthy,
                debug=False,
                private_mode=False,
                storage_path=str(self.config.data_dir / "webview"),
            )
        finally:
            self.stop.set()
            if self.window_state_recorder is not None:
                self.window_state_recorder.close()
            if self.icon is not None:
                self.icon.stop()
            self.instance.close()


def show_error(message: str) -> None:
    if sys.platform == "win32":
        ctypes.windll.user32.MessageBoxW(None, native_text(message), "swe-mux", 0x10)
    elif sys.stderr is not None:
        print(f"swe-mux: {message}", file=sys.stderr)


def console_streams_present() -> bool:
    """Whether this process has somewhere to print at all.

    False under the GUI launcher, which is the state every function below exists
    to compensate for.
    """
    return sys.stdout is not None and sys.stderr is not None


def redirect_gui_streams(data_dir: Path | None = None) -> Path | None:
    """Give a console-less launch a real stdout and stderr, and return the file.

    None when the process already has streams, which is every source run, every
    test, and the daemon and supervisor children the frozen app spawns with a
    real handle. Best-effort by construction: a diagnostic that raised while
    installing itself would be strictly worse than the silence it replaces, so
    every failure here leaves the process exactly as it found it.

    Line-buffered, because the interesting content is a traceback written
    immediately before the process dies, and a block-buffered copy of it is a
    copy nobody ever reads.
    """
    global _gui_log
    if console_streams_present() or _gui_log is not None:
        return None
    try:
        from .config import default_data_dir

        directory = data_dir if data_dir is not None else default_data_dir()
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / GUI_LOG_NAME
        _rotate_gui_log(path)
        handle = path.open("a", encoding="utf-8", errors="replace", buffering=1)
    except OSError:
        return None
    _gui_log = handle
    sys.stdout = handle
    sys.stderr = handle
    handle.write(
        f"\n===== swe-mux desktop shell started {time.strftime('%Y-%m-%d %H:%M:%S')} "
        f"pid {os.getpid()} =====\n"
    )
    return path


def _rotate_gui_log(path: Path) -> None:
    """One rotated generation, matching what `lifecycle.ledger` keeps.

    The generation that matters is the launch that just failed, and a file that
    grows forever behind a tray icon nobody looks at is its own defect.
    """
    try:
        if path.is_file() and path.stat().st_size > GUI_LOG_MAX_BYTES:
            os.replace(path, path.with_suffix(".log.1"))
    except OSError:
        pass


def report_launch_failure(message: str, exception: BaseException | None = None) -> None:
    """Make a failure that happened before the window exists survive the process.

    Three sinks, because they answer different questions and none subsumes the
    others: a message box, which is the only one the user sees at the moment it
    happens; the lifecycle ledger, which is where every other tray and daemon
    event already is, so the failure sits in sequence beside them; and the full
    traceback in the GUI log, because `str(exc)` names the fault and not the line.

    The data directory is resolved from the environment rather than from the
    config, since a config that will not load is one of the failures this
    reports.
    """
    try:
        from .config import default_data_dir

        data_dir = default_data_dir()
    except Exception:  # noqa: BLE001 - the reporter must not fail
        data_dir = None
    if data_dir is not None:
        ledger(data_dir, f"desktop shell failed to start: {message}")
    if exception is not None and sys.stderr is not None:
        with suppress(Exception):
            traceback.print_exception(exception, file=sys.stderr)
            sys.stderr.flush()
    if data_dir is None:
        show_error(message)
        return
    show_error(
        ui_message(
            "desktop.501013cd66",
            value1=message,
            value2=data_dir / GUI_LOG_NAME,
            value3=data_dir / "lifecycle.log",
        )
    )


def desktop_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="swe-mux", description=ui_message("desktop.1329db8aaa"))
    parser.add_argument("--config", type=Path)
    parser.add_argument("--hidden", action="store_true", help=ui_message("desktop.2e71f4c457"))
    # What Windows passes for a `swe-mux://` link (`desktop_links.protocol_command`). Not a
    # flag a person types, so it stays out of the help.
    parser.add_argument(OPEN_LINK_FLAG, dest="open_link", metavar="URL", help=argparse.SUPPRESS)
    return parser


def dispatch_internal_module(arguments: Sequence[str]) -> bool:
    """Emulate the allowlisted ``python -m`` calls emitted by bundled helpers."""
    values = list(arguments)
    if len(values) < 2 or values[0] != "-m":
        return False
    module_name = values[1]
    if module_name not in {"swe_mux.hook_client", "swe_mux.agent_launcher"}:
        return False
    previous = sys.argv
    sys.argv = [module_name, *values[2:]]
    try:
        if module_name == "swe_mux.hook_client":
            from .hook_client import main as hook_main

            hook_main()
        else:
            from .agent_launcher import main as launcher_main

            launcher_main()
    finally:
        sys.argv = previous
    return True


def _parse_desktop_arguments(arguments: list[str]) -> argparse.Namespace:
    """Parse the shell's own flags, making a usage error visible under a GUI launcher.

    argparse writes usage to ``sys.stderr`` and raises ``SystemExit(2)``. With no
    console that is a process which starts and vanishes leaving no trace at all,
    and (before `redirect_gui_streams`) it was worse than that: `argparse` writes
    to `sys.stderr` unconditionally, so a mistyped flag died on
    ``AttributeError: 'NoneType' object has no attribute 'write'`` *inside the
    error reporter*. The usage text now lands in the GUI log either way; this
    turns the exit into something the person who typed the flag can see.
    """
    try:
        return desktop_parser().parse_args(arguments)
    except SystemExit as exit_request:
        if exit_request.code not in (0, None):
            report_launch_failure(
                f"swe-mux does not understand: {' '.join(arguments)}\n"
                "Usage: swe-mux [--hidden] [--config PATH] [--open-link swe-mux://open?session=ID]"
            )
        raise


def _requested_link(config: Config, raw: str | None) -> SessionLink | None:
    """The link a `swe-mux://` launch carried, or None.

    An unreadable link still launches (or brings forward) the app, because that is what
    the person who clicked it is most likely to want; what it said is only logged, and
    only by length, since any web page can launch the scheme with any text.
    """
    if raw is None:
        return None
    link = parse_session_link(raw)
    if link is None:
        ledger(config.data_dir, f"desktop link ignored: not a session link ({len(raw)} chars)")
    return link


def _run_desktop_shell(arguments: list[str]) -> None:
    args = _parse_desktop_arguments(arguments)
    try:
        config = load_config(args.config)
        assert config.config_path is not None
        # Now that the config is known, the crash-traceback sink is armed before
        # anything native runs, rather than partway through `DesktopRuntime`.
        enable_crash_tracebacks(config.data_dir)
        link = _requested_link(config, args.open_link)
        # A link is always a visible launch: it exists to put a session on screen.
        hidden = args.hidden and link is None
        runtime = DesktopRuntime(config, hidden=hidden, initial_link=link)
        if runtime.instance.already_running:
            if link is not None:
                # Before the signal, so the running shell finds it when it wakes.
                post_link(config.data_dir, link)
                ledger(
                    config.data_dir,
                    f"desktop link handed to the running shell session={link.session_id} "
                    f"handoff={link.handoff or '-'}",
                )
            if not hidden:
                runtime.instance.signal_existing()
            runtime.instance.close()
            return
        runtime.run()
    except Exception as exc:
        report_launch_failure(str(exc) or type(exc).__name__, exc)
        raise SystemExit(1) from exc


def main(argv: Sequence[str] | None = None) -> None:
    # First, and before anything can raise: the branches below are also how the
    # frozen app starts its daemon and supervisor children, and a failure in one
    # of those has to reach a file too.
    redirect_gui_streams()
    arguments = list(argv if argv is not None else sys.argv[1:])
    if dispatch_internal_module(arguments):
        return
    if arguments[:1] == ["--daemon-child"]:
        from .__main__ import main as daemon_main

        daemon_main(arguments[1:])
        return
    if arguments[:1] == ["--supervisor-child"]:
        from .supervisor import main as supervisor_main

        supervisor_main(arguments[1:])
        return
    if arguments[:1] == ["--worker-child"]:
        # The daemon's worker process (`worker_host.py`), as the frozen app runs it.
        from .worker import main as worker_main

        worker_main(arguments[1:])
        return
    if arguments[:1] == ["--gateway-child"]:
        # The terminal gateway (`terminal_gateway.py`), as the frozen app runs it.
        from .terminal_gateway import main as gateway_main

        gateway_main(arguments[1:])
        return
    _run_desktop_shell(arguments)


if __name__ == "__main__":
    main()
