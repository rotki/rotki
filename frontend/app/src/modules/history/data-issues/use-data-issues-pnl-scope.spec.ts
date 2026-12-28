import { withSetup } from '@test/utils/with-setup';
import { get } from '@vueuse/shared';
import { describe, expect, it } from 'vitest';
import { toValue } from 'vue';
import { DataIssuesPnlScopeKeys } from '@/modules/history/data-issues/data-issue-filter-keys';
import { useDataIssuesPnlScope } from '@/modules/history/data-issues/use-data-issues-pnl-scope';
import { formatUtcRangeLabel } from '@/modules/history/pnl/pnl-period';

describe('useDataIssuesPnlScope', () => {
  it('should preserve event filters on report issue requests and drop them when clearing scope', () => {
    const { result: scope } = withSetup(() => useDataIssuesPnlScope(true));
    const pnlEventFilters = JSON.stringify({ asset: 'ETH' });
    scope.pnlScopeParamSource.fromQuery?.({ pnlEventFilters, pnlReportScope: 'true' });
    expect(toValue(scope.pnlScopeParamSource.values)).toEqual({ pnlEventFilters, pnlReportScope: true });
    scope.resetPnlScope();
    expect(toValue(scope.pnlScopeParamSource.values)).toEqual({});
  });

  it('should stay inactive when disabled or when pnlReportScope is not true', () => {
    const { result: disabled } = withSetup(() => useDataIssuesPnlScope(false));
    disabled.pnlScopeParamSource.fromQuery?.({
      [DataIssuesPnlScopeKeys.END]: '1704067199',
      [DataIssuesPnlScopeKeys.SCOPE]: 'true',
      [DataIssuesPnlScopeKeys.START]: '1672531200',
    });
    expect(get(disabled.pnlScope)).toBeUndefined();
    expect(toValue(disabled.pnlScopeParamSource.values)).toStrictEqual({});
    expect(get(disabled.pnlScopeRangeLabel)).toBeNull();

    const { result: unscoped } = withSetup(() => useDataIssuesPnlScope(true));
    unscoped.pnlScopeParamSource.fromQuery?.({ [DataIssuesPnlScopeKeys.START]: '1672531200' });
    expect(get(unscoped.pnlScope)).toBeUndefined();
    expect(toValue(unscoped.pnlScopeParamSource.values)).toStrictEqual({});
  });

  it('should expose a to-both ParamSource that parses bounded, one-sided, and all-time PnL scopes', () => {
    const { result: scope } = withSetup(() => useDataIssuesPnlScope(true));
    expect(scope.pnlScopeParamSource.to).toBe('both');

    scope.pnlScopeParamSource.fromQuery?.({
      [DataIssuesPnlScopeKeys.END]: '1704067199',
      [DataIssuesPnlScopeKeys.SCOPE]: 'true',
      [DataIssuesPnlScopeKeys.START]: '1672531200',
    });
    expect(get(scope.pnlScope)).toStrictEqual({ fromTimestamp: 1672531200, toTimestamp: 1704067199 });
    expect(toValue(scope.pnlScopeParamSource.values)).toStrictEqual({
      pnlFromTimestamp: 1672531200,
      pnlReportScope: true,
      pnlToTimestamp: 1704067199,
    });
    expect(get(scope.pnlScopeRangeLabel)).toBe(formatUtcRangeLabel(1672531200, 1704067199, 'en'));

    scope.pnlScopeParamSource.fromQuery?.({
      [DataIssuesPnlScopeKeys.END]: '1704067199',
      [DataIssuesPnlScopeKeys.SCOPE]: 'true',
    });
    expect(toValue(scope.pnlScopeParamSource.values)).toStrictEqual({
      pnlReportScope: true,
      pnlToTimestamp: 1704067199,
    });

    scope.pnlScopeParamSource.fromQuery?.({
      [DataIssuesPnlScopeKeys.SCOPE]: 'true',
    });
    expect(get(scope.pnlScope)).toStrictEqual({});
    expect(toValue(scope.pnlScopeParamSource.values)).toStrictEqual({ pnlReportScope: true });
    expect(get(scope.pnlScopeRangeLabel)).toBeNull();
  });

  it('should ignore bounds outside the Date range while formatting the remaining valid bound', () => {
    const { result: scope } = withSetup(() => useDataIssuesPnlScope(true));
    scope.pnlScopeParamSource.fromQuery?.({
      pnlFromTimestamp: '0',
      pnlReportScope: 'true',
      pnlToTimestamp: '8640000000001',
    });

    expect(get(scope.pnlScopeRangeLabel)).toBe(formatUtcRangeLabel(0, undefined, 'en'));
    expect(toValue(scope.pnlScopeParamSource.values)).toStrictEqual({ pnlFromTimestamp: 0, pnlReportScope: true });
  });

  it('should ignore malformed timestamp bounds and clear synchronously on resetPnlScope', () => {
    const { result: scope } = withSetup(() => useDataIssuesPnlScope(true));
    scope.pnlScopeParamSource.fromQuery?.({
      issue: '7',
      kind: 'missing_price',
      [DataIssuesPnlScopeKeys.END]: 'not-a-number',
      [DataIssuesPnlScopeKeys.SCOPE]: 'true',
      [DataIssuesPnlScopeKeys.START]: '-5',
    });

    expect(toValue(scope.pnlScopeParamSource.values)).toStrictEqual({ pnlReportScope: true });

    scope.resetPnlScope();

    expect(get(scope.pnlScope)).toBeUndefined();
    expect(toValue(scope.pnlScopeParamSource.values)).toStrictEqual({});
  });
});
