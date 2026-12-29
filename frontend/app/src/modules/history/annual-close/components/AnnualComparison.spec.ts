import type { AnnualComparison as Comparison } from '../types';
import { FiatDisplayStub } from '@test/stubs/FiatDisplay';
import { RuiIconStub } from '@test/stubs/RuiIcon';
import { mount, type VueWrapper } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it } from 'vitest';
import { useSettingsRepo } from '@/modules/settings/settings-repo';
import { createRuiPlugin } from '@/plugins/rui';
import AnnualComparison from './AnnualComparison.vue';

const position = {
  address: 'Example wallet',
  asset: 'legacy_eth',
  location: 'ethereum',
  pool: 'ETH',
  protocol: 'spark',
};

function mountComparison(overrides: Partial<Comparison>): VueWrapper {
  return mount(AnnualComparison, {
    global: {
      plugins: [createRuiPlugin({})],
      stubs: { FiatDisplay: FiatDisplayStub, RuiIcon: RuiIconStub, ValueDisplay: FiatDisplayStub },
    },
    props: {
      comparison: {
        changedCategories: 0,
        changedPools: 0,
        firstChange: null,
        revisionId: 7,
        totalPnl: '0',
        ...overrides,
      },
    },
  });
}

describe('annual close comparison', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  it('should identify changed evidence independently of the economic comparison', () => {
    const wrapper = mountComparison({ firstEvidenceChange: 'receipt:1' });
    expect(wrapper.text()).toContain('history.annual_close.first_evidence_change::receipt:1');
    expect(wrapper.text()).toContain('history.annual_close.journal_unchanged');
  });

  it('should show closing quotes and sources even when no write-down changes', async () => {
    const wrapper = mountComparison({
      changedPools: 1,
      changes: [{
        afterPrice: '1200',
        afterPriceSource: 'Desk B',
        amount: '0',
        beforePrice: '1100',
        beforePriceSource: 'Desk A',
        carry: '0',
        change: 'updated',
        cost: '0',
        kind: 'asset',
        loss: '0',
        name: 'ETH',
        outstanding: '0',
        reversal: '0',
      }],
    });
    await wrapper.get('[data-testid="annual-changes-pools"]').trigger('click');
    const text = wrapper.get('[data-testid="annual-changes-table"]').text();
    for (const value of ['1100', '1200', 'Desk A', 'Desk B'])
      expect(text).toContain(value);
  });

  it('should show gross changes in units and cost even when the closing balance is unchanged', async () => {
    const wrapper = mountComparison({
      changedPools: 1,
      changes: [{
        acquiredAmount: '2.5',
        acquiredCost: '1250',
        amount: '0',
        carry: '0',
        change: 'updated',
        cost: '0',
        disposedAmount: '3.5',
        disposedCost: '1750',
        kind: 'asset',
        loss: '0',
        name: 'ETH',
        openingAmount: '1',
        openingCost: '500',
        outstanding: '0',
        reversal: '0',
      }],
    });
    await wrapper.get('[data-testid="annual-changes-pools"]').trigger('click');
    const amounts = wrapper.findAll('[data-testid="fiat-display"]').map(cell => cell.text());
    expect(amounts).toEqual(expect.arrayContaining(['1', '500', '2.5', '1250', '3.5', '1750']));
  });

  it('should distinguish changed transfer arrival times in UTC', async () => {
    const wrapper = mountComparison({
      changedPositions: 1,
      positions: [{ ...position, afterAmount: '1', afterArrivalTimestamp: 63158401, beforeAmount: '1', beforeArrivalTimestamp: 63072001 }],
    });
    await wrapper.get('[data-testid="annual-changes-positions"]').trigger('click');
    expect(wrapper.get('[data-testid="annual-position-before"]').text()).toContain('1972-01-01T00:00:01');
    expect(wrapper.get('[data-testid="annual-position-after"]').text()).toContain('1972-01-02T00:00:01');
  });

  it('should show changed invoice matches even with unchanged PnL', () => {
    const wrapper = mountComparison({
      settlements: [{
        afterAmount: '2300',
        afterBookedEur: '20',
        afterCurrency: 'USD',
        afterDate: '2024-03-03',
        afterDifference: '1980',
        afterFeeBooked: true,
        afterInvoice: 'INV-B',
        afterSettlementEur: '2000',
        beforeAmount: '1900',
        beforeBookedEur: '2000',
        beforeCurrency: 'EUR',
        beforeDate: '2024-01-01',
        beforeDifference: '0',
        beforeFeeBooked: false,
        beforeInvoice: 'INV-A',
        beforeSettlementEur: '1999',
        ref: 'payment:1',
      }],
    });
    const text = wrapper.get('[data-testid="annual-settlement-change"]').text();
    for (const value of ['INV-A', 'INV-B', 'payment:1', '2000', '1980'])
      expect(text).toContain(value);
    for (const value of ['2024-01-01', '2024-03-03', '2300', '1900', 'USD', 'EUR', '1999', 'common.actions.yes', 'common.actions.no'])
      expect(text).toContain(value);
    expect(wrapper.text()).not.toContain('history.annual_close.journal_unchanged');
  });

  it('should show a change of pool even without a position change', () => {
    const wrapper = mountComparison({ mappings: [{ after: 'WETH', asset: 'WETH', before: 'ETH' }] });
    expect(wrapper.get('[data-testid="annual-mapping-change"]').text()).toContain('history.annual_close.mapping_change::WETH, ETH, WETH');
  });

  it('should show every digit and highlight the differing units of large before and after balances', async () => {
    const wrapper = mountComparison({
      changedPositions: 1,
      positions: [{ ...position, afterAmount: '2000000000000000002', beforeAmount: '2000000000000000001' }],
    });
    await wrapper.get('[data-testid="annual-changes-positions"]').trigger('click');
    const before = wrapper.get('[data-testid="annual-position-before"]');
    const after = wrapper.get('[data-testid="annual-position-after"]');
    expect(before.get('[data-testid="amount-diff-display"]').text()).toBe('2,000,000,000,000,000,001');
    expect(after.get('[data-testid="amount-diff-display"]').text()).toBe('2,000,000,000,000,000,002');
    expect(before.get('[data-testid="amount-diff-rest"]').text()).toBe('1');
    expect(after.get('[data-testid="amount-diff-rest"]').text()).toBe('2');
  });

  it('should preserve every fractional digit of large receipt counts with the selected separators', async () => {
    useSettingsRepo().updateFrontend({ abbreviateNumber: true, decimalSeparator: ',', thousandSeparator: '.' });
    const wrapper = mountComparison({
      changedPositions: 1,
      positions: [{
        ...position,
        afterAmount: '1',
        afterReceiptAmount: '2000000000000000001.000000000000000002',
        afterReceiptAsset: 'sp_eth',
        beforeAmount: '1',
        beforeReceiptAmount: '2000000000000000001.000000000000000001',
        beforeReceiptAsset: 'sp_eth',
      }],
    });
    await wrapper.get('[data-testid="annual-changes-positions"]').trigger('click');
    const before = wrapper.get('[data-testid="annual-position-before"]');
    const after = wrapper.get('[data-testid="annual-position-after"]');
    expect(before.text()).toContain('2.000.000.000.000.000.001,000000000000000001');
    expect(after.text()).toContain('2.000.000.000.000.000.001,000000000000000002');
    expect(before.get('[data-testid="amount-diff-rest"]').text()).toBe('1');
    expect(after.get('[data-testid="amount-diff-rest"]').text()).toBe('2');
  });

  it('should disclose receipt-only changes even when both principal amounts, economic journal and net PnL are unchanged', async () => {
    const wrapper = mountComparison({
      changedPools: 1,
      changedPositions: 1,
      changes: [{ amount: '0', carry: '0', change: 'updated', cost: '0', kind: 'asset', loss: '0', name: 'ETH', outstanding: '0', reversal: '0' }],
      positions: [{
        ...position,
        afterAmount: '2',
        afterReceiptAmount: '2.000000000000000002',
        afterReceiptAsset: 'sp_eth',
        beforeAmount: '2',
        beforeReceiptAmount: '2.000000000000000001',
        beforeReceiptAsset: 'sp_eth',
      }],
    });
    expect(wrapper.text()).toContain('history.annual_close.journal_unchanged');
    const toggle = wrapper.get('[data-testid="annual-changes-positions"]');
    expect(toggle.text()).toContain('history.annual_close.changed_positions::1');
    expect(toggle.attributes('aria-expanded')).toBe('false');
    expect(wrapper.find('[data-testid="annual-changes-table"]').exists()).toBe(false);
    await toggle.trigger('click');
    expect(toggle.attributes('aria-expanded')).toBe('true');
    const table = wrapper.get('[data-testid="annual-changes-table"]');
    expect(table.text()).toContain('history.annual_close.position_changes::7');
    for (const value of Object.values(position))
      expect(table.text()).toContain(value);
    const before = table.get('[data-testid="annual-position-before"]');
    const after = table.get('[data-testid="annual-position-after"]');
    expect(before.text()).toContain('history.annual_close.receipt_token::sp_eth');
    expect(after.text()).toContain('history.annual_close.receipt_token::sp_eth');
    expect(before.findAll('[data-testid="amount-diff-display"]').map(item => item.text())).toEqual(['2', '2.000000000000000001']);
    expect(after.findAll('[data-testid="amount-diff-display"]').map(item => item.text())).toEqual(['2', '2.000000000000000002']);
    expect(before.get('[data-testid="amount-diff-rest"]').text()).toBe('1');
    expect(after.get('[data-testid="amount-diff-rest"]').text()).toBe('2');
    await toggle.trigger('click');
    expect(wrapper.find('[data-testid="annual-changes-table"]').exists()).toBe(false);
    await wrapper.get('[data-testid="annual-changes-pools"]').trigger('click');
    expect(wrapper.get('[data-testid="annual-changes-table"]').text()).toContain('history.annual_close.change_updated');
  });

  it('should distinguish missing positions and unknown receipt amounts from explicit zeroes', async () => {
    const wrapper = mountComparison({
      changedPositions: 2,
      positions: [
        { ...position, beforeAmount: '7', beforeReceiptAmount: '', beforeReceiptAsset: 'old_eth' },
        { ...position, afterAmount: '7', afterReceiptAmount: '0', afterReceiptAsset: 'new_eth', protocol: 'aave-v3' },
      ],
    });
    await wrapper.get('[data-testid="annual-changes-positions"]').trigger('click');
    const before = wrapper.findAll('[data-testid="annual-position-before"]');
    const after = wrapper.findAll('[data-testid="annual-position-after"]');
    expect(before[0].text()).toContain('history.annual_close.receipt_token::old_eth');
    expect(before[0].findAll('[data-testid="amount-diff-display"]').map(item => item.text())).toEqual(['7']);
    expect(after[0].text()).toBe('history.annual_close.no_position');
    expect(before[1].text()).toBe('history.annual_close.no_position');
    expect(after[1].text()).toContain('history.annual_close.receipt_token::new_eth');
    expect(after[1].findAll('[data-testid="amount-diff-display"]').map(item => item.text())).toEqual(['7', '0']);
  });

  it('should separate signed pool changes from category PnL and show added, removed and updated rows', async () => {
    const wrapper = mountComparison({
      changedCategories: 2,
      changedPools: 1,
      changedPositions: 0,
      changes: [
        { amount: '-1.5', carry: '-29', change: 'removed', cost: '-30', eventPnl: '1000', kind: 'asset', loss: '3', name: 'BTC', outstanding: '-1', reversal: '2' },
        { change: 'added', kind: 'category', name: 'grant', pnl: '12.125' },
        { change: 'updated', kind: 'category', name: 'income', pnl: '-4.500000000000000001' },
      ],
      positions: [],
    });
    expect(wrapper.text()).toContain('history.annual_close.changed_positions::0');
    expect(wrapper.find('[data-testid="annual-changes-positions"]').exists()).toBe(false);
    const pools = wrapper.get('[data-testid="annual-changes-pools"]');
    await pools.trigger('click');
    const poolTable = wrapper.get('[data-testid="annual-changes-table"]');
    expect(poolTable.text()).toContain('history.annual_close.value_changes::7');
    expect(poolTable.text()).toContain('BTC');
    expect(poolTable.text()).toContain('history.annual_close.change_removed');
    expect(poolTable.text()).not.toContain('grant');
    const amounts = poolTable.findAll('[data-testid="fiat-display"]');
    expect(amounts.map(item => item.text())).toEqual(['-1.5', '-30', '1000', '3', '2', '-1', '-29']);
    expect(amounts[0].attributes('data-currency')).toBeUndefined();
    expect(amounts.slice(1).every(item => item.attributes('data-currency') === 'EUR')).toBe(true);

    await wrapper.get('[data-testid="annual-changes-categories"]').trigger('click');
    expect(pools.attributes('aria-expanded')).toBe('false');
    const categoryTable = wrapper.get('[data-testid="annual-changes-table"]');
    expect(categoryTable.text()).not.toContain('BTC');
    expect(categoryTable.text()).toContain('grant');
    expect(categoryTable.text()).toContain('income');
    expect(categoryTable.text()).toContain('history.annual_close.change_added');
    expect(categoryTable.text()).toContain('history.annual_close.change_updated');
    const pnl = categoryTable.findAll('[data-testid="fiat-display"]');
    expect(pnl.map(item => item.text())).toEqual(['12.125', '-4.500000000000000001']);
    expect(pnl[1].attributes('data-pnl')).toBe('true');
    expect(pnl[1].attributes('data-currency')).toBe('EUR');
  });

  it('should search across pages of changed positions and reset when switching schedules', async () => {
    const wrapper = mountComparison({
      changedCategories: 1,
      changedPositions: 12,
      changes: [{ change: 'updated', kind: 'category', name: 'grant', pnl: '1' }],
      positions: Array.from({ length: 12 }, (_, index) => ({ ...position, address: `account_${index}`, afterAmount: '1' })),
    });
    await wrapper.get('[data-testid="annual-changes-positions"]').trigger('click');
    expect(wrapper.text()).not.toContain('account_11');
    await wrapper.get('[data-id="table-pagination-next"]').trigger('click');
    expect(wrapper.text()).toContain('account_11');
    await wrapper.get('[data-testid="annual-changes-search"] input').setValue('account_3');
    expect(wrapper.text()).toContain('account_3');
    expect(wrapper.text()).not.toContain('account_2');
    expect(wrapper.text()).not.toContain('account_11');
    await wrapper.get('[data-testid="annual-changes-categories"]').trigger('click');
    expect(wrapper.get('[data-testid="annual-changes-table"]').text()).toContain('grant');
  });

  it('should keep counts on older comparisons without offering empty details or inventing a position count', () => {
    const wrapper = mountComparison({ changedCategories: 2, changedPools: 1 });
    expect(wrapper.text()).toContain('history.annual_close.changed_categories::2');
    expect(wrapper.text()).toContain('history.annual_close.changed_pools::1');
    expect(wrapper.text()).not.toContain('history.annual_close.changed_positions');
    expect(wrapper.find('[data-testid="annual-changes-categories"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="annual-changes-pools"]').exists()).toBe(false);
  });
});
