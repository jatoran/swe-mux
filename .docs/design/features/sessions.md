# Sessions and terminals

## What it is

Daemon-owned interactive ConPTY processes with immutable Project ownership, bounded replay,
and reattachable browser viewports.

## Model

- A session is one adapter, one ConPTY process, bounded byte scrollback, and zero or more
  browser subscribers.
- `spawn_backend` and `spawn_native_session_id` are immutable root-process facts.
  `backend` and `native_session_id` may change only for a legitimate agent run promoted
  inside a root shell. A provider launched as the root can never be demoted by a child CLI.
- A session has one immutable canonical `project_id`. It cannot exist before a Project does.
- The daemon starts every new, split, stacked, resumed, or review session at the owning Project's canonical root unless the request names a contained subdirectory or exact Git-listed worktree root of the same repository.
- Validated OSC 7/runtime cwd is display and Git telemetry only. Navigating elsewhere does
  not change Project membership, layout, note, file browser, defaults, or history ownership.
- Runtime terminal boundary is explicit: `local`, `remote`, or `unknown`.
  A non-local OSC 7 authority clears local cwd and Git telemetry and records only the remote
  authority and transport state.
  A later validated local OSC 7 directory restores local integration availability.
  Agent promotion, transcript following, hook cwd, shim assumptions, and inferred delivery
  targeting are unavailable across a remote boundary; manual PTY input remains available.

## Operations

- Direct shell creation uses the requested/profile/Project/global profile precedence.
- Project Actions create ordinary shell-backed sessions. Every step is attributed to the
  selected Project, appears as a normal terminal, and spawns the imported command directly with
  its validated in-Project cwd/env carried as spawn fields. No swe-mux binary sits in the
  resulting process tree, which is what lets a task terminal survive a frozen-app redeploy.
- The browser inserts a client-only `starting terminal…` row/tab before the spawn request
  resolves. Temporary IDs never reach Project persistence or PTY routes; success atomically
  replaces the placeholder with the daemon session, while failure removes it and restores a
  surviving focus target.
- Worktree launch uses the same optimistic lifecycle, and enters it *before* `git worktree add` rather than after.
  Its placeholder is an ordinary tab in the focused pane from the press, focused, naming first the checkout being created and then the setup being run, with the new worktree as its displayed cwd.
  It is a tab rather than the unpanned full-workspace surface it used to be, because an unpanned view is drawn nowhere at all on a phone and worktree bootstrap is the longest wait swe-mux has.
  Refreshes during that wait re-place the client-only leaf without disturbing the pane, except that a launch the operator is watching stays the pane's active tab.
  Resolution replaces the pending identity and follows it only when the pending identity still owns active-session focus, at both the focus and the layout level.
- Spawn preparation runs independent Git identity probes concurrently and briefly caches the
  stable result for repeated launches. Synchronous ConPTY creation runs outside the daemon event
  loop, keeping existing terminals, events, and HTTP responsive during Windows process startup.
- Session-to-commit provenance snapshots the session label, Project, and current `agent_run_id` when a recognized commit tool call begins.
  A conversation rollover before its result arrives therefore cannot move that evidence onto the successor run.
  The durable association and its confidence rules are defined in `features/git.md`.
- Once ConPTY exists, the daemon publishes the in-memory session and returns the spawn response;
  durable Project/history/event registration continues in the background. Transcript imports or
  other SQLite work therefore cannot hide an already-usable terminal. Lifecycle writes that
  depend on the history row wait for this registration internally.
- A create-and-spawn worktree request may provide bounded initial terminal output from its completed setup subprocess.
  `SessionManager.spawn` seeds it before fanout starts, and the supervisor spawn payload seeds the authoritative ring before the harness process starts.
  The setup prelude therefore appears as ordinary scrollback and survives daemon reattachment.
- PTY attach replay and input handling never await attachment/input telemetry persistence.
  Startup metrics separate interactive `server_ready` from `durable_registration` latency.
- xterm device replies are classified separately from human input. Codex OSC 10/11 color
  replies are suppressed in both browser and daemon because its short native-Windows startup
  probe may time out across the browser/WebSocket hop; Codex uses its console-palette fallback
  instead of receiving stale reply bytes as composer input.
- A browser fits xterm after selecting its renderer, then sends `attach_ready` with the active
  columns and rows. The daemon resizes ConPTY before sending replay bytes; older clients may use
  their first `resize` frame or the bounded compatibility timeout. Messages received while
  readiness is pending are processed only after the replay boundary.
- **A reconnect is a delta, not a do-over, whenever the ring can prove coverage.**
  The client tracks the ring position it has parsed up to (each `replay_end` carries the anchor;
  live binary bytes advance it; a `gap` frame invalidates it until the resync re-anchors) and
  offers it as `since` in `attach_ready`, together with the `stream` the same `replay_end`
  named. A delta is served only for this ring's own stream (`Session.stream_id`: the
  supervisor's for a supervisor-backed session, otherwise one minted per `Session` object), so a
  cursor from a respawned or rebuilt session can never be answered with another stream's bytes.
  A covered gap is answered with exactly the missed bytes into a terminal the client did not
  reset, so the scrollback a pane spent its whole session parsing survives a tab switch, a
  minimize, a phone freeze, and a session-preserving daemon restart.
  Before this, returning to a tab hidden ≥5 s always forced a reconnect (`liveness.ts`), and
  every reconnect reset the terminal and rebuilt it from a 512 KiB window that parses to roughly
  one screen — the "pane only shows a screen's worth after switching tabs" defect.
  The liveness policy is deliberately unchanged: a forced reconnect now usually costs an empty
  delta, and it still verifies a socket a sleeping device silently killed.
  Any doubt about coverage falls back to the full windowed replay, because a wrong delta corrupts
  a terminal silently; the fallback also caps the delta at `attach_replay_bytes`, so continuity
  never reintroduces the unbounded attach parse the budget exists to prevent.
- A flow-control-capable browser acknowledges terminal bytes only after xterm parses them.
  The daemon limits unparsed output per connection to 128 KiB, preventing old repaint traffic from placing typed echo seconds behind the parser queue.
  Attach and resync replay are included, while older browser bundles remain compatible because the capability is negotiated in `attach_ready`.
  Consecutive output chunks already waiting in the sender queue are combined into binary frames up to a 32 KiB target without delaying the first chunk or crossing a control frame.
  Desktop hidden warm panes withhold credit after one bounded window and release it when revealed, so retained busy agents stop consuming the UI thread without disconnecting.
  Mobile mounts no hidden warm panes, preventing offscreen agents from consuming mobile data.
- A session attached from several devices shares one keyboard and one size, and the daemon
  arbitrates both rather than letting the last client to speak decide. Attach, detach and
  reconnect never change process state, and neither does losing an ownership race: refused
  input is echoed back for one replay instead of dropped. Rules, frames and diagnostics:
  `features/terminal-input.md`.
