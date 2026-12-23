"""Durable per-conversation agent usage, and the report every caller reads it through.

`design/features/agent-usage.md`. Three tables in `mux.db`, filled from native
transcripts by `usage_indexer.py` and never from a live session's own counters:

- `usage_conversations`: how far each conversation has been read.
- `usage_files`: one transcript file of a conversation, with the cursor the next read
  resumes from. Named relative to the conversation, so a transcript a CLI moves (Claude
  Code does, on entering a worktree) keeps its cursor instead of being counted twice.
- `usage_hours`: additive totals per file, scope, UTC hour and model.

**The conversation is the unit, not the pane.** Resuming a conversation adds a history
row that points at the same transcript, so counting rows would count its usage again.

**Usage outlives the transcript.** CLIs delete old transcripts; what was measured stays.
A conversation removed from history is dropped from here on the next pass.
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .executor_accounting import AccountedThreadPoolExecutor
from .harness import HARNESSES
from .sqlite_store import (
    connect_or_quarantine,
    database_operation_lock,
    run_sqlite_operation,
    write_schema_version,
)
from .usage_reader import FILE_BACKENDS, HOUR_SECONDS, MEASURES, READER_VERSION, ROOT

USAGE_INDEX_SCHEMA_VERSION = 1

USAGE_INDEX_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS usage_conversations(
  backend TEXT NOT NULL,
  native_id TEXT NOT NULL,
  -- 'measured'; 'partial' (more of it is waiting to be read); 'unavailable' (no
  -- transcript to read); 'child' (a Codex subagent thread, counted under its root).
  state TEXT NOT NULL,
  reader_version INTEGER NOT NULL,
  checked_at REAL NOT NULL,
  reason TEXT NOT NULL DEFAULT '',
  PRIMARY KEY(backend, native_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS usage_files(
  id INTEGER PRIMARY KEY,
  backend TEXT NOT NULL,
  native_id TEXT NOT NULL,
  name TEXT NOT NULL,
  cursor_json TEXT NOT NULL,
  physical TEXT NOT NULL,
  UNIQUE(backend, native_id, name)
);
CREATE TABLE IF NOT EXISTS usage_hours(
  file_id INTEGER NOT NULL,
  scope TEXT NOT NULL,
  hour INTEGER NOT NULL,
  model TEXT NOT NULL,
  {", ".join(f"{name} {'REAL' if name == 'worked_ms' else 'INTEGER'} NOT NULL DEFAULT 0"
             for name in MEASURES)},
  PRIMARY KEY(file_id, scope, hour, model)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_usage_hours_hour ON usage_hours(hour);
"""

#: Harnesses with a transcript file this can read, and those that keep a store of their own.
MEASURED_BACKENDS = tuple(
    sorted(
        FILE_BACKENDS
        | {name for name, item in HARNESSES.items() if item.measurement_source == "database"}
    )
)
#: A conversation that was active this close to its last check may have written since.
RECHECK_MARGIN_SECONDS = 30.0
CANDIDATE_ROWS = 500

GROUPINGS = ("model", "backend", "project", "day", "session")
DEFAULT_GROUP_LIMIT = 25
MAX_GROUP_LIMIT = 200

_SUMS = ",".join(f"SUM(u.{name}) {name}" for name in MEASURES)
_BACKENDS_SQL = ",".join("?" for _ in MEASURED_BACKENDS)
_RELATIVE = re.compile(r"(\d+)\s*([mhdw])\Z")
_RELATIVE_SECONDS = {"m": 60, "h": 3600, "d": 86400, "w": 7 * 86400}


@dataclass(frozen=True)
class Candidate:
    """One conversation that may have usage nobody has read yet."""

    backend: str
    native_id: str
    transcript_path: str
    #: A pane is running it, so its record owns its history row until it ends.
    live: bool


@dataclass(frozen=True)
class RootTotals:
    """A conversation's own usage, without its subagents: what its history row states."""

    tokens_in: int
    tokens_out: int
    tokens_cache_read: int
    tokens_cache_write: int


