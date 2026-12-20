"""Transcript files that a CLI may have compressed, read as if they never were.

Codex compresses a rollout nobody has written for about a week into a ``.jsonl.zst``
beside it and removes the plain ``.jsonl`` (`codex-rs/rollout/src/compression.rs`).
Its own rules make that safe for a reader, and this module holds swe-mux to the same
ones:

- **A conversation keeps one name, the plain path.** Codex parses ids and timestamps
  from the plain file name and treats the compressed file as a representation of it,
  so every history row, index key and segment reference here names the ``.jsonl``
  whichever form is on disk (:func:`canonical`).
- **The plain file wins.** Writers only ever append to plain ``.jsonl``; before
  appending to a compressed conversation (a resume) Codex materializes the plain file
  again. Readers prefer it whenever both exist (:func:`physical`).
- **A compressed file is immutable.** Nothing appends to a ``.zst``. A change of
  representation in either direction replaces the file, so its own stat identifies
  its content (:func:`compressed_identity`), which is what lets a reader skip the byte
  sampling it needs for a plain file that grows in place.

Offsets are always in the plain file's coordinates, so a message id, a tool-input
reference or a segment boundary means the same bytes before and after a compression.
Random access into a compressed file decodes from its start, which is cheap at the
sizes measured (the largest of 2,884 rollouts on the development host, 551 MB plain,
decodes in 0.8 s): readers that need many positions read them in one forward pass.
Two answers are cached per compressed file instead of being recomputed: its decoded
size (:func:`size`) and, through :func:`compressed_identity`, the fact that it has not
changed.

Every function raises ``OSError`` for a conversation that cannot be read, including
a corrupt or truncated compressed file, so callers keep the one failure path they
already had for a missing file.
"""

from __future__ import annotations

import io
import logging
import os
import sys
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import IO

import zstandard

log = logging.getLogger(__name__)

COMPRESSED_SUFFIX = ".zst"
#: The largest window zstd can use on a 64-bit host. Codex compresses with a few-MB
#: window and `zstd --long=27` with 128 MiB, which is the library's default limit; a
#: frame only allocates the window it declares, so allowing the maximum costs nothing
#: and keeps a file compressed with `--long=31` readable rather than unreadable.
MAX_WINDOW_BYTES = 1 << 31
#: Decoded bytes the buffered reader asks for at a time.
READ_CHUNK_BYTES = 1 << 20
#: Compressed bytes fed to the decoder at a time. Small enough that a file compressed
#: at a high ratio (35x was measured for long-distance matching) still decodes to a
#: bounded chunk per call.
COMPRESSED_CHUNK_BYTES = 256 * 1024
#: A size count slower than this is logged, so a pathological file is visible.
SLOW_COUNT_SECONDS = 2.0
_SIZE_LIMIT = 4096
_SIZE_LOCK = threading.Lock()
_SIZES: OrderedDict[tuple[str, tuple[int, ...]], int] = OrderedDict()


def canonical(path: Path) -> Path:
    """The plain name a transcript is known by, given either of its names."""
    name = path.name
    if name.endswith(".jsonl" + COMPRESSED_SUFFIX):
        return path.with_name(name[: -len(COMPRESSED_SUFFIX)])
    return path


def compressed_sibling(path: Path) -> Path:
    """Where the compressed form of this transcript lives, whether or not it exists."""
    plain = canonical(path)
    return plain.with_name(plain.name + COMPRESSED_SUFFIX)


def physical(path: Path) -> Path | None:
    """The file that holds this transcript now: the plain one if present, else the
    compressed one, else ``None``."""
    plain = canonical(path)
    if plain.is_file():
        return plain
    sibling = compressed_sibling(plain)
    if sibling.is_file():
        return sibling
    return None


def exists(path: Path | None) -> bool:
    """Whether the transcript can be read in either form."""
    return path is not None and physical(path) is not None


def is_compressed(path: Path) -> bool:
    """Whether the transcript is held only in compressed form right now."""
    found = physical(path)
    return found is not None and found.name.endswith(COMPRESSED_SUFFIX)


def stat(path: Path) -> os.stat_result:
    """The stat of the file holding the transcript. ``FileNotFoundError`` if neither."""
    found = physical(path)
    if found is None:
        raise FileNotFoundError(f"transcript is not on disk: {canonical(path)}")
    return found.stat()


def _instance(result: os.stat_result) -> tuple[int, ...]:
    """What changes when a path names a different file, for an immutable one."""
    birth = getattr(result, "st_birthtime_ns", None)
    token = (int(birth),) if sys.platform == "win32" and birth else (int(result.st_ino),)
    return (*token, int(result.st_size), int(result.st_mtime_ns))


def compressed_identity(path: Path) -> tuple[int, ...] | None:
    """The identity of the compressed file holding this transcript, or ``None``.

    ``None`` means the transcript is plain (or missing), where identity takes byte
    sampling. A compressed file is never written in place, so this tuple changing is
    the only way its content can have changed.
    """
    found = physical(path)
    if found is None or not found.name.endswith(COMPRESSED_SUFFIX):
        return None
    return _instance(found.stat())


