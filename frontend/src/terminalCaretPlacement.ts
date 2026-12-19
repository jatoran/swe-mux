export type CaretPointerType = 'mouse' | 'pen' | 'touch'

export interface TerminalCaretCell {
  chars: string
  code: number
  width: number
  bgMode: number
  bg: number
  dim: boolean
}

export interface TerminalCaretLine {
  row: number
  cells: TerminalCaretCell[]
}

export interface TerminalCaretPosition {
  column: number
  row: number
}

export interface TerminalCaretSnapshot {
  cols: number
  rows: number
  viewportY: number
  baseY: number
  cursorX: number
  cursorY: number
  /** The application hid the hardware cursor. Absent when the terminal cannot say. */
  cursorHidden?: boolean
  lines: TerminalCaretLine[]
}

export interface TerminalTapDecision {
  backend: string
  pointerType: CaretPointerType
  still: boolean
  primary: boolean
  modified: boolean
  readMode: boolean
  hasSelection: boolean
  mouseTracking: boolean
}

export type TerminalTapAction = 'none' | 'forward-mouse' | 'steer-caret'

export interface CaretSteerCommand {
  sequence: '\x1b[C' | '\x1b[D'
  count: number
  direction: -1 | 1
  distance: number
}

const DEFAULT_BG_MODE = 0
const CODEX_LIVE_PREFIXES = new Set(['›', '!', '»'])
// Measured against Codex 0.178.0 (2026-12-18, a real ConPTY at 100x30 and 46x40, inline
// as mux launches it): the composer is bracketed by two full-width `─` rules with no
// blank row and no background, where 0.163.0 drew a blank row on each side. The first
// *visible* row carries the live prefix at column 0 and a blank at column 1, including
// when a tall draft has scrolled inside the box; continuation rows leave both blank, and
// text starts at column 2. It word-wraps and never writes the last column. A completion
// list draws over the status line above the top rule and leaves the caret in the draft.
const CODEX_RULE = '─'
const CODEX_TEXT_START = 2
const CODEX_RIGHT_INSET = 1

function clamp(value: number, low: number, high: number): number {
  return Math.max(low, Math.min(high, value))
}

export function cellAt(snapshot: TerminalCaretSnapshot, row: number, column: number): TerminalCaretCell | undefined {
  const indexed=snapshot.lines[row-snapshot.viewportY]
  const line=indexed?.row===row?indexed:snapshot.lines.find(candidate=>candidate.row===row)
  return line?.cells[column]
}

function sameBackground(a: TerminalCaretCell | undefined, b: TerminalCaretCell | undefined): boolean {
  return !!a && !!b && a.bgMode === b.bgMode && a.bg === b.bg
}

export function cellHasVisibleText(cell: TerminalCaretCell | undefined): boolean {
  return !!cell && cell.code !== 0 && cell.chars.trim().length > 0
}

export function rowIsBlank(snapshot: TerminalCaretSnapshot, row: number): boolean {
  for (let column = 0; column < snapshot.cols; column += 1) {
    if (cellHasVisibleText(cellAt(snapshot, row, column))) return false
  }
  return true
}

function rowHasEmptyGutter(
  snapshot: TerminalCaretSnapshot,
  row: number,
  textStart: number,
  prompt?: { row: number; column: number },
): boolean {
  for (let column = 0; column < textStart; column += 1) {
    if (prompt?.row === row && prompt.column === column) continue
    if (cellHasVisibleText(cellAt(snapshot, row, column))) return false
  }
  return true
}

function rowHasComposerBackground(
  snapshot: TerminalCaretSnapshot,
  row: number,
  promptColumn: number,
  promptCell: TerminalCaretCell,
): boolean {
  if (promptCell.bgMode === DEFAULT_BG_MODE) return true
  const probes = [promptColumn, Math.floor(snapshot.cols / 2), Math.max(0, snapshot.cols - 2)]
  return probes.every(column => sameBackground(cellAt(snapshot, row, column), promptCell))
}

/**
 * Validate Codex's stable textarea frame when terminal palette detection leaves the
 * composer unstyled. Codex renders a blank row above and below the textarea, keeps its
 * live prefix in the left gutter, and places the hardware cursor inside that frame.
 */
function unstyledComposerLastRow(
  snapshot: TerminalCaretSnapshot,
  prompt: { row: number; column: number },
  cursorRow: number,
  textStart: number,
): number | null {
  if (prompt.row <= snapshot.viewportY || !rowIsBlank(snapshot, prompt.row - 1)) return null

  for (let row = prompt.row; row <= cursorRow; row += 1) {
    if (!rowHasEmptyGutter(snapshot, row, textStart, prompt)) return null
  }

  const viewportEnd = snapshot.viewportY + snapshot.rows
  for (let row = cursorRow + 1; row < viewportEnd; row += 1) {
    if (rowIsBlank(snapshot, row)) return row - 1
    if (!rowHasEmptyGutter(snapshot, row, textStart)) return null
  }
  return null
}

export function contentBoundary(
  snapshot: TerminalCaretSnapshot,
  row: number,
  startColumn: number,
  ignoreDimPlaceholder: boolean,
  endColumn = snapshot.cols - 1,
): number {
  let boundary = startColumn
  for (let column = startColumn; column < endColumn; column += 1) {
    const cell = cellAt(snapshot, row, column)
    if (!cell || cell.code === 0 || !cell.chars || (ignoreDimPlaceholder && cell.dim)) continue
    boundary = Math.max(boundary, column + Math.max(1, cell.width))
  }
  return boundary
}

