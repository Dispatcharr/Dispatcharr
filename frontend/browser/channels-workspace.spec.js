import { test, expect } from './fixtures.js';

function populate(app) {
  app.groups = [
    { id: 1, name: 'News' },
    { id: 2, name: 'Sports' },
  ];
  app.playlists = [{ id: 1, name: 'Fixture provider', is_active: true }];
  app.streams = Array.from({ length: 55 }, (_, index) => ({
    id: index + 1,
    name: `Fixture stream ${index + 1}`,
    channel_group: index % 2 ? 2 : 1,
    m3u_account: 1,
    url: `https://example.invalid/stream/${index + 1}`,
    stream_hash: `fixture-${index}`,
    is_custom: true,
    is_stale: index === 1,
    tvg_id: `fixture.${index}`,
  }));
  app.channels = Array.from({ length: 55 }, (_, index) => ({
    id: index + 1,
    name: `Fixture channel ${index + 1}`,
    channel_number: index + 1,
    uuid: `fixture-channel-${index}`,
    channel_group_id: 1,
    streams: index === 0 ? [app.streams[0]] : [],
    logo_id: null,
    epg_data_id: null,
    user_level: 0,
    stream_profile_id: null,
  }));
}

test('cold mobile loads resolve shell, workspace and rows before the first visible frame', async ({
  page,
  fixtureApp,
}) => {
  populate(fixtureApp);
  await page.setViewportSize({ width: 430, height: 932 });
  await page.addInitScript(() => {
    window.layoutFrames = [];
    const record = () => {
      const shell = document.querySelector('.responsive-shell');
      const workspace = document.querySelector('.channels-workspace');
      const table = document.querySelector('[data-table-id="channels-table"]');
      if (
        shell &&
        workspace &&
        table &&
        table.getBoundingClientRect().width > 0
      ) {
        window.layoutFrames.push({
          shell: shell.hasAttribute('data-narrow'),
          workspace: workspace.hasAttribute('data-narrow'),
          rows: table.classList.contains('workspace-mobile-table'),
          tabs: !!document.querySelector('[role="tablist"]'),
        });
      }
      if (window.layoutFrames.length < 12) requestAnimationFrame(record);
    };
    requestAnimationFrame(record);
  });
  for (let load = 0; load < 2; load++) {
    if (load === 0) await page.goto('/channels');
    else await page.reload();
    await expect
      .poll(() => page.evaluate(() => window.layoutFrames.length))
      .toBe(12);
    expect(await page.evaluate(() => window.layoutFrames)).toEqual(
      Array.from({ length: 12 }, () => ({
        shell: true,
        workspace: true,
        rows: true,
        tabs: true,
      }))
    );
    await expect(page.locator('.channels-workspace .sash:visible')).toHaveCount(
      0
    );
    await expect(
      page.getByRole('separator', { name: 'Resize Channels and Streams' })
    ).toHaveCount(0);
  }
});

