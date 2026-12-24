"""The ACP exchange behind a fork (`acp_fork.py`), against a real child process.

The server is a script run by this interpreter, so the pipes, the threads and the exit
are the real ones. Its replies are the shapes measured on agy 1.6.0 (2026-12-18).
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import psutil
import pytest

from swe_mux import fork_rpc
from swe_mux.acp_fork import request_fork
from swe_mux.transcript_fork import ForkRefused

SOURCE = "efa4f800-df43-47e9-9e0e-9344f4e65382"
FORK = "bd220de8-82a4-4590-9d19-cdb221016110"

SERVER = """
import json, os, sys, time

mode, record = sys.argv[1], sys.argv[2]
open(record + ".pid", "w").write(str(os.getpid()))
if mode == "dies":
    sys.stderr.write("not signed in\\n")
    sys.exit(3)
for line in sys.stdin:
    request = json.loads(line)
    with open(record, "a", encoding="utf-8") as out:
        out.write(line)
    def reply(**body):
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": request["id"], **body}) + "\\n")
        sys.stdout.flush()
    if request["method"] == "initialize":
        offered = {"fork": {}, "load": {}} if mode != "no-fork" else {"load": {}}
        reply(result={"agentCapabilities": {"sessionCapabilities": offered}})
        continue
    if mode == "silent":
        continue
    if mode == "refuses":
        reply(error={"code": -32602, "message": "has no step 999 to fork at"})
        continue
    sys.stdout.write("not json\\n")
    sys.stdout.write(json.dumps({"method": "session/update", "params": {}}) + "\\n")
    reply(result={"sessionId": request["params"]["sessionId"] if mode == "same-id" else "@FORK@"})
if mode == "ignores-eof":
    time.sleep(60)
""".replace("@FORK@", FORK)


class Server:
    def __init__(self, tmp_path: Path, mode: str) -> None:
        script = tmp_path / "server.py"
        script.write_text(SERVER, encoding="utf-8")
        self.record = tmp_path / "requests.jsonl"
        self.cwd = tmp_path
        self.argv = [sys.executable, str(script), mode, str(self.record)]

    def fork(self, *, timeout: float = 20.0) -> str:
        return request_fork(
            self.argv,
            cwd=self.cwd,
            conversation_id=SOURCE,
            meta={"point": "step-5"},
            timeout_seconds=timeout,
        )

    def requests(self) -> list[dict[str, object]]:
        return [json.loads(line) for line in self.record.read_text("utf-8").splitlines()]

    def running(self) -> bool:
        pid = int(self.record.with_name(self.record.name + ".pid").read_text())
        return psutil.pid_exists(pid)


def test_a_fork_is_asked_for_and_its_id_returned(tmp_path: Path) -> None:
    server = Server(tmp_path, "forks")

    assert server.fork() == FORK

    opening, request = server.requests()
    assert opening["method"] == "initialize"
    assert request["method"] == "session/fork"
    assert request["params"] == {
        "sessionId": SOURCE,
        "cwd": str(tmp_path),
        "mcpServers": [],
        "_meta": {"point": "step-5"},
    }
    assert not server.running()


@pytest.mark.parametrize(
    ("mode", "code", "says"),
    [
        ("no-fork", "fork_unavailable", "update it"),
        ("refuses", "fork_failed", "has no step 999"),
        ("dies", "fork_failed", "not signed in"),
        # Resuming the source's own id would put two writers on one conversation.
        ("same-id", "fork_failed", "did not return a new conversation"),
    ],
)
def test_a_server_that_will_not_fork_is_named(
    tmp_path: Path, mode: str, code: str, says: str
) -> None:
    server = Server(tmp_path, mode)

    with pytest.raises(ForkRefused) as refused:
        server.fork()

    assert refused.value.code == code
    assert says in str(refused.value)
    assert not server.running()


def test_a_server_without_the_capability_is_never_asked_to_fork(tmp_path: Path) -> None:
    server = Server(tmp_path, "no-fork")
    with pytest.raises(ForkRefused):
        server.fork()
    assert [request["method"] for request in server.requests()] == ["initialize"]


def test_a_server_that_never_answers_is_given_up_on_and_ended(tmp_path: Path) -> None:
    server = Server(tmp_path, "silent")

    with pytest.raises(ForkRefused) as refused:
        server.fork(timeout=3.0)

    assert refused.value.code == "fork_timed_out"
    assert not server.running()


def test_a_server_that_ignores_end_of_input_is_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fork_rpc, "EXIT_GRACE_SECONDS", 0.5)
    server = Server(tmp_path, "ignores-eof")
    started = time.monotonic()

    assert server.fork() == FORK

    assert not server.running()
    assert time.monotonic() - started < 30


class Lingering:
    """A process Windows is still taking down: it refuses a second kill, and is gone only
    once somebody has waited for it. A real one is in that state too briefly to test."""

    pid = 4_000_000

    def __init__(self) -> None:
        self.ended = False

    def is_running(self) -> bool:
        return not self.ended

    def kill(self) -> None:
        raise psutil.AccessDenied(self.pid)

    def wait(self, timeout: float | None = None) -> int:
        self.ended = True
        return 1


def test_a_process_the_server_left_behind_is_gone_when_the_cleanup_returns() -> None:
    left = Lingering()

    fork_rpc._end_survivors([left])  # type: ignore[list-item]

    assert not left.is_running()
