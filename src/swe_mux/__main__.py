from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from aiohttp import web

from . import app_keys as keys
from .cli import invoked_as
from .config import LOOPBACK_HOSTS, Config, load_config
from .executor_accounting import AccountedThreadPoolExecutor, SaturationMonitor
from .gil_switch import apply_gil_switch_interval
from .host_platform import IS_WINDOWS
from .http_support import ACCESS_LOG_FORMAT
from .lifecycle import ledger
from .listener_guard import ListenerGuard, ledger_writer
from .logsetup import enable_crash_tracebacks, setup_daemon_logging
from .proactor_accept import resilient_event_loop
from .process_reaper import process_in_job
from .search_path import CMD_PATH_LIMIT, normalize_environment_in_place
from .server import create_app, wait_runtime_ready
from .spawn_contract import shed_inherited_session_identity
from .tailscale import enable_mobile_voice_serve, listener_hosts, reconcile_gateway_serve
from .timer_resolution import raise_timer_resolution

#: The launcher names `[project.scripts]` declares for the daemon. Same rule as
#: the client's `LAUNCHER_NAMES`, different vocabulary; see `cli.invoked_as`.
DAEMON_LAUNCHER_NAMES = frozenset({"swemuxd"})
DEFAULT_DAEMON_PROG = "swemuxd"


def parser(prog: str | None = None) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog or invoked_as(names=DAEMON_LAUNCHER_NAMES, default=DEFAULT_DAEMON_PROG),
        description="swe-mux local daemon",
    )
    parser.add_argument("--host")
    parser.add_argument("--port", type=int)
    parser.add_argument("--config", type=Path)
    parser.add_argument(
        "--new-user-profile",
        metavar="NAME",
        help="use an isolated named setup-test profile and a separate local port",
    )
    parser.add_argument("--dev", action="store_true")
    parser.add_argument(
        "--local-only",
        action="store_true",
        help="disable the direct Tailscale listener for this run",
    )
    parser.add_argument(
        "--shutdown",
        action="store_true",
        help=(
            "kill-server: reap every session owned by the PTY supervisor and stop "
            "it, then exit. This is the only way to stop everything: the "
            "supervisor is on by default, so Ctrl-C merely detaches and leaves "
            "live sessions running for the next daemon"
        ),
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help=(
            "do not open the UI in a browser on start. Only ever opened when a "
            "terminal is watching this process, so the tray's daemon, a detached "
            "`swemux start` child and a login task are already unaffected; this "
            "is for an interactive start that should stay in the terminal. "
            "SWE_MUX_NO_BROWSER does the same for a caller that cannot pass a flag."
        ),
    )
    parser.add_argument(
        "--where",
        action="store_true",
        help=(
            "print where swe-mux is installed, whether its commands are on PATH, "
            "and how to run it when they are not, then exit"
        ),
    )
    parser.add_argument(
        "--relaunch-wait",
        action="store_true",
        help=argparse.SUPPRESS,  # successor of a self-restart: wait for the port to free
    )
    return parser


def load_daemon_config(
    argv: Sequence[str] | None = None,
) -> tuple[Config, argparse.Namespace]:
    argument_parser = parser()
    args = argument_parser.parse_args(argv)
    return resolve_daemon_config(argument_parser, args), args


def resolve_daemon_config(
    argument_parser: argparse.ArgumentParser, args: argparse.Namespace
) -> Config:
    """Apply the parsed flags to the config, or fail with a usage error.

    Split out of `load_daemon_config` so `main` can answer `--where` from the
    parsed arguments alone. That ordering is the whole point of the flag: a
    config that does not load is one of the states someone runs `--where` in, and
    a command that first refuses over `invalid config:` would be useless in
    exactly the case it exists for.
    """
    profile = getattr(args, "new_user_profile", None)
    if profile is not None:
        import re

        if args.config or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", profile):
            argument_parser.error(
                "--new-user-profile takes 1-64 letters, digits, - or _ and cannot "
                "be combined with --config"
            )
        args.config = Path.home() / ".mux-test-profiles" / profile / "config.toml"
    try:
        config = load_config(args.config)
    except (ValueError, TypeError) as exc:
        # TypeError too: a wrong-typed scalar or an unexpected keyword reaching a
        # dataclass constructor is a config problem, and it deserves the clean
        # "invalid config" message rather than a raw traceback at startup.
        argument_parser.error(f"invalid config: {exc}")
    if args.host:
        if args.host not in LOOPBACK_HOSTS:
            argument_parser.error(
                "--host controls the local listener and must be loopback; "
                "the Tailscale listener is detected automatically"
            )
        config.host = args.host
    if args.port:
        config.port = args.port
    if args.local_only:
        config.tailnet_enabled = False
    if profile is not None:
        import socket

        config.tailnet_enabled = False
        config.wsl_bridge_enabled = False
        if not args.port:
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                config.port = int(probe.getsockname()[1])
        logging.getLogger(__name__).info(
            "isolated onboarding profile selected", extra={"profile": profile, "port": config.port}
        )
    return config


