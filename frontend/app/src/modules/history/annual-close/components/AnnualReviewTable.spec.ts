import type { AnnualInputs, AnnualReport } from '../types';
import { makeAnnualDetail, makeAnnualInputs, makeAnnualReport, makePayment } from '@test/fixtures/annual-close';
import { FiatDisplayStub } from '@test/stubs/FiatDisplay';
import { RuiIconStub } from '@test/stubs/RuiIcon';
import { mount, type VueWrapper } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { assert, beforeEach, describe, expect, it } from 'vitest';
import { createRuiPlugin } from '@/plugins/rui';
import AnnualReviewTable from './AnnualReviewTable.vue';

function mountTable(report: AnnualReport, inputs: AnnualInputs = { year: 2025 }): VueWrapper {
  return mount(AnnualReviewTable, {
    global: {
      plugins: [createRuiPlugin({})],
      stubs: { FiatDisplay: FiatDisplayStub, RuiIcon: RuiIconStub, ValueDisplay: FiatDisplayStub },
    },
    props: { detail: makeAnnualDetail({ inputs, report }), disabled: false },
  });
}

describe('annual close review schedules', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  it('should identify the original category of a reclassified receipt', async () => {
    const report = makeAnnualReport();
    report.journal[0].category = 'invoiced';
    report.journal[0].originalCategory = 'grant';
    const wrapper = mountTable(report);
    await wrapper.get('[data-testid="annual-tab-journal"]').trigger('click');
    expect(wrapper.get('[data-testid="annual-original-category"]').text()).toContain('Grant');
  });

  it('should open issues first and target the exact event, closing pool or opening inputs', async () => {
    const report = makeAnnualReport();
    report.issues = [
      { blocking: true, message: 'A price is missing', ref: 'event_123' },
      { blocking: true, message: 'Closing price missing', ref: 'close:ETH' },
      { blocking: false, message: 'Check the opening balance', ref: 'opening' },
    ];
    const wrapper = mountTable(report);
    expect(wrapper.text()).toContain('A price is missing');
    expect(wrapper.text()).toContain('history.annual_close.blocking');
    expect(wrapper.text()).toContain('history.annual_close.warning');
    const actions = wrapper.findAll('[data-testid="annual-set-price"]');
    expect(actions).toHaveLength(2);
    await actions[0].trigger('click');
    await actions[1].trigger('click');
    await wrapper.get('[data-testid="annual-set-treatment"]').trigger('click');
    await wrapper.get('[data-testid="annual-adjust-issue"]').trigger('click');
    expect(wrapper.emitted('adjust')).toEqual([
      [{ asset: 'ETH', timestamp: 1741305601 }],
      [{ asset: 'ETH', timestamp: 1767225600 }],
      [{ ref: 'event_123' }],
      [],
    ]);
  });

  it('should request the effective BTC quote for a pre-fork BCH issue and journal entry', async () => {
    const report = makeAnnualReport();
    const [entry] = report.journal;
    report.journal = [{ ...entry, asset: 'BCH', canPrice: true, price: null, priceAsset: 'BTC', timestamp: 1501593373 }];
    report.issues = [{ blocking: true, message: 'Missing BTC quote', ref: entry.ref }];
    const wrapper = mountTable(report);
    await wrapper.get('[data-testid="annual-set-price"]').trigger('click');
    await wrapper.get('[data-testid="annual-tab-journal"]').trigger('click');
    await wrapper.get('[data-testid="annual-set-price"]').trigger('click');
    expect(wrapper.emitted('adjust')).toEqual([
      [{ asset: 'BTC', timestamp: 1501593373 }],
      [{ asset: 'BTC', timestamp: 1501593373 }],
    ]);
  });

  it('should show a movement value in EUR only for issues that include it', () => {
    const report = makeAnnualReport();
    report.issues = [
      { blocking: false, message: 'Unexplained movement', ref: 'event_123', valueEur: '14.000000000000000001' },
      { blocking: true, message: 'Missing opening price', ref: 'opening' },
    ];
    const wrapper = mountTable(report);
    const values = wrapper.findAll('[data-testid="annual-issue-value"]');
    expect(values).toHaveLength(1);
    expect(values[0].text()).toContain('history.annual_close.issue_value');
    const movement = values[0].get('[data-testid="fiat-display"]');
    expect(movement.attributes('data-currency')).toBe('EUR');
    expect(movement.text()).toBe('14.000000000000000001');
  });

  it('should show outstanding EUR losses alongside current write-downs, including explicit zeroes', () => {
    const report = makeAnnualReport();
    const [pool] = report.pools;
    report.pools = [pool, { ...pool, asset: 'BTC', outstanding: '3.012345678901234567' }, { ...pool, asset: 'DAI', outstanding: '0' }];
    const wrapper = mountTable(report);
    const losses = wrapper.findAll('[data-testid="annual-outstanding"]');
    expect(losses).toHaveLength(2);
    expect(losses[0].text()).toContain('history.annual_close.outstanding');
    const amounts = losses.map(loss => loss.get('[data-testid="fiat-display"]'));
    expect(amounts.map(amount => amount.text())).toEqual(['3.012345678901234567', '0']);
    expect(amounts[0].attributes('data-currency')).toBe('EUR');
  });

  it('should keep receipt tokens visible on positions without turning an empty receipt amount into a number', async () => {
    const report = makeAnnualReport();
    const [position] = report.positions;
    report.positions = [
      position,
      { ...position, receiptAmount: '2.025000000000000001', receiptAsset: 'a_eth' },
      { ...position, receiptAmount: '', receiptAsset: 'sp_eth' },
      { ...position, receiptAmount: '0', receiptAsset: 'r_eth' },
    ];
    const wrapper = mountTable(report);
    await wrapper.get('[data-testid="annual-tab-positions"]').trigger('click');
    const receipts = wrapper.findAll('[data-testid="annual-receipt"]');
    expect(receipts).toHaveLength(3);
    expect(receipts[0].text()).toContain('history.annual_close.receipt_token::a_eth');
    expect(receipts[0].get('[data-testid="fiat-display"]').text()).toBe('2.025000000000000001');
    expect(receipts[1].text()).toBe('history.annual_close.receipt_token::sp_eth');
    expect(receipts[1].find('[data-testid="fiat-display"]').exists()).toBe(false);
    expect(receipts[2].get('[data-testid="fiat-display"]').text()).toBe('0');
  });

  it('should direct included payments to Revise inputs without offering a second treatment', async () => {
    const report = makeAnnualReport();
    report.journal[0].canOverride = true;
    const wrapper = mountTable(report, { payments: [makePayment()], year: 2025 });
    await wrapper.get('[data-testid="annual-tab-journal"]').trigger('click');
    expect(wrapper.find('[data-testid="annual-set-treatment"]').exists()).toBe(false);
    await wrapper.get('[data-testid="annual-adjust-issue"]').trigger('click');
    expect(wrapper.emitted('adjust')).toEqual([[]]);
  });

  it('should respect independent treatment and price permissions on both journal and issue rows', async () => {
    const report = makeAnnualReport();
    const [entry] = report.journal;
    report.journal = [
      { ...entry, canOverride: false, canPrice: true, category: 'protocol yield', ref: 'event_123:yield' },
      { ...entry, canOverride: true, canPrice: false, price: '7', priceSource: 'Adjustment', ref: 'adjustment:fixed', timestamp: entry.timestamp + 1 },
      { ...entry, canOverride: false, canPrice: false, ref: 'event_from_csv', timestamp: entry.timestamp + 2 },
    ];
    report.issues = report.journal.map(({ ref }) => ({ blocking: true, message: 'Review this event', ref }));
    const wrapper = mountTable(report, {
      overridesCsv: 'ref,treatment,reason\nevent_from_csv,income,Reconciled',
      pricesCsv: `asset,timestamp,price,reason\nETH,${entry.timestamp + 2},90,Reconciled`,
      year: 2025,
    });
    for (const tab of ['issues', 'journal']) {
      await wrapper.get(`[data-testid="annual-tab-${tab}"]`).trigger('click');
      expect(wrapper.findAll('[data-testid="annual-set-price"]')).toHaveLength(1);
      expect(wrapper.findAll('[data-testid="annual-set-treatment"]')).toHaveLength(1);
      await wrapper.get('[data-testid="annual-set-price"]').trigger('click');
      await wrapper.get('[data-testid="annual-set-treatment"]').trigger('click');
      await wrapper.get('[data-testid="annual-adjust-issue"]').trigger('click');
    }
    const actions = [[{ asset: 'ETH', timestamp: entry.timestamp }], [{ ref: 'adjustment:fixed' }], []];
    expect(wrapper.emitted('adjust')).toEqual([...actions, ...actions]);
  });

  it('should direct protected closing prices to Revise inputs from both pools and linked issues', async () => {
    const report = makeAnnualReport();
    report.pools[0].canPrice = false;
    report.issues = [{ blocking: true, message: 'Review the closing price', ref: 'close:ETH' }];
    const wrapper = mountTable(report);
    for (const tab of ['issues', 'pools']) {
      await wrapper.get(`[data-testid="annual-tab-${tab}"]`).trigger('click');
      expect(wrapper.find('[data-testid="annual-set-price"]').exists()).toBe(false);
      const revise = wrapper.get('[data-testid="annual-adjust-issue"]');
      expect(revise.text()).toBe('history.annual_close.adjust');
      await revise.trigger('click');
    }
    expect(wrapper.emitted('adjust')).toEqual([[], []]);
  });

  it('should avoid misleading shortcuts on older snapshots for generated yield, fixed prices and imported decisions', async () => {
    const report = makeAnnualReport();
    const [entry] = report.journal;
    report.journal = [
      { ...entry, category: 'protocol yield', ref: 'event_123:yield' },
      { ...entry, price: '7', priceSource: 'Adjustment', ref: 'adjustment:fixed', timestamp: entry.timestamp + 1 },
      { ...entry, category: 'opening', ref: 'opening:0' },
    ];
    const wrapper = mountTable(report);
    await wrapper.get('[data-testid="annual-tab-journal"]').trigger('click');
    expect(wrapper.findAll('[data-testid="annual-set-treatment"]')).toHaveLength(1);
    expect(wrapper.findAll('[data-testid="annual-set-price"]')).toHaveLength(1);
    await wrapper.get('[data-testid="annual-set-treatment"]').trigger('click');
    await wrapper.get('[data-testid="annual-set-price"]').trigger('click');
    expect(wrapper.emitted('adjust')).toEqual([[{ ref: 'adjustment:fixed' }], [{ asset: 'ETH', timestamp: entry.timestamp }]]);

    const legacy = mountTable(makeAnnualReport(), {
      overridesCsv: 'ref,treatment,reason\nevent_123,income,Reconciled',
      pricesCsv: `asset,timestamp,price,reason\nETH,${entry.timestamp},23.259,Reconciled`,
      year: 2025,
    });
    await legacy.get('[data-testid="annual-tab-journal"]').trigger('click');
    expect(legacy.find('[data-testid="annual-set-price"]').exists()).toBe(false);
    expect(legacy.find('[data-testid="annual-set-treatment"]').exists()).toBe(false);
    await legacy.get('[data-testid="annual-adjust-issue"]').trigger('click');
    expect(legacy.emitted('adjust')).toEqual([[]]);
  });

  it('should paginate the frozen journal, search across pages and reset the page and filter on a schedule change', async () => {
    const report = makeAnnualReport();
    report.journal = Array.from({ length: 13 }, (_, index) => ({ ...report.journal[0], ref: `event_${100 + index}` }));
    const wrapper = mountTable(report);
    await wrapper.get('[data-testid="annual-tab-journal"]').trigger('click');
    expect(wrapper.text()).toContain('event_100');
    expect(wrapper.text()).not.toContain('event_110');
    expect(wrapper.text()).toContain('Synthetic transfer');
    expect(wrapper.text()).toContain('Test source');
    expect(wrapper.text()).toContain('42.000000000000000001');
    expect(wrapper.text()).toContain('history.annual_close.utc_time::00:00:01');
    expect(wrapper.findAll('[data-testid="annual-set-treatment"]')).toHaveLength(10);

    await wrapper.get('[data-id="table-pagination-next"]').trigger('click');
    expect(wrapper.text()).toContain('event_112');
    expect(wrapper.text()).not.toContain('event_100');
    await wrapper.get('[data-testid="annual-set-treatment"]').trigger('click');
    expect(wrapper.emitted('adjust')).toEqual([[{ ref: 'event_110' }]]);
    const search = wrapper.get('[data-testid="annual-search"] input');
    await search.setValue('event_102');
    expect(wrapper.text()).toContain('event_102');
    expect(wrapper.text()).not.toContain('event_112');
    await search.setValue('absent');
    expect(wrapper.text()).toContain('history.annual_close.no_matches');

    await wrapper.get('[data-testid="annual-tab-categories"]').trigger('click');
    expect(wrapper.text()).toContain('Income');
    expect(wrapper.text()).toContain('42.000000000000000001');
    await wrapper.get('[data-testid="annual-tab-journal"]').trigger('click');
    expect(wrapper.text()).toContain('event_100');
  });

  it('should show both transfer endpoints and matched references without requiring a receipt token', async () => {
    const report = makeAnnualReport();
    report.journal[0] = {
      ...report.journal[0],
      category: 'transfer',
      destination: { asset: 'legacy_eth', location: 'base', locationLabel: '  Wallet B ', protocol: 'spark' },
      matchedRef: ' transfer-in-42 ',
      source: { asset: 'ETH', location: 'ethereum', locationLabel: 'Wallet A', protocol: 'aave-v3' },
    };
    const wrapper = mountTable(report);
    await wrapper.get('[data-testid="annual-tab-journal"]').trigger('click');
    const from = wrapper.get('[data-testid="annual-journal-source"]');
    const to = wrapper.get('[data-testid="annual-journal-destination"]');
    expect(from.text()).toContain('history.annual_close.from');
    expect(from.text()).toContain('ethereum');
    expect(from.text()).toContain('aave-v3');
    expect(from.text()).toContain('ETH');
    expect(from.text()).toContain('Wallet A');
    expect(to.text()).toContain('history.annual_close.to');
    expect(to.text()).toContain('base');
    expect(to.text()).toContain('spark');
    expect(to.text()).toContain('legacy_eth');
    expect(to.element.textContent).toContain('  Wallet B ');
    expect(wrapper.get('[data-testid="annual-matched-ref"]').element.textContent).toContain(' transfer-in-42 ');
    expect(wrapper.find('[data-testid="annual-receipt"]').exists()).toBe(false);
  });

  it('should show only the known destination for an incoming entry with no account label', async () => {
    const report = makeAnnualReport();
    report.journal[0].destination = { asset: 'ETH', location: 'exchange', locationLabel: null, protocol: null };
    report.journal[0].source = null;
    const wrapper = mountTable(report);
    await wrapper.get('[data-testid="annual-tab-journal"]').trigger('click');
    expect(wrapper.get('[data-testid="annual-journal-destination"]').text()).toContain('exchange');
    expect(wrapper.find('[data-testid="annual-journal-source"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="annual-matched-ref"]').exists()).toBe(false);
    expect(wrapper.text()).not.toContain('Example wallet');
  });

  it('should show signed receipt changes at full precision alongside the original token and raw account', async () => {
    const report = makeAnnualReport();
    const [ordinary] = report.journal;
    const receipt = {
      ...ordinary,
      asset: 'example_share',
      category: 'receipt_units',
      receiptProtocol: 'example-pool',
      receiptUnderlying: 'example_underlying',
      treatment: 'receipt_units',
    };
    const account = { asset: receipt.asset, location: 'ethereum', locationLabel: '  Raw wallet  ' };
    report.journal = [
      { ...receipt, destination: account, receiptDelta: '2000000000000000001.000000000000000001', ref: 'credit' },
      { ...receipt, category: 'send', receiptDelta: '-0.000000000000000001', ref: 'debit', source: account },
      { ...ordinary, receiptDelta: '+1.5000', ref: 'explicit_sign' },
      { ...ordinary, receiptProtocol: 'other-pool', ref: 'partial' },
      ordinary,
    ];
    const wrapper = mountTable(report);
    await wrapper.get('[data-testid="annual-tab-journal"]').trigger('click');
    const changes = wrapper.findAll('[data-testid="annual-receipt-units"]');
    expect(changes).toHaveLength(4);
    expect(changes[0].text()).toContain('history.annual_close.receipt_delta::+2000000000000000001.000000000000000001');
    expect(changes[0].text()).toContain('example-pool');
    expect(changes[0].text()).toContain('history.annual_close.receipt_underlying::example_underlying');
    expect(changes[1].text()).toContain('history.annual_close.receipt_delta::-0.000000000000000001');
    expect(changes[2].text()).toBe('history.annual_close.receipt_delta::+1.5000');
    expect(changes[3].text()).toBe('other-pool');
    expect(wrapper.text().split('history.annual_close.treatment.receipt_units')).toHaveLength(3);
    expect(wrapper.text()).toContain('example_share');
    for (const endpoint of ['source', 'destination'])
      expect(wrapper.get(`[data-testid="annual-journal-${endpoint}"]`).element.textContent).toContain('  Raw wallet  ');
  });

  it('should show receipt-token evidence with the protocol on matched principal entries', async () => {
    const report = makeAnnualReport();
    report.journal[0] = {
      ...report.journal[0],
      category: 'principal deposit',
      destination: { protocol: 'spark' },
      matchedRef: 'event_124',
      wrappedAmount: '2.025123456789012345',
      wrappedAsset: 'test_receipt',
    };
    const wrapper = mountTable(report);
    await wrapper.get('[data-testid="annual-tab-journal"]').trigger('click');
    expect(wrapper.text()).toContain('spark');
    expect(wrapper.text()).toContain('history.annual_close.receipt_token::test_receipt');
    expect(wrapper.text()).toContain('2.025123456789012345');
    expect(wrapper.text()).toContain('event_124');
  });

  it('should show frozen pool costs and unpriced quotes separately from custody, protocol and mapped pool', async () => {
    const wrapper = mountTable(makeAnnualReport());
    expect(wrapper.text()).toContain('history.annual_close.depreciated');
    expect(wrapper.text()).toContain('history.annual_close.unpriced');
    expect(wrapper.text()).toContain('18.5');
    expect(wrapper.text()).toContain('37.4625');
    expect(wrapper.find('[data-currency="EUR"]').exists()).toBe(true);
    await wrapper.get('[data-testid="annual-set-price"]').trigger('click');
    expect(wrapper.emitted('adjust')).toEqual([[{ asset: 'ETH', timestamp: 1767225600 }]]);

    await wrapper.get('[data-testid="annual-tab-positions"]').trigger('click');
    expect(wrapper.text()).toContain('Sample protocol');
    expect(wrapper.text()).toContain('Example wallet');
    expect(wrapper.text()).toContain('legacy_eth');
    expect(wrapper.text()).toContain('history.annual_close.mapped_pool::ETH');
    expect(wrapper.text()).toContain('2.025');
  });

  it('should distinguish missing settlement prices from zero differences and show invoice booking details', async () => {
    const report = makeAnnualReport();
    const settlement = makeAnnualInputs().settlements?.[0];
    assert(settlement);
    report.settlements = [
      { ...settlement, difference: '0', settlementEur: '16.45' },
      { ...settlement, allocatedEur: '6.45', difference: null, feeBooked: false, invoice: 'INV-10', ref: 'event_456', settlementEur: null },
    ];
    const wrapper = mountTable(report);
    await wrapper.get('[data-testid="annual-tab-settlements"]').trigger('click');
    expect(wrapper.text()).toContain('INV-9');
    expect(wrapper.text()).toContain('INV-10');
    expect(wrapper.text()).toContain('USD');
    expect(wrapper.text()).toContain('2025-01-03');
    expect(wrapper.text()).toContain('common.actions.yes');
    expect(wrapper.text()).toContain('common.actions.no');
    expect(wrapper.text().match(/history\.annual_close\.unpriced/g)).toHaveLength(2);
    expect(wrapper.findAll('[data-currency="EUR"]').map(entry => entry.text())).toEqual(['16.45', '16.45', '0', '16.45', '6.45']);
  });
});
