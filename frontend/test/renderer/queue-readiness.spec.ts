import { expect, test, type Page } from 'playwright/test'

/**
 * Whether the Queue tab can say, continuously and without lag, that its target will not
 * take a message and why.
 *
 * The report this came from: a message armed at a session that read idle everywhere was
 * refused with `Not safe right now: terminal_input_after_completion`, after the operator
 * had typed something and then deleted it. A pane's screen reading of the empty composer
 * now clears that block (`composer_input.py`); what is left of the reason is the case no
 * pane has read, and that has to be sayable before the press.
 *
 * Three of the properties that make the fix honest exist only in a browser:
 *
 *  - the strip paints from the session row **before** the tab's own fetch resolves, which
 *    is the entire "no lag when I pull up that tab" claim;
 *  - the fetched target view then corrects it, by `observed_at` rather than by arrival;
 *  - a pushed update reaches it with no refetch, which is what the daemon's transient
 *    readiness stream buys.
 *
 * And one is about its shape: the strip is a single line, and what would clear a block is
 * said in a detail that opens over the list from the strip's mark. The second report was
 * that the paragraph was "too verbose" to sit above the list permanently.
 */

/** Open the strip's detail the way a mouse does, and hand back its locator. */
const openDetail = async (page: Page) => {
  await page.locator('.queue-readiness-info').hover()
  const detail = page.locator('.queue-readiness-detail')
  await expect(detail).toBeVisible()
  return detail
}

test('the strip paints from the row before the queue fetch resolves', async ({ page }) => {
  // The fetch is held open, so anything on screen came from the session row the pane was
  // handed — the copy the composition root already had in memory when the tab opened.
  await page.goto('/queue-readiness-harness.html?hold=1')
  await page.waitForSelector('.queue-readiness')

  const strip = page.locator('.queue-readiness')
  await expect(strip).toHaveClass(/queue-readiness-blocked/)
  await expect(page.locator('.queue-readiness-headline')).toHaveText('not deliverable')
  await expect(page.locator('.queue-readiness-summary'))
    .toHaveText(/typed in this terminal after its last turn ended/)

  // The half that answers the confusion, not just the half that names the check. It is
  // one hover away rather than permanently above the list.
  const detail = await openDetail(page)
  await expect(detail).toContainText('Open the session')
  await expect(detail).toContainText('next turn to end')

  // And the narration that makes the block stop looking like a bug: nothing appears to
  // be in the composer, and what clears the block is a pane confirming that.
  await expect(detail).toContainText('Nothing appears to be sitting in the composer')
})

test('the queue fetch corrects the row it painted from', async ({ page }) => {
  await page.goto('/queue-readiness-harness.html?hold=1')
  await page.waitForSelector('.queue-readiness')
  await expect(page.locator('.queue-readiness-summary'))
    .toHaveText(/typed in this terminal/)

  await page.evaluate(() => (window as unknown as { __releaseFetch: () => void }).__releaseFetch())
  // The target view's reading is stamped newer, so it wins — and it wins on the stamp,
  // not on having arrived second.
  await expect(page.locator('.queue-readiness-summary'))
    .toHaveText(/not showing the agent’s prompt/)
})

test('a pushed readiness update reaches the strip with no refetch', async ({ page }) => {
  await page.goto('/queue-readiness-harness.html?hold=1')
  await page.waitForSelector('.queue-readiness')

  const fetches: string[] = []
  page.on('request', request => { if (request.url().includes('/api/queue')) fetches.push(request.url()) })

  await page.evaluate(() => {
    const api = window as unknown as {
      __pushReadiness: (readiness: unknown) => void
      __readings: Record<string, unknown>
    }
    api.__pushReadiness(api.__readings.safe)
  })
  await expect(page.locator('.queue-readiness')).toHaveClass(/queue-readiness-safe/)
  await expect(page.locator('.queue-readiness-headline')).toHaveText('deliverable')
  // A safe target says so in one word and stops talking: no reason, and no mark offering
  // more, because there is nothing more.
  await expect(page.locator('.queue-readiness-summary')).toHaveCount(0)
  await expect(page.locator('.queue-readiness-info')).toHaveCount(0)
  expect(fetches).toEqual([])
})

test('an old reading says how old it is instead of passing as current', async ({ page }) => {
  // Load-bearing rather than decorative: `sessionSnapshots.ts` preserves the last known
  // readiness across raw PTY snapshots, so without this a verdict from a minute ago
  // renders identically to one from this second.
  await page.goto('/queue-readiness-harness.html?hold=1&row=stale')
  await page.waitForSelector('.queue-readiness')
  await expect(page.locator('.queue-readiness-age')).toHaveText(/4[5-9]s ago/)

  // A mid-turn block is not the end of the story for a message that asked to interject.
  await expect(await openDetail(page)).toContainText('can still be written into the running turn')
})

