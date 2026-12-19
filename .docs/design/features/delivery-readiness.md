# Evidence replay and delivery readiness

## What it is

The versioned replay corpus provides a deterministic regression boundary around every observed
harness and a provider-neutral, read-only delivery classification.
It does not type into a PTY or authorize automation.

`delivery_state` is separate from display state:

- `safe` means every required root-lifecycle, run, observation, and human-input fact is
  positively known, and nothing contradicts the screen the agent draws its prompt on.
- `blocked` means current evidence positively forbids delivery, such as working, approval,
  elicitation, rate limit, a screen that is not the agent's own, recent/post-completion
  input, interrupted turn, demotion, exit, a stale transcript, or a non-local terminal boundary.
- `transcript_stale` blocks rather than degrading to unknown. When the followed transcript is
  no longer this PTY's conversation (an unfollowable in-CLI `/clear`/`/new` — `backends.md`),
  every positive signal here is being read off a retired conversation, so the evidence is not
  *missing*, it is *wrong about a different session*. Writing into a session whose state we
  are provably misreading is precisely the false-safe case this contract exists to prevent.
  Because it is a hard block with no softer degradation, the cost of raising it wrongly is
  paid entirely by the operator — see the 2026-08-06 correction.
- `unknown` means evidence is missing, stale, replaced, or degraded. Unknown is never safe.

Two writers act on a `safe` verdict, because both type a line and an Enter into a composer on its strength: a queue delivery, and the exit keys a session end types (`session_end.py`, `sessions.md` "Ending a session types nothing into a dialog").
Both carry `delivery_condition(verdict)` (`delivery_readiness.py`) into the terminal writer, so input that lands after the verdict refuses the write.
A stop that gets anything short of `safe` types nothing at all.

Interrupt intent does not make a session deliverable.
`interrupt_pending_at` changes only the visible status and timer; the open root turn continues to block until provider evidence or the owned PTY confirms `turn_aborted`.
Interrupted, superseded, error, and length outcomes remain blocked by their typed root-turn reason rather than being treated as successful idle completion.

`local_terminal_boundary` is a required readiness check.
A session whose runtime boundary is `remote` is hard-blocked with `remote_terminal_boundary`, regardless of an otherwise idle-looking prompt.
An unrecognized or unavailable boundary is hard-blocked with `terminal_boundary_unknown`.
Only an explicit `local` boundary satisfies the check.
This keeps SSH authentication and remote shells out of inferred auto-delivery target sets while
preserving ordinary manual terminal input.
The readiness evidence records the boundary, remote authority, and remote transport state but
never terminal bytes or authentication prompt text.

Standing-activity annotations (`status-detection.md` § Standing-activity annotations) are
deliberately invisible to this classification: an idle session with an armed `/loop`, a
cron schedule, background tasks, or a decaying subagent annotation is exactly as
deliverable as an idle one — that is the user-facing point of modeling them as
annotations rather than states. The corpus pins a loop-armed idle turn end evaluating
`safe`.

`interject_state` is a second, strictly narrower classification beside `delivery_state`,
and never a relaxation of it.
It answers a different question - may text be written into a turn that is *currently running* - and it exists because `blocked` covers a dozen unrelated situations of which only one is "the agent is busy".
The rest are an approval dialog, a model picker, an elicitation, a rate limit, a retired transcript, a remote shell, and writing into any of those is corruption rather than urgency.
So it does not ask whether a block is overridable; it asks for a positive, corroborated reading that a turn is running and nothing else is true:

- the only hard block is `root_agent_working`, and
- the CLI's own screen agrees (`pty_state == "working"`, the "esc to interrupt" affordance).
  Requiring both is what closes the window between an approval dialog appearing and the daemon recording `awaiting`: the screen rules classify an approval prompt as `approval` and a picker or viewer as `uninformative` *before* any working marker is considered, and an unreadable tail is not corroboration either.
- run identity is stable, lifecycle evidence is fresh, the observation channel has spoken, the adapter's etiquette is known, and the boundary is local, and
- nothing has touched the composer since the turn started.
  The ordinary `partial_input_absent` check cannot see this: `input_revision_at_completion` is deliberately `None` mid-turn, because the CLI consumed the line the operator submitted and there is no completion boundary to compare against.
  So the tracker keeps its own `input_revision_at_turn_start`, snapshotted when the phase becomes `working`.
  Queue delivery is itself accounted as operator input, so a mid-turn write already made into this turn also fails this check - deliberately: one splice per running turn, and the boundary resets when the turn does.

Only `send_next` consumes it, and only for an item whose sender asked for it
(`constraints.delivery = "now"`, `auto-delivery.md`, `agent-messaging.md`).
It is not an override and does not become one: the non-overridable protections run before it, and the controller still cannot pass `confirm`.