/** Resolve a target inside the two-rule composer Codex draws since 0.178.0. */
function resolveRuledCodexCaretTarget(
  snapshot: TerminalCaretSnapshot,
  frame: { topRule: number; bottomRule: number },
  current: TerminalCaretPosition,
  requested: TerminalCaretPosition,
): ResolvedCaretTarget | null {
  const firstRow = frame.topRule + 1
  const lastRow = frame.bottomRule - 1
  if (current.column < CODEX_TEXT_START) return null
  if (!CODEX_LIVE_PREFIXES.has(cellAt(snapshot, firstRow, 0)?.chars ?? '')) return null
  for (let row = firstRow; row <= lastRow; row += 1) {
    if (!rowHasEmptyGutter(snapshot, row, CODEX_TEXT_START, { row: firstRow, column: 0 })) return null
  }

  const targetRow = requested.row
  if (targetRow < firstRow || targetRow > lastRow) return null
  // The hint of an empty composer is dim, and nothing an operator types is. A row filled
  // to its last writable column continues at the start of the next one, so the boundary
  // past it is a position the caret never reports, and steering at it would not end.
  const lastReachable = Math.max(
    snapshot.cols - CODEX_RIGHT_INSET - 1,
    targetRow === current.row ? current.column : 0,
  )
  const end = Math.min(visibleRowEnd(snapshot, targetRow, current, CODEX_TEXT_START, true), lastReachable)
  let targetColumn = clamp(requested.column, CODEX_TEXT_START, end)
  if (cellAt(snapshot, targetRow, targetColumn)?.width === 0) {
    targetColumn = Math.max(CODEX_TEXT_START, targetColumn - 1)
  }
  return {
    current,
    target: { column: targetColumn, row: targetRow },
    promptRow: frame.topRule,
    firstRow,
    lastRow,
    textStart: CODEX_TEXT_START,
    // Word wrap ends a row at its last word, so no column marks a wrapped row.
    textEnd: snapshot.cols,
  }
}

/**
 * Resolve a click/tap to a reachable cursor position inside Codex's live composer.
 *
 * Codex does not negotiate a terminal mouse protocol in the inline mode mux launches it
 * in. Its stable observable contract is the `›`/`!`/`»` live prefix, a two-column textarea
 * inset, the composer frame, and the hardware cursor. The frame is two full-width rules
 * since 0.178.0. Before that it was a distinct background, or, where palette detection
 * was unavailable, blank rows on the terminal's default background; both still resolve.
 *
 * Refusing targets outside that structure is important: arrow keys sent while a dialog,
 * transcript, or ordinary terminal output is active would be a real user-visible mutation
 * rather than a harmless missed click. A menu marks its selected row with the same `›` and
 * sits between blank rows, so it passes as the older frame; what tells it apart is that
 * Codex hides the hardware cursor there and shows it in the composer (every completed
 * frame of the 0.163.0 and 0.178.0 captures).
 */
export function resolveCodexCaretTarget(
  snapshot: TerminalCaretSnapshot,
  requested: TerminalCaretPosition,
): ResolvedCaretTarget | null {
  if (snapshot.cols < 4 || snapshot.rows < 1 || snapshot.viewportY !== snapshot.baseY) return null
  const cursorRow = snapshot.baseY + snapshot.cursorY
  if (cursorRow < snapshot.viewportY || cursorRow >= snapshot.viewportY + snapshot.rows) return null
  if (snapshot.cursorHidden) return null
  const current = { column: clamp(snapshot.cursorX, 0, snapshot.cols), row: cursorRow }

  const frame = rulesAroundRow(snapshot, cursorRow, CODEX_RULE)
  if (frame) return resolveRuledCodexCaretTarget(snapshot, frame, current, requested)

  let prompt: { row: number; column: number; cell: TerminalCaretCell } | null = null
  for (let row = cursorRow; row >= snapshot.viewportY; row -= 1) {
    for (let column = 0; column <= Math.min(1, snapshot.cols - 1); column += 1) {
      const cell = cellAt(snapshot, row, column)
      if (!cell || !CODEX_LIVE_PREFIXES.has(cell.chars)) continue
      const textStart = column + 2
      if (current.column < textStart || !rowHasComposerBackground(snapshot, cursorRow, column, cell)) continue
      prompt = { row, column, cell }
      break
    }
    if (prompt) break
  }
  if (!prompt) return null

  const textStart = prompt.column + 2
  const unstyledLastRow = prompt.cell.bgMode === DEFAULT_BG_MODE
    ? unstyledComposerLastRow(snapshot, prompt, cursorRow, textStart)
    : null
  if (prompt.cell.bgMode === DEFAULT_BG_MODE && unstyledLastRow === null) return null

  let lastDraftRow = cursorRow
  for (let row = prompt.row; row < snapshot.viewportY + snapshot.rows; row += 1) {
    if (unstyledLastRow !== null) {
      if (row > unstyledLastRow || !rowHasEmptyGutter(snapshot, row, textStart, prompt)) break
    } else if (!rowHasComposerBackground(snapshot, row, prompt.column, prompt.cell)) break
    const ignorePlaceholder = row === prompt.row && current.row === prompt.row && current.column === textStart
    if (contentBoundary(snapshot, row, textStart, ignorePlaceholder) > textStart) lastDraftRow = row
  }

  const targetRow = clamp(requested.row, prompt.row, lastDraftRow)
  const targetIsComposerRow = unstyledLastRow !== null
    ? targetRow <= unstyledLastRow && rowHasEmptyGutter(snapshot, targetRow, textStart, prompt)
    : rowHasComposerBackground(snapshot, targetRow, prompt.column, prompt.cell)
  if (targetRow !== requested.row || !targetIsComposerRow) return null
  const ignorePlaceholder = targetRow === prompt.row && current.row === prompt.row && current.column === textStart
  const boundary = contentBoundary(snapshot, targetRow, textStart, ignorePlaceholder)
  let targetColumn = clamp(requested.column, textStart, boundary)
  const targetCell = cellAt(snapshot, targetRow, targetColumn)
  if (targetCell?.width === 0) targetColumn = Math.max(textStart, targetColumn - 1)

  return {
    current,
    target: { column: targetColumn, row: targetRow },
    promptRow: prompt.row,
    firstRow: prompt.row,
    lastRow: lastDraftRow,
    textStart,
    textEnd: snapshot.cols,
  }
}

