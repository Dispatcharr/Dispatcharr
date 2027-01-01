import { test, expect } from './fixtures.js';

test('desktop intent survives phone navigation and settings drill-down', async ({ page, fixtureApp }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto('/settings#ui-settings');
  await expect(page.getByRole('button', { name: 'Collapse sidebar' })).toBeVisible();
  await expect(page.locator('#application-navigation')).toHaveCSS('width', '220px');
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.getByRole('button', { name: 'Open navigation' })).toBeVisible();
  await expect(page.locator('#application-navigation')).toHaveAttribute('inert');
  await page.getByRole('button', { name: 'Open navigation' }).click();
  await expect(page.getByRole('button', { name: 'Close navigation' })).toBeFocused();
  await page.keyboard.press('Escape');
  await expect(page.getByRole('button', { name: 'Back', exact: true })).not.toBeVisible();
  await page.keyboard.press('Escape');
  await expect(page.getByRole('button', { name: 'Open navigation' })).toBeFocused();
  await page.setViewportSize({ width: 1440, height: 900 });
  await expect(page.getByRole('button', { name: 'Collapse sidebar' })).toBeVisible();
  expect(await page.evaluate(() => JSON.parse(localStorage.getItem('dispatcharr_sidebar_open')))).toBe(true);
  expect(fixtureApp.requests.length).toBeGreaterThan(0);
});

for (const width of [320, 360, 390, 768, 1024, 1440, 1920]) {
  test(`first-run and login fit at ${width}px without focus zoom fonts`, async ({ page, fixtureApp }) => {
    fixtureApp.authenticated = false;
    fixtureApp.firstRun = true;
    await page.addInitScript(() => {
      localStorage.removeItem('accessToken');
      localStorage.removeItem('refreshToken');
    });
    await page.setViewportSize({ width, height: width < 400 ? 500 : 900 });
    await page.goto('/login');
    await expect(page.getByRole('button', { name: 'Create Account', exact: true })).toBeVisible();
    await page.getByRole('textbox', { name: 'Username', exact: true }).fill('retained draft');
    await page.setViewportSize({ width: Math.max(320, width - 20), height: 360 });
    await expect(page.getByRole('textbox', { name: 'Username', exact: true })).toHaveValue('retained draft');
    await expect(page.getByRole('textbox', { name: 'Username', exact: true })).toHaveCount(1);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    if (width <= 768) {
      expect(await page.getByRole('textbox', { name: 'Username', exact: true }).evaluate((el) => parseFloat(getComputedStyle(el).fontSize))).toBeGreaterThanOrEqual(16);
    }
    await page.getByRole('button', { name: 'Remote setup help' }).click();
    await expect(page.getByRole('dialog')).toBeVisible();
    const bounds = await page.getByRole('dialog').boundingBox();
    expect(bounds.width).toBeLessThanOrEqual(page.viewportSize().width);
    await page.keyboard.press('Escape');
    await expect(page.getByRole('button', { name: 'Remote setup help' })).toBeFocused();
  });
}

test('session density preserves rollback data and reaches production tables', async ({ page, fixtureApp }) => {
  await page.addInitScript(() => {
    localStorage.setItem('table-preferences', JSON.stringify({ headerPinned: true, tableSize: 'compact' }));
    localStorage.setItem('table-size', JSON.stringify('large'));
  });
  await page.goto('/settings#ui-settings');
  await expect(page.getByText('Table Size', { exact: true })).toBeVisible();
  const density = page.getByRole('textbox', { name: 'Table Size' });
  await expect(density).toHaveValue('Default');
  await density.click();
  await page.getByRole('option', { name: 'Compact', exact: true }).click();
  await page.reload();
  await expect(density).toHaveValue('Compact');
  expect(await page.evaluate(() => JSON.parse(localStorage.getItem('table-preferences')).tableSize)).toBe('compact');
  expect(await page.evaluate(() => JSON.parse(sessionStorage.getItem('dispatcharr_table_density')))).toBe('compact');
  expect(fixtureApp.user.user_level).toBe(10);
});

