import type { Snapshot } from '@/modules/dashboard/snapshots';
import { applySetTotal, approxEqualUsd, cloneSnapshot } from '@/modules/dashboard/snapshots/utils/snapshot-math';
import { assetsTotal, getTotalValue, locationsTotal } from '@/modules/dashboard/snapshots/utils/snapshot-totals';

/**
 * The draft a loaded snapshot opens as.
 *
 * @remarks
 * Net worth always tracks the balances, so a stale stored total is corrected here and shows as an
 * unsaved change against the untouched original, which is what lets the user save it. Drift
 * within the reconciliation epsilon is kept as stored, so rounding noise never reads as a change.
 *
 * A total is only stale when the locations agree with the balances. When they do not, the total
 * is one side of a mismatch the banner resolves, and correcting it on load would make an
 * untouched snapshot read as edited and let a plain save write the unresolved balances sum.
 */
export function seedDraft(snapshot: Snapshot): Snapshot {
  const copy = cloneSnapshot(snapshot);
  const tracked = assetsTotal(copy.balancesSnapshot);
  if (approxEqualUsd(getTotalValue(copy.locationDataSnapshot), tracked))
    return copy;
  if (!approxEqualUsd(locationsTotal(copy.locationDataSnapshot), tracked))
    return copy;
  return applySetTotal(copy, tracked);
}
