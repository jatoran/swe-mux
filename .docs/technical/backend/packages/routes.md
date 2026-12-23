# Backend: the route package

Index: `../packages.md`.
Design: `../../../design/interfaces.md`.

`src/swe_mux/routes/` holds the daemon's HTTP and WebSocket handlers, one module per domain.
`server.py` remains the composition root and registers the table; it holds no handlers.
Each entry lists what the module serves, then **Not:** what it deliberately does not.

## Rules

### A route module never imports `server`

The composition root may depend on every domain.
A domain that depended back would let a handler reach the runtime handles without being given them, and the boundary would be a fiction.
Enforced by `tests/test_route_modules.py`.

### Shared code lives in a shared module

`routes/support.py` holds request-to-domain resolution.
`http_support.py` holds the transport primitives that modules below the route layer also need.
Neither is "whichever route module defined it first".

### Cross-module references go through the module

`from . import sessions`, then `sessions._spawn_from_body(...)`.
Importing the name binds a copy, so a test that replaces the implementation replaces something nothing calls.

### `routes/__init__.ORDER` is load-bearing

aiohttp resolves in registration order, so a static path registered after a dynamic one that matches it becomes unreachable.
`tests/test_route_modules.py` resolves every static path in the table and asserts it reaches its own handler.
Each module ends with a `ROUTES` tuple, and `routes.all_routes()` concatenates them in `ORDER`.

## Shared modules

### `routes/support.py`

Resolving a request to the thing it names: the Project behind `{project_id}`, the registered Project identity behind a record, the Project root behind a run, the epoch behind a query parameter, the file root behind a Project checkout, the human behind a queue write, and the optional JSON body.

**Not:** anything one domain owns, or anything that touches an HTTP response directly (`../daemon-runtime.md`, `http_support.py`).

## Daemon and configuration

### `routes/system.py`

The app shell (`/`, the manifest, the service worker), `/api/health`, the harness registry, the runtime log level, desktop shutdown, daemon restart, the frozen-app redeploy, and remote, firewall, and WSL-bridge status.
The checkout resolution, the lock claim, and the detached spawn moved to `redeploy_launch.py` when the updater became a second caller of the same script; this module keeps the preconditions and the HTTP shapes.

**Not:** the restart's successor-spawn policy beyond spawning it, or the redeploy build itself (`packaging/redeploy_desktop.py`).

### `routes/desktop_integration.py`

What a PyPI install can add later (shortcut status and writes, whether the tray can import), and the session-link hand-off for a browser tab a link opened.
`handoff_refusal` is the one place that decides whether a tab should try `swe-mux://`: Windows, a client that is this machine (`peer_is_this_host` over `network_usage.request_peer`), and an installed handler.

**Not:** writing the link type (`desktop_links.register_link_protocol`, run by the shell) or applying a link in the page (`frontend/src/sessionLinks.ts`).

### `routes/maintenance.py`

`GET /api/maintenance/factory-reset` (what one would take, measured rather than described - the live sessions named, the entries it would move, the keepers, the worktrees it leaves, the last result) and `POST` (write the request, reap every session and stop the supervisor, spawn the successor, stop).
Loopback-only, refused without a relaunchable entry point, refused during a redeploy, and refused without the daemon's own confirmation phrase typed back.
Registered immediately after `system` because it uses that module's successor-spawn and redeploy-lock helpers through the package's module-reference rule.

**Not:** the reset itself, which cannot run here (`factory_reset.py`, and `design/features/factory-reset.md` for why).

### `routes/update.py`

