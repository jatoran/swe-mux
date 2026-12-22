# Backend detection and observation

## What it is

- Adapters isolate spawn/resume syntax, transcript discovery, hook wiring, and graceful exit.
- The harness registry declares provider identity, state and measurement sources, delivery etiquette, automation capabilities, built-in tool catalogs, and hook event sets.
- A plain terminal promotes itself when an inherited mux-local harness shim starts the real CLI.
- No UI backend picker or PTY text injection is required for promotion.

## Key concepts

- Mux ID: stable for one PTY lifetime.
- Spawn backend/native ID: immutable identity of the process that owns the PTY.
- Native ID: the harness conversation identity used for history and resume when the harness exposes one.
- Promotion: authenticated `shell -> harness` transition in the same PTY, preserving mux ID, pane, cwd, scrollback, and any user-assigned name.

## Registry contract

`src/swe_mux/harness.py` is the single inventory of agent harnesses.
Every backend-independent consumer asks the registry a capability question instead of comparing names.
The closed `Backend` literal still includes `shell` and every registered harness so `assert_never` makes incomplete provider dispatches fail type checking.

Capability has two independent axes.
`state_sources` declares which ordered evidence channels can report lifecycle state: `hook`, `transcript`, `pty`, and `cli_state`.
`measurement_source` declares whether tokens, context, cost, and model measurements come from a transcript or are unavailable.
Neither axis implies the other.

`HarnessLevel` is a derived presentation tier, not declared capability.

| Level | Derived condition | Product surface |
|---|---|---|
| `launchable` | No state source and no measurement source | PTY launch and input only; the UI states `not observed by mux` |
| `identified` | Transcript measurements without a state source | Conversation identity and measured data, but no lifecycle badge |
| `observed` | At least one state source | Normalized lifecycle state and delivery evidence |
| `hooked` | Hook state without transcript measurements | Ordered or best-effort hook lifecycle according to the harness contract |
| `managed` | Hook state plus transcript measurements | Complete observation and measurement surface |

The daemon publishes the browser-safe projection at `GET /api/harnesses`.
The frontend replaces its startup seed with that response and gates transcript, measurement, status, launch, queue, terminal, and command surfaces from the published capabilities.

**The browser holds no per-harness fact of its own.**
Its startup seed is generated from the descriptors into `frontend/src/harnessRegistrySeed.ts` by `packaging/generate_frontend_registry.py`, and `tests/test_harness_registry.py` fails while that file is stale.
The seed was previously hand-maintained and had drifted: opencode was two capability levels below its descriptor with measurement reported as absent, and pi was missing its `pty` state source, because nothing compared the two.
A trait the browser needs therefore has to travel in the payload; `test_every_browser_read_trait_travels_in_the_public_payload` asserts the published capability set, and `tests/test_harness_name_literals.py` fails on a harness name compiled into a frontend module outside a small allowlist.

Adding a field keeps the current payload version because consumers read the keys they know and default the rest.
Version 2 removed the obsolete harness-scoped external usage capability.
The frontend accepts versions 1 and 2 during rolling upgrades.

## Detection and enablement

Detection is machine state, kept out of the descriptor because a `HarnessDescriptor` is identical on every host while installation differs per machine and per configured executable.
`detect_installation(name, executable)` resolves the harness through `shim_paths.which_real_cli`, the same call a launch resolves through, never `shutil.which`: the daemon prepends `~/.mux/bin` to PATH and writes a shim for every harness, so a plain `which` succeeds on a machine with no such CLI installed, and `which_real` strips those shim directories.
`installed` is the union of two independent signals: the executable resolves, or the harness `data_home()` exists.
`resolved_path` is the real executable the launcher would run, or `null`.
Detection, the version probe, the model catalog and a launch must resolve one configured name identically, npm's `codex.cmd` behind a configured `codex.exe` included; when only the launch retried without the suffix, setup reported a working npm Codex as missing.
A harness present by its data home alone has no command to run, and `swemux doctor` warns about it rather than reporting it as found.

Detection rides the payload only when the daemon supplies it: `GET /api/harnesses` computes `detect_installations_with_versions(config.harness_exe)` off the event loop and passes it to `public_harness_registry(installations)`, which adds `installed`, `resolved_path`, and a best-effort `cli_version` per harness.
Every browser re-reads this endpoint with each fleet refresh, so it goes through `reused_installations_with_versions`, which reuses a detection up to `DETECTION_REUSE_SECONDS` (10s) old, keyed by the executable overrides and `PATH`.
Detection resolves every registered harness against `PATH`, twice for an absent one, and was about 9% of the daemon's GIL time at the refresh rate measured on 2026-09-24.
`GET /api/harnesses?fresh=1` detects anew and refreshes the reuse; the setup panel and `swemux harnesses` ask for it, because that is where someone checks a CLI they just installed.
The generated seed calls `public_harness_registry()` with no installations and omits those machine facts, because a static file cannot carry one; a missing `installed` reads as "detection not yet known", which the browser treats as enabled for the first paint until the snapshot narrows it.

The CLI version is captured only for the registry payload, never in the hot `detect_installation` enablement path: `probe_cli_version(name, executable)` runs `<cli> --version` best-effort with a short timeout and a brief cache, and never raises.
Each harness entry also carries a static `tested_cli_version` (the last version mux was verified against, from `TESTED_CLI_VERSIONS`; empty by default so the signal never fires on a guessed bound) and a computed `version_untested` when both are known.
`version_is_untested` compares the parsed leading numeric components and fails closed, so an unparseable version reports untested false rather than a false "newer than tested".
A CLI newer than its bound degrades gracefully (the model catalog falls unknown ids back to their family context window, `claude_models.py`); the signal only surfaces that the pairing is untested.

Three per-harness delivery toggles, all restart-scoped because adapters are built once at daemon start.
The first two are stored like `harness_enabled` (a dict where an absent key means on); the third inverts the default:
- `config.harness_mcp_enabled` gates the mux MCP registration. Off, `build_agent_adapter` receives an empty `mcp_url` for that harness, so no MCP server is registered; the harness's status, history, and queue are unaffected. The `mcp` capability (true for every family except pi, which has no MCP client) tells the frontend whether to offer the toggle.
- `config.harness_instrument_enabled` gates the lifecycle hooks. Off, `build_agent_adapter` passes `instrument=False`, and each adapter family skips its hook wiring (Claude omits `--settings`, Codex is built with `notify=False`, and the omp/opencode/pi extension is not injected). This drops the harness to unobserved: no status detection, history capture, or prompt queue for its sessions, which the UI names before applying.
- `config.harness_skill_enabled` gates automatic delivery of the swe-mux agent skill, and an absent key means OFF - deliberately opposite the other two, because the non-Claude route writes into the user's checkout at spawn. The Claude family gets a data-dir plugin named per session (`--plugin-dir`); every other family calls `deliver_project_skill`, which writes the shared `.agents/skills/swe-mux/` root. The descriptor declares both halves: `skill_install_roots` (the minimal covering set of roots that harness's CLI verifiably reads) and the published `skill_delivery` capability (`session` or `project`), which is what lets the browser state the asymmetry instead of drawing two equal options. `design/features/agent-skill-delivery.md` owns the full design.

Enablement is a launcher filter with three states.
`config.harness_enabled` holds only explicit user choices; an absent key follows detection.
`enabled_backends(harness_enabled, harness_exe)` resolves the rule: an explicit choice wins in either direction, otherwise detection decides, so a CLI installed later appears on its own, one forced on before install stays on, and one the user owns but hides stays off.
Enablement never gates capability: a disabled harness stays spawnable by an explicit API or CLI call, and every display-name, transcript, status, and history surface keeps seeing all registered harnesses.
The frontend applies the same rule in `harnessRegistry.ts` (`harnessEnabled`, `enabledHarnessNames`, `allBackendNames`, `promptDeliveryHarnesses`); `allHarnessesIncludingDisabled` is the unfiltered accessor the Settings agent section and first-run panel use so a hidden harness can be re-enabled.

The first-run harness panel is gated daemon-side by `config.harness_setup_complete`, not device-local storage, because harness enablement is machine config and a choice made on one device must not reappear on another.
Skipping the panel sets only that flag and writes no `harness_enabled` entries, so a harness installed next week is still picked up by detection.

## Capability queries

| Question | Registry query | Consumers |
|---|---|---|
| Is this an agent rather than a shell? | `is_agent_harness(name)` or `name in AGENT_BACKENDS` | Session identity, history visibility, process attribution, agent messaging, skills, environment inventory |
| Can mux read normalized transcript state? | `has_observable_transcript(name)` | Observation startup, transcript/history views, branching, title generation, read-aloud, watchdog recovery |
| Can mux submit a prompt through the PTY? | `delivers_prompts_through_pty(name)` | Prompt queue, auto-delivery, voice submission and interruption |
| Does the harness report lifecycle hooks? | `reports_lifecycle_hooks(name)` | Hook identity binding, rollover decisions, hook-reported transcript relocation |
| Which harnesses expose mux-managed accounts? | `provider_account_harnesses()` | Credential inventory, swapping, and quota polling |
| Does the TUI rewrite content already in scrollback? | `repaints_scrollback` (backend `repaints_scrollback(name)`; published capability; frontend `repaintsScrollback(name)`) | Terminal renderer selection (repainting harnesses stay on the DOM renderer under `auto`); client-requested transcript restatement after a wrapped-ring replay (`features/sessions.md`) |
| Can the TUI repair its own screen after a width change? | `needs_resize_repaint(name)`, derived from `screen == "alternate"` | Daemon-driven repaint pulse once an arbitrated resize settles (`features/terminal-input.md`) |
| Can a bounded replay of its bytes leave the screen incomplete? | `replay_needs_repaint(name)`, derived from `screen == "alternate"` | Daemon-driven repaint pulse after an attach whose replay was a window (`features/sessions.md`) |
| Is WebGL unusable for this pane under any preference? | `webgl_unsafe` (frontend `webglUnsafe(name)`) | Renderer selection. Distinct from `repaints_scrollback`, which only excludes `auto` and stays overridable |
| Does the CLI publish its own liveness to a state file? | `publishes_cli_state(name)` | The CLI-state layer, and whether a CLI-state reading may veto or override a PTY screen reading |
| Does an unclosed turn in its transcript prove a turn is running? | `transcript_closes_every_turn(name)` | Whether the watchdog may end a turn from the screen (`status-detection.md`). Codex only |
| Does it write to its terminal for as long as a turn runs? | `repaints_while_working(name)` | Whether an idle-looking screen counts before the pane goes quiet. Codex only |
| Did mux dictate this conversation id? | `assigns_conversation_id(name)` | Identity healing, collision reconciliation, observer transcript rebinding, branch readiness, resume availability |
| Which argv carries a conversation id? | `conversation_id_argv(name)`, `native_id_from_args(name, args)` | Recovering a pane's conversation from its recorded command line |
| What resumes this conversation elsewhere? | `resume_command(name, id)`; published `cli_name` + `resume_argv` | The Copy-resume affordance |
| How is a conversation forked? | `branch_strategy(name)` | Branch dispatch and its refusal; the browser's branch gate reads the published `branch` capability |
| Can a launch choose the model, and which names? | `model_selection(name)`, `resolve_launch_model(name, model)`, `model_refusal(name, model)` | The spawn contract's model field, the assistant's `spawn_session` card refusal, `request_spawn`'s |
| What argv sets the model, and what did an earlier slot set? | `model_launch_args(name, model)`, `strip_model_args(name, args)` | `_spawn_from_body` composing a request-level model over the profile's (`launch-profiles.md`) |
| Is this session running the model it was launched on? | `model_agreement(name, requested, provider, observed)` | `model_status` on `get_session`/`list_sessions`, and the `session_model_divergent` log line |
| Can this CLI list the models it has? | `model_catalog(name)` | The `list_models` MCP tool, and the "this machine has:" line on a refused model |
| Can a branch be cut at a chosen message? | `branches_from_message(name)` (frontend `branchesFromMessage(name)`, published `branch_from_message`) | Whether the rail's Branch opens a point picker or forks on the click |
| What does a user type to invoke a skill? | published `skill_invocation_prefix` | Skill inventories and the command rail's injected payload |
| What key discards its whole composer? | published `composer_clear_keys` (frontend `composerClearKeys(name)`) | Whether the daemon's unsent-input estimate treats a write as a clear. No rail button sends it any more (`features/ui.md`): on Claude the sequence is a double Esc, which interrupts a running turn |
| What key inserts a newline instead of submitting? | published `composer_newline` (frontend `composerNewline(name)`) | Shift/Ctrl+Enter in a pane, the mobile IME's Enter, the rail's Markdown helpers, and what the unsent-input estimate must not read as a submit |
| What does Ctrl+Backspace send? | published `composer_word_erase` (frontend `composerWordErase(name)`) | Ctrl+Backspace in a pane; empty sends xterm's own BS |
| Does a paste beginning with a newline submit its composer? | published `paste_leading_newline_submits`, `composer_insertion_rules(name)` | Whether an insertion lifts a leading newline run into key presses ahead of the paste (`features/terminal-input.md`) |
| How long after a paste may Enter be sent? | published `paste_submit_settle_seconds` / `paste_submit_settle_per_kib_seconds`, `paste_submit_settle_rules(name)` | The pace of every insert-and-submit, in the daemon queue and in the browser (`features/prompt-queue.md`) |
| Which root instruction file does the CLI read? | `instruction_harnesses()`, `instruction_file_name`, `global_instruction_parts` | Agent Context inventory and sync |
| Which harness is this command line running? | `harness_for_command(executable, args)` | Recognizing an already-launched agent, including the history backend-mismatch repair |
| Can this harness be driven by the live canary? | `live_canary_harnesses()`, `live_subagent_harnesses()`, `live_telemetry_harnesses()`, from `headless_probes` | The live conformance tier |
| Does the CLI export its own OTLP telemetry, and how? | `native_telemetry` (`transport`, `measured_version`, `runtime_call_id_prefix`, `http_requests_are_plumbing`, `exports_metrics`, `provides`), `code_mode_tool`, `hook_reports_runtime_layer` | The canonical ledger's exporter contract, invocation-layer classification, and code-mode transport (`telemetry_otlp.py`, `telemetry_schema.py`, `telemetry_ledger.py`); a harness with no entry is reported unsupported, never given another vendor's contract. `exports_metrics` is what wires a metrics exporter beside the logs one, and `provides` names the facts the export was *measured* to carry (`telemetry_otlp.CAPABILITIES`), so the quality view reports an absent fact as unsupported for that harness rather than as missing on every row |
| Where does this harness keep its conversations? | `conversation_store_file`, `conversation_store_path(name)` | The store reader and the adapter's measurement read |
| How are its past conversations found? | `conversation_discovery` | `reconcile.scan_external_transcripts`, history backfill |

