# Backend: background-work and process rules

Index: `../packages.md`.
Investigation procedure: `../../../development/PERFORMANCE_RUNBOOK.md`.

Rules every daemon worker, poller, and subprocess obeys.
Each one exists because of a measured failure; the measurements are kept because they are what stops the failure being reintroduced.

## Loop supervision

Blocking ConPTY creation, filesystem scans, Git probes, and SQLite work stay off the asyncio event loop.

**Every long-lived loop is supervised.**
A bare `while True:` dies permanently on its first uncaught exception, with no log at failure time, no restart, and no health signal.
This daemon is designed to run for weeks behind the PTY supervisor, so that is not a degradation but a feature that silently stops.

Two layers are required, both in `background_tasks.py`:

- Wrap the *iteration* in `background.iteration(name)`, so a transient fault costs one cycle and is attributed.
- Start the *loop* with `background.start(name, factory)`, so anything that escapes anyway is restarted with capped backoff.
  `factory` must be a factory, not an already-created coroutine.

Health is surfaced at `GET /api/diagnostics/background`; a new loop that appears there with `running: false` is the diagnostic that used to be missing.
`tests/test_background_tasks.py` sweeps the source for unguarded `while True:` and fails on any new one.
A loop that genuinely should not join the registry - scoped to a single connection or session, or already guarded in place - opts out with an inline `# unsupervised-loop-ok: <reason>` marker, so the exemption is reviewable where it lives instead of in a list that quietly grows.

**Housekeeping waits for a drowning loop; nothing a person is waiting on does.**
A new loop whose work can run late without anyone noticing (retention, rollups, sweeps, polls of things that change slowly) sleeps through `background.pace(name, cadence, deferrable=True)` instead of `asyncio.sleep`, so it stretches its cadence, bounded, while the event loop has recently lagged.
A loop that ticks often and decides inside the tick what is due defers only the deferrable part, with `background.defer(...)`, as the Git monitor does for its safety sweeps but never for a change its watch reported.
Do not mark a loop deferrable if its lateness is itself the harm; `NEVER_DEFERRABLE` names those, and `pace` ignores `deferrable=True` for them.

The lifecycle heartbeat is supervised for a sharper reason than the rest: its death is indistinguishable from the daemon's.
One failed write used to end it silently, after which the daemon kept running normally while every later start reported it as "died without a clean shutdown" - a false forensic that sends the next investigation after a crash that never happened.

## Pollers and watchers

Every poller and scan has an explicit bound, a cancellation or stop path, a freshness contract, and an unavailable result.
Optional integrations cannot make terminal operations fail.

A `stat()` in a polling watcher belongs inside the try.
Editors save by delete-and-rename, so `exists()` and `stat()` genuinely disagree; treat the failure as "unchanged".

### The PTY reader polls by choice, and its cadence follows the session

`pty.read()` is called nonblocking, because `blocking=True` parks the reader thread somewhere neither `_stop` nor a dead child can reach it.
A single fixed interval then serves two opposite cases badly: while output flows it is pure added latency on every chunk, and while a session sits at its prompt it is a wakeup per interval, per session, forever.

`read_poll_interval` grades it by time since the last read *or write* (`_last_io_at`) across an active window, the previous fixed 10 ms, and a deep-idle interval reached only after seconds of silence.
`write()` arms the active window deliberately: a keystroke's echo is the one latency a human is timing, and a session quiet at its prompt is exactly the one whose reader would otherwise be sitting on the slowest rung.
The ladder only ever slows down, and never below what the fixed interval already gave a session that was doing anything.

**Re-tiering alone is not enough, and shipping it alone was a regression.**
Choosing the next interval does nothing about the one already running, so a keystroke arriving mid-sleep still waited it out: measured end to end at 30 ms p50 and 40 ms max against a 40 ms rung, worse than the fixed 10 ms it replaced, in exactly the case the ladder exists to improve.
`write()` therefore also sets `_io_wake`, and the reader waits on that event rather than sleeping.
With the wake in place, typed-input latency is independent of the rung entirely: p50 ~16 ms at idle gaps of 0.05 s, 1 s and 6 s alike, where the remaining 16 ms is the rest of the stack.
`tools/pty_latency_bench.py` is what caught this and is what re-checks it.

### The PTY read path must never fabricate end-of-output

