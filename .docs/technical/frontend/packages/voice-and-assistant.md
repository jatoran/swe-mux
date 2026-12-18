# Frontend: voice and the Mux assistant

Index: `../packages.md`.
Design: `../../../design/features/voice.md`, `../../../design/features/assistant.md`.

## Voice conversation

`ConversationControl.tsx`, `VoiceCommandsButton.tsx`, `voiceComms.ts`, `voiceLaunch.ts`, `railVoice.ts`,
`terminalActions.ts`, `voiceConversationHistory.ts`, `spokenListContext.ts`, `voiceNavigation.ts`,
`voiceCommandReference.ts`, `conversationTarget.ts`, `conversation.ts`, `voiceIntents.ts`, `voiceQueries.ts`,
`fleetStatus.ts`, `insertTarget.ts`, `audioFrames.ts`, `speechGate.ts`, `utteranceCompleteness.ts`,
`utteranceDeferral.ts`, `sileroVad.ts`, `voiceCaptureWorklet.ts`, `voiceLatency.ts`, `wakeWordTest.ts`,
`VoiceLatencyReport.tsx`, `WakeWordTester.tsx`, `VoiceReadTab.tsx`, `voiceDock.ts`, `voiceMode.ts`,
`voice.ts`, `mobileVoice.ts`, `smartTurnFeatures.ts`, `smartTurn.ts`, `smartTurnLab.tsx`,
`desktopShell.ts`

`EdgeTtsSettings.tsx` owns the selected Edge provider panel: versioned disclosure,
user-gesture-gated managed installation/repair with polled phases, external-interpreter override and
probe, explicit cached-catalog refresh, searchable locale-aware voice selection, preview, and
rate/volume/pitch controls.
Only the selected provider panel is mounted; its config fields remain in the parent Settings draft,
so hiding a panel never resets it.

`Settings.tsx` holds the two first-use model panels as deliberate siblings - `KokoroModelPanel`
(read aloud) and `WhisperModelPanel` (dictation) - over the same
`not_downloaded`/`downloading`/`ready`/`error` vocabulary, so an operator learns one shape for
every asset swe-mux fetches on demand.
Neither starts a download on mount: the whole point is that the fetch is an explicit press.
`WhisperModelPanel` draws no percentage while downloading, only elapsed seconds, because
`faster_whisper.download_model` disables the hub's progress hook and there is nothing to read;
it also distinguishes `backend_installed: false` (the `voice-local` extra is missing) from an
undownloaded model, because no Download button fixes the first.

Scope: app-owned capture, draft, and history; one app-level dock holding every voice surface, with no pane-attached view; follow and pin targets; registry-backed commands; typed fleet, help, and reply queries; guarded approvals; confirmed-speech barge-in; segmented playback; session-scoped Voice Comms; mobile HTTPS.

### Pure policy

- `voiceIntents.ts` - alias, slot, and ambiguity resolution.
- `voiceLaunch.ts` - name, number, and current-Project spawn aliases.
- `railVoice.ts` - safe focused-session rail adaptation (`actions-and-clipboard.md`).
- `voiceQueries.ts` - the closed natural query grammar and category-aware spoken formatting.
- `voiceComms.ts` - the short-response protocol and per-message wrapper.
- `voiceNavigation.ts` - live global-Project and Project-scoped-session indexes plus non-wrapping adjacent-session traversal derived from rendered sidebar order; ended sessions number last and traversal steps over them.
- `voiceCommandReference.ts` - the single complete catalog model combining configurable capture actions, fixed grammar, and live registry aliases, for Settings, the modal, and spoken discovery.
- `fleetStatus.ts` - the provenance and freshness projection.
- `conversationTarget.ts` - target policy and live run and read-aloud accessors.
- `voiceConversationHistory.ts` - bounded device-local history and the disclosure preference.
- `spokenListContext.ts` - validated five-minute device-local membership and paging state for spoken pages.

### Capture and delivery

`conversation.ts` owns the only stateful capture object, the duck-settle-confirm playback speech probe, and playback-control classification.
The worklet, resampler and framer, Silero, and the frame-counted gate remain separate pure or narrowly stateful layers.
`terminalActions.ts` owns the 180 ms paste-to-submit settle plus the generic request and acknowledgement envelope used by Talk rail actions.
`insertTarget.ts` owns one-shot non-DOM editor claims used by spoken Notes navigation.
`desktopShell.ts` reads the Windows shell's `window.__swemuxDesktopMedia` permission report and turns it into the sentence appended to a capture failure; a browser never has the global, and that absence is the answer rather than a missing value.
The Talk preflight itself never latches a failed `/api/voice` read and never refuses through a bare `setDetail` - both rules exist because their absence made a client-side refusal produce no request, no history entry, and a three-word chip (`.docs/design/features/voice.md`).

