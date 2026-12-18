# Frontend: composition and shared runtime

Index: `../packages.md`.

## Workspace composition

`App.tsx`, `fleetRefresh.ts`, `fleetLayouts.ts`, `fleetCommands.ts`, `layoutWriter.ts`, `sessionSnapshots.ts`, `sessionKills.ts`, `sessionFocusHistory.ts`, `warmPanes.ts`, `uiBuild.ts`

- Coordinates Projects, sessions, layouts, menus, and overlays.
  The controllers beside it own the parts with rules of their own: reading the fleet (`fleetRefresh.ts`), reconciling pane layouts against a snapshot (`fleetLayouts.ts`), writing a layout back (`layoutWriter.ts`), and the fleet-derived half of the command registry (`fleetCommands.ts`).
- Event recovery is watermark-based, with bounded replay and one authoritative refresh for cold or wide gaps.
- At reconnect it compares the production identity embedded in the loaded document against the served identity, reloading automatically only while hidden and raising a persistent manual banner while visible.
- Hidden terminal warming is desktop-only; mobile opens no warm sockets.
- One-minute safety refreshes and a 10-second reduced process watch run alongside.
- `sessionSnapshots.ts` is the pure REST/PTY merge contract.
  It rejects stale same-generation revisions while preserving enriched title and readiness fields across raw PTY updates.
- `sessionKills.ts` owns optimistic removal: tombstones, TTL, `nextActiveAfterKill`, and
  `clearableEndedSessions` (which ended rows a sweep takes from one Project; `endedSessions.ts` joins those across Projects).
- `sessionFocusHistory.ts` owns the bounded per-Project most-recently-focused list that every close consults, stored per device so a reload does not empty it.
  It is fed from the settled active session rather than from `setActiveId`'s many call sites (`../workspace-state.md`, "Where focus lands").

## Session links

`sessionLinks.ts`, `viewState.ts` (`initialFocusedView`)

- One inbox for every way a session link reaches the page: the page's own URL, the desktop shell's `window.__swemuxOpenSessionLink` hook, and a desktop cold start's `?session=&handoff=` (`../../../design/features/desktop-shell.md` § Session links).
- `installSessionLinkInbox()` runs in `main.tsx` before the first render: it reads the link the page was opened with, strips the single-use `handoff` with `history.replaceState`, and installs the hook so a link arriving during startup is queued.
- `followedLink` tells a link from the app's own projected URL: no `project=` means a link however the page was reached, and a URL with one is a link only on a fresh navigation.
- `App.tsx` drains the inbox once focus has hydrated and the first sessions slice has arrived, applies the newest link that names a real session with `selectSession`, and reports every hand-off id to the daemon whether or not its session exists.
- `runDesktopHandoff` is the browser tab's side of the Windows hand-off, with every effect injected so its endings are unit-tested; `desktopHandoffEligible` limits it to a Windows browser tab a link opened.
- `initialFocusedView` is why a followed link outranks the per-device remembered view on load, and the reason a reload of an ordinary tab still restores a focused note.

## Release update banner and install dialog

`UpdateBanner.tsx`, `UpdateDialog.tsx`, `updateCheck.ts`

- A dismissible strip in the shell's banner row saying a newer swe-mux release exists, with the version, a link to the release notes, and an **Update** button.
  It is a row of chrome rather than an overlay, so it cannot cover a terminal or arrive on top of a turn; `role="status"` with `aria-live="polite"` is the same promise for a screen reader.
  The strip itself downloads and installs nothing; the button opens the dialog.
- **Not the same thing as the UI-build banner above it.** That one says this tab is behind the daemon it is already talking to and reloads itself; this one says the installed swe-mux is behind the published release.
- `updateCheck.ts` deliberately does **not** re-derive whether an update exists, nor whether installing it ends the operator's sessions.
  `banner` in the payload is the daemon's verdict, and `POST /api/update/plan` is the daemon's verdict on the install; a second comparison in the browser would eventually make the desktop and the phone disagree.
  What the browser owns is the narrow guard (a payload that failed to arrive, one from an older daemon with no such endpoint, and a verdict with no version to name all render nothing) and the rendering of the plan's facts into sentences (`planSessionsLine`, `planSupervisorOfferLine`, `planCostLine`, `planInstallLine`, `installPhaseLabel`), which are pure and tested.