A cross-thread handoff that cannot complete is backpressure, and the correct response is to keep waiting while the child is alive.
`b""` reaching the supervisor is checked against `isalive()` before it is believed: the removal path closes a kill-on-close job, so a fabricated exit kills a live agent tree.

PTY attach and input paths never wait for observational event persistence.

Natural root exit captures status before detaching the dead ConPTY from the retained session.
Final output drains through the reader's local handle, and finalization cancels a frozen read after root exit so that local reference cannot leak.
`pty_host.py` also binds pywinpty's daemon-sibling `OpenConsole` helper (or its delayed frozen-build `conhost` replacement) by creation time, and revalidates PID, creation time, executable, and parent before reaping it.
Durable or in-memory scrollback, not an OS pseudoconsole reference, supplies ended-session replay.

Frozen Windows startup may surface pywinpty's private `pyo3_runtime.PanicException` once with `ERROR_SEM_NOT_FOUND`.
`pty_host.py` retries only that exact allocation panic, with a strict bound; other `BaseException` values retain normal control-flow semantics.

## Sampling cost

### `asyncio.to_thread` does not make psutil work free

Its Windows calls are C extension calls that hold the GIL, so a long sampling pass in a worker thread starves the event loop just as a blocking call would - it only stops looking like a blocking call.
`processes.py` once rebuilt every `psutil.Process` and re-read every `cmdline()` on each 5-second tick, costing ~930-1110 ms per pass.
The observable symptom was terminal keystrokes lagging and then arriving in a burst, plus a daemon that idled at 15-19% CPU.

The rule for any periodic psutil work: take **one** system-wide snapshot per pass (`_ppid_map()`, not `children(recursive=True)` per root), cache process handles across passes, and re-read only attributes that actually change per tick - never name, command line, or creation time.

### Stall diagnostics must not block or crash the daemon

`stall_watchdog.py` samples with `sys._current_frames()` on a Python thread, holding owned frame references rather than reading changing interpreter frames from a native watchdog.
The event loop publishes a timestamp only; it never creates or joins a diagnostic thread, acquires a diagnostic lock, or writes a trace.
Sampling requires the GIL, so a native GIL-held stall may have no stack sample.
Canary starvation records the coverage gap, and desktop-owned recovery remains independent of the daemon's GIL.
The sampler rotates its bounded trace even during a persistent stall; explanations retain the existing log and telemetry contracts.
Automatic `faulthandler.dump_traceback_later()` is forbidden; the ordinary fatal-crash handler remains enabled.
Recovery, process identity, and session-protection contracts: `../../../design/features/daemon-resilience.md`.

### Every executor is an `AccountedThreadPoolExecutor`, and every blocking wait for work says so

A stall's CPU is attributed to the callable that used it only for work run on an accounted executor (`executor_accounting.py`); work on a bare `ThreadPoolExecutor` reads as an anonymous thread burning CPU.
Construct `AccountedThreadPoolExecutor`; `tests/test_executor_accounting.py` fails on a bare one.
A submission wrapper whose real work is an argument registers itself with `register_wrapper`, as `run_sqlite_operation` does, or every call through it shares one label.
A long-lived thread that blocks waiting for work wraps the wait in `parked_threads.parked(reason)`, so a stall report counts it as parked instead of listing it as busy.

### Long work never holds the shared pool, and liveness never waits on it

`asyncio.to_thread` and `run_in_executor(None, ...)` submit to one pool for the whole daemon (`mux-default`, 32 workers, constructed `shared=True` in `__main__.py`), so every caller competes for every worker.
That is right for short calls - a `stat`, a small read, a query - and wrong for anything that can run for minutes or be asked for many times at once.
On 2026-10-18 one graveyard purge per worktree removal took all 32 workers for minutes, and everything else in the daemon that used `to_thread` queued behind deletions it had nothing to do with.
So:

- Bulk or unbounded work runs on a thread or a pool of its own, sized for the work, with requests coalesced where repeats are redundant.
  `worktree_graveyard.GraveyardPurger` is the pattern: one thread, at most one pass running and one waiting per graveyard.
- A signal that says the daemon is alive never awaits the shared pool, because a full pool would make a busy daemon read as a dead one.
  The lifecycle heartbeat writes on its own one-thread executor (`mux-heartbeat`).
  Health's build-id read refreshes on another (`mux-ui-build`) and answers with the last reading after a quarter second.
  The background-diagnostics snapshot of the executors runs on a third (`mux-diagnostics`), so the report on a full pool is not queued in it.