for (const role of [
  { name: 'administrator', level: 10, properties: {}, dvr: true, vod: true },
  { name: 'standard', level: 1, properties: {}, dvr: true, vod: true },
  { name: 'no DVR', level: 1, properties: { dvr_access: 'none' }, dvr: false, vod: true },
  { name: 'movies only', level: 1, properties: { vod_series_enabled: false }, dvr: true, vod: true },
  { name: 'series only', level: 1, properties: { vod_movies_enabled: false }, dvr: true, vod: true },
  { name: 'no VOD', level: 1, properties: { vod_movies_enabled: false, vod_series_enabled: false }, dvr: true, vod: false },
]) {
  test(`${role.name} keeps the same gated navigation in phone overlay`, async ({ page, fixtureApp }) => {
    fixtureApp.user = { ...fixtureApp.user, user_level: role.level, custom_properties: role.properties };
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto('/settings#ui-settings');
    await page.getByRole('button', { name: 'Open navigation' }).click();
    // The deep link opens Settings; return to the same primary navigation.
    await page.getByRole('button', { name: 'Back', exact: true }).click();
    await expect(page.getByRole('link', { name: 'DVR', exact: true })).toHaveCount(role.dvr ? 1 : 0);
    await expect(page.getByRole('link', { name: 'VODs', exact: true })).toHaveCount(role.vod ? 1 : 0);
    await expect(page.getByRole('link', { name: 'M3U & EPG Manager', exact: true })).toHaveCount(role.level === 10 ? 1 : 0);
    await expect(page.getByRole('button', { name: 'Sign out', exact: true })).toBeVisible();
  });
}

test('user editor stays mounted with its draft and focus through continuous resize', async ({ page, fixtureApp }) => {
  await page.goto('/settings#ui-settings');
  await page.getByRole('button', { name: 'Open user form' }).click();
  const editor = page.getByRole('dialog', { name: 'User', exact: true });
  const username = editor.getByRole('textbox', { name: 'Username', exact: true });
  await username.fill('one retained draft');
  await username.focus();
  for (const width of [1440, 1024, 768, 650, 430, 390, 360, 320, 1440]) {
    await page.setViewportSize({ width, height: 700 });
    await expect(editor).toHaveCount(1);
    await expect(username).toHaveValue('one retained draft');
    await expect(username).toBeFocused();
    expect((await editor.boundingBox()).width).toBeLessThanOrEqual(width);
  }
  expect(fixtureApp.requests.filter(({ method }) => method === 'PATCH')).toHaveLength(0);
  await page.keyboard.press('Escape');
  await expect(page.getByRole('button', { name: 'Open user form' })).toBeFocused();
});

test('nested server groups exercise priority details, commands, focus and session density', async ({ page, fixtureApp }) => {
  await page.setViewportSize({ width: 320, height: 640 });
  await page.addInitScript(() => sessionStorage.setItem('dispatcharr_table_density', JSON.stringify('compact')));
  await page.goto('/sources');
  await page.getByRole('button', { name: 'Server Groups', exact: true }).click();
  const manager = page.getByRole('dialog', { name: 'Server Groups', exact: true });
  const table = manager.getByRole('table', { name: 'Server groups', exact: true });
  await expect(table).toHaveAttribute('data-responsive', 'true');
  await expect(table).toHaveClass(/table-size-compact/);
  const details = table.locator('.responsive-details-toggle');
  await details.click();
  await expect(details).toHaveAttribute('aria-expanded', 'true');
  await expect(table.locator('[data-column-id="accountCount"]').last()).toBeVisible();
  await table.getByRole('button', { name: /^Edit Fixture/ }).click();
  const editor = page.getByRole('dialog', { name: 'Server Group', exact: true });
  await editor.getByRole('textbox', { name: 'Name', exact: true }).fill('nested retained draft');
  await page.setViewportSize({ width: 1440, height: 900 });
  await expect(editor.getByRole('textbox', { name: 'Name', exact: true })).toHaveValue('nested retained draft');
  await page.keyboard.press('Escape');
  await expect(editor).toHaveCount(0);
  await expect(manager).toBeVisible();
  await expect(table.getByRole('button', { name: /^Edit Fixture/ })).toBeFocused();
  await page.setViewportSize({ width: 320, height: 640 });
  await expect(details).toHaveAttribute('aria-expanded', 'true');
  await details.click();
  await expect(table.locator('[data-column-id="accountCount"]').last()).toBeHidden();
  await table.getByRole('button', { name: /^Delete Fixture/ }).click();
  const confirmation = page.getByRole('dialog', { name: 'Confirm Server Group Deletion' });
  await expect(confirmation).toBeVisible();
  await confirmation.getByRole('button', { name: 'Cancel' }).click();
  expect(fixtureApp.requests.filter(({ method }) => method === 'DELETE')).toHaveLength(0);
});

