import type { ReconciliationAccount, ReconciliationBucket, StatusCounts } from '@/modules/history/reconciliation/schemas';
import { bigNumberify } from '@rotki/common';
import { describe, expect, it } from 'vitest';
import { reasonLabel } from '@/modules/history/reconciliation/messages';
import {
  accountSummaryFor,
  amountsFor,
  displayStatus,
  headlineFor,
  isHistoryFree,
  latestComparedAt,
  neverCompared,
  sortBuckets,
  statusFilterFor,
  visibleAccounts,
} from '@/modules/history/reconciliation/use-reconciliation-rows';

function counts(overrides: Partial<StatusCounts> = {}): StatusCounts {
  return {
    blocked: 0,
    mismatch: 0,
    notCompared: 0,
    pending: 0,
    reconciled: 0,
    ...overrides,
  };
}

function account(overrides: Partial<ReconciliationAccount> = {}): ReconciliationAccount {
  return {
    counts: counts(),
    historySyncedTo: null,
    isExchange: false,
    lastComparedAt: null,
    lastEventTs: null,
    location: 'ethereum',
    locationLabel: '0xA',
    ...overrides,
  };
}

function bucket(overrides: Partial<ReconciliationBucket> = {}): ReconciliationBucket {
  return {
    asset: 'ETH',
    check: null,
    derivedBalance: null,
    issueId: null,
    issueKind: null,
    lastEventTs: null,
    observedAt: null,
    observedBalance: null,
    protocol: null,
    reasons: [],
    status: 'pending',
    stop: null,
    ...overrides,
  };
}

