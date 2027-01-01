import { defineConfig } from '@playwright/test'

const dev = process.env.WEB_DEV === '1'
const port = Number(process.env.WEB_PORT ?? 4173)
const baseURL = `http://127.0.0.1:${port}`
export default defineConfig({
  testDir: './tests',
  timeout: 30_000,
  workers: 1, retries: 0, forbidOnly: true,
  use: {
    baseURL, browserName: 'chromium',
    serviceWorkers: 'block',
    screenshot: 'only-on-failure',
    trace: process.env.WEB_RECORD ? 'on' : 'off',
    launchOptions: {
      executablePath: process.env.PW_SHELL,
      args: process.env.WEB_CHROMIUM_ARGS?.split(' '),
    },
  },
  webServer: {
    command: `npm run ${dev ? 'dev' : 'preview'} -- --port ${port}`,
    url: baseURL, reuseExistingServer: false,
  },
})
