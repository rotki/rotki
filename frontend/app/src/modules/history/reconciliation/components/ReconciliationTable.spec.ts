import type { useAddressNameResolution } from '@/modules/accounts/address-book/use-address-name-resolution';
import type { SpamPrediction, SpamPredictionResponse, SpamPredictionToken } from '@/modules/assets/api/use-asset-spam-prediction-api';
import type { useLocations } from '@/modules/core/common/use-locations';
import type { useSupportedChains } from '@/modules/core/common/use-supported-chains';
import type { useHistoryEventCounterpartyMappings } from '@/modules/history/events/mapping/use-history-event-counterparty-mappings';
import type { ReconciliationAccount, ReconciliationBucket, StatusCounts } from '@/modules/history/reconciliation/schemas';
import type { AccountDetailState } from '@/modules/history/reconciliation/use-bucket-reconciliation-store';
import { bigNumberify, Blockchain } from '@rotki/common';
import { createMock } from '@test/utils/create-mock';
import { flushPromises, mount } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { computed, defineComponent, nextTick, toValue } from 'vue';
import SpamLabel from '@/modules/assets/spam/SpamLabel.vue';
import { beginSession, endSession } from '@/modules/core/session/session-lifecycle';
import ReconciliationTable from '@/modules/history/reconciliation/components/ReconciliationTable.vue';
import { accountKeyOf } from '@/modules/history/reconciliation/use-reconciliation-rows';
import { PrivacyMode } from '@/modules/session/types';
import { useSettingsRepo } from '@/modules/settings/settings-repo';
import { createRuiPlugin } from '@/plugins/rui';

const { predictSpam, trust } = await vi.hoisted(async () => {
  const { createSpamTokenTrustMock } = await import('@test/utils/mocks/spam-token-trust');
  return {
    predictSpam: vi.fn<(tokens: SpamPredictionToken[]) => Promise<SpamPredictionResponse>>(),
    trust: createSpamTokenTrustMock(),
  };
});
const { marked: markedAssets, pending: pendingAssets, trusted: trustedAssets } = trust;

vi.mock(import('@/modules/assets/api/use-asset-spam-prediction-api'), async importOriginal => ({
  ...await importOriginal(),
  useAssetSpamPredictionApi: (): { predictSpam: typeof predictSpam } => ({ predictSpam }),
}));

vi.mock('@/modules/assets/spam/use-spam-token-trust', () => ({ useSpamTokenTrust: trust.useSpamTokenTrust }));

vi.mock('@/modules/history/events/mapping/use-history-event-counterparty-mappings', () => ({
  useHistoryEventCounterpartyMappings: (): ReturnType<typeof useHistoryEventCounterpartyMappings> =>
    createMock<ReturnType<typeof useHistoryEventCounterpartyMappings>>({
      getBaseCounterpartyData: () => undefined,
    }),
}));

vi.mock('@/modules/accounts/address-book/use-address-name-resolution', () => ({
  useAddressNameResolution: (): ReturnType<typeof useAddressNameResolution> =>
    createMock<ReturnType<typeof useAddressNameResolution>>({
      getAddressName: () => undefined,
    }),
}));

vi.mock('@/modules/core/common/use-locations', () => ({
  useLocations: (): ReturnType<typeof useLocations> => createMock<ReturnType<typeof useLocations>>({
    useLocationData: location => computed(() => {
      const id = toValue(location);
      return id === 'ethereum' ? { identifier: 'ethereum', name: 'Ethereum' } : undefined;
    }),
  }),
}));

vi.mock('@/modules/core/common/use-supported-chains', () => ({
  useSupportedChains: (): ReturnType<typeof useSupportedChains> => createMock<ReturnType<typeof useSupportedChains>>({
    matchChain: (location: string) => (location === 'ethereum' ? Blockchain.ETH : undefined),
  }),
}));

/** Renders the slot after the symbol, where the table puts the spam label. */
const AssetDetails = defineComponent({
  name: 'AssetDetails',
  props: ['asset', 'display'],
  template: '<div><slot name="title-suffix" /></div>',
});

const RouterLinkStub = defineComponent({
  name: 'RouterLink',
  props: { to: { type: [Object, String], required: true } },
  template: '<a><slot /></a>',
});

function makeCounts(overrides: Partial<StatusCounts> = {}): StatusCounts {
  return {
    blocked: 0,
    mismatch: 0,
    notCompared: 0,
    pending: 1,
    reconciled: 0,
    ...overrides,
  };
}

function makeAccount(index: number): ReconciliationAccount {
  return {
    counts: makeCounts(),
    historySyncedTo: 1_700_000_000,
    isExchange: false,
    lastComparedAt: 1_700_000_000,
    lastEventTs: 1_700_000_000_000,
    location: 'ethereum',
    locationLabel: `0x${index.toString(16).padStart(40, '0')}`,
  };
}

