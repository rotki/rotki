import { describe, expect, it } from 'vitest';
import { suggestCurrency } from '@/modules/auth/create-account/locale-currency';

describe('suggestCurrency', () => {
  it.each([
    ['ES', 'America/New_York', 'EUR'],
    ['US', 'Europe/Madrid', 'USD'],
    ['ch', 'Europe/London', 'CHF'],
  ])('should prefer the OS region %s over the time zone and language', (countryCode, timeZone, expected) => {
    expect(suggestCurrency('en-GB', { countryCode, timeZone })).toBe(expected);
  });

  it.each([
    ['Europe/Madrid', 'EUR'],
    ['Atlantic/Canary', 'EUR'],
    ['America/New_York', 'USD'],
    ['America/Toronto', 'CAD'],
    ['Asia/Tokyo', 'JPY'],
  ])('should prefer %s over the browser language without a supported OS region', (timeZone, expected) => {
    expect(suggestCurrency('en-GB', { countryCode: 'HU', timeZone })).toBe(expected);
  });

  it.each(['UTC', 'Europe/Budapest', 'Unknown/Zone'])('should use the language when %s gives no supported currency', (timeZone) => {
    expect(suggestCurrency('en-GB', { countryCode: '', timeZone })).toBe('GBP');
  });

  it.each([
    ['en-US', 'USD'],
    ['en-GB', 'GBP'],
    ['de-DE', 'EUR'],
    ['de-CH', 'CHF'],
    ['fr-CA', 'CAD'],
    ['es-MX', 'MXN'],
    ['ja-JP', 'JPY'],
    ['bg-BG', 'EUR'],
  ])('should suggest the currency of the locale\'s country for %s', (locale, expected) => {
    expect(suggestCurrency(locale)).toBe(expected);
  });

  it.each([
    ['de', 'EUR'],
    ['el', 'EUR'],
    ['ja', 'JPY'],
    ['pt', 'BRL'],
  ])('should take the likeliest country of a language without one, %s', (locale, expected) => {
    expect(suggestCurrency(locale)).toBe(expected);
  });

  it('should fall back to US dollars for a country rotki has no currency for', () => {
    expect(suggestCurrency('hu-HU')).toBe('USD');
  });

  it('should fall back to US dollars for a malformed locale', () => {
    expect(suggestCurrency('not a locale!')).toBe('USD');
  });

  it('should fall back to US dollars for an empty locale', () => {
    expect(suggestCurrency('')).toBe('USD');
  });
});
