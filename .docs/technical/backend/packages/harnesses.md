# Backend: harnesses, adapters, and provider inventory

Index: `../packages.md`.
Design: `../../../design/features/backends.md`, `../../../design/features/provider-accounts.md`, `../../../design/features/agent-environment.md`, `../../../design/features/usage.md`.

Each entry lists what the module owns, then **Not:** what it deliberately does not.

## `harness.py`

Declared harness identity, capability axes, derived display level, delivery etiquette, tool catalogs, hook event sets, per-machine installation detection (`detect_installation`/`detect_installations`, via `shim_paths.which_real_cli` plus the data-home signal), and the three-state launcher filter (`enabled_backends`).

`probe_cli_version` is the registry's *presentation* of the shared probe in `cli_version.py`: the version token, so `version_is_untested` can compare it against a tested bound, with the CLI's own first line as the fallback when nothing in the banner parses as a version, and the exit status deliberately not consulted.

**Not:** adapter process behavior, provider parsing, state arbitration, running the `--version` subprocess or caching it (`cli_version.py`), or enablement policy storage (`config.py` owns `harness_enabled`).

`tests/test_harness_adapter_matrix.py` fails when a harness is added to the registry with no adapter or spawn coverage.

## `model_catalog.py`

Asking a harness's own CLI which models it has, through the command that harness declares (`ModelSelection.catalog`), with a per-harness parser, a 15-minute cache, and `bounded_subprocess` around the run.
Also the substring narrowing and the "did you mean" suggestions a refused model gets.

The rule that governs the whole module: **it informs, it never refuses.**
A model absent from a listing still spawns, because every such listing lags the vendor that fills it - the failure `claude_models.py` had to grow a family fallback to escape.
The parser is declared per format rather than sniffed, because a parser that guesses at an unrecognized layout returns *fewer* models, and a short list is indistinguishable from a small account; an unparseable listing therefore returns nothing **paired with the command that produced it**, which is a diagnosis rather than a shrug.

**Not:** deciding whether a model may be launched (`harness.ModelSelection`), deciding whether one actually ran (`harness.model_agreement`), or holding a list of released models anywhere.

## `adapters/`, `agent_launcher.py`, `hook_client.py`, `assets/omp_mux_hook.ts`

Provider command, resume, and transcript normalization; additive Claude and Codex lifecycle-hook launch wiring; adapter-owned worktree trust preflight and primary-root access argv; the packaged OMP in-process lifecycle extension; authenticated hook delivery and spooling; and relaying a daemon-composed permission decision to the CLI's stdout.
`BackendAdapter.fork_spec` is the explicit CLI-fork boundary: Codex builds `codex fork <parent-id>` through the same launcher, configuration, and hook wiring as resume.
`SessionManager.spawn(fork_native_id=...)` gives that process its own placeholder identity and run; `resume_native_id` and inherited runs are incompatible with a fork.
That extension also publishes the running process's live MCP tool inventory to `MUX_RUNTIME_URL`, on its own route rather than through hook ingress, because it is not a lifecycle event.

`hook_client.py` also carries the Claude status-line tee (`Status`): it runs the user's own status-line command, named in the identity file, under the shell Claude would use, writes that command's stdout back unchanged, and only then posts the CLI's snapshot in one short-budget attempt with no retry and no spool.
The user's command is resolved once at spawn by `claude_status_line.py` (Claude's scope precedence, one implementation) and written into the identity file by the adapter; the shim itself keeps importing nothing from the package beyond two standard-library-only modules, below.

Every hook body leaves the shim measured and bounded (`hook_bounds.py`, with `tool_evidence.py`): a tool result's size and digest are computed in the shim and only its first 2,048 characters travel.
An oversized reported tool input is cut after its target and content hash are computed over the whole of it, and other long text is cut only if the body still exceeds 192 KiB, under the daemon's 256 KiB cap.
The daemon prefers those measurements to anything it could compute from what arrived, so nothing it records changes, and a tool's output is never serialized or hashed on its event loop.
An approval request's input is never cut, because a rule matched against the head of a command could approve what its tail does.
A 4xx is final: the shim neither resends nor spools a body the daemon refused, where the 2026-10-16 fleet resent each of 1,688 refusals twice more.
`harness_status.py` is where every such report - the snapshot, the `permission_mode` on every hook, the Codex rollout's effort, tier and rate limits - is parsed into `SessionRecord.harness_status` (`design/features/harness-status.md`).

