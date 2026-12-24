# Interfaces

All JSON APIs are rooted at `/api`. PTY and event streams use `/pty/{session_id}` and
`/events` WebSockets.

## UI language

`Config.ui_language` accepts `""`, `en`, or `zh-Hans` through the ordinary configuration API.
Explicit selection is shared through `configuration_changed`.
Without a saved selection, HTTP presentation negotiates a supported locale from `Accept-Language`.
JSON responses identify their presentation language and vary by that request header.
Localized conditional responses include the locale in their validator.

`POST /api/diagnostics/localization` accepts at most twenty content-free events containing operation, locale, optional message id, and a bounded reason.
Malformed batches are rejected before any event is logged.
See [UI localization](features/localization.md).

## Onboarding

- `GET /api/onboarding`: durable setup, tour, and task progress, shared by clients.
- `PATCH /api/onboarding`: requires the current `revision`; accepts closed progress fields and optional `action: restart | reuse | fresh`.
  A stale revision returns 409 with current state; invalid fields return 422.
  Fresh preferences are backed up before reset and preserve Projects, history, credentials, and connection identity.
- `GET /api/onboarding/projects?harnesses=claude,codex`: bounded native-history project candidates, without registration or transcript import.
  Setup starts one request per selected harness in the background and merges results as they arrive.
  Each request reads up to 300 recent transcripts per harness, resolves at most 200 folders, and has a 15-second deadline.
- `POST /api/onboarding/models/configure`: requires the current config `revision` plus `cheap` and `regular` model ids.
  Updates the pair and default feature pins while preserving explicit feature overrides.
- `POST /api/onboarding/models/verify`: explicitly tests the configured structured-output and tool-call roles, executes no tool, and records a configuration-bound proof only after success.
- `POST /api/onboarding/features/activate`: accepts `features` from `automations`, `summaries`, and `assistant`, plus optional boolean `automation_enabled` and `scan_timeline_enabled` overrides.
  Requires current model verification and changes only the requested feature settings and required inherited dependencies.
  Fleet access, delivery authority, and unrelated configuration remain intact.
- `onboarding_changed`: broadcasts progress revision and action; clients refetch the canonical record.

Design and invariants: `features/first-run.md`.

## Error shapes every route shares

`error_middleware` translates the typed failures below before any handler-specific
code runs, so these statuses hold for every route unless a section says otherwise.

| Raised | Status | Body |
|---|---|---|
| `errors.NotFound` | 404 | `{error: "no such <kind>", code: "not_found", kind}` |
| `ValueError` | 400 | `{error}` |
| `SupervisorUnavailable` | 503 | `{error, code: "supervisor_unreachable"}` |
| `errors.TelemetryUnavailable` | 503 | `{error, code: "telemetry_unavailable"}`: the canonical telemetry ledgers live in the worker process and it has not answered within 10 s; retry (`design/features/worker-process.md`) |
| `TimeoutError` | 504 | `{error, code: "timeout"}` |
| anything else, including a bare `KeyError` or `TypeError` | 500 | `{error: "internal server error"}` |

### Deliberate refusals and accidental ones are no longer the same answer

A bare `KeyError` used to be a 404 and a `TypeError` a 400.
The 404 was a real convention - some forty call sites raise one to mean "this id names nothing" - but a `KeyError` is also what a handler raises when it reads a key nobody wrote, and a `TypeError` is what it raises when it calls something with the wrong arguments.
Reported as client errors, those bugs got a confident status, no log line and no traceback.

The deliberate half is now `errors.NotFound`, a `KeyError` subclass (so existing `except KeyError` catch sites still catch it), carrying a `kind` and the key that missed.
The `kind` is in the body; **the key is not**.
Echoing it back made a 404 a reflection of arbitrary request text and told the caller nothing it had not just sent; it goes to `daemon.log` at debug with the method, the path and the request id instead.
Route-level validation that wants a 400 raises `ValueError`, which is the only one of the two a caller can act on.

### Every response carries `X-Request-ID`

A well-formed inbound `X-Request-ID` (≤64 chars of `A-Za-z0-9._:-`) is adopted so a caller keeps one id across the boundary; anything else is replaced with a fresh one.
The header is on every answer, including the two refusals that never reach a handler (`unsupported Host`, `daemon_starting`), and the same id is on every `daemon.log` line emitted while the request runs - and on the background tasks and threads it starts, which is the slow half of a request and the part an incident is usually about.
`access.log` carries it as a trailing `request_id=` field, so a request line joins the lines it caused.

Two of the rows above are older but still recent.
`SupervisorUnavailable` subclasses `RuntimeError` and `TimeoutError` subclasses
`OSError`, so both used to reach the generic clause and answer `500 internal
server error` with the reason left in `daemon.log`.
The case that made it matter is `POST /api/sessions`: when the supervisor socket
dies mid-spawn and the supervisor process is still alive, the daemon deliberately
fails the spawn rather than falling back in-process (a fallback there is a coin
flip on two agents in one workspace), and the operator - the only person who can
act on it, by restarting the daemon - was told nothing.
Nothing is created on either path, and both are retryable.

## Desktop lifecycle control

```text
GET  /health
POST /desktop/shutdown   Authorization: Bearer DESKTOP_CONTROL_TOKEN
```

`GET /health` is **liveness and readiness in one answer**, from the moment the socket opens.
The daemon binds its listeners before it builds its runtime, so this endpoint answers throughout
a start that used to refuse connections outright. While the runtime is building it returns
**HTTP 503** with `{ok: false, status: "starting", phase, phase_seconds, elapsed_seconds,
phases: [{name, seconds}]}` — the phase in flight and the ones already finished — and every other
route is refused with the same body plus `code: "daemon_starting"` and a `Retry-After` header.
A build that fails answers `status: "failed"` with `error` for the moment before the daemon stops,
so a probe reads a reason rather than an indefinite stall.
`ok` and the status code move together and both stay false until the runtime exists: the tray, the
redeploy wait, and the browser's post-restart reload each read one or the other as "not up yet",
and a 200 here would have all three declare a daemon usable that cannot answer a single request.
The ready answer carries the same `status`/`phases` block, so one consumer reads one shape either
way and the phase breakdown of the finished start stays readable without opening a log.

Ready, it remains ordinary local/tailnet diagnostics; it also reports `supervisor: bool`
(whether the daemon is attached to the PTY supervisor), `supervisor_state`
(`connected | lost | absent`), `supervisor_pid`, and `supervisor_unadopted`. `lost` is
deliberately distinct from `absent`: the supervisor process is alive and still holds live
sessions, this daemon just cannot reach them — reporting that as "no supervisor" hides
sessions that are running and unkillable from here. `supervisor_pid` names which process
that is, as the daemon knows it rather than as the supervisor's own discovery file claims,
and is `null` whenever no supervisor was reached; `lost` is the state it exists for, because
"alive and unreachable" is only actionable if you can say which process it is about. `supervisor_unadopted` counts supervised sessions this daemon
could not rebuild (snapshot drift, a crash inside the spawn-meta window); they keep running
with no UI handle, so the count must be visible rather than only a log line.
It also reports `session_recovery: bool`, `cold_sessions`, and `inactive_sessions`.
`session_recovery` is whether unexpected-loss restoration is enabled.
`cold_sessions` counts sessions rebuilt because their processes died with a daemon that never recorded how they ended (`features/session-recovery.md`).
A non-zero cold count is the signal that something took the whole app down, which no other field says.
`inactive_sessions` counts intentional Stand down rows with no process.
`terminal_transport` says which process a browser opens terminals on (`features/terminal-gateway.md`): `{transport: "gateway", state, port}` while a terminal gateway carries this daemon's supervised terminals - whenever the daemon is connected to one, and also through a lost control connection to one still running that holds them, when `state` reads `backoff` - and otherwise `{transport: "daemon", state, port: null, reason?}`, where `state` is `disabled` (`terminal_gateway_enabled` off), `unavailable` (no PTY supervisor, so nothing for a gateway to carry), `stopped`, `starting` or `backoff`, and `reason` is why when there is one.
In-process and cold sessions stay on the daemon whatever this says; the gateway sends their browsers back with 4010.
Shutdown exists only when the daemon
was launched with desktop control, accepts IP-loopback peers only, compares the generated token
in constant time, and returns `202 {status: "shutting_down", mode}`. An optional JSON body
`{mode: "quit"|"restart"}` (default `quit`) carries shutdown intent: `quit` reaps every session
(including PTY-supervisor sessions); `restart` detaches so supervised sessions survive for the
next daemon to reattach. The token lives under the daemon data directory and never enters
browser state or the tailnet API. Standalone `muxd` returns 404.

## Runtime log level

```text
GET  /api/debug/log-level
POST /api/debug/log-level  {level: "DEBUG"|"INFO"|"WARNING"|"ERROR"}
```

Runtime verbosity toggle for the daemon's root logger (console + rotating
`<data_dir>/daemon.log`), applied live without a restart; returns
`{level}` (POST normalizes case, `400` on an unknown level). The `log_level`
config field is the startup default and is also applied live when the config
file changes; this endpoint deliberately does not persist. The aiohttp request
log is isolated in `<data_dir>/access.log` and unaffected by the level.
Settings → Maintenance → **Logging** edits the persisted `log_level` through the ordinary
`PATCH /api/config` transaction rather than through this endpoint, so a level chosen there
survives a restart; it sits beside the diagnostics bundle because that bundle carries the log
it decides the contents of, which makes "set DEBUG, reproduce, export" one pass.

## Release update check

```text
GET  /api/update
POST /api/update/check     (X-Mux-User-Gesture: update-check)
POST /api/update/dismiss   {version: str}
```

Whether a newer swe-mux release exists. **Detection and presentation only**:
nothing on these three routes downloads an artifact, verifies a hash, or installs
anything. Installing is a separate, explicit act on a separate route
(`/api/update/install`, below).

The daemon fetches `https://swemux.dev/version.json` - the manifest
`.github/workflows/release.yml` writes and documents as a published interface -
at most once a day, from a supervised background loop
(`update_check.py`, `/api/diagnostics/background` names it `update-check`).
**This is the only outbound request swe-mux makes on its own behalf**, which is
what keeps the README's no-telemetry claim true rather than approximately true:
it is a plain `GET` of one file that is byte-identical for every install, with no
query string, no custom header, no cookie jar (`DummyCookieJar`, so a
`Set-Cookie` from the site cannot become an install id on the next day's
request), and no body. `update_check_enabled` (Settings → Maintenance →
**swe-mux version**, on by default) gates it, and off means *no request is
made*, under any caller including the explicit one below.

The interval is enforced against a wall-clock timestamp persisted in
`<data_dir>/update-check.json`, so a daemon restarting in a loop still makes at
most one request a day; a timestamp dated in the *future* (a clock wound back) is
treated as due, because one extra request is the recoverable side of that trade
and the other reading would stop checking until wall time caught up. The loop
takes its first look 60s after the runtime is built, so a start is never
accompanied by a network call.

`GET` never reaches the network. It reports what the last check found - so
mounting the banner, refreshing a phone, or polling this endpoint costs nothing
and can never be the reason a request hangs - and returns
`{enabled, status, current_version, checked_at, next_check_at, interval_seconds,
update_available, latest, dismissed[], banner, manifest_url}`. `latest` is
`{version, tag, published, changelog, source}` or `null`, where `source` is
`manifest` or `github`.
`current_version` is carried on every answer including the `unavailable` one a
daemon built without a checker returns, because which build this is does not
depend on the update check existing and Settings → Maintenance → **swe-mux
version** states it outright rather than leaving it to be inferred from the
check's verdict.

`status` is the daemon's own word and is never collapsed into a boolean, because
`never_checked` ("we have not looked") and `unreachable`/`malformed`/
`unsupported_schema`/`incomparable` ("we looked and could not tell") are
different facts that would otherwise render identically: `ok`, `never_checked`,
`disabled`, `unreachable` (offline, DNS, a non-200), `malformed` (HTML from a
captive portal, or JSON that is not a manifest), `unsupported_schema` (a
`schema` this build has never heard of), `incomparable` (the fetch and the
schema were fine and the version string was not one), and `unavailable` (a
runtime with no checker, answered as a quiet 200 rather than a 404 so a passive
banner never has to render an HTTP error). **Every one of them is a logged
non-event**: nothing here raises on a UI path.

`schema` is honoured rather than assumed. An unrecognized value degrades to
"cannot tell" **before any field is read** - a future manifest may repurpose
`version`, and a build installed today will still be reading this file in three
years and cannot be asked to change first. `artifacts` is parsed but is neither
persisted in `<data_dir>/update-check.json` nor returned by `GET /api/update`: a
hash is worth something only at the moment bytes are measured against it, and the
release workflow re-uploads with `--clobber`, so a hash cached yesterday is a
claim about a file that may since have been replaced. The updater re-fetches the
manifest at install time and reads the artifacts from *that* response.

When the manifest produces no answer - for *any* reason, not only an unreachable
one - the check falls back to `https://api.github.com/repos/jatoran/swe-mux/releases/latest`
(60 requests/hour unauthenticated is ample for a daily check). It sends only
`Accept: application/vnd.github+json`, which is content negotiation rather than
identification. A fallback that also fails leaves the *manifest's* reason in
place, because that is the one an operator can act on, and the answer is never
worse than `unknown`.

The comparison is PEP 440, not a string compare: `0.10.0` is newer than `0.9.0`,
`0.1.0` is not newer than itself, `1.0` and `1.0.0` are one version, a `v` prefix
is stripped, a local segment is ignored, and a prerelease sorts below its own
release (`1.0.0rc1 < 1.0.0`) while still being newer than the release before it.
An unparseable version on either side answers "cannot tell" rather than "older".
`update_check.parse_version`/`is_newer` are pure and are where this is pinned.

`POST /api/update/check` is the only handler that may reach the network, and it
requires the explicit-action header for the same reason the firewall repair and
mobile-voice endpoints do - nothing a background poll or a stray reload can
trigger should be able to make this request. It skips the interval, never the
switch: with the check disabled it returns `409 update_check_disabled` (naming
the setting) and makes no request.

`POST /api/update/dismiss` records one declined version. Per version, so
declining `0.2.0` does not hide `0.3.0` a month later - that difference is the
whole distinction between dismissing an update and turning the feature off - and
stored beside the daemon's state rather than in a browser, because the *install*
is what gets updated and declining on the desktop must not leave the phone
nagging about the same release.

The surface is one dismissible strip in the app shell's banner row
(`UpdateBanner.tsx`, `.release-update-banner`), carrying the version and a link
to the release notes. It is a row of chrome rather than an overlay, so it cannot
cover a terminal or arrive on top of a turn; `role="status"` with
`aria-live="polite"` is the same promise for a screen reader. It is **not** the
`.ui-update-banner` strip beside it, which says this browser tab is behind the
daemon it is already talking to and reloads itself.

## Desktop integration (what a PyPI install can add later)

```text
GET  /api/desktop/integration
POST /api/desktop/integration/shortcuts   {remove?: bool, slots?: ["start-menu"|"desktop"|"startup"]}
POST /api/desktop/link-handoffs                      {session_id} -> {attempt: true, handoff_id, url}
                                                                   | {attempt: false, reason}
GET  /api/desktop/link-handoffs/{handoff_id}         -> {handoff_id, session_id, state: "pending"|"opened", found}
                                                        | 404 {state: "unknown"}
POST /api/desktop/link-handoffs/{handoff_id}/opened  {found: bool} -> the same record | 404
```

**Session-link hand-offs** (`design/features/desktop-shell.md` § Session links).
A Windows browser tab that a session link opened asks whether to hand the link to the desktop
app; `reason` is `unsupported` (not Windows), `other_device` (the client is not this machine,
judged from the forwarded peer behind Tailscale Serve), or `not_installed` (no `swe-mux://`
registration naming an executable that exists). `url` is the `swe-mux://open?session=&handoff=`
link the tab launches. The desktop page that takes the link reports `opened`, and the tab closes
on seeing it. A malformed `session_id` is a 400; an unknown or expired hand-off is a 404 the tab
reads as "stay". Records are in memory, 600 s, 64 at most.

ROADMAP Phase 24 (`design/features/desktop-shell.md`, `routes/desktop_integration.py`).
The status reports both halves from one answer: per-slot shortcut presence, and whether this
environment can import the tray - `{importable, missing, frozen, install_kind,
reinstall_command}`, with the command empty when nothing is wrong and empty for a frozen bundle
even when something is, because there is no installer there to re-run.
Off Windows the status is `{supported: false}` and the POST answers 400 - the surface is
absent, never failing.
The shortcuts POST runs `shortcuts.apply_shortcuts` in a thread and returns its report.
`slots` names what to write and is validated at the edge (an unknown name is a 400, not a
string reaching a rendered PowerShell script); an absent `slots` means the historical default of
Start Menu + Desktop, so a client from before the field keeps working. **Removal ignores `slots`
entirely** and always addresses all three, because undo has to reach a run-at-login entry from an
earlier run that the caller has since forgotten about.
`POST /api/desktop/integration/shell/download` existed until 2026-08-30 and is gone: it acquired
a pinned wheel closure for an install that lacked the `desktop` extra, and there is no such
install now that `pystray`/`pywebview` are base dependencies.
The `startup` slot became writable in the same change - this surface always reported it and could
remove it, while the only way to turn it *on* was the tray menu (unreachable from a phone) or a
CLI flag.

## Release install (the in-app updater)

```text
POST /api/update/plan      {version: str}   (X-Mux-User-Gesture: update-plan)
GET  /api/update/install
POST /api/update/install   {version: str, accept_supervisor_update?: bool,
                            with_supervisor_update?: bool}
                                            (X-Mux-User-Gesture: update-install)
```

Downloads a named release, verifies its SHA-256 against the published manifest,
and hands the archive to the staged swap (`bundle_apply.py`,
`design/features/desktop-shell.md`), run by a copy of the console client the
archive itself carries (`swemux update-apply`) - so an installed copy needs no
source checkout and no `uv`.
The swap is the one a local redeploy performs: sessions survive because the PTY
supervisor owns them, a failure leaves the running app untouched, and a bundle
that never turns healthy is rolled back to `<name>.prev`.

`POST /api/update/plan` is the confirm dialog's content, answered **before any
download**: it fetches the manifest and the release's two small hashed sidecars
(`.files.json`, `.bundle.json`) and returns `{version, current_version,
changelog, published, install_kind, managed, install_root, artifact, installer,
supervisor, mode, reaps_sessions, consent, consent_reason,
supervisor_update_available, delta, archive_cached, live_sessions}`.
`mode` is `swap` (the app is replaced around live sessions) or `replace` (every
session ends and the PTY supervisor bundle is replaced too); `supervisor` carries
the running and incoming protocol numbers, the running and incoming supervisor
revisions (`running_revision` is 0 for a supervisor that predates them,
`incoming_revision` is null when not read), `update_available`, `known` (false
when the release published no metadata sidecar, in which case the install decides
after the download and stops to ask), and the sentence the dialog shows.
`supervisor_update_available` is true when the release carries a newer supervisor
revision that speaks the running protocol: the plan stays `swap`, nothing is
refused, and the newer supervisor is installed only by a request carrying
`with_supervisor_update` (below). A daemon that predates revisions omits the
field.
`managed` is `checkout`, `installer`, or `portable` for a frozen install, and
decides only what happens *after* a successful swap: an installer install gets
its Add/Remove Programs entry brought up to the new version.
The refusals that need no archive - a source install, a manifest that moved, no
artifact for this platform - are answered as `409` with the same words the
install would use.

`GET /api/update/install` reads state and nothing else - it is polled while a
download runs, so it makes no request, touches no archive, and inspects no
bundle. It returns `{install_kind, managed, swappable, bundle_root,
install_root, upgrade_command, platform, artifact_name, current_version, running,
phase, reason, message, version, artifact, archive, bytes_downloaded,
bytes_total, started_at, finished_at, install_id, events[], delta, mode,
accepted_supervisor_update, with_supervisor_update, consent, applier}`.
`phase` is `idle | downloading | verifying | inspecting | preparing | handed_off
| refused | failed`, and the state is durable in `<data_dir>/update-install.json`
because **the daemon does not survive its own swap** - a record that lived only
in memory would be gone exactly when someone wanted to know what happened.
A phase left mid-flight by a restart reads back as `failed`, never as still
running: nothing is transferring, because the process that was is gone.

`POST /api/update/install` needs two things, and they answer different questions.
The **gesture header** is the same promise the manual check makes - nothing a
background poll or a stray reload can trigger reaches the network on the daemon's
behalf, and this one also replaces the application. The **named version** is
consent about a specific release: the manifest moves, and "install whatever is
latest" is not what a person pressing a button labelled with a version number
agreed to, so a manifest that has moved on is `409 version_mismatch`.
It returns `202` with the snapshot once the attempt starts, and every refusal
that needs no network is answered as `409` to *this* request rather than left for
a poll to discover.
The moment the applier is spawned the daemon broadcasts `daemon_redeploy_started`
with `kind: "update"` and `mode`, exactly as `POST /api/daemon/redeploy` does for
a rebuild, so every client shows the same progress chip.

A third field, `accept_supervisor_update`, is consent about **cost**. Updating
the PTY supervisor reaps every live session, so a release whose daemon speaks a
different supervisor protocol - or an install whose supervisor is running from
inside the app bundle, or has none - cannot be installed around the sessions.
Such a release is refused with `consent: "supervisor_update"` on the answer, and
the same request carrying `accept_supervisor_update: true` proceeds in
**replace** mode: quit intent (every session ends), then the app *and* the
supervisor bundle the archive carries are swapped. The flag is permission rather
than instruction: a release that can be installed around the sessions is,
whatever the flag says. The comparison is `!=` rather than `>` (the supervisor's
`hello` refuses any mismatch, so a downgrade strands the fleet exactly as a bump
does) and it is the protocol rather than a source hash
(`build_desktop.supervisor_source_hash()` mixes in the build machine's own
package versions, so hashes never match across a release). An archive whose
`bundle.json` is missing or unreadable is refused too: "cannot tell whether this
reaps your sessions" is not a case to guess at.

A fourth field, `with_supervisor_update`, is an **instruction** where
`accept_supervisor_update` is a permission: install the newer supervisor a
compatible release carries (`supervisor_update_available` on the plan) as well,
in replace mode, ending every session. It implies the consent, because it names
the same cost, so the request needs only the one word. It changes nothing for a
release with no newer revision, and it is a separate word so that a caller that
always sends the permission is never handed a reap it did not ask for.
`bundle.json`'s `supervisor_revision` is optional (absent reads as 0, a release
built before revisions) and a present value that is not a non-negative integer
makes the metadata malformed rather than guessed.

`reason` is a closed set, and each word is a different thing an operator can do:
`source_install` (a `uv tool install`/wheel has no bundle to swap; the reply
carries the exact upgrade command for how this copy was installed),
`update_check_disabled`, `in_progress`, `no_applier` (neither the release nor
the install carries the console client that performs the swap - a portable
archive unpacked without its siblings, installing a pre-2026-09-05 release),
`unreachable`, `malformed`, `unsupported_schema`, `no_artifact` (this release
publishes no bundle named for this platform - also the answer when the GitHub
fallback found the release, since it carries no hashes), `version_mismatch`,
`not_newer`, `truncated` (the server declared more bytes than it sent - a
network event worth retrying), `hash_mismatch` (a complete body that is not the
released file - never retried into success), `oversized`, `download_failed`,
`archive_invalid` (an absolute path, a `..` segment, or a top-level entry that
is none of `swe-mux/`, `swe-mux-supervisor/`, `swe-mux-cli/`),
`bundle_metadata_missing`, and the three consent refusals `no_supervisor`,
`supervisor_unknown`, `supervisor_in_bundle`, and `supervisor_update_required`.

Nothing is staged before the digest matches. The download streams to a `.part`
file while it is hashed, and only a matching digest promotes it to a name the
swap can see, so a partial or substituted download is not a file the swap can
find. A verified archive is kept (two at a time, under `<data_dir>/updates/`) and
reused rather than re-fetched, which is the only resume worth having - and the
reason a refusal for want of consent costs nothing to retry with it; a file under
an artifact's name whose digest is wrong is deleted rather than trusted.
The applier is unpacked beside the archives (`<data_dir>/updates/applier-<id>/`)
from the archive's own `swe-mux-cli/`, falling back to the installed client for
an archive that predates it, so the process performing the swap never sits
inside a tree the swap renames.

`swemux update` reports both halves from the CLI, `swemux update --plan
<version>` prints the plan, and `swemux update --install <version>
[--accept-supervisor-update]` performs one - it sends the same gesture header,
because typing the command is exactly the deliberate act that header stands for.
`swemux update-apply` is the applier itself and talks to no daemon.

## Frontend overlay

```text
GET  /api/frontend/overlay
POST /api/frontend/overlay/install   {archive|directory|url, sha256?}
                                     (X-Mux-User-Gesture: frontend-overlay-install, loopback)
POST /api/frontend/overlay/revert    (X-Mux-User-Gesture: frontend-overlay-revert)
POST /api/frontend/overlay/restore   (X-Mux-User-Gesture: frontend-overlay-restore)
```

A hash-verified `static/` tree in the data directory, served in place of the
daemon's bundled one, so a UI fix reaches a **frozen desktop app** without a
bundle swap: 10.9 MiB rather than ~370 MB, and no OS image scan of a tree the
machine has never seen. `frontend_overlay.py` owns the reasoning;
`design/features/desktop-shell.md` holds the three properties that make it sound.

`GET` reads the small state file and nothing else. It never re-verifies - that is
a start-time act - so polling this endpoint costs nothing. It returns
`{supported, installed, active, backend_version, can_restore, tree_exists,
override, state{...}, serving{...}}`, where `serving` is *this process's* answer
(`{serving: overlay|bundled, directory, bundled_directory, reason, message,
faulted, overlay}`) and is `null` when a caller passed an explicit frontend
directory override. It is held in memory rather than persisted, because a
decision that outlived the process that made it would be a false claim about what
is being served.

`reason` is a closed set with three groups, and collapsing them would lose the
one distinction the feature exists for. **Nothing is wrong:** `ok`, `no_overlay`.
**Somebody chose this:** `reverted`, `disabled` (the `frontend_overlay_enabled`
switch). **An overlay is installed and could not be served** - reported as
`faulted: true`, because from inside a browser this is indistinguishable from
never having installed one, which is exactly the "a verified-correct fix silently
does nothing" failure being retired: `version_mismatch`, `api_mismatch`,
`hash_mismatch`, `missing_file`, `unexpected_file`, `unreadable_file`,
`tree_missing`, `manifest_missing`, `manifest_unreadable`,
`manifest_inconsistent`, `unsupported_schema`, `no_index`.

`api_mismatch` is the one worth explaining, because both sides report the same
version and disagree anyway. The pin has two halves: `requires_backend` is
`__version__`, and `requires_api` is a digest over the daemon's whole route table,
with the terminal gateway's browser routes and its control protocol version beside
it (`frontend_overlay.daemon_api_digest`), because a page talks to both processes.
The second exists because the first structurally cannot catch a frontend calling
an endpoint this daemon does not serve - the frozen app is rebuilt from a checkout
that moves per commit while the version moves per release. Package an overlay from
the same checkout the running app was redeployed from; if the backend has moved,
a redeploy is the honest answer.

`POST .../install` names **exactly one** source. A `directory` or an `archive` is
a path on the daemon's own host, which is why the route is loopback-only; `sha256`
is optional there and turns "the file changed between packaging and installing"
into a refusal. For a `url` it is **required**: there is no manifest here to take a
hash from, so an unverifiable download is refused (`digest_required`) before a byte
is fetched. Refusals answer *this* request as `409` rather than being left for a
poll. Success is `202` carrying `{installed, digest, overlay, events[],
restart_required: true}` - the static routes bind their directory at app
construction, so an install takes effect at the next daemon start and says so
rather than claiming otherwise.

Reverting is one boolean in one atomic file and touches no tree, so it cannot
half-fail and the overlay's bytes stay on disk for `restore` and for inspection.
It is deliberately **not** loopback-only: it is the safe direction, back to the
tree that shipped with this build. `swemux ui-overlay status|install|revert|restore`
is the same set from the CLI and is the one that matters, because an overlay's own
failure mode is a UI that will not load.

The payload's manifest (`overlay.json` at the root of the tree) is written by
`packaging/build_frontend_overlay.py` and carries `requires_backend`,
`requires_api`, a SHA-256 per file, and a `tree_digest` over that set. Both pins
are required, because an optional pin is one any producer can decline to make.
The daemon never mints one for a payload that arrived without a manifest.

## Daemon self-restart

```text
POST /api/daemon/restart   {force?: bool}
```

The session-preserving "reload daemon" trigger for the UI (menu/palette), `mux
reload-daemon`, and agents. The daemon spawns a successor process (which waits
for the port with `--relaunch-wait`), signals its own shutdown with detach
intent, and exits; the successor reattaches to the PTY supervisor's live
sessions. Returns `202 {status: "restarting", sessions_preserved}`. Without an
attached supervisor a restart would kill every session, so it returns
`409 supervisor_not_attached` unless `force=true` (the same authority level as
killing sessions); daemons started without a relaunchable entry point return
`409 restart_unavailable`.

"Attached" means the supervisor **process is alive**, which includes the case
where this daemon's socket to it is down (`client.lost`).
That is deliberate and it is the more important half: a live-but-unreachable
supervisor still owns running sessions, and a restart is exactly the recovery
`supervisor_client` logs and `doctor` recommends for it.
Gating on the socket instead refused that recovery, and the `force=true` escape
made it permanent, because the same flag chooses the shutdown intent: `quit`
reaps every session, `detach` leaves them for the successor to adopt.
`sessions_preserved` in the 202 reports the same answer. This carries browser authority like the session
APIs — it is not gated on the desktop control token because a preserved
restart is no more destructive than the existing kill-session surface.

## Factory reset

```text
GET  /api/maintenance/factory-reset
POST /api/maintenance/factory-reset  {confirm: str, external?: bool}
```

Returns the install to its first-run state (`design/features/factory-reset.md`).
The `GET` is what the confirmation dialog renders: the confirmation phrase, the
live sessions the reset would end (named, not counted), the data-directory
entries it would move, the entries it keeps, the worktree checkouts it leaves in
place, the external items it cannot undo unattended, whether this daemon can
relaunch, whether the caller is local, and the previous reset's result.
Locality is answered here as well as enforced on the press, so a phone is told
before it types the phrase rather than after. It walks nothing beyond one `iterdir`
of the data directory: a confirmation that takes ten seconds to appear teaches
people to click through it.

The `POST` writes a durable request, reaps every session and stops the
supervisor, spawns a successor, and returns
`202 {status: "resetting", sessions_reaped, supervisor_stopped, external,
clear_client_storage}`. The successor performs the reset in the `factory-reset`
startup phase, before any store opens a file. `clear_client_storage` is the
instruction the daemon cannot carry out itself: the browser empties its own
origin before it reloads.

Refusals: `403 not_local` (loopback only - every other destructive control is
scoped to a session or a Project and reaches the phone; this one is scoped to
the machine), `409 restart_unavailable` (a daemon that could reset the install
and never come back), `409 redeploy_in_flight`, and `400 not_confirmed`. The
phrase is stated by the daemon and echoed by the client, so there is one copy of
it rather than two that can drift.

`external: true` additionally removes the footprint outside the data directory
that has an unattended removal path - marker-tagged agent skills and Windows
shortcuts. It is off by default because each of those was a separate disclosed
act. The firewall rule and Tailscale Serve are named in the result instead.

## Frozen-app redeploy

```text
POST /api/daemon/redeploy           {force?: bool}
GET  /api/daemon/redeploy
POST /api/daemon/redeploy/announce
```

The staged frozen-app rebuild trigger for the UI ("Rebuild + redeploy app
(keep sessions)", `app.redeploy`; works from desktop and mobile). POST
validates a source checkout + `uv` on PATH (`409 no_source_checkout` /
`409 uv_not_found`), an attached supervisor (`409 supervisor_not_attached`
unless `force=true`, same authority as restart), a pid single-flight lock
(`409 redeploy_in_progress`), and that no foreign process anchors the bundle
(`409 bundle_in_use`, skipped with `force=true`): the swap's one
non-retryable step is renaming `dist/swe-mux`, and a process the redeploy
cannot stop — typically a dev server behind a Preview tab, or a terminal
whose cwd landed inside the bundle; sessions descend from the supervisor and
survive the app stop — dooms it after minutes of build. The refusal's
`message` names each holder (`holders[]`: `{pid, name, via: exe|cwd, path}`)
so the user can stop that process or close its tab, and the same gate runs in
`packaging/redeploy_desktop.py` itself (pre-build and again pre-stop;
`--force` downgrades it to a warning). Then it spawns `packaging/redeploy_desktop.py`
detached from the daemon's lifetime (log: `<data_dir>/redeploy.log`, lock:
`<data_dir>/redeploy.lock`) and returns `202 {status: "redeploying", pid,
log}`. The script builds into `dist/.staging` while this daemon keeps serving,
stops it only after a successful build, swaps the bundle (previous kept at
`dist/swe-mux.prev`), and rolls back if the new build never reports healthy.
The endpoint passes `--restore-visibility`; the script samples whether a desktop shell window is visible immediately before the stop and uses that presentation for success, swap-failure relaunch, and rollback relaunch.
It also passes `--lock-held`, because the lock above is already claimed and
already names the child; without it the script would refuse itself.

The holder scan is cached for 15s per (data dir, bundle) and is single-flight, which is
what keeps it off the press: the confirm dialog runs it via `GET ?holders=1` while the
operator is still reading, and the accept joins that scan (or its result) instead of
starting a second walk of the process table. Measured on the primary host 2026-08-27:
7.8s cold, 2.7s warm, and it used to sit between the button and the `202` that is the
first thing any client can observe about a redeploy. The window is short because a holder
that appears inside it is missed, leaving the swap's own rename retry and rollback as the
backstop they were designed to be; a failed or cancelled scan is never cached, because
"nothing holds the bundle" and "the scan did not finish" are opposite facts.

GET returns `{running, pid, phase, log_tail, last_result, interrupted, bundle_holders,
bundle_holders_note, available}`.
`bundle_holders` is `null` unless `?holders=1` asked for the scan - "not scanned" and
"scanned, nothing holds it" are different answers and never render the same - and the
default is off because the redeploy wait loop polls this endpoint every two seconds.
`interrupted` is served whether or not a redeploy is in flight - the confirm
dialog reads it before you commit - and carries `previews[]` (each with its
`proxy_path`, stable across the restart), `kills_processes: false`, and a note
saying so. The 202 from POST carries the same object, so an agent that triggered
the redeploy can say what it is about to interrupt rather than discovering it as
a dead proxy minutes later. Nothing in it can refuse a redeploy.
`log_tail` is served only when it belongs to the run being reported: the lock is
created at run start, so while one is in flight a `redeploy.log` older than the
lock is a previous run's and is withheld. Only a redeploy this daemon spawned
writes that file at all - one launched from a terminal prints to its own stdout
- so without the check the progress chip would render an earlier redeploy's
build output for the whole of this one, which reads as real progress and is not.
The same rule applies to the tail embedded in `redeploy-result.json`.
`phase` is `"building"` whenever a lock is live and `"idle"` otherwise -
answering at all means the daemon is up, so a live lock is always the build
stage; the stop/swap/relaunch stage has no daemon left to ask, which is why the
UI infers that one from health probes rather than from here. `last_result` is
the previous run's outcome, read from `<data_dir>/redeploy-result.json`, and is
what lets a reconnecting client report a rollback: the app comes back looking
normal, so otherwise nothing would say the change never shipped.
When no run is live and the lock is newer than that record, the last run died
without writing one, and `last_result` is a `failed` outcome for it instead.
A run that reached a healthy successor also records `terminal_transport` there: the
successor's `/api/health` block of that name once its terminal gateway is carrying
terminals, or once the run stopped waiting for it (90 s, `MUX_REDEPLOY_GATEWAY_TIMEOUT`),
and `null` from a successor that predates the gateway. It is informational - a gateway
that did not come up leaves terminals on the daemon and never makes a run fail.

