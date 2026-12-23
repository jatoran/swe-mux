# Process ownership and previews

## What it is

- Per-session descendant attribution and bounded resource/listener snapshots.
- Explicit preview leaves for a detected or user-approved literal-loopback development server.
- Static document previews: a directory of the Project checkout served by the daemon itself,
  through the same registry and the same `/preview/<id>/` route, with no process and no port.

## Ownership and actions

- Windows assigns every root PTY process to the daemon kill-on-close job and also attempts
  a nested per-session Job Object. PID plus process creation time prevents PID-reuse errors;
  periodic `psutil` reconciliation records descendant appearance and exit. The assignment
  result, parent lineage, Project/run owner, first/last seen, exit evidence, command hash,
  and confidence persist as bounded observations; command text does not.
- The PID+creation-time rule covers the **root** too. Ended sessions stay listed (the user
  keeps them for scrollback) with `record.pid` never cleared, so collection skips any session
  in `exited`/`crashed` outright, and for a live one verifies the root's creation time against
  the value captured at spawn (`SessionRecord.root_started_at`) before walking the tree.
  Without that gate a recycled root pid attributed an unrelated process tree to the dead
  session as `active`/`high` evidence — persisted, listed in the fleet, emitting
  `listener_detected` under the wrong session, and offering terminate on it. Sessions adopted
  from a supervisor predating the field have no reference and fall back to pid-only.
- The parent walk validates creation-time causality on **every edge**, not only against the session root.
  A child that predates its current parent names a recycled dead-parent PID and the entire foreign branch is rejected.
  Root-relative validation alone is insufficient because both the recycled parent and foreign child may postdate a long-lived session root.
- **A downward walk cannot reach a detached descendant, so job membership is a second
  attribution source.** Windows neither re-parents an orphan nor clears the dead pid from
  its ppid field, so once an intermediate parent exits its children are permanently
  unreachable from the session root. That is the *normal* outcome for anything an agent
  starts to outlive one tool call: Codex's shell tool runs one-shot and must detach
  (`Start-Process`), where Claude's holds the parent open for the command's whole life.
  The visible symptom was a Codex session serving a live dev server that swe-mux reported
  as zero listeners, which meant no Process candidate, implicit Preview route, or clickable route, while the
  identical thing under Claude worked. Each session's nested Win32 job is therefore
  queried (`JOBOBJECT_BASIC_PROCESS_ID_LIST`) and its members unioned into the walk.
  **This is not known to fix the Codex case — see § Detached servers: what is and is not
  known.** It is retained because it is correct for whatever it does catch and costs
  nothing when it catches nothing, not because it was shown to solve the reported bug.
  The server it missed is attributed by a third source, the `MUX_SESSION_ID` it inherited
  (same section).
  Membership is a *stronger* claim than the parent chain, not a fallback: a process enters
  a job only by being spawned inside one, and Windows drops a pid the instant it exits, so
  a recycled pid cannot appear by coincidence. Job members are consequently not re-filtered
  against the root's creation time the way mapped children are, and are not traversed for
  children (their children are already members). They carry
  `evidence_reason=live_job_object_member` so a parentless row reads as "detached,
  job-owned" rather than "lineage not sampled", and they are subject to the same
  interrupt/terminate rules — correctly, since closing that job already kills them.
- **Job evidence never outranks the root fingerprint.** The job handle is keyed to the
  session, so a root that fails its creation-time check discards the job's answer with the
  rest of the attribution. The lookup happens only after that check passes.
- The job handle lives wherever the PTY does. A supervisor-owned session keeps it in the
  supervisor (a daemon-held handle would kill the tree on daemon exit and defeat session
  survival), so the daemon fetches membership over a `job_pids` RPC; a daemon-owned PTY
  reads its own. The message is deliberately **not** gated on `PROTOCOL_VERSION`: bumping
  it would stop a new daemon from driving the already-running supervisor and orphan every
  live session over an attribution nicety. An older supervisor answers "unknown message
  type", which degrades to "no job evidence" and the parent walk alone. A failed refresh
  keeps the previous map rather than blanking it, so an RPC hiccup cannot flicker a
  Preview tab off and back.
- Snapshots cap retained records and expose parent, executable label/command, start/exit,
  CPU, RSS, listeners, and measurable warning conditions. The inspector nests descendants
  by PID/parent PID; processes whose parent is outside the owned snapshot remain visible as
  roots. A no-output or high-resource label is diagnostic only; swe-mux never claims a
  server is hung or auto-kills it.
- Stable provenance records `attribution_version`, `attribution_source` (`session_root`, `parent_walk`, `job_membership`, or `inherited_environment`), `last_attributed_at`, and `last_job_confirmed_at` independently of mutable evidence state/reason.
  Process actions and server presentation require current-version ownership.
  swe-mux's own processes are reserved from session ownership, and equal-strength claims from multiple sessions are quarantined rather than assigned arbitrarily.
- **"swe-mux's own" is an identity, not a descent.** Reservation used to mean "a descendant
  of this daemon", which the desktop shell is not: it is the daemon's *parent*, and after one
  `reload-daemon` the successor daemon's parent pid belongs to the outgoing daemon and is dead
  within the second, so no live chain reaches the shell at all. A redeploy run from inside a
  session - the flow `CLAUDE.md` calls safe - therefore left the shell attributed to that
  session by the parent walk, and when the session was killed the shell escalated to
  `suspected_orphan` with Terminate armed on it. It was the live UI window (observed
  2026-08-31).
  Three sources now answer the question together, because no one of them sees all of it: the
  descendant walk finds what this daemon started, the ancestor walk finds the shell while that
  link is live, and an **exact match on the executable file this daemon is itself running**
  finds it afterwards, along with its WebView2 host. The image test is deliberately not a name or a directory match - the
  frozen shell, daemon and `--daemon-child` successors are all literally the same file, and
  nothing else on the machine runs it. It is also gated on `sys.frozen`: running from source
  `sys.executable` is a shared `python.exe`, and reserving on that would strip real session
  processes out of the fleet, so a dev daemon keeps to the walks alone.
  One exclusion is load-bearing: `swe-mux.exe -m swe_mux.<module>` is a helper an agent
  session spawned in its own tree (`hook_client` runs on every tool call). It shares the image
  and stays session-owned. `packaging/redeploy_desktop.py` draws the same line before killing
  anything, for the same reason.
  **Reservation and enumeration are separated on purpose, and the cost is why.** A claim is
  answered by testing the image of the pid being claimed - immediately, on a handful of pids,
  never on the machine. *Finding* a shell nothing points at needs a whole-machine scan, and
  constructing a `psutil.Process` is the most expensive operation in this file, so that scan
  runs once a minute against a long-lived shell rather than once per five-second tick, filtered
  on the image's file name before the exact-path check runs. A pid leaving the system parent
  table forces an immediate rescan, so a dead shell is never enumerated - and never becomes a
  recycled pid enumerated as swe-mux - for the rest of the interval. Nothing about attribution
  waits on the cadence; only what the runtime footer can see does.
  On Windows a Toolhelp process snapshot supplies the basenames in one pass with the GIL released.
  Only matching candidates need full path and helper-command verification.
  A snapshot failure retains the previous candidates and skips the expensive per-process executable lookup.
  The upward edges deliberately carry **no** creation-time check, unlike every downward one.
  There a recycled parent pid splices in a process that is not ours; here the edge is only
  followed to a pid the image test has already declared ours, and a recycled pid running our
  own executable is swe-mux whether or not it is really this daemon's parent. The check could
  not change an answer, so it is not written.
- **The supervisor is reserved and is a traversal boundary in the same breath.** It parents
  every live session, so a walk that descends *through* it absorbs the whole fleet. It is
  reserved by pid - the daemon knows it directly, which matters because it is spawned to break
  away and outlives daemon restarts - and never traversed. The hazard is not only the recycled
  parent link recorded above: a freshly spawned supervisor genuinely is a child of the daemon
  until the next restart leaves it parentless.
- **The daemon footer reports all of swe-mux, not the daemon's descendants.** It read
  `processes: 1` on a frozen app whose shell alone held 69 MiB, because the shell, its
  WebView2 host and the supervisor were all outside the descendant walk. Same root cause as
  the mislabel, so it is fixed by the same definition.
- Ownership rejections emit bounded command-free diagnostics in the process snapshot and structured rolling daemon log.
  Diagnostics cover causally impossible edges, infrastructure contamination, ambiguous multi-session claims, and legacy-evidence retirement.
- Descendants leaving the current tree become `escaped`. After an ended root session's
  configurable grace, a matching survivor becomes `suspected_orphan`; swe-mux never
  auto-kills it. Startup revalidates persisted fingerprints and marks PID reuse or
  unverifiable ownership stale. Startup restores only fingerprints that might still be
  running: an already-exited durable record cannot become live again, so republishing it
  would fill the fleet with a previous daemon run's dead processes.
