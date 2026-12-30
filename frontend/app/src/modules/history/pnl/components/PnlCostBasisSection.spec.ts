import { BigNumber } from '@rotki/common';
import { makePnlBreakdownRow, makePnlSettings, makePnlSummary } from '@test/fixtures/pnl-report';
import { FiatDisplayStub } from '@test/stubs/FiatDisplay';
import { RuiIconStub } from '@test/stubs/RuiIcon';
import { flushPromises, mount, RouterLinkStub, type VueWrapper } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it } from 'vitest';
import PnlAccountAssets from '@/modules/history/pnl/components/PnlAccountAssets.vue';
import PnlCostBasisSection from '@/modules/history/pnl/components/PnlCostBasisSection.vue';
import { CostBasisMethod } from '@/modules/settings/types/user-settings';
import { createRuiPlugin } from '@/plugins/rui';

function mountSection(wallet = true, count = 2, method: CostBasisMethod = CostBasisMethod.FIFO): VueWrapper {
  const summary = makePnlSummary({ method, settings: makePnlSettings({ walletBasedCostTracking: wallet }) });
  const assets = Array.from({ length: count }, (_, index) => ({
    amountDisposed: new BigNumber(index + 1),
    asset: index === 0 ? 'ETH' : `asset-${index}`,
    basisRemoved: new BigNumber('1000'),
    eventAsset: index === 0 ? 'ETH' : `asset-${index}`,
    eventLocationLabel: wallet ? '0x123' : null,
    proceeds: new BigNumber('1800'),
    totalPnl: new BigNumber('800'),
    unpriced: index === 1,
  }));
  summary.breakdowns.byAccount = [{
    ...makePnlBreakdownRow({ basisRemoved: new BigNumber('2000'), key: 'main', numEvents: 10000 }),
    assets,
    location: 'ethereum',
    locationLabel: wallet ? '0x123' : 'Imported',
  }];
  return mount(PnlCostBasisSection, {
    global: {
      plugins: [createRuiPlugin({})],
      stubs: {
        AssetAmountDisplay: { props: ['amount', 'asset'], template: '<span>{{ amount }} {{ asset }}</span>' },
        AssetDetails: true,
        BucketAccount: true,
        FiatDisplay: FiatDisplayStub,
        LocationIcon: true,
        RouterLink: RouterLinkStub,
        RuiIcon: RuiIconStub,
      },
    },
    props: { disabled: false, filter: { fromTimestamp: 12, toTimestamp: 45 }, summary },
  });
}

