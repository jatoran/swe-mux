import { expect, test, type Page } from 'playwright/test'
import { touch } from './railTouch.ts'

/**
 * A Project's ended sessions roll up into one sidebar row, in the whole app.
 *
 * Which sessions the row holds and which ones a sweep takes are unit tested
 * (`endedSessions.test.ts`). What needs a running app is the row itself: that only its arrow
 * expands it, that its menu opens by right-click and by hold, that a sweep reaches other
 * Projects, and that the pane tree stops drawing the rows it stands for. `App` needs a daemon
 * to mount, so this ends sessions in the demo build's in-page one.
 */

const READY_TIMEOUT = 30_000

type Patch = { state: string; inactive?: boolean; state_since?: number }

const endSessions = (page: Page, patches: Record<string, Patch>): Promise<void> =>
  page.evaluate(async entries => {
    // Through a variable, so the typechecker does not try to resolve a dev-server URL.
    const url = '/src/demo/store.ts'
    const store = await import(url) as { apply: (mutation: unknown) => void }
    for (const [id, patch] of Object.entries(entries)) store.apply({ kind: 'session-patch', id, patch })
  }, patches)

const openDemo = async (page: Page): Promise<void> => {
  await page.addInitScript(() => { localStorage.setItem('swemux-demo-coach-v1', 'done') })
  await page.goto('/demo.html?deterministic=1&lang=en')
  await page.waitForSelector('[data-sidebar-session-id="s-claude"]', { state: 'attached', timeout: READY_TIMEOUT })
}

const projectOf = (page: Page, sessionId: string): Promise<string> =>
  page.locator(`[data-sidebar-session-id="${sessionId}"]`).first()
    .getAttribute('data-sidebar-project-id').then(id => id || '')

const rollup = (page: Page, projectId: string) => page.locator(`[data-ended-project-id="${projectId}"]`)
const sessionRow = (page: Page, id: string) => page.locator(`[data-sidebar-session-id="${id}"]`)
const menuRows = (page: Page) => page.locator('.context-menu .menu-row-label')

