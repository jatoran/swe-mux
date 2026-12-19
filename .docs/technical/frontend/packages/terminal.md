# Frontend: terminal viewport and input

Index: `../packages.md`.
Design: `../../../design/features/terminal-input.md`.

## Terminal viewport

`TerminalPane.tsx`, `terminalInputDiagnostics.ts`, `pasteTrace.ts`, `terminalCaretPlacement.ts`, `composerText.ts`,
`composerInsertion.ts`,
`railKeyRepeat.ts`, `RailRepeatKey.tsx`, `railPadGesture.ts`, `RailPad.tsx`, `railModifiers.ts`,
`terminalAttachments.ts`, `terminalProtocol.ts`,
`terminalViewport.ts`, `terminalRenderer.ts`, `terminalRenderDiagnostics.ts`, `terminalRenderPause.ts`,
`terminalFont.ts`, `mobileInput.ts`

### `TerminalPane.tsx` owns

- xterm and WebSocket lifecycle, pointer gesture classification, and the redraw-clocked steering loop those decisions drive.
- File picker, drop, and paste attachment uploads, plus unicast draft references.
- Command-rail composition and pre-replay attach sizing, the rail's context menu, and the readings behind the hover-only rail (`railHover.ts`; `layout-and-chrome.md`).
- Renderer policy and fallback: DOM-only for mobile, Claude, and OMP.
- Replay, including the ring byte-cursor a reconnect offers as `since`, with the `stream` its `replay_end` named, so the daemon answers with a delta into an un-reset terminal instead of a fresh bounded window - and only when the cursor belongs to the ring it is reading.
- Device-response classification and Codex late-color suppression, input, and responsive fitting.
- Jump-to-latest tail convergence, and which backends are also asked to move their own viewport.
- The forwarded-scroll estimate of an application-owned viewport's distance from its own tail: nothing reports it, so both drag directions are totalled and the chip is that total crossing a row.
- Opt-in render diagnostics.

### Pure models beneath it

`replyCopy.ts` guards explicit fresh reply requests with session, native conversation, run, and turn-epoch identity plus a request generation.
`TerminalPane.tsx` rejects obsolete responses, preserves manual clipboard fallback, and posts content-free snapshot receipts.
Reply text is not cached between copy actions.
The pane memo comparator includes run identity and turn epoch so in-place rewind can retire an in-flight request.
The Transcript tab also refreshes on native conversation identity changes, including a fork's first verified binding without a new run or turn.

`terminalFont.ts` resolves the `terminal_font_family` config string into the `font-family` value xterm and the width-capped host box are handed, and measures whether each named family resolves on the viewing device.
The configured families are normalised to quoted CSS names (generic keywords stay bare, because the string also feeds a canvas `font` shorthand) and prepended to the default stack, so a name the device lacks falls back to the terminal the app has always drawn rather than to the browser's default.
Availability is a canvas measurement against each generic fallback, because the Font Loading API answers only for `@font-face` fonts and reports an uninstalled system font as fine; `loadTerminalFont` uses that API for the one case it does answer, a web font arriving after xterm measured against its fallback, and says whether a re-fit is owed.
`TerminalPane.tsx` applies the family the way it applies the chrome scale: from its own effect against a ref, never as a dependency of the construction effect, and through the ordinary viewport pass so the grid the daemon holds follows the new cell width.

`mobileInput.ts` is the touch-gesture arithmetic: drag target, cell/word/selection geometry, explicit sensitivity scaling, linear scroll conversion with `terminalScrollSteps` carrying the sub-row remainder, and application-scroll conversion driven by the harness registry's rows-per-report and minimum-report-interval profile.

`terminalInputDiagnostics.ts` owns content-free physical-input sequence correlation, bounded pending probes, native-event clock normalization, input-to-ack and input-to-render stage arithmetic, and the one shared browser main-thread stall clock.

`pasteTrace.ts` is the paste-trace instrument: the pure payload summary (codepoint count, bracketed-wrapper detection, bounded head/tail excerpt, position-flagged non-printable-ASCII codepoints) and the pure composer snapshot (cursor, `ComposerRegion`, bounded region row text) recorded before a paste and again after its echo settles.
It fires for every paste into a backend `composerRegionForBackend` can read.
Recognition is explicit rather than inferred: a write the pane's paste path produced declares its `PasteOrigin` and whether it is the payload or the newline keys lifted out ahead of it, so exactly one report is filed per paste and a single-line rail paste - which carries no wrapper and raises no native event - is caught for the first time.
The old heuristic (native event source, or the bracketed wrapper alone) remains the fallback for bytes that did not come through that path, where it is itself the finding.
Unlike `terminalInputDiagnostics.ts` it deliberately carries bounded pasted content - an invisible codepoint in the payload is the diagnosis it exists for - so its report persists as the separate `terminal_paste_trace` event type (`../../../design/features/terminal-input.md`).
It also names the `PASTE_UNCLAIMED_PHASE` its content-free sibling reports under, for a native paste that reached xterm's own handler instead of the pane's.

