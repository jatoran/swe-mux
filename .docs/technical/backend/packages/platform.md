# Backend: platform seams

Index: `../packages.md`.
Plan: `../../../development/ROADMAP.md` Phase 10.
Findings: `../../../development/CROSS_PLATFORM_FINDINGS.md`.

The rule the seams exist to enforce: `host_platform.py` answers *which host this is* and nothing else, while whether a capability exists is answered by the module that owns it.
A capability can be absent on a supported platform, and conflating the two is how a port starts claiming parity it does not have.

Each entry lists what the module owns, then **Not:** what it deliberately does not.

## `host_platform.py`

The single vocabulary for which host this is: `IS_WINDOWS`/`IS_MACOS`/`IS_LINUX`/`IS_POSIX`, `platform_key`, `platform_label`.

**Not:** every capability question.

## `pty_backend.py`

The `PtyProcess` contract (`spawn`/`read`/`write`/`set_size`/`isalive`/`exit_status`/`interrupt_read`/`force_kill`/`close`), the unified `PtyError`, and the per-host factory.

**Not:** buffering, fanout, or scrollback, which are shared and owned by `pty_host.py`.

## `pty_backend_windows.py`

ConPTY allocation with the bounded pywinpty PyO3-panic retry, Windows argv quoting through `list2cmdline`, the OpenConsole/conhost helper binding and deterministic reaping, and `taskkill /T` teardown.

**Not:** anything shared; imported only on Windows.

## `pty_backend_posix.py`

`pty.fork` with a real controlling terminal, so Ctrl+C, SIGWINCH and `isatty` behave.
Nonblocking master reads with EIO as end-of-output, `TIOCSWINSZ` resize, waitpid exit codes normalized to 128+signal, and process-group kill.

It also owns the *handoff* to `posix_process_group.py`: `spawn` does not return until the child is out of the daemon's process group.
`setsid` runs in the child after the fork, so an unsynchronised `getpgid(child)` in the parent can still answer the daemon's own group - the one value `ProcessGroupReaper.assign` refuses - and the session then runs with no ownership and no guardian.
Measured 2026-08-27 in a Linux container against this exact path: idle, ownership was never refused; with every core pinned it was refused 21, 36 and 33 times out of 40, and zero times out of 40 in three runs with the wait in place.
The wait belongs to the parent because the child may not do anything but `chdir` and `execvpe` (a multi-threaded parent makes any allocation there a potential deadlock).

**Not:** anything shared; imported only on POSIX.

## `process_reaper.py`

The `ProcessReaper` ownership contract (`assign`/`process_ids`/`create_child`/`close`) and the per-host factory, plus `process_in_job` (the Windows answer, `None` on POSIX for "no such concept").

**Not:** the implementations themselves.
It exists so no caller imports `win_jobobj` directly, which is what made the package unimportable off Windows.

## `posix_process_group.py`

POSIX lifetime ownership by process group: refusing to own the daemon's *own* group, live group membership as the analogue of Job-object membership, and SIGTERM then a bounded wait then group SIGKILL.

**Not:** daemon-death cleanup (`posix_guardian.py`), or the Windows Job object (`win_jobobj.py`).
Also not *establishing* the group: `assign` states the precondition and refuses loudly when it does not hold, and `pty_backend_posix.py` is what makes it hold before calling.
Relaxing that refusal into a retry would put the retry in the module that must never guess, so it stays where the fork is.

## `posix_guardian.py`

The POSIX stand-in for `KILL_ON_JOB_CLOSE`: a separate process, started outside the group it watches, that kills the group when the daemon's pipe reaches EOF, and exits harmlessly on an explicit `release` (a deliberate restart).

**Not:** orderly shutdown while the daemon is alive, which is the reaper's job.

## `subprocess_flags.py`

