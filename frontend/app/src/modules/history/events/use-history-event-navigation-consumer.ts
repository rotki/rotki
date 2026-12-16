import type { TablePaginationData } from '@rotki/ui-library';
import type { HistoryEventRequestPayload } from '@/modules/history/events/request-types';
import { until, watchImmediate } from '@vueuse/core';
import { get } from '@vueuse/shared';
import { type ComputedRef, type MaybeRefOrGetter, nextTick, type Ref, toRef } from 'vue';
import { useI18n } from 'vue-i18n';
import { type LocationQueryRaw, useRoute, useRouter } from 'vue-router';
import { getErrorMessage } from '@/modules/core/common/logging/error-handling';
import { useNotifications } from '@/modules/core/notifications/use-notifications';
import { useHistoryEventsApi } from '@/modules/history/api/events/use-history-events-api';
import { OverlayMode, parseOverlayMode } from '@/modules/history/balances/use-accounting-overlay';
import { highlightedIssueKindQuery } from '@/modules/history/data-issues/transforms';
import {
  HIGHLIGHT_LOADING_START_TIMEOUT,
  HighlightTargetTypes,
  type HistoryEventNavigationRequest,
  useHistoryEventNavigation,
} from '@/modules/history/events/use-history-event-navigation';

const historyEventsName = '/history/events/';

/**
 * Whether a navigation request names a specific event to highlight.
 *
 * @remarks
 * A request that names none carries only its target group, and the group itself is then
 * highlighted instead. Every highlight the query can carry has to be listed here: one left out
 * makes its request look group-only and adds a second, conflicting highlight to the route.
 */
export function hasEventHighlight(request: HistoryEventNavigationRequest): boolean {
  return [
    request.highlightedAssetMovement,
    request.highlightedAccountingEvent,
    request.highlightedPotentialMatch,
    request.highlightedNegativeBalanceEvent,
    request.highlightedInternalTxConflict,
  ].some(Boolean);
}

/**
 * Sets up watchers that consume pending navigation requests.
 * Should be called once from HistoryEventsView to handle navigation
 * from any producer (e.g., MatchAssetMovementsPinned, external packages).
 *
 * Supports two input channels:
 * 1. Composable-based: internal components call requestNavigation() directly
 * 2. Route-based: components and external packages push routes with targetGroupIdentifier + highlight query params (e.g., highlightedNegativeBalanceEvent)
 */
