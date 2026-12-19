"""Keep the executable search PATH a daemon hands down from growing without bound.

The designed redeploy flow launches a new daemon from inside a session, so the
successor inherits that session's environment - which is the old daemon's PATH plus
everything the session's own shell stacked on top of it: Git Bash's login prepends
`usr/bin`, `mingw64/bin` and `~/bin` whether or not they are already present, `uv run`
prepends a `.venv/Scripts`, and the frozen app's PyInstaller loader prepends its own
`_internal/pywin32_system32` at every process start. Each in-session redeploy added
one more copy of that whole layer. Measured 2026-12-19 after about 27 of them: 205
entries and 8218 characters, 140 of them duplicates.

Length is a correctness problem, not hygiene: cmd.exe ignores a PATH longer than
8191 characters outright, so `where`, `node` and every npm `.cmd` shim stop resolving
in that session (measured: a 7977-character PATH resolved `node`, an 8218-character
one could not find `where.exe` in System32).

Two rules, both semantics-preserving:

- Duplicates are dropped, keeping the first occurrence. Executable lookup takes the
  first match, so a later copy of a directory can never be the one a lookup lands in,
  and removing it changes nothing a child can observe except the length.
- For a session's environment only, entries inside this frozen bundle's own
  `_internal` directory (`sys._MEIPASS`) are dropped too. The loader puts them there
  for its own DLL loading; a session has no use for them, and they are the one layer
  that would otherwise re-enter on every redeploy. The daemon keeps them in its own
  environment, because its in-process DLL loading is the loader's business.

Comparison follows the host's own rules: case-insensitive with either slash on
Windows, exact on POSIX. Original spellings are preserved, so the result is the input
with entries removed and never with entries rewritten or reordered.
"""

from __future__ import annotations

import ntpath
import posixpath
import sys
from collections.abc import Iterable, Mapping, MutableMapping
from dataclasses import dataclass

from .host_platform import IS_WINDOWS

#: cmd.exe stops reading PATH entirely beyond this many characters, so a longer one
#: leaves every command resolved through cmd unfindable - including System32's.
CMD_PATH_LIMIT = 8191

PATH_VARIABLE = "PATH"


@dataclass(frozen=True)
class SearchPathNormalization:
    """What normalizing one PATH value did, for the log line that reports it."""

    value: str
    chars_before: int
    entries_before: int
    entries_after: int
    duplicates_removed: int
    excluded: tuple[str, ...]
    windows: bool

    @property
    def changed(self) -> bool:
        return self.entries_after != self.entries_before

    @property
    def chars_after(self) -> int:
        return len(self.value)

    @property
    def exceeds_cmd_limit(self) -> bool:
        """Whether cmd.exe would ignore this PATH; never true off Windows."""
        return self.windows and len(self.value) > CMD_PATH_LIMIT


def split_search_path(value: str, *, windows: bool = IS_WINDOWS) -> list[str]:
    """PATH's entries in order, empty ones included.

    Windows allows an entry to be quoted so it can contain the separator itself
    (`"C:\\a;b"`), so the split there respects quotes; a naive split would cut such
    an entry in two and the halves would no longer name anything.
    """
    if not windows:
        return value.split(":")
    entries: list[str] = []
    current: list[str] = []
    quoted = False
    for char in value:
        if char == '"':
            quoted = not quoted
            current.append(char)
        elif char == ";" and not quoted:
            entries.append("".join(current))
            current = []
        else:
            current.append(char)
    entries.append("".join(current))
    return entries


def entry_identity(entry: str, *, windows: bool = IS_WINDOWS) -> str:
    """The key under which two PATH entries name the same directory.

    Windows: quotes and surrounding whitespace dropped, slashes and `..` normalized,
    case folded; an empty entry has the empty key and is never kept. POSIX: exact
    after `normpath`, with the empty entry meaning the current directory just as `.`
    does - which is why it is keyed rather than discarded there.
    """
    if windows:
        text = entry.strip().replace('"', "")
        if not text:
            return ""
        return ntpath.normcase(ntpath.normpath(text))
    return posixpath.normpath(entry) if entry else "."