- Desktop shell terminals default to WebGL with DOM fallback.
  Claude terminals are DOM-only because retained alternate-screen panes can return from a hidden compositing interval with a live but corrupt WebGL surface and no context-loss event.
  Codex terminals use the built-in DOM renderer under the `auto` preference, because its full-screen redraws can corrupt off-tail WebGL scrollback, and its rich renderer still reflows the transcript on resize.
  An explicit `webgl` preference reaches Codex, but not Claude or OMP.
  OMP continuously repaints its tail, and deep sessions are repeatedly reconstructed
  from bounded replay as panes leave the warm cache, so a stale WebGL surface looks
  exactly like missing replay until a real resize repairs it.
  A repaint-heavy TUI also wraps the retained ring itself: OMP's spinner alone emits kilobytes per second, so within minutes a bounded replay holds only live-region repaint traffic that parses to a single screen with no scrollback (measured 2026-08-07: 512 KiB of replay from a working OMP session contained zero newlines).
  Recovery is client-requested, because only the client can see what its replay parsed to.
  A pane whose finished replay left less than one screen of scrollback on a normal-screen `repaints_scrollback` harness sends a `repaint` frame; the daemon pulses the PTY one column and restores it (`Session.repaint_current_geometry`), and the child answers by restating its transcript (measured: one pulse elicited a ~460-line re-render), which also repopulates the ring for every later attach.
  The request fires when replay completes on a visible pane and at first reveal for a warm pane that attached hidden, at most once per parsed buffer, and the daemon rate-limits it per session and ignores it for alternate-screen harnesses, whose buffers never hold scrollback.
  An alternate-screen harness has the mirror-image failure and it is repaired without asking the client anything (`replay_needs_repaint`, `_schedule_attach_repaint`).
  Its retained bytes are a differential frame stream rather than a transcript: measured 2026-08-11 across eight live Claude panes, steady-state output addresses only the five rows that change (spinner, context meter, status), while the input box border and prompt are drawn once and then left alone.
  `Session.replay_bytes` restates `?1049h` for a window carrying no toggle of its own, and that sequence clears the alternate buffer, so a bounded window starts the client from a blank screen and can only fill the cells it happens to contain.
  Whether that reconstructs to a whole screen is luck — it holds only when a full repaint landed inside the window — and the same sweep, run twice, found one pane of eight rendering with no border and no prompt, a different pane each run.
  So an attach that served a window rather than everything retained (`Session.replay_window_truncated`) schedules one pulse, unconditionally: a slice of a differential stream carries no evidence of what it is missing, so there is nothing for either end to judge.
  It is deliberately not conditioned on `hidden`, because a warm pane mass-mounted after a Reload UI parses into its buffer while its rendering is paused and is never re-attached on reveal.
  The pulse shares the client-repaint rate window, so a reconnect storm across devices costs the session one restatement rather than one per socket, and is recorded as `terminal_repaint_requested` with `source=daemon` and `reason=truncated_replay`.
  Until this existed, the only repaint path an alternate-screen pane had was a geometry change, which is why the user's workaround was resizing the window by hand.
  A concurrent client resize during the pulse wins: the pulse never restores a stale size over newly arbitrated geometry.
  The pinned xterm 6 WebGL addon carries the upstream missing-buffer-line guard in its runtime bundles, preventing a resize/trim race from aborting a model update and leaving stale glyphs.
  Mobile remains DOM-only.
- Agent startup state uses semantic evidence first. Claude and trusted Codex lifecycle hooks
  normally report `SessionStart`; Codex with disabled/untrusted hooks (or a degraded Claude hook
  path) may use settled live PTY output as a startup-only, lowest-priority readiness signal until
  its first native transcript event.
- Standing engagements (an armed `/loop`, a cron schedule, background tasks, live subagents)
  are annotations on the session (`SessionRecord.standing_activity`), never states: an idle
  session with an armed loop is exactly as idle, and as deliverable, as one without. They are
  run-scoped — every seam that resets observation identity (rollover, heal, promote, demote,
  end) clears them — and TTL'd so a wrong annotation decays on its own. Contract and
  detection: `features/status-detection.md`.
- Claude/Codex promotion preserves the parent PTY's canonical Project and records an atomic
  agent-run history lifecycle.
- Attach, detach, browser reconnect, and pane operations never change process state.
- **Retention and replay are separate budgets.** `scrollback_bytes` (5 MiB) is what the daemon
  keeps; `attach_replay_bytes` (512 KiB) is what a fresh attach or a resync is handed. A client
  must parse every replayed byte before it can render anything, and xterm time-slices that work
  across render frames, so a full-buffer replay is *watched* happening — worst for a CLI in raw
  scrollback mode (Codex), whose bytes are real lines that each allocate and scroll rather than
  repaints of one alternate screen. A trimmed window resumes after the next newline so it can
  never begin inside an escape sequence, and restates the alternate screen when it cut the
  child's `?1049h` off (otherwise a full-screen TUI would repaint into the client's *normal*
  buffer, growing scrollback on every frame — the exact cost the bound removes).
  Both are edited in Settings → Terminals → Scrollback, and both apply live: the replay budget
  is pushed down onto every session already running, because each carries its own copy and
  reads it at attach time, so leaving them behind would be indistinguishable from the setting
  doing nothing (`tests/test_settings_hot_apply.py`).
- Slow subscribers receive a gap frame and deterministic bounded replay.
- **Ending a session types nothing into a dialog** (`session_end.py`, `SessionManager.stop`).
  Every stop - removal, stand down, restart, daemon quit, an agent's end - decides first whether the harness's exit keys may be typed at all, and types them only when the CLI is proven to sit at an empty prompt; otherwise the process tree is terminated without a keystroke.
  Exit keys are input, and a CLI reads them as input in whatever state it is in: measured 2026-12-07, a Claude session waiting on a "Do you want to proceed?" approval for `npm run dev` was deleted, the stop typed `/exit` and Enter, the Enter picked the dialog's default "Yes", and the dev server started as the session died.
  A draft in the composer would have had `/exit` appended and been submitted as a prompt, and a startup trust dialog would have been answered the same way.
  - **The proof is the queue's.** Graceful requires a `safe` delivery-readiness verdict, the one that authorizes typing a line and an Enter into that composer as a prompt (`delivery-readiness.md`), so a stop and a delivery cannot disagree about what the composer holds.
    Explicit vetoes come first so the logged reason names the hazard: any `awaiting` reason (approval, question, elicitation, rate limit, authentication - each takes the Enter as an answer, and no single dismiss key works across harnesses: agy ignores Esc at its approval dialog), `working` or `starting`, a screen the classifier reads as `approval`, `authentication`, `working`, `uninformative` or `transport_ended` (a dialog painted before approval stabilization commits `awaiting`), a non-local terminal, a shell (no prompt evidence at all: `exit` typed while a script waits at `Read-Host` or `[Y/n]` answers it), and no readiness oracle.
    Every unknown resolves to hard: a hard stop costs a CLI its own exit routine, a wrong graceful one costs whatever the dialog was guarding.
  - **The daemon types, through the one terminal writer.** When graceful, the keys go through `TerminalCore.write_when` carrying the verdict's write condition (`delivery_condition`), exactly as a queue delivery does, so input that reached the terminal after the verdict - including a keystroke still on its way from the terminal gateway - refuses the write and the stop becomes hard (`exit_keys_refused_<reason>`).
    The CLI then gets `STOP_EXIT_WINDOW_SECONDS` (2 s) to exit before the tree is terminated.
    The PTY owner is only ever asked for `graceful=False`, so it never types anything itself; that needed no supervisor change, because its stop has always honoured the flag.
    A stop requested while the supervisor is unreachable is deferred as a hard stop for the same reason: the screen it would land on is the one at reattach, not the one judged.
  - **Recorded on every stop.** `session_stop` in `daemon.log` carries the session, backend, end reason, `stop_mode`, `stop_mode_reason`, state, awaiting reason, screen verdict and readiness reasons; a graceful stop adds `session_stop_exit_keys` with whether the CLI exited and how long it took.
    The decision rides the `session_exited`/`session_crashed` event (`stop_mode`, `stop_mode_reason`, both null for a process that ended on its own) and `session_removed`, so the durable record says whether keys were typed.
