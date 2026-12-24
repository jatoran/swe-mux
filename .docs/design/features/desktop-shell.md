# Windows desktop shell

## What it is

An optional Windows WebView2 window and system-tray supervisor around the same Preact/aiohttp
surface used by ordinary desktop and mobile browsers. The daemon remains a separate process and
continues to own every terminal.

## Key concepts

- Desktop supervisor: `swe-mux`; window/tray/login-startup owner.
- Managed daemon: separate `muxd` child launched with a desktop control secret.
- Hide: close/minimize removes the window from desktop presentation without daemon mutation.
- Quit: explicit tray action that confirms live terminals and stops the managed daemon
  (shutdown `mode=quit`; with the PTY supervisor this also reaps every supervised session, so
  the end state matches the in-process mode).
- Restart daemon (keep sessions): tray action shown only when `pty_supervisor_enabled`,
  which is the default, so it is shown almost always. The gate is the *setting*, not
  evidence a supervisor attached: a daemon whose supervisor failed to spawn still shows
  the item, and `POST /api/daemon/restart` refuses it with 409 `supervisor_not_attached`. Sends
  shutdown `mode=restart` (the daemon detaches from the PTY supervisor without reaping), waits
  for the old daemon to exit, and starts a fresh one, which reattaches to the still-running
  sessions. This is the session-preserving "reload with my changes" path.

## Operations

- A desktop-owned monitor follows daemon replacements, automatically relaunches confirmed crashes, and conditionally replaces persistent hangs.
  Process identity, protected-session authority, startup, manual actions, planned handoffs, redeploys, and retry limits are governed by `daemon-resilience.md`.

- One instance exists per resolved config path. A second visible launch signals the existing
  instance to restore/focus; a duplicate hidden login launch exits silently.
  A second launch carrying a `swe-mux://` link also hands the link to the running window, and a
  launch with a link is always visible (§ Session links).
  The second launch calls `AllowSetForegroundWindow(ASFW_ANY)` before signalling, because Windows
  gives foreground rights to the process the user just started rather than to the running
  instance, which would otherwise only flash in the taskbar.
- Startup probes `/api/health`. A healthy daemon is reused; otherwise the tray starts a
  consoleless child. **A daemon that answers 503 is starting, not healthy**: the daemon binds
  its listeners before it builds its runtime, so a bound port is no longer evidence of a usable
  daemon, and every probe here reads readiness (`ok is True`) rather than reachability. The
  in-progress phase is in the 503 body, and the daemon writes each phase transition to
  `<data_dir>/lifecycle.log` itself. The daemon is spawned via
  `popen_outside_job` (breakaway from any inherited Job object) so a tray relaunched from
  inside a session cannot hand the daemon that session's kill-on-close Job; the tray also
  checks `process_in_job()` at startup and records a warning in the lifecycle ledger.
- **A daemon that is still starting has not failed.** Only a spawned child that *exits* is a
  startup failure, and it ends the wait immediately; uptime is never evidence against it. The
  health wait is budgeted at `DAEMON_HEALTH_TIMEOUT_SECONDS` (300s) because a daemon's runtime
  is not ready the moment its port is, and a start whose page cache was just flushed
  by a redeploy takes multiples of a warm one. Exhausting the budget with the child alive is
  not fatal either: the tray, the window and the activation signal all come up, and the window
  loads once health finally arrives (`load_when_healthy`). The tray exits only when there is
  genuinely nothing to show. A 30-second budget and a fatal verdict on expiry previously killed
  the tray during ordinary post-redeploy starts, leaving a healthy daemon with no shell
  attached and requiring a manual relaunch.
- The tray-menu restart waits `DAEMON_RESTART_WAIT_SECONDS` (30s) instead, because pystray runs
  a menu action on its message thread and a long wait there freezes the tray, and because that
  path has nothing to wait for: the window already exists and its SPA reconnects to the
  returning daemon by itself.
- Health waits are recorded in `<data_dir>/lifecycle.log`: how long the daemon took to answer,
  or that it is still starting, or that it exited before answering.
- The daemon's console output redirects to `<data_dir>/desktop-daemon.log` (rotated to `.1`
  at each spawn; it is a crash catcher — structured logs live in the rotating
  `<data_dir>/daemon.log` / `access.log`). The tray watches the daemon child and appends its
  exit code to `<data_dir>/lifecycle.log`, the only record an externally-killed daemon leaves.
- Daemon-owned maintenance commands (Git, Tailscale, usage/account probes, hooks, profile
  discovery, forced cleanup, and SAPI) use Windows no-window process creation. Interactive
  shells and agents remain attached only through ConPTY; background work never flashes a console.
- WebView2 uses persistent `<data_dir>/webview` storage and enables text selection. External
  links continue in the system browser.
- Production WebView2 runs with browser accelerator keys disabled by pywebview, so desktop-only
  bindings such as `Ctrl+Tab` reach the SPA. An ordinary Chrome/Edge tab keeps those browser
  shortcuts instead; the same saved mapping is harmless there because the page never receives
  the chord.
- Window close is cancelled and hidden. Minimize hides after the native transition. Tray Open
  shows/restores the same window; Open in browser preserves the ordinary browser surface.
- Normal window bounds and maximized state persist in
  `<data_dir>/desktop-window-state.json`, outside the replaceable application bundle.
  Move and resize events are debounced and atomically saved; minimized and hidden presentation
  are never persisted. Relaunch, redeploy, rollback, and login startup therefore restore the same
  usable geometry, while a missing or invalid state uses the centered 1440 x 920 default.
  An in-app redeploy separately samples whether any desktop app window is visible immediately before the stop, then relaunches the successful or rolled-back bundle with that same visible or tray-hidden presentation.
  Direct script invocations retain explicit `--hidden` behavior and otherwise launch visibly; `--restore-visibility` is reserved for callers that need the sampled presentation.
  Saved bounds are fitted to the current monitor working areas before window creation, so removing
  a monitor or reducing its resolution cannot restore the title bar off-screen.
- Start with Windows writes the exact current executable/config command to the current-user Run
  key. No machine-wide installation or elevation is required.
  **It reads two mechanisms and writes one**, since 2026-08-30. `shortcuts.py` puts a `.lnk` in
  `shell:startup` for `swemux install-shortcut --startup`, for Settings, and for the first-run
  offer, and Windows honours that exactly as it honours the Run value - so a menu item that
  consulted only the registry showed "off" beside a swe-mux that demonstrably did start at
  sign-in, and ticking it on left two entries racing to launch one single-instance app.
  `startup_enabled` is now true if *either* is present and turning it off clears both;
  turning it on still writes the Run value, because that is the one this menu owns.
- Desktop integration is a step in the shared resumable onboarding sequence (`first-run.md`).
  It detects Start Menu and desktop shortcuts plus either startup registration mechanism, independently of install type.
  The native shell does not launch a competing first-run shortcut prompt.
  Start Menu is suggested for a wheel install; desktop and sign-in shortcuts are separate explicit choices.
  The Windows installer creates Start Menu, defaults sign-in startup on, and leaves the desktop shortcut unchecked.
- Tray Quit uses a native topmost Windows confirmation owned by the desktop supervisor, not the
  WebView. Confirmation therefore works identically while the window is visible, minimized, or
  hidden. Confirmed Quit reports the live terminal count, requests authenticated graceful
  shutdown, stops the tray, and destroys the window. A desktop crash or forced window-process
  exit leaves the daemon running for recovery.

## WebView2 permissions, and seeing into the shell at all

**pywebview's WebView2 backend answers no permission request.**
In pywebview 6.2.1 the only platform file that mentions permissions is `platforms/qt.py`; `platforms/edgechromium.py`, the backend this app uses, never subscribes to `CoreWebView2.PermissionRequested`, although the interop assembly shipped beside it exposes the event.
Every permission the app is asked about is therefore decided by whatever the installed runtime does with an unhandled request.
The gap is upstream, but pywebview is a dependency here rather than something to patch in place, so `src/swe_mux/desktop_permissions.py` closes it on our side.

**This is hardening, not a repair, and the difference was measured rather than assumed.**
On WebView2 152.0.4191.53 an unhandled `getUserMedia` from a loopback origin **succeeds** silently, and the shell's profile at `<data_dir>/webview` already carried an explicit microphone allow for the daemon's origin.
The microphone was not broken by permissions and the desktop shell's `talk:error` was a client-side voice-status latch (`voice.md`).
What remains worth fixing is that the behaviour is undocumented, is not ours, and has no scope: whatever the runtime allows, it allows to whatever origin the embedded browser is pointed at, and persists it.

- **`PermissionRequested`, not `SetPermissionStateAsync`.**
  The event has existed since WebView2's first GA runtime, so nothing in the wild is too old for it; it carries the requesting document's URI, which is what makes the origin scope an enforced check rather than a claim made once at startup; and with `SavesInProfile = false` it writes no permission state into the user data folder at all.
  `CoreWebView2Profile.SetPermissionStateAsync` needs runtime 1.0.2210.55 or newer and persists a grant that outlives the code which decided it.
- **Microphone only, and only for the daemon's own origin.**
  A microphone request from any other origin is **denied** rather than left alone, because on the runtime above "left alone" means "granted"; declaring a scope and then falling through to the default is not a scope.
  Camera is deliberately not granted - swe-mux has no camera feature - and every kind other than the microphone is left at `State.Default`, which is unchanged behaviour.
- **Nothing touches WebView2 off the UI thread.**
  `CoreWebView2` is thread affine, and reading it from the installer thread does not merely fail: measured 2026-08-29, it wedged the process, and because pythonnet holds the GIL across that call it froze every other Python thread including the watchdog meant to catch it, leaving a "not responding" window.
  The poll follows only Python attributes; readiness and subscription happen together in one `Form.Invoke`.
