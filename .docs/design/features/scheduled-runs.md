# Scheduled runs

## What it is

A schedule does one of two things in one Project on its own, on a cron expression, on an interval, or once at a time.

- **Start a new session** (`action: spawn`). The Run menu's launch, deferred: the same `SpawnRequest` (project, backend, launch profile, cwd, name, `seed_text`), plus a trigger and an owner.
- **Reopen an existing conversation** (`action: resume`). The History browser's Resume button, deferred: a conversation named by its history run id, plus a trigger and an owner.

Either carries a prompt, and optionally a queue of messages behind it.

A schedule has one of two authors, and the author is the authorization argument.

- **A person's schedule** is a deferred press of a button its author could have pressed themselves, so it inherits their authority.
- **An agent's schedule** (`mux.request_schedule`, "Agent-authored schedules") carries the authority its *target* Project granted agents through `schedule_grant`.
  That is the same two-level grant an agent's immediate spawn already answers to (`spawn_grant`, `mux-mcp.md`): armed directly, or filed for a person to approve.

Every guard in "What a fire does" applies to both, and both go through the same spawn, resume and queue paths.
A definition is validated by the same `parse_spec` for both authors, so an agent's schedule may be anything a person's may be.

## Where it lives

- **The drawer's Schedule tab** (`frontend/src/ScheduleTab.tsx`) owns authoring, the inventory, arming and pausing, Run now, and the run history ("The Schedule tab").
  A *spawn* is authored from a blank form there.
  A *resume* never is: it is seeded from the conversation it reopens, by the History row's "Resume later…" or by a live pane's "Resume selected agent later…", because the one thing the tab cannot offer is a way to find a conversation, and a form with an empty run-id box would be a worse conversation picker than the two that already exist.
  Everything else about a seeded resume - when, how its target may move, what to say on arrival - belongs to the tab.
  It sits immediately after Processes and closes the Project-scoped block, because the two answer the same question at different times: Processes is what this Project's sessions are running now, Schedule is what it will start later.
  Like Processes it carries its own Project/all-Projects scope rather than a companion modal, because "what fires tonight" spans Projects even though every schedule belongs to exactly one.
- **The Project opt-in** is the `scheduled_runs` automation in the Projects manager (`automation-enablement.md`).
- **The install-wide settings** are in the Automation dashboard's Limits & budgets: the master switch, the sweep cadence, and run-history retention.
  There is no install-wide limit on how many scheduled sessions are open ("What bounds live sessions").
- **Failures** reach the drawer's Alerts tab through the ordinary automation notification path, so there is no second alerting surface.

## The Schedule tab

The tab is the narrowest column in the app, so a folded row is a name, when it runs and what with, and everything else opens on demand.

- **Scope** is two buttons, the Project being shown and All projects.
  The scope has three stored states, owned by `App.tsx` and resolved by `processFleet.resolveProjectScope`, the resolver the Processes tab uses: unset follows the Project the drawer sits beside, `''` is every Project, and an id is that Project.
  Unset and `''` must stay distinct; collapsing them is what once made All projects snap back to the active Project.
- **Sections**, and every row lands in exactly one (`schedules.scheduleSections`).
  *Needs you* holds an agent's pending request, an armed row that cannot fire, and a row whose last run failed.
  What will fire on its own is split by group (`schedules.armedSections`): one section per schedule group, alphabetical, then the ungrouped ones as *Recurring* and *One-off*, so a person reading the tab sees which scheduled agents belong to which system and which run alone (operator-approved 2026-12-19, "Schedule groups").
  Each of those folds, and which are folded is remembered per device; rows inside keep soonest-first order, and in the every-Project view same-named groups share a section with the Project headings inside it.
  *Paused and finished* holds everything that will not fire, and starts folded because it is a record rather than something to act on.
  *Needs you* and *Paused and finished* stay flat and tag each row with its group instead.
  Its rows are read only when it is opened: the list asks for `state=active` and draws the folded heading's number from the answer's `counts`.
  That record only accumulates, and on 2026-12-18 it was 175 of one Project's 206 schedules and 88% of every answer.
- **In the every-Project view** rows are grouped under the Project they belong to, in the order the list arrived in, so the Project whose schedule fires soonest leads.
- **A folded row** is an arm/pause switch, the name, when it next fires, then the cadence and the model.
  The switch is beside the row's fold and never inside it, because arming and opening are different acts.
  A name takes a second line before it clips, and all the room it needs once the row is open.
  Starting a new session is what a schedule does, so only a resume adds a word for what it does instead.
- **The cadence is a phrase, never the cron expression** (`frontend/src/scheduleCadence.ts`): "Weekdays 8:45 AM, 4:45 PM", "Monthly on the 3rd at 9 AM".
  The expression belongs to the editor, where it is written.
  A phrase is short and true or it is not used: `*/2` in day-of-month reads "Odd dates", because the 31st and the 1st both run, and an expression with no short true phrase reads "Custom schedule".
  The time zone is named only when the reader's own clock would disagree with it.
  The phrase reads the expression and computes no fire time, which stays the daemon's alone.
- **The model is the one the next run will use**, not only the one the schedule names (`runs_with` in the listing, `src/swe_mux/schedule_model.py`).
  A schedule that names none shows the Project's default for that harness, else the one in the CLI's own arguments or settings, else what its last session reported; a resume shows its conversation's.
  The opened row says which of those it is, and a harness with no default written down anywhere reads "Claude Code default" rather than nothing.
  It is a label: the launch resolves its own model and never reads this one.