`AGENT_BACKENDS` is derived once in `harness.py`; session and voice code do not declare local backend sets.
Provider-account iteration derives from its descriptor capability.
Historical usage source discovery belongs to the independent ccusage collector and is not a harness capability.
Direct `claude` and `codex` branches remain only where provider data shapes, parser records, authentication, argv, or resume behavior differ.
Adapter construction, shim generation, and launcher dispatch derive from the registry and each descriptor's adapter family.
Executable and argument overrides live in the per-harness `harness_exe` and `harness_args` configuration maps.
Those are the harness-wide defaults.
A named alternative for one harness is a launch profile, which contributes a second argument slot between `harness_args` and whatever the launch itself asked for (`launch-profiles.md`).

## Where a harness deviation lives

A harness differs from its neighbours along independent axes, and each axis has exactly one declared home.
Keeping them separate is what lets a new harness reuse most of the system: pi needed its own adapter and none of its own reader, which is only expressible because launch and parsing are different questions.

| Axis | Declared as | Answers | Adding a harness that matches an existing one costs |
|---|---|---|---|
| How to launch, resume, and locate it | `adapter_family` + an adapter class | argv, session-file discovery, per-session materialization, graceful exit | a constructor call |
| How to read its conversation | `transcript_dialect` | which record reader parses it | nothing |
| What evidence it can produce | `state_sources`, `measurement_source`, `normalized_events` | which layers may move state, where measurements come from | nothing |
| What its TUI does to the screen | `screen`, `repaints_scrollback` | renderer choice, resize repaint, replay handling | nothing |
| What it exposes | `tool_catalog`, `hook_events`, `config_dir_name` | Agent Environment and Commands surfaces | a descriptor field |

`adapter_family` and `transcript_dialect` are deliberately not one field.
oh-my-pi and upstream pi share a dialect and not a family: the same reader parses both, while their launch paths diverge on session-directory encoding, resume flag, breadcrumb availability, and environment.
Collapsing them would force pi to either duplicate a reader it does not need or inherit a discovery path that silently finds nothing.

Every consumer that parses records dispatches on `transcript_dialect` and terminates in `assert_never`.
Consumers that branch on the harness *name* do so only for behaviour that is genuinely unique to that harness, and those branches also terminate in `assert_never` so a new harness is a type error rather than a silent fall-through.

Three failure modes are specifically guarded, because all three produce a plausible wrong answer rather than an error:

- **A missing branch.** `assert_never` in every dispatch makes it a type error.
- **A branch that exists and returns nothing.** `tests/test_harness_registry.py` requires every declared dialect to parse a representative record of its own shape into a message, and requires a harness declaring no dialect to declare no transcript evidence either.
  The empty Transcript tab pi shipped with was exactly this shape: the reader was reached, produced nothing, and no test, type error, or log line reported it.
- **An opt-in special case with an implicit `else`.** A consumer written as `if backend == <one harness>` gives every other harness a default written for somebody else, and `assert_never` cannot see it because there is no dispatch to be exhaustive over.
  This is the expensive shape, and the fix is always the same: declare the fact on `HarnessDescriptor` and read it back.
  `tests/test_harness_name_literals.py` fails on a harness name outside a small allowlist, so the shape cannot regrow.

  **That allowlist is scoped per function, not per module, and the reason is a caught regression.**
  Its first version exempted whole files, and `reconcile.py` was exempted as "assert_never anchored" on the strength of one anchored dispatch while `scan_external_transcripts` in the same file hardcoded a two-vendor tuple with no anchor at all.
  Retroactive discovery therefore existed for two harnesses out of five, silently, and the lint that should have caught it had vouched for the file.
  A module-wide exemption is only correct when the whole module is about one harness (an adapter) or about a closed set the type system holds (`provider_accounts` and its `ManagedProvider`); everywhere else the unit is the function, and `test_every_allowlist_entry_still_points_at_real_code` fails when an exempted function is renamed or deleted.

## Supporting a new harness

Add one descriptor before adding provider-specific consumers.
The descriptor is the source of truth for all generic surfaces.

- Every harness declares identity and launch fields: `name`, `display_name`, `executable`, `default_args`, `data_home`, `adapter_family`, `config_dir_name`, and `script_base_name`.
- Every harness declares `reserved_launch_args`: the argv its adapter builds for itself, which a user-authored launch profile may not set.
  Declared rather than inferred because the consequence of missing one is silent and total: a profile passing its own `--settings` replaces the file holding a pane's hook identity, so the CLI runs, the pane looks healthy, and the session is never observed again.
  An entry ending in `=` or `.` matches by prefix, which names a value-carrying config override without reserving the flag that introduces it.
- Every harness declares `model_selection`: how a launch tells its CLI which model to run, or `None`.
  `None` is a permitted answer and is what makes "this harness cannot be launched on a model" a sentence the operator hears before anything spawns; what is not permitted is leaving it unanswered, because the resulting guess is handed to a CLI that exits during startup and the operator gets a pane that appears and dies.
  **Every agent harness declares one** - the original five as of 2026-08-29, and agy (`--model <exact id>`, `pattern`, catalogued by `agy models`) since it joined.
  `omp`, `pi`, and `opencode` had been carrying `None` as *unmeasured* since the axis was added, and measuring them found all three take a model flag - so the product had been refusing a supported thing on three of five harnesses because nobody had run `--help`.
  A declaration carries the argv introducing the value (canonical first, every spelling recognized), the vocabulary that argv accepts, any generic-config value prefix (`codex -c model=…`), and, where the CLI has one, the command that lists its models (`model_catalog.py`).
  Recognition is by **vocabulary, never an enumerated catalogue of released models**: a catalogue lags every vendor release and would refuse a model that works, which is the failure `claude_models.py` had to grow a family fallback to escape.
  The declared flag must **not** also be reserved argv, and `test_a_model_flag_is_not_reserved_argv` holds the two apart: a profile pinning `--model` is supported, and a request-level model replaces it instead (`launch-profiles.md`).
- **The vocabulary is per harness because the CLIs genuinely ask different questions**, and a shared rule would be wrong in one direction or the other for someone.
  A namespace check invented for a fuzzy matcher refuses models that work; a fuzzy pass applied to a CLI with a real namespace forwards a name that dies at startup.
  - `namespaced` (`claude`, `codex`) - the CLI's own short aliases plus its own id namespace, so a name belonging to another vendor is recognizably wrong.
    Codex declares no aliases because it genuinely has none, which is what makes `codex --model opus` refusable.
    Claude's family aliases (`ModelSelection.release_aliases`: `fable`, `haiku`, `opus`, `sonnet`) reach the CLI unresolved, so each launch runs that family's newest release, while a full id stays on one release.
    `release_alias_advice()` says so in the `model` argument of every MCP tool that takes one, because an agent otherwise copies the full id its own session reports.
  - `qualified` (`opencode`) - `provider/model` and nothing else.
    Refusing a bare name here is worth doing because the CLI's own refusal is useless: measured 2026-08-29, `opencode run --model <bogus>` exits 1 with an opaque `UnknownError` that never names the model, so a pane that died this way explains nothing.
  - `pattern` (`omp`, `pi`) - the CLI fuzzy-matches whatever it is given against its own catalogue, accepting bare names, `provider/id`, and (pi) a `:<thinking>` suffix.
    There is no vocabulary to check, so the gate is the shape of the token alone, and saying so is the point: an invented namespace would refuse working models while promising a check it cannot perform.
- **What a launch-time check cannot do is the reason two more layers exist**, and the measurements are what size them.
  Run against all five CLIs on 2026-08-29 with a model no vendor ships (`tests/test_live_model_flag.py` re-asks them):
  four exit nonzero before sending anything, so the pane dies at startup and the spawn probe can report the CLI's own words.
  **Codex does not.** It prints "Model metadata for `<bogus>` not found. Defaulting to fallback metadata", starts a session, sends the turn, and dies on the provider's 400 - so a Codex pane launched on a model that does not exist comes up healthy and fails on its first turn, where no spawn-time probe can see it.
  And the two fuzzy matchers can resolve a request to a *different real model* with nothing said at all.
  Hence `model_agreement(name, requested, provider, observed)`: a containment check of what the launch asked for against what the harness reports running, reported as `agreed` / `divergent` / `pending` (nothing reported yet - the ordinary state of a new pane) / `unverifiable` (the request named a *mode* such as `opusplan`, which no observed id can confirm).
  Containment rather than equality because every accepted spelling is shorter than the reported id; and the remaining error is deliberately pointed at `agreed`, because a false `divergent` costs trust in every reading and the check is worth nothing unread.
- **A harness may also declare how to list its own models** (`ModelSelection.catalog`), which is the only way to answer "what is this machine authenticated for".
  `omp models --json`, `pi --list-models`, and `opencode models` do; `claude` and `codex` publish no such command and report *that*, because "nothing to ask" and "asked and got nothing" would otherwise read identically.
  It is discovery and never authority: a model absent from a listing still spawns.
  Its consumers are the `list_models` MCP tool (`mux-mcp.md`) and the "did you mean" line on a refusal.
- Every harness declares `transcript_dialect`: the reader that parses its records, or `None` when it writes none.
  Reuse an existing dialect whenever the records are the same shape; a new dialect obliges a new reader branch and a sample record in the registry test.
- An npm-distributed harness needs no launch special-casing on Windows: `resolve_npm_shim_pty_command` reads the `.cmd` shim and resolves it to the package's own executable or to Node plus its entrypoint, because ConPTY cannot execute a batch shim.
  Resolve executables with `shim_paths.which_real`, never `shutil.which`, which answers with mux's own generated shim.
- Every harness declares both capability axes: `state_sources` and `measurement_source`.
- Every harness declares conversation behavior: `reports_conversation_rollover`, `assigns_conversation_id`, `resolves_transcript_by_cwd`, `reports_transcript_path`, and any rollout-file prefix.
- Every harness declares PTY delivery etiquette: `submission`, `root_completion`, and `screen`.
- Every harness declares `repaints_scrollback`, and a new harness should declare it `true` unless its TUI provably never rewrites scrollback: the flag decides whether `auto` may give the pane the WebGL renderer, and the safe default is the DOM renderer.
  The three repaint traits answer different questions and must not be merged: `repaints_scrollback` asks whether a harness floods the retained ring and can replay to an empty-looking screen, `needs_resize_repaint` asks whether it can repair its own screen after a resize, and `replay_needs_repaint` asks whether a bounded replay of its bytes can reconstruct to a partial screen. Claude is `false` for the first and `true` for the other two.
  The last two are both derived from `screen == "alternate"` and are deliberately separate names rather than one: they fire on different events (a settled geometry change against an attach), and merging them would put a single docstring in charge of two failures that a future harness could exhibit independently.
  None of the three is a general WebGL-safety claim, which is `webgl_unsafe`: Claude does not repaint scrollback but is still WebGL-unsafe, because its retained alternate-screen surface has a separate live-context corruption mode with no override.
  The same flag gates the daemon's answer to a client `repaint` frame, because a harness that floods the ring with live-region repaint traffic is both the only one whose replay can parse to nothing and the only one that restates its transcript when pulsed (`features/sessions.md`).
