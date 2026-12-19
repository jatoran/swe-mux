# Session and reset alerts

## What it is

Alerts are normalized root-session events delivered through an optional sound channel in a live tab and an optional Web Push channel that can reach a locked phone.
Supported events cover attention, completion, waiting, failure, and confirmed unexpected provider-quota resets.
Both delivery channels supplement, but never replace, the durable inbox.

This path is separate from attention ranking and unchanged by it.
Alerts here are per-event and reach devices; ranked attention incidents (`attention-ranking.md`) are per-incident, budgeted, and surface in-app only.
No ranked item, channel, or interrupt-budget setting can route to sound or Web Push, and no alert setting changes ranking.

## Contract

Optional browser-device sounds consume the same normalized event stream as the notification
inbox. Supported reasons are root turn complete, ready/waiting, approval or Q&A attention,
failure, and confirmed unexpected quota reset. Reset sounds are emitted only after the durable
quota classifier's timer, drop-size, floor, independent-confirmation, and account/auth gates all
pass. EventBus semantic deduplication collapses hook and transcript duplicates; the browser adds
a short sequence-aware guard. Events explicitly scoped to subagents/sidechains are rejected.

`turn_aborted` is a cancellation, not a failure.
It covers deliberate session shutdown, user interruption, and provider clear/rollback paths, so neither sound nor push may classify it as `failure`.
Unexpected process death remains visible through `session_crashed`, and an explicit agent failure remains visible through `turn_failed`.

Three rules decide whether an idle session is worth interrupting a human for, and all three
apply identically to sounds and to web push (`classify_notification` and
`classifySoundEvent` are mirrors; the tests pin them):

- **Running work suppresses it.** A turn end carrying `idle_reason: waiting_on_background`,
  or a `subagents`/`background_tasks` standing annotation, means the turn ended and the
  agent did not — it resumes itself when that work lands, so this is not the moment worth
  interrupting for. The one after it is, and suppressing here keeps "the chime means the
  agent is done" true instead of training the user to ignore it. Scheduled engagements
  (`loop`, `cron`) do **not** suppress: ready means ready.
- **A session settling after startup is not ready for you.** `state_changed` with
  `previous: starting` never notifies. It is inferred from PTY quiet ~1s after spawn, it is
  not even input-ready (the CLI swallows the submitting CR for seconds after it), and
  nothing about it means the agent wants something the human asked for.
- **"Ready" is held before it is believed.** See below.

The first two read fields that must be present on `state_changed`, not only on
`turn_ended` — see `features/status-detection.md` § What `state_changed` carries.

A confirmed unexpected reset is one *provider* event, not one per account. The provider rolls
the whole plan over at once, so every enabled account of that provider confirms the same
rollover inside a single sequential polling pass; the durable classifier therefore coalesces
confirmed resets per provider for 60 seconds and raises one alert carrying `count` and a
`resets` array. Confirmation already lags the drop by 5-45 minutes, so the extra minute buys
one chime per rollover instead of up to `2N` for `N` accounts. This is a source-side collapse,
not a delivery-side dedup: the push sender's 8 s `(session, category)` window is keyed on an
empty session id for resets and only ever coincidentally caught them.

The account popover reviews the whole unreviewed group in one action, and every resolution -
`seen`, `manual_usage`, `discarded` - is written server-side. Dismissal is a property of the
evidence, not of the browser that saw it, so acknowledging an alert at the desk clears it on
the phone. Reviewed evidence remains in telemetry history but leaves the active alert
summary; review cannot retract a sound already emitted for the original confirmed event.

## Settling the "ready" alert

`waiting` ("the agent is ready for you") is raised by a *state transition*, and a transition
into `idle` is a claim about the future that the next two minutes can falsify: a turn-end
notify lands mid-turn, the PTY watchdog reads an idle prompt during a pause, a Codex
`agent-turn-complete` arrives before the model is done. Nothing at the moment of the idle
distinguishes those from a real turn end — only what happens next does. So the category is
held for `WAITING_SETTLE_SECONDS` (120 s) before any routing decision, and the agent
resuming cancels it, reusing the same cancellation the deferral path already had.

120 s is measured, not chosen: over one 10-hour, 17-session day, 89 of 211 idle transitions
were back to `working` inside that window with no human input in between. The 8 s
semantic-dedup window caught none of them, because the flaps run 11-50 s. Categories that
are true the instant they are raised (`failure`, `reset`, questions, and elicitation) are never held.
Approval attention has its own 5 s stabilization before `approval_needed` exists.
The same stabilized event drives sidebar state, foreground sound, automation attention, and web push, so an auto-approved review produces none of them.
An approval a Codex auto reviewer is answering is held further, until the CLI actually draws the dialog or a 60 s ceiling passes, because nothing else distinguishes it from an approval the user is being asked (see `status-detection.md` → Approval stabilization).
This is separate from the 120 s waiting settle and from device deferral.