- **A row says a third line only when it has a reason to** (`schedules.attentionReason`, one reason per row, most urgent first): a request to decide with who asked and why, a reason it cannot fire with the control that fixes it, or a failed run with its reason.
  The install-wide stop is not a row's reason: it silences every schedule at once and is stated once, above the list, with its switch.
- **An agent's pending request has no switch.**
  Arming one is approving it, which is offered as Approve and Dismiss buttons that name the act.
- **A row whose last session is still open says so** (`run_in_progress`, read live), with the consequence in its title, before the next fire is skipped for it.
- **The opened row** holds Run now, Edit and Delete, the next and last run, the model, the end date, the author, the prompt, and the run history.
  A run history entry says how it started: on time, "manual" for a person's Run now, or "run by" the agent that asked for it (`origin`, `requested_by_name`).
- **Delete is two presses.**
  It removes the run history with the schedule and cannot be undone, so the first press only asks, and folding the row drops the question.
- **The editor** leads with what, when and which agent, and folds the rest (timezone, end date, session name, group, overlap, catch-up, daily cap, follow-up messages) under More options.
  The group field suggests the groups the loaded schedules already use, so a system's schedules keep one spelling.
  The fold counts the options that are set (`schedules.advancedOptionsSet`) and opens by itself when any is, because an option that is set and out of sight is how a schedule surprises its author.
- **The trigger's preview** under the trigger field shows the next fire times, or the trigger's own error, from `POST /api/schedules/preview`.
  It is re-asked only when the trigger or the action changes, and the daemon reads only those (`schedules.parse_trigger`), so a blank name or prompt never fails it and an error it shows clears when the trigger is fixed.
  An error in any other field is Save's to report.
- **There is no refresh button.**
  The tab re-reads every 30 seconds and whenever a `schedule_changed` or `schedule_fired` event arrives.
- **Reopening the tab draws the scope's last answer at once** and re-reads underneath (`frontend/src/scheduleListing.ts`), so a moment-old list stands in for a blank one.
- **The listing reads in batches.**
  Permission, targets, titles and run history are each resolved once for the whole list (`routes/schedules.py::_schedule_views`), so the number of store reads does not grow with the number of schedules.
  Resolved per row, the 206-schedule Project took 8 to 14 seconds to open on a busy daemon, nearly all of it waiting on the store threads.
- **The tab's rail button badges how many schedules the active Project has active** (`drawerTabBadge`, `frontend/src/drawerTabs.ts`), on the drawer's tab strips and the collapsed desktop launcher alike.
  Active means armed, waiting on a decision, or stopped on a failed run: the rows of *Needs you* and the armed sections, and none of *Paused and finished*.
  It is what says, without opening the tab, whether a Project runs anything on its own; a count that included paused and finished rows would badge a Project that has not started a session by itself in months.
  It is the active Project's count whatever scope the tab was left on, because the badge is read from the rail and the tab opens beside that Project.
  The daemon counts it from three stored columns (`schedule_store.counts_as_active`, `GET /api/schedules/summary`) rather than the browser deriving it from a listing, and that rule and `scheduleSections` are held to one table, `frontend/test/fixtures/scheduleActiveCases.json`, read by both test suites.
  It draws nothing at zero, caps at `99+`, carries the count into the button's accessible name and tooltip, and is drawn like the Queue tab's badge - at the button's foot, tinted - because a schedule somebody set up is not an alert (`ui.md`, the utility drawer).

## Where a schedule is stored, and why not in the repository

Definitions are machine-local rows in the daemon's database (`schedules`, `schedule_runs` in `mux.db`), never in the Project's committed `.swe-mux/config.toml`.
A schedule that travelled with the repository would arm itself in every clone and every worktree the moment someone opened it.
This is the boundary Project Action trust already draws by keeping approval in the data directory and never in portable repository state (`project-actions.md`).

The **opt-in** is portable and is inert on its own: a clone inherits permission to run schedules and has none, which is the correct pair.

## Triggers and wall-clock time

`schedules.py` owns the arithmetic and nothing else - no storage, no spawning, no I/O.

- `cron`: five fields (`minute hour day-of-month month day-of-week`), with `*`, `a`, `a-b`, `*/n`, `a-b/n`, comma lists, and three-letter month/weekday names.
  Day-of-month and day-of-week follow the Vixie rule: when both are restricted, the day matches if either does.
  There is deliberately no seconds field and no `@daily` macro: a second axis buys a surface where a typo costs an unattended agent run every second.
  The editor puts a preset dropdown beside the field rather than instead of it: choosing one writes the expression into the input, so the next edit is to a working expression instead of to a blank box, and the field stays the source of truth.
  The presets are matched back from the expression rather than remembered from the click, so an edited one reads as `Custom` and an edit that lands back on a preset is recognised again.
  Between them they demonstrate every part of the grammar (fixed values, weekday names, ranges, lists, steps, and the day-of-month field), and the hint under the row is that preset's one-line explanation of the piece it uses.
  One of them exists to say what cron *cannot* do: there is no "every other Wednesday", because cron counts days and months and never weeks, so the fortnightly ask is answered by the 1st-and-15th preset or by an interval trigger rather than by an expression that quietly fires weekly.
- `interval`: every N seconds, from 5 minutes to 90 days, anchored on the previous fire.
  A new interval schedule waits a full interval rather than firing on save, because pressing Save is not a request to start an agent this second.
