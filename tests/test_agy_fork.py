"""Branching an Antigravity conversation: where it may be cut, and what a fork is given.

agy makes the fork itself, so the fake here stands in for agy and nothing else: it copies
the steps of whole turns into a new database, as agy 1.6.0 was measured to do
(2026-12-18). Everything on mux's side of that line is the shipped code.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from swe_mux import acp_fork, agy_fork, session_resume
from swe_mux import app_keys as keys
from swe_mux.adapters import AgyAdapter
from swe_mux.agy_fork import read_cut, transcript_file
from swe_mux.cli_version import CliVersion
from swe_mux.harness import branch_strategy, branches_from_message
from swe_mux.routes import branch as branch_routes
from swe_mux.routes.branch import branch_session, session_branch_points
from swe_mux.transcript_fork import ForkRefused
from swe_mux.transcript_view import conversation_cut_points, parse_transcript, resolve_cut_offset

SOURCE = "efa4f800-df43-47e9-9e0e-9344f4e65382"


def user(step: int, text: str, minute: int) -> dict[str, Any]:
    return {
        "step_index": step,
        "source": "USER_EXPLICIT",
        "type": "USER_INPUT",
        "status": "DONE",
        "created_at": f"2026-12-18T10:{minute:02d}:00Z",
        "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>",
    }


def planner(step: int, minute: int, content: str = "", *, calls: int = 0) -> dict[str, Any]:
    record: dict[str, Any] = {
        "step_index": step,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "created_at": f"2026-12-18T10:{minute:02d}:10Z",
        "content": content,
        "model": "gemini-4-neon-low",
        "input_tokens": 100,
        "output_tokens": 10,
    }
    if calls:
        record["tool_calls"] = [
            {"name": "run_command", "args": {"CommandLine": "ls"}} for _ in range(calls)
        ]
    return record


def result(step: int, minute: int) -> dict[str, Any]:
    return {
        "step_index": step,
        "source": "MODEL",
        "type": "GENERIC",
        "status": "DONE",
        "created_at": f"2026-12-18T10:{minute:02d}:20Z",
        "content": "ok",
    }


def system(step: int, minute: int) -> dict[str, Any]:
    return {
        "step_index": step,
        "source": "SYSTEM",
        "type": "SYSTEM_MESSAGE",
        "status": "DONE",
        "created_at": f"2026-12-18T10:{minute:02d}:30Z",
        "content": "<SYSTEM_MESSAGE>note</SYSTEM_MESSAGE>",
    }


#: Two finished turns, the second of them using a tool.
FINISHED = [
    user(0, "first question", 0),
    planner(1, 0, "first answer"),
    user(2, "second question", 1),
    planner(3, 1, "looking", calls=1),
    result(4, 1),
    planner(5, 1, "second answer"),
]
#: The same conversation while a third turn runs: its tool has not answered.
RUNNING = [*FINISHED, user(6, "third question", 2), planner(7, 2, "working", calls=1)]


def encode(records: Sequence[Mapping[str, Any]]) -> bytes:
    return b"".join(json.dumps(record).encode("utf-8") + b"\n" for record in records)


class AgyStore:
    """agy's data home, with one conversation in it, and the fork agy would make."""

    def __init__(self, root: Path, records: list[dict[str, Any]]) -> None:
        self.home = root
        self.records = records
        self.source = transcript_file(root, SOURCE)
        self.source.parent.mkdir(parents=True)
        self.source.write_bytes(encode(records))
        (root / "conversations").mkdir()
        self.requests: list[dict[str, Any]] = []
        #: What a CLI that does not understand the point field does: copies everything.
        self.ignores_point = False

    def request_fork(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        conversation_id: str,
        meta: Mapping[str, Any],
        timeout_seconds: float,
    ) -> str:
        self.requests.append(
            {"argv": list(argv), "cwd": cwd, "conversation": conversation_id, "meta": meta}
        )
        named = int(meta["jetbrains"]["air"]["fork"]["messageId"].removeprefix("step-"))
        steps = sorted({int(record["step_index"]) for record in self.records})
        prompts = [r["step_index"] for r in self.records if r["type"] == "USER_INPUT"]
        following = min((step for step in prompts if step > named), default=None)
        if following is not None and not self.ignores_point:
            steps = [step for step in steps if step < following]
        fork_id = str(uuid.uuid4())
        database = sqlite3.connect(self.home / "conversations" / f"{fork_id}.db")
        database.execute("CREATE TABLE steps (idx integer PRIMARY KEY, step_payload blob)")
        database.executemany("INSERT INTO steps VALUES (?, x'00')", [(step,) for step in steps])
        database.commit()
        database.close()
        return fork_id

    def forks(self) -> list[str]:
        return [path.stem for path in (self.home / "conversations").glob("*.db")]