- `UpdateDialog.tsx` asks for the plan as it opens and shows, before the press: how this copy is managed, how much of the bundle is rewritten, and - drawn as the refusal it is when so - whether every live session ends and how many there are.
  A release that replaces the PTY supervisor is refused by the daemon until the request carries `accept_supervisor_update`, and the dialog sends that only from the button labelled "End every session and install".
  When the plan could not know (no metadata sidecar), the same consent is offered when the install stops after the download.
  When the plan reports `supervisor_update_available` (a newer supervisor on the running protocol), the dialog adds an unticked "Also update the PTY supervisor, ending every live session" box under the sessions line, with `planSupervisorOfferLine` stating the revisions and the cost.
  Ticking it redraws the sessions line as a reap, turns the button into "End every session and install", and sends `with_supervisor_update` with that press.
  Leaving it alone installs around the sessions, so the default press can never end one.
  A source install gets the exact upgrade command with a copy control instead of a button.
  While the download runs the dialog polls `GET /api/update/install` once a second; the daemon's `daemon_redeploy_started` broadcast (with `kind: "update"` and the mode) closes it and the app-wide redeploy chip and outage overlay take over, saying "Installing update" and, for a consented reap, that the sessions ended rather than that they are held.
- The poll is an hour and only re-reads an answer the daemon already holds (it checks once a day).
  A failed poll leaves the previous answer in place rather than blinking the banner away and back through a daemon restart.
- Dismissal hides the strip immediately and persists in the background: the press is the decision, and it is recorded per version by the daemon, so it holds across a reload, a restart, and the phone.
- The switch, the last-check status, a "Check now" button, and an "Install <version>" button opening the same dialog are in Settings → Maintenance → **swe-mux version** (`update_check_enabled`), which is the tab's first section.
  It leads with the version the daemon is running (`runningVersionLabel`, over `current_version`) rather than only the check's verdict.
  "This is the latest release" answers a different question, says nothing while the check is off, and reads identically on a daemon whose check cannot reach the manifest - while the reader arriving here has just pressed Install or redeployed and is asking which build this is.
  Endpoint and reasoning: `../../design/interfaces.md`, `../../design/features/desktop-shell.md`, `../../design/features/remote-access.md`.

## Factory reset

`FactoryResetDialog.tsx`, `factoryReset.ts`

- The confirmation for returning the install to its first-run state, and the wait that follows it (`../../design/features/factory-reset.md`, `../../design/interfaces.md`).
  Every fact it shows is the daemon's answer from `GET /api/maintenance/factory-reset`, for the reason `updateCheck.ts` does not re-derive `banner`: a second implementation of "what will this destroy" would eventually disagree with the one that destroys it.
- The order is the design.
  Sessions end first - **named rather than counted**, with the ask to stop anything mid-run - because a count is a number and a name is a decision.
  Then what survives: repositories, worktree checkouts, voice downloads, the PATH shims.
  The fear a reset produces is about the work, and an unanswered fear is what stops someone pressing a button they wanted.
  Then where it goes, since nothing is deleted and the trash is both the safety net and a real disk cost.
- Consent is typed, and the phrase is the daemon's own (`confirmationMatches` compares the way the daemon does, so the button cannot arm on a request the daemon will refuse or refuse one it would accept).
- **`clearClientStorage` is the part only a browser can do.** The daemon cannot reach localStorage, IndexedDB, the caches or the service worker, and a reset that left the last install's layouts, dismissed banners and remembered tab would look like one that did not work.
  It runs after the daemon accepts, is best-effort per store, and returns the names of the stores it could not clear: the reset has already happened by then, so a thrown `SecurityError` that skipped the reload would strand the client on an install that no longer exists.
- `waitForDaemon` settles before its first probe, because the old daemon still answers `/api/health` for a moment after accepting and reloading into it would show the install that is about to be moved aside.

## Frontend overlay

`frontendOverlay.ts`