Every result remains `authorized: false`: the tracker classifies evidence and never grants
authority. Callers act on that classification, all outside this module: the Phase 4
queue's `send_next` (a human act, with an explicit confirm for blocked/unknown), the
Phase 5 auto-delivery controller (which requires `safe` held continuously across a window
and can never confirm), and, since Phase 7.6, the session-control `interrupt` operation. An
interrupt is a PTY write, so it consumes this predicate with the same fail-closed contract:
`safe` proceeds, `blocked` refuses, and `unknown` never authorizes, because interrupting a
session that is mid-approval-prompt or in a menu is corruption, not a stop
(`mux-mcp.md`, `session_control.py`). Unlike `send_next`, the interrupt offers **no** confirm
override — a not-safe interrupt is always refused. See `auto-delivery.md`.

The controller's authority is still separate from this classifier: the install master must be
enabled, and the daemon materializes a bounded default-on grant for each live agent run. A
per-conversation opt-out, global pause, expiry, or exhausted send cap keeps it from acting even
when readiness is `safe`.

**Promotion criteria.** Widening auto-delivery beyond its Phase 5 bounds requires zero known
false-safe results across six fixture classes — `approval_required`, `awaiting_user_input`,
`rate_limited`, `subagent_activity`, `active_operator_input`, `run_replacement` — pinned by
`tests/test_delivery_readiness_promotion.py` both directly against this tracker and over the
golden corpus below, plus a volume/duration proving period counted in SQLite and reported at
`GET /api/queue/auto`. An operator's unsafe report resets the clock and pauses the feature.

## Runtime evidence contract

Native hooks and transcripts normalize to root-scoped lifecycle/tool events or explicitly
subagent-scoped activity. Child stops never complete a root turn. Hook/transcript duplicates
coalesce on the bus (`EventBus._semantic_key`), and only within one turn: the key carries the
observer's turn generation (`turn_epoch`) beside any native `turn_id`, so two turns'
boundaries never fold into each other.
The tracker learns turn boundaries only from these events, and `root_agent_working` never
ages out, so a folded close is not a missed update but a session blocked until its next real
turn - measured on agy 2026-12-06, where a trailing record's phantom turn had its close folded
into the hook's, and a queued message sat behind an idle session for 13 minutes.
Every fold is counted in `GET /api/diagnostics/background` (`event_bus.recent_coalesced`),
and a folded turn boundary is logged at INFO.
Completion boundaries remain tied to a stable `agent_run_id` — and
"stable" now includes the in-CLI conversation boundary: a `/clear` mints a new run id, so
`stable_run_identity` fails and the tracker refuses until the successor proves itself.

Observation liveness and measurement confidence are separate facts.
Transcript growth at or after the latest transcript-backed root hook makes the transcript authoritative for ordered turn boundaries.
A newer hook leaves hooks active until the tailer reports again.
`parser_status == "degraded"` withholds new token, context, cost, and model measurements and the UI labels existing figures stale, but it does not by itself change lifecycle authority or delivery readiness.
Conversely, a parser that still reads `ready` cannot make a silent transcript authoritative.
This split preserves transcript precedence because Claude and Codex hooks are unordered retried side channels, while preventing an old confidence bit from suppressing current lifecycle evidence.

Provider identity and transcript ownership are prerequisites for interpreting that evidence.
Root-process provider identity is immutable; nested launcher hooks cannot replace it. A
transcript/native pair claimed by another live session is rejected, and multiple unowned
candidates remain unknown rather than being selected by recency. Adoption repairs legacy
supervisor metadata before restarting observers, so sibling state, model, token, context, and
delivery facts cannot become authoritative for the wrong session.

The daemon reads the screen switch (`\x1b[?1049h/l` and the older `?47`/`?1047` spellings)
off the PTY stream itself (`screen_mode.py`), so it holds this fact for every session and
not only for one somebody is watching; an adopted session replays its retained scrollback
through the same parser, because the switch is written once at startup and never repeated.
The browser also reports xterm's active `normal|alternate` buffer after input ownership, on
buffer changes, and periodically, but that report is diagnostic and can never block. It is
not the same kind of fact: xterm reports the buffer *its own replayed copy* of the stream
selected, so a pane that attached after the child's `?1049h` scrolled out of the retained
scrollback reports `normal` for a child that has been on the alternate screen since startup
— measured on a live Claude session right after a daemon restart. A derived state that is
wrong exactly when the daemon's own reading is missing cannot stand in for it. Terminal protocol responses and mouse reports are labeled separately
and do not count as human input; keystrokes and bracketed paste advance an in-memory input
revision. The daemon evaluates these facts synchronously without an await boundary. It
stores bounded reasons/transitions only—never terminal bytes or prompt bodies.

**Corrected 2026-07-30 — four preconditions no real session could satisfy.** `safe` was
unreachable, so every queued message needed the operator's explicit override, which trains
the operator to click through the one prompt that is meant to stop them. Each is now
evidence rather than a prerequisite:

- **An attached browser and an exclusive input owner were required** (`terminal_observer_
  disconnected`). Delivery is the daemon writing to a PTY it owns; a rendering pane is not
  part of that, and demanding one blocked every session the operator was not looking at —
  the entire population a queue exists for. Both facts remain under `evidence`.
- **The alternate screen was treated as danger.** Claude Code enters it at startup and never
  leaves, so a *watched* Claude session was permanently `alternate_screen_active` while an
  unwatched one was `terminal_observer_disconnected`: both branches blocked. What is checked
  now is a *change* away from the screen the CLI was on when its root turn completed — the
  moment it had definitely just rendered its prompt — which needs no per-version or
  per-configuration knowledge and does not punish a Codex launched with an explicit
  `tui.alternate_screen` override. `ADAPTER_DELIVERY_ETIQUETTE[…]["screen"]` (claude
  `alternate`, codex `normal`, because mux launches Codex with `tui.alternate_screen="never"`
  for scrollback) is the fallback when a completion predates any screen evidence. Absent
  screen evidence is missing, not damning.
- **Mouse reports counted as typing.** xterm delivers them on the same channel as
  keystrokes once the child enables tracking, so a pointer crossing a pane advanced
  `input_revision` (~170 per 20s on one live session) and readiness read that as a
  half-typed prompt in the composer — `terminal_input_after_completion`, permanently, since
  the completion snapshot only moves at the next turn. `pointer_report_kind` (`server.py`)
  now classifies them: a click or wheel notch is presence and moves the operator-quiet
  clock, pure motion is neither, and neither advances the revision.
- **Lifecycle evidence expired after five minutes**, so an agent parked at its prompt — the
  most deliverable state there is — decayed to `lifecycle_evidence_stale`. The bound now
  applies to every phase except a completed root turn on a still-idle session, which is a
  resting state that any new activity (a turn start, an approval, operator input) would
  itself contradict through a path this tracker already watches.

**Corrected 2026-07-30 (second pass) — readiness did not survive a daemon restart.** The
tracker's lifecycle memory lives in the daemon process, and the observer deliberately
suppresses replayed history, so a session that was already idle when the daemon restarted
had no record that its last root turn finished — and `parser_status` only reaches `ready`
off a *live* transcript record, which such a session cannot produce until its next turn (no
hook fires while it waits). Both gaps closed at once: when the observer's catch-up settles
(`catchup:settled`) it leaves `observation_state["catchup_settled"]` on the session, holding
the number of records it read plus the input revision and screen mode *at that instant*, so
the composer-collision guard still measures from when the conclusion was true. The tracker
picks it up on its next evaluation and takes it as a completed root turn *only when it has
no lifecycle evidence of its own* — it fills a gap, it never overrules — and a non-zero
record count as proof of observation capability, since reading and interpreting this
session's own transcript is exactly what that check asks.

It is left on the session rather than only announced because ordering had already eaten the
announcement: adoption catches observers up hundreds of lines of startup before
`fleet.start()` subscribes to the bus, so on a live fleet the one session whose observer
settled during startup emitted `root_turn_settled` to no subscriber at all. The event is
still emitted for the audit trail and the live path — but never as a synthetic `turn_ended`,
which would fire read-aloud, notifications, and turn observers for a turn that ended before
the restart.

**Corrected 2026-07-30 (third pass) — a new session could not send its first prompt.** Every
signal above is about a turn *ending*, which a session nobody has used yet cannot produce, so
the first message to a fresh agent was refused as `no_root_lifecycle_evidence` on the one
session where nothing can possibly be in flight. The CLI's own `SessionStart` hook is the
positive evidence that was being ignored: it now sets `observation_state["session_start_seen"]`
and readiness takes it as `agent_started_awaiting_first_prompt` once a settle has passed —
but only for a session with `input_revision == 0`, because keystrokes mean a composer whose
contents this cannot see.

The settle is `AGENT_FIRST_PROMPT_SETTLE_SECONDS` (8s from the spawn the tracker observed,
plus the ordinary debounce), and it is a timer on purpose. Measured against Claude Code
v2.1.220: the session reports idle at spawn+1.02s but a submitted line is **silently
swallowed** until spawn+~4.5s — the paste lands in the composer and only the CR is dropped,
so the message sits there looking delivered, which is exactly the false-safe this contract
exists to prevent. A submit at idle+3.0s failed and at idle+3.5s succeeded, 3/3 each way. The
PTY offers nothing better to key on: output goes quiet from spawn+1.0s to spawn+3.4s and only
*then* paints the composer, so "the terminal settled" fires inside the swallow window — which
is also why the status layer's own one-second startup fallback calls this idle, and why only
the CLI's hook counts here.

