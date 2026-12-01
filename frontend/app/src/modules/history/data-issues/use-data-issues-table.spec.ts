import type { ChangeSource } from '@/modules/core/table/use-change-intent';
import type { UrlState } from '@/modules/core/table/use-url-state-sync';
import type { Filters } from '@/modules/history/data-issues/data-issue-filter-keys';
import { get, set } from '@vueuse/shared';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { type ComputedRef, ref, type Ref } from 'vue';
import { DEFAULT_LIST_STATES, IssueState } from '@/modules/history/data-issues/constants';
import { isManualOnlyFilter } from '@/modules/history/data-issues/data-issues-panel-utils';
import { useDataIssuesTable } from '@/modules/history/data-issues/use-data-issues-table';

interface CapturedTableOptions {
  filters?: Ref<Filters>;
  params?: Array<{ values: ComputedRef<Record<string, unknown>> }>;
  urlState?: UrlState;
}

const captured: CapturedTableOptions = {};
const setFilterSpy = vi.fn<(next: Filters, source?: ChangeSource) => void>();

vi.mock('@/modules/core/table/use-server-table', () => ({
  useServerTable: (options: CapturedTableOptions): Record<string, unknown> => {
    captured.filters = options.filters;
    captured.params = options.params;
    captured.urlState = options.urlState;
    const filter = options.filters ?? ref<Filters>({});
    return {
      collection: ref({ data: [], found: 0, limit: 10, total: 0 }),
      error: ref(undefined),
      filter,
      isLoading: ref(false),
      pagination: ref({}),
      refetch: vi.fn(),
      setFilter: (next: Filters, source?: ChangeSource): void => {
        setFilterSpy(next, source);
        set(filter, next);
      },
    };
  },
}));

vi.mock('@/modules/history/data-issues/use-data-issues', () => ({
  useDataIssues: (): Record<string, unknown> => ({
    fetchData: vi.fn(),
    fetchIssue: vi.fn(),
  }),
}));

vi.mock('@/modules/history/data-issues/use-data-issue-fields', () => ({
  useDataIssueFields: (): unknown[] => [],
}));

describe('useDataIssuesTable', () => {
  beforeEach(() => {
    captured.filters = undefined;
    captured.params = undefined;
    captured.urlState = undefined;
    setFilterSpy.mockReset();
  });

  it('should treat boolean true and URL string "true" as confirmedActive and drop default open states', () => {
    const table = useDataIssuesTable(true);
    const defaultParam = captured.params?.[0]?.values;

    expect(get(table.confirmedActive)).toBe(false);
    expect(get(defaultParam)).toStrictEqual({ state: [...DEFAULT_LIST_STATES] });

    set(captured.filters!, { manualOnly: 'true' });
    expect(get(table.confirmedActive)).toBe(true);
    expect(get(defaultParam)).toStrictEqual({});

    set(captured.filters!, { manualOnly: true });
    expect(get(table.confirmedActive)).toBe(true);
    expect(get(defaultParam)).toStrictEqual({});
  });

  it('should treat string "false" and undefined as inactive and keep default open states', () => {
    const table = useDataIssuesTable(true);
    const defaultParam = captured.params?.[0]?.values;

    set(captured.filters!, { manualOnly: 'false' });
    expect(get(table.confirmedActive)).toBe(false);
    expect(get(defaultParam)).toStrictEqual({ state: [...DEFAULT_LIST_STATES] });

    expect(isManualOnlyFilter('false')).toBe(false);
    expect(isManualOnlyFilter(undefined)).toBe(false);
  });

  it('should preserve the issue query param when syncing table state to the route and disable URL sync off the main page', () => {
    useDataIssuesTable(true);
    expect(captured.urlState).toStrictEqual({ keep: ['issue'], mode: 'route' });

    useDataIssuesTable(() => false);
    expect(captured.urlState).toStrictEqual({ mode: 'none' });
  });

  it('should mark selectState, selectConfirmed, and clearFilters updates as user intent so the URL stays in sync', () => {
    const table = useDataIssuesTable(true);
    set(captured.filters!, { manualOnly: 'true' });

    table.selectState(IssueState.OPEN);
    expect(setFilterSpy).toHaveBeenLastCalledWith({ state: [IssueState.OPEN] }, 'user');

    table.selectConfirmed();
    expect(setFilterSpy).toHaveBeenLastCalledWith({ manualOnly: true }, 'user');

    table.clearFilters();
    expect(setFilterSpy).toHaveBeenLastCalledWith({}, 'user');
  });
});
