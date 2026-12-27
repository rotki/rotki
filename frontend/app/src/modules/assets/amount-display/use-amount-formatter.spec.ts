import { BigNumber, bigNumberify } from '@rotki/common';
import { updateGeneralSettings } from '@test/utils/general-settings';
import { get, set } from '@vueuse/shared';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it } from 'vitest';
import { ref } from 'vue';
import { useAmountFormatter } from '@/modules/assets/amount-display/use-amount-formatter';
import { useSettingsRepo } from '@/modules/settings/settings-repo';

describe('modules/amount-display/composables/use-amount-formatter', () => {
  beforeEach(() => {
    setActivePinia(createPinia());

    const frontendStore = useSettingsRepo();

    updateGeneralSettings({ uiFloatingPrecision: 2 });

    frontendStore.updateFrontend({
      abbreviateNumber: false,
      amountRoundingMode: BigNumber.ROUND_DOWN,
      decimalSeparator: '.',
      minimumDigitToBeAbbreviated: 4,
      subscriptDecimals: false,
      thousandSeparator: ',',
      valueRoundingMode: BigNumber.ROUND_DOWN,
    });
  });

  describe('renderedValue', () => {
    it('should format a simple number correctly', () => {
      const value = ref(bigNumberify(1234.5678));
      const formatter = useAmountFormatter({ value });

      expect(get(formatter.renderedValue)).toBe('1,234.56');
    });

    it('should return "-" for NaN values', () => {
      const value = ref(bigNumberify(NaN));
      const formatter = useAmountFormatter({ value });

      expect(get(formatter.renderedValue)).toBe('-');
      expect(get(formatter.isNaN)).toBe(true);
    });

    it('should format integer values when integer option is true', () => {
      const value = ref(bigNumberify(1234.5678));
      const formatter = useAmountFormatter({ integer: true, value });

      expect(get(formatter.renderedValue)).toBe('1,234');
    });

    it('should handle exponential notation for large numbers', () => {
      const value = ref(bigNumberify('1e20'));
      const formatter = useAmountFormatter({ value });

      expect(get(formatter.showExponential)).toBe(true);
      expect(get(formatter.renderedValue)).toContain('e');
    });

    it('should keep all integer digits on request without changing the default for other amounts', () => {
      const value = bigNumberify('2000000000000000001');
      const noExponential = ref<boolean>(true);
      const comparison = useAmountFormatter({ decimals: 0, noExponential, value });
      const standard = useAmountFormatter({ decimals: 0, value });
      expect(get(comparison.showExponential)).toBe(false);
      expect(get(comparison.renderedValue)).toBe('2,000,000,000,000,000,001');
      expect(get(standard.renderedValue)).toBe('2e+18');
      set(noExponential, false);
      expect(get(comparison.renderedValue)).toBe(get(standard.renderedValue));
    });
  });

  describe('tooltip', () => {
    it('should return null when no truncation occurs', () => {
      const value = ref(bigNumberify(1.12));
      const formatter = useAmountFormatter({ value });

      expect(get(formatter.tooltip)).toBeNull();
    });

    it('should return full value when decimals are truncated', () => {
      const value = ref(bigNumberify(1.123456));
      const formatter = useAmountFormatter({ value });

      expect(get(formatter.tooltip)).toBe('1.123456');
    });

    it('should keep a 27 decimal token amount whole', () => {
      const value = ref(bigNumberify('0.123456789012345678901234567'));
      const formatter = useAmountFormatter({ value });

      expect(get(formatter.tooltip)).toBe('0.123456789012345678901234567');
    });

    it('should cut a longer value at 27 decimals and mark it with an ellipsis', () => {
      const value = ref(bigNumberify('50925.719475698983978012510137167000892776470686255575253434'));
      const formatter = useAmountFormatter({ value });

      expect(get(formatter.tooltip)).toBe('50,925.719475698983978012510137167…');
    });

    it('should truncate the cut value instead of rounding it up', () => {
      const value = ref(bigNumberify('0.1234567890123456789012345679999'));
      const formatter = useAmountFormatter({ value });

      expect(get(formatter.tooltip)).toBe('0.123456789012345678901234567…');
    });

    it('should drop the zeros the cut leaves at the end', () => {
      const value = ref(bigNumberify('1.1000000000000000000000000000001'));
      const formatter = useAmountFormatter({ value });

      expect(get(formatter.tooltip)).toBe('1.1…');
    });
  });

  describe('comparisonSymbol', () => {
    it('should return empty string when no hidden decimals', () => {
      const value = ref(bigNumberify(1.12));
      const formatter = useAmountFormatter({ value });

      expect(get(formatter.comparisonSymbol)).toBe('');
    });

    it('should return ">" for small numbers with hidden decimals when rounding down', () => {
      const value = ref(bigNumberify(0.123456));
      const formatter = useAmountFormatter({ value });

      expect(get(formatter.comparisonSymbol)).toBe('>');
    });

    it.each([
      { value: '0.00123', mode: BigNumber.ROUND_UP, symbol: '<', rendered: '0.01' },
      { value: '-0.00123', mode: BigNumber.ROUND_UP, symbol: '>', rendered: '-0.01' },
      { value: '0.00123', mode: BigNumber.ROUND_DOWN, symbol: '>', rendered: '0.00' },
      { value: '-0.00123', mode: BigNumber.ROUND_DOWN, symbol: '<', rendered: '-0.00' },
    ])('should show $symbol $rendered for $value with rounding mode $mode', ({ value, mode, symbol, rendered }) => {
      useSettingsRepo().updateFrontend({ amountRoundingMode: mode });
      const formatter = useAmountFormatter({ rounding: 'amount', value: bigNumberify(value) });

      expect(get(formatter.renderedValue)).toBe(rendered);
      expect(get(formatter.comparisonSymbol)).toBe(symbol);
    });

    it('should leave out the mark when asked, and keep the exact value in the tooltip', () => {
      const value = ref(bigNumberify(0.123456));
      const formatter = useAmountFormatter({ noRoundingMark: true, value });

      expect(get(formatter.comparisonSymbol)).toBe('');
      expect(get(formatter.tooltip)).not.toBeNull();
    });
  });

  describe('abbreviation', () => {
    it('should abbreviate large numbers when enabled', () => {
      setActivePinia(createPinia());
      const frontendStore = useSettingsRepo();
      frontendStore.updateFrontend({
        abbreviateNumber: true,
        minimumDigitToBeAbbreviated: 4,
      });

      const value = ref(bigNumberify(1000000));
      const formatter = useAmountFormatter({ value });

      expect(get(formatter.abbreviate)).toBe(true);
      expect(get(formatter.renderedValue)).toContain('M');
    });

    it('should not abbreviate when disabled', () => {
      const value = ref(bigNumberify(1000000));
      const formatter = useAmountFormatter({ value });

      expect(get(formatter.abbreviate)).toBe(false);
      expect(get(formatter.renderedValue)).toBe('1,000,000.00');
    });
  });

  describe('subscript decimals', () => {
    it('should not use subscript when disabled', () => {
      const value = ref(bigNumberify(0.00012345));
      const formatter = useAmountFormatter({ value });

      expect(get(formatter.shouldUseSubscript)).toBe(false);
      expect(get(formatter.numberParts).full).toBeDefined();
    });

    it('should use subscript for small decimals when enabled', () => {
      const frontendStore = useSettingsRepo();
      frontendStore.updateFrontend({ subscriptDecimals: true });

      const value = ref(bigNumberify(0.00012345));
      const formatter = useAmountFormatter({ value });

      expect(get(formatter.shouldUseSubscript)).toBe(true);
      expect(get(formatter.numberParts)).toEqual({
        leadingZeros: '3',
        separator: '.',
        significantDigits: '12',
        whole: '0',
      });
    });

    it('should not use subscript for values >= 1', () => {
      const frontendStore = useSettingsRepo();
      frontendStore.updateFrontend({ subscriptDecimals: true });

      const value = ref(bigNumberify(1.00012345));
      const formatter = useAmountFormatter({ value });

      expect(get(formatter.shouldUseSubscript)).toBe(false);
    });

    it('should not use subscript for values with less than 2 leading zeros', () => {
      const frontendStore = useSettingsRepo();
      frontendStore.updateFrontend({ subscriptDecimals: true });

      const value = ref(bigNumberify(0.12345));
      const formatter = useAmountFormatter({ value });

      expect(get(formatter.shouldUseSubscript)).toBe(false);
    });
  });

  describe('rounding modes', () => {
    it('should use amountRoundingMode when rounding is "amount"', () => {
      const frontendStore = useSettingsRepo();
      frontendStore.updateFrontend({
        amountRoundingMode: BigNumber.ROUND_UP,
        valueRoundingMode: BigNumber.ROUND_DOWN,
      });

      const value = ref(bigNumberify(1.999));
      const formatter = useAmountFormatter({ rounding: 'amount', value });

      expect(get(formatter.renderedValue)).toBe('2.00');
    });

    it('should use valueRoundingMode when rounding is "value" (default)', () => {
      const frontendStore = useSettingsRepo();
      frontendStore.updateFrontend({
        amountRoundingMode: BigNumber.ROUND_UP,
        valueRoundingMode: BigNumber.ROUND_DOWN,
      });

      const value = ref(bigNumberify(1.999));
      const formatter = useAmountFormatter({ rounding: 'value', value });

      expect(get(formatter.renderedValue)).toBe('1.99');
    });
  });

  describe('decimals override', () => {
    it('should pad to the requested decimals without rounding', () => {
      const value = ref(bigNumberify(1.5));
      const formatter = useAmountFormatter({ decimals: 4, value });

      expect(get(formatter.renderedValue)).toBe('1.5000');
    });

    it('should override the floating-precision setting', () => {
      updateGeneralSettings({ uiFloatingPrecision: 2 });
      const value = ref(bigNumberify('1.12345678'));
      const formatter = useAmountFormatter({ decimals: 8, value });

      expect(get(formatter.renderedValue)).toBe('1.12345678');
    });

    it('should disable abbreviation when decimals are fixed', () => {
      const frontendStore = useSettingsRepo();
      frontendStore.updateFrontend({ abbreviateNumber: true, minimumDigitToBeAbbreviated: 4 });
      const value = ref(bigNumberify(1000000));
      const formatter = useAmountFormatter({ decimals: 2, value });

      expect(get(formatter.abbreviate)).toBe(false);
      expect(get(formatter.renderedValue)).toBe('1,000,000.00');
    });

    it('should disable subscript notation when decimals are fixed', () => {
      const frontendStore = useSettingsRepo();
      frontendStore.updateFrontend({ subscriptDecimals: true });
      const value = ref(bigNumberify(0.00012345));
      const formatter = useAmountFormatter({ decimals: 8, value });

      expect(get(formatter.shouldUseSubscript)).toBe(false);
      expect(get(formatter.numberParts).full).toBe('0.00012345');
    });
  });

  describe('reactivity', () => {
    it('should update when value changes', () => {
      const value = ref(bigNumberify(100));
      const formatter = useAmountFormatter({ value });

      expect(get(formatter.renderedValue)).toBe('100.00');

      set(value, bigNumberify(200));
      expect(get(formatter.renderedValue)).toBe('200.00');
    });

    it('should update when settings change', () => {
      const value = ref(bigNumberify(1234.5678));
      const formatter = useAmountFormatter({ value });

      expect(get(formatter.renderedValue)).toBe('1,234.56');

      updateGeneralSettings({ uiFloatingPrecision: 4 });

      expect(get(formatter.renderedValue)).toBe('1,234.5678');
    });
  });
});
