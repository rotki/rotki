import type { AnnualDetail } from '@/modules/history/annual-close/types';
import type { useAnnualCloseApi } from '@/modules/history/annual-close/use-annual-close-api';
import { makeAdjustedClose, makeAnnualDetail, makeAnnualInputs, makeAnnualReport, makeAnnualSummary, makeKusama, makePayment, makePaymentPreview, makePendingPreview } from '@test/fixtures/annual-close';
import { FiatDisplayStub } from '@test/stubs/FiatDisplay';
import { RuiAlertStub } from '@test/stubs/RuiAlert';
import { RuiIconStub } from '@test/stubs/RuiIcon';
import { flushPromises, mount, RouterLinkStub, type VueWrapper } from '@vue/test-utils';
import { set } from '@vueuse/shared';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { defineComponent, nextTick } from 'vue';
import { useConfirmStore } from '@/modules/core/common/use-confirm-store';
import { previewAnnualImports } from '@/modules/history/annual-close/annual-preview-api';
import { useSettingsRepo } from '@/modules/settings/settings-repo';
import AnnualClosePage from '@/pages/history/pnl/annual.vue';
import { createRuiPlugin } from '@/plugins/rui';

type Api = ReturnType<typeof useAnnualCloseApi>;

const { api, calculating, scrambleData } = await vi.hoisted(async () => {
  const { computed, ref } = await import('vue');
  const { get } = await import('@vueuse/shared');
  const calculating = ref<boolean>(false);
  return {
    api: {
      approve: vi.fn<Api['approve']>(),
      calculate: vi.fn<Api['calculate']>(),
      calculating: computed<boolean>(() => get(calculating)),
      deleteDraft: vi.fn<Api['deleteDraft']>(),
      download: vi.fn<Api['download']>(),
      list: vi.fn<Api['list']>(),
      load: vi.fn<Api['load']>(),
    } satisfies Api,
    calculating,
    scrambleData: ref<boolean>(false),
  };
});

const registerLeave = vi.hoisted(() => vi.fn<(guard: () => Promise<boolean>) => void>());
vi.mock('vue-router', () => ({ onBeforeRouteLeave: registerLeave }));
vi.mock('@/modules/history/annual-close/use-annual-close-api', () => ({ useAnnualCloseApi: (): Api => api }));
vi.mock('@/modules/history/annual-close/annual-preview-api', () => ({ previewAnnualImports: vi.fn<typeof previewAnnualImports>() }));
vi.mock('@/modules/settings/use-scramble', () => ({ useScramble: (): { scrambleData: typeof scrambleData } => ({ scrambleData }) }));

const FileUpload = defineComponent({
  name: 'RuiFileUpload',
  props: ['modelValue'],
  emits: ['update:modelValue'],
  template: '<div>{{ modelValue?.name }}</div>',
});

async function mountPage(warnings?: string[]): Promise<VueWrapper> {
  const wrapper = mount(AnnualClosePage, {
    global: {
      config: {
        warnHandler: warnings
          ? (message: string): void => {
              warnings.push(message);
            }
          : undefined,
      },
      plugins: [createRuiPlugin({})],
      stubs: {
        AssetSelect: true,
        FiatDisplay: FiatDisplayStub,
        RouterLink: RouterLinkStub,
        RuiAlert: RuiAlertStub,
        RuiFileUpload: FileUpload,
        RuiIcon: RuiIconStub,
        RuiMenu: {
          emits: ['update:modelValue'],
          props: ['modelValue'],
          template: `
            <div>
              <slot name="activator" :attrs="{ onClick: () => $emit('update:modelValue', true) }" />
              <slot v-if="modelValue" />
            </div>`,
        },
        RuiMenuSelect: {
          emits: ['update:modelValue'],
          props: ['modelValue', 'keyAttr', 'textAttr', 'options', 'disabled'],
          template: `
            <select :value="modelValue" :disabled="disabled" @change="$emit('update:modelValue', options[$event.target.selectedIndex][keyAttr])">
              <option v-for="item in options" :key="item[keyAttr]" :value="item[keyAttr]">{{ item[textAttr] }}</option>
            </select>`,
        },
        ValueDisplay: FiatDisplayStub,
      },
    },
  });
  await flushPromises();
  return wrapper;
}

