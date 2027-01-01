import { test, expect } from './fixtures.js';

function populate(app) {
  app.groups = [{ id: 1, name: 'News' }];
  app.streams = [
    {
      id: 1,
      name: 'Fixture custom stream',
      url: 'https://example.invalid/live',
      is_custom: true,
      channel_group: 1,
    },
  ];
  app.channels = [
    {
      id: 1,
      uuid: 'fixture-channel',
      name: 'Fixture channel',
      channel_number: 1,
      channel_group_id: 1,
      streams: [],
    },
  ];
}

for (const width of [430, 1440]) {
  test(`stream creation, full edit and both channel destinations remain distinct at ${width}px`, async ({
    page,
    fixtureApp,
  }) => {
    populate(fixtureApp);
    await page.setViewportSize({ width, height: 932 });
    await page.goto('/channels');
    if (width === 430)
      await page.getByRole('tab', { name: 'Streams', exact: true }).click();
    await page
      .getByRole('button', { name: 'Create custom stream', exact: true })
      .click();
    const editor = page.getByRole('dialog', { name: 'Stream', exact: true });
    await editor
      .getByRole('textbox', { name: 'Stream Name', exact: true })
      .fill('Created custom stream');
    await editor
      .getByRole('textbox', { name: 'Stream URL', exact: true })
      .fill('https://example.invalid/created');
    await editor.getByRole('textbox', { name: 'Group', exact: true }).click();
    await page.getByRole('option', { name: 'News', exact: true }).click();
    await page.setViewportSize({
      width: width === 430 ? 1440 : 430,
      height: 700,
    });
    await expect(
      editor.getByRole('textbox', { name: 'Stream Name', exact: true })
    ).toHaveValue('Created custom stream');
    await editor.getByRole('button', { name: 'Submit', exact: true }).click();
    await expect(editor).toHaveCount(0);
    await page.setViewportSize({ width, height: 932 });
    if (width === 430)
      await page.getByRole('tab', { name: 'Streams', exact: true }).click();
    const streams = page.getByRole('table', { name: 'Streams', exact: true });
    const row = streams.locator('.tbody [data-row-id="2"]');
    await row
      .getByRole('button', { name: 'More stream actions', exact: true })
      .click();
    await page.getByRole('menuitem', { name: 'Edit', exact: true }).click();
    await editor
      .getByRole('textbox', { name: 'Stream Name', exact: true })
      .fill('Edited custom stream');
    await editor.getByRole('button', { name: 'Submit', exact: true }).click();
    await expect(row).toContainText('Edited custom stream');
    await row
      .getByRole('button', { name: 'More stream actions', exact: true })
      .click();
    await page
      .getByRole('menuitem', { name: 'Create New Channel', exact: true })
      .click();
    const single = page.getByRole('dialog', {
      name: 'Create Channel',
      exact: true,
    });
    await single
      .getByText('Auto-Assign Next Available', { exact: true })
      .click();
    await single
      .getByRole('button', { name: 'Create Channel', exact: true })
      .click();
    await expect
      .poll(
        () =>
          fixtureApp.requests.find(
            ({ path, method }) =>
              path === '/api/channels/channels/from-stream/' &&
              method === 'POST'
          )?.body
      )
      .toMatchObject({
        stream_id: 2,
        channel_number: 0,
        channel_profile_ids: null,
      });
    await streams
      .getByRole('checkbox', { name: 'Select all matching rows', exact: true })
      .check();
    await page
      .getByRole('button', {
        name: 'Create channels from selected streams',
        exact: true,
      })
      .click();
    const bulk = page.getByRole('dialog', {
      name: 'Create Channels Options',
      exact: true,
    });
    await bulk.getByText('Auto-Assign After Highest', { exact: true }).click();
    await bulk
      .getByRole('button', { name: 'Create Channels', exact: true })
      .click();
    await expect
      .poll(
        () =>
          fixtureApp.requests.find(
            ({ path, method }) =>
              path === '/api/channels/channels/from-stream/bulk/' &&
              method === 'POST'
          )?.body
      )
      .toEqual({
        stream_ids: [1, 2],
        starting_channel_number: -1,
      });
    await expect(
      streams.getByRole('checkbox', {
        name: 'Select all matching rows',
        exact: true,
      })
    ).not.toBeChecked();
  });
}

