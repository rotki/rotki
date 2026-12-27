import { Buffer } from 'node:buffer';
import { execFileSync } from 'node:child_process';
import { readFile } from 'node:fs/promises';
import path from 'node:path';
import process from 'node:process';
import { expect, type Page } from '@playwright/test';
import { backendUrl } from '../../../../playwright.config';
import { cleanupContext, createLoggedInContext, type SharedTestContext, test } from '../../fixtures/test-fixtures';
import { TEST_TIMEOUT_STANDARD } from '../../helpers/constants';
import { RotkiApp } from '../../pages/rotki-app';

const enabled = process.env.ROTKI_ACCOUNTING_UPDATE === 'True';

async function openAnnualClose(page: Page): Promise<void> {
  await RotkiApp.navigateTo(page, 'history', 'history-pnl');
  await expect(page.getByTestId('pnl-annual-close')).toHaveCount(0);
  await page.getByTestId('pnl-annual-setup').click();
  const toggle = page.getByTestId('annual-close-switch').getByRole('checkbox');
  await expect(toggle).not.toBeChecked();
  await toggle.check();
  await page.getByTestId('annual-close-open').click();
  await expect(page.getByTestId('annual-form')).toBeVisible();
}

async function upload(page: Page, field: string, csv: string): Promise<void> {
  const section = page.getByTestId(`annual-${field}-csv`);
  await section.locator('input[type=file]').setInputFiles({
    buffer: Buffer.from(csv),
    mimeType: 'text/csv',
    name: `${field}.csv`,
  });
  await expect(section.locator('textarea')).toHaveValue(csv);
}

async function opening(page: Page, quantity: number): Promise<void> {
  await page.getByTestId('annual-year').locator('input').fill('2022');
  await page.getByTestId('annual-opening').getByRole('combobox').click();
  await page.getByText('Two opening CSVs', { exact: true }).click();
  await upload(page, 'positions', `location,address,asset,amount,eur cost basis\nkraken,Example,ETH,${quantity},1000`);
  await upload(page, 'costs', 'asset,avg cost,original avg cost,amount,depreciated\nETH,1000,1000,2,false');
}

async function closeAt(page: Page, timestamp: number, price: number): Promise<void> {
  await page.getByText('Import prices, mappings or event overrides (optional)', { exact: true }).click();
  await upload(page, 'prices', `asset,timestamp,price,reason\nETH,${timestamp},${price},Closing quote`);
  await page.getByTestId('annual-calculate').click();
  await expect(page.getByTestId('annual-status')).toHaveText('Unapproved');
}

async function downloadCsvRevision(page: Page, year: number, directory: string): Promise<{ identifier: number; manifest: unknown }> {
  const heading = await page.getByTestId('annual-review')
    .getByRole('heading', { name: new RegExp(`^${year} · Revision #\\d+$`) })
    .innerText();
  const identifier = Number(heading.slice(heading.indexOf('#') + 1));
  const downloaded = page.waitForEvent('download');
  await page.getByTestId('annual-download').click();
  const archive = await downloaded;
  expect(archive.suggestedFilename()).toBe(`rotki_annual_close_${year}_${identifier}.zip`);
  execFileSync('uv', ['run', '--no-sync', 'python', '-m', 'zipfile', '-e', await archive.path(), directory]);
  const manifest: unknown = JSON.parse(await readFile(path.join(directory, 'manifest.json'), 'utf8'));
  expect(manifest).toMatchObject({
    identifier,
    opening: 'csv',
    parent_id: null,
    policy: 'lower_of_cost',
    year,
  });
  return { identifier, manifest };
}

async function checkApprovedSchedules(directory: string): Promise<void> {
  expect(await readFile(path.join(directory, 'main.csv'), 'utf8')).toContain('Example reward');
  expect((await readFile(path.join(directory, 'pnl_sums.csv'), 'utf8')).split(/\r?\n/)).toContain('total_pnl,1500,total');
  expect((await readFile(path.join(directory, 'cost_data.csv'), 'utf8')).trimEnd().split(/\r?\n/)).toEqual([
    'asset,avg cost,original avg cost,amount,depreciated,carry,outstanding',
    'ETH,900,1200,2,true,1800,600',
  ]);
}

