import type { LocationQueryValue } from 'vue-router';
import type { ParamSource } from '@/modules/core/table/param-sources';
import { get, set } from '@vueuse/shared';
import { computed, type ComputedRef, type MaybeRefOrGetter, readonly, type Ref, shallowRef, toValue } from 'vue';
import { useI18n } from 'vue-i18n';
import { firstQueryValue, type LocationQuery } from '@/modules/core/table/route';
import { IssueState } from '@/modules/history/data-issues/constants';
import { DataIssuesPnlScopeKeys, type Filters } from '@/modules/history/data-issues/data-issue-filter-keys';
import { isManualOnlyFilter } from '@/modules/history/data-issues/data-issues-panel-utils';
import { formatUtcRangeLabel } from '@/modules/history/pnl/pnl-period';

export interface DataIssuesPnlScope {
  readonly fromTimestamp?: number;
  readonly toTimestamp?: number;
}

interface UseDataIssuesPnlScopeReturn {
  /** Active Realized PnL report scope synced with the URL, or `undefined` when unscoped. */
  readonly pnlScope: Readonly<Ref<DataIssuesPnlScope | undefined>>;
  /** `useServerTable` param source syncing PnL scope to both request payloads and URL query. */
  readonly pnlScopeParamSource: ParamSource;
  /** Localized UTC range label for the scoped PnL period, or `null` for all-time reports. */
  readonly pnlScopeRangeLabel: ComputedRef<string | null>;
  /** Synchronously clears the active PnL scope so table URL sync writes one atomic navigation. */
  readonly resetPnlScope: () => void;
}

function parseTimestampSeconds(value: LocationQueryValue | LocationQueryValue[] | undefined): number | undefined {
  const raw = firstQueryValue(value);
  if (!/^\d+$/.test(raw))
    return undefined;
  const parsed = Number(raw);
  return Number.isFinite(new Date(parsed * 1000).getTime()) ? parsed : undefined;
}

/** The report counts only open issues. An explicit terminal filter takes precedence. */
export function hasTerminalIssueFilter({ manualOnly, state }: Filters | LocationQuery): boolean {
  const states = Array.isArray(state) ? state : [state];
  return isManualOnlyFilter(manualOnly) || states.includes(IssueState.RESOLVED) || states.includes(IssueState.DISMISSED);
}

function parseScopeFromQuery(query: LocationQuery): DataIssuesPnlScope | undefined {
  if (firstQueryValue(query[DataIssuesPnlScopeKeys.SCOPE]) !== 'true' || hasTerminalIssueFilter(query))
    return undefined;

  const fromTimestamp = parseTimestampSeconds(query[DataIssuesPnlScopeKeys.START]);
  const toTimestamp = parseTimestampSeconds(query[DataIssuesPnlScopeKeys.END]);
  return {
    ...(fromTimestamp !== undefined ? { fromTimestamp } : {}),
    ...(toTimestamp !== undefined ? { toTimestamp } : {}),
  };
}

/**
 * Owns the Realized PnL report scope (`pnlReportScope`, `pnlFromTimestamp`, `pnlToTimestamp`)
 * as a `useServerTable` `ParamSource` (`to: 'both'`) so route sync, filters, and fetches never
 * race over separate `router.replace` / `router.push` calls.
 *
 * @param enabled - whether URL-backed PnL report scoping is active on the current surface
 */
export function useDataIssuesPnlScope(enabled: MaybeRefOrGetter<boolean>): UseDataIssuesPnlScopeReturn {
  const { locale } = useI18n({ useScope: 'global' });
  const scopeState = shallowRef<DataIssuesPnlScope | undefined>(undefined);

  const pnlScopeParams = computed<Record<string, unknown>>(() => {
    const scope = get(scopeState);
    if (!scope || !toValue(enabled))
      return {};

    return {
      [DataIssuesPnlScopeKeys.SCOPE]: true,
      ...(scope.fromTimestamp !== undefined ? { [DataIssuesPnlScopeKeys.START]: scope.fromTimestamp } : {}),
      ...(scope.toTimestamp !== undefined ? { [DataIssuesPnlScopeKeys.END]: scope.toTimestamp } : {}),
    };
  });

  const pnlScopeRangeLabel = computed<string | null>(() => {
    const scope = get(scopeState);
    if (!scope || !toValue(enabled))
      return null;

    return formatUtcRangeLabel(scope.fromTimestamp, scope.toTimestamp, get(locale));
  });

  function readFromQuery(query: LocationQuery): void {
    set(scopeState, toValue(enabled) ? parseScopeFromQuery(query) : undefined);
  }

  function resetPnlScope(): void {
    set(scopeState, undefined);
  }

  const pnlScopeParamSource: ParamSource = {
    fromQuery: readFromQuery,
    to: 'both',
    values: pnlScopeParams,
  };

  return {
    pnlScope: readonly(scopeState),
    pnlScopeParamSource,
    pnlScopeRangeLabel,
    resetPnlScope,
  };
}
