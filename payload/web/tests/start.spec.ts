import { test, expect } from './watch'

test('read instructions from a direct link', { tag: '@primary' }, async ({ page }) => {
  // Hold JavaScript until the browser has actually rendered the initial document.
  let resume!: () => void
  const gate = new Promise<void>(resolve => { resume = resolve })
  const hold = async (route: import('@playwright/test').Route) => {
    await gate
    await route.continue()
  }
  await page.route('**/*.js', hold)
  try {
    await page.goto('/start/here', {waitUntil:'commit'})
    await expect(page.getByRole('heading', {name:'Первая страница'})).toBeVisible()
    await expect(page.locator('summary')).toHaveCount(0)
  } finally {
    resume()
  }
  await expect(page.locator('summary')).toBeVisible()
  await page.unroute('**/*.js', hold)
  await page.keyboard.press('Tab')
  await expect(page.locator('summary')).toBeFocused()
  await page.keyboard.press('Enter')
  await expect(page.getByText('src/App.tsx')).toBeVisible()
  await page.reload()
  await expect(page.getByRole('heading', { name: 'Первая страница' })).toBeVisible()
  await page.locator('summary').click()
  await expect(page.getByText('src/App.tsx')).toBeVisible()
  for (const asset of ['missing.js', 'missing.css']) {
    const missing = await page.request.get('/assets/' + asset)
    expect(missing.status()).toBe(404)
    expect(missing.headers()['content-type'] ?? '').not.toContain('text/html')
  }
  const response = await page.request.get('/api/missing')
  expect(response.status()).toBe(404)
  expect(response.headers()['content-type']).toContain('application/json')
})