- A dedicated thread doing GIL-heavy work stays at normal priority.
  Lowering it lets the OS deschedule it while it holds the GIL, and the event loop then waits for a thread that is not running - a priority inversion that turns a cheap thread into a stall.
  Measured on the purger's work, one normal-priority deletion thread costs the loop's small requests 0.5 ms to 0.7 ms at p50, while 32 concurrent ones cost 137 ms spikes.

`executor_accounting.SaturationMonitor` makes a breach visible rather than preventing it: it logs `executor_saturated` while any pool has every worker busy and an item waiting five seconds, and `executor_item_long_running` for any item that holds a shared worker for a minute (`development/PERFORMANCE_RUNBOOK.md` § Executor saturation).

### A subprocess is spawned on the spawn loop, never on the daemon's

asyncio spawns a child synchronously on the loop that asks: the Windows proactor transport calls `CreateProcess` inside its constructor, and the POSIX fork-and-exec is the same shape.
On 2026-09-02 the watchdog caught the daemon's loop inside that call for 23.5 s while a `cargo test` saturated the disk the `git` image lives on, and every terminal waited behind one `git status`.
`CreateProcess` releases the GIL, so the same call on another thread costs the loop nothing - but asyncio's public API offers no way to move only the spawn, because the transport owns the `Popen`.
`bounded_subprocess.run_bounded` therefore runs the whole bounded command on `_SpawnLoop`, one event loop on its own thread, and the caller's loop only awaits a future: output observers are marshalled back to the caller's loop in order, the caller's context (request correlation) is carried across with the task, and cancelling the caller cancels the run over there, which is what reaps the tree.
The daemon stops that loop at teardown after every service that could still spawn on it.
The raw `asyncio.create_subprocess_exec` sites that remain are `provider_accounts.py` and `mcp_tools.py`, the Codex app-server, which holds stdin open and must stay raw.
`provider_accounts.py` runs its pipe protocol through `bounded_subprocess.run_background_protocol` on the background spawn loop.
The RPC owns the response deadlines and process tree cleanup, including cancellation.
`tailscale.py`, `windows_firewall.py`, `meta_hooks.py` and `git_projects.py` now go through `run_bounded`, so a one-shot command anywhere else in the daemon has no reason to spawn on its own loop.
There are two lanes, each a loop on its own thread: `LANE_BACKGROUND` for pollers, and `LANE_INTERACTIVE` for a command a person is waiting on - the git mutations in `git_operations.py` and the queries in `git_review.py` - because a spawn the kernel is holding blocks every spawn queued behind it on the same loop, and a Land or a commit must not sit behind a monitor sweep.
A query whose output would exceed its cap is refused as `too_large` rather than handed on clipped, because every caller parses what comes back and a clipped `worktree list` parses into something confidently wrong.

### A served-tree stat is answered from the last reading

`ui_build.ui_build_id_cached` is what a request handler asks for the served frontend's identity; `read_ui_build_id` is the synchronous stat-and-parse behind it and is for threads and the doctor.
The health endpoint is polled every few seconds by the tray, the stall banner and every open tab, and the same morning's dumps showed its `index.html` stat holding the loop for up to 15 s, thirteen times.
The reading is trusted for `UI_BUILD_FRESH_SECONDS` and refreshed after that on a one-thread executor of its own, with concurrent refreshes sharing one; a redeploy or an overlay install restarts the daemon, so the staleness is never visible.
A refresh that has not answered within `UI_BUILD_WAIT_SECONDS` (0.25 s) is left running and the caller gets the last reading, so a slow disk can delay the next reading but never the health answer.

### The fleet runs below the daemon, and only ever gets lowered

`process_priority.py` holds every session-owned process at or below `session_process_priority` (below normal by default) and raises the daemon once to `daemon_process_priority` (above normal by default).
The spawn path lowers a new root so its tree inherits the class; the process inspector's pass lowers anything the root already had, anything adopted from a previous daemon, and anything a child raised itself to, at the cost of one `GetPriorityClass` per process per pass.
It never raises a session process, so an agent that put its own gate at idle keeps it there.
The supervisor stays at normal on purpose: a session root inherits the supervisor's class at spawn, and at normal the supervisor already beats a below-normal fleet.
I/O priority is untouched, because Windows' background I/O class is far harsher than one CPU step.