export type ResolvedCaretTarget = {
  current: TerminalCaretPosition
  target: TerminalCaretPosition
  /** The row a caret request is offset from: the live-prefix row on Codex, the
   *  top border or rule on the harnesses that draw one. */
  promptRow: number
  /** First row of the draft's own text region. Equal to `promptRow` only where the
   *  prompt shares its row with the first line of text. */
  firstRow: number
  /** Last row of the draft's text region, inclusive. */
  lastRow: number
  /** First column text occupies, on every row of the region. */
  textStart: number
  /** One past the last column the editor will write text into. A row whose content
   *  reaches this column wrapped; it did not end. */
  textEnd: number
}
export type CaretTargetResolver = (
  snapshot: TerminalCaretSnapshot,
  requested: TerminalCaretPosition,
) => ResolvedCaretTarget | null

// Measured against installed omp 17.2.10 (2026-08-07, 100x30 and 120x30): the
// composer is a rounded box whose top border embeds the status line and always
// reads `╭── π` at columns 0-4, draft lines sit on `│` interior rows with the
// final line fused into the `╰─ … ─╯` bottom border row, text starts at
// column 3 on every draft row, and the editor wraps before column cols-3, so
// the right border glyphs never meet content.
const OMP_BOX_TOP = '╭'
const OMP_BOX_SIDE = '│'
const OMP_BOX_BOTTOM = '╰'
const OMP_BRAND_COLUMN = 4
const OMP_BRAND = 'π'
const OMP_TEXT_START = 3

/**
 * Resolve a click/tap to a reachable cursor position inside OMP's composer.
 *
 * OMP negotiates no terminal mouse protocol (measured: no DECSET 1000-1016 at
 * startup), so like Codex the caret is steered with arrow keys against the
 * observable composer contract above. The `π`-branded top border is the
 * anchor: OMP's other bordered surfaces (model picker, approval dialogs)
 * carry titles or junctions there instead, and refusing them matters because
 * arrow keys sent into a picker move its selection rather than a caret.
 */
export function resolveOmpCaretTarget(
  snapshot: TerminalCaretSnapshot,
  requested: TerminalCaretPosition,
): ResolvedCaretTarget | null {
  if (snapshot.cols < 8 || snapshot.rows < 2 || snapshot.viewportY !== snapshot.baseY) return null
  const cursorRow = snapshot.baseY + snapshot.cursorY
  if (cursorRow < snapshot.viewportY || cursorRow >= snapshot.viewportY + snapshot.rows) return null
  const current = { column: clamp(snapshot.cursorX, 0, snapshot.cols), row: cursorRow }
  if (current.column < OMP_TEXT_START) return null

  const cursorEdge = cellAt(snapshot, cursorRow, 0)?.chars
  if (cursorEdge !== OMP_BOX_SIDE && cursorEdge !== OMP_BOX_BOTTOM) return null

  let topRow: number | null = null
  for (let row = cursorRow - 1; row >= snapshot.viewportY; row -= 1) {
    const edge = cellAt(snapshot, row, 0)?.chars
    if (edge === OMP_BOX_TOP) { topRow = row; break }
    if (edge !== OMP_BOX_SIDE) return null
  }
  if (topRow === null) return null
  if (cellAt(snapshot, topRow, OMP_BRAND_COLUMN)?.chars !== OMP_BRAND) return null

  let bottomRow = cursorRow
  if (cursorEdge === OMP_BOX_SIDE) {
    let found = -1
    for (let row = cursorRow + 1; row < snapshot.viewportY + snapshot.rows; row += 1) {
      const edge = cellAt(snapshot, row, 0)?.chars
      if (edge === OMP_BOX_BOTTOM) { found = row; break }
      if (edge !== OMP_BOX_SIDE) return null
    }
    if (found < 0) return null
    bottomRow = found
  }

  const targetRow = requested.row
  if (targetRow <= topRow || targetRow > bottomRow) return null
  const ignorePlaceholder = targetRow === current.row && current.column === OMP_TEXT_START
  const boundary = contentBoundary(
    snapshot, targetRow, OMP_TEXT_START, ignorePlaceholder, snapshot.cols - 3,
  )
  let targetColumn = clamp(requested.column, OMP_TEXT_START, boundary)
  const targetCell = cellAt(snapshot, targetRow, targetColumn)
  if (targetCell?.width === 0) targetColumn = Math.max(OMP_TEXT_START, targetColumn - 1)

  return {
    current,
    target: { column: targetColumn, row: targetRow },
    promptRow: topRow,
    firstRow: topRow + 1,
    lastRow: bottomRow,
    textStart: OMP_TEXT_START,
    textEnd: snapshot.cols - 3,
  }
}

// Measured against installed pi 0.84.1 (2026-08-10, live panes at 100x30 and
// 64x24): the composer is bracketed by two rules of `─` spanning every column,
// draft text starts at column 0 with no gutter, prompt glyph, or right border,
// and the rows between the rules are exactly the wrapped draft — an empty draft
// is a single blank row, and the bottom rule sits directly under the last draft
// row. `/` and `!` are ordinary draft characters, and a `/` completion list
// renders *below* the bottom rule. A turn in progress leaves the composer in
// place with the spinner above the top rule.
const PI_RULE = '─'
const PI_LIST_MARKER = '→'
const PI_TEXT_START = 0

/**
 * A row that is nothing but `glyph`, edge to edge.
 *
 * Shared because most harnesses bracket their composer with exactly this — pi, agy,
 * Claude and Codex all draw a full-width `─` above and below the draft — and a
 * composer reader has to find the same rules the caret resolver does. One definition
 * is what stops the two from disagreeing about where a composer begins.
 */
export function rowIsFullWidthRule(snapshot: TerminalCaretSnapshot, row: number, glyph: string): boolean {
  for (let column = 0; column < snapshot.cols; column += 1) {
    if (cellAt(snapshot, row, column)?.chars !== glyph) return false
  }
  return true
}

/** The nearest full-width rules on each side of `row`, or null unless both are on screen. */
function rulesAroundRow(
  snapshot: TerminalCaretSnapshot,
  row: number,
  glyph: string,
): { topRule: number; bottomRule: number } | null {
  if (rowIsFullWidthRule(snapshot, row, glyph)) return null
  let topRule = row - 1
  while (topRule >= snapshot.viewportY && !rowIsFullWidthRule(snapshot, topRule, glyph)) topRule -= 1
  if (topRule < snapshot.viewportY) return null
  const viewportEnd = snapshot.viewportY + snapshot.rows
  let bottomRule = row + 1
  while (bottomRule < viewportEnd && !rowIsFullWidthRule(snapshot, bottomRule, glyph)) bottomRule += 1
  return bottomRule < viewportEnd ? { topRule, bottomRule } : null
}

