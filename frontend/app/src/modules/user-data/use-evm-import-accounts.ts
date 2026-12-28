import type { AddressAccount } from '@/modules/accounts/blockchain-accounts';
import { get } from '@vueuse/shared';
import { computed, type ComputedRef, type MaybeRefOrGetter, toValue, watch, type WritableComputedRef } from 'vue';
import { isAddressAccount } from '@/modules/accounts/account-utils';
import { useAccountLoadState } from '@/modules/accounts/use-account-load-state';
import { useBlockchainAccountsStore } from '@/modules/accounts/use-blockchain-accounts-store';
import { useSupportedChains } from '@/modules/core/common/use-supported-chains';

interface AccountState {
  address: string;
  chain: string;
}

interface UseEvmImportAccountsReturn {
  readonly evmChain: ComputedRef<string>;
  readonly failed: ComputedRef<boolean>;
  readonly modelSelected: WritableComputedRef<AddressAccount[]>;
  readonly options: ComputedRef<string[]>;
  readonly pending: ComputedRef<boolean>;
}

/** Resolve the same address against the selected chain each time the tracked accounts change. */
export function useEvmImportAccounts(state: AccountState, files: MaybeRefOrGetter<readonly File[]>): UseEvmImportAccountsReturn {
  const accounts = useBlockchainAccountsStore();
  const { ready } = useAccountLoadState();
  const { txEvmChains, getEvmChainName } = useSupportedChains();

  const chains = computed<string[]>(() => get(txEvmChains).map(({ id }) => id));
  const pending = computed<boolean>(() => !get(ready));
  const failed = computed<boolean>(() => get(chains).some(chain => accounts.hasFetchFailed(chain)));
  const options = computed<string[]>(() => get(chains).filter(chain => accounts.getAccounts(chain).some(isAddressAccount)));
  const addresses = computed<AddressAccount[]>(() => accounts.getAccounts(state.chain).filter(isAddressAccount));
  const evmChain = computed<string>(() => getEvmChainName(state.chain) ?? '');
  const modelSelected = computed<AddressAccount[]>({
    get: () => get(addresses).filter(account => account.address === state.address),
    set: (value: AddressAccount[]) => {
      state.address = value[0]?.address ?? '';
    },
  });

  watch([options, pending], ([available, waiting]) => {
    if (!available.includes(state.chain))
      state.chain = !waiting && available.length === 1 ? available[0] : '';
  }, { immediate: true });

  watch([addresses, (): readonly File[] => toValue(files)], ([available, selectedFiles]) => {
    if (available.some(account => account.address === state.address))
      return;

    if (available.length === 1) {
      state.address = available[0].address;
      return;
    }

    const names = selectedFiles.map(file => file.name.toLowerCase());
    const matches = names.length > 0
      ? available.filter(account => names.every(name => name.includes(account.address.toLowerCase())))
      : [];
    state.address = matches.length === 1 ? matches[0].address : '';
  }, { immediate: true });

  return { evmChain, failed, modelSelected, options, pending };
}
