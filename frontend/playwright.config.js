import { defineConfig, devices } from '@playwright/test';

// Tests use the production build with browser-side API fixtures. No database
// credentials, test routes, auth bypass or fixture code enters the application.
const baseURL = process.env.PLAYWRIGHT_BASE_URL || 'http://127.0.0.1:9293';

export default defineConfig({
  testDir: './browser',
  fullyParallel: true,
  // Scale measurements run serially, without competing fixture browsers.
  grepInvert: process.env.PLAYWRIGHT_STRESS ? undefined : /@stress/,
  forbidOnly: Boolean(process.env.CI),
  retries: process.env.CI ? 1 : 0,
  workers: process.env.CI ? 2 : 4,
  reporter: [['list'], ['html', { open: 'never' }]],
  use: {
    baseURL,
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
    serviceWorkers: 'block',
  },
  projects: [
    { name: 'chromium', use: { ...devices['Desktop Chrome'] } },
    { name: 'firefox', use: { ...devices['Desktop Firefox'] } },
    { name: 'webkit', use: { ...devices['Desktop Safari'] } },
  ],
  webServer: process.env.PLAYWRIGHT_BASE_URL
    ? undefined
    : {
        command: 'npm run preview -- --host 127.0.0.1 --port 9293 --strictPort',
        url: baseURL,
        reuseExistingServer: false,
      },
});
