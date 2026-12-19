import { expect, test, type Page } from 'playwright/test'
import { chooseDropdown, dropdownValue } from './dropdown'

/**
 * The Schedule tab lives in the narrowest column in the app. A folded row is two lines -
 * a switch, a name and a countdown, then a cadence and what it does - and everything else
 * opens on demand, in sections: what needs the reader, what is armed by the system it
 * belongs to, and what is off. Most of that is CSS plus a class, which no unit test
 * can see: `schedules.test.ts` proves the strings and the sectioning, this proves they
 * fit, that a schedule which needs the reader says so where it is read, and that what a
 * press does reaches the daemon.
 */

const ROW = '.schedule-row'
/** Every Project, which is what most of these read: the long rows live in the second one. */
const ALL = '/schedule-harness.html?scope='
/** Unscoped, the way the tab opens: it follows the Project the drawer sits beside. */
const UNSCOPED = '/schedule-harness.html'

const row = (page: Page, label: string) => page.locator(ROW).filter({ hasText: label })

const calls = (page: Page) =>
  page.evaluate(() => (window as unknown as { __scheduleCalls: string[] }).__scheduleCalls)

async function geometry(page: Page) {
  return page.evaluate(() => {
    const column = document.querySelector('#drawer-column') as HTMLElement
    const body = document.querySelector('.schedule-body') as HTMLElement
    const box = (element: Element) => {
      const rect = element.getBoundingClientRect()
      return { x: rect.x, right: rect.right, height: rect.height }
    }
    return {
      columnRight: column.getBoundingClientRect().right,
      // A body wider than its own scroll box is the horizontal scrollbar this column
      // must never grow.
      overflow: body.scrollWidth - body.clientWidth,
      rows: [...document.querySelectorAll('.schedule-row')].map(box),
      details: document.querySelectorAll('.schedule-detail').length,
    }
  })
}

async function open(page: Page, url: string, width = 1200, height = 900) {
  await page.setViewportSize({ width, height })
  await page.goto(url)
  await page.waitForSelector(ROW)
}

test('every row fits the drawer column, and a long label wraps once and then clips', async ({ page }) => {
  await open(page, ALL)
  const g = await geometry(page)

  // Five of the six: the paused one is in the folded section.
  expect(g.rows).toHaveLength(5)
  expect(g.overflow).toBeLessThanOrEqual(1)
  for (const item of g.rows) expect(item.right).toBeLessThanOrEqual(g.columnRight + 0.5)
  // One schedule's label is far longer than the column; it must be the part that clips,
  // so the countdown beside it stays whole. Found by its text rather than by position,
  // because the order is the list's sort and a new row landing between two others is not
  // this test's subject.
  const long = await page.evaluate(() => {
    const heading = [...document.querySelectorAll('.schedule-heading strong')]
      .find(element => element.textContent?.startsWith('Weekly dependency')) as HTMLElement
    const when = heading.parentElement!.querySelector('.schedule-when') as HTMLElement
    return {
      clipped: heading.scrollHeight > heading.clientHeight,
      lines: Math.round(heading.clientHeight / parseFloat(getComputedStyle(heading).lineHeight)),
      widened: heading.scrollWidth > heading.clientWidth,
      whenClipped: when.scrollWidth > when.clientWidth,
    }
  })
  expect(long.clipped).toBe(true)
  expect(long.lines).toBe(2)
  expect(long.widened).toBe(false)
  expect(long.whenClipped).toBe(false)
  // Folded means folded: no prompt body and no run history until asked for.
  expect(g.details).toBe(0)
})

test('the list leads with what needs the reader, and folds what is off', async ({ page }) => {
  await open(page, ALL)

  const headings = page.locator('.schedule-section > h4')
  // Nothing here is in a group, so what is armed is cut only by whether it comes back.
  await expect(headings).toHaveText(['Needs you · 3', 'Recurring · 2', 'Paused and finished · 1'])
  // An agent's request leads what needs the reader, whenever it would fire.
  await expect(page.locator('.schedule-section.attention ' + ROW).first()).toContainText('Watch the deploy queue')
  // The paused schedule is a record rather than something to act on, so it is not drawn
  // until its section is opened.
  await expect(row(page, 'Hourly smoke test')).toHaveCount(0)
  const fold = page.locator('.schedule-section.off > h4 > button')
  await expect(fold).toHaveAttribute('aria-expanded', 'false')
  await fold.click()
  await expect(fold).toHaveAttribute('aria-expanded', 'true')
  await expect(row(page, 'Hourly smoke test')).toHaveCount(1)
  await expect(page.locator('.schedule-row.paused .schedule-when')).toHaveText('paused')
})