function rowIsPiRule(snapshot: TerminalCaretSnapshot, row: number): boolean {
  return rowIsFullWidthRule(snapshot, row, PI_RULE)
}

/**
 * The reachable end of one pi draft row.
 *
 * pi hides the hardware cursor (`?25l`) and paints its own reverse-video caret,
 * which writes a blank cell at the caret. `contentBoundary` counts any written
 * cell, so it would report one column past the real end of the line and leave the
 * steering loop pushing an arrow key pi has nowhere to apply. The reachable end is
 * therefore one past the last *visible* character, widened on the caret's own row
 * to the caret itself — reachable by definition, and what keeps a draft ending in
 * spaces tappable.
 */
function piRowEnd(
  snapshot: TerminalCaretSnapshot,
  row: number,
  current: TerminalCaretPosition,
): number {
  return visibleRowEnd(snapshot, row, current, PI_TEXT_START)
}

/** One past a row's last visible character, widened on the caret's row to the caret. */
function visibleRowEnd(
  snapshot: TerminalCaretSnapshot,
  row: number,
  current: TerminalCaretPosition,
  textStart: number,
  ignoreDim = false,
): number {
  let end = textStart
  for (let column = textStart; column < snapshot.cols; column += 1) {
    const cell = cellAt(snapshot, row, column)
    if (!cellHasVisibleText(cell) || (ignoreDim && cell?.dim)) continue
    end = column + Math.max(1, cell?.width ?? 1)
  }
  return row === current.row ? Math.max(end, current.column) : end
}

/**
 * Resolve a click/tap to a reachable cursor position inside pi's composer.
 *
 * pi negotiates no terminal mouse protocol (measured: only `?2004h` bracketed
 * paste and `?25l`), so like Codex and OMP its caret is steered with arrow keys
 * against the observable contract above. The pair of full-width rules is the
 * anchor, and two refusals carry the weight because pi's own pickers (`/model`,
 * `/settings`) reuse exactly that bracketing:
 *
 * - A picker lays a blank row directly under the top rule and its content below
 *   that, so a blank first row means the whole block is blank — an empty draft.
 *   A draft may still hold blank rows further down, because Ctrl+J inserts a
 *   newline, which is why this is not a contiguity test.
 * - A picker marks its selected row with `→` in column 0. `/settings` also parks
 *   the hardware cursor at the bottom-right corner, outside the rules entirely.
 *
 * Both refusals are cheap and both are positive detections of a picker rather
 * than assertions about the composer, because arrow keys sent into a list are a
 * real user-visible mutation instead of a harmlessly missed click.
 */
export function resolvePiCaretTarget(
  snapshot: TerminalCaretSnapshot,
  requested: TerminalCaretPosition,
): ResolvedCaretTarget | null {
  if (snapshot.cols < 4 || snapshot.rows < 3 || snapshot.viewportY !== snapshot.baseY) return null
  const viewportEnd = snapshot.viewportY + snapshot.rows
  const cursorRow = snapshot.baseY + snapshot.cursorY
  if (cursorRow < snapshot.viewportY || cursorRow >= viewportEnd) return null
  const current = { column: clamp(snapshot.cursorX, 0, snapshot.cols), row: cursorRow }

  let topRule = -1
  for (let row = cursorRow - 1; row >= snapshot.viewportY; row -= 1) {
    if (rowIsPiRule(snapshot, row)) { topRule = row; break }
  }
  if (topRule < 0) return null
  let bottomRule = -1
  for (let row = cursorRow + 1; row < viewportEnd; row += 1) {
    if (rowIsPiRule(snapshot, row)) { bottomRule = row; break }
  }
  if (bottomRule < 0) return null

  const firstDraftRow = topRule + 1
  const emptyDraft = rowIsBlank(snapshot, firstDraftRow)
  for (let row = firstDraftRow; row < bottomRule; row += 1) {
    if (cellAt(snapshot, row, 0)?.chars === PI_LIST_MARKER) return null
    if (emptyDraft && row > firstDraftRow && !rowIsBlank(snapshot, row)) return null
  }

  const targetRow = requested.row
  if (targetRow < firstDraftRow || targetRow >= bottomRule) return null
  let targetColumn = clamp(requested.column, PI_TEXT_START, piRowEnd(snapshot, targetRow, current))
  const targetCell = cellAt(snapshot, targetRow, targetColumn)
  if (targetCell?.width === 0) targetColumn = Math.max(PI_TEXT_START, targetColumn - 1)

  return {
    current,
    target: { column: targetColumn, row: targetRow },
    promptRow: topRule,
    firstRow: firstDraftRow,
    lastRow: bottomRule - 1,
    textStart: PI_TEXT_START,
    textEnd: snapshot.cols,
  }
}

// Measured against agy 1.5.13 (2026-11-21, a real ConPTY at 140x45): the composer
// is bracketed by two full-width `─` rules, the first draft row carries `>` at
// column 0 and a blank at column 1, continuation rows leave both columns blank, and
// text starts at column 2 on every row. agy negotiates no mouse protocol (only
// bracketed paste, focus reports and the alternate screen), shows the hardware
// cursor, and parks it on the caret. It word-wraps, so a row ends where its last
// visible character does rather than at a fixed column. Left and Right step one
// character through the draft, crossing a line break as one step, and Up and Down
// move between lines.
const AGY_RULE = '─'
const AGY_PROMPT = '>'
const AGY_TEXT_START = 2

/** True for the two gutter columns agy leaves blank on a continuation row. */
function agyGutterIsClear(snapshot: TerminalCaretSnapshot, row: number): boolean {
  for (let column = 0; column < AGY_TEXT_START; column += 1) {
    if (cellHasVisibleText(cellAt(snapshot, row, column))) return false
  }
  return true
}

