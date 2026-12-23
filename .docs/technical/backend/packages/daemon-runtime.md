# Backend: the daemon process, packaging, and the desktop shell

Index: `../packages.md`.
Design: `../../../design/architecture.md`, `../../../design/features/desktop-shell.md`, `../../../design/features/remote-access.md`.

Each entry lists what the module owns, then **Not:** what it deliberately does not.

## Startup and supervision

### `__main__.py`

Daemon argument and config resolution, and the reusable aiohttp site lifecycle.
The listeners bind as soon as `AppRunner.setup()` returns, which is now immediately — the runtime is built behind them (`server.runtime_context`).
Mobile-voice Serve setup waits for `wait_runtime_ready` before running, because Serve reclamation asks whether a swe-mux daemon answers health on the port behind an existing route, and this daemon would answer "no" about itself for the whole of its own startup.
It also carries the two install-facing surfaces, both reading `install_location.py`.
`--where` is answered before the config is loaded, because a config that does not load is one of the states someone runs it in.
The first-run `PATH` hint prints once per start, only when the commands this install shipped are unreachable by name, and is logged and ledgered because the terminal it printed to is gone by the time anyone investigates.
`load_daemon_config` splits into parse and `resolve_daemon_config` for that ordering and keeps its old signature and contract for every other caller.

**Not:** desktop window or tray state.

### `startup_phases.py`

`StartupTimeline`: the named, timed phases of one daemon start, the watchdog that reports a phase still *running*, and the `snapshot()` the health endpoint serves while the build is in flight.
Phase transitions also go to `lifecycle.log`, so a long start reads as progress from outside the process.

**Not:** any decision. It measures; what a phase does and whether it may be deferred belongs to `server.py`.

### `db_maintenance.py`

The durable maintenance request, and the operations that need exclusive ownership of `mux.db`: the trigram index drop and the `VACUUM` that rewrites the file at a 16 KiB page size.
A request is written by `swemux compact-db` and honoured by the next daemon start's `database-maintenance` phase, because the successor's startup is the only window where the file is held by exactly one process and the PTY supervisor is still holding the sessions.
The pre-compaction copy is a real copy rather than a rename, and it is refused when the disk cannot hold it.

**Not:** anything reachable over HTTP or MCP.
A compaction is minutes of unavailability and a rewrite of the operator's data; it is a thing a person types.
**Not:** the trigram schema either - it drops the index and `history.py` recreates it, so the definition stays in one place.

### `factory_reset.py`

The durable factory-reset request, the sweep that returns the data directory to a fresh install, and the keep-list of what a reset must not take.
Honoured by the next daemon start's `factory-reset` phase, ahead of `database-maintenance` and before any store opens a file, for the same reason and one more: that is the only moment the directory has no handles into it, which is what renaming its contents needs.
Nothing is deleted - every entry is renamed into `.trash/factory-reset-<timestamp>/`, and a file the process holds open itself (its own logs, which Windows will not let it rename) is truncated in place and reported as such.
`restore_defaults` rebuilds the live `Config` through `load_config`, so the process stops describing the install it just reset instead of writing it back at the next save.
Design and the keep-list's reasons: `design/features/factory-reset.md`.

**Not:** the decision to run one. That is `routes/maintenance.py`, which is also what reaps the sessions and stops the supervisor first.
**Not:** anything inside a user's repository, and not `worktrees/` - both are reported in the result and left exactly as they were.

### `background_tasks.py`

Supervision and health for the daemon's long-lived loops: the per-iteration fault guard, restart with capped backoff, and the per-loop health snapshot.
The rules callers must follow are in `runtime-rules.md`.
It also times per-session work under one name (`account`), and owns load shedding: `pace(name, cadence, deferrable=...)` replaces a deferrable loop's sleep and stretches it, bounded, while the loop lag monitor's recent maximum (`LoopLagMonitor.recent_max`) is over `SHED_LAG_SECONDS`, and `defer(name, overdue=, cadence=)` lets a loop that ticks for its work skip a pass inside the same allowance.
Nothing is deferred past `min(3 x cadence, 120 s)`, and `NEVER_DEFERRABLE` names the loops whose lateness is itself harm.

**Not:** PTY host processes (that is `supervisor.py`), or any domain logic.

### `gil_switch.py`

The daemon's GIL switch interval (`sys.setswitchinterval`): applied from `gil_switch_interval_ms` in `__main__` after the timer period is raised, again by `runtime_config` on a change, and read back for `/api/diagnostics/background`.
Its own module because `timer_resolution.py`, the natural neighbour, is in the supervisor's hash-gated source closure.

**Not:** the supervisor's interval, which stays at CPython's default.

### `framed_ipc.py`

Token-authenticated framed IPC between swe-mux's own processes: the worker and the terminal gateway (`development/archive/DAEMON_LOAD_ISOLATION.md` items 18-28).
The framing is byte-identical to the supervisor's, and the conventions are its too (requests carry `t` and `id`, replies the `id` and `ok`, notices no `id`), so one `FramedPeer` speaks to a supervisor and to the new processes alike.
`FramedServer` checks the `hello` (token by constant-time compare, exact protocol, a `hello_reply` hook that may refuse) under a small header cap, no payload allowance and a deadline, and `connect` is the client half.
A peer handles the other end's requests as tasks started in arrival order, answers `busy` past `MAX_INFLIGHT_REQUESTS`, runs notices and reply hooks inside its read loop, and drops a peer whose unwritten bytes pass `WRITE_BUFFER_LIMIT`.
Standard library only, which `tests/test_framed_ipc.py` checks in a fresh interpreter, beside byte equality with `supervisor.encode_frame` and a terminal-scope conversation with a real `SupervisorServer`.

**Not:** the supervisor's own framing, which stays in `supervisor.py` because sharing this module would make it a supervisor revision; and not any message vocabulary, which belongs to each protocol built on it.

### `worker_host.py`

The daemon's side of the worker process (`../../../design/features/worker-process.md`): the `framed_ipc` listener, the spawn in a thread with the token on stdin, and the worker's own kill-on-close reaper.
It runs the supervised `worker-host` loop, incarnation after incarnation with capped backoff, with ready hooks that push each service its state, notice routing, and `health()` for `/api/diagnostics/background`.
`call` raises `WorkerUnavailable` rather than waiting for a restart, so every caller keeps a daemon fallback.
`generation` counts connected workers, which is how a service holding state in the worker knows it must push that state again.

**Not:** any service's work, which lives in `worker.py`'s services; and not `mux.db`, which only the daemon writes.

### `worker.py`

The worker process itself: reads its token from stdin, sets the switch interval and timer period, logs to `worker.log`, connects to its daemon, routes `<service>.<method>` requests to the services in `SERVICES`, and exits on the connection's EOF or its daemon's pid disappearing.
Frozen it runs as `swe-mux.exe --worker-child`; from source as `python -m swe_mux.worker`.
`SERVICES` names each service by a factory that imports its module only when the worker builds it (`processes` from `process_service.py`, `ghost_windows` from `ghost_windows.py`), so the daemon, which imports this module for its constants, never loads them.

**Not:** a place for state the daemon cannot push back after a restart.

### `terminal_gateway.py`