### Playback

`voice.ts` owns requested-stream claims, ordered segment queues, autoplay, sidechain muting, whole-stream suppression, next-segment preload, and measured segment handoffs.

- A claim survives a non-positive `segment_count` - an open stream whose length is not yet known - until its closing segment or `voice_stream_closed`.
- A new segment queues whenever a clip is loaded and unfinished, rather than only while audio is audible.
- Every stop switch suppresses the whole claim map rather than the audible stream alone, **because a claim outlives its clip**.
- The unlocked active `HTMLAudioElement` is the only playback-state and sidechain authority.
  A second inaudible element preloads the next queued URL, and each same-stream transition reports its measured gap plus `queuedAtEnd` and `preloaded` to `/api/voice/playback-diagnostic`.
- Autoplay is additionally focus-driven and global (`setPlaybackFocus`/`sessionPlaysHere`): the focused session plays here, and every other session's clip is **held** (bounded, newest kept), surfaced as ready-to-play by `VoiceReadTab.tsx` and the command palette.
  A held clip is never started by a focus move, is dropped by every stop switch, and is overridden only by a Voice Comms pin (`setPinnedPlaybackSession`).
- `voice.ts` also keeps the **per-device** half of a clip's state - held, playing, played (heard to the end, never merely started), dismissed - bounded and unpersisted, because a clip played on the phone is unplayed on the desktop and the daemon's row must not claim either. `VoiceReadTab.tsx` renders it over the daemon's `synthesizing`/`ready`/`failed`.

### Diagnostics

`voiceLatency.ts` joins browser and daemon timing and playback origin.
Completed barge-in probes post bounded detector, origin, and peak measurements to the daemon log.
`wakeWordTest.ts` scores real routing-decoder trials.

`CaptureFrameWatchdog` (in `conversation.ts`, clock-injected and pure) separates a dead capture from a quiet room by raw-block liveness: a stall renders the `stalled` phase instead of `listening`, attempts `context.resume()`, and posts bounded stalled and recovered reports to `/api/voice/capture-diagnostic`.

`utteranceCompleteness.ts` is the pure unfinished-utterance rule set - dangling conjunction, preposition, or article, plus the question and length guards - and the patience and extension arithmetic.
Its verdict carries a `completion` score (P(finished), in [0, 1]) rather than only a boolean, and `deferralFactor`/`deferralExtensionMs` turn that score into a window of 0.5x-2x the operator's patience, so weak evidence costs less silence than strong evidence.
The curve is defined across the whole [0, 1] domain on purpose: the five values the word list emits all sit at the bottom of it, and the rest is the interface an acoustic scorer feeds.
`utteranceDeferral.ts`'s clock-injected `DeferralPen` owns the one-deferral-per-utterance decisions (offer, release, take), while `ConversationControl.tsx` keeps the effects: the single re-arming release timer, the assistant dispatch, and the resolution report to `/api/voice/deferral-diagnostic`.
`park` is the pen's second entry point, for a turn the *model* reported as having nothing answerable in it (`assistant.md`'s hold sentinel): no release timer, resolved only by the next breath merging into it, bounded by `DEFERRAL_PARK_MAX_WORDS` and `DEFERRAL_PARK_MAX_MS`.
A park never submits itself, which is what makes a hold loop impossible rather than merely unlikely - re-sending the fragment alone would earn the same verdict forever.
`pendingUtterance` is the third pure export: it composes the panel's client-local pending row from the brainstorm buffer, the pen's held fragment, and the speculative decode's provisional reading of the breath in progress, in the order they were spoken.
`ConversationControl.tsx` publishes that provisional reading from `speculate` - the decode already ran at 160 ms of silence and its text was previously discarded for anything that was not a command - and clears it via `settleProvisional` the moment the accurate transcript lands, which is what stops one breath being printed twice.
`AssistantPanel.tsx` renders the row through its existing `pendingSpeech` bubble plus a `pendingSpeechNote` header; the row is deliberately not a dialog message, so nothing has to be deleted from the transcript when the real turn arrives.