- **Stand down terminates without dismissal.**
  The session context menu writes durable inactive intent before stopping the process tree, then retains the terminal-state record, sidebar row, and layout leaf.
  Inactive sessions hold no PTY, conhost, observer, ticker, delivery worker, approval grant, or standing activity.
  The sidebar rolls them up with the Project's other ended sessions, and a bulk removal takes them too (`ui.md`).
  Agent Resume continues the provider conversation; shell Restart replays the recorded launch contract.
  Both create a fresh session id and replace the inactive layout identity only after the new process is proven live.
- **Restart agent replaces a live agent's process without leaving its conversation** (`session_restart.py`, `POST /api/sessions/{id}/restart`).
  A CLI that has carried one conversation for days holds process state the conversation does not need: more memory than a fresh load of the same transcript, and every MCP helper its subagents ever started.
  The restart runs the shared graceful end (`session_control_graceful_timeout_s`, then the hard stop) with the end reason `restarted`, waits for the old session's whole teardown (`Session.end_settled`, set when `_mark_ended` returns, because the state reads `exited` at its first line while the run row is still being written), then resumes the same conversation through the single resume authority (`session_resume.resume_run`) into the same pane.
  The layout swap is the same helper Resume uses (`routes/sessions._install_replacement`): the layout is written first and only then is the old identity dropped, so a failed swap leaves the old pane in place.
  The swap reads the layout and its revision afresh on each attempt and retries a lost revision race up to `REPLACEMENT_LAYOUT_ATTEMPTS` (3), because a resume takes seconds and clients write layouts constantly.
  It also tolerates a client that placed the replacement itself in that window: `layouts.replace_terminal` withdraws the early placement and puts the replacement in the old pane's slot, keeping it the active tab wherever the client was showing it.
  Measured 2026-10-12, a phone did exactly that during two back-to-back restarts, and before this the swap refused a duplicate resource and reported the restart failed while the resumed agent kept running in the client's tab, because the refusal was raised before the cleanup that stops a replacement (the layout step now runs entirely inside it).
  The name follows the pane: an auto-named pane passes no name and keeps following its generated title, a pinned name stays pinned.
  A replacement that opens a new run row is linked by a `restart` lineage edge, which `resolve_latest_run` follows exactly like `resume`.
  The old session's media directory is kept, because the continuing conversation may read its pasted images back.
  - **Identity refusals are never overridable**: not an agent, ended, inactive or cold, already restarting, a remote terminal boundary, a conversation that is unknown (including a Codex placeholder id), unproven (`transcript_provisional`), stale (`observation_stale_since`), without a history row or without a readable transcript, the session that hosts the daemon, and a missing Project.
    Each would end a working process and then open the wrong conversation or none.
  - **Activity refusals yield only to a human `force`**: a turn in flight or starting, a pending approval or question, standing background work, unsent composer text or an unsubmitted delivery, operator input in the last three seconds, queued messages that would strand (they bind to the pane's session id), and an open auto-merge request whose answer would not reach the new process.
    Each blocker carries the sentence the confirmation shows, so the list of losses is the daemon's and not the browser's guess.
  - The route refuses an agent session's own caller identity and the operation is not on the MCP surface, so no agent can restart a session, its own included.
  - A failure after the old process has ended (`restart_settle_timeout`, any resume refusal, or `restart_replace_failed` when the layout write fails and the replacement is stopped) leaves the pane showing that ended session, whose ordinary Resume is then the way back; the conversation is on disk throughout.
    The layout write is the commit point for Resume and Restart alike: the lineage edge, the recovery row and the media cleanup after it are logged on failure and never undo a swap that already happened.
  - The session menu reads `GET /api/sessions/{id}/restart` when it opens, the same assessment the restart enforces, and draws an unavailable row with its reason on the row itself, or a two-press "Restart agent anyway" whose second press lists the losses.
    The palette command `session.restartAgent` never forces and has no voice phrase.
- **Removal is asynchronous by contract.** `DELETE /api/sessions/{id}` can be slow for a
  live session: an agent proven to sit at an empty prompt is sent its exit keys and given two
  seconds to act on them, anything else is force-killed without a keystroke, and then the run is
  persisted and the session's media directory cleared.
  The client does not wait for any of it.
  It removes the session from the workspace on sight and settles the request underneath
  (`technical/frontend/workspace-state.md`, "Optimistic session removal").
  Two consequences are load-bearing.
  The daemon keeps reporting a session being killed as live for the whole teardown window, so
  only the client that issued the kill hides it early and every other client converges when the
  request lands.
  And `session_removed` (durable; carries `was_live`, `exit_code`, `stop_mode`,
  `stop_mode_reason`, `stop_ms`, `total_ms`) is the only remaining record of what a close
  actually cost and how it was stopped, because no operator watches one happen any more.
- `DELETE` against an id the daemon no longer holds answers 404, and callers treat that as
  success rather than as an error.
  A double-tap, a second client that got there first, and a session that exited on its own
  between the click and the request all land there, and all three are the outcome the request
  wanted.
- Once the root exit code is captured, an ended session releases its dead ConPTY host. The
  reader keeps only a thread-local reference long enough to drain final output, and finalization
  cancels any frozen pywinpty read still parked after root exit. Retained scrollback is independent
  of the OS pseudoconsole handle. This lets ended sessions remain visible until explicitly
  dismissed without retaining `OpenConsole.exe`/`conhost.exe`.
- **A graceful session end is a shared typed daemon operation (Phase 7.6)**
  (`routes/terminal._end_session_gracefully`). It applies the same decision as every stop: the
  harness's own exit sequence (the adapter `graceful_exit_keys()`, carried on the PTY as
  `graceful_exit`) is typed, under the verdict's write condition, only at a proven empty prompt,
  and the CLI then gets `session_control_graceful_timeout_s` to tear itself down before the hard
  stop; anything else is a hard stop at once. It no longer sends an interrupt first: at an empty
  prompt there is no turn to interrupt, and anywhere else the interrupt is a key typed into
  whatever is on screen. The browser, CLI, the assistant and the MCP `end_session` tool call it,
  and it stamps `SessionRecord.requested_end_reason` before deciding so the reason survives even
  a CLI that exits on its own (`interfaces.md`, `mux-mcp.md`).
  An agent ending **itself** passes `await_prompt`: it is mid-turn by definition, so the end
  waits (bounded by the same timeout, re-deciding every 250 ms) for its turn to finish and its
  prompt to come back - which is what flushes that turn into its transcript - and types nothing
  until then. Ending some other busy session stops it at once, because waiting would let it go on
  working after it was told to end.
- **`agent_ended` is a distinct durable end reason.** An agent-initiated end reached through the
  graceful operation - graceful or hard fallback - records `agent_ended`, kept apart from an
  operator `killed`, a CLI-initiated `exited`/`completed`, and a `crashed`. `SessionManager.stop`
  gained a `reason` parameter (default `killed`) and `_mark_ended` prefers
  `requested_end_reason`, so a post-mortem can tell an agent-directed end from an operator one
  (`data-model.md`).
  An in-place Restart records `restarted` the same way, so the run row of a process retired for a fresh one does not read as a kill.
