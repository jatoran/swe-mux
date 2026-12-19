# mux MCP: the agent return path (reads + bounded writes and session control)

## What it is

A streamable-HTTP MCP endpoint (`POST /mcp`) hosted in the daemon that gives every spawned
agent session visibility into the fleet — sibling sessions, their live status,
bounded transcript reads, indexed search over conversation history, exact Agent
Context sources, Project notes, cross-session memory reads, and request outcomes, plus the
bounded write tools added in Phase 5 and the session-control tools added in Phase 7.6.
Since 2026-08-30 the surface has **two transports onto one authority core** (Phase 23
W2/W3): the MCP client registration below, and the CLI's agent mode — `swemux agent tools`
/ `swemux agent call <tool> key=value …` — which authenticates with the same per-session
bearer token from the pane environment, speaks the same JSON-RPC to the same endpoint, and
therefore inherits every authority check, budget, ring detector, and provenance record by
construction. The CLI passthrough is deliberately generated from nothing: it names no tool,
so adding an MCP tool costs zero CLI work and the two cannot drift. Which transports a
harness's sessions hold is the per-harness pair `harness_mcp_enabled` /
`harness_cli_enabled` (`agent_surfaces.py`), stamped into every agent pane as
`MUX_SURFACES` so the shipped skill can teach whichever capability is present
(`agent-skill-delivery.md`) — and "neither" is a state the **daemon enforces**: a session
of a harness with both maps off has a token that authenticates nothing, refused at the
endpoint rather than in any client (`resolve_caller`'s `surface_gate`).
Every tool answers within the caller's own Project until the caller asks for more with the
shared `project` argument.
Roadmap Phase 4.5 (reads), Phase 5.6 (situational-awareness reads), Phase 5
(`notify`, `request_spawn`), Phase 7.5 (cross-session memory reads), Phase 7.6
(`interrupt`, `end_session`), and Phase 7.11 (`scan_timeline`, `scan_search`)
/ control-plane build-order steps 2.5, 8, and 9
(`CONTROL_PLANE_ROADMAP.md` §7.1–7.6). Registered automatically into every spawned Claude
and Codex session — no user setup — and reachable by a user-typed `claude`/`codex` inside a
mux shell session via the agent shims.

**No messaging tool here delivers anything.** The one read that produces a message at all is
`watch_session`, and it produces exactly one, addressed to the caller itself, through the
ordinary queue where the same head-of-line order and readiness contract apply (see
"Session-settle watches" below). `notify`
stages a message in another session's Phase 4 queue, where head-of-line order, receiver
readiness, and the receiver's arming policy still apply; `request_spawn` acts per the target
Project's grant - directly under the default `granted` (2026-08-25), as an inert Fleet Queue
approval draft against a Project lowered to `draft`. `notify(dry_run=true)` stages nothing at
all - it is
the same call answering the same question with no side effect - and `revoke_message` only
removes something the caller itself put there and nothing has delivered, so neither adds
authority to the surface.
`notify(envelope=...)` adds none either: it may only ask for *more* metadata about the sender
than the target Project's `message_envelope` requires, never less, so a repository that wants
the full trust statement gets it whatever a peer asks for, and the level actually used comes
back in the result rather than being applied silently. `notify(delivery="now")` asks for the item to be
delivered into a turn that is already running rather than at the target's next prompt, and it
is what a `notify` that names no mode gets (`agent_message_default_delivery`, since
2026-11-08); it still delivers nothing itself, is unavailable where the target's Project
switched it off or the target session opted out (Projects grant it by default) - an explicit
`"now"` is refused there and a defaulted one waits for the prompt instead, saying so in
`delivery_fallback` - and is authorized at delivery time by a strictly narrower
readiness predicate (`agent-messaging.md`, `delivery-readiness.md`). It does not stop the
turn - the CLI buffers the text and takes it at the turn boundary - so it is a latency
choice, and `interrupt` remains the way to stop one. The Phase 7.6 tools `interrupt` and `end_session`
are the first that act on a running agent, under a per-Project grant that defaults to acting
directly since 2026-08-25 and is lowered to `draft` to put an inert approval in front of a
human (see "Session control" below).

`request_schedule` is `request_spawn` deferred, and answers to the same two-level grant with a
field of its own, `schedule_grant`, because what a schedule adds over a spawn is persistence: it
keeps firing after the agent that wrote it has gone, and a Project may want a person in front of
that and not in front of a spawn. An agent's schedule is otherwise bounded by exactly what a
person's is. The hourly request budget, the re-judging at every fire and the way its messages
are attributed and armed are in `scheduled-runs.md`, "Agent-authored schedules". Before it existed an agent with a shell
could POST the schedule route directly and be recorded as the operator; the shipped agent skill
now says the HTTP API is the operator's and points at the tools instead.

`run_action` is the one tool that starts a process, and its authority is borrowed rather than
granted: it can run only a command whose exact bytes a human already approved through the Project
Run menu, and an agent that edits a task file un-approves it. An agent therefore cannot approve
its own command. This grants strictly less than the caller already has, since an agent in a mux
session holds a shell; what it adds is that the command is one a human has seen. The v1
memory tools (`provenance`, `verifiedStatus`, `priorResolutions`, `deadEnds`) shipped in
Phase 7.5 and are covered in "Cross-session memory reads" below.

## Key concepts

- **MCP is transport, not authority (CP §7.1).** Every tool reads through the same services the browser routes use (`SessionManager`, `HistoryIndex`, `parse_transcript_cached`).
  The MCP layer owns only its agent-facing request validation, progressive result shape, redaction, and output budgets.
  Status read through it is bit-identical to what the UI shows because `SessionRecord.state` still has one writer, `apply_state_transition`.
- **Caller identity is injected, never claimed (CP §7.4).** A per-session bearer token is
  minted at spawn (`MUX_MCP_TOKEN`, beside `MUX_MCP_URL`), mirrored into the supervisor's
  session meta, and recovered at adoption — so it survives daemon restarts the same way the
  hook secret does, with no token table to invalidate. No tool has a sender parameter. An
  empty token (a session spawned before this feature) never authenticates.
- **Scope defaults to the caller's Project and widens only on request.** Every tool takes a
  `project` argument resolved by `src/swe_mux/project_scope.py`: omitted (or `"self"`) is the
  caller's `project_id`, falling back to the git `project_scope_id` for sessions in no
  registered Project; `"fleet"` is every Project; a Project name or id is that one.
  Nothing widens implicitly, and the fallback scope of an unregistered caller never widens at
  all. A target outside the requested scope answers exactly like a target that never existed —
  confirming existence is itself a leak. History queries go through `search_history_index`,
  which keeps the `agent_visible=1` quarantine predicate.
- **A default an agent cannot discover reads as a prohibition.** The widening is stated in
  three places, because an agent reads answers far more often than it reads a tool schema:
  the tool description, the refusal (`no such session in your Project. Pass
  project:"fleet"…`), and the result envelope. Every result carries `project_scope`, and a
  default `list_sessions` also reports `live_sessions_in_other_projects` with a `scope_note`
  naming the argument that would include them. An unknown Project name is refused with the
  names that do exist rather than with an empty result, which would read as "that Project
  holds nothing".
- **A widened name may match twice.** Two Projects may each hold a session called `backend`.
  Resolution never picks one: it answers `ambiguous_target` (writes) or `AmbiguousIdentity`
  (reads) listing the candidate session ids. `notify` also accepts a qualified
  `"Project name/session name"` target, tried only after the plain form so a session whose own
  name contains a separator still resolves as itself.
- **A search hit is not a capability.** `hit_id` embeds the Project of the row that produced
  it, not the caller's. Reading it back through `read_transcript` needs a scope that admits
  that Project, so a fleet search followed by a default read refuses rather than crossing
  silently.
- **Project-singular reads take a name, not a widening.** `read_memory` and
  `read_project_note` resolve one opaque id that belongs to one Project. `project:"fleet"`
  makes them walk Projects until one owns the id, which is what makes a fleet-wide
  `memory_sources`/`project_notes` listing actionable; a fleet inventory covers at most
  `FLEET_INVENTORY_MAX_PROJECTS` (25) Projects, caller's own first, and says
  `projects_truncated` when it stopped.
- **Return nothing over a weak match (CP §7).** Empty results are fine;
  plausible-but-wrong teaches an agent to stop calling.
- **Only a typed miss answers "not found".** `tools/call` translates `ScopeMiss`
  (a `KeyError` subclass raised deliberately by resolution) into the soft
  not-found result, `AmbiguousIdentity`/`ValueError`/`TypeError` into `-32602`,
  and a refused write's `QueueError` into its typed code. Anything else is a
  defect in the handler: it is logged with its traceback and answered `-32603`,
  because a `KeyError` from a mistyped dict key used to be indistinguishable
  from "that session does not exist", and an agent acts on the latter as fact.
- **One transcript parse per transcript at a time.** A parse runs as a single
  flight keyed by transcript path, and the `PARSE_TIMEOUT_SECONDS` deadline
  belongs to the flight rather than to whoever is waiting: a caller told
  `transient: retry` joins the parse already running instead of starting a
  second, and a request for a *different* page of a transcript that is mid-parse
  is refused rather than stacked. The worker thread cannot be cancelled, so the
  flight is retired when the thread finishes, not when a caller gives up.
- **Bounded and redacted.** Transcript, Project-note, and Agent Context source reads are capped at 512 KiB.
  Ordinary transcript reads default to 12 messages and 32 KiB of message text, remain explicitly expandable to 200 messages and 512 KiB, and are pageable in either direction through run-bound opaque cursors.
  `list_sessions` returns at most 25 compact entries and 32 KiB across live and ended rows combined, with query filtering and an opaque continuation cursor.
  The byte cap is fitted by per-item accounting: each entry is serialized once, and only the small envelope is re-measured as the tail is trimmed, so the largest page is not also the one that pays to re-encode itself per item dropped.
  History search defaults to eight compact hits and a 16 KiB hit-payload budget, with explicit bounds for larger calls.
  Detailed session records go out only when `detail=full` and still use the `session_summary` allowlist, never `record.snapshot()`, which carries `spawn_env`.
  Any message or excerpt that trips the clipboard credential gate (`looks_like_secret`) is replaced with a redaction marker.
- **History retrieval is progressive.** `search_history` filters and ranks indexed messages server-side, returning only a title, role, timestamp, bounded excerpt, and opaque `hit_id` by default.
  During a post-upgrade FTS repair it uses bounded literal database filtering and returns `search_index_ready=false`; this preserves complete retrieval while explicitly withholding ranked-index readiness.
  The caller passes that `hit_id` to `read_transcript`, which returns one message before and two after the match by default instead of loading an entire transcript.
  The hit embeds the Project scope, run, message ordinal, and transcript-index watermark.
  A changed index makes the hit stale and requires a new search, so a remembered pointer cannot silently select different text.
  Agents may widen either stage explicitly with result count, byte budget, detail, and before/after controls.
- **Session names match the UI.** Session summaries preserve the backend-generated `name`
  and also expose `display_name`, computed with the browser's rule: the latest title annotation
  wins only while the session is auto-named. Exact, unique display names resolve anywhere a
  session target is accepted; duplicate display names resolve nothing rather than selecting a
  plausible-but-wrong session. Stable session IDs remain the unambiguous identity.
- **A session's identity includes which conversation it is on.** `agent_run_seq` counts the
  in-CLI `/clear`/`/new` replacements a session has been through (`backends.md`), so a caller
  holding a remembered `agent_run_id` can distinguish "a different session" from "the same
  session, a conversation later" — and the second means the agent it is reasoning about
  retains nothing it was previously told. `read_transcript` follows the live run and never
  splices two conversations into one read.
- **Past self is explicit.** `self` and an omitted `session_id` resolve to the caller, while `read_transcript(agent_run_id=...)` selects an exact current run or one of the caller's retired runs after an in-place conversation rollover.
  An explicit retired-run selector is resolved before live session ids, so a first run whose id equals the logical session id cannot collide with its successor.
  Every returned message carries that run id and its persisted `agent_run_seq`, and the result says `own_superseded_run: true` rather than presenting it as current memory.
- **Cross-Project access is explicit, not absent (changed 2026-08-14).** Phase 5.6 kept every
  read own-Project only, on the reasoning that a token's default scope is its Project
  (`CONTROL_PLANE_ROADMAP.md` §7.4). The default did not change; the prohibition did. Sessions
  in separate Projects legitimately need to hand work to each other, and the same-host
  boundary decision already establishes that this token is identity and read scope rather than
  an authorization boundary — so a caller that asks for another Project is not crossing a
  security line, and refusing it only removes a capability the caller could reach by other
  means. What the widening does cost is stated plainly: a fleet `search_history` ranks
  conversations from unrelated repositories against each other, which is why the argument is
  per-call and never a mode.
- **Same-host callers are fully trusted (decided 2026-07-28, re-affirmed for Phase 5 on
  2026-07-29).** The token is identity and read scope, not an authorization boundary. The
  Phase 5 re-examination concluded that a token check on the mutating routes cannot deliver
  the property it appears to: any same-user process on this host can request whatever
  credential the browser is given. The compensating design is that these tools grant
  strictly *less* authority than the un-tokened HTTP surface already does — no delivery, no
  spawn, no PTY write — so a compromised agent gains nothing here. Full reasoning and its
  limits: `agent-messaging.md` (§ same-host boundary).
- **A refused write is a result, not a protocol error.** Bounds (`body_too_large`,
  `origin_budget_exhausted`, `relay_cycle`, …) come back as typed `isError` content so the
  agent can adapt or stop, rather than as a JSON-RPC fault it will retry blindly.

## Tool surface

Every tool takes `project` (omitted = the caller's own, `"fleet"` = every Project, or a
Project name or id). `request_spawn` and `request_schedule` are the exceptions: each writes
into one Project, so they accept a name but refuse `"fleet"` with `invalid_project`.

| Tool | Returns |
|---|---|
| `list_sessions` | a compact, queryable, pageable list of live and optionally recent ended sessions; the 25-row and 32 KiB caps apply to the combined result; ordered caller first, then own Project, then anything the widening added, so a fleet call never pushes a sibling off the first page |
| `get_session` | status + metadata and a run brief by id, exact name, or `self`; the caller's own row also lists superseded run ids; `self` and the caller's own runs resolve whatever `project` asked for. Every result carries `completion_mode` and `exit_code`, and `output_bytes` returns a bounded redacted tail of a shell or task session's terminal output |
| `read_transcript` | a small indexed window around a `search_history` hit, or a bounded pageable head/tail of exactly one run; `self` is the default and `agent_run_id` unambiguously selects the caller's retired run; turns the conversation branched away from are excluded and counted in `abandoned_messages` (`transcript-branches.md`) |
| `search_history` | globally ranked compact hits across indexed Claude/Codex conversations, with role, title, backend, state, run, session-date, message-date, matching-mode, diversity, detail, output-budget, and cursor controls; each hit names the Project it came from |
| `memory_sources` | a descriptor-driven instruction and provider-memory inventory, including source attribution, capability, revision, modification time, and entrypoint kind; every source names its Project |
| `read_memory` | one bounded inventoried Agent Context source by opaque `source_id`, never by a caller-supplied filesystem path |
| `project_notes` | read-only inventory of Project notes, excluding the global Scratchpad; every note names its Project |
| `read_project_note` | one bounded Project note by opaque note id, with paths omitted and credential-shaped content withheld |
| `project_actions` | what a Project declares as runnable: native actions, imported VS Code tasks, and package scripts, each with its source file, steps, declared inputs, and whether a human has approved that file's exact current bytes; `include_schema` returns the `.swe-mux/actions.toml` authoring reference in the same result |
| `message_status` | current outcome of one `notify`, visible only to its attributed sending session, wherever it was sent; an `armed` result also carries `target_delivery`, because "armed" alone cannot distinguish a peer that is busy from one nothing can reach without a human |
| `spawn_requests` | status of spawn requests attributed to the caller; approval remains a human Fleet Queue act |
| `provenance` | cross-session lineage for one file: who wrote which content hash, who later read it, and the tests those runs ran, from Tier 0 facts plus `build_provenance_edges`. Ambiguous edges (another write landed between the reported write and read) are withheld and only counted. Lineage, never blame |
| `verified_status` | whether a claim is tested or only declared done, via `detect_declared_vs_verified` over a run's Tier 0 test facts; reports "claims done · tests ran · tests passed", "tests failed", or - for a run holding no test facts at all - that the claim is unverifiable from here, which is a statement about capture rather than about the claim. Defaults to the caller's own current run; `session_id` targets another |
| `prior_resolutions` | a previously verified fix for an exact normalized error signature, from the experience corpus (`automation_store.experiences`), matched on equality of the error fingerprint and never a substring. Low-confidence (<0.5) matches are withheld and only counted |
| `dead_ends` | approaches abandoned or failed within a run with a recorded dead-end note, from scan records; `subsystem` matches as a substring of the record's target paths, intent, or summary. Low-confidence (<0.4) records are withheld. A conversation rollover writes a boundary not a record, so `/clear` never counts as an abandonment |
| `doc_debt` | which docs owe an update for the Project's recently changed source files, as `{doc, changed_files}` pairs re-derived from each doc's "Key files" section (`build_doc_debt_map` over `build_doc_ownership`, inverted to `doc -> changed files` over a 24h Project fact window, a doc edited in that window excluded). Not scraped from the doc-debt annotation, whose content is a human sentence. Blind spot named in the description: a source file no doc lists produces no debt, so empty is not proof the docs are current (Phase 7.10) |
| `scan_timeline` | one session's distilled behavioral spine instead of its raw conversation. `detail:"digest"` (the default) is the bounded `catch_me_up` rollup - phases, claims, current blocker; `detail:"records"` is the compact per-window projection, newest first, cursored by `since_t1`; `detail:"full"` expands at most five explicitly named `record_ids`. Filters: time window, `blocked_only`, `work_phase`, `approach_status`, a `target` path fragment, `exclude_heartbeat`. Every result carries the enablement/liveness block. Reads an ended session too. Gated on `scan_reads` (Phase 7.11) |
| `scan_search` | runs found by what they were *doing*: a query resolved against distilled scan `summary`/`intent`/`target` records rather than raw transcript text, all terms required. Each hit names its `agent_run_id` and its `t0`/`t1` window. Reads the newest records per Project and reports `records_truncated` when a Project's history is longer than one search covers, so an empty result over a truncated read is not readable as "never happened". The agent-facing exposure of the shipped `GET /api/history/scan-search`. Gated on `semantic_history_search` (Phase 7.11) |
| `blast_radius` | everything a change to one file can reach: reverse callers (hop-ordered), the git co-change net, covering tests among the reachable set, and owning docs, from the Phase 7.9 code-structure graph. The static reverse set is a lower bound and says so; named blind spots are `getattr`, dict dispatch, decorators, DI, dynamic imports. Every entry also carries `co_change_available`; when it is false the entry names a `co_change_unavailable_reason` (`provenance_reader_unavailable`, `provenance_read_failed`) and the empty `co_changed_files` beside it means *unknown*, not *none* - an entry with nothing else to report is still returned in that case rather than skipped. Gated on `code_graph` |
| `find_definition` | where a symbol is defined, by leaf name or qualname, from the code graph. Gated on `code_graph` |
| `find_callers` | the (file, symbol) pairs that call into a file or symbol, resolved import-aware so a same-named symbol in an unrelated module is not a false caller; unresolved same-name callers are reported separately. A lower bound. Gated on `code_graph` |
| `find_references` | every call or reference to a symbol in a file — the precise structural neighborhood, not a grep. Gated on `code_graph` |
| `code_context` | a compact structural neighborhood for context packing: each file's key symbols, imports, and direct callers, instead of reading whole files. Gated on `code_graph` |
| `test_gap` | recently-changed files whose static blast radius contains no covering test. A lower bound: a test reaching the code through dynamic dispatch is invisible, so a listed file is a candidate not a proof. Gated on `code_graph` |
| `await_session` | blocks **inside the call** until the target settles or ends, under a bounded timeout (default 50 s, ceiling 600 s) — the synchronous sibling of `watch_session`, sharing its sweep and settle rules (`session_watch.py`) with a different sink: the answer fulfils the caller's own tool call, so nothing is staged, armed, or delivered and no grant or readiness machinery applies. A timeout is a normal result carrying the current state — the caller re-calls to keep waiting, which is what keeps each call inside the harness's own tool-call timeout. A target already settled *and held* answers immediately from the record's own `state_since`, which is what lets the re-call loop converge on a worker that finished between two polls. This deliberately does **not** revisit the recorded "do not copy herdr's synchronous `--wait`" decision (ROADMAP Phase 23): that decision is about the message queue, which stays asynchronous with its reply route in the text — what blocks here is a wait on *state*, and it produces no message at all |
| `watch_session` | arms a one-shot watch on another session and returns having delivered nothing. Exactly one deterministic notice then enters the **caller's own** prompt queue: when the target leaves working for a settled state and holds it, when it ends, or when the caller's timeout elapses - whichever is first. The notice names which case fired and the target's state, including the `awaiting` sub-reason and any background work still running. It is staged **armed** (`solicited_by` naming the watch), because the watch is the receiver's own request for it - armed is still not delivered. Bounded per watcher, one per target, ephemeral (see "Session-settle watches" below) |
| `notify` | stages a message behind an envelope whose size is the *target* Project's `message_envelope` - `compact` by default (sender, whether a human reviewed it, the conflict instruction, the reply route), `full` for the whole standing-grant statement, `bare` for the body alone; names the sender's Project when it crossed one and that it may land mid-turn when its mode is `now` - the default when `delivery` is omitted, with a refused default falling back to `when_idle` and reported in `delivery_fallback`; also used to *reply* to a session that messaged you, which continues the same thread; returns the message id, correlation id, state, thread id, chain depth, how many messages the thread has left, the `envelope` actually used, the `delivery` mode and its `delivery_source`, and `target_delivery` - whether anything will actually deliver it, and what is stopping it if not. `dry_run:true` runs every one of those bounds and answers with the same verdict having staged nothing and spent nothing, so an unreachable peer is chosen rather than discovered after the item is armed |
| `revoke_message` | withdraws one message the caller sent that nothing has delivered, cancelling it as `revoked`. Attribution is the whole check and a miss answers `unknown_message`; a delivered message answers `not_revocable`, because the text is already in another terminal |
| `list_models` | which models a harness's CLI actually has on this machine, asked of the CLI itself through the command that harness declares. Carries the command it ran and the vocabulary the harness accepts, so a thin list is a diagnosis rather than a shrug. Advisory: a model missing from it is not refused, and a harness with no listing command (`claude`, `codex`) says so rather than answering with an empty list |
| `request_spawn` | creates a session in the target Project directly under the default `granted` grant (since 2026-08-25), inside the per-origin spawn budget; against a Project lowered to `draft` it writes an inert spawn approval row into that Project's Fleet Queue and starts nothing. Takes an optional `model`, refused before anything spawns if that harness could not be told it, and proves the pane survived its own startup before answering. Since 2026-08-30: `watch:true` (+ `watch_timeout_minutes`) also arms the settle watch `watch_session` would, in the same call. Watching is opt-in: the schema declares `default: false` and its wording steers agents away from fire-and-forget spawns, because a notice nobody acts on still costs the watcher a turn. The flag is read strictly (see "Boolean arguments"), so the `"false"` string the `swemux agent call` transport sends arms nothing, and any other non-boolean value is refused before anything spawns. On the draft path the watch is deferred onto the request row and armed at approval, only while the requesting conversation is still the run that asked, and a watch that cannot arm is reported in the result and never fails the spawn. `pane:"split_horizontal"\|"split_vertical"` records a one-shot placement hint the first browser viewing the Project claims (`sessions.md`); omitted `model` now genuinely takes the target Project's `default_agent_models[backend]` before falling back to the CLI's own sticky default |
| `request_spawn(branch_from=…)` | the same act, starting from a copy of a conversation instead of from nothing: the caller's own, another session's, or a past one's. Same grant, budget and draft. See "Branching and resuming" |
| `request_resume` | reopens a past conversation now, under the same grant, budget and draft as a spawn, and starts it on the prompt. One that is already open is sent the prompt through `notify` instead. See "Branching and resuming" |
| `run_action` | starts one **already-approved** Project Action; each step becomes an ordinary terminal session and the result names the session ids. An unapproved action refuses with `trust_required` naming the file a human must review |
| `interrupt` | stops the target agent's current turn (writes the interrupt byte through the shared operator-input path); the session, conversation, and PTY survive. Refused unless delivery-readiness is `safe`, and it cannot target the caller's own session. Acts directly under the default `granted` grant (since 2026-08-25); a Project lowered to `draft` gets an inert approval instead |
| `end_session` | ends the target session (`self` allowed); types the harness's own exit sequence only at a proven empty prompt, and otherwise hard-stops without typing anything (`sessions.md`). A self-end returns before teardown, lets the caller finish its turn first, and leaves the record readable. Acts directly under the default `granted` grant; a Project lowered to `draft` gets an inert approval instead |
| `set_session_group` | files the caller, or a session the caller started, under a named heading in the sidebar, or takes it out when `group` is empty. Refused for any other session (`not_yours`) and for one a person placed (`placed_by_user`). It changes only where a row is listed, so it has no grant, budget or draft (`session-groups.md`) |
| `worktree_context` | read-only resolution of the checkout `request_land` and `request_verify` would use: live linked-worktree cwd, a valid run-bound selection, or an actionable refusal explaining why neither exists |
| `use_worktree` | selects one exact Git-listed linked worktree for a session whose host process remains on the primary checkout; omitting `worktree_root` clears the selection. The binding is exclusive among live sessions, records the branch and agent run, persists with the session record, and is revalidated before use |
| `request_land` | enqueues a land of the caller's **own** worktree branch onto its Project's trunk; performs nothing itself. The daemon then reconciles, verifies, and fast-forwards, one branch at a time, and hands a conflict or a failed gate back as a queue message. `report_success` (off by default) also answers the caller when it *works* - a land otherwise announces itself only by the trunk moving, which the waiting session is not watching. Gated on the `land_queue` automation, and under the default `draft` grant it writes an inert approval instead of enqueueing (`land-queue.md`) |
| `request_verify` | the same pipeline stopped before its last step: reconcile, run the repository's verification command, report the verdict back, move no trunk. A pass is kept against the exact (git tree, command digest) it ran over, so a later `request_land` of that content skips the gate; a trunk that moved in between produces different content and the gate runs again. Gated on the same automation, and the `draft` grant **enqueues** it rather than drafting it - it moves nothing there is anything to approve in advance (`land-queue.md`) |
| `request_schedule` | makes work happen later: a new session (`spawn`) or a conversation reopened with a prompt (`resume`, the caller's own by default). Exactly one of `in_minutes`/`at` (one-off) or `cron`/`every_minutes` (recurring). Decided by the **target** Project's `schedule_grant`: the default `granted` arms it directly, and `draft` files it as a pending request a person approves. The definition is validated as a person's is, so any trigger the grammar allows is legal; a recurring schedule has no end date unless `expires_in_days` gives one, and `overlap` (`skip` by default, `allow` on a spawn) says what a fire does while the previous one's session is still open. The hourly request budget applies; an identical request returns the schedule already made. A resume of the caller's own conversation is delivered into its pane if that pane is still open at fire time (`when_live:"deliver"`, the agent default) and arrives armed by `solicited_by`. `group` names the session group each run's session is filed under and the Schedule tab section it is listed in. `dry_run:true` validates and reports the verdict, frequency and next fire times having written nothing (`scheduled-runs.md`) |
| `update_schedule` | changes a schedule any agent wrote: its prompt, trigger, model, harness, overlap, end date, name or group (`""` clears it), or whether it is armed (`enabled`). Partial - what is not named stays - and validated whole. Decided by the `schedule_grant` of the schedule's **own** Project: `granted` allows it, `draft` answers `not_granted`. Rewriting another agent's prompt makes the caller its author. A person's schedule answers `not_yours` (`scheduled-runs.md`, "Agents may change each other's") |
| `run_schedule` | runs a schedule once, now, through the scheduler's own run-now path: its own prompt, model and backend (or its own conversation, for a resume), with its cadence and next fire untouched. Every fire guard applies - install switch, Project opt-in, the authority re-judgement, daily cap, overlap rule - and a run they stop comes back `skipped` with its reason rather than as a refusal. Allowed exactly where `update_schedule` is: an agent's schedule in a Project at `granted`; a person's answers `not_yours` and an unapproved request `not_approved`. Counted against the hourly budget. The run is recorded with `origin: agent` naming the caller (`scheduled-runs.md`, "Running a schedule on demand") |
| `cancel_schedule` | disarms a schedule any agent wrote - armed or pending - keeping its row and history, under the same rule, except that an author may withdraw its own at `draft` too. Ownership is the caller's session or the conversation it is running |
| `list_schedules` | schedules in the scope with cadence, next fire, author, group, state (`armed`, `awaiting_approval`, ...), last run and end date; `mine:true` narrows to the caller's, `include_inactive:true` adds paused, dismissed, expired, cancelled and completed. With one Project in scope it also returns the `policy` block: that Project's `schedule_grant`, whether that lets agents change each other's schedules, whether it opted into scheduled runs, whether the install switch is on, and the caller's hourly requests left |

`request_land` and `request_verify` deliberately take no target.
Resolution has two ordered paths because Claude and Codex expose worktrees differently.
A caller whose live cwd resolves to a linked worktree uses that checkout, preserving Claude's native worktree behavior unchanged.
A caller whose live cwd still resolves to the Project's primary checkout may use only the selection established earlier by `use_worktree`, which is the Codex path when per-command `workdir` values never move the host process.
The dangerous calls still contain nothing to forge.

`use_worktree` is separate because selection and landing have different authority.
It accepts an absolute path only for the earlier metadata operation, proves the path is an exact linked worktree in the Project's Git registry, rejects the primary checkout, trunk branch, detached checkout, and a checkout occupied or selected by another live session, then records the exact branch and current `agent_run_id`.
Every land resolution re-reads the Git registry and branch, and a conversation rollover invalidates the selection by run mismatch.
The binding rides `SessionRecord.snapshot()` into supervisor metadata, so a session-preserving daemon restart does not return a Codex agent to the misleading primary-checkout answer.
`worktree_context` exposes the resolution and any stale or expired binding without changing it.
Calling `use_worktree` without `worktree_root` clears the binding.

The land queue's busy-session predicate treats a current-run selection as worktree occupancy beside live cwd.
Without that second path, a trunk-hosted Codex agent could request a land while working and the queue would reconcile underneath the checkout because no session appeared to live there.

They are **two tools rather than one tool with a flag**, and the reason is which call ends up
being the default spelling. A flag would make the request that moves a repository's trunk the
plain form of the request that moves nothing, so a caller that omitted it would land; and it
would put both under one grant, when the grant exists for the trunk. Two tools make the safe
call the short one, and let `land_grant` say different things about each: `off` refuses both,
`draft` drafts a land for a human and enqueues a verify, `granted` enqueues both
(`land-queue.md`).

`request_verify` is also the only way an agent's gate run counts for anything later. A green
result is kept against the (git tree, command digest) it ran over, and a later `request_land`
over that same content skips the gate; a run the agent did in its own shell is never accepted,
because it is self-reported and a self-report can be produced by running modified bytes and
restoring the approved file. So the pattern the tool is for is: iterate with targeted tests,
and let the queue own the full gate.

The write tools are listed even when disabled by config: they answer with a typed refusal,
because an MCP client caches `tools/list` at session start and a tool that vanishes is
indistinguishable from a broken server.

**A refusal raised by the service behind a tool is that tool's answer, not a daemon fault.**
The land queue's own refusals - already on the trunk, another request holds the branch, a
precondition failed - are translated into the same typed error the tool's own refusals use
(`mcp.py`, `LandRefusal` to `QueueError`), the way both HTTP land routes already answered
409. Until the wire canary first ran (2026-08-24, `development/archive/ROADMAP_V2.md` W2.5.1) they
were not, so an agent calling `request_land` on a branch with nothing to land got
`500 internal server error` and could learn nothing from it. The rule generalizes: a service
exception that a caller can act on is translated where the tool calls the service, because
the generic handler above it can only say that something went wrong.

### Boolean arguments

Every boolean a mux tool takes is read through `mcp_contract.tool_flag`, never with `bool(args.get(...))`.
`swemux agent call` sends `key=value` pairs as strings, so `bool()` read `dry_run=false`, `watch=false` or `report_success=false` as true and did the opposite of what the caller asked: a `notify` "check" that actually sent, a watch nobody wanted, a success report the requester declined.
`tool_flag` takes absent or null as the tool's default, a JSON boolean as given, and the strings `"true"`/`"false"` case-insensitively.
Anything else raises `ValueError`, which the dispatcher answers as JSON-RPC invalid params (`-32602`) before the tool acts.
`tests/test_mcp.py::test_no_mux_tool_reads_a_boolean_argument_by_truthiness` fails the gate on a `bool(args.get(` in `mcp.py` or `schedule_authoring.py`.

## Cross-session memory reads (Phase 7.5)

The four memory reads make swe-mux's third-person, all-sessions record queryable by a
first-person agent mid-task. They are deterministic queries over shipped substrate - Tier 0
facts, the git-provenance edges, the experience corpus, and the scan timeline - and add no
authority. The v0.5 memory-source reads (`memory_sources`, `read_memory`) are separate and
shipped in Phase 5.6.

- **Precision over recall.** Each tool prefers an empty result to a weak match, because an
  agent that acts on one plausible-but-wrong answer either stops calling or propagates the
  error. `prior_resolutions` matches on equality of the normalized error fingerprint and never
  a substring; `provenance` withholds an ambiguous edge; low-confidence experiences (<0.5) and
  dead-ends (<0.4) are withheld and only counted for the human.
- **Every result names the run it came from.** A `run` / `writer` / `reader` / `source_run`
  object carries `run_relation`, one of `your_current_run`, `your_earlier_run` (the caller's
  own run superseded by an in-CLI `/clear`), `sibling_run`, or `unknown`. A result from the
  caller's own retired run is labelled rather than blended into the present, because after a
  `/clear` the agent has no memory of its predecessor's work and an unlabelled return would read
  as its own recollection (`backends.md`, Phase 5.4).
- **Per-Project opt-in through the enablement DAG.** Each tool gates on a specific automation
  (`MEMORY_TOOL_AUTOMATION` in `mcp.py`): `provenance` → `provenance_graph`,
  `verified_status` → `declared_vs_verified`, `dead_ends` → `dead_end_memory`,
  `prior_resolutions` → its own `prior_resolutions` automation, and `doc_debt` → the
  `doc_debt` detector's automation (all in `automation_registry.py`, each requiring `tier0`).
  `doc_debt` (Phase 7.10) reads the same doc-ownership substrate the `doc-debt` detector
  writes, so it reuses that detector's opt-in rather than a new consumer id.
- **Off is never a fake empty.** When the daemon does not run the memory substrate the tool
  raises `unsupported` (503); when no Project in scope has opted the backing automation in it
  raises `disabled` (409) naming the automation. An agent that cannot tell "off" from "nothing
  here" trusts a silence it should not.

## Scan-timeline reads (Phase 7.11)

The scan timeline is the most compressed artifact swe-mux produces about a conversation, and
until Phase 7.11 it was the only one agents could not read.
An agent asked to review or monitor a sibling had to page `read_transcript` over raw
conversation while a distilled, semantically-labeled index of that same conversation already
existed, paid for and stored.
`scan_timeline` and `scan_search` mirror the shipped `search_history` → `read_transcript`
pair one level up: search broadly across runs, then read one run's spine deeply.

- **Projection before endpoint.** A stored record averages ~3.2 KB and a long run holds
  hundreds, so exposure is a projection problem first.
  The compact projection drops `evidence_refs`, `tier0_fact_ids`, `prompt_hash`,
  `prompt_version` and `observer_model` (42% of stored bytes, none of it actionable) and
  collapses `target` to a count plus at most three paths (another 17%, and the single largest
  field in a record).
  Field selection alone is not enough: the page is bounded to 30 records by default and 100 at
  most, because even the projection is ~730 bytes a row.
- **Three fields survive that look like metadata and are not.**
  `repaired_fields` says which fields were coerced rather than asserted - `_ENUM_FALLBACKS`
  substitutes `unknown`/`none` for an out-of-range enum, and a stored fallback is otherwise
  indistinguishable from a model assertion.
  It is a per-field classification rather than the raw `repairs` list because most repairs are
  a cosmetic `behavior` dedup and an unclassified list cries wolf.
  `messages_seen` and `window_truncated` say how thin the window behind a judgement was: a
  `work_phase` decided from one `tool_result` and one decided from forty messages are not the
  same claim.
- **An absent field is not an uncertain one.** A record that carries no `approach_status`
  omits the key entirely rather than rendering as `unknown`, so the model's silence and the
  model's uncertainty never read the same.
- **The cursor is what makes monitoring affordable.** `since_t1` is exclusive, so feeding back
  the newest `t1` already seen returns strictly newer records and never repeats the boundary
  one. It, and every other filter, runs in SQL (`json_extract` for the semantic ones), so a
  bounded page means "rows returned" rather than "rows scanned" - a filtered page that ran in
  Python would come back short and a caller could not tell that from the end of the run.
- **Off is never a quiet session.** Every result carries `scan_state`: `scanning`,
  `last_scan_at`, `skip_reason`, `run_decided`, `run_enabled`, `project_enabled` and the
  closest-to-binding gate. A scanner stopped by a budget cap and a session that is simply
  quiet both return an empty tail, and only one of them is worth acting on. `liveness()` in
  `scan_timeline.py` is the single owner of that block, shared with the drawer's snapshot, so
  the two surfaces cannot disagree.
- **Ended sessions are readable.** Records outlive their session and "what did that finished
  sibling do" is the read the tool exists for, so an ended session resolves through history and
  reports `session_live: false`. Its Project-context-derived fields report unknown rather than
  `false`, because a context that cannot be resolved is not an opt-in that is off.
- **`scan_timeline` gates on the target session's Project, not the caller's.** It is
  session-scoped, so the question is "did *that* Project opt in", which is a different question
  from the Project-wide memory reads' "which of the Projects I may see opted in".
- **`scan_reads` is its own consumer id, not the `scan_timeline` substrate.** A distilled intent
  summary is in some ways more revealing than the transcript excerpt behind it, so a Project
  must be able to keep its timeline and still withhold it from sibling agents. `scan_search`
  instead inherits `semantic_history_search`, the opt-in that already gates the identical query
  on the human surface.
- **No write surface, deliberately.** Neither `POST /api/sessions/{sid}/scan-timeline/scan`
  nor the backfill endpoint is reachable through MCP. Reads cost nothing, but a scan spends
  the human's gated budget against the global automation caps (Automation → Policy →
  Limits &amp; budgets), and an
  agent that could trigger scans could exhaust `automation_daily_budget` for every
  Project on the host. Source rehydration stays behind
  `GET /api/sessions/{sid}/scan-timeline/{record_id}?rehydrate=1` for the same reason at
  smaller scale: it reparses a transcript, and that cost does not belong behind a list read.
  There is no generic record-dump tool either; every tool stays a question, not a table.
- **Composition is named in the descriptions, because an agent reads answers more often than
  schemas.** A scan record's `t0`/`t1`/`agent_run_id` reach the raw messages through
  `search_history(run_ids, message_after, message_before)` and then `read_transcript(hit_id)`.
  `read_transcript` has no time-window argument of its own, so an agent told only "use the
  window" would try something that does not exist.

## Session-settle watches

An orchestrator running many workers had no way to be *told* when one of them
stopped working.
It polled `list_sessions` (or `/api/sessions` from an ad-hoc script), spending a turn per poll, and the only observable it got back was `idle` - which also means "stalled at a question nobody answered".
`watch_session` moves that loop into the daemon, where the state already lives and costs nothing to read.

- **A watch is a read that matures into exactly one bounded message.**
  It grants no authority the caller did not already have.
  The target is only ever read - the same `SessionRecord.state` `get_session` returns - and the single write it produces is a fixed daemon-authored template into the **caller's own** prompt queue, staged as a `rule` sender: the deterministic-observer path the land queue's handback already uses (`prompt-queue.md`, `land-queue.md`).
  Nothing here writes a PTY, addresses a third session, spends a budget, or triggers a scan.
  That is why it is declared a read tool: it addresses nobody, actuates nothing, and re-arming returns the watch that already exists, so it grants strictly less than the `list_sessions` polling loop it replaces - and permission-gating it would put an approval prompt in front of the monitoring call an orchestrator makes most often, for nothing.
- **The timeout is the point, not the fallback.**
  Either the watch resolves or it says it did not, and both notices name the case and the target's state at that moment.
  A hung worker can therefore never be confused with a watch that quietly evaporated, which is the failure this was asked for.
  The timeout is checked *after* the settle rules on the same sweep, so a settle that matured on that pass reports the case that actually happened; a timeout that lands mid-hold reports the timeout and the state it saw, because a timeout that waited for the hold would be a suggestion rather than a bound.
- **A settle is an edge, and it has to hold.**
  Firing on the first `idle` would be wrong about two times in five: on a measured 10-hour, 17-session day, **89 of 211 idle transitions were back to `working` inside 120 s** with no human input in between (`notifications.md`).
  The watch therefore requires the target to have been observed **working** and then to hold a settled state for the same 120 s that surface holds a "ready" alert for; a flap restarts the hold rather than accumulating across it.
  `starting` deliberately does not count as working: a booting session reaches `idle` through `startup_quiet_fallback`, which is inferred from PTY quiet and is not even input-ready, so counting it would fire "your worker finished" before the seed prompt had run a turn.
- **`awaiting` is settled, and the notice never calls it done.**
  Being blocked on a person is exactly the outcome an orchestrator most needs told apart from a finish, so it resolves the watch and the notice states the state and its sub-reason rather than a verdict.
- **An idle session with running background work has not finished.**
  The turn ended; the agent did not, and it will resume itself when its subagents or background tasks land.
  The watch suppresses that case the same way the notification path does and for the same reason (`RUNNING_ACTIVITY_KINDS`, `idle_reason: waiting_on_background`) - and the timeout is what stops the suppression from becoming silence.
- **Ended fires unconditionally.**
  A session that exited or crashed will never work again, so requiring a working edge there would guarantee a timeout.
  A target that has *already* ended is refused at arming time with its final state, rather than answered by a notice half a second later.
- **Ephemeral, and never silently so.**
  Watches live in daemon memory: they die with the watcher session, are dropped when the watcher's conversation rolls over (an in-CLI `/clear` mints a successor that never armed the watch and would read the notice as a recollection it does not have), and do not survive a restart.
  Because a daemon restart under live sessions is a routine act here, stopping the service **flushes every open watch as a notice** before the prompt queue stops, so a restart says "your watch was dropped, re-arm it" instead of leaving a promise nothing could keep.
- **Bounded and one-shot.**
  A few watches per watcher (`session_watch_max_per_session`, default 8), one per target - re-arming returns the existing watch rather than a second copy of one notice - a ceiling on the timeout (`session_watch_max_minutes`, default 240), and an install-wide kill switch (`session_watch_enabled`).
  A `0` timeout is refused rather than read as "omitted": it means "no timeout", which is the one shape this service will not promise.
- **The notice arrives armed, because the watch is the consent.**
  A `rule` sender is not self-arming in general (`prompt-queue.md`), and a watch notice that waits in a queue nobody is looking at is the whole polling problem back again with an extra step - the watcher asked to be told, and being told requires a human press only if the message is unsolicited, which this one is not.
  So it is staged armed by naming the watch in `solicited_by`, on the authority the land-queue handback established and under the same five bounds (`land-queue.md`, `agent-messaging.md`).
  Four hold by construction: the target is the watcher because the tool has no recipient argument, the body is a fixed daemon template, an operator cannot arm a watch so there is no non-agent case, and one watch matures into exactly one notice, so the per-request cap is 1 without anything to count.
  Two are re-checked when the notice is written rather than trusted from arming - the run that armed the watch must still be the live one, and `session_watch_enabled` must still be on, so an operator switching watches off mid-flight switches off the unattended half too.
  Refusing to arm never refuses the notice: it is staged as the draft it used to always be, and a person can still send it.
- **The result says what will deliver the notice, because "queued" alone is unactionable.**
  It states that the notice is staged armed *and* that armed is not delivered: head-of-line order, delivery readiness, quiet hours, the caps, the emergency pause, and the watcher's own auto-delivery grant each still decide the send.
  This is the same lesson `notify`'s `target_delivery` records.
  The resolution records `armed` and, when it is false, the `arming_reason`, on the log line and the `session_watch_resolved` event, and the service counts `armed_notices` beside `resolved`; without that, a notice nobody delivered reads from the trail exactly like one that arrived.

What is deliberately absent: no per-Project opt-in and no grant, because a watch reads what the caller can already read and writes only to itself; and no standing self-arming exception for `rule` senders, because the arming is per message and per request - it is `solicited_by` naming this watch, not a change to what a `rule` sender may claim.
Closed 2026-08-30: an open watch now opens a `reply_windows` entry for its watcher (`origin_windows` in `session_watch.py`, merged with the land queue's through `AutoDeliveryController.merge_solicited_sources`), bounded by the watch's own deadline plus a delivery grace - so a watcher waiting out a long timeout no longer lapses its own grant while it waits, which was the same second half `land-queue.md` needed (`auto-delivery.md`).

## Session control (Phase 7.6)

`interrupt` and `end_session` are the first MCP tools that act on another running agent.
MCP is transport, not authority: every bound lives in `SessionControlService`
(`session_control.py`), and the tool is a thin caller. Both operations - the interrupt and the
graceful end - are shared daemon operations the browser and CLI call too
(`interfaces.md`), so an agent-initiated stop takes the identical accounted path as an
operator's.

- **`interrupt(target)`** stops the target's current turn and the session lives on. It is a
  PTY write, so it is refused unless delivery-readiness is `safe`: `blocked` refuses and
  `unknown` never authorizes (fail closed), because interrupting a session mid-approval-prompt
  or in a menu is corruption, not a stop. It cannot target the caller's own session.
- **`end_session(target)`** ends the session, and `self` is allowed and is the ordinary
  finished-worker case. A self-end returns its result **before** teardown begins; the teardown
  then waits, bounded by `session_control_graceful_timeout_s`, for the caller's own turn to end
  and its prompt to come back, so the final turn is flushed, and the record stays readable
  through `list_sessions(include_ended)`, `get_session`, and history. An agent may end itself;
  it may not erase itself. Either way the exit keys are typed only at a proven empty prompt: a
  target awaiting an approval, mid-turn, or holding a draft is hard-stopped without a
  keystroke, and the result's `graceful` says which happened (`sessions.md`).
- **A three-position per-Project grant.** `off` means the `session_control` automation is
  switched off for the Project (it is on by default since 2026-08-25, withdrawn with an
  explicit `session_control = false`) and refuses both tools. `draft` makes the call
  write an inert `control_request` observation that a human approves in the Fleet Queue - the
  approval is what acts. `granted`, the default when the field is unset (also 2026-08-25;
  it began life defaulting to `draft`), acts directly, inside bounds. The draft/granted
  split is the `.swe-mux/config.toml` field `session_control_grant`
  (`"draft"` | `"granted"`), read by `project_session_control_grant()`, which resolves a
  malformed config to `draft` rather than to the default so corruption cannot widen an
  explicit lowering.
- **Bounds on the granted path.** A per-origin hourly budget (charged only when the granted
  path acts, not for a draft), a reciprocal-cycle guard (A interrupting B while B recently
  controlled A is refused `relay_cycle`), idempotency by `correlation_id`, and typed refusals
  rather than JSON-RPC faults. The install master switch is `config.session_control_enabled`
  (default true), with `session_control_hourly_budget` (default 30) and
  `session_control_graceful_timeout_s` (default 12.0).
  Every install-wide bound in this section - the two control fields, `agent_spawn_hourly_budget`,
  and the three `session_watch_*` fields - is edited in Settings → Prompt queue → **Agent
  actuation**, which is where the layering is stated in one place: the install stop, then the
  Project's opt-in, then the Project's grant.
  All of them were enforced with no control anywhere until 2026-08-21, which made the whole
  actuation surface adjustable only by hand-editing `~/.mux/config.toml`.
- **Granted spawn.** `mux.requestSpawn` takes the same three-position model. A per-Project
  `spawn_grant` (`"draft"` | `"granted"`, default `"granted"` since 2026-08-25, gated by the
  same `session_control` automation, read by `project_spawn_grant()`) decides whether the call
  creates a session in the target Project directly or writes the Phase 5 inert draft. Authority
  is by target Project, so an agent can spawn into any registered Project that grants it (and,
  since interrupt/end are also target-authority, monitor and end that session too) - which,
  with the default open, is cross-Project spawning by naming the Project. The granted spawn
  goes through the same `_spawn_from_body` path the browser and Fleet-Queue approval use, is
  capped by a dedicated per-origin `agent_spawn_hourly_budget` (default 10), and emits an
  `agent_session_control` event with `action:"spawn"`. The budget stays enforced whatever the
  messaging rate-limit toggle says, because a spawn's blast radius is one injection into
  fan-out; a Project lowered to `draft` puts a human back in front of each spawn.
- **Choosing the model, and finding out whether the choice took.** A spawn may name a
  `model` in the harness's own spelling (`backends.md` owns which names each CLI accepts).
  Three layers, and each exists because the one before it provably cannot answer.
  *Before the spawn*, the vocabulary refuses a name the CLI would die on, and where the
  harness can list its models the refusal names the closest ones this machine actually has -
  which turns "that name is wrong" into a next call rather than a guess. `list_models` is the
  same data asked for deliberately, because an agent that has to *choose* a model cannot know
  what this host is authenticated for.
  *At the spawn*, the granted path waits out a settle window and discards a pane that died in
  it, answering `spawn_failed` with the harness's own dying words. This is on the agent path
  and deliberately not on the browser's: an operator watching a pane appear sees it die, and
  an agent gets a session id, plans around it, and finds out much later or never.
  *After the first turn*, `model_status` on `get_session`/`list_sessions` compares the launch
  value against the model the harness reports running - `pending` until it reports one, which
  is the ordinary state of a new session. The spawn result says so in as many words rather
  than implying a verdict it cannot have.
  The third layer is not belt-and-braces. Two harnesses fuzzy-match the launch value and can
  land on a different real model silently, and Codex does not validate the flag at all: it
  starts, warns, and dies on the provider's 400 at the first turn, where nothing at spawn time
  can see it. A model asked for through the `draft` path travels on the request row and onto
  the card, because the human approves what the card says.
- **What stays impossible at any grant.** A target outside the requested scope is
  indistinguishable from nonexistent; a shell or other non-agent pane is refused; and the
  session that hosts the running daemon is refused (`_session_owns_daemon`, a psutil ancestry
  check), because job-object inheritance means ending it would take the daemon down. There is
  no automatic remediation: "interrupt and re-run the turn" is resampling, which amplifies
  injected content, so a rewind stays human-directed.
- **Never silent.** Every action emits an `agent_session_control` event with the calling
  session and run as provenance; a draft also emits `agent_control_drafted`. Drafts surface in
  the Fleet Queue beside spawn requests as `control_requests`, approved through the existing
  `POST /api/projects/{project_id}/observations/{observation_id}/decide` route.
- **Durable end reasons.** An agent-initiated end (graceful or hard fallback) records
  `agent_ended`, distinct from an operator `killed` and a CLI-initiated `exited`/`completed`
  (`sessions.md`, `data-model.md`).

## Branching and resuming

An agent can start a session from a copy of a conversation (`request_spawn(branch_from=…)`) and reopen a past one (`request_resume`).
Both name the conversation the same way: `self`, a session id or name, live or ended, or a history run id (`conversation_target.py`, shared with `request_schedule`).

- **Both are spawns.**
  Each starts a process on somebody's account, so each answers to the *conversation's* Project's `spawn_grant`, to the hourly spawn budget, and to the same inert Fleet Queue draft under `draft`.
  There is no separate authority, because a branch can do nothing a spawned session could not, and `read_transcript` already lets the caller read every word the branch starts with.
- **Branching does not touch the original.**
  It is read, never written, and may be mid-turn, which is the only state an agent can branch itself in (`sessions.md`, Branch).
  What the two do share is the working directory, so either can change files the other is using.
  The result and the branch's own first line both say so.
- **A branch is told what it is before it is told what to do.**
  Its conversation says it is the original, and its last memory is of being asked to branch.
  Without the fixed line that heads its prompt it would carry on with the original's work, or branch again.
- **A branch keeps its source's CLI and model**, and `backend` or `model` naming another is refused rather than ignored.
- **A resume is not a copy.**
  The same conversation continues and inherits its history row.
  It starts on its prompt from the CLI's command line, headed by a line naming the caller, which spares it the wait for the CLI to be ready for a paste (`session_continuation.py`).
  While automatic sends are held back (switched off, paused, or quiet hours) the prompt waits in the queue instead, as it does for a CLI not known to take a prompt when it resumes.
- **An open conversation is messaged, not resumed.**
  A CLI opens a conversation once, so the prompt goes to the pane that has it, through `notify` and every bound `notify` has.
- **A draft fixes the branch point when it is asked for.**
  The conversation moves on while a person decides, and approving must open the branch that was requested.
  A conversation still in its first turn has no point to fix, and is branched from where it stands when approved.

## The configurator family

Eight tools sit outside every list above and are shown to **one kind of session**: one the
daemon itself launched as the configurator (`configurator.md`). Five reads
(`configurator_capabilities`, `configurator_guide`, `configurator_diagnostics`,
`configurator_device_settings`, `configurator_project_settings`) and one write per settings
location (`configurator_apply_settings`, `configurator_edit_device_settings`,
`configurator_apply_project_settings`). They describe and change *swe-mux* rather than the
work any session is doing - which is why they are a separate contract list rather than
additions to the read/write sets here.

The device-settings write is the one whose *shape* is unusual and worth knowing here: it
takes path-scoped operations rather than a document, because eight of the eleven device
domains are stored opaquely and nothing in this process can tell a valid one from a mangled
one. Everything an operation did not name is untouched by construction, which is the only
safety available where validation is not.

Three properties matter to this document:

- **Listing is the same gate as calling.** `tools_for` returns the ordinary array unchanged
  to every other session, and dispatch re-checks. A tool advertised and then refused teaches
  an agent that the surface lies to it, and the refusal arrives after it has already planned
  around the capability.
- **A guessed name answers "unknown tool", not "not permitted."** To a session that was never
  shown the tool that is the literal truth, and naming a capability that exists elsewhere
  invites an agent to look for a way to reach it.
- **The marker is not reachable from `request_spawn`.** `SessionRecord.configurator` is set by
  `POST /api/configurator/launch` and by nothing else. Were it a `SpawnRequest` field, this
  document's own spawn-request tool would be a way for any agent to ask for a session that can
  rewrite the install's settings, and the approving human would read it as an ordinary spawn.

The five reads are in the generated Claude permission allowlist; the three writes are not.

## Registration per backend

- **Claude**: one static `<data_dir>/claude-mcp.json` (`--mcp-config`, added by
  `ClaudeAdapter._args` and by the shim via `MUX_CLAUDE_MCP_CONFIG`): HTTP server entry with
  a literal URL and `Authorization: Bearer ${MUX_MCP_TOKEN}` env expansion — the token never
  lands in a shared file. Generated per-session settings allow the closed read set (the fleet reads plus the three configurator reads) without a prompt and do not allow `notify`, `revoke_message`, `request_spawn`, `request_schedule`, `update_schedule`, `cancel_schedule`, `run_schedule`, `run_action`, `interrupt`, `end_session`, or `configurator_apply_settings`; user deny/ask policy still has higher precedence. Pre-allowing the configurator reads for every session grants nothing — a rule only decides whether the CLI prompts, and the daemon refuses a caller that is not a configurator regardless — and it spares the one session that can call them a dialog in front of every lookup. `--mcp-config` adds servers; user MCP config is untouched.
- **Codex** (>= 0.145): argv overrides `-c mcp_servers.mux.url="…"` and
  `-c mcp_servers.mux.bearer_token_env_var="MUX_MCP_TOKEN"` — natively env-based bearer, no
  stdio shim needed. Shim path mirrors it for user-typed `codex`.
- Both shim paths register only when `MUX_MCP_TOKEN` is present in the environment; a
  registration without a token would only produce 401s inside the CLI.

## Restart tolerance

The daemon restarts under live sessions by design. An in-flight call dies with the TCP
connection — a transport error every MCP client treats as retryable; the server never
returns a partial or fabricated result (a transcript parse that misses its 2 s budget
reports itself as transient and retryable). After the restart the same token works again:
adoption recovers it from supervisor meta. The listen port is stable, so registered CLI
configuration is never rewritten. An unknown token gets a typed 401 explaining that the
session ended or predates the surface — explicitly *not* a retry-forever condition.

## Operations

- Loopback-only, like hook ingress; the Host allowlist of `security_middleware` applies.
- Per-session sliding-window rate limit (120 calls/min) with the same sweep pattern as
  `hook_ingress_windows`; 256 KiB request-body cap.
- `calls`/`denied`/`writes` counters and per-tool call/response-byte/truncation totals appear under `mcp` in `GET /api/diagnostics/background`, alongside `transcript_parses` (`in_flight`, `timeouts`, `refusals`) - a non-zero `in_flight` at rest names the pathological transcript that used to present only as agents being told to retry.
- Read-tool logs contain tool, caller, and Project metadata only.
  Source contents, prompt text, and SSH credential text are never logged.
- JSON-RPC methods: `initialize` (protocol 2025-06-18, older versions negotiated),
  `ping`, `tools/list`, `tools/call`; notifications get 202. Batching is rejected.
- Every tool advertises MCP annotations from the shared closed contract: reads are read-only and idempotent, while both writes remain permission-gated.

## Live testing

The stub tests in `tests/test_mcp*.py` prove the tool logic against fakes.
Two gated live tiers prove the surface against real agents and the real endpoint.
The in-process automations tier (`tests/test_live_automations.py`, `SWEMUX_RUN_LIVE_AUTOMATIONS_TESTS=1`) runs a real CLI, captures the Tier 0 facts that run produced, and asserts the memory reads (`provenance`, `verified_status`) over those real facts with no daemon and no port.
It also proves `dead_ends` and `prior_resolutions` against a real store round-trip, because neither has a deterministic offline producer.
The wire tier (`tests/test_live_mcp_control.py`, `SWEMUX_RUN_LIVE_MCP_TESTS=1`) stands up an isolated daemon on an ephemeral port, spawns a real agent, recovers its bearer token from the live process environment with psutil, and drives `/mcp` end to end for `get_session`, `notify` (including its `dry_run` preview), `revoke_message`, `interrupt`, `end_session`, and granted `request_spawn`.
The same read of the child environment asserts the per-session env override held, so the spawned agent's `MUX_HOOK_URL` names the isolated daemon rather than the live fleet.
Both tiers are excluded from `.worktree-verify` and CI.

## Key files

- Protocol + tools: `src/swe_mux/mcp.py`
- The surface pair, `MUX_SURFACES`, the endpoint gate, and the coherence
  warnings: `src/swe_mux/agent_surfaces.py`
- The CLI transport (`swemux agent tools` / `agent call`, env auth, the k=v /
  k:=json grammar): `src/swe_mux/cli.py`
- Scan-record projection, the bounded digest, and the repair classifier:
  `src/swe_mux/scan_consumers.py`
- The enablement/liveness block both this surface and the drawer read:
  `ScanTimelineService.liveness` in `src/swe_mux/scan_timeline.py`
- Scan-record predicates and the `since_t1` cursor, in SQL:
  `AutomationStore.scan_records` in `src/swe_mux/automation_store.py`
- The `project` argument, shared by the read and write surfaces: `src/swe_mux/project_scope.py`
- Closed read/write declarations, Claude read permissions, and the boolean-argument parser `tool_flag`: `src/swe_mux/mcp_contract.py`
- The configurator family's substrate (generated inventory, the rail projection, shipped
  guides, seed prompt): `src/swe_mux/configurator.py`; its session marker:
  `src/swe_mux/models.py`; path-scoped device-settings edits:
  `src/swe_mux/settings_patch.py`, `src/swe_mux/settings_store.py`
- Write-tool policy (bounds, provenance, drafts): `src/swe_mux/agent_messaging.py`
- Model vocabulary, the observed-model comparison, and the per-harness listing command:
  `src/swe_mux/harness.py`, `src/swe_mux/model_catalog.py`; the spawn-side resolution and its
  suggesting refusal: `src/swe_mux/spawn_contract.py`; the settle proof: `src/swe_mux/spawn_probe.py`
- Session-control authority and bounds (grant, budget, cycle, idempotency, readiness gate):
  `src/swe_mux/session_control.py`
- Branching and resuming a conversation for an agent: `src/swe_mux/session_continuation.py`,
  `src/swe_mux/session_branch.py`, `src/swe_mux/session_resume.py`, `src/swe_mux/conversation_target.py`
- Settle-watch bounds, the fire rules, and the notice template:
  `src/swe_mux/session_watch.py`
- Shared interrupt/graceful-end daemon operations, the daemon-owner guard, and the drafted
  control-request approval: `src/swe_mux/server.py`
- Endpoint handler, rate limit, wiring: `src/swe_mux/server.py`
- Token mint / env / meta mirror / adoption recovery: `src/swe_mux/session.py`
- Registration: `src/swe_mux/adapters/claude.py`, `src/swe_mux/adapters/codex.py`,
  `src/swe_mux/agent_launcher.py`, `src/swe_mux/launchers.py`
- Tests: `tests/test_mcp.py`, `tests/test_mcp_scan_timeline.py`,
  `tests/test_agent_messaging.py`, `tests/test_project_scope.py`,
  `tests/test_session_watch.py`, `tests/test_configurator_mcp.py`, `tests/test_session_continuation.py`;
  live tiers `tests/test_live_automations.py`, `tests/test_live_mcp_control.py`, with the
  in-process fact and isolated-daemon harnesses in `tests/support/live_facts.py` and
  `tests/support/live_daemon.py`

## Relates to

- `configurator.md` — the one session kind that sees four more tools, why the marker that
  grants them is not a spawn field, and what the inventory those tools serve is derived from.
- `agent-messaging.md` — what the write tools may do, and every bound behind them.
- `prompt-queue.md` — where a `notify` lands and how it is delivered.
- `observations.md` - compatibility storage retained after the human Observation Inbox was retired.
- `delivery-readiness.md` — the operator-input evidence contract this phase also closed, and
  the fail-closed readiness gate the `interrupt` tool consumes.
- `automation-enablement.md` - the per-Project opt-in DAG the memory reads and session control gate on.
- `sessions.md` - the graceful session-end operation and the `agent_ended` reason.
- `observations.md` - the drafted `control_request` storage, mirroring `spawn_request`.
- `status-detection.md` — the status contract MCP reads through.
- `history.md` — the archive `search_history` queries.
- `scan-timeline.md` - the substrate `scan_timeline` and `scan_search` read, the record
  contract, and why no scan trigger is exposed here.
- `../development/CONTROL_PLANE_ROADMAP.md` §7 - the full return-path design: §7.5 for the
  v0.5 situational-awareness reads (`ROADMAP.md` Phase 5.6) and the v1 memory tools
  (Phase 7.5), §7.6 for the session-control tools and their authority grant (Phase 7.6).
  Phases 5.6, 7.5, and 7.6 are complete.
