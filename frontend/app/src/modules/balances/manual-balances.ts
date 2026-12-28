import type {
  ManualBalance,
  ManualBalanceRequestPayload,
  ManualBalanceWithPrice,
  ManualBalanceWithValue,
} from '@/modules/balances/types/manual-balances';
import type { Collection } from '@/modules/core/common/collection';
import { type BigNumber, Zero } from '@rotki/common';
import { compareByAttributes, includes } from '@/modules/accounts/account-common';

interface Filters {
  readonly tags?: string[];
  readonly label?: string;
  readonly asset?: string;
  readonly location?: string;
}

function filterBalance(balance: ManualBalance, filters: Filters): boolean {
  const { asset: assetFilter, label: labelFilter, location: locationFilter, tags: tagFilter } = filters;

  const matches: { name: keyof typeof filters; matches: boolean }[] = [];

  if (tagFilter && tagFilter.length > 0)
    matches.push({ matches: balance.tags?.some(tag => tagFilter.includes(tag)) ?? false, name: 'tags' });

  if (labelFilter)
    matches.push({ matches: includes(balance.label, labelFilter), name: 'label' });

  if (locationFilter)
    matches.push({ matches: includes(balance.location, locationFilter), name: 'location' });

  if (assetFilter)
    matches.push({ matches: balance.asset.trim() === assetFilter.trim(), name: 'asset' });

  return matches.length > 0 && matches.every(match => match.matches);
}

/**
 * Filters, sorts and pages manual balances in memory, standing in for the server-side query the
 * other tables issue.
 *
 * @remarks
 * `balances` is never reordered. With no filter active the working set *is* the array passed in,
 * and callers take that straight from the store, so sorting in place would reorder the store for
 * every other consumer.
 *
 * @returns a collection whose `limit` is always -1, since the paging has already happened here and
 * there is no server page size to report
 */
export function sortAndFilterManualBalance(
  balances: ManualBalanceWithValue[],
  params: ManualBalanceRequestPayload,
  resolvers: {
    isPricePending: (asset: string) => boolean;
    resolveAssetPrice: (asset: string) => BigNumber | undefined;
  },
): Collection<ManualBalanceWithPrice> {
  const { ascending = [], asset, label, limit, location, offset, orderByAttributes = [], tags } = params;

  const hasFilter = !!label || !!asset || !!location || (!!tags && tags.length > 0);

  const filtered = !hasFilter
    ? balances
    : balances.filter(balance =>
        filterBalance(balance, {
          asset,
          label,
          location,
          tags,
        }),
      );

  let total: BigNumber | undefined = Zero;
  const rows = filtered.map((balance) => {
    const price = balance.assetIsMissing ? undefined : resolvers.resolveAssetPrice(balance.asset);
    if (price?.gt(0))
      total = total?.plus(price.times(balance.amount));
    else if (!balance.assetIsMissing && resolvers.isPricePending(balance.asset))
      total = undefined;

    return { ...balance, price };
  });

  if (orderByAttributes.length > 0)
    rows.sort((a, b) => compareByAttributes(a, b, orderByAttributes, ascending));

  return {
    data: rows.slice(offset, offset + limit),
    found: rows.length,
    limit: -1,
    total: balances.length,
    totalValue: total,
  };
}
