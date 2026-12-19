// The composer readers against what real CLIs actually drew.
//
// Every other composer test builds its snapshot by hand, which is how a defect in
// the one function that builds snapshots from xterm went unseen: `isDim()` returns
// the attribute's bit, never 1, so `isDim() === 1` was false for every cell and an
// empty composer read back as its own placeholder hint on every harness. These
// fixtures are raw output captured 2026-10-18 from Claude Code v2.1.302 and Codex
// v0.163.0 under a real pseudoterminal (scrubbed: the capturing user's name, and the
// titles in Claude's agents view, which lists the machine's real sessions). Each is
// parsed by the app's own xterm, snapshotted by the production builder, and read by
// the production reader - the whole chain the daemon's delivery gate now trusts.

import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { join } from 'node:path'
import test from 'node:test'
import { readComposerDraft, readComposerState, type ComposerScreenState } from '../src/composerText.ts'
import { terminalCaretSnapshot } from '../src/terminalCellSnapshot.ts'
import {
  caretResolverForBackend, resolveAgyCaretTarget, resolveAnchoredCaretTarget, resolveClaudeCaretTarget,
  resolveCodexCaretTarget,
} from '../src/terminalCaretPlacement.ts'

interface Capture {
  harness: string
  version: string
  cols: number
  rows: number
  stream: string
  marks: Record<string, number>
}

interface XtermTerminal {
  cols: number
  rows: number
  buffer: Parameters<typeof terminalCaretSnapshot>[0]['buffer']
  write(data: Uint8Array, callback?: () => void): void
  dispose(): void
}

const require = createRequire(import.meta.url)
const { Terminal } = require('@xterm/xterm') as {
  Terminal: new (options: Record<string, unknown>) => XtermTerminal
}

function capture(name: string): Capture {
  return JSON.parse(readFileSync(join(import.meta.dirname, 'fixtures', 'composer', name), 'utf8'))
}

/** The screen a pane would show once it had parsed the stream up to `mark`. */
async function screenAt(fixture: Capture, mark: string) {
  const stream = Buffer.from(fixture.stream, 'base64')
  const end = fixture.marks[mark]
  assert.ok(end !== undefined, `the capture has no mark ${mark}`)
  const term = new Terminal({ cols: fixture.cols, rows: fixture.rows, allowProposedApi: true, scrollback: 1000 })
  await new Promise<void>(resolve => term.write(new Uint8Array(stream.subarray(0, end)), resolve))
  const snapshot = terminalCaretSnapshot(term)
  term.dispose()
  return snapshot
}

async function expectReading(
  fixture: Capture, mark: string, state: ComposerScreenState, chars = 0,
): Promise<void> {
  const reading = readComposerState(fixture.harness, await screenAt(fixture, mark))
  assert.deepEqual(reading, { state, chars }, `${fixture.harness} at ${mark}`)
}

const claude = capture('claude-2.1.302.json')
const codex = capture('codex-0.163.0.json')

test('claude: a composer showing only its dim hint reads as empty', async () => {
  await expectReading(claude, 'ready', 'empty')
  // The hint is still there for anyone to copy; the reader must not hand it out.
  assert.equal(readComposerDraft('claude', await screenAt(claude, 'ready')), '')
})

test('claude: typing, then deleting it all, reads as a draft and then as empty', async () => {
  await expectReading(claude, 'typed', 'draft', 'hello world'.length)
  await expectReading(claude, 'deleted', 'empty')
  // Backspace held past empty draws nothing at all, and the screen still says empty.
  assert.equal(claude.marks.extra_backspace, claude.marks.deleted)
  await expectReading(claude, 'extra_backspace', 'empty')
})

test('claude: the agents view is not this session’s composer', async () => {
  // `←` on the empty composer opened it; it draws its own composer, for a new
  // session, in the same frame. Reading it would mark this row with text that
  // is not in this session.
  await expectReading(claude, 'movement_on_empty', 'unreadable')
  await expectReading(claude, 'pasted', 'unreadable')
})

