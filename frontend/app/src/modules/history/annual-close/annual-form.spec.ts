import { makeAdjustedClose, makeAnnualDetail, makeAnnualInputs, makeAnnualSummary, makeKusama, makeKusamaExtrinsic, makePayment } from '@test/fixtures/annual-close';
import { assert, describe, expect, it } from 'vitest';
import { annualFormSchema, annualFormState, annualPayload, closingTimestamp, latestApproval, nextYear, revisionConflict } from './annual-form';
import { type AnnualInputs, AnnualInputsSchema } from './types';

describe('annual close inputs', () => {
  it('should carry effective CSV mappings into the next year', () => {
    const detail = makeAnnualDetail({ approved: true, inputs: { poolCustody: true, year: 2025 } });
    detail.report.effectiveMappings = [{ asset: 'WETH', pool: 'ETH' }];
    expect(nextYear(detail)?.inputs.mappings).toEqual([{ asset: 'WETH', pool: 'ETH' }]);
  });

  it('should preserve opaque override and settlement references', () => {
    const state = annualFormState({ inputs: makeAnnualInputs() });
    state.overrides[0].ref = ' receipt:1:2';
    state.settlements[0].ref = ' fee:2:3';
    const result = annualFormSchema([]).parse(state);
    expect(result.overrides[0].ref).toBe(' receipt:1:2');
    expect(result.settlements[0].ref).toBe(' fee:2:3');
  });

  it('should retain receipt unit overrides and their CSV on revision and omit both on rollover', () => {
    const inputs: AnnualInputs = {
      overrides: [{ reason: 'Extra shares', ref: 'share_credit', treatment: 'receipt_units' }],
      overridesCsv: 'ref,treatment,reason\r\nshare_debit,receipt_units,Returned shares\r\n',
      year: 2025,
    };
    const state = annualFormState({ adjustment: { ref: 'share_credit' }, inputs });
    expect(annualFormSchema([]).safeParse(state).success).toBe(true);
    expect(annualPayload(state, inputs, 12)).toStrictEqual({ ...inputs, compareTo: 12 });
    const rollover = nextYear(makeAnnualDetail({ approved: true, inputs }));
    assert(rollover);
    expect(annualPayload(annualFormState(rollover), rollover.inputs)).toEqual({ parentId: 12, policy: 'cost', year: 2026 });
  });

  it('should reject receipt units in reusable rules on load and on submit', () => {
    const state = annualFormState({ inputs: { year: 2025 } });
    const schema = annualFormSchema([]);
    const rule = { category: 'receive', contains: 'Share credit', reason: 'Credit', treatment: 'receipt_units' };
    expect(AnnualInputsSchema.safeParse({ rules: [rule], year: 2025 }).success).toBe(false);
    expect(schema.safeParse({ ...state, rules: [rule] }).success).toBe(false);
    const rules = [{ ...rule, treatment: 'neutral' }];
    expect(AnnualInputsSchema.safeParse({ rules, year: 2025 }).success).toBe(true);
    expect(schema.safeParse({ ...state, rules }).success).toBe(true);
  });

  it('should require both CSVs and a nonblank reason of at most 2,000 characters for an adjusted current parent', () => {
    const current = makeAnnualSummary({ approved: true, identifier: 7, year: 2024 });
    const schema = annualFormSchema([current, { ...current, identifier: 3 }, { ...current, approved: false, identifier: 10 }]);
    const state = annualFormState(makeAdjustedClose());
    expect(state.opening).toBe('adjusted_parent');
    expect(schema.safeParse(state).success).toBe(true);
    for (const parentId of [undefined, 3, 10])
      expect(schema.safeParse({ ...state, parentId }).success).toBe(false);
    for (const field of ['costsCsv', 'positionsCsv', 'openingChangeReason'])
      expect(schema.safeParse({ ...state, [field]: ' \t\n' }).success).toBe(false);
    const reason = `${'A'.repeat(1999)}𐐀`;
    expect(schema.safeParse({ ...state, openingChangeReason: reason }).success).toBe(true);
    expect(schema.safeParse({ ...state, openingChangeReason: `${reason}B` }).success).toBe(false);
    expect(annualFormSchema([{ ...current, identifier: 9 }, current]).safeParse(state).success).toBe(false);
  });

  it('should preserve corrected openings on quick edits and omit hidden inputs when switching back to any ordinary mode', () => {
    const { inputs } = makeAdjustedClose();
    const state = annualFormState({ adjustment: { ref: 'event_123' }, inputs });
    const overrides = [{ reason: 'Correct event', ref: 'event_123', treatment: 'grant' as const }];
    state.overrides = overrides;
    expect(annualPayload(state, inputs, 12)).toStrictEqual({ ...inputs, compareTo: 12, overrides });
    const base = { compareTo: 12, overrides, year: 2025 };
    state.opening = 'parent';
    expect(annualPayload(state, inputs, 12)).toStrictEqual({ ...base, parentId: 7 });
    state.opening = 'csv';
    expect(annualPayload(state, inputs, 12)).toStrictEqual({
      ...base,
      allowOpeningRounding: true,
      costsCsv: inputs.costsCsv,
      positionsCsv: inputs.positionsCsv,
    });
    state.opening = 'zero';
    expect(annualPayload(state, inputs, 12)).toStrictEqual(base);
    expect(inputs).toStrictEqual(makeAdjustedClose().inputs);
  });

  it('should retain only confirmed decisions on revision and omit imported records on rollover or removal', () => {
    const confirmed = {
      kusama: [makeKusama(), makeKusamaExtrinsic()],
      payments: [makePayment({ address: ' Account label  ', ref: '  event_123 ' })],
      year: 2025,
    };
    const inputs = {
      ...confirmed,
      kusamaAddress: 'Temporary filter',
      kusamaFiles: [{ csv: 'temporary activity', kind: 'relay' }],
      paymentColumn: 'Column',
      paymentsCsv: 'temporary payments',
    };
    const state = annualFormState({ inputs });
    expect(annualPayload(state, inputs, 12)).toStrictEqual({ ...confirmed, compareTo: 12 });
    const draft = nextYear(makeAnnualDetail({ approved: true, inputs }));
    assert(draft);
    expect(annualPayload(annualFormState(draft), draft.inputs)).toEqual({ parentId: 12, policy: 'cost', year: 2026 });
    state.payments = [];
    state.kusama = [];
    expect(annualPayload(state, inputs, 12)).toStrictEqual({ compareTo: 12, year: 2025 });
    expect(inputs.payments).toHaveLength(1);
    expect(inputs.kusama).toHaveLength(2);
  });

  it('should require a canonical extrinsic index on every non-reward and omit it on staking rewards', () => {
    const schema = annualFormSchema([]);
    const state = annualFormState({ inputs: { year: 2025 } });
    const reward = makeKusama();
    expect(schema.safeParse({ ...state, kusama: [reward] }).success).toBe(true);
    for (const extrinsicIndex of [null, '', '120-3'])
      expect(schema.safeParse({ ...state, kusama: [{ ...reward, extrinsicIndex }] }).success).toBe(false);
    for (const kind of ['fee', 'grant', 'receipt', 'send'] as const) {
      const record = makeKusamaExtrinsic({ kind });
      expect(schema.safeParse({ ...state, kusama: [record] }).success).toBe(true);
      for (const extrinsicIndex of [undefined, null, '', '0120-3', '120-03', '120--1', '120.3', ' 120-3', '123456789012345678901-3', 120])
        expect(schema.safeParse({ ...state, kusama: [{ ...record, extrinsicIndex }] }).success).toBe(false);
    }
  });

  it('should block repeated receipt references and payment transactions across sources and respect CSV quoting', () => {
    const schema = annualFormSchema([]);
    const state = annualFormState({ inputs: { payments: [makePayment()], year: 2025 } });
    const other = makePayment({ ref: 'another_ref', txHash: '0x5678' });
    expect(schema.safeParse({ ...state, payments: [...state.payments, other] }).success).toBe(true);
    for (const duplicate of [makePayment({ ref: 'another_ref' }), makePayment({ txHash: '0x5678' })])
      expect(schema.safeParse({ ...state, payments: [...state.payments, duplicate] }).success).toBe(false);
    expect(schema.safeParse({ ...state, overrides: [{ reason: 'Reason', ref: 'event_123', treatment: 'income' }] }).success).toBe(false);
    const settlement = makeAnnualInputs().settlements?.[0];
    assert(settlement);
    expect(schema.safeParse({ ...state, settlements: [{ ...settlement, ref: 'event_123' }] }).success).toBe(false);
    state.overridesCsv = 'ref,treatment,reason\r\n"other_ref",income,"First line, ""quoted""\nevent_123,income,still the reason"';
    expect(schema.safeParse(state).success).toBe(true);
    state.overridesCsv += '\r\n"event_123",grant,Another reason';
    expect(schema.safeParse(state).success).toBe(false);
    state.overridesCsv = '\u{FEFF}treatment,reason,ref\rgrant,12" display,another_ref\rincome,One more,event_123';
    expect(schema.safeParse(state).success).toBe(false);
  });

  it('should enforce year boundaries and keep separate fees and sends for the same Kusama transaction', () => {
    const schema = annualFormSchema([]);
    const fee = makeKusamaExtrinsic({ kind: 'fee', reference: '0xfee' });
    const state = annualFormState({ inputs: { kusama: [fee, { ...fee, kind: 'send' }, makeKusama()], payments: [makePayment()], year: 2025 } });
    expect(schema.safeParse(state).success).toBe(true);
    expect(schema.safeParse({ ...state, kusama: [...state.kusama, makeKusama({ reference: '200-9?event=200-10' })] }).success).toBe(false);
    expect(schema.safeParse({ ...state, kusama: [...state.kusama, fee] }).success).toBe(false);
    expect(schema.safeParse({ ...state, payments: [makePayment({ timestamp: closingTimestamp(2025) })] }).success).toBe(false);
    expect(schema.safeParse({ ...state, kusama: [makeKusama({ timestamp: closingTimestamp(2024) - 1 })] }).success).toBe(false);
  });

  it('should distinguish case-sensitive Solana signatures and compare numeric reward indices without rounding', () => {
    const schema = annualFormSchema([]);
    const state = annualFormState({ inputs: { year: 2025 } });
    const payments = [makePayment({ location: 'solana', txHash: 'SignA' }), makePayment({ location: 'solana', ref: 'other', txHash: 'Signa' })];
    expect(schema.safeParse({ ...state, payments }).success).toBe(true);
    const kusama = [makeKusama({ reference: '200-4?event=2000000000000000001-4' }), makeKusama({ reference: '200-4?event=2000000000000000002-4' })];
    expect(schema.safeParse({ ...state, kusama }).success).toBe(true);
    kusama.push(makeKusama({ reference: '200-5?event=02000000000000000001-04' }));
    expect(schema.safeParse({ ...state, kusama }).success).toBe(false);
  });

  it('should compare only against a positive integer source ID in the same year, ignoring a saved comparison', () => {
    const inputs = { compareTo: 4, extraField: 'keep_me', year: 2025 };
    const state = annualFormState({ inputs });
    for (const id of [undefined, 0, -1, 1.5, Number.MAX_SAFE_INTEGER + 1])
      expect(annualPayload(state, inputs, id)).toStrictEqual({ extraField: 'keep_me', year: 2025 });
    state.year = '2024';
    expect(annualPayload(state, inputs, 12)).toStrictEqual({ extraField: 'keep_me', year: 2024 });
    state.year = '2025';
    expect(annualPayload(state, inputs, 12)).toStrictEqual({ ...inputs, compareTo: 12 });
    expect(inputs.compareTo).toBe(4);
  });

  it('should preserve saved parameters, decimal precision, CSV line endings and unknown input fields without sharing editable rows', () => {
    const inputs = { ...makeAnnualInputs(), extraField: 'keep_me' };
    const state = annualFormState({ inputs });
    expect(state.prices[0].timestamp).toBe('2026-01-01T00:00:00');
    expect(annualPayload(state, inputs)).toStrictEqual(inputs);
    state.prices[0].price = '2';
    state.overrides[0].reason = 'New reason';
    state.mappings[0].asset = 'New asset';
    state.rules[0].contains = 'New condition';
    state.settlements[0].bookedEur = '0';
    expect(inputs).toStrictEqual({ ...makeAnnualInputs(), extraField: 'keep_me' });
  });

  it('should round-trip large mapping lists without creating hundreds of asset pickers, and retain explicit CSV flags', () => {
    const inputs = {
      ...makeAnnualInputs(),
      allowOpeningRounding: false,
      mappings: Array.from({ length: 400 }, (_, i) => ({ asset: `asset_${i}`, pool: 'ETH' })),
      pricesCsv: 'asset,timestamp,price,reason\r\nETH,1735689600,19.0500,Quote',
      principalProtocols: ['spark', 'aave-v3'],
    };
    const state = annualFormState({ inputs });
    expect(state.mappings).toEqual([]);
    expect(state.mappingsCsv).toContain('asset_399,ETH');
    expect(annualPayload(state, inputs)).toStrictEqual(inputs);
    state.opening = 'parent';
    state.parentId = 32;
    const payload = annualPayload(state, inputs);
    expect(payload.parentId).toBe(32);
    expect(payload).not.toHaveProperty('allowOpeningRounding');
    expect(payload).not.toHaveProperty('positionsCsv');
    expect(payload).not.toHaveProperty('costsCsv');
  });

  it('should retain omissions and clear removed adjustments without resending the original arrays', () => {
    const minimal = { year: 1970 };
    const blank = annualFormState({ inputs: minimal });
    expect(blank).toMatchObject({ opening: 'zero', policy: 'cost', samePoolSwap: 'carry', threshold: '0.05' });
    expect(annualPayload(blank, minimal)).toStrictEqual(minimal);
    const zero = { costsCsv: '', positionsCsv: '', year: 2025 };
    expect(annualPayload(annualFormState({ inputs: zero }), zero)).toStrictEqual(zero);

    const inputs = makeAnnualInputs();
    const state = annualFormState({ inputs });
    state.overrides = [];
    state.mappings = [];
    state.prices = [];
    state.rules = [];
    state.settlements = [];
    state.notes = '';
    state.adjustmentsCsv = '';
    expect(annualPayload(state, inputs)).toStrictEqual({
      ...inputs,
      adjustmentsCsv: '',
      mappings: [],
      notes: '',
      overrides: [],
      prices: [],
      rules: [],
      settlements: [],
    });
  });

  it('should require one explicit approved parent for the previous UTC year, independent of list order', () => {
    const revisions = [
      makeAnnualSummary({ approved: true, identifier: 11, year: 2023 }),
      makeAnnualSummary({ approved: false, identifier: 12, year: 2024 }),
      makeAnnualSummary({ approved: true, identifier: 13, year: 2024 }),
      makeAnnualSummary({ approved: true, identifier: 14, year: 2024 }),
    ];
    expect(latestApproval(revisions.reverse(), 2024)?.identifier).toBe(14);
    const schema = annualFormSchema(revisions);
    const state = annualFormState({ inputs: { parentId: 14, year: 2025 } });
    expect(schema.safeParse(state).success).toBe(true);
    for (const parentId of [11, 12, 13, undefined])
      expect(schema.safeParse({ ...state, parentId }).success).toBe(false);
  });

  it('should follow every preceding approval and stop at an independent opening, regardless of revision order', () => {
    const root = makeAnnualSummary({ approved: true, identifier: 1, year: 2022 });
    const first = makeAnnualSummary({ approved: true, identifier: 2, parentId: 1, year: 2023 });
    const second = makeAnnualSummary({ approved: true, identifier: 3, parentId: 2, year: 2024 });
    const draft = makeAnnualSummary({ identifier: 4, parentId: 3 });
    const replacement = makeAnnualSummary({ approved: true, identifier: 5, year: 2022 });
    const revisions = [replacement, draft, first, root, second, makeAnnualSummary({ identifier: 6, year: 2022 })];
    expect(revisionConflict(revisions, draft)).toEqual({ identifier: 5, year: 2022 });
    expect(latestApproval(revisions, 2024)).toBeUndefined();
    const state = annualFormState({ inputs: { parentId: 3, year: 2025 } });
    const schema = annualFormSchema(revisions);
    expect(schema.safeParse(state).success).toBe(false);
    expect(schema.safeParse({ ...state, opening: 'zero' }).success).toBe(true);
    expect(schema.safeParse({ ...state, costsCsv: 'costs', opening: 'csv', positionsCsv: 'positions' }).success).toBe(true);

    const independent = makeAnnualSummary({ approved: true, identifier: 7, year: 2024 });
    const repaired = [...revisions, independent];
    expect(revisionConflict(repaired, draft)).toEqual({ identifier: 7, year: 2024 });
    expect(annualFormSchema(repaired).safeParse({ ...state, parentId: 7 }).success).toBe(true);
  });

  it('should block a missing or unapproved ancestor without falling back to an older branch', () => {
    const missing = makeAnnualSummary({ identifier: 6, year: 2023 });
    const parent = makeAnnualSummary({ approved: true, identifier: 7, parentId: 6, year: 2024 });
    const revisions = [missing, parent, makeAnnualSummary({ approved: true, identifier: 2, year: 2024 })];
    expect(revisionConflict(revisions, parent)).toEqual({ identifier: undefined, year: 2023 });
    expect(latestApproval(revisions, 2024)).toBeUndefined();
    expect(revisionConflict([{ ...missing, approved: true }, parent], parent)).toBeUndefined();
  });

  it('should carry only reusable settings and the approved identifier into the next year', () => {
    const inputs = makeAnnualInputs();
    inputs.allowOpeningRounding = true;
    inputs.compareTo = 4;
    inputs.poolCustody = true;
    inputs.overridesCsv = 'ref,treatment,reason\nevent_456,grant,Program grant';
    inputs.pricesCsv = 'asset,timestamp,price,reason\nETH,1735689600,19,Quote';
    inputs.principalProtocols = ['spark', 'aave-v3'];
    const detail = makeAnnualDetail({ inputs, policy: 'lower_of_cost' });
    expect(nextYear(detail)).toBeUndefined();
    expect(nextYear({ ...detail, approved: true, year: 2099 })).toBeUndefined();
    const draft = nextYear({ ...detail, approved: true });
    assert(draft);
    expect(draft.inputs).toEqual({
      mappings: inputs.mappings,
      parentId: 12,
      policy: 'lower_of_cost',
      poolCustody: true,
      principalProtocols: ['spark', 'aave-v3'],
      rules: inputs.rules,
      samePoolSwap: 'market',
      threshold: '0.0500',
      year: 2026,
    });
  });

  it('should prefill the selected event or price without duplicating an existing adjustment', () => {
    const inputs = makeAnnualInputs();
    const state = annualFormState({ adjustment: { ref: 'event_123' }, inputs });
    expect(state.overrides).toEqual(inputs.overrides);
    expect(annualFormState({ adjustment: { asset: 'ETH', timestamp: closingTimestamp(2025) }, inputs }).prices).toHaveLength(1);
    expect(annualFormState({ adjustment: { ref: 'event_456' }, inputs }).overrides[1]).toEqual({ reason: '', ref: 'event_456' });
    expect(annualFormState({ adjustment: { asset: 'BTC', timestamp: 0 }, inputs: { year: 1970 } }).prices[0])
      .toEqual({ asset: 'BTC', price: '', reason: '', timestamp: '1970-01-01T00:00:00' });
  });

  it.each([
    ['1969', '0.05', false],
    ['1970', '0', true],
    ['2099', '1', true],
    ['2100', '0.05', false],
    ['2025', '1.000000000000000000000001', false],
    ['2025', '-0.001', false],
    ['2025', '.05', true],
  ])('should validate year %s and threshold %s', (year, threshold, valid) => {
    const state = annualFormState({ inputs: { year: 2025 } });
    expect(annualFormSchema([]).safeParse({ ...state, threshold, year }).success).toBe(valid);
  });

  it('should accept closing prices at exactly next January 1 midnight and reject times outside the year', () => {
    const state = annualFormState({ inputs: makeAnnualInputs() });
    const schema = annualFormSchema([]);
    expect(schema.safeParse(state).success).toBe(true);
    for (const value of ['2026-01-01T00:00:01', '2024-12-31T23:59:59', '']) {
      state.prices[0].timestamp = value;
      expect(schema.safeParse(state).success).toBe(false);
    }
    state.prices[0].timestamp = '2025-01-01T00:00';
    expect(schema.safeParse(state).success).toBe(true);
    expect(annualPayload(state, makeAnnualInputs()).prices?.[0].timestamp).toBe(1735689600);
  });

  it('should validate distinct references, asset mappings and price times with field-level errors', () => {
    const inputs: AnnualInputs = makeAnnualInputs();
    const state = annualFormState({ inputs });
    state.mappings.push({ ...state.mappings[0] });
    state.prices.push({ ...state.prices[0], timestamp: '2026-01-01T00:00' });
    state.overrides.push({ ...state.overrides[0] });
    state.settlements.push({ ...state.settlements[0] });
    const result = annualFormSchema([]).safeParse(state);
    assert(!result.success);
    expect(result.error.issues.map(issue => issue.path.join('.')).sort()).toEqual([
      'mappings.1.asset',
      'overrides.1.ref',
      'prices.1.timestamp',
      'settlements.1.ref',
    ]);
  });
});