- **Pinned renderer.** A harness whose renderer is chosen by its environment declares `screen_env`, the environment that makes it draw on the screen `screen` declares, because every terminal trait is a measurement of one renderer.
  Claude declares `CLAUDE_CODE_NO_FLICKER=1`.
  Its `tui` setting chooses between a fullscreen renderer and a main-screen one, the main screen is what the CLI calls its default, and 2.1.353 ignored `"tui": "fullscreen"` under ConPTY (measured 2026-12-21).
  On the main screen every replay and pulse rule keyed on `screen == "alternate"` is wrong, and the failure shows up as garbled scrollback.
  Each attach replays the bounded window at the pane's current width, while the bytes were written at whatever width the PTY had then: an unattended spawn runs at 120 columns and is read at 95.
  ConPTY places words with absolute column moves and the live region redraws with relative cursor-up, so those bytes land in permanent xterm scrollback as one word per row and as interleaved spinner frames.
  A resize does not repair it: inline Claude repaints only the visible rows and never restates its history.
  The pin is session policy, like the forced-colour pair.
  `spawn_contract.session_terminal_env` applies it below every per-session layer, so a launch profile's or a task's own value opts a session out.
  `spawn_contract.base_session_env` drops an inherited copy, because a daemon redeployed from inside a session inherits that session's value.
  The agent shim adds it for a CLI typed into a shell unless the shell's environment already carries one (`agent_launcher.child_environment`).
  A spawned agent's screen is checked once its startup is over (`CliStartup.screen_check_due`).
  A screen that disagrees with the declaration is logged as `harness_screen_mismatch` and recorded as a session event carrying `backend`, `declared` and `observed`; a match is logged as `harness_screen_checked`.
  The check reports and never acts: the live reading is not available for every session, because an adopted session's switch may have left the retained ring, and rules that followed it would change behaviour across a daemon restart.
- Every harness declares its terminal surface traits: `webgl_unsafe`, `owns_scroll_viewport`, `applies_width_envelope`, `min_desktop_columns`, `suppresses_late_color_response`, `touch_scroll_rows_per_report`, and `app_tail_reset`.
  These are published to the browser, because a per-harness fact compiled into a frontend module is a second copy of a daemon-owned fact and drifts from it.
- `app_tail_reset` says what returns a TUI's *own* scroll viewport to its newest output other than the scroll the browser forwards, which is the only movement the browser can count (`features/ui.md` carries the estimate it corrects).
  It is `none`, `submit`, or `input`, and the three are ordered by how much has been established rather than by preference.
  Claude declares `submit`: a submitted prompt appends to the conversation and the CLI follows its own newest output, while nothing has established that an ordinary keystroke does the same, so the declaration stops where the evidence does.
  Every other harness declares `none`, which is also what a payload predating the field means, and `none` preserves the estimate exactly as it behaved before.
  Declaring too little costs one tap on a chip that outstayed its scroll; declaring too much withdraws that chip from a reader who is still scrolled up and leaves them no way back, so an unmeasured composer is `none`.
- Every harness declares its CLI grammar: `spawn_id_argv`, `resume_argv`, `skill_invocation_prefix`, `composer_clear_keys`, `instruction_file_name` with `global_instruction_parts`, and `npm_entrypoint` when it ships as an npm package.
  `composer_clear_keys` is the newest of these and exists for the usual reason: the browser's own guess was wrong.
  Ctrl+U is a *line* kill in Claude Code, not a composer clear (measured against v2.1.238 on a four-line draft), so a rail button sending it cleared one line and reported a clear, and the daemon's unsent-input estimate read the same write as "now empty".
  The estimate is now the only consumer: the rail's Clear button was retired rather than corrected, because Claude's true discard sequence is a double Esc and a rail button that sends it interrupts whatever turn is running (`features/ui.md`).
  The rail carries a raw `^U` key instead, which is honest about killing one line.
  agy has no whole-composer clear at all (Esc and Ctrl+C leave a draft alone, and Ctrl+U kills one line), so it declares a 256-press Ctrl+U burst, measured to empty a draft of about half that many lines.
- Every harness declares `interrupt_clears_composer`: whether Ctrl+C discards a draft, which the unsent-input estimate counts as emptying it.
  True for every harness measured before agy; agy keeps the draft and only arms its "press ctrl+c again to exit", so reading Ctrl+C as a clear there would report an empty composer over a standing draft.
- `transcript_closes_every_turn` and `repaints_while_working` default to false and are claimed only after measuring the CLI.
  Claiming the first wrongly leaves a session `working` after a missed end; claiming the second wrongly delays every screen-based recovery by the quiet window.
- A harness that reports its own run state on its terminal declares `terminal_status_protocol` (`osc7501` for agy, `None` everywhere else), which is what lets the output loop apply that report with hook authority (`status-detection.md`).
  `spawn_id_argv` is non-empty exactly when `assigns_conversation_id` is true, and the descriptor rejects a pair that disagrees.
