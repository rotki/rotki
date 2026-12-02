import type { DataIssue } from '@/modules/history/data-issues/schemas';
import { get, set } from '@vueuse/core';
import { createPinia, setActivePinia } from 'pinia';
import { err, ok } from 'plainfp/result';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { nextTick, ref } from 'vue';
import { IssueKind, IssueSeverity, IssueState } from '@/modules/history/data-issues/constants';
import { useDataIssueDetailActions } from '@/modules/history/data-issues/use-data-issue-detail-actions';
import { useDataIssuesInboxStore } from '@/modules/history/data-issues/use-data-issues-inbox-store';

const dismiss = vi.fn();
const reopen = vi.fn();
const retry = vi.fn();
const resolveManually = vi.fn();

vi.mock('@/modules/history/data-issues/use-data-issues', () => ({
  useDataIssues: (): Record<string, unknown> => ({
    dismiss,
    fetchData: vi.fn(),
    reopen,
    resolveManually,
    retry,
  }),
}));

function failure(message: string): { cause: Error; message: string; type: 'conflict' } {
  return { cause: new Error(message), message, type: 'conflict' };
}

function createIssue(overrides: Partial<DataIssue> = {}): DataIssue {
  return {
    asset: 'ETH',
    autoRemediationAttempts: [],
    createdAt: 1710000100,
    eventIdentifier: null,
    groupIdentifier: null,
    id: 1,
    kind: IssueKind.NEGATIVE_BALANCE,
    location: 'ethereum',
    locationLabel: '0x0000000000000000000000000000000000000001',
    payload: {},
    protocol: null,
    resolvedAt: null,
    severity: IssueSeverity.WARNING,
    state: IssueState.OPEN,
    tsEnd: 1710000000,
    tsStart: 1710000000,
    ...overrides,
  };
}

