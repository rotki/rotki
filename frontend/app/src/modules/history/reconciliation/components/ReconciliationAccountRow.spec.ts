import type { useAddressNameResolution } from '@/modules/accounts/address-book/use-address-name-resolution';
import type { useLocations } from '@/modules/core/common/use-locations';
import type { useSupportedChains } from '@/modules/core/common/use-supported-chains';
import type { ReconciliationAccount, StatusCounts } from '@/modules/history/reconciliation/schemas';
import { Blockchain } from '@rotki/common';
import { createMock } from '@test/utils/create-mock';
import { mount, type VueWrapper } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { computed, nextTick, toValue } from 'vue';
import { createStatusError } from '@/modules/core/api/response-handlers';
import ReconciliationAccountRow from '@/modules/history/reconciliation/components/ReconciliationAccountRow.vue';
import { PrivacyMode } from '@/modules/session/types';
import { useSettingsRepo } from '@/modules/settings/settings-repo';

const ADDRESS_A = '0xAb5801a7D398351b8bE11C439e05C5B3259aeC9B';
const ADDRESS_B = '0xd8dA6BF26964aF9D7eEd9e03E53415D37aA96045';

const { getAddressNameMock } = vi.hoisted(() => ({
  getAddressNameMock: vi.fn<(address: string, blockchain?: string) => string | undefined>(() => undefined),
}));

vi.mock('@/modules/accounts/address-book/use-address-name-resolution', () => ({
  useAddressNameResolution: (): ReturnType<typeof useAddressNameResolution> =>
    createMock<ReturnType<typeof useAddressNameResolution>>({
      getAddressName: getAddressNameMock,
    }),
}));

vi.mock('@/modules/core/common/use-supported-chains', () => ({
  useSupportedChains: (): ReturnType<typeof useSupportedChains> => createMock<ReturnType<typeof useSupportedChains>>({
    matchChain: (location: string) => (location === 'ethereum' ? Blockchain.ETH : undefined),
  }),
}));

const LOCATION_NAMES: Record<string, string> = {
  aave: 'Aave',
  bybit: 'Bybit',
  ethereum: 'Ethereum',
  kraken: 'Kraken',
};

vi.mock('@/modules/core/common/use-locations', () => ({
  useLocations: (): ReturnType<typeof useLocations> => createMock<ReturnType<typeof useLocations>>({
    useLocationData: location => computed(() => {
      const id = toValue(location);
      const name = id ? LOCATION_NAMES[id] : undefined;
      return id && name ? { identifier: id, name } : undefined;
    }),
  }),
}));

function counts(overrides: Partial<StatusCounts>): StatusCounts {
  return { blocked: 0, mismatch: 0, notCompared: 0, pending: 0, reconciled: 0, ...overrides };
}

function account(overrides: Partial<ReconciliationAccount> = {}): ReconciliationAccount {
  return {
    counts: counts({ reconciled: 1 }),
    historySyncedTo: null,
    isExchange: false,
    lastComparedAt: null,
    lastEventTs: null,
    location: 'ethereum',
    locationLabel: ADDRESS_A,
    ...overrides,
  };
}

function mountRow(props: {
  account: ReconciliationAccount;
  error?: unknown;
}): VueWrapper {
  return mount(ReconciliationAccountRow, {
    global: { stubs: { HashLink: { template: '<span data-testid="hash-link" />' } } },
    props: { colspan: 5, isOpen: false, view: 'all', ...props },
  });
}