class UsageIndexStore:
    """SQLite access for the usage index, on its own connection and thread."""

    _db: sqlite3.Connection

    def __init__(self, path: Path) -> None:
        self._path = path
        self._operation_lock = database_operation_lock(path)
        self._closed = False
        self._executor = AccountedThreadPoolExecutor(
            max_workers=1, thread_name_prefix="mux-usage-db"
        )
        self._executor.submit(self._connect).result()

    def _connect(self) -> None:
        with self._operation_lock:
            self._db = connect_or_quarantine(self._path, self._open)
            self._db.executescript(USAGE_INDEX_SCHEMA)
            write_schema_version(self._db, "usage_index", USAGE_INDEX_SCHEMA_VERSION)
            self._db.commit()

    def _open(self) -> sqlite3.Connection:
        db = sqlite3.connect(self._path, check_same_thread=False)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        db.execute("PRAGMA busy_timeout=5000")
        return db

    async def _run[T](self, fn: Callable[[], T]) -> T:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._executor, run_sqlite_operation, self._db, self._operation_lock, fn
        )

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._executor.submit(self._db.close).result()
        self._executor.shutdown(wait=True)

    # -- what to read -----------------------------------------------------------------

    async def candidates(self, *, live_only: bool = False) -> list[Candidate]:
        """Conversations to read, running ones first and then the most recent."""

        def op() -> list[Candidate]:
            live = "(h.external=0 AND h.exited_at IS NULL)"
            due = (
                live
                if live_only
                else f"({live} OR u.native_id IS NULL OR u.reader_version!=? OR u.state='partial'"
                " OR MAX(COALESCE(h.exited_at,0),COALESCE(h.last_message_at,0))>u.checked_at-?)"
            )
            arguments: list[Any] = [*MEASURED_BACKENDS]
            if not live_only:
                arguments += [READER_VERSION, RECHECK_MARGIN_SECONDS]
            rows = self._db.execute(
                "SELECT h.backend,h.native_id,COALESCE(h.transcript_path,'') transcript_path,"
                f"{live} live FROM history h LEFT JOIN usage_conversations u "
                "ON u.backend=h.backend AND u.native_id=h.native_id "
                f"WHERE h.agent_visible=1 AND h.native_id!='' AND h.backend IN ({_BACKENDS_SQL}) "
                f"AND {due} ORDER BY live DESC,"
                "COALESCE(h.last_message_at,h.exited_at,h.spawned_at) DESC LIMIT ?",
                (*arguments, CANDIDATE_ROWS),
            ).fetchall()
            found: dict[tuple[str, str], Candidate] = {}
            for row in rows:
                key = (str(row["backend"]), str(row["native_id"]))
                known = found.get(key)
                # Rows come newest first, so the first path named is the current one.
                found[key] = Candidate(
                    *key,
                    (known.transcript_path if known else "") or str(row["transcript_path"]),
                    bool(row["live"]) or bool(known and known.live),
                )
            return list(found.values())

        return await self._run(op)

    async def files(self, backend: str, native_id: str) -> dict[str, dict[str, Any]]:
        """Each file of a conversation read so far, with where its reading stands."""

        def op() -> dict[str, dict[str, Any]]:
            rows = self._db.execute(
                "SELECT name,cursor_json,physical FROM usage_files WHERE backend=? AND native_id=?",
                (backend, native_id),
            ).fetchall()
            return {
                str(row["name"]): {
                    "cursor": json.loads(row["cursor_json"]),
                    "physical": str(row["physical"]),
                }
                for row in rows
            }

        return await self._run(op)

    # -- what was read ----------------------------------------------------------------

    async def apply(
        self, backend: str, native_id: str, reading: Mapping[str, Any], *, now: float | None = None
    ) -> None:
        """Commit one reading: its rows, its cursors and the conversation's state together.

        One transaction, so a crash can neither count bytes twice nor skip them.
        """
        moment = time.time() if now is None else now

        def op() -> None:
            for item in reading["files"]:
                row = self._db.execute(
                    "INSERT INTO usage_files(backend,native_id,name,cursor_json,physical) "
                    "VALUES(?,?,?,?,?) ON CONFLICT(backend,native_id,name) DO UPDATE SET "
                    "cursor_json=excluded.cursor_json,physical=excluded.physical RETURNING id",
                    (
                        backend,
                        native_id,
                        item["name"],
                        json.dumps(item["cursor"], separators=(",", ":")),
                        item["physical"],
                    ),
                ).fetchone()
                file_id = int(row[0])
                if item["replace"]:
                    self._db.execute("DELETE FROM usage_hours WHERE file_id=?", (file_id,))
                self._db.executemany(
                    f"INSERT INTO usage_hours(scope,hour,model,{','.join(MEASURES)},file_id) "
                    f"VALUES({','.join('?' for _ in range(len(MEASURES) + 4))}) "
                    "ON CONFLICT(file_id,scope,hour,model) DO UPDATE SET "
                    + ",".join(f"{name}={name}+excluded.{name}" for name in MEASURES),
                    [(*values, file_id) for values in item["rows"]],
                )
            self._db.execute(
                "INSERT INTO usage_conversations"
                "(backend,native_id,state,reader_version,checked_at,reason) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(backend,native_id) DO UPDATE SET state=excluded.state,"
                "reader_version=excluded.reader_version,checked_at=excluded.checked_at,"
                "reason=excluded.reason",
                (
                    backend,
                    native_id,
                    reading["state"],
                    READER_VERSION,
                    moment,
                    str(reading.get("reason") or "")[:200],
                ),
            )
            self._db.commit()

        await self._run(op)

    async def root_totals(self, backend: str, native_id: str) -> RootTotals | None:
        """The conversation's own totals, or None when nothing was measured for it."""

        def op() -> RootTotals | None:
            row = self._db.execute(
                f"SELECT {_SUMS} FROM usage_hours u JOIN usage_files f ON f.id=u.file_id "
                "WHERE f.backend=? AND f.native_id=? AND u.scope=?",
                (backend, native_id, ROOT),
            ).fetchone()
            if not row["calls"]:
                return None
            return RootTotals(
                int(row["input_tokens"]),
                int(row["output_tokens"]),
                int(row["cache_read_tokens"]),
                int(row["cache_write_tokens"]),
            )

        return await self._run(op)

    async def forget_deleted(self) -> int:
        """Drop usage of conversations whose history entry was deleted."""

        def op() -> int:
            # A set difference, not a NOT EXISTS per row: history has no index on the
            # native id, and the correlated form took 31 s over 14,000 rows (2026-12-22)
            # while holding the lock every other store of this file waits on.
            gone = [
                (row[0], row[1])
                for row in self._db.execute(
                    "SELECT backend,native_id FROM usage_conversations "
                    "EXCEPT SELECT backend,native_id FROM history"
                )
            ]
            owned = "backend=? AND native_id=?"
            self._db.executemany(
                "DELETE FROM usage_hours WHERE file_id IN "
                f"(SELECT id FROM usage_files WHERE {owned})",
                gone,
            )
            self._db.executemany(f"DELETE FROM usage_files WHERE {owned}", gone)
            self._db.executemany(f"DELETE FROM usage_conversations WHERE {owned}", gone)
            self._db.commit()
            return len(gone)

        return await self._run(op)

    # -- the report -------------------------------------------------------------------

    async def report(
        self, query: UsageQuery, *, admits: Callable[[str, str], bool] | None = None
    ) -> dict[str, Any]:
        """`build_report` over the stored buckets; `admits(project_id, scope_id)` narrows it."""

        def op() -> dict[str, Any]:
            known = [
                str(row[0])
                for row in self._db.execute("SELECT DISTINCT model FROM usage_hours ORDER BY model")
            ]
            models = [name for name in known if model_matches(query.model, name)]
            conversations = self._conversations(query, admits)
            rows: list[dict[str, Any]] = []
            if models:
                hour = "u.hour" if query.group_by == "day" else "0"
                found = self._db.execute(
                    f"SELECT f.backend,f.native_id,u.scope,u.model,{hour} hour,{_SUMS} "
                    "FROM usage_hours u JOIN usage_files f ON f.id=u.file_id "
                    f"WHERE u.hour>=? AND u.hour<? AND u.model IN ({','.join('?' for _ in models)})"
                    " GROUP BY f.backend,f.native_id,u.scope,u.model,5",
                    (query.first_hour, query.until, *models),
                )
                rows = [dict(row) for row in found]
            return build_report(query, rows, conversations, models=models, known_models=known)

        return await self._run(op)

    def _conversations(
        self, query: UsageQuery, admits: Callable[[str, str], bool] | None
    ) -> dict[tuple[str, str], dict[str, Any]]:
        """Every conversation in the asked scope, with its newest history row's identity."""
        rows = self._db.execute(
            "SELECT h.backend,h.native_id,h.id,h.name,h.external,h.project_id,h.project_scope_id,"
            "h.project_label,h.spawned_at,h.exited_at,h.last_message_at,u.state,u.checked_at,"
            "u.reader_version FROM history h LEFT JOIN usage_conversations u "
            "ON u.backend=h.backend AND u.native_id=h.native_id "
            f"WHERE h.agent_visible=1 AND h.native_id!='' AND h.backend IN ({_BACKENDS_SQL}) "
            "ORDER BY h.spawned_at",
            MEASURED_BACKENDS,
        ).fetchall()
        found: dict[tuple[str, str], dict[str, Any]] = {}
        for row in rows:
            if query.backend and row["backend"] != query.backend:
                continue
            if admits is not None and not admits(
                str(row["project_id"] or ""), str(row["project_scope_id"] or "")
            ):
                continue
            key = (str(row["backend"]), str(row["native_id"]))
            earlier = found.get(key)
            item = dict(row)
            live = not row["external"] and row["exited_at"] is None
            item["active_until"] = (
                float("inf")
                if live
                else max(
                    float(row[name] or 0.0)
                    for name in ("exited_at", "last_message_at", "spawned_at")
                )
            )
            if earlier is not None:
                # One pane swe-mux ran makes the conversation swe-mux's.
                item["external"] = bool(earlier["external"] and row["external"])
                item["spawned_at"] = earlier["spawned_at"]
                item["active_until"] = max(item["active_until"], earlier["active_until"])
            found[key] = item
        return found


