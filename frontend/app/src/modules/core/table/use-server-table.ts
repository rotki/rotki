import type { DataTableSortData, TablePaginationData } from '@rotki/ui-library';
import type { Collection } from '@/modules/core/common/collection';
import type { PaginationRequestPayload } from '@/modules/core/common/common-types';
import type { MatchedKeywordWithBehaviour } from '@/modules/core/table/filtering';
import type { FieldDef } from '@/modules/core/table/pill/core/types';
import { get, set } from '@vueuse/shared';
import { isEqual } from 'es-toolkit';
import { computed, type ComputedRef, type MaybeRefOrGetter, type Ref, ref, watch, type WritableComputedRef } from 'vue';
import { collectSources, type ParamSource } from '@/modules/core/table/param-sources';
import { type ChangeSource, useChangeIntent } from '@/modules/core/table/use-change-intent';
import { type TableFetch, useTableData, type UseTableDataReturn } from '@/modules/core/table/use-table-data';
import { provideTableFetchError, useTableEmptyState } from '@/modules/core/table/use-table-empty-state';
import { useTablePagination } from '@/modules/core/table/use-table-pagination';
import { type PersistFilterSetting, useTablePersistence } from '@/modules/core/table/use-table-persistence';
import { reduce, type TableEvent, type TableState } from '@/modules/core/table/use-table-reducer';
import { useTableRequestPayload } from '@/modules/core/table/use-table-request-payload';
import { useTableSorting } from '@/modules/core/table/use-table-sorting';
import { routeWhen, type UrlState, useUrlStateSync } from '@/modules/core/table/use-url-state-sync';
import { useItemsPerPage } from '@/modules/session/use-items-per-page';

export { routeWhen, useTableEmptyState };

/** What a table sorts by: a grouped row sorts by the fields of the entries it groups. */
type SortEntry<TItem> = TItem extends Array<infer U extends NonNullable<unknown>> ? U : TItem;

interface TableSortOptions<TItem extends NonNullable<unknown>> {
  /** The sorting a table starts at, and returns to when the URL carries none. */
  default?: DataTableSortData<TItem>;
  /**
   * Column used when neither the state nor `default` names one.
   *
   * @defaultValue `timestamp`
   */
  fallbackColumn?: string;
}

interface TableRequestOptions {
  /** Milliseconds to coalesce rapid payload changes into one fetch. `0` fetches on every change. */
  debounce?: number;
  /** Cancels in-flight requests carrying this tag before each fetch. */
  cancelTag?: string;
}

interface UseServerTableOptions<
  TItem extends NonNullable<unknown>,
  TPayload extends PaginationRequestPayload<TItem extends Array<infer U> ? U : TItem>,
  TFilter extends MatchedKeywordWithBehaviour<string> | void = undefined,
> {
  /** The request function. `TPayload` is inferred from its parameter. */
  fetch: TableFetch<TItem, TPayload>;
  /** URL query sync mode; defaults to `{ mode: 'none' }` (no URL binding). */
  urlState?: UrlState;
  /**
   * The filter bag. Owned here unless the caller passes one, which it needs to do only when
   * something has to read the bag before the table exists: the pill-bar fields of a table whose
   * option lists narrow by what is already picked. Everything else reads the returned `filter`.
   */
  filters?: Ref<TFilter>;
  /**
   * The pill-bar fields this table filters on, the same list the bar is given. The url shape of the
   * filter bag and the keys the request wraps as `{ behaviour, values }` are read off them, rather
   * than restated per table beside a field list that already says both.
   */
  fields?: MaybeRefOrGetter<FieldDef[]>;
  /** External parameter sources merged into the request payload and/or URL. */
  params?: ParamSource[];
  /** Default sort column and fallback column applied when none is persisted. */
  sort?: TableSortOptions<SortEntry<TItem>>;
  /** Absent means no persistence at all. */
  persist?: PersistFilterSetting;
  /** Request-level behaviour: cancellation tag and fetch debounce. */
  request?: TableRequestOptions;
}