- Ended-session history remains durable.
- Sessions do not own notes.
  Notes are created and managed through the owning Project's flat Notes collection.
- Resume requires a target Project and a valid native identity/transcript. The new process
  starts at the selected Project root and receives a new mux identity.
- **A conversation opens once, and not every holder is a mux session.** Resume refuses a
  conversation held by any live CLI process (`409 conversation_held`), not only one a live pane
  claims. Claude parks a conversation into a background agent that outlives the pane, runs under
  the CLI's own daemon, and keeps the conversation checked out; `--resume` on it prints a refusal
  and exits 1 about 1.5 s later, so the pane the operator would get is dead on arrival. The
  holder is read live from the CLI's own per-process state files
  (`cli_state.conversation_holders`) at the moment of the resume, and only a pid proven to still
  be running counts — a phantom holder would make a resumable conversation permanently
  unresumable, which is worse than the failure it prevents.
- An attach replay restates the DEC private modes the child set once and never repeated
  (`STICKY_PRIVATE_MODES` in `screen_mode.py`, alongside the existing bracketed-paste and
  alternate-screen restatements). Measured from a real Claude start: `?1004`, `?9001`,
  `?2004`, `?2031`, `?1049`, `?1000`, `?1002`, `?1003`, and `?1006` all appear exactly once,
  inside the first 130 bytes. A reconnecting pane resets its terminal, so any of these that
  fell outside the bounded replay window was lost for the rest of the PTY's life. Losing the
  mouse group is what made a phone swipe do nothing: with no mouse modes the browser reports
  no mouse, the drag has nothing to forward, and it falls through to scrolling an alternate
  screen that has no scrollback — silently, and only on sessions deep enough to outgrow the
  window, which is why it read as intermittent. Modes the replay window mentions itself are
  left alone; the child's own most recent word outranks a restatement. `?9001` (win32 input
  mode) is deliberately excluded: it changes how keys are *encoded* rather than what the
  terminal reports back, and nothing observed points at its loss causing harm.
- **Branch** forks a conversation into a new pane and leaves the source pane exactly as it was.
  Each harness declares who does the forking (`branch_strategy`): mux (`transcript_fork`), or the
  CLI through a server of its own (`acp_fork`, `app_server_fork`). All three can branch from a chosen
  *point* (`POINT_BRANCH_STRATEGIES`) and are made by `conversation_fork.fork_at`, which a scheduled
  fork uses too. The Branch button and an agent's branch are one implementation
  (`session_branch.py`); they differ in who may ask, where the pane goes, and whether it starts on a
  prompt.
- **`transcript_fork`** (Claude) is mux's own. The daemon reads the source conversation, writes a **new** conversation file
  holding its records up to that point (`transcript_fork.py`), and resumes that file in a sibling
  pane. Nothing is typed into anybody's terminal, the source file is opened read-only, and the
  source pane keeps its conversation, its identity and its run. Everything a CLI-mediated fork
  needed therefore does not exist here: no fork to wait for, no release to race, no identity roll,
  and no readiness gate — a pane that is mid-turn, waiting on an approval, or already exited
  branches exactly as well as an idle one. The branch is a genuinely new conversation with its
  own history row, recorded as a `branch` lineage edge carrying the message and cut it was made
  at, because a fork is otherwise indistinguishable from two conversations that share a prefix.
- **`app_server_fork`** (Codex) asks `codex app-server` for the copy with `thread/fork`
  (`codex_fork.py`). As for `transcript_fork`, nothing is typed, the source is only read, its pane may
  be mid-turn or ended, and the new conversation's id is known before its pane opens.
  - **Codex forks whole turns**, so a cut is offered only after the last thing said in a turn that is
    over; elsewhere the point is refused as `turn_unfinished`. An interrupted turn is over.
  - **With no point named the conversation is copied as it stands**, and a turn that is still running is
    kept and marked interrupted in the copy. That is the branch an agent makes of itself, which it can
    only ask for mid-turn.
  - **The copy is read back before it is opened.** It must name the source as its parent and end at the
    turn asked for; one that does not is refused (`fork_unverified`, `fork_point_ignored`) and stays in
    Codex's own list, named in the log.
  - **The copy refers to its parent's file** rather than holding its messages
    (`transcript-branches.md`), so deleting the parent conversation breaks the branch.
  - `deferGoalContinuation` is always sent, because a conversation with an active goal would otherwise
    start working inside the app server.
  - The app server starts every MCP server the user has configured. They are ended with it
    (`fork_rpc.py`).
  - Codex below 0.146.0 is refused (`cli_too_old`). A branch that names no point then falls back to
    `cli_fork`; one that names a point does not, because it would be cut somewhere else.
- **`cli_fork`** is the fallback for an older Codex, and no harness declares it. It uses `codex fork <source-id>` to create a new conversation with its own rollout.
  `codex resume` continues the original conversation and fails when it already has an active writer.
  A CLI fork starts with a fresh pane/run identity and a placeholder native id until its own hook or transcript discovery binds the new conversation.
  The parent's id is only a command input; it must never seed the sibling's native id or inherited history row.
  It can only fork from where the conversation currently stands, so a request naming a point is refused (`branch_point_unsupported`).
  The readiness gate (`_branch_block_reason`: mid-turn, awaiting approval, ended, or unsent composer text) avoids branching an incomplete turn or leaving pending input behind.
- **`acp_fork`** (Antigravity) has the CLI copy its own conversation, because agy keeps one in a
  private database and a transcript prefix is not something it can open. mux starts `agy acp`,
  the CLI's Agent Client Protocol server, for that one request (`acp_fork.py`, `agy_fork.py`).
  Everything else is as for `transcript_fork`: nothing is typed, the source pane is not involved
  and may be mid-turn or ended, and the new conversation's id is known before its pane opens.
  - **agy forks whole turns**, so a cut is offered only where a turn has ended; elsewhere the
    point is refused as `turn_unfinished`. The turn that is running can still be branched
    before its prompt.
  - **The copy is checked before it is opened.** agy answers a point it does not understand by
    copying everything and reporting success, so mux reads the new conversation's last step and
    refuses one that does not end in the chosen turn (`fork_point_ignored`). The refused copy
    stays in agy's own conversation list, named in the log.
  - **mux writes the inherited messages into the fork's transcript**, because agy logs only what
    happens after a fork. agy appends to that file. It is the one file mux writes in agy's data
    home, always inside the conversation mux has just had made.
  - agy below 1.5.29 is refused before it is started (`cli_too_old`): per-turn forks arrived in
    1.5.28, and until 1.5.29 starting the server could resume unrelated interrupted
    conversations.
- **Where a fork may be cut is a per-point answer, not a per-harness one**
  (`transcript_view.conversation_cut_points`). Every cut lands on a message's own end offset, so
  a fork's last record is always a real conversational record rather than whichever housekeeping
  line the CLI wrote next. A cut that would leave an assistant turn's tool call unanswered is
  refused: the provider rejects such a conversation outright, so a fork made there would not load
  at all. A dialect with no measured rule for that returns no cut points rather than assuming
  every boundary is clean, which is what keeps an unimplemented harness refusing instead of
  writing conversations that fail on open.