`voice.ts` owns stream playback, and `segmentPosition` is the pure mapping from a `voice_clip_ready` payload to `(index, count)`.
It exists because `count == 0` means "this stream is still open" and an inline `Number(payload.segment_count || 1)` in `App.tsx` turned that into 1, releasing the stream's claim after the opening sentence.
That claim is also what `assistantSpeech.ts` checks before posting each further sentence, so the mis-read stopped the reply being synthesized at all - 10 of 34 assistant streams in the field log, every one with `appends=0`.
The function it feeds always handled 0 and had a test proving it; the seam that built its arguments had none, which is why the mapping is now a named, exported, tested function rather than an expression at the call site.

`smartTurnFeatures.ts` and `smartTurn.ts` are an experiment, imported only by `smartTurnLab.tsx` behind the dev-server-only `frontend/smart-turn-lab.html`, and by `scripts/smart-turn-bench.mts`.
They port HuggingFace's `WhisperFeatureExtractor(chunk_length=8)` to TypeScript (Bluestein DFT included, because Whisper's 400-point frame is not a power of two) and run pipecat-ai's Smart Turn v3 over onnxruntime-web.
The weights are fetched by `tools/fetch_smart_turn.py` into `frontend/models/` - deliberately not `frontend/public/`, which vite copies wholesale into `src/swe_mux/static` and would add 8.7 MB to the frozen desktop bundle for a page production never builds.
`frontend/test/smartTurnGolden.json` pins the extractor against the real Python output; see `design/features/voice.md` for the latency and int8-parity findings.

## Mux assistant

`assistant.ts`, `assistantSpeech.ts`, `AssistantPanel.tsx`, `voiceFuzzy.ts`, `earcons.ts`

`assistant.ts` is the browser-free client model:

- Dialog, action, and message types.
- The pure `applyAssistantEvent` reducer the panel folds `mux:assistant-event` window events through.
- The persisted current-dialog id.
- The follow-up window: a short wake-word-free window after a spoken reply.
- The closed spoken-verdict grammar, forgiving about filler, strict about meaning, with cancel beating a wrapping affirmative.
- Every API call.

`startNewDialog` is the single new-conversation path both surfaces use - the panel's `new` button and the `assistant.newConversation` voice alias, whose phrases and spoken reply are declared beside it.
It unremembers the dialog id, creates the next one, and announces `mux:assistant-dialog-reset` so the panel - the only holder of the view being cleared - reacts rather than clearing itself, which keeps the two surfaces from growing two notions of "the current dialog".
The dispatch is `typeof window` guarded because the module is imported by DOM-free tests.

`assistantSpeech.ts` owns **one speech stream per turn**.
It opens an empty acknowledgement-only stream at turn start.
Raw sentence-fragment appends serialize only through their queue acknowledgements.
A card announcement joins the open stream, or a loose non-interrupting stream closed on idle, instead of hard-stopping speech with a second stream.
A spoken verdict deliberately takes the floor.
Appending stops the moment playback drops the stream's claim.
The daemon owns audio batching and synthesis order, so the client never waits for one clip to encode before sending the next sentence.

`AssistantPanel.tsx` renders the daemon-owned dialog inside the voice panel's `chat` mode and drives that speech from the sentence events as they land: typed pending and scheduled action cards with the cancel-window countdown, interrupt, and new-dialog.
An `assistant_notice` - the assistant speaking outside any turn, today a Project Action's outcome arriving after its steps finish - renders as a finished message and is spoken on the announcement path, so an outcome landing mid-sentence joins the stream instead of cutting it.
The conversation a new-dialog cleared is stashed into a collapsed `previous conversation` disclosure instead of being dropped, which is the property that lets clearing context run with no confirmation from either surface.

`voiceFuzzy.ts` is tier 2 of voice routing: positional token-similarity over the compiled grammar with a threshold and ambiguity margin, deliberately excluding `{text}` slot phrases.
`earcons.ts` synthesizes the acknowledgment blips in WebAudio, with no assets and no fetch.

`App.tsx` owns the tier wiring in the `voice.query` catch-all, the UI-action executor that resolves dispatched `run_ui_command` labels against the live registry and reports back, and the shared surface placement.
`ConversationControl.tsx` owns the `talk`/`chat`/`tts` tab strip and the follow-up routing inside `handleTranscript`.
It also owns `VoiceControl`, the single top-bar voice button whose plain click toggles the panel and whose ctrl+click or 550 ms hold toggles capture, with the lit state bound to capture alone (`../../../design/features/voice.md`).
