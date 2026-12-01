import type { LocationQuery } from 'vue-router';
import type { DataIssue } from '@/modules/history/data-issues/schemas';
import { withSetup } from '@test/utils/with-setup';
import { flushPromises } from '@vue/test-utils';
import { get, set } from '@vueuse/shared';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { nextTick, ref } from 'vue';
import { IssueKind, IssueSeverity, IssueState } from '@/modules/history/data-issues/constants';
import { useDataIssuesDeepLink } from '@/modules/history/data-issues/use-data-issues-deep-link';

const { currentRoute, replace } = await vi.hoisted(async () => {
  const { ref: vueRef } = await import('vue');
  const route = vueRef<{ query: LocationQuery }>({ query: {} });
  const replaceFn = vi.fn<(location: { query: LocationQuery }) => Promise<void>>().mockImplementation(async ({ query }) => {
    route.value = { query };
  });
  return { currentRoute: route, replace: replaceFn };
});

vi.mock('vue-router', () => ({
  useRouter: (): { currentRoute: typeof currentRoute; replace: typeof replace } => ({
    currentRoute,
    replace,
  }),
}));

function createIssue(id: number): DataIssue {
  return {
    asset: 'ETH',
    autoRemediationAttempts: [],
    createdAt: 1710000100,
    eventIdentifier: 42,
    groupIdentifier: 'grp-1',
    id,
    kind: IssueKind.MISSING_PRICE,
    location: 'ethereum',
    locationLabel: null,
    payload: {},
    protocol: null,
    resolvedAt: null,
    severity: IssueSeverity.WARNING,
    state: IssueState.OPEN,
    suggestedActions: [],
    tsEnd: 1710000000000,
    tsStart: 1710000000000,
  };
}