def _inside(identity: str, root: str, *, windows: bool) -> bool:
    if not root:
        return False
    separator = "\\" if windows else "/"
    return identity == root or identity.startswith(root.rstrip(separator) + separator)


def normalize_search_path(
    value: str,
    *,
    exclude_under: Iterable[str] = (),
    windows: bool = IS_WINDOWS,
) -> SearchPathNormalization:
    """``value`` with duplicates (first occurrence wins) and excluded trees removed."""
    roots = [entry_identity(root, windows=windows) for root in exclude_under]
    roots = [root for root in roots if root]
    separator = ";" if windows else ":"
    raw = split_search_path(value, windows=windows) if value else []
    seen: set[str] = set()
    kept: list[str] = []
    excluded: list[str] = []
    duplicates = 0
    for entry in raw:
        identity = entry_identity(entry, windows=windows)
        if not identity:
            continue
        if any(_inside(identity, root, windows=windows) for root in roots):
            excluded.append(entry)
            continue
        if identity in seen:
            duplicates += 1
            continue
        seen.add(identity)
        kept.append(entry)
    return SearchPathNormalization(
        value=separator.join(kept),
        chars_before=len(value),
        entries_before=len(raw),
        entries_after=len(kept),
        duplicates_removed=duplicates,
        excluded=tuple(excluded),
        windows=windows,
    )


def search_path_keys(environment: Mapping[str, str], *, windows: bool = IS_WINDOWS) -> list[str]:
    """Every key in ``environment`` that is the search path on this host.

    One on POSIX, where `Path` and `PATH` are different variables. On Windows the
    name is case-insensitive and a hand-built mapping can hold more than one
    spelling, so all of them are returned.
    """
    if not windows:
        return [PATH_VARIABLE] if PATH_VARIABLE in environment else []
    return [key for key in environment if key.upper() == PATH_VARIABLE]


def with_normalized_search_path(
    environment: Mapping[str, str],
    *,
    exclude_under: Iterable[str] = (),
    windows: bool = IS_WINDOWS,
) -> tuple[dict[str, str], SearchPathNormalization | None]:
    """A copy of ``environment`` with its PATH normalized, and what that did.

    The report is ``None`` when the mapping carries no PATH at all, which is a
    layer that leaves the variable to a lower one rather than one that empties it.
    """
    roots = tuple(exclude_under)
    result = dict(environment)
    report: SearchPathNormalization | None = None
    for key in search_path_keys(result, windows=windows):
        report = normalize_search_path(result[key], exclude_under=roots, windows=windows)
        result[key] = report.value
    return result, report


def normalize_environment_in_place(
    environment: MutableMapping[str, str],
    *,
    exclude_under: Iterable[str] = (),
    windows: bool = IS_WINDOWS,
) -> SearchPathNormalization | None:
    """Normalize ``environment``'s PATH in place - for the daemon's own `os.environ`."""
    roots = tuple(exclude_under)
    report: SearchPathNormalization | None = None
    for key in search_path_keys(environment, windows=windows):
        report = normalize_search_path(environment[key], exclude_under=roots, windows=windows)
        if report.changed:
            environment[key] = report.value
    return report


def own_bundle_internals() -> tuple[str, ...]:
    """This frozen bundle's private `_internal` tree, which no session should search.

    Empty when running from source. Only `sys._MEIPASS` and not the bundle root:
    an install may legitimately put the bundle root itself on PATH for its console
    client, and nothing legitimate ever points into `_internal`.
    """
    if not getattr(sys, "frozen", False):
        return ()
    root = getattr(sys, "_MEIPASS", None)
    return (str(root),) if root else ()
