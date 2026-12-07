import { expect, test } from 'playwright/test'

test('react-diff-view runs through Preact with layouts, gutters, widgets, and selection',async({page})=>{
  await page.goto('/git-diff-harness.html')
  await expect(page.locator('.diff')).toBeVisible()
  await expect(page.locator('#toggle')).toHaveText('unified')
  await expect(page.locator('.test-widget')).toContainText('Saved widget')
  await page.locator('.git-diff-gutter-button').last().click()
  await expect(page.locator('#clicked')).not.toHaveText('')
  await expect(page.locator('.test-widget').last()).toContainText('composer')
  await page.locator('#toggle').click()
  await expect(page.locator('#toggle')).toHaveText('split')
  const selected=await page.evaluate(()=>{
    const code=document.querySelector('.diff-code')!
    const range=document.createRange();range.selectNodeContents(code)
    const selection=getSelection()!;selection.removeAllRanges();selection.addRange(range)
    return selection.toString()
  })
  expect(selected.length).toBeGreaterThan(0)
})

test('the agent picker a review opens is the one that takes the click',async({page})=>{
  // The review stays open under the picker, and the picker's layer once sat below it: the
  // picker was mounted but hidden, and a click on its Cancel landed on the review instead.
  await page.setViewportSize({width:1400,height:900})
  await page.goto('/git-diff-harness.html')
  await page.locator('#open-modal').click()
  await expect(page.locator('.git-review-modal .diff')).toBeVisible()
  await page.locator('.git-review-modal').getByRole('button',{name:'Send to agent…'}).click()
  const picker=page.locator('.send-agent-modal')
  await expect(picker).toBeVisible()
  await picker.getByRole('button',{name:'Cancel'}).click({timeout:3000})
  await expect(picker).toHaveCount(0)
  await expect(page.locator('.git-review-modal')).toBeVisible()
})

test('a live session chosen at the edge of the picker list stays whole in view',async({page})=>{
  // Choosing a live session adds the Press Enter option under the list, which shrinks the
  // list in the same render; a row brought into view before that render was left half hidden.
  await page.setViewportSize({width:1400,height:720})
  await page.goto('/git-diff-harness.html')
  await page.locator('#open-modal').click()
  await page.locator('.git-review-modal').getByRole('button',{name:'Send to agent…'}).click()
  const list=page.locator('.send-agent-targets')
  const row=list.locator('.send-agent-option').filter({hasText:'pace-fix'})
  await row.evaluate(node=>node.scrollIntoView({block:'end'}))
  await row.locator('input[type=radio]').click()
  await expect(row).toHaveClass(/active/)
  await expect(page.locator('.send-agent-submit')).toBeVisible()
  await expect.poll(async()=>{
    const listBox=(await list.boundingBox())!,rowBox=(await row.boundingBox())!
    return rowBox.y>=listBox.y-1&&rowBox.y+rowBox.height<=listBox.y+listBox.height+1
  }).toBe(true)
})

test('review modal adapts, preserves manual split, traps focus, and fills mobile',async({page})=>{
  await page.setViewportSize({width:1400,height:900})
  await page.goto('/git-diff-harness.html')
  await page.locator('#open-modal').click()
  await expect(page.locator('.git-review-modal')).toBeVisible()
  await expect(page.locator('.git-review-content')).toHaveClass(/split/)
  await expect(page.locator('.git-review-modal .diff')).toBeVisible()

  await page.setViewportSize({width:700,height:800})
  await expect(page.locator('.git-review-content')).toHaveClass(/unified/)
  const mobileBox=await page.locator('.git-review-modal').boundingBox()
  expect(mobileBox?.width).toBe(700)
  expect(mobileBox?.height).toBe(800)

  await page.getByRole('button',{name:'Split'}).click()
  await expect(page.locator('.git-review-content')).toHaveClass(/split/)
  await expect(page.locator('.git-review-content')).toHaveCSS('overflow-x','auto')
  await page.keyboard.press('Escape')
  await expect(page.locator('.git-review-modal')).toHaveCount(0)
  await expect(page.locator('#open-modal')).toBeFocused()
})
