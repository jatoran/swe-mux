import { expect, test, type Page } from 'playwright/test'
import { harnessReady } from './harnessReady'

/**
 * One Ctrl+click on a terminal link opens it once (`src/terminalLinkPress.ts`).
 *
 * Claude Code's fullscreen renderer holds the mouse and opens a Ctrl+clicked URL itself,
 * and xterm reports a press to the application whether or not its own link handler also
 * acts on it. So the page opened twice: once from the pane, once from the CLI. Only a
 * real browser shows this, because it is two DOM listeners on nested elements both
 * answering one press.
 */

declare global {
  interface Window {
    __feed(text: string): void
    __inputs(): string[]
    __opened(): string[]
    __diagnostics(): string[]
    __screen(): string
  }
}

const ESC = String.fromCharCode(27)
const HOLD_MOUSE = `${ESC}[?1003h${ESC}[?1006h`
const osc8 = (uri: string, label: string) => `${ESC}]8;;${uri}${ESC}\\${label}${ESC}]8;;${ESC}\\`
const CONTENT = [
  '',
  'plain https://example.com/plain end',
  `label ${osc8('https://example.com/osc', 'hyperlabel')} end`,
  `file ${osc8('file:///C:/work/notes.txt', 'notesfile')} end`,
  'ordinary words',
].join('\r\n')

const open = async (page: Page, setup: string) => {
  await page.goto('/terminal-transport-harness.html')
  await harnessReady(page, '__feed', '__screen')
  await expect.poll(() => page.evaluate(() => window.__screen())).toContain('served by the daemon')
  await page.evaluate(text => window.__feed(text), setup + CONTENT)
  await expect.poll(() => page.evaluate(() => window.__screen())).toContain('ordinary words')
}

/** The centre of `text` as painted, wherever the DOM renderer split its spans. */
const centreOf = (page: Page, text: string) => page.evaluate(needle => {
  for (const row of document.querySelectorAll('.xterm-rows > div')) {
    const start = (row.textContent ?? '').indexOf(needle)
    if (start < 0) continue
    const walker = document.createTreeWalker(row, NodeFilter.SHOW_TEXT)
    const target = start + Math.floor(needle.length / 2)
    let seen = 0
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      const length = node.textContent?.length ?? 0
      if (target < seen + length) {
        const range = document.createRange()
        range.setStart(node, target - seen)
        range.setEnd(node, target - seen + 1)
        const box = range.getBoundingClientRect()
        return { x: box.left + box.width / 2, y: box.top + box.height / 2 }
      }
      seen += length
    }
  }
  throw new Error(`"${needle}" is not on the screen`)
}, text)

const click = async (page: Page, text: string, modifier?: 'Control') => {
  const at = await centreOf(page, text)
  await page.mouse.move(at.x - 2, at.y)
  await page.mouse.move(at.x, at.y)
  if (modifier) await page.keyboard.down(modifier)
  await page.mouse.down()
  await page.mouse.up()
  if (modifier) await page.keyboard.up(modifier)
}

const opened = (page: Page) => page.evaluate(() => window.__opened())

/** Button presses and releases the application was sent, without the hover reports. */
const buttonReports = async (page: Page) => {
  const sent = (await page.evaluate(() => window.__inputs())).join('')
  return sent.split(`${ESC}[<`).slice(1)
    .map(report => /^(\d+);\d+;\d+([Mm])/.exec(report))
    .filter(match => match !== null && (Number(match[1]) & 32) === 0)
    .map(match => `${match![1]}${match![2]}`)
}

for (const [kind, text, uri] of [
  ['a plain-text URL', 'https://example.com/plain', 'https://example.com/plain'],
  ['an OSC 8 hyperlink', 'hyperlabel', 'https://example.com/osc'],
] as const) {
  test(`Ctrl+click on ${kind} opens it once and never reaches an application holding the mouse`, async ({ page }) => {
    await open(page, HOLD_MOUSE)
    await click(page, text, 'Control')
    await expect.poll(() => opened(page)).toEqual([uri])
    // A press the application does get afterwards proves the one before it was withheld
    // rather than still on its way.
    await click(page, 'ordinary words')
    await expect.poll(() => buttonReports(page)).toEqual(['0M', '0m'])
    expect(await opened(page)).toEqual([uri])
    expect(await page.evaluate(() => window.__diagnostics())).toContain('terminal_link_press_withheld')
  })
}

test('a Ctrl+click the pane does not open still belongs to the application', async ({ page }) => {
  await open(page, HOLD_MOUSE)
  await click(page, 'ordinary words', 'Control')
  await expect.poll(() => buttonReports(page)).toEqual(['16M', '16m'])
  // xterm refuses non-HTTP hyperlinks, so a file link is the CLI's to open.
  await click(page, 'notesfile', 'Control')
  await expect.poll(() => buttonReports(page)).toEqual(['16M', '16m', '16M', '16m'])
  expect(await opened(page)).toEqual([])
})

test('an unmodified press on a link still reaches the application, which may be starting a drag', async ({ page }) => {
  await open(page, HOLD_MOUSE)
  await click(page, 'https://example.com/plain')
  await expect.poll(() => buttonReports(page)).toEqual(['0M', '0m'])
  expect(await opened(page)).toEqual(['https://example.com/plain'])
})

test('with no application holding the mouse a Ctrl+click opens the link and sends nothing', async ({ page }) => {
  await open(page, '')
  await click(page, 'https://example.com/plain', 'Control')
  await expect.poll(() => opened(page)).toEqual(['https://example.com/plain'])
  expect(await buttonReports(page)).toEqual([])
  expect(await page.evaluate(() => window.__diagnostics())).not.toContain('terminal_link_press_withheld')
})