test('armed schedules are drawn by the system they belong to, and a fold is remembered', async ({ page }) => {
  await open(page, ALL + '&groups=1')

  await expect(page.locator('.schedule-section > h4')).toHaveText([
    'Needs you · 3', 'Health checks · 1', 'Recurring · 1', 'One-off · 1', 'Paused and finished · 1',
  ])
  await expect(page.locator('.schedule-section.oneoff ' + ROW)).toContainText('Rotate the staging key')
  // A row in a section cut another way says which system it belongs to; under its own
  // group's heading that would only repeat the heading.
  await expect(row(page, 'Refresh the fixtures').locator('.schedule-group-tag')).toHaveText('Fixture upkeep')
  await expect(row(page, 'Nightly health check').locator('.schedule-group-tag')).toHaveCount(0)

  const fold = page.locator('.schedule-section.group > h4 > button')
  await expect(fold).toHaveAttribute('aria-expanded', 'true')
  await fold.click()
  await expect(fold).toHaveAttribute('aria-expanded', 'false')
  await expect(row(page, 'Nightly health check')).toHaveCount(0)
  // A folded system still says how much of it is armed.
  await expect(fold).toHaveText('Health checks · 1')
  // Folds are kept per device, so the next mount draws it the way it was left.
  await page.reload()
  await page.waitForSelector(ROW)
  await expect(page.locator('.schedule-section.group > h4 > button')).toHaveAttribute('aria-expanded', 'false')
  await expect(row(page, 'Nightly health check')).toHaveCount(0)
  await expect(page.locator('.schedule-section.recurring > h4 > button')).toHaveAttribute('aria-expanded', 'true')

  // The editor offers the groups the new schedule's Project already uses: this Project's,
  // and not "Fixture upkeep", which belongs to the other one.
  await page.getByRole('button', { name: 'new…' }).click()
  await expect(page.locator('#schedule-group-names option')).toHaveCount(1)
  await expect(page.locator('#schedule-group-names option')).toHaveAttribute('value', 'Health checks')
})

test('a row says when in words and which model, and never the cron expression', async ({ page }) => {
  await open(page, ALL)
  const nightly = row(page, 'Nightly health check')
  await expect(nightly.locator('.schedule-heading small')).toContainText(/Daily 3\sAM/)
  await expect(nightly.locator('.schedule-model')).toHaveText(/opus$/)
  // Starting a session is what a schedule does, so only a resume says what it does instead.
  await expect(nightly).not.toContainText('starts a new session')
  await expect(row(page, 'Pick the migration back up').locator('.schedule-heading small')).toContainText('Storage migration')
  // Nothing is known about this one's model, so its harness is named rather than left out.
  await expect(row(page, 'Weekly dependency').locator('.schedule-model')).toContainText('Codex default')
  expect(await page.locator('.schedule-body').innerText()).not.toMatch(/cron|\*/)

  // An open row has room for the whole name and says where the model came from.
  await nightly.locator('.schedule-heading').click()
  await expect(nightly.locator('.schedule-facts')).toContainText("the CLI's default")
  const long = row(page, 'Weekly dependency')
  await long.locator('.schedule-heading').click()
  expect(await long.locator('.schedule-heading strong').evaluate(element => element.scrollHeight > element.clientHeight)).toBe(false)
})

test('finished schedules are counted at once and read only when their section is opened', async ({ page }) => {
  await open(page, ALL)
  const off = page.locator('.schedule-section.off')

  // The heading is right before a single finished row has been sent.
  await expect(off.locator('> h4')).toHaveText('Paused and finished · 1')
  expect((await calls(page)).filter(call => call.startsWith('GET /api/schedules')))
    .toEqual(['GET /api/schedules?state=active'])

  await off.locator('> h4 > button').click()
  await expect(off.locator('.schedule-row')).toHaveCount(1)
  expect((await calls(page)).at(-1)).toBe('GET /api/schedules')
  await expect(off.locator('> h4')).toHaveText('Paused and finished · 1')
})

