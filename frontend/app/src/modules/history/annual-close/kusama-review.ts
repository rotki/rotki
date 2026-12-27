import { isEqual } from 'es-toolkit';
import { kusamaKey, type KusamaRecord } from './annual-imports';

export interface KusamaReview {
  conflicts: Map<string, KusamaRecord>;
  locked: Set<string>;
  selectable: Set<string>;
}

function incompatibleLeg(leg: KusamaRecord, row: KusamaRecord): boolean {
  return leg.reference !== row.reference || leg.extrinsicIndex !== row.extrinsicIndex
    || leg.timestamp !== row.timestamp || leg.address !== row.address || leg.kind === 'receipt' || row.kind === 'receipt';
}

function indexIncluded(included: KusamaRecord[]): {
  byHash: Map<string, KusamaRecord>;
  byIndex: Map<string, KusamaRecord>;
  previous: Map<string, KusamaRecord>;
} {
  const previous = new Map<string, KusamaRecord>();
  const byHash = new Map<string, KusamaRecord>();
  const byIndex = new Map<string, KusamaRecord>();
  for (const row of included) {
    previous.set(kusamaKey(row), row);
    if (row.kind !== 'reward') {
      byHash.set(row.reference, row);
      byIndex.set(row.extrinsicIndex, row);
    }
  }
  return { byHash, byIndex, previous };
}

export function reviewKusama(records: Map<string, KusamaRecord>, included: KusamaRecord[]): KusamaReview {
  const { byHash, byIndex, previous } = indexIncluded(included);
  const conflicts = new Map<string, KusamaRecord>();
  const locked = new Set<string>();
  const selectable = new Set<string>();
  for (const [key, row] of records) {
    const saved = previous.get(key);
    if (saved) {
      if (isEqual(saved, row))
        locked.add(key);
      else
        conflicts.set(key, saved);
      continue;
    }

    if (row.kind !== 'reward') {
      const leg = byHash.get(row.reference) ?? byIndex.get(row.extrinsicIndex);
      if (leg && incompatibleLeg(leg, row)) {
        conflicts.set(key, leg);
        continue;
      }
    }
    selectable.add(key);
  }
  return { conflicts, locked, selectable };
}