`terminalCaretPlacement.ts` is the tap-routing and caret-steering arithmetic, and the single declared home for per-harness caret deviations.
Routing keys on the terminal's **measured mouse mode** rather than on a harness name, so any application that negotiated tracking is handed a forwarded touch tap and positions its own caret.
`caretResolverForBackend` is the registry the mouse-less harnesses (Codex, OMP, pi, agy, and inline Claude) are steered through; each resolver encodes one measured composer contract and the refusals that keep arrow keys out of that harness's pickers.
Claude is also forwarded to when it runs fullscreen and takes the mouse; the mouse mode picks the path, never a renderer check.
A CLI that redraws its composer breaks its resolver silently, so a new contract is added beside the old one, pinned by a capture in `frontend/test/fixtures/composer/`, and `unreadComposerTap` reports a tap on a screen no resolver recognised.
A resolver also returns that contract as a `ComposerRegion` rectangle, so reading a draft back and steering a caret into it cannot disagree about where the composer is.
`composerRegionForBackend` is the registry of readable drafts over the same measurements.
Claude's reader is the one not derived from its resolver: both share `claudeComposerFrame`, and the reader refuses shell mode's `!` prompt, which the resolver steers.
`drawnRowText` is the one definition of a composer row's drawn characters, shared by the resolvers' placeholder checks and `composerText.ts`.