- Persisted evidence written before edge-causal attribution is version 1.
  On upgrade, every currently reachable tree or Job Object member is rewritten as version 2; an uncorroborated version-1 survivor is marked stale with `ownership_rejected`, and its listeners are cleared without signaling the OS process.
- The orphan grace is measured from a `root_ended_at` stamped **once**, on the first pass
  that observes the root ended. Its value is the session record's last activity while that
  record still exists, and otherwise the previous pass's `last_seen` (which after a restart
  is the previous daemon run's). Deriving the deadline from `last_seen` on every pass — as
  it once was — made it track the current time, so the window slid forever and a survivor of
  a session the manager had already dropped could never leave `escaped`. A root that comes
  back clears the stamp.
- The fleet and session snapshots report running processes. Ended records are excluded
  unless `include_ended` is requested, and a session with no remaining process is dropped
  once it is no longer live. This is a display and payload boundary, not a retention change:
  ended records still reach `process_evidence`, still appear under `include_ended` for the
  current daemon run, and were already absent from every resource total. Every live
  observational state, including `escaped`, `suspected_orphan`, and `inaccessible`, is by
  definition not ended and therefore always visible.
- Interrupt, terminate-process, and terminate-tree include the durable identity fingerprint
  and re-check PID creation time plus live ownership immediately before acting. A request
  for a PID owned by another session or a reused fingerprint is rejected.
- **The action gate re-derives whether the target is swe-mux itself rather than reading it
  off the row's evidence**, and refuses on the answer. This is deliberate duplication: the
  reservation above is what should make such a row impossible, and the gate is what has to
  hold when it does not. A mislabelled desktop shell offered "Terminate tree" is the UI
  closing itself and its WebView2 host, which no amount of correct escalation elsewhere
  excuses. The two are tested separately for that reason.
- Terminating a root process can correctly leave its session in `crashed`, but session
  finalization releases the ended ConPTY host. Its `OpenConsole.exe`/`conhost.exe`
  infrastructure member therefore disappears from daemon accounting while the terminal's
  scrollback and exit evidence remain available.
- If optional process inspection support is unavailable, the API returns a typed diagnostic
  and all terminal/session behavior continues.
- `interrupt` on the session root writes Ctrl-C to its PTY. On Windows a non-root descendant
  gets `CTRL_BREAK_EVENT` (psutil rejects SIGINT there, which made the action unusable for
  every descendant on the primary platform) and a typed "cannot be interrupted; use
  terminate" error when even that is not deliverable — never a raw psutil failure.
- `terminate_tree` terminates the descendants of a root whose PID *and* creation time were
  just revalidated. Matching children against the last sample's owned set by raw PID let a
  child that respawned since (a dev server restarting) survive the action while the user
  believed the tree was gone.
- **Inspection is one surface in two shells.** `ProcessFleetView` is the surface; the
  **Resources dialog's Processes segment** and the **Processes drawer tab** are shells around it. They differ in chrome and in
  default scope, and in nothing else — the tab draws the same process trees, parent lineage,
  evidence state/reason/confidence, listener and Preview rows, ended toggle, add-preview-by-URL,
  and the same guarded interrupt/terminate/terminate-tree.
  The tab adds exactly two things: it opens scoped to the active Project, and it marks the
  focused terminal's session and pins it to the top of its Project.
  Its footer button reopens the same view as the full-width dialog.
  The tab ships **hidden by default**: the dialog covers the terminal, so this tab is not
  redundant with it, but "what is this session running" is asked rarely enough not to spend a
  permanent rail slot on for someone who has not shown it (`ui.md`).
  This replaced a watch/act split in which the tab drew per-session rollups and could terminate
  nothing. The defence of that split was that a two-click destructive confirm in a 300 px column
  is how the wrong tree gets killed — an argument about *layout*, not about *capability*, and it
  is answered by layout: `.process-fleet-view` is a CSS container, and the column renders the
  same narrow layout the modal already used on a phone, with the same two-press confirm. What
  the split cost was that the surface open beside a terminal could not answer what was running
  under it, so every investigation ended in "now open the other one".
- Because trees and evidence are absent from the reduced `/api/processes?summary=1` projection,
  the drawer tab no longer reads it; it subscribes to the full snapshot like the modal does.
  The summary projection remains, and remains what the always-mounted sidebar rail polls
  (see § Sampling cost) — that is the poll whose payload size mattered, and it is unchanged.
  The full-snapshot poll is **refcounted and shared** (`processFleetFeed`): one request per tick
  per distinct scope, however many surfaces are drawing it, so a tab selected in both drawer
  stacks with the modal open over it is still one read. A surface with no subscribers polls
  nothing, and its last result is held only long enough (6 s) to survive a tab switch, so
  reopening redraws instantly and nothing older is ever drawn as live fleet state.
- A Project scope excludes the daemon/infrastructure group on both shells: the swe-mux runtime
  belongs to no Project, so a scoped view that listed it would report something the scope says
  is not there. Scoped totals are likewise recomputed from the rows on screen; only the
  unscoped line is the daemon's own totals plus the runtime bucket, which is the figure that
  reconciles with the sidebar's resource summary.
- Loopback listener rows are deduped by port, preferring the IPv4 form, so a server bound to
  both stacks is one previewable row rather than two rows for one endpoint.
- The drawer tab's stored scope distinguishes **unset** (`null`) from **every Project** (`''`),
  through `resolveProjectScope`. Unset resolves to the Project the drawer is sitting beside, so
  the tab follows a Project switch instead of pinning whichever was active when it opened.
  Collapsing the two made `All projects` unselectable: choosing it stored a falsy value that
  read as unset and snapped straight back to the active Project.
- **The inspector draws one line per process, and expands for the rest.** The line carries what
  you scan for — executable, PID, the command with its own executable stripped off the front,
  live CPU/RSS, and network counts only when there are any — plus anything abnormal.
  Its expander carries what you read before acting: the full command, parent, evidence
  reason/confidence, attribution, verification and first/last-seen times, listener and connection
  detail, warnings, and the actions themselves. Putting interrupt/terminate behind the same
  expander is deliberate: the evidence a destructive action depends on is then on screen at the
  moment it is pressed. Printed unconditionally that was six lines and ~120 px per process, so
  one session filled the panel and a phone showed one process at a time; it is now ~24 px on a
  desktop and two wrapped lines at column width.
- Redundancy is stripped rather than repeated at every level. `active` is the state of nearly
  every row, so it is a coloured dot and only the other states get a badge — a badge appearing at
  all means something is wrong. The parent PID is a detail, not a column, because the tree
  already draws that edge. A session heading does not restate the Project heading directly above
  it, and its rollup is suppressed when the session has a single live process, where it would
  only restate the row beneath it. Loopback listeners and registered Previews are single rows
  with their actions inline, not headed sub-lists.
- The inspector opens from session/terminal right-click, the drawer tab's `Open full width`,
  sidebar
  `: menu` Resources, the app menu's `Resources…` row, the sidebar's resource chip, or the
  command palette (`processes.all`, unchanged). The pane header's `proc` chip is gone: it was
  the only pane tool with no state of its own, and the drawer tab covers what it was for. Fleet
  mode uses the coherent all-session
  snapshot when available and falls back to aggregating session-scoped snapshots for an
  older running daemon; listener rows expose the preview action at the point of discovery.
  The coherent snapshot also exposes daemon/infrastructure members as a separate tree with
  PID, parent, executable/command, CPU, RSS, and network detail. These rows are observational:
  they allow PID copy but never interrupt/terminate actions against the swe-mux runtime.
- The bottom-sidebar resource summary reuses the cached fleet snapshot and reports normalized
  whole-system CPU utilization alongside aggregate RSS for owned session and daemon processes.
  It leads with a live session count, which comes from the session fleet rather than from this
  snapshot: it is the one figure in the row that survives process inspection being unavailable
  (`features/ui.md`). The row carries no process count (removed 2026-10-18); that figure is
  in the popover the row opens.
  System CPU comes from deltas between cumulative OS CPU counters and therefore stays on the
  familiar 0–100% whole-machine scale regardless of logical processor count.
  The first sample is unavailable until a second counter reading establishes an interval.
  The anchored viewport popover keeps to three figures - system CPU, one RAM box, and the
  owned process count - and links to the Resources dialog's Processes segment for detail;
  per-Project, daemon/infrastructure, and duplicated-tooling breakdowns were removed from it
  (2026-08-26) to keep it small.
  Its top CPU figure is system-wide; memory and process counts remain explicitly owned, the
  RAM box preferring the reclaimable (unique-set) total the open panel samples over the
  working set.
  Daemon accounting still includes the daemon plus descendant infrastructure PIDs not already
  attributed to a session, preventing double counting in that owned total.
  Process Fleet totals use that same additive owned bucket, so its count and usage reconcile
  with the detailed rows rather than the system-wide sidebar CPU figure.

## Detached servers: what is and is not known

A server an agent starts to outlive one tool call is routinely **detached**: its launching shell exits, Windows neither re-parents the orphan nor clears the dead pid from its ppid field, and the server is unreachable from the session root.
No listener under the session means no Process candidate, no implicit Preview route and no sidebar row.
It happens under both agent CLIs.