describe('reconciliation row rules', () => {
  it('should distinguish unsupported balances from those waiting for data', () => {
    expect(displayStatus('pending')).toBe('not_checked');
    expect(displayStatus('not_compared')).toBe('unsupported');
    expect(displayStatus('reconciled')).toBe('matches');
  });

  it('should ask only for actionable statuses in the attention view', () => {
    expect(statusFilterFor('attention')).toStrictEqual(['mismatch', 'blocked']);
    expect(statusFilterFor('all')).toBeUndefined();
  });

  it('should keep only accounts with actionable balances in the attention view, urgent first', () => {
    const accounts = [
      account({ counts: counts({ reconciled: 3 }), location: 'bitcoin', locationLabel: 'bc1' }),
      account({ counts: counts({ mismatch: 1 }), location: 'optimism', locationLabel: '0xB' }),
      account({ counts: counts({ blocked: 1 }), location: 'ethereum', locationLabel: '0xC' }),
    ];

    const visible = visibleAccounts(accounts, 'attention');

    expect(visible.map(item => item.location)).toStrictEqual(['optimism', 'ethereum']);
    expect(visibleAccounts(accounts, 'all').map(item => item.location)).toStrictEqual(['optimism', 'ethereum', 'bitcoin']);
  });

  it('should show blocked exchanges in attention and all exchanges in all balances', () => {
    const blocked = account({ counts: counts({ blocked: 1 }), isExchange: true, location: 'kraken', locationLabel: 'Kraken 1' });
    const unsupported = account({ counts: counts({ notCompared: 1 }), isExchange: true, location: 'coinbase', locationLabel: 'Coinbase 1' });
    const mismatch = account({ counts: counts({ mismatch: 1 }), isExchange: true, location: 'binance', locationLabel: 'Binance 1' });
    const accounts = [unsupported, blocked, mismatch];

    expect(visibleAccounts(accounts, 'attention')).toStrictEqual([mismatch, blocked]);
    expect(visibleAccounts(accounts, 'all')).toStrictEqual([mismatch, blocked, unsupported]);
    expect(accounts).toStrictEqual([unsupported, blocked, mismatch]);
  });

  it('should suppress zero-bucket accounts while retaining unchecked, blocked, unsupported, reconciled, and live-only accounts', () => {
    const empty = account({ counts: counts(), location: 'ethereum', locationLabel: '0xEmpty' });
    const unchecked = account({ counts: counts({ pending: 2 }), location: 'ethereum', locationLabel: '0xPending' });
    const blocked = account({ counts: counts({ blocked: 1 }), location: 'arbitrum_one', locationLabel: '0xBlocked' });
    const liveOnly = account({
      counts: counts({ mismatch: 1 }),
      lastEventTs: null,
      location: 'optimism',
      locationLabel: '0xLiveOnly',
    });
    const unsupported = account({ counts: counts({ notCompared: 1 }), isExchange: true, location: 'kraken', locationLabel: 'Kraken 1' });
    const reconciled = account({ counts: counts({ reconciled: 3 }), location: 'bitcoin', locationLabel: 'bc1' });

    const allAccounts = [empty, unchecked, blocked, liveOnly, unsupported, reconciled];

    expect(visibleAccounts(allAccounts, 'all').map(item => item.locationLabel)).toStrictEqual([
      '0xLiveOnly',
      '0xBlocked',
      'bc1',
      '0xPending',
      'Kraken 1',
    ]);
    expect(visibleAccounts(allAccounts, 'attention').map(item => item.locationLabel)).toStrictEqual([
      '0xLiveOnly',
      '0xBlocked',
    ]);
  });

  it('should count the balances a Needs-attention account hides', () => {
    const value = account({ counts: counts({ blocked: 1, mismatch: 2, notCompared: 1, pending: 1, reconciled: 4 }) });

    expect(accountSummaryFor(value, 'attention')).toMatchObject({ blocked: 1, hidden: 6, mismatch: 2 });
    expect(accountSummaryFor(value, 'all').hidden).toBe(0);
  });

  it('should show the saved comparison for a verdict and the current values for a pending bucket', () => {
    const checked = bucket({
      check: {
        accruedInterest: bigNumberify('0.5'),
        comparedAt: 1_700_000_100,
        delta: bigNumberify('1.5'),
        derivedBalance: bigNumberify('10'),
        observedAt: 1_700_000_000,
        observedBalance: bigNumberify('12'),
      },
      derivedBalance: bigNumberify('99'),
      observedBalance: bigNumberify('88'),
      observedAt: 1_800_000_000,
      status: 'mismatch',
    });
    const pending = bucket({
      derivedBalance: bigNumberify('3'),
      observedBalance: null,
      observedAt: 1_800_000_000,
      status: 'pending',
    });

    const checkedAmounts = amountsFor(checked);
    expect(checkedAmounts.accruedInterest?.toFixed()).toBe('0.5');
    expect(checkedAmounts.derived?.toFixed()).toBe('10');
    expect(checkedAmounts.observed?.toFixed()).toBe('12');
    expect(checkedAmounts.comparedAt).toBe(1_700_000_100);
    expect(checkedAmounts.delta?.toFixed()).toBe('1.5');

    const pendingAmounts = amountsFor(pending);
    expect(pendingAmounts.accruedInterest).toBeNull();
    expect(pendingAmounts.derived?.toFixed()).toBe('3');
    expect(pendingAmounts.observed).toBeNull();
    expect(pendingAmounts.comparedAt).toBeNull();
    expect(pendingAmounts.delta).toBeNull();
  });

  it('should identify a holding with no events as history-free, and not a native coin', () => {
    expect(isHistoryFree(bucket({ observedBalance: bigNumberify('5'), status: 'mismatch' }))).toBe(true);
    expect(isHistoryFree(bucket({
      derivedBalance: bigNumberify('0'),
      lastEventTs: 1,
      status: 'mismatch',
    }))).toBe(false);
    expect(isHistoryFree(bucket({ status: 'reconciled' }))).toBe(false);
  });

  it('should pick the sentence from the difference sign and the most actionable pending reason', () => {
    expect(reasonLabel(bucket({
      check: {
        accruedInterest: null,
        comparedAt: 1,
        delta: bigNumberify('1'),
        derivedBalance: bigNumberify('1'),
        observedAt: 1,
        observedBalance: bigNumberify('2'),
      },
      status: 'mismatch',
    }))).toBe('data_issues.reconciliation.reason.mismatch_higher');

    expect(reasonLabel(bucket({
      check: {
        accruedInterest: null,
        comparedAt: 1,
        delta: bigNumberify('-1'),
        derivedBalance: bigNumberify('2'),
        observedAt: 1,
        observedBalance: bigNumberify('1'),
      },
      status: 'mismatch',
    }))).toBe('data_issues.reconciliation.reason.mismatch_lower');

    expect(reasonLabel(bucket({
      reasons: ['history_not_synced', 'derived_history_stale'],
      status: 'pending',
    }))).toBe('data_issues.reconciliation.reason.history_not_synced');

    expect(reasonLabel(bucket({
      reasons: ['derived_snapshot_changed', 'interest_index_missing'],
      status: 'pending',
    }))).toBe('data_issues.reconciliation.reason.interest_index_missing');

    expect(reasonLabel(bucket({
      reasons: ['derived_snapshot_changed', 'interest_anchor_unavailable'],
      status: 'pending',
    }))).toBe('data_issues.reconciliation.reason.interest_anchor_unavailable');

    expect(reasonLabel(bucket({
      reasons: ['interest_index_missing', 'observation_stale'],
      status: 'pending',
    }))).toBe('data_issues.reconciliation.reason.observation_stale');

    expect(reasonLabel(bucket({ reasons: ['rebasing'], status: 'not_compared' })))
      .toBe('data_issues.reconciliation.reason.rebasing');
    expect(reasonLabel(bucket({ reasons: ['future_reason'], status: 'not_compared' })))
      .toBe('data_issues.reconciliation.reason.unknown_not_compared');
  });

  it('should use interest-adjusted match and mismatch reasons based on unexplained delta sign', () => {
    expect(reasonLabel(bucket({
      check: {
        accruedInterest: bigNumberify('5'),
        comparedAt: 1,
        delta: bigNumberify('0'),
        derivedBalance: bigNumberify('100'),
        observedAt: 1,
        observedBalance: bigNumberify('105'),
      },
      status: 'reconciled',
    }))).toBe('data_issues.reconciliation.reason.matches_with_interest');

    expect(reasonLabel(bucket({
      check: {
        accruedInterest: bigNumberify('0'),
        comparedAt: 1,
        delta: bigNumberify('0'),
        derivedBalance: bigNumberify('100'),
        observedAt: 1,
        observedBalance: bigNumberify('100'),
      },
      status: 'reconciled',
    }))).toBe('data_issues.reconciliation.reason.matches');

    expect(reasonLabel(bucket({
      check: {
        accruedInterest: bigNumberify('5'),
        comparedAt: 1,
        delta: bigNumberify('50'),
        derivedBalance: bigNumberify('100'),
        observedAt: 1,
        observedBalance: bigNumberify('155'),
      },
      status: 'mismatch',
    }))).toBe('data_issues.reconciliation.reason.mismatch_higher_with_interest');

    // Observed (120) > derived (100), but below derived + interest (150), so delta is -30 (lower).
    expect(reasonLabel(bucket({
      check: {
        accruedInterest: bigNumberify('50'),
        comparedAt: 1,
        delta: bigNumberify('-30'),
        derivedBalance: bigNumberify('100'),
        observedAt: 1,
        observedBalance: bigNumberify('120'),
      },
      status: 'mismatch',
    }))).toBe('data_issues.reconciliation.reason.mismatch_lower_with_interest');

    expect(reasonLabel(bucket({
      check: {
        accruedInterest: bigNumberify('0'),
        comparedAt: 1,
        delta: bigNumberify('50'),
        derivedBalance: bigNumberify('100'),
        observedAt: 1,
        observedBalance: bigNumberify('150'),
      },
      status: 'mismatch',
    }))).toBe('data_issues.reconciliation.reason.mismatch_higher');
  });

  it('should sort mismatches before blocked, then not checked, then matches', () => {
    const rows = [
      bucket({ asset: 'A', status: 'reconciled' }),
      bucket({ asset: 'B', status: 'pending' }),
      bucket({ asset: 'C', status: 'blocked' }),
      bucket({ asset: 'D', status: 'mismatch' }),
    ];

    expect(sortBuckets(rows).map(row => row.status)).toStrictEqual(['mismatch', 'blocked', 'pending', 'reconciled']);
  });
});

