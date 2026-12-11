import { server } from '@test/setup-files/server';
import { http, HttpResponse } from 'msw';
import { describe, expect, it } from 'vitest';
import { useAssetValuationExclusionApi } from './use-asset-valuation-exclusion-api';

const url = `${process.env.VITE_BACKEND_URL}/api/1/assets/valuation_excluded`;

describe('useAssetValuationExclusionApi', () => {
  it('should read the excluded assets from the backend', async () => {
    server.use(http.get(url, () => HttpResponse.json({ message: '', result: ['NOTE', 'PRIME'] })));

    await expect(useAssetValuationExclusionApi().getValuationExcludedAssets()).resolves.toEqual(['NOTE', 'PRIME']);
  });

  it('should send the assets to exclude with a PUT and parse which ones changed', async () => {
    let body: unknown;
    server.use(http.put(url, async ({ request }) => {
      body = await request.json();
      return HttpResponse.json({ message: '', result: { no_action: ['PRIME'], successful: ['NOTE'] } });
    }));

    await expect(useAssetValuationExclusionApi().excludeFromValuation(['NOTE', 'PRIME']))
      .resolves
      .toEqual({ noAction: ['PRIME'], successful: ['NOTE'] });
    expect(body).toEqual({ assets: ['NOTE', 'PRIME'] });
  });

  it('should send the assets to include again with a DELETE', async () => {
    let body: unknown;
    server.use(http.delete(url, async ({ request }) => {
      body = await request.json();
      return HttpResponse.json({ message: '', result: { no_action: [], successful: ['NOTE'] } });
    }));

    await expect(useAssetValuationExclusionApi().includeInValuation(['NOTE']))
      .resolves
      .toEqual({ noAction: [], successful: ['NOTE'] });
    expect(body).toEqual({ assets: ['NOTE'] });
  });

  it('should reject with the backend message when an asset can not be excluded', async () => {
    server.use(http.put(url, () => HttpResponse.json(
      { message: 'Fiat assets can not be excluded from current valuation: EUR', result: null },
      { status: 400 },
    )));

    await expect(useAssetValuationExclusionApi().excludeFromValuation(['EUR']))
      .rejects
      .toThrow('Fiat assets can not be excluded from current valuation: EUR');
  });
});
