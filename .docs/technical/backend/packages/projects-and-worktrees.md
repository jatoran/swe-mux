# Backend: Projects, files, worktrees, and Project context

Index: `../packages.md`.
Design: `../../../design/features/projects.md`, `../../../design/features/project-resources.md`, `../../../design/features/project-actions.md`, `../../../design/features/agent-context.md`, `../../../design/features/project-card.md`.

Each entry lists what the module owns, then **Not:** what it deliberately does not.

## Projects and naming

### `projects.py`

Project and Group validation and lifecycle, including tombstoned removal, same-root identity restoration, monotone shared explicit-use recency, and leaf-validated create-mode folder minting.

**Not:** Git-derived identity, or file content.

### `session_groups.py`

Session groups, the named sets of one Project's sessions: the document's rules (`GroupBook`, pure) and its one writer (`SessionGroups`).
It files a session an agent started, gathers one session's workers, carries a place across a restart or resume, and judges what an agent may move.

**Not:** the Groups of Projects (`projects.py`), any pane or tab, or the spawn itself (`session_control.py` and `routes/observations.py` tell it about one).

### `project_activity.py`

The event-bus consumer that advances a Project's Recently used stamp when one of its sessions comes to life: a start, a root turn opening, `working` reached from another state, or a delivered queue message.
It coalesces the several reports one activation makes, and dates a turn from when it began so a re-adopted turn cannot reorder the sidebar after a restart.

**Not:** the stamp itself, which `projects.py` owns, or what a browser reports for itself through `POST /api/projects/{project_id}/used`.

### `leaf_names.py`

The shared Windows-safe filesystem-leaf validator - invalid characters, reserved device stems, caller-supplied control-directory refusals - and the deterministic name-to-folder normalization mirrored by the frontend's `suggestFolderName`.

**Not:** path containment (`path_identity.py`), or any filesystem access.

## Files, notes, and watches

### `project_files.py`

- Safe Project config, and missing-root read safety.
- Flat Project-note collection, legacy-note migration, and lazy global Scratchpad storage.
- Recoverable note deletion into `notes/trash/`, plus the last-note `ProjectNoteProtected` refusal.
- The tree, exclusive leaf-only file and folder creation, and bounded **breadth-first** recursive name and content search.
  The traversal order is load-bearing: `os.walk` is depth-first and spends the whole 20,000-file budget on whichever subtree sorts first, returning a truncated list of the wrong matches that renders exactly like a complete list of the right ones.
  A truncated result carries `truncated_reason` (`results` or `files`) and, for the file budget, the `stopped_at` folder, because the advice the two deserve is opposite.
- Pruning nested worktrees out of the tree and the search: `resolve_pruned_paths` defaults to asking `nested_worktrees`, so a route that forgets to pass a prune set gets the right answer rather than a browser quietly listing a second copy of the repository. An explicit collection, including an empty one, overrides it for tests.
- Revision-checked text reads and writes.
- The bounded validator behind `POST /notes/save-loop-diagnostic`, which logs one browser-reported
  note save loop at WARNING.
  The daemon cannot detect the episode itself: every write in it is individually legitimate, and
  only the browser knows whether a human touched the note (`noteEditGuard.ts`).
- Allowlisted image inspection and content, with byte, dimension, pixel, and frame limits.

`read_project_config_values` is the named accessor for the *values* rather than the envelope.
Handing a consumer the envelope reads as "this Project configured nothing" with no symptom, which is how `[worktree] verify_command` came to be inert for the land gate.

`.swe-mux/config.toml` has two writers, for two different callers.

- `write_project_config(values, expected_revision)` replaces the document under a whole-file content digest. Correct for a caller that reads and writes in one breath, which every daemon-side writer does.
- `merge_project_config(changes, base)` writes only the named fields, `None` removing one, and refuses by name (`ProjectConfigConflict`) any field whose stored value has moved away from `base`. Correct for a caller holding a cached read across an editing session.

