import type { ActionStatus } from '@/modules/core/common/action';
import type { useSettingsWriter } from '@/modules/settings/settings-writer';
import { flushPromises, mount, RouterLinkStub, type VueWrapper } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { annualCloseGuard } from '@/modules/settings/accounting/annual-close';
import AnnualCloseSettingsCategory from '@/modules/settings/accounting/AnnualCloseSettingsCategory.vue';
import { useSettingsRepo } from '@/modules/settings/settings-repo';

const { registerLeave, requestHighlight, write } = vi.hoisted(() => ({
  registerLeave: vi.fn<(guard: (to: { name: string }, from: { hash: string }) => Promise<boolean>) => void>(),
  requestHighlight: vi.fn(),
  write: vi.fn<ReturnType<typeof useSettingsWriter>['write']>(),
}));
vi.mock('vue-router', () => ({ onBeforeRouteLeave: registerLeave }));
vi.mock('@/modules/settings/use-settings-highlight', () => ({
  useSettingsHighlight: (): { requestHighlight: typeof requestHighlight } => ({ requestHighlight }),
}));
vi.mock('@/modules/settings/settings-writer', () => ({ useSettingsWriter: (): { write: typeof write } => ({ write }) }));
vi.mock('@/modules/core/common/feature-flags', () => ({ isAccountingUpdateEnabled: (): boolean => true }));

describe('annual close settings', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    registerLeave.mockClear();
    requestHighlight.mockClear();
    write.mockReset();
  });

  function mountCategory(): VueWrapper {
    return mount(AnnualCloseSettingsCategory, { global: { stubs: { RouterLink: RouterLinkStub } } });
  }

  function setEnabled(annualCloseEnabled: boolean): void {
    const repo = useSettingsRepo();
    repo.updateAccounting({ ...repo.accounting, annualCloseEnabled });
  }

  async function navigateToReport(): Promise<boolean> {
    const [[leave]] = registerLeave.mock.calls;
    return leave({ name: '/history/pnl/annual' }, { hash: '#setting-annual-close' });
  }

  it('should explain the default-off setting and send bookmarks to its anchor without writing', () => {
    const category = mountCategory();
    expect(category.text()).toContain('accounting_settings.annual_close.description');
    expect(category.get('#setting-annual-close').text()).toContain('accounting_settings.annual_close.hint');
    expect(category.get('input').element.checked).toBe(false);
    expect(category.findComponent(RouterLinkStub).exists()).toBe(false);
    expect(annualCloseGuard()).toEqual({ hash: '#setting-annual-close', name: '/settings/accounting/' });
    expect(write).not.toHaveBeenCalled();
  });

  it.each([false, true])('should lock a pending change from %s and offer the report only after a saved opt-in', async (enabled) => {
    setEnabled(enabled);
    const category = mountCategory();
    const toggle = category.get('input');
    expect(annualCloseGuard() === true).toBe(enabled);
    expect(category.findComponent(RouterLinkStub).exists()).toBe(enabled);
    let finish!: (status: ActionStatus) => void;
    write.mockReturnValueOnce(new Promise<ActionStatus>((resolve) => {
      finish = resolve;
    }));

    await toggle.setValue(!enabled);
    expect(write).toHaveBeenCalledExactlyOnceWith('annualCloseEnabled', !enabled);
    expect(toggle.element.disabled).toBe(true);
    expect(category.findComponent(RouterLinkStub).exists()).toBe(false);

    setEnabled(!enabled);
    finish({ success: true });
    await flushPromises();
    expect(toggle.element.disabled).toBe(false);
    expect(annualCloseGuard() === true).toBe(!enabled);
    expect(category.findComponent(RouterLinkStub).exists()).toBe(!enabled);
    expect(write).toHaveBeenCalledTimes(1);
  });

  it('should open the annual report directly on an opted-in profile', () => {
    const otherProfile = createPinia();
    setEnabled(true);
    const link = mountCategory().getComponent(RouterLinkStub);
    expect(link.props('to')).toEqual({ name: '/history/pnl/annual' });
    expect(link.text()).toBe('accounting_settings.annual_close.open');
    expect(annualCloseGuard()).toBe(true);

    setActivePinia(otherProfile);
    expect(annualCloseGuard()).toEqual({ hash: '#setting-annual-close', name: '/settings/accounting/' });
  });

  it('should reveal the switch on repeated search from the same anchor only when disabled', async () => {
    mountCategory();
    await expect(navigateToReport()).resolves.toBe(true);
    expect(requestHighlight).toHaveBeenCalledExactlyOnceWith('annual_close', 'setting-annual-close');
    setEnabled(true);
    await expect(navigateToReport()).resolves.toBe(true);
    expect(requestHighlight).toHaveBeenCalledOnce();
    expect(write).not.toHaveBeenCalled();
  });

  it('should hold Back until a pending opt-out reaches the route guard', async () => {
    setEnabled(true);
    const category = mountCategory();
    let finish!: (status: ActionStatus) => void;
    write.mockReturnValueOnce(new Promise<ActionStatus>((resolve) => {
      finish = resolve;
    }));
    await category.get('input').setValue(false);

    expect(category.text()).toContain('accounting_settings.annual_close.saving');
    const navigate = vi.fn(annualCloseGuard);
    const back = navigateToReport().then(allowed => allowed && navigate());
    await flushPromises();
    expect(navigate).not.toHaveBeenCalled();

    setEnabled(false);
    finish({ success: true });
    await expect(back).resolves.toEqual({ hash: '#setting-annual-close', name: '/settings/accounting/' });
  });

  it('should cancel a queued Back on a failed opt-out, show the error and allow a fresh navigation', async () => {
    setEnabled(true);
    const category = mountCategory();
    let finish!: (status: ActionStatus) => void;
    write.mockReturnValueOnce(new Promise<ActionStatus>((resolve) => {
      finish = resolve;
    }));
    await category.get('input').setValue(false);
    const back = navigateToReport();
    await flushPromises();
    finish({ message: 'Unable to disable annual close', success: false });
    await expect(back).resolves.toBe(false);
    expect(category.text()).toContain('Unable to disable annual close');
    expect(category.get('input').element.checked).toBe(true);
    await expect(navigateToReport()).resolves.toBe(true);
  });

  it('should restore the switch and explain a rejected save without enabling the report', async () => {
    const category = mountCategory();
    write.mockResolvedValueOnce({ message: 'Setting not saved', success: false });
    await category.get('input').setValue(true);
    await flushPromises();
    expect(category.text()).toContain('Setting not saved');
    expect(category.get('input').element.checked).toBe(false);
    expect(category.get('input').element.disabled).toBe(false);
    expect(category.findComponent(RouterLinkStub).exists()).toBe(false);
    expect(annualCloseGuard()).toEqual({ hash: '#setting-annual-close', name: '/settings/accounting/' });
  });
});