@pytest.fixture
def version(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """The agy version the probe reports."""
    reported = {"version": "1.6.0"}
    monkeypatch.setattr(
        agy_fork.cli_version,
        "probe",
        lambda executable: CliVersion(f"C:/bin/{executable}.exe", 0, reported["version"]),
    )
    return reported


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: dict[str, str]) -> AgyStore:
    made = AgyStore(tmp_path / "agy-home", RUNNING)
    monkeypatch.setattr(acp_fork, "request_fork", made.request_fork)
    return made


def fork(store: AgyStore, cut_offset: int, tmp_path: Path) -> Any:
    adapter = AgyAdapter(data_home=store.home)
    return adapter.fork_conversation(SOURCE, store.source, cut_offset, tmp_path)


# --------------------------------------------------------------------------- #
# Where a cut is offered
# --------------------------------------------------------------------------- #


def _write(tmp_path: Path, records: Sequence[Mapping[str, Any]]) -> Path:
    path = tmp_path / "transcript_full.jsonl"
    path.write_bytes(encode(records))
    return path


def _refusals(path: Path) -> list[tuple[str, str | None]]:
    points = conversation_cut_points(path, "agy")
    assert points is not None
    return [(point.role, point.refusal) for point in points]


def test_the_registry_offers_agy_a_point_to_branch_from() -> None:
    assert branch_strategy("agy") == "acp_fork"
    assert branches_from_message("agy") is True
    assert branches_from_message("codex") is False


def test_a_cut_is_offered_only_where_a_turn_has_ended(tmp_path: Path) -> None:
    """agy adds the rest of the turn to a cut made inside it, so none is offered there."""
    assert _refusals(_write(tmp_path, RUNNING)) == [
        ("user", "turn_unfinished"),
        ("assistant", None),
        ("user", "turn_unfinished"),
        ("assistant", "turn_unfinished"),  # said on the way to its tool call
        ("assistant", None),
        ("user", "turn_unfinished"),
        ("assistant", "turn_unfinished"),
    ]


def test_a_running_turn_can_still_be_branched_before_its_prompt(tmp_path: Path) -> None:
    path = _write(tmp_path, RUNNING)
    points = conversation_cut_points(path, "agy")
    assert points is not None

    cut, chosen = resolve_cut_offset(points, points[5].message_id, "before")

    assert cut == len(encode(FINISHED))
    assert not isinstance(chosen, str)
    assert resolve_cut_offset(points, points[6].message_id, "after") == (None, "turn_unfinished")


def test_a_turn_the_operator_stopped_is_over_once_another_follows(tmp_path: Path) -> None:
    """A call refused on its dialog is never answered in the file, and must not block it."""
    stopped = [user(0, "go", 0), planner(1, 0, "on it", calls=1), user(3, "never mind", 1)]
    assert _refusals(_write(tmp_path, stopped))[:2] == [
        ("user", "turn_unfinished"),
        ("assistant", None),
    ]


def test_an_interrupted_thought_does_not_block_the_turn_it_ended(tmp_path: Path) -> None:
    """Esc while agy streams leaves a response with reasoning and no words, then an error."""
    interrupted = [
        user(0, "go", 0),
        planner(1, 0, "looking", calls=1),
        result(2, 0),
        planner(3, 0),
        {**system(4, 0), "type": "ERROR_MESSAGE", "error": "The stream was interrupted."},
    ]
    newest = _write(tmp_path, interrupted)
    assert _refusals(newest) == [("user", "turn_unfinished"), ("assistant", None)]

    path = _write(tmp_path, [*interrupted, user(5, "try again", 1)])
    points = conversation_cut_points(path, "agy")
    assert points is not None
    cut, _point = resolve_cut_offset(points, points[2].message_id, "before")
    assert cut is not None
    assert (read_cut(path, cut).step, read_cut(path, cut).next_turn_step) == (1, 5)


# --------------------------------------------------------------------------- #
# What agy is asked for
# --------------------------------------------------------------------------- #


def test_a_cut_names_its_turn_and_carries_the_turns_trailing_records(tmp_path: Path) -> None:
    records = [*FINISHED[:2], system(2, 0), user(3, "next", 1), planner(4, 1, "done")]
    path = _write(tmp_path, records)

    cut = read_cut(path, len(encode(records[:2])))

    assert (cut.step, cut.next_turn_step) == (1, 3)
    assert [step for step, _line in cut.records] == [0, 1, 2]