test('the scope is one Project or all of them, and "All projects" stays chosen', async ({ page }) => {
  await open(page, UNSCOPED)
  const scope = page.getByRole('group', { name: 'Filter schedules by project' })
  const project = scope.getByRole('button', { name: 'swe-mux' })
  const all = scope.getByRole('button', { name: 'All projects' })

  // Unscoped follows the Project the drawer sits beside: its rows only, and no Project
  // headings, because one Project's list has nothing to group.
  await expect(project).toHaveAttribute('aria-pressed', 'true')
  await expect(all).toHaveAttribute('aria-pressed', 'false')
  await expect(row(page, 'Nightly health check')).toHaveCount(1)
  await expect(row(page, 'Weekly dependency')).toHaveCount(0)
  await expect(page.locator('.schedule-group')).toHaveCount(0)
  expect((await calls(page)).at(-1)).toBe('GET /api/schedules?project_id=p1&state=active')

  // The regression this exists for: choosing All stored the value that meant "unscoped"
  // and the list snapped straight back to the active Project.
  await all.click()
  await expect(all).toHaveAttribute('aria-pressed', 'true')
  await expect(project).toHaveAttribute('aria-pressed', 'false')
  await expect(row(page, 'Weekly dependency')).toHaveCount(1)
  expect((await calls(page)).at(-1)).toBe('GET /api/schedules?state=active')
  // Every Project's rows are grouped under the Project they belong to, so a name is said
  // once instead of on each row.
  await expect(page.locator('.schedule-section.attention .schedule-group > h5')).toHaveText(['swe-mux', 'vaultspaces'])
  // It stays chosen across the tab's own refresh, which is the half a click test misses.
  await page.evaluate(() => window.dispatchEvent(new Event('mux:schedules-changed')))
  await expect(all).toHaveAttribute('aria-pressed', 'true')
  await expect(row(page, 'Weekly dependency')).toHaveCount(1)

  await project.click()
  await expect(project).toHaveAttribute('aria-pressed', 'true')
  await expect(row(page, 'Weekly dependency')).toHaveCount(0)
  await expect(page.locator('.schedule-group')).toHaveCount(0)
})

test('a schedule that cannot fire says so on its own row, with the way to fix it', async ({ page }) => {
  await open(page, ALL)

  const blocked = page.locator('.schedule-row.blocked')
  await expect(blocked).toHaveCount(1)
  await expect(blocked.locator('.schedule-blocked')).toContainText('Scheduled runs is off for this Project')
  // The control on the row *grants* the opt-in rather than linking to the Projects
  // registry, so it names what it will do to this Project instead of naming a switch the
  // reader would have to go and find. Its title carries the scope disclosure.
  const fix = blocked.locator('.schedule-blocked button')
  await expect(fix).toHaveText('Permit them here')
  await expect(fix).toHaveAttribute('title', /travels with the checkout/)
  // The paused one is dimmed but not marked as broken: someone chose that.
  await page.locator('.schedule-section.off > h4 > button').click()
  await expect(page.locator('.schedule-row.paused')).toHaveCount(1)
  await expect(page.locator('.schedule-row.paused.blocked')).toHaveCount(0)
})

test('a failed run and a session still open are said on the folded row', async ({ page }) => {
  await open(page, ALL)

  const failed = page.locator('.schedule-row.failed')
  await expect(failed).toHaveCount(1)
  await expect(failed.locator('.schedule-failed')).toContainText('Last run failed')
  await expect(failed.locator('.schedule-failed')).toContainText('no such profile')
  // The blocked row failed too, and gives its more urgent reason only: one line a row.
  await expect(page.locator('.schedule-row.blocked .schedule-failed')).toHaveCount(0)

  // Said before the next fire is skipped for it, with the consequence in the title.
  const pill = row(page, 'Nightly health check').locator('.schedule-open')
  await expect(pill).toHaveText('session open')
  await expect(pill).toHaveAttribute('title', /next run is skipped/)
  await expect(row(page, 'Pick the migration back up').locator('.schedule-open')).toHaveCount(0)
})