- Codex (measured 2026-08-03): its shell tool runs one-shot, so a server is started with PowerShell `Start-Process` from a `pwsh -NonInteractive -EncodedCommand` call that exits about a second later.
- Claude Code 2.1.337 (measured 2026-12-06 in the recording studio): its background shells now detach too.
  A Vite server Claude started had a dead parent and was not in the session's job, so it got no row, no route and no Preview, and it outlived its session.
  Until that version Claude's Bash tool kept a `bash.exe` alive as the parent for the command's whole life, which is why this used to be a Codex-only symptom.

### Attribution by inherited identity

What a detached server keeps is the environment it was started with, and every session is spawned with its own `MUX_SESSION_ID` (`session.py`).
That signal survives any process topology, so it is the third attribution source, after the walk and job membership (`ProcessInspector._collect_inherited`, the operator's decision of 2026-12-06, engineering roadmap Q66).

- **What is read.** Only a process holding a loopback listener that no session's walk or job claimed this pass.
  An ambiguous claim stays quarantined rather than being settled by the environment.
- **What is never read.** swe-mux's own processes (`_is_infrastructure`), and anything whose environment cannot be read (another user's, a protected one), which is remembered as no claim.
- **When it counts.** Only for a live session whose root started before the process (`root_started_at`), so an identity cannot be credited to a session that could not have passed it on.
  An unknown id - another daemon's session, or one this daemon forgot - is no claim.
- **What it yields.** An ordinary owned row with `attribution_source = "inherited_environment"`, `evidence_reason = "inherited_session_environment"` and `confidence = "medium"`, and it is server-eligible.
  Medium, because the variable is inherited at any distance and read from the process rather than from the OS's own bookkeeping.
- **What it does not do.** It never lowers a process's priority, unlike the walk: a long-lived app launched from a pane carries the variable too, and a row is a weaker act than a priority change.
- **After the session ends.** No new row is created for an ended session; a row it already built ages through `_revalidate_unseen` like any other (`escaped`, then `suspected_orphan`), which is how a server that outlived its session stays visible.
- **Cost.** One handle and one environment read per process life, keyed by pid and invalidated by a changed parent (the same pid-reuse signal `_handle` uses) or a changed creation time.
  At most `MAX_INHERITED_READS_PER_PASS` (16) unread listeners are read per pass, so a first pass over a host full of listeners spreads its reads over the passes after it.

**The identity is trustworthy only because swe-mux stops passing its own on.**
The daemon is launched from inside a session by the designed redeploy flow, and it used to keep that session's `MUX_SESSION_ID`, hook URL and hook secret for life (measured 2026-12-06: all four processes of the frozen app carried the redeploying session's id).
Everything it started outside a session then claimed to be that session.
Two rules close it:

- Every process swe-mux launches outside a session (the desktop shell, the daemon, the worker, the terminal gateway, a redeploy's relaunch) is started from `spawn_contract.scrub_session_markers`, which drops Claude's markers and swe-mux's own `MUX_SESSION_IDENTITY_ENV`.
- The daemon removes any inherited identity from its own environment at startup (`__main__._shed_inherited_session_identity`, logged with the id it shed), so a daemon started by hand from a pane is clean too.

`MUX_SESSION_IDENTITY_ENV` is held to exactly the `MUX_*` keys a session's spawn writes by `tests/test_spawn_contract.py`; configuration such as `MUX_DATA_DIR` passes through.

### Job membership: confirmed and not established

- The supervisor `job_pids` RPC works end to end and returns real membership.
- `bash.exe` descendants of a session's `claude.exe` **are** in that session's job, so job capture works in general.
- There is a race, not a guarantee: reconcile runs every 5 s and a launching shell lives about 1 s, so a pass occasionally catches a server while its parent is alive and retains it as `escaped`/`suspected_orphan`.
  It essentially never wins, and inherited identity is what closes the gap now.

**Not established: whether a `Start-Process` child lands in the supervisor's nested per-session job.**
An isolated bench (one self-created `BREAKAWAY_OK | KILL_ON_JOB_CLOSE` job, root → pwsh → `Start-Process` grandchild) showed the grandchild *was* in the job and died on job close.
That did not reproduce against a live session, because nothing spawned from Claude Code's Bash tool is in the session job (sandboxed, unsandboxed, or a plain `subprocess.Popen` child), so there was no foothold inside the job to launch from.
The reason was measured on 2026-12-07 and is swe-mux's own: the session Job permits breakaway, and the MSYS2 runtime under Git Bash (which Claude Code's Bash tool runs in) requests breakaway for every child whenever its Job permits it, so everything that shell starts leaves the Job and outlives the session (`technical/backend/packages/runtime-rules.md`, "Open gap").
Testing it properly needs a real Codex session performing a real detached launch, with `job_pids` sampled against the resulting pid.

### Declaring a server by hand

An agent or a person can still register a server directly, through the same `approved` path a terminal link click uses:

```
POST /api/previews {"session_id": "<sid>", "url": "http://127.0.0.1:<port>/", "approved": true}
```

The modal inspector's add-preview-by-URL takes that path.
An agent-declared convention (a line in `CLAUDE.md`, or a `register_preview` MCP tool) was the alternative to inherited identity and was not chosen: it depends on every agent remembering it, while the environment does not depend on the agent at all.

## Sampling cost

The reconcile loop runs on every live session tree every few seconds, so its cost is paid
forever and lands on the daemon's event loop. Two properties keep it cheap:

- **One parent map per pass.** `Process.children(recursive=True)` snapshots every process on
  the machine, so calling it per session root re-walked the whole table N times a tick. A
  single `psutil._ppid_map()` builds one parent/child index that serves every root and the
  daemon tree. It is a private psutil API; if it disappears the walk falls back to
  `children(recursive=True)` per root.