interface UseServerTableReturn<
  TItem extends NonNullable<unknown>,
  TPayload extends PaginationRequestPayload<TItem extends Array<infer U> ? U : TItem> = PaginationRequestPayload<TItem extends Array<infer U> ? U : TItem>,
  TFilter extends MatchedKeywordWithBehaviour<string> | void = undefined,
> {
  /** The assembled request payload. Forwarded by tables that lazily load sub-rows. */
  requestPayload: ComputedRef<TPayload>;
  isLoading: Ref<boolean>;
  /** The last fetch failure, so a table can render inline instead of only toasting. */
  error: UseTableDataReturn<TItem>['error'];
  collection: Ref<Collection<TItem>>;
  filter: WritableComputedRef<TFilter>;
  sort: WritableComputedRef<DataTableSortData<SortEntry<TItem>>>;
  pagination: WritableComputedRef<TablePaginationData>;
  setPage: (page: number, source?: ChangeSource) => void;
  setFilter: (newFilter: TFilter, source?: ChangeSource) => void;
  refetch: () => Promise<void>;
  markUserIntent: () => void;
}

/**
 * Binds a filter schema to a server-paginated table: filter/sort/pagination state,
 * request payload assembly, fetching, and optional URL sync + persistence.
 */
export function useServerTable<
  TItem extends NonNullable<unknown>,
  TPayload extends PaginationRequestPayload<TItem extends Array<infer U> ? U : TItem> = PaginationRequestPayload<TItem extends Array<infer U> ? U : TItem>,
  TFilter extends MatchedKeywordWithBehaviour<string> | void = undefined,
