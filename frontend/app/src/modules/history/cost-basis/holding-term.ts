import { z } from 'zod';
import { msg } from '@/message-key';

export const HoldingTerm = z.enum(['short_term', 'long_term', 'unclassified']);

export const holdingTermLabels = {
  long_term: msg.$t('history.pnl.holding_period.long_term'),
  short_term: msg.$t('history.pnl.holding_period.short_term'),
  unclassified: msg.$t('history.pnl.holding_period.unclassified'),
} as const;
