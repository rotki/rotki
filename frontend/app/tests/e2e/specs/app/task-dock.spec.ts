import { cleanupContext, createLoggedInContext, type SharedTestContext, test } from '../../fixtures/test-fixtures';
import { HeldTasks } from '../../helpers/held-tasks';
import { RotkiApp } from '../../pages/rotki-app';
import { TaskDockPage } from '../../pages/task-dock-page';

const AIRDROPS = 'Airdrops';
const ALL_BALANCES = 'All balances';

function isAsyncQuery(url: URL, path: string): boolean {
  return url.pathname.endsWith(path) && url.searchParams.get('async_query') === 'true';
}

/**
 * The snapshot query of the Force save, and not the one the login load declares under its balance
 * refresh: holding that one too keeps the refresh running, a third stoppable job in every prompt.
 */
function isForcedSave(url: URL): boolean {
  return isAsyncQuery(url, '/api/1/balances') && url.searchParams.get('save_data') === 'true';
}

test.describe.serial('task dock', () => {
  let ctx: SharedTestContext;
  let dock: TaskDockPage;
  let held: HeldTasks;

  test.beforeAll(async ({ browser, request }) => {
    ctx = await createLoggedInContext(browser, request, { disableModules: true });
    const page = ctx.sharedPage;
    dock = new TaskDockPage(page);
    held = new HeldTasks(page);

    await held.install();
    await held.hold('airdrops', url => url.pathname.endsWith('/api/1/blockchains/eth/airdrops'));
    await held.hold('balances', isForcedSave);

    await page.route('**/api/1/airdrops/metadata', async route => route.fulfill({ json: { message: '', result: [] } }));
  });

  test.afterAll(async () => {
    await cleanupContext(ctx);
  });

  test('offers Stop all for two stoppable jobs, and cancelling the prompt keeps them running', async () => {
    const page = ctx.sharedPage;
    await page.getByTestId('snapshot-action').click();
    await page.getByRole('button', { name: 'Force save' }).click();
    await RotkiApp.navigateTo(page, 'airdrops');

    await dock.openPanel();
    await dock.expectRow(AIRDROPS, 'running');
    await dock.expectRow(ALL_BALANCES, 'running');
    await dock.expectStopAllOffered(true);

    await dock.stopAll();
    await dock.expectStopAllPrompt('This stops 2 refreshes and syncs.');
    await dock.keepAllRunning();

    await dock.expectRow(AIRDROPS, 'running');
    await dock.expectRow(ALL_BALANCES, 'running');
    await held.expectCancelled([]);
  });

  test('stops both running jobs', async () => {
    await dock.stopAll();
    await dock.expectStopAllPrompt('This stops 2 refreshes and syncs.');
    await dock.confirmStopAll();

    await held.expectCancelled(['airdrops', 'balances']);
    await dock.expectRow(AIRDROPS, 'cancelled');
    await dock.expectRow(ALL_BALANCES, 'cancelled');
    await dock.expectStopAllOffered(false);
  });
});