describe('reconciliation headline', () => {
  it('should report the mismatch count before anything else', () => {
    expect(headlineFor(counts({ blocked: 2, mismatch: 1, reconciled: 4 })))
      .toStrictEqual({ count: 1, kind: 'mismatch' });
  });

  it('should report stopped processing when nothing mismatches', () => {
    expect(headlineFor(counts({ blocked: 2, reconciled: 4 })))
      .toStrictEqual({ count: 2, kind: 'blocked' });
  });

  it('should say not checked yet instead of all clear', () => {
    expect(headlineFor(counts({ pending: 3 }))).toStrictEqual({ count: 3, kind: 'never' });
  });

  it('should not claim an all-clear while unsupported balances remain', () => {
    expect(headlineFor(counts({ notCompared: 2, reconciled: 4 }))).toStrictEqual({ count: 4, kind: 'partial' });
    expect(headlineFor(counts({ notCompared: 2 }))).toStrictEqual({ count: 2, kind: 'nothing_checkable' });
  });

  it('should claim an all-clear only when every bucket matches', () => {
    expect(headlineFor(counts({ reconciled: 4 }))).toStrictEqual({ count: 4, kind: 'matches' });
  });
});

describe('reconciliation account facts', () => {
  it('should ignore exchange timestamps for the last check', () => {
    expect(latestComparedAt([
      account({ isExchange: true, lastComparedAt: 100 }),
      account({ lastComparedAt: 50 }),
      account({ locationLabel: '0xD', lastComparedAt: 80 }),
    ])).toBe(80);
  });

  it('should call a pending-only or unchecked empty report never compared, but not empty accounts, compared, or not_compared-only reports', () => {
    expect(neverCompared([account({ counts: counts({ pending: 1 }) })], counts({ pending: 1 }))).toBe(true);
    expect(neverCompared([account({ counts: counts() })], counts())).toBe(true);
    expect(neverCompared([], counts())).toBe(false);
    expect(neverCompared([account({ counts: counts(), lastComparedAt: 100 })], counts())).toBe(false);
    expect(neverCompared([account({ counts: counts({ notCompared: 1 }) })], counts({ notCompared: 1 }))).toBe(false);
  });
});