A settle and a deferral are different questions and compose: the settle asks "did the agent
actually stop", the deferral asks "is the human somewhere else", so a held-then-deferred
ready alert can arrive up to ~165 s after the idle. Anything that resolves a session
(human input, the agent resuming) cancels both — `cancel_pending`, not just the deferral
map, or a settled alert outlives the resume that falsified it.

## Web push and device routing

Sounds need a live tab, which is dead exactly when an alert matters most — a locked phone.
Web Push is the tab-independent path, and its filtering therefore runs on the daemon, before
any tab exists to filter it. Each subscription records a device-class profile; that profile's
server-stored notification settings decide enablement, per-category opt-in, and quiet hours.

`suppress` decides which presence silences a profile: `never`, `focused` (this device has the
app open and its sound already covers it), or `anyDevice`. `anyDevice` is the mobile default
and also routes around the *other* device, so a phone does not buzz for an approval the user
is watching happen at their desk. It replaces an earlier `suppressWhenFocused` boolean, which
migrates: an explicit `false` becomes `never`; the never-chosen default `true` becomes the
profile's new default.

What counts as "at that device" is defined once, in `features/device-presence.md`: fresh
heartbeat, visible, focused, and interacted with inside the activity window — deliberately
stricter than focus, and failing open to absent. Push consumes that verdict; it does not
define it.

Being active elsewhere *defers* the alerts worth chasing (`attention`, `waiting`) rather than
dropping them. Plain suppression assumes the user stays put; they don't — they get up
mid-turn, and the notification they most needed is the one it eats. A deferred push waits ~45s
and then delivers, unless the user interacted with the other device after the alert was
raised (they were there and chose not to act), or the session was dealt with in the meantime —
human input into it, or the agent resuming, cancels anything held for it. Enablement, category
and quiet hours are re-checked when the deferral fires, since it can cross into quiet hours.
Categories that go stale while held (`complete`, `failure`, `reset`) are dropped, not deferred.
`session_exited` and `session_crashed` also cancel every pending settle and deferral for that session before any terminal failure alert is considered.

`complete` is suppressed (`turn_end_unproven`) for a turn end the status watchdog only read off the screen, in push and in the browser's sound alike: the agent reported no end and may still be working.
The idle that came with it still raises `waiting`, whose settle window is what tells a stopped agent from a misread screen, and the agent's own report of the end raises `complete` as usual.

## Push scope

The per-profile settings decide *how* a device is alerted.
None of them can say *which sessions* are worth a push, so a fleet of twenty pushed for all twenty or for none.
The push scope is that answer, and it is the one alert setting that is not per device class.

- SCOPE DEFAULT (`mode`): `all` pushes for every session nobody chose, and is what an install that never opened the setting has.
  `selected` pushes only for the chosen ones.
- CHOICE: the operator's own `on` or `off` for one session or one Project.
- A session's choice beats its Project's choice, which beats the scope default.

It is one document, the `pushScope` settings domain, stored under the canonical `desktop` profile whichever device wrote it: `{"mode", "sessions": {id: "on"|"off"}, "projects": {id: "on"|"off"}}`.
A choice is made at the desk and has to be honoured by the phone, and a menu can draw one effective state only if there is one, so a scope keyed to the device class would have had no single answer to show.
That is also why a choice does not override a profile's push channel: the channel is per device class, so "this session is on" could then mean on for the phone and off for the desktop.

**The scope is a filter and never a grant.**
An in-scope alert still needs a subscribed device whose profile has the alert master on, the push channel on, the event opted in, and no quiet hours in force, and it is still routed and deferred by presence.
No choice reaches past any of those.
An out-of-scope alert is recorded and dropped once, before any subscription is consulted.

The scope applies to Web Push only.
Sounds are a live tab's own channel and follow the Project `notification_sounds_enabled` option; the durable inbox is unaffected.

An alert that belongs to no session - a provider quota reset - is not a session's alert, so choosing sessions does not silence it: its per-event opt-in still decides.

### Where it is changed

- The **session** and **Project** context menus each carry one row that shows the effective state and where it comes from (the session, its Project, or the default) and flips it on one press.
  The same menus open by long-press on a phone.
- A press stores only a difference from what the item would inherit.
  Asking for the inherited state removes the entry, so the item goes back to following its Project and the default instead of pinning today's answer against tomorrow's change to either.
- Settings, Alerts holds the scope default and one control that clears every choice.
  It sits outside the Desktop/Mobile profile block because it is not a profile setting.

### Staying honest

- The scope is read when an alert is *sent*, not when it is raised.
  `waiting` is held 120 s and a deferral another 45 s, so a session switched off inside either hold does not push when the hold ends, and one switched on does.
- Switching an item on grants nothing by itself, and the only symptom of a missing gate is a push that never arrives.
  The menus therefore ask `GET /api/push/reach` after an "on" and say so when no subscribed device has alerts and push enabled.
- A session's choice follows the sidebar row, not the session id.
  Restart and Resume replace a session in place under a new id (`session_restarted`, `session_resumed_from_inactive`, `session_resumed_from_ended`, each naming the id it `replaced`), and the sender moves the choice onto the new id, so a session that was switched on does not go quiet after a restart.
