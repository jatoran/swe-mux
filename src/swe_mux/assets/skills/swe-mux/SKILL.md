---
name: swe-mux
description: "Observe and coordinate with the swe-mux agent fleet this session runs inside: sibling sessions, live status, transcripts, history search, Project notes, bounded messages, settle waits, scheduled runs, and branching or resuming a conversation. Use only when the user names swe-mux or mux, asks about sibling sessions, the fleet, or another agent's work, asks to branch this session or reopen a past one, or asks for agent work to run later or on a schedule. Do not use merely because a task could benefit from delegation or a background terminal. Requires MUX_SESSION_ID."
metadata:
  managed-by: swe-mux
---

# swe-mux

swe-mux runs coding agents in real terminals and gives every session a bounded view of its
fleet: sibling sessions and their live status, transcripts, indexed history search, Project
notes, message queues a human can supervise, and bounded acts - messaging a sibling, waiting
for one to settle, requesting a spawn or a land, branching or resuming a conversation, and
scheduling a run for later (a new session, or this conversation picked up again) under the
target Project's own rules.

Before acting on anything here, verify this agent is inside a swe-mux pane:

```bash
test -n "${MUX_SESSION_ID:-}"
```

If that check fails, say you are not running inside swe-mux and stop. Do not inspect or
drive swe-mux sessions from outside one.

## Which surface this session holds

The same capabilities travel on two transports, and `MUX_SURFACES` in this environment says
which this session has: `mcp,cli`, `mcp`, `cli`, or empty for neither (an operator switched
fleet access off for this harness - respect that and stop). An unset variable means an
older daemon; treat it as `mcp,cli`.

- **Prefer the `mux` MCP tools when they are in your tool list.** They carry this session's
  identity implicitly, need no shell quoting, and their descriptions are the current
  contract - trust them over anything remembered or written here.
- **Otherwise, with `cli` in `MUX_SURFACES`, use the CLI's agent mode.** `swemux agent
  tools` lists exactly the tools this session may call - the same tools, same authority
  checks, same budgets as MCP - and `swemux agent call <tool> key=value ...` calls one
  (`key:=value` for JSON-typed values, `--input` for a whole JSON object). A typed refusal
  prints the tool's own JSON and exits 1. Run `swemux --help` for the command surface, and
  read session ids, Project names, and message ids out of returned JSON rather than
  predicting them; treat an empty result as "nothing relevant exists in that scope", not as
  an error.

Two states that mislead: `idle` alone does not mean a session finished (a session awaiting
input and one idle behind background work render identically), and a message you stage is
delivered later under the receiving session's own rules, not when your call returns. To be
told when a sibling stops working, arm a watch; to block briefly on it, use the await tool -
its timeout is a normal, re-callable result, not an error.

## Continuing a conversation

Three different things, and picking the wrong one is the usual mistake:

- **Branch** (`request_spawn` with `branch_from`): a new session with a *copy* of a
  conversation, yours (`self`) or another's. The original is untouched and keeps running.
  Say what the branch should do differently: it remembers everything the original was doing,
  and works in the same directory.
- **Resume** (`request_resume`): the *same* past conversation, reopened now and sent your
  prompt. Find it with `search_history`.
- **Pick up later** (`request_schedule` with action `resume`): the same conversation, at a
  time. This is how to reopen your own, since you cannot resume a conversation you are in.

## Keeping your workers together

Once you have started two sessions that are still running, they are listed under your name in
the human's sidebar, where one press folds them away. You do not need to ask for that. Name a
group only when the work has a better heading than your own name, or splits into parts worth
telling apart: pass `group` when you spawn, or move yourself or a session you started with
`set_session_group`. A session the human placed stays where they put it.

## Operator commands are not yours

Every other `swemux` command acts as the human operator - sending raw input, killing or
spawning sessions, reloading or updating the daemon - and bypasses the queues, approvals,
and provenance that make agent-to-agent actions reviewable. The daemon refuses the
session-acting ones from an agent pane and names the agent surface instead. Do not run them
unless the human operator explicitly asked for exactly that.

The same holds for the daemon's HTTP API (`http://127.0.0.1:<port>/api/...`): it is the
operator's interface, so anything written through it is recorded as the operator's act and
skips every agent bound. When a capability exists as a fleet tool - scheduling included -
use the tool; when it does not, say so rather than reaching for the HTTP API.
