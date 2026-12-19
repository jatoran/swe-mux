# Frontend: queues, schedules, approvals, and alerts

Index: `../packages.md`.
Design: `../../../design/features/prompt-queue.md`, `../../../design/features/scheduled-runs.md`, `../../../design/features/approvals.md`, `../../../design/features/attention-ranking.md`.

## Prompt queue and fleet queue

`queueApi.ts`, `QueuePane.tsx`, `queueDraftSaver.ts`, `paneTransients.ts`, `FleetQueue.tsx`, `deliveryReadiness.ts`

Neither surface is a conversation, and the daemon owns every safety decision.

`deliveryReadiness.ts` is the one place a daemon readiness verdict becomes something a person can act on: reason code to sentence, plus what would clear it, plus whether any confirmation can override it.
Every surface that prints refusal reasons goes through it - `QueuePane`, `SendToAgentPicker`, `PromptsTab` - because four independent `join(', ')` of the raw codes is four places for the vocabulary to drift and four places a reader meets `terminal_input_after_completion` with no way to find out what it means.
An unmapped code passes through as itself rather than being hidden, and a frontend test reads the reason list out of `delivery_readiness.py`, so a new daemon reason fails the gate instead of reaching a user raw.
Two rules hold it honest.
It **never predicts safety**: it explains a verdict the daemon reached and is not an input to any decision, so nothing here disables a Send button - the browser's copy can be stale, and a stale advisory that removed the operator's only override would be a false block with no way out.
And it **never reads the composer estimate**: `unsent_input` may narrate why a block looks wrong ("nothing appears to be sitting in the composer"), and may not participate in the verdict, because an estimate that concluded "empty" would suggest safety over text nothing can see.
The daemon's own verdict already uses what the estimate cannot - a pane's screen reading - so the narration only says that a pane showing the session will confirm it.

Readiness reaches a surface three ways - the session row, the queue's own target view, and the daemon's transient `delivery_readiness_changed` frame - and `freshestReadiness` orders them by `observed_at` rather than by arrival, because none of the three is reliably the newest.
An unstamped payload loses by construction, and a reading older than a few seconds renders its age: `sessionSnapshots.ts` preserves the last known readiness across raw PTY snapshots, so an unlabelled stale verdict is indistinguishable from a current one.
The tab's zero-lag paint is the same mechanism: the row's copy is already in memory at mount, so the strip renders before any fetch, and the fetch the pane was making anyway corrects it.

`QueuePane` is strictly session-scoped: ordered list, arm/edit/reorder/cancel/skip/delete, the one-press send, stranded retarget, the draft editor, conversation auto-delivery disclosure, and schedule presets.
Its drawer rendering follows focus, and its `queue:` pane leaf pins a target.

Two rules keep the list still, and both are about where a thing is drawn rather than what it says.
`send` passes `confirm: true` on the one press, so there is no refusal to click through and no second button state.
`sendAdvice` derives the button's tone and tooltip from the advisory verdict and never disables it.
`sendAll` is the same press for everything waiting, as one `send-all` request: it flushes the open editor, then names `queueBatch(messages, saved)` - the list on screen at the revisions on screen, with the editor's own last save taking precedence over the fetch it has outrun.
`mapQueueBatchError` folds every way the queue can have moved on into one `queue_changed`, because the remedy for all of them is to look again.
Nothing is drawn in the flow between the header and the list except two one-line strips.
What the pane reports is a `Notice` drawn `position:absolute` over the foot of the pane, said through `say` and gone after `NOTICE_MS` unless a pointer rests on it.
`useNoticeClearance` moves it off the compose row when a short list puts that row where the notice rests; `noticeLift` is the arithmetic, kept pure so it is tested without a browser.
What the readiness strip knows beyond its line is `readinessNotes`, drawn as a detail over the list from the strip's mark: `hover` from a mouse or keyboard focus, `pinned` from a press.

```tsx
// CORRECT: an event the pane has to report, drawn over the pane.
say(describeOutcome(outcome))

// WRONG: a paragraph in the flow above the list, which moves every row when it
// appears - including the one whose button was just pressed.
{error && <p class="queue-pane-error">{error}</p>}
```