- Every harness declares `seed_prompt_argv`: what goes in front of the prompt a new session runs at start (a schedule's, the configurator's, a spawn request's).
  Empty is a positional, which claude, codex, omp and pi take; opencode reads a positional as the directory to start in and takes `--prompt`, and agy refuses a positional (exit 2) and takes `-i`.
  Both were measured 2026-11-21, when agy's first seeded spawn ended in three seconds and showed that every opencode seed had been failing the same way.
- Every harness declares how text is put into its composer: `composer_newline` and `paste_leading_newline_submits`.
  Both are required for the same reason `composer_clear_keys` is - a per-CLI keyboard fact compiled into a frontend module is a second copy that drifts, and the daemon's own unsent-input accounting has to agree with what the browser sent.
  `composer_newline` is ESC+CR on every row: it is measured on claude and codex (Codex reports alt+enter bound to `editor.insert_newline`; Claude keeps the draft on a second line), and the other three carry it because it is the blanket constant the browser sent them before the field existed.
  `paste_leading_newline_submits` is true only for codex, measured 2026-08-22 against v0.149.0 over a real pseudoterminal: a bracketed paste whose first character is a newline is read as Enter and submits whatever the composer already held.
  False is also the honest answer for an unmeasured harness, because it is the behaviour mux has always had.
- Every harness declares `composer_word_erase`: what Ctrl+Backspace sends, which xterm.js encodes as a bare BS (0x08).
  Empty means "send what xterm sends", which is what every harness got before the field existed and is the only honest value for an unmeasured CLI.
  agy is the one row that is not empty: measured 2026-11-21 against agy 1.5.13 over a real ConPTY, BS removed one character while Ctrl+W and Alt+Backspace each removed a word, and it declares Ctrl+W because a single byte cannot be split into agy's Esc cancel key.
  Ctrl+Delete, Ctrl+Left/Right, Home and Ctrl+A already behave as word and line keys in agy and need nothing.
- Every harness declares how long it needs between a paste and the Enter that submits it: `paste_submit_settle_seconds` plus a `paste_submit_settle_per_kib_seconds` term for the payload.
  A CLI applies a paste on its own render loop and turns a large one into a placeholder chip; an Enter that arrives while that is still happening is not merely dropped - on Codex it lands in the composer as a newline, and the body sits there looking sent.
  This was one global constant until 2026-09-04, and the constant was Claude's, which is what made the Codex case unfixable without slowing Claude down: measured against the incident, four of seven 3.4-4.3 KB relay messages were never submitted at a 0.46-0.52 s settle, and the one retry (~1.1 s total) rescued one of them.
  Codex therefore carries 0.6 s + 0.25 s/KiB and every other row carries the historical 0.18 s + 0.08 s/KiB, which is also what an unmeasured harness keeps.
  The numbers are a first guess and are inferred from an incident rather than from a rig; the queue's escalating submit ladder is what actually guarantees delivery (`features/prompt-queue.md`), so a later measurement changes one row here and nothing downstream.
- Every harness declares `publishes_cli_state`, `branch_strategy` (or `None`), `requires_direct_entrypoint`, `native_telemetry` (or `None`, measured against a real run before it is declared, including its `provides` capability set and whether it `exports_metrics`), `code_mode_tool` (or `None`), and `hook_reports_runtime_layer`.
  `transcript_fork` is the strategy where mux writes the forked conversation itself; declaring it obliges two dialect-keyed entries, both keyed on `transcript_dialect` rather than the harness name so two harnesses sharing a record format share one implementation: a cut-point scanner (`transcript_view._OPEN_TOOL_SCANNERS`, which answers what a cut at each record boundary would leave unanswered) and a fork writer (`transcript_fork._FORK_WRITERS`).
  A dialect present in neither is a dialect mux refuses to fork rather than one it forks blindly; adding both is the whole cost of making a new harness branchable from a point, and nothing in the server, the API, or the browser changes.
  `acp_fork` is for a CLI whose conversation mux cannot write but whose Agent Client Protocol server offers `session/fork`; declaring it obliges the same cut-point scanner and an adapter `fork_conversation`, which must prove where the copy was cut before returning it.
  `app_server_fork` is the same obligation met by Codex's app server, and it also takes a cut of `None`: the conversation exactly as it stands (`WHOLE_BRANCH_STRATEGIES`, `branches_whole`).
  `cli_fork` is what an `app_server_fork` harness falls back to when its CLI is too old, and requires an adapter `fork_spec` that invokes the CLI's explicit fork command and creates a new conversation.
  A normal resume must never substitute for a fork: it may reject an active writer or reopen the parent's transcript.
- Every observed harness declares non-empty `normalized_events`, a record classifier, and replay fixtures meeting its derived-level corpus floor.
  Its own fixtures must produce every normalized event it declares, reach `working` and `idle`, reach `awaiting` with an `approval` sub-reason when it declares `approval_needed`, and produce an inferred reading plus a watchdog recovery when it declares a `pty` source (`test_status_matrix_is_covered_per_harness_not_just_corpus_wide`).
  The corpus-wide matrix is a union that Claude's fixtures largely satisfy alone, so per-harness coverage is asserted separately.
- Every hooked harness declares `native_hooks`, its `hook_events`, a hook installer, and replay hook-step coverage.
- Every transcript-capable harness declares its transcript semantics and measurement parser, and declares `headless_probes.read_only` so the live conformance canary can drive its real CLI.
  A probe it cannot offer is declared `None`, which excludes it from that tier by derivation rather than by a skip inside the test: pi ships no subagent tool, so it declares no subagent probe.
- Every harness declares `conversation_discovery`: how mux finds conversations it wrote outside mux, either a filesystem layout under its data home or a store query.
  `None` is a permitted answer and states that mux does not index its past conversations; what is not permitted is leaving the question unanswered, which is how three harnesses came to be silently undiscoverable.
- Every harness declares automation evidence and tool-catalog provenance.
- Add the harness name to the closed `Backend` literal and handle every new `assert_never` failure explicitly.
- Add provider-specific branches only for real differences in record schema, auth, argv, resume, or TUI behavior, and only in a module `tests/test_harness_name_literals.py` allow-lists with the exhaustive dispatch that anchors it.
- Regenerate the browser seed (`packaging/generate_frontend_registry.py`) and verify the public registry payload and the launchable-harness frontend contract before enabling richer levels.

## What CI enforces for a harness

Parity is enforced by tests that derive their requirements from the descriptor, so a capability a harness genuinely lacks costs nothing while an undeclared gap fails.
Exempting a harness means changing its descriptor, never weakening a test.

| Tier | Question | Where |
|---|---|---|
| Declaration | Is the descriptor complete and self-consistent? | `tests/test_harness_registry.py` |
| Contract | Do the daemon and the browser hold one registry? | `test_generated_frontend_registry_seed_is_current`, `test_every_browser_read_trait_travels_in_the_public_payload` |
| Wiring | Does every consumer derive behaviour rather than name a harness? | `tests/test_harness_name_literals.py`, plus `assert_never` in every dispatch |
| Coverage | Is every declared capability actually reachable for this harness? | `test_conversation_discovery.py`, `test_opencode_transcript.py`, `test_harness_registry.py` |
| Behaviour | Does the harness exercise the status surface it declares? | `tests/test_detection_replay.py` (per-harness matrix and corpus floors) |
| Live (transcript) | Does the real CLI still behave as the observer expects? | `tests/test_live_agent_conformance.py`, marker-gated; `test_every_transcript_harness_is_covered_by_the_live_canary` runs without credentials and fails when a transcript harness has no live coverage |
| Live (store) | Does a store-backed CLI's exact measurement still read? | `tests/test_live_agent_conformance.py` store canary, marker-gated; opencode runs `opencode run` into an isolated store and asserts `session_measurements` |
| Live (automations) | Does a real run's facts drive the detectors and memory tools? | `tests/test_live_automations.py`, marker-gated; `test_every_fact_producing_harness_is_covered_by_the_automations_canary` runs without credentials |
| Live (MCP wire) | Does a real session obey the control tools through `/mcp`? | `tests/test_live_mcp_control.py`, marker-gated; `test_every_mcp_capable_agent_harness_is_covered_by_the_control_canary` runs without credentials |
| Live (daemon) | Does a daemon start on this host, serve a terminal, and stop clean? | `tests/test_live_daemon.py` (`live_daemon`), run in CI on Windows, Ubuntu and macOS; `tests/test_live_daemon_guards.py` runs in the default tier |

`live_daemon` is the one live tier that is **not** about a harness and **not** gated on credentials.
Its session half spawns a `shell` backend rather than an agent precisely so it needs no provider, no credential and no quota, which is what lets a public runner run it.
It covers the daemon itself: every startup phase `/api/health` reports reaching `ready`, the shims and per-adapter hook/MCP artifacts landing on disk, a real pseudoterminal spawned through `POST /api/sessions` and driven over the `/pty/{sid}` websocket, `DELETE /api/sessions/{sid}` reaping the child, and the real `muxd` entry point starting as a subprocess and exiting zero with no orphans and an empty `crash.log`.
It runs on every CI host and is excluded from `.worktree-verify` because it binds ports and spawns shells and landing is meant to be cheap.
The startup-phase assertion is derived from `server.py` by an AST walk rather than from a copied list, so a phase added later is covered the day it lands; `test_the_startup_phase_derivation_actually_finds_phases` is the self-check that keeps that derivation from passing vacuously.

The harness live tiers are excluded from `.worktree-verify` and CI because they need an authenticated CLI and consume quota.
Each is derived from a declared capability rather than a per-harness skip, so a new harness either joins its tier or states on its descriptor why it cannot, and the coverage guard fails until it does.
The four derivations partition the harnesses.
A transcript-file harness (`transcript_dialect` set and `reports_transcript_path` true) is driven by the transcript canary; a store-backed harness (`measurement_source == "database"`, so opencode) is driven by the store canary instead, because it writes no file to replay.
A transcript harness that also declares an `automations` probe (one that permits a write, a command, and a test) is driven by the automations canary, which replays its real facts through the deterministic detectors and the mux memory tools in process with no daemon and no port.
An agent harness with an MCP client (`adapter_family != "pi"`) is driven by the MCP wire canary, which stands up an isolated daemon on an ephemeral port and drives its real session through `/mcp`; pi is excluded there by its declared no-MCP-client capability.
Run the tiers deliberately with `SWEMUX_RUN_LIVE_AGENT_TESTS=1` (transcript and store), `SWEMUX_RUN_LIVE_SUBAGENT_TESTS=1`, `SWEMUX_RUN_LIVE_PHASE2_TESTS=1`, `SWEMUX_RUN_LIVE_AUTOMATIONS_TESTS=1`, or `SWEMUX_RUN_LIVE_MCP_TESTS=1`.

**A live tier that discards the CLI's output cannot report anything.**
Every probe run captures stdout and stderr and puts a bounded prefix and tail into the failure message, because "provider CLI exited with 1" cannot distinguish an expired credential from a rate limit from a flag the CLI stopped accepting.
The store canary's intermittency was undiagnosable for exactly that reason until the capture landed, and the first captured red run named it in one line: the provider's relay answering "Upstream request failed: Endpoint is unavailable" for whichever model opencode had rotated to.
A third party's outage is not a mux fact, so that specific failure is retried once and then **skipped** with the captured evidence, on a deliberately narrow set of provider-relay phrases; every other CLI failure stays red, and a default-tier test pins the classifier so widening it cannot go unnoticed.
The guarded assertions themselves did not move: a real turn still has to produce output tokens and name its model.

## Operations

- Claude and Codex continue to use their ordinary shared home directories. Provider account
  selection swaps only the system auth file, so adapters, shims, configuration, skills,
  transcript discovery, and live-process behavior require no account-specific launch path.
- Claude explicit spawn uses `--session-id`; resume uses `--resume`.
- **A Claude pane's hook credentials travel with its `--settings` file, not its environment.**
  Each pane gets `<data_dir>/sessions/<mux id>/claude-hooks.json` whose hook commands carry
  `--identity <data_dir>/sessions/<mux id>/hook-identity.json`, and that file holds the pane's
  ingress URL, hook secret, and spool path. `hook_client` prefers it and falls back to
  `MUX_HOOK_URL`/`MUX_HOOK_SECRET`/`MUX_HOOK_SPOOL` for harnesses with no per-session settings
  file.
  The environment alone is not sufficient because Claude 2.1.227 can hand a pane's conversation
  to a background job run by a shared, long-lived `claude daemon run` process. That daemon is
  started once by whichever CLI first needs it and every background agent it later spawns
  inherits *that* process's environment, while `--settings`, `--mcp-config`, and `--add-dir` are
  passed per request and name the requesting pane. Measured 2026-08-10: one such daemon held a
  pane that had exited at 20:19:37 and posted 744 hook events to `/api/hooks/<retired id>`, every
  one HTTP 404, while the pane the work belonged to received a single `SessionStart` in its
  lifetime and its spool accumulated under the retired pane's key where nothing drains it.
  The identity file is rewritten on every spawn so it can never hold a superseded secret, and
  `session_env` only materializes a bare settings file when none exists — rewriting the pane's
  own would strip `--identity` back out of it.
- **The hook `command` must run under whichever shell Claude Code picks, and swe-mux does not
  get to choose.** Until 2026-08-30 the interpreter was written in the MSYS form
  (`/d/PROJECTS/.../python.exe`), which is correct only where Claude Code dispatches hooks
  through Git Bash. On a Windows machine without it the CLI uses PowerShell, which reads that
  as a *command name*, and all eleven events die with `CommandNotFoundException` — taking
  status detection, history, the prompt queue and approvals with them while the pane keeps
  running and looking healthy. It shipped that way and was found by a tester reading the CLI's
  stderr, not by anything in swe-mux.
  Two rules follow, both in `adapters/claude.py`.
  The path is written `D:/PROJECTS/.../python.exe` — drive letter, forward slashes — which is
  the one spelling PowerShell, Bash and cmd all execute, verified on each.
  And it reaches the shell **unquoted**, because at command position PowerShell parses a quoted
  string as a string expression rather than a program, and there is no quoting style the two
  shells share. That is why a space is *removed* (via the 8.3 short name) instead of escaped,
  and why the command is assembled rather than `shlex.join`ed whole: `shlex` quotes `~`, so the
  short path that exists to avoid quoting would come back quoted. The argument tail is still
  `shlex.join`ed — those are arguments, where POSIX quoting is read as quoting by Bash and
  passed through literally by PowerShell.
  A space that survives is quoted and logged, and the residue is caught at runtime rather than
  assumed away: `doctor.hook_ingress_silence` fails the report for any instrumented agent
  session this daemon spawned that has never reported a hook.
- Worktree startup policy belongs to adapters because trust artifacts and primary-checkout access differ by harness.
  The base adapter has no-op `preflight_worktree` and `worktree_spawn_args` hooks, so future harnesses opt in without provider branches in worktree orchestration.
  Claude preflight clones the canonical primary trust entry into `~/.claude.json`, carries `.claude/settings.local.json`, and contributes `--add-dir`.
  Codex preflight updates the `config.toml` under the adapter's resolved data home, including an externally supplied `CODEX_HOME`, and contributes a sandbox writable-root override.
  OMP has no known startup trust gate and retains the no-op behavior.
  Every preflight is best effort because an interactive harness trust prompt remains the fallback.
- Shell child PATH begins with generated shims that resolve the real executable before
  PATH modification, assign/retain the native ID, inject hooks, then POST promotion
  with the inherited per-session secret.
  The shim also adds the colour-forcing pair (`FORCE_COLOR`/`CLICOLOR_FORCE`) to the CLI's
  environment.
  A shell's own environment deliberately omits it - a shell must keep pipe semantics - and
  that environment is fixed at spawn, so promotion cannot repair it; without this an agent
  typed into a terminal renders monochrome while the same agent from the Run menu does not.
- **Whether shims are on a terminal's PATH at all is a setting**
  (`agent_shims_on_shell_path`, Settings → Terminals; on by default).
  Off, `claude` in a terminal means that user's own `claude` and the pane stays a shell,
  which is the right trade for someone using swe-mux purely as a terminal multiplexer.
  Only what a shell's PATH advertises changes: the shims are still written, so `MUX_*_EXE`
  and the per-harness settings paths stay readable and turning it back on needs no restart,
  and an inherited shim directory is stripped rather than passed through (a daemon relaunched
  from inside a session carries one on its own PATH and would otherwise reinstate the feature
  silently).
  Agents mux launches itself never go through a shim, so no harness, hook, or MCP wiring
  depends on this.
- **The launch chain a typed agent goes through has one invariant: every link blocks until
  the CLI exits.**
  On the frozen desktop app that chain is `shell -> cmd.exe -> swe-mux.exe -> <cli>`, four
  processes attached to one pseudoconsole, and the shell only stays out of the way while all
  of them are waiting.
  Measured 2026-08-27, the chain holds when nothing interrupts it (a 4 s child kept the whole
  chain waiting 4.3 s), so the hazard is never "the wrapper is in the way" - it is a middle
  link stopping early while the CLI keeps the console.
  When one does, the shell prints a prompt, its line editor starts reading, and the two split
  the user's keystrokes: the observed symptom is an agent composer that shows none of what was
  typed, the agent's own mouse reports echoed as literal text, and the shell's history
  prediction painting over the agent's UI.
  `agent_launcher` therefore holds `CTRL_C_EVENT`/`CTRL_BREAK_EVENT` and lets the CLI decide
  (`CTRL_CLOSE_EVENT` and the logoff/shutdown events are passed through - they are real
  terminations with a deadline).
  That hold is defence in depth rather than a fix for a measured failure: an injected `0x03`
  was measured *not* to become a control event through mux's own pseudoconsole
  (winpty/OpenConsole headless passes it through as a key event), so it is not how the
  observed incident happened, and `tests/test_shim_console_handoff.py` skips rather than
  claiming otherwise on such a host.
- **The shim reports its own lifecycle** to `MUX_SHIM_URL`
  (`POST /api/sessions/{id}/shim-report`, same per-session hook secret): `started` (resolved
  executable, argv *flag names only*, parent pid, whether the process is frozen, whether it has
  a console, the kind and console-ness of each std handle, and the milliseconds spent in the
  bundle's own bootstrap - measured at ~300 ms warm and 43 s cold), `child_started` (the CLI's
  pid), and `exited` (exit code, which path got there, and whether the child outlived the
  wrapper).
  It exists because the shim previously emitted nothing at all - `_promote`/`_demote` are
  fire-and-forget - so an incident left no record that the wrapper had started, what it
  resolved, which child it spawned, or how it died.
  No argument *value* is ever reported (an agent command line can carry a prompt), and the
  daemon re-filters the payload against a closed key set before recording it.
  The one field it acts on is `child_pid`; see `sessions.md` § Console contention.
- Promotion is accepted only while the root session is a shell (plus exact idempotent
  repeats). A direct Claude/Codex root owns its provider for the entire PTY lifetime, and an
  already-promoted shell owns its active lifecycle until the matching demotion. Therefore
  diagnostic or nested `claude`/`codex` invocations cannot promote and then demote their
  parent agent session.
- Executable resolution supports native binaries and package-manager shims. A stale
  configured `codex.exe` falls back to its suffix-stripped form - through Windows PATHEXT to
  an installed `codex.cmd`, or to a bare extensionless `codex` on POSIX. That recovery is
  **unconditional**, and was Windows-only until 2026-08-28: the guard pointed exactly the
  wrong way, since an `.exe` suffix is at least plausible on Windows and certainly wrong on
  POSIX, so the one host that could not launch `codex.exe` at all was the one host that never
  attempted the repair. A config authored on Windows and carried to WSL Ubuntu produced
  `Could not start codex: [Errno 2] No such file or directory: 'codex.exe'` with a working
  `codex` on the same PATH.
  Direct ConPTY sessions and nested shell launches resolve npm Codex shims to their underlying
  `node.exe` + `codex.js` entrypoint so JSON config remains one exact argv value. Other
  `.cmd`/`.bat` targets use `COMSPEC`, while `.exe` targets remain direct argv launches.
- **A refusal and an absence are different answers, and are reported as such.**
  `shim_paths.resolve_executable` returns one of `found`, `not_found`, `mux_shim`, or
  `windows_interop`, each carrying the path it refused; `which_real` is the same call with
  the reason dropped, for the callers that only need to know whether anything is launchable.
  The distinction is not cosmetic: on WSL Ubuntu the only reachable `codex` was the Windows
  one at `/mnt/c/.../npm/codex`, mux refused it correctly, and then reported it as a missing
  file - which sent an operator looking for an install that was never the problem. The
  message now names the binary that was found, says it was refused and why, and says to
  install the Linux build inside the distribution. A refusal reaches `daemon.log` at WARNING
  once per distinct `(command, reason, path)`; a find or a plain absence is DEBUG, because
  detection re-resolves every registered harness on every registry read.
  Resolution never returns a mux agent shim (identified by content marker, `shim_paths.py`):
  a daemon relaunched from inside a session inherits the session's shim-first PATH, which
  would otherwise wire `MUX_*_EXE` and account login/status commands back at the shim and
  recurse shim → swe-mux.exe → shim, flashing a console window per cycle. The launcher
  re-resolves a shim target to the real CLI and refuses to run it as a last resort. The
  frozen windowed swe-mux.exe also attaches to the invoking shim's console and forwards
  its std streams before spawning the agent, so children run in the caller's terminal
  instead of fresh visible console windows.
- `inbox_hook` declares whether a local helper can deliver [inbox context](agent-inbox.md) inline (Claude) or by receipt (Codex).
  Other harnesses retain the terminal path.
- Claude receives atomically generated per-session hook settings for `SessionStart`,
  `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `PostToolUseFailure`, `PostToolBatch`,
  `PermissionRequest`, `Notification`, `SubagentStart`, `SubagentStop`, `Stop`, and
  `SessionEnd`. The subagent pair feeds the `subagents` standing-activity count but does not
  own it: `SubagentStop` fires every time an async agent comes to rest and long before it
  finishes, so the transcript's launch/completion pair is counted alongside it
  (`status-detection.md`). The settings directory is removed when its owning terminal ends.
  The same file carries a `statusLine` tee when, and only when, the user has a status line
  of their own configured for the spawn directory: the shim runs the user's command with the
  CLI's snapshot on stdin, prints its output unchanged, and posts the snapshot as the
  `Status` event (`harness-status.md`). The `claude` harness alone gets the resolver; a
  merely compatible CLI in the family is not known to share the status-line contract.
- When mux MCP is registered, the same generated Claude settings allow only the closed read-tool set without a permission prompt.
  `notify` and `request_spawn` are deliberately absent from that allowlist and retain Claude's normal tool approval.
- **`hook_approval_decisions`** declares whether a harness lets a hook *answer* a permission
  request rather than only observe one — whether it reads a decision back off the hook command's
  stdout. Claude does (`PermissionRequest` fires only when a prompt would be shown, carries
  `tool_name`/`tool_input`, and takes `hookSpecificOutput.decision`); the rest publish their
  permission events on a one-way bus, and opencode's decision-capable plugin hook is not the one
  the mux plugin subscribes to. Declared rather than inferred because the failure is silent in
  the worst direction: a harness wrongly marked capable renders an approval-mode selector that
  changes nothing while the operator believes requests are being answered. Only a harness
  declaring it receives the explicit `timeout` on its decision hook, and only it can hold a
  non-`wait` approval mode (`approvals.md`).
- **`approval_accept_key`** is the *delivery* half of that decision, for a CLI that publishes
  the permission request and then ignores the answer — measured behaviour on Claude Code
  2.1.234. It names the key that accepts the harness's dialog when its default option is
  highlighted (`
` for Claude, `None` for every other harness). `None` means mux stays silent:
  guessing the key is how an intended deny becomes an approve. It never decides anything — a
  keystroke is sent only for a request the structured `PermissionRequest` already authorized,
  so a trust dialog or a `/clear` confirmation, which raise no such request, cannot be answered
  through it (`approvals.md` § When the CLI publishes the request and ignores the answer).
- Claude executes hook commands through Bash even on Windows. Generated commands use
  Bash-safe executable paths (for example `/d/.../python.exe` under Git Bash/MSYS), are
  written by atomic replacement, and must never use raw Windows `list2cmdline` output.
- Codex explicit spawn and the shell shim add the stable lifecycle hook set
  (`SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PermissionRequest`, `PostToolUse`,
  `SubagentStart`, `SubagentStop`, `Stop`, `SessionEnd`) as inline `-c` configuration. The
  definitions are additive with hooks from every other Codex config layer, skip an event the
  launch argv explicitly configures, and carry no session secret; authentication comes from the
  inherited `MUX_HOOK_*` environment. Codex asks once to trust the exact command definitions for
  non-managed hooks. swe-mux does not bypass that review or a user/admin hook disable. The older
  `notify` program remains a completion and identity fallback, and resume uses `codex resume`.
  Direct and shim-launched Codex sessions default `tui.alternate_screen="never"`, keeping the
  transcript in native xterm scrollback instead of asking its full-screen TUI to repaint history
  while the viewport is off-tail. An explicit `harness_args["codex"]` or per-launch config value wins for
  that key. The Project Run menu and custom launcher both use this same direct adapter spawn
  path; neither types an agent command into an intermediate shell.
- oh-my-pi explicit spawn, resume, and shell-shim launches materialize a private extension
  package under the mux data directory and add its directory through `--extension <path>`.
  The package copies `src/swe_mux/assets/omp_mux_hook.ts` to `index.ts` and carries a sibling
  `.mcp.json` that registers the mux Streamable HTTP endpoint with that session's bearer token.
  OMP has no per-launch MCP-config flag, and its extension-package MCP loader does not expand
  environment variables, so a shared registration would either fail authentication or leak one
  session's identity into another.
  Mux does not modify project MCP files or `~/.omp/agent/mcp.json`.
  The source is an OMP `ExtensionAPI` factory because installed omp 17.2.10 exposes exact
  approval-request and approval-resolution events only through that current API, not the legacy
  `HookAPI` surface.
  It posts authenticated normalized lifecycle events through `MUX_HOOK_URL`, emits one
  monotonically increasing source sequence, and retries a failed delivery with the same envelope.
  Each `agent_start` also mints a root `turn_id` that its `agent_end` echoes.
  The terminal payload derives `outcome` from the final assistant message in `agent_end.messages`, because OMP 17.2.10 clears its transient abort flag before extension subscribers run while retaining `stopReason: "aborted"` in that message list.
  An aborted root closes as interrupted even when `willContinue` is true; continuation describes the next agent run and may never reopen a root turn that another source already closed.
  Source launches copy the checked-out asset, while a frozen desktop rebuild copies the entire
  `swe_mux/assets` directory into the bundle, so the standard redeploy flow refreshes the source
  used by newly materialized packages.
  Existing PTYs retain their original argv and require a fresh omp process to load a changed
  extension.
  Mux sets `TERM_SESSION_ID=swe-mux-<mux-id>` for each OMP process (its `session_env`).
  The xterm-compatible capability environment and emulator/multiplexer marker shadowing that
  keep a CLI from inheriting the daemon's launch context are not OMP-specific: every session
  gets them centrally (`spawn_contract.terminal_env`; see `sessions.md`), and agent harnesses
  also get colour forced past their TTY-hiding launch chain. OMP's adapter therefore contributes
  only its own `PI_*` tuning (`OmpAdapter._omp_env`): DEC 2026 synchronized output is disabled
  because a retained byte replay can cross a paint transaction boundary, and native image
  protocols are disabled because mux exposes OMP's text fallback rather than an inline-image
  terminal addon.
  OMP normalizes that value to `apple-swe-mux-<mux-id>` and writes
  `~/.omp/agent/terminal-sessions/<terminal-id>` with the cwd, exact session file, and optional
  `fresh` boundary marker.
  This breadcrumb is the primary pane-to-transcript binding and avoids same-cwd correlation.
  The adapter reads the native id from the session header after the 256-byte title slot, follows
  `previousSessionFiles` after a move, and uses cwd buckets only when the breadcrumb is absent.
  `/new` and `/fork` create a new native id and transcript file, so mux retires the current run
  and binds a new one in the same PTY.
  `/clear` appends `reset_boundary` in the same file and keeps the same native id.
  `/branch` first opens OMP's Session Tree viewer and is not itself a rollover.
  The selected branch is represented by the file's `id` and `parentId` tree, so observation walks
  the active parent chain instead of treating file order as conversation order.
  `/resume` appends to the original conversation file and keeps its native id.
  OMP transcript observation also publishes the latest assistant message's provider and model,
  exact native token/cache/cost measurements, and the active branch's provider-to-account-hash
  credential pins into live and historical session summaries.
  The account hashes are OMP's pseudonymous SHA-256 values and remain linkable.
  OMP deliberately declares no provider-account management.
  Historical ccusage source discovery is independent of this descriptor.
  The descriptor publishes its documented 31 built-in tools and labels the 16 discoverable tools
  that mount under `xd://` when xdev is enabled.
  `read`, `write`, the other essential tools, and the four integration-sensitive discoverable
  tools (`todo`, `ask`, `grep`, and `web_search`) remain top-level.
  The inventory records setting-gated tools as gated rather than claiming they are active.
- OMP's capability providers load authored skills from native `.omp`, imported `.claude` and
  `.codex`, shared `.agent` and `.agents`, project `.github`, and managed-skill roots.
  Extension-package skill roots are deliberately not scanned: mux's only managed extension
  package is its per-session hook package (no skills), and the user's OMP extension
  configuration is OMP-internal state mux does not read.
  Cursor and Cline contribute rules and configuration, not skill directories.
  The Commands surface invokes OMP skills as `/skill:<name>`.
- OMP's ordinary TUI runs on the normal screen and commits transcript rows into native scrollback.
  Fullscreen overlays borrow the alternate screen only for their lifetime.
  Installed OMP 17.2.10 treats native Windows and WSL-hosted output as ConPTY, bounds large writes,
  and uses ConPTY-specific repaint settling without changing mux's bounded replay contract.
  Its startup enables bracketed paste once, so mux's replay prefix restoration is required after
  a deep reconnect and is covered by the same parser path as Claude and Codex.
  Replay also closes a synchronized-output or autowrap-disable sequence only when the retained
  bytes contain a complete unmatched opening sequence, keeping the replay self-contained without
  inserting control bytes into a partial CSI at the live-output boundary.
  OMP is the only integrated harness that sends DECRQM mode queries (`CSI ? Ps $ p`) at startup,
  and those queries crashed the bundled xterm 6.0.0 parser: Rollup dead-code elimination dropped
  the declaration of `requestMode`'s function-local enum while keeping its assignment, a
  strict-mode `ReferenceError` that killed xterm's write loop and rendered every OMP pane black
  (measured 2026-08-06).
  `frontend/scripts/patch-xterm-requestmode.mjs` removes the unused enum before bundling, and
  `frontend/scripts/verify-bundle.mjs` fails both frontend build paths if any emitted asset
  carries the dropped-declaration artifact again.
- The shell shim promotes OMP with an empty native conversation ID because OMP mints that identity.
  The in-process extension and terminal breadcrumb establish the actual conversation, while the
  shim's `finally` block always posts demotion after the child exits.
  The same `agent_launcher.py` path supports non-interactive OMP arguments without introducing a
  second PTY execution mechanism.
  OMP's Python RPC client was evaluated only for a future headless automation consumer and is not
  used for interactive PTY sessions or current mux automation.
  OMP transcript records report messages, branch/reset boundaries, provider and model changes,
  credential pins, native tool calls/results, and explicit compactions.
  They do not report browser rendering, PTY delivery readiness, or approval timing by themselves.
  The in-process extension supplies low-latency lifecycle and approval evidence, while PTY rules
  remain the visible-screen guard for delivery.
- **pi is an oh-my-pi family member, not an oh-my-pi clone.**
  oh-my-pi forked upstream pi, so the session file is the same shape: a `{"type":"session","version":3,...}` header, an `id`/`parentId` entry tree with a mutable leaf, and the same `usage` (`input`/`output`/`cacheRead`/`cacheWrite`) plus `usage.cost.total` on an assistant message.
  pi therefore reuses the omp record classifier rather than a near-copy of it, and `_omp_context_window` already resolves the window from the session's own adapter.
  Three measured divergences (pi 0.74.2, 2026-08-10) are why the adapter is separate.
  - **Session bucket encoding.** pi always writes `sessions/--<absolute path with `/`, `\`, and `:` collapsed to `-`>--/<timestamp>_<uuid>.jsonl`, including under the user's home directory. omp shortens a home-relative or temp-relative path to a scope-prefixed short name, so reusing its encoder finds nothing for the common case and fails silently rather than raising. `adapters/pi.py:pi_session_dir_name` owns pi's rule and is pinned by test.
  - **No terminal breadcrumb.** pi's data home holds only `auth.json`, `extensions/`, and `sessions/`; upstream `pi-tui` ships no `ttyid.ts` and pi's own documentation states session identity serves that purpose. Binding is therefore hook-first: the mux extension reports `ctx.sessionManager.getSessionFile()` and `getSessionId()` on every envelope, which is why the descriptor sets `reports_transcript_path`. Cwd-bucket correlation is the fallback when the extension does not load.
  - **`parentSession` rather than `previousSessionFiles`.** pi records a single forked-from path; omp keeps an append-only array. Only omp's can describe a chain.
- **pi has no approval flow, so its descriptor does not claim one.**
  pi runs a tool as soon as the model asks for it; gating is something a user extension implements over `tool_call` (pi ships `examples/extensions/permission-gate.ts` doing exactly that).
  Its `normalized_events` therefore omits `approval_needed`, which keeps the replay corpus from demanding a fixture for evidence pi cannot produce.
  Its sibling extension independently applies the same root-ID and final-assistant-outcome contract as OMP, because upstream pi's `agent_end.messages` is also the durable abort source.
- **pi has no MCP client**, so the mux MCP server is not registered for it and its MCP configuration table is empty rather than searched.
  Exposing mux's tools to pi would mean registering them as extension-provided native tools, which is a different mechanism and is not done.
- **opencode does have MCP, and mux registers its server in the same per-session config layer that carries the plugin** — `type: remote`, the mux Streamable HTTP url, and an `Authorization` bearer header.
  The token is written literally into a session-private `chmod 600` file, as omp's extension package carries one: mux mints a distinct token per session, so a shared registration would either fail authentication or hand one session's identity to another.
  opencode's `{env:VAR}` interpolation is deliberately unused for exactly that reason, since it resolves from whatever environment the process happens to carry.
  A url without a token writes no `mcp` block at all, because half a registration authenticates on nothing.
  Verified live 2026-08-10: an opencode agent asked to list its `mux` tools returned all six.
- **Every per-session artifact root is exported to the shim environment**, not only the adapter path.
  `MUX_OPENCODE_CONFIG_ROOT` was once read by the launcher and never exported, so an opencode started by typing `opencode` in a shell pane materialized no config — no plugin, no hooks, no state, no MCP — while the same harness from the Run menu worked.
  A divergence between the two launch paths is the hardest kind to notice, because the path under test is rarely the path in use.
  `MUX_HOOK_LAUNCHER` joined that set on 2026-09-02 for the same reason: `agent_launcher` assembles Codex's lifecycle hooks in the pane, where there is no `Config` to read, so the gated launcher the daemon wrote (`swe_mux/bundle_swap.py`) has to be published rather than recomputed.
  It is absent on a source install, which is not an omission - an interpreter in a virtualenv is renamed by nothing, so there is no swap window to gate and gating it would cost a shell process on every `PreToolUse`.
  Extension-registered native tools are the route if that surface is ever wanted.
- **`PI_CODING_AGENT_DIR` is shared between pi and oh-my-pi and is read by both descriptors.**
  Mirroring the CLI's own resolution is the job of a data-home resolver, so an exported value moves both harnesses exactly as it moves both CLIs.
  Overlap is survivable because a pi conversation binds from its extension's reported session file and a live transcript may only be claimed by one session.
  `PI_CONFIG_DIR` is an oh-my-pi addition and is deliberately not read for pi.
  Redirecting either harness to a mux-private agent directory is rejected: credentials, sessions, and the agent database live there, and per-pane redirection strands them.
- **opencode keeps conversations in SQLite, so it has no transcript to tail — but it does have one to read.**
  `~/.local/share/opencode/opencode.db` holds `session`, `message`, `part`, `permission`, and an ordered `event(aggregate_id, seq, type, data)` log keyed by session id.
  The store location follows the XDG base-directory spec on every platform: `_opencode_data_home` honours `XDG_DATA_HOME` (writing to `<XDG_DATA_HOME>/opencode`) so mux reads the database where the CLI actually wrote it, because a plain `~/.local/share/opencode` guess silently mis-locates it whenever XDG is redirected; `OPENCODE_DATA_DIR` stays the highest-precedence explicit override.
  The byte-offset transcript *tailer* has no referent here, so `transcript` is absent from `state_sources` and every path-returning method on the adapter answers `None`.
  Reading the conversation is a separate question, and the answer is `opencode_store`: it projects `message` and `part` rows into the same record stream the file-backed dialects produce, and the descriptor declares `transcript_dialect="opencode"` with `conversation_store_file="opencode.db"`.
  Every reader above that boundary (Transcript tab, copy-reply, read-aloud, history indexing and search, MCP `read_transcript`, observer slices, tool telemetry) is unchanged; they take a conversation reference of `(path | None, backend, native_id)` instead of a path, and `conversation_is_readable` replaced every `path.is_file()` gate.
  Selecting by session id is also what scopes a read to the root conversation: a subagent runs in its own `session` row carrying `parent_id`, so it is excluded by the `WHERE` clause rather than by a filter, which is the rule Claude enforces by hand with `isSidechain`.
  Its watermark is opencode's own `(time_updated, message_count)` and never a file stat: the database file's mtime describes every conversation at once, and Windows freezes an open file's mtime at creation, so neither could tell whether *this* conversation changed.
  Both halves are needed — `time_updated` alone misses a second message written inside the same millisecond, and the count alone misses a row edit, which is what a streamed assistant message completing is.
  Measurement needs no tailer either: opencode maintains running `cost` and `tokens_*` totals on the `session` row itself, so `measurement_source="database"` reads them with one indexed lookup at the turn boundary.
  No parse, no byte offsets, and no exposure to the Windows frozen-mtime hazard, because nothing here derives freshness from a timestamp.
  That is why opencode reaches `managed` without a transcript *file*: the tier derives from the two capability axes, and neither of them is "has a file".
  Retroactive discovery works for it too, by querying `session` rows rather than walking a tree (`discover_store_conversations`), and returns records with no `path` because the conversation id is the whole address.
  Root rows only: a subagent carries `parent_id`, which is the same rule Claude applies with `isSidechain` and Codex with `parent_thread_id`.
  The database is opened read-only against the live WAL, which neither blocks nor corrupts opencode's writer.
  `immutable` is deliberately not set — it would pin the snapshot and hide every update the session is still making.
  A missing row publishes nothing rather than zeroes, because a published zero is indistinguishable from a genuinely empty conversation.
  The `event(aggregate_id, seq, type, data)` table remains available as an ordered per-session log if state ever needs a second source; state currently comes from the plugin's hooks alone.
- **Each harness's context window comes from its own catalogue, never a neighbour's.**
  opencode caches the models.dev data at `~/.cache/opencode/models.json` (`limit.context`); pi ships its own under `@earendil-works/pi-ai`.
  They disagree on the same model: measured 2026-08-10, `openai/gpt-5.6-sol` is 1,050,000 tokens to opencode and 272,000 to pi.
  Each harness routes through its own provider stack, so its own view is the correct one for its sessions, and borrowing the other's would render context percentage wrong by roughly 4x.
  An unknown model reports no context at all rather than 0%, which renders as a fresh conversation rather than a missing reading.
- **opencode's plugin is added through `OPENCODE_CONFIG`, never `OPENCODE_CONFIG_DIR`.**
  opencode merges its configuration layers, and `OPENCODE_CONFIG` names one additional file, so a mux-owned JSON listing the plugin by absolute path adds the plugin while the user's global, project, and `.opencode/` layers keep loading.
  `OPENCODE_CONFIG_DIR` *replaces* the config directory, which would require mirroring the user's agents, commands, modes, plugins, and auth into an overlay and keeping that mirror honest — on Windows through directory junctions, whose teardown is a known hazard.
  Verified against opencode 1.18.16 (2026-08-10): a plugin named by absolute path in an `OPENCODE_CONFIG` file loads and receives the full event bus.
  A failure to materialize the config forfeits the plugin, never the pane.
- **opencode reports both halves of an approval** (`permission.updated` raises, `permission.replied` resolves), which is the discriminator Codex still lacks.
  Its one unambiguous root-completion signal is `session.idle`; `session.status` carries `busy`/`idle`/`retry`.
  The plugin assigns one synthetic root ID on the first `busy` status, reuses it across duplicate busy reports, and echoes it from `session.idle` or `session.error`.
  Abort, cancel, and interrupt-shaped error names normalize to `interrupted`; other errors normalize to `error`.
  Its live bus emits more types than the SDK's typed union (measured: `message.part.delta`, `plugin.added`, `catalog.updated`, `reference.updated`, `integration.updated`), so the plugin classifies known types and drops the rest rather than guessing.
- **agy (Antigravity CLI) is integrated through one per-session added directory, and nothing else.**
  Measured 2026-11-20 against 1.5.13.
  The adapter writes `<data_dir>/agy-sessions/<mux id>/workspace/.agents/` and passes it as `--add-dir`: agy runs the hooks in that `hooks.json` although the directory is not a trusted workspace, connects the MCP server in its `mcp_config.json`, and loads skills from it.
  The checkout, `~/.gemini/config/` and agy's `settings.json` are never written, and the directory goes to `<data_dir>/.trash/agy-sessions/` when the pane ends.
  Branching is the one write into agy's data home: the inherited transcript of a conversation agy has just forked for mux.
  `${VAR}` is not expanded in `mcp_config.json` (the header arrived as the literal `Bearer ${MUX_PROBE_TOKEN}`), so the per-session token is written into the file, owner-only, as for omp and opencode.
  The hook credentials sit in `hook-identity.json` one level above the workspace, outside what the model is pointed at; the cost of the route is that an added directory is a workspace the model is told about.
  The shell shim takes the same route (`MUX_AGY_SESSIONS_ROOT`), with its credentials inherited from the shell's `MUX_HOOK_*`.
- **agy's quota is read and its login is never managed** (`report-only-providers.md`): its descriptor sets `provider_account_management=False`, and its live login is listed as one read-only account beside the managed providers'.
- **agy's hooks run with the added directory as their working directory**, so the payload's `cwd` is mux's, not the agent's.
  `agy_hooks.normalize` drops it rather than translating it, because the ingress compares a hook's `cwd` with the session's and would refuse every rollover as `cwd_mismatch`.
  `SessionStart` fires with the first prompt rather than at launch, and again after `/new` carrying the new conversation's id, which is the rollover signal.
  `PreInvocation` fires once per model call; the first of a turn (`invocationNum == 0`) is the prompt.
  `PreToolUse` is never installed: agy reads a decision off that hook's stdout, and the `{}` every mux hook prints first denied the call.
- **agy reports approvals, and the turns an operator stops, only in-band.**
  It raises no hook for a permission dialog, and none for a turn ended by Esc, Ctrl+C or "No, cancel" (no `Stop` fires); a call refused with Esc is not even written to the transcript, its step index simply skipped.
  `AGY_CLI_OSC7501=on` makes it report its run state on the terminal instead, and that report is the evidence for both (`status-detection.md`, "In-band run state").
  A single Ctrl+C does interrupt a running agy turn (measured), so the universal interrupt key holds; a second one exits the CLI.
- **agy's transcript identifies a record by step and time, never by step alone.**
  `brain/<id>/.system_generated/logs/transcript_full.jsonl` is append-only, but steps the CLI never finished are skipped, and a rewind writes its new history under the old indexes below the records it replaces.
  So a measurement is counted once per record (`agy_records.record_key`), a synthesized call id includes the record's timestamp, and the Transcript view marks the replaced records abandoned the way it marks a Claude branch (`transcript-branches.md`).
  Tool calls carry no id, so a result answers the oldest unanswered call of the latest planner response, and a newer planner response retires calls left unanswered.
  A planner response ends the turn only when it has content and no call: one holding only reasoning is saved before a reply streams, and is followed by more of the turn or by an `ERROR_MESSAGE`.
  A tool result never opens a turn, because a refused call's result is written as the turn stops and is read after the in-band `idle` that closed it.
- **agy is branched through `session/fork` on `agy acp`, never by resuming or by writing a conversation.**
  `--conversation` reopens the same conversation, so a second pane on it would be a second writer, and `/fork` exists only inside the TUI.
  Measured 2026-12-18 on 1.6.0: the point travels in `_meta.jetbrains.air.fork.messageId` as `step-<n>`, any step of a turn keeps the whole turn, a misspelled field copies everything without an error, and a source that is open or mid-turn is undisturbed.
  The field is JetBrains' extension rather than part of the protocol, which is why the result is read back instead of trusted (`sessions.md`, `acp_fork`).
- **Codex is branched through `thread/fork` on `codex app-server`, and by `codex fork` only when it is too old for that.**
  Measured 2026-12-18 on 0.178.0, against copies of real conversations: `lastTurnId` names the turn to end at, an unknown id and a running turn are each refused by name, and a fork with no turn named keeps a running turn and marks it interrupted.
  The source file was byte-identical afterwards, including when it stopped in the middle of a tool call, and a fork took 0.7 to 2.1 seconds without calling a model.
  The app server writes no setting of its own: the copy carries the source's model and permission profile, and refuses when the profile no longer exists.
- **agy's directory and history come from its own index.**
  The transcript names no directory, but `conversation_summaries.db` lists each conversation's workspaces with the working directory last, behind any `--add-dir`, and marks a subagent's with `parent_conversation_id`; discovery reads it read-only and skips mux's own workspaces.
  Context windows are measured from what agy reports per model (every `gemini-` model 1,048,576, `claude-` 1,000,000, `gpt-oss-` 131,072), and `input_tokens` excludes the cached prefix, so context is input plus cache read.
- **A first turn on a self-minting harness reads as historical, and that is not a fault.**
  A harness that mints its own conversation id cannot be bound until it reports one, and by then it has usually written its header and often the whole first turn.
  Those records dispatch through the catch-up path, which publishes measurements but deliberately emits no events and does not count toward the parser statistics.
  So a freshly spawned pi pane reports `parser_status: watching` with `parser_events_seen: 0` while already showing correct tokens, cost, and model — measured 2026-08-10: turn one `watching`/0 with 2804 tokens, turn two `ready`/2 with 3064.
  Schema-drift detection is therefore live from the second turn onward, not the first.
  Reading the first turn alone makes a working session look broken, which is why it is written down rather than rediscovered.
- **Neither pi nor opencode declares `pty`.**
  The PTY rule table is backend-scoped and each harness's markers must be pinned to captured screens from the installed build; neither has been captured.
  A screen rule inferred from documentation is the marker-drift problem restated.
  opencode additionally holds the alternate screen, where a tail rule reads a repainted frame rather than a transcript.
- **`tui.raw_output_mode` is the CLI's to decide, not mux's.** It was previously forced to
  `true` alongside the screen-buffer default and is no longer set at all. Raw output suppresses
  Codex's rich transcript rendering, which cost panes their colour (measured 2026-08-05 over a
  512 KB replay window: 26 colour escapes against 6,353 in a Claude pane), their tool-output
  folding, and any visual break between working and answering. Nothing mux reads depends on it:
  the normal-screen prompt (`delivery-readiness.md`), scrollback holding real lines rather than
  repaints of one fixed screen, and xterm owning every scroll all follow from
  `tui.alternate_screen="never"` alone. Codex ships raw output off, so omitting it restores the
  CLI default and leaves `~/.codex/config.toml` in charge. `/raw` toggles it for one live
  session; `harness_args["codex"]` pins it for new ones.
