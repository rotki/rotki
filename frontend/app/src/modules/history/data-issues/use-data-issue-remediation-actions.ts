import type { ActionStatus } from '@/modules/core/common/action';
import type { EventPriceUpdatePayload } from '@/modules/history/events/prices/use-event-price-update-trigger';
import type { GroupEventData, StandaloneEventData } from '@/modules/history/management/forms/form-types';
import type { NamedFailure } from '@/modules/shell/components/named-failure';
import { get, set } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { computed, type ComputedRef, ref, type Ref, shallowReadonly, shallowRef } from 'vue';
import { useI18n } from 'vue-i18n';
import { type RouteLocationRaw, useRouter } from 'vue-router';
import { useIgnoredAssetOperations } from '@/modules/assets/use-ignored-asset-operations';
import { useAssetMovementMatchingApi } from '@/modules/history/api/events/use-asset-movement-matching-api';
import { useHistoryIgnoringApi } from '@/modules/history/api/use-history-ignoring-api';
import {
  type DataIssue,
  IncompleteSwapPayload,
  MissingPricePayload,
  UnmatchedExchangeTransferPayload,
} from '@/modules/history/data-issues/schemas';
import { issueGroupIdentifier, relatedEventRoute } from '@/modules/history/data-issues/transforms';
import { type IssueFailureSlot, useIssueFailureSlot } from '@/modules/history/data-issues/use-data-issue-detail-actions';
import { useDataIssues } from '@/modules/history/data-issues/use-data-issues';
import { useDataIssuesInboxStore } from '@/modules/history/data-issues/use-data-issues-inbox-store';
import { useAssetMovementMatchingAccess } from '@/modules/history/data-issues/use-issue-retry-state';

export type InlineRemediationAction =
  | 'add_acquisition'
  | 'auto_match_exchange_transfer'
  | 'confirm_zero_basis'
  | 'dismiss_as_standalone'
  | 'edit_event'
  | 'ignore_asset'
  | 'ignore_group'
  | 'match_transfer'
  | 'resolve_as_external'
  | 'set_manual_price'
  | 'unignore_asset';

export interface RemediationRequest {
  readonly action: InlineRemediationAction;
  readonly issue: DataIssue;
}

export interface UseDataIssueRemediationActionsOptions {
  /** Shared failure slot owned by a host detail surface, avoiding dual failure state. */
  readonly failureSlot?: IssueFailureSlot;
  /** Called with the issue id when an external/asset/group action mutates it without returning a `DataIssue`. */
  readonly onIssueChanged?: (issueId: number) => Promise<void> | void;
  /** Called with the updated issue when an inline remediation mutates it without closing it (e.g. auto-match retry). */
  readonly onIssueUpdated?: (issue: DataIssue) => void;
  /** Called with the resolved issue when an inline disposition resolves it (confirm zero basis, process standalone). */
  readonly onIssueResolved?: (issue: DataIssue) => void;
  /** Called instead of `router.push` when `edit_event` navigates, so callers can close a drawer or highlight the event. */
  readonly onNavigate?: (target: RouteLocationRaw) => Promise<void> | void;
}

interface UseDataIssueRemediationActionsReturn {
  actionFailure: Readonly<Ref<NamedFailure | undefined>>;
  /** The currently running inline remediation request, so only the clicked button shows a spinner. */
  activeRequest: Readonly<Ref<RemediationRequest | undefined>>;
  busy: ComputedRef<boolean>;
  /** Drops the last success, for a host whose surface closed. */
  clearSucceeded: () => void;
  hasModalOpen: ComputedRef<boolean>;
  modelEventForm: Ref<GroupEventData | StandaloneEventData | undefined>;
  modelMatchingOpen: Ref<boolean>;
  modelPriceUpdate: Ref<EventPriceUpdatePayload | undefined>;
  modelSubModalOpen: Ref<boolean>;
  runRemediation: (request: RemediationRequest) => Promise<void>;
  /** The last inline remediation that succeeded, said beside its buttons until the next one starts. */
  succeededRequest: Readonly<Ref<RemediationRequest | undefined>>;
}

