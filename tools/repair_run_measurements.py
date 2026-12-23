"""Fill in the model and usage of ended runs whose live observer never recorded them.

A run's history row takes its model and usage from the live session, which read
them off the transcript as it went. Two defects fixed on 2026-12-19 stopped that
reading for whole runs while the transcript named the model on every reply
(`.docs/design/features/delivery-readiness.md`, "Measurement confidence"):
Claude Code's unrecognized bookkeeping records degraded the parser, and a Codex
`turn_context` read during the provisional follow was never applied. The daemon
repairs a run whose pane is still open when it next adopts it; this tool is for the
rows whose session has already gone, which nothing in the daemon reads again.

It measures each row from its own transcript with
`observation.harvest_transcript_measurements` - the live readers' own measurement
half, so the figures mean exactly what a live session's do - and writes only the
measurement columns, and only on a row that still has no model.

    uv run python tools/repair_run_measurements.py --since 2026-12-18
    uv run python tools/repair_run_measurements.py --since 2026-12-18 --apply
    uv run python tools/repair_run_measurements.py --id <run id> --id <run id> --apply

A dry run (the default) writes nothing. `--apply` writes beside a live daemon: each
row is one short `UPDATE` under SQLite's own locking, and no live session owns an
ended row, so there is no second writer to race.
"""

from __future__ import annotations

import argparse
import logging
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from swe_mux.config import default_data_dir
from swe_mux.harness import require_backend
from swe_mux.models import SessionRecord
from swe_mux.observation import harvest_transcript_measurements

log = logging.getLogger("repair_run_measurements")

DESCRIPTION = "Fill in the model and usage of ended runs whose observer never recorded them."

#: history column <- harvested record field.
COLUMNS = (
    ("tokens_in", "tokens_in"),
    ("tokens_out", "tokens_out"),
    ("tokens_cache_read", "tokens_cache_read"),
    ("tokens_cache_write", "tokens_cache_write"),
    ("context_window", "context_window"),
    ("final_context_pct", "context_pct"),
    ("peak_context_pct", "context_peak_pct"),
    ("model", "model"),
    ("measurement_source", "measurement_source"),
)


def candidate_rows(
    db: sqlite3.Connection, *, since: float | None, ids: list[str]
) -> list[sqlite3.Row]:
    clauses = [
        "external = 0",
        "backend IN ('claude', 'codex')",
        "(model IS NULL OR model = '')",
        "exited_at IS NOT NULL",
        "transcript_path IS NOT NULL AND transcript_path != ''",
    ]
    params: list[Any] = []
    if ids:
        clauses.append(f"id IN ({','.join('?' for _ in ids)})")
        params.extend(ids)
    if since is not None:
        clauses.append("spawned_at >= ?")
        params.append(since)
    query = (
        "SELECT id, backend, name, transcript_path, tokens_in, tokens_out, measurement_source "
        f"FROM history WHERE {' AND '.join(clauses)} ORDER BY spawned_at"
    )
    return list(db.execute(query, params))


def measure(row: sqlite3.Row) -> dict[str, Any] | None:
    record = SessionRecord(
        str(row["id"]),
        str(row["name"] or ""),
        "",
        require_backend(str(row["backend"])),
        "",
        "",
        "",
        [],
    )
    return harvest_transcript_measurements(record, Path(str(row["transcript_path"])))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument("--since", help="only runs spawned on or after this date (YYYY-MM-DD)")
    parser.add_argument("--id", dest="ids", action="append", default=[], help="one run id")
    parser.add_argument("--apply", action="store_true", help="write the repairs")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stderr,
    )
    if not args.since and not args.ids:
        parser.error("name the rows: --since, --id, or both")
    since = datetime.strptime(args.since, "%Y-%m-%d").timestamp() if args.since else None
    data_dir = args.data_dir or default_data_dir()
    database = data_dir / "mux.db"
    # A dry run cannot write by construction, not merely by intent.
    db = (
        sqlite3.connect(database, timeout=30)
        if args.apply
        else sqlite3.connect(f"file:{database.as_posix()}?mode=ro", uri=True, timeout=30)
    )
    db.row_factory = sqlite3.Row
    started = time.monotonic()
    repaired = unmeasurable = unreadable = 0
    try:
        rows = candidate_rows(db, since=since, ids=args.ids)
        mode = "apply" if args.apply else "dry-run"
        log.info("candidates=%d data_dir=%s mode=%s", len(rows), data_dir, mode)
        for row in rows:
            try:
                figures = measure(row)
            except OSError as exc:
                unreadable += 1
                log.info(
                    "run=%s backend=%s outcome=unreadable error=%s", row["id"], row["backend"], exc
                )
                continue
            if figures is None:
                unmeasurable += 1
                log.info("run=%s backend=%s outcome=no_measurement", row["id"], row["backend"])
                continue
            repaired += 1
            log.info(
                "run=%s backend=%s outcome=%s model=%s tokens_in=%s->%s tokens_out=%s->%s",
                row["id"],
                row["backend"],
                "repaired" if args.apply else "would_repair",
                figures["model"],
                row["tokens_in"],
                figures["tokens_in"],
                row["tokens_out"],
                figures["tokens_out"],
            )
            if args.apply:
                assignments = ",".join(f"{column}=?" for column, _ in COLUMNS)
                db.execute(
                    f"UPDATE history SET {assignments} "
                    "WHERE id=? AND (model IS NULL OR model = '')",
                    [figures[field] for _, field in COLUMNS] + [row["id"]],
                )
                db.commit()
    finally:
        db.close()
    log.info(
        "done repaired=%d no_measurement=%d unreadable=%d applied=%s seconds=%.1f",
        repaired,
        unmeasurable,
        unreadable,
        args.apply,
        time.monotonic() - started,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
