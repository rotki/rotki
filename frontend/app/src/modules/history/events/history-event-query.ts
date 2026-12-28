import type { ParamSource } from '@/modules/core/table/param-sources';
import type { DuplicateHandlingStatus } from '@/modules/history/events/action-types';
import type { HistoryEventsToggles } from '@/modules/history/events/dialog-types';
import type { HistoryEventRequestPayload } from '@/modules/history/events/request-types';
import { type HistoryEventEntryType, toSnakeCase, type Writeable } from '@rotki/common';
import { get, set } from '@vueuse/shared';
import { computed, type ComputedRef, type MaybeRefOrGetter, type Ref, toValue } from 'vue';
import { locationLabelQuery, type LocationQuery, RouterLocationLabelsSchema } from '@/modules/core/table/route';
import { OverlayMode, parseOverlayMode } from '@/modules/history/balances/use-accounting-overlay';
import { useEventActionPicker } from '@/modules/history/events/action-picker/use-event-action-picker';
import { isValidHistoryEventState } from '@/modules/history/events/mapping/use-history-event-state-mapping';

type Period = { fromTimestamp?: string; toTimestamp?: string } | { fromTimestamp?: number; toTimestamp?: number };

interface HistoryEventSourceDeps {
  asset: MaybeRefOrGetter<string | undefined>;
  duplicateHandlingStatusFromQuery: ComputedRef<DuplicateHandlingStatus | undefined>;
  entryTypes: MaybeRefOrGetter<HistoryEventEntryType[] | undefined>;
  eventTypes: MaybeRefOrGetter<string[]>;
  groupIdentifiersFromQuery: ComputedRef<string[] | undefined>;
  inclusiveEndSecond: Ref<boolean>;
  location: MaybeRefOrGetter<string | undefined>;
  /**
   * The selected action verb, written back from the route. It is not a wire filter itself: the
   * request source below expands it into `eventTypes`/`eventSubtypes`, while only the verb rides
   * the URL, which is what preserves whether the user picked an action or set the two fields
   * themselves.
   */
  action: Ref<string | undefined>;
  /** Written back from the route by the url source's `from`; feeds both a request and a url source. */
  locationLabels: Ref<string[]>;
  missingAcquisitionFromQuery: ComputedRef<string[] | undefined>;
  overlayMode: Ref<OverlayMode>;
  period: MaybeRefOrGetter<Period | undefined>;
  protocols: MaybeRefOrGetter<string[]>;
  route: { query: LocationQuery };
  shouldPreserveHighlights: Ref<boolean>;
  toggles: Ref<HistoryEventsToggles>;
  usedLocationLabels: ComputedRef<string[]>;
  validators: MaybeRefOrGetter<number[] | undefined>;
}

/**
 * Param sources for the history events table, in precedence order: `isDefault`
 * merges below the filter, everything else above it. Replaces the old defaultParams /
 * extraParams / requestParams / queryParamsOnly bags, which differed only in
 * destination and precedence.
 *
 * Lives apart from `useHistoryEventsFilters` only because it is bulky; it has no
 * independent lifecycle and is not meant to be reused.
 */