describe('reconciliation account row', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    getAddressNameMock.mockReset();
    getAddressNameMock.mockReturnValue(undefined);
  });

  it('should show an exchange label in full instead of shortening it like an address', () => {
    const wrapper = mountRow({ account: account({ isExchange: true, location: 'kraken', locationLabel: 'kraken account' }) });

    expect(wrapper.find('[data-testid="hash-link"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="reconciliation-account-label"]').text()).toBe('kraken account');
  });

  it('should label an unlabeled exchange account as an exchange account instead of protocol positions', () => {
    const wrapper = mountRow({ account: account({ isExchange: true, location: 'bybit', locationLabel: null }) });

    expect(wrapper.get('[data-testid="reconciliation-account-fallback-label"]').text())
      .toBe('data_issues.reconciliation.no_exchange_label');
  });

  it('should label an unlabeled non-exchange account as protocol positions', () => {
    const wrapper = mountRow({ account: account({ isExchange: false, location: 'aave', locationLabel: null }) });

    expect(wrapper.get('[data-testid="reconciliation-account-fallback-label"]').text())
      .toBe('data_issues.reconciliation.no_account_label');
  });

  it('should link a chain account label as an address', () => {
    const wrapper = mountRow({ account: account() });

    expect(wrapper.find('[data-testid="hash-link"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="reconciliation-account-label"]').exists()).toBe(false);
  });

  it.each([
    [{ mismatch: 1, blocked: 1 }, 'bg-rui-error'],
    [{ blocked: 1 }, 'bg-rui-warning'],
  ])('should colour the attention dot by the most urgent status for %o', (overrides, expected) => {
    const wrapper = mountRow({ account: account({ counts: counts(overrides) }) });

    expect(wrapper.get('[data-testid="reconciliation-account-attention"]').classes()).toContain(expected);
  });

  it('should name why the account failed to load instead of the raw summary', () => {
    const wrapper = mountRow({
      account: account(),
      error: createStatusError(500, 'database is locked', { cause: 'internal', message: 'database is locked', result: null }),
    });

    const strip = wrapper.get('[data-testid="reconciliation-account-failure"]');
    expect(strip.text()).toContain('data_issues.reconciliation.failure.account');
    expect(strip.text()).toContain('database is locked');
    expect(wrapper.find('[data-testid="reconciliation-account-summary"]').exists()).toBe(false);
  });

  it('should give the expand toggle a localized accessible name with network and distinct account labels', () => {
    getAddressNameMock.mockImplementation(address => (address === ADDRESS_A ? 'Treasury' : undefined));

    const named = mountRow({ account: account({ locationLabel: ADDRESS_A }) });
    const raw = mountRow({ account: account({ locationLabel: ADDRESS_B }) });
    const exchange = mountRow({ account: account({ isExchange: true, location: 'kraken', locationLabel: 'Kraken 1' }) });
    const unlabeledExchange = mountRow({ account: account({ isExchange: true, location: 'bybit', locationLabel: null }) });
    const unlabeledProtocol = mountRow({ account: account({ isExchange: false, location: 'aave', locationLabel: null }) });

    const namedLabel = named.get('[data-testid="reconciliation-account-toggle"]').attributes('aria-label');
    const rawLabel = raw.get('[data-testid="reconciliation-account-toggle"]').attributes('aria-label');

    expect(namedLabel).toBe('data_issues.reconciliation.action.toggle_account::Treasury, Ethereum');
    expect(rawLabel).toBe('data_issues.reconciliation.action.toggle_account::0xd8dA...6045, Ethereum');
    expect(namedLabel).not.toBe(rawLabel);
    expect(named.find('[data-testid="reconciliation-account-toggle"] [aria-hidden="true"]').exists()).toBe(true);
    expect(exchange.get('[data-testid="reconciliation-account-toggle"]').attributes('aria-label'))
      .toBe('data_issues.reconciliation.action.toggle_account::Kraken 1, Kraken');
    expect(unlabeledExchange.get('[data-testid="reconciliation-account-toggle"]').attributes('aria-label'))
      .toBe('data_issues.reconciliation.action.toggle_account::data_issues.reconciliation.no_exchange_label, Bybit');
    expect(unlabeledProtocol.get('[data-testid="reconciliation-account-toggle"]').attributes('aria-label'))
      .toBe('data_issues.reconciliation.action.toggle_account::data_issues.reconciliation.no_account_label, Aave');
  });

  it.each([
    ['semi-private', { privacyMode: PrivacyMode.SEMI_PRIVATE, scrambleMultiplier: 3 }],
    ['private', { privacyMode: PrivacyMode.PRIVATE, scrambleMultiplier: 3 }],
    ['scramble setting', { scrambleData: true, scrambleMultiplier: 3 }],
  ])('should hide raw addresses and aliases in aria-label under %s mode while keeping same-chain accounts distinct', async (_, settings) => {
    getAddressNameMock.mockImplementation(address => (address === ADDRESS_A ? 'Treasury' : 'Hot wallet'));
    useSettingsRepo().updateFrontend(settings);

    const first = mountRow({ account: account({ locationLabel: ADDRESS_A }) });
    const second = mountRow({ account: account({ locationLabel: ADDRESS_B }) });
    const unhydratedChain = mountRow({ account: account({ location: 'arbitrum_one', locationLabel: ADDRESS_A }) });
    await nextTick();

    const firstLabel = first.get('[data-testid="reconciliation-account-toggle"]').attributes('aria-label') ?? '';
    const secondLabel = second.get('[data-testid="reconciliation-account-toggle"]').attributes('aria-label') ?? '';
    const unhydratedLabel = unhydratedChain.get('[data-testid="reconciliation-account-toggle"]').attributes('aria-label') ?? '';

    expect(firstLabel).toContain('Ethereum');
    expect(secondLabel).toContain('Ethereum');
    expect(firstLabel).not.toBe(secondLabel);

    for (const leaked of [ADDRESS_A, '0xAb58', 'eC9B', 'Treasury']) {
      expect(firstLabel).not.toContain(leaked);
      expect(unhydratedLabel).not.toContain(leaked);
    }
    for (const leaked of [ADDRESS_B, '0xd8dA', '6045', 'Hot wallet'])
      expect(secondLabel).not.toContain(leaked);
  });

  it.each([
    ['semi-private', { privacyMode: PrivacyMode.SEMI_PRIVATE, scrambleData: false }],
    ['private', { privacyMode: PrivacyMode.PRIVATE, scrambleData: false }],
    ['scramble setting', { privacyMode: PrivacyMode.NORMAL, scrambleData: true }],
  ])('should hide exchange nicknames throughout the row and aria-label under %s mode', async (_, privacy) => {
    const settings = useSettingsRepo();
    const wrapper = mountRow({ account: account({ isExchange: true, location: 'kraken', locationLabel: 'Trading' }) });
    const toggle = wrapper.get('[data-testid="reconciliation-account-toggle"]');

    expect(wrapper.text()).toContain('Trading');
    expect(toggle.attributes('aria-label')).toBe('data_issues.reconciliation.action.toggle_account::Trading, Kraken');

    settings.updateFrontend(privacy);
    await nextTick();
    expect(wrapper.text()).not.toContain('Trading');
    expect(wrapper.find('[data-testid="reconciliation-account-label"]').exists()).toBe(false);
    expect(toggle.attributes('aria-label'))
      .toBe('data_issues.reconciliation.action.toggle_account::data_issues.reconciliation.no_exchange_label, Kraken');

    settings.updateFrontend({ privacyMode: PrivacyMode.NORMAL, scrambleData: false });
    await nextTick();
    expect(wrapper.text()).toContain('Trading');
    expect(toggle.attributes('aria-label')).toBe('data_issues.reconciliation.action.toggle_account::Trading, Kraken');
  });
});
