import type { AddressAccount } from '@/modules/accounts/blockchain-accounts';
import type { EvmImportReport, useEvmCsvImport } from '@/modules/user-data/use-evm-csv-import';
import { Blockchain } from '@rotki/common';
import { findStub } from '@test/utils/component-vm';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { get, set } from '@vueuse/shared';
import { createPinia, setActivePinia } from 'pinia';
import { err, ok } from 'plainfp/result';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { computed, defineComponent, nextTick, ref } from 'vue';
import { useBlockchainAccountsStore } from '@/modules/accounts/use-blockchain-accounts-store';
import { Cancelled, TaskFailed } from '@/modules/core/tasks/task-result';
import EvmTransactionsImport from './EvmTransactionsImport.vue';
import '@test/i18n';

const primary: AddressAccount = { address: '0x1111111111111111111111111111111111111111', chain: Blockchain.BASE, kind: 'address' };
const other: AddressAccount = { address: '0x2222222222222222222222222222222222222222', chain: Blockchain.ETH, kind: 'address' };
const files = [new File(['data'], 'calls.csv'), new File(['tokens'], 'tokens.csv')];
const item: EvmImportReport['files'][number] = {
  duplicates: 1,
  errors: [],
  explorer: 'etherscan',
  failed: 0,
  imported: 2,
  invalid: 0,
  kind: 'internal',
  limit: null,
  rows: 4,
  skipped: 1,
};
const success: EvmImportReport = {
  failedHashes: [],
  fetched: 2,
  files: [item, { ...item, kind: 'tokens' }],
  pendingHashes: [],
  protectedHashes: [],
  uniqueHashes: 3,
};

const importFiles = vi.fn<ReturnType<typeof useEvmCsvImport>['importFiles']>();
const active = ref<boolean>(false);
const hidden = ref<boolean>(false);
const ready = ref<boolean>(true);
const removeFile = vi.fn<() => void>();

vi.mock('@/modules/user-data/use-evm-csv-import', () => ({
  useEvmCsvImport: (): ReturnType<typeof useEvmCsvImport> => ({ importFiles, loading: computed<boolean>(() => get(active)), progress: computed<string>(() => 'Checking transactions') }),
}));

vi.mock('@/modules/accounts/use-account-load-state', () => ({
  useAccountLoadState: (): object => ({ ready }),
}));

vi.mock('@/modules/settings/use-scramble', () => ({
  useScramble: (): object => ({ scrambleData: hidden }),
}));

vi.mock('@/modules/core/common/use-supported-chains', () => ({
  useSupportedChains: (): object => ({
    getEvmChainName: (id: string): string => id === Blockchain.ETH ? 'ethereum' : id,
    txEvmChains: computed(() => [Blockchain.ETH, Blockchain.BASE, Blockchain.GNOSIS].map(id => ({ id }))),
  }),
}));

const uploadStub = defineComponent({
  emits: ['update:modelValue', 'error'],
  name: 'RuiFileUpload',
  props: ['modelValue', 'loading', 'disabled', 'multiple', 'accept'],
  setup(_, { emit, expose }) {
    function clear(): void {
      removeFile();
      emit('update:modelValue', []);
    }
    expose({ removeFile: clear });
    return { clear };
  },
  template: '<div><slot name="preview" :remove="clear" /></div>',
});

function mountImport(): ImportWrapper {
  return mount(EvmTransactionsImport, {
    global: {
      stubs: {
        BlockchainAccountSelector: { emits: ['update:modelValue'], props: ['modelValue', 'field', 'source', 'disabled'], template: '<div />' },
        ChainSelect: { emits: ['update:modelValue'], props: ['modelValue', 'items', 'disabled'], template: '<div />' },
        ExternalLink: { props: ['url'], template: '<a :href="url"><slot /></a>' },
        InternalLink: { props: ['to'], template: '<span><slot /></span>' },
        RuiAlert: { template: '<div><slot /></div>' },
        RuiButton: { props: ['loading', 'disabled'], template: '<button :disabled="disabled"><slot /></button>' },
        RuiFileUpload: uploadStub,
        RuiIcon: true,
        RuiProgress: { template: '<div role="progressbar" />' },
      },
    },
  });
}