test('notification full text remains readable within a phone viewport', async ({ page, fixtureApp }) => {
  const message = `Complete notification ${'long-value-'.repeat(40)}`;
  fixtureApp.notifications = [{
    id: 1, title: 'Fixture notification', message,
    notification_type: 'info', priority: 'normal', is_dismissed: false,
    created_at: '2027-01-01T00:00:00Z',
  }];
  await page.setViewportSize({ width: 320, height: 640 });
  await page.goto('/settings#ui-settings');
  await page.getByRole('button', { name: 'Open navigation' }).click();
  await page.getByRole('button', { name: 'Notifications', exact: true }).click();
  await expect(page.getByText(message, { exact: true })).toBeVisible();
  const dropdown = page.getByRole('dialog', { name: 'Notifications', exact: true });
  expect((await dropdown.boundingBox()).width).toBeLessThanOrEqual(320);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.keyboard.press('Escape');
  await expect(page.getByRole('button', { name: 'Notifications', exact: true })).toBeFocused();
});

test('approved navigation geometry, colors, customization and reduced motion', async ({ page, fixtureApp }, testInfo) => {
  fixtureApp.user.custom_properties = {
    hiddenNav: ['stats'],
    pinnedPlugins: ['fixture-plugin'],
  };
  fixtureApp.plugins = [{ key: 'fixture-plugin', name: 'Fixture Plugin', missing: false }];
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto('/settings#ui-settings');
  await page.getByRole('button', { name: 'Back', exact: true }).click();
  await expect(page.getByRole('link', { name: 'Stats', exact: true })).toHaveCount(0);
  await expect(page.getByRole('link', { name: 'Fixture Plugin', exact: true })).toBeVisible();
  const sidebar = page.locator('#application-navigation');
  await expect(sidebar).toHaveCSS('background-color', 'rgb(26, 26, 30)');
  await expect(page.getByRole('link', { name: 'Channels', exact: true }).locator('p').first()).toHaveCSS('font-size', '13px');
  await expect(page.getByRole('link', { name: 'Channels', exact: true }).locator('svg')).toHaveAttribute('width', '17');
  await testInfo.attach('wide-expanded-navigation', { body: await page.screenshot(), contentType: 'image/png' });
  await page.getByRole('button', { name: 'Collapse sidebar' }).click();
  await expect(sidebar).toHaveCSS('width', '60px');
  await page.setViewportSize({ width: 390, height: 844 });
  await page.getByRole('button', { name: 'Open navigation' }).click();
  await expect(page.getByRole('link', { name: 'Fixture Plugin', exact: true })).toBeVisible();
  await expect(sidebar).toHaveCSS('transition-duration', '0s');
  await testInfo.attach('phone-navigation', { body: await page.screenshot(), contentType: 'image/png' });
  await page.getByRole('button', { name: 'Close navigation' }).click();
  await page.setViewportSize({ width: 1440, height: 900 });
  await expect(page.getByRole('button', { name: 'Expand sidebar' })).toBeVisible();
  expect(await page.evaluate(() => JSON.parse(localStorage.getItem('dispatcharr_sidebar_open')))).toBe(false);
});