test('workspace headers default to pinned and mobile menus omit ineffective settings', async ({
  page,
  fixtureApp,
}) => {
  populate(fixtureApp);
  await page.setViewportSize({ width: 1440, height: 932 });
  await page.goto('/channels');
  const channels = page.getByRole('table', { name: 'Channels', exact: true });
  const streams = page.getByRole('table', { name: 'Streams', exact: true });
  await expect(channels.locator('.thead')).toHaveCSS('position', 'sticky');
  await expect(streams.locator('.thead')).toHaveCSS('position', 'sticky');
  await page
    .getByRole('button', { name: 'Channel table settings', exact: true })
    .click();
  await page
    .getByRole('menuitem', { name: 'Unpin Headers', exact: true })
    .click();
  await expect(channels.locator('.thead')).toHaveCSS('position', 'relative');
  await expect(streams.locator('.thead')).toHaveCSS('position', 'relative');
  await page.reload();
  await expect(channels.locator('.thead')).toHaveCSS('position', 'relative');
  await page
    .getByRole('button', { name: 'Channel table settings', exact: true })
    .click();
  await page
    .getByRole('menuitem', { name: 'Pin Headers', exact: true })
    .click();
  await expect(streams.locator('.thead')).toHaveCSS('position', 'sticky');
  await page.setViewportSize({ width: 430, height: 932 });
  await page
    .getByRole('button', { name: 'Channel table settings', exact: true })
    .click();
  for (const name of [
    'EPG',
    'Group',
    'Restore all columns',
    'Unlock for Editing',
  ]) {
    await expect(page.getByRole('menuitem', { name, exact: true })).toHaveCount(
      0
    );
  }
  await expect(
    page.getByRole('menuitem', { name: 'Logo', exact: true })
  ).toBeVisible();
  await expect(
    page.getByRole('menuitem', { name: 'Enable reordering', exact: true })
  ).toBeVisible();
  await page.keyboard.press('Escape');
  await page.getByRole('tab', { name: 'Streams', exact: true }).click();
  await page
    .getByRole('button', { name: 'Stream table settings', exact: true })
    .click();
  for (const name of [
    'Name',
    'Group',
    'M3U',
    'TVG-ID',
    'Stats',
    'Reset to Default',
  ]) {
    await expect(page.getByRole('menuitem', { name, exact: true })).toHaveCount(
      0
    );
  }
  await expect(
    page.getByRole('menuitem', { name: 'Compact rows', exact: true })
  ).toBeVisible();
  await expect(streams.locator('.thead')).toHaveCSS('position', 'sticky');
});

test('all-matching stream selection links off-page IDs and retains destination across panes', async ({
  page,
  fixtureApp,
}) => {
  populate(fixtureApp);
  await page.setViewportSize({ width: 430, height: 932 });
  await page.goto('/channels');
  const channels = page.getByRole('table', { name: 'Channels', exact: true });
  await channels
    .getByRole('checkbox', {
      name: 'Select row Fixture channel 1',
      exact: true,
    })
    .check();
  await channels.locator('.tbody [data-row-id="1"]').click();
  await channels
    .locator('.tbody [data-row-id="1"]')
    .getByRole('button', { name: 'More channel actions', exact: true })
    .click();
  await page
    .getByRole('menuitem', { name: 'Link streams', exact: true })
    .click();
  const streams = page.getByRole('table', { name: 'Streams', exact: true });
  await streams
    .getByRole('checkbox', { name: 'Select all matching rows', exact: true })
    .check();
  await expect(
    page.locator('#streams-workspace-pane [data-selection-count]')
  ).toHaveAttribute('data-selection-count', '55');
  await page
    .getByRole('button', { name: 'Link selected streams', exact: true })
    .click();
  await expect.poll(() => fixtureApp.channels[0].streams.length).toBe(55);
  const patch = fixtureApp.requests.find(
    ({ method, path }) =>
      method === 'PATCH' && path === '/api/channels/channels/1/'
  );
  expect(patch.body.streams).toEqual(
    Array.from({ length: 55 }, (_, index) => index + 1)
  );
  expect(
    fixtureApp.requests.some(
      ({ path, query }) =>
        path === '/api/channels/streams/' &&
        new URLSearchParams(query).get('ids') === '51,52,53,54,55'
    )
  ).toBe(true);
  await page.getByRole('tab', { name: 'Channels', exact: true }).click();
  await expect(
    page.locator('.channel-streams-container .lucide-grip-horizontal')
  ).toHaveCount(0);
  await expect(
    page.getByRole('button', {
      name: 'Increase priority of Fixture stream 1',
      exact: true,
    })
  ).toHaveCSS('background-color', 'rgba(0, 0, 0, 0)');
  expect(
    (
      await page
        .getByRole('button', {
          name: 'Increase priority of Fixture stream 2',
          exact: true,
        })
        .boundingBox()
    ).x
  ).toBeLessThan(
    (
      await page
        .getByRole('button', { name: 'Unlink Fixture stream 2', exact: true })
        .boundingBox()
    ).x
  );
  await page
    .getByRole('button', {
      name: 'Increase priority of Fixture stream 2',
      exact: true,
    })
    .click();
  await expect.poll(() => fixtureApp.channels[0].streams[0].id).toBe(2);
  await page
    .getByRole('button', { name: 'Unlink Fixture stream 2', exact: true })
    .click();
  await expect
    .poll(() =>
      fixtureApp.channels[0].streams.some((stream) => stream.id === 2)
    )
    .toBe(false);
  // A second activation must not silently fall back to a sole checkbox selection.
  await channels.locator('.tbody [data-row-id="1"]').click();
  await expect(channels.locator('.tbody [data-row-id="1"]')).toHaveAttribute(
    'aria-expanded',
    'false'
  );
  await expect(
    channels.getByRole('checkbox', {
      name: 'Select row Fixture channel 1',
      exact: true,
    })
  ).not.toBeChecked();
});

