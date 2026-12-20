"""Phase 4: the persistent manual prompt queue.

Durable, ordered messages a user stages against a target agent run. Delivery is
always an explicit user act through one typed operation (`send_next`, or
`send_all` for several messages as one prompt); nothing in this module fires on
a timer or delivers autonomously. The storage model is mailbox-shaped so later
senders (Phase 5 mailbox/agent messages, the control-plane queue-draft channel)
can be added without a migration into an orchestration framework.

Load-bearing rules, from `development/ROADMAP.md` Phase 4:

- Messages key to stable agent-run identity, not the pane. A queue item binds
  to the target's ``agent_run_id`` at enqueue (or to the first run the session
  ever gets, for items staged against a still-starting session) and is never
  re-bound: a replaced or ended run strands the item, visibly, rather than
  silently retargeting a successor conversation.
- Strict head-of-line: later items may be armed in advance, but an earlier
  pending (draft/armed/blocked/delivering) item blocks their delivery until it
  is sent, cancelled, or explicitly skipped. Several may go at once, but only as
  the queue's leading run, in order and all together.
- The exact body shown is the body delivered: edits increment ``revision`` and
  the send operation validates against the revision the user last saw. There
  is no hidden rendered variant.
- Delivery audit (`queue_deliveries`) records attempt/result and the readiness
  evidence — never the prompt text. Prompt bodies live in `queue_messages`
  only.
- The sender model carries ``sender_kind``/provenance rich enough for the
  control-plane queue-draft channel (`CONTROL_PLANE_ROADMAP.md` §13) on day
  one: an observer-authored draft persists its originating rule id, fact
  fingerprints, and a typed action payload, and is inert until a human arms
  and sends it. The HTTP surface only ever creates ``sender_kind="user"``.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import sqlite3
import time
import uuid
from collections.abc import Callable, Collection, Hashable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, TypeVar

from .background_tasks import background
from .composer_input import composer_insertion, note_unsubmitted_delivery
from .delivery_readiness import DISPLAY_SCREEN_MAX_AGE_SECONDS, delivery_condition
from .executor_accounting import AccountedThreadPoolExecutor, register_wrapper
from .harness import (
    MAX_PASTE_SUBMIT_SETTLE_SECONDS,
    composer_insertion_rules,
    delivers_prompts_through_pty,
    paste_submit_settle_seconds,
)
from .prompt_arrival import INTACT, REPORT_WINDOW_SECONDS, SentPrompt
from .sqlite_store import (
    connect_or_quarantine,
    database_operation_lock,
    run_sqlite_operation,
    write_schema_version,
)
from .terminal_core import WriteCondition, WriteRefused
from .ui_messages import ui_message

T = TypeVar("T")


class OperatorWriter(Protocol):
    """How the queue writes into a target's terminal (`operator_input.deliver_operator_input`).

    ``condition`` is what the delivery's readiness verdict relied on; a writer that
    finds it no longer holds writes nothing and raises `WriteRefused`. Awaited,
    because where the terminal's core runs in the gateway only the gateway can say.
    """

    async def __call__(
        self, session: Any, data: str, *, condition: WriteCondition | None = None
    ) -> None: ...


#: How many times one send re-judges readiness after its write was refused before
#: it gives up. A refusal means input reached the target between the verdict and
#: the write; the next verdict sees that input, and almost always blocks on it.
DELIVERY_JUDGEMENT_ATTEMPTS = 3


#: Distinct read results kept between writes: the per-tick readers ask for one
#: summary, one policy set, the pause row and one head per live session.
READ_CACHE_LIMIT = 512
_MISS = object()

QUEUE_SCHEMA_VERSION = 10
QUEUE_EVENT_LOOP = "prompt-queue-events"

# States exactly per the roadmap. `delivering` is transient but persisted so a
# daemon death mid-send is distinguishable from one that never started.
PENDING_STATES = ("draft", "armed", "blocked")
ACTIVE_STATES = (*PENDING_STATES, "delivering")
TERMINAL_STATES = ("sent", "failed", "cancelled", "stranded", "deleted")
ALL_STATES = (*ACTIVE_STATES, *TERMINAL_STATES)

# Phase 5 generalizes the sender model (`ROADMAP.md` Phase 5, "Human/device
# mailbox"): a message records *which kind of actor authored it*, and the
# daemon derives that from the transport rather than trusting a client claim —
# `user` is a loopback browser/CLI act, `remote_user` an authenticated remote
# device, `agent` an `mux.notify` call attributed to its MCP token, `rule` a
# deterministic observer, `queue_draft` the control-plane draft channel (§13).
SENDER_KINDS = ("user", "remote_user", "rule", "agent", "queue_draft")
# Sender kinds a human is behind. Only these may be created armed by their
# author, and only these are eligible for user-authored auto-delivery.
HUMAN_SENDER_KINDS = frozenset({"user", "remote_user"})
# Non-human sender kinds whose arming is derived from the *receiver* rather than
# claimed by the sender, so they may be staged armed without a human act. Only
# `agent` qualifies standing: it carries the target's own `accept_agent_messages`
# grant, computed in `agent_messaging.py`. Every other non-human sender arms only
# per message, by naming the target's own request in `solicited_by` — see
# `enqueue`.
SELF_ARMING_SENDER_KINDS = frozenset({"agent"})
CANCEL_KINDS = ("cancelled", "skipped", "revoked", "expired")

# The auto-delivery policy table keys per-session rows by session id and keeps
# one reserved row for daemon-wide state (the emergency pause).
AUTO_POLICY_GLOBAL = "*"

MAX_BODY_CHARS = 500_000
HISTORY_LIMIT = 200
# A scheduled send is still a send: a horizon keeps "in 30 days" from becoming
# "whenever this daemon happens to be running in 2030".
MAX_SCHEDULE_HORIZON_SECONDS = 30 * 86400

# Delivery bytes mirror the browser's live-session path
# (`composerInsertion.ts`), and both are built by `composer_input`: a multi-line
# body sent unwrapped would submit at every newline, so the text is wrapped in
# bracketed paste with newlines as CR, and the submit is a separate write after
# the same settle delay the browser uses.
log = logging.getLogger("swe_mux.prompt_queue")

SUBMIT_SEQUENCE = "\r"
# A CLI turns a large paste into a placeholder chip and is busy while it does, so
# a fixed 180 ms settle sized for a spoken sentence is not a settle at all for a
# multi-kilobyte relay: the submit lands mid-consumption and is swallowed,
# leaving the body sitting in the composer while the queue reports it sent
# (observed live 2026-08-13: two relay messages parked as
# `[Pasted Content 2784 chars][Pasted Content 4230 chars]` in a codex composer;
# again on 2026-09-04, where the swallowed carriage returns landed in the
# composer as newlines and joined three messages into one prompt).
#
# So the settle scales with the payload and both of its terms belong to the
# *harness* (`HarnessDescriptor.paste_submit_settle_seconds`): one constant for
# every CLI is what made the Codex case unfixable without slowing Claude down.
# What remains here is the service's own floor — a knob for a test or an operator
# who wants every delivery slower, which can raise the harness's figure and never
# lower it. Its default is the historical constant, so an unconfigured service
# and an unmeasured harness agree.
SUBMIT_DELAY_SECONDS = 0.18
MAX_SUBMIT_DELAY_SECONDS = MAX_PASTE_SUBMIT_SETTLE_SECONDS
# A paste big enough to become a placeholder chip. Nothing branches on it any
# more - the submit ladder is spent on evidence rather than on size, because a
# short body whose Enter was swallowed is exactly as stuck as a long one - but it
# is the size at which the failure was first measured and the fixtures that
# reproduce it are built from it.
LARGE_PASTE_BYTES = 1024
# How long to watch for proof the CLI took the submit before pressing again. The
# evidence resolves in a frame or two on the happy path (the screen repaints into
# its working affordance); a hook or transcript boundary for the same turn can
# take a second longer, and this window covers both.
SUBMIT_CONFIRM_SECONDS = 1.2
SUBMIT_CONFIRM_POLL_SECONDS = 0.05
# Further presses after an unconfirmed one, spaced so each waits longer than the
# last for the CLI to finish whatever swallowed the previous. Escalating rather
# than a single retry because the failure is a race against the CLI's own input
# loop under unknown load: the 2026-09-04 incident had one retry at ~0.6 s
# rescue one message in three, and the two it did not rescue sat in the composer
# for 9 and 54 minutes until a person pressed Enter.
#
# Pressing again is safe precisely when the body is *still* in the composer: an
# Enter on an already-empty composer is a no-op on every harness mux drives. It
# is spent only while the oracle below can still see no turn.
SUBMIT_RETRY_DELAYS = (0.8, 1.6, 3.2)

# The states that mean a turn is already running, and therefore that this
# delivery has no turn *boundary* to witness. Deliberately narrower than
# readiness's `root_agent_working` set, which also holds `starting`: a session
# whose CLI is still booting has no open turn, so a submit into it is observable
# in the ordinary way and `starting` -> `working` is exactly the transition that
# proves it landed.
TURN_OPEN_STATES = frozenset({"working", "running"})

# Blocked/unknown readiness can be overridden by an explicit, per-send user
# confirmation — except for the protections the roadmap forbids bypassing:
# approval/Q&A prompts (text typed at an approval dialog can *answer* it) and
# target identity/liveness (those strand instead). Everything else (working,
# operator recently typed, alternate screen, unknown evidence) is the user's
# call, exactly as the send-to-agent dialog allowed before the queue owned it.
NON_OVERRIDABLE_REASONS = frozenset(
    {"session_ended", "not_live_agent_run", "approval_required", "awaiting_user_input"}
)
PROTECTED_AWAITING_REASONS = frozenset({"approval", "question", "elicitation"})


def protected_reasons(record: Any, reasons: Sequence[str]) -> list[str]:
    """Which of ``reasons`` no per-send confirmation may override.

    Exactly what ``send_next`` computes before it refuses with
    ``delivery_protected``, factored out so the surfaces that *display* readiness
    say the same thing the daemon will do. A reader who cannot tell "press Send
    anyway" from "this will be refused no matter what" learns the difference by
    pressing the button, which is the one moment the confirmation is meant to
    carry weight.
    """

    protected = sorted(set(reasons) & NON_OVERRIDABLE_REASONS)
    awaiting = getattr(record, "awaiting_reason", None)
    if getattr(record, "state", None) == "awaiting" and awaiting in PROTECTED_AWAITING_REASONS:
        protected.append(f"awaiting_{awaiting}")
    return protected


def delivery_summary(
    record: Any, evaluation: Mapping[str, Any], *, observed_at: float
) -> dict[str, Any]:
    """The compact, display-only readiness payload every client surface reads.

    One builder for `/api/sessions`, the queue's target view, and the readiness
    watcher, because three hand-rolled projections of the same verdict is how the
    Queue tab and the send-to-agent dialog come to disagree about one session.

    `authorized` is pinned false here as it is at the source: this classifies
    evidence and never grants authority (`delivery-readiness.md`). `observed_at`
    is not decoration — a client merges these onto session snapshots that can
    outlive the reading (`sessionSnapshots.ts` preserves the last known readiness
    across raw PTY updates), so without a stamp a stale verdict is indistinguishable
    from a current one.
    """

    reasons = [str(item) for item in evaluation.get("reasons") or []]
    return {
        "state": evaluation["delivery_state"],
        # Derived rather than read from the evaluation's own `reason`, which is
        # defined as exactly this: one field that can disagree with the list beside
        # it is one field that eventually will.
        "reason": reasons[0] if reasons else "",
        "reasons": reasons,
        "protected": protected_reasons(record, reasons),
        "interject_state": evaluation.get("interject_state"),
        "observed_at": observed_at,
        "authorized": False,
    }


# The disable reason the consecutive-auto-send cap writes. It lives here rather
# than in `auto_delivery.py` because the store is what has to recognize it: the
# cap is the one disable reason that *evidence of a live conversation* clears,
# and that evidence (a human send, a reply the session itself wrote) arrives
# through this module. Every other disable reason records a decision or an
# ambiguity and stays until a human resolves it.
SEND_CAP_REASON = "reached the consecutive automatic send cap"
# The same condition as written by earlier builds — one from the pre-check and
# one from the CAS that lost the race. Rows carrying them are cap exhaustions
# under the old spelling, and must clear the same way; otherwise the fix does
# nothing on the install that needed it, which is exactly how the previous
# lapse-reason rename went wrong.
_LEGACY_CAP_RACE_REASON = "automatic send budget exhausted"
_LEGACY_CAP_PATTERN = re.compile(r"^reached \d+ consecutive automatic sends$")


# What an item asked for, carried in its constraints. `when_idle` waits for the
# ordinary `safe` readiness contract. `now` additionally accepts a *running*
# turn, on the strictly narrower `interject_state` predicate in
# `delivery_readiness.py` — never by overriding `delivery_state`, which stays
# the only thing that decides whether an ordinary delivery may happen.
DELIVERY_WHEN_IDLE = "when_idle"
DELIVERY_NOW = "now"
DELIVERY_MODES = (DELIVERY_WHEN_IDLE, DELIVERY_NOW)


def delivery_mode(message: dict[str, Any]) -> str:
    """Which delivery mode one message asked for."""
    mode = str((message.get("constraints") or {}).get("delivery") or DELIVERY_WHEN_IDLE)
    return mode if mode in DELIVERY_MODES else DELIVERY_WHEN_IDLE


#: What stands between two queued messages sent as one: a rule on a line of its own.
#: The blank lines are part of it, because in Markdown a rule directly under a line of
#: text turns that line into a heading instead of separating anything.
BATCH_SEPARATOR = "\n\n---\n\n"

#: A body that opens with a CLI command (`/compact`, `/review-pr 12`). A path does not
#: match: in `/home/me/x` the first word holds a second slash.
_LEADING_COMMAND = re.compile(r"\s*(/[A-Za-z][\w:.-]*)(?=\s|$)")


def leading_command(body: str) -> str | None:
    """The slash command a body opens with, or ``None``.

    A CLI reads one only at the very start of a prompt, and takes everything after it
    as its argument. So a command cannot be one part of a combined message: at the
    front it swallows every message behind it, and anywhere else it never runs.
    """
    match = _LEADING_COMMAND.match(body)
    return match.group(1) if match else None


def combined_body(bodies: Sequence[str]) -> str:
    """Several queued bodies as the one text the target receives.

    Each body is delivered as its row shows it, less the blank lines at its two ends,
    which would otherwise read as uneven gaps around the separator.
    """
    return BATCH_SEPARATOR.join(body.strip("\r\n") for body in bodies)


def is_send_cap_reason(reason: Any) -> bool:
    """Whether a grant is switched off *only* because it ran out of auto-sends."""
    text = str(reason or "")
    if not text:
        return False
    return (
        text == SEND_CAP_REASON
        or text == _LEGACY_CAP_RACE_REASON
        or bool(_LEGACY_CAP_PATTERN.match(text))
    )


# New-session seeds: bodies at or under this bound ride the agent CLI's argv
# (one Windows command line, ~32,767 chars shared with the exe path and
# flags); anything larger is staged to a file inside the workspace and seeded
# with a short reader prompt, which also removes quoting inflation.
ARGV_SEED_MAX_CHARS = 20_000
SEED_DIR_NAME = "seeds"
SEED_RETENTION_SECONDS = 14 * 86400

QUEUE_SCHEMA = """
CREATE TABLE IF NOT EXISTS queue_messages (
  id TEXT PRIMARY KEY,
  target_session_id TEXT NOT NULL,
  target_agent_run_id TEXT,
  target_backend TEXT,
  target_label TEXT,
  project_id TEXT,
  position INTEGER NOT NULL,
  state TEXT NOT NULL,
  body TEXT NOT NULL,
  revision INTEGER NOT NULL DEFAULT 1,
  sender_kind TEXT NOT NULL DEFAULT 'user',
  sender_id TEXT,
  sender_label TEXT,
  origin_session_id TEXT,
  correlation_id TEXT,
  thread_id TEXT,
  chain_depth INTEGER NOT NULL DEFAULT 0,
  -- The target's own request that this message is the bounded answer to, and the
  -- only thing that lets a non-human sender other than `agent` stage a message
  -- armed. Recorded rather than inferred so the arming is auditable: a row that
  -- arrived armed from a `rule` sender must be able to name what asked for it.
  solicited_by TEXT,
  origin_json TEXT,
  payload_json TEXT,
  constraints_json TEXT,
  blocked_reasons_json TEXT,
  stranded_reason TEXT,
  cancel_kind TEXT,
  retargeted_from_json TEXT,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  edited_at REAL,
  armed_at REAL,
  sent_at REAL,
  -- What the CLI reported receiving, against what was sent (`prompt_arrival.py`):
  -- `intact`, or the damage. NULL is "never matched up" and not "fine".
  arrival TEXT,
  deleted_at REAL
);
CREATE INDEX IF NOT EXISTS idx_queue_messages_target
  ON queue_messages(target_session_id, position);