`agent_launcher.py` additionally owns the console the CLI is about to run in, because it is the one process in that chain that is neither the shell nor the agent.
It holds `CTRL_C_EVENT`/`CTRL_BREAK_EVENT` so it can never be the link that stops waiting first, passes `CTRL_CLOSE_EVENT` and the logoff/shutdown events through (real terminations with a deadline), spawns through `Popen` rather than `subprocess.call` so the CLI's pid can be published while it runs, and adds the colour-forcing pair a shell's environment deliberately lacks.
It reports its own lifecycle to `MUX_SHIM_URL` at three moments (`started`, `child_started`, `exited`) from the normal return, an `atexit`, and the console handler, because the interesting exits are the ones that never run a `finally`.

**Not:** public HTTP shapes, mandatory success of best-effort provider trust preparation, composing the decision shape itself (the shim must stay a relay; what it imports from the package is limited to the standard-library-only `hook_bounds` and `tool_evidence`), retrying a decision POST, retrying a 4xx, or retrying a status snapshot (the next message supersedes it).
Not deciding what its reports mean either - `console_contention.py` holds those rules - and never an argument *value* in a report, since an agent command line can carry a prompt.

## `adapters/agy.py`, `agy_hooks.py`, `agy_records.py`, `terminal_status.py`

The Antigravity CLI, split by who imports each half.

- `adapters/agy.py`: the per-session added workspace (`<data_dir>/agy-sessions/<mux id>/workspace/.agents/`), holding `hooks.json`, `mcp_config.json` with a literal bearer token, and the session skill.
  It also owns the hook identity file beside it, spawn and resume argv, the transcript location, and context windows by model prefix.
  Discovery reads agy's own `conversation_summaries.db`, and the directory is retired to `.trash` when the pane ends.
  `materialize_session_workspace` is shared with `agent_launcher._agy`, so an `agy` typed into a shell pane is observed exactly as a launched one is.
- `agy_hooks.py`: the translation of an agy hook payload into the ingress vocabulary.
  Standard library only, because the hook command imports it in a fresh interpreter on every event; `hook_client` prints `{}` before it does anything else, because agy parses every hook's stdout as JSON.
- `agy_records.py`: the transcript record shapes, read once for the observer, the Transcript view, the telemetry reducer, reconcile, and provenance backfill - positional call pairing, record identity (`record_key`, because step indexes have gaps and are reused after a rewind), the final-response rule, and rewind supersession.
- `terminal_status.py`: OSC 7501 parsing and the translation of a live transition into the hook events it stands for (`design/features/status-detection.md`).
  Applied by `session.apply_terminal_status` from the live output loop and by the detection replay harness, never from a reseed.

**Not:** installing a `PreToolUse` hook (agy denies the call on the `{}` every hook prints), deciding an approval (`hook_approval_decisions` is false), or writing anything into the checkout or `~/.gemini`, except the transcript of a fork (`agy_fork.py`).

## `fork_rpc.py`, `acp_fork.py`, `agy_fork.py` and `codex_fork.py`

Branching a CLI that has to make the copy itself.

- `fork_rpc.py`: the connection all of them use - one server process spoken to in newline-delimited JSON-RPC, under one deadline, and ended with everything it started.
- `acp_fork.py`: the Agent Client Protocol exchange, `initialize` then `session/fork`.
  It knows the protocol and no CLI, and refuses an answer naming the source's own id.
- `agy_fork.py`: agy's side of it - the minimum version, the step that names a turn, the read-back that proves where the copy was cut, and the inherited transcript agy does not write.
- `codex_fork.py`: Codex's app server, `thread/fork` - the minimum version, the turn a byte offset falls in, and the read-back that proves the copy's parent and last turn.

All are synchronous and run on a worker thread (`conversation_fork.py`), so a wait is bounded inside them rather than by cancelling them.

**Not:** prompting a model, driving a pane over either protocol, or deleting a copy it refused, which is a complete conversation in the CLI's own store.

## `shim_paths.py`

The one resolver for "what would this host actually launch under that name", and - since 2026-08-28 - the one place that can say why nothing would.

