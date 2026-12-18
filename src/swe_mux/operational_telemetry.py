from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import sqlite3
import time
import uuid
from bisect import bisect_left
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar, assert_never

from . import agy_records
from .background_tasks import background
from .errors import NotFound
from .event_bus import EventBus
from .executor_accounting import AccountedThreadPoolExecutor
from .harness import (
    HARNESSES,
    Backend,
    TranscriptDialect,
    conversation_store_path,
    require_backend,
)
from .models import MuxEvent
from .opencode_store import conversation_records
from .opencode_store import conversation_watermark as store_watermark
from .process_fingerprint import command_hash, process_identity
from .quota_usage import ADDED_COLUMNS as QUOTA_USAGE_ADDED_COLUMNS
from .quota_usage import (
    QUOTA_RISE_FILTER,
    QUOTA_WINDOWS,
    QuotaUsageMixin,
    usage_interval_public,
)
from .quota_usage import SCHEMA as QUOTA_USAGE_SCHEMA
from .sqlite_store import (
    connect_or_quarantine,
    database_operation_lock,
    run_sqlite_operation,
    write_schema_version,
)
from .telemetry_cursor import AppendedRecords, ScanCursor, read_appended, resumed_cursor
from .ui_messages import ui_message

T = TypeVar("T")

log = logging.getLogger(__name__)

TELEMETRY_EVENT_LOOP = "operational-telemetry"
TELEMETRY_RETENTION_LOOP = "telemetry-retention"

TELEMETRY_SCHEMA_VERSION = 12
TOOL_PARSER_VERSION = "phase2-v1"
#: A reconciliation pass at or above this is logged at WARNING. Incremental passes
#: over a fleet's appended records take well under a second; this is the shape of
#: the whole-file re-reads it replaced.
SLOW_RECONCILE_SECONDS = 30.0


@dataclass(frozen=True)
class CoverageState:
    """A transcript's recorded coverage, as a pass that continues it needs it."""

    cursor: ScanCursor | None
    #: How far the last read reached; for a row older than cursors, the size its
    #: whole-file read saw.
    size: int | None
    recognized: int
    unknown: int
    tools: int
    skills: int
    compactions: int


# Parser revisions, keyed by transcript *dialect* rather than by harness.
#
# The version's job is cache invalidation: a stored coverage row is reusable only
# while the parser that produced it is unchanged. That parser is chosen by dialect,
# so two harnesses sharing a dialect necessarily share a revision, and keying by
# harness let them disagree. pi ran omp's `phase2-v2` extractor while versioned
# `pi-phase2-v1` through a name-keyed fallback, which would have left its rows
# uninvalidated the next time that extractor changed.
#
# The pi-dialect revision is independent of the other two because its support
# arrived after the original phase2 parser shipped, and bumping it must not
# invalidate Claude and Codex coverage.
_DIALECT_PARSER_VERSIONS: dict[TranscriptDialect, str] = {
    "claude": f"claude-{TOOL_PARSER_VERSION}",
    "codex": f"codex-{TOOL_PARSER_VERSION}",
    "pi": "pi-phase2-v2",
    # Its extractor arrived with the store reader, after the others, so its
    # revision is independent for the same reason pi's is.
    "opencode": "opencode-phase2-v3",
    "agy": "agy-phase2-v1",
}
TOOL_PARSER_VERSIONS = {
    name: _DIALECT_PARSER_VERSIONS[harness.transcript_dialect]
    for name, harness in HARNESSES.items()
    if harness.transcript_dialect is not None
}
CODEX_KNOWN_OUTER_RECORDS = {
    "compacted",
    "inter_agent_communication_metadata",
    "session_meta",
    "turn_context",
    "world_state",
}
CODEX_KNOWN_PAYLOADS = {
    "agent_message",
    "apply_patch_approval_request",
    "context_compacted",
    "custom_tool_call",
    "custom_tool_call_output",
    "error",
    "exec_approval_request",
    "exec_command_begin",
    "exec_command_end",
    "exec_command_output_delta",
    "function_call",
    "function_call_output",
    # Codex 0.149's per-item envelope, which the observer has known since it
    # appeared and this vocabulary did not. Every record in it is a restatement of
    # something already counted (a reasoning block, a command, a subagent start),
    # so counting the envelope as drift put a long real session at a 0.31-0.34
    # unknown ratio — above the 0.25 threshold the drift signal fires at — while
    # nothing had actually drifted.
    "item_completed",
    "mcp_tool_call_end",
    "message",
    "patch_apply_end",
    "rate_limit",
    "rate_limited",
    "reasoning",
    "request_user_input",
    "sub_agent_activity",
    "task_complete",
    "task_started",
    "thread_goal_updated",
    "thread_rolled_back",
    "thread_settings_applied",
    "token_count",
    "turn_aborted",
    "user_message",
    "web_search_end",
}
OMP_KNOWN_RECORDS = {
    "branch_summary",
    "compaction",
    "credential_pin",
    "custom",
    "custom_message",
    "label",
    "message",
    "mode_change",
    "model_change",
    "reset_boundary",
    "service_tier_change",
    "session",
    "session_init",
    "thinking_level_change",
    "title",
    "title_change",
    "ttsr_injection",
}
# Upstream pi's narrower vocabulary. Kept separate from the omp set so an
# oh-my-pi-only record appearing in a pi transcript counts as drift.
PI_KNOWN_RECORDS = {
    "branch_summary",
    "compaction",
    "custom",
    "custom_message",
    "label",
    "message",
    "model_change",
    "session",
    "session_info",
    "thinking_level_change",
}
RESET_EXPECTED_TOLERANCE_SECONDS = 15 * 60
# Rebound a confirming sample may show over the reset's post-value and still
# count as "stayed low". A provider that reports whole percents needs the wider
# band, because rounding alone can move the reading several points.
RESET_STABLE_TOLERANCE_POINTS = 2.0
RESET_STABLE_TOLERANCE_POINTS_ROUNDED = 5.0
RESET_UNEXPECTED_MIN_TIME_TO_EXPECTED_SECONDS = 60 * 60
RESET_CONFIRMATION_MIN_SECONDS = 5 * 60
RESET_CONFIRMATION_MAX_SECONDS = 45 * 60
RESET_UNEXPECTED_MIN_DROP_PERCENT = 20.0
RESET_UNEXPECTED_MAX_AFTER_PERCENT = 10.0
#: How long a confirmed unexpected reset is held before its alert is emitted.
#: One provider rollover lands on *every* enabled account of that provider, and the
#: sequential refresh pass confirms them a second or two apart — three chimes and three
#: lock-screen buzzes for one fact. Confirmation already lags the drop by 5-45 minutes
#: (`RESET_CONFIRMATION_MIN_SECONDS`), so another minute costs nothing and buys one
#: alert per rollover instead of one per account-window.
RESET_ALERT_COALESCE_SECONDS = 60.0

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS process_evidence (
  identity_id TEXT PRIMARY KEY,
  pid INTEGER NOT NULL,
  creation_time REAL NOT NULL,
  session_id TEXT NOT NULL,
  agent_run_id TEXT,
  project_id TEXT,
  executable TEXT,
  command_hash TEXT NOT NULL,
  parent_pid INTEGER,
  parent_lineage_json TEXT NOT NULL DEFAULT '[]',
  job_assignment TEXT NOT NULL,
  state TEXT NOT NULL,
  reason TEXT NOT NULL,
  confidence TEXT NOT NULL,
  first_seen REAL NOT NULL,
  last_seen REAL NOT NULL,
  last_verified_at REAL,
  exited_at REAL,
  exit_evidence TEXT,
  inaccessible_count INTEGER NOT NULL DEFAULT 0,
  startup_revalidated INTEGER NOT NULL DEFAULT 0,
  attribution_version INTEGER NOT NULL DEFAULT 1,
  attribution_source TEXT NOT NULL DEFAULT 'legacy',
  last_attributed_at REAL,
  last_job_confirmed_at REAL
);
CREATE INDEX IF NOT EXISTS idx_process_evidence_owner
  ON process_evidence(session_id,state,last_seen DESC);
CREATE INDEX IF NOT EXISTS idx_process_evidence_retention
  ON process_evidence(last_seen,state);
-- Partial, over the live rows only (~500 of ~500,000 on a month-old install):
-- the startup ownership repair joins live rows to live rows by OS fingerprint,
-- and without this it is a correlated scan of the whole table per live row -
-- measured at 69.6s against 493,845 rows on 2026-09-14, on the event loop,
-- holding the writer slot, on every start.
CREATE INDEX IF NOT EXISTS idx_process_evidence_live_fingerprint
  ON process_evidence(pid,creation_time) WHERE exited_at IS NULL;

CREATE TABLE IF NOT EXISTS quota_samples (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  provider TEXT NOT NULL,
  account_id TEXT NOT NULL,
  sampled_at REAL NOT NULL,
  status TEXT NOT NULL,
  session_used REAL,
  weekly_used REAL,
  session_reset_at REAL,
  weekly_reset_at REAL,
  fable_used REAL,
  fable_reset_at REAL,
  source TEXT,
  freshness TEXT NOT NULL,
  raw_precision INTEGER NOT NULL DEFAULT 0,
  error TEXT,
  account_active INTEGER NOT NULL,
  auth_state TEXT NOT NULL,
  provider_account_uuid TEXT,
  window_detail TEXT,
  UNIQUE(provider,account_id,sampled_at)
);
CREATE INDEX IF NOT EXISTS idx_quota_samples_account
  ON quota_samples(provider,account_id,sampled_at DESC);
CREATE TABLE IF NOT EXISTS quota_sample_rollups (
  provider TEXT NOT NULL,
  account_id TEXT NOT NULL,
  provider_account_uuid TEXT NOT NULL DEFAULT '',
  day TEXT NOT NULL,
  samples INTEGER NOT NULL,
  errors INTEGER NOT NULL,
  session_min REAL,
  session_max REAL,
  session_first REAL,
  session_last REAL,
  weekly_min REAL,
  weekly_max REAL,
  weekly_first REAL,
  weekly_last REAL,
  PRIMARY KEY(provider,account_id,provider_account_uuid,day)
);

CREATE TABLE IF NOT EXISTS quota_reset_events (
  id TEXT PRIMARY KEY,
  provider TEXT NOT NULL,
  account_id TEXT NOT NULL,
  window TEXT NOT NULL,
  before_sample_id INTEGER NOT NULL,
  after_sample_id INTEGER NOT NULL,
  confirmation_sample_id INTEGER,
  before_value REAL NOT NULL,
  after_value REAL NOT NULL,
  expected_reset_at REAL,
  observed_at REAL NOT NULL,
  classification TEXT NOT NULL,
  confidence TEXT NOT NULL,
  confirmed INTEGER NOT NULL DEFAULT 0,
  suppression_reason TEXT,
  created_at REAL NOT NULL,
  confirmed_at REAL,
  review_status TEXT,
  reviewed_at REAL
);
CREATE INDEX IF NOT EXISTS idx_quota_resets_recent
  ON quota_reset_events(observed_at DESC);
CREATE INDEX IF NOT EXISTS idx_quota_resets_pending
  ON quota_reset_events(provider,account_id,window,confirmed,observed_at DESC);


CREATE TABLE IF NOT EXISTS context_compactions (
  id TEXT PRIMARY KEY,
  event_seq INTEGER,
  session_id TEXT NOT NULL,
  agent_run_id TEXT,
  project_id TEXT,
  backend TEXT NOT NULL,
  model TEXT,
  observed_at REAL NOT NULL,
  source TEXT NOT NULL,
  capability TEXT NOT NULL,
  confidence TEXT NOT NULL,
  parser_version TEXT NOT NULL,
  UNIQUE(session_id,observed_at,source)
);
CREATE INDEX IF NOT EXISTS idx_context_compactions_session
  ON context_compactions(session_id,observed_at DESC);

CREATE TABLE IF NOT EXISTS tool_events (
  id TEXT PRIMARY KEY,
  event_seq INTEGER,
  source_identity TEXT NOT NULL UNIQUE,
  session_id TEXT NOT NULL,
  agent_run_id TEXT,
  project_id TEXT,
  backend TEXT NOT NULL,
  model TEXT,
  observed_at REAL NOT NULL,
  source TEXT NOT NULL,
  kind TEXT NOT NULL,
  raw_tool TEXT NOT NULL,
  taxonomy TEXT NOT NULL,
  success INTEGER,
  exit_code INTEGER,
  duration_ms REAL,
  parser_version TEXT NOT NULL,
  explicit_skill TEXT
);
CREATE INDEX IF NOT EXISTS idx_tool_events_metrics
  ON tool_events(observed_at,backend,project_id,taxonomy);