Inside the daemon the same contest is for the GIL rather than a core: every time the event loop releases it around a system call it can wait up to the switch interval to win it back while a worker thread is runnable.
`gil_switch_interval_ms` sets that interval for the daemon (`gil_switch.py`), at start and live on change, and `/api/diagnostics/background` reports the value in force.
It lives outside `timer_resolution.py` on purpose: that module is in the supervisor's hash-gated source closure, so a change there would force the session-reaping supervisor update, and the supervisor keeps CPython's default.
Both knobs are no-ops on an idle host; they decide who waits when the host is saturated, which is the condition under which the person at the keyboard was losing.

### `Process.ppid()` is that same snapshot, and `oneshot()` does not cache it

On Windows psutil implements it as `ppid_map()[pid]`, rebuilding the whole parent table per call, and it carries no `@memoize_when_activated` unlike the `name`, `cmdline`, and `memory_info` calls beside it in the same `oneshot()` block.
One unguarded call site in `_revalidate_unseen` therefore made every sampling pass O(processes²): measured 2026-08-05 with py-spy against the live daemon it was **45.2% of all samples**, with `processes.py` the outermost module for 50.1% and the daemon holding 22.6% of a core at rest.

`_refresh_tree` already builds the full table for the pass, so `_parents` is the only permitted source of a parent pid; `ppid()` is a fallback for a pid younger than that refresh and nothing else.
Iteration-count health could never have shown this: `process-inspector` ticks about every 6.5 s, making it one of the *least* frequent loops in the daemon.

### Tuning a wait below the OS timer tick is not tuning

Windows expires waitable timers on a global ~15.625 ms boundary, so `threading.Event.wait(0.0005)` and `asyncio.sleep(0.0005)` both cost ~15.6 ms, and a 40 ms wait rounds *up* to 46.6 ms.
That silently defeated the PTY reader's three-rung poll ladder: every rung resolved to the same value, and the rung meant to be cheapest cost exactly as much as the idle one.

`timer_resolution.raise_timer_resolution()` is therefore called before the event loop in the daemon and before any reader starts in the supervisor.
Since Windows 10 2004 `timeBeginPeriod` is per-process, so this asks for a sharper timer for swe-mux and leaves the rest of the system alone.
Measured end-to-end keystroke-to-echo across the full websocket, daemon, supervisor, and ConPTY path: **p50 16.3 ms to 2.35 ms, min 15.65 ms to 2.03 ms, max 17.1 ms to 6.4 ms**.
`time.sleep` was never affected, because CPython already backs it with a high-resolution timer on Windows; only the primitives this code waits on were.
Anything measuring latency must read the *effective* period from `timer_resolution.effective_period_seconds()` rather than assuming either value, or it reports the scheduler as congestion at 15.6 ms and dismisses real stalls as noise at 1 ms.

### Directory walks read mtime from the walk, not from a second syscall

Windows fills a `DirEntry`'s stat fields during enumeration, so `os.scandir` answers for free what `Path.glob` plus `path.stat()` pays a syscall per file to re-fetch.
Codex rollout discovery (`adapters/codex.py`) walks a tree that mux never prunes, on a 2 s switch-watch tick, and it runs **synchronously on the event loop**: measured against 1,314 rollouts in 158 directories, 35.8 ms to 7.5 ms (4.8x), turning a recurring daemon-wide stall into a much shorter one.

That tree cannot be pruned by directory name to go faster, because `codex resume` appends to the original rollout and a file under an old date routinely holds the newest mtime.
The walk is cached whole for that window rather than sliced to the newest few, because locating a *known* conversation (`transcript_path`) matches on the file name and would otherwise pay a second walk.
The walk has run in a worker since `TranscriptScanCache`, and since 2026-10-12 it keeps each rollout's `(creation time, size)` (POSIX: device and inode) as a hint for `rollout_identity`, which reads a rollout's `session_meta` header once per file instance and answers later lookups from memory without a syscall.
Measured on 2,497 rollouts: the 20 header reads a search used to repeat cost 2.1 ms, the cached lookups 0.009 ms.
A rollout only ever grows, so a size that shrank or a different creation time is a different file and is read again.
Expensive-but-honest metrics such as unique set size are opt-in per request, never on the cadence.

