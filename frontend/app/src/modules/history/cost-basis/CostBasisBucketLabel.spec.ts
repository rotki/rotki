import { mount, type VueWrapper } from '@vue/test-utils';
import { describe, expect, it, vi } from 'vitest';
import CostBasisBucketLabel from '@/modules/history/cost-basis/CostBasisBucketLabel.vue';

vi.mock('@/modules/core/common/use-supported-chains', () => ({
  useSupportedChains: (): { getChainName: (location: string) => string; matchChain: (location: string) => string | undefined } => ({
    getChainName: (location: string): string => location,
    matchChain: (location: string): string | undefined => (location === 'ethereum' ? 'eth' : undefined),
  }),
}));

vi.mock('@/modules/history/events/mapping/use-history-event-counterparty-mappings', () => ({
  useHistoryEventCounterpartyMappings: (): Record<string, unknown> => ({
    getBaseCounterpartyData: (protocol: string): { label: string } | undefined =>
      protocol === 'bucket_hypercore' ? { label: 'HyperCore' } : undefined,
  }),
}));

const stubs = {
  BucketAccount: { props: ['account', 'location'], template: '<i class="bucket-account" :data-location="location">{{ account }}</i>' },
  LocationIcon: true,
  RuiTooltip: { template: '<div><slot name="activator" /><div class="tooltip"><slot /></div></div>' },
};

function mountLabel(props: { location: string; locationLabel?: string | null; method?: string; protocol?: string | null }): VueWrapper {
  return mount(CostBasisBucketLabel, {
    global: { stubs },
    props: { locationLabel: null, method: 'fifo', protocol: null, ...props },
  });
}

function holder(wrapper: VueWrapper): string | undefined {
  const element = wrapper.find('[data-testid=cost-basis-bucket-holder]');
  return element.exists() ? element.text() : undefined;
}

describe('costBasisBucketLabel.vue', () => {
  it('should name the wallet on a chain and nothing on an exchange', () => {
    expect(holder(mountLabel({ location: 'ethereum' }))).toBe('accounting_overlay.wallet');
    expect(holder(mountLabel({ location: 'kraken' }))).toBeUndefined();
  });

  it('should name the protocol when there is one, and join the account label to it', () => {
    const wrapper = mountLabel({ location: 'ethereum', locationLabel: '0xA', protocol: 'aave' });
    expect(holder(wrapper)?.replaceAll(/\s/g, '')).toBe('aave·0xA');
    expect(wrapper.get('.bucket-account').attributes('data-location')).toBe('ethereum');
    expect(holder(mountLabel({ location: 'hyperliquid', protocol: 'bucket_hypercore' }))).toBe('HyperCore');
    expect(holder(mountLabel({ location: 'kraken', locationLabel: 'main' }))).toBe('main');
  });

  it('should identify France and describe the portfolio method in its tooltip', () => {
    const wrapper = mountLabel({ location: 'ethereum', method: 'france' });
    expect(wrapper.get('[data-testid=cost-basis-method]').text()).toBe('account_settings.cost_basis_method_settings.france');
    expect(wrapper.get('.tooltip').text()).toBe('account_settings.cost_basis_method_settings.labels.france');
  });

  it('should label the Canadian pool with the country and explain the method', () => {
    const wrapper = mountLabel({ location: 'ethereum', method: 'canada' });
    expect(wrapper.get('[data-testid=cost-basis-method]').text()).toBe('account_settings.cost_basis_method_settings.canada.name');
    expect(wrapper.get('.tooltip').text()).toBe('account_settings.cost_basis_method_settings.labels.canada');
  });

  it.each(['hifo', 'uk'])('should show %s and its full name', (method) => {
    const wrapper = mountLabel({ location: 'ethereum', method });
    expect(wrapper.get('[data-testid=cost-basis-method]').text()).toBe(method);
    expect(wrapper.get('.tooltip').text()).toBe(`account_settings.cost_basis_method_settings.labels.${method}`);
  });
});
