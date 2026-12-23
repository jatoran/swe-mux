# Backend: processes, Previews, clipboard, and devices

Index: `../packages.md`.
Design: `../../../design/features/processes-and-previews.md`, `../../../design/features/ghost-windows.md`, `../../../design/features/device-presence.md`, `../../../design/features/notifications.md`, `../../../design/features/operational-telemetry.md`.

Each entry lists what the module owns, then **Not:** what it deliberately does not.

Periodic psutil work in this area is the daemon's largest measured cost centre; the sampling rules and the measurements behind them are in `runtime-rules.md`.

## `processes.py`

- Normalized whole-system CPU sampling.
- Creation-causal descendant inspection and actions, and versioned parent-walk, Job and inherited-identity provenance (`_collect_inherited` reads `MUX_SESSION_ID` from an unclaimed loopback listener, once per process life and at most `MAX_INHERITED_READS_PER_PASS` per pass).
- Infrastructure reservation and ownership-conflict quarantine.
- Project-wide loopback registration, discovery, listener attribution, and route maps.
- Static document registration (`register_static`) and its derived route id (`static_preview_id`).
- The reduced fleet projection for the browser watch, built in one pass over the owned processes: `snapshot_all` indexes `session_id -> processes` once and serializes each process once, rather than re-scanning every owned process per session.
- The `background_tasks` fast-clear, since a descendant older than the annotation cannot be its task.
- Changed-only evidence persistence: `OwnedProcess.observation()` is the stored row, `observation_fingerprint()` decides whether it changed, and `ProcessInspector._persist_observations` builds the rows in a worker thread under `_sample_lock`. `OwnedProcess.snapshot()` copies one level deep instead of calling `dataclasses.asdict`, which was the loop's largest cost on a long-running daemon.
- Reserved Preview destinations: `PreviewRegistry(reserved_ports=...)`, `ProcessInspector.infrastructure_loopback_ports()`, and `PreviewDestinationReserved`.
- `attach_worker` hands passes, actions, port-conflict probes and unique-memory reads to the worker.
  `_load_worker` sends live records in acknowledged chunks, `_apply_delta` updates the mirror on the loop, and `_defer_sample` keeps the last readings through outages.
  The daemon owns exit retention and only samples locally with worker mode off.
  The wire is defined here: `SESSION_FACT_FIELDS`, `owned_to_wire`/`owned_from_wire`, `owned_key`, `listen_index_to_wire`.
- Importable by the worker without the daemon: the session model, the event bus and aiohttp are imported only for type checking or where a daemon-only method uses them, which a worker that imports `session` would otherwise pay seventy modules for.

**Not:** proxy transport, authoritative ownership from PID alone, or deciding a process *is* a background task - it may only refute.

## `process_service.py`

The worker process's `processes` service: a `ProcessInspector` fed the daemon's session facts through `SampledSessions`, a `DeltaEncoder` that sends what the daemon's mirror lacks (whole records for new processes, changed fields for known ones, keys for removed ones), and `load`, `sample`, `act`, `port_conflict` and `unique_memory`, serialised by one lock because the pass runs in a thread.
A worker refuses to sample until the entire load arrives in order.
After encoding an exit, `_pass` drops the row from both the sampler and the encoder baseline so no removal reaches the daemon on the next pass.

**Not:** a second sampling implementation - every pass is `ProcessInspector._collect_all` - nor anything that writes `mux.db`, emits events or touches a PTY.

## `process_fingerprint.py`

`process_identity` and `command_hash`, the two hashes a tracked process is identified by, standard library only so the worker can compute them without importing `operational_telemetry`.
`operational_telemetry` re-exports both.

**Not:** any other identity rule.

Preview rules it enforces:

- Preview registration identity is the Project endpoint, not the clicked terminal.
- Listener ownership is resolved across live sessions before attachment.
- Automatic discovery creates route-only identities for cross-service traffic.
- A bounded HTML probe or an explicit registration promotes an identity into the listed Preview inventory.
- Negative probes are cached by listener process identity and backed off, so a UI refresh does not create a request loop against tool listeners.
- The iframe sandbox is never weakened, and a browser never dials raw loopback for cross-service traffic.
- swe-mux's own listeners are never a destination: refused at registration (409 `preview_destination_reserved`, except a `/preview/{id}/` link naming an existing registration), skipped by detection, absent from the route map, and dropped from the mirror at restore.
- `kind` distinguishes a `loopback` registration from a `static` one, and every rule that differs between them is gated on that field rather than on an empty session id. A static registration is unowned, never pruned (it has no listener whose absence could mean anything), and absent from the cross-service route map (its `file://` url names bytes, not a service).

## `ghost_windows.py`

Windows-only detection and off-screen parking of headless-browser windows that DWM composites while Win32 reports them hidden, plus the conjunctive sweep predicate and its memoized command-line verdicts.
The daemon's loop sweeps through the worker process's `GhostWindowService` while it is ready and in-process otherwise, and keeps the counts either way.

**Not:** closing or terminating any browser, session state, non-Windows behavior, or which browser stack an agent chooses.

## `preview_capture.py`

The optional headless preview screenshot (Playwright), typed-unavailable.

`capture_capability()` is the single owner of *which* of the three states this install is in - `ready`, `extra_missing` (no Playwright package), `browser_missing` (Playwright present, no Chromium binary under any browsers root) - each with the command for that half and nothing else.
Both readings are local: an import and a filesystem scan of `PLAYWRIGHT_BROWSERS_PATH` / the per-host `ms-playwright` cache / Playwright's in-package `.local-browsers`.
The scan can be wrong in one direction (a browsers root this host uses that it does not know about), so `capture_loopback` promotes Playwright's own launch error into the same `browser_missing` state rather than letting it surface as an unactionable failure.

Nothing here downloads a browser, and that is the rule rather than an omission: `playwright install chromium` is a large network fetch, and a daemon that runs it because someone pressed Capture is exactly the silent first-use cost this reporting exists to remove.

**Not:** proxy transport, PTY writes, or installing either half of its own backend.

## `preview_store.py`

The approved-preview mirror at `<data_dir>/previews.json`: load-at-startup, a whole-file rewrite on change, and dropping stored rows that cannot route.
Only *approved* and *static* registrations are mirrored, because detected ones are rediscovered from the live listener set under the same derived id and mirroring them could only go stale.
"Cannot route" is kind-dependent: a loopback row needs a host and a usable port, a static row needs a served directory and an entry, and neither carries the other's fields.

**Not:** being authoritative at runtime (`PreviewRegistry.items` is), minting ids (`processes.preview_id` does), or ever failing loudly enough to stop the daemon starting.

## `preview_pages.py`

The pages named for each loopback server, keyed by (Project, port): pages an agent's reply announced and links the user opened, newest first (`PreviewPages`, mirrored to `<data_dir>/preview_pages.json`, at most 8 per server, forgotten after 7 days or when no registration serves the port).
`extract_loopback_pages` reads loopback URLs with an explicit port out of an assistant message, trims prose and markdown punctuation, keeps the query and fragment (`loopback_entry`, which lives here so the observer can import it without the registry), and refuses any page the pane would refuse (`valid_page`).
The transcript observer calls `announced_pages` on each live assistant record and emits a transient event to `PreviewPagesService`, which records it on the registry (`PreviewRegistry.note_announced`) and emits `preview_pages_changed`.
Stdlib only beyond `background_tasks`, because `observation.py` imports it.