- **A parent map is not a process tree.** Windows never clears a dead parent's pid from a
  child's ppid field and recycles pids aggressively, so the map contains parent links that
  were never real. The walk therefore rejects any child created before its current parent and
  does not traverse through it. Root-only comparison misses a foreign long-lived process that
  postdates the session root but predates a recycled intermediate parent. Skipping this guard is
  not a stray extra row: one stale link made the PTY supervisor look like a descendant of a
  single session, and since the supervisor parents *every* session, that session absorbed the
  whole fleet (34 processes, three `claude.exe`, another session's listeners) while its
  siblings reported zero. Any future change to this walk must keep the creation-time guard.
- **The walk is also where the fleet is kept below the daemon.** Each session-owned process
  the pass touches is held at or below `session_process_priority` (`process_priority.py`), one
  `GetPriorityClass` read per process and a set only when something is above target. The spawn
  path lowers a new root so its children inherit the class; the pass is what reaches a tree
  adopted from a previous daemon and a child that raised itself. Nothing is ever raised, and
  `/api/diagnostics/background` reports the counts under `process_priority`.
- **Handles and identity are cached, not rebuilt.** Constructing a `psutil.Process` is the
  most expensive single operation available (it re-queries the process to validate identity),
  and `cmdline()` is a remote-PEB read. Neither a process's name nor its command line changes
  while it lives, so both are read once per handle and reused; only `cpu_times` and
  `memory_info` are re-read per pass. Handles for pids that left the tree are dropped, so a
  pid always re-enters through fresh construction.

Together these took a five-session pass from **~930-1110 ms to ~22 ms**. That is not merely a
CPU saving: psutil's Windows calls hold the GIL, so the old pass starved the event loop for
roughly a fifth of every 5-second cycle, and the visible symptom was terminal input that
lagged and then caught up in a burst. Anything added to this loop must respect the same rule —
per-tick work is restricted to attributes that actually change per tick.

Identity safety does not depend on the cache. A pid whose parent changed between passes is
proof of recycling and rebuilds its handle; `_revalidate_unseen` constructs fresh handles for
everything that fell out of the walk and is still running; and every process action re-checks
creation time against a freshly constructed handle before acting.

What a pass never does is ask psutil about a process that has gone. On Windows psutil confirms
"no such process" by enumerating every pid on the host with the GIL held (27 ms, against 0.045 ms
for a live pid), and a fleet whose tools start and finish short-lived children would pay that
once per exit. The pass's own process table answers first: a retained row whose pid it lacks
is marked exited, and a job member it lacks is skipped, because the membership list is read
from the supervisor before the table is taken and a member missing from the later read has
exited in between - the usual fate of a short-lived tool child, and where nearly all of these
lookups came from. A pid the table lists but that has exited since (a child that finished while
the pass was walking) is answered by `host_metrics.process_exited`, one `OpenProcess` and a
zero-timeout wait with the GIL released, before any handle is built
(`development/archive/DAEMON_LOAD_ISOLATION.md` item 6).

### Where the pass runs

Every psutil call above holds the GIL on Windows, and under fleet load the pass was the thread holding it through the daemon's worst stalls (`development/archive/DAEMON_LOAD_ISOLATION.md` items 4 and 11).
So while the worker process is ready (`design/features/worker-process.md`), the pass runs there, on an instance of this same `ProcessInspector` inside `process_service.py`, and the daemon's `owned` becomes a mirror of it.

- **What crosses.**
  Each pass the daemon sends the eight session-record fields a pass reads (`SESSION_FACT_FIELDS`: id, pid, state, root creation time, Project, run, job assignment, last activity), the supervisor's job-pid map, the supervisor pid, its own pid, the orphan grace and the priority target.
  The worker sends new processes in full and changed fields for known processes, including the final exit.
  After encoding an exit it forgets the record and its comparison baseline together.
  The daemon retains exited records for 24 hours and prunes them on successful background passes.
  Each reply also carries daemon resources, the machine-wide listener index, system CPU, priority counts and any changed ownership diagnostics.
- **What stays.**
  Everything that reads the result is unchanged and in the daemon: listener events, the background-annotation clear, `process_evidence` persistence, snapshots, previews and fleet intelligence all read the mirror.
  The delta is decoded in a thread and applied on the loop, so no reader sees a process half-updated.
- **The worker is loaded before it samples.**
  A new `WorkerHost.generation` receives only records without an exit time and the ownership diagnostics.
  Each `processes.load` request carries at most 1 MiB and waits for acknowledgement before the next chunk.
  The worker validates the transfer ID, byte offset and total, replaces its state only after the final chunk, and refuses sampling during a partial load.
  A new first chunk supersedes an abandoned transfer.
  An interrupted pass or a patch for a missing process invalidates the synchronization and forces a fresh load on the next pass.
- **A read never waits on a pass in the worker.**
  The background loop keeps the mirror within a cadence of the live tree, so a non-forced read answers from it; only an action (and a forced Preview registration) asks for a fresh pass.
  In-process, where a pass costs the reader no IPC round trip, a stale read still samples as it always did.
- **Host walks in the worker run one at a time.**
  The pass and the ghost-window sweep share the worker's `host_scan_lock`: on two threads they took one GIL in turn, and the sweep needs it once per top-level window, so under load a 4 ms sweep took 290 ms and a pass about 0.6 s.
- **While the worker recovers, the daemon serves the last good readings.**
  A failed or unavailable pass skips listener events, annotation changes and evidence writes.
  The startup pass waits up to 30 seconds for the worker and carries startup revalidation forward until a pass succeeds.
  Only disabling worker mode or running a standalone inspector enables in-process sampling.
  A forced ownership check fails closed while inspection is unavailable, and the daemon never retries a lost action reply by signalling the process locally.
  Optional port-conflict and unique-memory probes can be unavailable during recovery.
- **Actions, port-conflict probes and unique memory go to the worker too**, because they need its handles and its process table.
  An action is verified and delivered there; the one exception is interrupting a session root, which goes through that session's PTY, so the worker verifies the root and the daemon writes the byte.
  A refusal there is the same `ValueError`, and the same 400, that it is here.
- **`/api/diagnostics/background` → `process_sampling`** reports pass location, deferrals, failures, transfer sizes and the last successful pass (`design/interfaces.md`).
  `process_priority` reports the worker's counts while passes run there, because the worker holds the handles it lowers.

### Persisting evidence

Every tenth second or so the pass mirrors the retained set into `process_evidence`, and the retained set is mostly processes that already exited.
Measured on 2026-09-24 against a daemon up for weeks: 7,484 retained processes, 7,377 of them exited, every one re-serialized through `dataclasses.asdict` on the event loop and rewritten each pass.
That was about three quarters of the loop's busy time, in multi-second blocks, and it was the input lag and brief unresponsive spells a long-running daemon showed.
Three rules replace it:

- **Only a changed row is written.**
  `ProcessInspector._persisted` keeps each process's `observation_fingerprint()` from its last successful write, and a pass writes only processes whose fingerprint moved.
  An exited process stops changing, so it is written once more when it exits and then never again.
  The fingerprints are committed only after the store accepts the rows, so a failed write is retried in full rather than silently skipped.
  A process that leaves `owned` leaves the tracker too, so a restored or re-adopted one is written again.
- **The projection is built off the loop.**
  `_changed_observations` runs in a worker thread under `_sample_lock`, which is also what stops a collection pass from mutating a process halfway through being read.
- **`observation()` is the stored row and nothing more.**
  It carries exactly the fields `OperationalTelemetryStore.record_process_observations` reads; CPU, memory, listeners and connections are live readings, not evidence, and are not persisted.

`OwnedProcess.snapshot()`, which every `/api/processes` read still calls per process, copies its fields one level deep instead of calling `asdict`.
The nested values are lists of flat dicts and one list of strings, so the result is equal to what `asdict` produced, and `tests/test_process_observation_persistence.py` asserts that equality rather than trusting it.

## Memory reporting

`memory_bytes` is RSS, which on Windows is the working set and therefore counts each shared
page once per process mapping it. Summed across a session tree it overstates the real
footprint substantially — a measured fleet read 5.07 GB summed RSS against 3.32 GB summed USS.
Unique set size is the honest figure but costs roughly 200x an RSS read because it walks every
working set, so it is never sampled on the reconcile cadence. `GET /api/processes?unique_memory=1`
adds `memory_unique_bytes` per process, per daemon member, and in totals; the resource popover
requests it only while open and the background rail poll never does. A total is reported only
when every contributor supplied one, because a partial sum would read as a real but too-small
number rather than as "not sampled".
The always-mounted rail polls the summary projection every 10 seconds.
Fleet and keybinding safety refreshes run once per minute and event-driven invalidation remains
the primary refresh path.

The popover also names **duplicated per-session tooling**: language servers are per-session, so
N sessions open on one repo run N independent indexes of the same code. On a four-session
project that was the largest addressable line item and invisible in a flat process list, where
every copy is just another `node.exe` under its own session. The panel reports it and nothing
more — swe-mux does not reap or share language servers.

## Preview contract

This section is the `loopback` kind. The `static` kind shares every surface above the fetch
and differs where § Static document previews says it does.

- Registrations identify one endpoint within a canonical Project and record the live session
  that actually owns its listener. The URL must use literal
  `127.0.0.1` or `::1`, or `localhost`, which is resolved to one of them before anything is
  matched, recorded or dialed; it must contain no credentials (a query or fragment belongs to the page,
  `entry`, and never reaches the proxied origin), and either match the host
  and port of a listener owned by some session in that Project or carry explicit user approval.
  Clicking a URL printed by another session therefore attributes the Preview to the listener
  owner, and the same Project/scheme/host/port can never create a second registration.
- **swe-mux itself is never a Preview destination.**
  `PreviewRegistry` takes a `reserved_ports` callable, which `server.py` wires to the daemon's own port plus every loopback port swe-mux's infrastructure listens on (`ProcessInspector.infrastructure_loopback_ports()`: the supervisor's RPC port and the desktop shell's optional WebView2 debugging port).
  Registration refuses a loopback destination on one of those ports with `PreviewDestinationReserved`, which the transport answers as `409 {"code": "preview_destination_reserved"}`.
  The one exception is a copied Preview link, `http://127.0.0.1:<mux>/preview/<id>/...`: it names a registration that already exists, so registration returns that one instead of refusing.
  Detection skips those ports, `routes_for_project` never emits them, and a mirrored approved entry that points at one is dropped at restore with a warning and the mirror rewritten.
  The browser answers the 409 by opening the original link in a new window, so a swe-mux URL printed in a terminal still opens.
  The reason is not tidiness: on 2026-09-24 an approved registration for the daemon's own origin put that origin in a Project's route table, the runtime bridge then treated every same-origin URL in that Project's previews as a sibling service and re-prefixed it on every mutation, and the desktop app froze because its renderer drew the preview (the bridge's own guard against that loop is the "idempotent and bounded" rule in this section).
- The registry separates route-only identities from listed Previews.
  Automatic listener discovery creates a route-only identity so sandboxed Preview traffic can reach sibling Project services.
  A bounded HTTP probe automatically lists 2xx HTML/XHTML responses, HTML signatures, and relative redirects as browser-facing Previews.
  Authenticated, error, JSON, debugger, tool-bridge, non-HTTP, and unreachable endpoints stay route-only.
  Negative results retry with exponential backoff capped at five minutes and reset immediately when listener process identity changes.
  An agent CLI's own process is never probed and never registered (`PreviewRegistry.agent_cli_process`).
  Any one of three signals identifies it, because the CLI is not always a session's root: an agent session's root pid, the pid the launch shim reported (which also covers an agent started from a shell pane), and `harness_for_command` reading the process's executable and command line (which covers an agent run anywhere in a tree with no report, such as one agent launching another headless).
  A shell or task session's root is never assumed to be a CLI, because there it may be the server itself.
  Its ports are its own plumbing, and the probe is a plaintext `GET /`: agy's two local HTTPS servers log each one as `http: TLS handshake error ... client sent an HTTP request to an HTTPS server` on stderr, which is the agent's terminal, so every probe wrote a line into its screen and the backoff repeated it for the pane's whole life (measured 2026-11-21, the daemon the only client).
  What an agent starts, such as a dev server, is a child process and is still probed.
  A terminal-link click, Processes action, or explicit `POST /previews` also promotes the stable identity to `listed=true`.
