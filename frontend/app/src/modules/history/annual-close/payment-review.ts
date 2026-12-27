import { isEqual } from 'es-toolkit';
import { paymentKey, type PaymentPreview, type PaymentRecord } from './annual-imports';

type Transaction = PaymentPreview['payments'][number];

export type Candidate = Transaction['candidates'][number];

export type PaymentStatus = 'ambiguous' | 'conflict' | 'duplicate' | 'exact' | 'included' | 'manual' | 'unmatched';

export interface PaymentRow extends Transaction {
  conflict?: PaymentRecord;
  key: string;
  status: PaymentStatus;
}

export interface PaymentReview {
  rows: PaymentRow[];
  blocked: Set<string>;
  counts: Record<PaymentStatus, number>;
  duplicates: number;
}

function transactions(payments: Transaction[]): Map<string, Transaction> {
  const grouped = new Map<string, Transaction>();
  for (const payment of payments) {
    const key = paymentKey(payment);
    const existing = grouped.get(key);
    if (!existing) {
      grouped.set(key, payment);
      continue;
    }
    const candidates = new Map([...existing.candidates, ...payment.candidates].map(row => [row.ref, row]));
    grouped.set(key, { ...existing, candidates: [...candidates.values()], occurrences: existing.occurrences + payment.occurrences });
  }
  return grouped;
}

export function reviewPayments(rows: Transaction[], included: PaymentRecord[], manual: Set<string>): PaymentReview {
  const grouped = transactions(rows);
  const previous = new Map(included.map(row => [paymentKey(row), row]));
  const byRef = new Map(included.map(row => [row.ref, row]));
  const blocked = new Set([...manual, ...byRef.keys()]);
  const refs = new Set<string>();
  const shared = new Set<string>();
  for (const { candidates } of grouped.values()) {
    for (const { ref } of candidates) {
      if (refs.has(ref))
        shared.add(ref);
      refs.add(ref);
    }
  }

  function statusOf({ candidates, occurrences }: Transaction): PaymentStatus {
    if (candidates.length === 0)
      return 'unmatched';
    if (candidates.every(row => blocked.has(row.ref)))
      return 'manual';
    if (candidates.length > 1)
      return 'ambiguous';
    return occurrences > 1 || shared.has(candidates[0].ref) ? 'duplicate' : 'exact';
  }

  function reviewRow(key: string, transaction: Transaction): PaymentRow {
    const saved = previous.get(key);
    if (saved && transaction.candidates.some(candidate => isEqual(paymentDecision(saved, candidate), saved)))
      return { ...transaction, key, status: 'included' };
    const assigned = transaction.candidates.find(row => byRef.has(row.ref));
    const conflict = saved ?? (assigned && byRef.get(assigned.ref));
    return { ...transaction, conflict, key, status: conflict ? 'conflict' : statusOf(transaction) };
  }

  const counts = { ambiguous: 0, conflict: 0, duplicate: 0, exact: 0, included: 0, manual: 0, unmatched: 0 };
  const payments: PaymentRow[] = [];
  let duplicates = 0;
  for (const [key, transaction] of grouped) {
    const row = reviewRow(key, transaction);
    counts[row.status]++;
    duplicates += transaction.occurrences - 1;
    payments.push(row);
  }
  return { blocked, counts, duplicates, rows: payments };
}

export function paymentDecision({ location, txHash }: Pick<Transaction, 'location' | 'txHash'>, candidate: Candidate): PaymentRecord {
  return { location, txHash, ...candidate };
}
