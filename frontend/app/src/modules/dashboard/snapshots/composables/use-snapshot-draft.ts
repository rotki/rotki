import type { ComputedRef, MaybeRefOrGetter, Ref } from 'vue';
import type { LocationDataSnapshot, Snapshot } from '@/modules/dashboard/snapshots';
import {
  applyBalanceAdd,
  applyBalanceDelete,
  applyBalanceEdit,
  applyLocationAdd,
  applyLocationDelete,
  applyLocationEdit,
  applySetTotal,
  approxEqualUsd,
  type BalanceMutation,
  buildSnapshotChanges,
  cloneSnapshot,
  countSnapshotChanges,
  distributeToLocations,
  findSumMismatch,
  type LocationAttribution,
  type LocationSplit,
  type SnapshotChange,
  snapshotsEqual,
  type SnapshotSumMismatch,
} from '@/modules/dashboard/snapshots/utils/snapshot-math';
import { applyBalanceBulkDelete, applyReconcileLocations } from '@/modules/dashboard/snapshots/utils/snapshot-mutations';
import { assetsTotal, getTotalValue, locationsTotal } from '@/modules/dashboard/snapshots/utils/snapshot-totals';

/** Maximum depth of the undo history (full draft states). */
const UNDO_LIMIT = 50;

interface UseSnapshotDraftReturn {
  draft: Readonly<Ref<Snapshot | undefined>>;
  original: Readonly<Ref<Snapshot | undefined>>;
  isDirty: ComputedRef<boolean>;
  dirtyCount: ComputedRef<number>;
  changes: ComputedRef<SnapshotChange[]>;
  mismatch: ComputedRef<SnapshotSumMismatch | null>;
  canUndo: ComputedRef<boolean>;
  addBalance: (mutation: BalanceMutation) => void;
  editBalance: (index: number, mutation: BalanceMutation) => void;
  deleteBalance: (index: number, location: LocationAttribution) => void;
  /** Removes several balance rows in one undo step (used for the zero-value sweep). */
  deleteBalances: (indices: number[]) => void;
  addLocation: (location: LocationDataSnapshot) => void;
  editLocation: (index: number, location: LocationDataSnapshot) => void;
  deleteLocation: (index: number) => void;
  distributeLocations: (splits: LocationSplit[]) => void;
  /** One-click fix for off location subtotals: absorb the difference into `location` so they sum to the net worth. */
  reconcileLocations: (location: string) => void;
  undo: () => void;
  discard: () => void;
  commit: (saveFn: (snapshot: Snapshot) => Promise<boolean>) => Promise<boolean>;
}

/**
 * Manages the snapshot draft, saved baseline and undo history. Stored totals
 * include all balances. The list and summary apply NFT and ignored asset
 * exclusions at display time so changing a setting never edits a snapshot.
 *
 * @param initial the loaded snapshot (value, ref or getter); re-seeds the draft
 *   whenever it changes (e.g. navigating to a different snapshot).
 */
