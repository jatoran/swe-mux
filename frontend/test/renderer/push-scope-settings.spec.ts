import { expect, test } from 'playwright/test'

/**
 * The push scope's home in Settings, driven through the real panel.
 *
 * The scope is the one alert setting that is *not* per device class: a session is chosen
 * at the desk and the phone has to honour it. The panel around it is keyed to a
 * Desktop/Mobile switch, so the thing worth proving with the real component is that the
 * scope ignores that switch - one document, always written to the canonical profile -
 * and that the choices made from the session and Project menus are visible and
 * reversible from here. The rule itself is unit-tested against the daemon's own table
 * (`pushScope.test.ts`).
 */

type Page = import('playwright/test').Page

const DESKTOP = { width: 1280, height: 900 }

const scopeWrites = (page: Page) => page.evaluate(() => window.settingsCalls
  .filter(call => call.method === 'PUT' && call.path.startsWith('/api/settings/'))
  .map(call => ({ path: call.path, scope: (call.body as Record<string, unknown> | undefined)?.pushScope }))
  .filter(call => call.scope !== undefined))

async function openAlerts(page: Page, stored?: Record<string, unknown>) {
  await page.setViewportSize(DESKTOP)
  if (stored) {
    await page.addInitScript(
      value => sessionStorage.setItem('settings-harness-profiles', JSON.stringify(value)),
      stored,
    )
  }
  await page.goto('/settings-harness.html?section=alerts')
  await expect(page.locator('[data-setting="push_scope"]')).toBeVisible()
}

test('the default is every session, and changing it writes one install-wide document', async ({ page }) => {
  await openAlerts(page)
  const scope = page.locator('[data-setting="push_scope"]')
  const picker = scope.getByRole('button', { name: 'Which sessions send push alerts' })
  await expect(picker).toContainText('Every session')
  // Nothing has its own setting yet, so there is nothing to count or to reset.
  await expect(scope.getByRole('button', { name: 'Reset to the default' })).toHaveCount(0)

  // Select the *other* device profile first: everything else on this page now edits the
  // Mobile profile, and the scope must not follow it there.
  await page.locator('.settings-profile-switch button', { hasText: 'Mobile' }).click()
  await picker.click()
  await page.getByRole('option', { name: 'Only sessions and Projects I turn on', exact: true }).click()

  await expect(picker).toContainText('Only sessions and Projects I turn on')
  await expect(scope).toContainText('Nothing pushes until you turn it on')
  expect(await scopeWrites(page)).toEqual([
    { path: '/api/settings/desktop', scope: { mode: 'selected', sessions: {}, projects: {} } },
  ])
})

test('choices made from the menus are counted here and can be taken back at once', async ({ page }) => {
  await openAlerts(page, {
    desktop: { pushScope: { mode: 'selected', sessions: { s1: 'on', s2: 'off' }, projects: { p1: 'on' } } },
    mobile: {},
  })
  const scope = page.locator('[data-setting="push_scope"]')
  await expect(scope).toContainText('Sessions with their own setting: 2. Projects: 1.')

  await scope.getByRole('button', { name: 'Reset to the default' }).click()

  // The default the operator chose survives; only the per-session and per-Project
  // choices go, and the line that counted them goes with them.
  await expect(scope.getByRole('button', { name: 'Reset to the default' })).toHaveCount(0)
  expect(await scopeWrites(page)).toEqual([
    { path: '/api/settings/desktop', scope: { mode: 'selected', sessions: {}, projects: {} } },
  ])
})
