import type { RouteLocationRaw } from 'vue-router';
import type { DataIssue } from '@/modules/history/data-issues/schemas';
import type { DataIssueError } from '@/modules/history/data-issues/types';
import type { EventPriceUpdatePayload } from '@/modules/history/events/prices/use-event-price-update-trigger';
import type { GroupEventData, StandaloneEventData } from '@/modules/history/management/forms/form-types';
import type { NamedFailure } from '@/modules/shell/components/named-failure';
import { startPromise } from '@shared/utils';
import { get, set } from '@vueuse/shared';
import { computed, type ComputedRef, type MaybeRefOrGetter, type Ref, shallowRef, toValue, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { isRequestCancellation } from '@/modules/core/api/request-queue/is-request-cancellation';
import { useDataIssuesApi } from '@/modules/history/data-issues/api/use-data-issues-api';
import { NON_TERMINAL_STATES } from '@/modules/history/data-issues/constants';
import { useDataIssueDetailActions } from '@/modules/history/data-issues/use-data-issue-detail-actions';
import { type InlineRemediationAction, type RemediationRequest, useDataIssueRemediationActions } from '@/modules/history/data-issues/use-data-issue-remediation-actions';

export interface UseDataIssueSurfaceActionsReturn {
  /** Which inline remediation action is currently running for the open selected issue. */
  activeRemediationAction: ComputedRef<InlineRemediationAction | undefined>;
  /** Why the last dismiss, retry, reopen, or remediation failed, on whichever issue. */
  combinedActionFailure: Readonly<Ref<NamedFailure | undefined>>;
  /** Whether any detail or inline remediation action is running for the open detail surface. */
  detailBusy: ComputedRef<boolean>;
  /** Failure scoped to the currently selected issue. */
  detailFailure: ComputedRef<NamedFailure | undefined>;
  modelActionBusy: Ref<boolean>;
  modelDrawerOpen: Ref<boolean>;
  modelEventForm: Ref<GroupEventData | StandaloneEventData | undefined>;
  modelMatchingOpen: Ref<boolean>;
  modelPriceUpdate: Ref<EventPriceUpdatePayload | undefined>;
  modelResolveOpen: Ref<boolean>;
  modelSelectedIssue: Ref<DataIssue | undefined>;
  modelSubModalOpen: Ref<boolean>;
  onDismiss: (id: number) => Promise<void>;
  onReopen: (id: number) => Promise<void>;
  onResolveConfirm: (note: string | undefined) => Promise<void>;
  onResolveRequest: () => void;
  onRetry: (id: number) => Promise<void>;
  openDetail: (issue: DataIssue) => void;
  /** Opens another issue (such as an upstream negative balance or first shortfall) in the drawer. */
  openRelatedIssue: (issueId: number, sourceId?: number) => Promise<void>;
  /** The source row or previous drawer issue, if any. */
  previousIssueId: ComputedRef<number | undefined>;
  remediationModalOpen: ComputedRef<boolean>;
  resolveFailure: Readonly<Ref<DataIssueError | undefined>>;
  returnToPreviousIssue: () => Promise<void>;
  runRemediation: (request: RemediationRequest) => Promise<void>;
  /** Which inline remediation action last succeeded on the open selected issue. */
  succeededRemediationAction: ComputedRef<InlineRemediationAction | undefined>;
}

/**
 * Coordinates the detail-drawer actions and inline remediation actions for a data-issues surface
 * (full page or pinned panel), keeping selected-issue state, failure scoping, and navigation in sync.
 */
export function useDataIssueSurfaceActions(
  reload: () => Promise<void>,
  issues: MaybeRefOrGetter<DataIssue[]>,
  navigate: (target: RouteLocationRaw) => Promise<void>,
): UseDataIssueSurfaceActionsReturn {
  const { t } = useI18n({ useScope: 'global' });
  const { getIssue } = useDataIssuesApi();

  const {
    actionFailure,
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
    resolveFailure,
    selectedIssueFailure,
  } = useDataIssueDetailActions(reload, issues);

  const history = shallowRef<number[]>([]);
  const previousIssueId = computed<number | undefined>(() => get(history).at(-1));
  const openingRelated = shallowRef<boolean>(false);
  let generation = 0;

  function resetNavigation(): void {
    generation++;
    set(openingRelated, false);
    set(history, []);
  }

  watch(modelDrawerOpen, (open) => {
    if (!open)
      resetNavigation();
  }, { flush: 'sync' });

  function closeDetail(): void {
    set(modelDrawerOpen, false);
    set(modelSelectedIssue, undefined);
  }

  function openDetailFresh(issue: DataIssue): void {
    resetNavigation();
    openDetail(issue);
  }

  async function fetchTarget(issueId: number, source: DataIssue | undefined, back: boolean, request: number): Promise<DataIssue | undefined> {
    if (!back) {
      const cached = toValue(issues).find(item => item.id === issueId);
      if (cached)
        return cached;
    }

    set(openingRelated, true);
    const result = await getIssue(issueId);
    if (request !== generation)
      return undefined;

    set(openingRelated, false);
    if (result.ok)
      return result.value;

    if (back && result.error.type === 'not-found')
      set(history, get(history).slice(0, -1));
    if (!isRequestCancellation(result.error.cause))
      failureSlot.report(source?.id ?? issueId, t('data_issues.detail.open_related_error', { id: issueId }), result.error);
    return undefined;
  }

  async function navigateIssue(issueId: number, back: boolean, sourceId?: number): Promise<void> {
    const current = get(modelDrawerOpen) ? get(modelSelectedIssue) : undefined;
    const request = ++generation;
    set(openingRelated, false);
    if (current?.id === issueId)
      return;

    const target = await fetchTarget(issueId, current, back, request);
    if (!target || request !== generation)
      return;

    if (back)
      set(history, get(history).slice(0, -1));
    else if (sourceId !== undefined)
      set(history, [sourceId]);
    else if (current)
      set(history, [...get(history), current.id]);
    openDetail(target);
  }

  async function returnToPreviousIssue(): Promise<void> {
    const id = get(previousIssueId);
    if (id !== undefined)
      await navigateIssue(id, true);
  }

  /**
   * Keeps PnL-scoped price impact when a single-issue read or mutation returns the unscoped issue.
   */
  function withPreservedImpact(updated: DataIssue): DataIssue {
    const current = get(modelSelectedIssue);
    if (
      current?.id === updated.id
      && current.missingPriceImpact !== undefined
      && updated.missingPriceImpact === undefined
    ) {
      return { ...updated, missingPriceImpact: current.missingPriceImpact };
    }
    return updated;
  }

  /**
   * Re-reads the selected issue and shows it, closing the drawer once it is resolved, dismissed or gone.
   *
   * @remarks
   * A read that fails for another reason is named in the drawer, so it never keeps showing an
   * issue it could not confirm without saying so. A cancellation says nothing about the issue.
   */
  async function refreshSelectedIssue(issueId: number): Promise<void> {
    if (get(modelSelectedIssue)?.id !== issueId)
      return;
    const result = await getIssue(issueId);
    if (get(modelSelectedIssue)?.id !== issueId)
      return;
    if (!result.ok) {
      if (result.error.type === 'not-found')
        closeDetail();
      else if (!isRequestCancellation(result.error.cause))
        failureSlot.report(issueId, t('data_issues.detail.refresh_error'), result.error);
      return;
    }
    set(modelSelectedIssue, withPreservedImpact(result.value));
    if (!NON_TERMINAL_STATES.includes(result.value.state))
      set(modelDrawerOpen, false);
  }

  const {
    activeRequest,
    busy: remediationBusy,
    clearSucceeded,
    hasModalOpen: remediationModalOpen,
    modelEventForm,
    modelMatchingOpen,
    modelPriceUpdate,
    modelSubModalOpen,
    runRemediation,
    succeededRequest,
  } = useDataIssueRemediationActions(reload, {
    failureSlot,
    onIssueChanged: refreshSelectedIssue,
    onIssueResolved: (updated) => {
      if (get(modelSelectedIssue)?.id !== updated.id)
        return;
      set(modelSelectedIssue, withPreservedImpact(updated));
      set(modelDrawerOpen, false);
    },
    onIssueUpdated: (updated) => {
      if (get(modelSelectedIssue)?.id === updated.id)
        set(modelSelectedIssue, withPreservedImpact(updated));
    },
    onNavigate: async (target) => {
      set(modelDrawerOpen, false);
      await navigate(target);
    },
  });

  const activeRemediationAction = computed<InlineRemediationAction | undefined>(() => {
    const current = get(activeRequest);
    const selectedId = get(modelSelectedIssue)?.id;
    return current && selectedId !== undefined && current.issue.id === selectedId
      ? current.action
      : undefined;
  });

  const succeededRemediationAction = computed<InlineRemediationAction | undefined>(() => {
    const succeeded = get(succeededRequest);
    const selectedId = get(modelSelectedIssue)?.id;
    return succeeded && selectedId !== undefined && succeeded.issue.id === selectedId
      ? succeeded.action
      : undefined;
  });

  const detailBusy = computed<boolean>(() => get(modelActionBusy) || get(remediationBusy) || get(openingRelated));

  /**
   * Reads the open issue on its own when a reloaded list no longer carries it.
   *
   * @remarks
   * Some actions (ignoring or unignoring an asset, ignoring a group) only resolve an issue when the
   * next cost basis run finishes, long after the action itself, and the resolved issue drops out of
   * the default filter. A row still in the list updates the drawer through the detail actions. An
   * action in flight refreshes the drawer itself, and a terminal issue the user opened on purpose
   * is left alone.
   */
  watch((): DataIssue[] => toValue(issues), (updatedIssues) => {
    const selected = get(modelSelectedIssue);
    if (!selected || !get(modelDrawerOpen) || get(detailBusy) || !NON_TERMINAL_STATES.includes(selected.state))
      return;
    if (!updatedIssues.some(issue => issue.id === selected.id))
      startPromise(refreshSelectedIssue(selected.id));
  });

  watch(
    [modelDrawerOpen, (): number | undefined => get(modelSelectedIssue)?.id],
    ([open, selectedId], [wasOpen, previousId]) => {
      if ((wasOpen && !open) || (previousId !== undefined && selectedId !== previousId)) {
        failureSlot.clear();
        clearSucceeded();
      }
    },
  );

  return {
    activeRemediationAction,
    combinedActionFailure: actionFailure,
    detailBusy,
    detailFailure: selectedIssueFailure,
    modelActionBusy,
    modelDrawerOpen,
    modelEventForm,
    modelMatchingOpen,
    modelPriceUpdate,
    modelResolveOpen,
    modelSelectedIssue,
    modelSubModalOpen,
    onDismiss,
    onReopen,
    onResolveConfirm,
    onResolveRequest,
    onRetry,
    openDetail: openDetailFresh,
    openRelatedIssue: async (issueId, sourceId) => navigateIssue(issueId, false, sourceId),
    previousIssueId,
    remediationModalOpen,
    resolveFailure,
    returnToPreviousIssue,
    runRemediation,
    succeededRemediationAction,
  };
}