- `is_mux_shim` (content marker, per-host extension gate), `path_without_shim_dirs`, and the two memoizations that keep a PATH scan off the hot enablement path.
- `resolve_executable(command) -> ExecutableResolution`: the launchable path, or one of three *distinct* refusals - `not_found`, `mux_shim`, `windows_interop` - each with the path it refused and a `describe()` sentence naming what was searched, what was found, and what to do.
- `which_real` is that same call with the reason dropped, so there is exactly one resolver and no second implementation to disagree with it.
- `which_real_cli` is `which_real` for an agent CLI's configured name, retried without a stale `.exe`. Anything asking whether a CLI is installed, which version it is, or how to start it goes through it: `launchers.resolve_command`, `harness.detect_installation`, `cli_version.probe`, and `model_catalog`.
- `combine_resolutions` ranks two attempts at one logical command (`found` > `windows_interop` > `mux_shim` > `not_found`, ties to the caller's spelling) and carries every name either attempt covered onto `also_tried`, so a message describes the whole search rather than half of it.

The rule the three reasons exist to enforce: **a deliberate refusal and an absence must not be the same answer.**
Collapsing them into a bare `None` is what cost an operator an hour on 2026-08-28.
Told "No such file or directory: 'codex.exe'", they went looking for a missing install; the truth was that a working Windows codex had been found at `/mnt/c/.../npm/codex` and correctly refused.
The refusal is right - a Windows agent CLI driven from a Linux daemon writes its transcript into the Windows home, reports a `wsl.localhost` working directory, and joins no Linux process group.
One of those answers is actionable and the other sends you digging.

A refusal is logged at WARNING, once per distinct `(command, reason, rejected path)`; a find and a plain absence are DEBUG, because `detect_installations` re-resolves every registered harness on every registry read and an undeduplicated line would be the whole of `daemon.log`.
`clear_caches()` drops that de-duplication along with the memoizations, so a test asserting on a refusal is not silenced by a neighbour having provoked the same one.

**Not:** deciding what to do about a refusal. `provider_accounts` raises, `agent_launcher` exits with the sentence, and `harness.detect_installation` simply reports the harness absent; the resolver states the fact and nothing more.

## `agent_skills.py`

Read-only discovery of the CLIs' own skills: per-vendor roots (user, repo, plugin, bundled), `SKILL.md` frontmatter, Claude command files, the Codex `agents/openai.yaml` policy, plugin enable-gating, shadowing, and a 10 s cache.
Claude's account-synced skills come from the one bucket of `skills/synced/` the signed-in CLI reads (`_claude_synced_store`); the store itself is skipped in every Claude skills root (`_is_claude_sync_root`), and the resolution rule is in `design/features/agent-environment.md`, section "Account-synced Claude skills".

**Not:** writing or installing skills, speaking Codex's app-server protocol, or enumerating Claude's compiled-in built-ins, which is impossible from disk.

## `agent_environment.py`

A bounded passive inventory of one live CLI generation.

- Retained runtime options, known policy keys, feature overrides, source drift, and diagnostics.
- Documented built-ins, current skills, configured MCP, installed and configured plugins, and custom agents.
- Hooks grouped by lifecycle event, with their handler target and `swe_mux` ownership marked.
- A ten-second response cache; the CLI version behind it is the shared probe (`cli_version.py`, one subprocess per resolved executable per five minutes, shared with the harness registry).
  This surface's own contract on top of it: the name check that refuses to run a binary the session did not say was its harness, the CLI's own line rather than a bare token because it is shown to a person, and a required zero exit because a fingerprint drawn from a failed run would change on every failure.

**Not:** starting or health-checking MCP, importing plugins, or executing hooks.
It never exposes hook command lines, arguments, inline shell bodies, environment, or credentials.
It never writes provider state, and never claims configured items are loaded or connected.
It also never stats a path that only a config file named: `_project_scoped_mcp_tables` drops `~/.claude.json` `projects` entries that carry no server before comparing any key, then matches what is left on the strings (`path_identity.same_path_lexically`), and only escalates to the filesystem when nothing matched.
Sweeping all 183 of this host's keys through `same_path` cost 367.7 s inside one request, because one of them was a UNC path into a stopped WSL distro - a stat against a recorded network path is a probe, and this tab probes nothing.

`resolve_mcp_servers` is the one seam that hands out an MCP entry's *raw* configuration, for the tool-catalog fetch alone.
It comes from the same walk that decides which row reads `shadowed`, so the configuration a fetch dials is always the one the CLI would use, and it never travels inside an API response.

## `mcp_tools.py`

Per-server MCP tool catalogs, collected only on explicit request, in four evidence tiers: swe-mux's own server read from `mcp.TOOLS`, OMP's live process snapshot, a `codex app-server` sidecar, and a direct dial of a Claude-configured server with the official `mcp` client.

- One cache keyed by a one-way config-content fingerprint, with per-key in-flight coalescing, `ttlMs`/`cacheScope` honoured, and a bounded entry count.
- The live-snapshot store for extension-published inventories, in memory and swept against live sessions.
- Sanitization and bounds on everything a probe returns.

**Not:** probing on tab open, dialling an HTTP server that carries credentials, persisting any reading, or describing a sidecar's health as the running CLI's.
The `mcp` client is imported inside the probe, so the daemon never pays for it at startup and its absence is a typed diagnostic rather than an import error; `packaging/swe_mux.spec` collects it explicitly for the frozen app.

## `provider_accounts.py`

Saved auth snapshots, explicit switching, and safe quota reads.
One-shot CLI invocations (login, status) go through `bounded_subprocess.run_bounded`; the Codex quota read is a JSON-RPC `app-server` over a held stdin and stays hand-rolled, because it is a conversation rather than a command.

Executable resolution is `shim_paths.resolve_executable`, and the suffix-stripping recovery for a stale `codex.exe`/`claude.exe` is **unconditional**.
It used to be gated on `os.name == "nt"`, which pointed exactly the wrong way: on Windows an `.exe` is at least plausible and PATHEXT usually answers anyway, while on POSIX it is certainly wrong - so the one host that could not possibly launch `codex.exe` was the one host that never tried the repair (2026-08-28).
A `mux_shim` or `windows_interop` refusal now raises rather than exec'ing the configured value anyway; running the binary the resolver has just refused is how the shim recursed into itself, and on WSL it is how a Windows CLI would be driven from a Linux daemon.

Every failure on that path is logged before it is raised - unstartable at ERROR with the resolution, timeout and nonzero exit at WARNING - because until 2026-08-28 none of them were, and a provider CLI that could not start existed only in the HTTP response body of whoever happened to ask.
What is logged is the resolution and the failure: the exit code and a `DIAGNOSTIC_TAIL_CHARS`-bounded **stderr** tail, never stdout, because stdout is where a token or a credential blob would be even when it is the only thing a failure printed.

An account's lifecycle has three verbs with three different reaches, and each is one method so no caller composes them.
`set_inactive` changes one field and deletes nothing; the bulk poll (`refresh()` with no id) and `verify_identities` skip the account, and `_reconcile_current` clears the field when the account becomes the live login, which is the only place "selected is never inactive" is enforced.
`remove` deletes the slot and its snapshot directory and keeps the durable quota rows, appending a removed account record to the manifest's `removed` list so the rows stay named; it purges instead when asked (`purge_telemetry=True`) or when the slot is a non-primary duplicate.
`purge_telemetry` is the only deleter of quota history and accepts a saved or a removed id.
`capture_current` reuses a removed record's id when the captured credential verifies as that provider account.

**Not:** concurrent provider homes, logging any provider payload, or deleting anything outside the provider-accounts directory and the four quota tables.

## `agy_quota.py`

The report-only provider's pure half: reading agy's login from the OS credential store (one reader per host, each answering `present`, `absent` or `unreadable` without raising), the client identity Google keys its answer on, and parsing the plan and the quota summary.
`provider_accounts.py` owns the cadence, the manifest, the samples and the refusals, and is the only caller; `server.py` is the only place `read_credential` is handed to it (`design/features/report-only-providers.md`).

**Not:** any network request, any write to a credential store, or a token in a log line, a `repr`, or a reason string.

## `usage.py`

One bounded ccusage `--by-agent` collector (through `bounded_subprocess.run_bounded`, so the 10 MiB limit bounds memory while reading rather than describing an error after `communicate()` already buffered the answer), dynamic historical source normalization, cache migration, atomic last-known-good persistence, and collector freshness.
Since 2026-10-31 it also owns the refresh plan (`plan_refresh`: a `--since` window over cached history, a rebuild without one) and the merge that keeps cached days before the window and re-derives every aggregate (`merge_usage_window`).
It resolves the npm shim to ccusage's platform binary (`resolve_usage_launch`) and probes `--version` once per installed binary for its advisories.
It runs the minute-granular schedule with its startup grace and host-pressure deferral, and `start_refresh`, which the route uses so no request waits on a contained scan.
Every run is contained (`background_containment.BACKGROUND_BATCH`) and bounded by `USAGE_STALL_SECONDS` of no progress under a `USAGE_CEILING_SECONDS` ceiling.

**Not:** harness launchability, saved provider-account identity, or quota telemetry.