- **Test fixtures stay route-only.**
  A server a test runner started is a fixture of the run, never probed and so never listed on its own.
  - Why: a browser-test run starts real servers (Playwright `webServer` entries, a pytest fixture's `http.server`) that answer `GET /` with HTML like any dev server. One sharded Playwright run listed sixteen `server :182xx` rows under one session for the five minutes it ran (open-calc, 2026-12-20).
  - How it is known: the sampling pass reads each new loopback listener's command line and its live lineage, at most `MAX_TEST_RUNNER_DEPTH` (12) ancestors, and matches `processes.command_test_runner` (Playwright, vitest, jest, mocha, Cypress, pytest, `cargo test`/nextest, `go test`, `dotnet test`, `node --test`, `bun test`, `deno test`). `npm test` is deliberately not a runner: it runs whatever the script says, and the runner it starts is matched instead.
  - The walk follows the pass's parent map under the same creation-time rule as every downward walk, so a recycled parent pid ends it, and it stops at any of swe-mux's own processes.
  - A shell (`bash`, `sh`, `cmd`, `pwsh`, ...) is walked through but never matched (`processes.is_shell_name`). Its command line is a script: an agent's Bash tool runs `bash -c "npm run dev & npx playwright test"` as one process, and matching it marked the dev server a fixture (measured live 2026-12-20). A real runner always runs as its own process below the shell, so nothing is lost.
  - The result is `OwnedProcess.test_runner`: the runner's name, `""` for none, `null` while unread. It is read once and carried for the process's life, because a fixture routinely outlives its runner and nothing above it says what it was afterwards. It is not persisted, so a restart re-reads it, and a fixture whose runner has already exited then reads `""`.
  - A listener whose lineage is still unread is reported as `test_runner_pending` and is not probed that pass; a pass reads at most `MAX_TEST_RUNNER_WALKS_PER_PASS` (32) new listeners, so a burst is read over the passes after it rather than listed first.
  - A fixture keeps its route-only identity, so a sibling Preview still reaches it, and Processes names the runner in the row's detail. An explicit action lists it like any other listener.
  - What it cannot see: a runner that exits before the pass first samples its server. That server reads `""` and is probed as it always was.
  `GET /previews` and the sidebar expose listed Previews only.
- A wildcard bind is reported at its loopback address: `0.0.0.0` becomes `127.0.0.1` and
  `::` becomes `::1`, so a server that binds every interface — the default for most dev
  servers — is detected in Processes and previewable by explicit action.
  This states a fact rather than widening
  the boundary, because a wildcard bind does serve loopback; the destination actually dialed
  is still literal loopback and the wildcard address itself remains an illegal destination.
  A bind to one specific non-loopback address is reported verbatim and stays unpreviewable,
  since it genuinely is not reachable on loopback.
- A preview is a real recursive-layout leaf; opening it does not replace or terminate its
  source terminal. The leaf supports refresh, mobile/tablet/fit viewport presets, copy,
  external open, mobile full-screen, and ownership/source status.
- **External opens a real browser tab, including from the installed Android app.**
  The app's own page lives at `/app/` and the manifest's `scope` is `/app/` (`app_page.py`), so `/preview/<id>/` is outside the installed app.
  Android turns an installed PWA into a WebAPK whose link filter is the scope's path prefix on the app's host, with no port in it.
  With `scope: "/"` until 2026-12-06, External's `window.open` was captured back into a second, chrome-less copy of swe-mux with no address bar and no way to reach the browser.
  A preview on another port of the same host would not have escaped, because the filter ignores ports; only a path outside the scope or another host does.
- Clicking a loopback HTTP(S) URL rendered in a terminal registers/activates it as an integrated
  Preview with explicit user approval. `0.0.0.0` and wildcard IPv6 links normalize
  to literal loopback; non-loopback links retain ordinary external-browser behavior. Reopening
  the same Project endpoint reuses its registration.
- **`localhost` is a name for either loopback family, and the daemon resolves it** (`PreviewRegistry.register`, `LOCALHOST_PREVIEW_HOSTS`).
  The browser sends the name unchanged, because only the daemon knows which address the server is bound on.
  Resolution order:
  1. A listener in the Project on that port, at `127.0.0.1` or `::1`, attributes the Preview to its session; a server bound on both resolves to `127.0.0.1`.
  2. With no such listener and explicit approval, the first of `127.0.0.1` then `::1` to accept a TCP connection, for a server swe-mux does not own (WSL, Docker, started elsewhere).
  3. Otherwise `127.0.0.1`.
  - A literal `127.0.0.1` or `::1` link names one address and is never moved to the other family.
  - The failure this prevents: Vite on Windows binds `localhost` as `::1` only, so a link rewritten to `127.0.0.1` in the browser registered a Preview of an address nothing listened on, and the pane opened blank.
- **Both link kinds route there.** Plain-text URLs are matched by the web-links addon; an
  OSC 8 hyperlink carries its destination out of band and renders as a label, so xterm's
  `linkHandler` resolves through the same handler. Without it a server announced only as a
  markdown link — how a Codex TUI renders `[label](http://127.0.0.1:…)` — had no clickable
  route to a Preview at all, since there is no URL text on screen to match. Closing its workspace tab leaves the
  sidebar registration intact; selecting the row or URL again reattaches and activates that
  same Preview leaf.
- A server belongs beside whatever spawned it. Attaching a preview groups it as a tab in the
  region that already holds its owning session, so an agent and the services it started share
  one tab strip; it only falls back to a split when that session has no terminal in the
  layout.
  Every detected loopback listener receives a route-only identity owned by its actual session without opening a workspace tab.
  Browser classification may add navigation without opening a workspace tab.
  Selecting a raw listener in Processes lists, opens, or activates that registered endpoint.
- Sidebar child rows are listed Previews only, in port order, folded into one row past three (`ui.md`, "A session's server rows fold past three").
  Raw listeners are not asserted to be application servers because agent runtimes, browser debuggers, and tool bridges also bind loopback ports.
  Current-version ownership, liveness, and loopback reachability make a listener eligible as a Processes candidate; the browser probe or an explicit action makes it navigation.
  Rejected/stale records, exited records, and non-loopback listeners remain excluded, and a port bound on both `127.0.0.1` and `::1` collapses to one candidate.
  Descendant shells and the full process tree remain visible only in process tooling.
- Preview leaves use `/preview/{registration}/…`; phones and desktop browsers never need
  the development server's raw port. The runtime bridge maps absolute loopback fetch, XHR,
  and WebSocket destinations to other registered services in the same Project, so a frontend
  Preview can reach its backend without treating `127.0.0.1` as the phone. The registered
  origin is immutable per request and
  redirects to another origin are rejected, so the route cannot become a network proxy.
- HTTP methods, bodies, queries, root-relative HTML/CSS/module paths, runtime fetch/XHR,
  EventSource, WebSocket messages, and negotiated HMR subprotocols traverse the bridge.
  Browser Origin is replaced with the registered loopback origin for common dev servers.
- Root-relative `src`/`href`/`action` values created after load traverse the same bridge.
  The injected runtime intercepts DOM attribute/property writes and HTML insertion, with a
  mutation fallback for detached fragments; external, protocol-relative, `data:`, and `blob:`
  destinations keep browser-native behavior.
- **The runtime bridge is idempotent and bounded.**
  Its source is a shipped asset, `src/swe_mux/assets/preview/runtime_bridge.js`, and `preview_transport._preview_runtime_bridge` fills its two placeholders (`__MUX_PREVIEW_PREFIX__`, `__MUX_PROJECT_ROUTES__`) with script-safe JSON in one pass; the template is checked at load to contain each placeholder exactly once.
  Three rules keep a rewrite from feeding itself:
  - A URL that is already a Preview route on the page's own host, and a root-relative `/preview/` value, is returned untouched, so rewriting a rewritten value is a no-op.
  - The page's own origin is never a service, whatever the route table says.
  - Each element and attribute gets at most 16 rewrites per task; past that the bridge stops rewriting it for the task and logs one `console.warn` ("swe-mux preview bridge: stopped rewriting ...").
    The budget is the backstop for a page that fights the bridge (its own observer resetting a value the bridge routes), which would otherwise be two observers answering each other forever.
  The failure these prevent is not a broken preview but a frozen renderer: without them one self-origin route turned every mutation into another mutation, and a sandboxed preview iframe shares its renderer process with the page that embeds it unless site isolation separates them (`desktop-shell.md` § Renderer isolation and recovery).
  `frontend/test/renderer/preview-bridge.spec.ts` runs the asset in real Chromium and fails against the pre-fix bridge.
- Rewriting covers `src`/`href`/`action` attributes **and inline `<script>` bodies**, because a
  module specifier inside an inline script is unreachable by attribute rewriting: the
  `@vitejs/plugin-react` preamble imports `/@react-refresh` that way, and an unprefixed miss
  leaves `window.$RefreshReg$` unset, which makes every transformed module throw and renders a
  blank page. Data blocks (`application/json`, `importmap`, `text/template`) are passed through
  byte-for-byte; only executable script types are rewritten.
- What the bridge cannot fix, it advertises. `window.__MUX_PREVIEW_BASE__` carries the mount
  path (`/preview/{registration}/`) for an app to pass to its router's `basename`. A
  client-side router reads `location.pathname` directly and `Location` is not patchable, so a
  root-mounted router matches no route under the prefix and renders nothing. Apps that ignore
  the global keep working only if all their routes are relative.
- HTTP requests/responses are capped at 10/20 MiB with a 10-second connect timeout,
  30-second per-read timeout, no wall-clock total, and 32 concurrent requests. WebSocket
  connects time out after 10 seconds; messages are capped at 4 MiB with 16 concurrent bridges,
  30-minute idle timeout, and 12-hour lifetime. Clients may reconnect normally.
- Preview responses use `Cache-Control: no-cache` and preserve upstream validators, so a manual
  refresh revalidates same-URL assets instead of requiring a new port to escape an upstream
  `max-age`. Server code without an autoreloader still needs a same-port process restart.
- **The proxy base is the origin; the page is a separate field.**
  A loopback registration's `url` is always `scheme://host:port/`, and the path of the link the
  user opened is `entry`, which is where the pane mounts (`/preview/<id>/<entry>`).
  Clicking a printed link updates `entry` even when the endpoint is already registered; the
  listener scan never touches it, and neither does a root URL that names no page (selecting a
  server in Processes), while a root link the user followed does (`open_page`).
  Before 2026-09-25 the two were one field, and both outcomes were wrong. The scan usually
  registered the server at `/` first, so the click found the existing registration and dropped
  the path, and a preview of `http://127.0.0.1:8766/cart-drawings.html` opened as the directory
  listing on every open - for Claude and Codex alike, depending only on which directory the agent
  served from. When the click won instead, the path became the base: every root-relative asset
  was rebased under it, `/page.html` was requested as `/page.html/` (a 404 on `http.server`),
  and the base never moved again. A mirror written by those builds is migrated at restore.
  The query and fragment of the link are part of `entry` (`report.html?view=yoy`, `#/settings`); until 2026-12-06 both were dropped on the way in, so such a link opened at the page's default view.
- **Pages named for a server: where a new pane opens.**
  An agent announces the page it built in its reply ("ready for review at http://127.0.0.1:48933/marketing-funnel/"), but a Preview the listener scan registered has no `entry`, and before 2026-12-06 its sidebar row opened the server's root on every open.
  - Source: the transcript observer reads each live assistant record (`transcript_view.assistant_message_text`) and hands its loopback URLs to `PreviewPagesService` as a transient event (`preview_pages.py`).
    A transcript rather than the terminal, because it holds the model's text unwrapped; a long URL in a narrow mobile terminal is broken across lines by the TUI that drew it.
    Never from replayed history (a restart does not re-announce), from a transcript followed by elimination (`provisional_observation`), from a Claude subagent turn, or for one of swe-mux's own ports.
  - Memory: pages are keyed by (Project, port), not by preview id, because an announcement often precedes the listener or the scan, and one server can hold a `127.0.0.1` and a `::1` registration.
    Each server keeps its 8 newest pages, each either `announced` or `opened` (a link the user followed, recorded by `_set_entry`), mirrored to `preview_pages.json`.
    A server's pages are forgotten once no registration serves its port, and after 7 days, so a port another app reuses does not open on the last app's page.
  - Where a pane opens: a newly mounted pane opens on the newest page (`previewLocation.previewMountPath`), else on `entry`.
    `entry` stays the only thing that moves a pane already showing a page, so an agent naming a page never pulls the reader off the one they are reading, on this device or another.
    Instead the pane offers it over the frame's foot ("Agent named /x/ · Open · ×", `preview-announced`), taking no layout space.
    A picker in the title row lists every named page, the server root, and the page on screen.
  - Listing: a route-only listener whose `/` is not a page (an API, a 404) is probed again at the newest page named for it (`_listing_probe_urls`), and lists if that page is HTML - the "probe or explicit action" rule, with a better probe target.
- **The pane follows the page on screen, not the page it opened at.**
  A sandboxed document's location is unreadable from the parent, so the runtime bridge posts
  `{source: "swe-mux-preview", type: "location", path, resources}` to the parent on start, on
  `load`, and on history navigation, with every path relative to the preview route and only
  paths under it. The pane re-validates each one (`previewLocation.ts`: no scheme, host,
  leading slash, control character, or `..` walk out of the route), because the message is
  written by the previewed page. Refresh, live reload, copy, external open, and capture all use
  that reported page; refresh used to remount the route root and throw the reader back to the
  listing.
- **Shared ports: a Preview says when its port has more than one listener.**
  On Windows a socket with `SO_REUSEADDR` - which every Python standard-library server sets -
  binds a port another process is already listening on without any error, and the kernel then
  hands each connection to one of them.
  A server started second on such a port runs perfectly and never receives a request.
  On 2026-09-26 a Project task started `logger.py` on 127.0.0.1:8766 while two orphaned
  `python -m http.server 8766` processes from earlier sessions held it; the Preview was
  correctly attributed to the task's session and rendered an orphan's directory listing, with
  nothing on screen to say the page came from a different process.
  - Detection reads the socket table the sampling pass already enumerates: `index_listeners`
    keys every listening socket machine-wide at the address a client dials, so a wildcard bind
    and a loopback bind of one port are one key.
    Two distinct pids under a key is a shared port.
    Session attribution alone cannot see it, because the process that answers is usually not in
    any live session's tree.
  - Which process a client actually reaches is **measured, not assumed**: `probe_listener_answerer`
    opens one connection, sends nothing, and reads the owner of the server-side row from the
    connection table.
    It runs only for a shared port, and its answer is reused for `PORT_CONFLICT_RECHECK_SECONDS`
    while the listener set is unchanged.
    On Windows the oldest listener answered every probe in the incident; that is the kernel's
    choice and nothing here depends on it.
    A pid the table cannot name, or one that is not among the listeners, is reported as unknown
    rather than as a verdict.
  - `PreviewRegistry.describe` attaches the result as `port_conflict` to every loopback item it
    returns, and logs a warning once per change of the listener set or answerer and once when it
    clears.
    It is never written into the registration or its mirror, because it is a reading of the
    machine and would be stale on the next start.
  - The pane draws it as its own grid row between the header and the frame: red when a foreign
    process answers, amber when this session's server answers but shares the port, and neutral
    when the answerer is unknown.
    Details list every listener with its command, whose it is, and which one answered.
    Processes marks the listener row (`shared_with`) and the Preview row.
  - Nothing here stops a process.
    A foreign listener is outside the ownership model that guards terminate, so the notice names
    it and offers its PID rather than an action.
  - A dual-stack `::` socket also accepts IPv4 unless it set `IPV6_V6ONLY`, which the socket
    table does not report, so it is keyed at `::1` only; the answerer probe is what covers a
    case the index misses.
- **Live reload is the pane's, and it is on by default only for plain file servers.**
  A loopback server has no watcher mux can lease, because the daemon does not know which
  directory it serves. A live pane instead polls `POST /previews/{id}/revision` every 2s with
  the reported page and up to 23 assets it loaded; the daemon fingerprints the server's bytes
  (`HEAD` validators, a body digest where `HEAD` has none) and the pane remounts when the
  fingerprint moves. The first answer for a set of paths is a baseline, since navigating is not
  an edit, and an answer with anything unreachable is ignored, since a restarting server is not
  one either. It pauses while the page is hidden.
  `static_server` - the listener's command matches a plain file server (`http.server`,
  `http-server`, `serve`, `php -S`, ...) - turns it on by default. A bundler dev server reloads
  the page itself over HMR, and a second reload from the pane would discard that state, so it
  stays off there until the reader turns it on.
