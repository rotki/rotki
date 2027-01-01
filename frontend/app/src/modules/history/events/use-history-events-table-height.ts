import { useElementSize } from '@vueuse/core';
import { get } from '@vueuse/shared';
import { type ComponentPublicInstance, computed, type ComputedRef, type ShallowRef } from 'vue';

/** Chrome that does not change height: page header, card padding, the table's own header row. */
const BASE_TABLE_HEIGHT_OFFSET = 252;

/**
 * Viewport offset for embedded tables and the loading and empty states.
 *
 * The regions passed in are the ones that change height while the page is open (action row, the
 * strip of context chips and overlay toggles). Their border boxes include the padding that takes
 * space above the table. The main page sizes its populated list with flex instead.
 *
 * The caller creates the refs, not this file: a ref created here would be invisible to the
 * template declaring it, and `vue/no-unused-refs` would report every one.
 */
export function useHistoryEventsTableHeight(
  ...regions: ShallowRef<ComponentPublicInstance | HTMLElement | null>[]
): ComputedRef<number> {
  const heights = regions.map(region => useElementSize(region, undefined, { box: 'border-box' }).height);

  return computed<number>(() =>
    heights.reduce((total, height) => total + get(height), BASE_TABLE_HEIGHT_OFFSET));
}