describe('annual close page', () => {
  function setEnabled(annualCloseEnabled: boolean): void {
    const repo = useSettingsRepo();
    repo.updateAccounting({ ...repo.accounting, annualCloseEnabled });
  }

  beforeEach(() => {
    setActivePinia(createPinia());
    setEnabled(true);
    registerLeave.mockClear();
    set(scrambleData, false);
    set(calculating, false);
    api.approve.mockReset().mockResolvedValue(makeAnnualDetail({ approved: true }));
    api.calculate.mockReset().mockResolvedValue(makeAnnualDetail({ identifier: 13 }));
    api.deleteDraft.mockReset().mockResolvedValue(undefined);
    api.download.mockReset().mockResolvedValue(undefined);
    api.list.mockReset().mockResolvedValue([makeAnnualSummary()]);
    api.load.mockReset().mockResolvedValue(makeAnnualDetail());
    vi.mocked(previewAnnualImports).mockReset();
  });

  it('should confirm draft deletion and return to the form after deleting the last draft', async () => {
    const wrapper = await mountPage();
    api.list.mockResolvedValue([]);
    await wrapper.get('[data-testid="annual-delete-draft"]').trigger('click');
    expect(api.deleteDraft).not.toHaveBeenCalled();
    await wrapper.get('[data-testid="inline-confirm-accept"]').trigger('click');
    await flushPromises();
    expect(api.deleteDraft).toHaveBeenCalledExactlyOnceWith(12);
    expect(wrapper.find('[data-testid="annual-form"]').exists()).toBe(true);
  });

  it('should keep the draft visible when a comparison still needs it', async () => {
    api.deleteDraft.mockRejectedValue(new Error('Comparison needs this draft'));
    const wrapper = await mountPage();
    await wrapper.get('[data-testid="annual-delete-draft"]').trigger('click');
    await wrapper.get('[data-testid="inline-confirm-accept"]').trigger('click');
    await flushPromises();
    expect(wrapper.text()).toContain('Comparison needs this draft');
    expect(wrapper.find('[data-testid="annual-review"]').exists()).toBe(true);
  });

  it('should never offer to delete approved evidence', async () => {
    api.load.mockResolvedValue(makeAnnualDetail({ approved: true }));
    const wrapper = await mountPage();
    expect(wrapper.find('[data-testid="annual-rollover"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="annual-delete-draft"]').exists()).toBe(false);
  });

  it('should keep a disabled profile out of the report even if the page mounts', async () => {
    setEnabled(false);
    const wrapper = await mountPage();
    expect(wrapper.text()).toContain('accounting_settings.annual_close.disabled');
    expect(wrapper.find('[data-testid="annual-form"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="annual-review"]').exists()).toBe(false);
    expect(api.list).not.toHaveBeenCalled();
  });

  it('should stop loading at the revision list if the profile opts out during the request', async () => {
    api.list.mockImplementationOnce(async () => {
      setEnabled(false);
      return [makeAnnualSummary()];
    });
    const wrapper = await mountPage();
    expect(wrapper.text()).toContain('accounting_settings.annual_close.disabled');
    expect(api.list).toHaveBeenCalledOnce();
    expect(api.load).not.toHaveBeenCalled();
  });

  it('should hide a loaded report and its actions when the profile opts out', async () => {
    const wrapper = await mountPage();
    expect(wrapper.find('[data-testid="annual-review"]').exists()).toBe(true);
    setEnabled(false);
    await nextTick();
    expect(wrapper.text()).toContain('accounting_settings.annual_close.disabled');
    expect(wrapper.find('[data-testid="annual-review"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="annual-revisions"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="annual-refresh"]').exists()).toBe(false);
  });

  it('should hide an unsaved draft on opt-out without discarding it or dropping its leave guard', async () => {
    api.list.mockResolvedValue([]);
    const wrapper = await mountPage();
    await wrapper.get('[data-testid="annual-notes"] textarea').setValue('Unsaved example');
    setEnabled(false);
    await nextTick();
    expect(wrapper.text()).toContain('accounting_settings.annual_close.disabled');
    expect(wrapper.find('[data-testid="annual-form"]').exists()).toBe(false);
    expect(window.dispatchEvent(new Event('beforeunload', { cancelable: true }))).toBe(false);
    setEnabled(true);
    await nextTick();
    expect(wrapper.get('[data-testid="annual-notes"] textarea').element).toHaveProperty('value', 'Unsaved example');
  });

  it('should guard navigation and browser unload on the first unsaved close, including while privacy mode hides it', async () => {
    api.list.mockResolvedValue([]);
    const wrapper = await mountPage();
    const confirm = useConfirmStore();
    const [[leave]] = registerLeave.mock.calls;
    await expect(leave()).resolves.toBe(true);
    expect(window.dispatchEvent(new Event('beforeunload', { cancelable: true }))).toBe(true);
    await wrapper.get('[data-testid="annual-notes"] textarea').setValue('Fictional unsaved draft');
    expect(window.dispatchEvent(new Event('beforeunload', { cancelable: true }))).toBe(false);
    const declined = leave();
    expect(confirm.confirmation).toMatchObject({
      message: 'history.annual_close.leave_message',
      primaryAction: 'common.actions.discard',
      title: 'history.annual_close.leave_title',
    });
    confirm.dismiss();
    await expect(declined).resolves.toBe(false);
    set(scrambleData, true);
    await nextTick();
    const accepted = leave();
    expect(confirm.visible).toBe(true);
    expect(wrapper.html()).not.toContain('Fictional unsaved draft');
    confirm.confirm();
    await expect(accepted).resolves.toBe(true);
    set(scrambleData, false);
    await nextTick();
    await wrapper.get('[data-testid="annual-inputs"]').trigger('submit');
    await flushPromises();
    await expect(leave()).resolves.toBe(true);
    expect(window.dispatchEvent(new Event('beforeunload', { cancelable: true }))).toBe(true);
  });

  it('should ask before abandoning a pending import and stop asking after it is cleared', async () => {
    const wrapper = await mountPage();
    const confirm = useConfirmStore();
    const [[leave]] = registerLeave.mock.calls;
    await wrapper.get('[data-testid="annual-adjust"]').trigger('click');
    await wrapper.get('[data-testid="annual-imports-toggle"]').trigger('click');
    await wrapper.get('[data-testid="annual-payments-csv"] textarea').setValue('External ID\nexample');
    const answer = leave();
    expect(confirm.confirmation.message).toBe('history.annual_close.leave_message');
    confirm.dismiss();
    await expect(answer).resolves.toBe(false);
    await wrapper.get('[data-testid="annual-import-clear"]').trigger('click');
    await expect(leave()).resolves.toBe(true);
    expect(confirm.visible).toBe(false);
  });

  it('should default a new calculation to the latest eligible opening and warn before abandoning it', async () => {
    const year = new Date().getUTCFullYear() - 1;
    const parent = makeAnnualDetail({ approved: true, identifier: 7, inputs: { poolCustody: true, year: year - 1 }, year: year - 1 });
    api.list.mockResolvedValue([makeAnnualSummary({ year }), parent]);
    api.load.mockResolvedValueOnce(makeAnnualDetail({ year })).mockResolvedValueOnce(parent);
    const wrapper = await mountPage();
    await wrapper.get('[data-testid="annual-new"]').trigger('click');
    await flushPromises();
    const source = wrapper.get<HTMLSelectElement>('[data-testid="annual-opening"]');
    expect(source.element.value).toBe('parent');
    expect(wrapper.get<HTMLInputElement>('[data-testid="annual-pool-custody"] input').element.checked).toBe(true);
    await source.setValue('zero');
    expect(wrapper.get('[data-testid="annual-independent-warning"]').text()).toContain('history.annual_close.independent_warning');
    await source.setValue('parent');
    await wrapper.get('[data-testid="annual-inputs"]').trigger('submit');
    await flushPromises();
    expect(api.calculate).toHaveBeenCalledExactlyOnceWith({ parentId: 7, policy: 'cost', poolCustody: true, year });
  });

  it('should explain that leaving a dirty form does not stop a running calculation', async () => {
    const wrapper = await mountPage();
    const confirm = useConfirmStore();
    const [[leave]] = registerLeave.mock.calls;
    await wrapper.get('[data-testid="annual-new"]').trigger('click');
    await wrapper.get('[data-testid="annual-notes"] textarea').setValue('Draft');
    set(calculating, true);
    await nextTick();
    const answer = leave();
    expect(confirm.confirmation.message).toBe('history.annual_close.leave_running');
    expect(confirm.confirmation.primaryAction).toBe('common.actions.continue');
    confirm.dismiss();
    await expect(answer).resolves.toBe(false);
    expect(wrapper.find('[data-testid="annual-progress"]').exists()).toBe(true);
  });

  it('should require confirmation to clear conflicting imports before calculating a different year', async () => {
    const inputs = { kusama: [makeKusama()], payments: [makePayment()], year: 2025 };
    api.load.mockResolvedValue(makeAnnualDetail({ inputs }));
    const wrapper = await mountPage();
    await wrapper.get('[data-testid="annual-adjust"]').trigger('click');
    await wrapper.get('[data-testid="annual-year"] input').setValue('2026');
    expect(wrapper.get('[data-testid="annual-import-year-conflict"]').text()).toBe('history.annual_close.external.wrong_year');
    expect(wrapper.get('[data-testid="annual-imports-toggle"]').attributes('disabled')).toBeDefined();
    await wrapper.get('[data-testid="annual-review-imports"]').trigger('click');
    expect(wrapper.find('[data-testid="annual-remove-record"]').exists()).toBe(false);
    await wrapper.get('[data-testid="annual-clear-included"]').trigger('click');
    await wrapper.get('[data-testid="inline-confirm-cancel"]').trigger('click');
    await wrapper.get('[data-testid="annual-inputs"]').trigger('submit');
    await flushPromises();
    expect(api.calculate).not.toHaveBeenCalled();
    expect(wrapper.get('[data-testid="annual-calculate"]').attributes('disabled')).toBeDefined();
    await wrapper.get('[data-testid="annual-clear-included"]').trigger('click');
    await wrapper.get('[data-testid="inline-confirm-accept"]').trigger('click');
    expect(wrapper.find('[data-testid="annual-import-year-conflict"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="annual-calculate"]').attributes('disabled')).toBeUndefined();
    await wrapper.get('[data-testid="annual-inputs"]').trigger('submit');
    await flushPromises();
    expect(api.calculate).toHaveBeenCalledExactlyOnceWith({ year: 2026 });
    expect(inputs).toStrictEqual({ kusama: [makeKusama()], payments: [makePayment()], year: 2025 });
  });

  it('should refresh a superseded parent in place and preserve corrections until explicit reselection', async () => {
    const current = makeAdjustedClose();
    const parent = makeAnnualSummary({ approved: true, identifier: 7, year: 2024 });
    const replacement = makeAnnualSummary({ approved: true, identifier: 18, year: 2024 });
    api.list.mockResolvedValueOnce([current, parent])
      .mockRejectedValueOnce(new Error('Could not read the latest summaries'))
      .mockResolvedValueOnce([replacement, current, parent]);
    api.load.mockResolvedValue(current);
    const wrapper = await mountPage();
    await wrapper.get('[data-testid="annual-adjust"]').trigger('click');
    const notes = 'Keep the corrected opening evidence';
    await wrapper.get('[data-testid="annual-notes"] textarea').setValue(notes);
    const refresh = wrapper.get('[data-testid="annual-refresh-openings"]');
    await refresh.trigger('click');
    await flushPromises();
    expect(wrapper.get('[data-testid="failure-strip"]').text()).toContain('Could not read the latest summaries');
    await refresh.trigger('click');
    await flushPromises();
    expect(api.list).toHaveBeenCalledTimes(3);
    expect(api.load).toHaveBeenCalledExactlyOnceWith(12);
    expect(wrapper.find('[data-testid="failure-strip"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="annual-superseded"]').text()).toBe('history.annual_close.updated_parent::2024, 18');
    expect(wrapper.get<HTMLTextAreaElement>('[data-testid="annual-notes"] textarea').element.value).toBe(notes);
    expect(wrapper.get('[data-testid="annual-calculate"]').attributes('disabled')).toBeDefined();
    await wrapper.get('[data-testid="annual-inputs"]').trigger('submit');
    await flushPromises();
    expect(api.calculate).not.toHaveBeenCalled();
    await wrapper.get('[data-testid="annual-parent"]').setValue('18');
    await wrapper.get('[data-testid="annual-inputs"]').trigger('submit');
    await flushPromises();
    expect(api.calculate).toHaveBeenCalledExactlyOnceWith({ ...current.inputs, compareTo: 12, notes, parentId: 18 });
  });

  it('should hide filenames in privacy mode, abort the pending preview and discard its source without losing approved records', async () => {
    const payment = makePayment({ ref: 'confirmed_receipt' });
    api.load.mockResolvedValue(makeAnnualDetail({ inputs: { payments: [payment], year: 2025 } }));
    const wrapper = await mountPage();
    await wrapper.get('[data-testid="annual-adjust"]').trigger('click');
    await wrapper.get('[data-testid="annual-review-imports"]').trigger('click');
    await wrapper.get('[data-testid="annual-imports-toggle"]').trigger('click');
    const csv = wrapper.get('[data-testid="annual-payments-csv"]');
    csv.getComponent(FileUpload).vm.$emit('update:modelValue', new File(['External ID\nprivate_sample'], 'fictional.csv'));
    await flushPromises();
    expect(wrapper.text()).toContain('fictional.csv');
    expect(wrapper.text()).toContain('confirmed_receipt');
    const pending = makePendingPreview();
    vi.mocked(previewAnnualImports).mockReturnValueOnce(pending.promise);
    await wrapper.get('[data-testid="annual-preview"]').trigger('click');
    await flushPromises();
    const [, signal] = vi.mocked(previewAnnualImports).mock.calls[0];
    expect(signal.aborted).toBe(false);
    set(scrambleData, true);
    await flushPromises();
    expect(signal.aborted).toBe(true);
    expect(wrapper.text()).not.toContain('fictional.csv');
    expect(wrapper.text()).not.toContain('confirmed_receipt');
    pending.resolve(makePaymentPreview());
    await flushPromises();
    set(scrambleData, false);
    await flushPromises();
    expect(wrapper.find('[data-testid="annual-payment-preview"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="annual-imports-toggle"]').attributes('aria-expanded')).toBe('false');
    await wrapper.get('[data-testid="annual-imports-toggle"]').trigger('click');
    expect(wrapper.get<HTMLTextAreaElement>('[data-testid="annual-payments-csv"] textarea').element.value).toBe('');
    expect(wrapper.text()).not.toContain('fictional.csv');
    await wrapper.get('[data-testid="annual-inputs"]').trigger('submit');
    await flushPromises();
    expect(api.calculate).toHaveBeenCalledExactlyOnceWith({ compareTo: 12, payments: [payment], year: 2025 });
  });

  it('should show saved records read-only and clear all imports on confirmation in a new revision without changing the saved one', async () => {
    const inputs = { kusama: [makeKusama()], payments: [makePayment()], year: 2025 };
    api.load.mockResolvedValue(makeAnnualDetail({ approved: true, inputs }));
    const wrapper = await mountPage();
    await wrapper.get('[data-testid="annual-review-imports"]').trigger('click');
    const table = wrapper.get('[data-testid="annual-records-table"]');
    expect(table.text()).toContain('0x1234');
    expect(table.text()).toContain('200-4?event=200-10');
    expect(table.find('[data-testid="annual-remove-record"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="annual-clear-included"]').exists()).toBe(false);
    await wrapper.get('[data-testid="annual-adjust"]').trigger('click');
    await wrapper.get('[data-testid="annual-clear-included"]').trigger('click');
    expect(wrapper.find('[data-testid="annual-included"]').exists()).toBe(true);
    await wrapper.get('[data-testid="inline-confirm-accept"]').trigger('click');
    expect(wrapper.find('[data-testid="annual-included"]').exists()).toBe(false);
    await wrapper.get('[data-testid="annual-inputs"]').trigger('submit');
    await flushPromises();
    expect(api.calculate).toHaveBeenCalledExactlyOnceWith({ compareTo: 12, year: 2025 });
    expect(inputs).toStrictEqual({ kusama: [makeKusama()], payments: [makePayment()], year: 2025 });
  });

  it('should offer the first calculation, prevent duplicate submissions and review the returned revision', async () => {
    api.list.mockResolvedValue([]);
    let finish: (detail: AnnualDetail) => void = () => {};
    api.calculate.mockReturnValue(new Promise<AnnualDetail>((resolve) => {
      finish = resolve;
    }));
    const wrapper = await mountPage();
    expect(api.load).not.toHaveBeenCalled();
    await wrapper.get('[data-testid="annual-year"] input').setValue('2025');
    const form = wrapper.get('[data-testid="annual-inputs"]');
    await form.trigger('submit');
    await form.trigger('submit');
    expect(api.calculate).toHaveBeenCalledExactlyOnceWith({ year: 2025 });
    expect(wrapper.get('[data-testid="annual-calculate"]').attributes('disabled')).toBeDefined();
    finish(makeAnnualDetail());
    await flushPromises();
    expect(wrapper.get('[data-testid="annual-review"]').text()).toContain('history.annual_close.revision::2025, 12');
    expect(wrapper.get('[data-testid="annual-status"]').text()).toBe('history.annual_close.draft');
    expect(wrapper.find('[data-testid="annual-comparison"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="annual-inputs"]').exists()).toBe(false);
  });

  it('should render a low revision identifier alongside task progress without duplicate Vue keys', async () => {
    const warnings: string[] = [];
    api.list.mockResolvedValue([]);
    api.calculate.mockImplementationOnce(async () => {
      set(calculating, true);
      return makeAnnualDetail({ identifier: 2 });
    });
    const wrapper = await mountPage(warnings);
    await wrapper.get('[data-testid="annual-inputs"]').trigger('submit');
    await flushPromises();
    expect(wrapper.get('[data-testid="annual-review"]').text()).toContain('history.annual_close.revision::2025, 2');
    expect(wrapper.find('[data-testid="annual-progress"]').exists()).toBe(true);
    expect(warnings).toEqual([]);
    set(calculating, false);
    await nextTick();
    expect(wrapper.find('[data-testid="annual-progress"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="annual-review"]').text()).toContain('history.annual_close.revision::2025, 2');
  });

  it('should show blocking issues and start an independent revision with a targeted price while preserving the original', async () => {
    const report = makeAnnualReport();
    report.issues = [{ blocking: true, message: 'Missing ETH quote', ref: 'event_123' }];
    const inputs = makeAnnualInputs();
    const detail = makeAnnualDetail({ inputs, issueCount: 1, policy: 'lower_of_cost', report });
    api.load.mockResolvedValue(detail);
    const wrapper = await mountPage();
    expect(wrapper.get('[data-testid="annual-blocking"]').text()).toBe('history.annual_close.blocked::1');
    expect(wrapper.get('[data-testid="annual-approve"]').attributes('disabled')).toBeDefined();
    expect(wrapper.text()).toContain('Missing ETH quote');
    await wrapper.get('[data-testid="annual-set-price"]').trigger('click');
    expect(wrapper.find('[data-testid="annual-approve"]').exists()).toBe(false);
    await wrapper.findAll('[data-testid="annual-price-value"] input')[1].setValue('18.76');
    await wrapper.findAll('[data-testid="annual-price-reason"] input')[1].setValue('Event quote');
    await wrapper.get('[data-testid="annual-inputs"]').trigger('submit');
    await flushPromises();
    expect(api.calculate).toHaveBeenCalledExactlyOnceWith({
      ...inputs,
      compareTo: 12,
      prices: [...(inputs.prices ?? []), { asset: 'ETH', price: '18.76', reason: 'Event quote', timestamp: 1741305601 }],
    });
    expect(wrapper.get('[data-testid="annual-review"]').text()).toContain('history.annual_close.revision::2025, 13');
    await wrapper.get('[data-testid="annual-revisions"]').setValue('12');
    await flushPromises();
    expect(api.load).toHaveBeenLastCalledWith(12);
    expect(wrapper.text()).toContain('Missing ETH quote');
    expect(detail.inputs).toEqual(makeAnnualInputs());
  });

  it('should compare a quick treatment edit to the current draft and show the signed change from that revision', async () => {
    const report = makeAnnualReport();
    report.comparison = {
      changedCategories: 2,
      changedPools: 1,
      firstChange: 'event_123',
      revisionId: 12,
      totalPnl: '-18.123456789012345678',
    };
    const inputs = {
      compareTo: 12,
      overrides: [{ reason: 'Program grant', ref: 'event_123', treatment: 'grant' as const }],
      year: 2025,
    };
    api.load.mockResolvedValue(makeAnnualDetail({ inputs: { compareTo: 5, year: 2025 } }));
    api.calculate.mockResolvedValueOnce(makeAnnualDetail({ identifier: 13, inputs, report }));
    const wrapper = await mountPage();
    await wrapper.get('[data-testid="annual-tab-journal"]').trigger('click');
    await wrapper.get('[data-testid="annual-set-treatment"]').trigger('click');
    await wrapper.get('[data-testid="annual-override-treatment"]').setValue('grant');
    await wrapper.get('[data-testid="annual-override-reason"] input').setValue('Program grant');
    await wrapper.get('[data-testid="annual-inputs"]').trigger('submit');
    await flushPromises();
    expect(api.calculate).toHaveBeenCalledExactlyOnceWith(inputs);
    const comparison = wrapper.get('[data-testid="annual-comparison"]');
    expect(comparison.text()).toContain('history.annual_close.pnl_change::12');
    expect(comparison.text()).toContain('history.annual_close.changed_categories::2');
    expect(comparison.text()).toContain('history.annual_close.changed_pools::1');
    expect(comparison.text()).toContain('history.annual_close.first_change::event_123');
    const netChange = comparison.get('[data-testid="fiat-display"]');
    expect(netChange.attributes('data-currency')).toBe('EUR');
    expect(netChange.attributes('data-pnl')).toBe('true');
    expect(netChange.text()).toBe('-18.123456789012345678');
  });

  it('should reconcile an adjusted opening against its parent independently of a same-year PnL comparison', async () => {
    const detail = makeAdjustedClose();
    detail.inputs.compareTo = 10;
    detail.report.comparison = {
      changedCategories: 1,
      changedPools: 0,
      changes: [{ change: 'added', kind: 'category', name: 'grant', pnl: '9' }],
      firstChange: 'ordinary_event',
      revisionId: 10,
      totalPnl: '9',
    };
    api.list.mockResolvedValue([detail, makeAnnualSummary({ approved: true, identifier: 7, year: 2024 })]);
    api.load.mockResolvedValue(detail);
    const wrapper = await mountPage();
    expect(wrapper.text()).toContain('history.annual_close.adjusted_revision::2024, 7');
    const opening = wrapper.get('[data-testid="annual-opening-changes"]');
    expect(opening.text()).toContain('Remove a duplicated position.');
    expect(opening.text()).toContain('Restore receipt evidence.');
    expect(opening.text()).toContain('history.annual_close.opening_delta::7');
    expect(opening.text()).toContain('history.annual_close.opening_effect');
    expect(opening.text()).not.toContain('history.annual_close.changed_categories');
    expect(opening.text()).not.toContain('history.annual_close.first_change');
    const delta = opening.get('[data-testid="fiat-display"]');
    expect(delta.text()).toBe('-17.000000000000000001');
    expect(delta.attributes('data-currency')).toBe('EUR');
    expect(delta.attributes('data-pnl')).toBe('false');
    const comparison = wrapper.get('[data-testid="annual-comparison"]');
    expect(comparison.text()).toContain('history.annual_close.pnl_change::10');
    expect(comparison.get('[data-testid="fiat-display"]').text()).toBe('9');
    const pools = opening.get('[data-testid="annual-opening-pools"]');
    const categories = comparison.get('[data-testid="annual-changes-categories"]');
    expect(pools.attributes('aria-controls')).not.toBe(categories.attributes('aria-controls'));
    await categories.trigger('click');
    await pools.trigger('click');
    expect(pools.attributes('aria-expanded')).toBe('true');
    const table = opening.get('[data-testid="annual-changes-table"]');
    expect(table.text()).toContain('history.annual_close.opening_pool_changes::7');
    expect(table.text()).toContain('ETH');
    expect(table.text()).toContain('history.annual_close.change_updated');
    expect(table.text()).not.toContain('history.annual_close.reversal');
    expect(table.text()).not.toContain('history.annual_close.book_value');
    expect(table.findAll('[data-testid="fiat-display"]').map(cell => cell.text())).toEqual(['-1', '-0.25', '-17.000000000000000001']);
    await opening.get('[data-testid="annual-opening-positions"]').trigger('click');
    expect(pools.attributes('aria-expanded')).toBe('false');
    expect(opening.text()).toContain('history.annual_close.opening_position_changes::7');
    expect(opening.text()).toContain('Example wallet');
    expect(opening.text()).toContain('sp_eth');
    expect(opening.get('[data-testid="annual-position-before"]').text()).toContain('3.000000000000000001');
    expect(opening.get('[data-testid="annual-position-after"]').text()).toContain('2.000000000000000002');
    expect(categories.attributes('aria-expanded')).toBe('true');
    expect(comparison.get('[data-testid="annual-changes-table"]').text()).toContain('grant');
    set(scrambleData, true);
    await nextTick();
    expect(wrapper.find('[data-testid="annual-opening-changes"]').exists()).toBe(false);
    expect(wrapper.text()).not.toContain('Remove a duplicated position.');
    expect(wrapper.text()).not.toContain('Example wallet');
  });

  it('should show omitted receipt evidence even when the pool balance and carrying value are unchanged', async () => {
    const detail = makeAdjustedClose();
    detail.inputs.positionsCsv = 'location,address,protocol,asset,pool,amount,eur cost basis\nethereum,Example wallet,spark,legacy_eth,ETH,2,17';
    detail.inputs.openingChangeReason = 'Clear unsupported receipt evidence.';
    detail.report.openingChanges = {
      carry: '0',
      changedPools: 1,
      changedPositions: 1,
      changes: [{ amount: '0', carry: '0', change: 'updated', kind: 'asset', name: 'ETH', outstanding: '0' }],
      positions: [{
        address: 'Example wallet',
        afterAmount: '2',
        afterReceiptAmount: '',
        afterReceiptAsset: '',
        asset: 'legacy_eth',
        beforeAmount: '2',
        beforeReceiptAmount: '2.001',
        beforeReceiptAsset: 'sp_eth',
        location: 'ethereum',
        pool: 'ETH',
        protocol: 'spark',
      }],
      revisionId: 7,
    };
    api.list.mockResolvedValue([detail, makeAnnualSummary({ approved: true, identifier: 7, year: 2024 })]);
    api.load.mockResolvedValue(detail);
    const wrapper = await mountPage();
    const opening = wrapper.get('[data-testid="annual-opening-changes"]');
    expect(opening.get('[data-testid="fiat-display"]').text()).toBe('0');
    expect(opening.get('[data-testid="annual-opening-pools"]').text()).toContain('history.annual_close.changed_pools::1');
    expect(wrapper.find('[data-testid="annual-comparison"]').exists()).toBe(false);
    await opening.get('[data-testid="annual-opening-positions"]').trigger('click');
    expect(opening.get('[data-testid="annual-position-before"]').text()).toContain('sp_eth');
    expect(opening.get('[data-testid="annual-position-after"]').text()).toBe('2');
  });

  it('should restore both opening files and the reason on a same-year revision but roll over only the new approval', async () => {
    const detail = makeAdjustedClose();
    api.list.mockResolvedValue([detail, makeAnnualSummary({ approved: true, identifier: 7, year: 2024 })]);
    api.load.mockResolvedValue(detail);
    const revised = { ...detail, identifier: 13, inputs: { ...detail.inputs, compareTo: 12 } };
    api.calculate.mockResolvedValueOnce(revised);
    api.approve.mockResolvedValueOnce({ ...revised, approved: true });
    const wrapper = await mountPage();
    await wrapper.get('[data-testid="annual-adjust"]').trigger('click');
    expect(wrapper.get<HTMLSelectElement>('[data-testid="annual-opening"]').element.value).toBe('adjusted_parent');
    expect(wrapper.get<HTMLSelectElement>('[data-testid="annual-parent"]').element.value).toBe('7');
    expect(wrapper.get<HTMLTextAreaElement>('[data-testid="annual-opening-reason"] textarea').element.value).toBe(detail.inputs.openingChangeReason);
    expect(wrapper.get<HTMLTextAreaElement>('[data-testid="annual-positions-csv"] textarea').element.value).toContain('2.000000000000000002');
    expect(wrapper.get<HTMLTextAreaElement>('[data-testid="annual-costs-csv"] textarea').element.value).toContain('ETH,17,17,2,false');
    expect(wrapper.get<HTMLInputElement>('[data-testid="annual-opening-rounding"] input').element.checked).toBe(true);
    await wrapper.get('[data-testid="annual-inputs"]').trigger('submit');
    await flushPromises();
    expect(api.calculate).toHaveBeenCalledExactlyOnceWith({ ...detail.inputs, compareTo: 12 });
    expect(wrapper.find('[data-testid="annual-rollover"]').exists()).toBe(false);
    await wrapper.get('[data-testid="annual-approve"]').trigger('click');
    await wrapper.get('[data-testid="inline-confirm-accept"]').trigger('click');
    await flushPromises();
    expect(api.approve).toHaveBeenCalledExactlyOnceWith(13);
    await wrapper.get('[data-testid="annual-rollover"]').trigger('click');
    expect(wrapper.get<HTMLSelectElement>('[data-testid="annual-opening"]').element.value).toBe('parent');
    expect(wrapper.get<HTMLSelectElement>('[data-testid="annual-parent"]').element.value).toBe('13');
    expect(wrapper.find('[data-testid="annual-opening-reason"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="annual-positions-csv"]').exists()).toBe(false);
    await wrapper.get('[data-testid="annual-inputs"]').trigger('submit');
    await flushPromises();
    expect(api.calculate).toHaveBeenLastCalledWith({ parentId: 13, policy: 'cost', year: 2026 });
    expect(detail).toStrictEqual(makeAdjustedClose());
  });

  it('should distinguish an unchanged economic journal from a change in closing valuation', async () => {
    const report = makeAnnualReport();
    report.comparison = { changedCategories: 0, changedPools: 1, firstChange: null, revisionId: 5, totalPnl: '3.25' };
    api.load.mockResolvedValue(makeAnnualDetail({ inputs: { compareTo: 5, year: 2025 }, report }));
    const wrapper = await mountPage();
    const comparison = wrapper.get('[data-testid="annual-comparison"]');
    expect(comparison.text()).toContain('history.annual_close.pnl_change::5');
    expect(comparison.text()).toContain('history.annual_close.journal_unchanged');
    expect(comparison.text()).toContain('history.annual_close.changed_categories::0');
    expect(comparison.text()).toContain('history.annual_close.changed_pools::1');
    expect(comparison.get('[data-testid="fiat-display"]').text()).toBe('3.25');
  });

  it('should discard both the saved comparison and source revision when editing the year', async () => {
    api.load.mockResolvedValue(makeAnnualDetail({ inputs: { compareTo: 5, year: 2025 } }));
    const wrapper = await mountPage();
    await wrapper.get('[data-testid="annual-adjust"]').trigger('click');
    await wrapper.get('[data-testid="annual-year"] input').setValue('2026');
    await wrapper.get('[data-testid="annual-inputs"]').trigger('submit');
    await flushPromises();
    expect(api.calculate).toHaveBeenCalledExactlyOnceWith({ year: 2026 });
  });

  it('should reopen authoritative CSVs from a restricted journal entry without adding duplicate prices or decisions', async () => {
    const report = makeAnnualReport();
    report.journal[0].canOverride = false;
    report.journal[0].canPrice = false;
    const inputs = {
      overridesCsv: 'ref,treatment,reason\nevent_123,income,Synthetic decision',
      pricesCsv: 'asset,timestamp,price,reason\nETH,1741305601,23.259,Synthetic quote',
      year: 2025,
    };
    api.load.mockResolvedValue(makeAnnualDetail({ inputs, report }));
    const wrapper = await mountPage();
    expect(wrapper.text()).toContain('history.annual_close.revise_csv');
    await wrapper.get('[data-testid="annual-tab-journal"]').trigger('click');
    expect(wrapper.find('[data-testid="annual-set-price"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="annual-set-treatment"]').exists()).toBe(false);
    await wrapper.get('[data-testid="annual-adjust-issue"]').trigger('click');
    expect(wrapper.get<HTMLTextAreaElement>('[data-testid="annual-overrides-csv"] textarea').element.value).toBe(inputs.overridesCsv);
    expect(wrapper.get<HTMLTextAreaElement>('[data-testid="annual-prices-csv"] textarea').element.value).toBe(inputs.pricesCsv);
    expect(wrapper.find('[data-testid="annual-override-ref"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="annual-price-value"]').exists()).toBe(false);
    await wrapper.get('[data-testid="annual-inputs"]').trigger('submit');
    await flushPromises();
    expect(api.calculate).toHaveBeenCalledExactlyOnceWith({ ...inputs, compareTo: 12 });
  });

  it('should show annual reset on review and preserve the original policy, threshold and closing quotes on a rerun', async () => {
    const inputs = makeAnnualInputs();
    inputs.policy = 'annual_reset';
    api.load.mockResolvedValue(makeAnnualDetail({ inputs, policy: 'annual_reset' }));
    const wrapper = await mountPage();
    expect(wrapper.get('[data-testid="annual-valuation"]').text())
      .toBe('history.annual_close.valuation::history.annual_close.annual_reset, 0.0500');
    await wrapper.get('[data-testid="annual-adjust"]').trigger('click');
    expect(wrapper.get<HTMLSelectElement>('[data-testid="annual-policy"]').element.value).toBe('annual_reset');
    await wrapper.get('[data-testid="annual-inputs"]').trigger('submit');
    await flushPromises();
    expect(api.calculate).toHaveBeenCalledExactlyOnceWith({ ...inputs, compareTo: 12 });
  });

  it('should carry annual reset and its threshold into the next year without reusing last year’s prices', async () => {
    const inputs = {
      compareTo: 5,
      policy: 'annual_reset',
      pricesCsv: 'asset,timestamp,price,reason\nETH,1767225600,19.75,Closing quote',
      threshold: '0.0250',
      year: 2025,
    } as const;
    api.load.mockResolvedValue(makeAnnualDetail({ approved: true, inputs, policy: 'annual_reset' }));
    const wrapper = await mountPage();
    await wrapper.get('[data-testid="annual-rollover"]').trigger('click');
    expect(wrapper.get<HTMLSelectElement>('[data-testid="annual-policy"]').element.value).toBe('annual_reset');
    await wrapper.get('[data-testid="annual-inputs"]').trigger('submit');
    await flushPromises();
    expect(api.calculate).toHaveBeenCalledExactlyOnceWith({ parentId: 12, policy: 'annual_reset', threshold: '0.0250', year: 2026 });
  });

  it('should require confirmation for an unblocked revision, preserve warnings and roll the exact approval into the next year', async () => {
    const report = makeAnnualReport();
    report.issues = [{ blocking: false, message: 'Review warning', ref: 'event_123' }];
    const detail = makeAnnualDetail({ issueCount: 1, report });
    api.load.mockResolvedValue(detail);
    api.approve.mockResolvedValue({ ...detail, approved: true });
    const wrapper = await mountPage();
    expect(wrapper.text()).toContain('Review warning');
    expect(wrapper.find('[data-testid="annual-rollover"]').exists()).toBe(false);
    await wrapper.get('[data-testid="annual-approve"]').trigger('click');
    expect(wrapper.get('[data-testid="inline-confirm"]').text()).toContain('history.annual_close.approve_title::2025, 12');
    expect(api.approve).not.toHaveBeenCalled();
    await wrapper.get('[data-testid="inline-confirm-accept"]').trigger('click');
    await flushPromises();
    expect(api.approve).toHaveBeenCalledExactlyOnceWith(12);
    expect(wrapper.get('[data-testid="annual-status"]').text()).toBe('history.annual_close.approved');
    expect(wrapper.find('[data-testid="annual-approve"]').exists()).toBe(false);
    await wrapper.get('[data-testid="annual-rollover"]').trigger('click');
    expect(wrapper.get('[data-testid="annual-parent"]').text()).toBe('history.annual_close.revision::12, 2025');
    expect(api.calculate).not.toHaveBeenCalled();
    await wrapper.get('[data-testid="annual-inputs"]').trigger('submit');
    await flushPromises();
    expect(api.calculate).toHaveBeenCalledExactlyOnceWith({ parentId: 12, policy: 'cost', year: 2026 });
  });

  it('should block a later draft if an earlier draft was approved since calculation', async () => {
    const draft = makeAnnualDetail();
    draft.report.approvedBaselineId = null;
    api.list.mockResolvedValue([draft, makeAnnualSummary({ approved: true, identifier: 7 })]);
    api.load.mockResolvedValue(draft);
    const wrapper = await mountPage();
    expect(wrapper.get('[data-testid="annual-approve"]').attributes('disabled')).toBeDefined();
    expect(wrapper.get('[data-testid="annual-superseded"]').text()).toBe('history.annual_close.changed_baseline::2025, 7');
  });

  it('should block a draft after a grandparent is replaced but preserve its inputs for an independent recalculation', async () => {
    const ancestor = makeAnnualSummary({ approved: true, identifier: 1, year: 2023 });
    const parent = makeAnnualSummary({ approved: true, identifier: 2, parentId: 1, year: 2024 });
    const draft = makeAnnualDetail({ identifier: 3, inputs: { notes: 'Review fees', parentId: 2, year: 2025 }, parentId: 2 });
    const replacement = makeAnnualSummary({ approved: true, identifier: 4, year: 2023 });
    api.list.mockResolvedValueOnce([draft, parent, ancestor]).mockResolvedValueOnce([replacement, draft, parent, ancestor]);
    api.load.mockResolvedValue(draft);
    const wrapper = await mountPage();
    expect(wrapper.get('[data-testid="annual-approve"]').attributes('disabled')).toBeUndefined();
    await wrapper.get('[data-testid="annual-approve"]').trigger('click');
    await wrapper.get('[data-testid="annual-refresh"]').trigger('click');
    await flushPromises();
    expect(wrapper.get('[data-testid="annual-superseded"]').text()).toBe('history.annual_close.updated_ancestor::2023, 4, 2024');
    expect(wrapper.get('[data-testid="annual-approve"]').attributes('disabled')).toBeDefined();
    await wrapper.get('[data-testid="inline-confirm-accept"]').trigger('click');
    await flushPromises();
    expect(api.approve).not.toHaveBeenCalled();
    expect(api.load.mock.calls).toEqual([[3], [3]]);
    await wrapper.get('[data-testid="annual-adjust"]').trigger('click');
    expect(wrapper.get('[data-testid="annual-superseded"]').text()).toBe('history.annual_close.updated_ancestor::2023, 4, 2024');
    expect(wrapper.get('[data-testid="annual-calculate"]').attributes('disabled')).toBeDefined();
    await wrapper.get('[data-testid="annual-inputs"]').trigger('submit');
    expect(api.calculate).not.toHaveBeenCalled();
    await wrapper.get('[data-testid="annual-opening"]').setValue('zero');
    expect(wrapper.find('[data-testid="annual-superseded"]').exists()).toBe(false);
    await wrapper.get('[data-testid="annual-inputs"]').trigger('submit');
    await flushPromises();
    expect(api.calculate).toHaveBeenCalledExactlyOnceWith({ compareTo: 3, notes: 'Review fees', year: 2025 });
    expect(draft.inputs.parentId).toBe(2);
  });

  it('should withhold rollover through a missing or superseded ancestor and allow it again on a rebuilt branch', async () => {
    const child = makeAnnualDetail({ approved: true, identifier: 3, inputs: { parentId: 2, year: 2025 }, parentId: 2 });
    const parent = makeAnnualSummary({ approved: true, identifier: 2, parentId: 1, year: 2024 });
    const replacement = makeAnnualSummary({ approved: true, identifier: 4, year: 2023 });
    const rebuilt = makeAnnualSummary({ approved: true, identifier: 5, parentId: 4, year: 2024 });
    const current = makeAnnualDetail({ approved: true, identifier: 6, inputs: { parentId: 5, year: 2025 }, parentId: 5 });
    api.list.mockResolvedValueOnce([child, parent])
      .mockResolvedValueOnce([replacement, child, parent])
      .mockResolvedValueOnce([current, rebuilt, replacement, child, parent]);
    api.load.mockResolvedValue(child);
    const wrapper = await mountPage();
    expect(wrapper.get('[data-testid="annual-superseded"]').text()).toBe('history.annual_close.missing_parent::2023');
    expect(wrapper.find('[data-testid="annual-rollover"]').exists()).toBe(false);
    await wrapper.get('[data-testid="annual-refresh"]').trigger('click');
    await flushPromises();
    expect(wrapper.get('[data-testid="annual-superseded"]').text()).toBe('history.annual_close.updated_ancestor::2023, 4, 2024');
    expect(wrapper.find('[data-testid="annual-rollover"]').exists()).toBe(false);
    await wrapper.get('[data-testid="annual-refresh"]').trigger('click');
    await flushPromises();
    expect(wrapper.get('[data-testid="annual-superseded"]').text()).toBe('history.annual_close.superseded::2025, 6');
    api.load.mockResolvedValue(current);
    await wrapper.get('[data-testid="annual-revisions"]').setValue('6');
    await flushPromises();
    expect(wrapper.find('[data-testid="annual-superseded"]').exists()).toBe(false);
    await wrapper.get('[data-testid="annual-rollover"]').trigger('click');
    await wrapper.get('[data-testid="annual-inputs"]').trigger('submit');
    await flushPromises();
    expect(api.calculate).toHaveBeenCalledExactlyOnceWith({ parentId: 6, policy: 'cost', year: 2026 });
  });

  it('should block rollover from an approved child with a stale opening and let the user explicitly rebuild that year', async () => {
    const child = makeAnnualDetail({ approved: true, identifier: 2, inputs: { parentId: 1, year: 2024 }, parentId: 1, year: 2024 });
    const old = makeAnnualSummary({ approved: true, identifier: 1, year: 2023 });
    const replacement = makeAnnualSummary({ approved: true, identifier: 4, year: 2023 });
    api.list.mockResolvedValue([child, replacement, old]);
    api.load.mockResolvedValue(child);
    const wrapper = await mountPage();
    expect(wrapper.get('[data-testid="annual-status"]').text()).toBe('history.annual_close.approved');
    expect(wrapper.get('[data-testid="annual-superseded"]').text()).toBe('history.annual_close.updated_parent::2023, 4');
    expect(wrapper.find('[data-testid="annual-rollover"]').exists()).toBe(false);
    await wrapper.get('[data-testid="annual-download"]').trigger('click');
    await flushPromises();
    expect(api.download).toHaveBeenCalledExactlyOnceWith(child);
    await wrapper.get('[data-testid="annual-adjust"]').trigger('click');
    expect(wrapper.get('[data-testid="annual-calculate"]').attributes('disabled')).toBeDefined();
    await wrapper.get('[data-testid="annual-parent"]').setValue('4');
    expect(wrapper.find('[data-testid="annual-superseded"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="annual-calculate"]').attributes('disabled')).toBeUndefined();
    await wrapper.get('[data-testid="annual-inputs"]').trigger('submit');
    await flushPromises();
    expect(api.calculate).toHaveBeenCalledExactlyOnceWith({ compareTo: 2, parentId: 4, year: 2024 });
  });

  it('should block an older draft superseded in its own year while allowing a new revision from its inputs', async () => {
    const draft = makeAnnualDetail({ identifier: 3 });
    api.list.mockResolvedValue([draft, makeAnnualSummary({ approved: true, identifier: 5 }), makeAnnualSummary({ identifier: 8 })]);
    api.load.mockResolvedValue(draft);
    const wrapper = await mountPage();
    expect(wrapper.get('[data-testid="annual-superseded"]').text()).toBe('history.annual_close.superseded::2025, 5');
    expect(wrapper.get('[data-testid="annual-approve"]').attributes('disabled')).toBeDefined();
    await wrapper.get('[data-testid="annual-adjust"]').trigger('click');
    await wrapper.get('[data-testid="annual-inputs"]').trigger('submit');
    await flushPromises();
    expect(api.calculate).toHaveBeenCalledExactlyOnceWith({ compareTo: 3, year: 2025 });
    expect(wrapper.find('[data-testid="annual-superseded"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="annual-approve"]').attributes('disabled')).toBeUndefined();
  });

  it('should preserve a superseded parent for review and require an explicit new choice before recalculation', async () => {
    const stale = makeAnnualDetail({ inputs: { parentId: 7, year: 2025 }, parentId: 7 });
    const old = makeAnnualDetail({ approved: true, identifier: 7, year: 2024 });
    api.list.mockResolvedValue([stale, old, makeAnnualSummary({ approved: true, identifier: 9, year: 2024 })]);
    api.load.mockResolvedValueOnce(stale).mockResolvedValueOnce(old);
    const wrapper = await mountPage();
    expect(wrapper.get('[data-testid="annual-superseded"]').text()).toBe('history.annual_close.updated_parent::2024, 9');
    expect(wrapper.get('[data-testid="annual-approve"]').attributes('disabled')).toBeDefined();
    await wrapper.get('[data-testid="annual-adjust"]').trigger('click');
    await wrapper.get('[data-testid="annual-inputs"]').trigger('submit');
    expect(api.calculate).not.toHaveBeenCalled();
    await wrapper.get('[data-testid="annual-parent"]').setValue('9');
    await wrapper.get('[data-testid="annual-inputs"]').trigger('submit');
    await flushPromises();
    expect(api.calculate).toHaveBeenCalledExactlyOnceWith({ compareTo: 12, parentId: 9, year: 2025 });
    await wrapper.get('[data-testid="annual-revisions"]').setValue('7');
    await flushPromises();
    expect(wrapper.get('[data-testid="annual-superseded"]').text()).toBe('history.annual_close.superseded::2024, 9');
    expect(wrapper.find('[data-testid="annual-rollover"]').exists()).toBe(false);
  });

  it('should keep the selected approved revision immutable and download that exact record', async () => {
    api.list.mockResolvedValue([makeAnnualSummary(), makeAnnualSummary({ approved: true, identifier: 8 })]);
    const old = makeAnnualDetail({ approved: true, identifier: 8, inputs: { ...makeAnnualInputs(), compareTo: 4 }, policy: 'lower_of_cost' });
    api.load.mockResolvedValueOnce(makeAnnualDetail()).mockResolvedValueOnce(old);
    const wrapper = await mountPage();
    await wrapper.get('[data-testid="annual-revisions"]').setValue('8');
    await flushPromises();
    await wrapper.get('[data-testid="annual-download"]').trigger('click');
    await flushPromises();
    expect(api.download).toHaveBeenCalledExactlyOnceWith(old);
    await wrapper.get('[data-testid="annual-adjust"]').trigger('click');
    await wrapper.get('[data-testid="annual-inputs"]').trigger('submit');
    await flushPromises();
    expect(api.calculate).toHaveBeenCalledExactlyOnceWith({ ...old.inputs, compareTo: 8 });
    expect(old.inputs.compareTo).toBe(4);
    expect(api.approve).not.toHaveBeenCalled();
    expect(wrapper.get('[data-testid="annual-revisions"]').text()).toContain('history.annual_close.choice::8,');
  });

  it('should report load, approval and download failures inline and retry without inventing a revision', async () => {
    api.list.mockRejectedValueOnce(new Error('Revision list unavailable'));
    api.approve.mockRejectedValueOnce(new Error('Already approved by another window'));
    api.download.mockRejectedValueOnce(new Error('Archive unavailable'));
    const wrapper = await mountPage();
    expect(wrapper.get('[data-testid="failure-strip"]').text()).toContain('Revision list unavailable');
    expect(wrapper.find('[data-testid="annual-inputs"]').exists()).toBe(false);
    await wrapper.get('[data-testid="annual-refresh"]').trigger('click');
    await flushPromises();
    expect(wrapper.find('[data-testid="failure-strip"]').exists()).toBe(false);
    await wrapper.get('[data-testid="annual-approve"]').trigger('click');
    await wrapper.get('[data-testid="inline-confirm-accept"]').trigger('click');
    await flushPromises();
    expect(wrapper.get('[data-testid="failure-strip"]').text()).toContain('Already approved by another window');
    expect(wrapper.get('[data-testid="annual-status"]').text()).toBe('history.annual_close.draft');
    await wrapper.get('[data-testid="annual-download"]').trigger('click');
    await flushPromises();
    expect(wrapper.get('[data-testid="failure-strip"]').text()).toContain('Archive unavailable');
  });

  it('should keep a failure arriving during privacy mode inside the protected draft until privacy is disabled', async () => {
    api.list.mockResolvedValue([]);
    let fail: (error: Error) => void = () => {};
    api.calculate.mockReturnValueOnce(new Promise<AnnualDetail>((resolve, reject) => {
      fail = reject;
    }));
    const wrapper = await mountPage();
    await wrapper.get('[data-testid="annual-inputs"]').trigger('submit');
    set(scrambleData, true);
    await nextTick();
    const message = 'Negative ETH position at synthetic wallet';
    fail(new Error(message));
    await flushPromises();
    expect(wrapper.text()).toContain('history.annual_close.privacy');
    expect(wrapper.text()).not.toContain(message);
    set(scrambleData, false);
    await nextTick();
    expect(wrapper.get('[data-testid="failure-strip"]').text()).toContain(message);
  });

  it('should hide sensitive inputs and review actions while scrambling, and restore an unfinished draft', async () => {
    const wrapper = await mountPage();
    set(scrambleData, true);
    await nextTick();
    expect(wrapper.find('[data-testid="annual-download"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="annual-review"]').exists()).toBe(false);
    set(scrambleData, false);
    await nextTick();
    await wrapper.get('[data-testid="annual-new"]').trigger('click');
    await wrapper.get('[data-testid="annual-notes"] textarea').setValue('Pending reconciliation');
    set(scrambleData, true);
    await nextTick();
    expect(wrapper.text()).toContain('history.annual_close.privacy');
    expect(wrapper.find('[data-testid="annual-inputs"]').exists()).toBe(false);
    set(scrambleData, false);
    await nextTick();
    await wrapper.get('[data-testid="annual-inputs"]').trigger('submit');
    expect(api.calculate).toHaveBeenCalledWith(expect.objectContaining({ notes: 'Pending reconciliation' }));
  });
});