def test_a_rewound_record_neither_names_the_step_nor_is_inherited(tmp_path: Path) -> None:
    """A rewind reuses step numbers below the records it replaced."""
    rewound = [*FINISHED, user(2, "asked differently", 3), planner(3, 3, "other answer")]
    path = _write(tmp_path, rewound)

    first_turn = read_cut(path, len(encode(FINISHED[:2])))
    newest = read_cut(path, path.stat().st_size)

    assert (first_turn.step, first_turn.next_turn_step) == (1, 2)
    assert len(first_turn.records) == 2
    assert newest.step == 3
    said = [json.loads(line)["content"] for _step, line in newest.records]
    assert said[-1] == "other answer"
    assert "second answer" not in said


def test_a_record_still_being_written_is_not_read(tmp_path: Path) -> None:
    path = _write(tmp_path, FINISHED)
    with path.open("ab") as handle:
        handle.write(b'{"step_index": 6, "type": "USER_INPUT"')

    assert read_cut(path, path.stat().st_size).step == 5


def test_a_fork_holds_the_turns_up_to_the_cut_and_a_transcript_of_them(
    store: AgyStore, tmp_path: Path
) -> None:
    before = store.source.read_bytes()

    made = fork(store, len(encode(FINISHED[:2])), tmp_path)

    request = store.requests[0]
    assert request["argv"] == ["C:/bin/agy.exe", "acp", "--disable-telemetry"]
    assert request["conversation"] == SOURCE
    assert request["meta"] == {"jetbrains": {"air": {"fork": {"messageId": "step-1"}}}}
    # agy logs nothing it inherited, so without this the branch opens with no history.
    assert made.path == transcript_file(store.home, made.conversation_id)
    assert made.path.read_bytes() == encode(FINISHED[:2])
    assert made.records_written == 2
    messages = parse_transcript(made.path, "agy")
    assert [message["role"] for message in messages] == ["user", "assistant"]
    assert store.source.read_bytes() == before
    assert not list(made.path.parent.glob("*.tmp"))


def test_a_copy_cut_somewhere_else_is_refused_and_not_dressed_up(
    store: AgyStore, tmp_path: Path
) -> None:
    """An agy that does not know the point field copies everything and reports success."""
    store.ignores_point = True

    with pytest.raises(ForkRefused) as refused:
        fork(store, len(encode(FINISHED[:2])), tmp_path)

    assert refused.value.code == "fork_point_ignored"
    (made,) = store.forks()
    assert not transcript_file(store.home, made).exists()


