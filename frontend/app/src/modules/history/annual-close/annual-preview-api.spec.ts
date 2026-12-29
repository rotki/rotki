import { makeAnnualDetail, makeKusama, makeKusamaExtrinsic, makePayment, makePaymentPreview, makePendingPreview } from '@test/fixtures/annual-close';
import { server } from '@test/setup-files/server';
import { withSetup } from '@test/utils/with-setup';
import { http, HttpResponse } from 'msw';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { isRequestCancellation } from '@/modules/core/api/request-queue/is-request-cancellation';
import { snakeCaseTransformer } from '@/modules/core/api/transformers';
import { endSession } from '@/modules/core/session/session-lifecycle';
import { useTaskHandler } from '@/modules/core/tasks/use-task-handler';
import { useTaskStore } from '@/modules/core/tasks/use-task-store';
import { previewAnnualImports } from './annual-preview-api';
import { useAnnualCloseApi } from './use-annual-close-api';

const endpoint = `${process.env.VITE_BACKEND_URL}/api/1/annual-close/preview`;

const evmHash = `0x${'ab'.repeat(32)}`;
const bitcoinHash = 'c3'.repeat(32);

describe('annual external record preview API', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  it('should send only recognized transaction IDs under a fixed header and preserve the returned candidate verbatim', async () => {
    let body: unknown;
    const payment = makePayment({ address: '  Example address ', ref: ' event_123  ', txHash: evmHash });
    const result = { ...makePaymentPreview(payment), invalid: 2, skipped: 3 };
    server.use(http.post(endpoint, async ({ request }) => {
      body = await request.json();
      return HttpResponse.json({ result: snakeCaseTransformer(result), message: '' });
    }));
    const paymentColumn = 'Private, "subscription"';
    const paymentsCsv = [
      '\u{FEFF}"Customer"," Private, ""subscription"" ",Note',
      `fictional,https://etherscan.io/tx/${evmHash}?customer=sample#invoice-420,private`,
      'other,subscription_987,hidden',
      'third,provider:private-customer,hidden',
      'fourth,ethereum:0x1234,hidden',
      `fifth,https://untrusted.invalid/tx/${evmHash},hidden`,
    ].join('\r\n');
    const preview = await previewAnnualImports({ paymentColumn, paymentsCsv, principalProtocols: ['aave-v3'], year: 2025 }, new AbortController().signal);
    expect(body).toEqual({ payments_csv: `"External ID"\n"ethereum:${evmHash}"`, principal_protocols: ['aave-v3'], year: 2025 });
    expect(preview).toStrictEqual({ ...result, invalid: 4, skipped: 5 });
  });

  it.each(['?', '#'])('should keep semicolon-separated URL metadata following %s on device', async (separator) => {
    let body: unknown;
    server.use(http.post(endpoint, async ({ request }) => {
      body = await request.json();
      return HttpResponse.json({ result: { invalid: 0, payments: [], skipped: 0 }, message: '' });
    }));
    const paymentsCsv = `External ID\nhttps://etherscan.io/tx/${evmHash}${separator}memo=abc;bitcoin:${bitcoinHash}`;
    await previewAnnualImports({ paymentsCsv, year: 2025 }, new AbortController().signal);
    expect(body).toEqual({ payments_csv: `"External ID"\n"ethereum:${evmHash}"`, year: 2025 });
  });

  it('should preserve occurrence order across multiline quoted fields and count each empty semicolon item once', async () => {
    let body: unknown;
    const transaction = makePayment({ location: 'bitcoin', txHash: bitcoinHash });
    const result = makePaymentPreview(transaction);
    result.payments[0].occurrences = 3;
    result.payments.push({ candidates: [], location: 'bitcoin cash', occurrences: 1, txHash: bitcoinHash });
    server.use(http.post(endpoint, async ({ request }) => {
      body = await request.json();
      return HttpResponse.json({ result: snakeCaseTransformer(result), message: '' });
    }));
    const paymentsCsv = [
      '\u{FEFF}"Note",," External ID ",,Note',
      `"customer, ""example""",contact,"https://mempool.space/tx/${bitcoinHash};bitcoin_cash:${bitcoinHash};\r\nbitcoin:${bitcoinHash.toUpperCase()};",name,invoice`,
      `"first\r\nsecond",mail,"a""b;  ;https://blockstream.info/tx/${bitcoinHash}#billing",,value`,
      '',
      'unrelated,private,,,',
      'invoice,,one; two,other,last',
    ].join('\r\n');
    const preview = await previewAnnualImports({ paymentsCsv, year: 2025 }, new AbortController().signal);
    expect(body).toEqual({
      payments_csv: `"External ID"\n"bitcoin:${bitcoinHash}"\n"bitcoin cash:${bitcoinHash}"\n"bitcoin:${bitcoinHash}"\n"bitcoin:${bitcoinHash}"`,
      year: 2025,
    });
    expect(preview).toStrictEqual({ ...result, skipped: 6 });
  });

  it('should preserve case-sensitive Solana references and remove URL metadata across CR, LF and quoted empty rows', async () => {
    let body: unknown;
    const prefix = '9'.repeat(86);
    const paymentsCsv = `External ID\rsolana:${prefix}A\n""\r\n"https://solscan.io/tx/${prefix}a/#invoice-code?name=example"\nsolana:${'0'.repeat(88)}`;
    server.use(http.post(endpoint, async ({ request }) => {
      body = await request.json();
      return HttpResponse.json({ result: { invalid: 0, payments: [], skipped: 0 }, message: '' });
    }));
    const preview = await previewAnnualImports({ paymentsCsv, year: 2025 }, new AbortController().signal);
    expect(body).toEqual({ payments_csv: `"External ID"\n"solana:${prefix}A"\n"solana:${prefix}a"`, year: 2025 });
    expect(preview).toEqual({ invalid: 1, payments: [], skipped: 1 });
  });

  it('should return local counts without a request for a file containing no supported transactions', async () => {
    const received = vi.fn<() => void>();
    server.use(http.post(endpoint, () => {
      received();
      return HttpResponse.json({ result: { invalid: 0, payments: [], skipped: 0 }, message: '' });
    }));
    const paymentsCsv = [
      'External ID,Notes',
      `subscription-123,ethereum:${evmHash}`,
      'provider:unrelated,fictional',
      'https://example.invalid/order/123,ignored',
      ',empty',
      `"https://etherscan.io@other.invalid/tx/${evmHash};0xnot-a-hash;bitcoin:not-a-hash",invalid`,
      `unsupported:${evmHash},unknown`,
      `${bitcoinHash},bare`,
    ].join('\n');
    const preview = await previewAnnualImports({ paymentsCsv, year: 2025 }, new AbortController().signal);
    expect(received).not.toHaveBeenCalled();
    expect(preview).toEqual({ invalid: 5, payments: [], skipped: 4 });
  });

  it('should respect an already cancelled preview even if every ID can be skipped locally', async () => {
    const controller = new AbortController();
    controller.abort();
    const preview = previewAnnualImports({ paymentsCsv: 'External ID\norder-123', year: 2025 }, controller.signal);
    await expect(preview).rejects.toMatchObject({ name: 'AbortError' });
  });

  it.each([
    ['empty file', ''],
    ['missing header', 'Other,Note\nsecret,private'],
    ['duplicate selected header', 'External ID," External ID "\nsecret,private'],
    ['short final row', `Note,External ID\nfirst,ethereum:${evmHash}\nsecret`],
    ['extra field', 'External ID,Note\nok,private,secret'],
    ['extra trailing empty field', 'External ID\nsecret,'],
    ['unclosed quote', 'External ID\n"secret'],
    ['unescaped quote', 'Note,External ID\nse"cret,value'],
    ['characters after closing quote', 'External ID\n"secret"tail'],
    ['unclosed unrelated cell', 'External ID,Note\nok,"secret\r\nvalue,second'],
  ])('should reject a billing CSV with %s before sending any request and keep its contents out of the error', async (_, paymentsCsv) => {
    const received = vi.fn<() => void>();
    server.use(http.post(endpoint, () => {
      received();
      return HttpResponse.json({ result: snakeCaseTransformer(makePaymentPreview()), message: '' });
    }));
    await expect(previewAnnualImports({ paymentsCsv, year: 2025 }, new AbortController().signal)).rejects.toThrow(/^Invalid payment CSV$/);
    expect(received).not.toHaveBeenCalled();
  });

  it.each([
    { cancel: (controller: AbortController): void => controller.abort(), reason: 'the caller clears the upload' },
    { cancel: endSession, reason: 'the session ends' },
  ])('should abort the in-flight preview connection when $reason', async ({ cancel }) => {
    const controller = new AbortController();
    const pending = makePendingPreview();
    const fetch = vi.spyOn(globalThis, 'fetch').mockImplementationOnce(async (_, options) => {
      const result = await pending.promise;
      options?.signal?.throwIfAborted();
      return Response.json({ result: snakeCaseTransformer(result), message: '' });
    });
    try {
      const response = previewAnnualImports({ paymentsCsv: `External ID\nethereum:${evmHash}`, year: 2025 }, controller.signal)
        .catch((error: unknown) => error);
      await vi.waitFor(() => expect(fetch).toHaveBeenCalledOnce());
      const signal = fetch.mock.calls[0][1]?.signal;
      expect(signal?.aborted).toBe(false);
      cancel(controller);
      pending.resolve(makePaymentPreview());
      expect(isRequestCancellation(await response)).toBe(true);
      expect(signal?.aborted).toBe(true);
    }
    finally {
      fetch.mockRestore();
    }
  });

  it('should submit multiple Kusama snapshots together and return only the normalized activity and counts', async () => {
    let body: unknown;
    const result = { duplicates: 3, kusama: [makeKusama(), makeKusamaExtrinsic()], skipped: 1, unclaimed: 2 };
    server.use(http.post(endpoint, async ({ request }) => {
      body = await request.json();
      return HttpResponse.json({ result: snakeCaseTransformer(result), message: '' });
    }));
    const preview = await previewAnnualImports({
      kusamaAddress: 'Example KSM account',
      kusamaFiles: [{ csv: 'one', kind: 'asset_hub' }, { csv: 'two', kind: 'relay' }],
      year: 2025,
    }, new AbortController().signal);
    expect(body).toEqual({
      kusama_address: 'Example KSM account',
      kusama_files: [{ csv: 'one', kind: 'asset_hub' }, { csv: 'two', kind: 'relay' }],
      year: 2025,
    });
    expect(preview).toStrictEqual(result);
  });

  it('should keep sender metadata only in the preview and strip raw fields and senders from the calculation request', async () => {
    const receipt = makeKusamaExtrinsic({ kind: 'receipt' });
    const senders = [{ address: 'Example sender', reference: receipt.reference }];
    const activity = { duplicates: 0, kusama: [receipt], senders, skipped: 0, unclaimed: 0 };
    const inputs = { kusama: [receipt], year: 2025 };
    let body: unknown;
    server.use(
      http.post(endpoint, () => HttpResponse.json({
        message: '',
        result: snakeCaseTransformer({ ...activity, kusama: [{ ...receipt, sender: 'Extra sender' }], raw: 'discard' }),
      })),
      http.put(`${process.env.VITE_BACKEND_URL}/api/1/annual-close`, async ({ request }) => {
        body = await request.json();
        return HttpResponse.json({ result: { task_id: 83 }, message: '' });
      }),
    );
    const kusamaFiles = [{ csv: 'temporary activity', kind: 'transfers' as const }];
    const preview = await previewAnnualImports({ kusamaFiles, year: 2025 }, new AbortController().signal);
    expect(preview).toStrictEqual(activity);
    const { result: api } = withSetup(useAnnualCloseApi);
    const result = api.calculate({ ...inputs, kusamaFiles, senders });
    await vi.waitUntil(() => !!useTaskStore().taskById[83]);
    useTaskHandler().handleResult({ result: makeAnnualDetail({ inputs }), message: '' }, 83);
    expect((await result)?.inputs).toStrictEqual(inputs);
    expect(body).toEqual({ async_query: true, kusama: snakeCaseTransformer([receipt]), year: 2025 });
  });
});