## Git

**A monitor must not mutate what it monitors: every read-only Git call passes `READ_ONLY_GIT_OPTIONS` (`git_readonly.py`), which is `--no-optional-locks -c diff.autoRefreshIndex=false`.**
`git status` and `git diff` refresh the index and *write it back* whenever a tracked file's mtime has moved, taking `.git/index.lock` to do so.
In a repository where agents are editing files that is every poll, so a 5-second read of the branch name was writing to the user's repository and contending with the agents it was watching.

Verified 2026-08-05 by touching a tracked file and comparing `.git/index` mtime across both forms: plain `status` rewrote it, `--no-optional-locks status` did not, with byte-identical output.
Effect on `git-monitor`, measured over 133 polls before and after: p50 321 ms to 73 ms, **p95 4,415 ms to 83 ms**, worst 5,629 ms to 169 ms, `busy_share` 9.1% to 1.5%.

`--no-optional-locks` covers `status` only.
Porcelain `diff`, which every diffstat runs, still refreshes a stat-dirty index (`diff.autoRefreshIndex`, on by default) and takes `index.lock` *before* that refresh, a stat of every tracked file.
Measured 2026-10-13 in a scratch repository with one stat-dirty and one edited file: `--no-optional-locks diff --numstat HEAD` rewrote `.git/index`, adding `-c diff.autoRefreshIndex=false` did not, and the numstat output was identical.
The same day the monitor's 4-second HEAD diffstat of a checkout with a 17 MB index timed out one second after creating `index.lock`; the killed `git` left the lock empty, and every Git write in that repository failed for hours until a person moved it.
That repository had stranded its lock at least seven times in a month.

The failure mode these options remove is worse than the waste: a write in flight when `git` is killed, by its timeout or by a daemon restart, strands `index.lock`, which blocks *every* Git operation in that repository for every agent until someone removes it by hand.
The options are global and must precede the subcommand; `tests/test_git_phase4.py` pins both facts and reproduces the diff write against a real repository, with a control that proves the probe can see it.

## Session identity

Interactive readiness and durable registration are distinct.
Once a ConPTY is usable, publish the in-memory session and return, then serialize history registration behind it.

Keep root-process identity separate from active nested-agent identity.
Promotion is a `shell → agent` transition, matching demotion returns only that promoted shell, and every transcript candidate is checked against other live native and path claims.
Supervisor snapshots mirror mutable observation state, not authority: adoption reasserts immutable spawn identity, repairs legacy conflicts, and quarantines any history run proven to contain sibling evidence.

Conversation identity is a third axis beneath both.
An in-CLI `/clear` or `/new` keeps the PTY and the root identity while replacing the provider conversation, so it is a **new agent run** (`_apply_conversation_rollover`), never an in-place rekey.

Stop the observer before rewriting that identity.
It re-derives `native_session_id` from the file it is tailing at the top of every loop, so a cancellation that has not landed will put the retired id back.
The observer's own switch path applies the rollover in place for the same reason: calling the public entry point would cancel the caller.

Adoption treats `agent_run_id != session id` on a root agent as corruption.
`agent_run_seq > 0` is the marker that exempts a legitimately rolled run - but not one whose conversation a sibling's root identity claims, since that roll is itself corruption and is repaired back to the spawn anchor.
Backends whose CLI reports rollovers over the hook ingress (`reports_conversation_rollover`: Claude) never take the transcript-switch heuristic.
`agent_lifecycle_id` only moves on CLI-confirmed rollovers, which is what makes it the heal target for the state watchdog's live identity sweep (`_reconcile_identity_collisions`): no two live sessions may claim one `(backend, native_id)`, and a Claude session provably off its own conversation is rebound to its anchor.

## Project identity

Once a route has resolved an explicit Project, Project-resource helpers must receive that canonical identity: `_registered_identity(project)` into the `project=` keyword on `read_note`, `write_note`, `initialize_note`, `read_project_config`, `write_project_config`, and the observation helpers.
Git discovery answers "which worktree contains this path", which is the wrong question once the owner is known: a Project registered *inside* a larger worktree resolves to the enclosing toplevel, and every derived path - notes, config, observations - lands in the wrong Project.
`git_projects.rebase_identity` re-anchors the root and scope while keeping repository-group metadata describing the real worktree.