- **A fork is independent of the conversation it came from.** Every record's `sessionId` becomes
  the fork's, Claude's absolute references to oversized tool results are repointed at the fork's
  own directory and those files copied, titles are marked so the CLI has no name collision to
  break (the 2026-08-14 incident where a shared title drove the collision resolver to write
  ~57 MB of generated suffixes into two transcripts), and a queued prompt staged against the
  *source* pane is dropped rather than inherited — delivering somebody's queued message into a
  conversation they had not yet decided to have is the one failure mode a branch must not have.
- **A fork resumes from the message it was cut after.** Claude's `last-prompt` records name the
  leaf `claude --resume` continues from, and `--resume` honours one whenever it names a leaf -
  including the side leaf a parallel tool batch leaves behind, whose ancestry skips the later
  calls and every reply after them. Claude writes them lazily, when the *next* prompt starts, so
  the newest one before any cut is stale. None is inherited: the writer appends exactly one,
  naming the prefix's last linked record (`ForkOutcome.resume_leaf`). Measured 2026-09-25 on
  Claude 2.1.282: a fork cut after a turn's final reply, carrying the source's mid-turn
  checkpoint, reopened on the tool results with the reply missing.
- A branch cut **before** one of the operator's own messages hands that message back. It is
  staged client-side and inserted into the new pane's composer once its replay finishes
  (`branchSeed.ts`), never submitted: re-sending the prompt unedited would repeat the request the
  branch existed to change. Deliberately not the spawn's own `seed_text`, which appends the
  prompt to the CLI's argv and therefore runs it.
- **A branch made from where the conversation stands keeps the work, not just the words.** The point
  picker cuts at a message. An agent branching itself has often run many tools since it last said
  anything, so its Claude branch is cut after the newest record with no unanswered call
  (`transcript_view.latest_cut`), which keeps their results. Antigravity is cut at its newest finished
  turn, and Codex is copied whole.
- **A branch an agent asked for is told what it is.** Its conversation says it *is* the original: it
  planned the work, and being asked to branch is the last thing it knows. Its prompt is therefore
  headed by a fixed line naming the original, saying that the branch has been made, that the original
  keeps its own work, and that both are in one directory (`session_continuation.py`).
  The prompt travels on the command line like any spawned session's, because the branch exists for it.
- **A branch is called `B<n>-<the conversation it came from>`** (`session_branch._branch_name`). The subject
  is the source's *display* name, resolved through `session_titles.py` rather than read off
  `record.name`: those differ for exactly the sessions worth branching, because a session nobody
  renamed shows its generated title while `record.name` is still the spawn default, and reading
  the raw field named the branch `claude-6vried branch` for a conversation the operator knows as
  "Update ABC". A rename outranks a generated title here as everywhere. The ordinal counts the
  branches already cut from that conversation, and an ordinal the subject already carries is
  replaced rather than stacked, so a tree three deep is not called `B1-B2-B1-…`. It is a label,
  not an identity: branches at different depths of one tree can share a number, and nothing reads
  it back. Passing a name makes the pane `auto_named=False`, which is what stops the titler taking
  the name back the moment the branch says its first word.
- The sibling is spawned and then **watched**, and one that exits inside the settle window is discarded rather than attached.
  Every strategy attempts once: none races the parent's writer, and retrying a CLI fork could create orphan conversations.
- **Handing back a pane that spawned dead is the defect, not a degraded success**
  (`spawn_probe.py`, shared by Branch and Resume). A CLI that refuses the conversation it was
  given does not fail its spawn: it starts, prints one line, and exits *after* the response that
  announced success, so the operator gets a grey pane, no message and no log line. Every flow
  that opens a conversation on the operator's behalf therefore proves the pane survived a short
  window, discards one that did not, and reports the harness's own dying output — cleaned of
  terminal control bytes and otherwise unedited, which is what keeps it working when a CLI
  changes its wording or a harness mux has never seen refuses something.
  The window ends early on positive proof that the pane took what it was given (its own pid
  against the conversation in the CLI's state file); without such proof it is paid in full.
  Retry policy belongs to the caller; Branch makes one attempt and reports its failure.
  This is a spawn check, not a health check — a pane that dies later is ordinary lifecycle and
  belongs to the watchdog.
- Terminal environments are built from a scrubbed base (`spawn_contract.base_session_env`):
  parent-Claude session markers (`CLAUDECODE`, `CLAUDE_CODE_CHILD_SESSION`, session
  id/entrypoint/pid/effort, `CLAUDE_JOB_DIR`) are dropped at spawn for every session because a
  daemon relaunched from inside an agent session would otherwise mark every nested `claude` as a
  child session — disabling its transcript saving and with it swe-mux's observation. Deliberate
  user configuration (feature flags, `ANTHROPIC_*`) passes through untouched.
  `CLAUDE_JOB_DIR` is the same leak with a wider blast radius: the CLI reads its presence as
  proof that the process *is* that background job without checking its own session kind, so an
  inherited one makes every pane in every Project adopt one dead agent's name, share its
  `$CLAUDE_JOB_DIR/tmp` scratch dir, and write exit-cause files into a finished job's directory
  (upstream `anthropics/claude-code#86531`).
- A session's PATH is normalized at spawn (`search_path.py`), in the scrubbed base and in
  the override layers alike, because the winning layer is what the child sees.
  Duplicates are dropped with the first occurrence kept, which cannot change any lookup.
  Entries inside the frozen bundle's own `_internal` tree (`sys._MEIPASS`) are dropped
  too: the PyInstaller loader prepends `_internal\pywin32_system32` at every process
  start for its own DLL loading, and a session has no use for it.
  The daemon also drops duplicates from its own inherited PATH at startup
  (`__main__._normalize_inherited_search_path`, logged with entry and character counts).
  Both exist because a redeploy run from inside a session hands the successor that
  session's PATH, so each in-session redeploy used to add one more copy of the session
  shell's layer (Git Bash's login, `uv run`'s venv) and the loader's entry.
  Measured 2026-12-19 after about 27 of them: 205 entries and 8218 characters.
  The length is a correctness limit, not hygiene: cmd.exe ignores a PATH longer than
  8191 characters entirely, so `where`, `node` and every npm `.cmd` shim stop resolving.
  A PATH still over that limit after normalization is logged as a warning at daemon
  start and at each spawn, because only a shorter system or user PATH can fix it.
  Sessions spawned before the fix keep the PATH they were started with.
- Every session is spawned describing the terminal that actually terminates its PTY — the
  browser's xterm.js client, not whatever launched the daemon (`spawn_contract.terminal_env`,
  applied centrally in `SessionManager.spawn`). It forces an xterm-256color / truecolor
  capability and shadows inherited emulator and multiplexer markers (Windows Terminal, Kitty,
  WezTerm, iTerm2, VS Code, tmux, screen, Zellij, CMUX) so a CLI never mistakes the daemon's
  launch context for its own terminal. Without it a frozen, tray-launched daemon inherits no
  `TERM`/`COLORTERM` at all and every pane renders monochrome. This is the lowest-precedence
  layer: an adapter's own env, a shell profile, and a task's env all override it.
  Ambient `FORCE_COLOR` and `CLICOLOR_FORCE` are also scrubbed from the daemon base.
  Agent panes add controlled values back through `session_terminal_env`, while shells and worktree setup subprocesses keep normal pipe semantics.
