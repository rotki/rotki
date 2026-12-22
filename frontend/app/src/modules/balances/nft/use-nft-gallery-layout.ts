import type { GalleryNft } from '@/modules/assets/nfts';
import { type TablePaginationData, useBreakpoint } from '@rotki/ui-library';
import { watchImmediate } from '@vueuse/core';
import { get, set } from '@vueuse/shared';
import { computed, type ComputedRef, readonly, type Ref, shallowRef, type WritableComputedRef } from 'vue';

interface UseNftGalleryLayoutReturn {
  firstLimit: ComputedRef<number>;
  itemsPerPage: Readonly<Ref<number>>;
  limits: ComputedRef<number[]>;
  page: Readonly<Ref<number>>;
  paginationData: WritableComputedRef<TablePaginationData>;
  visibleNfts: ComputedRef<GalleryNft[]>;
}

export function useNftGalleryLayout(
  items: ComputedRef<GalleryNft[]>,
): UseNftGalleryLayoutReturn {
  const page = shallowRef<number>(1);
  const itemsPerPage = shallowRef<number>(8);

  const { is2xl, isLgAndDown } = useBreakpoint();

  /** Whole rows of the grid: 3 rows of 2 on a phone, 2 rows of 3, 4 or 5 above. */
  const firstLimit = computed<number>(() => {
    if (get(isLgAndDown))
      return 6;

    if (get(is2xl))
      return 10;

    return 8;
  });

  const limits = computed<number[]>(() => {
    const first = get(firstLimit);
    return [first, first * 2, first * 4];
  });

  const paginationData = computed<TablePaginationData>({
    get() {
      return {
        limit: get(itemsPerPage),
        limits: get(limits),
        page: get(page),
        total: get(items).length,
      };
    },
    set(value: TablePaginationData) {
      set(page, value.page);
      set(itemsPerPage, value.limit);
    },
  });

  const visibleNfts = computed<GalleryNft[]>(() => {
    const perPage = get(itemsPerPage);
    const start = (get(page) - 1) * perPage;
    return get(items).slice(start, start + perPage);
  });

  watchImmediate(firstLimit, () => {
    set(itemsPerPage, get(firstLimit));
  });

  return {
    firstLimit,
    itemsPerPage: readonly(itemsPerPage),
    limits,
    page: readonly(page),
    paginationData,
    visibleNfts,
  };
}
