import type { DataIssue, MissingCostBasisContext } from '@/modules/history/data-issues/schemas';
import { bigNumberify } from '@rotki/common';
import { describe, expect, it } from 'vitest';
import { IssueKind } from '@/modules/history/data-issues/constants';
import {
  costBasisDivergenceTimestamp,
  costBasisGroupKey,
  costBasisLeadKind,
  costBasisTargetIssueId,
  effectiveBalanceStop,
  isDownstreamCostBasisIssue,
} from '@/modules/history/data-issues/use-data-issue-cost-basis-context';

function makeContext(overrides: Partial<MissingCostBasisContext> = {}): MissingCostBasisContext {
  return {
    balanceMismatch: null,
    balanceStop: null,
    firstShortfall: {
      eventIdentifier: 100,
      issueId: 10,
      timestamp: 1_726_921_511_000,
      uncoveredAmount: bigNumberify('1.47'),
    },
    openIssuesCount: 12,
    ...overrides,
  };
}

describe('use-data-issue-cost-basis-context', () => {
  it('should treat a balance stop at or before the first shortfall as the primary lead and divergence bound', () => {
    const context = makeContext({
      balanceStop: {
        appliesToFirstShortfall: true,
        eventIdentifier: 99,
        groupIdentifier: '1000xstop',
        issueId: 9,
        negativeAmount: bigNumberify('-1.47'),
        timestamp: 1_726_921_510_000,
      },
    });
    const downstreamIssue: Pick<DataIssue, 'id' | 'kind' | 'missingCostBasisContext' | 'tsEnd'> = {
      id: 42,
      kind: IssueKind.MISSING_COST_BASIS,
      missingCostBasisContext: context,
      tsEnd: 1_788_958_865_000,
    };

    expect(effectiveBalanceStop(context)?.issueId).toBe(9);
    expect(costBasisLeadKind(context, 42)).toBe('balance_stop');
    expect(costBasisTargetIssueId(context, 42)).toBe(9);
    expect(isDownstreamCostBasisIssue(downstreamIssue)).toBe(true);
    expect(costBasisDivergenceTimestamp(downstreamIssue)).toBe(1_726_921_510_000);
  });

  it.each([1_726_921_511_000, 1_750_000_000_000])('should ignore a later stop at %s even on a timestamp tie', (timestamp) => {
    const context = makeContext({
      balanceStop: {
        appliesToFirstShortfall: false,
        eventIdentifier: 200,
        groupIdentifier: '1000xlater',
        issueId: 20,
        negativeAmount: bigNumberify('-0.5'),
        timestamp,
      },
    });
    const downstreamIssue: Pick<DataIssue, 'id' | 'kind' | 'missingCostBasisContext' | 'tsEnd'> = {
      id: 42,
      kind: IssueKind.MISSING_COST_BASIS,
      missingCostBasisContext: context,
      tsEnd: 1_788_958_865_000,
    };

    expect(effectiveBalanceStop(context)).toBeUndefined();
    expect(costBasisLeadKind(context, 42)).toBe('first_shortfall');
    expect(costBasisTargetIssueId(context, 42)).toBe(10);
    expect(costBasisDivergenceTimestamp(downstreamIssue)).toBe(1_726_921_511_000);
  });

  it('should resolve the earliest shortfall itself as self when no stop or mismatch exists', () => {
    const context = makeContext();
    const firstIssue: Pick<DataIssue, 'id' | 'kind' | 'missingCostBasisContext' | 'tsEnd'> = {
      id: 10,
      kind: IssueKind.MISSING_COST_BASIS,
      missingCostBasisContext: context,
      tsEnd: 1_726_921_511_000,
    };

    expect(costBasisLeadKind(context, 10)).toBe('self');
    expect(costBasisTargetIssueId(context, 10)).toBeUndefined();
    expect(isDownstreamCostBasisIssue(firstIssue)).toBe(false);
    expect(costBasisLeadKind(context)).toBe('first_shortfall');
  });

  it('should surface an active balance mismatch when inspecting the earliest shortfall', () => {
    const context = makeContext({
      balanceMismatch: { issueId: 55, observedAt: 1_780_000_000_000 },
    });

    expect(costBasisLeadKind(context, 10)).toBe('balance_mismatch');
    expect(costBasisTargetIssueId(context, 10)).toBe(55);
    expect(isDownstreamCostBasisIssue({ id: 10, kind: IssueKind.MISSING_COST_BASIS, missingCostBasisContext: context })).toBe(false);
  });

  it('should build distinct keys across wallet, chain, and protocol', () => {
    const ethereumKey = costBasisGroupKey({ asset: 'ETH', location: 'ethereum', locationLabel: '0x1', protocol: null });
    const arbitrumKey = costBasisGroupKey({ asset: 'ETH', location: 'arbitrum one', locationLabel: '0x1', protocol: null });
    expect(ethereumKey).not.toBe(arbitrumKey);
  });
});
