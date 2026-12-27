import type { RoundingType } from '@/modules/assets/amount-display/types';
import { BigNumber, bigNumberify } from '@rotki/common';
import { get } from '@vueuse/shared';
import { computed, type ComputedRef, type MaybeRefOrGetter, toValue } from 'vue';
import { displayAmountFormatter } from '@/modules/assets/amount-display/amount-formatter';
import { useAmountDisplaySettings } from './use-amount-display-settings';

export interface NumberParts {
  full?: string;
  whole?: string;
  separator?: string;
  leadingZeros?: string;
  significantDigits?: string;
}

export interface AmountFormatterOptions {
  value: MaybeRefOrGetter<BigNumber>;
  integer?: MaybeRefOrGetter<boolean>;
  /**
   * Fixed number of decimal places to render, overriding the user's floating-precision setting.
   * When set, abbreviation and subscript notation are disabled so values stay column-aligned.
   */
  decimals?: MaybeRefOrGetter<number | undefined>;
  /** Keep large values in decimal notation when individual digits need to line up. */
  noExponential?: MaybeRefOrGetter<boolean>;
  /**
   * Which rounding mode to use from frontend settings.
   * - 'value' (default): Uses valueRoundingMode setting (typically ROUND_DOWN)
   * - 'amount': Uses amountRoundingMode setting (typically ROUND_UP)
   */
  rounding?: MaybeRefOrGetter<RoundingType>;
  /** Leave out the `<` or `>` that marks a rounded value; the tooltip still shows it exactly. */
  noRoundingMark?: MaybeRefOrGetter<boolean>;
}

export interface AmountFormatterReturn {
  renderedValue: ComputedRef<string>;
  tooltip: ComputedRef<string | null>;
  comparisonSymbol: ComputedRef<'' | '<' | '>'>;
  shouldUseSubscript: ComputedRef<boolean>;
  numberParts: ComputedRef<NumberParts>;
  isNaN: ComputedRef<boolean>;
  showExponential: ComputedRef<boolean>;
  abbreviate: ComputedRef<boolean>;
}

/**
 * The most decimals the full-value tooltip shows.
 *
 * @remarks
 * 27 is the highest precision of any known token, so a balance always fits whole. Longer values are
 * derived ones, such as an amount times a price.
 */
const TOOLTIP_MAX_DECIMALS = 27;

/**
 * Formats a value in full for the tooltip, cut at {@link TOOLTIP_MAX_DECIMALS}.
 *
 * @remarks
 * A cut value is truncated rather than rounded and ends in an ellipsis, so the digits shown are the
 * value's own. Copying still takes the exact value.
 */
function formatTooltipValue(value: BigNumber): string {
  if ((value.decimalPlaces() ?? 0) <= TOOLTIP_MAX_DECIMALS)
    return value.toFormat(value.decimalPlaces() ?? 0);

  const shown = value.decimalPlaces(TOOLTIP_MAX_DECIMALS, BigNumber.ROUND_DOWN);
  return `${shown.toFormat(shown.decimalPlaces() ?? 0)}…`;
}

function fixExponentialSeparators(value: string, thousands: string, decimals: string): string {
  if (!(thousands !== ',' || decimals !== '.')) {
    return value;
  }

  return value.replace(/[,.]/g, ($1) => {
    if ($1 === ',') {
      return thousands;
    }
    if ($1 === '.') {
      return decimals;
    }
    return $1;
  });
}