test.describe('desktop', () => {
  test.use({ viewport: { width: 1280, height: 900 } })

  test('ended sessions fold into one row that only its arrow opens', async ({ page }) => {
    await openDemo(page)
    const project = await projectOf(page, 's-shell')
    await expect(rollup(page, project)).toHaveCount(0)

    await endSessions(page, {
      's-shell': { state: 'exited', state_since: 10 },
      's-codex': { state: 'exited', inactive: true, state_since: 30 },
      's-rage': { state: 'crashed', state_since: 20 },
    })
    const row = rollup(page, project)
    await expect(row.locator('.ended-rollup-label')).toHaveText('Ended (3)')
    await expect(row.locator('.ended-rollup-crashed')).toHaveAttribute('aria-label', '1 of them crashed')
    for (const id of ['s-shell', 's-codex', 's-rage']) await expect(sessionRow(page, id)).toHaveCount(0)
    await expect(sessionRow(page, 's-claude')).toBeVisible()
    // Below every live row of its Project, and lined up with their names.
    const label = (await row.locator('.ended-rollup-label').boundingBox())!
    const live = (await sessionRow(page, 's-working').boundingBox())!
    const title = (await sessionRow(page, 's-working').locator('.session-copy').boundingBox())!
    expect(label.y).toBeGreaterThan(live.y + live.height - 1)
    expect(Math.abs(label.x - title.x)).toBeLessThan(1.5)

    // The body of the row is not a toggle.
    await row.locator('.ended-rollup-label').click()
    await expect(sessionRow(page, 's-codex')).toHaveCount(0)
    const arrow = row.locator('button.ended-rollup-toggle')
    await arrow.click()
    await expect(arrow).toHaveAttribute('aria-expanded', 'true')
    // Newest ending first.
    expect(await row.locator('[data-sidebar-session-id]').evaluateAll(items =>
      items.map(item => (item as HTMLElement).dataset.sidebarSessionId))).toEqual(['s-codex', 's-rage', 's-shell'])
    await arrow.click()
    await expect(sessionRow(page, 's-codex')).toHaveCount(0)
  })

  test('the folded row is highlighted while the pane on screen is one of its sessions', async ({ page }) => {
    await openDemo(page)
    const project = await projectOf(page, 's-shell')
    await sessionRow(page, 's-shell').click()
    await expect(sessionRow(page, 's-shell')).toHaveClass(/\bactive\b/)
    await endSessions(page, { 's-shell': { state: 'exited' } })
    const row = rollup(page, project)
    await expect(row.locator('.ended-rollup-label')).toHaveText('Ended (1)')
    await expect(row.locator('.ended-rollup-row')).toHaveClass(/\bactive\b/)
    // Its tab is untouched: the pane is how the session is read.
    await expect(page.locator('[data-reorder-id="s-shell"] .tab-main')).toHaveAttribute('aria-selected', 'true')
  })

  test('the menu clears this Project, stood-down sessions included', async ({ page }) => {
    await openDemo(page)
    const project = await projectOf(page, 's-shell')
    await endSessions(page, {
      's-shell': { state: 'exited' },
      's-codex': { state: 'exited', inactive: true },
    })
    const row = rollup(page, project)
    await row.locator('.ended-rollup-label').click({ button: 'right' })
    await expect(page.locator('.context-menu')).toHaveCount(1)
    // Nothing has ended anywhere else, so the wider sweep is not a different act.
    await expect(menuRows(page)).toHaveText(['Remove all 2 ended in this project'])
    await menuRows(page).first().click()
    await expect(page.locator('.context-menu')).toHaveCount(0)
    await expect(row).toHaveCount(0)
    await expect(page.locator('[data-reorder-id="s-shell"], [data-reorder-id="s-codex"]')).toHaveCount(0)
    await expect(sessionRow(page, 's-claude')).toBeVisible()
  })

  test('the menu clears every Project at once and leaves live sessions alone', async ({ page }) => {
    await openDemo(page)
    const one = await projectOf(page, 's-shell')
    const two = await projectOf(page, 's-garden')
    expect(one, 'the two sessions must be in different Projects').not.toBe(two)
    await endSessions(page, {
      's-shell': { state: 'exited' },
      's-codex': { state: 'exited' },
      's-garden': { state: 'exited' },
    })
    await rollup(page, two).locator('.ended-rollup-label').click({ button: 'right' })
    await expect(menuRows(page)).toHaveText([
      'Remove 1 ended in this project', 'Remove all 3 ended in 2 projects',
    ])
    // The menu paints before the effects that register Escape and move focus into it.
    await expect(page.locator('.context-menu button').first()).toBeFocused()
    await page.keyboard.press('Escape')
    await expect(page.locator('.context-menu')).toHaveCount(0)

    // The same two, from an ended session's own menu. A batch of one is its Remove row.
    await rollup(page, two).locator('button.ended-rollup-toggle').click()
    await sessionRow(page, 's-garden').click({ button: 'right' })
    await expect(menuRows(page).filter({ hasText: 'ended' })).toHaveText(['Remove all 3 ended in 2 projects'])
    await menuRows(page).filter({ hasText: 'in 2 projects' }).click()
    await expect(page.locator('.ended-rollup')).toHaveCount(0)
    for (const id of ['s-claude', 's-working', 's-vibe']) await expect(sessionRow(page, id)).toBeVisible()
  })

  test('filtering finds an ended session without unfolding anything for good', async ({ page }) => {
    await openDemo(page)
    const project = await projectOf(page, 's-shell')
    await endSessions(page, { 's-shell': { state: 'exited' }, 's-codex': { state: 'exited' } })
    await expect(rollup(page, project)).toBeVisible()
    await page.evaluate(() => window.dispatchEvent(new CustomEvent('mux:command', { detail: 'sidebar.search' })))
    const input = page.locator('.sidebar-search-input')
    await input.fill('shell')
    await expect(sessionRow(page, 's-shell')).toBeVisible()
    await expect(sessionRow(page, 's-codex')).toHaveCount(0)
    await input.fill('')
    await expect(sessionRow(page, 's-shell')).toHaveCount(0)
  })
})

test.describe('phone', () => {
  test.use({ hasTouch: true, isMobile: true, viewport: { width: 390, height: 844 } })

  test('a tap on the arrow expands, a tap on the row does not, and a hold opens the menu', async ({ page }) => {
    await openDemo(page)
    const project = await projectOf(page, 's-shell')
    await endSessions(page, { 's-shell': { state: 'exited' }, 's-codex': { state: 'exited' } })
    await page.locator('.mobile-nav-toggle').tap()
    const row = rollup(page, project)
    await expect(row).toBeVisible()
    const arrow = row.locator('button.ended-rollup-toggle')
    await row.locator('.ended-rollup-label').tap()
    await expect(sessionRow(page, 's-shell')).toHaveCount(0)
    await arrow.tap()
    await expect(sessionRow(page, 's-shell')).toBeVisible()
    await arrow.tap()
    await expect(sessionRow(page, 's-shell')).toHaveCount(0)

    // Held on the arrow itself, the hardest case: the lift must neither toggle it nor press
    // the menu row that opened under the finger.
    // Read the target after the taps. A visible drawer can still be sliding in
    // on its first paint, and a raw touch keeps the coordinates we hand it.
    const size = (await arrow.boundingBox())!
    expect(size.width).toBeGreaterThanOrEqual(40)
    expect(size.height).toBeGreaterThanOrEqual(43)
    const finger = await touch(page)
    await finger.down(size.x + size.width / 2, size.y + size.height / 2)
    await expect(menuRows(page)).toHaveText(['Remove all 2 ended in this project'])
    await finger.up()
    await page.waitForTimeout(150)
    await expect(menuRows(page)).toHaveCount(1)
    await expect(arrow).toHaveAttribute('aria-expanded', 'false')
    await menuRows(page).first().tap()
    await expect(row).toHaveCount(0)
  })
})
