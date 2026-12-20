"""Open session watches, mirrored to disk so a daemon restart does not lose them.

Watches are armed by agents and resolved by the daemon's sweep
(`session_watch.SessionWatchService`), and a restart is routine here: every
reload and redeploy replaces the daemon under live sessions. The service used to
flush open watches as notices on its way out, but a session-preserving restart
terminates the old daemon once it stops answering health, which is before its
drain reaches that flush - so every planned restart dropped every watch, silently
(measured 2026-12-20: three restarts in seventeen minutes, a watch armed before the
first never heard of again). A mirror rewritten when a watch changes does not
depend on the drain at all.

A JSON file rather than a table in the shared database, for the reasons
`preview_store.py` gives: the set is small (bounded per watcher), carries no
history worth querying, and is not authoritative - `SessionWatchService._watches`
is. A corrupt or unreadable file costs the open watches and never the daemon's
ability to start.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

SESSION_WATCH_STORE_SCHEMA_VERSION = 1
#: A guard against an unbounded file, not a product limit: watches are already
#: bounded per watcher session, so a count anywhere near this means a loop.
MAX_STORED_WATCHES = 512
#: Recently closed spawn batches kept so a late join cannot reopen one. The
#: service's own deque holds the same number.
MAX_STORED_CLOSED_BATCHES = 256


class SessionWatchStore:
    """The open-watch mirror. Read once at startup, rewritten when watches change."""

    def __init__(self, data_dir: Path) -> None:
        self.path = data_dir / "session_watches.json"

    def load(self) -> dict[str, Any]:
        """``{"watches": [...], "closed_batches": [...]}``, empty for anything unreadable.

        Never raises. The records are returned as stored; the service validates
        each one, because it is the only place that knows what a watch needs.
        """
        empty: dict[str, Any] = {"watches": [], "closed_batches": []}
        try:
            parsed = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return empty
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            log.warning("session watch store unreadable (%s); starting with none", exc)
            return empty
        if not isinstance(parsed, dict):
            return empty
        watches = parsed.get("watches")
        batches = parsed.get("closed_batches")
        return {
            "watches": [item for item in watches if isinstance(item, dict)][:MAX_STORED_WATCHES]
            if isinstance(watches, list)
            else [],
            "closed_batches": [item for item in batches if isinstance(item, list)][
                -MAX_STORED_CLOSED_BATCHES:
            ]
            if isinstance(batches, list)
            else [],
        }

    def save(self, watches: list[dict[str, Any]], closed_batches: list[list[str]]) -> bool:
        """Rewrite the mirror atomically. Returns whether it was written.

        Best-effort: a failure is logged and reported to the caller, which retries
        on its next change and, at shutdown, falls back to notifying watchers.
        """
        payload = {
            "schema_version": SESSION_WATCH_STORE_SCHEMA_VERSION,
            "watches": watches[:MAX_STORED_WATCHES],
            "closed_batches": closed_batches[-MAX_STORED_CLOSED_BATCHES:],
        }
        temporary = self.path.with_suffix(".json.tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
            os.replace(temporary, self.path)
        except OSError as exc:
            log.warning("could not persist open session watches (%s)", exc)
            return False
        return True
