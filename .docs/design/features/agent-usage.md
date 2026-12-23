# Agent usage

## What it is

The answer to "how much have I used X": sessions, model calls, tokens and working time, per model, harness, Project, day or session.
Every figure is measured from the conversation's own transcript.
It covers the conversations swe-mux's history knows: the ones it ran, and on request the ones it has found that ran elsewhere.

Agents reach it through the `usage_report` tool (`mux-mcp.md`), and `GET /api/usage/report` gives the same answer (`../interfaces.md`).

It is not the ccusage collector.
`usage.md` describes that one: an optional external tool, every transcript on the computer, a cost estimate, and no knowledge of swe-mux sessions.

## Why transcripts and not what was already stored

Three stores already held token figures, and on 2026-12-22 each gave a wrong answer to the question.

| Store | What was wrong with it for this |
| --- | --- |
| `history` token columns, Claude | A run swe-mux ran stated its last request instead of its total: 183 million input tokens where the transcripts said 35.8 billion. An imported conversation counted a reply once per content block: 5.5 billion where the transcripts said 1.6 billion |
| `history.model` | One model per run, so a run that changed model credited all of it to the last one |
| Canonical telemetry ledger | Provider exports, which are lost while no daemon receives them and were filed under the wrong Codex run in some cases: 12% of Codex input missing. Turns are recorded by more than one source: 1,503 Claude hours where the transcripts said 838 |

The transcript is the one record that is complete, written by the harness itself, and still there after a daemon restart.

## Definitions

Every harness is converted to the same meaning before anything is stored.

| Figure | Meaning |
| --- | --- |
| `input_tokens` | The whole prompt of every call, cached part included |
| `cached_input_tokens` | The part of it the provider served from its cache |
| `new_input_tokens` | The rest of it, cache writes included |
| `output_tokens` | What the model wrote, reasoning included |
| `reasoning_tokens` | The reasoning part of the output, where the harness states it |
| `total_tokens` | Input plus output |
| `model_calls` | Replies, each counted once however many records state it |
| `agent_hours` | Working time summed over sessions, so parallel sessions exceed the clock |
| `sessions` | Conversations. One resumed in another pane is still one |

The conversion exists because the providers disagree.
OpenAI's `input_tokens` includes the cached part, Anthropic's excludes both cache reads and cache writes, and OMP, Pi, OpenCode and Antigravity report the cached part beside the input.
Comparing the raw figures made one provider look a thousand times larger than the other.

### Working time

- A turn lasts what the harness says it lasted: Claude Code's `turn_duration`, Codex's `duration_ms`.
  That figure includes a long tool run and a wait for an approval, because the harness counts both.
- Until a turn closes, and for one that never does, time accrues from record to record.
  A silence longer than ten minutes (`IDLE_GAP_SECONDS`) counts as nobody working.
- Time belongs to the model that was replying, and to the hour it passed in.
- OpenCode states when each message was created and completed, and the time is their sum.

### Subagents

A subagent's usage counts under the session that started it, and every line that has any states it again as `of_which_subagents`.
Claude Code writes them to files beside the transcript, or inline in older versions.
Codex writes one file per subagent and per approval review; each names its root conversation, and a chain of them resolves to the first.
A Codex subagent that history also imported as a conversation of its own is not counted a second time (`usage_conversations.state = 'child'`).
A Codex subagent's file opens with copies of its parent's turns; a turn whose stated start is more than a minute older than its record is one of those, and is not the subagent's time.

## How it stays current

`UsageIndexer` runs one loop.

1. Every minute it reads what running conversations have appended.
2. Then it works on the backlog for up to 45 seconds: conversations never read, ended since they were last read, or read by an older `READER_VERSION`, newest first.
3. When a conversation that is no longer running has been read to its end, its `history` rows get the measured totals.

