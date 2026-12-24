import { expect, test, type Page } from 'playwright/test'
import { dragBy, touch } from './railTouch.ts'

/**
 * Session groups in the whole app: folding, dragging, menus, and what a folded one reports.
 *
 * Who may move what is the daemon's rule (`tests/test_session_groups.py`), and the drawn order
 * is a pure one (`sessionGroups.test.ts`). What is left has no unit seam: the pointer gestures,
 * and that a grouped row leaves the pane tree's own list without its tab going anywhere.
 */

const READY_TIMEOUT = 30_000

const applyToDemo = (page: Page, mutations: unknown[]): Promise<void> => page.evaluate(async list => {
  // Through a variable, so the typechecker does not try to resolve a dev-server URL.
  const url = '/src/demo/store.ts'
  const store = await import(url) as { apply: (mutation: unknown) => void }
  for (const mutation of list) store.apply(mutation)
}, mutations)

const openDemo = async (page: Page): Promise<void> => {
  await page.addInitScript(() => { localStorage.setItem('swemux-demo-coach-v1', 'done') })
  await page.goto('/demo.html?deterministic=1&lang=en')
  await page.waitForSelector('[data-sidebar-session-id="s-claude"]', { state: 'attached', timeout: READY_TIMEOUT })
}

const row = (page: Page, id: string) => page.locator(`[data-sidebar-session-id="${id}"]`)
const group = (page: Page, name: string) => page.locator('.session-group').filter({ has: page.locator('.session-group-name', { hasText: name }) })
const header = (page: Page, name: string) => group(page, name).locator('.session-group-header')
const label = (page: Page, name: string) => group(page, name).locator('.session-group-name')
const rowIds = (scope: ReturnType<typeof group>) => scope.locator('[data-sidebar-session-id]').evaluateAll(items =>
  items.map(item => (item as HTMLElement).dataset.sidebarSessionId))
const names = (page: Page) => page.locator('.session-group-name').allTextContents()

/** The demo Project's groups, as the daemon would have stored them. */
const seed = async (page: Page, groups: Record<string, string[]>): Promise<void> => {
  const projectId = await row(page, 's-claude').first().getAttribute('data-sidebar-project-id')
  await applyToDemo(page, [{
    kind: 'project-patch', id: projectId,
    patch: {
      session_groups: {
        groups: Object.keys(groups).map(name => ({ id: `g-${name}`, name, origin: 'user' })),
        sessions: Object.fromEntries(Object.entries(groups).flatMap(([name, ids]) =>
          ids.map(id => [id, { group: `g-${name}` }]))),
      },
    },
  }])
  // Rows move when they are grouped, so nothing may be measured until they have.
  await expect.poll(() => names(page)).toEqual(Object.keys(groups))
}

const center = async (target: ReturnType<typeof row>) => {
  const box = (await target.boundingBox())!
  return { x: box.x + box.width / 2, y: box.y + box.height / 2 }
}

/** A desktop drag with enough steps for the gesture to see travel. */
const drag = async (page: Page, from: { x: number; y: number }, to: { x: number; y: number }) => {
  await page.mouse.move(from.x, from.y)
  await page.mouse.down()
  await page.mouse.move(from.x + 6, from.y + 6, { steps: 3 })
  await page.mouse.move(to.x, to.y, { steps: 8 })
  await page.mouse.up()
}