**Not:** deciding where an open pane is (only `entry`, a link the user opened, moves one), listing a Preview (the scan's probe does, now also against the newest named page), or reading terminal output.

## `preview_transport.py`

Serving a registered Preview through the daemon at `/preview/{preview_id}/…`: the injected runtime bridge, HTML/CSS/JavaScript URL rewriting, the static-preview content-type table and its sandbox CSP, upstream target resolution, the forwarded and hop-by-hop header sets, the concurrency slots, the WebSocket relay, and the HTTP proxy itself.
Also the live-reload revision check (`preview_revision`): one fingerprint over the upstream's current bytes for a page and its assets, fetched straight from the registered origin rather than through the rewriting half, and `preview_relative_path`, which refuses any page path a previewed document reports that is not a plain path.

The runtime bridge's source is the asset `src/swe_mux/assets/preview/runtime_bridge.js`, loaded once (`_bridge_template`, which checks each placeholder occurs exactly once) and filled with script-safe JSON (`_script_json` escapes `<`, `>` and `&`) in a single regex pass, so a substituted value can never be read as another placeholder.
Edit the bridge there, not in Python; `frontend/test/renderer/preview-bridge.spec.ts` executes the file in Chromium.

The proxy streams its own `StreamResponse`, so it stamps `apply_security_headers` before `prepare()`: the security middleware stamps after a handler returns, which is too late once bytes are on the wire.
It never copies `Content-Length` from an upstream response it decompressed, because aiohttp would then truncate the outbound body to the compressed length - a silent fail-open.

The JavaScript rewriting is parsed, not matched (S12.5, closing audit F21).
A module specifier is found by *being* one - a `string` reached through `import_statement.source`, `export_statement.source`, or a dynamic `import()`'s argument, in the tree-sitter javascript grammar the code graph already depends on - so the identical characters inside an ordinary string, a comment, or a template literal are not reachable and are not rewritten.
Two consequences beyond the fix: a protocol-relative `//cdn…/lib.js` now stays on its own origin instead of becoming a path on the mux one, and a body that does not parse as JavaScript falls back to the old lexical regex, which is deliberate - an over-broad rewrite beats a Preview whose every module 404s.
The parser and query are built once and reused, and their import is deferred so the module still imports where the grammars are absent.

**Not:** the registry that answers *which* Preview this is (`processes.py`), the durable mirror (`preview_store.py`), screenshots (`preview_capture.py`), or route registration (`routes/processes.py`).

## `clipboard_store.py`

The in-memory clipboard-history ring - dedupe by content hash, pins, count and time bounds, secret-shape refusal - plus its opt-in SQLite mirror.

**Not:** reading or polling the OS clipboard, or deciding where inserted text goes.

## `device_presence.py`

Which device class the human is at: per-`/events`-connection visible and focused state plus interaction age, aggregated to active device classes plus the *leading* one (most recently touched, which breaks the routine both-active tie), and the "did anyone touch another device since this alert" question a deferred push turns on.

It has two consumers for the same reason: notification routing and terminal-input arbitration both have to answer "is the user somewhere else", and neither can from its own per-subscription or per-session state.
It fails open on every staleness path.

**Not:** push subscriptions, delivery, settings, or terminal ownership.

## `push.py`

VAPID identity, subscriptions, per-endpoint focus presence, event-to-notification classification including the running-work and startup suppressions, stable route verdict and reason codes, decision-ledger emission, and both hold lifecycles - the `waiting` settle and the other-device deferral.

It also enforces the push scope: `push_scope_decision` is the pure rule (a session's choice, else its Project's, else the scope default), applied once per alert before any subscription is consulted and again when a deferral fires.
`session_project_resolver` supplies the session's Project by duck typing, so the session machinery is not imported here.
The sender keeps the stored choices pointing at what exists: it moves a session's choice onto the id that replaced it in place (Restart, Resume), prunes a removed session's or Project's choice, and republishes `settings_changed` after either.
`push_reach` is the readable form of the gates behind the scope, served by `GET /api/push/reach`.

**Not:** durable decision storage (`operational_telemetry.py`), which device is active (`device_presence.py`), notification preferences or the push scope's stored shape (`settings_store.py`), or what counts as running work - `session.RUNNING_ACTIVITY_KINDS` owns that set; this module restates it and a test pins them equal.

## `operational_telemetry.py`

Legacy durable process, quota, reset, compaction, and tool observations in `mux.db`.
It remains readable while canonical activity migration runs.

**Not:** the canonical cross-session activity ledger or long-term detailed analytics.

## `quota_usage.py`

`quota_usage_intervals`: per quota interval, the swe-mux usage billed to the account and each
window's rise split into `swe_mux`, `outside`, `elsewhere`, and `uncertain`.
`QUOTA_WINDOWS` is the one list of attributed windows, and every column list, public shape and
query is derived from it; `WINDOW_MODEL` marks the ones only some models spend, which
`Evidence.usage(model=...)` narrows the evidence for and `units_column` calibrates separately.
Adding a window is an entry in those two, its `WINDOW_SECONDS` and `RATE_MIN_RISE`, and its
columns in `SCHEMA` and `ADDED_COLUMNS` (the store adds them to an existing table on open).
A version bump that only adds columns leaves `QUOTA_USAGE_SETTLED_VERSION` behind it.
`_write_usage_intervals` then fills the new columns of a settled row from its stored billing and never recomputes it, because the event log that held its account switches is capped and has moved on.
Rows too old for the added window to reach (`SCOPED_BACKFILL_SECONDS`) are skipped.
Pure rules (`window_rise`, `billed_spans`, `Evidence`, `split_rise`, `calibrated_rate`,
`window_shares`) plus `QuotaUsageMixin`, mixed into `OperationalTelemetryStore`, which owns the
background loop, the startup catch-up, the series/snapshot reads, and each account reading's
current-window split (`_window_sources`, read by `latest_quota_by_account`).
Its ledger side is two methods on `LedgerQueryMixin`, reached through
`CanonicalTelemetryService`; it never opens a ledger file itself.
The ledger is in the worker process by default, so a read can raise
`errors.TelemetryUnavailable` while that worker restarts: catch-up and per-sample attribution
both wait and ask again (`QUOTA_USAGE_RETRY_SECONDS`) rather than letting the refusal skip an
interval, and both catch it inside their `background.iteration` blocks, which would otherwise
absorb it as a fault.

**Not:** quota polling (`provider_accounts.py`), which account a provider bills
(`provider_accounts.switch_reaches_live` owns that), or any read of transcripts.

## `telemetry_schema.py`

The catalog and segment schemas, the versioned additive migrations that bring an older file to
them, per-file structural signatures, and the pure helpers the reducer shares (canonical JSON,
digests, UTC period and day keys, source precedence ranks, tool classification).

**Not:** any write of evidence, or any decision about what a file's rows mean.

## `telemetry_ledger.py`

The synchronous write path of the canonical ledger under `<data_dir>/telemetry/`: entity
identity, field-level source precedence, evidence quality, approval-wait pairing, declared
against first-evidence run starts, evidence links, the per-run repeat counts every tool-call
write keeps current, closed-day and closed-hour rollup rebuilds (tool, workload, and quality
per bucket; skill, verification, and compaction per day, read outside the write lock and written
inside it), segment sealing judged by each segment's last-write stamp, the refusal and count
of observations whose time it cannot place, and storage and schema status.
Reduces content-free evidence into run, turn, tool-call, model-request, compaction,
skill-invocation, verification, and provider-metric entities, one home segment per entity
across months.
`LegacyImportMixin`, `NativeReconcileMixin`, and `LedgerQueryMixin` are mixed in here so one
class is the ledger.

**Not:** provider transcript content, the browser presentation, causal performance claims,
deletion of legacy telemetry, or anything async.

## `telemetry_imports.py`

Resumable, non-destructive importers for the legacy `tool_events`, `history`, status-timeline
turn, `context_compactions`, and Tier 0 test-outcome streams in `mux.db`, each past a durable
cursor and each re-read periodically after it first catches up.
An unrecoverable legacy field is recorded as unknown, never estimated: a legacy run's start
is its history row's `spawned_at` and is marked `declared`, and a legacy call with no duration
keeps `duration_ms` NULL.

**Not:** parsing a native transcript itself; that is `telemetry_reconcile.py`.

## `telemetry_reconcile.py`

Direct reconciliation of every transcript harness's native store (Claude, Codex, OMP, Pi,
OpenCode) into the canonical reducer, without the legacy `tool_events` hop: the same dialect
scanner the legacy store uses (`operational_telemetry.scan_native_telemetry_since`) reads a
transcript past the run's cursor, or a store-backed conversation past its watermark, and its
records become `reconciled_transcript` evidence.
Each pass is recorded in `native_reconciliations` with the watermark, the cursor, the parser
revision, and what it found, which is what makes "unchanged since last time" two small samples
rather than a re-parse and what `tools/telemetry_audit_window.py` compares the ledger against
call by call.
Evidence sequence numbers derive from a record's absolute line, and a result whose call an
earlier pass read is named from the ledger's call row, so incremental reads yield exactly the
evidence of one whole read.