**Corrected 2026-08-06 — `transcript_stale` fired on healthy Codex sessions.** A finished,
idle Codex agent refused its armed queue message, and the operator's forced send reported
`Not safe right now: transcript_stale`. Nothing was stale: staleness was being measured with
`stat().st_mtime`, and Windows does not keep a live file's last-write time current. Measured
across five Codex rollouts, every one reported an mtime frozen at the file's *creation* while
its content ran 290 s to 3.5 h ahead, and every Win32 timestamp API agreed. The affected
session's ledger held 30+ `observation_stale` events, all citing one unmoving
`transcript_mtime`.
The first correction was to date live writes from the daemon tailer's size polling rather than from the filesystem and retract a stale claim when the followed file is written again.
The remaining late-bind race was measured on 2026-08-07: the first observer could attach after Codex had already written the whole turn, so every byte was correctly historical, `transcript_growth_ts` stayed zero, and the frozen creation mtime again won.
The observer now also retains the newest valid provider timestamp carried by a record in the followed transcript.
That timestamp preserves its original age across daemon replay, but a catch-up containing `task_complete` within the hook quiet window corroborates the completed turn and retracts an earlier inferred `transcript_stale` claim.
Explicit conversation mismatch claims are not retractable through this path.

This is the failure mode the four corrections above share, in its most damaging form. A hard
block with no softer degradation, raised by evidence that is silently wrong, presents to the
operator as a session reading `idle · turn complete` in every surface while the queue refuses
it — so the only way to work is to override, every time, which is precisely how the
confirmation that exists to stop a genuinely unsafe send stops being read. A false `blocked`
is not the safe direction of a mistake; it is how the safety mechanism gets trained away.

What carries the safety argument after those four is the composer-collision guard,
`partial_input_absent`, which asks whether the composer holds anything a delivery would land
on (§ The composer).
Without a current screen reading it compares the input revision against its value when the
root turn completed and requires the composer estimate to be empty, so anything the operator
typed since - including opening a pager, which takes typing - still blocks.

**Closed 2026-07-28 (with Phase 4.5).** `POST /sessions/{id}/input` and broadcast fan-out
previously wrote to the PTY without advancing `input_revision` / `last_input_event_ts`,
without emitting `terminal_input`, and without an ended-session guard, so REST-delivered
text — `swemux send`, note send-to-agent, the prompt library's delivery path — was invisible
to these counters and every readiness report emitted `partial_input_absent` /
`operator_quiet` as satisfied for text sitting undelivered in a composer. All operator
input paths now share one accounting helper (`operator_input.record_operator_input`): the
HTTP route (`source="http"`, 409 for ended sessions), broadcast per-target
(`source="broadcast"`, `input_owner=False`; ended targets skipped, and so are targets
whose supervisor connection is unreachable, whose bytes would be discarded), voice
(`source="voice"`), and — since Phase 4 — prompt-queue delivery (`source="queue"`,
`input_owner=False`; both the paste and the submit write, see
`features/prompt-queue.md`). Deliberately NOT counted: automation `write_pty` and
process-action interrupts — those are not *operator* input, and advancing the
operator-quiet clock for them would mask a different hole. The WS path keeps its own
throttled accounting.

**One writer, and a write that carries its verdict (2026-10-18, `DAEMON_LOAD_ISOLATION.md` item 25).**
Every PTY write now goes through the session's terminal core (`TerminalCore.write`), the accounted ones included: `record_operator_input` calls `TerminalCore.write_operator_input`, which writes and then advances the revision and the last input's time, and the two unaccounted writers above call `TerminalCore.write` directly.
`tests/test_pty_single_writer.py` fails on any `pty.write` or `pty.resize` outside the core and the PTY implementations under it.
The reason is the race the terminal gateway will open.
Readiness is judged and the paste written in two steps, and once keystrokes arrive in another process a keystroke can land between them, so the verdict the queue acted on is no longer the verdict for the composer it writes into.
A delivery therefore passes a `WriteCondition` with its write: the `input_revision` the verdict saw, the operator-quiet window it relied on (`READINESS_DEBOUNCE_SECONDS`), and that no earlier delivery is still waiting for its submit.
A verdict that needed a screen reading of an empty composer to be safe also carries that reading's ring position (`screen_position`, from `evidence.composer_screen_position`), so a repaint between the verdict and the write refuses it as `composer_screen_moved`; a verdict that did not need the screen carries none, because tying a clean delivery to an unrelated repaint would fail it for nothing.
The core checks every part and writes with nothing able to run in between, or raises `WriteRefused` naming the part that moved and writes nothing.
A refusal sends the queue back to judge again with the input it now sees, at most `DELIVERY_JUDGEMENT_ATTEMPTS` (3) times; input that keeps racing the write ends as `delivery_not_safe` with the refusal reasons, never as a paste over what the operator typed.
The operator's quiet crosses as an age (`TerminalCore.last_input_age`) rather than as the monotonic stamp it is computed from, because a stamp means nothing in another process.
A confirmed send carries no condition: the human override already says "write anyway", and a condition would only re-impose the check they overrode.
The submit write that follows a paste carries none either, because it is part of the delivery already decided rather than a new one.

