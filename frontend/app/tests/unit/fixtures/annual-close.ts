import type { KusamaRecord, PaymentPreview, PaymentRecord, Preview } from '@/modules/history/annual-close/annual-imports';
import type { AnnualDetail, AnnualInputs, AnnualReport, AnnualSummary } from '@/modules/history/annual-close/types';

export function makePendingPreview(): { promise: Promise<Preview>; reject: (error: unknown) => void; resolve: (value: Preview) => void } {
  let resolve!: (value: Preview) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<Preview>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, reject, resolve };
}

export function makePayment(overrides: Partial<PaymentRecord> = {}): PaymentRecord {
  return {
    address: 'Example wallet',
    amount: '2.000000000000000001',
    asset: 'legacy_eth',
    location: 'ethereum',
    ref: 'event_123',
    timestamp: 1741305601,
    txHash: '0x1234',
    ...overrides,
  };
}

export function makePaymentPreview(payment: PaymentRecord = makePayment()): PaymentPreview {
  const { location, txHash, ...candidate } = payment;
  return { invalid: 0, payments: [{ candidates: [candidate], location, occurrences: 1, txHash }], skipped: 0 };
}

type Reward = Extract<KusamaRecord, { kind: 'reward' }>;

type Extrinsic = Exclude<KusamaRecord, Reward>;

export function makeKusama(overrides: Partial<Reward> = {}): Reward {
  return {
    address: 'Example KSM account',
    amount: '0.012345678901',
    kind: 'reward',
    network: 'asset_hub',
    reference: '200-4?event=200-10',
    timestamp: 1741305602,
    ...overrides,
  };
}

export function makeKusamaExtrinsic(overrides: Partial<Extrinsic> = {}): Extrinsic {
  return {
    address: 'Example KSM account',
    amount: '0.010000000001',
    extrinsicIndex: '120-3',
    kind: 'send',
    network: 'relay',
    reference: `0x${'a'.repeat(64)}`,
    timestamp: 1741305602,
    ...overrides,
  };
}

export function makeAnnualSummary(overrides: Partial<AnnualSummary> = {}): AnnualSummary {
  return {
    approved: false,
    createdAt: 1767312000,
    identifier: 12,
    issueCount: 0,
    parentId: null,
    policy: 'cost',
    totalPnl: '42.000000000000000001',
    year: 2025,
    ...overrides,
  };
}

export function makeAnnualInputs(): AnnualInputs {
  return {
    adjustmentsCsv: 'timestamp,location,address,protocol,asset,amount,direction,price,category,treatment,reason\n1741305600,kraken,,,ETH,1,in,2,gift,income,Correction',
    costsCsv: 'asset,avg cost,original avg cost,amount,depreciated\r\nETH,17,17,2,false\r\n',
    mappings: [{ asset: 'legacy_eth', pool: 'ETH' }],
    notes: 'Reconciled with the synthetic book.',
    overrides: [{ reason: 'Invoice paid', ref: 'event_123', treatment: 'invoiced' }],
    policy: 'lower_of_cost',
    positionsCsv: 'location,address,asset,amount,eur cost basis\r\nkraken,,legacy_eth,2,17\r\n',
    prices: [{ asset: 'ETH', price: '19.000000000000000012', reason: 'Closing quote', timestamp: 1767225600 }],
    rules: [{ category: 'receive', contains: 'Test grant', reason: 'Pilot program', treatment: 'grant' }],
    samePoolSwap: 'market',
    settlements: [{ amount: '17.00000000000000002', bookedEur: '16.45', currency: 'USD', date: '2025-01-03', feeBooked: true, invoice: 'INV-9', ref: 'fee_321' }],
    threshold: '0.0500',
    year: 2025,
  };
}

export function makeAnnualReport(): AnnualReport {
  return {
    categories: [{ category: 'income', pnl: '42.000000000000000001' }],
    eventPnl: '42.000000000000000001',
    issues: [],
    journal: [{
      address: 'Example wallet',
      amount: '2.025',
      asset: 'ETH',
      basis: '5.10',
      category: 'income',
      location: 'kraken',
      notes: 'Synthetic transfer',
      pnl: '42.000000000000000001',
      price: '23.259',
      priceSource: 'Test source',
      proceeds: '47.100000000000000001',
      ref: 'event_123',
      timestamp: 1741305601,
    }],
    loss: '0',
    pools: [{
      amount: '2.025',
      asset: 'ETH',
      avgCost: '18.50',
      carry: '37.4625',
      cost: '37.4625',
      depreciated: true,
      loss: '0',
      originalAvgCost: '20',
      price: null,
      reversal: '0',
    }],
    positions: [{ address: 'Example wallet', amount: '2.025', asset: 'legacy_eth', location: 'kraken', pool: 'ETH', protocol: 'Sample protocol' }],
    reversal: '0',
    settlements: [],
    totalPnl: '42.000000000000000001',
  };
}

export function makeAnnualDetail(overrides: Partial<AnnualDetail> = {}): AnnualDetail {
  return {
    ...makeAnnualSummary(),
    inputs: { year: 2025 },
    report: makeAnnualReport(),
    ...overrides,
  };
}

export function makeAdjustedClose(): AnnualDetail {
  const report = makeAnnualReport();
  report.openingChanges = {
    carry: '-17.000000000000000001',
    changedPools: 1,
    changedPositions: 1,
    changes: [{
      amount: '-1',
      carry: '-17.000000000000000001',
      change: 'updated',
      kind: 'asset',
      name: 'ETH',
      outstanding: '-0.25',
    }],
    positions: [{
      address: 'Example wallet',
      afterAmount: '2',
      afterReceiptAmount: '2.000000000000000002',
      afterReceiptAsset: 'sp_eth',
      asset: 'legacy_eth',
      beforeAmount: '3',
      beforeReceiptAmount: '3.000000000000000001',
      beforeReceiptAsset: 'sp_eth',
      location: 'ethereum',
      pool: 'ETH',
      protocol: 'spark',
    }],
    revisionId: 7,
  };
  return makeAnnualDetail({
    inputs: {
      allowOpeningRounding: true,
      costsCsv: 'asset,avg cost,original avg cost,amount,depreciated\r\nETH,17,17,2,false\r\n',
      openingChangeReason: 'Remove a duplicated position.\nRestore receipt evidence.',
      parentId: 7,
      positionsCsv: 'location,address,protocol,asset,pool,amount,eur cost basis,receipt_asset,receipt_amount\r\nethereum,Example wallet,spark,legacy_eth,ETH,2,17,sp_eth,2.000000000000000002\r\n',
      year: 2025,
    },
    parentId: 7,
    report,
  });
}