## `telemetry_cursor.py`

Incremental reads of append-only JSONL transcripts for both reconcilers: a `ScanCursor` (byte
offset past the last complete line, that line's absolute number, SHA-256 samples of the head
and of the bytes before the offset), the read that verifies it and decodes only the
newline-terminated lines appended since, and the restart from byte zero when a file shrank or
its samples no longer match.
A first read of a file above 32 MiB decodes its tail and counts the lines before it, so line
numbers are absolute on every read.

**Not:** file timestamps, which Windows does not move while a CLI holds the file open; or any
dialect knowledge, which stays in `operational_telemetry.reduce_native_records`.

**Not:** a writer of any native store (a test proves every store is byte-identical after a
pass), or a source that outranks live native OTel or transcript evidence.

## `telemetry_queries.py`

Exact aggregates over the whole requested window (closed days from day rollups, closed hours of
partial days from hour rollups, everything else from entities, consecutive raw stretches merged
into one query per month), exact-match filters including evidence quality (written as
`+column=?` in raw SQL so a dimension filter stays on the time index), cursor-bounded detail
and export pages for every entity kind with a tool page's count summed from rollups, the
tool-call, run, and turn audits, skill,
verification, and provider-metric summaries with the per-run `codex.tool.call` agreement,
deterministic inefficiency candidates with stable finding keys and operator reviews, cohort
comparison, the adaptive-change gate, the shadow comparison against legacy `tool_events`, and
the quality readout by backend and by harness version.