/**
 * Resolve a click/tap to a reachable cursor position inside agy's composer.
 *
 * The rules and the `>` prompt are the positive detection, and every row between
 * the rules after the first must have a clear gutter: a picker or dialog drawn in
 * that frame marks its rows in the gutter, and arrow keys sent into a list move a
 * selection, which is a real mutation rather than a harmlessly missed click.
 */
export function resolveAgyCaretTarget(
  snapshot: TerminalCaretSnapshot,
  requested: TerminalCaretPosition,
): ResolvedCaretTarget | null {
  if (snapshot.cols < AGY_TEXT_START + 2 || snapshot.rows < 3 || snapshot.viewportY !== snapshot.baseY) return null
  const viewportEnd = snapshot.viewportY + snapshot.rows
  const cursorRow = snapshot.baseY + snapshot.cursorY
  if (cursorRow < snapshot.viewportY || cursorRow >= viewportEnd) return null
  const current = { column: clamp(snapshot.cursorX, 0, snapshot.cols), row: cursorRow }

  const frame = rulesAroundRow(snapshot, cursorRow, AGY_RULE)
  if (!frame) return null
  const { topRule, bottomRule } = frame

  const firstRow = topRule + 1
  const lastRow = bottomRule - 1
  if (cellAt(snapshot, firstRow, 0)?.chars !== AGY_PROMPT) return null
  if (cellHasVisibleText(cellAt(snapshot, firstRow, 1))) return null
  for (let row = firstRow + 1; row <= lastRow; row += 1) {
    if (!agyGutterIsClear(snapshot, row)) return null
  }
  if (current.column < AGY_TEXT_START) return null

  const targetRow = requested.row
  if (targetRow < firstRow || targetRow > lastRow) return null
  let targetColumn = clamp(requested.column, AGY_TEXT_START, visibleRowEnd(snapshot, targetRow, current, AGY_TEXT_START))
  const targetCell = cellAt(snapshot, targetRow, targetColumn)
  if (targetCell?.width === 0) targetColumn = Math.max(AGY_TEXT_START, targetColumn - 1)

  return {
    current,
    target: { column: targetColumn, row: targetRow },
    promptRow: topRule,
    firstRow,
    lastRow,
    textStart: AGY_TEXT_START,
    textEnd: snapshot.cols,
  }
}

// Measured against installed Claude Code v2.1.238 (2026-08-20, a live pane at
// 100x30): the composer is bracketed by two full-width `─` rules, the first
// *visible* draft row carries `❯` at column 0 followed by U+00A0, continuation
// rows leave those two columns blank, text starts at column 2 on every row, and
// the editor wraps at column cols-2 — the last two columns are never written.
// An empty composer holds one row whose hint is painted with SGR 2, which is
// what `contentBoundary`'s dim handling already knows how to discard.
//
// Two behaviours a reader cannot see, both measured in the same session:
//   * a draft taller than the box scrolls *inside* it, and the top row of the
//     visible remainder still carries `❯`. There is no on-screen difference
//     between a whole draft and the tail of a scrolled one.
//   * a `/` completion list renders outside the composer's rules (above them on
//     v2.1.238, below them on v2.1.353), so unlike pi there is no picker inside
//     the frame to refuse.
//
// Re-measured against v2.1.353 (2026-12-19, a real ConPTY at 46x40 and 100x30). It
// now draws inline unless fullscreen is forced, and inline it takes no mouse, so a
// tap there is steered with arrow keys like Codex's:
//   * the frame is unchanged. The hardware cursor is shown and parked on the caret in
//     the composer, and hidden in every picker and dialog, the agents view included.
//   * shell mode (`!` typed first) swaps the prompt glyph for `!` and is otherwise the
//     same composer; Left and Right move its caret.
//   * it word-wraps, and a row ends one past its last character. A row one word fills
//     to column cols-3 continues at the next row's start, so the boundary after it is
//     never reported while text follows - only when that row ends the draft.
//   * the folder-trust, tool-approval, `/model`, `/permissions` and `/config` screens
//     mark their selection with `❯` at column 1 or 2, never 0, and none of them sits
//     between two rules. The tool approval's amend field shows the cursor, with no
//     rule under it.
const CLAUDE_RULE = '─'
const CLAUDE_PROMPT = '❯'
const CLAUDE_SHELL_PROMPT = '!'
const CLAUDE_TEXT_START = 2
const CLAUDE_RIGHT_INSET = 2
// Claude Code v2.1.302's agents view (`←` on an empty composer, measured
// 2026-10-18) draws a composer of its own in exactly the same rules-and-`❯` frame,
// for a *new* session: "describe a task for a new session". Its footer, the row
// under the bottom rule, is the positive detection - "enter to return" while empty,
// "enter to create" once something is typed or pasted - and the session's own
// composer footer never says either. v2.1.353 also hides the cursor there.
const CLAUDE_FOREIGN_COMPOSER_FOOTER = /\benter to (?:return|create)\b/i
// The prompt glyphs the region reader accepts and the ones the caret resolver does.
// They differ on purpose. Left and Right move a shell-mode caret exactly as they move
// the ordinary one, so steering there is safe; but reading an empty shell-mode composer
// as `empty` would let a queued message be delivered into it and run as a command.
const CLAUDE_READ_PROMPTS: ReadonlySet<string> = new Set([CLAUDE_PROMPT])
const CLAUDE_STEER_PROMPTS: ReadonlySet<string> = new Set([CLAUDE_PROMPT, CLAUDE_SHELL_PROMPT])

function rowText(snapshot: TerminalCaretSnapshot, row: number): string {
  let text = ''
  for (let column = 0; column < snapshot.cols; column += 1) {
    const cell = cellAt(snapshot, row, column)
    if (cell && cell.width !== 0) text += cell.chars || ' '
  }
  return text
}

/**
 * The drawn characters of one composer row, and the boundary they end at.
 *
 * Dim cells are discarded, which is what removes a harness's placeholder hint and the
 * ghost completion a composer paints after the caret; nothing an operator types arrives
 * dim. Zero-width cells are the trailing halves of wide characters and are skipped.
 */