`GET /api/update` (the last check's answer; reads state and never reaches the network), `POST /api/update/check` (behind the `update-check` gesture header and refused with `409 update_check_disabled` while the switch is off), and `POST /api/update/dismiss`.
Plus `POST /api/update/plan`, behind its own `update-plan` gesture: the manifest and two small sidecars, answered as what installing would do (the mode, whether sessions end and how many the daemon counts live, the delta) before any download.
Plus `GET /api/update/install` (the attempt's phase; polled during a download, so it reads state only).
Plus `POST /api/update/install`, which needs the `update-install` gesture header **and** a named version, so what installs is what the operator was shown.
That route also takes `accept_supervisor_update` as the operator's consent to end every session if the release cannot be installed any other way, and `with_supervisor_update` as the instruction to install the optional newer supervisor a compatible release carries (which implies that consent).
Every refusal that needs no network is answered as a `409` to that request rather than left for a poll to find, and a refusal that consent would clear carries `consent: "supervisor_update"`.
The three gesture words are deliberately different from each other.
A runtime with no checker or installer published answers a quiet 200 rather than a 404, because every consumer is a passive banner.

**Not:** the interval, the schema handling, or the comparison (`update_check.py`); the download, the hash check, the supervisor gate, the applier, or the handoff (`update_install.py`).

### `routes/frontend.py`

`GET /api/frontend/overlay` (what is installed, and what *this process* resolved to serve; reads the small state file and never re-verifies, so polling is free), plus install, revert and restore.
Two access rules, deliberately different from each other.
Installing is **loopback-only** and carries the `frontend-overlay-install` gesture, because the request names a path on the daemon's own filesystem or a URL it will fetch and it replaces the application's UI.
Reverting is neither loopback-only nor sharing that gesture word: it is the safe direction, and a control for "the overlay broke the UI" reachable from fewer places than the thing that broke it would be the wrong way round.
A URL source additionally requires its SHA-256, refused as `digest_required` before a byte is fetched.
A runtime with no store published answers a quiet 200 carrying `supported: false`, for the reason `routes/update.py` does.

**Not:** verification, the pin, the tree layout, or the revert's semantics (`frontend_overlay.py`); producing an overlay (`packaging/build_frontend_overlay.py`); or restarting the daemon so an install takes effect (`POST /api/daemon/restart`, which the UI presses next to it).

### `routes/settings.py`

`/api/config` and its reset, the settings bundle, keybindings, meta-hooks, and `/api/settings`.
Also assembles the keybindings payload.

**Not:** validation or the write (`config.py`, `settings_store.py`), or applying a hot change to live handles (`runtime_config.py`).

### `routes/configurator.py`

`/api/configurator/options` and `/api/configurator/launch`.
Also builds `ConfiguratorService`, the service the gated MCP configurator tools are given.

**Not:** the guides or the generated inventory (`src/swe_mux/assets/`, `configurator.py`).

## Automation and attention

### `routes/automation.py`

Rules, dry runs, the dashboard, firings, annotations, the LLM provider and its key, notification policy, and per-Project enablement.
Also holds `FEATURE_SPENDERS` and spend-row labelling, the repo-rule entry cache, and the LLM-readiness and provider-status reads other modules call.

**Not:** running an observer (`automation.py`), or the enablement gate closure itself (built in `server.py`).

### `routes/attention.py`

Lineage, the attention inbox, item feedback, rule decisions, and the injection-safety read.

**Not:** ranking (`attention_ranking.py`) or narration (`attention_narration.py`).

### `routes/insights.py`

Second opinion, handoff export, workload telemetry, experiences, and observer batches.
Also runs an observer batch.

**Not:** the scan timeline's own reads (`routes/scan_timeline.py`).

## Projects

### `routes/projects.py`

Projects and their order, Groups, Project config, Project context, Git-Project scope, artifacts, directory pins, the filesystem browser, and launch profiles.
Also builds the Project snapshot every listing is drawn from.

`PUT /api/project/config` takes two shapes: `changes` with `base` writes named fields through `merge_project_config`, and `values` with `revision` replaces the document through `write_project_config`.
`base` is required whenever `changes` is sent - defaulting it to "no base" would turn the guard off for whoever omitted it.
`ProjectConfigConflict` is deliberately not caught here: `error_middleware` answers it with `409 revision_conflict` plus `conflicts` and `current`, so every route that merges reports a collision identically.
`PUT /api/projects/{id}/automations` (`routes/automation.py`) takes the same two shapes over its own two fields.

**Not:** Project files (`routes/project_files.py`) or Project Actions (`routes/project_actions.py`).

### `routes/session_groups.py`

A person's edits to a Project's session groups: create, rename, break up, move sessions, reorder.
Every route refuses an agent's own pane, because what it writes is recorded as the person's placement and no agent may undo that.

**Not:** the rules or the document (`session_groups.py`), or an agent's own placement (`set_session_group` in `mcp.py`).

### `routes/project_files.py`

Files, trees, recent files, search, resources, reveal, ignore, and Project file watches.

**Not:** notes (`routes/notes.py`) or Agent Context (`routes/agent_context.py`).

### `routes/project_actions.py`

Action listing, source read and write, the trust gate, diffs, running an action, and init scripts.
Also holds `_start_project_action`, the one authority path that the MCP `run_action` tool is given a closure over, and action-timeout arming.

**Not:** parsing or substituting an action (`project_actions.py`), or spawning (`routes/sessions.py`).

### `routes/agent_context.py`

Agent Context reads, source reveal, copy preview and commit, link preview and commit, unlink, and restore.

**Not:** discovery or filesystem mutation itself (`agent_context.py`).

### `routes/notes.py`

Global notes and Project notes.
Also holds the save-loop diagnostic and `_storage_note_id`, which the composition root uses too.

**Not:** note storage (`project_files.py`).

### `routes/observations.py`

The Project observation stream, and the human decision on a drafted request.
Also holds approval of a control request and of a land request.

**Not:** drafting a request (`agent_messaging.py`, `land_queue.py`).

### `routes/grants.py`

`/api/grants` - the one additive write behind every gate notice.

**Not:** deciding what is grantable (`grants.py`, whose closed sets are checked at import).

### `routes/schedules.py`

Scheduled runs, previews, run history, the decision on an agent's pending request (`POST /api/schedules/{id}/decide`), and the per-Project counts behind the Schedule tab's badge (`GET /api/schedules/summary`).
A listed row also says which model its next run will use, from `schedule_model.py` when the schedule names none.
The summary is registered ahead of the `{schedule_id}` resources, which match the same path for other methods, and reads three stored columns per row rather than building a listing.

**Not:** firing one (`scheduler.py`), the trigger arithmetic (`schedules.py`), or the write rules - a create and a decision are calls into `schedule_authoring.py`, the one write path an agent's `mux.request_schedule` also uses.

## Sessions

### `routes/sessions.py`

Session listing and spawn, patch, read, title regeneration, standing-activity clear, approvals, delete, relaunch, stand-down, resume of a retained pane, in-place agent restart and its eligibility probe, attachments and media, and promote/demote.
Also holds `_spawn_from_body`, the spawn transport every other spawn caller goes through, `_install_replacement`, the one layout swap Resume and Restart share, and generated-title and conversation-holder decoration.

**Not:** the spawn itself (`session.py`), media validation (`session_media.py`), restart eligibility (`session_restart.py`), or terminal writes (`operator_input.py`).

### `routes/terminal.py`

Session input, broadcast set and broadcast input, and startup metrics.
Also holds interrupt and graceful end, both reached from other modules and from the composition root.
The graceful end owns only the agent-control timing - the self-end's bounded wait for its own prompt, then `session_control_graceful_timeout_s` for the CLI to exit; whether exit keys may be typed at all is `SessionManager.end_decision` (`session_end.py`).

**Not:** the PTY WebSocket (`routes/pty.py`), input arbitration (`terminal_arbitration.py`), operator-input recording and composer insertion (`operator_input.py`, which every input path shares), or the graceful-or-hard decision (`session_end.py`).

### `routes/branch.py`

Branch points and the Branch button.
Also holds cut-point payloads and where the new pane is attached.

**Not:** branching itself, its refusals and its naming (`session_branch.py`), or linearizing a transcript (`transcript_view.py`).

### `routes/queue.py`

The prompt queue, its mailbox and export, and the auto-delivery controls.

**Not:** delivery (`auto_delivery.py`) or queue storage (`prompt_queue.py`).

### `routes/prompts.py`

The prompt library.

**Not:** template storage (`prompt_library.py`).

### `routes/voice.py`

Voice status, Kokoro models, the lexicon, transcription, latency and diagnostics, prepare/submit/approval/interrupt, generation, speech, and clips.
Also holds the current-approval read `routes/sessions.py` uses.

**Not:** synthesis or transcription themselves (`voice.py`, `kokoro_tts.py`).

### `routes/assistant.py`

Assistant dialogs, turns, interrupts, and action confirm, cancel, announce, and UI result.

**Not:** the assistant loop or its trust policy (`assistant.py`).

## Reading a session

### `routes/scan_timeline.py`

The scan timeline and its backfill, the change map, catch-me-up, fleet blockers, scan search, the transcript, skills, the agent environment, the MCP tool fetch, and runtime-inventory ingress.
Also holds change-map seed admission and worktree-membership validation.
The transcript routes (`session_transcript`, `session_transcript_tool_calls`, `session_last_reply`) read through `conversation_index.snapshot_async`, which waits up to `CONVERSATION_PARSE_TIMEOUT_SECONDS` and otherwise answers `indexing` while the read goes on.

**Not:** scanning (`scan_timeline.py`), the code graph (`code_graph.py`), or reading a conversation (`conversation_index.py`).

### `routes/history.py`

Run history, backfills, scans, transcripts, resume, duplicates, and the event log.
Also holds the live run-id sets and the conversation parsing the diagnostic bundle shares.
The History reader's routes (`/detail`, `/messages`, `/matches`, `/notes`, `/tool-calls`) are registered two path segments deep under `/api/history/{sid}/`, because a one-segment `{sid}` GET would shadow the single-segment static paths other modules register under `/api/history/`.

**Not:** indexing (`history.py`) or resume policy (`session_resume.py`).

### `routes/diagnostics.py`

Status health, background health, notification diagnostics, network and storage usage, the diagnostics export, the doctor report, and the per-session state log and diagnostic bundle.
Also holds the live and post-mortem state-log payloads and the WSL-bridge report.

**Not:** the doctor's own checks (`doctor.py`) or the timeline store (`status_timeline.py`).

## Devices and processes

### `routes/clipboard.py`

Clipboard history.

**Not:** reading the OS clipboard (`clipboard_store.py` does not either; the browser captures).

### `routes/push.py`

Web Push subscription, device presence, push reach (`GET /api/push/reach`), and the notification list.

**Not:** sending (`push.py`), deciding which device receives (`device_presence.py`), or storing the push scope, which is a settings domain written through `routes/settings.py`.

### `routes/processes.py`

Owned processes, the Preview registry, and the Preview passthrough route.
The passthrough's handler is `preview_transport.preview_proxy`; only its registration is here, beside the registry routes it belongs with.

**Not:** proxying (`preview_transport.py`) or process inspection (`processes.py`).

### `routes/usage.py`

Provider usage and its cache, the agent usage report, operational telemetry, quota series and reset review, and provider accounts.

**Not:** collection (`usage.py`, `usage_indexer.py`, `provider_accounts.py`).

## Git and landing

### `routes/git.py`

Worktree inventory, the commit graph, provenance, commit changes, diff, repository init, per-Project `.swe-mux` setup decisions, worktree create and remove, worktree session spawn, and path reveal.
Also holds worktree setup orchestration and the request that asks the daemon's one graveyard purger (`keys.GRAVEYARD_PURGER`) to clear a repository's graveyard after a removal; it never deletes on a request or on an executor worker.

**Not:** the removal transaction (`worktree_mutation.py`), which this module only translates to HTTP.

### `routes/land.py`

The land queue, its events, and the verification command's read, write, and approve.

**Not:** running the pipeline (`land_queue.py`) or the approval store (`worktree_verify.py`).

## Agent-facing and streaming

### `routes/agent_ingress.py`

What an agent's own process posts back: `/mcp` and `/api/hooks/{sid}`.
Also holds hook-event payload normalisation, the transcript-backed hook-event set, and both rate-limit windows.

**Not:** the MCP tool surface (`mcp.py`) or observation (`observation.py`).

### `routes/pty.py`

`/pty/{sid}` and `/events`.
The terminal socket is an adapter over `terminal_core` (`pty-and-sessions.md`): this module holds only `SessionTerminalHost`, the daemon's side of a connection - the record snapshot, the event log, the presence leader, and what typed input means to approvals, status detection, the composer estimate and broadcast.

**Not:** the terminal protocol, output credit, arbitration, geometry or repaint scheduling (`terminal_core`), the PTY itself (`pty_host.py`, `supervisor_client.py`), or durable event storage (`history.py`).

## Related

- `daemon-runtime.md` - `server.py`, `app_keys.py`, `http_support.py`, `runtime_config.py`.
- `projects-and-worktrees.md` - `worktree_mutation.py`.
- `processes-and-devices.md` - `preview_transport.py`.
- `pty-and-sessions.md` - `session_media.py`.

## `onboarding.py`

Progress reads and revision-checked changes, backed-up preference reset, bounded native-history project discovery, model-pair configuration, explicit model-role verification, and feature-scoped activation.
Model-pair writes carry the config revision and preserve explicit feature overrides.
Activation shares the ordinary model-readiness gate and never reapplies an experience preset.
Persistence belongs to `src/swe_mux/onboarding.py`; endpoint/model verification identity belongs to `src/swe_mux/model_setup.py`.
The route uses ordinary config, credential, project, and model services and never starts a daemon or executes a model-produced tool call.
Design: `../../../design/features/first-run.md`.
