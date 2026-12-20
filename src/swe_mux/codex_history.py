"""Read Codex copy-on-write history without modifying provider-owned files.

A paginated fork contains a fixed prefix reference, not copies of its parent's
messages. Byte coordinates in this module describe the concatenated history;
message identities also include the originating thread so offsets cannot alias.

**One conversation can span several files, and the reference names a file.** A
resume can start a new segment of the same thread rather than append to the old
file: ``rollout-<time>-<thread>_<segment>.jsonl``, whose ``session_meta.id`` is
still the thread id and whose ``history_base.thread_id`` names the file before it -
the thread id for the thread's first file, and that file's *segment* id for every
later one (measured on codex-cli 0.178.0, 2026-12-20). :func:`rollout_ids` is the
one reading of that naming, and :func:`_parent` resolves a reference by it; reading
the reference as a thread id made every conversation of three or more segments
unreadable from its third file on.

Every file is opened through `transcript_files`, because Codex compresses a cold
rollout to ``.jsonl.zst``; paths here are always the plain name.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from . import transcript_files

log = logging.getLogger(__name__)
_UUID = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
_ID = re.compile(_UUID + r"\Z")
#: ``rollout-<timestamp>-<thread>[_<segment>].jsonl[.zst]``. The timestamp is digits,
#: dashes and a ``T``, so the first id that the rest of the name completes is the
#: thread; it is optional so a name without one still reads.
_ROLLOUT_NAME = re.compile(
    rf"rollout-(?:.+?-)?(?P<thread>{_UUID})(?:_(?P<segment>{_UUID}))?\.jsonl(?:\.zst)?\Z"
)
META_BYTES = 256 * 1024
MAX_DEPTH = 32
SOURCE_THREAD = "__swe_mux_source_thread"
OFFSET = "__swe_mux_source_offset"
END = "__swe_mux_source_end"


def rollout_ids(name: str) -> tuple[str, str | None] | None:
    """``(thread id, segment id or None)`` from a rollout file name, else ``None``.

    The thread id is the conversation; the segment id names a later file of it.
    Either form of the name (plain or compressed) answers the same.
    """
    match = _ROLLOUT_NAME.match(name)
    if match is None:
        return None
    return match["thread"].lower(), (match["segment"] or "").lower() or None


_SEGMENT_SUFFIX = re.compile(rf"_{_UUID}\Z")


def names_thread(name: str, thread: str) -> bool:
    """Whether a rollout file name belongs to ``thread``, in any of its forms.

    ``…-<thread>.jsonl``, ``…-<thread>_<segment>.jsonl``, and either with ``.zst``.
    Matched on the end of the name rather than parsed whole, so it holds for any
    file prefix a harness declares and for an id of any shape; a caller still
    confirms the file's own first record before believing it.
    """
    stem = name.removesuffix(".zst")
    if not stem.endswith(".jsonl") or not thread:
        return False
    stem = stem.removesuffix(".jsonl")
    segment = _SEGMENT_SUFFIX.search(stem)
    if segment is not None:
        stem = stem[: segment.start()]
    return stem.casefold().endswith(f"-{thread}".casefold())


def reference_id(name: str) -> str | None:
    """The id a later segment's ``history_base.thread_id`` uses for this file."""
    ids = rollout_ids(name)
    if ids is None:
        return None
    thread, segment = ids
    return segment or thread


def metadata(path: Path) -> dict[str, Any]:
    with transcript_files.open_binary(path) as handle:
        line = handle.readline(META_BYTES + 1)
    if len(line) > META_BYTES:
        raise OSError("Codex transcript metadata exceeds the read limit")
    try:
        record = json.loads(line)
    except ValueError:
        return {}
    if not isinstance(record, dict) or record.get("type") != "session_meta":
        return {}
    data = record.get("payload")
    return data if isinstance(data, dict) else {}


def _parent(path: Path, reference: str) -> Path:
    """The file a ``history_base.thread_id`` names: a thread's first file, or a segment.

    A candidate is believed only when its name carries ``reference`` in the position
    that names a file (:func:`reference_id`) *and* its own ``session_meta`` names the
    thread its file name claims, so a stray file sharing an id cannot be adopted.
    """
    if not _ID.fullmatch(reference):
        raise OSError("Invalid Codex history reference")
    reference = reference.lower()
    # The usual case costs one directory listing. Native histories may span dates
    # or be archived, so also search the same provider home's history roots.
    roots = [path.parent]
    for ancestor in path.parents:
        if ancestor.name in {"sessions", "archived_sessions"}:
            roots += [ancestor.parent / "sessions", ancestor.parent / "archived_sessions"]
            break
    for root in roots:
        for pattern in (f"**/*{reference}.jsonl", f"**/*{reference}.jsonl.zst"):
            for candidate in root.glob(pattern):
                ids = rollout_ids(candidate.name)
                if ids is None or reference_id(candidate.name) != reference:
                    continue
                plain = transcript_files.canonical(candidate)
                try:
                    named = str(metadata(plain).get("id") or "").lower()
                except OSError:
                    continue
                if named == ids[0]:
                    return plain
    raise OSError(f"Inherited Codex transcript is unavailable: {reference}")


