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
  caretResolverForBackend, resolveAgyCaretTarget, resolveAnchoredCaretTarget, resolveCodexCaretTarget,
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

test('the blank-row composer of older Codex still resolves', async () => {
  const typed = await screenAt(codex, 'typed')
  assert.equal(typed.cursorHidden, false)
  const cursor = cursorOf(typed)
  assert.deepEqual(resolveCodexCaretTarget(typed, { column: 5, row: cursor.row })?.target, { column: 5, row: cursor.row })
})