CREATE TABLE IF NOT EXISTS transcript_telemetry_coverage (
  session_id TEXT PRIMARY KEY,
  backend TEXT NOT NULL,
  project_id TEXT,
  transcript_path_hash TEXT,
  transcript_mtime_ns INTEGER,
  transcript_size INTEGER,
  parser_version TEXT NOT NULL,
  status TEXT NOT NULL,
  recognized_records INTEGER NOT NULL,
  unknown_records INTEGER NOT NULL,
  tool_events INTEGER NOT NULL,
  skill_events INTEGER NOT NULL,
  compaction_events INTEGER NOT NULL,
  reconciled_at REAL NOT NULL,
  diagnostic TEXT,
  cursor_offset INTEGER,
  cursor_line INTEGER,
  cursor_head_sha256 TEXT,
  cursor_tail_sha256 TEXT,
  cursor_truncated INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS notification_decisions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  candidate_id TEXT NOT NULL,
  decided_at REAL NOT NULL,
  event_ts REAL NOT NULL,
  event_seq INTEGER NOT NULL DEFAULT 0,
  session_id TEXT NOT NULL,
  event_type TEXT NOT NULL,
  category TEXT NOT NULL,
  stage TEXT NOT NULL,
  profile TEXT,
  plan_verdict TEXT NOT NULL,
  outcome TEXT NOT NULL,
  reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_notification_decisions_time_category
  ON notification_decisions(decided_at,category);
CREATE INDEX IF NOT EXISTS idx_notification_decisions_candidate
  ON notification_decisions(candidate_id,id);
CREATE TABLE IF NOT EXISTS loop_stalls (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  started_at REAL NOT NULL,
  duration_seconds REAL NOT NULL,
  canary_starved INTEGER NOT NULL,
  dumps INTEGER NOT NULL,
  main_leaf TEXT,
  main_frames_json TEXT NOT NULL,
  busy_threads_json TEXT NOT NULL,
  host_json TEXT NOT NULL,
  trace_path TEXT,
  diagnosis_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_loop_stalls_started ON loop_stalls(started_at);
"""


def normalize_tool(raw: str) -> str:
    value = raw.strip().lower().replace("-", "_").replace(" ", "_")
    if value in {"bash", "shell", "shell_command", "exec_command", "powershell"}:
        return "shell"
    if value in {"read", "read_file", "get_file", "view_image"}:
        return "read"
    if value in {"write", "write_file", "edit", "edit_file", "apply_patch", "patch"}:
        return "edit"
    if "search" in value or value in {"grep", "glob", "find", "rg"}:
        return "search"
    if value in {"agent", "task", "spawn_agent", "send_message", "wait_agent"}:
        return "agent"
    if value in {"web", "web_search", "web_fetch", "browser"}:
        return "web"
    if value in {"skill", "invoke_skill"}:
        return "skill"
    if value.startswith("mcp") or value == "mcp_tool":
        return "mcp"
    return "unmapped"


def _precision(*values: float | None) -> int:
    result = 0
    for value in values:
        if value is None:
            continue
        rendered = f"{value:.8f}".rstrip("0").rstrip(".")
        result = max(result, len(rendered.partition(".")[2]))
    return result


def _classify_quota_drop(
    *,
    previous_sampled_at: float,
    observed_at: float,
    expected_reset_at: float | None,
    before: float,
    after: float,
) -> tuple[str, str | None]:
    """Classify a downward quota movement with a false-positive-averse boundary.

    An unexpected reset is an alert, not merely a discontinuity. It therefore requires
    positive evidence that the provider's advertised reset is still well in the future,
    a large drop, and a reset-like low floor. Missing/ambiguous timing fails closed.
    """
    if expected_reset_at is not None and (
        previous_sampled_at - RESET_EXPECTED_TOLERANCE_SECONDS
        <= expected_reset_at
        <= observed_at + RESET_EXPECTED_TOLERANCE_SECONDS
    ):
        # Polling observes state, not the exact instant it changed. If the advertised
        # boundary fell between two samples, a later observation is still scheduled.
        return "scheduled", None
    if expected_reset_at is None:
        return "uncertain", "missing_expected_reset"
    seconds_to_expected = expected_reset_at - observed_at
    if seconds_to_expected <= 0:
        return "uncertain", "expected_reset_precedes_observation"
    if seconds_to_expected < RESET_UNEXPECTED_MIN_TIME_TO_EXPECTED_SECONDS:
        return "uncertain", "too_close_to_expected_reset"
    if before - after < RESET_UNEXPECTED_MIN_DROP_PERCENT:
        return "uncertain", "movement_below_reset_threshold"
    if after > RESET_UNEXPECTED_MAX_AFTER_PERCENT:
        return "uncertain", "value_above_reset_floor"
    return "unexpected", None


class OperationalTelemetryStore(QuotaUsageMixin):
    """Durable, bounded evidence store for Phase 2 operational telemetry."""

    def __init__(
        self,
        path: Path,
        *,
        retention_days: int = 180,
        process_retention_days: int = 30,
        reset_alert_coalesce_seconds: float = RESET_ALERT_COALESCE_SECONDS,
    ) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._operation_lock = database_operation_lock(path)
        self.retention_days = retention_days
        self.process_retention_days = process_retention_days
        self._closed = False
        self._executor = AccountedThreadPoolExecutor(
            max_workers=1, thread_name_prefix="mux-telemetry-db"
        )
        self._executor.submit(self._connect).result()
        self._event_task: asyncio.Task[None] | None = None
        self._reconcile_task: asyncio.Task[None] | None = None
        self._event_queue: asyncio.Queue[MuxEvent] | None = None
        self._event_bus: EventBus | None = None
        self._reset_alert_coalesce_seconds = reset_alert_coalesce_seconds
        # Confirmed unexpected resets awaiting their provider's coalescing window, and
        # the timer holding each one. Keyed by provider: two providers rolling over in
        # the same pass are two facts, three accounts of one provider are one.
        self._pending_reset_alerts: dict[str, list[dict[str, Any]]] = {}
        self._reset_alert_timers: dict[str, asyncio.Task[None]] = {}
        self.sessions: Any = None
        self.history: Any = None
        self._init_quota_usage()

    def _open(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, check_same_thread=False)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous=NORMAL")
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("PRAGMA cache_size=-12000")
        return db

    def _connect(self) -> None:
        with self._operation_lock:
            self._db = connect_or_quarantine(self.path, self._open)
            self._db.executescript(SCHEMA)
            self._db.executescript(QUOTA_USAGE_SCHEMA)
            self._migrate_schema()
            self._repair_duplicate_process_ownership()
            self._repair_legacy_reset_classifications()
            # Per-store row, not PRAGMA user_version: that pragma is per *file*
            # and Tier 0 shares mux.db, so the two stores overwrote each other.
            write_schema_version(self._db, "telemetry", TELEMETRY_SCHEMA_VERSION)
            self._db.commit()

    def _migrate_schema(self) -> None:
        # Superseded by `quota_usage_intervals` (schema 8): it credited any session
        # of the provider to whichever account moved, so it disagreed with the new
        # rows wherever two accounts were in use. Derived data, so it is dropped
        # rather than left to contradict them.
        self._db.execute("DROP TABLE IF EXISTS quota_attributions")
        reset_columns = {
            str(row["name"])
            for row in self._db.execute("PRAGMA table_info(quota_reset_events)").fetchall()
        }
        if "review_status" not in reset_columns:
            self._db.execute("ALTER TABLE quota_reset_events ADD COLUMN review_status TEXT")
        if "reviewed_at" not in reset_columns:
            self._db.execute("ALTER TABLE quota_reset_events ADD COLUMN reviewed_at REAL")
        sample_columns = {
            str(row["name"])
            for row in self._db.execute("PRAGMA table_info(quota_samples)").fetchall()
        }
        if "fable_used" not in sample_columns:
            self._db.execute("ALTER TABLE quota_samples ADD COLUMN fable_used REAL")
        if "fable_reset_at" not in sample_columns:
            self._db.execute("ALTER TABLE quota_samples ADD COLUMN fable_reset_at REAL")
        # Schema 11: the Fable weekly limit is attributed beside the two general
        # windows. Rows written before the columns existed read as "no reading, nothing
        # attributed", and the catch-up fills the ones recent enough to matter
        # (`quota_usage.QUOTA_USAGE_SETTLED_VERSION`).
        usage_columns = {
            str(row["name"])
            for row in self._db.execute("PRAGMA table_info(quota_usage_intervals)").fetchall()
        }
        for column, declaration in QUOTA_USAGE_ADDED_COLUMNS:
            if column not in usage_columns:
                self._db.execute(
                    f"ALTER TABLE quota_usage_intervals ADD COLUMN {column} {declaration}"
                )
        if "provider_account_uuid" not in sample_columns:
            # Samples used to be keyed only by the local account slot, so a slot
            # that changed owner silently changed what its history described.
            # Recording the verified provider account makes a sample
            # self-describing and detectable in the data.
            self._db.execute("ALTER TABLE quota_samples ADD COLUMN provider_account_uuid TEXT")
        if "window_detail" not in sample_columns:
            # Schema 12: a report-only provider's windows beyond the session/weekly
            # pair (agy's Claude-and-GPT and Argon limits), as JSON. Rows written
            # before it read back with none, which is what they recorded.
            self._db.execute("ALTER TABLE quota_samples ADD COLUMN window_detail TEXT")
        rollup_columns = {
            str(row["name"])
            for row in self._db.execute("PRAGMA table_info(quota_sample_rollups)").fetchall()
        }
        if "provider_account_uuid" not in rollup_columns:
            self._db.execute(
                "ALTER TABLE quota_sample_rollups RENAME TO quota_sample_rollups_legacy"
            )
            self._db.execute(
                "CREATE TABLE quota_sample_rollups ("
                "provider TEXT NOT NULL,account_id TEXT NOT NULL,"
                "provider_account_uuid TEXT NOT NULL DEFAULT '',day TEXT NOT NULL,"
                "samples INTEGER NOT NULL,errors INTEGER NOT NULL,"
                "session_min REAL,session_max REAL,session_first REAL,session_last REAL,"
                "weekly_min REAL,weekly_max REAL,weekly_first REAL,weekly_last REAL,"
                "PRIMARY KEY(provider,account_id,provider_account_uuid,day))"
            )
            self._db.execute(
                "INSERT INTO quota_sample_rollups("
                "provider,account_id,provider_account_uuid,day,samples,errors,"
                "session_min,session_max,session_first,session_last,weekly_min,weekly_max,"
                "weekly_first,weekly_last) SELECT provider,account_id,'',day,samples,errors,"
                "session_min,session_max,session_first,session_last,weekly_min,weekly_max,"
                "weekly_first,weekly_last FROM quota_sample_rollups_legacy"
            )
            self._db.execute("DROP TABLE quota_sample_rollups_legacy")
        process_columns = {
            str(row["name"])
            for row in self._db.execute("PRAGMA table_info(process_evidence)").fetchall()
        }
        if "attribution_version" not in process_columns:
            self._db.execute(
                "ALTER TABLE process_evidence ADD COLUMN "
                "attribution_version INTEGER NOT NULL DEFAULT 1"
            )
        if "attribution_source" not in process_columns:
            self._db.execute(
                "ALTER TABLE process_evidence ADD COLUMN "
                "attribution_source TEXT NOT NULL DEFAULT 'legacy'"
            )
        if "last_attributed_at" not in process_columns:
            self._db.execute("ALTER TABLE process_evidence ADD COLUMN last_attributed_at REAL")
        if "last_job_confirmed_at" not in process_columns:
            self._db.execute("ALTER TABLE process_evidence ADD COLUMN last_job_confirmed_at REAL")
        # Schema 9: where the last transcript pass stopped, so the next one reads only
        # what was appended (`telemetry_cursor.py`). Existing rows have no cursor and
        # resume from the size their last whole-file read recorded.
        coverage_columns = {
            str(row["name"])
            for row in self._db.execute(
                "PRAGMA table_info(transcript_telemetry_coverage)"
            ).fetchall()
        }
        # Schema 10: what kind of stall it was and who ran during it
        # (`stall_watchdog.StallDiagnosis`). Older rows have none and read back as {}.
        stall_columns = {
            str(row["name"])
            for row in self._db.execute("PRAGMA table_info(loop_stalls)").fetchall()
        }
        if "diagnosis_json" not in stall_columns:
            self._db.execute("ALTER TABLE loop_stalls ADD COLUMN diagnosis_json TEXT")
        for column, kind in (
            ("cursor_offset", "INTEGER"),
            ("cursor_line", "INTEGER"),
            ("cursor_head_sha256", "TEXT"),
            ("cursor_tail_sha256", "TEXT"),
            ("cursor_truncated", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if column not in coverage_columns:
                self._db.execute(
                    f"ALTER TABLE transcript_telemetry_coverage ADD COLUMN {column} {kind}"
                )

    def _repair_duplicate_process_ownership(self) -> None:
        """Retire every live claim when one OS process fingerprint has multiple owners.

        Runs on every open, so its cost is startup cost. Both sides of the join
        are restricted to `exited_at IS NULL` and served by
        `idx_process_evidence_live_fingerprint`; without that index this was the
        whole of a 60-76s `stores` phase (2026-09-14), and it is timed here so
        the next regression of that kind names itself.
        """
        now = time.time()
        started = time.perf_counter()
        cursor = self._db.execute(
            "UPDATE process_evidence SET state='stale',"
            " reason='duplicate_fingerprint_ownership',confidence='high',"
            " exited_at=COALESCE(exited_at,?),exit_evidence='ownership_rejected',"
            " last_verified_at=? WHERE exited_at IS NULL AND EXISTS ("
            "SELECT 1 FROM process_evidence other "
            "WHERE other.pid=process_evidence.pid "
            "AND other.creation_time=process_evidence.creation_time "
            "AND other.identity_id<>process_evidence.identity_id "
            "AND other.exited_at IS NULL)",
            (now, now),
        )
        elapsed = time.perf_counter() - started
        log.log(
            logging.WARNING if elapsed >= 1.0 else logging.DEBUG,
            "process_ownership_repair retired=%d elapsed_s=%.3f",
            cursor.rowcount,
            elapsed,
            extra={"retired": cursor.rowcount, "repair_elapsed_s": round(elapsed, 3)},
        )
        if cursor.rowcount:
            log.warning(
                "Retired conflicting process ownership evidence rows count=%d reason=%s",
                cursor.rowcount,
                "duplicate_fingerprint_ownership",
            )

    def _repair_legacy_reset_classifications(self) -> None:
        """Re-evaluate old unexpected rows under the hardened high-precision policy."""
        rows = self._db.execute(
            "SELECT r.*,b.sampled_at AS previous_sampled_at FROM quota_reset_events r "
            "LEFT JOIN quota_samples b ON b.id=r.before_sample_id "
            "WHERE r.classification='unexpected'"
        ).fetchall()
        for row in rows:
            classification: str
            suppression: str | None
            if row["previous_sampled_at"] is None:
                classification, suppression = "uncertain", "missing_boundary_sample"
            else:
                classification, suppression = _classify_quota_drop(
                    previous_sampled_at=float(row["previous_sampled_at"]),
                    observed_at=float(row["observed_at"]),
                    expected_reset_at=(
                        float(row["expected_reset_at"])
                        if row["expected_reset_at"] is not None
                        else None
                    ),
                    before=float(row["before_value"]),
                    after=float(row["after_value"]),
                )
            if classification == "unexpected":
                continue
            confirmed = int(classification == "scheduled")
            self._db.execute(
                "UPDATE quota_reset_events SET classification=?,confidence=?,confirmed=?,"
                "suppression_reason=?,confirmation_sample_id=NULL,confirmed_at=? WHERE id=?",
                (
                    classification,
                    "high" if confirmed else "low",
                    confirmed,
                    suppression,
                    row["observed_at"] if confirmed else None,
                    row["id"],
                ),
            )

    async def _run(self, fn: Callable[[], T]) -> T:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._executor, run_sqlite_operation, self._db, self._operation_lock, fn
        )

    def start(self, events: EventBus, *, sessions: Any, history: Any) -> None:
        self.sessions = sessions
        self.history = history
        self._event_bus = events
        self._event_queue = events.subscribe(name="operational-telemetry")
        # Supervised: one transient SQLite error used to end tool/compaction
        # capture and ALL retention enforcement for the daemon's lifetime.
        self._event_task = background.start(TELEMETRY_EVENT_LOOP, self._consume_events)
        self._reconcile_task = background.start(TELEMETRY_RETENTION_LOOP, self._reconcile_loop)

    async def stop(self) -> None:
        await background.stop(TELEMETRY_EVENT_LOOP)
        self._event_task = None
        await background.stop(TELEMETRY_RETENTION_LOOP)
        self._reconcile_task = None
        await self.stop_quota_usage()
        # A held alert is evidence the user has not seen yet. Emitting it now beats
        # dropping it on a daemon restart the reload flow makes routine.
        await self.flush_reset_alerts()
        if self._event_bus and self._event_queue:
            self._event_bus.unsubscribe(self._event_queue)
        self._event_bus = None
        self._event_queue = None

    async def _consume_events(self) -> None:
        assert self._event_queue is not None
        while True:
            event = await self._event_queue.get()
            try:
                with background.iteration(TELEMETRY_EVENT_LOOP):
                    if event.type == "context_compacted":
                        await self.record_compaction(event)
                    elif event.type in {"tool_use", "tool_result", "skill_invoked"}:
                        await self.record_tool_event(event)
            finally:
                self._event_queue.task_done()

    async def _reconcile_loop(self) -> None:
        await asyncio.sleep(5)
        while True:
            with background.iteration(TELEMETRY_RETENTION_LOOP):
                await self.prune(process_retention_days=self.process_retention_days)
                await self.reconcile_transcripts()
            await background.pace(TELEMETRY_RETENTION_LOOP, 60 * 60, deferrable=True)

    async def reconcile_transcripts(self, *, limit: int = 2000) -> dict[str, int]:
        """Read each changed conversation's new records into `tool_events`.

        A transcript is read past the cursor its coverage row keeps
        (`telemetry_cursor.py`), so a pass costs what was appended since the last one
        rather than a whole-file parse per changed conversation. A store-backed
        conversation keeps its watermark model: its projection is re-read whole
        when the harness's own updated-time or message count moves.
        """

        if self.history is None:
            return {"scanned": 0, "skipped": 0, "errors": 0}
        started = time.perf_counter()
        rows = await self.history.telemetry_history_rows(limit)
        summary = {"scanned": 0, "skipped": 0, "errors": 0}
        for row in rows:
            outcome = await self._reconcile_one_transcript(row)
            summary[outcome] += 1
        elapsed = time.perf_counter() - started
        log.log(
            logging.WARNING if elapsed >= SLOW_RECONCILE_SECONDS else logging.INFO,
            "legacy transcript reconciliation scanned=%d skipped=%d errors=%d elapsed_s=%.2f",
            summary["scanned"],
            summary["skipped"],
            summary["errors"],
            elapsed,
        )
        return summary

    async def _reconcile_one_transcript(self, row: dict[str, Any]) -> str:
        """One conversation's pass: `scanned`, `skipped`, or `errors`."""

        raw_path = row.get("transcript_path")
        path = Path(str(raw_path)) if raw_path else None
        backend_name = str(row["backend"])
        native_id = str(row.get("native_id") or "") or None
        store = conversation_store_path(backend_name)
        if store is not None:
            try:
                # A store-backed conversation has no file to stat. Its watermark
                # is the harness's own updated-time and message count, which is
                # what makes "unchanged" answerable per conversation rather than
                # per database file.
                pair = await asyncio.to_thread(store_watermark, store, native_id or "")
                if pair is None:
                    raise OSError("conversation is not in the store")
                first, second = pair
                if await self._coverage_current(str(row["id"]), backend_name, first, second):
                    return "skipped"
                records = await asyncio.to_thread(conversation_records, store, native_id or "")
                scan = await asyncio.to_thread(
                    scan_native_telemetry,
                    records,
                    require_backend(backend_name),
                    str(row["id"]),
                    row.get("project_id"),
                    row.get("model"),
                )
                await self._persist_transcript_scan(row, first, second, scan)
                return "scanned"
            except OSError:
                await self._record_coverage_error(row, "transcript_unavailable")
                return "errors"
            except (ValueError, json.JSONDecodeError) as exc:
                await self._record_coverage_error(row, str(exc)[:500])
                return "errors"
        if path is None:
            await self._record_coverage_error(row, "transcript_unavailable")
            return "errors"
        try:
            prior = await self._coverage_state(str(row["id"]), backend_name)
            cursor = prior.cursor if prior is not None else None
            if cursor is None and prior is not None and prior.size is not None:
                # Coverage from a whole-file read that predates cursors: it covered
                # everything up to the size it recorded.
                cursor = await asyncio.to_thread(resumed_cursor, path, prior.size)
            scan, read = await asyncio.to_thread(
                scan_native_telemetry_since,
                path,
                require_backend(backend_name),
                str(row["id"]),
                cursor,
            )
            stat = await asyncio.to_thread(path.stat)
        except FileNotFoundError:
            await self._record_coverage_error(row, "transcript_unavailable")
            return "errors"
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            await self._record_coverage_error(row, str(exc)[:500])
            return "errors"
        if read.reason == "unchanged" and prior is not None and prior.cursor is not None:
            return "skipped"
        await self._persist_transcript_scan(
            row,
            stat.st_mtime_ns,
            read.cursor.offset,
            scan,
            cursor=read.cursor,
            prior=None if read.rescanned else prior,
        )
        return "skipped" if read.reason == "unchanged" else "scanned"

    async def _coverage_state(self, session_id: str, backend: str) -> CoverageState | None:
        """The coverage a pass may continue, or None when it must start over."""

        def op() -> CoverageState | None:
            row = self._db.execute(
                "SELECT transcript_size,parser_version,status,recognized_records,"
                "unknown_records,tool_events,skill_events,compaction_events,cursor_offset,"
                "cursor_line,cursor_head_sha256,cursor_tail_sha256,cursor_truncated "
                "FROM transcript_telemetry_coverage WHERE session_id=?",
                (session_id,),
            ).fetchone()
            if (
                row is None
                or row["status"] != "ready"
                or row["parser_version"]
                != TOOL_PARSER_VERSIONS.get(backend, f"{backend}-{TOOL_PARSER_VERSION}")
            ):
                return None
            cursor = (
                ScanCursor(
                    offset=int(row["cursor_offset"]),
                    line=None if row["cursor_line"] is None else int(row["cursor_line"]),
                    head_sha256=row["cursor_head_sha256"],
                    tail_sha256=row["cursor_tail_sha256"],
                    truncated=bool(row["cursor_truncated"]),
                )
                if row["cursor_offset"] is not None
                else None
            )
            return CoverageState(
                cursor=cursor,
                size=int(row["transcript_size"]) if row["transcript_size"] is not None else None,
                recognized=int(row["recognized_records"] or 0),
                unknown=int(row["unknown_records"] or 0),
                tools=int(row["tool_events"] or 0),
                skills=int(row["skill_events"] or 0),
                compactions=int(row["compaction_events"] or 0),
            )

        return await self._run(op)

    async def _coverage_current(
        self, session_id: str, backend: str, mtime_ns: int, size: int
    ) -> bool:
        def op() -> bool:
            row = self._db.execute(
                "SELECT transcript_mtime_ns,transcript_size,parser_version,status "
                "FROM transcript_telemetry_coverage WHERE session_id=?",
                (session_id,),
            ).fetchone()
            return bool(
                row
                and row["transcript_mtime_ns"] == mtime_ns
                and row["transcript_size"] == size
                and row["parser_version"]
                == TOOL_PARSER_VERSIONS.get(backend, f"{backend}-{TOOL_PARSER_VERSION}")
                and row["status"] == "ready"
            )

        return await self._run(op)

    async def _record_coverage_error(self, row: dict[str, Any], diagnostic: str) -> None:
        def op() -> None:
            existing = self._db.execute(
                "SELECT status,diagnostic FROM transcript_telemetry_coverage WHERE session_id=?",
                (row["id"],),
            ).fetchone()
            if existing is not None and (existing["status"], existing["diagnostic"]) == (
                "error",
                diagnostic,
            ):
                # Already recorded; a gone transcript stays gone every pass.
                return
            self._db.execute(
                "INSERT INTO transcript_telemetry_coverage"
                "(session_id,backend,project_id,parser_version,status,recognized_records,"
                "unknown_records,tool_events,skill_events,compaction_events,reconciled_at,"
                "diagnostic) VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET "
                "status=excluded.status,reconciled_at=excluded.reconciled_at,"
                "diagnostic=excluded.diagnostic",
                (
                    row["id"],
                    row["backend"],
                    row.get("project_id"),
                    TOOL_PARSER_VERSIONS.get(
                        str(row["backend"]), f"{row['backend']}-{TOOL_PARSER_VERSION}"
                    ),
                    "error",
                    0,
                    0,
                    0,
                    0,
                    0,
                    time.time(),
                    diagnostic,
                ),
            )
            self._db.commit()

        await self._run(op)

    async def _persist_transcript_scan(
        self,
        row: dict[str, Any],
        mtime_ns: int,
        size: int,
        scan: dict[str, Any],
        *,
        cursor: ScanCursor | None = None,
        prior: CoverageState | None = None,
    ) -> None:
        """Write one pass's evidence and coverage.

        With `prior`, the scan is what was appended since that coverage, and the
        coverage counts accumulate; without it the scan is a whole read and replaces
        them.
        """

        path_hash = hashlib.sha256(str(row["transcript_path"]).encode()).hexdigest()
        totals = {
            "recognized": scan["recognized"] + (prior.recognized if prior else 0),
            "unknown": scan["unknown"] + (prior.unknown if prior else 0),
            "tools": len(scan["tools"]) + (prior.tools if prior else 0),
            "skills": sum(bool(item.get("explicit_skill")) for item in scan["tools"])
            + (prior.skills if prior else 0),
            "compactions": len(scan["compactions"]) + (prior.compactions if prior else 0),
        }

        def op() -> None:
            # Pull possible live duplicates once, then batch the transcript inserts.
            # The previous per-tool SELECT made a large transcript hold swe-mux's
            # shared SQLite writer slot for tens of seconds, delaying terminal spawn.
            tool_items = scan["tools"]
            self._name_results_from_earlier_passes(tool_items)
            live_tools: dict[tuple[str, str | None], list[float]] = {}
            if tool_items:
                first_at = min(float(item["observed_at"]) for item in tool_items) - 2
                last_at = max(float(item["observed_at"]) for item in tool_items) + 2
                for live in self._db.execute(
                    "SELECT kind,raw_tool,observed_at FROM tool_events WHERE session_id=? "
                    "AND source!='reconciled_transcript' AND observed_at BETWEEN ? AND ?",
                    (row["id"], first_at, last_at),
                ).fetchall():
                    for key in ((live["kind"], live["raw_tool"]), (live["kind"], None)):
                        live_tools.setdefault(key, []).append(float(live["observed_at"]))
                for observed in live_tools.values():
                    observed.sort()

            def duplicates_live_tool(item: dict[str, Any]) -> bool:
                # A result no pass could name is matched on its kind and time alone,
                # as a whole read would have matched it on its name.
                name = None if item.get("named") is False else item["raw_tool"]
                observed = live_tools.get((item["kind"], name), [])
                target = float(item["observed_at"])
                index = bisect_left(observed, target - 2)
                return index < len(observed) and observed[index] <= target + 2

            tool_rows = [
                (
                    hashlib.sha256(item["source_identity"].encode()).hexdigest(),
                    None,
                    item["source_identity"],
                    row["id"],
                    row["id"],
                    row.get("project_id"),
                    row["backend"],
                    row.get("model"),
                    item["observed_at"],
                    "reconciled_transcript",
                    item["kind"],
                    item["raw_tool"],
                    normalize_tool(item["raw_tool"]),
                    item.get("success"),
                    item.get("exit_code"),
                    item.get("duration_ms"),
                    TOOL_PARSER_VERSIONS.get(
                        str(row["backend"]), f"{row['backend']}-{TOOL_PARSER_VERSION}"
                    ),
                    item.get("explicit_skill"),
                )
                for item in tool_items
                if not duplicates_live_tool(item)
            ]
            if tool_rows:
                self._db.executemany(
                    "INSERT OR IGNORE INTO tool_events"
                    "(id,event_seq,source_identity,session_id,agent_run_id,project_id,backend,model,"
                    "observed_at,source,kind,raw_tool,taxonomy,success,exit_code,duration_ms,"
                    "parser_version,explicit_skill) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    tool_rows,
                )

            compaction_items = scan["compactions"]
            live_compactions: list[float] = []
            if compaction_items:
                first_at = min(float(item["observed_at"]) for item in compaction_items) - 2
                last_at = max(float(item["observed_at"]) for item in compaction_items) + 2
                live_compactions = sorted(
                    float(live["observed_at"])
                    for live in self._db.execute(
                        "SELECT observed_at FROM context_compactions WHERE session_id=? "
                        "AND source!='reconciled_transcript' AND observed_at BETWEEN ? AND ?",
                        (row["id"], first_at, last_at),
                    ).fetchall()
                )

            def duplicates_live_compaction(item: dict[str, Any]) -> bool:
                target = float(item["observed_at"])
                index = bisect_left(live_compactions, target - 2)
                return index < len(live_compactions) and live_compactions[index] <= target + 2

            def compaction_row(item: dict[str, Any], event_id: str) -> tuple[Any, ...]:
                return (
                    event_id,
                    None,
                    row["id"],
                    row["id"],
                    row.get("project_id"),
                    row["backend"],
                    row.get("model"),
                    item["observed_at"],
                    "reconciled_transcript",
                    "explicit_native",
                    "high",
                    TOOL_PARSER_VERSIONS.get(
                        str(row["backend"]), f"{row['backend']}-{TOOL_PARSER_VERSION}"
                    ),
                )

            compaction_rows: list[tuple[Any, ...]] = []
            for item in compaction_items:
                native_id = str(item.get("compaction_id") or "").strip()
                if native_id:
                    # OMP reports the same native ID from its hook and JSONL.
                    # A complete transcript scan upgrades older timestamp-keyed
                    # rows to that stable identity and removes only siblings in
                    # the measured hook-to-append window. This repairs duplicate
                    # counts without discarding unrelated hook-only evidence.
                    identity = f"{row['id']}\0{row['backend']}\0{native_id}\0compaction"
                    event_id = hashlib.sha256(identity.encode()).hexdigest()
                    observed_at = float(item["observed_at"])
                    self._db.execute(
                        "DELETE FROM context_compactions WHERE session_id=? AND id!=? "
                        "AND observed_at BETWEEN ? AND ?",
                        (row["id"], event_id, observed_at - 0.25, observed_at + 0.25),
                    )
                    exists = self._db.execute(
                        "SELECT 1 FROM context_compactions WHERE id=?", (event_id,)
                    ).fetchone()
                    if not exists:
                        compaction_rows.append(compaction_row(item, event_id))
                elif not duplicates_live_compaction(item):
                    compaction_rows.append(
                        compaction_row(
                            item,
                            hashlib.sha256(item["source_identity"].encode()).hexdigest(),
                        )
                    )
            if compaction_rows:
                self._db.executemany(
                    "INSERT OR IGNORE INTO context_compactions"
                    "(id,event_seq,session_id,agent_run_id,project_id,backend,model,observed_at,"
                    "source,capability,confidence,parser_version) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    compaction_rows,
                )
            self._db.execute(
                "INSERT INTO transcript_telemetry_coverage"
                "(session_id,backend,project_id,transcript_path_hash,transcript_mtime_ns,"
                "transcript_size,parser_version,status,recognized_records,unknown_records,"
                "tool_events,skill_events,compaction_events,reconciled_at,diagnostic,"
                "cursor_offset,cursor_line,cursor_head_sha256,cursor_tail_sha256,"
                "cursor_truncated) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(session_id) DO UPDATE SET "
                "project_id=excluded.project_id,transcript_path_hash=excluded.transcript_path_hash,"
                "transcript_mtime_ns=excluded.transcript_mtime_ns,"
                "transcript_size=excluded.transcript_size,parser_version=excluded.parser_version,"
                "status=excluded.status,recognized_records=excluded.recognized_records,"
                "unknown_records=excluded.unknown_records,tool_events=excluded.tool_events,"
                "skill_events=excluded.skill_events,compaction_events=excluded.compaction_events,"
                "reconciled_at=excluded.reconciled_at,diagnostic=excluded.diagnostic,"
                "cursor_offset=excluded.cursor_offset,cursor_line=excluded.cursor_line,"
                "cursor_head_sha256=excluded.cursor_head_sha256,"
                "cursor_tail_sha256=excluded.cursor_tail_sha256,"
                "cursor_truncated=excluded.cursor_truncated",
                (
                    row["id"],
                    row["backend"],
                    row.get("project_id"),
                    path_hash,
                    mtime_ns,
                    size,
                    TOOL_PARSER_VERSIONS.get(
                        str(row["backend"]), f"{row['backend']}-{TOOL_PARSER_VERSION}"
                    ),
                    "ready",
                    totals["recognized"],
                    totals["unknown"],
                    totals["tools"],
                    totals["skills"],
                    totals["compactions"],
                    time.time(),
                    scan.get("diagnostic"),
                    cursor.offset if cursor else None,
                    cursor.line if cursor else None,
                    cursor.head_sha256 if cursor else None,
                    cursor.tail_sha256 if cursor else None,
                    int(cursor.truncated) if cursor else 0,
                ),
            )
            self._db.commit()

        await self._run(op)
        newest = max((item["observed_at"] for item in scan["compactions"]), default=None)
        if prior is not None and newest is None:
            # Nothing appended moved the summary; it already says what the earlier
            # passes found, including when the last compaction was.
            return
        await self.history.set_context_compaction_summary(
            str(row["id"]),
            totals["compactions"],
            newest,
            "explicit_native" if totals["compactions"] else None,
            "high" if totals["compactions"] else None,
        )
        if scan.get("diagnostic") is None and self.sessions is not None:
            session = self.sessions.sessions.get(str(row["id"]))
            if session is not None and session.record.agent_run_id == str(row["id"]):
                session.record.compaction_count = totals["compactions"]
                session.record.last_compaction_at = newest
                session.record.compaction_capability = (
                    "explicit_native" if totals["compactions"] else None
                )
                session.record.compaction_confidence = "high" if totals["compactions"] else None
                session.publish_update()

    def _name_results_from_earlier_passes(self, tool_items: list[dict[str, Any]]) -> None:
        """Name a result whose call an earlier pass read, from that pass's own row.

        A pass reads only what was appended, so a result whose call was appended
        earlier arrives with no name. The call's row is already here under the
        same native call id; without this the result would be filed as `tool`.
        """

        unnamed = {
            str(item["source_identity"]).replace(":tool_result:", ":tool_use:", 1): item
            for item in tool_items
            if item.get("kind") == "tool_result" and item.get("named") is False
        }
        identities = list(unnamed)
        for start in range(0, len(identities), 500):
            chunk = identities[start : start + 500]
            placeholders = ",".join("?" for _ in chunk)
            for found in self._db.execute(
                "SELECT source_identity,raw_tool FROM tool_events "
                f"WHERE source_identity IN ({placeholders})",
                chunk,
            ).fetchall():
                item = unnamed[str(found["source_identity"])]
                item["raw_tool"] = str(found["raw_tool"])
                item["named"] = True

    def _session_dimensions(self, session_id: str) -> dict[str, Any]:
        session = self.sessions.sessions.get(session_id) if self.sessions else None
        if not session:
            return {
                "agent_run_id": None,
                "project_id": None,
                "backend": "unknown",
                "model": None,
            }
        record = session.record
        return {
            "agent_run_id": record.agent_run_id,
            "project_id": record.project_id,
            "backend": record.backend,
            "model": record.model,
        }

    async def record_compaction(self, event: MuxEvent) -> None:
        if not event.session_id or event.payload.get("scope", "root") != "root":
            return
        dimensions = self._session_dimensions(event.session_id)
        backend = str(event.payload.get("backend") or dimensions["backend"])
        capability = str(event.payload.get("capability") or "explicit_native")
        confidence = str(event.payload.get("confidence") or "high")
        parser_version = f"{backend}:{event.payload.get('parser_version') or TOOL_PARSER_VERSION}"
        compaction_id = str(event.payload.get("compaction_id") or "").strip()
        event_identity = (
            f"{event.session_id}\0{backend}\0{compaction_id}\0compaction"
            if compaction_id
            else f"{event.session_id}\0{event.ts:.6f}\0{event.source}\0compaction"
        )
        event_id = hashlib.sha256(event_identity.encode()).hexdigest()

        def op() -> bool:
            cursor = self._db.execute(
                "INSERT OR IGNORE INTO context_compactions"
                "(id,event_seq,session_id,agent_run_id,project_id,backend,model,observed_at,"
                "source,capability,confidence,parser_version) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    event_id,
                    event.seq or None,
                    event.session_id,
                    dimensions["agent_run_id"],
                    dimensions["project_id"],
                    backend,
                    dimensions["model"],
                    event.ts,
                    event.source,
                    capability,
                    confidence,
                    parser_version,
                ),
            )
            self._db.commit()
            return bool(cursor.rowcount)

        inserted = await self._run(op)
        if not inserted:
            return
        session = self.sessions.sessions.get(event.session_id) if self.sessions else None
        if session:
            session.record.compaction_count += 1
            session.record.last_compaction_at = event.ts
            session.record.compaction_capability = capability
            session.record.compaction_confidence = confidence
            session.publish_update()
        if self.history:
            await self.history.record_context_compaction(
                event.session_id, event.ts, capability, confidence
            )

    async def record_tool_event(self, event: MuxEvent) -> None:
        if not event.session_id or event.payload.get("scope", "root") != "root":
            return
        dimensions = self._session_dimensions(event.session_id)
        raw_tool = str(
            event.payload.get("tool") or ("skill" if event.type == "skill_invoked" else "tool")
        )
        call_id = str(event.payload.get("call_id") or "")
        explicit_skill = event.payload.get("skill") if event.type == "skill_invoked" else None
        # Native call IDs are stable. Hook-only events have no ID, so the two-second
        # semantic bucket mirrors EventBus cross-source deduplication without merging
        # repeated calls from one source.
        source_identity = (
            f"native:{event.session_id}:{event.type}:{call_id}"
            if call_id
            else f"{event.session_id}:{event.type}:{event.source}:{event.seq or event.ts:.6f}"
        )
        event_id = hashlib.sha256(source_identity.encode()).hexdigest()
        success = event.payload.get("success")
        exit_code = event.payload.get("exit_code")
        duration = event.payload.get("duration_ms")

        def op() -> None:
            self._db.execute(
                "INSERT OR IGNORE INTO tool_events"
                "(id,event_seq,source_identity,session_id,agent_run_id,project_id,backend,model,"
                "observed_at,source,kind,raw_tool,taxonomy,success,exit_code,duration_ms,"
                "parser_version,explicit_skill) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    event_id,
                    event.seq or None,
                    source_identity,
                    event.session_id,
                    dimensions["agent_run_id"],
                    dimensions["project_id"],
                    str(event.payload.get("backend") or dimensions["backend"]),
                    dimensions["model"],
                    event.ts,
                    event.source,
                    event.type,
                    raw_tool,
                    normalize_tool(raw_tool),
                    None if success is None else int(bool(success)),
                    int(exit_code) if isinstance(exit_code, int) else None,
                    float(duration) if isinstance(duration, (int, float)) else None,
                    (
                        f"{dimensions['backend']}:"
                        f"{event.payload.get('parser_version') or TOOL_PARSER_VERSION}"
                    ),
                    str(explicit_skill) if explicit_skill else None,
                ),
            )
            self._db.commit()

        await self._run(op)

    async def record_process_observations(self, observations: list[dict[str, Any]]) -> None:
        if not observations:
            return

        def op() -> None:
            for item in observations:
                started = float(item.get("started_at") or 0)
                if not started:
                    continue
                identity_id = str(
                    item.get("identity_id")
                    or process_identity(str(item["session_id"]), int(item["pid"]), started)
                )
                now = float(item.get("last_seen") or time.time())
                first = float(item.get("first_seen") or now)
                self._db.execute(
                    "INSERT INTO process_evidence"
                    "(identity_id,pid,creation_time,session_id,agent_run_id,project_id,executable,"
                    "command_hash,parent_pid,parent_lineage_json,job_assignment,state,reason,"
                    "confidence,first_seen,last_seen,last_verified_at,exited_at,exit_evidence,"
                    "inaccessible_count,startup_revalidated,attribution_version,"
                    "attribution_source,last_attributed_at,last_job_confirmed_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(identity_id) DO UPDATE SET parent_pid=excluded.parent_pid,"
                    "parent_lineage_json=excluded.parent_lineage_json,executable=excluded.executable,"
                    "command_hash=excluded.command_hash,job_assignment=excluded.job_assignment,"
                    "state=excluded.state,reason=excluded.reason,confidence=excluded.confidence,"
                    "last_seen=excluded.last_seen,last_verified_at=excluded.last_verified_at,"
                    "exited_at=excluded.exited_at,exit_evidence=excluded.exit_evidence,"
                    "inaccessible_count=excluded.inaccessible_count,"
                    "startup_revalidated=excluded.startup_revalidated,"
                    "attribution_version=excluded.attribution_version,"
                    "attribution_source=excluded.attribution_source,"
                    "last_attributed_at=excluded.last_attributed_at,"
                    "last_job_confirmed_at=excluded.last_job_confirmed_at",
                    (
                        identity_id,
                        int(item["pid"]),
                        started,
                        str(item["session_id"]),
                        item.get("agent_run_id"),
                        item.get("project_id"),
                        item.get("executable"),
                        str(
                            item.get("command_hash") or command_hash(str(item.get("command") or ""))
                        ),
                        item.get("parent_pid"),
                        json.dumps(item.get("parent_lineage") or []),
                        str(item.get("job_assignment") or "unknown"),
                        str(item.get("evidence_state") or "active"),
                        str(item.get("evidence_reason") or "live_descendant_fingerprint_match"),
                        str(item.get("confidence") or "high"),
                        first,
                        now,
                        item.get("last_verified_at") or now,
                        item.get("exited_at"),
                        item.get("exit_evidence"),
                        int(item.get("inaccessible_count") or 0),
                        int(bool(item.get("startup_revalidated"))),
                        int(item.get("attribution_version") or 1),
                        str(item.get("attribution_source") or "legacy"),
                        item.get("last_attributed_at"),
                        item.get("last_job_confirmed_at"),
                    ),
                )
            self._db.commit()

        await self._run(op)

    async def reset_session_provider_observations(
        self, session_id: str, root_agent_run_id: str | None
    ) -> None:
        """Discard provider evidence after root-identity reconciliation.

        Tool/compaction evidence and transcript coverage are rebuildable from
        the repaired native transcript. Process fingerprints describe the real
        PTY tree, so they are retained and re-attributed to its root run.
        """

        def op() -> None:
            with self._db:
                self._db.execute("DELETE FROM tool_events WHERE session_id=?", (session_id,))
                self._db.execute(
                    "DELETE FROM context_compactions WHERE session_id=?", (session_id,)
                )
                self._db.execute(
                    "DELETE FROM transcript_telemetry_coverage WHERE session_id=?",
                    (session_id,),
                )
                self._db.execute(
                    "UPDATE process_evidence SET agent_run_id=? WHERE session_id=?",
                    (root_agent_run_id, session_id),
                )

        await self._run(op)

    async def quarantine_agent_run_provider_observations(
        self, session_id: str, false_agent_run_id: str, root_agent_run_id: str
    ) -> None:
        """Remove only telemetry attributed to a proven historical false run."""

        def op() -> None:
            with self._db:
                self._db.execute(
                    "DELETE FROM tool_events WHERE session_id=? AND agent_run_id=?",
                    (session_id, false_agent_run_id),
                )
                self._db.execute(
                    "DELETE FROM context_compactions WHERE session_id=? AND agent_run_id=?",
                    (session_id, false_agent_run_id),
                )
                self._db.execute(
                    "DELETE FROM transcript_telemetry_coverage WHERE session_id=?",
                    (session_id,),
                )
                self._db.execute(
                    "UPDATE process_evidence SET agent_run_id=? "
                    "WHERE session_id=? AND agent_run_id=?",
                    (root_agent_run_id, session_id, false_agent_run_id),
                )

        await self._run(op)

    async def process_candidates(self) -> list[dict[str, Any]]:
        def op() -> list[dict[str, Any]]:
            rows = self._db.execute(
                "SELECT * FROM process_evidence ORDER BY last_seen DESC LIMIT 4096"
            ).fetchall()
            result = []
            for row in rows:
                item = dict(row)
                item["parent_lineage"] = json.loads(item.pop("parent_lineage_json") or "[]")
                result.append(item)
            return result

        return await self._run(op)

    async def record_quota_sample(
        self,
        *,
        provider: str,
        account_id: str,
        quota: dict[str, Any],
        sampled_at: float,
        account_active: bool,
        auth_state: str,
        provider_account_uuid: str | None = None,
    ) -> dict[str, Any]:
        session_value = quota.get("session")
        weekly_value = quota.get("weekly")
        fable_value = quota.get("fable")
        session: dict[str, Any] = session_value if isinstance(session_value, dict) else {}
        weekly: dict[str, Any] = weekly_value if isinstance(weekly_value, dict) else {}
        fable: dict[str, Any] = fable_value if isinstance(fable_value, dict) else {}
        session_used = _finite(session.get("used_percent"))
        weekly_used = _finite(weekly.get("used_percent"))
        fable_used = _finite(fable.get("used_percent"))
        status = str(quota.get("status") or "error")
        freshness = "fresh" if status == "ready" else status
        window_detail = _window_detail_json(quota)

        def op() -> tuple[int, list[dict[str, Any]]]:
            cursor = self._db.execute(
                "INSERT OR IGNORE INTO quota_samples"
                "(provider,account_id,sampled_at,status,session_used,weekly_used,session_reset_at,"
                "weekly_reset_at,fable_used,fable_reset_at,source,freshness,raw_precision,error,"
                "account_active,auth_state,provider_account_uuid,window_detail) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    provider,
                    account_id,
                    sampled_at,
                    status,
                    session_used,
                    weekly_used,
                    _finite(session.get("resets_at")),
                    _finite(weekly.get("resets_at")),
                    fable_used,
                    _finite(fable.get("resets_at")),
                    quota.get("source"),
                    freshness,
                    _precision(session_used, weekly_used),
                    quota.get("error"),
                    int(account_active),
                    auth_state,
                    provider_account_uuid,
                    window_detail,
                ),
            )
            if cursor.rowcount == 0:
                row = self._db.execute(
                    "SELECT id FROM quota_samples WHERE provider=? AND account_id=? "
                    "AND sampled_at=?",
                    (provider, account_id, sampled_at),
                ).fetchone()
                sample_id = int(row["id"])
            else:
                sample_id = int(cursor.lastrowid or 0)
            generated = self._detect_resets(sample_id)
            self._db.commit()
            return sample_id, generated

        sample_id, generated = await self._run(op)
        self._note_quota_sample(sample_id)
        if self._event_bus:
            for item in generated:
                if item.get("confirmed") and item.get("classification") == "unexpected":
                    self._hold_reset_alert(provider, account_id, item)
        return {"sample_id": sample_id, "reset_events": generated}

    def _hold_reset_alert(self, provider: str, account_id: str, item: dict[str, Any]) -> None:
        """Buffer one confirmed unexpected reset behind its provider's coalescing timer.

        The provider rolls the whole plan over at once, so every enabled account of
        that provider registers the same rollover inside a single sequential refresh
        pass. Alerting per account-window turned one fact into up to `2N` chimes.
        """
        self._pending_reset_alerts.setdefault(provider, []).append(
            {
                "id": str(item["id"]),
                "account_id": account_id,
                "window": str(item["window"]),
                "confidence": str(item["confidence"]),
                "before_value": item.get("before_value"),
                "after_value": item.get("after_value"),
            }
        )
        if provider in self._reset_alert_timers:
            return
        timer = asyncio.create_task(self._coalesce_reset_alert(provider), name="quota-reset-alert")
        self._reset_alert_timers[provider] = timer

        def finished(done: asyncio.Task[None]) -> None:
            if self._reset_alert_timers.get(provider) is done:
                del self._reset_alert_timers[provider]
            if done.cancelled():
                return
            try:
                done.result()
            except Exception:
                log.exception("quota reset alert emit failed")

        timer.add_done_callback(finished)

    async def _coalesce_reset_alert(self, provider: str) -> None:
        await asyncio.sleep(self._reset_alert_coalesce_seconds)
        await self._emit_reset_alert(provider)

    async def _emit_reset_alert(self, provider: str) -> None:
        pending = self._pending_reset_alerts.pop(provider, [])
        if not pending or self._event_bus is None:
            return
        newest = pending[-1]
        # The scalar fields stay populated and keep their old meaning so an automation
        # rule matching on them still fires; `count`/`resets` describe the whole group.
        await self._event_bus.emit(
            "unexpected_quota_reset",
            source="operational_telemetry",
            reset_id=newest["id"],
            provider=provider,
            account_id=newest["account_id"],
            window=newest["window"],
            confidence=newest["confidence"],
            count=len(pending),
            resets=pending,
        )

    async def flush_reset_alerts(self) -> None:
        """Emit every held alert immediately, cancelling its timer."""
        for timer in list(self._reset_alert_timers.values()):
            timer.cancel()
        self._reset_alert_timers.clear()
        for provider in list(self._pending_reset_alerts):
            await self._emit_reset_alert(provider)

    def _detect_resets(self, sample_id: int) -> list[dict[str, Any]]:
        current = self._db.execute(
            "SELECT * FROM quota_samples WHERE id=?", (sample_id,)
        ).fetchone()
        if not current:
            return []
        # A slot whose credentials were replaced describes a different provider
        # account from that point on. Comparing across that boundary manufactures
        # quota movements that never happened, so the predecessor must be the same
        # verified account whenever the current sample knows which one it is.
        owner = current["provider_account_uuid"]
        previous = self._db.execute(
            "SELECT * FROM quota_samples WHERE provider=? AND account_id=? AND id<?"
            + (" AND provider_account_uuid=?" if owner else "")
            + " ORDER BY sampled_at DESC,id DESC LIMIT 1",
            (current["provider"], current["account_id"], sample_id, *((owner,) if owner else ())),
        ).fetchone()
        if not previous or float(current["sampled_at"]) <= float(previous["sampled_at"]):
            return []
        generated: list[dict[str, Any]] = []
        for window in ("session", "weekly"):
            before = previous[f"{window}_used"]
            after = current[f"{window}_used"]
            if before is None or after is None:
                continue
            pending = self._db.execute(
                "SELECT * FROM quota_reset_events WHERE provider=? AND account_id=? AND window=? "
                "AND classification='unexpected' AND confirmed=0 AND suppression_reason IS NULL "
                "ORDER BY observed_at DESC LIMIT 1",
                (current["provider"], current["account_id"], window),
            ).fetchone()
            pending_handled = False
            if pending:
                pending_handled = True
                age = float(current["sampled_at"]) - float(pending["observed_at"])
                # `max(2.0, int(precision == 0))` could only ever be 2.0 — the
                # precision term was dead. An integer-rounded provider genuinely
                # needs the wider band: a post-reset sample rounding 2% -> 5%
                # reads as a 3-point rebound and would suppress a real reset.
                stable_low = float(after) <= float(pending["after_value"]) + (
                    RESET_STABLE_TOLERANCE_POINTS
                    if current["raw_precision"]
                    else RESET_STABLE_TOLERANCE_POINTS_ROUNDED
                )
                candidate_sample = self._db.execute(
                    "SELECT * FROM quota_samples WHERE id=?", (pending["after_sample_id"],)
                ).fetchone()
                same_candidate_identity = bool(
                    candidate_sample
                    and int(current["account_active"]) == int(candidate_sample["account_active"])
                    and current["auth_state"] == candidate_sample["auth_state"]
                    # The slot's credential can be swapped mid-window. Confirming
                    # account X's reset with account Y's fresh low sample is the
                    # cross-account confirmation the design says is suppressed.
                    and (
                        not owner
                        or not candidate_sample["provider_account_uuid"]
                        or candidate_sample["provider_account_uuid"] == owner
                    )
                )
                expected = pending["expected_reset_at"]
                before_expected_boundary = bool(
                    expected is not None
                    and float(current["sampled_at"])
                    < float(expected) - RESET_EXPECTED_TOLERANCE_SECONDS
                )
                can_confirm = (
                    current["freshness"] == "fresh"
                    and candidate_sample is not None
                    and candidate_sample["freshness"] == "fresh"
                    and RESET_CONFIRMATION_MIN_SECONDS <= age <= RESET_CONFIRMATION_MAX_SECONDS
                    and stable_low
                    and float(after) <= RESET_UNEXPECTED_MAX_AFTER_PERCENT
                    and same_candidate_identity
                    and before_expected_boundary
                )
                if can_confirm:
                    self._db.execute(
                        "UPDATE quota_reset_events SET confirmed=1,confirmation_sample_id=?,"
                        "confirmed_at=?,confidence='high' WHERE id=?",
                        (sample_id, current["sampled_at"], pending["id"]),
                    )
                    item = dict(pending)
                    item.update(
                        confirmed=1,
                        confirmation_sample_id=sample_id,
                        confirmed_at=current["sampled_at"],
                        confidence="high",
                    )
                    generated.append(item)
                elif (
                    age > RESET_CONFIRMATION_MAX_SECONDS
                    or not stable_low
                    or not same_candidate_identity
                    or (expected is not None and not before_expected_boundary)
                ):
                    if age > RESET_CONFIRMATION_MAX_SECONDS:
                        reason = "confirmation_expired"
                    elif not stable_low:
                        reason = "value_rebounded"
                    elif not same_candidate_identity:
                        reason = "confirmation_identity_changed"
                    else:
                        reason = "scheduled_boundary_reached"
                    self._db.execute(
                        "UPDATE quota_reset_events SET suppression_reason=? WHERE id=?",
                        (reason, pending["id"]),
                    )
            drop = float(before) - float(after)
            if drop <= 0 or pending_handled:
                continue
            expected = previous[f"{window}_reset_at"]
            fresh = current["freshness"] == previous["freshness"] == "fresh"
            same_auth = (
                int(current["account_active"]) == int(previous["account_active"])
                and current["auth_state"] == previous["auth_state"]
            )
            suppression = None
            if not fresh:
                suppression = "stale_or_error_sample"
            elif not same_auth:
                suppression = "account_or_auth_transition"
            if suppression:
                classification = "uncertain"
            else:
                classification, suppression = _classify_quota_drop(
                    previous_sampled_at=float(previous["sampled_at"]),
                    observed_at=float(current["sampled_at"]),
                    expected_reset_at=float(expected) if expected is not None else None,
                    before=float(before),
                    after=float(after),
                )
            confirmed = int(classification == "scheduled" and not suppression)
            confidence = "high" if confirmed else "low" if suppression else "medium"
            reset_id = str(uuid.uuid4())
            self._db.execute(
                "INSERT INTO quota_reset_events"
                "(id,provider,account_id,window,before_sample_id,after_sample_id,before_value,"
                "after_value,expected_reset_at,observed_at,classification,confidence,confirmed,"
                "suppression_reason,created_at,confirmed_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    reset_id,
                    current["provider"],
                    current["account_id"],
                    window,
                    previous["id"],
                    current["id"],
                    before,
                    after,
                    expected,
                    current["sampled_at"],
                    classification,
                    confidence,
                    confirmed,
                    suppression,
                    time.time(),
                    current["sampled_at"] if confirmed else None,
                ),
            )
            generated.append(
                {
                    "id": reset_id,
                    "provider": current["provider"],
                    "account_id": current["account_id"],
                    "window": window,
                    "classification": classification,
                    "confidence": confidence,
                    "confirmed": confirmed,
                    "suppression_reason": suppression,
                }
            )
        return generated

    async def purge_account(
        self, provider: str, account_id: str, *, since: float | None = None
    ) -> dict[str, int]:
        """Drop durable observations filed under one account slot.

        A slot that turned out to hold another account's credentials recorded
        that other account's quota under its own ID; those rows are not evidence
        about anything and must not survive the slot. ``since`` bounds the purge
        to the period after the credentials changed hands, so a slot's genuine
        earlier history survives.
        """
        # Each table's own time column, so a bounded purge cuts at the right axis.
        tables = (
            ("quota_samples", "sampled_at"),
            ("quota_reset_events", "observed_at"),
            ("quota_usage_intervals", "interval_end"),
            ("quota_sample_rollups", None),
        )

        def op() -> dict[str, int]:
            removed: dict[str, int] = {}
            for table, column in tables:
                if since is not None and column is None:
                    # Daily rollups have no instant to cut on; a bounded purge
                    # leaves them rather than deleting whole days of good data.
                    removed[table] = 0
                    continue
                clause = f" AND {column}>=?" if since is not None else ""
                arguments: tuple[Any, ...] = (
                    (provider, account_id, since) if since is not None else (provider, account_id)
                )
                removed[table] = self._db.execute(
                    f"DELETE FROM {table} WHERE provider=? AND account_id=?{clause}",  # noqa: S608
                    arguments,
                ).rowcount
            self._db.commit()
            return removed

        return await self._run(op)

    async def latest_quota_by_account(self) -> dict[str, dict[str, Any]]:
        def op() -> dict[str, dict[str, Any]]:
            rows = self._db.execute(
                "SELECT q.* FROM quota_samples q JOIN "
                "(SELECT provider,account_id,MAX(sampled_at) sampled_at FROM quota_samples "
                "GROUP BY provider,account_id) latest ON latest.provider=q.provider "
                "AND latest.account_id=q.account_id AND latest.sampled_at=q.sampled_at"
            ).fetchall()
            result: dict[str, dict[str, Any]] = {}
            for row in rows:
                public = _quota_public(dict(row))
                for window in QUOTA_WINDOWS:
                    sources = self._window_sources(row, window) if public[window] else None
                    if sources is not None:
                        public[window]["sources"] = sources
                result[str(row["account_id"])] = public
            return result

        return await self._run(op)

    async def quota_series(
        self,
        *,
        provider: str | None = None,
        account_id: str | None = None,
        since: float | None = None,
        until: float | None = None,
        resolution: str = "daily",
        limit: int = 3650,
    ) -> dict[str, Any]:
        """Return bounded, account-aware quota timelines.

        Quota readings are provider utilization percentages, not ccusage token
        totals. Daily results combine retained rollups with the unpruned sample
        window while keeping verified provider identities distinct when a local
        account slot changes owner.
        """
        if resolution not in {"raw", "daily"}:
            raise ValueError(ui_message("operational_telemetry.603459a9c6"))
        if until is not None and since is not None and until < since:
            raise ValueError(ui_message("operational_telemetry.39293d4704"))
        limit = max(1, min(limit, 3650 if resolution == "daily" else 2000))
        if resolution == "raw" and since is None:
            since = time.time() - 7 * 86400

        def op() -> dict[str, Any]:
            raw_filters: list[str] = []
            raw_args: list[Any] = []
            if provider:
                raw_filters.append("provider=?")
                raw_args.append(provider)
            if account_id:
                raw_filters.append("account_id=?")
                raw_args.append(account_id)
            if since is not None:
                raw_filters.append("sampled_at>=?")
                raw_args.append(since)
            if until is not None:
                raw_filters.append("sampled_at<=?")
                raw_args.append(until)
            raw_where = " WHERE " + " AND ".join(raw_filters) if raw_filters else ""

            grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
            if resolution == "raw":
                rows = self._db.execute(
                    f"SELECT * FROM quota_samples{raw_where} ORDER BY sampled_at",  # noqa: S608
                    tuple(raw_args),
                ).fetchall()
                for row in rows:
                    point = _quota_public(dict(row))
                    owner = str(point.get("provider_account_uuid") or "")
                    series_key = (str(point["provider"]), str(point["account_id"]), owner)
                    grouped.setdefault(series_key, []).append(point)
            else:
                rollup_filters: list[str] = []
                rollup_args: list[Any] = []
                if provider:
                    rollup_filters.append("provider=?")
                    rollup_args.append(provider)
                if account_id:
                    rollup_filters.append("account_id=?")
                    rollup_args.append(account_id)
                if since is not None:
                    rollup_filters.append("day>=?")
                    rollup_args.append(time.strftime("%Y-%m-%d", time.gmtime(since)))
                if until is not None:
                    rollup_filters.append("day<=?")
                    rollup_args.append(time.strftime("%Y-%m-%d", time.gmtime(until)))
                rollup_where = " WHERE " + " AND ".join(rollup_filters) if rollup_filters else ""
                points: dict[tuple[str, str, str, str], dict[str, Any]] = {}
                for row in self._db.execute(
                    f"SELECT * FROM quota_sample_rollups{rollup_where}",  # noqa: S608
                    tuple(rollup_args),
                ).fetchall():
                    item = dict(row)
                    owner = str(item.get("provider_account_uuid") or "")
                    rollup_key = (
                        str(item["provider"]),
                        str(item["account_id"]),
                        owner,
                        str(item["day"]),
                    )
                    points[rollup_key] = item

                ranked_query = (
                    "WITH ranked AS (SELECT *,date(sampled_at,'unixepoch') day,"
                    "COALESCE(provider_account_uuid,'') owner,"
                    "ROW_NUMBER() OVER (PARTITION BY provider,account_id,"
                    "COALESCE(provider_account_uuid,''),date(sampled_at,'unixepoch') "
                    "ORDER BY sampled_at,id) first_rank,"
                    "ROW_NUMBER() OVER (PARTITION BY provider,account_id,"
                    "COALESCE(provider_account_uuid,''),date(sampled_at,'unixepoch') "
                    "ORDER BY sampled_at DESC,id DESC) last_rank FROM quota_samples"
                    f"{raw_where}) SELECT provider,account_id,owner provider_account_uuid,day,"
                    "COUNT(*) samples,SUM(CASE WHEN status!='ready' THEN 1 ELSE 0 END) errors,"
                    "MIN(session_used) session_min,MAX(session_used) session_max,"
                    "MAX(CASE WHEN first_rank=1 THEN session_used END) session_first,"
                    "MAX(CASE WHEN last_rank=1 THEN session_used END) session_last,"
                    "MIN(weekly_used) weekly_min,MAX(weekly_used) weekly_max,"
                    "MAX(CASE WHEN first_rank=1 THEN weekly_used END) weekly_first,"
                    "MAX(CASE WHEN last_rank=1 THEN weekly_used END) weekly_last "
                    "FROM ranked GROUP BY provider,account_id,owner,day"
                )
                for row in self._db.execute(ranked_query, tuple(raw_args)).fetchall():
                    item = dict(row)
                    sample_day_key = (
                        str(item["provider"]),
                        str(item["account_id"]),
                        str(item.get("provider_account_uuid") or ""),
                        str(item["day"]),
                    )
                    points[sample_day_key] = item
                for (item_provider, item_account, owner, _day), point in points.items():
                    grouped.setdefault((item_provider, item_account, owner), []).append(point)

            usage = self._usage_for_series(
                provider=provider,
                account_id=account_id,
                since=since,
                until=until,
                daily=resolution == "daily",
            )
            series = []
            for (item_provider, item_account, owner), values in sorted(grouped.items()):
                sort_key = "sampled_at" if resolution == "raw" else "day"
                ordered = sorted(values, key=lambda item: item[sort_key])[-limit:]
                series.append(
                    {
                        "provider": item_provider,
                        "account_id": item_account,
                        "provider_account_uuid": owner or None,
                        "identity": "verified" if owner else "legacy_unverified",
                        "points": ordered,
                        "usage": usage.get((item_provider, item_account, owner), []),
                    }
                )

            reset_filters: list[str] = []
            reset_args: list[Any] = []
            if provider:
                reset_filters.append("provider=?")
                reset_args.append(provider)
            if account_id:
                reset_filters.append("account_id=?")
                reset_args.append(account_id)
            if since is not None:
                reset_filters.append("observed_at>=?")
                reset_args.append(since)
            if until is not None:
                reset_filters.append("observed_at<=?")
                reset_args.append(until)
            reset_where = " WHERE " + " AND ".join(reset_filters) if reset_filters else ""
            resets = [
                dict(row)
                for row in self._db.execute(
                    f"SELECT * FROM quota_reset_events{reset_where} "  # noqa: S608
                    "ORDER BY observed_at DESC LIMIT 1000",
                    tuple(reset_args),
                ).fetchall()
            ]
            return {
                "schema_version": TELEMETRY_SCHEMA_VERSION,
                "interpretation": "quota_utilization_not_token_usage",
                "resolution": resolution,
                "since": since,
                "until": until,
                "series": series,
                "resets": resets,
            }

        return await self._run(op)

    async def snapshot(
        self, *, provider: str | None = None, account_id: str | None = None, limit: int = 200
    ) -> dict[str, Any]:
        limit = max(1, min(limit, 1000))

        def op() -> dict[str, Any]:
            filters = []
            args: list[Any] = []
            if provider:
                filters.append("provider=?")
                args.append(provider)
            if account_id:
                filters.append("account_id=?")
                args.append(account_id)
            where = " WHERE " + " AND ".join(filters) if filters else ""
            samples = [
                _quota_public(dict(row))
                for row in self._db.execute(
                    f"SELECT * FROM quota_samples{where} ORDER BY sampled_at DESC LIMIT ?",
                    (*args, limit),
                ).fetchall()
            ]
            resets = [
                dict(row)
                for row in self._db.execute(
                    f"SELECT * FROM quota_reset_events{where} ORDER BY observed_at DESC LIMIT ?",
                    (*args, limit),
                ).fetchall()
            ]
            usage_where = f"{where} AND" if where else " WHERE"
            usage_intervals = [
                usage_interval_public(row)
                for row in self._db.execute(
                    f"SELECT * FROM quota_usage_intervals{usage_where} "  # noqa: S608
                    f"({QUOTA_RISE_FILTER}) ORDER BY interval_end DESC LIMIT ?",
                    (*args, limit),
                ).fetchall()
            ]
            tool_rows = self._db.execute(
                "SELECT backend,COALESCE(model,'unknown') model,COALESCE(project_id,'') project_id,"
                "session_id,taxonomy,raw_tool,COUNT(*) events,"
                "SUM(CASE WHEN kind='tool_use' THEN 1 ELSE 0 END) uses,"
                "SUM(CASE WHEN kind='tool_result' AND success=0 THEN 1 ELSE 0 END) errors,"
                "AVG(duration_ms) average_duration_ms FROM tool_events "
                "GROUP BY backend,COALESCE(model,'unknown'),COALESCE(project_id,''),"
                "session_id,taxonomy,raw_tool "
                "ORDER BY events DESC LIMIT ?",
                (limit,),
            ).fetchall()
            skill_rows = self._db.execute(
                "SELECT explicit_skill,backend,COALESCE(project_id,'') project_id,COUNT(*) uses,"
                "MAX(observed_at) last_used_at FROM tool_events WHERE explicit_skill IS NOT NULL "
                "GROUP BY explicit_skill,backend,COALESCE(project_id,'') "
                "ORDER BY uses DESC LIMIT ?",
                (limit,),
            ).fetchall()
            compactions = self._db.execute(
                "SELECT session_id,backend,COALESCE(project_id,'') project_id,COUNT(*) count,"
                "MAX(observed_at) last_compaction_at,MAX(capability) capability,"
                "MIN(confidence) confidence FROM context_compactions "
                "GROUP BY session_id,backend,COALESCE(project_id,'') "
                "ORDER BY last_compaction_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            coverage = self._db.execute(
                "SELECT * FROM transcript_telemetry_coverage ORDER BY reconciled_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return {
                "schema_version": TELEMETRY_SCHEMA_VERSION,
                "interpretation": "observational_correlation_only",
                "quota": {
                    "samples": samples,
                    "resets": resets,
                    "usage_intervals": usage_intervals,
                    "rollups": [
                        dict(row)
                        for row in self._db.execute(
                            f"SELECT * FROM quota_sample_rollups{where} ORDER BY day DESC LIMIT ?",
                            (*args, limit),
                        ).fetchall()
                    ],
                },
                "tools": {
                    "metrics": [dict(row) for row in tool_rows],
                    "skills": [dict(row) for row in skill_rows],
                    "unknown_or_unmapped": sum(
                        int(row["events"]) for row in tool_rows if row["taxonomy"] == "unmapped"
                    ),
                    "parser_version": TOOL_PARSER_VERSION,
                    "parser_versions": TOOL_PARSER_VERSIONS,
                    "coverage": [dict(row) for row in coverage],
                },
                "compactions": [dict(row) for row in compactions],
            }

        return await self._run(op)

    async def reset_summary(self, *, limit: int = 100) -> dict[str, Any]:
        """Every unreviewed confirmed unexpected reset, newest first.

        The whole set, not just the newest row: one provider rollover produces one row
        per enabled account, and surfacing them one at a time made the user triage the
        same fact N times. `count` is the true total even when `items` is capped.
        """

        def op() -> dict[str, Any]:
            rows = self._db.execute(
                "SELECT * FROM quota_reset_events WHERE classification='unexpected' "
                "AND confirmed=1 AND suppression_reason IS NULL AND review_status IS NULL "
                "ORDER BY confirmed_at DESC LIMIT ?",
                (max(1, min(limit, 1000)),),
            ).fetchall()
            count = self._db.execute(
                "SELECT COUNT(*) count FROM quota_reset_events WHERE classification='unexpected' "
                "AND confirmed=1 AND suppression_reason IS NULL AND review_status IS NULL"
            ).fetchone()["count"]
            return {"count": count, "items": [dict(row) for row in rows]}

        return await self._run(op)

    async def review_quota_resets(
        self, reset_ids: list[str], resolution: str
    ) -> list[dict[str, Any]]:
        """Resolve a whole group of reset evidence in one write.

        `seen` is an acknowledgement rather than a classification, and it lives here
        rather than in browser storage on purpose: the evidence is one server-side
        fact, so dismissing it at the desk has to silence the phone too.

        `manual_usage` says a person reset the limit themselves. It was Codex-only while
        Codex was the only provider that offered one; Claude does too, and which
        providers do is theirs to change, so any row may carry it.
        """
        if resolution not in {"seen", "manual_usage", "discarded"}:
            raise ValueError(ui_message("operational_telemetry.df0e3541f5"))
        if not reset_ids:
            raise ValueError(ui_message("operational_telemetry.3a955282af"))

        def op() -> list[dict[str, Any]]:
            # Validate the whole group first: a half-applied review would leave the
            # user staring at the remainder of an alert they thought they resolved.
            for reset_id in reset_ids:
                row = self._db.execute(
                    "SELECT 1 FROM quota_reset_events WHERE id=?", (reset_id,)
                ).fetchone()
                if row is None:
                    raise NotFound(reset_id, kind="quota reset")
            reviewed_at = time.time()
            self._db.executemany(
                "UPDATE quota_reset_events SET review_status=?,reviewed_at=? WHERE id=?",
                [(resolution, reviewed_at, reset_id) for reset_id in reset_ids],
            )
            self._db.commit()
            placeholders = ",".join("?" * len(reset_ids))
            rows = self._db.execute(
                f"SELECT * FROM quota_reset_events WHERE id IN ({placeholders})",  # noqa: S608
                tuple(reset_ids),
            ).fetchall()
            order = {reset_id: index for index, reset_id in enumerate(reset_ids)}
            return sorted((dict(row) for row in rows), key=lambda item: order[item["id"]])

        return await self._run(op)

    async def record_notification_decision(
        self,
        *,
        candidate_id: str,
        event_ts: float,
        event_seq: int,
        session_id: str,
        event_type: str,
        category: str,
        stage: str,
        plan_verdict: str,
        outcome: str,
        profile: str | None = None,
        reason: str | None = None,
        decided_at: float | None = None,
    ) -> None:
        """Append one content-free notification planning or delivery decision."""

        bounded = {
            "candidate_id": (candidate_id, 64),
            "session_id": (session_id, 256),
            "event_type": (event_type, 64),
            "category": (category, 32),
            "stage": (stage, 32),
            "plan_verdict": (plan_verdict, 32),
            "outcome": (outcome, 32),
        }
        for name, (value, limit) in bounded.items():
            if not value or len(value) > limit:
                raise ValueError(
                    ui_message("operational_telemetry.605adb3d45", value1=name, value2=limit)
                )
        if profile not in {None, "desktop", "mobile"}:
            raise ValueError(ui_message("operational_telemetry.e6c9988421"))
        if reason is not None and (not reason or len(reason) > 64):
            raise ValueError(ui_message("operational_telemetry.b78c7c649e"))
        recorded_at = time.time() if decided_at is None else decided_at

        def op() -> None:
            self._db.execute(
                "INSERT INTO notification_decisions"
                "(candidate_id,decided_at,event_ts,event_seq,session_id,event_type,category,"
                "stage,profile,plan_verdict,outcome,reason) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    candidate_id,
                    recorded_at,
                    event_ts,
                    event_seq,
                    session_id,
                    event_type,
                    category,
                    stage,
                    profile,
                    plan_verdict,
                    outcome,
                    reason,
                ),
            )
            self._db.commit()

        await self._run(op)

    async def notification_decision_summary(
        self,
        *,
        since: float,
        until: float | None = None,
    ) -> dict[str, Any]:
        """Summarize notification candidates and outcomes over a bounded window."""

        end = time.time() if until is None else until
        if not math.isfinite(since) or not math.isfinite(end) or since >= end:
            raise ValueError(ui_message("operational_telemetry.254bce1a9a"))

        def op() -> dict[str, Any]:
            totals = self._db.execute(
                "SELECT COUNT(*) records,COUNT(DISTINCT candidate_id) candidates "
                "FROM notification_decisions WHERE decided_at>=? AND decided_at<?",
                (since, end),
            ).fetchone()
            grouped = self._db.execute(
                "SELECT category,stage,profile,plan_verdict,outcome,reason,COUNT(*) decisions,"
                "COUNT(DISTINCT candidate_id) candidates FROM notification_decisions "
                "WHERE decided_at>=? AND decided_at<? "
                "GROUP BY category,stage,profile,plan_verdict,outcome,reason "
                "ORDER BY category,stage,profile,plan_verdict,outcome,reason",
                (since, end),
            ).fetchall()
            waiting = self._db.execute(
                "SELECT "
                "COUNT(DISTINCT CASE WHEN stage='classification' THEN candidate_id END) candidates,"
                "COUNT(DISTINCT CASE WHEN stage='classification' AND outcome='held' "
                "THEN candidate_id END) held,"
                "COUNT(DISTINCT CASE WHEN stage='classification' AND outcome='suppressed' "
                "THEN candidate_id END) classification_suppressed,"
                "COUNT(DISTINCT CASE WHEN stage='settle' AND outcome='cancelled' "
                "THEN candidate_id END) settle_cancelled,"
                "COUNT(DISTINCT CASE WHEN stage='settle' AND outcome='survived' "
                "THEN candidate_id END) settle_survived,"
                "SUM(CASE WHEN outcome='delivered' THEN 1 ELSE 0 END) delivered,"
                "COUNT(DISTINCT CASE WHEN outcome='delivered' THEN candidate_id END) "
                "delivered_candidates,"
                "SUM(CASE WHEN outcome='failed' THEN 1 ELSE 0 END) failed "
                "FROM notification_decisions WHERE category='waiting' "
                "AND decided_at>=? AND decided_at<?",
                (since, end),
            ).fetchone()
            by_category: dict[str, list[dict[str, Any]]] = {}
            for row in grouped:
                item = dict(row)
                category = str(item.pop("category"))
                by_category.setdefault(category, []).append(item)
            waiting_summary = dict(waiting)
            hours = (end - since) / 3600
            waiting_summary["delivered_per_10_hours"] = round(
                float(waiting_summary["delivered"]) * 10 / hours, 3
            )
            return {
                "schema_version": 1,
                "since": since,
                "until": end,
                "hours": round(hours, 3),
                "records": int(totals["records"]),
                "candidates": int(totals["candidates"]),
                "by_category": by_category,
                "waiting": waiting_summary,
            }

        return await self._run(op)

    async def prune(self, *, process_retention_days: int = 30) -> dict[str, int]:
        now = time.time()
        quota_cutoff = now - self.retention_days * 86400
        process_cutoff = now - process_retention_days * 86400

        def op() -> dict[str, int]:
            old = self._db.execute(
                "SELECT provider,account_id,COALESCE(provider_account_uuid,'') "
                "provider_account_uuid,date(sampled_at,'unixepoch') day,COUNT(*) samples,"
                "SUM(CASE WHEN status!='ready' THEN 1 ELSE 0 END) errors,"
                "MIN(session_used) session_min,MAX(session_used) session_max,"
                "(SELECT session_used FROM quota_samples q2 WHERE q2.provider=q.provider "
                "AND q2.account_id=q.account_id AND date(q2.sampled_at,'unixepoch')="
                "date(q.sampled_at,'unixepoch') AND COALESCE(q2.provider_account_uuid,'')="
                "COALESCE(q.provider_account_uuid,'') ORDER BY q2.sampled_at LIMIT 1) "
                "session_first,"
                "(SELECT session_used FROM quota_samples q2 WHERE q2.provider=q.provider "
                "AND q2.account_id=q.account_id AND date(q2.sampled_at,'unixepoch')="
                "date(q.sampled_at,'unixepoch') AND COALESCE(q2.provider_account_uuid,'')="
                "COALESCE(q.provider_account_uuid,'') ORDER BY q2.sampled_at DESC LIMIT 1) "
                "session_last,"
                "MIN(weekly_used) weekly_min,MAX(weekly_used) weekly_max,"
                "(SELECT weekly_used FROM quota_samples q2 WHERE q2.provider=q.provider "
                "AND q2.account_id=q.account_id AND date(q2.sampled_at,'unixepoch')="
                "date(q.sampled_at,'unixepoch') AND COALESCE(q2.provider_account_uuid,'')="
                "COALESCE(q.provider_account_uuid,'') ORDER BY q2.sampled_at LIMIT 1) weekly_first,"
                "(SELECT weekly_used FROM quota_samples q2 WHERE q2.provider=q.provider "
                "AND q2.account_id=q.account_id AND date(q2.sampled_at,'unixepoch')="
                "date(q.sampled_at,'unixepoch') AND COALESCE(q2.provider_account_uuid,'')="
                "COALESCE(q.provider_account_uuid,'') ORDER BY q2.sampled_at DESC LIMIT 1) "
                "weekly_last FROM quota_samples q WHERE sampled_at<? GROUP BY provider,"
                "account_id,provider_account_uuid,day",
                (quota_cutoff,),
            ).fetchall()
            for row in old:
                self._db.execute(
                    # Named columns so a future rollup column cannot silently
                    # break this write (or a rolled-back build's copy of it).
                    "INSERT OR REPLACE INTO quota_sample_rollups"
                    "(provider,account_id,provider_account_uuid,day,samples,errors,"
                    "session_min,session_max,"
                    "session_first,session_last,weekly_min,weekly_max,weekly_first,"
                    "weekly_last) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    tuple(row),
                )
            deleted_samples = self._db.execute(
                "DELETE FROM quota_samples WHERE sampled_at<?", (quota_cutoff,)
            ).rowcount
            deleted_processes = self._db.execute(
                "DELETE FROM process_evidence WHERE last_seen<? AND state NOT IN "
                "('active','escaped','suspected_orphan')",
                (process_cutoff,),
            ).rowcount
            self._db.execute("DELETE FROM tool_events WHERE observed_at<?", (quota_cutoff,))
            self._db.execute("DELETE FROM context_compactions WHERE observed_at<?", (quota_cutoff,))
            self._db.execute("DELETE FROM quota_reset_events WHERE observed_at<?", (quota_cutoff,))
            self._db.execute(
                "DELETE FROM quota_usage_intervals WHERE interval_end<?", (quota_cutoff,)
            )
            deleted_notification_decisions = self._db.execute(
                "DELETE FROM notification_decisions WHERE decided_at<?", (quota_cutoff,)
            ).rowcount
            deleted_loop_stalls = self._db.execute(
                "DELETE FROM loop_stalls WHERE started_at<?", (quota_cutoff,)
            ).rowcount
            rollup_cutoff = time.strftime(
                "%Y-%m-%d",
                time.gmtime(now - min(3650, self.retention_days * 10) * 86400),
            )
            self._db.execute("DELETE FROM quota_sample_rollups WHERE day<?", (rollup_cutoff,))
            try:
                self._db.execute(
                    "DELETE FROM transcript_telemetry_coverage WHERE session_id NOT IN "
                    "(SELECT id FROM history)"
                )
            except sqlite3.OperationalError:
                pass
            self._db.commit()
            return {
                "quota_samples": deleted_samples,
                "processes": deleted_processes,
                "notification_decisions": deleted_notification_decisions,
                "loop_stalls": deleted_loop_stalls,
            }

        return await self._run(op)

    async def record_loop_stall(self, record: Mapping[str, Any]) -> None:
        """Keep one explained event-loop stall (`stall_watchdog.StallRecord.as_dict`).

        Bounded on the way in: frames and busy threads are already capped by the
        watchdog, and the JSON columns are truncated to a fixed budget so a
        pathological dump cannot grow the row. The trace file holds the full text.
        """
        started_at = float(record.get("started_at") or time.time())
        duration = float(record.get("duration_seconds") or 0.0)
        if duration <= 0:
            raise ValueError(ui_message("operational_telemetry.8642daaa34"))
        main_frames = [str(frame) for frame in list(record.get("main_thread") or [])[:40]]
        busy = [
            {
                "name": str(item.get("name", "?"))[:64],
                "ident": int(item.get("ident") or 0),
                "frames": [str(frame) for frame in list(item.get("frames") or [])[:40]],
                "cpu_seconds": _finite(item.get("cpu_seconds")),
            }
            for item in list(record.get("busy_threads") or [])[:12]
            if isinstance(item, Mapping)
        ]
        main_leaf = main_frames[0][:256] if main_frames else None
        row = (
            started_at,
            duration,
            1 if record.get("canary_starved") else 0,
            int(record.get("dumps") or 0),
            main_leaf,
            json.dumps(main_frames)[:16_000],
            json.dumps(busy)[:32_000],
            json.dumps(dict(record.get("host") or {}), default=str)[:2_000],
            str(record.get("trace_path") or "")[:512] or None,
            _bounded_json(dict(record.get("diagnosis") or {}), 8_000),
        )

        def op() -> None:
            self._db.execute(
                "INSERT INTO loop_stalls(started_at,duration_seconds,canary_starved,dumps,"
                "main_leaf,main_frames_json,busy_threads_json,host_json,trace_path,"
                "diagnosis_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
                row,
            )
            self._db.commit()

        await self._run(op)

    async def recent_loop_stalls(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """The most recent explained stalls, newest first."""
        bounded = max(1, min(int(limit), 200))

        def op() -> list[dict[str, Any]]:
            rows = self._db.execute(
                "SELECT started_at,duration_seconds,canary_starved,dumps,main_leaf,"
                "main_frames_json,busy_threads_json,host_json,trace_path,diagnosis_json "
                "FROM loop_stalls "
                "ORDER BY started_at DESC LIMIT ?",
                (bounded,),
            ).fetchall()
            result: list[dict[str, Any]] = []
            for row in rows:
                result.append(
                    {
                        "started_at": float(row["started_at"]),
                        "duration_seconds": float(row["duration_seconds"]),
                        "canary_starved": bool(row["canary_starved"]),
                        "dumps": int(row["dumps"]),
                        "main_leaf": row["main_leaf"],
                        "main_thread": _json_list(row["main_frames_json"]),
                        "busy_threads": _json_list(row["busy_threads_json"]),
                        "host": _json_dict(row["host_json"]),
                        "trace_path": row["trace_path"],
                        "diagnosis": _json_dict(row["diagnosis_json"]),
                    }
                )
            return result

        return await self._run(op)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._executor.submit(self._db.close).result()
        self._executor.shutdown(wait=True)


def scan_native_telemetry(
    path: Path | list[dict[str, Any]],
    backend: Backend,
    session_id: str,
    project_id: str | None,
    model: str | None,
) -> dict[str, Any]:
    """Parse explicit telemetry from one conversation's records, whole.

    ``path`` is a native JSONL transcript, or an already-projected record list for a
    harness that keeps its conversation in a store and therefore has no file to
    bound by bytes (`opencode_store.conversation_records`).

    Prompt and result bodies are never retained. Files above 32 MiB are scanned from
    the tail so startup work stays bounded; coverage reports that limitation. The
    reconcilers read past a cursor instead (`scan_native_telemetry_since`); this is
    the whole-file form the audit tool and the fixtures use.
    """
    del project_id, model
    if isinstance(path, list):
        return reduce_native_records(
            list(enumerate(path)), backend, session_id, base_time=time.time()
        )
    read = read_appended(path, None)
    return reduce_native_records(
        read.records,
        backend,
        session_id,
        base_time=path.stat().st_mtime,
        truncated=read.cursor.truncated,
    )


def scan_native_telemetry_since(
    path: Path, backend: Backend, session_id: str, cursor: ScanCursor | None
) -> tuple[dict[str, Any], AppendedRecords]:
    """Parse only what was appended to a transcript since `cursor`.

    The scan describes the appended records alone; its `diagnostic` still reports a
    coverage that began at a tail window, because the records before that window
    were never read by any pass that continued from it.
    """

    read = read_appended(path, cursor)
    scan = reduce_native_records(
        read.records,
        backend,
        session_id,
        base_time=path.stat().st_mtime,
        truncated=read.cursor.truncated,
    )
    return scan, read


def reduce_native_records(
    records: list[tuple[int, dict[str, Any]]],
    backend: Backend,
    session_id: str,
    *,
    base_time: float,
    truncated: bool = False,
) -> dict[str, Any]:
    """Explicit tool, skill, and compaction evidence from numbered native records.

    Each record's number is its absolute line in the transcript (its position in a
    store projection), so an identity built from it names the same record however
    much of the file a read covered. Every item carries that number as `line`.
    A result whose call was read by an earlier pass has no name here; it reports
    `call_id` so a store can name it from what it already holds.
    """

    tools: list[dict[str, Any]] = []
    compactions: list[dict[str, Any]] = []
    recognized = 0
    unknown = 0
    names: dict[str, str] = {}
    agy_pending: list[str] = []

    def observed(record: dict[str, Any], index: int) -> float:
        value = record.get("timestamp") or record.get("created_at")
        if isinstance(value, (int, float)):
            return float(value) / 1000 if float(value) > 10_000_000_000 else float(value)
        if isinstance(value, str):
            try:
                from datetime import datetime

                return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
            except ValueError:
                pass
        return base_time + index / 1_000_000

    # Items are stamped with their record's line once the next record starts, so
    # the dialect branches below can `continue` freely.
    stamped_tools = stamped_compactions = 0
    last_index = 0
    for index, record in records:
        for item in tools[stamped_tools:]:
            item["line"] = last_index
        for item in compactions[stamped_compactions:]:
            item["line"] = last_index
        stamped_tools, stamped_compactions, last_index = len(tools), len(compactions), index
        when = observed(record, index)
        if backend == "claude":
            outer = str(record.get("type") or "")
            if outer not in {
                "assistant",
                "user",
                "system",
                "ai-title",
                "attachment",
                "file-history-delta",
                "file-history-snapshot",
                "last-prompt",
                "mode",
                "permission-mode",
                "queue-operation",
            }:
                unknown += 1
                continue
            recognized += 1
            message = record.get("message") if isinstance(record.get("message"), dict) else {}
            content = message.get("content") if isinstance(message, dict) else []
            if isinstance(content, list):
                for block_index, block in enumerate(content):
                    if not isinstance(block, dict):
                        continue
                    kind = block.get("type")
                    if kind == "tool_use":
                        call_id = str(block.get("id") or f"line-{index}-{block_index}")
                        name = str(block.get("name") or "tool")
                        names[call_id] = name
                        skill = None
                        claude_input = block.get("input")
                        if name.lower() == "skill" and isinstance(claude_input, dict):
                            candidate = claude_input.get("skill") or claude_input.get("name")
                            skill = candidate.strip()[:200] if isinstance(candidate, str) else None
                        tools.append(
                            {
                                "source_identity": f"native:{session_id}:tool_use:{call_id}",
                                "observed_at": when,
                                "kind": "tool_use",
                                "raw_tool": name,
                                "explicit_skill": skill,
                            }
                        )
                    elif kind == "tool_result":
                        call_id = str(block.get("tool_use_id") or f"line-{index}-{block_index}")
                        tools.append(
                            {
                                "source_identity": f"native:{session_id}:tool_result:{call_id}",
                                "observed_at": when,
                                "kind": "tool_result",
                                "raw_tool": names.get(call_id, "tool"),
                                "named": call_id in names,
                                "success": int(not bool(block.get("is_error"))),
                            }
                        )
            subtype = str(record.get("subtype") or "")
            if outer == "system" and subtype in {
                "compact_boundary",
                "context_compacted",
                "compaction",
            }:
                compactions.append(
                    {
                        "source_identity": f"native:{session_id}:compaction:{index}",
                        "observed_at": when,
                    }
                )
        elif backend == "codex":
            payload_value = record.get("payload")
            codex_payload: dict[str, Any] = payload_value if isinstance(payload_value, dict) else {}
            payload_type = str(codex_payload.get("type") or "")
            outer = str(record.get("type") or "")
            known = payload_type in CODEX_KNOWN_PAYLOADS or outer in CODEX_KNOWN_OUTER_RECORDS
            if not known:
                unknown += 1
                continue
            recognized += 1
            if payload_type in {"function_call", "custom_tool_call"}:
                call_id = str(
                    codex_payload.get("call_id") or codex_payload.get("id") or f"line-{index}"
                )
                name = str(codex_payload.get("name") or "tool")
                names[call_id] = name
                explicit_skill = codex_payload.get("skill") or codex_payload.get("skill_name")
                tools.append(
                    {
                        "source_identity": f"native:{session_id}:tool_use:{call_id}",
                        "observed_at": when,
                        "kind": "tool_use",
                        "raw_tool": name,
                        "explicit_skill": (
                            explicit_skill.strip()[:200]
                            if name.lower() == "skill" and isinstance(explicit_skill, str)
                            else None
                        ),
                    }
                )
            elif payload_type in {
                "function_call_output",
                "custom_tool_call_output",
                "exec_command_end",
            }:
                call_id = str(
                    codex_payload.get("call_id") or codex_payload.get("id") or f"line-{index}"
                )
                exit_code = codex_payload.get("exit_code")
                result_success = not bool(codex_payload.get("is_error")) and exit_code in {
                    None,
                    0,
                }
                tools.append(
                    {
                        "source_identity": f"native:{session_id}:tool_result:{call_id}",
                        "observed_at": when,
                        "kind": "tool_result",
                        "raw_tool": names.get(call_id, str(codex_payload.get("name") or "tool")),
                        "named": call_id in names or bool(codex_payload.get("name")),
                        "success": int(result_success),
                        "exit_code": exit_code if isinstance(exit_code, int) else None,
                        "duration_ms": _finite(codex_payload.get("duration_ms")),
                    }
                )
            elif payload_type in {"patch_apply_end", "mcp_tool_call_end", "web_search_end"}:
                name = {
                    "patch_apply_end": "apply_patch",
                    "mcp_tool_call_end": "mcp_tool",
                    "web_search_end": "web_search",
                }[payload_type]
                status = str(codex_payload.get("status") or "")
                explicit_success = codex_payload.get("success")
                tools.append(
                    {
                        "source_identity": (
                            f"native:{session_id}:tool_result:{payload_type}:{index}"
                        ),
                        "observed_at": when,
                        "kind": "tool_result",
                        "raw_tool": name,
                        "success": int(
                            bool(explicit_success)
                            if explicit_success is not None
                            else status not in {"failed", "error"}
                        ),
                        "duration_ms": _finite(codex_payload.get("duration_ms")),
                    }
                )
            if payload_type == "context_compacted" or outer == "compacted":
                compactions.append(
                    {
                        "source_identity": f"native:{session_id}:compaction:{index}",
                        "observed_at": when,
                    }
                )
        elif backend == "shell":
            unknown += 1
        elif backend == "opencode":
            # Records projected from `opencode.db` (`opencode_store`): one per
            # message, with its tool calls as parts rather than as separate records.
            # A tool part carries its own completion, so a single part yields both
            # the use and the result and there is no id to carry between records.
            if str(record.get("type") or "") != "message":
                unknown += 1
                continue
            recognized += 1
            opencode_message = record.get("message")
            if not isinstance(opencode_message, dict):
                continue
            if str(opencode_message.get("role") or "") != "assistant":
                continue
            parts = record.get("parts")
            for part_index, part in enumerate(parts if isinstance(parts, list) else []):
                if not isinstance(part, dict) or part.get("type") != "tool":
                    continue
                call_id = str(part.get("callID") or f"line-{index}-{part_index}")
                name = str(part.get("tool") or "tool")
                state = part.get("state")
                state = state if isinstance(state, dict) else {}
                tools.append(
                    {
                        "source_identity": f"native:{session_id}:tool_use:{call_id}",
                        "observed_at": when,
                        "kind": "tool_use",
                        "raw_tool": name,
                        "explicit_skill": None,
                    }
                )
                status = str(state.get("status") or "")
                if status not in {"completed", "error"}:
                    # Still running, or abandoned mid-turn. A result that has not
                    # happened is not recorded as one.
                    continue
                timing = state.get("time")
                timing = timing if isinstance(timing, dict) else {}
                start = _finite(timing.get("start"))
                end = _finite(timing.get("end"))
                tools.append(
                    {
                        "source_identity": f"native:{session_id}:tool_result:{call_id}",
                        "observed_at": when,
                        "kind": "tool_result",
                        "raw_tool": name,
                        "success": int(status == "completed"),
                        # opencode stamps milliseconds on both ends, so the
                        # difference is already the unit this column holds.
                        "duration_ms": (
                            end - start if start is not None and end is not None else None
                        ),
                    }
                )
        elif backend == "omp" or backend == "pi":
            outer = str(record.get("type") or "")
            known_records = OMP_KNOWN_RECORDS if backend == "omp" else PI_KNOWN_RECORDS
            if outer not in known_records:
                unknown += 1
                continue
            recognized += 1
            if outer == "compaction":
                compaction_id = str(record.get("id") or f"line-{index}")
                compactions.append(
                    {
                        "source_identity": (f"native:{session_id}:compaction:{compaction_id}"),
                        "compaction_id": compaction_id,
                        "observed_at": when,
                    }
                )
                continue
            if outer != "message":
                continue
            omp_message_value = record.get("message")
            omp_message: dict[str, Any] = (
                omp_message_value if isinstance(omp_message_value, dict) else {}
            )
            role = str(omp_message.get("role") or "")
            if role == "assistant":
                content = omp_message.get("content")
                if not isinstance(content, list):
                    continue
                for block_index, block in enumerate(content):
                    if not isinstance(block, dict) or block.get("type") != "toolCall":
                        continue
                    call_id = str(
                        block.get("id") or block.get("toolCallId") or f"line-{index}-{block_index}"
                    )
                    name = str(block.get("name") or "tool")
                    names[call_id] = name
                    arguments = block.get("arguments")
                    arguments = arguments if isinstance(arguments, dict) else {}
                    skill_value = arguments.get("skill") or arguments.get("name")
                    explicit_skill = (
                        skill_value.strip()[:200]
                        if name.casefold() == "skill" and isinstance(skill_value, str)
                        else None
                    )
                    tools.append(
                        {
                            "source_identity": (f"native:{session_id}:tool_use:{call_id}"),
                            "observed_at": when,
                            "kind": "tool_use",
                            "raw_tool": name,
                            "explicit_skill": explicit_skill,
                        }
                    )
            elif role == "toolResult":
                call_id = str(omp_message.get("toolCallId") or f"line-{index}")
                name = names.get(call_id, str(omp_message.get("toolName") or "tool"))
                tools.append(
                    {
                        "source_identity": (f"native:{session_id}:tool_result:{call_id}"),
                        "observed_at": when,
                        "kind": "tool_result",
                        "raw_tool": name,
                        "named": call_id in names or bool(omp_message.get("toolName")),
                        "success": int(not bool(omp_message.get("isError"))),
                        "duration_ms": _finite(omp_message.get("duration")),
                    }
                )
        elif backend == "agy":
            # Calls carry no id, so a result answers the oldest unanswered call of the
            # latest planner response (`agy_records.py`); the synthesized ids are the
            # ones the live observer and the Transcript view use.
            kind = agy_records.record_type(record)
            if kind not in agy_records.KNOWN_RECORD_TYPES:
                unknown += 1
                continue
            recognized += 1
            if kind == agy_records.PLANNER_RESPONSE:
                agy_pending = []
                for call_index, (name, _args) in enumerate(agy_records.tool_calls(record)):
                    call_id = agy_records.call_id(record, call_index)
                    names[call_id] = name
                    agy_pending.append(call_id)
                    tools.append(
                        {
                            "source_identity": f"native:{session_id}:tool_use:{call_id}",
                            "observed_at": when,
                            "kind": "tool_use",
                            "raw_tool": name,
                            "explicit_skill": None,
                        }
                    )
            elif kind == agy_records.GENERIC:
                call_id = agy_pending.pop(0) if agy_pending else f"line-{index}"
                tools.append(
                    {
                        "source_identity": f"native:{session_id}:tool_result:{call_id}",
                        "observed_at": when,
                        "kind": "tool_result",
                        "raw_tool": names.get(call_id, "tool"),
                        "named": call_id in names,
                        "success": int(not agy_records.result_failed(record)),
                    }
                )
        else:
            assert_never(backend)
    for item in tools[stamped_tools:]:
        item["line"] = last_index
    for item in compactions[stamped_compactions:]:
        item["line"] = last_index
    return {
        "tools": tools,
        "compactions": compactions,
        "recognized": recognized,
        "unknown": unknown,
        "diagnostic": "tail_32_mib_only" if truncated else None,
    }


def _json_list(text: object) -> list[Any]:
    """A JSON array column read back, or an empty list for anything else."""
    try:
        value = json.loads(str(text or "[]"))
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def _bounded_json(value: dict[str, Any], limit: int) -> str:
    """``value`` as JSON within ``limit`` characters, and always valid JSON.

    Slicing a serialised object can cut it mid-token, which reads back as an empty
    dict and loses the whole record. Over budget, the largest list fields are
    halved until it fits, and a value that still does not fit keeps its scalars.
    """
    text = json.dumps(value, default=str)
    trimmed = dict(value)
    while len(text) > limit:
        lists = [key for key, item in trimmed.items() if isinstance(item, list) and item]
        if not lists:
            scalars = {
                key: item
                for key, item in trimmed.items()
                if isinstance(item, (str, int, float, bool)) or item is None
            }
            return json.dumps(scalars, default=str)[:limit]
        key = max(lists, key=lambda name: len(json.dumps(trimmed[name], default=str)))
        trimmed[key] = trimmed[key][: len(trimmed[key]) // 2]
        text = json.dumps(trimmed, default=str)
    return text


def _json_dict(text: object) -> dict[str, Any]:
    """A JSON object column read back, or an empty dict for anything else."""
    try:
        value = json.loads(str(text or "{}"))
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _finite(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


#: Bounds on what one sample's `window_detail` may hold: it is a provider's answer,
#: and its size is not this store's to assume.
MAX_DETAIL_WINDOWS = 16
MAX_DETAIL_TEXT = 80


def _window_detail_json(quota: dict[str, Any]) -> str | None:
    """The windows beyond the fixed columns, as the JSON `window_detail` stores."""
    windows: list[dict[str, Any]] = []
    raw = quota.get("extra_windows")
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict) or len(windows) >= MAX_DETAIL_WINDOWS:
            continue
        used = _finite(item.get("used_percent"))
        key = item.get("key")
        if used is None or not isinstance(key, str) or not key:
            continue
        windows.append(
            {
                "key": key[:MAX_DETAIL_TEXT],
                "group": str(item.get("group") or key)[:MAX_DETAIL_TEXT],
                "window": str(item.get("window") or "")[:16] or None,
                "used_percent": used,
                "window_minutes": _finite(item.get("window_minutes")),
                "resets_at": _finite(item.get("resets_at")),
            }
        )
    group = quota.get("primary_group")
    primary = group[:MAX_DETAIL_TEXT] if isinstance(group, str) and group else None
    if not windows and primary is None:
        return None
    return json.dumps({"primary_group": primary, "extra_windows": windows}, separators=(",", ":"))


def _window_detail(value: object) -> tuple[str | None, list[dict[str, Any]]]:
    if not isinstance(value, str) or not value:
        return None, []
    try:
        decoded = json.loads(value)
    except json.JSONDecodeError:
        return None, []
    if not isinstance(decoded, dict):
        return None, []
    group = decoded.get("primary_group")
    windows = decoded.get("extra_windows")
    return (
        group if isinstance(group, str) else None,
        [item for item in windows if isinstance(item, dict)] if isinstance(windows, list) else [],
    )


def _quota_public(row: dict[str, Any]) -> dict[str, Any]:
    primary_group, extra_windows = _window_detail(row.get("window_detail"))
    return {
        "id": row.get("id"),
        "provider": row.get("provider"),
        "account_id": row.get("account_id"),
        # Which provider account the sample describes, independent of the local
        # slot it was filed under.
        "provider_account_uuid": row.get("provider_account_uuid"),
        "sampled_at": row.get("sampled_at"),
        "status": row.get("status"),
        "session": (
            {
                "used_percent": row.get("session_used"),
                "resets_at": row.get("session_reset_at"),
                "window_minutes": 300,
            }
            if row.get("session_used") is not None
            else None
        ),
        "weekly": (
            {
                "used_percent": row.get("weekly_used"),
                "resets_at": row.get("weekly_reset_at"),
                "window_minutes": 10080,
            }
            if row.get("weekly_used") is not None
            else None
        ),
        "fable": (
            {
                "used_percent": row.get("fable_used"),
                "resets_at": row.get("fable_reset_at"),
                "window_minutes": 10080,
            }
            if row.get("fable_used") is not None
            else None
        ),
        "source": row.get("source"),
        "freshness": row.get("freshness"),
        "raw_precision": row.get("raw_precision"),
        "error": row.get("error"),
        "active": bool(row.get("account_active")),
        "auth_state": row.get("auth_state"),
        "refreshed_at": row.get("sampled_at") if row.get("status") == "ready" else None,
        "attempted_at": row.get("sampled_at"),
        "primary_group": primary_group,
        "extra_windows": extra_windows,
    }