test.describe('desktop', () => {
  test.use({ viewport: { width: 1280, height: 900 } })

  test('a group reads as a bracket inside its Project without narrowing session rows', async ({ page }) => {
    await openDemo(page)
    const name = 'Restore terminals after a daemon restart'
    await seed(page, { [name]: ['s-working', 's-codex'] })
    const block = group(page, name)
    await expect(block.locator('.session-group-count')).toHaveText('2')
    await expect(header(page, name).locator(':scope > svg')).toBeVisible()
    // Stress the group label at minimum width with the real chrome font override.
    await page.locator('.sidebar-resizer').press('Home')
    await page.evaluate(() => document.documentElement.style.setProperty('--ui-scale', '1.4'))
    const layout = await block.evaluate(section => {
      const project = section.closest('.project-group')!
      const heading = section.querySelector('.session-group-header')!
      const title = project.querySelector('.project-name-text')!
      const name = heading.querySelector('.session-group-name')!
      const rows = section.querySelector('.session-group-rows')!
      const arrow = heading.querySelector('.session-group-toggle')!.getBoundingClientRect()
      const member = rows.querySelector('.session-row')!.getBoundingClientRect()
      const loose = project.querySelector('[data-sidebar-session-id="s-shell"]')!.getBoundingClientRect()
      return {
        folder: project.querySelector('.project-name-cell > svg')?.getBoundingClientRect().width,
        titleSize: parseFloat(getComputedStyle(title).fontSize),
        groupSize: parseFloat(getComputedStyle(name).fontSize),
        startsInside: name.getBoundingClientRect().left > title.getBoundingClientRect().left,
        wraps: name.getBoundingClientRect().height > parseFloat(getComputedStyle(name).lineHeight),
        arrowAfterCount: arrow.left >= heading.querySelector('.session-group-count')!.getBoundingClientRect().right,
        overflow: heading.scrollWidth - heading.clientWidth,
        bracketTop: getComputedStyle(heading, '::before').borderTopWidth,
        bracketBottom: getComputedStyle(rows, '::before').borderBottomWidth,
        aligned: member.left === loose.left && member.right === loose.right,
      }
    })
    expect(layout.folder).toBeGreaterThan(0)
    expect(layout.groupSize).toBeLessThan(layout.titleSize)
    expect(layout).toMatchObject({
      startsInside: true, wraps: true, arrowAfterCount: true, overflow: 0,
      bracketTop: '1px', bracketBottom: '1px', aligned: true,
    })
  })

  test('a group sits below the loose sessions, and folding it keeps its state in view', async ({ page }) => {
    await openDemo(page)
    await seed(page, { Auth: ['s-working', 's-codex'] })
    expect(await rowIds(group(page, 'Auth'))).toEqual(['s-working', 's-codex'])
    const heading = (await header(page, 'Auth').boundingBox())!
    const loose = (await row(page, 's-shell').boundingBox())!
    expect(heading.y).toBeGreaterThan(loose.y + loose.height - 1)
    // Grouping is about the list. The tab is where it was.
    await expect(page.locator('[data-reorder-id="s-working"] .tab-main')).toHaveCount(1)

    // Its body is a drag handle and a menu target, so only the arrow folds it.
    await label(page, 'Auth').click()
    await expect(row(page, 's-codex')).toBeVisible()
    const arrow = header(page, 'Auth').locator('button.session-group-toggle')
    await arrow.click()
    await expect(row(page, 's-codex')).toHaveCount(0)
    const badge = header(page, 'Auth').locator('.bucket-collapsed-badge')
    await expect(badge).toHaveText('2')
    await expect(badge).toHaveClass(/activity-working/)

    await applyToDemo(page, [
      { kind: 'session-patch', id: 's-codex', patch: { state: 'awaiting', awaiting_reason: 'approval', unread_pin: true } },
    ])
    await expect(badge).toHaveClass(/activity-attention/)
    await expect(badge).toHaveClass(/unread/)
    await expect(header(page, 'Auth')).toHaveClass(/unread/)
  })

  test('a folded group holds the highlight for the session inside it, and the fold is stored', async ({ page }) => {
    await openDemo(page)
    await seed(page, { Auth: ['s-working'] })
    await row(page, 's-working').click()
    await header(page, 'Auth').locator('button.session-group-toggle').click()
    await expect(header(page, 'Auth')).toHaveClass(/active/)
    expect(await page.evaluate(() => localStorage.getItem('mux.sidebar.sessionGroupsFolded.v1'))).toBe('["g-Auth"]')
  })

  test('dragging a session onto a group puts it in, and dragging it out takes it out', async ({ page }) => {
    await openDemo(page)
    await seed(page, { Auth: ['s-working'] })
    await drag(page, await center(row(page, 's-shell')), await center(header(page, 'Auth')))
    await expect.poll(() => rowIds(group(page, 'Auth'))).toContain('s-shell')

    await drag(page, await center(row(page, 's-shell')), await center(row(page, 's-claude')))
    await expect.poll(() => rowIds(group(page, 'Auth'))).toEqual(['s-working'])
    await expect(row(page, 's-shell')).toBeVisible()
  })

  test('groups are dragged among themselves', async ({ page }) => {
    await openDemo(page)
    await seed(page, { One: ['s-working'], Two: ['s-codex'], Three: ['s-shell'] })
    expect(await names(page)).toEqual(['One', 'Two', 'Three'])
    const first = (await header(page, 'One').boundingBox())!
    await drag(page, await center(label(page, 'Three')), { x: first.x + 60, y: first.y + 2 })
    await expect.poll(() => names(page)).toEqual(['Three', 'One', 'Two'])
  })

  test('the menus make, fill, rename and break up a group', async ({ page }) => {
    await openDemo(page)
    const openSubmenu = async (id: string) => {
      await row(page, id).click({ button: 'right' })
      await page.locator('.context-menu').getByText(/^Session group · /).click()
    }
    await openSubmenu('s-shell')
    await page.getByRole('button', { name: 'New session group' }).click()
    await page.locator('.rename-modal input').fill('Docs')
    await page.keyboard.press('Enter')
    await expect.poll(() => rowIds(group(page, 'Docs'))).toEqual(['s-shell'])

    await openSubmenu('s-codex')
    await page.getByRole('menuitemradio', { name: 'Docs' }).click()
    await expect.poll(() => rowIds(group(page, 'Docs'))).toEqual(['s-codex', 's-shell'])

    await label(page, 'Docs').click({ button: 'right' })
    await page.locator('.context-menu').getByText('Rename session group').click()
    await expect(page.locator('.rename-modal input')).toHaveValue('Docs')
    await page.locator('.rename-modal input').fill('Guides')
    await page.keyboard.press('Enter')
    await expect.poll(() => names(page)).toEqual(['Guides'])

    await label(page, 'Guides').click({ button: 'right' })
    await page.locator('.context-menu').getByText('Break up group').click()
    await expect(page.locator('.session-group')).toHaveCount(0)
    for (const id of ['s-shell', 's-codex']) await expect(row(page, id)).toBeVisible()
  })

  test('a group whose sessions end goes, and comes back when one is resumed', async ({ page }) => {
    await openDemo(page)
    await seed(page, { Auth: ['s-codex'] })
    await applyToDemo(page, [{ kind: 'session-patch', id: 's-codex', patch: { state: 'exited' } }])
    await expect(page.locator('.session-group')).toHaveCount(0)
    await expect(page.locator('.ended-rollup-label')).toHaveText('Ended (1)')
    await applyToDemo(page, [{ kind: 'session-patch', id: 's-codex', patch: { state: 'idle' } }])
    await expect.poll(() => rowIds(group(page, 'Auth'))).toEqual(['s-codex'])
  })

  test('filtering opens a folded group on its matches, and finds sessions by its name', async ({ page }) => {
    await openDemo(page)
    await seed(page, { Zebra: ['s-shell', 's-codex'] })
    await header(page, 'Zebra').locator('button.session-group-toggle').click()
    await page.evaluate(() => window.dispatchEvent(new CustomEvent('mux:command', { detail: 'sidebar.search' })))
    const input = page.locator('.sidebar-search-input')
    await input.fill('shell')
    await expect.poll(() => rowIds(group(page, 'Zebra'))).toEqual(['s-shell'])
    await expect(header(page, 'Zebra').locator('.session-group-count')).toHaveText('1')
    await expect(header(page, 'Zebra').locator('button')).toHaveCount(0)
    await input.fill('zebra')
    await expect.poll(() => rowIds(group(page, 'Zebra'))).toEqual(['s-codex', 's-shell'])
    await expect(header(page, 'Zebra').locator('.session-group-count')).toHaveText('2')
    await input.fill('')
    await expect(row(page, 's-shell')).toHaveCount(0)
  })
})

