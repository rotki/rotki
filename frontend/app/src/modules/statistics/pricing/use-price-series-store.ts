import type { KnownPrice } from '@/modules/statistics/pricing/price-series';
import { get, set } from '@vueuse/shared';
import { acceptHMRUpdate, defineStore } from 'pinia';
import { shallowRef, watch } from 'vue';
import { SECONDS_PER_DAY } from '@/modules/core/common/constraints';
import { onSessionCleared } from '@/modules/core/session/session-lifecycle';
import { useSetting } from '@/modules/settings/use-setting';
import { dayStart } from '@/modules/statistics/pricing/backfill-plan';

type PricesByAsset = Readonly<Record<string, readonly KnownPrice[]>>;

/** Intraday position snapshots have a five-minute lifetime on the backend. */
const CURRENT_POSITION_TTL = 300;

/** Merges two time-ordered lists in one pass; on a shared time the added point wins. */
function merge(existing: readonly KnownPrice[], added: readonly KnownPrice[]): KnownPrice[] {
  const merged: KnownPrice[] = [];
  let left = 0;
  let right = 0;
  while (left < existing.length || right < added.length) {
    const fromExisting = existing[left];
    const fromAdded = added[right];
    if (!fromAdded || (fromExisting && fromExisting.time < fromAdded.time)) {
      merged.push(fromExisting);
      left += 1;
      continue;
    }
    if (fromExisting?.time === fromAdded.time)
      left += 1;
    merged.push(fromAdded);
    right += 1;
  }
  return merged;
}

/**
 * The historic prices in the main currency that the graphs have read from the backend cache or
 * fetched, per asset.
 *
 * @remarks
 * State only: `useUsdRates` reads the cache into it and `usePriceBackfill` adds what it fetches.
 * Each asset's list is kept in time order with positive prices only, which is what the resolver
 * expects. Prices are in the main currency, so the whole store is dropped when it changes.
 * `requested` remembers which asset and time pairs were already asked of the cache, so re-rendering
 * a chart does not ask again; nothing renders from it, so it is a plain set.
 */
export const usePriceSeriesStore = defineStore('statistics/price-series', () => {
  const prices = shallowRef<PricesByAsset>({});
  const requested = new Set<string>();

  // Only confirmed UTC-day valuations belong here. A zero is a valid value but never an FX rate.
  const dailyPrices = shallowRef<PricesByAsset>({});
  const dailyRevision = shallowRef<number>(0);
  const dailyRecheck = shallowRef<number>(0);
  const dailyRequested = new Map<number, Set<string>>();
  let partialDay: number | undefined;
  let expiresAt = 0;

  function addDailyPrices(asset: string, points: readonly KnownPrice[]): void {
    const added = points.filter(point => point.price.isFinite() && point.price.gte(0)).sort((a, b) => a.time - b.time);
    if (added.length === 0)
      return;
    const current = get(dailyPrices);
    set(dailyPrices, { ...current, [asset]: merge(current[asset] ?? [], added) });
  }

  function markDailyRequested(pairs: readonly string[][]): void {
    for (const [asset, time] of pairs) {
      const day = Number(time);
      const assets = dailyRequested.get(day) ?? new Set<string>();
      assets.add(asset);
      dailyRequested.set(day, assets);
    }
  }

  /**
   * A new underlying quote can replace a direct fallback as well as fill a gap. The backend
   * resolves those dependencies, so refresh the other holdings on the affected UTC days.
   */
  function addBackfilledDailyPrices(asset: string, points: readonly KnownPrice[]): void {
    if (points.length === 0)
      return;

    dropDaily(new Set(points.map(point => point.time)), asset);
    addDailyPrices(asset, points);
    set(dailyRecheck, get(dailyRecheck) + 1);
  }

  function isDailyRequested(asset: string, day: number): boolean {
    return dailyRequested.get(day)?.has(asset) ?? false;
  }

  function clearDaily(): void {
    set(dailyPrices, {});
    dailyRequested.clear();
  }

  function dropDaily(days: ReadonlySet<number>, exceptAsset?: string): void {
    for (const day of days)
      dailyRequested.delete(day);
    const first = Math.min(...days);
    const updated = { ...get(dailyPrices) };
    for (const [asset, points] of Object.entries(updated)) {
      if (asset === exceptAsset || (points.at(-1)?.time ?? -1) < first)
        continue;
      const kept = points.filter(point => !days.has(point.time));
      if (kept.length !== points.length)
        updated[asset] = kept;
    }
    set(dailyPrices, updated);
  }

  /** A changed quote can also price other assets through an underlying token or an FX conversion. */
  function invalidateDaily(timestamp: number): void {
    dropDaily(new Set([dayStart(timestamp)]));
    set(dailyRevision, get(dailyRevision) + 1);
  }

  /** Revalidate the last partial day even when the chart was closed when its prices expired. */
  function expirePartialDay(now: number): number {
    if (now >= expiresAt) {
      const today = dayStart(now);
      if (partialDay === today) {
        dropDaily(new Set([today]));
        set(dailyRecheck, get(dailyRecheck) + 1);
      }
      else if (partialDay !== undefined) {
        invalidateDaily(partialDay);
      }
      partialDay = today;
      expiresAt = Math.min(now + CURRENT_POSITION_TTL, partialDay + SECONDS_PER_DAY);
    }
    return expiresAt;
  }

  function addPrices(asset: string, points: readonly KnownPrice[]): void {
    const added = points.filter(point => point.price.isFinite() && point.price.gt(0)).sort((a, b) => a.time - b.time);
    if (added.length === 0)
      return;
    const current = get(prices);
    set(prices, { ...current, [asset]: merge(current[asset] ?? [], added) });
  }

  /**
   * Drops an asset's prices on the given UTC days, for a price that was deleted: the cache is read
   * again for them, and a price still cached comes back.
   */
  function removeDays(asset: string, days: ReadonlySet<number>): void {
    const current = get(prices);
    const existing = current[asset] ?? [];
    const kept = existing.filter(point => !days.has(dayStart(point.time)));
    if (kept.length !== existing.length)
      set(prices, { ...current, [asset]: kept });
  }

  function isRequested(key: string): boolean {
    return requested.has(key);
  }

  function markRequested(keys: readonly string[]): void {
    for (const key of keys)
      requested.add(key);
  }

  /** Lets a failed read be asked again. */
  function forgetRequested(keys: readonly string[]): void {
    for (const key of keys)
      requested.delete(key);
  }

  function reset(): void {
    set(prices, {});
    requested.clear();
    set(dailyRevision, get(dailyRevision) + 1);
    clearDaily();
  }

  watch(useSetting('currencySymbol'), reset);
  onSessionCleared('price-series', reset);

  return {
    addBackfilledDailyPrices,
    addDailyPrices,
    addPrices,
    clearDaily,
    dailyPrices,
    dailyRecheck,
    dailyRevision,
    expirePartialDay,
    invalidateDaily,
    isDailyRequested,
    markDailyRequested,
    forgetRequested,
    isRequested,
    markRequested,
    prices,
    removeDays,
  };
});

if (import.meta.hot)
  import.meta.hot.accept(acceptHMRUpdate(usePriceSeriesStore, import.meta.hot));