test('desktop pane and column keyboard resizing preserve fitted headers and shared density', async ({
  page,
  fixtureApp,
}) => {
  populate(fixtureApp);
  await page.setViewportSize({ width: 1920, height: 1080 });
  await page.goto('/channels');
  const channels = page.getByRole('table', { name: 'Channels', exact: true });
  const streams = page.getByRole('table', { name: 'Streams', exact: true });
  await expect(channels.locator('.tbody [data-row-id="1"]')).toBeVisible();
  const before = await channels.locator('.thead').boundingBox();
  await channels
    .getByRole('separator', { name: 'Resize name column', exact: true })
    .focus();
  await page.keyboard.press('ArrowRight');
  const sash = page.getByRole('separator', {
    name: 'Resize Channels and Streams panes',
    exact: true,
  });
  await sash.focus();
  for (let index = 0; index < 20; index++)
    await page.keyboard.press('Shift+ArrowLeft');
  for (const table of [channels, streams]) {
    expect(
      await table.evaluate((el) => el.scrollWidth <= el.clientWidth + 1)
    ).toBe(true);
    expect((await table.locator('.thead').boundingBox()).y).toBe(before.y);
    expect((await table.locator('.thead').boundingBox()).height).toBe(
      before.height
    );
  }
  await page
    .getByRole('button', { name: 'Channel table settings', exact: true })
    .click();
  await page
    .getByRole('menuitem', { name: 'Compact rows', exact: true })
    .click();
  await expect(channels).toHaveClass(/table-size-compact/);
  await expect(streams).toHaveClass(/table-size-compact/);
  const channelHeight = (
    await channels.locator('.tbody [data-row-id="2"]').boundingBox()
  ).height;
  expect(
    (await streams.locator('.tbody [data-row-id="2"]').boundingBox()).height
  ).toBe(channelHeight);
});

test('channel ordering has an explicit non-drag command using destination IDs', async ({
  page,
  fixtureApp,
}) => {
  populate(fixtureApp);
  await page.setViewportSize({ width: 430, height: 932 });
  await page.goto('/channels');
  await page
    .getByRole('button', { name: 'Channel table settings', exact: true })
    .click();
  await page
    .getByRole('menuitem', { name: 'Enable reordering', exact: true })
    .click();
  const row = page
    .getByRole('table', { name: 'Channels', exact: true })
    .locator('.tbody [data-row-id="3"]');
  await expect(row).toBeVisible();
  await expect(page.locator('[data-row-drag-handle]')).toHaveCount(0);
  await page
    .getByRole('button', { name: 'Move Fixture channel 3 up', exact: true })
    .click();
  await expect
    .poll(
      () =>
        fixtureApp.requests.find(
          ({ path, method }) =>
            path === '/api/channels/channels/3/reorder/' && method === 'POST'
        )?.body
    )
    .toEqual({ insert_after_id: 1 });
});