- `once`: one absolute instant, within a one-year horizon. It disables itself after firing.

A trigger has one validator, `parse_trigger`, which reads `trigger_kind`, `timezone`, the one field that kind uses, and the action - because a resume's `once` horizon is 21 days rather than a year ("End dates").
`parse_spec` validates a definition's trigger through it, and the editor's preview calls it alone, so the preview and Save refuse exactly the same triggers with the same code.
`Trigger` and `ScheduleSpec` both satisfy `TriggerFields`, which is all that `next_occurrence`, `first_occurrence` and `fires_per_day` read.

A cron schedule means a **local wall-clock** time, which is not a fixed number of seconds from the last one.
Every candidate is therefore built as local wall time and converted to an instant at the last moment, through one small abstraction with two implementations: a named IANA zone, or this host's own local time.
Host-local is the default and is the only correct one on a Windows machine, where the platform has no IANA name to hand and any fixed-offset stand-in would be wrong for half the year.
Named zones need the `tzdata` package on Windows, which is why it is a dependency: without it every named timezone fails on the primary platform, and the failure reads as a user error ("unknown timezone") rather than a missing database.

The two daylight-saving edges are decided rather than accidental, and both are pinned by tests:

- **Spring forward**, where the local time does not exist. The candidate resolves to the equivalent instant just after the jump, so a 02:30 daily job runs once that day instead of being silently skipped.
- **Fall back**, where the local time happens twice. The first occurrence is authoritative (`fold=0`), so the job fires once rather than twice; the second pass is not a later instant than the one already recorded.

A 09:00 daily job is 09:00 local on both sides of a transition, which is 23 or 25 real hours from its neighbour.

## What a resume points at

A resume names its conversation by **history run id**, never by session id.
A session is exactly the thing that drifts: a pane rolls its conversation (`/clear`), is resumed into a different pane, or ends.
Agent history rows are not time-pruned, a resume that continues a conversation inherits its row rather than opening a second one over one file, and a rollover retires the run instead of silently redirecting a schedule at unrelated work.

`target_kind` answers the question a session id would have answered wrongly, and there are three answers because "resume this later" genuinely has three.
Each option states its own cost in the editor, because the cost is the whole content of the choice.

| `target_kind` | What fires | What it trades |
|---|---|---|
| `run` | The pinned conversation, exactly as it stands | Nothing drifts. The one-off. |
| `latest_of_session` | Wherever that work has got to | Continues the last run, and accumulates. Carries a ceiling. |
| `fork_point` | A fresh fork of a pinned message, resumed | Every run starts from identical context. Claude, Codex and Antigravity. |

- **`latest_of_session`** is resolved at fire time by `session_resume.resolve_latest_run`, which follows exactly two kinds of continuation and no others: a **rollover** within one pane (`note_id` chains the runs, ordered by `agent_run_seq`) and a **resume** lineage edge into a new pane.
  A `branch`, `review`, or `handoff` edge is different work reading or forking this conversation, and following one would point an unattended schedule at something its author never chose.
  The walk is bounded and cycle-guarded; a target whose row has been deleted resolves to nothing.
- **`fork_point`** stores a message id and a side (`before`/`after`), never a byte offset, so a conversation that has moved past the pinned message is refused by name (`branch_point_unknown`) instead of cut somewhere plausible.
  The offset is resolved at each fire by `transcript_view.resolve_cut_offset`, the same decision the interactive branch picker makes: a schedule that fired on a rule the picker would have refused is an unattended session opened on a conversation the provider rejects.
  The source transcript is opened read-only and is never written, which is what makes the schedule repeatable.
  Each fire writes a **new** conversation file and leaves it: a fork is a real conversation with its own history row, so nothing deletes one automatically, exactly as when Branch is pressed by hand.
  A nightly fork schedule therefore accumulates transcripts at one per fire; the overlap policy bounds the live panes, not the files.

### Why a rolling continuation carries a ceiling

Each resume replays the whole accumulated conversation as fresh input, and the conversation only grows.
Past a point the harness compacts its own early context into a summary, so "always a continuation" has quietly become a summary of a summary - degrading rather than failing, which is the harder thing to notice weeks later.
`context_ceiling_pct` (default 0.7, 0 disables) is checked at fire time against the row's own `final_context_pct`, so it costs a dictionary lookup and cannot disagree with what the session sidebar showed.
A row with no measurement is not evidence of a full conversation and is allowed through.
The ceiling belongs to `latest_of_session` alone: the other two kinds either pin a run or start from a fixed prefix, and a switch there would read as protection and do nothing.

## What a resume may not say

The conversation's history row and its adapter already fix the harness, the argv (`--resume <id>`), and the working directory (the Project root the conversation resolves from).
`backend`, `profile_id`, `cwd` and `model` are therefore **refused** on a resume rather than ignored, and the editor does not offer them: accepting one silently would make the form promise control it does not have.
`overlap: allow` is refused for the same class of reason - a CLI opens a conversation once - so saying it at write time beats a nightly `conversation_live` skip its author reads as a bug.

## When the conversation is already open

`when_live` is a resume's answer to finding its conversation open in a mux pane at fire time.

