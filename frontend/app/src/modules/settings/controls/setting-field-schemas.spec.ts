import { describe, expect, it } from 'vitest';
import {
  decimalSettingSchema,
  numberSettingSchema,
  textSettingSchema,
} from '@/modules/settings/controls/setting-field-schemas';

function messagesOf(schema: ReturnType<typeof textSettingSchema>, value: string): string[] {
  const result = schema.safeParse({ value });
  return result.success ? [] : result.error.issues.map(issue => issue.message);
}

describe('textSettingSchema', () => {
  const messages = { maxLength: 'too long', required: 'needed' };

  it('should accept any value when nothing is required', () => {
    expect(messagesOf(textSettingSchema({ messages }), '')).toStrictEqual([]);
  });

  it('should reject a blank value when required, whitespace alone included', () => {
    const schema = textSettingSchema({ messages, required: true });

    expect(messagesOf(schema, '')).toStrictEqual(['needed']);
    expect(messagesOf(schema, '   ')).toStrictEqual(['needed']);
    expect(messagesOf(schema, 'a')).toStrictEqual([]);
  });

  it('should reject a value over the maximum length', () => {
    const schema = textSettingSchema({ maxLength: 3, messages });

    expect(messagesOf(schema, 'abcd')).toStrictEqual(['too long']);
    expect(messagesOf(schema, 'abc')).toStrictEqual([]);
  });

  it('should not report a length error for an optional blank value, which would read as "too long" on an empty field', () => {
    expect(messagesOf(textSettingSchema({ maxLength: 3, messages }), '')).toStrictEqual([]);
  });
});

describe('numberSettingSchema', () => {
  const messages = { between: 'out of range', max: 'too big', min: 'too small', required: 'needed' };

  it('should reject a blank value by default', () => {
    expect(messagesOf(numberSettingSchema({ messages }), '')).toStrictEqual(['needed']);
  });

  it('should accept a blank value when not required', () => {
    expect(messagesOf(numberSettingSchema({ messages, required: false }), '')).toStrictEqual([]);
  });

  it('should reject a value below the minimum', () => {
    const schema = numberSettingSchema({ messages, min: 2 });

    expect(messagesOf(schema, '1')).toStrictEqual(['too small']);
    expect(messagesOf(schema, '2')).toStrictEqual([]);
  });

  it('should reject a value above the maximum', () => {
    const schema = numberSettingSchema({ max: 5, messages });

    expect(messagesOf(schema, '6')).toStrictEqual(['too big']);
    expect(messagesOf(schema, '5')).toStrictEqual([]);
  });

  it('should report the between message when both bounds are given', () => {
    const schema = numberSettingSchema({ max: 5, messages, min: 2 });

    expect(messagesOf(schema, '1')).toStrictEqual(['out of range']);
    expect(messagesOf(schema, '6')).toStrictEqual(['out of range']);
    expect(messagesOf(schema, '3')).toStrictEqual([]);
  });

  it('should reject a value that is not a number', () => {
    expect(messagesOf(numberSettingSchema({ messages, min: 1 }), 'abc')).toStrictEqual(['needed']);
  });
});

describe('decimalSettingSchema', () => {
  const messages = {
    invalid: 'not a decimal',
    max: 'too big',
    maxDecimalPlaces: 'too precise',
    min: 'too small',
    required: 'needed',
  };

  it('should reject a blank value by default', () => {
    const schema = decimalSettingSchema({ messages, min: 0 });

    expect(messagesOf(schema, '')).toStrictEqual(['needed']);
    expect(messagesOf(schema, '   ')).toStrictEqual(['needed']);
  });

  it('should accept a blank value when not required', () => {
    expect(messagesOf(decimalSettingSchema({ messages, min: 0, required: false }), '')).toStrictEqual([]);
  });

  it.each([
    '0',
    '0.0',
    '0.000000000000000001',
    '1e-18',
    '1E-18',
    '2.5e-76',
    '0.000000000001',
    '0.000001',
    '.5',
    '100',
    ' 0.001 ',
  ])('should accept non-negative decimal %s', (value) => {
    const schema = decimalSettingSchema({ messages, min: 0 });

    expect(messagesOf(schema, value)).toStrictEqual([]);
  });

  it.each([
    '-0',
    '-0.000000000000000001',
    '-1e-18',
    '-1',
  ])('should reject negative decimal %s when min is 0', (value) => {
    const schema = decimalSettingSchema({ messages, min: 0 });

    expect(messagesOf(schema, value)).toStrictEqual(['too small']);
  });

  it.each([
    '1.000000000000000001',
    '2',
    '100',
    '1e1000000',
  ])('should reject decimal %s above max', (value) => {
    const schema = decimalSettingSchema({ max: 1, messages, min: 0 });

    expect(messagesOf(schema, value)).toStrictEqual(['too big']);
  });

  it('should accept decimal equal to max', () => {
    const schema = decimalSettingSchema({ max: 1, messages, min: 0 });

    expect(messagesOf(schema, '1')).toStrictEqual([]);
    expect(messagesOf(schema, '1.0')).toStrictEqual([]);
  });

  it('should report the between message when both bounds and between message are given', () => {
    const schema = decimalSettingSchema({
      max: 1,
      messages: { ...messages, between: 'out of range' },
      min: 0,
    });

    expect(messagesOf(schema, '-1')).toStrictEqual(['out of range']);
    expect(messagesOf(schema, '1e1000000')).toStrictEqual(['out of range']);
    expect(messagesOf(schema, '0.5')).toStrictEqual([]);
  });

  it.each([
    '0',
    '0e-999999',
    '1',
    '1e-18',
    '2.5e-76',
    '2.5e-77',
    '1e-78',
    '1.000e-78',
  ])('should accept %s within maxDecimalPlaces', (value) => {
    const schema = decimalSettingSchema({ max: 1, maxDecimalPlaces: 78, messages, min: 0 });

    expect(messagesOf(schema, value)).toStrictEqual([]);
  });

  it.each([
    '1e-79',
    '2.5e-78',
    '1e-999999',
    '1e-99999999999',
    `0.${'1'.repeat(79)}`,
  ])('should reject %s exceeding maxDecimalPlaces', (value) => {
    const schema = decimalSettingSchema({ max: 1, maxDecimalPlaces: 78, messages, min: 0 });

    expect(messagesOf(schema, value)).toStrictEqual(['too precise']);
  });

  it.each([
    'abc',
    'NaN',
    'Infinity',
    '-Infinity',
    '0x10',
    '1.',
    '1e-',
    '1.2.3',
    '1e99999999999',
    '1e-99999999999',
  ])('should reject malformed or non-finite input %s', (value) => {
    const schema = decimalSettingSchema({ messages, min: 0 });

    expect(messagesOf(schema, value)).toStrictEqual(['not a decimal']);
  });
});