test('phone multi-group and provider filters share query state and clear without moving the header', async ({
  page,
  fixtureApp,
}) => {
  populate(fixtureApp);
  await page.setViewportSize({ width: 430, height: 932 });
  await page.goto('/channels');
  await page.getByRole('tab', { name: 'Streams', exact: true }).click();
  const streams = page.getByRole('table', { name: 'Streams', exact: true });
  const top = (await streams.locator('.thead').boundingBox()).y;
  const openFilters = async () => {
    if (
      !(await page
        .getByRole('button', { name: 'Clear filters', exact: true })
        .isVisible())
    ) {
      await page
        .getByRole('button', { name: 'Stream filters', exact: true })
        .click();
    }
  };
  for (const group of ['News', 'Sports']) {
    await openFilters();
    await page
      .getByPlaceholder('Group', { exact: true })
      .filter({ visible: true })
      .click();
    await page.getByRole('option', { name: group, exact: true }).click();
    await expect
      .poll(() =>
        page.evaluate(
          () =>
            JSON.parse(sessionStorage.getItem('streams-table-filters'))
              ?.channel_group
        )
      )
      .toContain(group);
  }
  await page.keyboard.press('Escape');
  await openFilters();
  await page
    .getByPlaceholder('M3U', { exact: true })
    .filter({ visible: true })
    .click();
  await page
    .getByRole('option', { name: 'Fixture provider', exact: true })
    .click();
  await page.keyboard.press('Escape');
  await page.keyboard.press('Escape');
  await streams
    .getByPlaceholder('Name', { exact: true })
    .fill('Fixture stream 51');
  await expect
    .poll(() =>
      fixtureApp.requests.some(({ path, query }) => {
        const params = new URLSearchParams(query);
        return (
          path === '/api/channels/streams/' &&
          params.has('page') &&
          params.get('channel_group') === 'News,Sports' &&
          params.get('m3u_account') === '1' &&
          params.get('name') === 'Fixture stream 51'
        );
      })
    )
    .toBe(true);
  await expect(streams.locator('.tbody [data-row-id="51"]')).toBeVisible();
  await openFilters();
  await page
    .getByRole('button', { name: 'Clear filters', exact: true })
    .click();
  await page.keyboard.press('Escape');
  await expect(streams.getByPlaceholder('Name', { exact: true })).toHaveValue(
    ''
  );
  await expect
    .poll(() =>
      fixtureApp.requests.some(
        ({ path, query }) =>
          path === '/api/channels/streams/' &&
          new URLSearchParams(query).has('page') &&
          !new URLSearchParams(query).has('channel_group')
      )
    )
    .toBe(true);
  expect((await streams.locator('.thead').boundingBox()).y).toBe(top);
});

test('failed channel queries keep rows and selection with explicit retry and empty recovery', async ({
  page,
  fixtureApp,
}) => {
  populate(fixtureApp);
  await page.setViewportSize({ width: 430, height: 932 });
  await page.goto('/channels');
  const table = page.getByRole('table', { name: 'Channels', exact: true });
  await table
    .getByRole('checkbox', {
      name: 'Select row Fixture channel 1',
      exact: true,
    })
    .check();
  const top = (await table.locator('.thead').boundingBox()).y;
  fixtureApp.failures.push({
    path: '/api/channels/channels/',
    method: 'GET',
    status: 503,
    body: { detail: 'Fixture service unavailable' },
  });
  await table
    .getByPlaceholder('Name', { exact: true })
    .fill('No matching fixture');
  await page
    .getByRole('button', { name: 'Retry channels', exact: true })
    .click();
  await expect(
    page.getByText('No channels match the current filters.', { exact: true })
  ).toBeVisible();
  await expect(
    page.locator('#channels-workspace-pane [data-selection-count]')
  ).toHaveAttribute('data-selection-count', '1');
  await page
    .getByRole('button', { name: 'Clear channel filters', exact: true })
    .click();
  await expect(table.locator('.tbody [data-row-id="1"]')).toBeVisible();
  await expect(
    table.getByRole('checkbox', {
      name: 'Select row Fixture channel 1',
      exact: true,
    })
  ).toBeChecked();
  expect((await table.locator('.thead').boundingBox()).y).toBe(top);
});