- Hooks provide low-latency state changes. Native transcripts are authoritative fallbacks,
  including when an agent is launched outside a shim or an agent mode omits a hook. Source
  priority arbitrates conflicting evidence within one root turn and is released at the next
  root boundary, so a previously healthy hook cannot permanently suppress transcript fallback.
- A trusted Codex `SessionStart` hook normally establishes startup and conversation identity
  immediately. Hooks may be disabled or still awaiting trust, and Codex may not create its
  rollout until the first submitted turn, so a one-second quiet period after live PTY output
  remains the lowest-priority startup fallback. Any later hook/transcript evidence supersedes it.
- **A Codex rollout may be followed provisionally before its conversation is proven.** Identity
  comes from authenticated root hooks or verified root-process file ownership; filenames alone cannot separate
  our rollout from a `codex` started in the same cwd outside mux (`originator` betrays only the
  headless `codex exec`). But refusing to *read* the file until then meant a fresh pane had no
  transcript and no hook for its entire first turn, so its status could not move at all: measured
  live at 200 s of "ready · turn complete" with the rollout's own `task_started` written 4 s
  after spawn. The sole unclaimed candidate is therefore adopted **for state only** when the
  backend mints its own conversation id, the session is still unbound, and the file was *created*
  around this agent run's start — the last being the gate the earlier analysis lacked, since
  `recent_transcripts` filters on mtime, which any live outsider passes continuously.