- Preview chrome is width-contained by a shrinkable grid column. On mobile, the header action
  rail scrolls inside the tab while the viewport and iframe remain within the visible width.
- **Every previewed document is sandboxed, in the pane and in its own tab alike.**
  The preview route shares the daemon's origin, and that origin is the authority: swe-mux has no login, so anything same-origin can drive the API.
  - The iframe's `sandbox` (`previewLocation.PREVIEW_SANDBOX`) omits `allow-same-origin`, preventing preview code from reading the parent swe-mux application or calling its API.
  - Every `/preview/` response carries the same tokens as a CSP `sandbox` (`http_support.PREVIEW_CSP`), so the pane's `external` button, which navigates to the route as a top-level tab, gets an opaque origin too.
    Before 2026-12-06 only static previews carried it, and a proxied dev server's page opened externally ran with the API's authority.
  - The proxy never forwards an upstream `Content-Security-Policy` (`_PROXY_RESPONSE_HEADERS`), so a dev server cannot replace the policy.
  - The two token lists are equal by test (`test_security_phase5.py`), because a difference would make a page behave differently in its own tab than in the pane.
  - The cost is that a previewed page has no `localStorage` or cookies in either place.
  - Sandboxed `Origin: null` requests receive narrowly scoped CORS handling only on their registered preview route.