test('claude: after a full repaint the hint is undimmed, and reads as a placeholder', async () => {
  // Every frame after leaving the agents view draws `Try "…"` with no SGR at all.
  await expectReading(claude, 'double_esc', 'placeholder')
  await expectReading(claude, 'ctrl_u', 'placeholder')
  await expectReading(claude, 'idle1_end', 'placeholder')
  // Copy treats it as the empty composer it is.
  assert.equal(readComposerDraft('claude', await screenAt(claude, 'idle1_end')), '')
  // And typed text in that same undimmed rendering is a draft, not a placeholder.
  await expectReading(claude, 'up_arrow', 'draft', 1)
})

test('dim is read as the bit flag xterm returns, never as 1', () => {
  const cell = (dim: number) => ({
    getChars: () => 'x', getCode: () => 120, getWidth: () => 1,
    getBgColorMode: () => 0, getBgColor: () => 0, isDim: () => dim,
  })
  const term = {
    cols: 2, rows: 1,
    buffer: { active: {
      viewportY: 0, baseY: 0, cursorX: 0, cursorY: 0,
      getLine: () => ({ getCell: (column: number) => cell(column === 0 ? 0x8000000 : 0) }),
    } },
  }
  const snapshot = terminalCaretSnapshot(term)
  assert.equal(snapshot.lines[0].cells[0].dim, true)
  assert.equal(snapshot.lines[0].cells[1].dim, false)
})

test('an empty-looking claude composer with the caret moved on is holding something', async () => {
  // Claude does not draw trailing spaces, so a composer of only spaces looks empty;
  // the caret, which it parks at column 2 when the composer really is empty, is what
  // tells them apart.
  const snapshot = await screenAt(claude, 'deleted')
  assert.equal(readComposerState('claude', snapshot).state, 'empty')
  const moved = { ...snapshot, cursorX: snapshot.cursorX + 3 }
  assert.deepEqual(readComposerState('claude', moved), { state: 'draft', chars: 3 })
})

test('codex: its dim hint reads as empty, and a draft as a draft', async () => {
  await expectReading(codex, 'startup', 'empty')
  await expectReading(codex, 'typed', 'draft', 'hello world'.length)
  await expectReading(codex, 'deleted', 'empty')
  await expectReading(codex, 'extra_backspace', 'empty')
  const pasted = readComposerState('codex', await screenAt(codex, 'pasted'))
  assert.equal(pasted.state, 'draft')
  assert.ok(pasted.chars > 100)
})

// agy 1.5.13, captured 2026-11-21 under a real ConPTY at 140x45 (scrubbed: the account
// email, its plan name, and the capturing user's name, each at its own length so the
// marks stay valid). agy draws no mouse protocol, so a click is steered with arrow keys
// against its composer, and these are the screens that decide whether that is safe.
const agy = capture('agy-1.5.13.json')
const agyDialogs = capture('agy-1.5.13-dialogs.json')

test('agy: a click lands inside the composer and clamps after the draft', async () => {
  assert.equal(caretResolverForBackend('agy'), resolveAgyCaretTarget)
  const empty = await screenAt(agy, 'empty')
  assert.deepEqual(resolveAgyCaretTarget(empty, { column: 60, row: 8 }), {
    current: { column: 2, row: 8 },
    target: { column: 2, row: 8 },
    promptRow: 7, firstRow: 8, lastRow: 8, textStart: 2, textEnd: 140,
  })
  const single = await screenAt(agy, 'single')
  assert.deepEqual(resolveAgyCaretTarget(single, { column: 8, row: 8 })?.target, { column: 8, row: 8 })
  assert.deepEqual(resolveAgyCaretTarget(single, { column: 90, row: 8 })?.target, { column: 18, row: 8 })
  // The prompt and its gutter are not text.
  assert.deepEqual(resolveAgyCaretTarget(single, { column: 0, row: 8 })?.target, { column: 2, row: 8 })
  // Home put the caret at the start; the far end is still reachable.
  const home = await screenAt(agy, 'single_home')
  assert.deepEqual(resolveAgyCaretTarget(home, { column: 90, row: 8 }), {
    current: { column: 2, row: 8 },
    target: { column: 18, row: 8 },
    promptRow: 7, firstRow: 8, lastRow: 8, textStart: 2, textEnd: 140,
  })
})