- A provisional binding may move turn state, tool detail, and awaiting reasons, and nothing else.
  It may not rekey `native_session_id` (from the file's own `session_meta` or otherwise), write
  the history row, or publish tokens, context, model, or compaction evidence — all of which are
  durable claims that some work was *this* session's. It is also not mirrored into supervisor
  metadata, which a successor daemon would read as an established binding. The worst case for a
  wrong guess is a pane reading "working" while an unrelated codex runs: visible, self-correcting,
  and strictly more conservative for delivery than the "ready" it replaces.
- `SessionStart` normally prevents the provisional path by binding the conversation before the
  observer needs to guess.
  When lifecycle hooks are unavailable, a throttled worker checks the outermost Codex process's open rollout files and verifies the PTY process fingerprint, ancestry, CLI-root header, and unique ownership.
  This can bind a fresh branch or follow rewind before the first turn completes.
  Ambiguous handles, unavailable process evidence, nested CLIs, subagent headers, and transcripts claimed by live siblings cannot establish a binding.
  The `transcript_process_binding` event records accepted evidence; state-log exposes the probe outcome.
  `agent-turn-complete` remains the compatibility fallback.
  If the hook names the conversation the guess was already
  following, the binding is promoted (`transcript_binding_confirmed`) and the history row is
  finally written.
  What the guess read and withheld - the newest `turn_context` (model and effort), `thread_settings`, and cumulative `token_count` - is kept in the observer's state and applied at that moment (`observation.release_withheld_attribution`), because a confirmed observer keeps tailing past those records rather than re-reading them.
  This is not optional bookkeeping: Codex names the model only in `turn_context`, once per turn at its start, which is exactly the second a fresh pane spends provisional.
  Before 2026-12-19 the withheld record was dropped, and a one-turn worker reported `model: null` and `model_status: "pending"` for its whole life (17 of 30 Codex runs that day).
  The hold is dropped whenever the observer is aimed at a file again, so nothing read from one guess can be applied after a switch to another.
  If the hook names a different conversation, the guess is discarded
  (`transcript_binding_discarded`) and the observer re-derives by exact match, which exists from
  that moment on. Nothing durable was written under the guess, so the discard is complete.
  `GET /api/sessions/{sid}/state-log` reports `transcript_provisional`.
- Neither path may bind a **subagent thread**. Codex 0.149 runs subagents as separate
  conversations (`collaborationspawn_agent`: its own thread id, its own rollout, its own
  `agent-turn-complete`, all under the root's hook wiring), so the repair path's own signal is
  emitted by threads that are not this pane. A turn end therefore binds only what nothing
  contradicts: never a thread already seen as a subagent's `agent_id`, and never a conversation
  different from the one root-scoped hooks have been naming
  (`status-detection.md` § Subagent threads and conversation binding). With neither
  contradiction available - hooks disabled or untrusted, which is exactly when this path is the
  only signal - it binds as before.
- When even that guess is unavailable, the PTY screen drives the first turn on its own
  (`status-detection.md` § the unwitnessed session).
- **Every interactive PowerShell session re-asserts the shim directory at the front of PATH
  after the user's `$PROFILE` runs**, so profiles that rebuild PATH (registry refresh,
  version managers) cannot silently bypass shim promotion/demotion and hook injection. The
  guard is unconditional and independent of cwd-integration, which is an opt-in telemetry
  feature nobody would think to enable to keep agent detection working. Bundled with it, a
  `$PROFILE` doing `$env:PATH = [Environment]::GetEnvironmentVariable('Path','Machine') + …`
  cost the default profile every promotion, hook, status and title for the pane's whole life:
  `claude` resolved to the real CLI, so no promote arrived, no `--session-id`/`--settings`
  were injected, and the transcript fallback could not see a launch in a subdirectory either.
  PATH is rebuilt front-first rather than tested for membership, matching the invariant
  `create_agent_shims` establishes at spawn — one shim dir, in front. `-NoProfile` profiles
  are unaffected (nothing clobbers PATH) and a profile carrying its own `-Command`/`-File`
  cannot be wrapped, so it degrades silently; only explicitly requested cwd-integration still
  refuses such a profile outright. The detected cmd.exe profile currently uses `/Q` without
  `/D`, so registry AutoRun commands can still mutate PATH or command precedence before the
  prompt; it carries no equivalent guard. WSL cannot use Windows `.cmd` shims at all, so a
  WSL profile is `agent-bridge-unavailable` unless the distro-side bridge is installed and
  reachable (`wsl_bridge.py`, opt-in through `wsl_bridge_enabled`).
- **Shims are written in the host's executable-script format**: `.cmd` on Windows, a
  `#!/bin/sh` script that `exec`s the launcher on POSIX. The POSIX shim is deliberately
  extensionless, because `claude` is what the user types and what harness detection looks up
  - which is also why `is_mux_shim` gates on a per-host suffix rule. Accepting only
  `.cmd`/`.bat` there would make every POSIX shim read as a real CLI, so detection would
  report every harness installed and every launch would recurse into the shim.
- **A POSIX host must not launch a Windows agent, and under WSL it easily can.** The Windows
  install is on PATH through interop, so `which("claude.exe")` succeeds and resolves under
  `/mnt/`. Such an agent runs, and is wrong in every way that matters: it reports the
  wsl.localhost share as its working directory, writes its transcript into the Windows home
  where no Linux path points, and joins no Linux process group, so cleanup cannot reach it.
  Two rules prevent it - `harness.host_executable` drops the `.exe` off Windows, and
  `which_real` refuses any resolution `host_platform.is_windows_interop_path` recognizes.
- Transcript records that already existed when observation attaches (resume, promotion after
  first activity, retargeting) are historical: they still populate tokens/context/model and
  tool-name correlation but never emit events or drive state. After catch-up the session is
  ready, or working only when history ends in an open turn newer than one minute.
- Transcript truncation or replacement begins a new historical snapshot. This covers Claude
  cancel/revert: byte positions are reset against the replacement file, catch-up reconciles the
  current root state, and an empty replacement clears stale working/awaiting state.
- Claude local-command user records (`<command-...>`/`<local-command-...>`, `isMeta`) never
  begin a turn; a hook-started turn that produced no model activity is closed by its own
  command record. `[Request interrupted by user...]` records abort the turn and may reclaim
  state authority from hooks, which never deliver interrupt evidence. A provider-native
  completion can likewise close its active hook-started turn when the completion hook is missed.
- While a session is promoted, a rendered shell prompt (OSC 7) means the nested CLI exited;
  after a short post-promotion grace and a transcript-quiescence check the daemon demotes the
  session even when no shim demotion arrives. This fallback requires a cwd-integration shell.
- **An in-CLI conversation replacement is a new agent run, not a retarget.** `/clear` (Claude),
  `/new` (Codex), and a Claude pane whose conversation is parked into a background job
  mint a new native session id and a new transcript file under the same PTY,
  mux session, hook secret, and MCP token. The daemon *rolls the run*: it closes the outgoing
  one exactly as an agent exit does (final token/context figures, its own history row, its own
  transcript path, its own indexed messages), mints a fresh `agent_run_id`, bumps
  `agent_run_seq`, rebinds `native_session_id`, resets every provider measurement, and emits
  `agent_conversation_rolled`. `agent_lifecycle_id` rebinds only on *CLI-confirmed* rollovers
  (Claude); a heuristic transcript switch never moves it, so the anchor stays a trustworthy
  heal target for identity reconciliation. Queue items bound to the
  outgoing run strand; the auto-delivery grant lapses; Branch forks the live conversation.
  Nothing measured on the retired conversation carries forward.
- One trigger per backend, by evidence the backend can actually give. **Claude's own
  `SessionStart` hook** arrives over the session's loopback ingress with the session's own
  secret and names the conversation the CLI is now writing. A reported id is a rollover only
  once something is **bound** - asked through `conversation_unbound`, never by testing the
  id's shape, because a harness that mints its own conversation id carries the mux session
  id as a placeholder and mux session ids are UUIDs too; on an unbound session this is the
  bind path's job, not a rollover. A reported id that differs from
  the bound one is a rollover **only when it can be this PTY replacing its own
  conversation**: the ingress and the secret authenticate the *session*, not the process,
  and a nested `claude` launched by the session's own tool call inherits the hook wiring
  and speaks over the same channel. Two facts separate the two, and either refuses the roll
  (ledgered and emitted as `conversation_rollover_refused`): Claude's `source: "startup"` is a fresh
  process announcing itself - its in-place replacement reports `clear`/`resume`, while
  `compact` keeps the id and never reaches the comparison - and a hook `cwd` that is not
  the session's, because replacing a conversation cannot move the CLI's working directory.
  (Measured live 2026-07-31 before the guard: a session whose task spawned probe children
  rolled onto their conversations 14 times and spent most of its life showing their
  unanswerable "awaiting approval".) Once bound, the session's **state also listens only to
  its own conversation**: a hook naming any other conversation is ledgered
  (`foreign_conversation_hook_ignored`, counted in status health) and dropped without
  refreshing liveness — with one exception. The session's *spawn* conversation (its own mux
  id, minted via `--session-id`) speaking while the record is bound elsewhere is proof the
  identity was stolen, and it heals the binding back (`session_identity_reconciled`,
  trigger `own_conversation_hook`); the retired-conversation set guards the heal, so a
  stale hook spooled before a legitimate `/clear` can never un-clear it. This path
  is unaffected by sibling sessions. It is one of Claude's *two* rollover paths, and both are
  the CLI's own report of where it is now writing: the other is the `parkedJobId` its
  per-process state file publishes when a pane's conversation is parked into a background job
  no hook can speak for (`status-detection.md`). Adapters declare
  `reports_conversation_rollover` (and, separately, `assigns_conversation_id` — whether mux
  named the conversation at spawn, which decides whether the transcript is *derived* from the
  native id or has to be learned from the CLI's own authenticated hook), and for backends that do, the transcript-switch heuristic is
  never consulted (a guess from mtimes is the one mechanism that could latch onto a sibling's
  conversation in a shared cwd). **The transcript-switch watcher** remains enabled for Codex as
  a fallback when lifecycle hooks are disabled, untrusted, or unavailable: a quiet observed
  transcript plus a freshly written, unclaimed, PTY-corroborated replacement in the same run cwd.
- **Codex `startup` describes a new thread, not necessarily a new process.**
  The registry's `startup_rollover_proof="codex_process"` permits its authenticated `SessionStart` to replace a bound conversation when `codex_process_identity.py` proves that the emitting CLI is the outermost Codex process inside this pane's PTY ancestry.
  The hook helper captures the nearest Codex ancestor's PID and OS creation time in `mux_codex_process`; the daemon revalidates that fingerprint, every parent link's creation order, and the PTY root's recorded creation time.
  Another Codex ancestor identifies a nested CLI and refuses the replacement.
  A matching transcript header with `source: "cli"` is also required because native subagents can share the root's process.
  Missing, inaccessible, recycled, or ambiguous evidence never overrides the startup guard.
  Verification runs off the event loop and records `codex_conversation_identity_checked` with its verdict and reason in the durable event log and session state ledger.
  Live ingress and durable hook replay use the same resolver, so a replacement during daemon restart still retires the previous run and persists the successor's conversation and transcript for Resume.
  A delayed `startup` for a retired conversation cannot roll the pane backward.
  The hook helper's fingerprint names the CLI rather than the helper, so it remains verifiable after the helper has exited.
- For Codex, if the observed transcript goes quiet while another transcript for the same run
  cwd is being actively written and is not owned by another live session, observation
  retargets to it and re-enters historical catch-up as part of that rollover. "Quiet" is
  `_transcript_last_write_ts` here too, on both the followed file and on each same-backend
  sibling being cleared of having written the candidate. Read from the timestamp alone the
  precondition was not enforced at all on Windows, so the candidate search ran against an
  actively-written file and only the ownership evidence stood between that and adopting a
  sibling's conversation.
- When the conversation cannot be followed, observation **fails closed** rather than reporting a
  retired conversation as live. The evidence is a hook whose event *necessarily wrote root
  transcript records* — a prompt submitted, a tool run, a turn stopped
  (`_TRANSCRIPT_BACKED_HOOK_EVENTS`) — arriving after the followed transcript has been dead for
  `TRANSCRIPT_STALE_SECONDS`: the CLI ran a turn that landed nowhere we can see. Then
  `observation_stale_since` is set, the transcript loses its authority over hooks (state keeps
  moving), delivery hard-blocks on `transcript_stale`, observers refuse to read it, and the
  session is marked in the UI and the state log. Cleared by the next record read on any followed
  transcript, by the followed file growing again, or by a rollover.
- **A transcript that is missing rather than quiet is the same failure, and used to be
  invisible.** Claude derives a transcript's directory from the CLI's working directory, so
  entering a native worktree moves the file and the resolved path stops existing. There is then
  no timestamp to be quiet, and this guard returned early - "no reading" read as "no evidence" -
  leaving `parser_status` frozen at `ready` from its last successful read, which keeps hooks
  suppressed as redundant to a transcript that can no longer report anything (measured live
  2026-08-06: `idle` latched for four minutes on a session whose screen showed the working
  spinner and whose turn hooks were arriving 8 s apart). A missing followed file alongside a
  recent root turn hook now marks staleness with `reason: transcript_missing`. Without a turn
  hook it stays silent - the observer is aimed before the CLI creates the file, so "missing" on
  its own is an ordinary startup race. Two repairs for the Claude case run first: the
  `transcript_path` the CLI reports in its own hooks (`note_hook_transcript_path`), and failing
  that `_relocated_transcript_candidate` re-deriving the path from the cli-state file's live
  `cwd`. Either re-aims the observer at the same conversation, which is a **relocation, not a
  rollover** (`design/features/status-detection.md`).
- **`resolves_transcript_by_cwd` says whether a conversation's path can move at all.** True for
  Claude, whose transcripts live under `projects/<encoded cwd>/` so a cwd change relocates the
  file; false for Codex, whose rollouts live in a date tree addressed by thread id and never
  move. Only a `True` backend takes the hook-reported relocation path — for the others a
  differing reported path is a report about some other conversation. `locate_transcript(native
  id)` is the matching recovery: it finds a conversation's file without being told a cwd, which
  is what re-binds a moved session at spawn-discovery time and across a daemon restart. Claude
  probes each project slug for `<native id>.jsonl`; Codex answers from the same id-keyed lookup
  its `transcript_path` already performs.
- **`announces_pending_transcript` says whether `pending_transcript_path` can ever answer.**
  True only for omp, whose terminal breadcrumb names a replacement transcript before the file
  exists. The switch watcher asks only such adapters, because asking the others cost a worker
  hop per session every two seconds for a constant `None`; an adapter that does not declare
  the attribute is asked. `test_harness_adapter_matrix.py` requires every harness to declare
  it, and an adapter declaring `False` to really answer `None`.
- **"Dead" is measured by observed transcript evidence, never by the file's timestamp alone** (`_transcript_last_write_ts`).
  Windows does not keep a live file's last-write time current: measured 2026-08-06, every long-running Codex rollout on the machine reported an mtime frozen at the file's *creation*, 290 s to 3.5 h behind content that had grown to 5 MB, with every Win32 timestamp API returning that same frozen value.
  `st_size` stayed accurate, and Claude transcripts were unaffected in the same survey.
  The daemon dates live writes from its own tailer, which polls the size every 250 ms and stamps `Session.transcript_growth_ts` when bytes appear past its attach snapshot.
  It also retains `Session.transcript_record_ts`, the newest valid provider timestamp carried by a record in the followed file.
  The record timestamp closes the late-bind race where the first observer attaches after a complete turn is already present and therefore sees no post-attach growth.
  Replaying old bytes does not make the record timestamp fresh, so a new turn hook against an abandoned file still trips staleness.
  Trusting mtime alone made this guard fire on healthy Codex sessions roughly 90 s into their life, which is a **false-safe inversion**: the operator sees `idle · turn complete` everywhere while the prompt queue refuses to deliver and learns to click through the confirmation meant to stop them.
- Growth is tracked separately from record reads because it covers what reads cannot: a partial
  line, or one the parser rejects, is still proof the file is alive, and
  `_record_parser_observation` never fires for it. Bytes already present when the tailer
  attached are replay and are deliberately *not* growth — counting them would suppress
  staleness detection after every daemon restart, on exactly the sessions this guard exists
  for. The stamp describes one file and is discarded when the observer is re-aimed at another
  (`_aim_observer`), but **not** when it re-tails the same file after a fault.
- Retraction is evidence-based, not the negation of the staleness predicate.
  An inferred `transcript_stale` or `transcript_missing` claim is dropped when the followed transcript is written after the mark, or when a timestamped catch-up record corroborates the latest transcript-backed turn hook within the quiet window.
  A rollover refused because a live sibling owns the conversation and a CLI-reported rollover that could not be adopted are explicit mismatch claims.
  Those claims are never cleared by quiet or replayed content from the file the CLI abandoned.
- The set is matched against the **raw** hook event type, so it must retain Codex's turn notify
  (`agent-turn-complete`) and not only Claude's `Stop` or the normalized `turn_ended`, because it
  is the compatibility path when lifecycle hooks are absent. Claude reports its own rollovers,
  so its observation never needs to be inferred stale; while `agent-turn-complete` was missing
  from the set,
  `last_turn_hook_ts` was never dated and the fail-closed path was unreachable for it. Verified
  live: a Codex pane rolled by `/new` behind a busy same-cwd sibling kept reporting the
  abandoned conversation, with its retired token counts, as live and `idle` for 200 s.
- Which hooks count is the whole correctness of that rule, and "any hook" is wrong.
  `Notification:idle_prompt` fires roughly a minute *after* a turn ends to report that the agent
  is waiting, so it is guaranteed to arrive with no accompanying transcript activity — the exact
  shape being tested for. Keying on it marked every healthy idle agent in the fleet stale 90 s
  after its last turn (8 false positives across 4 sessions on the first live pass, zero true
  ones). Lifecycle hooks and the subagent hooks are excluded for the same reason: `SessionStart`
  carries no turn content, and sidechain records go to their own files, not the root transcript.
  Silence alone is never the trigger — an idle agent is also quiet — and PTY bytes are never the
  evidence, because a cleared screen is presentation, not identity.
- Initial observation and fallback detection apply the same live ownership rule: provider/native
  pairs and normalized transcript paths claimed by another live session are ineligible. Multiple
  unclaimed candidates remain ambiguous and do not promote; newest-file mtime is not ownership
  evidence.
- Normalized lifecycle events carry `scope=root|subagent`. Claude sidechains and Agent/Task
  tool lifecycles, Codex subagent records (a top-level `sub_agent_activity` payload through
  2026-08-06, an `item_completed` record carrying a `SubAgentActivity` item from 0.149
  onward - both read), and Codex child rollouts are child evidence;
  none can make the root idle or ready.
- Claude is working after user/tool activity, awaiting on permission/elicitation prompts,
  and ready after `Stop`, `turn_duration`, or a final text response whose
  `stop_reason` is `end_turn`.
- Codex is working from `task_started` through `task_complete`, and awaiting for
  execution, patch, or user-input approval requests. `turn_aborted` and
  `thread_rolled_back` both close the active root turn.
- Claude context usage is current input plus cache creation/read input divided by the
  model context window. Codex context usage is `last_token_usage.input_tokens` divided
  by `model_context_window`; cumulative session totals are retained as token counters
  but never displayed as current-window utilization.
- The Claude context window comes from `claude_models.claude_context_window`, one table
  shared by the live observer and the history reconciler. Unlisted models resolve by
  model *family*, longest prefix first. That fallback is load-bearing: a bare table
  lookup made an unrecognized model report a zero-token window, which renders as 0%
  context used — indistinguishable from a fresh conversation rather than obviously
  broken, and every session on a newly released model looked idle-fresh forever.
- The Codex model is read from `turn_context.payload.model`, per turn. `session_meta`
  carried it in an earlier CLI and no longer does, and `token_count`'s `info.model` is
  absent too, so a parser reading only those reported no model for any Codex session.
  Reading it per turn also picks up a mid-conversation model switch.
- Transcript cwd/time matching remains a fallback for non-shim or unusual launch paths.
  The primary promotion endpoint requires the unexposed per-session hook secret, so
  unrelated browser/tailnet clients cannot claim a terminal.
- The shim posts a matching authenticated demotion when the nested CLI exits. The PTY,
  pane, cwd, and scrollback remain intact, while backend/state/context immediately return
  to shell values and nested-agent detection resumes for the next launch. The shell-prompt
  fallback above covers exits whose shim demotion never arrives.
- Adapters own recent-transcript discovery and native-ID extraction. Codex matches the
  exact native ID when available and uses bounded cwd/time correlation only for new
  sessions whose CLI chooses the native ID internally. Daemon reattachment revalidates this
  observational metadata against immutable root identity before it can drive provider-specific
  status, tokens, context, history, resume, or frontend rendering.
- **A known conversation is located by name, never by recency.** `transcript_path(native_id)`
  answers from the rollout file name and confirms it against the file's own first record, so a
  resumed pane binds immediately; correlation stays the fallback for a pane whose id is still the
  placeholder mux one. Recency cannot serve a resume at all: `codex resume` appends to the
  rollout the thread already owns, so the file is older than the pane, and Windows leaves an open
  file's mtime frozen at creation while it grows (measured: a live 5 MB rollout reporting an mtime
  71 minutes behind its newest record). Resumed Codex panes were therefore unobserved for their
  whole life unless a written turn happened to refresh the mtime — no Transcript tab, no tokens,
  no context, and a history row that reported no native transcript.
