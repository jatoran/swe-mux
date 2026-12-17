import { expect, test, type Page } from 'playwright/test'

/**
 * Sending from the Queue tab, in one press, and what the tab does when the daemon says no.
 *
 * The report this came from: pressing Send on a queued message added "a little error
 * message up top", turned the button into `Send anyway`, and only the second press sent
 * it - and "that error message makes the queued message shift down". Two things, and
 * neither is visible to a source-shape assertion: how many requests one press makes and
 * what they carry, and whether anything on screen moves when the tab has something to say.
 *
 * The harness reproduces the daemon's two refusals with their codes, so "it sent" and "it
 * was refused" are the stub's answers to the request the real client made.
 */

const sendsOf = (page: Page) =>
  page.evaluate(() => (window as unknown as { __sends: () => { body: string; confirm: boolean }[] }).__sends())

const statesOf = (page: Page) =>
  page.evaluate(() => (window as unknown as { __rows: () => { state: string }[] }).__rows().map(row => row.state))

const HEAD = 'Rerun the failing gate and tell me which step went red.'

test('one press sends into a target that reads not deliverable', async ({ page }) => {
  await page.goto('/queue-draft-harness.html?seed=demo&ready=blocked&width=380')
  await page.waitForSelector('.queue-item')
  // The verdict is on screen before the press, which is what makes one press enough.
  await expect(page.locator('.queue-readiness-headline')).toHaveText('not deliverable')
  const send = page.locator('.queue-send')
  await expect(send).toHaveCount(1)
  await expect(send).toHaveText('Send now')
  // And the button itself says what the press will do.
  await expect(send).toHaveClass(/queue-send-override/)
  await expect(send).toHaveAttribute('title', /Sends anyway: this agent is mid-turn/)

  await send.click()

  // One request, carrying the override - not an ask followed by a confirmation.
  await expect.poll(() => sendsOf(page)).toEqual([{ body: HEAD, confirm: true }])
  await expect.poll(async () => (await statesOf(page))[0]).toBe('sent')
  await expect(page.getByRole('button', { name: 'Send anyway' })).toHaveCount(0)
  await expect(page.locator('.queue-notice')).toHaveCount(0)
})

test('a deliverable target is one press too, and draws the plain button', async ({ page }) => {
  await page.goto('/queue-draft-harness.html?seed=demo&ready=safe&width=380')
  await page.waitForSelector('.queue-item')
  const send = page.locator('.queue-send')
  await expect(send).not.toHaveClass(/queue-send-(override|refused)/)
  await send.click()
  await expect.poll(async () => (await statesOf(page))[0]).toBe('sent')
  expect(await sendsOf(page)).toHaveLength(1)
})

test('a send in flight says so on the button it was pressed on', async ({ page }) => {
  // A delivery pastes, waits for the CLI to take it, and presses Enter; for a second or
  // two the only evidence the press registered used to be a greyed-out row.
  await page.goto('/queue-draft-harness.html?seed=demo&ready=safe&width=380&sendDelay=1500')
  await page.waitForSelector('.queue-item')
  const send = page.locator('.queue-send')
  await send.click()
  await expect(send).toHaveText('Sending…')
  await expect(send).toBeDisabled()
  await expect.poll(async () => (await statesOf(page))[0], { timeout: 5000 }).toBe('sent')
})

