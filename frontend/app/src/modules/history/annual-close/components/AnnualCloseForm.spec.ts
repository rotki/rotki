import type { AnnualDetail, AnnualInputs, AnnualSummary } from '../types';
import { makeAdjustedClose, makeAnnualDetail, makeAnnualInputs, makeAnnualSummary, makeKusama, makeKusamaExtrinsic, makePayment, makePaymentPreview, makePendingPreview } from '@test/fixtures/annual-close';
import { RuiIconStub } from '@test/stubs/RuiIcon';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { assert, beforeEach, describe, expect, it, vi } from 'vitest';
import { defineComponent } from 'vue';
import { api } from '@/modules/core/api/rotki-api';
import { ApiValidationError } from '@/modules/core/api/types/errors';
import { createRuiPlugin } from '@/plugins/rui';
import { previewAnnualImports } from '../annual-preview-api';
import AnnualCloseForm from './AnnualCloseForm.vue';

vi.mock('../annual-preview-api', () => ({ previewAnnualImports: vi.fn<typeof previewAnnualImports>() }));

const loadParent = vi.fn<(identifier: number) => Promise<AnnualDetail>>();
const calculate = vi.fn<(inputs: AnnualInputs) => Promise<AnnualDetail | undefined>>();

const FileUpload = defineComponent({
  name: 'RuiFileUpload',
  props: ['modelValue'],
  emits: ['update:modelValue'],
  template: '<input type="file" />',
});

function mountForm(inputs: AnnualInputs = { year: 2025 }, revisions: AnnualSummary[] = []): VueWrapper {
  return mount(AnnualCloseForm, {
    global: {
      plugins: [createRuiPlugin({})],
      stubs: {
        AssetSelect: {
          emits: ['update:modelValue'],
          props: ['modelValue'],
          template: '<input :value="modelValue" @input="$emit(\'update:modelValue\', $event.target.value)" />',
        },
        RuiFileUpload: FileUpload,
        RuiIcon: RuiIconStub,
        RuiMenuSelect: {
          emits: ['update:modelValue'],
          props: ['modelValue', 'keyAttr', 'textAttr', 'options', 'errorMessages', 'disabled', 'hint'],
          template: `
            <div>
              <select :value="modelValue" :disabled="disabled" @change="$emit('update:modelValue', options[$event.target.selectedIndex][keyAttr])">
                <option v-for="item in options" :key="item[keyAttr]" :value="item[keyAttr]">{{ item[textAttr] }}</option>
              </select>
              {{ errorMessages?.join(' ') || hint }}
            </div>`,
        },
      },
    },
    props: { calculate, calculating: false, draft: { inputs }, loadParent, revisions },
  });
}

async function submit(wrapper: VueWrapper): Promise<void> {
  await wrapper.get('[data-testid="annual-inputs"]').trigger('submit');
  await flushPromises();
}