test('agy: every row of a wrapped, multi-line draft is reachable, and nothing outside it', async () => {
  // agy word-wraps, so each row ends at its own last character rather than a column.
  const state = await screenAt(agy, 'wrapped_multiline')
  const resolved = resolveAgyCaretTarget(state, { column: 20, row: 9 })
  assert.deepEqual(resolved?.current, { column: 13, row: 10 })
  assert.deepEqual(resolved?.target, { column: 20, row: 9 })
  assert.equal(resolved?.lastRow, 10)
  assert.deepEqual(resolveAgyCaretTarget(state, { column: 120, row: 9 })?.target, { column: 53, row: 9 })
  assert.deepEqual(resolveAgyCaretTarget(state, { column: 139, row: 8 })?.target, { column: 133, row: 8 })
  for (const row of [7, 11, 12, 3]) {
    assert.equal(resolveAgyCaretTarget(state, { column: 10, row }), null, `row ${row}`)
  }
  const up = await screenAt(agy, 'wrapped_multiline_up')
  assert.deepEqual(resolveAgyCaretTarget(up, { column: 4, row: 10 })?.current, { column: 13, row: 9 })
})

test('agy: the composer stays steerable while a turn runs', async () => {
  const state = await screenAt(agy, 'working_draft')
  const resolved = resolveAgyCaretTarget(state, { column: 5, row: 24 })
  assert.deepEqual(resolved?.current, { column: 14, row: 24 })
  assert.deepEqual(resolved?.target, { column: 5, row: 24 })
  // The prompt echo above the spinner wears the same `>`, and is transcript.
  assert.equal(resolveAgyCaretTarget(state, { column: 5, row: 21 }), null)
})

test('agy: dialogs and pickers are refused, so an arrow never moves a selection', async () => {
  // The tool approval marks its options with the same `>` at column 0, hides the
  // caret, and draws no bottom rule.
  const approval = await screenAt(agy, 'approval')
  for (const row of [27, 28, 30, 16]) {
    assert.equal(resolveAgyCaretTarget(approval, { column: 5, row }), null, `approval row ${row}`)
  }
  // The folder-trust dialog draws no rules at all.
  for (const mark of ['trust_dialog', 'trust_dialog_down']) {
    const trust = await screenAt(agyDialogs, mark)
    assert.equal(resolveAgyCaretTarget(trust, { column: 5, row: 8 }), null, mark)
    assert.equal(resolveAgyCaretTarget(trust, { column: 5, row: 9 }), null, mark)
  }
  // `/model` keeps the composer drawn but parks the hidden caret in the picker, where
  // Left and Right change the effort level.
  for (const mark of ['model_picker', 'model_picker_down']) {
    const picker = await screenAt(agyDialogs, mark)
    assert.equal(resolveAgyCaretTarget(picker, { column: 2, row: 8 }), null, mark)
    assert.equal(resolveAgyCaretTarget(picker, { column: 5, row: 15 }), null, mark)
  }
  // The slash list draws below the bottom rule and leaves the caret in the draft, so
  // the draft row resolves and the list does not.
  const slash = await screenAt(agyDialogs, 'slash_popup')
  assert.deepEqual(resolveAgyCaretTarget(slash, { column: 2, row: 8 })?.target, { column: 2, row: 8 })
  assert.equal(resolveAgyCaretTarget(slash, { column: 5, row: 10 }), null)
  // And the composer is back once each dialog closes.
  for (const mark of ['after_trust', 'after_model']) {
    assert.ok(resolveAgyCaretTarget(await screenAt(agyDialogs, mark), cursorOf(await screenAt(agyDialogs, mark))), mark)
  }
})

test('agy: an anchored target follows the composer when the transcript grows', async () => {
  const typed = await screenAt(agyDialogs, 'typed')
  assert.deepEqual(
    resolveAnchoredCaretTarget(resolveAgyCaretTarget, typed, { column: 4, rowOffset: 1 })?.target,
    { column: 4, row: 11 },
  )
})

function cursorOf(snapshot: Awaited<ReturnType<typeof screenAt>>) {
  return { column: snapshot.cursorX, row: snapshot.baseY + snapshot.cursorY }
}

// Codex 0.178.0, captured 2026-12-18 under a real ConPTY, inline as mux launches it
// (scrubbed: the capturing user's name, at its own length so the marks stay valid). It
// replaced the blank rows around its composer with two rules, which is how every reader
// and the caret steering went blind on it at once. 46x40 is a phone's width; the dialogs
// are 100x30.
const codexRuled = capture('codex-0.178.0.json')
const codexDialogs = capture('codex-0.178.0-dialogs.json')