type RemediationOutcome = { readonly ok: true } | { readonly ok: false; readonly error: unknown };

function fromActionStatus(outcome: ActionStatus): RemediationOutcome {
  return outcome.success ? { ok: true } : { error: outcome.message ?? '', ok: false };
}

function excludedSwapAssets(issue: DataIssue): string[] {
  const parsed = IncompleteSwapPayload.safeParse(issue.payload);
  if (parsed.success && parsed.data.excludedAssets.length > 0)
    return parsed.data.excludedAssets;
  return issue.asset ? [issue.asset] : [];
}

function unmatchedTransferEventId(issue: DataIssue): number | undefined {
  if (issue.eventIdentifier !== null)
    return issue.eventIdentifier;
  const parsed = UnmatchedExchangeTransferPayload.safeParse(issue.payload);
  return parsed.success ? parsed.data.eventIdentifier : undefined;
}

/**
 * Runs inline remediation actions for PnL data issues, reusing existing modals (price update,
 * history event form, asset-movement matching) and APIs (ignore asset/group, manual confirmation,
 * external transfer resolution, auto-remediation retry).
 */
export function useDataIssueRemediationActions(
  reload: () => Promise<void>,
  options: UseDataIssueRemediationActionsOptions = {},
): UseDataIssueRemediationActionsReturn {
  const { t } = useI18n({ useScope: 'global' });
  const router = useRouter();
  const { resolveManually, retry } = useDataIssues();
  const { ignoreAsset, unignoreAsset } = useIgnoredAssetOperations();
  const { ignoreActions } = useHistoryIgnoringApi();
  const { matchAssetMovements } = useAssetMovementMatchingApi();
  const { allowed: matchingAllowed } = useAssetMovementMatchingAccess();
  const inboxStore = useDataIssuesInboxStore();
  const { issuesInvalidated } = storeToRefs(inboxStore);

  const activeRequest = shallowRef<RemediationRequest>();
  const succeededRequest = shallowRef<RemediationRequest>();
  const busy = computed<boolean>(() => get(activeRequest) !== undefined);
  const modelPriceUpdate = ref<EventPriceUpdatePayload>();
  const modelEventForm = ref<GroupEventData | StandaloneEventData>();
  const modelMatchingOpen = shallowRef<boolean>(false);
  const modelSubModalOpen = shallowRef<boolean>(false);
  const failureSlot = options.failureSlot ?? useIssueFailureSlot();

  const hasModalOpen = computed<boolean>(
    () => get(modelPriceUpdate) !== undefined
      || get(modelEventForm) !== undefined
      || get(modelMatchingOpen)
      || get(modelSubModalOpen),
  );

  function clearSucceeded(): void {
    set(succeededRequest, undefined);
  }

  /**
   * Runs one remediation, keeping its failure on the issue and its success beside its buttons.
   *
   * @remarks
   * Some of these only clear the issue on the next cost basis run, so the issue stays put with the
   * same buttons. Saying it worked where the user clicked is what tells them nothing is left to do.
   */
  async function withBusy(
    request: RemediationRequest,
    errorTitle: string,
    work: () => Promise<RemediationOutcome>,
  ): Promise<void> {
    set(activeRequest, request);
    const invalidatedBefore = get(issuesInvalidated);
    try {
      const outcome = await work();
      if (!outcome.ok) {
        failureSlot.report(request.issue.id, errorTitle, outcome.error);
        return;
      }
      set(succeededRequest, request);
      // Skip a second reload when the underlying operation already notified active auto-reload listeners.
      if (get(issuesInvalidated) === invalidatedBefore || !inboxStore.hasActiveReloadListeners)
        await reload();
    }
    catch (error: unknown) {
      failureSlot.report(request.issue.id, errorTitle, error);
    }
    finally {
      set(activeRequest, undefined);
    }
  }

  async function runDisposition(
    request: RemediationRequest,
    disposition: string,
    errorTitle: string,
  ): Promise<void> {
    await withBusy(request, errorTitle, async () => {
      const result = await resolveManually(request.issue.id, undefined, disposition);
      if (result.ok)
        options.onIssueResolved?.(result.value);
      return result;
    });
  }

  const handlers: Record<InlineRemediationAction, (request: RemediationRequest) => Promise<void>> = {
    add_acquisition: async () => {
      set(modelEventForm, { nextSequenceId: '0', type: 'add' });
    },
    auto_match_exchange_transfer: async (request) => {
      if (!get(matchingAllowed))
        return;
      await withBusy(
        request,
        t('data_issues.action.retry.error'),
        async () => {
          const result = await retry(request.issue.id);
          if (result.ok)
            options.onIssueUpdated?.(result.value);
          return result;
        },
      );
    },
    confirm_zero_basis: async (request) => {
      await runDisposition(
        request,
        'confirm_zero_basis',
        t('data_issues.inline_actions.error.confirm_zero_basis'),
      );
    },
    dismiss_as_standalone: async (request) => {
      await runDisposition(
        request,
        'dismiss_as_standalone',
        t('data_issues.inline_actions.error.dismiss_as_standalone'),
      );
    },
    edit_event: async ({ issue }) => {
      const link = relatedEventRoute(issue);
      if (!link)
        return;
      if (options.onNavigate) {
        await options.onNavigate(link);
        return;
      }
      await router.push(link);
    },
    ignore_asset: async (request) => {
      const asset = request.issue.asset;
      if (!asset)
        return;
      await withBusy(
        request,
        t('data_issues.inline_actions.error.ignore_asset'),
        async () => {
          const outcome = fromActionStatus(await ignoreAsset(asset));
          if (outcome.ok)
            await options.onIssueChanged?.(request.issue.id);
          return outcome;
        },
      );
    },
    ignore_group: async (request) => {
      const groupId = issueGroupIdentifier(request.issue);
      if (!groupId)
        return;
      await withBusy(
        request,
        t('data_issues.inline_actions.error.ignore_group'),
        async () => {
          await ignoreActions({ data: [groupId] });
          await options.onIssueChanged?.(request.issue.id);
          return { ok: true };
        },
      );
    },
    match_transfer: async () => {
      if (!get(matchingAllowed))
        return;
      set(modelMatchingOpen, true);
    },
    resolve_as_external: async (request) => {
      if (!get(matchingAllowed))
        return;
      const eventId = unmatchedTransferEventId(request.issue);
      if (eventId === undefined)
        return;
      await withBusy(
        request,
        t('data_issues.inline_actions.error.resolve_as_external'),
        async () => {
          await matchAssetMovements(eventId, undefined, true);
          await options.onIssueChanged?.(request.issue.id);
          return { ok: true };
        },
      );
    },
    set_manual_price: async ({ issue }) => {
      const asset = issue.priceAsset ?? issue.asset;
      if (!asset)
        return;
      const price = MissingPricePayload.safeParse(issue.payload);
      set(modelPriceUpdate, {
        asset,
        preferManual: true,
        timestamp: issue.tsEnd || issue.tsStart,
        ...(price.success && price.data.toAsset ? { toAsset: price.data.toAsset } : {}),
      });
    },
    unignore_asset: async (request) => {
      const assets = excludedSwapAssets(request.issue);
      if (assets.length === 0)
        return;
      await withBusy(
        request,
        t('data_issues.inline_actions.error.unignore_asset'),
        async () => {
          const outcome = fromActionStatus(await unignoreAsset(assets));
          if (outcome.ok)
            await options.onIssueChanged?.(request.issue.id);
          return outcome;
        },
      );
    },
  };

  async function runRemediation(request: RemediationRequest): Promise<void> {
    failureSlot.clear();
    clearSucceeded();
    await handlers[request.action](request);
  }

  return {
    actionFailure: failureSlot.failure,
    activeRequest: shallowReadonly(activeRequest),
    busy,
    clearSucceeded,
    hasModalOpen,
    modelEventForm,
    modelMatchingOpen,
    modelPriceUpdate,
    modelSubModalOpen,
    runRemediation,
    succeededRequest: shallowReadonly(succeededRequest),
  };
}