Reading happens in the worker process (`worker-process.md`), at most 24 MiB per request, and the backlog rests for as long as each read took.
The backlog waits while the computer is busy (CPU at 85% or memory at 90%), for at most an hour, the rule a scheduled ccusage refresh follows (`usage.md`); running conversations are read regardless.
While a configured worker is restarting nothing is read, because reading in the daemon would put the work back on the interpreter that serves terminals.
With `worker_process_enabled` off, the daemon reads on a thread.

A file is read once.
Each file keeps a cursor: the byte offset, a digest of the file's first kilobyte, and the open state of the reader (the turn in progress, the last messages seen, the last Codex running total).
The next read continues from there, so a conversation of hundreds of megabytes costs its new bytes.
A file whose head changed, or that is shorter than its cursor, is a different file and is read again from the start, replacing what it had contributed.
Rows, cursors and state are committed in one transaction, so a crash can neither count bytes twice nor skip them.

Raising `READER_VERSION` measures everything again.
Do that when a change to the reader would give a different figure for the same bytes.

## Reading a report honestly

- **`coverage` says whether the figure is finished.**
  `complete: false` means sessions in the window have not been read yet and the totals are too low; `still_being_read` counts them.
  It is not narrowed by model, because a conversation nobody has read cannot say which models it used.
- **`without_a_transcript` is not usage that was lost.**
  It is mostly sessions that never ran a turn; it also counts conversations whose transcript the CLI deleted before it was first read.
- **`not_included` counts what matched but ran outside swe-mux.**
  `include_external` adds it.
- **A window is cut by the hour.**
  The hour `since` falls in counts whole.
- Lines can add up to more sessions than the total, because a session that used two models is on both lines.
- A query for a model nobody used lists `known_models`.

A model is matched by word, as often as each word was asked for: "astra 6-3" is `gpt-6.3-astra`, and "opus 5-5" is not `claude-opus-5-6`.

The tool covers every Project unless one is named.
That is the opposite of the other tools on that surface: "how much have I used" is about the person, and an answer for one Project would look complete while being wrong.

## The token columns of `history`

`history.tokens_in`, `tokens_out`, `tokens_cache_read` and `tokens_cache_write` state what the conversation itself has spent, without its subagents.
For Claude and Codex, `tokens_in` is the whole prompt and the cache columns are subsets of it.
For OMP, Pi, OpenCode and Antigravity, `tokens_in` excludes the cached part, as those CLIs report it.
Use the report rather than these columns to compare harnesses.

A live Claude session counts by message id (`ClaudeRunTotals`), and rebuilds its total on every replay of the transcript.
Its context percentage comes from the newest request alone, never from the total.

## Limits

- Usage of a conversation removed from history is removed within an hour.
- Nothing here is money. Cost estimates belong to `usage.md` and `automation.md`.
- A Codex subagent whose root conversation is not in history is not counted.

## Diagnostics

- `/api/diagnostics/background` → `usage_index`: `running`, `passes`, `last_pass_at`, `backlog`, `waiting_for_quiet_host`, `conversations_read`, `bytes_read`, `remote_calls`, `local_calls`, `failures`, `last_failure`, `history_rows_corrected`.
- `daemon.log`: `usage index pass` for each pass that read something, `usage report` for each answer, and `usage index could not read conversation` with the conversation's id for each failure.
- `usage_conversations.reason` holds why a conversation could not be read.

## Key files

- Reading one transcript: `src/swe_mux/usage_reader.py`
- Tables, query and report: `src/swe_mux/usage_index.py`
- File discovery, the worker's service and the loop: `src/swe_mux/usage_indexer.py`
- OpenCode's store: `src/swe_mux/opencode_store.py` (`usage_messages`)
- Live totals and repair of ended rows: `src/swe_mux/observation.py`, `src/swe_mux/reconcile.py`, `src/swe_mux/history.py` (`apply_measured_usage`)
- Agent tool and route: `src/swe_mux/mcp.py` (`usage_report`), `src/swe_mux/routes/usage.py`
- Tests: `tests/test_usage_index.py`, `tests/test_run_measurements.py`
