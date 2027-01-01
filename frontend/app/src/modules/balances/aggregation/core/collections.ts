import type {
  AggregationContext,
  AssetBalanceEntries,
  ProtocolBalanceEntries,
} from '@/modules/balances/aggregation/core/aggregation-types';
import { type AssetBalanceWithPriceAndChains, Zero } from '@rotki/common';
import { addBalanceEntry } from '@/modules/balances/aggregation/core/balance-entry';
import {
  type AssetHolding,
  breakdownRows,
  emptyHolding,
  holdingRow,
  sortedProtocols,
  standaloneRow,
  toHolding,
} from '@/modules/balances/aggregation/core/rows';

function chainOf(identifier: string): string {
  return identifier.slice(0, Math.max(0, identifier.indexOf('/')));
}

/**
 * The only member holding a balance, when it sits on a different chain than the main asset.
 *
 * @remarks
 * Such a group shows that member under its own identifier, since heading it with the main asset
 * would name a chain the user holds nothing on.
 */
function soleHolderOnAnotherChain(mainAsset: string, holdings: readonly AssetHolding[]): AssetHolding | undefined {
  const holders = holdings.filter(holding => holding.amount.gt(0));
  if (holders.length !== 1 || chainOf(holders[0].asset) === chainOf(mainAsset))
    return undefined;

  return holders[0];
}

/** Folds a collection's members into one row headed by its main asset. */
function collapse(main: AssetHolding, holdings: readonly AssetHolding[]): AssetBalanceWithPriceAndChains {
  const soleHolder = soleHolderOnAnotherChain(main.asset, holdings);
  if (soleHolder)
    return holdingRow(soleHolder);

  let amount = Zero;
  let value = Zero;
  const perProtocol: ProtocolBalanceEntries = {};

  for (const holding of holdings) {
    amount = amount.plus(holding.amount);
    value = value.plus(holding.value);
    for (const [protocol, entry] of Object.entries(holding.perProtocol))
      addBalanceEntry(perProtocol, protocol, entry);
  }

  return {
    ...main,
    amount,
    breakdown: breakdownRows(holdings),
    perProtocol: sortedProtocols(perProtocol),
    value,
  };
}

/**
 * One row per asset, with the members of each collection folded into a single row.
 *
 * @remarks
 * A sibling can identify the main asset before its own mapping arrives. In that case the
 * collection must take the main holding out of the standalone rows to avoid a second header
 * with the same asset identifier.
 */
export function groupByCollection(
  merged: AssetBalanceEntries,
  context: Pick<AggregationContext, 'collectionOf' | 'mainAssetOf' | 'priceOf'>,
): AssetBalanceWithPriceAndChains[] {
  const standalone = new Map<string, AssetHolding>();
  const byCollection = new Map<string, AssetHolding[]>();
  for (const [asset, perProtocol] of Object.entries(merged)) {
    const holding = toHolding(asset, perProtocol, context);
    const collection = context.collectionOf(asset);
    if (!collection) {
      standalone.set(asset, holding);
      continue;
    }

    const members = byCollection.get(collection);
    if (members)
      members.push(holding);
    else
      byCollection.set(collection, [holding]);
  }

  const grouped: AssetBalanceWithPriceAndChains[] = [];
  for (const [collection, members] of byCollection) {
    const mainAsset = context.mainAssetOf(collection);
    if (mainAsset === undefined) {
      grouped.push(...members.map(standaloneRow));
      continue;
    }

    let main = members.find(holding => holding.asset === mainAsset);
    if (!main) {
      main = standalone.get(mainAsset) ?? emptyHolding(mainAsset, context);
      standalone.delete(mainAsset);
      members.push(main);
    }
    grouped.push(members.length === 1 ? standaloneRow(main) : collapse(main, members));
  }

  return Array.from(standalone.values(), standaloneRow).concat(grouped);
}