`paneTransients.ts` owns the two timers those need, as `useNotice` and `useHoverDetail`, and `QueuePane.tsx` holds none.
That split is a contract rather than tidiness: when a queued message goes is a constraint on the item, kept by the daemon, and `tests/test_frontend_phase5_contract.py` refuses any browser timer in the pane's source.
Nothing in `paneTransients.ts` can send, schedule or write; it only decides how long something already on screen stays there.

```tsx
// CORRECT: the pane asks for a notice and never touches a clock.
const { notice, say, dismiss, hold } = useNotice()

// WRONG: a timer in QueuePane.tsx, however harmless this one is. The next one is a
// "send in five minutes" that dies with the tab.
window.setTimeout(() => setNotice(null), 8000)
```

There is exactly one text field and it belongs to a row (2026-08-31): `+ New message` appends a blank draft and opens it, the row's pencil opens an existing one, and a double-click on a pending body does the same.
The compose control is the list's last row rather than a pinned footer, in three placements from one sticky rule: centred in the tab when nothing is queued, under the last item when the list does not overflow, and stuck to the scrollport's edge once it does.
It carries an opaque background and a sticky offset of *minus* the list's bottom padding, since that offset is measured against the scrollport without it and `bottom:0` leaves a gutter for rows to scroll through; the padding is a variable so the two cannot drift.
`queueDraftSaver.ts` autosaves it - a 500 ms debounce per open editor, held **outside** the component because the drawer being swiped shut, or focus moving to another session, unmounts `QueuePane` mid-sentence and would cancel a timer held in its state.
Blur, `Done`, unmount, retarget, `pagehide` and `visibilitychange` all flush.
The first non-empty body is a create and every later one a `PATCH`; an empty body is never sent (the daemon refuses it), so an abandoned draft leaves no row and `+` costs nothing.
Arming is a separate write in every case, and both `Arm` and `Ctrl+Enter` flush first, so neither can authorize the body the daemon happens to still be holding.
A created draft keeps its own row at the tail while the editor is open, because moving the field into the created row would replace the DOM node under the caret.

Delete uses an inline second-click confirmation, applies to every non-delivering visible state, and is also available from `FleetQueue`.
It is drawn **once** as of 2026-08-31 - a bin end-cap on the row, through the one `deleteButton` helper - because the tray's worded copy put two copies of a destructive control on screen together whenever the tray was open.
Edit and copy became marks in the same strip; arm, the delivery mode and the schedule presets keep their words, and the strip wraps as one group so a narrow drawer never orphans the bin on its own line.
Starting a draft on open is gated on `hasSoftKeyboard()`, and the token that requests it is bumped only when the caller means "compose": `App.openQueueForSession(id, compose)` passes `false` for the `queued_behind` and `not_due` reveals, which open the tab to show where an already-written message went.
`QueuePane` is the only surface carrying the **install-wide** brakes - pause-all, report-unsafe, proving counters - because it is the only queue surface that delivers and the one a person is already looking at when they decide delivery must stop.
Its `auto:` strip is also where a grant explains itself, for the same reason: a lapsed grant states the numbers behind the lapse (idle for how long, under what window, how many messages left waiting) and a grant held open by a live exchange says so, since neither is inferable from "off" or "on".
The idle window itself is a *value* rather than a switch, so the lapse notice links to Settings through `queue.grantWindow` and never offers a grant - `GrantGate` remains reserved for the install master (`../../../design/features/setting-links.md`).

`FleetQueue` is application-scoped and a **modal**: explicit authorship partition (opening on non-human), daemon-side Project and session filters, cross-target provenance and delivery state, revoke, and delete.
It delivers nothing and owns no control; it reports install-wide auto-delivery state and hands off to a target's Queue.

`queueApi.ts` owns typed clients, refusal-to-outcome mapping, head and pending selectors, deletion, and schedule and sender helpers.
Its `fetchFleetQueue` calls `/api/queue/mailbox`, whose name predates the surface's.

`App.tsx` owns Queue drawer and pop-out placement, `openFleetQueue`, `toggleAutoPaused` (the `autodelivery.pause` command that needs nothing open), fleet pending totals, the focused session's depth for the Queue tab's rail badge, and `mux:queue-changed` re-dispatch.
The badge itself is `drawerTabBadge` in `drawerTabs.ts` - one JSX-free rule for every badged tab, called by the drawer's strips and the collapsed launcher - so the two rails cannot disagree on which tabs count, the `99+` cap, or that zero draws nothing.

