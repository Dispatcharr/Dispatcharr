import { test as base, expect } from '@playwright/test';

// Deliberately unsigned fixture text, accepted only by the intercepted transport.
// It is not a credential and must never be sent to a real backend.
const access = `fixture.${Buffer.from(JSON.stringify({ exp: 4102444800 })).toString('base64')}.fixture`;
export const fixtureUser = {
  id: 1, username: 'fixture-admin', first_name: 'Fixture', last_name: '',
  email: 'fixture@example.invalid', user_level: 10,
  custom_properties: {}, is_active: true,
  channel_profiles: [], stream_limit: 0,
};

export const test = base.extend({
  fixtureApp: async ({ page }, runFixture, testInfo) => {
    const state = {
      user: { ...fixtureUser }, authenticated: true, firstRun: false,
      setupAllowed: true, notifications: [], requests: [], unexpected: [],
      plugins: [],
    };
    await page.addInitScript(({ access }) => {
      localStorage.setItem('accessToken', access);
      localStorage.setItem('refreshToken', 'fixture-refresh');
      localStorage.setItem('tokenExpiration', '4102444800');
    }, { access });
    await page.routeWebSocket('**/ws/**', () => {});
    await page.route('**/api/**', async (route) => {
      const request = route.request();
      const path = new URL(request.url()).pathname;
      state.requests.push({ path, method: request.method() });
      let body;
      let status = 200;
      if (path === '/api/accounts/initialize-superuser/') {
        body = { superuser_exists: !state.firstRun, setup_allowed: state.setupAllowed };
      } else if (path === '/api/accounts/auth/proxy-login/') {
        status = 401;
        body = {};
      } else if (path === '/api/accounts/token/refresh/') {
        body = { access };
      } else if (path === '/api/accounts/auth/logout/') {
        body = {};
      } else if (path === '/api/accounts/users/me/') {
        if (!state.authenticated) { status = 401; body = {}; }
        else body = state.user;
      } else if (path === '/api/core/settings/') {
        body = [{ key: 'system_settings', value: { log_persist: true } }];
      } else if (path === '/api/core/settings/env/') {
        body = { env_mode: 'aio', ip_lookup_enabled: false, safe_mode: false };
      } else if (path === '/api/core/version/') {
        body = { version: 'fixture', timestamp: null };
      } else if (path === '/api/core/timezones/') {
        body = { timezones: ['UTC'] };
      } else if (path.includes('/notifications/')) {
        body = path.endsWith('/count/') ? { unread_count: state.notifications.length } : { notifications: state.notifications };
      } else if (path === '/api/m3u/server-groups/') {
        body = [{ id: 1, name: 'Fixture shared connection pool with a long name' }];
      } else if (path.endsWith('/ids/')) {
        body = [];
      } else if ([
        '/api/channels/groups/', '/api/channels/profiles/',
        '/api/m3u/accounts/', '/api/epg/sources/', '/api/epg/epgdata/',
        '/api/core/streamprofiles/', '/api/core/outputprofiles/',
        '/api/core/useragents/', '/api/accounts/users/',
        '/api/channels/channels/', '/api/channels/streams/',
        '/api/channels/logos/', '/api/epg/stations/',
      ].includes(path)) {
        body = [];
      } else if (path === '/api/plugins/plugins/') {
        body = { plugins: state.plugins };
      } else {
        // Unexpected requests fail the test instead of reaching real services.
        state.unexpected.push(`${request.method()} ${path}`);
        status = 501;
        body = { detail: 'Missing browser fixture' };
      }
      await route.fulfill({ status, json: body });
    });
    const errors = [];
    page.on('pageerror', (error) => errors.push(error.message));
    const consoleErrors = [];
    page.on('console', (message) => {
      if (message.type() === 'error') consoleErrors.push(message.text());
    });
    try {
      await runFixture(state);
    } finally {
      await testInfo.attach('fixture-diagnostics', {
        body: JSON.stringify({
          unexpected: state.unexpected, errors, consoleErrors,
        }, null, 2),
        contentType: 'application/json',
      });
      expect(state.unexpected, 'Every production API call needs an explicit fixture').toEqual([]);
      expect(errors, 'No uncaught production page errors').toEqual([]);
      expect(consoleErrors.filter((message) => /ErrorBoundary caught|TypeError:|ReferenceError:/.test(message)),
        'No errors hidden behind the production error boundary').toEqual([]);
    }
  },
});

export { expect };
