import type { DataIssue } from '@/modules/history/data-issues/schemas';
import { get, set } from '@vueuse/core';
import { createPinia, setActivePinia } from 'pinia';
import { err, ok } from 'plainfp/result';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { IssueKind, IssueSeverity, IssueState } from '@/modules/history/data-issues/constants';
import { useIssueFailureSlot } from '@/modules/history/data-issues/use-data-issue-detail-actions';
import { useDataIssueRemediationActions } from '@/modules/history/data-issues/use-data-issue-remediation-actions';
import { useDataIssuesInboxStore } from '@/modules/history/data-issues/use-data-issues-inbox-store';

const { matchingAllowed, spies } = await vi.hoisted(async () => {
  const { ref } = await import('vue');
  return {
    matchingAllowed: ref<boolean>(true),
    spies: {
      ignoreActions: vi.fn(),
      ignoreAsset: vi.fn(),
      matchAssetMovements: vi.fn(),
      push: vi.fn(),
      resolveManually: vi.fn(),
      retry: vi.fn(),
      unignoreAsset: vi.fn(),
    },
  };
});

vi.mock('@/modules/premium/use-feature-access', () => ({
  PremiumFeature: { ASSET_MOVEMENT_MATCHING: 'asset_movement_matching' },
  useFeatureAccess: (): { allowed: typeof matchingAllowed } => ({ allowed: matchingAllowed }),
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

vi.mock('@/modules/history/data-issues/use-data-issues', () => ({
  useDataIssues: (): Record<string, unknown> => ({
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
    id: 7,
    kind: IssueKind.MISSING_PRICE,
    location: 'ethereum',
    locationLabel: '0x0000000000000000000000000000000000000001',
    payload: {},
    protocol: null,
    resolvedAt: null,
    severity: IssueSeverity.WARNING,
    state: IssueState.OPEN,
    tsEnd: 1710000000000,
    tsStart: 1710000000000,
    ...overrides,
  };
}

describe('useDataIssueRemediationActions', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.clearAllMocks();
    set(matchingAllowed, true);
  });

  it('should open the manual price dialog for set_manual_price without calling reload yet', async () => {
    const reload = vi.fn().mockResolvedValue(undefined);
    const { hasModalOpen, modelPriceUpdate, runRemediation } = useDataIssueRemediationActions(reload);

    await runRemediation({ action: 'set_manual_price', issue: createIssue({ asset: 'ETH', tsEnd: 1710000000000 }) });

    expect(get(modelPriceUpdate)).toStrictEqual({ asset: 'ETH', preferManual: true, timestamp: 1710000000000 });
    expect(get(hasModalOpen)).toBe(true);
    expect(reload).not.toHaveBeenCalled();
  });

  it('should price the original token in the requested currency at the event timestamp in milliseconds', async () => {
    const { modelPriceUpdate, runRemediation } = useDataIssueRemediationActions(vi.fn());
    const issue = createIssue({
      asset: 'GLM',
      payload: { amount: '0.1', direction: 'spend', eventIdentifier: 42, groupIdentifier: 'grp-1', toAsset: 'EUR' },
      priceAsset: 'GNT',
      tsEnd: 1640995200999,
      tsStart: 1640995200999,
    });

    await runRemediation({ action: 'set_manual_price', issue });

    expect(get(modelPriceUpdate)).toStrictEqual({ asset: 'GNT', preferManual: true, timestamp: 1640995200999, toAsset: 'EUR' });
  });

  it('should confirm zero basis with disposition confirm_zero_basis, report the resolved issue, keep its success, and reload', async () => {
    const reload = vi.fn().mockResolvedValue(undefined);
    const onIssueResolved = vi.fn();
    const resolved = createIssue({ id: 15, kind: IssueKind.MISSING_COST_BASIS, state: IssueState.RESOLVED });
    spies.resolveManually.mockResolvedValue(ok(resolved));
    const { runRemediation, succeededRequest } = useDataIssueRemediationActions(reload, { onIssueResolved });

    await runRemediation({ action: 'confirm_zero_basis', issue: createIssue({ id: 15, kind: IssueKind.MISSING_COST_BASIS }) });

    expect(spies.resolveManually).toHaveBeenCalledWith(15, undefined, 'confirm_zero_basis');
    expect(onIssueResolved).toHaveBeenCalledExactlyOnceWith(resolved);
    expect(get(succeededRequest)?.action).toBe('confirm_zero_basis');
    expect(reload).toHaveBeenCalledOnce();
  });

  it('should dismiss an incomplete swap as standalone with disposition dismiss_as_standalone and report the resolved issue', async () => {
    const reload = vi.fn().mockResolvedValue(undefined);
    const onIssueResolved = vi.fn();
    const resolved = createIssue({ id: 22, kind: IssueKind.INCOMPLETE_SWAP, state: IssueState.RESOLVED });
    spies.resolveManually.mockResolvedValue(ok(resolved));
    const { runRemediation, succeededRequest } = useDataIssueRemediationActions(reload, { onIssueResolved });

    await runRemediation({ action: 'dismiss_as_standalone', issue: createIssue({ id: 22, kind: IssueKind.INCOMPLETE_SWAP }) });

    expect(spies.resolveManually).toHaveBeenCalledWith(22, undefined, 'dismiss_as_standalone');
    expect(onIssueResolved).toHaveBeenCalledExactlyOnceWith(resolved);
    expect(get(succeededRequest)?.action).toBe('dismiss_as_standalone');
    expect(reload).toHaveBeenCalledOnce();
  });

  it('should unignore excluded assets on an incomplete swap, notify onIssueChanged, and reload', async () => {
    const reload = vi.fn().mockResolvedValue(undefined);
    const onIssueChanged = vi.fn();
    spies.unignoreAsset.mockResolvedValue({ success: true });
    const { runRemediation, succeededRequest } = useDataIssueRemediationActions(reload, { onIssueChanged });

    await runRemediation({
      action: 'unignore_asset',
      issue: createIssue({
        id: 14,
        kind: IssueKind.INCOMPLETE_SWAP,
        payload: {
          eventIdentifier: 42,
          eventIdentifiers: [42],
          excludedAssets: ['DUST'],
          groupIdentifier: 'grp-1',
          missingOrExcludedReason: 'ignored_asset',
          presentLegs: [],
        },
      }),
    });

    expect(spies.unignoreAsset).toHaveBeenCalledWith(['DUST']);
    expect(onIssueChanged).toHaveBeenCalledExactlyOnceWith(14);
    expect(get(succeededRequest)?.action).toBe('unignore_asset');
    expect(reload).toHaveBeenCalledOnce();
  });

  it('should ignore the event group via useHistoryIgnoringApi and notify onIssueChanged', async () => {
    const reload = vi.fn().mockResolvedValue(undefined);
    const onIssueChanged = vi.fn();
    spies.ignoreActions.mockResolvedValue(true);
    const { runRemediation, succeededRequest } = useDataIssueRemediationActions(reload, { onIssueChanged });

    await runRemediation({ action: 'ignore_group', issue: createIssue({ groupIdentifier: 'swap-grp-9', id: 18 }) });

    expect(spies.ignoreActions).toHaveBeenCalledWith({ data: ['swap-grp-9'] });
    expect(onIssueChanged).toHaveBeenCalledExactlyOnceWith(18);
    expect(get(succeededRequest)?.action).toBe('ignore_group');
    expect(reload).toHaveBeenCalledOnce();
  });

  it('should skip a redundant reload when ignore_asset triggers notifyIssuesChanged with active auto-reload listeners', async () => {
    const inboxStore = useDataIssuesInboxStore();
    inboxStore.incrementReloadListeners();
    const reload = vi.fn().mockResolvedValue(undefined);
    const onIssueChanged = vi.fn();
    spies.ignoreAsset.mockImplementation(async (asset: string) => {
      inboxStore.notifyIssuesChanged([asset]);
      return { success: true };
    });
    const { runRemediation, succeededRequest } = useDataIssueRemediationActions(reload, { onIssueChanged });

    await runRemediation({ action: 'ignore_asset', issue: createIssue({ asset: 'SPAM', id: 25 }) });

    expect(onIssueChanged).toHaveBeenCalledExactlyOnceWith(25);
    expect(get(succeededRequest)?.action).toBe('ignore_asset');
    expect(reload).not.toHaveBeenCalled();
  });

  it('should resolve an unmatched exchange transfer as external and report errors without reloading', async () => {
    const reload = vi.fn().mockResolvedValue(undefined);
    const onIssueChanged = vi.fn();
    spies.matchAssetMovements.mockResolvedValueOnce(true);
    const { actionFailure, runRemediation, succeededRequest } = useDataIssueRemediationActions(reload, { onIssueChanged });
    const issue = createIssue({
      eventIdentifier: 88,
      id: 21,
      kind: IssueKind.UNMATCHED_EXCHANGE_TRANSFER,
    });

    await runRemediation({ action: 'resolve_as_external', issue });
    expect(spies.matchAssetMovements).toHaveBeenCalledWith(88, undefined, true);
    expect(onIssueChanged).toHaveBeenCalledExactlyOnceWith(21);
    expect(get(succeededRequest)?.action).toBe('resolve_as_external');
    expect(reload).toHaveBeenCalledOnce();

    reload.mockClear();
    spies.matchAssetMovements.mockRejectedValueOnce(new Error('Premium required'));
    await runRemediation({ action: 'resolve_as_external', issue });

    expect(get(actionFailure)?.title).toBe('data_issues.inline_actions.error.resolve_as_external');
    expect(get(succeededRequest)).toBeUndefined();
    expect(reload).not.toHaveBeenCalled();
  });

  it('should keep the last success until the next action starts or the host clears it', async () => {
    spies.ignoreActions.mockResolvedValue(true);
    const issue = createIssue({ groupIdentifier: 'grp-ok', id: 46 });
    const { clearSucceeded, runRemediation, succeededRequest } = useDataIssueRemediationActions(vi.fn().mockResolvedValue(undefined));

    await runRemediation({ action: 'ignore_group', issue });
    expect(get(succeededRequest)).toStrictEqual({ action: 'ignore_group', issue });

    clearSucceeded();
    expect(get(succeededRequest)).toBeUndefined();
  });

  it('should expose activeRequest while a direct inline action is in flight', async () => {
    let finish!: () => void;
    spies.ignoreActions.mockImplementation(async () => new Promise<void>((resolve) => {
      finish = resolve;
    }));
    const issue = createIssue({ groupIdentifier: 'grp-busy', id: 44 });
    const { activeRequest, busy, runRemediation } = useDataIssueRemediationActions(vi.fn().mockResolvedValue(undefined));

    const pending = runRemediation({ action: 'ignore_group', issue });
    expect(get(busy)).toBe(true);
    expect(get(activeRequest)).toStrictEqual({ action: 'ignore_group', issue });

    finish();
    await pending;
    expect(get(busy)).toBe(false);
    expect(get(activeRequest)).toBeUndefined();
  });

  it('should report failure and skip reload when auto_match_exchange_transfer fails', async () => {
    const reload = vi.fn().mockResolvedValue(undefined);
    spies.retry.mockResolvedValue(err({ cause: new Error('conflict'), message: 'conflict', type: 'conflict' }));
    const { actionFailure, runRemediation } = useDataIssueRemediationActions(reload);

    await runRemediation({ action: 'auto_match_exchange_transfer', issue: createIssue({ id: 5, kind: IssueKind.UNMATCHED_EXCHANGE_TRANSFER }) });

    expect(spies.retry).toHaveBeenCalledWith(5);
    expect(get(actionFailure)?.title).toBe('data_issues.action.retry.error');
    expect(reload).not.toHaveBeenCalled();
  });

  it('should open the add-event dialog for add_acquisition and matching dialog for match_transfer', async () => {
    const reload = vi.fn().mockResolvedValue(undefined);
    const { modelEventForm, modelMatchingOpen, runRemediation } = useDataIssueRemediationActions(reload);

    await runRemediation({ action: 'add_acquisition', issue: createIssue({ kind: IssueKind.MISSING_COST_BASIS }) });
    expect(get(modelEventForm)).toStrictEqual({ nextSequenceId: '0', type: 'add' });

    await runRemediation({ action: 'match_transfer', issue: createIssue({ kind: IssueKind.UNMATCHED_EXCHANGE_TRANSFER }) });
    expect(get(modelMatchingOpen)).toBe(true);
  });

  it('should not open the matching dialog for match_transfer when premium access is unavailable', async () => {
    set(matchingAllowed, false);
    const { modelMatchingOpen, runRemediation } = useDataIssueRemediationActions(vi.fn());

    await runRemediation({ action: 'match_transfer', issue: createIssue({ kind: IssueKind.UNMATCHED_EXCHANGE_TRANSFER }) });

    expect(get(modelMatchingOpen)).toBe(false);
  });

  it('should not call matchAssetMovements for resolve_as_external when premium access is unavailable', async () => {
    set(matchingAllowed, false);
    const reload = vi.fn().mockResolvedValue(undefined);
    const { runRemediation } = useDataIssueRemediationActions(reload);

    await runRemediation({
      action: 'resolve_as_external',
      issue: createIssue({ eventIdentifier: 88, kind: IssueKind.UNMATCHED_EXCHANGE_TRANSFER }),
    });

    expect(spies.matchAssetMovements).not.toHaveBeenCalled();
    expect(reload).not.toHaveBeenCalled();
  });

  it('should not call retry for auto_match_exchange_transfer when premium access is unavailable', async () => {
    set(matchingAllowed, false);
    const reload = vi.fn().mockResolvedValue(undefined);
    const { runRemediation } = useDataIssueRemediationActions(reload);

    await runRemediation({
      action: 'auto_match_exchange_transfer',
      issue: createIssue({ id: 5, kind: IssueKind.UNMATCHED_EXCHANGE_TRANSFER }),
    });

    expect(spies.retry).not.toHaveBeenCalled();
    expect(reload).not.toHaveBeenCalled();
  });

  it('should keep hasModalOpen true while a nested sub-modal is open', () => {
    const { hasModalOpen, modelSubModalOpen } = useDataIssueRemediationActions(vi.fn());

    expect(get(hasModalOpen)).toBe(false);
    set(modelSubModalOpen, true);
    expect(get(hasModalOpen)).toBe(true);
  });

  it('should pass the updated issue to onIssueUpdated when auto_match_exchange_transfer succeeds', async () => {
    const reload = vi.fn().mockResolvedValue(undefined);
    const onIssueUpdated = vi.fn();
    const updated = createIssue({ id: 5, kind: IssueKind.UNMATCHED_EXCHANGE_TRANSFER, state: IssueState.AUTO_REMEDIATING });
    spies.retry.mockResolvedValue(ok(updated));
    const { runRemediation, succeededRequest } = useDataIssueRemediationActions(reload, { onIssueUpdated });

    await runRemediation({ action: 'auto_match_exchange_transfer', issue: createIssue({ id: 5, kind: IssueKind.UNMATCHED_EXCHANGE_TRANSFER }) });

    expect(onIssueUpdated).toHaveBeenCalledExactlyOnceWith(updated);
    expect(get(succeededRequest)?.action).toBe('auto_match_exchange_transfer');
    expect(reload).toHaveBeenCalledOnce();
  });

  it('should write and clear failures through a caller-provided shared failureSlot', async () => {
    const failureSlot = useIssueFailureSlot();
    spies.retry.mockResolvedValue(err({ cause: new Error('already running'), message: 'already running', type: 'conflict' }));
    const { actionFailure, runRemediation } = useDataIssueRemediationActions(vi.fn(), { failureSlot });

    await runRemediation({ action: 'auto_match_exchange_transfer', issue: createIssue({ id: 33, kind: IssueKind.UNMATCHED_EXCHANGE_TRANSFER }) });

    expect(get(failureSlot.failedIssueId)).toBe(33);
    expect(get(actionFailure)?.title).toBe('data_issues.action.retry.error');
    expect(get(failureSlot.failure)?.failure).toMatchObject({ message: 'already running' });

    failureSlot.clear();

    expect(get(actionFailure)).toBeUndefined();
    expect(get(failureSlot.failedIssueId)).toBeUndefined();
  });

  it('should delegate edit_event navigation to onNavigate when provided, or push via router otherwise', async () => {
    const issue = createIssue({ asset: 'ETH', eventIdentifier: 91, groupIdentifier: 'swap-1', kind: IssueKind.INCOMPLETE_SWAP });
    const onNavigate = vi.fn().mockResolvedValue(undefined);
    const withCallback = useDataIssueRemediationActions(vi.fn(), { onNavigate });

    await withCallback.runRemediation({ action: 'edit_event', issue });

    expect(onNavigate).toHaveBeenCalledExactlyOnceWith({
      name: '/history/events/',
      query: { asset: 'ETH', highlightedIssueKind: 'incomplete_swap', highlightedNegativeBalanceEvent: '91', targetGroupIdentifier: 'swap-1' },
    });
    expect(spies.push).not.toHaveBeenCalled();

    const withoutCallback = useDataIssueRemediationActions(vi.fn());
    await withoutCallback.runRemediation({ action: 'edit_event', issue });

    expect(spies.push).toHaveBeenCalledExactlyOnceWith({
      name: '/history/events/',
      query: { asset: 'ETH', highlightedIssueKind: 'incomplete_swap', highlightedNegativeBalanceEvent: '91', targetGroupIdentifier: 'swap-1' },
    });
  });
});