**Not:** any total derived from a displayed page.

## `telemetry_service.py`

The daemon adapter, wherever the ledgers run.
`TelemetryLedgers` is the three ledgers over one root, each on its own thread - live
ingestion, maintenance, and queries - sharing one `LedgerShared` write lock; it runs in the
daemon with the worker process off and in the worker (`telemetry_worker.py`) with it on.
`CanonicalTelemetryService` keeps batched EventBus ingestion, the legacy catch-up loop, the
five-minute native reconciliation loop, the rollup (days, then hours) and sealing worker,
storage status refreshed every ten minutes or after a seal, schema-drift logging, and the
health block `GET /api/diagnostics/background` reports (seal and invalidation counts, the last
seal's duration, refused observations, the last reconciliation's elapsed time, and in worker
mode the buffer and the worker opens), and reaches the ledgers through `WorkerLedgers` by
method name when they are in the worker.
In worker mode it never opens a ledger file: a worker that is away means a bounded buffer for
ingestion and `errors.TelemetryUnavailable` (503) for a query.
The wire (`encode_batch`, `decode_batch`, `encode_call`, `decode_call`, `adapt_result`) lives
here, beside the one place both ends import.

**Not:** the reducer's rules; it only schedules them.

## `telemetry_worker.py`

The worker process's `telemetry` service: opens `TelemetryLedgers` at the root the daemon
names (once per worker, refusing every other call until then), records batches, runs the
whitelisted maintenance and query methods (`MAINTENANCE_METHODS`, `QUERY_METHODS`) and returns
a query's `ValueError` as a refusal the daemon raises again, and parses, reduces and records a
raw OTLP body in one call.
It writes the telemetry root and nothing else; `mux.db` is only ever read here, by the legacy
importers.

**Not:** scheduling - when to record, rebuild, seal or reconcile is still the daemon's.

## `telemetry_otlp.py`

Reduction of provider OTLP/JSON log and metric batches to canonical events, the exporter
environment and arguments a new session is launched with (a metrics exporter only for a harness
whose descriptor declares `exports_metrics`), the allow-listed metric names and attributes kept
as provider metrics, the per-harness capability table drawn from each descriptor's `provides`,
and the per-batch signature of event names seen, measured against Claude Code 2.1.259 and Codex
CLI 0.153.0 and re-measured by the seven live scenarios in `tests/test_live_otlp.py`.

**Not:** storage of any content or identity attribute; both classes are hashed or dropped
before the batch is released.