async def serve(
    config: Config,
    *,
    desktop_control_token: str | None = None,
    relaunch_command: list[str] | None = None,
    browser: bool = False,
) -> None:
    # First, before anything reaches `asyncio.to_thread`: the default executor's work
    # is accounted per callable, so a stall's CPU burner is named by what it ran
    # rather than as one of thirty-odd interchangeable threads (executor_accounting).
    asyncio.get_running_loop().set_default_executor(
        AccountedThreadPoolExecutor(thread_name_prefix="mux-default", shared=True)
    )
    # Its own thread, so it can say a pool has stopped serving the work behind it
    # while the loop and every worker are busy - the one state nothing else reports.
    saturation_monitor = SaturationMonitor()
    saturation_monitor.start()
    try:
        await _serve(
            config,
            desktop_control_token=desktop_control_token,
            relaunch_command=relaunch_command,
            browser=browser,
        )
    finally:
        saturation_monitor.stop()


async def _serve(
    config: Config,
    *,
    desktop_control_token: str | None,
    relaunch_command: list[str] | None,
    browser: bool,
) -> None:
    hosts = await listener_hosts(config.host, config.tailnet_enabled, config.wsl_bridge_enabled)
    if config.tailnet_enabled and len(hosts) == 1:
        logging.getLogger(__name__).warning(
            "Tailscale listener requested but no active Tailscale IPv4 address was "
            "detected; continuing on localhost"
        )
    shutdown_event = asyncio.Event()
    app = create_app(
        config,
        desktop_control_token=desktop_control_token,
        desktop_shutdown_event=shutdown_event,
        relaunch_command=relaunch_command,
    )
    # The access format carries the correlation id, so a request line in
    # `access.log` joins the lines it caused in `daemon.log`.
    runner = web.AppRunner(app, access_log_format=ACCESS_LOG_FORMAT)
    await runner.setup()
    sites: list[web.TCPSite] = []
    log = logging.getLogger(__name__)
    # Re-binds a listener asyncio closed after a failed accept, which on Windows
    # is what a client timing out against a blocked loop produces. Without it
    # the daemon stays alive and unreachable on loopback (`listener_guard.py`).
    guard = ListenerGuard(
        make_site=lambda host, port: web.TCPSite(runner, host=host, port=port),
        ledger=ledger_writer(config.data_dir),
    )
    app[keys.LISTENER_GUARD] = guard
    guard_task: asyncio.Task[None] | None = None
    try:
        for index, host in enumerate(hosts):
            site = web.TCPSite(runner, host=host, port=config.port)
            try:
                await site.start()
            except OSError as exc:
                if index == 0:
                    # The loopback listener is the daemon. Nothing works without
                    # it, but the message should say why rather than traceback.
                    raise SystemExit(
                        f"cannot bind {host}:{config.port} ({exc}); "
                        "another daemon may already be running on this port"
                    ) from exc
                # A tailnet or WSL-adapter address reported before its interface
                # was actually plumbed (the ordinary login-autostart race) used to
                # kill the whole daemon instead of degrading the way the
                # no-address-detected path already does.
                log.warning(
                    "could not bind the secondary listener on %s:%s (%s); continuing on localhost",
                    host,
                    config.port,
                    exc,
                )
                continue
            sites.append(site)
            guard.watch(host, config.port, site)
            rendered_host = f"[{host}]" if ":" in host else host
            log.info("listening on http://%s:%s", rendered_host, config.port)
        guard_task = asyncio.create_task(guard.run(shutdown_event), name="listener-guard")
        _announce(config, browser=browser)
        if config.tailnet_enabled:
            asyncio.create_task(
                _auto_enable_mobile_voice(
                    app, config.port, config.active_terminal_gateway_port()
                )
            )
        await shutdown_event.wait()
    finally:
        if guard_task is not None:
            guard_task.cancel()
            await asyncio.gather(guard_task, return_exceptions=True)
        await runner.cleanup()