# --- the query ------------------------------------------------------------------------


@dataclass(frozen=True)
class UsageQuery:
    """What a usage report covers. Build it with `usage_query`, which validates."""

    model: str = ""
    backend: str = ""
    since: float = 0.0
    until: float = 0.0
    group_by: str = "model"
    include_external: bool = False
    limit: int = DEFAULT_GROUP_LIMIT

    @property
    def first_hour(self) -> int:
        """The bucket `since` falls in: usage is kept by the hour, so all of it counts."""
        return int(self.since // HOUR_SECONDS) * HOUR_SECONDS


def usage_query(values: Mapping[str, Any], *, now: float | None = None) -> UsageQuery:
    """A `UsageQuery` from loosely typed arguments. Raises `ValueError` naming the fault."""
    moment = time.time() if now is None else now
    backend = str(values.get("backend") or "").strip().lower()
    if backend and backend not in MEASURED_BACKENDS:
        raise ValueError(f"backend must be one of: {', '.join(MEASURED_BACKENDS)}")
    group_by = str(values.get("group_by") or "model").strip().lower()
    if group_by not in GROUPINGS:
        raise ValueError(f"group_by must be one of: {', '.join(GROUPINGS)}")
    try:
        limit = int(values.get("limit") or DEFAULT_GROUP_LIMIT)
    except (TypeError, ValueError):
        raise ValueError("limit must be an integer") from None
    since = parse_moment(values.get("since"), "since", now=moment)
    until = parse_moment(values.get("until"), "until", now=moment)
    query = UsageQuery(
        model=str(values.get("model") or "").strip(),
        backend=backend,
        since=since or 0.0,
        until=moment if until is None else until,
        group_by=group_by,
        include_external=values.get("include_external") is True,
        limit=max(1, min(limit, MAX_GROUP_LIMIT)),
    )
    if query.since >= query.until:
        raise ValueError("since must be before until")
    return query


def parse_moment(value: Any, label: str, *, now: float) -> float | None:
    """An epoch, an ISO date or date-time (local unless it says otherwise), or an age
    such as ``7d`` or ``24h``. None when absent."""
    if value is None or value == "":
        return None
    problem = f'{label} must be an ISO date or date-time, an epoch, or an age such as "7d"'
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        raise ValueError(problem)
    text = str(value).strip().lower()
    relative = _RELATIVE.match(text)
    try:
        if relative is not None:
            stamp = now - int(relative[1]) * _RELATIVE_SECONDS[relative[2]]
        elif re.fullmatch(r"\d{9,}(\.\d+)?", text):
            stamp = float(text)
        else:
            stamp = datetime.fromisoformat(text.upper().replace("Z", "+00:00")).timestamp()
    except (ValueError, OverflowError, OSError):
        raise ValueError(problem) from None
    return stamp


def _words(value: str) -> Counter[str]:
    return Counter(part for part in re.split(r"[^a-z0-9]+", value.lower()) if part)


def model_matches(asked: str, model: str) -> bool:
    """Whether a model a person named loosely ("astra 6-3", "opus 5.5") is this one.

    Every word asked for has to be in the model's name as often as it was asked for, so
    "opus 5-5" is not `claude-opus-5-6`. An exact name matches only itself.
    """
    if not asked:
        return True
    if asked.lower() == model.lower():
        return True
    return not _words(asked) - _words(model)


# --- the report -----------------------------------------------------------------------


class _Sum:
    """Totals of one line of a report, subagents included and also stated apart."""

    def __init__(self) -> None:
        self.sessions: set[tuple[str, str]] = set()
        self.root: Counter[str] = Counter()
        self.subagents: Counter[str] = Counter()

    def add(self, row: Mapping[str, Any]) -> None:
        self.sessions.add((str(row["backend"]), str(row["native_id"])))
        target = self.root if row["scope"] == ROOT else self.subagents
        for name in MEASURES:
            target[name] += row[name]

    def render(self) -> dict[str, Any]:
        both = self.root + self.subagents
        rendered: dict[str, Any] = {
            "sessions": len(self.sessions),
            "model_calls": int(both["calls"]),
            "total_tokens": int(both["input_tokens"] + both["output_tokens"]),
            "input_tokens": int(both["input_tokens"]),
            "cached_input_tokens": int(both["cache_read_tokens"]),
            "new_input_tokens": int(both["input_tokens"] - both["cache_read_tokens"]),
            "output_tokens": int(both["output_tokens"]),
            "reasoning_tokens": int(both["reasoning_tokens"]),
            "agent_hours": _hours(both["worked_ms"]),
        }
        if self.subagents["calls"]:
            rendered["of_which_subagents"] = {
                "model_calls": int(self.subagents["calls"]),
                "total_tokens": int(
                    self.subagents["input_tokens"] + self.subagents["output_tokens"]
                ),
                "agent_hours": _hours(self.subagents["worked_ms"]),
            }
        return rendered


def _hours(milliseconds: float) -> float:
    return round(max(0.0, milliseconds) / 3_600_000, 2)


def _local(stamp: float) -> str | None:
    if stamp <= 0:
        return None
    return datetime.fromtimestamp(stamp).astimezone().isoformat(timespec="minutes")


REPORT_NOTES = (
    "input_tokens is the whole prompt of every call for every harness, cached part included; "
    "new_input_tokens is the rest of it. output_tokens includes reasoning_tokens. "
    "agent_hours adds up every session's working time, so parallel sessions exceed the clock; "
    "it is the harness's own turn duration where it states one. "
    "A session counts once per line it appears on, so lines can add up to more than the total."
)


def build_report(
    query: UsageQuery,
    rows: Iterable[Mapping[str, Any]],
    conversations: Mapping[tuple[str, str], Mapping[str, Any]],
    *,
    models: Sequence[str],
    known_models: Sequence[str],
) -> dict[str, Any]:
    """Shape stored buckets into the answer. Pure."""
    totals, outside = _Sum(), _Sum()
    groups: dict[str, _Sum] = defaultdict(_Sum)
    labels: dict[str, dict[str, Any]] = {}
    for row in rows:
        conversation = conversations.get((str(row["backend"]), str(row["native_id"])))
        if conversation is None:
            continue
        if conversation["external"] and not query.include_external:
            outside.add(row)
            continue
        totals.add(row)
        key, label = _group(query.group_by, row, conversation)
        labels.setdefault(key, label)
        groups[key].add(row)
    lines = [{**labels[key], **group.render()} for key, group in groups.items()]
    if query.group_by == "day":
        lines.sort(key=lambda line: str(line["day"]))
        lines = lines[-query.limit :]
    else:
        lines.sort(key=lambda line: -int(line["total_tokens"]))
        lines = lines[: query.limit]
    report: dict[str, Any] = {
        "since": _local(float(query.first_hour)),
        "until": _local(query.until),
        "models": list(models),
        "totals": totals.render(),
        "group_by": query.group_by,
        "groups": lines,
        "coverage": _coverage(query, conversations),
        "notes": REPORT_NOTES,
    }
    if len(lines) < len(groups):
        report["groups_omitted"] = len(groups) - len(lines)
    if query.model and not models:
        report["known_models"] = list(known_models)
    if outside.sessions:
        seen = outside.render()
        report["not_included"] = {
            "sessions_run_outside_swe_mux": seen["sessions"],
            "total_tokens": seen["total_tokens"],
            "agent_hours": seen["agent_hours"],
            "include_with": "include_external:true",
        }
    return report


def _group(
    group_by: str, row: Mapping[str, Any], conversation: Mapping[str, Any]
) -> tuple[str, dict[str, Any]]:
    if group_by == "model":
        return str(row["model"]), {"model": row["model"], "backend": row["backend"]}
    if group_by == "backend":
        return str(row["backend"]), {"backend": row["backend"]}
    if group_by == "project":
        key = str(conversation["project_id"] or "")
        return key, {"project": conversation["project_label"] or "Unassigned"}
    if group_by == "day":
        day = datetime.fromtimestamp(float(row["hour"])).date().isoformat()
        return day, {"day": day}
    return f"{row['backend']}:{row['native_id']}", {
        "session_id": conversation["id"],
        "name": conversation["name"],
        "backend": row["backend"],
        "project": conversation["project_label"] or "Unassigned",
        "started": _local(float(conversation["spawned_at"] or 0.0)),
    }


def _coverage(
    query: UsageQuery, conversations: Mapping[tuple[str, str], Mapping[str, Any]]
) -> dict[str, Any]:
    """How much of what the window holds has been read. Not narrowed by model: a
    conversation nobody has read yet cannot say which models it used."""
    waiting = unavailable = considered = 0
    for item in conversations.values():
        if item["external"] and not query.include_external:
            continue
        if item["spawned_at"] >= query.until or item["active_until"] < query.since:
            continue
        considered += 1
        if item["state"] == "unavailable":
            unavailable += 1
        elif item["state"] in (None, "partial") or item["reader_version"] != READER_VERSION:
            waiting += 1
    coverage: dict[str, Any] = {
        "complete": waiting == 0,
        "sessions_in_window": considered,
        "still_being_read": waiting,
        "without_a_transcript": unavailable,
    }
    if waiting:
        coverage["warning"] = (
            f"{waiting} session(s) in this window have not been read yet, so the figures are "
            "too low. They are read in the background; ask again in a few minutes."
        )
    return coverage


__all__ = [
    "DEFAULT_GROUP_LIMIT",
    "GROUPINGS",
    "MAX_GROUP_LIMIT",
    "MEASURED_BACKENDS",
    "Candidate",
    "RootTotals",
    "UsageIndexStore",
    "UsageQuery",
    "build_report",
    "model_matches",
    "parse_moment",
    "usage_query",
]
