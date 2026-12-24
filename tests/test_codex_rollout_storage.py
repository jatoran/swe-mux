"""How Codex stores a conversation on disk, and every reader following it there.

Two layouts went unread until 2026-12-20, measured on the development host:

- **Compressed rollouts.** Codex compresses a rollout nobody has written for a week
  to ``.jsonl.zst`` and removes the plain file. 1,720 of 2,155 Codex history rows
  then named a file that no longer existed, so the transcript refused to open,
  Resume and Branch refused, and the index froze.
- **Segmented threads.** A resume can continue a thread in a new file,
  ``rollout-<time>-<thread>_<segment>.jsonl``, whose ``history_base`` names the
  file before it - by its *segment* id from the third file on. The reader looked
  that id up as a thread and raised, so a conversation of three or more files
  stopped indexing at its first files' content (13 of 81 messages for one).
"""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
from typing import Any

import pytest
import zstandard

from swe_mux import codex_history, codex_process_identity, conversation_index, transcript_files
from swe_mux import transcript_view as tv
from swe_mux.adapters.codex import CodexAdapter
from swe_mux.conversation_index import ConversationIndexRegistry, calls_at
from swe_mux.harness import HARNESSES
from swe_mux.history import HistoryIndex
from swe_mux.models import SessionRecord
from swe_mux.reconcile import (
    ExternalTranscript,
    index_currency,
    reconcile_external_history,
    scan_external_transcripts,
)
from tests.test_conversation_index import (
    codex_event,
    codex_meta,
    codex_turn,
    comparable,
    reference,
    write,
)

THREAD = "01a28ecf-e424-7280-8bf6-7d645535680e"
SEGMENT_2 = "01a29112-3e27-7a42-984a-f06855ac6675"
SEGMENT_3 = "01a29126-2b5e-78f2-9157-bad31e3029f5"


@pytest.fixture(autouse=True)
def _fresh_caches() -> None:
    transcript_files.reset_cache()