- Agent harnesses additionally get colour forced (`FORCE_COLOR`, `CLICOLOR_FORCE`;
  `spawn_contract.session_terminal_env` gated on `is_agent_harness`). Node-based CLIs (Claude
  Code via chalk/supports-color) refuse colour unless stdout is detected as a TTY, and swe-mux
  launches agents through a shim → windowed frozen `swe-mux.exe` → `cmd.exe` → CLI chain that
  hides the ConPTY's TTY-ness from that check; Rust CLIs (Codex, OMP) key off `COLORTERM` and
  are unaffected by the TTY gate, but the forcing keeps every agent harness coloured regardless.
  The same base (`base_session_env`) also drops an inherited `NO_COLOR` for agents: it is the
  one launch-context pollutant a session's terminal env cannot override (a merge can add but not
  remove a key), and Codex obeys `NO_COLOR` over `CLICOLOR_FORCE` — so without the drop a daemon
  redeployed from inside an agent session leaves Codex monochrome and makes Node warn `NO_COLOR
  ignored due to FORCE_COLOR`. All of this is scoped to agents on purpose: a plain shell keeps
  honouring pipe semantics (no forced flag leaks ANSI into `cmd > file`) and an inherited
  `NO_COLOR` (no-color.org).
- Session-preserving reload (`pty_supervisor_enabled`, on by default since 2026-08-28): PTYs
  spawn inside the standalone PTY supervisor through a `RemotePtyHost` with the same host contract (spawn/write/resize/
  isalive/exit_status/release/stop). The supervisor keeps the authoritative scrollback and the
  per-session/global reaper Jobs; the daemon mirrors scrollback from the subscription stream
  (attach replay, nested-agent detection, and the PTY-idle watchdog all read the mirror). Each
  session's record snapshot, hook secret, and transcript path are mirrored into the supervisor
  (debounced, deduplicated) so a restarted daemon can rebuild the `Session`, reseed scrollback,
  revalidate provider/transcript ownership, and restart its observer/detection tasks — agents
  mid-turn are never touched. Legacy snapshots without immutable root fields are reconstructed
  from the retained spawn executable/argv. If mutable metadata conflicts with that root identity
  or another live session's transcript claim, adoption repairs the record before publishing it
  and quarantines the misattributed history run. A direct agent returns to its root provider; a
  shell whose promoted run claimed a live sibling returns conservatively to shell/detection.
  Shutdown intent decides the sessions' fate: quit stops and reaps everything as before; detach
  (daemon restart) leaves supervised sessions running — and stops those sessions' tickers
  first, so a daemon that is deliberately going away stops narrating its own disconnection.
  If the supervisor is unreachable at spawn time the daemon falls back to today's in-process
  ConPTY, whose lifetime is daemon-bound as before — but only when it can establish that the
  failure preceded the supervisor reserving the session (see "A spawn whose reply was lost"
  below).
- **The supervisor is the primary recovery path, not the only one.** It cannot survive its own
  death: its kill-on-close Job takes every process tree with it, and both the authoritative
  scrollback and the mirrored metadata are process memory. A supervisor crash, a force close, a
  power loss, a start where no supervisor could be spawned, or `pty_supervisor_enabled` turned
  off therefore leave the next daemon with no idea those sessions existed. A durable registry behind the mirror brings them back as **cold sessions** -
  visible, dead, and resumable - and the same layer is what lets an ended pane stay readable at all.
  Contract, format, and bounds: `features/session-recovery.md`.
- A spawn mirrors the session's initial metadata with the spawn RPC itself, not only through
  the debounced meta sink: a daemon crash inside that ~0.5s window otherwise left the
  supervisor holding a live session with empty metadata, permanently unadoptable and
  reachable only by reaping everything.
  The same spawn RPC carries optional initial worktree-setup scrollback, so no second PTY or marker-file polling protocol is needed.
- **A broken connection is not a dead supervisor.** Only a supervisor whose process is
  actually gone means the kill-on-close Jobs closed and the trees died; a transient socket
  fault leaves sessions running. Treating the second as the first fabricated an exit for
  every live session, recorded false history, and re-adopted them on the next boot. The
  daemon reports `supervisor_state: "lost"` instead and reattaches by itself: it retries the
  same supervisor pid with capped backoff, and on success resubscribes every live session from
  the position its copy stops at, so output produced while it was away arrives as a delta
  (`development/archive/DAEMON_LOAD_ISOLATION.md` item 14). A different pid in the discovery file is
  never reattached to - it means the old supervisor, and every child it owned, is gone.
- **A hole in a session's output is filled, never skipped.** It opens when the supervisor stops
  sending a session's output because this daemon fell behind (a `gap`, from a supervisor that
  negotiated `output_gap`), or when the daemon's own per-session staging outgrows its budget
  because the session's consumer stopped taking output - which used to drop the oldest staged
  bytes and leave the daemon's ring disagreeing with the supervisor's positions for the rest of
  the session. Either way the session is resubscribed from where its copy stops: a delta while
  the supervisor retains it, and otherwise the supervisor's whole buffer, which the session
  adopts in place of its ring (re-deriving screen mode, bracketed paste and the sticky modes
  from it) and every attached terminal resyncs from. Frames that arrive while the resubscribe
  is outstanding are discarded, because its reply carries them, and an exit reported in that
  window waits for the reply. The reply is applied as the read loop reads it, so output right
  behind it is never mistaken for part of the hole. Against a supervisor that predates
  `subscribe_since` the refill is always the whole buffer.
- **Liveness is three states, not a bool.** `RemotePtyHost.liveness()` answers `alive`,
  `dead`, or `unreachable`, and `isalive()` is "not dead" — an unreachable session is a
  *running* one this daemon cannot see. **A session may be recorded as ended on exactly two
  pieces of evidence: a definitive `pty_exit`, or a supervisor death this daemon confirmed by
  pid.** A dropped socket is neither, so the per-session ticker freezes instead: no state
  transition, no metadata push, no durable end, and a log line naming the session and how long
  it has been out of reach. It resumes by itself when the client reattaches. The rule holds for
  a malformed frame too, which is classified and counted as a protocol desync rather than
  folded into "connection lost". Writability is separate from liveness: a broadcast skips an
  unreachable session rather than reporting a delivery whose bytes were discarded.
- **A spawn whose reply was lost is asked about, never assumed.** The supervisor reserves the
  session id before creating the child and finishes the spawn whether or not its reply lands,
  so an in-process fallback on a timed-out spawn RPC could put two agents in one workspace.
  The daemon queries `spawn_status` first: `unknown` (never reserved) is the only definitive
  licence to fall back; `reserved`/`live`/`exited` are adopted, because the connection is
  already subscribed to that session. If the query itself cannot be answered, the supervisor's
  own liveness decides — a confirmed-dead supervisor took any child with it, while a live one
  makes the fallback a coin flip, so the spawn fails instead. A supervisor predating the query
  keeps the old fallback and says so in the log; closing that window is what the deploy
  checkpoint is for.
- **Terminating a supervisor is guarded by identity, not by its name.** The last-resort reap
  behind `kill_server` closes a Job that owns every session tree, so before it fires the target
  pid is checked against the `started_at` in the discovery file (PID+creation-time, as
  everywhere else) and against a command line that is actually a supervisor launch for this
  config. Missing or unreadable evidence declines.
