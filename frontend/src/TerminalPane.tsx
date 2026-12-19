import { isComposingKey } from './inputComposition.ts'
import { locale as uiLocale } from './localization/index.ts'
import { rich, t } from './localization/index.ts'
import { deviceMode, mobileLayout, touchInput, watchDeviceMode } from './deviceMode'
import type { ComponentChildren, VNode } from 'preact'
import { useEffect, useRef, useState } from 'preact/hooks'
import { memo } from 'preact/compat'
import { SettingLink } from './SettingLink'
import { Terminal } from '@xterm/xterm'
import { FitAddon } from '@xterm/addon-fit'
import { SearchAddon } from '@xterm/addon-search'
import { WebLinksAddon } from '@xterm/addon-web-links'
import { routePluginLink } from './pluginLinks'
import { WebglAddon } from '@xterm/addon-webgl'
import { Unicode11Addon } from '@xterm/addon-unicode11'
import { ClipboardAddon } from '@xterm/addon-clipboard'
import '@xterm/xterm/css/xterm.css'
import { api, uploadTerminalAttachment } from './api'
import { REDIRECT_DELAY_MS, refreshTerminalTransport, terminalTransport } from './terminalTransport'
import { takeBranchSeed } from './branchSeed'
import type { Session } from './types'
import { sessionDisplayName } from './sessionNames'
import { applicationTouchScrollProfile, assignsConversationId, harnessDisplayName, isAgentBackend, pasteSubmitSettle, repaintsScrollback, resolvesTranscriptByCwd, supportsBranch, webglUnsafe } from './harnessRegistry.ts'
import { consoleContentionNotice } from './consoleContention.ts'
import { resolveInputBackend } from './inputBackend.ts'
import { terminalPanePropsEqual } from './terminalPaneMemo.ts'
import { keyChord } from './keys'
import { claims as keymapClaims, setTerminalSelection } from './keymapDispatch.ts'
import { resolvedTheme, terminalThemes, type ThemeName } from './theme'
import { terminalKeyDecision } from './terminalKeys'
import { isTerminalProtocolResponse, shouldSuppressTerminalProtocolResponse } from './terminalProtocol'
import { clampContextMenuLeft, fitMenuInViewport } from './menuPosition'
import {
  RAIL_HOVER_OVERLAY_SELECTOR, RAIL_HOVER_STANDING_IN_BODY_SELECTOR, RAIL_HOVER_STANDING_IN_RAIL_SELECTOR,
  RAIL_HOVER_TERMINAL_CONTROL_SELECTOR, railHoverApplies, railHoverShown,
} from './railHover'
import {
  applicationTouchScroll,
  mobileDragTarget,
  terminalCellAtPoint,
  terminalScrollSteps,
  terminalSelectionSpan,
  terminalWordRange,
  touchWheelDelta,
  type MobileInputSettings,
  type TerminalCell,
} from './mobileInput'
import { isMobileTerminalInput, mobileEnterNeedsPinnedSend, mobileEnterPayload, mobileImeDelta } from './mobileTerminalIme'
import { claimTerminalTextPaste, clipboardImage, copyPreparedText, pasteNeedsManualBracketing, ResilientClipboardProvider, strayPasteBelongsToPane } from './terminalClipboard'
import { currentInsertTarget, noteTerminalFocus } from './insertTarget'
import { captureCopy } from './clipboardHistory'
import { ReplyCopyRequest, type ReplySnapshot } from './replyCopy.ts'
import { resumeCommand } from './resumeCommand'
import { padRingCount, padSlotKeys, railItemDisplayLabel, railItemDisplayMode, railItemVisible, railPadSlotLabel, railPadSlotMode, railPayload, resolveRailRows, type RailBackend, type RailConfig, type RailDevice, type RailEntry, type RailItem } from './commandRail'
import { isRepeatableRailKey } from './railKeyRepeat'
import { RailRepeatKey, useRailKeyRepeat } from './RailRepeatKey'
import { RailPad, useRailPad, type RailPadSlotView } from './RailPad'
import { activeRailModifiers, applyRailModifiers, consumeRailModifiers, EMPTY_RAIL_MODIFIERS, railModifierForItem, railModifierPhase, railModifierPrefix, toggleRailModifier, type RailModifierState } from './railModifiers'
import { activatePromptRailItem, railItemLabel } from './promptRail'
import { usePromptTitles } from './promptTitles'
import { railItemHasIcon, RailItemIcon, SendIcon } from './railIcons'
import { RailStrip } from './RailStrip'
import { RailArrangePanel, type RailArrangeCatalogEntry, type RailArrangeRow } from './RailArrangePanel'
import { railArrangeScopeDetail, railArrangeScopeLabel } from './railArrange'
import { useRailArrange } from './useRailArrange'
import { applyScopedRail } from './railScope'
import { registerRailClearance, remeasureRailClearance } from './railClearance'
import { canHover, currentProfile, currentRailBlob, loadRailConfig, loadResolvedRail, saveRailBlob } from './deviceSettings'
import { APP_TAIL_KEY, VIEWPORT_MEASURE_RETRY_FRAMES, VIEWPORT_SETTLE_MS, appOffTailByDistance, appOwnsTail, attachRegistersViewport, createSurfaceRepairScheduler, createViewportScheduler, effectiveViewportCost, inputResetsAppTail, redrawVisibleTerminal, reflowVisibleTerminalRenderer, restoreTerminalScrollAnchor, scrollTerminalToTail, terminalHostIsVisible, terminalRowsAboveTail, terminalSurface, terminalSurfaceChanged, terminalWidthPolicyFontSize, trackAppTailDistance, claudeHostMaxWidth, claudeWidthCap, claudeWidthCapClamping, type SurfaceRepairScheduler, type TerminalSurface } from './terminalViewport'
import { createWheelPacer, isWheelReportBurst } from './terminalWheelPacing'
import { LINK_PRESS_WITHHELD_PHASE, withholdLinkPress } from './terminalLinkPress'
import { terminalRenderControl } from './terminalRenderPause'
import { adoptsOwnGeometryOnReveal, geometryMatchesFit, letterboxFontSize } from './terminalLetterbox'
import { scaledFontSize } from './uiScale'
import { canvasTextMeasurer, loadTerminalFont, terminalFontAvailability, terminalFontStack } from './terminalFont'
import {
  applyOwnerFrame,
  applyOwnerReleased,
  applyRejectedFrame,
  claimReasonForFocus,
  focusHeldByOtherField,
  inputOwnerNotice,
  shouldReclaimAfterDisplacement,
  shouldReplayRejectedInput,
  UNOWNED,
  type ClaimReason,
  type FocusedField,
  type OwnershipView,
} from './inputOwnership'
import { pendingInputDecision } from './pendingInput'
import { bracketedPaste, composerInsertionParts } from './composerInsertion'
import { deviceIsFocused, PRESENCE_REPORTED_EVENT } from './devicePresence'
import {
  attachmentNeedsManualBracketing,
  attachmentReferenceText,
  attachmentSafeBroadcast,
  canInsertTerminalAttachment,
  MAX_ATTACHMENTS_PER_ACTION,
  type UploadedTerminalAttachment,
} from './terminalAttachments'
import { localPreviewUrl } from './previewLinks'
import { insertionRefusal, settleTerminalInsertion, terminalSubmitSettleMs } from './terminalActions.ts'
import { HANDSHAKE_TIMEOUT_MS, retryDelay, terminalAttachAllowed, watchLiveness, type ConnectionPhase } from './liveness'
import {
  shouldLoadWebgl,
  terminalAttachReadyFrame,
  terminalCursorOptions,
  type ActiveTerminalRenderer,
  type TerminalRendererPreference,
  type WindowsPtyCompatibility,
} from './terminalRenderer'
import {
  isWebglRenderError,
  recordTerminalRenderDiagnostic,
  terminalRenderDiagnosticsEnabled,
} from './terminalRenderDiagnostics'
import { remountDecision, scrollbackRepaintNeeded, surfaceDrifted, terminalFitDrifted, TERMINAL_HEALTH_SWEEP_MS, writePipelineBacklogged, writePipelineStalled } from './terminalHealth'
import {
  INPUT_LATENCY_REPORT_MS,
  TerminalInputLatencyTracker,
  inputEventPerformanceTime,
  watchMainThreadStalls,
  type TerminalInputCapture,
  type TerminalInputSource,
} from './terminalInputDiagnostics'
import { reportPromptSubmitted } from './projectRecency'
import { SOFT_KEYBOARD_EVENT, clampPeekOffset, deepActiveElement, hiddenOutputDeservesPeek, holdSoftKeyboard, inputEndsPeek, lastSoftKeyboardInset, nextPeekOffset, peekToggleVisible, preserveSoftKeyboardAcross, restoreSoftKeyboard, shouldHoldBridgeFocus, softKeyboardDismissals, softKeyboardHolder, softKeyboardInputMode, touchCompatMouseEvent, type PeekTrigger } from './mobileKeyboard'
import { dismissStack } from './dismissStack.ts'
import { useDismissLevel } from './modalFocus'
import { RESERVE_INTENT_WINDOW_MS, nextReserveState, paintedRowCount, reservedKeyboardPx } from './keyboardReserve'
import { MobileTerminalDraft } from './TerminalDraftComposer'
import {
  insertMobileTerminalDraft,
  mobileTerminalDraftStore,
  mobileTerminalInputMode,
  nextMobileTerminalInputMode,
  type MobileTerminalInputMode,
} from './mobileTerminalDraft'
import {
  CARET_COMPOSER_UNREAD_PHASE,
  caretResolverForBackend,
  caretSteerCommand,
  composerRegionForBackend,
  dispatchTerminalMouseTap,
  resolveAnchoredCaretTarget,
  terminalCaretAtPoint,
  terminalTapAction,
  unreadComposerTap,
  type CaretPointerType,
  type TerminalCaretPosition,
} from './terminalCaretPlacement'
import {
  composerTraceSnapshot,
  inputIsTraceablePaste,
  PASTE_TRACE_AFTER_MS,
  PASTE_TRACE_PHASE,
  PASTE_UNCLAIMED_PHASE,
  summarizePastePayload,
  type PasteOrigin,
  type PasteWrite,
} from './pasteTrace'
import { composerIsReadable, readComposerDraft, readComposerState } from './composerText'
import { terminalCaretSnapshot } from './terminalCellSnapshot'
import { ClipboardDropup } from './ClipboardDropup'
import { SkillsDropup } from './SkillsDropup'
import { PromptsDropup } from './PromptsDropup'

type StartupMilestone = 'pane_mounted' | 'socket_open' | 'replay_ready'

/** Which rail drop-up is open, and the button it hangs from. */
type RailDropupState = { kind: 'clipboard' | 'skills' | 'prompts'; anchor: HTMLElement }

/**
 * The pane's normal font size at 100% chrome scale. A letterboxed pane renders below
 * whatever this resolves to, and never above it.
 *
 * Multiplied by the user's UI scale, so terminal type moves with the rest of the
 * interface instead of staying put while everything around it grows. That does change
 * the grid this pane proposes — a bigger font fits fewer columns and rows in the same
 * box — and that proposal is what cross-device arbitration reduces. Intended: it is no
 * different from resizing the window, and the alternative is a device rendering a grid
 * whose type its owner asked to be able to read.
 */
const BASE_FONT_SIZE = 11

/**
 * How long a letterbox must persist before the pane says so.
 *
 * Every ordinary resize letterboxes for a moment: the fit pass re-measures and compares
 * against a `serverGeometry` that is by definition one round trip stale, so the pane
 * draws the old grid until the daemon's `geometry` frame lands. Announcing that would be
 * a chip flickering on every drag. What is worth announcing is the state that does not
 * resolve, which is the bug this notice exists for.
 */
const LETTERBOX_NOTICE_DELAY_MS = 1500
/** How long output must stop for before the keyboard-layout questions are re-asked. */
const KEYBOARD_LAYOUT_SETTLE_MS = 250
/**
 * How long output must stop for before the composer is read for the daemon. Short,
 * because an `empty` reading is what returns a session to deliverable and every
 * repaint retires the last one; long enough that a keystroke's echo, which lands in
 * a frame or two, is read once rather than mid-paint.
 */
const COMPOSER_READING_SETTLE_MS = 120
/**
 * How recently the reader must have typed for output in the hidden half of the grid to be
 * left alone. Typing means they are composing rather than waiting for an answer, and a pane
 * that jumps to the top mid-sentence is worse than one that never moves.
 */
const HIDDEN_OUTPUT_INPUT_GRACE_MS = 1500
/**
 * Vertical travel below which a drag that moved nothing is not worth reporting.
 *
 * A finger resting on the glass delivers a few pixels of jitter per touch event, and a
 * tap that wobbles is not a reader complaining that scrolling is broken.
 */
const MOBILE_DRAG_INERT_MIN_TRAVEL_PX = 40
/**
 * Whether focus needs soft-keyboard handling. A compact desktop layout alone does not
 * justify reserving terminal space for a keyboard that will never open.
 */
const typesWithSoftKeyboard = () => touchInput()

/**
 * How long the Claude width-cap notice stays up after a resize that the cap clamped.
 *
 * The opposite problem to the letterbox notice above, and so the opposite treatment.
 * A letterbox that resolves is not worth announcing, so that one waits; a clamped
 * width never resolves on its own, so this one appears immediately and leaves on a
 * timer instead. Long enough to read a sentence and reach the button, short enough
 * that a user who keeps a wide layout is not told about it forever.
 */
const WIDTH_CAP_NOTICE_MS = 6000

/**
 * Rows one gesture event may forward to an application that holds the mouse.
 *
 * A sanity bound, not a scroll budget: a full-screen flick asks for a dozen rows at most,
 * while a pane measured mid-relayout can report a row height near zero and turn the same
 * finger travel into thousands. The wheel pacer bounds the *rate* those reports leave at;
 * this bounds what a single arithmetic accident can put into it.
 */
const APPLICATION_SCROLL_MAX_ROWS = 64

interface Props {
  session: Session
  onState: (session: Session) => void
  onStartupTiming?: (milestone: StartupMilestone, elapsedMs: number) => void
  startupOrigin?: number
  broadcast: boolean
  scrollback: number
  rendererPreference: TerminalRendererPreference
  /** ConPTY compatibility descriptor from the daemon; undefined off Windows. */
  windowsPty?: WindowsPtyCompatibility
  mobileInput: MobileInputSettings
  /**
   * The chrome scale, applied to this pane's font. Deliberately not in the terminal's
   * construction effect: font size is live-assignable, and rebuilding the terminal (as
   * `scrollback` has to) would drop the socket and replay the whole buffer to change a
   * number xterm will take directly.
   */
  uiScale: number
  /**
   * The configured terminal family list (`terminal_font_family`), `''` for the default
   * stack. Applied live for the same reason as the scale: `fontFamily` is assignable on
   * a running terminal, and xterm re-measures its cells and rebuilds its glyph atlas on
   * the assignment, so nothing about the socket or the buffer has to move.
   */
  fontFamily?: string
  /**
   * Whether this pane is the one on screen in its stack. A false value is a *warm*
   * pane (`warmPanes.ts`): fully live, deliberately kept mounted so returning to it
   * costs no replay, but not being looked at. It therefore has to behave like a
   * minimized window rather than like a visible one — it deregisters its viewport so
   * it cannot reshape the shared PTY, and it never writes the system clipboard.
   *
   * Read through a ref inside the mount effect rather than being one of its
   * dependencies: making it a dependency would dispose and rebuild the terminal on
   * every tab switch, which is the exact cost warm panes exist to remove.
   */
  visible: boolean
  /**
   * The configured Claude width envelope in columns, 0 for none. Applied here rather
   * than in the fit because the cap is a property of the *box*: capping the host and
   * letting FitAddon measure the clamped result keeps xterm, the grid the daemon is
   * told about, and the pixels on screen derived from one number, where a capped
   * column count would leave the host wider than the terminal drawn inside it.
   */
  claudeMaxColumns: number
  /**
   * Whether the Action rail is drawn at all, per device class
   * (`rail_enabled_desktop` / `rail_enabled_mobile`). Absent means on: a daemon
   * predating the keys sends neither, and the rail is the shipped behaviour.
   * Off suppresses the whole rail block including the mobile pinned Send, which
   * is the stated cost of the setting rather than a surprise.
   */
  railEnabled?: { desktop: boolean; mobile: boolean }
  /**
   * `rail_hover_desktop`: the desktop rail lies over the bottom of the terminal and shows
   * only while the pointer is there (`railHover.ts`). Absent means off, which is the
   * in-flow rail every build before the key shipped.
   */
  railHover?: boolean
  /** Write `rail_hover_desktop`, from the rail's own context menu. */
  onRailHoverChange?: (next: boolean) => void
  /** Open Configure Actions from the rail's trailing gear. */
  onConfigureRail?: () => void
  /** Fork this agent conversation into a sibling pane (rail Branch button). */
  onBranch?: () => void
}

function runCommand(command: string) {
  window.dispatchEvent(new CustomEvent('mux:command', { detail: command }))
}

function reportError(message: string) {
  window.dispatchEvent(new CustomEvent('mux:error', { detail: message }))
}

function acceptsTerminalAttachments(session: Session) {
  return isAgentBackend(session.backend)
}

/**
 * The paste write currently being performed, for the trace to read.
 *
 * Set synchronously around the `term.input`/`term.paste` call, and read inside the
 * `onData` handler that same call drives, so the value is never ambiguous and never
 * outlives the stack that set it - including across panes, since only one paste can be
 * mid-write at a time. A plain variable rather than a ref because `pasteIntoTerminal`
 * is a free function shared by callers inside and outside the construction effect.
 */
let activePasteWrite: PasteWrite | null = null

function performPasteWrite(write: PasteWrite, send: () => void) {
  activePasteWrite = write
  try {
    send()
  } finally {
    activePasteWrite = null
  }
}

/**
 * Paste text, bracketing it by hand for any agent harness.
 *
 * xterm wraps a paste only once it has *seen* the child enable bracketed paste, and
 * that mirror goes stale in both directions - see `pasteNeedsManualBracketing`, which
 * is why it is no longer consulted. An agent CLI holds the mode on for its whole life,
 * so the wrapper is always the right bytes for one, and this produces byte-identical
 * output to `term.paste` whenever the mirror was telling the truth.
 *
 * The paste wrapper does not protect a payload's FIRST newline, which is a separate
 * measured defect and is why the leading run is lifted out into key presses ahead of
 * the paste (`composerInsertion.ts`). It goes through `term.input` rather than being
 * prepended to the paste text, because xterm would rewrite it to a bare CR.
 */
function pasteIntoTerminal(term: Terminal, inputBackend: string, text: string, origin: PasteOrigin) {
  // Takes the resolved backend rather than the session, so that a caller inside the
  // terminal's construction effect cannot pass a value captured at mount. That effect
  // is keyed on `session.id` and never re-runs on a promotion, so a `Session` argument
  // there is frozen at `shell` for the whole life of a pane that was promoted into an
  // agent - which is exactly how Shift+Enter and paste bracketing stayed shell-shaped
  // after the promotion landed (measured 2026-08-27). `inputBackendRef` is the live
  // answer; see `terminalPaneMemo.ts` for what keeps it live.
  const { leading, body } = composerInsertionParts(text, inputBackend)
  if (leading) performPasteWrite({ origin, kind: 'leading' }, () => term.input(leading, true))
  if (!body) return
  if (pasteNeedsManualBracketing({ text: body, agentBackend: isAgentBackend(inputBackend) })) {
    // term.input keeps this on the normal onData path, so broadcast membership and
    // the replay guard treat it exactly like a real paste.
    performPasteWrite({ origin, kind: 'payload' }, () => term.input(bracketedPaste(body), true))
    return
  }
  performPasteWrite({ origin, kind: 'payload' }, () => term.paste(body))
}

function mobileClipboardFallback(): boolean {
  return touchInput()
}

/** The focused element, in the shape `focusHeldByOtherField` reads. `.xterm` is what
 *  marks a terminal's own hidden textarea, so a pane still takes focus from another
 *  terminal - only a text field elsewhere in the app holds it off. */
function activeEditableField(): FocusedField {
  const active = document.activeElement
  if (!(active instanceof HTMLElement)) return null
  return { tagName: active.tagName, isContentEditable: active.isContentEditable, inTerminal: !!active.closest('.xterm') }
}

async function pasteBrowserClipboard(term: Terminal, session: Session, inputBackend: string, attach: (files: Blob[]) => Promise<void>): Promise<'attachment'|'text'> {
  if (acceptsTerminalAttachments(session) && typeof navigator.clipboard.read === 'function') {
    try {
      const items = await navigator.clipboard.read()
      const item = items.find(candidate => candidate.types.some(type => type.startsWith('image/')))
      const mediaType = item?.types.find(type => type.startsWith('image/'))
      if (item && mediaType) {
        await attach([await item.getType(mediaType)])
        return 'attachment'
      }
    } catch {
      // Some browsers block the richer Clipboard API while still allowing text reads.
    }
  }
  pasteIntoTerminal(term, inputBackend, await navigator.clipboard.readText(), 'rail')
  return 'text'
}