for (const width of [430, 1440]) {
  test(`channel create and confirmed all-query deletion use the production commands at ${width}px`, async ({
    page,
    fixtureApp,
  }) => {
    populate(fixtureApp);
    await page.setViewportSize({ width, height: 932 });
    await page.goto('/channels');
    await page
      .getByRole('button', { name: 'Add Channel', exact: true })
      .click();
    const editor = page.getByRole('dialog', { name: 'Channels', exact: true });
    await editor
      .getByRole('textbox', { name: 'Channel Name', exact: true })
      .fill('Created fixture channel');
    await editor
      .getByLabel('Channel # (blank to auto-assign)', { exact: true })
      .fill('101.5');
    await editor.getByRole('button', { name: 'Submit', exact: true }).click();
    await expect(editor).toHaveCount(0);
    const create = fixtureApp.requests.find(
      ({ path, method }) =>
        path === '/api/channels/channels/' && method === 'POST'
    );
    expect(create.body.name).toBe('Created fixture channel');
    expect(create.body.channel_number).toBe(101.5);
    const channels = page.getByRole('table', { name: 'Channels', exact: true });
    await channels
      .getByRole('checkbox', { name: 'Select all matching rows', exact: true })
      .check();
    await expect(
      page.locator('#channels-workspace-pane [data-selection-count]')
    ).toHaveAttribute('data-selection-count', '56');
    if (
      !(await page
        .getByRole('button', { name: 'Delete selected channels', exact: true })
        .isVisible())
    ) {
      await page
        .getByRole('button', { name: 'Channel table settings', exact: true })
        .click();
      await page
        .getByRole('menuitem', {
          name: 'Delete selected channels',
          exact: true,
        })
        .click();
    } else
      await page
        .getByRole('button', { name: 'Delete selected channels', exact: true })
        .click();
    const confirmation = page.getByRole('dialog', {
      name: 'Confirm Bulk Channel Deletion',
      exact: true,
    });
    await expect(confirmation).toBeVisible();
    expect(fixtureApp.channels).toHaveLength(56);
    await confirmation
      .getByRole('button', { name: 'Delete', exact: true })
      .click();
    await expect.poll(() => fixtureApp.channels.length).toBe(0);
    const deletion = fixtureApp.requests.find(
      ({ path, method }) =>
        path === '/api/channels/channels/bulk-delete/' && method === 'DELETE'
    );
    expect(deletion.body.channel_ids).toHaveLength(56);
  });
}