test.describe('annual close', () => {
  let ctx: SharedTestContext;
  let page: Page;

  test.beforeEach(async ({ browser, request }) => {
    ctx = await createLoggedInContext(browser, request, { disableModules: true, formLogin: true });
    page = ctx.sharedPage;
  });

  test.afterEach(async () => {
    await cleanupContext(ctx);
  });

  test.describe('without the accounting update', () => {
    test.skip(enabled, 'Requires the default build');

    test('redirects bookmarks to history and denies the API to a logged-in user', async () => {
      await page.goto('/#/history/pnl/annual');
      await expect(page.getByTestId('history-events-container')).toBeVisible();
      await expect(page).toHaveURL(/#\/history\/events\/?(?:\?.*)?$/);
      await expect(page.getByRole('link', { exact: true, name: 'History' })).toHaveAttribute('href', /^#\/history\/events\/?$/);
      await expect(page.locator('[data-testid=navigation][data-key="history-pnl"]')).toHaveCount(0);
      await expect(page.getByTestId('annual-form')).toHaveCount(0);
      const response = await ctx.sharedRequest.get(`${backendUrl}/api/1/annual-close`);
      expect(response.status()).toBe(404);
      expect(await response.json()).toMatchObject({ message: 'Annual close is disabled' });
      await page.goto('/#/settings/accounting');
      await expect(page.getByTestId('settings-search')).toBeVisible();
      await expect(page.getByTestId('annual-close-switch')).toHaveCount(0);
    });
  });

  test.describe('with the accounting update', () => {
    test.skip(!enabled, 'Run with ROTKI_ACCOUNTING_UPDATE=True on both the app and backend');

    test('finds annual close by purpose and redirects bookmarks without opting in', async () => {
      const annualRequests: string[] = [];
      page.on('request', (request) => {
        if (request.url().includes('/api/1/annual-close'))
          annualRequests.push(request.method());
      });
      const toggle = page.getByTestId('annual-close-switch').getByRole('checkbox');
      for (const term of ['company accounting', 'moving average cost']) {
        await page.keyboard.press('ControlOrMeta+/');
        await page.getByPlaceholder('Search pages, settings and assets…').fill(term);
        await page.getByRole('option').filter({ hasText: 'Annual close' }).click();
        await expect(toggle).toBeInViewport();
        await expect(toggle).not.toBeChecked();
        await expect(page.getByTestId('annual-close-open')).toHaveCount(0);
        await page.getByTestId('wallet-based-cost-tracking-switch').scrollIntoViewIfNeeded();
        await expect(toggle).not.toBeInViewport();
      }
      const search = page.getByTestId('settings-search');
      await search.click();
      await search.locator('input').fill('year end');
      await page.getByRole('option').filter({ hasText: 'Company accounting' }).click();
      await expect(toggle).toBeInViewport();
      await page.goto('/#/history/pnl/annual');
      await expect(page).toHaveURL(/#\/settings\/accounting\/?#setting-annual-close$/);
      await expect(toggle).not.toBeChecked();
      await expect(page.getByTestId('annual-form')).toHaveCount(0);
      expect(annualRequests).toEqual([]);
      expect((await ctx.sharedRequest.get(`${backendUrl}/api/1/annual-close`)).status()).toBe(404);

      await toggle.check();
      await expect(page.getByTestId('annual-close-open')).toBeVisible();
      await RotkiApp.navigateTo(page, 'history', 'history-pnl');
      await page.getByTestId('pnl-annual-close').click();
      await expect(page.getByTestId('annual-form')).toBeVisible();
      expect(annualRequests).toEqual(['GET']);
    });

    test('blocks approval when the opening positions and cost schedule disagree', async () => {
      await openAnnualClose(page);
      await opening(page, 3);
      await page.getByTestId('annual-calculate').click();
      await expect(page.getByTestId('annual-blocking')).toBeVisible();
      await expect(page.getByText('ETH opening quantities differ: positions 3, schedule 2')).toBeVisible();
      await expect(page.getByTestId('annual-approve')).toBeDisabled();
      await expect(page.getByTestId('annual-rollover')).toHaveCount(0);
    });

    test('recovers the same write-down from an approved close and its exported balances', async () => {
      test.setTimeout(TEST_TIMEOUT_STANDARD);
      await openAnnualClose(page);
      const metrics = page.getByTestId('annual-review').locator('dl');

      await opening(page, 2);
      await page.getByText('Import manual corrections (optional)', { exact: true }).click();
      await upload(page, 'adjustments', [
        'timestamp,location,address,protocol,asset,amount,direction,price,category,treatment,reason',
        '1654041600,kraken,Example,,ETH,1,in,1600,reward,income,Example reward',
        '1661990400,kraken,Example,,ETH,1,out,1700,payment,payment,Example purchase',
      ].join('\n'));
      await page.getByTestId('annual-calculate').click();
      await expect(metrics).toContainText(/Total PnL\s*2,100\.00\s*€/);

      await page.getByTestId('annual-adjust').click();
      await page.getByTestId('annual-policy').getByRole('combobox').click();
      await page.getByText('Lower of cost or market', { exact: true }).click();
      await closeAt(page, 1672531200, 900);
      await expect(metrics).toContainText(/Write-down\s*600\.00\s*€/);
      await expect(metrics).toContainText(/Total PnL\s*1,500\.00\s*€/);
      await expect(page.getByTestId('annual-comparison')).toContainText('No economic changes in the journal');

      await page.getByTestId('annual-approve').click();
      await page.getByTestId('inline-confirm-accept').click();
      await expect(page.getByTestId('annual-status')).toHaveText('Approved');
      const directory = test.info().outputPath('approved');
      const { identifier, manifest } = await downloadCsvRevision(page, 2022, directory);
      expect(manifest).toMatchObject({ approved: true, event_pnl: '2100', loss: '600', total_pnl: '1500' });
      await checkApprovedSchedules(directory);

      await page.reload();
      await expect(page.getByTestId('annual-status')).toHaveText('Approved');
      await page.getByTestId('annual-close-settings').click();
      const toggle = page.getByTestId('annual-close-switch').getByRole('checkbox');
      await toggle.uncheck();
      await expect(toggle).toBeEnabled();
      await expect(page.getByTestId('annual-close-open')).toHaveCount(0);
      expect((await ctx.sharedRequest.get(`${backendUrl}/api/1/annual-close`)).status()).toBe(404);
      await toggle.check();
      await page.getByTestId('annual-close-open').click();
      await expect(page.getByTestId('annual-status')).toHaveText('Approved');
      const parent = `2022 · Revision #${identifier}`;
      await expect(page.getByRole('heading', { name: parent, exact: true })).toBeVisible();
      await page.getByTestId('annual-rollover').click();
      await expect(page.getByTestId('annual-year').locator('input')).toHaveValue('2023');
      await expect(page.getByTestId('annual-parent')).toContainText(parent);
      await closeAt(page, 1704067200, 1200);
      await expect(page.getByText(`Opening · ${parent}`, { exact: true })).toBeVisible();
      await expect(metrics).toContainText(/Event PnL\s*0\.00\s*€/);
      await expect(metrics).toContainText(/Reversal\s*600\.00\s*€/);
      await expect(metrics).toContainText(/Total PnL\s*600\.00\s*€/);
      const linked = await metrics.innerText();

      await page.getByTestId('annual-new').click();
      await page.getByTestId('annual-year').locator('input').fill('2023');
      await page.getByTestId('annual-opening').getByRole('combobox').click();
      await page.getByText('Two opening CSVs', { exact: true }).click();
      await page.getByTestId('annual-positions-csv').locator('input[type=file]').setInputFiles(path.join(directory, 'location_sums.csv'));
      await page.getByTestId('annual-costs-csv').locator('input[type=file]').setInputFiles(path.join(directory, 'cost_data.csv'));
      await page.getByTestId('annual-policy').getByRole('combobox').click();
      await page.getByText('Lower of cost or market', { exact: true }).click();
      await closeAt(page, 1704067200, 1200);
      await expect(page.getByText('Opening · Two opening CSVs', { exact: true })).toBeVisible();
      await expect(metrics).toHaveText(linked, { useInnerText: true });
      await expect(page.getByTestId('annual-approve')).toBeEnabled();
      const reimported = await downloadCsvRevision(page, 2023, test.info().outputPath('reimported'));
      expect(reimported.manifest).toMatchObject({ approved: false, event_pnl: '0', reversal: '600', total_pnl: '600' });
    });
  });
});