function TerminalPaneImpl({ session, onState, onStartupTiming, startupOrigin, broadcast, scrollback, rendererPreference, windowsPty, mobileInput, uiScale, fontFamily='', visible, claudeMaxColumns, railEnabled, railHover=false, onRailHoverChange, onConfigureRail, onBranch }: Props) {
  const utilityPane=!!session.plugin_id
  const host = useRef<HTMLDivElement>(null)
  // Held in a ref rather than closed over: every reader below lives inside the
  // terminal's construction effect, which must not re-run just because a font moved.
  const baseFont = scaledFontSize(BASE_FONT_SIZE, uiScale)
  const baseFontRef = useRef(baseFont)
  baseFontRef.current = baseFont
  const applyBaseFontRef = useRef<() => void>(() => {})
  // The family, held the same way and for the same reason as the size. The raw list
  // is kept beside the resolved stack because the availability reading names what the
  // user typed, not the fallback chain behind it.
  const fontStack = terminalFontStack(fontFamily)
  const fontStackRef = useRef(fontStack)
  fontStackRef.current = fontStack
  const fontFamilyRef = useRef(fontFamily)
  fontFamilyRef.current = fontFamily
  const applyFontFamilyRef = useRef<() => void>(() => {})
  const termRef = useRef<Terminal | null>(null)
  const searchRef = useRef<SearchAddon | null>(null)
  // The rail's context menu (desktop only). The terminal body itself has no menu - a
  // right-click there stays out of the surface entirely - so this is the pane's one menu.
  // `rowId` is the rail row the menu was opened on, whose popover "Open all actions" opens.
  const [menu, setMenu] = useState<{ x: number; y: number; rowId: string | null } | null>(null)
  // "Open all actions" from that menu, as a counter per row (`RailStrip.openRequest`).
  const [railPopoverRequest, setRailPopoverRequest] = useState<{ rowId: string; seq: number } | null>(null)
  // Whether the hover-only rail is currently showing. Written by the effect below from
  // `railHoverShown`, and only ever read by the render: every input to the decision lives
  // in refs or in the DOM, so the effect re-reads rather than the render recomputing.
  const [railShown, setRailShown] = useState(false)
  const [dropup, setDropup] = useState<RailDropupState | null>(null)
  const [findOpen, setFindOpen] = useState(false)
  const [findQuery, setFindQuery] = useState('')
  const [findCase, setFindCase] = useState(false)
  const [findResult, setFindResult] = useState<'' | 'match' | 'missing'>('')
  const [connectionState,setConnectionState]=useState<'connecting'|'connected'|'reconnecting'|'ended'>('connecting')
  const [preparedClipboard,setPreparedClipboard]=useState('')
  const [manualClipboard,setManualClipboard]=useState(false)
  const replyCopyRef=useRef(new ReplyCopyRequest())
  replyCopyRef.current.observe(session)
  useEffect(()=>()=>replyCopyRef.current.cancel(),[])
  const [clipboardStatus,setClipboardStatus]=useState('')
  const [manualPaste,setManualPaste]=useState(false)
  const [fileDropActive,setFileDropActive]=useState(false)
  const [attachmentBusy,setAttachmentBusy]=useState(false)
  const [attachmentReady,setAttachmentReady]=useState(false)
  const [approveBusy,setApproveBusy]=useState(false)
  // True while the viewport sits above the newest line. Mirrored in a ref so the
  // per-render tail check can bail without touching component state.
  const [offTail,setOffTail]=useState(false)
  const offTailRef=useRef(false)
  // The same question about the *application's* viewport, which xterm cannot answer. A TUI
  // holding the mouse (Claude) receives a phone's drags as wheel events and scrolls itself,
  // so xterm's buffer never leaves its tail and `offTail` above stays false forever - which
  // is why the chip has only ever appeared in Codex sessions. Nothing reports that scroll
  // back, so the pane totals the scroll it forwards and reads the total as the distance from
  // that viewport's newest line (`trackAppTailDistance`), in the pixels the wheel events
  // carry. Dragging back down spends the same total, which is what takes the chip away for a
  // reader who scrolled their own way back rather than tapping it.
  const [appOffTail,setAppOffTail]=useState(false)
  const appOffTailRef=useRef(false)
  const appTailDistanceRef=useRef(0)
  // Forget that estimate: the application's viewport is on its newest line again, or the
  // viewport the estimate described no longer exists. `reason` is recorded because the
  // estimate is the one part of the chip nothing on screen can be checked against - a chip
  // that outstays the scroll it was raised for, or leaves before it, is only diagnosable
  // from the sequence of distances and the event that reset them.
  const clearAppTail=(reason:string)=>{
    const distance=appTailDistanceRef.current
    appTailDistanceRef.current=0
    if(!appOffTailRef.current)return
    appOffTailRef.current=false
    setAppOffTail(false)
    recordTerminalRenderDiagnostic(session.id,'app_tail_cleared',{reason,distance})
  }
  // Which device may type into this session. Mirrored out of the mount effect so the
  // pane can say "input is on your phone" instead of silently swallowing keystrokes.
  const [inputOwnership,setInputOwnership]=useState<OwnershipView>(UNOWNED)
  const claimInputRef=useRef<(reason:ClaimReason)=>void>(()=>{})
  // Unlike an ordinary claim, the visible Resize/Take over action must measure and
  // register this pane before claiming it. A same-owner claim alone is a renewal and
  // the daemon deliberately performs no geometry work for one.
  const resizeToPaneRef=useRef<()=>void>(()=>{})
  // The grid this pane is rendering when it is not its own fit, as `cols×rows`, or ''
  // (see terminalLetterbox). The size and not just a flag, because when no *other
  // device* holds input there is no owner notice to hang it off, and a pane that
  // silently draws 80x24 into a 125x50 box reads as a broken UI rather than as a
  // session sized elsewhere. `letterboxSettled` below is what keeps that from flashing.
  const [letterboxSize,setLetterboxSize]=useState('')
  const letterboxActive=letterboxSize!==''
  const [letterboxSettled,setLetterboxSettled]=useState(false)
  useEffect(()=>{
    if(!letterboxSize){setLetterboxSettled(false);return}
    const timer=window.setTimeout(()=>setLetterboxSettled(true),LETTERBOX_NOTICE_DELAY_MS)
    return ()=>window.clearTimeout(timer)
  },[letterboxSize])
  // Layout controls the width envelope; the independently resolved profile controls
  // settings. Subscribe to both so a same-layout override refreshes the rail too.
  const [deviceEnvironment,setDeviceEnvironment]=useState(deviceMode)
  const compactLayout=deviceEnvironment.layout==='mobile'
  useEffect(()=>watchDeviceMode(setDeviceEnvironment),[])
  const compactLayoutRef=useRef(compactLayout)
  compactLayoutRef.current=compactLayout
  const widthCap=claudeWidthCap(session.backend,compactLayout,claudeMaxColumns)
  // The cap is invisible from inside the terminal. The grid is correct, the pane is
  // simply narrower than the box holding it, and every symptom of that - a drag that
  // stops widening the text, margin appearing on both sides - reads as the CLI
  // refusing to resize rather than as this app declining to ask it to. So the pane
  // says so, at the drag that raises the question and only then: the notice goes up
  // whenever a width change comes back clamped, and back down a few seconds later,
  // which keeps an explanation from becoming furniture on a layout the user has
  // already accepted. Holds the cap it is describing, or 0 for hidden.
  const [widthCapNotice,setWidthCapNotice]=useState(0)
  const widthCapNoticeTimer=useRef(0)
  const showWidthCapNotice=useRef<(cap:number)=>void>(()=>{})
  showWidthCapNotice.current=(cap:number)=>{
    setWidthCapNotice(cap)
    window.clearTimeout(widthCapNoticeTimer.current)
    widthCapNoticeTimer.current=window.setTimeout(()=>setWidthCapNotice(0),WIDTH_CAP_NOTICE_MS)
  }
  const hideWidthCapNotice=useRef<()=>void>(()=>{})
  hideWidthCapNotice.current=()=>{
    window.clearTimeout(widthCapNoticeTimer.current)
    setWidthCapNotice(0)
  }
  useEffect(()=>()=>window.clearTimeout(widthCapNoticeTimer.current),[])
  // Read from inside the terminal's construction effect, which must not re-run when a
  // setting moves - the pane would drop its socket and replay the whole buffer to
  // change a max-width.
  const widthCapRef=useRef(widthCap)
  widthCapRef.current=widthCap
  // Bumped when another surface edits the shared rail config so this pane re-reads it.
  const [,bumpRailRev]=useState(0)
  useEffect(()=>{const on=()=>bumpRailRev(value=>value+1);window.addEventListener('mux:settings-changed',on);return()=>window.removeEventListener('mux:settings-changed',on)},[])
  // Arranging the rail in place (`useRailArrange.ts`). A mode rather than an ambient gesture:
  // every chip on this rail is a live control - a pad fires from the first pixel of a drag,
  // an arrow repeats on a hold - so a drag that sometimes rearranges and sometimes sends
  // Ctrl+C to a PTY is the one failure this surface cannot afford. While it is on, chips are
  // inert by CSS and the panel above states which scope the edits write to.
  //
  // Declared here, before the config it edits exists, so the deep effects below can end the
  // mode: `save` and the config are handed to it through refs it re-reads per render.
  const arrangeConfigRef=useRef<RailConfig|null>(null)
  const arrangeSaveRef=useRef<(next:RailConfig)=>void>(()=>{})
  const arrange=useRailArrange({
    device:currentProfile(),
    surface:'strip',
    // The fallback is unreachable in practice - the ref is filled every render, and a drop
    // can only land between two of them - but it keeps the getter total rather than asserting.
    config:()=>arrangeConfigRef.current??loadRailConfig(session.project_id),
    save:next=>arrangeSaveRef.current(next),
  })
  const exitArrange=arrange.exit
  // For the listeners bound per session below (the rail's context menu, the hover-only
  // rail), which must not be re-bound on every mode change to read it.
  const arrangingRef=useRef(false)
  arrangingRef.current=arrange.arranging
  // Ending a session is a two-click confirm, and App owns both the armed id and the
  // window that disarms it (`requestKill`). The rail button mirrors that broadcast
  // rather than running a second timer of its own, so its label can never disagree
  // with what the next click will actually do.
  const [killArmed,setKillArmed]=useState(false)
  // Draft text belongs to the session, not this pane instance. The pane is reused across
  // stack tabs and mobile browsers may suspend it, so the bounded device-local registry is
  // authoritative while this state is only the visible editing copy.
  const [mobileDraftOpen,setMobileDraftOpen]=useState(false)
  const mobileDraftOpenRef=useRef(false)
  const [mobileDraftText,setMobileDraftTextState]=useState(()=>mobileTerminalDraftStore.get(session.id))
  const mobileDraftTextRef=useRef(mobileDraftText)
  const [mobileDraftInserting,setMobileDraftInserting]=useState(false)
  const mobileDraftInsertingRef=useRef(false)
  const mobileDraftInsertGenerationRef=useRef(0)
  const [mobileDraftError,setMobileDraftError]=useState('')
  // The pane is rendered unkeyed as the stack's single active child, so Preact
  // reuses this component instance across tab switches rather than remounting it.
  // Every piece of per-session UI state must therefore be cleared explicitly:
  // otherwise "Copy reply" copies (and records into clipboard history) the
  // previous session's reply, and the prepared-clipboard, selection and find
  // state bleed across the switch too.
  useEffect(()=>{
    // Arranging is per-rail and the rail is per-session: a mode left standing across a switch
    // would leave the incoming session's chips inert with no visible reason.
    exitArrange()
    setPreparedClipboard('')
    setManualClipboard(false)
    // The toast carries the selection readout as well as the copy and paste confirmations,
    // so its pending dismissal has to go with it: left running, the previous session's timer
    // would blank a message the new one had just put up.
    if(clipboardStatusTimerRef.current!==null){window.clearTimeout(clipboardStatusTimerRef.current);clipboardStatusTimerRef.current=null}
    clipboardStatusKindRef.current='clipboard'
    setClipboardStatus('')
    setManualPaste(false)
    setFileDropActive(false)
    setAttachmentBusy(false)
    setAttachmentReady(false)
    setFindOpen(false)
    setFindQuery('')
    setFindResult('')
    setKillArmed(false)
    mobileDraftOpenRef.current=false
    setMobileDraftOpen(false)
    const savedDraft=mobileTerminalDraftStore.get(session.id)
    mobileDraftTextRef.current=savedDraft
    setMobileDraftTextState(savedDraft)
    mobileDraftInsertGenerationRef.current+=1
    mobileDraftInsertingRef.current=false
    setMobileDraftInserting(false)
    setMobileDraftError('')
    setInputOwnership(UNOWNED)
    setLetterboxSize('')
    // The pane instance is reused across tab switches, so a notice raised for a Claude
    // session would otherwise sit over the Codex session that replaced it.
    hideWidthCapNotice.current()
    clearAppTail('session_switch')
  },[session.id])
  useEffect(()=>{
    const on=(event:Event)=>setKillArmed((event as CustomEvent<string|null>).detail===session.id)
    window.addEventListener('mux:kill-armed',on)
    return()=>window.removeEventListener('mux:kill-armed',on)
  },[session.id])
  const manualClipboardRef=useRef<HTMLTextAreaElement>(null)
  const manualPasteRef=useRef<HTMLTextAreaElement>(null)
  const attachmentInputRef=useRef<HTMLInputElement>(null)
  const mobileLiveInputRef=useRef<HTMLTextAreaElement>(null)
  const focusTerminalInputRef=useRef<()=>void>(()=>{})
  const focusAfterTerminalActionRef=useRef<()=>void>(()=>{})
  const pasteAttachmentRef=useRef<(text:string,nativeImage:boolean)=>void>(()=>{})
  const attachFilesRef=useRef<(files:Blob[])=>Promise<void>>(async()=>{})
  const attachmentBusyRef=useRef(false)
  const attachmentReadyRef=useRef(false)
  const attachmentOperationRef=useRef(0)
  const activeSessionIdRef=useRef(session.id)
  activeSessionIdRef.current=session.id
  useEffect(()=>{
    attachmentOperationRef.current+=1
    attachmentBusyRef.current=false
    attachmentReadyRef.current=false
  },[session.id])
  // Read/select mode: when on (touch only), tapping the terminal no longer raises the soft
  // keyboard, so you can select, scroll, and paste without it. The ref is what the pointer
  // and focus closures created in the mount effect read at call time.
  const keyboardOffRef=useRef(false)
  const [keyboardOff,setKeyboardOff]=useState(false)
  // How much of this pane the soft keyboard is covering, and whether the reader has asked
  // to look at the top of the grid instead of the composer. Only meaningful while the
  // keyboard is up: with it down the whole grid fits and there is no slice to move.
  const [keyboardInset,setKeyboardInset]=useState(0)
  const keyboardInsetRef=useRef(0)
  // A touch gesture on this pane's grid freezes every keyboard-driven layout answer until it
  // ends. The keyboard going down mid-gesture is not just a keyboard: it hands the reserved
  // strip back, which *resizes xterm*, so the cell the finger is on becomes a different cell
  // halfway through a selection drag. The layers above try hard to stop the keyboard moving
  // at all; this is what makes the outcome the same when they lose. Written from the mount
  // effect's pointer handlers, which run at pointer rate and must not re-render the pane.
  const terminalGestureActiveRef=useRef(false)
  const deferredKeyboardInsetRef=useRef<number|null>(null)
  const flushDeferredKeyboardInsetRef=useRef<()=>void>(()=>{})
  // Android Back hides the IME without blurring its textarea. Track whether focus still
  // represents typing intent separately, so a later rail action can restore focus with
  // `inputmode="none"` instead of treating stale focus as a request to reopen the keyboard.
  const mobileTypingIntentRef=useRef(false)
  // Whether this pane is holding the keyboard's height back out of its own grid, so the
  // keyboard covers dead space instead of conversation (see keyboardReserve.ts). A reserved
  // pane has nothing hidden to peek at, which is why every peek path below reads
  // `effectiveKeyboardInset` rather than the raw inset.
  const [keyboardReserved,setKeyboardReserved]=useState(false)
  const keyboardReservedRef=useRef(false)
  keyboardReservedRef.current=keyboardReserved
  // The pixels held back while reserved, and when that last changed. Refs rather than
  // state because the evaluator runs off a timer inside the mount effect and its own
  // previous answer is an input to the next one.
  const reservePxRef=useRef(0)
  const reserveChangedAtRef=useRef(0)
  // When the reader last moved to type. A reservation is only held while a keyboard is up
  // or one is on its way, and this is the "on its way" half.
  const typingIntentAtRef=useRef(0)
  // Set inside the mount effect. The keyboard opening or closing changes both keyboard-layout
  // answers without producing a single byte of output, so the event has to ask for the pass
  // that output would otherwise have scheduled.
  const scheduleKeyboardSettleRef=useRef<()=>void>(()=>{})
  const effectiveKeyboardInset=keyboardReserved?0:keyboardInset
  // How far the grid is pushed back down inside the slid surface: 0 is the composer, the
  // full inset is the top of the grid, and a drag parks it anywhere between. Held in a ref
  // as well as state because a touch-move writes it at pointer rate and must not wait for
  // a render to read back what it just set.
  const [peekOffset,setPeekOffset]=useState(0)
  const peekOffsetRef=useRef(0)
  const effectiveKeyboardInsetRef=useRef(0)
  effectiveKeyboardInsetRef.current=effectiveKeyboardInset
  // A drag moves the grid every frame; a button press or an auto-move is a jump. Only the
  // jump gets an animation, because a transition on a dragged offset lags the finger.
  const [peekAnimated,setPeekAnimated]=useState(false)
  // Set inside the mount effect: writes the offset straight to the surface element. A drag
  // produces one of these per pointer move, and re-rendering a terminal pane at pointer rate
  // is a frame budget this pane does not have, so state catches up when the gesture ends
  // (`commitPeekOffset`) rather than on every move.
  const paintPeekOffsetRef=useRef<(offset:number)=>void>(()=>{})
  const setPeekOffsetValue=(next:number,animated:boolean)=>{
    if(next===peekOffsetRef.current&&animated===peekAnimated)return
    peekOffsetRef.current=next
    if(animated){setPeekOffset(next);setPeekAnimated(true);return}
    paintPeekOffsetRef.current(next)
  }
  const commitPeekOffset=()=>{
    if(peekOffsetRef.current===peekOffset&&!peekAnimated)return
    setPeekOffset(peekOffsetRef.current)
    setPeekAnimated(false)
  }
  const commitPeekOffsetRef=useRef(commitPeekOffset)
  commitPeekOffsetRef.current=commitPeekOffset
  const setPeekOffsetValueRef=useRef(setPeekOffsetValue)
  setPeekOffsetValueRef.current=setPeekOffsetValue
  const applyPeek=(trigger:PeekTrigger)=>{
    setPeekOffsetValueRef.current(
      nextPeekOffset(peekOffsetRef.current,trigger,effectiveKeyboardInsetRef.current),
      true,
    )
  }
  const applyPeekRef=useRef(applyPeek)
  applyPeekRef.current=applyPeek
  useEffect(()=>{
    const applyKeyboardInset=(inset:number)=>{
      keyboardInsetRef.current=inset
      setKeyboardInset(inset)
      const bridge=mobileLiveInputRef.current
      if(inset<=0){
        mobileTypingIntentRef.current=false
        // A keyboard that has gone outranks a stale intent to raise one, so the pane gives
        // its reserved strip back now rather than at the end of the intent window.
        typingIntentAtRef.current=0
        if(bridge&&typesWithSoftKeyboard())bridge.inputMode='none'
      }else if(bridge&&!keyboardOffRef.current&&!mobileDraftOpenRef.current){
        mobileTypingIntentRef.current=true
        bridge.inputMode='text'
      }
      if(inset<=0)applyPeekRef.current('keyboardClosed')
      scheduleKeyboardSettleRef.current()
    }
    // Held, not dropped: only the newest reading survives a gesture, because the
    // intermediate states no longer exist by the time anything could act on them.
    const onKeyboard=(event:Event)=>{
      const inset=(event as CustomEvent<number>).detail
      if(terminalGestureActiveRef.current){deferredKeyboardInsetRef.current=inset;return}
      applyKeyboardInset(inset)
    }
    flushDeferredKeyboardInsetRef.current=()=>{
      const pending=deferredKeyboardInsetRef.current
      deferredKeyboardInsetRef.current=null
      if(pending!==null&&pending!==keyboardInsetRef.current)applyKeyboardInset(pending)
    }
    window.addEventListener(SOFT_KEYBOARD_EVENT,onKeyboard)
    return()=>{
      window.removeEventListener(SOFT_KEYBOARD_EVENT,onKeyboard)
      flushDeferredKeyboardInsetRef.current=()=>{}
      deferredKeyboardInsetRef.current=null
    }
  },[])
  // A pane that reserved space while peeked would leave the grid pushed down past a
  // keyboard that now covers nothing. Reserving and peeking are alternatives, not layers.
  useEffect(()=>{
    if(keyboardReserved&&peekOffsetRef.current!==0)setPeekOffsetValueRef.current(0,true)
  },[keyboardReserved])
  // Set inside the mount effect; lets a layout change outside the ResizeObserver's reach
  // (the voice strip appearing/vanishing under the terminal) force an xterm re-fit.
  const scheduleFitRef=useRef<()=>void>(()=>{})
  // Last-resort self-repair: a detected-dead write pipeline bumps this epoch, which
  // re-runs the mount effect — a fresh Terminal, socket, and replay. Bounded by
  // `remountDecision` so a poison sequence in the retained buffer (replayed on every
  // rebuild) degrades into one visible error rather than a remount loop.
  const [remountEpoch,setRemountEpoch]=useState(0)
  const remountAttemptsRef=useRef<number[]>([])
  const requestPaneRemount=()=>{
    const decision=remountDecision(remountAttemptsRef.current,Date.now())
    remountAttemptsRef.current=decision.attempts
    if(!decision.allow){
      reportError(t("TerminalPane.f1a037b0c0"))
      return
    }
    reportError(t("TerminalPane.3b8af720dd"))
    setRemountEpoch(epoch=>epoch+1)
  }
  const requestPaneRemountRef=useRef(requestPaneRemount)
  requestPaneRemountRef.current=requestPaneRemount
  // Set inside the mount effect; lets the connection overlay force an immediate attempt
  // instead of leaving the user waiting on a backoff they cannot see.
  const reconnectNowRef=useRef<()=>void>(()=>{})
  // Set inside the mount effect; sends a key that steers this session's view rather than
  // typing into it (jump-to-latest). Deliberately not the `sendKey` path: that one is typing,
  // so it is broadcast to every member, and one pane's scroll position is nobody else's.
  const sendViewKeyRef=useRef<(sequence:string)=>void>(()=>{})
  const lastAutoCopiedSelectionRef=useRef('')
  const clipboardStatusTimerRef=useRef<number|null>(null)
  // Which message is currently in the toast. A selection readout has to be withdrawn the
  // moment the selection goes away, and a clipboard confirmation must not be: it is about
  // something that already happened and runs out its own timer.
  const clipboardStatusKindRef=useRef<'clipboard'|'selection'>('clipboard')
  // The rail element, published to `railClearance` so app-level floating messages can sit
  // above it instead of on it.
  const railRef=useRef<HTMLDivElement>(null)
  const stateRef=useRef(session.state)
  stateRef.current=session.state
  const backendRef=useRef(session.backend)
  backendRef.current=session.backend
  // The backend whose *input encoding* applies, which leads `backend` by the
  // length of an unpromoted launch. Kept as its own ref beside the real one so
  // a handler has to name which question it is asking (`inputBackend.ts`).
  const inputBackendRef=useRef(resolveInputBackend(session))
  inputBackendRef.current=resolveInputBackend(session)
  // Drops this pane's WebGL surface, if it has one. The one backend-dependent choice a
  // live ref cannot repair: the renderer is selected once, at construction, so a pane
  // that mounted as a shell chose WebGL and a promotion cannot un-choose it from inside
  // the effect that made the decision.
  const dropWebglRef=useRef<(reason: string)=>void>(()=>{})
  // An ended or recovered pane has no child to receive keystrokes. The daemon
  // refuses the write either way, so this is not what makes it safe — it is what
  // stops a pane the operator is reading from filling the socket with input it
  // will only be told about in a refusal, and from claiming the keyboard away
  // from a live pane on another device while doing it.
  const readOnlyRef=useRef(false)
  readOnlyRef.current=session.state==='exited'||session.state==='crashed'
  const broadcastRef = useRef(broadcast)
  broadcastRef.current = broadcast
  // A warm pane is mounted and live while hidden, so "is this pane being looked at"
  // is a second, independent axis from `document.hidden`. Everything that used to
  // ask the document alone now asks `paneIsHidden`, which is either.
  const visibleRef = useRef(visible)
  // Set inside the mount effect; re-registers or deregisters this pane's viewport
  // when it is shown or hidden, and repaints on the way back in.
  const paneVisibilityRef = useRef<(next:boolean)=>void>(()=>{})
  useEffect(()=>{
    if(visibleRef.current===visible)return
    visibleRef.current=visible
    paneVisibilityRef.current(visible)
  },[visible])

  const prepareClipboardFallback = (text:string) => {
    setPreparedClipboard(text)
    setManualClipboard(mobileClipboardFallback())
    requestAnimationFrame(()=>{manualClipboardRef.current?.focus();manualClipboardRef.current?.select()})
  }
  const showClipboardStatus = (message:string,kind:'clipboard'|'selection'='clipboard') => {
    clipboardStatusKindRef.current=kind
    setClipboardStatus(message)
    if(clipboardStatusTimerRef.current!==null)window.clearTimeout(clipboardStatusTimerRef.current)
    clipboardStatusTimerRef.current=window.setTimeout(()=>setClipboardStatus(''),1800)
  }
  /** The selection readout, in the toast the copy and paste confirmations already use.
   *
   *  It used to ride the last rail row, where it did not fit: the trailing cluster does not
   *  shrink and the readout was capped at 34vw, so in a pane narrower than that it pushed
   *  the chips out of the row entirely. Here it is over the terminal, flush on the rail's
   *  top edge, and it takes no pointer events - and it inherits the confirmations' dismissal
   *  timer, so a readout is a glance rather than something parked on the last output line
   *  for as long as the selection lives. A drag keeps refreshing it, so it stays up for the
   *  whole gesture and fades from where the gesture ended. */
  const showSelectionStatus = (text:string) => {
    showClipboardStatus(t("TerminalPane.fe486d58c1", { value1: text.length.toLocaleString(uiLocale.value), value2: (mobileInput.autoCopySelection) ? 'yes' : 'no' }), 'selection')
  }
  /** Withdraw the readout when the selection clears, but never a clipboard confirmation. */
  const clearSelectionStatus = () => {
    if(clipboardStatusKindRef.current!=='selection')return
    if(clipboardStatusTimerRef.current!==null){window.clearTimeout(clipboardStatusTimerRef.current);clipboardStatusTimerRef.current=null}
    setClipboardStatus('')
  }

  attachFilesRef.current=async(files:Blob[])=>{
    if(!acceptsTerminalAttachments(session)){
      reportError(t("TerminalPane.4b0243ed64"))
      return
    }
    if(['exited','crashed'].includes(session.state)){
      reportError(t("TerminalPane.b2be09fde0"))
      return
    }
    if(!canInsertTerminalAttachment(session.state,attachmentReadyRef.current)||!termRef.current){
      reportError(t("TerminalPane.c18b7c133d"))
      return
    }
    if(!files.length)return
    if(files.length>MAX_ATTACHMENTS_PER_ACTION){
      reportError(t("TerminalPane.e74ac74b6b", { value1: MAX_ATTACHMENTS_PER_ACTION }))
      return
    }
    if(attachmentBusyRef.current){
      reportError(t("TerminalPane.dcaa52d678"))
      return
    }
    const operation=++attachmentOperationRef.current
    const startedSession=session.id
    attachmentBusyRef.current=true
    setAttachmentBusy(true)
    const uploaded:UploadedTerminalAttachment[]=[]
    const failures:string[]=[]
    try{
      for(let index=0;index<files.length;index+=1){
        const file=files[index] as File
        const subtype=file.type.split('/',2)[1]||'bin'
        const filename=file.name?.trim()||`clipboard.${subtype}`
        showClipboardStatus(t("TerminalPane.f42e9ba91c", { value1: index+1, length: files.length }))
        const form=new FormData()
        form.append('file',file,filename)
        try{
          uploaded.push(await uploadTerminalAttachment<UploadedTerminalAttachment>(`/api/sessions/${startedSession}/attachments`,form))
        }catch(cause){
          failures.push(cause instanceof Error?cause.message:`${filename} failed`)
        }
        if(activeSessionIdRef.current!==startedSession||attachmentOperationRef.current!==operation)return
      }
      const pathReferences:string[]=[]
      for(const item of uploaded){
        if(item.kind==='image')pasteAttachmentRef.current(item.reference,true)
        else pathReferences.push(item.path)
      }
      const pathText=attachmentReferenceText(pathReferences)
      if(pathText)pasteAttachmentRef.current(pathText,false)
      if(uploaded.length)showClipboardStatus(t("TerminalPane.b652aebf6f", { length: uploaded.length, value2: (uploaded.length===1) ? 'yes' : 'no' }))
      if(failures.length)reportError(t("TerminalPane.6bd1e6b5f1", { value1: failures.length, value2: (failures.length===1) ? 'yes' : 'no', value3: failures.at(-1) }))
    }finally{
      if(attachmentOperationRef.current===operation){
        attachmentBusyRef.current=false
        setAttachmentBusy(false)
      }
    }
  }

  useEffect(() => () => {
    if(clipboardStatusTimerRef.current!==null)window.clearTimeout(clipboardStatusTimerRef.current)
  }, [])

  // A drop-up holds a direct reference to its trigger, so a session switch closes it before
  // the old rail unmounts and leaves the overlay anchored to a detached node.
  useEffect(() => { setDropup(null) }, [session.id])

  useEffect(() => {
    const openFind = (event: Event) => {
      if ((event as CustomEvent<string | null>).detail !== session.id) return
      setFindOpen(true)
      setMenu(null)
    }
    window.addEventListener('mux:terminal-find', openFind)
    return () => window.removeEventListener('mux:terminal-find', openFind)
  }, [session.id])

  useEffect(() => {
    if (!menu) return
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null
    const frame = requestAnimationFrame(() => document.querySelector<HTMLButtonElement>('.terminal-menu button:not(:disabled)')?.focus())
    const dismissOutside = (event: PointerEvent) => {
      const target = event.target
      if (!(target instanceof Element) || !target.closest('.terminal-menu')) setMenu(null)
    }
    const dismissEscape = (event: KeyboardEvent) => {
      if (isComposingKey(event)) return

      if (event.key !== 'Escape') return
      event.preventDefault()
      event.stopPropagation()
      setMenu(null)
    }
    const navigate = (event: KeyboardEvent) => {
      if (isComposingKey(event)) return

      if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return
      const buttons = [...document.querySelectorAll<HTMLButtonElement>('.terminal-menu button:not(:disabled)')]
      if (!buttons.length) return
      event.preventDefault()
      const current = buttons.indexOf(document.activeElement as HTMLButtonElement)
      const next = event.key === 'Home' ? 0 : event.key === 'End' ? buttons.length - 1
        : (Math.max(current, 0) + (event.key === 'ArrowDown' ? 1 : -1) + buttons.length) % buttons.length
      buttons[next].focus()
    }
    document.addEventListener('pointerdown', dismissOutside)
    window.addEventListener('keydown', dismissEscape, true)
    window.addEventListener('keydown', navigate, true)
    return () => {
      cancelAnimationFrame(frame)
      document.removeEventListener('pointerdown', dismissOutside)
      window.removeEventListener('keydown', dismissEscape, true)
      window.removeEventListener('keydown', navigate, true)
      previous?.focus()
    }
  }, [menu])

  useEffect(() => {
    if (!host.current) return
    // Either axis hides this pane: the browser tab is in the background, or this pane
    // is a warm one behind another tab in its own stack. Nothing downstream cares
    // which — a hidden pane must not size the PTY, claim the keyboard, or write the
    // system clipboard, and both cases are hidden for exactly those purposes.
    const paneIsHidden = () => document.hidden || !visibleRef.current
    const reportStartup = (milestone: StartupMilestone) => {
      if (startupOrigin !== undefined) onStartupTiming?.(milestone, performance.now() - startupOrigin)
    }
    reportStartup('pane_mounted')
    const mobileTerminalInput = isMobileTerminalInput()
    const term = new Terminal({
      cursorBlink: true, cursorStyle: 'bar', fontFamily: fontStackRef.current,
      ...terminalCursorOptions(mobileTerminalInput),
      fontSize: baseFontRef.current, fontWeight: '600', fontWeightBold: '600', lineHeight: 1.2, scrollback, allowProposedApi: true,
      screenReaderMode: false,
      // Passed at construction, not assigned later: below ConPTY build 21376 this
      // both disables reflow and installs the wrapped-line heuristic in the parser,
      // so bytes written before it is set would keep wrong wrap flags for the rest
      // of the buffer's life. `undefined` leaves xterm's cross-platform defaults.
      ...(windowsPty ? { windowsPty } : {}),
      theme: terminalThemes[resolvedTheme((document.documentElement.dataset.themeSelection || 'dark') as ThemeName)],
    })
    const fit = new FitAddon()
    const search = new SearchAddon()
    term.loadAddon(fit)
    term.loadAddon(search)
    const openUri=(event:MouseEvent,uri:string)=>{
      if(event.ctrlKey&&!event.altKey&&!event.metaKey&&!event.shiftKey){
        event.preventDefault()
        void routePluginLink(uri,{project_id:session.project_id,session_id:session.id})
          .then(handled=>{if(!handled)window.open(uri,'_blank','noopener,noreferrer')})
          .catch(error=>reportError(error instanceof Error?error.message:String(error)))
        return
      }
      const previewUrl=localPreviewUrl(uri)
      if(previewUrl){
        event.preventDefault()
        window.dispatchEvent(new CustomEvent('mux:open-terminal-preview',{detail:{sessionId:session.id,url:previewUrl,original:uri}}))
        return
      }
      window.open(uri,'_blank','noopener,noreferrer')
    }
    // Whether the pointer is on a link xterm would activate, kept by xterm itself: both
    // callbacks fire as its current link changes, including when a repaint removes it.
    let pointerOverLink=false
    const enterLink=()=>{pointerOverLink=true}
    const leaveLink=()=>{pointerOverLink=false}
    term.loadAddon(new WebLinksAddon(openUri,{hover:enterLink,leave:leaveLink}))
    // WebLinksAddon only matches URLs that appear as literal text. An OSC 8
    // hyperlink carries its destination out of band and renders as a label, so a
    // loopback server announced that way had no clickable route to a Preview at
    // all — which is exactly how a Codex TUI renders `[label](http://127.0.0.1:…)`.
    // Both link kinds now resolve through the same handler.
    term.options.linkHandler={activate:openUri,hover:enterLink,leave:leaveLink}
    term.loadAddon(new ClipboardAddon(undefined,new ResilientClipboardProvider(
      prepareClipboardFallback,
      reportError,
      undefined,
      // Drop OSC 52 clipboard writes that arrive from replayed scrollback (a cold
      // attach replays the buffer through term.write) or while this pane is not the
      // one being looked at. Only a live, visible copy should reach the system
      // clipboard — and a warm pane is exactly a live session writing into a tab the
      // user is not on. `replaying` is declared below but is only read when a
      // sequence actually arrives, long after connect() runs.
      () => replaying || paneIsHidden(),
    )))
    term.loadAddon(new Unicode11Addon())
    term.unicode.activeVersion = '11'
    termRef.current = term
    searchRef.current = search
    term.open(host.current)
    // On a touch device the IME bridge below is the *only* element allowed to raise the soft
    // keyboard, and this is what makes that true rather than merely intended. xterm's own
    // `mousedown` handler is `preventDefault(); this.focus()`, which focuses this helper
    // textarea — so any press reaching xterm raised the keyboard for a gesture that may not
    // have been a tap, and then hid the damage: the helper is a textarea, so it reads as a
    // field legitimately holding the keyboard, `softKeyboardLost` answered "nothing was
    // lost", and `restoreSoftKeyboard` declined to repair anything while mobile input had
    // quietly stopped being routed through the bridge. `inputmode="none"` costs xterm
    // nothing here — mobile typing never goes through this element — and it closes every
    // such path at once, including the ones nobody has enumerated. It also stops App's
    // `armPending` treating that focus as a keyboard on its way and reserving space for it.
    if(typesWithSoftKeyboard()&&term.textarea)term.textarea.inputMode='none'
    // Warm panes keep parsing but must not keep rendering: see terminalRenderPause.ts.
    // Created once — renderer swaps (WebGL load, DOM fallback) replace the renderer
    // inside the same RenderService, so the control stays valid across them.
    const renderControl = terminalRenderControl(term)
    let normalFontSize = baseFontRef.current
    const proposeNormalDimensions = (restoreFont: boolean) => {
      const previousFont = term.options.fontSize ?? baseFontRef.current
      const base = baseFontRef.current
      term.options.fontSize = base
      let proposed = fit.proposeDimensions()
      if (proposed && Number.isFinite(proposed.cols) && Number.isFinite(proposed.rows)) {
        normalFontSize = terminalWidthPolicyFontSize(
          backendRef.current,
          mobileLayout(),
          proposed.cols,
          base,
        )
        if (normalFontSize !== base) {
          term.options.fontSize = normalFontSize
          proposed = fit.proposeDimensions()
        }
      }
      if (restoreFont) term.options.fontSize = previousFont
      return proposed && Number.isFinite(proposed.cols) && Number.isFinite(proposed.rows)
        ? proposed
        : undefined
    }
    const fitVisiblePane = () => {
      if (!terminalHostIsVisible(host.current)) return false
      const proposed = proposeNormalDimensions(false)
      if (!proposed) return false
      if (term.cols !== proposed.cols || term.rows !== proposed.rows) {
        term.resize(proposed.cols, proposed.rows)
      }
      return true
    }
    const mobileLiveInput=mobileTerminalInput?mobileLiveInputRef.current:null
    // The live-input textarea is uncontrolled, and switching stack tabs re-runs this
    // effect against the *same* DOM node (the pane is rendered unkeyed as the stack's
    // only active child, so Preact reuses the instance). The IME delta baseline below
    // starts empty on every run, so any text left in the element would be re-sent in
    // full on the next keystroke — duplicating the composer contents, or leaking the
    // previous tab's text into this session. Element and baseline must start in sync.
    if(mobileLiveInput){
      mobileLiveInput.value=''
      mobileLiveInput.inputMode=softKeyboardInputMode(typesWithSoftKeyboard(),keyboardInsetRef.current,mobileTypingIntentRef.current)
    }
    let mobileCursorInitialized=false
    const focusTerminalInput=(typingIntent=true)=>{
      if(keyboardOffRef.current||mobileDraftOpenRef.current)return
      if(mobileLiveInput){
        mobileTypingIntentRef.current=typingIntent
        // The earliest honest signal that a keyboard is coming. The reservation has to be
        // in place before it finishes animating in, or the grid it was meant to pre-size
        // is already full and the shrink is refused.
        if(typingIntent){
          typingIntentAtRef.current=Date.now()
          scheduleKeyboardSettleRef.current()
        }
        mobileLiveInput.inputMode=softKeyboardInputMode(typesWithSoftKeyboard(),keyboardInsetRef.current,typingIntent)
        // xterm does not render any cursor until its own textarea has received focus
        // once. Claude normally initializes it by entering the alternate screen, but
        // Codex stays on the normal screen. Briefly focus xterm on the first user
        // focus, then hand focus to the native IME bridge that actually receives input.
        if(typingIntent&&!mobileCursorInitialized){term.focus();mobileCursorInitialized=true}
        mobileLiveInput.focus({preventScroll:true})
        const end=mobileLiveInput.value.length
        mobileLiveInput.setSelectionRange(end,end)
      }else term.focus()
    }
    focusTerminalInputRef.current=()=>focusTerminalInput(true)
    // Synthetic terminal actions preserve the keyboard state they found. Refocusing with
    // `inputmode="none"` is intentional: unlike a blur-only fix it keeps physical-keyboard
    // input routed to the terminal and also covers Android Back's focused-but-hidden IME.
    focusAfterTerminalActionRef.current=()=>focusTerminalInput(mobileTypingIntentRef.current||keyboardInsetRef.current>0)
    // Attachment paths are always unicast. xterm fires onData synchronously from
    // paste/input, so this depth marker reaches the ordinary input path without
    // bypassing its replay guard or bracketed-paste handling.
    let attachmentPasteDepth=0
    // Cursor steering and synthesized touch mouse reports also stay on xterm's normal
    // onData path. Their depth markers make them unicast and distinguish them from a
    // real keystroke, which cancels an in-flight placement immediately.
    let caretPlacementInputDepth=0
    let syntheticMouseInputDepth=0
    let cancelCaretPlacement=()=>{}
    pasteAttachmentRef.current=(text,nativeImage)=>{
      attachmentPasteDepth+=1
      try{
        if(attachmentNeedsManualBracketing(nativeImage,isAgentBackend(inputBackendRef.current)))performPasteWrite({origin:'attachment',kind:'payload'},()=>term.input(bracketedPaste(text),true))
        else if(nativeImage)performPasteWrite({origin:'attachment',kind:'payload'},()=>term.paste(text))
        else pasteIntoTerminal(term,inputBackendRef.current,text,'attachment')
      }finally{
        attachmentPasteDepth-=1
      }
      focusAfterTerminalActionRef.current()
    }
    const onTheme = (event: Event) => {
      const name = (event as CustomEvent<Exclude<ThemeName,'system'>>).detail
      term.options.theme = terminalThemes[name]
    }
    window.addEventListener('mux:theme', onTheme)
    term.attachCustomKeyEventHandler(event => {
      // Let xterm's composition engine own IME keys, even while a leader was armed.
      if (isComposingKey(event)) return true
      // The pane no longer resolves commands itself: with multi-chord sequences it
      // cannot, because `p` alone says nothing about whether a leader is armed. It
      // asks the one owner of that state (`keymapDispatch`) whether swe-mux is
      // claiming the key, swallows it if so, and leaves the dispatch to App's
      // window handler - which sees the same event a moment later.
      setTerminalSelection(term.hasSelection())
      const decision = terminalKeyDecision(event, keymapClaims(keyChord(event)), term.hasSelection(), inputBackendRef.current)
      if (decision.kind === 'sendInput') {
        event.preventDefault()
        // term.input keeps the write on the normal onData path, so broadcast membership
        // and the replay guard treat it exactly like a typed key.
        term.input(decision.data, true)
        return false
      }
      if (decision.kind === 'claimed') {
        // Not `stopPropagation`: App's window handler is the dispatcher now, and
        // it has to see this event. Only xterm is stopped, which is the whole job.
        event.preventDefault()
        return false
      }
      if (decision.kind === 'browserPaste') {
        // Suppress xterm's Ctrl+V control byte but leave the browser default untouched.
        // The resulting native paste event is the single owner of clipboard payloads.
        return false
      }
      if (decision.kind === 'copySelection') {
        const text = term.getSelection()
        captureCopy(text, 'terminal')
        void copyPreparedText(text).then(copied => {
          if (copied) term.clearSelection()
          else prepareClipboardFallback(text)
        })
        return false
      }
      return true
    })
    let socket:WebSocket|null=null
    let reconnectTimer:number|undefined
    let reconnectAttempt=0
    let reconnectReplay=false
    let disposed=false
    // Connection-attempt bookkeeping for the liveness watcher: when the current attempt
    // started, when the backoff retry is due, and the watchdog that fails a handshake
    // which never completes (see liveness.ts for why that is the important case).
    let attemptStartedAt:number|null=null
    let nextAttemptAt:number|null=null
    let handshakeTimer:number|undefined
    let replaying = false
    let replayEndReceived = false
    let replayAllowsTerminalResponses = false
    let pendingReplayWrites = 0
    // The daemon ring position this pane has parsed up to: the anchor from the last
    // `replay_end` plus every live byte since. Offered as `since` on the next attach so
    // a reconnect appends only what was missed instead of resetting the terminal —
    // which is what used to truncate a pane to one replay window's worth of scrollback
    // on every tab switch or minimize. Exact because live binary frames are the ring's
    // own bytes in order; a `gap` frame (dropped chunks) breaks the count, so it nulls
    // the cursor until the resync's `replay_end` re-anchors it.
    let serverPosition: number | null = null
    // The stream that cursor counts (`replay_end.stream`), offered with it: a
    // position from one incarnation of a session can land inside another's range,
    // and only the pair lets the daemon refuse to answer it with a delta.
    let serverStream: string | null = null
    // The ring position xterm has *parsed* up to, as opposed to received: the
    // screen a composer reading describes. `replayAnchor` is where it lands when a
    // replay finishes parsing, and `cursorEpoch` retires the callbacks of bytes
    // written before a reset or a gap.
    let parsedPosition: number | null = null
    let replayAnchor: number | null = null
    let cursorEpoch = 0
    let composerReadingTimer: number | undefined
    let lastComposerReadingKey = ''
    // One transcript restatement per parsed buffer: set when this pane asks the daemon
    // for a repaint pulse, cleared only where `term.reset()` discards what was parsed
    // (a reconnect or resync replay), so a short transcript cannot re-request forever.
    let scrollbackRepaintRequested = false
    // Write-pipeline liveness: byte arrival vs parse progress. A parser exception
    // kills xterm's write loop without any event this pane could subscribe to, so
    // the health sweep compares these two clocks instead (`writePipelineStalled`).
    let lastBytesAt: number | null = null
    let lastParsedAt: number | null = null
    // Unlike WebSocket delivery, xterm's write callback means the bytes reached the
    // parser. Acknowledging that boundary lets the daemon cap the queue ahead of echo.
    const pendingLiveWrites: { bytes: number; at: number }[] = []
    let pendingLiveWriteBytes = 0
    let outputAckBytes = 0
    let outputAckTimer: number | undefined
    let outputAckSocket: WebSocket | null = null
    // Keystrokes typed while the buffer replays. Returning to a tab always re-attaches
    // (and a long absence reconnects), so the tap-and-type right after coming back lands
    // mid-replay; sending it then would race the replayed bytes, and dropping it loses
    // characters the mobile IME baseline has already advanced past. Hold and flush in order.
    const pendingUserInput: { data: string; broadcast: boolean; capture: TerminalInputCapture | null }[] = []
    let pendingUserInputLength = 0
    const inputLatency = new TerminalInputLatencyTracker()
    const inputTextEncoder = new TextEncoder()
    let pendingInputCapture: { eventAt: number; source: TerminalInputSource } | null = null
    let lastHumanInputAt: number | null = null
    let currentGeneration = session._snapshot_generation || ''
    let currentRevision = session._snapshot_generation ? Number(session._snapshot_revision ?? -1) : -1
    let exitWritten = false
    let fitFrame = 0
    let redrawFrame = 0
    let visibilityFrame = 0
    let surfaceConfirmTimer: number | undefined
    let surfaceRepair: SurfaceRepairScheduler | null = null
    let invalidateAtlasOnRedraw = false
    let webgl: WebglAddon | null = null
    let activeRenderer: ActiveTerminalRenderer = 'dom'
    let awaitingFullRedraw = false
    const diagnoseRender = terminalRenderDiagnosticsEnabled
      ? (phase: string, detail?: Record<string, unknown>) => recordTerminalRenderDiagnostic(session.id, phase, detail)
      : undefined
    // Repairs are the one diagnostic class that must reach the daemon even when the
    // opt-in in-page ring buffer is off: they happen in production browsers, and
    // whether each repair layer still fires is what decides its future. The daemon
    // allowlists the phases and rate-limits per session; the local throttle only
    // keeps a pathological repair loop from flooding the socket.
    let lastRepairReportAt = 0
    const reportRepair = (phase: string, detail?: Record<string, unknown>) => {
      diagnoseRender?.(phase, detail)
      if (socket?.readyState !== WebSocket.OPEN) return
      const now = performance.now()
      if (now - lastRepairReportAt < 1000) return
      lastRepairReportAt = now
      socket.send(JSON.stringify({ type: 'client_diagnostic', phase, detail }))
    }
    const lastInputDiagnosticReportAt = new Map<string, number>()
    const reportInputDiagnostic = (phase: string, detail?: Record<string, unknown>) => {
      diagnoseRender?.(phase, detail)
      if (socket?.readyState !== WebSocket.OPEN) return
      const now = performance.now()
      // Never reported is not "reported at time zero": `now` counts from page load, so a
      // zero default dropped every first report in the page's opening second.
      if (now - (lastInputDiagnosticReportAt.get(phase) ?? -Infinity) < 1000) return
      lastInputDiagnosticReportAt.set(phase, now)
      socket.send(JSON.stringify({
        type: 'client_diagnostic',
        phase,
        detail: {
          ...detail,
          device: currentProfile(),
          owner: ownsInput,
          paneHidden: paneIsHidden(),
          online: navigator.onLine,
          replaying,
          socketBufferedBytes: socket.bufferedAmount,
          pendingOutputBytes: pendingLiveWriteBytes,
          renderer: activeRenderer,
        },
      }))
    }
    // The paste-trace instrument (pasteTrace.ts): one bounded, content-carrying
    // record per paste — payload shape plus the composer and cursor before the
    // paste and after its echo settles — for the caret-lands-short-of-the-tail
    // field report that never survives until someone can look at it live.
    const tracePaste = (data: string, write: PasteWrite | null, captureSource: TerminalInputSource | null) => {
      const readRegion = composerRegionForBackend(backendRef.current)
      if (!readRegion) return
      const payload = summarizePastePayload(data)
      const before = composerTraceSnapshot(terminalCaretSnapshot(term), readRegion)
      // Which control produced the paste, and what xterm believed about the child's
      // bracketed-paste mode while producing it. Without the first, a report naming
      // Ctrl+V can be neither confirmed nor refuted from the stored traces - every
      // path arrives here as the same wrapped payload. Without the second, a paste
      // that went out wrong because the mirror was lying is indistinguishable from a
      // healthy one, since `bracketed` above only says what these bytes carried, not
      // whether the child was going to honour it. `origin: null` means the bytes did
      // not come from the pane's own paste path at all, which is itself the finding.
      const provenance = {
        origin: write?.origin ?? null,
        captureSource,
        bracketedPasteMode: term.modes.bracketedPasteMode,
        backend: backendRef.current,
      }
      window.setTimeout(() => {
        if (disposed) return
        const after = composerTraceSnapshot(terminalCaretSnapshot(term), readRegion)
        reportInputDiagnostic(PASTE_TRACE_PHASE, {
          afterMs: PASTE_TRACE_AFTER_MS,
          ...provenance,
          payload,
          before,
          after,
        })
      }, PASTE_TRACE_AFTER_MS)
    }
    const stopInputStallWatch = watchMainThreadStalls(stall => {
      if (lastHumanInputAt === null || paneIsHidden()) return
      const inputAgeAtStart = stall.startedAt - lastHumanInputAt
      if (inputAgeAtStart < 0 || inputAgeAtStart > 10_000) return
      reportInputDiagnostic('input_main_thread_stall', {
        durationMs: stall.durationMs,
        inputAgeAtStartMs: Math.round(inputAgeAtStart),
      })
    })
    const flushOutputAck = (source = outputAckSocket) => {
      if (!source || socket !== source || source.readyState !== WebSocket.OPEN) return
      // A retained warm pane is not interactive. Withhold credit after its first
      // bounded window so busy hidden agents do not keep consuming the UI thread.
      if (paneIsHidden()) return
      const bytes = outputAckBytes
      outputAckBytes = 0
      if (bytes > 0) source.send(JSON.stringify({ type: 'output_ack', bytes }))
    }
    const acknowledgeParsedOutput = (source: WebSocket, byteCount: number) => {
      if (socket !== source || source.readyState !== WebSocket.OPEN) return
      if (outputAckSocket !== source) {
        if (outputAckTimer !== undefined) window.clearTimeout(outputAckTimer)
        outputAckSocket = source
        outputAckBytes = 0
        outputAckTimer = undefined
      }
      outputAckBytes += byteCount
      if (outputAckTimer !== undefined) return
      // Collapse adjacent xterm callbacks into one small control frame. Sixteen
      // milliseconds still keeps the daemon credit window tight enough for echo.
      outputAckTimer = window.setTimeout(() => {
        outputAckTimer = undefined
        flushOutputAck(source)
      }, 16)
    }
    const renderDiagnostic = terminalRenderDiagnosticsEnabled ? term.onRender(event => {
      if (!awaitingFullRedraw) return
      awaitingFullRedraw = false
      diagnoseRender?.('full_redraw_rendered', {
        start: event.start,
        end: event.end,
        cols: term.cols,
        rows: term.rows,
        renderer: activeRenderer,
      })
    }) : null
    // Always registered, not diagnostics-gated: a WebGL renderer failure in a
    // production browser is precisely the event the durable repair log exists for.
    const onRenderError = (event: ErrorEvent) => {
      if (!isWebglRenderError(event)) return
      reportRepair('webgl_render_error', { message: event.message, renderer: activeRenderer })
    }
    window.addEventListener('error', onRenderError)
    const reportTerminalState = () => {
      if (socket?.readyState !== WebSocket.OPEN) return
      socket.send(JSON.stringify({ type: 'terminal_state', mode: term.buffer.active.type }))
    }
    // What this pane's own screen shows in the composer, for the daemon
    // (`composer_input.py`). Delivery readiness takes an `empty` reading as proof
    // the composer holds nothing - which is what lets a session whose operator
    // typed and then deleted take a queued message again - and the sidebar's
    // unsent-input mark is corrected from it. So a reading is sent only for a screen
    // that is the whole stream: nothing received and still unparsed, and the
    // position counted in the stream the daemon named. The daemon refuses anything
    // that is not current where it stands, and the next parse sends another.
    const resetParsedCursor = () => {
      parsedPosition = null
      replayAnchor = null
      cursorEpoch += 1
      lastComposerReadingKey = ''
    }
    const reportComposerReading = () => {
      composerReadingTimer = undefined
      if (disposed || replaying || socket?.readyState !== WebSocket.OPEN) return
      if (parsedPosition === null || serverStream === null || parsedPosition !== serverPosition) return
      if (pendingLiveWrites.length) return
      const backend = backendRef.current
      if (!composerIsReadable(backend)) return
      const reading = readComposerState(backend, terminalCaretSnapshot(term))
      const key = `${reading.state}:${reading.chars}:${parsedPosition}:${serverStream}:${term.cols}x${term.rows}`
      if (key === lastComposerReadingKey) return
      lastComposerReadingKey = key
      socket.send(JSON.stringify({
        type: 'composer_reading',
        state: reading.state,
        chars: reading.chars,
        position: parsedPosition,
        stream: serverStream,
        cols: term.cols,
        rows: term.rows,
      }))
    }
    // Trailing, so a repainting CLI is read once it settles rather than once per
    // write: a reading of a frame half-drawn would be refused or, worse, wrong.
    const scheduleComposerReading = () => {
      if (composerReadingTimer !== undefined) window.clearTimeout(composerReadingTimer)
      composerReadingTimer = window.setTimeout(reportComposerReading, COMPOSER_READING_SETTLE_MS)
    }
    const bufferChange = term.buffer.onBufferChange(() => {
      cancelCaretPlacement()
      reportTerminalState()
      // An alternate-screen switch is the application that owned the tracked viewport
      // starting or exiting, so the estimate describes a viewport that is no longer on
      // screen. `syncTail` answers for whatever replaced it.
      clearAppTail('buffer_switch')
    })
    // Jump-to-latest state. Scrolling up on a phone leaves no cheap way back to
    // the tail, and output arriving while scrolled up moves `baseY` without
    // moving the viewport, so this is checked on render (not only on scroll) —
    // O(1) with an early return, and it only re-renders on the actual flip.
    const syncTail = () => {
      const buffer = term.buffer.active
      const off = buffer.type === 'normal' && buffer.viewportY < buffer.baseY
      if (off === offTailRef.current) return
      offTailRef.current = off
      setOffTail(off)
    }
    const tailScroll = term.onScroll(syncTail)
    const tailRender = term.onRender(syncTail)
    // Parse-progress clock for the write-pipeline liveness check below.
    const writeParsed = term.onWriteParsed(() => {
      lastParsedAt = performance.now()
      scheduleKeyboardSettleRef.current()
      scheduleComposerReading()
    })
    // The invariant half of terminal display correctness (`terminalHealth.ts`):
    // every event path can be raced or missed, so on the same slow clock as the
    // terminal-state report, compare what the pane shows against what it should
    // show and route any drift through the ordinary repair machinery.
    const sweepTerminalHealth = () => {
      if (disposed) return
      const now = performance.now()
      const oldestLiveWriteAt = pendingLiveWrites[0]?.at ?? null
      if (writePipelineBacklogged(pendingLiveWriteBytes, oldestLiveWriteAt, now)) {
        reportRepair('write_pipeline_backlog', {
          pendingBytes: pendingLiveWriteBytes,
          pendingWrites: pendingLiveWrites.length,
          oldestAgeMs: oldestLiveWriteAt === null ? 0 : Math.round(now - oldestLiveWriteAt),
          renderer: activeRenderer,
        })
      }
      if (
        socket?.readyState === WebSocket.OPEN
        && writePipelineStalled(lastBytesAt, lastParsedAt, now)
      ) {
        reportRepair('write_pipeline_dead', {
          lastBytesAt,
          lastParsedAt,
          replaying,
          pendingReplayWrites,
          renderer: activeRenderer,
        })
        requestPaneRemountRef.current()
        return
      }
      if (surfaceDrifted(
        confirmedSurface,
        terminalSurface(term, host.current),
        replaying,
        paneIsHidden(),
      )) {
        reportRepair('surface_drift_repair', {
          confirmed: confirmedSurface,
          cols: term.cols,
          rows: term.rows,
        })
        scheduleFit()
        return
      }
      const proposedFit = paneIsHidden() || letterboxed ? undefined : fit.proposeDimensions()
      if (terminalFitDrifted(
        term,
        proposedFit,
        replaying,
        paneIsHidden(),
        letterboxed,
      )) {
        reportRepair('viewport_fit_drift_repair', {
          current: { cols: term.cols, rows: term.rows },
          proposed: proposedFit,
          host: { width: host.current?.clientWidth ?? 0, height: host.current?.clientHeight ?? 0 },
        })
        scheduleFit()
        return
      }
      if (viewportFitOwed && !paneIsHidden() && terminalHostIsVisible(host.current)) {
        reportRepair('viewport_fit_resumed', {
          cols: term.cols,
          rows: term.rows,
          host: { width: host.current?.clientWidth ?? 0, height: host.current?.clientHeight ?? 0 },
        })
        scheduleFit()
        return
      }
      if (surfaceRepair?.owed && !paneIsHidden() && terminalHostIsVisible(host.current)) {
        reportRepair('surface_repair_resumed', {
          cols: term.cols,
          rows: term.rows,
          renderer: activeRenderer,
        })
        surfaceRepair.resume()
      }
    }
    // Both keyboard-layout questions are answered from one read of the grid, and both only
    // mean anything once the harness has stopped painting: whether this pane may hold the
    // keyboard's height back out of its own geometry, and whether output has landed in the
    // half of the grid the keyboard is covering. Asking per write would run them hundreds of
    // times through a streaming reply and read a half-drawn screen every time.
    let keyboardSettleTimer: number | undefined
    // The hidden region as it read at the last settle, and the inset it was read under. The
    // inset is half of it because the region only exists while the keyboard is up: a change
    // measured across the keyboard opening or closing is the geometry moving, not output.
    let hiddenRegionText = ''
    let hiddenRegionInset = -1
    const gridRowText = (index: number) =>
      term.buffer.active.getLine(term.buffer.active.baseY + index)?.translateToString(true) ?? ''
    const evaluateKeyboardReserve = () => {
      const rowHeight = paneRowHeight()
      const reservePx = reservedKeyboardPx(lastSoftKeyboardInset(), window.innerHeight)
      reservePxRef.current = reservePx
      const decision = nextReserveState({
        reserved: keyboardReservedRef.current,
        rows: term.rows,
        reserveRows: rowHeight > 0 ? Math.ceil(reservePx / rowHeight) : term.rows,
        painted: paintedRowCount(term.rows, gridRowText),
        // A letterboxed pane draws another device's geometry and must not push its own at
        // the PTY; a hidden one has no keyboard over it. Both give the space back.
        eligible: compactLayoutRef.current
          && typesWithSoftKeyboard()
          && !letterboxed
          && !paneIsHidden()
          && reservePx > 0,
        // Up, or on its way. Without this the strip was held for the life of the pane —
        // the only release was the session's own content filling the smaller grid, which
        // an agent TUI with whitespace in its layout never reaches.
        keyboardWanted: keyboardInsetRef.current > 0
          || Date.now() - typingIntentAtRef.current < RESERVE_INTENT_WINDOW_MS,
        // A replaying buffer reads emptier than the session is, and reserving on that
        // reading would shrink a PTY whose content simply has not arrived yet.
        measurable: !replaying && socket?.readyState === WebSocket.OPEN,
        now: Date.now(),
        changedAt: reserveChangedAtRef.current,
      })
      if (decision.reserved === keyboardReservedRef.current) return
      keyboardReservedRef.current = decision.reserved
      reserveChangedAtRef.current = Date.now()
      setKeyboardReserved(decision.reserved)
      recordTerminalRenderDiagnostic(session.id, 'keyboard_reserve', {
        reserved: decision.reserved,
        reason: decision.reason,
        reservePx,
        rows: term.rows,
        painted: paintedRowCount(term.rows, gridRowText),
      })
    }
    const checkHiddenOutput = () => {
      const inset = effectiveKeyboardInsetRef.current
      const rowHeight = paneRowHeight()
      const hiddenRows = inset > 0 && rowHeight > 0 ? Math.min(term.rows, Math.floor(inset / rowHeight)) : 0
      let text = ''
      for (let index = 0; index < hiddenRows; index += 1) text += `${gridRowText(index)}\n`
      const comparable = hiddenRegionInset === inset
      const changed = comparable && text !== hiddenRegionText
      hiddenRegionText = text
      hiddenRegionInset = inset
      let visiblePainted = 0
      for (let index = hiddenRows; index < term.rows; index += 1) {
        if (gridRowText(index).trim() !== '') visiblePainted += 1
      }
      if (!hiddenOutputDeservesPeek({
        hiddenChanged: changed,
        hiddenHasText: text.trim() !== '',
        visiblePainted,
        peekOffset: peekOffsetRef.current,
        sinceInputMs: lastHumanInputAt === null ? null : performance.now() - lastHumanInputAt,
        inputGraceMs: HIDDEN_OUTPUT_INPUT_GRACE_MS,
      })) return
      applyPeekRef.current('hiddenOutput')
    }
    const scheduleKeyboardSettle = () => {
      if (keyboardSettleTimer !== undefined) window.clearTimeout(keyboardSettleTimer)
      keyboardSettleTimer = window.setTimeout(() => {
        keyboardSettleTimer = undefined
        if (disposed) return
        evaluateKeyboardReserve()
        checkHiddenOutput()
      }, KEYBOARD_LAYOUT_SETTLE_MS)
    }
    scheduleKeyboardSettleRef.current = scheduleKeyboardSettle
    paintPeekOffsetRef.current = (offset: number) => {
      const surface = host.current?.parentElement
      if (!surface) return
      // The animation belongs to the jumps (the toggle, landed output), and a transition on a
      // length the finger is already setting reads as the pane lagging the drag.
      surface.classList.remove('keyboard-peek-animated')
      surface.classList.toggle('keyboard-peek', offset > 0)
      surface.style.setProperty('--peek-offset', `${offset}px`)
    }
    // The peek translate is scoped to `:root.soft-keyboard-open`, which is App's reading of
    // the *live* viewport and so is not something this pane can defer. If the platform drops
    // the keyboard mid-gesture that class goes with it and the grid snaps back by the whole
    // peek offset — under a finger that is halfway through a selection. This class keeps the
    // translate applying for the rest of the gesture, so the grid is still where the finger
    // left it and any correction happens after the release rather than during it. Toggled on
    // the element rather than through state: it brackets a gesture that renders at pointer
    // rate, and re-rendering a terminal pane to set a class is a frame budget this does not
    // have.
    const setKeyboardGestureHold = (held: boolean) => {
      host.current?.parentElement?.classList.toggle('keyboard-gesture-hold', held)
    }
    const terminalStateTimer = window.setInterval(() => {
      reportTerminalState()
      sweepTerminalHealth()
      // Backstop for a session that has stopped writing entirely: the settle timer is driven
      // by output, and a pane that grew into its reserved grid and then went quiet would
      // otherwise keep holding space back.
      evaluateKeyboardReserve()
    }, TERMINAL_HEALTH_SWEEP_MS)
    // Shared-PTY geometry. `localFit` is what this pane would show at its own font size;
    // `serverGeometry` is what the daemon arbitrated across every attached device. They
    // differ exactly when another device owns input, and then this pane letterboxes
    // rather than pushing its own dimensions back at the PTY.
    let localFit: { cols: number; rows: number } | null = null
    let localFitBox: { width: number; height: number } | null = null
    let serverGeometry: { cols: number; rows: number } | null = null
    let sentViewport: { cols: number; rows: number; hidden: boolean } | null = null
    // Whether the current viewport pass shipped a `resize` frame — the signal that its
    // real cost includes a pseudoconsole resize and a CLI repaint, not just local work.
    let viewportResizeSent = false
    let letterboxed = false
    // Armed by the visibility transition, consumed by the next `applyGeometry`. A single
    // pass, not a mode: the licence covers the one measurement taken as the pane comes
    // back, and everything after it is an ordinary resize that must letterbox normally.
    let adoptOwnFitOnReveal = false
    // Consecutive frames this pass has waited for a revealed host to gain layout.
    let measureRetries = 0
    // A visible viewport request is not complete until FitAddon returns real dimensions.
    // Bounded frame retries may pause, but they cannot erase this debt.
    let viewportFitOwed = false
    const sendViewport = (cols: number, rows: number, force = false) => {
      if (socket?.readyState !== WebSocket.OPEN) return
      const hidden = paneIsHidden()
      if (!force && sentViewport?.cols === cols && sentViewport.rows === rows && sentViewport.hidden === hidden) return
      sentViewport = { cols, rows, hidden }
      viewportResizeSent = true
      // `hidden` deregisters this viewport instead of registering it: a minimized
      // window still reports layout, and it must not reshape the PTY for the device
      // the user is actually holding.
      socket.send(JSON.stringify({ type: 'resize', cols, rows, hidden }))
    }
    const measureFit = (): boolean => {
      const box = host.current
      if (!box) return false
      const size = { width: box.clientWidth, height: box.clientHeight }
      // While letterboxed, measuring means briefly restoring the pane's own font, so it
      // is done only when the box it has to fit actually changed.
      if (letterboxed && localFit && localFitBox?.width === size.width && localFitBox.height === size.height) {
        sendViewport(localFit.cols, localFit.rows)
        return true
      }
      // A letterboxed pane renders at a smaller font, and a proposal measured there
      // would tell the daemon this pane wants columns nobody on this device could read
      // — and that is the number the shared PTY would then be sized to.
      const proposed = proposeNormalDimensions(true)
      if (!proposed || !Number.isFinite(proposed.cols) || !Number.isFinite(proposed.rows)) return false
      localFit = { cols: proposed.cols, rows: proposed.rows }
      localFitBox = size
      sendViewport(localFit.cols, localFit.rows)
      return true
    }
    const applyLetterbox = (target: { cols: number; rows: number }) => {
      const box = host.current
      const screen = term.element?.querySelector<HTMLElement>('.xterm-screen')
      if (!box || !screen) return
      if (term.cols !== target.cols || term.rows !== target.rows) term.resize(target.cols, target.rows)
      const fitFont = (fontSize: number) => letterboxFontSize({
        fontSize,
        cellWidth: screen.getBoundingClientRect().width / Math.max(term.cols, 1),
        cellHeight: screen.getBoundingClientRect().height / Math.max(term.rows, 1),
        cols: target.cols,
        rows: target.rows,
        hostWidth: box.clientWidth,
        hostHeight: box.clientHeight,
        baseFontSize: baseFontRef.current,
      })
      const fontSize = term.options.fontSize ?? baseFontRef.current
      const next = fitFont(fontSize)
      if (next === fontSize) return
      term.options.fontSize = next
      // Cell metrics are not exactly proportional to font size, so the first estimate
      // can still overflow by a pixel or two. One correction pass, and only ever
      // downwards, so this cannot oscillate.
      const corrected = fitFont(next)
      if (corrected < next) term.options.fontSize = corrected
    }
    // A new socket knows nothing about the shared geometry, so the pane goes back to
    // its own font before it measures: fitting while still shrunk to another device's
    // grid would report columns this pane cannot actually show.
    const resetLetterbox = () => {
      localFit = null
      localFitBox = null
      if (!letterboxed) return
      letterboxed = false
      setLetterboxSize('')
      term.options.fontSize = normalFontSize
    }
    const applyGeometry = () => {
      // Consume the reveal's licence to trust its own measurement before comparing, so
      // a pane the daemon has not answered yet draws the grid it is actually going to
      // keep instead of one frame of the size it had before it was hidden.
      if (adoptOwnFitOnReveal) {
        adoptOwnFitOnReveal = false
        if (adoptsOwnGeometryOnReveal(ownsInput, localFit)) serverGeometry = localFit
      }
      if (serverGeometry && !geometryMatchesFit(serverGeometry, localFit)) {
        letterboxed = true
        // Set every pass, not only on the transition: the arbitrated size can change
        // while this pane stays letterboxed, and a notice naming the wrong grid is
        // worse than none.
        setLetterboxSize(`${serverGeometry.cols}×${serverGeometry.rows}`)
        applyLetterbox(serverGeometry)
        return
      }
      if (letterboxed) {
        letterboxed = false
        setLetterboxSize('')
        // No renderer reflow here, deliberately. Restoring the font is enough: xterm
        // re-measures its surface on a font change even when the grid is unchanged, so
        // the stale-dimension repair `reflowVisibleTerminalRenderer` exists for does not
        // apply to this path. Measured in `runLetterboxExitRepair`, which asserts it.
        term.options.fontSize = baseFontRef.current
      }
      fitVisiblePane()
    }
    // The width of the *track* the host sits in, which is the pane the user drags.
    // Deliberately not the host's own width: past the cap the host stops moving
    // altogether, so a pane that is already capped and dragged wider produces no host
    // resize at all - exactly the case that needs explaining. Zero until the first
    // measurement, so a restored wide layout explains itself on the first drag rather
    // than at boot.
    let lastTrackWidth = 0
    const judgeWidthCap = () => {
      const box = host.current
      const track = box?.parentElement
      if (!box || !track) return
      const trackWidth = track.clientWidth
      const moved = lastTrackWidth > 0 && trackWidth !== lastTrackWidth
      lastTrackWidth = trackWidth
      // Recorded before the bail so a pane that resized while hidden does not read as
      // a fresh drag on the frame it comes back.
      if (paneIsHidden() || !trackWidth) return
      const cap = widthCapRef.current
      if (!claudeWidthCapClamping(box, cap)) { hideWidthCapNotice.current(); return }
      if (moved) showWidthCapNotice.current(cap)
    }
    const runViewportPass = () => {
      viewportFitOwed = true
      window.cancelAnimationFrame(fitFrame)
      window.cancelAnimationFrame(redrawFrame)
      fitFrame = window.requestAnimationFrame(() => {
        // Deregister before doing any geometry work. Warm panes deliberately retain a
        // measurable box so xterm never passes through a zero-sized renderer, but that
        // box must not refit the local model while its PTY remains at the last visible
        // geometry or register a viewport for a tab nobody is looking at.
        if (paneIsHidden()) {
          sendViewport(localFit?.cols ?? term.cols, localFit?.rows ?? term.rows)
          viewportFitOwed = false
          measureRetries = 0
          return
        }
        const viewportBox = host.current
        const viewportBoxState = {
          width: viewportBox?.clientWidth ?? 0,
          height: viewportBox?.clientHeight ?? 0,
        }
        if (!terminalHostIsVisible(viewportBox)) {
          // A pane revealed this frame can still measure zero while layout settles, and
          // this pass is the only thing that would register its real viewport. Retry a
          // bounded number of frames instead of dropping it: see
          // VIEWPORT_MEASURE_RETRY_FRAMES for why the ResizeObserver is not the net it
          // looks like. A pane that is genuinely hidden stopped at the check above.
          if (!paneIsHidden()) diagnoseRender?.('viewport_fit_deferred', {
            reason: 'host_unmeasurable',
            retries: measureRetries,
            host: viewportBoxState,
          })
          if (!paneIsHidden() && measureRetries < VIEWPORT_MEASURE_RETRY_FRAMES) {
            measureRetries += 1
            runViewportPass()
          }
          return
        }
        // A resize moves `baseY` (a ConPTY-backed buffer gains blank rows rather than
        // pulling scrollback back down), so a viewport that was on the newest line no
        // longer is. Remembered before the fit and restored after, because "was the
        // user reading the tail" is not answerable once the grid has changed — and
        // yanking someone who had deliberately scrolled up is worse than not.
        const wasAtTail = !offTailRef.current
        // Where a reader who had scrolled up was, so the same text can be put back under
        // them. Only the at-tail case used to be preserved, which left every other
        // position to whatever the resize and the scroller's stale range did with it.
        const rowsAboveTail = wasAtTail ? 0 : terminalRowsAboveTail(term)
        const startedAt = performance.now()
        viewportResizeSent = false
        if (!measureFit()) {
          diagnoseRender?.('viewport_fit_deferred', {
            reason: 'dimensions_unavailable',
            retries: measureRetries,
            host: { width: host.current?.clientWidth ?? 0, height: host.current?.clientHeight ?? 0 },
          })
          if (!paneIsHidden() && measureRetries < VIEWPORT_MEASURE_RETRY_FRAMES) {
            measureRetries += 1
            runViewportPass()
          }
          return
        }
        measureRetries = 0
        applyGeometry()
        viewportFitOwed = false
        // Timed around the two calls that do the work, so the scheduler's decision to
        // coalesce is based on this pane's real cost rather than on its backend — and a
        // pass that shipped a `resize` frame is charged the pseudoconsole resize and CLI
        // repaint it caused downstream, which the local clock cannot see
        // (`effectiveViewportCost`).
        viewportScheduler.observeCost(
          effectiveViewportCost(performance.now() - startedAt, viewportResizeSent),
        )
        // A successful measurement is the first reliable point after reveal at which
        // renderer repair can run. Resume any debt that a zero-sized frame retained.
        surfaceRepair?.resume()
        if (wasAtTail) scrollTerminalToTail(term)
        else restoreTerminalScrollAnchor(term, rowsAboveTail)
        // DOM/WebGL pixels can be discarded while a pane or browser tab is hidden.
        // Repaint one frame after layout settles so every terminal row is invalidated.
        redrawFrame = window.requestAnimationFrame(() => {
          const fullRedraw = invalidateAtlasOnRedraw
          if (fullRedraw) webgl?.clearTextureAtlas()
          invalidateAtlasOnRedraw = false
          if (fullRedraw && terminalRenderDiagnosticsEnabled) {
            awaitingFullRedraw = true
            diagnoseRender?.('full_redraw_issued', {
              cols: term.cols,
              rows: term.rows,
              renderer: activeRenderer,
            })
          }
          redrawVisibleTerminal(term, host.current)
          armSurfaceConfirmation(fullRedraw || terminalSurfaceChanged(confirmedSurface, terminalSurface(term, host.current)))
        })
      })
    }
    // The chrome scale moved, so this pane's font did. Re-measure through the ordinary
    // pass: this device proposes whatever grid its new type fits and arbitration settles
    // it, exactly as a window resize does. Deliberately *not* `resizeToPaneRef`, which
    // claims the geometry — changing your own font is not a decision to take the shared
    // PTY away from another device.
    applyBaseFontRef.current = () => {
      if (term.options.fontSize === baseFontRef.current) return
      // A letterboxed pane sits on a fitted font derived from the base. `applyGeometry`
      // recomputes that from the new base, so assigning here would only flash the wrong
      // size for a frame.
      if (!letterboxed) term.options.fontSize = baseFontRef.current
      // The cached fit was measured at the old font and would otherwise be believed.
      localFit = null
      localFitBox = null
      runViewportPass()
    }
    // The family moved. Same pass as the size, because a different face is a different
    // cell width and the grid the daemon holds for this device has to follow it - and
    // the host box under a Claude width cap carries the same stack, so both move together.
    // The assignment alone makes xterm re-measure and rebuild its glyph atlas; the redraw
    // after the pass is asked to clear it again anyway, which is cheap and covers a
    // renderer that cached glyphs between the two.
    applyFontFamilyRef.current = () => {
      if (term.options.fontFamily === fontStackRef.current) return
      term.options.fontFamily = fontStackRef.current
      invalidateAtlasOnRedraw = true
      localFit = null
      localFitBox = null
      diagnoseRender?.('font_family_applied', {
        stack: fontStackRef.current,
        available: terminalFontAvailability(fontFamilyRef.current, canvasTextMeasurer()),
      })
      runViewportPass()
      void settleTerminalFont()
    }
    // A web font in the stack arrives after xterm has already measured against its
    // fallback, and only a re-fit once it is in puts the cells right. An installed font
    // resolves at once with nothing loaded, and the fit already taken stands.
    const settleTerminalFont = async () => {
      const stack = fontStackRef.current
      const loaded = await loadTerminalFont(stack, '600', term.options.fontSize ?? baseFontRef.current, document.fonts)
      if (disposed || !loaded || stack !== fontStackRef.current) return
      diagnoseRender?.('font_face_loaded', { stack })
      invalidateAtlasOnRedraw = true
      localFit = null
      localFitBox = null
      runViewportPass()
    }
    void settleTerminalFont()
    // Repaint the surface again, without touching geometry.
    //
    // Deliberately not another viewport pass: a fit is `term.resize` plus a pseudoconsole
    // resize plus the CLI repainting everything it is showing (see EXPENSIVE_VIEWPORT_PASS_MS),
    // and none of that is what needs repeating. Only the two calls that put pixels back do.
    // The surface this pane last confirmed it had drawn, so a pass can tell whether the one
    // it just painted is a different shape. Written only by the confirmation, never by the
    // pass that requests it: a pass that painted into a moving layout is precisely the one
    // whose result must not be believed.
    let confirmedSurface: TerminalSurface | null = null
    surfaceRepair = createSurfaceRepairScheduler(
      () => {
        const box = host.current
        const boxState = {
          connected: box?.isConnected ?? false,
          width: box?.clientWidth ?? 0,
          height: box?.clientHeight ?? 0,
        }
        if (paneIsHidden() || !terminalHostIsVisible(box)) {
          diagnoseRender?.('surface_redraw_deferred', {
            ...boxState,
            paneHidden: paneIsHidden(),
            renderer: activeRenderer,
          })
          return false
        }
        webgl?.clearTextureAtlas()
        // Renderer dimensions first, then pixels. A pass whose box moved without its grid
        // changing leaves the renderer sized for the old box, and refreshing rows into a
        // surface that is still the wrong size repaints exactly the region that was
        // already right. FitAddon's same-grid early return is what makes this reachable —
        // see `reflowVisibleTerminalRenderer`. Free when nothing is stale.
        const reflowed = reflowVisibleTerminalRenderer(term, box)
        const redrawn = redrawVisibleTerminal(term, box)
        confirmedSurface = terminalSurface(term, box)
        if (!reflowed || !redrawn || !confirmedSurface) {
          diagnoseRender?.('surface_redraw_deferred', {
            reflowed,
            redrawn,
            hasSurface: !!confirmedSurface,
            renderer: activeRenderer,
          })
          confirmedSurface = null
          return false
        }
        diagnoseRender?.('surface_redraw_confirmed', {
          cols: term.cols,
          rows: term.rows,
          renderer: activeRenderer,
        })
        if (viewportFitOwed) runViewportPass()
        return true
      },
      () => !paneIsHidden(),
      {
        requestFrame: fn => window.requestAnimationFrame(fn),
        cancelFrame: id => window.cancelAnimationFrame(id),
      },
    )
    // A redraw races the compositor: the frame it lands on may be one where this pane's
    // canvas is not being presented at its final size yet, and the render is then simply lost
    // — xterm's RenderService fires `onRender` whether or not the renderer drew anything, so
    // nothing anywhere retries it. One confirmation after the burst has settled costs an atlas
    // clear and covers that, and unlike the redraw itself it cannot be raced by layout.
    //
    // Armed for any pass that reshaped the surface, not only for the atlas-invalidating ones.
    // Gating it on the atlas left the single resize path most exposed to that race as the one
    // path with no confirmation at all: a soft keyboard animates for ~250-400 ms and refits
    // this pane throughout, so the settling pass reliably paints into a layout still in
    // motion. What the reader sees is the strip the keyboard just vacated staying blank, with
    // nothing to retry it — the pane is only asked to redraw again when something else happens.
    const armSurfaceConfirmation = (issued: boolean) => {
      if (!issued) return
      surfaceRepair?.markOwed()
      window.clearTimeout(surfaceConfirmTimer)
      surfaceConfirmTimer = window.setTimeout(() => surfaceRepair?.request(), VIEWPORT_SETTLE_MS)
    }
    const viewportScheduler = createViewportScheduler(runViewportPass, {
      now: () => performance.now(),
      setTimer: (fn, ms) => window.setTimeout(fn, ms),
      clearTimer: id => window.clearTimeout(id),
    })
    const scheduleViewport = (invalidateAtlas: boolean, burst = false) => {
      invalidateAtlasOnRedraw ||= invalidateAtlas
      if (invalidateAtlas) diagnoseRender?.('full_redraw_requested', { pendingReplayWrites })
      viewportScheduler.request(burst)
    }
    const scheduleFit = () => scheduleViewport(false)
    // Resize floods: a soft keyboard fires `visualViewport` resizes through its whole
    // open/close animation, and every one of them changes `--app-height`, which the
    // host's ResizeObserver sees too. Fitting per frame is what made opening the
    // keyboard on a long Codex session lag and then visibly scroll: each pass resized
    // the pseudoconsole, so the CLI repainted its entire scrollback-mode transcript,
    // ~20 times over. The scheduler runs the first one and coalesces the rest.
    const scheduleBurstFit = () => scheduleViewport(false, true)
    const scheduleFullRedraw = () => scheduleViewport(true)
    scheduleFitRef.current = scheduleFullRedraw
    paneVisibilityRef.current = (nowVisible: boolean) => {
      window.cancelAnimationFrame(visibilityFrame)
      if (!nowVisible) {
        cancelCaretPlacement()
        // Send the deregistration directly. The warm host remains measurable on
        // purpose, but no scheduled geometry work may run for a hidden viewport.
        // Unconditional in the dimensions: `sendViewport` reads `hidden` itself, so what
        // matters is that the frame goes at all. Gating it on a `localFit` this pane may
        // never have taken (a reconnect nulls it) is what let a registration outlive the
        // pane's own visibility and hold the PTY at a size nobody was looking at.
        sendViewport(localFit?.cols ?? term.cols, localFit?.rows ?? term.rows)
        // Stop rendering while retained: the model keeps parsing, renders defer, and
        // the reveal below resumes with xterm's own remeasure-and-repaint recovery.
        renderControl.pause()
        return
      }
      // Back on screen. The pane may have missed geometry changes while hidden, and
      // its renderer may hold pixels from before the tab was resized, so this is a
      // full redraw rather than a plain fit. FitAddon skips its
      // resize when the grid is unchanged, but xterm's renderer can still hold stale
      // pixel dimensions after a retained hidden interval; force the same-grid renderer reflow
      // after the scheduled fit. The tail scroll is the same repair `finishReplay`
      // does: output that arrived while the pane was hidden moved `baseY` without
      // moving a viewport nobody was watching.
      //
      // The measurement that pass is about to take is also the one that must not be
      // second-guessed against a `serverGeometry` predating the hide: see
      // `adoptsOwnGeometryOnReveal`. Armed here rather than inside the pass because
      // only the reveal knows the next measurement is the reveal's.
      adoptOwnFitOnReveal = true
      // A pane that letterboxed on the way out is rendering at a shrunk font, and the
      // cached fit was measured in that state. Dropping both makes the reveal's pass a
      // real measurement of the box the user is now looking at instead of a cache hit
      // on `localFitBox`, which is what let a stale grid survive the whole transition.
      localFitBox = null
      // Resume rendering first: everything scheduled below paints through the
      // RenderService, and a still-paused service would defer it all into a flag
      // nobody flushes until the next resize.
      renderControl.resume()
      flushOutputAck()
      // Record this before scheduling either frame. The debt survives if both land while
      // the host still measures zero and is resumed by the first successful measurement.
      surfaceRepair?.markOwed()
      scheduleFullRedraw()
      // A warm pane attaches hidden, so its replay finished with the repaint request
      // suppressed. First reveal is when the missing transcript would become visible.
      maybeRequestScrollbackRepaint()
      visibilityFrame = window.requestAnimationFrame(() => {
        if (paneIsHidden()) return
        surfaceRepair?.resume()
        // Only for a viewport that was on the tail when the pane went away. A reader who
        // had deliberately scrolled up is not asking to be taken to the newest output every
        // time they visit another tab, and the pass above has already put their anchor back.
        if (!offTailRef.current) scrollTerminalToTail(term)
      })
    }
    // Chromium device emulation can preserve a live WebGL context while changing
    // its emulated pixel ratio, leaving xterm interactive but visually blank.
    // The built-in renderer is reliable for the single full-screen mobile pane.
    const mobileRenderer = mobileLayout()
    // Claude is DOM-only because its alternate-screen WebGL surface can remain live
    // but corrupt after a retained hidden interval; there is no context-loss event to
    // recover from.
    // Under `auto`, scrollback-repainting harnesses also remain on DOM.
    if (shouldLoadWebgl(rendererPreference, mobileRenderer, backendRef.current)) {
      try {
        // `preserveDrawingBuffer: true`, and it is not optional here.
        //
        // WebglRenderer._updateModel skips any cell whose code, fg, bg and ext all match
        // its model ("Nothing has changed, no updates needed"), so a frame re-uploads only
        // what changed and every other pixel is expected to still be in the drawing buffer.
        // With the default `false` the spec lets the browser discard that buffer once the
        // canvas stops being composited, which is exactly what a warm pane behind another
        // tab can be. Coming back, the model still claims
        // everything is drawn, so only genuinely-changed cells repaint and the rest stay
        // blank. Dragging a selection over them changes their fg/bg, which fails that
        // equality check and makes them reappear: the "it draws once I highlight it" report.
        //
        // The repair below still exists, because a lost context and a dimension change need
        // it regardless. But no event fires when a compositor drops a drawing buffer, so a
        // repair keyed on events cannot be complete and the assumption has to go instead.
        const addon = new WebglAddon(true)
        webgl = addon
        addon.onContextLoss(() => {
          if (webgl !== addon) return
          webgl = null
          activeRenderer = 'dom'
          addon.dispose()
          diagnoseRender?.('webgl_context_lost')
          scheduleFullRedraw()
        })
        term.loadAddon(addon)
        activeRenderer = 'webgl'
        dropWebglRef.current = (reason: string) => {
          if (webgl !== addon) return
          webgl = null
          activeRenderer = 'dom'
          addon.dispose()
          diagnoseRender?.(reason)
          scheduleFullRedraw()
        }
      } catch (error) {
        webgl = null
        activeRenderer = 'dom'
        diagnoseRender?.('webgl_load_failed', { message: error instanceof Error ? error.message : String(error) })
        // The built-in DOM renderer remains active on machines without WebGL support.
      }
    }
    // Establish final geometry after the selected renderer is active and before
    // the socket can start replaying the terminal buffer.
    const preconnectFit = fitVisiblePane()
    // A pane mounted warm (a reload's warm-mount) never receives a visibility
    // transition, so the render pause has to start here. The pane axis, not
    // `paneIsHidden()`: a hidden *document* still resumes through rAF throttling,
    // and only the reveal path below knows how to undo this pause.
    if (!visibleRef.current) renderControl.pause()
    diagnoseRender?.('preconnect_fit', {
      fitted: preconnectFit,
      cols: term.cols,
      rows: term.rows,
      renderer: activeRenderer,
    })
    let ownsInput = false
    let ownership: OwnershipView = UNOWNED
    // Claims and presence read the same current profile, including after an override.
    // IME capability is a separate question and cannot identify the claim's device class.
    // When the user last did something in this pane. A focus event within the gesture
    // window is the user asking for the keyboard; anything later is the pane restoring
    // its own focus, which must not take input from another device.
    let lastInteractionAt: number | null = null
    // When this pane last asked for input back on its own. Bounds the re-claim so no
    // frame the daemon sends can put a pane into a claim loop.
    let lastReclaimAt: number | null = null
    // One retry per socket, once the daemon has been told which device this is. See
    // onPresenceReported: the pane's claim usually beats the presence heartbeat on a
    // cold load, and is judged against a stale idea of where the user is.
    let presenceRetried = false
    const noteOwnership = (next: OwnershipView) => {
      ownership = next
      ownsInput = next.owns
      setInputOwnership(next)
    }
    // Per device class, because `hasFocus()` is a desktop concept a phone answers
    // inconsistently — see deviceIsFocused. Reporting it raw made the phone's every
    // claim look like it came from a background window.
    const paneIsFocused = () => deviceIsFocused({
      profile: currentProfile(),
      visible: !paneIsHidden(),
      // A hidden pane must never look focused: input arbitration hands the keyboard
      // to whoever answers true, and a warm pane in a background tab has as much
      // claim to it as a minimized window does.
      hasFocus: !paneIsHidden() && document.hasFocus(),
    })
    const claimInput = (reason: ClaimReason) => {
      if (socket?.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify({
          type: 'claim_input',
          reason,
          device: currentProfile(),
          // A minimized or backgrounded window answers false and so cannot passively
          // take the keyboard from the device in front of the user.
          focused: paneIsFocused(),
        }))
      }
      // Focus here also makes this terminal the target for inserted text (clipboard
      // history, prompt templates) once an overlay has taken DOM focus away.
      noteTerminalFocus(session.id)
    }
    claimInputRef.current = (reason: ClaimReason) => { lastInteractionAt = Date.now(); claimInput(reason) }
    resizeToPaneRef.current = () => {
      const box = host.current
      if (paneIsHidden() || !terminalHostIsVisible(box)) return
      // A letterboxed pane is using another device's font/grid. Restore the base
      // font, synchronously fit the box the user can see, and force a viewport frame
      // before the gesture claim. WebSocket ordering makes that registration the
      // geometry the daemon applies whether this client already owns input or takes it
      // from another client with the following claim.
      resetLetterbox()
      if (!fitVisiblePane()) return
      reflowVisibleTerminalRenderer(term, box)
      localFit = { cols: term.cols, rows: term.rows }
      localFitBox = { width: box.clientWidth, height: box.clientHeight }
      serverGeometry = localFit
      sendViewport(localFit.cols, localFit.rows, true)
      lastInteractionAt = Date.now()
      claimInput('gesture')
      surfaceRepair?.request()
    }
    const claimOnFocus = () => claimInput(claimReasonForFocus(lastInteractionAt, Date.now()))
    // The events socket and this one race on a cold load, and this one usually wins,
    // so the daemon judges the attach claim without yet knowing which device asked.
    // Ask once more the moment it does. Once per socket: after that the refusal is a
    // real answer and the take-over strip is the honest response to it.
    const onPresenceReported = () => {
      if (presenceRetried || ownsInput || ownership.denied === null) return
      presenceRetried = true
      claimInput('passive')
    }
    const clearHandshakeWatchdog=()=>{
      if(handshakeTimer===undefined)return
      window.clearTimeout(handshakeTimer)
      handshakeTimer=undefined
    }
    // `redirect` is a close that named where to go next (`terminalTransport.ts`): the
    // gateway refusing a session that is the daemon's, the daemon refusing one that is the
    // gateway's, a gateway going away. Those go at once rather than after the backoff.
    const scheduleReconnect=(redirect=false)=>{
      if(disposed||['exited','crashed'].includes(stateRef.current)||reconnectTimer!==undefined)return
      setConnectionState('reconnecting')
      const delay=redirect?REDIRECT_DELAY_MS:retryDelay(reconnectAttempt)
      if(!redirect)reconnectAttempt+=1
      nextAttemptAt=Date.now()+delay
      reconnectTimer=window.setTimeout(()=>{reconnectTimer=undefined;nextAttemptAt=null;connect(true)},delay)
    }
    const sendInput = (
      data: string,
      protocolResponse: boolean,
      broadcast: boolean,
      retry = false,
      capture: TerminalInputCapture | null = null,
    ) => {
      if (socket?.readyState !== WebSocket.OPEN) return
      // Protocol responses still go through: they answer a query that was in the
      // replayed bytes, and the daemon drops them for a dead session anyway.
      // Human input does not, and must not claim ownership on the way.
      if (readOnlyRef.current && !protocolResponse) return
      // Typing is itself evidence this pane should own input. Without it a pane
      // displaced by another device stays silently muted until the user happens
      // to click inside it. A retry has already claimed, so it must not claim twice.
      if (!protocolResponse) lastInteractionAt = Date.now()
      if (!protocolResponse && !retry && data === '\r' && isAgentBackend(backendRef.current)) {
        reportPromptSubmitted(session.id)
      }
      if (!ownsInput && !protocolResponse && !retry) claimInput('gesture')
      const diagnostic = !protocolResponse && capture
        ? inputLatency.begin(
          capture,
          inputTextEncoder.encode(data).byteLength,
          performance.now(),
          Date.now(),
          socket.bufferedAmount,
        )
        : null
      socket.send(JSON.stringify({
        type: 'input',
        data,
        kind: protocolResponse ? 'terminal_response' : 'user',
        broadcast: protocolResponse ? false : broadcast,
        retry,
        ...diagnostic?.frame,
      }))
      if (diagnostic && diagnostic.frame.client_event_delay_ms >= INPUT_LATENCY_REPORT_MS) {
        reportInputDiagnostic('input_event_delay', {
          inputSeq: diagnostic.probe.seq,
          source: diagnostic.probe.source,
          eventToSendMs: diagnostic.frame.client_event_delay_ms,
          queueMs: diagnostic.frame.client_queue_delay_ms,
          bufferedBefore: diagnostic.frame.ws_buffered_bytes,
        })
      }
      if (diagnostic && diagnostic.frame.ws_buffered_bytes >= 64 * 1024) {
        reportInputDiagnostic('input_socket_backlog', {
          inputSeq: diagnostic.probe.seq,
          source: diagnostic.probe.source,
          bufferedBefore: diagnostic.frame.ws_buffered_bytes,
        })
      }
    }
    const wheelPacer = createWheelPacer(
      (data, broadcast) => sendInput(data, false, broadcast),
      {
        now: () => performance.now(),
        schedule: fn => window.requestAnimationFrame(fn),
        cancel: id => window.cancelAnimationFrame(id),
      },
    )
    // Keystrokes the daemon refused because this pane had lost input ownership without
    // knowing it yet — the race that used to eat a large fraction of everything typed
    // on a phone while a desktop pane was still attached. Re-claim and resend once;
    // if that is refused too, the other device really is in use and the pane says so.
    const replayRejectedInput = (frame: { data?: string; broadcast?: boolean; retry?: boolean }) => {
      noteOwnership(applyRejectedFrame(ownership, frame))
      if (!shouldReplayRejectedInput(frame)) return
      claimInput('gesture')
      sendInput(String(frame.data), false, frame.broadcast === true, true)
    }
    // A wrapped ring replays only live-region repaint traffic, and only this client can
    // see that its parse produced no scrollback (`scrollbackRepaintNeeded`). Asking the
    // daemon for a pulse makes the child restate its transcript, which both fills this
    // pane and repopulates the ring for every later attach. Checked when a replay
    // finishes on a visible pane and again when a hidden-attached warm pane is first
    // revealed — the path the attach-time pulse never covered.
    const maybeRequestScrollbackRepaint = () => {
      if (scrollbackRepaintRequested || replaying || paneIsHidden()) return
      if (socket?.readyState !== WebSocket.OPEN) return
      const buffer = term.buffer.active
      if (!scrollbackRepaintNeeded(repaintsScrollback(backendRef.current), buffer.type, buffer.baseY, term.rows)) return
      scrollbackRepaintRequested = true
      socket.send(JSON.stringify({ type: 'repaint' }))
      reportRepair('scrollback_repaint_requested', { baseY: buffer.baseY, rows: term.rows })
    }
    const finishReplay = () => {
      replaying = false
      replayAllowsTerminalResponses = false
      // The replay has parsed, and xterm parses in order, so nothing written after
      // it has: the screen is exactly the ring at `replay_end`.
      parsedPosition = replayAnchor
      attachmentReadyRef.current = true
      setAttachmentReady(true)
      scheduleComposerReading()
      const queued = pendingUserInput.splice(0, pendingUserInput.length)
      pendingUserInputLength = 0
      for (const item of queued) sendInput(item.data, false, item.broadcast, false, item.capture)
      scheduleFullRedraw()
      maybeRequestScrollbackRepaint()
      // A branch cut before one of the operator's own messages hands that message
      // back. This is the first moment the pane can take it: the composer exists and
      // the replay is no longer racing what is typed into it. Routed through the
      // pane's own action listener rather than calling `injectText` directly, so it
      // takes the same broadcast, read-mode and error path as any other insertion.
      // Inserted, never submitted - re-sending the prompt unedited would repeat the
      // request the branch existed to change.
      const seed = takeBranchSeed(session.id)
      if (seed) window.dispatchEvent(new CustomEvent('mux:terminal-action', {
        detail: { sessionId: session.id, get action() { return t("TerminalPane.8ed40ba303") }, text: seed },
      }))
    }
    const handleMessage=(event:MessageEvent, source:WebSocket)=>{
      if (event.data instanceof ArrayBuffer) {
        lastBytesAt = performance.now()
        const byteCount = event.data.byteLength
        // Replay bytes are exactly the ones between `replay_start` and `replay_end`.
        // Bytes after `replay_end` are live even while the replay is still parsing:
        // the daemon sends the replay, then `replay_end`, then live output, and the
        // live bytes that arrived in that window used to be taken for replay - so
        // the ring cursor skipped them, and the next reconnect's `since` asked for
        // bytes this terminal had already parsed.
        if (replaying && !replayEndReceived) {
          pendingReplayWrites += 1
          term.write(new Uint8Array(event.data), () => {
            pendingReplayWrites -= 1
            acknowledgeParsedOutput(source, byteCount)
            if (replayEndReceived && pendingReplayWrites === 0) finishReplay()
          })
        } else {
          // Live bytes advance the ring cursor; replay bytes never do (their end
          // position arrives on `replay_end`, and a full replay is not ring bytes).
          if (serverPosition !== null) serverPosition += byteCount
          // ...and the parsed cursor moves when xterm has parsed them, which is the
          // position a composer reading of this screen describes. Stamped with the
          // cursor's epoch, so a callback for bytes written before a reset cannot
          // move the cursor of the stream that replaced them.
          const endPosition = serverPosition
          const epoch = cursorEpoch
          // Output arriving is the ack the wheel pacer's clock runs on: the repaint
          // answering the last scroll report means the CLI is ready for the next one.
          wheelPacer.noteOutput()
          const outputAt = performance.now()
          const echoBatch = inputLatency.takeEchoBatch(outputAt)
          const pending = { bytes: byteCount, at: outputAt }
          pendingLiveWrites.push(pending)
          pendingLiveWriteBytes += byteCount
          term.write(new Uint8Array(event.data), () => {
            const parsedAt = performance.now()
            const index = pendingLiveWrites.indexOf(pending)
            if (index >= 0) pendingLiveWrites.splice(index, 1)
            pendingLiveWriteBytes = Math.max(0, pendingLiveWriteBytes - byteCount)
            if (socket === source && epoch === cursorEpoch) parsedPosition = endPosition
            acknowledgeParsedOutput(source, byteCount)
            if (echoBatch) {
              window.requestAnimationFrame(() => {
                if (disposed) return
                const diagnostic = inputLatency.completeEchoBatch(
                  echoBatch,
                  parsedAt,
                  performance.now(),
                )
                if (diagnostic) reportInputDiagnostic('input_echo_latency', diagnostic)
              })
            }
          })
        }
      }
      else {
        const frame = JSON.parse(event.data)
        // Dropped chunks broke the byte count; the resync's `replay_end` re-anchors it.
        if (frame.type === 'gap') {
          replaying = true
          replayEndReceived = false
          serverPosition = null
          serverStream = null
          resetParsedCursor()
        }
        const frameGeneration=String(frame.snapshot?._snapshot_generation||'')
        if(frameGeneration&&frameGeneration!==currentGeneration){currentGeneration=frameGeneration;currentRevision=-1}
        if ((frame.type === 'state' || frame.type === 'update') && Number(frame.revision ?? 0) > currentRevision) {
          currentRevision = Number(frame.revision ?? 0)
          onState(frame.snapshot)
        }
        if (frame.type === 'replay_start') {
          attachmentReadyRef.current=false
          setAttachmentReady(false)
          cancelCaretPlacement()
          // A delta continues this terminal's own byte stream, so the buffer —
          // scrollback, modes, scroll position — is kept and the missed bytes are
          // appended. Reset only what a delta cannot describe: a resync (this client
          // provably missed bytes the replay does not patch over), or a reconnect the
          // daemon answered with a full window (`attach`, including every daemon that
          // predates deltas).
          // Whatever the replay is, the parsed cursor waits for its end: a delta's
          // bytes are not yet parsed, and a reset discards what they counted.
          resetParsedCursor()
          if (frame.reason === 'resync' || (reconnectReplay && frame.reason !== 'delta')) {
            term.reset()
            serverPosition = null
            serverStream = null
            // The buffer this flag described no longer exists; the fresh replay
            // earns its own missing-scrollback judgement.
            scrollbackRepaintRequested = false
          }
          reconnectReplay=false
          replaying = true
          replayEndReceived = false
          replayAllowsTerminalResponses = frame.reason === 'attach' && frame.allow_terminal_responses === true
        }
        if (frame.type === 'replay_end') {
          // The daemon's anchor for this pane's byte cursor. Its absence (a daemon
          // predating deltas) leaves the cursor null, which simply never offers
          // `since` — the old full-replay behaviour.
          const anchor = Number(frame.position)
          serverPosition = Number.isSafeInteger(anchor) && anchor >= 0 ? anchor : null
          // A daemon that predates streams sends none, and then honours `since` alone.
          serverStream = typeof frame.stream === 'string' && frame.stream ? frame.stream : null
          // Where the parsed cursor lands once the replay itself has parsed.
          replayAnchor = serverPosition
          reportStartup('replay_ready')
          replayEndReceived = true
          if (pendingReplayWrites === 0) finishReplay()
        }
        if (frame.type === 'input_owner') {
          // Ownership is claimed on pointerdown, so a device that never receives
          // another pointer event (the desktop pane still has DOM focus after the
          // phone claimed the session) would type into a void: the daemon refuses
          // every keystroke from a non-owner. Re-claim as soon as this pane is the
          // focused one again — but only if it really is. `document.activeElement`
          // survives minimizing the window, and reading that as intent is what let a
          // background desktop pane take the keyboard back from the phone forever.
          noteOwnership(applyOwnerFrame(ownership, frame))
          if(!ownsInput)cancelCaretPlacement()
          if (!ownsInput && shouldReclaimAfterDisplacement({
            reason: typeof frame.reason === 'string' ? frame.reason : null,
            focusInHost: !!document.activeElement && host.current?.contains(document.activeElement) === true,
            paneHidden: paneIsHidden(),
            windowFocused: paneIsFocused(),
            lastReclaimAt,
            now: Date.now(),
          })) {
            lastReclaimAt = Date.now()
            claimInput('passive')
          }
        }
        if (frame.type === 'input_owner_released') noteOwnership(applyOwnerReleased(ownership, frame.epoch))
        if (frame.type === 'input_ack') {
          const inputSeq = Number(frame.input_seq)
          const serverReceivedAtMs = Number(frame.server_received_at_ms)
          const diagnostic = inputLatency.acknowledge(
            inputSeq,
            performance.now(),
            Number.isFinite(serverReceivedAtMs) ? serverReceivedAtMs : null,
          )
          if (diagnostic) reportInputDiagnostic('input_ack_latency', diagnostic)
        }
        if (frame.type === 'input_rejected') {
          inputLatency.reject(Number(frame.input_seq))
          replayRejectedInput(frame)
        }
        if (frame.type === 'geometry') {
          cancelCaretPlacement()
          const cols = Number(frame.cols)
          const rows = Number(frame.rows)
          if (Number.isFinite(cols) && Number.isFinite(rows)) {
            serverGeometry = { cols, rows }
            // A burst trigger, not a discrete one: geometry frames stream during any
            // continuous resize — the daemon answers every registration with one, so an
            // eager fit here re-measured a moved divider, sent the new grid, and that
            // registration's own geometry echo scheduled the next pass. That loop ran a
            // pseudoconsole resize (and a full CLI repaint) every websocket round-trip,
            // ~25/s per pane, for the whole gesture — the ResizeObserver's coalescing
            // never saw any of it. A lone frame (another device resized once) still
            // fits immediately while the last pass was cheap; only floods defer.
            scheduleBurstFit()
          }
        }
        if (frame.type === 'exit') {
          attachmentReadyRef.current=false
          setAttachmentReady(false)
          setConnectionState('ended')
          const exitGeneration=String(frame.snapshot?._snapshot_generation||'')
          if(exitGeneration&&exitGeneration!==currentGeneration){currentGeneration=exitGeneration;currentRevision=-1}
          if (frame.snapshot && Number(frame.revision ?? 0) >= currentRevision) {
            currentRevision = Number(frame.revision ?? 0)
            onState(frame.snapshot)
          }
          if (!exitWritten) {
            exitWritten = true
            term.writeln(t("TerminalPane.107037c843"))
          }
        }
      }
    }
    const connect=(reconnecting:boolean)=>{
      if(disposed||!terminalAttachAllowed(['exited','crashed'].includes(stateRef.current),reconnecting))return
      attachmentReadyRef.current=false
      setAttachmentReady(false)
      if(reconnectTimer!==undefined){clearTimeout(reconnectTimer);reconnectTimer=undefined}
      nextAttemptAt=null
      clearHandshakeWatchdog()
      reconnectReplay=reconnecting
      presenceRetried=false
      setConnectionState(reconnecting?'reconnecting':'connecting')
      attemptStartedAt=Date.now()
      let next:WebSocket
      // The gateway or the daemon, from the last `terminal_transport` and whatever the
      // previous socket's close said (`terminalTransport.ts`).
      const transport=terminalTransport()
      const route=transport.route(session.id,location)
      let opened=false
      // Constructing a socket can throw outright (no route, blocked scheme). That must feed
      // the retry path rather than escape into the caller's timer.
      try{next=new WebSocket(route.url)}catch{
        socket=null
        scheduleReconnect(transport.closed(session.id,route.via,0,false).immediate)
        return
      }
      next.binaryType='arraybuffer'
      socket=next
      // A handshake that stalls (resumed PWA, route gone) never fires close or error, so
      // without this the pane would sit on "reconnecting…" forever.
      handshakeTimer=window.setTimeout(()=>{
        handshakeTimer=undefined
        if(socket!==next||next.readyState===WebSocket.OPEN)return
        next.onclose=null;next.onerror=null;next.onmessage=null
        try{next.close()}catch{/* already tearing down */}
        socket=null
        scheduleReconnect(transport.closed(session.id,route.via,0,false).immediate)
      },HANDSHAKE_TIMEOUT_MS)
      next.onopen=()=>{
        if(socket!==next)return
        clearHandshakeWatchdog()
        opened=true
        transport.opened(session.id,route.via)
        reconnectAttempt=0
        setConnectionState('connected')
        if(!reconnecting)reportStartup('socket_open')
        // A new socket carries none of the old one's arbitration state: the daemon has
        // no viewport for this connection and has not told it the shared geometry yet.
        sentViewport=null
        serverGeometry=null
        resetLetterbox()
        const fitted = fitVisiblePane()
        // `document.hidden` is not this pane's visibility: a warm pane is logically hidden
        // inside a *foreground* tab, so it answered "visible", registered the 80x24 it
        // had never fitted, and — being unowned — took ownership and resized the session
        // to it. `paneIsHidden` is the pane's own axis, and the fit check covers the rest.
        const registers = attachRegistersViewport(fitted, paneIsHidden())
        // Seeded here so a pane that later goes hidden can withdraw the size it actually
        // registered, rather than waiting on a fit pass it will never be visible to run.
        if (registers) localFit = { cols: term.cols, rows: term.rows }
        next.send(JSON.stringify(terminalAttachReadyFrame(term.cols, term.rows, activeRenderer, !registers, serverPosition, serverStream)))
        // attach_ready is itself a viewport registration; recording it keeps the fit
        // pass that follows from sending the same dimensions again.
        sentViewport={cols:term.cols,rows:term.rows,hidden:!registers}
        diagnoseRender?.('attach_ready_sent', {
          fitted,
          registers,
          cols: term.cols,
          rows: term.rows,
          renderer: activeRenderer,
        })
        scheduleFit()
        // Attaching is not the user asking for the keyboard: a passive claim takes
        // input only when nobody else is actively using this session.
        claimInput('passive')
        reportTerminalState()
        // Mobile browsers should receive focus from the user's terminal tap.
        // Pre-focusing an invisible textarea outside a gesture can leave Gboard
        // believing the field is active without actually opening the keyboard.
        //
        // And a socket that opens a few hundred milliseconds after the user started
        // typing into a text field elsewhere - the sidebar filter, a rename dialog -
        // must not pull the keyboard out of it mid-word. Same principle as the passive
        // claim above: attaching is not the user asking for the keyboard.
        if(!reconnecting&&!mobileLiveInput&&!focusHeldByOtherField(activeEditableField()))term.focus()
      }
      next.onmessage=event=>{if(socket===next)handleMessage(event,next)}
      next.onclose=event=>{
        if(socket!==next)return
        clearHandshakeWatchdog()
        socket=null;attachmentReadyRef.current=false;setAttachmentReady(false)
        const {immediate}=transport.closed(session.id,route.via,event.code,opened)
        // The daemon said the gateway holds this session before any report named its port.
        if(transport.needsReport(session.id))void refreshTerminalTransport()
        scheduleReconnect(immediate)
      }
      next.onerror=()=>{if(socket===next)next.close()}
    }
    const reconnect=()=>{
      if(disposed||['exited','crashed'].includes(stateRef.current))return
      clearHandshakeWatchdog()
      if(socket){socket.onclose=null;socket.onerror=null;socket.onmessage=null;socket.close();socket=null}
      connect(true)
    }
    // Forced by the liveness watcher (and by tapping the overlay): the user is back, so
    // drop any pending backoff and try immediately.
    const reconnectNow=()=>{
      if(disposed||['exited','crashed'].includes(stateRef.current))return
      reconnectAttempt=0
      reconnect()
    }
    reconnectNowRef.current=reconnectNow
    const socketPhase=():ConnectionPhase=>{
      if(!socket)return 'closed'
      if(socket.readyState===WebSocket.OPEN)return 'open'
      return socket.readyState===WebSocket.CONNECTING?'connecting':'closed'
    }
    const input = term.onData(data => {
      if (shouldSuppressTerminalProtocolResponse(data, inputBackendRef.current)) return
      if (isTerminalProtocolResponse(data)) {
        // Terminal query replies are only meaningful inside the probe window that asked
        // for them, so these are never queued: a late reply is worse than none.
        if (!replaying || replayAllowsTerminalResponses) sendInput(data, true, false)
        return
      }
      const onDataAt = performance.now()
      // Read before anything can clear it: xterm fires this synchronously from inside
      // the `term.paste`/`term.input` call that `performPasteWrite` wrapped.
      const pasteWrite = activePasteWrite
      const capture = pendingInputCapture
        ? { ...pendingInputCapture, onDataAt }
        : null
      pendingInputCapture = null
      if(caretPlacementInputDepth===0)cancelCaretPlacement()
      // Typing is the reader saying they have stopped reading, so a pane peeking at the top
      // of its grid returns to the composer. Deliberately on input rather than on writes:
      // snapping back on output would fight the reader for the whole of a streaming reply.
      // Wheel reports are excluded (`inputEndsPeek`): a drag that pans the peek to its end
      // chains into forwarded scroll reports through this same path, and counting those as
      // typing snapped the peek back mid-gesture for as long as the keyboard stayed up.
      if(inputEndsPeek(data))applyPeekRef.current('input')
      // The same sentence, one viewport further in. A submission moves the *application's*
      // own viewport to its newest output, and that is the one movement the pane forwards
      // nothing for and can never total, so the running estimate has to be dropped rather
      // than spent down. Placed with the peek reset because it is the same rule about the
      // same gesture, and ahead of the replay branch because queued bytes reach the CLI too.
      if(inputResetsAppTail(backendRef.current,data))clearAppTail('submit')
      const shouldBroadcast=attachmentSafeBroadcast(
        broadcastRef.current,
        attachmentPasteDepth+caretPlacementInputDepth+syntheticMouseInputDepth,
      )
      if (replaying) {
        if (pendingInputDecision(pendingUserInputLength, data.length) === 'overflow') {
          // Losing input without saying so is what made this look like the terminal
          // "eating" pastes; past the ceiling the pane owes the user an explanation.
          reportError(t("TerminalPane.b74f06bee7"))
          return
        }
        pendingUserInputLength += data.length
        pendingUserInput.push({ data, broadcast: shouldBroadcast, capture })
        return
      }
      // Wheel scrolls to an application that holds the mouse go through the pacer:
      // xterm emits ~7 scroll reports per notch and the CLI drains them at its own
      // repaint rate, so a fast flick otherwise banks seconds of runaway scrolling
      // (see terminalWheelPacing). Everything else flushes the queue first — a click
      // or keystroke must not overtake the scrolls that preceded it.
      if (isWheelReportBurst(data)) {
        wheelPacer.push(data, shouldBroadcast)
        return
      }
      wheelPacer.flush()
      if (inputIsTraceablePaste(data, capture?.source ?? null, pasteWrite)) {
        tracePaste(data, pasteWrite, capture?.source ?? null)
      }
      sendInput(data, false, shouldBroadcast, false, capture)
    })
    // View keys skip xterm's `input()` so they are never broadcast, and are dropped rather
    // than queued while replaying: the buffer is still being written, and a viewport gesture
    // that arrives seconds after the tap would move the user somewhere they no longer asked
    // for. It still claims input, since asking a session to scroll is this device using it.
    sendViewKeyRef.current = (sequence: string) => {
      if (replaying) return
      // A view command supersedes the wheel gesture: queued scroll reports landing
      // after jump-to-latest would drag the viewport straight back off the tail.
      wheelPacer.discard()
      sendInput(sequence, false, false)
    }
    let mobileInputValue=''
    const notePhysicalInput = (event: Event, source: TerminalInputSource) => {
      const now = performance.now()
      lastHumanInputAt = now
      pendingInputCapture = {
        eventAt: inputEventPerformanceTime(event.timeStamp, now, Date.now()),
        source,
      }
    }
    const terminalKeyCapture = (event: KeyboardEvent) => notePhysicalInput(event, 'keydown')
    const terminalBeforeInputCapture = (event: InputEvent) => notePhysicalInput(event, 'beforeinput')
    // Keyed on `backendRef.current`, matching `mobilePinnedSend` (which keys on
    // the promoted backend). Mobile Enter only becomes a newline when the pinned
    // Send button is actually rendered: resolving against `agent_launch_pending`
    // turns phone Enter into ESC+CR as soon as `claude` is typed at a shell
    // prompt (before Enter launches it) and traps remote shells that never
    // promote locally.
    const mobileLineBreak=()=>mobileEnterPayload(backendRef.current)
    let lineBreakSent=false
    let lineBreakResetTimer:number|undefined
    const markLineBreakSent=()=>{
      lineBreakSent=true
      if(lineBreakResetTimer!==undefined)window.clearTimeout(lineBreakResetTimer)
      lineBreakResetTimer=window.setTimeout(()=>{lineBreakSent=false;lineBreakResetTimer=undefined},0)
    }
    const resetMobileInput=()=>{
      mobileInputValue=''
      if(mobileLiveInput)mobileLiveInput.value=''
    }
    type CaretPlacement = {
      targetColumn: number
      targetRowOffset: number
      lastDirection: -1 | 1 | null
      precision: boolean
      keysSent: number
      startedAt: number
      pendingFrom: TerminalCaretPosition | null
      settleTimer: number | undefined
      watchdogTimer: number | undefined
    }
    let caretPlacement:CaretPlacement|null=null
    const sameCaretPosition=(a:TerminalCaretPosition,b:TerminalCaretPosition)=>a.column===b.column&&a.row===b.row
    const clearCaretTimers=(placement:CaretPlacement)=>{
      if(placement.settleTimer!==undefined)window.clearTimeout(placement.settleTimer)
      if(placement.watchdogTimer!==undefined)window.clearTimeout(placement.watchdogTimer)
      placement.settleTimer=undefined
      placement.watchdogTimer=undefined
    }
    const finishCaretPlacement=(outcome:string)=>{
      const placement=caretPlacement
      if(!placement)return
      clearCaretTimers(placement)
      caretPlacement=null
      diagnoseRender?.('caret_placement_finished',{
        outcome,
        keysSent:placement.keysSent,
        elapsedMs:Math.round(performance.now()-placement.startedAt),
      })
    }
    cancelCaretPlacement=()=>finishCaretPlacement('cancelled')
    const currentCaretPosition=():TerminalCaretPosition=>({
      column:term.buffer.active.cursorX,
      row:term.buffer.active.baseY+term.buffer.active.cursorY,
    })
    const runCaretPlacement=()=>{
      const placement=caretPlacement
      if(!placement||placement.pendingFrom)return
      const resolveCaret=caretResolverForBackend(backendRef.current)
      if(replaying||paneIsHidden()||!resolveCaret){
        finishCaretPlacement('unavailable')
        return
      }
      if(performance.now()-placement.startedAt>6500||placement.keysSent>=2048){
        finishCaretPlacement('limit')
        return
      }
      const snapshot=terminalCaretSnapshot(term)
      const resolved=resolveAnchoredCaretTarget(resolveCaret,snapshot,{
        column:placement.targetColumn,
        rowOffset:placement.targetRowOffset,
      })
      if(!resolved){
        finishCaretPlacement('composer_changed')
        return
      }
      if(sameCaretPosition(resolved.current,resolved.target)){
        finishCaretPlacement('placed')
        return
      }
      const command=caretSteerCommand(resolved.current,resolved.target,term.cols,placement.lastDirection)
      if(!command){finishCaretPlacement('placed');return}
      if(placement.lastDirection!==null&&command.direction!==placement.lastDirection)placement.precision=true
      const count=placement.precision?1:Math.min(command.count,2048-placement.keysSent)
      placement.lastDirection=command.direction
      placement.keysSent+=count
      placement.pendingFrom=resolved.current
      caretPlacementInputDepth+=1
      try{term.input(command.sequence.repeat(count),true)}finally{caretPlacementInputDepth-=1}
      placement.watchdogTimer=window.setTimeout(()=>{
        if(caretPlacement===placement&&placement.pendingFrom)finishCaretPlacement('no_progress')
      },1000)
    }
    const checkCaretPlacement=()=>{
      const placement=caretPlacement
      if(!placement||!placement.pendingFrom)return
      const current=currentCaretPosition()
      if(sameCaretPosition(current,placement.pendingFrom))return
      if(placement.watchdogTimer!==undefined)window.clearTimeout(placement.watchdogTimer)
      placement.watchdogTimer=undefined
      placement.pendingFrom=null
      runCaretPlacement()
    }
    const scheduleCaretPlacementCheck=()=>{
      const placement=caretPlacement
      if(!placement?.pendingFrom)return
      if(placement.settleTimer!==undefined)window.clearTimeout(placement.settleTimer)
      placement.settleTimer=window.setTimeout(()=>{
        if(caretPlacement!==placement)return
        placement.settleTimer=undefined
        checkCaretPlacement()
      },24)
    }
    const caretCursorMove=term.onCursorMove(scheduleCaretPlacementCheck)
    const caretWriteParsed=term.onWriteParsed(scheduleCaretPlacementCheck)
    const caretResize=term.onResize(()=>finishCaretPlacement('resized'))
    const startCaretPlacement=(requested:TerminalCaretPosition)=>{
      finishCaretPlacement('replaced')
      const resolveCaret=caretResolverForBackend(backendRef.current)
      if(replaying||paneIsHidden()||!resolveCaret)return false
      const resolved=resolveCaret(terminalCaretSnapshot(term),requested)
      if(!resolved)return false
      if(sameCaretPosition(resolved.current,resolved.target))return true
      // Like an explicit mobile Arrow key, placement invalidates the IME's textual
      // baseline: a later autocorrect replacement must not be computed across a cursor
      // jump in a draft the hidden bridge does not mirror.
      resetMobileInput()
      caretPlacement={
        targetColumn:resolved.target.column,
        targetRowOffset:resolved.target.row-resolved.promptRow,
        lastDirection:null,
        precision:false,
        keysSent:0,
        startedAt:performance.now(),
        pendingFrom:null,
        settleTimer:undefined,
        watchdogTimer:undefined,
      }
      diagnoseRender?.('caret_placement_started',{
        from:resolved.current,
        target:resolved.target,
        pointer:'terminal',
      })
      runCaretPlacement()
      return true
    }
    const keepMobileCaretAtEnd=()=>{
      if(!mobileLiveInput)return
      const end=mobileLiveInput.value.length
      mobileLiveInput.setSelectionRange(end,end)
    }
    const mobileBeforeInput=(event:InputEvent)=>{
      notePhysicalInput(event, 'beforeinput')
      if(event.inputType!=='insertLineBreak'&&event.inputType!=='insertParagraph')return
      event.preventDefault()
      if(!lineBreakSent)term.input(mobileLineBreak(),true)
      markLineBreakSent()
      resetMobileInput()
    }
    const mobileTextInput=(event:Event)=>{
      if(!mobileLiveInput)return
      if (!pendingInputCapture) notePhysicalInput(event, 'input')
      const next=mobileLiveInput.value
      if(lineBreakSent&&/^[\r\n]*$/.test(next)){
        resetMobileInput();return
      }
      const data=mobileImeDelta(mobileInputValue,next,mobileLineBreak())
      mobileInputValue=next
      if(data)term.input(data,true)
      else pendingInputCapture=null
      if(/[\r\n]/.test(next))resetMobileInput()
      else requestAnimationFrame(keepMobileCaretAtEnd)
    }
    const mobileKeyDown=(event:KeyboardEvent)=>{
      if (isComposingKey(event)) return

      notePhysicalInput(event, 'keydown')
      const sequence:Record<string,string>={
        ArrowUp:'\x1b[A',ArrowDown:'\x1b[B',ArrowRight:'\x1b[C',ArrowLeft:'\x1b[D',
        Home:'\x1b[H',End:'\x1b[F',PageUp:'\x1b[5~',PageDown:'\x1b[6~',Delete:'\x1b[3~',
        Escape:'\x1b',Tab:'\t',
      }
      if(event.key==='Enter'&&!event.isComposing){
        event.preventDefault();term.input(mobileLineBreak(),true);markLineBreakSent();resetMobileInput();return
      }
      if(event.key==='Backspace'&&!mobileInputValue){
        event.preventDefault();term.input('\x7f',true);return
      }
      const data=sequence[event.key]
      if(!data)return
      event.preventDefault();term.input(data,true);resetMobileInput()
    }
    const mobilePaste=(event:ClipboardEvent)=>{
      if(!mobileLiveInput||!event.clipboardData)return
      const image=clipboardImage(Array.from(event.clipboardData.items))
      if(image&&isAgentBackend(backendRef.current)){
        event.preventDefault();resetMobileInput()
        void attachFilesRef.current([image])
        return
      }
      const text=event.clipboardData.getData('text/plain')
      if(!text)return
      notePhysicalInput(event, 'paste')
      event.preventDefault();resetMobileInput();pasteIntoTerminal(term,inputBackendRef.current,text,'mobile');focusTerminalInput()
    }
    mobileLiveInput?.addEventListener('beforeinput',mobileBeforeInput)
    mobileLiveInput?.addEventListener('input',mobileTextInput)
    mobileLiveInput?.addEventListener('keydown',mobileKeyDown)
    mobileLiveInput?.addEventListener('paste',mobilePaste)
    const selectionChange = term.onSelectionChange(() => {
      const text=term.getSelection()
      if(text){cancelCaretPlacement();showSelectionStatus(text)}
      else{lastAutoCopiedSelectionRef.current='';clearSelectionStatus()}
    })
    const autoCopySelection=()=>{
      if(!mobileInput.autoCopySelection)return
      const text=term.getSelection()
      if(!text||text===lastAutoCopiedSelectionRef.current)return
      lastAutoCopiedSelectionRef.current=text
      captureCopy(text,'terminal')
      void copyPreparedText(text).then(copied=>{
        if(!copied)prepareClipboardFallback(text)
      })
    }
    let longPress: number | null = null
    // Whether a touch gesture is in flight on this grid, and when the last one ended. A
    // phone replays a press it could not deliver natively as `mousedown`/`mouseup`/`click`
    // after the gesture resolves, and these two are how `mobileMouseClaim` recognises that
    // replay. Measured from the *end* on purpose - see `touchCompatMouseEvent` for what
    // measuring from the start silently capped. `performance.now()`, because a wall clock
    // that steps would decide a gesture ended in the future and suppress nothing.
    let touchGestureActive = false
    let touchGestureEndedAt: number | null = null
    let activePointerId:number|null=null
    let tap:{
      pointerId:number
      pointerType:CaretPointerType
      startX:number
      startY:number
      px:number
      py:number
      moved:boolean
      primary:boolean
      modified:boolean
    }|null=null
    let touch:{
      pointerId:number
      lastY:number
      /** Monotonic gesture start, so a report can say how long the hold was. */
      startedAt:number
      startX:number
      startY:number
      px:number
      py:number
      moved:boolean
      /** Sub-row scroll travel carried between move events. */
      pixels:number
      applicationInputPixels:number
      applicationReports:number
      /** Everything this gesture actually moved, so one that moved nothing can say so. */
      panPixels:number
      terminalSteps:number
      terminalMoved:boolean
      selecting:{start:TerminalCell;length:number}|null
    }|null=null
    // Focus (and the soft keyboard) is deferred to release: only a still tap sets this,
    // so a scroll or selection drag never raises the keyboard mid-gesture.
    let focusOnMouseClaim=false
    // What was holding the soft keyboard up when this touch landed, so a gesture that
    // turns out not to be typing can hand it back. Not raising the keyboard is only half
    // of leaving it alone: every touch here lands on non-editable content (the live input
    // is a 1px `pointer-events:none` bridge), and Android lowers the keyboard whenever a
    // touch resolves against something that is not the focused field. That is what took
    // the keyboard away mid long-press-and-drag, with nothing in this file asking for it.
    let softKeyboardBeforeGesture:HTMLElement|null=null
    // The dismissal count when this touch landed, so a restore can tell "the platform took
    // the keyboard" from "the user asked for it to go".
    let softKeyboardDismissalsBeforeGesture=0
    // Set while a gesture is in flight *and* the bridge itself was the field holding the
    // keyboard up when it began, which is when the bridge refuses to be blurred. Narrow on
    // purpose: it makes the hold incapable of raising a keyboard that was down, and it
    // stands down in read mode and with the draft composer open for free, because the
    // bridge is blurred in both and so cannot have been the holder. See
    // `shouldHoldBridgeFocus`.
    let holdingBridgeFocus=false
    // Prevention, where `restoreSoftKeyboard` is repair. The repair runs a frame after the
    // gesture ends, so for the whole of a long-press-and-drag the keyboard is really down
    // and the pane reflows twice around it — the reserved strip is handed back, which
    // resizes xterm and moves the cells out from under the finger, and the peek translate
    // reverts. Re-focusing synchronously inside the platform's own `focusout` keeps the IME
    // from animating out at all, so none of that happens and there is nothing to repair.
    const keepBridgeFocused=(event:FocusEvent)=>{
      if(!mobileLiveInput)return
      const incoming=event.relatedTarget
      if(!shouldHoldBridgeFocus({
        holding:holdingBridgeFocus,
        dismissalsAtGestureStart:softKeyboardDismissalsBeforeGesture,
        dismissals:softKeyboardDismissals(),
        incoming:incoming instanceof HTMLElement?incoming:null,
      })){
        // A deliberate dismissal ends the hold outright; letting it stand would re-raise the
        // keyboard on the next stray blur of the same gesture.
        if(softKeyboardDismissals()!==softKeyboardDismissalsBeforeGesture)holdingBridgeFocus=false
        return
      }
      mobileLiveInput.focus({preventScroll:true})
    }
    let forwardingTerminalMouse=false
    let selectionScrollTimer:number|undefined
    let selectionScrollDir=0
    const stopSelectionScroll=()=>{if(selectionScrollTimer!==undefined){window.clearInterval(selectionScrollTimer);selectionScrollTimer=undefined}selectionScrollDir=0}
    const cancelLongPress = () => { if (longPress !== null) window.clearTimeout(longPress); longPress = null }
    // One rendered row, in pixels: the unit both drag targets are measured in - the scroll
    // xterm's own viewport takes, and the scroll an application receives as whole wheel
    // reports. Falls back to xterm's default cell height for a pane with no element yet.
    const paneRowHeight = () => (term.element?.getBoundingClientRect().height??term.rows*13)/Math.max(term.rows,1)
    /**
     * Hand an application holding the mouse `rows` worth of scroll, one wheel event per row.
     *
     * The event count is the scroll: xterm turns each wheel event into exactly one scroll
     * report whatever magnitude it carries, so a single event asking for eight rows delivers
     * one. Line mode also steps around the pixel branch's own arithmetic, which divides by the
     * row height and then damps any delta under 50px to 30% of itself. A touch drag reports
     * 10-40px per move, so every one of them was being cut to a third before this.
     *
     * Bounded because the loop is driven by a measured row height: a pane mid-relayout can
     * report a hairline row, and no gesture means thousands of events.
     */
    const forwardApplicationScroll = (rows:number,clientX:number,clientY:number) => {
      const step = rows < 0 ? -1 : 1
      const count = Math.min(Math.abs(rows), APPLICATION_SCROLL_MAX_ROWS)
      for (let sent = 0; sent < count; sent++) {
        term.element?.dispatchEvent(new WheelEvent('wheel',{
          bubbles:true,cancelable:true,clientX,clientY,
          deltaY:step,deltaMode:WheelEvent.DOM_DELTA_LINE,
        }))
      }
    }
    const cellAt = (clientX:number,clientY:number) => {
      const screen = term.element?.querySelector<HTMLElement>('.xterm-screen')
      if (!screen) return null
      return terminalCellAtPoint(
        clientX,
        clientY,
        screen.getBoundingClientRect(),
        term.cols,
        term.rows,
        term.buffer.active.viewportY,
      )
    }
    const applyTouchSelection=(clientX:number,clientY:number)=>{
      if(!touch?.selecting)return
      const cell=cellAt(clientX,clientY)
      if(!cell)return
      const span=terminalSelectionSpan(touch.selecting.start,touch.selecting.length,cell,term.cols)
      term.select(span.column,span.row,span.length)
    }
    // Dragging a touch selection into the top/bottom edge scrolls the viewport on a
    // timer (finger held still fires no move events) and re-extends the selection over
    // the newly revealed rows, matching desktop drag-select.
    const updateSelectionAutoScroll=(clientY:number)=>{
      const rect=term.element?.getBoundingClientRect()
      if(!rect){stopSelectionScroll();return}
      const zone=Math.max(20,rect.height/Math.max(term.rows,1))
      const dir=clientY>rect.bottom-zone?1:clientY<rect.top+zone?-1:0
      if(dir===0){stopSelectionScroll();return}
      selectionScrollDir=dir
      if(selectionScrollTimer!==undefined)return
      selectionScrollTimer=window.setInterval(()=>{
        if(!touch?.selecting){stopSelectionScroll();return}
        const before=term.buffer.active.viewportY
        term.scrollLines(selectionScrollDir)
        if(term.buffer.active.viewportY===before){stopSelectionScroll();return}
        applyTouchSelection(touch.px,touch.py)
      },60)
    }
    const pointerClaim = (event: PointerEvent) => {
      // Touching the terminal is the user asking for the keyboard on this device, and
      // that always wins: it is the one signal no heuristic should be able to override.
      lastInteractionAt = Date.now()
      claimInput('gesture')
      cancelCaretPlacement()
      activePointerId=event.pointerId
      const pointerType:CaretPointerType=event.pointerType==='touch'||event.pointerType==='pen'?event.pointerType:'mouse'
      tap={
        pointerId:event.pointerId,
        pointerType,
        startX:event.clientX,
        startY:event.clientY,
        px:event.clientX,
        py:event.clientY,
        moved:false,
        primary:event.isPrimary&&event.button===0&&event.detail<=1,
        modified:event.altKey||event.ctrlKey||event.metaKey||event.shiftKey,
      }
      if (event.pointerType === 'touch') {
        touchGestureActive = true
        softKeyboardBeforeGesture=softKeyboardHolder()
        softKeyboardDismissalsBeforeGesture=softKeyboardDismissals()
        holdingBridgeFocus=!!mobileLiveInput&&softKeyboardBeforeGesture===mobileLiveInput
        // Nothing about the keyboard may move this grid until the finger is off it.
        terminalGestureActiveRef.current=true
        setKeyboardGestureHold(true)
        touch={
          pointerId:event.pointerId,lastY:event.clientY,startedAt:performance.now(),
          startX:event.clientX,startY:event.clientY,
          px:event.clientX,py:event.clientY,moved:false,pixels:0,
          applicationInputPixels:0,applicationReports:0,
          panPixels:0,terminalSteps:0,terminalMoved:false,selecting:null,
        }
        cancelLongPress()
        if(mobileInput.longPress==='context_menu')longPress = window.setTimeout(() => {
          const cell = cellAt(event.clientX,event.clientY)
          const line = cell ? term.buffer.active.getLine(cell.row)?.translateToString(true) : ''
          if (cell && line !== undefined) {
            const word = terminalWordRange(line,cell.column)
            term.select(word.start,cell.row,Math.max(1,word.length))
            if (touch?.pointerId === event.pointerId) {
              touch.selecting={start:{column:word.start,row:cell.row},length:Math.max(1,word.length)}
            }
            navigator.vibrate?.(20)
          }
          longPress = null
        },450)
      }
    }
    const mobileMouseClaim=(event:MouseEvent)=>{
      if(forwardingTerminalMouse)return
      if(!touchCompatMouseEvent({
        gestureActive:touchGestureActive,
        endedAt:touchGestureEndedAt,
        now:performance.now(),
      }))return
      // The synthesized tap after a drag (scroll/selection) is swallowed without
      // focusing, so only a genuine tap raises the soft keyboard. Swallowed in the capture
      // phase, which is also what keeps the replay away from xterm's own `mousedown`
      // (`preventDefault(); this.focus()`) - `preventDefault` alone would not, because that
      // focus is imperative rather than the event's default action.
      event.preventDefault();event.stopPropagation()
      if(focusOnMouseClaim)focusTerminalInput()
    }
    const pointerMove=(event:PointerEvent)=>{
      if(tap&&event.pointerId===tap.pointerId){
        tap.px=event.clientX;tap.py=event.clientY
        const threshold=tap.pointerType==='touch'?10:5
        if(!tap.moved&&Math.hypot(event.clientX-tap.startX,event.clientY-tap.startY)>threshold)tap.moved=true
      }
      if(event.pointerType!=='touch'||!touch||event.pointerId!==touch.pointerId)return
      if(!touch.moved&&Math.hypot(event.clientX-touch.startX,event.clientY-touch.startY)>10)touch.moved=true
      if(touch.selecting){
        touch.px=event.clientX;touch.py=event.clientY
        event.preventDefault()
        applyTouchSelection(event.clientX,event.clientY)
        updateSelectionAutoScroll(event.clientY)
        return
      }
      if(Math.abs(event.clientY-touch.startY)>8)cancelLongPress()
      const mouseActive=term.modes.mouseTrackingMode!=='none'
      const dragTarget=mobileDragTarget(mobileInput.verticalDrag,mouseActive)
      if(dragTarget==='disabled'){touch.lastY=event.clientY;return}
      // The keyboard covers part of a grid that cannot be shrunk to fit it, so this pane is a
      // window on a taller sheet — and a drag moves the window before it moves anything inside
      // it. Nearest content first: what the keyboard hides is the top of the *current* screen,
      // which is closer than the harness's own history, and on the alternate screen that
      // history cannot be reached by scrolling at all. Only the share of the finger the window
      // could not spend chains through to the scroll below, so a drag that runs the window to
      // its end keeps going into scrollback without a second gesture.
      const rawDy=event.clientY-touch.lastY
      const panInset=effectiveKeyboardInsetRef.current
      const panned=panInset>0?clampPeekOffset(peekOffsetRef.current+rawDy,panInset):peekOffsetRef.current
      const panMoved=panned-peekOffsetRef.current
      const panShare=rawDy===0?0:panMoved/rawDy
      if(panMoved!==0){
        event.preventDefault()
        touch.panPixels+=Math.abs(panMoved)
        setPeekOffsetValueRef.current(panned,false)
      }
      const delta=touchWheelDelta(touch.lastY,event.clientY,mobileInput)*(1-panShare)
      touch.lastY=event.clientY
      if(!delta)return
      // Claimed before the row check: a sub-row move is still part of this drag, and letting it
      // through would hand the browser a page scroll partway through a gesture.
      event.preventDefault()
      const rowHeight=paneRowHeight()
      if(dragTarget==='terminal'){
        const budget=terminalScrollSteps(touch.pixels+delta,rowHeight)
        touch.pixels=budget.remainder
        if(!budget.steps)return
        // Counted before the call, not after: `scrollLines` on a buffer with no scrollback
        // is a no-op, and the point of the tally is to tell "the pane asked for a scroll"
        // apart from "the pane got one".
        touch.terminalSteps+=Math.abs(budget.steps)
        const before=term.buffer.active.viewportY
        term.scrollLines(budget.steps)
        touch.terminalMoved=touch.terminalMoved||term.buffer.active.viewportY!==before
        return
      }
      const budget=applicationTouchScroll(
        {pixels:touch.pixels},delta,rowHeight,applicationTouchScrollProfile(backendRef.current),
      )
      touch.pixels=budget.remainder
      touch.applicationInputPixels+=Math.abs(delta)
      touch.applicationReports+=Math.abs(budget.steps)
      if(!budget.steps)return
      // This scroll belongs to the application, so nothing in xterm's buffer will ever record
      // it. The drags this pane forwards are its only evidence of where that viewport is, so
      // it totals them: a drag back through the history raises the chip, and a drag toward
      // the newest output spends the same total back down to zero and takes it away again.
      // Both halves matter - a reader who scrolls their own way back to the newest output is
      // otherwise left with a chip that only a tap can dismiss, on a viewport already sitting
      // exactly where the tap would send it. Totalled in the rows actually forwarded rather
      // than the finger's pixels, which is what the application moved by.
      appTailDistanceRef.current=trackAppTailDistance(appTailDistanceRef.current,budget.distance)
      const off=appOffTailByDistance(appTailDistanceRef.current,rowHeight)
      if(off!==appOffTailRef.current){
        appOffTailRef.current=off;setAppOffTail(off)
        recordTerminalRenderDiagnostic(session.id,'app_tail_estimate',{off,distance:appTailDistanceRef.current,rowHeight})
      }
      forwardApplicationScroll(budget.steps,event.clientX,event.clientY)
    }
    const forwardTerminalMouseTap=(clientX:number,clientY:number)=>{
      const screen=term.element?.querySelector<HTMLElement>('.xterm-screen')
      if(!screen)return false
      forwardingTerminalMouse=true
      syntheticMouseInputDepth+=1
      try{
        dispatchTerminalMouseTap(screen,clientX,clientY)
      }finally{
        syntheticMouseInputDepth-=1
        forwardingTerminalMouse=false
      }
      return true
    }
    /**
     * Everything a touch gesture owes back when the finger leaves, in the one order that works.
     *
     * Deferred a frame because the platform makes its own focus decision as the touch
     * resolves, and anything done inside the handler is undone by it. Within that frame the
     * copy runs first (it reads the selection, which a focus move can clear), then the
     * keyboard repair, and the gesture's grip on the layout is released last — the pane must
     * not act on a "the keyboard went away" reading it is one line away from contradicting.
     *
     * `gesture` is null for a release that was not a touch, and for one whose touch state
     * has already been torn down. It gates only the report — every release is unconditional,
     * because a held flag is the failure that lasts.
     */
    const endTouchGesture=(
      gesture:{selecting:boolean;moved:boolean;startedAt:number}|null,
      restoreKeyboard:HTMLElement|null,
      beforeRestore?:()=>void,
    )=>{
      const dismissalsAtStart=softKeyboardDismissalsBeforeGesture
      const keyboardUpAtStart=!!softKeyboardBeforeGesture
      const typingTap=focusOnMouseClaim
      softKeyboardBeforeGesture=null
      // Keyed off the flag itself rather than off `gesture`, and every release below is
      // unconditional for the same reason: these all fail *closed* — a gesture flag left
      // set would suppress every mouse event and freeze this pane's keyboard layout for
      // the rest of its life, which is far worse than releasing one that was never set.
      if(touchGestureActive){touchGestureActive=false;touchGestureEndedAt=performance.now()}
      requestAnimationFrame(()=>{
        beforeRestore?.()
        const restored=restoreSoftKeyboard(restoreKeyboard,dismissalsAtStart)
        holdingBridgeFocus=false
        terminalGestureActiveRef.current=false
        setKeyboardGestureHold(false)
        // A restore makes the deferred reading stale by construction: the pane was told the
        // keyboard had gone and has just put it back, so the authoritative inset is the one
        // the viewport is about to report. Applying the stale zero would hand the reserved
        // strip back and take it again for nothing.
        if(restored)deferredKeyboardInsetRef.current=null
        flushDeferredKeyboardInsetRef.current()
        // The invariant, reporting its own violations. A gesture that was not a typing tap
        // must leave the keyboard exactly as it found it in *both* directions, and only one
        // of those directions had any guard at all before this change. The symptom is
        // unfalsifiable from outside — "it sometimes opens the keyboard" names no layer and
        // no gesture — so this says which gesture, which direction, and how long the hold
        // was, since duration is exactly what the old compat-mouse window was really capping.
        // A deliberate dismissal mid-gesture is a decision, not a violation.
        if(!gesture||typingTap||softKeyboardDismissals()!==dismissalsAtStart)return
        const keyboardUpNow=!!softKeyboardHolder()
        if(keyboardUpNow===keyboardUpAtStart)return
        const active=deepActiveElement(document)
        reportInputDiagnostic('mobile_gesture_keyboard_changed',{
          backend:backendRef.current,
          direction:keyboardUpNow?'opened':'closed',
          selecting:gesture.selecting,
          moved:gesture.moved,
          durationMs:Math.round(performance.now()-gesture.startedAt),
          restoreAttempted:!!restoreKeyboard,
          restored,
          activeTag:(active?.tagName??'').toLowerCase(),
          activeInputMode:active?.inputMode??'',
          keyboardInset:keyboardInsetRef.current,
          reserved:keyboardReservedRef.current,
          peekOffset:Math.round(peekOffsetRef.current),
        })
      })
    }
    const pointerEnd=(event:PointerEvent)=>{
      if(activePointerId!==event.pointerId)return
      activePointerId=null
      const endedTap=tap&&tap.pointerId===event.pointerId?tap:null
      tap=null
      // A quick, still tap means "type here" and raises the keyboard; a drag (scroll or
      // selection) does not. keyboardOff mode ignores the focus regardless.
      focusOnMouseClaim=event.pointerType==='touch'&&!!touch&&!touch.selecting&&!touch.moved
      if(endedTap){
        const action=terminalTapAction({
          backend:backendRef.current,
          pointerType:endedTap.pointerType,
          still:!endedTap.moved,
          primary:endedTap.primary,
          modified:endedTap.modified,
          readMode:keyboardOffRef.current||mobileDraftOpenRef.current,
          hasSelection:!!touch?.selecting||term.hasSelection(),
          mouseTracking:term.modes.mouseTrackingMode!=='none',
        })
        if(action==='forward-mouse')forwardTerminalMouseTap(endedTap.px,endedTap.py)
        if(action==='steer-caret'){
          const screen=term.element?.querySelector<HTMLElement>('.xterm-screen')
          if(screen){
            const requested=terminalCaretAtPoint(
              endedTap.px,endedTap.py,screen.getBoundingClientRect(),term.cols,term.rows,term.buffer.active.viewportY,
            )
            if(!startCaretPlacement(requested)&&!replaying&&!paneIsHidden()){
              const resolveCaret=caretResolverForBackend(backendRef.current)
              const unread=resolveCaret&&unreadComposerTap(
                backendRef.current,resolveCaret,terminalCaretSnapshot(term),requested,
              )
              if(unread)reportInputDiagnostic(CARET_COMPOSER_UNREAD_PHASE,unread)
            }
          }
        }
      }
      if(focusOnMouseClaim)focusTerminalInput()
      if(touch?.applicationInputPixels){
        recordTerminalRenderDiagnostic(session.id,'mobile_application_scroll',{
          backend:backendRef.current,
          inputPixels:Math.round(touch.applicationInputPixels),
          reports:touch.applicationReports,
        })
      }
      // A deliberate vertical drag that moved nothing at all. Reported durably because the
      // symptom is unfalsifiable from the outside — "swiping does nothing" names no layer,
      // and the drag has four possible destinations (peek pan, xterm scrollback, a
      // forwarded wheel, or `disabled`) that all look identical when they fail. This says
      // which one it took and what the pane believed at the time, so the next occurrence
      // arrives as evidence rather than as another round of theories. Rate-limited to one
      // per second per session by the daemon.
      if(touch&&!touch.selecting){
        const travel=Math.abs(touch.py-touch.startY)
        const moved=touch.panPixels>0||touch.terminalMoved||touch.applicationReports>0
        if(travel>=MOBILE_DRAG_INERT_MIN_TRAVEL_PX&&!moved){
          const buffer=term.buffer.active
          reportInputDiagnostic('mobile_drag_inert',{
            backend:backendRef.current,
            target:mobileDragTarget(mobileInput.verticalDrag,term.modes.mouseTrackingMode!=='none'),
            mouseTracking:term.modes.mouseTrackingMode,
            bufferType:term.buffer.active.type,
            scrollback:buffer.length-term.rows,
            travelPx:Math.round(travel),
            terminalStepsAsked:touch.terminalSteps,
            keyboardInset:keyboardInsetRef.current,
            reserved:keyboardReservedRef.current,
            peekOffset:Math.round(peekOffsetRef.current),
            rowHeight:Math.round(paneRowHeight()),
          })
        }
      }
      const gesture=touch?{selecting:!!touch.selecting,moved:touch.moved,startedAt:touch.startedAt}:null
      stopSelectionScroll();cancelLongPress();touch=null;commitPeekOffsetRef.current()
      // A gesture that was not a typing tap gives the keyboard back exactly as it found
      // it — up if it was up, down if it was down. `focusOnMouseClaim` already owns the
      // other case, so the two never both act.
      endTouchGesture(gesture,focusOnMouseClaim?null:softKeyboardBeforeGesture,autoCopySelection)
    }
    const pointerCancel=(event:PointerEvent)=>{
      if(activePointerId!==event.pointerId)return
      const gesture=touch?{selecting:!!touch.selecting,moved:touch.moved,startedAt:touch.startedAt}:null
      activePointerId=null;tap=null;focusOnMouseClaim=false;stopSelectionScroll();cancelLongPress();touch=null;commitPeekOffsetRef.current()
      // A cancelled pointer is the platform taking the gesture over, which is precisely
      // when it lowers the keyboard without anything here asking. Nothing typed, so the
      // keyboard state before the touch is the one to keep.
      endTouchGesture(gesture,softKeyboardBeforeGesture)
    }
    const openMenu = (event: MouseEvent) => {
      // The terminal body has no context menu: right-click stays out of the
      // terminal surface entirely. Suppress the browser/desktop menu and the
      // touch long-press selection gesture, but never open our own menu here.
      event.preventDefault()
    }
    // The last native paste this pane took ownership of, so the alarm below can tell a
    // paste that reached xterm's own handler from one this pane deliberately let pass.
    let claimedPasteEvent: Event | null = null
    const pasteEvent = (event: ClipboardEvent) => {
      const data=event.clipboardData
      if (!data) return
      if (isAgentBackend(backendRef.current)) {
        const transferred=Array.from(data.files)
        const image = clipboardImage(Array.from(data.items))
        const files:Blob[]=transferred.length?transferred:image?[image]:[]
        if(files.length){
          event.preventDefault()
          event.stopPropagation()
          claimedPasteEvent=event
          void attachFilesRef.current(files)
          return
        }
      }
      const text=data.getData('text/plain')
      if(!text)return
      notePhysicalInput(event, 'paste')
      if(claimTerminalTextPaste(event,value=>{
        pasteIntoTerminal(term,inputBackendRef.current,value,'native')
      }))claimedPasteEvent=event
    }
    /**
     * A text paste that reached xterm's own textarea handler.
     *
     * Every terminal paste is supposed to be claimed by `pasteEvent` in the capture
     * phase, where `stopPropagation` keeps it from ever reaching this element - so this
     * listener firing means the claim was bypassed, and the payload went out with
     * whatever bracketing xterm's mirror of the child's mode happened to say. That is
     * the shape of every "Ctrl+V submits my paste line by line" report, and it was
     * previously indistinguishable from a healthy paste in the logs: the trace fires
     * from `onData`, which cannot see which DOM listener produced the bytes.
     *
     * Content-free by construction - a length and two booleans, no excerpt - because it
     * rides the ordinary input-diagnostic clamp rather than the trace's wider one.
     */
    const unclaimedPaste = (event: ClipboardEvent) => {
      if (event === claimedPasteEvent) return
      const text = event.clipboardData?.getData('text/plain') || ''
      if (!text) return
      reportInputDiagnostic(PASTE_UNCLAIMED_PHASE, {
        backend: backendRef.current,
        bracketedPasteMode: term.modes.bracketedPasteMode,
        chars: text.length,
        multiline: /[\r\n]/.test(text),
        targetTag: (event.target instanceof HTMLElement ? event.target.tagName : '') || '',
      })
    }
    /**
     * Ctrl+V while the keyboard is somewhere that will not take it.
     *
     * `pasteEvent` only sees pastes dispatched inside the terminal host. Click a rail
     * button, a session tab, or anything else that is focusable but not editable, press
     * Ctrl+V, and the browser dispatches the paste to that element instead: this pane
     * never hears it, xterm never hears it, and the paste silently goes nowhere - which
     * reads to the user as exactly the same defect as a paste that went out wrong.
     *
     * Routed by `currentInsertTarget`, the same last-focused-surface record every other
     * insert path uses, so at most one pane can answer and a paste is never delivered to
     * a terminal the user was not last typing into. Everything that would legitimately
     * receive the paste itself is stepped around first: another terminal's own host,
     * a real text field anywhere in the app, and any open dialog.
     */
    const documentPaste = (event: ClipboardEvent) => {
      const target = event.target
      const focused = document.activeElement
      const insertTarget = currentInsertTarget()
      // `.terminal-host` matches ANY pane's host, not only this one's: that host's own
      // capture listener owns the paste, and this one runs first (document is above it),
      // so a check scoped to `host.current` would have one pane adopt another's event.
      if (!strayPasteBelongsToPane({
        paneHidden: paneIsHidden(),
        targetInTerminalHost: target instanceof Element
          ? !!target.closest('.terminal-host')
          : !!(host.current && target instanceof Node && host.current.contains(target)),
        inDialog: (target instanceof Element && !!target.closest('[role="dialog"]'))
          || (focused instanceof Element && !!focused.closest('[role="dialog"]')),
        focusHeldByOtherField: focusHeldByOtherField(activeEditableField()),
        focusedTerminalSessionId: insertTarget?.kind === 'terminal' ? insertTarget.sessionId : null,
        sessionId: session.id,
      })) return
      pasteEvent(event)
    }
    const hasFiles = (event: DragEvent) => Array.from(event.dataTransfer?.types || []).includes('Files')
    const dragEnter = (event: DragEvent) => {
      if (!hasFiles(event)) return
      event.preventDefault()
      if (isAgentBackend(backendRef.current) && !['exited','crashed'].includes(stateRef.current)) setFileDropActive(true)
    }
    const dragOver = (event: DragEvent) => {
      if (!hasFiles(event)) return
      event.preventDefault()
      if (event.dataTransfer) {
        event.dataTransfer.dropEffect = isAgentBackend(backendRef.current) && !['exited','crashed'].includes(stateRef.current) ? 'copy' : 'none'
      }
    }
    const dragLeave = (event: DragEvent) => {
      const next = event.relatedTarget
      if (next instanceof Node && host.current?.contains(next)) return
      setFileDropActive(false)
    }
    const drop = (event: DragEvent) => {
      if (!hasFiles(event)) return
      event.preventDefault()
      event.stopPropagation()
      setFileDropActive(false)
      if (!isAgentBackend(backendRef.current)) {
        reportError(t("TerminalPane.f868eec493"))
        return
      }
      const files=Array.from(event.dataTransfer?.files||[])
      if (!files.length) {
        reportError(t("TerminalPane.9741f0741d"))
        return
      }
      void attachFilesRef.current(files)
    }
    host.current.addEventListener('pointerdown', pointerClaim)
    host.current.addEventListener('mousedown',mobileMouseClaim,true)
    // On xterm's screen element: its link handler listens there and its mouse reporting on
    // the parent, so stopping the press here keeps the link and drops the report. The
    // release goes with it, because xterm only listens for one after reporting a press.
    const withholdLinkPressReport=(event:MouseEvent)=>{
      if(!withholdLinkPress(event,{
        overLink:pointerOverLink,
        applicationHoldsMouse:term.modes.mouseTrackingMode!=='none',
      }))return
      event.preventDefault();event.stopPropagation()
      term.focus()
      reportInputDiagnostic(LINK_PRESS_WITHHELD_PHASE,{
        backend:backendRef.current,
        mouseTracking:term.modes.mouseTrackingMode,
      })
    }
    term.element?.querySelector<HTMLElement>('.xterm-screen')
      ?.addEventListener('mousedown',withholdLinkPressReport)
    host.current.addEventListener('keydown', terminalKeyCapture, true)
    host.current.addEventListener('beforeinput', terminalBeforeInputCapture, true)
    window.addEventListener('pointermove', pointerMove)
    window.addEventListener('pointerup', pointerEnd)
    window.addEventListener('pointercancel', pointerCancel)
    mobileLiveInput?.addEventListener('focusout', keepBridgeFocused)
    // Focus alone is ambiguous: the pane focuses its own terminal on attach and on tab
    // switches. Only focus that follows a real interaction claims as a gesture.
    host.current.addEventListener('focusin', claimOnFocus)
    host.current.addEventListener('contextmenu', openMenu)
    host.current.addEventListener('paste', pasteEvent, true)
    // Bubble phase on xterm's own textarea: the capture listener above stops a claimed
    // paste before it can reach this element, so anything that arrives here is a paste
    // the pane did not own. Registered after `term.open`, hence after xterm's handler,
    // which stops propagation but not its element's remaining listeners.
    term.textarea?.addEventListener('paste', unclaimedPaste)
    document.addEventListener('paste', documentPaste, true)
    host.current.addEventListener('dragenter', dragEnter)
    host.current.addEventListener('dragover', dragOver)
    host.current.addEventListener('dragleave', dragLeave)
    host.current.addEventListener('drop', drop)
    const observer = new ResizeObserver(scheduleBurstFit)
    observer.observe(host.current)
    // The width-cap notice needs its own observer on the *track*, because the one
    // above watches the host and a capped host is precisely the one that stops
    // resizing. Separate rather than folded into `scheduleBurstFit` so a drag that the
    // cap absorbs costs two `clientWidth` reads instead of a fit proposal per frame:
    // by construction none of those frames can change the grid.
    const trackObserver = new ResizeObserver(() => judgeWidthCap())
    if (host.current.parentElement) trackObserver.observe(host.current.parentElement)
    const intersection = typeof IntersectionObserver === 'undefined' ? null : new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting)) scheduleFullRedraw()
    })
    intersection?.observe(host.current)
    window.addEventListener('resize', scheduleBurstFit)
    // Redraw only: reconnect decisions all belong to the liveness watcher below, which
    // owns the attempt bookkeeping and can also recover from a stalled handshake.
    // Scheduled in both directions: becoming hidden is what deregisters this pane's
    // viewport, so the PTY stops being sized for a window nobody is looking at.
    const onVisibility=()=>{if(paneIsHidden()){cancelCaretPlacement();scheduleFit()}else{flushOutputAck();scheduleFullRedraw()}}
    const onPageShow=()=>scheduleFullRedraw()
    const onWindowFocus=()=>scheduleFullRedraw()
    document.addEventListener('visibilitychange',onVisibility)
    window.addEventListener('pageshow',onPageShow)
    window.addEventListener('focus',onWindowFocus)
    const stopLivenessWatch=watchLiveness({
      phase:socketPhase,
      attemptStartedAt:()=>attemptStartedAt,
      nextAttemptAt:()=>nextAttemptAt,
      // An exited or crashed session has nothing left to attach to.
      enabled:()=>!disposed&&!['exited','crashed'].includes(stateRef.current),
      reconnect:reconnectNow,
    })
    window.visualViewport?.addEventListener('resize',scheduleBurstFit)
    window.addEventListener(PRESENCE_REPORTED_EVENT, onPresenceReported)
    connect(false)
    return () => { disposed=true;finishCaretPlacement('disposed');stopSelectionScroll();stopLivenessWatch();stopInputStallWatch();clearHandshakeWatchdog();reconnectNowRef.current=()=>{};if(reconnectTimer!==undefined)clearTimeout(reconnectTimer);if(lineBreakResetTimer!==undefined)clearTimeout(lineBreakResetTimer);if(outputAckTimer!==undefined)clearTimeout(outputAckTimer);if(composerReadingTimer!==undefined)window.clearTimeout(composerReadingTimer);window.clearInterval(terminalStateTimer);if(keyboardSettleTimer!==undefined)window.clearTimeout(keyboardSettleTimer);scheduleKeyboardSettleRef.current=()=>{};bufferChange.dispose();tailScroll.dispose();tailRender.dispose();writeParsed.dispose();renderDiagnostic?.dispose();input.dispose();wheelPacer.dispose();selectionChange.dispose();caretCursorMove.dispose();caretWriteParsed.dispose();caretResize.dispose();cancelLongPress();observer.disconnect();trackObserver.disconnect();intersection?.disconnect();window.cancelAnimationFrame(fitFrame);window.cancelAnimationFrame(redrawFrame);surfaceRepair?.cancel();window.cancelAnimationFrame(visibilityFrame);window.clearTimeout(surfaceConfirmTimer);window.removeEventListener('resize',scheduleBurstFit);window.visualViewport?.removeEventListener('resize',scheduleBurstFit);viewportScheduler.cancel();document.removeEventListener('visibilitychange',onVisibility);window.removeEventListener('pageshow',onPageShow);window.removeEventListener('focus',onWindowFocus);window.removeEventListener('error',onRenderError);window.removeEventListener('pointermove',pointerMove);window.removeEventListener('pointerup',pointerEnd);window.removeEventListener('pointercancel',pointerCancel);window.removeEventListener('mux:theme',onTheme);window.removeEventListener(PRESENCE_REPORTED_EVENT,onPresenceReported);mobileLiveInput?.removeEventListener('beforeinput',mobileBeforeInput);mobileLiveInput?.removeEventListener('input',mobileTextInput);mobileLiveInput?.removeEventListener('keydown',mobileKeyDown);mobileLiveInput?.removeEventListener('paste',mobilePaste);mobileLiveInput?.removeEventListener('focusout',keepBridgeFocused);holdingBridgeFocus=false;terminalGestureActiveRef.current=false;deferredKeyboardInsetRef.current=null;setKeyboardGestureHold(false);if(mobileLiveInput)mobileLiveInput.value='';host.current?.removeEventListener('pointerdown',pointerClaim);host.current?.removeEventListener('mousedown',mobileMouseClaim,true);host.current?.removeEventListener('keydown',terminalKeyCapture,true);host.current?.removeEventListener('beforeinput',terminalBeforeInputCapture,true);host.current?.removeEventListener('focusin',claimOnFocus);host.current?.removeEventListener('contextmenu',openMenu);host.current?.removeEventListener('paste',pasteEvent,true);term.textarea?.removeEventListener('paste',unclaimedPaste);document.removeEventListener('paste',documentPaste,true);host.current?.removeEventListener('dragenter',dragEnter);host.current?.removeEventListener('dragover',dragOver);host.current?.removeEventListener('dragleave',dragLeave);host.current?.removeEventListener('drop',drop);if(socket){socket.onclose=null;socket.close()}term.dispose();termRef.current=null;searchRef.current=null;focusTerminalInputRef.current=()=>{};pasteAttachmentRef.current=()=>{};claimInputRef.current=()=>{};resizeToPaneRef.current=()=>{};applyBaseFontRef.current=()=>{};applyFontFamilyRef.current=()=>{} }
    // `keybindings` used to be a dependency here, so every keymap edit tore down and
    // rebuilt the terminal. The key handler now asks `keymapDispatch` at the moment
    // it fires, so a changed map is picked up without remounting anything.
  }, [session.id, scrollback, rendererPreference, windowsPty, mobileInput, remountEpoch])

  // A pane spawned as a shell chose WebGL, and a promotion can make that the wrong
  // renderer: a harness declaring `webgl_unsafe` keeps an alternate-screen surface that
  // can come back from a hidden compositing interval live but corrupt, with no
  // context-loss event to recover from. The choice is made once inside the construction
  // effect and that effect deliberately does not re-run on a backend change, so this is
  // the one member of the stale-backend family a live ref cannot repair - the addon has
  // to be disposed from outside. Dropping it is cheap and needs no remount: the DOM
  // renderer is what xterm falls back to, and the same teardown already runs on a real
  // context loss.
  useEffect(()=>{
    if(webglUnsafe(session.backend))dropWebglRef.current('webgl_dropped_on_promotion')
  },[session.backend])

  // Publish this rail's box so the app's bottom-anchored messages clear it. Registration
  // is unconditional and outlives every remount reason, because the rail is always in the
  // pane - what changes is its height, and `railClearance` observes that itself.
  useEffect(()=>{
    const rail=railRef.current
    if(!rail)return
    return registerRailClearance(rail)
  },[])

  // Every Action rail button, including the fixed mobile Send end-cap, preserves an
  // already-open keyboard through its press. RailScroller owns the same guard for its
  // scrolling rows; handling the full toolbar here closes the sibling end-cap gap.
  useEffect(()=>{
    const surface=host.current?.closest<HTMLElement>('.terminal-surface')
    if(!surface)return
    const preserveRailKeyboard=(event:MouseEvent)=>{
      if(event.target instanceof Element&&event.target.closest('.terminal-action-rail'))holdSoftKeyboard(event)
    }
    surface.addEventListener('mousedown',preserveRailKeyboard)
    return()=>surface.removeEventListener('mousedown',preserveRailKeyboard)
  },[session.id])

  // ...and the repair for the presses that guard cannot reach. It is bound to `mousedown`,
  // which a phone delivers only once a gesture has *resolved*, so it covers a tap and can
  // never cover a hold: Android answers a stationary touch over non-editable content itself
  // by moving focus, and by the time the compat `mousedown` arrives the keyboard is already
  // down. A hold anywhere on the rail therefore closed the keyboard and left it closed -
  // which is what "long-pressing a button collapses the keyboard" is. The pan bookkeeping in
  // `OverflowRail` repairs only its own gesture, only on a row wide enough to overflow, and
  // not at all inside the overflow popover; this arms the repair for every press in the
  // toolbar, whatever the gesture turns out to be.
  //
  // Bound to the surface and filtered to the rail, like the guard above, so it survives the
  // rail's own switches without depending on when the toolbar happens to be mounted.
  useEffect(()=>{
    const surface=host.current?.closest<HTMLElement>('.terminal-surface')
    if(!surface)return
    return preserveSoftKeyboardAcross(surface,'.terminal-action-rail')
  },[session.id])
  // The rail's context menu, and the platform menu's suppression.
  //
  // The browser's own menu is refused on every device: Android's long-press menu cancels the
  // pointer about 500 ms in, which would kill an arrange drag a moment after it lifted, and
  // a phone's rail answers a hold with arrange rather than with a menu. On desktop the
  // right-click opens the rail's menu instead - the complete row, the configuration editor,
  // and the hover-only switch. Not on the drawer control, whose right-click is arrange and
  // stops before it gets here; not inside the popover or the arrange panel, where the menu's
  // rows are already in hand; and not while arranging, when the chips are inert by design.
  useEffect(()=>{
    const surface=host.current?.closest<HTMLElement>('.terminal-surface')
    if(!surface)return
    const onContextMenu=(event:MouseEvent)=>{
      const target=event.target instanceof Element?event.target:null
      if(!target?.closest('.terminal-action-rail'))return
      event.preventDefault()
      if(currentProfile()!=='desktop'||arrangingRef.current)return
      if(target.closest('.rail-overflow-popover, .rail-arrange'))return
      const rowId=target.closest<HTMLElement>('[data-rail-row-id]')?.dataset.railRowId??null
      setDropup(null)
      setMenu({x:event.clientX,y:event.clientY,rowId})
    }
    surface.addEventListener('contextmenu',onContextMenu)
    return()=>surface.removeEventListener('contextmenu',onContextMenu)
  },[session.id])

  // Its own effect on purpose: the one above owns the terminal's whole lifetime, so
  // listing the scale in its deps would dispose the terminal, drop the socket and
  // replay the entire buffer to change a number xterm takes directly.
  useEffect(() => { applyBaseFontRef.current() }, [uiScale])
  useEffect(() => { applyFontFamilyRef.current() }, [fontStack])

  const copy = async () => {
    const term = termRef.current
    if (!term?.hasSelection()) {
      const problem = t("TerminalPane.d6a6f3c077")
      reportError(problem)
      setMenu(null)
      throw new Error(problem)
    }
    const text = term.getSelection()
    // Reported here for the provenance label; the global capture hook would
    // otherwise record the same text as a generic 'app' copy (and is deduped).
    captureCopy(text, 'terminal')
    if (await copyPreparedText(text)) {
      term.clearSelection()
      setPreparedClipboard('')
      setManualClipboard(false)
    } else {
      prepareClipboardFallback(text)
      setMenu(null)
      throw new Error(t("TerminalPane.4d1be04cce"))
    }
    setMenu(null)
  }
  const paste = async (textOnly=false) => {
    const term = termRef.current
    if(!term)throw new Error(t("TerminalPane.c863ec631b"))
    try {
      const pasted=textOnly
        ?(pasteIntoTerminal(term,inputBackendRef.current,await navigator.clipboard.readText(),'rail'),'text' as const)
        :await pasteBrowserClipboard(term, session, inputBackendRef.current, files=>attachFilesRef.current(files))
      focusAfterTerminalActionRef.current()
      if(pasted==='text')showClipboardStatus(t("TerminalPane.a86670dbd1"))
    } catch {
      setManualPaste(true)
      requestAnimationFrame(()=>manualPasteRef.current?.focus())
      throw new Error(t("TerminalPane.1f05483111"))
    }
    setMenu(null)
  }
  const copyLastReply = async () => {
    if(session.backend==='shell')return
    showClipboardStatus(t("TerminalPane.28e001a931"))
    try {
      const result=await replyCopyRef.current.load(session,()=>api<ReplySnapshot>('GET',`/api/sessions/${session.id}/last-reply`))
      if(!result)return
      captureCopy(result.text,'reply')
      const copied=await copyPreparedText(result.text)
      if(copied){
        setPreparedClipboard('');setManualClipboard(false)
        showClipboardStatus(result.previous_answer?t("TerminalPane.6710bdb18a"):t("TerminalPane.3b4a8a1e95"))
      }else prepareClipboardFallback(result.text)
      const {text:_text,previous_answer:_previous,...receipt}=result
      void api('POST',`/api/sessions/${session.id}/reply-copy`,{...receipt,outcome:copied?'copied':'manual'}).catch(()=>{})
    } catch(cause) {
      reportError(cause instanceof Error?cause.message:t("TerminalPane.dcee5d5c55"))
    }
  }

  // ---- the unsent draft ----------------------------------------------------
  //
  // Read off the cell grid, because nothing else can answer it: no harness
  // publishes its composer, and the daemon's write log deliberately keeps a count
  // rather than text (`composerText.ts` says why at length). Three outcomes, and
  // they must not be collapsed into two — `null` is "this screen is not showing a
  // readable draft", which is a different thing from an empty one.
  const readComposer = ():string|null => {
    const term=termRef.current
    if(!term||!composerIsReadable(session.backend))return null
    return readComposerDraft(session.backend,terminalCaretSnapshot(term))
  }
  const composerUnreadable = t("TerminalPane.a082b82b32")
  const copyComposerInput = async () => {
    const text=readComposer()
    if(text===null){reportError(composerIsReadable(session.backend)?composerUnreadable:t("TerminalPane.10379cf12a", { value1: harnessDisplayName(session.backend) }));return}
    if(!text){showClipboardStatus(t("TerminalPane.3334b4255e"));return}
    captureCopy(text,'composer')
    if(await copyPreparedText(text)){
      setPreparedClipboard('');setManualClipboard(false)
      showClipboardStatus(t("TerminalPane.3eb9e4c0f4", { value1: text.length.toLocaleString(uiLocale.value) }))
    }else prepareClipboardFallback(text)
  }
  // There is deliberately no Clear counterpart to the copy above. It sent the
  // harness's declared whole-composer discard sequence, and for Claude that
  // sequence is a double Esc, which interrupts a running turn — so a button
  // labelled as tidying a draft could abort work. The rail carries a plain Ctrl+U
  // key instead (`ctrlU` in `commandRail.ts`), which is honest about killing only
  // to the start of the line. `composerClearSequence` stays measured and published
  // for `composer_input.py`'s unsent-input accounting, which still needs to know
  // which write discards a draft.
  /** Answer the approval this pane is showing, once.
   *
   *  Routed through the daemon rather than by writing Enter here, because the
   *  server is the only side that can re-check what the click is answering: the
   *  same agent run, this session's own screen still classifying as an approval,
   *  and the same prompt fingerprint. A pane that wrote `\r` itself would send a
   *  bare Enter into whatever the screen had become in the meantime — the
   *  composer, a menu, or a different dialog. */
  const approveOnce = async () => {
    if(approveBusy)return
    setApproveBusy(true)
    try {
      const result=await api<{operation:string}>('POST',`/api/sessions/${session.id}/approvals/approve-once`)
      showClipboardStatus(t("TerminalPane.5e4436a55c", { operation: result.operation }))
    } catch(cause) {
      reportError(cause instanceof Error?cause.message:t("TerminalPane.563374edd7"))
    } finally {
      setApproveBusy(false)
    }
  }
  const find = () => {
    setFindOpen(true)
    setMenu(null)
  }

  const search = (previous = false) => {
    if (!findQuery) { setFindResult(''); return }
    const found = previous
      ? searchRef.current?.findPrevious(findQuery, { caseSensitive: findCase })
      : searchRef.current?.findNext(findQuery, { caseSensitive: findCase })
    setFindResult(found ? 'match' : 'missing')
  }

  const closeFind = () => {
    setFindOpen(false)
    setFindResult('')
    focusTerminalInputRef.current()
  }
  // The find bar is the pane's only dismissable state. It matters most on a phone, where
  // there is no Escape key at all and the platform back gesture is the way out of it.
  useDismissLevel(closeFind, findOpen, 'terminal-find')

  useEffect(() => {
    const onAction = (event: Event) => {
      const detail = (event as CustomEvent<{sessionId:string|null;action:string;text?:string;submit?:boolean;requestId?:string}>).detail
      if (detail.sessionId !== session.id) return
      const perform = (operation:()=>void|Promise<void>) => {
        void Promise.resolve().then(operation).then(()=>{
          if(detail.requestId)window.dispatchEvent(new CustomEvent('mux:terminal-action-result',{detail:{requestId:detail.requestId,ok:true}}))
        }).catch(cause=>{
          if(detail.requestId)window.dispatchEvent(new CustomEvent('mux:terminal-action-result',{detail:{requestId:detail.requestId,ok:false,error:cause instanceof Error?cause.message:String(cause)}}))
        })
      }
      if (detail.action === 'copy') perform(copy)
      else if (detail.action === 'paste') perform(()=>paste())
      else if (detail.action === 'pasteText') perform(()=>paste(true))
      else if (detail.action === 'selectAll') { termRef.current?.selectAll(); setMenu(null) }
      else if (detail.action === 'clear') { termRef.current?.clear(); setMenu(null) }
      else if (detail.action === 'find') find()
      else if (detail.action === 'toggleKeyboard') cycleMobileInputMode()
      else if (detail.action === 'insertText' && detail.text) perform(()=>injectText(detail.text!, detail.submit))
      // External action surfaces route key writes here rather than touching xterm:
      // the pane stays the single owner of terminal writes, so broadcast, replay,
      // and read/select mode still apply.
      else if (detail.action === 'sendKey' && detail.text) perform(()=>{
        if(!termRef.current)throw new Error(t("TerminalPane.c863ec631b"))
        sendKey(detail.text!)
      })
      else if (detail.action === 'copyReply') void copyLastReply()
      else if (detail.action === 'copyInput') void copyComposerInput()
      else if (detail.action === 'copyResume') void copyResumeCommand()
      else if (detail.action === 'branch') onBranch?.()
      else if (detail.action === 'approveOnce') void approveOnce()
      else if (detail.action === 'attach' && acceptsTerminalAttachments(session)) attachmentInputRef.current?.click()
      else if (detail.action === 'relaunch') runCommand('session.relaunch')
      // Both hosts route to App's `session.kill`, which owns the confirm window and
      // the layout/focus cleanup; the drawer is scoped to the focused session, and a
      // rail click focuses its own pane on pointerdown, so `session.kill` always
      // resolves to the session the button belongs to.
      else if (detail.action === 'endSession') runCommand('session.kill')
      // `captureSelection`/`mux:terminal-selection` (terminal selection into notes) was a
      // half-wired stub — nothing ever dispatched or listened. Deleted with roadmap Phase 4
      // rather than shipped as two incomplete halves of one idea.
    }
    window.addEventListener('mux:terminal-action', onAction)
    return () => window.removeEventListener('mux:terminal-action', onAction)
  }, [session.id, session.backend])


  // Rail key buttons inject raw bytes on the normal onData path (broadcast + replay aware).
  // Their focus restoration preserves a visible keyboard and leaves a dismissed one down;
  // read/select and Draft modes do not refocus at all.
  // xterm already means to put the viewport back on the tail here (`scrollOnUserInput`), but
  // its own attempt is the single clamped call `scrollTerminalToTail` exists to finish.
  const sendKey=(sequence:string)=>{
    termRef.current?.input(sequence,true)
    scrollTerminalToTail(termRef.current)
    // The rail's own `^End` reaches the same place the chip does, so it takes the chip down
    // with it. Only this one sequence needs saying here: `sequence` reaches the CLI through
    // `input()` and therefore through `onData`, where a submission already drops the estimate
    // (`inputResetsAppTail`), and a view key is not typing and never goes that way.
    if(sequence===APP_TAIL_KEY)clearAppTail('rail_tail_key')
    if(!keyboardOffRef.current&&!mobileDraftOpenRef.current)focusAfterTerminalActionRef.current()
  }
  // Sticky Ctrl/Alt/Shift for the rail's key chips (`railModifiers.ts`).
  //
  // The modified bytes are resolved where a chip is *rendered*, not where it is sent, and
  // that is load-bearing rather than incidental: both repeating paths capture what they
  // are repeating when the press opens - `railKeyRepeat` stores the sequence, `RailPad`
  // closes over the slot's handler - so consuming an armed modifier on the first send
  // cannot pull it out from under the rest of the hold. Sending would re-read the state
  // and drop the modifier from the second repetition onwards.
  const [railModifiers,setRailModifiers]=useState<RailModifierState>(EMPTY_RAIL_MODIFIERS)
  const activeModifiers=activeRailModifiers(railModifiers)
  const modifierPrefix=railModifierPrefix(activeModifiers)
  // Arming a modifier and then switching session would leave it applying to a pane the
  // operator never armed it on.
  useEffect(()=>{setRailModifiers(EMPTY_RAIL_MODIFIERS)},[session.id])
  // Only a key sequence consumes an arm. A skill, a prompt or a picker has no notion of
  // Ctrl, so swallowing the modifier there would make it vanish for no visible reason.
  const sendRailKey=(sequence:string)=>{
    sendKey(sequence)
    setRailModifiers(current=>consumeRailModifiers(current))
  }
  const modifiedSequence=(item:RailItem)=>applyRailModifiers(item.bytes||'',activeModifiers)
  const railKeyRepeat=useRailKeyRepeat(sendRailKey,session.id)
  const railPadControl=useRailPad(session.id)
  // Jump-to-latest, for both viewports rather than only xterm's (see `appOwnsTail`). Scrolling
  // the terminal alone is what left this dead on a phone in a Claude session while the rail's
  // `^End` — which happens to send the same key on its way past — kept working.
  //
  // Moves the viewport and nothing else: it raises no keyboard (it never focuses) and lowers
  // none either (the chip's `holdSoftKeyboard` keeps the press from taking focus off the live
  // input). The chip is a sibling of the terminal host rather than a child, so the host's own
  // `mobileMouseClaim` guard never covered it — which is why reaching the newest line used to
  // close the keyboard and resize the pane out from under the line it had just jumped to.
  const jumpToLatest=()=>{
    const term=termRef.current
    // A pane that has been forwarding drags counts as much as a live mouse mode: whatever the
    // application has since done with the mouse, it is the thing that scrolled.
    const appReceivesScroll=appOffTailRef.current||term?.modes.mouseTrackingMode!=='none'
    if(term&&appOwnsTail(session.backend,appReceivesScroll))sendViewKeyRef.current(APP_TAIL_KEY)
    scrollTerminalToTail(term)
    clearAppTail('jump_to_latest')
  }
  const setMobileInputMode=(mode:MobileTerminalInputMode)=>{
    const draftOpen=mode==='draft'
    const keyboardOff=mode==='read'
    mobileDraftOpenRef.current=draftOpen
    setMobileDraftOpen(draftOpen)
    keyboardOffRef.current=keyboardOff
    setKeyboardOff(keyboardOff)
    if(mode==='read'||mode==='draft'){
      mobileTypingIntentRef.current=false
      if(mobileLiveInputRef.current)mobileLiveInputRef.current.inputMode='none'
    }
    if(mode==='read')mobileLiveInputRef.current?.blur()
    if(mode==='draft')setMobileDraftError('')
    if(mode==='live')requestAnimationFrame(()=>focusTerminalInputRef.current())
  }
  const cycleMobileInputMode=()=>{
    const current=mobileTerminalInputMode(keyboardOffRef.current,mobileDraftOpenRef.current)
    setMobileInputMode(nextMobileTerminalInputMode(current,acceptsTerminalAttachments(session)))
  }
  const setMobileDraftText=(text:string)=>{
    const kept=mobileTerminalDraftStore.set(session.id,text)
    mobileDraftTextRef.current=kept
    setMobileDraftTextState(kept)
    setMobileDraftError('')
  }

  // Clean provider resume command (`claude --resume …` / `codex resume …`) for pasting
  // into a standalone terminal. Null until one exists: shell sessions never have one, and
  // codex only after its rollout file reveals the native session id (see resumeCommand).
  const resumeCmd = resumeCommand(session)
  // Task/Project-Action shells get a leaner rail: a Relaunch button in place of the
  // agent-only Copy reply / Copy resume actions, which have no meaning for them.
  const isTask = !!session.relaunchable
  const copyResumeCommand = async () => {
    if (!resumeCmd) return
    captureCopy(resumeCmd,'resume')
    if (await copyPreparedText(resumeCmd)) {
      setPreparedClipboard('');setManualClipboard(false)
    } else prepareClipboardFallback(resumeCmd)
  }

  const retryPreparedCopy=async()=>{
    if(!preparedClipboard)return
    if(await copyPreparedText(preparedClipboard,manualClipboardRef.current)){
      setPreparedClipboard('');setManualClipboard(false);return
    }
    setManualClipboard(true)
    requestAnimationFrame(()=>{manualClipboardRef.current?.focus();manualClipboardRef.current?.select()})
  }

  // Inject literal text (skills, slash commands, custom macros) then optionally
  // submit with Enter, mirroring the raw onData path used by sendKey.
  //
  // This is the single chokepoint every insert path funnels through - prompt
  // templates, skills, clipboard entries, voice append, the mobile draft, the
  // branch seed - so the dialog refusal lives here and covers all of them at once.
  const injectText=async(text:string,submit?:boolean):Promise<void>=>{
    if(!text)return
    const refusal=insertionRefusal(session)
    if(refusal)throw new Error(refusal)
    const target=termRef.current
    if(!target)throw new Error(t("TerminalPane.acdb7870e1"))
    await settleTerminalInsertion(
      text,
      !!submit,
      value=>pasteIntoTerminal(target,inputBackendRef.current,value,'insert'),
      ()=>{
        if(termRef.current!==target)throw new Error(t("TerminalPane.3daede5726"))
        sendKey('\r')
      },
      undefined,
      // Sized to this CLI and to this body, not to a constant: a multi-kilobyte
      // skill or template is exactly the insert whose Enter gets swallowed.
      terminalSubmitSettleMs(text,pasteSubmitSettle(session.backend)),
    )
    if(!submit&&!keyboardOffRef.current&&!mobileDraftOpenRef.current)focusAfterTerminalActionRef.current()
  }

  const insertMobileDraft=async()=>{
    const text=mobileDraftTextRef.current
    const targetSessionId=session.id
    if(!text||mobileDraftInsertingRef.current)return
    const insertGeneration=++mobileDraftInsertGenerationRef.current
    mobileDraftInsertingRef.current=true
    setMobileDraftInserting(true)
    setMobileDraftError('')
    try{
      // Draft insertion is verbatim bracketed paste only. Never append Enter here:
      // multiline text and its surrounding whitespace must remain in the agent composer.
      await insertMobileTerminalDraft(text,injectText)
      mobileTerminalDraftStore.set(targetSessionId,'')
      if(activeSessionIdRef.current===targetSessionId){
        mobileDraftTextRef.current=''
        setMobileDraftTextState('')
        setMobileInputMode('live')
      }
    }catch(cause){
      const message=cause instanceof Error?cause.message:String(cause)
      if(activeSessionIdRef.current===targetSessionId)setMobileDraftError(message)
      reportError(message)
    }finally{
      if(activeSessionIdRef.current===targetSessionId&&mobileDraftInsertGenerationRef.current===insertGeneration){
        mobileDraftInsertingRef.current=false
        setMobileDraftInserting(false)
      }
    }
  }

  // Tap/click feedback for every rail button (voice chips included). Touch
  // browsers keep :hover on the last tapped element, so the CSS hover rule is
  // gated to real pointers and activation instead plays a one-shot pulse that
  // always returns the button to rest. The class is stripped before it is
  // re-added so consecutive taps restart the animation.
  // Driven by click, not pointerdown: the rail scrolls horizontally, so a finger
  // landing on a button is just as likely to be the start of a drag, and pulsing
  // on contact made every swipe look like it had selected whatever it started on.
  // click only fires for a real activation — a scroll drag never produces one.
  const pulseRail=(rail:HTMLElement,target:EventTarget|null)=>{
    const button=target instanceof Element?target.closest('button'):null
    if(!button||button.disabled||!rail.contains(button)||button.classList.contains('overflow-rail-edge'))return
    button.classList.remove('rail-pulse')
    void button.offsetWidth
    button.classList.add('rail-pulse')
    const clear=()=>{button.classList.remove('rail-pulse');button.removeEventListener('animationend',clear)}
    button.addEventListener('animationend',clear)
  }

  const runPromptItem=async(item:RailItem)=>{
    const result=await activatePromptRailItem(item,{sessionId:session.id,projectId:session.project_id})
    if(result.status==='error')reportError(result.message)
  }

  // The rail region after the leading voice chips is data-driven so it can be
  // reordered/extended from settings; built-in ids keep their exact dynamic
  // markup (disabled states, tooltips), generic types render uniformly.
  //
  // Strip surface only, and one scroller per configured row: the rows come from
  // *this device's* layout, so a phone's rail is arranged independently of the
  // desktop's rather than sharing one order. The permanent row drawer exposes the
  // complete list when the visible strip is horizontally constrained.
  const mobilePinnedSend=isMobileTerminalInput()&&mobileEnterNeedsPinnedSend(session.backend)
  const mobileInputModeState=mobileTerminalInputMode(keyboardOff,mobileDraftOpen)
  const mobileInputModeIcon=mobileInputModeState==='live'?'⌨':mobileInputModeState==='read'?'↕':'✎'
  const nextInputMode=nextMobileTerminalInputMode(mobileInputModeState,acceptsTerminalAttachments(session))
  const mobileInputModeTitle=mobileInputModeState==='live'
    ?t("TerminalPane.af0fce1440")
    :mobileInputModeState==='read'
      ?acceptsTerminalAttachments(session)?t("TerminalPane.f0d1161206"):t("TerminalPane.0a5f744134")
      :t("TerminalPane.37226b5691")
  const railConfig=loadRailConfig(session.project_id)
  // Kept beside the rows because a pad's slots name catalog ids rather than carrying
  // their own behaviour, so resolving one means a lookup the rows themselves do not do.
  const railItems=new Map(railConfig.items.map(entry=>[entry.id,entry]))
  // The per-device-class master switch. Resolved at render (not memoized) for the
  // same reason `loadRailConfig` above is: this pane re-renders on every config
  // arrival, and device-mode changes refresh the current profile without remounting.
  const railOn=railEnabled?.[currentProfile()]??true
  const railDevice:RailDevice=currentProfile()
  // ---- The hover-only rail (`railHover.ts`) ----------------------------------------------
  //
  // Resolved at render for the same reason `railOn` is. The decision itself runs in the
  // effect below, off the DOM and refs, at every moment one of its inputs can change: the
  // pointer moving over or leaving the surface, a rail panel mounting or unmounting (the
  // popover inside the rail, the pad dial portalled to the body), and the three pieces of
  // pane state that count as engagement.
  const railHoverOn=railHoverApplies({railOn,hoverSetting:railHover,profile:railDevice,hoverCapable:canHover()})
  const railEngagedRef=useRef(false)
  railEngagedRef.current=arrange.arranging||dropup!==null||menu!==null
  const reconsiderRailHoverRef=useRef<()=>void>(()=>{})
  useEffect(()=>{
    const surface=host.current?.closest<HTMLElement>('.terminal-surface')
    const rail=railRef.current
    if(!railHoverOn||!surface||!rail){
      reconsiderRailHoverRef.current=()=>{}
      setRailShown(false)
      return
    }
    let pointer:{x:number;y:number}|null=null
    let pointerOnRail=false
    let pointerOnTerminalControl=false
    let dragging=false
    const reconsider=()=>{
      const box=surface.getBoundingClientRect()
      const engaged=railEngagedRef.current
        ||!!rail.querySelector(RAIL_HOVER_STANDING_IN_RAIL_SELECTOR)
        ||!!document.querySelector(RAIL_HOVER_STANDING_IN_BODY_SELECTOR)
      setRailShown(railHoverShown({
        pointer,
        surface:{top:box.top,bottom:box.bottom,left:box.left,right:box.right},
        railHeight:rail.offsetHeight,
        pointerOnRail,
        pointerOnTerminalControl,
        dragging,
        engaged,
      }))
    }
    reconsiderRailHoverRef.current=reconsider
    const move=(event:PointerEvent)=>{
      pointer={x:event.clientX,y:event.clientY}
      const target=event.target instanceof Element?event.target:null
      pointerOnRail=!!target?.closest(RAIL_HOVER_OVERLAY_SELECTOR)
      pointerOnTerminalControl=!pointerOnRail&&!!target?.closest(RAIL_HOVER_TERMINAL_CONTROL_SELECTOR)
      dragging=event.buttons!==0&&!pointerOnRail
      reconsider()
    }
    const leave=()=>{pointer=null;pointerOnRail=false;pointerOnTerminalControl=false;dragging=false;reconsider()}
    // A panel closing while the pointer is elsewhere - Escape on the popover, a tap that
    // dismissed a dial - is a change nothing above sees, so the rail's subtree and the
    // body's portal slot are watched for it.
    const inRail=new MutationObserver(reconsider)
    inRail.observe(rail,{childList:true,subtree:true})
    const inBody=new MutationObserver(reconsider)
    inBody.observe(document.body,{childList:true})
    // The show and hide are a transform, which moves the rail's box without resizing it, so
    // the clearance every bottom-anchored message keeps from the rail is re-measured here.
    const settled=()=>remeasureRailClearance()
    surface.addEventListener('pointermove',move)
    surface.addEventListener('pointerleave',leave)
    rail.addEventListener('transitionend',settled)
    reconsider()
    return()=>{
      reconsiderRailHoverRef.current=()=>{}
      inRail.disconnect()
      inBody.disconnect()
      surface.removeEventListener('pointermove',move)
      surface.removeEventListener('pointerleave',leave)
      rail.removeEventListener('transitionend',settled)
    }
  },[railHoverOn,session.id])
  // The three engagement signals held in pane state. Their *ending* is what matters: a
  // drop-up closed with the pointer far from the rail has to let the rail go.
  useEffect(()=>{reconsiderRailHoverRef.current()},[arrange.arranging,dropup,menu])
  useEffect(()=>{if(railHoverOn)remeasureRailClearance()},[railHoverOn,railShown])
  // Empty rows are kept while arranging and dropped every other time. A row this session
  // filters out entirely, or one a drag has just emptied, is somewhere a chip has to be
  // droppable - a row that vanishes with its last chip is a row nothing can be put back
  // into - while a shell session reading the rail normally must not grow a blank strip.
  const railRows=utilityPane||!railOn?[]:resolveRailRows(railConfig,'strip',{device:railDevice,backend:session.backend as RailBackend},arrange.arranging)
  // Only a rail that actually carries an auto-labelled prompt button reads the
  // library; every other rail costs nothing (`promptTitles.ts`).
  const promptTitles=usePromptTitles(session.project_id,railRows.some(row=>row.entries.some(entry=>entry.item.type==='prompt'&&entry.item.autoLabel)))
  // Mobile agent Enter is reserved for composing a newline. The ordinary Enter
  // item therefore moves to the fixed end-cap instead of remaining as a second,
  // scrollable submit target. The fixed action is intentionally not configurable:
  // removing it would strand a phone whose soft-keyboard Enter cannot submit.
  const scrollingRailRows=mobilePinnedSend
    ?railRows.map(row=>({...row,entries:row.entries.filter(entry=>entry.item.id!=='enter')})).filter(row=>arrange.arranging||row.entries.length)
    :railRows
  // One drop-up at a time, and a second tap on its own trigger closes it — the
  // trigger is the affordance, so it has to be able to undo itself.
  const toggleDropup=(kind:RailDropupState['kind'],anchor:HTMLElement)=>
    setDropup(current=>current?.kind===kind?null:{kind,anchor})
  const actionPresentation=(item:RailItem,fallback=item.label)=>{
    const hasIcon=railItemHasIcon(item.id)
    const mode=railItemDisplayMode(item,hasIcon)
    const label=railItemDisplayLabel(item,fallback)
    return {
      className:mode==='icon'?'rail-icon':mode==='icon-label'?'rail-icon rail-icon-label':undefined,
      content:mode==='label'?label:mode==='icon'?<RailItemIcon id={item.id}/>:<><RailItemIcon id={item.id}/><span class="rail-icon-label-text">{label}</span></>,
    }
  }
  // What a rail item *does*, separated from how it is drawn.
  //
  // One resolver rather than a switch that builds buttons, because a pad slot has to run
  // an action without rendering its chip, and gating answered in two places is gating that
  // drifts. `renderRailItem` builds the chip out of this; `RailPad` calls `run` from a
  // direction and reads `disabled` for a dead one. `null` is an item this session does not
  // have at all, which is a hidden chip and a dead direction.
  //
  // `run` takes the element it was activated from, because the three pickers anchor a
  // drop-up to it - from a pad that is the pad's own chip, which is where the drop-up
  // should hang from anyway.
  type RailItemView={
    run:(anchor:HTMLElement|null)=>void
    className?:string
    content?:ComponentChildren
    title?:string
    ariaLabel?:string
    disabled?:boolean
    expanded?:boolean
    /** Short face for a pad petal, where the chip's icon and full wording do not fit. */
    padLabel?:string
  }
  // The three drop-up triggers, which are the only chips that open a list instead of
  // doing the thing they are named after. `rail-picker` is what draws the corner mark
  // that says so - deliberately a stack of rules rather than an arrow, because an arrow
  // on a rail chip already means a pad's direction.
  const railPickerView=(view:Omit<RailItemView,'run'>,kind:RailDropupState['kind']):RailItemView=>({
    ...view,
    className:`rail-picker ${dropup?.kind===kind?'rail-dropup-open-trigger ':''}${view.className||''}`.trim(),
    expanded:dropup?.kind===kind,
    run:anchor=>{if(anchor)toggleDropup(kind,anchor)},
  })
  const railItemView=(item:RailItem):RailItemView|null=>{
    switch(item.id){
      case 'attach':{
        if(!acceptsTerminalAttachments(session))return null
        const view=actionPresentation(item)
        return {...view,run:()=>attachmentInputRef.current?.click(),disabled:attachmentBusy||!canInsertTerminalAttachment(session.state,attachmentReady),ariaLabel:attachmentBusy?t("TerminalPane.ba34171692"):t("TerminalPane.e697cc1e45"),title:attachmentBusy?t("TerminalPane.b4179f2536"):!attachmentReady?t("TerminalPane.3746a12aeb"):item.title||t("TerminalPane.6f80c351f6")}
      }
      case 'relaunch':{
        if(!isTask)return null
        const view=actionPresentation(item)
        return {...view,className:`term-relaunch ${view.className||''}`.trim(),run:()=>runCommand('session.relaunch'),get title() { return t("TerminalPane.a846fbfcb9") }}
      }
      case 'copyReply':{
        if(isTask)return null
        const view=actionPresentation(item)
        return {...view,run:()=>void copyLastReply(),disabled:!isAgentBackend(session.backend),ariaLabel:session.state==='working'?t("TerminalPane.ccb71e32d4"):t("TerminalPane.95c90044b2"),title:!isAgentBackend(session.backend)?t("TerminalPane.d0f65b87ef"):session.state==='working'?t("TerminalPane.ccb71e32d4"):t("TerminalPane.cc7436c9c0"),padLabel:'Reply'}
      }
      case 'copyResume':{
        if(isTask)return null
        const view=actionPresentation(item)
        return {...view,run:()=>void copyResumeCommand(),disabled:!resumeCmd,title:resumeCmd?t("TerminalPane.77cb0c4317", { value1: resumeCmd, value2: resolvesTranscriptByCwd(session.backend)?t("TerminalPane.ef267c9e0a", { value1: session.run_cwd||session.cwd }):'' }):isAgentBackend(session.backend)&&!assignsConversationId(session.backend)?t("TerminalPane.afde0546d7", { value1: harnessDisplayName(session.backend) }):t("TerminalPane.9790b2588a"),padLabel:'Resume'}
      }
      case 'branch':{
        if(!onBranch)return null
        // Reads the daemon's declared strategy rather than restating which harnesses
        // have one. The server refuses anything else with `branch_unsupported`; this
        // gate just says so before the click. A harness whose conversation id mux
        // minted is branchable immediately; the rest wait for a discovered id.
        const branchable=supportsBranch(session.backend)
        const ready=branchable&&(assignsConversationId(session.backend)||(!!session.native_session_id&&session.native_session_id!==session.id))
        const view=actionPresentation(item)
        return {...view,run:()=>onBranch(),disabled:!ready,ariaLabel:t("TerminalPane.cac3667f95"),title:ready?t("TerminalPane.555808ef82"):branchable?t("TerminalPane.70339d0c37", { value1: harnessDisplayName(session.backend) }):t("TerminalPane.3d61619779", { value1: harnessDisplayName(session.backend) })}
      }
      case 'approveOnce':{
        // Enabled only while this session is actually showing an approval. The
        // server re-checks the same thing plus the prompt fingerprint, so this
        // gate is a readability affordance rather than the guard: a button that
        // is always clickable and usually 409s teaches nothing.
        const showing=session.state==='awaiting'&&session.awaiting_reason==='approval'
        const view=actionPresentation(item)
        return {...view,className:`rail-approve ${view.className||''}`.trim(),content:approveBusy?'…':view.content,run:()=>void approveOnce(),disabled:!showing||approveBusy,ariaLabel:t("TerminalPane.eafaf7e51f"),title:showing?t("TerminalPane.8819818f28"):t("TerminalPane.97e884717c")}
      }
      case 'paste':{
        const view=actionPresentation(item)
        return {...view,run:()=>void paste(),ariaLabel:t("TerminalPane.e19e0f35b4"),get title() { return t("TerminalPane.a930526eb7") }}
      }
      // The two pickers open a drop-up of the most recent/relevant few rather than
      // the drawer section outright. The section is still one tap away, from the
      // sticky row inside the drop-up, so nothing became less reachable.
      case 'clipboardHistory':{
        const view=actionPresentation(item)
        return {...railPickerView(view,'clipboard'),get title() { return t("TerminalPane.559f361e11") },padLabel:'Clip'}
      }
      // `agentOnly` already keeps this off shells, where the endpoint 409s.
      case 'skills':{
        const view=actionPresentation(item)
        return {...railPickerView(view,'skills'),title:item.title||t("TerminalPane.c44f8e85f2")}
      }
      // Every template, not only those with dedicated configured buttons.
      case 'prompts':{
        const view=actionPresentation(item)
        return {...railPickerView(view,'prompts'),title:item.title||t("TerminalPane.733b701f51")}
      }
      case 'copyInput':{
        // Disabled rather than absent on an unmeasured harness: a button that is
        // simply missing reads as "not built", while one that says why reads as
        // "not here yet", which is the true answer.
        const readable=composerIsReadable(session.backend)
        const view=actionPresentation(item)
        return {...view,run:()=>void copyComposerInput(),disabled:!readable,ariaLabel:t("TerminalPane.7be75f59c1"),title:readable?item.title||t("TerminalPane.902e4f8250"):t("TerminalPane.61c36b5769", { value1: harnessDisplayName(session.backend) }),padLabel:'Input'}
      }
      case 'actionsDrawer':{
        const view=actionPresentation(item)
        return {...view,run:()=>runCommand('drawer.peekActions'),title:item.title}
      }
      case 'endSession':{
        // Ended sessions keep the button: the same command removes their row from the
        // sidebar, which is the only remaining thing left to do with them.
        const ended=session.state==='exited'||session.state==='crashed'
        const verb=ended?'Remove':t("TerminalPane.f00b921ff3")
        const view=actionPresentation(item,ended?'Remove':item.label)
        return {...view,className:`rail-danger ${killArmed?'confirming ':''}${view.className||''}`.trim(),content:killArmed?'Confirm ✓':view.content,run:()=>runCommand('session.kill'),ariaLabel:killArmed?t("TerminalPane.6c62776391", { value1: verb.toLowerCase() }):verb,title:killArmed?t("TerminalPane.1f8c950362"):ended?t("TerminalPane.dabb53d0f6"):t("TerminalPane.b2a891d12c")}
      }
      case 'kbdToggle':return {
        className:`term-key kbd-toggle mode-${mobileInputModeState} ${mobileDraftText?'has-draft':''}`,
        content:railItemDisplayLabel(item,mobileInputModeIcon),
        run:()=>cycleMobileInputMode(),
        ariaLabel:t("TerminalPane.325489d7e7", { value1: mobileInputModeState, value2: nextInputMode }),
        title:mobileInputModeTitle,
      }
    }
    const modifier=railModifierForItem(item.id)
    if(modifier){
      // Three states in one control, and the phase is on the class rather than in the
      // label so the chip's width never changes as it is armed and locked.
      const phase=railModifierPhase(railModifiers,modifier)
      const view=actionPresentation(item)
      return {...view,className:`${item.className||'term-key'} rail-modifier-${phase}`,run:()=>setRailModifiers(current=>toggleRailModifier(current,modifier)),ariaLabel:`${item.label}: ${phase===t("TerminalPane.b4dc66dde8")?t("TerminalPane.b4dc66dde8"):phase==='armed'?t("TerminalPane.955c4c9276"):t("TerminalPane.14493f5f54")}`,title:phase===t("TerminalPane.14493f5f54")?t("TerminalPane.8ae2b9d04c", { value1: item.label }):phase==='armed'?t("TerminalPane.084aa296ea", { value1: item.label }):item.title}
    }
    if(item.type==='key'){
      const label=railItemDisplayLabel(item)
      const sequence=modifiedSequence(item)
      return {className:item.className||'term-key',content:label,run:()=>sendRailKey(sequence),get title() { return t("TerminalPane.9989fa2d2c", { value1: modifierPrefix?`${modifierPrefix}+`:'', value2: item.title||label }) },padLabel:label}
    }
    if(item.type==='action'||item.type==='pad')return null
    // Prompt templates resolve over the network at click time (see promptRail.ts), so
    // they cannot go through the synchronous payload path below.
    // `rail-text` on the four configured types and on none of the built-ins: their labels are
    // whatever the user named the thing, so they size to their own text, while the built-in
    // wording is fixed and its even widths are the row's rhythm (see style.css).
    if(item.type==='prompt'){
      const label=railItemDisplayLabel(item,railItemLabel(item,promptTitles))
      return {className:`rail-text ${item.className||''}`.trim(),content:label,padLabel:label,run:()=>void runPromptItem(item),title:item.title||t("TerminalPane.e463e4fb59")}
    }
    const payload=railPayload(item,session.backend as RailBackend)
    return {
      className:`rail-text ${item.className||''}`.trim(),
      content:railItemDisplayLabel(item),
      padLabel:railItemDisplayLabel(item),
      run:()=>{void injectText(payload,item.submit).catch(cause=>reportError(cause instanceof Error?cause.message:String(cause)))},
      title:item.title||payload,
    }
  }
  // The bound directions of a pad, resolved against this session. A slot naming an item
  // the session does not have, or that its backend filters out, stays in place as a
  // *disabled* direction rather than being dropped: directions are positional, so a pad
  // that rearranged itself per backend would be worse than one with a dead corner.
  const railPadSlots=(item:RailItem):RailPadSlotView[]=>{
    const pad=item.pad
    if(!pad)return []
    const views:RailPadSlotView[]=[]
    for(const key of padSlotKeys(pad)){
      const slot=pad.slots[key]
      if(!slot)continue
      const target=railItems.get(slot.item)
      const view=target&&railItemVisible(target,session.backend as RailBackend)?railItemView(target):null
      const label=railPadSlotLabel(view?.padLabel,target,slot.item)
      views.push({
        key,
        itemId:slot.item,
        label,
        // The sentence belongs here and only here: a tooltip has room for one and a wedge
        // does not.
        title:view?.title||label,
        mode:railPadSlotMode(slot,target,padRingCount(pad)),
        disabled:!view||!!view.disabled,
        run:anchor=>view?.run(anchor),
      })
    }
    return views
  }
  // `slot` and `reorderId` are on every chip shape, always, not only while arranging. They
  // are what lets a drag translate a hit test back into a *stored* index: this rail draws a
  // filtered projection of its row (backend gating, the mutually exclusive built-ins below,
  // the mobile Enter end-cap), so rendered order is not stored order and an index measured
  // against pixels would save the wrong move without ever looking wrong (`railArrange.ts`).
  const renderRailItem=({item,key,index}:RailEntry)=>{
    if(item.type==='pad'){
      const slots=railPadSlots(item)
      // A pad every one of whose slots this session filtered out is not a control, it is
      // a chip that does nothing - the same reason the mutually exclusive built-ins render
      // as nothing rather than as dead buttons.
      if(!slots.some(slot=>!slot.disabled))return null
      const view=actionPresentation(item)
      return <RailPad key={key} slot={index} reorderId={key} controller={railPadControl} item={item} slots={slots} className={`${item.className||'term-key'} ${view.className||''}`.trim()} content={view.content} modifierPrefix={modifierPrefix||undefined}/>
    }
    if(item.type==='key'&&isRepeatableRailKey(item.id)){
      const label=railItemDisplayLabel(item)
      return <RailRepeatKey key={key} slot={index} reorderId={key} railItem={item.id} repeat={railKeyRepeat} sequence={modifiedSequence(item)} label={label} title={t("TerminalPane.9989fa2d2c", { value1: modifierPrefix?`${modifierPrefix}+`:'', value2: item.title||label })} className={item.className||'term-key'}/>
    }
    const view=railItemView(item)
    if(!view)return null
    // `data-rail-item` is the catalog id in the DOM, on all three chip shapes. Without it
    // the only handles on a particular key are its label and its tooltip, both of which are
    // copy - so anything selecting on them (a walkthrough that names Branch, a test that
    // presses Paste) breaks on a rewording rather than on a change of behaviour.
    return <button
      key={key}
      data-rail-item={item.id}
      data-rail-slot={index}
      data-reorder-id={key}
      class={view.className}
      disabled={view.disabled}
      aria-label={view.ariaLabel}
      aria-expanded={view.expanded}
      title={view.title}
      onClick={event=>view.run(event.currentTarget as HTMLElement)}
    >{view.content}</button>
  }
  // Rows are rendered first and *then* filtered on what actually produced a button.
  // Backend filtering alone is not enough: the mutually exclusive built-ins
  // (Relaunch versus Copy reply / Copy resume, Attach on a backend that takes no
  // files) decide at render time and return null, so a row holding only those
  // would otherwise stand as a full-height empty strip. Arranging keeps them for the same
  // reason it keeps backend-emptied ones: a row you cannot see is a row you cannot drop into.
  const builtRailRows=scrollingRailRows
    .map(row=>({id:row.id,label:row.label,nodes:row.entries.map(renderRailItem).filter((node):node is VNode=>!!node)}))
    .filter(row=>arrange.arranging||row.nodes.length)
  // The status readout and the settings gear ride the last surviving row, so they
  // stay put as rows are added and a rail configured down to nothing still has a
  // way back into settings.
  const renderedRailRows=builtRailRows.length?builtRailRows:[{id:'rail-empty',label:undefined,nodes:[]}]

  // ---- Arranging the rail in place -----------------------------------------------------
  //
  // Handed to the controller declared above, which cannot see this far down its host's own
  // render. Every write goes through `applyScopedRail`, the same routing the Settings editor
  // uses, and that is the reason no scope control is offered while dragging: a shared row
  // lands in the global scope (visible in every Project, which is what a rail edit means), a
  // detached Project's whole layout stays with it, and a delta Project's own rows and actions
  // stay project state. A hand already holding a chip cannot reach a scope picker, so the
  // panel *states* the answer instead of asking for one.
  arrangeConfigRef.current=railConfig
  arrangeSaveRef.current=(next:RailConfig)=>{
    const resolved=loadResolvedRail(session.project_id)
    void saveRailBlob(applyScopedRail(currentRailBlob(),session.project_id||undefined,resolved,next))
  }
  const arrangeScope=loadResolvedRail(session.project_id).kind
  // Only what is not already on this device's rail. Placing the same Action twice is legal
  // and stays an editor operation: a tray that repeated everything already visible would be
  // mostly noise, and the useful question here is "what is missing".
  const arrangePlaced=new Set(railConfig.layouts[railDevice]?.strip.flatMap(row=>row.items)||[])
  const arrangeCatalog:RailArrangeCatalogEntry[]=!arrange.arranging?[]:railConfig.items.flatMap(item=>{
    if(arrangePlaced.has(item.id)||!railItemVisible(item,session.backend as RailBackend))return []
    const chip=renderRailItem({key:`arrange-catalog:${item.id}`,item,rowId:'',index:-1})
    // A chip this session resolves to nothing is an Action it does not have; offering it
    // would place a button that never draws.
    return chip?[{id:item.id,label:railItemDisplayLabel(item),chip}]:[]
  })
  const arrangeRows:RailArrangeRow[]=renderedRailRows.map(row=>({id:row.id,label:row.label,chips:row.nodes}))

  const ownerNotice=inputOwnerNotice(inputOwnership)
  // Ordered above every other notice in the slot, because it is the only one
  // that explains input going *nowhere*. A letterbox or a width cap is a pane
  // rendered at a size nobody chose; this is a pane whose keystrokes are being
  // read by two processes, which is indistinguishable from the app failing.
  const contentionNotice=consoleContentionNotice(session)
  // No style at all when the cap is off, rather than one carrying `maxWidth:'none'`:
  // an uncapped Claude pane then has exactly the host every other backend has, so
  // "the envelope is disabled" and "this build never had an envelope" are the same
  // code path and cannot diverge. The font declarations exist only to give `ch` a
  // cell to resolve against, so they go with it.
  const claudeHostStyle=widthCap?{
    // `justifySelf:center` opts a grid item out of stretch sizing. Keep the width
    // definite before applying the cap or the host becomes shrink-to-fit, with its
    // 100%-wide xterm child feeding the result back into the next FitAddon pass.
    width:'100%',
    maxWidth:claudeHostMaxWidth(widthCap),
    justifySelf:'center',
    fontFamily:fontStack,
    fontSize:`${baseFont}px`,
    fontWeight:'600',
  }:undefined
  // Two lengths the stylesheet cannot know: how far this pane's grid is currently pushed
  // down (a drag writes it at pointer rate), and how much of its own height it is holding
  // back for the keyboard. Both are inert until the mobile rules that read them apply.
  const surfaceStyle={
    '--peek-offset':`${peekOffset}px`,
    '--terminal-keyboard-reserve':`${keyboardReserved?reservePxRef.current:0}px`,
  } as Record<string,string>
    return <div class={`terminal-surface${utilityPane?' plugin-utility-surface':''}${peekOffset>0?' keyboard-peek':''}${peekAnimated?' keyboard-peek-animated':''}${keyboardReserved?' keyboard-reserved':''}`} style={surfaceStyle}><div class={`terminal-host${letterboxActive?' letterboxed':''}`} style={claudeHostStyle} ref={host} /><input ref={attachmentInputRef} type="file" hidden multiple aria-label={t("TerminalPane.2aa93c2f61")} onChange={event=>{const files=Array.from(event.currentTarget.files||[]);event.currentTarget.value='';void attachFilesRef.current(files)}}/><textarea ref={mobileLiveInputRef} class="mobile-terminal-live-input" rows={1} aria-label={t("TerminalPane.c6b7117c60")} autoCapitalize="off" autoCorrect="off" autoComplete="off" spellcheck={false} inputMode="text" enterkeyhint="enter"/>{mobileDraftOpen && <MobileTerminalDraft sessionName={sessionDisplayName(session)||session.id} text={mobileDraftText} busy={mobileDraftInserting} error={mobileDraftError} onInput={setMobileDraftText} onInsert={()=>void insertMobileDraft()} onClear={()=>setMobileDraftText('')}/>} {!utilityPane&&railOn && <div ref={railRef} class={`terminal-action-rail${mobilePinnedSend?' mobile-pinned-send':''}${arrange.arranging?' rail-arranging':''}${railHoverOn?' rail-hover':''}${railHoverOn&&railShown?' rail-hover-shown':''}`} role="toolbar" aria-label={t("TerminalPane.c9df2f3989")} onClick={event=>{if(arrange.arranging)return;pulseRail(event.currentTarget,event.target)}}>{arrange.arranging && <RailArrangePanel device={railDevice} rows={arrangeRows} catalog={arrangeCatalog} catalogOpen={arrange.catalogOpen} onToggleCatalog={arrange.toggleCatalog} scopeLabel={railArrangeScopeLabel(arrangeScope)} scopeDetail={railArrangeScopeDetail(arrangeScope)} preview={arrange.preview} canUndo={arrange.canUndo} onUndo={arrange.undo} onDone={arrange.exit} onChipPointerDown={arrange.beginChipDrag} onCatalogPointerDown={arrange.beginCatalogDrag}/>}<div class="terminal-action-rows" data-rail-arrange-surface={arrange.arranging?'rail':undefined} onPointerDown={event=>arrange.beginChipDrag(event as unknown as PointerEvent)}>{renderedRailRows.map((row,index)=><RailStrip key={row.id} chips={row.nodes} label={renderedRailRows.length>1 ? t("TerminalPane.946cba5963", { value1: index+1 }) : t("TerminalPane.ff8059dc67")} onConfigure={()=>onConfigureRail?.()} device={railDevice} rowId={row.id} arranging={arrange.arranging} caretAt={arrange.caretFor(row.id)} onArrange={arrange.enter} openRequest={railPopoverRequest?.rowId===row.id?railPopoverRequest.seq:0}/>)}</div>{mobilePinnedSend && <button class="terminal-mobile-send" title={t("TerminalPane.2d9187118c")} aria-label={t("TerminalPane.cc46c03a42")} onClick={()=>sendKey('\r')}><SendIcon/></button>}</div>}{peekToggleVisible(effectiveKeyboardInset,peekOffset>0,offTail,appOffTail) && <button class={`terminal-peek-top${peekOffset>0?' active':''}`} aria-pressed={peekOffset>0} title={peekOffset>0 ? t("TerminalPane.de7eee2dfa") : t("TerminalPane.9c82c13443")} aria-label={peekOffset>0 ? t("TerminalPane.de7eee2dfa") : t("TerminalPane.9d50f35db1")} onMouseDown={holdSoftKeyboard} onClick={()=>applyPeekRef.current('toggle')}>{peekOffset>0 ? '↓' : '↑'}</button>}{clipboardStatus && <div class="terminal-clip-toast" role="status">{clipboardStatus}</div>}{(offTail||appOffTail) && <button class="terminal-jump-latest" title={t("TerminalPane.54e9d8f727")} aria-label={t("TerminalPane.41608597bf")} onMouseDown={holdSoftKeyboard} onClick={jumpToLatest}>↓</button>}{fileDropActive && <div class="terminal-image-drop" role="status">{rich("TerminalPane.df939cadfc", { backend: session.backend })}</div>}{findOpen && <div class="terminal-find" role="search">
    <input value={findQuery} onInput={event => { setFindQuery(event.currentTarget.value); setFindResult('') }} onKeyDown={event => {
      if (isComposingKey(event)) return

      // Stopped here so the keypress is one pop, on this bar's own level.
      if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); dismissStack.pop() }
      if (event.key === 'Enter') { event.preventDefault(); search(event.shiftKey) }
    }} placeholder={t("TerminalPane.4d06700c8c")} aria-label={t("TerminalPane.382564abd4")} autofocus />
    <button title={t("TerminalPane.daa2f8c3fc")} onClick={() => search(true)}>↑</button>
    <button title={t("TerminalPane.825e5abd07")} onClick={() => search(false)}>↓</button>
    <button class={findCase ? 'active' : ''} title={t("TerminalPane.6198801124")} aria-pressed={findCase} onClick={() => { setFindCase(value => !value); setFindResult('') }}>{t("TerminalPane.81acaafba9")}</button>
    <span class={findResult === 'missing' ? 'missing' : ''}>{findResult === 'missing' ? t("TerminalPane.9bc94ab9b3") : findResult === 'match' ? t("terminalSearch.match") : ''}</span>
    <button title={t("TerminalPane.eb903c9fde")} onClick={closeFind}>×</button>
  </div>}{contentionNotice ? <div class="terminal-input-owner console-contention-notice" role="alert" title={contentionNotice.hint}><span>{contentionNotice.text}</span><SettingLink variant="link" target="terminals.agentShims" title={t("TerminalPane.cbcb934e1f")}>{t("TerminalPane.5d8a995a6f")}</SettingLink></div> : ownerNotice ? <div class="terminal-input-owner" role="status"><span>{ownerNotice}{letterboxActive ? t("TerminalPane.09c2613114", { letterboxSize: letterboxSize }) : ''}</span><button title={t("TerminalPane.972773be09")} onClick={()=>{resizeToPaneRef.current();focusTerminalInputRef.current()}}>{t("TerminalPane.66abfef02c")}</button></div> : letterboxActive&&letterboxSettled && <div class="terminal-input-owner letterbox-notice" role="status"><span>{rich("TerminalPane.63fe47edaf", { letterboxSize: letterboxSize })}</span><button title={t("TerminalPane.42ebe11f77")} onClick={()=>{resizeToPaneRef.current();focusTerminalInputRef.current()}}>{t("TerminalPane.2956e06ac0")}</button></div>}{/* Three notices share one slot at the top of the pane, so they are ordered by
       how much they explain: who has input beats an unexplained grid, which beats a
       grid the user can widen from Settings. A pane that is both letterboxed and
       capped is showing another device's size, and naming this device's envelope
       would be describing something that is not on screen. */}
  {!contentionNotice&&!ownerNotice&&!letterboxActive&&widthCapNotice>0 && <div class="terminal-input-owner width-cap-notice" role="status"><span>{rich("TerminalPane.3fb4d9ae08", { widthCapNotice: widthCapNotice })}</span><SettingLink variant="link" target="terminals.claudeWidth" title={t("TerminalPane.f0eaa8c7ae")}>{t("TerminalPane.a6b4705c68")}</SettingLink></div>}{connectionState!=='connected' && <div class={`terminal-connection ${connectionState}`} role="status"><span>{connectionState==='ended' ? t("TerminalPane.b807c1f679") : connectionState==='connecting' ? t("TerminalPane.4b6394535d") : t("TerminalPane.9e2607d856")}</span>{connectionState!=='ended' && <button class="terminal-connection-retry" title={t("TerminalPane.f786f0ee47")} onClick={()=>reconnectNowRef.current()}>{t("TerminalPane.06b29bb318")}</button>}</div>}{manualPaste && <div class="manual-terminal-paste" role="dialog" aria-label={t("TerminalPane.e19e0f35b4")}><span>{t("TerminalPane.87820fb478")}</span><textarea ref={manualPasteRef} aria-label={t("TerminalPane.922aa6b921")} onPaste={event=>{
    const data=event.clipboardData
    const image=data&&clipboardImage(Array.from(data.items))
    if(image){event.preventDefault();void attachFilesRef.current([image]).then(()=>setManualPaste(false));return}
    const text=data?.getData('text/plain')||''
    if(text){event.preventDefault();if(termRef.current)pasteIntoTerminal(termRef.current,inputBackendRef.current,text,'manual');focusTerminalInputRef.current();setManualPaste(false);showClipboardStatus(t("TerminalPane.a86670dbd1"))}
  }} onInput={event=>{const text=event.currentTarget.value;if(!text)return;if(termRef.current)pasteIntoTerminal(termRef.current,inputBackendRef.current,text,'manual');event.currentTarget.value='';focusTerminalInputRef.current();setManualPaste(false);showClipboardStatus(t("TerminalPane.a86670dbd1"))}}/><button aria-label={t("TerminalPane.91afc34ece")} onClick={()=>{setManualPaste(false);focusTerminalInputRef.current()}}>×</button></div>}{preparedClipboard && <div class="prepared-clipboard" role="status"><span>{t("TerminalPane.4e3aa17177")}</span><button onClick={()=>void retryPreparedCopy()}>{t("TerminalPane.e21f935f11")}</button><button aria-label={t("TerminalPane.830e289a91")} onClick={()=>{setPreparedClipboard('');setManualClipboard(false)}}>×</button><textarea ref={manualClipboardRef} class={manualClipboard?'manual':''} readOnly value={preparedClipboard} aria-label={t("TerminalPane.5573ac430f")} onFocus={event=>event.currentTarget.select()} /></div>}{dropup?.kind==='clipboard' && <ClipboardDropup anchor={dropup.anchor} onClose={()=>setDropup(null)} onInsert={text=>injectText(text,false)} onOpenSection={()=>runCommand('clipboard.open')}/>}{dropup?.kind==='skills' && <SkillsDropup sessionId={session.id} harness={harnessDisplayName(session.backend)} anchor={dropup.anchor} onClose={()=>setDropup(null)} onInsert={text=>injectText(text,false)} onOpenSection={()=>runCommand('drawer.actions.skills')}/>}{dropup?.kind==='prompts' && <PromptsDropup projectId={session.project_id} backend={session.backend} anchor={dropup.anchor} onClose={()=>setDropup(null)} onInsert={text=>injectText(text,false)} onOpenSection={()=>runCommand('drawer.actions.prompts')} onCreate={()=>runCommand('prompts.new')}/>}{menu && <div ref={el=>fitMenuInViewport(el)} class="terminal-menu rail-menu" role="menu" aria-label={t("TerminalPane.f73cf84043")} style={{ left: clampContextMenuLeft(menu.x, innerWidth), top: Math.min(menu.y, innerHeight - 130) }}>
    {/* The row the menu was opened on, or the first one when the press landed on no row
        (the rail's own edge) or on a row that has since been re-rendered away. */}
    <button role="menuitem" onClick={() => {
      const rowId = renderedRailRows.some(row => row.id === menu.rowId) ? menu.rowId! : renderedRailRows[0].id
      setMenu(null)
      setRailPopoverRequest(current => ({ rowId, seq: (current?.seq ?? 0) + 1 }))
    }}>{t("TerminalPane.f8592fb934")}</button>
    <button role="menuitem" onClick={() => { setMenu(null); onConfigureRail?.() }}>{t("TerminalPane.ce419f89f1")}</button>
    <button role="menuitemcheckbox" aria-checked={railHover} onClick={() => { setMenu(null); onRailHoverChange?.(!railHover) }}>{t("TerminalPane.0edc306811", { value1: (railHover) ? 'yes' : 'no' })}</button>
  </div>}</div>
}

// The terminal body is imperative (xterm owns the DOM), so the component only needs to
// re-render for the handful of session fields its JSX/effects read. Skipping re-renders on
// high-frequency telemetry (context_pct, tokens, model, cwd) avoids diffing every pane and
// the sidebar on every PTY status frame. Callback props (onState/onStartupTiming) are
// intentionally excluded: they are captured by mount-time effects keyed on session.id.
export const TerminalPane = memo(TerminalPaneImpl, terminalPanePropsEqual)
