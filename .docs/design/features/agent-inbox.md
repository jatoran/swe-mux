# Agent inbox and group coordination

## What it is

The agent inbox holds peer messages and solicited results for a conversation.
The Queue pane separates My prompts and Agent inbox.
Both use the same durable message IDs, run bindings, revisions, audit records and cancellation controls.
A draft, scheduled item or blocked item in one view cannot hold up an eligible result in the other.
The human prompt queue retains strict ordering.

## Delivery

- One delivery claims a set of armed rows atomically and records an audit row per message.
  Competing tool hooks, manual sends and the idle controller contend for the same rows.
  The claim checks the selected run, state, revision, schedule, expiry and last change.
- A currently working Claude or Codex agent can receive context on a root tool hook even during human typing.
  The helper advertises support per request.
  Old reporters, telemetry retries, subagents, foreign conversations and remote boundaries cannot take messages.
  Permission decisions remain separate.
- A real prompt submission can take pending context without rewriting the submitted text.
  Mid-turn delivery of a peer message requires its delivery mode and receiver authorization.
  An explicitly requested deterministic result is independently authorized by its request.
- A normal attachment starts no turn and consumes no wake credit.
  An urgent message or a solicited answer can request a Stop continuation if the composer is empty and the harness is not already continuing a Stop.
  It consumes one wake credit.
  Interrupt remains a separate control.
- The automatic idle path waits for the existing stable readiness window and sends one bounded batch through the guarded prompt writer.
  Approval, question, active input and unproven readiness keep the inbox pending.
  Clearing the input permits the normal stability check to begin.
  The idle path can run without a hook.
- One selection takes up to 32 items and aims for 24,000 characters, allowing a single larger row.
  An FYI can join a running conversation or a new prompt and never triggers an idle wake.
  Global pause, quiet hours, run grants, sender limits and expiry continue to apply.
- Codex hook context has developer authority.
  A receipt lets the agent retrieve peer text in one ordinary tool result via `read_inbox`.
  Generated group counts can travel inline with the receipt without carrying peer-authored text.
  Claude receives bounded context with explicit provenance, using the same receipt mechanism for oversized batches.
  The receipt resolves only in the addressed conversation.
- The helper flushes its JSON output before acknowledging the receipt.
  A positive acknowledgement documents output to the harness.
  Claude transcript attachments with the receipt and successful `read_inbox` lookups also record arrival evidence.
  Model comprehension cannot be inferred from it.
  A missing acknowledgement after 30 seconds or an interrupted claim at daemon restart is marked failed for review.
  Never resend an ambiguous delivery automatically.

## Group watches

`watch_sessions(targets, until?, timeout_minutes?, project?)` accepts 1 to 32 distinct existing workers and consumes one watch slot.
The default threshold is all workers.
Use `any` for the first outcome or an integer for a quorum.
An exact repeated selection returns the existing watch.
Overlapping watches for the same caller are refused.

### Grouping workers during spawn

Repeat `"watch_group":{"name":"checks","size":10}` on each of ten `request_spawn` calls.
A batch belongs to the requesting session and conversation run.
Choose a fresh name of 1 to 64 ASCII letters, digits, dots, hyphens or underscores.
The size is an integer from 1 to 32.
The batch implies watching and conflicts with explicit `watch:false`.
The independent `group` field controls sidebar placement.

- The first join establishes the watch slot, expected final count and deadline.
  Later joins cannot extend the deadline.
  Each response gives the watch ID, deadline and remaining slots without repeating the roster.
  Retrying a member does not add it twice.
- A finished worker counts immediately, even while other workers are starting.
  The digest waits for the declared count or timeout and distinguishes unfilled slots from outstanding workers.
  An approval draft joins only on approval while the original requesting run is live.
- A full group, conflicting size, closed group or overlapping watch leaves the successful spawn intact and reports a watch error.
  The daemon retains the last 256 closed batch names with their requesting session and run to reject late joins and retries.
  Names and watches are process-local.

### Reports and outcomes

Workers call `report_result(status)` with `completed`, `failed` or `blocked`.
Only active watches on the reporting run can receive the fixed status.
There is no free-text payload, arbitrary recipient or implied verification of success.
A worker can follow a blocked report with a terminal report.
The daemon evaluates reports on its watch sweep.
Inferred idle still requires a working edge, the full settle hold and no running background work.

A group emits a final digest at threshold or timeout.
A blocked, awaiting, failed, crashed or replaced worker can trigger an earlier warning, at most once per worker.
Warnings discovered together share one digest.
Blocked and awaiting workers stay outstanding.
A replacement of the watcher drops its subscriptions.
Open watches survive a daemon restart (`session_watches.json`, `design/data-model.md`) and pending deliveries are durable.

## Project channels

Use `agent_channel(action, channel, mode?, body?, mentions?, reply_to?)`.
Members explicitly join by name within their own Project.
The modes are `mentions` (default), `all` (also send quiet activity) and `quiet` (read on demand).
A join starts at the current end of the log.
A new run must join again.
Each channel and each run have a 32-member or 32-subscription limit respectively.

A post appends once to the channel log.
Mention members by session ID and use the numeric post ID to link replies.
Notifications pass through the ordinary peer authorization and budget checks.
The result lists each notification outcome separately.
A failed notification leaves the post available for explicit reading.
A read returns up to 20 new posts and advances the caller's own cursor.
The channel log has its own retention and read position independent of notification delivery.
Leaving ends the subscription, while already staged messages retain their own lifecycle.

## Key files

- `src/swe_mux/agent_inbox.py` selects batches and tracks hook acknowledgements.
- `src/swe_mux/hook_client.py` and `src/swe_mux/routes/agent_ingress.py` carry live hook responses.
- `src/swe_mux/prompt_queue.py` owns durable state, claims, recovery and terminal delivery.
- `src/swe_mux/auto_delivery.py` enforces policy and chooses idle batches.
- `src/swe_mux/session_watch.py` owns single and group watches.
- `src/swe_mux/agent_channels.py` owns channel operations.
- `frontend/src/QueuePane.tsx` provides the two views.
- `tests/test_agent_inbox.py` exercises the helper, inbox, watches and channel tools.