def compress(path: Path, *, frames: int = 1) -> Path:
    """Replace ``path`` with its ``.zst`` the way Codex does, keeping the mtime."""
    data = path.read_bytes()
    stat = path.stat()
    compressor = zstandard.ZstdCompressor(level=3)
    step = max(1, len(data) // frames)
    chunks = [data[i : i + step] for i in range(0, len(data), step)] or [b""]
    target = transcript_files.compressed_sibling(path)
    target.write_bytes(b"".join(compressor.compress(chunk) for chunk in chunks))
    os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    path.unlink()
    return target


def rollout(directory: Path, stamp: str, thread: str, segment: str | None = None) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    suffix = f"_{segment}" if segment else ""
    return directory / f"rollout-{stamp}-{thread}{suffix}.jsonl"


# --------------------------------------------------------------------------
# transcript_files: one name, either form


def test_a_compressed_transcript_reads_exactly_as_its_plain_file_did(tmp_path: Path) -> None:
    plain = tmp_path / "rollout-a.jsonl"
    lines = [f'{{"n":{i},"pad":"{"x" * (i % 97)}"}}\n'.encode() for i in range(4000)]
    plain.write_bytes(b"".join(lines))
    original = plain.read_bytes()
    assert transcript_files.compressed_identity(plain) is None

    compress(plain, frames=3)

    assert not plain.exists()
    assert transcript_files.exists(plain) and transcript_files.is_compressed(plain)
    assert transcript_files.size(plain) == len(original)
    assert transcript_files.compressed_identity(plain) is not None
    with transcript_files.open_binary(plain) as handle:
        assert handle.read() == original
    with transcript_files.open_binary(plain) as handle:
        assert handle.readline() == lines[0]
        handle.seek(len(original) - len(lines[-1]))
        assert handle.readline() == lines[-1]
        # Backward is a restart, not an error.
        handle.seek(len(lines[0]))
        assert handle.tell() == len(lines[0])
        assert handle.readline() == lines[1]
        handle.seek(-len(lines[-1]), io.SEEK_END)
        assert handle.read() == lines[-1]
    assert transcript_files.read_range(plain, 5000, 100) == original[5000:5100]
    with transcript_files.open_text(plain) as text:
        assert sum(1 for _ in text) == len(lines)
    # Asked by the compressed name, the answer is the same conversation.
    assert transcript_files.canonical(transcript_files.compressed_sibling(plain)) == plain


def test_the_plain_file_wins_while_both_exist(tmp_path: Path) -> None:
    plain = tmp_path / "rollout-a.jsonl"
    plain.write_bytes(b'{"old":true}\n')
    compress(plain)
    plain.write_bytes(b'{"materialized":true}\n')
    assert transcript_files.physical(plain) == plain
    assert not transcript_files.is_compressed(plain)
    with transcript_files.open_binary(plain) as handle:
        assert handle.read() == b'{"materialized":true}\n'


def test_a_corrupt_or_missing_transcript_is_an_oserror(tmp_path: Path) -> None:
    plain = tmp_path / "rollout-a.jsonl"
    with pytest.raises(FileNotFoundError):
        transcript_files.open_binary(plain)
    assert not transcript_files.exists(plain)
    plain.write_bytes(b'{"n":1}\n' * 1000)
    sibling = compress(plain)
    sibling.write_bytes(sibling.read_bytes()[:-20])
    with pytest.raises(OSError):
        with transcript_files.open_binary(plain) as handle:
            handle.read()


def test_a_replaced_compressed_file_is_measured_again(tmp_path: Path) -> None:
    plain = tmp_path / "rollout-a.jsonl"
    plain.write_bytes(b"a\n" * 10)
    compress(plain)
    assert transcript_files.size(plain) == 20
    plain.write_bytes(b"b\n" * 30)
    # Both compress to the same 17 bytes, and two writes this close can share one tick of
    # the file clock. A conversation compressed again was written to later, so say so.
    written = plain.stat()
    os.utime(plain, ns=(written.st_atime_ns, written.st_mtime_ns + 1_000_000_000))
    compress(plain)
    assert transcript_files.size(plain) == 60


def test_every_declared_compressed_form_is_one_the_reader_decodes() -> None:
    declared = {
        harness.conversation_discovery.compressed_suffix
        for harness in HARNESSES.values()
        if harness.conversation_discovery is not None
    } - {None}
    assert declared == {transcript_files.COMPRESSED_SUFFIX}


# --------------------------------------------------------------------------
# Segmented threads


def segmented_thread(root: Path) -> tuple[Path, Path, Path]:
    """Three files of one thread, the way Codex 0.178 writes a resume after a rewind.

    Each later file pins a prefix of the one before it and names it by the id in the
    position that names a file: the thread id for the first, the segment id after.
    The earlier files run on past their pinned end, which is the rewound turn.
    """
    day = root / "2026" / "12" / "19"
    first = write(
        rollout(day, "2026-12-19T08-58-38", THREAD),
        [codex_meta(THREAD, cwd="D:\\work"), *codex_turn("A")],
    )
    first_end = first.stat().st_size
    with first.open("ab") as handle:
        handle.write(b"".join(json.dumps(e).encode() + b"\n" for e in codex_turn("rewound-1")))
    second = write(
        rollout(day, "2026-12-19T19-30-21", THREAD, SEGMENT_2),
        [
            codex_meta(
                THREAD,
                cwd="D:\\work",
                history_base={"thread_id": THREAD, "end_byte_offset": first_end},
            ),
            *codex_turn("B"),
        ],
    )
    second_end = second.stat().st_size
    with second.open("ab") as handle:
        handle.write(b"".join(json.dumps(e).encode() + b"\n" for e in codex_turn("rewound-2")))
    third = write(
        rollout(day, "2026-12-19T19-52-07", THREAD, SEGMENT_3),
        [
            codex_meta(
                THREAD,
                cwd="D:\\work",
                history_base={"thread_id": SEGMENT_2, "end_byte_offset": second_end},
            ),
            *codex_turn("C"),
        ],
    )
    return first, second, third


@pytest.mark.parametrize(
    ("name", "thread", "expected"),
    [
        (f"rollout-2026-12-19T08-58-38-{THREAD}.jsonl", THREAD, True),
        (f"rollout-2026-12-19T19-30-21-{THREAD}_{SEGMENT_2}.jsonl", THREAD, True),
        (f"rollout-2026-12-19T19-30-21-{THREAD}_{SEGMENT_2}.jsonl.zst", THREAD, True),
        (f"rollout-2026-12-19T19-30-21-{THREAD}_{SEGMENT_2}.jsonl", SEGMENT_2, False),
        # A declared file prefix and an id of any shape still match on the name's end.
        ("custom-2026-08-03-thread-id.jsonl", "thread-id", True),
        ("rollout-2026-08-03-other-thread-id.jsonl", "thread-id", True),
        ("rollout-2026-08-03-thread-id.jsonl.decompress.tmp", "thread-id", False),
        ("rollout-2026-08-03-thread-idx.jsonl", "thread-id", False),
    ],
)
def test_a_file_name_is_matched_to_its_thread_in_every_form(
    name: str, thread: str, expected: bool
) -> None:
    assert codex_history.names_thread(name, thread) is expected


def test_a_segment_reference_names_the_file_before_it(tmp_path: Path) -> None:
    first, second, third = segmented_thread(tmp_path / "sessions")

    sources = codex_history.segments(third)

    assert [path for path, _ in sources] == [first, second, third]
    view = tv.conversation_view(third, "codex")
    texts = [m["text"] for m in view["messages"] if not m.get("abandoned")]
    assert texts == [
        f"{kind} {name}" for name in "ABC" for kind in ("question", "progress", "answer")
    ]
    # The rewound turns are past the pinned ends, which is where Codex put them.
    assert not any("rewound" in str(m.get("text")) for m in view["messages"])


def test_the_index_reads_a_segmented_thread_as_a_full_read_does(tmp_path: Path) -> None:
    _first, _second, third = segmented_thread(tmp_path / "sessions")
    expected, _hidden, _trailing = reference(third, "codex")

    reading = ConversationIndexRegistry().snapshot(third, "codex")

    assert [comparable(m) for m in reading.messages] == [comparable(m) for m in expected]
    assert len(reading.messages) == 9
    # A tool input in the first file still reads back through two references.
    assert calls_at(reading, reading.messages[1]["message_id"]) == [
        {"id": "call-A", "name": "shell", "input": {"command": ["ls", "A"]}},
        {"id": "ctc-A", "name": "apply_patch", "input": "*** Begin Patch A"},
    ]


def test_a_file_whose_record_disowns_its_name_is_not_adopted(tmp_path: Path) -> None:
    _first, second, third = segmented_thread(tmp_path / "sessions")
    # A second file named for the segment, whose own record names another thread.
    write(second, [codex_meta("ffffffff-ffff-4fff-8fff-ffffffffffff")])
    with pytest.raises(OSError, match="unavailable"):
        codex_history.segments(third)


def test_the_adapter_locates_a_thread_at_its_newest_segment(tmp_path: Path) -> None:
    home = tmp_path / ".codex"
    first, _second, third = segmented_thread(home / "sessions")
    adapter = CodexAdapter(data_home_resolver=lambda: home)

    assert adapter.transcript_path(THREAD, Path()) == third
    # Cold files count too, under their plain names.
    compress(third)
    compress(first)
    assert adapter.locate_transcript(THREAD) == third
    # A compressed file is never a starting pane's transcript.
    assert all(path.suffix == ".jsonl" for _, path in adapter._newest_rollouts(home / "sessions"))


def test_the_process_proof_accepts_a_segment_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _first, _second, third = segmented_thread(tmp_path)
    write(third, [{"type": "session_meta", "payload": {"id": THREAD, "source": "cli"}}])
    seen: list[str] = []

    def proof(payload: dict[str, Any], root_pid: int, started: float | None) -> Any:
        seen.append(payload["transcript_path"])
        return codex_process_identity.ProcessProof(True, "pty_root_codex")

    class Codex:
        pid = 101

        def name(self) -> str:
            return "codex.exe"

        def create_time(self) -> float:
            return 11.0

        def children(self) -> list[Any]:
            return []

    class Root(Codex):
        pid = 100

        def name(self) -> str:
            return "cmd.exe"

        def create_time(self) -> float:
            return 10.0

        def children(self) -> list[Any]:
            return [Codex()]

    monkeypatch.setattr(
        codex_process_identity,
        "psutil",
        type("P", (), {"Process": staticmethod(lambda pid: Root()), "Error": Exception}),
    )
    monkeypatch.setattr(codex_process_identity, "held_file_paths", lambda process: [str(third)])
    monkeypatch.setattr(codex_process_identity, "verify_codex_root_process", proof)

    assert codex_process_identity.owned_rollout(100, 10.0, tmp_path) == third
    assert seen == [str(third)]


# --------------------------------------------------------------------------
# Compressed conversations through every reader


def test_compressing_a_thread_changes_neither_its_reading_nor_its_watermark(
    tmp_path: Path,
) -> None:
    first, second, third = segmented_thread(tmp_path / "sessions")
    before_view = tv.conversation_view(third, "codex")["messages"]
    _identity, *before = tv.conversation_watermark(third, "codex")

    for path in (first, second, third):
        compress(path)

    assert tv.conversation_is_readable(third, "codex")
    assert tv.conversation_view(third, "codex")["messages"] == before_view
    _identity, *after = tv.conversation_watermark(third, "codex")
    # The pair the message index keys on: an indexed conversation stays current.
    assert after == before


def test_the_index_reads_a_compressed_conversation_and_never_decodes_it_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write(
        tmp_path / f"rollout-2026-12-01T00-00-00-{THREAD}.jsonl",
        [codex_meta(THREAD), *codex_turn("A"), *codex_turn("B")],
    )
    expected, _hidden, _trailing = reference(path, "codex")
    compress(path)
    registry = ConversationIndexRegistry()

    first = registry.snapshot(path, "codex")

    assert [comparable(m) for m in first.messages] == [comparable(m) for m in expected]
    # Tool inputs are read back out of the compressed file by offset.
    calls = calls_at(first, first.messages[-2]["message_id"])
    assert calls is not None and calls[0]["input"] == {"command": ["ls", "B"]}
    opened: list[Path] = []
    real = transcript_files.open_binary

    def counting(target: Path) -> Any:
        opened.append(target)
        return real(target)

    monkeypatch.setattr(transcript_files, "open_binary", counting)
    again = registry.snapshot(path, "codex")
    assert again is first
    assert opened == []


def test_the_index_notices_a_conversation_changing_form(tmp_path: Path) -> None:
    path = write(
        tmp_path / f"rollout-2026-12-01T00-00-00-{THREAD}.jsonl",
        [codex_meta(THREAD), *codex_turn("A")],
    )
    registry = ConversationIndexRegistry()
    plain_reading = registry.snapshot(path, "codex")

    compress(path)
    compressed_reading = registry.snapshot(path, "codex")
    assert [m["text"] for m in compressed_reading.messages] == [
        m["text"] for m in plain_reading.messages
    ]
    assert compressed_reading.token != plain_reading.token

    # Codex materializes the plain file again before a resume appends to it.
    data = conversation_index.transcript_files.read_range(path, 0, 1 << 30)
    path.write_bytes(data)
    transcript_files.compressed_sibling(path).unlink()
    with path.open("ab") as handle:
        handle.write(json.dumps(codex_event("task_started", turn_id="B")).encode() + b"\n")
    resumed = registry.snapshot(path, "codex")
    assert resumed.token != compressed_reading.token
    assert [m["text"] for m in resumed.messages][: len(plain_reading.messages)] == [
        m["text"] for m in plain_reading.messages
    ]


# --------------------------------------------------------------------------
# Discovery and reconcile


def test_discovery_finds_a_cold_conversation_under_its_plain_name(tmp_path: Path) -> None:
    sessions = tmp_path / ".codex" / "sessions" / "2026" / "12"
    cold = write(
        rollout(sessions, "2026-12-01T00-00-00", THREAD), [codex_meta(THREAD, cwd="D:\\work")]
    )
    compress(cold)
    both = write(
        rollout(sessions, "2026-12-02T00-00-00", SEGMENT_2), [codex_meta(SEGMENT_2, cwd="D:\\w")]
    )
    compress(both)
    write(both, [codex_meta(SEGMENT_2, cwd="D:\\w")])

    found = {
        item.native_id: item for item in scan_external_transcripts(tmp_path, backends=["codex"])
    }

    assert set(found) == {THREAD, SEGMENT_2}
    assert found[THREAD].path == cold and found[THREAD].compressed
    assert found[SEGMENT_2].path == both and not found[SEGMENT_2].compressed


def test_discovery_reports_a_split_thread_once_at_its_newest_file(tmp_path: Path) -> None:
    """Every file of a thread names the thread; only the newest is the conversation.

    Reporting each file made the startup reconcile re-index the thread from the
    oldest one, which holds its first part only - every start, after any repair.
    """
    first, _second, third = segmented_thread(tmp_path / ".codex" / "sessions")
    compress(first)

    found = scan_external_transcripts(tmp_path, backends=["codex"])

    assert [(item.native_id, item.path) for item in found] == [(THREAD, third)]


async def test_a_row_recording_an_older_file_of_its_thread_is_moved_to_the_newest(
    tmp_path: Path,
) -> None:
    """The older file exists, so the missing-file repair never fired, and the History
    reader went on reading the conversation's first part (8 of 97 messages)."""
    first, _second, third = segmented_thread(tmp_path / ".codex" / "sessions")
    history = HistoryIndex(tmp_path / "mux.db")
    try:
        record = SessionRecord(
            "mux-run", "owned", "default", "codex", THREAD, "D:\\work", "codex.exe", []
        )
        await history.session_started(record, str(first))

        await reconcile_external_history(history, tmp_path)

        row = await history.history_entry("mux-run")
        assert row is not None and row["transcript_path"] == str(third)
        page = await history.history_messages_page("mux-run", limit=100)
        assert [m["text"] for m in page["messages"] if m["role"] == "user"] == [
            "question A",
            "question B",
            "question C",
        ]
    finally:
        history.close()


def test_an_indexed_cold_conversation_is_current_without_decoding_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import swe_mux.reconcile as reconcile

    measured: list[Path | None] = []

    def watermark(path: Path | None, backend: str, native_id: str | None = None) -> Any:
        measured.append(path)
        return ("x", 0, 99)

    monkeypatch.setattr(reconcile, "conversation_watermark", watermark)
    version = tv.TRANSCRIPT_PARSER_VERSION
    cold = ExternalTranscript("codex", "cold", "D:\\w", 0.0, tmp_path / "a.jsonl", compressed=True)
    never = ExternalTranscript("codex", "new", "D:\\w", 0.0, tmp_path / "b.jsonl", compressed=True)
    plain = ExternalTranscript("codex", "warm", "D:\\w", 0.0, tmp_path / "c.jsonl")
    ids = {("codex", "cold"): "h1", ("codex", "new"): "h2", ("codex", "warm"): "h3"}
    stored = {"h1": (0, 5, version), "h3": (0, 5, version)}

    assert index_currency([cold, never, plain], ids, stored) == [True, False, False]
    assert measured == [plain.path]