class _ZstdRaw(io.RawIOBase):
    """A seekable view of a compressed transcript's decoded bytes.

    Decoded one frame at a time, because that is the only way to tell a complete
    stream from a cut-off one: a decoder reading across frames returns a truncated
    file's prefix as if it were the whole of it. A file that ends inside a frame is an
    ``OSError``, never a shorter conversation.

    Forward seeks decode and discard; a backward seek starts the decode again, which
    keeps every reader's ordinary file idioms working at the cost of a pass.
    """

    def __init__(self, path: Path) -> None:
        super().__init__()
        self._path = path
        self._handle: IO[bytes] | None = None
        self._decompressor = zstandard.ZstdDecompressor(max_window_size=MAX_WINDOW_BYTES)
        self._frame = self._decompressor.decompressobj()
        self._fed = False
        self._pending = memoryview(b"")
        self._position = 0
        self._start()

    def _start(self) -> None:
        if self._handle is not None:
            self._handle.close()
        self._handle = self._path.open("rb")
        self._frame = self._decompressor.decompressobj()
        self._fed = False
        self._pending = memoryview(b"")
        self._position = 0

    def _failed(self, why: str) -> OSError:
        return OSError(f"compressed transcript is {why}: {self._path}")

    def _decode_more(self) -> bytes:
        """The next decoded bytes; ``b""`` only at the end of a complete stream."""
        if self._handle is None:
            raise ValueError("I/O operation on closed file")
        # unsupervised-loop-ok: a synchronous read of one file that ends at its EOF,
        # not a daemon loop.
        while True:
            data = self._handle.read(COMPRESSED_CHUNK_BYTES)
            if not data:
                if not self._fed or not self._frame.eof:
                    # Nothing fed at all, or a frame still waiting for its end.
                    raise self._failed("empty" if not self._fed else "truncated")
                return b""
            parts: list[bytes] = []
            try:
                while data:
                    if self._frame.eof:
                        self._frame = self._decompressor.decompressobj()
                    parts.append(self._frame.decompress(data))
                    self._fed = True
                    data = self._frame.unused_data if self._frame.eof else b""
            except zstandard.ZstdError as exc:
                raise self._failed(f"corrupt ({exc})") from exc
            decoded = b"".join(parts)
            if decoded:
                return decoded

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def readinto(self, buffer: bytearray | memoryview) -> int:  # type: ignore[override]
        if not self._pending:
            self._pending = memoryview(self._decode_more())
        count = min(len(buffer), len(self._pending))
        buffer[:count] = self._pending[:count]
        self._pending = self._pending[count:]
        self._position += count
        return count

    def tell(self) -> int:
        return self._position

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_CUR:
            target = self._position + offset
        elif whence == io.SEEK_END:
            target = _decoded_size(self._path) + offset
        else:
            target = offset
        if target < 0:
            raise ValueError(f"negative seek position {target}")
        if target < self._position:
            self._start()
        while self._position < target:
            if not self._pending:
                self._pending = memoryview(self._decode_more())
                if not self._pending:
                    break
            step = min(len(self._pending), target - self._position)
            self._pending = self._pending[step:]
            self._position += step
        return self._position

    def remaining(self) -> int:
        """Decode to the end and say how many bytes that was, keeping none of them."""
        total = len(self._pending)
        self._pending = memoryview(b"")
        while chunk := self._decode_more():
            total += len(chunk)
        self._position += total
        return total

    def close(self) -> None:
        if not self.closed and self._handle is not None:
            self._handle.close()
            self._handle = None
        super().close()


def open_binary(path: Path) -> IO[bytes]:
    """The transcript's bytes, from the plain file or decoded from the compressed one.

    Tries the plain file first and falls back only when it is missing, so the plain
    case costs exactly what ``path.open("rb")`` did. Codex creates the replacement
    before it removes the original in both directions, so one of the two is always
    there to be opened.
    """
    plain = canonical(path)
    try:
        return plain.open("rb")
    except FileNotFoundError:
        sibling = compressed_sibling(plain)
        if not sibling.is_file():
            raise
    return io.BufferedReader(_ZstdRaw(sibling), buffer_size=READ_CHUNK_BYTES)


def open_text(path: Path, *, encoding: str = "utf-8", errors: str = "replace") -> IO[str]:
    """:func:`open_binary` decoded as text, line by line like ``path.open("r")``."""
    return io.TextIOWrapper(open_binary(path), encoding=encoding, errors=errors)


def _decoded_size(compressed: Path) -> int:
    """How many bytes the compressed file decodes to, counted once per file."""
    result = compressed.stat()
    key = (str(compressed), _instance(result))
    with _SIZE_LOCK:
        cached = _SIZES.get(key)
        if cached is not None:
            _SIZES.move_to_end(key)
            return cached
    started = time.perf_counter()
    with _ZstdRaw(compressed) as raw:
        total = raw.remaining()
    elapsed = time.perf_counter() - started
    log.log(
        logging.WARNING if elapsed >= SLOW_COUNT_SECONDS else logging.DEBUG,
        "compressed_transcript_sized path=%s compressed_bytes=%d decoded_bytes=%d elapsed_ms=%.0f",
        compressed.name,
        result.st_size,
        total,
        elapsed * 1000,
    )
    with _SIZE_LOCK:
        _SIZES[key] = total
        while len(_SIZES) > _SIZE_LIMIT:
            _SIZES.popitem(last=False)
    return total


def size(path: Path) -> int:
    """The transcript's length in plain bytes, whichever form holds it."""
    plain = canonical(path)
    try:
        return plain.stat().st_size
    except FileNotFoundError:
        sibling = compressed_sibling(plain)
        if not sibling.is_file():
            raise
    return _decoded_size(sibling)


def read_range(path: Path, start: int, length: int) -> bytes:
    """``length`` plain bytes from ``start``; fewer at the end of the transcript."""
    if length <= 0:
        return b""
    with open_binary(path) as handle:
        handle.seek(max(0, start))
        return handle.read(length)


def reset_cache() -> None:
    """Forget every counted size. For tests that rewrite a file under one name."""
    with _SIZE_LOCK:
        _SIZES.clear()