- **A page loaded in safe mode holds every Preview.**
  When the desktop shell reloads a crashed or hung page it adds `?mux_recovered=<reason>` (`desktop-shell.md` § Renderer isolation and recovery), and `rendererRecovery.consumeRendererRecovery()` strips the parameter before the first render and marks the page recovered.
  Every Preview leaf in that page then draws a "Load preview" placeholder instead of its iframe, and `RecoveryBanner` names the reason and offers "Load previews" for all of them.
  The layout is stored by the daemon and shared by every device, so without the hold the reload would restore the very Preview that hung the page, and a Preview selected on a phone would reopen it on the desktop too.
  The hold lasts for the page's life: a Preview opened later in a recovered page is held too, and dismissing the banner does not release anything.
- A detected registration lasts as long as its listener. Once that listener has been gone for
  the restart grace the registration is dropped on the next read, and the browser retires the
  matching tab and sidebar row, so a stopped server never keeps a viewport pointed at nothing.
  The grace exists because dev servers rebind on every restart; a preview must survive that
  gap rather than disappear on each reload. A user-approved registration is never reaped: mux
  could not attribute that listener in the first place, so its absence is not evidence the
  server stopped, and only an explicit close removes it.
- Registrations live with the daemon. An ended source session returns `preview unavailable`.
- **A registration id survives the daemon that made it.** The id is the path segment of the
  proxy route (`/preview/<id>/`), which is how a phone reaches a dev server over the tailnet,
  and the pane offers a button to copy that URL.
  It is derived (`preview_id`) from the endpoint identity the registry already dedupes on -
  Project, scheme, host, port - so re-detecting the same server after a restart reproduces the
  same id and every copied link keeps working.
  Session id is deliberately not in the material, because ownership legitimately moves between
  sessions in the same Project and the registry already reassigns it while keeping the id.
  Minting it from `uuid4` instead made every such URL die on any daemon restart - a redeploy, a
  "Reload daemon", a crash - while the server itself kept running perfectly, so the failure
  read as "the redeploy broke my server" when only the route to it had been re-keyed.
- **User-approved registrations are mirrored to `<data_dir>/previews.json`** (`preview_store.py`)
  and restored at startup. Detected ones are deliberately not: they come back from the live
  listener set within a poll, under the same id, so persisting them would only mirror state
  that can go stale. An approved registration is the opposite case - it exists precisely
  because mux could not attribute the listener (WSL, Docker, a tree mux does not own), so
  nothing will ever rediscover it, and before this it vanished on every restart. Removal is
  mirrored too, or the next restart would resurrect the one the user just deleted. The file is
  a mirror and never authoritative: unreadable content costs the approved previews and never
  the daemon's ability to start.
- **A redeploy reports what it will make unreachable, and refuses nothing for it.**
  `POST /api/daemon/redeploy` returns the affected previews in its 202, and
  `GET /api/daemon/redeploy` serves the same list whether or not one is in flight, so the
  confirm dialog can show it at the one moment it can change a decision. The payload states
  `kills_processes: false` in as many words: a redeploy never stops a dev server
  (`stop_app_processes` targets the app's own image, and even the blunt
  `force_stop_app_images` escalation is scoped to `swe-mux.exe`), it only takes the proxy away
  for the length of the restart. This is advisory on purpose - refusing a redeploy because a
  port is open would make it nearly un-runnable, since there is almost always a dev server up
  and redeploy is the only mechanism that ships anything, including the fix for a gate that
  refuses wrongly. The one genuine blocker, a process anchoring the bundle, remains a separate
  refusal (`409 bundle_in_use`) because that one really does fail the swap.

## Static document previews

A **static preview** is a second registration *kind*, not a second subsystem. It serves a
directory of the Project checkout from the daemon itself, with no process, no port, and no
owning session. Everything above the fetch is the shared Preview machinery unchanged: the
`/preview/<id>/` route a phone opens over the tailnet, the sidebar row, the workspace leaf
with its viewport presets, refresh, copy-URL, external open, and capture.

- `PreviewRegistration.kind` is `loopback` (proxied to a session-owned development server) or
  `static`. Every behavioural difference is gated on that field explicitly, never on "the
  session id is empty", so a future unowned kind cannot inherit a rule by accident.
- **The registration serves a directory and names an entry file within it.** A page's own
  `./style.css` and `../assets/x.png` are the normal case, and serving a single file would
  404 every one of them. The default doc root is the file's own folder; `scope: "project"`
  widens it to the whole checkout for a built page whose absolute paths are repo-root
  relative. Root-relative references are handled by the same `rewrite_preview_html`
  prefixing the loopback proxy uses, so `/app.css` resolves under the served directory.
- Only `.html`, `.htm`, and `.xhtml` may be an *entry* (`STATIC_PREVIEW_ENTRY_SUFFIXES`).
  Anything at all may be fetched as a subresource of the page that is served. A preview is a
  page; offering one on a stylesheet or a lone image would open a viewport showing something
  the file tab already shows better.
- **`static_preview_id` keeps the same bookmark contract as `preview_id`.** It is derived
  from Project, worktree, doc root, and entry, so re-previewing the same document reproduces
  the route and a copied tailnet link survives every daemon restart. Session id is absent
  from the material because there is no session. Re-registering is idempotent: pressing
  "preview" twice reactivates the existing registration rather than minting a rival on a new
  URL.
- The registration carries the exact `worktree` it was resolved inside (`""` for the Project
  root) and `doc_root_relative`, the served directory expressed in the checkout-relative
  paths the Project file watcher speaks. Without the first, a preview opened from a worktree
  file tab silently serves the primary checkout's copy of the same path; without the second,
  the browser would have to subtract one absolute path from another across two path syntaxes
  to know which change events are its own.
- **Static registrations are mirrored to `previews.json` and are never pruned.** They are the
  approved-preview case carried further: an approved preview exists because mux could not
  attribute a listener, while a static one has no listener at all, so no poll could ever
  bring it back and no absence could ever mean it stopped.
- **The session-liveness gate applies to `loopback` only.** A loopback preview points at a
  listener a session owns, so an ended session means the destination is gone. A static
  preview points at bytes in a Project that outlives every session.
- Read-only by construction: `GET`/`HEAD` answer, everything else is `405`. There is no
  upstream here, so a write has nothing it could mean. Containment is enforced by
  `project_path`, which rejects absolute paths and `..` segments and then re-checks the
  resolved target against the served directory, so neither a crafted tail nor a symlink
  inside the directory reaches outside it. A leading `/` on a tail is the route separator,
  not an escape; it resolves inside the directory as an ordinary hit or miss. Responses are
  capped at `PREVIEW_RESPONSE_BYTES` and carry `Cache-Control: no-cache`.
- **The route-separator strip runs before the absolute-path check, so what "absolute" means
  here is per-host.** On POSIX a tail naming an absolute path is already root-relative by the
  time `project_path` looks, so it is *re-rooted* under the served directory and hits or
  misses there - the same treatment `/app.css` gets, and never a followed path. Only a
  Windows drive-lettered tail is still absolute at that point and is refused outright. The
  containment is identical either way and the exception is not, which is what made
  `test_an_absolute_tail_is_refused` a Windows-only assertion until the first public Linux
  and macOS CI run caught it (2026-08-27): a proxy tail arrives as a URL path, where a
  leading `/` carries no filesystem meaning to distinguish the two cases, so the guarantee
  to assert is that the named file never comes back.
- **Web content types are stated, not guessed.** On Windows `mimetypes` consults the
  registry, where `.js` is routinely `text/plain` and `.css` sometimes is; combined with the
  `X-Content-Type-Options: nosniff` every response carries, that renders the page unstyled
  and scriptless with nothing in the network log to explain it.
- **A static preview document carries the shared preview policy (`http_support.PREVIEW_CSP`)
  in its own response headers**, the same CSP `sandbox` every `/preview/` response gets, so
  the static route does not depend on the middleware to keep its document off the API.
  `security_middleware` refuses an `Origin: null` mutation outside `/preview/`.
- **Capture points Playwright at the daemon's own loopback proxy route** rather than at a
  port, so the screenshot is of exactly what the pane draws instead of a second render path
  that could drift from it. The shot still lands in the owning Project's `.swe-mux`, resolved
  from `project_id` since there is no session to resolve it from.
- The pane offers a `live` toggle for static previews (loopback previews have their own, driven
  by the revision check in § Preview contract). The lease on the served directory is
  held only while it is on, and a change under that directory bumps the iframe. It is a
  toggle rather than the behaviour because a page holding state is not worth blowing away on
  every keystroke-save, and an unwatched directory costs the daemon nothing.