POST `/api/daemon/redeploy/announce` (loopback-only) broadcasts
`daemon_redeploy_started` for a redeploy this daemon did not spawn - one run
straight from a terminal, which was previously invisible to every client until
the daemon vanished underneath them. It is refused with
`409 no_redeploy_in_flight` unless `redeploy.lock` names a live process: it
exists to describe a redeploy that is really happening, not to let anything put
the fleet's UI into a maintenance mode. The daemon separately emits
`daemon_redeploy_stopping` from `POST /api/desktop/shutdown` while a redeploy is
in flight, and lingers briefly afterwards so that frame reaches the `/events`
sockets the shutdown is about to close.

## PTY supervisor IPC (local only)

With `pty_supervisor_enabled` (the default), the daemon talks to the standalone PTY
supervisor over a loopback TCP socket discovered through `<data_dir>/supervisor.json` (pid, port, random token,
protocol version). Frames are length-prefixed JSON headers with optional binary payloads;
`hello` performs a constant-time token check plus a protocol-version handshake and announces
existing sessions; it is payload-free by enforcement, is read under a small header cap, and has
a deadline, so an unauthenticated peer can neither make the supervisor allocate nor hold a
connection open by never speaking. Messages: `spawn / spawn_status / write / resize /
set_graceful_exit / subscribe / unsubscribe / set_meta / stop / release / remove / list /
job_pids / ping / reap_all_and_exit`. This
surface is process-local plumbing, not a public API: it is bound to 127.0.0.1, authenticated
by a token readable only from the local data directory, and versioned so a mismatched daemon
refuses to attach (falling back to in-process PTYs). `swemuxd --shutdown` is the explicit
kill-server command: it reaps all supervised sessions and stops the supervisor.

`spawn` is idempotent on the session id: a request for an id that is already reserved or live
returns the first attempt's outcome (`{ok, pid, reaper_assignment, started_at, state, deduped}`)
rather than erroring or starting a second process, and a failed spawn releases the id so a
retry really retries. `spawn_status` is payload-free, takes the target `sid`, and answers
`{ok, sid, state}` where state is `unknown | reserved | live | exited`, carrying `pid`,
`started_at`, and `reaper_assignment` once the spawn resolved and `exit_code` when it exited.
It is what a daemon whose spawn reply was lost asks before any in-process fallback: only
`unknown` proves nothing was reserved, and therefore that falling back cannot put a second
agent on one workspace. Neither `spawn_status` nor `job_pids` is gated on the protocol
version - an older supervisor answers "unknown message type" and the daemon degrades, where a
version bump would stop a new daemon driving a running older supervisor and orphan every live
session.

Daemon-inbound frames are capped (header and payload) and a length that is negative or
unparseable is refused before it reaches `readexactly`; the supervisor-to-daemon direction is
deliberately left unbounded, because a legitimate `subscribe` reply carries a whole scrollback
buffer sized by `scrollback_bytes`. A refused frame closes the connection rather than being
skipped: the stream is desynced at an unknown offset.

Additive capabilities, none of which touches the protocol version
(`development/archive/DAEMON_LOAD_ISOLATION.md` items 12 and 13). The `hello` reply lists
`capabilities` (`output_gap`, `subscribe_since`, `terminal_scope`, `notices`) and echoes the
connection's `scope`; a supervisor that predates them sends neither, which is how a client knows
to keep the old behaviour.

- `hello` with `capabilities: ["output_gap"]`: the supervisor never waits on this connection.
  Past 8 MiB of its queued output, each session's further output is dropped for it and one
  unsolicited `gap {sid, position}` names the stream position its copy stops at; it resubscribes
  to recover. Replies and `pty_exit` are never dropped.
- Every session info and `subscribe` reply carries `stream`, one incarnation of the session id
  (a respawn reuses the id and restarts positions, and gets a new `stream`).
- `subscribe {sid, since, stream}` answers `delta: true` with only the bytes after `since` when
  `stream` matches and they are still retained, and `delta: false` with the whole buffer
  otherwise; `position` is the stream position at the end of the payload either way.
- `hello` with `scope: "terminal"`: replies omit `meta` (it carries `hook_secret` and
  `mcp_token`), and only `subscribe / unsubscribe / write / resize / list / ping` are accepted;
  anything else is answered with an error and the connection stays. An unknown scope is refused
  and the connection closed.
- Unsolicited `resized {sid, cols, rows}` goes to every subscriber but the one that resized, with
  the geometry the host applied, and `removed {sid}` goes to every subscriber but the remover
  before the session's output stops.

## Terminal gateway control protocol (local only)

The daemon drives the terminal cores the gateway hosts over `framed_ipc` (`DAEMON_LOAD_ISOLATION.md` item 27; `terminal_core/protocol.py` is the vocabulary).
The gateway listens on loopback and the daemon connects with the gateway's token; `hello` carries `protocol` (`GATEWAY_PROTOCOL_VERSION`, 1), the daemon's `generation` and the `capabilities` it wants (`diagnostics`, `ping`), and the reply adds the gateway's random `gateway_id`.
A capability the other side did not agree is never used: a daemon does not ping a gateway that did not agree `ping`, and reads nothing into its silence.
A mismatched protocol is refused at `hello`; a second daemon connection supersedes the first.
Process-local plumbing, not a public API, exactly like the supervisor's.

Everything except two requests is a notice, so it applies in the order it was sent; no notice carries `id` or `ok`, which `framed_ipc` reserves for requests and replies.

Daemon to gateway:

- `upsert {descriptor, snapshot, revision, max_scrollback, attach_replay_bytes, input_revision, pending_submit}` - host a session, or refresh one already hosted without disturbing what its browsers built (ownership, viewports, the revision, which becomes the larger of the two).
  `descriptor` is `DescriptorState`: `session_id, backend, state, created_at, stopping, ended` and the four harness traits.
- `remove {sid}` - stop hosting it; its browsers are closed with 4010 (use the daemon).
- `sessions {sids}` - the complete set this daemon serves; anything else is removed.
- `update {sid, frame, descriptor}` and `exit {sid, frame, descriptor}` - a snapshot frame for attached browsers, with the descriptor it implies.
- `presence {leader}` - the leading device class, for passive claims.
- `pending_submit {sid, pending_submit}` - the daemon-owned unsubmitted-delivery mark, which the gateway needs only as a write condition.
- `write {sid, rid, text, accounted, condition}` with the bytes as payload - `condition` is `{input_revision, operator_quiet_seconds, no_pending_submit, screen_position}` or null; `accounted` advances the input revision and the last input's time as operator input.
  `screen_position` is set only when the verdict relied on a screen reading of an empty composer, and requires that reading still to be current at that ring position.
- `repaint {sid, rid}` - the one-column pulse.
- `state_ack {sid, upto}` - every keystroke write numbered below `upto` is applied.
- `quit {}` - the daemon is stopping for good rather than restarting, so the gateway exits too.
- `diagnostics {sid?}` - a request; the reply carries each session's ownership, geometry, attachments, claims, accounting and pending writes.
- `ping {}` - a request answered at once with nothing, which is how the daemon tells a busy gateway from a hung one (`features/terminal-gateway.md`, "Which process holds a terminal").

On connecting, the daemon sends an `upsert` for every session whose terminal it is handing over and then `sessions` naming the complete set, with nothing able to run in between; a restarted daemon's first connection is therefore the moment its gateway learns which of the sessions it kept are still wanted.

Gateway to daemon:

- `state {sid, revision, age, first_write_seq, writes, mode, mode_age, owner_connection, owner_device, owner_epoch, geometry, viewports, attached, attachments_seen, rejections, denials, composer, claims?}` - one per session, at most one unacknowledged; changes made meanwhile fold into the next.
  `composer` is the gateway core's current browser `composer_reading` as `{state, chars, position, stream}`, or null; the daemon applies it after the header's `writes` and drops it again once its own ring has drawn past `position`.
  `writes` are the keystroke writes whose side effects the daemon owes, oldest first and numbered from `first_write_seq`: `["t", text]` (typed text, with a third element `1` when it was also the owner's submit), `["o", text]` (an owner submit on its own), `["b", base64]` (binary input).
  The daemon applies each number once, so a resend after a lost acknowledgement is harmless, and a gateway with a new `gateway_id` numbers from zero again.
  At most 1024 writes or 256 KiB are held per session; the oldest are dropped past that, and the daemon reads a gap as typed-in composer text.
  `claims` is the whole claim log, present when it changed.
- `event {sid, kind, source, payload}` - for the event log; held, at most 512, while no daemon is attached.
- `write_result {sid, rid, written, reason?, revision, age}` and `repaint_result {sid, rid, applied}`.
  A refused write names the part of its condition that moved (`input_revision_moved`, `operator_recently_typed`, `unsubmitted_delivery_in_composer`, `composer_screen_moved`); `not_hosted` and `write_failed:*` mean the gateway could not write at all.
- `broadcast {sid, data}` - typed text the daemon delivers to the rest of the broadcast set (`routes/terminal.deliver_broadcast`).
- `metering {gateway_id, usage}` - the browser traffic the gateway carried, as a `NetworkUsage` snapshot cumulative since the gateway started, so a report the daemon misses costs nothing; sent every five seconds when it changed.
  The daemon folds it into its own measurement window (`diagnostics/network`).

Ages are seconds since the event, never clock readings.
Browser close codes: 4010 reconnect to the daemon, 4011 the gateway is restarting, 4012 (from the daemon's `/pty`) reconnect to the gateway, which holds this terminal.

### The gateway process's own surface

The process behind that protocol (`design/features/terminal-gateway.md`, item 28) has two browser endpoints on its own port, under the daemon's browser policy (`http_origin_policy.gateway_middleware`):

- `GET /pty/{sid}` - the terminal WebSocket, with exactly the daemon's `/pty/{sid}` frames (`design/features/terminal-input.md`).
  A session the gateway does not hold is closed at once with 4010; a supervisor its link cannot reach, with 4011.
  `GET /gateway/pty/{sid}` is the same socket, for a reverse proxy that keeps the `/gateway` prefix it mounts the gateway under - Tailscale Serve for an `https:` page, Vite in development - which is the path an `https:` page uses (`features/terminal-gateway.md`, "Browsers").
- `GET /health` - `{status, pid, build, build_id, protocol, supervisor, daemon_attached, daemon_seen, sessions, uptime_seconds}`, where `supervisor` is the link's state (`connected`, `supervisor_pid`, the granted `capabilities`, the subscribe `policy`, `live` and `subscribed` session counts, and the counters `connects`, `connect_failures`, `gaps`, `delta_subscribes`, `full_subscribes`).
  503 with `status: "starting"` until it has a supervisor and has heard from a daemon; 200 with `status: "ok"` after.

It announces itself in `<data_dir>/terminal-gateway.json`, written atomically once both listeners are bound and removed on exit while it is still its own: `{pid, created_at, started_at, port, hosts, control_port, token, build, build_id, protocol, daemon_port}`.
`created_at` is the process's creation time, so a reader can tell a recycled pid from the gateway that wrote the record; `build_id` is the digest a daemon compares against its own copy of the gateway's code before adopting a gateway it did not start (`gateway_host.py`), and a gateway whose `build_id`, `protocol`, `port` or `daemon_port` does not match is asked to `quit` and replaced.
`<data_dir>/terminal-gateway.lock` is held exclusively for the process's life and is not data.

## Canonical Projects and Groups

```text
GET    /projects
POST   /projects                    {name, root, group_id?, create_missing?}
PATCH  /projects/{project_id}       mutable Project fields/layout revision
PUT    /projects/order              {project_ids, expected_order}
POST   /projects/{project_id}/used  {reason: prompt_submitted | session_started}
DELETE /projects/{project_id}

POST   /projects/{project_id}/session-groups             {name, session_ids}
PATCH  /projects/{project_id}/session-groups/{group_id}  {name}
DELETE /projects/{project_id}/session-groups/{group_id}
PUT    /projects/{project_id}/session-groups/members     {session_ids, group_id}
PUT    /projects/{project_id}/session-groups/order       {group_ids, expected_order}

GET    /project-groups
POST   /project-groups              {name}
PUT    /project-groups/order        {group_ids, expected_order}
PATCH  /project-groups/{group_id}   {name?, position?}
DELETE /project-groups/{group_id}
```

`DELETE /project-groups/{group_id}` ungroups the Group's Projects in the same transaction that removes the row, so nothing survives pointing at a Group that no longer exists.
It and `PATCH /project-groups/{group_id}` answer an unknown id with `400 unknown group` rather than a server fault, because either request can come from a menu drawn before another device deleted the Group.

The `session-groups` routes answer `{project_id, session_groups}`, refuse an agent's own pane, and are specified with their refusals in `features/session-groups.md`.
Project payloads carry the same `session_groups` document.

Project payloads add `created_at` (registration), daemon-persisted `last_used_at` (registration, user use, or one of its sessions coming to life), derived `last_activity` (latest session activity from history), `history_count`, and `root_available`.
Time fields use epoch seconds with `0` when unknown.
`POST /projects/{project_id}/used` advances `last_used_at` monotonically and emits `project_used {project_id, last_used_at, reason}` so connected clients converge without sharing browser storage.
The route accepts the reasons `prompt_submitted` and `session_started`.
The daemon emits the same event for starts no browser saw, with `reason` `agent_session_started` (a granted `request_spawn`, an agent- or assistant-run Project Action, the assistant's daemon-side spawn) or `spawn_request_approved` (an approved drafted spawn); those reasons are not accepted from a client.
Both order endpoints demand a
complete permutation plus the `expected_order` the client last saw, answering `409` with
`{"code": "order_conflict"}` when another device already moved something.

Project creation rejects duplicate active canonical roots and an empty root, and initializes
`.swe-mux/`. `create_missing` makes exactly one folder: the parent must already exist, an
already-present folder is accepted, and the duplicate/group checks run first so a rejected
request leaves no stray directory.
The new folder's leaf is validated server-side under the same Windows-safe rules as
`POST /resources` (invalid/reserved names and the `.git`/`.swe-mux` control directories
refused), because the dialog's folder field is free text and the assistant's create_project
tool has no dialog at all; adopting a folder that already exists skips the leaf check.
When the canonical root belongs to a removed Project, creation restores the original Project ID and responds with HTTP 200 plus `restored=true`; a new identity responds with HTTP 201 and `restored=false`.
Project removal tombstones the registration, preserves History and disk contents, and returns the number of preserved history rows.
Only live sessions block removal; the HTTP 409 response carries `code=project_has_live_sessions` and a bounded identity list.
Project and note read paths never recreate a missing canonical root.
Deleting a Group ungroups its Projects.

```text
POST /projects/{project_id}/init-scripts/run   {script_ids}
```

Runs the user's own setup commands (`project_init_scripts` in the daemon config) as ordinary
one-shot shell terminals at the Project root, started in configured order. Unknown ids are
rejected as a whole; a launch failure is reported per script and returns `207`. These are
machine-local and user-authored, so no trust fingerprint is involved.

```text
GET  /projects/{project_id}/actions
GET  /projects/{project_id}/actions/diff
GET  /projects/{project_id}/actions/source
PUT  /projects/{project_id}/actions/source  {text, revision}
POST /projects/{project_id}/actions/trust   {fingerprint}            # every present file
POST /projects/{project_id}/actions/trust   {source, fingerprint}    # one file
POST /projects/{project_id}/actions/run     {action_id, inputs}
```

The source routes read and write `.swe-mux/actions.toml` for the Run menu's editor. `GET`
returns `{path, exists, text, revision, starter}`, answering a missing file with a starter
template rather than a 404. `PUT` validates the text before writing, refuses a stale
`revision` and an unparseable file, returns import `diagnostics` for a file that parses with
problems, and returns the fresh catalog. A save always changes the file's bytes and therefore
un-approves it.

Action discovery is inert. The catalog returns `fingerprint`, `trusted`, contributing `sources`,
per-file approval state in `files`, normalized actions/steps with `description`, `source_path`,
`trusted`, and declared `inputs`, and import diagnostics. `trusted` on the catalog is true only
when every present file is approved; `trusted` on an action reflects its own source file, which is
what governs whether it can run. Trust succeeds only for the current exact fingerprint, of the
whole catalog or of the one named `source`. The diff route reports, per source, its status and a
unified diff against the retained approved bytes, bounded at 64 KiB. Run substitutes `inputs` into
the approved template, returns the spawned ordinary session snapshots plus per-step errors, and
returns `409 project_actions_trust_required` when the action's file is untrusted or changed.

```ts
interface Project {
  id: string
  name: string
  root: string
  position: number
  group_id: string | null
  layout: PaneLayout
  layout_revision: number
  git_compare_ref: string | null
  default_backend?: 'shell' | 'claude' | 'codex'
  default_profile_id?: string                       // shell launch profile
  default_agent_profiles?: Record<string, string>   // backend -> launch profile id
  portable_options: ProjectPortableOptions
  effective_options: ProjectEffectiveOptions
  option_sources: Record<string, 'global' | 'project_record' | 'project_file'>
}

interface ProjectGroup { id: string; name: string; position: number }

type PaneLeaf = {type: 'leaf'; kind: 'terminal'|'note'|'preview'|'history'|'queue'; id: string}
type PaneStack = {type: 'stack'; id: string; children: PaneLeaf[]; active_child_id: string}
type PaneSplit = {type: 'split'; id: string; direction: 'horizontal'|'vertical'; ratio: number; first: PaneNode; second: PaneNode}
type PaneNode = PaneStack | PaneSplit
type PaneLayout = {version: 7; root: PaneNode | null}
```

Every split branch terminates in a stack, including a one-tab pane. `note` leaf IDs encode
Project-owned notes and individual file resources; `history` is the searchable
session archive; `queue` is the per-target prompt-queue tab, its id `queue:<session_id>`
(prefixed so it can never collide with the target's own terminal leaf). Versions 1–6 are
migrated when read. Visible legacy resource docks become
ordinary adjacent panes, while hidden docks remain closed. A v6 `files:` leaf is pruned rather
than migrated — the Files browser is a utility-drawer tab, not a pane — collapsing a pane it
emptied and the split above it.

## Project resources

```text
GET     /notes[?project_id=]
POST    /notes/save-loop-diagnostic   {kind: paused|echo, resource, revision, commits, window_ms}
POST    /projects/{project_id}/notes                      {title}
GET     /projects/{project_id}/notes/{note_id}
PUT     /projects/{project_id}/notes/{note_id}            {markdown, revision}
PATCH   /projects/{project_id}/notes/{note_id}            {title, revision}
DELETE  /projects/{project_id}/notes/{note_id}            {revision}
GET     /projects/{project_id}/files?path=RELATIVE
GET     /projects/{project_id}/files/tree?path=RELATIVE&path=…   the root plus each expanded folder
GET     /projects/{project_id}/files/recent   {items[{name,path,kind,origin,status,committed_at}], available, reason?}
POST    /projects/{project_id}/resources   {parent, name, kind: file|directory}
GET     /projects/{project_id}/search?q=&mode=names|contents|both   {items[…], truncated, truncated_reason: results|files|null, stopped_at, scanned_files, scanned_bytes}
GET     /projects/{project_id}/file?path=RELATIVE[&worktree=ABSOLUTE]
GET     /projects/{project_id}/file/content?path=RELATIVE&revision=REVISION[&worktree=ABSOLUTE]
PUT     /projects/{project_id}/file   {path, text, revision, worktree?}
POST    /projects/{project_id}/reveal {path: RELATIVE, worktree?}
POST    /projects/{project_id}/ignore {path: RELATIVE, scope: global|project}
PUT     /projects/{project_id}/watch  {watch_id?, paths: RELATIVE_DIRECTORY[], worktree?}
DELETE  /projects/{project_id}/watch/{watch_id}
GET|PUT /project/config               typed portable Project options
                                      PUT {changes, base} field-scoped, or {values, revision}
GET     /projects/{project_id}/observations
POST    /projects/{project_id}/observations   {body}                append one
PUT     /projects/{project_id}/observations   {observations, revision}   replace
POST    /projects/{project_id}/observations/{observation_id}/decide {decision: approve|dismiss}
GET     /projects/{project_id}/automations
PUT     /projects/{project_id}/automations    {automations, base?} or {automations, revision?}
GET     /grants
POST    /grants   {install?, project_id?, automations?, values?, revision?}
GET     /schedules?project_id=&state=active|all   every schedule, or one Project's
GET     /schedules/summary                    per-Project counts, for the Schedule tab's badge
POST    /schedules/preview                    {definition}          next fire times, unsaved
GET     /projects/{project_id}/schedules
POST    /projects/{project_id}/schedules      {definition}
PATCH   /schedules/{schedule_id}              {definition, revision?} | {enabled}
DELETE  /schedules/{schedule_id}
POST    /schedules/{schedule_id}/run          fire now, guards intact
POST    /schedules/{schedule_id}/decide       {decision: approve|dismiss}   an agent's pending request
GET     /schedules/{schedule_id}/runs?limit=
GET     /projects/{project_id}/project-context
PUT     /projects/{project_id}/project-context {markdown, revision}
GET     /sessions/{session_id}/scan-timeline
PUT     /sessions/{session_id}/scan-timeline  {enabled}
POST    /sessions/{session_id}/scan-timeline/scan
POST    /sessions/{session_id}/scan-timeline/backfill
DELETE  /sessions/{session_id}/scan-timeline/backfill
GET     /sessions/{session_id}/scan-timeline/{record_id}?rehydrate=0|1
GET     /sessions/{session_id}/catch-me-up
GET     /attention/blockers
GET     /history/scan-search?q=&run_id=|project_id=
GET     /sessions/{session_id}/change-map?scope=<session|branch|project>&hops=<1..4>
```

`catch-me-up`, `attention/blockers`, and `history/scan-search` are the Phase 7.7 scan-timeline
pull consumers (`catch_me_up`, `live_blockers`, `semantic_history_search`). Each returns
`enabled: false` rather than a fabricated empty when its Project opt-in is off, and every result
names the `agent_run_id` it came from (`features/scan-timeline.md`).
`history/scan-search` reads the newest records first and answers with `truncated` and `scanned`
alongside `results`, so a caller can tell "not in the recent history" from "never happened".

`change-map` is the Phase 7.9 per-session code change map: a bounded server-side subgraph of
edited files, their blast radius, and one hop of forward context (`features/code-graph.md`).
`available: false` with a typed `disabled_reason` (`unsupported`, `no_project`,
`automation_disabled`) is the answer when the graph cannot be built, never a fake empty graph.

`scope` selects which question is answered — `session` (this run's write facts plus everything
the session has landed, from the git provenance ledger), `branch` (everything this checkout has
changed against its comparison base, committed or not), or `project` (every session's edits, one
hue each; `unify=true` is still accepted as an alias). Omitting it lets the daemon choose, which
is what makes a worktree session default to its branch without the client knowing it is in one.
The response carries what the client cannot infer:

- `scope` is what was **served**, `scopes` is what may be asked for, and `scope_fallback` names
  why a `branch` request was not honoured. `branch` is absent from `scopes` when the checkout has
  no comparison base; an empty branch map would read as "this branch changed nothing", which is a
  claim rather than an absence.
- `checkout: {root, worktree, branch, ref, base, truncated}` names the checkout the session is
  actually working in — not the Project root, which is merely where the Project was registered.
- `excluded: {outside_root, unindexable}` counts the distinct edited files the map refused to
  draw, because the graph only ever indexes files inside the checkout and outside generated,
  vendored, and hidden directories. A map left with no nodes reports
  `empty_reason: "excluded"` rather than `"no_edits"`.
- Each node's `path` is a **casefolded graph identity and is not a filesystem path**; its
  `display_path` is the true-cased, checkout-relative one, and is absent when the file no longer
  exists. Opening a file uses `display_path` or nothing.
- A node with `indexed: false` is a seed the code index has never parsed — a file that exists
  only on this branch. Its empty neighbourhood means "not indexed here", not "nothing depends on
  it".
- `worktree` names the checkout `display_path` is relative to when that is not the Project root,
  so a worktree session's files open from the worktree rather than the primary checkout.

The old observation endpoints and `.swe-mux/observations.json` remain compatibility storage.
The current frontend has no Observation Inbox command or mounted view.
Typed `spawn_request` rows are projected into `GET /queue/mailbox` and decided once by a human through the decision route.
The decision route also acts on `kind: "control_request"` (a drafted Phase 7.6 interrupt/end): approving one runs the same shared daemon operation the granted path uses, still subject to the daemon-owner, non-agent, and readiness guards, so the human approval is what carries the authority (`features/mux-mcp.md`, `features/observations.md`).
Malformed storage reports `observations_unreadable` and is never rewritten as empty.
See `features/observations.md`.

The automations routes are the per-project control-plane opt-in surface. `GET` returns the
registry (id, kind, label, `requires`, `implemented`, `spends`, `needs_llm`, `default_on`),
the project's `requested` table, and
the resolution (`enabled`, plus `blocked` → the dependencies each still needs) so a toggle
can show a dependency tree rather than a flat checkbox list. For a `default_on` id
(`session_control`, 2026-08-25) an unset entry resolves enabled, and `PUT` persists an
explicit `false` for it rather than stripping it as noise - absence means on there, so the
false is the opt-out. `PUT` replaces the table
through the ordinary project-config write: `409 revision_conflict` on a stale revision,
`409 automation_not_implemented` for a reserved id with no code behind it. The same table is
also carried by the typed portable Project options (`features/automation-enablement.md`).

The schedule routes are the scheduled-run surface (`features/scheduled-runs.md`).
A definition belongs to exactly one Project, because a spawn does; the unscoped `GET` exists because "what fires tonight" spans Projects and is what the Schedule tab's fleet toggle reads.
Writing one is always allowed and firing it is what permission gates, so every row carries `blocked` - a live answer (`project_missing`, `automation_disabled`, `install_disabled`), recomputed per request rather than stored, `run_in_progress` - whether the session its last fire started is still open, which is what the overlap policy reads at the next fire - and the recent `runs` behind it.
`PATCH` with only `enabled` is the pause switch and keeps the definition; any other body is a full replacement validated exactly like a create, with `409 revision_conflict` on a stale revision.
A rejected definition answers `400` with a machine `code` (`invalid_cron`, `invalid_interval`, `invalid_timezone`, `invalid_run_at`, `invalid_backend`, `invalid_follow_ups`, `invalid_action`, `invalid_target`, `invalid_overlap`) and a `fields` map, so the editor can mark the field rather than print a sentence.
`POST /schedules/preview` answers `{next_fires, now}`, the next five fire times for an unsaved definition: cron plus a timezone plus daylight saving has one implementation, in the daemon, and the editor must not grow a second one that disagrees with it twice a year.
It reads only the trigger (`trigger_kind`, `timezone`, and `cron`, `interval_seconds` or `run_at`) and `action`, which sets a `once` trigger's horizon, and ignores every other field, so a definition whose name or prompt is still blank previews.
A trigger Save would refuse answers the same `400` and `code` here (`invalid_trigger`, `invalid_cron`, `invalid_interval`, `invalid_run_at`, `invalid_timezone`, `invalid_field` for a blank cron, `invalid_action`); a `once` already past answers an empty `next_fires`.
`POST .../run` is subject to every fire-time guard except lateness, so it cannot walk around the Project opt-in or the overlap policy.
Its run is recorded with `origin: manual`; an agent's `mux.run_schedule` takes the same path with `origin: agent`, and every run row carries `requested_by` and `requested_by_name` (the asking session, empty unless `origin` is `agent`).
A definition may carry `group` (optional, `invalid_group` past the sidebar's 60-character one-line rule): the session group a spawn's runs are filed under, and the Schedule tab section the row is listed in.
The list's `status` block is `{enabled, total, armed}`; it carries no session ceiling because none exists.
`GET /schedules` answers `{schedules, counts, status}`.
Each row's `runs_with` is `{backend, model, source}`, the model its next run will use; `source` is `schedule`, `conversation`, `project`, `harness`, `last_run`, or empty when nothing says.
`state=active` leaves out the paused and finished rows, `state=all` is the default, and anything else is a `400`; `counts` is `{total, active}` for the whole scope whichever was asked for.
`GET /schedules/summary` answers `{projects: {<project_id>: {total, active}}}` for every Project that holds a schedule, and no entry for one that holds none.
`active` counts the rows that are armed, waiting on a decision, or stopped on a failed run - what the Schedule tab leads with - and leaves out the paused and finished ones it folds (`features/scheduled-runs.md`, "The Schedule tab").
It reads stored columns only, with no live permission answer, target or run history, because it is read for a badge on every schedule change rather than for a list somebody opened.
A definition may also carry `expires_at` (epoch seconds, in the future and within 366 days; `invalid_expires_at` otherwise) and, on a spawn, `model`.
Every row carries its authorship (`author_kind`, `author_name`, `author_session_id`, `request_reason`) and, for an agent's, `approval_state`, `approval_reason`, `decided_by` and `fires_per_day` (`features/scheduled-runs.md`, "Agent-authored schedules").
`POST .../decide` approves or dismisses an agent's pending request in one conditional update: a request already decided answers `409 already_decided`, one whose end date passed while it waited answers `409 expired`, and a person's own schedule answers `404`.
`PATCH {enabled: true}` on a pending row is the same approval; on an expired row it answers `409 expired` until the end date moves.
`GET /queue/mailbox` adds `schedule_requests` - agent requests pending, plus those decided in the last seven days - each with the next three fire times (`preview_fires`) and `scheduled_runs_opted_in`.

A definition whose `action` is `resume` carries `target_run_id` (a **history run id**, never a session id), `target_kind` (`run` | `latest_of_session` | `fork_point`), `target_cut_message_id` + `target_cut_mode` for a fork, `context_ceiling_pct` for a rolling continuation, and `when_live` (`skip` | `deliver`).
It may not carry `backend`, `profile_id`, `cwd`, `model`, or `overlap: allow`: the conversation's row and its adapter already fix the harness, the argv and the directory, and a conversation opens once.
`when_live: deliver` is refused on a spawn (`invalid_when_live`).
Each row's `target` is **resolved per request** for the same reason `blocked` is - a stored label would go on naming a conversation that has since been deleted - and reports `missing`, the conversation's display name and backend, and, for a rolling target, the run it has actually reached.
A `spawn` answers `target: null`.

`GET /history/{id}/branch-points` is the session listing (`GET /sessions/{id}/branch-points`) read from a History row, because the fixed point a nightly fork cuts at is chosen from a conversation whose pane usually ended long ago.
Its payload is identical except that `session_id` becomes `history_id`, and every "nothing to offer" case answers `200` with a `reason` rather than an error.

The Project-context routes read and revision-check one fixed user-owned Markdown file.
`GET` returns blank content and revision `missing` when it does not exist.
`PUT` accepts no path and returns `409 revision_conflict` rather than overwriting a concurrent external edit.
The response includes the bounded setup prompt copied by the Timeline drawer (`features/project-card.md`).

The scan-timeline routes expose the readable records and boundaries for one persistent session.
`PUT` changes only the current `agent_run_id` grant and refuses when either outer gate is off.
`PUT .../project` changes the Project permission and its required dependencies without authorizing a run or starting historical work.
`POST .../scan` requests one bounded scan and returns no record when there is no new input or a
budget gate is closed.
`POST .../backfill` starts an oldest-first background scan of uncovered messages in the current run and returns its initial state.
`DELETE .../backfill` stops a running job; every record it already wrote stays readable.
The ordinary timeline snapshot carries chunk progress and an honest `completed`, `completed_with_gaps`, `partial`, or `failed` result, and that result is stored rather than held in daemon memory, so it survives a restart.
The snapshot also carries `daily_budget` and `run_budget` in the shared `{tokens, usd, mode}` spending shape (`design/features/budgets.md`), `gates`, every *enforced* quantitative cap that can stop a scan with its current usage, and `skip_reason`, the scanner's own words for why it is currently producing nothing.
A budget's unenforced axis is absent from `gates` on purpose: a limit that cannot stop anything must not be drawn beside the ones that can. A `usd` gate additionally carries `unpriced_calls`, the calls in its window whose provider reported no cost, because a dollar figure computed over those is a floor rather than a total.
`skip_reason` is null while a run is merely idle; it names a cap or a closed gate only when scanning is actually stopped.
The record route returns compressed metadata by default; `rehydrate=1` reparses the authoritative
current or historical run transcript for the record's source interval and increments the measured
rehydration rate (`features/scan-timeline.md`).

`GET|PUT /project/config` accept an optional `project_id`. Supplying it makes that
registered Project's root authoritative for paths; without it the daemon re-resolves the
supplied `cwd` through Git, which retargets a Project registered inside a larger worktree to
the enclosing one.

`GET /notes` lists the flat Project-owned note collection newest first, optionally scoped to one
Project; an unknown `project_id` is rejected.
Each row carries `note_id`, Project identity, title, creation/update times, bytes, revision, a
bounded excerpt, and optional `origin_session_id` migration provenance.
The listing is derived from the filesystem and includes explicitly created empty notes.
Per-Project scans are capped at 500 notes.
The historical initial note remains at `.swe-mux/notes/project.md`; additional notes live under
`.swe-mux/notes/items/`.
Non-empty legacy session notes migrate into this collection and their source files move to the
recoverable `.swe-mux/notes/legacy/` tree.

`DELETE /projects/{project_id}/notes/{note_id} {revision}` retires one note rather than
erasing it: the file moves to `.swe-mux/notes/trash/` and the response carries
`{deleted, project_id, note_id, trashed_path}`.
A stale revision is `409 revision_conflict`, as with a write.
A Project's last note is refused with `409 note_protected` and is not moved; a Project always
keeps at least one note, which is a rule about the collection and not about the seeded
`project.md`.

`POST /notes/save-loop-diagnostic` records one browser-reported note save loop and answers with
the bounded sample it logged at WARNING; an unknown `kind` is `400`.
It writes nothing but the log, because the daemon cannot detect the episode itself: every write
in it is individually legitimate, and only the browser knows whether a human touched the note
(`project-resources.md`).

`GET /global-notes/scratchpad` returns the fixed global Scratchpad.
Before the first save it returns an editable `missing` payload with empty Markdown and revision `missing` without creating a file.
`PUT /global-notes/scratchpad {markdown, revision}` writes `<data_dir>/notes/items/scratchpad.md` with the same 1 MiB body limit and optimistic revision contract as Project notes.
Other global note IDs are rejected; Scratchpad has no create, rename, or delete route.

`GET /search` recursively finds files by name and/or UTF-8 content beneath the canonical root,
reusing the same ignore rules as the browser and running off the event loop.
`mode` selects `names`, `contents`, or `both` (invalid values fall back to `names`); content matching skips binary and oversized files.
It returns `{items: [{path, name, match: name|content, line, snippet}], truncated, truncated_reason, stopped_at, scanned_files, scanned_bytes}`, with name matches sorted before content matches and bounds on files visited, bytes read, per-file size, and result count.
The work counters support diagnostics without recording the query text.

Paths are relative to the canonical root and may not escape it. Note writes, renames, and deletes
are revision checked. `POST /resources` creates exactly one empty file or directory in an
existing contained parent. `name` is a leaf, not a path; Windows-invalid/reserved names and the
Project control directories `.git`/`.swe-mux` are refused. Creation is exclusive and returns
`409 resource_exists` rather than overwriting any existing filesystem entry. The response is
`{name, path, parent, kind, size, hidden}`, where `hidden` reports the effective ignore rules.
`GET /file` classifies the representation as text, delimited text, image,
or unsupported. Text and delimited-text reads are capped at 2 MiB. Allowlisted PNG, JPEG, GIF,
and WebP reads are capped at 16 MiB and carry verified dimensions, frame count, MIME type, and
revision. `GET /file/content` requires that revision and serves only an image that passes the
format, extension, dimension, pixel, and frame checks; stale revisions return
`409 revision_conflict`, and refused content returns `415 image_unavailable`. Reveal opens the host file manager; Windows selects files and
raises the resulting Explorer window. Global ignore actions persist the resource basename;
Project ignore actions persist the Project-relative path. Watch leases last 45 seconds, accept
at most 64 directories, and are non-recursive; open resource tabs renew them every 30 seconds.

The file, file-content, write, reveal, and watch routes accept an optional exact absolute `worktree` root.
The daemon verifies that root against `git worktree list` for the Project repository on every request, then applies the existing relative-path containment checks beneath that root.
The option does not change Project ownership and is not accepted by browsing, search, create, or ignore routes.
Unknown, removed, nested, or cross-repository roots return a typed `worktree_not_found` or `invalid_worktree` error instead of falling back to the canonical Project root.
File change events and watch replies include the exact `worktree` root so identical relative paths in sibling worktrees remain isolated.

Successful Project note creates, writes, renames, and deletes emit
`note_changed {scope: "project", project_id, note_id, revision}`.
Successful Scratchpad writes emit `note_changed {scope: "global", note_id: "scratchpad", revision}`.
Clean open editors refetch on a different
revision and after event-stream reconnect; editors with local pending/in-flight/error/conflict
state retain their text and continue through optimistic conflict detection. The event contract
provides live follow, not concurrent-edit merging.

## Agent Context

```text
GET  /projects/{project_id}/agent-context[?refresh=1]
GET  /projects/{project_id}/agent-context/sources/{source_id}
POST /projects/{project_id}/agent-context/sources/{source_id}/reveal
POST /projects/{project_id}/agent-context/sync/preview   {direction}
POST /projects/{project_id}/agent-context/sync           {direction, source_revision, target_revision}
POST /projects/{project_id}/agent-context/link/preview   {direction}
POST /projects/{project_id}/agent-context/link           {direction, source_revision, target_revision}
POST /projects/{project_id}/agent-context/unlink         {source_id, target_revision}
POST /projects/{project_id}/agent-context/restore        {backup_id, target_revision}
```

`direction` is a descriptor-declared source-to-target pair shared by copy and link operations.
Inventory returns every harness-declared Project-root instruction item, their normalized `linked | in_sync | different | missing` comparisons,
descriptor-declared global instruction sources, provider rows with complete `item_count`, and the newest valid
restore-point manifests. Source/provider status is typed:
`available | missing | disabled | unsupported | unreadable | too_large`. Claude learned memory
items and root instructions carry opaque source ids.
`revealable` marks an existing regular file or a safe managed Project-root instruction link, and no route accepts a path.

Inventory is memoized per Project on a stat signature - path, `st_mtime_ns`, and size - over exactly the
files it reads, plus the Claude memory directory and `~/.claude/settings.json`; an absent file is part of
the signature, so one appearing invalidates rather than reading as unchanged. `refresh=1` bypasses the
memo outright and is what the tab's rescan control sends, because a stat signature cannot see a same-size
rewrite landing in the same nanosecond and "rescan" has to mean rescan.

Source reads return `{source, text}`, are UTF-8, and are 512 KiB bounded.
Global instruction and memory symlinks are always refused.
A Project-root instruction link is followed only when it is relative, names exactly another descriptor-declared root instruction file, and resolves directly to an existing regular file.
Instruction sources carry `scope: project | global`; resolved global host paths never
cross the API. Inventory caps Claude memory rows at 128 direct Markdown children while
`item_count` reports the complete count. Codex returns an explicit provider status and no files
until its CLI publishes a stable project-memory file inventory; the daemon does not expose
private database rows.

Reveal re-resolves the opaque source ID, refuses missing and non-file targets, and applies the same managed-link allowlist as reads.
Managed links reveal the canonical file through the same OS launcher as the Project file browser.
Windows Explorer selects the file, and other platforms retain the shared launcher's native behavior.

Copy and link previews remain Project-root-only.
Each returns a bounded unified diff plus `source.revision` and `target.revision`, with `missing` as the absent-target sentinel.
Commit succeeds only while both revisions still match, otherwise it returns `409 {code:"revision_conflict"}`.
Copy completely overwrites the destination, preserves its CRLF/LF convention and mode, and refuses a source or destination symlink.
Link keeps the selected source as the canonical regular file and atomically replaces the destination with a relative symlink to its descriptor filename.
The link endpoint does not elevate privileges.
On Windows, an unavailable symlink capability returns a normal validation error with a Developer Mode or privilege hint and leaves both instruction files unchanged.
Unlink requires the current link revision and atomically materializes the canonical content into the linked filename.
Link reversal requires unlinking first.
Every copy, link, unlink, and restore creates a typed data-dir restore point for the prior missing, regular-file, or managed-link entry.
Restore is guarded by the destination revision and creates its own undo restore point.
A restore point can remove a later-created path, restore exact bytes and mode, or recreate a revalidated managed link.
Successful writes emit `agent_context_changed` with operation `sync | link | unlink | restore`.
See `features/agent-context.md` for portability and editor-save caveats.

## Prompt templates

```text
GET    /prompts[?project_id=][&all_projects=1]
POST   /prompts
PUT    /prompts/{scope}/{template_id}
DELETE /prompts/{scope}/{template_id}
POST   /prompts/{scope}/{template_id}/use
PATCH  /prompts/{scope}/{template_id}/favorite
```

Scopes are `global | project`. Writes are revision checked; same-ID global/Project conflicts
are returned explicitly. Each item names its owning Project (`project_id`, `project_name`;
null for global) and the response lists the Projects it read a library for. `all_projects=1`
widens the read to every registered Project that admits Project templates - a management view
only, because the unwidened listing is what an Action layout pins from and must stay confined
to the focused Project. Template bodies are bounded inert UTF-8 text and terminal control
characters are rejected. The browser's Insert action uses terminal paste semantics and never
adds Enter or submits.

## Prompt queue (Phase 4) and its Phase 5 callers

The target view exposes `inbox` and `delivered_by` on each row.
The hook route accepts `X-Mux-Inbox: 1` on a live helper request and `InboxAck` with the returned receipt after the helper flushes stdout.
The [inbox contract](features/agent-inbox.md) defines the new MCP calls and their scopes.

```text
GET    /queue                                       per-target aggregates
GET    /queue/messages?target_session_id=           one target's ordered queue, plus
                                                     target.delivery_readiness (same shape as
                                                     the session summary; null when the
                                                     session is gone) so opening the Queue tab
                                                     paints no verdict it must correct
POST   /queue/messages                              {target_session_id, body, armed?, insert_after?,
                                                     constraints?, correlation_id?}
                                                    constraints: {not_before?, expires_at?,
                                                     delay_seconds?, delivery?: when_idle|now}
                                                    - "now" asks for mid-turn delivery, human
                                                    senders included (the composer's Mid-turn
                                                    toggle); when_idle is never persisted
PATCH  /queue/messages/{message_id}                 {body, revision} | {armed} | {after} |
                                                     {retarget_session_id} | {constraints}
                                                    constraints replaces the whole object -
                                                    callers merge over the item's existing one
DELETE /queue/messages/{message_id}                 erase and hide; 409 while delivering
POST   /queue/messages/{message_id}/cancel          {kind: cancelled|skipped|revoked}
GET    /queue/messages/{message_id}/deliveries      audit rows (no prompt text)
POST   /queue/send-next                             {message_id, revision, idempotency_key?, confirm?}
POST   /queue/send-all                              {messages: [{message_id, revision}, ...],
                                                     idempotency_key?, confirm?}
                                                    several messages as one prompt; -> {status,
                                                     batch_id, messages, bytes, confirmed, ...}
GET    /queue/export?target_session_id=[&redact_secrets=0]

GET    /queue/auto                                  master switch, pause, default-on conversation
                                                     grants/overrides, per-row lapse audit and
                                                     reply window,
                                                     counters, promotion criteria
POST   /queue/auto/pause                            {paused}   emergency disable
PUT    /queue/auto/sessions/{sid}                   {enabled?, ttl_minutes?, max_sends?,
                                                     accept_agent_messages?,
                                                     accept_agent_interjections?}
POST   /queue/auto/report-unsafe                    {note}     operator review input
GET    /queue/mailbox?author=all|non_human|human    application-wide authorship view
                         [&project_id=...]
                         [&target_session_id=...]    server-side target filters
```

The typed daemon operations of the persistent manual prompt queue — the daemon owns
ordering, revision checks, readiness, target identity, and audit; the browser is one caller
(`features/prompt-queue.md`). Targets are live Claude/Codex sessions only. Messages carry
states `draft | armed | blocked | delivering | sent | failed | cancelled | stranded`; edits
increment `revision` and are refused for sent/delivering items. `send-next` atomically
re-checks pending state, the exact revision the caller last saw, and strict head-of-line
order, then target liveness/agent-run identity and delivery readiness immediately before the
PTY write. Typed refusals carry a machine `code`: `head_of_line_blocked`,
`revision_conflict`, `delivery_not_safe` (retryable with `confirm: true`),
`delivery_protected` (approval/Q&A/identity — never overridable), `target_ended` /
`target_run_replaced` (the message is stranded, not retargeted — an in-CLI `/clear` or `/new`
reaches this path too, via `agent_conversation_rolled`). `send-all` runs the same checks over
the messages it is given, which must be exactly the queue's leading pending ones in order, and
is all or nothing; it adds `queue_order_changed`, `invalid_batch` (400: an empty list, a repeat,
or two queues), `command_in_batch` (carries `command` and `message_id`) and `batch_too_large`
(`features/prompt-queue.md`). A repeated
`idempotency_key` replays the recorded outcome instead of delivering twice. Delivery audit
rows and `queue_updated`/`queue_delivery` events never carry the prompt body; export redacts
credential-shaped bodies unless the caller opts out.

Phase 5 adds two more refusal codes — `delivery_not_due` (a scheduled item; the item keeps
its state and "Send now" overrides) and `delivery_expired` (cancelled, never delivered
late) — plus `confirm_requires_user`, which refuses a confirmation from a non-human
initiator. `sender_kind` is derived from the transport (`user` on loopback, `remote_user`
from an authenticated remote device) and never read from the body; `initiator` (`user` |
`auto`) is recorded on every delivery attempt. The `/queue/auto*` routes carry runtime
policy, not config: live agent runs receive bounded default-on rows, while explicit opt-outs
and the pause survive a restart and depend on no provider
(`features/auto-delivery.md`).
Each per-session row carries `lapse` while its grant is off *for idleness* - when it fired,
how long the conversation had been idle, the window it was measured against, and how many
messages it left waiting - because a lapse is the one disable with no act behind it and so
the one nobody can look up afterwards; fields are individually null on a row that lapsed
before the audit existed, and the whole block is cleared when the grant returns.
A row carries `reply_window` while an active exchange is holding that lapse off; the block
authorizes nothing, every other gate still decides each send, and the policy block reports the
bound as `reply_window_minutes`.
It names its evidence in `kind`: `"message"` carries the peer, the thread, its expiry and the
thread's used/limit message counts, while `"land"` carries the open land request holding it -
`request_id`, `branch`, `state` - with null thread fields, because what bounds that one is the
request reaching a terminal state rather than a thread budget (`features/land-queue.md`).
A client reading an unrecognised `kind` treats it as `"message"`, which is the shape every row
had before the field existed.
`/queue/mailbox` is an application-wide view over the same message rows, partitioned by authorship rather than inbox/outbox direction and optionally filtered by Project or target session before its result limit (`features/agent-messaging.md`).
Its view also carries a `spawn_requests` list and, since Phase 7.6, a `control_requests` list of drafted interrupt/end approvals awaiting a human, each sorted newest-first and bounded.
A spawn row carries `model` (`''` when the request named none), because approving is agreeing to it.
It backs the **fleet queue** surface; the route keeps its original name because renaming a daemon path for a UI rename would be a breaking change bought with nothing.

## Clipboard history

```text
GET    /clipboard
POST   /clipboard                        {text, source?, session_id?, project_id?, device?}
DELETE /clipboard[?include_pinned=1]
GET    /clipboard/{entry_id}
PATCH  /clipboard/{entry_id}             {pinned}
DELETE /clipboard/{entry_id}
```

`GET /clipboard` returns the ring's settings (`enabled`, `persist`, `limit`, `entry_max_chars`,
`retention_hours`, `redact_secrets`, `count`) plus entries carrying **previews only** — a
single-line, whitespace-collapsed 180-character label with character/line counts, provenance
(`source`, `session_id`, `project_id`, `device`) and `pinned`. The copied text is returned only
by the per-entry `GET`, so a long history never ships in the list payload.

`POST /clipboard` is the capture path used by the browser's boot-installed hooks. It always
answers `{stored, reason, entry}` and never errors on a refusal: `stored:false` with reason
`disabled | empty | too_large | secret`, `promoted` when identical text already existed (the
existing entry moves to the front instead of duplicating), `stored` otherwise. Mutations emit a
`clipboard_changed` event whose payload deliberately carries no text — those events are persisted
in the history event log, which would defeat the memory-only default.

Pinned entries are exempt from eviction, retention, and an ordinary `DELETE /clipboard`.

## Sessions

```text
GET    /sessions[?project=&state=&backend=]
POST   /sessions
GET    /sessions/{id}
PATCH  /sessions/{id}
POST   /sessions/{id}/read
POST   /sessions/{id}/title/regenerate
POST   /sessions/{id}/standing-activity/clear
POST   /sessions/{id}/pane-hint/claim           -> {hint} and clears it atomically
GET    /sessions/{id}/approvals
PUT    /sessions/{id}/approvals                 {mode: wait|allowlisted|allow_all, set_by?}
  POST   /sessions/{id}/approvals/approve-once    {fingerprint?}
  POST   /sessions/{id}/stand-down
  POST   /sessions/{id}/resume
  GET    /sessions/{id}/restart                 -> restart eligibility (reads only)
  POST   /sessions/{id}/restart                 {force?} human callers only
  DELETE /sessions/{id}
POST   /sessions/{id}/input
GET    /sessions/{id}/branch-points[?limit=]
POST   /sessions/{id}/branch          {name?, target_session_id?, direction?, from_message_id?, mode?}
POST   /sessions/{id}/broadcast-set
POST   /broadcast/input
POST   /sessions/{id}/attachments   multipart `file`; X-Mux-User-Gesture: terminal-attachment
POST   /sessions/{id}/media         legacy image-only compatibility route
GET    /sessions/{id}/last-reply
GET    /sessions/{id}/transcript[?limit=&before=|?since=&generation=&oldest=]
GET    /sessions/{id}/transcript/tool-calls?message_id=|trailing=1
GET    /sessions/{id}/skills[?refresh=1]
GET    /sessions/{id}/agent-environment[?refresh=1]
POST   /sessions/{id}/agent-environment/mcp-tools   {server, refresh?}
POST   /sessions/{id}/runtime-inventory             X-Mux-Hook-Secret; loopback-only
```

`GET /sessions/{id}/branch-points` lists where this conversation can be forked. Every "nothing to
offer" case answers `200` with a `reason` rather than an error status, because opening the picker
on a pane that has not spoken yet is an ordinary thing to do:

```
{session_id, backend, conversation_id, strategy, from_message, truncated,
 reason: null|not_agent|no_transcript|unreadable|dialect_unsupported|strategy_has_no_points,
 points: [{message_id, ordinal, role, ts, text, default_mode,
           modes: {before: {eligible, reason}, after: {eligible, reason}}}]}
```

`default_mode` follows the role, because the two cuts are opposite acts on opposite kinds of
message: a prompt is a thing to redo (`before`), an agent reply a thing to continue from
(`after`). Eligibility is per point, not per harness — the same conversation offers a legal cut
after one reply and an `unanswered_tool_calls` refusal after the next. An `acp_fork` or
`app_server_fork` harness forks whole turns, so its refusal is `turn_unfinished`. `truncated` bounds only
which cuts can be *named*: a fork always carries the conversation from its first byte.

`POST /sessions/{id}/branch` forks the conversation and returns
`201 {session, source, strategy, fork, seed_text}` with the new pane already attached to the
Project layout. `from_message_id`/`mode` are accepted only where `from_message` is true and
default to the newest point, except for Codex, which with no point named is copied as it stands and
reports `mode: "now"` with a null `cut_offset`; `name` overrides the derived `B<n>-<source subject>`
(`sessions.md`); `fork` reports `{conversation_id, from_message_id, mode, cut_offset,
records_written, records_dropped, attachments_copied, bytes_written}`; `seed_text` is the prompt a
`before` cut excluded, for the client to place in the new pane's composer. It emits
`session_branched` carrying `original`, `branch_id`, `sibling_id`, `strategy`, `from_message_id`,
`mode`, `records_written`, `attempts`, and `duration_ms`, and records a `branch` lineage edge
carrying the cut and a bounded excerpt of the message it was made at. The
refusals are all distinguishable, and none of them leaves a half-made pane behind:

`strategy` is `transcript_fork`, `acp_fork`, `app_server_fork`, or `cli_fork` for a Codex too old for the third.
A CLI fork may return before its native id is discovered: event `branch_id` and lineage `branch_conversation_id` are then null, never the parent's id.
A failed CLI fork reports `branch_sibling_failed` with null `conversation_id`, because no new conversation has been confirmed.

| Code | Status | Meaning |
| --- | --- | --- |
| `not_agent` | 422 | The backend has no observable transcript |
| `branch_unsupported` | 422 | The harness declares no `branch_strategy` |
| `branch_point_unsupported` | 422 | A point was named for a harness that can only fork from now |
| `bad_mode` | 422 | `mode` was neither `before` nor `after` |
| `source_busy` | 409 | `cli_fork` only: the pane is mid-turn or holding an approval dialog |
| `source_not_live` | 409 | `cli_fork` only: the pane has ended |
| `source_composer_dirty` | 409 | `cli_fork` only: the pane has unsent composer text |
| `native_id_missing` | 409 | No conversation id to fork from yet |
| `no_transcript` / `unreadable` / `dialect_unsupported` / `no_messages` | 409 | Nothing forkable to read |
| `branch_point_unknown` | 409 | The named message is not in the conversation's current window |
| `unanswered_tool_calls` | 409 | A cut there would leave a tool call unanswered, and the provider rejects such a conversation |
| `turn_unfinished` | 409 | `acp_fork` and `app_server_fork` only: the agent's turn had not ended there, and the CLI forks whole turns |
| `outside_window` | 409 | Nothing precedes that message to cut after |
| `empty_prefix` / `source_too_large` / `fork_id_taken` / `source_unreadable` | 409 | The writer refused the source (`transcript_fork.ForkRefused`) |
| `cli_missing` / `cli_too_old` / `fork_unavailable` | 409 | `acp_fork` and `app_server_fork` only: the CLI is not installed, is below the version that forks safely, or does not offer a fork |
| `fork_failed` / `fork_timed_out` | 409 | `acp_fork` and `app_server_fork` only: the CLI refused, stopped, or did not answer in time |
| `fork_point_ignored` / `fork_unverified` | 409 | `acp_fork` and `app_server_fork` only: the CLI's copy was cut elsewhere, or could not be read back; it is not opened |
| `fork_write_failed` | 500 | The fork could not be written |
| `branch_sibling_failed` | 503 | The branch exists but its pane would not stay up; carries `conversation_id` so it can be reopened from History |

`GET /lineage[?run_id=]` returns the edges touching a run, each decorated with its two
endpoints: `{parent, child}` where an endpoint is `{name, live, known, session_id?}`. Naming is
the daemon's because an endpoint is a *run* in one of three states a client cannot see - a live
session, an ended History row, or a deleted one. `known: false` is reported rather than the edge
being dropped, because the edge still records that the fork happened.

`POST /sessions/{id}/title/regenerate` accepts no body and returns `202 {ok:true}` after emitting
an asynchronous `title_regenerate_requested` event. It is limited to live auto-named Claude/Codex
runs; ended, shell, and manually named sessions are rejected. Provider and budget failures remain
visible through automation diagnostics and never block the agent lifecycle.

`POST /sessions/{id}/read` returns `{id, turn_seq, read_turn_seq, read_at, unread_pin}` and takes
one of three bodies, because its two writers - the dwell timer and the user - must not be able to
impersonate each other:
- `{turn_seq?: number}` (the session's current `turn_seq` when omitted, and an empty body is the
  same thing) is the **implicit** acknowledgement written on a dwell timer whenever a human is
  looking at a pane. Monotone and clamped to the counter the daemon has actually reached - a
  device that is behind cannot un-read what another cleared, and no client can acknowledge a turn
  that has not happened and silently swallow the next real one. Refused outright while
  `unread_pin` is set.
- `{read: true}` is an **explicit** read: it clears `unread_pin` and acknowledges every counted
  turn. Written by the menu item, and also by a client whose user has returned to a pane they
  marked unread - see below.
- `{read: false}` is an **explicit** unread: it sets `unread_pin` and rolls `read_turn_seq` back
  to just before the latest counted turn. This is the only write in the system that moves the mark
  backwards, and the pin is what keeps the dwell timer from undoing it on a pane that is still on
  screen. The daemon retires the pin when the session next completes a turn.

The pin's other end is **the client's** call, because only a client knows which panes are on
screen. It holds the pin for the visit it was set in and releases it once that session goes off
screen; the next dwell on a released pin is written as `{read: true}` rather than as a cursor
(`sessionAttention.ts`, `trackPinVisits`). The daemon's refusal of the implicit shape is therefore
narrower than it looks: it stops the marking visit's own timer, not every timer thereafter.

The mark is acknowledged for the **user**, not for one browser: it lives on the session record, so
it follows every device and survives a reload.
A no-op call emits nothing; a real one publishes a session update and a `session_read` event
(carrying `turn_seq` and `unread`) so other devices converge.
Separate from `PATCH /sessions/{id}` because the dwell-timer path must not carry that route's
history metadata write.

`POST /sessions/{id}/stand-down` accepts no body, writes durable inactive intent, terminates the complete process tree, and returns the retained session snapshot with `state="exited"`, `inactive=true`, and `inactive_since`.
The row and layout leaf remain present.
The operation emits `session_stood_down {session_id, backend, duration_ms}`.

`POST /sessions/{id}/resume` accepts no body and is valid for an inactive session or a retained ended agent.
An agent delegates to the shared conversation-resume authority; an inactive shell replays its recorded executable, argv, cwd, environment, and completion mode.
The daemon proves the replacement live, replaces the old terminal identity in the Project layout, discards the old session identity and recovery row, and returns `201 {session, replaced}`.
Failure before layout replacement leaves the retained session intact.
Inactive success emits `session_resumed_from_inactive {session_id, replaced, backend, agent_run_id, recovered, duration_ms}`.
Other ended-agent success emits `session_resumed_from_ended` with the same payload.

`GET /sessions/{id}/restart` reads the same assessment the restart enforces and changes nothing: `{session_id, eligible, code, reason, force_allowed, blockers: [{code, message, forceable}], would_lose: [message]}`.
`code` and `reason` are the first blocker's, or `null` when eligible.
`would_lose` lists the forceable blockers' sentences, which is what a confirmation shows.
A shell or an ended session answers from the record alone without reading history, the transcript or the queue.

`POST /sessions/{id}/restart` replaces a live agent's process without leaving its conversation (`features/sessions.md`).
The body is optional; only `{"force": true}` overrides, and it overrides only the activity blockers.
A caller carrying an agent session's identity is refused with 403, and the operation is not on the MCP surface.
A refusal is `409 {error, session_id, eligible: false, code, reason, force_allowed, blockers, would_lose}`, written before anything is stopped.

| Code | Forceable | Meaning |
| --- | --- | --- |
| `not_agent` | no | Not an agent harness with an observable transcript. |
| `session_ended` | no | Already ended; use Resume. |
| `session_inactive` | no | Stood down or cold; use Resume. |
| `restart_in_progress` | no | Another restart of this session is running. |
| `remote_boundary` | no | The terminal runs outside the local host boundary. |
| `conversation_unknown` | no | No native conversation id, a placeholder id, or no history run. |
| `conversation_unproven` | no | The transcript binding is still provisional. |
| `transcript_stale` | no | Observation has lost the transcript. |
| `history_unavailable` | no | The history run row is missing. |
| `transcript_unavailable` | no | No readable transcript on disk. |
| `hosts_daemon` | no | The session hosts the running daemon. |
| `project_missing` | no | The owning Project no longer exists. |
| `agent_working` | yes | A turn is in flight or starting. |
| `awaiting_input` | yes | An approval or question is pending. |
| `background_work` | yes | Background tasks, subagents, loops or crons are running. |
| `unsent_input` | yes | Composer text or an unsubmitted delivery would be lost. |
| `recent_input` | yes | The operator typed within the last three seconds. |
| `queue_pending` | yes | Queued messages bind to this session id and would strand. |
| `land_in_progress` | yes | An auto-merge request from this session is still open. |

Success is `201 {session, replaced, graceful, overridden, exit_ms, settle_ms, resume_ms, layout_ms, duration_ms}`, where `overridden` lists the blocker codes `force` bypassed and `graceful` is false when the hard stop was needed.
The old session ends with reason `restarted`, the daemon waits for its teardown to settle, and the shared resume authority opens the same conversation into the same pane under the layout revision.
It emits `session_restarted {session_id, source, replaced, backend, agent_run_id, graceful, forced, overridden, attempts, exit_ms, settle_ms, resume_ms, layout_ms, duration_ms}`.
A failure after the old process ended returns `{error, code, stopped: true, session_id}` and leaves the ended pane in place for an ordinary Resume.
Its code is `restart_settle_timeout` (503), the resume authority's own code and status, or `restart_replace_failed` (409 when the Project vanished or three layout writes in a row lost a revision race, 500 when the layout write failed otherwise; both stop the replacement).
A client layout write during the resume, including one that already placed the replacement, is built upon rather than refused: the swap re-reads the layout per attempt and moves an early placement into the old pane's slot.
`ProjectManager.update` raises the stale-revision refusal as `projects.LayoutRevisionConflict`, a `ValueError` subclass, so routes still answer it as before and a daemon-side writer can tell a lost race from an invalid layout.
Each failure emits `session_restart_failed {session_id, source, backend, code}`.
Bookkeeping after the layout write (the lineage edge, the recovery row) is logged on failure and never turns a completed swap into a reported failure.

`POST /sessions/{id}/standing-activity/clear` takes an optional
`{kind?: 'loop'|'cron'|'background_tasks'|'subagents'}` (the whole set when omitted or when the
body is absent) and returns `{ok, cleared, standing_activity}`. It **retracts only**: annotations
are not states, so this cannot move `state`, `awaiting_reason`, or `delivery_state`, and it cannot
assert activity. An unknown `kind` is rejected. Every clear is ledgered with evidence `manual` and
drops the run-scoped launch bookkeeping, so a later duplicate completion cannot decrement a fresh
annotation (`design/features/status-detection.md`).

`GET`/`PUT /sessions/{id}/approvals` read and set what mux answers on this conversation's behalf
(`design/features/approvals.md`). Both return the same body:

```ts
interface ApprovalStatus {
  supported: boolean            // this harness can answer a permission request through a hook
  enabled: boolean              // the install master switch
  ceiling: ApprovalMode         // the strongest mode this Project permits
  rules: string[]               // what `allowlisted` would resolve against right now
  rules_source: 'project' | 'default'
  unavailable: string | null    // why no mode above `wait` can be selected, phrased for display
  ttl_seconds: number
  max_auto: number
  policy: ApprovalPolicy        // the stored grant
  effective_mode: ApprovalMode  // what is actually in force
  modes: ApprovalMode[]
}
```

`policy.mode` and `effective_mode` are both present and answer different questions: an expired
grant, or one made against a conversation since replaced, reports its stored mode *and* an
effective `wait`, because "it lapsed" reads differently from "it was refused".

`PUT` refuses with a named code rather than silently downgrading: `invalid_mode` (400),
`approvals_unavailable` (409, the install switch, an unsupported harness, no live conversation,
or a Project ceiling of `wait`), `above_ceiling` (409), and `empty_allowlist` (409). Setting
`wait` is never refused — taking authority back must not depend on the install switch, the
Project ceiling, or the conversation still being the one the grant was made against.

`POST /sessions/{id}/approvals/approve-once` answers the approval the session is showing, once.
It is not a mode. It re-checks the agent run, this session's own screen still classifying as an
approval, and the supplied `fingerprint` when present, then writes one `\r`; it refuses with
`no_approval` (409) or `fingerprint_changed` (409). The browser routes through the daemon rather
than writing Enter itself because only the server can make those checks.

```ts
interface SpawnRequest {
  project_id: string
  backend?: 'shell' | 'claude' | 'codex'
  name?: string
  profile_id?: string               // a launch profile whose own backend must match
  executable?: string
  argv?: string[]
  resume_native_id?: string
  cwd?: string                      // must resolve inside the owning Project root
  env?: Record<string, string>      // ≤ 64 entries; scalar values stringified
  completion_mode?: 'interactive' | 'one_shot'
  seed_text?: string                // agent backends only; ≤ 500k chars; the agent RUNS it
  stage_text?: string               // agent backends only; ≤ 500k chars; parked unsent
  model?: string                    // agent backends only; ≤ 100 chars; the CLI's own spelling
}
```

`project_id` is required. `worktree` and unknown fields are rejected. Session PATCH rejects
Project ownership changes.

`cwd` defaults to the owning Project root and may name a subdirectory of it (a task that runs
in `./frontend`). Containment is enforced in the spawn handler, which is the only layer that
knows which Project owns the request: the value is resolved (relative against the root,
symlinks collapsed) and rejected if it lands outside. One allow-listed exception, and only
for spawns: a path that `git worktree list --porcelain` reports as a worktree of the
Project's own repository is admitted even though it sits outside the root, because a
parallel agent checkout is the same codebase on another branch. Git is the authority, so no
arbitrary absolute path qualifies; only worktree roots do; and the query runs only after
plain containment has already failed. Project Actions do not get this exception
(`features/git.md`). `env` merges over the launch profile's
environment and under mux's own identity variables, so a spawned shell can never present
another session's hook credentials.

`profile_id` is accepted for every backend, not only `shell`. The named profile must declare
the backend the request asked for, and it may not set argv the adapter builds for itself; both
refusals live in `resolve_agent_profile` rather than in this contract, because parsing cannot
see the profile (`features/launch-profiles.md`). With no `profile_id`, an agent spawn applies
the Project's default for that harness when it has a usable one. Both exist because a Project Action step declares its own
directory and environment; encoding them into `argv` instead is what previously forced a
swe-mux executable into every task's process tree.

`argv` is appended after the adapter's own flags, so for an agent backend it becomes the CLI's
trailing positional prompt: that is how a session is seeded with a first message without
writing into a TUI that is not ready for input. `seed_text` is the preferred seeding field
and removes the former client-side 20,000-character ceiling: the daemon inlines a body at or
under that bound into argv itself (with the leading-dash guard) and stages a longer one into
the workspace at `.swe-mux/seeds/` (gitignored, aged out after 14 days), seeding a short
prompt that reads the staged file — which also removes the quoting-inflation risk a long
Windows command line carries.
Because the seed rides argv, the agent runs it: `seed_text` submits by construction and can
never leave text waiting for review.

`model` names the model the new session's CLI should run, in that CLI's own spelling (an
alias like `opus`, or a full id).
It is a name rather than argv because whether a model can be chosen at all - and which names
are accepted - is a per-harness declaration (`features/backends.md`), so the daemon maps it
and refuses before anything spawns: an explicit `backend: 'shell'` is refused at parse, and a
harness that declares no model argument, or a name it would not recognize, is refused once
the backend has resolved through the Project's defaults.
The request's model **replaces** any the global harness arguments or the launch profile set
rather than joining it, because two `--model` flags on one command line is a per-CLI coin
toss (`features/launch-profiles.md`).
The refusal is a 400, not a session that starts and dies with the flag echoed back at it.
The resolved value is retained on the session record as `model_requested` and published in
its snapshot, which is what `model_status` on the MCP session reads (`features/mux-mcp.md`)
- the argv is not a readable answer to "what did this launch ask for", and re-parsing one to
recover a field is a derivation that goes wrong quietly.

`stage_text` is the stage-without-send counterpart, mutually exclusive with `seed_text`.
The daemon spawns the session, waits up to 15 s for it to read `idle` (a fresh Claude
composer arrives in ~1 s), then writes a bracketed paste with no carriage return through the
operator-input path, so composer shadowing and delivery-readiness accounting see the parked
text as partial input.
Nothing is submitted; the operator reviews and presses Enter.
A session that never reads ready still gets the paste — the PTY buffers input written before
the CLI listens — and the `spawn_text_staged` event records `ready: false` for that case.
The spawn response returns after staging completes, and a session that dies before staging
fails the request rather than reporting a spawn that silently lost its text.

`POST /sessions/{id}/input` is the only raw-input path that reaches a session whose pane is
not mounted in the caller's browser; the browser uses it for composer fill (insert without
submit). A multi-line body must arrive wrapped in bracketed paste (`ESC[200~` … `ESC[201~`,
newlines as CR) or the agent composer submits at every line. Actual message *delivery*
(paste + submit) to a live agent goes through the prompt queue's `POST /queue/send-next`,
which performs both writes daemon-side with the same evidence accounting.

Two shared typed daemon operations added in Phase 7.6 stop or end a running agent, and the browser, CLI, and MCP `interrupt`/`end_session` tools all call them so no path skips the accounting.
The interrupt operation writes the harness interrupt byte through the same operator-input helper (correct `input_revision`/`terminal_input` bookkeeping), leaving the session alive.
The graceful-end operation types the harness's own exit sequence (the adapter `graceful_exit_keys()`, carried on the PTY as `graceful_exit`) only when the CLI is proven to sit at an empty prompt, waits `session_control_graceful_timeout_s` for the CLI to tear itself down, and falls back to the hard stop on timeout.
Any other state - an awaiting dialog of any reason, a turn in progress, a draft or an unsubmitted delivery in the composer, no proof either way - is a hard stop that types nothing, not even an interrupt, because a key typed into a dialog answers it (`features/sessions.md`, "Ending a session types nothing into a dialog").
Its result carries `graceful` and `mode_reason`, the decision's stable reason (`at_empty_prompt`, `awaiting_approval`, `turn_in_progress`, `composer_holds_draft`, `graceful_exit_timed_out`, ...).
It stamps `SessionRecord.requested_end_reason` first, so an agent-initiated end records `agent_ended` even when the CLI exits on its own (`features/sessions.md`, `features/mux-mcp.md`).

`POST /sessions/{id}/attachments` accepts exactly one multipart file for a live Claude/Codex
session and returns `{id, name, path, relative_path, reference, kind, media_type, bytes}`. Storage
is under the owning Project's `.swe-mux/attachments/`, except that an agent spawned at an
out-of-Project Git worktree uses that validated worktree root. General files are limited to
25 MiB; content-verified PNG/JPEG/WebP/GIF inputs use `kind: "image"` and a 10 MiB limit. Per
session limits are 32 files and 100 MiB. The explicit gesture header is required. The older
`/media` route keeps its image-only gesture headers and response compatibility, but now delegates
to the same persistent workspace storage. Neither endpoint writes to the PTY; the browser inserts
the returned reference as unicast draft input without submitting it.

`GET /sessions` adds a compact, read-only `delivery_readiness` object with
`state: safe|blocked|unknown`, `reason` (always the first of `reasons`), the full `reasons`
list, the `protected` subset that no per-send confirmation can override, `interject_state`,
`observed_at` in epoch seconds, and `authorized: false`. It is not accepted on writes.
`protected` is computed by the same helper `send_next` refuses with, so a surface can say
"this will be refused no matter what" before the press rather than only after it.
`observed_at` is load-bearing rather than decorative: clients preserve the last known
readiness across raw PTY snapshots, so without a stamp a minute-old verdict renders
identically to a current one.
Rows carry `unsent_input` — `{since}` in epoch seconds, or absent — the daemon's estimate that
text is sitting unsent in that session's composer, derived from the bytes every operator path
writes to the PTY and re-anchored by any current pane `composer_reading`
(`features/terminal-input.md`).
It is present only while something is there, so presence is the whole signal, and the character
count behind it is deliberately not published: it is inferred from keystrokes and a number on
screen would be read as a measurement.
It is process-scoped — a daemon restart forgets it, because the byte history it comes from does
not survive one — and cross-device, because it describes the PTY rather than a client.
`composer_input_changed` (`session_id`, `source`, `pending`) announces the empty/non-empty
crossing and nothing between.
Every `GET /sessions` row and every PTY `state`/`update`/`exit` snapshot carries
`_snapshot_generation`, `_snapshot_revision`, and `_snapshot_enriched`.
The generation identifies one daemon process, the revision orders one session inside that generation, and the enriched flag identifies REST rows that authoritatively carry generated-title and delivery-readiness presentation fields.
Clients reject lower revisions from the same generation, accept a new generation even when its revision resets, and preserve enriched fields when applying a raw PTY snapshot for the same agent run.
`GET /sessions/{sid}` serves exactly the row `GET /sessions` serves for that session - the same ordering envelope, `delivery_readiness`, `unsent_input`, and generated title - so a client that re-reads one row because an event said only that row moved merges it like any list row.
An unknown session is a 404.

**Row patches on events.** An event that changes a few fields of one session's row may carry them whole, so a client writes them in place instead of re-reading anything:
`patch` is `{field: value}` with each value exactly as the session snapshot serializes that field, and `session_revision` is the revision `publish_update` stamped when it made them, in the generation the `/events` socket announced in `events_hello.daemon_generation`.
A snapshot at or past that revision already contains the values; one before it must not roll them back.
`git_changed` carries `patch.git` for a session's checkout and `harness_status` carries `patch` over `harness_status`, `context_window`, `context_pct`, `context_peak_pct`, and `cost_usd` - every row field the status line can write (`harness_status.CLAUDE_STATUS_ROW_FIELDS`).
The Project-level `git_changed {project_id}` names no session and carries no patch.
Rows also carry `idle_reason`, the idle-axis sibling of `awaiting_reason`:
`waiting_on_background` means the turn genuinely ended (the composer accepts input,
`delivery_state` is unchanged) while the agent has background work that will wake it back
up. Completion sounds and push alerts skip that turn end; the next one is the moment worth
the user's attention.
Rows carry `turn_started_at`, monotonic `turn_epoch`, and nullable `active_turn_id` for the open root-turn generation.
Rows also carry nullable `running_work_since`, the start of the current stretch of running work.
It is the only timestamp that dates a request whose harness has handed off to background agents:
that hand-off is a real turn end, so `turn_started_at` is absent and `last_turn_ms` describes only
the turn that dispatched the work. A client rendering "how long has this been going" must prefer
it over both while `standing_activity` holds a `subagents` or `background_tasks` entry.
Rows also carry `worked_ms`, the run's cumulative accepted root-turn time. It excludes the turn
running now, so a client wanting a live total adds `now - turn_started_at` itself rather than the
daemon writing a field on every tick. Like `last_turn_ms` it is root-turn time only and reads low on
a harness that hands off to background agents.
Rows also carry nullable `interrupt_pending_at` and `interrupt_pending_source`; these expose exact operator interrupt intent without claiming completion or changing delivery readiness.
Rows carry nullable `agent_loaded_at`, the start of the current Claude or Codex process generation.
Unlike `agent_run_started_at`, it survives an in-process conversation rollover and daemon adoption.
Rows carry `standing_activity`, the standing-engagement annotation axis: a list of
`{kind: loop|cron|background_tasks|subagents, source, evidence, since, expires_at,
count, detail}` objects describing engagements that outlive the turn (an armed `/loop`
wakeup, a cron schedule, running background tasks, live subagents). Annotations are not
states — `state`, `awaiting_reason`, and `delivery_readiness` are unaffected — and each
either self-expires (`expires_at`) or is positively cleared. The same list appears on
`GET /sessions/{sid}/state-log` alongside the transition ledger, whose non-transition
entries (`kind: "standing_activity"`, action `added|updated|removed|expired`) record every
mutation (`features/status-detection.md`).
Session rows do not expose or own notes. `spawn_backend` and `spawn_native_session_id` identify the immutable root
process; `backend` and `native_session_id` may instead describe the active promoted run only
when that root is a shell.
PTY WebSocket owners may send `{type:"terminal_state", mode:"normal|alternate"}`. Input
frames label xterm device replies with `kind:"terminal_response"`; every other input frame,
including bracketed paste, advances the human-input boundary. OSC 10/11 default-color replies
are recognized as device replies but are not delivered to Codex: its bounded native-Windows
startup probe can expire during the browser/WebSocket round trip and would then treat the late
reply as composer text. Codex falls back to the console palette. The daemon also rejects exact
Codex OSC 10/11 reply payloads from older cached browser builds that labeled them as user input.
On initial attach, the daemon waits up to 250 ms for
`{type:"attach_ready", cols, rows, renderer, hidden, output_flow_control, since?, stream?}`, then sends `state` followed by the replay.
The handshake precedes the replay snapshot because the frame decides what the replay is: `since` is the ring position the client has already parsed up to, and when the ring provably still holds everything after it the attach is answered as a **delta** (`replay_start` with `reason:"delta"`, exactly the missed bytes, into a terminal the client does not reset) instead of a reset plus the bounded window.
That is what keeps a pane's parsed scrollback across a reconnect — a tab switch, a minimize, a phone freeze, or a session-preserving daemon restart (ring positions survive supervisor adoption).
**A `since` is honoured only together with the `stream` it was counted in, and only when that is this ring's stream** (`Session.stream_id`): the supervisor's `stream` for a supervisor-backed session, which survives a daemon restart with the positions, and otherwise an id each `Session` object mints, so a respawn, a cold or inactive session rebuilt from disk, and an in-process pane after a restart never share one. A position alone cannot promise continuity - a respawn restarts positions under the same session id, and a cursor from the old stream can land inside the new range by chance - so a `since` with no `stream` is refused too.
Every doubt — no `since`, a different or missing `stream`, a gap the ring no longer covers, a gap larger than `attach_replay_bytes`, a position outside the stream — falls back to the full windowed replay, because a wrong delta corrupts a terminal silently while a wasted replay only costs a parse.
A **cold session never serves a delta at all**: its ring was rebuilt from disk, so its positions describe a different stream from the one any client parsed before the crash, and a `since` from that stream can land inside range by coincidence (`features/session-recovery.md`); the stream check now says the same thing for every session, and the cold check stays as a second guard.
`replay_end` carries `position`, the ring position at the snapshot, and `stream`: that anchor plus every live binary byte the client receives afterwards is what it may offer as `since` next time, with that `stream`.
A `gap` frame (dropped chunks) invalidates the client's count until the resync's `replay_end` re-anchors it.
A delta never allows terminal responses and never triggers the truncated-replay repaint pulse — the client's screen is exact after the append.
It applies the frame's dimensions before
`replay_start`; an old-style `resize` frame also releases replay, and timeout preserves
compatibility with clients that send neither. Other frames arriving during this window are
buffered and handled after `replay_end`. Later `attach_ready` frames are equivalent to `resize`.
When `output_flow_control` is true, the daemon counts binary output sent to that connection and pauses at 128 KiB unacknowledged.
The client sends `{type:"output_ack", bytes}` from xterm write callbacks, where `bytes` is the newly parsed byte count, and the daemon resumes as credit returns.
Attach and resync replay participate in the same accounting.
The capability is opt-in so older browser bundles that never send acknowledgements retain unlimited delivery rather than stalling.
Replay is bounded by `attach_replay_bytes` (default 512 KiB) rather than by full retention, and
the same bound applies to a resync, which resets the client's terminal and so receives a complete
replay into an empty buffer rather than a patch. A pane the client is keeping mounted but not
showing reports `hidden:true` exactly as a backgrounded browser tab does, which deregisters its
viewport from geometry arbitration.
Any client may send `{type:"repaint"}` after judging its parsed replay scrollback-free
(`features/sessions.md`); the daemon honors it only for `repaints_scrollback` harnesses,
rate-limited per session, by pulsing the PTY one column and back so the child restates its
transcript. An alternate-screen harness needs no such frame: whenever its replay was a bounded
window rather than everything retained, the daemon runs the same pulse itself once the attach
completes, because a slice of a differential frame stream carries no evidence of what it is
missing for either end to judge (`replay_needs_repaint`, `features/sessions.md`). `{type:"client_diagnostic", phase, detail}` persists a client-side terminal repair
to the durable event log as `terminal_client_repair`; phases outside the server's allowlist are
dropped, `detail` is clamped, and emission is rate-limited per session.
Physical keyboard, IME, and paste input may add `{input_seq, client_sent_at_ms, client_event_delay_ms, client_queue_delay_ms, input_source, ws_buffered_bytes}` to the ordinary `input` frame.
The daemon writes the input before replying with `{type:"input_ack", input_seq, server_received_at_ms}` and copies the bounded timing fields into sampled `terminal_input` events.
Latency phases `input_event_delay`, `input_main_thread_stall`, `input_socket_backlog`, `input_ack_latency`, and `input_echo_latency` use the same `client_diagnostic` frame and persist as `terminal_input_diagnostic`.
Each phase has its own one-second rate window, so a renderer repair cannot suppress input evidence.
Diagnostic payloads contain timing, counts, connection state, visibility, ownership, device, and renderer context but never the input text.
The one deliberate exception is the paste trace: phase `terminal_paste_trace` on the same frame persists as its own `terminal_paste_trace` event type under a wider clamp, and its detail carries a bounded pasted-payload summary (codepoint count, flagged non-ASCII codepoints, head/tail excerpt) plus before/after composer snapshots, because that content is the evidence the trace exists to keep (`features/terminal-input.md`).
Any attached client may send `{type:"composer_reading", state, chars, position, stream, cols, rows}`, what its own cell grid shows in the agent's composer: `state` is `empty`, `placeholder`, `draft`, or `unreadable`, `chars` is the draft's length (never its text), and `position`/`stream` name the ring position its screen was parsed to.
The core holding the terminal keeps a reading only while it is current - the same stream, `position` equal to the ring's end, later than the last write that could add text, and `cols`/`rows` equal to the PTY's - and drops a malformed or stale one without a reply (`features/delivery-readiness.md` § The composer).

### Multi-device arbitration

One session can be attached from several devices, and both of the things they share — who
may type, and how big the PTY is — are decided by the daemon, not by whoever spoke last.

`{type:"claim_input", reason:"gesture"|"passive", device, focused}` asks for input.
A `gesture` claim (tap, click, keystroke) always wins. A `passive` claim (attach,
reconnect, restored DOM focus) is refused outright when `focused` is false, refused
while a *different* device class is leading, granted over an owner on another device
class when *this* one is leading, and otherwise refused while the current owner has
been typed into within 10 s. The leading device class is the active one whose human
touched it most recently — both classes are active at once whenever a desktop is left
open and focused (it counts as active for two minutes past its last keystroke), and
that is exactly the moment someone picks up their phone, so recency is the tiebreak. A missing `reason` is read as `gesture`, so
pre-existing clients keep their old semantics.

Which device leads comes from the daemon's presence tracking (see the `/events`
`presence` frame below), not from the claim; `device` on the claim is the same device
class the presence frame reports, since the daemon compares the two. It has to: ownership is per session and
the 10 s window covers only the session being typed into, so neither can express "the
human is on their phone right now" — and without that, every session opened on the
phone had to be claimed by hand and any desktop reconnect took it straight back.
`focused` is likewise per device class: a phone reports it from visibility alone,
because `document.hasFocus()` answers a window-manager question a phone has no answer
for and mobile engines report inconsistently, which had the phone refused as a
background window on every passive claim it made. The reply is
`{type:"input_owner", active, epoch, reason, owner_device}`; the displaced owner gets the
same frame with `reason:"claimed_elsewhere"`, and every remaining client gets
`{type:"input_owner_released", epoch}` when the owner detaches. `epoch` increments on each
transfer (not on an owner renewing its own claim) so a client can discard an ownership
frame that lost a race with a newer one. A refusal is *not* a displacement: clients must
not re-claim on one, and the daemon leaves a connection's repeated passive claims
unanswered for a second after refusing one, because answering each is what turns a
refusal into a claim loop — one live session logged 7566 refused claims that way.

Input from a connection that is not the owner is refused, not dropped:
`{type:"input_rejected", epoch, owner_device, data, broadcast, retry}` echoes the payload
back so the client can claim and resend it once (`retry:true`, which is never echoed into
a second retry). Refused xterm device replies are discarded instead — a late one is worse
than none. Refusals are counted per session and surface in `GET /api/sessions/{id}/state-log`
as `input_arbitration`, alongside the refused-claim count, the current geometry, the
leading device, and `claims`: the last two dozen decisions with the asking device, what it
reported about itself, what the daemon believed, and the verdict. A counter says a claim was
refused; only that log says which device asked and why it lost.
The same endpoint carries `composer`: `{estimate_pending, estimate_since, screen, pending_submit}`,
where `screen` is the current pane `composer_reading` (`{state, chars, position, stream}`) or
null when none is current, and `pending_submit` is the message id of a queue delivery written
but not yet submitted - the evidence behind `unsent_input` and behind the
`composer_holds_draft` and `terminal_input_after_completion` readiness reasons.

Input to a session that has **ended** — including a cold one — is refused separately and before
ownership is considered: `{type:"input_refused", reason:"session_ended"}` on the socket, and a 400
on the HTTP paths. An ended pane stays open until it is dismissed, so it is a pane a person can
click into; without this, `PtyHost.write` raises for its released or never-spawned pseudoterminal
and the operator gets a 500 or a dropped socket instead of an explanation
(`features/session-recovery.md`).

`GET /api/sessions/{id}/state-log` also reports the conversation identity behind the state:
`agent_run_id`, `agent_run_seq`, `native_session_id`, `agent_lifecycle_id`, and
`observation_stale_since`, `observation_stale_reason`, the transcript path, its `transcript_mtime`, `transcript_growth_ts` (when the daemon's tailer last saw that file grow), and `transcript_record_ts` (the newest valid provider timestamp carried by a record in that file).
This is the endpoint for "which conversation am I actually looking at", and staleness is the one fault that otherwise presents as a perfectly healthy session (`features/backends.md`).
The three timestamps are reported together because the comparison is the diagnosis: a frozen `transcript_mtime` beside recent growth or a recent record timestamp is a filesystem that stopped dating a live file, routine for Codex rollouts on Windows, rather than a replaced conversation.
It also carries
`cli_state` - the CLI's own published per-process state for this conversation
(`~/.claude/sessions/<pid>.json`; Claude `waiting` vetoes raw PTY evidence that would hide an approval, and `busy` vetoes only a transient raw idle repaint, but neither initiates a transition) - beside
the `standing_activity` list and `layer_readings`, the last observed reading per
detection-ladder layer.
It reports `running_work_since` beside `turn_started_at` and `last_turn_ms` for the same
reason the transcript timestamps travel together: the trio is the diagnosis. An anchor far
older than `last_turn_ms` on a session with no open turn is a harness that handed off to
background agents, which is exactly when the turn alone stops answering "how long has this
been going" — and it is the shape a row reading `idle` while `cli_state` reads `busy` and
`pty_tail` reads `working` will have.
Its `pty_explain` object exposes the effective `outcome`, raw `screen_outcome`, `outcome_source`, `cli_state_status`, and all evaluated screen rules.
Its `console` object answers "who is reading this pane's pseudoconsole" (`features/sessions.md` § Console contention): the standing `contention` verdict if any, the `agent_launch_pending` list, and a `census` walked on demand rather than sampled - `{root_pid, agent_pid, agent_alive, agent_in_pty_tree, participants[], error}`.
A live `agent_pid` beside `agent_in_pty_tree: false` is the orphaned-wrapper shape; an `error` means the walk could not be performed and every three-valued field is `null` rather than guessed.
The walk is bounded and runs on a thread, so the endpoint stays a diagnostic rather than a load source.

`POST /api/sessions/{id}/shim-report` ingests one lifecycle report from the mux agent shim
(`~/.mux/bin/<harness>`, `swe_mux.agent_launcher`), authenticated with the same per-session
`X-Mux-Hook-Secret` as promote/demote. It is diagnostics: nothing here promotes, demotes, or
transitions a session, and every accepted field is recorded as an `agent_shim_report` event.
The daemon filters the body against a closed key set, so a future field cannot widen what a
report carries without being named there, and the shim itself never sends an argument *value*
(an agent command line can carry a prompt). The one field the daemon acts on is `child_pid`;
`child_outlived_shim: true` on an `exited` report is reported as console contention directly.
The timeline and `layer_readings` expose the raw value as `pty_tail_screen`, the effective value as `pty_tail`, and its source as `pty_tail_arbitration`.

With `?from=&to=` (epoch seconds) the state-log adds `timeline`: the requested slice of the
**durable** detection timeline (`status_timeline` table), flushed from the live ring first
so the slice is complete to the moment of the request. For a session that no longer exists
the same route answers in post-mortem mode (`live: false`): the durable timeline, the
history row, and the run ids the timeline spans — the id may be the mux session id or any
of its agent-run ids (a history row's key). `timeline_sink` reports the write-behind's
volume/loss counters on every response.

```text
GET /api/sessions/{sid}/diagnostic-bundle?from=&to=
```

One-fetch investigation artifact for a status incident (window defaults to the last hour):
the durable `timeline` slice, the live `state_log` fields (null for ended sessions), the
history row, the `fleet_status_health` aggregate, and `transcripts` — the records whose
native timestamps fall inside the window, per agent run the window touches, bounded per
run. The investigation procedure that consumes it: `development/STATUS_INCIDENT_RUNBOOK.md`.

`{type:"resize", cols, rows, hidden}` registers a client's fitted size, or deregisters it
when `hidden` is true — a minimized window still reports layout and must not reshape the
PTY for the device in use. The daemon resizes to the input owner's viewport, or, with no
owner, to the smallest attached one, and announces the result to every client as
`{type:"geometry", cols, rows, owner_device}` (also sent after `replay_end` and after a
resync). A client whose own fit differs renders that geometry at a reduced font size
rather than fitting, which is what keeps two devices from resizing each other in a loop.
`GET /sessions/{id}/last-reply` reads a fresh snapshot of the latest surviving completed answer.
It returns `{text, session_id, agent_run_id, native_session_id, turn_epoch, turn_id, message_id, phase, revision, selection_reason, previous_answer}`.
Codex commentary, abandoned turns, and explicitly incomplete turns cannot win selection.
Provisional, stale, and remote bindings return 409; a binding or turn-epoch change during parsing also returns 409 rather than pairing old text with a new run.
The read is fresh: the conversation's index (`features/conversation-index.md`) is refreshed inside the request, between two watermark reads that must agree.
A first read of a long conversation still running answers 409 with `code: "conversation_indexing"` rather than waiting out a timeout.
The snapshot revision covers the source watermark, including inherited Codex history, and the selected message's id, turn and text.
Copy requests validate the current conversation identity and discard superseded responses; terminal-output debounce and prefetch caches do not authorize copying.
When the agent is working the action is labeled Copy previous answer, and clipboard denial retains the manual-copy path.
`POST /sessions/{id}/reply-copy` records `{outcome, agent_run_id, native_session_id, turn_id, message_id, revision}` as a content-free `reply_copy` event.
Valid outcomes are `copied`, `manual`, `superseded`, and `failed`.
Neither route types into the PTY or stores another transcript copy.

`GET /sessions/{id}/transcript` returns the live session's readable conversation for the drawer's Transcript tab, served from the conversation's index (`features/conversation-index.md`).

```
GET /sessions/{id}/transcript?limit=N                          newest N messages (tail page)
GET /sessions/{id}/transcript?limit=N&before=<message_id>      N messages ending just before that one
GET /sessions/{id}/transcript?since=<seq>&generation=<token>[&oldest=<message_id>]
                                                               every message changed since that reading

{session_id, agent_run_id, backend, observation_stale_since, reason, progress?,
 messages:[{message_id, ordinal, role, ts, text, phase?, turn_id?, turn_complete?,
            preceding_tool_calls, preceding_tools:[{id,name}], abandoned?}],
 trailing_tool_calls:[{id,name}], hidden, abandoned_messages, truncated,
 generation, seq, total, has_older, page:"tail"|"older"|"delta"|null, delta, replace_from, reset}
```

- `limit` defaults to 200 and is clamped to 1-1000; a non-integer `limit` or `since` is a `400`.
- `ordinal` is a message's position in the whole conversation and `message_id` its identity; neither moves when the conversation grows.
- `total` counts every message; `has_older` says messages exist before the oldest one returned, and `truncated` keeps that meaning for older clients.
- `generation` is an opaque token naming the daemon's reading.
  A rewrite of the file (Claude cancel/revert) or a change no splice can express mints a new one, and so does every rebuild of the index, so a token from before a daemon restart or an eviction never matches.
- `seq` is the reading's revision.
  A delta returns every message from the first one changed after `seq`, at or after `oldest`, and names it `replace_from`; the client replaces from that message on, or appends when it is the one after its newest.
  An empty delta has `replace_from: null`.
- A cursor or generation the reading cannot honour is answered with a fresh tail page and `reset: true`.
- Every answer carries `ETag` and `Cache-Control: no-cache`; a matching `If-None-Match` is a `304` with no body, so a browser re-asking an unchanged reading costs neither side a payload.
- Tool calls are named, never carried with their inputs, which were 88-96% of the payload's bytes for a disclosure that starts closed.
  `GET /sessions/{id}/transcript/tool-calls` reads the inputs on demand.
- Tool results and operational telemetry are never included.
- An agent's turn is merged into one message per *segment*, a segment being a run of records with no tool call between them (`transcript_view.conversation_view`, see `ui.md`).
  `hidden` counts what was withheld and `preceding_tool_calls` counts the tool calls between a message and the one before it, so neither the filtering nor the gap is ever invisible.
- `abandoned` marks a message on a branch the conversation left and `abandoned_messages` counts them in the returned page (`features/transcript-branches.md`).
  This is the one route that returns them at all: they are marked rather than dropped because a reader is entitled to see that their conversation branched, and folded rather than inlined because they are not what it says.
- A branch boundary never merges into an adjacent segment, and an abandoned turn's tool calls are never counted as `preceding_tool_calls` for the live message that follows it.
- `trailing_tool_calls` preserves calls made after the newest prose message without inventing another message.
- Nothing to show is a `200` with a `reason`, because a shell pane and an agent that has not spoken yet are ordinary states of a passive view, not failures.
  - `not_agent`, `no_transcript`, `agent_bridge_unavailable`: the state to show.
  - `indexing`: a first read of a long conversation outlasted the request's 5 s wait; it keeps running, and `progress: {read_bytes, total_bytes, building}` says how far it has got.
  - `unreadable`: the file could not be read; the client retries.
- No redaction: unlike the MCP surface, the reader is the machine's owner and needs the literal text to copy.

Deliberately **not** `/history/{id}/transcript`, which returns the whole conversation with every tool input plus the run's matches, annotations and scan records: right for a script that wants everything once, wrong for a surface that refreshes while an agent works.
This route only reads.

`GET /sessions/{id}/transcript/tool-calls?message_id=<id>` returns the calls between that message and the one before it, and `?trailing=1` the calls after the newest message: `{calls:[{id, name, input}], reason}`.
Exactly one of the two parameters is required (`400` otherwise).
`reason` is `null`, `not_agent`, `no_transcript`, `indexing` (with `progress`), `unreadable`, or `message_unavailable` for an id the current reading does not hold.
An input is read back from the record that holds it and returned only while that record still carries the call id the reader showed; a call whose record was rewritten since answers `input: null` rather than another call's input.

The daemon cues an open reader with a transient `transcript_appended` event (`{session_id}`), at most one per session every 2 s with the growth inside an interval announced when it closes, delivered to browser `/events` sockets only and never persisted.

`GET /history/{id}/transcript` returns the same tool-use block subset inside native message content: `{type:"tool_use",id,name,input}`.
Pure tool-call records remain reviewable even when they contain no prose.
Tool results and other output-bearing blocks are removed before the response and are not persisted in the History message index.
Its `messages` are the indexing projection, so turns on an abandoned branch are absent rather than
marked; `abandoned_messages` reports how many, so a retried run does not read as one with pieces
cut out (`features/transcript-branches.md`).

`GET /sessions/{id}/skills` lists the skills that session's CLI can see, read off disk from the
directories the CLI itself reads (`agent_skills.py`). Agent backends only; `409` on a shell
session. Session-scoped because both inputs are: the backend picks the roots and the invocation
prefix, and the session's *live* cwd picks the repo roots, so a worktree session legitimately
returns a different set than one in the primary checkout of the same Project. Scans are cached
per (backend, cwd, home) for ten seconds; `?refresh=1` bypasses that.

```ts
interface SkillInventory {
  backend: 'claude' | 'codex'
  cwd: string
  generated_at: number
  agent_loaded_at: number
  agent_run_started_at: number
  roots: Array<{ path: string; scope: SkillScope; kind: 'skill' | 'command'
                 origin: string; exists: boolean; count: number }>
  skills: Array<{
    name: string; description: string; path: string
    scope: SkillScope                 // 'project' | 'user' | 'plugin' | 'system'
    origin: string                    // 'user skills', 'plugin: dev-browser', 'account-synced skills', …
    kind: 'skill' | 'command'         // Claude surfaces commands/*.md in the same list
    invocation: string                // '/name' on Claude, '$name' on Codex
    mtime: number
    implicit: boolean                 // false = Codex allow_implicit_invocation: false
    display_name: string | null       // Codex agents/openai.yaml interface
    short_description: string | null
    shadowed_by: string | null        // the higher-precedence root that wins the name
    added_after_start: boolean        // newer than this CLI generation, so not loaded
  }>
  errors: Array<{ path: string; message: string }>
  truncated: boolean
  skipped_plugins: string[]           // installed/cached but switched off, so not scanned
  builtin_skills_hidden: boolean      // Claude: its built-ins live in the binary
}
```

Every root is reported whether or not it exists, because a root that quietly stopped being
scanned (a CLI update moving one) is otherwise indistinguishable from an empty one. The
inventory is deliberately not exhaustive in one direction and says so: Claude's built-in skills
are compiled into the CLI and cannot be enumerated from disk, which `builtin_skills_hidden`
declares rather than implying they do not exist.

Claude's account-synced skills arrive as `scope: 'user'`, `origin: 'account-synced skills'`,
named and invoked `/anthropic-skills:<directory>`, and add one root - the signed-in account's
bucket - only when the CLI would read it.
That root is the one exception to reporting every root: the other buckets in the same store
belong to other accounts, so they are neither roots nor errors.
`features/agent-environment.md`, section "Account-synced Claude skills", has the resolution rule.

`GET /sessions/{id}/agent-environment` returns the passive Agent Environment inventory described in `features/agent-environment.md`.
It is session-scoped, uses the live trusted cwd, returns `409` for a shell, and accepts only the optional `refresh=1` cache bypass.
The inventory and reused skill discovery each have a ten-second cache; the cached CLI `--version` probe has a one-hour lifetime.
The handler runs the bounded filesystem work off the event loop.

```ts
interface AgentEnvironmentInventory {
  schema_version: 1
  backend: 'claude' | 'codex'
  cwd: string
  generated_at: number
  // Whether `changed_after_start` is answerable. 'unavailable' means no
  // load-time snapshot exists for this CLI generation, so every source reads
  // unchanged because nothing is known - not because nothing moved.
  config_baseline: 'captured' | 'unavailable'
  runtime: {
    executable: string
    version: string | null
    model: string | null
    loaded_at: number
    run_started_at: number | null
    options: Array<{label: string; value: string}>
    modes: string[]
  }
  sources: Array<{
    id: string
    label: string
    scope: AgentEnvironmentScope
    format: string
    status: string
    mtime: number | null
    // Content differs from the load-time baseline. Always false when
    // config_baseline is 'unavailable'.
    changed_after_start: boolean
  }>
  sections: Array<{
    id: string
    label: string
    completeness: string
    items: Array<{
      id: string
      kind: string
      name: string
      description: string
      scope: AgentEnvironmentScope
      origin: string
      state: string
      group: string   // in-section heading for this item's run; '' when ungrouped
      owner: string   // who installed it: 'swe_mux', or '' when not knowable
      source_id: string | null
      source_label: string | null
      changed_after_start: boolean
      meta: Array<{label: string; value: string}>
    }>
    total: number
    truncated: boolean
    note: string
  }>
  diagnostics: Array<{kind: string; source_id: string | null; message: string}>
}
```

`AgentEnvironmentScope` is `built_in | managed | user | project | local | session | unknown`.
Hook items set `group` to the lifecycle event and name the handler target: the program and the one script or module its command runs, resolved structurally as described in `features/agent-environment.md`.
The response never includes hook command lines, their arguments or inline shell bodies, environment values, credentials, or unredacted MCP URLs.
Configured MCP entries intentionally have no connection-health claim because the route never starts a server.

`POST /sessions/{id}/agent-environment/mcp-tools` fetches one configured server's published tools.
It is a POST rather than a GET because it is the one Agent Environment call that reaches a server: it may start a short-lived probe process and open a network connection, which is exactly what a GET promises not to do.
The body is `{server, refresh?}`; an unknown server is `404`, a blank one `400`, and a shell or non-local terminal boundary is `409` on the same shapes the inventory route uses.
Rate limited to 20 fetches per session per minute on top of the cache, because the cost is entirely in what a burst of clicks would spawn.

```ts
interface McpToolCatalog {
  server: string
  backend: string
  evidence: 'swe_mux_owned' | 'live_process' | 'parallel_probe' | 'not_supported'
  status: 'ok' | 'auth_required' | 'unsupported' | 'unavailable' | 'error'
  tools: Array<{name: string; description: string; read_only?: boolean}>
  total: number
  truncated: boolean
  note: string          // what this evidence tier does and does not prove
  diagnostic: string    // why an empty catalog is empty, or why a probe failed
  observed_at: number
  ttl_ms: number
  cache_scope: 'public' | 'private'
  server_version: string
  fingerprint: string   // one-way config-content digest this reading is keyed by
  cached: boolean
}
```

`evidence` is never collapsed into an unqualified "connected": a `parallel_probe` describes a separate runtime and says nothing about the CLI in the terminal.
A failure is a `200` with `status: "error"` and a sanitized `diagnostic`, not an HTTP error, because one unreachable server must not read as a broken drawer.
The response carries only server name, tool name, description, and safe metadata; input schemas, headers, environment, and endpoints with credentials are all dropped before anything is retained.

`POST /sessions/{id}/runtime-inventory` is where an injected extension publishes its live MCP tool list (`{tools: [{name, description}], reason}`).
Loopback-only and authenticated with the session's own `X-Mux-Hook-Secret`, like hook ingress, but on its own route: it is not a lifecycle event and must never touch status detection, history, or the prompt queue.
The body is whitelisted to `mcp__*` names and descriptions, bounded, and held only in memory for the session's current process generation.

`POST /api/hooks/{sid}` refuses a body over 256 KiB with `413` (`hook_bounds.HOOK_BODY_LIMIT`), and the shim keeps every body under 192 KiB (`technical/backend/packages/harnesses.md`).
A payload may carry `_mux_bounded`, what the shim measured before cutting: `output` (`chars`, `bytes`, `sha256` of the whole tool result, sent on every `PostToolUse` and `PostToolUseFailure`), `tool_evidence` (`[target, content_hash, target_digest]` of a reported tool input that was cut), and `fields` (the same three measurements per other text field that was cut).
The daemon prefers these to anything it could compute from what arrived, and validates only their shape.
The generic EventBus fan-out of a hook never carries `tool_response` or `_mux_bounded`, so a tool's output is never written to the `events` table.
`POST /api/hooks/{sid}` additionally accepts `{"event": "Status", "payload": <Claude status-line snapshot + delegate>}` from the status-line tee (`features/harness-status.md`).
It shares the hooks' route, secret, and foreign-conversation filter because it speaks for the same conversation, but it is a measurement rather than a lifecycle event: it never moves state and is kept off the generic EventBus fan-out.
A real change surfaces as a compact `harness_status` event, and the session snapshot carries the result as `harness_status` (`data-model.md`).
The event also carries a row patch of every row field the snapshot can write, with its `session_revision` ("Row patches on events" above).

## Voice and Conversation mode

```text
GET  /remote/status
POST /remote/mobile-voice/enable   X-Mux-User-Gesture: mobile-voice-setup
GET  /api/remote/firewall
POST /api/remote/firewall/repair   X-Mux-User-Gesture: firewall-repair
GET  /api/wsl/bridge                                   ?probe=1
POST /api/wsl/bridge/install              X-Mux-User-Gesture: wsl-bridge-install
POST /api/wsl/bridge/firewall/repair      X-Mux-User-Gesture: wsl-firewall-repair
```

`wsl/bridge` is the setup surface for the WSL agent bridge, and it answers **without**
`wsl_bridge_enabled` being on. That is the point rather than a convenience: a user cannot be
asked to turn something on before anything will tell them whether it would work, and the
first version of this diagnostic stayed silent until after the decision it existed to inform.
It reports `supported`, `enabled`, the WSL adapter address and subnet, the firewall rule name,
`restart_required` (the flag changes which sockets the daemon binds, and that only happens at
startup), and one entry per distribution with whether it is running.

`?probe=1` additionally inspects each distribution and attaches its `bridge` status. Off by
default because inspecting a distribution *starts* it, which takes seconds - so it is a button
in Settings rather than something opening the page does.

Both mutating calls require their own gesture header, for the same reason the firewall repair
does: one writes into the user's distribution and the other raises a UAC prompt, and neither
may be reachable by a background poll. The WSL firewall rule is separate from the tailnet one
by design - the scopes differ (the WSL virtual subnet versus `100.64.0.0/10`), and enabling
the bridge is not consent to phone access, or the reverse. It refuses with `no_wsl_adapter`
rather than guessing a scope when the adapter cannot be read, because an invented scope would
silently widen the rule beyond what the user agreed to.

The mobile-voice request is accepted only while the Tailscale listener is enabled and only from
the explicit Talk/Settings action. It returns a secure URL only when the daemon has a verified
secure endpoint; otherwise it returns `error` without changing the working direct HTTP listener.
A `ready` response also carries `gateway_mount` - `{status, mount_port, diagnostic}`, where
`status` is `added`, `updated`, `removed`, `unchanged`, `skipped` or `error` - for the terminal
gateway's `/gateway` Serve mount beside the root route (`design/features/remote-access.md`); its
failure leaves the response `ready`.

`remote/status` adds the Tailscale connection state (`connection_state`, `device_name`,
`connection_command`, `connection_detail`) read from `tailscale status --json`, distinct from
`available` (CLI on PATH), and `gateway_mount_port`, the loopback port the `/gateway` mount on 443
proxies to, or null.
`remote/firewall` reports whether Windows Defender Firewall admits phone connections on the
Private profile (`supported`, `needs_repair`, `blocking_rule_detected`, `rule_allowed`,
`private_firewall_enabled`, `network_category`, `detail`); it reports `supported: false` off a
frozen Windows build.
While the terminal gateway is enabled it judges the gateway's port by the same rules and reports
`gateway_port` and `gateway_rule_allowed` (null while the gateway is off), with
`rule_allowed`, `blocking_rule_detected` and `needs_repair` covering both ports; on POSIX the
probe reports `gateway_port` and `gateway_reachable` the same way.
`remote/firewall/repair` requires the explicit-action header, runs an elevated PowerShell repair,
and returns `{ok, reason}` where `reason` is `cancelled` (UAC declined), `unsupported`, or
`failed`; with the gateway enabled its one rule admits both ports.
It does not change tailnet policy or make swe-mux public.

```text
GET    /voice
POST   /sessions/{id}/voice/generate    {content_mode?: summary|verbatim, stream_id?: UUID,
                                         message_id?: string, regenerate?: bool}
POST   /sessions/{id}/voice/transcribe   Content-Type: audio/wav; bounded mono PCM
POST   /voice/transcribe                 same body and headers, no session
POST   /sessions/{id}/voice/prepare-submit  {text}
POST   /sessions/{id}/voice/submit       {utterance_id, text}
POST   /sessions/{id}/voice/approval     {action: prepare|confirm|cancel, confirmation_id?}
POST   /sessions/{id}/voice/interrupt
POST   /voice/speak                      {text, stream_id?: UUID, continue_stream?, final?}
GET    /voice/stt-latency
POST   /voice/stt-latency                one browser-measured stage sample
DELETE /voice/stt-latency
POST   /voice/barge-in-diagnostic        bounded confirmed/rejected playback probe
POST   /voice/playback-diagnostic        bounded audio-file handoff measurement
POST   /voice/capture-diagnostic         bounded stalled/recovered capture watchdog report
POST   /voice/deferral-diagnostic        one resolved unfinished-utterance deferral
GET    /voice/clips[?session=&run=&anchor=&kind=summary|verbatim&limit=]
GET    /voice/clips/{clip_id}/audio
DELETE /voice/clips/{clip_id}
GET    /voice/models/kokoro               pinned-download state, with `g2p` and `runtime` nested
POST   /voice/models/kokoro/download      202; starts ALL THREE stores; progress rides voice_model_progress
GET    /voice/models/runtime              the acquired speech closure's first-use state, probe only
POST   /voice/models/runtime/download     202; the narrow door - both capability presses start it themselves
GET    /voice/models/whisper[?model=]     {models[]}; per-model first-use state, probe only
POST   /voice/models/whisper/download     {model?} → 202; starts the closure first and chains the weights
```

`/voice/models/kokoro` carries a nested `g2p` object - `{status, source, distribution, version,
total_bytes, downloaded_bytes, error}` - for the spaCy model the Kokoro G2P loads before it can
pronounce anything, and a nested `runtime` object for the speech libraries the engine itself needs.
Nested rather than merged, because a caller has to be able to tell which part of one capability is
missing; `source` is `installed` (the environment resolves the distribution) or `downloaded` (this
daemon fetched it into the data directory), which are the same working state reached two ways and
only the second is anything an operator can act on.

**The download POST starts all three stores and is the only press read-aloud needs.** It started
two until 2026-08-29, and an operator who pressed it, watched both bars finish and then met a
failure is why it starts three: the stores fail independently, which is an argument for three
*lines* in the panel rather than three controls. `started` is true if any of them began.

**`voice_model_progress` carries `{model, asset}` and nothing else.** `model` is which store spoke
(`"runtime"`, `"kokoro"`, `"g2p"`, or a weights name), and `asset` is that store's whole status
object. A consumer must branch on `model`: an unlabelled event reaching the Kokoro panel would
overwrite a 106 MB download's progress with a 12 MB one.

The nesting of `asset` is load-bearing rather than tidy. The payload used to be the status
*splatted* into `EventBus.emit`, which has keyword-only parameters - and two of the four stores
answer with a `source` key of their own, meaning "installed or downloaded" rather than the event
bus's "which subsystem emitted this". That collision raised `TypeError: got multiple values for
keyword argument 'source'` inside the download task on the first real press, and the store could
only describe the result as an interrupted transfer. Nesting removes the class: no key any store
answers with, now or later, can reach `emit`'s signature, and neither can a keyword-only parameter
added to `emit` later. `routes/voice.emit_model_progress` is the single producer.

`/voice/models/whisper` reports the configured dictation and routing models under the same
`not_downloaded | downloading | ready | error` vocabulary Kokoro uses, plus `backend_installed`
— the *other* kind of absence (`voice-local` itself missing), which no download fixes — and an
`approximate_mb`/`size_hint` so the cost is known before the press.
It carries no percentage and no downloaded-byte count while downloading, only
`elapsed_seconds`: `faster_whisper.download_model` disables the hub's progress hook, so nothing
observes bytes, and a proportion drawn from an expected total would be an estimate presented as
a reading.
The GET is a local probe that never reaches the network; the POST is the only path that
downloads, and `GET /voice` reports `stt_available: false` with the naming diagnostic until it
has run, because transcription refuses rather than fetching the weights behind the operator.

The Mux assistant (`design/features/assistant.md`) adds its own surface:

```text
GET    /assistant                          enabled, model, budget, spend, trust, diagnostic
GET    /assistant/dialogs[?limit=]
POST   /assistant/dialogs                  {title?}
GET    /assistant/dialogs/{id}             messages, actions, turn_running
POST   /assistant/dialogs/{id}/interrupt   stop the running turn; {interrupted: bool}
POST   /assistant/dialogs/{id}/turns       {text, client_context?} -> 202 {turn_id, queued}
POST   /assistant/dialogs/{id}/interrupt
POST   /assistant/actions/{id}/confirm
POST   /assistant/actions/{id}/cancel
POST   /assistant/actions/{id}/ui-result   {ok, detail?, candidates?} from the executing device
POST   /assistant/actions/{id}/announced   a device began speaking this card aloud
```

Turn progress arrives over `/events` as `assistant_turn_queued` (only when a turn is already
running), `assistant_turn_started`, `assistant_sentence`
(dual-form `display`/`speech`), `assistant_tool_status`, `assistant_action` (the typed
pending/scheduled/executed confirmation state), `assistant_turn_done`, and
`assistant_turn_failed`, each carrying `dialog_id` and `turn_id`.

`assistant_notice` is the one assistant event belonging to **no turn**:
`{dialog_id, message_id, display, speech}`, published when the daemon has something to say
after the turn that started it ended. Today that is a Project Action's outcome, which arrives
when its step sessions finish - minutes later, with nobody's turn open to carry it.
It is stored as an ordinary assistant message, so it survives a reload and rides the next
turn's context, and a client renders it complete rather than streaming.
Spoken, it takes the announcement path (join the live stream, never take the floor), because an
outcome landing mid-sentence must not cut that sentence off.

Text posted while a turn is running is **queued, never refused**: the response carries
`queued: true`, `assistant_turn_queued` announces it under the id it will run as, and
consecutive arrivals merge into that one waiting turn (`merged: true`) rather than becoming
several - a sentence finished in two breaths is one request.
The queued and started events share one message id per turn, so a client renders the operator's
words once and updates them in place.
Refusing instead left the client holding text with nowhere to put it, which is how speaking over
the assistant lost what was said and how one sentence ended up split across two dialogs.

`interrupted: false` is not a failure - it is the daemon saying nothing was running, which
means the caller's view is stale. A client must act on it rather than discard it: clear the
local turn state and refetch the dialog. Discarding it made a stop press with nothing to stop
byte-identical to one that worked (HTTP 200, no state change), and six presses in a row got six
200s and changed nothing (2026-08-23). That refetch is also the only recovery there is for a
terminal event the client missed, because the live handler drops replayed events on purpose.

`assistant_turn_done` carries `exhausted`, true when the turn stopped on
`MAX_MODEL_CALLS_PER_TURN` with work still outstanding. The reply then ends with a plain notice
saying so, and that notice is spoken even when `speech_suppressed` would otherwise silence the
turn: a half-finished turn is the one thing the operator must hear about.

Sentences are the speech contract, not a preview of it.
Each `assistant_sentence` is released as the model writes it, so a device speaks the reply while the model is still generating; `assistant_turn_done` carries the same text for the record but is not a second thing to say.
Both carry `speech_suppressed`, set for what the model emits after a turn opened a confirmation card *and did nothing else*: the card's own `announcement` is then the spoken statement, and the model's paraphrase of it would be the same sentence twice.
A turn that also executed something, or opened more than one card, keeps its voice - "I opened two of the three and one needs your confirmation" is information no card carries.
`assistant_turn_done` also carries `sentence_count`, and its `speech` is only what still needs saying - empty when the card covers it.
`assistant_turn_done` also carries `held`, always present as a boolean.
True means the model judged the turn an unfinished thought with nothing answerable in it and asked to stay silent (`design/features/assistant.md`): the turn emits no `assistant_sentence` at all, `display` and `speech` are empty, `sentence_count` is 0, and no message is stored - so a client must not render a bubble, play the done earcon, or treat it as an answered turn.
The operator's own words are not lost; the client parks them and merges them into the next utterance.

`assistant_action` carries `announcement`, the daemon-built spoken line for a `pending` or `scheduled` card.
It omits the text preview the written `restatement` keeps, because synthesis time tracks characters and the operator can read the preview on the card.
Its wording is the trust policy talking: a `scheduled` card can only be stopped, a `pending` one only runs if the operator agrees, and a client must not reconstruct that distinction itself.

`/assistant/actions/{id}/announced` restarts a `scheduled` card's cancel window from the moment a device begins reading it aloud, so the window measures reaction time rather than synthesis time.
**It moves the deadline once per action and never again**, because extending re-emits the card and a device announces a card when it sees one - a second extension would close that cycle into a loop (it did, on 2026-08-20).
A repeat call is a logged no-op returning `extended: false`; so is a call for anything not currently scheduled.
The deadline only ever moves forward, is clamped to `CANCEL_WINDOW_MAX_SECONDS` from the action's creation, and a client that never calls this keeps the original window.

Transcription accepts at most 2 MiB and 35 seconds of mono 16-bit PCM at 16 kHz.
Whisper decodes the validated PCM from memory and never writes it to disk.
The optional legacy Windows SAPI engine writes bounded temporary WAV/text files, removes them after the request, and sweeps stale files left by an abandoned recognizer.
Two request headers steer transcription, both optional:
`X-Mux-Utterance-Id` correlates the daemon's decode log line with the browser's latency sample,
and `X-Mux-Decode-Profile` selects `command` (small routing model, greedy) or `dictation`
(default: the accurate model, beam search above three seconds). The profiles hold separate locks,
so a speculative routing decode cannot queue a real utterance behind it. The response carries
`{text, timings}`, where `timings` reports the daemon's own `queue_ms`, `decode_ms`, `server_ms`,
`audio_ms`, model, and beam size.

The session-free transcribe form exists for the wake-word tester: choosing a trigger word is a
recognition question, not a dictation one, and requiring a live agent to ask it would have forced
a parallel implementation of the decoder and the matcher.

`/sessions/{id}/voice/generate` speaks the session's newest reply by default. `message_id` names
one reply in the reader instead, which is how the Transcript tab plays any message through the
same pipeline. Naming the message is also what makes the request cheap the second time: an
existing ready clip for the same (run, message, kind) is returned as-is, with `reused: true`, so
the reader's play button does not spend a summary call on audio that already exists. `regenerate`
is the deliberate override for a clip whose text the operator no longer trusts, and is never the
default - the default request is "let me hear this". A `message_id` that is not an assistant
message in the readable window is a 409, not a silent fall back to the newest reply.

`/voice/clips` returns clips newest-first by the arrival of the message each one speaks, falling
back to synthesis time for application speech and for rows written before the anchor existed.
`anchor` and `kind` narrow it to one message's audio, which is the lookup the transcript's
per-message markers do in one request for a whole run.

`/voice/stt-latency` is the end-of-speech-to-action stage breakdown. Only the browser can measure
the whole path, so it posts the merged sample; every field is clamped on arrival rather than
trusted, because a diagnostic that can be poisoned into showing impossible stages is still
believed. `GET` returns per-stage p50/p95/max plus a separate command-only total, `DELETE` starts
a fresh measurement run, and every sample is also written to `daemon.log`, which is what survives
a restart.

`/voice/barge-in-diagnostic` records the result of the browser's playback sidechain probe.
It accepts a confirmed/rejected outcome, Silero/energy detector, optional agent/system origin, peak probability, and peak RMS.
The daemon validates and clamps the browser-supplied values before writing the record to `daemon.log`.

`/voice/playback-diagnostic` records one transition between two segment files in the same speech stream.
It accepts `{event: "handoff", streamId, previousClipId, nextClipId, handoffMs, queuedAtEnd, preloaded}`.
`queuedAtEnd` says whether synthesis had produced the next clip before the prior clip ended.
`preloaded` says whether the standby browser media element had requested that next URL.
The daemon bounds identifiers and the measured gap before writing the record to `daemon.log`.

`/voice/capture-diagnostic` records the client frame watchdog's stalled/recovered reports:
event, detector, silent milliseconds, `AudioContext` state, track state and muted flag, and
the recovery-attempt count, each clamped on arrival.
A stall logs at WARNING because it is the durable evidence a dead phone microphone leaves at
the moment it dies — the failure this exists for was reconstructed from the access log hours
later while the UI said "listening" throughout.

`/voice/deferral-diagnostic` records one resolved unfinished-utterance deferral:
`{outcome, kind, trigger, source, completion, extensionMs, words, heldMs}`, where `outcome` is
`merged`, `submitted`, `held`, or `discarded`, `kind` is `conjunction`, `preposition`, or
`article`, and `source` is `heuristic` or `assistant`.
`completion` is the P(finished) score that justified the hold and `extensionMs` is the window that
score bought; both are recorded because the wait is no longer one length for every trigger, so a
record without them names the word that fired but not whether its prior was worth the silence.
An absent or unparseable `completion` is stored as `-1` rather than `0`, which would read as
certainty.
`source` separates two different claims: only `heuristic` can be a false positive in the
`submitted` sense, because an `assistant` park has no release timer and never submits itself.
The trigger token is required and is narrowed to alphanumerics, spaces, apostrophes, and hyphens
before it reaches a log line; the counts are clamped.
It is posted on resolution rather than at the deferral, because the outcome is what judges the
heuristic: `merged` caught a real trail-off while `submitted` cost the operator one patience
extension for nothing, so the ratio of the two is the false-positive rate the word lists are
tuned against (`design/features/voice.md`).

The Talk client first calls `/voice/prepare-submit` to recheck the live Agent target, bounded text, and non-overridable delivery protections without writing input.
It then sends Agent drafts through the mounted terminal's ordinary xterm/WebSocket input path, not through `/voice/submit`.
That is the only path that can append to text already held by the interactive application composer and then use the exact carriage return used by the visible Send control.
For paste-and-submit, the mounted pane waits 180 ms between bracketed paste and carriage return so Codex and other interactive TUIs can commit the composer text first.
Its browser acknowledgement is emitted only after that carriage return, and a missing or replaced pane rejects the request so Talk keeps its draft.
The endpoint remains a compatibility API: it is agent-only, rejects control characters, caps text at 20,000 characters, deduplicates
bounded recent `utterance_id` values, writes text plus one Enter, and advances the ordinary
human-input revision.
It refuses the prompt queue's non-overridable readiness reasons before claiming an utterance id.
Interrupt sends one Ctrl-C and records the same boundary.

Approval `prepare` requires a focused session whose stabilized state and current PTY screen both say approval.
It returns a one-use 20-second confirmation id plus the bounded operation text actually visible on that screen.
`confirm` rechecks the session, agent run, approval classifier, expiry, and screen fingerprint before writing Enter.
`cancel` invalidates only the challenge.
There is no bulk form.

`GET /voice` carries the selected TTS provider plus a provider map whose entries separate local
availability, diagnostic, and capability flags (`offline`, `voice_catalog`, `preview`,
`pronunciation`, `model_download`).
The Edge entry includes only cached integration and voice-catalog state; the GET starts no process
and makes no network request.

`GET /voice/providers/edge` returns that cached Edge entry.
`POST /voice/providers/edge/probe` explicitly starts the configured external Python and checks that
its `edge-tts` package loads.
`POST /voice/providers/edge/install` requires `X-Mux-User-Gesture: edge-tts-install`, starts one
staged managed install or repair, and returns `202 {started, ...provider_status}`.
Provider status carries `managed.status` (`not_installed | installing | ready | error`), the current
install phase, exact requirement/interpreter, `uv_available`, timestamps, and any error.
The POST returns `started: false` when the same install is already live; progress is polled through
the network-free GET rather than held on one request.
`GET /voice/providers/edge/voices` returns the last-good cached catalog.
`POST /voice/providers/edge/voices/refresh` explicitly asks the Microsoft consumer service for its
structured catalog; a refusal is `503 {error, code}` and does not discard cached voices.
`GET /voice/providers/edge/preview?voice=` sends one fixed non-sensitive sentence and returns MP3;
it requires the saved risk acknowledgement and a working external integration.

`/voice/speak` validates and synthesizes bounded application-authored text through the configured TTS provider without transcript reading, summarization, or a model call.
The optional client-generated stream ID lets the requesting tab claim live segment events before the first synthesis finishes.

It has four shapes, because the assistant produces its reply over several seconds and the operator should not wait for the last sentence to hear the first:

- Asynchronous open (`text: ""`, `final: false`, `continue_stream` absent): creates an empty stream and returns `{stream_id, queued: 0, stream_open: true}` without synthesis.
  The assistant uses this before its first sentence so all later requests are acknowledgement-only appends.
- Default (`continue_stream` absent): opens a stream and synthesizes its opening clip inline, returning it so a lost `voice_clip_ready` still has the HTTP response as a playback fallback.
- `continue_stream: true`: appends raw normalized text to an already-open stream.
  The response is a queue acknowledgement (`{stream_id, queued, segment_index, stream_open}`), not a clip.
  Synthesis runs on that stream's single worker after a bounded append-coalescing window, and accumulated fragments are segmented once at natural boundaries.
  Appending to an unknown or completed stream is a `409`.
- Empty `text` with `final: true` and a `stream_id`: closes the stream with nothing more to say, which is what a turn that ended on a tool result needs.

`final: false` leaves the stream open.
Its segments carry `segment_count: 0`, meaning unknown, until the closing one carries the real total; a client must treat a non-positive count as "still open" rather than as the last segment.
Ordering is the invariant: one worker drains one raw-text buffer and one sealed-segment FIFO per stream, so clip indices are monotonic however the appends arrive.
The same immutable provider profile drains the entire FIFO.
A Settings switch or provider-option edit affects the next stream only.
`voice_stream_closed` (`stream_id`, `segment_count`, `failed`) marks the end, including the case where a stream ends without a final clip - a failed segment ends its stream rather than speaking the rest out of order.

`/sessions/{id}/voice/generate` reads the latest assistant reply using the session/global effective content mode unless `content_mode` is supplied.
The request override is validated, applies to one clip only, and never mutates the session's persistent read-aloud preference.
The optional stream ID has the same claim-before-request role as `/voice/speak`.
Both it and `/voice/speak` refuse with `409 read aloud is off` while the `tts_enabled` master is off: the master gates generation everywhere, not only on the automatic `turn_ended` path.

Automatic, manual, and one-shot application-text synthesis returns the first coherent clip with `stream_id` and `segment_count`, then emits ordered `voice_clip_ready` events sharing `stream_id`, `segment_index`, and `segment_count`.
Acknowledgement-only application streams emit the same ordered events but return no clip from their open or append requests.
Agent replies of at most 420 characters stay in that one clip; longer replies prefer a complete opening sentence before continuing.
Application speech prefers a natural opening around 120 characters and permits a complete sentence through 200 characters before a word-boundary cut.
Its later fragments combine into complete-sentence batches up to 420 characters while the previous clip synthesizes or plays.
The wide bound stays for agent replies, where the coherence of somebody else's prose matters more than the first second.
Each ready segment is independently playable, and later segments continue in tracked background tasks after the HTTP response.
Summary/verbatim selection remains the existing session/global contract.
Anchored clip reuse also requires the provider profile's `synthesis_key`; changing provider, voice,
prosody, Kokoro model revision, speed, or Kokoro lexicon cannot return older audio.

## Delivery diagnostics

```text
GET /automation/injection-safety
```

Version 2 returns research-only per-session delivery checks/evidence, parser coverage, and
aggregate shadow metrics. `authorizes_actuation` and every session's `authorized` are always
false. Prompt bodies and terminal bytes are never included.

```text
GET /api/diagnostics/status-health
GET /api/diagnostics/background
GET /api/diagnostics/notifications[?days=7]
GET /api/diagnostics/network
DELETE /api/diagnostics/network
GET /api/diagnostics/export
GET /api/diagnostics/prerequisites
GET /api/diagnostics/doctor
```

`status-health` reports the fleet's transition ledger: proven/inferred counts, bounds, alarm.
It aggregates the detection-hierarchy counters (`consolidation_counters`:
`screen_classifier_blind`, `screen_blind_repaints`, `cli_state_disagrees`,
`nested_children_observed`, `standing_activity_expired`, `inferred_idle_contradicted`) and
lists `classifier_blind_sessions[]`; two or more blind
sessions raise the alarm with reason `screen_classifier_blind`, and three or more turn ends
read off a screen and then contradicted by the same turn raise it with reason
`inferred_idle_contradicted` (`features/status-detection.md`).
It also reports `identity_collisions[]` — live agent sessions sharing one
`(backend, native_session_id)` or one transcript path (`{kind, backend, value, sessions}`)
— and any entry raises the alarm with reason `identity_collision`: two sessions on one
conversation is the cross-attribution that renders one session's status and tokens under
another's identity.

`background` reports whether the daemon's long-lived loops are actually running:
`loops[]` (name, running/stopped, restarts, faults, last fault + timestamp, iterations,
seconds since progress), `degraded[]`, and per-subscriber `event_bus` drop counts and queue
depths - with `coalesced` (per type), `coalesced_total` and `recent_coalesced` (the last 50
folds: session, type, kept and folded source, `after_ms`, `turn_epoch`, `turn_id`, `call_id`),
because a hook/transcript report folded into its twin reaches no subscriber and no `events`
row - plus `tier0_capture` (captured/dropped, last error) and `deterministic_consumers`
(findings, last error, loop liveness — a detector that stopped producing findings is
otherwise indistinguishable from a quiet fleet — and `code_graph_sync`, each Project's last
code-graph sync with the tree: `outcome` `seeded`/`synced`, `reason`, `files`, `stale`,
`parsed`, `removed`, `relinked`, `elapsed_s`) plus `project_contexts` (fixed path, size bound,
reads, writes, blank-file creates, and last read error). Both are in-memory per daemon
boot and do not survive a restart.
`git_monitor` reports the Git monitor's own account (`features/git.md`): `cadence_seconds`,
`targets`, `dirty_targets`, `reads` keyed by cause (`initial`, `change`, `sweep`, `poll`),
`changes_received`, `last_read_seconds`, `slowest_read_seconds`, and `watch` (roots, live
watches, roots cooling down or unwatched, batches and paths received and how many mattered,
starts, failures, the last failure, ignore-listing refreshes and failures); null when no monitor
runs.

It also reports **what each loop costs**, not only whether it lives. Every `loops[]` entry
carries `busy_seconds` (wall time inside `iteration()` bodies, **awaits included**),
`busy_share` (that time over the loop's uptime), `mean_seconds`, `p50_seconds`, `p95_seconds`
and `slowest_seconds`, and `costliest[]` ranks the top loops by `busy_share`. Because awaits
count, where a loop puts its waits is part of its reported cost: a loop that awaits its batching
window inside the guard reports that as its own cost while the event loop was free throughout.
Keep waits outside the guard and wrap only the work. `busy_seconds` is wall time, not CPU, and
is not evidence of blocking — `loop_lag` is the only measurement that separates an await from a
stall. **Iteration counts
are not a cost signal and reading them as one hides the expensive work by construction**: a loop
that ticks rarely and costs a great deal per tick ranks last by frequency. Measured 2026-08-05,
`process-inspector` ran 0.15 iterations/sec — second-least frequent of 27 loops — while
consuming 45.2% of the daemon's CPU samples.

Entries with `aggregate: true` are not loops: they are per-session work timed under one name
across every session (`background.account`): `session:transcript-observer`,
`session:transcript-switch`, `session:agent-discovery`, `session:agent-exit-check`. They rank in
`costliest[]` like any loop, are never started or restarted by the supervisor, and never count a
fault (the session task handles its own).

`gil_switch_interval_ms` is the interpreter's GIL switch interval in force (`gil_switch_interval_ms`
in the config, applied at start and live on change).

`supervisor_link` is the daemon's connection to the PTY supervisor, or `null` without one:
`connected`, `lost` (socket down, supervisor alive - reattaching), `supervisor_pid`, the
`capabilities` it announced (empty for a supervisor that predates them), `reconnects`, `gaps`
(times the supervisor stopped sending a session's output because this daemon fell behind),
`recoveries` by kind (`delta`, `full` - the whole buffer re-seeded - and `failed` attempts),
the sessions `recovering` right now, `consumer_overflows` (a session's own consumer fell behind
its staging budget) and `output_dropped_bytes` (bytes discarded and asked for again, not lost).

`worker` is the worker process (`design/features/worker-process.md`): `enabled`
(`worker_process_enabled`), `state` (`disabled`, `stopped`, `starting`, `running`, `backoff`),
`ready`, `pid` (the worker's own) and `launcher_pid` (the spawned process when it is a Windows
venv launcher, else `null`), `port`, `spawns`, `restarts`, `generation` (how many workers have
connected; a service reloads a worker whose generation it has not pushed its state to),
`last_exit_code`, `last_error`, `uptime_seconds`, the `services` it hosts, its `build`,
`notices_unrouted`, and `connection` (the framed IPC connection's counters, or `null`).

`terminal_gateway` is the terminal gateway host (`design/features/terminal-gateway.md`): `enabled`
(`terminal_gateway_enabled`), `state` (`disabled`, `unavailable`, `stopped`, `starting`, `running`,
`backoff`), `ready`, `reason` (why it is `unavailable`), `gateway` (its discovery record without the
token, or `null`), `spawned_here` (this daemon started it rather than finding it), `configured_port`,
`build_id` (this daemon's own build of the gateway), `spawns`, `adoptions` (gateways a previous
daemon left running), `replacements` and `last_replacement` (gateways replaced for another build,
protocol or port, and why the last one was), `restarts`, `last_exit_code`, `last_error`,
`uptime_seconds`, `connection` (`RemoteHub.stats()`), `carrying` (whether the gateway serves this
daemon's supervised terminals now - the same answer `terminal_transport` gives), `settled` (this
daemon's first gateway connection has come to something), `placement` (`remote` - terminals the
gateway holds now - `handovers`, `takebacks` and `last_takeback_reason`), `unreachable_seconds` (how
long a gateway still running has refused this daemon's control connection, or `null`),
`probe_misses` (pings that went unanswered while this daemon's own loop ran on time), `hung_ends`
and `last_hung_reason` (gateways ended as hung, and why the last one was).

`governor` is load shedding (`background.pace` / `background.defer`): `attached`, whether the
loop's recent lag puts it in `shedding` (`recent_max_lag_seconds` over `window_seconds`, against
`lag_threshold_seconds`), the bounds (`max_stretch` cadences, `max_extra_seconds`), `deferrals`
since start, and `deferred` per name: `count`, `seconds` held back, `longest_seconds`, `waiting`
(a deferred wait in progress) and `last_at`. Names are deferrable loops plus `git-sweep`, the Git
monitor's safety sweeps; loops in `background_tasks.NEVER_DEFERRABLE` never appear.

`loop_lag` reports scheduling delay for the event loop itself: `p50/p95/p99_seconds`,
`max_seconds` over a bounded window, `worst_seconds` retained for the whole process lifetime,
and `stalls` (samples at or beyond `stall_threshold_seconds`). Everything on that loop shares
one thread, so a single synchronous call delays every terminal write, websocket frame and HTTP
response behind it, and no per-subsystem metric reports that. Investigation procedure:
`development/PERFORMANCE_RUNBOOK.md`.

`stall_watchdog` answers *where* the loop was for each stall of `threshold_seconds` (3 s) or
more: `recent[]` carries one record per explained stall with `duration_seconds`, the main
thread's frames leaf first (`main_thread`, `main_leaf`), every worker thread that was busy
(`busy_threads[]`), a host reading (`host.cpu_percent`,
`host.memory_percent`, `host.process_count`), how many dumps fired (`dumps`), and
`canary_starved`.
Each record also carries `diagnosis`: `verdict` (one of `loop_blocking_call`, `loop_saturated`, `gil_convoy`, `host_starved`, `blocked_wait`, `unsampled`), `reason`, `window_seconds`, `loop_cpu_share`, `others_cpu_cores`, `process_cpu_cores`, `host_cpu_share`, `ready_queue_max`, `top_threads[]` (`name`, `ident`, `cpu_seconds`, `share`, and `work`, the executor work label an accounted worker spent the window on), `top_work[]` (`label`, `count`, `cpu_seconds`), `gil_holder` (`source` is `py-spy` or `cpu`), `blocked_threads[]`, `blocked_count`, `parked_threads`, `db_lock_waiters`, and `external_dump` when a `py-spy` dump ran.
`busy_threads[]` lists only threads that were not parked and, where CPU was measured, used it, each with `cpu_seconds`; `host.cpu_percent` is measured across the stall's window.
The snapshot adds `verdicts` (count per verdict this boot) and `profiler` (`thread_cpu`, and `external_dump` with `available`, `source`, `executable`, `runs`, `failures`).
Verdict definitions: `design/features/daemon-resilience.md` § What kind of stall it was.
The snapshot reports `capture_mode=python_gil_required` and `gil_held_stacks_available=false`.
Frames come from owned Python frame references, sampled off the event loop and retained in `<data_dir>/loop-stalls.log`.
Native GIL-held stalls can prevent sampling, and canary starvation reports that coverage limit without inventing a blocking frame.
Explained records persist to `mux.db` (`loop_stalls`, `design/features/operational-telemetry.md`) and are logged as `loop_stall` in `daemon.log`.
Recovery contracts: `design/features/daemon-resilience.md`.
`executor_work` reports CPU spent off the loop per callable across every accounted executor (`executor_accounting.py`): `labels`, `running`, `since_start[]` and `recent[]` over the last `recent_seconds` (60), each row `label`, `count`, `cpu_seconds`, `wall_seconds`, costliest first.
Its `pools[]` reports each executor's occupancy since start: `name` (the thread name prefix), `max_workers`, `threads`, `running`, `queued`, `peak_running`, `peak_queued`, `submitted`, `max_wait_ms`, and `wait_ms` (`p50`, `p99`) over the last 2,048 items, where a wait is the time from submission until a worker took the item.
Each row also carries the pool's state now rather than since start: `oldest_wait_ms`, how long the oldest item still waiting has waited (0 with nothing queued), and `longest_running[]` (`label`, `seconds`), up to five items being run, longest first.
A pool with every worker busy and an item waiting five seconds or more is saturated, which `daemon.log` reports as `executor_saturated` (`development/PERFORMANCE_RUNBOOK.md` § Executor saturation).
`worktree_graveyard` reports the daemon's one graveyard purger (`worktree_graveyard.GraveyardPurger`): `active` (the graveyard being purged, or `null`), `active_seconds`, `waiting[]` (graveyards with a pass queued), `sweeps_waiting`, `sweeping` (a startup sweep is listing graveyards now), `requests`, `coalesced` (requests folded into a pass already queued), `passes`, `removed`, `failed`, `stopping`, and `last_pass` (`root`, `requests`, `removed`, `failed`, `outcome` of `ok`, `error` or `stopped`, `waited_seconds`, `duration_seconds`), or `null` before the purger exists.
`screen_classification` reports the shared screen-verdict cache (`entries`, `hits`, `classifications`, `classify_seconds`, `hit_rate`).
`transcript_stats` reports the transcript tailers' shared stat passes (`batched_stat.py`): `passes` and `stats`, so `stats / passes` is how many followed files each worker hop served.
`queue_reads` reports the prompt queue's per-tick reads answered from memory between writes (`entries`, `hits`, `misses`, `generation`, the count of operations that wrote), or `null` before the queue store exists.
`event_journal` reports event persistence behind the emit (`event_journal.py`): `next_seq`, `written_seq`, `pending` (what a hard kill would lose), `max_pending`, `batches`, `events_written`, `events_per_batch`, `dropped`, `failures` and `last_error`.
`process_priority` reports what the process inspector has lowered to keep the fleet
below this process (`target`, `lowered_total`, `lowered_last_pass`, `denied_pids`); while
sampling runs in the worker these are the worker's counts.
`process_sampling` reports `in_worker`, `worker_attached`, `remote_passes`, `local_passes`, `remote_failures` and `last_failure` (`design/features/processes-and-previews.md` § Where the pass runs).
`deferred_passes` includes passes skipped while no worker was ready, and `consecutive_deferrals` resets on the first successful pass.
`loads` counts completed live-state transfers, with `last_load_bytes` and `last_load_chunks` for the most recent transfer.
The last successful remote pass supplies `last_remote_seconds`, `last_delta_bytes`, `last_upserts` and `last_patches`.
`ghost_windows` reports the ghost-window sweep (`design/features/ghost-windows.md`): `available`, `enabled`, `cadence`, `swept_total`, `recent[]`, and `sweeps` (`in_worker`, `here`, `worker_failures`), or `null` when there is no sweeper.
`transcript_discovery` reports where the native-conversation discovery walks ran (`design/features/worker-process.md`): `worker_attached`, `remote_scans`, `local_scans`, `remote_failures`, `last_failure`, and `last_remote_seconds`.
`usage_index` reports the agent usage index (`design/features/agent-usage.md`): `running`, `passes`, `last_pass_at`, `backlog`, `waiting_for_quiet_host`, `conversations_read`, `bytes_read`, `remote_calls`, `local_calls`, `failures`, `last_failure`, and `history_rows_corrected`.
`canonical_telemetry` reports the canonical ledger's collection (`design/features/operational-telemetry.md`): what was accepted and backfilled, the catch-up stream and passes, provider batches and drops, the last reconciliation, seals and their invalidations, refused observations, storage, schema, `queue_depth`, `running`, `last_error`; and where the ledgers run: `in_worker`, `worker_opens` (worker generations they have been opened in), and what is waiting for a worker - `buffered_events`, `buffer_dropped` (the oldest observations let go past the 50,000 bound), and `worker_unavailable` (deliveries the worker could not take).
`listener_guard` reports closed listeners found and rebound, and carries
`accept_failures_absorbed` (`absorbed`, `last_error`, `last_at`): per-connection accept
failures the event loop's proactor absorbed without closing the listener
(`design/features/daemon-resilience.md` § Listener guard).

This is the surface that makes a poller which died — the
audited failure mode where a feature silently stops for the rest of the process lifetime —
visible instead of merely absent.

`diagnostics/notifications` reports append-only notification planner and delivery outcomes over a recent retained window.
`days` defaults to 7 and must be positive and no greater than the configured operational-telemetry retention.
The response carries `since`, `until`, `hours`, record and candidate totals, grouped rows under `by_category`, and a `waiting` aggregate with candidate, hold, suppression, settle, delivered push, delivered candidate, failure, and delivered-push-per-10-hour counts.
Rows are content-free and include no notification body, terminal content, endpoint, preference payload, or credential.

`diagnostics/network` reports a daemon-local measurement window with totals, per-peer HTTP and WebSocket counters, normalized HTTP route templates, named WebSocket channels, and `websocket_sent_payloads[]` rows keyed by `peer`, `channel`, and `kind`.
Each classified row contains `frames` and `bytes`; PTY kinds are `attach_replay`, `delta_replay`, `resync_replay`, and `live_output`.
These rows are a non-additive breakdown of already-counted sent WebSocket binary frames.
HTTP byte counts are encoded response and request bodies, excluding headers and transport
overhead.
Traffic the terminal gateway carried for the same browsers is folded in from its `metering`
reports: it counts in the totals and under each peer, and its routes and channels carry the suffix
` (gateway)` (`pty (gateway)`), so the window says which process moved which bytes.
A report is cumulative over the gateway process's life, so a window counts only what a gateway
carried inside it: a reset starts every gateway from its latest report, and a gateway that was
already running when the window opened is counted from its first report in it.
WebSocket byte counts are application text/binary frame payloads before per-message compression.
The DELETE form records the prior totals in the rotating daemon log and resets the in-memory
window without disrupting live sessions.

`diagnostics/export` returns one aggregated bundle for a connection report: `config`
(sanitized `public_dict`, no secrets and no token), `remote_status`, `firewall`, `network_usage`,
`status_health`, `status_timeline_sink`, and `logs` with bounded tails of `daemon.log` and
`redeploy.log`.
It never includes terminal bytes or message content; the two logs are command-free by design.
`swemux doctor --export` prints the same bundle from the CLI.

`diagnostics/prerequisites` reports the presence of Git, Node, npm, and Tailscale, each with `id`, `label`, `purpose`, `present`, `path`, `download_url`, and `install_command`.
It backs the onboarding checklist so a feature that needs an absent tool reads as unconfigured rather than broken.
Both forms are excluded from the counters so observing a window does not change it.

`diagnostics/doctor` is the consolidated read-only report behind `swemux doctor` (no `--export`).
It is aggregation, not new capability: the handler gathers the payloads the diagnostics above already produce (health, remote status, firewall, prerequisites, status-health, background loops, the harness registry) plus the one class of fault nothing else exposes, the **observation-freshness** check, and the assembly is a pure function in `doctor.py`.
The response carries `version`, `generated_at`, `ok` (false when any check failed), a `summary` count of `ok`/`warn`/`fail`/`unavailable`, a machine-readable `capabilities` block (versions, platform, per-harness detection, remote and firewall availability, and `optional_assets[]`), a flat `checks[]` list, and `observation_freshness[]`.
`optional_assets[]` is the first-use inventory a clean machine has none of: preview capture and each on-demand speech model, as `{id, label, state, remedy}` with `optional_asset:<id>` checks beside it.
Each keeps its **own** `state` string rather than a boolean, because "the extra was never installed", "the extra is here but the browser binary is not", and "the model has never been downloaded" are different facts with different commands, and a consumer that only sees `false` cannot tell an operator which to run (`development/NEW_USER_RELEASE_READINESS.md` owns the inventory).
Severity is `optional` throughout, including `error`: none of these is a fault, and a clean install must not exit-code `swemux doctor` non-zero for having downloaded nothing.
A voice row whose feature is switched off says so ("nothing has fetched it") rather than reporting an absence as a missing capability.
Each check is `{id, category, title, status, severity, detail, remedy}`; `status` is `ok`/`warn`/`fail`/`unavailable` and `severity` separates a `critical` fault (a lost supervisor, a dead background loop, a stale observation that blocks delivery, a needs-repair firewall rule) from an `optional` unavailable feature (a harness not installed, Tailscale logged out) and pure `info`.
Every failed check carries a concrete `remedy`.
Each `observation_freshness[]` row is one agent session whose observation the daemon can no longer trust - `{id, name, backend, reason, since, seconds_stale, diagnostic, delivery_blocking}` - drawn from the same `observation_stale_since`/`observation_stale_reason` fields the per-session state-log exposes (`features/status-detection.md`).
Like `export`, the report is built from already-sanitized sources and content-free rows, so it never includes a secret, terminal bytes, prompt or message content, or a credential.
This endpoint is what `swemux doctor` reads when a daemon answers, and it is unchanged by the CLI's daemon-less fallback: `unchecked` never appears here and the payload carries no `mode` field (see "`swemux doctor` without a running daemon" under CLI).

## Configurator agent

```text
GET  /api/configurator/options
POST /api/configurator/launch    {project_id?, harness?}
```

`options` is what the launcher needs before it is pressed: `harnesses[]` (registered agents this machine can actually run), `default_harness` (the one a plain press would use, or null), `configured_default` (the operator's own `default_harness` setting; `""` means resolve by detection), `install_mode` (`source`/`frozen`/`installed`), `source_checkout`, and the registered `projects` count.
It is its own request rather than something the button recomputes because detection shells out to probe CLI versions; a surface holding the button asks once when it opens and renders a disabled control with a reason rather than one that fails when clicked.

`launch` spawns a configurator session and returns **exactly the body `POST /api/sessions` answers with**, `201`.
The browser places a new session into a pane itself, so a launcher returning a shape of its own would need a second placement path that drifts from the one every other launch uses; the record already carries `configurator: true`.
The prompt travels as `seed_text` (the agent runs it), never `stage_text`: the human pressed a button whose label says it starts a conversation.

Two refusals, both `409` and deliberately distinct, because they are different problems with different fixes: `no_harness` (with `candidates[]`) when no agent is installed and enabled, or when a named one is not among them; `no_project` when none is registered.

`SessionRecord.configurator` is set here and by nothing else, and is **not** a `SpawnRequest` field: were it one, `request_spawn` would be a way for any agent to ask for a session that can rewrite this install's settings, and the human approving that request would read it as an ordinary spawn (`features/configurator.md`).

The MCP tools that marker unlocks are listed only to such a session (`features/configurator.md`). Five reads — `configurator_capabilities` (section-scoped; the 197-row settings catalog is omitted unless named), `configurator_guide`, `configurator_diagnostics`, `configurator_device_settings`, `configurator_project_settings` — and one write per settings location:

- `configurator_apply_settings` runs the same `update_config` path as `PATCH /api/config`, reporting `hot_applied` and `restart_required` separately.
- `configurator_apply_project_settings` runs the same revision-guarded `write_project_config` path as the whole-document half of `PUT /api/project/config`, merging over the existing file and refusing the forbidden project fields.
- `configurator_edit_device_settings` writes one per-device settings domain through **path-scoped operations** rather than a document, because most domains are stored opaquely (every one but `alerts`, `notifications` and `pushScope`) and nothing in the daemon can validate one. It is guarded by a content digest the caller must have read, backs the previous file up, and emits `settings_changed` so every attached browser repaints.

All three refuse as typed results that change nothing, rather than as protocol errors: the agent has to be able to tell "bad value" from "server broke".

## History and reviews

```text
GET    /history[?q=&scope=all|user|assistant|metadata&backend=&project=&state=&external=&time_basis=last_message|started&date_from=&date_to=&cursor=]
GET    /history/projects
GET    /history/{id}/transcript[?q=&scope=all|user|assistant|metadata]
GET    /history/{id}/detail           {entry, transcript: index state}; never parses
GET    /history/{id}/messages[?after=|before=|around=&limit=]   indexed messages by ordinal
GET    /history/{id}/matches?q=&scope=all|user|assistant        {matches}
GET    /history/{id}/notes            {annotations, scan_records}
GET    /history/{id}/tool-calls[?from=&to=]   tool calls with inputs, by ordinal range
GET    /history/backfills[?project_id=]
POST   /history/backfills              {project_id}
GET    /history/backfills/{job_id}
DELETE /history/backfills/{job_id}
GET    /history/scan
POST   /history/scan
DELETE /history/scan
GET    /history/duplicates
POST   /history/duplicates/repair     {dry_run?}
POST   /history/{id}/resume           {project_id, ...}
GET    /history/{id}/branch-points    cut points of an ended conversation, for a scheduled fork
DELETE /history/{id}
POST   /history/{id}/second-opinion   preview/confirm with project_id (no in-app caller)
GET    /history/{id}/handoff
```

`time_basis` both orders the page (newest first) and scopes `date_from`/`date_to`, and defaults to `last_message` - the most recent conversations, which is what every caller of this listing means. Ordering falls back through last message → exit → native start → spawn so a run with no indexed messages still has a position; the date range does not fall back, so it excludes such a run outright (`features/history.md`).
`cursor` is opaque and keyed on the same ordering expression, so a cursor taken under one `time_basis` must be used with that same basis; changing the basis restarts the listing.
A request carrying `q` is a **search** and is bounded and serialized; one without it is a listing and is neither (`features/history.md`).
A search that outruns the daemon's ceiling answers `503 search_budget_exceeded` and is stopped mid-statement, so the refusal is also the release of the thread every other history read shares.
A search whose client has already disconnected by the time it reaches the front of the queue answers `{items: [], next_cursor: null, abandoned: true}` without running; nothing reads that body, and it exists so the case is one branch rather than an exception.
A listing's rows and `/detail`'s `entry` omit `argv_json`, which Resume reads from the stored row, and carry `generated_title_annotation` as `{stability}` only.
The listing refreshes changed rows' time summaries for at most 250 ms and answers with what is stored for the rest; their reads land for the next listing.

The History reader's routes answer from the run's row and its message index (`features/history.md`):

- `GET /history/{id}/detail` returns `{entry, transcript}` without parsing anything.
  `transcript` is `{available, indexed, current, indexing, message_count, abandoned_messages, tool_calls, indexed_at}`.
  `current` compares the index's watermark with the conversation's; `indexing` is true while a background reindex runs, which this route schedules when the index is missing, behind, or older than the abandoned-message count.
  `abandoned_messages` and `tool_calls` are `null` for an index written before they were recorded.
  A conversation whose file is gone answers `200` with `available: false`, never `409`.
- `GET /history/{id}/messages` returns `{messages: [{ordinal, role, ts, text}], has_more_before, has_more_after}`.
  `ordinal` is the message's index in the parsed conversation, the same number a match carries, and a message with no text (only tool calls) has no entry, so ordinals have gaps.
  Exactly one anchor applies: `around` returns half the page before the ordinal and the rest from it, `before` pages backward from an ordinal, `after` forward from one, and none starts at the beginning.
  `limit` defaults to 60 and is clamped to 1-400; a non-integer anchor is a `400`.
- `GET /history/{id}/matches` returns the in-conversation matches the browser steps through, bounded by the run's row-id range in the index.
- `GET /history/{id}/notes` returns the run's annotations and its `scan_records`, loaded beside the conversation rather than with it.
- `GET /history/{id}/tool-calls` returns `{messages: [{ordinal, role, ts, has_text, tool_calls: [{id, name, input}]}], mtime_ns, size}` for messages in the inclusive `from`/`to` ordinal range.
  It is the one reader route that reads the conversation itself, through the shared conversation index (`features/conversation-index.md`), which keeps the result until the conversation changes; it answers `409 transcript_unavailable` when the conversation cannot be read.
- `GET /history/{id}/transcript` keeps its whole-conversation shape for scripts and the CLI, and replaces the run's indexed messages only when the index's watermark does not match the parse it returns.

Resume/review confirmation must target an existing Project and starts at its root.
Every route that reads a run row's conversation - `GET /history/{id}/detail`, `GET /history/{id}/tool-calls`, `GET /history/{id}/transcript`, `GET /history/{id}/branch-points`, `POST /history/{id}/resume` and a fork - resolves the conversation by id when the row's recorded `transcript_path` no longer exists, and writes the corrected path back to the row (`features/history.md`).
A `409 transcript_unavailable` from any of them, or `available: false` from `/detail`, therefore means no file answers to that conversation id, not that mux lost track of where the CLI moved it.
`GET /sessions/{id}/transcript` does the same search for a session in a terminal state and never for a live one.
Resume returns `409 conversation_live` (with the owning `session_id`) when a live session currently claims the row's native conversation; Branch, not resume, is the flow for forking a live conversation.
It returns `409 conversation_held` (with `holder: {kind, pid, job_id, name}`) when a CLI process mux does not own holds the conversation — a Claude background agent is the case that occurs — because that CLI answers a second opener by exiting rather than by refusing to start.
It returns `503 resume_failed` (with `attempts` and the pane's own cleaned last output in `detail`) when the resumed pane died inside its settle window; the pane is discarded rather than returned.
History rows and transcript entries carry `held_by: {kind, pid, job_id, name, detail}` while a live process holds their conversation, read fresh per request and never stored.
The resumed pane keeps the conversation's effective visible name (manual name, or generated title while auto-named) with no suffix, and it keeps the conversation's `agent_run_id` too: the resume continues one transcript, so it continues one history entry rather than opening a second over the same file.
A resume inherits that effective name before any new run is minted, so a generated title does not disappear with the old annotation key. A row the user renamed resumes under that name, never under its generated title.
Whether a resume continues the conversation is the adapter's rule: `codex resume` always does, `claude --resume` only at the conversation's recorded root. A Claude resume into a different root is a new conversation and gets its own entry plus a `resume` lineage edge.
`GET /history/duplicates` reports conversations still split across several rows. `POST /history/duplicates/repair` folds each back into its earliest row and defaults to `dry_run: true`, reporting the keeper, the rows it would remove, the values it would carry over, and any group skipped because a live pane is still writing to a duplicate. It never edits native transcripts and never touches a quarantined row.
Backfill jobs are daemon-local, cancellable, idempotent scans of complete shared native CLI history, scoped to one Project by cwd ownership.
`/history/scan` is the global, user-triggered counterpart of the startup reconcile, scoped to the enabled harnesses rather than to a Project.
`POST` starts the single scan (a second start while one runs is a no-op that returns the in-flight job), `GET` returns its `{status, phase, backends, scanned, processed, imported}` job for polling, and `DELETE` requests cancellation.
It exists because a first import can be expensive on a machine with a large history, so it runs in the background with progress and can be cancelled rather than blocking startup.
Handoff Markdown exposes the swe-mux history ID, provider-native session ID, and recorded native
transcript path; transcript bytes remain in the provider-owned file and are never copied into the
export. A missing or stale transcript pointer is reported explicitly.
When the run's Project opts into `timeline_handoff` (Phase 7.7), the Progress section is regenerated
phase-structured from the run's scan spine; otherwise it falls back to annotation summaries.
`GET /history/{id}/notes` (and the `GET /history/{id}/transcript` payload) carries the run's `scan_records` alongside its
annotations, so the Run-notes view renders the behavioral spine (`features/scan-timeline.md`).
History rows expose lifecycle `spawned_at`, nullable conversational `native_started_at`, nullable
`last_message_at`, and nullable `last_message_role: user|assistant`. Start/last are chronological
bounds of valid provider-native user/assistant timestamps, even when native records are written
out of order. Transcript messages expose nullable provider-native `ts`; missing timestamps are
not synthesized from exit time or file metadata.

## Git and processes

```text
GET    /git/projects
POST   /git/projects/resolve
GET    /git/projects/{scope_id}
GET    /git/worktrees
GET    /git/graph
GET    /git/commits/{oid}/changes
GET    /git/diff
POST   /git/init                     {project_id, ignore_swe_mux?: bool}
GET    /git/swe-mux-setup            ?project_id=
POST   /git/swe-mux-setup            {project_id, decision: keep_visible|ignore_all|never_ask}
POST   /git/worktrees
POST   /git/worktrees/session
DELETE /git/worktrees
GET    /land[?project_id=]
POST   /land                         {project_id, worktree_root, kind?}
DELETE /land/{request_id}
GET    /land/{request_id}/events
GET    /land/verify-command          ?project_id=&worktree_root=
PUT    /land/verify-command          {project_id, command, revision, worktree_root?}
POST   /land/verify-command/approve  {project_id, worktree_root, digest}
GET    /processes[?session=&include_ended=1&unique_memory=1&summary=1]
POST   /processes/action             {session_id, pid, identity_id, action}
GET    /previews[?session=]
POST   /previews                     {session_id, url, approved?, open_page?, attach?, target_session_id?, direction?, target_view_id?}
POST   /previews                     {kind:"static", project_id, path, worktree?, scope?, attach?, target_view_id?}
POST   /previews/{id}/capture         {viewport?, width?, height?, clip?, path?}
POST   /previews/{id}/revision        {paths}
DELETE /previews/{id}
```

`POST /git/init` creates a repository for a Project whose folder has none, writes a starter
`.gitignore` when the folder has no such file, stages nothing and commits nothing, and returns
`{ok, root, branch, gitignore: "created"|"existing", swe_mux_ignore:
"not_requested"|"added"|"already_ignored", operation_id}` plus a `git_changed` event.
`ignore_swe_mux=true` explicitly permits appending `/.swe-mux/` to an existing root
`.gitignore`; false preserves existing content.
It re-resolves the folder's repository state inside the request: `404 project_not_found`,
`404 root_unavailable`, `409 already_initialized` for a folder Git already tracks, and
`400 git_error` carrying Git's own message. The reading that leads a client here is the
`404 not_git_repository` code from `GET /git/worktrees`. See `features/git.md`.

`GET /git/swe-mux-setup` combines the machine-wide prompt switch, the Project's recorded
decision, and live Git tracked/ignored status.
It returns `{show, reason, decision, can_ignore, tracked?}`.
An effective existing ignore answers `show=false`; tracked `.swe-mux` content answers
`show=true, can_ignore=false` because writing an ignore rule cannot untrack it.

`POST /git/swe-mux-setup` records `keep_visible`, atomically appends the root-anchored ignore
rule and records `ignore_all`, or disables the prompt globally for `never_ask`.
The ignore path rechecks repository identity, tracked paths, and effective ignore state inside
the mutation.
`409 swe_mux_tracked` means the repository began tracking content before the decision.
No path stages, commits, or runs `git rm --cached`.

The `/land` routes are the land queue (`features/land-queue.md`). **None of them lands
anything**: `POST /land` enqueues a request and the daemon's own sweep is the only thing that
moves a trunk, so a client that gets `201` has been told the request was accepted, not that the
branch is on the trunk. `GET /land` returns the queue plus its bounds (`hourly_budget`,
`hold_timeout_seconds`, `retry_verification`); `409 already_queued` names an active request for
that branch - one branch holds one request whatever kind it asked for - and `DELETE` refuses with
`409 not_cancellable` once a step is in flight.

A row that is `verifying` **under this daemon** additionally carries `verify_progress`; every other
row carries `null`. The payload is `{step_index, step_name, expected_step_count, expected_steps,
beyond_plan, completed_steps[], lines, started_at, elapsed_ms, step_started_at, step_elapsed_ms,
attempt, attempts, finished}`. Each field is observed rather than estimated, and the shape has no
percentage in it by design: `step_index` counts the `=== name ===` markers the gate itself printed
(`0` means it announced none, which is not "on its first step"), and `expected_step_count` is
`null` unless a byte-identical run has already **passed** and recorded its steps - it returns to
`null`, with `beyond_plan: true`, the moment a run overruns that plan, so "step 8 of 7" cannot be
rendered. The reading is in memory and dies with the process; a restart that returns a row to
`queued` reports none rather than a stale snapshot. See `features/land-queue.md`.

Every row carries `verify_gate`: `""` until the pipeline classified its change set, then `"full"`,
`"docs_only"`, or `"reused"`. It answers **which gate that land ran** - `"docs_only"` decided from
the incoming paths against a closed documentation allowlist, `"reused"` meaning a queue-executed
verdict already stood over this exact tree with these exact bytes - and it exists because neither
of those two ever enters `verifying` and both would otherwise be indistinguishable from a land
that passed the full gate. `""` is not collapsed into `"full"` at either end, and a client reads
any value it does not recognise as `""` rather than as a skip. `GET /land/{id}/events` carries the
same decision as a `classify` step recorded on **both** outcomes, with the reason, the matched
paths, and whatever disqualified them; on either skipping path the `verify` step is still present,
with outcome `skipped` or `reused` - and a `reused` row carries the key it reused (tree, digest,
and the request whose run produced the verdict), so the reuse is checkable rather than asserted.
See `features/land-queue.md`.

Every row also carries `absorbed_by_trunk`: the trunk already contains the tip that
request asked to land, or the branch's current tip, or the requested commit and the branch
are both gone - so a refusal or handback on it is answered whatever the queue's own
history says. It is **derived at the reading and never stored** - a terminal row keeps its
record - and it is how a branch landed by hand stops leaving a live-looking block behind.
Absent reads as `false`, which leaves the row standing.

`GET /land/{id}/events` carries the daemon's own message about how the request ended, as
`detail.body` on the terminal event: the same bounded template the origin session receives,
recorded so an operator's own Land - which has no origin session and therefore no delivery -
can still read and copy it. Absent on rows written before it was recorded.

Every row also carries `kind`: `"land"` or `"verify"`. `POST /land` accepts it and defaults it to
`"land"`, so a caller written before verify-only existed asks for what it always asked for; an
unrecognised value is `400`. A `"verify"` request runs every step except the fast-forward and
settles as `verified` - its own terminal state, because nothing moved. A client reads an
unrecognised `kind` as `"land"`: a verify-only run drawn as a land under-claims, while a land
drawn as a verify-only run would tell a reader a trunk did not move when it did.

`GET /land/verify-command` reports the command a land would run, its digest, whether those exact
bytes are approved, and both the approved and current text so the prompt can show a diff. It also
carries the editable half (`config_command`, `config_revision`, `config_status`, `config_path`),
which convention applies (`script_name`, `script_present`), and the `plan` a byte-identical passing
run recorded (`{steps, duration_ms, observed_at}`) or `null`.

`approved` is not the whole answer, and a client must not draw a standing from it alone. The same
payload (and `PUT`'s echo of it) carries `verify_grant` (`"draft" | "granted"`, this Project's
`land_verify_grant`), `runs_without_approval`, and `provenance`
(`{verdict, trusted, reason, authors}`) or `null`. A Project may let its own agents change the
gate, so unapproved bytes this machine wrote run while unapproved bytes another author wrote do
not: the question "will the next land run this" is `approved || runs_without_approval`.
`provenance` is `null` when it was not asked - it is read only for unapproved bytes, so an
approved gate costs no git - which is not the same as an unknown answer, and `verdict:
"unknown"` is the untrusted one. See `features/land-queue.md`.

`PUT /land/verify-command` sets `[worktree] verify_command` in the Project's `.swe-mux/config.toml`,
or clears it when `command` is empty, falling back to the `.worktree-verify` convention. It writes
exactly that one key under the config's own revision guard: `409 revision_conflict` on a stale
revision, `409 project_config_malformed` on a config it cannot parse, `400` on a command over 4096
characters, and it writes nothing when it refuses. **It never approves**, and cannot: approval is a
digest over the bytes, so a write invalidates it without this route touching approval at all -
which is what keeps an agent from approving the command its own land runs.

`POST /land/verify-command/approve` requires the digest the caller was shown: `409
digest_mismatch` means the bytes moved between the prompt and the click and returns the new
digest, and `409 not_configured` means the repository declares no gate.

It also **re-queues the lands the block ended**, and answers with `resumed`:
`[{id, branch, kind}]`, empty when it restarted nothing. A refusal is terminal, so the
resumed rows are new requests naming the refused ones in their opening event
(`resumed_from`); nothing reopens a terminal row. Only refusals over the approved digest,
on the given worktree, that no later request has already answered. `POST /grants` carries
the same list as `resumed_lands` when it raised `land_verify_grant`, filtered there to
refusals whose provenance the grant actually reaches. See `features/land-queue.md`.

`POST /previews` takes one of two bodies. The default registers a literal-loopback endpoint
owned by a session. The registration's `url` is always the bare origin, which is the proxy
base; the URL's path becomes `entry`, the page the pane opens at, whenever it is below the
root or `open_page` is true (a link the user followed). A root URL without `open_page` -
selecting a server in Processes - leaves an existing `entry` alone. `static_server` reports
whether the listener's command is a plain file server, which is what turns the pane's live
reload on by default. `kind: "static"` registers a document in a Project checkout instead:
`path` is checkout-relative and must be an `.html`, `.htm`, or `.xhtml` file that exists;
`worktree` is an exact worktree root (absent means the Project root); `scope` is `"file"`
(default, serve the document's own folder) or `"project"` (serve the whole checkout). It
carries no `session_id`, and the registration it returns has `kind: "static"`, `port: 0`, a
`file://` `url`, and `label`/`doc_root`/`entry`/`doc_root_relative`/`worktree`. `target_view_id`
is the workspace view the request came from, so the preview attaches as a tab in that pane.

`/preview/{id}/…` serves a static registration from disk: `GET`/`HEAD` only (`405` otherwise),
`403` for a path outside the served directory, `404` for a miss, `413` over
`PREVIEW_RESPONSE_BYTES`, and a `Content-Security-Policy: sandbox …` that keeps an externally
opened document in an opaque origin. It is not gated on a live session.

`POST /previews/{id}/capture` headlessly screenshots the live loopback server and saves a PNG
under the owning Project's `.swe-mux/preview-shots/` (data-dir fallback), returning
`{available, path, url, width, height, region}`. Optional `clip {x,y,width,height}` (page
pixels, from the top of the page) captures a region. Optional `path` is the page relative to
the preview route (default: the registration's `entry`), so the shot is of the page the pane
shows rather than of the server's root.

`POST /previews/{id}/revision` takes `{paths}` - a page path and the asset paths it loaded,
relative to the preview route, at most 24 - and returns `{revision, checked, unreachable}`:
one fingerprint over the server's current bytes for those paths (`ETag`, `Last-Modified` and
`Content-Length` from `HEAD`, or a body digest when the server answers `HEAD` with none).
A path with a scheme, a host, or a control character is dropped; a body with none left is a
400. It is loopback only (a static preview answers 400 and follows the Project watcher
instead) and needs the owning session live. The pane polls it for live reload and compares
only answers with `unreachable: 0`, so a restarting server is never read as an edit.
An absent optional backend returns `{available: false, state, reason, remedy}` at 200 —
a state, not a fault.
`state` is `extra_missing` (no Playwright package) or `browser_missing` (Playwright present,
no Chromium binary), because the two halves fail separately and need different commands;
`remedy` is the command for that half alone, or `null` where none on this machine helps
(the packaged desktop app bundles no Playwright).
A launch that fails with Playwright's own missing-executable error returns the same
`browser_missing` shape rather than a render error.
A render error returns `{available: true, error}` (502).
It never writes a PTY, and never installs or downloads either half.
See `features/processes-and-previews.md`.

Git review routes are derived, read-only tooling APIs except for the existing worktree create and remove mutations.
Every review read is Project-scoped and rejects unlisted parameters instead of accepting caller-supplied repositories or arbitrary refs.

`GET /git/worktrees` does not measure a repository on the read path: the daemon serves its last
reading for that (Project, comparison ref, worktree scope) immediately and revalidates behind it.
`fresh=1` opts back into waiting for a newly measured answer, and is what the explicit Refresh
button sends. A revalidation that lands on a different reading than the one already served emits
`git_overview_changed {project_id}` - the reading layer reporting that an answer it handed out is
superseded, with no session and no working tree, which is why it is not a `git_changed`. A first
computation and an unchanged revalidation emit nothing, so a quiet repository raises no events and
the refetch this provokes cannot sustain itself.

The session snapshot's `git` object, the `git_changed.git` event field, and a session's `git_changed.patch.git` carry the same shape, which describes the **checkout** a session is in and never the session:

```text
git {
  head,                             # full current commit OID, or null for no readable HEAD
  branch, dirty, ahead, behind,     # branch name, dirty file count, upstream divergence
  worktree,                         # leaf name when a linked worktree, else null
  root,                             # absolute working-tree root: the identity of the checkout
  added, removed,                   # tracked lines vs HEAD; null means unmeasured, not zero
  compare_ref,                      # base the branch-scoped counts are measured from
  compare_added, compare_removed, compare_files
}
```

On a same-checkout HEAD transition, `git_changed.previous_head` carries the prior full commit OID and the existing top-level `head` evidence field carries the new one.
The first read and a checkout switch set `previous_head` to `null`, so they establish a baseline without inventing provenance.

Sessions sharing a working tree report identical values by construction.
`compare_*` measure the working tree against its merge base with `compare_ref`, so they include
committed work that the HEAD-scoped `added`/`removed` have already lost; the ref is the same one
`GET /git/worktrees` reports. Any of these being `null` means the measurement could not be made,
which is deliberately distinct from a measured `0`.

`GET /git/worktrees?project_id=ID` returns repository identity, comparison metadata, and a bounded overview for every listed worktree.
Comparison inference tries the Project override, `origin/HEAD`, the single non-origin remote default, local `main`, then local `master`.
It performs no fetch and returns no comparison ref when none resolves.
The comparison object names the exact effective ref, source, candidates, and any unavailable reason.
Each non-bare worktree separates `conflicted`, `unstaged`, `staged`, and merge-base `branch_delta` summaries, with comparison ahead and behind counts omitted when unavailable.
Every listed worktree - including bare, locked, and prunable ones - also carries `head_committed_at`, the committer date of its HEAD in Unix seconds, read from the shared object database in one batched call rather than from the checkout directory.
It is `null` when there is no commit to date (an unborn branch) or the read failed, which is deliberately distinct from an old timestamp.
This is the field an activity ordering must sort on: a worktree directory's `st_mtime` is frozen by Windows while a live session holds a file open there, so directory timestamps report the busiest checkout as the most dormant one.
Each summary reports totals, additions, deletions, binary and submodule counts, the first 200 files, and a truncation flag.
Content-derived counts for untracked files inspect only those first 200 rows and stop after 16 MiB across the summary.
Concurrent requests with the same Project root, comparison ref, and worktree scope await one shared overview task rather than launching duplicate Git subprocess sets.

`detail=summary` returns the same payload with every `files` list emptied and marked `files_omitted: true`; the counts are unchanged.
The response states which reading it is as `detail`, because a row rendering "0 files" is otherwise indistinguishable from one whose list was withheld.
`worktree=ABSOLUTE_PATH` restricts the overview to that one checkout at full detail, for a Map row that has just been expanded; a path absent from `git worktree list` is `404 worktree_not_found` rather than measured, and `main` is still decided by position in the full listing.
The response carries a weak `ETag` over the exact bytes served, plus `Cache-Control: no-cache` (revalidate before every use, not "do not store"), and answers `304` to a matching `If-None-Match` by weak comparison.
The two `detail` readings never share a tag.

`GET /git/graph?project_id=ID&limit=N` returns `{lines, limit, has_more, filtered}` for all local refs.
`limit` is 1 to 200 with a default of 80.
Lines are either `{kind:"connector", graph}` or typed commit rows carrying `graph`, `oid`, `parents`, `refs`, `author`, `committed_at`, and `subject`.
Git supplies the graph prefixes and the browser renders them without reconstructing topology.
`grep=TEXT` and `author=TEXT` (each at most 500 characters, applied together as Git applies them) turn the read into a `git log` search across all refs, case-insensitive, and literal unless `regex=1`.
Filtering sets `filtered: true` and **drops `--graph`**: Git draws lanes only for a contiguous walk, so lanes over a filtered subset would connect commits that are not connected.
Every filtered commit row therefore carries a bare `"* "` node and there are no connector rows.

`GET /git/provenance?project_id=ID[&session_id=ID][&agent_run_id=ID][&commit=FULL_OID][&limit=N][&subject=TEXT]` returns `{items, commits, ref_moves}` from the durable session-to-commit evidence ledger.
`project_id` is required and must name a registered Project, `limit` is 1 to 500 with a default of 200, and repeated `commit` parameters select multiple full 40-to-64-character object IDs.
`subject` (at most 200 characters) matches recorded commit subjects with a `LIKE` inside this Project's indexed rows, escaping `%` and `_` so a subject containing them is matched literally; it narrows `ref_moves` to the same commits, and an empty or whitespace value is not a filter at all.
Every item carries its durable id, session id and captured label, nullable agent run id, Project, exact worktree root, full commit OID, parent OIDs, copied subject and commit time, previous HEAD, relationship, confidence, ambiguity flag, role, match method, contributed paths, source, nullable source event sequence and tool-call id, and first/latest observation times.
Each item is additionally decorated on read with `display_name`, the session's current name under the rule every surface uses, resolved from the live session when the fleet holds it and from its History row otherwise, and with `history_id`, the conversation a reader can open.
The stored `session_name` is left untouched: it is evidence of what the session was called at capture time, while `display_name` is what it is called now.
`history_id` is absent when neither a live session nor a History row exists, so a caller can tell "no conversation to open" from one it could open.
Rows are newest-first by their first observation time.
`commits` rolls the same rows up per commit into `{commit_oid, subject, committed_at, worktree_root, committer, integrator, branch_authors[], contributors[], attribution}`, so a reader gets who made a commit and whose work is in it without a second request.
`committer` and `integrator` are mutually exclusive and at most one is present: a commit either continues a line of development or unifies two, and a merge commit's creator merged it rather than wrote it.
`branch_authors` is empty except on a merge commit, where it names the sessions the ledger already credits for the commits the merge's own side had - so a landing reads as one session merging and another having written the branch, instead of crediting the merger with both.
`attribution` is `exact` when a committer or integrator was isolated, `correlated` when only contributions, branch authorship, or occupancy are known, and `ambiguous` for a commit whose work mux never observed.
`items` stays one row per session per commit because that is what each piece of evidence is about; the set is assembled for the reader rather than denormalized into every row.
Retracted rows are absent from `items` and from the rollup: a withdrawn row is evidence the ledger no longer stands behind, and a reader asking who made a commit must not be handed one.
`ref_moves` carries `{id, project_id, worktree_root, commit_oid, previous_head, kind, commit_count, authored_count, subject, committed_at, observed_at}` for the checkout reference movements in scope, newest first.
It is deliberately **not** filtered by `session_id` or `agent_run_id`.
"What did this session do" and "what happened to this checkout" are different questions, and answering the first with the second is what used to put a merge nobody in the checkout had made onto every session's ledger.
The route rejects unknown parameters and never accepts a repository path from the caller.

`GET /git/commits/{full_oid}/changes?project_id=ID[&parent=FULL_OID]` validates the commit and selected direct parent, then returns the complete parent list, the commit `message`, and a bounded file summary.
`message` is the whole message, subject and body, capped at 16,384 characters; it is independent of the selected parent.
Root commits use Git's initial-commit comparison, and merge commits default to their first parent while allowing another direct parent.

`GET /git/diff` requires `project_id`, `scope`, and `path` plus the locator fields for `unstaged`, `staged`, `conflicted`, `branch`, or `commit` scope.
Local scopes require an exact listed `worktree`; commit scope requires a full commit OID and optional validated parent.
Responses contain one bounded patch snapshot with identities, effective comparison fields, HEAD for local scopes, SHA-256, truncation metadata, and explicit binary or too-large state.
`expected_head` and `patch_hash` implement stale checks without returning a newly changed body.
Patch output is capped at 1 MiB and 10,000 lines and subprocess timeouts are four seconds.

Git review failures use typed JSON `{error, code}` with status 400, 404, 409, 413, or 504 as appropriate.
Success and error logs contain metadata only and never patch bodies or file contents.

`POST /git/worktrees` takes `{cwd, path, branch?, start_point?, spawn?}`.
A repository whose HEAD is unborn (freshly initialized, no commits) is refused before any Git mutation with `400 {code: repository_has_no_commits}` and a message naming the fix, unless an explicit `start_point` is given - Git resolves that ref without HEAD.
With `spawn` present as an ordinary spawn body with required `project_id`, it creates the worktree and then starts a session whose cwd is forced to the new tree.
Before spawn it runs `[worktree].setup_command` from the Project config, or an executable `.worktree-setup` convention when no override exists.
`POST /git/worktrees/session` takes `{path, spawn}` and applies the same setup and forced-cwd spawn contract to an existing exact Git-listed Project worktree.
The split endpoint lets an interactive client dismiss creation UI after the durable `POST /git/worktrees` result while setup continues.
The reply always carries `spawn: {status}` where status is `not_requested | spawned | error`, plus `session_id` and the complete `session` snapshot on success or `error` on failure.
Requested spawns also carry `spawn.setup` with `status: not_configured | succeeded | failed | timed_out | error`, source, command, exit code, duration, truncation state, and an error summary without captured command output.
Captured setup output is instead seeded into the spawned session's bounded scrollback before harness output.
Setup failure does not change `spawn.status`: session creation is still attempted and the setup result marks the tree unbootstrapped.
The worktree is the durable artifact, so a failed spawn is reported rather than raised and never unwinds it.
If the target parent is missing, the daemon creates it only when it is below the configured `worktree_root`; otherwise the existing-parent requirement remains.
The public configuration returns `worktree_root` as an absolute path, resolving an empty stored value to `<data_dir>/worktrees`.
`DELETE /git/worktrees` takes `{cwd, path, force?}` and validates `path` against the exact current porcelain list.
Create and remove responses carry an `operation_id` that correlates daemon mutation logs.
A removal that could rename the checkout out of the way first returns `cleanup: {status:"purging", path}` naming the buried directory under `<git-common-dir>/swe-mux-graveyard`, and the daemon's one graveyard purger deletes it, folding a burst of removals into at most two passes per repository; a removal Git performed in place returns `cleanup: {status:"removed", path:null}`.
Both are success and neither is a client's concern beyond the log correlation: the response is returned before the bytes are gone in the first case and after Git deleted them in the second, so nothing may treat it as the moment the checkout stopped existing on disk.
Renaming is declined for a locked worktree, a worktree containing submodules, and an unclean worktree without `force`, and falls back to in-place removal when the filesystem refuses the move.
Worktree mutations are daemon-owned, survive requesting-client cancellation, and have a 30-minute deadline distinct from four-second Git reads.
An exact prunable path with an existing directory and missing `.git` link is repaired and revalidated before removal; success and post-repair failures report `repaired`.
Revalidation checks the exact registration, `.git` link, and reported top-level even when `git worktree repair` returns nonzero, because Git may already have restored the requested path before reporting a different repair error.
After a nonzero remove, the daemon re-lists before declaring failure.
An absent exact registration is success; a surviving directory is atomically renamed below the same parent as `.swe-mux-orphans/<name>-<operation_id>` and returned as `cleanup: {status:"quarantined", path}`.
Failure to quarantine returns `409 worktree_cleanup_failed` with `removed:true` and the original remaining path.
Non-repairable prune states return `409 prunable_worktree`; repair failure returns `409 worktree_repair_failed`; mutation timeout returns `504 git_timeout`.
No removal path invokes repository-wide `git worktree prune`.

Process snapshots expose bounded observational states `active | exited | escaped |
suspected_orphan | stale | inaccessible`. Actions revalidate PID, creation-time identity,
and ownership immediately before signaling; no state triggers automatic termination.
Each process carries stable `attribution_version`, `attribution_source`, `last_attributed_at`, nullable `last_job_confirmed_at`, and derived `server_eligible`.
A loopback listener also carries `test_runner` (the runner that started it, such as `"playwright"`; `""` for none; `null` while its lineage is unread) and derived `test_runner_pending`, which holds it back from preview probing until the lineage is read (`features/processes-and-previews.md`, "Test fixtures stay route-only").
Fleet and session responses carry a bounded command-free `ownership_diagnostics` list for rejected causal edges, infrastructure claims, ownership conflicts, and legacy repair.
`GET /processes` returns running processes only; `include_ended=1` adds records that ended
during the current daemon run. Ended records never contribute to resource totals.
`summary=1` returns the fleet projection used by the always-mounted browser watch.
It retains session and Project ids, process ids, command labels, exit state, CPU, RSS, listeners,
server eligibility, aggregate totals, system CPU, and daemon totals while omitting process
identity evidence, ownership diagnostics, parent/connection detail, and daemon members.
It cannot be combined with `session`, `include_ended`, or `unique_memory`.
Fleet responses also carry nullable `system_cpu_pct`, normalized to 0–100% whole-machine
utilization from consecutive cumulative OS CPU-counter samples.
It is null until two samples establish an interval.
Per-process and owned-bucket `cpu_pct` values remain additive per logical processor and can
exceed 100%; resource summaries present those attributable values as equivalent core load.
`memory_bytes` is RSS (the working set), which counts shared pages once per mapping process
and therefore overstates a summed tree. `unique_memory=1` additionally samples unique set size
into `memory_unique_bytes` per process, per daemon member, and in totals; it is opt-in because
it walks every working set at roughly 200x the cost of the RSS read, so only user-opened views
request it. Totals report it only when every contributor supplied one.

Preview URLs are HTTP(S), literal loopback, and credential/query/fragment-free.
Registration deduplicates by canonical Project endpoint and records the session that owns the live listener, even when another terminal printed the clicked URL.
Automatic Project listener discovery creates `listed=false` route identities for cross-service rewriting.
A bounded, cached HTTP probe promotes browser-facing HTML endpoints to `listed=true`; explicit registration promotes any accepted endpoint.
`GET /previews` returns listed items only, plus session-scoped raw listener candidates when requested with `?session=`.
Every loopback item in that list, and the `preview` a loopback `POST /previews` returns, carries a live `port_conflict`: `null` when one process listens on its port, otherwise `{host, port, listeners: [{pid, executable, command, started_at, session_id, project_id, evidence_state, owner}], answering_pid, answering_is_owner}`.
`owner` marks a listener belonging to the preview's session, and `answering_pid` is the listener that accepted the daemon's probe connection (`null`, with `answering_is_owner: null`, when the OS could not say).
It is a reading of the machine, never stored with the registration (`features/processes-and-previews.md` § Shared ports).
Every loopback item also carries `pages: [{page, at, source, session_id}]`, newest first: pages named for its server by an agent's reply (`source: "announced"`) or a link the user opened (`source: "opened"`), each relative to the item's route with its query and fragment; a static item carries `[]`.
A change to them emits `preview_pages_changed {preview_id}`, which re-reads the fleet (`features/processes-and-previews.md` § Pages named for a server).
A loopback `POST /previews` URL may carry a query and fragment; they become part of `entry`, never of `url`.
A process snapshot's listener carries `shared_with: [pid]` when other processes listen on the same address.
`attach=true` opens or activates the stable Preview leaf beside the owner, and closing the leaf leaves the listed registration intact.
Sandboxed Preview fetch/XHR/WebSocket traffic to another registered Project service is rewritten through that service's `/preview/{id}/…` route.
A loopback destination on one of swe-mux's own ports (the daemon's, the PTY supervisor's, the desktop shell's WebView2 debugging port) is refused with `409 {"error", "code": "preview_destination_reserved"}`, unless its path is `/preview/{id}/…` naming an existing registration, which is returned instead.
The browser answers that code by opening the clicked link in a new window.

The desktop shell reloads a crashed or hung page at `/app/?mux_recovered=<reason>`; the frontend strips the parameter before rendering and holds every Preview leaf until the operator loads it (`features/desktop-shell.md` § Renderer isolation and recovery).
`<reason>` is reduced to `[a-z_]` and an empty result reads as `manual`.

## Provider accounts and usage

The Usage & activity run browser reads `GET /api/telemetry/v2/runs` with the standard window, cohort, Project, harness, model, and cursor parameters.
Run model filtering uses the same initial/final/mixed classification as the workload summary.
Run pages include `last_observed_at` and `last_event_type` from the latest linked canonical evidence.
The run page and run audit enrich exact History matches with `name`, `auto_named`, `generated_title`, and `history_id`.
A session-ID fallback is never used for that enrichment because it can name a different conversation after rollover.


```text
GET    /provider-accounts
GET    /provider-accounts/audit[?limit=]
POST   /provider-accounts/refresh
POST   /provider-accounts/verify
POST   /provider-accounts/{provider}/capture
POST   /provider-accounts/{provider}/login {label?, replace_id?}
POST   /provider-accounts/{provider}/login/dismiss
PATCH  /provider-accounts/{provider}/{account_id} {alias?: string | null, inactive?: boolean}   (alias: legacy {label}; ""/null clears; 409 on a name another account of the provider shows. inactive: independent of alias, and a body carrying only it leaves the name alone; 409 for the live login)
POST   /provider-accounts/{provider}/{account_id}/select
POST   /provider-accounts/{provider}/{account_id}/adopt
POST   /provider-accounts/{provider}/{account_id}/purge-telemetry {since?: epoch}   (a saved account, or a removed one whose quota history is still on file)
DELETE /provider-accounts/{provider}/{account_id}[?purge_telemetry=1]   (keeps the slot's quota history unless asked, or unless the slot is a non-primary duplicate)
GET|POST /usage
DELETE /usage/cache
GET    /telemetry/operational[?provider=&account=&limit=]
GET    /telemetry/v2/tools/summary[?from=&to=&origin=&project=&backend=&model=&layer=&family=&status=&evidence=]
GET    /telemetry/v2/tools[?from=&to=&cursor=&limit=&project=&backend=&model=&origin=&layer=&family=&status=&evidence=&raw_name=&run_id=&turn_id=]
GET    /telemetry/v2/tools/{tool_call_id}
GET    /telemetry/v2/runs/{run_id}
GET    /telemetry/v2/turns/{turn_id}
GET    /telemetry/v2/workload[?from=&to=&origin=&project=&backend=&model=]
GET    /telemetry/v2/skills/summary[?from=&to=&origin=&project=&backend=&model=]
GET    /telemetry/v2/verifications/summary[?from=&to=&origin=&project=&backend=&model=]
GET    /telemetry/v2/metrics/summary[?from=&to=&origin=&project=&backend=&model=]
GET    /telemetry/v2/quality[?from=&to=&origin=&project=&backend=&model=]
GET    /telemetry/v2/inefficiencies[?from=&to=&origin=&project=&backend=&model=&layer=&family=&status=&evidence=&reviewed=0|1]
POST   /telemetry/v2/inefficiencies/review {finding_key, kind, verdict: useful|noise|already_known, note?}
GET    /telemetry/v2/compare[?split=model|backend|project_id&from=&to=&origin=&project=&backend=&model=]
GET    /telemetry/v2/compactions[?from=&to=&origin=&project=&backend=&model=]
GET    /telemetry/v2/parsers
GET    /telemetry/v2/shadow[?from=&to=]
POST   /telemetry/v2/reconcile
GET    /telemetry/v2/export/{kind}[?from=&to=&origin=&project=&backend=&model=&format=jsonl|csv]
GET    /telemetry/v2/{kind}[?from=&to=&cursor=&limit=&origin=&project=&backend=&model=&<kind filters>]
POST   /telemetry/otlp/{session_id}/v1/logs
POST   /telemetry/otlp/{session_id}/v1/metrics
GET    /telemetry/quota-series[?provider=&account=&since=&until=&resolution=raw|daily&limit=]
GET    /usage/report[?model=&since=&until=&group_by=&backend=&project=&include_external=&limit=]
POST   /telemetry/quota-resets/review {ids: [reset_id], resolution: seen|manual_usage|discarded}
```

`GET /usage/report` answers how much agents were used, measured from transcripts (`design/features/agent-usage.md`).
`since` and `until` take an ISO date or time, epoch seconds, or an age such as `7d`; `group_by` is `model` (default), `backend`, `project`, `day` or `session`; `limit` bounds the breakdown (default 25, at most 200) and never the totals.
`model` matches by word, `project` is a Project id, and `include_external=true` adds conversations that ran outside swe-mux.
The answer holds `totals`, `groups`, `groups_omitted`, `models`, `coverage`, `not_included` and `notes`; an argument it cannot read answers 400.

`GET /usage` returns one ccusage `collector` state and cache version 3 with a dynamic `sources` map.
Each source carries `source_id`, `source_label`, `collector_id`, daily, monthly, session, and model aggregates, totals, and provenance.
The cache's `collection` block records provenance: `history` (`ccusage_version`, `timezone`, `rebuilt_at` of the last full read; all `null` for a cache from before provenance existed) and `last_refresh`.
`collector` adds `phase` (`running`, `deferred`, or `null`), `deferred_reason`, `run` (the refresh in flight: `kind`, `since`, `reason`, `trigger`, `started_at`, and the live `read_bytes`/`cpu_seconds`), `last_run` (`kind`, `since`, `trigger`, `at`, `duration_ms`, `ccusage_version`, `timezone`, `launcher`, `resources`, `error`), `ccusage_version`, and `advisories` (sentences for the operator).
`resources` is the contained run's accounting: `mechanism`, `cpu_percent_cap`, `degraded`, `cpu_seconds`, `read_bytes`, `peak_memory_bytes`, `processes`, `wall_seconds`.
`POST /usage/refresh {mode?: "auto" | "incremental" | "rebuild"}` starts one refresh in the background and answers **202** at once with the snapshot plus `started` (`false` when a refresh was already running, which is not queued behind).
The caller reads `GET /usage` until `refreshing` is false.
`auto` reads the days since the last refresh when there is cached history and the whole history when there is none; `rebuild` always reads the whole history; a configured command that sets its own window runs as configured.
An unknown mode, a non-object body, or a disabled collector answers 400.
A refresh runs the configured unified `ccusage daily --json --by-agent` collector, merges or replaces atomically after complete validation, and never leaves a partially written cache.
The historical source list is not derived from the harness registry and may include tools swe-mux does not launch.
`DELETE /usage/cache` clears only historical ccusage data, and answers 400 while a refresh is running.
Quota provider and account telemetry is independent and remains under `/telemetry/*`.
Canonical telemetry v2 defaults to the last seven days and `origin=mux_owned`.
`origin=all` includes imported provider history.
Summary and workload responses aggregate the complete requested range without a row cap.
The tool-detail route returns at most 500 rows per page with an opaque continuation cursor and
an exact `matching_calls` denominator.
The tool-call audit route returns the canonical lifecycle row plus every content-free evidence
observation, contribution, precedence rank, and conflict marker.
The quality route reports lifecycle and field-completeness denominators by backend and by
harness version, every provider event name seen per harness version with whether the reducer
understood it, each harness's measured capability set, and the native reconciliation status.
The inefficiency route returns deterministic review candidates with their evidence, coverage,
confidence, suggested investigation, a stable `finding_key`, and any recorded review;
`reviewed=0` hides findings an operator has already judged.
The review route records that judgement (`useful`, `noise`, or `already_known`) and is the only
feedback channel; no finding produces a configuration change, and the gate a future proposal
must pass (`telemetry_queries.propose_adaptive_change`) requires a `useful` verdict, a
comparison window, and a rollback rule.
The compare route splits one dimension into cohorts and reports `comparable: false` with the
reason when the cohorts differ on a dimension the split does not name.
The run and turn audit routes return the entity row, its children, per-status and per-quality
call counts, provider metric totals, the reconciliation record, and lifecycle evidence.
The generic `v2/{kind}` page serves every export kind (`tool_calls`, `runs`, `turns`,
`model_requests`, `skills`, `verifications`, `compactions`, `provider_metrics`, `evidence`)
newest first with an exact `matching` count and an opaque cursor, so a drill-down from an
aggregate to its calls, runs, turns, and evidence never reads a page to compute a total.
The shadow route compares the legacy `tool_events` table with the canonical calls per run and
tool over the window, classifies every disagreement, and carries the
`canonical_telemetry_legacy_dashboard_enabled` flag the Fleet activity view uses to draw the
legacy tab.
The reconcile route runs one direct native-store reconciliation pass and returns its summary.
The metrics ingress accepts a provider's OTLP/JSON metrics batch under the same session secret
as the logs ingress; only allow-listed metric names and attribute keys are kept.
It performs no adaptive configuration change and makes no causal claim.
`project`, `backend`, and `model` are exact-match filters on every aggregate; `layer`,
`family`, and `status` additionally apply to the tool summary and the inefficiency route.
The parsers route returns the parser-signature table, the ledger schema version and
per-file signatures with any drift, and collection health.
The export route streams every matching row of `tool_calls`, `runs`, `turns`,
`model_requests`, `skills`, `verifications`, `compactions`, or `evidence` as JSONL (default)
or CSV, with evidence identifiers and source locators, as an attachment.
Invalid cursors, non-increasing time windows, and an unknown format return 400; an unknown
export kind returns 404.
The OTLP/JSON ingress is loopback-only, requires the session's hook secret in
`X-Mux-Hook-Secret`, and accepts at most 4 MiB per batch.
It reduces provider output to size and SHA-256 metadata before enqueueing and never writes the
submitted OTLP body to the generic event log.

Auth file contents never appear in API responses. `GET /provider-accounts` reports each live
system auth state as `saved | external | signed_out | unreadable`; saved selection is derived
from the system auth file rather than restored from registry memory. Explicit selection changes
only the provider's system auth file; polling covers the selected account and every other saved account that is not set inactive.
Quota fields are derived from the newest durable sample.
Once attribution covers a window, `quota.session.sources`, `quota.weekly.sources` and
`quota.fable.sources` split that reading by where it came from: `{since, reset_seen, swe_mux,
outside, elsewhere, uncertain, untracked}` in percentage points that sum to `used_percent`
(`features/operational-telemetry.md` § Quota usage attribution).
The Fable limit is split by the Fable requests alone, since only they spend it.

Every provider-accounts route answers with the same whole payload the browser replaces its
state with, durable quota readings and unreviewed reset alert included; a mutation that
answered with the bare manager snapshot dropped both until the next poll. `login[provider]`
reports a sign-in the daemon is running (`running`), the account a finished one saved
(`succeeded`), or why it did not finish (`failed`), so the outcome does not belong to the
request that started it. `POST .../{provider}/login` returns as soon as the provider CLI is
running and is a 409 while another sign-in for that provider is live;
`POST .../{provider}/login/dismiss` cancels a running one, reaping the CLI, or clears a
finished one.

Account identity carries its provenance. `identity_source` is `token` when the owner was
resolved by asking the provider with that credential, and `cli`/`file` for weaker readings that
describe machine state rather than the token. Only a `token` identity or an exact digest match
lets reconciliation move credentials into a saved account; a weaker match is reported as
`current.match_hint` and applied only through `…/adopt`. `POST /provider-accounts/verify`
re-derives the owner of every saved account in use. Saved accounts resolving to one provider
account carry `conflict`, and every non-primary duplicate stops being polled and reports quota
status `conflict`. Every saved account carries `inactive` and `inactive_at`: an inactive account
keeps its snapshot and its durable readings, is skipped by the quota poll and by `verify`, and is
never the live login, because reconciliation restores one that becomes it. `removed_accounts`
lists the non-secret names of removed accounts whose quota history is still on file
(`provider-accounts.md` § Removal). `reported_providers` names the report-only providers (agy):
each one's live login is listed in `accounts` with `report_only: true` and its `plan`, its
`current` state is `reported`, `signed_out` or `unreadable` with a `detail`, its earlier logins
are in `removed_accounts`, its quota carries `primary_group` and `extra_windows`, and every
account verb refuses it with a 400 (`report-only-providers.md`). Selection is never refused and never confirmed, including while live sessions of
that provider are running. Whether those processes follow the switch is the CLI's behaviour and
the payload declares it per provider as `switch_reaches_live` (Claude Code re-reads the shared
credential file when its mtime changes; Codex keeps the token it read at startup until
restarted), and a selection guard defends the switch against a token rotation that was already
in flight from the outgoing login. `GET
/provider-accounts/audit` returns the append-only record of credential-affecting decisions
(action, matched-by, truncated digests) and never credential contents. Quota samples carry
`provider_account_uuid`, the verified account a sample describes independent of the slot it was
filed under; `…/purge-telemetry` discards a slot's durable rows, bounded by `since` when only
the period after a credential handover is bad (daily rollups have no instant to cut on and are
left intact by a bounded purge). The operational endpoint caps
`limit` to 1–1,000 per collection and returns quota samples/rollups/reset evidence,
`usage_intervals` (quota intervals in which any of `session`, `weekly` or `fable` rose, newest
first, with their swe-mux usage and each window's source split), tool/skill aggregates, parser coverage, and explicit compactions.
Its interpretation is always `observational_correlation_only`.
Reset review is durable and audit-preserving: both resolutions remove the row from the active
alert summary without deleting evidence; `manual_usage`, a limit somebody reset by hand, is valid for any provider's rows.
`/telemetry/quota-series` returns server-filtered account timelines with `interpretation: quota_utilization_not_token_usage`.
Each series carries `usage`, its stored intervals that rose, or their per-UTC-day sums at daily resolution (`features/operational-telemetry.md` § API surface).
Daily responses merge retained rollups with unpruned samples and keep different verified provider identities in a reused local account slot separate.

## Agent MCP surface

`POST /mcp` is the streamable-HTTP MCP endpoint for spawned agent sessions (JSON-RPC 2.0, protocol 2025-06-18; loopback-only; 256 KiB body cap; 120 calls/min per session).
Authentication is `Authorization: Bearer <MUX_MCP_TOKEN>`; the token is per-session, minted at spawn, injected into the session environment beside `MUX_MCP_URL`, and survives daemon restarts via supervisor meta.
The read tools are `list_sessions`, `get_session`, `read_transcript`, `search_history`, `memory_sources`, `read_memory`, `project_notes`, `read_project_note`, `project_actions`, `message_status`, `spawn_requests`, `list_models`, `provenance`, `verified_status`, `prior_resolutions`, `dead_ends`, `doc_debt`, `scan_timeline`, `scan_search`, `blast_radius`, `find_definition`, `find_callers`, `find_references`, `code_context`, `test_gap`, `watch_sessions`, `await_session`, `read_inbox`, `list_schedules`, `usage_report`, and `worktree_context`.
The write tools are `notify`, `report_result`, `agent_channel`, `request_schedule`, `update_schedule`, `cancel_schedule`, `run_schedule`, `revoke_message`, `request_spawn`, `request_resume`, `run_action`, `interrupt`, `end_session`, `set_session_group`, `use_worktree`, `request_land`, and `request_verify`.
`set_session_group(group, session_id?)` files the caller, or a session the caller started, under a named sidebar group and answers `{session_id, group, groups}`; `group` on `request_spawn` files the new session the same way (`features/session-groups.md`).
`worktree_context` reports the checkout the targetless land tools would resolve.
`use_worktree(worktree_root?)` selects an exact linked worktree for the current agent run, or clears the selection when the argument is omitted; live linked-worktree cwd remains authoritative, so native Claude worktrees need no selection while trunk-hosted Codex sessions can bind one without moving their process cwd.
Every selection and later use revalidates Git registration, branch identity, trunk and detached exclusions, current run, and exclusive live-session occupancy (`features/mux-mcp.md`, `features/land-queue.md`).
`request_spawn` takes an optional `model` in the target harness's own spelling; `list_models` answers what that harness has on this machine by running its own listing command, and reports having no such command apart from having no models (`features/backends.md`).
A session that was launched on a model carries `model_requested` and `model_status` (`agreed` | `divergent` | `pending` | `unverifiable`) on `get_session` and `list_sessions`; both keys are absent for a session that named none, so a caller that never asked is never handed a verdict.
`notify(dry_run=true)` runs every bound and returns the same verdict - including `target_delivery` and `would_arm` - having staged nothing and spent no budget, so an unreachable peer is chosen rather than discovered after the item is armed.
`notify`'s `delivery` is optional: omitted, it is the install's `agent_message_default_delivery` (`now` by default), and a defaulted `now` that a mid-turn gate refuses is staged `when_idle` with `delivery_fallback: {from, code, cause}` in the result, while an explicit `now` is refused.
Every `notify` result, dry run included, carries `delivery` (the mode the item holds) and `delivery_source` (`requested` | `default`) (`features/agent-messaging.md`).
`revoke_message` cancels one still-undelivered message as `revoked`, refusing with `unknown_message` when the caller is not its attributed sender and `not_revocable` once it has left the queue.
Where supported, `project` selects the caller's own Project by default, a Project name or id for one, or `fleet` for every Project.
`request_spawn` accepts a name but refuses `fleet`, because one request starts one session in one Project.
With `branch_from`, and for `request_resume`'s `target`, `project` only widens where a session *name* is looked up and may be `fleet`: a conversation opens in its own Project, and naming another is refused as `project_mismatch`.

`request_spawn(branch_from, from_message_id?, mode?)` starts the session as a branch.
`branch_from` is `self`, a session id or name, or a history run id; `from_message_id` is a `message_id` from `read_transcript`, and without it the conversation is branched as it stands.
Beside the ordinary spawn result it answers `continues: {kind, run_id}` and `branch_point: {from_message_id, mode, text}`.
`backend` naming another CLI (`invalid_backend`), any `model` (`invalid_model`), and a cut without `branch_from` (`invalid_branch`) are refused, and so is everything in the Branch route's refusal table, under the same codes.

`request_resume(target, prompt)` reopens a past conversation now and answers the spawn result with `continues`.
`message: {message_id, state}` is present only when the prompt had to be queued instead of starting the session on it, which is while automatic sends are switched off, paused, or in quiet hours.
A conversation that is already open starts nothing and answers `already_open` with the `notify` result.
The caller's own conversation is refused as `already_open`; the resume refusals of `POST /history/{id}/resume` are passed through by code.
Two conversations that share the name given are refused as `ambiguous_target`.
Under a `draft` `spawn_grant` both write the same Fleet Queue row a drafted spawn does, with `action` (`branch` or `resume`), `source_run_id` and `source_name`.
An unknown Project name is refused with the names that exist; a name matching two sessions is refused with their session ids rather than resolved.
Every result carries `project_scope`, and a default `list_sessions` also reports `live_sessions_in_other_projects` with a note naming the argument that would include them.
Session results expose the stable id, backend-generated `name`, and UI-equivalent `display_name`; an exact unique display name is accepted wherever a tool targets a session.
`list_sessions` filters by query and pages a combined live/ended result capped at 25 compact rows and 32 KiB per call.
`search_history` performs server-side message ranking over the Project history index and returns compact hits by default.
It supports literal hybrid/all-term/any-term/phrase/substring matching plus role, raw/generated title, backend, persisted state, exact run, session-start, and matching-message time filters.
Its lower date boundaries are inclusive, upper date boundaries are exclusive, default limit is eight hits, default hit-payload budget is 16 KiB, and cursors are bound to the normalized query.
Its response includes `search_index_ready`; `false` means a post-upgrade repair is using bounded literal filtering until both rebuildable FTS indexes reach their durable watermark.
`read_transcript(hit_id=...)` reads a bounded indexed neighborhood around one search hit, defaulting to one message before and two after.
The opaque hit is bound to the Project of the row that produced it, plus run, message ordinal, and transcript-index watermark; a changed transcript reports a stale hit instead of returning shifted text.
Reading a hit from another Project requires the same `project` argument the search used, so a hit id never widens the call that consumes it.
Without a hit, `read_transcript` pages from either end through an opaque cursor bound to one `agent_run_id`, labels every message with run id/sequence, and includes system/meta records only by explicit opt-in.
Ordinary reads default to 12 messages and 32 KiB of message text while preserving explicit expansion to 200 messages and 512 KiB.
An omitted session id or `self` addresses the caller; an explicit `agent_run_id` can select the current run or one of only that caller's superseded runs.
`get_session` includes the run's pinned title and opening request, exposes the caller's own superseded run ids, and also defaults to `self`.
Reads and writes default to the caller's own Project and reach another only through an explicit `project` argument; there is no mode, no config flag, and no implicit widening.
Claude's generated settings allow every declared read tool without a prompt, while every write tool remains permission-gated.
A session spawned before a read tool is added does not carry it in its allowlist, so a newly added read tool reaches only sessions spawned afterwards.
Tool annotations declare the same read/write split.
Successful MCP calls record content-free per-tool call, serialized-response-byte, and truncation counters in background diagnostics.
`notify` only stages a queue message with a visible sender/message/correlation envelope and `request_spawn` only creates an inert Fleet Queue approval row.
The four cross-session memory reads are deterministic queries over Tier 0 facts, git-provenance edges, the experience corpus, and the scan timeline; each is per-Project opt-in through the enablement DAG and returns `unsupported` (503) when the substrate is absent or `disabled` (409) when no Project in scope opted its automation in, never a fake empty.
The Phase 7.11 `scan_timeline` and `scan_search` reads expose the scan timeline to agents.
`scan_timeline` is session-scoped and gates on the **target session's** Project opting into `scan_reads`; `scan_search` gates on `semantic_history_search`, the opt-in that already gates the identical query on the human surface.
`scan_search` reads the newest records per Project and names what it did not cover: `projects` (with `projects_truncated` when the Project scope itself was cut) and `records_truncated` plus a note listing the Projects whose history is longer than one search reads.
`detail:"digest"` is the bounded `catch_me_up` rollup, `detail:"records"` is the compact projection paged newest-first and cursored by an exclusive `since_t1`, and `detail:"full"` expands at most five explicitly named record ids.
The projection omits `evidence_refs`, `tier0_fact_ids`, `prompt_hash`, `prompt_version` and `observer_model` and collapses `target` to a count plus a few paths, while keeping `repaired_fields`, `messages_seen` and `window_truncated`, which are what let a reader calibrate a label; a record that withheld `approach_status` omits the key rather than rendering `unknown`.
Every result carries the enablement/liveness block (`scanning`, `last_scan_at`, `skip_reason`, `run_decided`), so a budget-stopped scanner is never readable as a quiet session, and an ended session is readable rather than refused.
Neither `POST .../scan-timeline/scan` nor the backfill route is reachable through MCP: a read costs nothing, a scan spends the human's gated budget.
The Phase 7.10 `doc_debt` read follows the same gate: it returns `{doc, changed_files}` pairs re-derived from each doc's "Key files" section over the Project's recently changed files, gated on the `doc_debt` detector's automation, and names the same blind spot the surface has — a source file no doc lists produces no debt, so empty is not proof the docs are current.
`watch_sessions(targets, until?, timeout_minutes?, project?)` watches 1 to 32 distinct agents and returns immediately.
The caller receives one threshold or timeout digest with bounded early alerts.
Workers can use `report_result(status)` to report their own outcome.
For new workers pass `watch_group: {name, size}` on each `request_spawn` for one shared watch.
`watch:true` alone requests a single settle notice.
The former `watch_session` handler remains callable for cached clients.
See [Agent inbox](features/agent-inbox.md) for run bindings, hook delivery, receipt reads and channel membership.
Bounds are install-wide (`session_watch_enabled`), per watcher (`session_watch_max_per_session`, default 8, and one watch per target - re-arming returns the existing watch), and per watch (`session_watch_max_minutes`, default 240; a `0` timeout is refused rather than defaulted).
Watches are held in daemon memory only: they die with the watcher session, are dropped when its conversation rolls over, and are flushed as notices when the daemon stops.
Counters and the open-watch count appear under `session_watch` in `GET /api/diagnostics/background`.
`interrupt` and `end_session` act on a running agent only under a per-Project grant (`off`/`draft`/`granted`, default `granted`).
A `draft` grant writes an inert `control_request` a human decides in Fleet Queue, and `interrupt` is refused unless delivery-readiness is `safe`.
The full contract is `features/mux-mcp.md`.
An unknown token returns 401, non-loopback access returns 403, and rate overflow returns 429 with `Retry-After`.

## Other API groups

Configuration/keybindings, automation/annotations/lineage, events/notifications, voice,
remote status, filesystem discovery, and preview proxy routes retain their feature-specific
contracts described in the corresponding `features/` documents.
The keybinding policy separates `browser_reserved`, `desktop_only`, `application_reserved`,
and `terminal_reserved`; application-reserved UI scale chords are rejected as configurable bindings.

`GET /events[?after_seq=N][&session=<id>]` is the live event stream.
Every accepted connection first receives `{"type":"events_hello","ui_build_id":string|null,"daemon_generation":string}`.
`ui_build_id` is the SHA-256 identity embedded in the served production `index.html`, or `null` when the frontend has no valid identity, and `GET /api/health` exposes the same field.
Production clients compare it with the identity in their loaded document; a mismatch means a newer UI is available, while equal or absent identities do not request a reload.
`after_seq` is a resume
cursor: the client tracks the highest `seq` it has applied and sends it on reconnect, and the
server replays up to 64 events above it, oldest first, with each replayed event marked
`replay: true`.
With no cursor the server sends `{"type":"events_ready","sequence":N}` and no history;
the client's initial REST snapshot supplies state while the watermark closes the subscribe race.
When more than 64 events were missed, `{"type":"events_gap","reason":"catchup_truncated",
"sequence":N}` advances to the current watermark and tells the client to perform one full refresh.
If catch-up contains only trailing browser-irrelevant audit events, an `events_cursor` control
frame advances the sequence without transferring their payloads.
`PreToolUse`, `PostToolUse`, `tool_use`, and `tool_result` remain durable but are omitted from
browser delivery because user-visible state changes use separate event types.
A malformed `after_seq` is rejected with 400.

Some frames are **transient**: they carry `"transient": true`, always `"seq": 0`, and are never
written to the `events` table. They are delivered to whoever is connected and are not replayed
on reconnect, so they neither consume a sequence number nor advance the resume cursor - a
client must not order against them, and must re-read the fact from REST after a gap. The trade
buys the ability to stream a derived current value at a per-second cadence without it evicting
real history from the capped ledger. `delivery_readiness_changed` (`session_id`, and a
`readiness` payload identical to the `GET /sessions` summary) is the first, emitted only when a
followed session's state or reasons actually change; see `features/delivery-readiness.md`.

The stream is otherwise server-to-client, with one exception: clients may send
`{"type":"presence", profile, visible, focused, interaction_age}` to report which device
the user is at. `interaction_age` is seconds since the last pointer/key event on that
client — an age, not a timestamp, so a phone's clock skew cannot make it look
permanently present. This socket carries it (rather than the push-presence endpoint)
because every client holds one whether or not it can receive Web Push, and because the
socket closing is itself the signal that the device is gone. Unparseable frames and
unknown profiles are ignored without dropping the connection. `GET /api/push/presence`
returns the daemon's current view — per device: visible, focused, interaction age,
heartbeat age, and whether it counts as active — because the suppression it feeds is
invisible by construction: getting it wrong shows up as a notification that never came.

`GET /api/push/reach` answers whether any subscribed device could be sent a push right now:
`{"profiles": {"desktop": {"subscriptions": n, "enabled": bool}, "mobile": {...}}, "subscribed": bool, "deliverable": bool}`.
`enabled` is the profile's alert master and push channel together; `deliverable` is true when at least one profile has both a subscription and `enabled`.
It carries counts and switches only, never an endpoint or a key.
The session and Project menus read it after switching a push scope choice on, because that choice grants nothing by itself (`features/notifications.md`, "Push scope").

The push scope is the `pushScope` domain of `PUT /api/settings/desktop`: `{"mode": "all"|"selected", "sessions": {id: "on"|"off"}, "projects": {id: "on"|"off"}}`.
The daemon reads it from the `desktop` profile only and ignores entries outside that vocabulary.
It also edits the document itself in two cases, republishing `settings_changed` with `source: "push"`: it removes a session's or a Project's entry when that session or Project is removed, and it moves a session's entry to the new id when the session is replaced in place by Restart or Resume.

`GET /api/settings/bundle?cwd=<path>` aggregates the Settings panel's open payload
(config, keybindings, profiles, projects, automation status, provider
status, usage, and — when `cwd` is supplied — project config) into one response. `config`
failing fails the request; any other part degrades to `null` with its reason keyed under
`errors`. The individual endpoints remain authoritative and unchanged. The rules.toml text
is deliberately not a part: the Automation dashboard owns the rules editor and reads
`GET /api/automation/rules` itself, so Settings never holds a copy its Save could write back
stale.
The provider section supplies the cached structured-output model catalog used by the Automation
tab's live-filtered cheap and standard model pickers.

```text
POST /api/settings/apply?host=<desktop|browser>&platform=<win|mac|linux>
                           {config?: {...}, keybindings?: {preset, rules: [...]}, _revision?: int}
```

The Settings panel's Save, as one transaction.
Save used to be a `PATCH /api/config` and a `PUT /api/keybindings` fired together, either of which could fail alone, with the panel reporting both outcomes as "invalid · nothing was changed" - a claim about the daemon's disk that the client was in no position to make.
A `_revision` conflict raised by another device produced exactly that message *after* the keybindings file had already been rewritten.

`config` is the same field delta `PATCH /api/config` takes; `keybindings` is the whole binding document - `{preset, rules}` - exactly as `PUT /api/keybindings` takes it.
Both are optional, and an absent `keybindings` leaves the file untouched rather than blanking it.
The revision is read from `If-Match` or from `_revision` in the body, and a mismatch is the same `409 {error, revision}` as the PATCH.

The ordering is the guarantee, because the two documents are separate files: the revision is checked and the chords are normalized first (both pure, so an invalid document of either kind is a `422` with nothing written), the keybindings document is staged beside its destination, `update_config` validates the whole candidate config before saving it, and only then is the staged file renamed into place.
A rejected save therefore leaves both halves as they were.

Every answer carries `committed`, an array naming the halves that landed, and the client derives its message from it rather than assuming.
Success is `200 {config: {...public config, hot_applied, restart_required}, keybindings: {...payload}, committed: ["config","keybindings"]}` with the new revision in `ETag`.
A refusal is `422 {error, section: "config"|"keybindings", fields, committed: []}`.
The single case that cannot be made atomic is the final rename failing after the config has committed and been hot-applied; that is `500 {error, section: "keybindings", committed: ["config"], failed: ["keybindings"], config}`, which names the half that landed instead of denying both.
One `configuration_changed` is emitted for the transaction, carrying `changed` and a `keybindings` flag, in place of the two the split pair used to raise.
`PATCH /api/config` and `PUT /api/keybindings` remain, unchanged, for callers with only one half to write.

`POST /api/experience-tier` takes `{tier}` (`terminal` | `deterministic` | `automations`) plus an optional `autonomy` (`supervised` | `assisted` | `autonomous`) and optional `overrides` (individual boolean deviations from the tier's own inventory), and applies the combined absolute assignment through the same `update_config` path, answering like a `PATCH /api/config` (`public_dict` plus `hot_applied` and `restart_required`).
The key sets are daemon policy (`experience_tiers.py`), never computed in a client; an unknown tier, autonomy level, or override key is a 422 - refused, never dropped, because a dropped override reads exactly like an applied one (`design/features/first-run.md`).
`GET /api/experience-tiers` serves the policy for display: `{tiers: {<tier>: assignment}, autonomy: {<level>: assignment}, overridable: [key...]}`, which is what the first-run panel's Customize view draws from instead of restating the tables.

```text
GET  /api/keybindings?host=<desktop|browser>&platform=<win|mac|linux>
PUT  /api/keybindings[?validate=1]   {preset, rules: [{keys, command, host?, platform?, when?, note?}]}
POST /api/keymap-preset              {preset}
```

The keyboard (`design/features/keybindings.md`). **The host descriptor is not optional
context, it is the question**: a chord the desktop app receives is one a browser tab
keeps for itself, so the daemon resolves the rule list for the keyboard that is asking
and an absent or unknown value falls back to the most restrictive real combination (a
browser tab on Windows) rather than the most permissive - a wrong permissive answer
draws a dead chord as though it were live.

`GET` answers with the durable `rules`, the `resolved` map this host dispatches on
(`sequence -> [{command, when}]`, most specific last), the `prefixes` that arm rather
than fire, `undeliverable` and `contested` naming what was dropped or shadowed and why,
the shipped `presets`, the bindable `commands`, the closed `when_flags`, the chord
`policy`, and `rejected` for saved rules this build cannot use. Resolution runs in the
daemon rather than the browser for the reason the experience-tier assignment does: a
browser-computed answer would be a second copy of the policy, and the copy is what
drifts.

A rule is refused only for a syntax error, an unknown command, host, platform or
`when` flag, or a UI-scale chord - **never for being "reserved"**. Everything else is
accepted and reported per host, because the reserved table is a claim about somebody
else's software and was demonstrably wrong (it refused `ctrl+f` while the Settings
panel was intercepting Ctrl+F in the same browser). A measurement taken in the live
browser and stored in the per-device settings store's `keyboard` domain overrides that
table, and only a *tested* chord moves it.

`POST /api/keymap-preset` rewrites `keybindings.json` from one shipped preset -
absolute, never a merge, so applying twice is idempotent and switching is deterministic
whatever came before - stamps `keymap_preset`, and answers `{config, keybindings}`. An
unknown preset is a 422 naming the known ids. The preset table is data
(`src/swe_mux/assets/keymaps/*.json`) and is daemon policy for the same reason the tier
key sets are.

`GET /api/automation/dashboard` includes recent observer-call diagnostics without response
content: requested and resolved model, generation, provider, finish reason, HTTP status,
retryability, token and cost usage, latency, and response content type and length.

It also carries `spend_breakdown`: `{days, today, start_day, totals, rules[]}`, where each rule
row has `rule_id`, `calls`, `tokens`, `input_tokens`, `cached_tokens`, `cache_write_tokens`,
`cache_discount_usd`, `cost_usd`, `unpriced_calls`, the same figures scoped to today, the
requested models, and `last_at`.
`cached_tokens` is the prompt-cache hit and is a *subset* of `input_tokens`, never added to it;
`cache_write_tokens` is the disjoint other subset - tokens written into the cache rather than
served from it. Two signed dollar figures sit beside them and mean different things:
`cache_discount_usd` is what the provider reported and is `null` unless one did, while
`cache_saving_usd` is derived from the token counts and the model catalog's published prices.
Both are positive for a saving and negative for a write premium that was never read back;
`input_tokens` rides along because it is the only honest denominator for a hit rate, `tokens`
being input plus output and output never cacheable.
`unpriced_calls` counts the calls whose provider reported no cost at all, which a bring-your-own
endpoint always does; their contribution to `cost_usd` is zero because nobody measured it, so a
nonzero count means the money beside it is a floor rather than a total, and every surface drawing
that figure marks it as one (`design/features/budgets.md`).
`GET /api/assistant` and every other reader of the ledger's `spend()` helper carry the same three
figures beside `tokens` and `cost_usd`. The daemon labels each row with `label`, `detail`, `kind`
(`observer` | `custom` | `feature` | `retired`), `enabled`, and `setting_label`, because several
features bill the observer budget without being automation rules and a raw `rule_id` names
neither them nor the setting that governs them.
`enabled` is read from the governing switch in every case - the live engine for a rule, the
named `Config` flag for a feature - because the column's whole job is to separate a live bill
from spent history.
`kind: retired` is the fallback for an id nothing on the page can turn off, so a *live* spender
missing from `FEATURE_SPENDERS` is reported as the opposite of what it is; the guard against
that is `tests/test_spend_label_matrix.py` rather than review. The rows are grouped from
`automation_budget_ledger` — the same table `spend_today` sums — so they reconcile with it
exactly, including the rows a call that failed after the provider billed for its input writes.

`GET /api/automation/provider` describes the model provider: `provider` (the active id),
`providers[]` (one per configured endpoint — `id`, `label`, `active`, `origin`, `model`,
`requires_verification`, `cache_policy`, its own `secret` status, its `verification`, and its
`readiness`), `llm` (the resolved verdict for the active endpoint: `ready`, `provider`, `code`,
`reason`, `reports_cost`), plus the pre-existing `secret`, `models`, `origin`, `cheap_model`, and
`standard_model`. `verification.verified` is never read off the stored row: it is recomputed by
comparing the stored fingerprint with the live one, which is what makes editing the endpoint
un-verify it even when the edit arrived by hand in `config.toml`. `verification.stale` marks a
record that exists and no longer matches, because "you changed it" and "you never did it" are
different problems.

`POST /api/automation/provider/verify {provider?}` proves one endpoint with a single plain
completion and records it durably, defaulting to the active one. `200` carries `output` (the
model's own reply — the point of verifying is that a person reads it), `requested_model`,
`resolved_model`, `latency_ms`, token counts, `cost_usd` (null where the endpoint does not
report one, which is unknown and not zero), the refreshed `verification`, and `llm`. `422`
carries the endpoint's own `error` and records **nothing**, leaving any previous verification
exactly as it was.

`POST /api/automation/provider/key` takes an optional `provider` alongside `operation` and
`key`, so a custom endpoint's credential is written through the same route. Storing or clearing
a key drops that provider's verification record: the key is part of the fingerprint, so a
replacement un-verifies the endpoint regardless, and keeping the row would show a sample reply
that a different credential produced.

`GET /api/automation/projects` is the read-only fleet aggregation of per-Project automation
enablement: the registry (id, kind, label, `requires`, `implemented`, `spends`, `needs_llm`,
`default_on`, `install_switch` — the dedicated Config switch that is this row's install
ceiling, where one exists — `globally_allowed`, the resolved install-wide ceiling over
the id and its whole dependency closure, and `install_default`, the resolved answer for an
id a Project never wrote down: the operator's `automation_project_defaults` merged over the
registry's own `default_on`, dependency closure completed)
once, plus one row per registered Project in sidebar order — `project_id`, `project_name`,
config `status`, the `requested` table, the resolved `enabled` list, `blocked`
(id → missing dependencies), `unverified` (opted in, dependencies met, held back by an unproven
model provider), `globally_disabled` (opted in, turned off by the install-wide ceiling — its
own field for the same one-actionable-answer reason: the fix is global policy, not a grant,
and the Project's stored choice is retained), the `llm` verdict the row was resolved under,
`scan_timeline_auto_enable` (the effective answer, install default included) and
`scan_timeline_auto_enable_own` (what this Project's file says, `null` where it said nothing),
and the same pair for the titler's refinement count, `title_refinements` /
`title_refinements_own` (an integer, `0` = name once)
— plus `global_allow` (the `automation_global_allow` map as stored, which the matrix's
"off everywhere" lock writes through `PATCH /api/config`), `project_defaults` (the
`automation_project_defaults` map as stored, which the Default checkbox writes),
`scan_timeline_auto_enable_default`, `title_refinements_default` with its bound
`title_refinements_max`, and `install_switches` (`automation_enabled`,
`scan_timeline_enabled`, `scheduled_runs_enabled`, `land_queue_enabled`). Every registry
entry also carries `family`, the matrix block it is drawn in (`automation_registry.FAMILIES`),
and `description`, the sentence or two its row expands to; entries arrive in registry order
rather than sorted by id.
Both readings of each install layer ship because neither is derivable from the other: the
resolved one is what a Project inherits, the stored one is what the operator actually said,
and a surface with only the resolved one cannot tell a row somebody set from one the registry
ships. `GET /api/projects/{project_id}/automations` carries the same
per-Project fields for one Project. `unverified` is separate from `blocked` because `blocked` values are
ids a grant can switch on and no automation's enabling fixes an unproven endpoint. Projects that opted into nothing are listed rather than omitted.
Drawn by the Automation dashboard's Policy matrix; the Project half's write stays the
guarded `PUT /api/projects/{project_id}/automations`.

`PUT /api/project/config` and `PUT /api/projects/{project_id}/automations` both take a
**field-scoped** write - `changes`/`automations` plus `base`, the values the caller believed
those fields held - alongside the older whole-document write guarded by `revision`. Field
scope exists because `.swe-mux/config.toml` has several writers owning disjoint keys, so a
whole-file digest reports each of them as a collision with every other; the field-scoped
refusal is `409 revision_conflict` carrying `conflicts` (the field names that moved) and
`current` (the file as it stands, so the caller resyncs from the refusal rather than a second
read). `base` is mandatory when `changes` is sent.

`POST /api/grants` is the one write behind every gate notice in the app: the way a surface
that cannot work turns on the thing it needs without sending the reader to an overlay
(`features/setting-links.md`). It takes `install` (a table of install switches), `project_id`
plus `automations` (ids, whose dependency closure the daemon computes) and/or `values` (typed
Project fields), and an optional `revision`. It is **additive only** — a `false`, a `draft`,
or an `off` is refused with `grant_is_additive`, so no surface but the owning editor can take
a permission away, which is what lets many surfaces grant while one owns each switch. An
automation the install-wide ceiling turns off — itself or anything in its closure — is
refused with `automation_globally_disabled` rather than granted-and-inert, unless the same
act raises the blocking dedicated switch. Keys
outside `GRANTABLE_INSTALL_KEYS` / `GRANTABLE_PROJECT_VALUES` are refused with `not_grantable`;
both sets are validated against `Config` and `PROJECT_CONFIG_FIELDS` at import. The whole
request is validated before the first write and a refusal writes nothing; the Project write
goes first because it is the one that can fail. Success returns `applied` (per scope),
`spends`, `needs_llm`, the current `llm` verdict, the public config, and the Project's resolved
automation state, and emits one `grant_applied` audit event listing every scope-qualified key.
`needs_llm` and `llm` travel together because a grant over a model-backed switch still lands
with an unproven provider — the opt-in is a real permission and withholding it would mean
granting twice — and reporting only success would hand back exactly the enabled-and-does-nothing
state the enablement design exists to prevent. `GET /api/grants` returns the same allowlists
plus the registry (each entry carrying `install_default`), `project_defaults` (the stored
template, which the create dialog needs beside the resolved answer: an id defaulted off and
an id the install has no opinion about both resolve to `false`, and only the second may be
pre-ticked on a new Project), `recommended_project_automations`, `project_starting_sets` (the
three named sets — `recommended`, `llm`, `autonomy` — each `{automations, values}`; the create
dialog offers the last two as checkboxes and uses the first to seed its inherited defaults),
and `llm`, and is the contract `frontend/test/grants.test.ts` holds the browser's catalogue
against.

`GET /api/annotations` is the human Findings read over the deterministic consumers' output (Phase 7.10).
It filters by `tag`, `project_id`, `agent_run_id`, `session_id`, and `since` (epoch seconds), and caps at `limit` (default 200, max 1000).
`session_id` is resolved to the session's run-id set — its live run plus its superseded runs from history — and matched against `agent_run_id`, because the annotation's own `session_id` column is populated by one detector alone; a Project-anchored finding with a null run (doc-debt, provenance) is therefore absent from a session scope by construction.
The response carries `items` and `tag_counts`, the per-tag totals in the current scope (project/session/since honoured, the tag chip ignored) so a quiet scope reads apart from one buried under provenance edges.
An item may carry `unsupported: true` with an `unsupported_reason`, which means the stored finding's own evidence no longer supports it under the detector's current rule.
The row is never rewritten or deleted - it is a record of what a detector concluded - so the retraction happens at the read, and `tag_counts` still counts the stored row.
Today this marks `loop-detected` findings whose every evidence fact carries neither a target nor a content hash (`features/deterministic-consumers.md`).
The dashboard payload's `recent_annotations` key is unchanged; this endpoint is the filtered surface the Findings pane points at.

## Attention ranking

Behaviour and invariants: `features/attention-ranking.md`.

`GET /api/attention/inbox[?limit=N]` returns open ranked incidents grouped by channel
(`interrupt_now`, `next_breakpoint`, `inbox`, `digest`), plus `budget` (daily bound, used,
remaining, hourly burst limiter), `fanout` (`ok` with a `sustainable_agents` estimate, or
`insufficient_samples` with no number), `resumption_lag`, `suppressed` counts by reason,
mined `rules`, and `delivery`. `delivery` is always `{"push": false, "surface": "in_app"}`:
ranked items reach no device, and the response states that rather than implying it.

`POST /api/attention/items/{item_id}/feedback` with `{"action": "acted"|"dismissed"}` resolves
one item and records the only input rule mining reads. An unknown item is 404; any other
action is rejected.

`POST /api/attention/rules` with `{incident_class, channel, accept}` accepts or rejects a
mined demotion rule and returns the current rule set. An accepted rule expires after 14 days
and returns as proposed, which is the periodic forced re-judgment.

`GET /api/attention/absence[?since=<epoch>]` is the away report. Its original keys
(`sessions`, `annotations`, `notifications`, `since`) are unchanged; it additionally carries
`items`, `boundaries` (each rollover rendered as an explicit boundary rather than smoothed
over), `suppressed`, `fanout`, and `resumption_lag`. Since Phase 7.7 it also carries
`scan_records` - the behavioral spine written since the absence began, attributed by run - because
the retired turn summarizer no longer feeds it.

Ranking emits `attention_item_ranked` and `attention_breakpoint`; a shell pane whose command
finished emits `shell_command_finished` with its exit status. Loop health and narration
counters are under `attention_ranking` and `attention_narration` in
`GET /api/diagnostics/background`.

## CLI

```text
swemux ls [--project ID] [--state STATE] [--backend BACKEND]
swemux projects
swemux profiles
swemux harnesses
swemux spawn --project ID [--backend BACKEND] [--name NAME] [--profile ID] [--exe PATH] [--arg VALUE]
swemux resume HISTORY_ID --project ID
swemux send SESSION TEXT | swemux send --all-broadcast TEXT
swemux kill SESSION
swemux history
swemux history-duplicates [report|repair]
swemux accounts [list|verify|audit] [--limit N]
swemux start [--timeout SECONDS] [--config PATH] [--no-browser]
swemux reload-daemon [--force]
swemux compact-db [--now] [--cancel] [--no-trigram-rebuild] [--no-vacuum] [--no-backup]
swemux doctor [--export]
swemux install-shortcut [--startup] [--no-desktop] [--no-start-menu] [--remove]
swemux install-skill [--project DIR | --global] [--harness NAME]... [--remove] [--yes]
swemux agent tools                                  # what THIS session may call
swemux agent call TOOL [key=value|key:=json]... [--input JSON]
swemux --skill           # print the embedded agent skill and exit

swemuxd [--no-browser]   # the daemon in the foreground
swemuxd --shutdown       # stop the daemon, the supervisor and every session
swemuxd --where          # also: python -m swe_mux --where
```

`swemux` is the scriptable control surface; the browser and mobile clients remain the interactive
interface and MCP serves structured reads to agents, so the CLI carries only the operations with
no substitute.
Every subcommand accepts `--json` (raw daemon payload) and `--url` (daemon base URL); without
`--json` the output is a human table.

**`swemux agent` is the exception to all three sentences above: it is the agent's surface, not
the operator's** (ROADMAP Phase 23 W2/W3). It authenticates as the calling session with the
credentials every swe-mux pane carries (`MUX_MCP_URL`, `MUX_MCP_TOKEN`; refused with exit `1`
outside a pane, and refused client-side when `MUX_SURFACES` says the CLI surface is off for this
harness) and speaks JSON-RPC to the same `/mcp` endpoint the MCP client uses — one authority core,
a second transport. The verbs are the MCP tools themselves: `agent tools` lists what this session
may call (with `--json`, full schemas), `agent call <tool>` calls one with `key=value` pairs
(strings), `key:=value` pairs (JSON-typed), or `--input` (a whole JSON object, `-` reads stdin).
Results are the tool's own JSON verbatim; a typed refusal prints the same way and exits `1`, a
JSON-RPC fault exits `4`. The passthrough deliberately hand-writes no per-tool subcommand, so
adding an MCP tool costs zero CLI work and the two surfaces cannot drift.

Inside a pane, **every** CLI request also stamps its calling session onto the wire
(`X-Mux-Caller-Session` / `X-Mux-Caller-Token`), and the session-acting operator routes —
terminal input, broadcast, kill, spawn — refuse a request whose identity resolves to a live
*agent*-backed session, naming `swemux agent` and the MCP tools instead (Phase 23 W1,
`routes/support.py::refuse_agent_session_caller`). A shell pane's operator carries the same
headers and passes, because the check is the session's backend; the same-host trust decision
stands, so this constrains honest clients, which is its whole job. `reload-daemon` deliberately
stays reachable from agent panes: the session-preserving reload is a documented agent flow.

`SESSION` is a stable session id, an exact session name, or a unique id prefix.
An ambiguous name or prefix lists the candidates and exits `5`; no match exits `6`.

Backend and harness choices come from the harness registry, not a hardcoded list; `swemux harnesses`
prints the registry with per-harness detection (installed, resolved path, CLI version, and whether
that version is newer than the tested bound).
It reads `GET /api/harnesses?fresh=1`: the polled form reuses a detection up to ten seconds old,
and `fresh=1` detects anew (`features/backends.md`).

URL resolution is `--url`, then `MUX_URL`, then the daemon host/port from config, then the loopback
default; the CLI never accepts or prints a provider secret.

Exit codes: `0` success, `2` usage, `3` daemon unreachable, `4` daemon HTTP error, `5` ambiguous
name, `6` not found, `1` a `doctor` report with a failing check or a local command that could not
do what was asked.

`swemux doctor` prints the consolidated diagnostics report from `GET /api/diagnostics/doctor` (see
Delivery diagnostics); `swemux doctor --export` prints the full `GET /api/diagnostics/export` bundle
as JSON.

`swemux start`, `swemux install-shortcut` and `swemux install-skill` reach no daemon at all, and that is
the point rather than an optimisation: `swemux start` exists precisely because there is no daemon
yet, the person who needs `install-shortcut` is the one whose install produced no way to start
one, and `install-skill` writes plain files into directories this machine already owns.

**`swemux start`** spawns a detached daemon and returns once it answers `/api/health`, so the
browser UI is reachable with no terminal held open for it (`daemon_start.py`). Detachment is
`setsid` on POSIX and `DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP` on Windows, plus
`CREATE_BREAKAWAY_FROM_JOB` through `popen_outside_job` - the last because a `swemux start` typed
inside a swe-mux session would otherwise land the daemon in that session's kill-on-close Job.
Four outcomes: `already-running` (idempotent, and the port is the interlock, so this is safe in a
login script or typed twice), `started`, `starting` (alive but slow - exit 0, because a cold page
cache is not a failure), and `failed` (the child exited; exit 1 immediately rather than after the
timeout). It is the only thing in this CLI that starts a daemon, and it does so only when typed:
`swemux ls` against a stopped daemon still reports a stopped daemon rather than quietly starting one.
On Windows the desktop app already covers this - `swe-mux` opens no console and spawns its own
daemon - so `swemux start` is for the browser-only case, for Linux and macOS where there is no
desktop app at all, and for iterating from a checkout.

`swemux compact-db` also writes rather than posts, for a different reason. It reclaims space in
`mux.db` - dropping the history trigram index, which `history.py` rebuilds, and running the
`VACUUM` that returns the freed pages to the filesystem at a 16 KiB page size - and both need
exclusive ownership of the file, which no running daemon can give. So the command records a
request under `<data_dir>/db-maintenance.json` and the **next daemon start** performs it, in a
`database-maintenance` phase before anything opens the database; `--now` triggers the ordinary
session-preserving restart to bring that start forward, and `--cancel` withdraws a pending
request. Live sessions are held by the PTY supervisor and survive it. The UI does not, for as long
as it takes, and it is reported by `/api/health` as the phase in flight like any other. A copy is
taken first unless `--no-backup`, and the command refuses when the disk cannot hold the copy plus
the rewrite.

Measured 2026-08-30 against a copy of a real 3.36 GB `mux.db`:

| operations | maintenance window | file after |
| --- | --- | --- |
| `--no-trigram-rebuild` (vacuum only) | 24.5s | 3.19 GB |
| both | 21.9s | 2.23 GB, settling at **2.69 GB** |

The settling is the trigram index coming back: dropping it is what lets the vacuum compact the
file without it, and `history.py`'s existing search-maintenance path rebuilds it afterwards in
about 20s of background work. Substring search over history is incomplete until that finishes,
which the search surfaces report rather than showing as an empty result (`ready=0`). Most of the
reclaim is that index being rebuilt dense rather than the vacuum itself - it had grown
incrementally over months.
There is deliberately no endpoint and no MCP tool for this (`technical/backend/sqlite.md`).

`swemux --skill` prints the swe-mux agent skill embedded in this release, and `swemux install-skill`
writes it into the skill roots agent CLIs read (`design/features/agent-skill-delivery.md` holds
the root table and the rules).
Project scope is the default; `--global` prints the exact per-user paths first and writes only
under `--yes`, and `--remove` takes back only files carrying the `managed-by: swe-mux` marker -
declining a foreign file exits `0` because that is the command working.

### Finding an install that produced no reachable command

Three surfaces answer the same question - "where am I installed, and can I be reached" - and all
three read one module, `src/swe_mux/install_location.py`, so they cannot disagree about the same
filesystem.
It reports the install method (frozen bundle, `uv tool`, `pipx`, a virtual environment, or the
system interpreter), the directory the launchers were written to, the tool-owned shim directory
where one of ours is actually present, and, per command, both where that launcher is and what the
bare name resolves to on `PATH`.
Two distinctions are load-bearing.
A launcher that is **absent** and one that is **present but unreachable** are different faults with
different fixes and are never collapsed; and an install that shipped **no** commands reads as
unreachable rather than reachable, because `all()` over an empty set is vacuously true and would
answer the only question anyone asks this exactly backwards.
The install method decides the remedy: `uv tool update-shell`, `pipx ensurepath`, or the literal
`setx` / `export PATH` line for this shell - never the sentence "add it to your PATH".

**`muxd` prints a first-run hint** when the commands it shipped are not reachable by name, and
prints nothing at all when they are.
It fires there because that is the moment the confused user is present and watching: earlier is
`pip`'s own output, which the project cannot hook, and later is a terminal nobody is looking at.
Five lines - the directory, the fix, `python -m swe_mux`, and `--where` - once per start, and also
logged at `WARNING` with `install_kind` / `scripts_dir` / `unreachable` and appended to the
lifecycle ledger, because the terminal it printed to is gone by the time anyone investigates.
A frozen desktop app never sees it: it is launched from its own executable and no scripts directory
needs to be on `PATH`.

**`python -m swe_mux --where`** is the escape hatch, and is reachable with nothing but an
interpreter - which is the whole design constraint.
`muxd` is `swe_mux.__main__:main`, so `python -m swe_mux` *is* the daemon; `--where` is answered on
that entry point before the config is loaded and before logging is set up, since a config that does
not load is one of the states someone runs it in and a refusal over `invalid config:` would be
useless in exactly the case the flag exists for.
It prints the version, the install method, the package and environment directories, the launcher
directory, `PATH` status, every shipped command with its own status, the `PATH` fix, and the
commands that work without any `PATH` at all.

**`swemux install-shortcut`** creates what a wheel structurally cannot: `pip` and `uv` write launchers
and have no hook that runs afterwards, so nothing reaches the Start Menu.
It writes `swe-mux.lnk` to the Start Menu's `Programs` and to the Desktop by default, adds a
`shell:startup` entry under `--startup` (with `--hidden`, so a login opens the tray rather than
throwing a window at someone who has just signed in), and removes all three under `--remove`
regardless of the other flags - undo has to reach a login entry an earlier run added and the user
has since forgotten.
Every link points at the **`swe-mux`** launcher, never `mux`, and anchors its working directory in
the data directory rather than the installation, for the same reason `desktop.ensure_daemon` does:
a long-lived process anchored inside the installation locks that tree against an in-place update.
The destination directories come from `SHGetKnownFolderPath`, not `%USERPROFILE%\Desktop`, because a
Desktop that OneDrive has redirected makes the environment-variable path the wrong directory and a
link written there is invisible to the person who asked for it.
The `.lnk` itself is authored by `WScript.Shell` through PowerShell - no new dependency, where
`pywin32` would add a compiled package and a license-audit entry to reach the same COM object.
It is idempotent: each link is read before it is written and reported as
`created`/`updated`/`unchanged`, and every operation reports the slot and the absolute path it
touched (also appended to the lifecycle ledger, since this command runs where no daemon logging
exists).
It is Windows-only and says so cleanly: on POSIX the report comes back unsupported with the reason
and the commands that do work there, writes nothing, and exits `0` - asking for something a host
does not have is not a failure, while a shortcut that was attempted and did not land exits `1`.

**The wheel ships no `.ico`.** `packaging/swe-mux.ico` is generated at build time by
`packaging/build_desktop.py` and lives under `packaging/`, which the wheel does not contain
(`[tool.hatch.build.targets.wheel]` carries `src/swe_mux` plus `static` and `assets`).
What an installed copy does have is the mark itself: `desktop.create_tray_image` draws it and Pillow
is an unconditional runtime dependency, so the same image the tray and the frozen executable use is
rendered once into `<data_dir>/icons/swe-mux.ico` and reused.
A frozen bundle skips that entirely and points at index 0 of its own executable, where PyInstaller
already embedded it.
An icon that cannot be written is not a failure: the link inherits its target's icon and the report
says so.

### `swemux doctor` without a running daemon

`swemux doctor` is the one command that answers when the daemon does not.
When `GET /api/diagnostics/doctor` cannot be reached it prints the **local** report
(`src/swe_mux/doctor_local.py`) instead of a bare connection error, because the daemon failing to
start is the single most likely new-user failure and was precisely the case the command could not
diagnose.
A daemon that *answers* is unaffected: the remote report, its payload, and its rendered bytes are
exactly what they were.
An HTTP error is not a fallback trigger - a daemon answered, so it is a daemon fault rather than an
install fault - and `--export` has no local form at all, since every section of that bundle is
daemon state; it still exits `3`, naming `swemux doctor` as the command that does answer.

The local report runs the checks that are answerable from the machine alone: where this copy is
installed and whether its commands are on `PATH`, the Python floor, the package's own import graph,
the config file, the frontend bundle in the installed package, the data directory's existence and
writability, whether `mux.db` opens, whether the configured port is already held, whether this
host's PTY backend imports, the frozen app's supervisor bundle, the prerequisite tools, harness
detection, the first-use asset inventory, and the presence of each optional extra with the command
to install it.

`install.location` and `install.path` come **first**, ahead of the Python floor, because they are
the first things that go wrong on a clean machine and the only ones whose symptom is *nothing at
all*: the install succeeds, and then there is no command, no window, and no error to search for.
Every other check presupposes the reader found a way to run something.
`install.location` is pure description and always `ok` - it names the install method, the package
directory, the launcher directory, and which optional extras resolved (from `_extra_probe`, the same
probe the per-extra `extras` rows read, so the sentence and the rows cannot drift).
`install.path` is `warn` when commands exist and are unreachable, because nothing is broken and
calling it broken would push someone into reinstalling over a `PATH` entry; it is `fail` only when
the install shipped no launchers at all, and it names a *different* swe-mux earlier on `PATH` as its
own finding rather than as "not on PATH" - reachable-but-wrong-copy is how someone ends up debugging
a version they are not running.
The same facts are machine-readable under `capabilities.install` (`kind`, `scripts_dir`, `on_path`,
`unreachable`, `module_fallback`), so a script does not parse an English sentence for them.
The daemon report does **not** carry these two rows; `python -m swe_mux --where` answers the same
question in either state.
Prerequisites, harness detection, and the first-use assets are produced by the daemon report's own
builders (`_prerequisite_checks`, `_harness_checks`, `optional_asset_rows` +
`_optional_asset_checks`) over the same detection functions, so there is one implementation of
those rows rather than two that can disagree.
The first-use assets need no daemon despite the daemon-side gatherer reading them off the live
`VoiceService`: `capture_capability()` is an import plus a browsers-root read, and both model
stores answer from a data directory.
An extras row and an asset row are not duplicates of each other - an extra installed with nothing
downloaded and a cached model with no extra are different states with different commands - but
`preview-capture` has no extras row, because its capability row already separates "the extra is not
installed" from "the extra is installed and has no Chromium" and carries the right remedy for each.

Its report shape is the daemon report's, plus three fields: `mode: "local"`, `complete: false`, and
a `daemon` block recording the unreachable URL and the transport failure.
`ok` keeps its meaning from the daemon report - no check *failed* - and is deliberately not
overloaded to mean "everything is fine"; `complete` and the summary's `unchecked` count say that.

The status vocabulary gains **`unchecked`** beside `ok`/`warn`/`fail`/`unavailable`, for a check
that did not run, and keeping it distinct is the point rather than a detail.
Folding a skipped check into `ok` claims health nobody measured, and folding it into `unavailable`
claims a capability was measured absent when it was not measured at all; either turns a degraded
report into a confident wrong one, which is worse than the connection error it replaced.
So every check the local report does not run is emitted as an `unchecked` row naming what is
unknown *and why* - some need daemon runtime state, and some (remote access, the firewall, the WSL
bridge) are simply not the question while nothing is listening - the summary counts them
separately, and the renderer marks them `[????]` rather than reusing `[n/a ]`.
`unchecked` never appears in a daemon report, which has an answer for everything it runs.

Exit codes compose the two meanings that already existed rather than adding a scheme.
A failing local check is still `1`, because a named broken check is the more actionable fact; a
local report with nothing failing is `3`, which is exactly what `3` already meant.
A degraded report therefore never exits `0`, and a script gating on `swemux doctor` keeps working
unchanged.

## Plugin API

Lifecycle endpoints:

```text
GET    /api/plugins
POST   /api/plugins/refresh
GET    /api/plugins/development
PUT    /api/plugins/development
POST   /api/plugins/updates/check
POST   /api/plugins/inspect
POST   /api/plugins/link
POST   /api/plugins/install
POST   /api/plugins/execution
POST   /api/plugins/{id}/approve
POST   /api/plugins/{id}/enable
POST   /api/plugins/{id}/update
POST   /api/plugins/{id}/update/approve
DELETE /api/plugins/{id}/update
POST   /api/plugins/{id}/rollback
POST   /api/plugins/{id}/panes/restart
DELETE /api/plugins/{id}[?purge=1]
GET    /api/plugins/logs[?plugin_id=...]
GET    /api/plugins/marketplace
```

Managed install accepts `{source, ref?}`.
`ref = "latest"` resolves the newest GitHub release for GitHub repository sources; a tag pins one release and a branch remains a moving explicit channel.
Refresh returns the current catalogue, linked-change summary, and development-root scan without executing plugin code.
Development-root `PUT` accepts `{path, create?}`; scanning inspects at most 256 direct child directories with root manifests and never registers them automatically.
Update checking probes managed source metadata explicitly and leaves linked repositories untouched.
Update accepts optional `{ref}` to replace the stored channel and otherwise reuses the channel recorded at install time, acquiring an immutable candidate into `plugin_update_stages` without changing the active plugin row.
Update approval promotes the still-matching staged digest and retains the prior active root for rollback; deleting the staged update discards only its review record.

Marketplace results prefer the validated swemux.dev catalog and expose exact indexed revision, plugin identity and version, official status, release ref, platforms, runtimes, capabilities, permissions, license, and repository metadata.
When that catalog is unavailable, results fall back to the live unreviewed GitHub-topic shape.

Contribution endpoints:

```text
POST /api/plugins/{id}/actions/{action_id}
POST /api/plugins/{id}/panes/{pane_id}
POST /api/plugins/panes/{session_id}/dock
POST /api/plugins/{id}/panes/restart
GET  /api/plugins/link-handlers
POST /api/plugins/{id}/links/{handler_id}
```

The pane launch response carries the live session's retained placement when an existing pane is reused.
Docking accepts only a live plugin-owned pane session, changes its retained placement to `tab`, publishes the session update, and returns the updated session snapshot.
Pane restart requires current approval and enablement, replaces every live pane process owned by the plugin, and returns old-to-new session mappings with preserved Project and placement.

`POST /api/plugins/callback` requires a runtime token in `Authorization: Bearer` or `X-Swemux-Plugin-Token`.
The body names one of `projects.list`, `sessions.list`, `terminal.write`, `session.stop`, `notify`, or `self.describe`.
The token's manifest-approved permission is checked before the operation and plugin identity is injected from the token rather than accepted from the body.
Callback tokens are not durable across daemon generations.
A supervised pane may remain alive through reload, but it must be reopened before further callbacks.

Plugin errors use `{error, code}` and distinguish missing plugins, stale approval, incompatibility, source conflict, in-use panes, invalid or expired tokens, and denied permissions.