## Scheduled runs

`ScheduleTab.tsx`, `schedules.ts`, `scheduleListing.ts`, `scheduleCadence.ts`

The drawer's Project-scoped Schedule tab, with its own Project/all-Projects scope owned by `App.tsx` like the Processes one and resolved by the same `processFleet.resolveProjectScope`, so an unset scope (follow the active Project) and `''` (every Project) stay distinct.
It draws the inventory in sections - what needs the reader, what is armed split by schedule group (then ungrouped Recurring and One-off), and what is off and folded - with each row folded to an arm/pause switch, name, countdown, cadence and model.
Which group sections are folded is per device, in one `localStorage` map keyed by section.
Run now, Edit, a two-press Delete, the next and last run, the prompt and the run history are in the opened row.
Its full-column editor replaces the list rather than opening beside it, because at drawer width a form and a list side by side leaves neither usable.

The tab's rail badge is the active Project's count of active schedules, which is every row the tab does not fold under "Paused and finished".
`App.tsx` reads it for every Project at once from `GET /api/schedules/summary`, keyed by Project id so a Project switch re-reads nothing, and refreshes it off `mux:schedules-changed`, the event the tab itself re-reads on.
It is not derived from the listing, which resolves each row's live permission answer, target and runs.
The daemon's rule (`schedule_store.counts_as_active`) and `scheduleSections` are held to one table, `frontend/test/fixtures/scheduleActiveCases.json`, read by both test suites; change the table first.

`scheduleListing.ts` owns what the tab asks for - the active rows, and the rest only once the folded section is open - and the last answer per scope, painted on the next mount while the read runs again.

`scheduleCadence.ts` turns a cron expression into a short phrase, or into nothing when no short one is true, and decides when a time zone needs naming.
It reads the expression and never computes a fire time.

`schedules.ts` owns the types and the rest of the pure presentation: duration wording, the countdown, ordering (armed and soonest first), and draft/body conversion.
It also owns `attentionReason`, the one reason a row needs the reader, most urgent first; it is never the install-wide stop, which is stated once above the list, and never a deliberate pause.
`scheduleSections` and `groupByProject` are the list's sections and its per-Project grouping, `armedSections` splits the armed rows by schedule group, and `advancedOptionsSet` is how many folded editor options a draft has set.
`CRON_PRESETS`/`presetForCron` are the named expressions beside the cron field, matched back from the field's own text so an edited one reads as Custom, each carrying the piece of the grammar it demonstrates.

A *resume* schedule is never authored from a blank form here.
It is seeded (`resumeDraft`) by the History row's "Resume later…" or a pane's own menu, because the tab has no way to find a conversation and a run-id box would be a worse picker than the two that exist.
The editor swaps the harness and overlap controls for the target kind (each option stating its own cost through `TARGET_KIND_COPY`), the rolling-continuation ceiling, and - for a pinned fork - the cut-point list read from `GET /api/history/{id}/branch-points`.
`actionLabel` and `targetIsMissing` carry what a row does and whether its conversation still exists.

Three things the surface never does:

- It never computes a fire time.
  Cron plus timezone plus DST has one implementation, in the daemon, and the editor previews through `POST /api/schedules/preview`.
  The preview effect's dependencies are exactly the fields the daemon's preview reads - the trigger and `action` - so an error it shows always belongs to the current trigger.
- It never recomputes whether a cut point is legal.
  The daemon has read the transcript; a browser copy would drift and arm a fork that fails nightly.
- It never renders a schedule that cannot fire as if it can.
  `blocked` and a missing resume target are both live per-request answers drawn on the row.

`frontend/test/renderer/schedule-layout.spec.ts` pins the geometry, because the drawer column is the narrowest surface in the app.
Its harness is a small in-memory daemon that owns the scope the way `App.tsx` does, so the spec also pins what a press sends and that All projects stays chosen.

## Control-plane approvals

`approvals.ts`, `ApprovalChip.tsx`