function createDeferred<T>(): { promise: Promise<T>; resolve: (value: T) => void } {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

describe('useDataIssuesDeepLink', () => {
  beforeEach(() => {
    set(currentRoute, { query: {} });
    replace.mockClear();
  });

  it('should fetch and open the detail drawer for a valid ?issue= query param', async () => {
    const issue = createIssue(42);
    const fetchIssue = vi.fn<(id: number) => Promise<{ issue?: DataIssue; error?: string }>>().mockResolvedValue({ issue });
    const openDetail = vi.fn<(issue: DataIssue) => void>();
    const drawerOpen = ref<boolean>(false);

    set(currentRoute, { query: { issue: '42' } });
    const { result } = withSetup(() => useDataIssuesDeepLink({
      drawerOpen,
      enabled: true,
      fetchIssue,
      openDetail,
    }));
    await flushPromises();

    expect(fetchIssue).toHaveBeenCalledExactlyOnceWith(42);
    expect(openDetail).toHaveBeenCalledExactlyOnceWith(issue);
    expect(get(result.deepLinkError)).toBeUndefined();
  });

  it('should report a missing error when fetchIssue returns no issue', async () => {
    const fetchIssue = vi.fn<(id: number) => Promise<{ issue?: DataIssue; error?: string }>>()
      .mockResolvedValue({ error: 'Not found' });
    const openDetail = vi.fn<(issue: DataIssue) => void>();
    const drawerOpen = ref<boolean>(false);

    set(currentRoute, { query: { issue: '999' } });
    const { result } = withSetup(() => useDataIssuesDeepLink({
      drawerOpen,
      enabled: true,
      fetchIssue,
      openDetail,
    }));
    await flushPromises();

    expect(fetchIssue).toHaveBeenCalledExactlyOnceWith(999);
    expect(openDetail).not.toHaveBeenCalled();
    expect(get(result.deepLinkError)).toBe('data_issues.deep_link.missing::Not found, 999');
  });

  it('should report an invalid error without fetching when ?issue= is not a positive integer', async () => {
    const fetchIssue = vi.fn<(id: number) => Promise<{ issue?: DataIssue; error?: string }>>();
    const openDetail = vi.fn<(issue: DataIssue) => void>();
    const drawerOpen = ref<boolean>(false);

    set(currentRoute, { query: { issue: 'abc' } });
    const { result } = withSetup(() => useDataIssuesDeepLink({
      drawerOpen,
      enabled: true,
      fetchIssue,
      openDetail,
    }));
    await flushPromises();

    expect(fetchIssue).not.toHaveBeenCalled();
    expect(openDetail).not.toHaveBeenCalled();
    expect(get(result.deepLinkError)).toBe('data_issues.deep_link.invalid::abc');

    set(currentRoute, { query: { issue: '0' } });
    await flushPromises();
    expect(fetchIssue).not.toHaveBeenCalled();
    expect(get(result.deepLinkError)).toBe('data_issues.deep_link.invalid::0');

    set(currentRoute, { query: {} });
    await flushPromises();
    expect(get(result.deepLinkError)).toBeUndefined();
  });

  it('should strip ?issue= while preserving sibling query params when the drawer closes', async () => {
    const issue = createIssue(42);
    const fetchIssue = vi.fn<(id: number) => Promise<{ issue?: DataIssue; error?: string }>>().mockResolvedValue({ issue });
    const openDetail = vi.fn<(issue: DataIssue) => void>();
    const drawerOpen = ref<boolean>(true);

    set(currentRoute, { query: { issue: '42', manualOnly: 'true' } });
    withSetup(() => useDataIssuesDeepLink({
      drawerOpen,
      enabled: true,
      fetchIssue,
      openDetail,
    }));
    await flushPromises();

    set(drawerOpen, false);
    await flushPromises();

    expect(replace).toHaveBeenCalledExactlyOnceWith({ query: { manualOnly: 'true' } });
    expect(get(currentRoute).query).toStrictEqual({ manualOnly: 'true' });

    replace.mockClear();
    set(drawerOpen, true);
    await nextTick();
    set(drawerOpen, false);
    await flushPromises();
    expect(replace).not.toHaveBeenCalled();
  });

  it('should ignore an in-flight fetch when navigating to an invalid ?issue= before it resolves', async () => {
    const pending = createDeferred<{ issue?: DataIssue; error?: string }>();
    const fetchIssue = vi.fn<(id: number) => Promise<{ issue?: DataIssue; error?: string }>>()
      .mockReturnValueOnce(pending.promise);
    const openDetail = vi.fn<(issue: DataIssue) => void>();
    const drawerOpen = ref<boolean>(false);

    set(currentRoute, { query: { issue: '42' } });
    const { result } = withSetup(() => useDataIssuesDeepLink({
      drawerOpen,
      enabled: true,
      fetchIssue,
      openDetail,
    }));
    await nextTick();

    set(currentRoute, { query: { issue: 'abc' } });
    await nextTick();
    expect(get(result.deepLinkError)).toBe('data_issues.deep_link.invalid::abc');

    pending.resolve({ issue: createIssue(42) });
    await flushPromises();

    expect(openDetail).not.toHaveBeenCalled();
    expect(get(result.deepLinkError)).toBe('data_issues.deep_link.invalid::abc');
  });

  it('should ignore a stale in-flight fetch when navigating to another valid ?issue= id', async () => {
    const first = createDeferred<{ issue?: DataIssue; error?: string }>();
    const second = createDeferred<{ issue?: DataIssue; error?: string }>();
    const fetchIssue = vi.fn<(id: number) => Promise<{ issue?: DataIssue; error?: string }>>()
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise);
    const openDetail = vi.fn<(issue: DataIssue) => void>();
    const drawerOpen = ref<boolean>(false);

    set(currentRoute, { query: { issue: '42' } });
    withSetup(() => useDataIssuesDeepLink({
      drawerOpen,
      enabled: true,
      fetchIssue,
      openDetail,
    }));
    await nextTick();

    set(currentRoute, { query: { issue: '43' } });
    await nextTick();

    const issue43 = createIssue(43);
    second.resolve({ issue: issue43 });
    await flushPromises();

    first.resolve({ issue: createIssue(42) });
    await flushPromises();

    expect(openDetail).toHaveBeenCalledExactlyOnceWith(issue43);
  });

  it('should do nothing when deep-linking is disabled', async () => {
    const fetchIssue = vi.fn<(id: number) => Promise<{ issue?: DataIssue; error?: string }>>();
    const openDetail = vi.fn<(issue: DataIssue) => void>();
    const drawerOpen = ref<boolean>(false);

    set(currentRoute, { query: { issue: '42' } });
    const { result } = withSetup(() => useDataIssuesDeepLink({
      drawerOpen,
      enabled: false,
      fetchIssue,
      openDetail,
    }));
    await flushPromises();

    expect(fetchIssue).not.toHaveBeenCalled();
    expect(openDetail).not.toHaveBeenCalled();
    expect(get(result.deepLinkError)).toBeUndefined();
  });
});
