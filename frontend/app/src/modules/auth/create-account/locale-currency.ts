import { CURRENCY_USD, type SupportedCurrency } from '@/modules/assets/amount-display/currencies';

/** Countries and territories using the euro, including those outside the euro area that adopted it. */
const EURO_REGIONS = [
  'AD',
  'AT',
  'BE',
  'BG',
  'CY',
  'DE',
  'EE',
  'ES',
  'FI',
  'FR',
  'GR',
  'HR',
  'IE',
  'IT',
  'LT',
  'LU',
  'LV',
  'MC',
  'ME',
  'MT',
  'NL',
  'PT',
  'SI',
  'SK',
  'SM',
  'VA',
  'XK',
] as const;

const REGION_CURRENCIES = new Map<string, SupportedCurrency>([
  ...EURO_REGIONS.map((region): [string, SupportedCurrency] => [region, 'EUR']),
  ['AE', 'AED'],
  ['AU', 'AUD'],
  ['BR', 'BRL'],
  ['CA', 'CAD'],
  ['CH', 'CHF'],
  ['CN', 'CNY'],
  ['CZ', 'CZK'],
  ['DK', 'DKK'],
  ['GB', 'GBP'],
  ['IL', 'ILS'],
  ['IN', 'INR'],
  ['JP', 'JPY'],
  ['KR', 'KRW'],
  ['LI', 'CHF'],
  ['MX', 'MXN'],
  ['NG', 'NGN'],
  ['NO', 'NOK'],
  ['NZ', 'NZD'],
  ['PH', 'PHP'],
  ['PL', 'PLN'],
  ['RU', 'RUB'],
  ['SE', 'SEK'],
  ['SG', 'SGD'],
  ['TR', 'TRY'],
  ['TW', 'TWD'],
  ['US', CURRENCY_USD],
  ['ZA', 'ZAR'],
]);

interface CurrencyHints {
  countryCode?: string;
  timeZone?: string;
}

/** Older browsers expose the same regional time zones as a property or omit them entirely. */
type RegionalLocale = Intl.Locale & {
  getTimeZones?: () => string[] | undefined;
  timeZones?: string[];
};

function currencyForTimeZone(timeZone?: string): SupportedCurrency | undefined {
  if (!timeZone || timeZone === 'UTC')
    return undefined;

  for (const [region, currency] of REGION_CURRENCIES) {
    const locale: RegionalLocale = new Intl.Locale(`und-${region}`);
    const zones = locale.getTimeZones?.() ?? locale.timeZones;
    if (!zones)
      return undefined;
    if (zones.includes(timeZone))
      return currency;
  }
}

/**
 * Prefer the OS region and local time zone because the browser language may be a preference
 * unrelated to where the user lives. A language without a region takes its likeliest one.
 */
export function suggestCurrency(locale: string, { countryCode, timeZone }: CurrencyHints = {}): SupportedCurrency {
  const regionalCurrency = countryCode && REGION_CURRENCIES.get(countryCode.toUpperCase());
  if (regionalCurrency)
    return regionalCurrency;

  const localCurrency = currencyForTimeZone(timeZone);
  if (localCurrency)
    return localCurrency;

  try {
    const region = new Intl.Locale(locale).maximize().region;
    return (region ? REGION_CURRENCIES.get(region) : undefined) ?? CURRENCY_USD;
  }
  catch (error: unknown) {
    if (error instanceof RangeError)
      return CURRENCY_USD;
    throw error;
  }
}