- **Transcript ownership is corroborated, never assumed.** The candidate pool for a session's
  transcript is the backend's *shared* per-cwd directory, which every CLI on the machine writes
  into — a VS Code Claude extension, a scripted `claude -p`, a one-off terminal run. Three
  gates keep another writer's conversation from being adopted (which would rekey
  `native_session_id`, rebind the history row, and stream the outsider's status and tokens
  under this session's identity):
  - **Bind at first observe — by identity evidence, never by elimination.** The
    single-unclaimed-candidate fallback is refused for every backend. Claude does not need
    it: its transcript path is *derived* from the native id mux injected as `--session-id`,
    so the exact-match route always exists. For a backend that mints its own conversation id
    the fallback is not *safe*, and the gates that looked sufficient were measured and are
    not — "created after this run began" and "our PTY produced output when it appeared" both
    pass for an unmanaged CLI, because an agent TUI repaints continuously. Live: an unbound
    Codex pane adopted the rollout of a `codex` started outside mux in the same cwd and
    rekeyed itself onto the stranger's thread. Codex's `session_meta` does not separate them
    either — `originator` betrays only the headless `codex exec` (`codex_exec`/`exec`); an
    interactive outsider reports `codex-tui`/`cli`, exactly like ours.
  - **Codex binds from its own lifecycle hook.** What an outsider cannot forge is a hook: it
    arrives over this session's own loopback ingress authenticated with this session's own
    secret. Trusted Codex hooks report `session_id` on `SessionStart`, so normal binding lands
    before the first turn and transcript discovery can exact-match it. The older
    `agent-turn-complete` `thread-id` remains the compatibility binding path when lifecycle hooks
    are disabled, untrusted, or unavailable (`_bind_native_id_from_hook` accepts both). Whether the id was
    dictated at spawn is an adapter declaration, `assigns_conversation_id`, and is
    deliberately **not** inferred from the shape of the id: mux session ids are UUIDs too, so
    a shape test treats every fresh Codex placeholder as already bound and refuses the only
    evidence that could bind it.
  - **The CLI's own answer wins over any heuristic.** `claude --continue` / `-r <term>` let
    the CLI choose the conversation, so the shim cannot inject or read a `--session-id` and
    promotes with an empty native id (injecting one anyway is what the CLI rejects outright
    with exit 1). The root `SessionStart` hook then arrives over this session's own loopback
    ingress with this session's own secret, which is the strongest available proof of which
    conversation this PTY runs; it fills an *unknown* id only and never overwrites a bound
    one, so a hook cannot rekey a session.
  - **Filesystem switch fallback is Codex-only.** Backends whose adapter reports conversation
    replacement itself (`reports_conversation_rollover` — Claude, via the SessionStart ingress)
    never take the filesystem switch heuristic at all: the CLI's own
    report is strictly stronger evidence, and guessing from mtimes is the one mechanism that
    could latch a session onto a sibling's conversation in a shared cwd. Where the heuristic
    does apply (Codex keeps it because hooks can be unavailable), following a freshly-written
    transcript
    additionally requires that this session's own PTY produced output around the time the
    candidate appeared. An outside CLI leaves our PTY silent, which is what distinguishes it.
    It also runs only when there is something to find: within two minutes of a submitted line
    or turn hook that the followed transcript does not record, or for a provisional binding.
    An idle pane walks no directory and proves no process ownership
    (`status-detection.md`, Codex branch and rewind recovery).
  - **Unresolved siblings block.** Another live session in the same cwd makes a fresh
    transcript ambiguous — but only while it *is* ambiguous. A same-backend sibling is ruled
    out per candidate when its own transcript was still being written after the candidate
    appeared (it is demonstrably on its own conversation), or when its PTY produced nothing
    across the candidate's creation (it cannot have written it). Anything else — a sibling
    that went quiet while still talking, or one with no transcript bound yet — keeps blocking,
    because that is indistinguishable from a sibling that just cleared. An unpromoted *shell*
    that has echoed this backend's name blocks unconditionally: its shim-less launch is about
    to create a transcript here, it owns no id or file to rule it out with, and this session's
    2s switch watcher can beat that shell's 0.5s detection loop to the claim.
- **Replacing a bound conversation is a lifecycle transition, not a rebind.** An in-CLI
  `/clear` or `/new` keeps the PTY and replaces the conversation, so the daemon retires the
  agent run and opens a successor (`agent_run_seq`, `agent_conversation_rolled`) rather than
  rekeying the live one — see `backends.md`. The one-way bind above is unchanged: a hook still
  cannot silently rekey a bound session, it can only report that the session it authenticated
  as is now writing somewhere else, which ends the run it was bound to. A root agent's
  `agent_run_id` is otherwise pinned to its session id by adoption; `agent_run_seq > 0` is what
  tells the restart path that a differing run id is the daemon's own successor rather than the
  misattribution it repairs. That trust is bounded: a rolled conversation that a *sibling's*
  root identity claims is corrupt by definition (two panes cannot write one transcript), so
  adoption falls back to the pane's own spawn anchor, quarantines the corrupt run row, and
  clears the roll counter — and a rolled Claude root keeps a standing claim on the
  conversation named by its own mux id, so the rightful owner's own corruption cannot hide
  the conflict. `agent_lifecycle_id` only ever moves on CLI-confirmed rollovers (never on a
  heuristic switch), which is what makes it a trustworthy heal target.
