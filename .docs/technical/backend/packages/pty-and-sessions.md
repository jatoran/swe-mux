# Backend: PTY host, supervisor, and sessions

Index: `../packages.md`.
Design: `../../../design/features/sessions.md`, `../../../design/features/session-recovery.md`, `../../../design/features/terminal-input.md`.
Supervisor design record: `../../../development/archive/SESSION_PRESERVING_RELOAD.md`.

Each entry lists what the module owns, then **Not:** what it deliberately does not.

## `supervisor.py`

The standalone PTY supervisor process: ConPTY plus read loop plus authoritative scrollback ownership, spawn-time initial scrollback seeding, the reaper Job, the loopback IPC server, the discovery file, the single-instance mutex, and reap-all teardown.

It must stay small and near-frozen, because it cannot be hot-updated without killing every live session, so volatile code belongs in the daemon.
It imports only `pty_host.py`, `scrollback.py`, `nested_job.py`, and the platform seams those stand on (`host_platform.py`, `pty_backend.py`, `pty_backend_windows.py`, `process_reaper.py`, `win_jobobj.py`).

Three rules the spawn path turns on.

**A session id is the deduplication key, and a reservation exists from the instant a `spawn` is accepted.** A duplicate `spawn` for a reserved or live id returns the first attempt's outcome (marked `deduped`) instead of erroring or starting a second process, and `spawn_status` answers `unknown` / `reserved` / `live` / `exited` for any id.
That query is what a daemon whose spawn reply was lost asks before falling back, and only `unknown` makes falling back safe - the id was never reserved, so nothing can be duplicated.
A *failed* spawn releases the reservation, so a retry really retries rather than being deduplicated against a session that never existed.
Neither addition is gated on `PROTOCOL_VERSION`, for the same reason `job_pids` is not: an older supervisor answers "unknown message type" and the daemon degrades, where a version bump would stop a new daemon driving a running older supervisor and orphan every live session.
A deduplicated spawn deliberately does **not** subscribe the asking connection - registration and the scrollback snapshot are one indivisible step in `subscribe`, and splitting them drops or duplicates the boundary chunk.

**Teardown order is the reap.** A closing flag goes up before the listener closes, new spawns are refused, `_background_tasks` are drained, a spawn that completed anyway during shutdown is stopped explicitly, and only then do the per-session and global Jobs close.
Closing the Job first is what let a child created moments later be assigned to nothing and killed by nothing: a reap that reported success while an agent kept running.
The drain is bounded and overrunning it is logged, because what escapes past the bound is exactly that orphan.

**The two wire directions are bounded differently.** Daemon-inbound frames carry header and payload caps; an unauthenticated connection gets a small header cap, a payload allowance of zero (so `hello` is payload-free by enforcement rather than convention), and a deadline.
The reverse direction is left unbounded on purpose - a legitimate `subscribe` reply carries a whole scrollback buffer, sized by the daemon's `scrollback_bytes`.
A refused or malformed frame closes the connection: the stream is desynced at an unknown offset, so there is nothing to resynchronise to.

**Not:** HTTP composition, SQLite, orchestration, or observation - anything volatile.

## `nested_job.py`

The nested per-session process owner: create a child reaper beneath the daemon-wide one, take ownership of the root pid, and report the outcome as the assignment-string suffix that process forensics read back (`;nested_session_job_assigned`, `;nested_session_job_failed:<error>`).

It never raises - a session whose cleanup is weaker than intended still beats no session - and it never reports ownership it does not have, so a job created but not assigned is closed rather than kept.

It is inside the hash-gated supervisor source closure and imports nothing but `process_reaper`, which was already in that closure, so sharing it did not widen what a supervisor rebuild covers.
That is the property that made the extraction safe: the same six lines had been duplicated near-verbatim in `supervisor.py` and `session.py`, including the strings.

**Not:** deciding *whether* a session should be owned, the daemon-wide reaper's lifetime, or any platform detail (`process_reaper` and the backends own those).

## `supervisor_client.py`

