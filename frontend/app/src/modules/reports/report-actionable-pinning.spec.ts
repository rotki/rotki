import type { Report } from '@/modules/reports/report-types';
import { bigNumberify, Zero } from '@rotki/common';
import { createMock } from '@test/utils/create-mock';
import { createCustomPinia } from '@test/utils/create-pinia';
import { libraryDefaults } from '@test/utils/provide-defaults';
import { mount, type VueWrapper } from '@vue/test-utils';
import { get, set } from '@vueuse/shared';
import flushPromises from 'flush-promises';
import { type Pinia, setActivePinia, storeToRefs } from 'pinia';
import { assert, beforeEach, describe, expect, it, vi } from 'vitest';
import { useAreaVisibilityStore } from '@/modules/core/common/use-area-visibility-store';
import ReportActionableCard from '@/modules/reports/ReportActionableCard.vue';
import { useReportsStore } from '@/modules/reports/use-reports-store';
import { PinnedNames, type PinnedPanelProps } from '@/modules/session/types';

vi.mock('vue-router', async importOriginal => ({
  ...await importOriginal<typeof import('vue-router')>(),
  useRouter: (): object => ({ push: vi.fn() }),
}));

vi.mock('@/modules/assets/api/use-asset-prices-api', () => ({
  useAssetPricesApi: (): object => ({ fetchHistoricalPrices: vi.fn().mockResolvedValue([]) }),
}));

type CardWrapper = VueWrapper<InstanceType<typeof ReportActionableCard>>;

type CardProps = PinnedPanelProps[typeof PinnedNames.REPORT_ACTIONABLE_CARD];

describe('modules/reports/ReportActionableCard pinning', () => {
  let pinia: Pinia;

  beforeEach(() => {
    pinia = createCustomPinia();
    setActivePinia(pinia);
    const { actionableItems } = storeToRefs(useReportsStore());
    set(actionableItems, {
      eventsSkippedNoRule: 0,
      missingAcquisitions: [{ asset: 'ETH', foundAmount: Zero, missingAmount: bigNumberify(1), time: 1 }],
      missingPrices: [{ fromAsset: 'BTC', time: 1700000000, toAsset: 'EUR' }],
    });
  });

  async function settle(): Promise<void> {
    await vi.dynamicImportSettled();
    await flushPromises();
  }

  async function createCard(props: CardProps): Promise<CardWrapper> {
    const wrapper = mount(ReportActionableCard, {
      global: { plugins: [pinia], provide: libraryDefaults, stubs: { AssetDetails: true, RuiStepper: true } },
      props,
    });
    await settle();
    return wrapper;
  }

  function getPinnedProps(): CardProps {
    const panel = get(storeToRefs(useAreaVisibilityStore()).pinnedPanels)
      .find(({ name }) => name === PinnedNames.REPORT_ACTIONABLE_CARD);
    assert(panel?.name === PinnedNames.REPORT_ACTIONABLE_CARD);
    return panel.props;
  }

  /** Mounts the card the way the rail does: a new one, from what was pinned. */
  async function createPinnedCard(): Promise<CardWrapper> {
    return createCard(getPinnedProps());
  }

  async function clickButton(wrapper: CardWrapper, text: string): Promise<void> {
    await wrapper.findAll('button').find(button => button.text() === text)?.trigger('click');
    await settle();
  }

  it('should stay on the missing prices when one of their events is opened', async () => {
    const dialog = await createCard({ report: createMock<Report>({}) });
    await clickButton(dialog, 'common.actions.next');

    await dialog.find('[data-testid=missing-price-show-event]').trigger('click');
    const pinned = await createPinnedCard();

    expect(pinned.find('[data-testid=report-actionable-hint]').text())
      .toBe('profit_loss_report.actionable.missing_prices.hint');
    expect(pinned.find('[data-testid=missing-price-show-event]').exists()).toBe(true);
  });

  it('should bring an already pinned card back to the missing prices', async () => {
    const dialog = await createCard({ report: createMock<Report>({}) });
    await clickButton(dialog, 'common.actions.next');
    await dialog.find('[data-testid=missing-price-show-event]').trigger('click');
    const pinned = await createPinnedCard();
    await clickButton(pinned, 'common.actions.back');
    expect(pinned.find('[data-testid=report-actionable-hint]').text())
      .toBe('profit_loss_report.actionable.missing_acquisitions.hint');

    await dialog.find('[data-testid=missing-price-show-event]').trigger('click');
    await pinned.setProps(getPinnedProps());
    await settle();

    expect(pinned.find('[data-testid=report-actionable-hint]').text())
      .toBe('profit_loss_report.actionable.missing_prices.hint');
  });

  it('should stay on the missing acquisitions when pinned from there', async () => {
    const dialog = await createCard({ report: createMock<Report>({}) });

    await dialog.find('[aria-label="profit_loss_report.actionable.actions.pin_section"]').trigger('click');
    const pinned = await createPinnedCard();

    expect(pinned.find('[data-testid=report-actionable-hint]').text())
      .toBe('profit_loss_report.actionable.missing_acquisitions.hint');
  });
});