- **Resuming a conversation is the mirror image, and inherits its run.** A rollover is one PTY
  moving to a new conversation; a resume is one conversation moving to a new PTY. Claude's
  `--resume` appends to the same transcript under the same id, so the new pane continues the
  run it resumed rather than opening a second one over one file, and `spawn_agent_run_id` —
  immutable spawn evidence, the counterpart of `agent_run_seq` — is what tells adoption that
  this differing run id is inherited rather than the misattribution it repairs. The inheritance
  lapses on its own: a later rollover mints a run of the pane's own, which no longer matches.
  Two bounds keep it honest. It is refused when a sibling's spawn claim covers the same
  conversation (same rule as a rolled conversation, same fallback to the pane's own anchor).
  And a run id repaired away this way is *dropped, never quarantined* — it names the resumed
  conversation's own row, so quarantining it would delete a conversation's real history over a
  dispute about which conversation this PTY is on.
  An unrolled resume still proves its claim through its spawn id, so the sweep never heals it off the conversation it was spawned to continue.
  Codex resolves resume by thread ID and reopens the original rollout, preserving its run even across working directories (`history.md`).
  Resume resolves the source row's effective visible name: a manual name remains pinned, while an auto-generated title becomes the new pane's initial auto-nameable name instead of falling back to `codex-<id>`.
- **A rollover onto a conversation a live sibling owns is refused outright.** The collision is
  prevented rather than repaired, because repair does not work here: a rollover moves
  `agent_lifecycle_id`, so a pane that followed an in-CLI `/resume` onto a sibling's live
  conversation would then satisfy the ownership test itself, and the sweep — seeing two
  rightful owners — heals neither. Verified live: pane B resumed pane A's conversation from the
  `/resume` picker, `identity_collision_detected` fired in 1.1 s, and both panes then reported
  A's conversation and its tokens indefinitely. The refusal keeps the pane's own identity
  intact, emits `conversation_rollover_refused`, and fails the pane's observation closed
  (`observation_stale_since`) — its CLI genuinely is writing elsewhere, so the pane's status is
  no longer trustworthy even though its identity is. A sibling only counts as the owner when
  its own claim is supported by identity evidence, so deferring to a *misattributed* sibling
  cannot freeze corruption in place.
- **One live session per conversation, continuously enforced.** The state watchdog runs an
  identity sweep each pass as the backstop for corruption that predates the refusal above: any
  two live agent sessions claiming one `(backend, native_id)`
  are logged and emitted as `identity_collision_detected`, and a Claude member whose claim is
  unsupported by identity evidence (its own mux id, its CLI-confirmed lifecycle anchor, or an
  unrolled resume's spawn id) is healed back to its strongest anchor — observer rebound to the
  anchor conversation's deterministic transcript, history row repaired or the corrupt run row
  quarantined (`session_identity_reconciled`, trigger `live_sweep`). Collisions also surface
  in `/api/diagnostics/status-health` as `identity_collisions` and raise its alarm.
- The root process's OS creation time is captured at spawn (`SessionRecord.root_started_at`).
  A pid alone is not an identity on Windows, and exited sessions stay listed with their pid
  intact, so every later consumer of `record.pid` pairs the two.

### Console contention

A session spawned as a shell and promoted around an agent typed into it has *two* processes
that may legitimately own its pseudoconsole over its lifetime - the shell, and the agent
launched from it - and exactly one that may at a time.
The launch chain keeps the shell blocked for the agent's whole life (`backends.md`).
When that fails, both read the console and the user's keystrokes are split between them.

**A shell prompt under a promoted pane has three answers, not two.**
`_confirm_agent_exit` previously asked only "is the transcript quiet", so it could demote or
say nothing, and saying nothing is what it did during the 2026-08-27 incident: the agent was
alive and still writing, every retry saw a busy transcript, the loop gave up, and mux went on
presenting a healthy agent pane over a contended terminal for the rest of the session.
The rules are now pure and ordered (`console_contention.classify_shell_prompt`):

- Inside the promotion grace window, say nothing - the launch itself scrolls a prompt past.
- The CLI is alive and *outside* this pane's process tree ⇒ `agent_orphaned`. Checked first
  because it names a different repair: nothing will reap that process when the pane ends.
- The CLI is alive ⇒ `shell_regained_console`. Liveness outranks the transcript in both
  directions; an exiting CLI writes its last records on the way out, so the transcript is at
  its least quiet exactly when the process has just gone.
- The CLI's pid is known and dead ⇒ demote, as before.
- No pid at all (a shim-less launch, or a harness that publishes no state) ⇒ the transcript
  decides, which is the historical behaviour.

Every measured field is three-valued: `None` means "not measured" and never "false", so a
psutil pass that fails neither demotes a live agent nor reports a dead one as contention.

**Contention never demotes.** The run is not over, and dropping the backend would take the
transcript binding, the token accounting and queue eligibility with it - a worse pane than the
one the user already has. The session keeps its backend and gains a standing
`console_contention` report, which the pane states as its highest-priority notice (it is the
only one in that slot that is a fault rather than a fact) and `GET /api/sessions/{id}/state-log`
serves under `console`, alongside an on-demand process census.

**Two independent detectors reach the same verdict**, because their blind spots differ. The
shim reporting its own child outliving it is direct proof and needs no prompt; a wrapper killed
hard enough to run neither an `atexit` nor a console handler reports nothing, and the
shell-prompt path catches that one. OSC 133 prompt markers are now consumed for a promoted pane
too (they were previously parsed only for shells), so a profile carrying breakpoint markers and
no cwd reporting is covered as well as one carrying OSC 7.

**The promoted CLI's pid comes from the shim first, `cli_state` second.** The shim's report is
the launch itself speaking and exists for every harness; `cli_state` describes a *conversation*,
and a stale one can name a pid Windows has already recycled. Both are cleared at every run seam
(`_reset_console_identity`) for the same reason.

**The launch window is published.** A pane reads as `shell` until the daemon can bind the
conversation - measured at ~10 s on the frozen app - and every rule keyed on the backend answers
for a shell during it, while an agent's composer is on screen and the CLI is running its
terminal capability probes. `SessionRecord.agent_launch_pending` carries the harness the
detector has seen launching, and the browser resolves *input encoding only* against it
(`frontend/src/inputBackend.ts`): Shift+Enter, paste bracketing, the leading-newline repair,
and protocol-response suppression. Mobile keyboard Enter stays keyed on the promoted `backend`
alongside the pinned Send button (`mobilePinnedSend`): flipping mobile Enter to a newline on
`agent_launch_pending` alone intercepts Enter while the user is still typing `claude` at a
shell prompt and leaves remote shells that never promote locally with no submit path. Everything
the promotion actually changes - transcript, tokens, resume, branch, width envelope - stays
keyed on `backend`, because those need a bound conversation and this is only evidence one is
coming. Two candidates
resolve to nothing rather than a guess, on the same grounds the daemon's own promotion refuses
an ambiguous match.

**A pane-placement hint is a request recorded on the session, never layout** (2026-08-30).
`request_spawn(pane="split_horizontal"|"split_vertical")` stamps `SessionRecord.pane_hint`,
one-shot: panes are per-device browser state on purpose, so the daemon only records what was
asked for, every browser viewing the Project sees the hint on the session row and races
`POST /api/sessions/{id}/pane-hint/claim`, and the claim clears it atomically - the winner
opens the split through the ordinary `openInSplit` path, the losers read an empty hint and do
nothing, and with no browser open the hint simply expires unclaimed while the session appears
in the sidebar as ever. Splitting and starting stay separate verbs; the spawn succeeds
identically whether or not anything ever claims the hint. Only a visible browser tab competes,
so a background tab cannot rearrange a workspace nobody is looking at.

**A promoted pane must be indistinguishable from a directly-spawned one, and was not.**
Measured 2026-08-27 after the promotion work shipped: a shell promoted around a typed `claude`
still submitted on Shift+Enter. The pane's terminal is built in an effect keyed on `session.id`
that deliberately never re-runs on a backend change, so everything it closed over stayed frozen
at `shell` - Shift+Enter and paste bracketing, the "Copy last reply" gate, the scrollback-repaint
request, the Codex column-floor policy, and the DOM-only renderer choice. A directly-spawned agent
never showed it, because its first render already carried the right backend. The repair is
structural rather than per-call-site (`technical/frontend/packages/terminal.md`): the effect may
not read a backend off the captured prop at all, and the renderer - the one choice made once, at
construction - drops its WebGL surface on promotion instead.

## Key files

- `src/swe_mux/session.py`
- `src/swe_mux/console_contention.py` (the rules, pure, plus the process census)
- `src/swe_mux/agent_launcher.py` (the shim: console hold, lifecycle reports)
- `frontend/src/inputBackend.ts`, `frontend/src/consoleContention.ts`
- `src/swe_mux/pty_host.py`
- `src/swe_mux/supervisor.py`
- `src/swe_mux/supervisor_client.py`
- `src/swe_mux/scrollback.py` (`tail_bytes()` reads the end without joining; `tail()` is
  the replay budget; `bytes()` is full retention)
- `src/swe_mux/session_recovery.py`
- `src/swe_mux/git_projects.py`
- `src/swe_mux/spawn_contract.py`
- `src/swe_mux/search_path.py` (PATH normalization for sessions and the daemon)
- `src/swe_mux/adapters/`
- `frontend/src/App.tsx`
- `frontend/src/TerminalPane.tsx`

## Relates to

- `session-recovery.md`: what survives when the PTY owner dies too.
- `projects.md`: canonical ownership and Project registration.
- `project-resources.md`: Project-owned notes.
- `history.md`: durable agent-run lifecycle.
- `project-actions.md`: trusted multi-session task launch.
