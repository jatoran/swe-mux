"""Agent usage measured from transcripts: the reader, the index and the report.

`design/features/agent-usage.md`. Every figure an agent quotes about how much was used
comes from here, so the tests are about the ways a total goes quietly wrong: a reply
stated by several records counted several times, a cached prompt left out or added twice,
a conversation resumed in another pane counted again, a subagent lost or merged into its
parent, bytes read twice, and a report that looks complete while it is not.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest

from swe_mux import opencode_store, usage_indexer
from swe_mux.harness import HARNESSES
from swe_mux.history import HistoryIndex
from swe_mux.mcp import McpService
from swe_mux.models import SessionRecord
from swe_mux.prompt_queue import QueueError
from swe_mux.usage_index import (
    MEASURED_BACKENDS,
    UsageIndexStore,
    UsageQuery,
    model_matches,
    parse_moment,
    usage_query,
)
from swe_mux.usage_indexer import CodexCatalog, UsageIndexer, UsageMeasurer, UsageService
from swe_mux.usage_reader import (
    MEASURES,
    ROOT,
    SUBAGENT,
    ClaudeRunTotals,
    measure_file,
    opencode_rows,
)
from swe_mux.worker import SERVICES
from tests.test_transcript_discovery import hosting

#: On the hour, so a test says which bucket a record belongs in by adding seconds.
T0 = 1_797_000_000 - 1_797_000_000 % 3600
OPUS = "claude-opus-5-5"
ASTRA = "gpt-6.3-astra"


def stamp(seconds: float) -> str:
    return datetime.fromtimestamp(T0 + seconds, UTC).isoformat().replace("+00:00", "Z")


def write(path: Path, records: list[dict[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab") as handle:
        for record in records:
            handle.write(json.dumps(record, separators=(",", ":")).encode() + b"\n")
    return path


def totals(rows: list[list[Any]]) -> dict[tuple[str, str], Counter[str]]:
    """``{(scope, model): summed measures}``."""
    found: dict[tuple[str, str], Counter[str]] = {}
    for scope, _hour, model, *values in rows:
        found.setdefault((scope, model), Counter()).update(dict(zip(MEASURES, values, strict=True)))
    return found


# --- Claude ---------------------------------------------------------------------------


def prompt(at: float, text: str = "go") -> dict[str, Any]:
    return {"type": "user", "message": {"role": "user", "content": text}, "timestamp": stamp(at)}


def tool_result(at: float) -> dict[str, Any]:
    # Tool output that quotes a timestamp of its own, which must not become the record's.
    return {
        "type": "user",
        "message": {"content": [{"type": "tool_result", "content": '"timestamp":"2020-01-01"'}]},
        "timestamp": stamp(at),
    }


def reply(
    at: float,
    message_id: str,
    *,
    fresh: int = 2,
    read: int = 100,
    write: int = 10,
    out: int = 5,
    thinking: int = 1,
    model: str = OPUS,
    stop: str | None = "tool_use",
    **extra: Any,
) -> dict[str, Any]:
    return {
        "type": "assistant",
        "message": {
            "id": message_id,
            "model": model,
            "stop_reason": stop,
            "usage": {
                "input_tokens": fresh,
                "cache_read_input_tokens": read,
                "cache_creation_input_tokens": write,
                "output_tokens": out,
                "output_tokens_details": {"thinking_tokens": thinking},
            },
        },
        "timestamp": stamp(at),
        **extra,
    }


def turn_duration(at: float, milliseconds: int) -> dict[str, Any]:
    return {
        "type": "system",
        "subtype": "turn_duration",
        "durationMs": milliseconds,
        "timestamp": stamp(at),
    }


def test_a_claude_reply_stated_by_several_records_counts_once(tmp_path: Path) -> None:
    path = write(
        tmp_path / "c.jsonl",
        [
            prompt(0),
            # One message, three content blocks. The first carries a partial output count.
            reply(10, "m1", out=1),
            reply(11, "m1", out=40),
            reply(12, "m1", out=40),
            tool_result(20),
            reply(30, "m2", out=7, stop="end_turn"),
            turn_duration(31, 31_000),
        ],
    )
    figures = totals(measure_file(path, "claude").rows)[(ROOT, OPUS)]
    assert figures["calls"] == 2
    assert figures["output_tokens"] == 47
    # The whole prompt, with the cached parts as subsets of it rather than beside it.
    assert figures["input_tokens"] == 2 * 112
    assert (figures["cache_read_tokens"], figures["cache_write_tokens"]) == (200, 20)
    assert figures["worked_ms"] == 31_000


def test_the_live_totals_and_the_index_agree(tmp_path: Path) -> None:
    records = [reply(1, "m1", out=1), reply(2, "m1", out=40), reply(3, "m2"), reply(4, "m3")]
    live = ClaudeRunTotals()
    for record in records:
        live.add(record["message"])
    figures = totals(measure_file(write(tmp_path / "c.jsonl", records), "claude").rows)
    assert live.tokens == tuple(
        figures[(ROOT, OPUS)][name] for name in MEASURES if name.endswith("_tokens")
    )


def test_working_time_is_what_claude_states_and_otherwise_leaves_out_silence(
    tmp_path: Path,
) -> None:
    stated = write(
        tmp_path / "stated.jsonl",
        # A 20 minute tool: silent, and covered because the turn says so.
        [
            prompt(0),
            reply(5, "m1"),
            reply(1205, "m2", stop="end_turn"),
            turn_duration(1206, 1206_000),
        ],
    )
    assert totals(measure_file(stated, "claude").rows)[(ROOT, OPUS)]["worked_ms"] == 1206_000

    unstated = write(
        tmp_path / "unstated.jsonl",
        [
            prompt(0),
            reply(5, "m1"),
            # The laptop slept.
            tool_result(9000),
            reply(9010, "m2", stop="end_turn"),
            # Reading the answer is not the agent working.
            prompt(9400),
            reply(9410, "m3", stop="end_turn"),
        ],
    )
    figures = totals(measure_file(unstated, "claude").rows)[(ROOT, OPUS)]
    assert figures["worked_ms"] == (5 + 10 + 10) * 1000


def test_an_interrupted_claude_turn_ends_at_the_interruption(tmp_path: Path) -> None:
    path = write(
        tmp_path / "c.jsonl",
        [
            prompt(0),
            reply(5, "m1"),
            prompt(9, "[Request interrupted by user]"),
            prompt(300),
            reply(302, "m2", stop="end_turn"),
        ],
    )
    assert totals(measure_file(path, "claude").rows)[(ROOT, OPUS)]["worked_ms"] == 11_000


def test_an_inline_claude_subagent_is_counted_apart(tmp_path: Path) -> None:
    path = write(
        tmp_path / "c.jsonl",
        [
            prompt(0),
            reply(5, "m1"),
            reply(8, "s1", model="claude-haiku-5-5", isSidechain=True),
            reply(12, "m2", stop="end_turn"),
        ],
    )
    figures = totals(measure_file(path, "claude").rows)
    assert figures[(SUBAGENT, "claude-haiku-5-5")]["calls"] == 1
    assert figures[(ROOT, OPUS)]["calls"] == 2
    assert figures[(ROOT, OPUS)]["worked_ms"] == 12_000


def test_a_message_the_cli_wrote_itself_is_not_a_model_call(tmp_path: Path) -> None:
    path = write(tmp_path / "c.jsonl", [prompt(0), reply(1, "m1", model="<synthetic>")])
    assert measure_file(path, "claude").rows == []


def test_usage_lands_in_the_hour_it_happened(tmp_path: Path) -> None:
    path = write(tmp_path / "c.jsonl", [prompt(3590), reply(3599, "m1"), reply(3601, "m2")])
    hours = {row[1]: row[3] for row in measure_file(path, "claude").rows}
    assert hours == {T0: 1, T0 + 3600: 1}


# --- Codex ----------------------------------------------------------------------------


def codex(at: float, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    return {"timestamp": stamp(at), "type": kind, "payload": payload}


def codex_meta(thread: str, **extra: Any) -> dict[str, Any]:
    return codex(0, "session_meta", {"id": thread, **extra})


def codex_turn(at: float, model: str = ASTRA) -> list[dict[str, Any]]:
    return [
        codex(
            at, "event_msg", {"type": "task_started", "turn_id": f"t{at}", "started_at": T0 + at}
        ),
        codex(at, "turn_context", {"type": "x", "model": model}),
    ]


def codex_count(
    at: float, total: tuple[int, int, int], last: tuple[int, int, int]
) -> dict[str, Any]:
    def block(values: tuple[int, int, int]) -> dict[str, int]:
        return dict(
            zip(("input_tokens", "cached_input_tokens", "output_tokens"), values, strict=True)
        )

    return codex(
        at,
        "event_msg",
        {
            "type": "token_count",
            "info": {"total_token_usage": block(total), "last_token_usage": block(last)},
        },
    )


def codex_done(at: float, milliseconds: int) -> dict[str, Any]:
    return codex(at, "event_msg", {"type": "task_complete", "duration_ms": milliseconds})


THREAD = "01a29967-623a-7db0-9607-ed2924154850"
CHILD = "01a29967-8361-73d3-81dc-365c6cb70176"
GRANDCHILD = "01a29967-83e7-7332-b1c3-3d74f76b38e3"
SEGMENT = "01a29a20-8a65-7b01-bf81-4b6bc8c547c6"


def rollout(home: Path, name: str, records: list[dict[str, Any]]) -> Path:
    return write(home / "sessions" / "2026" / "12" / "11" / f"rollout-{name}.jsonl", records)


def test_codex_counts_are_deltas_of_a_running_total(tmp_path: Path) -> None:
    path = write(
        tmp_path / "r.jsonl",
        [
            codex_meta(THREAD),
            *codex_turn(0),
            codex_count(5, (1000, 800, 10), (1000, 800, 10)),
            codex_count(6, (1000, 800, 10), (1000, 800, 10)),  # restated, not a call
            codex_count(9, (2500, 2100, 30), (1500, 1300, 20)),
            codex_done(10, 10_000),
        ],
    )
    figures = totals(measure_file(path, "codex").rows)[(ROOT, ASTRA)]
    assert figures["calls"] == 2
    # Codex's input already includes the cached part.
    assert (figures["input_tokens"], figures["cache_read_tokens"]) == (2500, 2100)
    assert figures["output_tokens"] == 30
    assert figures["worked_ms"] == 10_000


def test_a_codex_file_that_opens_on_a_carried_total_counts_only_its_own_call(
    tmp_path: Path,
) -> None:
    path = write(
        tmp_path / "r.jsonl",
        [codex_meta(THREAD), *codex_turn(0), codex_count(5, (90_000, 0, 900), (500, 0, 5))],
    )
    assert totals(measure_file(path, "codex").rows)[(ROOT, ASTRA)]["input_tokens"] == 500


def test_a_codex_model_change_is_credited_to_each_model(tmp_path: Path) -> None:
    path = write(
        tmp_path / "r.jsonl",
        [
            codex_meta(THREAD),
            *codex_turn(0, "gpt-6.2-astra"),
            codex_count(5, (100, 0, 1), (100, 0, 1)),
            codex_done(6, 6_000),
            *codex_turn(20),
            codex_count(25, (300, 0, 3), (200, 0, 2)),
            codex_done(26, 6_000),
        ],
    )
    figures = totals(measure_file(path, "codex").rows)
    assert figures[(ROOT, "gpt-6.2-astra")]["input_tokens"] == 100
    assert figures[(ROOT, ASTRA)]["input_tokens"] == 200
    assert {key[1]: value["worked_ms"] for key, value in figures.items()} == {
        "gpt-6.2-astra": 6_000,
        ASTRA: 6_000,
    }


def test_turns_a_codex_subagent_inherited_are_not_its_working_time(tmp_path: Path) -> None:
    path = write(
        tmp_path / "r.jsonl",
        [
            codex_meta(CHILD, parent_thread_id=THREAD),
            # Restamped at the fork, still stating when the parent ran it.
            codex(3600, "event_msg", {"type": "task_started", "turn_id": "p", "started_at": T0}),
            codex(3600, "turn_context", {"model": ASTRA}),
            codex_done(3600, 787_000),
            *codex_turn(3601),
            codex_count(3605, (100, 0, 1), (100, 0, 1)),
            codex_done(3606, 5_000),
        ],
    )
    figures = totals(measure_file(path, "codex", scope=SUBAGENT).rows)[(SUBAGENT, ASTRA)]
    assert figures["worked_ms"] == 5_000


def test_the_codex_catalog_gathers_segments_and_every_generation_of_subagent(
    tmp_path: Path,
) -> None:
    rollout(tmp_path, f"2026-12-11T10-20-19-{THREAD}", [codex_meta(THREAD)])
    rollout(tmp_path, f"2026-12-11T11-20-19-{THREAD}_{SEGMENT}", [codex_meta(THREAD)])
    # The current shape names the root outright; the older one names only a parent.
    rollout(
        tmp_path,
        f"2026-12-11T10-21-00-{CHILD}",
        [codex_meta(CHILD, parent_thread_id=THREAD, session_id=THREAD)],
    )
    catalog = CodexCatalog()
    catalog.refresh(tmp_path)
    rollout(
        tmp_path,
        f"2026-12-11T10-22-00-{GRANDCHILD}",
        [codex_meta(GRANDCHILD, parent_thread_id=CHILD)],
    )
    catalog._listed.clear()  # a coarse directory clock must not decide this test
    catalog.refresh(tmp_path)

    assert Counter(scope for _, scope in catalog.files(THREAD)) == {ROOT: 2, SUBAGENT: 2}
    assert catalog.is_child(CHILD) and catalog.is_child(GRANDCHILD)
    assert not catalog.is_child(THREAD)


# --- the other harnesses --------------------------------------------------------------


def test_pi_and_omp_input_is_made_whole(tmp_path: Path) -> None:
    def message(at: float, role: str, **extra: Any) -> dict[str, Any]:
        return {
            "type": "message",
            "id": f"e{at}",
            "timestamp": stamp(at),
            "message": {"role": role, **extra},
        }

    usage = {"input": 4, "output": 9, "cacheRead": 200, "cacheWrite": 50, "reasoningTokens": 3}
    path = write(
        tmp_path / "s.jsonl",
        [
            message(0, "user"),
            message(4, "assistant", model="m", usage=usage, stopReason="toolUse"),
            message(6, "toolResult"),
            message(9, "assistant", model="m", usage=usage, stopReason="stop"),
        ],
    )
    for backend in ("omp", "pi"):
        figures = totals(measure_file(path, backend).rows)[(ROOT, "m")]
        assert figures == Counter(
            calls=2,
            input_tokens=508,
            cache_read_tokens=400,
            cache_write_tokens=100,
            output_tokens=18,
            reasoning_tokens=6,
            worked_ms=9_000,
        )


def test_antigravity_input_is_made_whole(tmp_path: Path) -> None:
    path = write(
        tmp_path / "t.jsonl",
        [
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "created_at": stamp(0),
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "status": "DONE",
                "created_at": stamp(8),
                "model": "gemini-4-neon-high",
                "input_tokens": 2181,
                "cache_read_tokens": 6911,
                "output_tokens": 70,
                "content": "done",
            },
        ],
    )
    figures = totals(measure_file(path, "agy").rows)[(ROOT, "gemini-4-neon-high")]
    assert (figures["input_tokens"], figures["cache_read_tokens"]) == (9092, 6911)
    assert figures["worked_ms"] == 8_000


def test_opencode_is_read_per_message_from_its_store(tmp_path: Path) -> None:
    database = tmp_path / "opencode.db"
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE session (id TEXT, time_updated INT)")
        db.execute("CREATE TABLE message (id TEXT, session_id TEXT, time_created INT, data TEXT)")
        db.execute("INSERT INTO session VALUES ('ses', 7)")
        for index, hour in enumerate((0, 1)):
            created = (T0 + hour * 3600) * 1000
            data = {
                "role": "assistant",
                "modelID": "m",
                "tokens": {
                    "input": 48,
                    "output": 7,
                    "reasoning": 2,
                    "cache": {"read": 900, "write": 1},
                },
                "time": {"created": created, "completed": created + 1500},
            }
            db.execute(
                "INSERT INTO message VALUES (?,?,?,?)", (index, "ses", created, json.dumps(data))
            )
        db.execute("INSERT INTO message VALUES ('u','ses',0,'{\"role\":\"user\"}')")
    found = opencode_store.usage_messages(database, "ses")
    assert found is not None
    assert found[0] == "7:3"
    rows = opencode_rows(found[1])
    assert [row[1] for row in rows] == [T0, T0 + 3600]
    assert totals(rows)[(ROOT, "m")] == Counter(
        calls=2,
        input_tokens=1898,
        cache_read_tokens=1800,
        cache_write_tokens=2,
        output_tokens=18,
        reasoning_tokens=4,
        worked_ms=3_000,
    )
    assert opencode_store.usage_messages(database, "other") is None


# --- resuming a read ------------------------------------------------------------------


def _mixed_claude() -> list[dict[str, Any]]:
    return [
        prompt(0),
        reply(10, "m1", out=1),
        reply(11, "m1", out=40),
        tool_result(700),
        reply(1500, "m2", model="claude-fable-5-2"),
        reply(1501, "s1", isSidechain=True),
        reply(1502, "m3", stop="end_turn"),
        turn_duration(1503, 1_400_000),
        prompt(4000),
        reply(4005, "m4"),
    ]


def _mixed_codex() -> list[dict[str, Any]]:
    return [
        codex_meta(THREAD),
        *codex_turn(0),
        codex_count(5, (1000, 800, 10), (1000, 800, 10)),
        codex_count(6, (1000, 800, 10), (1000, 800, 10)),
        codex_done(10, 9_000),
        *codex_turn(3700, "gpt-6.2-astra"),
        codex_count(3705, (1600, 900, 12), (600, 100, 2)),
    ]


@pytest.mark.parametrize(
    ("backend", "records"), [("claude", _mixed_claude()), ("codex", _mixed_codex())]
)
def test_reading_record_by_record_adds_up_to_reading_at_once(
    tmp_path: Path, backend: str, records: list[dict[str, Any]]
) -> None:
    whole = measure_file(write(tmp_path / "whole.jsonl", records), backend)
    growing = tmp_path / "growing.jsonl"
    rows: list[list[Any]] = []
    cursor: dict[str, Any] | None = None
    for index, record in enumerate(records):
        write(growing, [record])
        step = measure_file(growing, backend, cursor=cursor)
        assert step.replace is (index == 0)
        rows += step.rows
        # As it is stored.
        cursor = json.loads(json.dumps(step.cursor))
    assert totals(rows) == totals(whole.rows)
    assert measure_file(growing, backend, cursor=cursor).rows == []


def test_a_record_still_being_written_waits_for_its_end(tmp_path: Path) -> None:
    path = write(tmp_path / "c.jsonl", [prompt(0), reply(5, "m1")])
    line = json.dumps(reply(9, "m2"), separators=(",", ":")).encode() + b"\n"
    with path.open("ab") as handle:
        handle.write(line[:40])
    first = measure_file(path, "claude")
    assert totals(first.rows)[(ROOT, OPUS)]["calls"] == 1
    with path.open("ab") as handle:
        handle.write(line[40:])
    second = measure_file(path, "claude", cursor=first.cursor)
    assert totals(second.rows)[(ROOT, OPUS)]["calls"] == 1


@pytest.mark.parametrize("shorter", [True, False])
def test_a_rewritten_file_is_read_again_from_the_start(tmp_path: Path, shorter: bool) -> None:
    path = write(tmp_path / "c.jsonl", [prompt(0), reply(5, "m1"), reply(6, "m2")])
    first = measure_file(path, "claude")
    path.unlink()
    write(path, [prompt(1 if not shorter else 0)] + [reply(5, "x")] * (1 if shorter else 9))
    again = measure_file(path, "claude", cursor=first.cursor)
    assert again.replace
    assert totals(again.rows)[(ROOT, OPUS)]["calls"] == 1


# --- the index ------------------------------------------------------------------------


class Rig:
    """A real history index, a real usage index, and the transcripts they describe."""

    def __init__(self, tmp_path: Path) -> None:
        self.home = tmp_path
        self.database = tmp_path / "mux.db"
        self.history = HistoryIndex(self.database)
        self.store = UsageIndexStore(self.database)
        self.load: tuple[float | None, float | None] = (10.0, 50.0)
        self.indexer = UsageIndexer(self.store, self.history, host_load=self._host_load)

    async def _host_load(self) -> tuple[float | None, float | None]:
        return self.load

    async def add(
        self,
        run: str,
        native: str,
        path: Path,
        *,
        backend: str = "claude",
        project: str = "alpha",
        ended: bool = True,
        external: bool = False,
    ) -> None:
        record = SessionRecord(
            run,
            f"{backend}-{run}",
            project,
            cast(Any, backend),
            native,
            str(self.home),
            "x.exe",
            [],
        )
        record.project_label = project.title()
        await self.history.session_started(record, str(path))
        self.sql(
            "UPDATE history SET spawned_at=?,exited_at=?,external=?,transcript_path=? WHERE id=?",
            T0,
            T0 + 7200 if ended else None,
            int(external),
            str(path),
            run,
        )

    def sql(self, statement: str, *arguments: Any) -> list[Any]:
        db = sqlite3.connect(self.database, timeout=10)
        try:
            with db:
                return db.execute(statement, arguments).fetchall()
        finally:
            db.close()

    async def report(self, **values: Any) -> dict[str, Any]:
        return await self.store.report(usage_query({"until": T0 + 90 * 86400, **values}))

    def close(self) -> None:
        self.indexer.close()
        self.history.close()


@pytest.fixture
def rig(tmp_path: Path) -> Any:
    made = Rig(tmp_path)
    yield made
    made.close()


async def test_a_pass_measures_history_and_corrects_its_totals(rig: Rig) -> None:
    root = write(
        rig.home / "p" / "one.jsonl", [prompt(0), reply(5, "m1"), reply(5, "m1"), reply(9, "m2")]
    )
    write(
        rig.home / "p" / "one" / "subagents" / "agent-a.jsonl", [reply(6, "s1", isSidechain=True)]
    )
    await rig.add("run-1", "one", root)
    rig.sql("UPDATE history SET tokens_in=999999, tokens_out=1")

    assert await rig.indexer.run_pass() is False

    report = await rig.report()
    assert report["coverage"] == {
        "complete": True,
        "sessions_in_window": 1,
        "still_being_read": 0,
        "without_a_transcript": 0,
    }
    figures = report["totals"]
    assert (figures["sessions"], figures["model_calls"]) == (1, 3)
    assert figures["input_tokens"] == 3 * 112
    assert figures["new_input_tokens"] == 3 * 12
    assert figures["total_tokens"] == 3 * 117
    assert figures["of_which_subagents"]["model_calls"] == 1
    # The row states what the conversation itself spent, as a live record does.
    assert rig.sql(
        "SELECT tokens_in,tokens_out,tokens_cache_read,tokens_cache_write FROM history"
    ) == [(2 * 112, 10, 200, 20)]


async def test_a_running_session_is_followed_and_its_row_left_to_it(rig: Rig) -> None:
    path = write(rig.home / "one.jsonl", [prompt(0), reply(5, "m1")])
    await rig.add("run-1", "one", path, ended=False)
    rig.sql("UPDATE history SET tokens_in=5")
    await rig.indexer.run_pass()
    first = rig.indexer.bytes_read
    write(path, [reply(9, "m2")])

    assert await rig.indexer.refresh_running()

    assert (await rig.report())["totals"]["model_calls"] == 2
    assert rig.indexer.bytes_read - first < first, "only the appended record is read"
    assert rig.sql("SELECT tokens_in FROM history") == [(5,)]

    # It ends: the next pass reads what is left and corrects the row.
    rig.sql("UPDATE history SET exited_at=?", time.time() + 60)
    await rig.indexer.run_pass()
    assert rig.sql("SELECT tokens_in FROM history") == [(224,)]


async def test_a_resumed_conversation_counts_once(rig: Rig) -> None:
    path = write(rig.home / "one.jsonl", [prompt(0), reply(5, "m1")])
    await rig.add("run-1", "one", path)
    await rig.add("run-2", "one", path, external=True)
    await rig.indexer.run_pass()
    report = await rig.report()
    assert (report["totals"]["sessions"], report["totals"]["model_calls"]) == (1, 1)
    assert "not_included" not in report, "one pane swe-mux ran makes it swe-mux's"


async def test_a_moved_transcript_keeps_its_place(rig: Rig) -> None:
    path = write(rig.home / "a" / "one.jsonl", [prompt(0), reply(5, "m1")])
    await rig.add("run-1", "one", path, ended=False)
    await rig.indexer.run_pass()
    moved = rig.home / "b" / "one.jsonl"
    moved.parent.mkdir()
    path.rename(moved)
    rig.sql("UPDATE history SET transcript_path=?", str(moved))
    write(moved, [reply(9, "m2")])
    await rig.indexer.run_pass()
    assert (await rig.report())["totals"]["model_calls"] == 2


async def test_a_codex_subagent_counts_under_its_root_only(rig: Rig) -> None:
    turn = [*codex_turn(0), codex_count(5, (100, 40, 1), (100, 40, 1)), codex_done(6, 6_000)]
    root = rollout(rig.home, f"2026-12-11T10-20-19-{THREAD}", [codex_meta(THREAD), *turn])
    child = rollout(
        rig.home,
        f"2026-12-11T10-21-00-{CHILD}",
        [codex_meta(CHILD, parent_thread_id=THREAD, session_id=THREAD), *turn],
    )
    await rig.add("run-1", THREAD, root, backend="codex")
    await rig.add("run-2", CHILD, child, backend="codex", external=True)
    await rig.indexer.run_pass()
    figures = (await rig.report(include_external=True))["totals"]
    assert (figures["sessions"], figures["model_calls"]) == (1, 2)
    assert figures["of_which_subagents"] == {
        "model_calls": 1,
        "total_tokens": 101,
        "agent_hours": 0.0,
    }
    assert rig.sql("SELECT tokens_in,tokens_cache_read FROM history WHERE id='run-1'") == [
        (100, 40)
    ]


async def test_usage_survives_the_transcript_and_not_the_history_entry(rig: Rig) -> None:
    path = write(rig.home / "one.jsonl", [prompt(0), reply(5, "m1")])
    await rig.add("run-1", "one", path)
    await rig.indexer.run_pass()
    path.unlink()
    rig.sql("UPDATE history SET exited_at=?", time.time() + 60)
    await rig.indexer.run_pass()
    assert (await rig.report())["totals"]["model_calls"] == 1

    rig.sql("DELETE FROM history")
    assert await rig.store.forget_deleted() == 1
    assert rig.sql("SELECT count(*) FROM usage_hours") == [(0,)]


async def test_a_large_backlog_file_is_read_in_steps(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(usage_indexer, "CALL_BYTES", 300)
    path = write(rig.home / "one.jsonl", [prompt(0), *(reply(i, f"m{i}") for i in range(1, 9))])
    await rig.add("run-1", "one", path)
    await rig.indexer.run_pass()
    assert (await rig.report())["totals"]["model_calls"] == 8
    assert rig.indexer.local_calls > 4


async def test_a_busy_host_holds_the_backlog_and_not_running_sessions(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, ended in (("old", True), ("now", False)):
        path = write(rig.home / f"{name}.jsonl", [prompt(0), reply(5, name)])
        await rig.add(f"run-{name}", name, path, ended=ended)
    rig.load = (97.0, 50.0)
    assert await rig.indexer.run_pass() is False
    assert rig.indexer.status()["waiting_for_quiet_host"] is True
    report = await rig.report()
    assert report["totals"]["model_calls"] == 1
    assert report["coverage"]["still_being_read"] == 1

    # A host that never goes quiet is read anyway, after the longest wait.
    monkeypatch.setattr(usage_indexer, "HOST_MAX_DEFERRAL_SECONDS", 0.0)
    await rig.indexer.run_pass()
    assert (await rig.report())["totals"]["model_calls"] == 2

    rig.load = (10.0, 50.0)
    rig.sql("UPDATE history SET exited_at=? WHERE id='run-now'", time.time() + 60)
    await rig.indexer.run_pass()
    assert rig.indexer.status()["waiting_for_quiet_host"] is False


async def test_an_unreadable_conversation_does_not_stop_the_pass(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    good = write(rig.home / "good.jsonl", [prompt(0), reply(5, "m1")])
    await rig.add("run-1", "bad", rig.home / "bad.jsonl")
    await rig.add("run-2", "good", good)
    real = UsageMeasurer.measure

    def measure(self: UsageMeasurer, request: Any) -> dict[str, Any]:
        if request["native_id"] == "bad":
            raise PermissionError("held")
        return real(self, request)

    monkeypatch.setattr(UsageMeasurer, "measure", measure)
    await rig.indexer.run_pass()
    assert rig.indexer.failures == 1
    report = await rig.report()
    assert report["totals"]["model_calls"] == 1
    assert report["coverage"]["complete"] is False, "the one that failed is still owed"


async def test_the_worker_measures_what_this_process_does(rig: Rig, tmp_path: Path) -> None:
    assert isinstance(SERVICES[usage_indexer.USAGE_SERVICE](), UsageService)
    path = write(rig.home / "one.jsonl", _mixed_claude())
    await rig.add("run-1", "one", path)
    async with hosting(tmp_path / "worker") as host:
        rig.indexer.attach_worker(host)
        await rig.indexer.run_pass()
    assert (rig.indexer.remote_calls, rig.indexer.local_calls) == (1, 0)
    local = UsageMeasurer().measure(
        {
            "backend": "claude",
            "native_id": "one",
            "path": str(path),
            "files": {},
            "max_bytes": 10**9,
        }
    )
    stored = rig.sql(
        f"SELECT scope,hour,model,{','.join(MEASURES)} FROM usage_hours ORDER BY 1,2,3"
    )
    assert [list(row) for row in stored] == local["files"][0]["rows"]


async def test_nothing_is_read_here_while_the_worker_restarts(rig: Rig) -> None:
    class Away:
        enabled = True
        ready = False

    await rig.add("run-1", "one", write(rig.home / "one.jsonl", [prompt(0), reply(5, "m1")]))
    rig.indexer.attach_worker(Away())
    assert await rig.indexer.run_pass() is False
    assert rig.indexer.conversations_read == 0


# --- the report -----------------------------------------------------------------------


async def _fleet(rig: Rig) -> None:
    await rig.add(
        "run-1",
        "one",
        write(rig.home / "one.jsonl", [prompt(0), reply(5, "a1"), reply(90_000, "a2")]),
    )
    await rig.add(
        "run-2",
        "two",
        write(rig.home / "two.jsonl", [prompt(0), reply(5, "b1", model="claude-opus-5-6")]),
        project="beta",
    )
    await rig.add(
        "run-3",
        "three",
        write(rig.home / "three.jsonl", [prompt(0), reply(5, "c1")]),
        external=True,
    )
    await rig.indexer.run_pass()


async def test_the_report_groups_filters_and_says_what_it_left_out(rig: Rig) -> None:
    await _fleet(rig)
    report = await rig.report()
    assert report["totals"]["sessions"] == 2
    assert report["not_included"]["sessions_run_outside_swe_mux"] == 1
    assert {line["model"]: line["model_calls"] for line in report["groups"]} == {
        OPUS: 2,
        "claude-opus-5-6": 1,
    }
    assert (await rig.report(include_external=True))["totals"]["sessions"] == 3
    assert (await rig.report(model="opus 5-6"))["totals"]["sessions"] == 1
    assert {
        line["project"]: line["sessions"]
        for line in (await rig.report(group_by="project"))["groups"]
    } == {"Alpha": 1, "Beta": 1}
    sessions = await rig.report(group_by="session", limit=1)
    assert [line["session_id"] for line in sessions["groups"]] == ["run-1"]
    assert sessions["groups_omitted"] == 1
    assert sessions["totals"]["sessions"] == 2, "a cut breakdown never cuts the totals"
    assert len((await rig.report(group_by="day", model=OPUS))["groups"]) == 2


async def test_a_window_cuts_inside_a_conversation(rig: Rig) -> None:
    await _fleet(rig)
    late = await rig.report(since=T0 + 86_400)
    assert (late["totals"]["sessions"], late["totals"]["model_calls"]) == (1, 1)
    early = await rig.report(until=T0 + 3600)
    assert early["totals"]["model_calls"] == 2


async def test_a_model_nobody_used_names_the_ones_there_are(rig: Rig) -> None:
    await _fleet(rig)
    report = await rig.report(model="gemini")
    assert report["totals"]["sessions"] == 0
    assert report["known_models"] == [OPUS, "claude-opus-5-6"]


async def test_a_report_over_unread_sessions_says_it_is_too_low(rig: Rig) -> None:
    await rig.add("run-1", "one", write(rig.home / "one.jsonl", [prompt(0), reply(5, "m1")]))
    coverage = (await rig.report())["coverage"]
    assert coverage["complete"] is False
    assert coverage["still_being_read"] == 1
    assert "too low" in coverage["warning"]


@pytest.mark.parametrize(
    ("asked", "model", "expected"),
    [
        ("", OPUS, True),
        ("astra 6-3", ASTRA, True),
        ("gpt-6.3-astra", ASTRA, True),
        ("opus 5.5", OPUS, True),
        ("opus 5-5", "claude-opus-5-6", False),
        ("Opus", "claude-opus-5-6", True),
        ("sonnet", OPUS, False),
    ],
)
def test_a_model_is_matched_the_way_a_person_names_it(
    asked: str, model: str, expected: bool
) -> None:
    assert model_matches(asked, model) is expected


def test_moments_are_read_the_way_an_agent_writes_them() -> None:
    now = 1_797_000_000.0
    assert parse_moment("7d", "since", now=now) == now - 7 * 86400
    assert parse_moment("24h", "since", now=now) == now - 86400
    assert parse_moment(str(now), "since", now=now) == now
    assert parse_moment("2026-12-11", "since", now=now) == datetime(2026, 12, 11).timestamp()
    assert parse_moment("2026-12-11T00:00:00Z", "since", now=now) == (
        datetime(2026, 12, 11, tzinfo=UTC).timestamp()
    )
    assert parse_moment("", "since", now=now) is None
    for bad in ("last week", True, "12", ["7d"]):
        with pytest.raises(ValueError, match="since must be"):
            parse_moment(bad, "since", now=now)


@pytest.mark.parametrize(
    "values",
    [
        {"group_by": "colour"},
        {"backend": "shell"},
        {"limit": "many"},
        {"since": "2026-12-12", "until": "2026-12-11"},
    ],
)
def test_a_query_that_cannot_be_answered_is_refused(values: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        usage_query(values)


# --- the agent tool -------------------------------------------------------------------


class _Projects:
    def __init__(self) -> None:
        from types import SimpleNamespace

        self.projects = {
            name: SimpleNamespace(id=name, name=name.title(), root=f"C:/{name}", deleted_at=None)
            for name in ("alpha", "beta")
        }


def _service(rig: Rig | None) -> tuple[McpService, Any]:
    from types import SimpleNamespace

    caller = SimpleNamespace(
        record=SimpleNamespace(id="me", project_id="alpha", project_scope_id="")
    )
    service = McpService(
        SimpleNamespace(sessions={}),
        rig.history if rig else None,
        projects=_Projects(),
        usage_indexer=rig.indexer if rig else None,
    )
    return service, caller


async def test_the_tool_covers_every_project_unless_one_is_named(rig: Rig) -> None:
    await _fleet(rig)
    service, caller = _service(rig)
    window = {"until": T0 + 90 * 86400}
    everything = await service.usage_report(caller, {**window, "group_by": "session"})
    assert everything["totals"]["sessions"] == 2
    assert everything["project_scope"] == "fleet"
    assert {line["name"] for line in everything["groups"]} == {"claude-run-1", "claude-run-2"}
    assert (await service.usage_report(caller, {**window, "project": "Beta"}))["models"] == [
        OPUS,
        "claude-opus-5-6",
    ]
    own = await service.usage_report(caller, {**window, "project": "self"})
    assert [line["model"] for line in own["groups"]] == [OPUS]


async def test_the_tool_without_its_index_is_unavailable_rather_than_zero() -> None:
    service, caller = _service(None)
    with pytest.raises(QueueError):
        await service.usage_report(caller, {})


def test_every_harness_that_reports_usage_is_measured() -> None:
    """A new harness left out would be missing from every total with nothing saying so."""
    assert set(MEASURED_BACKENDS) == {
        name for name, harness in HARNESSES.items() if harness.measurement_source != "none"
    }


def test_the_default_query_is_all_time_by_model() -> None:
    query = usage_query({}, now=1_797_000_000.0)
    assert query == UsageQuery(until=1_797_000_000.0)