for (const width of [430, 1440]) {
  test(`EPG assignment uses the full editor and retains a rejected draft at ${width}px`, async ({
    page,
    fixtureApp,
  }) => {
    populate(fixtureApp);
    fixtureApp.epgs = [{ id: 1, name: 'Fixture EPG source', is_active: true }];
    fixtureApp.epgData = [
      {
        id: 1,
        name: 'Fixture EPG entry',
        tvg_id: 'fixture.epg',
        epg_source: 1,
      },
    ];
    await page.setViewportSize({ width, height: 932 });
    await page.goto('/channels');
    const row = page
      .getByRole('table', { name: 'Channels', exact: true })
      .locator('.tbody [data-row-id="1"]');
    await expect(row).toBeVisible();
    if (
      await row
        .getByRole('button', { name: 'Edit channel', exact: true })
        .isVisible()
    ) {
      await row
        .getByRole('button', { name: 'Edit channel', exact: true })
        .click();
    } else {
      await row
        .getByRole('button', { name: 'More channel actions', exact: true })
        .click();
      await page
        .getByRole('menuitem', { name: 'Edit channel', exact: true })
        .click();
    }
    const editor = page.getByRole('dialog', { name: 'Channels', exact: true });
    await editor
      .getByRole('textbox', { name: 'EPG Use Dummy Auto Match', exact: true })
      .click();
    await page.getByRole('textbox', { name: 'Source', exact: true }).click();
    await page
      .getByRole('option', { name: 'Fixture EPG source', exact: true })
      .click();
    await page
      .getByRole('button', {
        name: 'Fixture EPG entry (fixture.epg)',
        exact: true,
      })
      .click();
    await expect(
      editor.getByRole('textbox', {
        name: 'EPG Use Dummy Auto Match',
        exact: true,
      })
    ).toHaveValue('Fixture EPG source - Fixture EPG entry');
    const name = editor.getByRole('textbox', {
      name: 'Channel Name Use EPG Name',
      exact: true,
    });
    await name.fill('Rejected then retained channel');
    fixtureApp.failures.push({
      path: '/api/channels/channels/1/',
      method: 'PATCH',
      status: 400,
      body: { detail: 'Fixture validation rejected' },
    });
    await editor.getByRole('button', { name: 'Submit', exact: true }).click();
    await expect(page.getByText('Save Failed', { exact: true })).toBeVisible();
    await expect(name).toHaveValue('Rejected then retained channel');
    await editor.getByRole('button', { name: 'Submit', exact: true }).click();
    await expect(editor).toHaveCount(0);
    expect(
      fixtureApp.requests.find(
        ({ path, method }) =>
          path === '/api/channels/channels/1/set-epg/' && method === 'POST'
      )?.body
    ).toEqual({ epg_data_id: 1 });
    expect(fixtureApp.channels[0].epg_data_id).toBe(1);
  });
}

test('standard role has one responsive table and visible disabled admin actions', async ({
  page,
  fixtureApp,
}) => {
  populate(fixtureApp);
  fixtureApp.user.user_level = 1;
  await page.setViewportSize({ width: 430, height: 932 });
  await page.goto('/channels');
  const channels = page.getByRole('table', { name: 'Channels', exact: true });
  await expect(channels).toBeVisible();
  await expect(
    page.getByRole('table', { name: 'Streams', exact: true })
  ).toHaveCount(0);
  await expect(
    page.getByRole('button', { name: 'Add Channel', exact: true })
  ).toBeDisabled();
  await channels
    .locator('.tbody [data-row-id="1"]')
    .getByRole('button', { name: 'More channel actions', exact: true })
    .click();
  await expect(
    page.getByRole('menuitem', { name: 'Edit channel', exact: true })
  ).toHaveAttribute('data-disabled', 'true');
  expect(
    await page.evaluate(
      () => document.documentElement.scrollHeight <= innerHeight + 1
    )
  ).toBe(true);
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth
    )
  ).toBe(true);
});

test('desktop column customization restores width without changing phone metadata choices', async ({
  page,
  fixtureApp,
}) => {
  populate(fixtureApp);
  await page.setViewportSize({ width: 1920, height: 1080 });
  await page.goto('/channels');
  const channels = page.getByRole('table', { name: 'Channels', exact: true });
  const nameWidth = (
    await channels.locator('.thead [data-column-id="name"]').boundingBox()
  ).width;
  await page
    .getByRole('button', { name: 'Channel table settings', exact: true })
    .click();
  await page.getByRole('menuitem', { name: 'EPG', exact: true }).click();
  await expect(channels.locator('.thead [data-column-id="epg"]')).toHaveCount(
    0
  );
  expect(
    (await channels.locator('.thead [data-column-id="name"]').boundingBox())
      .width
  ).toBeGreaterThan(nameWidth);
  await page.setViewportSize({ width: 430, height: 932 });
  await expect(
    channels.locator('.tbody [data-row-id="1"] [data-column-id="epg"]')
  ).toBeVisible();
  expect(
    await page.evaluate(
      () =>
        JSON.parse(localStorage.getItem('channels-table-column-visibility')).epg
    )
  ).toBe(false);
  await page.setViewportSize({ width: 1920, height: 1080 });
  await expect(channels.locator('.thead [data-column-id="epg"]')).toHaveCount(
    0
  );
  await page
    .getByRole('button', { name: 'Channel table settings', exact: true })
    .click();
  await page
    .getByRole('menuitem', { name: 'Restore all columns', exact: true })
    .click();
  await expect(channels.locator('.thead [data-column-id="epg"]')).toBeVisible();
});