- The browser half of the hash-verified `static/` overlay a daemon may serve in place of its bundled UI (`../../design/features/desktop-shell.md`, `../../design/interfaces.md`).
  Verification, the compatibility pin and the choice all belong to the daemon and arrive as `serving`; nothing is re-derived here, for the reason `updateCheck.ts` does not re-derive `banner`.
- **The one thing the browser decides is the distinction that justifies having a UI at all:** an overlay that is installed and *refused* must not read as one that was never installed.
  From inside a browser those two look identical - both show the bundled frontend - and confusing them is precisely the "a verified-correct fix silently does nothing" failure the overlay exists to end.
  So `faulted` is separate from "not serving an overlay", `overlayStatusSummary` prints the daemon's own sentence naming both versions rather than a generic line, and Settings renders it as an error rather than as a status.
- Three states that are *not* faults are kept apart from it and from each other: a deliberate `reverted`, the install-wide `disabled` switch, and an install that is simply waiting for the daemon restart that applies it.
  The last reads as pending rather than broken, because sending someone to hunt for a fault that does not exist is its own failure.
- The section is hidden until an overlay exists. An empty panel explaining a mechanism nobody is using is noise on a page that already has a lot of it, and it appears at the moment there is something to revert.
- Settings → Maintenance → **Frontend overlay** carries the status, the revert/restore press, the `frontend_overlay_enabled` switch, and a "Reload daemon (keep sessions)" button beside them, because a revert only reaches the screen at the next daemon start.
  `swemux ui-overlay revert` is the path that does not need this UI, and is the one to reach for when the overlay is why the UI will not load.

## Fleet refresh

`fleetRefresh.ts`, `fleetLayouts.ts`, `eventRefresh.ts`, `sessionSnapshots.ts`

One cycle reads five independent daemon registries - sessions, Projects, previews, Groups, harnesses - and applies whatever arrived.

- **Every read carries a deadline** (`FLEET_REFRESH_TIMEOUT_MS`), which is `api.ts`'s own rule for a request a view cannot render without.
  These five had none, and the dedupe below then pinned every later refresh - interval, visibility, socket reconnect - behind the hung promise until the page was reloaded.
- **Slices are applied one by one**, from `Promise.allSettled`.
  A fail-fast `Promise.all` used to discard the whole snapshot for that cycle over a single transient 500.
  The layout pass is the one step that needs three slices at once (sessions, Projects, previews) and is skipped when any of them is missing; the next full cycle reconciles.
- **The in-flight cycle can be abandoned.** A cycle outrunning `FLEET_REFRESH_STALL_MS` is aborted and dropped, so a request that never settles costs one slow cycle rather than every refresh for the life of the page.
  An abandoned cycle that finally returns is ignored by generation, so it cannot move the UI backwards.
- **A caller arriving mid-cycle gets the follow-up, not the cycle in flight.**
  `await refresh()` after a mutation used to be handed a promise whose GETs left before the mutation did, and so resolved with a fleet that had never seen the change.
  Follow-ups coalesce: many callers during one cycle share one queued cycle.
- **An event requests a refresh; it never runs one.**
  `createEventRefreshScheduler` sits between the events socket and the controller: a burst settles for `EVENT_REFRESH_SETTLE_MS`, cycles never overlap, and each starts at least a gap after the previous event-driven one started - twice what that cycle took, clamped to [`EVENT_REFRESH_MIN_GAP_MS`, `EVENT_REFRESH_MAX_GAP_MS`] (1-5s) - so a slow daemon is asked less often, not more.
  Before it, every refreshing event queued a follow-up that started the moment the previous cycle ended, and on 2026-09-24 a subagent fleet's ~17 `subagent_activity` events a second held one desktop window at 2.5 full cycles a second, back to back: 12 requests a second on the daemon's one event loop.
  A refresh after the operator's own mutation calls the controller directly and is never delayed.