for (const width of [320, 430, 768, 1440, 1920]) {
  test(`populated tables fit and retain selection at ${width}px`, async ({
    page,
    fixtureApp,
  }, testInfo) => {
    populate(fixtureApp);
    await page.setViewportSize({ width, height: 932 });
    await page.goto('/channels');
    const channels = page.getByRole('table', { name: 'Channels', exact: true });
    await expect(channels.locator('.tbody [data-row-id="1"]')).toBeVisible();
    await expect(channels).toHaveClass(/table-size-default/);
    if (width <= 430) {
      const sort = await channels
        .getByRole('button', { name: 'Sort channels by name', exact: true })
        .boundingBox();
      const reset = await channels
        .getByRole('button', { name: 'Reset Widths and Sorting', exact: true })
        .boundingBox();
      expect(reset.x - sort.x - sort.width).toBeGreaterThanOrEqual(8);
      expect(
        Math.abs(reset.y + reset.height / 2 - sort.y - sort.height / 2)
      ).toBeLessThanOrEqual(1);
    }
    const header = channels.locator('.thead');
    const before = await header.boundingBox();
    await channels
      .getByRole('checkbox', {
        name: 'Select row Fixture channel 1',
        exact: true,
      })
      .check();
    const after = await header.boundingBox();
    expect(after.y).toBe(before.y);
    expect(after.height).toBe(before.height);
    const row = channels.locator('.tbody [data-row-id="1"]');
    await row.focus();
    await page.keyboard.press('Enter');
    await expect(row).toHaveAttribute('aria-expanded', 'true');
    await expect(
      page
        .locator('.channel-streams-container')
        .getByRole('button', { name: 'Link streams', exact: true })
    ).toHaveCount(0);
    await row
      .getByRole('button', { name: 'More channel actions', exact: true })
      .click();
    await page
      .getByRole('menuitem', { name: 'Link streams', exact: true })
      .click();
    const streams = page.getByRole('table', { name: 'Streams', exact: true });
    await expect(streams).toBeVisible();
    if (width <= 430) {
      const sort = await streams
        .getByRole('button', { name: 'Sort streams by name', exact: true })
        .boundingBox();
      const reset = await streams
        .getByRole('button', { name: 'Reset Widths and Sorting', exact: true })
        .boundingBox();
      expect(reset.x - sort.x - sort.width).toBeGreaterThanOrEqual(8);
      expect(
        Math.abs(reset.y + reset.height / 2 - sort.y - sort.height / 2)
      ).toBeLessThanOrEqual(1);
    }
    await expect(
      streams.getByRole('checkbox', {
        name: 'Already linked: Fixture stream 1',
        exact: true,
      })
    ).toBeDisabled();
    expect(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= innerWidth
      )
    ).toBe(true);
    expect(
      await page.evaluate(
        () => document.documentElement.scrollHeight <= innerHeight + 1
      )
    ).toBe(true);
    expect(
      await page
        .locator('.workspace-pagination:visible')
        .last()
        .evaluate((el) => el.getBoundingClientRect().bottom <= innerHeight)
    ).toBe(true);
    for (const table of [channels, streams]) {
      if (await table.isVisible()) {
        const geometry = await table.evaluate((el) => ({
          width: el.clientWidth,
          scroll: el.scrollWidth,
          overflowing: [...el.querySelectorAll('*')]
            .filter(
              (child) =>
                child.getBoundingClientRect().right >
                el.getBoundingClientRect().right + 1
            )
            .slice(0, 5)
            .map((child) => ({
              tag: child.tagName,
              cls: child.className,
              text: child.textContent?.slice(0, 60),
            })),
        }));
        expect(geometry.scroll, JSON.stringify(geometry)).toBeLessThanOrEqual(
          geometry.width + 1
        );
      }
    }
    await testInfo.attach(`workspace-${width}`, {
      body: await page.screenshot({
        path: `/private/var/folders/4k/wt2mn11578g0j4hv37tb77th0000gn/T/opencode/stage02-${width}-${testInfo.project.name}.png`,
      }),
      contentType: 'image/png',
    });
  });
}