test('a refusal is said over the foot of the pane and moves no row', async ({ page }) => {
  await page.goto('/queue-draft-harness.html?seed=demo&ready=protected&width=380')
  await page.waitForSelector('.queue-item')
  const send = page.locator('.queue-send')
  // Named before the press: dashed, and never disabled, because the verdict drawn here
  // is advisory and the daemon's at the press is the one that acts.
  await expect(send).toHaveClass(/queue-send-refused/)
  await expect(send).toBeEnabled()

  const tops = () => page.locator('.queue-item').evaluateAll(
    items => items.map(item => Math.round(item.getBoundingClientRect().top)),
  )
  const listTop = async () => Math.round((await page.locator('.queue-list').boundingBox())!.y)
  const before = { items: await tops(), list: await listTop() }

  await send.click()

  const notice = page.locator('.queue-notice')
  await expect(notice).toBeVisible()
  await expect(notice).toHaveAttribute('role', 'alert')
  await expect(notice).toContainText('Not sent: this agent is waiting on an approval prompt')
  await expect(notice).toContainText('Nothing overrides this one')
  // The whole point: the list, and every row in it, is exactly where it was.
  expect(await listTop()).toBe(before.list)
  expect(await tops()).toEqual(before.items)
  expect(await notice.evaluate(el => getComputedStyle(el).position)).toBe('absolute')

  // The standing fact is on the row, where it stays after the notice has gone.
  await expect(page.locator('.queue-item').first().locator('.queue-state')).toHaveText('blocked')
  expect((await statesOf(page))[0]).toBe('blocked')
  // One press was one request; there is no second step to offer.
  expect(await sendsOf(page)).toHaveLength(1)
  await expect(page.getByRole('button', { name: 'Send anyway' })).toHaveCount(0)

  // Dismissing it moves nothing either.
  await notice.getByRole('button', { name: 'Dismiss' }).click()
  await expect(notice).toHaveCount(0)
  expect(await tops()).toEqual(before.items)
})

test('a notice leaves by itself, and waits while the pointer rests on it', async ({ page }) => {
  await page.clock.install()
  await page.goto('/queue-draft-harness.html?seed=demo&ready=protected&width=380')
  await page.waitForSelector('.queue-item')
  await page.locator('.queue-send').click()
  const notice = page.locator('.queue-notice')
  await expect(notice).toBeVisible()

  // `runFor` rather than `fastForward` throughout: a jump fires every due timer at the
  // destination in creation order, which runs the dismissal ahead of the frame that
  // registered the hover - an ordering no real clock can produce.
  // Held for as long as it is being read...
  await notice.hover()
  await page.clock.runFor(20_000)
  await expect(notice).toBeVisible()
  // ...and gone a few seconds after it is not.
  await page.mouse.move(190, 300)
  await page.clock.runFor(9_000)
  await expect(notice).toHaveCount(0)
})

test('the notice clears the compose control instead of covering it', async ({ page }) => {
  // On a queue long enough to scroll, the compose row is pinned to the foot of the pane -
  // which is exactly where a notice anchored to the foot would land.
  await page.setViewportSize({ width: 1280, height: 420 })
  await page.goto('/queue-draft-harness.html?seed=demo&ready=protected&width=380')
  await page.waitForSelector('.queue-item')
  await page.locator('.queue-send').click()
  const notice = (await page.locator('.queue-notice').boundingBox())!
  const compose = (await page.locator('.queue-new').boundingBox())!
  expect(notice.y + notice.height).toBeLessThanOrEqual(compose.y + 1)
})

test('rows wear their state on the leading edge, and their marks without boxes', async ({ page }) => {
  await page.goto('/queue-draft-harness.html?seed=demo&ready=safe&width=380')
  await page.waitForSelector('.queue-item')
  const shadowOf = (state: string) =>
    page.locator(`.queue-item-${state}`).first().evaluate(el => getComputedStyle(el).boxShadow)
  // An armed row is marked, a draft is not: the queue reads without reading each chip.
  expect(await shadowOf('armed')).toContain('inset')
  expect(await shadowOf('draft')).toBe('none')

  // The four marks are ink until one is pointed at; the two worded acts keep their boxes.
  const row = page.locator('.queue-item').first()
  const borderOf = (locator: ReturnType<Page['locator']>) =>
    locator.evaluate(el => getComputedStyle(el).borderTopColor)
  const transparent = 'rgba(0, 0, 0, 0)'
  expect(await borderOf(row.getByRole('button', { name: 'Edit this message' }))).toBe(transparent)
  expect(await borderOf(row.getByRole('button', { name: 'Copy this message' }))).toBe(transparent)
  expect(await borderOf(row.getByRole('button', { name: 'Delete this message' }))).toBe(transparent)
  expect(await borderOf(row.locator('.queue-send'))).not.toBe(transparent)
  expect(await borderOf(row.getByRole('button', { name: 'Unarm' }))).not.toBe(transparent)
  // The hit area did not shrink with the ink.
  const mark = (await row.getByRole('button', { name: 'Delete this message' }).boundingBox())!
  expect(mark.width).toBeGreaterThanOrEqual(26)
  expect(mark.height).toBeGreaterThanOrEqual(26)
})