def segments(
    path: Path, *, end: int | None = None, seen: frozenset[Path] = frozenset()
) -> list[tuple[Path, int]]:
    path = transcript_files.canonical(path)
    resolved = path.resolve()
    if resolved in seen or len(seen) >= MAX_DEPTH:
        raise OSError("Cyclic or excessively deep Codex history reference")
    size = transcript_files.size(path)
    if end is not None and (end < 0 or end > size):
        raise OSError("Inherited Codex transcript prefix is incomplete")
    meta = metadata(path)
    base = meta.get("history_base")
    result: list[tuple[Path, int]] = []
    if isinstance(base, dict):
        thread, boundary = base.get("thread_id"), base.get("end_byte_offset")
        if (
            not isinstance(thread, str)
            or not isinstance(boundary, int)
            or isinstance(boundary, bool)
        ):
            raise OSError("Unsupported Codex history reference")
        result = segments(_parent(path, thread), end=boundary, seen=seen | {resolved})
    result.append((path, size if end is None else end))
    return result


def size(path: Path) -> int:
    return sum(length for _, length in segments(path))


def revision(path: Path) -> tuple[str, int, int]:
    """A bounded, replacement-aware fingerprint including inherited prefixes.

    Parent appends beyond the pinned prefix do not alter the conversation.
    Prefix/tail samples also detect the same-size replacements Windows may not
    date. Never infer freshness of a live writer from its mtime alone.

    A compressed segment is identified by its own file instead of by samples: it is
    never written in place, and a tail sample would decode it whole on every call.
    The pair returned is ``(0, total plain length)`` in either form, so compressing a
    conversation does not make its message index look stale.
    """
    path = transcript_files.canonical(path)
    digest = hashlib.sha256()
    total = 0
    for source, length in segments(path):
        frozen = transcript_files.compressed_identity(source)
        if frozen is not None:
            digest.update(f"{source.resolve()}:zst:{frozen}:{length}:".encode())
            total += length
            continue
        stat = source.stat()
        digest.update(f"{source.resolve()}:{stat.st_ino}:{length}:".encode())
        if source == path:
            digest.update(f"{stat.st_mtime_ns}:{stat.st_ctime_ns}:".encode())
        with transcript_files.open_binary(source) as handle:
            digest.update(handle.read(min(length, 4096)))
            handle.seek(max(0, length - 4096))
            digest.update(handle.read(min(length, 4096)))
        total += length
    return f"{path}#{digest.hexdigest()}", 0, total


def page(
    path: Path, *, direction: str = "tail", anchor: int | None = None, max_bytes: int | None = None
) -> tuple[list[dict[str, Any]], bool, int]:
    sources = segments(path)
    total = sum(length for _, length in sources)
    budget = total if max_bytes is None else max_bytes
    if direction == "head":
        start = min(total, max(0, anchor or 0))
        end = min(total, start + budget)
    else:
        end = min(total, max(0, total if anchor is None else anchor))
        start = max(0, end - budget)
    records: list[dict[str, Any]] = []
    base = 0
    boundary = end if direction == "head" else start
    for source, length in sources:
        local_start, local_end = max(0, start - base), min(length, end - base)
        if local_start >= local_end:
            base += length
            continue
        with transcript_files.open_binary(source) as handle:
            source_id = metadata(source).get("id", source.name) if source != path else None
            if local_start:
                # One forward seek: a compressed segment decodes up to wherever it lands.
                handle.seek(local_start - 1)
                if handle.read(1) != b"\n":
                    handle.readline()
            while handle.tell() < local_end:
                offset = handle.tell()
                line = handle.readline(local_end - offset)
                if not line.endswith(b"\n") and local_end < length:
                    if direction == "head":
                        boundary = base + offset
                        if boundary == start:
                            # Oversized single records must not strand a paging
                            # cursor at the same byte indefinitely.
                            handle.readline()
                            boundary = base + min(length, handle.tell())
                    break
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict):
                    event[OFFSET], event[END] = base + offset, base + handle.tell()
                    if source != path:
                        event[SOURCE_THREAD] = f"{source_id}:{offset}"
                    records.append(event)
        base += length
    more = boundary < total if direction == "head" else start > 0
    return records, more, boundary


@lru_cache(maxsize=256)
def _record_timestamp(path: Path, size: int, mtime: int, inode: int) -> float:
    del mtime, inode  # Cache identity, not evidence of freshness.
    with transcript_files.open_binary(path) as handle:
        handle.seek(max(0, size - 65536))
        lines = handle.read(min(size, 65536)).splitlines()
    for line in reversed(lines):
        try:
            value = json.loads(line).get("timestamp")
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
            if 0 < stamp <= time.time() + 5:
                return stamp
        except (ValueError, TypeError, AttributeError, OverflowError):
            continue
    return 0.0


def last_write(path: Path, modified: float) -> float:
    path = transcript_files.canonical(path)
    stat = transcript_files.stat(path)
    size = transcript_files.size(path)
    return max(modified, _record_timestamp(path, size, stat.st_mtime_ns, stat.st_ino))