export function drawnRowText(
  snapshot: TerminalCaretSnapshot,
  row: number,
  textStart: number,
  textEnd: number,
): { text: string; end: number } {
  const end = contentBoundary(snapshot, row, textStart, true, textEnd)
  let text = ''
  for (let column = textStart; column < end; column += 1) {
    const cell = cellAt(snapshot, row, column)
    if (!cell || cell.width === 0 || cell.dim) continue
    text += cell.chars || ' '
  }
  return { text, end }
}

/** True for the two gutter columns Claude leaves blank on a continuation row. */
function claudeGutterIsClear(snapshot: TerminalCaretSnapshot, row: number): boolean {
  for (let column = 0; column < CLAUDE_TEXT_START; column += 1) {
    if (cellHasVisibleText(cellAt(snapshot, row, column))) return false
  }
  return true
}

interface ClaudeComposerFrame {
  topRule: number
  firstRow: number
  lastRow: number
  cursorRow: number
}

/**
 * The composer frame the Claude region reader and caret resolver both stand on.
 *
 * One detection for both is what stops reading a draft and steering into it from
 * disagreeing about where the composer is; `prompts` is the single declared place
 * they differ (`CLAUDE_READ_PROMPTS`, `CLAUDE_STEER_PROMPTS`).
 */
function claudeComposerFrame(
  snapshot: TerminalCaretSnapshot,
  prompts: ReadonlySet<string>,
): ClaudeComposerFrame | null {
  if (snapshot.cols < CLAUDE_TEXT_START + CLAUDE_RIGHT_INSET + 1 || snapshot.rows < 3) return null
  // Off-tail is refused. A view parked in scrollback is looking at an old frame, and an
  // old frame can hold rules and a prompt glyph that would pass every check below while
  // being nobody's live draft.
  if (snapshot.viewportY !== snapshot.baseY) return null
  const viewportEnd = snapshot.viewportY + snapshot.rows
  const cursorRow = snapshot.baseY + snapshot.cursorY
  if (cursorRow < snapshot.viewportY || cursorRow >= viewportEnd) return null

  const frame = rulesAroundRow(snapshot, cursorRow, CLAUDE_RULE)
  if (!frame) return null
  const { topRule, bottomRule } = frame

  // The prompt glyph at column 0 is the positive detection. Claude brackets other
  // things in rules too, and its dialogs mark a selection with the same `❯` one or two
  // columns in; treating one of those as the draft is worse than finding nothing.
  const firstRow = topRule + 1
  if (!prompts.has(cellAt(snapshot, firstRow, 0)?.chars ?? '')) return null
  if (cellHasVisibleText(cellAt(snapshot, firstRow, 1))) return null
  for (let row = firstRow + 1; row < bottomRule; row += 1) {
    if (!claudeGutterIsClear(snapshot, row)) return null
  }
  // Another session's composer, not this one's.
  if (bottomRule + 1 < viewportEnd && CLAUDE_FOREIGN_COMPOSER_FOOTER.test(rowText(snapshot, bottomRule + 1))) {
    return null
  }
  return { topRule, firstRow, lastRow: bottomRule - 1, cursorRow }
}

/**
 * Whether a Claude composer is showing only its undimmed `Try "…"` hint.
 *
 * After a full repaint Claude draws the hint with no SGR at all, so dim handling cannot
 * discard it; its measured wording, on a one-row composer with the caret parked in front
 * of it, can (`EMPTY_COMPOSER_CONTRACTS`). Steering past the start of that row would
 * send Right into an empty composer that has nowhere to go.
 */
function claudeShowsUndimmedHint(
  snapshot: TerminalCaretSnapshot,
  frame: ClaudeComposerFrame,
  current: TerminalCaretPosition,
): boolean {
  const hint = EMPTY_COMPOSER_CONTRACTS.get('claude')?.undimmedPlaceholder
  if (!hint || frame.firstRow !== frame.lastRow) return false
  if (current.row !== frame.firstRow || current.column !== CLAUDE_TEXT_START) return false
  const { text } = drawnRowText(snapshot, frame.firstRow, CLAUDE_TEXT_START, snapshot.cols - CLAUDE_RIGHT_INSET)
  return hint.test(text)
}

/**
 * Resolve a click/tap to a reachable cursor position inside Claude's inline composer.
 *
 * Only reached when Claude has not enabled mouse reporting: fullscreen Claude positions
 * its own caret from a forwarded tap, and `terminalTapAction` routes on that fact before
 * it consults this. The hidden cursor refuses every picker and dialog measured, and the
 * frame refuses what the cursor alone does not.
 */
export function resolveClaudeCaretTarget(
  snapshot: TerminalCaretSnapshot,
  requested: TerminalCaretPosition,
): ResolvedCaretTarget | null {
  if (snapshot.cursorHidden) return null
  const frame = claudeComposerFrame(snapshot, CLAUDE_STEER_PROMPTS)
  if (!frame) return null
  const current = { column: clamp(snapshot.cursorX, 0, snapshot.cols), row: frame.cursorRow }
  if (current.column < CLAUDE_TEXT_START) return null

  const targetRow = requested.row
  if (targetRow < frame.firstRow || targetRow > frame.lastRow) return null
  const textEnd = snapshot.cols - CLAUDE_RIGHT_INSET
  // The boundary after a row filled to its last writable column belongs to the next
  // row unless that row ends the draft, where the caret itself says it is reachable.
  const lastReachable = Math.max(textEnd - 1, targetRow === current.row ? current.column : 0)
  const end = claudeShowsUndimmedHint(snapshot, frame, current)
    ? CLAUDE_TEXT_START
    : Math.min(visibleRowEnd(snapshot, targetRow, current, CLAUDE_TEXT_START, true), lastReachable)
  let targetColumn = clamp(requested.column, CLAUDE_TEXT_START, end)
  if (cellAt(snapshot, targetRow, targetColumn)?.width === 0) {
    targetColumn = Math.max(CLAUDE_TEXT_START, targetColumn - 1)
  }
  return {
    current,
    target: { column: targetColumn, row: targetRow },
    promptRow: frame.topRule,
    firstRow: frame.firstRow,
    lastRow: frame.lastRow,
    textStart: CLAUDE_TEXT_START,
    textEnd,
  }
}