test('codex 0.178: the two-rule composer reads as empty, a draft, and a turn in progress', async () => {
  await expectReading(codexRuled, 'startup', 'empty')
  await expectReading(codexRuled, 'typed', 'draft', 'hello brave new world'.length)
  await expectReading(codexRuled, 'cleared', 'empty')
  await expectReading(codexRuled, 'wide', 'draft', '日本語 ok'.length)
  await expectReading(codexRuled, 'bang', 'draft', 'ping -n 4 127.0.0.1'.length)
  // The composer stays up, and stays readable, while a command runs.
  await expectReading(codexRuled, 'midturn', 'empty')
  assert.equal(readComposerDraft('codex', await screenAt(codexRuled, 'typed')), 'hello brave new world')
  assert.match(
    readComposerDraft('codex', await screenAt(codexRuled, 'multiline')) ?? '',
    /^hello brave new world\n\nsecond line\nthird line word/,
  )
})

test('codex 0.178: a click lands inside the composer and clamps after the draft', async () => {
  const empty = await screenAt(codexRuled, 'startup')
  assert.deepEqual(resolveCodexCaretTarget(empty, { column: 12, row: 28 }), {
    current: { column: 2, row: 28 },
    // The dim hint is not text, so there is nowhere past the start to go.
    target: { column: 2, row: 28 },
    promptRow: 27, firstRow: 28, lastRow: 28, textStart: 2, textEnd: 46,
  })
  const typed = await screenAt(codexRuled, 'typed')
  assert.deepEqual(resolveCodexCaretTarget(typed, { column: 9, row: 28 })?.target, { column: 9, row: 28 })
  assert.deepEqual(resolveCodexCaretTarget(typed, { column: 46, row: 28 })?.target, { column: 23, row: 28 })
  assert.deepEqual(resolveCodexCaretTarget(typed, { column: 0, row: 28 })?.target, { column: 2, row: 28 })
  // Trailing spaces are not drawn; the caret past them is where they are.
  const spaces = await screenAt(codexRuled, 'trailing_spaces')
  assert.deepEqual(resolveCodexCaretTarget(spaces, { column: 46, row: 28 })?.target, { column: 26, row: 28 })
  // The second half of a wide character is not a caret position.
  const wide = await screenAt(codexRuled, 'wide')
  assert.deepEqual(resolveCodexCaretTarget(wide, { column: 5, row: 28 })?.target, { column: 4, row: 28 })
})

test('codex 0.178: every row of a wrapped, multi-line draft is reachable, and nothing outside it', async () => {
  const state = await screenAt(codexRuled, 'multiline')
  const at = (column: number, row: number) => resolveCodexCaretTarget(state, { column, row })?.target
  assert.deepEqual(at(7, 28), { column: 7, row: 28 })
  assert.deepEqual(at(20, 29), { column: 2, row: 29 }, 'a blank line is a line')
  assert.deepEqual(at(46, 31), { column: 42, row: 31 }, 'a wrapped row ends at its last word')
  assert.deepEqual(at(8, 34), { column: 8, row: 34 })
  for (const row of [26, 27, 35, 36]) assert.equal(at(8, row), undefined, `row ${row}`)
})

test('codex 0.178: a row filled to the last writable column never targets past it', async () => {
  // The boundary after the last cell is the start of the next row, and the caret is never
  // reported there: steering at it would push arrow keys until the limit.
  const state = await screenAt(codexRuled, 'full_row_more')
  assert.deepEqual(resolveCodexCaretTarget(state, { column: 46, row: 28 })?.target, { column: 44, row: 28 })
  assert.deepEqual(resolveCodexCaretTarget(state, { column: 46, row: 29 })?.target, { column: 13, row: 29 })
})

test('codex 0.178: a draft taller than its box keeps the prompt on its first visible row', async () => {
  const state = await screenAt(codexRuled, 'tall')
  const resolved = resolveCodexCaretTarget(state, { column: 4, row: 27 })
  assert.deepEqual(resolved?.target, { column: 4, row: 27 })
  assert.equal(resolved?.firstRow, 27)
  assert.equal(resolved?.lastRow, 63)
})

