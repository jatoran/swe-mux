import { expect, test, type Page } from 'playwright/test'

/**
 * The push scope rows on the session and Project context menus, in the real app.
 *
 * The rule those rows draw is unit-tested against the daemon's own table
 * (`pushScope.test.ts`), and the Settings half has its own spec. What is left is the part
 * with no unit seam: that the two menus actually carry the row, that it states the
 * *effective* state and where it comes from, that one press flips it and writes the
 * install-wide document, and that a session picks up its Project's choice. `App` needs a
 * daemon to mount, so this drives the demo build's app over its in-page daemon.
 */

const open = async (page: Page) => {
  await page.addInitScript(() => localStorage.setItem('swemux-demo-coach-v1', 'done'))
  await page.goto('/demo.html?deterministic=1&lang=en')
  await page.waitForSelector('.workspace', { timeout: 30000 })
}

const storedScope = (page: Page) => page.evaluate(async () => {
  const settings = await (await fetch('/api/settings')).json() as { profiles: Record<string, Record<string, unknown>> }
  return { desktop: settings.profiles.desktop?.pushScope ?? null, mobile: settings.profiles.mobile?.pushScope ?? null }
})

/** The first sidebar session and the Project row it sits under. */
const firstSession = async (page: Page) => {
  const row = page.locator('button[data-sidebar-session-id]').first()
  await expect(row).toBeVisible()
  const sessionId = await row.getAttribute('data-sidebar-session-id')
  const projectId = await row.getAttribute('data-sidebar-project-id')
  if (!sessionId || !projectId) throw new Error('the demo sidebar has no session row to point at')
  return { row, sessionId, projectId }
}

const pushRow = (page: Page) => page.locator('.context-menu [role="menuitemcheckbox"]')

test('a session row flips its own push alerts and says where the state comes from', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 900 })
  await open(page)
  const { row, sessionId } = await firstSession(page)

  await row.click({ button: 'right' })
  // An install that never chose a scope pushes for every session, and the row says so.
  await expect(pushRow(page)).toHaveText('Push alerts: on (every session)')
  await expect(pushRow(page)).toHaveAttribute('aria-checked', 'true')
  await pushRow(page).click()
  await expect(page.locator('.context-menu')).toHaveCount(0)

  await row.click({ button: 'right' })
  await expect(pushRow(page)).toHaveText('Push alerts: off for this session')
  await expect(pushRow(page)).toHaveAttribute('aria-checked', 'false')
  // One install-wide document, under the canonical profile whichever device pressed.
  expect(await storedScope(page)).toEqual({
    desktop: { mode: 'all', sessions: { [sessionId]: 'off' }, projects: {} },
    mobile: null,
  })

  // Pressing back to the inherited state removes the choice instead of pinning "on".
  await pushRow(page).click()
  await row.click({ button: 'right' })
  await expect(pushRow(page)).toHaveText('Push alerts: on (every session)')
  expect((await storedScope(page)).desktop).toEqual({ mode: 'all', sessions: {}, projects: {} })
})

test('a Project row sets what its sessions inherit, and a session can still choose for itself', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 900 })
  await open(page)
  const { row, sessionId, projectId } = await firstSession(page)
  const projectRow = page.locator(`section[data-reorder-id="${projectId}"] .project-row`)

  await projectRow.click({ button: 'right' })
  await expect(pushRow(page)).toHaveText('Push alerts: on (every session)')
  await pushRow(page).click()
  await expect(page.locator('.context-menu')).toHaveCount(0)

  // The session has no choice of its own, so it reports the Project's.
  await row.click({ button: 'right' })
  await expect(pushRow(page)).toHaveText('Push alerts: off (Project)')
  await pushRow(page).click()
  await expect(page.locator('.context-menu')).toHaveCount(0)

  // The session's choice left the Project's own untouched. Opened from the row's own
  // menu button, which also closes it again without pressing anything inside.
  const projectMenuButton = page.locator(`section[data-reorder-id="${projectId}"] .project-row-menu`)
  await projectMenuButton.click()
  await expect(pushRow(page)).toHaveText('Push alerts: off for this Project')
  await projectMenuButton.click()
  await expect(page.locator('.context-menu')).toHaveCount(0)

  await row.click({ button: 'right' })
  await expect(pushRow(page)).toHaveText('Push alerts: on for this session')
  expect((await storedScope(page)).desktop).toEqual({
    mode: 'all', sessions: { [sessionId]: 'on' }, projects: { [projectId]: 'off' },
  })
})

test('the phone reaches the same row from its Project menu', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  await open(page)
  // The toolbar title is the Project menu's trigger on touch layouts.
  await page.locator('.mobile-project-name').click()
  await expect(pushRow(page)).toHaveText('Push alerts: on (every session)')
  await pushRow(page).click()
  await page.locator('.mobile-project-name').click()
  await expect(pushRow(page)).toHaveText('Push alerts: off for this Project')
  // Its width is the menu's, not the viewport's: the label must not push the menu off screen.
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390)
})

test('the phone reaches a session\'s row by holding its tab', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  await open(page)
  // There is no right-click on a phone: a hold on the session's tab opens the same menu.
  const tab = page.locator('.mobile-unified-tab .tab-main[data-pane-kind="terminal"]').first()
  await expect(tab).toBeVisible()
  const box = await tab.boundingBox()
  if (!box) throw new Error('the mobile tab rail has no session tab to hold')
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2)
  await page.mouse.down()
  await expect(pushRow(page)).toHaveText(/^Push alerts: /, { timeout: 5000 })
  await page.mouse.up()
  // The session inherits the default until it or its Project is given a choice.
  await expect(pushRow(page)).toHaveText('Push alerts: on (every session)')
  await pushRow(page).click()
  const stored = (await storedScope(page)).desktop as { sessions: Record<string, string> }
  expect(Object.values(stored.sessions)).toEqual(['off'])
})