/**
 * The single declared home for per-harness caret deviations.
 *
 * Tap routing itself carries no harness name: a harness that negotiates mouse
 * tracking is handed the tap and positions its own caret, and a harness that does
 * not appears here or gets no tap behaviour at all. Adding a harness means
 * measuring its composer and adding one entry — never a name check elsewhere.
 * Claude is in both camps: fullscreen it negotiates tracking and is handed the tap,
 * inline it does not and is steered, and the measured mouse mode decides which.
 */
const CARET_RESOLVERS = new Map<string, CaretTargetResolver>([
  ['codex', resolveCodexCaretTarget],
  ['omp', resolveOmpCaretTarget],
  ['pi', resolvePiCaretTarget],
  ['agy', resolveAgyCaretTarget],
  ['claude', resolveClaudeCaretTarget],
])

/** The caret resolver a backend steers with, or null when taps must not send keys. */
export function caretResolverForBackend(backend: string): CaretTargetResolver | null {
  return CARET_RESOLVERS.get(backend) ?? null
}

// ---------------------------------------------------------------------------
// Composer regions
// ---------------------------------------------------------------------------
//
// Where a harness's draft *is*, as a rectangle of cells. Reading the draft back
// out is a different question from steering a caret into it, and the two must not
// be allowed to answer it differently — so both are measured here, against the
// same per-harness constants, rather than in whichever module happened to need
// one. The readers below reuse the caret resolvers wherever a resolver already
// proves the surface really is a composer, and add only the extent a resolver has
// no reason to compute.
//
// The membership is not the same as `CARET_RESOLVERS`, in either direction. agy is
// steered and not read. Claude is both, and is the one harness whose reader is not
// derived from its resolver: the two accept different prompt glyphs
// (`readClaudeComposerRegion`).

export interface ComposerRegion {
  /** First row of the draft's text region. */
  firstRow: number
  /** Last row of the draft's text region, inclusive. */
  lastRow: number
  /** First column text occupies, on every row of the region. */
  textStart: number
  /** One past the last column the editor will write text into. A row whose
   *  content reaches this column wrapped; it did not end. */
  textEnd: number
}

export type ComposerRegionReader = (snapshot: TerminalCaretSnapshot) => ComposerRegion | null

/** The cursor, in the shape the caret resolvers take a request in. */
function cursorPosition(snapshot: TerminalCaretSnapshot): TerminalCaretPosition {
  return { column: snapshot.cursorX, row: snapshot.baseY + snapshot.cursorY }
}

/**
 * Claude's draft region, on the frame its caret resolver also uses.
 *
 * Not derived from `resolveClaudeCaretTarget`, unlike the other harnesses' readers: it
 * accepts only the ordinary `❯` prompt (`CLAUDE_READ_PROMPTS`), and it does not consult
 * the cursor's visibility, which nothing measured before v2.1.353 recorded. Reading
 * another session's composer would mark this row and block its queue over text that is
 * not there, which `claudeComposerFrame` refuses by its footer.
 */
export function readClaudeComposerRegion(snapshot: TerminalCaretSnapshot): ComposerRegion | null {
  const frame = claudeComposerFrame(snapshot, CLAUDE_READ_PROMPTS)
  if (!frame) return null
  return {
    firstRow: frame.firstRow,
    lastRow: frame.lastRow,
    textStart: CLAUDE_TEXT_START,
    textEnd: snapshot.cols - CLAUDE_RIGHT_INSET,
  }
}

/** A resolver's own composer measurement, re-expressed as a readable rectangle. */
function regionFromResolver(resolve: CaretTargetResolver): ComposerRegionReader {
  return snapshot => {
    // Asking at the cursor is what makes this a *validation* rather than a guess:
    // the resolver is the code that refuses a dialog, a picker, a transcript, or
    // ordinary output that happens to sit under the cursor.
    const composer = resolve(snapshot, cursorPosition(snapshot))
    if (!composer) return null
    const { firstRow, lastRow, textStart, textEnd } = composer
    return lastRow < firstRow ? null : { firstRow, lastRow, textStart, textEnd }
  }
}

const COMPOSER_REGIONS = new Map<string, ComposerRegionReader>([
  ['claude', readClaudeComposerRegion],
  ['codex', regionFromResolver(resolveCodexCaretTarget)],
  ['omp', regionFromResolver(resolveOmpCaretTarget)],
  ['pi', regionFromResolver(resolvePiCaretTarget)],
])

/** Whether this backend's draft can be read off the screen at all. */
export function composerRegionForBackend(backend: string): ComposerRegionReader | null {
  return COMPOSER_REGIONS.get(backend) ?? null
}

// What an *empty* composer looks like, beyond its rectangle: the two facts a
// reader needs to tell an empty composer from one whose text it cannot see, or
// from a hint drawn as if it were text. Kept beside the regions because they are
// measurements of the same surface, and kept out of `ComposerRegion` because a
// region is geometry that is persisted as evidence (`pasteTrace.ts`).
export interface EmptyComposerContract {
  /** Measured to park the caret at the region's first text cell when empty, so an
   *  empty-looking region with the caret anywhere else holds text the CLI does not
   *  paint - trailing spaces, which Claude does not draw. */
  caretParks: boolean
  /** The empty-composer hint, for a harness that sometimes draws it *without* the
   *  dim attribute that otherwise identifies it. Null when it is always dim. */
  undimmedPlaceholder: RegExp | null
}