- Entry points are the file browser's row menu (`Preview in a pane`), an open HTML file tab's
  own header (`preview`), and the command palette (`preview.file`, on the focused tab). All
  three call one `POST /api/previews` with `kind: "static"`. The launching view's id is sent
  as `target_view_id` so the preview lands as a tab in that pane rather than splitting an
  unrelated one.
- The sidebar lists static previews as Project-level rows rather than under a session, which
  is what they are. Closing the tab leaves the registration standing; the row reattaches it,
  the same contract a detected server's row has. Because that contract means nothing else
  ever retires one - and unlike a detected preview, no stopped listener will - the row
  carries the remove control that does, resting hidden and appearing on hover or focus,
  with a right-click menu offering the same `Close preview`. Both cover the whole row
  including the `×`, which sits outside `.sidebar-note-row` and would otherwise let a
  right-click fall through to the sidebar's background menu. Neither is offered on a
  session-owned preview row: that one follows its listener and is retired by the listener
  stopping, so there is nothing for a menu to do.

## Preview capture

- The preview rail can screenshot the live loopback server headlessly and copy a reference
  to the clipboard (never sends to an agent, never writes a PTY). Full capture or a
  drag-selected region.
- Server-side rendering uses the optional `preview-capture` extra (Playwright + Chromium).
  Absent, the endpoint returns a typed `{available: false, state, reason, remedy}` — an optional
  integration, never a failure. Any render error returns `{available: true, error}` (502),
  not a 500. Rendering uses `wait_until="load"` (an HMR dev server never reaches
  `networkidle`) and points Playwright at the standard per-user browser cache so a frozen
  desktop build resolves the browser installed by `playwright install`.
- **The two halves of that backend fail separately, so they are never reported together.**
  The Python package can be absent (`extra_missing`) or present with no browser binary under it
  (`browser_missing`), and a fresh install can be in either.
  They need different commands, so one "capture unavailable" sent an operator who had already
  installed the extra to install it again and get nowhere.
  `state` is the machine-readable discriminator and `remedy` is the command for *that half only*
  — this is the discipline `design/features/agent-environment.md` states for an empty MCP
  catalog: an absent capability must say which kind of absent it is.
  `remedy` is `null` where no command on this machine helps, which is the honest answer on the
  packaged desktop app: `preview-capture` is outside `DISTRIBUTED_EXTRAS`
  (`packaging/license_audit.py`), so the bundle carries no Playwright and a `uv sync` against the
  source tree cannot reach its interpreter.
- **Nothing installs or downloads either half.** `playwright install chromium` is a large network
  fetch, and a daemon that runs it because someone pressed Capture is the silent first-use cost
  this reporting exists to remove.
  Detection is two local reads (an import, and a scan of the browsers roots), so an operator who
  runs the remedy sees the state change on the next press with no daemon restart.
  The scan can be wrong in one direction — a browsers root this host uses that it does not know
  about — so a launch that fails with Playwright's own missing-executable error is promoted to
  the same `browser_missing` state rather than surfacing as an unactionable capture failure.
- The state is also a row in the consolidated `swemux doctor` report
  (`optional_asset:preview_capture`, plus a `capabilities.optional_assets` entry), at severity
  `optional` so an uninstalled optional feature never fails the report. That is the *proactive*
  surface; pressing Capture is still what probes, because a probe on every preview list would
  import Playwright on a polling path.
- Region clip coordinates are page pixels captured from the top of the page: the iframe
  omits `allow-same-origin`, so the preview scroll position cannot be read.
- The PNG is saved into the owning Project's `.swe-mux/preview-shots/` (falling back to the
  data dir), so a local agent can read it in the repo it is already working in. The absolute
  path is returned for the copied reference.
- Shots expire after 7 days through the daemon's media-cleanup loop, across every registered
  Project root plus the data-dir fallback. They live *inside the user's repository*, and a
  UI-iteration session takes dozens of multi-hundred-KB PNGs a day; the window is longer than
  pasted media because an agent may reasonably read one days later.

## Key files

- Ownership/registry: `src/swe_mux/processes.py`
- Job membership: `src/swe_mux/win_jobobj.py` (`ReaperJob.process_ids`),
  `src/swe_mux/supervisor.py` (`job_pids` message),
  `src/swe_mux/session.py` (`SessionManager.job_process_ids` merges both PTY ownerships)
- Proxy and runtime bridge: `src/swe_mux/preview_transport.py` (`preview_proxy`,
  `_preview_runtime_bridge`), `src/swe_mux/assets/preview/runtime_bridge.js` (the bridge
  source), `frontend/test/renderer/preview-bridge.spec.ts` (the bridge in real Chromium)
- Reserved destinations: `src/swe_mux/processes.py` (`PreviewDestinationReserved`,
  `PreviewRegistry.reserved_ports`, `ProcessInspector.infrastructure_loopback_ports`),
  `tests/test_preview_self_origin.py`
- Evidence persistence: `src/swe_mux/processes.py` (`ProcessInspector._persist_observations`,
  `OwnedProcess.observation`), `tests/test_process_observation_persistence.py`
- Sampling in the worker process: `src/swe_mux/process_service.py` (`ProcessService`,
  `DeltaEncoder`, `SampledSessions`), `src/swe_mux/processes.py` (`attach_worker`,
  `_sample_pass`, `_remote_pass`, `_decode_delta`, `_apply_delta`, `_remote_act`,
  `sampling_stats`), `src/swe_mux/process_fingerprint.py` (the identity hashes, stdlib-only),
  `tests/test_process_sampling_worker.py`, `tests/test_live_daemon.py`
- Durable evidence: `src/swe_mux/operational_telemetry.py`
- Job boundary: `src/swe_mux/win_jobobj.py`, `src/swe_mux/session.py`
- Inspector (the act surface, shared by the System dialog and the drawer tab):
  `frontend/src/ProcessFleetView.tsx`, `frontend/src/processFleet.ts`,
  `frontend/src/processFleetFeed.ts`, `frontend/src/processRows.ts`
  (the pure row model: command-tail stripping, the abnormal-state rule, detail assembly, rollup
  suppression), `frontend/test/renderer/process-fleet-layout.spec.ts` (the density geometry)
- Drawer tab (the same surface scoped to the Project): `frontend/src/ProcessesTab.tsx`,
  `frontend/test/renderer/processes-tab-parity.spec.ts`
- Resource summary: `frontend/src/ResourceUsage.tsx`, `frontend/src/resourceTotals.ts`
- Duplicate tooling classification: `frontend/src/resourceTooling.ts`
- Static previews: `src/swe_mux/processes.py` (`static_preview_id`, `static_preview_url`,
  `PreviewRegistry.register_static`), `src/swe_mux/project_files.py`
  (`read_static_preview_file`, `is_static_preview_entry`,
  `STATIC_PREVIEW_ENTRY_SUFFIXES`), `src/swe_mux/server.py`
  (`_register_static_preview`, `_serve_static_preview`, `static_preview_content_type`),
  `frontend/src/staticPreview.ts` (the client-side entry allowlist),
  `tests/test_static_preview.py`
- Preview leaf + capture/region UI: `frontend/src/PreviewPane.tsx`, `frontend/src/previewCapture.ts`
  (the pure unavailable-state wording), `frontend/test/previewCapture.test.ts`
- Page entry, location reports and live reload: `src/swe_mux/processes.py`
  (`PreviewRegistration.entry`/`static_server`, `loopback_entry`, `is_static_file_server`,
  `PreviewRegistry._split_legacy_path`), `src/swe_mux/preview_transport.py`
  (`preview_revision`, `preview_relative_path`), `frontend/src/previewLocation.ts` (the
  re-validation of the bridge's report), `tests/test_preview_entry.py`,
  `frontend/test/previewLocation.test.ts`
- Shared ports: `src/swe_mux/processes.py` (`index_listeners`, `probe_listener_answerer`,
  `ProcessInspector.port_conflict`, `PreviewRegistry.describe`), `frontend/src/previewPortConflict.ts`
  (the notice wording), `tests/test_preview_port_conflict.py` (including two real processes
  sharing a port on Windows), `frontend/test/previewPortConflict.test.ts`,
  `frontend/test/renderer/preview-port-conflict.spec.ts`
- Test fixtures: `src/swe_mux/processes.py` (`command_test_runner`,
  `ProcessInspector._classify_test_runners`, `OwnedProcess.test_runner_pending`,
  `PreviewRegistry.ensure_detected`), `tests/test_preview_test_runner_fixtures.py`
- Sidebar server fold: `frontend/src/sidebarServers.ts`, `frontend/test/sidebarServers.test.ts`
- Paused previews after a renderer recovery: `frontend/src/rendererRecovery.ts`,
  `frontend/src/RecoveryBanner.tsx`, `frontend/test/rendererRecovery.test.ts`
- Headless capture (optional Playwright): `src/swe_mux/preview_capture.py`,
  `tests/test_first_use_assets.py`
- Terminal-link routing: `frontend/src/TerminalPane.tsx`, `frontend/src/previewLinks.ts`