def test_a_copy_that_cannot_be_read_back_is_refused(
    store: AgyStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(acp_fork, "request_fork", lambda *_args, **_kwargs: str(uuid.uuid4()))
    with pytest.raises(ForkRefused) as refused:
        fork(store, len(encode(FINISHED)), tmp_path)
    assert refused.value.code == "fork_unverified"


@pytest.mark.parametrize(("reported", "allowed"), [("1.5.28", False), ("1.5.29", True)])
def test_an_agy_that_cannot_fork_safely_is_never_started(
    store: AgyStore, tmp_path: Path, version: dict[str, str], reported: str, allowed: bool
) -> None:
    version["version"] = reported
    if allowed:
        fork(store, len(encode(FINISHED)), tmp_path)
        return
    with pytest.raises(ForkRefused) as refused:
        fork(store, len(encode(FINISHED)), tmp_path)
    assert refused.value.code == "cli_too_old"
    assert "1.5.29" in str(refused.value) and "1.5.28" in str(refused.value)
    assert store.requests == []


def test_a_transcript_agy_wrote_itself_is_left_alone(tmp_path: Path) -> None:
    path = _write(tmp_path, FINISHED)
    cut = read_cut(path, path.stat().st_size)
    own = tmp_path / "own.jsonl"
    own.write_bytes(b"agy's\n")

    assert agy_fork._write_inherited_records(own, cut, 5) == (0, 0)
    assert own.read_bytes() == b"agy's\n"


# --------------------------------------------------------------------------- #
# Through the Branch button and a schedule
# --------------------------------------------------------------------------- #


class BranchRig:
    """An agy pane mid-turn over a conversation on disk, with a stub session manager."""

    def __init__(self, store: AgyStore, cwd: Path) -> None:
        self.spawned: list[dict[str, Any]] = []
        self.edges: list[dict[str, Any]] = []
        self.record = SimpleNamespace(
            id="pane-1", backend="agy", native_session_id=SOURCE, agent_run_id="run-1",
            project_id="default", name="agy", cwd=str(cwd), run_cwd=str(cwd), state="working",
        )
        session = SimpleNamespace(
            record=self.record, agent_lifecycle_id=SOURCE, transcript_path=store.source,
            composer=SimpleNamespace(pending=True),
        )
        self.manager = SimpleNamespace(
            sessions={"pane-1": session}, resolve=lambda _identity: session,
            adapters={"agy": AgyAdapter(data_home=store.home)}, spawn=self._spawn,
        )
        project = SimpleNamespace(
            name="Main", root=str(cwd), layout={"version": 2, "root": None}, layout_revision=0
        )
        self.projects = SimpleNamespace(projects={"default": project}, update=self._update)

    async def _spawn(self, **kwargs: Any) -> Any:
        self.spawned.append(kwargs)
        return SimpleNamespace(
            record=SimpleNamespace(
                id="pane-2", backend="agy", state="idle", exit_code=None, agent_run_id="run-2",
                native_session_id=kwargs["resume_native_id"], snapshot=lambda: {},
            ),
            agent_lifecycle_id=kwargs["resume_native_id"],
        )

    async def _update(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    async def add_lineage(self, parent: str, child: str, relation: str, metadata: Any) -> None:
        self.edges.append({"parent": parent, "child": child, "relation": relation, **metadata})

    async def lineage(self, _run_id: str) -> list[dict[str, Any]]:
        return []

    async def annotations(self, **_kwargs: Any) -> list[dict[str, Any]]:
        return []

    def request(self, body: dict[str, Any]) -> Any:
        async def read() -> dict[str, Any]:
            return body

        return SimpleNamespace(
            app={
                keys.SESSIONS: self.manager,
                keys.PROJECTS: self.projects,
                keys.AUTOMATION_STORE: self,
            },
            match_info={"sid": "pane-1"}, can_read_body=True, query={}, json=read,
        )


async def test_branching_a_busy_pane_opens_the_fork_and_hands_the_prompt_back(
    store: AgyStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(branch_routes, "BRANCH_SIBLING_SETTLE_SECONDS", 0.05)
    rig = BranchRig(store, tmp_path)
    listed = json.loads(
        cast(Any, await session_branch_points(cast(Any, rig.request({})))).body
    )
    assert listed["from_message"] is True and listed["strategy"] == "acp_fork"
    prompt = listed["points"][5]
    assert prompt["default_mode"] == "before" and prompt["modes"]["before"]["eligible"]
    assert listed["points"][6]["modes"]["after"]["reason"] == "turn_unfinished"

    response = await branch_session(
        cast(Any, rig.request({"from_message_id": prompt["message_id"], "mode": "before"}))
    )

    payload = json.loads(cast(Any, response).body)
    assert response.status == 201, payload
    assert payload["strategy"] == "acp_fork"
    assert payload["seed_text"] == "third question"
    (made,) = store.forks()
    assert rig.spawned[0]["resume_native_id"] == made == payload["fork"]["conversation_id"]
    assert "fork_native_id" not in rig.spawned[0]
    assert transcript_file(store.home, made).read_bytes() == encode(FINISHED)
    assert rig.edges[0]["relation"] == "branch" and rig.edges[0]["strategy"] == "acp_fork"


async def test_a_refused_fork_opens_no_pane_and_says_why(
    store: AgyStore, tmp_path: Path, version: dict[str, str]
) -> None:
    version["version"] = "1.5.13"
    rig = BranchRig(store, tmp_path)
    points = conversation_cut_points(store.source, "agy")
    assert points is not None

    response = await branch_session(
        cast(Any, rig.request({"from_message_id": points[1].message_id, "mode": "after"}))
    )

    payload = json.loads(cast(Any, response).body)
    assert (response.status, payload["code"]) == (409, "cli_too_old")
    assert rig.spawned == [] and rig.edges == []


async def test_a_schedule_forks_an_agy_conversation_at_its_pinned_message(
    store: AgyStore, tmp_path: Path
) -> None:
    rig = BranchRig(store, tmp_path)
    points = conversation_cut_points(store.source, "agy")
    assert points is not None
    row = {
        "id": "run-1", "backend": "agy", "native_id": SOURCE,
        "transcript_path": str(store.source),
    }

    made = await session_resume.fork_run(
        row,
        sessions=rig.manager,
        projects=rig.projects,
        target_project_id="default",
        message_id=points[1].message_id,
        mode="after",
    )

    assert [made["conversation_id"]] == store.forks()
    assert Path(made["path"]).read_bytes() == encode(FINISHED[:2])