test('the switch pauses a schedule without opening its row', async ({ page }) => {
  await open(page, ALL)
  const nightly = row(page, 'Nightly health check')
  const toggle = nightly.getByRole('switch')

  await expect(toggle).toHaveAttribute('aria-checked', 'true')
  await expect(toggle).toHaveAccessibleName('Armed: Nightly health check')
  await toggle.click()

  // Arming and opening are different acts, so the press did one of them.
  await expect(page.locator('.schedule-detail')).toHaveCount(0)
  expect(await calls(page)).toContain('PATCH /api/schedules/sch_1 {"enabled":false}')
  // And the row went where a paused schedule lives.
  await expect(page.locator('.schedule-section > h4')).toHaveText(['Needs you · 3', 'Recurring · 1', 'Paused and finished · 2'])
  await page.locator('.schedule-section.off > h4 > button').click()
  await expect(row(page, 'Nightly health check').getByRole('switch')).toHaveAttribute('aria-checked', 'false')
})

test('an agent request shows who asked and why, and approving it arms it', async ({ page }) => {
  await open(page, ALL)
  const request = page.locator('.schedule-row.awaiting')

  await expect(request).toHaveCount(1)
  await expect(request.locator('.schedule-when')).toHaveText('awaiting approval')
  // Arming a request is approving it, which is offered as a button naming the act rather
  // than as a toggle a stray press could flip.
  await expect(request.getByRole('switch')).toHaveCount(0)
  await expect(request.locator('.schedule-author')).toContainText('set up by agent planner')
  await expect(request.locator('.schedule-author')).toContainText('CI needs a second look after each deploy')
  await expect(request.locator('.schedule-approval')).toContainText('approve every schedule an agent writes')
  await expect(request.locator('.schedule-approval')).toContainText('up to 24 times a day')

  await request.getByRole('button', { name: 'Approve' }).click()
  expect(await calls(page)).toContain('POST /api/schedules/sch_5/decide {"decision":"approve"}')
  await expect(page.locator('.schedule-row.awaiting')).toHaveCount(0)
  await expect(page.locator('.schedule-section.armed ' + ROW).filter({ hasText: 'Watch the deploy queue' })).toHaveCount(1)
})

test('expanding one row reveals its facts, prompt and run history, and only that row', async ({ page }) => {
  await open(page, ALL)
  const nightly = row(page, 'Nightly health check')
  await nightly.locator('.schedule-heading').click()

  await expect(page.locator('.schedule-detail')).toHaveCount(1)
  await expect(nightly.locator('.schedule-facts dt')).toHaveText(['Next run', 'Last run', 'Model'])
  await expect(nightly.locator('.schedule-facts')).toContainText('open session')
  await expect(page.locator('.schedule-prompt')).toContainText('report PASS')
  expect(await page.locator('.schedule-run').count()).toBe(2)
  await expect(page.locator('.schedule-run').nth(1)).toContainText('still live')
  // What a person does to a schedule is here rather than on every row.
  await expect(nightly.locator('.schedule-detail .schedule-actions button')).toHaveText(['run now', 'edit', 'delete'])
  const overflow = await page.evaluate(() => {
    const body = document.querySelector('.schedule-body') as HTMLElement
    return body.scrollWidth - body.clientWidth
  })
  expect(overflow).toBeLessThanOrEqual(1)

  await nightly.locator('.schedule-heading').click()
  await expect(page.locator('.schedule-detail')).toHaveCount(0)
})

test('deleting a schedule asks once more before anything is sent', async ({ page }) => {
  await open(page, ALL)
  const nightly = row(page, 'Nightly health check')
  await nightly.locator('.schedule-heading').click()

  await nightly.getByRole('button', { name: 'delete', exact: true }).click()
  // It takes the run history with it, so the first press only asks, in words.
  await expect(nightly.locator('.schedule-confirm')).toHaveText('Delete this schedule and its run history?')
  await expect(nightly.locator('.schedule-detail .schedule-actions button')).toHaveText(['delete it', 'keep it'])
  expect((await calls(page)).filter(call => call.startsWith('DELETE'))).toEqual([])

  await nightly.getByRole('button', { name: 'keep it' }).click()
  await expect(nightly.locator('.schedule-confirm')).toHaveCount(0)
  await expect(nightly).toHaveCount(1)

  // A confirmation does not outlive the moment it was asked in: folding the row drops it.
  await nightly.getByRole('button', { name: 'delete', exact: true }).click()
  await nightly.locator('.schedule-heading').click()
  await nightly.locator('.schedule-heading').click()
  await expect(nightly.locator('.schedule-confirm')).toHaveCount(0)

  await nightly.getByRole('button', { name: 'delete', exact: true }).click()
  await nightly.getByRole('button', { name: 'delete it' }).click()
  await expect(row(page, 'Nightly health check')).toHaveCount(0)
  expect((await calls(page)).filter(call => call.startsWith('DELETE'))).toEqual(['DELETE /api/schedules/sch_1'])
})