The daemon-side supervisor connection (framing, RPC, output dispatch), the `RemotePtyHost` PtyHost facade, discover-or-spawn, reattachment after a dropped socket, hole recovery, metadata and initial-scrollback transport, and `kill_server`.

Four rules this module exists to keep:

- **Tri-state liveness.**
  `Liveness` is `alive`/`dead`/`unreachable`, and `liveness_of()` reads it from any PtyHost-shaped object (an in-process host is two-state by construction).
  `_alive` is cleared only by a definitive `pty_exit` or a confirmed supervisor death, so `isalive()` ("not dead") never reports a running child as gone because a socket dropped.
  A dropped socket to a live supervisor is reattached by the client itself (same pid only, capped backoff), and a stop asked for in that window is sent when it reattaches - always as a hard stop, because whether exit keys were safe was judged against a screen the reattach no longer shows (`session_end.py`).
- **Dispatching a frame never waits.**
  RPC replies, output, and `pty_exit` for every session share one read loop, so output goes to a per-session staging deque drained by a per-session pump.
  A reply that positions a session (`spawn`, `subscribe`) is applied inside the read loop through `request(on_reply=...)`, before the frames behind it are dispatched; applied when the caller next ran, it would race them.
- **The daemon's ring never disagrees with the supervisor's positions** (`development/archive/DAEMON_LOAD_ISOLATION.md` item 14).
  Each `RemotePtyHost` tracks the supervisor's `stream` and the position at the end of what it took off the wire.
  A supervisor `gap`, or staging outgrowing its budget (that session's scrollback, floor 1 MiB), resubscribes with `since` from where the copy stops; staging used to drop its oldest bytes and carry on with a hole.
  A non-delta answer travels through the output queue as an `OutputReseed`, in order, and `Session.reseed_from_supervisor` adopts it.
  Frames arriving while the resubscribe is outstanding are discarded because its reply carries them, an exit in that window waits for the reply, and recoveries in quick succession back off.
- **Irreversible actions ask first.**
  `spawn_status`/`resolve_spawn_outcome` answer what became of a spawn whose reply was lost, separating "the supervisor says X" from "this supervisor cannot be asked" (`unsupported`) and "the question could not be delivered" (`indeterminate`).
  `_terminate_supervisor` verifies pid creation time against the discovery file's `started_at` plus a supervisor command line for this config, and fails closed.

**Not:** ConPTY creation, the session registry, or the decision of what a lost spawn reply means for a session (`session.py` owns that policy).

## `pty_host.py`

The platform-neutral half of one pseudoterminal session: the reader thread and its graduated poll ladder, output coalescing, the backpressure handoff onto the event loop, `merge_environment`, and the resize, exit-status, and release contracts.

Two rules the reader turns on.

**The end-of-output sentinel waits like a data chunk does.** It is the only signal that a session's output ended, so losing it under a momentarily full queue leaves a phantom-alive session that never emits `pty_exit`, a supervisor that lingers because it still counts a live session, and a pane that never resolves.
It used to give up after two seconds and swallow the exception.
The single bounded case is a deliberate teardown - `stop()`/`release()` set `_stop`, and removing a supervised session cancels its fanout, the only consumer - where waiting would park the reader thread for the life of the process; that drop is logged.

**A swallowed read failure is counted and logged.** `read_errors`, `last_read_error`, and `last_read_error_at` ride the supervisor's session inventory, because the daemon cannot see this reader thread and an alive-but-permanently-silent session is otherwise indistinguishable from an agent that is merely thinking.
The reader still continues past a read error on purpose - a transient failure on a live pseudoterminal is not a reason to end a session - and the log is rate-limited (first occurrence, then one line per interval carrying the counts) so a storm is diagnosable without becoming the storm.

**Not:** how a pseudoterminal is allocated or a child started on it (`pty_backend*`), lifetime ownership (`process_reaper`, `nested_job`), HTTP, SQLite, or layout.

## `scrollback.py`

The byte-exact scrollback ring (append, seed, replay cursoring) shared by daemon sessions and the supervisor.

**Not:** subscribers or persistence.

## `session.py`

The live session registry, immutable root-provider identity, nested promotion and demotion, transcript ownership, spawn and stop, PTY fanout, bounded replay, the interactive versus one-shot exit lifecycle, and supervisor-session adoption and repair.

**A session's two long-lived loops are owned on the way in and drained on the way out.**
`_start_session_task` registers the fanout and the ticker with the discard callback every sibling site already had, and `_mark_ended` ends them through `_drain_session_loops` before the `Session` can lose its last holder.
Ownership alone is not enough, which is what the 48 `Task was destroyed but it is pending!` ERRORs between 2026-08-19 and the D3 soak were: the fanout blocks on `output_queue.get()`, and on every end that did not arrive *as* that queue's end-of-output sentinel (a supervisor that died, an adopted session found dead, a hard `stop()` whose sentinel never came) nothing was ever going to feed it again.
Two ordering rules make the drain safe. It **waits before it cancels** (`SESSION_LOOP_DRAIN_SECONDS`), because the sentinel is queued *behind* the pane's last bytes and cancelling on sight drops them out of the scrollback; and it **excludes the calling task**, because `_mark_ended` runs inside the fanout itself on the ordinary end path.

**Not:** provider transcript parsing, or Project mutation.

Intentional inactivity stays on the terminal-state side of this registry.
`restore_inactive_sessions` rebuilds dead visible entries and completes a stand-down interrupted after its durable intent write.
No inactive entry owns session loops or process resources.

`SessionManager.stop` is the one stop every caller reaches, and it decides how before it acts: `end_decision` (`session_end.py`) answers graceful or hard, a graceful stop types the exit keys through `session_end.type_exit_keys` and waits for the child, and the PTY owner is then asked only for `graceful=False`.
`end_readiness` is the readiness oracle the composition root binds; a manager without one stops everything hard.

## `session_end.py`

Whether a stop may type the harness's exit keys, and typing them when it may (`design/features/sessions.md`, "Ending a session types nothing into a dialog").

- `decide_end_mode(session, readiness=...)` returns an `EndDecision`: graceful only on a `safe` delivery-readiness verdict with no explicit veto (any `awaiting`, `working`/`starting`, a blocking screen class, a shell, a non-local terminal, no oracle), carrying the verdict's `delivery_condition`.
- `type_exit_keys` writes them through `session.terminal.write_when` under that condition, and turns a refusal or a write failure into a hard decision rather than a failed stop.
- `EndDecision.log_fields()` is the structured shape every stop log line and exit event carries.

**Not:** the teardown itself (`SessionManager.stop`, `_mark_ended`), the agent-control wait and timeout (`routes/terminal._end_session_gracefully`), or the PTY owner's kill (`pty_host.PtyHost.stop`, called only with `graceful=False`).

## `session_recovery.py`

The durable session registry (`session_recovery` table, open marker, redaction) plus daemon-side terminal checkpoints: a framed append log and an atomic rebased checkpoint under `<data_dir>/recovery/<sid>/`, a crash-tolerant reader, and retention and orphan sweeps.

**Not:** the supervisor process - the PTY supervisor is the *primary* recovery path and a change there reaps every live session, so nothing here may run in it - nor the session registry or HTTP handlers.

`inactive_at` is explicit retained state rather than an open-row crash signal.
Inactive rows bypass age and cold-count pruning until resume or dismissal.

## `session_attachments.py`

Trusted Project and worktree storage selection, filename normalization, image content classification, the persistent `.swe-mux/attachments/` layout, atomic writes, and per-file and per-session quotas.

**Not:** HTTP multipart parsing, PTY insertion, provider parsing, or retention cleanup.

## `session_media.py`

What a session may store and when it stops being stored: the accepted media types and their magic-byte signatures, the per-session media directory, and the two expiry sweeps (session media at `SESSION_MEDIA_TTL_SECONDS`, Preview screenshots at `PREVIEW_SHOT_TTL_SECONDS`).

Validation is by signature rather than by declared type, because the declared type is the caller's claim.

**Not:** the attachment path (`session_attachments.py`, which is durable and Project-scoped), multipart parsing, or the loops that call the sweeps (`server.py` owns those).

## `terminal_arbitration.py`

Pure multi-device rules for one shared PTY.

- Input-ownership claims: gesture beats passive; passive cannot displace an actively typed-into owner, come from a hidden window, or cross to the leading device class - and does cross from a trailing one when the claimant's class leads.
- Epoch and release bookkeeping.
- The arbitrated geometry: the owner's viewport, else the smallest visible one.

`terminal_core/connection.py` records every decision in the session's bounded claim log and stops answering a connection's repeated passive claims for a second after refusing one.

**Not:** sockets, PTYs, telemetry, or *which* device is in use - `device_presence.py` answers that, `terminal_core` holds the state and applies the decisions.

## `terminal_core/`

One session's terminal, independent of the process hosting it (`development/archive/DAEMON_LOAD_ISOLATION.md` item 24).

- `stream.py` - `TerminalStream`: the retained ring and the replay-prefix parsers (screen mode, bracketed paste, sticky modes), what an attach replays, deltas and resyncs, and the `PtySubscriber` queues every byte fans out to.
- `core.py` - `TerminalCore`: input ownership and the claim log, viewports and the arbitrated geometry, the repaint pulse and the resize-settle scheduler, client-diagnostic rate limits, and the input accounting delivery readiness reads (`input_revision`, the last input's time, the composer estimate).
  It also judges which browser `composer_reading` is current (`composer_screen`): the same stream, at the ring's end, after `additive_input_position` - the ring position at the last write `write_may_add_text` could not rule out - and at the PTY's size; output (`note_output`) and a reseed (`note_stream_reseeded`) retire it.
  It knows the browser sockets it serves (`sockets`, kept by `serve_connection`), and `retire(code, message)` ends its service when another process takes the terminal: a retired core writes and resizes nothing, refuses a socket at the handshake and each message on an attached one, and closes every browser with the code.
- `connection.py` - one browser connection from the 0.25 s attach handshake to detach: replay, the sender with its output credit (`flow.py`), claims, input frames and client frames.
- `host.py` - the only things the core asks of its host: a live `TerminalDescriptor` (state, created and stopping flags, the four harness traits it acts on), the record snapshot and revision, the presence leader, an event sink, the side effects typed input owes, and broadcast.

- `protocol.py` - the terminal gateway's control protocol (item 27): message names, `DescriptorState`, the wire forms of a `WriteCondition` and of a keystroke write, the browser close codes, and the bounds on what a gateway holds for a daemon that is not reading (`design/interfaces.md`).
- `gateway.py` - `GatewayHub`, the gateway's side: a `framed_ipc` server for the daemon, one `GatewaySession` (stream, core, `MirroredDescriptor`, `GatewayTerminalHost`) per session it is sent, `serve` for a browser and `feed_output` for the supervisor's bytes.
  Each session's `state` goes out at most one unacknowledged at a time, and the keystroke writes it carries are numbered so a resend applies once.
- `remote.py` - `RemoteHub` and `RemoteTerminal`, the daemon's side: a mirror that stands on `Session.terminal` where a `TerminalCore` stands in process, answering the same attribute names from what the gateway reports and running the daemon's own `TerminalHost` side effects on each keystroke write.
  The gateway owns the input accounting, ownership, geometry and the current composer reading (carried in `state` as `composer`); the daemon owns what typing means and `pending_submit`, and drops a mirrored reading as soon as its own ring or a write it sent has moved past it.
  `RemoteHub.connect(before_sync=...)` runs the handover between the handshake and the first notice, `ping` and `last_heard` are the liveness reading a hung gateway is judged by, and `RemoteTerminal.hand_back` seeds the in-process core that takes a terminal back (`terminal_placement.py`).

`Session` constructs its core and keeps every attribute it had as a view onto it (`_TerminalView`), so delivery readiness, automation's attended checks and every other reader are unchanged; the per-chunk fanout reaches the stream directly, because a view read costs a lookup on the hottest path in the daemon.
A `RemoteTerminal` keeps the daemon's own stream, so the same views and the fanout work unchanged when the core is in the gateway; only browser attachment moves, which is why "is anyone looking" is `Session.attended` (`attached_connections` on either terminal) rather than the local `subscribers`.
`routes/pty.py` hosts the core in process (`SessionTerminalHost`), and closes a `/pty` upgrade for a session whose terminal is remote with 4012 - after waiting, during the daemon's first gateway connection, to learn which process that is (`GatewayHost.settle`).
The core's mutations of what the daemon mirrors call `on_change` (`note_typed_input`, `note_pointer_input`, `set_terminal_mode`, `record_claim`, geometry, viewports, ownership), which is how the gateway knows a session has something to send; in process it is unset.

`TerminalCore.write` is the daemon's only PTY write (item 25), and `tests/test_pty_single_writer.py` fails on a `pty.write` or `pty.resize` anywhere outside the core and the PTY implementations under it.
`write_when` is the daemon's conditional write, the same awaited call on a `TerminalCore` and on a `RemoteTerminal`, because only the process the keystrokes arrive in can judge a condition.
One writer gives writes from every source a single order, and it is what lets a write carry a `WriteCondition`: the facts a delivery's readiness verdict relied on, checked with nothing able to run between the check and the write.
Those are the input revision, the operator-quiet window, the pending-submit state, and, when the verdict needed a screen reading, that reading's position (`screen_position`); a condition that no longer holds raises `WriteRefused` and writes nothing.
`write_operator_input` is the accounted variant: it writes, then advances `input_revision` and the last input's time.
`last_input_age` reports that time as an age, because a monotonic stamp means nothing in another process.

**Not:** anything of the daemon's own.
`tests/test_terminal_core_boundary.py` imports the package in a fresh interpreter and fails if it loads any `swe_mux` module beyond five leaf modules.
They are `screen_mode`, `scrollback`, `composer_input`, `terminal_arbitration`, and the standard-library-only `framed_ipc` the control protocol rides on.
That is what lets the same core run in the terminal gateway process.

## `console_contention.py`

Who is reading a promoted pane's pseudoconsole: the shell it was spawned as, the agent typed into it, or both.

The pure half is `classify_shell_prompt`, an ordered rule set turning "a shell prompt arrived under a promoted session" into one of three answers - the CLI exited (demote), the CLI is alive so the shell has the console back (report, never demote), or there is no evidence (say nothing).
`agent_orphaned` is separated from plain contention because it names a different repair: the CLI is outside the pane's process tree, so ending the pane will not stop it.
Every measured input is three-valued, and `None` means "not measured" rather than "false" - a failed process walk must neither demote a live agent nor report a dead one as contention.

The measuring half is `probe_console_participants`, a bounded psutil walk from the pane's PTY root answering two questions (is the agent's pid alive, is it still under that root) with the participant list as diagnostic detail.
It is blocking and callers run it on a thread.

**Not:** deciding anything - `session.py` owns the transitions and the standing report, `agent_launcher.py` supplies the pid, and `routes/diagnostics.py` serves the census.
Not a sampler either: nothing polls this, because it answers a yes/no question about two processes and only matters when a prompt arrives or an operator asks.

## `composer_input.py`

A pure estimate of unsent composer text from the bytes written to a PTY: what each write does to it (typed, erased, submitted, discarded), bracketed-paste state carried between writes, and the empty-to-non-empty crossing that is the only reportable event.

Which keys count as a discard is a *parameter* (`clear_keys`) rather than a constant, supplied from `HarnessDescriptor.composer_clear_keys`.
Ctrl+U is a line kill in Claude Code, so a fixed set reads a one-line kill on a four-line draft as "now empty" - the false safe this module exists to avoid.
The declared sequence is matched against the raw frame, since Claude's is itself an escape sequence and the escape stripper would have eaten it.

`newline_keys` is the same shape of parameter, from `HarnessDescriptor.composer_newline`.
ESC+CR is not a control sequence the escape stripper matches, so without naming it the bare CR survived and every composer-newline write classified as a submit - the same false safe, already live through the rail's Markdown divider and code-fence buttons.

It also **builds** an insertion (`composer_insertion`), not only classifies one, so the construction and the reading of these bytes cannot disagree.
The body is a bracketed paste with newlines as CR; a *leading* newline run is lifted out and emitted as `newline_keys` presses ahead of it when the harness declares `paste_leading_newline_submits`, because Codex reads a paste's first newline as Enter and submits whatever the composer held (measured 2026-08-22 against v0.149.0).
`harness.composer_insertion_rules(backend)` resolves the pair, `operator_input.composer_insertion_for` is the daemon's one caller-facing wrapper, and `composerInsertion.ts` is the browser's mirror.

`routes/pty.py` (for the terminal core's typed input) and `operator_input.py` call it wherever `input_revision` is advanced, and `session.py` clears it when a turn opens or the session ends.

It also holds the screen half: `ComposerScreenReading` and `parse_screen_reading` for a browser's `composer_reading` frame, and `merge_screen_readings` for two panes reporting the same position (a draft outranks an empty).
`screen_composer_empty` is the rule delivery readiness decides on - `placeholder` is empty only beside an estimate of zero - and `reanchor_composer` corrects the estimate from a current reading.
`write_may_add_text` is the allowlist the terminal core retires a reading by.
Only keys that erase or move within the line leave it standing: Backspace, Delete, the line and word kills, Left/Right, Home/End, word movement, bare Esc, and focus and mouse reports.
Any write that might have put text in the composer - including `↑`/`↓`, which recall history, and Tab - forces a fresh reading of a screen drawn after it.

## `operator_input.py`

Operator-class input: every write into a terminal that is not a browser keystroke - the HTTP input route, broadcast, voice, approvals, the prompt queue, staged spawn text, and the interrupt and graceful-end operations.
`record_operator_input` writes through the terminal's `write_operator_input` without waiting, then does what such a write owes: the remote-shell submit note, the composer estimate (`note_composer_write`), the interrupt intent, and the `terminal_input` event.
`deliver_operator_input` is the same for a write carrying a `WriteCondition` - the prompt queue's - and is awaited, since in the gateway the verdict is the gateway's to give.
`session_accepts_input` is the ended-session refusal and `composer_insertion_for` builds a harness's insertion bytes.

**Not:** the browser path, which accounts per keystroke kind in `terminal_core/connection.py`; or the two deliberately unaccounted writers, automation `write_pty` (`meta_hooks.py`) and process-action interrupts (`processes.py`), which call `TerminalCore.write` because they are not operator input (`design/features/delivery-readiness.md`).
It holds no state and runs in the daemon only; `processes.py` also runs in the worker process and imports nothing from here.

`note_composer_reading` is what a current screen reading owes the daemon: it re-anchors the estimate, retires `pending_submit` on an `empty` reading, and announces a crossing with `source: "screen"`.

**Not:** reading the composer, which only a browser's cell grid can, or authorizing anything - `delivery_readiness.py` lets the estimate add a block and never lift one.
Not the queue's delivery bytes either: `prompt_queue.delivery_payload` builds those on top of this, and *drops* a leading newline rather than lifting it, because a delivery has passed the readiness gate and is about to submit.

## `spawn_contract.py`

Spawn field validation: bounded env, cwd containment, launching-session identity scrubbing (`scrub_session_markers` over Claude's markers and `MUX_SESSION_IDENTITY_ENV`; `shed_inherited_session_identity` for the daemon's own environment at startup), and model resolution against the harness registry (`resolve_spawn_model`, `apply_spawn_model`).

**Not:** Project ownership, since the caller supplies the root, or which backend a request resolves to.

## `spawn_probe.py`

Proof that a pane survived its own spawn: a settle window with optional caller-supplied proof-of-life, discard, bounded retry, and the harness's own dying output cleaned of terminal control bytes.

**Not:** why it died, which it never classifies; whether to retry, which the caller decides; or ongoing session health, which the watchdog owns.

## `session_resume.py`

The single agent-conversation resume authority, shared by the History route, the retained-session replacement route, the in-place restart route, and the scheduled-resume path.

- The structural refusals: `not_agent`, `native_id_missing`, `cwd_missing`, `transcript_unavailable`, `target_project_missing`, `adapter_missing`.
- The two claim checks: a mux pane on the conversation, and `conversation_holder` for processes mux does not own.
- Whether the resumed pane inherits the run row, which is the adapter's answer and never this module's.
- Proof that the pane survived its settle window.
- `fork_run` for a fork-then-resume.
- `record_lineage`, the `resume` or `branch` edge of a resume nobody pressed a button for.
- `resolve_latest_runs`, the walk for many conversations at once, and `resolve_latest_run`, its one-conversation form. The walk follows rollovers and the continuation edges (`resume`, `restart`) and deliberately not `branch`, `review`, or `handoff` ones.

**Not:** layout attachment, and a button press's lineage, which belong to the callers because only they differ on it; HTTP; trigger arithmetic; or the fork writer's byte work (`transcript_fork.py`).

## `session_branch.py`

Branching a conversation into a new session, for the Branch route and for an agent.

- `BranchSource`, from a pane (`source_from_session`) or a History row (`source_from_row`).
- Choosing the cut, making the fork (`conversation_fork.py`), falling back to `codex fork`, opening the pane and proving it, the `B<n>-` name, the lineage edge, and the `session_branched` event.
- Every refusal, as `BranchRefused` with the code and status the route answers.

**Not:** layout attachment, which the route does and an agent's branch does not; what an agent's branch is told (`session_continuation.py`); or where a cut is legal (`transcript_view.py`).

## `conversation_target.py`

Which conversation an agent means by `self`, a session id or name, or a history run id, for a schedule's resume, a branch, and a resume.
The answer is the history row, with the pane on it when there is one.

**Not:** whether the caller may act on it.

## `session_continuation.py`

Opening a branch or a resume because an agent asked, for the granted call and for an approved draft alike.

- The fixed line that tells a branch what it is, and the one that tells a resumed conversation who wrote to it.
- `pin`, the message a drafted branch is cut at, fixed when it is asked for because the conversation moves on before anyone approves it.

**Not:** the grant, the budget or the draft (`session_control.py`), or how a branch or a resume is made.

## `session_restart.py`

Whether a live agent may be restarted in place, as a pure function of its record and a handful of daemon facts (`RestartFacts`) the route gathers.

- Identity blockers, which no `force` reaches: the conversation must be known, proven, current and readable, and the process local, active and not the daemon's host.
- Activity blockers, which a human `force` may override, each carrying the sentence a confirmation shows for what it loses.
- The end reason `restarted`, the `restart` lineage relation, and the teardown settle bound.

**Not:** the sequence itself, which `routes/sessions.py` runs through the shared graceful end, `Session.end_settled`, `session_resume.resume_run`, and the same layout swap Resume uses; or who may call it, which the route decides.

## `session_titles.py`

The one display-name rule every surface that names a session reads: the run id an annotation is keyed by (`agent_run_id or id`, which is also the History row id), the generated-title lookup, and the record and row name resolvers.
A generated title wins only while the session is `auto_named`; a live record's flag is a bool and a History row's is SQLite `0`/`1`.
Titles are queried **by id in bounded chunks**, never swept off the newest N annotations, because a caller decorating a long tail of runs would otherwise render older ones as never titled.
The browser twin is `frontend/src/sessionNames.ts`.

**Not:** storage, HTTP shape, which surfaces call it, or what a session is *named* - that is a rename or the titler.
