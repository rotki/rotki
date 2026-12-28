import type { ManualBalance, RawManualBalance } from '@/modules/balances/types/manual-balances';
import { bigNumberify } from '@rotki/common';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { beforeEach, describe, expect, it, type Mock, vi } from 'vitest';
import { defineComponent, h, type VNode } from 'vue';
import ManualBalancesDialog from '@/modules/accounts/manual-balances/ManualBalancesDialog.vue';
import { BalanceType } from '@/modules/balances/types/balances';

const { refreshPrice, refreshPrices, saveBalance } = vi.hoisted(() => ({
  refreshPrice: vi.fn(async () => {}),
  refreshPrices: vi.fn(async () => {}),
  saveBalance: vi.fn(),
}));

vi.mock('@/modules/balances/manual/use-manual-balances', () => ({
  useManualBalances: (): Record<string, Mock> => ({ save: saveBalance }),
}));

vi.mock('@/modules/assets/prices/use-price-refresh', () => ({
  usePriceRefresh: (): Record<string, Mock> => ({ refreshPrice, refreshPrices }),
}));

const validate = vi.fn(() => true);
const savePrice = vi.fn(async () => false);

/**
 * The dialog reaches into the form through a template ref, so the stub has to expose the two
 * methods it calls. An auto-stub would leave the ref pointing at a component with neither.
 */
const FormStub = defineComponent({
  name: 'ManualBalancesForm',
  props: ['modelValue', 'errorMessages', 'stateUpdated', 'submitting'],
  setup(_, { expose }): () => VNode {
    expose({ savePrice, validate });
    return () => h('div');
  },
});

/** `BigDialog` teleports and owns the footer buttons; the two here stand for confirm and cancel. */
const BigDialogStub = {
  emits: ['confirm', 'cancel'],
  name: 'BigDialog',
  props: ['title', 'subtitle', 'display', 'loading', 'action', 'promptOnClose', 'failure', 'failureTitle'],
  template: `<div>
    <slot />
    <button data-testid="stub-confirm" @click="$emit('confirm')" />
    <button data-testid="stub-cancel" @click="$emit('cancel')" />
  </div>`,
};

function rawBalance(): RawManualBalance {
  return {
    amount: bigNumberify(10),
    asset: 'ETH',
    balanceType: BalanceType.ASSET,
    label: 'savings',
    location: 'external',
    tags: null,
  };
}

function savedBalance(): ManualBalance {
  return { ...rawBalance(), identifier: 1 };
}

function createWrapper(modelValue: ManualBalance | RawManualBalance): VueWrapper<any> {
  return mount(ManualBalancesDialog, {
    global: {
      stubs: {
        BigDialog: BigDialogStub,
        ManualBalancesForm: FormStub,
      },
    },
    props: { modelValue },
  });
}

async function confirm(wrapper: VueWrapper<any>): Promise<void> {
  await wrapper.find('[data-testid=stub-confirm]').trigger('click');
  await flushPromises();
}

function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void } {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((resolvePending) => {
    resolve = resolvePending;
  });
  return { promise, resolve };
}

async function discardAndReopen(wrapper: VueWrapper<unknown>): Promise<void> {
  await wrapper.get('[data-testid=stub-cancel]').trigger('click');
  await wrapper.setProps({ modelValue: undefined });
  await wrapper.setProps({ modelValue: savedBalance() });
}

