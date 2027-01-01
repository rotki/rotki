import { expect, type Request, type Response } from '@playwright/test';
import { cleanupContext, createLoggedInContext, type SharedTestContext, test } from '../../fixtures/test-fixtures';
import { confirmInline } from '../../helpers/utils';
import { TagManagerPage } from '../../pages/tag-manager';

/** Exposed to the confirmation button by Playwright. */
declare function markLogoutConfirmed(): void;

/**
 * A request the app sent, without the query: `GET /settings` for the core api,
 * `POST /colibri/user/logout` for colibri.
 */
function describeRequest(request: Request): string | undefined {
  const { pathname } = new URL(request.url());
  const path = /\/api\/1(\/.*)$/.exec(pathname)?.[1] ?? /(\/colibri\/.*)$/.exec(pathname)?.[1];
  return path ? `${request.method()} ${path}` : undefined;
}

/**
 * Waits for the backend logout this spec started to finish.
 *
 * @remarks
 * The backend logout cancels every task it finds when it runs, and it can take seconds. A spec that
 * ends before it returns lets it cancel the next spec's account creation on the shared backend, and
 * that spec then fails to log in a user that was never created.
 */
async function waitForBackendLogout(loggedOut: Promise<Response>): Promise<void> {
  expect((await loggedOut).ok()).toBe(true);
}

/* A reload starts logged out and resumes the session the backend still holds. The resume must
   happen once and land on the page that was open: a second resume, started when the logged-in
   layout replaced the login one, used to replace the session and open the dashboard over it. */
test.describe.serial('session across a reload and a logout', () => {
  let ctx: SharedTestContext;
  let tagManager: TagManagerPage;

  test.beforeAll(async ({ browser, request }) => {
    ctx = await createLoggedInContext(browser, request, { disableModules: true });
    tagManager = new TagManagerPage(ctx.sharedPage);
    await tagManager.visit();
    await tagManager.createTag('resume', 'kept across a reload');
  });

  test.afterAll(async () => {
    await cleanupContext(ctx);
  });

  test('resumes the session once, on the page that was open', async () => {
    const { sharedPage } = ctx;
    /** Each resume loads the account's settings once, so a second resume shows as a second read. */
    const settingsReads: string[] = [];
    const recordSettingsRead = (request: Request): void => {
      if (describeRequest(request) === 'GET /settings')
        settingsReads.push(request.url());
    };
    sharedPage.on('request', recordSettingsRead);

    await sharedPage.reload();
    await tagManager.expectTagVisible('resume');

    sharedPage.off('request', recordSettingsRead);
    await expect(sharedPage).toHaveURL(/#\/tag-manager/);
    expect(settingsReads).toHaveLength(1);
  });

  test('sends nothing for the session between the logout and the backend logout', async () => {
    const { sharedPage, username } = ctx;
    const backendLogout = `PATCH /users/${username}`;
    let confirmed = false;
    const sent: string[] = [];
    const record = (request: Request): void => {
      const described = describeRequest(request);
      if (confirmed && described)
        sent.push(described);
    };

    await sharedPage.locator('[data-testid=user-menu-button]').click();
    await sharedPage.locator('[data-testid=logout-button]').click();
    // The resumed session can still send requests while Playwright waits for the button to settle.
    await sharedPage.exposeFunction('markLogoutConfirmed', () => {
      confirmed = true;
    });
    await sharedPage.getByTestId('inline-confirm-accept').evaluate((button) => {
      button.addEventListener('click', () => markLogoutConfirmed(), { capture: true, once: true });
    });
    const loggedOut = sharedPage.waitForResponse(response => describeRequest(response.request()) === backendLogout);
    sharedPage.on('request', record);
    await confirmInline(sharedPage);
    await waitForBackendLogout(loggedOut);
    sharedPage.off('request', record);

    expect(sent.slice(0, sent.indexOf(backendLogout) + 1)).toEqual(['POST /colibri/user/logout', backendLogout]);
  });
});