- **A Codex thread can span several files, and an old one is compressed.** Measured on
  codex-cli 0.178.0 (2026-12-20): a resume can continue a thread in a new file,
  `rollout-<time>-<thread>_<segment>.jsonl`, whose `session_meta.id` is still the thread and whose
  `history_base` pins the file before it, named by its segment id from the third file on
  (`codex_history.rollout_ids`). `transcript_path(native_id)` therefore answers with the thread's
  *newest* file, which chains back through the rest, and the process proof accepts a segment name.
  Separately, Codex compresses a rollout nobody has written for a week to `.jsonl.zst` and removes
  the plain file, restoring it before a resume appends; every reader goes through
  `transcript_files`, so the conversation keeps its plain name, and discovery
  (`ConversationDiscovery.compressed_suffix`) finds it in either form. A compressed file is never
  a starting pane's transcript, so new-pane correlation still considers plain files only.
- A pane never starts out following a transcript a live pane already holds, whatever named or correlated evidence points at it.
  A Codex branch is resumed by the id its fork was given, so it is bound from the start. Only one made by the older `codex fork` starts with a placeholder identity, which its own hook or transcript discovery then binds to the fork's rollout.
- Claude project directories use the CLI's current non-alphanumeric-to-hyphen cwd encoding.
  Codex reads the active `CODEX_HOME` (falling back to `~/.codex`). Child rollouts with
  `parent_thread_id` are excluded from promotion and external-history reconciliation.
