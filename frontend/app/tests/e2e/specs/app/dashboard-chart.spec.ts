import { expect } from '@playwright/test';
import { cleanupContext, createLoggedInContext, test } from '../../fixtures/test-fixtures';
import { VIEWPORTS } from '../../helpers/constants';
import { HeldTasks } from '../../helpers/held-tasks';

test('keeps the pending exchange rate notice above the live chart caption', async ({ browser, request }) => {
  const ctx = await createLoggedInContext(browser, request, { disableModules: true, formLogin: true });
  const { app, sharedPage: page } = ctx;
  try {
    const held = new HeldTasks(page);
    await held.install();
    await held.hold('rates', url => url.pathname === '/api/1/balances/historical/asset/prices');

    const yesterday = Math.floor(Date.now() / 1000) - 86_400;
    await page.route('**/api/1/statistics/netvalue?*', async route => route.fulfill({
      json: { message: '', result: { data: ['100'], times: [yesterday] } },
    }));
    await page.route('**/api/1/assets/prices/historical', async route => route.fulfill({
      json: { message: '', result: { assets: {}, target_asset: route.request().postDataJSON().target_asset } },
    }));
    await page.route('**/api/1/balances/historical/current', async route => route.fulfill({
      json: { message: '', result: { entries: [], has_history: true, processing_required: false, stale: false } },
    }));
    await page.route('**/api/1/settings', async (route) => {
      const response = await route.fetch();
      const json: { result: { have_premium: boolean } } = await response.json();
      json.result.have_premium = true;
      await route.fulfill({ json, response });
    });

    await app.changeCurrency('EUR');
    const notice = page.getByTestId('net-value-rate-status-pending');
    const caption = page.getByTestId('overall-balances-chart-queried');
    await expect(notice).toBeVisible();
    await expect(caption).toBeVisible();
    for (const { height, width } of VIEWPORTS) {
      await page.setViewportSize({ height, width });
      const bottom = await notice.evaluate(el => el.getBoundingClientRect().bottom);
      const top = await caption.evaluate(el => el.getBoundingClientRect().top);
      expect(top, `chart caption at ${width}px`).toBeGreaterThanOrEqual(bottom);
    }
  }
  finally {
    await cleanupContext(ctx);
  }
});
