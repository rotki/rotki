import { get, set } from '@vueuse/shared';
import { computed, type ComputedRef, type MaybeRefOrGetter, shallowRef, toValue, watch, type WatchSource } from 'vue';

interface UseHeldRowOrderOptions<T> {
  /** The rows in their live order, already filtered and sorted. */
  rows: MaybeRefOrGetter<T[]>;
  /** Rows sharing a key keep their relative live order within that position. */
  key: (row: T) => string;
  /** While true, rows keep the place they had; when it turns false, the live order takes over. */
  holding: MaybeRefOrGetter<boolean>;
  /** User actions that ask for a new order at once, such as a column sort or a search. */
  resortOn: WatchSource[];
}

/**
 * The rows in an order that stays put while their values are still loading.
 *
 * @remarks
 * A table sorted by value re-sorts every time a price or a balance lands, so during a load a row
 * can jump under the user's eyes or cursor several times. While `holding`, each row keeps the place
 * it had when the hold began; a row that arrives during the hold joins at the bottom, so it does
 * not push the others down. When the hold ends the rows take the live order in one move, at the
 * moment the loading indicator stops.
 *
 * A sort or search the user asks for is applied at once, and the hold restarts from that order.
 */
export function useHeldRowOrder<T>(options: UseHeldRowOrderOptions<T>): ComputedRef<T[]> {
  const { holding, key, resortOn, rows } = options;

  /** The held keys in display order, or undefined when the live order applies. */
  const held = shallowRef<string[]>();

  const capture = (): void => {
    set(held, toValue(rows).map(key));
  };

  watch(() => toValue(holding), (hold) => {
    if (hold)
      capture();
    else
      set(held, undefined);
  }, { immediate: true });

  watch(resortOn, () => {
    if (get(held))
      capture();
  }, { deep: true });

  /** Rows that arrive during the hold join at the bottom, in their live order, and stay there. */
  watch(() => toValue(rows), (current) => {
    const order = get(held);
    if (!order)
      return;

    const known = new Set(order);
    const added = current.map(key).filter(rowKey => !known.has(rowKey));
    if (added.length > 0)
      set(held, [...order, ...added]);
  });

  return computed<T[]>(() => {
    const current = toValue(rows);
    const order = get(held);
    if (!order)
      return current;

    const remaining = new Map(current.map(row => [key(row), row]));
    if (remaining.size !== current.length) {
      const rank = new Map(order.map((rowKey, index) => [rowKey, index]));
      return [...current].sort((a, b) => (rank.get(key(a)) ?? order.length) - (rank.get(key(b)) ?? order.length));
    }

    const ordered: T[] = [];
    for (const rowKey of order) {
      const row = remaining.get(rowKey);
      if (row !== undefined) {
        ordered.push(row);
        remaining.delete(rowKey);
      }
    }
    return ordered.concat(Array.from(remaining.values()));
  });
}