The distinction is not stylistic.
The file has several independent writers owning disjoint keys - the Projects editor's three sections, `routes/grants.py`, `routes/land.py`, `routes/configurator.py`, `routes/project_files.py` - so a whole-file digest reports each of them as a collision with every other, which reached operators as "project config changed externally" on their own second edit.
It is the same rule the configurator's settings write already follows: take operations, never a document, so everything the caller did not name survives by construction.

`normalized_project_values` decides whether a field moved, by round-tripping through `serialize_project_config` and `parse_project_config` rather than comparing raw maps.
The two are not the same map - retired keys are dropped, a falsy string and an empty `ignore_patterns` are not written at all, and `automations` loses ids the registry no longer knows - so a raw comparison invents conflicts out of how a value happened to arrive.
Deriving the comparison from the pair that owns the format is what keeps it from drifting into a second opinion about the format.

`merge_project_config` refuses a `malformed` file rather than merging into it: `read_project_config` reports no values for one, so a merge would write the caller's fields over contents nobody read and silently discard whatever a human was fixing by hand.
It refuses a `read-only` file for the same reason `routes/grants.py` does - a clear refusal beats a `PermissionError` surfacing as a 500.

Once a route has resolved an explicit Project, these helpers must receive that canonical identity - `_registered_identity(project)` into the `project=` keyword.
Git discovery answers "which worktree contains this path", which is the wrong question once the owner is known: a Project registered *inside* a larger worktree resolves to the enclosing toplevel, and every derived path lands in the wrong Project.

**Not:** layout placement, browser drafts, generic browser MIME rendering, or generic browser-file overwrite, move, and delete operations.

### `recent_files.py`

The Files explorer's Recent view: two bounded read-only Git calls (`status --porcelain -z` and a `log --name-only` capped at `COMMIT_SCAN` commits) folded into one list of at most twenty paths, working tree first and then newest commit first.
Owns the parsing (`-z` records, rename sources, the `%x02%ct` commit header), the repository-prefix re-rooting that turns Git coordinates into Project ones, and the de-duplication that reports a path appearing in both sources once, from the working tree.

The reason it is Git-backed rather than an mtime walk: `node_modules` and `.venv` hold hundreds of thousands of files whose mtimes move on every install, so a filesystem sweep is both expensive and dominated by paths nobody edited.
The reason `-z` is not a tuning knob: it disables path quoting, so a path holding a quote, a backslash, or a newline arrives verbatim instead of as a C-escaped string this would have to decode.

**Not:** running Git (`git_monitor.read_git`, which is what keeps `--no-optional-locks` on every read), the ignore rules themselves (`project_files.effective_project_ignores`), or any writing.

### `nested_worktrees.py`

Which directories inside a Project root are separate Git checkouts: one bounded, read-only `git worktree list --porcelain` per root behind a 30-second cache, parsed into Project-relative posix paths and filtered to those strictly inside the root.

It exists for the half `config.WORKTREE_IGNORE_PATTERNS` cannot cover - `git worktree add ./scratch` is legal and no static pattern will ever name it - and the two are deliberately both kept: only the patterns still hide an *abandoned* checkout, after Git has stopped listing it.

Three properties that are decisions rather than implementation.
It **fails open** - not a repository, Git missing, Git slow, Git angry all answer "none" - because a file browser must not go offline over a Git that was never needed to browse files.
It is **cached**, because the consumer is a walk behind a debounced search box and a subprocess per keystroke is not free; worktrees are created by hand, so the staleness costs at worst a new one staying visible for half a minute.
It answers in **Project coordinates**, so a caller filtering relative paths does not have to re-derive the relationship this already knows.

**Not:** the ignore patterns (`config.WORKTREE_IGNORE_PATTERNS`, applied by `project_files.ignored_project_path`), worktree creation or removal, or any judgement about whether a listed worktree is healthy (`git_review.listed_worktrees` is the richer async reader for that).

### `project_watcher.py`

Leased non-recursive directory watches keyed by Project, exact root, path set, and watch id.
Every filesystem call it makes (resolving and stat-ing watch targets when a lease registers, when the desired watch set is reconciled, and when a watcher starts) runs in a worker thread; routes call `register_async`, and the synchronous `register` remains for callers already off the loop.