- **The outcome is published into the page** as a frozen `window.__swemuxDesktopMedia`, via `ExecuteScriptAsync` (never `evaluate_js`, which is gated on pywebview's ready event and blocks its caller for up to 20s during startup).
  A state file in the data dir was the alternative and is wrong: browser tabs that are not the shell would read it, and it would go stale the moment the shell stopped.
  Its five states are a diagnostic ladder - `pending`, `armed`, `granted`, `refused`, `unsupported` - and only `unsupported` means the grant itself failed.
  A runtime too old for the event reports `unsupported` with its own exception text; it never crashes the shell, because the shell's job is to put a window on screen.

**`SWE_MUX_WEBVIEW_DEBUG_PORT` is the only way to see a client-side failure in the shell.**
The window runs with `debug=False`: no console, no devtools, no network tab, and a request that never leaves the page leaves no trace in any log the daemon writes.
That is not hypothetical - it is why a `talk:error` whose whole cause was client side cost an afternoon.
Setting the variable to a port opens a Chromium remote-debugging (CDP) endpoint on loopback; unset, which is the default, opens nothing.
It is a real surface - anything that can reach the port can drive the page - so it is opt-in per launch and never persisted.

**The shell marker is also installed for every future document.**
`WebviewMicrophoneGrant` registers `document_shell_script()` once with `AddScriptToExecuteOnDocumentCreatedAsync`, before it subscribes to `PermissionRequested`, so it runs ahead of any page script in every document the window loads.
The navigation-time publish races the page: `hostProfile.ts` reads `window.__swemuxDesktopShell` once, early, and caches the answer, and after a renderer crash on 2026-09-24 the reloaded page asked for browser keybindings.
The script is guarded to the top frame, because WebView2 runs it in child frames too and a preview document is not the shell.

**Every WebView2 call is marshalled through one helper.**
`src/swe_mux/desktop_webview.py` holds the two rules both the permission grant and the renderer guard depend on: `await_webview_control` finds pywebview's control by following Python attributes only, and `on_ui_thread` runs work on the WinForms message loop and treats a form without a window handle as "not ready" rather than as safe to call inline.

## Renderer isolation and recovery

**What went wrong (2026-09-24).**
A preview document looped forever in its renderer (`processes-and-previews.md` § Preview contract has the bridge half).
The desktop app froze and the phone and a desktop browser did not, because in the desktop app that renderer was also the app's own.
Chromium puts a sandboxed iframe in its own process only when `IsolateSandboxedIframes` is on, and Edge's field-trial variations can leave it off in WebView2: measured against the live shell's own variations seed, the looping preview froze the app's page with the feature off and did not with it forced on, on the same runtime (153.0.4234.32).
WebView2 then killed the renderer for its memory and left its built-in error page, the tray could not reach the page at all, and a daemon restart could not help because the daemon was healthy.
Reloading by hand put the same Preview back on screen, because the Project's layout is shared across devices, and froze it again.

Three independent layers now hold, each covering what the others cannot:

- **Isolation.**
  `configure_webview_isolation` sets `WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS` to include `--enable-features=IsolateSandboxedIframes` in the shell's own environment before `webview.start()` creates the WebView2 environment, and records the applied value in `lifecycle.log` ("webview browser arguments: ...").
  WebView2 appends the variable to pywebview's arguments and merges every `--enable-features` list, so the addition removes nothing the operator or pywebview set, and a value that already enables the feature is kept as is.
  The value is the shell's alone: `_spawn_daemon` hands the daemon (and so every terminal) the operator's original value, or none.
  Preview iframes are sandboxed without `allow-same-origin`, so with the feature on they never share the app's renderer, and a runaway preview costs its own frame rather than the window.
- **Detection and recovery** (`src/swe_mux/desktop_renderer.py`, `RendererGuard`), armed on its own thread once the control exists ("renderer guard armed" in `lifecycle.log`).
  It watches the main-frame renderer two ways:
  - `CoreWebView2.ProcessFailed`: `RenderProcessExited` recovers at once; `RenderProcessUnresponsive`, which WebView2 raises only while input is pending, is acted on once it has persisted for `UNRESPONSIVE_GRACE_SECONDS` (15s); `FrameRenderProcessExited` (an isolated preview's renderer) is recorded and nothing more; `BrowserProcessExited` raises a native warning, since nothing short of reopening the shell recovers it.
  - A heartbeat: `ExecuteScriptAsync("0")` every `HEARTBEAT_SECONDS` (5s) on the UI thread.
    A dispatched probe that has not completed within `HANG_SECONDS` (30s) is a hung page whether or not anyone is clicking, which is what a window left open overnight needs.
    A probe the shell's own UI thread never dispatched is reported once and not acted on, because terminating the renderer cannot fix the shell's own thread.
    A tick later than `SUSPEND_GAP_SECONDS` (20s) is host sleep, not a hang, and restarts the measurement.
  A hung renderer is terminated (`terminate_renderers`, the browser process's `--type=renderer` children), because a navigation would queue behind the very script that never yields.
  The window is then navigated to `/app/?mux_recovered=<reason>` (`renderer_exited`, `renderer_hung`, `renderer_unresponsive`, or `operator_reload`), when the exit event arrives or after `EXIT_EVENT_WAIT_SECONDS` (5s) without one.
  Automatic recovery is budgeted to `MAX_RECOVERIES` (3) inside `RECOVERY_WINDOW_SECONDS` (600s); past that it stops, raises one native warning, and leaves WebView2's error page and its Refresh button in place, because a page that fails even in safe mode is not something another reload fixes.
- **Safe mode in the page.**
  `?mux_recovered` makes the frontend hold every Preview behind a "Load preview" placeholder and show a banner naming the reason (`processes-and-previews.md` § Preview contract), so the reload cannot restore the document that caused it.

**The tray can always reach the page.**
"Reload window (previews paused)" calls `RendererGuard.safe_reload()`: it terminates the renderer rather than asking a hung one to navigate, reloads with the `operator_reload` reason, is never refused by the recovery budget, and shows the window.

## Session links

A session link is `https://<host>/app/?session=<id>`, the form agents send (Telegram buttons accept only http(s), so it stays a web URL).
It names `/app/`, not `/`, because that is the installed app's manifest scope (`app_page.py`): on Android only an in-scope link opens in the installed app, and an older `/?session=<id>` link opens in the browser instead, where `/` redirects to the page with the query kept.
Opening one lands on that session, as the visible tab of its pane: in the installed PWA, in a browser, and on Windows in the desktop app when it is installed.
When the session no longer exists, the page falls back to its ordinary startup view and nothing is handed anywhere.

### Landing on the session (every client)

- **A followed link outranks the per-device focus memory.**
  `viewState.initialFocusedView` focuses the linked session on load where it used to restore the view the device remembered for that Project, which is why Android opened the right Project on the wrong tab.
- **A link is told apart from the app's own URL** (`sessionLinks.followedLink`).
  The app projects its focus into the URL with `replaceState` and always writes `project=` there, so a URL naming a session and no Project is a link however the page was reached.
  A URL that does name its Project counts as a link only on a fresh navigation (`PerformanceNavigationTiming.type === "navigate"`); a reload or a history step reads back what the tab itself wrote, and the remembered view (perhaps a note) still wins.
- **Android's open-window case needs nothing extra.**
  Android points an already-open PWA window at the link, which is a full navigation, so the page starts again and takes the same path as a cold launch.
- **The link is applied once focus has hydrated and the first sessions slice has arrived** (`sessionsLoaded` in `App.tsx`).
  "This session no longer exists" is then a real answer, never a fleet refresh that lost its sessions slice.
  Applying is `selectSession`, the same act as picking the session in the sidebar: focus, activate its pane's tab or open it as a tab.

### Handing a browser tab to the desktop app (Windows)

```text
browser tab ── POST /api/desktop/link-handoffs ──▶ daemon: same machine? handler installed?
     │  attempt + swe-mux://open?session=&handoff=
     ├── location.assign(swe-mux://...) ──▶ Windows ──▶ swe-mux.exe --open-link <url>
     │                                                    ├─ running: mailbox + activation event
     │                                                    └─ cold: window opens at /app/?session=&handoff=
     │                                       desktop page ── POST .../{handoff}/opened ──▶ daemon
     └── polls GET .../{handoff} ── opened ──▶ window.close()
```

- **The desktop app registers a per-user `swe-mux://` link type on every start** (`desktop_links.register_link_protocol`, `HKCU\Software\Classes\swe-mux`).
  Every start, because the registration must name the executable and config that would answer it, and a redeploy, update or move changes that; the command mirrors `startup_command`'s executable choice and passes `--config` so the launch reaches the same single instance.
  It writes only when the value differs and never fails the start.
  The installer never writes it; its uninstaller removes it only when it names the install directory, by the same rule as the login value (§ The Windows installer).
- **The daemon decides whether a tab should try at all**, because only it can see where the tab is.
  `POST /api/desktop/link-handoffs` answers `attempt: false` off Windows (`unsupported`), for a browser that is not this machine (`other_device`), and when no registered handler names an executable that exists (`not_installed`).
  "This machine" is a loopback peer or one of the host's own interface addresses, read from the forwarded client when the direct peer is a local proxy (`network_usage.request_peer`): this PC opening the Tailscale URL arrives as its own tailnet address (measured 2026-11-08), a phone or another PC as its own.
  That check is what keeps a tab on another device from launching a link nothing there answers - a browser may replace the page with an error for an unhandled scheme (Firefox does for a top-level navigation), the one way this could leave a dead page.
- **Only a Windows browser tab a link just opened asks** (`sessionLinks.desktopHandoffEligible`): never the desktop app's own page, an installed PWA window, a mobile client, a reload, or a session that does not exist.
- **The tab is the full web UI on the linked session throughout.**
  It closes only when the desktop page reports it took the link; it stays when the daemon says not to try, when the browser's "Open swe-mux?" prompt is cancelled, when nothing reports within 90 s, when the hand-off is unknown, or as soon as the person clicks or types in it.
  A tab a script may not close (one with history behind it) shows "Opened in the swe-mux desktop app" instead.
- **A second launch hands the link over through a mailbox**, `<data_dir>/desktop-links/`, one atomically renamed JSON file per link, written before the existing activation event is set.
  The running shell drains it oldest first on activation; entries older than 120 s, malformed, or past 16 are dropped and counted in `lifecycle.log`, so a window that recovers minutes later does not jump to a stale link.
  The file name is the drain order: a microsecond stamp that is strictly increasing within one process (`_link_stamp_us`), because a wall clock at Windows' default 15.625 ms resolution stamps two posts in one tick alike and would leave their order to the random suffix.
- **The running window takes the link without reloading.**
  `deliver_link` posts `delivery_script` with `ExecuteScriptAsync` on the UI thread (not `evaluate_js`, for the reasons § WebView2 permissions gives) and waits at most 5 s for it to run, so a wedged UI thread cannot take the activation loop with it.
  The script calls `window.__swemuxOpenSessionLink`, installed in `main.tsx` before the first render; a document without it (WebView2's error page, `about:blank`) navigates to the link's page URL instead, and so does the shell itself when there is no WebView2 control to script.
- **A cold launch opens the window at `/app/?session=<id>&handoff=<id>`**, and `load_when_healthy` loads the same URL for a daemon that was slow to answer.
  The page strips the single-use `handoff` from the address bar before rendering, applies the link like any other, and reports the hand-off whether or not the session exists - either way the desktop window has it.
- **Hand-offs live in memory only** (`LinkHandoffRegistry`, 600 s, 64 entries): a daemon restart forgets them, and the tab treats an unknown hand-off as one that never opened.

### Diagnosing a link

- `lifecycle.log`: "registered the swe-mux:// link type", "desktop link handed to the running shell", "desktop shell opening on link", "desktop link delivered ... via=script|queued|navigate", "desktop link mailbox dropped", "desktop link ignored".
- `daemon.log`: "desktop link handoff started|not attempted (link_reason)|opened (link_found)|expired unopened", each carrying `link_session` and `link_handoff`, which correlate with the shell's lines.
- The browser console: `[session-link]` lines for each decision the page made.

## Security boundary

- **A `swe-mux://` link is untrusted input.** Any web page can launch the scheme.
  A link is reduced to a session id and an optional hand-off id, each matched against a closed pattern, and refused whole if either is malformed; nothing else in it is read, the page re-validates both, and the delivery script JSON-encodes them.
  The worst a hostile link can do is bring the window forward onto a session that already exists, and an unreadable one is logged by length only.
  A hand-off id is 192 random bits and the only authority a report needs, because the most a forged report could do is close the browser tab that asked.

- **The packaged app makes one outbound request of its own, and it is still not an
  updater.** The daemon's daily release check (`update_check.py`, `design/interfaces.md`,
  and the outbound bullet in `remote-access.md`) runs in the frozen build exactly as it
  does from source, carries nothing that identifies the machine, and is off entirely under
  `update_check_enabled`. It **detects and presents**; it downloads nothing, verifies no
  hash, and touches no bundle.
  The **updater** (`update_install.py`, `POST /api/update/install`, `swemux update --install`)
  is the deliberate half and is a separate act in every sense: it runs only on an explicit
  press carrying `X-Mux-User-Gesture: update-install`, and only when that press *names the
  version it means*, so a manifest that moved between the banner and the button is refused
  rather than silently installed. Nothing about the passive check changed; the banner's
  **Update** button opens a dialog that asks `POST /api/update/plan` what the press would do
  - which mode, whether the operator's sessions survive and how many there are, how much of
  the bundle is rewritten - and only the press inside that dialog starts anything.
  **What the updater downloads is verified before it is staged, and the check is the point
  of the manifest's hashes.** The artifact's SHA-256 is computed over the bytes as they
  arrive, the file is written under a `.part` name, and only a matching digest promotes it
  to a name the swap can see - so a partial, corrupted, or substituted download is never a
  file the staged swap can find. A hash comes from the *manifest* only: the GitHub
  Releases fallback publishes none, so a release discovered that way can be announced and
  can never be installed.
- **The updater never replaces the PTY supervisor behind the operator's back, and the ask
  is explicit.** The swap preserves sessions only because the supervisor outlives it, and
  refreshing `swe-mux-supervisor/` reaps every live session (see the supervisor rules in
  the root `CLAUDE.md`). So each bundle declares the supervisor protocol its daemon speaks
  in `bundle.json` (`bundle_metadata.py`, written by `build_desktop.describe_bundle`), the
  running supervisor declares its own in `<data_dir>/supervisor.json`, and a difference
  means the release needs **replace mode**: the install is refused with
  `supervisor_update_required` and `consent: "supervisor_update"`, the plan says so before
  a byte is downloaded (the release's `.bundle.json` sidecar is what makes that possible),
  and only a request carrying `accept_supervisor_update: true` proceeds - stopping with quit
  intent, so every session ends, and swapping the supervisor bundle the archive carries as
  well as the app. The dialog's affirmative button is labelled with that consequence and
  names the live session count; the CLI flag is `--accept-supervisor-update`. Consent is
  permission rather than instruction: a release that can be installed around the sessions
  is, whatever the flag says. The same gate covers a supervisor running from inside the app
  bundle (`supervisor_in_bundle`, the `--supervisor-child` fallback the rename would kill)
  and an install with no supervisor at all.
  Three details are load-bearing. It compares the **protocol**, not a source hash:
  `build_desktop.supervisor_source_hash()` mixes in the *build machine's* pywinpty/psutil/
  PyInstaller versions, so hashes never match across a release and comparing them would
  refuse every update forever. It compares with `!=` rather than `>`, because the
  supervisor's `hello` refuses any mismatch and a downgrade strands the fleet exactly as a
  bump does. And an archive whose metadata is **missing or unreadable** is refused too -
  "cannot tell whether this reaps your sessions" is not a case to guess at, and it is
  precisely what an archive built before this contract looks like.
- **A newer supervisor that keeps the protocol is offered, never imposed**
  (`development/archive/DAEMON_LOAD_ISOLATION.md` item 16). The protocol deliberately does not move
  for a compatible supervisor improvement, so on its own the gate above would never deliver
  one to an installed copy. So each bundle also states `supervisor_revision`
  (`supervisor.SUPERVISOR_REVISION`) and the running supervisor writes its own into
  `supervisor.json`. A higher incoming revision with the same protocol leaves the plan at
  swap - the running supervisor keeps working, and the sessions with it - and sets
  `supervisor_update_available`. Taking it is a separate request word,
  `with_supervisor_update` (the dialog's unticked "Also update the PTY supervisor, ending
  every live session" box, or `--with-supervisor-update`), which implies consent and installs
  in replace mode. It is not folded into `accept_supervisor_update` on purpose: that word stays
  a permission, so a caller that always sends it never takes a reap a merely newer supervisor
  would cost. A running supervisor that predates the field reads as revision 0, so the first
  revision is offered to every existing install; an equal or older incoming revision offers
  nothing, because there is nothing to gain from it.
  The revision is a number rather than a hash for the same reason the protocol is, and it is
  kept honest by a pin rather than by discipline: `packaging/supervisor_revisions.json` maps
  each revision to `build_desktop.supervisor_content_digest()` - the closure's own bytes,
  line endings normalised and the revision line itself excluded - and
  `tests/test_supervisor_revision.py` fails when the closure changes without a bump, or when a
  bump reuses a pinned digest. `swemux doctor` reports a running supervisor older than the one
  its own bundle ships (`daemon.supervisor_revision`, a warning, never a failure).
- **The frontend overlay replaces the UI without replacing the application, and the three
  properties that make that sound are not optional.**
  `frontend_overlay.py` lets a hash-verified `static/` tree in the data directory be served
  in place of the bundled one, so a CSS or JS fix reaches a frozen app in seconds rather than
  through a bundle swap.
  It is the same pattern Expo/EAS Update and CodePush use for React Native and asar swapping
  uses for Electron, and it is sound rather than hacky because of exactly three things.
  **Verification** is a full SHA-256 pass over every listed file plus a closed rule for
  everything unlisted, recomputed at every daemon start (measured 2026-08-29: 101 files,
  23.05 MiB, 70-91 ms, against a start measured in tens of seconds).
  **A compatibility pin with two halves**, both compared for exact equality and both checked
  before anything is hashed.
  `requires_backend` is `swe_mux.__version__`, which gives one rule an operator can hold in
  their head: *an app update always supersedes an overlay.*
  `requires_api` is a digest over the daemon's whole route table - with the terminal
  gateway's browser routes and protocol version beside it, since a page talks to both
  processes (`terminal-gateway.md`) - and it is the half that
  actually catches the failure, because **`__version__` alone cannot**: this project's frozen
  app is rebuilt from a checkout that moves per commit while the version string moves per
  release, so a frontend built from master today and an app built from master last week both
  say "0.1.2" and disagree about which endpoints exist.
  The practical rule that follows: **package an overlay from the same checkout the running app
  was redeployed from.** If the backend has moved since, the overlay is refused with
  `api_mismatch` and a redeploy is the honest answer, because a backend change is not
  something an overlay can carry.
  **A revert** that flips one boolean in one small atomic file, moves and deletes nothing, and
  is reachable without the UI (`swemux ui-overlay revert`) because an overlay's own failure mode
  is a frontend that will not load.
  Two consequences worth stating outright.
  The pin is a claim by the **producer** (`packaging/build_frontend_overlay.py`), and the
  daemon never mints one for a payload that arrived without a manifest - a pin the consumer
  invented is not a pin, so an unmanifested tree is refused rather than adopted.
  And every failure resolves back to the bundled tree with a reason: a bad overlay costs a
  stale frontend and a `WARNING`, never a daemon that will not start, which matters because
  the daemon is what serves the endpoint that would fix it.
  Installing is loopback-only and carries `X-Mux-User-Gesture: frontend-overlay-install`;
  reverting deliberately is not loopback-only, because it is the safe direction.
  A URL source additionally **requires** the SHA-256 it must match - there is no manifest
  here to take one from, and an unverified download reaching the served tree would be an
  arbitrary-code-execution path into the application's own UI.
- `<data_dir>/desktop-control.token` is random, user-local control material.
- The token reaches the child only through `SWE_MUX_DESKTOP_CONTROL_TOKEN`.
- `/api/desktop/shutdown` is absent as authority for standalone daemons, rejects non-loopback
  peers, and uses constant-time comparison. The browser never receives the token.
- An already-running unmanaged daemon remains operational when the desktop shell exits; the
  shell never guesses a PID or broadens network shutdown authority.

## Packaging

- Runtime dependencies: **none to choose.** `pystray` and `pywebview` are base dependencies,
  marked `sys_platform == 'win32'`, since 2026-08-30. A plain `pip install swe-mux` or
  `uv tool install swe-mux` on Windows can run the tray, and `swe-mux` works on first launch
  with no network round trip and no terminal.
  This replaced the `desktop` extra and, with it, ROADMAP Phase 24's acquire-at-first-use
  closure (`desktop_wheels.py`, `generate_desktop_pins.py`, `desktop_runtime`'s store).
  **The extra was the defect, not the missing repair.** `[project.gui-scripts]` builds `swe-mux`
  into every install - including `uv tool install`, measured: PE subsystem 2 (GUI) against 3
  (CONSOLE) for the `[project.scripts]` launchers - so an install without the extra shipped a
  console-free launcher that died on `ImportError` before drawing anything, and both remedies it
  printed led back through a terminal (`uv sync --extra desktop` needs a checkout; the Settings
  acquire needs a running daemon, which needed `muxd` held open). A desktop app whose first run
  is a modal error and a console, over 2.4 MB of pure-Python wheels, is a packaging decision
  worth reversing rather than repairing.
  The empty `desktop` extra stays declared so `swe-mux[desktop]` keeps resolving for anyone who
  scripted it from the 0.1.x docs.
  What survives: `desktop_runtime.missing_shell_modules()` (a probe, not a store) and Settings →
  General → **Desktop integration**, which now reports importability with a runnable reinstall
  command and writes shortcuts - **including the `startup` slot**, which it could previously
  report and remove but never create (`routes/desktop_integration.py`).
  `wheel_closure._extract_sdist` also survives, unused by any current spec: the sdist capability
  was added for this closure's `proxy-tools`, and what is load-bearing about it is the refusal
  (**extract, never build**) rather than the caller.
- Build dependencies: `uv sync --extra voice-local --group package`.
  `--group package` is what brings the `g2p-model` group with it, and the build refuses without it
  (`build_desktop.REQUIRED_BUILD_GROUPS`).
- `voice-local` is optional at install time and mandatory at build time, and since 2026-08-29
  the reason is the inverse of what it was.
  **The bundle no longer ships the on-device speech closure at all** (ROADMAP Phase 21
  Workstream D): 277.1 MiB of spaCy, thinc, blis, CTranslate2, onnxruntime, tokenizers, numpy,
  misaki and num2words left, taking the bundle from 400.6 MiB over 2937 files to 111.2 MiB over
  1497, and `swe_mux.voice_runtime` acquires it on an explicit press instead
  (`design/features/voice.md`).
  The extra is required now because **`verify_bundle_contents` proves an absence, and an absence
  is vacuous in an environment that never had the thing**: a build without the extra would pass
  while telling you nothing about whether the excludes work.
  `build_desktop.voice_closure_top_levels()` also reads those distributions' installed metadata
  to *build* the spec's excludes list, so a build without them excludes too little and silently
  reships everything.
  `build_desktop.verify_build_extras_installed` refuses up front and `redeploy_desktop`'s
  preflight runs the same check before it stops the app.
- **Two things the base bundle carries for code it does not contain**, both asserted rather than
  assumed, and both invisible until first voice use if they go missing.
  `python3.dll` is Windows' stable-ABI forwarder: every `abi3` wheel in the acquired closure
  links against it by name, and PyInstaller collects it only when an `abi3` extension is in the
  analysis - which the acquired closure by definition is not.
  Measured on a frozen probe, its absence fails `tokenizers` with `DLL load failed`, naming
  neither the file nor the reason; `build_desktop.verify_stable_abi_forwarder` asserts it.
  The **whole standard library** is a hidden import for the same class of reason: excluding the
  closure hides its import graph from the analysis without making the graph go away, and the
  same probe failed on `platform`, then `ctypes`, then `json`, then `http.cookies` - one at a
  time, each revealed only by fixing the one before it.
  `tkinter` is the one deliberate exception, excluded outright because it drags 4.5 MB of
  Tcl/Tk data through `PIL.ImageTk` and the stdlib's own `turtle`, and no speech library
  reaches it.
- `packaging/build_desktop.py` builds the frontend in `.runtime/`, publishes hashed assets before
  `index.html`, generates the ICO, and runs PyInstaller. It never empties the live static tree;
  locked content-addressed stale assets may remain harmlessly until a later build.
- **The bundle carries exactly two data trees:** `src/swe_mux/static` and `src/swe_mux/assets`
  (`packaging/swe_mux.spec`). Anything a runtime feature has to *read* therefore belongs under
  `assets/`, and `.docs/` is not in the bundle at all. A feature that reads prose from a
  repository path works on a maintainer's machine and is silently absent in the frozen app,
  where its whole audience is. The configurator's guides live at
  `src/swe_mux/assets/configurator/` for this reason, and its test asserts every listed guide
  has a file (`configurator.md`).
- **`build_frontend` runs `vite build` directly, so npm's `postbuild` hook never fires and every
  step it performs has to be repeated explicitly.** Forgetting one is silent in the worst way: the
  bundle builds, the daemon starts and reports healthy, and the defect appears only in a browser.
  `test_the_desktop_frontend_build_repeats_every_postbuild_step` reads `frontend/package.json` and
  fails when a `postbuild` script has no counterpart here. (`prebuild` needs no such guard: this
  path runs `npm run check`, whose `precheck` performs those steps.)
- **Precompressed variants are dropped on publish and regenerated, never copied over.** Vite emits
  no `.gz`, so a publish that only copies leaves the previous build's compressed files beside the
  new source. The daemon prefers a `.gz` for any client sending `Accept-Encoding: gzip` - every
  browser - and `index.html.gz` names content-hashed assets, so a stale one serves an index whose
  every asset 404s: a blank screen on a bundle that reports itself healthy.
  Since 2026-08-28 there is a **second** producer, and the bundle is the one place both run:
  `build_support.precompress_static` regenerates missing or stale sidecars as a daemon startup
  phase, because the wheel and the sdist deliberately carry none (they were 35% of the download).
  It is not a replacement for the build-time step - a `npm run build` in a source checkout does
  not restart the daemon, so the stale sidecar above would live until something did - and the two
  cannot disagree about which files earn one
  (`test_desktop.py::test_the_python_and_node_precompressors_agree_on_the_rule`).
  This defect also defeats the asset-hash check in the repository's `CLAUDE.md`, because `curl`
  without `--compressed` is served the correct plain `index.html`. To check the file a browser
  actually receives, request it compressed:
  `curl -s --compressed http://127.0.0.1:8765/ | grep -o 'assets/index-[A-Za-z0-9_-]*\.js'`.
- `packaging/swe_mux.spec` emits windowed `dist/swe-mux/swe-mux.exe` and `_internal/`. The
  complete `onedir` folder is the distributable unit; the executable is not standalone. It is
  deliberately the *only* executable here: a second one (`swe-mux-action.exe`) used to root
  task terminals, and a live task then locked this directory against the redeploy swap.
- **The bundle's license posture is proven at build time, not asserted in prose.**
  `build_app_bundle` calls `verify_bundle_licenses`, which fails the build on three
  things: a forbidden GPL payload present by artifact name (PyAV's `av.libs`, the
  espeak-ng loader, `phonemizer`, an x264/x265/avcodec/espeak shared library); an
  allowlisted LGPL package that is *not* shipped as readable source under
  `_internal/<pkg>/`; and, through `verify_no_gpl_av`, PyAV re-entering at all. The
  check reads the built tree rather than package metadata because declared metadata is
  exactly what hid the original defect - PyAV declares BSD-3-Clause and links GPL
  x264/x265, sherpa-onnx declares Apache-2.0 and statically links espeak-ng.
- **The bundle's *membership* is proven at build time too, and separately from its licensing.**
  `build_app_bundle` calls `verify_bundle_contents` before `verify_bundle_licenses`.
  It compares the top-level package directories under `_internal/` against
  `build_desktop.EXPECTED_BUNDLE_PACKAGES` - 51 packages, 371 MB, measured 2026-08-29 from a
  build in exactly the closure CI uses - and fails on a difference in either direction.
  The reason it is a separate check is that the two ask different questions and the license
  gate provably cannot answer this one: `dist/swe-mux` as built 2026-08-27 carried 101 MB of
  `playwright/driver`, collected because PyInstaller followed the lazy `import playwright` in
  `preview_capture.py` and the package happened to be in that build venv, while
  `license_audit.py` states plainly that `preview-capture` does not ship.
  Playwright is Apache-2.0, so `verify_bundle_licenses` passed it.
  A hundred megabytes of files a user's machine has never seen is also the dominant cost of an
  update, so this is a size gate as much as a hygiene one (`../../development/ROADMAP.md`
  Phase 21).
  The **missing** direction matters for the opposite reason: a `collect_all` entry that stops
  collecting is invisible until the frozen app runs one feature, which is exactly why those
  entries are explicit in the first place.
  `*.dist-info` directories are excluded from the comparison because their names carry version
  numbers and a manifest containing them would be edited without ever being read.
  Two passengers are recorded in that manifest rather than removed: `mypy` with `mypyc`'s
  `librt` and `ast_serialize` (3.8 MB of compiled `.pyd`, arriving through the
  `pydantic.mypy` and `thinc.mypy` static-analysis plugins that nothing imports at runtime),
  and `setuptools`. Excluding them is a behaviour change that has to be proven against a
  running frozen app, which this gate should not smuggle in.
- **UPX is pinned off in `swe_mux.spec`, and the pin is the point.**
  It was `upx=True` while UPX has never been installed on any machine that builds this, so it
  was a no-op that only meant something on the day somebody installed the tool - at which point
  it would add a compression pass over the whole closure to every build *and* give every shipped
  binary a packer signature, which is one of the best-known antivirus heuristics. Antivirus
  scanning is already the dominant cost of a swe-mux update, so the upside was a smaller download
  and the downside was more of the exact thing that makes updates slow.
  `packaging/swe_mux_supervisor.spec` still says `upx=True` and is **deliberately not edited,
  including its comment**: that file is a member of `build_desktop.SUPERVISOR_SOURCES`, whose
  SHA-256 is taken over file *bytes*, so a pure comment invalidates the supervisor bundle exactly
  as a value change would - `supervisor_bundle_current()` would report the running bundle stale
  forever, `swemux doctor` would advise a rebuild, and that rebuild reaps every live session. Pin it
  in the same commit as the next deliberate supervisor rebuild, when the reap is paid for anyway.
- **PyAV is out of the dependency closure entirely, not just out of the bundle**
  (2026-08-27). `faster-whisper` hard-requires `av>=11` and nothing in swe-mux reaches it:
  the only import is `faster_whisper/audio.py`'s module-level `import av` for
  `decode_audio`, while `voice.py` hands validated raw PCM straight to `WhisperModel`.
  So the dependency is dropped rather than replaced, by a `[tool.uv]`
  `override-dependencies` entry whose marker no supported environment satisfies, and the
  import it existed for is satisfied by a stub.
  **That stub has one definition** - `src/swe_mux/av_stub.py` - reached by two entry
  points: `packaging/rthook_av_stub.py` (before any application import in the frozen app)
  and `voice.py` immediately before each of its `faster_whisper` imports. Keeping a second
  copy in the hook is what would drift, and the drift shows up as dictation that works in
  a source checkout and not in the shipped app. Any *use* of the stub raises; module
  dunders answer as ordinary missing attributes, because `repr()` of a module reads
  `__file__` and a stub that refused that turned every log line mentioning `av` into a
  RuntimeError from inside the stub.
  The override governs this project's resolution - `uv.lock`, `uv sync`, the bundle, the
  gate - and is *not* carried in the wheel's `Requires-Dist`, so a downstream
  `pip install swe-mux[voice-local]` resolves faster-whisper's own `av>=11`; swe-mux
  imports the real package on no path either way.
  That sentence was **unreachable until 2026-08-28**: the extra itself did not resolve, because
  it declared `en-core-web-sm` and that name is on no index
  (`../../development/DEPENDENCY_AUDIT_2026-08-28.md` § 4). Fixing the extra is what made the
  `av` residue real, which is the ordering to keep in mind when reading anything written about
  it before that date.
- **The spaCy G2P model is a dependency *group*, not an extra, and the bundle still collects it.**
  `en-core-web-sm` cannot be a published requirement at all - `[tool.uv.sources]` resolves it
  from a GitHub release and a `uv` source does not travel in a wheel - so it is declared in
  `g2p-model`, which PEP 735 never publishes. Two things have to name that group or the bundle
  and the audit stop describing each other: `license_audit.DISTRIBUTED_GROUPS` (it *is*
  redistributed, under `_internal/en_core_web_sm/`) and `build_desktop.REQUIRED_BUILD_GROUPS`
  (a build environment without it produces a bundle whose `collect_all` collected nothing, and
  `collect_all` on an absent package is silent). A wheel install has no bundled copy and
  downloads it at first use instead (`voice_models.SpacyModelStore`).
- **The optional Edge TTS client is external-only.**
  `voice-edge` is a source-install convenience extra and is not a member of
  `license_audit.DISTRIBUTED_EXTRAS`.
  `swe_mux.spec` excludes `edge_tts` even when the build environment installed that extra, and
  `verify_bundle_licenses` rejects `_internal/edge_tts/` as a distribution-boundary regression.
  The bundle carries only `assets/integrations/edge_tts_bridge.py`, which is swe-mux Apache code;
  the explicit Settings action asks the host's `uv` to install the pinned LGPL client directly
  from PyPI under `<data_dir>/integrations/edge-tts/current`, or the operator names a separate
  Python override.
  The managed environment is staged and bridge-verified before activation, so a failed install
  does not replace a working one and still does not make the client part of `dist/swe-mux`.
- **`pystray` is in the spec's `collect_all` loop for a licensing reason, not a packaging
  one.** It is LGPL. `collect_all` defaults to `include_py_files=True`, so it lands as plain
  source under `_internal/pystray/` instead of being frozen into the executable's archive,
  which is what lets a recipient substitute their own build and satisfies the LGPL relink
  condition that `THIRD-PARTY-NOTICES.md` promises. Removing the name is a build failure rather
  than a silent compliance regression. The metadata half of the same gate lives in
  `packaging/license_audit.py` and runs in the verification gate.
- **`num2words` carried the same obligation until 2026-08-29 and its obligation moved rather
  than lapsed.** It is LGPL and `misaki.en` imports it at module scope, but the bundle does not
  contain it any more: `swe_mux.voice_runtime` downloads its wheel from PyPI on an explicit
  press, so the bytes travel from the index to the user and what this project distributes is a
  URL and a hash. `verify_bundle_licenses` therefore cannot assert anything about it, and
  `voice_runtime._verify_relinkable` asserts the same property on the tree that is unpacked -
  that the copy which lands is readable `.py` source. `license_audit.ACQUIRED_AT_FIRST_USE` is
  what stops the generated notices telling a reader to look under `_internal/` for a package
  that is not there, and `build_desktop.verify_voice_closure_absent` fails the build if it ever
  ships again without this reasoning being revisited.
- `packaging/swe_mux_supervisor.spec` emits the dedicated PTY supervisor bundle
  `dist/swe-mux-supervisor/` — a separate artifact precisely so rebuilding `dist/swe-mux`
  never collides with a running supervisor's file image (Windows locks running
  executables). `build_desktop.py` rebuilds it only when the supervisor's small source
  closure changes (hash gate: a supervisor rebuild requires reaping sessions first anyway).
  Frozen daemons prefer this bundle; `--supervisor-child` remains the fallback when the
  bundle is absent, and `SWE_MUX_SUPERVISOR_EXE` overrides resolution in any mode.
- `packaging/redeploy_desktop.py` is the frozen update workflow (usable by an agent from
  inside a supervised session, or via `POST /api/daemon/redeploy` behind the UI's
  "Rebuild + redeploy app" menu entry): preflight (dedicated supervisor running; a
  legacy check for `swe-mux-action.exe` terminals left over from a pre-removal bundle, which
  nothing creates any more; and the **bundle-in-use gate** — `bundle_locks.py` names any
  foreign process anchoring `dist/swe-mux` by exe or cwd, because such a process survives
  everything the redeploy may stop (sessions descend from the supervisor) and dooms the
  swap after minutes of build: typically a dev server behind a Preview tab or a terminal
  whose cwd inherited into the bundle. The gate runs pre-build, again pre-stop, and in the
  endpoint as `409 bundle_in_use`; `--force`/`force=true` downgrades it to a warning),
  then a **staged** cycle — build frontend + app bundle
  into `dist/.staging` while the old app keeps serving, detach-stop the daemon and shell only
  after the build succeeded, swap (`dist/swe-mux` → `dist/swe-mux.prev`, staging in; renames
  retry through lock stragglers), relaunch; the fresh daemon reattaches every live session.
  The `swe-mux.prev` rename target is proven free before the app is stopped — a tree Windows
  only partially deleted (mapped exe/DLL images) otherwise blocks the swap after the daemon
  is already down; a stubborn leftover is moved aside to `swe-mux.prev.stale-*`.
  A failed build never touches the running app, and a new build that never reports healthy is
  rolled back to `swe-mux.prev` (failed bundle kept at `dist/swe-mux.failed`), so a remote
  client cannot be stranded.
  **Both renames run under the bundle-swap hold** (`swe_mux/bundle_swap.py`), because the window
  between them is not empty: live sessions keep launching `swe-mux.exe -m swe_mux.hook_client`
  on every hook, and those helpers are deliberately spared by the detach-stop.
  One caught mid-bootloader dies against a `_MEIPASS` that names a directory now called
  something else, which is a *lost* durable event rather than a deferred one - the spool it
  would have written is code it never reaches.
  The gate lives in `~/.mux/bin`, outside anything the swap renames, because by the time any
  code inside the bundle runs the process is already committed to that path.
  **The health wait reports progress rather than waiting in silence.** The successor daemon
  binds before its runtime is built and answers 503 naming the phase it is in, so `wait_healthy`
  logs each phase *change* to `redeploy.log` and, on expiry, says which phase the budget ran out
  in. Once-per-phase and not once-per-poll: the elapsed seconds in the line move continuously, so
  comparing rendered text would write two lines a second. Nothing here estimates a remaining
  time — phase durations vary by orders of magnitude across fleets, and a wrong number is acted
  on where an absent one is not. This is what the 300s→600s budget change of 2026-08-21 was
  really about: a healthy-but-slow deploy was indistinguishable from a hung one, and raising the
  ceiling only widened the window in which nobody could tell.
  **The terminal gateway is stopped last, and asked first** (`terminal-gateway.md`, "Restarts,
  redeploys and updates"). It runs the app's image as `swe-mux.exe --gateway-child`, so the
  rename cannot happen while it lives, but a detaching daemon leaves it carrying every terminal
  on purpose: the stop spares it from the shell's termination, ends it once nothing is left that
  could start another, and does so with `quit` over its own control port so its browsers are told
  to reconnect (`bundle_apply.stop_terminal_gateway`, over `gateway_discovery.stop_gateway`);
  only one still there after ten seconds is terminated, by pid and creation time. The bundle-in-use
  gate excludes it with every other `swe-mux.exe`, which is correct only because that stop exists.
  After the health wait the run reports which process carries the terminals
  (`report_terminal_transport`, up to 90 s for a gateway still starting, recorded as
  `terminal_transport` in `redeploy-result.json`) - reported and never judged, because a gateway
  that does not come up leaves every terminal on the daemon, and rolling a healthy app back over
  that would make a degraded run an outage. `--skip-build` renames nothing and leaves the
  gateway running for the successor to adopt.
  The UI endpoint invokes the script with `--restore-visibility`, so every relaunch path uses the presentation captured immediately before the old shell is stopped.
  The endpoint validates source checkout + `uv`, requires the
  attached supervisor (or `force`), and is single-flight via `<data_dir>/redeploy.lock` with
  output in `<data_dir>/redeploy.log`.
  The lock names the *script* process and is never removed on exit, so a crash releases it and
  nothing has to clean it up: the process is the authority.
  **It names the process's start time as well as its pid, and that is load-bearing.**
  A pid is not an identity on Windows - numbers are recycled aggressively - so a bare liveness
  check made a *successful* redeploy's lock read as live forever once something unrelated
  inherited the number. Measured on the primary host: a run that completed at 18:35 on
  2026-08-23 left pid 50760, which by the next morning was an `svchost`, and every redeploy in
  between was refused with "a redeploy is already running". Nothing surfaced it, because a
  refusal is a clean exit-2 abort rather than a failure - the operator simply sees a redeploy
  that never happens. Same pid with a different start is a different process
  (`bundle_locks.REDEPLOY_LOCK_NAME`, one rule shared by both readers).
  The identity is deliberately *not* also checked against the process's command line, though
  that would have caught this one: a `cmdline()` read can be slow or refused on Windows, and a
  false negative there starts a second redeploy racing the first for the same staging tree,
  which is worse than the failure being fixed and is the exact thing single-flight exists to
  prevent.
  A lock written by an older bundle carries only a pid and falls back to plain liveness, so the
  upgrade that introduces the stamp cannot decide an in-flight redeploy has stopped; exactly one
  such lock can exist per machine and a stale one is cleared by hand, once.
  A run started straight from a terminal claims the same lock itself (`--lock-held` tells the
  script the endpoint already did), which makes a CLI redeploy single-flight too and makes it
  visible to `GET /api/daemon/redeploy` exactly like a UI one.
  Every run records a machine-readable outcome in `<data_dir>/redeploy-result.json`
  (`succeeded` / `rolled_back` / `build_failed` / `swap_failed` / `unhealthy` / `refused` /
  `failed`, plus a detail sentence and a log tail), written whole via a temp file because the
  successor daemon reads it while starting up.
  The successor serves it as `last_result`, which is what lets the reconnecting UI say that a
  rollback happened: the app comes back looking entirely normal, so otherwise nothing would tell
  the operator their change never shipped.
  A run that dies before it records anything is reported as `failed`, never as the run before it:
  the lock is written as a run starts and never removed, so one newer than the last record belongs
  to a run that left none (`routes/system.py`, `_unrecorded_redeploy`).
- **The updater is that same swap with a download where the build was**, and the swap has
  exactly one implementation: `src/swe_mux/bundle_apply.py`, which
  `packaging/redeploy_desktop.py` calls after its PyInstaller build and which the frozen
  console client runs as `swemux update-apply` after the daemon's download. Every step -
  the bundle-holder gate, the stop, the renames under the bundle-swap hold, the health wait,
  the rollback to `<name>.prev`, the `redeploy-result.json` record - is the same code and
  carries the same guarantees whichever process runs it. Two things follow from the reuse
  being real rather than described: a failed download or a rejected archive leaves the
  running app completely untouched, because the refusal happens before anything stops; and
  the applier re-checks the SHA-256 itself, because it is separately invocable with any path
  a person can type (`redeploy_desktop.py --from-archive <zip> [--archive-sha256 <hex>]
  [--replace-supervisor]`) and a guarantee that only holds when the right caller invoked
  you is not one. The build-extras preflight is skipped for an archive install: the
  released bundle already satisfies the LGPL relink obligation that check protects, and
  requiring a local build environment would refuse exactly the install that needs none.
- **The applier runs from a copy of the console client under the data directory, and the
  copy comes out of the archive.** The app bundle cannot rename the directory it is running
  from, and the supervisor is deliberately never touched, so the swap has to run from a
  process outside every tree it renames. The release archive carries `swe-mux-cli/`
  (below); `UpdateInstaller._prepare_applier` extracts it into
  `<data_dir>/updates/applier-<id>/` and `redeploy_launch.spawn_applier` starts
  `swemux update-apply` from there with the data directory as its cwd. The applier is
  therefore always the release being installed and never a stale copy; an archive from
  before the client was carried falls back to the client installed beside the app; and only
  when neither exists is the install refused (`no_applier`). This is what replaced the
  checkout-and-`uv` requirement: since 2026-09-05 an installer or portable install updates
  itself with one press, and the checkout is what a *rebuild* needs, not an update.
  The applier loads the operator's real config before it does anything, so its bundle carries
  every asset that validating a config reads: the message catalogs and the keymap presets.
  A config it cannot load is recorded as `failed` in the cwd the daemon gave it.
  `packaging/verify_update_cycle.py` updates the current public release with the new build before
  `release.yml` publishes anything, on a runner only: the swap stops every `swe-mux.exe` on the
  machine, whichever install it belongs to.
- **The three frozen shapes swap identically, and only the aftermath differs.**
  `update_install.detect_install_kind` reports `managed` as `checkout` (the bundle sits in
  a source checkout's `dist/`), `installer` (the Windows installer registered this install
  root - read from its `AppId` uninstall key, `install_location.installer_registration`),
  or `portable`. After an installer install's swap reports healthy, the applier writes the
  new `DisplayVersion` and `DisplayName` into that entry
  (`install_location.record_installed_version`), so Add/Remove Programs and the
  installer's own "upgrading from" page keep saying the truth; the `.iss` clears the
  updater's `.prev`/`.failed`/`.staging` slots on its own upgrade and uninstall for the
  same reason. Nothing else branches on the shape.
- **Installing a release writes the files that changed and hard-links the rest**, which is
  where an update's minutes went. The cost was never the download or the compilation; it was
  Windows image-scanning a tree of files the machine had never seen, and it is the measured
  reason `APP_HEALTH_TIMEOUT_SECONDS` is 600 rather than 300. A hard-linked file is the same
  filesystem object the scanner already has a verdict for, so the quantity being minimized is
  **files touched** and not bytes transferred - those pull in different directions and only
  the first collects the saving. Measured 2026-08-29 over two real consecutive builds of this
  project, an interval that included a frontend rebuild *and* the eviction of 101 MB of
  `playwright/driver`: 2874 of 2937 files and 92.3% of 420 MB were byte-identical, leaving 63
  files and 32.4 MB to write, 25.1 MB of which is `swe-mux.exe` itself.
  A file is reused only when its SHA-256 equals the one the incoming manifest publishes for
  that path, so the staged tree is byte-for-byte the release by construction; nothing keys off
  a version, a timestamp or a filename. The whole-archive SHA-256 is untouched and still the
  root of all of it, because the manifest is a member of the archive that hash covers - this
  adds one hash-verified document under an existing trust boundary rather than a new one.
  And every refusal inside it is "extract the whole archive instead" rather than "do not
  install", so a release from before the manifest existed, an unreadable installed bundle, a
  manifest that disagrees with its archive, or a filesystem without hard links costs the
  saving and never the update (`../../technical/backend/packages/daemon-runtime.md`,
  `../../development/ROADMAP.md` Phase 21 Workstream B).
- **The per-file manifest is published twice from one set of bytes.** `files.json` is the
  release archive's first member, so the swap reads it out of the single file it was handed
  and under the digest it already checked; and `swe-mux-<version>-<platform>-<arch>.files.json`
  sits beside the archive as its own artifact, so the daemon can plan the delta - and tell the
  operator whether this update rewrites 32 MB or 420 MB - *before* committing to the download.
  The sidecar needs no step in `release.yml`: `github-release` uploads `dist/*` and
  `update-manifest` enumerates the same directory, so it lands in `version.json` with a real
  SHA-256 by construction. The daemon's plan is advisory and nothing branches on it; the swap
  recomputes it authoritatively from the archive's own copy.
- **Every built bundle describes itself in `bundle.json`** at its root (schema, version,
  `supervisor_protocol`, platform, build stamp), written by `build_desktop.describe_bundle`
  after the license verification. Every bundle, not only released ones: the updater refuses
  an archive it cannot interrogate, so a bundle built without it is one nobody can update
  to - and a staged redeploy's tree becomes the next `dist/swe-mux`.
- **The release artifact's *name* is a contract**, because the manifest says only what an
  artifact is called, where it is, and what it hashes to - the updater has to recognize its
  own platform's bundle by name alone. `swe-mux-<version>-<platform>-<arch>.zip` on Windows
  (`.tar.gz` elsewhere), containing a top-level `swe-mux/` directory and, since 2026-09-05,
  its two siblings `swe-mux-supervisor/` and `swe-mux-cli/` - the same three directories
  `dist/` and the installer's `{app}` hold. The siblings are optional to every reader
  (`bundle_archive.ARCHIVE_ROOTS`), so an older archive installs as it always did; the
  client is what the updater runs the swap from, and the supervisor is installed only in
  replace mode, with consent. `packaging/package_desktop_release.py` is its only writer and
  derives the name from `update_install.release_archive_name`, so the two halves cannot
  drift into a release no installed copy can find; it prints the SHA-256 the manifest step
  needs. A release that publishes nothing matching the name is reported as "no desktop
  bundle for this platform" rather than guessed at.
- **The bundle's own `bundle.json` is published beside the archive too**, as
  `swe-mux-<version>-<platform>-<arch>.bundle.json` (`release_bundle_metadata_name`),
  hashed into `version.json` like every other artifact by the same directory enumeration.
  A few hundred bytes, read by `POST /api/update/plan` so the confirm dialog can say
  *before* a several-hundred-megabyte download whether this release replaces the PTY
  supervisor. The copy inside the archive stays authoritative: the install re-reads it out
  of the verified download and refuses on the same terms. A release without the sidecar
  plans as "decided after download".
- **A release carries two desktop artifacts, and they answer different questions.** The
  portable archive above is what the *in-app updater* downloads and hands to the staged
  swap; `swe-mux-<version>-<platform>-<arch>-setup.exe` is the Windows installer, and it is
  the only artifact usable by someone who does not already have Python.
  `update_install.release_installer_name` names it and answers `None` off Windows rather
  than inventing a name no release will carry. The two names are deliberately unable to
  collide under any version string, because the updater looks its own artifact up by
  *exact* name.
- **The container a release archive is in comes from its name, and the reader honours both.**
  `_ARCHIVE_SUFFIX` has always said `.zip` on Windows and `.tar.gz` on macOS and Linux;
  until 2026-08-28 `bundle_archive.py` could open only zips, so the POSIX half was a promise
  no reader could keep and the first POSIX desktop release would have been announced and then
  refused at install. Closed by teaching the reader, not by pointing POSIX at `.zip`: a zip
  cannot carry what a POSIX bundle needs, because `ZipFile.extractall` does not restore the
  mode bits it stores and the extracted `swe-mux` binary would arrive without its executable
  bit. A tarball is extracted under `filter="data"` (the interpreter's own refusal of
  absolute paths, `..` escapes, links leaving the tree, and special files), with
  `validate_members` still running first and independently. Both formats now also bound the
  *uncompressed* size: `update_install`'s ceiling bounds the download, which for a gzip
  stream says nothing about what extracting it would write.

### The Windows installer

`packaging/installer/swe-mux.iss` (Inno Setup 6) compiled by `packaging/build_installer.py`.
It exists because a wheel cannot fix the gap it fixes: wheels have no post-install hook - PEP
427 deliberately dropped `bdist_wininst`'s shortcut machinery - so a `pip install` leaves a
person with no shortcut, no tray, and no idea where anything went.

- **It is per-user (`PrivilegesRequired=lowest`) and never elevates, and there is no
  override.** Every piece of state swe-mux owns is per-user already: the data directory, the
  `HKCU\...\Run` login registration, a loopback daemon under the signed-in account, and
  `automation.secrets.json`'s current-user DPAPI blobs. A per-machine install would put the
  bundles where a standard user cannot write - which is exactly the tree a staged swap
  renames - trading one elevation prompt now for an update path that needs one every time.
  `{autopf}` under `lowest` is `%LOCALAPPDATA%\Programs`.
- **The layout inside `{app}` is a contract with the running daemon.**
  `supervisor_client.dedicated_supervisor_exe()` resolves the supervisor as
  `<exe>\..\..\swe-mux-supervisor\swe-mux-supervisor.exe`, so the installer reproduces
  `dist/`'s shape exactly: `{app}\swe-mux\swe-mux.exe` beside
  `{app}\swe-mux-supervisor\swe-mux-supervisor.exe` and `{app}\swe-mux-cli\swemux.exe`.
  Flattening them into `{app}` resolves
  one directory too high and the daemon falls back to `--supervisor-child`, silently
  re-creating the file-lock collision the separate bundle exists to prevent.
  `install_location.FROZEN_SIBLING_BUNDLES` reads the same layout from the other end, so a
  launcher in any of the three describes the whole install rather than its own directory.
- **The command-line client is a third bundle, and it is what goes on `PATH`** (ROADMAP Phase
  23). `packaging/swe_mux_cli.spec` builds `dist/swe-mux-cli` carrying `swemux.exe` and
  `mux.exe` - `console=True`, from one Analysis, two `EXE()` entries into one `COLLECT`.
  Three decisions, each one a refutation of the obvious version:
  - **`{app}` itself could not be put on `PATH`.** `swe-mux.exe` is a GUI-subsystem process
    with no stdout and no stderr at all (which is why `desktop.redirect_gui_streams` exists),
    and `desktop.main` dispatches only `--daemon-child`, `--supervisor-child`,
    `--worker-child` (the daemon's worker process, `design/features/worker-process.md`) and two
    allowlisted `-m` modules. That would publish a window opener under a name someone types
    expecting a session table.
  - **The client could not live in the app bundle.** A `swemux` sitting in a task terminal is
    exactly where a CLI on `PATH` is used, and it would hold `{app}\swe-mux` open against the
    `[InstallDelete]` an upgrade runs and against the updater's staged swap - the hazard
    `swe_mux.spec`'s `# No second executable` comment records. Its own directory means the
    only tree a running client can lock is its own.
  - **The daemon is excluded from it by name, and the number is why.** The first build was
    **143 MiB**, carrying `ctranslate2`, `hf_xet`, `mypy`, `regex`, `setuptools`, `watchfiles`,
    `yaml` and `cryptography`, because `cli install-shortcut` imports `swe_mux.shortcuts`,
    which reaches `swe_mux.desktop` for `create_tray_image`, which imports `swe_mux.__main__`,
    which imports `swe_mux.server`. Excluding `swe_mux.desktop`, `swe_mux.__main__` and
    `swe_mux.server` makes it **28 MiB**: two 3.5 MB executables plus `psutil`, the one
    third-party package left (0.1 MB under `_internal/`). Cutting the chain is sound rather
    than a size trick -
    `shortcuts.ensure_icon` returns before that import for a frozen target and its import is
    already inside an `except Exception`. `build_desktop.verify_cli_bundle_contents` asserts
    the membership and `smoke_cli_bundle` runs the built launchers, so a reachable import the
    excludes turned into a `ModuleNotFoundError` fails the build.
  - **pywin32 came from the standard library, and the manifest is what found it.** This host
    collected `psutil` and `win32`; the GitHub runner collected `win32` **and**
    `pywin32_system32`, so the first CI run of the `installer-cycle` job went red while the
    build was correct here - the "the host is not the runner" shape again. The client never
    depended on pywin32: `logging.handlers` defines `NTEventLogHandler`, whose `__init__`
    imports `win32evtlogutil`, and PyInstaller follows an import inside a function body like
    any other. Excluding that pair removed the variance rather than describing it; declaring
    `pywin32_system32` would have pinned one runner's install layout into the manifest, the
    same mistake as a size floor measured on one host. Safe by construction, because CPython
    wraps that import in `try/except ImportError` - `import logging.handlers` needs nothing
    from pywin32, and constructing the handler without it prints a notice rather than raising.
    `psutil` is now the only third-party package in the bundle.

  The daemon entry (`swemuxd`/`muxd`) is deliberately **not** in it, and 143 MiB is the
  measurement of that too: `swe_mux.__main__` imports `swe_mux.server`, so a daemon launcher
  is the whole application a second time, beside an app bundle that already contains it and
  already runs it as `--daemon-child`. A `swemuxd` in a terminal would also be a long-lived
  process holding a tree the updater renames. `swemux` covers what a terminal actually needs -
  `ls`, `spawn`, `send`, `kill`, `reload-daemon`, `doctor`, `update`, `ui-overlay`, `resume`.
- **`swemux doctor` from the client answers about the client.** Three checks ask "can the
  daemon start here", and on a correct installer install they reported `install.imports`,
  `install.frontend` and `install.pty` as **critical failures**, each with a remedy telling the
  user to reinstall a package that was not broken. `InstallLocation.client_bundle` - decided by
  which executable is running, since the two bundles share a package, a version and a parent -
  turns those three into `unavailable` rows naming the app bundle beside it. `install.path`
  branches too: the frozen answer is "no scripts directory needs to be on PATH", which is right
  for the tray-launched app and would tell somebody whose `swemux` is not found that nothing is
  wrong.
- **An upgrade deletes the old bundles before writing the new ones** (`[InstallDelete]`), and
  keeps one `AppId`. A PyInstaller onedir tree is not additive: a dependency dropped between
  releases leaves an importable stale `.pyd` behind, and copying over the top produces a tree
  that is neither version. `CloseApplications=yes` lets Restart Manager close whatever holds a
  file under `{app}` first, because a running app locks its own `.exe`.
- **The Ready page states what an upgrade costs.** Replacing the bundles closes the PTY
  supervisor, and that ends every live terminal session - the deliberate out-of-band act the
  supervisor-update flow exists to make explicit. Restart Manager offers to close the
  processes; it does not say that. `UpdateReadyMemo` appends the warning only when a previous
  version is installed, so a fresh install is not warned about sessions it does not have.
- **The optional login task writes the tray's own registry value, not a second mechanism.**
  Same key and same value name as `desktop.RUN_KEY`/`RUN_VALUE`, and the `.iss` reproduces
  `desktop.startup_command()`'s `list2cmdline` quoting and argument order, because
  `startup_enabled` compares the value *exactly*. A Startup-folder shortcut would have been
  the easy alternative and is the wrong one: it autostarts the app while the tray's checkbox
  reports that nothing does. `tests/test_windows_installer.py` pins the reproduction against
  the Python side. The one case the two can disagree is a `MUX_DATA_DIR` written with a
  leading `~`, which the installer takes literally; the cost is a checkbox that reads off
  until it is clicked once, never a missing or duplicated registration.
- **The uninstaller removes that value only when it names `{app}`**, rather than using
  `uninsdeletevalue`: the tray can turn the toggle on after install, and one install's
  uninstaller must not strip another's login entry.
- **The `swe-mux://` link type follows the same rule**, and the installer never writes it: the
  app registers itself on every start (§ Session links), so the registration names whichever
  copy ran last. Uninstall deletes `HKCU\Software\Classes\swe-mux` only when its command names
  `{app}`; left behind, it would point every session link at a program that no longer exists.
- **The `PATH` edit is one directory in `HKCU\Environment\Path`, and it is opt-out.**
  `addtopath` is a `[Tasks]` entry, ticked by default unlike the two shortcut tasks: those
  create artifacts the user did not ask for, while this only makes an already-installed
  command answer to its own name - which is what `pip`, `pipx` and `uv tool` all do already,
  and closing that asymmetry is the Phase 23 exit criterion. Per-user, so it needs no
  elevation, matching the rest of the install. Four properties, each one a way this goes wrong
  and each guarded:
  - **Idempotent by refusal.** `Check: NeedsCliOnPath` returns False when the exact directory
    is present, and Inno skips a `[Registry]` entry whose Check is False - so repeated
    installs and every upgrade add nothing and the value cannot grow by one directory per
    release. The containment test is delimited at both ends, so a neighbouring
    `...\swe-mux-cli-old` is not read as a match.
  - **The existing value survives byte for byte, type included.** Verified against Inno's
    source rather than assumed: `RegQueryStringValue` returns REG_EXPAND_SZ data
    **unexpanded** (`Shared.CommonFunc.pas` - a `RegQueryValueEx` with no expansion step) and
    `RegWriteStringValue` queries the existing type and writes REG_EXPAND_SZ when it finds one
    (`Setup.ScriptFunc.pas`); the `[Registry]` entry carries `preservestringtype` for the same
    reason. Writing a REG_EXPAND_SZ `PATH` back as REG_SZ is the failure nobody notices - every
    `%VAR%` entry in it becomes literal text and those directories silently stop resolving for
    every program on the machine.
  - **Refused rather than truncated.** A composed value over 32767 characters is not written;
    it is logged, and shown as a dialog only when `WizardSilent()` is false, because
    `/VERYSILENT` is a supported install and a MsgBox there hangs forever.
  - **Uninstall removes exactly its own entry.** `RemoveCliDirFromPath` rebuilds the value
    entry by entry, dropping only the one equal to this `{app}`'s client directory, so a second
    swe-mux install and a hand-added neighbour both survive - and `First` rather than an
    empty-accumulator test keeps a leading or trailing empty entry (which `PATH` reads as the
    current directory) exactly where it was. `uninsdeletevalue` on `Path` would delete the
    user's entire `PATH`, which is why this is code and not a flag. The known gap is
    deliberate: an upgrade that *moves* the install directory orphans the old entry rather
    than hunting it down, because a greedy removal that eats an adjacent entry is worse than
    a stale one.
  - **`ChangesEnvironment=yes`** makes Setup broadcast `WM_SETTINGCHANGE` after install and
    uninstall, so Explorer and everything launched from it afterwards see the change. A
    console that is *already* open never will - no mechanism can do that - so the task
    description and the Ready page say so in words.
- **The `PATH` cycle is exercised in CI, not asserted about.** `tests/test_windows_installer.py`
  reads the `.iss` as text because the suite cannot run ISCC, and a `[Registry]` line naming
  the right key can still duplicate on upgrade or flatten a `%USERPROFILE%` on uninstall.
  `ci.yml`'s `installer-cycle` job builds the real client bundle, stubs the other two,
  compiles the installer, and runs `packaging/installer/verify_path_cycle.ps1`: it seeds a
  REG_EXPAND_SZ `PATH` holding `%USERPROFILE%\bin` and a deliberate `...\swe-mux-cli-old`
  prefix collision, then diffs the value after install, after installing over the top, and
  after uninstall, restoring the original in a `finally`. The script refuses to start without
  `SWE_MUX_INSTALLER_CYCLE=1`, because it rewrites the current user's `PATH`.

  **It has been run on a real machine once** (2026-08-30, Inno 6.7.3), and the two things it
  found are things a runner cannot find, because both need a host that already has something
  on it. **The `AppId` is fixed and no command-line switch overrides it**, so running setup
  where swe-mux is already registered is an upgrade of that install, and the uninstall at the
  end deregisters it - the script now refuses on a registered `AppId`. And **`[Icons]` writes
  `{group}\swe-mux` unconditionally**, with no task gating it, so a default-group run
  overwrites a real Start Menu shortcut and the uninstall deletes it - the script now passes
  `/GROUP=`. It also writes the original `PATH` to a file before seeding and removes it only
  after a verified restore, because a `finally` does not run when a process is killed and the
  value it would have restored is otherwise the only copy.
- **`packaging/swe-mux.ico` is gitignored build output**, rendered by `build_desktop` from
  `desktop.create_tray_image` on every build. A fresh clone has none, so `build_installer.py`
  refuses with the command that makes it rather than letting ISCC report a bare "The system
  cannot find the file specified" and a line number.
- **Every comment in the `[Code]` section is `//`, never `{ ... }`.** Pascal's brace comment
  ends at its first `}` and this script's comments are about `{app}`, so a braced one
  terminates mid-sentence and the prose after it compiles as code - reported by ISCC as
  `'BEGIN' expected` on the line *after* the comment. A test fails on the comment instead.
- **Signing is a hook and not a step.** No certificate exists yet
  (`RELEASE_MANUAL_TASKS.md` § 1), so nothing signs and nothing fails when nothing is
  configured: the `.iss`'s `SignTool`/`SignedUninstaller` pair is behind `#ifdef SignTool`,
  and `build_installer.py` emits both the `/S<name>=` registration and the `/DSignTool=`
  symbol only when `SWE_MUX_SIGNTOOL` is set. Turning signing on is one environment variable
  and no file change. The *payload* executables are a separate question and belong to
  `build_desktop.py`; an installer signed around unsigned binaries still raises SmartScreen
  on first launch.
- **An installer-managed install uses the in-app updater like any other frozen install**,
  since 2026-09-05. It used to be refused (`no_swap_tool`) because the swap lived in
  `packaging/redeploy_desktop.py`, which an installed copy does not carry; the swap now
  lives in the package (`bundle_apply.py`) and runs from the console client the archive
  carries, so the installer is the *first* install and the manual fallback rather than the
  only upgrade path. Running the new installer over the top still works and is still the
  way to upgrade a copy whose bundled backend predates the applier - which is every install
  of 0.2.3 and earlier, so the first hop is the installer and every hop after it is a press.
  The uninstaller is unaffected: it removes the bundle directories by name, and an in-app
  update replaces those directories under the same names.
- **An in-app update refreshes the console client too, best effort.** The archive carries
  `swe-mux-cli/`, so the swap moves it into place beside the app; a `swemux` sitting in a
  terminal holds the old one open, and then the old client stays (it is an HTTP client
  against the daemon's own routes, so staleness is not fatal) and the next update tries
  again. The supervisor bundle is moved only in replace mode, because moving it is the reap.
  A staged *redeploy* still passes `--skip-cli` deliberately - `dist/swe-mux-cli` has no
  staging path in the build, so building it would write into `dist/` during the one
  operation whose design is to touch nothing there until the swap; refresh it in a checkout
  with `packaging/build_desktop.py --cli-only`.
- `release.yml`'s `build-desktop` job builds all three bundles on `windows-latest` and uploads
  the portable archive and the installer as the `desktop` artifact; `github-release` and
  `update-manifest` download it into the
  same `dist/` the wheel lands in, so the manifest step's directory enumeration picks both up
  with real hashes and no name list to keep in step. Both `dist` and `desktop` are handoffs
  within one run and expire after three days (`retention-days`), not the 90-day default: the
  published bytes live on the Release and PyPI, and at the default seven releases had parked
  1.3 GB against the account's 500 MB/month Actions storage allowance by 2026-09-02, which is
  account-wide and blocks every repo's Actions when exhausted. Inno Setup ships on the runner image
  (its own image test asserts `Get-Command iscc` resolves); the workflow installs it only if
  a future image drops it.
- Clients are told about a redeploy rather than discovering it as failed requests.
  The daemon emits `daemon_redeploy_started` when it accepts one or is asked to announce a
  terminal-launched one (`POST /api/daemon/redeploy/announce`, loopback-only and refused unless
  `redeploy.lock` names a live process - it describes a real redeploy, it is not a way to put the
  fleet's UI into a fake maintenance mode).
  It emits `daemon_redeploy_stopping` from `POST /api/desktop/shutdown` when a redeploy is in
  flight, then lingers briefly so the frame reaches the `/events` sockets the shutdown is about to
  close.
  That is the only authoritative "the outage starts now" a browser can get: the script stops the
  daemon through that endpoint, so the daemon is still alive and still has its sockets when it
  learns the build finished, whereas inferring the same thing from a dropped socket is
  indistinguishable from an ordinary blip.
  Nothing here is load-bearing for the redeploy itself - it only buys the UI a progress chip, so an
  unreachable or older daemon costs nothing but the old behaviour.
- **The press is acknowledged before the daemon has accepted it.**
  Every signal a client can observe about a redeploy - the `202`, the broadcast, the lock a status
  read reports - is produced *after* the accept path's preflight, whose bundle-holder scan walks
  every process on the host reading its exe and cwd (7.8s cold and 2.7s warm, measured on the
  primary host 2026-08-27). So the button did nothing observable for seconds, on the one action in
  the app that takes minutes and that an operator has every reason to doubt they pressed.
  Two changes, and only together: the UI enters a `requested` phase at the press and probes nothing
  until the accept lands (`design/features/ui.md`, `technical/frontend/packages/composition.md`),
  and the scan moves off the press - the confirm dialog runs it via `GET /api/daemon/redeploy?holders=1`
  while the dialog is being read, and the accept joins that single-flight scan rather than starting
  a second one.
  The dialog therefore also *names* a blocker before the operator commits, instead of refusing after
  they have. The scan's 15s reuse window is short by construction: a holder appearing inside it is
  missed, and the swap's own rename retry and rollback stay the backstop rather than becoming the
  first line of defence.
- **A planned stop records itself before it happens**, because it usually does not get to finish.
  `POST /api/desktop/shutdown` and `POST /api/daemon/restart` both call `lifecycle.planned_handoff`
  at the moment they decide the intent, which is the last moment the daemon is guaranteed to still
  be running: the script watches health and terminates the process about three seconds after it
  stops answering, several seconds before the teardown reaches its clean-exit write.
  Without that record every planned restart looked like a crash to the next daemon - 39 false
  "previous daemon died without a clean shutdown" warnings in one log, a forensic that was right
  0% of the time and sent every investigation after a crash that never happened.
  A genuinely unannounced death still warns, exactly as before.
  The successor also waits for the predecessor *process* rather than just for its port
  (`packages/daemon-runtime.md`), because the port frees before the last durable writes happen.
- Packaged `--daemon-child` re-enters the daemon entry inside a separate process; source mode
  uses `python -m swe_mux`. Packaged `--supervisor-child` mirrors the same split for the PTY
  supervisor; source mode uses `python -m swe_mux.supervisor`. The daemon discovers-or-spawns
  the supervisor itself, so the desktop shell never needs to know it exists.
- Project Actions have no swe-mux ConPTY root of their own in either mode: the step's shell (or
  its PATH-resolved program) is the root, spawned with the step's cwd and env as spawn fields.
  A `.cmd`/`.bat` shim goes through `%COMSPEC%`, which inherits the pseudoconsole correctly, so
  build tools still cannot detach into a visible external CMD window.
- The windowed executable emulates only allowlisted internal `-m` entrypoints for hook delivery
  and nested-agent launch. Arbitrary module dispatch is rejected.

## Key files

- Desktop runtime: `src/swe_mux/desktop.py`
- Desktop window-state validation and persistence: `src/swe_mux/desktop_window_state.py`
- WebView2 microphone permission and its page-published report:
  `src/swe_mux/desktop_permissions.py`, `frontend/src/desktopShell.ts`
- Permission tests: `tests/test_desktop_permissions.py`, `frontend/test/desktopShell.test.ts`
- WebView2 control lookup and UI-thread marshalling: `src/swe_mux/desktop_webview.py`
- Renderer isolation, hang/crash recovery, and the tray's safe reload:
  `src/swe_mux/desktop_renderer.py`, `frontend/src/rendererRecovery.ts`,
  `frontend/src/RecoveryBanner.tsx`
- Renderer tests: `tests/test_desktop_renderer.py`, `frontend/test/rendererRecovery.test.ts`
- Session links (link vocabulary, registration, mailbox, hand-off registry):
  `src/swe_mux/desktop_links.py`; hand-off routes: `src/swe_mux/routes/desktop_integration.py`;
  the page side: `frontend/src/sessionLinks.ts`, `frontend/src/viewState.ts`
- Session-link tests: `tests/test_desktop_links.py`, `frontend/test/sessionLinks.test.ts`,
  `frontend/test/viewState.test.ts`
- Daemon runner: `src/swe_mux/__main__.py`
- Shutdown boundary: `src/swe_mux/server.py`
- Package metadata: `pyproject.toml`, `uv.lock`
- Bundle entries/spec: `packaging/desktop_entry.py`, `packaging/swe_mux.spec`
- Reproducible build: `packaging/build_desktop.py`
- Release archive writer (the artifact-name contract): `packaging/package_desktop_release.py`
- Console client bundle: `packaging/swe_mux_cli.spec`, `packaging/cli_entry.py`
- Client install shape (sibling bundles, `client_bundle`): `src/swe_mux/install_location.py`,
  `src/swe_mux/doctor_local.py`
- Windows installer: `packaging/installer/swe-mux.iss`, `packaging/build_installer.py`
- Installer PATH cycle (CI, real install/upgrade/uninstall):
  `packaging/installer/verify_path_cycle.ps1`, `.github/workflows/ci.yml`
- Installer tests: `tests/test_windows_installer.py`
- Client bundle tests: `tests/test_bundle_contents.py`
- In-app updater: `src/swe_mux/update_install.py`, `src/swe_mux/routes/update.py`,
  `frontend/src/UpdateDialog.tsx`, `frontend/src/UpdateBanner.tsx`, `frontend/src/updateCheck.ts`
- The staged swap, shared by the redeploy script and the frozen applier:
  `src/swe_mux/bundle_apply.py` (`swemux update-apply` in `src/swe_mux/cli.py`)
- Installer registration (which frozen shape this is, the Add/Remove Programs version):
  `src/swe_mux/install_location.py`
- Swap tests: `tests/test_bundle_apply.py`
- Frontend overlay: `src/swe_mux/frontend_overlay.py`, `src/swe_mux/routes/frontend.py`,
  `packaging/build_frontend_overlay.py`, `frontend/src/frontendOverlay.ts`
- Frontend-overlay tests: `tests/test_frontend_overlay.py`,
  `tests/test_frontend_overlay_endpoints.py`, `tests/test_frontend_overlay_packaging.py`,
  `tests/test_cli_ui_overlay.py`, `frontend/test/frontendOverlay.test.ts`
- Bundle self-description and archive rules: `src/swe_mux/bundle_metadata.py`,
  `src/swe_mux/bundle_archive.py`
- Per-file manifest and delta staging: `src/swe_mux/bundle_manifest.py`,
  `src/swe_mux/bundle_stage.py`
- Shared redeploy launch (endpoint and updater): `src/swe_mux/redeploy_launch.py`
- Updater tests: `tests/test_update_install.py`
- Delta tests: `tests/test_bundle_manifest.py`, `tests/test_bundle_stage.py`
- Closure license gate and notice generation: `packaging/license_audit.py`,
  `packaging/third_party_licenses.json`, `THIRD-PARTY-NOTICES.md`
- Lifecycle tests: `tests/test_desktop.py`
- License-gate tests: `tests/test_license_audit.py`

## Relates to

- `sessions.md`: daemon-owned terminals survive viewport closure.
- `remote-access.md`: tailnet access remains separate from loopback desktop shutdown.
- `ui.md`: the same browser UI runs inside WebView2.


## UI language resources

The desktop bundle includes `assets/locales/en.json` and `assets/locales/zh-Hans.json` through its existing assets collection.
The separate console client explicitly includes these two files because imported config validation constructs catalog-backed messages.
Its bundle gate admits only these locale files and the embedded skills subtree as package data.
The PTY supervisor and terminal gateway remain independent of localization catalogs.