The terminal gateway process (`../../../design/features/terminal-gateway.md`): a `GatewayHub` for the cores, a `SupervisorLink` that feeds them from the PTY supervisor at the `terminal` scope with `output_gap` and `subscribe_since`, and an aiohttp listener for `/pty/{sid}` and `/health` under `http_origin_policy.gateway_middleware`.
`SupervisorLink` subscribes by policy (`eager`, the measured default, or `on_attach`, which releases a session's ring a linger after its last browser), applies a subscribe reply inside its read loop, resubscribes as a delta after a `gap` or a lost connection, and writes and resizes as notices.
`TerminalGateway.run` holds the instance lock (`InstanceLock`, an exclusive file lock on `terminal-gateway.lock`, on every platform), writes `terminal-gateway.json` once both listeners are bound, meters browser traffic to the daemon, and exits on the daemon's `quit` or after `--idle-exit-seconds` with no daemon and nothing live.
`BROWSER_ROUTES` is its whole browser surface, which `build_app` registers from and the frontend overlay's API digest covers.
`GATEWAY_MODULES` is the exact `swe_mux` closure the process loads and `gateway_build_id` the digest over its compiled code; `tests/test_terminal_gateway.py` checks the list in a fresh interpreter.
`gateway_command` is the one place its argv is built: `swe-mux.exe --gateway-child` frozen, `python -m swe_mux.terminal_gateway` from source.

**Not:** a session's meaning (status, delivery, the event log), which stays in the daemon; and not the daemon's runtime, which it never imports - the closure test is what holds that.

### `gateway_discovery.py`

The gateway's discovery record (`terminal-gateway.json`: `read_discovery`, `usable`, `identity`, `live_identity`) and ending the process it names from a process that is not its daemon (item 33).
`send_quit` is the one way anything asks a gateway to go - `gateway_host` uses it for a replacement and the staged swap through `stop_gateway`, which asks, waits ten seconds, then terminates and kills only the pid whose creation time the record names, and never signals a record without one.
It imports neither aiohttp nor `terminal_core`, because the swap also runs in the frozen console client, whose bundle carries neither; so it restates the control protocol's version and its `quit`, and `tests/test_gateway_discovery.py` holds the copies equal and imports the swap with aiohttp blocked.

**Not:** writing the record (`terminal_gateway.py`) or deciding when a gateway must go (`gateway_host.py` for a daemon, `bundle_apply.py` for a swap).

### `gateway_host.py`

The daemon's side of the terminal gateway (`../../../design/features/terminal-gateway.md`, item 29): one supervised `terminal-gateway-host` loop that finds a running gateway through its discovery record or spawns one.
It replaces one whose build id, protocol or ports differ (asking it to `quit` first, terminating it by identity if it stays), connects the `RemoteHub` it owns, and goes round again with backoff when the connection closes.
`stop(quit=...)` is the teardown's choice between ending the gateway and leaving it for the next daemon.
Per incarnation it hands every eligible terminal over inside `RemoteHub.connect` (`placement.adopt_all`) and runs `_watch`.
`_watch` reconciles and sends `ping` every five seconds, counting a miss only when the gateway sent nothing and this daemon's own timer fired on time.
A lost connection is read by what the gateway is now: one that is gone gives its terminals back at once, and one still running keeps them.
One silent to its pings, or refusing the control port for thirty seconds, is ended as hung only after its own `/health` has also gone unanswered (`_suspect_hung`).
`settle(session)` is the bounded wait the daemon's `/pty` takes during the first connection.
`transport()` and the module-level `terminal_transport(host)` are the `/api/health` block (`carrying` decides it); `health()` is the `/api/diagnostics/background` one.

**Not:** the gateway's process (`terminal_gateway.py`); which session moves and how (`terminal_placement.py`); and not ownership in the worker's sense: the gateway is spawned outside every Job and its own process group, and is never put under the daemon's reaper.

### `terminal_placement.py`

`TerminalPlacement` (item 32): which process holds each session's terminal, and the one place that moves it.
`eligible` is the rule: a live session under the PTY supervisor, never in-process, cold or ended.
`adopt_all` hands every eligible session to a gateway that has just connected, and `place` puts one session where it belongs when it starts or ends (installed as `SessionManager.terminal_placement`).
`reconcile` releases what no hook reported, and `take_back_all` brings every terminal home when the gateway holding them is gone.
Moving a terminal out retires the daemon's core in the same instant (`TerminalCore.retire`, closing its browsers with 4012); moving one back builds a fresh core over the session's own stream (`Session.new_terminal_core`) seeded by `RemoteTerminal.hand_back`, which moves the input revision on once.

**Not:** when the gateway is gone or hung, which `gateway_host.py` decides; nothing here awaits, because `adopt_all` runs inside `RemoteHub.connect` between the handshake and the first notice.

### `stall_watchdog.py`

Bounded sampling through owned Python frame references, canary starvation measurements, and rotating `loop-stalls.log` output.
The event loop only publishes a timestamp; sampling and file IO happen elsewhere.
A capture writes the watched loop thread first, because `sys._current_frames()` is ordered newest first and the thread cap would otherwise drop it.
Native GIL-held stalls can prevent sampling, and the diagnostic snapshot reports that coverage limit explicitly.
`server._loop_lag_loop` owns the lag measurement, explanation log, and telemetry write.
Each explanation also differences per-thread, process and host CPU across the stall's window, reads the loop's ready-queue depth and the parked marks, optionally waits for one `py-spy dump` taken at the stall's onset, and states a verdict (`diagnose`).
Contracts: `../../../design/features/daemon-resilience.md`.

**Not:** automatic native frame traversal or process recovery.

### `host_metrics.py`

CPU seconds per native thread of this process, host-wide busy and total CPU seconds, physical memory in use, and the host's process count, for the stall watchdog.
Windows reads `GetThreadTimes` on cached handles with the GIL held (the reads are microseconds, and releasing the GIL around each one would cost a round trip apiece during a convoy); other hosts read `psutil.Process().threads()`.
Memory and process count go the other way on Windows: `GlobalMemoryStatusEx` and `K32EnumProcesses` through ctypes, which releases the GIL, because `psutil.virtual_memory()` and `psutil.pids()` held it for 29 ms and 27 ms per call on a 1,200-process host.
`process_start_stamp(pid)` is an opaque per-process identity for pid-keyed caches (the ghost-window sweep): `OpenProcess` plus `GetProcessTimes` with the GIL released on Windows, `psutil` elsewhere, `None` for a process that is gone or not inspectable.
`process_exited(pid)` answers whether a pid names a running process before a caller builds a `psutil.Process` for it (the process inspector): `OpenProcess` plus a zero-timeout `WaitForSingleObject` with the GIL released.
psutil learns that a pid is gone by enumerating every pid on the host with the GIL held (27 ms against 0.045 ms for a live pid on a 630-process host), including for an exited process whose parent still holds a handle to it.
It returns `None` for a process this one may not open and on every other host, where psutil's own answer is cheap; a caller treats `None` as "ask psutil".
`windows_image_pids(name)` filters one Toolhelp process snapshot by basename, with the GIL released during the Windows calls.
The inspector verifies each candidate's full path and command before reserving it.
Typechecked under both platforms by the gate.

**Not:** a profiler, or anything another subsystem should poll.

### `batched_stat.py`

One stat pass per tick for every transcript the daemon follows: `batched_stat(path)` answers at the next 250 ms boundary of the loop clock, from a single worker hop that stats every path requested during the tick, and returns `None` for a missing file.
Boundaries are aligned, so tailers that started at different moments converge on the same passes, and awaiting a stat is what paces a tailer.
A batch schedules its own flush, so nothing is left pending when a loop closes.
`/api/diagnostics/background` reads its counters as `transcript_stats`.

**Not:** a file watcher, or a cache: every answer is a fresh `stat`.

### `executor_accounting.py`

`AccountedThreadPoolExecutor`, the only executor class the daemon constructs, and the process-wide `WorkLedger` it records into: each work item's thread CPU and wall time against a label naming the callable, unwrapped through `functools.partial`, `asyncio.to_thread`'s `Context.run`, and registered wrappers (`run_sqlite_operation` registers itself).
`__main__.serve` installs one as the loop's default executor before anything reaches `asyncio.to_thread`, constructed `shared=True` because every `to_thread` in the daemon competes for its workers.
The stall watchdog reads a window of it to name what a CPU-burning worker ran; `/api/diagnostics/background` reads the totals as `executor_work`.
Each pool also reports its occupancy (`executor_work.pools`): peak running and queued items and how long items waited for a worker, which is what sizing a pool needs, and its state now, from `pressure()` - how long the oldest waiting item has waited and what the workers are running, longest first.
`SaturationMonitor`, started by `__main__.serve` on a thread of its own, reads `pressure()` from every pool every two seconds and logs a saturation when it starts, while it lasts and when it clears, plus any item that has held a worker of a shared pool for a minute.
It is a thread rather than a loop task because the condition it reports is the one where the loop's own work is queued behind a full pool; the 2026-10-18 outage had a running loop and a full default executor, and left no line saying so.
A bare `ThreadPoolExecutor(` anywhere in the package fails `tests/test_executor_accounting.py`.

**Not:** a scheduler or a limit; it measures and reports.

### `parked_threads.py`

The registry a thread marks itself in while it blocks waiting for work (`parked(reason)`), read by the stall watchdog beside each stack.
`DB_LOCK_WAIT` marks a wait for the shared `mux.db` operation lock and is counted rather than treated as idle.
A mark is two dict operations, so it is safe on paths taken thousands of times a second.

**Not:** a lock, or a record of what a thread is doing when it is not waiting.

### `daemon_recovery.py`

Desktop-side recovery state machine and the durable process-generation record shared with the daemon.
A kernel-owned file lock fences automatic termination against local PTY creation and intentional shutdown.
The desktop verifies the current supervisor with a read-only handshake before replacing a persistently hung daemon.
`server.py` registers and marks ready; `SessionManager.before_local_pty` revokes forced recovery before local spawning; `lifecycle.planned_handoff` records intentional transitions.
`desktop.py` owns the monitor thread, launch callback, and manual-action coordination.
The hang threshold is decided with the daemon's heartbeat (`lifecycle.read_heartbeat`): a stale heartbeat is a stopped loop and earns `HANG_SECONDS`, a fresh one is a loop that is running and earns `UNREACHABLE_SECONDS`.
`register_daemon` returns `False` rather than overwrite a record naming a live generation with no planned handoff.
A kill that has not completed is tracked as `_terminating` and never re-issued; only a launched replacement is charged to the `MAX_RESTARTS` budget.

**Not:** the PTY supervisor, standalone service management, or uninterrupted terminal transport.

### `listener_guard.py`

Watches every bound `TCPSite` and re-creates one whose listening socket asyncio closed after a failed accept (`fileno() == -1` is the only trace).
Armed by `__main__.serve` after the sites bind and published as `keys.LISTENER_GUARD` for the diagnostics endpoint; every finding goes to `daemon.log` and `lifecycle.log`.
Contracts: `../../../design/features/daemon-resilience.md`.

**Not:** the bind itself (that stays in `__main__.serve`, which decides which address is fatal to lose), or anything that reads the socket.

### `proactor_accept.py`

The daemon's event loop factory (`resilient_event_loop`, passed to `asyncio.run` by `__main__`).
On Windows it is a `ProactorEventLoop` over `ResilientIocpProactor`, whose `accept` absorbs a per-connection failure (`is_transient_accept_error`) and re-arms the accept on the same listener instead of letting `BaseProactorEventLoop._start_serving` close it.
It wraps the public `IocpProactor.accept`, never a copy of CPython's private accept loop.
Counters are the process-wide `STATS`, surfaced by `listener_guard.py`'s snapshot.
Contracts: `../../../design/features/daemon-resilience.md` § Listener guard.

**Not:** the rebind of a listener that did close (`listener_guard.py`), or any non-Windows loop, which is the stock one.

### `transcript_scan.py`

The shared, off-loop transcript directory scan (`TranscriptScanCache`) and the cached path resolver (`resolve_path_cached`) the session manager's discovery, promotion and switch-watch loops read through.
One listing per `(backend, cwd)` serves every session standing in that directory for `TRANSCRIPT_SCAN_CACHE_SECONDS`; concurrent askers join one in-flight scan; a scan over `SLOW_SCAN_WARN_SECONDS` is `transcript_scan_slow` at WARNING; counters are `transcript_scans` on `/api/diagnostics/background`.
The resolver never re-resolves on the event loop: an expired entry asked for on the loop thread answers its previous value and refreshes in a worker, eviction is least recently used, and async callers resolve first-ever paths in one worker call with `resolve_paths_async` before reading keys synchronously (`SessionManager._prime_claim_keys`).
A first-ever resolution on the loop is counted (`resolved_paths.loop_misses`) and one over `SLOW_LOOP_RESOLVE_WARN_SECONDS` is `resolve_on_loop_slow` at WARNING, naming the caller that should be priming.
Why: `development/PERFORMANCE_RUNBOOK.md` § Traps.

**Not:** any adapter's notion of what a transcript is - it calls `adapter.recent_transcripts` and narrows the answer by the same `created_at` rule every adapter applies first.

### `process_priority.py`

Scheduling-class policy: lower a session tree at spawn and on every inspector pass, raise the daemon once at start, and report an outcome rather than raise.
Windows classes and POSIX nice values behind one vocabulary (`normal`, `below_normal`, `above_normal`).

**Not:** I/O priority, job-object limits, or anything that raises a session process.

### `lifecycle.py`

Daemon death forensics: the rewritten heartbeat record, the append-only lifecycle ledger, unclean-death detection at startup, clean-exit marking, and `planned_handoff`.

`planned_handoff` is what keeps the unclean-death report honest.
A clean exit is written *last*, after the whole teardown drain, and a planned restart never gets that far: `redeploy_desktop.py` asks the daemon to detach, watches health, and terminates the process about three seconds after it stops answering.
So the predecessor died with `clean_exit` false every time, and every successor reported a crash - 39 of them in one log, none real, which is worse than no warning at all.
The intent is now recorded when it is *decided*, by the endpoint that decides it (`POST /api/desktop/shutdown`, `POST /api/daemon/restart`), and a successor that finds `planned_intent` on the record reports the handoff at INFO instead of a crash at WARNING.
A record is not treated as proof of a clean shutdown; it only says which of the two stories the missing clean exit belongs to.

**Not:** logging configuration, or process supervision.

### `logsetup.py`

Rotating `daemon.log` and `access.log` handlers, the faulthandler `crash.log`, runtime root-logger level control, and the two things that make a line reconstructable rather than merely readable.

- **No thread that logs ever writes.** Every daemon handler, the console included, formats on the emitting thread (where the correlation id is still bound) and queues the text for the one `log-writer` thread, which writes whatever has queued with one write and one flush per file and rotates by size between lines.
  Measured beside four CPU-bound Python threads, a line written where it was emitted cost that thread p50 61 ms and p99 296 ms, because the rotating handler's stats, write and flush each gave up the GIL and had to win it back; beside sixteen, 185 ms and 1.06 s. Queued, it costs about 0.1 ms at any contention.
  A per-line listener thread would have moved the cost rather than removed it: it fell 10 to 15 s behind at sixteen contenders. The batched writer stays within about 0.15 s (p50) and 0.7 s (max) there, which is also what a hard kill can lose.
  `flush()` waits for everything queued before it, which `logging.shutdown`, `close()` and tests rely on. A rotation that loses its race for the file keeps appending and is retried at the next threshold, where the stdlib handler dropped the line.

- **`StructuredFormatter` serializes `extra`.** The plain format string dropped every keyword a call site passed through `extra=`, so instrumentation that had been written years apart - `git_monitor`'s root and git exit code, `observation`'s session and elapsed seconds, `usage`'s source count - produced nothing at the sink.
  Fields are appended after the message as `key=value`, which is the shape the daemon already logs in by hand (`git_mutation_started operation_id=… cwd=…`), so one convention covers both and `daemon.log` stays greppable instead of becoming a file of JSON objects.
  A value holding a space, a quote, an `=` or a newline is JSON-quoted, so a line always parses back into the fields it came from and always stays one line; values are truncated at `MAX_EXTRA_VALUE_CHARS` so one oversized field cannot push a rotation's worth of real lines out of the file.
  The traceback stays last, after the fields, where a reader expects it.
- **`CorrelationFilter` stamps the in-flight request id.** `request_id_var` is a contextvar; `bound_request_id` binds it, and the correlation middleware does that per request.
  The filter goes on the *handlers*, not on the root logger: `Logger.handle` consults only the filters of the logger the call was made on, so one installed on root would look armed and stamp nothing a submodule logs.
  `access.log` keeps the plain formatter (aiohttp's `AccessLogger` passes its whole atom table through `extra=`, which would repeat every line's contents twice over) and gets the id through `ACCESS_LOG_FORMAT` instead.
- **A background loop mints its own id rather than logging anonymously.**
  The contextvar's default is empty, which is honest for daemon startup and for anything an external event triggered.
  A *bounded operation* with nothing above it is not that case, and `git-monitor`'s poll proved it: a Git query that timed out inside one logged with neither a request id (there is no request) nor an operation id (nothing passed one), leaving nothing to join it to the poll it came from.
  The git monitor's poll and the provider quota poll each `bound_request_id(new_request_id())` around one iteration, which stamps the loop's own lines *and* reaches every subprocess the iteration starts, including those inside its per-session tasks.
  It is bound rather than threaded through call signatures for that reason; a parameter would have had to be added to every intermediate.
- **Library chatter is held per logger, not by the root level** (`QUIET_LIBRARY_LOGGERS`).
  `watchfiles` writes one "N changes detected" INFO line per change batch from every watch, and the recursive checkout watches the git monitor added on 2026-10-12 wrote ~170 of them in a deploy's first three minutes.
  Its logger is pinned at WARNING, so a root raised to DEBUG for a diagnosis does not bring the per-batch lines back; the owners' counters (`git_monitor.watch` on `/api/diagnostics/background`) carry what those lines did.
- **`run_bounded`'s `operation_id` is read from the same contextvar at each call site** (`usage.py` passes the refresh's own id instead, since a refresh is the operation and already stamps its event with it).
  The parameter existed with no caller until W4.5.3, so every `bounded_command_timed_out` and output-cap line read `operation_id=None` beside a caller line carrying a real one.