Consoleless flags for daemon-owned Windows background commands, `reap_process_tree` (kill the descendants before reaping the child, because a Windows `cmd.exe` wrapper's real workers survive `process.kill()` and hold the pipes), and `popen_outside_job` breakaway spawn (with a plain-spawn fallback) for children that must outlive any inherited Job object.

**Not:** interactive ConPTY children.

## `bounded_subprocess.py`

The one runner for every daemon-owned *one-shot* subprocess: chunked head-and-tail bounded capture per stream with the truncation reported rather than hidden, and a timeout that returns `exit_code=None` instead of a zero.
It reaps the process tree on the timeout **and** on `CancelledError`, drains the pipes under a grace afterwards so an escaped descendant holding one cannot hang the caller, and rate-limits its timeout and cap warnings per label.

`run_bounded` raises `OSError` from the spawn rather than folding it into an outcome, because "install ccusage" and "could not start codex" are the callers' diagnostics to phrase.
It returns bytes and never decodes: `git cat-file blob` needs the bytes git stores, and `errors="replace"` would digest a repaired string.

The run executes on `_SpawnLoop`, an event loop on its own thread, because asyncio spawns synchronously on the loop that asks and a saturated disk held that call on the daemon's loop for 23.5 s (`runtime-rules.md`).
The caller's loop awaits a future; observers are marshalled back to it in order, the caller's context travels with the task, and cancelling the caller cancels the run there.
There are two lanes, each its own loop and thread: `LANE_BACKGROUND` for pollers and `LANE_INTERACTIVE` for a command a person is waiting on (`git_operations.py` mutations, `git_review.py` queries), because a spawn the kernel holds for a sweep blocks every spawn queued behind it on the same loop.
`stop_spawn_loop` stops both at daemon teardown and at interpreter exit.

Callers since 2026-09-02 also include `git_operations.py`, `git_review.py`, `git_projects.py`, `tailscale.py`, `windows_firewall.py`, and `meta_hooks.py`; the only raw `create_subprocess_exec` left in the daemon is the Codex app-server in `provider_accounts.py` and `mcp_tools.py`, which holds stdin open.
A query whose output would exceed its cap comes back refused (`git_review.GitResult.too_large`) rather than parsed clipped.

A caller that passes `containment` gets a run the OS holds back (`background_containment.py`): its resources are read every `CONTAINED_POLL_SECONDS` on the spawn loop and handed to `on_sample` on the caller's loop, `stall_seconds` stops it once nothing has moved for that long (`ProcessOutcome.stalled`, `exit_code=None`), and its final accounting comes back as `ProcessOutcome.resources`.
The stall window is the working bound for work that is slow by design; `timeout_seconds` stays the absolute ceiling.
A host that cannot measure the tree never reports a stall, it falls back to the ceiling.

Callers: `usage.py`, `provider_accounts.py`, `git_monitor.py`, and `worktree_exec.py` (whose pattern this is).
Migrating the first three closed three real gaps - `usage.py` buffered ccusage to completion through `communicate()` and only then compared it against its own 10 MiB limit, the other two had no cap at all, and none of the three reaped on cancellation despite all of them running inside supervised background loops.

**Not:** interpreting an exit status, decoding, long-lived or interactive stdio children (the Codex quota app-server in `provider_accounts.py` speaks JSON-RPC over a held stdin and stays hand-rolled), or ConPTY sessions.

## `background_containment.py`

Running a heavy daemon-owned batch command as background work the OS enforces, so it cannot starve the host (the 2026-10-31 ccusage freeze, `design/features/usage.md`).
`prepare_spawn` chooses how the child starts and `attach` takes it over; `ContainedRun.poll` reads cumulative CPU, bytes read and members, and `close` returns the final accounting and releases the tree.

- **Windows:** created suspended (`CREATE_SUSPENDED | IDLE_PRIORITY_CLASS`) and placed in a Job object before its first instruction.
  The job limits every member's class to idle, hard-caps the tree's CPU share (`ContainmentPolicy.cpu_percent`, default 25), dies on an unhandled exception instead of raising a WER dialog, and kills any surviving member when it closes.
  The root's I/O and memory priority are lowered to very low before it is resumed; children inherit both, and each poll lowers any member not yet seen.
  An affinity mask is not used because Rust's `available_parallelism` on Windows reads `GetSystemInfo` and ignores it, so it would not reduce a program's worker count.
- **macOS:** `taskpolicy -b`. **Linux:** `ionice -c 3 -t` and `nice -n 19` wrap the command, because both are per *thread* on Linux and a priority set after the program started its workers reaches only the main thread.
  Each wrapper is probed once (`<wrapper> true`) and dropped if it cannot run here, so a container that refuses `ioprio_set` does not fail the command it wraps.

A mechanism that could not be applied is a `degraded` reason on the run and a WARNING log line, never a refusal to run.
A failure to *resume* a suspended child raises after releasing the job, which ends the child, so nothing is ever left parked.

**Not:** a memory ceiling (it turns "slow" into "failed" for the run worth the most; callers bound memory by asking for less work), the session process-priority policy (`process_priority.py`), or the daemon-wide session reaper (`win_jobobj.py`, which belongs to the supervisor closure and must not change for this).

## `cli_version.py`

One `<cli> --version` probe: `which_real_cli` resolution, one subprocess per resolved executable per TTL, and a `CliVersion` carrying the exit code and the merged banner with no judgement about what it means.
`CliVersion.token` and `version_line` read the version from the CLI's own lines before any warning or error line, and only as a standalone dotted number, never one inside a word or a path segment: Codex warns about a missing `CODEX_HOME` before printing its version, and the first number in that warning was once reported as its version.

The two former implementations disagreed on timeout (6 s against 2 s), TTL (5 minutes against an hour), and resolution (`which_real` against none), so one binary could be probed twice in a request and answer differently.
What deliberately stays with each caller is the *presentation*: `harness.probe_cli_version` returns the version token, because `version_is_untested` compares it against a tested bound; `agent_environment.probe_cli_version` returns the CLI's own line and requires a zero exit, because it is shown to a person and used as part of an MCP catalog's cache key.

**Not:** deciding whether a version is supported (`harness.version_is_untested`), or running on the event loop - both call sites reach it through `asyncio.to_thread`.

## `path_identity.py`

"Same file?" and "inside?" answered per filesystem, in three tiers: equal lexical spellings settle it with no syscall at all, then device and inode from one `stat` per side, then NFC plus platform-correct case folding with a read-only per-directory case-sensitivity probe.
Containment is component-wise, so `project-old` is never inside `project`.

Every filesystem call it makes is bounded and remembered per *provider* - `\\server\share` or a drive on Windows, the first two components on POSIX.
A provider that has not returned quickly before runs under a watchdog thread and is abandoned at `PROBE_DEADLINE_SECONDS`; the negative result is then cached for `PROBE_BLOCK_SECONDS`, so one unreachable location costs one deadline rather than one block per comparison.
An abandoned probe raises `UnreachableLocation`, which is an `OSError` so the fallbacks already written for a deleted directory catch it, and the answer degrades from exact to lexical rather than becoming wrong.
This is not a micro-optimization: a single `os.path.exists` on `//wsl.localhost/<distro>` with the distro stopped was measured at 80.1 s, and `agent_environment` was paying it inside a request.
`same_path_lexically` exposes the first tier alone, for a caller that must not touch the filesystem at all.

**Not:** the code-graph and doc-debt storage key (`deterministic_consumers.normalize_target`), which is deliberately a platform-neutral repo-relative form.

## `secret_backends.py`

Where secrets rest per host: a Windows DPAPI file, macOS Keychain via `security`, Linux libsecret via `secret-tool`, an explicitly opt-in (`MUX_SECRET_STORE=file`) 0600 file that never claims to be encrypted, and a fail-closed `UnavailableBackend`.

**Not:** the environment override or the public status shape (`secret_store.py`).

## `secret_cipher_windows.py`

DPAPI protect and unprotect, isolated so `ctypes.wintypes` is imported nowhere else.

**Not:** anything not Windows.

## `posix_firewall.py`

The POSIX answer to "can a peer reach this daemon": a bounded TCP reachability probe, which host firewall front-end is installed (`ufw`/`firewall-cmd`/`nft`/`iptables`), and the exact command that would open the port - as advice, never executed, because opening a port needs root and is the user's decision.
With the terminal gateway enabled it probes the gateway's port too (`gateway_port`), and the advice names whichever port failed.

**Not:** reading firewall rules, since there is no single POSIX firewall to read and a probe is both simpler and better evidence; and any mutation at all.

## `wsl_bridge.py`

The distro-side half of a native WSL agent.

- Discovery that runs *inside* the distribution and refuses `/mnt` interop binaries.
- `wslpath` translation both ways.
- The host address a distro actually reaches the daemon on, parsed from `/proc/net/route` rather than from a shelled-out pipeline.
- Reachability probing that names the firewall.
- Materialization of a dependency-free stdlib bridge script plus per-harness shims under `~/.mux-bridge/`.

Its failure mode is silence by construction - a bridged agent that cannot reach the daemon runs perfectly and simply never reports - so any change must keep the reachability probe and the `reasons` it produces, and must never let "not checked" render as available.

**`wsl_available()` is a registry read, not a PATH lookup, and both halves of that matter.**
Windows 11 ships `C:\Windows\System32\wsl.exe` whether or not the subsystem is installed, so `shutil.which("wsl.exe")` is a *guaranteed* false positive there - which is what made a machine with no WSL pay a blocked-then-tree-killed 8s probe on every 30s status cycle, forever, for a feature it had not asked for (2026-08-30).
Availability now also requires one of three registry markers (`Lxss` per-user, or the `LxssManager` / `WslService` service keys), so a host without the subsystem spawns nothing at all.
The second half is `stdin`: `_run_wsl` passes `DEVNULL` rather than inheriting.
The daemon spawns windowless (`background_creation_flags`), so an inherited handle to a console it does not own is what the stub blocked on - the same command with a console attached returns instantly.
Both gates apply to `profiles._wsl_distros` too, which is the other place that spawns `wsl.exe`.
The answer is cached and `clear_status_cache()` drops it, so installing WSL and pressing re-scan is visible without a restart.

**Not:** the listener itself (`__main__`/`tailscale`), the firewall rule (`windows_firewall`), or the capability label (`profiles.derive_capabilities`, which is pure and takes the answer as an argument).

## Verifying a platform change

Verify on both hosts, not one.
`tools/linux_container_verify.sh` runs the suite on Linux from a Windows host with only Docker.
`.worktree-verify` runs the two `--platform` mypy passes, so each host's implementation is typechecked wherever the gate runs.