`composerText.ts` is the pure assembly on top: dim cells dropped so a placeholder hint and a ghost completion never reach the clipboard, soft wraps rejoined at the measured wrap column, trailing box padding discarded, and `null` reserved for "this screen is not showing a readable draft" as distinct from an empty one.
`readComposerState` classifies the same region for the daemon as `empty`, `placeholder` (a harness's declared undimmed hint, with the caret parked), `draft`, or `unreadable`, and uses the caret to catch text it cannot see; `TerminalPane` sends it as a `composer_reading` frame once output settles and only when its parsed position equals the server's (`../../../design/features/terminal-input.md`).
`terminalCellSnapshot.ts` is the one translation from xterm's buffer to the `TerminalCaretSnapshot` both read, and the place the `isDim()` bit flag is turned into a boolean.
It also reads whether the hardware cursor is hidden from a pinned xterm internal, because xterm 6.0 has no public getter; `undefined` there means unknown and must not be taken for hidden.

`composerInsertion.ts` is the other direction: the bytes that put authored text *into* a composer, for every path that pushes text somebody wrote elsewhere - a prompt template, a skill, a clipboard entry, a dictated draft, a note selection - plus the native paste handlers, all of which reach it through `pasteIntoTerminal`.
It mirrors `composer_input.composer_insertion` in the daemon, and the pair is kept in step by the harness registry rather than by matching constants.
Its one non-obvious rule: a bracketed paste does not protect its own first character, and Codex reads a paste that *begins* with a newline as Enter (measured 2026-08-22 against v0.149.0), so a leading newline run is lifted out and written as the harness's `composerNewline` keys ahead of the paste.
`term.input` rather than prepending to the paste text, because xterm would rewrite it to a bare CR.

`terminalActions.ts` carries the request/acknowledgement contract for those insertions and `insertionRefusal`, the pure predicate that refuses one into a session showing an approval or a question - the same three sub-reasons `prompt_queue.PROTECTED_AWAITING_REASONS` names, because typed text there answers the dialog rather than filling a composer.
The refusal is why insertion is acknowledged at all: a dispatch-and-forget reported every insert as done, including the ones that never happened.

## Which backend the input rules answer for

`inputBackend.ts`, `consoleContention.ts`

`resolveInputBackend` is the pane's *input-encoding* backend, which leads `session.backend` by the length of an unpromoted agent launch (measured ~10 s on the frozen app).
For that window a pane spawned as a shell still reads as `shell`, so Shift+Enter inserts nothing, a multi-line paste has its newlines rewritten to carriage returns, and the leading-newline repair is skipped - all while an agent's composer is on screen and the CLI is running its terminal capability probes.
It resolves against `session.agent_launch_pending`, refuses two candidates rather than guessing between them (a measured harness's byte sequences applied to a different harness's composer), and is used *only* for encoding: everything the promotion actually changes stays keyed on `backend`, because those need a bound conversation and this is only evidence one is coming.

`consoleContention.ts` turns the daemon's standing verdict into the pane's highest-priority notice and into `agentOutlivesPane`, which is the one that changes what an action does rather than what a message says.
The wording names the shell rather than the launch chain: the operator's repair is the same whichever link failed, and describing wrapper processes to someone whose terminal has stopped working explains nothing they can act on.

**Nothing inside the terminal's construction effect may read a backend off the `session` prop.**
That effect is keyed on `session.id` and deliberately never re-runs on a promotion - rebuilding xterm would drop the socket and replay the whole buffer - so a `session` read there is frozen at whatever the pane mounted as, which for a promoted shell is `shell` forever.
Five behaviours were found frozen that way after the promotion fix shipped: Shift+Enter and paste bracketing, the "Copy last reply" gate, the scrollback-repaint request, the Codex column-floor font policy, and the DOM-only renderer choice.
The rule is therefore absolute and enforced as a negative invariant over the effect body (`frontend/test/terminalPaneInputBackend.test.ts`): read `backendRef.current`, or `inputBackendRef.current` where the question is input *encoding*.
`pasteIntoTerminal` takes a resolved backend rather than a `Session` for the same reason - a function that resolves the backend itself makes the stale call writable.

The renderer choice is the one member of that family a ref cannot repair, because it is made once at construction.
A pane promoted onto a harness declaring `webgl_unsafe` disposes its WebGL addon instead (`dropWebglRef`), which costs no remount and reuses the teardown a real context loss already performs.

`terminalPaneMemo.ts` is the other half of that rule: a live ref is assigned during *render*, so a prop change the memo swallows is a ref that never updates.
It is its own module because importing `TerminalPane` into a node test pulls in xterm's stylesheet, so this is the one thing about that file which can be tested as a function rather than grepped.
Beyond the props it always compared, it compares `agent_launch_pending` by value (the daemon publishes it while nothing else about the session moves) and `console_contention` by cause (the census inside it is refreshed on every shell prompt while the notice stays the same).

## Multi-device terminal input

`inputOwnership.ts`, `terminalLetterbox.ts`, `terminalWheelPacing.ts`

The pure client half of the daemon's arbitration.

- Epoch-ordered ownership frames, and gesture-versus-passive claim classification.
  The device *class* on a claim comes from `currentProfile()`, the same one the presence heartbeat reports, because the daemon compares them.
- The visible-and-focused gate on re-claiming is displacement only, never a refusal, and never twice inside the cooldown.
- What the take-over strip is allowed to speak for, and one-shot replay of refused keystrokes.
- `focusHeldByOtherField` - whether the keyboard is already in a text field outside a terminal - holds an attach's `term.focus()` off, because the socket opens on the daemon's clock and an attach landing mid-word in the sidebar filter or a rename dialog would swallow it.
- The font-size math for rendering a size another device chose.

`terminalWheelPacing.ts` is the ack-clocked wheel-report pacer for application-owned scrolling: batch release gated on the repaint arriving, capped queue, direction-reversal drop.
Its input is one wheel event per row, because xterm emits exactly one scroll report per wheel event whatever magnitude that event carries.

`TerminalPane.tsx` owns the socket, the DOM, and the take-over strip.

## Which process a terminal socket opens on

`terminalTransport.ts`

The terminal gateway or the daemon (`../../../design/features/terminal-gateway.md`, "Browsers").
`TerminalTransportState` holds the last `terminal_transport` from `/api/health`, in memory and in `localStorage` for ten minutes, because a reconnect during a daemon restart is when the gateway matters most and the daemon cannot be asked then.
`daemonLiveness.probeDaemon` feeds it from the poll that already runs, and `refreshTerminalTransport` asks once more when the daemon's 4012 arrives before any report named the gateway's port.

- `route(sessionId, location)` is the URL rule: the daemon is same-origin `/pty/<id>` everywhere; the gateway is `ws://<host>:<port>/pty/<id>` from an `http:` page and `wss://<host>/gateway/pty/<id>` from an `https:` one, which Tailscale Serve mounts on the gateway; the Vite dev server proxies `/gateway` the same way.
- `closed(sessionId, via, code, opened)` reads a close: 4010 from the gateway holds that session on the daemon for a minute, 4011 holds the whole gateway off for two seconds, a gateway that never opened is backed off from from five seconds doubling to a minute, and 4012 from the daemon clears both and outranks a stale report for ten seconds.
  It answers whether the next attempt goes at once, which is true for every close that named where to go, and false once one session has been redirected four times in ten seconds.
- `opened` resets the gateway backoff, so one answer is enough to trust it again.

`TerminalPane.tsx` asks `route` on every connect and hands every close, including a stalled handshake (code 0), to `closed`.

## Mobile soft keyboard

`mobileKeyboard.ts`, `mobileTerminalIme.ts`

`mobileKeyboard.ts` decides which focused element holds the on-screen keyboard up, and owns everything a caller can do about it.
Each is expressed as a focus move, because Android exposes no keyboard API:

- `dismissSoftKeyboard` lowers it, and is the one blur.
- `holdSoftKeyboard` keeps a non-text control's press from taking focus off it, by cancelling the `mousedown` default.
- `shouldHoldBridgeFocus` refuses the platform's own focus move while a terminal touch gesture is in flight.
- `restoreSoftKeyboard` hands it back to the field a gesture took it from.
  It is gated on `softKeyboardLost` so focus that moved to another text field stands, and abandoned outright when `softKeyboardDismissals` moved during the gesture, so a deliberate dismissal always wins.
- `preserveSoftKeyboardAcross(root, within?)` arms that repair for **every** pointer gesture in a subtree, rather than for the one gesture a caller happened to be tracking.
  `holdSoftKeyboard` cannot cover a hold at all: a phone delivers the compat `mousedown` only once the gesture has *resolved*, and Android answers a stationary touch over non-editable content itself by moving focus, so prevention arrives after the keyboard is already down.
  Until this existed the Action rail reached the repair only through `OverflowRail`'s pan bookkeeping - armed only when the strip actually overflows, and absent from the overflow popover entirely - so a slow press on a chip closed the keyboard and a quick one did not, which is what made the behaviour read as random rather than broken.
  `within` narrows an always-present root to the subtree that wants it, because a surface running its own gesture bookkeeping (the terminal) must not acquire a second repair racing the first.
  The rail pairs it with `user-select:none` and `-webkit-touch-callout:none` on every chip, which stops the platform selection that moves the focus in the first place.

The ordering of the last four is the design.
A repair is visible: between the platform lowering the keyboard and the next frame putting it back, the layout has moved twice, which is what makes a long-press selection hard to aim.
So prevention comes first and `restoreSoftKeyboard` is the backstop.
`shouldHoldBridgeFocus` is deliberately narrow - it arms only when the bridge *itself* held the keyboard as the finger landed - which makes it incapable of raising a keyboard that was down, and stands it down in read mode and with the draft composer open for free, because the bridge is blurred in both.

`touchCompatMouseEvent` recognises the `mousedown`/`mouseup`/`click` a phone replays after a touch gesture, which `TerminalPane` swallows in the capture phase.
The window is measured from the *end* of the gesture.
Measuring it from the start, which is what shipped until this was fixed, made it a cap on gesture duration instead: a 450 ms long-press plus a selection drag outran it, the replay reached xterm's `mousedown` handler (`preventDefault(); this.focus()`), and the keyboard came up on its own - so short gestures behaved and long ones did not, which is what read as intermittent rather than broken.

The invariant every predicate here rests on is not enforced in this file: on a touch device the terminal's IME bridge is the *only* element permitted to raise the keyboard, which `TerminalPane` establishes by giving xterm's helper textarea `inputmode="none"` after `term.open`.
Without it that helper reads as a field legitimately holding the keyboard, so `softKeyboardLost` answers "nothing was lost" while mobile input has quietly stopped being routed through the bridge, and `App.tsx`'s `armPending` reserves space for a keyboard that a non-tap gesture summoned.

`softKeyboardInputMode` is the terminal bridge's typing-intent gate: coarse-pointer synthetic actions refocus with `inputmode="none"` while the keyboard is down, whereas visible-keyboard preservation and explicit typing intent use text mode.

`softKeyboardInset` is the thresholded layout-minus-visual viewport difference `App.tsx` publishes as `--keyboard-inset`.
The keyboard overlays the layout rather than resizing it, so this is a slide distance and never a new height.

`softKeyboardVisualOffset` is the second half of that geometry and answers a different question: how far the browser has scrolled the visual viewport inside the layout one, published as `--visual-offset`.
Chrome scrolls it to lift a focused field above the keys, and with the document at `overflow:hidden` and the panels `position:fixed` there is nothing else it can scroll.
The inset alone is therefore wrong for any surface that *shortens*: it would stop that many pixels above the bottom of what the operator can see.
`style.css` derives `--keyboard-cover` as the inset minus the offset, and every shortening surface subtracts that instead; the terminal's slide keeps the raw inset because `--peek-offset` is denominated in it.
The clamp to the inset is load-bearing rather than defensive, since a larger value would grow a surface past full height.

The pre-arrival reservation lives in `App.tsx` beside the measurement, not here: `focusin` on a keyboard-raising field sets `--keyboard-pending` from `lastSoftKeyboardInset()` and `soft-keyboard-pending` on the root, so a panel has already shortened when the keys appear and the browser never needs to scroll.
It borrows `reservedKeyboardPx` and `RESERVE_INTENT_WINDOW_MS` from `keyboardReserve.ts` because it is the same bet on the same animation, and is retired outright once a real inset is measured rather than being shadowed by `soft-keyboard-open` - a keyboard dismissed while the field keeps focus would otherwise re-arm it over nothing.

Its predicates and shadow-root walk are pure and duck-typed.
`deepActiveElement` exists because `document.activeElement` retargets to a shadow host and the Continuity editor's `<textarea>` lives behind one.

`mobileTerminalIme.ts` converts Android composition replacements to incremental PTY deltas and owns the backend-aware Enter payload: agent newline (`ESC+CR`) versus shell submit (`CR`).
`TerminalPane.tsx` applies it consistently to `keydown`, `beforeinput`, and the value-delta fallback, and keeps both `mobileLineBreak` (`backendRef.current`) and the fixed mobile agent Send end-cap (`mobilePinnedSend`, `session.backend`) keyed on the promoted backend rather than `agent_launch_pending`, so mobile Enter never turns into a newline while the pinned Send button is absent.
It also owns sticky read/select mode.

## Preview links and views

`previewLinks.ts`, `PreviewPane.tsx`, `previewLocation.ts`, `TerminalPane.tsx`

Loopback normalization, link dispatch, and a sandboxed registered viewport.
The viewport mounts at the registration's `entry` and then follows the page the document reports through the runtime bridge's `postMessage`; `previewLocation.ts` re-validates every reported path, because the previewed page wrote it.
A link click for an already-open preview dispatches `PREVIEW_OPEN_PAGE_EVENT`, which returns the pane to the linked page even when the entry did not change.
Plain-text URLs (the web-links addon) and OSC 8 hyperlinks (`term.options.linkHandler`) must share one handler: an OSC 8 link renders as a label with no URL text to regex, which is how a Codex-announced server had no clickable route to a Preview.
Both also report `hover` and `leave`, which is how the pane knows xterm would activate a link under the pointer; `terminalLinkPress.ts` uses that to keep a Ctrl or Cmd press from an application that would open the same link again (`../../../design/features/terminal-input.md` § Pressing a link).
A new link provider has to report them too, or its links open twice in Claude Code.
The link event carries the `original` URI beside the normalized one, because a link to swe-mux itself is refused with `409 preview_destination_reserved` and `App.tsx` then opens the original in a new window.
A registration's `port_conflict` becomes a notice row between the header and the frame (`previewPortConflict.ts` words it; `.preview-pane.has-port-conflict` adds the grid row, so it never covers the page it explains).
`test/renderer/preview-port-conflict.spec.ts` holds that layout in real Chromium.

`rendererRecovery.ts`, `RecoveryBanner.tsx`

Safe mode after the desktop shell reloads a crashed or hung page (`../../../design/features/desktop-shell.md` § Renderer isolation and recovery).
`consumeRendererRecovery()` runs in `main.tsx` before the first render, strips `?mux_recovered=<reason>` with `history.replaceState`, and arms the `rendererRecovery` store.
`PreviewPane.tsx` subscribes and draws a "Load preview" placeholder instead of its iframe while `previewPaused(id)`; `RecoveryBanner.tsx` names the reason and resumes every open Preview at once.
`RecoveryStore` is pure and takes the href as an argument, so the parsing and pause rules are unit-tested without a DOM.

## Ended and recovered panes

`coldSession.ts`, `EndedPaneBanner.tsx`

`coldSession.ts` is the browser-free model: whether a session was recovered rather than merely observed, which way back it has, and the wording for a pane whose content is missing on purpose or older than the crash.
An agent gets Resume and a shell gets Restart, because replaying an agent's argv would start a fresh conversation while re-injecting the old one's `--session-id`.
`EndedPaneBanner.tsx` renders it above the terminal; `App.tsx` owns the actions it invokes and the layout rule that keeps an ended session's leaf (`../../../design/features/session-recovery.md`).
The same banner renders an inactive session as intentional, names that no process is running, and offers Resume for agents or Restart terminal for shells.
`viewState.resolveActiveSession` keeps an explicit ended selection and only falls back when the selected identity disappears.
The banner's transcript action opens the exact History run, while its Resume action uses the retained-session replacement endpoint and focuses the returned identity.
