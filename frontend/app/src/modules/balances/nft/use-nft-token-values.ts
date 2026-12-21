import { Blockchain } from '@rotki/common';
import { get } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { computed, type ComputedRef } from 'vue';
import { isEvmNft } from '@/modules/assets/nft-utils';
import { usePriceRefresh } from '@/modules/assets/prices/use-price-refresh';
import { useBalanceHydration } from '@/modules/balances/use-balance-hydration';
import { useBalancesStore } from '@/modules/balances/use-balances-store';

interface UseNftTokenValuesReturn {
  /**
   * Which Ethereum NFTs each account holds and how many. It only changes when one of those does, so
   * watch it to reload what the backend filters by the held NFTs. A new price leaves it as it was.
   */
  heldNftsKey: ComputedRef<string>;
  /** Values the held Ethereum NFTs again, after something the NFT module prices them with changed. */
  refreshNftTokenValues: () => Promise<void>;
}

/**
 * Keeps the value of the NFTs in the balances in line with the prices of the NFT module.
 *
 * @remarks
 * The prices are fetched first, and then the balances are read from the user's database. A price
 * that is gone is answered with zero, which leaves the value of a balance as it was, so only that
 * read takes a removed price out of the net worth. It also brings the NFTs that the backend found
 * while refreshing the module, so it is done without any held NFT too.
 */
export function useNftTokenValues(): UseNftTokenValuesReturn {
  const { balances } = storeToRefs(useBalancesStore());
  const { refreshPrices } = usePriceRefresh();
  const { hydrate } = useBalanceHydration();

  const heldNftsKey = computed<string>(() => Object.entries(get(balances)[Blockchain.ETH] ?? {})
    .flatMap(([account, { assets }]) => Object.entries(assets ?? {})
      .filter(([identifier]) => isEvmNft(identifier))
      .flatMap(([identifier, protocols]) => Object.entries(protocols)
        .map(([protocol, { amount }]) => [account, identifier, protocol, amount.toFixed()].join('|'))))
    .sort()
    .join('\n'));

  const refreshNftTokenValues = async (): Promise<void> => {
    const held = Object.values(get(balances)[Blockchain.ETH] ?? {})
      .flatMap(({ assets }) => Object.keys(assets ?? {}))
      .filter(isEvmNft);
    if (held.length > 0)
      await refreshPrices(false, held);
    await hydrate({ blockchain: Blockchain.ETH });
  };

  return { heldNftsKey, refreshNftTokenValues };
}