test.describe('phone', () => {
  test.use({ hasTouch: true, isMobile: true, viewport: { width: 390, height: 844 } })

  test('the arrow folds, a hold opens the menu, and holding then dragging moves the group', async ({ page }) => {
    await openDemo(page)
    await seed(page, { One: ['s-working'], Two: ['s-codex'] })
    await page.locator('.mobile-nav-toggle').tap()
    const arrow = header(page, 'Two').locator('button.session-group-toggle')
    await expect(arrow).toBeVisible()
    const size = (await arrow.boundingBox())!
    expect(size.width).toBeGreaterThanOrEqual(44)
    expect(size.x).toBeGreaterThan((await center(label(page, 'Two'))).x)
    expect(size.height).toBeGreaterThanOrEqual(43)
    await label(page, 'Two').tap()
    await expect(row(page, 's-codex')).toBeVisible()
    await arrow.tap()
    await expect(row(page, 's-codex')).toHaveCount(0)
    await arrow.tap()
    await expect(row(page, 's-codex')).toBeVisible()

    const finger = await touch(page)
    const held = await center(label(page, 'Two'))
    await finger.down(held.x, held.y)
    await expect(page.locator('.context-menu').getByText('Break up group')).toBeVisible()
    const above = (await header(page, 'One').boundingBox())!
    await dragBy(finger, held, 0, above.y + 3 - held.y, 10)
    await expect(page.locator('.context-menu')).toHaveCount(0)
    await finger.up()
    await expect.poll(() => names(page)).toEqual(['Two', 'One'])
  })
})