// Measured 2026-10-18 against Claude Code v2.1.302 and Codex v0.163.0, and 2026-12-18
// against Codex v0.178.0: all park the caret at column 2 of an empty composer. After any full-screen repaint
// (leaving the agents view, among others) Claude draws every following frame's
// `❯ Try "write a test for <filepath>"` with no SGR at all; Codex keeps its hint
// dim. A harness absent here is never read as `placeholder` and its caret is not
// consulted, so an undimmed hint there reads as a draft - which blocks a delivery
// rather than permitting one.
const EMPTY_COMPOSER_CONTRACTS = new Map<string, EmptyComposerContract>([
  ['claude', { caretParks: true, undimmedPlaceholder: /^Try "[^"\n]{1,160}"$/ }],
  ['codex', { caretParks: true, undimmedPlaceholder: null }],
])

/** This backend's measured empty-composer contract, or null when none was measured. */
export function emptyComposerContractForBackend(backend: string): EmptyComposerContract | null {
  return EMPTY_COMPOSER_CONTRACTS.get(backend) ?? null
}

/** Resolve a target that stays attached to the composer when popup height moves it. */
export function resolveAnchoredCaretTarget(
  resolve: CaretTargetResolver,
  snapshot: TerminalCaretSnapshot,
  target: { column: number; rowOffset: number },
): ResolvedCaretTarget | null {
  const cursor={
    column:snapshot.cursorX,
    row:snapshot.baseY+snapshot.cursorY,
  }
  const composer=resolve(snapshot,cursor)
  if(!composer)return null
  const requested={column:target.column,row:composer.promptRow+target.rowOffset}
  const resolved=resolve(snapshot,requested)
  return resolved&&resolved.target.column===requested.column&&resolved.target.row===requested.row?resolved:null
}

/** A tap in a steered pane whose screen held no composer its resolver recognises. */
export const CARET_COMPOSER_UNREAD_PHASE = 'terminal_caret_composer_unread'

/**
 * The content-free report for a tap that steered nothing, or null when nothing is wrong.
 *
 * A tap beside a recognised composer, or in scrollback, is an ordinary miss. A tap with no
 * recognised composer at all is either an open menu or a CLI that redrew its composer: the
 * second silently ends click-to-place, Copy input and the composer reading for the harness,
 * as Codex 0.178.0 did. `cursorHidden` is what tells the two apart on Codex.
 */
export function unreadComposerTap(
  backend: string,
  resolve: CaretTargetResolver,
  snapshot: TerminalCaretSnapshot,
  requested: TerminalCaretPosition,
): Record<string, unknown> | null {
  if (snapshot.viewportY !== snapshot.baseY) return null
  if (resolve(snapshot, cursorPosition(snapshot))) return null
  return {
    backend,
    cols: snapshot.cols,
    rows: snapshot.rows,
    cursorRow: snapshot.cursorY,
    tapRow: requested.row - snapshot.viewportY,
    cursorHidden: snapshot.cursorHidden ?? null,
  }
}

/** Map a pointer coordinate to a terminal cursor boundary rather than a character cell. */
export function terminalCaretAtPoint(
  clientX: number,
  clientY: number,
  rect: { left: number; top: number; width: number; height: number },
  cols: number,
  rows: number,
  viewportY: number,
): TerminalCaretPosition {
  const column = clamp(Math.round(((clientX - rect.left) / Math.max(rect.width, 1)) * cols), 0, cols)
  const viewportRow = clamp(Math.floor(((clientY - rect.top) / Math.max(rect.height, 1)) * rows), 0, rows - 1)
  return { column, row: viewportY + viewportRow }
}

/**
 * Route one settled tap, on the measured mouse mode rather than on a harness name.
 *
 * `mouseTracking` is a runtime fact read off the terminal (`mouseTrackingMode`),
 * not a declaration, and it is the whole question: an application that enabled
 * mouse reporting asked for clicks and positions its own caret from them, exactly
 * as fullscreen Claude and opencode do. Forwarding sends a click to a TUI that
 * requested clicks, so whatever it does with one is its own UI and the risk is
 * bounded to what that TUI already runs. Only touch needs forwarding — a real mouse
 * press reaches xterm's own reporting directly, and the pane only intercepts the
 * compatibility mouse event a touch synthesizes.
 *
 * Everything else is mouse-less, and its caret is steered against the composer
 * contract its resolver encodes. The two branches cannot both fire: the tracking
 * fact separates them. That is what lets one harness sit on both sides - Claude
 * inline takes no mouse and is steered, Claude fullscreen takes it and is forwarded
 * to - without a renderer check anywhere.
 */
export function terminalTapAction(decision: TerminalTapDecision): TerminalTapAction {
  if (!decision.still || !decision.primary || decision.modified || decision.readMode || decision.hasSelection) return 'none'
  if (decision.pointerType === 'touch' && decision.mouseTracking) return 'forward-mouse'
  if (caretResolverForBackend(decision.backend) && !decision.mouseTracking) return 'steer-caret'
  return 'none'
}

/** Dispatch the mouse pair xterm expects after a touch pointer gesture. */
export function dispatchTerminalMouseTap(target: HTMLElement, clientX: number, clientY: number): void {
  const view = target.ownerDocument.defaultView
  if (!view) return
  target.dispatchEvent(new view.MouseEvent('mousedown', {
    bubbles: true,
    cancelable: true,
    composed: true,
    view,
    button: 0,
    buttons: 1,
    clientX,
    clientY,
  }))
  target.ownerDocument.dispatchEvent(new view.MouseEvent('mouseup', {
    bubbles: true,
    cancelable: true,
    composed: true,
    view,
    button: 0,
    buttons: 0,
    clientX,
    clientY,
  }))
}

export function terminalCaretDistance(
  current: TerminalCaretPosition,
  target: TerminalCaretPosition,
  cols: number,
): number {
  return (target.row - current.row) * cols + target.column - current.column
}

/**
 * Produce a bounded arrow batch. Direction reversals fall back to one key so an
 * overestimate caused by a short wrapped line converges instead of oscillating.
 */
export function caretSteerCommand(
  current: TerminalCaretPosition,
  target: TerminalCaretPosition,
  cols: number,
  previousDirection: -1 | 1 | null,
): CaretSteerCommand | null {
  const signedDistance = terminalCaretDistance(current, target, cols)
  if (signedDistance === 0) return null
  const direction: -1 | 1 = signedDistance < 0 ? -1 : 1
  const distance = Math.abs(signedDistance)
  const count = previousDirection !== null && previousDirection !== direction
    ? 1
    : Math.min(24, Math.max(1, Math.floor(distance / 2)))
  return { sequence: direction < 0 ? '\x1b[D' : '\x1b[C', count, direction, distance }
}