Also the platform seam over `watchfiles`: `watched_entry_path` is the single projection from a raw change onto a Project-relative *entry*, and it owns the host difference.
`watchfiles` guarantees no event granularity, passing Rust `notify` straight through.
So macOS FSEvents reports a watched directory's own node alongside the entry that bumped its mtime, while inotify and `ReadDirectoryChangesW` report only the entry.
The self-event is dropped; an entry that happens to be a directory is kept.

**Not:** a recursive Project crawl, deciding whether a requested root is a listed Git worktree, or a filter on whether a changed path *is* a directory - that would drop a new subfolder, which is real content on every host.

### `layouts.py`

Layout-v6 validation and migrations, plus the daemon's own placement writes.
`attach_leaf` and `stack_leaf` always leave the leaf showing, including one a client already placed.

**Not:** UI focus or drag state.

## Worktree commands

### `worktree_setup.py`

Project-config and convention setup resolution, supervised pre-spawn subprocess execution, timeout and tree reap, bounded output capture, and the public result and terminal prelude.

**Not:** Git worktree creation, harness trust, session spawning, or command resolution and bounded execution themselves (`worktree_exec.py`).

### `worktree_exec.py`

The shared seam under both repository-declared worktree commands: `[worktree]`-override-or-executable-script resolution, shebang resolution on Windows, the merged-stream session environment a repository-declared command runs under, and a failure reported *as an outcome* rather than raised, because "the gate did not run" is a thing the land queue has to be able to say.

The execution mechanics - the head-and-tail cap, the optional `on_chunk` observer whose exceptions are contained, the timeout, the tree reap on timeout and cancellation - are `bounded_subprocess.py`, which was extracted from this module and now serves `usage.py`, `provider_accounts.py`, and `git_monitor.py` too.
A throw in the observer would abandon a half-read pipe and block the process it is draining.

**Not:** authority of any kind - bootstrap has none to check and verification's lives in `worktree_verify.py` - the execution mechanics themselves (`bounded_subprocess.py`), or interpreting what the observed bytes mean (`verify_progress.py`).

### `worktree_graveyard.py`

Where a removed checkout goes so the deletion does not have to happen in front of anyone: the graveyard's location under the repository's common Git directory, the single atomic rename that buries a tree, the restore that undoes it, and the idempotent purge.

