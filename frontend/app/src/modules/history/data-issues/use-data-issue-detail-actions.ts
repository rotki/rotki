import type { ResultAsync } from 'plainfp/result-async';
import type { DataIssue } from '@/modules/history/data-issues/schemas';
import type { DataIssueError } from '@/modules/history/data-issues/types';
import { get, set } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { computed, type ComputedRef, type MaybeRefOrGetter, type Ref, ref, shallowReadonly, shallowRef, toValue, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { NON_TERMINAL_STATES } from '@/modules/history/data-issues/constants';
import { useDataIssues } from '@/modules/history/data-issues/use-data-issues';
import { useDataIssuesInboxStore } from '@/modules/history/data-issues/use-data-issues-inbox-store';
import { type NamedFailure, useFailureSlot } from '@/modules/shell/components/named-failure';

/** Failure slot shared between detail-drawer actions and inline remediation actions. */
export interface IssueFailureSlot {
  readonly clear: () => void;
  readonly failedIssueId: Readonly<Ref<number | undefined>>;
  readonly failure: Readonly<Ref<NamedFailure | undefined>>;
  readonly report: (issueId: number, title: string, error: unknown) => void;
}

/** Creates an issue-scoped failure slot that remembers which issue the failure belonged to. */
export function useIssueFailureSlot(): IssueFailureSlot {
  const { clear: clearSlot, failure, report: reportSlot } = useFailureSlot();
  const failedIssueId = shallowRef<number>();

  function clear(): void {
    clearSlot();
    set(failedIssueId, undefined);
  }

  function report(issueId: number, title: string, error: unknown): void {
    reportSlot(title, error);
    set(failedIssueId, issueId);
  }

  return {
    clear,
    failedIssueId: shallowReadonly(failedIssueId),
    failure,
    report,
  };
}

interface UseDataIssueDetailActionsReturn {
  modelSelectedIssue: Ref<DataIssue | undefined>;
  modelDrawerOpen: Ref<boolean>;
  modelResolveOpen: Ref<boolean>;
  modelActionBusy: Ref<boolean>;
  /** Why the last dismiss, retry, reopen, or remediation failed, on whichever issue; cleared when the next action starts. */
  actionFailure: Readonly<Ref<NamedFailure | undefined>>;
  /** Shared failure slot passed to sibling remediation actions so both write to one place. */
  failureSlot: IssueFailureSlot;
  /** {@link UseDataIssueDetailActionsReturn.actionFailure} when it is the selected issue's own. */
  selectedIssueFailure: ComputedRef<NamedFailure | undefined>;
  /** Why the last manual resolve failed, for the resolve dialog; cleared when it opens or resolves again. */
  resolveFailure: Readonly<Ref<DataIssueError | undefined>>;
  openDetail: (issue: DataIssue) => void;
  onDismiss: (id: number) => Promise<void>;
  onReopen: (id: number) => Promise<void>;
  onRetry: (id: number) => Promise<void>;
  onResolveRequest: () => void;
  onResolveConfirm: (note: string | undefined) => Promise<void>;
}

/**
 * Detail-drawer and per-issue action orchestration shared by the inbox panel and
 * the full page. Owns the selected issue, the drawer/resolve-dialog visibility,
 * a busy flag and the last failure; each successful action triggers the caller-supplied `reload`
 * so both the list and the badge summary refresh from a single place.
 * The selected issue is synchronized from `issues` after polling or an explicit refresh, and the
 * drawer closes when that moves the issue out of the open states.
 *
 * The returned refs use the `model` prefix because they are two-way bindings the
 * consumer drives via `v-model` / mutates, which the `composable-return-readonly`
 * lint rule treats as writable-by-convention.
 */
export function useDataIssueDetailActions(
  reload: () => Promise<void>,
  issues: MaybeRefOrGetter<DataIssue[]> = () => [],
): UseDataIssueDetailActionsReturn {
  const { t } = useI18n({ useScope: 'global' });
  const { dismiss, reopen, resolveManually, retry } = useDataIssues();
  const { issuesInvalidated, lastRemovedAssets } = storeToRefs(useDataIssuesInboxStore());

  const modelSelectedIssue = ref<DataIssue>();
  const modelDrawerOpen = shallowRef<boolean>(false);
  const modelResolveOpen = shallowRef<boolean>(false);
  const modelActionBusy = shallowRef<boolean>(false);
  const failureSlot = useIssueFailureSlot();
  const selectedIssueFailure = computed<NamedFailure | undefined>(() => {
    const selectedId = get(modelSelectedIssue)?.id;
    return selectedId !== undefined && get(failureSlot.failedIssueId) === selectedId
      ? get(failureSlot.failure)
      : undefined;
  });
  const resolveFailure = shallowRef<DataIssueError>();

  function openDetail(issue: DataIssue): void {
    set(modelSelectedIssue, issue);
    set(modelDrawerOpen, true);
  }

  /**
   * Runs one action on an issue, keeping its failure under `title`.
   *
   * @remarks
   * Stays busy through the reload, even when the user has selected another issue.
   */
  async function runAction(
    id: number,
    title: string,
    action: ResultAsync<DataIssue, DataIssueError>,
    onUpdated: (updated: DataIssue) => void,
  ): Promise<void> {
    set(modelActionBusy, true);
    failureSlot.clear();
    try {
      const result = await action;
      if (result.ok) {
        const selected = get(modelSelectedIssue);
        if (!selected || selected.id === id)
          onUpdated(result.value);
        await reload();
      }
      else {
        failureSlot.report(id, title, result.error);
      }
    }
    finally {
      set(modelActionBusy, false);
    }
  }

  /**
   * Hides the issue and stops its auto-remediation.
   *
   * @remarks
   * Runs at once: each Dismiss button asks beside itself before emitting.
   */
  async function onDismiss(id: number): Promise<void> {
    await runAction(id, t('data_issues.action.dismiss.error'), dismiss(id), () => {
      set(modelDrawerOpen, false);
    });
  }

  async function onReopen(id: number): Promise<void> {
    await runAction(id, t('data_issues.action.reopen.error'), reopen(id), (updated) => {
      set(modelSelectedIssue, updated);
    });
  }

  async function onRetry(id: number): Promise<void> {
    await runAction(id, t('data_issues.action.retry.error'), retry(id), (updated) => {
      set(modelSelectedIssue, updated);
    });
  }

  function onResolveRequest(): void {
    set(resolveFailure, undefined);
    set(modelResolveOpen, true);
  }

  async function onResolveConfirm(note: string | undefined): Promise<void> {
    const issue = get(modelSelectedIssue);
    if (!issue)
      return;
    set(modelActionBusy, true);
    set(resolveFailure, undefined);
    failureSlot.clear();
    try {
      const result = await resolveManually(issue.id, note);
      const stillSelected = get(modelSelectedIssue)?.id === issue.id;
      if (!result.ok) {
        if (stillSelected)
          set(resolveFailure, result.error);
        else
          failureSlot.report(issue.id, t('data_issues.action.resolve.error'), result.error);
        return;
      }
      if (stillSelected) {
        set(modelResolveOpen, false);
        set(modelDrawerOpen, false);
      }
      await reload();
    }
    finally {
      set(modelActionBusy, false);
    }
  }

  watch(issuesInvalidated, () => {
    const selectedAsset = get(modelSelectedIssue)?.asset;
    if (!selectedAsset || !get(lastRemovedAssets).includes(selectedAsset))
      return;

    set(modelResolveOpen, false);
    set(modelDrawerOpen, false);
    set(modelSelectedIssue, undefined);
  });

  watch(() => toValue(issues), (updatedIssues) => {
    const selected = get(modelSelectedIssue);
    if (!selected)
      return;

    const updated = updatedIssues.find(issue => issue.id === selected.id);
    if (!updated)
      return;

    set(modelSelectedIssue, updated);
    // Closes only on the way out: a resolved or dismissed issue opened on purpose stays open.
    if (NON_TERMINAL_STATES.includes(selected.state) && !NON_TERMINAL_STATES.includes(updated.state))
      set(modelDrawerOpen, false);
  });

  return {
    actionFailure: failureSlot.failure,
    failureSlot,
    modelActionBusy,
    modelDrawerOpen,
    modelResolveOpen,
    modelSelectedIssue,
    onDismiss,
    onReopen,
    onResolveConfirm,
    onResolveRequest,
    onRetry,
    openDetail,
    resolveFailure: shallowReadonly(resolveFailure),
    selectedIssueFailure,
  };
}
