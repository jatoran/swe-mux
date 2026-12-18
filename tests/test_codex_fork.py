"""Forking a Codex conversation through its app server (`codex_fork.py`).

Two halves: where a cut is offered, which is a question about a rollout, and the request
itself, made of a script run by this interpreter so the process, the pipes and the exit
are real. What the script answers is what codex-cli 0.178.0 answered (2026-12-18),
including that a paginated fork holds a reference to its parent rather than its messages.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import psutil
import pytest

from swe_mux import codex_fork, codex_history
from swe_mux.adapters.codex import CodexAdapter
from swe_mux.cli_version import CliVersion
from swe_mux.conversation_index import snapshot
from swe_mux.harness import branch_strategy, branches_from_message, branches_whole
from swe_mux.transcript_fork import ForkOutcome, ForkRefused
from swe_mux.transcript_view import conversation_cut_points, latest_cut

from .support.codex_transcript import (
    THREAD,
    event,
    finished,
    meta,
    mid_turn,
    opened,
    said,
    write_rollout,
)

FORK = "01a28a4c-c08e-70f2-8aad-a979cf07d2d7"

SERVER = """
import json, os, subprocess, sys
from pathlib import Path

mode, record, source = sys.argv[1], sys.argv[2], Path(sys.argv[3])
assert sys.argv[4:] == ["app-server"], sys.argv
if mode == "leaves-a-child":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    Path(record + ".child").write_text(str(child.pid))
turns, end = [], 0
for line in source.read_bytes().splitlines(keepends=True):
    payload = json.loads(line)["payload"]
    if payload.get("type") == "task_started":
        turns.append([payload["turn_id"], end, False])
    end += len(line)
    if payload.get("type") in {"task_complete", "turn_aborted"}:
        turns[-1][2] = True
for line in sys.stdin:
    request = json.loads(line)
    with open(record, "a", encoding="utf-8") as out:
        out.write(json.dumps({**request, "home": os.environ.get("CODEX_HOME")}) + "\\n")
    def reply(**body):
        sys.stdout.write(json.dumps({"id": request["id"], **body}) + "\\n")
        sys.stdout.flush()
    if request["method"] == "initialized":
        continue
    if request["method"] == "initialize":
        reply(result={"userAgent": "codex"})
        continue
    if mode == "no-such-method":
        reply(error={"code": -32601, "message": "Method not found"})
        continue
    params, named = request["params"], request["params"].get("lastTurnId")
    boundary, aborted = end, not turns[-1][2]
    if named and mode != "ignores-point":
        position = [turn[0] for turn in turns].index(named)
        assert turns[position][2], "identifies an in-progress turn"
        aborted = False
        boundary = turns[position + 1][1] if position + 1 < len(turns) else end
    written = source.with_name("rollout-2026-12-18T11-39-46-@FORK@.jsonl")
    parent = params["threadId"] if mode != "wrong-parent" else "somebody-else"
    rows = [{"type": "session_meta", "payload": {"id": "@FORK@", "forked_from_id": parent,
             "history_base": {"thread_id": params["threadId"], "end_byte_offset": boundary}}}]
    if aborted:
        rows.append({"type": "event_msg",
                     "payload": {"type": "turn_aborted", "turn_id": turns[-1][0]}})
    if mode != "never-writes":
        written.write_bytes(b"".join(json.dumps(row).encode() + b"\\n" for row in rows))
    sys.stdout.write(json.dumps({"method": "thread/started", "params": {}}) + "\\n")
    reply(result={"thread": {"id": "@FORK@", "path": str(written)}})