export function useHistoryEventNavigationConsumer(
  pagination: ComputedRef<TablePaginationData>,
  requestPayload?: ComputedRef<HistoryEventRequestPayload>,
  groupLoading?: MaybeRefOrGetter<boolean>,
): void {
  const { t } = useI18n({ useScope: 'global' });
  const router = useRouter();
  const route = useRoute();
  const { getHistoryEventGroupPosition } = useHistoryEventsApi();
  const {
    consumeNavigation,
    pendingNavigation,
    requestNavigation,
    setHighlightTarget,
  } =
    useHistoryEventNavigation();
  const { notifyError } = useNotifications();

  watchImmediate(route, ({ query }) => {
    const { targetGroupIdentifier, highlightedAccountingEvent, highlightedIssueKind, highlightedNegativeBalanceEvent, asset, overlay } = query;
    if (!targetGroupIdentifier)
      return;

    if (highlightedAccountingEvent) {
      setHighlightTarget(HighlightTargetTypes.ACCOUNTING_EVENT, {
        groupIdentifier: targetGroupIdentifier.toString(),
        identifier: Number(highlightedAccountingEvent),
      });
    }
    if (highlightedNegativeBalanceEvent) {
      setHighlightTarget(HighlightTargetTypes.NEGATIVE_BALANCE, {
        groupIdentifier: targetGroupIdentifier.toString(),
        identifier: Number(highlightedNegativeBalanceEvent),
      });
    }
    const overlayMode = parseOverlayMode(overlay);
    requestNavigation({
      assetFilter: typeof asset === 'string' ? asset : undefined,
      ...(highlightedAccountingEvent ? { highlightedAccountingEvent: Number(highlightedAccountingEvent) } : {}),
      ...(highlightedNegativeBalanceEvent ? { highlightedNegativeBalanceEvent: Number(highlightedNegativeBalanceEvent) } : {}),
      ...(typeof highlightedIssueKind === 'string' ? { highlightedIssueKind } : {}),
      ...(overlayMode === OverlayMode.NONE ? {} : { overlay: overlayMode }),
      targetGroupIdentifier: targetGroupIdentifier.toString(),
    });
  });

  /**
   * Clear all highlight query params from the current route.
   */
  async function clearHighlightsFromRoute(): Promise<void> {
    const {
      highlightedAccountingEvent,
      highlightedAssetMovement,
      highlightedInternalTxConflict,
      highlightedGroupIdentifier,
      highlightedIssueKind,
      highlightedNegativeBalanceEvent,
      highlightedPotentialMatch,
      targetGroupIdentifier,
      ...remainingQuery
    } = get(route).query;
    if (
      highlightedAccountingEvent ||
      highlightedAssetMovement ||
      highlightedInternalTxConflict ||
      highlightedGroupIdentifier ||
      highlightedPotentialMatch ||
      highlightedNegativeBalanceEvent ||
      targetGroupIdentifier
    ) {
      await router.replace({ query: remainingQuery });
    }
  }

  /**
   * Build highlight query params from a navigation request.
   *
   * @remarks
   * A request that names no event falls back to highlighting the whole group, so landing on the
   * page still points at what the navigation was for.
   */
  function buildHighlightQuery(
    request: HistoryEventNavigationRequest,
    page: number,
  ): Record<string, string> {
    const query: Record<string, string> = { ...highlightedIssueKindQuery(request.highlightedIssueKind), page: page.toString() };

    if (request.highlightedAssetMovement)
      query.highlightedAssetMovement = request.highlightedAssetMovement.toString();

    if (request.highlightedAccountingEvent)
      query.highlightedAccountingEvent = request.highlightedAccountingEvent.toString();

    if (request.highlightedPotentialMatch)
      query.highlightedPotentialMatch = request.highlightedPotentialMatch.toString();

    if (request.highlightedNegativeBalanceEvent)
      query.highlightedNegativeBalanceEvent = request.highlightedNegativeBalanceEvent.toString();

    if (request.highlightedInternalTxConflict)
      query.highlightedInternalTxConflict = request.highlightedInternalTxConflict;

    if (!hasEventHighlight(request))
      query.highlightedGroupIdentifier = request.targetGroupIdentifier;

    if (request.assetFilter)
      query.asset = request.assetFilter;

    if (request.overlay && request.overlay !== OverlayMode.NONE)
      query.overlay = request.overlay;

    return query;
  }

  /**
   * Resolve the target group's position within the (possibly asset-filtered)
   * view, so the computed page matches the filter applied on arrival.
   */
  async function resolveGroupPosition(request: HistoryEventNavigationRequest): Promise<number> {
    const basePayload = request.preserveFilters && requestPayload ? get(requestPayload) : undefined;
    const filterPayload = request.assetFilter
      ? { ...basePayload, asset: request.assetFilter }
      : basePayload;
    return getHistoryEventGroupPosition(request.targetGroupIdentifier, filterPayload);
  }

  /**
   * Pop the next fallback request, carrying any remaining fallbacks forward.
   * Returns undefined when none are left.
   */
  function selectNextRequest(request: HistoryEventNavigationRequest): HistoryEventNavigationRequest | undefined {
    if (!request.fallbacks?.length)
      return undefined;

    const [next, ...remaining]: HistoryEventNavigationRequest[] = request.fallbacks;
    return { ...next, fallbacks: remaining.length > 0 ? remaining : undefined };
  }

  /**
   * Wait for the pagination system's loading cycle to complete. The loading may
   * not have started yet (fetchDebounce), so wait for it to start first.
   */
  async function waitForFilterLoad(loading: Ref<boolean>): Promise<void> {
    if (!get(loading)) {
      await until(loading).toBe(true, {
        timeout: HIGHLIGHT_LOADING_START_TIMEOUT,
        throwOnTimeout: false,
      });
    }
    if (get(loading)) {
      await until(loading).toBe(false);
    }
  }

  /**
   * Navigate to the highlight route, replacing a deep-link entry rather than stacking on it.
   *
   * @remarks
   * A route that still carries `targetGroupIdentifier` is an unresolved deep link, and the
   * highlight route is its normalized form. Pushing would leave the raw link behind it in the
   * history, so Back would land on that link, resolve it again and push it again, trapping the
   * user on the page. Navigation started from the page itself has no target in its route, so it
   * still gets an entry of its own.
   */
  async function navigateToHighlight(query: LocationQueryRaw): Promise<void> {
    if (get(route).query.targetGroupIdentifier)
      await router.replace({ force: true, name: historyEventsName, query });
    else
      await router.push({ force: true, name: historyEventsName, query });
  }

  /**
   * Navigate to the highlight route for a resolved position.
   *
   * @remarks
   * Asset-filter navigation replaces the current filters to match the position lookup, then
   * keeps navigation active until that route's refetch settles. Otherwise the filter-change
   * watcher can clear the highlight after navigation has already been consumed.
   * Filter-preserving navigation waits for the existing refetch before adding its highlight.
   * Returns false when the request became stale while waiting.
   */
  async function pushHighlight(
    request: HistoryEventNavigationRequest,
    activeRequest: HistoryEventNavigationRequest,
    highlightQuery: Record<string, string>,
  ): Promise<boolean> {
    if (request.assetFilter && !request.preserveFilters) {
      await navigateToHighlight({ limit: get(pagination).limit.toString(), ...highlightQuery });
      await nextTick();
      if (groupLoading)
        await waitForFilterLoad(toRef(groupLoading));
      return get(pendingNavigation) === activeRequest;
    }

    if (request.preserveFilters && groupLoading) {
      // until() needs a real ref, so normalize the widened input once.
      await waitForFilterLoad(toRef(groupLoading));

      // Check if this request is still current after waiting
      if (get(pendingNavigation) !== activeRequest)
        return false;

      const { targetGroupIdentifier, ...query } = get(route).query;
      await navigateToHighlight({ ...query, ...highlightQuery });
      return true;
    }

    await navigateToHighlight({ limit: get(pagination).limit.toString(), ...highlightQuery });
    return true;
  }

  // Watch for composable-based navigation requests
  watchImmediate(pendingNavigation, async (request) => {
    if (!request)
      return;

    let currentRequest: HistoryEventNavigationRequest | undefined = request;

    try {
      while (currentRequest) {
        const position = await resolveGroupPosition(currentRequest);

        // Check if this request is still current after the await
        if (get(pendingNavigation) !== request)
          return;

        if (position < 0) {
          // Target not in filtered results, try the next fallback
          const next = selectNextRequest(currentRequest);
          if (next) {
            currentRequest = next;
            continue;
          }
          // No fallbacks left, clear highlights
          await clearHighlightsFromRoute();
          break;
        }

        const page = Math.floor(position / get(pagination).limit) + 1;
        const stillCurrent = await pushHighlight(currentRequest, request, buildHighlightQuery(currentRequest, page));
        if (!stillCurrent)
          return;
        break;
      }
    }
    catch (error: unknown) {
      // Only show notification for user-initiated navigation, not filter-change re-navigation
      if (!request.preserveFilters) {
        notifyError(t('asset_movement_matching.dialog.show_in_events'), getErrorMessage(error));
      }
    }
    finally {
      if (get(pendingNavigation) === request)
        consumeNavigation();
    }
  });
}