The worker and the terminal gateway each get the same shape in their own file (`setup_worker_logging`, `setup_gateway_logging`: `worker.log` and `terminal-gateway.log`, 10 MB × 3, through the same writer thread and formatter), so a line in either reads like a daemon line.

**Not:** the supervisor's logging, which is stdlib-inline there to keep its import closure frozen; nor deciding *what* is worth logging, which belongs to the module doing the work.

### `errors.py`

`NotFound`, the typed domain refusal `error_middleware` answers 404 for.
It subclasses `KeyError` deliberately: the convention it replaces has catch sites as well as raise sites (`routes/diagnostics.py` falls back to a post-mortem view when a session does not resolve, `mcp.py` maps a miss onto its own scope error), and a new base class would have silently stopped every one of them catching what it was written to catch.
Only the raise sites moved; each catch site can narrow to `NotFound` later, one at a time, on purpose.

**Not:** transport. It knows nothing about aiohttp, which is what lets every layer below the routes raise it.

## Transport

### `app_keys.py`

Every handle the daemon publishes into its `web.Application`, as a typed `web.AppKey` rather than a string.
One module rather than per-route constants, because the key table *is* the contract between the composition root that writes a handle and the route modules that read it, and a second table would let the two disagree.
The types are annotations (`CONFIG: web.AppKey[Config]`) with the runtime type argument omitted deliberately: aiohttp uses that argument for `repr` only, and requiring it would make the key table import the whole daemon and put a cycle between it and the services it names.

**Not:** creating or owning any handle - it names them; and not request-scoped state, which belongs on the request.

### `http_support.py`

The transport primitives with no domain knowledge: the compact JSON response, conditional-request revalidation, response security headers, the loopback-peer check, one-shot task-failure logging, and the correlation-id names (`REQUEST_ID_HEADER`, the typed `REQUEST_ID_KEY` request slot, `ACCESS_LOG_FORMAT`).
`revalidated_json` answers a matching `If-None-Match` (`etag_matches`, weak comparison) with a `304` without building the body.
The header and the access format live together so the two spellings of the same id cannot drift apart.
Outside `routes/` deliberately, because `preview_transport.py` streams its own response and needs the security headers, and a module below the route layer reaching up into `routes/` would invert the dependency direction the package boundary states.

**Not:** the middlewares themselves, static-asset cache headers, or resolving a request to the Project or session it names (`routes/support.py`).

