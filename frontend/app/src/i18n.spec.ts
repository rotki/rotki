import { translationKeys } from '@rotki/ui-library';
import { describe, expect, it } from 'vitest';
import en from '@/locales/en.json';

function resolve(key: string): unknown {
  return key
    .split('.')
    .reduce<unknown>((node, part) => (typeof node === 'object' && node !== null && part in node ? Reflect.get(node, part) : undefined), en);
}

describe('ui-library translations', () => {
  it('should have every rui key of the installed library in en.json, asserted by presence because the i18n plugin compiles a locale leaf into a node rather than a string', () => {
    const missing = translationKeys().filter(key => resolve(key) === undefined);

    expect(missing).toStrictEqual([]);
  });
});