""".replace("@FORK@", FORK)


class Codex:
    """A Codex home with one conversation in it, and the app server that forks it."""

    def __init__(self, tmp_path: Path, mode: str = "forks") -> None:
        self.home = tmp_path / "codex-home"
        self.source = write_rollout(self.home)
        self.cwd = tmp_path
        self.record = tmp_path / "requests.jsonl"
        script = tmp_path / "server.py"
        script.write_text(SERVER, encoding="utf-8")
        self.adapter = CodexAdapter(
            "codex",
            data_home_resolver=lambda: self.home,
            command_resolver=lambda _name: (
                sys.executable,
                (str(script), mode, str(self.record), str(self.source)),
            ),
        )

    def fork(self, cut: int | None) -> ForkOutcome:
        return self.adapter.fork_conversation(THREAD, self.source, cut, self.cwd)

    def ends(self) -> dict[str, int]:
        """Where each message a fork may be cut after ends, by its words."""
        reading = snapshot(self.source, "codex", THREAD)
        texts = {m["message_id"]: m["text"] for m in reading.live_messages or ()}
        points = conversation_cut_points(self.source, "codex", native_id=THREAD) or []
        return {texts[p.message_id]: p.source_end for p in points if not p.refusal}

    def request(self) -> dict[str, Any]:
        rows = [json.loads(line) for line in self.record.read_text("utf-8").splitlines()]
        return next(row for row in rows if row["method"] == "thread/fork")


@pytest.fixture(autouse=True)
def version(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """The Codex version the probe reports."""
    reported = {"version": "codex-cli 0.178.0"}
    monkeypatch.setattr(
        codex_fork.cli_version,
        "probe",
        lambda executable: CliVersion(f"C:/bin/{executable}.exe", 0, reported["version"]),
    )
    return reported


# --------------------------------------------------------------------------- #
# Where a cut is offered
# --------------------------------------------------------------------------- #


def _offered(path: Path) -> list[tuple[str, str | None]]:
    points = conversation_cut_points(path, "codex", native_id=THREAD)
    assert points is not None
    reading = snapshot(path, "codex", THREAD)
    texts = {m["message_id"]: m["text"] for m in reading.live_messages or ()}
    return [(texts[point.message_id], point.refusal) for point in points]


def test_codex_offers_a_point_and_can_also_be_copied_whole() -> None:
    assert branch_strategy("codex") == "app_server_fork"
    assert branches_from_message("codex") and branches_whole("codex")
    # Claude is cut by mux and Antigravity copies a running turn without saying so.
    assert not branches_whole("claude") and not branches_whole("agy")


def test_a_cut_is_offered_only_after_the_last_thing_said_in_a_finished_turn(
    tmp_path: Path,
) -> None:
    assert _offered(write_rollout(tmp_path)) == [
        ("Find the bug", "turn_unfinished"),
        ("Looking.", "turn_unfinished"),
        ("It is in the parser.", None),
        ("Fix it", "turn_unfinished"),
        ("Fixed.", None),
        ("Now branch yourself", "turn_unfinished"),
        ("Branching.", "turn_unfinished"),
    ]


def test_an_interrupted_turn_is_over(tmp_path: Path) -> None:
    # Codex never says such a turn completed, and the session is idle all the same.
    stopped = [*mid_turn(), event("turn_aborted", turn_id="turn-3", reason="interrupted")]
    assert _offered(write_rollout(tmp_path, stopped))[-1] == ("Branching.", None)


def test_a_rolled_back_turn_is_not_offered(tmp_path: Path) -> None:
    records = [
        meta(),
        *opened("turn-1", "One"),
        *said("First."),
        *finished("turn-1"),
        *opened("turn-2", "Two"),
        *said("Second."),
        *finished("turn-2"),
        event("thread_rolled_back", num_turns=1),
    ]
    assert _offered(write_rollout(tmp_path, records)) == [
        ("One", "turn_unfinished"),
        ("First.", None),
    ]


def test_the_newest_cut_is_the_newest_finished_turn(tmp_path: Path) -> None:
    newest = latest_cut(snapshot(write_rollout(tmp_path), "codex", THREAD))
    assert newest is not None and newest[1] is not None
    assert newest[0] == newest[1].source_end
    assert newest[1].role == "assistant"


# --------------------------------------------------------------------------- #
# The request, and what came back
# --------------------------------------------------------------------------- #


def test_a_fork_after_a_message_names_the_turn_it_is_in(tmp_path: Path) -> None:
    codex = Codex(tmp_path)
    before = codex.source.read_bytes()

    made = codex.fork(codex.ends()["It is in the parser."])

    assert made.conversation_id == FORK
    request = codex.request()
    assert request["params"] == {
        "threadId": THREAD,
        "cwd": str(tmp_path),
        "excludeTurns": True,
        # Without it a conversation with an active goal starts working in the server.
        "deferGoalContinuation": True,
        "lastTurnId": "turn-1",
    }
    assert request["home"] == str(codex.home)
    assert codex.source.read_bytes() == before
    inherited = snapshot(made.path, "codex", FORK)
    assert [m["text"] for m in inherited.live_messages or ()][-1] == "It is in the parser."


def test_a_fork_of_a_running_conversation_keeps_the_turn_it_is_in(tmp_path: Path) -> None:
    codex = Codex(tmp_path)

    made = codex.fork(None)

    assert "lastTurnId" not in codex.request()["params"]
    # The interrupted turn is over in the copy, so the copy can be branched in its turn.
    inherited = [m["text"] for m in snapshot(made.path, "codex", FORK).live_messages or ()]
    assert inherited[-1] == "Branching."
    points = conversation_cut_points(made.path, "codex", native_id=FORK) or []
    assert points[-1].refusal is None


def test_a_cut_inside_the_running_turn_is_refused_before_codex_is_started(tmp_path: Path) -> None:
    codex = Codex(tmp_path)
    with pytest.raises(ForkRefused) as refused:
        codex.fork(codex.source.stat().st_size)
    assert refused.value.code == "turn_unfinished"
    assert not codex.record.exists()


@pytest.mark.parametrize(
    ("mode", "code"),
    [
        ("no-such-method", "fork_unavailable"),
        # A CLI that does not know the field copies everything and reports success.
        ("ignores-point", "fork_point_ignored"),
        ("wrong-parent", "fork_unverified"),
        ("never-writes", "fork_unverified"),
    ],
)
def test_a_copy_that_is_not_the_one_asked_for_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, code: str
) -> None:
    monkeypatch.setattr(codex_fork, "FILE_WAIT_SECONDS", 0.1)
    codex = Codex(tmp_path, mode)
    with pytest.raises(ForkRefused) as refused:
        codex.fork(codex.ends()["It is in the parser."])
    assert refused.value.code == code


def test_a_codex_too_old_to_fork_this_way_is_never_started(
    tmp_path: Path, version: dict[str, str]
) -> None:
    version["version"] = "codex-cli 0.145.9"
    codex = Codex(tmp_path)
    with pytest.raises(ForkRefused) as refused:
        codex.fork(None)
    assert refused.value.code == "cli_too_old"
    assert "0.146.0" in str(refused.value) and "0.145.9" in str(refused.value)
    assert not codex.record.exists()


def test_what_the_server_started_does_not_outlive_the_fork(tmp_path: Path) -> None:
    # Codex brings up every configured MCP server before it answers.
    codex = Codex(tmp_path, "leaves-a-child")
    codex.fork(None)
    child = int(codex.record.with_name(codex.record.name + ".child").read_text())
    _gone, alive = psutil.wait_procs(
        [psutil.Process(child)] if psutil.pid_exists(child) else [], timeout=5
    )
    assert not alive


def test_the_turns_of_a_fork_are_read_through_its_parent(tmp_path: Path) -> None:
    codex = Codex(tmp_path)
    made = codex.fork(codex.ends()["Fixed."])
    assert codex_history.metadata(made.path)["history_base"]["thread_id"] == THREAD
    assert [turn.turn_id for turn in codex_fork._turns(made.path)] == ["turn-1", "turn-2"]