- **Most events re-read one row or none, not the fleet** (since 2026-10-12).
  Measured over 24 hours of the operator's fleet before the change: 645 events an hour asked for a whole-fleet read, a desktop window re-read all five endpoints about 9 times a minute, and two thirds of those events changed exactly one session's row - the status line alone (`harness_status`) 205 an hour, a checkout's Git state (`git_changed`) 53.
  `fleetEventAction` (`eventRefresh.ts`) sorts every `/events` frame into one of four answers.
  `none`: the payload or a dedicated consumer already carries the update (tool traffic, terminal input, `delivery_readiness_changed`, `provider_quota_refreshed`, and the transcript reader's cues `transcript_message` and `transcript_appended`, which `App.tsx` re-dispatches as `mux:transcript-changed` and `mux:transcript-appended`).
  `patch`: the event carries the complete new values of the fields it wrote (`payload.patch`) and the `session_revision` that made them, and they are written onto that row in place; `git_changed` and `harness_status` do.
  `session`: the event changed its own session's row without saying how (`state_changed`, the turn and subagent events, `composer_input_changed`, and the rest of `EVENT_CHANGES_ONE_ROW`), and that row alone is re-read through `GET /api/sessions/{id}`, which serves exactly the row the list serves.
  `fleet`: membership (`session_spawned`, `session_exited`, `session_removed`), Previews (`listener_detected`, `listener_closed`), anything naming no session, and any type not listed.
  The unknown-type default is the compatibility-safe direction and stays: a new state-changing daemon event cannot silently leave a slice stale.
- **A patch is ordered per field, not per row** (`applySessionRowPatch`).
  It can only be ordered against a row read from the same daemon generation the events socket announced in `events_hello`; otherwise the row is re-read instead.
  A patch at or below the row's `_snapshot_revision` is already in it and changes nothing.
  A newer one writes its fields and records their revision in `_field_revisions` *without* advancing `_snapshot_revision`, because every other field of the row is still as old as its snapshot: a snapshot taken between the two still merges, and `mergeSessionSnapshot` keeps the patched fields over it until a snapshot at or past their revision arrives.
  A new daemon generation drops every patch with the old revision domain, an unversioned mutation response leaves them standing, and a patch may never write `id`, `project_id`, or an underscore field.
- **Row re-reads have their own scheduler** (`createSessionRefreshScheduler`): a burst for one id settles for `SESSION_REFRESH_SETTLE_MS` into one read, each id is read at most once per `SESSION_REFRESH_MIN_GAP_MS`, at most `SESSION_REFRESH_MAX_CONCURRENT` run at once, and a change during a read reads the row again afterwards.
  More than `SESSION_REFRESH_FLEET_THRESHOLD` rows waiting together become one fleet read, which is cheaper than that many row reads.
  Anything a row read cannot answer falls back to the fleet read that event cost before: a session this tab does not hold, a 404, a failed read, or a response that is not that row.
- **Replayed events are not re-applied one by one.** A resumed events socket queues one fleet read on open, which supersedes every replayed row event at once and also covers the transient ones (`delivery_readiness_changed`) that are never replayed at all.
  Before this, resuming relied on the replayed events themselves to trigger the refresh.
- `fleetLayouts.ts` is the pure half: given one snapshot it returns the layouts to store, the joins to persist quietly, and the pruned join-refusal record.
  It prunes a closing session out of a layout that still shows it, so it takes the focus history and lands where the close did.
  The join rules live there - a Project mid-launch is withheld, a session this device already has a pending leaf for is not joined twice, ended sessions keep a leaf but are never given one.

## Command registry

`commands.ts`, `fleetCommands.ts`, `App.tsx`

Every keyboard chord, palette row, voice phrase and gesture runs through one list of `Command`s, built each render at the composition root.
It is in two halves, split by what each depends on:

- The **hand-written half** stays inline in `App.tsx`, because its `available` and `label` expressions read live UI state directly - the focused pane, the zoom, the drawer, the broadcast switch.
- The **fleet half** (`fleetCommands.ts`) is one command per numbered Project slot, per Project, per live session, and per Project-and-harness launch pair, with the spoken phrases each of those carries.
  That half scales with the fleet and does the string work, so it is memoized on what determines it: the Project and session records, the active Project, the sidebar order as a value (`displayOrderKey` - `displayProjects` is derived fresh every render and has no stable identity to key on), and the harness registry revision.
  Its `run` handlers reach the current render through a ref-backed facade whose identity never changes, so a memoized command can never act on a snapshot the operator has already moved past.

`paletteResults(open, commands, query)` is the gate on the search: while the palette is closed nothing is scored.
`searchCommands` fuzzy-scores the whole registry - a string build and a sort over hundreds of entries - and its only consumer is the palette's result list, yet it used to run on every render of the shell.
The gate lives in `commands.ts` rather than at the call site so the renderer harness exercises the same function the app does (`test/renderer/palette-gating.spec.ts` counts the label reads the scorer makes).

Two presentation helpers sit beside it because they are properties of a command rather than of the panel that draws it.
`commandCategoryLabel` renders a category as a word instead of the id it is stored as; it takes a string and asserts no membership, because the daemon's `KEYBINDING_COMMANDS` and the `CommandCategory` union do not agree on the set (the daemon has `notes`, the union has `git` and `history`).
`shortcutMatches` is the predicate behind Settings' shortcut filter: every term must match, and the haystack is the label, the id, the category, and the chord in both its stored and displayed spellings, so a reader who types either form of a chord finds what owns it (`test/shortcutFilter.test.ts`).

## Connection liveness

`liveness.ts`, `api.ts`

One recovery policy for every long-lived socket and load: attempt deadlines, resume signals, and backoff, plus the `fetch` wrapper's request timeout.

Nothing that reaches the daemon may end in a state only a remount can leave.
A resumed PWA can hang a WebSocket handshake or a `fetch` indefinitely without erroring, so every attempt carries a deadline (`HANDSHAKE_TIMEOUT_MS` for sockets, `REQUEST_TIMEOUT_MS` passed to `api`), failures back off, and `watchResume`/`watchLiveness` re-check on visibility, `pageshow`, `online`, focus, and a visible-only poll.
`shouldForceReconnect` is the single pure decision - stalled handshake, backoff due, or an attempt older than a suspension long enough to have killed it silently - so the `/events` socket (`App.tsx`), each `/pty` socket (`TerminalPane.tsx`), resource loads (`ProjectResource.tsx`), and autosave retries (`noteSaveQueue.ts`) all recover the same way instead of each inventing a rule.
A resume burst (visibility, focus, and online together) collapses to one attempt, and a failure surfaced to the user always offers an immediate retry.

## Server clock

`serverClock.ts`, `api.ts`

The offset between this device's clock and the daemon's, so a timestamp the daemon wrote is aged against the clock that wrote it.
It is sampled from the HTTP `Date` header inside the `api()` wrapper, the one choke point every request already passes through, so no endpoint opts in and error responses count - an outage cannot silently freeze the correction.
Latency is halved out at the round-trip midpoint and the held value only moves outside a noise floor, because the offset feeds durations the user watches count up.
`useRowClock` in `sessionRowPrefs.ts` consumes it; anything else ageing a daemon timestamp against `Date.now()` has the same bug and should read `serverNow()`.

That hook is subscribed **below** the composition root, in `SessionRowLive.tsx`, and the root must not read it.
A sidebar row is the only surface that has to re-read the wall clock on its own ("12m" is a fact about now, not about the session), and while the root derived it every five-second tick was a state change on the shell: every menu, drawer, tab strip and pane frame re-rendered to age a handful of rows, with terminal panes spared only by `TerminalPane`'s own memo comparator.
The interval behind `useRowClock` is module-scoped and shared, so N subscribed rows still cost one timer - which is what makes "one timer for the whole sidebar" and "the tick does not re-render the shell" hold at the same time.
`deriveRowFleetFacts` is the clock-free half of the row context the root does derive, once per fleet snapshot.

## Redeploy progress

`redeployProgress.ts`, `RedeployChip.tsx`

The frozen-app rebuild's two unalike stages, and everything the UI does about them.

- `redeployProgress.ts` is pure and DOM-free: the `idle | requested | building | down` phase, the probe-to-verdict transition, the `sessionStorage` sentinel, and the outcome sentence.
- The split is the whole point.
  During the multi-minute build the current daemon keeps serving, so the app stays usable and only the corner chip appears.
  The daemon-down tail blocks and suppresses request-failure toasts, because keystrokes typed into a terminal then go nowhere - the PTY sockets are proxied by the daemon, not held open to the supervisor.
- `requested` is the press itself, before the daemon has accepted anything, and exists only on the client that pressed the button.
  The accept's preflight walks every process on the host looking for one that anchors the app bundle (2.7-7.8s measured), and there is no `202`, no broadcast, and no redeploy lock until it answers - so a chip raised at the `202` left the button reading as dead for that whole window.
  The chip and its elapsed clock therefore start at the press, `confirmRedeploy` promotes without resetting that clock, and a refusal is undone by `abandonRequest`, matched on `startedAt` so it cannot take the chip away from a different redeploy learned from the broadcast meanwhile.
  Nothing probes while a request is in flight (`waitsOnDaemon`): the lock a status read reports on is claimed by the very request being awaited, so `running: false` there is the truth about a redeploy that has not begun and would otherwise read as one that already ended.
  `requested` is never persisted, and it says the same headline as `building` because the two are seconds apart and only `phaseDetail` differs.
- `applyProbe`'s `sawDown` separates "the successor is up, reload into it" from "the build failed and this is the same daemon that has been serving all along"; reloading in the second case would discard the failure message and load nothing new.
- Two consecutive failed probes are required before the overlay, so a phone waking or a momentary stall cannot raise it; the authoritative `daemon_redeploy_stopping` broadcast skips that wait.
- Restored sentinels are clamped to `building` with `sawDown` cleared, because there is no offline shell: a page that loaded at all was served by a live daemon.
- `RedeployChip.tsx` is the top-bar spinner every client shows, expandable to the phase, the elapsed timer, and the daemon-served build log tail.
  Two placements, one per top bar, and `App` mounts whichever bar exists rather than both: `inline` makes it a control inside `.mobile-toolbar`, and without it a card floating under `.app-topbar`.
  Mounting both would run a second one-second elapsed timer for a chip in a `display:none` container.
  The elapsed clock is deliberately the only progress signal once the daemon is gone, because the sole process that knows more is the one that took it away.

## Shared interaction

`dragReorder.ts`, `pointerDragClaim.ts`, `menuPosition.ts`, `modalFocus.ts`, `dismissStack.ts`,
`systemBack.ts`, `viewHistory.ts`, `keys.ts`, `workspaceTabs.ts`, `sidebarProjects.ts`, `projectSort.ts`,
`projectRecency.ts`, `sessionAttention.ts`, `humanPresence.ts`, `wheelScroll.ts`, `MenuGroup.tsx`

Pure or narrowly stateful reusable behavior: modified-Tab classification, focused-pane tab cycling, `wheelScroll.ts`'s wheel-to-horizontal translation for sideways-only tab strips and the terminal Action rail, and collapsed-Project labels.

### Drag and drop

`dragReorder.ts` owns movement-versus-hold activation decisions, reorder targets, and edge auto-scroll velocity.
Every touch hold-to-lift surface - sidebar Projects and sessions, the mobile tab bar, and the Configure Actions editor's chips and catalog - uses the single `MOBILE_HOLD_DRAG` constant (350 ms, 16 px slop); the drawer strip keeps `MOBILE_HOLD_MOVE_DRAG`, and other pointer drags keep the 5 px movement threshold.
The hold slop is wide because a past-slop move is a *cancel* rather than a deferral, so a narrow one reads a resting finger's jitter as a scroll and the lift silently never happens.
One constant rather than a per-surface value is the point: a surface that picks its own drifts from the hardening the shared one accumulates.
`listDropTargetForPoint` is the sidebar-session variant, where a row is both a slot boundary and a target in its own right: the outer `insertionEdge` of each row (30% of its height, floored at 5 px and capped at 12 px, so a 44 px phone row and a dense desktop row both stay aimable) reads as insertion and the middle as grouping.
A `groupable` predicate turns a row that cannot be grouped with into pure insertion over its whole height, rather than a middle band that quietly does nothing.
`DROP_LIST_MARGIN` is how far outside a list the pointer may stray before the drop resolves to nothing, which keeps a session drag from committing to a Project the pointer has left.
`pointerDragClaim.ts` is deliberately process-wide: a running drag claims the pointer there so the mobile gesture recognizer stands down, which is arbitration between two window-level listeners and has nowhere else to live.
`holdMenuGuard.ts` is process-wide for a smaller reason: only one finger can be holding a menu open, and the click it must swallow can land anywhere.
Every driver that opens a menu from a touch hold arms it, before the menu renders.

### Sidebar ordering and attention

`projectSort.ts` owns sidebar ordering at both levels: one Project mode applies to root Projects and Projects inside every Group, while the Group mode orders only explicit Groups.
Its device-local persistence holds only the two sort modes and Group fold state; Recently used ranks the daemon-owned `Project.last_used_at` timestamps.
Both levels take the same contract - manual order in, stable sort out - so `custom` is a pass-through and the hand arrangement is every mode's tie-break.
`projectRecency.ts` reports successful prompt submissions from terminal, Queue, and voice surfaces, and `App.tsx` records successful user-initiated session starts through the same daemon endpoint and applies monotone `project_used` events from every client.
Those events include the daemon's own stamps for a session coming to life for any other reason, which no browser can report, so the sidebar moves without a client write.
Opening or focusing any surface is never a recency signal.
`bucketRecency` makes a Group as recent as its most recently used Project, and `mergeVisibleOrder` folds a permutation of the rendered rows back into the full list so hidden Projects and empty Groups keep their slots.

`sessionAttention.ts` derives nothing itself: unread is `turn_seq > read_turn_seq` on the record the daemon serves, and its `AckMap` is only an optimistic overlay for acknowledgements still in flight, so a snapshot that briefly omits a session can never bring it back marked read.
Only a **settled** agent counts as unread, so a mid-turn session never claims the sidebar's brightest tier - unless the user hand-marked it, since `unread_pin` is a statement rather than a measurement.
A pin also suppresses the dwell acknowledgement of the pane it was set on, for that visit only: `trackPinVisits` releases the pin once the session leaves the screen and the next dwell retires it with an explicit read, which keeps a hand-set mark from outliving the reading of the thing it marked.
`projectSetRailStatus` is the same aggregate over a set of Projects, so a folded Group reports the strongest agent state it is hiding.
`humanPresence.ts` gates acknowledgement on `visibilityState === 'visible'` and window focus, which is a different question from a pane being mounted and on screen.

### Dismissal and back

Escape, the platform back gesture, and the mobile back swipe are three window-level entry points that must agree on which single level closes, so the ordering lives in `dismissStack.ts`, one DOM-free store, rather than in any of them.
It is pure and testable: temporal ordering, an `enabled` gate that never moves a level, blocking levels that absorb a pop, a repeat guard so a double-fire cannot close two levels, and a bounded trace ring for field diagnostics.
Ordering is by activation rather than registration, which lets `App.tsx` register its always-mounted dialogs and menus up front and still have them pop in the order the user opened them.
`modalFocus.ts` is its only registration path (`useModalFocus` for a focus-trapped modal, `useDismissLevel` for a drill-down inside one), which keeps membership from drifting from focus containment.
`systemBack.ts` owns the browser half and nothing else: a single sentinel history entry maintained against a `BackTarget`'s depth, with the popstates it causes itself counted and ignored, deliberately blind to which rung answered.
`viewHistory.ts` is the second rung - a bounded MRU ring of recent `(Project, view)` pairs that back walks once nothing is layered, plus the `composeBackTarget` that puts it under the dismiss stack as one target.
It is in memory rather than in `history` because Chrome's history-manipulation intervention would make gesture-less pushes skippable and focus here moves programmatically all the time; the ring is armed on the mobile layout only, recorded on every layout, and asked about liveness at pop time so a closed pane costs no press.
That composite is not what feeds `gestureOverlayDepth`, which asks a different question ("is an overlay covering the workspace") whose answer silences every non-back gesture slot.

`MenuGroup.tsx` is the collapsible menu group (desktop flyout, touch accordion) any `.context-menu` can host.
It collapses itself when its host menu unmounts, so a group left expanded is not still expanded the next time that menu opens.