- A session's choice is dropped when the session is removed from the registry (`session_removed`), and a Project's when the Project is removed.
- The sender republishes `settings_changed` after either, because every browser writes the document back whole from its cache.
- The rule exists twice, in `push.push_scope_decision` and `pushScope.ts`.
  Both test suites read `frontend/test/fixtures/pushScopeCases.json`, so the state a menu shows is the state the sender acts on.
- A failed Project lookup, an unknown mode, or a malformed choice all resolve toward pushing: the failure mode of this machinery is a redundant push, never a silenced one.

## Decision telemetry

Notification decisions are internal telemetry, not choices presented to the user.
The sender appends a content-free row at each relevant stage: classification, settle, route, and delivery.
Rows share a random candidate id and carry the source session, event type and sequence, category, optional device profile, planner verdict, actual outcome, and a stable reason code.
They never carry a notification title or body, terminal content, subscription endpoint, preference payload, or credential.

Classifier suppressions and settle cancellations are recorded even though no push is attempted.
A push scope refusal is a `route` row with no profile (or a `delivery` row for an alert that was deferred) whose reason names the layer that decided: `scope_session_off`, `scope_project_off`, or `scope_unselected`.
Immediate sends record `delivered` or `failed` after the push call returns.
Deferred sends record the initial route decision and their later delivery, suppression, failure, or cancellation.
Telemetry failure is fail-open for notification delivery: persistence errors are logged but do not suppress an eligible alert.

Rows use the operational-telemetry retention period and are removed by its hourly retention pass.
`GET /api/diagnostics/notifications?days=N` accepts a positive window no larger than that retention period.
It returns record and candidate totals, exact grouped decisions, and a `waiting` summary with held, classifier-suppressed, settle-cancelled, settle-survived, delivered push count, delivered candidate count, failures, and delivered pushes per 10 hours.
The endpoint exposes no user-authored or provider-authored content.

## Preferences

Every alert preference is stored on the daemon under a Desktop or Mobile device-class profile so either device can configure both profiles and the push sender can enforce policy without a live browser.
The one exception is the push scope, which is install-wide and described under "Push scope".
The `alerts` domain owns the profile-wide master and one quiet-hours schedule, including overnight ranges.
The `sounds` and `notifications` domains remain independent delivery-channel policies under that master.
Muting the master suppresses sound and push without changing either channel's enabled state or any per-event choice.
The sidebar bell controls this shared master and must be labelled as Alerts rather than claiming to control only notifications.

The Settings surface has one device-profile selector, one master, two channel toggles, and one event matrix.
Each event row selects a sound or `Off` and independently enables push.
Browser push subscription and permission are capability state for the current physical browser, not profile policy, so they are displayed separately from the Mobile/Desktop push channel toggle.
The durable inbox remains available while alert delivery is muted.

Profiles created before the `alerts` domain derive the master from either legacy channel being enabled.
Legacy push quiet hours win while push is enabled; otherwise enabled sound quiet hours are preserved.
The first unified-policy edit persists an explicit `alerts` domain without rewriting the legacy channel blobs or losing custom audio and event choices.

The shared sound library contains seven bundled presets plus one optional audio file no larger than 512 KiB stored as a data URL.
Uploading a custom sound adds `Custom` to the same preview and event-selection surfaces; it does not reassign events.
Removing it resets only events assigned to `Custom` back to Two Tone.
Legacy sound preferences with one global selection migrate that choice to every event.
The seven curated 0.5-second presets are copied from the MIT-licensed Orca reference and retain its license beside the assets.
Library clicks and event-row Preview actions play without changing other event assignments; selecting from an event dropdown assigns and previews that event's choice.
Two Tone is the default.
Previewing unlocks and validates browser playback.
No arbitrary script or shell hook runs, and existing inbox/toast delivery remains independent.
A portable Project may disable sounds for its own events, but cannot enable a device whose shared master or sound channel is off.
The daemon exposes the packaged files at `/notification-sounds`; this route must remain separate from the SPA fallback so preview clicks receive audio rather than `index.html`.

## Key files

- `frontend/src/sessionSounds.ts`
- `frontend/src/alertPrefs.ts`, `frontend/src/notificationPrefs.ts`
- `frontend/src/pushScope.ts` (the push scope: its shape, its rule, and the edits the menus make)
- `frontend/src/App.tsx` (the session and Project menu rows)
- `frontend/src/NotificationPushSettings.tsx` (the unified Alerts settings surface)
- `frontend/src/push.ts` (subscription lifecycle; presence itself lives in
  `features/device-presence.md`)
- `frontend/src/ProviderAccounts.tsx`
- `frontend/public/notification-sounds/`
- `src/swe_mux/push.py`, `src/swe_mux/settings_store.py`, `src/swe_mux/operational_telemetry.py`
- `src/swe_mux/routes/push.py` (`GET /api/push/reach`)
- `frontend/test/fixtures/pushScopeCases.json` (the scope rule's one table, read by both test suites)

## Relates to

- `features/device-presence.md` — supplies "is the user somewhere else", and the
  "did they touch it since" question a deferred push turns on.