### `http_origin_policy.py`

Which browser pages may drive a swe-mux surface, for every process that serves one (`development/archive/DAEMON_LOAD_ISOLATION.md` item 26): the Host allowlist (`allowed_browser_host` - loopback, a Tailscale address, a `*.ts.net` name - with `is_tailscale_ip`), which requests are judged on their `Origin` (`origin_to_check`: state changes and WebSocket upgrades), and the two origin rules.
The daemon's `browser_origin_matches_request` requires the page to be its own origin, port included.
The terminal gateway's `gateway_origin_allowed` accepts the same host on the daemon's port, its own, or 443 on a `*.ts.net` name, plus the daemon's exact rule for a reverse proxy in front of it; `gateway_middleware` applies it with the daemon's two refusals (421 for the Host, 403 for the page).
Neither rule ever accepts another host: every allowed name names a machine, and a page from another machine on the tailnet is not this one's.
`server.security_middleware` is the daemon's middleware over it, adding the sandboxed-preview `Origin: null` exception and the response headers.

**Not:** response headers (`http_support.py`) or anything of the daemon's runtime - `tests/test_http_origin_policy.py` asserts that importing it loads no other `swe_mux` module, because the gateway imports it.

### `runtime_config.py`

Applying a changed config to a live runtime without a restart: the config-file mtime probe, the watch loop that notices an external edit, the field set that invalidates LLM readiness, and `apply_runtime_config`, which pushes each changed hot field onto the handle that owns it.

Its callers are the composition root (the watch loop) and every route that writes config - `PATCH /api/config`, the configurator's settings write, a grant, and a Project ignore write - which is why it is a module rather than a private helper of any one of them.

**Not:** validation or the write itself (`config.update_config`), which fields are hot rather than restart-required (also `config.py`), or the event that tells attached clients (`server.py` emits `settings_changed`).

### `server.py` startup

- **Bind first, build behind it.** `runtime_context` returns at once and the runtime is constructed by a background task (`_build_runtime`), so the socket is open for the whole start.
  Until it finishes, `/api/health` answers HTTP 503 with the phase in flight and the phases already done, and `starting_middleware` refuses every other route with the same body — `STARTUP_OPEN_PATHS`/`STARTUP_OPEN_PREFIXES` are the exceptions, and they read nothing but `frontend_dir`.
  `wait_runtime_ready(app)` is how a caller that needs a *built* daemon waits for one; a started server is only a reachable one.
- A build that fails records the failure on the timeline and sets the daemon stop event.
  This is not defensiveness: while the build ran inline, an exception propagated out of `AppRunner.setup()` and the process died, which the tray and the redeploy script both already handle — a daemon left serving 503 forever would be worse than the crash it replaced.
- `publish(app, {keys.X: handle, ...})` writes handles into the started (frozen) application. aiohttp deprecates state writes after the runner starts, on the assumption that every handle exists before the socket does; the daemon inverts that ordering deliberately, and this keeps the coupling to one line, pinned by `tests/test_startup_gate.py`.
- `_teardown_runtime` reads every handle back out of `app` and treats each as optional, because a shutdown can now arrive with the runtime half-built.
  **Every read is by `AppKey`, never by name, and `_stop_handle`/`_close_handle` take the application and the key so that mypy enforces it.**
  An `AppKey` defines no `__eq__` and no `__hash__`, so it is hashed by identity: `app.get("provider_accounts")` against an app that published `keys.PROVIDER_ACCOUNTS` is a miss returning `None`, not another spelling of the same lookup.
  This teardown kept its string names through the move to `AppKey` and every one of its stop/close lines became a silent no-op for a week - no store closed and no service stopped at any shutdown - with a single visible trace anywhere: `ProviderAccountManager` is the one skipped service holding a socket, so aiohttp's finalizer printed "Unclosed client session" against whatever ran next.
  Optional-by-design is what made it silent, which is why the invariant is asserted rather than remembered (`tests/test_shutdown_teardown.py` stubs every key the teardown names and requires each stub to be reached; `tests/support/client_sessions.py` fails the live-tier test that leaks a `ClientSession` instead of leaving it to a finalizer).
  Cancelling a task is not the same as stopping the work it started: a one-shot task waiting on `asyncio.to_thread` leaves its worker running, and the loop joins that worker in `shutdown_default_executor` after this function has already returned.
  The startup native-history reconcile is cancelled through `scan_external_transcripts_async`, which hands the worker a token it polls per file, so the walk ends here rather than after teardown (`development/PERFORMANCE_RUNBOOK.md` § Traps).