type ImportWrapper = VueWrapper<InstanceType<typeof EvmTransactionsImport>>;

const submit = '[data-testid=evm-import-submit]';
const account = '[data-testid=evm-import-account]';
const chain = '[data-testid=evm-import-chain]';
const uploader = '[data-testid=evm-import-files]';
const report = '[data-testid=evm-import-result]';

function submitLabels(wrapper: ImportWrapper): string[] {
  return wrapper.get(submit).findAll('[aria-hidden="false"]').map(label => label.text());
}

async function pick(wrapper: ImportWrapper, selected: File[] = files): Promise<void> {
  findStub(wrapper, uploader).vm.$emit('update:modelValue', selected);
  await nextTick();
}

async function send(wrapper: ImportWrapper): Promise<void> {
  await wrapper.get('form').trigger('submit');
  await flushPromises();
}

describe('evm transactions import', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    useBlockchainAccountsStore().updateAccounts(Blockchain.BASE, [primary]);
    set(active, false);
    set(ready, true);
    set(hidden, false);
    vi.clearAllMocks();
    importFiles.mockResolvedValue(ok(success));
  });

  it('should distinguish loading, missing accounts and failed account reads', async () => {
    const store = useBlockchainAccountsStore();
    store.updateAccounts(Blockchain.BASE, []);
    store.updateAccounts(Blockchain.SOLANA, [{ ...primary, chain: Blockchain.SOLANA }]);
    set(ready, false);
    const wrapper = mountImport();
    expect(wrapper.find('[role=progressbar]').exists()).toBe(true);
    expect(wrapper.find(submit).exists()).toBe(false);
    set(ready, true);
    await nextTick();
    expect(wrapper.get('[data-testid=evm-import-empty]').text()).toContain('import_data.evm.add');
    store.markFetchFailed(Blockchain.ETH);
    await nextTick();
    expect(wrapper.text()).toContain('import_data.evm.accounts_failed');
    expect(wrapper.text()).not.toContain('import_data.evm.empty');
  });

  it('should select a single tracked account, link its exports and display the report in file order', async () => {
    const wrapper = mountImport();
    expect(findStub(wrapper, chain).props('modelValue')).toBe(Blockchain.BASE);
    expect(findStub(wrapper, account).props('modelValue')).toEqual([primary]);
    expect(wrapper.findAll('[data-testid=evm-export-link]').map(link => link.attributes('href'))).toEqual(
      ['address', 'internaltxns', 'addresstokentxns', 'addressnfttxns'].map(type => `https://basescan.org/exportData?type=${type}&a=${primary.address}`),
    );
    expect(wrapper.get('[data-testid=evm-blockscout-link]').attributes('href')).toBe(`https://base.blockscout.com/address/${primary.address}`);
    expect(findStub(wrapper, submit).props('disabled')).toBe(true);
    await pick(wrapper);
    expect(findStub(wrapper, submit).props('disabled')).toBe(false);
    await send(wrapper);
    expect(importFiles).toHaveBeenCalledWith({ address: primary.address, evmChain: 'base', files });
    expect(removeFile).toHaveBeenCalledOnce();
    expect(findStub(wrapper, submit).props('disabled')).toBe(true);
    expect(wrapper.get(report).text()).toContain('import_data.evm.summary::2, 3');
    const rows = wrapper.findAll('[data-testid=evm-import-file-result]');
    expect(rows[0].text()).toContain('calls.csv');
    expect(rows[1].text()).toContain('tokens.csv');
    expect(wrapper.get(report).text()).toContain('import_data.evm.history');
    await pick(wrapper);
    expect(wrapper.find(report).exists()).toBe(false);
  });

  it('should never carry a stale address across chains and should match an unambiguous export filename', async () => {
    const store = useBlockchainAccountsStore();
    store.updateAccounts(Blockchain.ETH, [other, { ...primary, chain: Blockchain.ETH }]);
    store.updateAccounts(Blockchain.GNOSIS, [{ ...other, chain: Blockchain.GNOSIS }]);
    const wrapper = mountImport();
    expect(findStub(wrapper, chain).props('modelValue')).toBe('');
    await pick(wrapper, [new File(['csv'], `export-${other.address}.csv`)]);
    await send(wrapper);
    expect(importFiles).not.toHaveBeenCalled();
    findStub(wrapper, chain).vm.$emit('update:modelValue', Blockchain.ETH);
    await nextTick();
    expect(findStub(wrapper, account).props('modelValue')).toEqual([other]);
    findStub(wrapper, chain).vm.$emit('update:modelValue', Blockchain.BASE);
    await nextTick();
    expect(findStub(wrapper, account).props('modelValue')).toEqual([primary]);
    findStub(wrapper, chain).vm.$emit('update:modelValue', Blockchain.GNOSIS);
    await nextTick();
    expect(wrapper.find('[data-testid=evm-export-link]').exists()).toBe(false);
    expect(wrapper.get('[data-testid=evm-blockscout-link]').attributes('href')).toBe(`https://gnosisscan.io/address/${other.address}`);
  });

  it('should keep partial imports retryable, explain the cap, and protect identifiers in privacy mode', async () => {
    const wrapper = mountImport();
    const partial = {
      ...success,
      failedHashes: ['failed-hash'],
      files: [{ ...item, errors: ['Row 5: Invalid amount'], invalid: 1, limit: 5000 }, item],
      pendingHashes: ['pending-hash'],
      protectedHashes: ['edited-hash'],
    };
    expect(submitLabels(wrapper)).toEqual(['common.actions.import']);
    importFiles.mockResolvedValueOnce(ok(partial));
    await pick(wrapper);
    await send(wrapper);
    const feedback = wrapper.get(report);
    expect(feedback.text()).toContain('Row 5: Invalid amount');
    expect(feedback.text()).toContain('import_data.evm.limit::5000');
    expect(feedback.text()).toContain('failed-hash');
    expect(feedback.text()).toContain('pending-hash');
    expect(feedback.text()).toContain('edited-hash');
    expect(feedback.text()).toContain('import_data.evm.retry_help');
    expect(feedback.text()).toContain('import_data.evm.rpc_settings');
    expect(submitLabels(wrapper)).toEqual(['import_data.evm.retry']);
    expect(removeFile).not.toHaveBeenCalled();
    set(hidden, true);
    await nextTick();
    expect(wrapper.text()).not.toContain('calls.csv');
    expect(wrapper.text()).not.toContain('-hash');
    expect(wrapper.find('[data-testid=evm-export-link]').exists()).toBe(false);
    await send(wrapper);
    expect(removeFile).toHaveBeenCalledOnce();
    expect(wrapper.get(report).text()).toContain('import_data.evm.complete');
    expect(submitLabels(wrapper)).toEqual(['common.actions.import']);
  });

  it('should block concurrent imports and keep input for actionable failures and cancellation', async () => {
    const wrapper = mountImport();
    await pick(wrapper);
    set(active, true);
    await nextTick();
    expect(findStub(wrapper, uploader).props('disabled')).toBe(true);
    expect(wrapper.get('[role=status]').text()).toBe('Checking transactions');
    expect(findStub(wrapper, chain).props('disabled')).toBe(true);
    expect(findStub(wrapper, account).props('disabled')).toBe(true);
    await send(wrapper);
    expect(importFiles).not.toHaveBeenCalled();
    set(active, false);
    importFiles.mockResolvedValueOnce(err(TaskFailed({ message: 'Address is no longer tracked' })));
    await send(wrapper);
    expect(wrapper.get('[role=alert]').text()).toBe('Address is no longer tracked');
    importFiles.mockResolvedValueOnce(err(Cancelled({ message: 'cancelled' })));
    await send(wrapper);
    expect(wrapper.find('[role=alert]').exists()).toBe(false);
    expect(removeFile).not.toHaveBeenCalled();
    expect(findStub(wrapper, uploader).props('modelValue')).toEqual(files);
  });
});