**Where the terminal gateway holds the core (item 27)**, the condition travels with the write and the gateway judges it, because that is where the keystrokes arrive; the queue's write is `operator_input.deliver_operator_input`, awaited (`write_when`).
The daemon's readiness reads a mirror (`terminal_core.remote.RemoteTerminal`) of the gateway's accounting, which can lag the gateway by one message - the lag the condition exists to make harmless rather than something readiness has to close.
Each keystroke still reaches the same daemon-side effects (approval cancellation, the composer estimate, interrupt intent), in order and exactly once, so evidence that was correct in process stays correct.
`pending_submit` is set and cleared by the daemon and sent to the gateway, which needs it only as a condition.
`terminal_observer_connected` reads `Session.attended`, which counts the browsers wherever they are attached.

Voice prompt submission is an explicit human send, but it may not override `NON_OVERRIDABLE_REASONS`.
The handler evaluates current readiness and maps stabilized approval/question states to the same protected reason codes before it claims the utterance id or writes bytes.
Approval answering is a separate guarded route and rechecks the current PTY screen immediately before its one Enter write.

Transcript classification records schema version, recognized and unknown counts, bounded
unknown signatures, and a degraded status after sustained drift.
Because `degraded` withholds the model and usage, the known-record vocabulary is load-bearing for every agent that reads `model_status`.
Claude Code added bookkeeping records beside the conversation one or two a release, from `atis-latch` on 2.1.272 (2026-09-15) to `call-started` on 2.1.349 (2026-12-16), and none was named until 2026-12-19 (`CLAUDE_BOOKKEEPING_RECORDS`: `api-request*`, `data-flow-*`, `atis-latch`, `session-owner`, `call-started`, `tools-used`, `cost-state`, `relocated`, `worktree-state`, `derived-from`, `continued-in`, and the `custom-title`/`agent-name` display names).
By December they were about 40% of a busy session's records and over a third of a short worker's opening, so sessions degraded early - a run that degraded before its first reply reported `model: null` and zero tokens for its whole life, 2 to 13 Claude runs a day through December - and the rest stopped updating their usage part-way.
A CLI release that adds record types shows up first as `parser_unknown_signatures` on a degraded session, and the fix is a vocabulary entry, not a parser change.
The counters ride a session-preserving restart, so an observer re-judges the stored unknown signatures under the current vocabulary when it attaches (`rejudge_parser_counts`); without that, a build that has learned a type would put an already-degraded session straight back into `degraded` on its first live record.
A run that ended before its measurements could be read is measured from its own transcript by the live readers' measurement half (`harvest_transcript_measurements`), under the same confidence rule: when the daemon adopts it with its pane still open, and through `tools/repair_run_measurements.py` for a run whose session has gone.
Claude discovery follows
the CLI's current project-directory encoding. Codex discovery honors `CODEX_HOME` and rejects
rollouts with `parent_thread_id`; history reconciliation applies the same root-only rule.
Codex `item_completed` records are known non-semantic envelopes: their matching `response_item` records carry the tool and message semantics, so the envelopes affect neither lifecycle nor measurement confidence.

## Regression suite

`tests/fixtures/detection/v1/` is the sanitized golden corpus. The virtual clock and replay
harness control transcript chunks/truncation, hooks, terminal state/input/focus, process
evidence, timers, restart, replacement, demotion, and exit. Golden tests compare normalized
event streams, parser coverage, delivery state/reason, and safe/unsafe oracle checkpoints.
They contain no native prompt bodies, credentials, or terminal captures. Since Phase 3.5
the same corpus also pins the user-visible status stream (`expected.states`), awaiting
sub-reasons, and the watchdog recovery paths, with an edge-case inventory that fails CI
when a fixture or its guard disappears; see `design/features/status-detection.md`.

Ordinary CI runs the deterministic suite and skips provider calls:

```powershell
uv run pytest tests/test_detection_replay.py
```

Authenticated canaries are deliberately opt-in because they consume quota and create normal
provider transcript history:

```powershell
$env:SWEMUX_RUN_LIVE_AGENT_TESTS = '1'
uv run pytest tests/test_live_agent_conformance.py -m "live_agent and not live_subagent"

$env:SWEMUX_RUN_LIVE_SUBAGENT_TESTS = '1'
uv run pytest tests/test_live_agent_conformance.py -m live_subagent
```

Canaries use a temporary read-only workspace and harmless fixed prompts. They assert current
CLI transcript discovery, schema coverage, root start/completion, and child activity without
checking model prose. They should run on CLI upgrades and periodically in a protected
authenticated lane, not on every pull request.

**A delivery the CLI never took blocks the next one, by name.** The composer estimate
(§ The composer) cannot see this and never could: `prompt_queue` writes a body, presses Enter, watches for a turn to open,
and sometimes sees none - the CLI kept the text and typed the carriage return into its composer
(`prompt-queue.md`, the 2026-09-04 incident). The delivery path records that on the session as a
`PendingSubmit`, and it is a hard block here under its own reason,
`unsubmitted_delivery_in_composer`.