describe('pnl cost basis details', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  it('should identify the Canadian pool in the report', () => {
    const wrapper = mountSection(false, 2, CostBasisMethod.CANADA);
    expect(wrapper.text()).toContain('account_settings.cost_basis_method_settings.canada.name · history.pnl.cost_basis.global');
  });

  it('should expand 10,000 events into two asset totals and scope each link to the wallet and report period', async () => {
    const wrapper = mountSection();
    expect(wrapper.text()).toContain('history.pnl.cost_basis.wallet_hint');
    expect(wrapper.find('[data-testid="pnl-account-assets"]').exists()).toBe(false);
    await wrapper.get('[data-testid="pnl-account-expand"]').trigger('click');
    const assets = wrapper.getComponent(PnlAccountAssets);
    expect(assets.text()).toContain('1 ETH');
    expect(assets.text()).toContain('2 asset-1');
    expect(assets.text()).toContain('1000');
    expect(assets.text()).toContain('800');
    expect(assets.text()).toContain('history.pnl.cost_basis.unpriced');
    const links = assets.findAllComponents(RouterLinkStub).map(link => link.props('to'));
    expect(links).toEqual(['ETH', 'asset-1'].map(asset => ({
      name: '/history/events/',
      query: { asset, fromTimestamp: '12', inclusiveEndSecond: 'true', location: 'ethereum', locationLabels: '0x123', overlay: 'cost_basis', toTimestamp: '45' },
    })));
    await wrapper.setProps({ disabled: true });
    expect(wrapper.find('[data-testid="pnl-account-assets"]').exists()).toBe(false);
  });

  it('should show a location-wide link for events missing the account label and omit all-time bounds', async () => {
    const wrapper = mountSection(false, 1);
    await wrapper.setProps({ filter: undefined });
    expect(wrapper.text()).toContain('history.pnl.cost_basis.global_hint');
    await wrapper.get('[data-testid="pnl-account-expand"]').trigger('click');
    const assets = wrapper.getComponent(PnlAccountAssets);
    expect(assets.text()).toContain('history.pnl.cost_basis.view_location_events');
    expect(assets.getComponent(RouterLinkStub).props('to')).toEqual({
      name: '/history/events/',
      query: { asset: 'ETH', location: 'ethereum', overlay: 'cost_basis' },
    });
    await wrapper.get('[data-testid="pnl-cost-basis-toggle"]').trigger('click');
    await flushPromises();
    expect(wrapper.find('[data-testid="pnl-account-assets"]').exists()).toBe(false);
  });

  it('should use original history filters for mapped assets and avoid splitting a name containing commas', async () => {
    const wrapper = mountSection();
    const summary = makePnlSummary();
    const totals = { amountDisposed: new BigNumber(2), basisRemoved: new BigNumber(20), proceeds: new BigNumber(30), totalPnl: new BigNumber(10), unpriced: false };
    summary.breakdowns.byAccount = [{
      ...makePnlBreakdownRow({ key: 'main' }),
      assets: [
        { ...totals, asset: 'ETH', eventAsset: 'ETH2', eventLocationLabel: '0x456' },
        { ...totals, asset: 'BTC', eventAsset: null, eventLocationLabel: '0x456' },
        { ...totals, asset: 'DAI', eventAsset: 'DAI', eventLocationLabel: 'Name, Inc.' },
      ],
      location: 'ethereum',
      locationLabel: 'main',
    }];
    await wrapper.setProps({ filter: undefined, summary });
    await wrapper.get('[data-testid="pnl-account-expand"]').trigger('click');
    const assets = wrapper.getComponent(PnlAccountAssets);
    expect(assets.text()).toContain('history.pnl.cost_basis.view_account_events');
    expect(assets.text()).not.toContain('history.pnl.cost_basis.view_location_events');
    expect(assets.findAllComponents(RouterLinkStub).map(link => link.props('to'))).toEqual([
      { asset: 'ETH2', location: 'ethereum', locationLabels: '0x456', overlay: 'cost_basis' },
      { location: 'ethereum', locationLabels: '0x456', overlay: 'cost_basis' },
      { asset: 'DAI', exactLocationLabels: 'Name, Inc.', location: 'ethereum', overlay: 'cost_basis' },
    ].map(query => ({ name: '/history/events/', query })));
  });

  it('should paginate assets independently of accounts', async () => {
    const wrapper = mountSection(true, 11);
    await wrapper.get('[data-testid="pnl-account-expand"]').trigger('click');
    const assets = wrapper.getComponent(PnlAccountAssets);
    expect(assets.findAllComponents(RouterLinkStub)).toHaveLength(10);
    await assets.get('[aria-label="Next page"]').trigger('click');
    expect(assets.findAllComponents(RouterLinkStub)).toHaveLength(1);
    expect(assets.text()).toContain('11 asset-10');
  });

  it('should describe the whole French portfolio and link to the method rather than the wallet switch', async () => {
    const wrapper = mountSection(false);
    const summary = makePnlSummary({ method: CostBasisMethod.FRANCE, settings: makePnlSettings({ walletBasedCostTracking: false }) });
    summary.breakdowns.byAccount = [{ ...makePnlBreakdownRow({ key: 'main' }), assets: [], location: 'kraken', locationLabel: null }];
    summary.health.openDataIssues = { byKind: { missing_cost_basis: 1 }, total: 1 };
    await wrapper.setProps({ summary });
    expect(wrapper.text()).toContain('account_settings.cost_basis_method_settings.france');
    expect(wrapper.text()).toContain('history.pnl.cost_basis.france_hint');
    expect(wrapper.text()).toContain('history.pnl.cost_basis.missing_france');
    expect(wrapper.getComponent(RouterLinkStub).props('to')).toEqual({ hash: '#setting-cost-basis-method', name: '/settings/accounting/' });
  });

  it('should scope missing basis links to the report period and point to the wallet setting', async () => {
    const wrapper = mountSection();
    const summary = makePnlSummary({ settings: makePnlSettings({ walletBasedCostTracking: true }) });
    summary.breakdowns.byAccount = [{ ...makePnlBreakdownRow({ key: 'main' }), assets: [], location: 'kraken', locationLabel: null }];
    summary.health.openDataIssues = { byKind: { missing_cost_basis: 1 }, total: 1 };
    await wrapper.setProps({ filter: { fromTimestamp: 12, toTimestamp: 45 }, summary });
    expect(wrapper.text()).toContain('history.pnl.cost_basis.missing');
    const links = wrapper.findAllComponents(RouterLinkStub).map(link => link.props('to'));
    expect(links).toContainEqual({ hash: '#setting-wallet-based-cost-tracking', name: '/settings/accounting/' });
    expect(links).toContainEqual(expect.objectContaining({
      query: { kind: 'missing_cost_basis', pnlFromTimestamp: '12', pnlReportScope: 'true', pnlToTimestamp: '45' },
    }));
  });
});