def _announce(config: Config, *, browser: bool) -> None:
    """Print the banner, and open the UI when somebody is watching this process.

    Replaces the bare `======== Running on ... ========` line that aiohttp's own
    output shape had been standing in for. That line went to stdout on every
    start including the ones with no stdout, so it is now a log record and the
    banner is the thing a person reads (`daemon_start.startup_banner`).

    A GUI launcher gives this process `sys.stdout is None`, so `isatty` is asked
    of the stream only when there is one - and `None` is correctly not a
    terminal, which is the same answer the tray's own daemon child needs.
    """
    from .daemon_start import open_browser, should_open_browser, startup_banner

    url = f"http://127.0.0.1:{config.port}"
    stream = sys.stdout
    interactive = bool(stream is not None and getattr(stream, "isatty", lambda: False)())
    opened = (
        open_browser(url)
        if should_open_browser(requested=browser, stdout_isatty=interactive, environ=os.environ)
        else False
    )
    if interactive:
        print(
            startup_banner(url, windows=IS_WINDOWS, opened_browser=opened),
            flush=True,
        )
    logging.getLogger(__name__).info("swe-mux is serving %s", url)


async def _auto_enable_mobile_voice(
    app: web.Application, port: int, gateway_port: int | None = None
) -> None:
    """Bring up the private HTTPS mobile-voice proxy in the background.

    Tailscale Serve on 443 gives phones a secure-context origin for microphone
    capture while the direct 100.x HTTP listener stays as a fallback. This is
    best-effort: the daemon still runs if Tailscale is absent or HTTPS is not
    yet approved for the tailnet, and Settings exposes the same one-tap setup.

    Once the root route is this daemon's, the terminal gateway's `/gateway` mount
    beside it is made to match ``gateway_port`` (None removes it), because a page
    on the HTTPS address can reach the gateway no other way.

    Waits for the runtime first. The listeners now bind before the runtime is
    built, and Serve reclamation decides whether an existing route is abandoned
    by asking whether a swe-mux daemon answers health on the port behind it - a
    question this daemon would answer "no" about *itself* for the whole of its
    own startup.
    """
    log = logging.getLogger(__name__)
    try:
        await wait_runtime_ready(app)
    except Exception:  # noqa: BLE001 - a failed build already stops the daemon
        return
    try:
        result = await enable_mobile_voice_serve(port)
    except Exception:  # noqa: BLE001 - startup helper must never crash the daemon
        log.exception("mobile-voice HTTPS auto-setup raised")
        return
    status = result.get("status")
    if status == "ready":
        log.info("mobile-voice HTTPS ready at %s", result.get("url"))
        await _reconcile_gateway_mount(port, gateway_port)
    elif status == "authorization_required":
        log.warning(
            "mobile-voice HTTPS needs a one-time Tailscale approval; enable it from "
            "Settings > Voice. %s",
            result.get("authorization_url") or "",
        )
    else:
        log.info("mobile-voice HTTPS not configured: %s", result.get("diagnostic"))


async def _reconcile_gateway_mount(port: int, gateway_port: int | None) -> None:
    log = logging.getLogger(__name__)
    try:
        mount = await reconcile_gateway_serve(port, gateway_port)
    except Exception:  # noqa: BLE001 - startup helper must never crash the daemon
        log.exception("terminal gateway Serve mount reconcile raised")
        return
    level = logging.WARNING if mount.get("status") == "error" else logging.INFO
    log.log(
        level,
        "terminal gateway Serve mount %s: %s",
        mount.get("status"),
        mount.get("diagnostic"),
    )