describe('useDataIssueDetailActions', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.clearAllMocks();
  });

  it('should open the drawer with the selected issue', () => {
    const { modelDrawerOpen, modelSelectedIssue, openDetail } = useDataIssueDetailActions(vi.fn());
    const issue = createIssue();

    openDetail(issue);

    expect(get(modelSelectedIssue)).toStrictEqual(issue);
    expect(get(modelDrawerOpen)).toBe(true);
  });

  it('should dismiss at once, close the drawer and reload', async () => {
    const reload = vi.fn().mockResolvedValue(undefined);
    dismiss.mockResolvedValue(ok(createIssue({ state: IssueState.DISMISSED })));
    const { actionFailure, modelDrawerOpen, onDismiss, openDetail } = useDataIssueDetailActions(reload);
    openDetail(createIssue());

    await onDismiss(1);

    expect(dismiss).toHaveBeenCalledWith(1);
    expect(get(modelDrawerOpen)).toBe(false);
    expect(reload).toHaveBeenCalledOnce();
    expect(get(actionFailure)).toBeUndefined();
  });

  it('should keep a failed dismiss under its title, leave the drawer open and skip the reload', async () => {
    const reload = vi.fn().mockResolvedValue(undefined);
    dismiss.mockResolvedValue(err(failure('nope')));
    const { actionFailure, modelDrawerOpen, onDismiss, openDetail } = useDataIssueDetailActions(reload);
    openDetail(createIssue());

    await onDismiss(1);

    expect(get(actionFailure)).toStrictEqual({ failure: failure('nope'), title: 'data_issues.action.dismiss.error' });
    expect(get(modelDrawerOpen)).toBe(true);
    expect(reload).not.toHaveBeenCalled();
  });

  it('should drop the last failure when the next action starts', async () => {
    const reload = vi.fn().mockResolvedValue(undefined);
    dismiss.mockResolvedValue(err(failure('nope')));
    retry.mockResolvedValue(ok(createIssue({ state: IssueState.AUTO_REMEDIATING })));
    const { actionFailure, onDismiss, onRetry } = useDataIssueDetailActions(reload);

    await onDismiss(1);
    await onRetry(1);

    expect(get(actionFailure)).toBeUndefined();
  });

  it('should keep a failed retry under its own title', async () => {
    retry.mockResolvedValue(err(failure('conflict')));
    const { actionFailure, onRetry } = useDataIssueDetailActions(vi.fn());

    await onRetry(4);

    expect(get(actionFailure)).toStrictEqual({ failure: failure('conflict'), title: 'data_issues.action.retry.error' });
  });

  it('should hand the open issue its own failure', async () => {
    retry.mockResolvedValue(err(failure('conflict')));
    const { actionFailure, onRetry, openDetail, selectedIssueFailure } = useDataIssueDetailActions(vi.fn());
    openDetail(createIssue({ id: 4 }));

    await onRetry(4);

    expect(get(selectedIssueFailure)).toBe(get(actionFailure));
  });

  it('should keep a failure on another issue out of the open one', async () => {
    retry.mockResolvedValue(err(failure('conflict')));
    const { actionFailure, onRetry, openDetail, selectedIssueFailure } = useDataIssueDetailActions(vi.fn());
    openDetail(createIssue({ id: 8 }));

    await onRetry(4);

    expect(get(actionFailure)).toBeDefined();
    expect(get(selectedIssueFailure)).toBeUndefined();
  });

  it('should reset the busy flag even if a dismiss rejects', async () => {
    const reload = vi.fn().mockResolvedValue(undefined);
    dismiss.mockRejectedValue(new Error('boom'));
    const { modelActionBusy, onDismiss } = useDataIssueDetailActions(reload);

    await expect(onDismiss(1)).rejects.toThrow('boom');
    expect(get(modelActionBusy)).toBe(false);
  });

  it('should refresh the selected issue after a successful retry', async () => {
    const reload = vi.fn().mockResolvedValue(undefined);
    const updated = createIssue({ state: IssueState.AUTO_REMEDIATING });
    retry.mockResolvedValue(ok(updated));
    const { modelSelectedIssue, onRetry } = useDataIssueDetailActions(reload);

    await onRetry(1);

    expect(get(modelSelectedIssue)).toStrictEqual(updated);
    expect(reload).toHaveBeenCalledOnce();
  });

  it('should synchronize an open issue after the list refreshes', async () => {
    const issue = createIssue({ state: IssueState.AUTO_REMEDIATING });
    const issues = ref<DataIssue[]>([issue]);
    const { modelSelectedIssue, openDetail } = useDataIssueDetailActions(vi.fn(), issues);
    openDetail(issue);

    const resolved = createIssue({ state: IssueState.RESOLVED });
    set(issues, [resolved]);
    await nextTick();

    expect(get(modelSelectedIssue)).toStrictEqual(resolved);
  });

  it('should close the drawer when a list reload moves the open issue out of the open states', async () => {
    const issue = createIssue();
    const issues = ref<DataIssue[]>([issue]);
    const { modelDrawerOpen, openDetail } = useDataIssueDetailActions(vi.fn(), issues);
    openDetail(issue);

    set(issues, [createIssue({ state: IssueState.UNRESOLVED })]);
    await nextTick();
    expect(get(modelDrawerOpen)).toBe(true);

    set(issues, [createIssue({ state: IssueState.RESOLVED })]);
    await nextTick();
    expect(get(modelDrawerOpen)).toBe(false);
  });

  it('should keep a resolved issue the user opened on purpose open across list reloads', async () => {
    const resolved = createIssue({ state: IssueState.RESOLVED });
    const issues = ref<DataIssue[]>([resolved]);
    const { modelDrawerOpen, openDetail } = useDataIssueDetailActions(vi.fn(), issues);
    openDetail(resolved);

    set(issues, [createIssue({ state: IssueState.RESOLVED })]);
    await nextTick();

    expect(get(modelDrawerOpen)).toBe(true);
  });

  it('should open the resolve dialog on request', () => {
    const { modelResolveOpen, onResolveRequest } = useDataIssueDetailActions(vi.fn());

    onResolveRequest();

    expect(get(modelResolveOpen)).toBe(true);
  });

  it('should no-op resolve confirm when no issue is selected', async () => {
    const reload = vi.fn().mockResolvedValue(undefined);
    const { onResolveConfirm } = useDataIssueDetailActions(reload);

    await onResolveConfirm('note');

    expect(resolveManually).not.toHaveBeenCalled();
    expect(reload).not.toHaveBeenCalled();
  });

  it('should resolve manually with the note, close both dialogs and reload', async () => {
    const reload = vi.fn().mockResolvedValue(undefined);
    resolveManually.mockResolvedValue(ok(createIssue({ state: IssueState.RESOLVED })));
    const { modelDrawerOpen, modelResolveOpen, onResolveConfirm, onResolveRequest, openDetail } = useDataIssueDetailActions(reload);
    openDetail(createIssue({ id: 7 }));
    onResolveRequest();

    await onResolveConfirm('fixed externally');

    expect(resolveManually).toHaveBeenCalledWith(7, 'fixed externally');
    expect(get(modelResolveOpen)).toBe(false);
    expect(get(modelDrawerOpen)).toBe(false);
    expect(reload).toHaveBeenCalledOnce();
  });

  it('should keep a failed resolve for the dialog, which stays open, and skip the reload', async () => {
    const reload = vi.fn().mockResolvedValue(undefined);
    resolveManually.mockResolvedValue(err(failure('bad state')));
    const { modelResolveOpen, onResolveConfirm, onResolveRequest, openDetail, resolveFailure } = useDataIssueDetailActions(reload);
    openDetail(createIssue({ id: 7 }));
    onResolveRequest();

    await onResolveConfirm(undefined);

    expect(get(resolveFailure)).toStrictEqual(failure('bad state'));
    expect(get(modelResolveOpen)).toBe(true);
    expect(reload).not.toHaveBeenCalled();
  });

  it('should drop a failed resolve when the dialog opens again', async () => {
    resolveManually.mockResolvedValue(err(failure('bad state')));
    const { onResolveConfirm, onResolveRequest, openDetail, resolveFailure } = useDataIssueDetailActions(vi.fn());
    openDetail(createIssue({ id: 7 }));

    await onResolveConfirm(undefined);
    onResolveRequest();

    expect(get(resolveFailure)).toBeUndefined();
  });

  it('should close the drawer and resolve dialog when the open issue asset is removed as spam', async () => {
    const token = 'eip155:1/erc20:0x1111111111111111111111111111111111111111';
    const { modelDrawerOpen, modelResolveOpen, modelSelectedIssue, onResolveRequest, openDetail } = useDataIssueDetailActions(vi.fn());
    openDetail(createIssue({ asset: token, id: 12 }));
    onResolveRequest();

    useDataIssuesInboxStore().notifyIssuesChanged([token]);
    await nextTick();

    expect(get(modelDrawerOpen)).toBe(false);
    expect(get(modelResolveOpen)).toBe(false);
    expect(get(modelSelectedIssue)).toBeUndefined();
  });

  it('should keep the drawer open when another asset is removed as spam', async () => {
    const openToken = 'eip155:1/erc20:0x1111111111111111111111111111111111111111';
    const otherToken = 'eip155:1/erc20:0x2222222222222222222222222222222222222222';
    const { modelDrawerOpen, modelSelectedIssue, openDetail } = useDataIssueDetailActions(vi.fn());
    const issue = createIssue({ asset: openToken, id: 12 });
    openDetail(issue);

    useDataIssuesInboxStore().notifyIssuesChanged([otherToken]);
    await nextTick();

    expect(get(modelDrawerOpen)).toBe(true);
    expect(get(modelSelectedIssue)).toStrictEqual(issue);
  });

  it('should reopen an issue, update the selected issue, and reload', async () => {
    const reload = vi.fn().mockResolvedValue(undefined);
    const reopened = createIssue({ id: 9, state: IssueState.OPEN });
    reopen.mockResolvedValue(ok(reopened));
    const { actionFailure, modelSelectedIssue, onReopen } = useDataIssueDetailActions(reload);

    await onReopen(9);

    expect(reopen).toHaveBeenCalledWith(9);
    expect(get(modelSelectedIssue)).toStrictEqual(reopened);
    expect(reload).toHaveBeenCalledOnce();
    expect(get(actionFailure)).toBeUndefined();
  });

  it('should keep a failed reopen under its error title and skip reload', async () => {
    const reload = vi.fn().mockResolvedValue(undefined);
    reopen.mockResolvedValue(err(failure('conflict')));
    const { actionFailure, onReopen } = useDataIssueDetailActions(reload);

    await onReopen(9);

    expect(get(actionFailure)).toStrictEqual({ failure: failure('conflict'), title: 'data_issues.action.reopen.error' });
    expect(reload).not.toHaveBeenCalled();
  });

  it('should expose its failureSlot so sibling actions share and clear one failure state', async () => {
    retry.mockResolvedValue(err(failure('conflict')));
    const { actionFailure, failureSlot, onRetry, openDetail, selectedIssueFailure } = useDataIssueDetailActions(vi.fn());
    openDetail(createIssue({ id: 4 }));

    await onRetry(4);

    expect(get(actionFailure)?.title).toBe('data_issues.action.retry.error');
    expect(get(selectedIssueFailure)?.title).toBe('data_issues.action.retry.error');

    failureSlot.clear();

    expect(get(actionFailure)).toBeUndefined();
    expect(get(selectedIssueFailure)).toBeUndefined();
  });
});
