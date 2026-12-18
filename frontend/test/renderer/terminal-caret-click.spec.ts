import { expect, test, type Page } from 'playwright/test'
import { harnessReady } from './harnessReady'

/**
 * A click in a Codex composer moves its caret (`src/terminalCaretPlacement.ts`).
 *
 * Codex runs inline and takes no mouse, so the pane finds the composer on screen and sends
 * arrow keys. The composer's shape is pinned against real captures in
 * `composerCaptures.test.ts`; this is the rest of the path, which only a browser has: a
 * real click, the cell it lands on, the keys that leave, and the report when the screen
 * holds no composer the pane knows.
 */

declare global {
  interface Window {
    __feed(text: string): void
    __inputs(): string[]
    __diagnostics(): string[]
    __screen(): string
  }
}

const ESC = String.fromCharCode(27)
const LEFT = `${ESC}[D`
const CLEAR = `${ESC}[2J${ESC}[H`
const UNREAD = 'terminal_caret_composer_unread'

const open = async (page: Page) => {
  await page.goto('/terminal-transport-harness.html?backend=codex')
  await harnessReady(page, '__feed', '__screen')
  await expect.poll(() => page.evaluate(() => window.__screen())).toContain('served by the daemon')
}

const cols = (page: Page) => page.evaluate(() => {
  const row = document.querySelector('.xterm-rows > div')!
  const probe = document.createElement('canvas').getContext('2d')!
  const style = getComputedStyle(row)
  probe.font = `${style.fontSize} ${style.fontFamily}`
  return Math.round(row.getBoundingClientRect().width / probe.measureText('─').width)
})

/** Draw Codex 0.178's composer holding `draft`, caret after it, and wait for it. */
const drawComposer = async (page: Page, draft: string, prompt = '›') => {
  const width = await cols(page)
  const rule = '─'.repeat(width)
  await page.evaluate(text => window.__feed(text),
    `${CLEAR}transcript\r\n${rule}\r\n${prompt} ${draft}\r\n${rule}\r\n  status${ESC}[3;${draft.length + 3}H`)
  await expect.poll(() => page.evaluate(() => window.__screen())).toContain('status')
}

/** Click the left edge of the `offset`th character of `text` as painted. */
const clickCharacter = async (page: Page, text: string, offset: number) => {
  const at = await page.evaluate(([needle, index]) => {
    for (const row of document.querySelectorAll('.xterm-rows > div')) {
      const start = (row.textContent ?? '').indexOf(needle as string)
      if (start < 0) continue
      const walker = document.createTreeWalker(row, NodeFilter.SHOW_TEXT)
      const target = start + (index as number)
      let seen = 0
      for (let node = walker.nextNode(); node; node = walker.nextNode()) {
        const length = node.textContent?.length ?? 0
        if (target < seen + length) {
          const range = document.createRange()
          range.setStart(node, target - seen)
          range.setEnd(node, target - seen + 1)
          const box = range.getBoundingClientRect()
          return { x: box.left + box.width * 0.2, y: box.top + box.height / 2 }
        }
        seen += length
      }
    }
    throw new Error(`"${needle}" is not on the screen`)
  }, [text, offset] as const)
  await page.mouse.click(at.x, at.y)
}

const sent = async (page: Page) => (await page.evaluate(() => window.__inputs())).join('')
const diagnostics = (page: Page) => page.evaluate(() => window.__diagnostics())

test('a click in the composer steers the caret with arrow keys, and stops when it arrives', async ({ page }) => {
  await open(page)
  await drawComposer(page, 'hello brave new world')
  await clickCharacter(page, 'hello brave', 6)
  // The first batch is half the distance (21 to 6), so an overshoot never oscillates.
  await expect.poll(() => sent(page)).toBe(LEFT.repeat(7))
  // Codex answers by moving its cursor; arriving ends it, with nothing more sent.
  await page.evaluate(text => window.__feed(text), `${ESC}[3;9H`)
  await page.waitForTimeout(300)
  expect(await sent(page)).toBe(LEFT.repeat(7))
  expect(await diagnostics(page)).not.toContain(UNREAD)
})

test('a click while a menu hides the cursor sends nothing', async ({ page }) => {
  await open(page)
  await drawComposer(page, 'hello brave new world')
  await page.evaluate(text => window.__feed(text), `${ESC}[?25l`)
  await clickCharacter(page, 'hello brave', 6)
  await expect.poll(() => diagnostics(page)).toContain(UNREAD)
  expect(await sent(page)).toBe('')
})

test('a click on a composer the pane does not recognise is reported, not dropped', async ({ page }) => {
  await open(page)
  await drawComposer(page, 'hello brave new world', '?')
  await clickCharacter(page, 'hello brave', 6)
  await expect.poll(() => diagnostics(page)).toContain(UNREAD)
  expect(await sent(page)).toBe('')
})