export function useAmountFormatter(options: AmountFormatterOptions): AmountFormatterReturn {
  const { decimals, integer = false, noExponential = false, noRoundingMark = false, rounding = 'value', value } = options;

  const {
    abbreviateNumber,
    amountRoundingMode,
    decimalSeparator,
    floatingPrecision,
    minimumDigitToBeAbbreviated,
    subscriptDecimals,
    thousandSeparator,
    valueRoundingMode,
  } = useAmountDisplaySettings();

  const displayValue = computed<BigNumber>(() => toValue(value));

  const isNaN = computed<boolean>(() => get(displayValue).isNaN());

  const decimalPlaces = computed<number>(() => get(displayValue).decimalPlaces() ?? 0);

  /** A fixed precision the caller asked for, typically to align a column of amounts. */
  const fixedDecimals = computed<number | undefined>(() => toValue(decimals));

  /** The precision actually rendered: the caller's override, else 0 for integers, else the setting. */
  const effectivePrecision = computed<number>(() => {
    if (toValue(integer))
      return 0;
    return get(fixedDecimals) ?? get(floatingPrecision);
  });

  const showExponential = computed<boolean>(() => !toValue(noExponential) && get(displayValue).gt(1e18));

  const abbreviate = computed<boolean>(
    () => get(fixedDecimals) === undefined
      && get(abbreviateNumber)
      && get(displayValue).gte(10 ** (get(minimumDigitToBeAbbreviated) - 1)),
  );

  /** Suppressed under a fixed precision, so a column of amounts stays aligned. */
  const subscriptEnabled = computed<boolean>(() => get(fixedDecimals) === undefined && get(subscriptDecimals));

  const roundingMode = computed(() => (toValue(rounding) === 'amount' ? get(amountRoundingMode) : get(valueRoundingMode)));

  const renderedValue = computed<string>(() => {
    const floatingPrecisionUsed = get(effectivePrecision);

    if (get(isNaN)) {
      return '-';
    }

    if (get(showExponential) && !get(abbreviate)) {
      return fixExponentialSeparators(
        get(displayValue).toExponential(floatingPrecisionUsed, get(subscriptDecimals) ? undefined : get(roundingMode)),
        get(thousandSeparator),
        get(decimalSeparator),
      );
    }

    return displayAmountFormatter.format(
      get(displayValue),
      floatingPrecisionUsed,
      get(thousandSeparator),
      get(decimalSeparator),
      get(subscriptDecimals) ? undefined : get(roundingMode),
      get(abbreviate),
    );
  });

  const tooltip = computed<string | null>(() => {
    if (get(decimalPlaces) > get(effectivePrecision) || get(showExponential) || get(abbreviate)) {
      return formatTooltipValue(get(displayValue));
    }
    return null;
  });

  const comparisonSymbol = computed<'' | '<' | '>'>(() => {
    if (get(subscriptDecimals) || toValue(noRoundingMark)) {
      return '';
    }

    const val = get(displayValue);
    const precision = get(effectivePrecision);
    const mode = get(roundingMode);
    const showMark = mode === BigNumber.ROUND_UP || (mode === BigNumber.ROUND_DOWN && val.abs().lt(1));
    if (!showMark || get(decimalPlaces) <= precision) {
      return '';
    }

    const rounded = val.decimalPlaces(precision, mode);
    return val.lt(rounded) ? '<' : '>';
  });

  /**
   * How many leading zeros the fractional part has, for a value strictly between 0 and 1.
   *
   * @remarks
   * Zero for anything else, including negatives and NaN. This is what decides whether subscript
   * notation is worth using: below two, the notation costs more characters than it saves.
   */
  const subscriptLeadingZeros = computed<number>(() => {
    const val = get(displayValue);
    if (!val.lt(1) || !val.gt(0) || val.isZero() || val.isNaN()) {
      return 0;
    }

    const decimalPart = val.toFormat(val.decimalPlaces() ?? 0).split(get(decimalSeparator))[1] ?? '';
    return decimalPart.match(/^0+/)?.[0]?.length ?? 0;
  });

  const shouldUseSubscript = computed<boolean>(() =>
    get(subscriptEnabled)
    && !get(showExponential)
    && !get(abbreviate)
    && get(subscriptLeadingZeros) >= 2,
  );

  const numberParts = computed<NumberParts>(() => {
    if (!get(shouldUseSubscript)) {
      return { full: get(renderedValue) };
    }

    const val = get(displayValue);
    const precision = toValue(integer) ? 0 : get(floatingPrecision);
    const [wholePart, decimalPart = ''] = val.toFormat(val.decimalPlaces() ?? 0).split(get(decimalSeparator));

    if (!decimalPart || wholePart !== '0') {
      return { full: get(renderedValue) };
    }

    const match = decimalPart.match(/^(0+)(\d+)$/);
    if (!match) {
      return { full: get(renderedValue) };
    }

    const [, zeros, significantPart] = match;
    const zeroCount = zeros.length;

    let digits: string;
    if (significantPart.length > precision) {
      digits = displayAmountFormatter.format(
        bigNumberify(`0.${significantPart}`),
        precision,
        get(thousandSeparator),
        get(decimalSeparator),
        undefined,
        false,
      ).split(get(decimalSeparator))[1];
    }
    else {
      digits = significantPart;
    }

    return {
      leadingZeros: zeroCount.toString(),
      separator: get(decimalSeparator),
      significantDigits: digits || significantPart[0],
      whole: wholePart,
    };
  });

  return {
    abbreviate,
    comparisonSymbol,
    isNaN,
    numberParts,
    renderedValue,
    shouldUseSubscript,
    showExponential,
    tooltip,
  };
}