test(
  'large server pages keep one table per resource and do not refetch on layout changes',
  { tag: '@stress' },
  async ({ page, fixtureApp }, testInfo) => {
    test.slow();
    populate(fixtureApp);
    const channel = fixtureApp.channels[0];
    const stream = fixtureApp.streams[0];
    fixtureApp.channels = Array.from({ length: 500 }, (_, index) => ({
      ...channel,
      id: index + 1,
      name: `Large channel ${index + 1}`,
      channel_number: index + 1,
      uuid: `large-${index}`,
    }));
    fixtureApp.streams = Array.from({ length: 500 }, (_, index) => ({
      ...stream,
      id: index + 1,
      name: `Large stream ${index + 1}`,
    }));
    await page.addInitScript(() => {
      localStorage.setItem(
        'channel-table-prefs',
        JSON.stringify({ pageSize: 500 })
      );
      localStorage.setItem('streams-page-size', '500');
    });
    await page.setViewportSize({ width: 1440, height: 932 });
    await page.goto('/channels');
    const channels = page.getByRole('table', { name: 'Channels', exact: true });
    const streams = page.getByRole('table', { name: 'Streams', exact: true });
    await expect(channels.locator('.native-table-row')).toHaveCount(500, {
      timeout: 15000,
    });
    await expect(streams.locator('.native-table-row')).toHaveCount(500, {
      timeout: 15000,
    });
    const queries = () =>
      fixtureApp.requests.filter(
        ({ path, query }) =>
          ['/api/channels/channels/', '/api/channels/streams/'].includes(
            path
          ) && new URLSearchParams(query).get('page_size') === '500'
      ).length;
    const before = queries();
    const samples = [];
    const all = channels.getByRole('checkbox', {
      name: 'Select all matching rows',
      exact: true,
    });
    for (let index = 0; index < 10; index++) {
      const start = performance.now();
      await all.check();
      await expect(
        page.locator('#channels-workspace-pane [data-selection-count]')
      ).toHaveAttribute('data-selection-count', '500');
      samples.push(performance.now() - start);
      await all.uncheck();
    }
    for (const width of [430, 768, 1920, 1440])
      await page.setViewportSize({ width, height: 932 });
    await expect(channels).toHaveCount(1);
    await expect(streams).toHaveCount(1);
    expect(queries()).toBe(before);
    await testInfo.attach('synthetic-selection-timing', {
      body: JSON.stringify(
        {
          loadedRowsPerResource: 500,
          samplesMs: samples,
          p95Ms: [...samples].sort((a, b) => a - b)[
            Math.ceil(samples.length * 0.95) - 1
          ],
          limitation:
            'Interception-backed browser automation timing, not the original real-API baseline or device INP.',
        },
        null,
        2
      ),
      contentType: 'application/json',
    });
  }
);

