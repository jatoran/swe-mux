import { expect, test } from 'playwright/test'

/**
 * Setting a saved account aside, where the accounts are listed (Settings → Accounts).
 *
 * An inactive account is not a removed one: it leaves the list of accounts in use for a
 * folded group under it, keeps its name, and comes back with one click. The live login
 * cannot be set aside at all, and the control says so instead of failing.
 */
test('an account is set inactive, folded under the ones in use, and restored', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 900 })
  await page.goto('/settings-harness.html')
  await page.getByRole('tab', { name: 'Accounts', exact: true }).click()

  const claude = page.locator('.account-provider-settings').first()
  const inUse = claude.locator(':scope > .account-list > article')
  const folded = claude.locator('.account-inactive-group')
  await expect(inUse).toHaveCount(2)
  await expect(folded).toHaveCount(0)

  // The live login is in use by definition; the daemon would refuse it, so the control
  // is disabled and carries the reason.
  const liveRow = inUse.filter({ hasText: '◆ active' })
  await expect(liveRow.getByRole('button', { name: 'set inactive' })).toBeDisabled()
  await expect(liveRow.getByRole('button', { name: 'set inactive' })).toHaveAttribute('title', /live login/)

  const homeRow = inUse.filter({ hasText: 'home@example.com' })
  await homeRow.getByRole('textbox').fill('Personal')
  await homeRow.getByRole('textbox').press('Enter')
  await expect(homeRow.getByRole('textbox')).toHaveValue('Personal')
  await homeRow.getByRole('button', { name: 'set inactive' }).click()

  // Only the one field travels, so the name it was just given is not cleared with it.
  await expect.poll(() => page.evaluate(() => window.settingsCalls.filter(call => call.method === 'PATCH').slice(-1)[0]))
    .toMatchObject({ path: '/api/provider-accounts/claude/claude-home', body: { inactive: true } })
  await expect(inUse).toHaveCount(1)
  await expect(folded.locator('summary')).toHaveText('1 inactive account')
  // Folded: the row exists and is not drawn until the group is opened.
  const setAside = folded.locator('article')
  await expect(setAside).toBeHidden()
  await folded.locator('summary').click()
  await expect(setAside).toBeVisible()
  await expect(setAside).toContainText('○ inactive')
  await expect(setAside).toContainText('not polled')
  await expect(setAside.getByRole('textbox')).toHaveValue('Personal')
  // It keeps the two things that still apply to it and loses the ones that do not.
  await expect(setAside.getByRole('button')).toHaveText(['restore', 'remove'])

  await setAside.getByRole('button', { name: 'restore' }).click()
  await expect.poll(() => page.evaluate(() => window.settingsCalls.filter(call => call.method === 'PATCH').slice(-1)[0]?.body))
    .toEqual({ inactive: false })
  await expect(inUse).toHaveCount(2)
  await expect(folded).toHaveCount(0)
  await expect(inUse.filter({ hasText: 'home@example.com' }).getByRole('textbox')).toHaveValue('Personal')
})

test('remove says what it takes and what it leaves before it is confirmed', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 900 })
  await page.goto('/settings-harness.html')
  await page.getByRole('tab', { name: 'Accounts', exact: true }).click()

  const remove = page.locator('.account-provider-settings').first()
    .locator(':scope > .account-list > article').filter({ hasText: 'home@example.com' })
    .getByRole('button', { name: 'remove' })
  await expect(remove).toHaveAttribute('title', /Conversations, sessions, transcripts and usage are never touched/)
  await expect(remove).toHaveAttribute('title', /quota history it recorded stays on file/)
})
