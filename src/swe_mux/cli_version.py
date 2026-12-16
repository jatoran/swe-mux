"""One `<cli> --version` probe, for every caller that needs one.

There were two, and they disagreed about everything that matters: a 6s timeout
against 2s, a 5-minute cache against an hour, `which_real` resolution against none
at all, and a returncode the harness registry ignored while the environment
inventory required it to be zero. Two probes of the same binary also meant two
subprocesses and two answers that could differ within the same request.

What is unified here is the *mechanism*: resolution, the subprocess, and the cache.
What deliberately stays with each caller is the **presentation**, because the two
consume different things from the same bytes - the harness registry wants the
version token (`1.2.3`) so it can be compared against a tested bound, and the agent
environment wants the CLI's own line (`claude 1.2.3 (Claude Code)`) because it is
shown to a person and used as part of an MCP catalog's cache key. Collapsing those
would have changed a displayed string and a cache key for no gain.

Resolution goes through `which_real_cli`, as a launch does, and never
`shutil.which`: the daemon prepends `~/.mux/bin` to PATH and writes a shim for every
harness, so a plain `which` finds a shim on a machine with no CLI installed - and
probing the shim would invoke the shim, which invokes the agent launcher.
"""

from __future__ import annotations

import logging
import re
import subprocess
import threading
import time
from dataclasses import dataclass

from .subprocess_flags import background_creation_flags

log = logging.getLogger(__name__)

#: The generous of the two former timeouts. Both call sites run off the event loop
#: (`asyncio.to_thread`), so the cost of waiting is one thread, while the cost of
#: giving up early is a cached `None` that reads as "no CLI installed" - and a cold
#: `claude --version` behind Defender has been measured past two seconds.
PROBE_TIMEOUT_SECONDS = 6.0
#: The shorter of the two former TTLs. A five-minute-stale catalog fingerprint is
#: harmless; a registry that keeps reporting the version a user just upgraded away
#: from is the thing an operator notices.
CACHE_TTL_SECONDS = 300.0
#: A CLI banner, not a document. Anything past this is not a version string.
MAX_OUTPUT_CHARS = 4096

#: A version as a CLI prints one: dotted numbers, optionally after a `v`, standing alone
#: rather than inside a word or a path segment - `codex-cli 0.178.0`, `omp/18.1.16` and
#: `2.1.349 (Claude Code)` qualify, `testpypi-0.4.5\home` in a warning does not.
_VERSION_TOKEN = re.compile(r"(?<![\w.])v?(\d+(?:\.\d+)+)(?![\w./\\])")
#: The undotted fallback, for a CLI that prints a bare build number and nothing else.
_ANY_NUMBER = re.compile(r"\d+(?:\.\d+)*")
#: A line a CLI writes about its surroundings rather than about itself. Codex prints one
#: before its version when `CODEX_HOME` names a folder that does not exist.
_DIAGNOSTIC_LINE = re.compile(r"\s*\[?(?:warn(?:ing)?|err(?:or)?|note|notice|deprecat\w*)\b", re.I)

_lock = threading.Lock()
_cache: dict[str, tuple[float, CliVersion]] = {}


@dataclass(frozen=True, slots=True)
class CliVersion:
    """What `<cli> --version` said, with no judgement about what it means."""

    #: The resolved executable the probe actually ran, never the name asked for.
    executable: str
    #: `None` when the probe could not run it at all (spawn failure or timeout).
    exit_code: int | None
    #: stdout and stderr merged and stripped. Merged because CLIs disagree about
    #: which one a version belongs on, and the caller only ever wants the first
    #: thing that looks like a version.
    output: str

    @property
    def first_line(self) -> str:
        return self.output.splitlines()[0].strip() if self.output else ""

    def _lines(self) -> list[str]:
        """Every non-empty line, the CLI's own ahead of its warnings and errors."""
        lines = [line.strip() for line in self.output.splitlines() if line.strip()]
        return [line for line in lines if not _DIAGNOSTIC_LINE.match(line)] + [
            line for line in lines if _DIAGNOSTIC_LINE.match(line)
        ]

    def _version(self) -> tuple[str, str] | None:
        for pattern, group in ((_VERSION_TOKEN, 1), (_ANY_NUMBER, 0)):
            for line in self._lines():
                match = pattern.search(line)
                if match:
                    return match.group(group), line
        return None

    @property
    def token(self) -> str | None:
        """The `1.2.3` the CLI printed about itself, if there is one.

        Not simply the first number in the output: a warning printed ahead of the version
        can carry one of its own, and a path such as `testpypi-0.4.5\\home` was once
        reported as Codex's version.
        """
        found = self._version()
        return found[0] if found else None

    @property
    def version_line(self) -> str:
        """The line the version is on, or the CLI's first line of its own when none is."""
        found = self._version()
        if found:
            return found[1]
        lines = self._lines()
        return lines[0] if lines else ""


def clear_cache() -> None:
    """Drop every cached probe. For tests, and for a deliberate re-probe."""
    with _lock:
        _cache.clear()


def probe(executable: str, *, refresh: bool = False) -> CliVersion | None:
    """Run `<executable> --version` at most once per TTL. Never raises.

    Returns `None` when the name does not resolve to a real, launchable CLI - which
    is a different answer from "it ran and said nothing", and the two must not be
    collapsed: the first means no such CLI is installed here.
    """
    from .shim_paths import which_real_cli

    candidate = executable.strip()
    if not candidate:
        return None
    resolved = which_real_cli(candidate)
    if not resolved:
        return None
    now = time.monotonic()
    if not refresh:
        with _lock:
            cached = _cache.get(resolved)
        if cached is not None and now - cached[0] < CACHE_TTL_SECONDS:
            return cached[1]
    result = _run(resolved)
    with _lock:
        _cache[resolved] = (now, result)
    return result


def _run(resolved: str) -> CliVersion:
    try:
        completed = subprocess.run(  # noqa: S603 - resolved real executable, fixed arg
            [resolved, "--version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            # Explicit rather than the locale default: a CLI that prints a byte
            # cp1252 cannot decode would otherwise raise `UnicodeDecodeError`, which
            # is a `ValueError` and escapes the handler below.
            encoding="utf-8",
            errors="replace",
            timeout=PROBE_TIMEOUT_SECONDS,
            check=False,
            creationflags=background_creation_flags(),
        )
    except subprocess.TimeoutExpired:
        log.warning("cli_version_probe_timed_out executable=%s", resolved)
        return CliVersion(resolved, None, "")
    except (OSError, subprocess.SubprocessError) as exc:
        log.debug(
            "cli_version_probe_failed executable=%s error_type=%s", resolved, type(exc).__name__
        )
        return CliVersion(resolved, None, "")
    output = (completed.stdout or "")[:MAX_OUTPUT_CHARS].strip()
    return CliVersion(resolved, completed.returncode, output)