// ------------------------------------------------------------------- send all

const batchesOf = (page: Page) =>
  page.evaluate(() => (window as unknown as { __batches: () => { bodies: string[]; confirm: boolean }[] }).__batches())

const WAITING = [
  HEAD,
  'Then land the branch if it is green.',
  '[mux] from planner\nThe schema migration is merged; rebase before you touch sqlite.py.',
  'Write the changelog entry.',
  'Stop and summarise what you have so far.',
]

test('send all puts everything waiting into one request, in order', async ({ page }) => {
  await page.goto('/queue-draft-harness.html?seed=demo&ready=blocked&width=380')
  await page.waitForSelector('.queue-item')
  const all = page.locator('.queue-send-all')
  await expect(all).toHaveText('Send all (5)')
  // Says what the press will do before it is pressed, like the row's own button.
  await expect(all).toHaveClass(/queue-send-override/)
  await expect(all).toHaveAttribute('title', /Sends anyway: .*Sends all 5 as one message/)
  await all.click()
  await expect.poll(() => batchesOf(page)).toEqual([{ bodies: WAITING, confirm: true }])
  await expect.poll(async () => new Set(await statesOf(page))).toEqual(new Set(['sent']))
  // Nothing went through the one-message path beside it, and the button has nothing left.
  expect(await sendsOf(page)).toEqual([])
  await expect(all).toHaveCount(0)
  await expect(page.locator('.queue-notice')).toHaveCount(0)
})

test('send all appears with the second message and moves no row', async ({ page }) => {
  await page.goto('/queue-draft-harness.html?ready=safe&width=300')
  const all = page.locator('.queue-send-all')
  await page.locator('.queue-new').click()
  await page.locator('.queue-edit-field').fill('one')
  await page.getByRole('button', { name: 'Done' }).click()
  await expect(page.locator('.queue-item-body')).toHaveText('one')
  await expect(all).toHaveCount(0)
  const firstTop = (await page.locator('.queue-item').first().boundingBox())!.y

  await page.locator('.queue-new').click()
  await page.locator('.queue-edit-field').fill('two')
  await expect(all).toHaveText('Send all (2)')
  expect((await page.locator('.queue-item').first().boundingBox())!.y).toBe(firstTop)
  // Both controls fit on one line at the drawer's 300 px minimum.
  const [send, compose] = [(await all.boundingBox())!, (await page.locator('.queue-new').boundingBox())!]
  expect(Math.round(send.y)).toBe(Math.round(compose.y))
  expect(Math.round(send.height)).toBe(Math.round(compose.height))
  expect(compose.x + compose.width).toBeLessThanOrEqual(300)
})

test('send all takes the text on screen, not the text last saved', async ({ page }) => {
  await page.goto('/queue-draft-harness.html?seed=demo&ready=safe&width=380')
  await page.waitForSelector('.queue-item')
  await page.locator('.queue-item').nth(1).getByRole('button', { name: 'Edit this message' }).click()
  await page.locator('.queue-edit-field').fill('Then land it, whatever colour it is.')
  await page.locator('.queue-send-all').click()
  await expect.poll(async () => (await batchesOf(page))[0]?.bodies[1]).toBe('Then land it, whatever colour it is.')
  // The message that was open went with the others, so its editor closes.
  await expect(page.locator('.queue-edit-field')).toHaveCount(0)
})

