import type { KusamaPreview } from '../annual-imports';
import { makeKusama, makeKusamaExtrinsic, makePayment } from '@test/fixtures/annual-close';
import { RuiIconStub } from '@test/stubs/RuiIcon';
import { mount, type VueWrapper } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it } from 'vitest';
import { createRuiPlugin } from '@/plugins/rui';
import AnnualKusamaPreview from './AnnualKusamaPreview.vue';
import AnnualRecordsTable from './AnnualRecordsTable.vue';

function mountPreview(records: Pick<KusamaPreview, 'kusama' | 'senders'>): VueWrapper {
  return mount(AnnualKusamaPreview, {
    global: { plugins: [createRuiPlugin({})], stubs: { RuiIcon: RuiIconStub } },
    props: { included: [], preview: { duplicates: 0, skipped: 0, unclaimed: 0, ...records } },
  });
}

describe('annual Kusama import review', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  it('should match senders to incoming receipts by hash and confirm only the original records', async () => {
    const first = makeKusamaExtrinsic({ kind: 'receipt' });
    const second = makeKusamaExtrinsic({ extrinsicIndex: '120-4', kind: 'receipt', reference: `0x${'b'.repeat(64)}` });
    const send = makeKusamaExtrinsic({ extrinsicIndex: '120-5', reference: `0x${'c'.repeat(64)}` });
    const kusama = [first, second, send];
    const expected = kusama.map(record => ({ ...record }));
    const wrapper = mountPreview({
      kusama,
      senders: [
        { address: 'Second sender', reference: second.reference },
        { address: 'Unrelated address', reference: send.reference },
        { address: 'First sender', reference: first.reference },
      ],
    });
    expect(wrapper.text()).toContain('history.annual_close.external.sender');
    expect(wrapper.text()).toContain(first.address);
    expect(wrapper.findAll('[data-testid="annual-receipt-sender"]').map(cell => cell.text())).toEqual(['First sender', 'Second sender']);
    await wrapper.get('[data-testid="annual-select-kusama"]').trigger('click');
    await wrapper.get('[data-testid="annual-import-confirm"] input').setValue(true);
    await wrapper.get('[data-testid="annual-import-apply"]').trigger('click');
    expect(wrapper.emitted('apply')).toStrictEqual([[expected]]);
  });

  it('should show searchable full references for receipts without sender metadata, staking rewards, grants and both legs of a send', async () => {
    const receipt = makeKusamaExtrinsic({ extrinsicIndex: '120-1', kind: 'receipt', reference: `0x${'b'.repeat(64)}` });
    const grant = makeKusamaExtrinsic({ extrinsicIndex: '120-2', kind: 'grant', reference: `0x${'c'.repeat(64)}` });
    const send = makeKusamaExtrinsic();
    const fee = makeKusamaExtrinsic({ kind: 'fee' });
    const wrapper = mountPreview({ kusama: [receipt, grant, send, fee, makeKusama()] });
    expect(wrapper.text()).toContain('history.annual_close.external.verify_signer');
    const feeRef = `kusama:relay:fee:${fee.reference}`;
    expect(wrapper.text()).toContain('history.annual_close.external.journal_reference');
    expect(wrapper.text()).not.toContain('history.annual_close.external.sender');
    expect(wrapper.findAll('[data-testid="annual-journal-reference"]').map(cell => cell.text())).toEqual([
      `kusama:relay:receipt:${receipt.reference}`,
      `kusama:relay:grant:${grant.reference}`,
      `kusama:relay:send:${send.reference}`,
      feeRef,
      'kusama:asset_hub:reward:200-4?event=200-10',
    ]);
    await wrapper.get('[data-testid="annual-records-search"] input').setValue(feeRef);
    expect(wrapper.findAll('[data-testid="annual-kusama-choose"]')).toHaveLength(1);
    expect(wrapper.get('[data-testid="annual-kusama-choose"] input').attributes('aria-label')).toBe(`history.annual_close.external.choose::${feeRef}`);
  });

  it('should distinguish Kusama journal references from payment references in the included records without sender data', () => {
    const receipt = makeKusamaExtrinsic({ kind: 'receipt' });
    const payment = makePayment();
    const wrapper = mount(AnnualRecordsTable, {
      global: { plugins: [createRuiPlugin({})], stubs: { RuiIcon: RuiIconStub } },
      props: { records: [payment, receipt], removable: true },
    });
    const ref = `kusama:relay:receipt:${receipt.reference}`;
    expect(wrapper.findAll('[data-testid="annual-journal-reference"]').map(cell => cell.text())).toEqual([payment.ref, ref]);
    expect(wrapper.find('[data-testid="annual-receipt-sender"]').exists()).toBe(false);
    expect(wrapper.findAll('[data-testid="annual-remove-record"]').map(button => button.attributes('aria-label'))).toEqual([
      `history.annual_close.external.remove::${payment.ref}`,
      `history.annual_close.external.remove::${ref}`,
    ]);
  });
});