test('codex 0.178: menus are refused, so a tap never moves a selection', async () => {
  for (const mark of ['permissions_picker', 'permissions_down', 'model_picker', 'effort_picker']) {
    const state = await screenAt(codexDialogs, mark)
    assert.equal(state.cursorHidden, true, mark)
    for (let row = state.baseY; row < state.baseY + state.rows; row += 1) {
      assert.equal(resolveCodexCaretTarget(state, { column: 5, row }), null, `${mark} row ${row}`)
    }
    await expectReading(codexDialogs, mark, 'unreadable')
  }
  // `permissions_down` is the one the older blank-row frame accepts as a draft: only the
  // hidden cursor refuses it.
  const down = await screenAt(codexDialogs, 'permissions_down')
  assert.ok(resolveCodexCaretTarget({ ...down, cursorHidden: false }, cursorOf(down)))
  for (const mark of ['permissions_closed', 'picker_closed', 'shortcuts', 'shortcuts_closed']) {
    await expectReading(codexDialogs, mark, 'empty')
  }
})

test('codex 0.178: a completion list leaves the draft steerable and is not part of it', async () => {
  await expectReading(codexDialogs, 'slash_popup', 'draft', '/permissions'.length)
  await expectReading(codexDialogs, 'file_popup', 'draft', '@read'.length)
  const slash = await screenAt(codexDialogs, 'slash_popup')
  // The list marks its selected row with the same `›`, above the top rule.
  assert.deepEqual(resolveCodexCaretTarget(slash, { column: 4, row: 16 })?.target, { column: 4, row: 16 })
  assert.equal(resolveCodexCaretTarget(slash, { column: 4, row: 14 }), null)
})

// Claude Code 2.1.353, captured 2026-12-19 under a real ConPTY (scrubbed: the capturing
// user's name and the plan name, each at its own length so the marks stay valid; the
// dialogs stream is cut before `/permissions`, `/config` and the agents view, which list
// the capturing machine's rules and sessions). It now draws inline by default and takes no
// mouse there, so a tap is steered with arrow keys, and these are the screens that decide
// whether that is safe. 46x40 is a phone's width; the dialogs and trust screens are 100x30.
const claude353 = capture('claude-2.1.353.json')
const claude353Wraps = capture('claude-2.1.353-wraps.json')
const claude353Dialogs = capture('claude-2.1.353-dialogs.json')
const claude353Approval = capture('claude-2.1.353-approval.json')
const claude353Trust = capture('claude-2.1.353-trust.json')

/** Every row of the screen, refused, whether or not the cursor is shown. */
function assertClaudeRefusesEveryRow(state: Awaited<ReturnType<typeof screenAt>>, label: string) {
  for (const cursorHidden of [state.cursorHidden, false]) {
    const shown = { ...state, cursorHidden }
    for (let row = state.baseY; row < state.baseY + state.rows; row += 1) {
      assert.equal(resolveClaudeCaretTarget(shown, { column: 5, row }), null, `${label} row ${row} hidden=${cursorHidden}`)
    }
  }
}

test('claude 2.1.353: takes no mouse inline, and its composer still reads', async () => {
  const stream = Buffer.from(claude353.stream, 'base64')
  for (const mode of ['1000', '1002', '1003', '1006', '1049']) {
    assert.equal(stream.includes(`\x1b[?${mode}h`), false, `?${mode}h`)
  }
  assert.equal(caretResolverForBackend('claude'), resolveClaudeCaretTarget)
  await expectReading(claude353, 'startup', 'empty')
  await expectReading(claude353, 'typed', 'draft', 'hello brave new world'.length)
  assert.equal(readComposerDraft('claude', await screenAt(claude353, 'typed')), 'hello brave new world')
  await expectReading(claude353, 'midturn_draft', 'draft', 'typed while running'.length)
})