export function useSnapshotDraft(initial: MaybeRefOrGetter<Snapshot | undefined>): UseSnapshotDraftReturn {
  const original = ref<Snapshot>();
  const draft = ref<Snapshot>();
  const undoStack = ref<Snapshot[]>([]);

  function reset(snapshot: Snapshot | undefined): void {
    set(original, snapshot ? cloneSnapshot(snapshot) : undefined);
    set(draft, snapshot ? seedDraft(snapshot) : undefined);
    set(undoStack, []);
  }

  /**
   * The draft a loaded snapshot opens as. Net worth always tracks the balances,
   * so a stale stored total is corrected here and shows as an unsaved change
   * against the untouched `original`, which is what lets the user save it.
   * Drift within the reconciliation epsilon is kept as stored, so rounding
   * noise never reads as a change.
   *
   * A total is only stale when the locations agree with the balances. When they
   * do not, the total is one side of a mismatch the banner resolves, and
   * correcting it on load would make an untouched snapshot read as edited and
   * let a plain save write the unresolved balances sum.
   */
  function seedDraft(snapshot: Snapshot): Snapshot {
    const copy = cloneSnapshot(snapshot);
    const tracked = assetsTotal(copy.balancesSnapshot);
    if (approxEqualUsd(getTotalValue(copy.locationDataSnapshot), tracked))
      return copy;
    if (!approxEqualUsd(locationsTotal(copy.locationDataSnapshot), tracked))
      return copy;
    return applySetTotal(copy, tracked);
  }

  watch(() => toValue(initial), reset, { immediate: true });

  function mutate(transform: (snapshot: Snapshot) => Snapshot): void {
    const current = get(draft);
    if (!current)
      return;
    // The balance rebuild helpers mutate location rows in place.
    set(undoStack, [...get(undoStack), cloneSnapshot(current)].slice(-UNDO_LIMIT));
    set(draft, transform(current));
  }

  const isDirty = computed<boolean>(() => {
    const a = get(original);
    const b = get(draft);
    if (!a || !b)
      return false;
    return !snapshotsEqual(a, b);
  });

  const dirtyCount = computed<number>(() => {
    const a = get(original);
    const b = get(draft);
    if (!a || !b)
      return 0;
    return countSnapshotChanges(a, b);
  });

  const changes = computed<SnapshotChange[]>(() => {
    const a = get(original);
    const b = get(draft);
    if (!a || !b)
      return [];
    return buildSnapshotChanges(a, b);
  });

  const mismatch = computed<SnapshotSumMismatch | null>(() => {
    const current = get(draft);
    return current ? findSumMismatch(current) : null;
  });

  const canUndo = computed<boolean>(() => get(undoStack).length > 0);

  function addBalance(mutation: BalanceMutation): void {
    mutate(snapshot => applyBalanceAdd(snapshot, mutation));
  }

  function editBalance(index: number, mutation: BalanceMutation): void {
    mutate(snapshot => applyBalanceEdit(snapshot, index, mutation));
  }

  function deleteBalance(index: number, location: LocationAttribution): void {
    mutate(snapshot => applyBalanceDelete(snapshot, index, location));
  }

  function deleteBalances(indices: number[]): void {
    if (indices.length === 0)
      return;
    mutate(snapshot => applyBalanceBulkDelete(snapshot, indices));
  }

  function addLocation(location: LocationDataSnapshot): void {
    mutate(snapshot => applyLocationAdd(snapshot, location));
  }

  function editLocation(index: number, location: LocationDataSnapshot): void {
    mutate(snapshot => applyLocationEdit(snapshot, index, location));
  }

  function deleteLocation(index: number): void {
    mutate(snapshot => applyLocationDelete(snapshot, index));
  }

  /**
   * Reconcile the allocation by writing each split's USD value onto its location
   * row (creating missing rows). Locations are an independent allocation view, so
   * this never touches the auto-tracked total — it only realigns the venue split.
   */
  function distributeLocations(splits: LocationSplit[]): void {
    mutate(snapshot => distributeToLocations(snapshot, splits));
  }

  /**
   * Reconcile off location subtotals in one step: absorb the discrepancy into
   * `location` so the locations sum to the tracked net worth (and snap the total
   * to it too). The total already auto-tracks the balances, so a later balance
   * edit keeps the snapshot reconciled.
   */
  function reconcileLocations(location: string): void {
    mutate(snapshot => applyReconcileLocations(snapshot, location, assetsTotal(snapshot.balancesSnapshot)));
  }

  function undo(): void {
    const stack = get(undoStack);
    const previous = stack.at(-1);
    if (!previous)
      return;
    set(undoStack, stack.slice(0, -1));
    set(draft, previous);
  }

  function discard(): void {
    const baseline = get(original);
    set(draft, baseline ? seedDraft(baseline) : undefined);
    set(undoStack, []);
  }

  async function commit(saveFn: (snapshot: Snapshot) => Promise<boolean>): Promise<boolean> {
    const current = get(draft);
    if (!current)
      return false;

    // On failure the draft and undo stack are preserved so the user keeps their
    // work and can retry.
    const success = await saveFn(current);
    if (success) {
      set(original, cloneSnapshot(current));
      set(undoStack, []);
    }
    return success;
  }

  return {
    addBalance,
    addLocation,
    canUndo,
    changes,
    commit,
    deleteBalance,
    deleteBalances,
    deleteLocation,
    discard,
    dirtyCount,
    distributeLocations,
    draft: shallowReadonly(draft),
    editBalance,
    editLocation,
    isDirty,
    mismatch,
    original: shallowReadonly(original),
    reconcileLocations,
    undo,
  };
}
