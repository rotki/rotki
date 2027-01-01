import type { AssetPriceInfo } from '@/modules/assets/prices/price-types';
import { type AssetBalanceWithPriceAndChains, type BigNumber, Zero } from '@rotki/common';
import { get } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { computed, type ComputedRef } from 'vue';
import { isCollectible } from '@/modules/assets/nft-utils';
import { useAggregatedBalances } from '@/modules/balances/use-aggregated-balances';
import { useHistoricalSnapshotStore } from '@/modules/balances/use-historical-snapshot-store';
import { useIsHistoryView } from '@/modules/balances/view/balance-view';
import { type AssetComparison, compareAsset, compareByAsset, sumValues, withMissingAssets } from '@/modules/balances/view/history-comparison';
import { useHistoryBalances } from '@/modules/balances/view/use-history-balances';
import { useSetting } from '@/modules/settings/use-setting';
import { useStatisticsStore } from '@/modules/statistics/use-statistics-store';

interface UseBalanceViewDataReturn {
  readonly isHistory: ComputedRef<boolean>;
  /** History-derived balances exist, so comparisons mean something. */
  readonly comparable: ComputedRef<boolean>;
  /** Asset rows in the page's view. */
  readonly balances: ComputedRef<AssetBalanceWithPriceAndChains[]>;
  /** Liability rows in the page's view. */
  readonly liabilities: ComputedRef<AssetBalanceWithPriceAndChains[]>;
  /** Any liability is held, in either view, so a liabilities table stays put across a switch. */
  readonly liabilitiesHeld: ComputedRef<boolean>;
  /** Net worth in the page's view. */
  readonly netWorth: ComputedRef<BigNumber>;
  readonly queriedNetWorth: Readonly<ComputedRef<BigNumber>>;
  /** History net worth minus queried net worth. */
  readonly netWorthDifference: ComputedRef<BigNumber>;
  /** Manual balances minus manual liabilities: the part of the difference history cannot see. */
  readonly manualNetValue: ComputedRef<BigNumber>;
  /** Per-asset comparison for the dashboard assets table, with collections folded. */
  readonly comparisons: ComputedRef<Map<string, AssetComparison>>;
  /** Per-asset comparison for liabilities (e.g. debt tokens). */
  readonly liabilityComparisons: ComputedRef<Map<string, AssetComparison>>;
  readonly getAssetPriceInfo: (identifier: string, groupCollection?: boolean) => AssetPriceInfo;
  readonly getAssetComparison: (identifier: string, groupCollection?: boolean) => AssetComparison;
}

const NO_COMPARISON: AssetComparison = { delta: Zero, history: Zero, manual: Zero, queried: Zero, valueDelta: Zero };

function priceInfoOf(
  rows: readonly AssetBalanceWithPriceAndChains[],
  identifier: string,
  fallbackRows: readonly AssetBalanceWithPriceAndChains[] = [],
): AssetPriceInfo {
  const row = rows.find(item => item.asset === identifier)
    ?? fallbackRows.find(item => item.asset === identifier);
  return { amount: row?.amount ?? Zero, price: row?.price ?? Zero, value: row?.value ?? Zero };
}

/**
 * The balances, net worth and comparisons of the page's balance view.
 *
 * @remarks
 * Reads the view the enclosing page provided, so it is only ever history on a page that offers the
 * switch. NFTs count toward both net worths with their queried value when the setting includes them,
 * which keeps them out of the difference.
 *
 * @param isHistory - the view to read; a page that provides the view passes its own, since a
 * component cannot inject what it provides
 */
export function useBalanceViewData(isHistory: ComputedRef<boolean> = useIsHistoryView()): UseBalanceViewDataReturn {
  const { getAssetPriceInfo: getLiveAssetPriceInfo, getBalances, getLiabilities } = useAggregatedBalances();
  const history = useHistoryBalances();
  const { hasData } = storeToRefs(useHistoricalSnapshotStore());
  const { nftValue, totalNetWorth } = storeToRefs(useStatisticsStore());
  const nftsInNetValue = useSetting('nftsInNetValue');

  const liveBalances = computed<AssetBalanceWithPriceAndChains[]>(() => getBalances());
  const historyBalances = computed<AssetBalanceWithPriceAndChains[]>(() => history.getBalances());
  const liveLiabilities = computed<AssetBalanceWithPriceAndChains[]>(() => getLiabilities());
  const historyLiabilities = computed<AssetBalanceWithPriceAndChains[]>(() => history.getLiabilities());

  function viewRows(
    live: AssetBalanceWithPriceAndChains[],
    derived: ComputedRef<AssetBalanceWithPriceAndChains[]>,
  ): AssetBalanceWithPriceAndChains[] {
    if (!get(hasData))
      return live;
    return get(isHistory) ? withMissingAssets(get(derived), live) : withMissingAssets(live, get(derived));
  }

  /** Live rows; once history has data, each view also lists at zero what only the other holds. */
  const balances = computed<AssetBalanceWithPriceAndChains[]>(() => viewRows(get(liveBalances), historyBalances));

  /** Live and history liabilities, keeping zero rows for liabilities held only in the other view. */
  const liabilities = computed<AssetBalanceWithPriceAndChains[]>(() => viewRows(get(liveLiabilities), historyLiabilities));

  const historyNetWorth = computed<BigNumber>(() => sumValues(get(historyBalances).filter(({ asset }) => !isCollectible(asset)))
    .plus(get(nftsInNetValue) ? get(nftValue) : Zero)
    .minus(sumValues(get(historyLiabilities))));

  const netWorth = computed<BigNumber>(() => (get(isHistory) ? get(historyNetWorth) : get(totalNetWorth)));
  const netWorthDifference = computed<BigNumber>(() => get(historyNetWorth).minus(get(totalNetWorth)));
  const manualNetValue = computed<BigNumber>(() => history.getManualNetValue());

  const comparisons = computed<Map<string, AssetComparison>>(() =>
    compareByAsset(get(historyBalances), get(liveBalances), history.getManualBalances()));

  const liabilityComparisons = computed<Map<string, AssetComparison>>(() =>
    compareByAsset(get(historyLiabilities), get(liveLiabilities), history.getManualLiabilities()));

  function getAssetPriceInfo(identifier: string, groupCollection = false): AssetPriceInfo {
    return get(isHistory)
      ? priceInfoOf(history.getBalances(groupCollection), identifier, get(historyLiabilities))
      : getLiveAssetPriceInfo(identifier, groupCollection);
  }

  function getAssetComparison(identifier: string, groupCollection = false): AssetComparison {
    const assetComparison = groupCollection
      ? get(comparisons).get(identifier)
      : compareAsset(
          identifier,
          history.getBalances(false),
          getBalances(true, false),
          history.getManualBalances(false),
        );
    if (assetComparison)
      return assetComparison;

    return get(liabilityComparisons).get(identifier) ?? NO_COMPARISON;
  }

  return {
    balances,
    comparable: hasData,
    comparisons,
    getAssetComparison,
    getAssetPriceInfo,
    isHistory,
    liabilities,
    liabilitiesHeld: computed<boolean>(() => get(liveLiabilities).length > 0 || (get(hasData) && get(historyLiabilities).length > 0)),
    liabilityComparisons,
    manualNetValue,
    netWorth,
    netWorthDifference,
    queriedNetWorth: totalNetWorth,
  };
}