test('a protection is named before the press, and never disables the button', async ({ page }) => {
  await page.goto('/queue-readiness-harness.html?hold=1&row=protectedApproval')
  await page.waitForSelector('.queue-readiness')
  await expect(page.locator('.queue-readiness-summary')).toHaveText(/waiting on an approval prompt/)
  await expect(await openDetail(page)).toContainText('“Send now” will be refused')

  // Nothing here is allowed to take the operator's send away: the advisory can be stale,
  // and a stale false block with no way out is worse than a wrong label. There is no
  // message staged in this harness, so the assertion is that the strip owns the warning
  // and no disabled-send class appears with it.
  await expect(page.locator('.queue-send[disabled]')).toHaveCount(0)
})

test('a fresh reading shows no age at all', async ({ page }) => {
  await page.goto('/queue-readiness-harness.html?hold=1')
  await page.waitForSelector('.queue-readiness')
  await expect(page.locator('.queue-readiness-age')).toHaveCount(0)
})

test('the strip is one line whatever it has to say', async ({ page }) => {
  // The agent starting a turn used to grow this strip by a paragraph and push the whole
  // list down with it, several times a minute. Its height is now the same for a target
  // that is deliverable, one that is not, and one behind a protection.
  const heightOf = async (row: string) => {
    await page.goto(`/queue-readiness-harness.html?hold=1&row=${row}`)
    await page.waitForSelector('.queue-readiness')
    return (await page.locator('.queue-readiness').boundingBox())!.height
  }
  const safe = await heightOf('safe')
  expect(await heightOf('blocked')).toBe(safe)
  expect(await heightOf('stale')).toBe(safe)
  expect(await heightOf('protectedApproval')).toBe(safe)
})

test('the detail opens over the list, on hover and on a press, and moves nothing', async ({ page }) => {
  await page.goto('/queue-readiness-harness.html?hold=1')
  await page.waitForSelector('.queue-readiness')
  const list = page.locator('.queue-list')
  const before = (await list.boundingBox())!

  const detail = await openDetail(page)
  // Drawn over the list rather than above it: the list is exactly where it was.
  expect((await list.boundingBox())!.y).toBe(before.y)
  expect((await detail.boundingBox())!.y).toBeLessThan(before.y + before.height)
  // The line again, unclipped, so a reason too long for one line is readable somewhere.
  await expect(detail.locator('.queue-readiness-detail-lead'))
    .toContainText('typed in this terminal after its last turn ended')

  // The pointer can travel from the mark into what it opened without it closing.
  await detail.hover()
  await expect(detail).toBeVisible()
  // And leaving both closes it.
  await page.mouse.move(190, 600)
  await expect(detail).toHaveCount(0)

  // A press pins it, which is what a touch screen has instead of a hover...
  const mark = page.locator('.queue-readiness-info')
  await mark.click()
  await page.mouse.move(190, 600)
  await expect(detail).toBeVisible()
  await expect(mark).toHaveAttribute('aria-expanded', 'true')
  // ...and a press anywhere else is the way out.
  await page.mouse.click(190, 600)
  await expect(detail).toHaveCount(0)
  await expect(mark).toHaveAttribute('aria-expanded', 'false')
})

test('an agent that is still starting is named as that', async ({ page }) => {
  await page.goto('/queue-readiness-harness.html?hold=1&row=starting')
  await expect(page.locator('.queue-readiness-summary')).toHaveText(/still starting up/)
  await expect(await openDetail(page)).toContainText('clears by itself')
})

test('a message that arrived damaged is said before its row is unfolded', async ({ page }) => {
  await page.goto('/queue-readiness-harness.html?damaged=1')
  const heading = page.locator('.queue-done button')
  await expect(heading).toContainText('1 arrived damaged')
  const before = await heading.boundingBox()
  await heading.click()
  const rows = page.locator('.queue-item')
  await expect(rows).toHaveCount(2)
  await expect(rows.nth(0)).not.toContainText('arrived')
  await expect(rows.nth(1)).toContainText('arrived without its line breaks')
  // Every other sent row is struck out and dimmed, which would say this one does not matter.
  await expect(rows.nth(0)).toHaveCSS('opacity', '0.55')
  await expect(rows.nth(1)).toHaveCSS('opacity', '1')
  expect((await heading.boundingBox())?.height).toBe(before?.height)
})