| `when_live` | What happens | Run outcome |
|---|---|---|
| `skip` (default for a person's schedule) | The fire is recorded and nothing opens. | `skipped`, reason `conversation_live` |
| `deliver` (default for an agent's) | The prompt, then the follow-ups, are queued into the pane that holds the conversation. | `delivered` |

`deliver` is the resume its author asked for - the same conversation - arriving through the ordinary prompt queue instead of a second pane, so readiness, head-of-line order and the auto-delivery gate decide when it lands.
It is decided before the overlap guard, because that guard exists to stop a schedule *opening* a pane, and delivering opens none.
The rolling-continuation ceiling still applies: delivering into a conversation that is already too full is the accumulation the ceiling exists to stop.
A delivered run names the pane in its run row but never becomes the schedule's `last_session_id`, so a pane somebody else opened is not counted as this schedule's live session.
A conversation held by a process mux does not own (`conversation_held`) is still skipped either way: there is no pane to queue into.
`deliver` is refused on a spawn, which opens a conversation nobody holds.

## End dates

Any schedule may carry `expires_at`.
The sweep disarms a schedule past its end date before it looks for due fires (`disabled_reason = expired`), so it cannot fire in the tick it expired in, and it stays in the list with its history.
A past end date is refused at write time rather than accepted and immediately expired, and re-arming an expired schedule from the tab is refused until the end date moves.
An end date is the author's choice for a person and an agent alike: unset means the schedule runs until it is paused, cancelled or deleted.
It may be set at most 366 days ahead (`MAX_EXPIRY_HORIZON_SECONDS`).

A `once` resume is held inside a 21-day horizon rather than the one-year horizon a spawn gets.
The reason is not caution: the agent CLIs prune their own transcripts on their own timers (Claude's `cleanupPeriodDays` defaults to 30 days of inactivity), mux neither owns that file nor is consulted, and a resume parked past that window is a schedule whose most likely outcome is `transcript_unavailable`.
A recurring resume needs no such bound, because every fire touches the transcript.

## Missed windows

This daemon lives in a desktop app that sleeps, restarts, and gets redeployed, so "the machine was off at 03:00" is the normal case rather than an incident.

A fire more than 15 minutes late (`MISSED_GRACE_SECONDS`) is either replayed once, when the schedule sets `catch_up`, or recorded with outcome `missed`.
It is never replayed once per missed occurrence: the window advances past now first, so a laptop shut for a week produces one row, not a backlog of sessions.
Nothing is silently dropped either way - a missed window is a visible run row with a reason.

Daemon start repairs rather than recomputes.
A cron schedule's next fire is derived again, because a timezone database or a definition can change under the cached value; a schedule with no stored fire is armed, because an armed schedule that can never fire is the failure this feature must not have.
An interval's stored fire is left alone: recomputing it would restart the interval on every daemon reload, and a six-hourly job on a desktop app that reloads several times an hour would then never run.

## What a fire does, and every guard around it

The sweep runs on the shared background-task supervisor (`background_tasks.py`), so a fault costs one occurrence rather than the feature.

1. **Advance the window first.** A fire refused for any reason still moves `next_fire_at`, or the sweep spins on the same row for as long as the refusal lasts.
2. **Claim the occurrence.** A run row is inserted under a unique `(schedule_id, fire_key)` index *before* anything is spawned, so a daemon that dies mid-fire cannot spawn the same occurrence again on restart and two sweeps cannot race. A manual run gets its own key and never collides with the timer's claim.
3. **Check permission at fire time, not at write time**: the install-wide switch, then the Project's `scheduled_runs` opt-in, then - for a schedule an agent armed under its grant - the Project's `schedule_grant` as it stands now. Revoking any of them takes effect immediately.
4. **Daily cap.** An optional per-schedule cap over a rolling 24 hours, counting `spawned` and `delivered` runs.
5. **Deliver into an open conversation**, for a resume whose `when_live` is `deliver` ("When the conversation is already open").
6. **Overlap.** `skip`, the default, refuses to start a second run while the previous one's session is still alive ("What bounds live sessions").
7. **Act.**
   A spawn goes through `_spawn_from_body`, the identical path the Run menu, the Fleet Queue approval, and the granted agent spawn use.
   A resume goes through `session_resume.resume_run`, the identical path the History browser's Resume button uses, after resolving its target and (for `fork_point`) writing the fork.
   A second spawn path or a second resume path would be a second authority, and the one that drifted would do so silently at 3 a.m.
8. **Queue the messages** that did not start the session ("Where a resume's prompt goes") through `PromptQueueService.enqueue`. Bind-on-first-run keys each message to the session *and* its first agent run, so one can never land in a conversation it was not written for, and a per-message delay becomes a `not_before` constraint the queue enforces (`prompt-queue.md`, `auto-delivery.md`). Never a timer owned by this feature. Who the message is *from* decides how it may be armed ("What an agent's schedule says").
9. **Record the outcome** (`spawned`, `delivered`, `skipped`, `failed`, `missed`) with its reason, and notify on a failure.

A failed spawn is contained: it is recorded, alerted, and the loop continues.
The session it could not start is the only thing lost.

### What bounds live sessions

Nothing ends an agent session automatically, so something has to stop a nightly job becoming a fleet of forgotten panes.
That something is each schedule's own overlap policy, and nothing wider.

| `overlap` | A fire while the previous fire's session is still open | Who may choose it |
|---|---|---|
| `skip` (default) | recorded as `skipped`, reason `the previous run's session is still live` | a person, or an agent |
| `allow` | starts another session | a person, or an agent, on a spawn only |

`skip` bounds one schedule to one live session, so the number of open scheduled sessions never exceeds the number of armed schedules.
`allow` is the author saying each run gets its own pane; it is refused on a resume, because a CLI opens a conversation once.

There is deliberately no install-wide ceiling.
One existed (`scheduled_runs_max_concurrent`, default 3, removed at config schema 37) and counted every schedule-started session that had not exited.
Scheduled sessions are interactive panes that stay open after they finish, so three idle panes anywhere skipped every other schedule on the install: one Project's finished work decided whether another Project's schedule could fire, and the skip said "too many scheduled sessions are already running" about sessions that were doing nothing.
A stored value is ignored on load and dropped on the next save.

The row reports `run_in_progress`, the same live reading the overlap guard takes, so the Schedule tab can say "session open" before a fire is skipped for it.

### Where a resume's prompt goes

A spawn's prompt rides argv as the seed (`stage_seed_argv`), and so does the prompt of a resume that opens a pane.
It used to be pasted through the queue, where a paste that landed before the CLI had taken its terminal over arrived damaged (`delivery-readiness.md`, "A CLI that is still starting").
The queue now waits for that moment; on the command line there is none to wait for.

The prompt is the first queue item instead, ahead of the follow-ups, in three cases (`_prompt_hold`, `_deliver_into`):

- **Sending is held back**: auto-delivery is switched off or paused, or it is quiet hours (`AutoDeliveryController.send_hold`). Each is a person saying nothing goes out unseen, and once a prompt is on the command line nothing can hold it.
- **The CLI is not known to take a prompt when it resumes** (`resumes_on_a_prompt`): Pi, OMP and OpenCode. Claude, Codex and Antigravity are measured.
- **The conversation was already open**, so there is no pane to start.

A prompt on the command line does not count as a person prompting at that moment (`Session.opening_prompt_unattended`), as a queued one does not.
An agent schedule's further messages are armed, so behind an opening prompt they wait at least `OPENING_PROMPT_LOAD_SECONDS`; nothing is ahead of them in the queue any more to hold them through the load.

For a person's schedule a queued prompt (the editor's "Then say") is **the person's own message, armed**: `sender_kind = "user"`, with the schedule as its `origin`.
A person's schedule is a deferred press of a button they could have pressed themselves, and the text they wrote for the conversation is theirs, so it is sent the way anything they typed and armed is sent: automatically where the conversation has auto-delivery, and otherwise waiting armed in the Queue tab.
This is the operator's decision of 2026-12-06 (engineering roadmap Q65).
Before it the prompt was staged as a `rule` message, which the queue never arms, so it waited as a draft even with auto-delivery on while the editor said it would be delivered.
- Its delivery is not recorded as a person prompting at that moment (`queue_delivery_mark`), because they wrote it earlier.
- The Queue names the schedule as its sender (`sender_label`), for this message and for the schedule's other drafts.
- The schedule's further messages stay `rule` drafts: the editor offers no way to arm them, and the queue never arms a non-human message on its own.
- An agent's schedule is armed by a different, narrower argument ("What an agent's schedule says").

### The refusals only a resume has

Every one of these is normal rather than exceptional for a job armed days ahead, and each is recorded as a run row with a reason.

| Code | Outcome | Why it happens |
|---|---|---|
| `conversation_live` | `skipped`, no alert | A mux pane is in that conversation. Two sessions on one conversation is the cross-attribution the identity invariant forbids. |
| `conversation_held` | `skipped`, no alert | A process mux does not own holds it - typically a Claude background agent, which outlives the pane that parked it. Invisible to the pane check. |
| `context_ceiling` | `skipped`, no alert | The rolling target is already fuller than its ceiling. |
| `target_missing` | `skipped`, **schedule disabled** | The conversation has no History row any more, so it can never open. |
| `transcript_unavailable` | `failed`, alerted | The harness pruned the conversation. The likeliest permanent failure. |
| `cwd_missing` | `failed`, alerted | The directory the conversation ran in is gone - a removed worktree, usually. |
| `resume_failed` | `failed`, alerted | The pane spawned and died inside its settle window; the harness's own dying words are the reason. |

The two held cases are `skipped` and silent on purpose.
A schedule armed against a conversation its author also uses by hand meets them routinely, and alerting on each would teach its reader to ignore the alerts that matter.

A scheduled fork records a `branch` lineage edge, not a `resume` one.
`resolve_latest_run` follows `resume` edges, so calling a fork a resume would make every later fire of a rolling schedule chase last night's fork.

## Agent-authored schedules

An agent writes a schedule through `mux.request_schedule`, lists them through `mux.list_schedules`, changes, pauses or re-arms one through `mux.update_schedule`, runs one once on demand through `mux.run_schedule`, and stops one through `mux.cancel_schedule` (`mux-mcp.md`).
Before these existed an agent with a shell could already POST the Project route directly, and the row it wrote was indistinguishable from a person's and answered to no Project authority.
The tools close that by giving the capability an attributed path under the target Project's grant, and the agent skill steers agents to them.

### An agent's schedule is bounded by what a person's is

`ScheduleAuthoringService.request` translates its arguments into the same definition a person's write produces and hands it to `parse_spec`.
The trigger grammar, the one-year horizon of a one-off, the 21-day horizon of a one-off resume, the 366-day ceiling on an end date and the overlap policy are therefore one set of rules for both authors, and a refusal carries the code a person's write gets.
Nothing limits how often an agent's schedule fires, how long it lives, or how many of them a Project holds.

An agent may set `overlap` on a spawn, `expires_in_days` on a recurring schedule, and `daily_run_cap` on either.
A recurring agent schedule with no `expires_in_days` has no end date, and the result says so, so the agent knows to cancel what it no longer needs.

### The verdict

The target Project's `schedule_grant` decides, resolved through the four authority layers (`agent_authority.py`), and `schedules.agent_schedule_verdict` applies it:

| `schedule_grant` | Any agent schedule |
|---|---|
| `granted` (built-in default) | armed directly |
| `draft` | waits for a person |

A Project that has not opted into `scheduled_runs` collapses to `draft`, the way an agent spawn collapses when `session_control` is off: the request still has somewhere to go, and the approval card offers the opt-in.
An unknown level fails closed to the same place.

The verdict does not read the definition.
`schedules.fires_per_day` still measures every trigger - it walks the real occurrences the scheduler would produce over the next eight days through the same wall-clock arithmetic and takes the most inside any rolling 24 hours, stopping past 96 - but it decides nothing.
It is recorded on the row so a person reading a request or a schedule sees a number rather than having to evaluate a cron expression.

### Agents may change each other's

Where the schedule's own Project is at `granted`, any agent may edit, pause, re-arm or cancel a schedule any agent wrote.
There is no separate switch: the level that lets an agent write a schedule there lets it change one, and it is the built-in default.
Until 2026-12-18 only the session that wrote a schedule could withdraw it and none could edit one, so a schedule outlived every session able to correct it and each correction came back to the operator.

| Schedule | `granted` | `draft` |
|---|---|---|
| the caller's own | edit, pause, re-arm, cancel | cancel |
| another agent's | edit, pause, re-arm, cancel | refused, `not_granted` |
| a person's | refused, `not_yours` | refused, `not_yours` |

- **At `draft` a person reads every definition first**, so an edit would be a way past them, for the author as much as for anyone.
- **An edit is partial.** What it does not name stays, the next fire included unless the time is what changed, and the result is validated whole by `parse_spec`.
  A new trigger keeps the schedule's time zone, and a new harness drops the model and launch profile chosen for the old one.
- **A schedule that names a full model id stays on that release.** A schedule outlives releases, so the tools recommend the harness's alias (`opus`), which the CLI resolves again at every fire; a full id is a deliberate pin that somebody has to move (`backends.md`).
- **Rewriting a prompt makes the editor its author.** The prompt is delivered under its author's name, and one that resumes its own author arrives as "you set up this schedule" with nobody asked; words another agent wrote must not arrive that way.
- **An agent's edit ends a person's approval.** The row returns from `approved` to `granted` and is judged at every fire again, because what was approved is no longer what it says.
- **A request still waiting on a person can be edited and not armed**, and one a person dismissed can be neither.
- **Which conversation a resume reopens cannot be changed**: another target is another schedule.
- Every change is logged with the session that made it and the author, and the `schedule_changed` event carries `by_session_id`.

### The one brake

| Config | Default | What it bounds |
|---|---|---|
| `agent_schedule_hourly_budget` | `60` | Requests one agent session may make per hour, in any state, counted from the table so a restart does not refill it. `0` stops agents scheduling, re-arming included, and refuses with `agent_schedules_disabled`. |

The budget bounds a looping author rather than a busy one: sixty an hour is far above what a working agent asks for, and it is the only thing between a retry loop and a table of schedules.
An exhausted budget is refused with `origin_budget_exhausted` and logged at WARNING.

An identical request from the same author returns the schedule it already made instead of arming a second copy, so an agent that retries a call it could not see the answer to is safe.
`dry_run` answers with the verdict, the measured frequency, the next fire times, the overlap policy and the requests left this hour, and writes nothing; it meets the same refusal a real call would.

### Limits that were removed

Four limits shipped with agent-authored schedules and were removed at config schema 37, before a release carried them.
Each refused a schedule its author meant, and none protected anything the Project's own level does not.

| Removed | What it did |
|---|---|
| `schedule_grant = limited` and `agent_schedule_daily_fire_limit` | A middle level that armed a recurring schedule directly only up to 2 fires in any 24 hours and filed busier ones for approval. |
| `agent_schedule_max_days` | Forced every recurring agent schedule to expire within 30 days and refused a one-off more than 30 days ahead. |
| `agent_schedules_per_project` | Refused an eleventh agent schedule in one Project. |

A stored `limited` still loads.
In a Project's `.swe-mux/config.toml` it parses as `granted` (`project_files.RETIRED_SCHEDULE_GRANTS`), because that file is committed content in somebody's repository and a value that stopped parsing would make the whole config unreadable, which fails every authority field in the Project closed.
In the install's `agent_authority_default` or `agent_authority_ceiling` it is dropped by `Config.scrub_registry_maps`, so the built-in `granted` applies and no ceiling narrows it.
A stored `agent_schedule_hourly_budget` of `6` is the previous default written back rather than a decision, so the schema-37 migration lifts it to `60`; any other stored value is left alone.

### Pending requests are the rows themselves

A request that waits is the schedule row with `approval_state = pending`, disarmed with `disabled_reason = awaiting_approval`; there is no second copy of the definition for an approval to drift from.
The Fleet Queue lists it beside drafted spawns with the measured frequency, the next fire times from the daemon, the end date and the reason it needed a person, and the Schedule tab shows the same row with Approve and Dismiss.
`POST /api/schedules/{id}/decide` is one conditional update, so the desktop and a phone cannot both win.
A `PATCH` that arms a pending row is routed through the same approval, so no write path arms a request without recording who decided; the Schedule tab does not draw a switch on a pending row for that reason.
Approval arms from now - a one-off whose moment passed while it waited fires on the next sweep - and records who decided.
Dismissal keeps the row, disarmed, so the record of what an agent asked for survives.
Either way the author is told in its own conversation, if that conversation is still the one that asked, through a `rule` message armed by naming the schedule in `solicited_by`.

### Re-judged at every fire

A schedule an agent armed under its grant (`approval_state = granted`) is judged again at every timer fire against the level as it stands.
Lowering the Project to `draft` turns it back into a pending request in the Fleet Queue instead of letting it keep firing on an authority nobody would grant it today.
A schedule a person approved (`approved`) carries that person's authority and is never re-judged, and a person's edit of an agent-armed schedule makes it `approved` for the same reason; editing a pending request does not approve it.
A manual Run now is a person's own press and is never withheld.
An agent's run on demand (`origin = 'agent'`) is judged exactly like a timer fire, because it is the same authority exercised sooner.

### Running a schedule on demand

`mux.run_schedule` fires a schedule once, now, through the scheduler's own run-now path (`ScheduleService.run_now`), the one the tab's Run now uses (operator-approved 2026-12-19, so a scheduled agent can be called ad hoc by an agent as well as by a person).
It runs the schedule's own definition - its prompt, model and backend, or for a resume its own conversation - so an ad hoc run cannot drift from the schedule the way a copied prompt in a `request_spawn` would.
It claims its own occurrence key (`agent:<random>`), so it neither consumes nor collides with the timer's claim on the next window, and it does not move `next_fire_at`: the cadence is untouched.
Every fire guard applies as it does to a timer fire, except lateness: the install switch, the Project opt-in, the agent-authority re-judgement, the daily cap and the overlap rule.
A run the schedule's own rules stop is recorded as `skipped` with its reason and returned as such, rather than refused, because "the last run is still open" is an answer, not an error.

Who may is exactly who may change the schedule (`ScheduleAuthoringService._changeable` with editing): an agent's schedule, in a Project whose `schedule_grant` is `granted`.
A person's schedule answers `not_yours` - pressing Run now on it is theirs - and a request nobody has approved answers `not_approved`, because it has no authority yet to run on.
The hourly budget that bounds an agent author (`agent_schedule_hourly_budget`) is counted over the runs a session asked for too, so a looping caller stops at `origin_budget_exhausted` rather than at a schedule whose overlap is `allow`.
The run row records `origin = 'agent'` with the asking session's id and name (`requested_by`, `requested_by_name`), the `schedule_fired` event carries `requested_by`, and the daemon log carries `agent_schedule_run`, so every run - timed, pressed or asked for - is one history.

### Schedule groups

A schedule may name a session group (`group`, optional; the sidebar's own name rule, `session_groups.clean_name`).
One name does two things, so the sidebar and the Schedule tab agree about which scheduled agents belong to which system:

- **A spawn's run is filed under that heading** when its session starts (`SessionGroups.scheduled`), creating the group if it does not exist.
  It is placed by whoever wrote the schedule - `user` for a person's, which no agent may move afterwards, `agent` for an agent's - so the session-group rule that a person's placement is final holds for schedules too (`session-groups.md`).
  Filing never fails a run: a name the sidebar would refuse files nothing and is logged.
- **The schedule is listed in that section of the Schedule tab** ("The Schedule tab").
- **A resume only gets the section.** The conversation it reopens keeps the place it already has, because moving a row a person placed is the one thing groups never do.

The name lives on the schedule rather than on the group, because a session group disappears with its last session while the schedule that names it waits for its next run; the next run makes it again.
Groups are per Project, like the sidebar's, so one system spanning Projects shows as a same-named section in each.

### What an agent's schedule says

Agent-authored text is attributed rather than anonymous.
A spawn's seed and a resume's first message are headed by a daemon-written line naming the schedule, its id, the authoring agent and when it was set up - the disclosure `notify`'s envelope makes, at its fullest, because the schedule fires long after anyone could ask the author what it meant.

A reopened conversation starts on that message.
When it is queued instead, how it is armed follows the receiver-side consent rule (`agent-messaging.md`), never the sender's claim:

- A resume of **the author's own conversation** (`target_run_id` is the author's run - the "pick this up later" case) is the answer to a request that conversation made, so it is staged armed by naming the schedule in `solicited_by`, exactly like a settle-watch notice. It is sent without a person wherever the conversation's auto-delivery grant and the install brakes allow, and the request result says so when an install brake would hold it.
- A resume of **another conversation** is the authoring agent's message (`sender_kind = agent`), armed only under that conversation's own `accept_agent_messages` grant, like `notify`.
- A **person's** schedule is unchanged: `rule` messages that never arm on their own.

### What an agent may not do

- Withdraw or edit a schedule a person wrote, or another agent wrote. `cancel_schedule` disarms only a row attributed to the caller's session or to the conversation it is running.
- Run a schedule a person wrote, or one in a Project at `draft`. `run_schedule` is allowed exactly where `update_schedule` is.
- Choose a fixed fork point. Agents resume a conversation as it stands (`run`) or wherever it has got to (`latest_of_session`); `fork_point` needs a message id and is set from the UI.
- Choose a launch profile, a working directory, or follow-up messages. The tool carries a prompt, a harness and a model; the rest of a definition is edited by a person.
- Reopen a conversation under another Project's root. A resume runs in the conversation's own Project, and naming another is refused.
- Write anything while the install switch is off. That is the emergency stop, so it refuses rather than filing requests nobody can act on.

## What it deliberately does not do

- It does not end the session it started or reopened. Scheduled agent runs are interactive panes, because `completion_mode: one_shot` is shell-only, so each schedule's overlap policy is the bound rather than an automatic teardown.
- It does not cap live scheduled sessions across the install, or limit an agent's schedule beyond what a person's is limited to ("What bounds live sessions", "Limits that were removed").
- It does not let an agent schedule outside its target Project's grant. A model may write a schedule only through `mux.request_schedule`, change one only through `mux.update_schedule` and `mux.cancel_schedule`, and run one only through `mux.run_schedule`, under `schedule_grant`; there is no other agent path to a schedule that the daemon recognises.
- It does not compute a fire time in the browser. The editor previews through `POST /api/schedules/preview` so that what a user is shown before saving comes from the code that will fire it, validated by the same `parse_trigger` Save uses.
- It does not run a repository-provided command. A schedule seeds an agent prompt; executing repository content stays behind Project Action trust.
- It does not fork a conversation to get around a refusal. A conversation somebody else is holding is skipped, because forking would silently produce a *second* conversation where the author asked to return to one. Forking is a target kind the author chooses, never a fallback.
- It does not arm its own messages. A `rule`-authored prompt obeys the auto-delivery gate like every other one.

## Configuration

| Setting | Default | What it bounds |
|---|---|---|
| `scheduled_runs_enabled` | `true` | The emergency stop. Off means nothing fires anywhere. |
| `scheduled_runs_poll_seconds` | `5.0` | How promptly a due minute is noticed. |
| `scheduled_run_retention_days` | `60` | How long run history is kept. |
| `agent_schedule_hourly_budget` | `60` | Agent schedule requests per session per hour. `0` stops agents scheduling. |

`agent_schedule_hourly_budget` is edited in Settings → Prompt queue → Agent actuation beside the spawn budget; `schedule_grant` is a row in the Automation policy's agent authority table.
The per-schedule settings (`overlap`, `daily_run_cap`, `catch_up`, `expires_at`) are part of each definition and are edited in the Schedule tab's editor.

## Key files

- `src/swe_mux/schedules.py` - triggers, wall-clock arithmetic, the action/target model, validation, `fires_per_day` and `agent_schedule_verdict`.
- `src/swe_mux/schedule_store.py` - definitions, authorship, approval state, and run history, machine-local; `counts_as_active` and `project_counts`, the rule and the read behind the tab's badge.
- `src/swe_mux/schedule_authoring.py` - the one write path: a person's create, an agent's request with its authority check and hourly budget, approval, dismissal, cancellation, and the agent listing.
- `src/swe_mux/scheduler.py` - the sweep, expiry, the guards, the agent authority re-check, the fire, the resume and deliver paths, and how a message is attributed and armed.
- `src/swe_mux/session_resume.py` - the single resume authority, shared with the History route.
- `src/swe_mux/transcript_view.py` - `conversation_cut_points` and `resolve_cut_offset`, shared with the branch picker.
- `src/swe_mux/server.py` - the routes, the live `blocked` answer, the resolved `target`, and `GET /api/history/{id}/branch-points`.
- `src/swe_mux/routes/schedules.py` - the routes, including `POST /api/schedules/{id}/decide` and `GET /api/schedules/summary`; `src/swe_mux/routes/queue.py` adds `schedule_requests` to the Fleet Queue view.
- `src/swe_mux/mcp.py`, `src/swe_mux/mcp_contract.py` - `request_schedule`, `update_schedule`, `cancel_schedule`, `run_schedule`, `list_schedules`.
- `src/swe_mux/schedule_model.py` - the default model a schedule that names none will start with.
- `frontend/src/scheduleListing.ts` - what the tab asks for, and the last answer it keeps per scope.
- `frontend/src/scheduleCadence.ts` - a cron expression as a short phrase, and when a zone needs naming.
- `frontend/src/ScheduleTab.tsx`, `frontend/src/schedules.ts` - the drawer tab and its pure helpers: the three sections, the one reason a row gives, Project grouping, and the editor's fold count.
- `frontend/src/processFleet.ts` - `resolveProjectScope`, the scope resolver the Schedule and Processes tabs share.
- `frontend/src/drawerTabs.ts`, `frontend/src/App.tsx` - the tab's rail badge and the per-Project summary it is read from.
- `frontend/src/FleetQueue.tsx` - the agent schedule request cards.
- `frontend/src/HistoryBrowser.tsx`, `frontend/src/App.tsx` - the two places a resume is seeded from.

## Relates to

- `automation-enablement.md` - the `scheduled_runs` per-Project opt-in.
- `mux-mcp.md` - the three schedule tools and the authority model they share with `request_spawn`.
- `agent-messaging.md` - the receiver-side consent rule that decides how an agent schedule's message is armed.
- `prompt-queue.md`, `auto-delivery.md` - how a resume's prompt and the follow-up messages are delivered.
- `history.md` - the run rows a resume targets, and the Resume button that shares its authority.
- `transcript-branches.md` - what a fork may legally be cut at.
- `launch-profiles.md` - where the model flag for a scheduled *spawn* lives; a resume has none.
- `project-actions.md` - the machine-local trust boundary this storage decision follows.
- `ui.md` - the drawer tab registry and rail.