describe('annual close form', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    loadParent.mockReset().mockImplementation(async identifier => makeAnnualDetail({ approved: true, identifier, year: identifier === 8 ? 2021 : 2024 }));
    calculate.mockReset().mockResolvedValue(makeAnnualDetail());
    vi.mocked(previewAnnualImports).mockReset();
  });

  it.each([
    { change: 'opening', expected: { year: 2025 }, steps: [['opening', 'zero']] },
    { change: 'year', expected: { year: 2022 }, steps: [['year', '2022'], ['opening', 'zero']] },
    { change: 'parent', expected: { parentId: 8, year: 2022 }, steps: [['year', '2022'], ['parent', '8']] },
  ])('should separate inherited settings from a different $change and preserve deliberate edits', async ({ expected, steps }) => {
    const parent = makeAnnualSummary({ approved: true, identifier: 7, year: 2024 });
    const other = makeAnnualSummary({ approved: true, identifier: 8, year: 2021 });
    const { mappings, rules } = makeAnnualInputs();
    const wrapper = mountForm({
      mappings,
      parentId: 7,
      policy: 'lower_of_cost',
      poolCustody: true,
      principalProtocols: ['spark'],
      rules,
      samePoolSwap: 'market',
      threshold: '0.1',
      year: 2025,
    }, [parent, other]);
    await wrapper.get('[data-testid="annual-notes"] textarea').setValue('Keep this memo');
    for (const [field, value] of steps)
      await wrapper.get(`[data-testid="annual-${field}"] ${field === 'year' ? 'input' : 'select'}`).setValue(value);
    await submit(wrapper);
    expect(calculate).toHaveBeenCalledExactlyOnceWith({ ...expected, notes: 'Keep this memo' });
  });

  it('should inherit the selected approval settings and remember edits for that opening', async () => {
    const parent = makeAnnualDetail({ approved: true, identifier: 7, inputs: { principalProtocols: ['vault'], threshold: '0.1', year: 2024 }, policy: 'lower_of_cost', year: 2024 });
    loadParent.mockResolvedValueOnce(parent);
    const wrapper = mountForm({ year: 2025 }, [parent]);
    const opening = wrapper.get('[data-testid="annual-opening"] select');
    await opening.setValue('parent');
    await wrapper.get('[data-testid="annual-parent"] select').setValue('7');
    await flushPromises();
    expect(wrapper.get<HTMLInputElement>('[data-testid="annual-threshold"] input').element.value).toBe('0.1');
    await wrapper.get('[data-testid="annual-threshold"] input').setValue('0.2');
    await opening.setValue('zero');
    await opening.setValue('parent');
    await submit(wrapper);
    expect(loadParent).toHaveBeenCalledExactlyOnceWith(7);
    expect(calculate).toHaveBeenCalledExactlyOnceWith({ parentId: 7, policy: 'lower_of_cost', principalProtocols: ['vault'], threshold: '0.2', year: 2025 });
  });

  it('should clear the parent and show the error if its settings cannot be loaded', async () => {
    loadParent.mockRejectedValueOnce(new Error('Opening unavailable'));
    const wrapper = mountForm({ year: 2025 }, [makeAnnualSummary({ approved: true, identifier: 7, year: 2024 })]);
    await wrapper.get('[data-testid="annual-opening"] select').setValue('parent');
    await wrapper.get('[data-testid="annual-parent"] select').setValue('7');
    await flushPromises();
    expect(wrapper.text()).toContain('Opening unavailable');
    expect(wrapper.get<HTMLSelectElement>('[data-testid="annual-parent"] select').element.value).toBe('');
    expect(calculate).not.toHaveBeenCalled();
    await wrapper.get('[data-testid="annual-parent"] select').setValue('7');
    await flushPromises();
    expect(wrapper.text()).not.toContain('Opening unavailable');
    expect(loadParent).toHaveBeenCalledTimes(2);
    await submit(wrapper);
    expect(calculate).toHaveBeenCalledExactlyOnceWith({ parentId: 7, year: 2025 });
  });

  it('should submit the reason for reconfirming a changed invoice link', async () => {
    const { settlements } = makeAnnualInputs();
    const wrapper = mountForm({ settlements, year: 2025 });
    await wrapper.get('[data-testid="annual-settlement-allocated"] input').setValue('5.25');
    await wrapper.get('[data-testid="annual-settlement-review"] input').setValue('Verified corrected transaction');
    await submit(wrapper);
    expect(calculate).toHaveBeenCalledExactlyOnceWith({
      settlements: settlements?.map(row => ({ ...row, allocatedEur: '5.25', reviewReason: 'Verified corrected transaction' })),
      year: 2025,
    });
  });

  it('should discard uploaded files after preview and include only confirmed invoiced receipts', async () => {
    const wrapper = mountForm({ notes: 'Keep memo', principalProtocols: ['spark', 'aave-v3'], year: 2025 });
    expect(wrapper.find('[data-testid="annual-payment-column"]').exists()).toBe(false);
    await wrapper.get('[data-testid="annual-imports-toggle"]').trigger('click');
    expect(wrapper.text()).toContain('history.annual_close.external.privacy');
    const paymentsCsv = 'Order,Tx\r\n123,0x1234';
    await wrapper.get('[data-testid="annual-payment-column"] input').setValue(' Tx ');
    wrapper.get('[data-testid="annual-payments-csv"]').getComponent(FileUpload).vm.$emit('update:modelValue', new File([paymentsCsv], 'example.csv'));
    await flushPromises();
    expect(wrapper.get('[data-testid="annual-calculate"]').attributes('disabled')).toBeDefined();
    const payment = makePayment({ address: '  Example address ', ref: ' event_123  ' });
    vi.mocked(previewAnnualImports).mockResolvedValue(makePaymentPreview(payment));
    await wrapper.get('[data-testid="annual-preview"]').trigger('click');
    await flushPromises();
    expect(previewAnnualImports).toHaveBeenCalledExactlyOnceWith({
      paymentColumn: 'Tx',
      paymentsCsv,
      principalProtocols: ['spark', 'aave-v3'],
      year: 2025,
    }, expect.any(AbortSignal));
    expect(wrapper.find('[data-testid="annual-payments-csv"]').exists()).toBe(false);
    const preview = wrapper.get('[data-testid="annual-payment-preview"]');
    expect(preview.element.textContent).toContain(payment.ref);
    expect(preview.element.textContent).toContain(payment.address);
    expect(wrapper.get('[data-testid="annual-import-confirm"]').text()).toContain('history.annual_close.external.invoiced');
    await wrapper.get('[data-testid="annual-select-exact"]').trigger('click');
    expect(wrapper.get('[data-testid="annual-import-apply"]').attributes('disabled')).toBeDefined();
    await submit(wrapper);
    expect(calculate).not.toHaveBeenCalled();
    await wrapper.get('[data-testid="annual-import-confirm"] input').setValue(true);
    await wrapper.get('[data-testid="annual-import-apply"]').trigger('click');
    expect(wrapper.find('[data-testid="annual-payment-preview"]').exists()).toBe(false);
    await wrapper.get('[data-testid="annual-review-imports"]').trigger('click');
    expect(wrapper.get('[data-testid="annual-included"]').text()).toContain('event_123');
    await submit(wrapper);
    expect(calculate).toHaveBeenCalledExactlyOnceWith({
      notes: 'Keep memo',
      payments: [payment],
      principalProtocols: ['spark', 'aave-v3'],
      year: 2025,
    });
    await wrapper.get('[data-testid="annual-imports-toggle"]').trigger('click');
    expect(wrapper.get<HTMLTextAreaElement>('[data-testid="annual-payments-csv"] textarea').element.value).toBe('');
    expect(wrapper.get<HTMLInputElement>('[data-testid="annual-payment-column"] input').element.value).toBe('External ID');
  });

  it('should bulk select only exact matches, require one choice per ambiguous or repeated transaction and block assigned receipts', async () => {
    const included = makePayment({ ref: 'included', txHash: '0xABC' });
    const overridesCsv = 'ref,treatment,reason\nhandled,grant,Manual';
    const wrapper = mountForm({ overridesCsv, payments: [included], year: 2025 });
    await wrapper.get('[data-testid="annual-imports-toggle"]').trigger('click');
    await wrapper.get('[data-testid="annual-payments-csv"] textarea').setValue('External ID\nexample');
    const [base] = makePaymentPreview().payments;
    const [candidate] = base.candidates;
    vi.mocked(previewAnnualImports).mockResolvedValue({
      invalid: 3,
      payments: [
        base,
        { ...base, candidates: [{ ...candidate, ref: 'first' }, { ...candidate, amount: '0.009', ref: 'second' }], txHash: '0x111' },
        { ...base, candidates: [], txHash: '0x222' },
        { ...base, candidates: [{ ...candidate, ref: 'repeated' }], occurrences: 3, txHash: '0x333' },
        { ...base, candidates: [{ ...candidate, ref: 'handled' }], txHash: '0x444' },
        { ...base, candidates: [{ ...candidate, ref: 'other' }], txHash: '0xabc' },
        { ...base, candidates: [{ ...candidate, ref: 'included' }], txHash: '0x555' },
      ],
      skipped: 4,
    });
    await wrapper.get('[data-testid="annual-preview"]').trigger('click');
    await flushPromises();
    expect(wrapper.get('[data-testid="annual-payment-counts"]').text()).toBe('history.annual_close.external.payment_counts::1, 1, 1, 2, 4, 3');
    const table = wrapper.get('[data-testid="annual-payment-preview"]');
    expect(table.text()).toContain('history.annual_close.external.occurrences::3');
    await wrapper.get('[data-testid="annual-select-exact"]').trigger('click');
    expect(wrapper.get('[data-testid="annual-import-apply"]').text()).toBe('history.annual_close.external.apply::1');
    for (const ref of ['handled', 'included', 'other'])
      expect(table.get(`[aria-label="history.annual_close.external.choose::${ref}"]`).attributes('disabled')).toBeDefined();
    const filter = table.get('[data-testid="annual-payment-filter"] select');
    await filter.setValue('unmatched');
    expect(table.text()).toContain('0x222');
    expect(table.get('[data-testid="annual-no-receipt"]').text()).toBe('history.annual_close.external.no_receipt');
    expect(table.text()).not.toContain('[]');
    expect(table.find('[data-testid="annual-payment-choose"]').exists()).toBe(false);
    await filter.setValue('ambiguous');
    await table.get('[aria-label="history.annual_close.external.choose::first"]').trigger('click');
    await wrapper.get('[data-testid="annual-import-confirm"] input').setValue(true);
    await table.get('[aria-label="history.annual_close.external.choose::second"]').trigger('click');
    expect(wrapper.get('[data-testid="annual-import-apply"]').attributes('disabled')).toBeDefined();
    expect(table.get('[aria-label="history.annual_close.external.choose::first"]').attributes('aria-pressed')).toBe('false');
    await filter.setValue('duplicate');
    await table.get('[aria-label="history.annual_close.external.choose::repeated"]').trigger('click');
    await wrapper.get('[data-testid="annual-import-confirm"] input').setValue(true);
    await wrapper.get('[data-testid="annual-import-apply"]').trigger('click');
    await submit(wrapper);
    expect(calculate).toHaveBeenCalledExactlyOnceWith({
      overridesCsv,
      payments: [
        included,
        makePayment(),
        makePayment({ amount: '0.009', ref: 'second', txHash: '0x111' }),
        makePayment({ ref: 'repeated', txHash: '0x333' }),
      ],
      year: 2025,
    });
  });

  it('should require removal and fresh confirmation for a changed payment candidate and keep exact matches locked', async () => {
    const saved = makePayment({ address: ' Account ', ref: ' invoice ' });
    const corrected = { ...saved, amount: '2.000000000000000002' };
    const unchanged = makePayment({ ref: 'same', txHash: '0xABC' });
    const wrapper = mountForm({ payments: [saved, unchanged], year: 2025 });
    const preview = makePaymentPreview(corrected);
    const [existing] = makePaymentPreview({ ...unchanged, txHash: '0xabc' }).payments;
    existing.candidates.unshift({ ...existing.candidates[0], ref: 'another' });
    preview.payments.push(existing);
    vi.mocked(previewAnnualImports).mockResolvedValue(preview);
    await wrapper.get('[data-testid="annual-imports-toggle"]').trigger('click');
    await wrapper.get('[data-testid="annual-payments-csv"] textarea').setValue('External ID\nupdated');
    await wrapper.get('[data-testid="annual-preview"]').trigger('click');
    await flushPromises();
    const table = wrapper.get('[data-testid="annual-payment-preview"]');
    expect(wrapper.get('[data-testid="annual-import-conflict"]').text()).toBe('history.annual_close.external.conflict_hint::1');
    expect(wrapper.get('[data-testid="annual-select-exact"]').attributes('disabled')).toBeDefined();
    const filter = table.get('[data-testid="annual-payment-filter"] select');
    await filter.setValue('included');
    expect(table.text()).toContain('same');
    expect(table.findAll('[data-testid="annual-payment-choose"][disabled]')).toHaveLength(2);
    await filter.setValue('conflict');
    const previous = table.get('[data-testid="annual-record-conflict"]');
    expect(previous.element.textContent).toContain(saved.ref);
    expect(previous.element.textContent).toContain(saved.address);
    expect(previous.text()).toContain(saved.amount);
    expect(table.text()).toContain(corrected.amount);
    expect(table.get('[data-testid="annual-payment-choose"]').attributes('disabled')).toBeDefined();
    await table.get('[data-testid="annual-remove-conflict"]').trigger('click');
    expect(wrapper.find('[data-testid="annual-import-conflict"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="annual-import-apply"]').attributes('disabled')).toBeDefined();
    await table.get('[data-testid="annual-payment-choose"]').trigger('click');
    await wrapper.get('[data-testid="annual-import-confirm"] input').setValue(true);
    await wrapper.get('[data-testid="annual-import-apply"]').trigger('click');
    await submit(wrapper);
    expect(calculate).toHaveBeenCalledExactlyOnceWith({ payments: [unchanged, corrected], year: 2025 });
  });

  it('should flag missing or reassigned receipts and preserve the original decisions on discard', async () => {
    const missing = makePayment({ ref: 'missing' });
    const moved = makePayment({ ref: 'moved', txHash: '0x5678' });
    const inputs = { payments: [missing, moved], year: 2025 };
    const wrapper = mountForm(inputs);
    const preview = makePaymentPreview(missing);
    preview.payments[0].candidates = [];
    preview.payments.push(...makePaymentPreview({ ...moved, txHash: '0xabcd' }).payments);
    vi.mocked(previewAnnualImports).mockResolvedValue(preview);
    await wrapper.get('[data-testid="annual-imports-toggle"]').trigger('click');
    await wrapper.get('[data-testid="annual-payments-csv"] textarea').setValue('External ID\nchanged');
    await wrapper.get('[data-testid="annual-preview"]').trigger('click');
    await flushPromises();
    expect(wrapper.get('[data-testid="annual-import-conflict"]').text()).toBe('history.annual_close.external.conflict_hint::2');
    const conflicts = wrapper.findAll('[data-testid="annual-record-conflict"]');
    expect(conflicts[0].text()).toContain(missing.ref);
    expect(conflicts[1].text()).toContain(moved.txHash);
    expect(wrapper.get('[data-testid="annual-no-receipt"]').text()).toBe('history.annual_close.external.no_receipt');
    await wrapper.get('[data-testid="annual-import-clear"]').trigger('click');
    await submit(wrapper);
    expect(calculate).toHaveBeenCalledExactlyOnceWith(inputs);
  });

  it('should keep a collapsed preview, then revoke confirmation when an override claims the selected receipt', async () => {
    const wrapper = mountForm();
    vi.mocked(previewAnnualImports).mockResolvedValue(makePaymentPreview());
    const toggle = wrapper.get('[data-testid="annual-imports-toggle"]');
    await toggle.trigger('click');
    await wrapper.get('[data-testid="annual-payments-csv"] textarea').setValue('External ID\nexample');
    await wrapper.get('[data-testid="annual-preview"]').trigger('click');
    await flushPromises();
    await wrapper.get('[data-testid="annual-select-exact"]').trigger('click');
    await wrapper.get('[data-testid="annual-import-confirm"] input').setValue(true);
    await toggle.trigger('click');
    expect(toggle.attributes('aria-expanded')).toBe('false');
    expect(wrapper.get('[data-testid="annual-calculate"]').attributes('disabled')).toBeDefined();
    await toggle.trigger('click');
    expect(wrapper.get('[data-testid="annual-import-apply"]').attributes('disabled')).toBeUndefined();
    const overrides = wrapper.get('[data-testid="annual-overrides-csv"] textarea');
    await overrides.setValue('ref,treatment,reason\nevent_123,grant,Manual');
    expect(wrapper.get('[data-testid="annual-payment-choose"]').attributes('disabled')).toBeDefined();
    expect(wrapper.get('[data-testid="annual-import-apply"]').attributes('disabled')).toBeDefined();
    await overrides.setValue('');
    await wrapper.get('[data-testid="annual-payment-choose"]').trigger('click');
    await wrapper.get('[data-testid="annual-import-confirm"] input').setValue(true);
    await wrapper.get('[data-testid="annual-import-apply"]').trigger('click');
    await overrides.setValue('ref,treatment,reason\nevent_123,grant,Manual');
    await submit(wrapper);
    expect(calculate).not.toHaveBeenCalled();
    expect(wrapper.get('[data-testid="annual-import-error"]').text()).toBe('history.annual_close.external.conflict');
    await overrides.setValue('');
    await submit(wrapper);
    expect(calculate).toHaveBeenCalledExactlyOnceWith({ payments: [makePayment()], year: 2025 });
  });

  it('should search hundreds of transactions across pages and review the entire selection without losing a page of choices', async () => {
    const wrapper = mountForm();
    const payments = Array.from({ length: 400 }, (_, i) => makePayment({ ref: `event_${1000 + i}`, txHash: `0x${1000 + i}` }));
    vi.mocked(previewAnnualImports).mockResolvedValue({
      invalid: 0,
      payments: payments.flatMap(payment => makePaymentPreview(payment).payments),
      skipped: 0,
    });
    await wrapper.get('[data-testid="annual-imports-toggle"]').trigger('click');
    await wrapper.get('[data-testid="annual-payments-csv"] textarea').setValue('External ID\nexample');
    await wrapper.get('[data-testid="annual-preview"]').trigger('click');
    await flushPromises();
    const table = wrapper.get('[data-testid="annual-payment-preview"]');
    expect(table.findAll('[data-testid="annual-payment-choose"]')).toHaveLength(10);
    await table.get('[data-id="table-pagination-next"]').trigger('click');
    expect(table.text()).toContain('event_1010');
    await table.get('[data-testid="annual-payment-search"] input').setValue('event_1399');
    expect(table.text()).toContain('event_1399');
    expect(table.text()).not.toContain('event_1010');
    await table.get('[data-testid="annual-select-exact"]').trigger('click');
    expect(wrapper.get('[data-testid="annual-import-apply"]').text()).toBe('history.annual_close.external.apply::400');
    await table.get('[data-testid="annual-payment-filter"] select').setValue('selected');
    await table.get('[data-testid="annual-payment-choose"]').trigger('click');
    expect(table.text()).toContain('history.annual_close.no_matches');
    await wrapper.get('[data-testid="annual-import-confirm"] input').setValue(true);
    await wrapper.get('[data-testid="annual-import-apply"]').trigger('click');
    await submit(wrapper);
    expect(calculate).toHaveBeenCalledExactlyOnceWith({ payments: payments.slice(0, -1), year: 2025 });
  });

  it('should prevent accidental calculation from search and column inputs while allowing new lines in CSV text', async () => {
    const wrapper = mountForm({ payments: [makePayment()], year: 2025 });
    await wrapper.get('[data-testid="annual-review-imports"]').trigger('click');
    await wrapper.get('[data-testid="annual-imports-toggle"]').trigger('click');

    function pressEnter(selector: string): boolean {
      return wrapper.get(selector).element.dispatchEvent(new KeyboardEvent('keydown', { bubbles: true, cancelable: true, key: 'Enter' }));
    }

    expect(pressEnter('[data-testid="annual-records-search"] input')).toBe(false);
    expect(pressEnter('[data-testid="annual-payment-column"] input')).toBe(false);
    expect(pressEnter('[data-testid="annual-payments-csv"] textarea')).toBe(true);
    expect(pressEnter('[data-testid="annual-import-clear"]')).toBe(true);
  });

  it('should leave the previous page accessible after removing the last record on a page of accepted imports', async () => {
    const kusama = Array.from({ length: 11 }, (_, i) => makeKusama({ reference: `200-4?event=200-${100 + i}` }));
    const wrapper = mountForm({ kusama, year: 2025 });
    await wrapper.get('[data-testid="annual-review-imports"]').trigger('click');
    const records = wrapper.get('[data-testid="annual-records-table"]');
    await records.get('[data-id="table-pagination-next"]').trigger('click');
    expect(records.text()).toContain('200-4?event=200-110');
    await records.get('[data-testid="annual-remove-record"]').trigger('click');
    await flushPromises();
    expect(records.text()).toContain('200-4?event=200-100');
    expect(records.findAll('[data-testid="annual-remove-record"]')).toHaveLength(10);
    await records.get('[data-testid="annual-records-search"] input').setValue('200-109');
    expect(records.findAll('[data-testid="annual-remove-record"]')).toHaveLength(1);
    await submit(wrapper);
    expect(calculate).toHaveBeenCalledExactlyOnceWith({ kusama: kusama.slice(0, -1), year: 2025 });
  });

  it('should preview multiple Kusama files and kinds together, retaining only selected records and allowing removal', async () => {
    const wrapper = mountForm({ payments: [makePayment()], year: 2025 });
    await wrapper.get('[data-testid="annual-imports-toggle"]').trigger('click');
    await wrapper.get('[data-testid="annual-import-kusama"]').trigger('click');
    await wrapper.get('[data-testid="annual-kusama-address"] input').setValue(' Example wallet ');
    const files = [new File(['snapshot 1'], 'first.csv'), new File(['snapshot 2'], 'second.csv')];
    wrapper.get('[data-testid="annual-kusama-files"]').getComponent(FileUpload).vm.$emit('update:modelValue', files);
    await wrapper.get('[data-testid="annual-add-source"]').trigger('click');
    await wrapper.findAll('[data-testid="annual-kusama-kind"] select')[1].setValue('extrinsics');
    await wrapper.findAll('[data-testid="annual-kusama-csv"] textarea')[1].setValue('extrinsic CSV');
    await wrapper.get('[data-testid="annual-add-source"]').trigger('click');
    expect(wrapper.get('[data-testid="annual-preview"]').attributes('disabled')).toBeDefined();
    await wrapper.findAll('[data-testid="annual-remove-source"]')[2].trigger('click');
    const receipt = makeKusamaExtrinsic({ kind: 'receipt', reference: 'incoming' });
    vi.mocked(previewAnnualImports).mockResolvedValue({ duplicates: 3, kusama: [makeKusama(), receipt], skipped: 2, unclaimed: 1 });
    await wrapper.get('[data-testid="annual-preview"]').trigger('click');
    await flushPromises();
    expect(previewAnnualImports).toHaveBeenCalledExactlyOnceWith({
      kusamaAddress: 'Example wallet',
      kusamaFiles: [{ csv: 'snapshot 1', kind: 'relay' }, { csv: 'snapshot 2', kind: 'relay' }, { csv: 'extrinsic CSV', kind: 'extrinsics' }],
      year: 2025,
    }, expect.any(AbortSignal));
    expect(wrapper.find('[data-testid="annual-kusama-files"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="annual-kusama-counts"]').text()).toBe('history.annual_close.external.kusama_counts::2, 2, 1, 3, 0');
    expect(wrapper.get('[data-testid="annual-receipt-warning"]').text()).toBe('history.annual_close.external.review_receipts');
    await wrapper.get('[data-testid="annual-select-kusama"]').trigger('click');
    await wrapper.get('[data-testid="annual-import-confirm"] input').setValue(true);
    await wrapper.findAll('[data-testid="annual-kusama-choose"] input')[1].setValue(false);
    expect(wrapper.get('[data-testid="annual-import-apply"]').attributes('disabled')).toBeDefined();
    await wrapper.get('[data-testid="annual-selected-only"] input').setValue(true);
    expect(wrapper.get('[data-testid="annual-records-table"]').text()).not.toContain('incoming');
    await wrapper.get('[data-testid="annual-import-confirm"] input').setValue(true);
    await wrapper.get('[data-testid="annual-import-apply"]').trigger('click');
    await submit(wrapper);
    expect(calculate).toHaveBeenCalledExactlyOnceWith({ kusama: [makeKusama()], payments: [makePayment()], year: 2025 });
    await wrapper.get('[data-testid="annual-review-imports"]').trigger('click');
    await wrapper.get('[data-testid="annual-remove-record"]').trigger('click');
    await submit(wrapper);
    expect(calculate).toHaveBeenLastCalledWith({ kusama: [makeKusama()], year: 2025 });
  });

  it('should count overlapping Kusama snapshots once and skip already included rewards while keeping fees and sends distinct', async () => {
    const reward = makeKusama();
    const wrapper = mountForm({ kusama: [reward], year: 2025 });
    const fee = makeKusamaExtrinsic({ extrinsicIndex: '300-4', kind: 'fee' });
    const send = makeKusamaExtrinsic({ extrinsicIndex: '300-4', kind: 'send' });
    const next = makeKusama({ amount: '0.000000000001', reference: '200-4?event=200-11' });
    vi.mocked(previewAnnualImports).mockResolvedValue({
      duplicates: 2,
      kusama: [makeKusama(), next, send, fee, next],
      skipped: 0,
      unclaimed: 0,
    });
    await wrapper.get('[data-testid="annual-imports-toggle"]').trigger('click');
    await wrapper.get('[data-testid="annual-import-kusama"]').trigger('click');
    await wrapper.get('[data-testid="annual-kusama-kind"] select').setValue('asset_hub');
    await wrapper.get('[data-testid="annual-kusama-csv"] textarea').setValue('overlapping rewards');
    await wrapper.get('[data-testid="annual-preview"]').trigger('click');
    await flushPromises();
    expect(previewAnnualImports).toHaveBeenCalledExactlyOnceWith({
      kusamaFiles: [{ csv: 'overlapping rewards', kind: 'asset_hub' }],
      year: 2025,
    }, expect.any(AbortSignal));
    expect(wrapper.get('[data-testid="annual-kusama-counts"]').text()).toBe('history.annual_close.external.kusama_counts::4, 0, 0, 3, 1');
    expect(wrapper.find('[data-testid="annual-import-conflict"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="annual-kusama-totals"]').text()).toContain('history.annual_close.external.ksm_amount::0.012345678902');
    expect(wrapper.findAll('[data-testid="annual-kusama-choose"]')).toHaveLength(3);
    expect(wrapper.get('[data-testid="annual-records-table"]').text()).toContain('history.annual_close.external.included');
    await wrapper.get('[data-testid="annual-select-kusama"]').trigger('click');
    await wrapper.get('[data-testid="annual-import-confirm"] input').setValue(true);
    await wrapper.get('[data-testid="annual-import-apply"]').trigger('click');
    await submit(wrapper);
    expect(calculate).toHaveBeenCalledExactlyOnceWith({ kusama: [reward, next, send, fee], year: 2025 });
  });

  it.each([
    { field: 'amount', original: makeKusamaExtrinsic(), updated: makeKusamaExtrinsic({ amount: '0.010000000002' }) },
    { field: 'timestamp', original: makeKusamaExtrinsic(), updated: makeKusamaExtrinsic({ timestamp: 1741305603 }) },
    { field: 'index', original: makeKusamaExtrinsic(), updated: makeKusamaExtrinsic({ extrinsicIndex: '120-10' }) },
    { field: 'reward reference', original: makeKusama(), updated: makeKusama({ reference: '200-7?event=200-10' }) },
  ])('should flag a changed Kusama $field and require removal and confirmation before reapplying', async ({ original, updated }) => {
    const wrapper = mountForm({ kusama: [original], year: 2025 });
    const extra = makeKusama({ reference: '300-1?event=300-2', timestamp: 1741305610 });
    vi.mocked(previewAnnualImports).mockResolvedValue({ duplicates: 1, kusama: [updated, extra], skipped: 0, unclaimed: 0 });
    await wrapper.get('[data-testid="annual-imports-toggle"]').trigger('click');
    await wrapper.get('[data-testid="annual-import-kusama"]').trigger('click');
    await wrapper.get('[data-testid="annual-kusama-csv"] textarea').setValue('corrected');
    await wrapper.get('[data-testid="annual-preview"]').trigger('click');
    await flushPromises();
    expect(wrapper.get('[data-testid="annual-kusama-counts"]').text()).toBe('history.annual_close.external.kusama_counts::2, 0, 0, 1, 0');
    expect(wrapper.get('[data-testid="annual-import-conflict"]').text()).toBe('history.annual_close.external.conflict_hint::1');
    const table = wrapper.get('[data-testid="annual-records-table"]');
    expect(table.text()).not.toContain('history.annual_close.external.included');
    expect(table.findAll('[data-testid="annual-kusama-choose"]')).toHaveLength(1);
    const conflict = table.get('[data-testid="annual-record-conflict"]');
    expect(conflict.text()).toContain('history.annual_close.external.changed');
    expect(conflict.text()).toContain(original.amount);
    expect(conflict.text()).toContain(original.extrinsicIndex ?? original.reference);
    expect(conflict.text()).toContain('2025-03-07 00:00:02');
    expect(table.text()).toContain(updated.amount);
    expect(table.text()).toContain(updated.extrinsicIndex ?? updated.reference);
    expect(table.text()).toContain(new Date(updated.timestamp * 1000).toISOString().slice(0, 19).replace('T', ' '));
    await wrapper.get('[data-testid="annual-select-kusama"]').trigger('click');
    expect(wrapper.get('[data-testid="annual-import-apply"]').text()).toBe('history.annual_close.external.apply::1');
    await wrapper.get('[data-testid="annual-import-confirm"] input').setValue(true);
    await table.get('[data-testid="annual-conflicts-only"] input').setValue(true);
    expect(table.text()).not.toContain(extra.reference);
    await table.get('[data-testid="annual-remove-conflict"]').trigger('click');
    expect(wrapper.find('[data-testid="annual-import-conflict"]').exists()).toBe(false);
    expect(table.findAll('[data-testid="annual-kusama-choose"]')).toHaveLength(2);
    await wrapper.get('[data-testid="annual-select-kusama"]').trigger('click');
    expect(wrapper.get('[data-testid="annual-import-apply"]').attributes('disabled')).toBeDefined();
    await wrapper.get('[data-testid="annual-import-confirm"] input').setValue(true);
    await wrapper.get('[data-testid="annual-import-apply"]').trigger('click');
    await submit(wrapper);
    expect(calculate).toHaveBeenCalledExactlyOnceWith({ kusama: [updated, extra], year: 2025 });
  });

  it('should show extrinsic order alongside the hash and preserve numeric preview order even when selecting the fee first', async () => {
    const wrapper = mountForm();
    const reward = makeKusama({ network: 'relay', reference: '120-1?event=120-2' });
    const send = makeKusamaExtrinsic({ extrinsicIndex: '120-3' });
    const fee = makeKusamaExtrinsic({ extrinsicIndex: '120-3', kind: 'fee' });
    const grant = makeKusamaExtrinsic({ extrinsicIndex: '120-10', kind: 'grant', reference: `0x${'1'.repeat(64)}` });
    const kusama = [reward, send, fee, grant];
    vi.mocked(previewAnnualImports).mockResolvedValue({ duplicates: 0, kusama, skipped: 0, unclaimed: 0 });
    await wrapper.get('[data-testid="annual-imports-toggle"]').trigger('click');
    await wrapper.get('[data-testid="annual-import-kusama"]').trigger('click');
    await wrapper.get('[data-testid="annual-kusama-csv"] textarea').setValue('chronology');
    await wrapper.get('[data-testid="annual-preview"]').trigger('click');
    await flushPromises();
    const table = wrapper.get('[data-testid="annual-records-table"]');
    const indices = ['120-3', '120-3', '120-10'].map(value => `history.annual_close.external.extrinsic_index::${value}`);
    expect(table.findAll('[data-testid="annual-extrinsic-index"]').map(row => row.text())).toEqual(indices);
    expect(table.text()).toContain(reward.reference);
    expect(table.text()).toContain(send.reference);
    const checkboxes = table.findAll('[data-testid="annual-kusama-choose"] input');
    for (const index of [2, 3, 0, 1])
      await checkboxes[index].setValue(true);
    await wrapper.get('[data-testid="annual-import-confirm"] input').setValue(true);
    await wrapper.get('[data-testid="annual-import-apply"]').trigger('click');
    await wrapper.get('[data-testid="annual-review-imports"]').trigger('click');
    expect(wrapper.findAll('[data-testid="annual-extrinsic-index"]').map(row => row.text())).toEqual(indices);
    await submit(wrapper);
    expect(calculate).toHaveBeenCalledExactlyOnceWith({ kusama, year: 2025 });
  });

  it('should merge separate Kusama imports by block and extrinsic number and place each fee after its other legs', async () => {
    const fee = makeKusamaExtrinsic({ kind: 'fee' });
    const send = makeKusamaExtrinsic();
    const grant = makeKusamaExtrinsic({ extrinsicIndex: '120-10', kind: 'grant', reference: `0x${'1'.repeat(64)}` });
    const early = makeKusama({ network: 'relay', reference: '120-2?event=120-2' });
    const late = makeKusama({ network: 'relay', reference: '120-2?event=120-10' });
    const hub = makeKusama({ network: 'asset_hub', reference: '120-3?event=120-15' });
    const wrapper = mountForm({ kusama: [late, fee, grant], year: 2025 });
    vi.mocked(previewAnnualImports).mockResolvedValue({ duplicates: 0, kusama: [early, hub, send], skipped: 0, unclaimed: 0 });
    await wrapper.get('[data-testid="annual-imports-toggle"]').trigger('click');
    await wrapper.get('[data-testid="annual-import-kusama"]').trigger('click');
    await wrapper.get('[data-testid="annual-kusama-csv"] textarea').setValue('supplement');
    await wrapper.get('[data-testid="annual-preview"]').trigger('click');
    await flushPromises();
    await wrapper.get('[data-testid="annual-select-kusama"]').trigger('click');
    await wrapper.get('[data-testid="annual-import-confirm"] input').setValue(true);
    await wrapper.get('[data-testid="annual-import-apply"]').trigger('click');
    await submit(wrapper);
    expect(calculate).toHaveBeenCalledExactlyOnceWith({ kusama: [early, late, hub, send, fee, grant], year: 2025 });
  });

  it('should cancel stale payment lookups on edit and ignore late success or failure after clearing the import', async () => {
    const wrapper = mountForm();
    await wrapper.get('[data-testid="annual-imports-toggle"]').trigger('click');
    const input = wrapper.get('[data-testid="annual-payments-csv"] textarea');
    await input.setValue('External ID\nfirst');
    const first = makePendingPreview();
    const second = makePendingPreview();
    vi.mocked(previewAnnualImports).mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise);
    await wrapper.get('[data-testid="annual-preview"]').trigger('click');
    await flushPromises();
    const [request, signal] = vi.mocked(previewAnnualImports).mock.calls[0];
    expect(request).toStrictEqual({ paymentsCsv: 'External ID\nfirst', year: 2025 });
    expect(signal.aborted).toBe(false);
    await input.setValue('External ID\nsecond');
    expect(signal.aborted).toBe(true);
    await wrapper.get('[data-testid="annual-preview"]').trigger('click');
    await flushPromises();
    const [, secondSignal] = vi.mocked(previewAnnualImports).mock.calls[1];
    first.resolve(makePaymentPreview());
    await flushPromises();
    expect(wrapper.find('[data-testid="annual-payment-preview"]').exists()).toBe(false);
    expect(secondSignal.aborted).toBe(false);
    await wrapper.get('[data-testid="annual-import-clear"]').trigger('click');
    expect(secondSignal.aborted).toBe(true);
    second.reject(new Error('Late response'));
    await flushPromises();
    expect(wrapper.find('[data-testid="failure-strip"]').exists()).toBe(false);
    expect(wrapper.get<HTMLTextAreaElement>('[data-testid="annual-payments-csv"] textarea').element.value).toBe('');
    await submit(wrapper);
    expect(calculate).toHaveBeenCalledExactlyOnceWith({ year: 2025 });
  });

  it('should show a safe preview failure inline and retry without leaking invalid CSV content', async () => {
    const wrapper = mountForm();
    await wrapper.get('[data-testid="annual-imports-toggle"]').trigger('click');
    await wrapper.get('[data-testid="annual-payments-csv"] textarea').setValue('External ID\nfictional-value');
    vi.mocked(previewAnnualImports).mockRejectedValueOnce(new Error('invalid private-looking ID')).mockResolvedValueOnce(makePaymentPreview());
    await wrapper.get('[data-testid="annual-preview"]').trigger('click');
    await flushPromises();
    expect(wrapper.get('[data-testid="failure-strip"]').text()).toContain('history.annual_close.external.preview_failed');
    expect(wrapper.text()).not.toContain('invalid private-looking ID');
    await wrapper.get('[data-testid="annual-preview"]').trigger('click');
    await flushPromises();
    expect(wrapper.find('[data-testid="failure-strip"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="annual-payment-preview"]').text()).toContain('event_123');
    await wrapper.get('[data-testid="annual-principal-protocols"] input').setValue('spark');
    expect(wrapper.find('[data-testid="annual-payment-preview"]').exists()).toBe(false);
    expect(wrapper.get<HTMLTextAreaElement>('[data-testid="annual-payments-csv"] textarea').element.value).toBe('');
  });

  it('should identify the configured backend by origin alone before previewing either source', async () => {
    const wrapper = mountForm();
    const url = vi.spyOn(api, 'baseURL', 'get').mockReturnValue('https://fictional:sample@books.invalid:8443/private-path/?session=hidden#fragment');
    await wrapper.get('[data-testid="annual-imports-toggle"]').trigger('click');
    const notice = wrapper.get('[data-testid="annual-import-privacy"]');
    expect(notice.text()).toContain('history.annual_close.external.privacy');
    expect(notice.text()).toContain('history.annual_close.external.backend::https://books.invalid:8443');
    await wrapper.get('[data-testid="annual-import-kusama"]').trigger('click');
    expect(notice.text()).toContain('https://books.invalid:8443');
    expect(wrapper.html()).not.toMatch(/fictional|sample@|private-path|hidden#fragment/);
    expect(previewAnnualImports).not.toHaveBeenCalled();
    url.mockRestore();
  });

  it('should preserve confirmed imports and a selected parent through an incomplete year edit', async () => {
    const inputs = { kusama: [makeKusama()], parentId: 7, payments: [makePayment()], year: 2025 };
    const wrapper = mountForm(inputs, [makeAnnualSummary({ approved: true, identifier: 7, year: 2024 })]);
    const year = wrapper.get('[data-testid="annual-year"] input');
    await year.setValue('202');
    expect(wrapper.get('[data-testid="annual-review-imports"]').text()).toContain('history.annual_close.external.review::1, 1');
    expect(wrapper.find('[data-testid="annual-import-year-conflict"]').exists()).toBe(false);
    await submit(wrapper);
    expect(calculate).not.toHaveBeenCalled();
    await year.setValue('2025');
    await submit(wrapper);
    expect(calculate).toHaveBeenCalledExactlyOnceWith(inputs);
  });

  it('should retain the staged payment preview while the year is incomplete and restore it for the same year', async () => {
    const wrapper = mountForm();
    const year = wrapper.get('[data-testid="annual-year"] input');
    vi.mocked(previewAnnualImports).mockResolvedValue(makePaymentPreview());
    await wrapper.get('[data-testid="annual-imports-toggle"]').trigger('click');
    await wrapper.get('[data-testid="annual-payments-csv"] textarea').setValue('External ID\nfirst');
    await wrapper.get('[data-testid="annual-preview"]').trigger('click');
    await flushPromises();
    await wrapper.get('[data-testid="annual-select-exact"]').trigger('click');
    await year.setValue('202');
    expect(wrapper.text()).toContain('history.annual_close.validation.year');
    await year.setValue('2025');
    expect(wrapper.get('[data-testid="annual-import-apply"]').text()).toBe('history.annual_close.external.apply::1');
    await wrapper.get('[data-testid="annual-import-confirm"] input').setValue(true);
    await wrapper.get('[data-testid="annual-import-apply"]').trigger('click');
    await submit(wrapper);
    expect(calculate).toHaveBeenCalledExactlyOnceWith({ payments: [makePayment()], year: 2025 });
  });

  it('should cancel a stale preview but preserve confirmed records across a different UTC year', async () => {
    const wrapper = mountForm({ kusama: [makeKusama()], payments: [makePayment()], year: 2025 });
    await wrapper.get('[data-testid="annual-imports-toggle"]').trigger('click');
    await wrapper.get('[data-testid="annual-payments-csv"] textarea').setValue('External ID\nfirst');
    const pending = makePendingPreview();
    vi.mocked(previewAnnualImports).mockReturnValueOnce(pending.promise);
    await wrapper.get('[data-testid="annual-preview"]').trigger('click');
    await flushPromises();
    expect(wrapper.find('[data-testid="annual-included"]').exists()).toBe(true);
    await wrapper.get('[data-testid="annual-year"] input').setValue('2026');
    expect(vi.mocked(previewAnnualImports).mock.calls[0][1].aborted).toBe(true);
    pending.resolve(makePaymentPreview());
    await flushPromises();
    expect(wrapper.find('[data-testid="annual-payment-preview"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="annual-included"]').exists()).toBe(true);
    expect(wrapper.get('[data-testid="annual-import-year-conflict"]').text()).toBe('history.annual_close.external.wrong_year');
    expect(wrapper.get('[data-testid="annual-calculate"]').attributes('disabled')).toBeDefined();
    await submit(wrapper);
    expect(calculate).not.toHaveBeenCalled();
    await wrapper.get('[data-testid="annual-year"] input').setValue('2025');
    expect(wrapper.find('[data-testid="annual-import-year-conflict"]').exists()).toBe(false);
    await submit(wrapper);
    expect(calculate).toHaveBeenCalledExactlyOnceWith({ kusama: [makeKusama()], payments: [makePayment()], year: 2025 });
  });

  it('should report a failed Kusama file read and keep nested server feedback with the included records', async () => {
    const wrapper = mountForm({ payments: [makePayment()], year: 2025 });
    await wrapper.get('[data-testid="annual-imports-toggle"]').trigger('click');
    await wrapper.get('[data-testid="annual-import-kusama"]').trigger('click');
    const file = new File(['missing'], 'temporary.csv');
    vi.spyOn(file, 'text').mockRejectedValueOnce(new Error('read denied'));
    wrapper.get('[data-testid="annual-kusama-files"]').getComponent(FileUpload).vm.$emit('update:modelValue', [file]);
    await flushPromises();
    await wrapper.get('[data-testid="annual-preview"]').trigger('click');
    await flushPromises();
    expect(wrapper.get('[data-testid="failure-strip"]').text()).toContain('history.annual_close.external.read_failed');
    expect(previewAnnualImports).not.toHaveBeenCalled();
    await wrapper.get('[data-testid="annual-import-clear"]').trigger('click');
    calculate.mockRejectedValueOnce(new ApiValidationError('{"payments":{"0":{"ref":["Receipt changed"]}}}'));
    await submit(wrapper);
    expect(wrapper.get('[data-testid="annual-import-error"]').text()).toBe('Receipt changed');
    const record = wrapper.find('[data-testid="annual-review-imports"]');
    assert(record.exists());
    await record.trigger('click');
    await wrapper.get('[data-testid="annual-remove-record"]').trigger('click');
    expect(wrapper.find('[data-testid="annual-import-error"]').exists()).toBe(false);
  });

  it('should calculate from zero with no CSV or parent and return the new revision', async () => {
    const wrapper = mountForm();
    await submit(wrapper);
    expect(calculate).toHaveBeenCalledExactlyOnceWith({ year: 2025 });
    expect(wrapper.emitted('calculated')).toEqual([[makeAnnualDetail()]]);
  });

  it('should group mapped custody assets only when explicitly selected', async () => {
    const wrapper = mountForm();
    const check = wrapper.get('[data-testid="annual-pool-custody"] input');
    await check.setValue(true);
    await submit(wrapper);
    expect(calculate).toHaveBeenLastCalledWith({ poolCustody: true, year: 2025 });
    await check.setValue(false);
    await submit(wrapper);
    expect(calculate).toHaveBeenLastCalledWith({ year: 2025 });
  });

  it('should offer annual reset with the same threshold and closing prices while keeping cost as the default', async () => {
    const wrapper = mountForm();
    const policy = wrapper.get<HTMLSelectElement>('[data-testid="annual-policy"] select');
    expect(policy.element.value).toBe('cost');
    expect(wrapper.find('[data-testid="annual-policy-hint"]').exists()).toBe(false);
    expect(policy.get('option[value="annual_reset"]').text()).toBe('history.annual_close.annual_reset');
    await policy.setValue('annual_reset');
    expect(wrapper.get('[data-testid="annual-policy-hint"]').text()).toBe('history.annual_close.valuation_hint');
    await wrapper.get('[data-testid="annual-threshold"] input').setValue('0.0250');
    await wrapper.get('[data-testid="annual-add-price"]').trigger('click');
    await wrapper.get('[data-testid="annual-price-asset"] input').setValue('ETH');
    await wrapper.get('[data-testid="annual-price-value"] input').setValue('19.75');
    await wrapper.get('[data-testid="annual-price-reason"] input').setValue('Closing quote');
    await submit(wrapper);
    const quote = { asset: 'ETH', price: '19.75', reason: 'Closing quote', timestamp: 1767225600 };
    expect(calculate).toHaveBeenCalledExactlyOnceWith({ policy: 'annual_reset', prices: [quote], threshold: '0.0250', year: 2025 });

    await policy.setValue('lower_of_cost');
    expect(wrapper.get('[data-testid="annual-policy-hint"]').text()).toBe('history.annual_close.valuation_hint');
    await submit(wrapper);
    expect(calculate).toHaveBeenLastCalledWith({ policy: 'lower_of_cost', prices: [quote], threshold: '0.0250', year: 2025 });
  });

  it('should adjust an approved opening only by explicit choice with both full files, a reason and optional rounding', async () => {
    const wrapper = mountForm({ parentId: 7, year: 2025 }, [
      makeAnnualSummary({ approved: true, identifier: 3, year: 2024 }),
      makeAnnualSummary({ approved: true, identifier: 7, year: 2024 }),
    ]);
    const source = wrapper.get<HTMLSelectElement>('[data-testid="annual-opening"] select');
    expect(source.element.value).toBe('parent');
    expect(wrapper.find('[data-testid="annual-opening-warning"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="annual-opening-reason"]').exists()).toBe(false);
    await source.setValue('adjusted_parent');
    expect(wrapper.get('[data-testid="annual-opening-warning"]').text()).toContain('history.annual_close.opening_warning');
    expect(wrapper.get('[data-testid="annual-parent"] select').text()).toBe('history.annual_close.revision::7, 2024');
    const reason = wrapper.get('[data-testid="annual-opening-reason"]');
    await reason.get('textarea').setValue('   ');
    await submit(wrapper);
    expect(calculate).not.toHaveBeenCalled();
    expect(reason.text()).toContain('history.annual_close.validation.opening_reason');
    const positions = wrapper.get('[data-testid="annual-positions-csv"]');
    const costs = wrapper.get('[data-testid="annual-costs-csv"]');
    expect(positions.text()).toContain('history.annual_close.validation.csv');
    expect(costs.text()).toContain('history.annual_close.validation.csv');
    positions.getComponent(FileUpload).vm.$emit('update:modelValue', new File(['positions'], 'corrected.csv'));
    await flushPromises();
    await costs.get('textarea').setValue('costs');
    await wrapper.get('[data-testid="annual-opening-rounding"] input').setValue(true);
    await reason.get('textarea').setValue('x'.repeat(2001));
    await submit(wrapper);
    expect(calculate).not.toHaveBeenCalled();
    expect(reason.text()).toContain('history.annual_close.validation.opening_reason');
    await reason.get('textarea').setValue('Restored omitted receipts');
    calculate.mockRejectedValueOnce(new ApiValidationError('{"opening_change_reason":["Explain the correction"]}'));
    await submit(wrapper);
    expect(reason.text()).toContain('Explain the correction');
    await reason.get('textarea').setValue('Restored receipt tokens for the lending position');
    await submit(wrapper);
    expect(calculate).toHaveBeenLastCalledWith({
      allowOpeningRounding: true,
      costsCsv: 'costs',
      openingChangeReason: 'Restored receipt tokens for the lending position',
      parentId: 7,
      positionsCsv: 'positions',
      year: 2025,
    });
    expect(reason.text()).not.toContain('Explain the correction');
    await source.setValue('parent');
    expect(wrapper.find('[data-testid="annual-positions-csv"]').exists()).toBe(false);
    await submit(wrapper);
    expect(calculate).toHaveBeenLastCalledWith({ parentId: 7, year: 2025 });
  });

  it('should block corrected openings with stale ancestors while allowing an independent CSV opening', async () => {
    const { inputs } = makeAdjustedClose();
    const wrapper = mountForm(inputs, [
      makeAnnualSummary({ approved: true, identifier: 1, year: 2023 }),
      makeAnnualSummary({ approved: true, identifier: 7, parentId: 1, year: 2024 }),
      makeAnnualSummary({ approved: true, identifier: 15, year: 2023 }),
    ]);
    expect(wrapper.get('[data-testid="annual-superseded"]').text()).toBe('history.annual_close.updated_ancestor::2023, 15, 2024');
    expect(wrapper.get('[data-testid="annual-parent"] select').attributes('disabled')).toBeDefined();
    expect(wrapper.get('[data-testid="annual-calculate"]').attributes('disabled')).toBeDefined();
    await submit(wrapper);
    expect(calculate).not.toHaveBeenCalled();
    await wrapper.get('[data-testid="annual-opening"] select').setValue('csv');
    expect(wrapper.find('[data-testid="annual-superseded"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="annual-opening-reason"]').exists()).toBe(false);
    await submit(wrapper);
    expect(calculate).toHaveBeenCalledExactlyOnceWith({
      allowOpeningRounding: true,
      costsCsv: inputs.costsCsv,
      positionsCsv: inputs.positionsCsv,
      year: 2025,
    });
  });

  it('should accept two opening files, an independent correction file and editable pasted CSV text', async () => {
    const wrapper = mountForm();
    await wrapper.get('[data-testid="annual-opening"] select').setValue('csv');
    const positions = wrapper.get('[data-testid="annual-positions-csv"]').getComponent(FileUpload);
    const costs = wrapper.get('[data-testid="annual-costs-csv"]').getComponent(FileUpload);
    const corrections = wrapper.get('[data-testid="annual-adjustments-csv"]').getComponent(FileUpload);
    await wrapper.get('[data-testid="annual-opening-rounding"] input').setValue(true);
    positions.vm.$emit('update:modelValue', new File(['positions'], 'positions.csv'));
    await flushPromises();
    await submit(wrapper);
    expect(wrapper.get('[data-testid="annual-costs-csv"]').text()).toContain('history.annual_close.validation.csv');
    expect(calculate).not.toHaveBeenCalled();

    costs.vm.$emit('update:modelValue', new File(['costs'], 'costs.csv'));
    corrections.vm.$emit('update:modelValue', new File(['adjustments'], 'adjustments.csv'));
    await flushPromises();
    await wrapper.get('[data-testid="annual-positions-csv"] textarea').setValue('edited positions');
    await submit(wrapper);
    expect(calculate).toHaveBeenLastCalledWith({
      adjustmentsCsv: 'adjustments',
      allowOpeningRounding: true,
      costsCsv: 'costs',
      positionsCsv: 'edited positions',
      year: 2025,
    });
    await wrapper.get('[data-testid="annual-opening"] select').setValue('zero');
    expect(wrapper.find('[data-testid="annual-opening-rounding"]').exists()).toBe(false);
    await submit(wrapper);
    expect(calculate).toHaveBeenLastCalledWith({ adjustmentsCsv: 'adjustments', year: 2025 });
  });

  it('should attach a large quote sheet alongside individual prices, merge mappings and opt into exact protocol identifiers', async () => {
    const wrapper = mountForm(makeAnnualInputs());
    const pricesCsv = ['asset,timestamp,price,reason', ...Array.from({ length: 400 }, (_, i) => `ETH,${1735689600 + i},17.125,Synthetic price`)].join('\r\n');
    const quotes = wrapper.get('[data-testid="annual-prices-csv"]').getComponent(FileUpload);
    quotes.vm.$emit('update:modelValue', new File([pricesCsv], 'prices.csv'));
    await flushPromises();

    const mapping = wrapper.get('[data-testid="annual-mappings-csv"] textarea');
    await mapping.setValue('asset,pool\nlegacy_eth,ETH');
    const protocols = wrapper.get('[data-testid="annual-principal-protocols"] input');
    await protocols.setValue('spark,spark');
    await submit(wrapper);
    expect(wrapper.get('[data-testid="annual-mappings-csv"]').text()).toContain('history.annual_close.validation.duplicate');
    expect(wrapper.get('[data-testid="annual-principal-protocols"]').text()).toContain('history.annual_close.validation.protocols');
    expect(calculate).not.toHaveBeenCalled();

    await mapping.setValue('asset,pool\r\n"btc_in","BTC"\r\neth_in,ETH');
    await protocols.setValue('spark, aave-v3, ExactCase');
    await submit(wrapper);
    expect(calculate).toHaveBeenCalledExactlyOnceWith({
      ...makeAnnualInputs(),
      mappings: [{ asset: 'legacy_eth', pool: 'ETH' }, { asset: 'btc_in', pool: 'BTC' }, { asset: 'eth_in', pool: 'ETH' }],
      pricesCsv,
      principalProtocols: ['spark', 'aave-v3', 'ExactCase'],
    });
  });

  it('should offer receipt units only for individual overrides and guide both CSV and manual decisions', async () => {
    const { rules, settlements } = makeAnnualInputs();
    const wrapper = mountForm({ rules, settlements, year: 2025 });
    await wrapper.get('[data-testid="annual-add-override"]').trigger('click');
    const guide = '[data-testid="annual-receipt-units-hint"]';
    const treatment = wrapper.get('[data-testid="annual-override-treatment"] select');
    const option = 'option[value="receipt_units"]';
    expect(treatment.get(option).text()).toBe('history.annual_close.treatment.receipt_units');
    expect(wrapper.get('[data-testid="annual-rule-treatment"]').find(option).exists()).toBe(false);
    expect(wrapper.find(guide).exists()).toBe(false);
    const overridesCsv = 'ref,treatment,reason\nshare_credit,receipt_units,Returned shares';
    const csv = wrapper.get('[data-testid="annual-overrides-csv"] textarea');
    await csv.setValue(overridesCsv);
    expect(wrapper.get(guide).text()).toContain('history.annual_close.receipt_units_hint');
    await csv.setValue('');
    expect(wrapper.find(guide).exists()).toBe(false);
    await treatment.setValue('receipt_units');
    expect(wrapper.get(guide).text()).toContain('history.annual_close.receipt_units_pooling');
    await csv.setValue(overridesCsv);
    await wrapper.get('[data-testid="annual-override-ref"] input').setValue('share_debit');
    await wrapper.get('[data-testid="annual-override-reason"] input').setValue('Share debit');
    await submit(wrapper);
    expect(calculate).toHaveBeenCalledExactlyOnceWith({
      overrides: [{ reason: 'Share debit', ref: 'share_debit', treatment: 'receipt_units' }],
      overridesCsv,
      rules,
      settlements,
      year: 2025,
    });
  });

  it('should explain why a receipt unit override cannot settle an invoice and allow another reference', async () => {
    const { settlements } = makeAnnualInputs();
    const overrides = [{ reason: 'Share debit', ref: 'fee_321', treatment: 'receipt_units' as const }];
    const wrapper = mountForm({ overrides, settlements, year: 2025 });
    const field = wrapper.get('[data-testid="annual-settlement-ref"]');
    await submit(wrapper);
    expect(field.text()).toContain('history.annual_close.validation.receipt_settlement');
    expect(calculate).not.toHaveBeenCalled();
    await field.get('input').setValue('invoice_fee');
    await submit(wrapper);
    expect(calculate).toHaveBeenCalledExactlyOnceWith({
      overrides,
      settlements: settlements?.map(row => ({ ...row, ref: 'invoice_fee' })),
      year: 2025,
    });
  });

  it('should send an override file with individual decisions, show a duplicate reference error and retry with corrected CSV', async () => {
    const inputs = makeAnnualInputs();
    const wrapper = mountForm(inputs);
    const overridesCsv = 'ref,treatment,reason\r\nevent_123,grant,"Grant, year 1"\r\n';
    const overrides = wrapper.get('[data-testid="annual-overrides-csv"]');
    expect(overrides.text()).toContain('ref,treatment,reason');
    const file = new File([overridesCsv], 'decisions.csv');
    overrides.getComponent(FileUpload).vm.$emit('update:modelValue', file);
    await flushPromises();

    calculate.mockRejectedValueOnce(new Error('Duplicate reference in overrides row 2'));
    await submit(wrapper);
    expect(calculate).toHaveBeenCalledExactlyOnceWith({ ...inputs, overridesCsv });
    expect(wrapper.get('[data-testid="failure-strip"]').text()).toContain('Duplicate reference in overrides row 2');
    expect(wrapper.emitted('calculated')).toBeUndefined();

    const corrected = 'ref,treatment,reason\nevent_456,grant,"Grant, year 1"';
    await overrides.get('textarea').setValue(corrected);
    await submit(wrapper);
    expect(calculate).toHaveBeenLastCalledWith({ ...inputs, overridesCsv: corrected });
    expect(wrapper.find('[data-testid="failure-strip"]').exists()).toBe(false);
    expect(wrapper.emitted('calculated')).toEqual([[makeAnnualDetail()]]);
  });

  it('should keep each large sheet in one scrollable field on rerun and clear just the chosen CSV', async () => {
    function sheet(header: string, row: (index: number) => string): string {
      return [header, ...Array.from({ length: 400 }, (_, i) => row(i))].join('\r\n');
    }

    const inputs: AnnualInputs = {
      adjustmentsCsv: sheet(
        'timestamp,location,address,protocol,asset,amount,direction,price,category,treatment,reason',
        i => `${1735689600 + i},test,,,ETH,1,in,2,gift,income,Correction ${i}`,
      ),
      costsCsv: sheet('asset,avg cost,original avg cost,amount,depreciated', i => `test_${i},2,2,1,false`),
      mappings: Array.from({ length: 400 }, (_, i) => ({ asset: `legacy_${i}`, pool: 'ETH' })),
      overridesCsv: sheet('ref,treatment,reason', i => `event_${i},neutral,"Review, row ${i}"`),
      positionsCsv: sheet('location,address,asset,amount,eur cost basis', i => `test,,test_${i},1,2`),
      pricesCsv: sheet('asset,timestamp,price,reason', i => `ETH,${1735689600 + i},2,Quote ${i}`),
      year: 2025,
    };
    const wrapper = mountForm(inputs);
    for (const name of ['positions', 'costs', 'adjustments', 'mappings', 'prices', 'overrides']) {
      const area = wrapper.get(`[data-testid="annual-${name}-csv"]`);
      const fields = area.findAll('textarea');
      expect(fields).toHaveLength(1);
      expect(fields[0].attributes('rows')).toBe('3');
      expect(fields[0].element.value.split('\n')).toHaveLength(401);
    }
    expect(wrapper.find('[data-testid="annual-override-ref"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="annual-price-value"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="annual-mapping-asset"]').exists()).toBe(false);
    await submit(wrapper);
    expect(calculate).toHaveBeenCalledExactlyOnceWith(inputs);

    const overrides = wrapper.get('[data-testid="annual-overrides-csv"]');
    await overrides.get('textarea').trigger('focus');
    await overrides.get('[data-id="clear-btn"]').trigger('click');
    await submit(wrapper);
    expect(calculate).toHaveBeenLastCalledWith({ ...inputs, overridesCsv: '' });
  });

  it('should validate bulk mappings and route an invalid imported pool back to the CSV field', async () => {
    const wrapper = mountForm();
    const mapping = wrapper.get('[data-testid="annual-mappings-csv"] textarea');
    for (const invalid of ['symbol,pool\nA,ETH', 'asset,pool\nA', 'asset,pool\nA,B,C', 'asset,pool\nA,']) {
      await mapping.setValue(invalid);
      await submit(wrapper);
      expect(wrapper.get('[data-testid="annual-mappings-csv"]').text()).toContain('history.annual_close.validation.mappings');
    }
    expect(calculate).not.toHaveBeenCalled();
    calculate.mockRejectedValueOnce(new ApiValidationError('{"mappings":{"0":{"pool":["Unknown canonical asset"]}}}'));
    await mapping.setValue('asset,pool\nA,B');
    await submit(wrapper);
    expect(wrapper.get('[data-testid="annual-mappings-csv"]').text()).toContain('Unknown canonical asset');
  });

  it('should disable calculation during a file read and explain a failed read inline', async () => {
    const wrapper = mountForm({ adjustmentsCsv: 'previous corrections', year: 2025 });
    const file = new File(['invalid'], 'corrections.csv');
    let rejectRead: (error: Error) => void = () => {};
    vi.spyOn(file, 'text').mockReturnValue(new Promise<string>((resolve, reject) => {
      rejectRead = reject;
    }));
    wrapper.get('[data-testid="annual-adjustments-csv"]').getComponent(FileUpload).vm.$emit('update:modelValue', file);
    await submit(wrapper);
    expect(wrapper.get('[data-testid="annual-calculate"]').attributes('disabled')).toBeDefined();
    expect(calculate).not.toHaveBeenCalled();
    rejectRead(new Error('Read failed'));
    await flushPromises();
    expect(wrapper.get('[data-testid="failure-strip"]').text()).toContain('history.annual_close.read_error::corrections.csv');
    await submit(wrapper);
    expect(calculate).not.toHaveBeenCalled();
    const corrections = wrapper.get<HTMLTextAreaElement>('[data-testid="annual-adjustments-csv"] textarea');
    expect(corrections.element.value).toBe('previous corrections');
    await corrections.setValue('replacement');
    await submit(wrapper);
    expect(calculate).toHaveBeenCalledExactlyOnceWith({ adjustmentsCsv: 'replacement', year: 2025 });
  });

  it('should exclude an approved parent whose opening was superseded and allow a fresh choice of opening', async () => {
    const wrapper = mountForm({ year: 2025 }, [
      makeAnnualSummary({ approved: true, identifier: 1, year: 2023 }),
      makeAnnualSummary({ approved: true, identifier: 2, parentId: 1, year: 2024 }),
      makeAnnualSummary({ approved: true, identifier: 4, year: 2023 }),
    ]);
    await wrapper.get('[data-testid="annual-opening"] select').setValue('parent');
    expect(wrapper.get('[data-testid="annual-superseded"]').text()).toBe('history.annual_close.updated_ancestor::2023, 4, 2024');
    expect(wrapper.get('[data-testid="annual-parent"] select').attributes('disabled')).toBeDefined();
    expect(wrapper.findAll('[data-testid="annual-parent"] option')).toHaveLength(0);
    expect(wrapper.get('[data-testid="annual-calculate"]').attributes('disabled')).toBeDefined();
    await submit(wrapper);
    expect(calculate).not.toHaveBeenCalled();
    await wrapper.get('[data-testid="annual-opening"] select').setValue('zero');
    expect(wrapper.find('[data-testid="annual-superseded"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="annual-calculate"]').attributes('disabled')).toBeUndefined();
    await submit(wrapper);
    expect(calculate).toHaveBeenCalledExactlyOnceWith({ year: 2025 });
  });

  it('should offer only eligible parents and clear the selection when the year changes', async () => {
    const wrapper = mountForm(makeAnnualInputs(), [
      makeAnnualSummary({ approved: true, identifier: 4, year: 2024 }),
      makeAnnualSummary({ approved: false, identifier: 5, year: 2024 }),
      makeAnnualSummary({ approved: true, identifier: 6, year: 2023 }),
    ]);
    await wrapper.get('[data-testid="annual-opening"] select').setValue('parent');
    expect(wrapper.get('[data-testid="annual-parent"] select').text()).toBe('history.annual_close.revision::4, 2024');
    await submit(wrapper);
    expect(wrapper.get('[data-testid="annual-parent"]').text()).toContain('history.annual_close.validation.parent');
    await wrapper.get('[data-testid="annual-parent"] select').setValue('4');
    await submit(wrapper);
    const [payload] = calculate.mock.calls[0];
    expect(payload.parentId).toBe(4);
    expect(payload).not.toHaveProperty('positionsCsv');
    expect(payload).not.toHaveProperty('costsCsv');

    await wrapper.get('[data-testid="annual-year"] input').setValue('2024');
    await submit(wrapper);
    expect(wrapper.get('[data-testid="annual-parent"]').text()).toContain('history.annual_close.validation.parent');
    expect(calculate).toHaveBeenCalledTimes(1);
  });

  it('should turn edits to mappings, prices, overrides, rules, invoices and notes into typed inputs', async () => {
    const wrapper = mountForm();
    for (const name of ['mapping', 'price', 'override', 'rule', 'settlement'])
      await wrapper.get(`[data-testid="annual-add-${name}"]`).trigger('click');

    await submit(wrapper);
    expect(wrapper.text()).toContain('history.annual_close.validation.required');
    expect(wrapper.text()).toContain('history.annual_close.validation.date');
    expect(calculate).not.toHaveBeenCalled();

    await wrapper.get('[data-testid="annual-mapping-pool"]').setValue('ETH');
    for (const [field, value] of Object.entries({
      'mapping-asset': 'legacy_eth',
      'override-reason': 'Invoice paid',
      'override-ref': 'event_123',
      'price-asset': 'ETH',
      'price-reason': 'Closing quote',
      'price-value': '19.000000000000000012',
      'rule-category': 'receive',
      'rule-contains': ' Test grant ',
      'rule-reason': 'Pilot program',
      'settlement-amount': '17.00000000000000002',
      'settlement-booked': '16.45',
      'settlement-currency': 'USD',
      'settlement-date': '2025-01-03',
      'settlement-invoice': 'INV-9',
      'settlement-ref': 'fee_321',
      'threshold': '0.0500',
    })) {
      await wrapper.get(`[data-testid="annual-${field}"] input`).setValue(value);
    }
    await wrapper.get('[data-testid="annual-policy"] select').setValue('lower_of_cost');
    await wrapper.get('[data-testid="annual-same-pool-swap"] input').setValue(true);
    await wrapper.get('[data-testid="annual-rule-treatment"] select').setValue('grant');
    await wrapper.get('[data-testid="annual-override-treatment"] select').setValue('invoiced');
    await wrapper.get('[data-testid="annual-settlement-fee"] input').setValue(true);
    await wrapper.get('[data-testid="annual-notes"] textarea').setValue('Reconciled with the synthetic book.');
    await submit(wrapper);

    const { adjustmentsCsv, costsCsv, positionsCsv, ...expected } = makeAnnualInputs();
    expect(calculate).toHaveBeenCalledExactlyOnceWith(expected);
  });

  it('should preserve every saved parameter on rerun and remove only the rows chosen for deletion', async () => {
    const inputs = makeAnnualInputs();
    const wrapper = mountForm(inputs);
    await submit(wrapper);
    expect(calculate).toHaveBeenCalledExactlyOnceWith(inputs);

    for (const name of ['mapping', 'price', 'override', 'rule', 'settlement'])
      await wrapper.get(`[data-testid="annual-remove-${name}"]`).trigger('click');

    await submit(wrapper);
    expect(calculate).toHaveBeenLastCalledWith({ ...inputs, mappings: [], overrides: [], prices: [], rules: [], settlements: [] });
  });

  it('should show nested validation messages on the matching invoice and list errors in the form', async () => {
    calculate.mockRejectedValueOnce(new ApiValidationError('{"settlements":{"0":{"booked_eur":["Invalid EUR amount"]}}}'))
      .mockRejectedValueOnce(new ApiValidationError('{"settlements":["Duplicate invoice match"]}'));
    const wrapper = mountForm(makeAnnualInputs());
    await submit(wrapper);
    expect(wrapper.get('[data-testid="annual-settlement-booked"]').text()).toContain('Invalid EUR amount');
    await wrapper.get('[data-testid="annual-settlement-booked"] input').setValue('10.5');
    expect(wrapper.text()).not.toContain('Invalid EUR amount');
    await submit(wrapper);
    expect(wrapper.get('[data-testid="failure-strip"]').text()).toContain('Duplicate invoice match');
  });

  it('should keep entered values and show server field errors and calculation failures where the user can retry', async () => {
    calculate.mockRejectedValueOnce(new ApiValidationError('{"threshold":["Threshold out of range"]}'))
      .mockRejectedValueOnce(new Error('Unrecognized opening asset'));
    const wrapper = mountForm();
    await wrapper.get('[data-testid="annual-notes"] textarea').setValue('Keep this');
    await submit(wrapper);
    expect(wrapper.get('[data-testid="annual-threshold"]').text()).toContain('Threshold out of range');
    await wrapper.get('[data-testid="annual-threshold"] input').setValue('0.2');
    expect(wrapper.text()).not.toContain('Threshold out of range');

    await submit(wrapper);
    expect(wrapper.get('[data-testid="failure-strip"]').text()).toContain('Unrecognized opening asset');
    await submit(wrapper);
    expect(wrapper.find('[data-testid="failure-strip"]').exists()).toBe(false);
    expect(calculate).toHaveBeenLastCalledWith({ notes: 'Keep this', threshold: '0.2', year: 2025 });
  });
});