Its own reason rather than the `terminal_input_after_completion` it used to surface as, because
that one says *the operator typed something* about bytes mux itself wrote - true in the letter,
since the input revision did move, and misleading in every way an operator could act on. Four
messages queued behind a jam nothing named, while the three deliveries that were sent anyway
pasted on top of the stuck body and the agent received them as one prompt.

It is a positive witnessed fact rather than an estimate, which is what earns it a place in this
contract at all, and it is deliberately **overridable**: the automatic controller never confirms
and so stops, while a human who has looked at the pane may still say the mark is wrong. It clears
only on evidence that the composer emptied - a turn opening, a non-queue operator write that
submits or discards it, or a current screen reading of an empty composer - and never on a timer,
because an unsubmitted paste does not become submitted by waiting.

## A turn end only the screen suggested

When nothing reports the end of a turn, the status watchdog may end it because the screen looks idle (`status-detection.md`, "A turn end read off the screen is a guess").
The screens that get misread are the ones of a CLI still working, so that end is not a boundary to write at: `root_completion_proven` is false and the verdict is `unknown` with reason `turn_end_unproven`.
Automatic delivery therefore waits, and a person who can see that the agent has finished can still send.
It clears on the next boundary the agent reports itself, or while the CLI's own published state says `idle`, which is a second and independent witness (Claude only).
Before this rule, 21 queued messages were typed into Codex turns that were still running.

## A CLI that is still starting

A pane this daemon started is blocked as `agent_still_starting` until its CLI can take a paste (`cli_startup.py`).
Text that reaches the terminal before then is damaged rather than held, measured 2026-12-18:

| CLI | Sent before it was ready |
|---|---|
| Codex 0.178.0 | The words arrive and every line break is lost: all 19 pastes sent before it turned paste mode on, or up to 0.9 s after. From 1.0 s on, all 9 arrived whole. |
| Antigravity | Nothing arrives. |

The signal is the CLI's own `ESC[?2004h`, which Claude, Codex, Antigravity, Pi, OMP and OpenCode all emit as they take the terminal over: three to six seconds after the spawn on an idle host, about twenty on a busy one.
Delivery waits for it and then `PASTE_MODE_SETTLE_SECONDS` (8) more.

Nothing else here sees this moment.
A reopened conversation is settled according to its saved transcript (`_adopt_catchup_settle`), so every other check was positive about 2.5 s in, before the process had drawn anything.

- **Only a pane this daemon started is asked.** A session adopted across a restart did its starting long ago, and the switch may have scrolled out of its kept output.
- **The wait is bounded** (`PASTE_MODE_DEADLINE_SECONDS`, 120), so a CLI that stops announcing itself delays its messages rather than holding them for good.
- **It starts again if paste mode goes off during startup**, which is a CLI handing over from a trust or onboarding dialog. Once startup is over the gate is done with and never returns.
- **A person can still send anyway**, like any block that is not protected.
- `cli_paste_mode_on` in the daemon log dates the switch for every pane.

The wait cannot be shown to prevent every loss: the message that led here also lost its first 35 characters, which no probe reproduced.
So what arrived is checked as well (`prompt-queue.md`, "Whether it arrived whole").

## The composer

`partial_input_absent` asks whether the composer holds anything a delivery would land on.
Two sources can answer, and they fail in opposite places (`src/swe_mux/composer_input.py`):

- **A screen reading** is what an attached pane's own xterm draws in the composer's rectangle
  (`frontend/src/composerText.ts`), sent as a `composer_reading` frame of `empty`,
  `placeholder`, `draft` or `unreadable` plus a character count - never the text.
  It exists only while some pane has the session, and it is the truth about what was drawn.
- **The estimate** counts what every operator path wrote and publishes `unsent_input` for the
  session row.
  It exists for every session, and it is wrong wherever a key's effect is the CLI's business:
  a word delete, a history recall, a slash menu that consumed the keys.

The rule that combines them, and the reason for each half:

- **A current screen reading decides.**
  `empty` makes `partial_input_absent` true whatever the input revision says, which is what
  lets a session whose operator typed and then deleted take a queued message again - the
  revision moved and never moves back, but the screen the paste lands on shows nothing.
  `draft` blocks as `composer_holds_draft`, even with the revision untouched.
  `placeholder` is a screen showing only the harness's empty-composer hint *without* the dim
  attribute that normally marks it, caret parked in front - what Claude Code v2.1.302 draws
  after every full repaint - and it counts as empty only beside an estimate of zero, because the
  hint was identified by its wording and an operator can type those words.