def relaunch_command_for(config: Config, args: argparse.Namespace) -> list[str]:
    """The exact command a self-restarting daemon uses to start its successor."""
    from .desktop import daemon_command

    command = daemon_command(config.config_path or config.data_dir / "config.toml")
    if args.dev:
        command.append("--dev")
    if args.local_only:
        command.append("--local-only")
    command.append("--relaunch-wait")
    return command


def wait_for_port_free(host: str, port: int, timeout_seconds: float = 90.0) -> None:
    """Successor start gate: the predecessor still holds the listener while it
    unwinds; binding would fail, so wait for the port to actually free up."""
    import socket

    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                pass
        except OSError:
            return
        time.sleep(0.25)
    logging.getLogger(__name__).warning(
        "predecessor daemon still holds port %d after %.0fs; attempting startup anyway",
        port,
        timeout_seconds,
    )


def _warn_if_inside_job(config: Config) -> None:
    """Loud breadcrumb for the poisoned-launch state while the daemon is healthy.

    A daemon inside a Job object was almost certainly (re)launched from a shell
    inside a session; it will be silently terminated when that session's
    kill-on-close Job goes down. Breakaway spawns prevent this for the standard
    relaunch paths, so hitting it means an old Job (pre-BREAKAWAY_OK) or an
    unusual launch route.
    """
    if not process_in_job():
        return
    message = (
        "daemon is running inside a Windows Job object (launched from within a "
        "session?); it may be terminated when that Job closes. Relaunch it from "
        "the desktop app or a terminal outside swe-mux."
    )
    logging.getLogger(__name__).warning(message)
    ledger(config.data_dir, f"daemon pid {os.getpid()}: {message}")


def _shed_inherited_session_identity() -> None:
    """Drop a session identity this daemon inherited from whatever launched it.

    The daemon is never a session, but the designed redeploy flow launches it from
    inside one, and it used to keep that session's `MUX_SESSION_ID`, hook URL and
    hook secret for life and hand them to every process it started outside a
    session. Removed before anything is spawned, so no child inherits it; the
    sessions themselves get their own identity at spawn regardless.
    """
    inherited = os.environ.get("MUX_SESSION_ID") or None
    removed = shed_inherited_session_identity(os.environ)
    if removed:
        logging.getLogger(__name__).info(
            "daemon shed an inherited session identity inherited_session_id=%s keys=%s",
            inherited or "-",
            ",".join(sorted(removed)),
        )


def _normalize_inherited_search_path() -> None:
    """Drop duplicate PATH entries this daemon inherited from whatever launched it.

    A redeploy run from inside a session hands the successor that session's PATH:
    the old daemon's plus one more copy of the session shell's own layer, so it grew
    by about a dozen entries per in-session redeploy until cmd.exe's 8191-character
    limit made `node` and every `.cmd` shim unresolvable (`search_path`). Duplicates
    only, first occurrence kept, so no lookup this process or a child makes can
    change; the bundle's own `_internal` entries stay here and are removed for
    sessions instead. Before anything is spawned, so every child starts bounded.
    """
    report = normalize_environment_in_place(os.environ)
    logger = logging.getLogger(__name__)
    if report is None:
        logger.info("daemon search path absent; nothing to normalize")
        return
    logger.info(
        "daemon search path normalized entries=%d->%d chars=%d->%d duplicates=%d",
        report.entries_before,
        report.entries_after,
        report.chars_before,
        report.chars_after,
        report.duplicates_removed,
    )
    if report.exceeds_cmd_limit:
        logger.warning(
            "daemon search path is %d characters after removing duplicates, over "
            "cmd.exe's %d-character limit; commands run through cmd will not resolve "
            "in sessions - shorten the system or user PATH",
            report.chars_after,
            CMD_PATH_LIMIT,
        )


