import { test as base, expect } from '@playwright/test';

// Deliberately unsigned fixture text, accepted only by the intercepted transport.
// It is not a credential and must never be sent to a real backend.
const access = `fixture.${Buffer.from(JSON.stringify({ exp: 4102444800 })).toString('base64')}.fixture`;
export const fixtureUser = {
  id: 1,
  username: 'fixture-admin',
  first_name: 'Fixture',
  last_name: '',
  email: 'fixture@example.invalid',
  user_level: 10,
  custom_properties: {},
  is_active: true,
  channel_profiles: [],
  stream_limit: 0,
};

export const test = base.extend({
  fixtureApp: async ({ page }, runFixture, testInfo) => {
    const state = {
      user: { ...fixtureUser },
      authenticated: true,
      firstRun: false,
      setupAllowed: true,
      notifications: [],
      requests: [],
      unexpected: [],
      plugins: [],
      channels: [],
      streams: [],
      groups: [],
      playlists: [],
      epgs: [],
      epgData: [],
      profiles: [],
      logos: [],
      failures: [],
    };
    await page.addInitScript(
      ({ access }) => {
        localStorage.setItem('accessToken', access);
        localStorage.setItem('refreshToken', 'fixture-refresh');
        localStorage.setItem('tokenExpiration', '4102444800');
      },
      { access }
    );
    await page.routeWebSocket('**/ws/**', () => {});
    await page.route('**/api/**', async (route) => {
      const request = route.request();
      const path = new URL(request.url()).pathname;
      const url = new URL(request.url());
      state.requests.push({
        path,
        method: request.method(),
        query: url.search,
        body: request.postDataJSON(),
      });
      const failureIndex = state.failures.findIndex(
        (failure) =>
          failure.path === path && failure.method === request.method()
      );
      if (failureIndex >= 0) {
        const failure = state.failures.splice(failureIndex, 1)[0];
        await route.fulfill({ status: failure.status, json: failure.body });
        return;
      }
      let body;
      let status = 200;
      if (path === '/api/accounts/initialize-superuser/') {
        body = {
          superuser_exists: !state.firstRun,
          setup_allowed: state.setupAllowed,
        };
      } else if (path === '/api/accounts/auth/proxy-login/') {
        status = 401;
        body = {};
      } else if (path === '/api/accounts/token/refresh/') {
        body = { access };
      } else if (path === '/api/accounts/auth/logout/') {
        body = {};
      } else if (path === '/api/accounts/users/me/') {
        if (!state.authenticated) {
          status = 401;
          body = {};
        } else body = state.user;
      } else if (path === '/api/core/settings/') {
        body = [{ key: 'system_settings', value: { log_persist: true } }];
      } else if (path === '/api/core/settings/env/') {
        body = { env_mode: 'aio', ip_lookup_enabled: false, safe_mode: false };
      } else if (path === '/api/core/version/') {
        body = { version: 'fixture', timestamp: null };
      } else if (path === '/api/core/timezones/') {
        body = { timezones: ['UTC'] };
      } else if (path.includes('/notifications/')) {
        body = path.endsWith('/count/')
          ? { unread_count: state.notifications.length }
          : { notifications: state.notifications };
      } else if (path === '/api/m3u/server-groups/') {
        body = [
          { id: 1, name: 'Fixture shared connection pool with a long name' },
        ];
      } else if (path === '/api/channels/streams/filter-options/') {
        body = {
          groups: state.groups.map((group) => group.name),
          m3u_accounts: state.playlists,
        };
      } else if (
        /^\/api\/channels\/channels\/\d+\/streams\/stats\/$/.test(path)
      ) {
        body = [];
      } else if (/^\/api\/channels\/channels\/\d+\/streams\/$/.test(path)) {
        body =
          state.channels.find(
            (channel) => channel.id === Number(path.split('/')[4])
          )?.streams ?? [];
      } else if (
        /^\/api\/channels\/channels\/\d+\/reorder\/$/.test(path) &&
        request.method() === 'POST'
      ) {
        const id = Number(path.split('/')[4]);
        const source = state.channels.find((channel) => channel.id === id);
        const rest = state.channels.filter((channel) => channel.id !== id);
        const destination = rest.findIndex(
          (channel) => channel.id === request.postDataJSON().insert_after_id
        );
        rest.splice(destination + 1, 0, source);
        state.channels = rest;
        body = { success: true };
      } else if (/^\/api\/channels\/(channels|streams)\/\d+\/$/.test(path)) {
        const collection = path.split('/')[3];
        const id = Number(path.split('/')[4]);
        const row = state[collection].find((item) => item.id === id);
        if (!row) {
          status = 404;
          body = { detail: 'Fixture resource removed' };
        } else if (['PATCH', 'PUT'].includes(request.method())) {
          const values = request.postDataJSON();
          Object.assign(row, values);
          if (collection === 'channels' && values.streams) {
            row.streams = values.streams.map((streamId) =>
              state.streams.find((stream) => stream.id === streamId)
            );
          }
          body = row;
        } else if (request.method() === 'DELETE') {
          state[collection] = state[collection].filter(
            (item) => item.id !== id
          );
          body = {};
        } else body = row;
      } else if (
        path === '/api/channels/channels/bulk-delete/' &&
        request.method() === 'DELETE'
      ) {
        const ids = request.postDataJSON().channel_ids;
        state.channels = state.channels.filter(
          (channel) => !ids.includes(channel.id)
        );
        body = {};
      } else if (path === '/api/channels/groups/') {
        if (request.method() === 'POST') {
          body = {
            id: Math.max(0, ...state.groups.map((group) => group.id)) + 1,
            ...request.postDataJSON(),
          };
          state.groups.push(body);
        } else body = state.groups;
      } else if (path === '/api/m3u/accounts/') {
        body = state.playlists;
      } else if (path === '/api/epg/sources/') {
        body = state.epgs;
      } else if (path === '/api/epg/epgdata/') {
        body = state.epgData;
      } else if (path === '/api/channels/logos/') {
        body = state.logos;
      } else if (
        path === '/api/epg/current-programs/' &&
        request.method() === 'POST'
      ) {
        body = [];
      } else if (
        /^\/api\/channels\/channels\/\d+\/set-epg\/$/.test(path) &&
        request.method() === 'POST'
      ) {
        const channel = state.channels.find(
          (item) => item.id === Number(path.split('/')[4])
        );
        channel.epg_data_id = request.postDataJSON().epg_data_id;
        body = { channel, task_status: null };
      } else if (path === '/api/channels/profiles/') {
        if (request.method() === 'POST') {
          const values = request.postDataJSON();
          body = {
            id: Math.max(0, ...state.profiles.map((profile) => profile.id)) + 1,
            ...values,
            channels: [],
          };
          state.profiles.push(body);
        } else body = state.profiles;
      } else if (
        path === '/api/channels/channels/from-stream/' &&
        request.method() === 'POST'
      ) {
        const values = request.postDataJSON();
        const stream = state.streams.find(
          (item) => item.id === values.stream_id
        );
        body = {
          id: state.channels.length + 1,
          uuid: 'fixture-created-from-stream',
          channel_number: values.channel_number ?? state.channels.length + 1,
          name: values.name,
          streams: [stream],
          channel_group_id: stream.channel_group,
        };
        state.channels.push(body);
      } else if (
        path === '/api/channels/channels/from-stream/bulk/' &&
        request.method() === 'POST'
      ) {
        body = {
          task_id: 'fixture-bulk-create',
          stream_count: request.postDataJSON().stream_ids.length,
        };
      } else if (
        path === '/api/channels/channels/assign/' &&
        request.method() === 'POST'
      ) {
        body = { success: true };
      } else if (
        [
          '/api/channels/channels/',
          '/api/channels/streams/',
          '/api/channels/channels/ids/',
          '/api/channels/streams/ids/',
        ].includes(path)
      ) {
        const isChannels = path.includes('/channels/channels/');
        let rows = isChannels ? state.channels : state.streams;
        if (request.method() === 'POST') {
          const id = Math.max(0, ...rows.map((row) => row.id)) + 1;
          body = {
            id,
            ...(!isChannels && { is_custom: true }),
            uuid: `fixture-created-${id}`,
            streams: [],
            channel_number: id,
            ...request.postDataJSON(),
          };
          rows.push(body);
          await route.fulfill({ status: 201, json: body });
          return;
        }
        const ids = url.searchParams.get('ids')?.split(',').map(Number);
        if (ids) rows = rows.filter((row) => ids.includes(row.id));
        const name = url.searchParams.get('name');
        if (name)
          rows = rows.filter((row) =>
            row.name.toLowerCase().includes(name.toLowerCase())
          );
        const groups = url.searchParams.get('channel_group')?.split(',');
        if (groups?.length)
          rows = rows.filter((row) =>
            isChannels
              ? groups.includes(String(row.channel_group_id))
              : groups.includes(
                  state.groups.find((group) => group.id === row.channel_group)
                    ?.name
                )
          );
        const providers = url.searchParams.get('m3u_account')?.split(',');
        if (providers?.length)
          rows = rows.filter((row) =>
            providers.includes(String(row.m3u_account))
          );
        if (path.endsWith('/ids/')) body = rows.map((row) => row.id);
        else if (url.searchParams.has('page')) {
          const size = Number(url.searchParams.get('page_size')) || 50;
          const start = (Number(url.searchParams.get('page')) - 1) * size;
          body = {
            results: rows.slice(start, start + size),
            count: rows.length,
          };
        } else body = rows;
      } else if (path.endsWith('/ids/')) {
        body = [];
      } else if (
        [
          '/api/channels/groups/',
          '/api/channels/profiles/',
          '/api/m3u/accounts/',
          '/api/epg/sources/',
          '/api/epg/epgdata/',
          '/api/core/streamprofiles/',
          '/api/core/outputprofiles/',
          '/api/core/useragents/',
          '/api/accounts/users/',
          '/api/channels/channels/',
          '/api/channels/streams/',
          '/api/channels/logos/',
          '/api/epg/stations/',
        ].includes(path)
      ) {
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
        body: JSON.stringify(
          {
            unexpected: state.unexpected,
            errors,
            consoleErrors,
          },
          null,
          2
        ),
        contentType: 'application/json',
      });
      expect(
        state.unexpected,
        'Every production API call needs an explicit fixture'
      ).toEqual([]);
      expect(errors, 'No uncaught production page errors').toEqual([]);
      expect(
        consoleErrors.filter((message) =>
          /ErrorBoundary caught|TypeError:|ReferenceError:/.test(message)
        ),
        'No errors hidden behind the production error boundary'
      ).toEqual([]);
    }
  },
});

export { expect };