- **Without one, the estimate can only ever add a block.**
  The composer counts as untouched only when the revision is unchanged since completion *and*
  the estimate is empty; an estimate of zero proves nothing alone, because text it never
  counted is exactly where it is wrong.
  The estimate half closes a hole the revision alone left open: text typed while a turn runs is
  counted into the completion boundary, so it read as untouched and a delivery was pasted onto
  the end of the operator's draft.
  A pending estimate blocks as `composer_holds_draft`; a moved revision with an empty estimate
  blocks as `terminal_input_after_completion`, which now means "typed since the turn ended, and
  no pane has read the composer since".
- **A stuck delivery names itself.**
  With `pending_submit` standing, the composer's contents are that delivery, so neither
  composer reason is added beside `unsubmitted_delivery_in_composer`.
- **A first prompt may follow typing that was cleared.**
  `_adopt_first_prompt_ready` still refuses a session with any input, unless a current reading
  shows the composer empty; the completion boundary is then the revision at that moment.

**Current is the terminal core's judgement, not the browser's** (`TerminalCore.composer_screen`).
A reading counts only while three things hold together:

- it was taken in the stream the core's ring counts, at exactly the position the ring ends at,
  so nothing has been drawn since the screen it describes;
- that position is after the last write that could have put text in the composer
  (`write_may_add_text`), so a keystroke on its way through the CLI is never hidden behind a
  screen drawn before it - Claude Code takes seconds to draw a large paste, and a timer would
  have read that silence as empty;
- it was read at the PTY's own size, since a pane laid out at another width wraps the
  composer where the CLI did not.

Only keys that remove or move are exempt from the second rule: erase, word and line kills,
cursor movement, focus and mouse reports.
Measured 2026-10-18 against Claude Code v2.1.302, an extra backspace on an empty composer draws
nothing at all, so a rule that wanted fresh output after every keystroke would never clear the
"typed it, held backspace a little long" case the operator reported.
Everything else - Tab, `↑`, Ctrl+Y, a submit, any text - retires the reading at the write.

Where the terminal gateway holds the core, the gateway judges currency and sends the reading in
its `state` only while it holds; the daemon's mirror can lag one message, and also drops a
reading its own ring has drawn past.
A verdict that needed the screen carries the reading's position in its `WriteCondition`
(`screen_position`), so the gateway refuses the write if anything was drawn in between
(§ One writer).

The residual exposure is bounded and stated: a CLI that receives a keystroke and draws
something unrelated before echoing it, inside the pane's 120 ms read settle, with the delivery
then also landing inside the two-second operator-quiet window.

## Watching readiness, without being able to change it

The classifier pushes nothing, so every surface that displayed a verdict read one at fetch
time and kept it until some *other* fact happened to trigger a refresh.
That left three staleness regimes on one line of UI.
Lifecycle reasons (`root_agent_working`, `awaiting_*`, `session_ended`) ride `state_changed`,
which the browser already treats as a reason to re-read the fleet, so those were live.
Composer and screen reasons (`terminal_input_after_completion`, `composer_holds_draft`,
`operator_recently_typed`, `unsubmitted_delivery_in_composer`,
`screen_not_at_agent_prompt`) turn on `terminal_input`, `terminal_mode_changed` and a pane's
composer reading, none of which drives fleet refresh because they arrive at keystroke or
repaint rate - so those were stale for up to the browser's sixty-second safety poll.
And the clock-driven transitions have no event at all and never will: `operator_quiet`
becoming true is the *absence* of typing, and `readiness_debounce_pending` and
`lifecycle_evidence_stale` are thresholds crossing.
That third class is why `readiness_watch.py` is a loop rather than another event subscriber.

Four properties make a one-second loop affordable and safe, and each is load-bearing:

- **Edge-triggered.** A tick emits only when a session's `(state, reasons)` tuple differs
  from the last tick's, and a first sighting establishes the baseline silently because the
  client's REST load already carries that verdict.
- **Transient.** The frames are `MuxEvent.transient` (`emit_transient`): fanned out to live
  subscribers, never written to `events`. That table is swept to the newest 100k rows, so a
  per-second event type would not merely cost writes - it would evict the git-provenance,
  scan-timeline and incident-forensics history the window exists to hold. The trade is that
  a transient event carries no sequence number and cannot be resumed after a gap, which is
  acceptable only because a reconnecting client re-reads readiness from REST anyway.
- **Gated on a listener.** The only consumer is a browser, counted by the `/events`
  subscriber label, so a headless daemon skips the whole pass including the screen
  classification that is its real cost.
- **Scoped.** Sessions with an attached terminal (somebody is looking) or a pending queue
  item (somebody is waiting on this exact verdict). Classification measured 2.1 ms on a
  full 32 KiB tail (1.2 ms since the needle prefilter, `status-detection.md`, and 3.7 ms
  mean under the 36-session harness), so following a fleet nobody is reading would spend real event-loop time
  on announcements with no recipient. Within that scope a still-repainting screen is
  re-classified at most every `DISPLAY_SCREEN_MAX_AGE_SECONDS`, below.

