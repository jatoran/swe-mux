"""PATH normalization: a daemon relaunched from a session must not hand down a longer PATH.

The failure this guards: every in-session redeploy gave the successor daemon the
session's PATH, which was the old daemon's plus one more copy of the session shell's
own layer, plus the frozen loader's `pywin32_system32`. Measured 2026-12-19 after ~27
redeploys: 205 entries, 8218 characters, past cmd.exe's 8191 limit, where `node` and
every `.cmd` shim stop resolving. Most tests here pass `windows=` explicitly so the
Windows rules are exercised on every CI leg, not only on the host that has them.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest

import swe_mux.__main__ as daemon_main
from swe_mux import spawn_contract
from swe_mux.search_path import (
    CMD_PATH_LIMIT,
    entry_identity,
    normalize_environment_in_place,
    normalize_search_path,
    search_path_keys,
    split_search_path,
    with_normalized_search_path,
)

# ---- the Windows rules ------------------------------------------------------


def test_windows_duplicates_collapse_to_the_first_spelling_in_order() -> None:
    value = ";".join(
        [
            r"C:\Users\JATORA\bin",
            r"C:\Windows\system32",
            r"C:\Users\Jatora\bin\ ",
            r"c:/users/jatora/bin",
            "C:\\Windows\\System32\\",
            r"C:\Program Files\nodejs",
        ]
    )
    report = normalize_search_path(value, windows=True)
    assert report.value == r"C:\Users\JATORA\bin;C:\Windows\system32;C:\Program Files\nodejs"
    assert report.entries_before == 6
    assert report.entries_after == 3
    assert report.duplicates_removed == 3
    assert report.changed


def test_windows_empty_entries_are_dropped() -> None:
    assert normalize_search_path(r"C:\a;;C:\b;", windows=True).value == r"C:\a;C:\b"


def test_windows_quoted_entry_holding_the_separator_survives_whole() -> None:
    """A naive split would cut `"C:\\x;y"` in two, and neither half names a directory."""
    value = r'C:\a;"C:\x;y";C:\a'
    assert split_search_path(value, windows=True) == [r"C:\a", r'"C:\x;y"', r"C:\a"]
    assert normalize_search_path(value, windows=True).value == r'C:\a;"C:\x;y"'
    assert entry_identity(r'"C:\X;Y"', windows=True) == entry_identity(r"C:\x;y", windows=True)


def test_an_already_clean_path_is_returned_unchanged() -> None:
    value = r"C:\Windows\system32;C:\Windows;C:\Program Files\nodejs"
    report = normalize_search_path(value, windows=True)
    assert report.value == value
    assert not report.changed
    assert report.duplicates_removed == 0


def test_normalization_is_idempotent() -> None:
    value = r"C:\a;C:\B;c:\a\;C:\b;C:\c"
    once = normalize_search_path(value, windows=True).value
    assert normalize_search_path(once, windows=True).value == once


# ---- the POSIX rules --------------------------------------------------------


def test_posix_is_case_sensitive_and_keeps_one_current_directory_entry() -> None:
    """`Path`-style case folding would merge distinct directories on POSIX.

    And the empty entry means the current directory there, exactly as `.` does, so the
    first of them is kept rather than discarded.
    """
    report = normalize_search_path("/usr/bin:/usr/bin/:/USR/BIN::.:/bin", windows=False)
    assert report.value == "/usr/bin:/USR/BIN::/bin"
    assert report.duplicates_removed == 2


# ---- the bundle's own entries -----------------------------------------------


def test_only_the_bundles_internal_tree_is_excluded() -> None:
    """`_internal` goes; the bundle root may be on PATH for the console client and stays."""
    internal = r"D:\app\swe-mux\_internal"
    value = ";".join(
        [
            internal + r"\pywin32_system32",
            r"D:\app\swe-mux",
            r"D:\app\swe-mux\_internal2\bin",
            internal + r"\webview\lib\runtimes\win-x64\native",
            r"C:\Windows",
        ]
    )
    report = normalize_search_path(value, exclude_under=(internal,), windows=True)
    assert report.value == r"D:\app\swe-mux;D:\app\swe-mux\_internal2\bin;C:\Windows"
    assert len(report.excluded) == 2


# ---- the cmd.exe limit ------------------------------------------------------


def test_the_cmd_limit_is_reported_only_on_windows() -> None:
    long_value = ";".join(rf"C:\tools\t{index:05d}" for index in range(CMD_PATH_LIMIT // 10))
    assert len(long_value) > CMD_PATH_LIMIT
    assert normalize_search_path(long_value, windows=True).exceeds_cmd_limit
    posix_value = long_value.replace(";", ":").replace("\\", "/").replace("C:", "")
    assert not normalize_search_path(posix_value, windows=False).exceeds_cmd_limit
    assert not normalize_search_path(r"C:\a;C:\b", windows=True).exceeds_cmd_limit


# ---- environment mappings ---------------------------------------------------


def test_every_windows_spelling_of_the_variable_is_normalized() -> None:
    environment = {"PATH": r"C:\a;C:\a", "Path": r"C:\b;C:\B", "OTHER": r"C:\a;C:\a"}
    assert sorted(search_path_keys(environment, windows=True)) == ["PATH", "Path"]
    result, report = with_normalized_search_path(environment, windows=True)
    assert result == {"PATH": r"C:\a", "Path": r"C:\b", "OTHER": r"C:\a;C:\a"}
    assert report is not None
    # The input is not mutated: a caller's layer stays as it handed it over.
    assert environment["PATH"] == r"C:\a;C:\a"


def test_posix_treats_a_differently_cased_variable_as_a_different_variable() -> None:
    environment = {"PATH": "/a:/a", "Path": "/b:/b"}
    assert search_path_keys(environment, windows=False) == ["PATH"]
    result, _report = with_normalized_search_path(environment, windows=False)
    assert result == {"PATH": "/a", "Path": "/b:/b"}


def test_a_layer_without_a_path_reports_nothing_and_adds_none() -> None:
    result, report = with_normalized_search_path({"TERM": "xterm"}, windows=True)
    assert result == {"TERM": "xterm"}
    assert report is None
    environment: dict[str, str] = {"TERM": "xterm"}
    assert normalize_environment_in_place(environment, windows=True) is None
    assert environment == {"TERM": "xterm"}


# ---- the redeploy loop that grew it -----------------------------------------

REGISTRY = [
    r"C:\Windows\system32",
    r"C:\Windows",
    r"C:\Program Files\nodejs",
    r"C:\Program Files\Git\cmd",
    r"C:\Users\u\AppData\Roaming\npm",
]
MEIPASS = r"D:\app\swe-mux\_internal"
LOADER_DLL_DIR = MEIPASS + r"\pywin32_system32"
SHIM_DIR = r"C:\Users\u\.mux\bin"
# What a session's shell stacks on top of what it was given before running the
# redeploy: Git Bash's login prepends these whether or not they are present, and
# `uv run` prepends its venv.
SESSION_LAYER = [
    r"D:\src\swe-mux\.venv\Scripts",
    r"C:\Users\u\.claude\bin",
    r"C:\Program Files\Git\mingw64\bin",
    r"C:\Program Files\Git\usr\bin",
    r"C:\Users\u\bin",
]


def _redeploy_from_a_session(inherited: str, *, normalize: bool) -> tuple[str, str]:
    """One in-session redeploy: (the new daemon's PATH, the PATH it hands the next one)."""
    # The frozen loader prepends its DLL directory in every process it starts.
    daemon = {"PATH": LOADER_DLL_DIR + ";" + inherited}
    if normalize:
        normalize_environment_in_place(daemon, windows=True)
    session = {"PATH": SHIM_DIR + ";" + daemon["PATH"]}
    if normalize:
        session, _report = with_normalized_search_path(
            session, exclude_under=(MEIPASS,), windows=True
        )
    return daemon["PATH"], ";".join([*SESSION_LAYER, session["PATH"]])


def _thirty_redeploys(*, normalize: bool) -> list[str]:
    inherited = ";".join(REGISTRY)
    daemons: list[str] = []
    for _ in range(30):
        daemon, inherited = _redeploy_from_a_session(inherited, normalize=normalize)
        daemons.append(daemon)
    return daemons


def test_repeated_in_session_redeploys_reach_a_fixed_point() -> None:
    daemons = _thirty_redeploys(normalize=True)
    # Bounded: after the first session layer arrives, nothing more is ever added.
    assert len({len(path) for path in daemons[1:]}) == 1
    final = split_search_path(daemons[-1], windows=True)
    identities = [entry_identity(entry, windows=True) for entry in final]
    assert len(identities) == len(set(identities))
    for entry in REGISTRY:
        assert identities.count(entry_identity(entry, windows=True)) == 1
    # The daemon keeps exactly one copy of its own loader directory.
    assert identities.count(entry_identity(LOADER_DLL_DIR, windows=True)) == 1


def test_the_simulation_does_reproduce_the_growth_without_normalization() -> None:
    """Self-check: the loop above must be able to fail, or its fixed point proves nothing."""
    daemons = _thirty_redeploys(normalize=False)
    # Every redeploy adds at least the session's whole layer again: unbounded, linear.
    layer = len(";".join(SESSION_LAYER))
    for earlier, later in zip(daemons, daemons[1:], strict=False):
        assert len(later) - len(earlier) >= layer


# ---- the two call sites -----------------------------------------------------


def test_a_session_base_drops_duplicates_and_the_bundles_internals(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    internal = tmp_path / "bundle" / "_internal"
    tool = str(tmp_path / "tools")
    other = str(tmp_path / "other")
    monkeypatch.setattr(spawn_contract, "own_bundle_internals", lambda: (str(internal),))
    environment = {
        "PATH": os.pathsep.join([str(internal / "pywin32_system32"), tool, other, tool]),
        "CLAUDECODE": "1",
    }
    for backend in ("shell", "claude"):
        base = spawn_contract.base_session_env(environment, backend)
        assert base["PATH"] == os.pathsep.join([tool, other])
        assert "CLAUDECODE" not in base


def test_the_daemon_drops_inherited_duplicates_and_logs_it(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    first, second = str(tmp_path / "a"), str(tmp_path / "b")
    # A stand-in, not the real environment: this run was itself launched from a
    # session, and rewriting the real one would outlive the test.
    environment = {"PATH": os.pathsep.join([first, second, first, second]), "OTHER": "x"}
    monkeypatch.setattr(daemon_main.os, "environ", environment)

    with caplog.at_level(logging.INFO, logger=daemon_main.__name__):
        daemon_main._normalize_inherited_search_path()

    assert environment == {"PATH": os.pathsep.join([first, second]), "OTHER": "x"}
    assert "daemon search path normalized entries=4->2" in caplog.text
    assert "duplicates=2" in caplog.text


@pytest.mark.skipif(os.name != "nt", reason="cmd.exe's PATH limit exists only on Windows")
def test_the_daemon_warns_when_path_is_still_past_the_cmd_limit(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    long_value = ";".join(rf"C:\tools\t{index:05d}" for index in range(CMD_PATH_LIMIT // 10))
    environment = {"PATH": long_value}
    monkeypatch.setattr(daemon_main.os, "environ", environment)

    with caplog.at_level(logging.INFO, logger=daemon_main.__name__):
        daemon_main._normalize_inherited_search_path()

    assert "over cmd.exe's 8191-character limit" in caplog.text