The purge clears the read-only bit before retrying a file (Git writes loose objects read-only, and Windows cannot unlink one at all), counts what it could not delete rather than raising, and never removes the graveyard root - a purge racing a burial must not delete the directory another removal is renaming into.
On Windows it deletes through verbatim `\\?\` paths, built lexically, because Win32 path parsing rewrites some names before the filesystem sees them: a reserved device name with any extension (`nul.json`, `con.txt`) becomes the device and a trailing dot or space is dropped, so an ordinary unlink deletes nothing.
Git Bash and WSL create such names freely; one `.trash/nul.json` kept a stellar-matter checkout in its graveyard, retried at every start, until 2026-10-18.
`os.path.abspath` is `GetFullPathNameW` and rewrites the same names, which is why the path is built without it; the verbatim form also reaches paths past MAX_PATH.

Two rules bound its patience, and both come from a purge loop that had neither (D2 soak, 2026-08-24, 1,165 warnings over three days for a handful of paths, up to 24 repeats of one).
**An absent path is a purged path**: a directory Windows has marked delete-pending stays in the listing while every operation on it reports it missing, so a `FileNotFoundError` there is the deletion working, not failing.
And a path that genuinely will not go is retried `PURGE_ATTEMPT_LIMIT` times and then abandoned with one terminal `worktree_graveyard_purge_abandoned` line; the bytes stay on disk and the next daemon tries again, which is the intended bound - a lock held by a process that has since exited gets a fresh budget, while a live one stops writing the same warning forever.

It also owns *who* purges: `GraveyardPurger` is the one thread that deletes for the whole daemon, published as `keys.GRAVEYARD_PURGER`.
A request for a root that is already waiting coalesces into the waiting one, and a request for the root being purged queues exactly one more pass, so a burst of removals costs at most two passes per repository however long it is.
That replaced a purge per removal on the shared default executor: removing 33 worktrees on 2026-10-18 put 32 whole-graveyard purges on its 32 workers, the 33rd removal's burial could not start, and the daemon's heartbeat and health check, which waited on the same pool, went stale until the tray restarted a daemon that was only busy.
One thread is also the faster drain, because the work is a filesystem walk serialised by the GIL: measured on that day's shape, 32 concurrent `rmtree`s were 2.4 times slower than one and held the event loop off for up to 137 ms.
The thread stays at normal priority, because a lowered thread that holds the GIL makes the loop wait for it (`runtime-rules.md`, "Long work never holds the shared pool, and liveness never waits on it"), and it is parked for the stall watchdog while it purges.
`project_graveyards` lists the graveyards a set of Project roots owns, for the startup sweep the server queues; `stop()` drops what is waiting and makes the active pass break between entries, so a daemon shutting down does not wait on a deletion the next daemon finishes.
Its counters are in `GET /api/diagnostics/background` under `worktree_graveyard`.

**Not:** deciding *whether* a worktree may be buried, which is Git's set of refusals and lives in `worktree_mutation.py`; or running Git.

### `worktree_mutation.py`

The worktree removal transaction, as a service rather than a route.
It owns the repository's registered-worktree listing, the root-identity check, orphan quarantine, and the clean and removable probes.
`bury_worktree` decides whether the fast path applies, returning `None` for every case where renaming first would change what the removal means.
`remove_registered_worktree` sequences repair, burial, Git's own removal, rollback, and cleanup.

The result is `RemovalCompleted` or `RemovalRefused`, and the refusal carries its own HTTP status.
That belongs to the outcome rather than to the caller because the distinction the codes encode - a timeout is 504, a refusal 409, Git's own failure 400 - is a property of what happened; a second mapping at the transport boundary is a second thing that can disagree.
`RemovalRefused.repaired` is optional: a removal refused before Git ran never repaired anything, and reporting `repaired: false` there reads as a repair that was tried and failed.

A repair is verified against the post-repair listing, never against Git's exit code: the code says Git tried, only the listing says it worked.
A Git failure that nevertheless dropped the registration is reported as a completion with a quarantined directory, not as a failure - reporting Git's error there would leave the operator looking at a checkout the repository no longer knows about.

**Not:** HTTP (`routes/git.py` translates the outcome), the rename, the purge, or who runs it (all `worktree_graveyard.py`), or worktree creation.

### `worktree_verify.py`

The land gate's authority: `[worktree].verify_command` and `.worktree-verify` resolution, the machine-local exact-content approval store (a digest over source-kind plus bytes, with a retained snapshot for the diff, un-approved by any edit), and the typed run result whose exit code is never re-derived and which also carries the steps the run announced and its line count.

The store holds a bounded **set** of approved digests per Project root (`MAX_APPROVED_DIGESTS`), not one slot, and `is_approved` is the question the pipeline asks.
One slot was wrong for the thing being approved: the gate is fingerprinted from the worktree's own copy, so approving a branch's edited script silently un-approved the primary's and the two took turns blocking each other (observed 2026-08-21).
Only the newest approval retains its bytes, because the snapshot answers "what changed since you approved" and the file is read on every gate resolution.
A single-slot trust file written by an older daemon reads as a one-element set and is **never rewritten on read**; the next approval carries that grant forward.

A run may also be authorised without an approval, and this module owns the *shape* of that rather than the policy: `run_worktree_verify(bypass_approval=...)` is a parameter the caller must pass explicitly, the store is never written on that path, and the result records which authority carried it (`approval: "approved" | "bypassed"`).
Keeping the policy out is deliberate - this module owns what "approved" means and must not also own what widens it, and a caller that has to pass the flag cannot acquire it by inheriting a default.
`approval_diff` renders the bounded approved-to-current diff a bypassed run owes its audit trail.

**Not:** execution mechanics (`worktree_exec.py`), when a gate runs or whether a bypass is permitted (`land_queue.py`), where the bytes came from (`verify_provenance.py`), how progress is read (`verify_progress.py`), or HTTP.

### `verify_provenance.py`

Where the bytes a verification gate would run came from, so the land queue can decide whether the Project's standing authority covers them.

Five verdicts, three of them trusted: `project_config` and `uncommitted` (this machine wrote them) and `local_author` (every author who put these bytes here is the repository's configured `user.email` - the commits in `trunk..HEAD` that touched the script, or whoever last touched it in history where the branch did not), against `foreign_author` and `unknown`.
It fails closed at every step - a git failure answers `unknown`, which is untrusted - because it runs to *widen* authority, and "I could not tell" must never read as "it is fine".
There is deliberately **no** "the trunk already carries it" verdict: a Project can be a clone of somebody else's repository, where trusting the trunk's own gate by position would execute a stranger's script unattended on the first land.
The identity is read from the **Project root**, not the checkout under examination, so a worktree cannot nominate its own judge; a repository with no `user.email` trusts no author, which presents every branch edit for approval rather than being an error.

The git reader is injected and every call goes through the shared read-only `--no-optional-locks` seam: a provenance check that took `index.lock` would contend with the agents it is asking about.

**Not:** the Project's authority level (`project_files.project_land_verify_grant`), combining the two (`verify_bypass_allowed`, called from `land_queue.py` and `routes/land.py`), or running anything.

### `verify_progress.py`

What a *running* verification gate says about itself, read off its own output stream.

- `=== name ===` step boundaries, with exactly three equals signs each side, and a captured name carrying one is rejected, so pytest's own section rules are not read as steps.
- Per-step and per-run elapsed time.
- A line count for a gate that announces nothing.
- A snapshot whose `expected_step_count` is `None` unless a byte-identical run has already passed, withdrawn again the moment a run overruns that plan.

It is bounded (tracked steps, name length, line buffer) and exception-free by construction, because it runs inside the pipe reader.

**Not:** any estimate, any percentage, deciding when to record a plan or where to store one (`land_queue.py`, `land_store.py`), or the process itself.

## Actions and setup commands

### `project_actions.py`

Inert task import, normalization, per-file exact-bytes trust with retained approved snapshots, run-time input substitution, resolution of a spoken action name to one action or to candidates with its trust and input refusals (`preview_action_run`), per-step spawn requests (shell quoting, PATH and shim resolution), and the shipped authoring reference asset.

**Not:** automatic execution, UI placement, session ownership, or timeout enforcement, since the server owns the timer.

### `project_init.py`

User-authored setup commands from the daemon config: the catalog, id selection in configured order, and one step per command.

**Not:** trust fingerprints, repository reads (there are none), or spawn execution.

## Instructions and context

### `agent_context.py`

Descriptor-driven Project and global instruction and provider-memory inventory, fixed-path opaque source reads and reveal resolution, complete memory counts, and normalized Project-root comparisons.
It owns previewed and revision-guarded whole-file copy, relative managed-link creation, unlink-by-materialization, typed data-dir restore points, atomic replacement, and the shared read-only source operations used by MCP.
Managed links are restricted to direct relative references between descriptor-declared root instruction filenames and never extend the writable allowlist.

**Not:** arbitrary browser-supplied paths, global-instruction or learned-memory writes, automatic synchronization or canonical selection, privilege elevation, or private provider store formats.

### `project_context.py`

The fixed `.swe-mux/project-context.md` path, a bounded UTF-8 Markdown read, blank-file initialization, atomic revision-checked writes, the setup prompt, and the scan prompt prefix.

Project context is explicit user-owned data rather than inferred substrate.
It reads one bounded fixed Markdown path, never crawls the repository, and degrades to empty context on an invalid or unavailable file.
The editor's setup prompt can ask an agent to author the file, but swe-mux itself performs no generation and spends no tokens on context.

**Not:** repository crawling, inferred context, model calls, arbitrary paths, or UI rendering.

### `project_card.py`

Retained only so `PROJECT_CARD_RULE_ID` keeps naming its spender; no card is constructed at runtime and nothing else imports it.

**Not:** active Project context, scan input, or automation enablement.