test('send all will not send the old text of a message whose edit cannot be saved', async ({ page }) => {
  await page.goto('/queue-draft-harness.html?seed=demo&ready=safe&width=380')
  await page.waitForSelector('.queue-item')
  await page.locator('.queue-item').nth(1).getByRole('button', { name: 'Edit this message' }).click()
  await page.locator('.queue-edit-field').fill('')
  await page.locator('.queue-send-all').click()
  await expect(page.locator('.queue-notice')).toContainText('the message you are editing is not saved')
  expect(await batchesOf(page)).toEqual([])
  await expect(page.locator('.queue-edit-field')).toBeVisible()
})

test('a queue that changed elsewhere is not sent unseen, and the second press sends it', async ({ page }) => {
  await page.goto('/queue-draft-harness.html?seed=demo&ready=safe&width=380')
  await page.waitForSelector('.queue-item')
  await page.evaluate(() => (window as unknown as { __editElsewhere: (id: string, body: string) => void })
    .__editElsewhere('m2', 'Do not land the branch.'))
  const all = page.locator('.queue-send-all')
  await all.click()
  await expect(page.locator('.queue-notice')).toContainText('the queue changed since you last saw it')
  expect(await batchesOf(page)).toEqual([])
  // The refusal refreshed the list, so what is on screen now is what will be sent.
  await expect(page.locator('.queue-item-body').nth(1)).toHaveText('Do not land the branch.')
  await all.click()
  await expect.poll(async () => (await batchesOf(page))[0]?.bodies[1]).toBe('Do not land the branch.')
})

test('a protection refuses send all without moving a row or disabling the button', async ({ page }) => {
  await page.goto('/queue-draft-harness.html?seed=demo&ready=protected&width=380')
  await page.waitForSelector('.queue-item')
  const all = page.locator('.queue-send-all')
  await expect(all).toHaveClass(/queue-send-refused/)
  await expect(all).toBeEnabled()
  const tops = () => page.locator('.queue-item').evaluateAll(
    items => items.map(item => Math.round(item.getBoundingClientRect().top)),
  )
  const before = await tops()
  await all.click()
  await expect(page.locator('.queue-notice')).toContainText('Nothing overrides this one')
  expect(await tops()).toEqual(before)
  await expect(all).toHaveText('Send all (5)')
})

test('while send all is in flight nothing in the queue can be acted on', async ({ page }) => {
  await page.goto('/queue-draft-harness.html?seed=demo&ready=safe&width=380&sendDelay=1500')
  await page.waitForSelector('.queue-item')
  const all = page.locator('.queue-send-all')
  await all.click()
  await expect(all).toHaveText('Sending…')
  await expect(all).toBeDisabled()
  await expect(page.locator('.queue-send')).toBeDisabled()
  await expect(page.locator('.queue-item').nth(1).getByRole('button', { name: 'Delete this message' })).toBeDisabled()
  await expect.poll(async () => new Set(await statesOf(page)), { timeout: 5000 }).toEqual(new Set(['sent']))
})

test('a refusal never covers the button it says to press again', async ({ page }) => {
  // On a short queue the compose row is partway down the pane, so the notice's fixed place
  // at the foot could land on it; and a pointer still resting there from the press held it
  // open for good. Swept over heights, because which one collides depends on the list.
  await page.goto('/queue-draft-harness.html?seed=demo&ready=protected&width=380')
  await page.waitForSelector('.queue-item')
  const all = page.locator('.queue-send-all')
  const notice = page.locator('.queue-notice')
  for (let height = 360; height <= 900; height += 60) {
    await page.setViewportSize({ width: 1280, height })
    await all.click()
    await expect(notice).toBeVisible()
    await expect(all).toBeEnabled()
    const [said, button, pane] = await Promise.all(
      [notice, all, page.locator('.queue-pane')].map(async item => (await item.boundingBox())!),
    )
    const apart = said.y + said.height <= button.y + 1 || said.y >= button.y + button.height - 1
    expect(apart, `the notice is on the button at ${height}px`).toBe(true)
    expect(said.y + said.height).toBeLessThanOrEqual(pane.y + pane.height)
    expect(said.y).toBeGreaterThanOrEqual(pane.y)
  }
})
