import { expect, type Locator, type Page } from '@playwright/test';
import { TIMEOUT_MEDIUM } from '../helpers/constants';
import { confirmInlineSuccess, discardChanges } from '../helpers/utils';

export class AccountingSettingsPage {
  constructor(private readonly page: Page) {}

  private get rulesTable(): Locator {
    return this.page.locator('[data-testid=accounting-rule-table]');
  }

  /**
   * How many rules are on the page, counted by their type cell rather than by `tr`: an empty table
   * still renders one row, the "no data" one, so counting rows reads 1 for a filter that matched
   * nothing.
   */
  async ruleCount(): Promise<number> {
    return this.rulesTable.locator('[data-testid=accounting-rule-event-type]').count();
  }

  /**
   * The event type each visible rule is for. Read as a set of values rather than by row index: the
   * order the backend returns rules in is not part of what a filter test is asserting.
   */
  async visibleEventTypes(): Promise<string[]> {
    const cells = await this.rulesTable.locator('[data-testid=accounting-rule-event-type]').allInnerTexts();
    return cells.map(text => text.replace(/\s*-\s*$/, '').trim());
  }

  /**
   * Waits for the table to hold rules at all. Polled: the table renders before its first page
   * arrives, so anything read straight after a click sees the empty table it started as.
   */
  async expectRules(): Promise<void> {
    await this.rulesTable.waitFor({ state: 'visible', timeout: TIMEOUT_MEDIUM });
    await expect.poll(async () => this.ruleCount(), { timeout: TIMEOUT_MEDIUM }).toBeGreaterThan(0);
  }

  async expectNoRules(): Promise<void> {
    await this.rulesTable.waitFor({ state: 'visible', timeout: TIMEOUT_MEDIUM });
    await expect.poll(async () => this.ruleCount(), { timeout: TIMEOUT_MEDIUM }).toBe(0);
  }

  /**
   * Asserts every visible rule is for this event type, and that there is at least one: an empty
   * table trivially satisfies "all of them match".
   */
  async expectOnlyEventType(eventType: string): Promise<void> {
    await expect
      .poll(async () => [...new Set(await this.visibleEventTypes())].sort(), { timeout: TIMEOUT_MEDIUM })
      .toStrictEqual([eventType]);
  }

  /** A seeded rule may be on a later page once the default rules have loaded. */
  async expectUnfilteredRules(): Promise<void> {
    const response = await this.page.waitForResponse(response =>
      response.url().endsWith('/accounting/rules') && response.request().method() === 'POST');
    expect(response.request().postDataJSON()).not.toHaveProperty('event_types');
    const { result } = await response.json();
    expect(result.entries_found).toBeGreaterThan(1);
    expect(result.entries_found).toBe(result.entries_total);
    await expect(this.rulesTable.getByText(`of ${result.entries_found}`, { exact: true }).first())
      .toBeVisible({ timeout: TIMEOUT_MEDIUM });
  }

  /**
   * Switches between the general rules and the rules written for one event each, and waits for the
   * rules the new tab asked for to arrive.
   *
   * The wait is the whole point: the table is keyed on the tab, so switching remounts it with zero
   * rows *before* the request is sent. Asserting on the table without waiting therefore reads the
   * empty table the switch itself produced, and "the custom tab has no rules" passes whatever the
   * backend returns.
   */
  async selectRuleTab(tab: 'regular' | 'custom'): Promise<void> {
    const [response] = await Promise.all([
      this.page.waitForResponse(response =>
        response.url().includes('/accounting/rules') && response.request().method() === 'POST'),
      this.page.locator(`[data-testid=accounting-rule-tab-${tab}]`).click(),
    ]);

    // Asserted on the request, because either half may be empty and the table then says nothing.
    const expected = tab === 'custom' ? 'only' : 'exclude';
    expect(response.request().postDataJSON()).toMatchObject({ custom_rule_handling: expected });
  }

  private get ruleDialog(): Locator {
    return this.page.locator('[data-testid=bottom-dialog]');
  }

  /** The event type picker inside the rule dialog, which renders the type and subtype errors. */
  get ruleActionPicker(): Locator {
    return this.ruleDialog.locator('[data-testid=event-action-picker]');
  }

  async openAddRuleDialog(): Promise<void> {
    await this.page.locator('[data-testid=accounting-rule-add]').click();
    await this.ruleDialog.waitFor({ state: 'visible' });
  }

  /** Presses save; a rule that fails validation leaves the dialog open with its errors. */
  async saveRule(): Promise<void> {
    await this.ruleDialog.locator('[data-testid=confirm]').click();
  }

  /** Picks whichever action the picker's menu renders first, for a test that only needs one picked. */
  async pickFirstRuleAction(): Promise<void> {
    await this.ruleActionPicker.locator('[data-id=activator]').click();
    const menu = this.page.locator('[role=listbox]').last();
    await menu.waitFor({ state: 'visible' });
    await menu.locator('[data-testid=event-action-picker-row]').first().click();
    await menu.waitFor({ state: 'hidden', timeout: TIMEOUT_MEDIUM });
  }

  async discardRuleDialog(): Promise<void> {
    await discardChanges(this.page, this.ruleDialog);
  }

  async visit(): Promise<void> {
    await this.page.locator('[data-testid=user-menu-button]').click();
    await this.page.locator('[data-testid=user-dropdown]').waitFor({ state: 'visible' });
    await this.page.locator('[data-testid=settings-button]').click();
    await this.page.locator('[data-testid=user-dropdown]').waitFor({ state: 'detached' });
    await this.page.locator('[data-testid=nav-tab][data-key="settings-accounting"]').click();
    await this.page.locator('[data-testid=crypto2crypto-switch]').waitFor({ state: 'visible' });
  }

  async setTaxFreePeriodDays(value: string): Promise<void> {
    await this.page.locator('[data-testid=taxfree-period] input').clear();
    await this.page.locator('[data-testid=taxfree-period] input').fill(value);
    await this.page.locator('[data-testid=taxfree-period] input').blur();
    await confirmInlineSuccess(this.page, '[data-testid=taxfree-period] .details', value);
  }

  async changeSwitch(target: string, enabled: boolean): Promise<void> {
    await this.page.locator(target).scrollIntoViewIfNeeded();
    await this.page.locator(target).waitFor({ state: 'visible' });
    await this.verifySwitchState(target, !enabled);
    await this.page.locator(`${target} input`).click();
    await this.verifySwitchState(target, enabled);
    await confirmInlineSuccess(this.page, `${target} .details .text-rui-success`);
  }

  async verifySwitchState(target: string, enabled: boolean): Promise<void> {
    if (enabled) {
      await expect(this.page.locator(`${target} input`)).toBeChecked();
    }
    else {
      await expect(this.page.locator(`${target} input`)).not.toBeChecked();
    }
  }
}