CREATE INDEX IF NOT EXISTS idx_queue_messages_state
  ON queue_messages(state, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_queue_messages_sender
  ON queue_messages(sender_kind, sender_id, created_at DESC);
-- Retry-safe correlation (`ROADMAP.md` Phase 5, mailbox): a sender that
-- retries the same logical message reuses its correlation id and gets the
-- original row back instead of a second copy in the target's queue.
--
-- **The index is not what enforces that**, and reading it as the guarantee is
-- how the real one nearly got optimized away. SQLite treats NULLs as distinct
-- inside a UNIQUE index, so two rows with the same `sender_kind` and
-- `correlation_id` and a NULL `sender_id` - which is every sender that is not a
-- session, the `rule` and `assistant` senders included - both satisfy it. The
-- guard that actually dedups is `create_message`'s SELECT-before-INSERT, which
-- compares `IFNULL(sender_id,'')` and therefore does treat two NULL senders as
-- the same sender. This index is a real constraint for non-NULL senders and a
-- lookup index for the rest.
CREATE UNIQUE INDEX IF NOT EXISTS idx_queue_messages_correlation
  ON queue_messages(sender_kind, sender_id, correlation_id)
  WHERE correlation_id IS NOT NULL;
-- A relay thread is the exchange itself, and it is *not* the correlation id:
-- correlation is a per-sender idempotency key, so a second message from the
-- same sender in the same exchange would dedup into the first. `thread_id` is
-- assigned by the daemon at the head of a chain and inherited by every message
-- that continues it, which is what makes the turn bound countable.
CREATE INDEX IF NOT EXISTS idx_queue_messages_thread
  ON queue_messages(thread_id, created_at)
  WHERE thread_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS queue_deliveries (
  id TEXT PRIMARY KEY,
  message_id TEXT NOT NULL,
  idempotency_key TEXT,
  revision INTEGER NOT NULL,
  target_session_id TEXT NOT NULL,
  target_agent_run_id TEXT,
  delivery_state TEXT,
  reasons_json TEXT,
  confirmed INTEGER NOT NULL DEFAULT 0,
  interjected INTEGER NOT NULL DEFAULT 0,
  initiator TEXT NOT NULL DEFAULT 'user',
  -- Whether a turn was witnessed to open after the submit: 1 yes, 0 no (the
  -- composer kept the body), NULL not observable (a write into an already
  -- running turn, which has no turn boundary to witness). Nullable on purpose —
  -- collapsing "we did not see it" into "it did not happen" is the same
  -- conflation on the audit side that the oracle exists to remove on the live one.
  submitted INTEGER,
  -- Set when several messages went to the target as one prompt: the same id on the
  -- row of each. Such rows describe one write, so `bytes` is that whole write's.
  batch_id TEXT,
  outcome TEXT NOT NULL,
  error TEXT,
  bytes INTEGER,
  created_at REAL NOT NULL,
  completed_at REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_queue_deliveries_idempotency
  ON queue_deliveries(idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_queue_deliveries_message
  ON queue_deliveries(message_id, created_at DESC);
-- Phase 5 runtime state, deliberately not in config.toml: the emergency pause
-- and every per-session opt-in must be flippable instantly, survive a restart,
-- and stay independent of file writes and provider availability.
CREATE TABLE IF NOT EXISTS queue_auto_policy (
  session_id TEXT PRIMARY KEY,
  enabled INTEGER NOT NULL DEFAULT 0,
  agent_run_id TEXT,
  accept_agent_messages INTEGER NOT NULL DEFAULT 0,
  accept_agent_interjections INTEGER NOT NULL DEFAULT 0,
  expires_at REAL,
  max_sends INTEGER NOT NULL DEFAULT 0,
  sends_used INTEGER NOT NULL DEFAULT 0,
  paused INTEGER NOT NULL DEFAULT 0,
  disabled_reason TEXT,
  enabled_at REAL,
  -- Lapse audit. A grant that switches itself off while nobody was looking is
  -- the one disable reason with no act behind it, so the *only* record of it
  -- used to be a sentence in `disabled_reason` — which says that it happened
  -- and nothing about when, after how much idleness, under what window, or how
  -- many messages it stranded. A sender that finds its notification undelivered
  -- has to be able to read that back, so it is recorded when the lapse fires and
  -- cleared when the grant returns.
  disabled_at REAL,
  lapse_idle_seconds REAL,
  lapse_window_minutes REAL,
  lapse_pending INTEGER,
  updated_at REAL NOT NULL,
  updated_by TEXT
);
-- Proving-period instrumentation: the promotion criteria are quantitative, so
-- the counts behind them are persisted rather than recomputed from logs.
CREATE TABLE IF NOT EXISTS inbox_members (
  project TEXT NOT NULL, channel TEXT NOT NULL, session TEXT NOT NULL,
  run TEXT NOT NULL, mode TEXT NOT NULL, cursor INTEGER NOT NULL, updated REAL NOT NULL,
  PRIMARY KEY(project, channel, session)
);
CREATE TABLE IF NOT EXISTS inbox_posts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project TEXT NOT NULL, channel TEXT NOT NULL, session TEXT NOT NULL,
  run TEXT NOT NULL, body TEXT NOT NULL, mentions TEXT NOT NULL,
  reply_to INTEGER, created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS inbox_posts_stream ON inbox_posts(project,channel,id);
CREATE INDEX IF NOT EXISTS inbox_posts_origin ON inbox_posts(session,created);
CREATE TABLE IF NOT EXISTS queue_auto_counters (
  name TEXT PRIMARY KEY,
  value REAL NOT NULL DEFAULT 0,
  updated_at REAL
);
"""

_MESSAGE_JSON_FIELDS = (
    ("origin_json", "origin"),
    ("payload_json", "payload"),
    ("constraints_json", "constraints"),
    ("blocked_reasons_json", "blocked_reasons"),
    ("retargeted_from_json", "retargeted_from"),
)


class QueueError(Exception):
    """Typed failure of a queue operation, mapped to an HTTP status by handlers."""

    def __init__(self, code: str, message: str, *, status: int = 409, **payload: Any) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        self.payload = payload


@dataclass(frozen=True, slots=True)
class ClaimedMessage:
    """One message taken out of the queue to be delivered.

    ``message`` is the row as it read *before* the claim, so its state and blocked
    reasons are what a refusal puts back.
    """

    delivery_id: str
    message: dict[str, Any]

    @property
    def id(self) -> str:
        return str(self.message["id"])


@dataclass(frozen=True, slots=True)
class DeliveryResult:
    """How one claimed message's attempt ended: its audit row and its next state."""

    delivery_id: str
    message_id: str
    outcome: str
    message_state: str
    delivery_state: str | None = None
    reasons: list[str] | None = None
    confirmed: bool = False
    interjected: bool = False
    submitted: bool | None = None
    error: str | None = None
    byte_count: int | None = None
    blocked_reasons: list[str] | None = None
    stranded_reason: str | None = None
    cancel_kind: str | None = None


def _tune_connection(db: sqlite3.Connection) -> None:
    db.execute("PRAGMA synchronous=NORMAL")
    db.execute("PRAGMA busy_timeout=5000")


def _row_to_message(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["inbox"] = item["sender_kind"] == "agent" or bool(item.get("solicited_by"))
    item.setdefault("delivered_by", None)
    for column, key in _MESSAGE_JSON_FIELDS:
        raw = item.pop(column, None)
        item[key] = json.loads(raw) if raw else None
    return item


def _dumps(value: Any) -> str | None:
    return json.dumps(value, separators=(",", ":")) if value is not None else None


def _queue_operation[R](store: PromptQueueStore, fn: Callable[[], R]) -> R:
    """Run one store operation on the store's worker, noting whether it wrote.

    `total_changes` counts every row this connection inserted, updated or deleted,
    so a write that changed nothing - a conditional transition that lost its
    race, an expiry sweep with nothing due - leaves the cached reads standing,
    and one that changed anything retires all of them. Writes made on the
    connection outside an operation are noticed by the next operation.
    """
    before = store._db.total_changes
    if before != store._changes:
        store._generation += 1
    try:
        return run_sqlite_operation(store._db, store._operation_lock, fn)
    finally:
        after = store._db.total_changes
        if after != before:
            store._generation += 1
        store._changes = after


register_wrapper(_queue_operation, 1)


class PromptQueueStore:
    """SQLite store on one dedicated worker thread (the `AutomationStore` pattern).

    Every method's statements run atomically in submission order on a single
    executor thread; state transitions are conditional UPDATEs so a stale
    caller loses the race instead of corrupting order or double-delivering.

    The reads the once-a-second loops make - the queue summary, the auto-delivery
    policies and pause row, and each live session's head item - are answered
    from memory while nothing has been written since they were read, without a
    trip to the worker. A write bumps `_generation` on the worker before its
    caller resumes, so a read that follows a write in program order never sees
    what the write replaced; a read racing a write in flight is answered as of
    before it, exactly as a read queued ahead of it on the worker would be.
    This process is the queue tables' only writer, which is what makes the
    connection's own change count a complete invalidation signal.
    """

    _db: sqlite3.Connection

    def __init__(self, path: Path) -> None:
        self._path = path
        self._operation_lock = database_operation_lock(path)
        self._closed = False
        self._generation = 0
        self._changes = 0
        self._reads: dict[Hashable, tuple[int, Any]] = {}
        self.read_hits = 0
        self.read_misses = 0
        self._executor = AccountedThreadPoolExecutor(
            max_workers=1, thread_name_prefix="mux-queue-db"
        )
        self._executor.submit(self._connect).result()

    def _connect(self) -> None:
        with self._operation_lock:
            self._db = connect_or_quarantine(self._path, self._open)
            # Migrate before the schema script: it creates indexes over columns
            # a v1 table does not have yet, so running it first fails before
            # the migration could add them.
            self._migrate_schema()
            self._db.executescript(QUEUE_SCHEMA)
            write_schema_version(self._db, "prompt_queue", QUEUE_SCHEMA_VERSION)
            self._db.commit()
            self._changes = self._db.total_changes

    def _migrate_schema(self) -> None:
        """Upgrade queue tables in place through the current schema version.

        ``CREATE TABLE IF NOT EXISTS`` no-ops on an existing table, so a plain
        column add in the schema script would only ever reach fresh databases
        and every upgrade-in-place would fail on the first insert naming it.
        """
        columns = {
            str(row["name"])
            for row in self._db.execute("PRAGMA table_info(queue_messages)").fetchall()
        }
        if not columns:
            return
        additions = (
            ("sender_label", "TEXT"),
            ("origin_session_id", "TEXT"),
            ("correlation_id", "TEXT"),
            ("thread_id", "TEXT"),
            ("chain_depth", "INTEGER NOT NULL DEFAULT 0"),
            ("deleted_at", "REAL"),
            ("solicited_by", "TEXT"),
            ("arrival", "TEXT"),
        )
        for name, declaration in additions:
            if name not in columns:
                self._db.execute(f"ALTER TABLE queue_messages ADD COLUMN {name} {declaration}")
        delivery_columns = {
            str(row["name"])
            for row in self._db.execute("PRAGMA table_info(queue_deliveries)").fetchall()
        }
        if delivery_columns and "initiator" not in delivery_columns:
            # Who pressed send is audit-load-bearing once a controller can:
            # every pre-Phase-5 attempt was a human act, hence the default.
            self._db.execute(
                "ALTER TABLE queue_deliveries ADD COLUMN initiator TEXT NOT NULL DEFAULT 'user'"
            )
        if delivery_columns and "interjected" not in delivery_columns:
            # Whether the write landed in a *running* turn. Not derivable from
            # `delivery_state`/`confirmed`: an interject is neither safe nor a
            # human override, and it is the one delivery shape that had to be
            # separately authorized, so it is separately audited.
            self._db.execute(
                "ALTER TABLE queue_deliveries ADD COLUMN interjected INTEGER NOT NULL DEFAULT 0"
            )
        if delivery_columns and "submitted" not in delivery_columns:
            # Whether the CLI took the Enter. No default and no backfill: every
            # row written before this column existed was audited by a predicate
            # that could not tell a consumed submit from a swallowed one, so the
            # honest value for all of them is NULL.
            self._db.execute("ALTER TABLE queue_deliveries ADD COLUMN submitted INTEGER")
        if delivery_columns and "batch_id" not in delivery_columns:
            # Which deliveries were one write. NULL is right for every older row:
            # until this column existed a delivery carried exactly one message.
            self._db.execute("ALTER TABLE queue_deliveries ADD COLUMN batch_id TEXT")
        policy_columns = {
            str(row["name"])
            for row in self._db.execute("PRAGMA table_info(queue_auto_policy)").fetchall()
        }
        if policy_columns and "accept_agent_interjections" not in policy_columns:
            # The receiver's own switch for mid-turn writes. Defaults to 0 here
            # and is set to the per-run default alongside the rest of the grant,
            # exactly like `accept_agent_messages` — a row that predates the
            # column has not made a decision, and must not read as one.
            self._db.execute(
                "ALTER TABLE queue_auto_policy"
                " ADD COLUMN accept_agent_interjections INTEGER NOT NULL DEFAULT 0"
            )
            # Carry the per-run default onto the conversations that are live
            # *right now*. Only a fresh run gets the defaults written for it, so
            # without this every session already running when the column arrived
            # would read as having opted out — the feature would appear dead on
            # the whole fleet until each conversation happened to roll over,
            # which is indistinguishable from it being broken. The condition is
            # the precise one: a grant that is on, whose run also accepts agent
            # messages. A disabled row, an opted-out row, and the reserved pause
            # row each said something, and are left saying it.
            self._db.execute(
                "UPDATE queue_auto_policy SET accept_agent_interjections=1"
                " WHERE enabled=1 AND accept_agent_messages=1"
            )
        if policy_columns:
            # The lapse audit. Nullable throughout and backfilled by nothing: a
            # row written before the columns existed lapsed without the evidence
            # being kept, and inventing values for it would be worse than the
            # honest absence the reader already has to handle for a grant that
            # was switched off for some other reason.
            for name, declaration in (
                ("disabled_at", "REAL"),
                ("lapse_idle_seconds", "REAL"),
                ("lapse_window_minutes", "REAL"),
                ("lapse_pending", "INTEGER"),
            ):
                if name not in policy_columns:
                    self._db.execute(
                        f"ALTER TABLE queue_auto_policy ADD COLUMN {name} {declaration}"
                    )
        self._db.commit()

    def _open(self) -> sqlite3.Connection:
        db = sqlite3.connect(self._path, check_same_thread=False)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        _tune_connection(db)
        return db

    async def _run(self, fn: Callable[[], T]) -> T:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, _queue_operation, self, fn)

    def _cached(self, key: Hashable) -> Any:
        """The value read for ``key`` since the last write, or `_MISS`."""
        entry = self._reads.get(key)
        if entry is not None and entry[0] == self._generation:
            self.read_hits += 1
            return entry[1]
        self.read_misses += 1
        return _MISS

    def _remember(self, key: Hashable, value: T) -> T:
        """Keep a read (worker thread only, inside the operation that made it)."""
        generation = self._generation
        reads = self._reads
        if len(reads) >= READ_CACHE_LIMIT:
            # Rebuilt rather than pruned in place: the loop reads this dict
            # concurrently, and a rebinding is atomic where a deletion pass is not.
            reads = {k: v for k, v in reads.items() if v[0] == generation}
            if len(reads) >= READ_CACHE_LIMIT:
                reads = {}
        reads[key] = (generation, value)
        self._reads = reads
        return value

    def read_cache_snapshot(self) -> dict[str, int]:
        return {
            "entries": len(self._reads),
            "hits": self.read_hits,
            "misses": self.read_misses,
            "generation": self._generation,
        }

    # -- ordering helpers (worker thread only) --------------------------------

    def _renumber(self, target_session_id: str, ordered_ids: list[str] | None = None) -> None:
        """Assign gap-free positions across all visible messages for a target.

        Only for the operations that actually move rows: an anchor insert, a
        reorder, and a delete. A tail append writes one position past the highest
        and leaves every other row alone, because rewriting each of them with the
        value it already held is O(n) writes per append on a surface whose normal
        use is appending.

        Sent/terminal items keep their place in the visible queue. Deleted
        tombstones retain no visible position and are excluded from ordering.
        """
        if ordered_ids is None:
            rows = self._db.execute(
                "SELECT id FROM queue_messages WHERE target_session_id=? AND state!='deleted'"
                " ORDER BY position",
                (target_session_id,),
            ).fetchall()
            ordered_ids = [str(row["id"]) for row in rows]
        for index, message_id in enumerate(ordered_ids):
            self._db.execute("UPDATE queue_messages SET position=? WHERE id=?", (index, message_id))

    # -- message lifecycle ----------------------------------------------------

    async def create_message(
        self,
        *,
        message_id: str | None = None,
        target_session_id: str,
        target_agent_run_id: str | None,
        target_backend: str | None,
        target_label: str | None,
        project_id: str | None,
        body: str,
        armed: bool,
        sender_kind: str,
        sender_id: str | None,
        sender_label: str | None = None,
        origin_session_id: str | None = None,
        correlation_id: str | None = None,
        thread_id: str | None = None,
        chain_depth: int = 0,
        solicited_by: str | None = None,
        origin: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
        constraints: dict[str, Any] | None = None,
        insert_after: str | None = None,
    ) -> dict[str, Any]:
        identity = str(message_id or uuid.uuid4())
        now = time.time()
        state = "armed" if armed else "draft"

        def op() -> dict[str, Any]:
            if correlation_id:
                # Retry-safe correlation: the same logical message re-sent
                # returns the row it already created, never a duplicate.
                existing = self._db.execute(
                    "SELECT * FROM queue_messages WHERE sender_kind=? AND"
                    " IFNULL(sender_id,'')=IFNULL(?,'') AND correlation_id=?",
                    (sender_kind, sender_id, correlation_id),
                ).fetchone()
                if existing is not None:
                    return {**_row_to_message(existing), "deduplicated": True}
            # A tail append does not renumber. The row goes one past the highest
            # position in the queue, which leaves every existing row's position
            # already correct - so reading them back only to rewrite each one with
            # the value it already held cost an `UPDATE` per visible message on
            # every enqueue, for a queue that is append-mostly. An anchor insert
            # genuinely moves everything after the anchor, and still does.
            ordered: list[str] = []
            if insert_after is None:
                next_position = int(
                    self._db.execute(
                        "SELECT COALESCE(MAX(position)+1,0) next FROM queue_messages"
                        " WHERE target_session_id=? AND state!='deleted'",
                        (target_session_id,),
                    ).fetchone()["next"]
                )
            else:
                rows = self._db.execute(
                    "SELECT id FROM queue_messages WHERE target_session_id=? AND state!='deleted'"
                    " ORDER BY position",
                    (target_session_id,),
                ).fetchall()
                ordered = [str(row["id"]) for row in rows]
                if insert_after not in ordered:
                    raise QueueError(
                        "unknown_anchor", "insert_after names no message in this queue", status=400
                    )
                ordered.insert(ordered.index(insert_after) + 1, identity)
                next_position = len(ordered) - 1
            self._db.execute(
                "INSERT INTO queue_messages"
                "(id,target_session_id,target_agent_run_id,target_backend,target_label,"
                "project_id,position,state,body,revision,sender_kind,sender_id,sender_label,"
                "origin_session_id,correlation_id,thread_id,chain_depth,solicited_by,"
                "origin_json,payload_json,constraints_json,created_at,updated_at,armed_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,1,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    identity,
                    target_session_id,
                    target_agent_run_id,
                    target_backend,
                    target_label,
                    project_id,
                    next_position,
                    state,
                    body,
                    sender_kind,
                    sender_id,
                    sender_label,
                    origin_session_id,
                    correlation_id,
                    thread_id,
                    max(0, int(chain_depth)),
                    str(solicited_by) if solicited_by else None,
                    _dumps(origin),
                    _dumps(payload),
                    _dumps(constraints),
                    now,
                    now,
                    now if armed else None,
                ),
            )
            if ordered:
                self._renumber(target_session_id, ordered)
            self._db.commit()
            row = self._db.execute(
                "SELECT * FROM queue_messages WHERE id=?", (identity,)
            ).fetchone()
            assert row is not None
            return _row_to_message(row)

        return await self._run(op)

    async def message_by_correlation(
        self, sender_kind: str, sender_id: str | None, correlation_id: str
    ) -> dict[str, Any] | None:
        """The row a retry with this correlation would return, if there is one.

        The same lookup ``create_message`` dedups on, exposed so a caller can
        tell a retry from a first attempt *before* charging it against a budget.
        """

        def op() -> dict[str, Any] | None:
            row = self._db.execute(
                "SELECT * FROM queue_messages WHERE sender_kind=? AND"
                " IFNULL(sender_id,'')=IFNULL(?,'') AND correlation_id=?",
                (sender_kind, sender_id, correlation_id),
            ).fetchone()
            return _row_to_message(row) if row is not None else None

        return await self._run(op)

    async def message(self, message_id: str) -> dict[str, Any] | None:
        def op() -> dict[str, Any] | None:
            row = self._db.execute(
                "SELECT * FROM queue_messages WHERE id=?", (message_id,)
            ).fetchone()
            return _row_to_message(row) if row else None

        return await self._run(op)

    async def messages_for_target(self, target_session_id: str) -> dict[str, Any]:
        def op() -> dict[str, Any]:
            rows = self._db.execute(
                "SELECT m.*, (SELECT d.initiator FROM queue_deliveries d"
                " WHERE d.message_id=m.id AND d.outcome='sent' LIMIT 1) AS delivered_by"
                " FROM queue_messages m WHERE target_session_id=? AND state!='deleted' "
                "ORDER BY position LIMIT ?",
                (target_session_id, HISTORY_LIMIT + 64),
            ).fetchall()
            messages = [_row_to_message(row) for row in rows]
            pending = sum(1 for item in messages if item["state"] in ACTIVE_STATES)
            return {"messages": messages, "pending": pending}

        return await self._run(op)

    async def summary(self) -> list[dict[str, Any]]:
        """Per-target aggregates for rail chips and stranded-queue discovery."""

        cached = self._cached("summary")
        if cached is _MISS:
            cached = await self._run(self._summary)
        return [dict(row) for row in cached]

    def _summary(self) -> tuple[dict[str, Any], ...]:
        """Worker thread only."""
        rows = self._db.execute(
            "SELECT target_session_id, MAX(target_label) label, MAX(project_id) project_id,"
            " MAX(target_backend) backend,"
            " SUM(CASE WHEN state IN ('draft','armed','blocked','delivering') THEN 1 ELSE 0"
            " END) pending,"
            " SUM(CASE WHEN state='blocked' THEN 1 ELSE 0 END) blocked,"
            " SUM(CASE WHEN state='stranded' THEN 1 ELSE 0 END) stranded,"
            " SUM(CASE WHEN state='failed' THEN 1 ELSE 0 END) failed,"
            " COUNT(*) total, MAX(updated_at) updated_at"
            " FROM queue_messages WHERE state!='deleted' GROUP BY target_session_id"
            " ORDER BY updated_at DESC",
        ).fetchall()
        return self._remember("summary", tuple(dict(row) for row in rows))

    async def channel(self, **params: Any) -> dict[str, Any]:
        from .agent_channels import channel_operation

        def op() -> dict[str, Any]:
            result = channel_operation(self._db, **params)
            self._db.commit()
            return result
        return await self._run(op)

    async def inbox_pending(self, target: str) -> list[dict[str, Any]]:
        """One cache entry per target. Empty hooks cost no SQLite round trip."""
        key = ("inbox", target)
        cached = self._cached(key)
        if cached is _MISS:
            def op() -> list[dict[str, Any]]:
                rows = self._db.execute(
                    "SELECT * FROM queue_messages WHERE target_session_id=? AND state='armed'"
                    " AND (sender_kind='agent' OR solicited_by IS NOT NULL)"
                    " ORDER BY position", (target,),
                )
                return self._remember(key, [_row_to_message(row) for row in rows])

            cached = await self._run(op)
        return [dict(item) for item in cached]

    async def inbox_receipt(
        self, target: str, run: str, receipt: str
    ) -> list[dict[str, Any]]:
        def op() -> list[dict[str, Any]]:
            return [
                _row_to_message(row) for row in self._db.execute(
                    "SELECT m.* FROM queue_messages m JOIN queue_deliveries d"
                    " ON m.id=d.message_id WHERE m.target_session_id=?"
                    " AND m.target_agent_run_id=? AND d.batch_id=? AND d.initiator='hook'"
                    " AND d.outcome='sent' AND m.state='sent' ORDER BY m.position",
                    (target, run, receipt),
                )
            ]
        return await self._run(op)

    async def pending_head(self, target_session_id: str) -> dict[str, Any] | None:
        """The first draft, armed or blocked item in a target's queue order.

        The head-of-line item is the only one auto-delivery may consider, and it
        asks for it for every enabled session every second; it used to read the
        session's whole visible queue to find it.
        """
        key = ("head", target_session_id)
        cached = self._cached(key)
        if cached is _MISS:

            def op() -> dict[str, Any] | None:
                row = self._db.execute(
                    "SELECT * FROM queue_messages WHERE target_session_id=?"
                    " AND sender_kind!='agent' AND solicited_by IS NULL"
                    " AND state IN ('draft','armed','blocked') ORDER BY position LIMIT 1",
                    (target_session_id,),
                ).fetchone()
                return self._remember(key, _row_to_message(row) if row else None)

            cached = await self._run(op)
        # One item, and its JSON fields are nested: a private copy is cheap here.
        head: dict[str, Any] | None = copy.deepcopy(cached)
        return head

    async def edit_body(self, message_id: str, revision: int, body: str) -> dict[str, Any]:
        """Edit a pending item's body; each edit increments revision.

        A blocked item's refusal evidence is stale after an edit, so it
        returns to armed/draft (by whether it was ever armed) with its blocked
        reasons cleared. Sent/delivering items are immutable.
        """
        now = time.time()

        def op() -> dict[str, Any]:
            row = self._db.execute(
                "SELECT * FROM queue_messages WHERE id=?", (message_id,)
            ).fetchone()
            if row is None:
                raise QueueError("not_found", "no such queue message", status=404)
            if row["state"] not in PENDING_STATES:
                raise QueueError(
                    "immutable_state",
                    f"a {row['state']} message cannot be edited",
                    state=row["state"],
                )
            if int(row["revision"]) != revision:
                raise QueueError(
                    "revision_conflict",
                    "the message changed since you last saw it",
                    revision=int(row["revision"]),
                )
            next_state = row["state"]
            if next_state == "blocked":
                next_state = "armed" if row["armed_at"] is not None else "draft"
            self._db.execute(
                "UPDATE queue_messages SET body=?, revision=revision+1, state=?,"
                " blocked_reasons_json=NULL, edited_at=?, updated_at=? WHERE id=?",
                (body, next_state, now, now, message_id),
            )
            self._db.commit()
            fresh = self._db.execute(
                "SELECT * FROM queue_messages WHERE id=?", (message_id,)
            ).fetchone()
            assert fresh is not None
            return _row_to_message(fresh)

        return await self._run(op)

    async def set_armed(self, message_id: str, armed: bool) -> dict[str, Any]:
        now = time.time()

        def op() -> dict[str, Any]:
            row = self._db.execute(
                "SELECT * FROM queue_messages WHERE id=?", (message_id,)
            ).fetchone()
            if row is None:
                raise QueueError("not_found", "no such queue message", status=404)
            if row["state"] not in PENDING_STATES:
                raise QueueError(
                    "immutable_state",
                    f"a {row['state']} message cannot be re-armed",
                    state=row["state"],
                )
            state = "armed" if armed else "draft"
            self._db.execute(
                "UPDATE queue_messages SET state=?, armed_at=?, blocked_reasons_json=NULL,"
                " updated_at=? WHERE id=?",
                (state, now if armed else None, now, message_id),
            )
            self._db.commit()
            fresh = self._db.execute(
                "SELECT * FROM queue_messages WHERE id=?", (message_id,)
            ).fetchone()
            assert fresh is not None
            return _row_to_message(fresh)

        return await self._run(op)

    async def move_message(self, message_id: str, *, after: str | None) -> dict[str, Any]:
        """Reorder a pending message: place it after ``after`` (None = front)."""
        now = time.time()

        def op() -> dict[str, Any]:
            row = self._db.execute(
                "SELECT * FROM queue_messages WHERE id=?", (message_id,)
            ).fetchone()
            if row is None:
                raise QueueError("not_found", "no such queue message", status=404)
            if row["state"] not in PENDING_STATES:
                raise QueueError(
                    "immutable_state",
                    f"a {row['state']} message cannot be reordered",
                    state=row["state"],
                )
            target = str(row["target_session_id"])
            rows = self._db.execute(
                "SELECT id FROM queue_messages WHERE target_session_id=? AND state!='deleted'"
                " ORDER BY position",
                (target,),
            ).fetchall()
            ordered = [str(item["id"]) for item in rows]
            ordered.remove(message_id)
            if after is None:
                ordered.insert(0, message_id)
            else:
                if after not in ordered:
                    raise QueueError(
                        "unknown_anchor", "after names no message in this queue", status=400
                    )
                ordered.insert(ordered.index(after) + 1, message_id)
            self._renumber(target, ordered)
            self._db.execute("UPDATE queue_messages SET updated_at=? WHERE id=?", (now, message_id))
            self._db.commit()
            fresh = self._db.execute(
                "SELECT * FROM queue_messages WHERE id=?", (message_id,)
            ).fetchone()
            assert fresh is not None
            return _row_to_message(fresh)

        return await self._run(op)

    async def cancel(self, message_id: str, *, kind: str) -> dict[str, Any]:
        """Cancel or explicitly skip a pending or stranded message."""
        now = time.time()

        def op() -> dict[str, Any]:
            row = self._db.execute(
                "SELECT * FROM queue_messages WHERE id=?", (message_id,)
            ).fetchone()
            if row is None:
                raise QueueError("not_found", "no such queue message", status=404)
            if row["state"] not in (*PENDING_STATES, "stranded"):
                raise QueueError(
                    "immutable_state",
                    f"a {row['state']} message cannot be cancelled",
                    state=row["state"],
                )
            self._db.execute(
                "UPDATE queue_messages SET state='cancelled', cancel_kind=?, updated_at=?"
                " WHERE id=?",
                (kind, now, message_id),
            )
            self._db.commit()
            fresh = self._db.execute(
                "SELECT * FROM queue_messages WHERE id=?", (message_id,)
            ).fetchone()
            assert fresh is not None
            return _row_to_message(fresh)

        return await self._run(op)

    async def delete_message(self, message_id: str) -> dict[str, Any]:
        """Erase and hide a message while retaining a retry-suppression tombstone.

        The content-free row preserves correlation identity and delivery audit
        linkage. A delivering item cannot be deleted because its PTY write may
        already be underway.
        """
        now = time.time()

        def op() -> dict[str, Any]:
            row = self._db.execute(
                "SELECT * FROM queue_messages WHERE id=?", (message_id,)
            ).fetchone()
            if row is None:
                raise QueueError("not_found", "no such queue message", status=404)
            if row["state"] == "delivering":
                raise QueueError(
                    "delivery_in_progress",
                    "a delivering message cannot be deleted",
                    status=409,
                    state="delivering",
                )
            result = {
                "id": str(row["id"]),
                "target_session_id": str(row["target_session_id"]),
                "previous_state": str(row["state"]),
                "sender_kind": str(row["sender_kind"]),
                "already_deleted": row["state"] == "deleted",
            }
            if row["state"] == "deleted":
                return result
            self._db.execute(
                "UPDATE queue_messages SET state='deleted', body='', origin_json=NULL,"
                " payload_json=NULL, constraints_json=NULL, blocked_reasons_json=NULL,"
                " stranded_reason=NULL, cancel_kind=NULL, retargeted_from_json=NULL,"
                " deleted_at=?, updated_at=? WHERE id=?",
                (now, now, message_id),
            )
            self._renumber(str(row["target_session_id"]))
            self._db.commit()
            return result

        return await self._run(op)

    async def retarget(
        self,
        message_id: str,
        *,
        target_session_id: str,
        target_agent_run_id: str | None,
        target_backend: str | None,
        target_label: str | None,
        project_id: str | None,
    ) -> dict[str, Any]:
        """Move a stranded message to a new target, explicitly, as a draft at the tail.

        Only stranded items may retarget — a live queue item aimed at the
        wrong session is an edit/cancel problem, and the daemon never
        retargets anything on its own.
        """
        now = time.time()

        def op() -> dict[str, Any]:
            row = self._db.execute(
                "SELECT * FROM queue_messages WHERE id=?", (message_id,)
            ).fetchone()
            if row is None:
                raise QueueError("not_found", "no such queue message", status=404)
            if row["state"] != "stranded":
                raise QueueError(
                    "immutable_state",
                    "only stranded messages can be retargeted",
                    state=row["state"],
                )
            provenance = {
                "session_id": row["target_session_id"],
                "agent_run_id": row["target_agent_run_id"],
                "label": row["target_label"],
                "stranded_reason": row["stranded_reason"],
                "retargeted_at": now,
            }
            position_row = self._db.execute(
                "SELECT COALESCE(MAX(position)+1,0) next FROM queue_messages"
                " WHERE target_session_id=?",
                (target_session_id,),
            ).fetchone()
            self._db.execute(
                "UPDATE queue_messages SET target_session_id=?, target_agent_run_id=?,"
                " target_backend=?, target_label=?, project_id=?, position=?, state='draft',"
                " stranded_reason=NULL, blocked_reasons_json=NULL, armed_at=NULL,"
                " retargeted_from_json=?, updated_at=? WHERE id=?",
                (
                    target_session_id,
                    target_agent_run_id,
                    target_backend,
                    target_label,
                    project_id,
                    int(position_row["next"]),
                    _dumps(provenance),
                    now,
                    message_id,
                ),
            )
            self._db.commit()
            fresh = self._db.execute(
                "SELECT * FROM queue_messages WHERE id=?", (message_id,)
            ).fetchone()
            assert fresh is not None
            return _row_to_message(fresh)

        return await self._run(op)

    async def bind_run(self, message_id: str, agent_run_id: str) -> None:
        """Bind an unbound message to the first run its target session got."""

        def op() -> None:
            self._db.execute(
                "UPDATE queue_messages SET target_agent_run_id=? WHERE id=?"
                " AND target_agent_run_id IS NULL",
                (agent_run_id, message_id),
            )
            self._db.commit()

        await self._run(op)

    # -- delivery -------------------------------------------------------------

    async def claim_for_delivery(
        self,
        message_id: str,
        revision: int,
        idempotency_key: str | None,
        *,
        initiator: str = "user",
    ) -> dict[str, Any]:
        """Atomically claim the queue head for delivery (`claim_batch` of one)."""
        claim = await self.claim_batch(
            [(message_id, revision)], idempotency_key, initiator=initiator
        )
        if claim["status"] == "duplicate":
            return claim
        (claimed,) = claim["claimed"]
        return {
            "status": "claimed",
            "delivery_id": claimed.delivery_id,
            "message": claimed.message,
        }

    async def claim_batch(
        self,
        items: Sequence[tuple[str, int]],
        idempotency_key: str | None,
        *,
        initiator: str = "user",
        expected_inbox: Sequence[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Claim leading user prompts or an independent inbox selection.

        ``items`` is ``(message id, revision)`` in the order the caller saw them. One
        transaction re-checks existence, pending state, and revision for each, then
        the strict head-of-line rule for all of them together: they must be exactly
        the queue's leading pending messages, in that order, so nothing is stepped
        over and nothing is sent in an order nobody saw. Only then are they flipped to
        ``delivering`` and their audit rows opened - all of them or none. A message
        that arrived behind them is simply not part of this and stays queued.

        A repeated idempotency key returns the recorded outcome instead of a second
        claim - that is the no-duplicate-delivery guarantee across retried HTTP calls
        and daemon restarts. The key is unique per audit row, so a batch carries it on
        its first.
        """
        now = time.time()
        batch_id = str(uuid.uuid4()) if len(items) > 1 or initiator == "hook" else None

        def op() -> dict[str, Any]:
            if idempotency_key:
                existing = self._db.execute(
                    "SELECT * FROM queue_deliveries WHERE idempotency_key=?",
                    (idempotency_key,),
                ).fetchone()
                if existing is not None:
                    return {"status": "duplicate", "delivery": dict(existing)}
            rows: list[sqlite3.Row] = []
            for message_id, revision in items:
                row = self._db.execute(
                    "SELECT * FROM queue_messages WHERE id=?", (message_id,)
                ).fetchone()
                if row is None:
                    raise QueueError("not_found", "no such queue message", status=404)
                if row["state"] not in PENDING_STATES:
                    raise QueueError(
                        "invalid_state",
                        f"a {row['state']} message cannot be delivered",
                        state=row["state"],
                        message_id=message_id,
                    )
                if int(row["revision"]) != revision:
                    raise QueueError(
                        "revision_conflict",
                        "the message changed since you last saw it",
                        revision=int(row["revision"]),
                        message_id=message_id,
                    )
                rows.append(row)
            target = rows[0]["target_session_id"]
            wanted = {str(row["id"]) for row in rows}
            if len(wanted) != len(rows) or any(
                row["target_session_id"] != target for row in rows
            ):
                raise QueueError(
                    "invalid_batch",
                    "messages sent together must be different messages in one queue",
                    status=400,
                )
            if expected_inbox is not None:
                for expected, actual in zip(expected_inbox, rows, strict=True):
                    snapshot = _row_to_message(actual)
                    if any(expected[k] != snapshot[k] for k in (
                        "target_session_id", "target_agent_run_id", "constraints", "state",
                        "updated_at",
                    )) or schedule_status(snapshot, now) != "due":
                        raise QueueError("inbox_changed", "inbox item changed before delivery")
            lanes = {r["sender_kind"] == "agent" or bool(r["solicited_by"]) for r in rows}
            if len(lanes) != 1 and initiator != "user":
                raise QueueError("invalid_batch", "send inbox and user prompts separately")
            # Legacy clients can manually select a mixed batch. In that case
            # enforce the original ordering across every item they saw.
            inbox = lanes == {True}
            if initiator != "user" and any(r["state"] != "armed" for r in rows):
                raise QueueError("not_armed", "automatic delivery requires armed messages")
            if initiator == "hook" and not inbox:
                raise QueueError("invalid_batch", "only inbox messages can attach to hooks")
            # Only user prompts have strict head-of-line order. A peer's draft,
            # scheduled update or muted channel must not block an unrelated reply.
            leading = rows if inbox else self._db.execute(
                "SELECT id, state FROM queue_messages WHERE target_session_id=?"
                " AND (? OR (sender_kind!='agent' AND solicited_by IS NULL))"
                " AND state IN ('draft','armed','blocked','delivering')"
                " ORDER BY position LIMIT ?",
                (target, len(lanes) > 1, len(rows)),
            ).fetchall()
            for row, actual in zip(rows, leading, strict=True):
                if row["id"] == actual["id"]:
                    continue
                if str(actual["id"]) in wanted:
                    raise QueueError(
                        "queue_order_changed",
                        "the queue was reordered since you last saw it",
                    )
                raise QueueError(
                    "head_of_line_blocked",
                    "an earlier pending message must be sent, cancelled, or skipped first",
                    blocking_message_id=str(actual["id"]),
                    blocking_state=str(actual["state"]),
                )
            claimed: list[ClaimedMessage] = []
            for index, row in enumerate(rows):
                delivery_id = str(uuid.uuid4())
                self._db.execute(
                    "UPDATE queue_messages SET state='delivering', updated_at=? WHERE id=?",
                    (now, row["id"]),
                )
                self._db.execute(
                    "INSERT INTO queue_deliveries"
                    "(id,message_id,idempotency_key,revision,target_session_id,"
                    "target_agent_run_id,confirmed,initiator,batch_id,outcome,created_at) "
                    "VALUES(?,?,?,?,?,?,0,?,?,'pending',?)",
                    (
                        delivery_id,
                        row["id"],
                        idempotency_key if index == 0 else None,
                        int(row["revision"]),
                        row["target_session_id"],
                        row["target_agent_run_id"],
                        initiator,
                        batch_id,
                        now,
                    ),
                )
                claimed.append(ClaimedMessage(delivery_id, _row_to_message(row)))
            self._db.commit()
            return {"status": "claimed", "batch_id": batch_id, "claimed": claimed}

        return await self._run(op)

    async def finalize_delivery(
        self,
        delivery_id: str,
        message_id: str,
        *,
        outcome: str,
        message_state: str,
        delivery_state: str | None = None,
        reasons: list[str] | None = None,
        confirmed: bool = False,
        interjected: bool = False,
        submitted: bool | None = None,
        error: str | None = None,
        byte_count: int | None = None,
        blocked_reasons: list[str] | None = None,
        stranded_reason: str | None = None,
        cancel_kind: str | None = None,
    ) -> dict[str, Any]:
        """Close one delivery attempt (`finalize_deliveries` of one)."""
        (message,) = await self.finalize_deliveries(
            [
                DeliveryResult(
                    delivery_id,
                    message_id,
                    outcome=outcome,
                    message_state=message_state,
                    delivery_state=delivery_state,
                    reasons=reasons,
                    confirmed=confirmed,
                    interjected=interjected,
                    submitted=submitted,
                    error=error,
                    byte_count=byte_count,
                    blocked_reasons=blocked_reasons,
                    stranded_reason=stranded_reason,
                    cancel_kind=cancel_kind,
                )
            ]
        )
        return message

    async def finalize_deliveries(
        self, results: Sequence[DeliveryResult]
    ) -> list[dict[str, Any]]:
        """Close every attempt of one write, in one transaction.

        One transaction because the write was one act: a daemon that died between two
        rows of a batch would otherwise restart with half of it sent and the other
        half reported as interrupted.
        """
        now = time.time()

        def op() -> list[dict[str, Any]]:
            fresh: list[dict[str, Any]] = []
            for result in results:
                # A refused attempt released its idempotency key: the key exists to
                # prevent duplicate *deliveries*, and a refusal never wrote the PTY -
                # pinning it would make the confirm retry replay the refusal forever.
                # Sent and failed attempts keep theirs (failed may have written).
                self._db.execute(
                    "UPDATE queue_deliveries SET outcome=?, delivery_state=?, reasons_json=?,"
                    " confirmed=?, interjected=?, submitted=?, error=?, bytes=?, completed_at=?,"
                    " idempotency_key=CASE WHEN ?='refused' THEN NULL ELSE idempotency_key END"
                    " WHERE id=? AND outcome='pending'",
                    (
                        result.outcome,
                        result.delivery_state,
                        _dumps(result.reasons),
                        int(result.confirmed),
                        int(result.interjected),
                        None if result.submitted is None else int(result.submitted),
                        result.error,
                        result.byte_count,
                        now,
                        result.outcome,
                        result.delivery_id,
                    ),
                )
                self._db.execute(
                    "UPDATE queue_messages SET state=?, blocked_reasons_json=?,"
                    " stranded_reason=?, cancel_kind=COALESCE(?,cancel_kind),"
                    " sent_at=CASE WHEN ?='sent' THEN ? ELSE sent_at END, updated_at=?"
                    " WHERE id=? AND state NOT IN ('failed','stranded','cancelled','deleted')",
                    (
                        result.message_state,
                        _dumps(result.blocked_reasons),
                        result.stranded_reason,
                        result.cancel_kind,
                        result.message_state,
                        now,
                        now,
                        result.message_id,
                    ),
                )
                row = self._db.execute(
                    "SELECT * FROM queue_messages WHERE id=?", (result.message_id,)
                ).fetchone()
                assert row is not None
                fresh.append(_row_to_message(row))
            self._db.commit()
            return fresh

        return await self._run(op)

    async def deliveries(self, message_id: str) -> list[dict[str, Any]]:
        def op() -> list[dict[str, Any]]:
            rows = self._db.execute(
                "SELECT * FROM queue_deliveries WHERE message_id=? ORDER BY created_at DESC"
                " LIMIT 50",
                (message_id,),
            ).fetchall()
            result = []
            for row in rows:
                item = dict(row)
                raw = item.pop("reasons_json", None)
                item["reasons"] = json.loads(raw) if raw else None
                # Three-valued, and it has to stay that way through the API: a
                # row from before the column, and an interject with no turn
                # boundary to witness, are both "unknown" rather than "no".
                submitted = item.get("submitted")
                item["submitted"] = None if submitted is None else bool(submitted)
                result.append(item)
            return result

        return await self._run(op)

    async def set_arrival(self, message_ids: Sequence[str], arrival: str) -> None:
        """Record how sent messages reached the CLI (`prompt_arrival.py`).

        Neither ``revision`` nor ``updated_at`` moves: nothing about the message changed,
        and the second orders lists that a late report must not reshuffle.
        """

        def op() -> None:
            self._db.executemany(
                "UPDATE queue_messages SET arrival=? WHERE id=?",
                [(arrival, message_id) for message_id in message_ids],
            )
            self._db.commit()

        await self._run(op)

    # -- Phase 5: constraints, mailbox, relay bounds --------------------------

    async def set_constraints(
        self, message_id: str, constraints: dict[str, Any] | None
    ) -> dict[str, Any]:
        """Replace a pending message's delivery constraints (schedule/expiry).

        A schedule is a property of the queue item, never a timer held by a
        sender's UI (`ROADMAP.md` Phase 5): a browser timer dies with the tab
        and a private daemon timer would be a second, unaudited delivery path.
        Constraints do not change the body, so they do not bump ``revision`` —
        the revision contract is about the text the user saw being the text
        delivered.
        """
        now = time.time()

        def op() -> dict[str, Any]:
            row = self._db.execute(
                "SELECT * FROM queue_messages WHERE id=?", (message_id,)
            ).fetchone()
            if row is None:
                raise QueueError("not_found", "no such queue message", status=404)
            if row["state"] not in PENDING_STATES:
                raise QueueError(
                    "immutable_state",
                    f"a {row['state']} message cannot be rescheduled",
                    state=row["state"],
                )
            self._db.execute(
                "UPDATE queue_messages SET constraints_json=?, updated_at=? WHERE id=?",
                (_dumps(constraints or None), now, message_id),
            )
            self._db.commit()
            fresh = self._db.execute(
                "SELECT * FROM queue_messages WHERE id=?", (message_id,)
            ).fetchone()
            assert fresh is not None
            return _row_to_message(fresh)

        return await self._run(op)

    async def expired_pending(self, now: float) -> list[dict[str, Any]]:
        """Pending items whose ``constraints.expires_at`` has passed."""

        def op() -> list[dict[str, Any]]:
            rows = self._db.execute(
                "SELECT * FROM queue_messages WHERE state IN ('draft','armed','blocked')"
                " AND constraints_json IS NOT NULL",
            ).fetchall()
            due: list[dict[str, Any]] = []
            for row in rows:
                item = _row_to_message(row)
                constraints = item.get("constraints") or {}
                expires_at = constraints.get("expires_at")
                if isinstance(expires_at, int | float) and now >= float(expires_at):
                    due.append(item)
            return due

        return await self._run(op)

    async def mailbox(
        self,
        *,
        author: str = "all",
        role: str | None = None,
        project_id: str | None = None,
        target_session_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Application-wide message list filtered by authorship and target.

        ``role`` keeps the old ``inbox``/``outbox`` callers compatible. Those
        names were misleading because the partition has always been based on
        authorship, not direction relative to a Project or session.
        """
        if role is not None:
            author = {"inbox": "non_human", "outbox": "human"}.get(role, role)
        if author == "non_human":
            kinds = tuple(kind for kind in SENDER_KINDS if kind not in HUMAN_SENDER_KINDS)
        elif author == "human":
            kinds = tuple(sorted(HUMAN_SENDER_KINDS))
        else:
            kinds = SENDER_KINDS

        def op() -> list[dict[str, Any]]:
            placeholders = ",".join("?" for _ in kinds)
            conditions = ["state!='deleted'", f"sender_kind IN ({placeholders})"]
            parameters: list[Any] = list(kinds)
            if project_id:
                conditions.append("project_id=?")
                parameters.append(project_id)
            if target_session_id:
                conditions.append("target_session_id=?")
                parameters.append(target_session_id)
            rows = self._db.execute(
                f"SELECT * FROM queue_messages WHERE {' AND '.join(conditions)}"
                " ORDER BY created_at DESC LIMIT ?",
                (*parameters, max(1, min(limit, 500))),
            ).fetchall()
            return [_row_to_message(row) for row in rows]

        return await self._run(op)

    async def mailbox_targets(self) -> list[dict[str, Any]]:
        """Targets represented in retained mailbox rows, including ended sessions."""

        def op() -> list[dict[str, Any]]:
            rows = self._db.execute(
                "SELECT target_session_id, MAX(target_label) label, MAX(project_id) project_id,"
                " MAX(updated_at) updated_at FROM queue_messages WHERE state!='deleted'"
                " GROUP BY target_session_id"
                " ORDER BY updated_at DESC"
            ).fetchall()
            return [dict(row) for row in rows]

        return await self._run(op)

    async def sender_message_count(self, sender_kind: str, sender_id: str, since: float) -> int:
        """How many messages one origin has staged since ``since`` (per-origin budget)."""

        def op() -> int:
            row = self._db.execute(
                "SELECT COUNT(*) n FROM queue_messages WHERE sender_kind=? AND sender_id=?"
                " AND created_at>=?",
                (sender_kind, sender_id, since),
            ).fetchone()
            return int(row["n"]) if row else 0

        return await self._run(op)

    async def pending_message_count(self, target_session_id: str) -> int:
        """Undelivered items of any authorship waiting at one target.

        Read at the moment a grant lapses, because "how many messages did this
        strand" is the fact that turns a lapse from a state into an incident.
        """

        def op() -> int:
            row = self._db.execute(
                "SELECT COUNT(*) n FROM queue_messages WHERE target_session_id=?"
                " AND state IN ('draft','armed','blocked','delivering')",
                (target_session_id,),
            ).fetchone()
            return int(row["n"]) if row else 0

        return await self._run(op)

    async def open_reply_windows(
        self, session_ids: Collection[str], since: float
    ) -> dict[str, dict[str, Any]]:
        """The most recent *delivered* agent message each of these sessions sent.

        The evidence behind the bounded reply window (`auto-delivery.md`): a
        session whose own message reached a peer inside ``since`` is waiting on
        an answer, which is the opposite of the untouched conversation the idle
        lapse exists to close. Derived from the queue rather than tracked in a
        second table, exactly like thread identity and chain depth, so it cannot
        disagree with the audit trail.

        ``state='sent'`` is deliberate: staging a message proves nothing about
        whether an exchange is live, and an armed message nothing ever delivered
        is the very failure this is meant to explain rather than to reward.
        """
        ids = list(session_ids)
        if not ids:
            return {}

        def op() -> dict[str, dict[str, Any]]:
            placeholders = ",".join("?" * len(ids))
            rows = self._db.execute(
                "SELECT sender_id, thread_id, target_session_id, MAX(sent_at) sent_at"
                " FROM queue_messages WHERE sender_kind='agent' AND state='sent'"
                f" AND sent_at>=? AND sender_id IN ({placeholders})"
                " GROUP BY sender_id",
                (since, *ids),
            ).fetchall()
            return {
                str(row["sender_id"]): {
                    "thread_id": str(row["thread_id"] or "") or None,
                    "peer_session_id": str(row["target_session_id"] or "") or None,
                    "sent_at": float(row["sent_at"] or 0.0),
                }
                for row in rows
            }

        return await self._run(op)

    async def pending_from_sender_kind(self, target_session_id: str, sender_kind: str) -> int:
        """Outstanding pending items of one sender kind aimed at a target."""

        def op() -> int:
            row = self._db.execute(
                "SELECT COUNT(*) n FROM queue_messages WHERE target_session_id=?"
                " AND sender_kind=? AND state IN ('draft','armed','blocked','delivering')",
                (target_session_id, sender_kind),
            ).fetchone()
            return int(row["n"]) if row else 0

        return await self._run(op)

    async def inbound_relay_context(
        self, session_id: str, agent_run_id: str | None, peer_id: str | None = None
    ) -> dict[str, Any]:
        """The relay thread a session's next message to ``peer_id`` continues.

        Chain depth, the cycle path, and the thread identity are derived from
        the queue itself — the message rows already record who sent what to
        whom — so no separate relay-state table can drift out of sync with the
        audit trail.

        Which inbound message to inherit from is a policy question, not an
        arbitrary pick. When ``peer_id`` has messaged this session, the answer
        is *their most recent message*: that is the thread a reply belongs to.
        Otherwise the answer is the deepest live chain, because a message to a
        new session extends whichever chain travelled furthest to get here.
        Preferring the peer is what keeps one unrelated deep chain from wedging
        every other conversation a session is in.
        """

        def op() -> dict[str, Any]:
            # The run filter belongs in SQL: applying it after `LIMIT 1` lets a
            # row from a previous run mask the current run's real context and
            # silently report an unrelayed session.
            rows = self._db.execute(
                "SELECT * FROM queue_messages WHERE target_session_id=? AND sender_kind='agent'"
                " AND state='sent' AND (? IS NULL OR target_agent_run_id IS NULL"
                " OR target_agent_run_id=?) ORDER BY sent_at DESC, position DESC LIMIT 100",
                (session_id, agent_run_id or None, agent_run_id or None),
            ).fetchall()
            items = [_row_to_message(row) for row in rows]
            chosen: dict[str, Any] | None = None
            if peer_id:
                chosen = next(
                    (item for item in items if str(item.get("sender_id") or "") == peer_id),
                    None,
                )
            if chosen is None and items:
                chosen = max(items, key=lambda item: int(item.get("chain_depth") or 0))
            if chosen is None:
                return {"depth": 0, "path": [], "thread_id": None, "from_session": None}
            origin = chosen.get("origin") or {}
            path = origin.get("path") if isinstance(origin, dict) else None
            return {
                "depth": int(chosen.get("chain_depth") or 0),
                "path": [str(entry) for entry in path] if isinstance(path, list) else [],
                "thread_id": str(chosen.get("thread_id") or "") or None,
                "from_session": str(chosen.get("sender_id") or "") or None,
            }

        return await self._run(op)

    async def thread_message_count(self, thread_id: str) -> int:
        """Agent messages staged in one relay thread, deleted rows excluded.

        This is the volume bound on a back-and-forth. Chain depth cannot serve
        that purpose once replies are allowed: a two-party exchange never
        reaches a new session, so its depth is constant no matter how long the
        two of them keep talking.
        """

        def op() -> int:
            row = self._db.execute(
                "SELECT COUNT(*) n FROM queue_messages WHERE thread_id=?"
                " AND sender_kind='agent' AND state!='deleted'",
                (thread_id,),
            ).fetchone()
            return int(row["n"]) if row else 0

        return await self._run(op)

    # -- Phase 5: auto-delivery policy and proving-period counters ------------

    async def auto_policy(self, session_id: str) -> dict[str, Any] | None:
        key = ("auto_policy", session_id)
        cached = self._cached(key)
        if cached is _MISS:

            def op() -> dict[str, Any] | None:
                row = self._db.execute(
                    "SELECT * FROM queue_auto_policy WHERE session_id=?", (session_id,)
                ).fetchone()
                return self._remember(key, dict(row) if row else None)

            cached = await self._run(op)
        return dict(cached) if cached is not None else None

    async def auto_policies(
        self, session_ids: Collection[str] | None = None
    ) -> list[dict[str, Any]]:
        """Policy rows, optionally restricted to the given session ids.

        Rows are never deleted (an explicit opt-out or a failed-delivery hold must
        survive), so the table accumulates one row per session ever granted. The
        controller polls every second and only live sessions can be delivered to,
        so it passes their ids here rather than paying for the whole history —
        measured at 106 rows scanned per tick with 12 live sessions before the
        filter existed.
        """

        if session_ids is not None and not session_ids:
            return []
        key = (
            "auto_policies",
            None if session_ids is None else frozenset(str(item) for item in session_ids),
        )
        cached = self._cached(key)
        if cached is _MISS:
            ids = None if session_ids is None else list(session_ids)

            def op() -> tuple[dict[str, Any], ...]:
                query = "SELECT * FROM queue_auto_policy WHERE session_id!=?"
                params: list[str] = [AUTO_POLICY_GLOBAL]
                if ids is not None:
                    placeholders = ",".join("?" * len(ids))
                    query += f" AND session_id IN ({placeholders})"
                    params.extend(ids)
                rows = self._db.execute(query + " ORDER BY updated_at DESC", params).fetchall()
                return self._remember(key, tuple(dict(row) for row in rows))

            cached = await self._run(op)
        return [dict(row) for row in cached]

    async def set_auto_policy(self, session_id: str, **fields: Any) -> dict[str, Any]:
        """Upsert one policy row; only the named columns change."""
        allowed = {
            "enabled",
            "agent_run_id",
            "accept_agent_messages",
            "accept_agent_interjections",
            "expires_at",
            "max_sends",
            "sends_used",
            "paused",
            "disabled_reason",
            "enabled_at",
            "disabled_at",
            "lapse_idle_seconds",
            "lapse_window_minutes",
            "lapse_pending",
            "updated_by",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise QueueError(
                "invalid_policy", f"unknown policy fields: {sorted(unknown)}", status=400
            )
        now = time.time()

        def op() -> dict[str, Any]:
            self._db.execute(
                "INSERT INTO queue_auto_policy(session_id,updated_at) VALUES(?,?)"
                " ON CONFLICT(session_id) DO NOTHING",
                (session_id, now),
            )
            if fields:
                assignments = ", ".join(f"{name}=?" for name in fields)
                self._db.execute(
                    f"UPDATE queue_auto_policy SET {assignments}, updated_at=? WHERE session_id=?",
                    (*fields.values(), now, session_id),
                )
            else:
                self._db.execute(
                    "UPDATE queue_auto_policy SET updated_at=? WHERE session_id=?",
                    (now, session_id),
                )
            self._db.commit()
            row = self._db.execute(
                "SELECT * FROM queue_auto_policy WHERE session_id=?", (session_id,)
            ).fetchone()
            assert row is not None
            return dict(row)

        return await self._run(op)

    async def consume_auto_send(self, session_id: str, max_sends: int) -> bool:
        """Atomically take one auto-send slot; False when the budget is spent.

        The reservation happens before the PTY write, so a crash mid-send can
        only ever *lose* a slot, never let the cap be exceeded.
        """
        now = time.time()

        def op() -> bool:
            cursor = self._db.execute(
                "UPDATE queue_auto_policy SET sends_used=sends_used+1, updated_at=?"
                " WHERE session_id=? AND enabled=1 AND (?<=0 OR sends_used<?)",
                (now, session_id, max_sends, max_sends),
            )
            self._db.commit()
            return bool(cursor.rowcount)

        return await self._run(op)

    async def release_auto_send(self, session_id: str) -> None:
        """Give back a reserved slot when the attempt never reached the PTY."""
        now = time.time()

        def op() -> None:
            self._db.execute(
                "UPDATE queue_auto_policy SET sends_used=MAX(0,sends_used-1), updated_at=?"
                " WHERE session_id=?",
                (now, session_id),
            )
            self._db.commit()

        await self._run(op)

    async def credit_auto_attention(self, session_id: str, *, by: str) -> bool:
        """Evidence that this conversation is live: refresh its auto-send budget.

        The consecutive cap exists to bound an *unattended* run — a session being
        pushed by something that never answers. Two facts contradict that, and
        both arrive here: a human pressing send, and the session itself writing a
        reply to a peer. Either resets the count.

        Resetting the count alone was not enough, and that was the bug. Once the
        cap fired it also wrote ``enabled=0`` with a disable reason, and the
        controller's conversation-default pass deliberately refuses to restore
        anything but a *lapse* — so a grant that hit the cap stayed off for the
        rest of the run while ``sends_used`` sat at 0, and the documented
        "a manual send resets the count" recovery did nothing. Observed live
        2026-08-19: every session in a three-way agent exchange read
        ``enabled=0, sends_used=0, disabled_reason="reached 3 consecutive
        automatic sends"``, and the operator hand-pumped 20 manual sends to keep
        the conversation moving.

        So this clears the disable too — but *only* when the cap is what wrote
        it. An explicit opt-out, a failed delivery, a replaced run, and a lapse
        each mean something different and are left exactly as they are. Returns
        whether a disabled grant was restored. Never inserts a policy row: a
        session with no grant has nothing to credit.
        """
        now = time.time()

        def op() -> bool:
            row = self._db.execute(
                "SELECT enabled, disabled_reason FROM queue_auto_policy WHERE session_id=?",
                (session_id,),
            ).fetchone()
            if row is None:
                return False
            restore = not row["enabled"] and is_send_cap_reason(row["disabled_reason"])
            if restore:
                self._db.execute(
                    "UPDATE queue_auto_policy SET sends_used=0, enabled=1,"
                    " disabled_reason=NULL, enabled_at=?, updated_at=?, updated_by=?"
                    " WHERE session_id=?",
                    (now, now, by, session_id),
                )
            else:
                self._db.execute(
                    "UPDATE queue_auto_policy SET sends_used=0, updated_at=? WHERE session_id=?",
                    (now, session_id),
                )
            self._db.commit()
            return restore

        return await self._run(op)

    async def bump_counter(self, name: str, delta: float = 1.0) -> None:
        now = time.time()

        def op() -> None:
            self._db.execute(
                "INSERT INTO queue_auto_counters(name,value,updated_at) VALUES(?,?,?)"
                " ON CONFLICT(name) DO UPDATE SET value=value+excluded.value,"
                " updated_at=excluded.updated_at",
                (name, delta, now),
            )
            self._db.commit()

        await self._run(op)

    async def set_counter(self, name: str, value: float) -> None:
        now = time.time()

        def op() -> None:
            self._db.execute(
                "INSERT INTO queue_auto_counters(name,value,updated_at) VALUES(?,?,?)"
                " ON CONFLICT(name) DO UPDATE SET value=excluded.value,"
                " updated_at=excluded.updated_at",
                (name, value, now),
            )
            self._db.commit()

        await self._run(op)

    async def counters(self) -> dict[str, float]:
        cached = self._cached("counters")
        if cached is _MISS:

            def op() -> dict[str, float]:
                rows = self._db.execute("SELECT name, value FROM queue_auto_counters").fetchall()
                return self._remember(
                    "counters", {str(row["name"]): float(row["value"]) for row in rows}
                )

            cached = await self._run(op)
        return dict(cached)

    # -- stranding and reconciliation ----------------------------------------

    def _close_open_deliveries(self, message_id: str, error: str, now: float) -> None:
        """Worker-thread helper: no attempt row may stay ``pending`` forever."""
        self._db.execute(
            "UPDATE queue_deliveries SET outcome='failed', error=?, completed_at=?"
            " WHERE message_id=? AND outcome='pending'",
            (error, now, message_id),
        )

    async def fail_interrupted(self, message_id: str, error: str) -> dict[str, Any] | None:
        """Mark a ``delivering`` item failed (restart caught it mid-send)."""
        now = time.time()

        def op() -> dict[str, Any] | None:
            cursor = self._db.execute(
                "UPDATE queue_messages SET state='failed', stranded_reason=?, updated_at=?"
                " WHERE id=? AND state='delivering'",
                (error, now, message_id),
            )
            if cursor.rowcount:
                self._close_open_deliveries(message_id, error, now)
            self._db.commit()
            if not cursor.rowcount:
                return None
            fresh = self._db.execute(
                "SELECT * FROM queue_messages WHERE id=?", (message_id,)
            ).fetchone()
            return _row_to_message(fresh) if fresh else None

        return await self._run(op)

    async def strand_pending(self, target_session_id: str, reason: str) -> list[dict[str, Any]]:
        """Strand every pending item for an ended/replaced target.

        A ``delivering`` item is different: its PTY write may or may not have
        landed, so it becomes ``failed`` (requiring user reconciliation), never
        a silently re-sendable pending item.
        """
        now = time.time()

        def op() -> list[dict[str, Any]]:
            rows = self._db.execute(
                "SELECT id, state FROM queue_messages WHERE target_session_id=?"
                " AND state IN ('draft','armed','blocked','delivering')",
                (target_session_id,),
            ).fetchall()
            changed: list[str] = []
            for row in rows:
                if row["state"] == "delivering":
                    error = f"delivery interrupted: {reason}"
                    self._db.execute(
                        "UPDATE queue_messages SET state='failed', updated_at=?,"
                        " stranded_reason=? WHERE id=?",
                        (now, error, row["id"]),
                    )
                    self._close_open_deliveries(str(row["id"]), error, now)
                else:
                    self._db.execute(
                        "UPDATE queue_messages SET state='stranded', stranded_reason=?,"
                        " updated_at=? WHERE id=?",
                        (reason, now, row["id"]),
                    )
                changed.append(str(row["id"]))
            if changed:
                self._db.commit()
            result: list[dict[str, Any]] = []
            for message_id in changed:
                fresh = self._db.execute(
                    "SELECT * FROM queue_messages WHERE id=?", (message_id,)
                ).fetchone()
                if fresh is not None:
                    result.append(_row_to_message(fresh))
            return result

        return await self._run(op)

    async def pending_targets(self) -> list[dict[str, Any]]:
        def op() -> list[dict[str, Any]]:
            rows = self._db.execute(
                "SELECT * FROM queue_messages"
                " WHERE state IN ('draft','armed','blocked','delivering')",
            ).fetchall()
            return [_row_to_message(row) for row in rows]

        return await self._run(op)

    async def prune(self, retention_days: int) -> None:
        """Age out terminal-state messages and their audit rows.

        Pending items (including stranded's pending siblings) never age out —
        only completed history does. Stranded items are terminal but must stay
        visible/exportable, so they get the same window as sent ones rather
        than an early cut.
        """
        cutoff = time.time() - max(1, retention_days) * 86400

        def op() -> None:
            rows = self._db.execute(
                "SELECT id FROM queue_messages WHERE state IN ('sent','failed','cancelled',"
                "'stranded','deleted') AND updated_at<?",
                (cutoff,),
            ).fetchall()
            ids = [str(row["id"]) for row in rows]
            for message_id in ids:
                self._db.execute("DELETE FROM queue_messages WHERE id=?", (message_id,))
                self._db.execute("DELETE FROM queue_deliveries WHERE message_id=?", (message_id,))
            self._db.execute("DELETE FROM inbox_posts WHERE created<?", (cutoff,))
            self._db.execute("DELETE FROM inbox_members WHERE updated<?", (cutoff,))
            self._db.execute("DELETE FROM queue_deliveries WHERE created_at<?", (cutoff,))
            self._db.commit()

        await self._run(op)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._executor.submit(self._db.close).result()
        self._executor.shutdown(wait=True)


class PromptQueueService:
    """The typed daemon operations every queue client calls.

    The daemon owns ordering, revision checks, readiness, identity, and audit
    (`CONTROL_PLANE_ROADMAP.md` §7.1); the browser is just one caller, and the
    Phase 5 MCP tools become other callers of these same methods.
    """

    def __init__(
        self,
        store: PromptQueueStore,
        sessions: Any,
        events: Any,
        readiness: Any,
        write_operator_input: OperatorWriter,
        *,
        submit_delay: float = SUBMIT_DELAY_SECONDS,
        submit_confirm_seconds: float = SUBMIT_CONFIRM_SECONDS,
        submit_retry_delays: Sequence[float] = SUBMIT_RETRY_DELAYS,
    ) -> None:
        self.store = store
        self.sessions = sessions
        self.events = events
        self.readiness = readiness
        self._write = write_operator_input
        self._submit_delay = submit_delay
        # The two halves of the submit ladder, injectable for the same reason
        # `submit_delay` is: a test that has to spend the real six seconds of a
        # failing delivery is a test nobody runs in a loop.
        self._submit_confirm_seconds = submit_confirm_seconds
        self._submit_retry_delays = tuple(submit_retry_delays)
        self._queue: asyncio.Queue[Any] | None = None
        # Arrival reports being written down. Held because a task nothing references can
        # be collected mid-write, and awaited on stop because the store closes after it.
        self._arrivals: set[asyncio.Task[None]] = set()

    # -- lifecycle ------------------------------------------------------------

    async def start(self) -> None:
        await self._reconcile_startup()
        self._queue = self.events.subscribe(name="prompt-queue")
        background.start(QUEUE_EVENT_LOOP, self._consume)

    async def stop(self) -> None:
        await background.stop(QUEUE_EVENT_LOOP)
        if self._queue is not None:
            self.events.unsubscribe(self._queue)
            self._queue = None
        if self._arrivals:
            await asyncio.gather(*self._arrivals, return_exceptions=True)

    async def _consume(self) -> None:
        assert self._queue is not None
        while True:
            event = await self._queue.get()
            with background.iteration(QUEUE_EVENT_LOOP):
                if event.type == "inbox_context_observed" and event.session_id:
                    rows = await self.store.inbox_receipt(
                        event.session_id, str(event.payload["run"]), str(event.payload["receipt"])
                    )
                    if rows:
                        await self._record_arrival(
                            [row["id"] for row in rows], event.session_id, INTACT
                        )
                elif event.type in {"session_exited", "session_crashed"} and event.session_id:
                    await self._strand(event.session_id, "target session ended")
                elif event.type == "backend_demoted" and event.session_id:
                    await self._strand(
                        event.session_id, "target agent run ended (demoted to shell)"
                    )
                elif event.type == "agent_conversation_rolled" and event.session_id:
                    # An in-CLI `/clear` wipes the conversation the item was
                    # written for while the session itself lives on. Delivering
                    # into the successor is exactly the silent retarget the
                    # bind-on-first-run rule forbids, and before the run boundary
                    # existed this was the one way to get it.
                    await self._strand(event.session_id, "target agent conversation was replaced")

    async def _reconcile_startup(self) -> None:
        """After adoption, strand pending items whose target did not survive.

        Sessions normally survive a daemon restart via the PTY supervisor; a
        target that is gone, ended, or running a different agent run than the
        one an item bound to is stranded here rather than silently retargeted.
        Items caught mid-``delivering`` become ``failed``: whether the PTY
        write landed is unknowable, and guessing either way risks a duplicate
        or lost delivery.
        """
        pending = await self.store.pending_targets()
        by_target: dict[str, list[dict[str, Any]]] = {}
        for item in pending:
            by_target.setdefault(str(item["target_session_id"]), []).append(item)
        for target_id, items in by_target.items():
            session = self.sessions.sessions.get(target_id)
            if session is None:
                await self._strand(target_id, "target session did not survive restart")
                continue
            record = session.record
            if record.state in {"exited", "crashed"}:
                await self._strand(target_id, "target session ended")
                continue
            for item in items:
                bound = item.get("target_agent_run_id")
                current = record.agent_run_id
                if bound and current and bound != current:
                    await self._strand(target_id, "target agent run was replaced")
                    break
                if item["state"] == "delivering":
                    await self.store.fail_interrupted(
                        str(item["id"]),
                        "delivery interrupted by daemon restart; verify the terminal",
                    )
                    await self._emit_updated(item["id"], target_id, "failed")

    async def _strand(self, target_session_id: str, reason: str) -> None:
        changed = await self.store.strand_pending(target_session_id, reason)
        for item in changed:
            await self._emit_updated(item["id"], target_session_id, str(item["state"]))

    async def _emit_updated(self, message_id: str, target_session_id: str, state: str) -> None:
        summary = await self.store.messages_for_target(target_session_id)
        self.events.emit_background(
            "queue_updated",
            session_id=target_session_id,
            message_id=str(message_id),
            state=state,
            pending=int(summary["pending"]),
        )

    # -- delivery mechanics ---------------------------------------------------

    def _paste_settle(self, byte_count: int, backend: object = None) -> float:
        """How long to wait between the paste and the submit, sized to the body.

        Both terms come from the harness (`paste_submit_settle_rules`), because
        the CLIs differ by more than a factor of three here and one constant for
        all of them could only ever be right for one. The service-level
        ``submit_delay`` remains a floor so a test or an operator can slow every
        delivery down, and never a ceiling: lowering it must not undo a harness's
        own measured need.
        """
        return paste_submit_settle_seconds(backend, byte_count, floor=self._submit_delay)

    def _screen_state(self, session: Any) -> str:
        """What the CLI's own screen is showing, or ``unknown``.

        Read through the readiness tracker so delivery and readiness classify one
        screen with one set of rules. A caller that cannot answer (an older stub,
        a tracker without the method) degrades to ``unknown``, which this module
        treats as no evidence rather than as bad news.
        """
        reader = getattr(self.readiness, "screen_state", None)
        if reader is None:
            return "unknown"
        try:
            return str(reader(session))
        except Exception:  # pragma: no cover - a classifier fault is not a delivery fault
            log.debug("screen classification failed during delivery", exc_info=True)
            return "unknown"

    def _submit_baseline(self, session: Any) -> dict[str, Any]:
        """The facts a submit would visibly change, sampled just before pressing."""
        record = session.record
        return {
            "turn_epoch": int(getattr(record, "turn_epoch", 0) or 0),
            "state": str(getattr(record, "state", "") or ""),
            "turn_started_at": float(getattr(record, "turn_started_at", 0.0) or 0.0),
            "screen": self._screen_state(session),
        }

    def _turn_began(self, session: Any, baseline: Mapping[str, Any]) -> bool:
        """Whether a *new* turn has visibly opened since ``baseline``.

        This is the oracle the queue lacked. Its predecessor accepted any PTY
        byte inside 600 ms, which cannot distinguish the two outcomes it exists
        to tell apart: a CLI that took the Enter and started a turn, and a CLI
        that inserted it into the composer as a newline. Both repaint, both emit
        bytes, and on 2026-09-04 the second one was reported as the first for
        four of seven messages.

        A turn opening is what a submit *is*, so every source that can witness
        one counts, and any one of them is enough:

        - the observed root turn epoch advanced, or the session left idle for a
          running state (hooks and the transcript, ordered but seconds late), or
        - the CLI's own screen changed into its working affordance ("esc to
          interrupt"), which is immediate and is the only source a harness with
          no hooks and no transcript has at all.

        A session that was *already* working has no such transition available,
        which is why an interject is classified separately and never retried.
        """
        record = session.record
        if int(getattr(record, "turn_epoch", 0) or 0) > int(baseline["turn_epoch"]):
            return True
        state = str(getattr(record, "state", "") or "")
        if state in TURN_OPEN_STATES and str(baseline["state"]) not in TURN_OPEN_STATES:
            return True
        started = float(getattr(record, "turn_started_at", 0.0) or 0.0)
        if started > float(baseline["turn_started_at"]):
            return True
        screen = self._screen_state(session)
        return screen == "working" and str(baseline["screen"]) != "working"

    async def _await_turn(self, session: Any, baseline: Mapping[str, Any]) -> bool:
        """Watch for the submit to open a turn, for one confirmation window."""
        deadline = time.monotonic() + self._submit_confirm_seconds
        while time.monotonic() < deadline:
            await asyncio.sleep(SUBMIT_CONFIRM_POLL_SECONDS)
            if str(getattr(session.record, "state", "")) in {"exited", "crashed"}:
                raise RuntimeError(ui_message("prompt_queue.174e21c282"))
            if self._turn_began(session, baseline):
                return True
        return False

    async def _submit(self, session: Any, message_id: str, byte_count: int) -> bool | None:
        """Press submit until a turn opens, or report that none did.

        Returns `True` for a submit witnessed to start a turn, `False` for one
        that provably did not (the bytes are in the composer, unsubmitted, and
        the caller must say so), and `None` when this delivery is unobservable —
        a write into a turn that was already running, where no turn *boundary*
        exists to witness. `None` is not a quiet `True`: it is recorded as
        unknown, because an interject that Codex merged into the running turn's
        prompt and one it dropped look identical from here.

        Retries are the guarantee, not the settle. Each press is preceded by a
        longer wait than the last, and the ladder stops the instant a turn opens,
        so the happy path is still exactly one carriage return.
        """
        baseline = self._submit_baseline(session)
        if str(baseline["state"]) in TURN_OPEN_STATES:
            await self._write(session, SUBMIT_SEQUENCE)
            return None
        await self._write(session, SUBMIT_SEQUENCE)
        if await self._await_turn(session, baseline):
            return True
        for index, delay in enumerate(self._submit_retry_delays, start=2):
            log.info(
                "queue delivery %s: no turn opened after submit %d of a %d byte paste,"
                " waiting %.1fs and pressing again",
                message_id,
                index - 1,
                byte_count,
                delay,
            )
            await asyncio.sleep(delay)
            if self._turn_began(session, baseline):
                return True
            if str(getattr(session.record, "state", "")) in {"exited", "crashed"}:
                raise RuntimeError(ui_message("prompt_queue.174e21c282"))
            await self._write(session, SUBMIT_SEQUENCE)
            if await self._await_turn(session, baseline):
                return True
        return False

    def _await_arrival(self, session: Any, message_ids: list[str], body: str) -> None:
        """Have the CLI's own report of this prompt recorded against its messages."""
        target_id = str(session.record.id)

        def report(arrival: str) -> None:
            if arrival != INTACT:
                log.warning(
                    "queue delivery %s reached %s damaged: %s (%d characters sent)",
                    ",".join(message_ids),
                    target_id,
                    arrival,
                    len(body),
                )
            task = asyncio.get_running_loop().create_task(
                self._record_arrival(message_ids, target_id, arrival)
            )
            self._arrivals.add(task)
            task.add_done_callback(self._arrivals.discard)

        session.sent_prompt = SentPrompt(body, time.time() + REPORT_WINDOW_SECONDS, report)

    async def _record_arrival(
        self, message_ids: list[str], target_id: str, arrival: str
    ) -> None:
        try:
            await self.store.set_arrival(message_ids, arrival)
        except Exception:  # noqa: BLE001 - the delivery stands; only its footnote is lost
            log.exception("could not record how %s arrived", ",".join(message_ids))
            return
        if arrival != INTACT:
            for message_id in message_ids:
                await self._emit_updated(message_id, target_id, "sent")

    # -- target resolution ----------------------------------------------------

    def _live_target(self, target_session_id: str) -> Any:
        session = self.sessions.sessions.get(target_session_id)
        if session is None:
            raise QueueError("unknown_target", "no such session", status=404)
        record = session.record
        if not delivers_prompts_through_pty(record.backend):
            raise QueueError(
                "not_agent_target",
                "queues target agent sessions only (a shell would execute a paste)",
                status=400,
            )
        return session

    # -- typed operations -----------------------------------------------------

    async def enqueue(
        self,
        *,
        message_id: str | None = None,
        target_session_id: str,
        body: str,
        armed: bool = False,
        insert_after: str | None = None,
        sender_kind: str = "user",
        sender_id: str | None = None,
        sender_label: str | None = None,
        origin_session_id: str | None = None,
        correlation_id: str | None = None,
        thread_id: str | None = None,
        chain_depth: int = 0,
        solicited_by: str | None = None,
        origin: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
        constraints: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not body or len(body) > MAX_BODY_CHARS:
            raise QueueError(
                "invalid_body",
                f"body must contain 1–{MAX_BODY_CHARS} characters",
                status=400,
            )
        if sender_kind not in SENDER_KINDS:
            raise QueueError("invalid_sender", "unknown sender kind", status=400)
        constraints = normalize_constraints(constraints)
        # Arming is never the sender's claim. A human's own message may be staged
        # armed by its author; every other kind arms only on the receiver's own
        # authorization, of which there are exactly two forms. An agent-authored
        # message arrives armed under the target's standing `accept_agent_messages`
        # grant (computed in `agent_messaging.py`). Any other non-human sender must
        # name, in `solicited_by`, the request the *target itself* made that this
        # message is the bounded deterministic answer to - which is the consent, and
        # is what stops the floor ("a non-human write ends at a human") from
        # stranding a reply the target explicitly asked for (`land-queue.md`).
        if (
            armed
            and sender_kind not in HUMAN_SENDER_KINDS
            and sender_kind not in SELF_ARMING_SENDER_KINDS
            and not solicited_by
        ):
            armed = False
        session = self._live_target(target_session_id)
        record = session.record
        if record.state in {"exited", "crashed"}:
            raise QueueError("target_ended", "the target session has ended")
        message = await self.store.create_message(
            message_id=message_id,
            target_session_id=target_session_id,
            target_agent_run_id=record.agent_run_id or None,
            target_backend=record.backend,
            target_label=record.name,
            project_id=record.project_id or None,
            body=body,
            armed=armed,
            sender_kind=sender_kind,
            sender_id=sender_id,
            sender_label=sender_label,
            origin_session_id=origin_session_id,
            correlation_id=correlation_id,
            thread_id=thread_id,
            chain_depth=chain_depth,
            solicited_by=solicited_by,
            origin=origin,
            payload=payload,
            constraints=constraints,
            insert_after=insert_after,
        )
        if not message.get("deduplicated"):
            await self._emit_updated(message["id"], target_session_id, str(message["state"]))
        return message

    async def set_constraints(
        self, message_id: str, constraints: dict[str, Any] | None
    ) -> dict[str, Any]:
        """Schedule/expire a pending item (Phase 5 time-based delivery)."""
        message = await self.store.set_constraints(message_id, normalize_constraints(constraints))
        await self._emit_updated(
            message_id, str(message["target_session_id"]), str(message["state"])
        )
        return message

    async def expire_due(self) -> list[dict[str, Any]]:
        """Cancel pending items whose expiry passed. Called by the auto controller."""
        now = time.time()
        expired: list[dict[str, Any]] = []
        for item in await self.store.expired_pending(now):
            message = await self.store.cancel(str(item["id"]), kind="expired")
            await self._emit_updated(
                str(item["id"]), str(item["target_session_id"]), str(message["state"])
            )
            expired.append(message)
        return expired

    async def edit(self, message_id: str, *, revision: int, body: str) -> dict[str, Any]:
        if not body or len(body) > MAX_BODY_CHARS:
            raise QueueError(
                "invalid_body",
                f"body must contain 1–{MAX_BODY_CHARS} characters",
                status=400,
            )
        message = await self.store.edit_body(message_id, revision, body)
        await self._emit_updated(
            message_id, str(message["target_session_id"]), str(message["state"])
        )
        return message

    async def set_armed(self, message_id: str, armed: bool) -> dict[str, Any]:
        message = await self.store.set_armed(message_id, armed)
        await self._emit_updated(
            message_id, str(message["target_session_id"]), str(message["state"])
        )
        return message

    async def move(self, message_id: str, *, after: str | None) -> dict[str, Any]:
        message = await self.store.move_message(message_id, after=after)
        await self._emit_updated(
            message_id, str(message["target_session_id"]), str(message["state"])
        )
        return message

    async def cancel(self, message_id: str, *, kind: str = "cancelled") -> dict[str, Any]:
        if kind not in CANCEL_KINDS:
            raise QueueError(
                "invalid_cancel_kind",
                f"kind must be one of {', '.join(CANCEL_KINDS)}",
                status=400,
            )
        message = await self.store.cancel(message_id, kind=kind)
        await self._emit_updated(
            message_id, str(message["target_session_id"]), str(message["state"])
        )
        return message

    async def delete(self, message_id: str) -> dict[str, Any]:
        result = await self.store.delete_message(message_id)
        if not result["already_deleted"]:
            await self._emit_updated(message_id, str(result["target_session_id"]), "deleted")
        return result

    async def retarget(self, message_id: str, *, target_session_id: str) -> dict[str, Any]:
        session = self._live_target(target_session_id)
        record = session.record
        if record.state in {"exited", "crashed"}:
            raise QueueError("target_ended", "the target session has ended")
        message = await self.store.retarget(
            message_id,
            target_session_id=target_session_id,
            target_agent_run_id=record.agent_run_id or None,
            target_backend=record.backend,
            target_label=record.name,
            project_id=record.project_id or None,
        )
        await self._emit_updated(message_id, target_session_id, str(message["state"]))
        return message

    async def send_next(
        self,
        message_id: str,
        *,
        revision: int,
        idempotency_key: str | None = None,
        confirm: bool = False,
        initiator: str = "user",
    ) -> dict[str, Any]:
        """The typed delivery operation: "send next now".

        Atomically re-checks pending state, revision, and head-of-line in the
        claim, then delivers (`_deliver`).

        ``initiator`` records *who pressed send* in the audit row. The Phase 5
        auto-delivery controller is the only non-human caller and it never
        passes ``confirm=True``: an override is a human act by construction.
        """
        if initiator != "user" and confirm:
            raise QueueError(
                "confirm_requires_user",
                "only a human act may override a not-safe delivery",
                status=400,
            )
        claim = await self.store.claim_batch(
            [(message_id, revision)], idempotency_key, initiator=initiator
        )
        if claim["status"] == "duplicate":
            return self._replayed(claim["delivery"])
        result = await self._deliver(
            claim["claimed"], batch_id=None, confirm=confirm, initiator=initiator
        )
        (final,) = result.pop("messages")
        return {**result, "message": final}

    async def wake_inbox(self, messages: Sequence[dict[str, Any]]) -> None:
        """One guarded, idle-only paste for one bounded set of compatible items."""
        claim = await self.store.claim_batch(
            [(m["id"], m["revision"]) for m in messages],
            None, initiator="auto", expected_inbox=messages,
        )
        await self._deliver(
            claim["claimed"], batch_id=claim["batch_id"], confirm=False,
            initiator="auto", idle_only=True,
        )

    async def send_all(
        self,
        items: Sequence[tuple[str, int]],
        *,
        idempotency_key: str | None = None,
        confirm: bool = False,
    ) -> dict[str, Any]:
        """Send several queued messages as one prompt: "send all now".

        ``items`` is ``(message id, revision)`` for the messages the caller saw, in
        the order it saw them. They must be the queue's leading pending messages, so
        this steps over nothing (`claim_batch`). The bodies are joined with
        `BATCH_SEPARATOR` and written and submitted once, so the target runs one turn
        over all of them; each message keeps its own row, and its own audit row
        naming the shared ``batch_id``.

        It is all or nothing. A refusal puts every message back as it was, except the
        one the refusal is about. Only a person sends a queue this way: the automatic
        path delivers one message a turn on purpose, and has no business here.
        """
        if not items:
            raise QueueError("invalid_batch", "name at least one message to send", status=400)
        target = ""
        batch = ""
        try:
            claim = await self.store.claim_batch(items, idempotency_key)
            if claim["status"] == "duplicate":
                return self._replayed(claim["delivery"])
            claimed: list[ClaimedMessage] = claim["claimed"]
            target = str(claimed[0].message["target_session_id"])
            batch = str(claim["batch_id"] or "")
            result = await self._deliver(
                claimed, batch_id=claim["batch_id"], confirm=confirm, initiator="user"
            )
        except QueueError as exc:
            log.info(
                "queue send-all refused target=%s batch=%s messages=%d code=%s: %s",
                target or "-",
                batch or "-",
                len(items),
                exc.code,
                exc,
            )
            raise
        log.info(
            "queue send-all delivered target=%s batch=%s messages=%d bytes=%d confirmed=%s"
            " submit_confirmed=%s",
            target,
            batch or "-",
            len(items),
            result["bytes"],
            result["confirmed"],
            result["submit_confirmed"],
        )
        return result

    @staticmethod
    def _replayed(recorded: Mapping[str, Any]) -> dict[str, Any]:
        """The answer to a repeated idempotency key: what the first attempt came to."""
        return {
            "status": "duplicate",
            "outcome": recorded["outcome"],
            "delivery_id": recorded["id"],
            "message_id": recorded["message_id"],
        }

    async def _deliver(
        self,
        claimed: Sequence[ClaimedMessage],
        *,
        batch_id: str | None,
        confirm: bool,
        initiator: str,
        idle_only: bool = False,
    ) -> dict[str, Any]:
        """Write claimed messages to their target as one prompt, and submit it once.

        The one implementation of delivery, whether one message or several: delivery
        constraints (schedule/expiry), target liveness, run identity, and delivery
        readiness are checked immediately before the PTY write. Blocked or unknown
        readiness requires ``confirm=True``, and even then the protected reasons
        (approval/Q&A, identity, ended target) are never overridable.
        """
        head = claimed[0]
        target_id = str(head.message["target_session_id"])

        async def settle(results: Sequence[DeliveryResult]) -> list[dict[str, Any]]:
            finals = await self.store.finalize_deliveries(results)
            for result in results:
                await self._emit_updated(result.message_id, target_id, result.message_state)
            return finals

        async def refuse(
            code: str,
            error: str,
            *,
            message_state: str | None = None,
            about: Collection[ClaimedMessage] | None = None,
            delivery_state: str | None = None,
            reasons: list[str] | None = None,
            stranded_reason: str | None = None,
            cancel_kind: str | None = None,
            protected: bool = False,
            **payload: Any,
        ) -> QueueError:
            """Close the attempt unwritten, and build the typed refusal to raise.

            ``message_state`` is where the messages the refusal is ``about`` end up
            (by default all of them). Every other message goes back exactly as it
            was, its own earlier refusal included: being sent beside a message that
            could not go says nothing about it.
            """
            moved = {item.id for item in (claimed if about is None else about)}
            results: list[DeliveryResult] = []
            for item in claimed:
                moves = message_state is not None and item.id in moved
                results.append(
                    DeliveryResult(
                        item.delivery_id,
                        item.id,
                        outcome="refused",
                        message_state=(
                            str(message_state) if moves else str(item.message["state"])
                        ),
                        delivery_state=delivery_state,
                        reasons=reasons,
                        error=error,
                        blocked_reasons=(
                            (reasons if message_state == "blocked" else None)
                            if moves
                            else item.message.get("blocked_reasons")
                        ),
                        stranded_reason=stranded_reason if moves else None,
                        cancel_kind=cancel_kind if moves else None,
                    )
                )
            await settle(results)
            return QueueError(
                code,
                error,
                reasons=reasons or [],
                protected=protected,
                state=message_state or str(head.message["state"]),
                **payload,
            )

        # Delivery constraints are properties of the item, checked here so the
        # manual and automatic paths cannot diverge (`ROADMAP.md` Phase 5).
        now = time.time()
        expired = [item for item in claimed if schedule_status(item.message, now) == "expired"]
        if expired:
            raise await refuse(
                "delivery_expired",
                "this message expired before it was sent",
                about=expired,
                message_state="cancelled",
                cancel_kind="expired",
                protected=True,
            )
        scheduled = [item for item in claimed if schedule_status(item.message, now) == "scheduled"]
        if scheduled and not confirm:
            # Not a block: the items keep their current state and their schedule.
            # Only a human "send now" (confirm) overrides the clock.
            raise await refuse(
                "delivery_not_due",
                "this message is scheduled for later; send now to override",
                not_before=max(
                    float(item.message["constraints"]["not_before"]) for item in scheduled
                ),
            )

        session = self.sessions.sessions.get(target_id)
        if session is None or session.record.state in {"exited", "crashed"}:
            raise await refuse(
                "target_ended",
                "the target session has ended; the message is stranded",
                message_state="stranded",
                stranded_reason="target session ended",
                protected=True,
            )
        record = session.record
        current = record.agent_run_id
        replaced = [
            item
            for item in claimed
            if current
            and item.message.get("target_agent_run_id")
            and item.message["target_agent_run_id"] != current
        ]
        if replaced:
            raise await refuse(
                "target_run_replaced",
                "the target agent run was replaced; the message is stranded",
                about=replaced,
                message_state="stranded",
                stranded_reason="target agent run was replaced",
                protected=True,
            )

        body = str(head.message["body"])
        if len(claimed) > 1:
            for item in claimed:
                command = leading_command(str(item.message["body"]))
                if command:
                    raise await refuse(
                        "command_in_batch",
                        f"{command} is a command and only runs as a message of its own;"
                        " send it separately",
                        command=command,
                        message_id=item.id,
                    )
            body = combined_body([str(item.message["body"]) for item in claimed])
            if len(body) > MAX_BODY_CHARS:
                raise await refuse(
                    "batch_too_large",
                    f"together these messages are over the {MAX_BODY_CHARS}-character limit;"
                    " send some of them separately",
                )

        for item in claimed:
            if current and not item.message.get("target_agent_run_id"):
                # Bind-on-first-run: an item staged against a still-starting
                # session belongs to the first run that session gets. Never re-bound.
                await self.store.bind_run(item.id, current)

        data = delivery_payload(body, record.backend)
        byte_count = len(data.encode("utf-8")) + len(SUBMIT_SEQUENCE)
        delivery_state = "unknown"
        reasons: list[str] = []
        confirmed = False
        interjected = False

        def announce(outcome: str, **facts: Any) -> None:
            """One `queue_delivery` event per message, since each one was delivered."""
            for item in claimed:
                self.events.emit_background(
                    "queue_delivery",
                    session_id=target_id,
                    message_id=item.id,
                    outcome=outcome,
                    delivery_state=delivery_state,
                    confirmed=confirmed,
                    interjected=interjected,
                    initiator=initiator,
                    bytes=byte_count,
                    batch_id=batch_id,
                    batch_size=len(claimed),
                    **facts,
                )

        async def failed(exc: BaseException) -> QueueError:
            await settle(
                [
                    DeliveryResult(
                        item.delivery_id,
                        item.id,
                        outcome="failed",
                        message_state="failed",
                        delivery_state=delivery_state,
                        reasons=reasons,
                        confirmed=confirmed,
                        interjected=interjected,
                        error=str(exc),
                        byte_count=byte_count,
                    )
                    for item in claimed
                ]
            )
            announce("failed")
            return QueueError("delivery_failed", f"delivery failed: {exc}", status=502)

        # Judge, then write with the judgement attached. The terminal core checks
        # the condition with nothing able to run in between (`WriteCondition`), and
        # a refusal means input reached the target after the verdict: judge again,
        # since that input is evidence the next verdict has to see.
        #
        # A readiness refusal is recorded on the head alone. It is a fact about the
        # target, and the head is the message whose turn it was; marking every message
        # behind it would disarm each of them over something none of them caused.
        refusals: list[str] = []
        for _attempt in range(DELIVERY_JUDGEMENT_ATTEMPTS):
            evaluation = self.readiness.evaluate(session)
            delivery_state = str(evaluation["delivery_state"])
            reasons = [str(reason) for reason in evaluation.get("reasons", [])]
            if idle_only and (
                record.state != "idle"
                or getattr(getattr(session, "composer", None), "pending", False)
                or getattr(record, "awaiting_reason", None)
            ):
                raise await refuse("delivery_not_safe", "idle wake deferred", reasons=reasons)
            blocking = protected_reasons(record, reasons)
            if blocking:
                raise await refuse(
                    "delivery_protected",
                    "delivery is blocked by a protection that cannot be overridden",
                    about=[head],
                    message_state=None if idle_only else "blocked",
                    delivery_state=delivery_state,
                    reasons=blocking,
                    protected=True,
                )
            confirmed = False
            interjected = False
            if delivery_state != "safe":
                # An item that asked to be delivered *now* is authorized by its own,
                # strictly narrower predicate rather than by an override: nothing
                # here passes `confirm`, and every protection above has already run.
                # `interject_state` is `safe` only for a turn both the lifecycle
                # evidence and the CLI's own screen agree is running, with no
                # composer content to land on top of. Several messages sent as one
                # need every one of them to have asked.
                wants_now = not idle_only and all(
                    delivery_mode(item.message) == DELIVERY_NOW for item in claimed
                )
                if wants_now and str(evaluation.get("interject_state")) == "safe":
                    interjected = True
                elif not confirm:
                    # An item that asked for `now` is refused with the reasons that
                    # actually stopped *it*. Reporting the ordinary readiness reasons
                    # would say "root_agent_working" — the one thing it was allowed
                    # to step over — and leave the real blocker unnamed.
                    refusal_reasons = reasons
                    if wants_now:
                        refusal_reasons = [
                            str(item) for item in evaluation.get("interject_reasons") or []
                        ] or reasons
                    raise await refuse(
                        "delivery_not_safe",
                        f"delivery readiness is {delivery_state}; confirm to send anyway",
                        about=[head],
                        message_state=None if idle_only else "blocked",
                        delivery_state=delivery_state,
                        reasons=refusal_reasons,
                    )
                else:
                    confirmed = True
            # A human override answers for what that human saw, so it carries no
            # condition; a verdict carries what it relied on.
            condition = None if confirmed else delivery_condition(evaluation)
            try:
                await self._write(session, data, condition=condition)
            except WriteRefused as refused:
                refusals.append(refused.reason)
                log.info(
                    "queue delivery %s to %s: input arrived after the readiness verdict"
                    " (%s); judging again",
                    head.id,
                    target_id,
                    refused.reason,
                )
                continue
            except Exception as exc:
                raise await failed(exc) from exc
            break
        else:
            raise await refuse(
                "delivery_not_safe",
                "input kept reaching the target between each readiness verdict and its"
                " write; confirm to send anyway",
                about=[head],
                message_state="blocked",
                delivery_state=delivery_state,
                reasons=list(dict.fromkeys(refusals)),
            )
        try:
            await asyncio.sleep(self._paste_settle(byte_count, session.record.backend))
            if session.record.state in {"exited", "crashed"}:
                raise RuntimeError(ui_message("prompt_queue.174e21c282"))
            # Before the submit: the CLI's report can come back inside it.
            self._await_arrival(session, [item.id for item in claimed], body)
            submitted = await self._submit(session, head.id, byte_count)
            if submitted is not True:
                # Unsubmitted, a person may edit it before sending it; merged into a
                # running turn, there is no telling which prompt the report is of.
                session.sent_prompt = None
            # Who asked, recorded at the only moment it is knowable. The CLI is
            # about to fire a submit hook indistinguishable from one a person
            # typed, and the transcript will record the prompt identically —
            # authorship exists here and nowhere downstream. The observer reads
            # this to decide whether the submit refreshes `last_human_prompt_at`.
            # A person's scheduled message is theirs but was written earlier, so
            # its delivery is not a person prompting now. One prompt made of several
            # messages is a person's if any of them is.
            session.queue_delivery_mark = (
                time.time(),
                any(
                    str(item.message["sender_kind"]) in HUMAN_SENDER_KINDS
                    and (item.message.get("origin") or {}).get("kind") != "schedule"
                    for item in claimed
                ),
            )
        except Exception as exc:
            raise await failed(exc) from exc
        if submitted is False:
            # The bytes landed and the composer holds them; what did not happen
            # is the submit. Recording a clean `sent` here is what let a relay
            # message sit in a CLI's paste placeholder for half an hour while
            # the queue reported success (observed live 2026-08-13, codex; again
            # on 2026-09-04, where the next two deliveries then pasted on top and
            # the CLI received three messages as one prompt).
            #
            # So the target is marked as holding an unsubmitted delivery. That
            # mark is what stops the pile-up: readiness blocks the next delivery
            # with a reason that names this message instead of the misleading
            # "the operator typed something", and it clears itself the moment a
            # turn opens or the composer is emptied.
            note_unsubmitted_delivery(session, head.id, byte_count, time.time())
            log.warning(
                "queue delivery %s wrote %d bytes to %s and pressed submit %d"
                " times without a turn opening: the composer still holds it,"
                " and further deliveries to this target are blocked until it is"
                " submitted or cleared",
                head.id,
                byte_count,
                target_id,
                len(self._submit_retry_delays) + 1,
            )
        finals = await settle(
            [
                DeliveryResult(
                    item.delivery_id,
                    item.id,
                    # The audit outcome stays `sent`: the write happened, and widening an
                    # enum other readers branch on would be a compatibility change for a
                    # fact that belongs beside it rather than inside it. Whether the CLI
                    # *took* it rides beside it, in its own column, where a reader that
                    # wants the difference can have it and one that does not is unchanged.
                    outcome="sent",
                    message_state="sent",
                    delivery_state=delivery_state,
                    reasons=reasons,
                    confirmed=confirmed,
                    interjected=interjected,
                    submitted=submitted,
                    byte_count=byte_count,
                )
                for item in claimed
            ]
        )
        if initiator == "user":
            # Attention resets the unattended-run budget, and restores a grant the
            # budget itself switched off (`credit_auto_attention`).
            if await self.store.credit_auto_attention(target_id, by="manual-send"):
                log.info(
                    "auto-delivery grant restored for %s: a human send is evidence"
                    " the conversation is attended",
                    target_id,
                )
        announce("sent", submit_confirmed=submitted)
        return {
            "status": "sent",
            "delivery_id": head.delivery_id,
            "batch_id": batch_id,
            "confirmed": confirmed,
            "interjected": interjected,
            "submit_confirmed": submitted,
            "delivery_state": delivery_state,
            "initiator": initiator,
            "bytes": byte_count,
            "messages": finals,
        }

    # -- read surfaces --------------------------------------------------------

    async def target_view(self, target_session_id: str) -> dict[str, Any]:
        view = await self.store.messages_for_target(target_session_id)
        session = self.sessions.sessions.get(target_session_id)
        view["target"] = {
            "session_id": target_session_id,
            "live": bool(session is not None and session.record.state not in {"exited", "crashed"}),
            "agent_run_id": session.record.agent_run_id if session else None,
            "label": session.record.name if session else None,
            "state": session.record.state if session else None,
            # Readiness rides the request the Queue tab already makes, so opening
            # it never shows a verdict it has to correct a moment later. The
            # watcher keeps it current afterwards, but it only follows sessions a
            # surface can be reading — and the one case it cannot see is exactly
            # this one: a mobile Queue tab, which replaces the terminal rather
            # than sitting beside it, opened on a target with nothing queued yet.
            "delivery_readiness": (
                delivery_summary(
                    session.record,
                    self.readiness.evaluate(
                        session,
                        record_metrics=False,
                        snapshot_pty_cache_seconds=DISPLAY_SCREEN_MAX_AGE_SECONDS,
                    ),
                    observed_at=time.time(),
                )
                if session is not None
                else None
            ),
        }
        return view

    async def summary(self) -> list[dict[str, Any]]:
        rows = await self.store.summary()
        for row in rows:
            session = self.sessions.sessions.get(str(row["target_session_id"]))
            row["live"] = bool(
                session is not None and session.record.state not in {"exited", "crashed"}
            )
            if session is not None:
                row["label"] = session.record.name
        return rows

    async def export_target(
        self, target_session_id: str, *, redact_secrets: bool
    ) -> dict[str, Any]:
        """Exportable snapshot of one queue; secrets excluded by user choice."""
        from .clipboard_store import looks_like_secret

        view = await self.store.messages_for_target(target_session_id)
        messages = []
        for item in view["messages"]:
            body = str(item["body"])
            if redact_secrets and looks_like_secret(body):
                item = {**item, "body": "[redacted: credential-shaped content]", "redacted": True}
            messages.append(item)
        return {"target_session_id": target_session_id, "messages": messages}


def normalize_constraints(constraints: Any) -> dict[str, Any] | None:
    """Validate and bound a message's delivery constraints.

    ``not_before`` and ``expires_at`` are absolute epoch seconds — the daemon's
    clock, not the browser's, is authoritative, and a horizon bound keeps a
    typo from parking an item in the queue for a decade. ``delay_seconds`` is
    accepted as a convenience and resolved to ``not_before`` here so exactly
    one representation is ever persisted.

    ``delivery`` is ``when_idle`` (the default, and the only behaviour before
    this existed) or ``now``. It is a property of the *item*, checked in
    ``send_next`` for the same reason the schedule is: the manual and automatic
    paths must not be able to disagree about what an item asked for.
    """
    if not constraints:
        return None
    if not isinstance(constraints, dict):
        raise QueueError("invalid_constraints", "constraints must be an object", status=400)
    result: dict[str, Any] = {}
    now = time.time()
    delay = constraints.get("delay_seconds")
    not_before = constraints.get("not_before")
    if not_before is None and isinstance(delay, int | float):
        not_before = now + float(delay)
    for key, value in (("not_before", not_before), ("expires_at", constraints.get("expires_at"))):
        if value is None:
            continue
        if not isinstance(value, int | float):
            raise QueueError("invalid_constraints", f"{key} must be epoch seconds", status=400)
        moment = float(value)
        if moment > now + MAX_SCHEDULE_HORIZON_SECONDS:
            raise QueueError(
                "invalid_constraints",
                f"{key} is further out than the {MAX_SCHEDULE_HORIZON_SECONDS // 86400}-day"
                " scheduling horizon",
                status=400,
            )
        result[key] = moment
    if (
        "not_before" in result
        and "expires_at" in result
        and result["expires_at"] <= result["not_before"]
    ):
        raise QueueError("invalid_constraints", "expires_at must be after not_before", status=400)
    delivery = constraints.get("delivery")
    if delivery is not None:
        if delivery not in DELIVERY_MODES:
            raise QueueError(
                "invalid_constraints",
                f"delivery must be one of {', '.join(DELIVERY_MODES)}",
                status=400,
            )
        if delivery != DELIVERY_WHEN_IDLE:
            # The default is not persisted: an item without the key means
            # exactly what every item meant before the mode existed.
            result["delivery"] = str(delivery)
    return result or None


def schedule_status(message: dict[str, Any], now: float) -> str:
    """``due`` | ``scheduled`` | ``expired`` for one message, from its constraints."""
    constraints = message.get("constraints") or {}
    expires_at = constraints.get("expires_at")
    if isinstance(expires_at, int | float) and now >= float(expires_at):
        return "expired"
    not_before = constraints.get("not_before")
    if isinstance(not_before, int | float) and now < float(not_before):
        return "scheduled"
    return "due"


def delivery_payload(message: str, backend: object) -> str:
    """The bytes that put one queued body into ``backend``'s composer.

    Leading newlines are dropped rather than lifted into key presses, which is
    the one place the two differ from an ordinary insert. Delivery has already
    passed the readiness gate, so the composer is empty by contract and a leading
    blank line is noise ahead of a body that is about to be submitted — while a
    rail or library insert lands on top of whatever a person was mid-way through
    typing, where the same newline is the separator they asked for.

    Dropping them is also the defence that does not depend on a measurement: it
    is safe on a harness nobody has characterised, and on Codex it is what stops
    a body beginning with a newline from submitting the operator's own draft as
    its own turn to the model.
    """
    newline_keys, lift = composer_insertion_rules(backend)
    return composer_insertion(
        message.lstrip("\r\n"),
        newline_keys=newline_keys,
        lift_leading_newline=lift,
    )


def stage_seed_argv(cwd: str, text: str) -> str:
    """Turn a new-session seed body into a safe argv prompt.

    Bodies over the argv bound are written into the workspace
    (``.swe-mux/seeds/``, gitignored) and seeded with a short reader prompt —
    staged *inside* the project so both agent CLIs can read it without leaving
    their workspace. Old seed files are pruned opportunistically.
    """
    prompt = text if not text.startswith("-") else f" {text}"
    if len(text) <= ARGV_SEED_MAX_CHARS:
        return prompt
    seed_dir = Path(cwd) / ".swe-mux" / SEED_DIR_NAME
    seed_dir.mkdir(parents=True, exist_ok=True)
    ignore = seed_dir / ".gitignore"
    if not ignore.exists():
        ignore.write_text("*\n", encoding="utf-8")
    cutoff = time.time() - SEED_RETENTION_SECONDS
    for stale in seed_dir.glob("seed-*.md"):
        try:
            if stale.stat().st_mtime < cutoff:
                stale.unlink()
        except OSError:
            continue
    name = f"seed-{int(time.time())}-{uuid.uuid4().hex[:8]}.md"
    path = seed_dir / name
    path.write_text(text, encoding="utf-8")
    relative = path.relative_to(Path(cwd))
    return (
        f"Read the file {relative.as_posix()} and follow its contents as your"
        " instructions, exactly as if I had typed them here."
    )