test('workspace retains desktop collapse and split while mobile can reach Streams', async ({
  page,
  fixtureApp,
}) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto('/channels');
  await expect(
    page.getByRole('button', { name: 'Collapse Streams', exact: true })
  ).toBeVisible();
  await page
    .getByRole('button', { name: 'Collapse Streams', exact: true })
    .click();
  await expect(
    page.getByRole('button', { name: 'Restore Streams', exact: true })
  ).toBeVisible();
  const restore = page.getByRole('button', {
    name: 'Restore Streams',
    exact: true,
  });
  await expect(restore).not.toHaveCSS('background-color', 'rgba(0, 0, 0, 0)');
  await expect(page.locator('.channels-workspace .sash:visible')).toHaveCount(
    0
  );
  const restoreBounds = await restore.boundingBox();
  const labelBounds = await restore
    .locator('.mantine-Button-label')
    .boundingBox();
  expect(labelBounds.y).toBeGreaterThanOrEqual(restoreBounds.y + 10);
  expect(labelBounds.y + labelBounds.height).toBeLessThanOrEqual(
    restoreBounds.y + restoreBounds.height - 10
  );
  await expect(restore.locator('.lucide-panel-right-open')).toBeVisible();
  await expect(restore).toContainText('Restore Streams');
  const split = await page.evaluate(() =>
    localStorage.getItem('channels-splitter-sizes')
  );
  await page.setViewportSize({ width: 430, height: 932 });
  await page.getByRole('tab', { name: 'Streams', exact: true }).click();
  await expect(
    page.getByRole('button', { name: 'Add Individual Stream' })
  ).toBeVisible();
  await page.getByRole('tab', { name: 'Channels', exact: true }).click();
  await page.setViewportSize({ width: 1440, height: 900 });
  await expect(
    page.getByRole('button', { name: 'Restore Streams', exact: true })
  ).toBeVisible();
  expect(
    await page.evaluate(() => localStorage.getItem('channels-splitter-sizes'))
  ).toBe(split);
  await page.reload();
  await expect(
    page.getByRole('button', { name: 'Restore Streams', exact: true })
  ).toBeVisible();
  expect(fixtureApp.user.user_level).toBe(10);
});

for (const width of [430, 1440]) {
  test(`complete channel editor retains its draft and nested focus at ${width}px`, async ({
    page,
    fixtureApp,
  }) => {
    populate(fixtureApp);
    await page.setViewportSize({ width, height: 932 });
    await page.goto('/channels');
    await page
      .getByRole('button', { name: 'Add Channel', exact: true })
      .click();
    const editor = page.getByRole('dialog', { name: 'Channels', exact: true });
    const name = editor.getByRole('textbox', {
      name: 'Channel Name',
      exact: true,
    });
    await name.fill('Retained channel draft');
    for (const label of [
      'Channel # (blank to auto-assign)',
      'TVG-ID',
      'Gracenote StationId',
      'Stream Profile',
      'User Level Access',
    ]) {
      await expect(editor.getByLabel(label, { exact: true })).toBeVisible();
    }
    for (const label of ['Radio', 'Mature Content', 'Hidden']) {
      await editor.getByText(label, { exact: true }).click();
      await expect(
        editor.getByRole('switch', { name: label, exact: true })
      ).toBeChecked();
    }
    await editor
      .getByRole('button', { name: 'Create channel group', exact: true })
      .click();
    const group = page.getByRole('dialog', {
      name: 'Channel Group',
      exact: true,
    });
    await group
      .getByRole('textbox', { name: 'Name', exact: true })
      .fill('Nested group draft');
    await page.setViewportSize({
      width: width === 430 ? 1440 : 430,
      height: 700,
    });
    await expect(name).toHaveValue('Retained channel draft');
    await page.keyboard.press('Escape');
    await expect(group).toHaveCount(0);
    await expect(editor).toBeVisible();
    await expect(
      editor.getByRole('button', { name: 'Create channel group', exact: true })
    ).toBeFocused();
    await editor
      .getByRole('button', { name: 'Create channel logo', exact: true })
      .click();
    const logo = page.getByRole('dialog', { name: 'Add Logo', exact: true });
    await expect(logo).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(logo).toHaveCount(0);
    await expect(name).toHaveValue('Retained channel draft');
    await expect(
      editor.getByRole('button', { name: 'Create channel logo', exact: true })
    ).toBeFocused();
    await expect(editor.locator('[data-autofocus]')).toHaveCount(1);
    await page.keyboard.press('Tab');
    await expect(
      editor.getByRole('textbox', { name: 'TVG-ID', exact: true })
    ).toBeFocused();
    expect(
      fixtureApp.requests.filter(
        ({ method, path }) =>
          path.startsWith('/api/channels/') &&
          ['POST', 'PATCH', 'DELETE'].includes(method)
      )
    ).toHaveLength(0);
    expect(
      await editor.evaluate((el) => el.scrollWidth <= el.clientWidth + 1)
    ).toBe(true);
  });
}