describe('manualBalancesDialog', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    validate.mockReturnValue(true);
    savePrice.mockResolvedValue(false);
    saveBalance.mockResolvedValue({ success: true });
  });

  describe('the heading', () => {
    it('should announce an edit when the balance has been saved before', () => {
      const dialog = createWrapper(savedBalance()).findComponent(BigDialogStub);

      expect(dialog.props('title')).toBe('manual_balances.dialog.edit.title');
      expect(dialog.props('subtitle')).toBe('manual_balances.dialog.edit.subtitle');
    });

    it('should announce an addition when the balance is new', () => {
      const dialog = createWrapper(rawBalance()).findComponent(BigDialogStub);

      expect(dialog.props('title')).toBe('manual_balances.dialog.add.title');
      expect(dialog.props('subtitle')).toBe('');
    });
  });

  describe('saving', () => {
    it('should not save a form that does not validate', async () => {
      validate.mockReturnValue(false);
      const wrapper = createWrapper(rawBalance());

      await confirm(wrapper);

      expect(saveBalance).not.toHaveBeenCalled();
      expect(wrapper.emitted('update:modelValue')).toBeUndefined();
    });

    it('should send the balance and close on success', async () => {
      const wrapper = createWrapper(savedBalance());

      await confirm(wrapper);

      expect(saveBalance).toHaveBeenCalledWith(savedBalance());
      expect(wrapper.emitted('update:modelValue')?.[0]).toEqual([undefined]);
    });

    it('should keep the dialog open when the save fails', async () => {
      saveBalance.mockResolvedValue({ message: 'nope', success: false });
      const wrapper = createWrapper(savedBalance());

      await confirm(wrapper);

      expect(wrapper.emitted('update:modelValue')).toBeUndefined();
    });

    it('should discard the balance when the dialog is dismissed', async () => {
      const wrapper = createWrapper(savedBalance());

      await wrapper.find('[data-testid=stub-cancel]').trigger('click');

      expect(wrapper.emitted('update:modelValue')?.[0]).toEqual([undefined]);
      expect(saveBalance).not.toHaveBeenCalled();
    });
  });

  /**
   * A manual price entered alongside the balance changes the value the list shows, so both the
   * asset's own price and the aggregate are refetched. Nothing was entered means nothing to refetch.
   */
  describe('prices saved with the balance', () => {
    it('should refresh the asset and the aggregate when a price was saved', async () => {
      savePrice.mockResolvedValue(true);

      await confirm(createWrapper(savedBalance()));

      expect(refreshPrice).toHaveBeenCalledWith('ETH');
      expect(refreshPrices).toHaveBeenCalledTimes(1);
    });

    it('should refresh nothing when no price was saved', async () => {
      await confirm(createWrapper(savedBalance()));

      expect(refreshPrice).not.toHaveBeenCalled();
      expect(refreshPrices).not.toHaveBeenCalled();
    });
  });

  /**
   * A balance without an identifier is one the list has never shown, and it lands on the tab its
   * type belongs to rather than the one the user was looking at.
   */
  describe('the tab a new balance lands on', () => {
    it('should switch to the assets tab for a new asset', async () => {
      const wrapper = createWrapper(rawBalance());

      await confirm(wrapper);

      expect(wrapper.emitted('update-tab')?.[0]).toEqual(['assets']);
    });

    it('should switch to the liabilities tab for a new liability', async () => {
      const wrapper = createWrapper({ ...rawBalance(), balanceType: BalanceType.LIABILITY });

      await confirm(wrapper);

      expect(wrapper.emitted('update-tab')?.[0]).toEqual(['liabilities']);
    });

    it('should leave the tab alone when an existing balance is edited', async () => {
      const wrapper = createWrapper(savedBalance());

      await confirm(wrapper);

      expect(wrapper.emitted('update-tab')).toBeUndefined();
    });
  });

  describe('discarding while a save is in flight', () => {
    it('should let the next balance be edited while a discarded request finishes', async () => {
      const pending = deferred<{ success: boolean }>();
      saveBalance.mockReturnValueOnce(pending.promise);
      const wrapper = createWrapper(rawBalance());

      await confirm(wrapper);
      expect(wrapper.getComponent(FormStub).props('submitting')).toBe(true);
      await discardAndReopen(wrapper);
      expect(wrapper.getComponent(FormStub).props('submitting')).toBe(false);

      pending.resolve({ success: true });
      await flushPromises();
    });

    it.each([
      { message: 'Save failed', success: false },
      { message: { amount: ['Amount must be positive'] }, success: false },
      { success: true },
    ])('should ignore a discarded save result in the new dialog ($success, $message)', async (result) => {
      const pending = deferred<typeof result>();
      saveBalance.mockReturnValueOnce(pending.promise);
      const wrapper = createWrapper(rawBalance());

      await confirm(wrapper);
      expect(saveBalance).toHaveBeenCalledWith(rawBalance());
      await discardAndReopen(wrapper);
      pending.resolve(result);
      await flushPromises();

      expect(wrapper.getComponent(BigDialogStub).props('failure')).toBeUndefined();
      expect(wrapper.getComponent(FormStub).props('errorMessages')).toEqual({});
      expect(wrapper.emitted('update:modelValue')).toEqual([[undefined]]);
      expect(wrapper.emitted('update-tab')).toBeUndefined();
    });

    it('should never submit the new balance when saving the discarded price finishes', async () => {
      const pending = deferred<boolean>();
      savePrice.mockReturnValueOnce(pending.promise);
      const wrapper = createWrapper(rawBalance());

      await confirm(wrapper);
      expect(savePrice).toHaveBeenCalledOnce();
      await discardAndReopen(wrapper);
      pending.resolve(true);
      await flushPromises();

      expect(refreshPrice).toHaveBeenCalledWith('ETH');
      expect(saveBalance).not.toHaveBeenCalled();
      expect(wrapper.emitted('update:modelValue')).toEqual([[undefined]]);
    });
  });

  describe('reporting a rejected save', () => {
    it('should mark the offending fields and re-validate the form', async () => {
      const errors = { label: ['already taken'] };
      saveBalance.mockResolvedValue({ message: errors, success: false });
      const wrapper = createWrapper(savedBalance());

      await confirm(wrapper);

      expect(wrapper.findComponent(FormStub).props('errorMessages')).toEqual(errors);
      expect(validate).toHaveBeenCalledTimes(2);
      expect(wrapper.findComponent(BigDialogStub).props('failure')).toBeUndefined();
    });

    it('should name a failure that blames no field in the dialog, which stays open', async () => {
      saveBalance.mockResolvedValue({ message: 'the backend said no', success: false });
      const wrapper = createWrapper(savedBalance());

      await confirm(wrapper);

      const dialog = wrapper.findComponent(BigDialogStub);
      expect(dialog.props('failure')).toBe('the backend said no');
      expect(dialog.props('failureTitle')).toBe('actions.manual_balances.edit.error.title');
      expect(wrapper.findComponent(FormStub).props('errorMessages')).toEqual({});
      expect(wrapper.emitted('update:modelValue')).toBeUndefined();
    });

    it('should title the failure as an addition when the balance is new', async () => {
      saveBalance.mockResolvedValue({ message: 'the backend said no', success: false });
      const wrapper = createWrapper(rawBalance());

      await confirm(wrapper);

      expect(wrapper.findComponent(BigDialogStub).props('failureTitle')).toBe('actions.manual_balances.add.error.title');
    });

    it('should clear field errors after a successful retry before editing another balance', async () => {
      const errors = { amount: ['Amount must be positive'] };
      saveBalance.mockResolvedValueOnce({ message: errors, success: false });
      const wrapper = createWrapper(rawBalance());

      await confirm(wrapper);
      expect(wrapper.getComponent(FormStub).props('errorMessages')).toEqual(errors);
      await confirm(wrapper);
      expect(wrapper.emitted('update:modelValue')?.[0]).toEqual([undefined]);

      await wrapper.setProps({ modelValue: undefined });
      await wrapper.setProps({ modelValue: savedBalance() });
      expect(wrapper.getComponent(FormStub).props('errorMessages')).toEqual({});
    });

    it('should drop a save failure when the user discards the balance', async () => {
      saveBalance.mockResolvedValueOnce({ message: 'Save failed', success: false });
      const wrapper = createWrapper(savedBalance());

      await confirm(wrapper);
      expect(wrapper.getComponent(BigDialogStub).props('failure')).toBe('Save failed');
      await wrapper.get('[data-testid=stub-cancel]').trigger('click');
      expect(wrapper.emitted('update:modelValue')?.[0]).toEqual([undefined]);

      await wrapper.setProps({ modelValue: undefined });
      await wrapper.setProps({ modelValue: rawBalance() });
      expect(wrapper.getComponent(BigDialogStub).props('failure')).toBeUndefined();
    });

    it('should drop the failure when the next save starts', async () => {
      saveBalance.mockResolvedValueOnce({ message: 'the backend said no', success: false });
      saveBalance.mockResolvedValueOnce({ message: { label: ['taken'] }, success: false });
      const wrapper = createWrapper(savedBalance());

      await confirm(wrapper);
      await confirm(wrapper);

      expect(wrapper.findComponent(BigDialogStub).props('failure')).toBeUndefined();
    });
  });
});
