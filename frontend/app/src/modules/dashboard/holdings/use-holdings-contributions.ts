import type { BigNumber } from '@rotki/common';
import type { Balances } from '@/modules/accounts/blockchain-accounts';
import { get } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { computed, type ComputedRef } from 'vue';
import { isCollectible } from '@/modules/assets/nft-utils';
import { usePriceUtils } from '@/modules/assets/prices/use-price-utils';
import { useAssetsStore } from '@/modules/assets/use-assets-store';
import { blockchainValue } from '@/modules/balances/aggregation/core/location-totals';
import { useExchangeData } from '@/modules/balances/exchanges/use-exchange-data';
import { useAggregatedBalances } from '@/modules/balances/use-aggregated-balances';
import { useBalancesStore } from '@/modules/balances/use-balances-store';
import { useBankData } from '@/modules/banks/use-bank-data';
import { bigNumberSum } from '@/modules/core/common/data/calculation';
import { useLocations } from '@/modules/core/common/use-locations';
import { useSupportedChains } from '@/modules/core/common/use-supported-chains';
import { type SourceContribution, SourceKind } from '@/modules/dashboard/holdings/core/holdings-types';
import { useSetting } from '@/modules/settings/use-setting';
import { useStatisticsStore } from '@/modules/statistics/use-statistics-store';

export interface HoldingsInputs {
  readonly contributions: ComputedRef<SourceContribution[]>;
  /** NFT value in the main currency, or `undefined` when NFTs do not count toward net worth. */
  readonly nfts: ComputedRef<BigNumber | undefined>;
  readonly liabilities: ComputedRef<BigNumber>;
  /** Liabilities are held but left out of the balance view on show. */
  readonly liabilitiesExcluded?: ComputedRef<boolean>;
  /** A tile order shared across balance views, by place key; absent means order by value. */
  readonly placeRank?: ComputedRef<ReadonlyMap<string, BigNumber> | undefined>;
  readonly locationOfChain: (chain: string) => string | undefined;
}

/**
 * Reads every balance source the dashboard breaks net worth into.
 *
 * @remarks
 * Each value leaves ignored assets out, as net worth does, so the sources minus liabilities add up
 * to the headline. NFTs are a source of their own, so the chains and manual balances leave them out.
 */
export function useHoldingsContributions(): HoldingsInputs {
  const { manualBalances, visibleBalances: balances } = storeToRefs(useBalancesStore());
  const { nftValue } = storeToRefs(useStatisticsStore());
  const { isAssetHiddenFromBalances } = useAssetsStore();
  const { isPricePending } = usePriceUtils();
  const { useLiabilities } = useAggregatedBalances();
  const { exchanges } = useExchangeData();
  const { total: bankTotal } = useBankData();
  const { tradeLocations } = useLocations();
  const { matchChain } = useSupportedChains();
  const nftsInNetValue = useSetting('nftsInNetValue');
  const liabilityBalances = useLiabilities();

  const chainLocations = computed<Map<string, string>>(() => {
    const byChain = new Map<string, string>();
    for (const { identifier } of get(tradeLocations)) {
      const chain = matchChain(identifier);
      if (chain && !byChain.has(chain))
        byChain.set(chain, identifier);
    }
    return byChain;
  });

  function isChainPricePending(accounts: Balances[string]): boolean {
    return Object.values(accounts).some(({ assets }) => Object.keys(assets ?? {})
      .some(asset => !isAssetHiddenFromBalances(asset) && isPricePending(asset)));
  }

  function isLeftOut(asset: string): boolean {
    return isAssetHiddenFromBalances(asset) || isCollectible(asset);
  }

  function chainContribution(chain: string, accounts: Balances[string]): SourceContribution {
    return {
      chain,
      kind: SourceKind.BLOCKCHAIN,
      loading: isChainPricePending(accounts),
      value: blockchainValue({ [chain]: accounts }, isLeftOut),
    };
  }

  const contributions = computed<SourceContribution[]>(() => [
    ...Object.entries(get(balances)).map(([chain, accounts]) => chainContribution(chain, accounts)),
    ...get(exchanges).map(({ location, total }): SourceContribution => ({ kind: SourceKind.EXCHANGE, loading: false, location, value: total })),
    ...(get(bankTotal).isZero()
      ? []
      : [{ kind: SourceKind.BANK, loading: false, location: 'banks', value: get(bankTotal) } satisfies SourceContribution]),
    ...get(manualBalances)
      .filter(({ asset }) => !isLeftOut(asset))
      .map(({ location, value }): SourceContribution => ({ kind: SourceKind.MANUAL, loading: false, location, value })),
  ]);

  return {
    contributions,
    liabilities: computed<BigNumber>(() => bigNumberSum(get(liabilityBalances).map(({ value }) => value))),
    locationOfChain: chain => get(chainLocations).get(chain),
    nfts: computed<BigNumber | undefined>(() => (get(nftsInNetValue) ? get(nftValue) : undefined)),
  };
}