`approvals.ts` is the browser-free reading of the approval axis: mode labels and descriptions, `approvalLapse` (why a stored grant is not in force - `expired`, `superseded`, `exhausted`), `effectiveApprovalMode`, the summary line, `approvalChipLabel`, and `modeUnavailableReason`.
The effective mode is recomputed client-side rather than taken from the endpoint's `effective_mode` **for the row badge specifically**, because the badge renders from the ordinary session snapshot every `update` frame already carries and must not need a request per session.
The two implementations apply the same expiry and run-id checks, and `approvals.test.ts` pins the cases where they could drift.

`ApprovalChip.tsx` leads the pane bar's `.pane-tools` group, ahead of `queue` and `transcript`, and takes `.pane-tool-label` like them.
It used to sit in a separate voice-chip group beside the per-session `tts:` control; that control moved into the voice panel's `tts` tab (`../../../design/features/voice.md`), and rather than leave `appr:` alone in a group of its own it moved in with the pane's other per-session controls, which emptied `.pane-voice` and removed it (`../../../design/features/ui.md`).
It renders `null` on a shell backend, which is what lets one group serve both header variants.
It is rendered for every agent pane *including* ones where no mode can be selected: a control that vanishes when unavailable teaches the operator it does not exist, while one that stays and states its reason teaches them what would make it work.
`approvalChipLabel` is capped at four characters and pinned there by test, because the chip shares a bar with the session name, the path, and the other tools; the numbers, expiry, and refusal reasons live in its drop-down, which registers with the dismiss stack like every other level and closes on an outside pointer-down.
The drop-down is portalled to the body and anchored from the chip's viewport rect: nested, an `overflow` ancestor in the bar clips it on both axes, which reads exactly like a control that does not work.
It does not cycle on click, because `allow_all` is not a step on the way back to `wait`, so each mode is chosen directly.

The chip owns no policy: every refusal is the daemon's, and a rejected click re-reads rather than leaving the menu showing a choice the server declined.
The one-shot Approve lives on the command rail (`TerminalPane.tsx`) and routes through the daemon rather than writing `\r`, because only the server can re-check the agent run, the screen classification, and the prompt fingerprint.

## Attention ranking

`attention.ts`, `AttentionInbox.tsx`, the head of `Notifications.tsx`

`attention.ts` is the JSX-free half: the daemon shapes, the fixed channel order, the per-channel copy, the suppression-reason vocabulary, the fan-out and budget headline builders, and `BUDGET_NOTE`, the line drawn under the budget counter saying what it never counts, so the ordering and labelling rules are testable under the node runner.
`AttentionInbox.tsx` renders channels as separate groups rather than one score-sorted list, because merging cheap-blocking with expensive-blocking work is the failure mode the whole feature exists to avoid.
It always draws the suppressed count, the budget line with `BUDGET_NOTE` as visible text inside it (never a hover title, which a phone cannot reach), and any mined rule awaiting an explicit accept or reject.
Narration is drawn as an aside under the deterministic summary, never in place of it, so a narration failure reads as a missing aside.
It leads the Alerts tab and holds no push or subscription path of its own.

## Alerts

`alertPrefs.ts`, `sessionSounds.ts`, `push.ts`, `devicePresence.ts`, `notificationPrefs.ts`,
`pushScope.ts`, `NotificationPushSettings.tsx`

`alertPrefs.ts` owns the per-device-class master and shared quiet hours; sound and push remain delivery channels under it.
`pushScope.ts` owns the one install-wide alert setting: which sessions may send a Web Push at all.
It reads and writes the `pushScope` domain under the canonical `desktop` profile, mirrors the daemon's rule (`sessionPushState`, `projectPushState`), and holds the edits the session and Project context menus make.
Those edits store only a difference from what an item would inherit, so asking for the inherited state removes the entry.
`App.tsx` draws the two menu rows from `usePushScope()` and asks `GET /api/push/reach` after an "on", because a choice grants nothing by itself.

**Not:** enforcement, which is the daemon's (`push.py`); the menus only draw and edit.
`NotificationPushSettings.tsx` is the unified policy surface and separates the current browser's subscription capability from Desktop and Mobile profile choices.
The presence heartbeat reports interaction age over `App.tsx`'s `/events` socket, and the daemon makes every push delivery decision from the same effective policy the foreground sound path applies.
