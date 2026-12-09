import type { MaybeRef } from 'vue';
import type { AddressBookSimplePayload } from '@/modules/accounts/address-book/eth-names';
import { Blockchain } from '@rotki/common';
import { startPromise } from '@shared/utils';
import { get } from '@vueuse/shared';
import { ok } from 'plainfp/result';
import { allWithConcurrency, type ResultAsync } from 'plainfp/result-async';
import { useEnsOperations } from '@/modules/accounts/address-book/use-ens-operations';
import { useAccountFetching } from '@/modules/accounts/use-account-fetching';
import { useAccountLoadState } from '@/modules/accounts/use-account-load-state';
import { useAccountAddresses } from '@/modules/balances/blockchain/use-account-addresses';
import { RefreshMode } from '@/modules/balances/types/refresh-mode';
import { useBalanceHydration } from '@/modules/balances/use-balance-hydration';
import { useBlockchainBalances } from '@/modules/balances/use-blockchain-balances';
import { arrayify } from '@/modules/core/common/data/array';
import { logger } from '@/modules/core/common/logging/logging';
import { useSupportedChains } from '@/modules/core/common/use-supported-chains';

/** Chains read at a time during the account walk. */
const ACCOUNT_READ_CONCURRENCY = 2;

/** How long a walk that waits for balances waits for the eth2 validators, in milliseconds. */
const ETH2_BALANCE_WAIT = 10_000;

/** Resolves when `promise` settles or after `ms`, whichever comes first, and never rejects. */
async function settleWithin(promise: Promise<void>, ms: number): Promise<void> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  const timeout = new Promise<void>((resolve) => {
    timer = setTimeout(resolve, ms);
  });
  try {
    await Promise.race([promise.catch(() => {}), timeout]);
  }
  finally {
    clearTimeout(timer);
  }
}

/** Settles every promise in `pending`, including ones pushed while it waits. */
async function settleAll(pending: Promise<void>[] = []): Promise<void> {
  let batch = pending.splice(0);
  while (batch.length > 0) {
    await Promise.allSettled(batch);
    batch = pending.splice(0);
  }
}

export interface FetchAccountsParams {
  /** Omit for the full walk over every supported chain. */
  blockchain?: string | string[];
  /** Re-resolve ENS names for the chains that were read. */
  refreshEns?: boolean;
  /**
   * For the full walk: also wait for every chain's cached balances, eth2's included, instead of
   * returning once the accounts are read. The login load needs them all to judge the cached total.
   */
  awaitBalances?: boolean;
}

export interface RefreshAccountsParams {
  blockchain: MaybeRef<string>;
  addresses?: string[];
  isXpub?: boolean;
  periodic?: boolean;
}

interface UseAccountOperationsReturn {
  fetchAccounts: (params?: FetchAccountsParams) => Promise<void>;
  refreshAccounts: (params: RefreshAccountsParams) => Promise<void>;
}