## Task subprocesses

A one-shot Project Action spawns its target directly under the supervisor's ConPTY: the shell for a `shell` step, and the PATH-resolved program (or `%COMSPEC%` for a `.cmd`/`.bat` shim) for a `process` step.

**No swe-mux executable may appear in a task's process tree.**
One did once (`swe-mux-action.exe`, built into `dist/swe-mux`), and a live task terminal then held that directory open and blocked the redeploy swap.
Exit code zero maps to completed or exited; nonzero remains crashed and observable.

Step `cwd` and `env` travel as spawn-request fields, not as an encoded argv payload.
A relaunch replays them from the record (`spawn_cwd`, `spawn_env`), because neither is recoverable from the argv alone.

Windowed builds must route only allowlisted internal module entrypoints through `desktop.py`.
Daemon-owned maintenance subprocesses use `subprocess_flags.py`, while interactive commands remain under ConPTY, so suppressing console flashes never suppresses terminal output.

## The supervisor contract

The PTY supervisor (`supervisor.py`) cannot be hot-updated without killing every live session, so volatile code belongs in the daemon.

In supervisor mode the daemon must never assign a supervised PID to a daemon-held Job handle, which would reap agents on daemon exit; nested per-session Jobs are created supervisor-side.
Shutdown intent comes from outside the daemon: quit reaps through `reap_all_and_exit`, and detach only flushes mirrored session metadata.

Because those per-session Jobs live supervisor-side, anything the daemon needs to know about Job membership must come over the wire (`job_pids`, consumed by process attribution).
**A new supervisor message must not bump `PROTOCOL_VERSION` unless the wire format genuinely changed.**
A mismatch stops a new daemon from driving the already-running supervisor, and the only way to update the supervisor is to kill every live session.
Add the message, let an older supervisor answer "unknown message type", and degrade on the daemon side.
`spawn_status` is the current example: it exists so a daemon whose spawn reply was lost can learn the true outcome instead of guessing, and against a supervisor that predates it the daemon keeps its previous behaviour and logs the ambiguity.

**A new swe-mux process talks over `framed_ipc`, never `multiprocessing`** (`development/archive/DAEMON_LOAD_ISOLATION.md` item 18).
`multiprocessing` is unsafe in the frozen app: no entry point calls `freeze_support()`, and a spawned child would land in the desktop argument parser.
A process is a frozen entry flag plus a `FramedServer`/`connect` pair on loopback with a fresh `new_token()`, and bulk bytes go in the payload, because every header is decoded as JSON on the receiving loop.

**Work that moves into the worker process keeps a daemon fallback, and never writes `mux.db` from there** (`design/features/worker-process.md`).
`WorkerHost.call` raises `WorkerUnavailable` immediately, and a restarted worker needs its state before serving new work.
The process inspector serves its cached readings until the worker accepts a fresh load and completes a pass.
Never move a failed host scan onto a daemon thread in worker mode, since a single Windows executable lookup can block every Python thread.
The worker is the daemon's own child and must never be spawned to break away: it dies with the daemon, unlike the supervisor.

**The terminal gateway is the opposite on every one of those points, deliberately** (`design/features/terminal-gateway.md`).
It is spawned outside every Job and in a process group or session of its own, outlives the daemon, and is ended only by the daemon's quit intent, a replacement for another build, the hung-gateway rule, or the staged swap - always asked first and terminated by pid and creation time only if it stays.
Nothing measured on the daemon's own loop may end it: a stalled daemon must never kill a healthy gateway, which is the incident shape this whole split exists to end.
A session's terminal lives in exactly one process at a time; moving it retires the old core in the same instant, and the gateway writes a keystroke and accounts it before telling the daemon, so no daemon-side code may write to a gateway-held session's PTY except through the gateway.
Its control protocol grows by capability, as the supervisor's does, and keeps `GATEWAY_PROTOCOL_VERSION` for a change an older gateway cannot be asked to survive.

**Any change to the supervisor's source closure bumps `SUPERVISOR_REVISION`** (`development/archive/DAEMON_LOAD_ISOLATION.md` item 16).
The protocol stays put for a compatible change, so the revision is the only thing that tells an installed copy a better supervisor exists; the updater offers it, and only an explicit `with_supervisor_update` installs it, because that ends every session.
Bump the number in `supervisor.py` and append its `build_desktop.supervisor_content_digest()` to `packaging/supervisor_revisions.json`; `tests/test_supervisor_revision.py` fails with both values spelled out when you forget, and never rewrite an existing pin.
The running supervisor states its revision in `supervisor.json` and in its `hello` reply, and the daemon reports it as `supervisor_link.supervisor_revision`.

