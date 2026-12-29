import type { DataIssue } from '@/modules/history/data-issues/schemas';
import { flushPromises } from '@vue/test-utils';
import { get, set } from '@vueuse/shared';
import { createPinia, setActivePinia } from 'pinia';
import { err, ok } from 'plainfp/result';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { nextTick, ref } from 'vue';
import { RequestCancelledError } from '@/modules/core/api/request-queue/errors';
import { IssueKind, IssueSeverity, IssueState } from '@/modules/history/data-issues/constants';
import { useDataIssueSurfaceActions } from '@/modules/history/data-issues/use-data-issue-surface-actions';

const { spies } = vi.hoisted(() => ({
  spies: {
    dismiss: vi.fn(),
    getIssue: vi.fn(),
    ignoreActions: vi.fn(),
    ignoreAsset: vi.fn(),
    matchAssetMovements: vi.fn(),
    push: vi.fn(),
    reopen: vi.fn(),
    resolveManually: vi.fn(),
    retry: vi.fn(),
    unignoreAsset: vi.fn(),
  },
}));

vi.mock('@/modules/premium/use-feature-access', () => ({
  PremiumFeature: { ASSET_MOVEMENT_MATCHING: 'asset_movement_matching' },
  useFeatureAccess: (): { allowed: ReturnType<typeof ref<boolean>> } => ({ allowed: ref<boolean>(true) }),
}));

vi.mock('vue-router', () => ({
  useRouter: (): Record<string, unknown> => ({ push: spies.push }),
}));

vi.mock('@/modules/assets/use-ignored-asset-operations', () => ({
  useIgnoredAssetOperations: (): Record<string, unknown> => ({
    ignoreAsset: spies.ignoreAsset,
    unignoreAsset: spies.unignoreAsset,
  }),
}));

vi.mock('@/modules/history/api/use-history-ignoring-api', () => ({
  useHistoryIgnoringApi: (): Record<string, unknown> => ({
    ignoreActions: spies.ignoreActions,
  }),
}));

vi.mock('@/modules/history/api/events/use-asset-movement-matching-api', () => ({
  useAssetMovementMatchingApi: (): Record<string, unknown> => ({
    matchAssetMovements: spies.matchAssetMovements,
  }),
}));

vi.mock('@/modules/history/data-issues/api/use-data-issues-api', () => ({
  useDataIssuesApi: (): Record<string, unknown> => ({
    getIssue: spies.getIssue,
  }),
}));

vi.mock('@/modules/history/data-issues/use-data-issues', () => ({
  useDataIssues: (): Record<string, unknown> => ({
    dismiss: spies.dismiss,
    reopen: spies.reopen,
    resolveManually: spies.resolveManually,
    retry: spies.retry,
  }),
}));

function createIssue(overrides: Partial<DataIssue> = {}): DataIssue {
  return {
    asset: 'ETH',
    autoRemediationAttempts: [],
    createdAt: 1710000100,
    eventIdentifier: 42,
    groupIdentifier: 'grp-1',
    id: 10,
    kind: IssueKind.INCOMPLETE_SWAP,
    location: 'ethereum',
    locationLabel: null,
    payload: {
      eventIdentifier: 42,
      eventIdentifiers: [42],
      excludedAssets: ['DUST'],
      groupIdentifier: 'grp-1',
      missingOrExcludedReason: 'ignored_asset',
      presentLegs: [],
    },
    protocol: null,
    resolvedAt: null,
    severity: IssueSeverity.WARNING,
    state: IssueState.OPEN,
    tsEnd: 1710000000000,
    tsStart: 1710000000000,
    ...overrides,
  };
}