export function buildHistoryEventSources({
  action,
  asset,
  duplicateHandlingStatusFromQuery,
  entryTypes,
  eventTypes,
  groupIdentifiersFromQuery,
  inclusiveEndSecond,
  location,
  locationLabels,
  missingAcquisitionFromQuery,
  overlayMode,
  period,
  protocols,
  route,
  shouldPreserveHighlights,
  toggles,
  usedLocationLabels,
  validators,
}: HistoryEventSourceDeps): ParamSource[] {
  const { rows: actionRows } = useEventActionPicker();

  /**
   * The type and subtype keys one verb expands into. They replace the type and subtype filters
   * rather than narrowing them, which is why the two cannot be active beside a verb.
   *
   * A verb regularly names more than one type/subtype pair, so taking the first filters by a
   * fraction of what the verb means, and which one that is depends on the mapping's key order.
   *
   * The request cannot name pairs, only a list of types and a list of subtypes read as a cross
   * product. That is exact when the pairs form one, and otherwise matches slightly wide. Wide is the
   * right way to err: narrow hides events the user asked for, silently.
   */
  const resolveActionKeys = (verbKey: string): { eventTypes: string[]; eventSubtypes: string[] } | undefined => {
    const combinations = get(actionRows).find(row => row.verbKey === verbKey)?.combinations;
    if (!combinations || combinations.length === 0)
      return undefined;

    return {
      eventSubtypes: [...new Set(combinations.map(combination => combination.eventSubtype))],
      eventTypes: [...new Set(combinations.map(combination => combination.eventType))],
    };
  };

  return [
    {
      isDefault: true,
      to: 'request',
      values: computed<Record<string, unknown>>(() => {
        const types = toValue(entryTypes);
        if (types === undefined || !types)
          return {};

        return { entryTypes: { values: types || [] } };
      }),
    },
    {
      to: 'both',
      values: computed<Record<string, unknown>>(() => {
        const stateMarkers = get(toggles, 'stateMarkers');
        return {
          excludeIgnoredAssets: !get(toggles, 'showIgnoredAssets'),
          groupIdentifiers: get(groupIdentifiersFromQuery),
          ...(stateMarkers.length > 0 ? { stateMarkers } : {}),
        };
      }),
    },
    {
      skipEmpty: true,
      to: 'request',
      values: computed<Record<string, unknown>>(() => {
        const params: Writeable<Partial<HistoryEventRequestPayload>> = {
          aggregateByGroupIds: true,
          counterparties: toValue(protocols),
          eventTypes: toValue(eventTypes),
          identifiers: get(missingAcquisitionFromQuery),
        };

        const verb = get(action);
        const actionKeys = verb === undefined ? undefined : resolveActionKeys(verb);
        if (actionKeys) {
          params.eventTypes = actionKeys.eventTypes;
          params.eventSubtypes = actionKeys.eventSubtypes;
        }

        const accountsValue = get(usedLocationLabels);

        const assetVal = toValue(asset);
        if (assetVal !== undefined)
          params.asset = assetVal;

        const locationVal = toValue(location);
        if (locationVal !== undefined)
          params.location = toSnakeCase(locationVal);

        if (accountsValue.length > 0)
          params.locationLabels = accountsValue;

        const periodVal = toValue(period);
        if (periodVal !== undefined) {
          const { fromTimestamp, toTimestamp } = periodVal;
          params.fromTimestamp = fromTimestamp;
          params.toTimestamp = toTimestamp;
        }

        if (get(inclusiveEndSecond))
          params.inclusiveEndSecond = true;

        const validatorsVal = toValue(validators);
        if (validatorsVal)
          params.validatorIndices = validatorsVal.map(v => v.toString());

        return params;
      }),
    },
    {
      /** Reads back what the sources above write: location labels, state markers, overlay mode, whole-second cutoff. */
      fromQuery(query): void {
        applyHistoryEventRouteQuery(query, { action, inclusiveEndSecond, locationLabels, overlayMode, toggles });
      },
      // Preserved in the URL but never sent to the API.
      to: 'url',
      values: computed<Record<string, unknown>>(() => {
        const preserve = get(shouldPreserveHighlights);
        const {
          highlightedAccountingEvent,
          highlightedAssetMovement,
          highlightedInternalTxConflict,
          highlightedGroupIdentifier,
          highlightedIssueKind,
          highlightedNegativeBalanceEvent,
          highlightedPotentialMatch,
        } = get(route).query;

        const stateMarkersValue = get(toggles, 'stateMarkers');
        return {
          action: get(action),
          duplicateHandlingStatus: get(duplicateHandlingStatusFromQuery),
          groupIdentifiers: get(groupIdentifiersFromQuery)?.join(','),
          ...(preserve
            ? {
                highlightedAssetMovement,
                highlightedAccountingEvent,
                highlightedInternalTxConflict,
                highlightedGroupIdentifier,
                highlightedIssueKind,
                highlightedNegativeBalanceEvent,
                highlightedPotentialMatch,
              }
            : {}),
          ...(get(inclusiveEndSecond) ? { inclusiveEndSecond: 'true' } : {}),
          ...locationLabelQuery(get(usedLocationLabels)),
          missingAcquisitionIdentifier: get(missingAcquisitionFromQuery)?.join(','),
          // 'none' never lands in the URL, where it would be stripped as an empty value anyway.
          ...(get(overlayMode) === OverlayMode.NONE ? {} : { overlay: get(overlayMode) }),
          ...(stateMarkersValue.length > 0 ? { stateMarkers: stateMarkersValue.join(',') } : {}),
        };
      }),
    },
  ];
}

/**
 * The read direction of the same query binding the sources above write: pulls
 * locationLabels, state markers and the accounting-overlay mode back out of the
 * route. Kept beside `buildHistoryEventSources` so the two halves of each key stay
 * in one file rather than drifting apart across the options object.
 */
function applyHistoryEventRouteQuery(
  query: LocationQuery,
  target: {
    action: Ref<string | undefined>;
    inclusiveEndSecond: Ref<boolean>;
    locationLabels: Ref<string[]>;
    overlayMode: Ref<OverlayMode>;
    toggles: Ref<HistoryEventsToggles>;
  },
): void {
  const actionParam = query.action;
  set(target.action, typeof actionParam === 'string' && actionParam.length > 0 ? actionParam : undefined);

  set(target.inclusiveEndSecond, query.inclusiveEndSecond === 'true');

  const { locationLabels: parsed } = RouterLocationLabelsSchema.parse(query);
  set(target.locationLabels, !parsed || parsed.length === 0 ? [] : parsed);

  const stateMarkersParam = query.stateMarkers;
  set(target.toggles, {
    ...get(target.toggles),
    stateMarkers: stateMarkersParam && typeof stateMarkersParam === 'string'
      ? stateMarkersParam.split(',').filter(isValidHistoryEventState)
      : [],
  });

  set(target.overlayMode, parseOverlayMode(query.overlay));
}
