import type { AccountPayload, Accounts, BlockchainAccount } from '@/modules/accounts/blockchain-accounts';
import { get, set } from '@vueuse/shared';
import { acceptHMRUpdate, defineStore } from 'pinia';
import { ref } from 'vue';
import { getAccountAddress } from '@/modules/accounts/account-utils';
import { onSessionCleared } from '@/modules/core/session/session-lifecycle';
import { removeTags, renameTags } from '@/modules/tags/tag-utils';

export const useBlockchainAccountsStore = defineStore('blockchain/accounts', () => {
  const accounts = ref<Accounts>({});
  const recentlyAddedAddresses = ref<Set<string>>(new Set());
  const revisions = ref<Record<string, number>>({});
  /** Chains whose accounts read failed, so they never got a key in {@link accounts}. */
  const failedChains = ref<Set<string>>(new Set());
  /** The timers that expire {@link recentlyAddedAddresses}, cleared with the session they belong to. */
  const addedAddressTimers = new Set<ReturnType<typeof setTimeout>>();

  const revisionOf = (chain: string): number => get(revisions)[chain] ?? 0;

  /**
   * Whether a chain's accounts read has finished, loaded or failed. Until it has, an empty list for
   * the chain means "not known yet", not "no accounts".
   */
  const isChainSettled = (chain: string): boolean => chain in get(accounts) || get(failedChains).has(chain);

  const hasFetchFailed = (chain: string): boolean => get(failedChains).has(chain);

  const markFetchFailed = (chain: string): void => {
    set(failedChains, new Set([...get(failedChains), chain]));
  };

  /**
   * Bumped whenever a chain's accounts are edited locally rather than read back from the backend,
   * which today means a delete. A read that started before the bump is carrying a pre-delete
   * snapshot, so `updateAccounts` would replace the chain wholesale and resurrect the account.
   * Readers capture the revision before querying and drop their write if it moved.
   */
  const invalidateChain = (chain: string): void => {
    set(revisions, { ...get(revisions), [chain]: revisionOf(chain) + 1 });
  };

  const updateAccounts = (chain: string, data: BlockchainAccount[]): void => {
    set(accounts, { ...get(accounts), [chain]: data });
    if (get(failedChains).has(chain)) {
      const failed = new Set(get(failedChains));
      failed.delete(chain);
      set(failedChains, failed);
    }
  };

  const updateAccountData = (data: AccountPayload): void => {
    const allAccounts = { ...get(accounts) };
    const { address, label, tags } = data;

    for (const chain in allAccounts) {
      const accounts: BlockchainAccount[] = [];
      for (const account of allAccounts[chain]) {
        if (getAccountAddress(account) !== address) {
          accounts.push(account);
        }
        else {
          accounts.push({
            ...account,
            label,
            tags: tags ?? [],
          });
        }
      }
      allAccounts[chain] = accounts;
    }
    set(accounts, allAccounts);
  };

  const getAccounts = (chain: string): BlockchainAccount[] => get(accounts)[chain] ?? [];

  const getAccountByAddress = (address: string, chain?: string): BlockchainAccount | undefined => {
    const knownAccounts = get(accounts);
    if (chain && knownAccounts[chain])
      return knownAccounts[chain].find(account => getAccountAddress(account) === address);

    return Object.values(knownAccounts)
      .flatMap(x => x)
      .find(account => getAccountAddress(account) === address);
  };

  const removeTag = (tag: string): void => {
    const copy = { ...get(accounts) };
    for (const chain in copy) {
      const accountData = copy[chain];
      copy[chain] = removeTags(accountData, tag);
    }

    set(accounts, copy);
  };

  const renameTag = (oldName: string, newName: string): void => {
    const copy = { ...get(accounts) };
    for (const chain in copy) {
      const accountData = copy[chain];
      copy[chain] = renameTags(accountData, oldName, newName);
    }

    set(accounts, copy);
  };

  const trackAddedAddresses = (addresses: string[], ttl: number = 60_000): void => {
    const current = new Set(get(recentlyAddedAddresses));
    addresses.forEach(a => current.add(a));
    set(recentlyAddedAddresses, current);

    const timer = setTimeout(() => {
      addedAddressTimers.delete(timer);
      const updated = new Set(get(recentlyAddedAddresses));
      addresses.forEach(a => updated.delete(a));
      set(recentlyAddedAddresses, updated);
    }, ttl);
    addedAddressTimers.add(timer);
  };

  // A timer left from the last session would expire addresses the next one added again
  onSessionCleared('recently-added-addresses', () => {
    addedAddressTimers.forEach(clearTimeout);
    addedAddressTimers.clear();
    set(recentlyAddedAddresses, new Set());
  });

  return {
    accounts,
    getAccountByAddress,
    getAccounts,
    hasFetchFailed,
    invalidateChain,
    isChainSettled,
    markFetchFailed,
    recentlyAddedAddresses,
    removeTag,
    renameTag,
    revisionOf,
    trackAddedAddresses,
    updateAccountData,
    updateAccounts,
  };
});

if (import.meta.hot)
  import.meta.hot.accept(acceptHMRUpdate(useBlockchainAccountsStore, import.meta.hot));