describe('useDataIssueSurfaceActions', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.clearAllMocks();
    spies.getIssue.mockReset();
  });

  it.each([true, false])('should retrace two hops using current issues (cached: %s)', async (cached) => {
    const original = createIssue();
    const first = createIssue({ id: 20 });
    const mismatch = createIssue({ id: 30 });
    const resolved = createIssue({ state: IssueState.RESOLVED });
    const issues = ref<DataIssue[]>(cached ? [original, first, mismatch] : []);
    const surface = useDataIssueSurfaceActions(vi.fn(), issues, vi.fn());
    spies.getIssue.mockImplementation(async id => ok(id === 20 ? first : mismatch));
    surface.openDetail(original);
    await surface.openRelatedIssue(20);
    await surface.openRelatedIssue(30);
    expect(get(surface.modelSelectedIssue)?.id).toBe(30);
    spies.getIssue.mockResolvedValueOnce(ok(first)).mockResolvedValueOnce(ok(resolved));
    await surface.returnToPreviousIssue();
    expect(get(surface.modelSelectedIssue)?.id).toBe(20);
    await surface.returnToPreviousIssue();
    expect(get(surface.modelSelectedIssue)).toEqual(resolved);
    expect(spies.getIssue).toHaveBeenCalledTimes(cached ? 2 : 4);
  });

  it('should return to the source of a table link using its latest server state', async () => {
    const surface = useDataIssueSurfaceActions(vi.fn(), [createIssue(), createIssue({ id: 20 })], vi.fn());
    await surface.openRelatedIssue(20, 10);
    expect(get(surface.previousIssueId)).toBe(10);
    const dismissed = createIssue({ state: IssueState.DISMISSED });
    spies.getIssue.mockResolvedValueOnce(ok(dismissed));
    await surface.returnToPreviousIssue();
    expect(spies.getIssue).toHaveBeenCalledWith(10);
    expect(get(surface.modelSelectedIssue)).toEqual(dismissed);
    expect(get(surface.previousIssueId)).toBeUndefined();
  });

  it.each(['close', 'select', 'back'] as const)('should discard a late lookup after %s', async (action) => {
    const surface = useDataIssueSurfaceActions(vi.fn(), [createIssue(), createIssue({ id: 15 })], vi.fn());
    surface.openDetail(createIssue());
    await surface.openRelatedIssue(15);
    spies.getIssue.mockResolvedValueOnce(ok(createIssue({ id: 20 })));
    spies.getIssue.mockResolvedValueOnce(ok(createIssue()));
    const pending = surface.openRelatedIssue(20);
    expect(get(surface.detailBusy)).toBe(true);
    const actions = {
      back: surface.returnToPreviousIssue,
      close: (): void => set(surface.modelDrawerOpen, false),
      select: (): void => surface.openDetail(createIssue({ id: 30 })),
    };
    await actions[action]();

    await pending;
    expect(get(surface.modelDrawerOpen)).toBe(action !== 'close');
    expect(get(surface.modelSelectedIssue)?.id).toBe(({ back: 10, close: 15, select: 30 })[action]);
    expect(get(surface.detailBusy)).toBe(false);
  });

  it('should ignore a stale failure without clearing a newer lookup’s busy state', async () => {
    const surface = useDataIssueSurfaceActions(vi.fn(), [], vi.fn());
    surface.openDetail(createIssue());
    let finish!: () => void;
    const pending = new Promise<void>((resolve) => {
      finish = resolve;
    });
    spies.getIssue.mockResolvedValueOnce(err({ cause: new Error('gone'), message: 'gone', type: 'not-found' }))
      .mockImplementationOnce(async () => {
        await pending;
        return ok(createIssue({ id: 30 }));
      });
    const stale = surface.openRelatedIssue(20);
    const latest = surface.openRelatedIssue(30);
    await stale;
    expect(get(surface.detailFailure)).toBeUndefined();
    expect(get(surface.detailBusy)).toBe(true);
    finish();
    await latest;
    expect(get(surface.modelSelectedIssue)?.id).toBe(30);
    expect(get(surface.detailBusy)).toBe(false);
  });

  it('should name the missing related issue and keep the current issue open', async () => {
    const surface = useDataIssueSurfaceActions(vi.fn(), [], vi.fn());
    surface.openDetail(createIssue());
    spies.getIssue.mockResolvedValueOnce(err({ cause: new Error('gone'), message: 'Issue removed', type: 'not-found' }));

    await surface.openRelatedIssue(42);

    expect(get(surface.detailFailure)).toMatchObject({
      failure: { message: 'Issue removed' },
      title: 'data_issues.detail.open_related_error::42',
    });
    expect(get(surface.modelDrawerOpen)).toBe(true);
    expect(get(surface.modelSelectedIssue)?.id).toBe(10);
    expect(get(surface.previousIssueId)).toBeUndefined();
  });

  it('should report deletion on Back and skip the missing ID on the next Back', async () => {
    const surface = useDataIssueSurfaceActions(vi.fn(), [createIssue(), createIssue({ id: 30 })], vi.fn());
    spies.getIssue.mockResolvedValueOnce(ok(createIssue({ id: 20 })))
      .mockResolvedValueOnce(err({ cause: new Error('gone'), message: 'gone', type: 'not-found' }))
      .mockResolvedValueOnce(ok(createIssue()));
    surface.openDetail(createIssue());
    await surface.openRelatedIssue(20);
    await surface.openRelatedIssue(30);
    await surface.returnToPreviousIssue();
    expect(get(surface.detailFailure)).toMatchObject({ failure: { message: 'gone' }, title: 'data_issues.detail.open_related_error::20' });
    expect(get(surface.modelSelectedIssue)?.id).toBe(30);
    await surface.returnToPreviousIssue();
    expect(get(surface.modelSelectedIssue)?.id).toBe(10);
  });

  it('should leave a newly opened issue alone when a previous confirmation finishes', async () => {
    const issue = createIssue({ kind: IssueKind.MISSING_COST_BASIS });
    const next = createIssue({ id: 20 });
    const reload = vi.fn<() => Promise<void>>().mockResolvedValue(undefined);
    spies.resolveManually.mockResolvedValueOnce(ok({ ...issue, state: IssueState.RESOLVED }));
    const surface = useDataIssueSurfaceActions(reload, [issue, next], vi.fn());
    surface.openDetail(issue);

    const pending = surface.runRemediation({ action: 'confirm_zero_basis', issue });
    set(surface.modelDrawerOpen, false);
    surface.openDetail(next);
    await pending;

    expect(spies.resolveManually).toHaveBeenCalledExactlyOnceWith(issue.id, undefined, 'confirm_zero_basis');
    expect(reload).toHaveBeenCalledOnce();
    expect(get(surface.modelDrawerOpen)).toBe(true);
    expect(get(surface.modelSelectedIssue)).toEqual(next);
  });

  it.each(['dismiss_as_standalone', 'auto_match_exchange_transfer'] as const)(
    'should resolve the selected row even if %s finishes during manual resolution',
    async (action) => {
      const match = action === 'auto_match_exchange_transfer';
      const issue = createIssue({ kind: match ? IssueKind.UNMATCHED_EXCHANGE_TRANSFER : IssueKind.INCOMPLETE_SWAP });
      const next = createIssue({ id: 20 });
      const updated = { ...issue, state: match ? IssueState.AUTO_REMEDIATING : IssueState.RESOLVED };
      const firstAction = match ? spies.retry : spies.resolveManually;
      firstAction.mockResolvedValueOnce(ok(updated));
      spies.resolveManually.mockResolvedValueOnce(ok({ ...next, state: IssueState.RESOLVED }));
      const surface = useDataIssueSurfaceActions(vi.fn().mockResolvedValue(undefined), [issue, next], vi.fn());
      surface.openDetail(issue);

      const pending = surface.runRemediation({ action, issue });
      set(surface.modelDrawerOpen, false);
      set(surface.modelSelectedIssue, next);
      surface.onResolveRequest();
      await pending;
      await surface.onResolveConfirm('second issue');

      expect(firstAction.mock.calls[0]?.[0]).toBe(issue.id);
      expect(spies.resolveManually).toHaveBeenLastCalledWith(next.id, 'second issue');
      expect(get(surface.modelResolveOpen)).toBe(false);
    },
  );

  it.each(['onReopen', 'onRetry'] as const)('should keep manual resolution on the new row after %s completes', async (action) => {
    const issue = createIssue({ kind: IssueKind.REBASING_TOKEN, state: action === 'onReopen' ? IssueState.DISMISSED : IssueState.UNRESOLVED });
    const next = createIssue({ id: 20 });
    const firstAction = action === 'onReopen' ? spies.reopen : spies.retry;
    firstAction.mockResolvedValueOnce(ok({ ...issue, state: IssueState.OPEN }));
    spies.resolveManually.mockResolvedValueOnce(ok({ ...next, state: IssueState.RESOLVED }));
    const surface = useDataIssueSurfaceActions(vi.fn().mockResolvedValue(undefined), [issue, next], vi.fn());

    const pending = surface[action](issue.id);
    set(surface.modelSelectedIssue, next);
    surface.onResolveRequest();
    await pending;
    await surface.onResolveConfirm('second issue');

    expect(firstAction).toHaveBeenCalledExactlyOnceWith(issue.id);
    expect(spies.resolveManually).toHaveBeenCalledExactlyOnceWith(next.id, 'second issue');
  });

  it('should leave a newly opened drawer alone when a row dismissal finishes', async () => {
    const issue = createIssue();
    const next = createIssue({ id: 20 });
    const reload = vi.fn<() => Promise<void>>().mockResolvedValue(undefined);
    spies.dismiss.mockResolvedValueOnce(ok({ ...issue, state: IssueState.DISMISSED }));
    const surface = useDataIssueSurfaceActions(reload, [issue, next], vi.fn());

    const pending = surface.onDismiss(issue.id);
    surface.openDetail(next);
    await pending;

    expect(reload).toHaveBeenCalledOnce();
    expect(get(surface.modelDrawerOpen)).toBe(true);
    expect(get(surface.modelSelectedIssue)).toEqual(next);
  });

  it.each([true, false])('should keep the next dialog intact when a cancelled submission finishes (success %s)', async (success) => {
    const issue = createIssue();
    const next = createIssue({ id: 20 });
    const reload = vi.fn<() => Promise<void>>().mockResolvedValue(undefined);
    spies.resolveManually.mockResolvedValueOnce(success
      ? ok({ ...issue, state: IssueState.RESOLVED })
      : err({ cause: new Error('conflict'), message: 'conflict', type: 'conflict' }));
    const surface = useDataIssueSurfaceActions(reload, [issue, next], vi.fn());
    set(surface.modelSelectedIssue, issue);
    surface.onResolveRequest();

    const pending = surface.onResolveConfirm('first issue');
    set(surface.modelResolveOpen, false);
    set(surface.modelSelectedIssue, next);
    surface.onResolveRequest();
    await pending;

    expect(spies.resolveManually).toHaveBeenCalledExactlyOnceWith(issue.id, 'first issue');
    expect(get(surface.modelResolveOpen)).toBe(true);
    expect(get(surface.resolveFailure)).toBeUndefined();
    expect(get(surface.detailFailure)).toBeUndefined();
    expect(get(surface.combinedActionFailure)?.title).toBe(success ? undefined : 'data_issues.action.resolve.error');
    expect(reload).toHaveBeenCalledTimes(success ? 1 : 0);
  });

  it('should refresh modelSelectedIssue and close the drawer when unignore_asset resolves the issue', async () => {
    const issue = createIssue({ id: 10 });
    const resolved = createIssue({ id: 10, state: IssueState.RESOLVED });
    spies.unignoreAsset.mockResolvedValue({ success: true });
    spies.getIssue.mockResolvedValue(ok(resolved));
    const surface = useDataIssueSurfaceActions(vi.fn().mockResolvedValue(undefined), () => [], vi.fn());
    surface.openDetail(issue);

    await surface.runRemediation({ action: 'unignore_asset', issue });

    expect(spies.getIssue).toHaveBeenCalledExactlyOnceWith(10);
    expect(get(surface.modelSelectedIssue)).toStrictEqual(resolved);
    expect(get(surface.modelDrawerOpen)).toBe(false);
  });

  it('should close and clear the drawer when ignore_asset deletes the selected issue (404)', async () => {
    const issue = createIssue({ asset: 'SPAM', id: 11, kind: IssueKind.MISSING_PRICE, payload: {} });
    spies.ignoreAsset.mockResolvedValue({ success: true });
    spies.getIssue.mockResolvedValue(err({ cause: new Error('not found'), message: 'not found', type: 'not-found' }));
    const surface = useDataIssueSurfaceActions(vi.fn().mockResolvedValue(undefined), () => [], vi.fn());
    surface.openDetail(issue);

    await surface.runRemediation({ action: 'ignore_asset', issue });

    expect(spies.getIssue).toHaveBeenCalledExactlyOnceWith(11);
    expect(get(surface.modelDrawerOpen)).toBe(false);
    expect(get(surface.modelSelectedIssue)).toBeUndefined();
  });

  it('should update modelSelectedIssue in place when ignore_group leaves the issue non-terminal', async () => {
    const issue = createIssue({ groupIdentifier: 'grp-1', id: 12 });
    const updated = createIssue({ groupIdentifier: 'grp-1', id: 12, state: IssueState.AUTO_REMEDIATING });
    spies.ignoreActions.mockResolvedValue(true);
    spies.getIssue.mockResolvedValue(ok(updated));
    const surface = useDataIssueSurfaceActions(vi.fn().mockResolvedValue(undefined), () => [], vi.fn());
    surface.openDetail(issue);

    await surface.runRemediation({ action: 'ignore_group', issue });

    expect(spies.getIssue).toHaveBeenCalledExactlyOnceWith(12);
    expect(get(surface.modelSelectedIssue)).toStrictEqual(updated);
    expect(get(surface.modelDrawerOpen)).toBe(true);
  });

  it('should preserve missingPriceImpact when refreshing a PnL-scoped issue via the unscoped single-issue endpoint', async () => {
    const impact = {
      affectedEventIds: [42, 43],
      affectedEventsCount: 4,
      direct: true,
    };
    const issue = createIssue({
      groupIdentifier: 'grp-1',
      id: 14,
      kind: IssueKind.MISSING_PRICE,
      missingPriceImpact: impact,
      payload: {},
    });
    const refreshed = createIssue({
      groupIdentifier: 'grp-1',
      id: 14,
      kind: IssueKind.MISSING_PRICE,
      payload: {},
      state: IssueState.AUTO_REMEDIATING,
    });
    spies.ignoreActions.mockResolvedValue(true);
    spies.getIssue.mockResolvedValue(ok(refreshed));
    const surface = useDataIssueSurfaceActions(vi.fn().mockResolvedValue(undefined), () => [], vi.fn());
    surface.openDetail(issue);

    await surface.runRemediation({ action: 'ignore_group', issue });

    expect(spies.getIssue).toHaveBeenCalledExactlyOnceWith(14);
    expect(get(surface.modelSelectedIssue)).toStrictEqual({ ...refreshed, missingPriceImpact: impact });
    expect(get(surface.modelDrawerOpen)).toBe(true);
  });

  it('should close the drawer when resolve_as_external resolves the selected issue', async () => {
    const issue = createIssue({ eventIdentifier: 77, id: 13, kind: IssueKind.UNMATCHED_EXCHANGE_TRANSFER, payload: {} });
    const resolved = createIssue({ eventIdentifier: 77, id: 13, kind: IssueKind.UNMATCHED_EXCHANGE_TRANSFER, payload: {}, state: IssueState.RESOLVED });
    spies.matchAssetMovements.mockResolvedValue(true);
    spies.getIssue.mockResolvedValue(ok(resolved));
    const surface = useDataIssueSurfaceActions(vi.fn().mockResolvedValue(undefined), () => [], vi.fn());
    surface.openDetail(issue);

    await surface.runRemediation({ action: 'resolve_as_external', issue });

    expect(spies.getIssue).toHaveBeenCalledExactlyOnceWith(13);
    expect(get(surface.modelSelectedIssue)).toStrictEqual(resolved);
    expect(get(surface.modelDrawerOpen)).toBe(false);
  });

  it('should share one failure slot across detail and remediation actions and clear it when closing the drawer', async () => {
    const issue = createIssue({ id: 20, kind: IssueKind.UNMATCHED_EXCHANGE_TRANSFER });
    spies.retry.mockResolvedValue(err({ cause: new Error('conflict'), message: 'conflict', type: 'conflict' }));
    const surface = useDataIssueSurfaceActions(vi.fn().mockResolvedValue(undefined), () => [], vi.fn());
    surface.openDetail(issue);

    await surface.runRemediation({ action: 'auto_match_exchange_transfer', issue });
    expect(get(surface.detailFailure)?.title).toBe('data_issues.action.retry.error');
    expect(get(surface.combinedActionFailure)?.title).toBe('data_issues.action.retry.error');

    set(surface.modelDrawerOpen, false);
    await nextTick();

    expect(get(surface.detailFailure)).toBeUndefined();
    expect(get(surface.combinedActionFailure)).toBeUndefined();
  });

  describe('when the list reloads in the background', () => {
    it('should read the open issue missing from the list and close the drawer once it is resolved', async () => {
      const issue = createIssue({ id: 30 });
      const issues = ref<DataIssue[]>([issue]);
      spies.getIssue.mockResolvedValue(ok(createIssue({ id: 30, state: IssueState.RESOLVED })));
      const surface = useDataIssueSurfaceActions(vi.fn().mockResolvedValue(undefined), () => get(issues), vi.fn());
      surface.openDetail(issue);

      set(issues, []);
      await flushPromises();

      expect(spies.getIssue).toHaveBeenCalledExactlyOnceWith(30);
      expect(get(surface.modelSelectedIssue)?.state).toBe(IssueState.RESOLVED);
      expect(get(surface.modelDrawerOpen)).toBe(false);
    });

    it('should close and clear the drawer when the issue missing from the list no longer exists', async () => {
      const issue = createIssue({ id: 31 });
      const issues = ref<DataIssue[]>([issue]);
      spies.getIssue.mockResolvedValue(err({ cause: new Error('not found'), message: 'not found', type: 'not-found' }));
      const surface = useDataIssueSurfaceActions(vi.fn().mockResolvedValue(undefined), () => get(issues), vi.fn());
      surface.openDetail(issue);

      set(issues, []);
      await flushPromises();

      expect(get(surface.modelDrawerOpen)).toBe(false);
      expect(get(surface.modelSelectedIssue)).toBeUndefined();
    });

    it('should name a failed read in the drawer and keep it open', async () => {
      const issue = createIssue({ id: 32 });
      const issues = ref<DataIssue[]>([issue]);
      spies.getIssue.mockResolvedValue(err({ cause: new TypeError('fetch failed'), message: 'fetch failed', type: 'network' }));
      const surface = useDataIssueSurfaceActions(vi.fn().mockResolvedValue(undefined), () => get(issues), vi.fn());
      surface.openDetail(issue);

      set(issues, []);
      await flushPromises();

      expect(get(surface.modelDrawerOpen)).toBe(true);
      expect(get(surface.detailFailure)).toStrictEqual({
        failure: { cause: new TypeError('fetch failed'), message: 'fetch failed', type: 'network' },
        title: 'data_issues.detail.refresh_error',
      });
    });

    it('should say nothing when the read is cancelled', async () => {
      const issue = createIssue({ id: 33 });
      const issues = ref<DataIssue[]>([issue]);
      spies.getIssue.mockResolvedValue(err({ cause: new RequestCancelledError('All requests cancelled'), message: 'All requests cancelled', type: 'network' }));
      const surface = useDataIssueSurfaceActions(vi.fn().mockResolvedValue(undefined), () => get(issues), vi.fn());
      surface.openDetail(issue);

      set(issues, []);
      await flushPromises();

      expect(get(surface.modelDrawerOpen)).toBe(true);
      expect(get(surface.detailFailure)).toBeUndefined();
    });

    it('should not read anything while the drawer is closed or the open issue is already terminal', async () => {
      const resolved = createIssue({ id: 34, state: IssueState.RESOLVED });
      const issues = ref<DataIssue[]>([resolved]);
      const surface = useDataIssueSurfaceActions(vi.fn().mockResolvedValue(undefined), () => get(issues), vi.fn());
      surface.openDetail(resolved);

      set(issues, []);
      await flushPromises();
      set(surface.modelDrawerOpen, false);
      set(surface.modelSelectedIssue, createIssue({ id: 35 }));
      set(issues, [createIssue({ id: 36 })]);
      await flushPromises();

      expect(spies.getIssue).not.toHaveBeenCalled();
    });

    it('should leave the open issue to a running action instead of reading it twice', async () => {
      const issue = createIssue({ id: 37 });
      const issues = ref<DataIssue[]>([issue]);
      let finishUnignore: (value: { success: boolean }) => void = () => {};
      spies.unignoreAsset.mockReturnValue(new Promise((resolve) => {
        finishUnignore = resolve;
      }));
      spies.getIssue.mockResolvedValue(ok(createIssue({ id: 37, state: IssueState.RESOLVED })));
      const surface = useDataIssueSurfaceActions(vi.fn().mockResolvedValue(undefined), () => get(issues), vi.fn());
      surface.openDetail(issue);

      const running = surface.runRemediation({ action: 'unignore_asset', issue });
      set(issues, []);
      await nextTick();
      finishUnignore({ success: true });
      await running;

      expect(spies.getIssue).toHaveBeenCalledExactlyOnceWith(37);
    });
  });
});