`spawn` is idempotent on the session id, and the reservation - created the moment the request is accepted - is the deduplication key.
That matters on the daemon side too: only a `spawn_status` of `unknown` proves nothing was reserved, so it is the one state under which an in-process fallback cannot leave two agents mutating one workspace.

Supervisor teardown quiesces before it reaps: the closing flag goes up, the listener closes, new spawns are refused, in-flight ones are drained and any child born during shutdown is stopped, and only then do the Jobs close.
Closing the reaper Job first orphans anything created a moment later, which is the one failure a reap cannot report.
Client connections are closed before the listener is awaited, because since Python 3.12.1 `Server.wait_closed()` also waits for every connected client, and one client that stayed connected used to hold the reap open for as long as it stayed.

**The supervisor never waits on a client that negotiated `output_gap`** (`development/archive/DAEMON_LOAD_ISOLATION.md` item 12).
Such a connection has an outbox drained by its own writer task, and replies, control frames and output all go through it in order.
Once the outbox holds `OUTPUT_GAP_QUEUE_BYTES` (8 MiB) of output, each session's further output is dropped for that connection and one `gap {sid, position}` frame names where its copy stops; `subscribe` ends the gap, and `pty_exit` is delivered regardless.
Replies are never dropped and do not count toward that cap, so a large `subscribe` reply cannot cause a gap; a client that keeps asking past `REQUEST_PAUSE_QUEUE_BYTES` of unread replies has its own requests paused, and nothing else waits on it.
A connection that does not advertise the capability keeps the old contract, lossless and waited on, because an older daemon cannot recover from a gap - which also means it keeps the coupling: one such client that stops reading stalls each session's fanout and, once the 1,024-chunk reader queue fills, the agent.
The `hello` reply lists `capabilities`, so a client can tell a supervisor that declined from one that predates the list.

A `terminal`-scope connection (item 13, for the terminal gateway) never receives `meta` and may only `subscribe`, `unsubscribe`, `write`, `resize`, `list` and `ping`; it is a guard against a gateway holding session secrets and acting outside its job, not a security boundary, because anything holding the supervisor token could connect with the daemon's scope instead.
`subscribe` honours `since` only together with the `stream` it was taken against, and a byte cursor is meaningful only within one stream: a respawn reuses the session id and restarts positions at its seed.

The frozen supervisor ships as its own bundle (`dist/swe-mux-supervisor`), never inside `dist/swe-mux`, so app rebuilds cannot collide with a running supervisor's image.
Keep the supervisor's import closure inside the hash-gated source list in `packaging/build_desktop.py`; adding an import to `supervisor.py` or `pty_host.py` without updating that list ships a stale bundle.
A module the daemon *also* wants (`nested_job.py` is the one) may be shared only while its own imports are already in the closure - otherwise the daemon's need drags volatile code into the near-frozen half, and every future change to it costs a session reap.

Daemon self-restart (`/api/daemon/restart`) must spawn the successor with `--relaunch-wait` and detach intent.
It is refused without an attached supervisor unless forced, because an unpreserved restart is a session-killing action.
The frozen-app redeploy (`/api/daemon/redeploy`) follows the same authority rule, and must spawn `packaging/redeploy_desktop.py` detached from the daemon's process group and lifetime, because the script stops this very daemon mid-run.
Its cwd is the source root - never inside `dist/` - and the child env is scrubbed of parent-Claude session markers.

## Windows Job objects and process lifetime

Windows Job membership is inherited by every descendant, and the supervisor's per-session Jobs are kill-on-close: anything relaunched from a shell inside a session dies silently when that session is removed.

The session Jobs therefore set `JOB_OBJECT_LIMIT_BREAKAWAY_OK`.
Every relaunch that must outlive sessions - supervisor spawn, daemon successor, tray-to-daemon, the redeploy script and its app relaunch - goes through `subprocess_flags.popen_outside_job`, which requests `CREATE_BREAKAWAY_FROM_JOB` and falls back to a plain spawn if denied on pre-BREAKAWAY_OK Jobs.
`CREATE_NEW_PROCESS_GROUP` does **not** escape a Job; never treat it as detachment.

