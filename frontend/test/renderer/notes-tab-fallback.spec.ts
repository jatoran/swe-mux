import { expect, test, type Page } from 'playwright/test'

/**
 * The Notes body resolves a missing or stale remembered note by itself, and it must only
 * remember the result.
 *
 * That body stays mounted and hidden behind whichever drawer tab is showing, and its
 * collection loads about 100 ms after the drawer opens. When the resolution went through
 * the open callbacks it selected the Notes tab from behind, taking the drawer away from a
 * tab something else had just opened on purpose: Resume later's Schedule draft, a prompt
 * template's fields in Actions (measured 2026-12-06 on a fresh browser).
 */

type NotesCall = { kind: string; args: unknown[] }

const recorded = (page: Page) =>
  page.evaluate(() => (window as unknown as { __notesCalls: NotesCall[] }).__notesCalls)

async function settled(page: Page): Promise<NotesCall[]> {
  await expect.poll(async () => (await recorded(page)).length).toBeGreaterThan(0)
  // A quiet window before the negative half of the assertion: the remembered selection
  // feeds back into the tab, and nothing further may be called because of it.
  await page.waitForTimeout(400)
  return recorded(page)
}

test('a missing selection is remembered as the first note, never opened', async ({ page }) => {
  await page.goto('/notes-tab-harness.html?selected=none')
  await expect(page.locator('.notes-subtabs > button')).toHaveCount(9)
  expect(await settled(page)).toEqual([
    { kind: 'remember', args: ['p1', 'note:note-1', 'Working note number 1'] },
  ])
})

test('with no notes the remembered fallback is Scratchpad, never opened', async ({ page }) => {
  await page.goto('/notes-tab-harness.html?selected=none&notes=none')
  expect(await settled(page)).toEqual([
    { kind: 'remember', args: ['p1', 'global-note:scratchpad', null] },
  ])
})

test('a valid selection is left alone', async ({ page }) => {
  await page.goto('/notes-tab-harness.html')
  await expect(page.locator('.notes-subtabs > button')).toHaveCount(9)
  await page.waitForTimeout(400)
  expect(await recorded(page)).toEqual([])
})