- **The handoff between two daemons is a shared window, not two independent lifetimes**, and both halves of it are handled here.
  `runner.cleanup()` closes the listener *first* and only then runs `_teardown_runtime`, so the port frees several seconds before the last durable writes happen - the terminal ledger, the recovery rows, and exactly the telemetry that would explain the restart.
  A successor that started the moment the port opened spent that whole window holding `mux.db` for its own integrity check and schema work, and the predecessor's writes came back `database is locked` and were dropped: ten of them across a measured 2026-08-23 restart, in four subsystems, silently.
  (Since 2026-08-30 the successor's integrity hold is milliseconds on *every* start, because the full check runs behind the ready daemon rather than on the startup path — `technical/backend/sqlite.md`.)
  The drain below stays at its measured budget anyway.
  The successor still does schema work under the file, and the background check can be walking it minutes later, which is a second reader on `mux.db` that did not exist before.
  So the successor's start gate has two halves: `__main__.wait_for_port_free` before the bind (relaunch successors only), then the `predecessor-drain` startup phase (`server.wait_for_predecessor_drain`) on *every* start, which reads the pid off the heartbeat record and waits up to 60s behind the open listener, awaited rather than slept, bounded, warning rather than refusing.
  It moved out of `__main__` on 2026-09-14 because the tray's restart path spawns without `--relaunch-wait`, so that successor opened its stores against a predecessor still writing; and because a wait taken before the loop exists is one no health answer can report.
  `_teardown_runtime` opens with `sqlite_store.begin_shutdown_drain()`, which widens the busy timeout for whatever is left of an 8s budget and makes any write still lost to a lock log `sqlite_write_lost` naming the store and the method (`technical/backend/sqlite.md`).
  The ordering fix is the real one; the drain is the second line for the redeploy path, where the predecessor is terminated about three seconds after health stops answering and does not get to choose how long it lives.
- **Every store is opened in a worker thread** (`_open_store`, which times each open and names a slow one at WARNING).
  A store constructor connects, runs its schema script and migrations, and takes the writer slot for whatever repairs it carries; done on the loop that was 62-76s of a blocked loop per start on 2026-09-14, during which health could not answer, the phase watchdog could not report, and the first accept completion after the loop resumed closed the loopback listener.
  The cost itself was `OperationalTelemetryStore._repair_duplicate_process_ownership` scanning 493,845 `process_evidence` rows per live row, now an index lookup (`idx_process_evidence_live_fingerprint`), but the rule stands regardless of the cost: blocking work on the startup path goes in a thread.
- **A listener asyncio closed is rebound** (`listener_guard.py`, armed by `__main__.serve` after the sites bind, published as `keys.LISTENER_GUARD`).
  The Windows proactor closes a listening socket after one failed accept completion, which is what a client timing out against a blocked loop produces; the daemon then stays alive and unreachable on loopback.
  The guard reads `fileno() == -1` off each site's server sockets every two seconds, stops and re-creates a dead site, and reports on `daemon.log`, `lifecycle.log` and `/api/diagnostics/background` (`design/features/daemon-resilience.md`).
- The middleware chain is `correlation → error → security → starting → compression`.
  `correlation_middleware` is outermost so that the two refusals that never reach a handler - `unsupported Host` and `daemon_starting` - carry a request id too, and so that anything the middlewares below it log is correlated with it.
  It binds a contextvar rather than passing an argument down, because `asyncio.create_task` and `asyncio.to_thread` both inherit the context: the background work a handler starts stays correlated after the response has been written, which is the span an incident covers.
- What may be deferred is decided by whether serving depends on it, and the reason is recorded at each site. Deferred: process-ownership restore (a full psutil sweep, measured 20.7s cold / 6.0s warm over 482 processes; the inspector's own poll refreshes it forever afterwards, and `start()` lives inside the deferring task so the poll cannot run against a half-restored map).
  Deliberately not deferred: the historical provider-collision reconcile (it hides false runs from the first request), the provider-account reconcile (system auth is authoritative, `architecture.md` invariant 10), and every `restore()` whose loop is started immediately after it.

### Event and PTY transport

`routes/pty.py` serves both WebSockets; the module map is `routes.md`.

- UI identity hello before event recovery, cold event watermarks, 64-record reconnect recovery, and snapshot fallback for wider gaps.
- Browser omission of audit-only hook payloads.
- Delta attach for reconnecting terminals: a handshake-first replay decision, `since`-validated missed-bytes replay, and `replay_end` position anchors, with `Session.attach_and_subscribe` owning the coverage rule.
- Zero-delay batching of already-queued PTY output.
- Content-free physical-input acknowledgements and allowlisted per-phase client latency diagnostics.

Worktree transport - integrated or split create, setup, and spawn orchestration, and configured-root-bounded parent creation - is `routes/git.py`; the removal transaction it calls is `worktree_mutation.py`.

**Not:** durable event storage, browser state ownership, or transport-level compression.

### `network_usage.py`

Daemon-boot and reset-window HTTP encoded-body and WebSocket application-frame counters by bounded route, channel, and peer, including the non-additive sent-PTY payload-phase breakdown; compact JSON responses; dynamic text compression; and metered WebSocket responses.
`metered_websocket` declines per-message compression for a loopback peer, judged on the forwarded peer (`request_peer`), so a phone behind Tailscale Serve keeps it; a caller that passes `compress` decides for itself.

**Not:** packet, TLS, Tailscale, and HTTP-header overhead; durable raw request logs; or quotas.

## Packaging and build identity

### `ui_build.py`

Strict production build-id parsing from the served `index.html`, plus stat-keyed lookup caching that observes source-mode rebuilds without a daemon restart.

**Not:** generating the identity, or deciding whether a browser reloads.

### `build_support.py`

Lock-safe staged frontend publication for desktop packaging, and the gzip sidecars the static tree is served from.

`precompress_static` is the daemon's `static-precompress` startup phase, in a thread because it is CPU-bound.
It exists because a distribution carries no `.gz` at all - they were 4.43 MiB of a 12.70 MiB wheel, re-compressing what the zip container had already compressed - while aiohttp's `add_static` does no on-the-fly compression, so without them a phone over Tailscale fetches the 10.7 MiB ONNX runtime uncompressed.
Measured: 2.02 s for all 40 on the first start after an install, 0.03 s and no writes on every start after that.
Whether a sidecar is current is a **content** question and never a timestamp one: gzip records the CRC-32 and the length of what it was made from, so eight bytes off the sidecar against one CRC pass over the source settles it exactly, with no manifest to drift and no dependence on a host's timer granularity.
A sidecar whose source is gone is swept; a tree it cannot write is counted and logged, never raised, because a read-only install is a slower UI and not a daemon that refuses to start.
The temporary carries the pid, so two daemons sharing one source tree cannot interleave into one file.

`frontend/scripts/compress-static.mjs` is the *other* producer and is not redundant: it keeps a `npm run build` from leaving the previous build's `index.html.gz` beside fresh content-hashed assets, which is a blank screen on a daemon nothing in that loop restarts.
`test_desktop.py::test_the_python_and_node_precompressors_agree_on_the_rule` compares the two definitions of which files earn one.

**Not:** Vite compilation, or runtime asset serving.

### `bundle_locks.py`

Who would block the frozen-bundle swap: exe and cwd anchors into `dist/swe-mux` from processes the redeploy cannot stop, excluding the app's own image and its descendants.
The terminal gateway is one of the app's image and is excluded with it, which holds only because the swap ends the gateway itself (`bundle_apply.stop_terminal_gateway`): a daemon's detach never does.
Shared by the redeploy script's pre-build and pre-stop gates and by the endpoint's `409 bundle_in_use`.

**Not:** stopping anything, since it reports only, or the swap itself (`packaging/redeploy_desktop.py`).

### `packaging/license_audit.py`

The metadata half of the distribution license gate, and the generator behind `THIRD-PARTY-NOTICES.md`.
Resolves the *distributed* closure: `uv.lock` walked from the runtime dependencies plus every extra in `DISTRIBUTED_EXTRAS` (`desktop` and `voice-local`), with dev groups excluded so build-only `pyinstaller` (GPL-2.0-with-exception) never cries wolf.
Dependency markers are evaluated against every supported platform rather than the running one, because the Linux artifact carries Linux-only packages whatever host the audit runs on.
The walk is defined over that declared set rather than over what is installed, which is what keeps the answer independent of the syncing machine: `num2words` reaches the closure only through `voice-local`, so a walk over a bare `uv sync` would report a copyleft-free bundle that ships it anyway.
Licenses come from installed `dist-info`, falling back to sniffing the shipped license text when a PEP 639 package declares nothing; an undeterminable license fails the gate rather than passing as permissive.
`--write` needs the full closure installed and refreshes both the notices file and the machine-readable sidecar `packaging/third_party_licenses.json`; `--check` needs no environment at all and reconciles that sidecar against both lockfiles, so a dependency entering or moving fails on any machine.
Copyleft ships only with an `ALLOWLIST` entry naming the reason and the relink story - `pystray` and `num2words` today, both LGPL.

**Not:** inspecting the built bundle (`build_desktop.verify_bundle_licenses` owns the artifact half, because declared metadata is exactly what hid the original PyAV defect), not deciding whether the build environment can produce a compliant bundle (`build_desktop.verify_build_extras_installed`), and not choosing swe-mux's own license.

## Desktop shell

### `desktop.py`

Windows tray and WebView lifecycle, single instance, login startup, and daemon child supervision.
It also answers `swe-mux://` links: `--open-link` posts the link to the running instance's mailbox before signalling it, or opens a cold window at the link's page URL, and `deliver_link` hands a drained link to the page with `ExecuteScriptAsync` on the UI thread.
It is a `[project.gui-scripts]` entry, so its launcher opens no console and the process has `sys.stdout is None` and `sys.stderr is None`; `redirect_gui_streams` runs first in `main` and points both at `<data_dir>/desktop-shell.log`, and `report_launch_failure` puts a startup failure in a message box, in the lifecycle ledger, and in that log with its traceback.
Without those three the entry-point choice would be a net loss, since invisible is worse than a stray console window - `argparse` alone dies on `None.write` inside its own error reporter.

**Not:** PTYs, HTTP composition, or Project and session state.

### `app_page.py`

Where the web app's own document lives on the daemon's origin: `APP_PATH` (`/app/`) and `app_url(origin, query)`.
The installed app's manifest claims exactly that prefix, so a Preview (`/preview/<id>/`) falls outside it and the pane's External button opens a real browser tab on Android rather than a second, chrome-less copy of the app (`../../../design/features/processes-and-previews.md`).
`/` and `/app` answer with a 302 to the page, keeping the query.
Every URL swe-mux builds for the page - the desktop shell's start and link pages, renderer recovery, the tray's "open in browser", push notification clicks - goes through it.
Stdlib only, because the desktop shell imports it before any daemon runtime exists.

**Not:** the preview routes, or the manifest itself (`frontend/public/manifest.webmanifest`, whose `start_url` and `scope` must equal `APP_PATH`; `test_frontend_overlay_endpoints.py` asserts it).

### `desktop_links.py`

Session links into the desktop app, as one vocabulary shared by the shell and the daemon (`../../../design/features/desktop-shell.md` § Session links).
`parse_session_link` reduces an untrusted `swe-mux://open?session=&handoff=` link to two pattern-checked ids or refuses it whole; `delivery_script` carries one into a running page as JSON.
`register_link_protocol` keeps `HKCU\Software\Classes\swe-mux` naming the running shell and writes only on a difference; `link_handler_installed` is the daemon's "would a link launch anything" check.
`post_link` and `drain_links` are the second launch's mailbox under `<data_dir>/desktop-links/`, and `LinkHandoffRegistry` is the daemon's bounded in-memory record of browser tabs waiting for the desktop page to report.
It imports neither the shell's toolkit nor the daemon's runtime, so both sides and the tests use it directly.

**Not:** delivering a link into WebView2 (`desktop.DesktopRuntime.deliver_link`), deciding whether a browser tab is on this machine (`routes/desktop_integration.py`), or applying a link in the page (`frontend/src/sessionLinks.ts`).

### `desktop_window_state.py`

Versioned normal-window bounds, maximized state, debounced atomic persistence, and current-monitor fitting.

**Not:** WebView creation, tray actions, or browser workspace layout.

### `desktop_permissions.py`

The WebView2 permission decision pywebview's Edge Chromium backend never makes.
A `CoreWebView2.PermissionRequested` handler grants the microphone to the daemon's own origin and denies it to any other.
Every other permission kind is left at the runtime's default, and nothing is persisted (`SavesInProfile = false`).
What it did is published into the page as `window.__swemuxDesktopMedia`, for the UI to read when capture fails.
The pure half - origin normalization, the per-request decision, the marker script - is platform-free and directly testable.
The platform half touches WebView2 only on the WinForms UI thread, because `CoreWebView2` is thread affine and reading it from a worker wedges the process while holding the GIL.
It also registers `document_shell_script()` once with `AddScriptToExecuteOnDocumentCreatedAsync`, so `window.__swemuxDesktopShell` exists before any page script in every top-frame document, including one reloaded after a renderer crash.

**Not:** the microphone repair it looks like (that was a client-side voice-status latch, `.docs/design/features/voice.md`), capture itself, or any permission the browser build needs.

### `desktop_webview.py`

The two WebView2 access rules every shell module shares: `await_webview_control` finds pywebview's control through Python attributes alone, and `on_ui_thread` runs work on the WinForms message loop (`Invoke` or `BeginInvoke`) and raises for a form with no window handle rather than running the work inline.

**Not:** any WebView2 decision - it only reaches the control safely.

### `desktop_renderer.py`

Keeps the desktop window usable when its page's renderer crashes or hangs.
`configure_webview_isolation` adds `--enable-features=IsolateSandboxedIframes` to the shell's `WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS` before `webview.start()`, so a sandboxed Preview iframe never shares the app's renderer.
`RendererGuard` subscribes to `CoreWebView2.ProcessFailed` and runs an `ExecuteScriptAsync` heartbeat; a crashed, hung, or persistently unresponsive renderer is terminated and the window navigated to `/app/?mux_recovered=<reason>`, within a recovery budget.
`safe_reload` is the tray's "Reload window (previews paused)".
The decision logic (`handle_process_failed`, `heartbeat_tick`, `RecoveryBudget`) takes an injectable clock and terminator and is tested without WebView2.
Contracts: `../../../design/features/desktop-shell.md` § Renderer isolation and recovery.

**Not:** the page's safe mode itself (`frontend/src/rendererRecovery.ts`), or the daemon's hang recovery (`daemon_recovery.py`).

## Remote reachability

### `tailscale.py`

Direct-tailnet discovery and status, ephemeral certificate preparation for the daemon's direct private HTTPS listener, and the pure connection-state classifier `classify_tailscale_connection` (not-installed, logged-out, or connected-as-`<device>`, from `BackendState` plus `Self.DNSName`).
The private Serve listener on 443: `enable_mobile_voice_serve` takes the root route under the ownership rule (`design/features/remote-access.md`, "One Serve route, several daemons"), and `reconcile_gateway_serve` keeps the terminal gateway's `/gateway` mount beside it equal to the gateway's port.
Every ownership read goes through `_mount_loopback_port`, which reads one handler by its path, so the gateway's mount is never mistaken for the daemon's root.

**Not:** ACL or policy changes, Funnel enablement, or browser permission; `is_tailscale_ip` lives in `http_origin_policy.py`, which the Host allowlist needs without this module's subprocess machinery.

### `windows_firewall.py`

Windows-only, frozen-build-gated Defender Firewall inspect and repair for the tailnet listener: the tailnet-scope sufficiency check (`100.64.0.0/10`), the pure `interpret_inspection`, the PowerShell inspect, repair, and elevation script builders, and the injectable runner.
Each takes an optional `gateway_port`, the terminal gateway's port while it is enabled, which the inspection judges beside the daemon's and the repair admits in the same rule.

**Not:** non-Windows and source-build behavior (`firewall_supported` gates it off), any rule not owned by swe-mux's own program path, or the phone's own firewall.

### `update_check.py`

The release update check, in three layers.
The pure PEP 440 comparison (`parse_version`, `compare_versions`, `is_newer`), which returns "cannot tell" rather than an order when a version does not parse.
The schema-gated `parse_manifest` and `parse_github_release` reductions, which refuse an unrecognized `schema` before reading a field.
And `UpdateChecker`, which owns the daily interval persisted in `<data_dir>/update-check.json`, the bounded cookie-free fetch, the GitHub Releases fallback, per-version dismissal, and the snapshot the route serves.
It is the **only** module that reaches the network on swe-mux's own behalf.
`update_check_enabled` gates it, and off means no request is made at all - which `tests/test_update_check.py` proves by counting fetches.

**Not:** downloading, hash-verifying, staging, or installing anything (`update_install.py`); raising on any path; blocking startup - the loop is supervised as `update-check` and takes its first look 60s in.
It parses the manifest's `artifacts` for that module but neither persists nor serves them: a stored hash is a claim about bytes nobody is holding, and the release workflow re-uploads with `--clobber`.

### `update_install.py`

The in-app updater, in seven steps.
Install-kind detection: `sys.frozen` plus the executable's own directory, never the presence of a `dist/` beside a checkout.
A frozen install is further `checkout`, `installer` (read from the Windows installer's uninstall key), or `portable`.
The release-artifact naming contract lives here too (`release_archive_name`, `release_file_manifest_name`, `release_bundle_metadata_name`, `release_installer_name`, `release_platform_tag`).
Then the plan (`plan`): the manifest and the two small hashed sidecars, answered before any download as the mode the release needs, whether that ends sessions, and the delta.
Then the streaming bounded download hashed as it arrives, and the promotion of a `.part` file only on a matching digest.
Then the supervisor gate (`_supervisor_verdict`), which answers `swap` or `replace` and the consent refusal that stands until `accept_supervisor_update`, and offers a newer supervisor revision on the running protocol (`update_available`) that only `with_supervisor_update` installs; `running_supervisor_revision` reads the running one's from `supervisor.json`, 0 when it predates revisions.
Then the applier's extraction from the archive's own `swe-mux-cli/` (`prepare_applier`, falling back to the installed client).
Then the handoff to `swemux update-apply` through `redeploy_launch.spawn_applier`, announced to every client as `daemon_redeploy_started` with `kind: "update"` and the mode.
Its refusal vocabulary is closed and durable in `<data_dir>/update-install.json`, because the daemon does not survive the swap it starts.
Every phase transition is logged with the attempt's `install_id` and persisted at the moment of decision.

It also previews the delta: it fetches the release's sidecar `files.json`, verifies it against `version.json` like any other artifact, and records how many files and bytes of the incoming bundle this machine already has.
That preview is advisory and nothing branches on it - the swap recomputes the identical plan from the copy inside the archive - and every way it can fail leaves the install proceeding exactly as it did before it existed.

**Not:** the swap (`bundle_apply.py`), the archive's shape rules or extraction (`bundle_archive.py`), what a bundle claims about itself (`bundle_metadata.py`), or which files a delta writes (`bundle_manifest.py` / `bundle_stage.py`).
Nor the Add/Remove Programs write after a healthy swap (`install_location.record_installed_version`, called by the applier), or the decision that an update exists at all (`update_check.py`).
It never replaces the PTY supervisor without consent: that reaps every live session, so a release needing it is refused with `consent: "supervisor_update"` and installed in replace mode only when the request says that was understood.

### `frontend_overlay.py`

The hash-verified `static/` overlay a daemon may serve in place of its bundled tree, so a UI fix reaches a frozen desktop app without a bundle swap (10.9 MiB against ~370 MB).
Owns the manifest (`overlay.json`: `requires_backend`, a SHA-256 per file, a `tree_digest` over that set), verification, the compatibility pin, the content-addressed tree store under `<data_dir>/frontend-overlay/`, the install paths (local directory, local zip, verified download), and the revert.
Resolution is called once from `create_app`, which is the seam: `FRONTEND_DIR` is read by four places inside `create_app` and three route modules, and teaching each of them about overlays would be six things to keep in agreement instead of one.
An explicit `frontend_dir` argument still wins outright.

Three rules the design rests on, each measured or argued rather than assumed.
**Verification runs at every start** - 101 files, 23.05 MiB, 70-91 ms measured 2026-08-29 - so there is no case for a cheaper stat-and-mtime signature, which this repository has already been burned by twice at 15.625 ms timer granularity.
**The pin has two halves, both exact equality, both checked before anything is hashed** (0.5 ms on the post-update start that refuses, against ~90 ms for a full pass).
`requires_backend` gives the rule "an app update always supersedes an overlay"; `requires_api`, a digest over the route table, is what catches a frontend built against endpoints this daemon does not serve - which `__version__` structurally cannot, because the frozen app is rebuilt from a checkout that moves per commit while the version moves per release.
`route_table_digest` takes `(method, path)` pairs rather than importing `routes`, because `routes/frontend.py` imports this module and a module-level import back would be a cycle; `daemon_api_digest()` is the lazy convenience and `create_app` computes it once per start.
**Every failure resolves to the bundled tree with a reason** and nothing raises: a bad overlay is a stale frontend and a `WARNING`, never a daemon that will not start.

Two shape decisions worth knowing.
Trees are content-addressed (`trees/<tree_digest>/`) and an install never overwrites one.
On Windows a directory the daemon is serving cannot be renamed or removed, so the obvious `active/`-swapped-in-place design would have had the daemon holding exactly the thing an install must move; pruning is best-effort for the same reason.
Precompressed `.gz` sidecars are *derived*, not payload, because the daemon writes them into whatever tree it serves.
So verification accepts one class of unlisted file - a `.gz` whose plain sibling is listed and whose gzip trailer records that sibling's current CRC-32 and length (`build_support.sidecar_is_current`) - and refuses every other one, which is what keeps the tree closed rather than mostly-specified.

**Not:** `update_install.py`'s release path, which it deliberately does not share - a shared archive abstraction is worth building later from two implementations rather than invented across a live seam.
Nor minting a compatibility pin for a payload that arrived without a manifest, anything to do with `dist/swe-mux-supervisor/`, or applying an install or a revert to the running process, which binds its static routes at construction and therefore needs a daemon restart.

### `bundle_metadata.py` / `bundle_archive.py`

What a built bundle says about itself (`bundle.json`: schema, version, `supervisor_protocol`, platform, build stamp) and the rules for reading a release archive.
Split from the updater because two processes need them - the daemon interrogates the archive before deciding anything, and the redeploy script re-validates and extracts it minutes later in its own process, so a rule enforced in only one of them is a rule the other does not have.
An archive is a top-level `swe-mux/` directory, optionally beside `swe-mux-supervisor/` and `swe-mux-cli/` (`ARCHIVE_ROOTS`, the same three the installed layout holds).
The client is the process the swap runs from, and the supervisor is moved only in replace mode.
An absolute path, a drive letter, a `..` segment, a root that is none of those three, or an archive with no `swe-mux/` at all is refused rather than normalized, because a hash proves which file arrived and nothing about what extracting it would write.
`extract_roots` extracts a named subset of those bundles, which is how the applier is unpacked without the rest.
`read_archive_file_manifest` reads the second document an archive carries and is deliberately the *only* reader here that answers `(None, reason)` for everything short of an unreadable archive: missing supervisor metadata risks the operator's fleet and is a refusal, while a missing file manifest costs only the delta.

**Not:** deciding what to do about a mismatch (that is the updater's refusal, with the message an operator can act on).

### `bundle_manifest.py` / `bundle_stage.py`

The per-file hash manifest a release publishes (`files.json`: schema, version, platform, the interpreter and top-level `_internal/` names as observations, and one entry per file with size, SHA-256 and POSIX mode), the plan it makes possible, and the staging that executes one.
An update's dominant cost is Windows image-scanning a tree of files the machine has never seen - the measured reason `APP_HEALTH_TIMEOUT_SECONDS` is 600 rather than 300 - so the quantity minimized is **files touched**, and the mechanism is a hard link: a linked file is the same filesystem object the scanner already has a verdict for, where a copy is a new object with none.
A file is reused only when its SHA-256 equals the incoming manifest's for that path, so the staged tree is byte-for-byte the release by construction, and the whole-archive SHA-256 the updater and `--from-archive` already verify stays the root of all of it because the manifest is a member of the archive that hash covers.
Measured 2026-08-29 over two real consecutive builds of this project: 2874 of 2937 files and 92.3% of 420 MB unchanged, so 63 files and 32.4 MB are written.

**Not:** a delta against a previous release. The manifest describes only the bundle it ships with, names no other version, and is therefore valid for a user updating from anything or from nothing; what gets written is decided by hashing this machine, which is the one source that cannot be stale.
**Not** a refusal, ever: every failure path is "extract the whole archive instead", which is what shipped before, so an unreadable installed tree, a manifest that disagrees with its archive, or a filesystem with no hard links costs the saving and never the install.
And **not** a structural fallback: Phase 21 asked for a full replacement when the Python version or the dependency set moves, and the measurement refuted the reasoning (the same pair removed 101 MB of `playwright/driver` and still shared 92.3% of its bytes), so the trigger is `DELTA_REUSE_FLOOR` on the measured share and those facts are recorded as observations instead.

### `bundle_swap.py`

The gate that keeps short-lived helpers out of the window in which `dist/swe-mux` is being renamed, and the generator for the shims that honour it.
The swap is two renames and the app's own processes are stopped first, so the window looked for years like it belonged to nobody; it does not, because every instrumented Claude session runs `dist/swe-mux/swe-mux.exe -m swe_mux.hook_client <event>` on every hook and those helpers are deliberately *spared* by the stop.
A helper launched between the renames never starts.
One launched just before them can still be inside the PyInstaller bootloader when its directory moves, leaving `sys._MEIPASS` pointing at the directory's former absolute path.
The resulting extension import failure was observed 2026-09-02 as a modal `Failed to execute script 'pyi_rth_multiprocessing' ... No module named '_socket'`; `_socket` is simply the first extension imported by the startup sequence's runtime hooks.

**The consequence is a lost event and not a cosmetic dialog.** `hook_client` spools its durable events when the daemon is down, which is exactly what makes a redeploy safe for a live fleet; a helper that dies in the bootloader never reaches that code, so a `Stop` or a `PermissionRequest` is lost rather than deferred and the session reads as "working" until the 900 s no-evidence alarm.

`hold_bundle_swap` writes `<data_dir>/bundle-swap.hold`, settles for `SETTLE_SECONDS` so bootloaders already in flight can finish starting, and removes it in a `finally`; `packaging/redeploy_desktop.py` holds it across both renames and across the rollback's two.
The settle is enforced against a monotonic deadline, so an early timer wake cannot shorten the bootloader safety window.
`ensure_exec_launcher` writes `<data_dir>/bin/swemux-exec[.cmd]`, which waits while that file exists and then runs its target - a **drop-in for `sys.executable`** rather than a hook-specific entrypoint, so every caller keeps the `-m swe_mux.<helper> ...` argv it already had and only the program in front changes.
The same gate opens each agent shim `launchers._write_shim` writes.
A wedged hold is bounded twice: the shims give up after `WAIT_SECONDS`, and `clear_stale_hold` deletes one older than `STALE_SECONDS`.

**Not** for source installs. `ensure_exec_launcher` returns `None` unless `sys.frozen`, because a virtualenv interpreter is renamed by nothing and gating it would buy a `cmd.exe` per `PreToolUse` for no window; `MUX_HOOK_LAUNCHER` is then simply absent from the session environment and every caller falls back to `sys.executable`.
**Not** the Codex `notify` program, which is the one delivery path left ungated on purpose: Codex spawns it with no shell and appends the notification JSON as a trailing argument, so on Windows the gate's `.cmd` would have to go through `cmd.exe` - the one documented way to corrupt exactly that JSON.
It carries only `agent-turn-complete`, and every durable sibling travels the Codex lifecycle hooks, which are gated.
**Not** a fix that can live inside the bundle: by the time any of our code runs, including a PyInstaller runtime hook, the process is already committed to the `_MEIPASS` the rename is about to invalidate, so the decision has to be made before the executable is launched at all.

### `bundle_apply.py`

The staged swap, lifted out of `packaging/redeploy_desktop.py` so a process with no checkout and no `uv` can run it: the frozen console client's `swemux update-apply`, running from a copy under the data directory that sits outside every tree it renames.
`Layout` derives every path - the three bundles, `.staging`, the `.prev` and `.failed` slots - from one install root, because the same swap now runs against a checkout's `dist/`, the installer's `{app}`, and wherever a portable archive was unpacked.
`apply_archive` verifies and stages (`stage_from_archive`, a delta where the archive supports one) and then `apply_staged` does what the script always did: re-check the bundle holders, stop, rename each bundle to its slot under the bundle-swap hold, relaunch, wait for health, and roll every swapped bundle back if the new app never turns healthy.
`MODE_SWAP` stops with detach intent and never touches the supervisor bundle; `MODE_REPLACE` stops with quit intent (every session ends, then `stop_supervisor` waits the supervisor out and terminates a straggler by its discovery pid) and swaps the supervisor bundle too.
The console client is best effort in both modes - a `swemux` in a terminal holds it open, and the old one keeps working - while the app and, in replace mode, the supervisor are required and roll the run back on failure.
The terminal gateway runs the app's image and survives the daemon's detach on purpose, so `stop_app_processes` spares it from the shell's termination and ends it last with `stop_terminal_gateway` (asked to quit, terminated by identity only if it stays).
`report_terminal_transport` then waits, bounded, for the relaunched daemon's gateway and says which process carries the terminals - a warning when it is not the gateway, never a rollback.
`Outcome` records the mode, version, swapped bundles and that terminal transport in `redeploy-result.json` at the moment of decision; `bounce` is the script's `--skip-build`, which renames nothing and so leaves the gateway running.
The script keeps argument parsing, the build-environment preflight, and the PyInstaller build, and calls in here for everything after the staging tree exists.

**Not:** the download, the hash against the manifest, or the consent gate (`update_install.py`); whether an install *may* run at all (each caller's own preflight); or the registry write after a healthy installer install (`install_location.record_installed_version`, which the CLI command passes as `on_success`).

### `redeploy_launch.py`

How the swap's process gets started, shared by `POST /api/daemon/redeploy` (`spawn_redeploy`: the checkout's script under `uv`) and the updater's handoff (`spawn_applier`: the unpacked console client's `update-apply`, with the data directory as its cwd).
Three things: the source-checkout resolution (`redeploy_source_root`, with `PACKAGE_DIR` anchored on the package rather than counted from a file), the atomically claimed `redeploy.lock` naming the spawned process, and the detached breakaway spawn with the parent-Claude markers scrubbed and the cwd kept out of the install root.

**Not:** whether a redeploy may run - the preconditions differ between the two callers (a bundle-holder scan for one, a supervisor-protocol gate for the other), so each owns its own refusals.

## Operator surfaces

### `prerequisites.py`

The onboarding presence check for Git, Node, npm, uv, and Tailscale, each with what it backs and a next step (`detect_prerequisites`), resolved through `tool_locations.locate_tool` and reported in three states rather than two.

`uv` joined the list on 2026-08-30 because managed integrations shell out to it, and the install steps became per-platform on the same date: they were `winget` and `/download/win` on every host, which is advice a Linux user cannot act on.

**Not:** installing anything, version comparison (that is the harness CLI-drift signal), non-tool prerequisites like the OpenRouter key, or the location search itself (`tool_locations.py`).

### `tool_locations.py`

Where an external tool is on this machine and how that was determined: override, then PATH, then a short table of default install locations.
`refresh_search_path` re-reads the Windows machine and user `Environment` keys into `os.environ["PATH"]` and returns whether anything changed.

The split from `shim_paths.which_real` is the point and must hold.
That function answers "what would run if this daemon spawned this name" and has to keep exact PATH semantics, because a tool that cannot be invoked by name is unusable to something that invokes it by name.
This one answers "does the user have this installed", and equating the two is what reported Git and a connected Tailscale as absent on a clean Windows 11 machine and told the user to install software they already had (2026-08-30, first run on hardware that is not the development host).
`ToolLocation.invocable_by_name` is what keeps a caller that builds an argv honest: it is false for an override and for an off-PATH find, both of which must be spawned by absolute path.

**Not:** a filesystem search (slow, non-deterministic, and able to find a stale copy), resolving agent CLIs or shells, or any spawn.

### `tls_trust.py`

One cached, verifying client `SSLContext` for outbound HTTPS, built from the platform's own certificate verifier via `truststore`, with `certifi` and then the stdlib default as fallbacks.
`trusting_connector()` is the `aiohttp.TCPConnector` every public-internet fetch uses (`voice_models`, `wheel_closure`, `update_check`, `update_install`, the Edge TTS install preflight).

It exists because Windows fetches most roots on demand through CryptoAPI and `ssl.enum_certificates` lists only what has already been fetched, so a clean machine's Python genuinely cannot build a chain that its browser can.

**Not:** a global `truststore.inject_into_ssl()`, deliberately.
That replaces `ssl.SSLContext` process-wide and verifies the peer chain on every socket including a server one, so swe-mux's own HTTPS listener (`tailscale.direct_mobile_voice_tls`), which requests no client certificate, would fail every browser connection with "Peer sent no certificates to verify".
Also not server-side TLS, and never an unverified context - the worst case here is the stdlib default, which is the previous behaviour.

### `doctor.py`

The pure assembly behind `swemux doctor` and `GET /api/diagnostics/doctor`.
`build_doctor_report` turns already-fetched diagnostic payloads into a flat `checks[]` list with per-check status, severity, and remedy plus a machine-readable capability block.
`observation_freshness` projects the fleet's stale, relocated, and sibling-blocked agent sessions from the status fields the state-log exposes.
`hook_ingress_silence` projects instrumented agent sessions **this daemon spawned** that have never reported a lifecycle hook, which is the only fault class here that is total and completely silent: when the harness cannot run the hook command, status detection, history, the prompt queue and approvals all stop while the session keeps looking healthy.

It is narrow on purpose. It reads `hook_channel_watch_since`, which `SessionManager.spawn` sets and adoption and cold restore do not, because a daemon restart resets every surviving session's in-memory hook counter while no hook is owed - flagging those would fire on every healthy session after every reload.

**Not:** fetching anything (the server handler gathers the payloads), any mutation, new detection logic, or printing secrets or terminal or message content.

### `doctor_local.py`

The degraded `swemux doctor` report, run by the CLI when no daemon answers.
It covers the install-integrity faults that stop a daemon starting: where the copy is installed and whether its commands are on `PATH`, the Python floor, `swe_mux.server`'s import graph, the config file, the frontend bundle in the installed package, the data directory, `mux.db`, the configured port, the host PTY backend, the frozen supervisor bundle, and each optional extra.
The two install rows come first, because they are the only faults whose symptom is nothing at all and every later check presupposes the reader found a way to run something.
Prerequisite, harness, and first-use-asset rows are produced by `doctor.py`'s own builders over the same detection functions, so there is one implementation of them rather than two that can disagree.
The asset probes need no daemon even though the route reads them off the live `VoiceService`: `capture_capability()` is an import plus a filesystem read, and both model stores answer from a data directory.
Every check it does not run is emitted as an `unchecked` row naming what is unknown and why - a status that exists because "not measured" is neither healthy nor absent, and collapsing it into either is what turns a degraded report into a confident wrong one.

**Not:** anything reading daemon runtime state (that is what the `unchecked` rows are for), a second copy of a check `doctor.py` already builds, or any write into the data directory beyond a removed temporary file proving it is writable.
Nor a bind test for the port probe - it is a TCP connect, because `SO_REUSEADDR` would let a diagnostic take a port from its owner.
Nor a supervisor-bundle *currency* check: `supervisor_bundle_current()` reports a false stale without PyInstaller, and acting on that answer reaps every live session.

### `cli.py`

The `mux` control surface: config-based URL resolution with `MUX_URL` precedence, stable-id/name/prefix session resolution with ambiguity conflicts, actionable exit codes, human tables with an explicit `--json`, registry-driven harness choices, and the scriptable spawn, ls, kill, resume, reload, and doctor operations routed through the daemon's typed endpoints.
`doctor` is the one command that answers when the daemon does not: an unreachable daemon falls back to `doctor_local`, rendered by the same `_render_doctor`.
Its local-only preamble, `[????]` mark, and `unchecked` tally are each conditioned on a field the daemon payload does not carry, so the bytes that path prints are unchanged.
Its exit code composes the existing two rather than adding a scheme - `1` for a failing local check, `3` for a clean degraded one, never `0`.

`agent` is the CLI's second identity (ROADMAP Phase 23 W2/W3): with `MUX_MCP_URL` and
`MUX_MCP_TOKEN` from the pane environment it authenticates as the calling session against
`/mcp` and passes tool calls through verbatim - `agent tools` lists, `agent call <tool>
key=value|key:=json ... [--input JSON]` calls, results are the tool's own JSON, a typed
refusal exits `1`.
No per-tool subcommand exists on purpose, so adding an MCP tool costs zero CLI work; the
grammar and env refusals are `_agent_env` / `_mcp_rpc` / `_parse_tool_args`, all standard
library, because the frozen CLI bundle's value is its size.
Inside a pane, `request` also stamps `X-Mux-Caller-Session`/`X-Mux-Caller-Token` onto every
operator-route call, which is what lets the daemon's session-acting routes refuse an agent
pane and name the agent surface (`routes/support.py::refuse_agent_session_caller`).

`install-shortcut` is the one subcommand that reaches no daemon, because the person who needs it is the one whose install produced no way to start one.

`install-skill` is the other local one: it writes the embedded agent skill (`skill_install.py`, printed by the top-level `--skill` flag) into the skill roots agent CLIs read.
Global scope prints its plan and writes only under `--yes`; removal takes only files carrying the `managed-by: swe-mux` marker; a policy refusal exits `0` and only a filesystem failure exits `1` (`design/features/agent-skill-delivery.md`).
`skill_install.py` itself imports only `harness` (for the data-home resolvers) plus the standard library, because it is part of the frozen CLI bundle's closure and that bundle's value is its size.

`ui-overlay` exists as a command rather than only as an endpoint for the mirror-image reason: a frontend overlay's own failure mode is a UI that will not load, so its revert must be reachable without one.
`status` and `revert` are the two that matter there; `install` classifies what was typed - an https URL (which then requires `--sha256`), a directory, or an archive - and sends an absolute path, because the daemon resolves it in its own process and a relative one would mean something different there.
It is also the one call that raises `request`'s timeout above the default 10s, since the handler hashes and extracts a whole frontend tree and a client that gave up while the daemon succeeded would report a failure that did not happen.

**Not:** new client-side authorization or business logic, since actions route through the daemon ops; browser presentation actions; or accepting or printing a provider secret.

### `install_location.py`

Where this copy of swe-mux is installed and whether its commands can be reached: the install method (frozen, `uv tool`, `pipx`, virtual environment, system), the launcher directory, the tool-owned shim directory when one of ours is actually in it, and per command both its own path and what the bare name resolves to on `PATH`.
It is the single source for the first-run hint `muxd` prints, `python -m swe_mux --where`, the `install.location` / `install.path` rows in `doctor_local.py`, and the target `shortcuts.py` points at, so the four cannot disagree about one filesystem.
Every input is an argument with a live default - platform, `PATH`, scripts directory, environment, and the existence probe - so a Windows layout is described and asserted from any host.
`extra_install_command` is the other thing it answers, added 2026-08-28: the command that adds an optional extra to *this* copy.
Every diagnostic used to say `uv sync --extra <name>`, which needs a `pyproject.toml` and a `uv.lock` beside it - so the one audience most likely to read it, somebody who installed from PyPI and is looking at a capability that is simply not there, could not run it at all, and a remedy that cannot be run ends the search instead of continuing it.
`source_checkout` is what `_detect_kind` cannot answer, because a `uv sync`ed checkout and a `pip install swe-mux` into a virtualenv are both `INSTALL_VENV` and take opposite advice; it is decided by layout (`<root>/src/swe_mux` beside a `pyproject.toml`), which is the only thing that actually differs.

**Not:** changing anything, probing whether swe-mux *works*, or collapsing "the launcher is absent" into "the launcher is unreachable", which are different faults with different fixes.
Nor reporting an install that shipped no commands as reachable: `all()` over an empty set is vacuously true and would answer the question backwards.

### `shortcuts.py`

Windows Start Menu, Desktop, and `shell:startup` shell links for the desktop app, created and removed by `swemux install-shortcut` - the thing a wheel structurally cannot do, since `pip` and `uv` have no post-install hook.
Known-folder destinations through `SHGetKnownFolderPath`, because a redirected Desktop makes `%USERPROFILE%\Desktop` the wrong directory and a link written there is invisible.
`.lnk` authoring goes through PowerShell's `WScript.Shell`, so no dependency is added to reach the COM object.
The plan and the script builder are pure with an injectable runner, and the write is idempotent, reporting `created`/`updated`/`unchanged`/`removed`/`absent`/`failed` per slot with its absolute path, also appended to the lifecycle ledger.
The icon is rendered once from `desktop.create_tray_image` into `<data_dir>/icons/`, because `packaging/swe-mux.ico` is build output under `packaging/` and the wheel carries no `.ico` at all; a frozen bundle uses index 0 of its own executable instead.

**Not:** a POSIX equivalent - it reports unsupported with the reason and writes nothing rather than failing obscurely - and not deciding where swe-mux is installed, which is `install_location.py`'s answer.