def _print_path_hint(config: Config) -> None:
    """Tell a first-time user where their commands are, when they are unreachable.

    This is the one moment the confused user is definitely present: they got the
    daemon started somehow - most likely with `python -m swe_mux`, because
    nothing else worked - and they are watching this terminal. Anywhere else the
    advice arrives too early (during `pip install`, whose output we cannot hook)
    or too late.

    Three properties it has to keep. It is **silent when nothing is wrong**, so
    it costs a healthy install nothing and never trains anyone to skip it. It
    prints **once per start**, which a daemon process gets for free. And it is
    **concrete**: the directory, the exact command for this installer, and the
    fallback that works with no PATH at all - never "add swe-mux to your PATH".

    Also logged, at WARNING, because the terminal it prints to is gone by the
    time anyone investigates and `daemon.log` is not.
    """
    from .install_location import detect_install_location, path_hint_lines

    try:
        location = detect_install_location()
        lines = path_hint_lines(location)
    except OSError as exc:
        # A diagnostic must never be the reason a daemon does not start.
        logging.getLogger(__name__).debug("install-location probe failed: %s", exc)
        return
    if not lines:
        return
    print("\n".join(["", *lines, ""]), flush=True)
    logging.getLogger(__name__).warning(
        "swe-mux commands are installed in %s but not reachable from PATH; fix with: %s",
        location.bin_dir,
        location.path_fix_lines()[0],
        extra={
            "install_kind": location.kind,
            "scripts_dir": str(location.bin_dir),
            "unreachable": ",".join(command.name for command in location.unreachable),
        },
    )
    ledger(
        config.data_dir,
        f"daemon pid {os.getpid()}: swe-mux commands at {location.bin_dir} are not on PATH "
        f"({location.kind} install)",
    )


def main(argv: Sequence[str] | None = None) -> None:
    argument_parser = parser()
    args = argument_parser.parse_args(argv)
    if args.where:
        # Answered before the config is touched, and before logging is set up:
        # this is the command for someone whose install answers nothing else, so
        # every step it does not need is a step that can deny them the answer.
        from .install_location import (
            detect_install_location,
            installed_version,
            render_where,
        )

        print(render_where(detect_install_location(), version=installed_version()))
        return
    config = resolve_daemon_config(argument_parser, args)
    setup_daemon_logging(config.data_dir, level="DEBUG" if args.dev else config.log_level)
    if args.shutdown:
        from .supervisor_client import _discovery_pid, _pid_running, kill_server

        pid = _discovery_pid(config.data_dir)
        stopped = asyncio.run(kill_server(config))
        if stopped:
            print("PTY supervisor stopped; all supervised sessions were reaped.")
        elif pid > 0 and _pid_running(pid):
            # "Unreachable" and "absent" are different answers, and reporting the
            # first as the second sends the next investigation the wrong way.
            print(
                f"A PTY supervisor (pid {pid}) is running but could not be reached "
                "or terminated; check supervisor.log."
            )
        else:
            print("No PTY supervisor is running for this config.")
        return
    enable_crash_tracebacks(config.data_dir)
    # Before the event loop starts. Every `asyncio.sleep` here, and therefore every
    # round trip between a keystroke and its echo, is quantized to the Windows timer
    # tick without this: a 0.5 ms sleep measured 15.6 ms. See `timer_resolution`.
    raise_timer_resolution()
    # After the period is raised, because the GIL's wait is a timed wait it governs.
    apply_gil_switch_interval(config.gil_switch_interval_ms)
    _warn_if_inside_job(config)
    _shed_inherited_session_identity()
    _normalize_inherited_search_path()
    _print_path_hint(config)
    if args.relaunch_wait:
        wait_for_port_free(config.host, config.port)
        # The predecessor's *drain*, which happens after the port frees, is
        # waited for by the `predecessor-drain` startup phase on every start
        # (`server.wait_for_predecessor_drain`) - not only here, because the
        # tray's restart path spawns without this flag and used to open the
        # stores against a predecessor still writing.
    token = os.environ.get("SWE_MUX_DESKTOP_CONTROL_TOKEN") or None
    try:
        asyncio.run(
            serve(
                config,
                desktop_control_token=token,
                relaunch_command=relaunch_command_for(config, args),
                # A relaunch successor is nobody's foreground even when it
                # inherits one, and it is replacing a daemon whose UI is already
                # open somewhere. Asked here rather than inside `_announce`,
                # which should stay a question about *this* process only.
                browser=not args.no_browser and not args.relaunch_wait,
            ),
            # On Windows a proactor loop whose listeners survive a client that
            # vanished mid-accept (`proactor_accept.py`); elsewhere the default.
            loop_factory=resilient_event_loop,
        )
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
