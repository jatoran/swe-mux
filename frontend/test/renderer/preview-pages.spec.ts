import { expect, test, type Page } from 'playwright/test'

// A Preview whose server an agent named pages for. A new pane opens on the newest one,
// a picker offers the rest, and a page named while the pane is showing something else is
// offered over the frame rather than followed - and never pushes the frame down.

const open = async (page: Page, width = 1100) => {
  await page.setViewportSize({ width, height: 700 })
  await page.goto('/preview-pane-harness.html?conflict=none&pages=1')
  await page.locator('.preview-pane').waitFor()
}

const frameSrc = (page: Page) => page.locator('.preview-frame iframe').getAttribute('src')

const box = async (page: Page, selector: string) => {
  const found = await page.locator(selector).boundingBox()
  expect(found, selector).not.toBeNull()
  return found!
}

test('a new pane opens on the page the agent named, not the server root', async ({ page }) => {
  await open(page)
  expect(await frameSrc(page)).toBe('/preview/bd9cd80852142644/marketing-funnel/')
  const picker = page.getByTestId('preview-pages')
  await expect(picker).toHaveValue('marketing-funnel/')
  await expect(picker.locator('option')).toHaveText(['/marketing-funnel/', '/k12/', '/'])
})

test('choosing a page from the picker moves the frame there', async ({ page }) => {
  await open(page)
  await page.getByTestId('preview-pages').selectOption('k12/')
  await expect.poll(() => frameSrc(page)).toBe('/preview/bd9cd80852142644/k12/')
  await page.getByTestId('preview-pages').selectOption('')
  await expect.poll(() => frameSrc(page)).toBe('/preview/bd9cd80852142644/')
})

test('a page named later is offered over the frame and opens only when asked', async ({ page }) => {
  await open(page)
  const before = await box(page, '.preview-frame')
  await expect(page.getByTestId('preview-announced')).toHaveCount(0)

  await page.evaluate(() => (window as unknown as { announce: (page: string) => void }).announce('mock/japan-top/'))
  const chip = page.getByTestId('preview-announced')
  await expect(chip).toBeVisible()
  await expect(chip).toContainText('/mock/japan-top/')
  // Offered, not followed, and the frame did not move to make room for it.
  expect(await frameSrc(page)).toBe('/preview/bd9cd80852142644/marketing-funnel/')
  const after = await box(page, '.preview-frame')
  expect(after.y).toBe(before.y)
  expect(after.height).toBe(before.height)
  const offered = await box(page, '[data-testid="preview-announced"]')
  expect(offered.y).toBeGreaterThanOrEqual(after.y)
  expect(offered.y + offered.height).toBeLessThanOrEqual(after.y + after.height + 1)

  await chip.getByRole('button', { name: 'Open' }).click()
  await expect.poll(() => frameSrc(page)).toBe('/preview/bd9cd80852142644/mock/japan-top/')
  await expect(chip).toHaveCount(0)
})

test('dismissing the offer keeps the page on screen', async ({ page }) => {
  await open(page)
  await page.evaluate(() => (window as unknown as { announce: (page: string) => void }).announce('other/'))
  const chip = page.getByTestId('preview-announced')
  await chip.getByRole('button', { name: 'Dismiss' }).click()
  await expect(chip).toHaveCount(0)
  expect(await frameSrc(page)).toBe('/preview/bd9cd80852142644/marketing-funnel/')
})

test('on a phone-width pane the picker and the offer stay inside the width', async ({ page }) => {
  await open(page, 390)
  await page.evaluate(() => (window as unknown as { announce: (page: string) => void }).announce('a/very/long/page/name/that/would/overflow/a/phone/index.html'))
  const pane = await box(page, '.preview-pane')
  for (const selector of ['[data-testid="preview-pages"]', '[data-testid="preview-announced"]']) {
    const found = await box(page, selector)
    expect(found.x, selector).toBeGreaterThanOrEqual(pane.x - 1)
    expect(found.x + found.width, selector).toBeLessThanOrEqual(pane.x + pane.width + 1)
  }
})