export function useAccountOperations(): UseAccountOperationsReturn {
  const { fetch } = useAccountFetching();
  const { hydrate } = useBalanceHydration();
  const { refreshBlockchainBalances } = useBlockchainBalances();
  const { fetchEnsNames } = useEnsOperations();
  const { isEvm, supportedChains, supportsTransactions } = useSupportedChains();
  const { getAddresses } = useAccountAddresses();

  const { track } = useAccountLoadState();

  /**
   * Reads each chain's accounts, {@link ACCOUNT_READ_CONCURRENCY} at a time.
   *
   * @remarks
   * `onChainRead` fires as each chain lands, so a caller can act on one chain without waiting for
   * the rest. A targeted read omits it, being already scoped to what it changed.
   */
  const readChains = async (chains: string[], onChainRead?: (chain: string) => void): Promise<void> => {
    const factories = chains.map(chain => async (): ResultAsync<void, never> => {
      try {
        await fetch(chain);
        onChainRead?.(chain);
      }
      catch (error: unknown) {
        logger.error(error);
      }
      return ok(undefined);
    });

    await allWithConcurrency(factories, ACCOUNT_READ_CONCURRENCY);
  };

  /**
   * Reads the eth2 validators apart from the walk, which must not wait on them. With `pending`, eth2's
   * cached balances are read once they land, and the wait for both joins `pending`, capped at
   * {@link ETH2_BALANCE_WAIT}: a validator read that hangs must not hold the login.
   */
  const readValidators = (hydrateChain: (chain: string) => void, pending?: Promise<void>[]): void => {
    const validators = fetch(Blockchain.ETH2);
    if (!pending) {
      startPromise(validators);
      return;
    }
    pending.push(settleWithin(validators.then(() => hydrateChain(Blockchain.ETH2)), ETH2_BALANCE_WAIT));
  };

  /** Reads a chain's cached balances, into `pending` to be waited for, or in the background. */
  const hydratorFor = (pending?: Promise<void>[]) => (chain: string): void => {
    const hydration = hydrate({ blockchain: chain });
    if (pending)
      pending.push(hydration);
    else
      startPromise(hydration);
  };

  /** Starts resolving the ENS names of the evm accounts on `chains`. */
  const resolveNames = (chains: string[], refresh: boolean): void => {
    const namesPayload: AddressBookSimplePayload[] = chains
      .filter(chain => isEvm(chain))
      .flatMap(chain => getAddresses(chain).map(address => ({ address, blockchain: chain })));

    if (namesPayload.length > 0)
      startPromise(fetchEnsNames(namesPayload, refresh));
  };

  const fetchAccounts = async (params: FetchAccountsParams = {}): Promise<void> => {
    const { awaitBalances = false, blockchain, refreshEns = false } = params;
    const pending: Promise<void>[] | undefined = awaitBalances ? [] : undefined;
    const hydrateChain = hydratorFor(pending);

    let chains: string[] = blockchain ? arrayify(blockchain) : get(supportedChains).map(chain => chain.id);

    if (!blockchain && chains.includes(Blockchain.ETH2)) {
      chains = chains.filter(chain => chain !== Blockchain.ETH2);
      readValidators(hydrateChain, pending);
    }

    const read = readChains(chains, blockchain ? undefined : hydrateChain);
    await (blockchain ? read : track(read));

    resolveNames(chains, refreshEns);

    await settleAll(pending);
  };

  /**
   * Chains that support transactions are refreshed wholesale, so only the others narrow to the given
   * addresses.
   */
  const targetAddresses = (addresses: string[] | undefined, chain: string | undefined): string[] | undefined => {
    if (!addresses?.length || !chain || supportsTransactions(chain))
      return undefined;

    return [...new Set(addresses)];
  };

  /**
   * Read one chain's accounts, then bring its balances up to date. For the walk over every chain,
   * call {@link fetchAccounts} instead.
   */
  const refreshAccounts = async (params: RefreshAccountsParams): Promise<void> => {
    const { addresses, blockchain, isXpub = false, periodic = false } = params;
    const chain = get(blockchain);
    const uniqueAddresses = targetAddresses(addresses, chain);
    await fetchAccounts({ blockchain: chain, refreshEns: true });

    const isEth = chain === Blockchain.ETH;
    const isEth2 = chain === Blockchain.ETH2;

    const shouldRefresh = !!(isEth2 || uniqueAddresses);
    const pending: Promise<any>[] = [];
    if (shouldRefresh)
      pending.push(refreshBlockchainBalances({ addresses: uniqueAddresses, blockchain: chain, isXpub }, periodic ? RefreshMode.PERIODIC : RefreshMode.BACKGROUND));
    else if (chain !== undefined)
      pending.push(hydrate({ addresses: uniqueAddresses, blockchain: chain, isXpub }));

    if (isEth && getAddresses(Blockchain.ETH2).length > 0)
      startPromise(refreshAccounts({ blockchain: Blockchain.ETH2 }));

    await Promise.allSettled(pending);
  };

  return {
    fetchAccounts,
    refreshAccounts,
  };
}
