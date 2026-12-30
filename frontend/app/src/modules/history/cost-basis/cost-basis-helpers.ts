import type { FormatOptions } from '@/modules/assets/amount-display/types';
import { type BigNumber, Zero } from '@rotki/common';
import { CostBasisDirection, type CostBasisEntry, type CostBasisReceive, type CostBasisSpend } from '@/modules/history/cost-basis/types';
import { CostBasisMethod } from '@/modules/settings/types/user-settings';

/** Fiat values in the cost basis overlay are shown to two decimal places without a `<` or `>` mark. */
export const COST_BASIS_FIAT_FORMAT: FormatOptions = {
  decimals: 2,
  noRoundingMark: true,
};

export const CostBasisSummaryKind = {
  ACQUISITION: 'acquisition',
  DEFERRED: 'deferred',
  DISPOSAL: 'disposal',
  TRANSFER: 'transfer',
} as const;

export type CostBasisSummaryKind = typeof CostBasisSummaryKind[keyof typeof CostBasisSummaryKind];

/** What an event's row shows: one figure and the basis behind it, both in the user's currency. */
export interface CostBasisSummary {
  kind: CostBasisSummaryKind;
  /** The cost of what was acquired, or the basis of what was disposed of or moved. */
  basis: BigNumber | null;
  /** The taxable gain or loss. Set for a priced disposal with proceeds. */
  pnl?: BigNumber;
  /** The gain or loss on lots held past the tax free period. Set only when it is not zero. */
  taxfreePnl?: BigNumber;
}

function isSpend(entry: CostBasisEntry): entry is CostBasisSpend {
  return entry.direction === CostBasisDirection.SPEND;
}

function isReceive(entry: CostBasisEntry): entry is CostBasisReceive {
  return entry.direction === CostBasisDirection.RECEIVE;
}

/** The receipt price excludes any loss carried from an earlier sale. */
export function acquisitionBasis(receive: CostBasisReceive, amount: BigNumber): BigNumber {
  return receive.basisPerUnit.multipliedBy(amount).plus(receive.superficialLoss ?? Zero);
}

export function isUnpricedPortfolioReceipt(entry: CostBasisReceive): boolean {
  return entry.method === CostBasisMethod.FRANCE && entry.basisSource === 'zero_cost';
}

/** A French exchange or transfer can move physical lots without allocating portfolio cost. */
export function isDeferredPortfolioTransfer(entry: CostBasisEntry): boolean {
  if (entry.method !== CostBasisMethod.FRANCE)
    return false;
  if (isReceive(entry))
    return entry.basisSource === 'transfer_in';
  return entry.grossProceeds === undefined && entry.basisRemoved !== null && entry.realizedPnl?.isZero() === true;
}

function summarizeDisposal(spend: CostBasisSpend): CostBasisSummary {
  const { basisRemoved: basis, proceeds, realizedPnl, taxfreePnl } = spend;
  if (proceeds === null || realizedPnl === null)
    return { basis, kind: CostBasisSummaryKind.DISPOSAL };
  return {
    basis,
    kind: CostBasisSummaryKind.DISPOSAL,
    pnl: realizedPnl,
    ...(taxfreePnl !== null && !taxfreePnl.isZero() ? { taxfreePnl } : {}),
  };
}

function summarizeReceipt(receive: CostBasisReceive, amount: BigNumber): CostBasisSummary {
  if (receive.portfolioCostAdded !== undefined)
    return { basis: receive.portfolioCostAdded, kind: CostBasisSummaryKind.ACQUISITION };
  if (isDeferredPortfolioTransfer(receive))
    return { basis: null, kind: CostBasisSummaryKind.DEFERRED };
  return {
    basis: isUnpricedPortfolioReceipt(receive) ? null : acquisitionBasis(receive, amount),
    kind: CostBasisSummaryKind.ACQUISITION,
  };
}

/**
 * Reduces the entries of an event to what its row shows.
 *
 * @remarks
 * An accompanying receipt identifies a transfer even when a sale at cost would also have
 * zero gain. A French withdrawal may also earn a reward that increases portfolio cost.
 *
 * @param entries - the cost basis entries of one event
 * @param amount - the amount of the event, which is what an acquisition's basis per unit is for
 * @returns undefined when the event has no entries
 */
export function summarizeCostBasis(entries: CostBasisEntry[], amount: BigNumber): CostBasisSummary | undefined {
  const spend = entries.find(isSpend);
  const receive = entries.find(isReceive);
  if (!spend)
    return receive ? summarizeReceipt(receive, amount) : undefined;
  if (isDeferredPortfolioTransfer(spend)) {
    if (receive?.portfolioCostAdded !== undefined)
      return summarizeReceipt(receive, amount);
    return { basis: null, kind: CostBasisSummaryKind.DEFERRED };
  }
  if (receive)
    return { basis: spend.basisRemoved, kind: CostBasisSummaryKind.TRANSFER };
  return summarizeDisposal(spend);
}

/**
 * Adds up the summaries of several events shown on one row, as the spends of a multi-asset swap.
 *
 * @remarks
 * The gain is only added up when every event has one: a total that leaves out an unpriced spend
 * would look complete while it is not.
 *
 * @param entries - the summaries of the events that have entries
 * @returns undefined when there are none
 */
export function mergeCostBasisSummaries(entries: CostBasisSummary[]): CostBasisSummary | undefined {
  if (entries.length <= 1)
    return entries[0];

  const summaries = entries.filter(summary => summary.kind !== CostBasisSummaryKind.DEFERRED);
  if (summaries.length === 0)
    return entries[0];

  const [first] = summaries;
  const pnls = summaries.map(({ pnl }) => pnl).filter(pnl => pnl !== undefined);
  const taxfreePnl = summaries.reduce((sum, summary) => summary.taxfreePnl ? sum.plus(summary.taxfreePnl) : sum, Zero);
  return {
    basis: summaries.reduce<BigNumber | null>((sum, { basis }) => sum && basis ? sum.plus(basis) : null, Zero),
    kind: summaries.every(summary => summary.kind === first.kind) ? first.kind : CostBasisSummaryKind.DISPOSAL,
    ...(pnls.length === summaries.length ? { pnl: pnls.reduce((sum, pnl) => sum.plus(pnl), Zero) } : {}),
    ...(taxfreePnl.isZero() ? {} : { taxfreePnl }),
  };
}
