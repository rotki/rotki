import { McpPrivacyMode as PrivacyMode } from '@/modules/settings/types/mcp';

/**
 * A single cell. `plain` reaches the assistant verbatim, `hash` is the session-stable `anon_`
 * identifier, and `redacted` is free text replaced by a `has_<field>` flag.
 *
 * The two empty states are not the same and must not render alike: `undefined` means this event
 * carried no such value while the column still exists (another event fills it, so the assistant
 * reads null), whereas `absent` means the mode emits no such column at all and querying it fails.
 */
export type PreviewValue =
  | { readonly kind: 'plain'; readonly text: string; readonly flag?: string }
  | { readonly kind: 'hash'; readonly text: string }
  | { readonly kind: 'redacted'; readonly text: string; readonly flag: string }
  | { readonly kind: 'absent' };

export type SampleValue = Exclude<PreviewValue, { kind: 'absent' }>;

interface SwapSample {
  address: SampleValue;
  description: SampleValue;
  note: SampleValue;
  transaction: SampleValue;
}

export interface PreviewRow {
  readonly field: string;
  readonly deposit?: PreviewValue;
  readonly swap?: PreviewValue;
}

function plain(text: string): SampleValue {
  return { kind: 'plain', text };
}

/**
 * Pairs a readable cell with the `has_<column>: true` companion the backend sends beside it.
 *
 * @remarks
 * A text column ships that companion whatever the mode leaves in the column itself, so the preview
 * has to show both. Neither string is translated: they are literal values the assistant receives.
 * @param text - the column value as the assistant would see it
 * @param field - the unprefixed column name, which becomes the `has_` companion key
 */
function flagged(text: string, field: string): SampleValue {
  return { flag: `has_${field}: true`, kind: 'plain', text };
}

function hash(text: string): SampleValue {
  return { kind: 'hash', text };
}

function absent(): PreviewValue {
  return { kind: 'absent' };
}

function redacted(field: string): SampleValue {
  return { flag: `has_${field}: true`, kind: 'redacted', text: '[redacted]' };
}

/** The comparison and the full field list must describe the same fictional swap. */
export function swapSample(mode: PrivacyMode): SwapSample {
  const raw = mode === PrivacyMode.RAW;
  const description = 'Swap 1.25 ETH for 4381.25 USDC';
  const descriptions: Record<PrivacyMode, SampleValue> = {
    [PrivacyMode.BALANCED]: flagged(description, 'auto_notes'),
    [PrivacyMode.RAW]: plain(description),
    [PrivacyMode.STRICT]: redacted('auto_notes'),
  };
  return {
    address: raw ? plain('0x9C5083…5dAC5') : hash('anon_5c4efe77c7146ef8'),
    description: descriptions[mode],
    note: raw ? plain('quarterly rebalance') : redacted('user_notes'),
    transaction: raw ? plain('0x3f1a…9d2c') : hash('anon_61b73c8e638bc34c'),
  };
}

/** Fields shared across all three modes of `_sanitize_row` in rotkehlchen/mcp/analytics.py. */
export const commonRows: PreviewRow[] = [
  { deposit: plain('1754425840000'), field: 'timestamp', swap: plain('1754431200000') },
  { deposit: plain('kraken'), field: 'location', swap: plain('ethereum') },
  { deposit: plain('deposit'), field: 'event_type', swap: plain('trade') },
  { deposit: plain('BTC'), field: 'asset', swap: plain('ETH') },
  { deposit: plain('0.4'), field: 'amount', swap: plain('1.25') },
  { field: 'counterparty', swap: plain('uniswap-v3') },
];

/**
 * Builds the rows whose shape the chosen privacy mode decides.
 *
 * @remarks
 * Raw is the only mode where an identifier keeps its own column name. Everywhere else the value
 * moves to `<column>_hash` and the original column is dropped, with one exception: under balanced,
 * a venue-name label also stays readable under `location_label`.
 */
export function modeRows(mode: PrivacyMode): PreviewRow[] {
  const swap = swapSample(mode);
  if (mode === PrivacyMode.RAW) {
    return [
      { deposit: plain('kraken'), field: 'location_label', swap: swap.address },
      { field: 'tx_hash', swap: swap.transaction },
      {
        deposit: plain('Deposit 0.4 BTC to Kraken'),
        field: 'auto_notes',
        swap: swap.description,
      },
      { field: 'user_notes', swap: swap.note },
    ];
  }

  if (mode === PrivacyMode.BALANCED) {
    return [
      {
        deposit: hash('anon_b43a5d4cd838add9'),
        field: 'location_label_hash',
        swap: swap.address,
      },
      { deposit: plain('kraken'), field: 'location_label' },
      { field: 'tx_hash_hash', swap: swap.transaction },
      {
        deposit: flagged('Deposit 0.4 BTC to Kraken', 'auto_notes'),
        field: 'auto_notes',
        swap: swap.description,
      },
      { field: 'user_notes', swap: swap.note },
    ];
  }

  return [
    {
      deposit: hash('anon_b43a5d4cd838add9'),
      field: 'location_label_hash',
      swap: swap.address,
    },
    // Strict sends no readable label column; the row is kept as "not sent" so the table does not reflow.
    { deposit: absent(), field: 'location_label', swap: absent() },
    { field: 'tx_hash_hash', swap: swap.transaction },
    { deposit: redacted('auto_notes'), field: 'auto_notes', swap: swap.description },
    { field: 'user_notes', swap: swap.note },
  ];
}