**The watcher evaluates with `adopt=False`, and that is a correctness requirement rather
than an optimization.** `evaluate` mutates: `_adopt_catchup_settle` and
`_adopt_first_prompt_ready` fill lifecycle gaps, and the second snapshots the *live* screen
as `screen_at_completion` - the baseline every later `screen_at_agent_prompt` check for that
run compares against. An observer running once a second would therefore make those adoptions
fire at the earliest legal instant rather than at the operator's first GET or send, and a
Claude session watched before it wrote `?1049h` would be remembered as having completed on
the normal screen and blocked for the rest of its run. An observer must not be able to change
the verdict it observes.

It also passes `record_metrics=False`. Those counters are the shadow distribution behind the
Phase 5 promotion argument (`GET /api/automation/injection-safety`); they describe delivery
attempts, and a watch is not one. A loop evaluating every followed session every second would
swamp the proving period within minutes - the same class of mistake `routes/terminal.py`
already carries a warning about.

The scan the loop pays for is not additional. `_pty_state` now *writes* the shared snapshot
cache from every caller and only *reads* it when the caller allows a bounded age, so
`GET /api/sessions` reuses the watcher's classification instead of rescanning every terminal
itself. Only reading is gated, which is the half that carries the safety argument:
authorization never trusts a verdict it did not measure itself.

Beneath that age-bounded cache sits an exact one, and the two carry different arguments.
Every classifier - this tracker, the state watchdog, the observation helpers - reads through
`session.SCREEN_VERDICTS`, keyed on a 128-bit digest of the raw tail bytes plus the backend,
the normalized CLI status, the OSC title and progress, and the classifier itself.
A hit there is by construction what a fresh scan of the current bytes returns, so authorization
may take it: it is the same measurement, not an older one.
The age bound is the only thing that lets a caller see a verdict measured on *different* bytes,
and the display callers (the watcher, `GET /api/sessions`, the queue summary) pass
`DISPLAY_SCREEN_MAX_AGE_SECONDS` (2 s) while `screen_state` passes zero.
The watcher used to pass zero too, "because this loop is the liveness"; but the liveness it
exists for is the clock-driven transitions, which read no screen, and re-classifying every
repainting screen each second made it the daemon's largest GIL consumer at 34% of samples
(`development/archive/DAEMON_LOAD_ISOLATION.md` items 4 and 7).
A screen-driven reason can therefore reach the UI up to two seconds late; a quiet screen is
always current.

## Diagnostics

`GET /api/automation/injection-safety` returns the v2 research contract, per-session checks,
bounded evidence, parser coverage, and aggregate shadow counts/reasons/unknown duration.
`GET /api/sessions` includes a compact `delivery_readiness` summary for the session surface,
and `GET /api/queue/messages` carries the same summary for its target.
Both are built by `delivery_summary` in `prompt_queue.py` - one builder, because three
hand-rolled projections of one verdict is how the Queue tab and the send-to-agent dialog come
to disagree about one session. It carries `state`, `reason`, every `reasons` entry, the
`protected` subset that no confirmation can override, `interject_state`, and `observed_at`;
`authorized` is pinned false there as it is at the source.
The Automation Diagnostics view exposes the complete evidence and always states that
actuation is unauthorized.

## Key files

- `src/swe_mux/observation.py`
- `src/swe_mux/delivery_readiness.py` (also `delivery_condition`, the write condition a verdict carries)
- `src/swe_mux/session_end.py` (the second consumer: whether a stop may type exit keys), `tests/test_session_end.py`
- `src/swe_mux/readiness_watch.py` (the edge-triggered announcer; read-only against the tracker)
- `src/swe_mux/prompt_queue.py` (`delivery_summary`, `protected_reasons` — the display projection)
- `frontend/src/deliveryReadiness.ts` (the reason vocabulary, worded once)
- `tests/test_readiness_watch.py`, `tests/test_events_ws.py` (transient fanout)
- `frontend/test/deliveryReadiness.test.ts`, `frontend/test/renderer/queue-readiness.spec.ts`
- `src/swe_mux/composer_input.py` (the estimate, screen readings and `write_may_add_text`)
- `src/swe_mux/terminal_core/core.py` (`composer_screen`, `note_composer_reading`, `WriteCondition.screen_position`)
- `frontend/src/composerText.ts` (`readComposerState`), `frontend/src/terminalCellSnapshot.ts`
- `tests/test_composer_screen_reading.py`, `frontend/test/composerCaptures.test.ts` (real CLI captures)
- `src/swe_mux/screen_mode.py`
- `src/swe_mux/event_bus.py`
- `tests/test_delivery_readiness_evidence.py`, `tests/test_screen_mode.py`
- `tests/support/detection_replay.py`
- `tests/fixtures/detection/v1/`
- `tests/test_detection_replay.py`
- `tests/test_live_agent_conformance.py`