test('the editor replaces the list, leads with what and when, and folds the rest', async ({ page }) => {
  await open(page, ALL)
  await page.getByRole('button', { name: 'new…' }).click()

  await expect(page.locator('.schedule-editor')).toBeVisible()
  await expect(page.locator(ROW)).toHaveCount(0)
  // The preview is the only thing that makes a cron field usable, and it comes from the
  // daemon rather than from a second implementation in the browser.
  await expect(page.locator('.schedule-preview')).toContainText('Next:')

  // Everything a schedule works without is folded, and the fold says nothing is set.
  const advanced = page.locator('details.schedule-advanced')
  await expect(advanced).not.toHaveAttribute('open', '')
  await expect(advanced.locator('summary')).toHaveText('More options')
  await expect(page.getByLabel(/^Timezone/)).not.toBeVisible()
  await advanced.locator('summary').click()
  await expect(page.getByLabel(/^Timezone/)).toBeVisible()
  // An option that is set says so on the fold, so closing it cannot hide a decision.
  await page.getByLabel(/^Timezone/).fill('Europe/Oslo')
  await page.getByLabel(/Run it late if this computer was off/).check()
  await expect(advanced.locator('summary')).toHaveText('More options · 2 set')

  const overflow = await page.evaluate(() => {
    const editor = document.querySelector('.schedule-editor') as HTMLElement
    return editor.scrollWidth - editor.clientWidth
  })
  expect(overflow).toBeLessThanOrEqual(1)
})

test('the cron field and its presets share one row, and a preset fills the field', async ({ page }) => {
  await open(page, ALL)
  await page.getByRole('button', { name: 'new…' }).click()

  const cron = page.locator('.schedule-cron-row')
  const input = cron.locator('input')
  const select = cron.locator('.dropdown-trigger')
  // One row means one row: a picker that pushed itself onto a second line would take the
  // width the expression needs, which is the whole reason both columns shrink.
  const [inputBox, selectBox] = await Promise.all([input.boundingBox(), select.boundingBox()])
  expect(inputBox!.y).toBeCloseTo(selectBox!.y, 0)
  expect(selectBox!.x).toBeGreaterThan(inputBox!.x)
  const overflow = await page.evaluate(() => {
    const editor = document.querySelector('.schedule-editor') as HTMLElement
    return editor.scrollWidth - editor.clientWidth
  })
  expect(overflow).toBeLessThanOrEqual(1)

  // Choosing one writes the expression into the field, and the hint under the row becomes
  // the piece of syntax that expression demonstrates.
  await chooseDropdown(page, select, '0 13 1,15 * *')
  await expect(input).toHaveValue('0 13 1,15 * *')
  await expect(page.locator('.schedule-editor label', { has: cron }).locator('small'))
    .toContainText('A comma is a list')
  // And the daemon is still the only thing that says when it fires.
  await expect(page.locator('.schedule-preview')).toContainText('Next:')

  // A hand-edited expression is no longer any preset, and says so rather than keeping a
  // stale label.
  await input.fill('0 10 * * *')
  expect(await dropdownValue(select)).toBe('')
  await expect(select).toContainText('Custom')
})

test('a resume row says what it reopens and where that conversation has got to', async ({ page }) => {
  await open(page, ALL)

  // The cadence alone does not say what a schedule does once two actions exist, so the
  // folded row carries both.
  const resume = row(page, 'Pick the migration back up')
  await expect(resume.locator('.schedule-heading small')).toContainText('continues Storage migration (continued)')

  await resume.locator('.schedule-heading').click()
  const target = resume.locator('.schedule-target')
  await expect(target).toContainText('Wherever this work has got to')
  // Both names, because the pinned row and where the work actually is have diverged -
  // which is the one thing about a rolling target a reader cannot work out themselves.
  await expect(target).toContainText('[claude] Storage migration')
  await expect(target).toContainText('now at Storage migration (continued)')
  await expect(target).toContainText('stops above 70% context')
  const overflow = await page.evaluate(() => {
    const body = document.querySelector('.schedule-body') as HTMLElement
    return body.scrollWidth - body.clientWidth
  })
  expect(overflow).toBeLessThanOrEqual(1)
})