test('claude 2.1.353: a tap lands inside the composer and clamps after the draft', async () => {
  const empty = await screenAt(claude353, 'startup')
  const emptyRow = cursorOf(empty).row
  assert.deepEqual(resolveClaudeCaretTarget(empty, { column: 20, row: emptyRow }), {
    current: { column: 2, row: emptyRow },
    // The dim hint is not text, so there is nowhere past the start to go.
    target: { column: 2, row: emptyRow },
    promptRow: emptyRow - 1, firstRow: emptyRow, lastRow: emptyRow, textStart: 2, textEnd: 44,
  })
  const typed = await screenAt(claude353, 'typed')
  const row = cursorOf(typed).row
  assert.deepEqual(resolveClaudeCaretTarget(typed, { column: 9, row })?.target, { column: 9, row })
  assert.deepEqual(resolveClaudeCaretTarget(typed, { column: 46, row })?.target, { column: 23, row })
  // The prompt and its gutter are not text.
  assert.deepEqual(resolveClaudeCaretTarget(typed, { column: 0, row })?.target, { column: 2, row })
  // Home puts the caret at the start; the far end is still reachable.
  const home = await screenAt(claude353, 'home')
  assert.deepEqual(resolveClaudeCaretTarget(home, { column: 46, row })?.target, { column: 23, row })
  // Trailing spaces are not drawn; the caret past them is where they are.
  const spaces = await screenAt(claude353, 'trailing_spaces')
  assert.deepEqual(resolveClaudeCaretTarget(spaces, { column: 46, row })?.target, { column: 26, row })
  // The second half of a wide character is not a caret position.
  const wide = await screenAt(claude353, 'wide')
  assert.deepEqual(resolveClaudeCaretTarget(wide, { column: 5, row })?.target, { column: 4, row })
  // A cleared composer is empty again, whichever way its hint is drawn.
  const cleared = await screenAt(claude353, 'cleared')
  assert.deepEqual(resolveClaudeCaretTarget(cleared, { column: 30, row })?.target, { column: 2, row })
})

test('claude 2.1.353: every row of a wrapped, multi-line draft is reachable, and nothing outside it', async () => {
  const state = await screenAt(claude353, 'multiline_b')
  const last = cursorOf(state).row
  const first = last - 4
  const at = (column: number, row: number) => resolveClaudeCaretTarget(state, { column, row })?.target
  assert.deepEqual(at(30, first), { column: 30, row: first })
  assert.deepEqual(at(46, first), { column: 41, row: first }, 'a word-wrapped row ends one past its last word')
  assert.deepEqual(at(46, first + 1), { column: 30, row: first + 1 })
  assert.deepEqual(at(20, first + 3), { column: 2, row: first + 3 }, 'a blank line is a line')
  assert.deepEqual(at(8, last), { column: 8, row: last })
  for (const row of [first - 1, last + 1, first - 5]) assert.equal(at(8, row), undefined, `row ${row}`)
  const tall = await screenAt(claude353, 'tall')
  const resolved = resolveClaudeCaretTarget(tall, { column: 4, row: cursorOf(tall).row - 14 })
  assert.deepEqual(resolved?.target, { column: 4, row: cursorOf(tall).row - 14 })
  assert.equal(resolved?.lastRow, cursorOf(tall).row)
})

test('claude 2.1.353: the targets a resolver picks at a wrap are the ones Claude reports', async () => {
  // A row one word fills to column cols-3 continues at the next row's start: from the
  // start of that next row Left lands at column 43, never at the boundary 44 after it.
  const hard = await screenAt(claude353Wraps, 'hard_wrap')
  const second = cursorOf(hard).row
  assert.deepEqual(cursorOf(await screenAt(claude353Wraps, 'hard_left11')), { column: 43, row: second - 1 })
  assert.deepEqual(resolveClaudeCaretTarget(hard, { column: 46, row: second - 1 })?.target, { column: 43, row: second - 1 })
  assert.deepEqual(resolveClaudeCaretTarget(hard, { column: 46, row: second })?.target, { column: 12, row: second })
  // The same row ending the draft does report the boundary, and the caret there is reachable.
  const full = await screenAt(claude353, 'full_row')
  assert.deepEqual(resolveClaudeCaretTarget(full, { column: 46, row: cursorOf(full).row })?.target, cursorOf(full))
  // A word-wrapped row: Left from the next row's start lands one past its last word.
  const word = await screenAt(claude353Wraps, 'word_wrap')
  const wordRow = cursorOf(word).row - 1
  assert.deepEqual(cursorOf(await screenAt(claude353Wraps, 'word_left4')), { column: 41, row: wordRow })
  assert.deepEqual(resolveClaudeCaretTarget(word, { column: 46, row: wordRow })?.target, { column: 41, row: wordRow })
})

