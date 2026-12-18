import { expect, test, type Page } from 'playwright/test'

/**
 * Closing the focused session goes back to the one focused before it, in the whole app.
 *
 * The choice itself is unit tested (`sessionKills.test.ts`). What only a running app shows
 * is that nothing undoes it: the daemon takes seconds to end a session, its layout names
 * the closed tab as the showing one until it has, and every refresh in that window rebuilds
 * the pane from that layout. Here the DELETE is held open so the refresh lands inside it.
 */

const AGENTS = '[data-pane-stack-id="stack-agents"]'
const READY_TIMEOUT = 30_000

type CloseProbe = { deletes: number; projectReads: number; release: () => void }

const probe = (page: Page): Promise<Omit<CloseProbe, 'release'>> => page.evaluate(() => {
  const held = (window as unknown as { __closeProbe: CloseProbe }).__closeProbe
  return { deletes: held.deletes, projectReads: held.projectReads }
})

const openDemo = async (page: Page): Promise<void> => {
  await page.addInitScript(() => { localStorage.setItem('swemux-demo-coach-v1', 'done') })
  await page.setViewportSize({ width: 1280, height: 800 })
  await page.goto('/demo.html?deterministic=1')
  await page.waitForSelector(`${AGENTS} [data-reorder-id="s-claude"]`, { timeout: READY_TIMEOUT })
  // Wrapped after the app's own fake daemon is installed, so every request still reaches it.
  await page.evaluate(() => {
    const daemon = window.fetch
    let release = () => {}
    const settled = new Promise<void>(resolve => { release = resolve })
    const held: CloseProbe = { deletes: 0, projectReads: 0, release }
    ;(window as unknown as { __closeProbe: CloseProbe }).__closeProbe = held
    window.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = new URL(input instanceof Request ? input.url : String(input), location.href).pathname
      if (init?.method === 'DELETE' && path.startsWith('/api/sessions/')) {
        held.deletes += 1
        await settled
      }
      const response = await daemon(input, init)
      if (path === '/api/projects') held.projectReads += 1
      return response
    }) as typeof fetch
  })
}

const tab = (page: Page, id: string) => page.locator(`${AGENTS} [data-reorder-id="${id}"]`)
const focusTab = (page: Page, id: string) => tab(page, id).locator('.tab-main').click()

const expectShowing = async (page: Page, id: string): Promise<void> => {
  await expect(page.locator(`${AGENTS} .tab-main[aria-selected="true"]`)).toHaveCount(1)
  await expect(tab(page, id).locator('.tab-main')).toHaveAttribute('aria-selected', 'true')
}

const closeTab = async (page: Page, id: string): Promise<void> => {
  // Two presses: a live session asks once before it is ended.
  await tab(page, id).locator('.tab-close').click()
  await tab(page, id).locator('.tab-close').click()
  await expect(tab(page, id)).toHaveCount(0)
}

/** One fleet read, the way returning to the window causes one, seen through to its answer. */
const refresh = async (page: Page): Promise<void> => {
  const before = (await probe(page)).projectReads
  await page.evaluate(() => { document.dispatchEvent(new Event('visibilitychange')) })
  await expect.poll(async () => (await probe(page)).projectReads).toBeGreaterThan(before)
  await page.waitForTimeout(250)
}

test('closing a session returns to the previous one, and a refresh mid-close does not undo it', async ({ page }) => {
  await openDemo(page)
  await focusTab(page, 's-working')
  await expectShowing(page, 's-working')
  await focusTab(page, 's-shell')
  await expectShowing(page, 's-shell')

  await closeTab(page, 's-shell')
  await expectShowing(page, 's-working')

  // The daemon still holds the session, and still says its tab is the one showing.
  await refresh(page)
  expect((await probe(page)).deletes).toBe(1)
  await expectShowing(page, 's-working')

  // And the layout the settled close writes back is the one on screen.
  await page.evaluate(() => { (window as unknown as { __closeProbe: CloseProbe }).__closeProbe.release() })
  await refresh(page)
  await expectShowing(page, 's-working')
})

test('the session focused before a reload is still where a close returns to', async ({ page }) => {
  await openDemo(page)
  await focusTab(page, 's-working')
  await expectShowing(page, 's-working')
  await focusTab(page, 's-codex')
  await expectShowing(page, 's-codex')

  // The fake daemon starts over on a reload and opens on its first tab, so going back to
  // s-codex is what makes it the one being closed. s-claude is then the most recent before
  // it, and s-working is behind that only because the history outlived the page.
  await openDemo(page)
  await focusTab(page, 's-codex')
  await expectShowing(page, 's-codex')
  const history = await page.evaluate(() => localStorage.getItem('mux.session-focus.v1') || '')
  expect(Object.values(JSON.parse(history) as Record<string, string[]>).some(ids =>
    ids[0] === 's-codex' && ids.includes('s-working'))).toBe(true)
})