test('editing a resume offers the three target kinds and never a backend', async ({ page }) => {
  await open(page, ALL)
  const resume = row(page, 'Pick the migration back up')
  await resume.locator('.schedule-heading').click()
  await resume.getByRole('button', { name: 'edit' }).click()

  await expect(page.locator('.schedule-target-summary')).toContainText('[claude] Storage migration')
  // A resume runs the harness the conversation belongs to. Offering an Agent select
  // would offer control the daemon refuses.
  await expect(page.getByLabel('Agent', { exact: true })).toHaveCount(0)
  const kind = page.locator('label', { hasText: 'What to reopen' }).locator('.dropdown-trigger')
  expect(await dropdownValue(kind)).toBe('latest_of_session')
  // The rows are portalled to the body, so counting them means opening the list - and
  // Escape closing it again is the same key a native select answered to.
  await kind.click()
  await expect(page.locator('.dropdown-list .dropdown-option')).toHaveCount(3)
  await page.keyboard.press('Escape')
  await expect(page.locator('.dropdown-list')).toHaveCount(0)
  // The ceiling belongs to the accumulating kind and to nothing else.
  await expect(page.getByLabel('Stop above')).toHaveValue('70')
  await chooseDropdown(page, kind, 'run')
  await expect(page.getByLabel('Stop above')).toHaveCount(0)
})

test('a fork schedule cannot be saved until a legal cut point is chosen', async ({ page }) => {
  await open(page, ALL)
  const resume = row(page, 'Pick the migration back up')
  await resume.locator('.schedule-heading').click()
  await resume.getByRole('button', { name: 'edit' }).click()
  await chooseDropdown(page, page.locator('label', { hasText: 'What to reopen' }).locator('.dropdown-trigger'), 'fork_point')

  const points = page.locator('.schedule-branch-point')
  await expect(points).toHaveCount(3)
  const save = page.getByRole('button', { name: 'Save' })
  await expect(save).toBeDisabled()
  // The daemon decided this one is illegal; the browser renders that answer rather than
  // recomputing it, and an unselectable row is what stops a nightly fork that fails.
  await expect(points.filter({ hasText: 'Reading the remaining migrations' }).locator('input')).toBeDisabled()

  await points.filter({ hasText: 'Migrated the first two tables' }).locator('input').check()
  await expect(save).toBeEnabled()
})

test('at phone width the rows still fit and the controls stay tappable', async ({ page }) => {
  await open(page, ALL, 390, 800)
  await page.evaluate(() => {
    const column = document.querySelector('#drawer-column') as HTMLElement
    column.style.width = '100vw'
  })
  await row(page, 'Nightly health check').locator('.schedule-heading').click()
  const g = await geometry(page)

  expect(g.overflow).toBeLessThanOrEqual(1)
  for (const item of g.rows) expect(item.right).toBeLessThanOrEqual(g.columnRight + 0.5)
  const sizes = await page.evaluate(() => {
    const heights = (selector: string) =>
      [...document.querySelectorAll(selector)].map(element => element.getBoundingClientRect().height)
    return {
      // The request's Approve and Dismiss, and the opened row's run now, edit and delete.
      actions: heights('.schedule-actions button'),
      switches: [...document.querySelectorAll('.schedule-switch')].map(element => {
        const rect = element.getBoundingClientRect()
        return Math.min(rect.width, rect.height)
      }),
      scope: heights('.schedule-scope button'),
      fold: heights('.schedule-section.off > h4 > button'),
    }
  })
  expect(sizes.actions.length).toBeGreaterThanOrEqual(5)
  for (const height of sizes.actions) expect(height).toBeGreaterThanOrEqual(36)
  // A switch is drawn small and answers a thumb: its hit area is the row's height.
  expect(sizes.switches.length).toBeGreaterThanOrEqual(4)
  for (const side of sizes.switches) expect(side).toBeGreaterThanOrEqual(44)
  for (const height of sizes.scope) expect(height).toBeGreaterThanOrEqual(36)
  for (const height of sizes.fold) expect(height).toBeGreaterThanOrEqual(36)
})
