import { bigNumberify } from '@rotki/common';
import { z, type ZodType } from 'zod';
import { parseNumericInput } from '@/modules/core/common/data/bignumbers';

/**
 * The setting controls hold exactly one field, and both the baked schemas here and any schema a
 * caller passes in address it under this key.
 */
export const SETTING_FIELD = 'value';

/** The one field a setting control validates. Its input is always the raw string from the field. */
export interface SettingFieldState {
  value: string;
}

export interface TextSettingRules {
  required?: boolean;
  maxLength?: number;
  /**
   * Already-translated messages rather than i18n keys: the range messages interpolate their own
   * bounds, which a bare key cannot carry. The form core passes anything that is not a key through
   * untouched.
   */
  messages: {
    required?: string;
    maxLength?: string;
  };
}

export interface NumberSettingRules {
  required?: boolean;
  min?: number;
  max?: number;
  /** See `TextSettingRules.messages`. `between` is used when both bounds are given. */
  messages: {
    required?: string;
    min?: string;
    max?: string;
    between?: string;
  };
}

export interface DecimalSettingRules {
  required?: boolean;
  min?: string | number;
  /** See `TextSettingRules.messages`. */
  messages: {
    required?: string;
    invalid?: string;
    min?: string;
  };
}

const SIGNED_DECIMAL_PATTERN = /^-?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?$/;

/** Vuelidate treats a whitespace-only string as empty; keep that so nothing changes under the user. */
function isBlank(value: string): boolean {
  return value.trim() === '';
}

/** The rules alone, for forms that hold a text field among others rather than a lone setting. */
export function textSettingField(rules: TextSettingRules): ZodType<string> {
  const { maxLength, messages, required = false } = rules;

  return z.string().superRefine((value, ctx) => {
    if (isBlank(value)) {
      if (required)
        ctx.addIssue({ code: 'custom', message: messages.required });

      return;
    }

    if (maxLength !== undefined && value.length > maxLength)
      ctx.addIssue({ code: 'custom', message: messages.maxLength });
  });
}

export function textSettingSchema(rules: TextSettingRules): ZodType {
  return z.object({
    value: textSettingField(rules),
  });
}

/**
 * The message for a value that is outside its bounds, or `undefined` when it is within them. Two
 * bounds report one `between` message rather than a separate min and max.
 */
function rangeMessage(numeric: number, rules: NumberSettingRules): string | undefined {
  const { max, messages, min } = rules;

  if (min !== undefined && max !== undefined)
    return numeric < min || numeric > max ? messages.between : undefined;

  if (min !== undefined)
    return numeric < min ? messages.min : undefined;

  if (max !== undefined)
    return numeric > max ? messages.max : undefined;

  return undefined;
}

/** The rules alone, for forms that hold a numeric field among others rather than a lone setting. */
export function numberSettingField(rules: NumberSettingRules): ZodType<string> {
  const { messages, required = true } = rules;

  return z.string().superRefine((value, ctx) => {
    if (isBlank(value)) {
      if (required)
        ctx.addIssue({ code: 'custom', message: messages.required });

      return;
    }

    const numeric = Number(value);
    if (Number.isNaN(numeric)) {
      ctx.addIssue({ code: 'custom', message: messages.required });
      return;
    }

    const message = rangeMessage(numeric, rules);
    if (message !== undefined)
      ctx.addIssue({ code: 'custom', message });
  });
}

export function numberSettingSchema(rules: NumberSettingRules): ZodType {
  return z.object({
    value: numberSettingField(rules),
  });
}

/**
 * Validates a decimal setting without IEEE-754 float coercion, preserving arbitrary precision
 * (e.g. `0.000000000000000001` or `1e-18`).
 */
function decimalSettingField(rules: DecimalSettingRules): ZodType<string> {
  const { messages, min, required = true } = rules;

  return z.string().superRefine((value, ctx) => {
    if (isBlank(value)) {
      if (required)
        ctx.addIssue({ code: 'custom', message: messages.required });

      return;
    }

    const trimmed = value.trim();
    if (!SIGNED_DECIMAL_PATTERN.test(trimmed)) {
      ctx.addIssue({ code: 'custom', message: messages.invalid });
      return;
    }

    const parsed = parseNumericInput(trimmed);
    if (parsed === undefined) {
      ctx.addIssue({ code: 'custom', message: messages.invalid });
      return;
    }

    if (min !== undefined) {
      const minValue = bigNumberify(min);
      if (parsed.isLessThan(minValue) || (minValue.isZero() && trimmed.startsWith('-')))
        ctx.addIssue({ code: 'custom', message: messages.min });
    }
  });
}

export function decimalSettingSchema(rules: DecimalSettingRules): ZodType {
  return z.object({
    value: decimalSettingField(rules),
  });
}