test('claude 2.1.353: shell mode is steered, and is not read as an empty composer', async () => {
  const shell = await screenAt(claude353Wraps, 'shell_typed')
  const row = cursorOf(shell).row
  assert.deepEqual(resolveClaudeCaretTarget(shell, { column: 4, row })?.target, { column: 4, row })
  assert.deepEqual(cursorOf(await screenAt(claude353Wraps, 'shell_left2')), { column: 7, row })
  // Reading a shell-mode composer as empty would let a queued message run as a command.
  await expectReading(claude353Wraps, 'shell_mode', 'unreadable')
  await expectReading(claude353, 'bang', 'unreadable')
})

test('claude 2.1.353: the composer stays steerable while a turn runs', async () => {
  const state = await screenAt(claude353, 'midturn_draft')
  const row = cursorOf(state).row
  assert.deepEqual(resolveClaudeCaretTarget(state, { column: 5, row })?.target, { column: 5, row })
  // The prompt echo in the transcript wears the same glyph at column 0, outside the rules.
  for (let above = row - 2; above >= state.baseY; above -= 1) {
    assert.equal(resolveClaudeCaretTarget(state, { column: 5, row: above }), null, `row ${above}`)
  }
})

test('claude 2.1.353: dialogs and pickers are refused, so an arrow never moves a selection', async () => {
  // Folder trust: `❯` one column in, a rule above and none below, the cursor hidden.
  for (const mark of ['trust_dialog', 'trust_down', 'trust_up']) {
    const state = await screenAt(claude353Trust, mark)
    assert.equal(state.cursorHidden, true, mark)
    assertClaudeRefusesEveryRow(state, mark)
  }
  // Tool approval. With option 2 selected its amend field shows the cursor, and only the
  // missing bottom rule refuses it.
  for (const mark of ['approval', 'approval_up', 'approval_down']) {
    assertClaudeRefusesEveryRow(await screenAt(claude353Approval, mark), mark)
  }
  assert.equal((await screenAt(claude353Approval, 'approval_down')).cursorHidden, false)
  // `/model`, where Left and Right change the effort level.
  for (const mark of ['model_picker', 'model_down']) {
    const state = await screenAt(claude353Dialogs, mark)
    assert.equal(state.cursorHidden, true, mark)
    assertClaudeRefusesEveryRow(state, mark)
  }
  // The agents view draws a composer for a new session in the same frame.
  for (const mark of ['movement_on_empty', 'pasted']) {
    const state = await screenAt(claude, mark)
    assert.equal(resolveClaudeCaretTarget(state, cursorOf(state)), null, mark)
  }
  // And the composer is back once each closes.
  for (const [fixture, mark] of [
    [claude353Trust, 'composer'], [claude353Approval, 'after_approval'], [claude353Dialogs, 'model_closed'],
  ] as const) {
    const state = await screenAt(fixture, mark)
    assert.ok(resolveClaudeCaretTarget(state, cursorOf(state)), mark)
  }
})

test('claude 2.1.353: a completion list leaves the draft steerable and is not part of it', async () => {
  for (const mark of ['slash_popup', 'file_popup']) {
    const state = await screenAt(claude353Dialogs, mark)
    const row = cursorOf(state).row
    assert.deepEqual(resolveClaudeCaretTarget(state, { column: 4, row })?.target, { column: 4, row }, mark)
    for (let below = row + 2; below < state.baseY + state.rows; below += 1) {
      assert.equal(resolveClaudeCaretTarget(state, { column: 4, row: below }), null, `${mark} row ${below}`)
    }
  }
})

test('claude: an anchored target follows the composer when the transcript grows', async () => {
  const typed = await screenAt(claude353Approval, 'prompt_typed')
  const first = cursorOf(typed).row - 1
  assert.deepEqual(
    resolveAnchoredCaretTarget(resolveClaudeCaretTarget, typed, { column: 4, rowOffset: 2 })?.target,
    { column: 4, row: first + 1 },
  )
})

test('the blank-row composer of older Codex still resolves', async () => {
  const typed = await screenAt(codex, 'typed')
  assert.equal(typed.cursorHidden, false)
  const cursor = cursorOf(typed)
  assert.deepEqual(resolveCodexCaretTarget(typed, { column: 5, row: cursor.row })?.target, { column: 5, row: cursor.row })
})
