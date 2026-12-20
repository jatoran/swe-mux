import { expect, test } from 'playwright/test'

test('agent messages are separate from prompt composition and bulk send', async ({ page }) => {
  await page.goto('/queue-draft-harness.html?seed=demo&inbox=1&ready=blocked&width=380')
  const inbox = page.getByRole('button', { name: 'Agent inbox 1' })
  await expect(inbox).toBeVisible()
  await expect(page.getByText(/from planner/)).toHaveCount(0)
  await inbox.click()
  await expect(page.locator('.queue-item-body')).toContainText('from planner')
  await expect(page.locator('.queue-new, .queue-send-all')).toHaveCount(0)
  await expect(page.locator('.queue-item')).toHaveCount(1)
  await page.getByRole('button', { name: /My prompts/ }).click()
  await expect(page.locator('.queue-new')).toBeVisible()
  await expect(page.getByText(/from planner/)).toHaveCount(0)
})