>(
  options: UseServerTableOptions<TItem, TPayload, TFilter>,
): UseServerTableReturn<TItem, TPayload, TFilter> {
  const itemsPerPage = useItemsPerPage();

  const {
    fetch: requestData,
    fields,
    // eslint-disable-next-line @typescript-eslint/consistent-type-assertions -- an empty bag starts every table, and is not provably the caller's TFilter
    filters = ref({}) as Ref<TFilter>,
    params = [],
    persist,
    request: { cancelTag, debounce: fetchDebounce = 0 } = {},
    sort: { default: defaultSortBy, fallbackColumn } = {},
    urlState = { mode: 'none' },
  } = options;

  const { markUserIntent, pendingIntent, pendingUrlSource } = useChangeIntent();

  const commitSort = (sorting: DataTableSortData<SortEntry<TItem>>): void => dispatch({ sorting, type: 'sort-set' });
  const commitPage = (page: number, source: ChangeSource = 'user'): void => dispatch({ page, source, type: 'page-set' });
  const commitLimit = (limit: number): void => dispatch({ limit, type: 'limit-set' });

  const { defaultSorting, internalSorting, sort } = useTableSorting<SortEntry<TItem>>(
    defaultSortBy,
    commitSort,
    fallbackColumn,
  );

  const {
    captureTransientValues,
    filterPersistedQuery,
    resetTransientValues,
    restorePersistedFilter,
    savePersistedFilter,
  } = useTablePersistence(urlState, persist);

  const { collection, error, isLoading, refetch } = useTableData<TItem, TPayload>(
    requestData,
    // eslint-disable-next-line @typescript-eslint/no-use-before-define -- lazy thunk, invoked only after requestPayload is defined below; the return type is annotated to break the data/pagination/requestPayload cycle, which otherwise infers `any`
    (): ComputedRef<TPayload> => requestPayload,
    cancelTag,
  );

  provideTableFetchError(error);

  const { internalPagination, pagination, setPage } = useTablePagination<TItem>(
    itemsPerPage,
    collection,
    commitPage,
    commitLimit,
  );

  const { requestPayload, routeFilterSchema, watchRequestPayload } = useTableRequestPayload<SortEntry<TItem>, TPayload, TFilter>({
    debounce: fetchDebounce,
    defaultSorting,
    fields,
    filters,
    internalPagination,
    internalSorting,
    params,
  });

  const filter = computed<TFilter>({
    get() {
      return get(filters);
    },
    set(value: TFilter) {
      dispatch({ filter: value, source: 'user', type: 'filter-set' });
    },
  });

  const { getQuery, routeRevision, writeUrlState } = useUrlStateSync<SortEntry<TItem>, TFilter>({
    captureTransientValues,
    defaultSorting,
    fallbackColumn,
    filters,
    internalPagination,
    internalSorting,
    itemsPerPage,
    pendingIntent,
    pendingUrlSource,
    resetTransientValues,
    restorePersistedFilter,
    params,
    routeFilterSchema,
    urlState,
  });

  /**
   * Updates the filter. Defaults to `programmatic`, which does not write back to
   * the URL: the old `updateFilter` in all but name.
   */
  const setFilter = (newFilter: TFilter, source: ChangeSource = 'programmatic'): void => {
    dispatch({ filter: newFilter, source, type: 'filter-set' });
  };

  /**
   * Applies a table event through the pure reducer and writes the changed state slices
   * back to their refs. The reducer's `effects` (fetch/persist/push-url) are not consumed
   * here yet; those stay driven by the `requestPayload` and url-only watchers below.
   * Wiring the effect side is the follow-up that turns persistence and URL sync into
   * channels (Stage 5). The reducer already owns the transitions, which is what fixes the
   * request-param page reset (8b) and collapses a filter change plus its page reset into
   * one atomic state update (one fetch, no cascade).
   */
  function dispatch(event: TableEvent<TFilter, SortEntry<TItem>>): void {
    const before: TableState<TFilter, SortEntry<TItem>> = {
      filter: get(filters),
      limit: get(internalPagination).limit,
      page: get(internalPagination).page,
      pendingIntent: get(pendingIntent),
      sorting: get(internalSorting),
    };
    const { state } = reduce(before, event);

    if (!isEqual(before.filter, state.filter))
      set(filters, state.filter);
    if (!isEqual(before.sorting, state.sorting))
      set(internalSorting, state.sorting);
    if (before.page !== state.page || before.limit !== state.limit)
      set(internalPagination, { ...get(internalPagination), limit: state.limit, page: state.page });
    if (before.pendingIntent !== state.pendingIntent)
      set(pendingIntent, state.pendingIntent);
  }

  /** Sources that reach both the request and the URL. Changing one resets to page 1. */
  const sharedSourceValues = computed<Record<string, unknown>>(
    () => collectSources(params, 'url', source => source.to === 'both'),
  );

  /**
   * Request-only sources reach the payload but not the URL. Changing one resets to page 1
   * (8b parity) without attributing user intent, so no URL write is earned and route
   * filter state is never clobbered.
   */
  const requestSourceValues = computed<Record<string, unknown>>(
    () => collectSources(params, 'request', source => source.to === 'request'),
  );

  /**
   * URL-only sources never reach `requestPayload`, so no fetch fires for them and the
   * URL would go stale. They get their own write.
   */
  const urlOnlySourceValues = computed<Record<string, unknown>>(
    () => collectSources(params, 'url', source => source.to === 'url'),
  );

  /**
   * Restoring a route can change both a source and its derived request defaults.
   * The route already supplied the page, and pushing it again would discard Forward history.
   */
  watch(
    [routeRevision, sharedSourceValues, requestSourceValues, urlOnlySourceValues],
    async ([revision, shared, request, url], [previousRevision, oldShared, oldRequest, oldUrl]) => {
      if (revision !== previousRevision)
        return;

      if (!isEqual(shared, oldShared))
        dispatch({ to: 'both', type: 'param-changed' });
      else if (!isEqual(request, oldRequest))
        dispatch({ to: 'request', type: 'param-changed' });

      if (!isEqual(url, oldUrl)) {
        markUserIntent();
        await writeUrlState();
      }
    },
  );

  const fetchHandler = async (params: TPayload, op: TPayload): Promise<void> => {
    if (isEqual(params, op))
      return;

    savePersistedFilter(filterPersistedQuery(getQuery()));

    await writeUrlState();
    await refetch();
  };

  watchRequestPayload(fetchHandler);

  return {
    collection,
    error,
    filter,
    isLoading,
    markUserIntent,
    pagination,
    refetch,
    requestPayload,
    setFilter,
    setPage,
    sort,
  };
}