- Parser schema v2 publishes recognized/unknown counts and bounded signatures. Sustained
  unknown-record drift degrades semantic capability and forces delivery readiness unknown.
- Operational telemetry has provider-specific parser versions. It records explicit native
  tool calls/results, duration/error evidence, named skill invocations, and compactions;
  unsupported or unknown records remain coverage diagnostics rather than inferred events.

**Hook payloads are UTF-8 and must be decoded as UTF-8.** The shim reads the JSON body
from `sys.stdin.buffer` and decodes explicitly. `sys.stdin.read()` decodes with the
process locale encoding instead, which on Windows is the ANSI code page (cp1252) with
`errors="surrogateescape"` — so every non-ASCII character in every hook payload was
corrupted at ingress. `⚠️` (`E2 9A A0 EF B8 8F`) arrived as `â` `š` `\xa0` `ï` `¸` plus a
*lone surrogate* `\udc8f`, because 0x8F is one of the five bytes cp1252 leaves undefined.
Accents and curly quotes mojibaked silently; anything whose UTF-8 contains 0x81, 0x8D,
0x8F, 0x90 or 0x9D became unencodable and blew up somewhere else entirely — measured
2026-07-31, phone-pasted prompts left three sessions permanently nameless because the
titler's slice encode raised `UnicodeEncodeError` four layers downstream. Text crossing
this boundary is additionally scrubbed by `text_safety.utf8_safe`; see
`automation.md` for why the observer path treats that as a hard requirement.

## Key files

- Harness registry: `src/swe_mux/harness.py`
- Record readers: `src/swe_mux/transcript_view.py` (dialect dispatch, conversation reference), `src/swe_mux/opencode_store.py` (store-backed records)
- Generated browser seed: `frontend/src/harnessRegistrySeed.ts`, written by `packaging/generate_frontend_registry.py`
- Browser registry reader: `frontend/src/harnessRegistry.ts`
- Parity enforcement: `tests/test_harness_registry.py`, `tests/test_harness_name_literals.py`, `tests/test_detection_replay.py`, `tests/test_live_agent_conformance.py`
- Adapters: `src/swe_mux/adapters/` (pi: `adapters/pi.py`; opencode: `adapters/opencode.py`; agy: `adapters/agy.py`)
- agy hook translation, transcript records, and in-band run state: `src/swe_mux/agy_hooks.py`, `src/swe_mux/agy_records.py`, `src/swe_mux/terminal_status.py`
- Forking: `src/swe_mux/session_branch.py`, `src/swe_mux/conversation_fork.py`, `src/swe_mux/transcript_fork.py`, `src/swe_mux/codex_fork.py`, `src/swe_mux/agy_fork.py`, `src/swe_mux/acp_fork.py`, `src/swe_mux/fork_rpc.py`
- Injected lifecycle reporters: `src/swe_mux/assets/omp_mux_hook.ts`, `src/swe_mux/assets/pi_mux_hook.ts`, `src/swe_mux/assets/opencode_mux_plugin.js`
- Tailer/parsers: `src/swe_mux/observation.py`
- Hook command: `src/swe_mux/hook_client.py`
- Unicode boundary: `src/swe_mux/text_safety.py`
- CLI shims: `src/swe_mux/launchers.py`, `src/swe_mux/agent_launcher.py`
- Renderer pin and screen check: `src/swe_mux/spawn_contract.py` (`session_terminal_env`, `base_session_env`), `src/swe_mux/cli_startup.py` (`screen_check_due`), `tests/test_harness_screen_env.py`
- Promotion lifecycle: `src/swe_mux/session.py`
- Replay/readiness contract: `delivery-readiness.md`