function makeBucket(asset: string): ReconciliationBucket {
  return {
    asset,
    check: null,
    derivedBalance: bigNumberify('10'),
    issueId: null,
    issueKind: null,
    lastEventTs: 1_700_000_000_000,
    observedAt: 1_700_000_000,
    observedBalance: bigNumberify('10'),
    protocol: null,
    reasons: ['observation_superseded'],
    status: 'pending',
    stop: null,
  };
}

describe('reconciliationTable', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    predictSpam.mockReset();
    predictSpam.mockResolvedValue({});
    trustedAssets.value = new Set();
    markedAssets.value = new Set();
    pendingAssets.value = new Set();
  });

  afterEach(() => {
    endSession();
  });

  it('should render more than 10 account groups without silently clipping rows', () => {
    const accounts = Array.from({ length: 15 }, (_, idx) => makeAccount(idx + 1));
    const wrapper = mount(ReconciliationTable, {
      global: {
        plugins: [createPinia(), createRuiPlugin({})],
        stubs: {
          AssetDetails,
          CounterpartyDisplay: true,
          HashLink: true,
          RouterLink: RouterLinkStub,
        },
      },
      props: {
        accounts,
        details: {},
        view: 'all',
      },
    });

    expect(wrapper.findAll('[data-testid="reconciliation-account-row"]')).toHaveLength(15);
  });

  it('should auto-expand matching accounts when filtered and bubble inspect-trace events', async () => {
    const account = makeAccount(1);
    const bucket = makeBucket('eip155:1/erc20:0x6df1');
    bucket.status = 'reconciled';
    bucket.check = {
      accruedInterest: bigNumberify('5'),
      comparedAt: 100,
      delta: bigNumberify('0'),
      derivedBalance: bigNumberify('10'),
      observedAt: 100,
      observedBalance: bigNumberify('15'),
    };
    const detail: AccountDetailState = {
      buckets: [bucket],
      loaded: true,
      loading: false,
      pagination: { limit: 50, offset: 0, total: 1 },
      statusKey: 'all',
    };

    const wrapper = mount(ReconciliationTable, {
      global: {
        plugins: [createPinia(), createRuiPlugin({})],
        stubs: {
          AssetDetails,
          CounterpartyDisplay: true,
          HashLink: true,
          ReconciliationAmount: true,
          RouterLink: RouterLinkStub,
          TimeAgoDisplay: true,
        },
      },
      props: {
        accounts: [account],
        autoExpand: true,
        details: { [accountKeyOf(account)]: detail },
        view: 'all',
      },
    });

    // Forwarded even when `details[key].loaded` is true so `ensureAccount` validates `statusKey`
    expect(wrapper.emitted('expand')?.[0]).toStrictEqual([account]);

    expect(wrapper.find('[data-testid="reconciliation-accrued-interest"]').exists()).toBe(true);
    const inspectButton = wrapper.get('[data-testid="reconciliation-inspect-trace"]');
    await inspectButton.trigger('click');

    expect(wrapper.emitted('inspect-trace')?.[0]).toStrictEqual([{ account, bucket }]);
  });

  it('should cap auto-expanded accounts at 20 on broad filters', () => {
    const accounts = Array.from({ length: 25 }, (_, idx) => makeAccount(idx + 1));
    const wrapper = mount(ReconciliationTable, {
      global: {
        plugins: [createPinia(), createRuiPlugin({})],
        stubs: {
          AssetDetails,
          CounterpartyDisplay: true,
          HashLink: true,
          RouterLink: RouterLinkStub,
        },
      },
      props: {
        accounts,
        autoExpand: true,
        details: {},
        view: 'all',
      },
    });

    expect(wrapper.emitted('expand')).toHaveLength(20);
  });

  it('should re-emit expand when an already-open account returns after its cached details were cleared', async () => {
    const account = makeAccount(1);
    const detail: AccountDetailState = {
      buckets: [makeBucket('ETH')],
      loaded: true,
      loading: false,
      pagination: { limit: 50, offset: 0, total: 1 },
      statusKey: 'all',
    };
    const wrapper = mount(ReconciliationTable, {
      global: {
        plugins: [createPinia(), createRuiPlugin({})],
        stubs: {
          AssetDetails,
          CounterpartyDisplay: true,
          HashLink: true,
          ReconciliationAmount: true,
          RouterLink: RouterLinkStub,
          TimeAgoDisplay: true,
        },
      },
      props: {
        accounts: [account],
        autoExpand: true,
        details: { [accountKeyOf(account)]: detail },
        view: 'all',
      },
    });
    expect(wrapper.emitted('expand')).toHaveLength(1);

    await wrapper.setProps({ accounts: [], autoExpand: true, details: {} });
    await wrapper.setProps({ accounts: [account], autoExpand: false, details: {} });

    expect(wrapper.emitted('expand')).toHaveLength(2);
    expect(wrapper.emitted('expand')?.[1]).toStrictEqual([account]);
  });

  it('should reload an already-open account past the auto-expand limit after its details were evicted', async () => {
    const accounts = Array.from({ length: 22 }, (_, index) => makeAccount(index + 1));
    const target = accounts[21];
    const detail: AccountDetailState = {
      buckets: [makeBucket('ETH')],
      loaded: true,
      loading: false,
      pagination: { limit: 50, offset: 0, total: 1 },
      statusKey: 'all',
    };
    const wrapper = mount(ReconciliationTable, {
      global: {
        plugins: [createPinia(), createRuiPlugin({})],
        stubs: {
          AssetDetails,
          CounterpartyDisplay: true,
          HashLink: true,
          ReconciliationAmount: true,
          RouterLink: RouterLinkStub,
          TimeAgoDisplay: true,
        },
      },
      props: {
        accounts: [target],
        autoExpand: true,
        details: { [accountKeyOf(target)]: detail },
        view: 'all',
      },
    });
    expect(wrapper.emitted('expand')).toHaveLength(1);

    await wrapper.setProps({ accounts: [], autoExpand: true, details: {} });
    await wrapper.setProps({ accounts, autoExpand: true, details: {} });

    const emittedAfterBroaden = (wrapper.emitted('expand') ?? []).slice(1).map(([item]) => item);
    expect(emittedAfterBroaden).toHaveLength(21);
    expect(emittedAfterBroaden).toContainEqual(target);
    expect(emittedAfterBroaden).not.toContainEqual(accounts[20]);
  });

  it('should ring and label flagged untrusted buckets as likely spam and marked ones as spam', async () => {
    beginSession();
    const token = 'eip155:1/erc20:0x6df1';
    const notFlaggedToken = 'eip155:1/erc20:0x6df4';
    const trustedToken = 'eip155:1/erc20:0xaaaa';
    const markedToken = 'eip155:1/erc20:0xbbbb';
    trustedAssets.value = new Set([trustedToken]);
    markedAssets.value = new Set([markedToken]);
    const prediction: SpamPrediction = {
      flagged: true,
      modelReasons: [],
      observedSignals: [],
      spamProbability: 0.89,
      threshold: 0.5,
    };
    predictSpam.mockResolvedValueOnce({
      [notFlaggedToken]: { ...prediction, flagged: false, spamProbability: 0.2 },
      [token]: prediction,
    });

    const account = makeAccount(1);
    const detail: AccountDetailState = {
      buckets: [
        makeBucket(token),
        makeBucket(notFlaggedToken),
        makeBucket(trustedToken),
        makeBucket('ETH'),
        makeBucket(markedToken),
      ],
      loaded: true,
      loading: false,
      pagination: { limit: 50, offset: 0, total: 5 },
      statusKey: 'all',
    };

    const wrapper = mount(ReconciliationTable, {
      global: {
        plugins: [createPinia(), createRuiPlugin({})],
        stubs: {
          AssetDetails,
          CounterpartyDisplay: true,
          HashLink: true,
          ReconciliationAmount: true,
          RouterLink: RouterLinkStub,
          SpamLabel: true,
          TimeAgoDisplay: true,
        },
      },
      props: {
        accounts: [account],
        autoExpand: true,
        details: { [accountKeyOf(account)]: detail },
        view: 'all',
      },
    });
    await flushPromises();

    expect(predictSpam).toHaveBeenCalledExactlyOnceWith([{ identifier: token }, { identifier: notFlaggedToken }]);
    expect(wrapper.findAll('th').map(th => th.text())).not.toContain('spam_estimate.label');
    const labels = wrapper.findAllComponents(SpamLabel).map(label => [label.props('assessment'), label.props('marked')]);
    expect(labels).toStrictEqual([
      [{ prediction, status: 'ready' }, false],
      [undefined, true],
    ]);
    const rings = wrapper.findAllComponents(AssetDetails).map(details => [details.props('asset'), details.props('display')?.ring]);
    expect(rings).toStrictEqual([
      [token, 'warning'],
      [notFlaggedToken, undefined],
      [trustedToken, undefined],
      [markedToken, 'error'],
      ['ETH', undefined],
    ]);
  });

  it('should show an unavailable notice and no chips when spam predictions fail or are unsupported', async () => {
    beginSession();
    const unsupportedToken = 'eip155:1/erc20:0x6df2';
    const unavailableToken = 'eip155:1/erc20:0x6df3';
    predictSpam
      .mockResolvedValueOnce({ [unsupportedToken]: null })
      .mockRejectedValueOnce(new Error('colibri offline'));

    const account1 = makeAccount(1);
    const account2 = makeAccount(2);
    const detail1: AccountDetailState = {
      buckets: [makeBucket(unsupportedToken)],
      loaded: true,
      loading: false,
      pagination: { limit: 50, offset: 0, total: 1 },
      statusKey: 'all',
    };
    const detail2: AccountDetailState = {
      buckets: [makeBucket(unavailableToken)],
      loaded: true,
      loading: false,
      pagination: { limit: 50, offset: 0, total: 1 },
      statusKey: 'all',
    };

    const wrapper = mount(ReconciliationTable, {
      global: {
        plugins: [createPinia(), createRuiPlugin({})],
        stubs: {
          AssetDetails,
          CounterpartyDisplay: true,
          HashLink: true,
          ReconciliationAmount: true,
          RouterLink: RouterLinkStub,
          SpamLabel: true,
          TimeAgoDisplay: true,
        },
      },
      props: {
        accounts: [account1],
        autoExpand: true,
        details: { [accountKeyOf(account1)]: detail1 },
        view: 'all',
      },
    });
    await flushPromises();

    expect(predictSpam).toHaveBeenCalledExactlyOnceWith([{ identifier: unsupportedToken }]);
    expect(wrapper.find('[data-testid="reconciliation-spam-unavailable"]').exists()).toBe(false);
    expect(wrapper.findAllComponents(SpamLabel)).toHaveLength(0);

    await wrapper.setProps({
      accounts: [account2],
      autoExpand: true,
      details: { [accountKeyOf(account2)]: detail2 },
    });
    await flushPromises();

    expect(wrapper.get('[data-testid="reconciliation-spam-unavailable"]').text()).toBe('spam_estimate.unavailable_notice');
    expect(wrapper.findAllComponents(SpamLabel)).toHaveLength(0);
  });

  it('should expose distinct accessible toggle buttons for two same-chain accounts, toggle aria-expanded, and respect privacy mode', async () => {
    const pinia = createPinia();
    setActivePinia(pinia);
    const addr1 = '0xAb5801a7D398351b8bE11C439e05C5B3259aeC9B';
    const addr2 = '0xd8dA6BF26964aF9D7eEd9e03E53415D37aA96045';
    const account1 = { ...makeAccount(1), locationLabel: addr1 };
    const account2 = { ...makeAccount(2), locationLabel: addr2 };

    const wrapper = mount(ReconciliationTable, {
      global: {
        plugins: [pinia, createRuiPlugin({})],
        stubs: {
          AssetDetails,
          CounterpartyDisplay: true,
          HashLink: true,
          RouterLink: RouterLinkStub,
        },
      },
      props: {
        accounts: [account1, account2],
        details: {},
        view: 'all',
      },
    });

    const toggles = wrapper.findAll('[data-testid="reconciliation-account-toggle"]');
    expect(toggles).toHaveLength(2);
    expect(toggles[0].element.tagName).toBe('BUTTON');
    expect(toggles[1].element.tagName).toBe('BUTTON');
    expect(toggles[0].attributes('aria-expanded')).toBe('false');
    expect(toggles[1].attributes('aria-expanded')).toBe('false');

    const label1 = toggles[0].attributes('aria-label');
    const label2 = toggles[1].attributes('aria-label');
    expect(label1).toBe('data_issues.reconciliation.action.toggle_account::0xAb58...eC9B, Ethereum');
    expect(label2).toBe('data_issues.reconciliation.action.toggle_account::0xd8dA...6045, Ethereum');
    expect(label1).not.toBe(label2);

    await toggles[0].trigger('click');
    expect(toggles[0].attributes('aria-expanded')).toBe('true');
    expect(toggles[0].attributes('aria-label')).toBe(label1);
    expect(wrapper.emitted('expand')?.[0]).toStrictEqual([account1]);

    await toggles[0].trigger('click');
    expect(toggles[0].attributes('aria-expanded')).toBe('false');

    useSettingsRepo(pinia).updateFrontend({ privacyMode: PrivacyMode.PRIVATE, scrambleMultiplier: 3 });
    await nextTick();

    const privateLabel1 = toggles[0].attributes('aria-label') ?? '';
    const privateLabel2 = toggles[1].attributes('aria-label') ?? '';
    expect(privateLabel1).toContain('Ethereum');
    expect(privateLabel2).toContain('Ethereum');
    expect(privateLabel1).not.toBe(privateLabel2);
    expect(privateLabel1).not.toContain('0xAb58');
    expect(privateLabel1).not.toContain('eC9B');
    expect(privateLabel2).not.toContain('0xd8dA');
    expect(privateLabel2).not.toContain('6045');
  });
});