**Open gap: `BREAKAWAY_OK` is not opt-in for an MSYS2 shell, so a session's Job does not contain what Git Bash starts.**
The Cygwin/MSYS2 runtime adds `CREATE_BREAKAWAY_FROM_JOB` to every child it spawns whenever the Job it sits in permits breakaway (`BREAKAWAY_OK` or `SILENT_BREAKAWAY_OK`).
So every process a Git Bash shell inside a session starts leaves that session's Job and survives its close.
The rule is a Program Compatibility Assistant workaround in `winsup/cygwin/spawn.cc`, still present in Git for Windows' `msys2-runtime` and dropped upstream in Cygwin in 2026.
Claude Code on Windows runs its Bash tool through Git Bash, so this is every command Claude runs: foreground ones end on their own, and background ones (a dev server) outlive the session.
Measured 2026-12-07 on this host with a self-created kill-on-close Job and `bash -c "sh -c 'node ...' &"`, rooted at bash or at a node launcher standing in for `claude.exe` (`libuv` spawn):

| Job flags | `sh.exe` | its native child | after the Job closes |
| --- | --- | --- | --- |
| `KILL_ON_JOB_CLOSE \| BREAKAWAY_OK` (ReaperJob) | in no Job | in some other Job, not ours | both survive |
| `KILL_ON_JOB_CLOSE` only | in our Job | in our Job | nothing survives |

The same day a live studio session showed it end to end: a Claude background `npm run dev` left `sh.exe` (no Job), `node` (npm), `cmd.exe`, `node` (vite) and `esbuild.exe` running after `DELETE`, every native one carrying the dead session's `MUX_SESSION_ID`.
Closing it at the root is a supervisor change, because `win_jobobj.py` and `nested_job.py` are in the hash-gated closure and shipping it reaps every live session.
The change is to create the per-session nested Job without `BREAKAWAY_OK`, which the measurement shows keeps MSYS children inside without breaking their spawns.
The relaunch-from-inside-a-session flows that rely on breakaway then have to move onto a broker already outside every session Job (the daemon's own `POST /api/daemon/redeploy` and restart paths), since `popen_outside_job` would fall back to spawning inside the Job.
Until then, Job membership proves ownership but its absence proves nothing for an MSYS-launched process, and the inherited `MUX_SESSION_ID` (`processes._collect_inherited`) is the only evidence that reaches one.

The daemon, tray, and supervisor each call `win_jobobj.process_in_job()` at startup and leave a loud warning when they find themselves inside a Job - the poisoned-launch breadcrumb.
That same inheritance is what makes Job membership a sound *attribution* source: since only a breakaway leaves the Job, a member is provably the session's even when the parent chain to it has been broken by an intermediate exit (the converse does not hold, per the open gap above).

A Windows process's working directory locks that directory against deletion.
Every long-lived swe-mux process - shell-spawned daemon, self-restart successor, supervisor - must anchor its cwd in the data dir, and the supervisor chdirs itself defensively at startup: a supervisor whose cwd landed inside `dist/` would silently block every session-preserving rebuild even though its own image lives elsewhere.

## Death forensics and logs

Nothing in-process can observe an external TerminateProcess, so death forensics live outside the daemon.
`lifecycle.py` keeps `daemon-heartbeat.json` fresh (~10 s) and marks clean exits with their intent, and the next daemon reports a predecessor whose record has no clean exit and a dead pid.
The tray, which holds the daemon's process handle, ledgers the observed exit code.

Rotating logs are per-process-owned files: `daemon.log`, `access.log`, `supervisor.log`, `worker.log`, and `terminal-gateway.log` via stdlib handlers.
Console redirects (`desktop-daemon.log`, `supervisor-console.log`, `worker-console.log`, `terminal-gateway-console.log`, `daemon-relaunch.log`) stay append-only crash catchers and are never shared with a rotating handler, because the child holds the redirect handle for life and rotation of the same file can never succeed.

## Desktop lifetime

Desktop presentation and daemon lifetime remain separate processes.
Close or minimize hides the WebView; only authenticated loopback Quit stops the daemon.
Never expose shutdown through the ordinary remote-control authority.