test('mobile review details use tabs, branded navigation, bounded logos and a complete links menu', async ({
  page,
  fixtureApp,
}) => {
  populate(fixtureApp);
  fixtureApp.channels[0].channel_number = 123456.7;
  fixtureApp.channels[0].logo_id = 1;
  fixtureApp.logos = [
    {
      id: 1,
      name: 'Wide fixture logo',
      cache_url: `data:image/svg+xml,${encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" width="600" height="100"><rect width="600" height="100" fill="teal"/></svg>')}`,
    },
  ];
  await page.setViewportSize({ width: 430, height: 932 });
  await page.goto('/channels');
  await expect(
    page.getByRole('tab', { name: 'Channels', exact: true })
  ).toHaveAttribute('aria-selected', 'true');
  await expect(page.locator('.mobile-navigation-bar')).toContainText(
    'Dispatcharr'
  );
  await expect(page.locator('.mobile-navigation-bar img')).toBeVisible();
  const table = page.getByRole('table', { name: 'Channels', exact: true });
  const row = table.locator('.tbody [data-row-id="1"]');
  await expect(
    row.getByRole('button', { name: 'Expand row Fixture channel', exact: true })
  ).toHaveCount(0);
  const image = row.locator('[data-column-id="logo"] img');
  await expect(image).toBeVisible();
  const logoBounds = await image.boundingBox();
  const cellBounds = await row.locator('[data-column-id="logo"]').boundingBox();
  expect(logoBounds.width).toBeLessThanOrEqual(cellBounds.width);
  expect(logoBounds.height).toBeLessThanOrEqual(cellBounds.height);
  const number = row.locator('[data-column-id="channel_number"]');
  expect(await number.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(
    true
  );
  await expect(number).toContainText('123456.7');
  await page
    .getByRole('button', { name: 'Channel output links', exact: true })
    .click();
  await page.getByRole('menuitem', { name: 'M3U', exact: true }).click();
  await expect(
    page.getByRole('textbox', { name: 'Generated URL', exact: true })
  ).toBeVisible();
  await expect(
    page.getByRole('textbox', { name: 'Output Format', exact: true })
  ).toBeVisible();
  await page.getByText('Direct stream URLs', { exact: true }).click();
  await expect(
    page.getByRole('textbox', { name: 'Generated URL', exact: true })
  ).toHaveValue(/direct/);
  await page.keyboard.press('Escape');
  const channelsTitle = page
    .locator('.workspace-table-title:visible > .mantine-Text-root')
    .first();
  const menu = page.getByRole('button', {
    name: 'Channel output links',
    exact: true,
  });
  const titleBounds = await channelsTitle.boundingBox();
  const menuBounds = await menu.boundingBox();
  const titleRowBounds = await channelsTitle.locator('..').boundingBox();
  expect(
    Math.abs(
      menuBounds.x + menuBounds.width - titleRowBounds.x - titleRowBounds.width
    )
  ).toBeLessThanOrEqual(1);
  await expect(menu).toHaveCSS('background-color', 'rgba(0, 0, 0, 0)');
  await expect(menu.locator('.lucide-chevron-down')).toBeVisible();
  expect(
    Math.abs(
      titleBounds.y +
        titleBounds.height / 2 -
        menuBounds.y -
        menuBounds.height / 2
    )
  ).toBeLessThanOrEqual(1);
  await page.getByRole('tab', { name: 'Streams', exact: true }).click();
  const activeTab = page.getByRole('tab', { name: 'Streams', exact: true });
  await expect(activeTab).toHaveCSS('color', 'rgb(20, 145, 126)');
  await expect(page.locator('.mobile-navigation-bar')).toHaveCSS(
    'border-bottom-width',
    '1px'
  );
  await page.getByRole('tab', { name: 'Channels', exact: true }).click();
  await page.setViewportSize({ width: 1440, height: 932 });
  await expect(
    row.getByRole('button', { name: 'Expand row Fixture channel', exact: true })
  ).toBeVisible();
});

for (const width of [430, 1440]) {
  test(`profile creation and numbering keep exact selection scope at ${width}px`, async ({
    page,
    fixtureApp,
  }) => {
    populate(fixtureApp);
    await page.setViewportSize({ width, height: 932 });
    await page.goto('/channels');
    await page
      .getByRole('button', { name: 'Create channel profile', exact: true })
      .click();
    await page
      .getByRole('textbox', { name: 'New channel profile name', exact: true })
      .fill('Fixture empty profile');
    await page.getByText('Start empty', { exact: true }).click();
    await page
      .getByRole('button', { name: 'Save channel profile', exact: true })
      .click();
    await expect.poll(() => fixtureApp.profiles.length).toBe(1);
    expect(
      fixtureApp.requests.find(
        ({ path, method }) =>
          path === '/api/channels/profiles/' && method === 'POST'
      )?.body
    ).toEqual({
      name: 'Fixture empty profile',
      start_empty: true,
    });
    const table = page.getByRole('table', { name: 'Channels', exact: true });
    await table
      .getByRole('checkbox', {
        name: 'Select row Fixture channel',
        exact: true,
      })
      .check();
    await page
      .getByRole('button', { name: 'Channel table settings', exact: true })
      .click();
    await page
      .getByRole('menuitem', { name: 'Assign #s', exact: true })
      .click();
    const numbering = page.getByRole('dialog', {
      name: 'Assign Channel #s',
      exact: true,
    });
    await numbering
      .getByLabel('Starting channel number', { exact: true })
      .fill('200');
    await numbering
      .getByRole('button', { name: 'Submit', exact: true })
      .click();
    await expect(numbering).toHaveCount(0);
    expect(
      fixtureApp.requests.find(
        ({ path, method }) =>
          path === '/api/channels/channels/assign/' && method === 'POST'
      )?.body
    ).toEqual({
      channel_ids: [1],
      starting_number: 200,
    });
  });
}
